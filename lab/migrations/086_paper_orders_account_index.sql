-- tr-667: 063 dropped paper_orders' UNIQUE (account, market_id), the only index over all of an account's orders; the
-- ones left on account cover open orders only. So every read of one account's ledger seq-scanned the table: the paper
-- pass's cash and entered markets for each account (lab/stages/paper.py, lab/events/paper.py) and the /markets
-- account counts (web/app.py). This index serves them, and sent_at gives web/exporter.py's PAPER_ORDERS, run on every
-- scrape, each account's newest order from one index entry.
-- lab/migrate.py runs each file in a transaction, so it cannot be CONCURRENTLY. Revert is DROP INDEX.
CREATE INDEX paper_orders_account_sent_at ON paper_orders (account, sent_at);
