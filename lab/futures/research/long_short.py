"""What the long-short research strategies share (CarverLongShort.py, DonchianLongShort.py): daily candles both ways
at 1x, entries and exits set by the class's own signals, and a stake of the volatility scale times the class's share."""


class LongShort:
    """A mixin, so each subclass is its own IStrategy for freqtrade and lab/crypto/families.toml. A subclass gives
    `with_signals` (the dataframe with its enter, exit and `scale` columns) and `stake_share` (last row, side)."""

    INTERFACE_VERSION = 3
    timeframe = "1d"
    can_short = True

    def with_signals(self, dataframe):
        raise NotImplementedError

    def stake_share(self, last, side: str) -> float:
        raise NotImplementedError

    def populate_indicators(self, dataframe, metadata):
        return self.with_signals(dataframe)

    def populate_entry_trend(self, dataframe, metadata):
        return dataframe

    def populate_exit_trend(self, dataframe, metadata):
        return dataframe

    def custom_stake_amount(self, pair, current_time, current_rate, proposed_stake, min_stake, max_stake,
                            leverage, entry_tag, side, **kwargs):
        df, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        if df.empty:
            return proposed_stake
        last = df.iloc[-1]
        return min(max(proposed_stake * float(last["scale"]) * float(self.stake_share(last, side)), min_stake or 0.0), max_stake)

    def leverage(self, pair, current_time, current_rate, proposed_leverage, max_leverage, entry_tag, side, **kwargs):
        return 1.0
