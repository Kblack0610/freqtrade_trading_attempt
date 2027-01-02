import datetime as dt
import math

import numpy as np
import pandas as pd
import pytest

from lab import metrics
from lab.core.util import utc


FEE = 0.002  # round trip


def trades(*rows) -> pd.DataFrame:
    return pd.DataFrame([{"open_date": utc(o), "close_date": utc(c), "open_rate": 100.0,
                          "close_rate": 100.0 * (1 + p / 100 + FEE), "min_rate": 100.0 + min(p, 0), "profit_abs": p, "profit_ratio": p / 100}
                         for o, c, p in rows])


def test_daily_returns_compound_on_the_running_balance():
    d = metrics.daily_returns(trades(("2026-01-01 01:00", "2026-01-01 05:00", 10.0),
                                     ("2026-01-02 09:00", "2026-01-03 02:00", -20.0)),
                              "2026-01-01", "2026-01-05", 1000.0)
    assert list(d["day"]) == [dt.date(2026, 1, d_) for d_ in (1, 2, 3, 4)]
    assert d["ret"].tolist() == [0.01, 0.0, -20 / 1010, 0.0]
    assert d["trades"].tolist() == [1, 0, 1, 0]


def test_daily_returns_of_no_trades_are_zeros():
    d = metrics.daily_returns(trades().reindex(columns=["open_date", "close_date", "profit_abs"]),
                              "2026-01-01", "2026-01-04", 1000.0)
    assert d["ret"].tolist() == [0.0, 0.0, 0.0]


def test_max_drawdown():
    assert math.isclose(metrics.max_drawdown(np.array([0.1, -0.5, 0.2])), 0.5)
    assert metrics.max_drawdown(np.array([0.01, 0.02])) == 0.0


@pytest.mark.parametrize("returns, expected", [
    ([0.01, 0.03], math.sqrt(730)),
    ([-0.01, -0.03], -math.sqrt(730)),
    ([-0.01, 0.01], 0.0),
    ([0.0, 0.01, 0.02], math.sqrt(365)),
])
def test_sharpe_from_known_daily_returns(returns, expected):
    assert metrics.sharpe(np.array(returns)) == pytest.approx(expected)


@pytest.mark.parametrize("returns", [[], [0.01], [0.01, 0.01], [0.0, 0.0]])
def test_sharpe_is_unavailable_without_sample_variance(returns):
    assert metrics.sharpe(np.array(returns)) is None


def test_exposure_merges_overlapping_trades():
    t = trades(("2026-01-01 00:00", "2026-01-01 12:00", 1.0), ("2026-01-01 06:00", "2026-01-01 18:00", 1.0),
               ("2026-01-02 00:00", "2026-01-02 06:00", 1.0))
    e = metrics.exposure(t, pd.Timestamp("2026-01-01", tz="UTC"), pd.Timestamp("2026-01-03", tz="UTC"))
    assert math.isclose(e, 24 / 48)


def test_block_bootstrap_keeps_runs_and_wraps():
    idx = metrics.block_sample(np.arange(7), 3, 50, np.random.default_rng(1), 9)
    assert idx.shape == (50, 9) and idx.min() >= 0 and idx.max() < 7
    assert all((idx[:, 1] - idx[:, 0]) % 7 == 1)


