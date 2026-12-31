import datetime as dt

import pandas as pd
import pytest
from psycopg.types.json import Jsonb

from lab.crypto import analyze, backfill, snapshot, survivorship, walkforward

UTC = dt.timezone.utc


def ts(*a):
    return dt.datetime(*a, tzinfo=UTC)


def candles(pair, start, end, tf="1h", gap=None):
    """A feather series for pair from start to end (exclusive), with `gap` (start, end) left out."""
    dates = pd.date_range(start, end, freq=tf.replace("m", "min"), inclusive="left", tz="UTC")
    if gap:
        dates = dates[(dates < gap[0]) | (dates >= gap[1])]
    df = pd.DataFrame({"date": dates, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0})
    path = backfill.series_file("binanceus", pair, tf)
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_feather(path)


@pytest.fixture
def disk(tmp_path, monkeypatch):
    monkeypatch.setattr(backfill, "RESULTS", tmp_path)
    survivorship._dates.cache_clear()
    yield tmp_path
    survivorship._dates.cache_clear()


NOV, DEC = dt.date(2026, 11, 1), dt.date(2026, 12, 1)
FEB, MAR, APR = dt.date(2026, 2, 1), dt.date(2026, 3, 1), dt.date(2026, 4, 1)


def test_coverage_counts_each_pairs_candles_over_its_listed_part_of_the_month(disk):
    candles("BTC/USDT", ts(2026, 10, 1), ts(2026, 12, 2))
    candles("SRM/USDT", ts(2026, 11, 1), ts(2026, 11, 11), gap=(ts(2026, 11, 3), ts(2026, 11, 4)))
    listed = [("BTC/USDT", ts(2019, 9, 1), ts(2026, 12, 5)), ("SRM/USDT", ts(2026, 11, 1), ts(2026, 11, 10, 23)),
              ("GONE/USDT", ts(2026, 11, 20), ts(2026, 11, 30, 23))]
    cov = survivorship.coverage("binanceus", "1h", NOV, DEC, listed)
    assert cov["pairs"] == {"BTC/USDT": 720, "SRM/USDT": 240 - 24}, "SRM only over its 10 listed days, less its gap"
    assert cov["expected"] == 720 + 240 + 264 and cov["listed"] == 3
    assert cov["coverage"] == pytest.approx((720 + 216) / (720 + 240 + 264))


def test_overlay_keeps_delisted_markets_in_the_universes_quote():
    o = survivorship.overlay(["SRM/USDT", "BTC/USDT"])
    assert o == {"stake_currency": "USDT", "exchange": {"pair_whitelist": ["BTC/USDT", "SRM/USDT"]},
                 "pairlists": [{"method": "StaticPairList", "allow_inactive": True}]}
    with pytest.raises(ValueError):
        survivorship.overlay(["BTC/USDT", "BTC/USD"])


def test_summarize_keeps_every_force_exit_and_counts_the_delistings():
    trades = pd.DataFrame({"pair": ["BTC/USDT", "SRM/USDT", "BTC/USDT", "ETH/USDT"],
                           "exit_reason": ["roi", "force_exit", "force_exit", "stop_loss"],
                           "profit_ratio": [0.02, -0.5, 0.01, -0.03],
                           "open_date": [ts(2026, 11, 4), ts(2026, 11, 9), ts(2026, 11, 29), ts(2026, 11, 1)],
                           "close_date": [ts(2026, 11, 5), ts(2026, 11, 10), ts(2026, 11, 30), ts(2026, 11, 2)]})
    out = survivorship.summarize({"trades": trades}, {"SRM/USDT"})
    assert out["returns"] == [-0.03, 0.02, -0.5, 0.01] and out["trades"] == 4 and out["delisting_exits"] == 1
    assert out["expectancy"] == pytest.approx(-0.125)
    assert [(p, r) for p, _, _, r in out["dated"]] == [("ETH/USDT", -0.03), ("BTC/USDT", 0.02), ("SRM/USDT", -0.5),
                                                       ("BTC/USDT", 0.01)]
    assert out["dated"][0][1:3] == (ts(2026, 11, 1).isoformat(), ts(2026, 11, 2).isoformat()), "JSON-safe dates"


