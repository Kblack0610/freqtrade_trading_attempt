#!/usr/bin/env python3
"""Survivorship rerun: each tuned walk-forward fold's test month backtested again over the pairs its venue listed then.

A venue's whitelist is today's liquid survivors (lab/crypto/universe.py), so a walk-forward fold never trades a pair that
was later delisted. For each venue in lab/core/gates.toml [confidence] survivorship_venues, this takes every strategy's newest
survivorship_folds tuned folds and, for each, the pairs pair_listings lists in its test month (lab/crypto/listings.py),
delisted ones included. Coverage is the share of those pairs' candles, over the part of the month each was listed, found
on disk at the strategy's timeframe. A fold under survivorship_min_coverage stores its coverage alone; the rest are
backtested with the fold's tuned parameters on that universe (`overlay`: the universe's quote as stake currency,
StaticPairList allow_inactive so a delisted pair stays in). A trade still open when its pair's candles end inside the
month is kept, at its last candle, where `walkforward.stats` drops a force exit: that loss is what the rerun measures.

Results go to walkforward.survivorship, keyed to the fold's cache_key; a fold whose candles over its universe have not
changed is not rerun unless its backtest failed. Strategies absent from this image are left out. confidence.py's survivorship gate pools them. Runs as the analysis job's first step, on the lab
PVC, since walk-forward pods carry only the whitelist's candles (snapshot fetch). Starts nothing after
SURVIVORSHIP_BUDGET_S; what is left runs next night.
"""

import datetime as dt
import json
import os
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import cache
from pathlib import Path
from typing import Protocol

import numpy as np
import pandas as pd
from psycopg.types.json import Jsonb

from lab.core import config as core_config
from lab.crypto import analyze, backfill

# Change when an edit changes a stored rerun's result, so every fold reruns once.
IMPLEMENTATION = "tr-600"  # tr-600: keeps each trade's pair (dated)
BUDGET_S = float(os.environ.get("SURVIVORSHIP_BUDGET_S", "3600"))

FOLDS = """
SELECT w.strategy, w.exchange, w.train_start, w.fold_start, w.test_end, w.cache_key, w.params, w.survivorship,
       s.file, s.timeframe
FROM walkforward w JOIN strategies s ON s.name = w.strategy
WHERE w.ok AND w.params IS NOT NULL AND w.exchange = ANY(%s) AND w.test_end <= %s AND s.load_error IS NULL
ORDER BY w.strategy, w.exchange, w.fold_start DESC
"""
UNIVERSE = """
SELECT l.pair, w.first_ts, w.last_ts FROM pair_listings l JOIN pair_windows w USING (exchange, pair)
WHERE l.exchange = %s AND l.month = %s ORDER BY 1
"""


def settings(c: dict) -> dict:
    return {"min_coverage": c["survivorship_min_coverage"], "implementation": IMPLEMENTATION}


def newest(rows: list[dict], n: int) -> list[dict]:
    """Each strategy x venue's newest n folds, from rows ordered by strategy, venue and fold_start descending."""
    out, seen = [], {}
    for r in rows:
        k = (r["strategy"], r["exchange"])
        seen[k] = seen.get(k, 0) + 1
        if seen[k] <= n:
            out.append(r)
    return out


@cache
def _dates(exchange: str, pair: str, timeframe: str) -> np.ndarray:
    """The series' candle open times as epoch seconds, sorted; empty when there is no readable file."""
    path = backfill.series_file(exchange, pair, timeframe)
    if not backfill.readable(path):
        return np.array([], dtype=np.int64)
    ts = pd.to_datetime(pd.read_feather(path, columns=["date"])["date"], utc=True)
    return np.sort(ts.dt.as_unit("s").astype("int64").to_numpy())  # as_unit: pandas 3 keeps whatever unit it read


