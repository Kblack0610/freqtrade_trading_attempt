import contextlib
import datetime as dt
import json
import threading
import types
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from psycopg.types.json import Jsonb

from lab.core import config as core_config
from lab.core import config as core_config
from lab.crypto import analyze, confidence, robustness
from lab import metrics
from lab.crypto import walkforward as wf
from lab.tests.test_analyze import REPO

TODAY = dt.date(2026, 11, 4)
PRE = "lab/tests/fixtures/strategies/PreTrend.py"  # a preregistered-style fixture with one parameter
FIVE = "lab/tests/fixtures/strategies/FiveMinute.py"  # a 5m fixture with no parameters
TUNE = {"spaces": "default", "epochs": 150, "early_stop": 40, "sampler": "NSGAIIISampler"}


class FakeRunner:
    """A fold's result from its strategy and month; `fail`, `hole` and `untuned` name strategies, `gone` the files
    its image lacks."""

    def __init__(self, fail=frozenset(), hole=frozenset(), untuned=frozenset(), gone=frozenset()):
        self.fail, self.hole, self.untuned, self.gone = set(fail), set(hole), set(untuned), set(gone)
        self.calls: list[tuple] = []
        self.replays: list[tuple] = []

    def version(self):
        return "test"

    def has(self, file):
        return file not in self.gone

    def fold(self, strategy, file, exchange, fold, seed, hold=None):
        self.calls.append((strategy, fold[1], seed, exchange))
        if strategy in self.fail:
            return {"ok": False, "error": "hyperopt exit 2: boom", "duration_s": 1.0}
        if strategy in self.hole:
            return {"ok": False, "no_data": True, "error": f"base: {analyze.NO_DATA}", "duration_s": 1.0}
        def side(p, n):
            d = dt.datetime(fold[1].year, fold[1].month, 1, tzinfo=dt.timezone.utc)
            dated = [("BTC/USDT", d + dt.timedelta(days=i), d + dt.timedelta(days=i, hours=2), p / n) for i in range(n)]
            daily = [(d.date() + dt.timedelta(days=i), p / n, 1) for i in range(n)]
            return {"trades": n, "profit": p, "expectancy": p / n, "returns": [p / n] * n, "dated": dated, "daily": daily}
        out = {"ok": True, "error": None, "duration_s": 2.0, "hyperopt_s": 1.5, "backtest_s": 0.5, "epochs_run": 70,
               "base": side(0.01, 10), "params": None}
        if strategy in self.untuned:
            return {**out, "error": "no hyperopt epoch reached 10 training trades"}
        detail = {"ok": True, "error": None, "trades": 12, "returns": [0.04 / 12] * 12}
        return {**out, "params": {"roi": {"0": 0.03}, "stoploss": -0.08}, "tuned": side(0.04, 12), "is": side(0.2, 70),
                "robustness": {"detail:1m": detail}}

    def replay(self, strategy, file, exchange, fold, params):
        self.replays.append((strategy, fold[1], exchange))
        return {name: {"ok": True, "error": None, "trades": 12, "returns": [0.03 / 12] * 12}
                for name in robustness.plan(core_config.load_config()["confidence"], params, wf.REPLAY_KINDS)}


@pytest.fixture
def wlab(conn, monkeypatch):
    monkeypatch.setattr(analyze, "USER_DATA", REPO / "user_data")
    monkeypatch.setattr(wf, "ONLY", set())
    monkeypatch.setattr(wf, "FOLDS", 3)
    monkeypatch.setattr(wf, "WORKERS", 2)
    monkeypatch.setattr(wf, "EXCHANGES", ["binanceus"])
    box = dict(wf.core_config.load_config(), lockbox={"start": dt.date(2099, 1, 1)})
    monkeypatch.setattr(wf.core_config, "load_config", lambda: box)
    backfilled(conn, "binanceus", "2019-09-01")
    now = dt.datetime.now(dt.timezone.utc)
    for name in ("Live", "Promising", "Watched", "Leaky", "Broken", "Idle"):
        conn.execute("INSERT INTO strategies (name, file, file_hash, timeframe, load_error) VALUES (%s, %s, %s, '5m', %s)",
                     (name, f"user_data/strategies/{name}.py", f"{name}-1", "boom" if name == "Broken" else None))
    conn.execute("INSERT INTO bots (name, exchange, strategy, last_seen) VALUES ('binanceus-live', 'binanceus', 'Live', %s), "
                 "('kraken-idle', 'kraken', 'Idle', %s)", (now, now - dt.timedelta(days=3)))
    for name, lo in (("Promising", 0.02), ("Watched", 0.01), ("Leaky", 5.0), ("Broken", 5.0)):
        conn.execute("INSERT INTO strategy_windows (strategy, exchange, win, days, trades, expectancy_lo) "
                     "VALUES (%s, 'binanceus', '365d', 365, 100, %s)", (name, lo))
    for name in ("Live", "Promising", "Watched", "Leaky", "Broken", "Idle"):
        conn.execute("INSERT INTO bias_checks (strategy, kind, file_hash, has_bias) VALUES (%s, 'lookahead', %s, %s)",
                     (name, f"{name}-1", name == "Leaky"))
    return conn


def test_folds_stop_at_the_lockbox():
    got = wf.folds(dt.date(2026, 11, 5), n=2, train_days=180, lockbox=dt.date(2026, 5, 1))
    assert [(f[1], f[2]) for f in got] == [(dt.date(2026, 3, 1), dt.date(2026, 4, 1)), (dt.date(2026, 4, 1), dt.date(2026, 5, 1))]


def test_a_lockbox_in_the_future_changes_nothing():
    today = dt.date(2026, 3, 5)
    assert wf.folds(today, n=2, train_days=180, lockbox=dt.date(2026, 5, 1)) == wf.folds(today, n=2, train_days=180)


def ms(day) -> int:
    return int(pd.Timestamp(day, tz="UTC").timestamp() * 1000)


class WindowSpy:
    """analyze.Cli's place in walkforward.Cli: records every backtest window, and every hyperopt --timerange
    through subprocess.run, writing the params file a finished hyperopt leaves."""

    def __init__(self, monkeypatch):
        self.windows: list[tuple[str, dt.date, dt.date]] = []
        monkeypatch.setattr(wf.subprocess, "run", self.hyperopt)
        monkeypatch.setattr(analyze, "daily_closes", lambda ex, pairs: {p: pd.Series(
            1010.0, index=pd.date_range("2019-01-01", "2027-01-01", freq="D", tz="UTC")) for p in pairs})

    def version(self):
        return "test"

    def backtest(self, strategy, exchange, start, end, overlay=None, strategy_path=None, detail=None):
        self.windows.append(("detail" if detail else "backtest", start, end))
        t = pd.DataFrame({"pair": ["BTC/USD"], "open_date": [pd.Timestamp(start, tz="UTC")],
                          "close_date": [pd.Timestamp(start, tz="UTC") + pd.Timedelta(hours=2)],
                          "profit_ratio": [0.01], "profit_abs": [10.0], "exit_reason": ["roi"],
                          "fee_open": [0.0], "fee_close": [0.0],
                          "orders": [[{"ts": ms(start), "entry": True, "amount": 1.0, "price": 1000.0},
                                      {"ts": ms(start) + 7_200_000, "entry": False, "amount": 1.0, "price": 1010.0}]]})
        return {"ok": True, "trades": t, "start_balance": 1000.0, "final_balance": 1010.0, "max_drawdown": 0.0,
                "bt_start": pd.Timestamp(start, tz="UTC"), "bt_end": pd.Timestamp(end, tz="UTC")}

    def hyperopt(self, cmd, **kwargs):
        a, b = (dt.datetime.strptime(d, "%Y%m%d").date() for d in cmd[cmd.index("--timerange") + 1].split("-"))
        self.windows.append(("hyperopt", a, b))
        strat = Path(cmd[cmd.index("--strategy-path") + 1])
        name = cmd[cmd.index("--strategy") + 1]
        (strat / f"{name}.json").write_text(json.dumps({"params": {"roi": {"0": 0.03}, "stoploss": -0.08}}))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")


