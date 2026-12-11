"""Carver's slow and fast trend run both ways (AFTS 6 and 8, docs/carver-afts.md), research only on futures candles.
Long above a forecast of 0, short below it; settings in settings.toml [carver]. It lives outside user_data/strategies so no job or bot finds it; lab/futures/research/bust.py runs it with
measured funding (docs/short-bust.md). No buffer: Carver's AFTS 8 buffer needs position adjustment."""

from pathlib import Path

import pandas as pd
from freqtrade.strategy import IStrategy

from lab.core import config as core_config
from lab import channels, forecasts
from lab.core import risk
from lab.futures.research.long_short import LongShort

SETTINGS = core_config.load_config(Path(__file__).with_name("settings.toml"))["carver"]


def signals(df: pd.DataFrame, spec: dict) -> pd.DataFrame:
    """Long while the forecast is above 0, short while it is below; each side leaves when the sign turns.
    `weight` is the stake share: 1 for a flat rule, else |forecast| over its average of 10, at most 1."""
    out = df.copy()
    f = getattr(forecasts, spec["call"])(df["close"], **spec["args"])
    out["forecast"] = f
    out["scale"] = channels.vol_scale(df["close"], risk.book_vol_target(core_config.load_config()["risk"]), SETTINGS["bars_per_year"])
    out["weight"] = 1.0 if spec.get("size") == "flat" else (f.abs() / 10.0).clip(upper=1.0)
    ready = out["scale"].notna() & f.notna() & (df["volume"] > 0)
    out["enter_long"] = ((f > 0) & ready).astype(int)
    out["enter_short"] = ((f < 0) & ready).astype(int)
    out["exit_long"] = (f <= 0).astype(int)
    out["exit_short"] = (f >= 0).astype(int)
    return out


class LongShortRule(LongShort):
    """What both classes share beyond LongShort; a mixin, so each class below is its own IStrategy for freqtrade and lab/crypto/families.toml."""

    stoploss = SETTINGS["stoploss"]
    minimal_roi = SETTINGS["minimal_roi"]
    spec: dict = {}

    def with_signals(self, dataframe):
        return signals(dataframe, self.spec)

    def stake_share(self, last, side):
        return last["weight"]


class CarverLongShort64(LongShortRule, IStrategy):
    """AFTS 6: EWMAC(64, 256) both ways, stake by volatility alone."""
    spec = SETTINGS["Ewmac64"]
    # Two slow spans, so the 256-span average has settled before the first trade.
    startup_candle_count = 512


class CarverLongShort16(LongShortRule, IStrategy):
    """AFTS 8 without its buffer: EWMAC(16, 64) both ways, stake by its strength."""
    spec = SETTINGS["TrendStrength16"]
    startup_candle_count = 128
