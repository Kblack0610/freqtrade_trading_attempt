"""lab/system/run.py and backtest.py against a database: the paper days replay to the same targets, the replay stops at
the lockbox, and the rule set is one registered trial."""

import dataclasses
import datetime as dt

import pandas as pd
import pytest

from lab.core import config
from lab.system import backtest, books, run, sim, store
from lab.system import rules
from lab.system.instruments import load_registry

UTC = dt.timezone.utc
LOCKBOX = config.load_config()["lockbox"]["start"]
REG = books.load_spec().registry


def closes(name: str, n: int, end: dt.date):
    """A seeded walk of n days ending on `end`; an ETF's rows only on weekdays."""
    import numpy as np
    seed = sum(map(ord, name))
    days = pd.date_range(end=end, periods=n, freq="D")
    px = 100 * np.exp(np.cumsum(np.random.default_rng(seed).normal(0.0008, 0.015, n)))
    return [(d.date(), float(p)) for d, p in zip(days, px) if REG.instruments[name].asset_class == "crypto"
            or d.day_of_week < 5]


def fill_prices(conn, end: dt.date, n: int = 700, only=None):
    rows = []
    for name, inst in REG.instruments.items():
        if only and name not in only:
            continue
        for day, close in closes(name, n, end):
            final = dt.datetime.combine(day + dt.timedelta(days=1), dt.time(), UTC) if inst.asset_class == "crypto" \
                else dt.datetime.combine(day, dt.time(21), UTC)
            rows.append((name, day, close, final, 0.0001 if inst.asset_class == "crypto" else None))
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO instrument_prices (instrument, day, close, final_at, funding) VALUES "
                        "(%s, %s, %s, %s, %s) ON CONFLICT (instrument, day) DO NOTHING", rows)


def now_after(day: dt.date) -> dt.datetime:
    return dt.datetime.combine(day + dt.timedelta(days=1), dt.time(1), UTC)


def paper_pass(conn, now):
    """The days the pass ran for the main book."""
    return run.book_pass(conn, books.load_spec(), store.load_market(conn, REG, now), now)


def targets(conn, run_name, since=None):
    return conn.execute("SELECT day, instrument, target, trade, held FROM system_positions WHERE book = 'main' AND run = %s "
                        "AND day >= %s ORDER BY day, instrument", (run_name, since or dt.date.min)).fetchall()


def test_the_first_pass_starts_flat_on_the_latest_day_and_a_second_adds_nothing(conn):
    end = dt.date(2027, 1, 10)
    fill_prices(conn, end)
    first = paper_pass(conn, now_after(end))
    assert first == [end]
    assert conn.execute("SELECT count(*) FROM system_daily WHERE book = 'main' AND run = 'paper'").fetchone()[0] == 1
    assert conn.execute("SELECT count(DISTINCT instrument) FROM system_positions WHERE book = 'main' AND run = 'paper'").fetchone()[0] \
        == len(REG.instruments)
    assert paper_pass(conn, now_after(end)) == []


def test_paper_days_replay_to_the_same_forecasts_and_targets(conn):
    start = dt.date(2027, 1, 10)
    fill_prices(conn, start + dt.timedelta(days=12))
    paper_days = []
    for end in [start + dt.timedelta(days=k) for k in range(0, 13, 3)]:   # a pass every third night, then one missed run
        paper_days += paper_pass(conn, now_after(end))
    assert paper_days == [start + dt.timedelta(days=k) for k in range(13)]
    # Each pass rewrote the book 'replay': exactly those days, flat from the first, on the final market.
    cols = "day, instrument, price, combined, fdm, vol, weight, target, trade, held, action"
    paper, again = ({(r[0], r[1]): list(r[2:]) for r in conn.execute(
        f"SELECT {cols} FROM system_positions WHERE book = 'main' AND run = %s", (r,)).fetchall()} for r in ("paper", "replay"))
    assert len(paper) == len(again) == 13 * len(REG.instruments)
    assert any(v[5] for v in paper.values())   # the comparison is not of empty books
    assert paper.keys() == again.keys()
    for key, row in paper.items():
        assert row[-1] == again[key][-1], key
        assert [x for x in row[:-1]] == pytest.approx(again[key][:-1]), key
    paper_fc, again_fc = ({(d, i, rule): f for d, i, rule, f in conn.execute(
        "SELECT day, instrument, rule, forecast FROM system_forecasts WHERE book = 'main' AND run = %s", (r,)).fetchall()}
        for r in ("paper", "replay"))
    assert paper_fc == pytest.approx(again_fc)
    equity = "SELECT day, equity FROM system_daily WHERE book = 'main' AND run = %s ORDER BY day"
    assert conn.execute(equity, ("paper",)).fetchall() == pytest.approx(conn.execute(equity, ("replay",)).fetchall())


