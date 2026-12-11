"""A Donchian ensemble both ways, research only on futures candles. It lives outside
user_data/strategies so no job or bot finds it; lab/futures/research/bust.py runs it with measured funding."""

from pathlib import Path

import pandas as pd
from freqtrade.strategy import IStrategy

from lab.core import config as core_config
from lab import channels
from lab.core import risk
from lab.futures.research.long_short import LongShort

SPEC = core_config.load_config(Path(__file__).with_name("settings.toml"))["donchian"]


def signals(df: pd.DataFrame) -> pd.DataFrame:
    """Long while half the lookbacks break up, short while half break down; each leaves when none still does."""
    out = df.copy()
    up, down = (channels.donchian_score(df["close"], SPEC["lookbacks"], side) for side in (1, -1))
    out["scale"] = channels.vol_scale(df["close"], risk.book_vol_target(core_config.load_config()["risk"]), SPEC["bars_per_year"])
    out["score_long"], out["score_short"] = up, down
    ready = out["scale"].notna() & (df["volume"] > 0)
    out["enter_long"] = ((up >= SPEC["enter_at"]) & ready).astype(int)
    out["enter_short"] = ((down >= SPEC["enter_at"]) & ready).astype(int)
    out["exit_long"] = (up <= SPEC["exit_at"]).astype(int)
    out["exit_short"] = (down <= SPEC["exit_at"]).astype(int)
    return out


class DonchianLongShort(LongShort, IStrategy):
    startup_candle_count = SPEC["startup_candle_count"]
    stoploss = SPEC["stoploss"]
    minimal_roi = SPEC["minimal_roi"]

    def with_signals(self, dataframe):
        return signals(dataframe)

    def stake_share(self, last, side):
        return last["score_short"] if side == "short" else last["score_long"]
