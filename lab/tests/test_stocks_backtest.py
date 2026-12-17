"""The stock walk-forward (lab/stocks/backtest.py) on synthetic daily closes: a known trade, its fees, and no lookahead."""

import datetime as dt
from datetime import date as D

import pytest

from lab.inputs import calls
from lab.stocks import backtest, paper

SESSIONS = [D(2026, 11, d) for d in (2, 3, 4, 5, 6, 9, 10)]
CLOSES = {"SPY": list(zip(SESSIONS, [10.0, 11.0, 12.0, 13.0, 9.0, 8.0, 8.0]))}
BPS, SETTLE = 2, 2


def cfg(**families):
    return {"universe": ["SPY"], "paper": {"capital": 10000.0, "stake": 1000.0, "max_open": 8, "borrow_bps": 50},
            "families": families or {"trend": {"sma": 3}}}


def tape():
    return backtest.Tape(CLOSES, SETTLE)


def test_a_trend_variant_trades_a_known_sequence_with_its_fees():
    res = backtest.walk(paper.Trend({"sma": 3}), tape(), cfg(), BPS, SESSIONS[0], SESSIONS[-1] + dt.timedelta(days=1))
    shares = 1000 / 13                      # bought on the 4th session's close: the 3 closes before it average 11, 12 > 11
    entry_fee, exit_fee = 1000 * BPS / 1e4, shares * 8 * BPS / 1e4   # sold at the 6th session's close, 9 < avg(12, 13, 9)
    profit = shares * (8 - 13) - entry_fee - exit_fee
    assert len(res.trades) == 1 and res.orders == 1 and res.open_fills == 0
    t = res.trades.iloc[0]
    assert t["open_date"] == calls.close_at(D(2026, 11, 5)) and t["close_date"] == calls.close_at(D(2026, 11, 9))
    assert (t["open_rate"], t["close_rate"]) == (13.0, 8.0)
    assert t["profit_abs"] == pytest.approx(profit) and t["profit_ratio"] == pytest.approx(profit / (1000 + entry_fee))


def test_a_position_open_at_the_window_end_is_not_a_trade():
    res = backtest.walk(paper.Trend({"sma": 3}), tape(), cfg(), BPS, SESSIONS[0], D(2026, 11, 6))
    assert len(res.trades) == 0 and res.open_fills == 1


def test_a_bar_after_the_decision_time_raises_lookahead():
    t = tape()
    at = calls.close_at(D(2026, 11, 4))
    with pytest.raises(backtest.Lookahead):
        t.read("SPY", D(2026, 11, 5), at)
    assert t.read("SPY", D(2026, 11, 4), at) == 12.0


def test_the_closes_a_decision_sees_stop_at_the_last_final_bar():
    at = calls.close_at(D(2026, 11, 5)) - dt.timedelta(seconds=1)
    assert [d for d, _ in tape().final("SPY", at)] == SESSIONS[:3]


def test_windows_end_today_and_do_not_overlap():
    w = backtest.windows(D(2026, 11, 25), 3, 120)
    assert w[-1][1] == D(2026, 11, 25) and all(a[1] == b[0] for a, b in zip(w, w[1:])) and len(w) == 3


class Data:
    def closes(self, symbols, start, end=None):
        return {s: [(d, c) for d, c in CLOSES.get(s, [])] for s in symbols}


def test_a_run_stores_one_row_per_variant_and_window(conn):
    c = cfg(trend={"sma": [2, 3]}, reversion={"lookback": 2, "drop": 0.05, "exit_sma": 2, "max_days": 3})
    c["backtest"] = {"windows": 2, "window_days": 4, "warmup_days": 10}
    out = backtest.run(conn, Data(), c, D(2026, 11, 11), {"settle_hours": SETTLE, "cost_bps": BPS},
                       {"expectancy_level": 0.9})
    n = conn.execute("SELECT count(*) FROM market_backtests WHERE venue = 'alpaca'").fetchone()[0]
    assert len(out) == n == 3 * 2


WINS = backtest.windows(D(2026, 11, 25), 3, 120)
FIT_CCFG = {"expectancy_level": 0.9}


def fit_rows():
    """Two variants on three windows, 25 trades closing on 25 sessions each; `a` wins the first window, `b` the rest,
    and every return is unique, so a read names its (variant, window)."""
    rows = []
    for i, (start, end) in enumerate(WINS):
        for v, edge in (("a", 0.02 if i == 0 else -0.02), ("b", -0.01 if i == 0 else 0.03)):
            rows.append({"variant": v, "start_at": start, "end_at": end,
                         "returns": [edge + (i * 100 + k + (v == "b") * 50) * 1e-6 for k in range(25)],
                         "events": [str(start + dt.timedelta(days=k)) for k in range(25)]})
    return rows


