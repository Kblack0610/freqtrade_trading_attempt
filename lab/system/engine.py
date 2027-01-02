"""The engine: rule forecasts in, trades out, by Systematic Trading's chain. Pure functions over numbers and pandas: no
database, no network and nothing about where a price came from (lab/tests/test_system.py fails on such an import).

    combine    Ch8: the weighted mean of the rule forecasts times the FDM, capped at 20
    size       Ch10: capital times the volatility target over the instrument's annual volatility, at forecast 10
    portfolio  Ch11: times forecast / 10, the handcrafted instrument weight and the IDM; gross exposure capped
    buffer     Ch11: trade to the rounded target only when the position is more than 10% of it away

The maths is lab/core/risk.py's (`diversification_multiplier`, `subsystem_corr`, `position_value`, `inertia`), called
and never edited: SystemD's walk-forward folds are keyed on those functions' hashes. A short is the long position of
the forecast's size, signed.
"""

import math
from collections.abc import Mapping
from dataclasses import dataclass, field

import pandas as pd

from lab.core import risk
from lab.forecasts import CAP
from lab.system.instruments import Registry, big_enough, cheap_enough
from lab.system.rules import RuleSet


@dataclass(frozen=True)
class Book:
    capital: float | None
    vol_target: float
    buffer: float
    exposure_cap: float
    max_std_cost: float
    min_blocks: float


def _ok(x: float | None) -> bool:
    return x is not None and math.isfinite(x) and x > 0


def instrument_vol(close: pd.Series, days: int) -> pd.Series:
    """Ch10: the price volatility of each bar, a fraction of price, annualised by the instrument's trading days a year
    (252 for an ETF, 365 for a coin; risk.YEAR's 365 would overstate an ETF's by about 20%)."""
    return risk.price_vol(close) * math.sqrt(days)


def combine(forecasts: Mapping[str, float], weights: Mapping[str, float], fdm: float) -> float:
    """Ch8: sum of weight times forecast over `weights`, times the forecast diversification multiplier, capped at 20."""
    raw = sum(w * forecasts[n] for n, w in weights.items()) * fdm
    return max(-CAP, min(CAP, raw))


def combined_forecast(forecasts: Mapping[str, float], rules: RuleSet) -> tuple[float | None, float | None, dict[str, float]]:
    """The combined forecast over the weighted rules that have a value, their weights renormalised to 1 and the FDM
    computed for that set from rules.toml's correlations (App D). (forecast, FDM, weights used); None with no value."""
    names = [n for n, w in rules.weights.items() if w > 0 and math.isfinite(forecasts.get(n, math.nan))]
    if not names:
        return None, None, {}
    total = sum(rules.weights[n] for n in names)
    used = {n: rules.weights[n] / total for n in names}
    fdm = risk.diversification_multiplier(list(used.values()), rules.correlation(names))
    return combine(forecasts, used, fdm), fdm, used


def cash_at_ten(capital: float, vol_target: float, annual_vol: float) -> float:
    """Ch10: the volatility scalar's cash, the position at forecast 10 before weight and IDM."""
    return capital * vol_target / annual_vol


def position(capital: float, vol_target: float, forecast: float, annual_vol: float, weight: float, idm: float,
             can_short: bool = True) -> float:
    """Ch10 and Ch11: risk.position_value of the forecast's size, signed; 0 for a short that may not be held."""
    if forecast < 0 and not can_short:
        return 0.0
    value = risk.position_value(capital, vol_target, abs(forecast), annual_vol, weight, idm)
    return value if forecast >= 0 else -value


def idm(weights: Mapping[str, float], price_corr: pd.DataFrame | None) -> float:
    """Ch11: the instrument diversification multiplier of the weights, from instrument return correlations times 0.7
    (App C's rule of thumb for subsystems). A missing correlation counts as 1, so no data never adds leverage; with
    one instrument or no correlations it is 1."""
    names = list(weights)
    if len(names) < 2 or price_corr is None:
        return 1.0
    c = price_corr.reindex(index=names, columns=names).fillna(1.0).to_numpy(dtype=float)
    return risk.diversification_multiplier([weights[n] for n in names], risk.subsystem_corr(c))


def exposure_scale(values: Mapping[str, float], capital: float, cap: float) -> float:
    """The factor, at most 1, that brings the gross position value to `cap` times capital (books.toml exposure_cap)."""
    gross = sum(abs(v) for v in values.values())
    return 1.0 if gross <= cap * capital else cap * capital / gross


def rounded(value: float, price: float, block: float) -> float:
    """A cash position as units of the instrument, rounded to whole venue blocks."""
    return round(value / price / block) * block


