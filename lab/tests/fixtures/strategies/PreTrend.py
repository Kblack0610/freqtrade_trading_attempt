"""A pre-registered rule with one declared parameter, for the walk-forward tests: hold BTC while yesterday's daily close
is above its 200-day mean, else cash. Never searched; the parameter exists only so the robustness replay can nudge it."""

from pandas import DataFrame

from freqtrade.strategy import IntParameter, IStrategy


class PreTrend(IStrategy):
    INTERFACE_VERSION = 3
    timeframe = "1d"
    can_short = False
    startup_candle_count = 240  # the longest mean a parameter nudge asks for, with room
    minimal_roi = {"0": 100}
    stoploss = -0.2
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
