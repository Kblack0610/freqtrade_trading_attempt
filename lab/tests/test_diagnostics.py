import math

import numpy as np

from lab.core import config as core_config
from lab.core.risk import YEAR
from lab.crypto import diagnostics

CFG = core_config.load_config()
D = CFG["diagnostics"]


def daily(vol: float, n: int):
    """A zero-mean alternating series whose annualised sample volatility is `vol`."""
    sd = vol / math.sqrt(YEAR)
    x = np.tile([sd, -sd], n // 2)
    return x


def test_vol_gate_passes_near_the_target_and_fails_far_from_it():
    n = D["min_days"] * 2
    assert diagnostics.vol_gate(daily(0.25, n), 0.25, CFG)["pass"]
    assert diagnostics.vol_gate(daily(0.25 * (1 + D["vol_tolerance"] * 0.5), n), 0.25, CFG)["pass"]
    far = diagnostics.vol_gate(daily(0.25 * 3, n), 0.25, CFG)
    assert not far["pass"] and far["gate"] == "realised_vol"


def test_vol_gate_fails_with_too_few_days_or_no_variation():
    short = diagnostics.vol_gate(daily(0.25, D["min_days"] - 2), 0.25, CFG)
    assert not short["pass"] and short["value"] is None
    assert not diagnostics.vol_gate([0.0] * (D["min_days"] * 2), 0.25, CFG)["pass"]


def test_forecast_gate_with_no_candles_fails_and_reports_no_value():
    out = diagnostics.forecast_gate({}, {16: 1.0}, 1.0, CFG)
    assert not out["pass"] and out["value"] is None and out["gate"] == "mean_abs_forecast"
