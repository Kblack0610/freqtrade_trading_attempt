-- tr-609: range indexes for web/history.py, so a date-range read of the ledger (the fills view's open_date and
-- close_date, paper_orders.sent_at) does not scan paper_orders or bot_trades. lab/migrate.py runs each file in a
-- transaction, so these cannot be CONCURRENTLY; both tables build in seconds. Revert is DROP INDEX.
CREATE INDEX paper_orders_sent_at ON paper_orders (sent_at);
CREATE INDEX paper_orders_settled_at ON paper_orders (settled_at);
CREATE INDEX bot_trades_open_date ON bot_trades (open_date);
CREATE INDEX bot_trades_close_date_only ON bot_trades (close_date);
