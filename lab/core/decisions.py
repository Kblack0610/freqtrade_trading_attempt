"""The decision record's one writer (migration 055): every league's pass calls these in the same transaction as the
order it records, so a fill never exists without its why.

decide() writes one `decisions` row: an entry, an exit or a near-miss, with the rule in words, the checks it ran
({name, value, threshold, pass}), the inputs it read ({name, value, source, as_of}) and the sizing. funnel() writes
the pass's `decision_funnel` counts, one row per (account, reason)."""

import datetime as dt

import pandas as pd
from psycopg.types.json import Jsonb

from lab.core.util import finite


def jsonable(v):
    """A trace value jsonb can hold: finite numbers, timestamps as ISO strings."""
    if isinstance(v, (dt.datetime, dt.date, pd.Timestamp)):
        return v.isoformat()
    if isinstance(v, dict):
        return {k: jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [jsonable(x) for x in v]
    return finite(v)


def check(name: str, value, threshold, ok: bool) -> dict:
    return {"name": name, "value": value, "threshold": threshold, "pass": bool(ok)}


def quote_checks(q, now: dt.datetime, cfg: dict) -> list[dict]:
    """Is the quote (anything with bid, ask and ts, or None) a price to trade on: fresh, a real two-sided quote, and
    tight enough."""
    if q is None:
        return [check("quote fresh", None, cfg["max_quote_age_min"], False),
                check("quote valid", None, "0 < bid <= ask", False),
                check("spread", None, cfg["max_spread_bps"], False)]
    age = (now - q.ts).total_seconds() / 60
    valid = 0 < q.bid <= q.ask
    bps = (q.ask - q.bid) / ((q.ask + q.bid) / 2) * 1e4 if valid else None
    return [check("quote fresh", age, cfg["max_quote_age_min"], age <= cfg["max_quote_age_min"]),
            check("quote valid", [q.bid, q.ask], "0 < bid <= ask", valid),
            check("spread", bps, cfg["max_spread_bps"], bps is not None and bps <= cfg["max_spread_bps"])]


def decide(conn, league: str, account: str, venue: str, instrument: str, now: dt.datetime, action: str, rule: str,
           inputs: list, checks: list, sizing: dict | None = None, fill: tuple[str, int] | None = None) -> None:
    """One decision; `fill` is its (source, id) in the `fills` view, for the entry that made that fill."""
    source, fill_id = fill or (None, None)
    conn.execute(
        "INSERT INTO decisions (league, account, venue, instrument, decided_at, action, rule, inputs, checks, sizing, "
        "fill_source, fill_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (league, account, venue, instrument, now, action, rule, Jsonb(jsonable(inputs)), Jsonb(jsonable(checks)),
         None if sizing is None else Jsonb(jsonable(sizing)), source, fill_id))


def funnel(conn, league: str, venue: str, now: dt.datetime, counts: dict) -> None:
    """One decision_funnel row per (account, reason) of this pass."""
    conn.cursor().executemany(
        "INSERT INTO decision_funnel (league, account, venue, pass_at, reason, n) VALUES (%s, %s, %s, %s, %s, %s)",
        [(league, a, venue, now, reason, n) for (a, reason), n in sorted(counts.items())])


def prune(conn, league: str, venue: str, keep: dt.datetime) -> None:
    """The trace_days cut: near-misses, capped entries and funnel rows older than `keep`; entries and exits stay."""
    conn.execute("DELETE FROM decisions WHERE league = %s AND venue = %s AND action IN ('near_miss', 'capped') "
                 "AND decided_at < %s", (league, venue, keep))
    conn.execute("DELETE FROM decision_funnel WHERE league = %s AND venue = %s AND pass_at < %s",
                 (league, venue, keep))
