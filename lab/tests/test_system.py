"""lab/system: the engine's chain worked by hand, the registry and rule configs, and the engine's purity.

Every expected number is written out from the formula in its comment, not recomputed by the code under test. The BTC,
GLD and TLT rows are the System page example of the plan (this-still-looks-liek-nifty-sunset, P2).
"""

import ast
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from lab.core import config, risk
from lab.inputs import call_rules
from lab.system import books, engine, instruments, rules
from lab.system.engine import Book, Inputs
from lab.system.instruments import Instrument, Registry
from lab.system.rules import Rule, RuleSet

EWMAC = {"ewmac16_64": 0.42, "ewmac32_128": 0.16, "ewmac64_256": 0.42}


def flat_vol(n=200, daily=0.01):
    """A close whose returns alternate +daily and -daily, so its EWMA volatility is exactly `daily` once warm."""
    return pd.Series(100.0 * np.cumprod([1.0] + [1 + daily * (-1) ** i for i in range(n - 1)]))


# The page example, step by step.

def test_btc_example_holds_inside_the_buffer():
    # 1 rules -> 2 combined: (14 x 0.42 + 11 x 0.16 + 8 x 0.42) x 1.10 = 11.0 x 1.10 = 12.1
    fc = engine.combine({"ewmac16_64": 14.0, "ewmac32_128": 11.0, "ewmac64_256": 8.0}, EWMAC, 1.10)
    assert fc == pytest.approx(12.1)
    # 3 volatility: 10,000 x 20% / 45% = 4,444.44 at forecast 10
    assert engine.cash_at_ten(10_000, 0.20, 0.45) == pytest.approx(4444.444, abs=1e-3)
    # 4 position: 4,444.44 x 12.1 / 10 x 0.05 x 1.50 = 403.33
    value = engine.position(10_000, 0.20, fc, 0.45, 0.05, 1.50)
    assert value == pytest.approx(403.333, abs=1e-3)
    # 5 trade: held 390, gap 13.33, under the buffer of 10% x 403.33 = 40.33 -> hold
    assert engine.buffered_trade(390.0, value, 0.10) == 0.0


def test_gld_example_buys_back_to_target():
    # 10,000 x 0.20 / 0.16 x 9 / 10 x 0.10 x 1.50 = 1,687.50; held 1,400 is 287.50 away, over 168.75 -> buy 287.50
    value = engine.position(10_000, 0.20, 9.0, 0.16, 0.10, 1.50)
    assert value == pytest.approx(1687.5)
    assert engine.buffered_trade(1400.0, value, 0.10) == pytest.approx(287.5)


def test_a_short_is_sized_like_a_long_and_signed():
    # TLT: 10,000 x 0.20 / 0.14 x -6 / 10 x 0.10 x 1.50 = -1,285.71; held -1,300 is 14.29 away, under 128.57 -> hold
    value = engine.position(10_000, 0.20, -6.0, 0.14, 0.10, 1.50)
    assert value == pytest.approx(-1285.714, abs=1e-3)
    assert engine.buffered_trade(-1300.0, value, 0.10) == 0.0
    # The same forecast on an instrument that may not short holds nothing.
    assert engine.position(10_000, 0.20, -6.0, 0.14, 0.10, 1.50, can_short=False) == 0.0


def test_a_change_of_side_or_a_flat_target_always_trades():
    assert engine.buffered_trade(100.0, -95.0, 0.10) == -195.0
    assert engine.buffered_trade(100.0, 0.0, 0.10) == -100.0
    assert engine.buffered_trade(0.0, 0.0, 0.10) == 0.0
    assert engine.buffered_trade(0.0, 50.0, 0.10) == 50.0


def test_a_combined_forecast_is_capped_at_20():
    # (20 x 0.42 + 20 x 0.16 + 20 x 0.42) x 1.10 = 22 -> 20; and -22 -> -20
    assert engine.combine({n: 20.0 for n in EWMAC}, EWMAC, 1.10) == 20.0
    assert engine.combine({n: -20.0 for n in EWMAC}, EWMAC, 1.10) == -20.0