def leaks(spy: WindowSpy, fold: tuple) -> list[tuple]:
    """Every window of a fold that tunes or scores in sample past the embargo before its test month."""
    cli = wf.Cli.__new__(wf.Cli)
    cli.bt = spy
    spy.windows.clear()
    res = cli.fold("FiveMinute", FIVE, "binanceus", fold, 1)
    assert res["ok"], res["error"]
    train_start, test_start, test_end = fold
    cutoff = test_start - dt.timedelta(days=wf.EMBARGO_DAYS)
    tuned = [w for w in spy.windows if w[0] == "hyperopt" or (w[0] == "backtest" and w[1] < test_start)]
    assert [w[0] for w in tuned] == ["hyperopt", "backtest"]  # the tuning and the in-sample score
    assert all(w[1:] == (test_start, test_end) for w in spy.windows if w not in tuned and w[0] != "detail")
    assert all(test_start <= w[1] < w[2] <= test_end for w in spy.windows if w[0] == "detail")
    return [w for w in tuned if w[1] < train_start or w[2] > cutoff]


def test_no_fold_tunes_on_its_test_month_or_the_embargo_before_it(monkeypatch):
    monkeypatch.setattr(analyze, "USER_DATA", REPO / "user_data")
    spy = WindowSpy(monkeypatch)
    all_folds = wf.folds(TODAY, since=dt.date(2019, 9, 1))
    assert len(all_folds) > 60
    assert [f for f in all_folds if leaks(spy, f)] == []
    # the negative control: a training span that runs one day into the test month is caught
    monkeypatch.setattr(wf, "train_end", lambda test_start: test_start + dt.timedelta(days=1))
    assert len(leaks(spy, all_folds[-1])) == 2


def test_a_hyperopt_with_no_training_candles_is_no_data_and_a_crash_is_a_failure(monkeypatch):
    """freqtrade's whole "No data found" message is no data, stored once as a backtest's is; any other exit fails."""
    cli = wf.Cli.__new__(wf.Cli)
    cli.bt = WindowSpy(monkeypatch)
    fold = wf.folds(TODAY, n=1)[0]
    for out, no_data in (("No data found. Terminating.", True),
                         ("WARNING - No data found for (ETH/USD, 5m, spot).\nKeyError: 'close'", False)):
        monkeypatch.setattr(wf.subprocess, "run", lambda cmd, out=out, **kw: types.SimpleNamespace(
            returncode=2, stdout=out, stderr=""))
        res = cli.fold("FiveMinute", FIVE, "binanceus", fold, 1)
        assert res["ok"] is False and res.get("no_data", False) is no_data, res


def test_a_hyperopt_stopped_at_the_timeout_keeps_its_best_epoch_and_one_with_none_fails(monkeypatch):
    """A hyperopt killed at WF_TIMEOUT tunes the fold with the best epoch freqtrade saved, as an early stop does,
    so a slow fold is not retried for the same timeout every night; the line cut by the kill is skipped."""
    monkeypatch.setattr(analyze, "USER_DATA", REPO / "user_data")
    cli = wf.Cli.__new__(wf.Cli)
    cli.bt = WindowSpy(monkeypatch)
    fold = wf.folds(TODAY, n=1)[0]
    best = {"roi": {"0": 0.05}, "stoploss": {"stoploss": -0.07}}

    def killed(epochs):
        def run(cmd, **kw):
            out = Path(cmd[cmd.index("--userdir") + 1]) / "hyperopt_results"
            out.mkdir()
            lines = [json.dumps({"loss": loss, "is_best": is_best, "params_details": details, "params_not_optimized": {}})
                     for loss, is_best, details in epochs]
            (out / "strategy_FiveMinute_test.fthypt").write_text("\n".join(lines) + '\n{"loss": 0.1, "is_be')
            raise wf.subprocess.TimeoutExpired(cmd, wf.TIMEOUT)
        return run

    monkeypatch.setattr(wf.subprocess, "run", killed([(2.0, True, {"roi": {"0": 0.2}, "stoploss": {"stoploss": -0.3}}),
                                                      (1.0, True, best),
                                                      (3.0, False, {"roi": {"0": 0.9}, "stoploss": {"stoploss": -0.9}})]))
    res = cli.fold("FiveMinute", FIVE, "binanceus", fold, 1)
    assert res["ok"] and "stopped at WF_TIMEOUT" in res["error"] and res["epochs_run"] == 3, res
    assert res["params"] == best and res["tuned"]["trades"] == 1
    monkeypatch.setattr(wf.subprocess, "run", killed([(100000.0, False, best)]))  # no epoch reached MIN_TRADES
    res = cli.fold("FiveMinute", FIVE, "binanceus", fold, 1)
    assert res["ok"] is False and res["error"].startswith(f"hyperopt timed out after {wf.TIMEOUT}s, 1 epochs"), res


def backfilled(conn, ex, first):
    for pair in analyze.whitelist(ex):
        conn.execute("INSERT INTO data_coverage (exchange, pair, timeframe, first_ts, last_ts, rows, oldest_reached) "
                     "VALUES (%s, %s, '5m', %s, now(), 1, true)", (ex, pair, first))


def test_folds_are_the_last_whole_months_oldest_first():
    assert wf.folds(TODAY, 3, 180) == [
        (dt.date(2026, 2, 2), dt.date(2026, 8, 1), dt.date(2026, 9, 1)),
        (dt.date(2026, 3, 5), dt.date(2026, 9, 1), dt.date(2026, 10, 1)),
        (dt.date(2026, 4, 4), dt.date(2026, 10, 1), dt.date(2026, 11, 1))]
    assert wf.folds(dt.date(2026, 1, 31), 1, 30)[0] == (dt.date(2025, 11, 1), dt.date(2025, 12, 1), dt.date(2026, 1, 1))


def test_candidates_are_the_league_then_promote_then_watch_and_skip_biased_or_broken(wlab):
    assert [c["name"] for c in wf.candidates(wlab, FakeRunner().has)] == ["Live", "Promising", "Watched"]


def test_a_strategy_the_lookahead_check_could_not_judge_is_not_a_candidate(wlab):
    """DevilStra crashed the check, so it was never marked biased and walk-forward tuned it as a real one (tr-675)."""
    wlab.execute("UPDATE bias_checks SET has_bias = NULL, error = 'ValueError' WHERE strategy = 'Promising'")
    wlab.execute("DELETE FROM bias_checks WHERE strategy = 'Watched'")
    assert [c["name"] for c in wf.candidates(wlab, FakeRunner().has)] == ["Live"]


def test_then_each_venues_best_year_in_turn_up_to_the_limit(wlab, monkeypatch):
    monkeypatch.setattr(wf, "EXCHANGES", ["binanceus", "okx"])
    for name in ("Okx1", "Okx2", "Bus1", "Coin1"):
        wlab.execute("INSERT INTO strategies (name, file, file_hash, timeframe) VALUES (%s, 'f.py', 'h', '5m')", (name,))
        wlab.execute("INSERT INTO bias_checks (strategy, kind, file_hash, has_bias) VALUES (%s, 'lookahead', 'h', false)", (name,))
    for name, ex, lo in (("Okx1", "okx", 0.003), ("Okx2", "okx", 0.002), ("Bus1", "binanceus", 0.001),
                         ("Leaky", "okx", 0.009), ("Coin1", "coinbase", 0.05), ("Live", "binanceus", 0.004)):
        wlab.execute("INSERT INTO strategy_windows (strategy, exchange, win, days, trades, expectancy_lo) "
                     "VALUES (%s, %s, '365d', 365, 100, %s)", (name, ex, lo))
    assert [c["name"] for c in wf.candidates(wlab, FakeRunner().has)] == ["Live", "Okx1", "Promising", "Okx2", "Watched", "Bus1"]
    monkeypatch.setattr(wf, "LIMIT", 4)
    assert [c["name"] for c in wf.candidates(wlab, FakeRunner().has)] == ["Live", "Okx1", "Promising", "Okx2"]


