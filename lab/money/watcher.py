#!/usr/bin/env python3
"""Daily loss watch: every paper and money account's marked-to-market equity, once a cadence, into `watch`.

Each account is read from paper_accounts: equity is its lane's last mark, and seen_at that mark's time, so a dead pass
job ages its rows. An account is breached once equity falls lab/core/gates.toml [watcher] day_loss of capital below the
day's first reading, and stays breached until the next UTC day.

One account's day-loss breach only raises an alert, through the exporter. Two things do stop one. The bankroll: every
account with paper_accounts.money set, in every lane, sums into one row of `bankroll`. lab/core/gates.toml [bankroll]
bounds it: summed capital over the ceiling, a summed-profit fall of day_stop dollars since the UTC day's first pass, a
fall of [book] hard_stop of the ceiling below the summed profit's peak, or a money account unread past
blind_after_seconds (it fails closed). Past any of these, every money account's entries stop and stay stopped until a
human clears it: its watch row is stopped, which its pass obeys, and lab/money/guard.py refuses a start meanwhile.
Open positions are not exited: that stays a human's call.
And a drill. It forces one paper account's breach so its pass stops its entries the way a live breach will:

  python lab/money/watcher.py --drill <account>       the next pass stops entries, open positions stay managed
  python lab/money/watcher.py --drill-end <account>   clear the breach and start entries again
  python lab/money/watcher.py --bankroll-clear        clear a bankroll breach; a human starts each money account again

The systematic paper book (lab/system) is one more row, BOOK_ROW, read from its newest system_daily day: equity is that
day's, capital its first day's opening equity, and seen_at when the day was written, so a late daily pass ages it
past [watcher] book_late_seconds. It is paper by construction (lab/system has no order path), so it never counts in
the bankroll, and its breach only alerts.
"""

import argparse
import datetime as dt
import signal
import sys
import threading

from psycopg.rows import dict_row

from lab.money import guard
from lab.core.db import connect
from lab.events import paper_venues
from lab.core.config import load_config

UPSERT = """
INSERT INTO watch (bot, checked_at, seen_at, error, dry_run, state, capital, equity, day, day_open,
                   breached_at, stopped_at)
VALUES (%(bot)s, %(checked_at)s, %(seen_at)s, %(error)s, %(dry_run)s, %(state)s, %(capital)s, %(equity)s,
        %(day)s, %(day_open)s, %(breached_at)s, %(stopped_at)s)
ON CONFLICT (bot) DO UPDATE SET
    checked_at = EXCLUDED.checked_at, seen_at = EXCLUDED.seen_at, error = EXCLUDED.error,
    dry_run = EXCLUDED.dry_run, state = EXCLUDED.state, capital = EXCLUDED.capital,
    equity = EXCLUDED.equity, day = EXCLUDED.day, day_open = EXCLUDED.day_open,
    breached_at = EXCLUDED.breached_at, stopped_at = EXCLUDED.stopped_at
"""
BANK = """
INSERT INTO bankroll (checked_at, stage, cap, hard_stop, day_stop, accounts, capital, equity, peak, day, day_open,
                      blind, breached_at, reason)
VALUES (%(checked_at)s, %(stage)s, %(cap)s, %(hard_stop)s, %(day_stop)s, %(accounts)s, %(capital)s, %(equity)s,
        %(peak)s, %(day)s, %(day_open)s, %(blind)s, %(breached_at)s, %(reason)s)
ON CONFLICT (id) DO UPDATE SET
    checked_at = EXCLUDED.checked_at, stage = EXCLUDED.stage, cap = EXCLUDED.cap, hard_stop = EXCLUDED.hard_stop,
    day_stop = EXCLUDED.day_stop, accounts = EXCLUDED.accounts, capital = EXCLUDED.capital, equity = EXCLUDED.equity,
    peak = EXCLUDED.peak, day = EXCLUDED.day, day_open = EXCLUDED.day_open, blind = EXCLUDED.blind,
    breached_at = EXCLUDED.breached_at, reason = EXCLUDED.reason
"""
# The paper book's newest day, when its pass wrote it, and its capital: the first day's equity before that day's pnl.
# web/exporter.py reads the capital here too.
# Not lab/system/books.py's MAIN and store.py's PAPER by import: that pulls in the engine and scipy, 50 MB the watcher pod does not need
# (test_watcher checks the name).
BOOK = """
SELECT equity, written_at, (SELECT equity - pnl FROM system_daily WHERE book = %(book)s AND run = %(run)s ORDER BY day LIMIT 1)
       AS capital
FROM system_daily WHERE book = %(book)s AND run = %(run)s ORDER BY day DESC LIMIT 1
"""
BOOK_NAME, BOOK_RUN, BOOK_ROW = "main", "paper", "system"


