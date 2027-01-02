#!/usr/bin/env python3
"""Daily closes and funding for every instrument of lab/system/instruments.toml, into instrument_prices; its only
writer. The engine reads prices from that table and nowhere else. One of the engine's two edges that know a venue.

  python -m lab.system.prices

Two calendars, each close stored with the moment it became final (final_at), and only finished closes stored:
- An ETF (venue alpaca): Alpaca's split- and dividend-adjusted daily closes, final at 16:00 New York on its session
  and read once settled (lab/inputs/calls.py `final`). Its SIP bars start at ETF_FROM. One paged request reads every ETF.
- A coin (a ccxt venue, okx or kraken): the swap or spot close of the UTC day, final at the next 00:00 UTC, through
  lab/futures/funding.py's client.

Each run reads from OVERLAP_DAYS before an instrument's newest stored day (all of it on the first run) and compares
the days it already holds. Adjusted history changes after the fact (a dividend re-adjusts every earlier close), so
when any stored close differs, that instrument's whole history is read again and replaces its rows, and the run says
so; appending would join two adjustment bases.

Funding: the swap's settlements in funding_rates (lab/futures/funding.py, their only writer) summed per UTC day onto
that day's row, every day on every run, so a settlement stored after its day's row is still counted. okx serves about
three months, so what funding_rates has collected (from 2026-08-03) is all the history there is; earlier days stay
NULL, and the carry forecast is NaN there.

Exits 1 if any instrument failed; the others are still written.
"""

import datetime as dt
import math
import sys
from collections.abc import Callable

from lab.core.consts import CCXT_ID, UTC
from lab.core.db import connect
from lab.futures.funding import DAY_MS, Ccxt
from lab.inputs import calls
from lab.system.instruments import Instrument, Registry, load_registry

ETF_VENUE = "alpaca"
PRICE_CCXT = {**CCXT_ID, "kraken": "kraken"}
ETF_FROM = dt.date(2016, 1, 1)
OVERLAP_DAYS = 5  # days re-read and compared before the newest stored one: covers a weekend and a holiday

Row = tuple[dt.date, float, dt.datetime]  # day, close, final_at
Read = tuple[dict[str, list[Row]], dict[str, str]]  # rows by instrument name, errors by instrument name


class Etfs:
    """Alpaca's adjusted daily closes for every ETF in one paged request."""

    def __init__(self, data, now: dt.datetime, settle_h: float):
        self.data, self.now, self.settle_h = data, now, settle_h

    def read(self, insts: list[Instrument], since: dict[str, dt.date | None]) -> Read:
        start = min(since.values()) if all(since.values()) else ETF_FROM
        names = {i.symbol: i.name for i in insts}
        got = self.data.closes(sorted(names), start)
        return {name: [(d, c, calls.close_at(d)) for d, c in calls.final(got.get(sym, []), self.now, self.settle_h)]
                for sym, name in names.items()}, {}


class Coins:
    """A ccxt venue's daily spot or swap closes; a failed instrument leaves the others running."""

    def __init__(self, venue, now: dt.datetime):
        self.venue, self.today = venue, now.astimezone(UTC).date()

    def closes(self, inst: Instrument, since: dt.date | None) -> list[Row]:
        out = []
        for t, close in self.venue.daily_closes(inst.symbol, None if since is None else day_ms(since)):
            if t % DAY_MS:
                raise ValueError(f"{inst.symbol}: a daily candle opens at {t} ms, not on a UTC day")
            day = dt.datetime.fromtimestamp(t / 1000, UTC).date()
            if day < self.today:
                out.append((day, float(close), dt.datetime.combine(day + dt.timedelta(days=1), dt.time(), UTC)))
        return out

    def read(self, insts: list[Instrument], since: dict[str, dt.date | None]) -> Read:
        rows, errors = {}, {}
        for i in insts:
            try:
                rows[i.name] = self.closes(i, since[i.name])
            except Exception as e:
                errors[i.name] = f"{type(e).__name__}: {e}"
        return rows, errors


def day_ms(d: dt.date) -> int:
    return int(dt.datetime.combine(d, dt.time(), UTC).timestamp() * 1000)


def stored_closes(conn, name: str, since: dt.date | None = None) -> dict[dt.date, float]:
    return dict(conn.execute("SELECT day, close FROM instrument_prices WHERE instrument = %s AND day >= %s",
                             (name, since or dt.date.min)).fetchall())


def changed(held: dict[dt.date, float], rows: list[Row]) -> list[dt.date]:
    """The days of `rows` whose stored close differs from the one just read."""
    return [d for d, c, _ in rows if d in held and not math.isclose(held[d], c, rel_tol=1e-9)]


