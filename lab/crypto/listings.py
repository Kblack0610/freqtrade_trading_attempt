"""A venue's historical universe: which USDT pairs were listed in each month, and the candles of the delisted ones.

Binance.US keeps a delisted symbol in api/v3/exchangeInfo as status BREAK, and its klines still serve the delisted
pair's candles (docs tr-449, findings 1-3). So the universe is every TRADING or BREAK symbol quoted in USDT, a pair's
window is its first and last 1h candle (the venue's own record, not a metadata date), and a pair counts as listed in a
month when its window overlaps it. `refresh` writes pair_windows and pair_listings; `backfill_universe` downloads the
candles of every listed pair into the backfill datadir. A delisted (BREAK) pair gets its whole window at every backfill timeframe, as Freqtrade's download-data
would for a live one (it skips a pair the exchange no longer lists); a live pair gets UNIVERSE_TIMEFRAMES from
UNIVERSE_FROM, the months the reruns read (1m left out: a year of it is about 500 calls a pair). A series already on disk
is fetched from its last candle on, and a run starts no series after UNIVERSE_BUDGET_S, so the hourly backfill fills
the first time over several runs. A live pair's 1d series also covers its whole window: a few calls a pair, and the
survivorship books need the years before UNIVERSE_FROM. USDT pairs only: the USD ones were suspended 2023-07-15 to
2025-02-18.

`store_closes` copies each pair's finished 1d closes into pair_closes, which lab/system/survivorship.py reads, so they
outlive the lab volume. Only a pair whose days on disk differ from its stored ones is rewritten.
"""

import datetime as dt
import os
import sys
import time

import pandas as pd
from freqtrade.data.converter import ohlcv_to_dataframe
from freqtrade.exchange import timeframe_to_seconds

from lab.core.consts import QUOTE
from lab.core.api import Api
from lab.core.db import Reconnecting, atomically
from lab.crypto import backfill

VENUE = "binanceus"
LISTED = {"TRADING", "BREAK"}
# One request every 0.25 s, 4 a second: well under Binance.US's per-IP weight limit (its docs' figure was not re-read
# for this client, so a 429 is simply retried after its Retry-After).
API = Api("binanceus_listings", {"base_url": "https://api.binance.us/api/v3", "page_gap_s": 0.25, "retries": 4, "timeout_s": 30})
PAGE = 1000
UNIVERSE_TIMEFRAMES = os.environ.get("UNIVERSE_TIMEFRAMES", "5m 15m 30m 1h 4h 1d").split()
UNIVERSE_FROM = os.environ.get("UNIVERSE_FROM", "20250101")
BUDGET_S = float(os.environ.get("UNIVERSE_BUDGET_S", "1500"))  # under the hourly backfill's period, with its own minutes
WHOLE_TIMEFRAMES = {"1d"}  # fetched over a live pair's whole window too, not from UNIVERSE_FROM
CLOSES_TIMEFRAME = "1d"


def symbols() -> list[dict]:
    """Every TRADING or BREAK symbol quoted in USDT: {symbol, pair, status}."""
    info = API.get("/exchangeInfo")
    return [{"symbol": s["symbol"], "pair": f"{s['baseAsset']}/{QUOTE}", "status": s["status"]}
            for s in info["symbols"] if s["quoteAsset"] == QUOTE and s["status"] in LISTED]


def _kline(symbol: str, **params) -> dt.datetime | None:
    rows = API.get("/klines", {"symbol": symbol, "interval": "1h", "limit": 1, **params})
    return dt.datetime.fromtimestamp(rows[0][0] / 1000, dt.timezone.utc) if rows else None


def window(symbol: str) -> tuple[dt.datetime, dt.datetime] | None:
    """The first and last 1h candle's open time, or None for a symbol with no candles."""
    first = _kline(symbol, startTime=0)
    last = _kline(symbol)
    return (first, last) if first and last else None


def months(first: dt.datetime, last: dt.datetime) -> list[dt.date]:
    """The first day of each calendar month (UTC) from first's to last's."""
    return [d.date() for d in pd.date_range(first.strftime("%Y-%m-01"), last.strftime("%Y-%m-01"), freq="MS")]


def stored_pairs(conn, venue: str) -> set[str]:
    """The pairs the venue has a window row for."""
    return {r[0] for r in conn.execute("SELECT pair FROM pair_windows WHERE exchange = %s", (venue,))}


