"""lab/events/research/news_latency.py: the coin match, the declustering and the move test on synthetic 1m candles."""

import datetime as dt

import numpy as np

from lab.events.research import news_latency as nl

T0 = dt.datetime(2026, 12, 1, 12, 0, 30, tzinfo=dt.timezone.utc)


def tape(jump_at: int | None) -> dict[int, float]:
    """Candle closes from 3 hours before T0's minute: a +-0.01% zigzag, plus a 2% jump from candle `jump_at` on."""
    open0 = int(T0.timestamp()) // 60 * 60
    out = {}
    for i in range(-180, 120):
        px = 100.0 * (1 + (1e-4 if i % 2 else -1e-4))
        if jump_at is not None and i >= jump_at:
            px *= 1.02
        out[open0 + 60 * i] = px
    return out


def test_mentions_names_each_coin_once_and_skips_words():
    assert nl.mentions("Bitcoin and BTC fall as ETH holds") == ["BTC", "ETH"]
    assert nl.mentions("a solar ether of sol") == []


def test_decluster_keeps_one_item_per_window():
    ev = [(T0 + dt.timedelta(minutes=m), "bluesky") for m in (0, 5, 29, 30, 31, 70)]
    assert [e[0] for e in nl.decluster(ev)] == [T0, T0 + dt.timedelta(minutes=30), T0 + dt.timedelta(minutes=70)]


def test_latency_is_the_close_of_the_first_candle_that_moved():
    ok, sec = nl.latency(tape(3), T0)
    assert ok and sec == 4 * 60 - 30  # candle 3 closes 4 minutes after its open, T0 sits 30 s into candle 0


def test_flat_tape_is_measurable_with_no_move():
    assert nl.latency(tape(None), T0) == (True, None)


def test_a_gap_in_the_candles_is_not_measurable():
    closes = tape(None)
    del closes[int(T0.timestamp()) // 60 * 60 - 600]
    assert nl.latency(closes, T0) == (False, None)


def test_measure_pairs_each_item_with_its_placebo():
    closes = tape(3)
    shifted = {k - 7 * 86400: v for k, v in tape(None).items()}  # a flat tape 7 days earlier
    rows = nl.pair_with_placebo({"BTC": [(T0, "bluesky")]}, {"BTC": {**closes, **shifted}})
    assert rows == [{"coin": "BTC", "source": "bluesky", "t0": T0.isoformat(), "seconds": 210.0, "placebo_seconds": None}]
    s = nl.summarise(rows)["bluesky"]
    assert s["n"] == 1 and s["moved_share"] == 1.0 and s["placebo_share"] == 0.0 and s["median_s"] == 210.0
    assert np.isfinite(s["share_diff_se"])
