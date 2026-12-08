"""A strategy given a pair with almost no candles, as a survivorship rerun does for a pair listed or delisted inside
its test month, returns no entries instead of aborting the backtest (tr-583)."""

import importlib.util
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("talib")
pytest.importorskip("technical")

ROOT = Path(__file__).resolve().parents[2]


def strategy(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return getattr(mod, name)({})


def candles(n: int, tf: str = "4h") -> pd.DataFrame:
    rng = np.random.default_rng(0)
    close = 100 + rng.normal(0, 1, n).cumsum()
    return pd.DataFrame({"date": pd.date_range("2025-07-01", periods=n, freq=tf, tz="UTC"), "open": close,
                         "high": close + 1, "low": close - 1, "close": close, "volume": 10.0})


@pytest.mark.parametrize("n", [1, 5, 12])
def test_reinforced_average_strategy_survives_a_short_pair(n):
    s = strategy("user_data/strategies/berlinguyinca/ReinforcedAverageStrategy.py", "ReinforcedAverageStrategy")
    df = s.populate_entry_trend(s.populate_indicators(candles(n), {"pair": "NEW/USDT"}), {"pair": "NEW/USDT"})
    assert len(df) == n and df.get("enter_long", pd.Series(dtype=float)).fillna(0).sum() == 0


def test_reinforced_average_strategy_still_merges_the_long_sma():
    s = strategy("user_data/strategies/berlinguyinca/ReinforcedAverageStrategy.py", "ReinforcedAverageStrategy")
    df = s.populate_indicators(candles(12 * 60), {"pair": "BTC/USDT"})
    assert df[f"resample_{s.resample_interval}_sma"].notna().any()
