"""The engine's database edge: stored closes and funding in as a sim.Market, a book's state back out of its rows, and a
sim.Result into the four result tables. The only place lab/system reads or writes them; sim.py and engine.py never
see a connection.
"""

import datetime as dt
import hashlib
import json
import tomllib

import pandas as pd

from lab.core import config
from lab.system import rules as rules_mod
from lab.system.instruments import Registry
from lab.system.sim import Market, Result, State

TABLES = {
    "system_forecasts": "book, day, instrument, rule, forecast, weight",
    "system_positions": "book, day, instrument, price, combined, fdm, vol, cash_at_ten, weight, target_value, target, "
                        "held, trade, action, reason",
    "system_fills": "book, day, instrument, qty, price, cost, filled_at",
    "system_daily": "book, day, equity, pnl, cost, funding, gross, idm, scale, borrow",
}
# The books: the daily pass, the paper days replayed on the closes stored now (run.py), and the replay to the lockbox.
PAPER, REPLAY, BACKTEST = "paper", "replay", "backtest"
# lab/system/survivorship.py's two replays: every binanceus pair listed at the time, and only the pairs still listed
SURVIVORSHIP, SURVIVORS = "survivorship", "survivors"
LOCKBOXED = {BACKTEST, SURVIVORSHIP, SURVIVORS}  # books that read history up to the lockbox, never a day past it


class LockboxError(Exception):
    """A backtest row on or after the lockbox date."""


def lockbox_start() -> dt.date:
    return config.load_config()["lockbox"]["start"]


def check_lockbox(book: str, days) -> None:
    """A lockboxed book never holds a day from lockbox.start on: that look is held back for one final read."""
    start = lockbox_start()
    late = [d for d in days if d >= start]
    if book in LOCKBOXED and late:
        raise LockboxError(f"{book} rows from {min(late)} are past the lockbox date {start}")


def _series(rows, value: int, index: int = 1) -> dict[str, pd.Series]:
    out: dict[str, dict] = {}
    for r in rows:
        out.setdefault(r[0], {})[pd.Timestamp(r[index])] = r[value]
    return {n: pd.Series(d).sort_index() for n, d in out.items()}


def load_market(conn, registry: Registry, now: dt.datetime, until: dt.date | None = None) -> Market:
    """The closes final by `now` (and before `until`), each coin's funding summed per day from okx's rows in
    instrument_prices and from kucoin's settlements in funding_rates, and the event rules' calls."""
    rows = conn.execute("SELECT instrument, day, close, final_at, funding FROM instrument_prices "
                        "WHERE final_at <= %s AND day < %s ORDER BY instrument, day",
                        (now, until or dt.date.max)).fetchall()
    rows = [r for r in rows if r[0] in registry.instruments]
    closes = _series([(r[0], r[1], r[2]) for r in rows], 2)
    final = _series([(r[0], r[1], r[3]) for r in rows], 2)
    okx = _series([(r[0], r[1], r[4]) for r in rows if r[4] is not None], 2)
    alt = kucoin_funding(conn, {i.symbol: n for n, i in registry.instruments.items()})
    return Market(closes, final, okx, alt, rule_calls(conn, {i.symbol: n for n, i in registry.instruments.items()}, now,
                                                      until))


def rule_calls(conn, by_symbol: dict[str, str], now: dt.datetime, until: dt.date | None = None) -> dict[str, pd.Series]:
    """The event rules' calls (lab/inputs/call_rules.py) made by `now` and entering before `until`, by instrument name:
    +1 long or -1 short at each call's entry day. Every one was made before that day's close (calls.next_entry). Only a
    call on an instrument's own symbol counts; a human's or an agent's is not a rule's."""
    out: dict[str, list] = {}
    for ticker, day, direction in conn.execute(
            "SELECT ticker, entry_session, direction FROM calls WHERE who = 'rule' AND ticker = ANY(%s) "
            "AND created_at <= %s AND entry_session < %s ORDER BY entry_session, id",
            (list(by_symbol), now, until or dt.date.max)):
        out.setdefault(by_symbol[ticker], []).append((pd.Timestamp(day), 1.0 if direction == "long" else -1.0))
    return {n: pd.Series([s for _, s in v], index=pd.DatetimeIndex([d for d, _ in v])) for n, v in out.items()}


