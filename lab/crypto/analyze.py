#!/usr/bin/env python3
"""Nightly analysis: every strategy on every exchange's full price history, and what follows from it.

1. Strategies: every file the resolver finds under user_data/strategies, with its hash, into
   `strategies`.
2. Backtests: each strategy x exchange over its whole history, one chunk per past calendar year and per month of the
   current year, run in
   parallel (up to ANALYZE_WORKERS freqtrade processes, fewer when their estimated memory would pass
   ANALYZE_MEMORY_GB: a year of 1m candles needs about four times a year of 5m). A chunk is cached by its cache_key (strategy file,
   config files, Freqtrade version, range, and a digest of that year's candles at the strategy's timeframe):
   past years and past months run once, again only when their candles change (Kraken's quarterly archive lands after
   its year ends), and only the current month reruns each night. On January 1 the year just ended becomes one chunk,
   which replaces its months.
   Its trades go to `backtest_trades`. A chunk starts from the config's wallet, so a long history is
   many short compounding runs chained by their daily returns, not one run that compounds for years.
3. Bias: lookahead-analysis and recursive-analysis per strategy, rerun when its file hash changes.
4. Derived, rebuilt in one transaction from the stored trades: daily returns, metrics over 30d, 90d,
   180d, 365d and all (with bootstrap intervals and the deflated Sharpe across every strategy x
   exchange), Monte Carlo estimates, BTC regimes, and correlation with the strategies the league runs.
   Then lab/crypto/volatility.py scores HAR against plain variance forecasts per venue and pair (`vol_scores`, `vol_verdict`).
5. Drift: each league bot's strategy backtested on its exchange over the time the bot has run, set
   against the bot's dry-run trades in `drift`, and trade by trade in `reconcile`.
6. The book: lab/crypto/confidence.py gates the system against the trial register, lab/crypto/book.py and
   lab/crypto/mixtures.py rebuild the book, and `diagnostics` writes the system's checks (realised against expected vol,
   forecast mean absolute value, turnover against the speed limit, cost in SR, minimum position) into
   `system_diagnostics`, with the thresholds in lab/core/gates.toml [diagnostics].

Returns are marked to each day's close (metrics.marked_returns); a trade still open at a chunk's end is closed there.
A year with no candles in the data (binanceus has none from 2023-07 to 2025-02, when its USD pairs were
suspended) is stored as empty, never retried, and is not a failure. So is a chunk freqtrade has nothing to run in for
a reason no retry changes (`nothing_to_run`): its warm-up eats every candle, or the venue's API serves fewer candles
than the warm-up, which freqtrade refuses on Kraken (720) for a strategy it could never start live there.
Shards: with ANALYZE_SHARDS above 1 the run is an Indexed Job, each pod's JOB_COMPLETION_INDEX its shard. A strategy x
exchange (its chunks, its bias checks) belongs to one shard by a hash of its names (`shard_of`), so
every pod plans the same split. Each pod runs its share of steps 2 and 3 and records an `analysis_shard` row named
ANALYZE_JOB#index; the pod that finishes last (under an advisory lock) runs steps 4 to 6 and records the night's
`analysis` row, its chunk counts summed over the shards. A drift backtest belongs to its bot's strategy x exchange.
A shard killed before it records leaves no `analysis` row for the night: rerun the Job, finished chunks are cached.
A run starts no backtest, bias check or drift backtest after ANALYZE_BUDGET_S seconds from its Job's first shard start
(0: no limit), so a backlog longer than the job's deadline still ends in a recorded run with steps 4 to 6; the chunks
it left (`chunks_left`) run the next night, the stored ones skipped by cache_key.
Exits 1 when more than a tenth of the chunks run this time failed, or on a crash.

`python lab/crypto/analyze.py bias-one <lookahead|recursive> <strategy> [--strategy-path DIR]` runs one bias
check and prints one BIAS_RESULT line; the main run calls it as a subprocess per check.
"""

import datetime as dt
import hashlib
import itertools
import json
import math
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Iterable
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from typing import Protocol

import pandas as pd
from psycopg.types.json import Jsonb

from lab.core.consts import REPO_ENV as REPO, RESULTS, SHARD
from lab.inputs import calls
from lab import metrics
from lab.core import config as core_config, risk
from lab.crypto import book, bot, confidence, diagnostics, diversity, mixtures, universe, variations, volatility
from lab.core.db import Reconnecting, close_shard
from lab.core.util import finite, utc

REVISION = os.environ.get("TRADER_REVISION", "dev")  # the commit the image was built from; its registry tag is sha-<7 chars>
USER_DATA = REPO / "user_data"
EXCHANGES = os.environ.get("ANALYZE_EXCHANGES", "binanceus coinbase").split()
ONLY = set(os.environ.get("ANALYZE_STRATEGIES", "").split())
WORKERS = int(os.environ.get("ANALYZE_WORKERS", "6"))
SHARDS = int(os.environ.get("ANALYZE_SHARDS", "1"))  # pods the backtests split over (module docstring, Shards)
JOB = os.environ.get("ANALYZE_JOB", "")  # the Job's name, shared by its shards; unset: the night's date
# What the freqtrade processes in flight may hold together, under the pod's memory limit with room for this one.
MEMORY_GB = float(os.environ.get("ANALYZE_MEMORY_GB", "10"))
BIAS_EXCHANGE = os.environ.get("BIAS_EXCHANGE", "binanceus")
LOOKAHEAD_DAYS = int(os.environ.get("LOOKAHEAD_DAYS", "120"))
# A slow timeframe's window grows to this many candles: 120 daily candles hold too few entries for the check.
LOOKAHEAD_CANDLES = int(os.environ.get("LOOKAHEAD_CANDLES", "900"))
RECURSIVE_DAYS = int(os.environ.get("RECURSIVE_DAYS", "30"))
RECURSIVE_TOL = float(os.environ.get("RECURSIVE_TOL", "0.001"))  # relative change still called converged
# A forecast's warm-up shift is in forecast points against the run with the longest history, never a percent: a percent
# of a forecast near 0 is large and moves no position. The tolerance is Carver's average absolute forecast (10) times the
# strategy's position-inertia buffer (10% without one), the buffer's width in points, so a warm-up inside it cannot move
# a position past the buffer. The reference must read at least REFERENCE_SPANS times the warm-up to be converged itself.
FORECAST_AVERAGE = 10.0
FORECAST_BUFFER = 0.1
REFERENCE_SPANS = 2
REGIME_EXCHANGE = os.environ.get("REGIME_EXCHANGE", "coinbase")
CHUNK_TIMEOUT = int(os.environ.get("CHUNK_TIMEOUT", "3600"))
BUDGET_S = float(os.environ.get("ANALYZE_BUDGET_S", "0"))  # under the job's deadline by CHUNK_TIMEOUT and steps 4 to 6
MAX_ATTEMPTS = 3
WINDOWS = {"30d": 30, "90d": 90, "180d": 180, "365d": 365, "all": None}
OVERFIT_BLOCKS = 16  # CSCV splits: C(16, 8) = 12,870 in-sample halves
HORIZONS = (30, 90)
ESTIMATE_BASIS, ESTIMATE_MIN_DAYS = 365, 180
CORR_DAYS, CORR_MIN_DAYS = 365, 60
FAIL_SHARE = 0.10
# A task's peak memory grows with the candles it loads. Measured in the image (2026-11-05): a year of 5m on
# 10 pairs peaks at 1.1 GB, a year of 1m on 10 pairs at 4.0 GB.
TASK_BASE_GB, GB_PER_MCANDLE = 0.4, 0.69
BIAS_LOAD = 2  # lookahead-analysis keeps the full frame and a sliced copy per signal
NO_DATA = "no candles in this period"



def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def shard_of(strategy: str, exchange: str, shards: int) -> int:
    """The shard a strategy x venue runs in: stable across pods and runs, so each plans the same split."""
    return int(sha256(f"{strategy} {exchange}".encode())[:8], 16) % shards



def config_files(exchange: str, strategy: str | None = None) -> list[Path]:
    """The base and venue files, then the strategy's family config (lab/crypto/bot.py strategy_configs). The family
    config is not in config_digest: generate.py writes its contents into the strategy file, whose hash keys the cache."""
    return [USER_DATA / "config.base.json", USER_DATA / "exchanges" / f"{exchange}.json",
            *(bot.strategy_configs(USER_DATA, strategy) if strategy else [])]