def test_every_backfilled_venue_gets_its_own_folds(wlab, monkeypatch):
    monkeypatch.setattr(wf, "EXCHANGES", ["binanceus", "okx", "kucoin"])
    monkeypatch.setattr(wf, "ONLY", {"Live"})
    backfilled(wlab, "okx", "2026-03-01")  # the oldest fold would train from 2026-02-02, so okx has two
    runner = FakeRunner()
    assert wf.main(runner, TODAY) == 0
    assert sorted((c[3], c[1]) for c in runner.calls) == [
        ("binanceus", dt.date(2026, 8, 1)), ("binanceus", dt.date(2026, 9, 1)), ("binanceus", dt.date(2026, 10, 1)),
        ("okx", dt.date(2026, 9, 1)), ("okx", dt.date(2026, 10, 1))]
    assert all(seed == metrics.seed_of(s, ex, start) for s, start, seed, ex in runner.calls)
    assert dict(wlab.execute("SELECT exchange, count(*) FROM walkforward GROUP BY 1").fetchall()) == {"binanceus": 3, "okx": 2}
    raw = wlab.execute("SELECT raw FROM runs WHERE kind = 'walkforward'").fetchone()[0]
    assert raw["exchanges"] == ["binanceus", "okx", "kucoin"]
    assert sorted(raw["universe"]) == ["binanceus", "kucoin", "okx"] and raw["universe"]["okx"]["source"] == "current-listing"
    assert "Live on kucoin: 5m not fully backfilled" in raw["skipped"]
    assert not any("okx" in r for r in raw["skipped"]), "a month before a venue's first training span is no fold, not a skip"


def test_a_venue_whose_markets_fail_is_skipped_not_rerun(wlab, monkeypatch):
    monkeypatch.setattr(wf, "ONLY", {"Live"})
    assert wf.main(FakeRunner(), TODAY) == 0
    monkeypatch.setattr(analyze, "_load_dropped", lambda ex: (_ for _ in ()).throw(ConnectionError("down")))
    monkeypatch.setattr(analyze, "_dropped", {})  # the next night's process
    runner = FakeRunner()
    assert wf.main(runner, TODAY) == 0 and runner.calls == []
    raw = wlab.execute("SELECT raw FROM runs WHERE kind = 'walkforward' ORDER BY id DESC LIMIT 1").fetchone()[0]
    assert "Live on binanceus: binanceus markets: ConnectionError: down" in raw["skipped"]
    assert wlab.execute("SELECT count(*) FROM walkforward WHERE strategy = 'Live'").fetchone()[0] == 3, "stored folds stay"


def test_full_history_reaches_back_to_the_first_training_span_and_stops_at_the_lockbox():
    got = wf.folds(TODAY, 0, 180, lockbox=dt.date(2026, 9, 1), since=dt.date(2025, 11, 15))
    assert [f[1] for f in got] == [dt.date(2026, 6, 1), dt.date(2026, 7, 1), dt.date(2026, 8, 1)]
    assert got[0][0] >= dt.date(2025, 11, 15) > (dt.date(2026, 5, 1) - dt.timedelta(days=180))
    assert wf.folds(TODAY, 2, 180, since=dt.date(2025, 11, 15)) == wf.folds(TODAY, 0, 180, since=dt.date(2025, 11, 15))[-2:]
    with pytest.raises(ValueError):
        wf.folds(TODAY, 0, 180)


def test_a_full_history_run_tests_every_month_since_each_venues_first_candles(wlab, monkeypatch):
    monkeypatch.setattr(wf, "FOLDS", 0)
    monkeypatch.setattr(wf, "EXCHANGES", ["binanceus", "okx"])
    monkeypatch.setattr(wf, "ONLY", {"Live"})
    wlab.execute("UPDATE data_coverage SET first_ts = '2025-12-01' WHERE exchange = 'binanceus'")
    backfilled(wlab, "okx", "2026-03-01")
    runner = FakeRunner()
    assert wf.main(runner, TODAY) == 0
    months = {ex: sorted(c[1] for c in runner.calls if c[3] == ex) for ex in ("binanceus", "okx")}
    assert months["binanceus"] == [dt.date(2026, m, 1) for m in range(6, 11)]
    assert months["okx"] == [dt.date(2026, 9, 1), dt.date(2026, 10, 1)]


def test_a_run_stores_each_fold_and_the_next_run_reuses_it(wlab):
    runner = FakeRunner()
    assert wf.main(runner, TODAY) == 0
    assert len(runner.calls) == 9
    assert sorted({c[1] for c in runner.calls}) == [dt.date(2026, 8, 1), dt.date(2026, 9, 1), dt.date(2026, 10, 1)]
    assert runner.calls[0][1] == dt.date(2026, 10, 1), "the newest month runs first"
    assert all(seed == metrics.seed_of(s, "binanceus", start) for s, start, seed, _ in runner.calls)
    row = wlab.execute("SELECT ok, params, base_trades, tuned_profit, is_trades, array_length(tuned_returns, 1), train_start "
                       "FROM walkforward WHERE strategy = 'Live' AND fold_start = '2026-10-01'").fetchone()
    assert row == (True, {"roi": {"0": 0.03}, "stoploss": -0.08}, 10, 0.04, 70, 12, dt.date(2026, 4, 4))
    raw = wlab.execute("SELECT raw, ok FROM runs WHERE kind = 'walkforward'").fetchone()
    assert raw[1] and raw[0]["folds_run"] == 9 and raw[0]["candidates"] == ["Live", "Promising", "Watched"]
    again = FakeRunner()
    assert wf.main(again, TODAY) == 0 and again.calls == []
    assert wlab.execute("SELECT raw->>'folds_cached' FROM runs ORDER BY id DESC LIMIT 1").fetchone()[0] == "9"


def test_a_strategy_whose_file_left_the_image_is_neither_run_nor_overwritten(wlab, monkeypatch):
    assert wf.main(FakeRunner(), TODAY) == 0
    monkeypatch.setattr(wf, "LIMIT", 1)
    wlab.execute("UPDATE strategies SET file_hash = file_hash || '-2'")  # without the check, Live's folds would rerun
    runner = FakeRunner(gone={"user_data/strategies/Live.py"})
    assert wf.main(runner, TODAY) == 0
    assert {c[0] for c in runner.calls} == {"Promising"}, "the deleted file frees its place under WF_LIMIT"
    raw = wlab.execute("SELECT raw FROM runs WHERE kind = 'walkforward' ORDER BY id DESC LIMIT 1").fetchone()[0]
    assert raw["candidates"] == ["Promising"] and raw["skipped"][0].startswith("1 strategies the table lists have no file")
    assert wlab.execute("SELECT count(*) FILTER (WHERE ok), count(*) FROM walkforward WHERE strategy = 'Live'").fetchone() == (3, 3)


def test_a_new_month_or_a_changed_file_reruns_only_what_it_touches(wlab):
    wf.main(FakeRunner(), TODAY)
    later = FakeRunner()
    wf.main(later, dt.date(2026, 12, 2))
    assert sorted(c[0] for c in later.calls) == ["Live", "Promising", "Watched"]
    assert {c[1] for c in later.calls} == {dt.date(2026, 11, 1)}
    wlab.execute("UPDATE strategies SET file_hash = 'Live-2' WHERE name = 'Live'")
    edited = FakeRunner()
    wf.main(edited, dt.date(2026, 12, 2))
    assert sorted(c[1] for c in edited.calls) == [dt.date(2026, 9, 1), dt.date(2026, 10, 1), dt.date(2026, 11, 1)]
    assert {c[0] for c in edited.calls} == {"Live"}