def write_windows(conn, venue: str, found: dict[str, tuple[dt.datetime, dt.datetime]], status: dict[str, str],
                  failed: list[str], floor: dt.date | None = None) -> None:
    """Rewrites the venue's windows and monthly listings in one transaction: every row but the failed pairs' goes,
    then each found pair's window with its status and one listing per month from `floor` on (every month when None)."""
    def rewrite():
        for table in ("pair_windows", "pair_listings"):
            conn.execute(f"DELETE FROM {table} WHERE exchange = %s AND NOT (pair = ANY(%s::text[]))", (venue, failed))
        cur = conn.cursor()
        cur.executemany("INSERT INTO pair_windows (exchange, pair, status, first_ts, last_ts) VALUES (%s, %s, %s, %s, %s)",
                        [(venue, p, status[p], f, l) for p, (f, l) in found.items()])
        cur.executemany("INSERT INTO pair_listings (exchange, month, pair) VALUES (%s, %s, %s)",
                        [(venue, m, p) for p, (f, l) in found.items() for m in months(f, l) if floor is None or m >= floor])

    atomically(conn, rewrite)


def refresh(conn) -> tuple[dict[str, tuple[dt.datetime, dt.datetime]], list[str]]:
    """Rewrite the venue's windows and monthly listings; returns the window of every pair that has candles, and the
    pairs whose candles could not be read, whose old rows stay as they were."""
    found, status, failed = {}, {}, []
    for s in symbols():
        try:
            w = window(s["symbol"])
        except Exception as e:  # one symbol's failure keeps its old rows, not the others'
            failed.append(s["pair"])
            print(f"listings: {VENUE}: {s['symbol']}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            continue
        if w:
            found[s["pair"]], status[s["pair"]] = w, s["status"]
    if not found:
        return {}, failed
    write_windows(conn, VENUE, found, status, failed)
    print(f"listings: {VENUE}: {len(found)} USDT pairs, {sum(s == 'BREAK' for s in status.values())} delisted, {len(failed)} unread", flush=True)
    return found, failed


def listed_in(conn, month: dt.date) -> list[str]:
    """The pairs the venue listed in the month containing `month`."""
    return [r[0] for r in conn.execute("SELECT pair FROM pair_listings WHERE exchange = %s AND month = %s ORDER BY 1",
                                       (VENUE, month.replace(day=1)))]


def fetch(symbol: str, tf: str, start: dt.datetime, end: dt.datetime) -> pd.DataFrame:
    """The candles of one series from start to end, paged PAGE a call."""
    step_ms = timeframe_to_seconds(tf) * 1000
    at, stop, rows = int(start.timestamp() * 1000), int(end.timestamp() * 1000), []
    while at <= stop:
        page = API.get("/klines", {"symbol": symbol, "interval": tf, "startTime": at, "endTime": stop, "limit": PAGE})
        rows += [r[:6] for r in page]
        if len(page) < PAGE:
            break
        at = page[-1][0] + step_ms
    return ohlcv_to_dataframe(rows, tf, symbol, fill_missing=False, drop_incomplete=False)


def series(status: str, first: dt.datetime, last: dt.datetime, timeframes: list[str]) -> list[tuple[str, dt.datetime]]:
    """The (timeframe, start) a pair's candles are fetched from: a delisted pair's whole window at `timeframes`, a live
    pair's from UNIVERSE_FROM at UNIVERSE_TIMEFRAMES (its whole window at WHOLE_TIMEFRAMES); each start no earlier than
    the backfill's floor for it."""
    tfs, floor = (timeframes, None) if status == "BREAK" else (UNIVERSE_TIMEFRAMES, UNIVERSE_FROM)
    out = []
    for tf in tfs:
        lower = None if tf in WHOLE_TIMEFRAMES else floor
        floors = [pd.Timestamp(f, tz="UTC").to_pydatetime() for f in (lower, backfill.PREPEND_FLOORS.get(tf)) if f]
        start = max([first, *floors])
        if start <= last:
            out.append((tf, start))
    return out


def backfill_universe(conn, found: dict[str, tuple[dt.datetime, dt.datetime]], timeframes: list[str],
                      stop_at: float | None = None) -> bool:
    """Download every listed pair's candles (`series`), from the last candle on disk when the file already reaches back
    to the start, and record each series in data_coverage (oldest_reached once it holds the pair's first candle).
    Starts no series after stop_at; the rest wait for the next run. False when a fetch failed."""
    status = dict(conn.execute("SELECT pair, status FROM pair_windows WHERE exchange = %s", (VENUE,)).fetchall())
    served = set(backfill.Cli().timeframes(VENUE))
    dh = backfill.handler(VENUE)
    backfill.datadir(VENUE).mkdir(parents=True, exist_ok=True)
    ok, rows, first_fill_left, tail_left = True, [], 0, 0
    for pair in sorted(status.keys() & found.keys()):
        first, last = found[pair]
        for tf, start in series(status[pair], first, last, timeframes):
            if tf not in served:
                continue
            step = dt.timedelta(seconds=timeframe_to_seconds(tf))
            have = backfill.scan(backfill.series_file(VENUE, pair, tf), tf)
            filled = have["first_ts"] is not None and have["first_ts"] <= start + step
            if not have["last_ts"] or have["last_ts"] < last - step:
                if stop_at is not None and time.monotonic() >= stop_at:
                    if filled:
                        tail_left += 1
                    else:
                        first_fill_left += 1
                    continue
                since = have["last_ts"] if filled else start
                try:
                    new = fetch(pair.replace("/", ""), tf, since, last)
                except Exception as e:
                    print(f"listings: {VENUE}: {pair} {tf}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
                    ok = False
                    continue
                if not new.empty:
                    backfill.merge_candles(dh, pair, tf, new)
            r = backfill.scan(backfill.series_file(VENUE, pair, tf), tf)
            if r["first_ts"] is None:  # nothing on disk: no coverage row to claim the oldest candle
                continue
            rows.append(r | {"exchange": VENUE, "pair": pair, "timeframe": tf, "oldest_reached": r["first_ts"] <= first + step})
    if rows:
        atomically(conn, lambda: conn.cursor().executemany(backfill.UPSERT, rows))
    print(f"listings: {VENUE}: {len(rows)} universe series, {first_fill_left} first-fill left, "
          f"{tail_left} tail left for the next run, ok={ok}", flush=True)
    return ok


def final_closes(path, today: dt.date) -> pd.Series:
    """A 1d series file's closes by UTC day, days before `today` only (the day still trading is not final); empty
    when the file is missing or unreadable."""
    if not backfill.readable(path):
        return pd.Series(dtype=float)
    df = pd.read_feather(path, columns=["date", "close"])
    days = pd.to_datetime(df["date"], utc=True).dt.date
    s = pd.Series(df["close"].astype(float).to_numpy(), index=days)
    s = s[~s.index.duplicated(keep="last")]
    return s[s.index < today].sort_index()


def store_closes(conn, today: dt.date | None = None) -> dict:
    """Every pair_windows pair's finished 1d closes from the volume into pair_closes. A pair whose first day, last day
    and row count on disk match its stored rows is skipped; any other has its rows rewritten. Counts of pairs written,
    skipped and without a readable file."""
    today = today or dt.datetime.now(dt.timezone.utc).date()
    pairs = [r[0] for r in conn.execute("SELECT pair FROM pair_windows WHERE exchange = %s ORDER BY 1", (VENUE,))]
    stored = {r[0]: tuple(r[1:]) for r in conn.execute(
        "SELECT pair, min(day), max(day), count(*) FROM pair_closes WHERE exchange = %s GROUP BY pair", (VENUE,))}
    out = {"written": 0, "same": 0, "missing": 0}
    for pair in pairs:
        s = final_closes(backfill.series_file(VENUE, pair, CLOSES_TIMEFRAME), today)
        if s.empty:
            out["missing"] += 1
            continue
        if stored.get(pair) == (s.index[0], s.index[-1], len(s)):
            out["same"] += 1
            continue

        def rewrite():
            conn.execute("DELETE FROM pair_closes WHERE exchange = %s AND pair = %s", (VENUE, pair))
            with conn.cursor().copy("COPY pair_closes (exchange, pair, day, close) FROM STDIN") as cp:
                for day, close in s.items():
                    cp.write_row((VENUE, pair, day, close))

        atomically(conn, rewrite)
        out["written"] += 1
    print(f"listings: {VENUE}: daily closes of {out['written']} pairs written, {out['same']} unchanged, "
          f"{out['missing']} with no 1d file", flush=True)
    return out


def main() -> int:
    with Reconnecting() as conn:  # held for up to BUDGET_S of fetching, so a Postgres restart can land inside the run
        found, failed = refresh(conn)
        stop_at = time.monotonic() + BUDGET_S if BUDGET_S else None
        ok = bool(found) and backfill_universe(conn, found, backfill.TIMEFRAMES, stop_at)
        store_closes(conn)  # what the volume holds, even after a failed fetch
        return 0 if ok and not failed else 1


if __name__ == "__main__":
    sys.exit(main())
