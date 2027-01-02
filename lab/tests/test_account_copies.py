"""Account copies use broker equity once and enforce their terms through the same engine."""

import dataclasses
import datetime as dt
import re
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from lab.system import books, engine, run, sim, store
from lab.system.instruments import Registry, load_registry
from lab.system.rules import Rule, RuleSet, load_rules

UTC = dt.timezone.utc
NOW = dt.datetime(2027, 1, 2, tzinfo=UTC)
DAY = NOW.date()
COPIES = {"roth_ira", "sep_ira", "traditional_ira", "individual", "kraken", "alpaca_paper"}
MODELS = {books.MAIN, "hold", "long_only", "carry"}  # on the model account, so no balance to open from
RULES = RuleSet({"trend": Rule("trend", "ewmac", {"fast": 16}, 1.0)}, {})


def balance(conn, broker, equity=25000.0, at=NOW, currency="USD", error=None):
    conn.execute("INSERT INTO broker_balances (broker, read_at, paper, currency, equity, error) "
                 "VALUES (%s, %s, false, %s, %s, %s)", (broker, at, currency, equity, error))


def seed_balances(conn, at=NOW):
    for spec in books.load_books().values():
        if spec.account.balance:
            balance(conn, spec.account.balance.replace("*", "demo"), at=at)


def sized(spec, forecast):
    inputs = {n: engine.Inputs(123.45, 0.30, {"trend": forecast}) for n in spec.registry.instruments}
    return engine.rebalance(dataclasses.replace(spec.book, capital=25000.0, min_blocks=0), spec.registry,
                            RULES, inputs, {})


def test_account_copies_are_configured_and_never_mix_underlyings():
    specs = books.load_books()
    assert set(specs) == {*MODELS, *COPIES}
    for spec in specs.values():
        underlying = [i.underlying for i in spec.registry.instruments.values()]
        assert len(set(underlying)) == len(underlying)
    for name in COPIES - {"kraken", "alpaca_paper"}:
        spec = specs[name]
        assert spec.account.orders == "person"
        assert {"IBIT", "ETHA"} <= set(spec.registry.instruments)
        assert all(i.asset_class == "etf" and not i.can_short for i in spec.registry.instruments.values())
        assert all(line.target == 0 for line in sized(spec, -10).lines)
    assert any(line.target < 0 for line in sized(specs[books.MAIN], -10).lines)  # control


def test_alpaca_shorts_are_whole_shares_but_longs_can_be_fractional():
    spec = books.load_spec("alpaca_paper")
    shorts = sized(spec, -10).lines
    assert any(line.target < 0 for line in shorts)
    assert all(line.target == int(line.target) for line in shorts)
    assert any(line.target != int(line.target) for line in sized(spec, 10).lines)
    assert any(line.target < 0 and line.target != int(line.target)
               for line in sized(books.load_spec(), -10).lines)  # control


def test_openings_come_from_balances_and_stay_fixed_after_deposits_or_errors(conn):
    seed_balances(conn)
    for name in COPIES:
        spec = books.load_spec(name)
        assert spec.book.capital is None
        assert store.load_opening(conn, spec, DAY, NOW) == (DAY, 25000.0)
        broker = spec.account.balance.replace("*", "demo")
        balance(conn, broker, 50000.0, NOW + sim.DAY)
        balance(conn, broker, None, NOW + 2 * sim.DAY, error="unavailable")
        assert store.load_opening(conn, spec, DAY + sim.DAY, NOW + 3 * sim.DAY) == (DAY, 25000.0)
        assert store.frozen(conn, spec).book.capital == 25000.0


@pytest.mark.parametrize("change", ["missing", "failed", "currency", "zero", "negative", "nan", "ambiguous", "future"])
def test_a_bad_opening_fails_with_the_book_name_and_without_private_data(conn, change):
    spec = books.load_spec("roth_ira")
    broker = spec.account.balance.replace("*", "demo")
    if change not in {"missing", "future"}:
        balance(conn, broker, equity={"zero": 0, "negative": -1, "nan": float("nan")}.get(change, 25000.0),
                currency="EUR" if change == "currency" else "USD")
    if change == "failed":
        balance(conn, broker, None, NOW + sim.DAY, error="outage")
    if change == "ambiguous":
        balance(conn, spec.account.balance.replace("*", "other"))
    if change == "future":
        balance(conn, broker, at=NOW + 3 * sim.DAY)
    with pytest.raises(ValueError, match="book roth_ira") as err:
        store.load_opening(conn, spec, DAY, NOW + sim.DAY)
    assert broker not in str(err.value) and "25000" not in str(err.value)
    assert conn.execute("SELECT count(*) FROM system_books").fetchone()[0] == 0


