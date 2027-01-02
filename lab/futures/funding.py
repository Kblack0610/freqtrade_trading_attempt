#!/usr/bin/env python3
"""Daily funding rates and open interest for the perpetual swaps of lab/system/instruments.toml, on each venue they name.

Through ccxt's public endpoints, into funding_rates and open_interest (migration 018); this is their only writer.
Free history is short and only grows by collecting, so each run fetches from the newest stored row on:
- funding: from FUNDING_FROM on the first run, in 30-day windows (kucoin pages hold 100 rows, 8h funding fills 90);
- open interest: the daily history each exchange serves (okx 100 days, kucoin about 98), on the UTC day,
  overlapping the stored rows, so a missed day is refilled on the next run. okx rows before 2026-11-18 are on
  its UTC+8 day (ts 16:00 UTC); each run drops those its UTC rows now cover, so a day is read once.
Freqtrade cannot download kucoin futures, so both venues go through ccxt the same way. Ccxt is the one swap client:
lab/system/prices.py reads the swaps' daily closes through it, and sums the funding stored here per day.
Exits 1 if any series failed; the others are still written.
"""

import datetime as dt
import os
import sys
import time
from typing import Protocol

from lab.core.consts import CCXT_ID
from lab.core.db import connect
from lab.core.util import utc
from lab.system.instruments import load_registry

FUNDING_FROM = dt.datetime.fromisoformat(os.environ.get("FUNDING_FROM", "2024-01-01")).replace(tzinfo=dt.timezone.utc)
DAY_MS = 86_400_000
WINDOW_MS = 30 * DAY_MS
# okx rejects a since on open interest ("Illegal time range") and serves 100 days without one;
# kucoin serves 30 days unless ccxt pages back from a since, then about 98
OI_PAGED = {"okx": False, "kucoin": True}
# okx's 1D day opens at 16:00 UTC (UTC+8 midnight), so its newest row was up to 38 hours old before the next
# daily run; 1Dutc opens at 00:00 UTC like kucoin's day. ccxt accepts only 1d as the timeframe,
# and a period param overrides what it sends.
OI_PARAMS = {"okx": {"period": "1Dutc"}}
# okx caps open-interest history at 5 requests per 2s per IP, so a 429 waits and retries
RETRY_WAITS = (2.0, 4.0, 8.0)
OHLCV_PAGES = 100  # at 100 candles a page, 27 years of days: every swap's whole history


class Venue(Protocol):
    def swaps(self) -> set[str]: ...
    def funding(self, symbol: str, since: int, until: int) -> list[tuple[int, float]]: ...
    def open_interest(self, symbol: str, since: int | None) -> list[tuple[int, float | None, float | None]]: ...


class Ccxt:
    def __init__(self, exchange: str, sleep=time.sleep, *, ccxt_id: str | None = None):
        import ccxt
        self.exchange, self.ex = exchange, getattr(ccxt, ccxt_id or CCXT_ID[exchange])({"enableRateLimit": True})
        self.throttled, self.sleep = ccxt.RateLimitExceeded, sleep

    def _call(self, fetch, *args, **kwargs):
        for wait in RETRY_WAITS:
            try:
                return fetch(*args, **kwargs)
            except self.throttled:
                self.sleep(wait)
        return fetch(*args, **kwargs)

    def swaps(self) -> set[str]:
        return {s for s, m in self.ex.load_markets().items() if m.get("swap") and m.get("linear")}

    def funding(self, symbol, since, until):
        rows = self._call(self.ex.fetch_funding_rate_history, symbol, since=since, params={"until": until})
        return [(r["timestamp"], r["fundingRate"]) for r in rows if r.get("fundingRate") is not None]

    def open_interest(self, symbol, since):
        rows = self._call(self.ex.fetch_open_interest_history, symbol, "1d", since=since,
                          params={"paginate": since is not None, **OI_PARAMS.get(self.exchange, {})})
        return [(r["timestamp"], r.get("openInterestAmount"), r.get("openInterestValue")) for r in rows]

    def daily_closes(self, symbol: str, since: int | None) -> list[tuple[int, float]]:
        """The swap's daily candles as (open ms, close), the current day included. ccxt asks okx for its UTC day
        (1Dutc). With no since it pages back to the listing: a since before the listing returns nothing. ccxt stops
        after paginationCalls pages (10 by default, too few for BTC's 2,557 days at okx's 100 or 300 a page)."""
        rows = self._call(self.ex.fetch_ohlcv, symbol, "1d", since=since,
                          params={"paginate": True, "paginationCalls": OHLCV_PAGES})
        return [(r[0], r[4]) for r in rows if r[4] is not None]