def test_an_etf_annualises_by_252_days_and_a_coin_by_365():
    vol = flat_vol()
    # daily 1%: x sqrt(252) = 15.87%, x sqrt(365) = 19.10%
    assert engine.instrument_vol(vol, 252).iloc[-1] == pytest.approx(0.158745, abs=1e-6)
    assert engine.instrument_vol(vol, 365).iloc[-1] == pytest.approx(0.191050, abs=1e-6)
    # at forecast 10, weight 1, IDM 1: 10,000 x 0.20 / 0.158745 = 12,598.8 for the ETF, / 0.191050 = 10,468.5 for the coin
    assert engine.cash_at_ten(10_000, 0.20, engine.instrument_vol(vol, 252).iloc[-1]) == pytest.approx(12598.8, abs=0.1)
    assert engine.cash_at_ten(10_000, 0.20, engine.instrument_vol(vol, 365).iloc[-1]) == pytest.approx(10468.5, abs=0.1)


def test_carry_is_annual_return_over_annual_vol_times_30():
    close = flat_vol()
    carry = pd.Series(0.10, index=close.index)
    # App B: 0.10 / 0.191050 x 30 = 15.70 at 365 days; 0.50 / 0.191050 x 30 = 78.5 -> capped at 20
    assert rules.carry_forecast(close, carry, 365).iloc[-1] == pytest.approx(15.7027, abs=1e-3)
    assert rules.carry_forecast(close, carry * 5, 365).iloc[-1] == 20.0
    assert rules.carry_forecast(close, None, 365).isna().all()


# Calls as a forecast.

def sessions(n: int, start="2026-11-16") -> pd.Series:
    """A close on `n` weekdays from a Monday."""
    return pd.Series(100.0, index=pd.bdate_range(start, periods=n))


def made(*calls) -> pd.Series:
    return pd.Series([s for _, s in calls], index=pd.DatetimeIndex([d for d, _ in calls]), dtype=float)


def test_a_call_is_held_for_its_sessions_and_empty_never_zero_without_one():
    close = sessions(12)
    f = rules.calls_forecast(close, made(("2026-11-18", -1)), 5, 10.0)
    assert list(f.iloc[2:7]) == [-10.0] * 5   # enters Wed 11-18, the third session, held 5
    assert f.iloc[:2].isna().all() and f.iloc[7:].isna().all()
    assert rules.calls_forecast(close, None, 5, 10.0).isna().all()
    # two calls one way and one the other net to the two; one each way cancel, which is no view
    assert rules.calls_forecast(close, made(("2026-11-18", 1), ("2026-11-18", 1), ("2026-11-18", -1)), 5, 10.0).iloc[2] == 10.0
    assert rules.calls_forecast(close, made(("2026-11-18", 1), ("2026-11-18", -1)), 5, 10.0).isna().all()


def test_a_call_made_while_one_is_held_changes_nothing_and_the_next_after_it_counts():
    f = rules.calls_forecast(sessions(12), made(("2026-11-16", 1), ("2026-11-18", -1), ("2026-11-23", -1)), 5, 10.0)
    assert list(f.iloc[:10]) == [10.0] * 5 + [-10.0] * 5 and f.iloc[10:].isna().all()


def test_a_call_entering_on_a_holiday_enters_at_the_next_session_and_one_outside_the_closes_never():
    close = sessions(12).drop(pd.Timestamp("2026-11-26"))   # Thanksgiving
    f = rules.calls_forecast(close, made(("2026-11-26", 1)), 2, 10.0)
    assert f.dropna().index.tolist() == [pd.Timestamp("2026-11-27"), pd.Timestamp("2026-11-30")]
    assert rules.calls_forecast(close, made(("2026-11-13", 1), ("2026-12-02", 1)), 2, 10.0).isna().all()


def test_the_calls_forecast_reads_no_later_call():
    close, rng = sessions(300), np.random.default_rng(0)
    calls = pd.Series(rng.choice([-1.0, 1.0], 80), index=close.index[np.sort(rng.integers(0, 300, 80))])
    whole = rules.calls_forecast(close, calls, 20, 10.0)
    for cut in (50, 137, 220):
        pd.testing.assert_series_equal(rules.calls_forecast(close.iloc[:cut], calls[calls.index < close.index[cut]], 20, 10.0),
                                       whole.iloc[:cut])


def yearly_cost(hold: int, std_cost: float) -> float:
    """The yearly cost in Sharpe units of a calls forecast at its fastest: a call at every session, the direction turned
    each time the last one expires, over ten years of sessions at 252 a year."""
    close = sessions(2520)
    flips = pd.Series(np.resize(np.repeat([1.0, -1.0], hold), len(close)), index=close.index)
    f = rules.calls_forecast(close, flips, hold, 10.0).fillna(0.0)
    trips = risk.position_turnover(f.diff().abs().iloc[1:], f.abs()) * 252 / risk.YEAR
    return risk.cost_in_sharpe(std_cost, trips)


