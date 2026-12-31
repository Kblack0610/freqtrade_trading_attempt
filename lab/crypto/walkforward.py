#!/usr/bin/env python3
"""Weekly walk-forward test: do hyperopt's parameters hold on months it never saw?

Candidates, lookahead-clean, loadable and in this image, up to WF_LIMIT: the pre-registered strategies, the league's strategies,
then the best 365-day expectancy low end on each venue in turn. Each runs on every venue in
WF_EXCHANGES whose candles for its timeframe are fully backfilled (coinbase is left out: its 2.4% round trip
leaves nothing to tune). A strategy past the pre-registered ones that the `strategies` table still lists but whose file this image no longer has (deleted
since the analysis job last synced the table, which it does after this job) is skipped, not run as a failure that
would overwrite its stored folds. For every whole calendar month before the lockbox whose WF_TRAIN_DAYS training span starts on
or after the venue's first candle, or only the last WF_FOLDS of them when that is set:
- the month is backtested with the strategy as it is (base);
- hyperopt tunes it on the WF_TRAIN_DAYS before the month, with a seeded random state, stopping WF_EMBARGO_DAYS
  short of the month so no training trade is still open when the test begins (embargo);
- the month is backtested again with the tuned parameters, and so is the training span (in sample).
How a fold tunes (`tuning`): a strategy whose source declares no hyperopt parameter has only ROI and stoploss to
tune, so it gets WF_EPOCHS_ROI epochs instead of WF_EPOCHS. A strategy in lab/core/gates.toml [preregistered] is not tuned at all: each fold
scores the parameter defaults its source declares (`declared`), its tuned month is its base, and it walks on the venues
it lists besides WF_EXCHANGES, ahead of every other candidate. A strategy whose family.toml sets [walkforward]
window = "expanding" (the system) trains every fold from the venue's first candle (`expanding`). Every fold stops after WF_EARLY_STOP epochs without a
better loss. A hyperopt still running at WF_TIMEOUT is stopped there and keeps the best epoch it saved, as an early
stop does (`best_so_far`), with a note in its row's error, which lab/crypto/reproduce.py skips: a cut by the clock does not
rerun the same; with none saved the fold fails. The optuna sampler is an A/B: each fold draws one of
WF_SAMPLERS from its seed, so every strategy has folds in each arm, and the run report's `arms` compares their
hyperopt seconds and out-of-sample uplift. Each arm's tuned parameters enter the trial register like any other
(lab/crypto/confidence.py). A fold row keeps its hyperopt and backtest seconds apart, so the cost of each step is measured,
not guessed.

A fold is cached by strategy file, configs, Freqtrade version, dates, hyperopt settings and a digest of the
candles from its training start to its test end, so a weekly run adds the newest month and whatever a changed
file, a changed candle or a new candidate needs. Folds share a memory budget
(WF_MEMORY_GB) by their estimated size, like analyze's chunks, so wide venues do not all hyperopt at once. A fold holds
its hyperopt estimate while it tunes and backtests on its own candles; the detail replay runs in [confidence]
detail_chunk_days pieces, each holding only its own estimate.

Hyperopt runs on a copy of the strategy's folder in a temporary userdir, so its params file never lands
next to the real strategy, where every nightly backtest would load it.

Rows go to `walkforward`, each test-month trade, dated, to `walkforward_trades`, and each test-month day marked to market
(`marked`) to `walkforward_daily`; lab/crypto/confidence.py scores them at the end. A trade still open at the month's end
is in both: the backtest's force exit gives the trade its return, and the day series values the position at that day's close.
Each fold replays its tuned test month on detail candles only (FOLD_KINDS). After its folds, a shard replays entry delay
and parameter nudges (REPLAY_KINDS) on the stored current folds of the pairs that clear every gate in lab/core/gates.toml
[confidence] replay_after (confidence.cleared_pairs), merged into each fold's `robustness` without touching its cache_key;
a fold whose scenarios are all stored is not replayed again. The same WF_BUDGET_S applies (`replays_left`).
A run starts no fold after WF_BUDGET_S seconds from its Job's first shard start (0: no limit), so a shard rescheduled
after a preemption still stops in time, and so a backlog longer than the job's deadline still ends in
a recorded run with its post steps; the folds it left (`folds_left`) run next time, skipped by cache_key once stored.
A run can be split over WF_SHARDS pods (a Kubernetes Indexed Job, each pod's JOB_COMPLETION_INDEX its shard): each
strategy x venue belongs to one shard by a hash of its names, so every pod plans the same split. Each shard records a
`walkforward_shard` row named WF_JOB#index, a rescheduled pod reusing its index's unfinished row; the shard that finishes last (under an advisory lock) runs the post steps
and records the run's `walkforward` row, its counts summed over the shards. A shard killed before it records leaves
the run without that row, so TraderRunStale tells; its folds run next time.
Exits 1 when more than a tenth of the folds this shard ran failed (a shard tolerates one failure among its other folds: logged,
retried next run), or on a crash.
"""

import ast
import contextlib
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Protocol

from psycopg.types.json import Jsonb

from lab.core import config as core_config
from lab.core.consts import SHARD, TRAIN_DAYS
from lab.crypto import analyze, book, confidence, mixtures, robustness, universe
from lab import metrics
from lab.core.db import Reconnecting, close_shard