def wallet() -> float:
    return float(json.loads((USER_DATA / "config.base.json").read_text()).get("dry_run_wallet", 1000))


@cache
def pair_list(exchange: str) -> tuple[str, ...]:
    """The venue's whitelist in its file order."""
    return tuple(json.loads((USER_DATA / "exchanges" / f"{exchange}.json").read_text())["exchange"]["pair_whitelist"])


def whitelist(exchange: str) -> frozenset[str]:
    return frozenset(pair_list(exchange))


def pair_count(exchange: str) -> int:
    return len(whitelist(exchange))


def lookahead_days(timeframe: str | None) -> int:
    from freqtrade.exchange import timeframe_to_seconds

    return max(LOOKAHEAD_DAYS, math.ceil(LOOKAHEAD_CANDLES * timeframe_to_seconds(timeframe or "5m") / 86400))


def task_gb(exchange: str, timeframe: str | None, days: int, load: float = 1, pairs: int | None = None) -> float:
    """pairs: a run over other pairs than the venue's whitelist (lab/crypto/survivorship.py)."""
    from freqtrade.exchange import timeframe_to_seconds

    candles = (pair_count(exchange) if pairs is None else pairs) * days * 86400 / timeframe_to_seconds(timeframe or "5m")
    return TASK_BASE_GB + GB_PER_MCANDLE * load * candles / 1e6


class Budget:
    """Lets tasks run while their estimated memory together stays within a total. A task estimated above
    the total runs alone, so nothing waits forever. Counts whole MB: float GB left a residue after every
    task finished, so a task clamped to the total waited for an exact zero that never came."""

    def __init__(self, total: float):
        self.total_mb, self.used_mb, self.waiting = round(total * 1024), 0, 0
        self.cv = threading.Condition()

    @property
    def used(self) -> float:
        return self.used_mb / 1024

    @contextmanager
    def hold(self, gb: float):
        mb = min(round(gb * 1024), self.total_mb)
        with self.cv:
            self.waiting += 1
            self.cv.notify_all()
            self.cv.wait_for(lambda: self.used_mb + mb <= self.total_mb)
            self.waiting -= 1
            self.used_mb += mb
        try:
            yield
        finally:
            with self.cv:
                self.used_mb -= mb
                self.cv.notify_all()


def config_digest(exchange: str) -> str:
    """The digests of both config files a run on this exchange loads."""
    return "".join(sha256(p.read_bytes()) for p in config_files(exchange))


class MarketsUnavailable(Exception):
    """The venue's markets could not be loaded, so the pairs a run would use are unknown."""


_dropped: dict[str, tuple[str, ...] | MarketsUnavailable] = {}


def _load_dropped(exchange: str) -> tuple[str, ...]:
    """The whitelist pairs freqtrade's pairlist leaves out over the venue's live markets, through the same
    PairListManager a backtest builds."""
    from freqtrade.configuration import Configuration
    from freqtrade.enums import RunMode
    from freqtrade.plugins.pairlistmanager import PairListManager
    from freqtrade.resolvers import ExchangeResolver

    cfg = Configuration.from_files([str(p) for p in config_files(exchange)])
    cfg["runmode"] = RunMode.BACKTEST
    pl = PairListManager(ExchangeResolver.load_exchange(cfg, validate=False, load_leverage_tiers=False), cfg)
    pl.refresh_pairlist()
    return tuple(sorted(whitelist(exchange) - set(pl.whitelist)))


def dropped_pairs(exchange: str) -> tuple[str, ...]:
    """The whitelist pairs a run on this venue leaves out because the venue no longer lists them (KuCoin's XMR/USDT
    from 2026-11-30, tr-503). Loaded once per process; a failure is kept too, so a venue that is down is asked once,
    and raises MarketsUnavailable on every call."""
    if exchange not in _dropped:
        try:
            _dropped[exchange] = _load_dropped(exchange)
        except Exception as e:
            _dropped[exchange] = MarketsUnavailable(f"{exchange} markets: {type(e).__name__}: {e}")
    got = _dropped[exchange]
    if isinstance(got, MarketsUnavailable):
        raise got
    return got


def pair_part(exchange: str) -> list:
    """The key part for the pairs a run leaves out: none when it runs the whole whitelist, so those keys are the
    ones stored before this part existed (config_digest already pins the whitelist)."""
    dropped = dropped_pairs(exchange)
    return [{"dropped": list(dropped)}] if dropped else []


def chunk_key(file_hash: str, exchange: str, start: dt.date, end: dt.date, ft_version: str, candles: str,
              digest: str | None = None) -> str:
    """digest is config_digest(exchange), for a caller keying many chunks of one venue."""
    parts = [file_hash, digest or config_digest(exchange), ft_version, exchange, str(start), str(end), candles]
    return sha256(json.dumps(parts + pair_part(exchange), sort_keys=True).encode())


def candle_digests(exchange: str, timeframe: str, by: str, today: dt.date | None = None) -> dict:
    """A digest of the whitelisted pairs' candles at this timeframe per chunks() chunk, keyed by its start date
    (by="chunk", which needs today: each past year whole, then each month of today's year), or per UTC date
    (by="day"). A past year's digest is the one its chunk was stored with before months, so those keys did not move.
    Informative timeframes a strategy also loads are not covered."""
    from freqtrade.misc import pair_to_filename

    out = {}
    for pair in sorted(whitelist(exchange)):
        path = RESULTS / "data" / exchange / f"{pair_to_filename(pair)}-{timeframe}.feather"
        if not path.exists():
            continue
        df = pd.read_feather(path)
        d = df["date"].dt
        if by == "day":
            groups = iter(df.groupby(d.date))
        else:
            assert by == "chunk" and today is not None, 'by="chunk" needs today'
            past = d.year < today.year
            groups = itertools.chain(
                ((dt.date(int(y), 1, 1), rows) for y, rows in df[past].groupby(d.year[past])),
                ((dt.date(today.year, int(m), 1), rows) for m, rows in df[~past].groupby(d.month[~past])))
        for k, rows in groups:
            out.setdefault(k, hashlib.sha256()).update(
                pair.encode() + pd.util.hash_pandas_object(rows, index=False).values.tobytes())
    return {k: h.hexdigest() for k, h in out.items()}


def detail_coverage(exchange: str, timeframe: str, start: dt.date, end: dt.date) -> str | None:
    """Require intrabar candles over the window for at least one whitelist pair. A pair with gaps (or no file) does not
    fail the replay: the first sorted pair alone decided 348 of 463 SystemD/DevilStra folds (tr-630), and an
    illiquid pair's 1m history is never whole. Only a window no pair covers cannot replay."""
    from freqtrade.exchange import timeframe_to_seconds
    from freqtrade.misc import pair_to_filename

    step = timeframe_to_seconds(timeframe)
    expected = pd.date_range(pd.Timestamp(start, tz="UTC"), pd.Timestamp(end, tz="UTC"),
                             freq=pd.Timedelta(seconds=step), inclusive="left")
    first = None
    for pair in sorted(whitelist(exchange)):
        path = RESULTS / "data" / exchange / f"{pair_to_filename(pair)}-{timeframe}.feather"
        if not path.exists():
            first = first or f"missing {timeframe} candles for {pair}"
            continue
        dates = pd.DatetimeIndex(pd.to_datetime(pd.read_feather(path, columns=["date"])["date"], utc=True))
        if expected.isin(dates).all():
            return None
        first = first or f"incomplete {timeframe} candles for {pair} over {start} to {end}"
    return first or f"missing {timeframe} candles"


def span_digest(days: dict[dt.date, str], start: dt.date, end: dt.date) -> str:
    """One digest over candle_digests(by="day") from start up to, not including, end."""
    return sha256("".join(f"{d}{h}" for d, h in sorted(days.items()) if start <= d < end).encode())


def digest_key(start: dt.date, today: dt.date) -> dt.date:
    """The candle_digests(by="chunk") key of a chunk starting at start: its year's for a past year (a FreqAI chunk may
    start inside it), else its month's."""
    return dt.date(start.year, 1, 1) if start.year < today.year else start.replace(day=1)


