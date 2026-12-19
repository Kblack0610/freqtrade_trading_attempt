-- tr-662: Polymarket global bars hold only a close, so every market_backtests row of the venue was replayed on a book
-- with no bid, ask or depth and sent 0 orders. The book now models them ([backtest.bars.polymarket]); the stored rows go
-- so the next families run replays those windows, since a stored window is never run again. Their trials rows stay.
DELETE FROM market_category_results WHERE venue = 'polymarket';
DELETE FROM market_backtests WHERE venue = 'polymarket';