def test_a_close_revised_after_its_pass_shows_as_drift_from_the_replay(conn):
    """The control: the replay reads the closes stored now, so a held instrument's close that changed after the paper
    read it moves the replay and not the paper."""
    start = dt.date(2027, 1, 10)
    fill_prices(conn, start + dt.timedelta(days=4))
    for k in range(3):
        paper_pass(conn, now_after(start + dt.timedelta(days=k)))
    newest = "SELECT equity FROM system_daily WHERE book = 'main' AND run = %s ORDER BY day DESC LIMIT 1"
    assert conn.execute(newest, ("paper",)).fetchone()[0] == conn.execute(newest, ("replay",)).fetchone()[0]
    revised = start + dt.timedelta(days=2)
    name = conn.execute("SELECT instrument FROM system_positions WHERE book = 'main' AND run = 'paper' AND day = %s AND held <> 0 "
                        "ORDER BY instrument LIMIT 1", (revised,)).fetchone()[0]
    conn.execute("UPDATE instrument_prices SET close = close * 1.05 WHERE instrument = %s AND day = %s",
                 (name, revised))
    paper_pass(conn, now_after(start + dt.timedelta(days=4)))
    assert conn.execute(newest, ("paper",)).fetchone()[0] != pytest.approx(conn.execute(newest, ("replay",)).fetchone()[0])


def test_a_missed_night_runs_each_missed_day_from_the_stored_state(conn):
    end = dt.date(2027, 1, 20)
    fill_prices(conn, end)
    paper_pass(conn, now_after(end - dt.timedelta(days=5)))
    state, done = store.load_state(conn, books.MAIN, "paper", books.load_spec().book.capital)
    assert done == end - dt.timedelta(days=5)
    assert paper_pass(conn, now_after(end)) == [end - dt.timedelta(days=5 - k) for k in range(1, 6)]
    fills = conn.execute("SELECT count(*) FROM system_fills WHERE book = 'main' AND run = 'paper'").fetchone()[0]
    orders = conn.execute("SELECT count(*) FROM system_positions WHERE book = 'main' AND run = 'paper' AND trade <> 0 AND day < %s",
                          (end,)).fetchone()[0]
    assert fills == orders   # every order before the last day filled, none twice


def test_pending_orders_come_back_from_the_rows(conn):
    end = dt.date(2027, 1, 12)
    fill_prices(conn, end)
    paper_pass(conn, now_after(end))
    state, done = store.load_state(conn, books.MAIN, "paper", 10_000.0)
    assert done == end
    ordered = {r[0] for r in conn.execute("SELECT instrument FROM system_positions WHERE book = 'main' AND run = 'paper' AND trade <> 0")}
    assert set(state.pending) == ordered and ordered   # the first day buys, nothing has filled


def test_a_books_capital_and_first_day_are_stored_once(conn):
    end = dt.date(2027, 1, 12)
    fill_prices(conn, end)
    paper_pass(conn, now_after(end - dt.timedelta(days=2)))
    opened = conn.execute("SELECT opened, capital FROM system_books WHERE book = 'main'").fetchone()
    assert opened == (end - dt.timedelta(days=2), books.load_spec().book.capital)
    spec = books.load_spec()
    richer = dataclasses.replace(spec, book=dataclasses.replace(spec.book, capital=99_999.0))
    market = store.load_market(conn, REG, now_after(end))
    run.book_pass(conn, richer, market)
    assert conn.execute("SELECT opened, capital FROM system_books WHERE book = 'main'").fetchone() == opened
    assert store.frozen(conn, richer).book.capital == opened[1]   # every other run reads the stored capital too
    first = conn.execute("SELECT equity - pnl FROM system_daily WHERE book = 'main' AND run = 'paper' ORDER BY day LIMIT 1")
    assert first.fetchone()[0] == opened[1]   # the control: a new capital in the config moved nothing


def test_a_failed_book_does_not_stop_the_others_and_leaves_nothing_behind(conn, monkeypatch):
    end = dt.date(2027, 1, 12)
    fill_prices(conn, end)
    good = books.load_spec()
    broken = dataclasses.replace(good, name="broken", registry=None)
    monkeypatch.setattr(books, "load_books", lambda: {"broken": broken, books.MAIN: good})
    with pytest.raises(run.BooksFailed) as e:
        run.paper_pass(conn, now_after(end))
    assert list(e.value.failed) == ["broken"] and e.value.ran == {books.MAIN: [end]}
    assert conn.execute("SELECT count(*) FROM system_daily WHERE book = 'main' AND run = 'paper'").fetchone()[0] == 1
    assert conn.execute("SELECT book FROM system_books").fetchall() == [("main",)]   # the failed book's opening rolled back