def chunks(first: dt.date, today: dt.date) -> list[tuple[dt.date, dt.date]]:
    """Calendar years from the first candle's year up to last year, then each month of the current year from the
    first candle's month, the current month ending today. Only the current month's key moves each night, so a night
    reruns about a month per series instead of the year to date."""
    out = [(dt.date(y, 1, 1), dt.date(y + 1, 1, 1)) for y in range(first.year, today.year)]
    for m in range(first.month if first.year == today.year else 1, today.month + 1):
        start = dt.date(today.year, m, 1)
        end = min(dt.date(today.year + m // 12, m % 12 + 1, 1), today)
        if end > start:
            out.append((start, end))
    return out


class Runner(Protocol):
    def version(self) -> str: ...
    def discover(self) -> list[dict]: ...
    def backtest(self, strategy: str, exchange: str, start: dt.date, end: dt.date, overlay: dict | None = None) -> dict: ...
    def bias(self, kind: str, strategy: str) -> dict: ...


def _errors(text: str) -> str:
    lines = text.splitlines()
    bad = [ln.split(" - ERROR - ", 1)[-1] for ln in lines if " - ERROR - " in ln or "Error" in ln]
    return " | ".join(bad[-3:] or lines[-3:])[:800]


NO_CANDLES_LEFT = "no candles left after the strategy's warm-up"
# freqtrade's Exchange.validate_required_startup_candles, on a venue whose OHLCV API has no history (Kraken)
WARMUP_REFUSED = re.compile(r"This strategy requires \d+ candles to start, which is more than \(\d+ candles\) the amount")


# an informative pair with no candles in the chunk's window: Kraken serves ~720 candles, so its older years (and a
# venue's pre-listing years) hold none; the 2026-11-28 analysis failed 26 multi_tf chunks on it
INFORMATIVE_EMPTY = re.compile(r"ValueError: Informative dataframe for \([^)]*\) is empty\.")


def nothing_to_run(out: str) -> str | None:
    """Why a failed freqtrade backtest had nothing to run, when no retry changes it, else None: no candles in the
    period, none left once the warm-up is taken from the data's start, an informative pair with no candles in the window, or a warm-up longer than the one OHLCV call a
    history-less venue serves, which freqtrade refuses before it loads any data. Each is freqtrade's whole message,
    since a crash can follow a per-pair "No data found for (pair, ...)" warning."""
    if "No data found. Terminating." in out:
        return NO_DATA
    if "No data left after adjusting for startup candles." in out:
        return NO_CANDLES_LEFT
    if m := INFORMATIVE_EMPTY.search(out):
        return m.group(0)
    return _errors(out) if WARMUP_REFUSED.search(out) else None


def load_error(source: str, name: str) -> str | None:
    """freqtrade loads a strategy by name only from a file containing the literal `class <name>(`, so a space before the paren imports fine yet never loads."""
    return None if f"class {name}(" in source else f"freqtrade cannot load it by name: write `class {name}(` with no space"


class Cli:
    """The real thing: freqtrade subprocesses, so one strategy's crash or leak stays in its process."""

    def version(self) -> str:
        import freqtrade
        return freqtrade.__version__

    def discover(self) -> list[dict]:
        from freqtrade.configuration import Configuration
        from freqtrade.resolvers import StrategyResolver

        cfg = Configuration.from_files([str(p) for p in config_files(BIAS_EXCHANGE)])
        cfg["user_data_dir"] = USER_DATA
        cfg["recursive_strategy_search"] = True
        out = []
        for o in StrategyResolver.search_all_objects(cfg, enum_failed=True, recursive=True):
            loc = Path(o["location"])
            cls = o.get("class")
            name = o.get("name") or loc.stem
            file = str(loc.relative_to(REPO))
            error = "failed to import" if not cls else load_error(loc.read_text(encoding="utf-8"), name)
            out.append({"name": name, "file": file,
                        "file_hash": sha256(loc.read_bytes()),
                        "timeframe": getattr(cls, "timeframe", None) if cls else None,
                        "startup_candle_count": getattr(cls, "startup_candle_count", None) if cls else None,
                        "load_error": error})
        return out

    def backtest(self, strategy: str, exchange: str, start: dt.date, end: dt.date, overlay: dict | None = None,
                 strategy_path: Path | None = None, detail: str | None = None) -> dict:
        """overlay is a config layered last, over both config files (survivorship's pair list). strategy_path puts a folder ahead of
        the repo's, so its copy of the strategy (and params file) loads."""
        from freqtrade.data.btanalysis import load_backtest_data, load_backtest_stats

        t0 = time.monotonic()
        if detail:
            error = detail_coverage(exchange, detail, start, end)
            if error:
                return {"ok": False, "error": error, "duration_s": time.monotonic() - t0}
        with tempfile.TemporaryDirectory(prefix="bt-") as d:
            cmd = ["freqtrade", "backtesting", "--userdir", str(USER_DATA), "--recursive-strategy-search",
                   *[a for p in config_files(exchange, strategy) for a in ("-c", str(p))],
                   "--datadir", str(RESULTS / "data" / exchange), "--strategy", strategy,
                   "--timerange", f"{start:%Y%m%d}-{end:%Y%m%d}", "--export", "trades",
                   "--backtest-directory", d, "--cache", "none"]
            if overlay:
                (Path(d) / "overlay.json").write_text(json.dumps(overlay))
                cmd += ["-c", str(Path(d) / "overlay.json")]
            if strategy_path:
                cmd += ["--strategy-path", str(strategy_path)]
            if detail:
                cmd += ["--timeframe-detail", detail]
            try:
                p = subprocess.run(cmd, capture_output=True, text=True, timeout=CHUNK_TIMEOUT)
            except subprocess.TimeoutExpired:
                return {"ok": False, "error": f"timed out after {CHUNK_TIMEOUT}s", "duration_s": time.monotonic() - t0}
            # freqtrade exits 0 on some errors; the result zip is the proof of a run
            if p.returncode or not list(Path(d).glob("*.zip")):
                out = p.stdout + p.stderr
                why = nothing_to_run(out)
                if why:
                    return {"ok": False, "no_data": True, "error": why, "duration_s": time.monotonic() - t0}
                return {"ok": False, "error": f"exit {p.returncode}: {_errors(out)}", "duration_s": time.monotonic() - t0}
            s = load_backtest_stats(Path(d))["strategy"][strategy]
            trades = load_backtest_data(Path(d), strategy)
            if len(trades):
                trades["orders"] = trades["orders"].map(fills)
        return {"ok": True, "error": None, "duration_s": time.monotonic() - t0, "trades": trades,
                "bt_start": utc(s["backtest_start"]), "bt_end": utc(s["backtest_end"]),
                "start_balance": float(s["starting_balance"]), "final_balance": float(s["final_balance"]),
                "max_drawdown": float(s.get("max_drawdown_account") or 0.0)}

    def bias(self, kind: str, strategy: str) -> dict:
        cmd = [sys.executable, "-m", "lab.crypto.analyze", "bias-one", kind, strategy]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=CHUNK_TIMEOUT)
        except subprocess.TimeoutExpired:
            return {"has_bias": None, "error": f"timed out after {CHUNK_TIMEOUT}s"}
        for line in reversed(p.stdout.splitlines()):
            if line.startswith("BIAS_RESULT "):
                return json.loads(line.removeprefix("BIAS_RESULT "))
        return {"has_bias": None, "error": f"exit {p.returncode}: {_errors(p.stdout + p.stderr)}"}


def bias_one(kind: str, strategy: str, strategy_path: str | None) -> dict:
    """One check in this process. Lookahead: does a signal change when later candles are hidden.
    Recursive: does an indicator still move at the strategy's own startup_candle_count."""
    from freqtrade.commands import Arguments
    from freqtrade.configuration import setup_utils_configuration
    from freqtrade.enums import RunMode
    from freqtrade.optimize.analysis.lookahead_helpers import LookaheadAnalysisSubFunctions as Look
    from freqtrade.optimize.analysis.recursive_helpers import RecursiveAnalysisSubFunctions as Rec
    from freqtrade.resolvers import StrategyResolver
    from freqtrade.util.progress_tracker import get_progress_tracker

    def since(days: int) -> str:
        return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).strftime("%Y%m%d") + "-"

    days = LOOKAHEAD_DAYS if kind == "lookahead" else RECURSIVE_DAYS
    argv = [f"{kind}-analysis", "--userdir", str(USER_DATA), "--recursive-strategy-search", *[a for p in config_files(BIAS_EXCHANGE, strategy) for a in ("-c", str(p))],
            "--datadir", str(RESULTS / "data" / BIAS_EXCHANGE), "--strategy", strategy, "--timerange", since(days)]
    if strategy_path:
        argv += ["--strategy-path", strategy_path]
    helper = Look if kind == "lookahead" else Rec
    try:
        cfg = helper.calculate_config_overrides(setup_utils_configuration(Arguments(argv).get_parsed_arg(), RunMode.UTIL_NO_EXCHANGE))
        objs = [o for o in StrategyResolver.search_all_objects(cfg, enum_failed=False, recursive=True)
                if o["name"] == strategy]
        if not objs:
            return {"has_bias": None, "error": "strategy not found"}
        if kind == "lookahead":  # the window is in candles once the strategy's timeframe is known
            days = lookahead_days(getattr(objs[0]["class"], "timeframe", None))
            cfg["timerange"] = since(days)
        with get_progress_tracker() as progress:
            if kind == "lookahead":
                inst = helper.initialize_single_lookahead_analysis(cfg, objs[0], progress)
            else:
                inst = helper.initialize_single_recursive_analysis(cfg, objs[0], progress)
    except Exception as e:
        return {"has_bias": None, "error": f"{type(e).__name__}: {e}"[:800]}
    if kind == "lookahead":
        a = inst.current_analysis
        detail = {"signals": a.total_signals, "false_entries": a.false_entry_signals, "false_exits": a.false_exit_signals}
        if inst.failed_bias_check:
            return {"has_bias": None, "detail": detail, "error": f"only {a.total_signals} signals in {days} days"}
        return {"has_bias": bool(a.has_bias), "biased_indicators": ", ".join(a.false_indicators) or None, "detail": detail}
    scc = inst._strat_scc
    at_own = {ind: d.get(scc) for ind, d in inst.dict_recursive.items() if ind != "forecast"}
    biased = sorted(ind for ind, v in at_own.items() if v is not None and math.isfinite(v) and abs(v) > RECURSIVE_TOL)
    detail = {"startup_candle_count": scc, "tolerance": RECURSIVE_TOL,
              "diff": {ind: {str(k): v for k, v in d.items()} for ind, d in inst.dict_recursive.items()}}
    pair = inst.pair_to_used
    if "forecast" in inst.full_varHolder.indicators[pair]:
        longest = max(inst.partial_varHolder_array, key=lambda p: (len(p.data[pair]), p.startup_candle))
        candles = longest.data[pair].reset_index(drop=True)
        tol = FORECAST_AVERAGE * float(getattr(objs[0]["class"], "buffer", FORECAST_BUFFER))
        detail |= {"forecast_tolerance": tol, "reference_candles": len(candles)}
        if len(candles) < REFERENCE_SPANS * scc + days:
            return {"has_bias": None, "detail": detail, "error": f"no converged forecast to measure against: the longest"
                    f" run reads {len(candles)} candles, under {REFERENCE_SPANS} x the warm-up of {scc} plus {days} days"}
        try:
            strat = StrategyResolver.load_strategy(dict(cfg))
            shifts = forecast_shifts(lambda df: strat.advise_indicators(df, {"pair": pair})["forecast"], candles,
                                     sorted({*inst._startup_candle, scc}), days)
        except Exception as e:
            return {"has_bias": None, "detail": detail, "error": f"{type(e).__name__}: {e}"[:800]}
        detail["forecast_points"] = {str(k): v for k, v in shifts.items()}
        if shifts[scc] > tol:
            biased.append(f"forecast ({shifts[scc]:.2f} points at {scc}, over {tol:g})")
    return {"has_bias": bool(biased), "biased_indicators": ", ".join(biased) or None, "detail": detail}