def test_a_run_tests_no_month_inside_the_lockbox(wlab, monkeypatch):
    box = dict(wf.core_config.load_config(), lockbox={"start": dt.date(2026, 9, 1)})
    monkeypatch.setattr(wf.core_config, "load_config", lambda: box)
    runner = FakeRunner()
    wf.main(runner, TODAY)
    assert runner.calls and max(c[1] for c in runner.calls) == dt.date(2026, 8, 1)


def test_failures_retry_up_to_the_cap_and_a_month_with_no_candles_is_stored_once(wlab, monkeypatch):
    monkeypatch.setattr(wf, "ONLY", {"Live", "Watched"})
    assert wf.main(FakeRunner(fail={"Live"}, hole={"Watched"}), TODAY) == 1
    rows = dict(wlab.execute("SELECT strategy, max(attempts) FROM walkforward GROUP BY 1").fetchall())
    assert rows == {"Live": 1, "Watched": analyze.MAX_ATTEMPTS}
    for _ in range(analyze.MAX_ATTEMPTS):
        wf.main(FakeRunner(fail={"Live"}, hole={"Watched"}), TODAY)
    last = FakeRunner(fail={"Live"}, hole={"Watched"})
    assert wf.main(last, TODAY) == 0 and last.calls == []
    errors = {e for (e,) in wlab.execute("SELECT error FROM walkforward")}
    assert errors == {"hyperopt exit 2: boom", f"base: {analyze.NO_DATA}"}


def test_one_failed_fold_among_others_does_not_fail_the_run_and_its_error_is_logged(wlab, monkeypatch, capsys):
    monkeypatch.setattr(wf, "ONLY", {"Live"})
    runner = FakeRunner()
    ok_fold, bad = runner.fold, FakeRunner(fail={"Live"})
    lock, failed = threading.Lock(), []  # the pool runs folds on several threads: exactly one takes the failure

    def fold(*a, **k):
        with lock:
            fails = not failed
            failed.append(1)
        return bad.fold(*a, **k) if fails else ok_fold(*a, **k)

    runner.fold = fold
    assert wf.main(runner, TODAY) == 0
    assert "fold failed: Live" in capsys.readouterr().out and wlab.execute(
        "SELECT count(*) FROM walkforward WHERE NOT ok").fetchone()[0] == 1


@pytest.mark.parametrize("bad, passes", [(1, True), (2, False)])
def test_a_shard_of_nine_folds_tolerates_one_failure_and_not_two(wlab, monkeypatch, bad, passes):
    """freqtrade-walkforward-29917500 shard 0: 9 folds, 1 failed, exited 1 on FAIL_SHARE alone."""
    monkeypatch.setattr(wf, "ONLY", {"Live"})
    monkeypatch.setattr(wf, "FOLDS", 9)
    runner = FakeRunner()
    ok_fold, bad_runner = runner.fold, FakeRunner(fail={"Live"})
    lock, seen = threading.Lock(), []

    def fold(*a, **k):
        with lock:
            seen.append(1)
            fails = len(seen) <= bad
        return bad_runner.fold(*a, **k) if fails else ok_fold(*a, **k)

    runner.fold = fold
    report = {}
    assert wf.run_folds(wlab, runner, TODAY, report) is passes
    assert report["folds_run"] == wf.FOLDS and report["folds_failed"] == bad
    assert wlab.execute("SELECT count(*) FROM walkforward WHERE NOT ok").fetchone()[0] == bad


def test_a_fold_hyperopt_could_not_tune_is_ok_and_keeps_its_base(wlab, monkeypatch):
    monkeypatch.setattr(wf, "ONLY", {"Live"})
    assert wf.main(FakeRunner(untuned={"Live"}), TODAY) == 0
    ok, params, base, tuned, err = wlab.execute(
        "SELECT ok, params, base_profit, tuned_profit, error FROM walkforward LIMIT 1").fetchone()
    assert ok and params is None and base == 0.01 and tuned is None and "no hyperopt epoch" in err


def month_end_fold():
    """A November fold with a loser closed on the 3rd and a winner still open when the backtest force-closed it at the
    open of the 30th; the coin closes at 120 from the 29th."""
    o = pd.to_datetime(["2026-11-02", "2026-11-10"], utc=True)
    t = pd.DataFrame({"pair": ["A/USDT", "B/USDT"], "open_date": o,
                      "close_date": pd.to_datetime(["2026-11-03", "2026-11-30"], utc=True),
                      "profit_ratio": [-0.1, 0.1], "profit_abs": [-10.0, 10.0], "exit_reason": ["stop_loss", "force_exit"],
                      "fee_open": [0.0, 0.0], "fee_close": [0.0, 0.0],
                      "orders": [[{"ts": ms("2026-11-02"), "entry": True, "amount": 1.0, "price": 100.0},
                                  {"ts": ms("2026-11-03"), "entry": False, "amount": 1.0, "price": 90.0}],
                                 [{"ts": ms("2026-11-10"), "entry": True, "amount": 1.0, "price": 100.0},
                                  {"ts": ms("2026-11-30"), "entry": False, "amount": 1.0, "price": 110.0}]]})
    days = pd.date_range("2026-10-01", "2026-12-01", freq="D", tz="UTC")
    closes = {"A/USDT": pd.Series(90.0, index=days), "B/USDT": pd.Series(np.where(days >= "2026-11-29", 120.0, 100.0), index=days)}
    return {"trades": t, "start_balance": 1000.0, "final_balance": 1000.0}, closes


def test_a_fold_scores_its_closed_loser_and_its_winner_open_at_month_end(monkeypatch):
    res, closes = month_end_fold()
    monkeypatch.setattr(analyze, "daily_closes", lambda ex, pairs: {p: closes[p] for p in pairs})
    got = wf.stats(res)
    assert got["trades"] == 2 and got["returns"] == [-0.1, 0.1] and got["profit"] == pytest.approx(0.0)
    days = wf.marked(res, "binanceus", dt.date(2026, 11, 1), dt.date(2026, 12, 1))
    assert len(days) == 30 and sum(n for _, _, n in days) == 2
    equity = 1000.0
    for _, ret, _ in days:
        equity *= 1 + ret
    assert equity == pytest.approx(1000.0 - 10.0 + 20.0), "the open winner is held at the 30th's close of 120"
    # negative control: the old purge of force exits scores the loser alone
    purged = {**res, "trades": res["trades"][res["trades"]["exit_reason"] != "force_exit"]}
    assert wf.stats(purged)["profit"] == pytest.approx(-0.01) != got["profit"]


def test_training_stops_an_embargo_before_the_test_month(monkeypatch):
    monkeypatch.setattr(wf, "EMBARGO_DAYS", 7)
    assert wf.train_end(dt.date(2026, 9, 1)) == dt.date(2026, 8, 25)


def test_the_embargo_is_part_of_the_cache_key(monkeypatch):
    fold = wf.folds(TODAY, 1, 180)[0]
    monkeypatch.setattr(analyze, "config_files", lambda ex, strategy=None: [])
    monkeypatch.setattr(wf, "EMBARGO_DAYS", 7)
    a = wf.fold_key("h", "binanceus", fold, "v", "candles", TUNE)
    monkeypatch.setattr(wf, "EMBARGO_DAYS", 3)
    assert a != wf.fold_key("h", "binanceus", fold, "v", "candles", TUNE)


def test_a_changed_candle_reruns_only_the_folds_whose_span_holds_it(wlab, monkeypatch, tmp_path):
    from lab.tests.candles import synthetic_candles

    monkeypatch.setattr(analyze, "RESULTS", tmp_path)
    feather = tmp_path / "data" / "binanceus" / "BTC_USD-5m.feather"
    feather.parent.mkdir(parents=True)
    utc = dt.timezone.utc
    synthetic_candles(dt.datetime(2026, 1, 1, tzinfo=utc), dt.datetime(2026, 11, 3, tzinfo=utc), "5min").to_feather(feather)
    wf.main(FakeRunner(), TODAY)

    def touch(day):
        df = wf.analyze.pd.read_feather(feather)
        df.loc[df["date"] == wf.analyze.pd.Timestamp(day, tz="UTC"), "volume"] += 1
        df.to_feather(feather)
        runner = FakeRunner()
        wf.main(runner, TODAY)
        return sorted({(s, m) for s, m, _, _ in runner.calls})

    assert touch("2026-01-15") == []  # before every fold's training span
    # 2026-02-10 is only in the oldest fold's training span (Feb 2 to Aug 1); the others train from March
    assert touch("2026-02-10") == [(s, dt.date(2026, 8, 1)) for s in ("Live", "Promising", "Watched")]