def swap_venues() -> list[str]:
    """The venues of the registry's swaps: the exchanges collected from, and the ones whose age the exporter reports."""
    return sorted({i.venue for i in load_registry().instruments.values() if i.is_swap})


def swaps_of(exchange: str) -> list[str]:
    """The registry's swap symbols on the venue (lab/system/instruments.toml venue and symbol)."""
    return [i.symbol for i in load_registry().instruments.values() if i.venue == exchange and i.is_swap]


def ms(t: dt.datetime) -> int:
    return int(t.timestamp() * 1000)


def collect_funding(v: Venue, conn, exchange: str, symbol: str, now: int) -> int:
    last = conn.execute("SELECT max(ts) FROM funding_rates WHERE exchange = %s AND pair = %s",
                        (exchange, symbol)).fetchone()[0]
    start, n = (ms(last) + 1 if last else ms(FUNDING_FROM)), 0
    while start < now:
        rows = v.funding(symbol, start, min(start + WINDOW_MS, now))
        with conn.transaction():
            conn.cursor().executemany(
                "INSERT INTO funding_rates (exchange, pair, ts, rate) VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                [(exchange, symbol, utc(t), r) for t, r in rows])
        n += len(rows)
        # okx ignores until and returns everything after since, so jump past what came back
        start = max([start + WINDOW_MS] + [t + 1 for t, _ in rows])
    return n


def collect_oi(v: Venue, conn, exchange: str, symbol: str, now: int) -> int:
    rows = v.open_interest(symbol, now - 400 * DAY_MS if OI_PAGED.get(exchange) else None)
    with conn.transaction():
        conn.cursor().executemany(
            """INSERT INTO open_interest (exchange, pair, ts, contracts, value_usd) VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (exchange, pair, ts) DO UPDATE SET contracts = EXCLUDED.contracts, value_usd = EXCLUDED.value_usd""",
            [(exchange, symbol, utc(t), a, val) for t, a, val in rows])
        if rows:  # the UTC+8 day rows (okx before OI_PARAMS) that this UTC series now covers
            conn.execute("DELETE FROM open_interest WHERE exchange = %s AND pair = %s AND ts >= %s "
                         "AND ts <> date_trunc('day', ts, 'UTC')", (exchange, symbol, utc(min(t for t, _, _ in rows))))
    return len(rows)


def collect(v: Venue, conn, exchange: str, swaps: list[str], now: int | None = None) -> bool:
    now = now or int(time.time() * 1000)
    listed = v.swaps()
    symbols = [s for s in swaps if s in listed]
    ok, funding, oi = True, 0, 0
    for s in symbols:
        try:
            funding += collect_funding(v, conn, exchange, s, now)
            oi += collect_oi(v, conn, exchange, s, now)
        except Exception as e:  # one delisted or throttled swap must not stop the rest
            print(f"futures: {exchange}: {s}: {type(e).__name__}: {e}", flush=True)
            ok = False
    print(f"futures: {exchange}: {len(symbols)} of {len(swaps)} swaps listed, "
          f"{funding} funding and {oi} open interest rows, ok={ok}", flush=True)
    return ok


def main(make=Ccxt) -> int:
    failed = []
    with connect(autocommit=True) as conn:
        for ex in swap_venues():
            try:
                ok = collect(make(ex), conn, ex, swaps_of(ex))
            except Exception as e:
                print(f"futures: {ex}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
                ok = False
            if not ok:
                failed.append(ex)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
