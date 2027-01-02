"""The instrument registry (instruments.toml), its handcrafted weights and the two filters that keep an instrument out
of the book: too expensive to trade (Ch6, Ch12) or too small to hold (Ch12). Knows nothing about rules or venues'
APIs; pure apart from reading the TOML file.
"""

import math
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from lab.core import risk

REGISTRY = Path(__file__).resolve().parent / "instruments.toml"
CLASSES = {"etf", "crypto"}
DAYS = {252, 365}


@dataclass(frozen=True)
class Instrument:
    name: str
    asset_class: str
    group: str
    venue: str
    symbol: str
    days: int
    can_short: bool
    cost_bps: float
    block: float
    borrow: float = 0.0
    funding_assumed: float | None = None
    underlying: str = ""
    min_order: float = 0.0
    sell_bps: float = 0.0
    min_qty: float = 0.0
    market: str = "swap"

    @property
    def is_swap(self) -> bool:
        return self.asset_class == "crypto" and self.market == "swap"

    @property
    def round_trip(self) -> float:
        """The cost of buying and selling, as a fraction of the notional."""
        return (2 * self.cost_bps + self.sell_bps) / 1e4


@dataclass(frozen=True)
class Registry:
    """What a book may hold, and `closing`: what it may only sell out of, should it still hold any (books.holdable)."""
    instruments: dict[str, Instrument]
    groups: dict[str, float]
    closing: dict[str, Instrument] = field(default_factory=dict)

    @property
    def known(self) -> dict[str, Instrument]:
        return {**self.instruments, **self.closing}

    def weights(self, names: Iterable[str]) -> dict[str, float]:
        """Handcrafted instrument weights over `names` (Ch4 Table 8, Ch11): each group holding one of them gets its
        relative share of 1, split equally between its members. Summing to 1; empty for no names."""
        members: dict[str, list[str]] = {}
        for n in names:
            members.setdefault(self.instruments[n].group, []).append(n)
        total = sum(self.groups[g] for g in members)
        return {n: self.groups[g] / total / len(ns) for g, ns in members.items() for n in ns}


def load_registry(path: Path = REGISTRY) -> Registry:
    """The registry, checked: known class and days, a group with a weight, a positive block, a borrow rate for an ETF
    and a funding rate only for swaps, unique venue symbols."""
    raw = tomllib.loads(path.read_text())
    if set(raw) != {"groups", "instrument"}:
        raise ValueError(f"{path.name}: only groups and instrument tables are allowed")
    groups = {g: float(w) for g, w in raw["groups"].items()}
    out: dict[str, Instrument] = {}
    for name, r in raw["instrument"].items():
        if not isinstance(r, dict):
            raise ValueError(f"{name}: expected an instrument table")
        allowed = {"class", "group", "venue", "symbol", "days", "short", "cost_bps", "block", "borrow",
                   "funding_assumed", "underlying", "min_order", "min_qty", "market"}
        required = {"class", "group", "venue", "symbol", "days", "short", "cost_bps", "block"}
        if not required <= set(r):
            raise ValueError(f"{name}: missing keys {sorted(required - set(r))}")
        if set(r) - allowed:
            raise ValueError(f"{name}: unknown keys {sorted(set(r) - allowed)}")
        if not isinstance(r["short"], bool):
            raise ValueError(f"{name}: short must be true or false")
        try:
            inst = Instrument(name, r["class"], r["group"], r["venue"], r["symbol"], int(r["days"]), r["short"],
                              float(r["cost_bps"]), float(r["block"]), borrow=float(r.get("borrow", 0.0)),
                              funding_assumed=None if "funding_assumed" not in r else float(r["funding_assumed"]),
                              underlying=r.get("underlying", name), min_order=float(r.get("min_order", 0)),
                              min_qty=float(r.get("min_qty", 0)),
                              market=r.get("market", "swap" if r["class"] == "crypto" else "cash"))
        except (TypeError, ValueError) as e:
            raise ValueError(f"{name}: invalid instrument value") from e
        if not all(isinstance(v, str) and v for v in (inst.underlying, inst.venue, inst.symbol)):
            raise ValueError(f"{name}: underlying, venue and symbol must be nonempty names")
        if inst.asset_class not in CLASSES or inst.days not in DAYS:
            raise ValueError(f"{name}: class {inst.asset_class} or days {inst.days} unknown")
        if groups.get(inst.group, 0) <= 0:
            raise ValueError(f"{name}: group {inst.group} has no weight in [groups]")
        numbers = (inst.block, inst.cost_bps, inst.borrow, inst.min_order, inst.min_qty)
        if any(not math.isfinite(v) or v < 0 for v in numbers) or inst.block == 0:
            raise ValueError(f"{name}: block must be positive and cost_bps not negative")
        valid_market = inst.market == "cash" if inst.asset_class == "etf" else inst.market in {"spot", "swap"}
        if not valid_market or inst.is_swap != (inst.funding_assumed is not None) \
                or (inst.funding_assumed is not None and not math.isfinite(inst.funding_assumed)) \
                or (inst.asset_class == "crypto" and inst.borrow):
            raise ValueError(f"{name}: borrow is an ETF's and not negative, funding_assumed only for a swap")
        out[name] = inst
    symbols = [(i.venue, i.symbol) for i in out.values()]
    if len(set(symbols)) != len(symbols):
        raise ValueError("a venue symbol appears twice")
    unused = set(groups) - {i.group for i in out.values()}
    if unused:
        raise ValueError(f"groups with no instrument: {sorted(unused)}")
    return Registry(out, groups)


def std_cost(inst: Instrument, annual_vol: float | None) -> float | None:
    """Ch12: one round trip's cost in Sharpe units, its cost over the instrument's annual volatility."""
    return risk.standardised_cost(inst.round_trip, annual_vol)


def cheap_enough(inst: Instrument, annual_vol: float | None, limit: float) -> bool:
    """Ch6 and Ch12: tradable only while a round trip costs at most `limit` Sharpe units (books.toml max_std_cost)."""
    cost = std_cost(inst, annual_vol)
    return cost is not None and cost <= limit


def big_enough(inst: Instrument, max_value: float, price: float, min_blocks: float) -> bool:
    """Ch12: the position at forecast 20 (`max_value`, cash) holds at least `min_blocks` of the venue's smallest fill."""
    if not price or not math.isfinite(price) or price <= 0:
        return False
    return abs(max_value) / price >= min_blocks * inst.block
