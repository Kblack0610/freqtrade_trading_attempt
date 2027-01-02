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


def run(mkt, days, state=None, book="t"):
    prep = sim.prepare(REG, RULES, mkt)
    return sim.simulate(book, BOOK, REG, RULES, prep, state or sim.State(BOOK.capital), days, mkt.final)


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
    b = sim.simulate("t", BOOK, REG, without, prep, sim.State(BOOK.capital), days, m.final)
    assert (a.positions, a.fills, a.daily) == (b.positions, b.fills, b.daily)
    stored = [f for f in a.forecasts if f[3] == "meanrev16"]
    assert stored and all(f[5] == 0.0 for f in stored) and any(math.isfinite(f[4]) for f in stored)


# No look-ahead

def decisions(result):
    return [(r[1], r[2], r[10], r[12]) for r in result.positions]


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
    stored = [f for f in a.forecasts if f[3] == "calls20"]
    assert stored and {(f[2], f[4], f[5]) for f in stored} == {("SPY", -10.0, 0.0)}
    # and a book whose rules.toml never had the rule is the same book
    without = RuleSet({n: r for n, r in RULES.rules.items() if n != "calls20"}, RULES.corr)
    c = sim.simulate("t", BOOK, REG, without, sim.prepare(REG, without, m), sim.State(BOOK.capital), days, m.final)
    assert (a.positions, a.fills, a.daily) == (c.positions, c.fills, c.daily)


def test_calls_given_the_weight_do_move_the_book():
    """The control: the same calls at weight 1 change the positions, so the test above is not of a rule nothing reads."""
    only = RuleSet({"c": dataclasses.replace(RULES.rules["calls20"], weight=1.0)}, {})
    m = with_calls(market(), (pd.Timestamp("2026-03-20"), -1.0))
    days = span(m, 60)
    res = sim.simulate("t", BOOK, REG, only, sim.prepare(REG, only, m), sim.State(BOOK.capital), days, m.final)
    assert min(r[11] for r in res.positions if r[2] == "SPY") < 0


def test_a_held_call_covers_a_weekend_and_an_expired_one_is_not_carried():
    m = with_calls(market(), (pd.Timestamp("2026-03-20"), 1.0))   # a Friday: 20 sessions to Thursday 2026-04-16
    prep = sim.prepare(REG, RULES, m)
    f = pd.Series(prep.forecasts["calls20"][:, prep.names.index("SPY")], index=prep.calendar).dropna()
    assert (f.index[0], f.index[-1], len(f)) == (pd.Timestamp("2026-03-20"), pd.Timestamp("2026-04-16"), 28)


def test_a_call_entering_after_the_day_is_not_read():
    m = with_calls(market(), (pd.Timestamp(END), -1.0))
    day = END - dt.timedelta(days=1)
    assert not [f for f in run(m, [day]).forecasts if f[3] == "calls20"]
    assert [f for f in run(m, [END]).forecasts if f[3] == "calls20"]
    assert m.before(END).calls["SPY"].empty


# Fills

def test_an_order_fills_at_the_next_close_and_never_the_one_it_read():
    m = market()
    res = run(m, span(m, 200))
    assert res.fills
    for _, decided, name, qty, price, cost, at in res.fills:
        later = m.closes[name][m.closes[name].index > pd.Timestamp(decided)]
        read = m.closes[name][pd.Timestamp(decided)]
        assert price == later.iloc[0]
        assert price != read
        assert at == m.final[name][later.index[0]]
        assert cost == pytest.approx(abs(qty) * price * {"SPY": 2, "BTC": 6, "ETH": 6}[name] / 1e4)


def test_an_etf_order_decided_on_friday_waits_for_monday_and_a_weekend_trades_nothing():
    m = market()
    res = run(m, span(m, 200))
    saturdays = {r[1] for r in res.positions if r[1].weekday() == 5}
    assert saturdays
    for r in res.positions:
        if r[2] == "SPY" and r[1].weekday() >= 5:
            assert r[3] is None and r[12] == 0.0  # no price: the day's trade is none
    fridays = [f for f in res.fills if f[2] == "SPY" and f[1].weekday() == 4]
    assert fridays
    monday = pd.Timestamp(fridays[0][1]) + pd.Timedelta(days=3)
    assert fridays[0][4] == m.closes["SPY"][monday]


def test_a_coin_whose_closes_stop_trades_nothing_and_its_order_waits():
    """A stale price (the exporter's TraderSystemPriceStale): the days after the coin's last stored close it holds, its
    order decided before does not fill, and the other instruments trade on."""
    m = market()
    stop = pd.Timestamp(END) - pd.Timedelta(days=5)
    cut = {n: s[s.index <= stop] if n == "ETH" else s for n, s in m.closes.items()}
    m = sim.Market(cut, {n: m.final[n][m.final[n].index <= stop] if n == "ETH" else m.final[n] for n in m.final})
    res = run(m, span(m, 200))
    late = [r for r in res.positions if r[2] == "ETH" and pd.Timestamp(r[1]) > stop]
    assert len(late) == 5
    for r in late:
        assert r[3] is None and r[12] == 0.0 and r[13] == "hold" and r[14] == "no price"
    assert not [f for f in res.fills if f[2] == "ETH" and f[6] > m.final["ETH"].iloc[-1]]
    assert all(r[3] is not None for r in res.positions if r[2] == "BTC" and pd.Timestamp(r[1]) > stop)


def test_the_day_after_a_fill_holds_what_filled():
    m = market()
    res = run(m, span(m, 200))
    held = {}
    for (_, day, n, _, _, _, _, _, _, _, _, h, _, _, _) in res.positions:
        held.setdefault(n, {})[day] = h
    for _, decided, n, qty, *_ in res.fills[:20]:
        after = decided + dt.timedelta(days=1)
        if n != "SPY":
            assert held[n][after] == pytest.approx(held[n][decided] + qty)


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
    (_, _, equity, pnl, cost, funding, _, _, _, borrow) = res.daily[0]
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
    assert [round(d[9], 6) for d in res.daily] == [round(-5 * 100 * 0.0365 / 365, 6)] * 2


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
        sim.simulate("t", BOOK, REG, RULES, prep, sim.State(10_000.0, {"BTC": 1.0}), [day], m.final)
    # The same day with nothing held is not a failure.
    sim.simulate("t", BOOK, REG, RULES, prep, sim.State(10_000.0), [day], m.final)


def test_a_coin_with_no_history_yet_is_not_a_funding_day():
    cal = pd.date_range(end=END, periods=4, freq="D")
    m = flat_market(4)
    late = pd.Series([100.0, 100.0], index=cal[2:])
    mkt = sim.Market({**m.closes, "ETH": late}, {**m.final, "ETH": m.final["ETH"][cal[2:]]})
    res = run(mkt, [d.date() for d in cal])
    assert sum(res.funding_days.values()) == 4 + 2
