#!/usr/bin/env python3
"""Survivorship gain by liquidity band: whether a strategy's point-in-time universe rerun beats its whitelist folds on
pairs a real order could fill.

lab/crypto/survivorship.py reruns each tuned fold's test month over every pair the venue listed then, and the
confidence gate reads the rerun's mean a trade against the whitelist's (the gap). A universe holds thin and dying
pairs whose backtest fills at the candle price a real order would not get. This splits both sides' trades by the
pair's liquidity in that test month, from its 1h candles on disk:

- volume: the median daily quote volume (close x volume summed per UTC day, over the days it has candles);
- spread: the Abdi-Ranaldo (2017) close-high-low estimate on the month's 1h bars, sqrt(max(mean(4 (c_t - eta_t)
  (c_t - eta_t+1)), 0)) with c the log close and eta the mean log high and low. A proxy, since the venue's book history
  is not stored for delisted pairs: it ranks pairs (BTC/USDT reads about 0.3%, a pair with no trade in most hours
  several percent) but reads high in absolute terms, so it does not price a fill;
- delisting: the pair's candles stop a day or more before the month ends (survivorship.plan's `ended`).

and prints, per strategy, the gate's gap (the rerun's mean a trade against every whitelist trade of the same folds,
walkforward.tuned_returns), the gap again with only the universe trades on fillable pairs (volume and spread past
FILLABLE, not delisting) or without the delisting pairs, and each band's trades and mean. The whitelist side of a band
counts only folds whose trades walkforward_trades dates in full; older folds have no pairs there. Universe trades come from the stored rerun's `dated`; a row stored
before survivorship kept pairs needs `--rerun`, which backtests the fold again over the same pairs (same runner as the
analysis job) and does not write the row.

usage: python -m lab.crypto.survivorship_bands [--rerun] [--json out.json] STRATEGY ...
"""

import argparse
import datetime as dt
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from functools import cache

import numpy as np
import pandas as pd

from lab.crypto import backfill, survivorship
from lab.crypto.listings import VENUE  # the one venue with a point-in-time universe

VOLUME_EDGES = (10_000.0, 100_000.0, 1_000_000.0)  # median daily quote volume, USDT
SPREAD_EDGES = (0.003, 0.006, 0.012)  # the spread estimate, a share of price
FILLABLE = {"volume": 100_000.0, "spread": 0.006}  # at least this volume, under this spread, not delisting

RERUN_FOLDS = """
SELECT w.strategy, w.fold_start, w.test_end, w.train_start, w.params, w.survivorship, s.file, w.tuned_returns
FROM walkforward w JOIN strategies s ON s.name = w.strategy
WHERE w.exchange = %s AND w.strategy = ANY(%s) AND (w.survivorship->>'ok')::bool
ORDER BY w.strategy, w.fold_start
"""
WHITELIST = """
SELECT fold_start, pair, profit_ratio FROM walkforward_trades
WHERE strategy = %s AND exchange = %s AND variant = 'tuned' AND fold_start = ANY(%s)
"""
WINDOWS = "SELECT pair, last_ts FROM pair_windows WHERE exchange = %s"


def bands(edges: tuple, unit) -> list[str]:
    lo = ["<" + unit(edges[0])] + [f"{unit(a)}-{unit(b)}" for a, b in zip(edges, edges[1:])]
    return lo + [">=" + unit(edges[-1])]


def usd_label(x: float) -> str:
    return f"{x / 1e6:g}M" if x >= 1e6 else f"{x / 1e3:g}k"


def share_label(x: float) -> str:
    return f"{x:.1%}"


VOLUME_BANDS = bands(VOLUME_EDGES, usd_label)
SPREAD_BANDS = bands(SPREAD_EDGES, share_label)


def band(x: float | None, edges: tuple, names: list[str]) -> str:
    return "no candles" if x is None or np.isnan(x) else names[int(np.searchsorted(edges, x, side="right"))]


def spread_estimate(bars: pd.DataFrame) -> float:
    """Abdi-Ranaldo's estimate over consecutive high-low-close bars, a share of price."""
    c = np.log(bars["close"].to_numpy())
    eta = (np.log(bars["high"].to_numpy()) + np.log(bars["low"].to_numpy())) / 2
    if len(c) < 2:
        return float("nan")
    s2 = 4 * (c[:-1] - eta[:-1]) * (c[:-1] - eta[1:])
    return float(np.sqrt(max(float(np.mean(s2)), 0.0)))


@cache
def _hourly(exchange: str, pair: str) -> pd.DataFrame | None:
    path = backfill.series_file(exchange, pair, "1h")
    if not backfill.readable(path):
        return None
    df = pd.read_feather(path, columns=["date", "high", "low", "close", "volume"])
    return df.set_index(pd.to_datetime(df["date"], utc=True)).drop(columns="date").sort_index()


