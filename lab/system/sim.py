"""The one daily step the paper pass (run.py) and the replay (backtest.py) both call: stored closes in, the day's
forecasts, positions, fills and result out, through engine.rebalance. Pure over pandas: no database, no network and
nothing about where a price came from (lab/tests/test_system.py fails on such an import).

A day is a calendar day. Its pass reads every close up to and including that day and nothing later, and decides trades
that fill at the instrument's NEXT stored close, never the close the decision read. An ETF has no close on a weekend or
holiday: it trades nothing that day, its order waits for the next session's close and its price, volatility and
forecasts carry over (STALE_DAYS at most) so the other weights do not jump. One day, in this order:

  1. the day's result of what was held: price moves, then funding (a swap's long pays the day's rate), then borrow (a
     short ETF pays its yearly fee every calendar day), each on the value at the day before's mark
  2. the orders decided on an earlier day fill at today's close, charged cost_bps on the notional
  3. the engine decides today's trades from today's inputs, held positions after those fills

Funding is never silently zero: a coin's day takes okx's stored rate, else kucoin's for the same coin, else the
instrument's funding_assumed per year over 365. A held swap day with no rate at all raises MissingFunding.
"""

import datetime as dt
import math
from collections.abc import Mapping
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from lab.core.risk import YEAR  # funding and borrow accrue every calendar day
from lab.system import engine
from lab.system.engine import Book, Inputs
from lab.system.instruments import Registry
from lab.system.rules import RuleSet

STALE_DAYS = 7        # a price's volatility and forecasts carry over a missing day this long, then the instrument is out
CORR_DAYS = 1095      # the instrument return correlations behind the IDM read the last three years
CORR_MIN = 60         # and need this many overlapping returns for a pair, else the pair counts as 1 (no leverage)
CORR_RETURN_DAYS = 7  # returns over a week, so an ETF's missing weekend does not read as no correlation with a coin
CARRY_DAYS = 30       # the carry rule reads the mean daily funding of this many days, annualised
CARRY_MIN = 7
COST_VOL_DAYS = 504   # the cost filter reads the mean volatility of the last two years of an instrument's closes

DAY = dt.timedelta(days=1)
SOURCES = ("okx", "kucoin", "assumed")


class MissingFunding(Exception):
    """A held swap on a day that has no funding rate from any source."""


@dataclass(frozen=True)
class Market:
    """What the database holds, by instrument name: each close on its own calendar (a DatetimeIndex of days), when it
    became final, a coin's funding summed per day from okx and from kucoin, and the event rules' calls (+1 long, -1
    short, one entry per call at the day whose close it enters at)."""
    closes: dict[str, pd.Series]
    final: dict[str, pd.Series]
    funding: dict[str, pd.Series] = field(default_factory=dict)
    funding_alt: dict[str, pd.Series] = field(default_factory=dict)
    calls: dict[str, pd.Series] = field(default_factory=dict)

    def before(self, day: dt.date) -> "Market":
        """The market as it stood the day before `day`: nothing at or after it."""
        cut = pd.Timestamp(day)

        def trim(m):
            return {n: s[s.index < cut] for n, s in m.items()}
        return Market(trim(self.closes), trim(self.final), trim(self.funding), trim(self.funding_alt), trim(self.calls))

    def first_day(self) -> dt.date | None:
        days = [s.index[0] for s in self.closes.values() if len(s)]
        return min(days).date() if days else None

    def last_day(self) -> dt.date | None:
        days = [s.index[-1] for s in self.closes.values() if len(s)]
        return max(days).date() if days else None


@dataclass
class State:
    """The book between two days: positions in units, orders decided and not yet filled (instrument -> the day it was
    decided and the signed quantity), and equity."""
    equity: float
    held: dict[str, float] = field(default_factory=dict)
    pending: dict[str, tuple[dt.date, float]] = field(default_factory=dict)


