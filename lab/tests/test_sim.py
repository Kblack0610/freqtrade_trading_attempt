"""lab/system/sim.py: the one daily step. Fills at the next close, costs, funding and borrow charged, no look-ahead, and a
run that stops and resumes equal to one that does not."""

import dataclasses
import datetime as dt
import math

import numpy as np
import pandas as pd
import pytest

from lab.system import engine, sim
from lab.system.instruments import Instrument, Registry
from lab.system.rules import RuleSet, load_rules

UTC = dt.timezone.utc
END = dt.date(2026, 4, 30)
SPY = Instrument("SPY", "etf", "equity", "alpaca", "SPY", 252, True, 2, 0.001, borrow=0.0365)
BTC = Instrument("BTC", "crypto", "crypto", "okx", "BTC/USDT:USDT", 365, True, 6, 0.0001, funding_assumed=0.365)
ETH = Instrument("ETH", "crypto", "crypto", "okx", "ETH/USDT:USDT", 365, True, 6, 0.01, funding_assumed=0.365)
REG = Registry({"SPY": SPY, "BTC": BTC, "ETH": ETH}, {"equity": 1.0, "crypto": 1.0})
BOOK = engine.Book(capital=10_000.0, vol_target=0.20, buffer=0.10, exposure_cap=1.0, max_std_cost=0.05, min_blocks=4)
RULES = load_rules()


def walk(seed: int, n: int, start: float, drift=0.001, vol=0.02) -> np.ndarray:
    return start * np.exp(np.cumsum(np.random.default_rng(seed).normal(drift, vol, n)))


def market(n=500, okx=None, kucoin=None, end=END) -> sim.Market:
    """SPY on weekdays only, BTC and ETH every day, each with the close's final_at of its calendar."""
    cal = pd.date_range(end=end, periods=n, freq="D")
    closes, final = {}, {}
    for name, seed, start in (("BTC", 1, 100.0), ("ETH", 2, 50.0), ("SPY", 3, 400.0)):
        s = pd.Series(walk(seed, n, start), index=cal)
        if name == "SPY":
            s = s[s.index.day_of_week < 5]
        closes[name] = s
        final[name] = pd.Series([t + pd.Timedelta(hours=21 if name == "SPY" else 24) for t in s.index], index=s.index)
        final[name] = final[name].dt.tz_localize(UTC)
    return sim.Market(closes, final, okx or {}, kucoin or {})


def run(mkt, days, state=None):
    prep = sim.prepare(REG, RULES, mkt)
    return sim.simulate(BOOK, REG, RULES, prep, state or sim.State(BOOK.capital), days, mkt.final)


def span(mkt, back, last=None):
    end = last or mkt.last_day()
    return [end - dt.timedelta(days=i) for i in range(back - 1, -1, -1)]


# One engine call, stopped and resumed

def test_a_run_that_stops_and_resumes_equals_one_that_does_not():
    m = market()
    days = span(m, 120)
    whole = run(m, days)
    first = run(m, days[:50])
    rest = run(m, days[50:], first.state)
    assert first.positions + rest.positions == whole.positions
    assert first.fills + rest.fills == whole.fills
    assert first.daily + rest.daily == whole.daily
    assert rest.state == whole.state


def test_the_daily_pass_repeated_each_day_gives_the_replays_targets():
    """Paper runs one new day at a time on a market that grows; the replay runs them all at once on the final market."""
    full = market()
    days = span(full, 40)
    state, paper = sim.State(BOOK.capital), []
    for d in days:
        known = full.before(d + dt.timedelta(days=1))
        paper += run(known, [d], state).positions
        state = run(known, [d], state).state
    assert paper == run(full, days).positions


def test_a_rule_at_weight_0_is_calculated_and_moves_no_position():
    """meanrev16 (weight 0): with it and without it the book holds, fills and earns the same; its forecast is stored."""
    m = market()
    days = span(m, 60)
    without = RuleSet({n: r for n, r in RULES.rules.items() if n != "meanrev16"}, RULES.corr)
    assert RULES.weights["meanrev16"] == 0.0
    a = run(m, days)
    prep = sim.prepare(REG, without, m)
    b = sim.simulate(BOOK, REG, without, prep, sim.State(BOOK.capital), days, m.final)
    assert (a.positions, a.fills, a.daily) == (b.positions, b.fills, b.daily)
    stored = [f for f in a.forecasts if f[2] == "meanrev16"]
    assert stored and all(f[4] == 0.0 for f in stored) and any(math.isfinite(f[3]) for f in stored)


# No look-ahead

def decisions(result):
    return [(r[0], r[1], r[9], r[11]) for r in result.positions]


