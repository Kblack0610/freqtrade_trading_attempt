import math

import numpy as np
import pandas as pd
import pytest

from lab.core import config as core_config
from lab.core import risk


def returns(sr: float, n: int = 365, seed: int = 1) -> np.ndarray:
    """n normal daily returns rescaled to a sample Sharpe of exactly sr per day."""
    x = np.random.default_rng(seed).normal(size=n)
    x = (x - x.mean()) / x.std(ddof=1)
    return x * 0.01 + sr * 0.01


def test_deflated_sharpe_falls_as_trials_grow():
    x = returns(0.08)
    alone, crowd = risk.deflated_sharpe(x, 1), risk.deflated_sharpe(x, 61)
    assert alone > 0.9 and crowd < alone
    assert risk.deflated_sharpe(np.zeros(50), 5) is None
    assert risk.deflated_sharpe([0.01, 0.02], 5) is None


def test_deflated_sharpe_clears_a_real_edge_and_not_luck():
    n, k = 365, 89
    luck_bar = 2.5 / math.sqrt(n - 1)  # about the expected best of 89 zero-Sharpe trials over a year
    assert risk.deflated_sharpe(returns(0.25), k) > 0.95  # annualized 4.8
    assert risk.deflated_sharpe(returns(luck_bar), k) < 0.6
    assert risk.deflated_sharpe(returns(0.05), k) < 0.1  # annualized 1.0 is luck among 89


def test_deflated_sharpe_takes_an_array_or_a_series():
    x = returns(0.1)
    assert risk.deflated_sharpe(x, 10) == risk.deflated_sharpe(pd.Series(x), 10)


def test_moments_know_a_skewed_series_and_a_normal_one():
    skew, kurt = risk.moments(returns(0.1, n=5000))
    assert abs(skew) < 0.1 and abs(kurt - 3.0) < 0.3
    assert risk.moments([0.01] * 99 + [-0.5])[0] < -5
    assert risk.moments([0.1, 0.2]) == (0.0, 3.0)


@pytest.mark.parametrize("container", [list, np.array, pd.Series])
def test_normal_fit_matches_known_returns(container):
    fitted = risk.fit_normal(container([-0.02, 0.0, 0.02, 0.04]))
    assert fitted == pytest.approx((0.01, math.sqrt(0.0005)))


@pytest.mark.parametrize("value", [0.0, 0.01, -0.02])
def test_normal_fit_of_flat_returns_has_zero_deviation(value):
    assert risk.fit_normal([value, value]) == pytest.approx((value, 0.0))


@pytest.mark.parametrize("values", [[], [0.01], [0.01, np.nan], [np.inf, 0.0], [0.0, -np.inf]])
def test_normal_fit_needs_two_finite_returns(values):
    assert risk.fit_normal(values) is None


@pytest.mark.parametrize("values", [0.01, [[0.01, 0.02], [0.03, 0.04]]])
def test_normal_fit_rejects_non_series_input(values):
    with pytest.raises(ValueError, match="one-dimensional"):
        risk.fit_normal(values)


def test_cost_in_sharpe_is_chapter_twelves_example():
    std = risk.standardised_cost(0.002 * 0.16, 0.16)  # a round trip costing 0.2% of an asset's 16% annual vol
    assert math.isclose(std, 0.002)
    assert math.isclose(risk.cost_in_sharpe(std, 50), 0.10)
    assert risk.standardised_cost(0.001, 0.0) is None and risk.cost_in_sharpe(None, 50) is None


def test_turnover_annualises_a_windows_trades():
    assert math.isclose(risk.turnover(30, 365), 30.0)
    assert math.isclose(risk.turnover(10, 73), 50.0)
    assert risk.turnover(5, 0) is None


def test_speed_limit_fails_a_rule_above_a_third_of_a_realistic_sharpe():
    assert risk.speed_limit_ok(0.10, 0.13) and risk.speed_limit_ok(0.13, 0.13)
    assert not risk.speed_limit_ok(0.14, 0.13)
    assert not risk.speed_limit_ok(None, 0.13)


def test_realistic_sharpe_haircuts_then_caps():
    assert math.isclose(risk.realistic_sharpe(0.40, 0.65, 0.40), 0.26)
    assert risk.realistic_sharpe(3.0, 0.65, 0.40) == 0.40
    assert risk.realistic_sharpe(None, 0.65, 0.40) is None