def test_dated_test_month_trades_are_stored_per_variant_and_replaced_on_rerun(wlab):
    wf.main(FakeRunner(), TODAY)
    q = ("SELECT variant, count(*), sum(profit_ratio) FROM walkforward_trades "
         "WHERE strategy = 'Live' AND fold_start = '2026-10-01' GROUP BY variant ORDER BY variant")
    got = wlab.execute(q).fetchall()
    assert [(v, n) for v, n, _ in got] == [("base", 10), ("tuned", 12)]
    assert got[1][2] == pytest.approx(0.04)
    wlab.execute("UPDATE walkforward SET cache_key = 'stale' WHERE strategy = 'Live'")
    wf.main(FakeRunner(), TODAY)
    assert wlab.execute(q).fetchall() == got, "a rerun replaces every variant, never doubles its trades"
    day = wlab.execute("SELECT trades FROM walkforward_daily WHERE strategy = 'Live' AND variant = 'tuned' "
                       "AND day = '2026-10-01'").fetchone()
    assert day == (1,)
    n = wlab.execute("SELECT count(*) FROM walkforward_daily WHERE strategy = 'Live' AND variant = 'tuned' "
                     "AND fold_start = '2026-10-01'").fetchone()[0]
    assert n == 12, "each marked day of the fold's test month is stored once"


def test_stats_keep_the_dates_of_every_trade():
    import pandas as pd
    o = pd.to_datetime(["2026-10-02", "2026-10-30"], utc=True)
    t = pd.DataFrame({"pair": ["A/USDT", "B/USDT"], "open_date": o, "close_date": o + pd.Timedelta(hours=3),
                      "profit_ratio": [0.01, -0.5], "profit_abs": [1.0, -50.0], "exit_reason": ["roi", "force_exit"]})
    got = wf.stats({"trades": t, "start_balance": 100.0})
    assert [d[0] for d in got["dated"]] == ["A/USDT", "B/USDT"] and got["dated"][0][3] == 0.01


def test_a_spent_budget_starts_no_more_folds_and_still_records_the_run(wlab, monkeypatch):
    monkeypatch.setattr(wf, "WORKERS", 1)
    monkeypatch.setattr(wf, "BUDGET_S", 60.0)
    clock = iter([0.0, 1.0])  # the run starts at 0, the first fold at 1; every later fold starts past the budget
    monkeypatch.setattr(wf, "time", types.SimpleNamespace(monotonic=lambda: next(clock, 61.0)))
    runner = FakeRunner()
    assert wf.main(runner, TODAY) == 0
    assert len(runner.calls) == 1 and wlab.execute("SELECT count(*) FROM walkforward").fetchone()[0] == 1
    raw, ok = wlab.execute("SELECT raw, ok FROM runs WHERE kind = 'walkforward'").fetchone()
    assert ok and raw["folds_run"] == 9 and raw["folds_left"] == 8 and raw["folds_failed"] == 0
    monkeypatch.setattr(wf, "BUDGET_S", 0.0)
    rest = FakeRunner()
    assert wf.main(rest, TODAY) == 0 and len(rest.calls) == 8, "the next run carries on where this one stopped"


def test_a_rescheduled_shard_counts_the_budget_from_the_jobs_first_start(wlab, monkeypatch):
    """A preempted shard's new pod must not get a fresh WF_BUDGET_S, or it runs past the Job's deadline, and it
    finishes the preempted pod's row instead of leaving it open beside a new one."""
    monkeypatch.setattr(wf, "WORKERS", 1)
    monkeypatch.setattr(wf, "BUDGET_S", 3600.0)
    monkeypatch.setattr(wf, "JOB", "wf-job")
    wlab.execute("INSERT INTO runs (kind, name, raw, started_at) VALUES ('walkforward_shard', 'wf-job#0', '{}', "
                 "now() - interval '2 hours')")
    runner = FakeRunner()
    assert wf.main(runner, TODAY) == 0
    assert runner.calls == []
    raw = wlab.execute("SELECT raw FROM runs WHERE kind = 'walkforward_shard' AND finished_at IS NOT NULL").fetchone()[0]
    assert raw["folds_left"] == raw["folds_run"] > 0
    assert wlab.execute("SELECT count(*), count(finished_at) FROM runs WHERE kind = 'walkforward_shard'").fetchone() == (1, 1)


def test_robustness_configuration_invalidates_cached_folds(monkeypatch):
    cfg = wf.core_config.load_config()
    first = wf.fold_key('h', 'binanceus', (TODAY, TODAY, TODAY), 'v', 'candles', TUNE)
    monkeypatch.setattr(wf.core_config, 'load_config', lambda: {**cfg, 'confidence': {
        **cfg['confidence'], 'entry_delay_candles': cfg['confidence']['entry_delay_candles'] + 1}})
    assert wf.fold_key('h', 'binanceus', (TODAY, TODAY, TODAY), 'v', 'candles', TUNE) != first


def test_detail_candles_invalidate_fold_cache(wlab, monkeypatch):
    calls = []
    def digest(exchange, timeframe, by='year'):
        calls.append(timeframe)
        return {dt.date(2026, 10, 1): digest.value if timeframe == '1m' else 'base'}
    digest.value = 'detail-1'
    monkeypatch.setattr(analyze, 'candle_digests', digest)
    wf.main(FakeRunner(), TODAY)
    digest.value = 'detail-2'
    runner = FakeRunner()
    wf.main(runner, TODAY)
    assert len(runner.calls) == 3  # Only the newest test month includes the changed October candle.


def test_a_strategy_without_parameters_tunes_roi_and_stoploss_with_fewer_epochs(monkeypatch):
    monkeypatch.setattr(analyze, "REPO", REPO)
    monkeypatch.setattr(wf, "SAMPLERS", ["NSGAIIISampler"])
    assert wf.tuning("PreTrend", PRE, 1) == {
        "spaces": "default", "epochs": wf.EPOCHS, "early_stop": wf.EARLY_STOP, "sampler": "NSGAIIISampler"}
    assert wf.tuning("FiveMinute", FIVE, 1)["spaces"] == "roi stoploss"
    assert wf.tuning("FiveMinute", FIVE, 1)["epochs"] == wf.EPOCHS_ROI
    assert wf.has_parameters("user_data/strategies/Missing.py"), "an unreadable file gets the full search"


def test_parameters_in_an_imported_sibling_count(tmp_path, monkeypatch):
    monkeypatch.setattr(analyze, "REPO", tmp_path)
    (tmp_path / "Base.py").write_text("from freqtrade.strategy import IntParameter\nx = IntParameter(1, 5, default=2)\n")
    (tmp_path / "Child.py").write_text("from Base import Base\n")
    (tmp_path / "Alone.py").write_text("from freqtrade.strategy import IStrategy\n")
    assert wf.has_parameters("Child.py") and not wf.has_parameters("Alone.py")


def test_every_fold_draws_a_sampler_arm_from_its_seed(monkeypatch):
    monkeypatch.setattr(wf, "SAMPLERS", ["NSGAIIISampler", "TPESampler"])
    arms = {wf.tuning("S", "missing.py", metrics.seed_of("S", "binanceus", m))["sampler"] for m in range(1, 13)}
    assert arms == {"NSGAIIISampler", "TPESampler"}