def forecast_shifts(forecast, candles: pd.DataFrame, warmups: list[int], days: int) -> dict[int, float]:
    """For each warm-up W, the largest gap in forecast points, over the last `days` candles, between the forecast read
    from only the W candles before it and the one read from all of `candles`; inf where W candles give no forecast. A
    W the history cannot hold before the first of those candles is left out. `forecast` maps candles to a forecast."""
    ref = forecast(candles).to_numpy(dtype=float)
    n = len(candles)
    out = {}
    for w in warmups:
        if n - days - w < 0:
            continue
        gaps = [float(forecast(candles.iloc[t - w:t + 1].reset_index(drop=True)).iloc[-1]) - ref[t]
                for t in range(n - days, n)]
        out[w] = float(max(abs(g) if math.isfinite(g) else math.inf for g in gaps))
    return out


TRADE_COLS = ["pair", "open_date", "close_date", "open_rate", "close_rate", "min_rate", "stake_amount", "max_stake_amount",
              "fee_open", "fee_close", "profit_ratio", "profit_abs", "exit_reason", "enter_tag", "orders"]


def fills(orders: list[dict]) -> list[dict]:
    """A trade's filled orders as backtest_trades.orders keeps them, from freqtrade's export (Order.to_json)."""
    return [{"ts": o["order_filled_timestamp"], "entry": o["ft_is_entry"], "amount": o["amount"], "price": o["safe_price"]}
            for o in orders if o["order_filled_timestamp"]]


def store_chunk(conn, task: dict, res: dict, run_id: int) -> None:
    attempts = MAX_ATTEMPTS if res.get("no_data") else task["attempts"] + 1 if not res["ok"] else 1
    with conn.transaction():
        # every stored chunk of the series this one overlaps: its own last result, the year-to-date chunk its month
        # replaces, or the months a finished year replaces, so no day of the series is counted twice
        conn.execute("DELETE FROM backtest_chunks WHERE strategy = %s AND exchange = %s AND overlay = ''"
                     " AND chunk_start < %s AND chunk_end > %s",
                     (task["strategy"], task["exchange"], task["end"], task["start"]))
        trades = res.get("trades")
        chunk_id = conn.execute(
            "INSERT INTO backtest_chunks (strategy, exchange, overlay, chunk_start, chunk_end, cache_key, ok, attempts,"
            " error, bt_start, bt_end, trades, start_balance, final_balance, max_drawdown, duration_s, run_id,"
            " revision, config_digest, candles)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (task["strategy"], task["exchange"], "", task["start"], task["end"], task["key"], res["ok"], attempts,
             res.get("error"), res.get("bt_start"), res.get("bt_end"), None if trades is None else len(trades),
             res.get("start_balance"), res.get("final_balance"), res.get("max_drawdown"), res.get("duration_s"),
             run_id, REVISION, config_digest(task["exchange"]), task.get("candles"))).fetchone()[0]
        if trades is not None and len(trades):
            with conn.cursor().copy(f"COPY backtest_trades (chunk_id, {', '.join(TRADE_COLS)}) FROM STDIN") as cp:
                for row in trades[TRADE_COLS].itertuples(index=False):
                    cp.write_row([chunk_id, *map(finite, row[:-1]), Jsonb(finite(row[-1]))])


def store_bias(conn, strategy: str, kind: str, file_hash: str, res: dict) -> None:
    conn.execute(
        "INSERT INTO bias_checks (strategy, kind, file_hash, has_bias, biased_indicators, detail, error, checked_at)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, now()) ON CONFLICT (strategy, kind) DO UPDATE SET"
        " file_hash = EXCLUDED.file_hash, has_bias = EXCLUDED.has_bias, biased_indicators = EXCLUDED.biased_indicators,"
        " detail = EXCLUDED.detail, error = EXCLUDED.error, checked_at = now()",
        (strategy, kind, file_hash, res.get("has_bias"), res.get("biased_indicators"),
         Jsonb(finite(res["detail"])) if res.get("detail") is not None else None, res.get("error")))


def sync_strategies(conn, found: list[dict]) -> None:
    with conn.transaction():
        for s in found:
            conn.execute(
                "INSERT INTO strategies (name, file, file_hash, timeframe, startup_candle_count, load_error, seen_at)"
                " VALUES (%(name)s, %(file)s, %(file_hash)s, %(timeframe)s, %(startup_candle_count)s, %(load_error)s, now())"
                " ON CONFLICT (name) DO UPDATE SET file = EXCLUDED.file, file_hash = EXCLUDED.file_hash,"
                " timeframe = EXCLUDED.timeframe, startup_candle_count = EXCLUDED.startup_candle_count,"
                " load_error = EXCLUDED.load_error, seen_at = now()", s)
        names = [s["name"] for s in found]
        # a deleted strategy takes its results with it
        for table in ("strategies", "bias_checks"):
            col = "name" if table == "strategies" else "strategy"
            conn.execute(f"DELETE FROM {table} WHERE NOT ({col} = ANY(%s))", (names,))
        conn.execute("DELETE FROM backtest_chunks WHERE NOT (strategy = ANY(%s)) OR NOT (exchange = ANY(%s))",
                     (names, EXCHANGES))


