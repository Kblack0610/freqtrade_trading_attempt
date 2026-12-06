"""The pre-registered candidate for the first real-money trade (tr-8 P3, docs/pipeline.md, The real-money bar): hold BTC
while yesterday's daily close is above its 200-day mean, else cash. It is the rule lab/crypto/book.py trend_filter
benchmarks, with the literature's 200 days. Walk-forward runs it as written and never tunes it (lab/crypto/suggest.toml
[preregistered]), so it is one trial. Long or flat, spot, BTC pairs only; the stop is for a crash between candles."""

from pandas import DataFrame

from freqtrade.strategy import IntParameter, IStrategy
from lab.exit_hold import ExitHold


class BtcTrend200(ExitHold, IStrategy):
    INTERFACE_VERSION = 3
    timeframe = "1d"
    can_short = False
    startup_candle_count = 240  # the longest mean a parameter nudge asks for, with room
    minimal_roi = {"0": 100}
    stoploss = -0.2
    # Fixed, never searched: a parameter only so the robustness replay can nudge it (lab/crypto/robustness.py).
    trend_days = IntParameter(100, 300, default=200, space="buy", optimize=False)

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["mean"] = dataframe["close"].rolling(self.trend_days.value).mean()
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        if metadata["pair"].split("/")[0] == "BTC":
            dataframe.loc[(dataframe["close"] > dataframe["mean"]) & (dataframe["volume"] > 0), "enter_long"] = 1
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe.loc[dataframe["close"] < dataframe["mean"], "exit_long"] = 1
        return dataframe
