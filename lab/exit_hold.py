"""Keep a league bot's open exit order resting until `unfilledtimeout` (tr-554).

Freqtrade 2026.10 re-evaluates a trade's exits once per candle per exit reason (`_exit_reason_cache`, its ttl one
timeframe). Each pass calls `execute_trade_exit`, and when the limit price moved, `handle_similar_open_order`
cancels the open exit with reason REPLACE and places a new one. A replace never counts toward
`unfilledtimeout.exit_timeout_count`, so a 1m bot re-pegged one exit 129 times in 3 hours (scalp trade 742).

`ExitHold` is a strategy mixin (`class BinHV45(ExitHold, EntryInputs, IStrategy)`). Its `confirm_trade_exit` refuses
a new exit while the trade has an open exit order, so the order rests until `unfilledtimeout` cancels it, and
`exit_timeout_count` (3, `user_data/config.base.json`) bounds the re-pegs. Freqtrade then places the emergency exit,
after the cancel, so the trade has no open exit order and the mixin lets it through. A liquidation or partial exit
never asks `confirm_trade_exit`. Backtests and hyperopt skip the hold, so their results are unchanged.
"""


class ExitHold:
    """Strategy mixin: list it before IStrategy (and before EntryInputs) so its confirm_trade_exit runs."""

    def confirm_trade_exit(self, pair, trade, order_type, amount, rate, time_in_force, exit_reason, current_time,
                           **kwargs) -> bool:
        from freqtrade.enums import RunMode

        if (self.dp.runmode in (RunMode.DRY_RUN, RunMode.LIVE)
                and trade.select_order(trade.exit_side, True) is not None):
            return False
        return super().confirm_trade_exit(pair, trade, order_type, amount, rate, time_in_force, exit_reason,
                                          current_time, **kwargs)