def test_the_tuning_settings_are_part_of_the_cache_key(monkeypatch):
    monkeypatch.setattr(analyze, "config_files", lambda ex, strategy=None: [])
    fold = wf.folds(TODAY, 1, 180)[0]
    keys = {wf.fold_key("h", "binanceus", fold, "v", "candles", {**TUNE, k: v})
            for k, v in (("spaces", "roi stoploss"), ("epochs", 60), ("early_stop", 0), ("sampler", "TPESampler"))}
    assert len(keys | {wf.fold_key("h", "binanceus", fold, "v", "candles", TUNE)}) == 5


def test_the_sampler_override_sets_only_generate_estimator():
    class Plain:
        pass

    class Custom:
        class HyperOpt:
            @staticmethod
            def roi_space():
                return ["kept"]

    for name, cls in (("Plain", Plain), ("Custom", Custom)):
        exec(wf.sampler_override(name, "TPESampler"), {name: cls})
        assert cls.HyperOpt.generate_estimator(dimensions=[], random_state=1) == "TPESampler"
    assert Custom.HyperOpt.roi_space() == ["kept"]


def test_folds_store_their_step_seconds_and_the_arms_report_compares_them(wlab, monkeypatch):
    monkeypatch.setattr(wf, "SAMPLERS", ["NSGAIIISampler", "TPESampler"])
    assert wf.main(FakeRunner(), TODAY) == 0
    rows = wlab.execute("SELECT hyperopt_s, backtest_s, epochs_run, spaces, epochs, sampler FROM walkforward").fetchall()
    assert len(rows) == 9 and {r[:5] for r in rows} == {(1.5, 0.5, 70, "default", 150)}
    raw = wlab.execute("SELECT raw FROM runs WHERE kind = 'walkforward'").fetchone()[0]
    arms = {a["sampler"]: a for a in raw["arms"]}
    assert sum(a["folds"] for a in arms.values()) == 9 and set(arms) == {r[5] for r in rows}
    assert all(a["hyperopt_s"] == 1.5 and a["oos_uplift"] == pytest.approx(0.04 / 12 - 0.001) for a in arms.values())


def test_shards_split_the_folds_and_the_last_one_records_the_run_once(wlab, monkeypatch):
    monkeypatch.setattr(wf, "EXCHANGES", ["binanceus", "okx"])
    backfilled(wlab, "okx", "2019-09-01")
    whole = FakeRunner()
    monkeypatch.setattr(wf, "JOB", "whole")
    assert wf.main(whole, TODAY) == 0
    wlab.execute("TRUNCATE walkforward, walkforward_trades, walkforward_daily")
    post = []
    monkeypatch.setattr(wf.confidence, "run", lambda c: post.append(1) or {})
    monkeypatch.setattr(wf, "SHARDS", 3)
    monkeypatch.setattr(wf, "JOB", "split")
    parts = []
    for i in range(3):
        monkeypatch.setattr(wf, "SHARD", i)
        parts.append(FakeRunner())
        assert wf.main(parts[i], TODAY) == 0
        rows = wlab.execute("SELECT count(*) FROM runs WHERE kind = 'walkforward' AND name = 'split'").fetchone()[0]
        assert rows == (1 if i == 2 else 0), "only the last shard to finish records the run"
    groups = [{(c[0], c[3]) for c in p.calls} for p in parts]
    assert sum(len(g) for g in groups) == len(set().union(*groups)), "a strategy x venue runs in one shard"
    assert sorted(c for p in parts for c in p.calls) == sorted(whole.calls)
    assert post == [1], "the post steps run once per run"
    raw = wlab.execute("SELECT raw FROM runs WHERE kind = 'walkforward' AND name = 'split'").fetchone()[0]
    assert raw["shards"] == 3 and raw["folds_run"] == len(whole.calls)
    assert raw["candidates"] == wlab.execute(
        "SELECT raw->'candidates' FROM runs WHERE kind = 'walkforward' AND name = 'whole'").fetchone()[0]


def test_a_crashed_shard_is_recorded_and_the_run_still_finishes(wlab, monkeypatch):
    monkeypatch.setattr(wf, "SHARDS", 2)
    monkeypatch.setattr(wf, "JOB", "crash")
    monkeypatch.setattr(wf, "SHARD", 0)
    assert wf.main(FakeRunner(), TODAY) == 0
    monkeypatch.setattr(wf, "SHARD", 1)
    monkeypatch.setattr(wf, "candidates", lambda c, has=None: (_ for _ in ()).throw(RuntimeError("db gone")))
    assert wf.main(FakeRunner(), TODAY) == 1
    ok, raw = wlab.execute("SELECT ok, raw FROM runs WHERE kind = 'walkforward' AND name = 'crash'").fetchone()
    assert not ok and "RuntimeError: db gone" in raw["error"]


def with_confidence(monkeypatch, **changes):
    cfg = wf.core_config.load_config()
    monkeypatch.setattr(wf.core_config, "load_config", lambda: {**cfg, "confidence": {**cfg["confidence"], **changes}})


def detail_fold(monkeypatch, spy, hold=None):
    """One October fold (a 31-day test month) of FiveMinute through Cli.fold, its backtests answered by spy."""
    monkeypatch.setattr(analyze, "USER_DATA", REPO / "user_data")
    cli = wf.Cli.__new__(wf.Cli)
    cli.bt = spy
    fold = wf.folds(TODAY, n=1)[0]
    assert (fold[2] - fold[1]).days == 31
    return fold, cli.fold("FiveMinute", FIVE, "binanceus", fold, 1, hold=hold)


def test_the_detail_replay_runs_in_contiguous_pieces_each_under_its_own_hold(monkeypatch):
    with_confidence(monkeypatch, detail_chunk_days=7)
    spy = WindowSpy(monkeypatch)
    held, holds = [], []

    @contextlib.contextmanager
    def hold(kind):
        holds.append(kind)
        held.append(kind)
        try:
            yield
        finally:
            held.remove(kind)

    real = spy.backtest
    under = []

    def backtest(*a, **k):
        under.append(("detail" if k.get("detail") else "backtest", list(held)))
        return real(*a, **k)

    spy.backtest = backtest
    fold, res = detail_fold(monkeypatch, spy, hold)
    assert res["ok"], res["error"]
    pieces = [(w[1], w[2]) for w in spy.windows if w[0] == "detail"]
    assert len(pieces) == 5 and pieces[0][0] == fold[1] and pieces[-1][1] == fold[2]
    assert all(a[1] == b[0] for a, b in zip(pieces, pieces[1:])), "contiguous, no gap and no overlap"
    assert [(b - a).days for a, b in pieces] == [7, 7, 7, 7, 3]
    assert [h for kind, h in under if kind == "detail"] == [["detail"]] * 5, "a piece holds only its own estimate"
    assert all(h == ["native"] for kind, h in under if kind == "backtest")
    assert holds.count("detail") == 5
    scenario = res["robustness"]["detail:1m"]
    assert scenario["ok"] and scenario["trades"] == 5 and scenario["boundary_exits"] == 0


def test_a_failed_detail_piece_fails_only_the_detail_scenario(monkeypatch):
    with_confidence(monkeypatch, detail_chunk_days=7)
    spy = WindowSpy(monkeypatch)
    real = spy.backtest
    error = "incomplete 1m candles for BTC/USD over 2026-10-15 to 2026-10-22"

    def backtest(strategy, exchange, start, end, **k):
        if k.get("detail") and sum(w[0] == "detail" for w in spy.windows) == 2:
            spy.windows.append(("detail", start, end))
            return {"ok": False, "error": error}
        return real(strategy, exchange, start, end, **k)

    spy.backtest = backtest
    _, res = detail_fold(monkeypatch, spy)
    assert res["ok"] and res["tuned"]["trades"] == 1
    rob = res["robustness"]
    assert rob["detail:1m"] == {"ok": False, "error": f"detail piece 2026-10-15 to 2026-10-22: {error}", "returns": []}
    assert set(rob) == {"detail:1m"}, "a fold runs only the detail scenario; the failed piece leaves base and tuned"
    assert sum(w[0] == "detail" for w in spy.windows) == 3, "no piece runs after the failed one"