def liquidity(exchange: str, pair: str, start: dt.date, end: dt.date) -> dict:
    """The pair's median daily quote volume and spread estimate over [start, end)."""
    h = _hourly(exchange, pair)
    h = None if h is None else h[(h.index >= pd.Timestamp(start, tz="UTC")) & (h.index < pd.Timestamp(end, tz="UTC"))]
    if h is None or h.empty:
        return {"volume": None, "spread": None}
    quote = (h["close"] * h["volume"]).resample("1D").sum()
    days = h["close"].resample("1D").count() > 0
    return {"volume": float(quote[days].median()), "spread": spread_estimate(h)}


def tag(trades: list[tuple], liq: dict, ended: set[str]) -> list[dict]:
    """(pair, ratio) trades with the pair's bands in that month."""
    out = []
    for pair, ratio in trades:
        q = liq.get(pair) or {"volume": None, "spread": None}
        fillable = (q["volume"] is not None and q["volume"] >= FILLABLE["volume"] and q["spread"] is not None
                    and q["spread"] < FILLABLE["spread"] and pair not in ended)
        out.append({"pair": pair, "ratio": ratio, "volume": band(q["volume"], VOLUME_EDGES, VOLUME_BANDS),
                    "spread": band(q["spread"], SPREAD_EDGES, SPREAD_BANDS), "delisting": pair in ended,
                    "fillable": fillable})
    return out


def mean(xs: list[float]) -> float | None:
    return float(np.mean(xs)) if xs else None


def band_gaps(universe: list[dict], whitelist: list[dict], whitelist_all: list[float]) -> dict:
    """Trades and mean a trade per band on both sides, and the gap against every whitelist trade with the universe
    pooled, on fillable pairs only, and without delisting pairs."""
    total = sum(t["ratio"] for t in universe)

    def by(key: str, names: list) -> list[dict]:
        rows = []
        for name in names:
            u = [t["ratio"] for t in universe if t[key] == name]
            w = [t["ratio"] for t in whitelist if t[key] == name]
            if u or w:
                rows.append({"band": name, "universe_trades": len(u), "universe_mean": mean(u),
                             "universe_share_of_sum": sum(u) / total if total else None,
                             "whitelist_trades": len(w), "whitelist_mean": mean(w)})
        return rows

    base = mean(whitelist_all)

    def gap(keep) -> dict:
        u = [t["ratio"] for t in universe if keep(t)]
        mu = mean(u)
        return {"universe_trades": len(u), "universe_mean": mu, "gap": None if mu is None or base is None else mu - base}

    return {"whitelist_trades": len(whitelist_all), "whitelist_dated": len(whitelist), "whitelist_mean": base,
            "volume": by("volume", VOLUME_BANDS + ["no candles"]),
            "spread": by("spread", SPREAD_BANDS + ["no candles"]),
            "gap_all": gap(lambda t: True),
            "gap_fillable": gap(lambda t: t["fillable"]),
            "gap_without_delisting": gap(lambda t: not t["delisting"]),
            "delisting_trades": sum(t["delisting"] for t in universe)}


def universe_trades(fold: dict, runner, ended: set[str]) -> list[tuple] | None:
    s = fold["survivorship"]
    if s.get("dated") is not None:
        return [(p, r) for p, _, _, r in s["dated"]]
    if runner is None:
        return None
    pairs = sorted(s["candles"])  # the rerun's own pairs, not today's coverage
    res = runner.rerun(fold["strategy"], fold["file"], VENUE, (fold["train_start"], fold["fold_start"],
                                                                     fold["test_end"]), fold["params"], pairs)
    if not res["ok"]:
        raise RuntimeError(f"{fold['strategy']} {fold['fold_start']:%Y-%m}: {res.get('error')}")
    out = survivorship.summarize(res, ended)
    if abs((out["expectancy"] or 0) - (s.get("expectancy") or 0)) > 1e-9 or out["trades"] != s.get("trades"):
        print(f"bands: {fold['strategy']} {fold['fold_start']:%Y-%m} rerun differs from the stored one: "
              f"{out['trades']} trades {out['expectancy']} against {s.get('trades')} {s.get('expectancy')}", flush=True)
    return [(p, r) for p, _, _, r in out["dated"]]


