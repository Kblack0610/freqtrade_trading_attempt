import datetime as dt

from psycopg.types.json import Jsonb

from lab.crypto import tiers

DAY = dt.date(2026, 12, 1)
NOW = dt.datetime(2026, 12, 1, 3, tzinfo=dt.timezone.utc)


def acct(strategy, state="trial", overlay="", retired_on=None, why=None, exchange="binanceus"):
    name = f"shadow-{strategy}-{exchange}" + (f"-{overlay}" if overlay else "")
    return {"account": name, "strategy": strategy, "exchange": exchange, "state": state, "promoted_on": DAY,
            "retired_on": retired_on, "retired_why": why}


def test_each_strategy_and_venue_takes_its_highest_rung():
    now = tiers.current([acct("A"), acct("B", "winning"), acct("B", overlay="o1"), acct("C", "retired", why="x"),
                         acct("D", "retired", why="x"), acct("R")],
                        {("R", "binanceus"): ["league-r"], ("P", "kraken"): ["p2", "p1"]})
    assert {k: v[0] for k, v in now.items()} == {
        ("A", "binanceus"): "shadow", ("B", "binanceus"): "candidate", ("C", "binanceus"): "retired",
        ("D", "binanceus"): "retired", ("R", "binanceus"): "roster", ("P", "kraken"): "roster"}
    assert now[("P", "kraken")][1] == "roster pod p1, p2"
    assert now[("C", "binanceus")][1] == "shadow-C-binanceus retired: x"


def test_a_move_is_written_only_when_the_tier_changes_and_a_vanished_pod_retires():
    now = {("A", "x"): ("shadow", "opened"), ("B", "x"): ("roster", "pod")}
    first = tiers.moves({}, now, DAY)
    assert [(m["strategy"], m["from_tier"], m["to_tier"]) for m in first] == [("A", "", "shadow"), ("B", "", "roster")]
    assert tiers.moves({("A", "x"): "shadow", ("B", "x"): "roster"}, now, DAY) == []
    [gone] = tiers.moves({("A", "x"): "shadow", ("B", "x"): "roster"}, {("A", "x"): ("shadow", "opened")}, DAY)
    assert (gone["strategy"], gone["from_tier"], gone["to_tier"], gone["reason"]) == ("B", "roster", "retired", "left the roster")
    assert tiers.moves({("C", "x"): "retired"}, {}, DAY) == []


def open_account(conn, strategy, state="trial", why=None):
    conn.execute("INSERT INTO shadow_accounts (account, strategy, exchange, cohort, capital, promoted_on, entry, state, "
                 "retired_on, retired_why) VALUES (%s, %s, 'binanceus', 'short', 1000, %s, %s, %s, %s, %s)",
                 (f"shadow-{strategy}-binanceus", strategy, DAY, Jsonb({}), state, DAY if why else None, why))


def history(conn):
    return conn.execute("SELECT strategy, day, from_tier, to_tier FROM tier_moves ORDER BY id").fetchall()


def test_a_shadow_promotion_and_a_retire_append_dated_moves_and_set_the_tier(conn):
    open_account(conn, "A")
    assert tiers.run(conn, DAY, NOW)["tier_moves"] == 1
    assert tiers.run(conn, DAY, NOW)["tier_moves"] == 0  # a rerun on an unchanged ladder appends nothing
    later = DAY + dt.timedelta(days=5)
    conn.execute("UPDATE shadow_accounts SET state = 'winning'")
    tiers.run(conn, later, NOW)
    conn.execute("INSERT INTO bots (name, exchange, strategy, last_seen) VALUES ('winners-binanceus-a', 'binanceus', 'A', %s)", (NOW,))
    tiers.run(conn, later, NOW)
    conn.execute("UPDATE shadow_accounts SET state = 'retired', retired_on = %s, retired_why = 'lost its edge'", (later,))
    out = tiers.run(conn, later + dt.timedelta(days=2), NOW + dt.timedelta(days=2))  # the pod is unseen for two days
    assert out == {"tier_moves": 1, "tiers": {"retired": 1, "shadow": 0, "candidate": 0, "roster": 0}}
    assert history(conn) == [("A", DAY, "", "shadow"), ("A", later, "shadow", "candidate"),
                             ("A", later, "candidate", "roster"), ("A", later + dt.timedelta(days=2), "roster", "retired")]
    assert conn.execute("SELECT tier, reason FROM tiers").fetchone() == ("retired", "shadow-A-binanceus retired: lost its edge")


def test_a_shadow_retire_without_a_pod_moves_straight_to_retired(conn):
    open_account(conn, "B")
    tiers.run(conn, DAY, NOW)
    conn.execute("UPDATE shadow_accounts SET state = 'retired', retired_on = %s, retired_why = %s", (DAY, "drawdown 31.0% past 30%"))
    tiers.run(conn, DAY + dt.timedelta(days=1), NOW)
    assert history(conn) == [("B", DAY, "", "shadow"), ("B", DAY + dt.timedelta(days=1), "shadow", "retired")]
