"""lab/system/gates.py: each gate has a passing and a failing case, the five new meanings work as the plan says, the verdict
has its four states, SystemD and the engine agree on forecasts and targets, and nothing in lab/system can send an order."""

import ast
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from lab.core import config
from lab.money import guard
from lab.system import engine, gates
from lab.system.gates import Rows
from lab.system.instruments import load_registry
from lab.system.rules import load_rules

CFG = config.load_config()
REG = load_registry()
DAYS = 1500
HELD = {"SPY": 1000.0, "TLT": 1000.0, "GLD": 1000.0}  # cash held in equity, bonds and metals
IDLE = ("IEF", "DBC", "UUP")                      # in the registry, never held, no drift
START = pd.Timestamp("2021-01-01")


def walk(seed: int, drift: float, n: int = DAYS) -> pd.Series:
    r = np.random.default_rng(seed).normal(drift, 0.01, n)
    return pd.Series(100 * np.exp(np.cumsum(r)), index=pd.date_range(START, periods=n, freq="D"))


def market(drift: float, n: int = DAYS) -> dict[str, pd.Series]:
    """Held instruments drift by `drift`, idle ones not at all, and BTC cycles through up, down and flat."""
    idx = pd.date_range(START, periods=n, freq="D")
    closes = {k: walk(i, drift, n) for i, k in enumerate(HELD)}
    closes |= {k: walk(10 + i, 0.0, n) for i, k in enumerate(IDLE)}
    closes["BTC"] = pd.Series(100 * np.exp(0.5 * np.sin(np.arange(n) * 2 * np.pi / 500)), index=idx)
    return closes


def rows_of(closes: dict[str, pd.Series], units: dict[str, float] = HELD, start: int = 0, end: int | None = None,
            cost: float = 0.0) -> Rows:
    """A book that holds a constant cash value in each instrument: its pnl is exactly the price moves of the closes."""
    idx = closes["SPY"].index[start:end]
    px = pd.DataFrame({n: closes[n].reindex(idx) for n in units})
    held = pd.DataFrame({n: u / px[n] for n, u in units.items()})
    pnl = (held.shift(1) * px.diff()).fillna(0.0).sum(axis=1) - cost
    equity = 10_000 + pnl.cumsum()
    daily = pd.DataFrame({"equity": equity, "pnl": pnl, "cost": cost, "funding": 0.0, "gross": (held * px).abs().sum(axis=1),
                          "borrow": 0.0})
    fills = pd.DataFrame({"day": idx[0], "instrument": list(units), "qty": [float(held[n].iloc[0]) for n in units],
                          "price": [float(px[n].iloc[0]) for n in units]})
    return Rows(daily, held, fills)


GOOD, BAD = market(0.003), market(-0.001)


def read(rows: Rows, closes, paper: Rows | None = None, trials: int = 1) -> dict[str, dict]:
    out = gates.evaluate_books(rows, paper, closes, REG, trials, CFG)
    return {g["gate"].split(",")[0]: g for g in out}


def test_a_strong_replay_passes_every_replay_gate_but_survivorship():
    got = read(rows_of(GOOD), GOOD)
    failed = {n for n, g in got.items() if not g["pass"] and not n.startswith("paper") and n != "not decayed"}
    assert failed == {"survivorship"}


@pytest.mark.parametrize("name", [
    "recent months", "expectancy interval low", "deflated Sharpe", "minimum backtest length",
    "months positive", "excess over holding", "cost stress", "slippage sweep", "one-day delay", "asset groups positive",
    "without its best instrument"])
def test_a_losing_replay_fails_the_gate(name):
    assert not read(rows_of(BAD), BAD)[name]["pass"]


def test_too_few_years_fail_the_years_and_length_gates():
    got = read(rows_of(GOOD, end=400), GOOD)
    assert not got["out-of-sample years"]["pass"]


