import datetime as dt

import pytest
from psycopg.rows import dict_row

from lab.money import guard, watcher

NOW = dt.datetime(2026, 11, 5, 12, tzinfo=dt.timezone.utc)
LIMIT = 0.03
BANK = {"stage": "Stage 1", "cap": 2500.0, "hard_stop": 0.15, "day_stop": 1000.0, "blind_after": 900}


class Bots:
    """Fake bot APIs, by roster index: profit and state to report, open trades, a failure to raise, writes seen."""

    def __init__(self, *profits):
        self.profit = list(profits)
        self.state = ["running"] * len(profits)
        self.dry_run = [True] * len(profits)
        self.down = set()
        self.refuse_stop = False
        self.posts = []
        self.trades = [[] for _ in profits]

    def __call__(self, i, path, method="GET"):
        if method == "DELETE":
            self.posts.append((i, f"DELETE {path}"))
            for t in self.trades[i]:
                if path == f"trades/{t['trade_id']}/open-order":
                    t["orders"] = [{**o, "is_open": False} for o in t["orders"]]
            return {}
        if method == "POST":
            if path == "stopentry" and self.refuse_stop:
                raise OSError("refused")
            self.posts.append((i, path))
            self.state[i] = "paused" if path == "stopentry" else "running"
            return {}
        if i in self.down:
            raise OSError("connection refused")
        if path == "status":
            return self.trades[i]
        return {"show_config": {"dry_run": self.dry_run[i], "state": self.state[i]},
                "profit": {"profit_all_coin": self.profit[i]},
                "balance": {"starting_capital": 1000.0}}[path]


def row(conn, bot="a"):
    with conn.cursor(row_factory=dict_row) as cur:
        return cur.execute("SELECT * FROM watch WHERE bot = %s", (bot,)).fetchone()


def tick(conn, bots, now=NOW, names=("a",)):
    watcher.tick(conn, list(names), LIMIT, bots, now, BANK)


def test_a_loss_past_the_limit_breaches_and_holds_until_the_next_day(conn):
    bots = Bots(10.0)
    tick(conn, bots)
    assert row(conn)["day_open"] == 1010 and row(conn)["breached_at"] is None
    bots.profit[0] = -19.0  # 2.9% of capital down
    tick(conn, bots, NOW + dt.timedelta(minutes=1))
    assert row(conn)["breached_at"] is None
    bots.profit[0] = -21.0  # 3.1% down
    at = NOW + dt.timedelta(minutes=2)
    tick(conn, bots, at)
    assert row(conn)["breached_at"] == at
    bots.profit[0] = 50.0  # a recovery does not clear it the same day
    tick(conn, bots, NOW + dt.timedelta(minutes=3))
    assert row(conn)["breached_at"] == at
    tick(conn, bots, NOW + dt.timedelta(days=1))
    assert row(conn)["breached_at"] is None and row(conn)["day_open"] == 1050


def test_a_real_breach_only_alerts_at_stage_0(conn):
    bots = Bots(0.0)
    tick(conn, bots)
    bots.profit[0] = -100.0
    tick(conn, bots, NOW + dt.timedelta(minutes=1))
    assert row(conn)["breached_at"] is not None and row(conn)["stopped_at"] is None
    assert bots.posts == []


def test_an_unseen_bot_keeps_its_last_good_read_and_the_others_carry_on(conn):
    bots = Bots(5.0, 7.0)
    tick(conn, bots, names=("a", "b"))
    bots.down.add(0)
    bots.profit[1] = 8.0
    later = NOW + dt.timedelta(minutes=1)
    tick(conn, bots, later, names=("a", "b"))
    a = row(conn)
    assert a["checked_at"] == later and a["seen_at"] == NOW and "refused" in a["error"] and a["equity"] == 1005
    assert row(conn, "b")["equity"] == 1008
    bots.down.clear()
    tick(conn, bots, later + dt.timedelta(minutes=1), names=("a", "b"))
    assert row(conn)["error"] is None


def test_a_bot_never_seen_still_gets_a_row_the_alert_can_age(conn):
    bots = Bots(0.0)
    bots.down.add(0)
    tick(conn, bots)
    assert row(conn)["seen_at"] == NOW and row(conn)["equity"] is None
    bots.down.clear()
    tick(conn, bots, NOW + dt.timedelta(minutes=1))
    assert row(conn)["day_open"] == 1000


def test_an_unpriced_open_trade_is_unseen_not_flat(conn):
    bots = Bots(float("nan"))
    tick(conn, bots)
    assert "no usable equity" in row(conn)["error"]


