"""lab/system/survivorship.py and the daily closes it reads (lab/crypto/listings.py store_closes): the copy writes only
finished days and rewrites only a changed pair, the two books stop at the lockbox and differ by the delisted pairs, and
the gate passes and fails on its two conditions."""

import dataclasses
import datetime as dt

import numpy as np
import pandas as pd
import pytest

from lab.core import config
from lab.crypto import backfill, listings
from lab.system import store, survivorship as sv
from lab.system.instruments import load_registry

UTC = dt.timezone.utc
LOCKBOX = config.load_config()["lockbox"]["start"]
CONF = config.load_config()["confidence"]


# The coin template and the universe

def test_each_pair_is_traded_as_the_registry_trades_a_coin():
    reg = load_registry()
    template = sv.coin(reg)
    u = sv.universe(["ADA/USDT", "SRM/USDT"], template)
    srm = u.instruments["SRM/USDT"]
    assert (srm.asset_class, srm.can_short, srm.cost_bps, srm.funding_assumed) == \
        (template.asset_class, template.can_short, template.cost_bps, template.funding_assumed)
    assert srm.venue == "binanceus" and srm.symbol == "SRM/USDT" and srm.block == sv.BLOCK
    assert u.weights(["ADA/USDT", "SRM/USDT"]) == {"ADA/USDT": 0.5, "SRM/USDT": 0.5}
    assert sv.swap_symbol("ADA/USDT") == "ADA/USDT:USDT"


def test_coins_that_differ_have_no_template():
    reg = load_registry()
    btc = reg.instruments["BTC"]
    odd = dataclasses.replace(reg.instruments["ETH"], cost_bps=btc.cost_bps + 1)
    with pytest.raises(ValueError):
        sv.coin(dataclasses.replace(reg, instruments={**reg.instruments, "ETH": odd}))


# Coverage, returns and the gate

def test_coverage_counts_each_listed_day_and_a_pair_with_no_closes():
    d = pd.date_range("2025-01-01", "2025-01-10", freq="D")
    listed = sv.Listed(
        {"A/USDT": ("TRADING", dt.date(2025, 1, 1), dt.date(2025, 1, 10)),
         "B/USDT": ("BREAK", dt.date(2025, 1, 6), dt.date(2025, 1, 7)),
         "C/USDT": ("BREAK", dt.date(2025, 1, 1), dt.date(2025, 1, 3))},
        {"A/USDT": pd.Series(1.0, index=d[:8]), "B/USDT": pd.Series(1.0, index=d[5:7])})
    cov = sv.close_coverage(listed, dt.date(2025, 1, 1), dt.date(2025, 1, 11))
    assert cov == {"present": 10, "expected": 15, "share": 10 / 15}
    assert sv.close_coverage(listed, dt.date(2025, 1, 4), dt.date(2025, 1, 6))["expected"] == 2, "clipped to the span"


def test_daily_returns_start_on_the_first_held_day():
    rows = [(dt.date(2025, 1, 1), 100.0, 0.0, 0.0), (dt.date(2025, 1, 2), 100.0, 0.0, 50.0),
            (dt.date(2025, 1, 3), 110.0, 10.0, 50.0), (dt.date(2025, 1, 4), 99.0, -11.0, 0.0)]
    r = sv.book_returns(rows)
    assert list(r.index) == [dt.date(2025, 1, 2), dt.date(2025, 1, 3), dt.date(2025, 1, 4)]
    assert r.tolist() == pytest.approx([0.0, 0.1, -0.1])


def series(mean, n=400, seed=1):
    days = pd.date_range("2024-01-01", periods=n, freq="D").date
    return pd.Series(np.random.default_rng(seed).normal(mean, 0.01, n), index=days)


def test_the_gate_passes_on_a_positive_interval_and_full_coverage():
    g = sv.survivorship_verdict(series(0.01), series(0.012, seed=2), {"share": 0.95}, CONF)
    assert g["pass"] and "gap" in g["value"] and g["gate"] == "survivorship"


def test_the_gate_fails_under_the_coverage_bar_or_on_a_loss():
    assert not sv.survivorship_verdict(series(0.01), series(0.01), {"share": CONF["survivorship_min_coverage"] - 0.01}, CONF)["pass"]
    assert not sv.survivorship_verdict(series(-0.001), series(0.01), {"share": 1.0}, CONF)["pass"]
    assert not sv.survivorship_verdict(pd.Series(dtype=float), pd.Series(dtype=float), {"share": None}, CONF)["pass"]


# The copy from the volume

@pytest.fixture
def volume(monkeypatch, tmp_path):
    monkeypatch.setattr(backfill, "RESULTS", tmp_path)
    backfill.datadir("binanceus").mkdir(parents=True)


def write_daily(pair, start, closes):
    days = pd.date_range(start, periods=len(closes), freq="D", tz=UTC)
    df = pd.DataFrame({"date": days, "open": closes, "high": closes, "low": closes, "close": closes, "volume": 1.0})
    df.to_feather(backfill.series_file("binanceus", pair, "1d"))