def coverage(conn) -> dict[tuple[str, str], dt.datetime]:
    """The first candle per exchange x timeframe, once every whitelisted pair is backfilled to its oldest candle.
    A venue still mid-backfill would otherwise run its years on the few pairs done so far and cache them as ok.
    The informative pairs backfill also fetches (ETH/BTC) neither gate nor move it."""
    firsts: dict[tuple[str, str], dict[str, dt.datetime]] = {}
    for ex, tf, pair, f in conn.execute("SELECT exchange, timeframe, pair, first_ts FROM data_coverage "
                                        "WHERE first_ts IS NOT NULL AND oldest_reached"):
        firsts.setdefault((ex, tf), {})[pair] = f
    return {(ex, tf): min(by[p] for p in wl) for (ex, tf), by in firsts.items() if (wl := whitelist(ex)) and wl <= set(by)}


def plan(conn, found: list[dict], first: dict, today: dt.date, ft_version: str) -> tuple[list[dict], int, list[str]]:
    """The chunks to run this time, how many are cached, and why some strategy x exchange is skipped."""
    done = {(s, e, c): (k, ok, n) for s, e, c, k, ok, n in conn.execute(
        "SELECT strategy, exchange, chunk_start, cache_key, ok, attempts FROM backtest_chunks WHERE overlay = ''")}
    todo, cached, skipped = [], 0, []
    digests: dict[tuple[str, str], dict[int, str]] = {}
    for s in found:
        if s["load_error"] or (ONLY and s["name"] not in ONLY):
            continue
        tf = s["timeframe"]
        for ex in EXCHANGES:
            since = first.get((ex, tf))
            if since is None:
                skipped.append(f"{s['name']} on {ex}: {tf} not fully backfilled")
                continue
            try:
                dropped_pairs(ex)
            except MarketsUnavailable as e:
                skipped.append(f"{s['name']} on {ex}: {e}")
                continue
            digest = config_digest(ex)
            if (ex, tf) not in digests:
                digests[ex, tf] = candle_digests(ex, tf, "chunk", today)
            for start, end in chunks(since.date(), today):
                candles = digests[ex, tf].get(digest_key(start, today), "")
                key = chunk_key(s["file_hash"], ex, start, end, ft_version, candles, digest=digest)
                prior = done.get((s["name"], ex, start))
                if prior and prior[0] == key and (prior[1] or prior[2] >= MAX_ATTEMPTS):
                    cached += 1
                    continue
                attempts = prior[2] if prior and prior[0] == key and not prior[1] else 0
                todo.append({"strategy": s["name"], "exchange": ex, "start": start, "end": end, "key": key,
                             "attempts": attempts, "candles": candles, "timeframe": tf})
    # the newest chunks first: they feed every window, so a run cut short still updates the page
    todo.sort(key=lambda t: (-t["start"].toordinal(), t["strategy"], t["exchange"]))
    return todo, cached, skipped


def bias_todo(conn, found: list[dict], first: dict) -> list[tuple[str, str, str]]:
    """The checks to run."""
    have = {(s, k): (h, err, at) for s, k, h, err, at in conn.execute(
        "SELECT strategy, kind, file_hash, error, checked_at FROM bias_checks")}
    week_ago = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=7)
    out = []
    for s in found:
        if s["load_error"] or (ONLY and s["name"] not in ONLY) or (BIAS_EXCHANGE, s["timeframe"]) not in first:
            continue
        for kind in ("lookahead", "recursive"):
            prior = have.get((s["name"], kind))
            if prior and prior[0] == s["file_hash"] and (prior[1] is None or prior[2] > week_ago):
                continue
            out.append((s["name"], kind, s["file_hash"]))
    return out


def drift_todo(conn, found: list[dict], today: dt.date) -> list[dict]:
    """League bots with a live period to compare: from the bot's first sighting or first trade, whichever is earlier."""
    ok = {s["name"]: s for s in found if not s["load_error"]}
    out = []
    for bot, ex, strategy, since in conn.execute(
            "SELECT b.name, b.exchange, b.strategy, least(b.first_seen, min(t.open_date)) FROM bots b"
            " LEFT JOIN bot_trades t ON t.bot = b.name GROUP BY b.name ORDER BY b.name"):
        if strategy in ok and (not ONLY or strategy in ONLY) and since.date() < today:
            out.append({"bot": bot, "exchange": ex, "strategy": strategy, "since": since,
                        "timeframe": ok[strategy]["timeframe"], "start": since.date(), "end": today + dt.timedelta(days=1)})
    return out


DRIFT_COLS = ["bot", "strategy", "exchange", "since", "bt_start", "bt_end", "live_entries", "bt_entries", "matched",
              "live_closed", "bt_closed", "live_expectancy", "bt_expectancy", "live_profit", "bt_profit", "gap",
              "gap_trades", "gaps", "error"]


def store_drift(conn, task: dict, res: dict) -> None:
    row = {k: task[k] for k in ("bot", "strategy", "exchange", "since")}
    if res.get("ok"):
        lo, hi = max(task["since"], res["bt_start"]), res["bt_end"]
        live = pd.DataFrame(conn.execute(
            "SELECT pair, open_date, is_open, profit_ratio, profit_abs, open_rate, (raw->>'fee_open')::float,"
            " (raw->>'fee_close')::float, coalesce((raw->>'is_short')::boolean, false) FROM bot_trades"
            " WHERE bot = %s AND open_date >= %s AND open_date < %s", (task["bot"], lo, hi)).fetchall(),
            columns=["pair", "open_date", "is_open", "profit_ratio", "profit_abs", "open_rate", "fee_open",
                     "fee_close", "is_short"])
        bt = res["trades"]
        if len(bt):
            opened = pd.to_datetime(bt["open_date"], utc=True)
            bt = bt[(opened >= lo) & (opened < hi)]
        row.update(bt_start=res["bt_start"], bt_end=res["bt_end"],
                   **metrics.drift(live, bt, pd.Timedelta(task["timeframe"] or "5m")))
    else:
        row["error"] = res.get("error")
    cols, rec = ", ".join(DRIFT_COLS), row.pop("reconcile", None)
    with conn.transaction():
        conn.execute("DELETE FROM reconcile WHERE bot = %s", (task["bot"],))
        if rec is not None and len(rec):
            conn.cursor().executemany(
                f"INSERT INTO reconcile (bot, n, {', '.join(metrics.RECONCILE_COLS)}) VALUES "
                f"({', '.join(['%s'] * (len(metrics.RECONCILE_COLS) + 2))})",
                [[task["bot"], n, *(None if pd.isna(v) else finite(v) for v in r)]
                 for n, r in enumerate(rec[metrics.RECONCILE_COLS].itertuples(index=False))])
        conn.execute(f"INSERT INTO drift ({cols}) VALUES ({', '.join(['%s'] * len(DRIFT_COLS))}) ON CONFLICT (bot) DO UPDATE"
                     " SET " + ", ".join(f"{c} = EXCLUDED.{c}" for c in DRIFT_COLS[1:]) + ", computed_at = now()",
                     [finite(row.get(c)) for c in DRIFT_COLS])


SERIES_COLS = ["pair", "orders", "open_date", "close_date", "open_rate", "min_rate", "max_stake_amount", "fee_open", "fee_close",
               "profit_ratio", "profit_abs"]
SERIES_BATCH = 50_000  # rows per round trip of the server-side cursor


def series_trades(conn, chunk_ids: list[int]) -> pd.DataFrame:
    """Closed trades of the given chunks, streamed in batches into typed frames, dates already UTC."""
    frames = []
    with conn.cursor(name="series_trades") as cur:
        cur.execute(f"SELECT chunk_id, {', '.join(SERIES_COLS)} FROM backtest_trades WHERE chunk_id = ANY(%s)"
                    " ORDER BY chunk_id, close_date", (chunk_ids,))
        while batch := cur.fetchmany(SERIES_BATCH):
            frames.append(pd.DataFrame(batch, columns=["chunk_id", *SERIES_COLS]))
    t = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=["chunk_id", *SERIES_COLS])
    for c in ("open_date", "close_date"):
        t[c] = pd.to_datetime(t[c], utc=True)
    return t.astype({c: float for c in SERIES_COLS[4:]})