EXCHANGES = os.environ.get("WF_EXCHANGES", "binanceus").split()
FOLDS = int(os.environ.get("WF_FOLDS", "0"))  # 0: every month back to the venue's first TRAIN_DAYS
EPOCHS = int(os.environ.get("WF_EPOCHS", "150"))
EPOCHS_ROI = int(os.environ.get("WF_EPOCHS_ROI", "60"))  # a strategy with no parameters of its own: ROI and stoploss only
EARLY_STOP = int(os.environ.get("WF_EARLY_STOP", "40"))  # epochs without a better loss; 0: off
SAMPLERS = os.environ.get("WF_SAMPLERS", "NSGAIIISampler TPESampler").split()  # the A/B arms, picked by fold seed
LOSS = os.environ.get("WF_LOSS", "SharpeHyperOptLossDaily")
MIN_TRADES = int(os.environ.get("WF_MIN_TRADES", "10"))  # hyperopt ignores an epoch with fewer training trades
LIMIT = int(os.environ.get("WF_LIMIT", "16"))
WORKERS = int(os.environ.get("WF_WORKERS", "6"))
TIMEOUT = int(os.environ.get("WF_TIMEOUT", "10800"))
MEMORY_GB = float(os.environ.get("WF_MEMORY_GB", "10"))
BUDGET_S = float(os.environ.get("WF_BUDGET_S", "0"))  # under the job's deadline by WF_TIMEOUT and the post steps
EMBARGO_DAYS = int(os.environ.get("WF_EMBARGO_DAYS", "7"))  # a gap longer than any trade's hold, before each test month
HYPEROPT_LOAD = 2  # hyperopt keeps the analysed frame and each epoch's backtest copy
ONLY = set(os.environ.get("WF_STRATEGIES", "").split())
SHARDS = int(os.environ.get("WF_SHARDS", "1"))
JOB = os.environ.get("WF_JOB", "")  # the Job's name, shared by its shards; a single run names itself by its start
MAX_ATTEMPTS = analyze.MAX_ATTEMPTS
FAIL_SHARE = analyze.FAIL_SHARE
LONE_FAILURES = 1  # failures one shard tolerates when it ran more than one fold: a failed fold retries next run
FOLD_KINDS = {"detail"}  # robustness scenarios each fold runs inline
REPLAY_KINDS = {"delay", "nudge"}  # the rest, replayed by replay_folds for pairs confidence.cleared_pairs names
SCORING = "tr-670 marked days"  # in every fold key: change it when stats or marked scores a stored backtest differently


def folds(today: dt.date, n: int | None = None, train_days: int | None = None, lockbox: dt.date | None = None,
          since: dt.date | None = None, expanding: bool = False) -> list[tuple[dt.date, dt.date, dt.date]]:
    """(train_start, test_start, test_end) for the whole months before the lockbox whose training starts on or after
    since (the venue's first candle), oldest first: the last n (FOLDS) of them, or all when n is 0. Expanding, every
    fold's training starts at since and still spans at least train_days."""
    n, train_days = FOLDS if n is None else n, train_days or TRAIN_DAYS
    if not n and since is None:
        raise ValueError("every fold back to the first candle needs that candle's date")
    out, end = [], min(today.replace(day=1), lockbox or today)
    while not n or len(out) < n:
        start = (end - dt.timedelta(days=1)).replace(day=1)
        if since is not None and start - dt.timedelta(days=train_days) < since:
            break
        out.append((since if expanding and since is not None else start - dt.timedelta(days=train_days), start, end))
        end = start
    return out[::-1]


def train_end(test_start: dt.date) -> dt.date:
    """Where the training span stops: the embargo before the test month."""
    return test_start - dt.timedelta(days=EMBARGO_DAYS)


PARAMETER = re.compile(r"\b(?:Int|Decimal|Real|Categorical|Boolean)Parameter\s*\(")
IMPORT = re.compile(r"^\s*(?:from\s+\.?(\w+)\s+import|import\s+(\w+))", re.M)


def has_parameters(file: str) -> bool:
    """Whether the strategy, or a sibling module it imports, declares a hyperopt parameter. A file it cannot
    read counts as having them, so the doubt falls on the full search."""
    src = analyze.REPO / file
    try:
        text = src.read_text()
    except OSError:
        return True
    siblings = [src.parent / f"{a or b}.py" for a, b in IMPORT.findall(text)]
    return any(PARAMETER.search(t) for t in [text, *(f.read_text() for f in siblings if f.is_file())])


def expanding(file: str) -> bool:
    """Whether the strategy's family.toml asks for an expanding window ([walkforward] window), so each fold's
    training runs from the venue's first candle (the system family, Ch3)."""
    fam = (analyze.REPO / file).parent / "family.toml"
    return fam.is_file() and tomllib.loads(fam.read_text()).get("walkforward", {}).get("window") == "expanding"


def preregistered() -> dict[str, list[str]]:
    """lab/core/gates.toml [preregistered]: the strategies run as written, never tuned, and the venues each adds."""
    return core_config.load_config()["preregistered"]


def venues(strategy: str) -> list[str]:
    """WF_EXCHANGES, then the venues a pre-registered strategy adds."""
    return [*EXCHANGES, *(v for v in preregistered().get(strategy, []) if v not in EXCHANGES)]


def declared(file: str) -> dict:
    """A strategy's hyperopt parameters at the defaults its source declares, by space, as a params file holds them."""
    out: dict = {}
    for node in ast.walk(ast.parse((analyze.REPO / file).read_text())):
        if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
                and ast.unparse(node.value.func).endswith("Parameter")):
            kw = {k.arg: ast.literal_eval(k.value) for k in node.value.keywords if k.arg in ("space", "default")}
            out.setdefault(kw["space"], {})[node.targets[0].id] = kw["default"]
    return out