def test_the_drill_stops_entries_on_the_next_pass_and_ends_clean(conn):
    bots = Bots(0.0, 0.0)
    names = ("a", "b")
    tick(conn, bots, names=names)
    watcher.drill(conn, "b")
    at = NOW + dt.timedelta(minutes=1)
    tick(conn, bots, at, names=names)
    assert bots.posts == [(1, "stopentry")]
    assert row(conn, "b")["stopped_at"] == at and row(conn, "b")["breached_at"] == at
    tick(conn, bots, at + dt.timedelta(minutes=1), names=names)
    assert bots.posts == [(1, "stopentry")] and row(conn, "b")["state"] == "paused"
    assert row(conn, "b")["drill_at"] is not None  # a pass must not overwrite the flag

    bots.state[1] = "running"  # the pod restarted mid-drill
    tick(conn, bots, at + dt.timedelta(minutes=2), names=names)
    assert bots.posts == [(1, "stopentry")] * 2 and row(conn, "b")["stopped_at"] == at

    watcher.drill_end(conn, "b", list(names), bots)
    assert bots.posts[-1] == (1, "start")
    tick(conn, bots, at + dt.timedelta(minutes=3), names=names)
    b = row(conn, "b")
    assert (b["state"], b["drill_at"], b["breached_at"], b["stopped_at"]) == ("running", None, None, None)
    assert len(bots.posts) == 3


def test_a_refused_stop_is_recorded_and_retried(conn):
    bots = Bots(0.0, 0.0)
    names = ("a", "b")
    tick(conn, bots, names=names)
    watcher.drill(conn, "a")
    bots.refuse_stop = True
    tick(conn, bots, NOW + dt.timedelta(minutes=1), names=names)
    assert "stopentry" in row(conn)["error"] and row(conn)["stopped_at"] is None
    assert row(conn, "b")["checked_at"] == NOW + dt.timedelta(minutes=1)
    bots.refuse_stop = False
    tick(conn, bots, NOW + dt.timedelta(minutes=2), names=names)
    assert row(conn)["stopped_at"] is not None


def test_a_drill_needs_a_dry_run_bot(conn):
    bots = Bots(0.0)
    bots.dry_run[0] = False
    tick(conn, bots)
    with pytest.raises(SystemExit):
        watcher.drill(conn, "a")
    conn.execute("UPDATE watch SET drill_at = now()")  # and if the flag gets there anyway
    tick(conn, bots, NOW + dt.timedelta(minutes=1))
    assert bots.posts == []


def test_ending_no_drill_starts_nothing(conn):
    bots = Bots(0.0)
    tick(conn, bots)
    with pytest.raises(SystemExit):
        watcher.drill_end(conn, "a", ["a"], bots)
    assert bots.posts == []


def bank(conn):
    with conn.cursor(row_factory=dict_row) as cur:
        return cur.execute("SELECT * FROM bankroll").fetchone()


def test_the_shipped_bankroll_is_the_one_ceiling_its_day_stop_and_the_hard_stop():
    assert watcher.limits(watcher.load_config()) == {"stage": "Stage 1", "cap": 500.0, "hard_stop": 0.15,
                                                     "day_stop": 100.0, "blind_after": 900}


def test_dry_run_bots_are_not_the_bankroll(conn):
    tick(conn, Bots(-500.0), names=("a",))
    b = bank(conn)
    assert (b["accounts"], b["capital"], b["breached_at"]) == (0, 0.0, None)
    assert guard.killed(conn) is None


def test_money_over_the_cap_stops_every_money_account_and_holds_until_cleared(conn):
    names = ("a", "b", "c", "d")
    bots = Bots(0.0, 0.0, 0.0, 0.0)
    bots.dry_run = [False, False, True, True]
    tick(conn, bots, names=names)
    assert bank(conn)["breached_at"] is None and bots.posts == []
    bots.dry_run[2] = False  # a third money account: 3000 of capital against a 2500 cap
    tick(conn, bots, NOW + dt.timedelta(minutes=1), names=names)
    assert "over the bankroll ceiling of 2500.00" in bank(conn)["reason"]
    assert sorted(bots.posts) == [(0, "stopentry"), (1, "stopentry"), (2, "stopentry")]
    assert "over the bankroll ceiling" in guard.killed(conn)
    bots.dry_run[2] = True
    tick(conn, bots, NOW + dt.timedelta(days=1), names=names)
    assert bank(conn)["breached_at"] is not None and row(conn, "a")["stopped_at"] is not None
    watcher.bankroll_clear(conn)
    assert guard.killed(conn) is None and len(bots.posts) == 3  # nothing was started again


