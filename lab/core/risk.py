"""The one home for the statistics of risk and cost that Carver's Systematic Trading (2015) asks for: the
annualisation constant, skew and kurtosis, the deflated Sharpe, turnover, standardised cost, the speed limit, the
realistic Sharpe, the volatility estimate, the diversification multipliers (FDM and IDM) and the volatility target.
Pure functions over numpy and pandas, save trial_count, the one read of the trial register; thresholds come from the
caller (lab/core/gates.toml [risk]), never from here. docs/systematic-trading.md maps each rule to its chapter.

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


def fit_normal(returns) -> tuple[float, float] | None:
    """Normal maximum-likelihood (mean, deviation), in the input's units and period; deviation uses ddof=0.

    None for fewer than two returns or non-finite data. Flat returns have zero deviation.
    """
    x = np.asarray(returns, dtype=float)
    if x.ndim != 1:
        raise ValueError("returns must be a one-dimensional series")
    if len(x) < 2 or not np.isfinite(x).all():
        return None
    mean, deviation = norm.fit(x)
    return float(mean), float(deviation)


def moments(returns) -> tuple[float, float]:
    """Sample skew and plain (non-excess) kurtosis of a return series, 0 and 3 (the normal's) when too short to tell."""
    x = pd.Series(np.asarray(returns, dtype=float))
    return (float(x.skew()) if len(x) > 2 else 0.0), (float(x.kurt()) + 3.0 if len(x) > 3 else 3.0)


def daily_sharpe(returns) -> float | None:
    """Mean over sample standard deviation of a per-period return series; None when flat or under two periods."""
    x = np.asarray(returns, dtype=float)
    sd = x.std(ddof=1) if len(x) > 1 else 0.0
    return None if sd == 0 or not np.isfinite(sd) else float(x.mean() / sd)


def contrarian(strategy_returns: pd.Series, market_returns: pd.Series, lag: int = 1) -> float | None:
    """Negative Pearson correlation of a strategy's daily return with the market's return `lag` days earlier.
    +1 fades the market's last move, -1 follows it, 0 neither. A correlation, so strategies of any size compare.
    Both series are indexed by UTC day; the market is shifted by `lag` days and the two align on the shared index.
    None under 20 shared days or zero variance in either series."""
    market = market_returns.copy()
    market.index = market.index + pd.Timedelta(days=lag)
    both = pd.concat([strategy_returns, market], axis=1, join="inner").dropna()
    if len(both) < 20:
        return None
    x, y = both.iloc[:, 0].to_numpy(float), both.iloc[:, 1].to_numpy(float)
    if np.ptp(x) == 0 or np.ptp(y) == 0:
        return None
    r = np.corrcoef(x, y)[0, 1]
    return float(-r) if np.isfinite(r) else None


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



def trial_count(conn, venues, others: bool = False) -> int:
    """One lane's count in the trial register, `trials`, which keeps a row when its strategy goes: the tries on `venues`,
    or with `others` every try on any other venue. Each lane counts only its own; another lane's tries do not raise its
    bar. The crypto lab passes the other lanes' venues with `others` (lab/crypto/confidence.py other_lanes), the betting
    lane its markets venues, the call rules their one venue."""
    sql = "SELECT count(*) FROM trials WHERE " + ("NOT (exchange = ANY(%s))" if others else "exchange = ANY(%s)")
    return conn.execute(sql, (list(venues),)).fetchone()[0]

def turnover(trades: int, days: int) -> float | None:
    """Round trips a year: the window's closed trades over its days, annualised."""
    return None if days <= 0 else trades / days * YEAR


def position_turnover(traded, held) -> float | None:
    """Round trips a year of a position that is resized (Ch12): half the value traded in a year over the average value
    held. None when nothing was held."""
    mean = float(np.mean(held)) if len(held) else 0.0
    return None if mean <= 0 else float(np.mean(traded) * YEAR / 2 / mean)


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


# How a window's Sharpe was fitted: "in sample" from a plain backtest of the strategy as written, "out of sample" from
# tuned walk-forward folds on months the tuner never saw.
IN_SAMPLE, OUT_OF_SAMPLE = "in sample", "out of sample"


def fit_factor(rating: str, risk_cfg: dict) -> float:
    """Ch3 Table 14: the Sharpe haircut a fitting rating implies, from lab/core/gates.toml [risk] (0.65 in sample,
    0.75 out-of-sample bootstrap)."""
    return {IN_SAMPLE: risk_cfg["fit_in_sample"], OUT_OF_SAMPLE: risk_cfg["fit_out_of_sample"]}[rating]


def realistic_sharpe(sharpe: float | None, factor: float, ceiling: float) -> float | None:
    """Ch2 and Ch3 Table 14: the back-test Sharpe times the haircut for how it was fitted (fit_factor), capped
    at the Sharpe achievable in one asset class (about 0.40)."""
    return None if sharpe is None else float(min(sharpe * factor, ceiling))


def sharpe_confidence(sharpe: float | None, days: int | None) -> float | None:
    """P(true Sharpe > 0) of an annual Sharpe measured over `days`: Phi(SR sqrt(years) / sqrt(1 + SR^2 / 2)), the
    Lo (2002) standard error of a Sharpe under normal returns. A per-window statistic, apart from confidence.py's
    gate score. None without a Sharpe or a day."""
    if sharpe is None or not days or days <= 0 or not math.isfinite(sharpe):
        return None
    return float(norm.cdf(sharpe * math.sqrt(days / YEAR) / math.sqrt(1 + sharpe ** 2 / 2)))


def confidence_grade(p: float | None, high: float, medium: float) -> str | None:
    """"high" at or above `high`, "medium" at or above `medium`, else "low"; None without a probability."""
    if p is None:
        return None
    return "high" if p >= high else "medium" if p >= medium else "low"


def speed_limit_ok(cost_sr: float | None, limit: float) -> bool:
    """Ch12 Tables 34 and 35: a rule may spend at most a third of a realistic Sharpe on cost a year."""
    return cost_sr is not None and cost_sr <= limit


def negative_skew(skew: float | None, floor: float = 0.0) -> bool | None:
    """Ch2: True when the returns' skew is below `floor`, the signature of selling insurance. None without a skew."""
    return None if skew is None else bool(skew < floor)


# App D: the default volatility look-back, 36 days, the same half-life as a 25-day simple window (A = 2/37).
VOL_LOOKBACK = 36


def ewma_vol(returns: pd.Series, lookback: float = VOL_LOOKBACK, warmup: int | None = None) -> pd.Series:
    """Ch10 and App D: the recent standard deviation of percentage returns, sigma_t^2 = A r_t^2 + (1 - A) sigma_(t-1)^2
    with A = 2 / (1 + lookback), started at the first squared return and not demeaned. Per period of the input (daily
    for the book); NaN until `warmup` returns (default `lookback`) exist. The value at t reads returns 0..t only."""
    r = returns.astype(float)
    var = (r ** 2).ewm(alpha=2 / (1 + lookback), adjust=False, ignore_na=True).mean()
    return np.sqrt(var).where(r.notna().cumsum() >= (lookback if warmup is None else warmup))


def price_vol(close: pd.Series, lookback: float = VOL_LOOKBACK, warmup: int | None = None) -> pd.Series:
    """Ch10: price volatility, the ewma_vol of the close's percentage returns, as a fraction of price per bar."""
    return ewma_vol(close.astype(float).pct_change(), lookback, warmup)


def diversification_multiplier(weights, corr, cap: float = 2.5) -> float:
    """App D: 1 / sqrt(W H W') for weights W summing to 1 and a correlation matrix H, negative correlations floored at
    0 first; at least 1.0 and at most `cap` (Ch8, Ch11). On forecast correlations it is the FDM, on subsystem return
    correlations the IDM."""
    w = np.asarray(weights, dtype=float)
    h = np.clip(np.asarray(corr, dtype=float), 0.0, None)
    if w.ndim != 1 or h.shape != (len(w), len(w)) or not np.isclose(w.sum(), 1.0):
        raise ValueError("weights must sum to 1 and match a square correlation matrix")
    return float(min(max(1 / math.sqrt(w @ h @ w), 1.0), cap))


def subsystem_corr(price_corr, factor: float = 0.7):
    """Ch11, App C: a dynamic system's subsystem returns correlate about 0.7 times as much as the instruments'
    returns; the diagonal stays 1."""
    c = np.asarray(price_corr, dtype=float) * factor
    np.fill_diagonal(c, 1.0)
    return c


def vol_target(realistic_sr: float, negative_skew: bool = False, kelly: float = 0.5, cap: float = 0.5) -> float:
    """Ch9 Table 25: the annual volatility target as a fraction of current capital, `kelly` (half) of the full Kelly
    target, which equals the realistic Sharpe, capped at `cap` (50%), and halved for a negatively skewed system (column
    B). The book rounds its table to whole percent (0.40 gives 20%, 10% with negative skew)."""
    target = min(kelly * max(realistic_sr, 0.0), cap)
    return target / 2 if negative_skew else target


def book_vol_target(risk_cfg: dict, negative_skew: bool = False) -> float:
    """The one volatility target, from lab/core/gates.toml [risk]: Table 25 at the achievable Sharpe until the
    system has its own realistic Sharpe."""
    return vol_target(risk_cfg["achievable_sr"], negative_skew, risk_cfg["kelly"], risk_cfg["vol_target_cap"])


def position_value(capital: float, target: float, forecast: float, annual_vol: float, weight: float = 1.0,
                   idm: float = 1.0) -> float:
    """Ch10 and Ch11 Table 32: the cash value of a position, capital times the volatility target over the instrument's
    annual volatility (the volatility scalar), times forecast over 10, the instrument weight and the IDM; 0 with no
    volatility and floored at 0 for a long-only book."""
    if not annual_vol or not math.isfinite(annual_vol) or not math.isfinite(forecast):
        return 0.0
    return max(capital * target / annual_vol * forecast / 10 * weight * idm, 0.0)


def inertia(current: float, target: float, buffer: float = 0.1) -> bool:
    """Ch11, the "Position inertia" box: True when the current position is far enough from the target to trade, more
    than `buffer` (10%) of the target away; a trade then goes to the target. A flat target trades any position."""
    if target <= 0:
        return current > 0
    return abs(current - target) > buffer * target