def windows(conn, rows):
    conn.cursor().executemany("INSERT INTO pair_windows (exchange, pair, status, first_ts, last_ts) VALUES "
                              "('binanceus', %s, %s, %s, %s)", rows)


def test_store_closes_writes_finished_days_and_rewrites_only_a_changed_pair(conn, volume):
    t = dt.datetime(2026, 1, 1, tzinfo=UTC)
    windows(conn, [("BTC/USDT", "TRADING", t, t + dt.timedelta(days=4)), ("SRM/USDT", "BREAK", t, t + dt.timedelta(days=1)),
                   ("NOFILE/USDT", "BREAK", t, t)])
    write_daily("BTC/USDT", "2026-01-01", [1.0, 2.0, 3.0, 4.0, 5.0])
    write_daily("SRM/USDT", "2026-01-01", [9.0, 8.0])
    today = dt.date(2026, 1, 5)  # BTC's 2026-01-05 candle is still trading
    assert listings.store_closes(conn, today) == {"written": 2, "same": 0, "missing": 1}
    rows = conn.execute("SELECT pair, day, close FROM pair_closes ORDER BY pair, day").fetchall()
    assert [r for r in rows if r[0] == "BTC/USDT"][-1] == ("BTC/USDT", dt.date(2026, 1, 4), 4.0)
    assert len(rows) == 6

    assert listings.store_closes(conn, today) == {"written": 0, "same": 2, "missing": 1}
    write_daily("SRM/USDT", "2025-12-31", [7.0, 9.0, 8.0])  # the file reached further back
    assert listings.store_closes(conn, today)["written"] == 1
    assert conn.execute("SELECT min(day), count(*) FROM pair_closes WHERE pair = 'SRM/USDT'").fetchone() == \
        (dt.date(2025, 12, 31), 3)


def test_a_live_pair_fetches_its_whole_daily_window():
    first, last = dt.datetime(2019, 9, 23, tzinfo=UTC), dt.datetime(2026, 12, 1, tzinfo=UTC)
    got = dict(listings.series("TRADING", first, last, ["1h", "1d"]))
    assert got["1d"] == first, "1d from the pair's first candle"
    assert got["1h"] == pd.Timestamp(listings.UNIVERSE_FROM, tz="UTC").to_pydatetime(), "other timeframes from UNIVERSE_FROM"


# The two books against a database

def walk(seed, n, drift):
    return 10 * np.exp(np.cumsum(np.random.default_rng(seed).normal(drift, 0.04, n)))


def fill(conn, end=LOCKBOX + dt.timedelta(days=30)):
    """Three live pairs and one delisted 2025-12-31 after a long fall, with closes past the lockbox date too."""
    start = dt.date(2024, 1, 1)
    n = (end - start).days
    pairs = {"AAA/USDT": ("TRADING", n, 0.002), "BBB/USDT": ("TRADING", n, 0.001), "CCC/USDT": ("TRADING", n, -0.001),
             "DIE/USDT": ("BREAK", (dt.date(2025, 12, 31) - start).days + 1, -0.004)}
    rows, wins = [], []
    for k, (p, (status, m, drift)) in enumerate(pairs.items()):
        px = walk(k, m, drift)
        rows += [("binanceus", p, start + dt.timedelta(days=i), float(px[i])) for i in range(m)]
        wins.append((p, status, dt.datetime.combine(start, dt.time(), UTC),
                     dt.datetime.combine(start + dt.timedelta(days=m - 1), dt.time(), UTC)))
    windows(conn, wins)
    with conn.cursor().copy("COPY pair_closes (exchange, pair, day, close) FROM STDIN") as cp:
        for r in rows:
            cp.write_row(r)


def test_the_books_stop_at_the_lockbox_and_differ_by_the_delisted_pair(conn):
    fill(conn)
    results = sv.replay_books(conn)
    for book in sv.BOOKS:
        last = conn.execute("SELECT max(day) FROM system_daily WHERE book = %s", (book,)).fetchone()[0]
        assert last == LOCKBOX - dt.timedelta(days=1)
    held = {b: {r[0] for r in conn.execute("SELECT DISTINCT instrument FROM system_positions WHERE book = %s", (b,))}
            for b in sv.BOOKS}
    assert "DIE/USDT" in held[store.SURVIVORSHIP] and "DIE/USDT" not in held[store.SURVIVORS]
    assert results[store.SURVIVORSHIP].funding_days["assumed"] > 0, "no kucoin rate stored: the assumed rate, not zero"

    g = sv.stored_gate(conn)
    assert g["gate"] == "survivorship" and "closes cover 100.0% of listed days" in g["value"]

    sv.replay_books(conn)  # a rerun rewrites both books whole
    assert conn.execute("SELECT count(*) FROM system_daily WHERE book = %s", (store.SURVIVORS,)).fetchone()[0] == \
        len(results[store.SURVIVORS].daily)


def test_a_survivorship_row_past_the_lockbox_is_refused():
    with pytest.raises(store.LockboxError):
        store.check_lockbox(store.SURVIVORSHIP, [LOCKBOX])