def test_a_fall_past_the_hard_stop_breaches_and_an_unseen_bot_counts_at_its_last_read(conn):
    names = ("a", "b")
    bots = Bots(100.0, 0.0)
    bots.dry_run = [False, False]
    tick(conn, bots, names=names)
    assert bank(conn)["peak"] == 100.0
    bots.down.add(1)
    bots.profit[0] = -270.0  # 370 under the peak; the hard stop is 375
    tick(conn, bots, NOW + dt.timedelta(minutes=1), names=names)
    assert bank(conn)["accounts"] == 2 and bank(conn)["breached_at"] is None
    bots.profit[0] = -275.0
    tick(conn, bots, NOW + dt.timedelta(minutes=2), names=names)
    assert "past the hard stop of 15% of 2500.00" in bank(conn)["reason"]
    assert bots.posts == [(0, "stopentry")]


def test_clearing_a_bankroll_that_is_not_breached_says_so(conn):
    tick(conn, Bots(0.0))
    with pytest.raises(SystemExit):
        watcher.bankroll_clear(conn)


def money_account(conn, name, equity, marked_at, capital=1000.0):
    """A lane account that holds money, as a lane's live pass would write it."""
    conn.execute("INSERT INTO paper_accounts (account, family, venue, variant, params, capital, started_at, equity, "
                 "marked_at, money) VALUES (%s, 'longshot', 'kalshi', 'v', '{}', %s, %s, %s, %s, true) "
                 "ON CONFLICT (account) DO UPDATE SET equity = EXCLUDED.equity, marked_at = EXCLUDED.marked_at",
                 (name, capital, NOW, equity, marked_at))


def entry(trade_id, is_open=True, entry_side=True):
    return {"trade_id": trade_id, "orders": [{"ft_is_entry": entry_side, "is_open": is_open}]}


def test_an_events_money_account_past_the_day_stop_stops_every_money_account_and_cancels_resting_entries(conn):
    lim = {**BANK, "cap": 2500.0, "day_stop": 100.0}
    names = ("a", "b")
    bots = Bots(0.0, 0.0)
    bots.dry_run = [False, True]
    bots.trades[0] = [entry(7), entry(8, is_open=False), entry(9, entry_side=False)]
    money_account(conn, "live-kalshi-longshot", 1000.0, NOW)
    watcher.tick(conn, list(names), LIMIT, bots, NOW, lim)
    b = bank(conn)
    assert (b["accounts"], b["capital"], b["day_open"], b["breached_at"]) == (2, 2000.0, 0.0, None)
    later = NOW + dt.timedelta(minutes=1)
    money_account(conn, "live-kalshi-longshot", 901.0, later)  # 99 down: under the stop
    watcher.tick(conn, list(names), LIMIT, bots, later, lim)
    assert bank(conn)["breached_at"] is None and bots.posts == []
    at = later + dt.timedelta(minutes=1)
    money_account(conn, "live-kalshi-longshot", 900.0, at)
    watcher.tick(conn, list(names), LIMIT, bots, at, lim)
    assert "day stop of 100.00" in bank(conn)["reason"] and "day stop" in guard.killed(conn)
    # The money bot stops and its one resting entry is cancelled; a filled entry and an exit order are left alone.
    assert bots.posts == [(0, "stopentry"), (0, "DELETE trades/7/open-order")]
    assert row(conn, "live-kalshi-longshot")["stopped_at"] == at and row(conn, "live-kalshi-longshot")["dry_run"] is False
    assert row(conn, "b")["stopped_at"] is None  # a dry-run bot is not the bankroll
    # The stop holds into the next UTC day until a human clears it, and clearing resets the day's open.
    watcher.tick(conn, list(names), LIMIT, bots, NOW + dt.timedelta(days=1), lim)
    assert bank(conn)["breached_at"] is not None and row(conn, "live-kalshi-longshot")["state"] == "paused"
    assert bank(conn)["blind"] == ["live-kalshi-longshot"]  # its pass has not marked it since: blind, still closed
    watcher.bankroll_clear(conn)
    money_account(conn, "live-kalshi-longshot", 900.0, NOW + dt.timedelta(days=1, minutes=1))
    watcher.tick(conn, list(names), LIMIT, bots, NOW + dt.timedelta(days=1, minutes=1), lim)
    assert bank(conn)["breached_at"] is None