def test_an_unopened_copy_cannot_backtest_with_unresolved_capital(conn):
    with pytest.raises(ValueError, match="no opening"):
        store.frozen(conn, books.load_spec("kraken"))


def test_spot_has_no_funding_or_carry_even_when_stored_funding_exists():
    registry = load_registry()
    cal = pd.date_range(end=DAY, periods=100)
    close = pd.Series(100 * np.exp(np.cumsum(np.resize([0.01, -0.009], len(cal)))), index=cal)
    final = pd.Series(cal.tz_localize(UTC) + pd.Timedelta(days=1), index=cal)
    for name, expected in (("BTC_SPOT", 0.0), ("BTC", -1.0)):
        reg = Registry({name: registry.instruments[name]}, registry.groups)
        market = sim.Market({name: close}, {name: final}, {name: pd.Series(0.01, index=cal)})
        prep = sim.prepare(reg, load_rules(), market)
        result = sim.simulate(books.load_spec().book, reg, load_rules(), prep, sim.State(10000, {name: 1}),
                              [DAY], market.final)
        funding = result.daily[0][4]
        assert funding == pytest.approx(expected * close.iloc[-2] * 0.01)
        if expected == 0:
            assert np.isnan(prep.forecasts["carry"]).all()
            assert not any(result.funding_days.values())
        else:
            assert np.isfinite(prep.forecasts["carry"][-1]).all()  # control


def test_account_costs_and_minimum_order_are_applied():
    spot = books.load_spec("kraken")
    assert all(i.cost_bps == 81 for i in spot.registry.instruments.values())
    assert all(line.target == 0 and line.reason == "too expensive" for line in sized(spot, 10).lines)
    spy = books.load_spec("roth_ira").registry.instruments["SPY"]
    reg = Registry({"SPY": spy}, {"equity": 1})
    tiny = dataclasses.replace(books.load_spec().book, capital=100, min_blocks=0)
    out = engine.rebalance(tiny, reg, RULES, {"SPY": engine.Inputs(100, 0.20, {"trend": 0.05})}, {})
    assert out.lines[0].trade == 0 and out.lines[0].reason == "below minimum order"
    control = dataclasses.replace(spy, min_order=0)
    assert engine.rebalance(tiny, Registry({"SPY": control}, reg.groups), RULES,
                            {"SPY": engine.Inputs(100, 0.20, {"trend": 0.05})}, {}).lines[0].trade > 0


def test_missing_balances_fail_only_the_copies_and_main_still_runs(conn):
    from lab.tests.test_system_run import fill_prices, now_after
    fill_prices(conn, DAY, n=100)
    with pytest.raises(run.BooksFailed) as err:
        run.paper_pass(conn, now_after(DAY))
    assert set(err.value.failed) == COPIES
    assert set(err.value.ran) == MODELS
    assert {b for b, in conn.execute("SELECT book FROM system_books").fetchall()} == MODELS


DIGITS = re.compile(r"(?:fidelity_[a-z_]+|tastytrade)_\d{4}\b")


def test_no_numeric_account_suffix_is_published():
    root = Path(__file__).resolve().parents[2]
    found = []
    for folder in ("lab", "web", "docs"):
        for path in (root / folder).rglob("*"):
            if path.suffix in {".py", ".toml", ".md"} and DIGITS.search(path.read_text()):
                found.append(str(path.relative_to(root)))
    assert not found, found
    assert DIGITS.search("fidelity_roth_ira_" + "9876")  # control without publishing an identifier


