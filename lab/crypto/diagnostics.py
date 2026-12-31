"""The system's nightly diagnostics (Systematic Trading Ch15, docs/systematic-trading.md): five checks per venue,
written to system_diagnostics with the night's date. They report only; nothing re-fits a weight, scalar or multiplier
from them (Epilogue). Thresholds are lab/core/gates.toml [diagnostics].

- realised_vol: the annual volatility of the system's daily returns over the window, against the book's one target
  (lab/core/risk.py book_vol_target); in band when their ratio is within vol_ratio_low..vol_ratio_high.
- forecast_abs: the mean absolute combined forecast over the venue's pairs and the window, near 10 (Ch7).
- turnover: round trips a year, against the turnover at which cost reaches the speed limit.
- cost_sr: a year's cost in Sharpe units, from 0 to the speed limit [risk] max_cost_sr (Ch12). Below 0 is a broken fee.
- min_position: the smallest pair's position at forecast 20 on the paper wallet, against min_lots venue minimum orders.
"""
from __future__ import annotations

import datetime as dt
import math
import tomllib
from pathlib import Path

import pandas as pd

from lab import forecasts
from lab.core import risk
from lab.families import generate

COLS = ["as_of", "strategy", "exchange", "diagnostic", "value", "low", "high", "ok"]


def row(check: str, value: float | None, low: float | None, high: float | None) -> dict:
    ok = None if value is None or not math.isfinite(value) else (low is None or value >= low) and (high is None or value <= high)
    return {"diagnostic": check, "value": value, "low": low, "high": high, "ok": ok}


def closes(paths: dict[str, Path]) -> dict[str, pd.Series]:
    out = {}
    for pair, path in paths.items():
        if path.exists():
            df = pd.read_feather(path, columns=["date", "close"])
            out[pair] = pd.Series(df["close"].to_numpy(), index=pd.to_datetime(df["date"], utc=True))
    return out


def forecast_abs(prices: dict[str, pd.Series], weights: dict[int, float], fdm: float, days: int) -> float | None:
    got = [forecasts.combined(c, weights, fdm).iloc[-days:].abs().mean() for c in prices.values()]
    got = [g for g in got if math.isfinite(g)]
    return float(sum(got) / len(got)) if got else None


def min_position(prices: dict[str, pd.Series], fam: dict, target: float, idm: float) -> float | None:
    """The smallest forecast-20 position over the pairs, at the family's paper wallet and equal instrument weights."""
    wallet, weight = fam["config"]["dry_run_wallet"], 1 / fam["instruments"]["count"]
    vols = [risk.price_vol(c).iloc[-1] * math.sqrt(risk.YEAR) for c in prices.values() if len(c)]
    got = [risk.position_value(wallet, target, forecasts.CAP, v, weight, idm) for v in vols if math.isfinite(v) and v > 0]
    return min(got) if got else None


def checks(conn, strategy: str, exchange: str, prices: dict[str, pd.Series], fam: dict, cfg: dict) -> list[dict]:
    d, r = cfg["diagnostics"], cfg["risk"]
    days = d["days"]
    target = risk.book_vol_target(r)
    rets = [x for (x,) in conn.execute("SELECT ret FROM strategy_daily WHERE strategy = %s AND exchange = %s "
                                       "ORDER BY day DESC LIMIT %s", (strategy, exchange, days))]
    vol = risk.annual_vol(rets) if len(rets) >= d["min_days"] else None
    win = conn.execute("SELECT turnover, cost_sr FROM strategy_windows WHERE strategy = %s AND exchange = %s AND win = %s",
                       (strategy, exchange, d["window"])).fetchone()
    turnover, cost_sr = win if win else (None, None)
    turn_limit = turnover * r["max_cost_sr"] / cost_sr if turnover is not None and cost_sr else None
    fdm, idm = generate.multipliers(fam)
    weights = {int(k): v for k, v in fam["forecast"]["weights"].items()}
    lots = fam["instruments"]["min_lots"] * d["min_order"]
    return [row("realised_vol", None if vol is None else vol / target, d["vol_ratio_low"], d["vol_ratio_high"]),
            row("forecast_abs", forecast_abs(prices, weights, fdm, days), d["forecast_abs_low"], d["forecast_abs_high"]),
            row("turnover", turnover, None, turn_limit),
            row("cost_sr", cost_sr, 0.0, r["max_cost_sr"]),
            row("min_position", min_position(prices, fam, target, idm), lots, None)]


def run(conn, files: dict[str, dict[str, Path]], cfg: dict, today: dt.date | None = None) -> dict:
    """Each system strategy's checks on every venue with daily candles (`files`, venue -> pair -> 1d feather)."""
    today = today or dt.datetime.now(dt.timezone.utc).date()
    rows = []
    for family in generate.families():
        fam = tomllib.loads((family / "family.toml").read_text(encoding="utf-8"))
        for name, *_ in generate.rungs(fam):
            for exchange, paths in files.items():
                prices = closes(paths)
                rows += [{"as_of": today, "strategy": name, "exchange": exchange, **c}
                         for c in checks(conn, name, exchange, prices, fam, cfg)]
    with conn.transaction():
        conn.execute("DELETE FROM system_diagnostics WHERE as_of = %s", (today,))
        for r in rows:
            conn.execute(f"INSERT INTO system_diagnostics ({', '.join(COLS)}) VALUES ({', '.join(['%s'] * len(COLS))})",
                         [r[c] for c in COLS])
    return {"diagnostics": len(rows), "diagnostics_failing": sum(r["ok"] is False for r in rows)}
