#!/usr/bin/env python3
"""Paper tiers: which rung of the existing paper ladder each strategy x venue stands on, and a dated log of its moves.

The ladder is the one the lab already runs; this module names its rungs and records moves, and decides nothing:
- shadow: a replay account in trial (lab/crypto/shadow.py, a shadow_accounts row).
- candidate: a replay account judged winning, the rows the candidate league (cohorts.toml `kind = "shadow"`, the
  winners cohort) picks from; ci/cohort_roster.py opens the roster PR and a person merges it.
- roster: a league pod reported within suggest.ROSTER_STALE (apps/freqtrade/roster.tsv in home-config, as the bots
  table sees it), whatever its cohort.
- retired: had a tier and holds none now: every replay account of it retired, or its pod left the roster (a person's
  roster edit, which the confidence decay retire suggestion proposes).

A strategy x venue takes its highest rung (roster over candidate over shadow over retired); overlay accounts of one
strategy x venue count as that strategy x venue. Each night appends a tier_moves row (from, to, day, reason) for every
strategy x venue whose tier changed; the `tiers` view is each one's newest row, so the log is the one record.

lab/crypto/analyze.py runs this after shadow; `python -m lab.crypto.tiers` runs it alone. Paper only.
"""

import datetime as dt
import sys

from psycopg.rows import dict_row

from lab.core.db import connect
from lab.crypto import confidence, suggest

TIERS = ("retired", "shadow", "candidate", "roster")  # low to high
# What the site calls each tier (web/glossary.toml, column Tier): it says replay account for shadow and league for roster.
LABELS = {"shadow": "replay", "candidate": "candidate", "roster": "league", "retired": "retired", "": "new"}
ACCOUNTS = "SELECT account, strategy, exchange, state, promoted_on, retired_on, retired_why FROM shadow_accounts ORDER BY account"
STORED = "SELECT strategy, exchange, tier FROM tiers"


def current(accounts: list[dict], roster: dict[tuple, list[str]]) -> dict[tuple, tuple[str, str]]:
    """Pure: (tier, reason) per (strategy, exchange) from the replay accounts and the roster pods seen lately."""
    out = {pair: ("roster", f"roster pod {', '.join(sorted(bots))}") for pair, bots in roster.items()}
    by: dict[tuple, list[dict]] = {}
    for a in accounts:
        by.setdefault((a["strategy"], a["exchange"]), []).append(a)
    for pair, accs in by.items():
        if pair in out:
            continue
        winning = [a for a in accs if a["state"] == "winning"]
        trial = [a for a in accs if a["state"] == "trial"]
        if winning:
            out[pair] = ("candidate", f"{winning[0]['account']} winning: the winners cohort picks from it")
        elif trial:
            out[pair] = ("shadow", f"{trial[0]['account']} opened {trial[0]['promoted_on']}")
        else:
            last = max(accs, key=lambda a: (a["retired_on"] or dt.date.min, a["account"]))
            out[pair] = ("retired", f"{last['account']} retired: {last['retired_why']}")
    return out


def moves(stored: dict[tuple, str], now: dict[tuple, tuple[str, str]], day: dt.date) -> list[dict]:
    """Pure: one move per strategy x venue whose tier differs from the stored one; from is '' on a first tier. A stored
    strategy x venue with no tier now retires (only a roster pod can vanish: replay accounts are never deleted)."""
    out = []
    for pair in sorted(set(stored) | set(now)):
        was = stored.get(pair, "")
        tier, why = now.get(pair) or ("retired", "left the roster" if was == "roster" else f"no {was} tier left")
        if tier != was:
            out.append({"strategy": pair[0], "exchange": pair[1], "day": day, "from_tier": was, "to_tier": tier,
                        "reason": why})
    return out


def run(conn, today: dt.date | None = None, now: dt.datetime | None = None) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc)
    today = today or now.date()
    with conn.transaction():
        accounts = conn.cursor(row_factory=dict_row).execute(ACCOUNTS).fetchall()
        roster: dict[tuple, list[str]] = {}
        for s, e, name in conn.execute(confidence.ROSTER, (now - suggest.ROSTER_STALE,)):
            roster.setdefault((s, e), []).append(name)
        stored = {(s, e): t for s, e, t in conn.execute(STORED)}
        new = moves(stored, current(accounts, roster), today)
        conn.cursor().executemany("INSERT INTO tier_moves (strategy, exchange, day, from_tier, to_tier, reason) "
                                  "VALUES (%(strategy)s, %(exchange)s, %(day)s, %(from_tier)s, %(to_tier)s, %(reason)s)",
                                  new)
        counts = dict(conn.execute("SELECT tier, count(*) FROM tiers GROUP BY 1").fetchall())
    return {"tier_moves": len(new), "tiers": {t: counts.get(t, 0) for t in TIERS}}


if __name__ == "__main__":
    with connect(autocommit=True) as c:
        print(f"tiers: {run(c)}", flush=True)
    sys.exit(0)