def tuning(strategy: str, file: str, seed: int) -> dict:
    """How a fold's hyperopt runs: its spaces, epochs, early stop and sampler arm. A pre-registered strategy runs
    none ("spaces" none)."""
    if strategy in preregistered():
        return {"spaces": "none", "epochs": 0, "early_stop": 0, "sampler": None}
    full = has_parameters(file)
    return {"spaces": "default" if full else "roi stoploss", "epochs": EPOCHS if full else EPOCHS_ROI,
            "early_stop": EARLY_STOP, "sampler": SAMPLERS[seed % len(SAMPLERS)]}


def fold_key(file_hash: str, exchange: str, fold: tuple, ft_version: str, candles: str, tune: dict) -> str:
    return analyze.sha256(json.dumps([file_hash, analyze.config_digest(exchange), ft_version, exchange,
                                      [str(d) for d in fold], tune, LOSS, MIN_TRADES, EMBARGO_DAYS, candles, SCORING,
                                      robustness.settings(core_config.load_config()["confidence"])]
                                     + analyze.pair_part(exchange)).encode())


def sampler_override(strategy: str, sampler: str) -> str:
    """Source appended to the temporary copy of a strategy so hyperopt uses the fold's sampler. freqtrade asks
    the strategy's HyperOpt class for generate_estimator (hyperopt_auto.py), so only that method is set."""
    return (f"\n\n_wf_sampler = staticmethod(lambda dimensions, **kwargs: {sampler!r})\n"
            f"if not hasattr({strategy}, 'HyperOpt'):\n    {strategy}.HyperOpt = type('HyperOpt', (), {{}})\n"
            f"{strategy}.HyperOpt.generate_estimator = _wf_sampler\n")


def fold_candles(exchange: str, timeframe: str, fold: tuple, days: dict) -> str:
    """One digest for the native and detail candles, shared by planning and reproduction."""
    digests = []
    for tf in (timeframe, core_config.load_config()["confidence"]["detail_timeframe"]):
        if (exchange, tf) not in days:
            days[exchange, tf] = analyze.candle_digests(exchange, tf, by="day")
        digests.append(analyze.span_digest(days[exchange, tf], fold[0], fold[2]))
    return analyze.sha256("".join(digests).encode())


class Runner(Protocol):
    def version(self) -> str: ...
    def has(self, file: str) -> bool: ...
    def fold(self, strategy: str, file: str, exchange: str, fold: tuple, seed: int, hold=None) -> dict: ...
    def replay(self, strategy: str, file: str, exchange: str, fold: tuple, params: dict) -> dict: ...


def stats(res: dict) -> dict:
    """A backtest result as the trades, total return and per-trade profit ratios a fold row keeps. A trade the backtest
    force-closed at the span's end counts at that exit: dropping it scored the quick losers and threw away the positions
    still held, most of a system that holds for months."""
    t = res["trades"]
    ret = [float(x) for x in t["profit_ratio"]] if len(t) else []
    profit = float(t["profit_abs"].sum()) / res["start_balance"] if len(t) else 0.0
    dated = [(str(r.pair), r.open_date.to_pydatetime(), r.close_date.to_pydatetime(), float(r.profit_ratio))
             for r in t.itertuples()] if len(t) and "pair" in t else []
    return {"trades": len(ret), "profit": profit,
            "expectancy": sum(ret) / len(ret) if ret else None, "returns": ret, "dated": dated}


def marked(res: dict, exchange: str, start: dt.date, end: dt.date) -> list[tuple[dt.date, float, int]]:
    """A test month's days marked to market (metrics.marked_returns) as (day, return, trades closed). A position the
    backtest force-closed at the end is still held: its force exit order goes, so it is valued at the last day's close
    and pays no exit fee it would not have paid."""
    t = res["trades"]
    if len(t):
        t = t.assign(orders=[o[:-1] if why == "force_exit" else o for o, why in zip(t["orders"], t["exit_reason"])])
    d = metrics.marked_returns(t, analyze.daily_closes(exchange, t["pair"].unique()) if len(t) else {},
                               start, end, res["start_balance"])
    return [(day, float(ret), int(n)) for day, ret, n in zip(d["day"], d["ret"], d["trades"])]


EARLY_STOPPED = re.compile(r"Early stopping after (\d+) epochs")