# The event rules' calls

def call(conn, who, ticker, direction, day, made=None):
    conn.execute("INSERT INTO calls (created_at, who, author, thesis, ticker, direction, instrument, entry_session, "
                 "benchmark, signal_source) VALUES (%s, %s, 'rule:t', 't', %s, %s, 'etf', %s, 'SPY', 'event')",
                 (made or dt.datetime.combine(day, dt.time(15), UTC), who, ticker, direction, day))


def test_a_rules_call_on_an_instrument_is_stored_as_a_forecast_and_no_other_call_is(conn):
    end = dt.date(2027, 1, 12)   # a Tuesday
    fill_prices(conn, end)
    call(conn, "rule", "SPY", "short", end)
    call(conn, "human", "GLD", "long", end)                          # not a rule's
    call(conn, "rule", "NVDA", "long", end)                          # not an instrument of the book
    call(conn, "rule", "QQQ", "long", end + dt.timedelta(days=1))    # enters tomorrow
    call(conn, "rule", "TLT", "long", end, now_after(end) + dt.timedelta(hours=1))   # made after this pass
    paper_pass(conn, now_after(end))
    assert conn.execute("SELECT instrument, forecast, weight FROM system_forecasts WHERE book = 'main' AND run = 'paper' "
                        "AND rule = 'calls20'").fetchall() == [("SPY", -10.0, 0.0)]


def test_the_backtest_reads_no_call_past_the_lockbox(conn):
    call(conn, "rule", "SPY", "long", LOCKBOX - dt.timedelta(days=1))
    call(conn, "rule", "QQQ", "long", LOCKBOX)
    market = store.load_market(conn, REG, now_after(LOCKBOX), until=LOCKBOX)
    assert list(market.calls) == ["SPY"]


# The lockbox

def test_the_backtest_stops_before_the_lockbox_date(conn):
    fill_prices(conn, LOCKBOX + dt.timedelta(days=40), n=400)
    result = backtest.replay_book(conn, now_after(LOCKBOX + dt.timedelta(days=40)))
    last = conn.execute("SELECT max(day) FROM system_daily WHERE book = 'main' AND run = 'backtest'").fetchone()[0]
    assert last == LOCKBOX - dt.timedelta(days=1) == result.daily[-1][0]
    for table in store.TABLES:
        assert conn.execute(f"SELECT count(*) FROM {table} WHERE book = 'main' AND run = 'backtest' AND day >= %s", (LOCKBOX,)).fetchone()[0] == 0


def test_a_backtest_row_past_the_lockbox_fails(conn):
    fill_prices(conn, LOCKBOX - dt.timedelta(days=1), n=300)
    result = backtest.replay_book(conn, now_after(LOCKBOX))
    late = sim.Result(daily=[(LOCKBOX, *result.daily[-1][1:])])
    with pytest.raises(store.LockboxError):
        store.write_result(conn, books.MAIN, store.BACKTEST, late, replace=True)
    # Nothing was written or deleted by the refused save.
    assert conn.execute("SELECT count(*) FROM system_daily WHERE book = 'main' AND run = 'backtest'").fetchone()[0] == len(result.daily)
    # The same row in another book is a paper day, which has no lockbox.
    store.write_result(conn, books.MAIN, "paper", late)


def test_a_replay_rewrites_its_book_and_leaves_paper_alone(conn):
    fill_prices(conn, LOCKBOX - dt.timedelta(days=1), n=300)
    paper_end = dt.date(2027, 2, 1)
    fill_prices(conn, paper_end, n=10)
    paper_pass(conn, now_after(paper_end))
    backtest.replay_book(conn, now_after(paper_end))
    first = conn.execute("SELECT count(*) FROM system_positions WHERE book = 'main' AND run = 'backtest'").fetchone()[0]
    backtest.replay_book(conn, now_after(paper_end))
    assert conn.execute("SELECT count(*) FROM system_positions WHERE book = 'main' AND run = 'backtest'").fetchone()[0] == first
    assert conn.execute("SELECT count(*) FROM system_daily WHERE book = 'main' AND run = 'paper'").fetchone()[0] == 1


# The trial

def test_the_rule_set_is_one_registered_trial_and_another_weight_is_another(conn, tmp_path):
    conn.execute("DELETE FROM trials WHERE strategy = 'system'")   # conftest keeps `trials`, which holds migrated rows
    variant = store.rule_set_variant()
    assert store.register_trial(conn, variant) is True
    assert store.register_trial(conn, variant) is False
    heavier = tmp_path / "rules.toml"
    heavier.write_text(rules.RULES.read_text().replace("weight = 0.42", "weight = 0.41", 1)
                       .replace("weight = 0.16", "weight = 0.17", 1))
    assert store.rule_set_variant(heavier) != variant
    assert conn.execute("SELECT count(*) FROM trials WHERE strategy = 'system'").fetchone()[0] == 1