@pytest.mark.parametrize("n, block, length", [(400, 10, None), (200, 10, 90), (7, 3, 9), (2, 5, 12), (30, 1, None)])
def test_block_bootstrap_draws_what_the_index_form_drew(n, block, length):
    """The windowed draw is the old modulo-index one, value for value, so every stored interval stays as it was."""
    x = np.random.default_rng(3).normal(0, 1, n)
    rng = np.random.default_rng(9)
    starts = rng.integers(0, n, size=(50, -(-(length or n) // block)))
    want = x[((starts[:, :, None] + np.arange(block)) % n).reshape(50, -1)[:, :length or n]]
    assert np.array_equal(metrics.block_sample(x, block, 50, np.random.default_rng(9), length), want)


def test_intervals_and_monte_carlo_repeat_for_a_seed():
    r = np.random.default_rng(3).normal(0.001, 0.02, 400)
    assert metrics.sharpe_ci(r, 7) == metrics.sharpe_ci(r, 7) != metrics.sharpe_ci(r, 8)
    lo, hi = metrics.sharpe_ci(r, 7)
    assert lo < metrics.sharpe(r) < hi
    a, b = metrics.monte_carlo(r, 90, 11), metrics.monte_carlo(r, 90, 11)
    assert a == b and a != metrics.monte_carlo(r, 90, 12)
    assert a["p10"] < a["p50"] < a["p90"] and 0 < a["prob_loss"] < 1 and a["exp_max_drawdown"] > 0
    assert metrics.mean_ci(np.array([1.0]), 1) == (None, None)


def test_minimum_backtest_years_follows_the_bailey_bound():
    assert math.isclose(metrics.min_backtest_years(1.0, 10), 2 * math.log(10))
    assert math.isclose(metrics.min_backtest_years(0.5, 10), 4 * metrics.min_backtest_years(1.0, 10))
    assert metrics.min_backtest_years(1.0, 1) == 0.0
    assert metrics.min_backtest_years(0.0, 10) is None and metrics.min_backtest_years(-1.0, 10) is None
    assert metrics.min_backtest_years(None, 10) is None


def test_worst_open_sees_a_loss_that_closed_as_a_win():
    d = pd.Timestamp("2026-01-01", tz="UTC")
    t = trades((d, d, 1.0), (d, d, -2.0)).assign(min_rate=[70.0, 98.0])
    assert t["profit_abs"].iloc[0] > 0 and math.isclose(metrics.worst_open(t), -0.30)
    assert metrics.worst_open(t.iloc[0:0]) is None
    assert metrics.worst_open(t.assign(min_rate=None)) is None


def ms(day: str) -> int:
    return int(pd.Timestamp(day, tz="UTC").timestamp() * 1000)


def resized() -> tuple[pd.DataFrame, dict]:
    """Bought 1 coin at 100 and 1 at 120, sold 1 at 130 and the last at 90, 1% a side, closes 110, 120, 140, 100, 90."""
    orders = [{"ts": ms(d), "entry": e, "amount": 1.0, "price": p}
              for d, e, p in (("2026-01-01", True, 100.0), ("2026-01-02", True, 120.0), ("2026-01-03", False, 130.0),
                              ("2026-01-05", False, 90.0))]
    t = pd.DataFrame([{"pair": "X/USD", "open_date": utc("2026-01-01"), "close_date": utc("2026-01-05"), "open_rate": 110.0,
                       "close_rate": 90.0, "min_rate": 90.0, "max_stake_amount": 220.0, "fee_open": 0.01, "fee_close": 0.01,
                       "profit_abs": -4.4, "profit_ratio": -4.4 / 220, "orders": orders}])
    days = pd.date_range("2026-01-01", periods=5, tz="UTC")
    return t, {"X/USD": pd.Series([110.0, 120.0, 140.0, 100.0, 90.0], index=days)}


def test_a_resized_position_is_marked_to_every_close_and_pays_each_orders_fee():
    t, closes = resized()
    d = metrics.marked_returns(t, closes, "2026-01-01", "2026-01-07", 1000.0)
    # cash -101, -222.2, -93.5, -93.5, -4.4 plus 1, 2, 1, 1, 0 coins at the close
    want = [1000 - 101 + 110, 1000 - 222.2 + 240, 1000 - 93.5 + 140, 1000 - 93.5 + 100, 1000 - 4.4, 1000 - 4.4]
    assert (1000 + d["pnl"].cumsum()).tolist() == pytest.approx(want)
    assert np.prod(1 + d["ret"]) == pytest.approx(0.9956), "the days compound to the trade's own profit"
    before = [1000.0, *want[:-1]]
    assert (d["cost"] * before).tolist() == pytest.approx([1.0, 1.2, 1.3, 0.0, 0.9, 0.0])
    assert (d["traded"] * before).tolist() == pytest.approx([100.0, 120.0, 130.0, 0.0, 90.0, 0.0])
    assert (d["held"] * before).tolist() == pytest.approx([110.0, 240.0, 140.0, 100.0, 0.0, 0.0])
    assert d["trades"].tolist() == [0, 0, 0, 0, 1, 0]
    booked = metrics.daily_returns(t, "2026-01-01", "2026-01-07", 1000.0)
    assert (booked["ret"] != 0).sum() == 1, "negative control: booking on the close date shows one day of five"


def test_a_resized_trades_fee_comes_from_its_orders_not_its_rates():
    t, closes = resized()
    c = metrics.order_costs(t).iloc[0]
    assert c["fee_ratio"] == pytest.approx(0.02) and c["gross_ratio"] == pytest.approx(0.0)
    assert metrics.fill_costs(t).iloc[0]["fee_ratio"] < 0, "negative control: close over open gives a negative fee"
    daily = metrics.marked_returns(t, closes, "2026-01-01", "2026-01-07", 1000.0)
    m = metrics.window_metrics(daily, metrics.order_costs(t), 5)
    assert m["turnover"] == pytest.approx(daily["traded"].sum() / 2 / daily["held"].sum() * 365)
    assert m["cost_sr"] == pytest.approx(daily["cost"].mean() * 365 / (daily["ret"].std() * math.sqrt(365))) and m["cost_sr"] > 0


def test_held_counts_the_hours_of_a_day_and_an_exit_at_the_end_is_the_last_days():
    t, closes = resized()
    orders = [{"ts": ms("2026-01-01 06:00"), "entry": True, "amount": 1.0, "price": 100.0},
              {"ts": ms("2026-01-03"), "entry": False, "amount": 1.0, "price": 120.0}]
    d = metrics.marked_returns(t.assign(orders=[orders]), closes, "2026-01-01", "2026-01-03", 1000.0)
    assert d["held"].iloc[0] == pytest.approx(0.75 * 110 / 1000)
    assert d["pnl"].sum() == pytest.approx(20 - 1.0 - 1.2) and d["trades"].tolist() == [0, 1]


def test_a_trade_with_no_closing_order_is_held_to_the_last_day_at_its_close():
    t, closes = resized()
    d = metrics.marked_returns(t.assign(orders=[t["orders"].iloc[0][:3]]), closes, "2026-01-01", "2026-01-06", 1000.0)
    # after the sale at 130: cash -93.5 and 1 coin, marked at 140, 100 and 90; no exit fee
    assert (1000 + d["pnl"].cumsum()).tolist()[2:] == pytest.approx([1000 - 93.5 + 140, 1000 - 93.5 + 100, 1000 - 93.5 + 90])
    assert d["trades"].tolist() == [0, 0, 0, 0, 1]


def test_a_position_with_no_close_to_mark_it_is_an_error():
    t, closes = resized()
    with pytest.raises(ValueError, match="X/USD: no daily close"):
        metrics.marked_returns(t, {"X/USD": closes["X/USD"].iloc[2:]}, "2026-01-01", "2026-01-07", 1000.0)
    empty = metrics.marked_returns(t.iloc[0:0], {}, "2026-01-01", "2026-01-04", 1000.0)
    assert empty["ret"].tolist() == [0.0, 0.0, 0.0] and empty["held"].sum() == 0


def hold_series(n=400, seed=1):
    days = pd.date_range("2025-01-01", periods=n, freq="D").date
    btc = np.random.default_rng(seed).normal(0.002, 0.03, n)
    close = pd.Series(100.0 * np.cumprod(1 + btc), index=days)
    return days, btc, close


def test_riding_the_market_is_no_excess_over_hold():
    days, btc, close = hold_series()
    daily = pd.DataFrame({"day": days, "ret": 0.5 * btc})
    x, lo, hi = metrics.hold_excess(daily, close, 0.5, 3)
    assert abs(x) < 1e-9 and abs(lo) < 1e-9 and abs(hi) < 1e-9
    assert metrics.hold_excess(daily, close, 0.5, 3) == (x, lo, hi)


def test_a_real_edge_clears_hold_and_short_history_gives_nothing():
    days, btc, close = hold_series()
    daily = pd.DataFrame({"day": days, "ret": 0.5 * btc + 0.003})
    x, lo, hi = metrics.hold_excess(daily, close, 0.5, 3)
    assert math.isclose(x, 0.003 * 365) and lo <= x <= hi and lo > 0
    assert metrics.hold_excess(daily.tail(10), close, 0.5, 3) == (None, None, None)
    assert metrics.hold_excess(daily, pd.Series(dtype=float), 0.5, 3) == (None, None, None)


def test_window_metrics_on_a_known_series():
    days = pd.date_range("2026-01-01", periods=60, freq="D", tz="UTC")
    t = trades(*[(d, d + pd.Timedelta(hours=6), 10.0 if i % 3 else -5.0) for i, d in enumerate(days[::2])])
    daily = metrics.daily_returns(t, days[0], days[-1] + pd.Timedelta(days=1), 1000.0)
    m = metrics.window_metrics(daily, metrics.fill_costs(t), 5)
    assert m["days"] == 60 and m["trades"] == 30 and m["total_return"] > 0
    assert m["profit_factor"] == 200 / 50 and math.isclose(m["winrate"], 20 / 30)
    assert m["avg_win"] > 0 and m["avg_loss"] > 0 and math.isclose(m["avg_win"] / m["avg_loss"], 2.0, rel_tol=0.05)
    assert m["expectancy_lo"] < m["expectancy"] < m["expectancy_hi"]
    assert math.isclose(m["gross_expectancy"], m["expectancy"] + FEE) and math.isclose(m["fee_per_trade"], FEE)
    assert m["gross_expectancy_lo"] < m["gross_expectancy"] < m["gross_expectancy_hi"]
    assert math.isclose(m["exposure"], 30 * 6 / (60 * 24)) and m["median_hold_hours"] == 6
    assert m == metrics.window_metrics(daily, metrics.fill_costs(t), 5)


@pytest.mark.parametrize("returns, expected", [
    ([0.0, 0.0, 0.0, 0.04], 2.0),
    ([0.0, 0.0, 0.0, -0.04], -2.0),
    ([-0.02, -0.01, 0.01, 0.02], 0.0),
    ([0.01] * 4, 0.0),
])
def test_window_skew_uses_daily_returns_including_inactive_days(returns, expected):
    daily = pd.DataFrame({"day": pd.date_range("2026-01-01", periods=len(returns)).date, "ret": returns})
    t = trades(("2026-01-01", "2026-01-01", 1.0))
    assert metrics.window_metrics(daily, metrics.fill_costs(t), 5)["skew"] == pytest.approx(expected)


def test_regimes_need_200_days_for_a_trend():
    close = pd.Series(np.linspace(100, 300, 260), index=pd.date_range("2025-01-01", periods=260).date)
    r = metrics.regimes(close, 0.05, 30)
    assert r["trend"].iloc[:199].isna().all() and (r["trend"].iloc[199:] == "up").all()
    assert set(r["vol_bucket"].dropna()) <= {"low", "mid", "high"}
    assert r["vol_bucket"].iloc[:59].isna().all() and r["vol_bucket"].iloc[59:].notna().all()


def test_a_regime_label_never_changes_when_later_days_arrive():
    rng = np.random.default_rng(3)
    close = pd.Series(100 * np.exp(np.cumsum(rng.normal(0, 0.02, 700))), index=pd.date_range("2022-01-01", periods=700))
    full = metrics.regimes(close, 0.05, 90).set_index("day")
    for n in (300, 450, 600):
        cut = metrics.regimes(close.iloc[:n], 0.05, 90).set_index("day")
        pd.testing.assert_frame_equal(cut[["trend", "vol_bucket"]], full.loc[cut.index, ["trend", "vol_bucket"]])
    # the whole-history terciles this replaced do change: the first label moves once a calm year is appended
    calm = pd.concat([close, pd.Series(close.iloc[-1] * np.exp(np.cumsum(rng.normal(0, 0.001, 700))),
                                       index=pd.date_range(close.index[-1] + pd.Timedelta(days=1), periods=700))])
    vol = lambda c: np.log(c).diff().rolling(30).std()
    assert vol(close).quantile(2 / 3) != vol(calm).quantile(2 / 3)


def test_drift_matches_entries_within_a_candle():
    t = utc
    live = pd.DataFrame({"pair": ["BTC/USD", "BTC/USD", "ETH/USD"],
                         "open_date": [t("2026-11-01 10:02"), t("2026-11-02 09:00"), t("2026-11-02 12:00")],
                         "is_open": [False, False, True], "profit_ratio": [0.01, -0.02, 0.0], "profit_abs": [3.0, -6.0, 0.0]})
    bt = pd.DataFrame({"pair": ["BTC/USD", "ETH/USD", "ETH/USD"],
                       "open_date": [t("2026-11-01 10:00"), t("2026-11-02 12:00"), t("2026-11-03 00:00")],
                       "exit_reason": ["roi", "force_exit", "roi"], "profit_ratio": [0.015, 0.01, 0.02],
                       "profit_abs": [4.5, 3.0, 6.0]})
    d = metrics.drift(live, bt, pd.Timedelta("5m"))
    assert (d["live_entries"], d["bt_entries"], d["matched"], d["live_closed"], d["bt_closed"]) == (3, 3, 2, 2, 2)
    assert d["gap_trades"] == 1 and math.isclose(d["gap"], -0.005) and d["gaps"] == pytest.approx([-0.005])
    assert math.isclose(d["live_expectancy"], -0.005) and math.isclose(d["bt_profit"], 10.5)
    assert metrics.drift(live.iloc[0:0], bt, pd.Timedelta("5m"))["matched"] == 0


def test_seeds_fit_the_hyperopt_samplers():
    seeds = [metrics.seed_of("Strategy001", "binanceus", dt.date(2026, m, 1)) for m in range(1, 13)]
    assert all(0 <= s < 2 ** 32 for s in seeds)
    np.random.RandomState(max(seeds))  # optuna's samplers seed numpy's RandomState, which refuses 2**32 and up


def test_effective_trials_counts_independent_series_once_each_and_copies_once():
    rng = np.random.default_rng(1)
    x = pd.DataFrame(rng.normal(0, 0.01, size=(2000, 6)))
    assert 5.5 < metrics.effective_trials(x) <= 6.0
    same = pd.DataFrame({i: x[0] for i in range(6)})
    assert metrics.effective_trials(same) == pytest.approx(1.0)
    # three copies of one plus three independent: eigenvalues 3, 1, 1, 1, so 6^2 / 12
    mixed = pd.concat([same.iloc[:, :3], x.iloc[:, 3:]], axis=1, ignore_index=True)
    assert metrics.effective_trials(mixed) == pytest.approx(3.0, abs=0.15)
    assert metrics.effective_trials(x.iloc[:, :1]) == 1.0


def test_pbo_is_low_with_one_truly_better_strategy_and_near_half_on_noise():
    rng = np.random.default_rng(7)
    noise = rng.normal(0, 0.01, size=(800, 20))
    r = metrics.pbo(noise)
    assert r["splits"] == 12870 and 0.3 < r["pbo"] < 0.7
    planted = noise.copy()
    planted[:, 3] += 0.004
    assert metrics.pbo(planted)["pbo"] < 0.05
    assert metrics.pbo(noise[:20]) is None and metrics.pbo(noise[:, :1]) is None


def test_pbo_panel_ranks_the_median_history_and_refuses_a_short_sample():
    rng = np.random.default_rng(7)
    days = pd.date_range("2020-01-01", periods=800, freq="D")
    cols = {i: pd.Series(rng.normal(0, 0.01, 800), index=days) for i in range(6)}
    cols["late"] = cols.pop(5)[600:]  # 200 days: shorter than the median history, so left out
    r = metrics.pbo_panel(cols, 8)
    assert r["strategies"] == 5 and r["days"] == 800 and 0 <= r["pbo"] <= 1
    assert metrics.pbo_panel(cols, 8, 365)["strategies"] == 5
    short = {k: c[-60:] for k, c in cols.items()}  # 60 days, under PBO_MIN_DAYS: no PBO, not 0
    assert metrics.pbo_panel(short, 8) is None


def test_trades_needed_matches_the_closed_form():
    x = np.array([0.03, -0.01] * 50)  # mean 0.01, sd about 0.0201
    expect = math.ceil((1.645 * x.std(ddof=1) / x.mean()) ** 2) - len(x)
    assert metrics.trades_needed(x) == max(0, expect)
    small = np.array([0.05, -0.04, 0.03, -0.02])
    assert metrics.trades_needed(small) == math.ceil((1.645 * small.std(ddof=1) / small.mean()) ** 2) - 4
    assert metrics.trades_needed(np.array([-0.01, 0.005])) is None


def test_trades_needed_of_a_barely_positive_mean_is_huge_and_past_a_bigint_none():
    thin = np.array([0.02, -0.02 + 1e-6] * 50)  # mean 5e-7: about 4.3 billion, past a Postgres integer
    assert metrics.trades_needed(thin) > 2 ** 31
    assert metrics.trades_needed(np.array([0.02, -0.02 + 1e-15] * 50)) is None
    assert metrics.trades_needed(np.array([0.02, -0.02, 3e-300])) is None  # (sd / mean)^2 is inf


def test_diff_ci_straddles_zero_for_one_sample_and_clears_it_for_a_shifted_one():
    rng = np.random.default_rng(3)
    x = rng.normal(0.001, 0.01, 400)
    lo, hi = metrics.diff_ci(x, x, 7)
    assert lo < 0 < hi
    lo, _ = metrics.diff_ci(x + 0.01, x, 7)
    assert lo > 0
    assert metrics.diff_ci(x, np.array([1.0]), 7) == (None, None)


def test_confidence_sequence_keeps_its_level_under_optional_stopping():
    """The negative control: a fixed-sample t test read after every trade rejects a true mean far above alpha; the
    sequence, read just as often, excludes the true mean in at most alpha of runs."""
    from scipy.stats import t as student
    rng, alpha, n, runs = np.random.default_rng(7), 0.1, 150, 300
    seq_miss = t_miss = 0
    for _ in range(runs):
        x = np.clip(rng.normal(0.01, 0.04, n), -0.3, 0.3)
        lo, hi = metrics.confidence_sequence(x, -0.3, 0.3, alpha, grid=100)
        seq_miss += bool(((lo > 0.01) | (hi < 0.01)).any())
        k = np.arange(2, n + 1)
        mean = np.cumsum(x)[1:] / k
        sd = np.array([x[:i].std(ddof=1) for i in k])
        half = student.ppf(1 - alpha / 2, k - 1) * sd / np.sqrt(k)
        t_miss += bool(((mean - half > 0.01) | (mean + half < 0.01)).any())
    assert seq_miss / runs <= alpha
    assert t_miss / runs > 2 * alpha


def test_confidence_sequence_separates_a_real_edge_and_never_widens():
    x = np.random.default_rng(1).normal(0.03, 0.02, 200)
    lo, hi = metrics.confidence_sequence(x, -0.3, 0.3, 0.05, grid=200)
    assert lo[-1] > 0 and lo[-1] <= x.mean() <= hi[-1]
    assert (np.diff(lo) >= 0).all() and (np.diff(hi) <= 0).all()
    assert metrics.confidence_sequence([], -1, 1, 0.05)[0].size == 0
    bad_lo, bad_hi = metrics.confidence_sequence(np.full(100, -0.05), -0.3, 0.3, 0.05, grid=200)
    assert bad_hi[-1] < 0


DECAY = {"min_member_trades": 30, "decay_false_alarm_trades": 1000}


def _skewed(rng, n):
    """Many small gains and rare large losses: a negated lognormal, mean 0 and deviation 1."""
    s = 1.5
    return (np.exp(s * s / 2) - np.exp(s * rng.normal(size=n))) / np.sqrt((np.exp(s * s) - 1) * np.exp(s * s))


SHAPES = {"normal": lambda rng, n: rng.normal(size=n),
          "fat-tailed": lambda rng, n: rng.standard_t(2.1, n) / np.sqrt(2.1 / 0.1),
          "skewed": _skewed}


def _normal_steps_alarm(live, base, lo):
    """The normal log-likelihood ratio CUSUM that cusum_decay replaced, for the negative control."""
    stat = 0.0
    for v in lo / base.var(ddof=1) * (lo / 2 - live):
        stat = max(0.0, stat + v)
        if stat >= np.log(DECAY["decay_false_alarm_trades"]):
            return True
    return False


@pytest.mark.parametrize("shape", SHAPES)
def test_cusum_decay_keeps_its_false_alarm_bar_on_any_shape_of_return(shape):
    """With the mean exactly at the low end, at most n / decay_false_alarm_trades of runs alarm within n steps. The
    negative control: normal steps break that bar on the fat-tailed and the skewed returns."""
    rng, lo, n, runs = np.random.default_rng(7), 0.005, 100, 2000
    alarms = normal_alarms = 0
    for _ in range(runs):
        base, live = (lo + 0.01 * SHAPES[shape](rng, k) for k in (250, n))
        alarms += metrics.cusum_decay(live, base, lo, DECAY)["at"] is not None
        normal_alarms += _normal_steps_alarm(live, base, lo)
    bar = n / DECAY["decay_false_alarm_trades"]
    assert alarms / runs <= bar
    assert (normal_alarms / runs > 1.5 * bar) == (shape != "normal")


@pytest.mark.parametrize("shape", SHAPES)
def test_cusum_decay_catches_an_edge_that_is_gone(shape):
    rng, lo, runs = np.random.default_rng(8), 0.005, 200
    caught = sum(metrics.cusum_decay(0.01 * SHAPES[shape](rng, 300), lo + 0.01 * SHAPES[shape](rng, 250), lo, DECAY)["at"]
                 is not None for _ in range(runs))
    assert caught / runs >= 0.9


def test_cusum_decay_restarts_on_a_gain_over_the_base_samples_best_and_needs_an_edge():
    base = np.random.default_rng(9).normal(0.005, 0.01, 250)
    d = metrics.cusum_decay([-0.01] * 5 + [1.0], base, 0.005, DECAY)
    assert d["peak"] > 0 and d["stat"] == 0 and d["at"] is None
    assert metrics.cusum_decay([0.01], base, 0.0, DECAY) is None and metrics.cusum_decay([], base, 0.005, DECAY) is None


def test_reconcile_splits_each_trade_into_delay_price_fee_and_missed():
    t = utc
    live = pd.DataFrame({"pair": ["BTC/USD", "ETH/USD", "SOL/USD"],
                         "open_date": [t("2026-11-01 10:02"), t("2026-11-02 12:00"), t("2026-11-03 08:00")],
                         "is_open": [False, False, False], "profit_ratio": [0.01, -0.02, 0.0], "profit_abs": [3.0, -6.0, 0.0],
                         "open_rate": [101.0, 99.0, 10.0], "fee_open": [0.002, 0.002, 0.002],
                         "fee_close": [0.002, 0.002, 0.002], "is_short": [False, True, False]})
    bt = pd.DataFrame({"pair": ["BTC/USD", "ETH/USD", "ETH/USD"],
                       "open_date": [t("2026-11-01 10:00"), t("2026-11-02 12:00"), t("2026-11-03 00:00")],
                       "exit_reason": ["roi", "roi", "roi"], "profit_ratio": [0.015, -0.01, 0.02],
                       "profit_abs": [4.5, -3.0, 6.0], "open_rate": [100.0, 100.0, 100.0], "fee_open": [0.001] * 3,
                       "fee_close": [0.001] * 3})
    r = metrics.reconcile(live, bt, pd.Timedelta("5m"))
    assert r["kind"].tolist() == ["matched", "matched", "live_only", "bt_only"]
    assert r["delay_s"].iloc[:2].tolist() == [120.0, 0.0]
    # the long paid 1% over the backtest; the short sold 1% under it: both are worse fills
    assert r["price_gap"].iloc[:2].tolist() == pytest.approx([0.01, 0.01])
    assert r["fee_gap"].iloc[:2].tolist() == pytest.approx([0.002, 0.002])
    assert r["profit_gap"].iloc[:2].tolist() == pytest.approx([-0.005, -0.01])
    assert pd.isna(r["profit_gap"].iloc[2]) and r["bt_open"].iloc[3] == t("2026-11-03 00:00")
    d = metrics.drift(live, bt, pd.Timedelta("5m"))
    assert d["matched"] == 2 and d["gaps"] == pytest.approx([-0.005, -0.01])
    assert metrics.reconcile(live.iloc[0:0], bt, pd.Timedelta("5m"))["kind"].tolist() == ["bt_only"] * 3
    assert metrics.reconcile(live, bt.iloc[0:0], pd.Timedelta("5m"))["kind"].tolist() == ["live_only"] * 3


def test_the_cluster_interval_resamples_events_not_rows():
    # One event with 100 identical rows is one draw: the interval cannot shrink to a point from it.
    pnl = np.array([1.0] * 100 + [-1.0])
    groups = np.array(["a"] * 100 + ["b"])
    lo, hi = metrics.cluster_mean_ci(pnl, groups, 0, min_clusters=2)
    assert lo < 0 < hi
    assert metrics.cluster_mean_ci(pnl, groups, 0) == (None, None)  # 2 events, under the default 20


def test_events_that_move_together_widen_the_interval():
    rng = np.random.default_rng(1)
    shock = np.repeat(rng.normal(0, 1, 40), 10)  # 40 events of 10 contracts that share one outcome
    x = shock + rng.normal(0, 0.1, 400)
    lo_c, hi_c = metrics.cluster_mean_ci(x, np.repeat(np.arange(40), 10), 2)
    lo_r, hi_r = metrics.cluster_mean_ci(x, np.arange(400), 2)
    assert hi_c - lo_c > 2 * (hi_r - lo_r)


def event_trades(price: float, wins: int, losses: int) -> pd.DataFrame:
    """Event fills at `price` per contract paying 1: a win nets 1/price - 1, a loss -1."""
    p = [1 / price - 1] * wins + [-1.0] * losses
    days = pd.date_range("2026-01-01", periods=len(p), freq="D", tz="UTC")
    return pd.DataFrame([{"open_date": d, "close_date": d + pd.Timedelta(hours=6), "open_rate": price,
                          "close_rate": 1.0 if x > 0 else 0.0, "min_rate": np.nan, "profit_abs": x, "profit_ratio": x}
                         for d, x in zip(days, p)])


def event_window(t: pd.DataFrame) -> dict:
    daily = metrics.daily_returns(t, t["open_date"].min(), t["close_date"].max() + pd.Timedelta(days=1), 1000.0)
    return metrics.window_metrics(daily, metrics.fill_costs(t), 5, event=True)


def test_wins_losses_and_breakeven_on_fixed_event_trades():
    # 3 wins and 1 loss at price 0.50 (decimal odds 2.0): W-L 3-1, win rate 75% against a 50% breakeven
    m = event_window(event_trades(0.50, 3, 1))
    assert (m["wins"], m["losses"]) == (3, 1)
    assert m["winrate"] == 0.75 and m["breakeven_winrate"] == pytest.approx(0.50)
    assert m["expectancy"] == pytest.approx((3 * 1.0 - 1.0) / 4)


def test_breakeven_is_one_over_the_average_decimal_odds_across_prices():
    # prices 0.5 and 0.25 are odds 2 and 4, average 3, breakeven 1/3
    t = pd.concat([event_trades(0.50, 1, 0), event_trades(0.25, 0, 1)], ignore_index=True)
    assert event_window(t)["breakeven_winrate"] == pytest.approx(1 / 3)


def test_a_70_percent_win_rate_at_decimal_1_33_loses_money():
    m = event_window(event_trades(0.75, 7, 3))
    assert m["winrate"] == 0.70 and (m["wins"], m["losses"]) == (7, 3)
    assert m["breakeven_winrate"] == pytest.approx(0.75)
    assert m["expectancy"] == pytest.approx(0.7 * (1 / 0.75 - 1) - 0.3) and m["expectancy"] < 0


def test_crypto_breakeven_is_a_half_for_an_equal_win_and_loss_net_of_fees():
    days = pd.date_range("2026-01-01", periods=4, freq="D", tz="UTC")
    t = trades(*[(d, d + pd.Timedelta(hours=6), p) for d, p in zip(days, (10.0, -10.0, 10.0, -10.0))])
    daily = metrics.daily_returns(t, days[0], days[-1] + pd.Timedelta(days=1), 1000.0)
    m = metrics.window_metrics(daily, metrics.fill_costs(t), 5)
    assert (m["wins"], m["losses"]) == (2, 2) and m["breakeven_winrate"] == pytest.approx(0.5)
    t["profit_ratio"] = [0.10, -0.05, 0.10, -0.05]  # a 2:1 payoff breaks even at a third
    assert metrics.breakeven_winrate(t, False) == pytest.approx(1 / 3)
