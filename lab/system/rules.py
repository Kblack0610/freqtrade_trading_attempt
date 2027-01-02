"""The trading rules (rules.toml): each variation's forecast series, its scalar, its weight and the forecast
correlations the FDM reads. Knows nothing about instruments or venues; pure apart from reading the TOML file.

EWMAC, breakout and the mean-reversion gap are lab/forecasts.py's, called and never copied. Carry lives here rather
than there because a change to lab/forecasts.py changes the hash SystemD's walk-forward folds are keyed on and reruns
every one of them. The calls forecast reads the calls the event rules made; which news makes a call is
lab/inputs/call_rules.toml's alone.
"""

import dataclasses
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


def meanrev_forecast(close: pd.Series, eq: int, scalar: float) -> pd.Series:
    """AFTS 26 slowed to daily closes: the gap under an `eq`-day EWMA equilibrium over price volatility, positive when
    the close is below it (lab/forecasts.py dip_forecast, on the 36-day volatility EWMAC uses), smoothed over a quarter
    of `eq` days as breakout is, capped at +-20. NaN until the volatility is warm."""
    gap = forecasts.dip_forecast(close, eq, risk.VOL_LOOKBACK, scalar, bars_per_day=1.0)
    smooth = gap.ewm(span=max(eq // 4, 1), adjust=False, ignore_na=True).mean().where(gap.notna())
    return smooth.clip(-forecasts.CAP, forecasts.CAP)


def calls_forecast(close: pd.Series, calls: pd.Series | None, hold: int, scalar: float) -> pd.Series:
    """Ch7 on a call (lab/inputs/calls.py): the net direction, +1 or -1, of the calls entering at one session's close,
    times `scalar`, held unchanged for `hold` sessions, capped at +-20. A call gives a direction and no size, so it is
    read as an expected return in proportion to the instrument's own volatility, which makes the forecast
    volatility-standardised: the same call reads the same on any instrument, and Ch10's sizing divides by the volatility.

    A call made while another is held changes nothing, so the forecast turns over at most once per `hold` sessions
    however many calls arrive: the Ch12 speed limit by construction. NaN, never 0, where no call is held.

    `calls` is +1 (long) or -1 (short) per call, indexed by the day whose close it enters at; on a holiday it enters at
    the next session."""
    out = np.full(len(close), np.nan)
    if calls is not None and len(close):
        calls = calls[calls.index >= close.index[0]]
        at = close.index.searchsorted(calls.index)
        made = at < len(close)
        net = np.bincount(at[made], weights=calls.to_numpy(dtype=float)[made], minlength=len(close))
        free = 0
        for i in np.flatnonzero(net):
            if i >= free:
                free = i + hold
                out[i:free] = np.sign(net[i]) * scalar
    return pd.Series(out, index=close.index).clip(-forecasts.CAP, forecasts.CAP)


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

    def forecast(self, close: pd.Series, days: int, carry: pd.Series | None = None,
                 calls: pd.Series | None = None) -> pd.Series:
        """This variation's forecast at every bar of `close`; the value at t reads bars 0..t only."""
        if self.function == "ewmac":
            return forecasts.ewmac(close, self.params["fast"])
        if self.function == "breakout":
            return forecasts.breakout_forecast(close, self.params["window"])
        if self.function == "meanrev":
            return meanrev_forecast(close, self.params["eq"], self.params["scalar"])
        if self.function == "calls":
            return calls_forecast(close, calls, self.params["hold"], self.params["scalar"])
        if self.function == "constant":
            return pd.Series(float(self.params["scalar"]), index=close.index)
        return carry_forecast(close, carry, days, self.params.get("scalar", CARRY_SCALAR))


FUNCTIONS = {"ewmac": {"fast"}, "breakout": {"window"}, "carry": {"scalar"}, "meanrev": {"eq", "scalar"},
             "calls": {"hold", "scalar"}, "constant": {"scalar"}}


@dataclass(frozen=True)
class RuleSet:
    rules: dict[str, Rule]
    corr: dict[frozenset, float]

    @property
    def weights(self) -> dict[str, float]:
        return {n: r.weight for n, r in self.rules.items()}

    def reweighted(self, weights: dict[str, float]) -> "RuleSet":
        """This rule set with `weights` in place of every rule's own (a rule left out gets 0), checked as load_rules checks
        the file: known rules, weights summing to 1, a correlation for each weighted pair."""
        unknown = sorted(set(weights) - set(self.rules))
        if unknown or any(w < 0 for w in weights.values()):
            raise ValueError(f"weights {weights}: unknown rules {unknown} or a negative weight")
        rules = {n: dataclasses.replace(r, weight=float(weights.get(n, 0.0))) for n, r in self.rules.items()}
        return checked(rules, self.corr)

    def correlation(self, names: list[str]) -> np.ndarray:
        """The forecast correlation matrix of `names`, in that order."""
        return np.array([[1.0 if a == b else self.corr[frozenset((a, b))] for b in names] for a in names])

    def frame(self, close: pd.Series, days: int, carry: pd.Series | None = None,
              calls: pd.Series | None = None) -> pd.DataFrame:
        """Every rule's forecast series, one column per rule."""
        return pd.DataFrame({n: r.forecast(close, days, carry, calls) for n, r in self.rules.items()}, index=close.index)


def checked(rules: dict[str, Rule], corr: dict[frozenset, float]) -> RuleSet:
    """The rule set once its weights sum to 1 and every weighted pair has a correlation."""
    if not np.isclose(sum(r.weight for r in rules.values()), 1.0):
        raise ValueError("rule weights must sum to 1")
    weighted = [n for n, r in rules.items() if r.weight > 0]
    missing = [f"{a} {b}" for i, a in enumerate(weighted) for b in weighted[i + 1:] if frozenset((a, b)) not in corr]
    if missing:
        raise ValueError(f"weighted rules with no correlation: {missing}")
    return RuleSet(rules, corr)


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
        if fn in ("meanrev", "calls", "constant") and set(params) != FUNCTIONS[fn]:
            raise ValueError(f"{name}: {fn} needs both {' and '.join(sorted(FUNCTIONS[fn]))}")
        rules[name] = Rule(name, fn, params, weight)
    corr: dict[frozenset, float] = {}
    for pair, c in raw.get("correlation", {}).items():
        a, b = pair.split()
        if a not in rules or b not in rules:
            raise ValueError(f"correlation {pair!r} names an unknown rule")
        corr[frozenset((a, b))] = float(c)
    return checked(rules, corr)
