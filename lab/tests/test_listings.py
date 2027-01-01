import datetime as dt
import time

import pandas as pd
import pytest

from lab.crypto import backfill, listings

UTC = dt.timezone.utc


def ts(*a):
    return dt.datetime(*a, tzinfo=UTC)


def ms(d):
    return int(d.timestamp() * 1000)


SRM = ("SRMUSDT", ts(2022, 9, 2), ts(2022, 12, 21, 23))
BTC = ("BTCUSDT", ts(2019, 9, 1), ts(2026, 11, 27))


class FakeApi:
    """exchangeInfo plus 1h klines for the symbols above; a USD pair and a non-listed status are in the info."""

    def __init__(self):
        self.calls = []

    def get(self, path, params=None, label=None):
        self.calls.append((path, params))
        if path == "/exchangeInfo":
            return {"symbols": [
                {"symbol": "SRMUSDT", "baseAsset": "SRM", "quoteAsset": "USDT", "status": "BREAK"},
                {"symbol": "BTCUSDT", "baseAsset": "BTC", "quoteAsset": "USDT", "status": "TRADING"},
                {"symbol": "BTCUSD", "baseAsset": "BTC", "quoteAsset": "USD", "status": "TRADING"},
                {"symbol": "XUSDT", "baseAsset": "X", "quoteAsset": "USDT", "status": "HALT"},
                {"symbol": "NOKLINE", "baseAsset": "NO", "quoteAsset": "USDT", "status": "BREAK"}]}
        _, first, last = {"SRMUSDT": SRM, "BTCUSDT": BTC}.get(params["symbol"], (None, None, None))
        if first is None:
            return []
        if "startTime" in params and params["limit"] == 1 and params["startTime"] == 0:
            return [[ms(first)]]
        if params["limit"] == 1:
            return [[ms(last)]]
        step = 3600 * 1000
        n = min(params["limit"], (params["endTime"] - params["startTime"]) // step + 1)
        return [[params["startTime"] + i * step, "1", "1", "1", "1", "1"] for i in range(n)]


@pytest.fixture
def api(monkeypatch):
    fake = FakeApi()
    monkeypatch.setattr(listings, "API", fake)
    return fake


def test_months_span_the_window():
    assert listings.months(SRM[1], SRM[2]) == [dt.date(2022, m, 1) for m in (9, 10, 11, 12)]


def test_symbols_keep_usdt_trading_and_break(api):
    assert [s["pair"] for s in listings.symbols()] == ["SRM/USDT", "BTC/USDT", "NO/USDT"]


def test_refresh_puts_srm_in_2022_10_and_not_2023_01(conn, api):
    found, failed = listings.refresh(conn)
    assert set(found) == {"SRM/USDT", "BTC/USDT"}, "a symbol with no candles has no window"
    assert "SRM/USDT" in listings.listed_in(conn, dt.date(2022, 10, 15))
    assert "SRM/USDT" not in listings.listed_in(conn, dt.date(2023, 1, 1))
    assert "BTC/USDT" in listings.listed_in(conn, dt.date(2023, 1, 1))
    first, last = conn.execute("SELECT first_ts, last_ts FROM pair_windows WHERE pair = 'SRM/USDT'").fetchone()
    assert (first, last) == SRM[1:]


@pytest.fixture
def universe(monkeypatch, tmp_path):
    monkeypatch.setattr(backfill, "RESULTS", tmp_path)
    monkeypatch.setattr(listings, "UNIVERSE_TIMEFRAMES", ["1h"])
    monkeypatch.setattr(listings, "UNIVERSE_FROM", "20261101")


def test_universe_candles_run_over_each_window_and_are_not_refetched(conn, api, universe):
    found, failed = listings.refresh(conn)
    assert listings.backfill_universe(conn, found, ["1h"])
    df = pd.read_feather(backfill.series_file("binanceus", "SRM/USDT", "1h"))
    assert df["date"].min() == SRM[1] and df["date"].max() == SRM[2], "a delisted pair: its whole window"
    df = pd.read_feather(backfill.series_file("binanceus", "BTC/USDT", "1h"))
    assert df["date"].min() == ts(2026, 11, 1) and df["date"].max() == BTC[2], "a live pair: from UNIVERSE_FROM"
    cov = dict((r[0], r[1:]) for r in conn.execute(
        "SELECT pair, first_ts, last_ts, oldest_reached FROM data_coverage WHERE exchange = 'binanceus'"))
    assert cov == {"SRM/USDT": (SRM[1], SRM[2], True), "BTC/USDT": (ts(2026, 11, 1), BTC[2], False)}

    api.calls.clear()
    assert listings.backfill_universe(conn, found, ["1h"])
    assert not [c for c in api.calls if c[1].get("limit") == listings.PAGE], "complete on disk: nothing fetched"


def test_a_series_on_disk_fetches_only_its_tail(conn, api, universe):
    found, failed = listings.refresh(conn)
    listings.backfill_universe(conn, found, ["1h"])
    later = BTC[2] + dt.timedelta(hours=5)
    api.calls.clear()
    assert listings.backfill_universe(conn, {**found, "BTC/USDT": (BTC[1], later)}, ["1h"])
    pages = [c[1] for c in api.calls if c[1].get("limit") == listings.PAGE]
    assert [p["startTime"] for p in pages] == [ms(BTC[2])]
    assert pd.read_feather(backfill.series_file("binanceus", "BTC/USDT", "1h"))["date"].max() == later


def test_a_spent_budget_starts_no_series_and_is_not_a_failure(conn, api, universe):
    found, failed = listings.refresh(conn)
    assert listings.backfill_universe(conn, found, ["1h"], stop_at=time.monotonic() - 1)
    assert not backfill.series_file("binanceus", "SRM/USDT", "1h").exists()
    assert not backfill.series_file("binanceus", "BTC/USDT", "1h").exists()


def test_first_fill_left_reaches_zero_while_live_tails_wait(conn, api, universe, capsys, monkeypatch):
    monkeypatch.setattr(listings.time, "monotonic", lambda: 10)
    found, _ = listings.refresh(conn)
    assert listings.backfill_universe(conn, found, ["1h"], stop_at=10)
    assert "2 first-fill left, 0 tail left" in capsys.readouterr().out

    assert listings.backfill_universe(conn, found, ["1h"])
    later = BTC[2] + dt.timedelta(hours=5)
    found["BTC/USDT"] = (BTC[1], later)
    api.calls.clear()
    assert listings.backfill_universe(conn, found, ["1h"], stop_at=10)
    assert "0 first-fill left, 1 tail left" in capsys.readouterr().out
    assert not api.calls, "a spent budget leaves the live tail for the next run"

    assert listings.backfill_universe(conn, found, ["1h"])
    assert "0 first-fill left, 0 tail left" in capsys.readouterr().out
    assert pd.read_feather(backfill.series_file("binanceus", "BTC/USDT", "1h"))["date"].max() == later


def test_a_timeframe_floor_skips_a_series_that_ended_before_it(conn, api, universe, monkeypatch):
    monkeypatch.setattr(backfill, "PREPEND_FLOORS", {"1h": "20240101"})
    assert listings.backfill_universe(conn, listings.refresh(conn)[0], ["1h"])
    assert not backfill.series_file("binanceus", "SRM/USDT", "1h").exists()


def test_an_unreadable_symbol_keeps_its_old_rows(conn, api, monkeypatch):
    listings.refresh(conn)
    real = listings.window
    monkeypatch.setattr(listings, "window", lambda sym: (_ for _ in ()).throw(OSError("down")) if sym == "SRMUSDT" else real(sym))
    found, failed = listings.refresh(conn)
    assert failed == ["SRM/USDT"] and set(found) == {"BTC/USDT"}
    assert "SRM/USDT" in listings.listed_in(conn, dt.date(2022, 10, 15)), "its months were not wiped"


def test_a_postgres_restart_during_any_write_does_not_fail_the_run(conn, api, universe, monkeypatch, restarting):
    """2027-01-01: Postgres restarted 30 min into the hourly run, and the coverage write failed the whole Job."""
    monkeypatch.setattr(listings, "Reconnecting", restarting)
    monkeypatch.setattr(backfill, "TIMEFRAMES", ["1h"])
    monkeypatch.setattr(listings, "CLOSES_TIMEFRAME", "1h")
    assert listings.main() == 0
    assert restarting.cuts == 4, "the windows, the coverage and each pair's closes lost their connection once"
    for table in ("pair_windows", "data_coverage", "pair_closes"):
        pairs = conn.execute(f"SELECT DISTINCT pair FROM {table} WHERE exchange = 'binanceus' ORDER BY 1").fetchall()
        assert pairs == [("BTC/USDT",), ("SRM/USDT",)], table