def test_folds_share_a_budget_below_a_whole_month_of_detail_and_never_exceed_it(wlab, monkeypatch):
    """Before, a fold held its 31-day detail estimate (5 GB here) the whole time, so under a 3 GB budget it ran alone.
    Now it holds 1 GB to tune and 1.5 GB per detail piece, never both, so two folds tune at once within 3 GB."""
    with_confidence(monkeypatch, detail_chunk_days=7)
    sizes = {("5m", wf.TRAIN_DAYS + 31): 1.0, ("1m", 7): 1.5, ("1m", 31): 5.0}
    monkeypatch.setattr(analyze, "task_gb", lambda ex, tf, days, load=1: sizes[tf, days])
    monkeypatch.setattr(wf, "MEMORY_GB", 3.0)
    monkeypatch.setattr(wf, "WORKERS", 2)
    wlab.execute("INSERT INTO strategies (name, file, file_hash, timeframe) "
                 "VALUES ('FiveMinute', 'lab/tests/fixtures/strategies/FiveMinute.py', 'h', '5m')")
    monkeypatch.setattr(wf, "candidates", lambda conn, has=None: [
        {"name": "FiveMinute", "file": FIVE, "file_hash": "h", "timeframe": "5m"}])
    used, held = [], []

    class Budget(analyze.Budget):
        @contextlib.contextmanager
        def hold(self, gb):
            with super().hold(gb):
                used.append(self.used)
                held.append(gb)
                yield

    monkeypatch.setattr(analyze, "Budget", Budget)
    spy = WindowSpy(monkeypatch)
    hyperopt, lock, both = spy.hyperopt, threading.Lock(), threading.Event()
    running, peak = [0], [0]

    def concurrent(cmd, **kw):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
            if running[0] == 2:
                both.set()
        both.wait(timeout=10)  # the first fold waits here for a second to start tuning beside it
        with lock:
            running[0] -= 1
        return hyperopt(cmd, **kw)

    monkeypatch.setattr(wf.subprocess, "run", concurrent)
    cli = wf.Cli.__new__(wf.Cli)
    cli.bt = spy
    report = {}
    assert wf.run_folds(wlab, cli, TODAY, report)
    assert report["folds_run"] == 3 and report["folds_failed"] == 0
    assert peak[0] == 2, "two folds tuned at once"
    assert max(used) <= 3.0 and 5.0 not in held and held.count(1.5) == 15


def test_the_detail_piece_length_is_part_of_the_cache_key(wlab, monkeypatch):
    with_confidence(monkeypatch, detail_chunk_days=7)
    fold = (TODAY, TODAY, TODAY)
    first = wf.fold_key("h", "binanceus", fold, "v", "candles", TUNE)
    assert wf.main(FakeRunner(), TODAY) == 0
    same = FakeRunner()
    assert wf.main(same, TODAY) == 0 and same.calls == []
    with_confidence(monkeypatch, detail_chunk_days=10)
    assert wf.fold_key("h", "binanceus", fold, "v", "candles", TUNE) != first
    changed = FakeRunner()
    assert wf.main(changed, TODAY) == 0 and len(changed.calls) == 9


def test_a_fold_that_gets_room_only_after_the_budget_ran_out_does_not_start(wlab, monkeypatch):
    """The clock is read again once the fold's first hold has room: waiting behind other folds can outlast WF_BUDGET_S."""
    monkeypatch.setattr(wf, "BUDGET_S", 100.0)
    now = [0.0]
    monkeypatch.setattr(wf.time, "monotonic", lambda: now[0])

    class Budget(analyze.Budget):
        @contextlib.contextmanager
        def hold(self, gb):
            now[0] = 200.0  # the wait for room outlasts the budget
            with super().hold(gb):
                yield

    monkeypatch.setattr(analyze, "Budget", Budget)
    monkeypatch.setattr(wf, "WORKERS", 1)
    monkeypatch.setattr(wf, "ONLY", {"Live"})
    entered = []

    class Runner(FakeRunner):
        def fold(self, strategy, file, exchange, fold, seed, hold=None):
            with hold("native"):
                entered.append(fold)
            return super().fold(strategy, file, exchange, fold, seed, hold)

    report = {}
    wf.run_folds(wlab, Runner(), TODAY, report, wf.deadline())
    assert entered == [] and report["folds_left"] == report["folds_run"] == 3


class ScenarioSpy(WindowSpy):
    """A WindowSpy whose hyperopt tunes a buy parameter, so a full plan would nudge it, and which records each
    backtest's strategy class and detail timeframe."""

    def __init__(self, monkeypatch):
        super().__init__(monkeypatch)
        self.runs: list[tuple[str, str | None]] = []

    def backtest(self, strategy, exchange, start, end, overlay=None, strategy_path=None, detail=None):
        self.runs.append((strategy, detail))
        return super().backtest(strategy, exchange, start, end, overlay, strategy_path, detail)

    def hyperopt(self, cmd, **kwargs):
        out = super().hyperopt(cmd, **kwargs)
        strat = Path(cmd[cmd.index("--strategy-path") + 1])
        name = cmd[cmd.index("--strategy") + 1]
        (strat / f"{name}.json").write_text(json.dumps({"strategy_name": name, "params": {"buy": {"x": 10}}}))
        return out


def test_a_fold_runs_only_its_detail_scenario_and_stores_no_delay_or_nudge(wlab, monkeypatch):
    spy = ScenarioSpy(monkeypatch)
    cli = wf.Cli.__new__(wf.Cli)
    cli.bt = spy
    fold = wf.folds(TODAY, n=1)[0]
    res = cli.fold("FiveMinute", FIVE, "binanceus", fold, 1)
    assert res["ok"], res["error"]
    replays = [r for r in spy.runs if r[0].endswith("Robustness")]
    assert [detail for _, detail in replays] == ["1m"] * 5, "only the detail replay, in 7-day pieces; no delay or nudge"
    assert list(res["robustness"]) == ["detail:1m"]
    task = {"name": "FiveMinute", "exchange": "binanceus", "fold": fold, "key": "k", "candles": "c", "seed": 1,
            "attempts": 0, "tune": TUNE}
    wlab.execute("INSERT INTO strategies (name, file, file_hash, timeframe) VALUES ('FiveMinute', 'f.py', 'h', '5m')")
    wf.store(wlab, task, res)
    stored = wlab.execute("SELECT robustness FROM walkforward").fetchone()[0]
    assert set(stored) == {"detail:1m", "_settings"}


def test_a_replay_writes_back_the_stored_params_and_runs_only_delay_and_nudges(monkeypatch):
    monkeypatch.setattr(analyze, "USER_DATA", REPO / "user_data")
    spy = ScenarioSpy(monkeypatch)
    cli = wf.Cli.__new__(wf.Cli)
    cli.bt = spy
    fold = wf.folds(TODAY, n=1)[0]
    res = cli.replay("FiveMinute", FIVE, "binanceus", fold, {"buy": {"x": 10}})
    assert list(res) == ["delay:1", "nudge:buy.x:down", "nudge:buy.x:up"]
    assert all(r["ok"] for r in res.values()), res
    assert all(detail is None for _, detail in spy.runs) and len(spy.runs) == 3
    assert {w[1:] for w in spy.windows} == {fold[1:]}, "the test month only"


def prerequisite_rows(fail: set[str]):
    """confidence.rows for Live and Promising on binanceus, every prerequisite gate passing but `fail`'s bias,
    their replayed gates from the real robustness_gates."""
    def rows(facts, trials, cfg):
        c = cfg["confidence"]
        out = []
        for pair in (("Live", "binanceus"), ("Promising", "binanceus")):
            others = [core_config.gate(n, None, "", n != "bias" or pair[0] not in fail)
                      for n in c["replay_after"] if n != "timeframe detail"]
            g = confidence.robustness_gates(facts["walkforward"].get(pair, []), pair, c, others)
            out.append({"strategy": pair[0], "venue": pair[1], "gates": Jsonb([*others, *g])})
        return out
    return rows


