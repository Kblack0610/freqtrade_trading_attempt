#!/usr/bin/env python3
"""Hourly price-data backfill into LAB_RESULTS/data/<exchange>, with its coverage in data_coverage.

Per exchange and timeframe, using Freqtrade's own download-data:
- a series that has not reached the exchange's oldest candle gets a prepend pass from PREPEND_FROM,
  or from its timeframe's PREPEND_FLOORS date (1m from 2024: a full 1m history is about 30x the 30m
  one for a few scalping strategies); one call reaches the listing date or the floor;
- then every series gets an append pass up to now. Prepend drops a series' newest candle, so the
  append always runs after it.
A series is marked oldest_reached when a prepend pass leaves its first candle where it was (the
listing date, or the floor), and is never prepended again. A series with no candles yet whose exchange
publishes that history in bulk (OKX 1m, lab/crypto/archive.py) takes it from there first, so the prepend pass
has little or nothing left to page through.

A run of flat, zero-volume candles lasting HALT_DAYS or more is dropped from every served series after its
downloads: an exchange pads a suspended market that way (binanceus 1d across its USD suspension, 2023-07-15 to
2025-02-18, while its 1h serves nothing there), and a backtest on the padding trades a frozen price as if the market
were open. Dropped, the halt is a gap, as it already is on the timeframes the exchange leaves empty.

A timeframe the exchange does not serve (coinbase 4h) is built from the longest served one that divides
it (1h) after each run, and inherits that series' oldest_reached.

Besides each exchange's whitelist, it fetches the informative pairs strategies name in their source
(`declared_informative`, e.g. multi_tf's ETH/BTC 1h), at the timeframe each names, with {stake} resolved to the
exchange's stake currency. The whitelist stays the trading universe: analyze.py's whitelist, chunk digests and
coverage gate read only it.

An exchange with no OHLCV history (FORWARD_EXCHANGES, i.e. Kraken, which serves only its newest
720 candles) takes its past from the exchange's published archive (lab/crypto/archive.py), once per series,
and is collected forward instead: each run fetches those candles through ccxt and merges
them into the same Freqtrade files. A run at least every 12 hours keeps 1m gap-free (60 hours for 5m). These are the
candles the live bots trade on, and nothing else has them until the next quarterly archive, so the files are kept
forever. Raw trades (Freqtrade's --dl-trades) do not scale here: Kraken BTC/USD prints about 300k
trades a day, and every run reloads and re-converts the whole trades file.

Exchanges run in parallel, since each has its own rate limit. Exits 1 if any download call
failed; coverage is still written for whatever is on disk.
"""

import ast
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Protocol

import ccxt
import pandas as pd
import pyarrow as pa
from freqtrade.data.converter import clean_ohlcv_dataframe, ohlcv_to_dataframe
from freqtrade.data.history.datahandlers.featherdatahandler import FeatherDataHandler
from freqtrade.enums import CandleType
from freqtrade.exchange import timeframe_to_seconds
from freqtrade.exchange.common import API_RETRY_COUNT, calculate_backoff
from freqtrade.misc import pair_to_filename

from lab.crypto import archive
from lab.core.db import connect

REPO = Path(os.environ.get("REPO", "/repo"))
RESULTS = Path(os.environ.get("LAB_RESULTS", "/lab"))
EXCHANGES = os.environ.get("BACKFILL_EXCHANGES", "binanceus coinbase kraken").split()
TIMEFRAMES = os.environ.get("TIMEFRAMES", "1m 5m 15m 30m 1h 4h 1d").split()
FORWARD_EXCHANGES = set(os.environ.get("FORWARD_EXCHANGES", "kraken").split())
PREPEND_FROM = os.environ.get("PREPEND_FROM", "20150101")
PREPEND_FLOORS = dict(f.split("=", 1) for f in os.environ.get("PREPEND_FLOORS", "1m=20240101").split())
# Measured on the lab PVC 2026-11-12: halts pad 93 days (okx 2019-10 to 2020-01), 585 (binanceus 1d, USD suspension)
# and 1517 (binanceus XRP/USD 1d, 2021-01 to 2025-03); the longest flat run in a market that was open is 4.7 days
# (binanceus' launch week, 2019-09).
HALT_DAYS = float(os.environ.get("HALT_DAYS", "7"))
# Freqtrade lines worth keeping in the job log; the rest is progress bars and config chatter.
KEEP = re.compile(r"Downloaded data for| - (ERROR|WARNING) - ")
SKIP = re.compile(r"not officially supported")