def daily_closes(exchange: str, pairs: Iterable[str]) -> dict[str, pd.Series]:
    """Each pair's 1d close by UTC day, what an open position is marked at."""
    from freqtrade.misc import pair_to_filename

    out = {}
    for pair in pairs:
        df = pd.read_feather(RESULTS / "data" / exchange / f"{pair_to_filename(pair)}-1d.feather", columns=["date", "close"])
        out[pair] = pd.Series(df["close"].to_numpy(dtype=float), index=pd.to_datetime(df["date"], utc=True))
    return out


def load_series(conn):
    """Marked daily returns and closed trades of every strategy x exchange as it stands (keyed (strategy, exchange)), from its
    successful chunks. It yields one series at a time, its trades loaded alone, so memory peaks at one series' rows."""
    chunk_rows = conn.execute(
        "SELECT c.id, c.strategy, c.exchange, c.bt_start, c.bt_end, c.start_balance FROM backtest_chunks c"
        " JOIN strategies s ON s.name = c.strategy AND s.load_error IS NULL"
        " WHERE c.ok AND c.exchange = ANY(%s) AND c.overlay = ''"
        " ORDER BY c.strategy, c.exchange, c.chunk_start", (EXCHANGES,)).fetchall()
    keys: dict[tuple, list] = {}
    for cid, s, e, t0, t1, bal in chunk_rows:
        keys.setdefault((s, e), []).append((cid, t0, t1, bal or wallet()))
    with conn.transaction():  # a server-side cursor lives inside one transaction
        for k, chunks in keys.items():
            trades = metrics.order_costs(series_trades(conn, [c[0] for c in chunks]))
            closes = daily_closes(k[1], trades["pair"].unique())
            by_chunk = dict(tuple(trades.groupby("chunk_id", sort=False)))
            empty = trades.iloc[0:0]
            ps = []
            for cid, t0, t1, bal in chunks:
                t = by_chunk.get(cid, empty).drop(columns="chunk_id")
                ps.append((metrics.marked_returns(t, closes, t0, t1, bal), t))
            daily = pd.concat([d for d, _ in ps], ignore_index=True).drop_duplicates("day", keep="last")
            yield k, (daily.sort_values("day").reset_index(drop=True), pd.concat([t for _, t in ps], ignore_index=True))


def series_windows(key: tuple, daily: pd.DataFrame, trades: pd.DataFrame) -> list[dict]:
    """One series' window rows, each with its window's daily returns as _ret for deflate()."""
    rows = []
    if daily.empty:
        return rows
    s, e = key
    end = daily["day"].iloc[-1]
    for win, n in WINDOWS.items():
        if n is not None and daily["day"].iloc[0] > end - dt.timedelta(days=n - 1):
            continue  # not that much history
        d = daily if n is None else daily[daily["day"] > end - dt.timedelta(days=n)]
        lo = pd.Timestamp(d["day"].iloc[0], tz="UTC")
        t = trades[trades["close_date"] >= lo]
        m = metrics.window_metrics(d.reset_index(drop=True), t, metrics.seed_of(s, e, win))
        rows.append({"strategy": s, "exchange": e, "win": win, **m,
                     "fit_rating": risk.IN_SAMPLE, "_ret": pd.Series(d["ret"].to_numpy(dtype=float), index=d["day"])})
    return rows


def deflate(rows: list[dict], cfg: dict) -> None:
    """The deflated Sharpe of every row against every series tried in its window, then its
    realistic Sharpe (haircut by its fit_rating), confidence rating and negative-skew flag from [risk] in gates.toml."""
    rk = cfg["risk"]
    for win in WINDOWS:
        trial = [r for r in rows if r["win"] == win]
        rets = pd.DataFrame({(r["strategy"], r["exchange"]): r["_ret"] for r in trial
                             if risk.daily_sharpe(r["_ret"]) is not None})
        trials = metrics.effective_trials(rets)
        for r in trial:
            r["dsr"] = risk.deflated_sharpe(r["_ret"], trials)
            r["trials"], r["trials_raw"] = trials, len(trial)
            r["realistic_sr"] = risk.realistic_sharpe(r["sharpe"], risk.fit_factor(r["fit_rating"], rk),
                                                      rk["achievable_sr"])
            r["confidence_p"] = risk.sharpe_confidence(r["sharpe"], r["days"])
            r["confidence_grade"] = risk.confidence_grade(r["confidence_p"], rk["confidence_high"],
                                                          rk["confidence_medium"])
            r["negative_skew"] = risk.negative_skew(r["skew"], rk["skew_floor"])


def overfit_rows(series: dict) -> list[dict]:
    """PBO per exchange and window over the daily returns of the strategies there (metrics.pbo_panel); "all" is the
    median strategy's history, since start dates differ by years on one venue."""
    rows = []
    for ex in sorted({e for _, e in series}):
        cols = {s: d.set_index("day")["ret"] for (s, e), d in series.items() if e == ex and not d.empty}
        for win, n in WINDOWS.items():
            if n is not None and n < metrics.PBO_MIN_DAYS:
                continue
            r = metrics.pbo_panel(cols, OVERFIT_BLOCKS, n)
            if r:
                rows.append({"exchange": ex, "win": win, **r})
    return rows


def hold(r: dict, daily: pd.DataFrame, close: pd.Series) -> None:
    """Add the window's share of capital in the market and its return over holding that share of BTC."""
    window = daily[daily["day"] >= r["start_day"]]
    capital = float(window["held"].mean())
    seed = metrics.seed_of(r["strategy"], r["exchange"], r["win"], "hold")
    excess = metrics.hold_excess(window, close, capital, seed)
    r.update(zip(("hold_excess", "hold_excess_lo", "hold_excess_hi"), excess), capital_exposure=capital)


def measured(conn, close: pd.Series) -> tuple[dict, list[dict]]:
    """Every series' daily returns and its windows, measured as each series loads, so its trades are dropped before
    the next loads: holding every series' trades at once ran the 14Gi analysis pod out of memory (2026-11-12)."""
    series, rows = {}, []
    for k, (daily, trades) in load_series(conn):
        for r in series_windows(k, daily, trades):
            hold(r, daily, close)
            rows.append(r)
        series[k] = daily
    return series, rows


def estimate_rows(series: dict) -> list[dict]:
    rows = []
    for (s, e), daily in series.items():
        basis = daily["ret"].to_numpy()[-ESTIMATE_BASIS:]
        if len(basis) < ESTIMATE_MIN_DAYS:
            continue
        for h in HORIZONS:
            seed = metrics.seed_of(s, e, h)
            rows.append({"strategy": s, "exchange": e, "horizon_days": h, "seed": seed, "basis_days": len(basis),
                         **metrics.monte_carlo(basis, h, seed)})
    return rows


def correlation_rows(series: dict, league: set[str]) -> list[dict]:
    rows = []
    for (s, e), daily in series.items():
        mine = daily.set_index("day")["ret"].iloc[-CORR_DAYS:]
        for other in sorted(league - {s}):
            if (other, e) not in series:
                continue
            theirs = series[(other, e)].set_index("day")["ret"]
            both = pd.concat([mine, theirs], axis=1, join="inner").dropna()
            if len(both) < CORR_MIN_DAYS or (both.std() == 0).any():
                continue
            rows.append({"strategy": s, "exchange": e, "other": other, "rho": float(both.iloc[:, 0].corr(both.iloc[:, 1])),
                         "days": len(both)})
    return rows