class Cli:
    def __init__(self):
        self.bt = analyze.Cli()

    def version(self) -> str:
        return self.bt.version()

    def has(self, file: str) -> bool:
        return (analyze.REPO / file).is_file()

    def fold(self, strategy: str, file: str, exchange: str, fold: tuple, seed: int, hold=None) -> dict:
        """hold(kind) is entered around the fold's memory-heavy steps: "native" over hyperopt and the backtests on the
        strategy's own candles, "detail" over each piece of the detail replay (robustness.detail_backtest). The two
        never nest, so a fold waiting for a piece holds nothing."""
        hold = hold or (lambda kind: contextlib.nullcontext())
        train_start, test_start, test_end = fold
        tune = tuning(strategy, file, seed)
        fixed = tune["spaces"] == "none"
        t0, hyperopt_s = time.monotonic(), None

        def took(r: dict) -> dict:
            total = time.monotonic() - t0
            return {**r, "duration_s": total, "hyperopt_s": hyperopt_s,
                    "backtest_s": total - (hyperopt_s or 0)}  # everything but hyperopt: the backtests

        with tempfile.TemporaryDirectory(prefix="wf-") as d:
            strat, params_file = isolate(file, Path(d))
            if fixed:  # pre-registered: its declared parameters in the file hyperopt would export, and no search
                params = declared(file)
                params_file.write_text(json.dumps({"strategy_name": strategy, "params": params, "ft_stratparam_v": 1}))
            else:
                with open(strat / Path(file).name, "a") as f:
                    f.write(sampler_override(strategy, tune["sampler"]))
            def scored(r: dict) -> dict:
                return {**stats(r), "daily": marked(r, exchange, test_start, test_end)}

            with hold("native"):
                base = self.bt.backtest(strategy, exchange, test_start, test_end, strategy_path=strat)
                if not base["ok"]:
                    return took({"ok": False, "no_data": base.get("no_data", False), "error": f"base: {base['error']}"})
                if fixed:
                    out = {"ok": True, "error": None, "base": scored(base), "params": params, "epochs_run": 0}
                    out["tuned"] = out["base"]
                else:
                    before = params_file.stat().st_mtime_ns if params_file.exists() else None
                    cmd = ["freqtrade", "hyperopt", "--userdir", d,
                           *[a for p in analyze.config_files(exchange, strategy) for a in ("-c", str(p))],
                           "--datadir", str(analyze.RESULTS / "data" / exchange), "--strategy", strategy,
                           "--strategy-path", str(strat), "--timerange", f"{train_start:%Y%m%d}-{train_end(test_start):%Y%m%d}",
                           "--hyperopt-loss", LOSS, "--spaces", *tune["spaces"].split(), "--ignore-missing-spaces",
                           "-e", str(tune["epochs"]), *(["--early-stop", str(tune["early_stop"])] if tune["early_stop"] else []),
                           "-j", "1", "--random-state", str(seed), "--min-trades", str(MIN_TRADES)]  # freqtrade refuses 0
                    h0 = time.monotonic()
                    try:
                        p = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT)
                    except subprocess.TimeoutExpired:  # the same fold times out again on a retry: keep what it found
                        p = None
                    finally:
                        hyperopt_s = time.monotonic() - h0
                    note = None
                    if p is None:
                        epochs_run, found = best_so_far(Path(d), strategy, params_file)
                        if not found:
                            return took({"ok": False, "error": f"hyperopt timed out after {TIMEOUT}s, {epochs_run} epochs saved, "
                                                               f"none reaching {MIN_TRADES} training trades"})
                        note = f"hyperopt stopped at WF_TIMEOUT ({TIMEOUT}s) after {epochs_run} epochs, tuned with the best so far"
                    elif p.returncode:  # a training span with nothing to run is no data, as a backtest's is: no retry changes it
                        if why := analyze.nothing_to_run(p.stdout + p.stderr):
                            return took({"ok": False, "no_data": True, "error": f"hyperopt: {why}"})
                        return took({"ok": False, "error": f"hyperopt exit {p.returncode}: {analyze._errors(p.stdout + p.stderr)}"})
                    else:
                        stopped = EARLY_STOPPED.search(p.stdout + p.stderr)
                        epochs_run = int(stopped.group(1)) if stopped else tune["epochs"]
                    out = {"ok": True, "error": note, "base": scored(base), "params": None, "epochs_run": epochs_run}
                    if not params_file.exists() or params_file.stat().st_mtime_ns == before:
                        return took({**out, "error": f"no hyperopt epoch reached {MIN_TRADES} training trades"})
                    out["params"] = json.loads(params_file.read_text())["params"]
                for side, (a, b) in (("tuned", (test_start, test_end)), ("is", (train_start, train_end(test_start)))):
                    if side in out:  # a pre-registered fold's tuned month is its base
                        continue
                    r = self.bt.backtest(strategy, exchange, a, b, strategy_path=strat)
                    if not r["ok"]:
                        return took({"ok": False, "no_data": r.get("no_data", False), "error": f"{side}: {r['error']}"})
                    out[side] = scored(r) if side == "tuned" else stats(r)
            out["robustness"] = robustness.run(self.bt, strategy, strat, params_file, exchange, test_start, test_end,
                                               core_config.load_config()["confidence"], stats, FOLD_KINDS, hold)
        return took(out)

    def replay(self, strategy: str, file: str, exchange: str, fold: tuple, params: dict) -> dict:
        """A stored fold's delay and nudge scenarios: its tuned params written back as the file hyperopt exported."""
        with tempfile.TemporaryDirectory(prefix="wf-replay-") as d:
            strat, params_file = isolate(file, Path(d))
            params_file.write_text(json.dumps({"strategy_name": strategy, "params": params, "ft_stratparam_v": 1}))
            return robustness.run(self.bt, strategy, strat, params_file, exchange, fold[1], fold[2],
                                  core_config.load_config()["confidence"], stats, REPLAY_KINDS)


def isolate(file: str, d: Path) -> tuple[Path, Path]:
    """A strategy's directory copied under d (siblings it may import, its params) and its params file there."""
    src = analyze.REPO / file
    strat = d / "strategies"
    strat.mkdir()
    for f in [*src.parent.glob("*.py"), *src.parent.glob("*.json")]:
        shutil.copy2(f, strat / f.name)
    return strat, strat / f"{src.stem}.json"


