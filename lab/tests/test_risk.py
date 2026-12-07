import math

import numpy as np
import pandas as pd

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


def test_negative_skew_flags_below_the_floor_only():
    assert risk.negative_skew(-0.3) is True and risk.negative_skew(0.3) is False
    assert risk.negative_skew(None) is None