@dataclass
class Prepared:
    names: list[str]
    rule_names: list[str]
    calendar: pd.DatetimeIndex
    price: np.ndarray      # day x instrument: the close on a day the instrument has one, else NaN
    mark: np.ndarray       # the last close up to the day, however old
    vol: np.ndarray        # annual volatility, carried over STALE_DAYS
    cost_vol: np.ndarray
    forecasts: dict[str, np.ndarray]
    rate: np.ndarray       # a coin's funding rate for each calendar day (NaN for an ETF)
    source: np.ndarray     # which of SOURCES it came from ("" for an ETF)
    ret: pd.DataFrame

    def select(self, names) -> "Prepared":
        """Reuse the night's forecasts for a registry subset; account terms affect sizing and fills only."""
        names = list(names)
        cols = [self.names.index(n) for n in names]
        return Prepared(names, self.rule_names, self.calendar, self.price[:, cols], self.mark[:, cols],
                        self.vol[:, cols], self.cost_vol[:, cols], {r: f[:, cols] for r, f in self.forecasts.items()},
                        self.rate[:, cols], self.source[:, cols], self.ret[names])


@dataclass
class Result:
    forecasts: list[tuple] = field(default_factory=list)
    positions: list[tuple] = field(default_factory=list)
    fills: list[tuple] = field(default_factory=list)
    daily: list[tuple] = field(default_factory=list)
    funding_days: dict[str, int] = field(default_factory=lambda: {s: 0 for s in SOURCES})
    state: State | None = None

    def funding_share(self) -> dict[str, float]:
        """The share of coin-days each funding source covered."""
        total = sum(self.funding_days.values())
        return {s: (n / total if total else 0.0) for s, n in self.funding_days.items()}


def _finite(x) -> bool:
    return x is not None and math.isfinite(x)


def _none(x: float) -> float | None:
    return float(x) if math.isfinite(x) else None


def _carried(series: pd.Series) -> pd.Series:
    return series.ffill(limit=STALE_DAYS)


def prepare(registry: Registry, rules: RuleSet, market: Market) -> Prepared:
    """Every instrument's causal series over the calendar from the first stored close to the last: volatility, rule
    forecasts and funding rate by day. A value at day t reads closes up to t only; the look-ahead test cuts the market
    short and compares (lab/tests/test_sim.py)."""
    first, last = market.first_day(), market.last_day()
    if first is None or last is None:
        raise ValueError("no stored closes")
    cal = pd.date_range(first, last, freq="D")
    names, rule_names = list(registry.instruments), list(rules.rules)
    shape = (len(cal), len(names))
    price, mark, vol, cost_vol = (np.full(shape, np.nan) for _ in range(4))
    fc = {r: np.full(shape, np.nan) for r in rule_names}
    rate, source = np.full(shape, np.nan), np.full(shape, "", dtype=object)
    for j, (n, inst) in enumerate(registry.instruments.items()):
        close = market.closes.get(n)
        if close is None or not len(close):
            continue
        close = close.astype(float)
        price[:, j] = close.reindex(cal).to_numpy()
        mark[:, j] = close.reindex(cal).ffill().to_numpy()
        v = engine.instrument_vol(close, inst.days)
        vol[:, j] = _carried(v.reindex(cal)).to_numpy()
        cost_vol[:, j] = _carried(v.rolling(COST_VOL_DAYS, min_periods=1).mean().reindex(cal)).to_numpy()
        carry = None
        if inst.is_swap:
            day_rate, day_src = _funding(inst.funding_assumed, market.funding.get(n), market.funding_alt.get(n), cal,
                                         close.index[0])
            rate[:, j], source[:, j] = day_rate.to_numpy(), day_src
            carry = -(day_rate.rolling(CARRY_DAYS, min_periods=CARRY_MIN).mean() * YEAR)
        # A day with no close takes the last session's forecast, empty if that is empty: an expired call is not carried.
        table = rules.frame(close, inst.days, carry, market.calls.get(n)).reindex(cal, method="ffill",
                                                                                 tolerance=STALE_DAYS * DAY)
        for r in rule_names:
            fc[r][:, j] = table[r].to_numpy()
    ret = pd.DataFrame(mark, index=cal, columns=names).pct_change(CORR_RETURN_DAYS, fill_method=None)
    return Prepared(names, rule_names, cal, price, mark, vol, cost_vol, fc, rate, source, ret)