class FakeRunner:
    def __init__(self, ret=0.01):
        self.calls, self.ret = [], ret

    def has(self, file):
        return (analyze.REPO / file).is_file()

    def rerun(self, strategy, file, exchange, fold, params, pairs):
        self.calls.append((strategy, fold[1], sorted(pairs)))
        trades = pd.DataFrame({"pair": sorted(pairs), "exit_reason": "roi", "profit_ratio": self.ret,
                               "close_date": [ts(2026, 3, 2)] * len(pairs)})
        return {"ok": True, "error": None, "trades": trades}


@pytest.fixture
def lab(conn, disk, monkeypatch):
    """Strategy S on binanceus with tuned folds for 2026-02 and 2026-03 (before the lockbox), and a universe of BTC (live) and
    SRM (delisted 03-10); only BTC has 1h candles until a test writes SRM's."""
    monkeypatch.setattr(analyze, "WORKERS", 1)
    monkeypatch.setattr(analyze, "REPO", disk)
    (disk / "s.py").write_text("class S: pass\n")
    conn.execute("INSERT INTO strategies (name, file, file_hash, timeframe) VALUES ('S', 's.py', 'h', '1h')")
    for start, end in ((FEB, MAR), (MAR, APR)):
        conn.execute("INSERT INTO walkforward (strategy, exchange, fold_start, train_start, test_end, cache_key, ok, params) "
                     "VALUES ('S', 'binanceus', %s, %s, %s, 'k', true, %s)",
                     (start, start - dt.timedelta(days=180), end, Jsonb({"buy": {"x": 1}})))
    for pair, status, first, last in (("BTC/USDT", "TRADING", ts(2019, 9, 1), ts(2026, 12, 5)),
                                      ("SRM/USDT", "BREAK", ts(2026, 1, 1), ts(2026, 3, 10, 23))):
        conn.execute("INSERT INTO pair_windows (exchange, pair, status, first_ts, last_ts) VALUES ('binanceus', %s, %s, %s, %s)",
                     (pair, status, first, last))
        for month in (FEB, MAR):
            conn.execute("INSERT INTO pair_listings (exchange, month, pair) VALUES ('binanceus', %s, %s)", (month, pair))
    candles("BTC/USDT", ts(2026, 1, 1), ts(2026, 4, 2))
    return conn


def stored(conn):
    return dict(conn.execute("SELECT fold_start, survivorship FROM walkforward ORDER BY fold_start").fetchall())


def test_a_fold_under_the_coverage_bar_is_stored_without_a_backtest(lab):
    runner = FakeRunner()
    out = survivorship.run(lab, runner)
    assert runner.calls == [] and out == {"survivorship_run": 2, "survivorship_failed": 0, "survivorship_left": 0}
    doc = stored(lab)[MAR]
    assert not doc["ok"] and doc["error"].startswith("not run: coverage") and doc["candles"] == {"BTC/USDT": 744}
    assert doc["listed"] == 2 and doc["expected"] == 744 + 240


def test_a_covered_fold_reruns_over_its_universe_then_waits_for_new_candles(lab):
    candles("SRM/USDT", ts(2026, 1, 1), ts(2026, 3, 11))
    runner = FakeRunner()
    survivorship.run(lab, runner)
    assert sorted(runner.calls) == [("S", FEB, ["BTC/USDT", "SRM/USDT"]), ("S", MAR, ["BTC/USDT", "SRM/USDT"])]
    doc = stored(lab)[MAR]
    assert doc["ok"] and doc["coverage"] == 1.0 and doc["trades"] == 2 and doc["returns"] == [0.01, 0.01]

    runner.calls.clear()
    assert survivorship.run(lab, runner)["survivorship_run"] == 0 and runner.calls == [], "same candles, same settings"

    candles("BTC/USDT", ts(2026, 1, 1), ts(2026, 4, 2), gap=(ts(2026, 3, 20), ts(2026, 3, 21)))
    survivorship._dates.cache_clear()
    survivorship.run(lab, runner)
    assert [c[1] for c in runner.calls] == [MAR], "only the fold whose candles changed"


