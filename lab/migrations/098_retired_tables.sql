-- tr-699: the tables only the bots, the scoring jobs and the candles wrote, which no code reads since P9 to P11.
-- Their last rows are in MinIO, trader-markets/archive/trader-tables/2027-01-02/. fills loses its freqtrade branch.
CREATE OR REPLACE VIEW fills AS
SELECT 'paper'::text AS source, o.account, a.family AS strategy, a.venue, o.market_id AS instrument, o.id AS fill_id,
       o.sent_at AS open_date, o.settled_at AS close_date, o.settled_at IS NULL AS is_open,
       o.contracts * o.price + o.fee AS stake, o.profit AS profit_abs,
       o.profit / nullif(o.contracts * o.price + o.fee, 0) AS profit_ratio,
       CASE WHEN o.settled_at IS NOT NULL THEN coalesce(o.exit_reason, 'settled') END AS exit_reason,
       CASE WHEN o.side IN ('long', 'short') THEN o.side END AS side
FROM paper_orders o JOIN paper_accounts a USING (account)
WHERE o.contracts > 0
UNION ALL
SELECT 'drill', d.venue, NULL, d.venue, d.ticker, d.id, d.placed_at, NULL, true, d.price * d.count, NULL, NULL, NULL, NULL
FROM demo_orders d
WHERE d.status IN ('executed', 'filled')
UNION ALL
SELECT 'call', c.who, NULL, 'call', c.ticker, c.id, (c.entry_session + time '16:00') AT TIME ZONE 'America/New_York',
       (s.exit_session + time '16:00') AT TIME ZONE 'America/New_York', s.call_id IS NULL, 1.0, s.pnl, s.pnl,
       CASE WHEN s.call_id IS NOT NULL THEN 'horizon' END, NULL
FROM calls c LEFT JOIN call_scores s ON s.call_id = c.id AND s.horizon = (SELECT max(h) FROM unnest(c.horizons) h);

DROP TABLE
    bots, bot_snapshots, bot_trades, reconcile, drift, runs, strategies, backtest_chunks, backtest_trades,
    walkforward, walkforward_trades, walkforward_daily, strategy_daily, strategy_diversification,
    strategy_windows, vol_forecasts, vol_scores, vol_verdict, variation_daily, mixtures, mixture_daily,
    pair_listings, data_coverage, regimes, system_diagnostics, correlations, residual_clusters, residual_venues,
    overfit, estimates, bias_checks, benchmarks, book, book_days, book_edge, book_stops;
