"""The paper ledger over a UTC range [a, b): the one definition of orders, fills, markets and P&L every page reads.

Orders are the paper_orders sent in the range, filled or not; a crypto fill is its own order. Fills are the fills
opened in the range. Markets are distinct (venue, instrument) opened over the whole range, so a market traded by two
families or on two days counts once. P&L is the profit of fills closed in the range, so it lands on its close date.
Only DRY_SOURCES count. A page passes its own query function, so this module holds no connection.
"""

import datetime as dt
from typing import Callable

DRY_SOURCES = ("freqtrade", "paper")

Query = Callable[..., list[dict]]

# One row per (source, venue, family): a freqtrade family is NULL, its bots run many strategies.
FILLS = """
SELECT f.source, f.venue, CASE WHEN f.source = 'freqtrade' THEN NULL ELSE f.strategy END AS family,
       count(DISTINCT f.account) AS accounts, count(DISTINCT f.strategy) AS strategies,
       count(*) FILTER (WHERE f.open_date >= %(a)s AND f.open_date < %(b)s) AS fills,
       count(DISTINCT f.instrument) FILTER (WHERE f.open_date >= %(a)s AND f.open_date < %(b)s) AS markets,
       sum(f.profit_abs) FILTER (WHERE f.close_date >= %(a)s AND f.close_date < %(b)s) AS pnl
FROM fills f
WHERE f.source = ANY(%(src)s) AND ((f.open_date >= %(a)s AND f.open_date < %(b)s) OR (f.close_date >= %(a)s AND f.close_date < %(b)s))
GROUP BY 1, 2, 3
"""
ORDERS = """
SELECT a.venue, a.family, count(*) AS orders FROM paper_orders o JOIN paper_accounts a USING (account)
WHERE o.sent_at >= %(a)s AND o.sent_at < %(b)s GROUP BY 1, 2
"""
MARKETS = """
SELECT count(DISTINCT (venue, instrument)) AS n FROM fills
WHERE source = ANY(%(src)s) AND open_date >= %(a)s AND open_date < %(b)s
"""


def ledger(query: Query, a: dt.datetime, b: dt.datetime) -> dict:
    """The range's fills and P&L per (source, venue, family), paper orders per (venue, family), and its distinct markets."""
    p = {"a": a, "b": b, "src": list(DRY_SOURCES)}
    return {"fills": query(FILLS, p), "orders": query(ORDERS, p), "markets": query(MARKETS, p)[0]["n"]}
