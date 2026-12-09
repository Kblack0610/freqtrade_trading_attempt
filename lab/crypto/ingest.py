#!/usr/bin/env python3
"""Ingest, run every 5 minutes: every league bot's REST API, plus the lab files, into the trader database.

Per bot: closed trades (/trades, paged newest close first, see closed_trades) and open trades (/status) are
upserted by (bot, trade_id, open_date), and one bot_snapshots row is written from /profit, /balance and
/show_config, with the newest candle time of each open trade's pair (/pair_candles) for /live.
Re-running adds no duplicates. An open trade the bot no longer reports (an entry that timed out
unfilled) is deleted. One unreachable bot gets a snapshot with its error and the
others carry on. Each run then thins old snapshots, see prune_snapshots.

Exits 1 if any bot says it is not dry run, so the CronJob fails loudly.
"""

import datetime as dt
import sys
import urllib.parse

from psycopg.types.json import Jsonb

from lab.core.api import Fetch, http_fetch
from lab.core.consts import ROSTER
from lab.core.db import connect
from lab.core.roster import roster_rows, Row
from lab.core.util import utc

# Trades per /trades call. A run reads only the few that closed lately, and each read allocates in the bot (tr-551),
# so a page is small; a bot's first run pages through its whole history once.
PAGE = 50
# bot_snapshots keeps every row this long, then the last of each hour, then the last of each day for good.
SNAPSHOT_FULL_DAYS = 7
SNAPSHOT_HOURLY_DAYS = 90

# How far before the newest stored close each run re-reads /trades (read_back_to): raising it raises every run's
# read, and the bot memory each read costs.
READ_BACK_HOURS = 6


def closed_at(t: dict):
    return utc(t.get("close_timestamp")) or utc(t.get("close_date"))


def trade_row(t: dict) -> dict:
    return {
        "trade_id": t["trade_id"],
        "open_date": utc(t.get("open_timestamp")) or utc(t["open_date"]),
        "pair": t["pair"],
        "is_open": bool(t["is_open"]),
        "close_date": closed_at(t),
        "open_rate": t.get("open_rate"),
        "close_rate": t.get("close_rate"),
        "amount": t.get("amount"),
        "stake_amount": t.get("stake_amount"),
        "profit_ratio": t.get("profit_ratio"),
        "profit_abs": t.get("profit_abs"),
        "exit_reason": t.get("exit_reason"),
        "enter_tag": t.get("enter_tag") or None,
        "raw": Jsonb(t),
    }


def candles(fetch: Fetch, i: int, timeframe: str | None, pairs: set[str]) -> dict[str, int | None]:
    """Each pair's newest candle open time in epoch ms, as the bot sees it: /live shows its age."""
    if not timeframe:
        return {}
    out = {}
    for pair in sorted(pairs):
        got = fetch(i, f"pair_candles?pair={urllib.parse.quote(pair, safe='')}&timeframe={timeframe}&limit=1")
        out[pair] = got.get("data_stop_ts") or None
    return out


def snapshot_row(cfg: dict, prof: dict, bal: dict) -> dict:
    winrate, mdd = prof.get("winrate"), prof.get("max_drawdown")
    return {
        "dry_run": cfg.get("dry_run"),
        "closed_trades": prof.get("closed_trade_count", 0),
        "open_trades": prof.get("trade_count", 0) - prof.get("closed_trade_count", 0),
        "profit_closed_pct": prof.get("profit_closed_percent"),
        "profit_all_pct": prof.get("profit_all_percent"),
        "profit_closed_abs": prof.get("profit_closed_coin"),
        "profit_all_abs": prof.get("profit_all_coin"),
        "winrate_pct": None if winrate is None else 100 * winrate,
        "max_drawdown_pct": None if mdd is None else 100 * mdd,
        "profit_factor": prof.get("profit_factor"),
        "balance_total": bal.get("total"),
        "bot_start": utc(prof.get("bot_start_timestamp")) or utc(prof.get("bot_start_date")),
        "error": None if cfg.get("dry_run") is True else "NOT DRY RUN",
        "raw": Jsonb({"profit": prof, "balance": {k: v for k, v in bal.items() if k != "currencies"}}),
    }


def closed_trades(fetch: Fetch, i: int, since: dt.datetime | None) -> list[dict]:
    """The bot's closed trades, newest close first, down to the first page that reaches back before `since`;
    None reads them all. Re-reading every trade each run made the bots' memory grow with their history (tr-551)."""
    out, offset = [], 0
    while True:
        page = fetch(i, f"trades?limit={PAGE}&offset={offset}&order_by_id=false")  # newest close first
        out += page["trades"]
        offset += len(page["trades"])
        if not page["trades"] or offset >= page["total_trades"]:
            return out
        oldest = closed_at(page["trades"][-1])
        if since is not None and oldest is not None and oldest < since:
            return out


def read_back_to(conn, bot: str) -> dt.datetime | None:
    """How far back closed_trades reads: READ_BACK_HOURS before the newest close stored. Every trade that closed
    since the last run, a trade that run read open included, closed after that close; the overlap absorbs a close
    stamped a little before it was recorded. None, reading every trade,
    while the bot has no closed trade stored. A closed trade is written once: freqtrade does not change it later."""
    newest = conn.execute("SELECT max(close_date) FROM bot_trades WHERE bot = %s AND NOT is_open", (bot,)).fetchone()[0]
    return None if newest is None else utc(newest) - dt.timedelta(hours=READ_BACK_HOURS)


