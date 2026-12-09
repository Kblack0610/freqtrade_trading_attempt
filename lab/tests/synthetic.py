"""Seeded random-walk candles for the tests that run a real backtest (test_golden, test_families, test_walkforward)."""

import datetime as dt

import numpy as np
import pandas as pd


def synthetic_candles(start: dt.datetime, end: dt.datetime, freq: str, seed: int = 11, vol: float = 0.012,
                      price: float = 30_000.0) -> pd.DataFrame:
    """Random-walk candles from start to end at freq, with wicks and a volume that varies, so volume signals fire."""
    date = pd.date_range(start, end, freq=freq, tz="UTC")
    rng = np.random.default_rng(seed)
    close = price * np.exp(np.cumsum(rng.normal(0, vol, len(date))))
    opn = np.r_[close[0], close[:-1]]
    wick = np.abs(rng.normal(0, vol / 3, len(date)))
    return pd.DataFrame({"date": date, "open": opn, "high": np.maximum(opn, close) * (1 + wick),
                         "low": np.minimum(opn, close) * (1 - wick), "close": close,
                         "volume": 10.0 * np.exp(rng.normal(0, 0.8, len(date)))})
