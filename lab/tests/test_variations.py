import numpy as np
import pandas as pd

from lab.crypto import analyze, variations
from lab.tests.test_analyze import TODAY, FakeRunner, one, strat, lab  # noqa: F401


def walk(n: int, seed: int, drift: float = 0.001) -> pd.Series:
    rng = np.random.default_rng(seed)
    days = pd.date_range("2025-01-01", periods=n, freq="D").date
    return pd.Series(100 * np.exp(np.cumsum(rng.normal(drift, 0.03, n))), index=days)


def test_the_nightly_analysis_writes_one_daily_series_per_ewmac_variation(lab, tmp_path):
    from freqtrade.misc import pair_to_filename

    (tmp_path / "data" / "binanceus").mkdir(parents=True)
    for i, pair in enumerate(sorted(analyze.whitelist("binanceus"))):
        close = walk(700, i)
        pd.DataFrame({"date": pd.to_datetime(close.index, utc=True), "close": close.to_numpy()}).to_feather(
            tmp_path / "data" / "binanceus" / f"{pair_to_filename(pair)}-1d.feather")
        lab.execute("INSERT INTO data_coverage (exchange, pair, timeframe, first_ts, last_ts, rows, oldest_reached) "
                    "VALUES ('binanceus', %s, '1d', '2025-01-01', now(), 700, true)", (pair,))
    assert analyze.main(FakeRunner([strat("Good")]), TODAY) == 0
    assert one(lab, "SELECT array_agg(DISTINCT variation ORDER BY variation) FROM variation_daily") == ["16:64", "32:128", "64:256"]
    for v in ("16:64", "32:128", "64:256"):
        assert one(lab, "SELECT count(*) FROM variation_daily WHERE variation = %s AND exchange = 'binanceus'", v) > 300
        assert one(lab, "SELECT count(DISTINCT ret) FROM variation_daily WHERE variation = %s", v) > 100
    assert one(lab, "SELECT count(*) FROM variation_daily WHERE exchange = 'coinbase'") == 0
    assert one(lab, "SELECT raw->'variations' FROM runs WHERE kind = 'analysis'") == ["16:64", "32:128", "64:256"]
    assert one(lab, "SELECT count(*) FROM strategy_daily WHERE strategy LIKE '%%:%%'") == 0


def test_a_variation_day_reads_only_the_days_before_it():
    """Negative control: a crash on the last day moves that day's return, never an earlier one."""
    close = walk(400, 3)
    shocked = close.copy()
    shocked.iloc[-1] *= 0.5
    a = variations.pair_returns(close, 16, 0.2, 0.1, 1.3)
    b = variations.pair_returns(shocked, 16, 0.2, 0.1, 1.3)
    assert a.iloc[:-1].equals(b.iloc[:-1]) and a.iloc[-1] != b.iloc[-1]


def test_a_falling_market_leaves_a_long_only_variation_flat():
    close = pd.Series(100 * 0.99 ** np.arange(400), index=pd.date_range("2025-01-01", periods=400, freq="D").date)
    assert variations.pair_returns(close, 64, 0.2, 0.1, 1.3).tail(100).eq(0).all()
