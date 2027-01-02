"""The statistics behind the analysis engine, as pure functions over pandas and numpy.

Conventions: a return is a fraction (0.01 is 1%); a daily series has one row per calendar day,
zeros included; Sharpe and Sortino are annualized with sqrt(365) because crypto trades every day.
Every resampling takes a seed, so a re-run over the same data gives the same numbers.
"""

import datetime as dt
import hashlib
import itertools
import math

import numpy as np
import pandas as pd

from lab.core import risk
from lab.core.util import utc


def seed_of(*parts: object) -> int:
    """A seed that depends only on its parts, not on run order or the process. 32 bits, the most
    numpy's RandomState, and so hyperopt's optuna samplers, accept."""
    return int(hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:8], 16)


def daily_returns(trades: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp, wallet: float) -> pd.DataFrame:
    """One backtest's trades, each booked whole on its close date, as daily returns on its compounding wallet: for a
    contract that settles once and a stock replay (lab/events/backtest.py). A crypto position is marked every day instead
    (marked_returns).

    Each day's return is that day's realized profit over the balance at the start of the day, so
    chunks that each start from `wallet` chain into one series. Days run from start to end,
    end exclusive, and days with no close are zeros.
    """
    days = pd.date_range(utc(start).normalize(), utc(end).normalize(), freq="D", inclusive="left")
    pnl = pd.Series(0.0, index=days)
    count = pd.Series(0, index=days)
    if len(trades):
        by_day = trades.assign(day=pd.to_datetime(trades["close_date"], utc=True).dt.normalize()).groupby("day")
        pnl = pnl.add(by_day["profit_abs"].sum(), fill_value=0.0).reindex(days, fill_value=0.0)
        count = count.add(by_day.size(), fill_value=0).reindex(days, fill_value=0).astype(int)
    before = wallet + pnl.cumsum().shift(1, fill_value=0.0)
    ret = (pnl / before).clip(lower=-1.0).where(before > 0, 0.0)
    return pd.DataFrame({"day": days.date, "ret": ret.to_numpy(), "pnl": pnl.to_numpy(), "trades": count.to_numpy()})


HELD = 1e-6  # coins left after a trade's last order, as a share of those bought, above which it is still open, not dust


def marked_returns(trades: pd.DataFrame, closes: dict[str, pd.Series], start: pd.Timestamp, end: pd.Timestamp,
                   wallet: float) -> pd.DataFrame:
    """One backtest's days marked to market: equity is cash plus every open position at the day's close, and a day's
    return is its change in equity over the equity it started with. Days run from start to end, end exclusive; an order
    filled at or after `end` (the backtest closing what is still open) belongs to the last day. A trade whose orders
    leave coins held (no closing order: the walk-forward drops a force exit) is held to the last day, valued at its close.

    trades: pair, close_date, fee_open, fee_close and orders (backtest_trades.orders). closes: pair -> close by UTC day.
    Three more columns, each a share of the equity the day started with: cost (fees paid), traded (value bought and
    sold) and held (the position's value, averaged over the day's hours).
    """
    days = pd.date_range(utc(start).normalize(), utc(end).normalize(), freq="D", inclusive="left")
    n = len(days)
    cash, value, cost, traded, held = (np.zeros(n) for _ in range(5))
    count = np.zeros(n, dtype=int)
    for pair, group in trades.groupby("pair") if n and len(trades) else ():
        price = closes[pair].reindex(days).ffill().to_numpy(dtype=float)
        for t in group.itertuples():
            units, hours = np.zeros(n), np.zeros(n)  # change in coins on a day, and that change over the day's rest
            at = [(pd.Timestamp(o["ts"], unit="ms", tz="UTC") - days[0]) / pd.Timedelta(days=1) for o in t.orders]
            for when, o in zip(at, t.orders):
                i = min(int(when), n - 1)
                side, fee = (1, t.fee_open) if o["entry"] else (-1, t.fee_close)
                notional = o["amount"] * o["price"]
                units[i] += side * o["amount"]
                hours[i] += side * o["amount"] * (1 - min(when - i, 1.0))
                cash[i] -= side * notional + fee * notional
                cost[i] += fee * notional
                traded[i] += notional
            first, last = min(int(min(at)), n - 1), min(int(max(at)), n - 1)
            coins = np.cumsum(units)
            bought = sum(o["amount"] for o in t.orders if o["entry"])
            if coins[-1] > HELD * bought:  # still held at the end: marked through the last day
                last = n - 1
            else:
                coins[last:] = 0.0  # the last order closes the trade; what the sum leaves is float dust
            span = slice(first, last + 1)
            if np.isnan(price[span]).any():
                raise ValueError(f"{pair}: no daily close to mark a position held from {days[first]:%Y-%m-%d}")
            value[span] += coins[span] * price[span]
            held[span] += (np.concatenate(([0.0], coins[:-1])) + hours)[span] * price[span]
            count[last] += 1
    equity_ = wallet + np.cumsum(cash) + value
    before = np.concatenate(([wallet], equity_[:-1])) if n else equity_
    share = np.divide(1.0, before, out=np.zeros(n), where=before > 0)
    pnl = equity_ - before
    return pd.DataFrame({"day": days.date, "ret": np.maximum(pnl * share, -1.0), "pnl": pnl, "trades": count,
                         "cost": cost * share, "traded": traded * share, "held": held * share})