class Freqtrade(Protocol):
    def download(self, exchange: str, args: list[str]) -> bool: ...
    def timeframes(self, exchange: str) -> list[str]: ...
    def recent(self, exchange: str, pair: str, timeframe: str) -> list[list]: ...
    def archive(self, exchange: str) -> zipfile.ZipFile | None: ...
    def bulk(self, exchange: str, pair: str, timeframe: str) -> pd.DataFrame | None: ...


def datadir(exchange: str) -> Path:
    return RESULTS / "data" / exchange


class Cli:
    """The real thing: one freqtrade process per download, ccxt for the newest candles."""

    def __init__(self, sleep=time.sleep):
        self._ccxt: dict[str, ccxt.Exchange] = {}  # one per exchange, each used only by its own thread
        self._sleep = sleep
        self._down: set[str] = set()  # exchanges whose fetch ran out of retries this run

    def _base(self, exchange: str) -> list[str]:
        ud = REPO / "user_data"
        return ["--userdir", str(ud), "-c", str(ud / "config.base.json"), "-c", str(ud / "exchanges" / f"{exchange}.json")]

    def download(self, exchange: str, args: list[str]) -> bool:
        cmd = ["freqtrade", "download-data", *self._base(exchange), "--datadir", str(datadir(exchange)), *args]
        p = subprocess.run(cmd, capture_output=True, text=True)
        lines = (p.stdout + p.stderr).splitlines()
        errors = [line for line in lines if " - ERROR - " in line]
        for line in lines:
            if KEEP.search(line) and not SKIP.search(line):
                print(f"backfill: {exchange}: {line.split(' - ', 3)[-1]}", flush=True)
        if p.returncode:
            print(f"backfill: {exchange}: download-data exit {p.returncode}: " + " | ".join(lines[-3:]), flush=True)
        return p.returncode == 0 and not errors

    def _client(self, exchange: str) -> ccxt.Exchange:
        if exchange not in self._ccxt:
            self._ccxt[exchange] = getattr(ccxt, exchange)({"enableRateLimit": True})
        return self._ccxt[exchange]

    def timeframes(self, exchange: str) -> list[str]:
        """ccxt's static list, the one freqtrade list-timeframes prints, with no network call."""
        return list(self._client(exchange).timeframes or {})

    def recent(self, exchange: str, pair: str, timeframe: str) -> list[list]:
        """The newest candles the exchange serves, as ccxt [ms, open, high, low, close, volume] rows.

        A network error (timeout, rate limit, exchange down) is retried API_RETRY_COUNT times, waiting
        freqtrade's calculate_backoff before each retry, so one Kraken timeout no longer fails the hourly job
        (ar-6380). Any other error raises at once. Once one fetch has run out of retries the exchange counts as
        down for the rest of the run: later series get one try each, so an outage costs one backoff, not one per series."""
        retries = 0 if exchange in self._down else API_RETRY_COUNT
        for left in range(retries, -1, -1):
            try:
                return self._client(exchange).fetch_ohlcv(pair, timeframe)
            except ccxt.NetworkError as e:
                if not left:
                    if retries:
                        self._down.add(exchange)
                    raise
                wait = calculate_backoff(left - 1, API_RETRY_COUNT)
                print(f"backfill: {exchange}: {pair} {timeframe}: {type(e).__name__}: {e}; retry in {wait}s, "
                      f"{left} left", flush=True)
                self._sleep(wait)

    def archive(self, exchange: str) -> zipfile.ZipFile | None:
        return zipfile.ZipFile(archive.RangeFile(archive.FULL)) if exchange == "kraken" else None

    def bulk(self, exchange: str, pair: str, timeframe: str) -> pd.DataFrame | None:
        if exchange == "okx" and timeframe == "1m":
            return archive.okx_candles(pair, PREPEND_FLOORS.get(timeframe))
        return None