def diversification_rows(series: dict, league: set[str]) -> list[dict]:
    """Raw-return diversification of each candidate versus an equal-weight basket of its league peers."""
    returns = {key: daily.set_index("day")["ret"].sort_index().replace([float("inf"), -float("inf")], float("nan"))
               for key, daily in series.items()}
    rows = []
    for (strategy, exchange), daily in returns.items():
        mine = daily.iloc[-CORR_DAYS:]
        peers = {}
        for other in sorted(league - {strategy}):
            if (other, exchange) not in returns:
                continue
            theirs = returns[other, exchange]
            both = pd.concat([mine, theirs], axis=1, join="inner").dropna()
            if len(both) >= CORR_MIN_DAYS and both.iloc[:, 1].nunique() > 1 and both.iloc[:, 1].var() > 0:
                peers[other] = theirs
        common = pd.concat([mine, *peers.values()], axis=1, join="inner").dropna()
        row = {"strategy": strategy, "exchange": exchange, "multiplier": None, "rho": None,
               "days": len(common), "peers": list(peers), "as_of": mine.index[-1] if len(mine) else None,
               "unavailable_reason": None}
        if not peers:
            row["unavailable_reason"] = "no_eligible_peers"
        elif len(common) < CORR_MIN_DAYS:
            row["unavailable_reason"] = "insufficient_common_days"
        else:
            candidate, basket = common.iloc[:, 0], common.iloc[:, 1:].mean(axis=1)
            if candidate.nunique() == 1 or candidate.var() == 0:
                row["unavailable_reason"] = "zero_candidate_variance"
            elif basket.nunique() == 1 or basket.var() == 0:
                row["unavailable_reason"] = "zero_basket_variance"
            else:
                rho = float(candidate.corr(basket))
                if not math.isfinite(rho):
                    row["unavailable_reason"] = "nonfinite_rho"
                else:
                    row["rho"] = rho
                    row["multiplier"] = risk.diversification_multiplier([0.5, 0.5], [[1, rho], [rho, 1]])
        rows.append(row)
    return rows


def cluster_rows(series: dict, close: pd.Series, max_rho: float) -> tuple[list[dict], list[dict]]:
    """Per venue, each series' residual cluster (diversity.clusters) over its last CORR_DAYS days, and the venue's
    series count, cluster count and residual effective count."""
    if close.empty:
        return [], []
    btc = close.pct_change().dropna()
    members, venues = [], []
    for e in sorted({k[1] for k in series}):
        frame = pd.DataFrame({k: d.set_index("day")["ret"].iloc[-CORR_DAYS:] for k, d in series.items()
                              if k[1] == e and not d.empty})
        resid = diversity.residuals(frame, btc)
        resid = resid.loc[:, resid.notna().sum() >= CORR_MIN_DAYS] if not resid.empty else resid
        resid = resid.loc[:, resid.std() > 0] if not resid.empty else resid
        if resid.empty:
            continue
        got = diversity.clusters(resid, max_rho, CORR_MIN_DAYS)
        members += [{"strategy": s, "exchange": e, "cluster": c, "days": int(resid[(s, e)].notna().sum())}
                    for (s, _), c in got.items()]
        venues.append({"exchange": e, "series": len(got), "clusters": len(set(got.values())),
                       "neff": metrics.effective_trials(resid, CORR_MIN_DAYS)})
    return members, venues


def daily_close(coin: str) -> pd.Series:
    path = RESULTS / "data" / REGIME_EXCHANGE / f"{coin}_USD-1d.feather"
    if not path.exists():
        return pd.Series(dtype=float)
    df = pd.read_feather(path, columns=["date", "close"])
    return pd.Series(df["close"].to_numpy(), index=pd.to_datetime(df["date"], utc=True).dt.date)


def vol_files(first: dict, timeframe: str) -> dict[str, dict[str, Path]]:
    """Each analysis venue's candle file per whitelisted pair at `timeframe`, once the venue is fully backfilled there."""
    from freqtrade.misc import pair_to_filename

    return {ex: {p: RESULTS / "data" / ex / f"{pair_to_filename(p)}-{timeframe}.feather" for p in sorted(whitelist(ex))}
            for ex in EXCHANGES if (ex, timeframe) in first}


def regime_rows(close: pd.Series, cfg: dict) -> list[dict]:
    if close.empty:
        return []
    c = cfg["confidence"]
    return [finite(row) for row in metrics.regimes(close, c["trend_band"], c["vol_min_days"]).to_dict("records")]


def candle_steps(conn, first: dict, cfg: dict) -> dict:
    """The steps that read candle files: the volatility forecast, then each EWMAC variation's daily returns."""
    return {**volatility.run(conn, vol_files(first, cfg["volatility"]["timeframe"]), cfg),
            **variations.store_variations(conn, vol_files(first, "1d"), cfg)}


def insert_many(conn, table: str, rows: Iterable[dict], cols: list[str]) -> None:
    if not rows:  # a generator is always truthy and streams
        return
    with conn.cursor().copy(f"COPY {table} ({', '.join(cols)}) FROM STDIN") as cp:
        for r in rows:
            cp.write_row([finite(r.get(c)) for c in cols])


WINDOW_COLS = ["strategy", "exchange", "win", "days", "start_day", "end_day", "trades", "total_return", "cagr", "sharpe",
               "sharpe_lo", "sharpe_hi", "sortino", "calmar", "max_drawdown", "profit_factor", "expectancy",
               "expectancy_lo", "expectancy_hi", "gross_expectancy", "gross_expectancy_lo", "gross_expectancy_hi",
               "fee_per_trade", "winrate", "exposure", "worst_open", "capital_exposure", "hold_excess", "hold_excess_lo", "hold_excess_hi",
               "months_profitable", "dsr", "trials", "trials_raw", "trades_needed", "median_hold_hours", "avg_win", "avg_loss",
               "wins", "losses", "breakeven_winrate", "skew", "kurtosis", "turnover", "cost_sr", "realistic_sr", "negative_skew",
               "fit_rating", "confidence_p", "confidence_grade"]
ESTIMATE_COLS = ["strategy", "exchange", "horizon_days", "p10", "p50", "p90", "prob_loss", "exp_max_drawdown", "paths",
                 "seed", "basis_days"]

BENCHMARK_COLS = ["name", "win", "start_day", "end_day", "total_return", "cagr", "max_drawdown", "after_tax_return", "trades"]


def derive(conn) -> dict:
    league = {r[0] for r in conn.execute("SELECT DISTINCT strategy FROM bots")}
    close = daily_close("BTC")
    series, windows = measured(conn, close)
    daily = [{"strategy": s, "exchange": e, **r} for (s, e), d in series.items() for r in d.to_dict("records")]
    cfg = core_config.load_config()
    deflate(windows, cfg)
    estimates = estimate_rows(series)
    bench = book.benchmark_rows(close, daily_close("ETH"), cfg)
    corr, reg, overfit = correlation_rows(series, league), regime_rows(close, cfg), overfit_rows(series)
    diversification = diversification_rows(series, league)
    members, venues = cluster_rows(series, close, cfg["diversity"]["max_rho"])
    with conn.transaction():
        conn.execute("TRUNCATE strategy_daily, strategy_windows, estimates, correlations, regimes, overfit,"
                     " benchmarks, residual_clusters, residual_venues, strategy_diversification")
        insert_many(conn, "strategy_daily", daily, ["strategy", "exchange", "day", "ret", "pnl", "trades"])
        insert_many(conn, "strategy_windows", windows, WINDOW_COLS)
        insert_many(conn, "estimates", estimates, ESTIMATE_COLS)
        insert_many(conn, "correlations", corr, ["strategy", "exchange", "other", "rho", "days"])
        insert_many(conn, "strategy_diversification", diversification,
                    ["strategy", "exchange", "multiplier", "rho", "days", "peers", "as_of", "unavailable_reason"])
        insert_many(conn, "regimes", reg, ["day", "btc_close", "trend", "vol_30d", "vol_bucket"])
        insert_many(conn, "overfit", overfit, ["exchange", "win", "strategies", "days", "blocks", "splits", "pbo",
                                               "logit_median"])
        insert_many(conn, "benchmarks", bench, BENCHMARK_COLS)
        insert_many(conn, "residual_clusters", members, ["strategy", "exchange", "cluster", "days"])
        insert_many(conn, "residual_venues", venues, ["exchange", "series", "clusters", "neff"])
    return {"series": len(series), "daily_rows": len(daily), "windows": len(windows),
            "estimates": len(estimates),
            "correlations": len(corr), "strategy_diversification": len(diversification),
            "regime_days": len(reg), "overfit": len(overfit), "benchmarks": len(bench),
            "residual_clusters": sum(v["clusters"] for v in venues)}


FINISHER = [True]  # False once this process was a shard another pod outlived: it skips the nightly reproduce