def _funding(assumed: float | None, okx: pd.Series | None, alt: pd.Series | None, cal: pd.DatetimeIndex,
             since: pd.Timestamp) -> tuple[pd.Series, np.ndarray]:
    """A coin's daily funding rate over `cal` from `since` on, and the source of each day: okx, else kucoin, else the
    assumed yearly rate over 365. Days before `since` are NaN: the coin does not exist yet."""
    primary = (okx if okx is not None else pd.Series(dtype=float)).reindex(cal)
    fallback = (alt if alt is not None else pd.Series(dtype=float)).reindex(cal)
    guess = (assumed or 0.0) / YEAR
    rate = primary.where(primary.notna(), fallback).where(lambda s: s.notna(), guess)
    src = np.where(primary.notna(), "okx", np.where(fallback.notna(), "kucoin", "assumed")).astype(object)
    gone = cal < since
    return rate.mask(gone), np.where(gone, "", src).astype(object)


def filled_position(inst, held: float, quantity: float) -> float:
    """Retain the account's quantity grid after a fractional long reverses into a whole short."""
    value = held + quantity
    if inst.short_block is None:
        return value
    block = inst.short_block if value < 0 else inst.block
    return round(value / block) * block


def simulate(book: Book, registry: Registry, rules: RuleSet, prep: Prepared, state: State,
             days: list[dt.date], final: Mapping[str, pd.Series]) -> Result:
    """Run `days` in order from `state` through engine.rebalance, one call per day. The days are consecutive calendar
    days of `prep`. Returns the rows of system_forecasts, system_positions, system_fills and system_daily, each without
    its book and run (store.write_result adds them), the funding sources of the coin-days and the state after the last
    day."""
    out = Result()
    st = State(state.equity, dict(state.held), dict(state.pending))
    names = prep.names
    insts = registry.instruments
    for day in days:
        i = prep.calendar.get_loc(pd.Timestamp(day))
        before = prep.mark[i - 1] if i else np.full(len(names), np.nan)
        move = funding = borrow = cost = 0.0
        for j, n in enumerate(names):
            h = st.held.get(n, 0.0)
            if not h:
                continue
            p0, p1 = before[j], prep.mark[i, j]
            if _finite(p0) and _finite(p1):
                move += h * (p1 - p0)
            ref = p0 if _finite(p0) else p1
            if insts[n].is_swap:
                if not _finite(prep.rate[i, j]):
                    raise MissingFunding(f"{n} is held on {day} and has no funding rate")
                funding -= h * ref * prep.rate[i, j]
            elif h < 0:
                borrow -= abs(h) * ref * insts[n].borrow / YEAR
        for j, n in enumerate(names):
            if prep.source[i, j]:
                out.funding_days[prep.source[i, j]] += 1

        for n, (decided, qty) in list(st.pending.items()):
            j = names.index(n)
            px = prep.price[i, j]
            if not _finite(px):
                continue
            fee = abs(qty) * px * (insts[n].cost_bps + (insts[n].sell_bps if qty < 0 else 0.0)) / 1e4
            st.held[n] = filled_position(insts[n], st.held.get(n, 0.0), qty)
            cost += fee
            at = final[n].get(pd.Timestamp(day))
            out.fills.append((decided, n, qty, float(px), fee, at.to_pydatetime()))
            del st.pending[n]

        inputs = {}
        for j, n in enumerate(names):
            inputs[n] = Inputs(_none(prep.price[i, j]), _none(prep.vol[i, j]),
                               {r: float(prep.forecasts[r][i, j]) for r in prep.rule_names}, _none(prep.cost_vol[i, j]))
        corr = prep.ret.iloc[max(0, i + 1 - CORR_DAYS):i + 1].corr(min_periods=CORR_MIN)
        reb = engine.rebalance(book, registry, rules, inputs, st.held, corr)
        for line in reb.lines:
            out.positions.append((day, line.name, line.price, line.combined, line.fdm, line.vol,
                                  line.cash_at_ten, line.weight, line.target_value, line.target, line.held, line.trade,
                                  line.action, line.reason))
            for r, f in line.forecasts.items():
                if math.isfinite(f):
                    out.forecasts.append((day, line.name, r, f, line.rule_weights.get(r, 0.0)))
            if line.trade:
                st.pending[line.name] = (day, line.trade)
        gross = sum(abs(h * prep.mark[i, names.index(n)]) for n, h in st.held.items() if h)
        pnl = move + funding + borrow - cost
        st.equity += pnl
        out.daily.append((day, st.equity, pnl, cost, funding, gross, reb.idm, reb.scale, borrow))
    out.state = st
    return out