def write_closes(conn, name: str, rows: list[Row], whole: bool) -> None:
    """Upsert one instrument's rows; `whole` replaces every stored row of it first (a refetched history)."""
    with conn.transaction():
        if whole:
            conn.execute("DELETE FROM instrument_prices WHERE instrument = %s", (name,))
        conn.cursor().executemany(
            """INSERT INTO instrument_prices (instrument, day, close, final_at) VALUES (%s, %s, %s, %s)
               ON CONFLICT (instrument, day) DO UPDATE SET close = EXCLUDED.close, final_at = EXCLUDED.final_at,
                   fetched_at = now()
               WHERE (instrument_prices.close, instrument_prices.final_at)
                     IS DISTINCT FROM (EXCLUDED.close, EXCLUDED.final_at)""",
            [(name, d, c, f) for d, c, f in rows])


def update(conn, source, insts: list[Instrument]) -> tuple[int, dict[str, str]]:
    """Read and store `insts` from `source`, refetching whole the history of any whose stored closes changed.
    (closes read, errors by instrument name)."""
    newest = {i.name: conn.execute("SELECT max(day) FROM instrument_prices WHERE instrument = %s",
                                   (i.name,)).fetchone()[0] for i in insts}
    since = {n: d and d - dt.timedelta(days=OVERLAP_DAYS) for n, d in newest.items()}
    got, errors = source.read(insts, since)
    redo = []
    for i in (i for i in insts if i.name in got):
        days = changed(stored_closes(conn, i.name, since[i.name]), got[i.name])
        if days:
            print(f"prices: {i.name}: {len(days)} stored closes changed at the source ({days[0]} to {days[-1]}), "
                  f"refetching its whole history", flush=True)
            redo.append(i)
    if redo:
        again, more = source.read(redo, {i.name: None for i in redo})
        errors |= more
        got |= again
    n = 0
    for i in insts:
        if i.name in errors:  # a failed refetch keeps the stored history rather than deleting it
            continue
        rows = got.get(i.name) or []
        if not rows and (newest[i.name] is None or i in redo):
            errors[i.name] = f"{i.venue} returned no finished closes for {i.symbol}"
            continue
        write_closes(conn, i.name, rows, whole=i in redo)
        n += len(rows)
    return n, errors


def set_funding(conn, coin: Instrument) -> int:
    """Each stored day's funding: the sum of the swap's settlements stamped in that UTC day. Rows changed."""
    return conn.execute(
        """UPDATE instrument_prices p SET funding = f.rate, fetched_at = now()
           FROM (SELECT (ts AT TIME ZONE 'UTC')::date AS day, sum(rate) AS rate FROM funding_rates
                 WHERE exchange = %s AND pair = %s GROUP BY 1) f
           WHERE p.instrument = %s AND p.day = f.day AND p.funding IS DISTINCT FROM f.rate""",
        (coin.venue, coin.symbol, coin.name)).rowcount


def collect_prices(conn, registry: Registry, alpaca, coins: Callable[[str], object], now: dt.datetime,
            settle_h: float) -> list[str]:
    """Write every instrument's closes and funding. `alpaca` is a lab/money/broker.py AlpacaData, or None when its
    keys are unset; `coins(venue)` makes a ccxt venue. The failures, one line each; the rest are still written."""
    insts = list(registry.instruments.values())
    by_venue: dict[str, list[Instrument]] = {}
    for i in insts:
        by_venue.setdefault(i.venue, []).append(i)
    failed: list[str] = []
    rows = funding = 0
    for venue, members in sorted(by_venue.items()):
        try:
            if venue == ETF_VENUE:
                if alpaca is None:
                    raise RuntimeError("no ALPACA_PAPER_KEY_ID and ALPACA_PAPER_SECRET_KEY")
                source = Etfs(alpaca, now, settle_h)
            elif venue in PRICE_CCXT:
                source = Coins(coins(venue), now)
            else:
                raise ValueError(f"no price source for venue {venue}")
            n, errors = update(conn, source, members)
        except Exception as e:  # the venue as a whole: no client, or the one ETF request failed
            failed += [f"{i.name}: {type(e).__name__}: {e}" for i in members]
            continue
        rows += n
        failed += [f"{name}: {err}" for name, err in errors.items()]
        if venue in PRICE_CCXT:
            funding += sum(set_funding(conn, i) for i in members if i.is_swap)
    print(f"prices: {len(insts) - len(failed)} of {len(insts)} instruments, {rows} closes read, "
          f"{funding} funding days set", flush=True)
    return failed


def refresh_all(now: dt.datetime | None = None) -> int:
    settle_h = calls.load_config()["settle_hours"]
    with connect(autocommit=True) as conn:
        failed = collect_prices(conn, load_registry(), calls.client(), lambda v: Ccxt(v, ccxt_id=PRICE_CCXT[v]),
                                now or dt.datetime.now(UTC), settle_h)
    for line in failed:
        print(f"prices: {line}", file=sys.stderr, flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(refresh_all())