def test_fit_rating_sets_the_haircut_of_the_realistic_sharpe():
    rk = core_config.load_config()["risk"]
    in_sample = risk.realistic_sharpe(0.40, risk.fit_factor(risk.IN_SAMPLE, rk), 1.0)
    out_of_sample = risk.realistic_sharpe(0.40, risk.fit_factor(risk.OUT_OF_SAMPLE, rk), 1.0)
    assert math.isclose(in_sample, 0.26) and math.isclose(out_of_sample, 0.30)
    with pytest.raises(KeyError):
        risk.fit_factor("tuned", rk)


def test_confidence_rating_of_a_planted_sharpe_and_length():
    rk = core_config.load_config()["risk"]
    grade = lambda p: risk.confidence_grade(p, rk["confidence_high"], rk["confidence_medium"])  # noqa: E731
    # SR 2 over 3 years: z = 2 sqrt(3) / sqrt(3) = 2, Phi(2) = 0.97725.
    p = risk.sharpe_confidence(2.0, 3 * 365)
    assert math.isclose(p, 0.97725, abs_tol=1e-5) and grade(p) == "high"
    # SR 1 over 1 year: z = 1 / sqrt(1.5) = 0.8165, Phi = 0.7929.
    p = risk.sharpe_confidence(1.0, 365)
    assert math.isclose(p, 0.7929, abs_tol=1e-4) and grade(p) == "medium"
    p = risk.sharpe_confidence(0.5, 90)
    assert p < 0.75 and grade(p) == "low"
    assert risk.sharpe_confidence(-1.0, 365) < 0.5
    assert risk.sharpe_confidence(None, 365) is None and risk.sharpe_confidence(1.0, 0) is None
    assert grade(None) is None


def test_negative_skew_flags_below_the_floor_only():
    assert risk.negative_skew(-0.3) is True and risk.negative_skew(0.3) is False
    assert risk.negative_skew(None) is None


def test_ewma_vol_is_app_d_recursion():
    r = pd.Series(np.random.default_rng(4).normal(0, 0.02, 120))
    a, var, want = 2 / 37, r.iloc[0] ** 2, []
    for x in r:
        var = a * x ** 2 + (1 - a) * var
        want.append(math.sqrt(var))
    got = risk.ewma_vol(r)
    assert got.iloc[:35].isna().all()
    np.testing.assert_allclose(got.iloc[35:], want[35:])
    assert risk.VOL_LOOKBACK == 36 and round(a, 3) == 0.054


def test_ewma_vol_finds_the_true_daily_vol_and_never_reads_ahead():
    close = pd.Series(100 * np.exp(np.cumsum(np.random.default_rng(5).normal(0, 0.03, 900))))
    whole = risk.price_vol(close)
    assert whole.iloc[300:].mean() == pytest.approx(0.03, rel=0.1)
    for cut in (100, 400, 700):
        pd.testing.assert_series_equal(risk.price_vol(close.iloc[:cut]), whole.iloc[:cut])


def test_predictable_risk_from_known_daily_prices():
    close = pd.Series([100.0] * 34 + [110.0, 99.0, 118.8],
                      index=pd.date_range("2026-01-01", periods=37, freq="D"))
    got = risk.price_vol(close)
    # 33 flat days, then +10%, -10%, +20%; App D uses squared returns without demeaning.
    alpha = 2 / 37
    variance = alpha * 0.1 ** 2
    variance = alpha * 0.1 ** 2 + (1 - alpha) * variance
    variance = alpha * 0.2 ** 2 + (1 - alpha) * variance
    assert got.iloc[:36].isna().all()
    assert got.iloc[-1] == pytest.approx(math.sqrt(variance))
    np.testing.assert_allclose(risk.price_vol(close * 10), got, equal_nan=True)
    assert risk.price_vol(pd.Series([100.0] * 37)).iloc[-1] == 0.0


def test_diversification_multiplier_matches_the_book():
    two = np.array([[1, 0.9], [0.9, 1]])
    assert risk.diversification_multiplier([0.5, 0.5], two) == pytest.approx(1 / math.sqrt(0.95))  # 1.026
    assert risk.diversification_multiplier(np.full(3, 1 / 3), np.eye(3)) == pytest.approx(math.sqrt(3))  # Table 18: 1.73
    assert risk.diversification_multiplier(np.full(6, 1 / 6), np.eye(6)) == pytest.approx(math.sqrt(6))  # 2.45, under the cap
    assert risk.diversification_multiplier(np.full(7, 1 / 7), np.eye(7)) == 2.5  # Ch8 cap
    table19 = np.array([[1, 0.9, 0.6, 0.25], [0.9, 1, 0.9, 0.25], [0.6, 0.9, 1, 0.25], [0.25, 0.25, 0.25, 1]])
    assert round(risk.diversification_multiplier([0.21, 0.08, 0.21, 0.5], table19), 2) == 1.31  # Ch15, Table 17 weights
    negative = np.array([[1, -0.5], [-0.5, 1]])
    assert risk.diversification_multiplier([0.5, 0.5], negative) == pytest.approx(math.sqrt(2))  # floored at 0, not 2
    assert risk.diversification_multiplier([1.0], [[1.0]]) == 1.0
    with pytest.raises(ValueError):
        risk.diversification_multiplier([0.5, 0.4], two)


