"""The paper ledger over a UTC range [a, b): the one definition of orders, fills, markets and P&L every page reads.

Orders are the paper_orders sent in the range, filled or not; a crypto fill is its own order. Fills are the fills
opened in the range. Markets are distinct (venue, instrument) opened over the whole range, so a market traded by two
families or on two days counts once. P&L, closed and wins are the fills closed in the range, so they land on the close
date; return is that P&L over the stake of those fills. Only DRY_SOURCES count. A page passes its own query function,
so this module holds no connection.

Each fill is two events, its open and its close, so a bucket counts each on its own date. Paper orders, most of the
ledger, arrive already counted per (UTC day, account) in n (tr-627): every time bucket is whole UTC days and every
column key comes from the account, so a day count lands where its orders would. Side is long or short for a spot, stock or futures fill and NULL for
an event contract, so long_pnl + short_pnl is pnl wherever a split exists (tr-647). The distinct counts compare in the
"C" collation, which sorts faster and counts the same; a market is venue || ' ' || instrument, as no venue has a space.
"""

import datetime as dt
from typing import Callable

DRY_SOURCES = ("freqtrade", "paper")

Query = Callable[..., list[dict]]

# Group-by keys: the time units bucket the event's UTC date (weeks start Monday, ISO); the rest are event columns.
TIME = ("day", "week", "month")
COLUMNS = ("source", "venue", "family", "account")
BY = (*TIME, *COLUMNS)

# A freqtrade family is NULL: its bots run many strategies, so the family is the paper account's.
EVENTS = """
WITH ev AS (
  SELECT 'open' AS kind, f.open_date AS ts, f.source, f.venue,
         CASE WHEN f.source = 'freqtrade' THEN NULL ELSE f.strategy END AS family, f.account, f.strategy, f.instrument,
         NULL::double precision AS profit, NULL::double precision AS stake, 1::bigint AS n, f.side
  FROM fills f WHERE f.source = ANY(%(src)s) AND f.open_date >= %(a)s AND f.open_date < %(b)s
  UNION ALL
  SELECT 'close', f.close_date, f.source, f.venue, CASE WHEN f.source = 'freqtrade' THEN NULL ELSE f.strategy END,
         f.account, f.strategy, f.instrument, f.profit_abs, f.stake, 1, f.side
  FROM fills f WHERE f.source = ANY(%(src)s) AND f.close_date >= %(a)s AND f.close_date < %(b)s
  UNION ALL
  SELECT 'order', o.day, 'paper', a.venue, a.family, o.account, a.family, NULL, NULL, NULL, o.n, NULL
  FROM (SELECT account, date_bin('1 day', sent_at, timestamptz '2000-01-01 00:00+00') AS day, count(*) AS n
        FROM paper_orders WHERE sent_at >= %(a)s AND sent_at < %(b)s GROUP BY 1, 2) o JOIN paper_accounts a USING (account)
)
SELECT {keys}{total} AS total,
       coalesce(sum(n) FILTER (WHERE kind = 'order' OR (kind = 'open' AND source <> 'paper')), 0)::bigint AS orders,
       count(*) FILTER (WHERE kind = 'open') AS fills,
       count(DISTINCT venue || ' ' || instrument COLLATE "C") FILTER (WHERE kind = 'open') AS markets,
       count(*) FILTER (WHERE kind = 'close' AND profit IS NOT NULL) AS closed,
       count(*) FILTER (WHERE kind = 'close' AND profit > 0) AS wins,
       sum(profit) AS pnl,
       count(*) FILTER (WHERE kind = 'open' AND side = 'long') AS long_fills,
       count(*) FILTER (WHERE kind = 'open' AND side = 'short') AS short_fills,
       sum(profit) FILTER (WHERE side = 'long') AS long_pnl,
       sum(profit) FILTER (WHERE side = 'short') AS short_pnl,
       sum(stake) FILTER (WHERE kind = 'close' AND profit IS NOT NULL) AS stake,
       count(DISTINCT account COLLATE "C") FILTER (WHERE kind <> 'order') AS accounts,
       count(DISTINCT strategy COLLATE "C") FILTER (WHERE kind <> 'order') AS strategies,
       count(DISTINCT venue COLLATE "C") AS venues
FROM ev
WHERE (%(f_source)s::text[] IS NULL OR source = ANY(%(f_source)s)) AND (%(f_venue)s::text[] IS NULL OR venue = ANY(%(f_venue)s))
  AND (%(f_family)s::text[] IS NULL OR family = ANY(%(f_family)s)) AND (%(f_account)s::text[] IS NULL OR account = ANY(%(f_account)s))
GROUP BY {groups}
"""


def key_sql(by: str) -> str:
    """The SQL for one group-by key, aliased as the key's name; a time unit is the bucket's first UTC date."""
    if by in TIME:
        return f"date_trunc('{by}', ts AT TIME ZONE 'UTC')::date AS {by}"
    if by in COLUMNS:
        return f"{by} AS {by}"
    raise ValueError(f"group by one of {BY}")


