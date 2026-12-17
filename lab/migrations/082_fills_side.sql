-- tr-647: the fills view carries the side of a position, so web/history.py can split P&L long from short. Only a
-- freqtrade spot trade and a stock or futures paper order have one (long or short); an event contract's yes or no is a
-- bet on an outcome, not a direction, so its side is NULL. A new last column, so existing readers are unchanged.
CREATE OR REPLACE VIEW fills AS
SELECT 'freqtrade'::text AS source, t.bot AS account, b.strategy, b.exchange AS venue, t.pair AS instrument,
       t.trade_id::bigint AS fill_id, t.open_date, t.close_date, t.is_open, t.stake_amount AS stake,
       t.profit_abs, t.profit_ratio, t.exit_reason, 'long'::text AS side
FROM bot_trades t JOIN bots b ON b.name = t.bot
UNION ALL
SELECT 'paper', o.account, a.family, a.venue, o.market_id, o.id, o.sent_at, o.settled_at, o.settled_at IS NULL,
       o.contracts * o.price + o.fee, o.profit, o.profit / nullif(o.contracts * o.price + o.fee, 0),
       CASE WHEN o.settled_at IS NOT NULL THEN coalesce(o.exit_reason, 'settled') END,
       CASE WHEN o.side IN ('long', 'short') THEN o.side END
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