def test_a_decision_reads_no_price_after_its_day():
    full = market()
    cut = full.last_day() - dt.timedelta(days=30)
    days = span(full, 60, cut)
    assert decisions(run(full.before(cut + dt.timedelta(days=1)), days)) == decisions(run(full, days))


def test_the_look_ahead_test_fails_on_prices_shifted_a_day_forward(monkeypatch):
    """The control: let every rule forecast read tomorrow's close and the cut-short run no longer agrees."""
    leaky = RuleSet.frame

    def frame(self, close, days, carry=None, calls=None):
        return leaky(self, close, days, carry, calls).shift(-1)
    monkeypatch.setattr(RuleSet, "frame", frame)
    full = market()
    cut = full.last_day() - dt.timedelta(days=30)
    days = span(full, 60, cut)
    assert decisions(run(full.before(cut + dt.timedelta(days=1)), days)) != decisions(run(full, days))


# Calls

def with_calls(m: sim.Market, *calls) -> sim.Market:
    at = pd.DatetimeIndex([d for d, _ in calls])
    return sim.Market(m.closes, m.final, m.funding, m.funding_alt, {"SPY": pd.Series([s for _, s in calls], index=at)})


def test_calls_at_weight_0_are_stored_and_move_no_position():
    m = market()
    days = span(m, 60)
    a, b = run(with_calls(m, (pd.Timestamp("2026-03-20"), -1.0)), days), run(m, days)
    assert (a.positions, a.fills, a.daily, a.state) == (b.positions, b.fills, b.daily, b.state)
    stored = [f for f in a.forecasts if f[2] == "calls20"]
    assert stored and {(f[1], f[3], f[4]) for f in stored} == {("SPY", -10.0, 0.0)}
    # and a book whose rules.toml never had the rule is the same book
    without = RuleSet({n: r for n, r in RULES.rules.items() if n != "calls20"}, RULES.corr)
    c = sim.simulate(BOOK, REG, without, sim.prepare(REG, without, m), sim.State(BOOK.capital), days, m.final)
    assert (a.positions, a.fills, a.daily) == (c.positions, c.fills, c.daily)


def test_calls_given_the_weight_do_move_the_book():
    """The control: the same calls at weight 1 change the positions, so the test above is not of a rule nothing reads."""
    only = RuleSet({"c": dataclasses.replace(RULES.rules["calls20"], weight=1.0)}, {})
    m = with_calls(market(), (pd.Timestamp("2026-03-20"), -1.0))
    days = span(m, 60)
    res = sim.simulate(BOOK, REG, only, sim.prepare(REG, only, m), sim.State(BOOK.capital), days, m.final)
    assert min(r[10] for r in res.positions if r[1] == "SPY") < 0


def test_a_held_call_covers_a_weekend_and_an_expired_one_is_not_carried():
    m = with_calls(market(), (pd.Timestamp("2026-03-20"), 1.0))   # a Friday: 20 sessions to Thursday 2026-04-16
    prep = sim.prepare(REG, RULES, m)
    f = pd.Series(prep.forecasts["calls20"][:, prep.names.index("SPY")], index=prep.calendar).dropna()
    assert (f.index[0], f.index[-1], len(f)) == (pd.Timestamp("2026-03-20"), pd.Timestamp("2026-04-16"), 28)


def test_a_call_entering_after_the_day_is_not_read():
    m = with_calls(market(), (pd.Timestamp(END), -1.0))
    day = END - dt.timedelta(days=1)
    assert not [f for f in run(m, [day]).forecasts if f[2] == "calls20"]
    assert [f for f in run(m, [END]).forecasts if f[2] == "calls20"]
    assert m.before(END).calls["SPY"].empty


# Fills

def test_an_order_fills_at_the_next_close_and_never_the_one_it_read():
    m = market()
    res = run(m, span(m, 200))
    assert res.fills
    for decided, name, qty, price, cost, at in res.fills:
        later = m.closes[name][m.closes[name].index > pd.Timestamp(decided)]
        read = m.closes[name][pd.Timestamp(decided)]
        assert price == later.iloc[0]
        assert price != read
        assert at == m.final[name][later.index[0]]
        assert cost == pytest.approx(abs(qty) * price * {"SPY": 2, "BTC": 6, "ETH": 6}[name] / 1e4)


def test_an_etf_order_decided_on_friday_waits_for_monday_and_a_weekend_trades_nothing():
    m = market()
    res = run(m, span(m, 200))
    saturdays = {r[0] for r in res.positions if r[0].weekday() == 5}
    assert saturdays
    for r in res.positions:
        if r[1] == "SPY" and r[0].weekday() >= 5:
            assert r[2] is None and r[11] == 0.0  # no price: the day's trade is none
    fridays = [f for f in res.fills if f[1] == "SPY" and f[0].weekday() == 4]
    assert fridays
    monday = pd.Timestamp(fridays[0][0]) + pd.Timedelta(days=3)
    assert fridays[0][3] == m.closes["SPY"][monday]


