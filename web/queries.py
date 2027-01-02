"""SQL for the site and its Prometheus exporter."""

FUTURES_COVERAGE = """
SELECT 'Funding rate' AS kind, exchange, count(DISTINCT pair) AS pairs, count(*) AS n, min(ts) AS first_ts, max(ts) AS last_ts
FROM funding_rates GROUP BY exchange
UNION ALL
SELECT 'Open interest', exchange, count(DISTINCT pair), count(*), min(ts), max(ts) FROM open_interest GROUP BY exchange
ORDER BY 1, 2
"""

# The newest good read of each broker account: a failed read holds no equity, so the one before it stands.
BROKER_EQUITY = """
SELECT DISTINCT ON (broker) broker, paper, currency, equity, read_at FROM broker_balances
WHERE error IS NULL AND equity IS NOT NULL
ORDER BY broker, read_at DESC
"""

# Only the venues still collected from (funding.swap_venues): a stopped venue's kept rows would age into a stale alert
METRIC_FUTURES = """
SELECT 'funding' AS kind, exchange, max(ts) AS newest FROM funding_rates WHERE exchange = ANY(%(venues)s) GROUP BY exchange
UNION ALL SELECT 'open_interest', exchange, max(ts) FROM open_interest WHERE exchange = ANY(%(venues)s) GROUP BY exchange
"""