def best_so_far(userdir: Path, strategy: str, params_file: Path) -> tuple[int, bool]:
    """After a hyperopt killed at WF_TIMEOUT: export the best epoch it saved to params_file, as a finished hyperopt
    does. Returns how many epochs it saved and whether one was best (none is when no epoch reached MIN_TRADES).
    freqtrade appends each epoch to its results file as one JSON line, marking each new best (`is_best`); the line it
    was writing when killed is cut."""
    import rapidjson
    from freqtrade.optimize.hyperopt_tools import HyperoptTools

    best, epochs = None, 0
    for f in sorted((userdir / "hyperopt_results").glob("*.fthypt")):
        for line in f.read_text().splitlines():
            try:
                epoch = rapidjson.loads(line, number_mode=rapidjson.NM_NATIVE | rapidjson.NM_NAN)
            except ValueError:
                continue
            epochs += 1
            if epoch.get("is_best"):
                best = epoch
    if best is None:
        return epochs, False
    HyperoptTools.export_params(best, strategy, params_file)
    return epochs, True


def candidates(conn, has) -> list[dict]:
    """The pre-registered strategies, then league strategies, then each venue's best 365-day expectancy low end, one venue after another; loadable, not biased and, past the
    pre-registered ones, has(file) and judged clean by the lookahead check: a missing or errored verdict keeps it out (DevilStra crashed the
    check and was tuned as a candidate, tr-675). A pre-registered strategy with no file still runs, so its folds fail loudly."""
    fixed = conn.execute("""
        SELECT s.name, s.file, s.file_hash, s.timeframe FROM strategies s
        WHERE s.name = ANY(%s) AND s.load_error IS NULL
          AND NOT EXISTS (SELECT 1 FROM bias_checks c WHERE c.strategy = s.name AND c.kind = 'lookahead' AND c.has_bias)
        ORDER BY 1""", (list(preregistered()),)).fetchall()
    rows = conn.execute("""
        WITH best AS (
            SELECT strategy, min(rn) AS rn, max(expectancy_lo) AS lo FROM (
                SELECT strategy, expectancy_lo,
                       row_number() OVER (PARTITION BY exchange ORDER BY expectancy_lo DESC, strategy) AS rn
                FROM strategy_windows
                WHERE win = '365d' AND exchange = ANY(%s) AND expectancy_lo IS NOT NULL) w
            GROUP BY strategy)
        SELECT s.name, s.file, s.file_hash, s.timeframe,
               min(CASE WHEN b.name IS NOT NULL THEN 0 ELSE 1 END) AS tier, min(w.rn), max(w.lo)
        FROM strategies s
        LEFT JOIN bots b ON b.strategy = s.name AND b.last_seen >= now() - interval '1 day'
        LEFT JOIN best w ON w.strategy = s.name
        WHERE s.load_error IS NULL AND (b.name IS NOT NULL OR w.strategy IS NOT NULL)
          AND EXISTS (SELECT 1 FROM bias_checks c WHERE c.strategy = s.name AND c.kind = 'lookahead' AND NOT c.has_bias)
        GROUP BY 1, 2, 3, 4 ORDER BY 5, 6 NULLS LAST, 7 DESC NULLS LAST, 1""",
        (EXCHANGES,)).fetchall()
    pre = {x[0] for x in fixed}
    out = [{"name": n, "file": f, "file_hash": h, "timeframe": tf}
           for n, f, h, tf, *_ in [*fixed, *(r for r in rows if r[0] not in pre)]
           if (not ONLY or n in ONLY) and (n in pre or has(f))]
    return out[:LIMIT]


def plan(conn, found: list[dict], first: dict, today: dt.date, ft_version: str) -> tuple[list[dict], int, list[str]]:
    """The folds to run, how many are cached, and why a strategy x venue or a fold is skipped. A venue runs once
    its candles are fully backfilled (analyze.coverage), its folds reaching back to its first candle."""
    done = {(s, e, f): (k, ok, n) for s, e, f, k, ok, n in conn.execute(
        "SELECT strategy, exchange, fold_start, cache_key, ok, attempts FROM walkforward")}
    todo, cached, skipped = [], 0, []
    lockbox = core_config.load_config()["lockbox"]["start"]
    days: dict[tuple[str, str], dict] = {}
    for s in found:
        for ex in venues(s["name"]):
            if analyze.shard_of(s["name"], ex, SHARDS) != SHARD:
                continue
            since = first.get((ex, s["timeframe"]))
            if since is None:
                skipped.append(f"{s['name']} on {ex}: {s['timeframe']} not fully backfilled")
                continue
            try:
                analyze.dropped_pairs(ex)
            except analyze.MarketsUnavailable as e:
                skipped.append(f"{s['name']} on {ex}: {e}")
                continue
            for fold in folds(today, lockbox=lockbox, since=since.date(), expanding=expanding(s["file"])):
                candles = fold_candles(ex, s["timeframe"], fold, days)
                seed = metrics.seed_of(s["name"], ex, fold[1])
                tune = tuning(s["name"], s["file"], seed)
                key = fold_key(s["file_hash"], ex, fold, ft_version, candles, tune)
                prior = done.get((s["name"], ex, fold[1]))
                if prior and prior[0] == key and (prior[1] or prior[2] >= MAX_ATTEMPTS):
                    cached += 1
                    continue
                todo.append({**s, "exchange": ex, "fold": fold, "key": key, "candles": candles, "seed": seed, "tune": tune,
                             "attempts": prior[2] if prior and prior[0] == key and not prior[1] else 0})
    todo.sort(key=lambda t: (-t["fold"][1].toordinal(), t["name"], t["exchange"]))  # the newest month first
    return todo, cached, skipped