def test_a_coin_whose_closes_stop_trades_nothing_and_its_order_waits():
    """A stale price (the exporter's TraderSystemPriceStale): the days after the coin's last stored close it holds, its
    order decided before does not fill, and the other instruments trade on."""
    m = market()
    stop = pd.Timestamp(END) - pd.Timedelta(days=5)
    cut = {n: s[s.index <= stop] if n == "ETH" else s for n, s in m.closes.items()}
    m = sim.Market(cut, {n: m.final[n][m.final[n].index <= stop] if n == "ETH" else m.final[n] for n in m.final})
    res = run(m, span(m, 200))
    late = [r for r in res.positions if r[1] == "ETH" and pd.Timestamp(r[0]) > stop]
    assert len(late) == 5
    for r in late:
        assert r[2] is None and r[11] == 0.0 and r[12] == "hold" and r[13] == "no price"
    assert not [f for f in res.fills if f[1] == "ETH" and f[5] > m.final["ETH"].iloc[-1]]
    assert all(r[2] is not None for r in res.positions if r[1] == "BTC" and pd.Timestamp(r[0]) > stop)


def test_the_day_after_a_fill_holds_what_filled():
    m = market()
    res = run(m, span(m, 200))
    held = {}
    for (day, n, _, _, _, _, _, _, _, _, h, _, _, _) in res.positions:
        held.setdefault(n, {})[day] = h
    for decided, n, qty, *_ in res.fills[:20]:
        after = decided + dt.timedelta(days=1)
        if n != "SPY":
            assert held[n][after] == pytest.approx(held[n][decided] + qty)


# An instrument taken off the account's list

NO_ETH = Registry({"SPY": SPY, "BTC": BTC}, REG.groups, {"ETH": ETH})


def leave(mkt, days, state, reg=NO_ETH):
    return sim.simulate(BOOK, reg, RULES, sim.prepare(reg, RULES, mkt), state, days, mkt.final)


def test_a_held_instrument_off_the_list_is_sold_to_zero_charged_and_dropped():
    m = market()
    days = span(m, 5)
    res = leave(m, days, sim.State(10_000.0, {"ETH": 3.0}))
    lines = [r for r in res.positions if r[1] == "ETH"]
    assert [(r[0], r[10], r[11], r[12], r[13]) for r in lines] == [
        (days[0], 3.0, -3.0, "sell", "off the account's list"), (days[1], 0.0, 0.0, "hold", "off the account's list")]
    (decided, _, qty, price, cost, _), = [f for f in res.fills if f[1] == "ETH"]
    assert (decided, qty, price) == (days[0], -3.0, m.closes["ETH"][pd.Timestamp(days[1])])
    assert cost == pytest.approx(3 * price * 6 / 1e4)
    assert res.daily[1][3] == pytest.approx(sum(f[4] for f in res.fills if f[0] == days[0]))  # in the day's cost
    assert not res.state.held["ETH"] and "ETH" not in res.state.pending
    # its last day still earns its price move and pays its funding
    flat = leave(m, days, sim.State(10_000.0))
    px = m.closes["ETH"]
    moved = 3 * (price - px[pd.Timestamp(days[0]) - pd.Timedelta(days=1)])
    funding = 3 * 0.001 * (px[pd.Timestamp(days[0]) - pd.Timedelta(days=1)] + px[pd.Timestamp(days[0])])
    assert res.state.equity - flat.state.equity == pytest.approx(moved - funding - cost)
    assert [r for r in res.positions if r[1] != "ETH"] == flat.positions  # and it moves no other position


def test_an_order_for_an_instrument_off_the_list_fills_and_is_then_sold():
    m = market()
    days = span(m, 4)
    res = leave(m, days, sim.State(10_000.0, {}, {"ETH": (days[0] - dt.timedelta(days=1), 2.0)}))
    assert [f[2] for f in res.fills if f[1] == "ETH"] == [2.0, -2.0]
    assert not res.state.held["ETH"]


def test_leaving_one_day_at_a_time_equals_leaving_in_one_run():
    m = market()
    days = span(m, 6)
    start = sim.State(10_000.0, {"ETH": 3.0, "SPY": 2.0})
    whole, state, lines = leave(m, days, start), start, []
    for d in days:
        one = leave(m, [d], state)
        state, lines = one.state, lines + one.positions
    assert (lines, state) == (whole.positions, whole.state)


