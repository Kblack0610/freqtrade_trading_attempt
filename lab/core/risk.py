"""The one home for the statistics of risk and cost that Carver's Systematic Trading (2015) asks for: the
annualisation constant, skew and kurtosis, the deflated Sharpe, turnover, standardised cost, the speed limit and the
realistic Sharpe. Pure functions over numpy and pandas; thresholds come from the caller (lab/crypto/suggest.toml
[risk]), never from here. docs/systematic-trading.md maps each rule to its chapter.

A return is a fraction (0.01 is 1%); a daily series has one row per calendar day, zeros included.
"""

import math

import numpy as np
import pandas as pd
from scipy.stats import norm

# Crypto trades every day, so a year is 365 days and daily volatility annualises by sqrt(365). The book's 256 (16) is
# a futures business-day count (Ch1, App D); docs/systematic-trading.md records the deviation.
YEAR = 365
EULER_GAMMA = 0.5772156649015329


def moments(returns) -> tuple[float, float]:
    """Sample skew and plain (non-excess) kurtosis of a return series, 0 and 3 (the normal's) when too short to tell."""
    x = pd.Series(np.asarray(returns, dtype=float))
    return (float(x.skew()) if len(x) > 2 else 0.0), (float(x.kurt()) + 3.0 if len(x) > 3 else 3.0)


def daily_sharpe(returns) -> float | None:
    """Mean over sample standard deviation of a per-period return series; None when flat or under two periods."""
    x = np.asarray(returns, dtype=float)
    sd = x.std(ddof=1) if len(x) > 1 else 0.0
    return None if sd == 0 or not np.isfinite(sd) else float(x.mean() / sd)


def deflated_sharpe(returns, trials: float) -> float | None:
    """Bailey and Lopez de Prado's deflated Sharpe ratio of one return series: the probability that its true Sharpe is
    above the best one `trials` strategies with a true Sharpe of zero would show by luck. Under that null each
    estimate's variance is 1 / (n - 1); the spread of the trials' own estimates would also count real differences,
    such as fee drag, as luck. The caller owns the trial count (docs/pipeline.md, The trial register)."""
    x = np.asarray(returns, dtype=float)
    n = len(x)
    sr = daily_sharpe(x)
    if sr is None or n < 3:
        return None
    skew, kurt = moments(x)
    if trials >= 2:
        emax = (1 - EULER_GAMMA) * norm.ppf(1 - 1 / trials) + EULER_GAMMA * norm.ppf(1 - 1 / (trials * math.e))
        sr0 = emax / math.sqrt(n - 1)
    else:
        sr0 = 0.0
    denom = 1 - skew * sr + (kurt - 1) / 4 * sr ** 2
    if denom <= 0:
        return None
    return float(norm.cdf((sr - sr0) * math.sqrt(n - 1) / math.sqrt(denom)))


def turnover(trades: int, days: int) -> float | None:
    """Round trips a year: the window's closed trades over its days, annualised."""
    return None if days <= 0 else trades / days * YEAR


def standardised_cost(cost_per_round_trip: float | None, annual_vol: float | None) -> float | None:
    """Ch12: the cost of one round trip in Sharpe units, its cost as a fraction of the position over the position's
    annual volatility. Both scale with the stake, so the ratio needs no wallet size."""
    if cost_per_round_trip is None or not annual_vol or not np.isfinite(annual_vol):
        return None
    return float(cost_per_round_trip / annual_vol)


def cost_in_sharpe(std_cost: float | None, round_trips_a_year: float | None) -> float | None:
    """Ch12: a year's cost in Sharpe units, the standardised cost times turnover (0.002 x 50 round trips = 0.10)."""
    return None if std_cost is None or round_trips_a_year is None else std_cost * round_trips_a_year


def annual_vol(returns) -> float | None:
    """Annualised standard deviation of a daily return series."""
    x = np.asarray(returns, dtype=float)
    sd = x.std(ddof=1) if len(x) > 1 else 0.0
    return None if sd == 0 or not np.isfinite(sd) else float(sd * math.sqrt(YEAR))


def realistic_sharpe(sharpe: float | None, fit_factor: float, ceiling: float) -> float | None:
    """Ch2 and Ch3 Table 14: the back-test Sharpe times the haircut for how it was fitted (0.75 out-of-sample
    bootstrap, 0.60 to 0.70 in sample), capped at the Sharpe achievable in one asset class (about 0.40)."""
    return None if sharpe is None else float(min(sharpe * fit_factor, ceiling))


def speed_limit_ok(cost_sr: float | None, limit: float) -> bool:
    """Ch12 Tables 34 and 35: a rule may spend at most a third of a realistic Sharpe on cost a year."""
    return cost_sr is not None and cost_sr <= limit


def negative_skew(skew: float | None, floor: float = 0.0) -> bool | None:
    """Ch2: True when the returns' skew is below `floor`, the signature of selling insurance. None without a skew."""
    return None if skew is None else bool(skew < floor)
