"""Carver's forecasts for the system's rules (lab/system/rules.py, docs/carver-afts.md), pure numpy and pandas.

Each function takes the close and returns a Series aligned to it; the value at bar t reads bars 0..t only
(lab/tests/test_forecasts.py). A forecast averages 10 in size, is capped at 20 and is above 0 for a long: the
book sizes the position by it. The EWMAC scalars are Carver's published values. Volatility is lab/core/risk.py's one estimator.
"""

import numpy as np
import pandas as pd

from lab.core import risk

CAP = 20.0
# Carver's published forecast scalars for EWMAC(n, 4n), by the fast span n: they bring the mean absolute forecast to 10.
EWMAC_SCALAR = {2: 10.6, 4: 7.5, 8: 5.3, 16: 3.75, 32: 2.65, 64: 1.87}


def points_vol(close: pd.Series, lookback: float = risk.VOL_LOOKBACK) -> pd.Series:
    """App B's EWMAC denominator, price volatility in price units: lab/core/risk.py price_vol times the close; NaN
    until `lookback` bars."""
    c = close.astype(float)
    return risk.price_vol(c, lookback) * c


def ewmac(close: pd.Series, fast: int) -> pd.Series:
    """EWMAC(fast, 4 * fast) over price volatility, times its scalar, capped at +-20 (AFTS 5, 7, 8)."""
    c = close.astype(float)
    raw = (c.ewm(span=fast, adjust=False).mean() - c.ewm(span=4 * fast, adjust=False).mean()) / points_vol(c)
    return (raw * EWMAC_SCALAR[fast]).clip(-CAP, CAP)


def breakout_forecast(close: pd.Series, window: int) -> pd.Series:
    """Where the close sits in the rolling high-low range of `window` bars, -20 at the bottom to +20 at the top,
    smoothed over a quarter of the window (AFTS 21)."""
    c = close.astype(float)
    hi, lo = c.rolling(window).max(), c.rolling(window).min()
    span = (hi - lo).replace(0, np.nan)
    raw = 40.0 * (c - (hi + lo) / 2) / span
    return raw.ewm(span=max(window // 4, 1), adjust=False, ignore_na=True).mean().where(raw.notna())


def dip_forecast(close: pd.Series, eq_days: float, vol_days: float, scalar: float, bars_per_day: float,
                 trend_fast: int = 0, floor: float = 0.0) -> pd.Series:
    """The gap under an `eq_days` EWMA equilibrium over price volatility, positive when the close is below it
    (AFTS 26). With trend_fast set it stands aside, forecast 0, while EWMAC(trend_fast) is under `floor`: a strong
    trend running against the dip (AFTS 27). The scalar is approximate."""
    c = close.astype(float)
    eq = c.ewm(span=max(round(eq_days * bars_per_day), 1), adjust=False).mean()
    vspan = max(round(vol_days * bars_per_day), 2)
    out = ((eq - c) / points_vol(c, vspan) * scalar).clip(-CAP, CAP)
    if trend_fast:
        out = out.where(ewmac(c, trend_fast) >= floor, 0.0)
    return out