def test_the_calls_rule_stays_under_the_speed_limit_on_the_dearest_instrument_the_book_admits():
    rule, book = rules.load_rules().rules["calls20"], books.load_spec().book
    limit = config.load_config()["risk"]["max_cost_sr"]
    # 252 / 20 = 12.6 round trips a year at 0.01 a trip: 0.126
    cost = yearly_cost(rule.params["hold"], book.max_std_cost)
    assert cost == pytest.approx(0.126, abs=0.001) and risk.speed_limit_ok(cost, limit)
    # the control: a call held one week is over it
    assert not risk.speed_limit_ok(yearly_cost(5, book.max_std_cost), limit)
    # the hold is a horizon every event rule's calls are scored at, so its record is the evidence for a weight
    assert all(rule.params["hold"] == max(r["horizons"]) for r in call_rules.load_config()["rules"])


# The whole day, on a two-instrument book.

def two():
    reg = Registry({
        "A": Instrument("A", "crypto", "g1", "okx", "A/USDT:USDT", 365, True, 5.0, 0.0001),
        "B": Instrument("B", "etf", "g2", "alpaca", "B", 252, True, 2.0, 0.001),
    }, {"g1": 1.0, "g2": 1.0})
    rs = RuleSet({"r": Rule("r", "ewmac", {"fast": 16}, 1.0)}, {})
    corr = pd.DataFrame([[1.0, 0.5], [0.5, 1.0]], index=["A", "B"], columns=["A", "B"])
    inputs = {"A": Inputs(50_000.0, 0.5, {"r": 10.0}), "B": Inputs(100.0, 0.2, {"r": -5.0})}
    return reg, rs, corr, inputs


BOOK = Book(capital=10_000, vol_target=0.20, buffer=0.10, exposure_cap=1.0, max_std_cost=0.01, min_blocks=4)


def test_rebalance_weights_sizes_rounds_and_buffers():
    reg, rs, corr, inputs = two()
    out = engine.rebalance(BOOK, reg, rs, inputs, {"A": 0.045}, corr)
    # weights 0.5 / 0.5; IDM = 1 / sqrt(0.25 + 0.25 + 2 x 0.25 x 0.5 x 0.7) = 1 / sqrt(0.675) = 1.21716
    assert out.weights == {"A": 0.5, "B": 0.5}
    assert out.idm == pytest.approx(1.21716, abs=1e-5)
    a, b = out.lines
    # A: 10,000 x 0.2 / 0.5 x 10 / 10 x 0.5 x 1.21716 = 2,434.32 USD = 0.0486864 units -> 0.0487 in 0.0001 blocks;
    # held 0.045 is 0.0037 away, under 0.00487 -> hold
    assert a.target_value == pytest.approx(2434.32, abs=0.01)
    assert a.target == pytest.approx(0.0487)
    assert (a.trade, a.action, a.reason) == (0.0, "hold", "inside buffer")
    # B: 10,000 x 0.2 / 0.2 x -5 / 10 x 0.5 x 1.21716 = -3,042.90 USD = -30.429 units; flat -> sell 30.429
    assert b.target_value == pytest.approx(-3042.90, abs=0.01)
    assert b.target == pytest.approx(-30.429)
    assert b.trade == pytest.approx(-30.429) and b.action == "sell"
    assert out.scale == 1.0


def test_the_exposure_cap_scales_every_position():
    reg, rs, corr, inputs = two()
    book = Book(10_000, 0.20, 0.10, 0.5, 0.01, 4)
    out = engine.rebalance(book, reg, rs, inputs, {}, corr)
    # gross 2,434.32 + 3,042.90 = 5,477.23 over the cap of 5,000: scale 0.912871
    assert out.scale == pytest.approx(0.912871, abs=1e-6)
    a, b = out.lines
    # A: 2,434.32 x 0.912871 = 2,222.22 = 0.0444 units; B: -3,042.90 x 0.912871 = -2,777.78 = -27.778 units
    assert a.target == pytest.approx(0.0444)
    assert b.target == pytest.approx(-27.778)