def test_the_second_pass_replays_only_the_pair_clearing_the_other_gates_and_once(wlab, monkeypatch):
    monkeypatch.setattr(wf, "ONLY", {"Live", "Promising"})
    first = FakeRunner()
    assert wf.main(first, TODAY) == 0 and len(first.calls) == 6
    assert first.replays == [], "the fixture's pairs clear no gate"
    keys = dict(wlab.execute("SELECT strategy || fold_start, cache_key FROM walkforward").fetchall())
    with monkeypatch.context() as m:
        m.setattr(confidence, "rows", prerequisite_rows({"Promising"}))
        runner, report = FakeRunner(), {}
        assert wf.replay_folds(wlab, runner, report)
        assert sorted({r[0] for r in runner.replays}) == ["Live"] and len(runner.replays) == 3
        assert report["replays_run"] == 3 and report["replays_left"] == 0
        stored = dict(wlab.execute("SELECT strategy, robustness FROM walkforward").fetchall())
        assert set(stored["Live"]) == {"detail:1m", "_settings", "delay:1", "nudge:unsupported"}
        assert set(stored["Promising"]) == {"detail:1m", "_settings"}
        assert stored["Live"]["_settings"] == robustness.settings(core_config.load_config()["confidence"])
        again = FakeRunner()
        assert wf.replay_folds(wlab, again, {}) and again.replays == [], "current evidence is not replayed"
    assert dict(wlab.execute("SELECT strategy || fold_start, cache_key FROM walkforward").fetchall()) == keys
    rerun = FakeRunner()
    assert wf.main(rerun, TODAY) == 0 and rerun.calls == [], "the merge leaves every fold cached"


def test_the_replay_prerequisites_and_code_are_not_part_of_the_cache_key(monkeypatch):
    cfg = wf.core_config.load_config()
    first = wf.fold_key("h", "binanceus", (TODAY, TODAY, TODAY), "v", "candles", TUNE)
    monkeypatch.setattr(wf.core_config, "load_config", lambda: {**cfg, "confidence": {**cfg["confidence"], "replay_after": []}})
    assert wf.fold_key("h", "binanceus", (TODAY, TODAY, TODAY), "v", "candles", TUNE) == first
    assert robustness.settings(cfg["confidence"])["implementation"] == robustness.IMPLEMENTATION



def test_a_preregistered_strategy_declares_its_parameters_and_is_never_tuned(monkeypatch):
    """lab/core/gates.toml [preregistered] runs a strategy as written: no hyperopt search and one fixed parameter set, so its
    folds add a single params trial to the register; its own cache key changes, no other strategy's."""
    monkeypatch.setattr(analyze, "REPO", REPO)
    box = dict(wf.core_config.load_config(), preregistered={"PreTrend": ["kraken"]})
    monkeypatch.setattr(wf.core_config, "load_config", lambda: box)
    assert wf.preregistered()["PreTrend"] == ["kraken"]
    assert wf.declared(PRE) == {"buy": {"trend_days": 200}}
    assert wf.tuning("PreTrend", PRE, 1) == {"spaces": "none", "epochs": 0, "early_stop": 0, "sampler": None}
    assert wf.tuning("Other", PRE, 1)["spaces"] == "default", "the same file, not pre-registered, is searched"
    assert wf.has_parameters(PRE), "its parameter exists only for the nudge replay, so preregistration must skip the search"


def test_a_preregistered_fold_runs_no_hyperopt_and_scores_its_declared_parameters(monkeypatch):
    monkeypatch.setattr(analyze, "USER_DATA", REPO / "user_data")
    monkeypatch.setattr(analyze, "REPO", REPO)
    box = dict(wf.core_config.load_config(), preregistered={"PreTrend": ["kraken"]})
    monkeypatch.setattr(wf.core_config, "load_config", lambda: box)
    spy = WindowSpy(monkeypatch)
    cli = wf.Cli.__new__(wf.Cli)
    cli.bt = spy
    written = []
    real_run = robustness.run

    def run(bt, strategy, strat, params_file, *a, **kw):
        written.append(json.loads(params_file.read_text()))
        return real_run(bt, strategy, strat, params_file, *a, **kw)

    monkeypatch.setattr(robustness, "run", run)
    fold = wf.folds(TODAY, n=1)[0]
    res = cli.fold("PreTrend", PRE, "kraken", fold, 1)
    assert res["ok"] and res["error"] is None, res
    assert not [w for w in spy.windows if w[0] == "hyperopt"], "a pre-registered strategy is never tuned"
    assert res["params"] == {"buy": {"trend_days": 200}} and res["epochs_run"] == 0 and res["hyperopt_s"] is None
    assert res["tuned"] == res["base"], "its out-of-sample month is the strategy as written"
    assert res["is"]["trades"] == 1 and [w[1:] for w in spy.windows if w[0] == "backtest"] == [
        (fold[1], fold[2]), (fold[0], wf.train_end(fold[1]))]
    assert written == [{"strategy_name": "PreTrend", "params": {"buy": {"trend_days": 200}}, "ft_stratparam_v": 1}]
    assert set(robustness.plan(core_config.load_config()["confidence"], res["params"], {"nudge"})) == {
        "nudge:buy.trend_days:down", "nudge:buy.trend_days:up"}, "the parameter nudges gate can pass by construction"


def test_a_preregistered_strategy_is_a_candidate_first_and_walks_on_its_own_venues(wlab, monkeypatch):
    box = dict(wf.core_config.load_config(), preregistered={"Pre": ["kraken", "binanceus"]})
    monkeypatch.setattr(wf.core_config, "load_config", lambda: box)
    monkeypatch.setattr(wf, "LIMIT", 2)
    wlab.execute("INSERT INTO strategies (name, file, file_hash, timeframe) VALUES ('Pre', 'p.py', 'Pre-1', '5m')")
    assert [c["name"] for c in wf.candidates(wlab, FakeRunner().has)] == ["Pre", "Live"], "no bot or backtest rank needed"
    gone = FakeRunner(gone={"p.py", "user_data/strategies/Live.py"}).has
    assert [c["name"] for c in wf.candidates(wlab, gone)] == ["Pre", "Promising"], "a pre-registered file is never skipped"
    assert wf.venues("Pre") == ["binanceus", "kraken"] and wf.venues("Live") == ["binanceus"]
    backfilled(wlab, "kraken", "2019-09-01")
    runner = FakeRunner()
    assert wf.main(runner, TODAY) == 0
    assert sorted({(c[0], c[3]) for c in runner.calls}) == [("Live", "binanceus"), ("Pre", "binanceus"), ("Pre", "kraken")]
    wlab.execute("INSERT INTO bias_checks (strategy, kind, file_hash, has_bias) VALUES ('Pre', 'lookahead', 'Pre-1', true)")
    assert [c["name"] for c in wf.candidates(wlab, FakeRunner().has)] == ["Live", "Promising"], "a biased one is still left out"


def test_an_expanding_window_trains_every_fold_from_the_first_candle():
    since = dt.date(2025, 3, 13)
    rolling = wf.folds(TODAY, 0, 180, lockbox=dt.date(2026, 9, 1), since=since)
    grown = wf.folds(TODAY, 0, 180, lockbox=dt.date(2026, 9, 1), since=since, expanding=True)
    assert [f[1:] for f in grown] == [f[1:] for f in rolling]  # the same test months
    assert {f[0] for f in grown} == {since} and grown[-1][0] < rolling[-1][0]
    assert wf.expanding("user_data/strategies/system/SystemD.py")
    assert not wf.expanding(PRE)
    assert "SystemD" in wf.preregistered() and wf.tuning("SystemD", "user_data/strategies/system/SystemD.py", 1)["epochs"] == 0
