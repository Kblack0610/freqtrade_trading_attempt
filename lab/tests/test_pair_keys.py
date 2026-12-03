"""Cache keys carry the whitelist pairs a run leaves out because the venue no longer lists them (tr-503)."""

import datetime as dt

import pytest

from lab.crypto import analyze
from lab.crypto import walkforward as wf
from lab.tests.test_analyze import REPO

FOLD = (dt.date(2026, 4, 4), dt.date(2026, 10, 1), dt.date(2026, 11, 1))
TUNE = {"spaces": "default", "epochs": 150, "early_stop": 40, "sampler": "NSGAIIISampler"}
START, END = dt.date(2026, 5, 1), dt.date(2026, 6, 1)


@pytest.fixture(autouse=True)
def user_data(monkeypatch):
    monkeypatch.setattr(analyze, "USER_DATA", REPO / "user_data")


def keys():
    return (analyze.chunk_key("h", "kucoin", START, END, "v", "candles"),
            analyze.chunk_key("h", "kucoin", START, END, "v", "candles", {"stoploss": -0.1}),
            wf.fold_key("h", "kucoin", FOLD, "v", "candles", TUNE))


def test_a_venue_listing_every_pair_keeps_the_keys_stored_before_this_part():
    parts = ["h", analyze.config_digest("kucoin"), "v", "kucoin", str(START), str(END), "candles"]
    assert keys()[0] == analyze.sha256(analyze.json.dumps(parts, sort_keys=True).encode())
    assert keys()[1] == analyze.sha256(analyze.json.dumps(parts + [{"stoploss": -0.1}], sort_keys=True).encode())


def test_a_delisted_pair_changes_every_key_on_its_venue_only(monkeypatch):
    before = keys()
    other = analyze.chunk_key("h", "binanceus", START, END, "v", "candles")
    monkeypatch.setattr(analyze, "_load_dropped", lambda ex: ("XMR/USDT",) if ex == "kucoin" else ())
    monkeypatch.setattr(analyze, "_dropped", {})
    after = keys()
    assert all(a != b for a, b in zip(before, after)), "a run without XMR/USDT is not the stored one with it"
    assert analyze.chunk_key("h", "binanceus", START, END, "v", "candles") == other


def test_a_venue_whose_markets_fail_is_asked_once_and_raises_each_time(monkeypatch):
    calls = []

    def down(ex):
        calls.append(ex)
        raise ConnectionError("kucoin is down")

    monkeypatch.setattr(analyze, "_load_dropped", down)
    for _ in range(3):
        with pytest.raises(analyze.MarketsUnavailable, match="kucoin markets: ConnectionError"):
            analyze.dropped_pairs("kucoin")
    assert calls == ["kucoin"]