def buffered_trade(held: float, target: float, buffer: float) -> float:
    """Ch11 position inertia: the trade to `target` when `held` is more than `buffer` of it away, else 0. A flat
    target or a change of side always trades."""
    if target == 0 or held * target < 0:
        return target - held
    return target - held if risk.inertia(abs(held), abs(target), buffer) else 0.0


def order_units(value, scale: float, price, inst, held: float, buffer: float) -> tuple:
    """Round a target, apply inertia, then enforce the venue's order minimums."""
    if value is None:
        return None, 0.0, ""
    target = rounded(value * scale, price, inst.block)
    trade = buffered_trade(held, target, buffer)
    if trade and (abs(trade * price) < inst.min_order or abs(trade) < inst.min_qty):
        return target, 0.0, "below minimum order"
    return target, trade, ""


@dataclass(frozen=True)
class Inputs:
    """One instrument's day: its price (None when missing or stale), its annual volatility, each rule's forecast, and
    the annual volatility the cost filter reads (a long average, so the filter does not flip daily; `vol` when None)."""
    price: float | None
    vol: float | None
    forecasts: Mapping[str, float]
    cost_vol: float | None = None


@dataclass(frozen=True)
class Line:
    """One instrument's whole chain, every number the page shows. Positions are in units of the instrument."""
    name: str
    price: float | None
    forecasts: dict[str, float]
    rule_weights: dict[str, float]
    fdm: float | None
    combined: float | None
    vol: float | None
    cash_at_ten: float | None
    weight: float
    target_value: float | None
    target: float | None
    held: float
    trade: float
    action: str
    reason: str = ""


@dataclass(frozen=True)
class Rebalance:
    lines: list[Line]
    weights: dict[str, float]
    idm: float
    scale: float
    excluded: dict[str, str] = field(default_factory=dict)


def rebalance(book: Book, registry: Registry, rules: RuleSet, inputs: Mapping[str, Inputs],
              held: Mapping[str, float], price_corr: pd.DataFrame | None = None) -> Rebalance:
    """One day of the book: filter, weight, size, cap and buffer every instrument of the registry.

    An instrument with no volatility yet or too expensive to trade (Ch12) is out of the weights; one whose forecast-20
    position is under book.min_blocks blocks is dropped and the weights redone until none is (dropping one only raises
    the others). A missing price keeps its weight but trades nothing that day; so does a missing forecast. An excluded
    instrument trades to flat, and so does one of registry.closing, which has a line only when it has inputs."""
    if book.capital is None:
        raise ValueError("opening capital is unresolved")
    leaving = {n: i for n, i in registry.closing.items() if n in inputs}
    insts = {**registry.instruments, **leaving}
    excluded = {n: "off the account's list" for n in leaving}
    for n, inst in registry.instruments.items():
        x = inputs.get(n)
        if x is None or not _ok(x.vol):
            excluded[n] = "no volatility"
        elif not cheap_enough(inst, x.cost_vol if _ok(x.cost_vol) else x.vol, book.max_std_cost):
            excluded[n] = "too expensive"
    eligible = [n for n in insts if n not in excluded]
    while True:
        weights = registry.weights(eligible)
        m = idm(weights, price_corr)
        small = [n for n in eligible if _ok(inputs[n].price) and not big_enough(
            insts[n], position(book.capital, book.vol_target, CAP, inputs[n].vol, weights[n], m), inputs[n].price,
            book.min_blocks)]
        if not small:
            break
        excluded.update({n: "too small" for n in small})
        eligible = [n for n in eligible if n not in small]

    rows = {}
    for n, inst in insts.items():
        x = inputs.get(n, Inputs(None, None, {}))
        fc, fdm, used = combined_forecast(x.forecasts, rules)
        reason = excluded.get(n, "")
        value = None
        if not _ok(x.price):
            reason = reason or "no price"
        elif n in excluded:
            value = 0.0
        elif fc is None:
            reason = "no forecast"
        else:
            value = position(book.capital, book.vol_target, fc, x.vol, weights[n], m, inst.can_short)
        rows[n] = (x, fc, fdm, used, reason, value)

    scale = exposure_scale({n: r[5] for n, r in rows.items() if r[5] is not None}, book.capital, book.exposure_cap)
    lines = []
    for n, (x, fc, fdm, used, reason, value) in rows.items():
        h = float(held.get(n, 0.0))
        target, t, minimum = order_units(value, scale, x.price, insts[n], h, book.buffer)
        reason = minimum or reason
        action = "buy" if t > 0 else "sell" if t < 0 else "hold"
        if target is not None and not t and not reason:
            reason = "inside buffer" if h != target else ""
        lines.append(Line(n, x.price, dict(x.forecasts), used, fdm, fc, x.vol,
                          cash_at_ten(book.capital, book.vol_target, x.vol) if _ok(x.vol) else None,
                          weights.get(n, 0.0), value, target, h, t, action, reason))
    return Rebalance(lines, weights, m, scale, excluded)