def leaks(monkeypatch, rows):
    """The windows each pick read that end after its test window's start."""
    owner = {x: r for r in rows for x in r["returns"]}
    read, real = [], backtest.metrics.expectancy_interval

    def spy(returns, seed, c, groups=None):
        read.append([owner[x] for x in returns])
        return real(returns, seed, c, groups)

    monkeypatch.setattr(backtest.metrics, "expectancy_interval", spy)
    out = []
    for start, _ in WINS:
        read.clear()
        backtest.fit_variant(rows, start, "trend", FIT_CCFG)
        out += [(start, r["variant"], r["start_at"]) for seen in read for r in seen if r["end_at"] > start]
    return out


def test_every_pick_reads_only_windows_ending_by_its_test_window_start(monkeypatch):
    rows = fit_rows()
    assert leaks(monkeypatch, rows) == []
    # the negative control: a pick that reads the windows starting by its own start sees its own window
    monkeypatch.setattr(backtest, "seen", lambda rows, start: [r for r in rows if r["start_at"] <= start])
    assert {(s, w) for s, _, w in leaks(monkeypatch, rows)} == {(s, s) for s, _ in WINS}


def test_the_first_window_has_no_pick_and_a_later_one_picks_on_the_windows_before_it():
    rows = fit_rows()
    picks = [backtest.fit_variant(rows, start, "trend", FIT_CCFG) for start, _ in WINS]
    assert picks == [None, "a", "b"]   # b wins window 2 itself, but window 2's pick sees only window 1, where a won


def test_a_fitted_row_stores_the_picks_result_on_its_window_and_adds_no_trial(conn, monkeypatch):
    c = cfg(trend={"sma": [2, 3]})
    c["backtest"] = {"windows": 2, "window_days": 4, "warmup_days": 10}
    first = backtest.windows(D(2026, 11, 11), 2, 4)[0][0]
    monkeypatch.setattr(backtest, "fit_variant", lambda rows, start, family, ccfg: None if start == first else backtest.variant_of({"sma": 3}))
    backtest.run(conn, Data(), c, D(2026, 11, 11), {"settle_hours": SETTLE, "cost_bps": BPS}, {"expectancy_level": 0.9})
    q = "SELECT variant, params, start_at, trades, orders FROM market_backtests WHERE venue = 'alpaca' AND variant = %s"
    fitted = conn.execute(q, (backtest.FITTED,)).fetchall()
    picked = [r for r in conn.execute(q, (backtest.variant_of({"sma": 3}),)).fetchall() if r[2] == fitted[0][2]]
    assert len(fitted) == 1 and fitted[0][1] == {"sma": 3} and fitted[0][2:] == picked[0][2:]
    assert conn.execute("SELECT count(*) FROM trials WHERE exchange = 'alpaca' AND variant LIKE %s",
                        (backtest.FITTED + "%",)).fetchone()[0] == 0


def test_a_relative_strength_walk_shorts_the_weakest_and_pays_borrow():
    days = [D(2026, 11, d) for d in (2, 3, 4, 5, 6, 9, 10)]
    closes = {"UP": list(zip(days, [10.0, 11, 12, 13, 14, 5, 5])), "DOWN": list(zip(days, [20.0, 19, 18, 17, 16, 30, 30]))}
    c = {"universe": ["UP", "DOWN"], "paper": {"capital": 10000.0, "stake": 1000.0, "max_open": 8, "borrow_bps": 3650}}
    res = backtest.walk(paper.RelativeStrength({"lookback": 2, "k": 1}), backtest.Tape(closes, SETTLE), c, 0, days[0],
                        days[-1] + dt.timedelta(days=1))
    short = res.trades[res.trades["ticker"] == "DOWN"].iloc[0]
    assert short["open_rate"] == 17.0 and short["close_rate"] == 30.0
    held_days = (short["close_date"] - short["open_date"]).total_seconds() / 86400   # 36.5% a year: 0.1% a day
    shares = 1000 / 17
    assert short["profit_abs"] == pytest.approx(shares * (17 - 30) - 1000 * 0.001 * held_days)
    assert short["min_rate"] == pytest.approx(2 * 17 - 30)
