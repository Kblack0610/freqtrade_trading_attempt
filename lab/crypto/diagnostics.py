"""The system's own health checks per venue (tr-606), written to system_diagnostics by the nightly analysis.

Two checks from Systematic Trading: the venue's realised annual volatility against the book's target (Ch9), and the
mean absolute combined forecast against its design value of 10 (Ch7). They report only; nothing promotes or
relegates on them. thresholds: lab/core/gates.toml [diagnostics].
"""

from pathlib import Path

import pandas as pd

from lab import forecasts
from lab.core import db, risk
from lab.core.config import gate
from lab.crypto import variations
from lab.families import generate


def vol_gate(returns, target: float, cfg: dict) -> dict:
    """Realised annual volatility of the system's daily returns within `vol_tolerance` of the target."""
    d = cfg["diagnostics"]
    vol = risk.annual_vol(returns) if len(returns) >= d["min_days"] else None
    ok = vol is not None and abs(vol / target - 1) <= d["vol_tolerance"]
    return gate("realised_vol", vol, f"within {d['vol_tolerance']:.0%} of the target {target:.0%}", ok)


def forecast_gate(closes: dict[str, pd.Series], weights: dict[int, float], fdm: float, cfg: dict) -> dict:
    """The mean absolute combined forecast over every pair-day, near `forecast_target`."""
    d = cfg["diagnostics"]
    parts = [forecasts.combined(c, weights, fdm).abs().dropna() for c in closes.values() if len(c) > 1]
    mean = float(pd.concat(parts).mean()) if parts else None
    want = d["forecast_target"]
    ok = mean is not None and abs(mean / want - 1) <= d["forecast_tolerance"]
    return gate("mean_abs_forecast", mean, f"within {d['forecast_tolerance']:.0%} of {want:g}", ok)


def read_closes(pairs: dict[str, Path]) -> dict[str, pd.Series]:
    out = {}
    for p, f in pairs.items():
        if f.exists():
            c = pd.read_feather(f, columns=["date", "close"])
            out[p] = pd.Series(c["close"].to_numpy(), index=pd.to_datetime(c["date"], utc=True))
    return out


def store_diagnostics(conn, files: dict[str, dict[str, Path]], cfg: dict) -> dict:
    """Rebuilds system_diagnostics from the venues' daily candle files and the system's strategy_daily rows."""
    fam = variations.system_family()
    fdm, _ = generate.multipliers(fam)
    weights = {int(k): v for k, v in fam["forecast"]["weights"].items()}
    target, name = generate.book_target(), variations.system(fam)
    rows = []
    for ex, pairs in sorted(files.items()):
        rets = [r[0] for r in conn.execute("SELECT ret FROM strategy_daily WHERE strategy = %s AND exchange = %s "
                                           "ORDER BY day", (name, ex)).fetchall()]
        for g in (vol_gate(rets, target, cfg), forecast_gate(read_closes(pairs), weights, fdm, cfg)):
            rows.append({"exchange": ex, **g})

    def rebuild():
        conn.execute("DELETE FROM system_diagnostics")
        with conn.cursor() as cur:
            cur.executemany("INSERT INTO system_diagnostics (exchange, gate, value, need, pass) VALUES "
                            "(%(exchange)s, %(gate)s, %(value)s, %(need)s, %(pass)s)", rows)
    db.atomically(conn, rebuild)
    return {"diagnostics": len(rows), "diagnostics_failing": sum(not r["pass"] for r in rows)}