def order_costs(trades: pd.DataFrame) -> pd.DataFrame:
    """trades with each one's fees from its orders: fee_ratio, the fees of one round trip (fees over half the value bought
    and sold), and gross_ratio, its profit before fees over the most it had staked, as profit_ratio is after them."""
    def of(t) -> tuple[float, float]:
        value = [(o["amount"] * o["price"], t.fee_open if o["entry"] else t.fee_close) for o in t.orders]
        fees = sum(v * f for v, f in value)
        return 2 * fees / sum(v for v, _ in value), (t.profit_abs + fees) / t.max_stake_amount

    got = [of(t) for t in trades.itertuples()]
    return trades.assign(fee_ratio=[f for f, _ in got], gross_ratio=[g for _, g in got])


def fill_costs(trades: pd.DataFrame) -> pd.DataFrame:
    """trades with the same two columns for a trade of one fill and one settlement: gross is close over open, and the fee
    is what the net return lacks of it."""
    gross = (trades["close_rate"] / trades["open_rate"] - 1.0).where(trades["open_rate"] > 0)
    return trades.assign(gross_ratio=gross, fee_ratio=gross - trades["profit_ratio"])


def equity(ret: np.ndarray) -> np.ndarray:
    return np.cumprod(1.0 + np.asarray(ret, dtype=float))


def max_drawdown(ret: np.ndarray) -> float:
    """Largest peak-to-trough fall of the equity curve, as a positive fraction."""
    eq = np.concatenate([[1.0], equity(ret)])
    return float(np.max(1.0 - eq / np.maximum.accumulate(eq)))


def sharpe(ret: np.ndarray) -> float | None:
    r = np.asarray(ret, dtype=float)
    sd = r.std(ddof=1) if len(r) > 1 else 0.0
    return None if sd == 0 or not np.isfinite(sd) else float(r.mean() / sd * math.sqrt(risk.YEAR))


def sortino(ret: np.ndarray) -> float | None:
    r = np.asarray(ret, dtype=float)
    downside = math.sqrt(np.mean(np.minimum(r, 0.0) ** 2)) if len(r) else 0.0
    return None if downside == 0 else float(r.mean() / downside * math.sqrt(risk.YEAR))


def worst_open(trades: pd.DataFrame) -> float | None:
    """The deepest any trade went against its entry, from the candle lows it lived through. Returns
    and drawdown are realized on close, so a strategy that holds its losers shows neither until a stop hits."""
    if not len(trades):
        return None
    loss = (trades["min_rate"].astype(float) / trades["open_rate"].astype(float) - 1.0).min()
    return None if pd.isna(loss) else float(loss)