def main(runner: Runner | None = None, today: dt.date | None = None) -> int:
    runner = runner or Cli()
    today = today or dt.datetime.now(dt.timezone.utc).date()
    started = dt.datetime.now(dt.timezone.utc)
    summary: dict = {"exchanges": EXCHANGES, "only": sorted(ONLY), "universe": universe.describe_all(USER_DATA, EXCHANGES)}
    with Reconnecting() as conn:
        job = JOB or f"{today}"
        sharded = SHARDS > 1
        run_id = conn.execute("INSERT INTO runs (kind, name, raw, started_at) VALUES (%s, %s, '{}', %s) RETURNING id",
                              ("analysis_shard" if sharded else "analysis",
                               f"{job}#{SHARD}" if sharded else started.strftime("%Y-%m-%d %H:%M:%S"), started)).fetchone()[0]
        # the budget counts from the Job's first shard start, so a shard pod started late still stops in time
        spent = conn.execute("SELECT extract(epoch FROM %s - min(started_at))::float FROM runs WHERE kind = 'analysis_shard' "
                             "AND split_part(name, '#', 1) = %s", (started, job)).fetchone()[0] if sharded else 0.0
        stop_at = time.monotonic() + BUDGET_S - spent if BUDGET_S else None
        ok = False
        stage_s: dict[str, float] = {}  # wall seconds per step, so a cut shows where the night went
        summary["stage_s"] = stage_s
        clock = time.monotonic()

        def lap(name: str) -> None:
            nonlocal clock
            stage_s[name] = round(time.monotonic() - clock, 1)
            clock = time.monotonic()

        try:
            found = runner.discover()
            sync_strategies(conn, found)
            version = runner.version()
            first = coverage(conn)
            todo, cached, skipped = plan(conn, found, first, today, version)
            bias = bias_todo(conn, found, first)
            drifts = drift_todo(conn, found, today)
            if sharded:
                mine = lambda strategy, exchange: shard_of(strategy, exchange, SHARDS) == SHARD  # noqa: E731
                todo = [t for t in todo if mine(t["strategy"], t["exchange"])]
                bias = [b for b in bias if mine(b[0], BIAS_EXCHANGE)]
                drifts = [d for d in drifts if mine(d["strategy"], d["exchange"])]
            hashes = {s["name"]: s["file_hash"] for s in found}
            lap("plan")
            summary.update(freqtrade=version, strategies=len(found), load_failed=sum(bool(s["load_error"]) for s in found),
                           chunks_cached=cached, chunks_run=len(todo), skipped=skipped, bias_run=len(bias),
                           drift_run=len(drifts))
            print(f"analyze: {len(found)} strategies, {len(todo)} chunks to run, {cached} cached, "
                  f"{len(bias)} bias checks, {WORKERS} workers", flush=True)
            failed, empty, done, failures = 0, 0, 0, []
            left = {"chunk": 0, "bias": 0, "drift": 0}
            budget, tf = Budget(MEMORY_GB), {s["name"]: s["timeframe"] for s in found}

            def held(gb, fn, *args):
                with budget.hold(gb):
                    if stop_at is not None and time.monotonic() >= stop_at:
                        return None  # out of time: left for the next night
                    return fn(*args)

            def bt(t):
                gb = task_gb(t["exchange"], t.get("timeframe") or tf.get(t["strategy"]), (t["end"] - t["start"]).days)
                return held, gb, runner.backtest, t["strategy"], t["exchange"], t["start"], t["end"]

            with ThreadPoolExecutor(max_workers=WORKERS) as pool:
                futs = {pool.submit(held, task_gb(BIAS_EXCHANGE, tf.get(s), lookahead_days(tf.get(s)) if kind == "lookahead"
                                                  else RECURSIVE_DAYS, BIAS_LOAD), runner.bias, kind, s):
                        ("bias", (s, kind, h)) for s, kind, h in bias}
                futs.update({pool.submit(*bt(t)): ("drift", t) for t in drifts})
                futs.update({pool.submit(*bt(t)): ("chunk", t) for t in todo})
                # each future goes to the queue as it finishes and leaves futs once stored, so a result (its trades
                # DataFrame) is freed then; as_completed holds every future to the end, which OOM-killed a full rerun
                finished = queue.SimpleQueue()
                for fut in futs:
                    fut.add_done_callback(finished.put)
                try:
                    while futs:
                        fut = finished.get()
                        what, task = futs.pop(fut)
                        try:
                            res = fut.result()
                        except Exception as e:  # a runner bug in one task must not lose the others
                            res = {"ok": False, "has_bias": None, "error": f"{type(e).__name__}: {e}"}
                        if res is None:
                            left[what] += 1
                            continue
                        if what == "bias":
                            store_bias(conn, task[0], task[1], task[2], res)
                            continue
                        if what == "drift":
                            store_drift(conn, task, res)
                            continue
                        store_chunk(conn, task, res, run_id)
                        done += 1
                        if res.get("no_data"):
                            empty += 1
                        elif not res["ok"]:
                            failed += 1
                            if len(failures) < 100:
                                failures.append(f"{task['strategy']} {task['exchange']} {task['start']}: {res['error']}")
                        if done % 25 == 0 or done == len(todo):
                            print(f"analyze: {done}/{len(todo)} chunks, {failed} failed, {empty} with nothing to run", flush=True)
                except BaseException:
                    # leaving the with block waits for every queued task, hours of work whose results cannot be stored
                    pool.shutdown(cancel_futures=True)
                    raise
            lap("backtests")
            if left["chunk"]:
                print(f"analyze: budget of {BUDGET_S:.0f}s spent, {left['chunk']} chunks left for the next night", flush=True)
            ran = done
            summary.update(chunks_run=ran, chunks_left=left["chunk"],
                           bias_run=len(bias) - left["bias"], drift_run=len(drifts) - left["drift"],
                           chunks_failed=failed, chunks_empty=empty, failures=failures)
            if sharded:
                shards = close_shard(conn, "analysis", run_id, job, {**summary, "chunks_total": ran},
                                     failed <= FAIL_SHARE * max(ran, 1), SHARDS)
                if shards is None:
                    ok = failed <= FAIL_SHARE * max(ran, 1)
                    print(f"analyze: shard {SHARD + 1}/{SHARDS} done, another shard finishes the night", flush=True)
                    FINISHER[0] = False
                    return 0 if ok else 1
                shards = [raw for _, _, raw in shards]
                # the last shard: the night's `analysis` row carries every shard's counts, then the steps over all chunks
                run_id = conn.execute("INSERT INTO runs (kind, name, raw, started_at) VALUES ('analysis', %s, '{}', %s) "
                                      "RETURNING id", (started.strftime("%Y-%m-%d %H:%M:%S"), started)).fetchone()[0]
                for k in ("chunks_run", "chunks_left", "chunks_failed", "chunks_empty", "bias_run", "drift_run"):
                    summary[k] = sum(r.get(k) or 0 for r in shards)
                summary["failures"] = [f for r in shards for f in r.get("failures") or []][:100]
                summary["shards"] = len(shards)
                failed, ran = summary["chunks_failed"], summary["chunks_run"]
            summary["bias_failed"] = conn.execute("SELECT count(*) FROM bias_checks WHERE has_bias IS NULL").fetchone()[0]
            summary.update(derive(conn))
            lap("derive")
            cfg = core_config.load_config()
            summary.update(candle_steps(conn, first, cfg))
            lap("volatility")
            for step in (confidence, book, mixtures, calls):
                summary.update(step.run(conn))
                lap(step.__name__.rsplit(".", 1)[-1])
            summary.update(diagnostics.run(conn, vol_files(first, "1d"), cfg, today))
            lap("diagnostics")
            ok = failed <= FAIL_SHARE * max(ran, 1)
            print(f"analyze: done: {json.dumps({k: v for k, v in summary.items() if k not in ('failures', 'skipped')})}",
                  flush=True)
        except Exception as e:
            summary["error"] = f"{type(e).__name__}: {e}"
            raise
        finally:
            conn.execute("UPDATE runs SET raw = %s, finished_at = now(), ok = %s WHERE id = %s",
                         (Jsonb(summary), ok, run_id))
    # an overdue call left unscored fails the job, not the run: the backtests and their tables stand
    return 0 if ok and not summary.get("calls_unscored") else 1


if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] == "bias-one":
        path = sys.argv[sys.argv.index("--strategy-path") + 1] if "--strategy-path" in sys.argv else None
        print("BIAS_RESULT " + json.dumps(bias_one(sys.argv[2], sys.argv[3], path), default=str), flush=True)
        sys.exit(0)
    from lab.crypto import reproduce  # the nightly reproduce step, after the night's own results are stored

    code = main()
    sys.exit(max(code, reproduce.main()) if FINISHER[0] else code)