def coverage(exchange: str, timeframe: str, start: dt.date, end: dt.date, listed: list[tuple]) -> dict:
    """For each listed (pair, first_ts, last_ts), the candles on disk over [start, end) clipped to its window, against
    the candles that span should hold. Pairs with none are left out of the rerun; every pair counts in the share."""
    from freqtrade.exchange import timeframe_to_seconds

    step = timeframe_to_seconds(timeframe)
    lo_month = int(pd.Timestamp(start, tz="UTC").timestamp())
    hi_month = int(pd.Timestamp(end, tz="UTC").timestamp()) - step
    present = expected = 0
    found = {}
    for pair, first, last in listed:
        a = max(lo_month, int(first.timestamp()))
        a += -a % step  # the first candle open on the grid at or after it
        b = min(hi_month, int(last.timestamp()))
        b -= b % step
        if b < a:
            continue
        d = _dates(exchange, pair, timeframe)
        have = int(np.searchsorted(d, b, side="right") - np.searchsorted(d, a, side="left"))
        expected += (b - a) // step + 1
        present += have
        if have:
            found[pair] = have
    return {"listed": len(listed), "pairs": found, "present": present, "expected": expected,
            "coverage": present / expected if expected else None}


def overlay(pairs: list[str]) -> dict:
    """The config a rerun layers over the venue's: its universe as a static whitelist that keeps inactive (delisted)
    markets, in the universe's quote currency."""
    quotes = {p.split("/", 1)[1] for p in pairs}
    if len(quotes) != 1:
        raise ValueError(f"a universe must have one quote currency, not {sorted(quotes)}")
    return {"stake_currency": quotes.pop(), "exchange": {"pair_whitelist": sorted(pairs)},
            "pairlists": [{"method": "StaticPairList", "allow_inactive": True}]}


def summarize(res: dict, ended: set[str]) -> dict:
    """A rerun's trades in close order, each also dated with its pair (lab/crypto/survivorship_bands.py splits them by
    the pair's liquidity). Force exits are dropped as walkforward.stats drops them, except on a pair in
    `ended`, whose candles stop inside the month: that exit is the delisting."""
    t = res["trades"]
    if len(t) and "exit_reason" in t:
        t = t[(t["exit_reason"] != "force_exit") | t["pair"].isin(ended)]
    if len(t) and "close_date" in t:
        t = t.sort_values("close_date", kind="stable")
    returns = [float(x) for x in t["profit_ratio"]] if len(t) else []
    delisted = int(((t["exit_reason"] == "force_exit") & t["pair"].isin(ended)).sum()) if len(t) and "exit_reason" in t else 0
    dated = [(str(r.pair), r.open_date.isoformat(), r.close_date.isoformat(), float(r.profit_ratio))
             for r in t.itertuples()] if len(t) and {"pair", "open_date", "close_date"} <= set(t) else []
    return {"trades": len(returns), "expectancy": float(np.mean(returns)) if returns else None, "returns": returns,
            "delisting_exits": delisted, "dated": dated}


class Runner(Protocol):
    def has(self, file: str) -> bool: ...
    def rerun(self, strategy: str, file: str, exchange: str, fold: tuple, params: dict, pairs: list[str]) -> dict: ...


class Cli:
    def __init__(self):
        self.bt = analyze.Cli()

    def has(self, file: str) -> bool:
        return (analyze.REPO / file).is_file()

    def rerun(self, strategy: str, file: str, exchange: str, fold: tuple, params: dict, pairs: list[str]) -> dict:
        """The fold's test month with its tuned params written back as the file hyperopt exported, over `pairs`."""
        from lab.crypto.walkforward import isolate  # walkforward imports confidence, which this module must not reach

        with tempfile.TemporaryDirectory(prefix="surv-") as d:
            strat, params_file = isolate(file, Path(d))
            params_file.write_text(json.dumps({"strategy_name": strategy, "params": params, "ft_stratparam_v": 1}))
            return self.bt.backtest(strategy, exchange, fold[1], fold[2], overlay=overlay(pairs), strategy_path=strat)