def test_idm_uses_subsystem_correlation_of_seven_tenths_the_price_correlation():
    price = np.array([[1, 0.5], [0.5, 1]])
    np.testing.assert_allclose(risk.subsystem_corr(price), [[1, 0.35], [0.35, 1]])  # Ch11: 0.5 -> 0.35
    assert risk.diversification_multiplier([0.5, 0.5], risk.subsystem_corr(price)) == pytest.approx(1 / math.sqrt(0.675))


def test_vol_target_follows_table_25():
    for sr, a, b in [(0.25, 0.12, 0.06), (0.40, 0.20, 0.10), (0.50, 0.25, 0.12), (0.75, 0.37, 0.19), (1.0, 0.50, 0.25),
                     (1.5, 0.50, 0.25)]:
        assert risk.vol_target(sr) == pytest.approx(a, abs=0.006)
        assert risk.vol_target(sr, negative_skew=True) == pytest.approx(b, abs=0.006)
    assert risk.vol_target(-0.2) == 0.0
    assert risk.book_vol_target(core_config.load_config()["risk"]) == pytest.approx(0.20)


def test_a_position_is_forecast_over_ten_of_the_volatility_scaled_capital():
    # Ch10: $10,000 at a 20% target on a coin with 80% annual volatility is $2,500 at forecast 10.
    assert risk.position_value(10_000, 0.2, 10, 0.8) == pytest.approx(2500)
    assert risk.position_value(10_000, 0.2, 20, 0.8) == pytest.approx(5000)
    assert risk.position_value(10_000, 0.2, 10, 0.8, weight=0.1, idm=1.33) == pytest.approx(332.5)
    assert risk.position_value(10_000, 0.2, -5, 0.8) == 0.0  # long only: floored at 0
    assert risk.position_value(10_000, 0.2, 10, 0.0) == 0.0
    assert risk.position_value(10_000, 0.2, float("nan"), 0.8) == 0.0


def test_position_sizing_gives_equal_risk_to_assets_of_different_volatility():
    capital = 10_000
    target = risk.book_vol_target(core_config.load_config()["risk"])
    daily_returns = _days([0.01, -0.02, 0.015, -0.005, 0.025])
    measured_vols = [risk.annual_vol(daily_returns * scale) for scale in (1, 3)]
    assert measured_vols[1] == pytest.approx(3 * measured_vols[0])
    for low_vol, high_vol in [(0.4, 1.2), measured_vols]:
        low_risk = risk.position_value(capital, target, 10, low_vol) * low_vol
        high_risk = risk.position_value(capital, target, 10, high_vol) * high_vol
        assert low_risk == pytest.approx(high_risk)
        assert low_risk == pytest.approx(capital * target)


def test_position_inertia_trades_only_outside_ten_percent_of_the_target():
    assert not risk.inertia(105, 100) and not risk.inertia(91, 100)
    assert risk.inertia(111, 100) and risk.inertia(89, 100)
    assert risk.inertia(5, 0) and not risk.inertia(0, 0)


def _days(x, start="2026-01-01"):
    return pd.Series(x, index=pd.date_range(start, periods=len(x), freq="D", tz="UTC"))


def test_contrarian_sign_convention():
    m = _days(np.random.default_rng(3).normal(size=60))
    follow = m.shift(1).dropna()
    assert risk.contrarian(-follow, m) == pytest.approx(1.0)
    assert risk.contrarian(follow, m) == pytest.approx(-1.0)
    assert risk.contrarian(-m.shift(2).dropna(), m, lag=2) == pytest.approx(1.0)


def test_contrarian_unrelated_series_is_near_zero():
    rng = np.random.default_rng(4)
    assert abs(risk.contrarian(_days(rng.normal(size=2000)), _days(rng.normal(size=2000)))) < 0.1


def test_contrarian_none_when_short_or_flat():
    m = _days(np.random.default_rng(5).normal(size=60))
    assert risk.contrarian(-m.shift(1).dropna().iloc[:19], m) is None
    assert risk.contrarian(_days(np.full(60, 0.01)), m) is None
    assert risk.contrarian(m, _days(np.zeros(60))) is None