def test_a_held_instrument_no_registry_knows_is_named():
    with pytest.raises(ValueError, match="ETH.*not in the instrument registry"):
        leave(market(), [END], sim.State(10_000.0, {"ETH": 3.0}), Registry(NO_ETH.instruments, REG.groups))


# What a day charges

def flat_market(rows=5):
    cal = pd.date_range(end=END, periods=rows, freq="D")
    closes = {n: pd.Series([100.0] * rows, index=cal) for n in ("BTC", "ETH", "SPY")}
    final = {n: pd.Series([t + pd.Timedelta(hours=24) for t in cal], index=cal).dt.tz_localize(UTC) for n in closes}
    return sim.Market(closes, final)


def test_funding_borrow_and_price_moves_are_charged_on_the_day_before_value():
    cal = pd.date_range(end=END, periods=3, freq="D")
    m = flat_market(3)
    m.closes["BTC"].iloc[1] = 110.0   # a long of 2 gains 20 on the second day
    m.closes["SPY"].iloc[1] = 90.0    # a short of 5 gains 50
    okx = {"BTC": pd.Series([0.001] * 3, index=cal)}
    m = sim.Market(m.closes, m.final, okx)
    state = sim.State(10_000.0, {"BTC": 2.0, "SPY": -5.0})
    res = run(m, [cal[1].date()], state)
    (_, equity, pnl, cost, funding, _, _, _, borrow) = res.daily[0]
    # funding: a long of 2 at the day before's 100 pays 0.001: -0.2. Borrow: 5 x 100 x 0.0365 / 365 = 0.05 (SPY 100 -> 90).
    assert funding == pytest.approx(-0.2)
    assert borrow == pytest.approx(-0.05)
    assert pnl == pytest.approx(20 + 50 - 0.2 - 0.05 - cost)
    assert equity == pytest.approx(10_000 + pnl)


def test_a_short_etf_pays_borrow_on_a_weekend_that_has_no_close():
    cal = pd.date_range("2026-04-23", "2026-04-27", freq="D")  # Thu to Mon
    closes = pd.Series([100.0, 100.0, np.nan, np.nan, 100.0], index=cal).dropna()
    m = flat_market(5)
    m = sim.Market({**m.closes, "SPY": closes}, {**m.final, "SPY": m.final["SPY"].reindex(closes.index)})
    res = run(m, [dt.date(2026, 4, 25), dt.date(2026, 4, 26)], sim.State(10_000.0, {"SPY": -5.0}))
    assert [round(d[8], 6) for d in res.daily] == [round(-5 * 100 * 0.0365 / 365, 6)] * 2


def test_funding_is_okx_then_kucoin_then_the_assumed_rate_and_the_share_says_so():
    cal = pd.date_range(end=END, periods=6, freq="D")
    m = flat_market(6)
    okx = {"BTC": pd.Series([0.001, 0.001, np.nan, np.nan, np.nan, np.nan], index=cal)}
    alt = {"BTC": pd.Series([0.5, 0.5, 0.002, 0.002, np.nan, np.nan], index=cal)}
    mkt = sim.Market(m.closes, m.final, okx, alt)
    prep = sim.prepare(REG, RULES, mkt)
    j = prep.names.index("BTC")
    assert list(prep.source[:, j]) == ["okx", "okx", "kucoin", "kucoin", "assumed", "assumed"]
    assert list(prep.rate[:, j]) == pytest.approx([0.001, 0.001, 0.002, 0.002, 0.001, 0.001])  # 0.365 / 365
    res = run(mkt, [d.date() for d in cal])
    assert res.funding_share()["okx"] == pytest.approx(2 / 12)  # BTC: 2 okx, 2 kucoin, 2 assumed; ETH: 6 assumed
    assert sum(res.funding_days.values()) == 12  # two coins, six days each


def test_a_held_swap_day_with_no_rate_fails():
    m = flat_market()
    prep = sim.prepare(REG, RULES, m)
    prep.rate[2, prep.names.index("BTC")] = math.nan
    day = prep.calendar[2].date()
    with pytest.raises(sim.MissingFunding):
        sim.simulate(BOOK, REG, RULES, prep, sim.State(10_000.0, {"BTC": 1.0}), [day], m.final)
    # The same day with nothing held is not a failure.
    sim.simulate(BOOK, REG, RULES, prep, sim.State(10_000.0), [day], m.final)


def test_a_coin_with_no_history_yet_is_not_a_funding_day():
    cal = pd.date_range(end=END, periods=4, freq="D")
    m = flat_market(4)
    late = pd.Series([100.0, 100.0], index=cal[2:])
    mkt = sim.Market({**m.closes, "ETH": late}, {**m.final, "ETH": m.final["ETH"][cal[2:]]})
    res = run(mkt, [d.date() for d in cal])
    assert sum(res.funding_days.values()) == 4 + 2