def test_a_missing_price_trades_nothing_and_keeps_its_weight():
    reg, rs, corr, inputs = two()
    inputs["A"] = Inputs(None, 0.5, {"r": 10.0})
    out = engine.rebalance(BOOK, reg, rs, inputs, {"A": 0.03}, corr)
    a, b = out.lines
    assert (a.target, a.trade, a.action, a.reason, a.held) == (None, 0.0, "hold", "no price", 0.03)
    assert out.weights == {"A": 0.5, "B": 0.5}
    assert b.target == pytest.approx(-30.429)


def test_a_missing_forecast_trades_nothing():
    reg, rs, corr, inputs = two()
    inputs["B"] = Inputs(100.0, 0.2, {"r": math.nan})
    b = engine.rebalance(BOOK, reg, rs, inputs, {"B": -10.0}, corr).lines[1]
    assert (b.combined, b.target, b.trade, b.reason) == (None, None, 0.0, "no forecast")


def test_the_filters_drop_an_instrument_and_reweight_the_rest():
    reg, rs, corr, inputs = two()
    # Cost: a 100 bp side on 50% vol is 0.02 / 0.5 = 0.04 SR a round trip, over 0.01 -> out, closed to flat.
    dear = Registry({**reg.instruments, "A": Instrument("A", "crypto", "g1", "okx", "A", 365, True, 100.0, 0.0001)},
                    reg.groups)
    out = engine.rebalance(BOOK, dear, rs, inputs, {"A": 0.02}, corr)
    assert out.excluded == {"A": "too expensive"}
    assert out.weights == {"B": 1.0} and out.idm == 1.0
    assert (out.lines[0].target, out.lines[0].trade, out.lines[0].action) == (0.0, -0.02, "sell")
    # Size: at forecast 20 A holds 10,000 x 0.2 / 0.5 x 2 x 0.5 x 1.21716 = 4,868.6 USD = 0.097 units, under 4 blocks of 1
    big = Registry({**reg.instruments, "A": Instrument("A", "crypto", "g1", "okx", "A", 365, True, 5.0, 1.0)},
                   reg.groups)
    out = engine.rebalance(BOOK, big, rs, inputs, {}, corr)
    assert out.excluded == {"A": "too small"}
    # B alone: 10,000 x 0.2 / 0.2 x -0.5 x 1.0 x 1.0 = -5,000 USD = -50 units
    assert out.lines[1].target == pytest.approx(-50.0)


def test_combined_renormalises_over_rules_with_a_value():
    rs = rules.load_rules()
    fc = {"ewmac16_64": 10.0, "ewmac32_128": 10.0, "ewmac64_256": 10.0, "breakout20": -20.0, "carry": math.nan}
    value, fdm, used = engine.combined_forecast(fc, rs)
    # Table 19's EWMAC block at 42/16/42: w H w' = 0.3784 + 2 x (0.0605 + 0.1058 + 0.0605) = 0.832 -> FDM 1.0963
    assert fdm == pytest.approx(1.0963, abs=1e-4)
    assert value == pytest.approx(10.963, abs=1e-3)
    assert used == EWMAC
    # Only the 64:256 has warmed up: weight 1 on it alone, FDM 1.
    value, fdm, used = engine.combined_forecast({"ewmac64_256": 7.0}, rs)
    assert (value, fdm, used) == (7.0, 1.0, {"ewmac64_256": 1.0})


# The configs.

def test_the_registry_loads_with_every_underlying_once():
    reg = books.load_spec().registry
    assert len(reg.instruments) == 23
    assert {i.days for i in reg.instruments.values() if i.asset_class == "etf"} == {252}
    assert {i.days for i in reg.instruments.values() if i.asset_class == "crypto"} == {365}
    w = reg.weights(reg.instruments)
    assert sum(w.values()) == pytest.approx(1.0)
    # Six equal groups: GLD alone holds 1/6, each of the ten coins 1/60, so the coins together hold no more than gold.
    assert w["GLD"] == pytest.approx(1 / 6) and w["BTC"] == pytest.approx(1 / 60)


def test_the_rules_load_with_breakout_carry_meanrev_calls_and_constant_at_weight_0():
    rs = rules.load_rules()
    assert {n: w for n, w in rs.weights.items() if w > 0} == EWMAC
    assert {r.function for r in rs.rules.values() if r.weight == 0} == {"breakout", "carry", "meanrev", "calls",
                                                                                    "constant"}
    assert rs.rules["ewmac16_64"].scalar == 3.75 and rs.rules["carry"].scalar == 30.0
    assert rs.rules["meanrev16"].scalar == 7.7
    close = flat_vol(400)
    frame = rs.frame(close, 365)
    assert list(frame.columns) == list(rs.rules) and frame["carry"].isna().all() and frame["calls20"].isna().all()
    assert frame["meanrev16"].iloc[risk.VOL_LOOKBACK:].notna().all()


