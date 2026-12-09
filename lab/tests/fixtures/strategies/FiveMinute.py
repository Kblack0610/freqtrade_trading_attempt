"""A 5m strategy with no hyperopt parameters, for the walk-forward fold tests (the retired Strategy001's rules)."""

import freqtrade.vendor.qtpylib.indicators as qtpylib
import talib.abstract as ta
from pandas import DataFrame

from freqtrade.strategy import IStrategy


class FiveMinute(IStrategy):
    INTERFACE_VERSION = 3
    timeframe = "5m"
    minimal_roi = {"60": 0.01, "30": 0.03, "20": 0.04, "0": 0.05}
    stoploss = -0.10

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        for n in (20, 50, 100):
            dataframe[f"ema{n}"] = ta.EMA(dataframe, timeperiod=n)
        ha = qtpylib.heikinashi(dataframe)
        dataframe["ha_open"], dataframe["ha_close"] = ha["open"], ha["close"]
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe.loc[qtpylib.crossed_above(dataframe["ema20"], dataframe["ema50"])
                      & (dataframe["ha_close"] > dataframe["ema20"]) & (dataframe["ha_open"] < dataframe["ha_close"]),
                      "enter_long"] = 1
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe.loc[qtpylib.crossed_above(dataframe["ema50"], dataframe["ema100"])
                      & (dataframe["ha_close"] < dataframe["ema20"]) & (dataframe["ha_open"] > dataframe["ha_close"]),
                      "exit_long"] = 1
        return dataframe