def step(prev: dict | None, seen: dict, now: dt.datetime, day_loss: float, held: bool = False) -> dict:
    """The row after this reading. The first reading of a UTC day opens it and clears its breach; a held stop (the
    bankroll's) outlasts the day."""
    day = now.date()
    same_day = prev is not None and prev["day"] == day
    day_open = prev["day_open"] if same_day else seen["equity"]
    breached_at = prev["breached_at"] if same_day else None
    drilled = prev is not None and prev["drill_at"] is not None
    if breached_at is None and (drilled or (day_open - seen["equity"]) / seen["capital"] >= day_loss):
        breached_at = now
    return {**seen, "checked_at": now, "seen_at": now, "error": None, "day": day, "day_open": day_open,
            "breached_at": breached_at, "stopped_at": prev["stopped_at"] if prev is not None and (same_day or drilled or held) else None}


def limits(config: dict) -> dict:
    """The one bankroll across every lane: [bankroll], and [book] hard_stop as a share of its ceiling."""
    b = config["bankroll"]
    return {"stage": guard.stage_of(config["live"], config["book"])["name"], "cap": b["ceiling"],
            "hard_stop": config["book"]["hard_stop"], "day_stop": b["day_stop"],
            "blind_after": b["blind_after_seconds"]}


def bank_step(prev: dict | None, money: list[tuple[float, float]], blind: list[str], lim: dict,
              now: dt.datetime) -> dict:
    """The bankroll after this pass, from each money account's (capital, equity) and the money accounts unread past
    lim's blind_after. Falls are measured on summed profit, so an account joining or leaving moves them only by its own
    profit. A breach holds until cleared, the day stop's too."""
    capital, equity = sum(c for c, _ in money), sum(e for _, e in money)
    profit = equity - capital
    peak = profit if prev is None else max(prev["peak"], profit)
    day = now.date()
    day_open = prev["day_open"] if prev and prev["day"] == day and prev["day_open"] is not None else profit
    breached_at, reason = (prev["breached_at"], prev["reason"]) if prev else (None, None)
    if breached_at is None:
        if blind:
            reason = (f"money account {', '.join(blind)} unread past {lim['blind_after']}s, so the bankroll fails "
                      f"closed")
        elif capital > lim["cap"]:
            reason = f"money accounts hold {capital:.2f} of capital, over the bankroll ceiling of {lim['cap']:.2f}"
        elif day_open - profit >= lim["day_stop"]:
            reason = f"the day's loss of {day_open - profit:.2f} reached the day stop of {lim['day_stop']:.2f}"
        elif peak - profit >= lim["hard_stop"] * lim["cap"]:
            reason = (f"profit fell {peak - profit:.2f} from its peak, past the hard stop of "
                      f"{lim['hard_stop']:.0%} of {lim['cap']:.2f}")
        breached_at = now if reason else None
    return {"checked_at": now, "stage": lim["stage"], "cap": lim["cap"], "hard_stop": lim["hard_stop"],
            "day_stop": lim["day_stop"], "accounts": len(money), "capital": capital, "equity": equity, "peak": peak,
            "day": day, "day_open": day_open, "blind": blind, "breached_at": breached_at, "reason": reason}