# The variants

def variant_passes(conn, monkeypatch):
    """Two paper passes of every model-account book (an account copy needs a broker balance), with `trials` of the system
    lane emptied first."""
    models = {n: s for n, s in books.load_books().items() if not s.account.balance}
    monkeypatch.setattr(books, "load_books", lambda: models)
    conn.execute("DELETE FROM trials WHERE strategy = 'system'")
    end = dt.date(2027, 1, 12)
    fill_prices(conn, end)
    run.paper_pass(conn, now_after(end - dt.timedelta(days=3)))
    return run.paper_pass(conn, now_after(end))


def test_the_variants_raise_the_trial_count_by_exactly_three_and_a_rerun_adds_none(conn, monkeypatch):
    variant_passes(conn, monkeypatch)
    names = [n for n, s in books.load_books().items() if s.trial]
    assert sorted(names) == ["carry", "hold", "long_only"]
    count = lambda: conn.execute("SELECT count(*) FROM trials WHERE strategy = 'system'").fetchone()[0]  # noqa: E731
    assert count() == 3
    run.paper_pass(conn, now_after(dt.date(2027, 1, 12)))
    assert count() == 3


def test_hold_has_a_forecast_of_plus_ten_on_every_instrument_every_day(conn, monkeypatch):
    variant_passes(conn, monkeypatch)
    rows = conn.execute("SELECT DISTINCT rule, forecast FROM system_forecasts WHERE book = 'hold' AND run = 'paper' "
                        "AND weight > 0").fetchall()
    assert rows == [("constant", 10.0)]
    n, days = conn.execute("SELECT count(*), count(DISTINCT day) FROM system_forecasts WHERE book = 'hold' AND run = 'paper' "
                           "AND rule = 'constant'").fetchone()
    assert days == 4 and n == days * len(REG.instruments)


def test_long_only_never_holds_a_short_and_main_does(conn, monkeypatch):
    variant_passes(conn, monkeypatch)
    short = lambda book: conn.execute("SELECT count(*) FROM system_positions WHERE book = %s AND held < 0",  # noqa: E731
                                      (book,)).fetchone()[0]
    assert short("long_only") == 0
    assert short("main") > 0   # the control: the same prices give main a short


def test_a_variants_trial_changes_with_its_weights_and_not_with_a_new_rule_at_weight_0():
    spec = books.load_books()["carry"]
    name, rs = store.book_variant(spec), spec.rules
    idle = dataclasses.replace(rs.rules["constant"], name="idle", weight=0.0)
    wider = dataclasses.replace(rs, rules={**rs.rules, "idle": idle})
    assert store.book_variant(dataclasses.replace(spec, rules=wider)) == name
    assert store.book_variant(dataclasses.replace(spec, rules=rs.reweighted({"carry": 1.0}))) != name   # the control


def test_an_instrument_taken_off_the_accounts_list_leaves_the_stored_book(conn, monkeypatch):
    """Through the database: the nights after the list loses it sell it, then store no line for it."""
    from web import system
    from lab.tests.test_web_system import reader
    end = dt.date(2027, 1, 12)
    fill_prices(conn, end + 3 * sim.DAY)
    paper_pass(conn, now_after(end - sim.DAY))
    paper_pass(conn, now_after(end))
    state, _ = store.load_state(conn, books.MAIN, store.PAPER, 10_000.0)
    name = next(n for n, h in sorted(state.held.items()) if h and REG.instruments[n].asset_class == "crypto")
    spec = books.load_spec()
    account = dataclasses.replace(spec.account, instruments=tuple(n for n in spec.account.instruments if n != name))
    short = dataclasses.replace(spec, registry=books.holdable(load_registry(), account))
    monkeypatch.setattr(books, "load_books", lambda: {books.MAIN: short})
    seen = []
    for i in (1, 2, 3):
        now = now_after(end + i * sim.DAY)
        assert run.book_pass(conn, short, store.load_market(conn, load_registry(), now), now) == [end + i * sim.DAY]
        seen.append(conn.execute("SELECT held, trade FROM system_positions WHERE book = 'main' AND run = 'paper' AND day = %s "
                                 "AND instrument = %s", (end + i * sim.DAY, name)).fetchall())
        view = system.steps(reader(conn), short, name, store.PAPER, end + i * sim.DAY)
        assert (view is None) == (i == 3)
        assert list(system.holders(reader(conn), name)) == ([] if i == 3 else [books.MAIN])  # its page opens until it is gone
    (held, trade), = seen[0]
    assert held and trade == -held and seen[1:] == [[(0.0, 0.0)], []]