def kucoin_funding(conn, by_symbol: dict[str, str]) -> dict[str, pd.Series]:
    """kucoin's funding settlements in funding_rates summed per UTC day, by instrument name; `by_symbol` maps a kucoin
    swap symbol (BTC/USDT:USDT) to the name."""
    kucoin = conn.execute("SELECT pair, (ts AT TIME ZONE 'UTC')::date AS d, sum(rate) FROM funding_rates "
                          "WHERE exchange = 'kucoin' AND pair = ANY(%s) GROUP BY pair, d", (list(by_symbol),)).fetchall()
    return _series([(by_symbol[p], d, r) for p, d, r in kucoin], 2)


def load_state(conn, book: str, capital: float) -> tuple[State, dt.date | None]:
    """The book after its last stored day: equity, positions and the orders decided and not yet filled. None for the
    day of a book with no rows, whose state is flat at `capital`."""
    last = conn.execute("SELECT day, equity FROM system_daily WHERE book = %s ORDER BY day DESC LIMIT 1",
                        (book,)).fetchone()
    if last is None:
        return State(capital), None
    held = dict(conn.execute("SELECT instrument, held FROM system_positions WHERE book = %s AND day = %s",
                             (book, last[0])).fetchall())
    pending = {n: (d, q) for n, d, q in conn.execute(
        "SELECT p.instrument, p.day, p.trade FROM (SELECT DISTINCT ON (instrument) instrument, day, trade "
        "FROM system_positions WHERE book = %s AND trade <> 0 ORDER BY instrument, day DESC) p "
        "LEFT JOIN system_fills f ON f.book = %s AND f.day = p.day AND f.instrument = p.instrument "
        "WHERE f.day IS NULL", (book, book)).fetchall()}
    return State(last[1], held, pending), last[0]


def write_result(conn, book: str, result: Result, replace: bool = False) -> None:
    """The result's rows into their tables, in one transaction; `replace` first deletes the book's rows (a replay
    rewrites its book whole). A backtest row on or after the lockbox date raises before anything is written."""
    check_lockbox(book, [r[1] for r in result.daily])
    with conn.transaction():
        for table, cols in TABLES.items():
            if replace:
                conn.execute(f"DELETE FROM {table} WHERE book = %s", (book,))
            rows = getattr(result, table.removeprefix("system_"))
            with conn.cursor().copy(f"COPY {table} ({cols}) FROM STDIN") as cp:
                for row in rows:
                    cp.write_row(row)


def read_book(conn, book: str) -> dict[str, pd.DataFrame]:
    """A book's stored rows as frames, for lab/system/gates.py: daily (a row per day), held (units at the end of each
    day, one column per instrument) and fills."""
    daily = pd.DataFrame(conn.execute("SELECT day, equity, pnl, cost, funding, gross, borrow FROM system_daily "
                                      "WHERE book = %s ORDER BY day", (book,)).fetchall(),
                         columns=["day", "equity", "pnl", "cost", "funding", "gross", "borrow"])
    held = pd.DataFrame(conn.execute("SELECT day, instrument, held FROM system_positions WHERE book = %s", (book,)).fetchall(),
                        columns=["day", "instrument", "held"])
    fills = pd.DataFrame(conn.execute("SELECT day, instrument, qty, price FROM system_fills WHERE book = %s ORDER BY day, "
                                      "instrument", (book,)).fetchall(), columns=["day", "instrument", "qty", "price"])
    for f in (daily, held, fills):
        f["day"] = pd.to_datetime(f["day"])
    return {"daily": daily.set_index("day").astype(float), "held": held.pivot(index="day", columns="instrument",
                                                                              values="held").astype(float),
            "fills": fills.astype({"qty": float, "price": float})}


def rule_set_variant(path=rules_mod.RULES) -> str:
    """A name for the rule set as written: the hash of its rules, weights and correlations, so a change to a weight is
    another variant."""
    raw = tomllib.loads(path.read_text())
    return "rules-" + hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest()[:12]


def register_trial(conn, variant: str) -> bool:
    """The rule set is one pre-registered trial in `trials` (the deflated Sharpe counts them); another weight is
    another. True when this variant is new."""
    return conn.execute("INSERT INTO trials (strategy, exchange, variant) VALUES ('system', 'engine', %s) "
                        "ON CONFLICT DO NOTHING", (variant,)).rowcount == 1