def test_meanrev_is_long_under_its_equilibrium_short_over_it_and_reads_no_later_close():
    base = flat_vol(300)
    fall = pd.concat([base, base.iloc[-1] * pd.Series(0.99 ** np.arange(1, 21))], ignore_index=True)
    rise = pd.concat([base, base.iloc[-1] * pd.Series(1.01 ** np.arange(1, 21))], ignore_index=True)
    down, up = rules.meanrev_forecast(fall, 16, 7.7), rules.meanrev_forecast(rise, 16, 7.7)
    assert down.iloc[-1] > 0 > up.iloc[-1]
    assert down.iloc[:risk.VOL_LOOKBACK - 1].isna().all() and down.abs().max() <= 20.0
    # the value at t reads bars 0..t only: cut the close short and the common bars agree
    pd.testing.assert_series_equal(rules.meanrev_forecast(fall.iloc[:310], 16, 7.7), down.iloc[:310])


def test_the_book_reads_the_one_volatility_target():
    book = books.load_spec().book
    assert (book.capital, book.vol_target, book.buffer, book.exposure_cap) == (10_000.0, 0.20, 0.10, 1.0)


def test_a_config_error_is_refused(tmp_path):
    bad = tmp_path / "rules.toml"
    bad.write_text('[rule.a]\nfunction = "ewmac"\nfast = 16\nweight = 0.5\n[rule.b]\nfunction = "ewmac"\nfast = 32\n'
                   'weight = 0.5\n')
    with pytest.raises(ValueError, match="no correlation"):
        rules.load_rules(bad)
    bad.write_text('[rule.a]\nfunction = "ewmac"\nfast = 12\nweight = 1.0\n')
    with pytest.raises(ValueError, match="no published scalar"):
        rules.load_rules(bad)
    bad.write_text('[rule.a]\nfunction = "ewmac"\nfast = 16\nweight = 1.0\n[rule.m]\nfunction = "meanrev"\neq = 16\n'
                   'weight = 0.0\n')
    with pytest.raises(ValueError, match="needs both eq and scalar"):
        rules.load_rules(bad)
    bad.write_text('[rule.a]\nfunction = "ewmac"\nfast = 16\nweight = 1.0\n[rule.c]\nfunction = "calls"\nhold = 20\n'
                   'weight = 0.0\n')
    with pytest.raises(ValueError, match="needs both hold and scalar"):
        rules.load_rules(bad)


# Purity: the calculation core never reaches a database or a venue.

PURE = {"__future__", "ast", "collections", "dataclasses", "datetime", "math", "pathlib", "tomllib", "typing", "numpy", "pandas",
        "lab.forecasts", "lab.core.risk", "lab.core.config", "lab.system.engine", "lab.system.instruments",
        "lab.system.rules"}


def imports(source: str) -> set[str]:
    """The modules a source imports: the top package, or the module path for lab's own."""
    names = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            names |= {f"{node.module}.{a.name}" if node.module in ("lab", "lab.core", "lab.system") else node.module
                      for a in node.names}
    return {n if n.startswith("lab.") else n.split(".")[0] for n in names}


@pytest.mark.parametrize("module", ["engine", "instruments", "rules", "sim", "books"])
def test_the_engine_imports_no_database_or_venue(module):
    found = imports((Path(__file__).resolve().parents[1] / "system" / f"{module}.py").read_text())
    assert found <= PURE, f"lab/system/{module}.py imports {sorted(found - PURE)}"


def test_the_purity_check_catches_a_database_or_venue_import():
    for line in ("from lab.core import db", "import ccxt", "from lab.money.broker import AlpacaData", "import psycopg"):
        assert not imports(line) <= PURE, line


def test_the_constant_rule_is_its_scalar_on_every_day():
    import pandas as pd
    rule = rules.load_rules().rules["constant"]
    out = rule.forecast(pd.Series([1.0, 2.0, 3.0]), 365)
    assert list(out) == [10.0, 10.0, 10.0]
    assert rules.load_rules().rules["ewmac16_64"].forecast(pd.Series([1.0, 2.0, 3.0]), 365).isna().any()   # the control