def tick(conn, day_loss: float, now: dt.datetime, lim: dict) -> None:
    """One pass. lim is limits()."""
    with conn.cursor(row_factory=dict_row) as cur:
        prev = {r["bot"]: r for r in cur.execute("SELECT * FROM watch").fetchall()}
        prev_bank = cur.execute("SELECT * FROM bankroll").fetchone()
    blind_since = now - dt.timedelta(seconds=lim["blind_after"])
    money, blind = [], []
    # Only a [paper] venue has a pass that marks its accounts (as web/exporter.py PAPER): one taken
    # out would read blind. A money account counts whatever its venue, and unmarked or stale it is blind.
    lanes = conn.execute(
        "SELECT account, capital, equity, marked_at, money FROM paper_accounts "
        "WHERE (marked_at IS NOT NULL AND venue = ANY(%s)) OR money",
        (paper_venues(),)).fetchall()
    for name, capital, equity, marked_at, is_money in lanes:
        if is_money and equity is not None:
            money.append((capital, equity))
        if is_money and (marked_at is None or marked_at < blind_since):
            blind.append(name)
    bank = bank_step(prev_bank, money, sorted(blind), lim, now)
    conn.execute(BANK, bank)
    stopped = bank["breached_at"] is not None
    for name, capital, equity, marked_at, is_money in lanes:
        if equity is None:  # a money account never marked: the bankroll counts it blind, and it has no row to step
            continue
        p = prev.get(name)
        row = step(p, {"dry_run": not is_money, "state": None, "capital": capital, "equity": equity}, now, day_loss,
                   stopped and is_money)
        if (p is not None and p["drill_at"] is not None) or (stopped and is_money):
            row["stopped_at"] = row["stopped_at"] or now
        conn.execute(UPSERT, {"bot": name, **row, "seen_at": marked_at,
                              "state": "paused" if row["stopped_at"] else "running"})
    book = conn.execute(BOOK, {"book": BOOK_NAME, "run": BOOK_RUN}).fetchone()
    if book is not None:  # no paper day yet: the book has no row to step
        equity, written_at, capital = book
        row = step(prev.get(BOOK_ROW), {"dry_run": True, "state": "running", "capital": capital, "equity": equity},
                   now, day_loss)
        conn.execute(UPSERT, {"bot": BOOK_ROW, **row, "seen_at": written_at})
    conn.commit()


def drill(conn, account: str) -> None:
    n = conn.execute("UPDATE watch SET drill_at = now() WHERE bot = %s AND dry_run", (account,)).rowcount
    conn.commit()
    if not n:
        sys.exit(f"watcher: no paper account {account!r} in watch")
    print(f"watcher: drill set on {account}; the next pass stops its entries")


def drill_end(conn, account: str) -> None:
    """The cleared row is what starts the account's entries again: its pass reads it."""
    n = conn.execute("UPDATE watch SET drill_at = NULL, breached_at = NULL, stopped_at = NULL "
                     "WHERE bot = %s AND drill_at IS NOT NULL", (account,)).rowcount
    conn.commit()
    if not n:
        sys.exit(f"watcher: {account!r} has no drill running")
    print(f"watcher: drill over on {account}; entries started again")


def bankroll_clear(conn) -> None:
    """The peak and the day's open restart at today's profit, or the next pass would breach again on the same fall."""
    n = conn.execute("UPDATE bankroll SET breached_at = NULL, reason = NULL, peak = equity - capital, "
                     "day_open = equity - capital "
                     "WHERE breached_at IS NOT NULL").rowcount
    conn.commit()
    if not n:
        sys.exit("watcher: the bankroll is not breached")
    print("watcher: bankroll breach cleared; nothing was started, a human starts each money account")


def loop(config: dict) -> None:
    """Sampled, not event driven: an account publishes no equity event. One pass per cadence."""
    cfg, lim = config["watcher"], limits(config)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    print(f"watcher: a pass every {cfg['cadence_seconds']}s, day loss {cfg['day_loss']:.1%}, bankroll "
          f"ceiling {lim['cap']:.0f}, day stop {lim['day_stop']:.0f}", flush=True)
    while not stop.is_set():
        try:
            with connect() as conn:
                tick(conn, cfg["day_loss"], dt.datetime.now(dt.timezone.utc), lim)
        except Exception as e:  # noqa: BLE001 - a bad pass ages the rows, and the alert on that is the report
            print(f"watcher: pass failed: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        stop.wait(cfg["cadence_seconds"])


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--drill", metavar="ACCOUNT")
    ap.add_argument("--drill-end", metavar="ACCOUNT")
    ap.add_argument("--bankroll-clear", action="store_true")
    args = ap.parse_args()
    if args.drill:
        with connect() as conn:
            drill(conn, args.drill)
    elif args.drill_end:
        with connect() as conn:
            drill_end(conn, args.drill_end)
    elif args.bankroll_clear:
        with connect() as conn:
            bankroll_clear(conn)
    else:
        loop(load_config())


if __name__ == "__main__":
    main()
