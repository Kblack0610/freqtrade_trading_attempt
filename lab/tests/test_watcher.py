import datetime as dt

import pytest
from psycopg.rows import dict_row

from lab.money import guard, watcher

NOW = dt.datetime(2026, 11, 5, 12, tzinfo=dt.timezone.utc)
LIMIT = 0.03
BANK = {"stage": "Stage 1", "cap": 2500.0, "hard_stop": 0.15, "day_stop": 1000.0, "blind_after": 900}


def account(conn, name, equity, marked_at=NOW, capital=1000.0, money=False):
    """A lane account with its last mark, as its pass writes it."""
    conn.execute("INSERT INTO paper_accounts (account, family, venue, variant, params, capital, started_at, equity, "
                 "marked_at, money) VALUES (%s, 'longshot', 'kalshi', 'v', '{}', %s, %s, %s, %s, %s) "
                 "ON CONFLICT (account) DO UPDATE SET equity = EXCLUDED.equity, marked_at = EXCLUDED.marked_at, "
                 "money = EXCLUDED.money", (name, capital, NOW, equity, marked_at, money))


def money_account(conn, name, equity, marked_at):
    account(conn, name, equity, marked_at, money=True)


def row(conn, bot="a"):
    with conn.cursor(row_factory=dict_row) as cur:
        return cur.execute("SELECT * FROM watch WHERE bot = %s", (bot,)).fetchone()


def bank(conn):
    with conn.cursor(row_factory=dict_row) as cur:
        return cur.execute("SELECT * FROM bankroll").fetchone()


def tick(conn, now=NOW, lim=BANK):
    watcher.tick(conn, LIMIT, now, lim)


def test_a_loss_past_the_limit_breaches_and_holds_until_the_next_day(conn):
    account(conn, "a", 1010.0)
    tick(conn)
    assert row(conn)["day_open"] == 1010 and row(conn)["breached_at"] is None
    account(conn, "a", 981.0)  # 2.9% of capital down
    tick(conn, NOW + dt.timedelta(minutes=1))
    assert row(conn)["breached_at"] is None
    account(conn, "a", 979.0)  # 3.1% down
    at = NOW + dt.timedelta(minutes=2)
    tick(conn, at)
    assert row(conn)["breached_at"] == at and row(conn)["stopped_at"] is None  # a breach only alerts
    account(conn, "a", 1050.0)  # a recovery does not clear it the same day
    tick(conn, NOW + dt.timedelta(minutes=3))
    assert row(conn)["breached_at"] == at
    tick(conn, NOW + dt.timedelta(days=1))
    assert row(conn)["breached_at"] is None and row(conn)["day_open"] == 1050


def test_the_drill_stops_entries_on_the_next_pass_and_ends_clean(conn):
    account(conn, "a", 1000.0)
    account(conn, "b", 1000.0)
    tick(conn)
    watcher.drill(conn, "b")
    at = NOW + dt.timedelta(minutes=1)
    tick(conn, at)
    b = row(conn, "b")
    assert (b["state"], b["stopped_at"], b["breached_at"]) == ("paused", at, at)
    assert row(conn)["stopped_at"] is None
    tick(conn, at + dt.timedelta(minutes=1))
    assert row(conn, "b")["stopped_at"] == at and row(conn, "b")["drill_at"] is not None  # a pass keeps the flag
    watcher.drill_end(conn, "b")
    tick(conn, at + dt.timedelta(minutes=2))
    b = row(conn, "b")
    assert (b["state"], b["drill_at"], b["breached_at"], b["stopped_at"]) == ("running", None, None, None)


def test_a_drill_needs_a_paper_account(conn):
    money_account(conn, "m", 1000.0, NOW)
    tick(conn)
    with pytest.raises(SystemExit):
        watcher.drill(conn, "m")
    assert row(conn, "m")["drill_at"] is None


def test_ending_no_drill_says_so(conn):
    account(conn, "a", 1000.0)
    tick(conn)
    with pytest.raises(SystemExit):
        watcher.drill_end(conn, "a")


def test_the_shipped_bankroll_is_the_one_ceiling_its_day_stop_and_the_hard_stop():
    assert watcher.limits(watcher.load_config()) == {"stage": "Stage 1", "cap": 500.0, "hard_stop": 0.15,
                                                     "day_stop": 100.0, "blind_after": 900}


