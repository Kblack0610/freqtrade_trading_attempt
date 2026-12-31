"""The trading rules (rules.toml): each variation's forecast series, its scalar, its weight and the forecast
correlations the FDM reads. Knows nothing about instruments or venues; pure apart from reading the TOML file.

EWMAC and breakout are lab/forecasts.py's, called and never copied. Carry lives here rather than there because a change
to lab/forecasts.py changes the hash SystemD's walk-forward folds are keyed on and reruns every one of them.
"""

import math
import tomllib
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from lab import forecasts
from lab.core import risk

RULES = Path(__file__).resolve().parent / "rules.toml"
CARRY_SCALAR = 30.0  # App B: carry's forecast scalar, "around 30"


def carry_forecast(close: pd.Series, carry: pd.Series | None, days: int, scalar: float = CARRY_SCALAR) -> pd.Series:
    """App B: the annual net expected return of holding long (a fraction a year, aligned to `close`; for a perpetual
    swap minus its annualised funding, which a long pays), over the instrument's annual volatility, times `scalar`,
    capped at +-20. NaN where there is no carry or no volatility yet."""
    if carry is None:
        return pd.Series(np.nan, index=close.index)
    vol = risk.price_vol(close.astype(float)) * math.sqrt(days)
    return (carry.reindex(close.index).astype(float) / vol * scalar).clip(-forecasts.CAP, forecasts.CAP)


@dataclass(frozen=True)
class Rule:
    name: str
    function: str
    params: dict
    weight: float

    @property
    def scalar(self) -> float | None:
        """The forecast scalar shown beside the rule; None for breakout, whose range already spans +-20."""
        if self.function == "ewmac":
            return forecasts.EWMAC_SCALAR[self.params["fast"]]
        return self.params.get("scalar")

    def forecast(self, close: pd.Series, days: int, carry: pd.Series | None = None) -> pd.Series:
        """This variation's forecast at every bar of `close`; the value at t reads bars 0..t only."""
        if self.function == "ewmac":
            return forecasts.ewmac(close, self.params["fast"])
        if self.function == "breakout":
            return forecasts.breakout_forecast(close, self.params["window"])
        return carry_forecast(close, carry, days, self.params.get("scalar", CARRY_SCALAR))


FUNCTIONS = {"ewmac": {"fast"}, "breakout": {"window"}, "carry": {"scalar"}}


@dataclass(frozen=True)
class RuleSet:
    rules: dict[str, Rule]
    corr: dict[frozenset, float]

    @property
    def weights(self) -> dict[str, float]:
        return {n: r.weight for n, r in self.rules.items()}

    def correlation(self, names: list[str]) -> np.ndarray:
        """The forecast correlation matrix of `names`, in that order."""
        return np.array([[1.0 if a == b else self.corr[frozenset((a, b))] for b in names] for a in names])

    def frame(self, close: pd.Series, days: int, carry: pd.Series | None = None) -> pd.DataFrame:
        """Every rule's forecast series, one column per rule."""
        return pd.DataFrame({n: r.forecast(close, days, carry) for n, r in self.rules.items()}, index=close.index)


def load_rules(path: Path = RULES) -> RuleSet:
    """The rule set, checked: known functions and parameters, weights summing to 1, a correlation for each weighted
    pair."""
    raw = tomllib.loads(path.read_text())
    rules: dict[str, Rule] = {}
    for name, r in raw["rule"].items():
        fn, weight = r["function"], float(r["weight"])
        params = {k: v for k, v in r.items() if k not in ("function", "weight")}
        if fn not in FUNCTIONS or not set(params) <= FUNCTIONS[fn] or weight < 0:
            raise ValueError(f"{name}: function {fn} with {sorted(params)} and weight {weight} is not a rule")
        if fn == "ewmac" and params.get("fast") not in forecasts.EWMAC_SCALAR:
            raise ValueError(f"{name}: EWMAC has no published scalar for fast span {params.get('fast')}")
        rules[name] = Rule(name, fn, params, weight)
    if not np.isclose(sum(r.weight for r in rules.values()), 1.0):
        raise ValueError("rule weights must sum to 1")
    corr: dict[frozenset, float] = {}
    for pair, c in raw.get("correlation", {}).items():
        a, b = pair.split()
        if a not in rules or b not in rules:
            raise ValueError(f"correlation {pair!r} names an unknown rule")
        corr[frozenset((a, b))] = float(c)
    weighted = [n for n, r in rules.items() if r.weight > 0]
    missing = [f"{a} {b}" for i, a in enumerate(weighted) for b in weighted[i + 1:] if frozenset((a, b)) not in corr]
    if missing:
        raise ValueError(f"weighted rules with no correlation: {missing}")
    return RuleSet(rules, corr)