def exchange_config(exchange: str) -> dict:
    ud = REPO / "user_data"
    return json.loads((ud / "config.base.json").read_text()) | json.loads((ud / "exchanges" / f"{exchange}.json").read_text())


def pairs_of(exchange: str) -> list[str]:
    return exchange_config(exchange)["exchange"]["pair_whitelist"]


def _literal(node: ast.AST | None):
    try:
        return ast.literal_eval(node) if node is not None else None
    except (ValueError, TypeError, SyntaxError):
        return None


def declared_informative(root: Path) -> set[tuple[str, str]]:
    """(pair, timeframe) each strategy file under root names as informative: an @informative(timeframe, asset)
    decorator, or a literal informative_pairs() return. A pair built at run time (self.btc()) or per whitelist pair
    ({base}, {quote}) is left out: those resolve to whitelist pairs, which are fetched anyway."""
    out = set()
    for f in sorted(root.rglob("*.py")):
        try:
            tree = ast.parse(f.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError, OSError) as e:
            print(f"backfill: informative: {f.name}: {type(e).__name__}, skipped", flush=True)
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None)) == "informative":
                args = dict(zip(("timeframe", "asset"), node.args)) | {k.arg: k.value for k in node.keywords}
                tf, asset = _literal(args.get("timeframe")), _literal(args.get("asset"))
                if isinstance(tf, str) and isinstance(asset, str) and asset and not re.search(r"\{(base|quote)\}", asset, re.I):
                    out.add((asset, tf))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "informative_pairs":
                for ret in ast.walk(node):
                    value = _literal(ret.value) if isinstance(ret, ast.Return) else None
                    for t in value if isinstance(value, (list, tuple)) else ():
                        if isinstance(t, (list, tuple)) and len(t) >= 2 and all(isinstance(x, str) for x in t[:2]):
                            out.add((t[0], t[1]))
    return out


def read_pairs(exchange: str) -> set[str]:
    """The pairs a backtest or walk-forward on this venue reads: its whitelist and declared informative pairs. The
    listings' universe (lab/crypto/listings.py) shares the datadir but only lab/crypto/survivorship.py reads it."""
    return {*pairs_of(exchange), *(p for p, _ in informative_of(exchange))}


def informative_of(exchange: str, root: Path | None = None) -> list[tuple[str, str]]:
    """The declared informative pairs on this exchange, {stake} resolved as freqtrade does; one it cannot resolve is skipped."""
    stake = exchange_config(exchange)["stake_currency"]
    out = set()
    for asset, tf in declared_informative(root or REPO / "user_data" / "strategies"):
        try:
            out.add((asset.format(stake=stake, stake_currency=stake).upper(), tf))
        except (KeyError, IndexError, ValueError):
            print(f"backfill: {exchange}: informative {asset} {tf}: cannot resolve, skipped", flush=True)
    return sorted(out)


def series_file(exchange: str, pair: str, timeframe: str) -> Path:
    return datadir(exchange) / f"{pair_to_filename(pair)}-{timeframe}.feather"


class AtomicFeather(FeatherDataHandler):
    """Writes each series to a temp file and renames it over the old one, so a run killed mid-write leaves the old file whole."""

    def _store_dataframe(self, data: pd.DataFrame, filename: Path) -> None:
        tmp = filename.with_name(filename.name + ".tmp")
        super()._store_dataframe(data, tmp)
        os.replace(tmp, filename)


def handler(exchange: str) -> AtomicFeather:
    return AtomicFeather(datadir(exchange))


def readable(path: Path) -> bool:
    """False for a file a killed write left empty or truncated (freqtrade's own download-data writes in place)."""
    try:
        with open(path, "rb") as f:
            pa.ipc.open_file(f)
    except (pa.ArrowException, OSError):
        return False
    return True


