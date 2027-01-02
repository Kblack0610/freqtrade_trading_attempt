"""The engine's database edge: stored closes and funding in as a sim.Market, a book's state back out of its rows, and a
sim.Result into the four result tables. The only place lab/system reads or writes them; sim.py and engine.py never
see a connection.
"""

import dataclasses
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
    "system_forecasts": "book, run, day, instrument, rule, forecast, weight",
    "system_positions": "book, run, day, instrument, price, combined, fdm, vol, cash_at_ten, weight, target_value, target, "
                        "held, trade, action, reason",
    "system_fills": "book, run, day, instrument, qty, price, cost, filled_at",
    "system_daily": "book, run, day, equity, pnl, cost, funding, gross, idm, scale, borrow",
}
# The runs of a book (the `run` column; books.toml [run] notes each): the daily pass, the paper days replayed on the
# closes stored now (run.py), and the replay to the lockbox.
PAPER, REPLAY, BACKTEST = "paper", "replay", "backtest"
# lab/system/survivorship.py's two replays: every binanceus pair listed at the time, and only the pairs still listed
SURVIVORSHIP, SURVIVORS = "survivorship", "survivors"
RUNS = (PAPER, REPLAY, BACKTEST, SURVIVORSHIP, SURVIVORS)
LOCKBOXED = {BACKTEST, SURVIVORSHIP, SURVIVORS}  # runs that read history up to the lockbox, never a day past it


class LockboxError(Exception):
    """A backtest row on or after the lockbox date."""


def lockbox_start() -> dt.date:
    return config.load_config()["lockbox"]["start"]


def check_lockbox(run: str, days) -> None:
    """A lockboxed run never holds a day from lockbox.start on: that look is held back for one final read."""
    start = lockbox_start()
    late = [d for d in days if d >= start]
    if run in LOCKBOXED and late:
        raise LockboxError(f"{run} rows from {min(late)} are past the lockbox date {start}")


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


def load_opening(conn, book: str, day: dt.date, capital: float) -> tuple[dt.date, float]:
    """The book's opening day and capital from system_books, written on first sight of the book (`day` and `capital`
    then) and never changed: a later change to the account's capital does not move a running book."""
    conn.execute("INSERT INTO system_books (book, opened, capital) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                 (book, day, capital))
    return conn.execute("SELECT opened, capital FROM system_books WHERE book = %s", (book,)).fetchone()


def frozen(conn, spec):
    """`spec` with the capital its book opened on, as `load_opening` stored it, so every run of a book (backtest, survivorship,
    the gates) starts from the capital the paper run did. A book not yet opened keeps the account's capital."""
    row = conn.execute("SELECT capital FROM system_books WHERE book = %s", (spec.name,)).fetchone()
    return spec if row is None else dataclasses.replace(spec, book=dataclasses.replace(spec.book, capital=row[0]))


def load_state(conn, book: str, run: str, capital: float) -> tuple[State, dt.date | None]:
    """The run after its last stored day: equity, positions and the orders decided and not yet filled. None for the
    day of a run with no rows, whose state is flat at `capital`."""
    last = conn.execute("SELECT day, equity FROM system_daily WHERE book = %s AND run = %s ORDER BY day DESC LIMIT 1",
                        (book, run)).fetchone()
    if last is None:
        return State(capital), None
    held = dict(conn.execute("SELECT instrument, held FROM system_positions WHERE book = %s AND run = %s AND day = %s",
                             (book, run, last[0])).fetchall())
    pending = {n: (d, q) for n, d, q in conn.execute(
        "SELECT p.instrument, p.day, p.trade FROM (SELECT DISTINCT ON (instrument) instrument, day, trade "
        "FROM system_positions WHERE book = %s AND run = %s AND trade <> 0 ORDER BY instrument, day DESC) p "
        "LEFT JOIN system_fills f ON f.book = %s AND f.run = %s AND f.day = p.day AND f.instrument = p.instrument "
        "WHERE f.day IS NULL", (book, run, book, run)).fetchall()}
    return State(last[1], held, pending), last[0]


def write_result(conn, book: str, run: str, result: Result, replace: bool = False) -> None:
    """The result's rows into their tables under `book` and `run`, in one transaction; `replace` first deletes the
    run's rows (a replay rewrites its run whole). A lockboxed run's row on or after the lockbox date raises before
    anything is written."""
    check_lockbox(run, [r[0] for r in result.daily])
    with conn.transaction():
        for table, cols in TABLES.items():
            if replace:
                conn.execute(f"DELETE FROM {table} WHERE book = %s AND run = %s", (book, run))
            rows = getattr(result, table.removeprefix("system_"))
            with conn.cursor().copy(f"COPY {table} ({cols}) FROM STDIN") as cp:
                for row in rows:
                    cp.write_row((book, run, *row))


def read_book(conn, book: str, run: str) -> dict[str, pd.DataFrame]:
    """A run's stored rows as frames, for lab/system/gates.py: daily (a row per day), held (units at the end of each
    day, one column per instrument) and fills."""
    daily = pd.DataFrame(conn.execute("SELECT day, equity, pnl, cost, funding, gross, borrow FROM system_daily "
                                      "WHERE book = %s AND run = %s ORDER BY day", (book, run)).fetchall(),
                         columns=["day", "equity", "pnl", "cost", "funding", "gross", "borrow"])
    held = pd.DataFrame(conn.execute("SELECT day, instrument, held FROM system_positions WHERE book = %s AND run = %s",
                                     (book, run)).fetchall(), columns=["day", "instrument", "held"])
    fills = pd.DataFrame(conn.execute("SELECT day, instrument, qty, price FROM system_fills WHERE book = %s AND run = %s "
                                      "ORDER BY day, instrument", (book, run)).fetchall(),
                         columns=["day", "instrument", "qty", "price"])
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