def test_paper_accounts_are_not_the_bankroll(conn):
    account(conn, "a", 500.0)
    tick(conn)
    b = bank(conn)
    assert (b["accounts"], b["capital"], b["breached_at"]) == (0, 0.0, None)
    assert guard.killed(conn) is None


def test_money_over_the_cap_stops_every_money_account_and_holds_until_cleared(conn):
    for name in ("a", "b"):
        money_account(conn, name, 1000.0, NOW)
    for name in ("c", "d"):
        account(conn, name, 1000.0)
    tick(conn)
    assert bank(conn)["breached_at"] is None and row(conn)["stopped_at"] is None
    at = NOW + dt.timedelta(minutes=1)
    money_account(conn, "c", 1000.0, at)  # a third money account: 3000 of capital against a 2500 cap
    tick(conn, at)
    assert "over the bankroll ceiling of 2500.00" in bank(conn)["reason"]
    assert [row(conn, n)["stopped_at"] for n in "abcd"] == [at, at, at, None]
    assert "over the bankroll ceiling" in guard.killed(conn)
    account(conn, "c", 1000.0)
    tick(conn, NOW + dt.timedelta(days=1))
    assert bank(conn)["breached_at"] is not None and row(conn)["stopped_at"] == at
    watcher.bankroll_clear(conn)
    assert guard.killed(conn) is None and row(conn)["stopped_at"] == at  # nothing was started again


def test_a_fall_past_the_hard_stop_breaches(conn):
    money_account(conn, "a", 1100.0, NOW)
    money_account(conn, "b", 1000.0, NOW)
    tick(conn)
    assert bank(conn)["peak"] == 100.0
    money_account(conn, "a", 730.0, NOW)  # 370 under the peak; the hard stop is 375
    tick(conn, NOW + dt.timedelta(minutes=1))
    assert bank(conn)["accounts"] == 2 and bank(conn)["breached_at"] is None
    money_account(conn, "a", 725.0, NOW)
    tick(conn, NOW + dt.timedelta(minutes=2))
    assert "past the hard stop of 15% of 2500.00" in bank(conn)["reason"]


def test_clearing_a_bankroll_that_is_not_breached_says_so(conn):
    tick(conn)
    with pytest.raises(SystemExit):
        watcher.bankroll_clear(conn)


def test_a_money_account_past_the_day_stop_stops_every_money_account(conn):
    lim, live = {**BANK, "day_stop": 100.0}, "live-kalshi-longshot"
    money_account(conn, "a", 1000.0, NOW)
    account(conn, "b", 1000.0)
    money_account(conn, live, 1000.0, NOW)
    tick(conn, lim=lim)
    b = bank(conn)
    assert (b["accounts"], b["capital"], b["day_open"], b["breached_at"]) == (2, 2000.0, 0.0, None)
    later = NOW + dt.timedelta(minutes=1)
    money_account(conn, live, 901.0, later)  # 99 down: under the stop
    tick(conn, later, lim)
    assert bank(conn)["breached_at"] is None and row(conn)["stopped_at"] is None
    at = later + dt.timedelta(minutes=1)
    money_account(conn, live, 900.0, at)
    tick(conn, at, lim)
    assert "day stop of 100.00" in bank(conn)["reason"] and "day stop" in guard.killed(conn)
    assert row(conn)["stopped_at"] == at
    assert row(conn, live)["stopped_at"] == at and row(conn, live)["dry_run"] is False
    assert row(conn, "b")["stopped_at"] is None  # a paper account is not the bankroll
    # The stop holds into the next UTC day until a human clears it, and clearing resets the day's open.
    nxt = NOW + dt.timedelta(days=1)
    money_account(conn, "a", 1000.0, nxt)
    tick(conn, nxt, lim)
    assert bank(conn)["breached_at"] is not None and row(conn, live)["state"] == "paused"
    assert bank(conn)["blind"] == [live]  # its pass has not marked it since: blind, still closed
    watcher.bankroll_clear(conn)
    money_account(conn, live, 900.0, nxt + dt.timedelta(minutes=1))
    tick(conn, nxt + dt.timedelta(minutes=1), lim)
    assert bank(conn)["breached_at"] is None