def scan(path: Path, timeframe: str) -> dict:
    """First and last candle, row count, and the gaps between them; an unreadable file counts as no candles."""
    out = {"first_ts": None, "last_ts": None, "rows": 0, "gaps": 0, "missing_candles": 0}
    if not path.exists():
        return out
    try:
        ts = pd.read_feather(path, columns=["date"])["date"]
    except (pa.ArrowException, OSError) as e:
        print(f"backfill: {path}: unreadable, counted empty: {type(e).__name__}: {e}", flush=True)
        return out
    if ts.empty:
        return out
    ts = ts.sort_values()
    step = pd.Timedelta(seconds=timeframe_to_seconds(timeframe))
    over = ts.diff().dropna()
    over = over[over > step]
    out.update(first_ts=ts.iloc[0].to_pydatetime(), last_ts=ts.iloc[-1].to_pydatetime(), rows=len(ts),
               gaps=len(over), missing_candles=int(round(sum(o / step - 1 for o in over))))
    return out


def merge_candles(dh, pair: str, tf: str, new: pd.DataFrame) -> None:
    old = dh.ohlcv_load(pair, tf, CandleType.SPOT, fill_missing=False, warn_no_data=False)
    merged = new if old.empty else pd.concat([old, new], ignore_index=True)
    dh.ohlcv_store(pair, tf, clean_ohlcv_dataframe(merged, tf, pair, fill_missing=False, drop_incomplete=False),
                   CandleType.SPOT)


def drop_halts(exchange: str, pair: str, tf: str) -> int:
    """Drop each run of flat, zero-volume candles lasting HALT_DAYS or more; returns how many went."""
    dh = handler(exchange)
    df = dh.ohlcv_load(pair, tf, CandleType.SPOT, fill_missing=False, warn_no_data=False)
    if df.empty:
        return 0
    flat = (df["volume"] == 0) & (df["open"] == df["high"]) & (df["high"] == df["low"]) & (df["low"] == df["close"])
    run = (flat != flat.shift()).cumsum()
    halt = flat & (run.map(run.value_counts()) * timeframe_to_seconds(tf) >= HALT_DAYS * 86400)
    if halt.any():
        dh.ohlcv_store(pair, tf, df[~halt].reset_index(drop=True), CandleType.SPOT)
    return int(halt.sum())


def collect_forward(ft: Freqtrade, exchange: str, pairs: list[str], timeframes: list[str]) -> bool:
    datadir(exchange).mkdir(parents=True, exist_ok=True)
    dh = handler(exchange)
    ok = True
    for pair in pairs:
        for tf in timeframes:
            try:
                # the newest candle is still forming, so it is dropped until the next run
                new = ohlcv_to_dataframe(ft.recent(exchange, pair, tf), tf, pair, fill_missing=False, drop_incomplete=True)
            except Exception as e:
                print(f"backfill: {exchange}: {pair} {tf}: {type(e).__name__}: {e}", flush=True)
                ok = False
                continue
            merge_candles(dh, pair, tf, new)
    return ok


def import_archive(z: zipfile.ZipFile, exchange: str, series: list[tuple[str, str]]) -> set[tuple[str, str]]:
    """Merge the archive into these series; returns the ones it finished. A pair the archive lacks has nothing older."""
    datadir(exchange).mkdir(parents=True, exist_ok=True)
    dh = handler(exchange)
    done = set()
    for pair, tf in series:
        try:
            new = archive.candles(z, pair, tf, PREPEND_FLOORS.get(tf))
            if new is not None and not new.empty:
                merge_candles(dh, pair, tf, new)
            done.add((pair, tf))
        except Exception as e:
            print(f"backfill: {exchange}: archive {pair} {tf}: {type(e).__name__}: {e}", flush=True)
    return done


def import_bulk(ft: Freqtrade, exchange: str, pair: str, tf: str) -> None:
    """A failure here only costs time: the prepend pass that follows pages the same history from the API."""
    try:
        new = ft.bulk(exchange, pair, tf)
    except Exception as e:
        print(f"backfill: {exchange}: bulk {pair} {tf}: {type(e).__name__}: {e}", flush=True)
        return
    if new is not None and not new.empty:
        datadir(exchange).mkdir(parents=True, exist_ok=True)
        merge_candles(handler(exchange), pair, tf, new)
        print(f"backfill: {exchange}: bulk {pair} {tf}: {len(new)} candles", flush=True)