SNAPSHOT_COLS = ["bot", "ts", "source", "dry_run", "closed_trades", "open_trades", "profit_closed_pct",
                 "profit_all_pct", "profit_closed_abs", "profit_all_abs", "winrate_pct", "max_drawdown_pct",
                 "profit_factor", "balance_total", "bot_start", "error", "raw"]
TRADE_COLS = ["bot", "trade_id", "open_date", "pair", "is_open", "close_date", "open_rate", "close_rate", "amount",
              "stake_amount", "profit_ratio", "profit_abs", "exit_reason", "enter_tag", "raw"]


def insert_sql(table: str, cols: list[str], conflict: str) -> str:
    return (f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('%(' + c + ')s' for c in cols)}) "
            f"ON CONFLICT {conflict}")


UPSERT_TRADE = insert_sql("bot_trades", TRADE_COLS, "(bot, trade_id, open_date) DO UPDATE SET " + ", ".join(
    f"{c} = EXCLUDED.{c}" for c in TRADE_COLS[3:]) + ", updated_at = now()")
INSERT_SNAPSHOT = insert_sql("bot_snapshots", SNAPSHOT_COLS, "(bot, ts) DO NOTHING")
UPSERT_BOT = """INSERT INTO bots (name, exchange, strategy, cohort, overlay, first_seen, last_seen)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (name) DO UPDATE SET exchange = EXCLUDED.exchange, strategy = EXCLUDED.strategy,
                cohort = EXCLUDED.cohort, overlay = EXCLUDED.overlay,
                last_seen = GREATEST(bots.last_seen, EXCLUDED.last_seen),
                first_seen = LEAST(bots.first_seen, EXCLUDED.first_seen)"""
# A bucket keeps its newest row with a profit figure, since the bot chart skips rows without one. Rows showing a bot
# was not dry run are the record of a safety breach: they are never candidates, so they stay.
PRUNE_SNAPSHOTS = """
DELETE FROM bot_snapshots WHERE (bot, ts) IN (
    SELECT bot, ts FROM (
        SELECT bot, ts, row_number() OVER (
            PARTITION BY bot, date_trunc(CASE WHEN ts < %(daily_before)s THEN 'day' ELSE 'hour' END, ts, 'UTC')
            ORDER BY profit_all_pct IS NULL, ts DESC) AS n
        FROM bot_snapshots
        WHERE ts < %(hourly_before)s AND dry_run IS DISTINCT FROM false AND error IS DISTINCT FROM 'NOT DRY RUN'
    ) ranked WHERE n > 1)
"""


def prune_snapshots(conn, now: dt.datetime) -> int:
    """Thin old snapshots to their tier. The cutoffs sit on UTC bucket starts, so no bucket is thinned half way."""
    hourly_before = (now - dt.timedelta(days=SNAPSHOT_FULL_DAYS)).replace(minute=0, second=0, microsecond=0)
    daily_before = (now - dt.timedelta(days=SNAPSHOT_HOURLY_DAYS)).replace(hour=0, minute=0, second=0, microsecond=0)
    return conn.execute(PRUNE_SNAPSHOTS, {"hourly_before": hourly_before, "daily_before": daily_before}).rowcount


def ingest_bot(conn, fetch: Fetch, i: int, row: Row, now: dt.datetime) -> dict:
    """Roster row i's bot in one transaction. Returns the snapshot it wrote."""
    name = row.name
    snap: dict = {k: None for k in SNAPSHOT_COLS}
    trades: list[dict] = []
    since = read_back_to(conn, name)  # a database fault raises here, not as the bot's error
    try:
        cfg, prof, bal = fetch(i, "show_config"), fetch(i, "profit"), fetch(i, "balance")
        snap.update(snapshot_row(cfg, prof, bal))
        status = list(fetch(i, "status"))
        trades = [trade_row(t) for t in closed_trades(fetch, i, since) + status]
        snap["raw"].obj.update(timeframe=cfg.get("timeframe"),
                               candles=candles(fetch, i, cfg.get("timeframe"), {t["pair"] for t in status}))
    except Exception as e:  # one dead bot must not hide the others
        snap["error"] = f"{type(e).__name__}: {e}"
        trades = []
    snap.update(bot=name, ts=now, source="ingest")
    with conn.transaction():
        conn.execute(UPSERT_BOT, (row.name, row.exchange, row.strategy, row.cohort, row.overlay, now, now))
        conn.cursor().executemany(UPSERT_TRADE, [{**t, "bot": name} for t in trades])
        if snap["error"] in (None, "NOT DRY RUN"):  # the fetch completed, so the trade list is whole
            conn.execute("DELETE FROM bot_trades WHERE bot = %s AND is_open AND NOT (trade_id = ANY(%s))",
                         (name, [t["trade_id"] for t in trades]))
        conn.execute(INSERT_SNAPSHOT, snap)
    snap["trade_rows"] = len(trades)
    return snap


def main(fetch: Fetch = http_fetch) -> int:
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    unsafe = []
    with connect(autocommit=True) as conn:
        for i, row in enumerate(roster_rows(ROSTER)):
            snap = ingest_bot(conn, fetch, i, row, now)
            if snap["error"] == "NOT DRY RUN":
                unsafe.append(row.name)
            print(f"ingest: {row.name}: {snap['trade_rows']} trades, error={snap['error']}")
        print(f"ingest: pruned {prune_snapshots(conn, now)} snapshots")
    if unsafe:
        print(f"ingest: NOT DRY RUN: {unsafe}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
