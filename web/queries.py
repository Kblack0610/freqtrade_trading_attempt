"""SQL for the site and its Prometheus exporter."""

# One ingest pass writes every roster bot's snapshot at the same ts, one bot per commit. A bot is on the roster while its
# newest snapshot is from the newest pass or the one before it: a read in the middle of a pass still sees the bots not
# yet written, and a bot taken off the roster drops out two passes later instead of counting its last row forever.
ROSTER_SINCE = """(
  WITH newest AS (SELECT max(ts) AS ts FROM bot_snapshots WHERE source = 'ingest')
  SELECT coalesce((SELECT max(ts) FROM bot_snapshots WHERE source = 'ingest' AND ts < newest.ts), newest.ts) FROM newest)"""

BOT_LIST = """
SELECT b.name, b.exchange, b.strategy, b.cohort, b.overlay, s.ts, s.dry_run,
       s.closed_trades, s.open_trades, s.profit_closed_abs, s.profit_all_pct, s.profit_all_abs, s.winrate_pct, s.max_drawdown_pct,
       s.balance_total, s.raw->'balance'->>'stake' AS balance_currency, s.error, d.matched, d.live_entries, d.bt_entries
FROM bots b
LEFT JOIN LATERAL (SELECT * FROM bot_snapshots WHERE bot = b.name ORDER BY ts DESC LIMIT 1) s ON true
LEFT JOIN drift d ON d.bot = b.name
"""

BOT_DETAIL = BOT_LIST + "WHERE b.name = %s"

# A bot with no snapshot yet is new, not retired.
ON_ROSTER = f"WHERE (s.ts IS NULL OR s.ts >= {ROSTER_SINCE})\n"

BOT_LIST += ON_ROSTER + "ORDER BY s.profit_all_pct DESC NULLS LAST, b.name"

# Every roster bot's newest snapshot with its open trades, one row per trade (or one empty row for a bot with none).
OPEN_BOT_TRADES = """
SELECT b.name, b.exchange, b.strategy, s.ts, s.error, s.raw->>'timeframe' AS timeframe, s.raw->'candles' AS candles,
       t.trade_id, t.pair, t.open_date, t.open_rate, t.stake_amount, t.profit_ratio, t.profit_abs,
       (t.raw->>'current_rate')::double precision AS last_price
FROM bots b
LEFT JOIN LATERAL (SELECT * FROM bot_snapshots WHERE bot = b.name ORDER BY ts DESC LIMIT 1) s ON true
LEFT JOIN bot_trades t ON t.bot = b.name AND t.is_open
""" + ON_ROSTER + """ORDER BY b.name, t.open_date
"""

FUTURES_COVERAGE = """
SELECT 'Funding rate' AS kind, exchange, count(DISTINCT pair) AS pairs, count(*) AS n, min(ts) AS first_ts, max(ts) AS last_ts
FROM funding_rates GROUP BY exchange
UNION ALL
SELECT 'Open interest', exchange, count(DISTINCT pair), count(*), min(ts), max(ts) FROM open_interest GROUP BY exchange
ORDER BY 1, 2
"""

ANALYSIS_RUNS = """
SELECT id, name, started_at, finished_at, ok, raw, finished_at - started_at AS took
FROM runs WHERE kind = 'analysis' ORDER BY started_at DESC NULLS LAST, id DESC
"""

METRIC_BOTS = f"""
SELECT DISTINCT ON (s.bot) s.bot, b.cohort, s.ts, s.dry_run, s.error, s.open_trades, s.closed_trades,
       s.profit_all_pct, s.balance_total
FROM bot_snapshots s JOIN bots b ON b.name = s.bot
WHERE s.ts >= {ROSTER_SINCE} ORDER BY s.bot, s.ts DESC
"""

METRIC_RUNS = """
SELECT k AS kind,
       (SELECT max(started_at) FROM runs WHERE kind = k) AS started_at,
       (SELECT max(finished_at) FROM runs WHERE kind = k) AS finished_at,
       (SELECT ok FROM runs WHERE kind = k AND finished_at IS NOT NULL ORDER BY finished_at DESC LIMIT 1) AS ok,
       (SELECT max(finished_at) FROM runs WHERE kind = k AND ok) AS last_ok_at
FROM unnest(%s::text[]) AS k
"""

# Only the venues still collected from (funding.swap_venues): a stopped venue's kept rows would age into a stale alert
METRIC_FUTURES = """
SELECT 'funding' AS kind, exchange, max(ts) AS newest FROM funding_rates WHERE exchange = ANY(%(venues)s) GROUP BY exchange
UNION ALL SELECT 'open_interest', exchange, max(ts) FROM open_interest WHERE exchange = ANY(%(venues)s) GROUP BY exchange
"""