def plan(conn, c: dict, has) -> list[dict]:
    """The folds to rerun or record: newest per strategy x venue, whose stored result is missing, of other settings,
    or of other candles, plus failed backtests. Strategies without files in this image are left out."""
    cols = ["strategy", "exchange", "train_start", "fold_start", "test_end", "cache_key", "params", "survivorship",
            "file", "timeframe"]
    rows = [dict(zip(cols, r)) for r in conn.execute(FOLDS, (c["survivorship_venues"], core_config.load_config()["lockbox"]["start"]))]
    gone = {r["strategy"] for r in rows if not has(r["file"])}
    if gone:
        print(f"survivorship: {len(gone)} strategies the table lists have no file in this image, left out", flush=True)
    want = settings(c)
    out = []
    for r in newest(rows, c["survivorship_folds"]):
        if r["strategy"] in gone:
            continue
        listed = conn.execute(UNIVERSE, (r["exchange"], r["fold_start"].replace(day=1))).fetchall()
        cov = coverage(r["exchange"], r["timeframe"], r["fold_start"], r["test_end"], listed)
        stored = r["survivorship"] or {}
        cached = stored.get("ok") or (stored.get("error") or "").startswith("not run: coverage")
        if cached and stored.get("settings") == want and stored.get("candles") == cov["pairs"]:
            continue
        # candles that stop a day or more before the month ends: the pair was delisted inside it
        ended = {p for p, _, last in listed if last < pd.Timestamp(r["test_end"], tz="UTC") - dt.timedelta(days=1)}
        out.append({**r, "cov": cov, "ended": ended})
    return out


def record(task: dict, c: dict, res: dict | None) -> dict:
    cov = task["cov"]
    out = {"settings": settings(c), "listed": cov["listed"], "covered_pairs": len(cov["pairs"]), "present": cov["present"],
           "expected": cov["expected"], "coverage": cov["coverage"], "candles": cov["pairs"]}
    if res is None:
        return {**out, "ok": False, "error": "not run: coverage under survivorship_min_coverage", "returns": []}
    if not res["ok"]:
        return {**out, "ok": False, "error": res.get("error") or "backtest failed", "returns": []}
    return {**out, "ok": True, "error": None, **summarize(res, task["ended"])}


def run(conn, runner: Runner, stop_at: float | None = None) -> dict:
    c = core_config.load_config()["confidence"]
    todo = plan(conn, c, runner.has)
    print(f"survivorship: {len(todo)} folds to rerun on {' '.join(c['survivorship_venues'])}", flush=True)
    budget = analyze.Budget(analyze.MEMORY_GB)
    done = failed = left = 0

    def one(t):
        cov = t["cov"]
        if cov["coverage"] is None or cov["coverage"] < c["survivorship_min_coverage"]:
            return record(t, c, None)
        days = (t["test_end"] - t["fold_start"]).days
        with budget.hold(analyze.task_gb(t["exchange"], t["timeframe"], days, pairs=len(cov["pairs"]))):
            if stop_at is not None and time.monotonic() >= stop_at:
                return None
            fold = (t["train_start"], t["fold_start"], t["test_end"])
            return record(t, c, runner.rerun(t["strategy"], t["file"], t["exchange"], fold, t["params"], list(cov["pairs"])))

    with ThreadPoolExecutor(max_workers=analyze.WORKERS) as pool:
        futs = {pool.submit(one, t): t for t in todo}
        for fut in as_completed(futs):
            t = futs[fut]
            try:
                doc = fut.result()
            except Exception as e:  # one rerun's runner bug must not lose the others; it reruns next night
                failed += 1
                print(f"survivorship: {t['strategy']} {t['exchange']} {t['fold_start']:%Y-%m}: {type(e).__name__}: {e}", flush=True)
                continue
            if doc is None:
                left += 1
                continue
            conn.execute("UPDATE walkforward SET survivorship = %s WHERE strategy = %s AND exchange = %s AND fold_start = %s "
                         "AND cache_key = %s", (Jsonb(doc), t["strategy"], t["exchange"], t["fold_start"], t["cache_key"]))
            done += 1
            if not doc["ok"] and not doc["error"].startswith("not run"):
                failed += 1
                print(f"survivorship: {t['strategy']} {t['exchange']} {t['fold_start']:%Y-%m}: {doc['error']}", flush=True)
    out = {"survivorship_run": done, "survivorship_failed": failed, "survivorship_left": left}
    print(f"survivorship: {json.dumps(out)}", flush=True)
    return out


def main(runner: Runner | None = None) -> int:
    from lab.core.db import connect

    with connect(autocommit=True) as conn:
        out = run(conn, runner or Cli(), time.monotonic() + BUDGET_S if BUDGET_S else None)
    return 1 if out["survivorship_failed"] > max(analyze.FAIL_SHARE * out["survivorship_run"], 1) else 0


if __name__ == "__main__":
    sys.exit(main())