def measure_strategies(conn, strategies: list[str], runner=None, workers: int = 4) -> dict:
    folds = [dict(zip(["strategy", "fold_start", "test_end", "train_start", "params", "survivorship", "file",
                       "tuned_returns"], r))
             for r in conn.execute(RERUN_FOLDS, (VENUE, strategies))]
    last = dict(conn.execute(WINDOWS, (VENUE,)).fetchall())

    def ended_of(f):
        cut = pd.Timestamp(f["test_end"], tz="UTC") - dt.timedelta(days=1)
        return {p for p in f["survivorship"]["candles"] if p in last and last[p] < cut}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        got = list(pool.map(lambda f: universe_trades(f, runner, ended_of(f)), folds))
    out = {}
    for name in strategies:
        mine = [(f, u) for f, u in zip(folds, got) if f["strategy"] == name]
        if not mine or any(u is None for _, u in mine):
            out[name] = {"error": "no stored rerun with pairs: run with --rerun" if mine else "no rerun folds"}
            continue
        months = [f["fold_start"] for f, _ in mine]
        wl = {}
        for fs, pair, ratio in conn.execute(WHITELIST, (name, VENUE, months)):
            wl.setdefault(fs, []).append((pair, float(ratio)))
        uni, white, white_all = [], [], []
        for f, u in mine:
            ended = ended_of(f)
            returns = f["tuned_returns"] or []
            white_all += returns
            dated = wl.get(f["fold_start"], [])
            dated = dated if len(dated) == len(returns) else []  # a fold with no or partial pairs stays out of the bands
            pairs = {p for p, _ in u} | {p for p, _ in dated}
            liq = {p: liquidity(VENUE, p, f["fold_start"], f["test_end"]) for p in pairs}
            uni += tag(u, liq, ended)
            white += tag(dated, liq, set())
        out[name] = {"folds": len(mine), **band_gaps(uni, white, white_all)}
    return out


def cell(x: float | None, share: bool = False) -> str:
    return "n/a" if x is None else (f"{x:.0%}" if share else f"{x:+.4f}")


def markdown(res: dict) -> str:
    thin = VOLUME_BANDS[0]
    lines = [f"| Strategy | Gap | Universe trades on fillable pairs | Gap, fillable pairs only | Share of the universe's "
             f"summed return from {thin} pairs | Gap without delisting pairs | Delisting trades |",
             "|---|---|---|---|---|---|---|"]
    for name, r in res.items():
        if "error" in r:
            lines.append(f"| {name} | {r['error']} | | | | | |")
            continue
        thin_share = next((b["universe_share_of_sum"] for b in r["volume"] if b["band"] == thin), None)
        lines.append(f"| {name} | {cell(r['gap_all']['gap'])} | {r['gap_fillable']['universe_trades']} of "
                     f"{r['gap_all']['universe_trades']} | {cell(r['gap_fillable']['gap'])} | {cell(thin_share, True)} | "
                     f"{cell(r['gap_without_delisting']['gap'])} | {r['delisting_trades']} |")
    for key, names, title in (("volume", VOLUME_BANDS, "median daily volume, USDT"),
                              ("spread", SPREAD_BANDS, "spread estimate")):
        lines += ["", f"By {title}. U: universe trades, mean a trade, share of the universe's summed return. "
                      "W: whitelist trades (folds with dated trades only), mean a trade.", "",
                  "| Strategy | W dated | " + " | ".join(names) + " | no candles |", "|---|---|" + "---|" * (len(names) + 1)]
        for name, r in res.items():
            if "error" in r:
                continue
            cells = {b["band"]: b for b in r[key]}
            row = []
            for b in names + ["no candles"]:
                c = cells.get(b)
                row.append("" if c is None else
                           f"U {c['universe_trades']} {cell(c['universe_mean'])} {cell(c['universe_share_of_sum'], True)}; "
                           f"W {c['whitelist_trades']} {cell(c['whitelist_mean'])}")
            lines.append(f"| {name} | {r['whitelist_dated']} of {r['whitelist_trades']} | " + " | ".join(row) + " |")
    return "\n".join(lines)


def report_cli(argv: list[str] | None = None) -> int:
    from lab.core.db import connect

    ap = argparse.ArgumentParser(description=__doc__.band_gaps("\n\n")[0])
    ap.add_argument("strategies", nargs="+")
    ap.add_argument("--rerun", action="store_true", help="backtest folds whose stored rerun has no pairs")
    ap.add_argument("--json", help="also write the full result here")
    ap.add_argument("--workers", type=int, default=4)
    a = ap.parse_args(argv)
    with connect() as conn:
        res = measure_strategies(conn, a.strategies, survivorship.Cli() if a.rerun else None, a.workers)
    if a.json:
        with open(a.json, "w") as f:
            json.dump(res, f, indent=1, default=str)
    print(markdown(res))
    return 0


if __name__ == "__main__":
    sys.exit(report_cli())
