import datetime as dt

import numpy as np
import pandas as pd
import pytest

from lab.crypto import backfill, survivorship_bands as sb


@pytest.fixture
def disk(tmp_path, monkeypatch):
    monkeypatch.setattr(backfill, "RESULTS", tmp_path)
    sb._hourly.cache_clear()
    yield tmp_path
    sb._hourly.cache_clear()


def hourly(pair, start, hours, close, high, low, volume):
    dates = pd.date_range(start, periods=hours, freq="1h", tz="UTC")
    df = pd.DataFrame({"date": dates, "open": close, "high": high, "low": low, "close": close, "volume": volume})
    path = backfill.series_file("binanceus", pair, "1h")
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_feather(path)


def test_spread_estimate_reads_a_bid_ask_bounce_as_its_spread_and_flat_bars_as_none():
    s = 0.01
    rng = np.random.default_rng(1)
    close = 100 * np.exp(rng.choice([-s / 2, s / 2], 500))
    bars = pd.DataFrame({"close": close, "high": 100 * np.exp(s / 2), "low": 100 * np.exp(-s / 2)})
    assert sb.spread_estimate(bars) == pytest.approx(s)
    assert sb.spread_estimate(pd.DataFrame({"close": [5.0] * 10, "high": 5.0, "low": 5.0})) == 0.0
    assert np.isnan(sb.spread_estimate(bars.head(1)))


def test_liquidity_is_the_median_daily_quote_volume_over_the_month_days_with_candles(disk):
    # 3 days at 1000 base a day (close 2.0 -> 2000 quote), then 2 days at 10x, all inside November
    hourly("THIN/USDT", "2026-11-01", 72, 2.0, 2.0, 2.0, 1000 / 24)
    df = pd.read_feather(backfill.series_file("binanceus", "THIN/USDT", "1h"))
    extra = df.assign(date=df["date"] + pd.Timedelta(days=3), volume=10000 / 24).head(48)
    pd.concat([df, extra], ignore_index=True).to_feather(backfill.series_file("binanceus", "THIN/USDT", "1h"))
    q = sb.liquidity("binanceus", "THIN/USDT", dt.date(2026, 11, 1), dt.date(2026, 12, 1))
    assert q["volume"] == pytest.approx(2000.0), "median of 3 x 2000 and 2 x 20000, days without candles left out"
    assert q["spread"] == 0.0
    assert sb.liquidity("binanceus", "THIN/USDT", dt.date(2026, 12, 1), dt.date(2027, 1, 1)) == {"volume": None,
                                                                                                 "spread": None}
    assert sb.liquidity("binanceus", "NONE/USDT", dt.date(2026, 11, 1), dt.date(2026, 12, 1))["volume"] is None


def test_tag_bands_each_trade_and_marks_fillable_only_liquid_tight_live_pairs():
    liq = {"BTC/USDT": {"volume": 2e6, "spread": 0.002}, "THIN/USDT": {"volume": 5e3, "spread": 0.002},
           "WIDE/USDT": {"volume": 2e6, "spread": 0.02}, "GONE/USDT": {"volume": 2e6, "spread": 0.002}}
    t = sb.tag([("BTC/USDT", 0.01), ("THIN/USDT", 0.05), ("WIDE/USDT", 0.03), ("GONE/USDT", -0.4), ("X/USDT", 0.0)],
               liq, {"GONE/USDT"})
    assert [x["fillable"] for x in t] == [True, False, False, False, False]
    assert [x["volume"] for x in t] == [">=1M", "<10k", ">=1M", ">=1M", "no candles"]
    assert [x["spread"] for x in t] == ["<0.3%", "<0.3%", ">=1.2%", "<0.3%", "no candles"]
    assert [x["delisting"] for x in t] == [False, False, False, True, False]


def test_split_measures_the_gap_against_every_whitelist_trade_and_on_fillable_pairs():
    liq = {"BTC/USDT": {"volume": 2e6, "spread": 0.002}, "THIN/USDT": {"volume": 5e3, "spread": 0.02}}
    uni = sb.tag([("BTC/USDT", 0.0), ("THIN/USDT", 0.06), ("THIN/USDT", 0.06)], liq, set())
    white = sb.tag([("BTC/USDT", 0.01)], liq, set())
    r = sb.band_gaps(uni, white, [0.01, 0.01])
    assert r["gap_all"]["gap"] == pytest.approx(0.04 - 0.01)
    assert r["gap_fillable"] == {"universe_trades": 1, "universe_mean": 0.0, "gap": pytest.approx(-0.01)}
    thin = next(b for b in r["volume"] if b["band"] == "<10k")
    assert thin["universe_share_of_sum"] == pytest.approx(1.0) and thin["whitelist_trades"] == 0
    assert r["whitelist_trades"] == 2 and r["whitelist_dated"] == 1
    assert "| +0.0300 | 1 of 3 | -0.0100 | 100% |" in sb.markdown({"S": {"folds": 1, **r}})