def test_the_day_stop_opens_again_each_utc_day(conn):
    lim = {**BANK, "day_stop": 100.0}
    money_account(conn, "m", 1000.0, NOW)
    tick(conn, NOW, lim)
    money_account(conn, "m", 920.0, NOW + dt.timedelta(hours=11))  # 80 down by 23:00
    tick(conn, NOW + dt.timedelta(hours=11), lim)
    nxt = NOW + dt.timedelta(hours=13)
    money_account(conn, "m", 850.0, nxt)  # 150 down over two days: the new day opens at its first pass
    tick(conn, nxt, lim)
    assert bank(conn)["day_open"] == -150.0 and bank(conn)["breached_at"] is None
    money_account(conn, "m", 749.0, nxt + dt.timedelta(minutes=1))
    tick(conn, nxt + dt.timedelta(minutes=1), lim)
    assert "day's loss of 101.00" in bank(conn)["reason"]


def test_a_money_account_unread_past_blind_after_fails_closed(conn):
    money_account(conn, "a", 1000.0, NOW)
    money_account(conn, "b", 1000.0, NOW)
    tick(conn)
    at = NOW + dt.timedelta(seconds=900)
    money_account(conn, "a", 1000.0, at)
    tick(conn, at)
    assert bank(conn)["breached_at"] is None  # a late mark counts at its last one
    tick(conn, NOW + dt.timedelta(seconds=901))
    b = bank(conn)
    assert b["blind"] == ["b"] and "money account b unread past 900s, so the bankroll fails closed" in b["reason"]


@pytest.mark.parametrize("marked_at", [None, NOW - dt.timedelta(seconds=901)])
def test_a_money_lane_account_unmarked_or_stale_fails_closed(conn, marked_at):
    money_account(conn, "m", None if marked_at is None else 1000.0, marked_at)
    tick(conn)
    assert bank(conn)["blind"] == ["m"] and "fails closed" in guard.killed(conn)


# The systematic book (lab/system)

def book_day(conn, day: dt.date, equity: float, pnl: float, written_at: dt.datetime):
    conn.execute("INSERT INTO system_daily (book, run, day, equity, pnl, cost, funding, gross, idm, scale, written_at) "
                 "VALUES ('main', 'paper', %s, %s, %s, 0, 0, 0, 1, 1, %s)", (day, equity, pnl, written_at))


def test_the_paper_book_is_watched_from_its_newest_day(conn):
    from lab.system import books, store
    assert (watcher.BOOK_NAME, watcher.BOOK_RUN) == (books.MAIN, store.PAPER)
    tick(conn)
    assert row(conn, watcher.BOOK_ROW) is None   # no paper day yet: no row
    written = NOW - dt.timedelta(hours=6)
    book_day(conn, NOW.date() - dt.timedelta(days=2), 10_050.0, 50.0, written - dt.timedelta(days=1))
    book_day(conn, NOW.date() - dt.timedelta(days=1), 10_100.0, 50.0, written)
    conn.execute("INSERT INTO system_daily (book, run, day, equity, pnl, cost, funding, gross, idm, scale) VALUES "
                 "('main', 'replay', %s, 1, 0, 0, 0, 0, 1, 1)", (NOW.date(),))   # another run is not the paper's
    tick(conn)
    b = row(conn, watcher.BOOK_ROW)
    assert (b["capital"], b["equity"], b["seen_at"], b["checked_at"]) == (10_000.0, 10_100.0, written, NOW)
    assert (b["dry_run"], b["state"], b["breached_at"]) == (True, "running", None)
    assert conn.execute("SELECT count(*) FROM bankroll WHERE accounts > 0").fetchone()[0] == 0   # paper: not money


def test_a_paper_day_lost_past_the_limit_breaches_the_book(conn):
    book_day(conn, NOW.date() - dt.timedelta(days=1), 10_000.0, 0.0, NOW - dt.timedelta(hours=12))
    tick(conn)   # the UTC day opens on yesterday's mark
    at = NOW + dt.timedelta(minutes=5)
    book_day(conn, NOW.date(), 9_650.0, -350.0, at)   # the day's pass: 3.5% of capital down
    tick(conn, at)
    b = row(conn, watcher.BOOK_ROW)
    assert b["day_open"] == 10_000.0 and b["breached_at"] == at and b["stopped_at"] is None
