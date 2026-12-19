-- tr-663: Polymarket US bars carry no volume, so every market_backtests row of the venue was replayed on a book with no
-- depth and filled nothing. The book now gives each side [backtest.bars.polymarket_us] depth; the stored rows go so the
-- next families run replays those windows, since a stored window is never run again. Their trials rows stay.
DELETE FROM market_category_results WHERE venue = 'polymarket_us';
DELETE FROM market_backtests WHERE venue = 'polymarket_us';
