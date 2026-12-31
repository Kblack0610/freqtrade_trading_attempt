-- tr-669: every filled order of a backtest trade, so a position held for months and resized on the way is marked to each
-- day's close and pays the fees of the orders it sent (lab/metrics.py marked_returns, order_costs). open_rate is the
-- average entry and close_rate the last exit, so neither gives a resized trade's profit before fees.
-- orders: [{"ts": fill time in ms, "entry": bool, "amount": coins, "price": rate}], oldest first.
-- The as-is chunks (overlay '') are a cache the nightly analysis runs again from the candles (428 chunks, under an hour of
-- backtests on 2026-12-30), and none kept its orders, so they go and the next analysis refills them. Overlay chunks have
-- had no writer since tr-606, so nothing would bring them back: they stay, with no orders, and no reader marks them.
DELETE FROM backtest_chunks WHERE overlay = '';
ALTER TABLE backtest_trades
    ADD COLUMN max_stake_amount double precision,
    ADD COLUMN fee_open double precision,
    ADD COLUMN fee_close double precision,
    ADD COLUMN orders jsonb;