def test_a_spent_budget_starts_no_rerun(lab):
    candles("SRM/USDT", ts(2026, 1, 1), ts(2026, 3, 11))
    runner = FakeRunner()
    out = survivorship.run(lab, runner, stop_at=0)
    assert runner.calls == [] and out["survivorship_left"] == 2 and all(v is None for v in stored(lab).values())


def test_only_the_newest_folds_rerun(lab, monkeypatch):
    real = survivorship.core_config.load_config
    monkeypatch.setattr(survivorship.core_config, "load_config",
                        lambda: (cfg := real()) | {"confidence": {**cfg["confidence"], "survivorship_folds": 1}})
    survivorship.run(lab, FakeRunner())
    assert [k for k, v in stored(lab).items() if v] == [MAR]


def test_a_fold_that_reruns_in_the_walk_forward_loses_its_survivorship_result(lab):
    lab.execute("UPDATE walkforward SET survivorship = '{\"ok\": true}'")
    task = {"name": "S", "exchange": "binanceus", "fold": (dt.date(2025, 9, 1), MAR, APR), "key": "k2", "candles": "c",
            "seed": 1, "attempts": 0, "tune": {"spaces": "default", "epochs": 1, "sampler": "x"}}
    walkforward.store(lab, task, {"ok": False, "error": "boom"})
    assert stored(lab) == {FEB: {"ok": True}, MAR: None}


def test_a_walk_forward_pod_fetches_only_the_whitelist_and_informative_series():
    stems = {"binanceus": {"BTC_USD", "ETH_USD"}}
    assert snapshot.wanted("binanceus/BTC_USD-5m.feather", ["binanceus"], stems)
    assert not snapshot.wanted("binanceus/BTC_USDT-5m.feather", ["binanceus"], stems), "a universe series stays on the PVC"
    assert not snapshot.wanted("okx/BTC_USDT-5m.feather", ["binanceus"], stems)
    assert snapshot.wanted("okx/BTC_USDT-5m.feather", [], stems), "an exchange stems does not name is fetched whole"


def test_a_strategy_without_a_file_is_not_rerun(lab, disk, capsys):
    candles("SRM/USDT", ts(2026, 1, 1), ts(2026, 3, 11))
    (disk / "s.py").unlink()
    runner = FakeRunner()
    out = survivorship.run(lab, runner)
    assert runner.calls == [] and out["survivorship_run"] == 0
    assert all(v is None for v in stored(lab).values())
    assert "1 strategies the table lists have no file in this image" in capsys.readouterr().out


def test_a_stored_backtest_failure_is_retried(lab, monkeypatch):
    candles("SRM/USDT", ts(2026, 1, 1), ts(2026, 3, 11))
    runner = FakeRunner()
    with monkeypatch.context() as patch:
        patch.setattr(runner, "rerun", lambda *a: {"ok": False, "error": "backtest failed"})
        assert survivorship.run(lab, runner)["survivorship_failed"] == 2
    assert all(not v["ok"] for v in stored(lab).values())
    assert survivorship.run(lab, runner)["survivorship_run"] == 2
    assert len(runner.calls) == 2 and all(v["ok"] for v in stored(lab).values())


def test_a_coverage_skip_is_cached(lab):
    runner = FakeRunner()
    assert survivorship.run(lab, runner)["survivorship_run"] == 2
    assert survivorship.run(lab, runner)["survivorship_run"] == 0
    assert runner.calls == []