def test_account_selection_rejects_unknown_instruments_and_duplicate_underlyings():
    account = books.load_accounts()["model"]
    reg = load_registry()
    for names, message in ((["MISSING"], "unknown instruments"), (["BTC", "IBIT"], "underlying")):
        with pytest.raises(ValueError, match=message):
            books.holdable(reg, dataclasses.replace(account, instruments=tuple(names)))


def test_shared_preparation_equals_the_standalone_calculation():
    from lab.tests.test_sim import market
    registry = load_registry()
    mkt = market(n=100)
    main = books.load_spec().registry
    shared = sim.prepare(registry, load_rules(), mkt).select(main.instruments)
    standalone = sim.prepare(main, load_rules(), mkt)
    for field in ("price", "mark", "vol", "cost_vol", "rate"):
        np.testing.assert_equal(getattr(shared, field), getattr(standalone, field))
    for name in shared.rule_names:
        np.testing.assert_equal(shared.forecasts[name], standalone.forecasts[name])


def test_sell_assessment_and_minimum_quantity_are_enforced():
    from lab.tests.test_sim import BOOK, SPY, market
    spy = dataclasses.replace(SPY, sell_bps=0.3)
    reg = Registry({"SPY": spy}, {"equity": 1})
    mkt = market(n=100)
    prep = sim.prepare(reg, load_rules(), mkt)
    day = mkt.last_day()
    if pd.Timestamp(day).weekday() >= 5:
        day -= dt.timedelta(days=pd.Timestamp(day).weekday() - 4)
    result = sim.simulate(BOOK, reg, load_rules(), prep,
                          sim.State(10000, {"SPY": 1}, {"SPY": (day - sim.DAY, -1)}), [day], mkt.final)
    assert result.fills[0][4] == pytest.approx(result.fills[0][3] * (spy.cost_bps + 0.3) / 1e4)
    assert spy.round_trip == pytest.approx((2 * spy.cost_bps + 0.3) / 1e4)
    tiny = dataclasses.replace(spy, min_qty=10000)
    out = engine.rebalance(BOOK, Registry({"SPY": tiny}, reg.groups), RULES,
                           {"SPY": engine.Inputs(100, 0.20, {"trend": 10})}, {})
    assert out.lines[0].trade == 0 and out.lines[0].reason == "below minimum order"


def test_account_backtests_keep_daily_results_only(conn):
    from lab.system import backtest
    from lab.tests.test_system_run import fill_prices, now_after
    seed_balances(conn)
    spec = books.load_spec("alpaca_paper")
    store.load_opening(conn, spec, DAY, NOW)
    end = store.lockbox_start() - sim.DAY
    fill_prices(conn, end, n=100)
    result = backtest.replay_book(conn, now_after(end), spec)
    assert len(result.daily) == 100
    assert conn.execute("SELECT count(*) FROM system_daily WHERE book = %s", (spec.name,)).fetchone()[0] == 100
    assert conn.execute("SELECT count(*) FROM system_positions WHERE book = %s", (spec.name,)).fetchone()[0] == 0


def test_all_copies_run_and_replay_with_one_forecast_preparation(conn, monkeypatch):
    import resource
    import time

    registry = load_registry()
    seed_balances(conn, at=NOW - 6 * sim.DAY)
    days = pd.date_range(end=DAY, periods=700)
    rows = []
    for j, (name, inst) in enumerate(registry.instruments.items()):
        walk = 100 * np.exp(np.cumsum(np.random.default_rng(j).normal(0, 0.01, len(days))))
        for day, px in zip(days, walk):
            if inst.days == 252 and day.weekday() >= 5:
                continue
            final = (day + pd.Timedelta(days=1)).to_pydatetime().replace(tzinfo=UTC)
            rows.append((name, day.date(), float(px), final, 0.001 if inst.is_swap else None))
    conn.cursor().executemany("INSERT INTO instrument_prices (instrument, day, close, final_at, funding) "
                              "VALUES (%s, %s, %s, %s, %s)", rows)
    prepare, calls = sim.prepare, []

    def counted(*args):
        calls.append(1)
        return prepare(*args)

    monkeypatch.setattr(sim, "prepare", counted)
    started = time.monotonic()
    first = NOW - 5 * sim.DAY
    run.paper_pass(conn, first)
    ran = run.paper_pass(conn, NOW + sim.DAY)
    elapsed = time.monotonic() - started
    assert len(calls) == 2  # one calculation per pass, rather than once per account
    assert set(ran) == {*MODELS, *COPIES}
    for name in ran:
        equity = "SELECT day, equity FROM system_daily WHERE book = %s AND run = %s ORDER BY day"
        assert conn.execute(equity, (name, store.PAPER)).fetchall() == conn.execute(equity, (name, store.REPLAY)).fetchall()
    assert conn.execute("SELECT count(*) FROM system_positions WHERE book = 'alpaca_paper' AND target < 0 "
                         "AND target <> trunc(target::numeric)").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM system_daily WHERE book = 'kraken' AND funding <> 0").fetchone()[0] == 0
    print(f"{len(ran)} books, 700 history days, two paper passes: {elapsed:.2f}s; peak RSS {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024:.1f} MiB")