def store(conn, task: dict, res: dict) -> None:
    side = lambda k: res.get(k) or {}  # noqa: E731
    attempts = MAX_ATTEMPTS if res.get("no_data") else task["attempts"] + 1 if not res["ok"] else 1
    train_start, fold_start, test_end = task["fold"]
    conn.execute("""
        INSERT INTO walkforward (strategy, exchange, fold_start, train_start, test_end, cache_key, ok, attempts, error,
            epochs, loss, params, is_trades, is_profit, base_trades, base_profit, base_expectancy, base_returns,
            tuned_trades, tuned_profit, tuned_expectancy, tuned_returns, duration_s, revision, config_digest, candles, seed,
            robustness, hyperopt_s, backtest_s, sampler, spaces, epochs_run, computed_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, now())
        ON CONFLICT (strategy, exchange, fold_start) DO UPDATE SET train_start = EXCLUDED.train_start,
            test_end = EXCLUDED.test_end, cache_key = EXCLUDED.cache_key, ok = EXCLUDED.ok, attempts = EXCLUDED.attempts,
            error = EXCLUDED.error, epochs = EXCLUDED.epochs, loss = EXCLUDED.loss, params = EXCLUDED.params,
            is_trades = EXCLUDED.is_trades, is_profit = EXCLUDED.is_profit, base_trades = EXCLUDED.base_trades,
            base_profit = EXCLUDED.base_profit, base_expectancy = EXCLUDED.base_expectancy,
            base_returns = EXCLUDED.base_returns, tuned_trades = EXCLUDED.tuned_trades,
            tuned_profit = EXCLUDED.tuned_profit, tuned_expectancy = EXCLUDED.tuned_expectancy,
            tuned_returns = EXCLUDED.tuned_returns, duration_s = EXCLUDED.duration_s, revision = EXCLUDED.revision,
            config_digest = EXCLUDED.config_digest, candles = EXCLUDED.candles, seed = EXCLUDED.seed, robustness = EXCLUDED.robustness,
            hyperopt_s = EXCLUDED.hyperopt_s, backtest_s = EXCLUDED.backtest_s, sampler = EXCLUDED.sampler,
            spaces = EXCLUDED.spaces, epochs_run = EXCLUDED.epochs_run, survivorship = NULL, computed_at = now()""",
        (task["name"], task["exchange"], fold_start, train_start, test_end, task["key"], res["ok"], attempts, res.get("error"),
         task["tune"]["epochs"], LOSS, Jsonb(res["params"]) if res.get("params") else None,
         side("is").get("trades"), side("is").get("profit"),
         side("base").get("trades"), side("base").get("profit"), side("base").get("expectancy"), side("base").get("returns"),
         side("tuned").get("trades"), side("tuned").get("profit"), side("tuned").get("expectancy"),
         side("tuned").get("returns"), res.get("duration_s"), analyze.REVISION, analyze.config_digest(task["exchange"]),
         task["candles"], task["seed"], Jsonb({**res["robustness"], "_settings": robustness.settings(core_config.load_config()["confidence"])})
         if res.get("robustness") is not None else None,
         res.get("hyperopt_s"), res.get("backtest_s"), task["tune"]["sampler"], task["tune"]["spaces"], res.get("epochs_run")))
    conn.execute("DELETE FROM walkforward_trades WHERE strategy = %s AND exchange = %s AND fold_start = %s",
                 (task["name"], task["exchange"], fold_start))
    rows = [(task["name"], task["exchange"], v, fold_start, *t) for v in ("base", "tuned") for t in side(v).get("dated", [])]
    if rows:
        with conn.cursor() as cur:
            cur.executemany("INSERT INTO walkforward_trades (strategy, exchange, variant, fold_start, pair, open_date, "
                            "close_date, profit_ratio) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)", rows)
    conn.execute("DELETE FROM walkforward_daily WHERE strategy = %s AND exchange = %s AND fold_start = %s",
                 (task["name"], task["exchange"], fold_start))
    days = [(task["name"], task["exchange"], v, fold_start, *d) for v in ("base", "tuned") for d in side(v).get("daily", [])]
    if days:
        with conn.cursor() as cur:
            cur.executemany("INSERT INTO walkforward_daily (strategy, exchange, variant, fold_start, day, ret, trades) "
                            "VALUES (%s, %s, %s, %s, %s, %s, %s)", days)


def arms(conn) -> list[dict]:
    """The sampler A/B so far: per arm and search, the stored folds, their mean hyperopt seconds, epochs run, and
    out-of-sample uplift (tuned minus base expectancy). Judge an arm on the uplift, never on the in-sample score."""
    rows = conn.execute("""
        SELECT sampler, spaces, count(*), avg(hyperopt_s), avg(epochs_run)::float8,
               avg(tuned_expectancy - base_expectancy) FILTER (WHERE tuned_expectancy IS NOT NULL
                                                             AND base_expectancy IS NOT NULL)
        FROM walkforward WHERE ok AND sampler IS NOT NULL GROUP BY 1, 2 ORDER BY 1, 2""").fetchall()
    return [{"sampler": s, "spaces": sp, "folds": n, "hyperopt_s": h, "epochs_run": e, "oos_uplift": u}
            for s, sp, n, h, e, u in rows]


def deadline(spent: float = 0.0) -> float | None:
    """When this pod stops starting work: WF_BUDGET_S less the seconds the Job used before this pod started."""
    return time.monotonic() + BUDGET_S - spent if BUDGET_S else None


class OutOfTime(Exception):
    """A fold's first memory hold came after WF_BUDGET_S ran out: the fold is left for the next run."""