def block_sample(x: np.ndarray, block: int, samples: int, rng: np.random.Generator, length: int | None = None) -> np.ndarray:
    """Circular block bootstrap: `samples` rows of `length` values of x, drawn in runs of `block` consecutive days so
    volatility clusters and streaks survive the resample. The runs are read as windows over x with its first values
    appended, so no index array is built (the profile's top cost); block_sample(np.arange(n), ...) gives the indices."""
    x = np.asarray(x)
    n = len(x)
    length = length or n
    starts = rng.integers(0, n, size=(samples, -(-length // block)))
    windows = np.lib.stride_tricks.sliding_window_view(np.concatenate([x, np.resize(x, block - 1)]), block)
    return windows[starts].reshape(samples, -1)[:, :length]


def sharpe_ci(ret: np.ndarray, seed: int, samples: int = 1000, block: int = 10, level: float = 0.90):
    r = np.asarray(ret, dtype=float)
    if len(r) < 2 * block:
        return None, None
    res = block_sample(r, block, samples, np.random.default_rng(seed))
    sd = res.std(axis=1, ddof=1)
    ok = sd > 0
    if not ok.any():
        return None, None
    s = res.mean(axis=1)[ok] / sd[ok] * math.sqrt(risk.YEAR)
    lo, hi = np.quantile(s, [(1 - level) / 2, (1 + level) / 2])
    return float(lo), float(hi)


def mean_ci(x: np.ndarray, seed: int, samples: int = 1000, level: float = 0.90):
    """Bootstrap interval of a mean (per-trade expectancy), resampled in batches to bound memory."""
    x = np.asarray(x, dtype=float)
    if len(x) < 2:
        return None, None
    rng = np.random.default_rng(seed)
    means = np.concatenate([x[rng.integers(0, len(x), size=(min(100, samples - i), len(x)))].mean(axis=1)
                            for i in range(0, samples, 100)])
    lo, hi = np.quantile(means, [(1 - level) / 2, (1 + level) / 2])
    return float(lo), float(hi)


def block_mean_ci(x: np.ndarray, seed: int, samples: int = 1000, block: int = 10, level: float = 0.95):
    """mean_ci in blocks of consecutive trades, since trades that overlap or follow each other share a market."""
    x = np.asarray(x, dtype=float)
    if len(x) < 2 * block:
        return None, None
    means = block_sample(x, block, samples, np.random.default_rng(seed)).mean(axis=1)
    lo, hi = np.quantile(means, [(1 - level) / 2, (1 + level) / 2])
    return float(lo), float(hi)


def cluster_mean_ci(x: np.ndarray, groups: np.ndarray, seed: int, samples: int = 1000, level: float = 0.95,
                    min_clusters: int = 20):
    """The mean's percentile interval resampling whole groups, since the contracts of one event settle together
    and are not independent draws. (None, None) under min_clusters groups."""
    x, groups = np.asarray(x, dtype=float), np.asarray(groups)
    uniq, inv = np.unique(groups, return_inverse=True)
    k = len(uniq)
    if k < max(2, min_clusters):
        return None, None
    sums, counts = np.bincount(inv, x), np.bincount(inv)
    pick = np.random.default_rng(seed).integers(0, k, size=(samples, k))
    means = sums[pick].sum(1) / counts[pick].sum(1)
    lo, hi = np.quantile(means, [(1 - level) / 2, (1 + level) / 2])
    return float(lo), float(hi)


def expectancy_interval(returns, seed: int, cfg: dict, groups=None) -> dict:
    """Per-trade net returns in time order with the mean's block-bootstrap interval: what confidence.scores reads. Its callers
    are walk-forward folds and the event and stock backtests. With `groups` (each trade's
    event) the bootstrap resamples whole events instead of blocks, since contracts on one event move together."""
    x = np.asarray(returns, dtype=float)
    lo, hi = (block_mean_ci(x, seed, level=cfg["expectancy_level"]) if groups is None else
              cluster_mean_ci(x, groups, seed, level=cfg["expectancy_level"]))
    return {"returns": x, "trades": len(x), "mean": float(x.mean()) if len(x) else None, "lo": lo, "hi": hi}


def diff_ci(a: np.ndarray, b: np.ndarray, seed: int, samples: int = 1000, level: float = 0.90):
    """Bootstrap interval of mean(a) - mean(b) for two independent samples of trades."""
    a, b = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
    if len(a) < 2 or len(b) < 2:
        return None, None
    rng = np.random.default_rng(seed)
    diffs = np.concatenate([a[rng.integers(0, len(a), size=(n, len(a)))].mean(axis=1)
                            - b[rng.integers(0, len(b), size=(n, len(b)))].mean(axis=1)
                            for n in (min(100, samples - i) for i in range(0, samples, 100))])
    lo, hi = np.quantile(diffs, [(1 - level) / 2, (1 + level) / 2])
    return float(lo), float(hi)


def exposure(trades: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> float:
    """Share of the window with at least one position open."""
    span = (end - start).total_seconds()
    if not len(trades) or span <= 0:
        return 0.0
    iv = sorted((max(o, start), min(c, end)) for o, c in zip(pd.to_datetime(trades["open_date"], utc=True),
                                                             pd.to_datetime(trades["close_date"], utc=True)))
    covered, cur_s, cur_e = 0.0, None, None
    for s, e in iv:
        if e <= s:
            continue
        if cur_e is None or s > cur_e:
            if cur_e is not None:
                covered += (cur_e - cur_s).total_seconds()
            cur_s, cur_e = s, e
        else:
            cur_e = max(cur_e, e)
    if cur_e is not None:
        covered += (cur_e - cur_s).total_seconds()
    return covered / span


def hold_excess(daily: pd.DataFrame, close: pd.Series, capital: float, seed: int, samples: int = 1000, block: int = 10,
                level: float = 0.90) -> tuple:
    """Annual return over holding BTC with the same share of capital, with a block-bootstrap interval.

    daily: day, ret. close: BTC daily close by day. Each day's excess is the strategy's return less
    `capital` times BTC's, so a long-only strategy that only rode the market scores about zero.
    """
    both = daily.set_index("day")[["ret"]].join(close.pct_change().rename("btc"), how="inner").dropna()
    if len(both) < 2 * block:
        return None, None, None
    x = (both["ret"] - capital * both["btc"]).to_numpy(dtype=float)
    means = block_sample(x, block, samples, np.random.default_rng(seed)).mean(axis=1)
    lo, hi = np.quantile(means, [(1 - level) / 2, (1 + level) / 2])
    return float(x.mean() * risk.YEAR), float(lo * risk.YEAR), float(hi * risk.YEAR)


def window_metrics(daily: pd.DataFrame, trades: pd.DataFrame, seed: int, event: bool = False) -> dict:
    """Everything the Strategies page shows for one strategy x exchange x window.

    daily: day, ret (one row per day), with cost, traded and held when the days are marked (marked_returns). trades:
    open_date, close_date, open_rate, min_rate, profit_ratio, profit_abs, gross_ratio and fee_ratio (order_costs or
    fill_costs). Marked days give turnover and a year's cost straight from the orders sent; a trade that settles once is
    one round trip, so there the trade count does.
    event: the trades are event-contract fills, open_rate the price of one contract that pays 1, so the breakeven win
    rate is 1 over the average decimal odds (1 / price); otherwise it is the win rate at which the average net win
    and loss cancel, 0.5 when they are equal.
    """
    r = daily["ret"].to_numpy(dtype=float)
    n = len(r)
    total = float(equity(r)[-1] - 1.0) if n else 0.0
    years = n / risk.YEAR
    cagr = (1.0 + total) ** (1.0 / years) - 1.0 if n and total > -1.0 else (-1.0 if n else None)
    mdd = max_drawdown(r) if n else 0.0
    wins = trades.loc[trades["profit_abs"] > 0, "profit_abs"].sum() if len(trades) else 0.0
    losses = -trades.loc[trades["profit_abs"] < 0, "profit_abs"].sum() if len(trades) else 0.0
    won = trades.loc[trades["profit_abs"] > 0, "profit_ratio"] if len(trades) else pd.Series(dtype=float)
    lost = trades.loc[trades["profit_abs"] < 0, "profit_ratio"] if len(trades) else pd.Series(dtype=float)
    n_won, n_lost = int((trades["profit_abs"] > 0).sum()), int((trades["profit_abs"] < 0).sum())
    exp_lo, exp_hi = mean_ci(trades["profit_ratio"].to_numpy(), seed_of(seed, "expectancy"))
    priced = trades[trades["gross_ratio"].notna()] if len(trades) else trades
    gross = priced["gross_ratio"].to_numpy(dtype=float) if len(priced) else np.array([])
    gross_lo, gross_hi = mean_ci(gross, seed_of(seed, "gross"))
    sh_lo, sh_hi = sharpe_ci(r, seed_of(seed, "sharpe"))
    months = daily.assign(m=pd.to_datetime(daily["day"]).dt.to_period("M")).groupby("m")["ret"].apply(
        lambda x: float(np.prod(1.0 + x.to_numpy()) - 1.0))
    start = pd.Timestamp(daily["day"].iloc[0], tz="UTC") if n else None
    end = pd.Timestamp(daily["day"].iloc[-1], tz="UTC") + pd.Timedelta(days=1) if n else None
    skew, kurt = risk.moments(r)
    fee = float(priced["fee_ratio"].mean()) if len(priced) else None
    vol = risk.annual_vol(r)
    if "held" in daily:
        turn = risk.position_turnover(daily["traded"], daily["held"])
        cost_sr = None if vol is None else float(daily["cost"].mean() * risk.YEAR / vol)
    else:
        turn = risk.turnover(len(trades), n)
        cost_sr = risk.cost_in_sharpe(risk.standardised_cost(fee, vol), turn)
    breakeven = breakeven_winrate(trades, event)
    return {
        "days": n,
        "start_day": daily["day"].iloc[0] if n else None,
        "end_day": daily["day"].iloc[-1] if n else None,
        "trades": int(len(trades)),
        "total_return": total,
        "cagr": None if cagr is None or not np.isfinite(cagr) else float(cagr),
        "sharpe": sharpe(r),
        "sharpe_lo": sh_lo,
        "sharpe_hi": sh_hi,
        "sortino": sortino(r),
        "calmar": None if not mdd or cagr is None else float(cagr / mdd),
        "max_drawdown": mdd,
        "profit_factor": None if losses == 0 else float(wins / losses),
        "expectancy": float(trades["profit_ratio"].mean()) if len(trades) else None,
        "expectancy_lo": exp_lo,
        "expectancy_hi": exp_hi,
        "gross_expectancy": float(gross.mean()) if len(gross) else None,
        "gross_expectancy_lo": gross_lo,
        "gross_expectancy_hi": gross_hi,
        "fee_per_trade": fee,
        "skew": skew,
        "kurtosis": kurt,
        "turnover": turn,
        "cost_sr": cost_sr,
        "winrate": float((trades["profit_abs"] > 0).mean()) if len(trades) else None,
        "wins": n_won,
        "losses": n_lost,
        "breakeven_winrate": breakeven,
        "avg_win": float(won.mean()) if len(won) else None,
        "avg_loss": float(-lost.mean()) if len(lost) else None,
        "exposure": exposure(trades, start, end) if n else 0.0,
        "worst_open": worst_open(trades),
        "median_hold_hours": float((pd.to_datetime(trades["close_date"]) - pd.to_datetime(trades["open_date"]))
                                   .median() / pd.Timedelta(hours=1)) if len(trades) else None,
        "months_profitable": float((months > 0).mean()) if len(months) else None,
        "trades_needed": trades_needed(trades["profit_ratio"].to_numpy()) if len(trades) else None,
    }


def breakeven_winrate(trades: pd.DataFrame, event: bool) -> float | None:
    """The win rate at which these trades earn nothing (window_metrics): 1 over the average decimal odds for event
    fills, else average net loss over average net win plus loss, so 0.5 for a symmetric payoff."""
    if not len(trades):
        return None
    if event:
        price = trades["open_rate"].to_numpy(dtype=float)
        price = price[price > 0]
        return float(1.0 / np.mean(1.0 / price)) if len(price) else None
    ratio = trades["profit_ratio"].to_numpy(dtype=float)
    win, loss = ratio[ratio > 0], -ratio[ratio < 0]
    return float(loss.mean() / (win.mean() + loss.mean())) if len(win) and len(loss) else None


def min_backtest_years(sharpe: float | None, trials: int) -> float | None:
    """Bailey, Borwein, Lopez de Prado and Zhu (2014), Theorem 3.1, the bound 2 ln(N) / SR^2 on the minimum backtest
    length in years: with fewer years than this, the best of N skill-less strategies shows this annualized Sharpe by
    luck. None when the Sharpe is missing or not above zero, since no length is enough then."""
    if sharpe is None or not math.isfinite(sharpe) or sharpe <= 0:
        return None
    return 2 * math.log(trials) / sharpe ** 2 if trials >= 2 else 0.0


def effective_trials(returns: pd.DataFrame, min_overlap: int = 30) -> float:
    """How many independent trials a set of return series is worth: the participation ratio of the
    eigenvalues of their correlation matrix, (sum l)^2 / sum l^2. Independent series count once each,
    identical ones count once together. Pairs that overlap fewer than min_overlap days count as independent.
    """
    k = returns.shape[1]
    if k < 2:
        return float(k)
    rho = returns.corr(min_periods=min_overlap).to_numpy(dtype=float)
    rho = np.where(np.isfinite(rho), rho, 0.0)
    np.fill_diagonal(rho, 1.0)
    lam = np.clip(np.linalg.eigvalsh(rho), 0.0, None)
    return float(lam.sum() ** 2 / (lam ** 2).sum())


def pbo(returns: np.ndarray, blocks: int = 16) -> dict | None:
    """Probability of backtest overfitting by combinatorially symmetric cross-validation (Bailey,
    Borwein, Lopez de Prado and Zhu 2017). returns is days x strategies. The days split into `blocks`
    contiguous blocks; every half of them is in sample once and the rest out of sample. In each split
    the strategy with the best in-sample Sharpe is ranked out of sample, and the logit of its relative
    rank is negative when it lands below the median. PBO is the share of splits where it does.
    """
    t, n = returns.shape
    if n < 2 or t < blocks * 2:
        return None
    parts = np.array_split(np.arange(t), blocks)
    s1 = np.stack([returns[p].sum(axis=0) for p in parts])
    s2 = np.stack([(returns[p] ** 2).sum(axis=0) for p in parts])
    cnt = np.array([len(p) for p in parts], dtype=float)
    combos = np.array([[i in c for i in range(blocks)] for c in itertools.combinations(range(blocks), blocks // 2)],
                      dtype=float)

    def sharpe_of(mask: np.ndarray) -> np.ndarray:
        m = mask @ cnt
        mean = (mask @ s1) / m[:, None]
        var = (mask @ s2) / m[:, None] - mean ** 2
        sd = np.sqrt(np.clip(var, 0.0, None))
        return np.divide(mean, sd, out=np.zeros_like(mean), where=sd > 0)

    is_sr, oos_sr = sharpe_of(combos), sharpe_of(1.0 - combos)
    best = is_sr.argmax(axis=1)
    picked = oos_sr[np.arange(len(combos)), best]
    below = (oos_sr < picked[:, None]).sum(axis=1)
    ties = (oos_sr == picked[:, None]).sum(axis=1)
    omega = (below + (ties + 1) / 2) / (n + 1)
    logit = np.log(omega / (1 - omega))
    return {"pbo": float((logit <= 0).mean()), "logit_median": float(np.median(logit)), "splits": len(combos)}


PBO_COVERAGE = 0.9  # share of the panel's days a series needs to be ranked in it
PBO_MIN_DAYS = 90  # under this a block is a handful of days


def pbo_panel(cols: dict, blocks: int, n: int | None = None) -> dict | None:
    """pbo() over the last n days of every series in cols (each indexed by day) that covers PBO_COVERAGE of them; the
    days a series lacks count as flat. n None is the median series' history, so at least half the series are ranked
    whatever their start dates. None under 2 series or PBO_MIN_DAYS days."""
    cols = {k: c for k, c in cols.items() if len(c)}
    if len(cols) < 2:
        return None
    end = max(c.index.max() for c in cols.values())
    if n is None:
        n = int(np.median([(end - c.index.min()).days + 1 for c in cols.values()]))
    lo = end - dt.timedelta(days=n - 1)
    m = pd.DataFrame({k: c[c.index >= lo] for k, c in cols.items() if (c.index >= lo).sum() >= PBO_COVERAGE * n})
    if m.shape[1] < 2 or len(m) < PBO_MIN_DAYS:
        return None
    r = pbo(m.fillna(0.0).to_numpy(dtype=float), blocks)
    return None if r is None else {"strategies": m.shape[1], "days": len(m), "blocks": blocks, **r}


def shrink(x: np.ndarray, se: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Empirical-Bayes posterior mean and sd of each true mean, from estimates x with standard errors se. The
    spread of true means is DerSimonian and Laird's moment estimate, and the posterior sd carries the uncertainty
    in the population mean. That mean is capped at zero: a market rising under every long-only strategy lifts
    the whole population, and it is no reason to believe any one of them.
    """
    w = 1 / se ** 2
    q = (w * (x - (w * x).sum() / w.sum()) ** 2).sum()
    tau2 = max(0.0, (q - (len(x) - 1)) / (w.sum() - (w ** 2).sum() / w.sum()))
    w = 1 / (se ** 2 + tau2)
    mu, mu_var = min((w * x).sum() / w.sum(), 0.0), 1 / w.sum()
    b = se ** 2 / (se ** 2 + tau2)
    return (1 - b) * x + b * mu, np.sqrt((1 - b) * se ** 2 + b ** 2 * mu_var)


BIGINT_MAX = 2 ** 63 - 1  # the trades_needed columns are bigint (migration 061)


def trades_needed(x: np.ndarray, z: float = 1.645) -> int | None:
    """More trades needed before the low end of a 90% interval on the mean per-trade return clears
    zero, if the mean and spread hold: (z sd / mean)^2 less the trades so far. It grows without bound
    as a positive mean nears zero (billions at a mean 1/40,000 of the spread). None when the mean is
    not positive, since then no number of trades gets there, and when the count passes a bigint (a
    mean under about 5e-10 of the spread), where no count means more than that.
    """
    x = np.asarray(x, dtype=float)
    if len(x) < 2 or x.mean() <= 0:
        return None
    ratio = z * x.std(ddof=1) / x.mean()
    need = ratio ** 2 if ratio < 2 ** 32 else math.inf  # a tiny mean's ratio squared overflows
    if not need < BIGINT_MAX:
        return None
    return max(0, math.ceil(need) - len(x))


def _paths(ret: np.ndarray, horizon: int, seed: int, paths: int, block: int) -> tuple[np.ndarray, np.ndarray]:
    """Each bootstrapped path's total return and its deepest drawdown over `horizon` steps."""
    r = np.asarray(ret, dtype=float)
    res = block_sample(r, block, paths, np.random.default_rng(seed), horizon)
    eq = np.cumprod(1.0 + res, axis=1)
    peak = np.maximum.accumulate(np.concatenate([np.ones((paths, 1)), eq], axis=1), axis=1)[:, 1:]
    return eq[:, -1] - 1.0, np.max(1.0 - eq / peak, axis=1)


def monte_carlo(ret: np.ndarray, horizon: int, seed: int, paths: int = 5000, block: int = 10) -> dict:
    """Projected return bands over `horizon` days from a block bootstrap of past daily returns."""
    total, mdd = _paths(ret, horizon, seed, paths, block)
    p10, p50, p90 = np.quantile(total, [0.1, 0.5, 0.9])
    return {"p10": float(p10), "p50": float(p50), "p90": float(p90), "prob_loss": float((total < 0).mean()),
            "exp_max_drawdown": float(mdd.mean()), "paths": paths}


def projection(ret: np.ndarray, horizon: int, seed: int, paths: int = 5000, block: int = 3) -> dict:
    """The 5th, 50th and 95th percentile return over `horizon` months from a block bootstrap of monthly returns."""
    total, mdd = _paths(ret, horizon, seed, paths, block)
    p5, p50, p95 = np.quantile(total, [0.05, 0.5, 0.95])
    return {"p5": float(p5), "p50": float(p50), "p95": float(p95), "prob_loss": float((total < 0).mean()),
            "exp_max_drawdown": float(mdd.mean()), "paths": paths}


def hard_stop_share(ret: np.ndarray, horizon: int, seed: int, level: float, paths: int = 5000, block: int = 3) -> float:
    """The share of the bootstrapped paths `projection` draws (same seed, same paths) whose fall from peak reaches `level`."""
    return float((_paths(ret, horizon, seed, paths, block)[1] >= level).mean())


def reorder_drawdown(ret: np.ndarray, seed: int, level: float = 0.95, paths: int = 2000) -> float:
    """The drawdown at `level` when the same trades arrive in a random order, resampled one at a time."""
    return float(np.quantile(_paths(ret, len(ret), seed, paths, 1)[1], level))


def regimes(close: pd.Series, band: float, vol_min_days: int) -> pd.DataFrame:
    """Market regime per day from BTC daily closes (index: day), known at that day's close and never revised.
    Trend is trend_buckets; volatility is 30-day realized volatility cut at the terciles of the volatility seen
    so far (expanding window), so appending later days never changes an earlier label. A day gets no volatility
    bucket until `vol_min_days` volatilities have been seen."""
    close = close.sort_index().astype(float)
    vol = np.log(close).diff().rolling(30).std() * math.sqrt(risk.YEAR)
    seen = vol.expanding(min_periods=vol_min_days)
    lo, hi = seen.quantile(1 / 3), seen.quantile(2 / 3)
    bucket = pd.Series(np.select([vol <= lo, vol <= hi], ["low", "mid"], "high"), index=close.index).where(lo.notna())
    return pd.DataFrame({"day": close.index, "btc_close": close.to_numpy(), "trend": trend_buckets(close, band).to_numpy(),
                         "vol_30d": vol.to_numpy(), "vol_bucket": bucket.to_numpy()})


def trend_buckets(close: pd.Series, band: float) -> pd.Series:
    """up, down or flat per day: the BTC close against its 200-day mean, flat within `band` of it."""
    gap = close.sort_index().astype(float) / close.sort_index().astype(float).rolling(200).mean() - 1.0
    return pd.Series(np.select([gap > band, gap < -band], ["up", "down"], "flat"), index=gap.index).where(gap.notna())


RECONCILE_COLS = ["pair", "kind", "live_open", "bt_open", "delay_s", "price_gap", "fee_gap", "profit_gap"]


def _trades(df: pd.DataFrame) -> pd.DataFrame:
    """Dates as one resolution (merge_asof needs it) and the optional fill columns present."""
    df = df.assign(open_date=pd.to_datetime(df["open_date"], utc=True).astype("datetime64[ns, UTC]"))
    for c, v in (("open_rate", np.nan), ("fee_open", np.nan), ("fee_close", np.nan), ("is_short", False)):
        if c not in df:
            df[c] = v
    return df.assign(is_short=df["is_short"].fillna(False).astype(bool))


def reconcile(live: pd.DataFrame, bt: pd.DataFrame, tolerance: pd.Timedelta) -> pd.DataFrame:
    """A league bot's dry run against a backtest of the same strategy, exchange and period, trade by trade: where the
    two part, split the way Perold's implementation shortfall splits it (delay, price, fees, missed fills).

    live: pair, open_date, is_open, profit_ratio, and when known open_rate, fee_open, fee_close, is_short. bt: pair,
    open_date, exit_reason, profit_ratio, and the same optional columns. A live entry matches the backtest entry on
    the same pair nearest in time, within `tolerance` (one candle). One row per live entry in open order (kind matched
    or live_only), then one per backtest entry no live entry matched (bt_only: a fill the bot missed). The gaps are live
    minus backtest: delay_s, price_gap (entry price as a ratio, signed so positive is worse for the side), fee_gap
    (round-trip fee rate) and profit_gap, the last only for trades closed on both sides; a backtest trade still open at
    the end is closed there with exit_reason force_exit, so it has none.
    """
    if not len(live) and not len(bt):
        return pd.DataFrame(columns=RECONCILE_COLS)
    side = _trades(bt)[["pair", "open_date", "open_rate", "fee_open", "fee_close", "profit_ratio", "exit_reason"]] \
        .rename(columns=lambda c: c if c in ("pair", "open_date") else "bt_" + c) if len(bt) else None
    rows = []
    if len(live):
        mine = _trades(live).sort_values("open_date")
        if side is not None:
            side = side.assign(bt_open=side["open_date"]).sort_values("open_date")
            m = pd.merge_asof(mine, side, on="open_date", by="pair", tolerance=tolerance, direction="nearest")
        else:
            m = mine.assign(bt_open=pd.Series(pd.NaT, index=mine.index, dtype="datetime64[ns, UTC]"), bt_open_rate=np.nan, bt_fee_open=np.nan, bt_fee_close=np.nan,
                            bt_profit_ratio=np.nan, bt_exit_reason=None)
        sign = np.where(m["is_short"], -1.0, 1.0)
        closed = ~m["is_open"].astype(bool) & m["bt_open"].notna() & (m["bt_exit_reason"] != "force_exit")
        rows.append(pd.DataFrame({
            "pair": m["pair"], "kind": np.where(m["bt_open"].notna(), "matched", "live_only"),
            "live_open": m["open_date"], "bt_open": m["bt_open"],
            "delay_s": (m["open_date"] - m["bt_open"]).dt.total_seconds(),
            "price_gap": sign * (m["open_rate"].astype(float) / m["bt_open_rate"].astype(float) - 1),
            "fee_gap": (m["fee_open"] + m["fee_close"]).astype(float) - (m["bt_fee_open"] + m["bt_fee_close"]).astype(float),
            "profit_gap": (m["profit_ratio"].astype(float) - m["bt_profit_ratio"].astype(float)).where(closed)}))
        hit = set(zip(m["pair"], m["bt_open"]))
    else:
        hit = set()
    if side is not None:
        missed = side[[(p, t) not in hit for p, t in zip(side["pair"], side["open_date"])]].sort_values("open_date")
        rows.append(pd.DataFrame({"pair": missed["pair"], "kind": "bt_only", "live_open": pd.NaT,
                                  "bt_open": missed["open_date"]}))
    return pd.concat(rows, ignore_index=True).reindex(columns=RECONCILE_COLS)


def drift(live: pd.DataFrame, bt: pd.DataFrame, tolerance: pd.Timedelta) -> dict:
    """A league bot's dry run against a backtest of the same strategy, exchange and period, summed up from
    reconcile(), which it returns too under "reconcile".

    live: pair, open_date, is_open, profit_ratio, profit_abs. bt: pair, open_date, exit_reason,
    profit_ratio, profit_abs. A backtest trade still open at the end counts as an entry but not as a closed trade.
    The gap is the mean live minus backtest profit ratio over matched trades closed on both sides.
    """
    lc = live[~live["is_open"].astype(bool)] if len(live) else live
    bc = bt[bt["exit_reason"] != "force_exit"] if len(bt) else bt
    rec = reconcile(live, bt, tolerance)
    gaps = rec["profit_gap"].dropna().astype(float)
    return {"live_entries": len(live), "bt_entries": len(bt), "matched": int((rec["kind"] == "matched").sum()),
            "live_closed": len(lc), "bt_closed": len(bc),
            "live_expectancy": float(lc["profit_ratio"].mean()) if len(lc) else None,
            "bt_expectancy": float(bc["profit_ratio"].mean()) if len(bc) else None,
            "live_profit": float(lc["profit_abs"].sum()) if len(lc) else 0.0,
            "bt_profit": float(bc["profit_abs"].sum()) if len(bc) else 0.0,
            "gap": float(gaps.mean()) if len(gaps) else None, "gap_trades": len(gaps), "gaps": gaps.tolist(),
            "reconcile": rec}


def confidence_sequence(x, lo: float, hi: float, alpha: float, grid: int = 400) -> tuple[np.ndarray, np.ndarray]:
    """Anytime-valid interval for the mean of values bounded in [lo, hi]: entry t of each array bounds the true mean
    after the first t+1 values, and with probability 1 - alpha no entry ever excludes it, however often it is read
    (Ville's inequality).

    The betting confidence sequence of Waudby-Smith and Ramdas (JRSS B 2024), hedged over both signs, with the
    predictable plug-in bet that adapts to the running variance. A candidate mean m is out once either capital
    process, bet against m, has ever reached 1/alpha; the bounds are the surviving grid cells, one cell wider on each
    side. Values outside [lo, hi] are clipped, so the bounds assume the range holds."""
    y = (np.clip(np.asarray(x, dtype=float), lo, hi) - lo) / (hi - lo)
    n = len(y)
    m = np.linspace(0.0, 1.0, grid + 1)[1:-1]
    if not n:
        return np.empty(0), np.empty(0)
    logk_up, logk_dn = np.zeros(len(m)), np.zeros(len(m))
    peak = np.zeros(len(m))
    bar, c = np.log(2 / alpha), 0.5
    out_lo, out_hi = np.empty(n), np.empty(n)
    mean, var = 0.5, 0.25
    for t in range(n):
        lam = min(np.sqrt(2 * np.log(2 / alpha) / (max(var, 1e-6) * (t + 1) * np.log(t + 2))), 1e6)
        d = y[t] - m
        logk_up += np.log1p(np.clip(np.minimum(lam, c / m) * d, -0.999999, None))
        logk_dn += np.log1p(np.clip(-np.minimum(lam, c / (1 - m)) * d, -0.999999, None))
        peak = np.maximum(peak, np.maximum(logk_up, logk_dn))
        alive = np.flatnonzero(peak < bar)
        if len(alive):
            first, last = alive[0], alive[-1]
            out_lo[t], out_hi[t] = (m[first - 1] if first else 0.0), (m[last + 1] if last + 1 < len(m) else 1.0)
        else:
            out_lo[t] = out_hi[t] = float(np.mean(y[: t + 1]))
        mean = (0.5 + y[: t + 1].sum()) / (t + 2)
        var = (0.25 + ((y[: t + 1] - mean) ** 2).sum()) / (t + 2)
    out_lo, out_hi = np.maximum.accumulate(out_lo), np.minimum.accumulate(out_hi)
    return lo + (hi - lo) * out_lo, lo + (hi - lo) * np.maximum(out_hi, out_lo)


def bucket_spread(r: pd.Series, trend: pd.Series, c: dict) -> tuple[str | None, bool]:
    """Each BTC trend bucket's summed return: all three have enough days, at most max_negative_regimes lose, and none
    earns over max_regime_share of the profit."""
    by = r.groupby(trend.reindex(r.index)).agg(["sum", "count"])
    by = by[by["count"] >= c["min_regime_days"]]["sum"]
    gain = by[by > 0].sum()
    ok = (len(by) == 3 and int((by < 0).sum()) <= c["max_negative_regimes"]
          and gain > 0 and by.max() / gain <= c["max_regime_share"])
    return ", ".join(f"{k} {v:+.0%}" for k, v in by.items()) or None, bool(ok)


def cusum_decay(live, base, lo: float | None, c: dict) -> dict | None:
    """CUSUM over `live` in order of the log growth of a bet that the mean has fallen under `lo`, the base sample's
    interval low end: each step is log(1 + lam (lo - x)). While the mean is at least `lo` that bet gains nothing on
    average, whatever the shape of the returns, so the bar, ln(decay_false_alarm_trades), keeps its average run to a
    false alarm on fat-tailed and skewed returns too (an e-detector: Shin, Ramdas and Rinaldo 2024), and a false alarm
    within n steps has probability at most n / decay_false_alarm_trades.

    lam is lo / variance, the growth-optimal bet to second order against a mean of zero, held to what the base sample's
    best return cannot bankrupt; the bound assumes live returns stay under that best, and a rare one over it only
    restarts the sum. The statistic floors at zero, so old good steps bank nothing. None with nothing live or no edge
    to decay from."""
    x, r = np.asarray(live, dtype=float), np.asarray(base, dtype=float)
    if not len(x) or lo is None or lo <= 0 or len(r) < c["min_member_trades"] or not r.std(ddof=1):
        return None
    lam = min(lo / r.var(ddof=1), 1 / (r.max() - lo))
    bar = float(np.log(c["decay_false_alarm_trades"]))
    stat = peak = 0.0
    at = None
    for i, v in enumerate(np.log1p(np.maximum(lam * (lo - x), -0.999999)), 1):
        stat = max(0.0, stat + v)
        peak = max(peak, stat)
        if at is None and stat >= bar:
            at = i
    return {"stat": stat, "peak": peak, "bar": bar, "n": len(x), "at": at}