@pytest.mark.parametrize("replacement", ['capital = "bad"', 'class = 1', 'block = "bad"', 'balance = ""', 'short = "no"'])
def test_malformed_account_values_report_the_account_name(tmp_path, replacement):
    from lab.tests.test_books import MAIN, MODEL, files
    key = replacement.split(" = ")[0]
    text = MODEL
    if key in {"capital", "balance"}:
        text = text.replace("capital = 10000.0", replacement)
    elif key == "class":
        text = text.replace('class = ["etf", "crypto"]', replacement)
    elif key == "short":
        text = text.replace('short = true', replacement)
    else:
        text += f"\n{replacement}\n"
    with pytest.raises(ValueError, match="account model"):
        books.load_books(**files(tmp_path, text, MAIN))


def test_an_account_cannot_explicitly_select_a_disallowed_class():
    account = dataclasses.replace(books.load_accounts()["roth_ira"], instruments=("BTC_SPOT",))
    with pytest.raises(ValueError, match="account roth_ira.*permitted classes"):
        books.holdable(load_registry(), account)


@pytest.mark.parametrize("replacement", ['short = "no"', 'funding_assumed = nan', 'cost_bps = "bad"', 'unknown = 1'])
def test_malformed_instrument_values_report_the_instrument_name(tmp_path, replacement):
    from lab.system.instruments import REGISTRY
    text = REGISTRY.read_text()
    start = text.index("[instrument.BTC]")
    end = text.index("[instrument.ETH]")
    section = text[start:end]
    key = replacement.split(" = ")[0]
    lines = [line for line in section.splitlines() if not line.startswith(key + " = ")]
    text = text[:start] + "\n".join([*lines, replacement, ""]) + text[end:]
    path = tmp_path / "instruments.toml"
    path.write_text(text)
    with pytest.raises(ValueError, match="BTC"):
        load_registry(path)


def test_main_gate_loads_only_its_own_registry(conn, monkeypatch):
    from lab.system import gates
    loaded = []
    original = store.load_market

    def capture(conn, registry, *args, **kwargs):
        loaded.append(set(registry.instruments))
        return original(conn, registry, *args, **kwargs)

    monkeypatch.setattr(store, "load_market", capture)
    gates.store_verdict(conn, NOW)
    assert loaded == [set(books.load_spec().registry.instruments)]
    assert "BTC_SPOT" not in loaded[0] and "IBIT" not in loaded[0]


def test_filled_alpaca_shorts_remain_whole_after_a_fractional_long_reverses():
    from lab.tests.test_sim import BOOK, SPY, market
    mkt = market(n=100)
    day = mkt.closes["SPY"].index[-1].date()
    state = sim.State(10000, {"SPY": 0.001}, {"SPY": (day - sim.DAY, -1.001)})
    held = []
    for short_block in (1.0, None):
        inst = dataclasses.replace(SPY, short_block=short_block)
        reg = Registry({"SPY": inst}, {"equity": 1})
        result = sim.simulate(BOOK, reg, load_rules(), sim.prepare(reg, load_rules(), mkt), state, [day], mkt.final)
        held.append(result.state.held["SPY"])
    assert held[0] == -1.0
    assert held[1] != int(held[1])  # control: binary addition alone leaves a fractional short