def run_folds(conn, runner: Runner, today: dt.date, report: dict, stop_at: float | None = None) -> bool:
    """This shard's folds, stored as each finishes; True unless more than FAIL_SHARE of them failed;
    LONE_FAILURES among several folds are tolerated, per shard. stop_at: deadline()."""
    found = candidates(conn, runner.has)
    todo, cached, skipped = plan(conn, found, analyze.coverage(conn), today, runner.version())
    gone = SHARD == 0 and sum(not runner.has(f) for f, in conn.execute("SELECT file FROM strategies WHERE load_error IS NULL"))
    if gone:  # one shard says it, as the shards' skipped lists are merged
        skipped.insert(0, f"{gone} strategies the table lists have no file in this image, left out until analysis prunes them")
    report.update(candidates=[s["name"] for s in found], folds_run=len(todo), folds_cached=cached,
                  skipped=skipped[:100])
    print(f"walkforward: shard {SHARD + 1}/{SHARDS}: {len(found)} candidates on {' '.join(EXCHANGES)}, {len(todo)} folds "
          f"to run, {cached} cached, {len(skipped)} skipped, {WORKERS} workers", flush=True)
    failed, done, failures = 0, 0, []
    budget = analyze.Budget(MEMORY_GB)
    left = 0

    def out_of_time() -> bool:
        return stop_at is not None and time.monotonic() >= stop_at

    def run(t):
        c = core_config.load_config()["confidence"]
        gb = {"native": analyze.task_gb(t["exchange"], t["timeframe"], max(TRAIN_DAYS + 31, (t["fold"][2] - t["fold"][0]).days),
                                        HYPEROPT_LOAD),
              "detail": analyze.task_gb(t["exchange"], c["detail_timeframe"], c["detail_chunk_days"])}
        started = []

        @contextlib.contextmanager
        def hold(kind):
            # The fold takes its holds itself (Cli.fold), since it frees the native one while its detail pieces run.
            # Its first hold reads the clock once it has room, so a fold queued behind others does not start past it.
            with budget.hold(gb[kind]):
                if not started:
                    if out_of_time():
                        raise OutOfTime
                    started.append(True)
                yield

        if out_of_time():
            return None  # out of time: left for the next run
        try:
            return runner.fold(t["name"], t["file"], t["exchange"], t["fold"], t["seed"], hold=hold)
        except OutOfTime:
            return None

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futs = {pool.submit(run, t): t for t in todo}
        try:
            for fut in as_completed(futs):
                task = futs[fut]
                try:
                    res = fut.result()
                except Exception as e:  # one fold's runner bug must not lose the others
                    res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
                if res is None:
                    left += 1
                    continue
                store(conn, task, res)
                done += 1
                if not res["ok"] and not res.get("no_data"):
                    failed += 1
                    failures.append(f"{task['name']} {task['exchange']} {task['fold'][1]:%Y-%m}: {res['error']}"[:300])
                    print(f"walkforward: fold failed: {failures[-1]}", flush=True)
                print(f"walkforward: {done}/{len(todo)} folds, {failed} failed", flush=True)
        except BaseException:
            pool.shutdown(cancel_futures=True)
            raise
    if left:
        print(f"walkforward: budget of {BUDGET_S:.0f}s spent, {left} folds left for the next run", flush=True)
    report.update(folds_failed=failed, folds_left=left, failures=failures[:100])
    return failed <= max(FAIL_SHARE * done, LONE_FAILURES if done > 1 else 0)


REPLAYS = """
SELECT w.strategy, w.exchange, w.train_start, w.fold_start, w.test_end, w.cache_key, w.params, w.robustness,
       s.file, s.file_hash, s.timeframe
FROM walkforward w JOIN strategies s ON s.name = w.strategy
WHERE w.ok AND w.params IS NOT NULL AND w.robustness IS NOT NULL AND w.test_end <= %s AND s.load_error IS NULL
ORDER BY w.fold_start DESC, w.strategy, w.exchange
"""


def replay_plan(conn, pairs: set[tuple], ft_version: str, has) -> list[dict]:
    """This shard's stored folds of pairs whose delay and nudge scenarios are missing: tuned, cache key current
    (a stale fold reruns in run_folds first), settings current. A fold with every scenario stored, failed or not,
    is done: an error is evidence, as in robustness.run."""
    c = core_config.load_config()["confidence"]
    settings = robustness.settings(c)
    days: dict[tuple[str, str], dict] = {}
    out = []
    for (name, ex, train_start, fold_start, test_end, key, params, stored, file, file_hash,
         timeframe) in conn.execute(REPLAYS, (core_config.load_config()["lockbox"]["start"],)):
        if ((name, ex) not in pairs or not has(file) or ex not in venues(name) or (ONLY and name not in ONLY)
                or analyze.shard_of(name, ex, SHARDS) != SHARD or stored.get("_settings") != settings
                or set(robustness.plan(c, params, REPLAY_KINDS)) <= set(stored)):
            continue
        fold = (train_start, fold_start, test_end)
        tune = tuning(name, file, metrics.seed_of(name, ex, fold_start))
        try:
            analyze.dropped_pairs(ex)
        except analyze.MarketsUnavailable:  # plan() already reported the venue as skipped
            continue
        if fold_key(file_hash, ex, fold, ft_version, fold_candles(ex, timeframe, fold, days), tune) == key:
            out.append({"name": name, "exchange": ex, "file": file, "timeframe": timeframe, "fold": fold,
                        "key": key, "params": params})
    return out


