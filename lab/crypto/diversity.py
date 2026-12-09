#!/usr/bin/env python3
"""BTC-residual daily returns and their clusters: how many different bets the strategies make.

`residuals` takes BTC's beta out of each strategy's daily returns, and the nightly analysis groups what is left into
clusters (`clusters`, lab/crypto/analyze.py cluster_rows): a cluster is one bet, whatever its labels. `config` is the
[diversity] section of lab/core/gates.toml. Nothing here writes: it reads the tables the nightly analysis fills.
"""

from pathlib import Path

import numpy as np
import pandas as pd
from scipy.cluster.hierarchy import fcluster, linkage
from scipy.spatial.distance import squareform

from lab.core import config as core_config

DAYS_A_MONTH = 365.25 / 12


def config(path: Path | None = None) -> dict:
    return (core_config.load_config(path) if path else core_config.load_config())["diversity"]


def residuals(returns: pd.DataFrame, btc: pd.Series) -> pd.DataFrame:
    """Pure: each column of daily returns less beta x BTC's daily return, beta by least squares over the days they
    share (0 when under two). BTC is the one return source most strategies share (on 2026-11-09 the first principal
    component of the binanceus 365-day matrix was 28% of the variance at rho 0.84 with BTC), so what is left is what
    each strategy adds. A day BTC has no return keeps the strategy's own."""
    if returns.empty:
        return returns
    btc = btc.set_axis(pd.to_datetime(btc.index))
    out = {}
    for col in returns.columns:
        r = returns[col].dropna()
        r = r.set_axis(pd.to_datetime(r.index))
        both = pd.concat([r, btc], axis=1, join="inner").dropna()
        var = both.iloc[:, 1].var() if len(both) > 1 else 0.0
        beta = both.iloc[:, 0].cov(both.iloc[:, 1]) / var if var > 0 else 0.0
        out[col] = r - beta * btc.reindex(r.index).fillna(0.0)
    return pd.DataFrame(out)


def clusters(resid: pd.DataFrame, max_rho: float, min_days: int) -> dict:
    """Pure: column -> its cluster, from average-linkage clustering on 1 - |rho| of the residual returns, cut at
    1 - max_rho, so a cluster's members correlate at about max_rho or more on average, the same cut the diverse pick
    makes. A pair with under min_days shared days counts as unrelated. Cluster 1 is the largest, then by first member."""
    cols = list(resid.columns)
    if len(cols) < 2:
        return {c: 1 for c in cols}
    rho = resid.corr(min_periods=min_days).to_numpy(dtype=float)
    dist = 1.0 - np.abs(np.where(np.isfinite(rho), rho, 0.0))
    np.fill_diagonal(dist, 0.0)
    raw = fcluster(linkage(squareform(np.clip(dist, 0.0, None), checks=False), "average"), 1.0 - max_rho, "distance")
    groups: dict[int, list] = {}
    for c, g in zip(cols, raw):
        groups.setdefault(int(g), []).append(c)
    order = sorted(groups.values(), key=lambda m: (-len(m), str(m[0])))
    return {c: i + 1 for i, m in enumerate(order) for c in m}