def test_a_replay_that_loses_in_the_regimes_fails_the_regime_gate():
    closes = {**GOOD, "BTC": pd.Series(100.0, index=GOOD["BTC"].index)}  # one flat bucket only
    assert not read(rows_of(GOOD), closes)["regime spread"]["pass"]
    assert read(rows_of(GOOD), GOOD)["regime spread"]["pass"]


def test_the_reorder_fall_gate_fails_on_a_book_that_drops_over_the_hard_stop():
    drop = {**GOOD, **{n: pd.Series(np.where(np.arange(DAYS) > 700, 20.0, 100.0), index=GOOD[n].index) for n in HELD}}
    assert read(rows_of(drop, {n: 6000.0 for n in HELD}), drop)["trades reordered"]["pass"] is False
    assert read(rows_of(GOOD), GOOD)["trades reordered"]["pass"]


def test_beating_holding_is_measured_against_equal_by_group_at_the_same_exposure():
    idle = rows_of(GOOD, {n: 1000.0 for n in IDLE})  # same exposure in instruments that do not drift: below holding
    assert not read(idle, GOOD)["excess over holding"]["pass"]
    assert read(rows_of(GOOD), GOOD)["excess over holding"]["pass"]


def test_the_hold_benchmark_is_equal_by_group():
    closes = {"SPY": walk(1, 0.001, 50), "QQQ": walk(2, 0.001, 50), "TLT": walk(3, 0.001, 50)}
    idx = closes["SPY"].index
    ret = gates.hold_returns(closes, REG, idx)
    px = pd.DataFrame(closes).pct_change()
    want = 0.5 * px[["SPY", "QQQ"]].mean(axis=1) + 0.5 * px["TLT"]  # equity and bonds one half each
    assert ret.iloc[1:].to_numpy() == pytest.approx(want.iloc[1:].to_numpy())


def test_two_groups_must_be_positive():
    one = {**GOOD, "TLT": GOOD["TLT"].iloc[0] * pd.Series(np.linspace(1, 0.2, DAYS), index=GOOD["TLT"].index),
           "GLD": GOOD["GLD"].iloc[0] * pd.Series(np.linspace(1, 0.2, DAYS), index=GOOD["GLD"].index)}
    got = read(rows_of(one), one)["asset groups positive"]
    assert not got["pass"] and "equity +" in got["value"]


def test_the_best_instrument_cannot_carry_the_book():
    closes = {**GOOD, "SPY": 100 * pd.Series(np.exp(np.linspace(0, 6, DAYS)), index=GOOD["SPY"].index),
              "TLT": pd.Series(np.linspace(100, 50, DAYS), index=GOOD["TLT"].index),
              "GLD": pd.Series(np.linspace(100, 50, DAYS), index=GOOD["GLD"].index)}
    assert not read(rows_of(closes), closes)["without its best instrument"]["pass"]
    assert read(rows_of(GOOD), GOOD)["without its best instrument"]["pass"]