def replay_folds(conn, runner: Runner, report: dict, stop_at: float | None = None) -> bool:
    """The second pass, after run_folds: entry delay and parameter nudge replays for the pairs whose other
    confidence gates pass (confidence.cleared_pairs), merged into each fold's stored robustness beside its detail
    scenario and _settings. It shares run_folds' deadline, so during a fold backlog the replays wait for it to drain,
    as a verdict does. False when replay runners raised more than run_folds tolerates; such a fold retries next run."""
    todo = replay_plan(conn, confidence.cleared_pairs(conn, core_config.load_config()), runner.version(), runner.has)
    print(f"walkforward: shard {SHARD + 1}/{SHARDS}: {len(todo)} folds to replay for delay and nudges", flush=True)
    budget = analyze.Budget(MEMORY_GB)
    failures, done, left = [], 0, 0

    def run(t):
        with budget.hold(analyze.task_gb(t["exchange"], t["timeframe"], 31)):
            if stop_at is not None and time.monotonic() >= stop_at:
                return None
            return runner.replay(t["name"], t["file"], t["exchange"], t["fold"], t["params"])

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futs = {pool.submit(run, t): t for t in todo}
        try:
            for fut in as_completed(futs):
                task = futs[fut]
                try:
                    res = fut.result()
                except Exception as e:  # one replay's runner bug must not lose the others
                    failures.append(f"{task['name']} {task['exchange']} {task['fold'][1]:%Y-%m}: {type(e).__name__}: {e}"[:300])
                    print(f"walkforward: replay failed: {failures[-1]}", flush=True)
                    continue
                if res is None:
                    left += 1
                    continue
                conn.execute("UPDATE walkforward SET robustness = robustness || %s WHERE strategy = %s AND exchange = %s "
                             "AND fold_start = %s AND cache_key = %s",
                             (Jsonb(res), task["name"], task["exchange"], task["fold"][1], task["key"]))
                done += 1
        except BaseException:
            pool.shutdown(cancel_futures=True)
            raise
    report.update(replays_run=done, replays_failed=len(failures), replays_left=left, replay_failures=failures[:100])
    return len(failures) <= max(FAIL_SHARE * done, LONE_FAILURES if done > 1 else 0)


def finish(conn, job: str, shards: list[tuple]) -> bool:
    """The post steps, once per run, and the run's `walkforward` row: the shards' counts summed, their lists joined."""
    raws = [r for _, _, r in shards]
    report: dict = {k: raws[0].get(k) for k in ("exchanges", "universe", "folds", "train_days", "epochs",
                                                 "epochs_roi", "early_stop", "samplers", "loss")}
    report["shards"] = len(raws)
    for k in ("folds_run", "folds_cached", "folds_failed", "folds_left", "replays_run", "replays_failed", "replays_left"):
        report[k] = sum(r.get(k) or 0 for r in raws)
    report["candidates"] = list(dict.fromkeys(x for r in raws for x in r.get("candidates") or []))
    for k in ("skipped", "failures", "replay_failures"):
        report[k] = [x for r in raws for x in r.get(k) or []][:100]
    errors = [r["error"] for r in raws if r.get("error")]
    if errors:
        report["error"] = "; ".join(errors)[:1000]
    ok = all(o for _, o, _ in shards)
    try:
        report["arms"] = arms(conn)
        report.update(confidence.run(conn))
        report.update(book.run(conn))
        report.update(mixtures.run(conn))
    except Exception as e:
        report["error"] = f"{report.get('error', '')}; post: {type(e).__name__}: {e}".lstrip("; ")
        traceback.print_exc()
        ok = False
    conn.execute("INSERT INTO runs (kind, name, raw, started_at, finished_at, ok) VALUES ('walkforward', %s, %s, %s, "
                 "now(), %s)", (job, Jsonb(report), min(t for t, _, _ in shards), ok))
    print(f"walkforward: done: {json.dumps({k: v for k, v in report.items() if k not in ('failures', 'skipped')})}",
          flush=True)
    return ok


def main(runner: Runner | None = None, today: dt.date | None = None) -> int:
    runner = runner or Cli()
    today = today or dt.datetime.now(dt.timezone.utc).date()
    with Reconnecting() as conn:
        started = dt.datetime.now(dt.timezone.utc)
        job = JOB or f"{started:%Y-%m-%d %H:%M:%S.%f}"
        name = f"{job}#{SHARD}"
        shard_id = (conn.execute("SELECT id FROM runs WHERE kind = 'walkforward_shard' AND name = %s AND finished_at IS NULL",
                                 (name,)).fetchone()
                    or conn.execute("INSERT INTO runs (kind, name, raw, started_at) VALUES ('walkforward_shard', %s, '{}', %s) "
                                    "RETURNING id", (name, started)).fetchone())[0]
        spent = conn.execute("SELECT extract(epoch FROM %s - min(started_at))::float FROM runs WHERE kind = 'walkforward_shard' "
                             "AND split_part(name, '#', 1) = %s", (started, job)).fetchone()[0]
        report: dict = {"exchanges": EXCHANGES, "universe": universe.describe_all(analyze.USER_DATA, EXCHANGES), "folds": FOLDS,
                        "train_days": TRAIN_DAYS, "epochs": EPOCHS, "epochs_roi": EPOCHS_ROI, "early_stop": EARLY_STOP,
                        "samplers": SAMPLERS, "loss": LOSS, "shard": SHARD, "shards": SHARDS}
        ok = False
        try:
            stop_at = deadline(spent)
            ok = run_folds(conn, runner, today, report, stop_at)
            ok = replay_folds(conn, runner, report, stop_at) and ok
        except Exception as e:  # recorded, so the last shard still finishes the run over the others' folds
            ok = False
            report["error"] = f"{type(e).__name__}: {e}"
            traceback.print_exc()
        shards = close_shard(conn, "walkforward", shard_id, job, report, ok, SHARDS)
        if shards is not None:
            ok = finish(conn, job, shards) and ok
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