def test_the_day_stop_opens_again_each_utc_day(conn):
    lim = {**BANK, "day_stop": 100.0}
    money_account(conn, "m", 1000.0, NOW)
    watcher.tick(conn, [], LIMIT, Bots(), NOW, lim)
    money_account(conn, "m", 920.0, NOW + dt.timedelta(hours=11))  # 80 down by 23:00
    watcher.tick(conn, [], LIMIT, Bots(), NOW + dt.timedelta(hours=11), lim)
    nxt = NOW + dt.timedelta(hours=13)
    money_account(conn, "m", 850.0, nxt)  # 150 down over two days: the new day opens at its first pass
    watcher.tick(conn, [], LIMIT, Bots(), nxt, lim)
    assert bank(conn)["day_open"] == -150.0 and bank(conn)["breached_at"] is None
    money_account(conn, "m", 749.0, nxt + dt.timedelta(minutes=1))
    watcher.tick(conn, [], LIMIT, Bots(), nxt + dt.timedelta(minutes=1), lim)
    assert "day's loss of 101.00" in bank(conn)["reason"]


def test_a_money_bot_unread_past_blind_after_fails_closed(conn):
    bots = Bots(0.0, 0.0)
    bots.dry_run = [False, False]
    names = ["a", "b"]
    watcher.tick(conn, names, LIMIT, bots, NOW, BANK)
    bots.down.add(1)
    watcher.tick(conn, names, LIMIT, bots, NOW + dt.timedelta(seconds=900), BANK)
    assert bank(conn)["breached_at"] is None  # one missed read counts at its last good one
    watcher.tick(conn, names, LIMIT, bots, NOW + dt.timedelta(seconds=901), BANK)
    b = bank(conn)
    assert b["blind"] == ["b"] and "money account b unread past 900s, so the bankroll fails closed" in b["reason"]
    assert bots.posts == [(0, "stopentry")]


@pytest.mark.parametrize("marked_at", [None, NOW - dt.timedelta(seconds=901)])
def test_a_money_lane_account_unmarked_or_stale_fails_closed(conn, marked_at):
    money_account(conn, "m", None if marked_at is None else 1000.0, marked_at)
    watcher.tick(conn, [], LIMIT, Bots(), NOW, BANK)
    assert bank(conn)["blind"] == ["m"] and "fails closed" in guard.killed(conn)


# The systematic book (lab/system)

def book_day(conn, day: dt.date, equity: float, pnl: float, written_at: dt.datetime):
    conn.execute("INSERT INTO system_daily (book, day, equity, pnl, cost, funding, gross, idm, scale, written_at) "
                 "VALUES ('paper', %s, %s, %s, 0, 0, 0, 1, 1, %s)", (day, equity, pnl, written_at))


def test_the_paper_book_is_watched_from_its_newest_day(conn):
    from lab.system import store
    assert watcher.BOOK_NAME == store.PAPER
    tick(conn, Bots(), names=())
    assert row(conn, watcher.BOOK_ROW) is None   # no paper day yet: no row
    written = NOW - dt.timedelta(hours=6)
    book_day(conn, NOW.date() - dt.timedelta(days=2), 10_050.0, 50.0, written - dt.timedelta(days=1))
    book_day(conn, NOW.date() - dt.timedelta(days=1), 10_100.0, 50.0, written)
    conn.execute("INSERT INTO system_daily (book, day, equity, pnl, cost, funding, gross, idm, scale) VALUES "
                 "('replay', %s, 1, 0, 0, 0, 0, 1, 1)", (NOW.date(),))   # another book is not the paper's
    tick(conn, Bots(), names=())
    b = row(conn, watcher.BOOK_ROW)
    assert (b["capital"], b["equity"], b["seen_at"], b["checked_at"]) == (10_000.0, 10_100.0, written, NOW)
    assert (b["dry_run"], b["state"], b["breached_at"]) == (True, "running", None)
    assert conn.execute("SELECT count(*) FROM bankroll WHERE accounts > 0").fetchone()[0] == 0   # paper: not money


def test_a_paper_day_lost_past_the_limit_breaches_the_book(conn):
    book_day(conn, NOW.date() - dt.timedelta(days=1), 10_000.0, 0.0, NOW - dt.timedelta(hours=12))
    tick(conn, Bots(), names=())   # the UTC day opens on yesterday's mark
    at = NOW + dt.timedelta(minutes=5)
    book_day(conn, NOW.date(), 9_650.0, -350.0, at)   # the day's pass: 3.5% of capital down
    tick(conn, Bots(), at, names=())
    b = row(conn, watcher.BOOK_ROW)
    assert b["day_open"] == 10_000.0 and b["breached_at"] == at and b["stopped_at"] is None