def test_delaying_every_order_a_day_leaves_a_trend_book_positive_and_cuts_a_one_day_flip():
    assert gates.delayed_returns(rows_of(GOOD), GOOD).mean() > 0
    closes = {**GOOD, "SPY": pd.Series(100 * np.exp(np.cumsum(np.tile([0.03, -0.03], DAYS // 2))), index=GOOD["SPY"].index)}
    rows = rows_of(closes, {"SPY": 1000.0})
    flip = rows.held.copy()  # long after each up day, short after each down: perfect hindsight
    flip["SPY"] = np.where(np.arange(DAYS) % 2 == 0, -1.0, 1.0) * 1000 / closes["SPY"]
    px = closes["SPY"]
    pnl = (flip["SPY"].shift(1) * px.diff()).fillna(0.0)
    daily = rows.daily.assign(pnl=pnl, equity=10_000 + pnl.cumsum())
    flipped = Rows(daily, flip, rows.fills)
    assert flipped.returns.mean() > 0 > gates.delayed_returns(flipped, closes).mean()


def test_the_slippage_sweep_charges_turnover():
    rows = rows_of(GOOD)
    heavy = Rows(rows.daily, rows.held, pd.DataFrame({"day": rows.daily.index, "instrument": "SPY", "qty": 5000.0,
                                                      "price": 100.0}))
    assert gates.traded(heavy).sum() > 100 * gates.traded(rows).sum()
    assert read(rows, GOOD)["slippage sweep"]["pass"]
    assert not read(heavy, GOOD)["slippage sweep"]["pass"]


def test_costs_fail_the_cost_stress_gate_when_they_eat_the_edge():
    cheap, dear = rows_of(GOOD), rows_of(GOOD, cost=0.0)
    assert read(cheap, GOOD)["cost stress"]["pass"]
    thin = rows_of(market(0.0002), cost=0.0)
    assert not read(rows_of(market(0.0002), cost=3.0), market(0.0002))["cost stress"]["pass"], (dear, thin)


def test_survivorship_is_not_tested_until_the_delisted_prices_are_in():
    g = read(rows_of(GOOD), GOOD)["survivorship"]
    assert not g["pass"] and "not tested" in g["value"]


# The five meanings, and the paper gates

def fills(*orders: tuple[str, float, float]) -> pd.DataFrame:
    return pd.DataFrame([{"day": START + pd.Timedelta(days=i), "instrument": n, "qty": q, "price": p}
                         for i, (n, q, p) in enumerate(orders)])


def test_a_stop_out_is_a_position_closed_or_reversed_at_a_loss():
    assert gates.losing_closes(fills(("SPY", 10, 100), ("SPY", -10, 90))) == 1       # long closed below entry
    assert gates.losing_closes(fills(("SPY", 10, 100), ("SPY", -10, 110))) == 0      # closed at a gain
    assert gates.losing_closes(fills(("SPY", 10, 100), ("SPY", -25, 90))) == 1       # reversed at a loss
    assert gates.losing_closes(fills(("SPY", -10, 100), ("SPY", 10, 110))) == 1      # short closed above entry
    assert gates.losing_closes(fills(("SPY", 10, 100), ("SPY", -4, 90))) == 0        # trimmed, not closed
    assert gates.losing_closes(fills(("SPY", 10, 100), ("SPY", 10, 80), ("SPY", -20, 91))) == 0  # entry 90, out at 91


def paper_of(closes, start, end, **kw):
    return rows_of(closes, start=start, end=end, **kw)


def paper_from(returns: np.ndarray, closes, orders) -> Rows:
    """A paper book with the given daily returns on 10,000, over the last days of `closes`."""
    idx = closes["SPY"].index[-len(returns):]
    pnl = pd.Series(returns * 10_000, index=idx)
    daily = pd.DataFrame({"equity": 10_000 + pnl.cumsum(), "pnl": pnl, "cost": 0.0, "funding": 0.0, "gross": 3000.0, "borrow": 0.0})
    return Rows(daily, pd.DataFrame({"SPY": 1.0}, index=idx), orders)


def test_paper_gates_pass_after_90_days_of_gains_a_btc_fall_and_a_loss():
    n = 150
    btc = GOOD["BTC"].copy()
    btc.iloc[DAYS - n:] = np.linspace(100, 80, n)
    closes = {**GOOD, "BTC": btc}
    orders = fills(("SPY", 10, 100), ("SPY", -10, 90))
    paper = paper_from(np.random.default_rng(3).normal(0.01, 0.004, n), closes, orders)
    got = read(rows_of(closes, end=DAYS - n), closes, paper)
    for name in ("paper days", "paper BTC fall", "paper stop-out", "paper expectancy", "not decayed"):
        assert got[name]["pass"], got[name]


def test_paper_gates_fail_without_paper_days_and_on_a_short_or_losing_run():
    none = read(rows_of(GOOD, end=1200), GOOD)
    assert not any(none[n]["pass"] for n in ("paper days", "paper BTC fall", "paper stop-out", "paper expectancy", "not decayed"))
    assert "not tested" in none["paper days"]["value"]
    paper = paper_of(GOOD, 1400, 1450)
    got = read(rows_of(GOOD, end=1400), GOOD, paper)
    assert not got["paper days"]["pass"] and not got["paper BTC fall"]["pass"] and not got["paper stop-out"]["pass"]


def test_a_losing_paper_book_decays_and_fails_its_expectancy():
    closes = {**GOOD, **{n: GOOD[n].where(GOOD[n].index < GOOD[n].index[1300], GOOD[n].iloc[1300] * np.exp(-0.02 * (np.arange(DAYS) - 1300)))
                         for n in HELD}}
    paper = paper_of(closes, 1300, 1500)
    got = read(rows_of(GOOD, end=1300), GOOD, paper)
    assert not got["not decayed"]["pass"] and not got["paper expectancy"]["pass"]


# The verdict

def test_the_verdict_has_four_states():
    cfg = CFG
    state, _ = gates.edge_verdict(gates.evaluate_books(None, None, GOOD, REG, 1, cfg), cfg)
    assert state == "not tested"
    state, text = gates.edge_verdict(gates.evaluate_books(rows_of(BAD), None, BAD, REG, 1, cfg), cfg)
    assert state == "no edge" and "expectancy interval low" in text
    state, text = gates.edge_verdict(gates.evaluate_books(rows_of(GOOD), None, GOOD, REG, 1, cfg), cfg)
    assert state == "edge" and "survivorship" in text and "paper days" in text
    allpass = [{"gate": "expectancy interval low", "pass": True}, {"gate": "deflated Sharpe, 1 trials", "pass": True},
               {"gate": "excess over holding, low", "pass": True}]
    assert gates.edge_verdict(allpass, cfg)[0] == "ready"


def test_a_book_with_no_stored_replay_is_refused():
    out = gates.evaluate_books(None, None, GOOD, REG, 1, CFG)
    assert len(out) == 1 and not out[0]["pass"]


def test_guard_is_still_on():
    assert guard.GUARD_LIFTED is False


# Parity with SystemD

COINS = [n for n, i in REG.instruments.items() if i.asset_class == "crypto"]


def coin_closes() -> dict[str, pd.Series]:
    return {n: walk(i, 0.0008, 700) for i, n in enumerate(COINS)}


def test_systemd_constants_are_read_from_its_source():
    p = gates.systemd_params()
    assert p == {"weights": {16: 0.42, 32: 0.16, 64: 0.42}, "fdm": 1.1, "idm": 1.33, "weight": 0.1, "vol_target": 0.2}


def test_forecasts_and_targets_match_systemd_on_ten_pairs():
    assert len(COINS) == 10
    rows = gates.parity(coin_closes(), load_rules(), engine.load_book().capital)
    assert [r["instrument"] for r in rows] == COINS
    assert all(r["ok"] and r["days"] > 400 for r in rows), rows
    assert max(r["forecast_diff"] for r in rows) < 1e-9


def test_parity_catches_a_target_that_differs(monkeypatch):
    real = engine.position
    monkeypatch.setattr(engine, "position", lambda *a, **k: real(*a, **k) * 1.01)
    assert not any(r["ok"] for r in gates.parity(coin_closes(), load_rules(), engine.load_book().capital))


def test_parity_catches_a_forecast_that_differs(monkeypatch):
    real = engine.combine
    monkeypatch.setattr(engine, "combine", lambda f, w, fdm: real(f, w, fdm * 1.01))
    assert not any(r["ok"] for r in gates.parity(coin_closes(), load_rules(), engine.load_book().capital))


# Nothing in lab/system can send an order

SYSTEM = Path(__file__).resolve().parents[1] / "system"
ORDER_PATHS = ("lab.money", "lab.crypto", "lab.stages", "freqtrade")


@pytest.mark.parametrize("path", sorted(SYSTEM.glob("*.py")), ids=lambda p: p.name)
def test_lab_system_imports_nothing_that_sends_an_order(path):
    found = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            found |= {f"{node.module}.{a.name}" for a in node.names} | {node.module}
    assert not [m for m in found if m.startswith(ORDER_PATHS)], f"{path.name} imports an order path"