def source_of(tf: str, served: list[str]) -> str | None:
    """The longest served timeframe that divides tf, which tf can be built from."""
    secs = timeframe_to_seconds(tf)
    fits = [s for s in served if timeframe_to_seconds(s) < secs and secs % timeframe_to_seconds(s) == 0]
    return max(fits, key=timeframe_to_seconds, default=None)


def derive(exchange: str, pair: str, src: str, tf: str) -> None:
    """Rebuild one series from its source series; a last bucket the source has not finished is left out."""
    dh = handler(exchange)
    old = dh.ohlcv_load(pair, src, CandleType.SPOT, fill_missing=False, warn_no_data=False)
    if old.empty:
        return
    new = archive.resample(old[archive.COLS], tf)
    if old["date"].iloc[-1] + pd.Timedelta(src) < new["date"].iloc[-1] + pd.Timedelta(tf):
        new = new.iloc[:-1]
    dh.ohlcv_store(pair, tf, clean_ohlcv_dataframe(new, tf, pair, fill_missing=False, drop_incomplete=False),
                   CandleType.SPOT)


def reached(prior: dict | None, first_ts: dt.datetime | None, prepended: bool) -> bool:
    if prior and prior["oldest_reached"]:
        return True
    return prepended and prior is not None and prior["first_ts"] is not None and first_ts == prior["first_ts"]


UPSERT = """
INSERT INTO data_coverage (exchange, pair, timeframe, first_ts, last_ts, rows, gaps, missing_candles,
                           oldest_reached, updated_at)
VALUES (%(exchange)s, %(pair)s, %(timeframe)s, %(first_ts)s, %(last_ts)s, %(rows)s, %(gaps)s,
        %(missing_candles)s, %(oldest_reached)s, now())
ON CONFLICT (exchange, pair, timeframe) DO UPDATE SET
    first_ts = EXCLUDED.first_ts, last_ts = EXCLUDED.last_ts, rows = EXCLUDED.rows, gaps = EXCLUDED.gaps,
    missing_candles = EXCLUDED.missing_candles, oldest_reached = EXCLUDED.oldest_reached, updated_at = now()
"""