def with_rates(r: dict) -> dict:
    """Adds win rate and return on stake; both are None with nothing closed, never 0."""
    return {**r, "win_rate": r["wins"] / r["closed"] if r["closed"] else None,
            "ret": r["pnl"] / r["stake"] if r["pnl"] is not None and r["stake"] else None}


def rollup(query: Query, a: dt.datetime, b: dt.datetime, by: tuple[str, ...], filters: dict | None = None) -> dict:
    """The range's metrics per group-by bucket ("rows") and over the whole range ("total"), narrowed by `filters`
    ({column: [values]}); an empty `by` gives the total alone. The total is its own grouping, so markets count distinct
    over the range, not per bucket."""
    keys = [key_sql(k) for k in by]
    grouped = ", ".join(k.rsplit(" AS ", 1)[0] for k in keys)
    sql = EVENTS.format(keys="".join(k + ", " for k in keys), total=f"GROUPING({grouped}) <> 0" if keys else "true",
                        groups=f"GROUPING SETS (({grouped}), ())" if keys else "()")
    p = {"a": a, "b": b, "src": list(DRY_SOURCES),
         **{f"f_{c}": list((filters or {}).get(c) or []) or None for c in COLUMNS}}
    found = [with_rates(r) for r in query(sql, p)]
    return {"rows": [r for r in found if not r["total"]], "total": next(r for r in found if r["total"])}


def bucket_start(d: dt.date, unit: str) -> dt.date:
    """The first day of the bucket that holds d."""
    return {"day": d, "week": d - dt.timedelta(days=d.weekday()), "month": d.replace(day=1)}[unit]


def next_start(d: dt.date, unit: str) -> dt.date:
    """The first day of the bucket after the one that starts on d."""
    if unit == "month":
        return (d + dt.timedelta(days=32)).replace(day=1)
    return d + dt.timedelta(days=7 if unit == "week" else 1)


def buckets(a: dt.date, b: dt.date, unit: str) -> list[dt.date]:
    """Every bucket start that the UTC days a..b (inclusive) touch, so an empty bucket shows as 0, never as a gap."""
    out = [bucket_start(a, unit)]
    while (nxt := next_start(out[-1], unit)) <= b:
        out.append(nxt)
    return out


def zero(**key) -> dict:
    return with_rates({**key, "total": False, "orders": 0, "fills": 0, "markets": 0, "closed": 0, "wins": 0, "pnl": None,
                   "long_fills": 0, "short_fills": 0, "long_pnl": None, "short_pnl": None,
                   "stake": None, "accounts": 0, "strategies": 0, "venues": 0})


def filled(found: list[dict], a: dt.date, b: dt.date, unit: str) -> list[dict]:
    """Time buckets oldest first, an empty one as zeros."""
    have = {r[unit]: r for r in found}
    return [have.get(d) or zero(**{unit: d}) for d in buckets(a, b, unit)]


# The best closed fill of each bucket, by return, over the same range and filters as rollup. A bucket is keyed by its
# group-by value; the DISTINCT ON picks the highest profit_ratio, ties by fill id.
BEST = """
SELECT b.*, m.title FROM (
  SELECT DISTINCT ON ({group}) {key}, c.fill_id, c.source AS fill_source, c.account AS fill_account, c.instrument, c.venue AS fill_venue, c.profit_abs, c.profit_ratio
  FROM (SELECT f.*, f.close_date AS ts, CASE WHEN f.source = 'freqtrade' THEN NULL ELSE f.strategy END AS family FROM fills f
        WHERE f.source = ANY(%(src)s) AND f.close_date >= %(a)s AND f.close_date < %(b)s AND f.profit_ratio IS NOT NULL) c
  WHERE (%(f_source)s::text[] IS NULL OR source = ANY(%(f_source)s)) AND (%(f_venue)s::text[] IS NULL OR venue = ANY(%(f_venue)s))
    AND (%(f_family)s::text[] IS NULL OR family = ANY(%(f_family)s)) AND (%(f_account)s::text[] IS NULL OR account = ANY(%(f_account)s))
  ORDER BY {group}, c.profit_ratio DESC, c.fill_id) b
LEFT JOIN markets m ON b.fill_source = 'paper' AND m.venue = b.fill_venue AND m.market_id = b.instrument
"""


def best(query: Query, a: dt.datetime, b: dt.datetime, by: str, filters: dict | None = None) -> dict:
    """The best closed fill (by return) of each `by` bucket, keyed by the bucket's value (None is the freqtrade family)."""
    key = key_sql(by)
    p = {"a": a, "b": b, "src": list(DRY_SOURCES), **{f"f_{c}": list((filters or {}).get(c) or []) or None for c in COLUMNS}}
    return {r[by]: r for r in query(BEST.format(key=key, group=key.rsplit(" AS ", 1)[0]), p)}