def backfill_exchange(ft: Freqtrade, conn, exchange: str, pairs: list[str], timeframes: list[str],
                      informative: list[tuple[str, str]] = ()) -> bool:
    """pairs at every timeframe, plus each (pair, timeframe) in informative at its own one."""
    prior = {(p, tf): {"first_ts": f, "oldest_reached": r} for p, tf, f, r in conn.execute(
        "SELECT pair, timeframe, first_ts, oldest_reached FROM data_coverage WHERE exchange = %s", (exchange,))}
    for p, tf in list(prior):
        if (f := series_file(exchange, p, tf)).exists() and not readable(f):
            # a truncated file loads as empty, so its history is fetched again from the start
            print(f"backfill: {exchange}: {p} {tf}: {f.name} is unreadable, fetched again", flush=True)
            f.unlink()
            del prior[p, tf]
    ok = True
    prepended: set[tuple[str, str]] = set()
    supported = set(ft.timeframes(exchange))
    tfs = [tf for tf in timeframes if tf in supported]
    derived = {tf: src for tf in timeframes if tf not in supported and (src := source_of(tf, tfs))}
    for tf, src in derived.items():
        print(f"backfill: {exchange}: no {tf} candles on this exchange, built from {src}", flush=True)
    at = {tf: list(pairs) for tf in timeframes}
    for p, tf in informative:
        for t in (tf, derived.get(tf)):  # a derived series needs its source series too
            if t in at and p not in at[t]:
                at[t].append(p)
        if tf not in at:
            print(f"backfill: {exchange}: informative {p} {tf}: {tf} is not in TIMEFRAMES, skipped", flush=True)
    if skipped := [tf for tf in timeframes if tf not in supported and tf not in derived]:
        print(f"backfill: {exchange}: no {' '.join(skipped)} candles on this exchange, skipped", flush=True)
    archived: set[tuple[str, str]] = set()
    if exchange in FORWARD_EXCHANGES:
        todo = [(p, tf) for tf in tfs for p in at[tf] if not prior.get((p, tf), {}).get("oldest_reached")]
        if todo:
            try:
                z = ft.archive(exchange)
            except Exception as e:
                print(f"backfill: {exchange}: archive: {type(e).__name__}: {e}", flush=True)
                z, ok = None, False
            if z:
                archived = import_archive(z, exchange, todo)
                ok = len(archived) == len(todo)
        ok = all([collect_forward(ft, exchange, at[tf], [tf]) for tf in tfs]) and ok
    else:
        for tf in tfs:
            todo = [p for p in at[tf] if not prior.get((p, tf), {}).get("oldest_reached")]
            for p in todo:
                if prior.get((p, tf), {}).get("first_ts") is None:
                    import_bulk(ft, exchange, p, tf)
            if todo:
                if ft.download(exchange, ["--prepend", "--timerange", f"{PREPEND_FLOORS.get(tf, PREPEND_FROM)}-", "-t", tf, "--pairs", *todo]):
                    prepended.update((p, tf) for p in todo)
                else:
                    ok = False
            ok = ft.download(exchange, ["-t", tf, "--pairs", *at[tf]]) and ok
    for tf in tfs:
        for p in at[tf]:
            if n := drop_halts(exchange, p, tf):
                print(f"backfill: {exchange}: {p} {tf}: dropped {n} halted candles", flush=True)
    for tf, src in derived.items():
        for p in at[tf]:
            derive(exchange, p, src, tf)
    series = [(p, tf) for tf in tfs for p in at[tf]]

    rows = []
    for pair, tf in series:
        r = scan(series_file(exchange, pair, tf), tf)
        r.update(exchange=exchange, pair=pair, timeframe=tf,
                 oldest_reached=(pair, tf) in archived or reached(prior.get((pair, tf)), r["first_ts"], (pair, tf) in prepended))
        rows.append(r)
    done_at = {(r["pair"], r["timeframe"]): r["oldest_reached"] for r in rows}
    for tf, src in derived.items():
        for pair in at[tf]:
            r = scan(series_file(exchange, pair, tf), tf)
            r.update(exchange=exchange, pair=pair, timeframe=tf, oldest_reached=done_at[pair, src])
            rows.append(r)
            series.append((pair, tf))
    with conn.transaction():
        conn.cursor().executemany(UPSERT, rows)
        # A pair or timeframe dropped from the config is no longer backfilled; its row would only look stale.
        keep = [f"{p}|{tf}" for p, tf in series]
        conn.execute("DELETE FROM data_coverage WHERE exchange = %s AND NOT (pair || '|' || timeframe = ANY(%s))",
                     (exchange, keep))
    done = sum(r["oldest_reached"] for r in rows)
    newest = max((r["last_ts"] for r in rows if r["last_ts"]), default=None)
    print(f"backfill: {exchange}: {len(rows)} series, {done} at the oldest candle, newest {newest}, ok={ok}", flush=True)
    return ok


def run_one(ft: Freqtrade, exchange: str) -> bool:
    try:
        with connect(autocommit=True) as conn:
            return backfill_exchange(ft, conn, exchange, pairs_of(exchange), TIMEFRAMES, informative_of(exchange))
    except Exception as e:  # one exchange's outage must not hide the others' results
        print(f"backfill: {exchange}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        return False


def main(ft: Freqtrade | None = None) -> int:
    ft = ft or Cli()
    with ThreadPoolExecutor(max_workers=len(EXCHANGES)) as pool:
        results = dict(zip(EXCHANGES, pool.map(lambda ex: run_one(ft, ex), EXCHANGES)))
    failed = [ex for ex, ok in results.items() if not ok]
    if failed:
        print(f"backfill: download failures on {' '.join(failed)}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
