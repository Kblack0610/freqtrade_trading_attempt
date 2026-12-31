"""The status page's lane cards (web/lanes.py) from plain rows: no database."""

import datetime as dt

from web import lanes

NOW = dt.datetime(2026, 11, 13, 12, tzinfo=dt.timezone.utc)


def empty(**over) -> dict:
    read = {"stale_h": 2, "system_day": None, "prices": [], "book_late_h": 30, "paper": [], "paper_max_age_h": {}, "calls": [],
            "calls_cfg": {"slack_days": 4}, "venues": [], "recorder": [], "recorder_ages": (15, {}), "inputs": {"nws_high": NOW, "nws_obs": NOW, "nws_cli": NOW}, "bankroll": None, "watch": [], "guard_lifted": False}
    return read | over




def by_id(cards: list[dict]) -> dict:
    return {c["id"]: c for c in cards}


def test_every_lane_in_the_toml_has_a_reader_and_a_card():
    assert [lane["id"] for lane in lanes.load()] and {lane["id"] for lane in lanes.load()} == set(lanes.READERS)
    assert len(lanes.cards(empty(), NOW)) == len(lanes.READERS)


def test_an_empty_lane_is_no_data_never_green():
    cards = by_id(lanes.cards(empty(), NOW))
    for lane, c in cards.items():
        if lane != "money":  # the guard is code, so it is counted even with no rows
            assert c["level"] == "nodata" and c["big"] == "-", lane
    assert cards["money"]["level"] == "green" and cards["money"]["big"] == "Dry run"








def test_a_paper_account_is_stale_by_its_venues_age():
    paper = [{"account": "p1", "venue": "manifold", "marked_at": NOW - dt.timedelta(hours=3), "equity": 1000,
              "capital": 1000, "fills": 0, "settled": 0, "open_positions": 0}]
    assert by_id(lanes.cards(empty(paper=paper), NOW))["betting"]["level"] == "amber"
    assert by_id(lanes.cards(empty(paper=paper, paper_max_age_h={"manifold": 6}), NOW))["betting"]["level"] == "green"


def test_an_overdue_call_is_red_and_a_waiting_one_is_not():
    call = {"ticker": "SPY", "direction": "long", "entry_session": NOW.date() - dt.timedelta(days=30),
            "horizons": [1, 5], "scores": {"1": {"pnl": 0.01}}}
    cards = by_id(lanes.cards(empty(calls=[call]), NOW))
    assert cards["calls"]["level"] == "red" and cards["calls"]["first"][0]["sub"] == "5-session horizon unscored"
    fresh = call | {"entry_session": NOW.date()}
    assert by_id(lanes.cards(empty(calls=[fresh]), NOW))["calls"]["level"] == "green"






def test_a_venue_is_stale_by_its_own_sweep_cadence():
    venue = {"venue": "odds_api", "started_at": NOW, "ok": True, "error": None, "failed_1d": 0,
             "last_ok": NOW - dt.timedelta(hours=2)}
    assert by_id(lanes.cards(empty(recorder=[venue]), NOW))["recorder"]["level"] == "amber"
    six_hourly = empty(recorder=[venue], recorder_ages=(15, {"odds_api": 390}))
    assert by_id(lanes.cards(six_hourly, NOW))["recorder"]["level"] == "green"


def test_a_stale_or_unread_input_turns_the_recorder_card_amber():
    venue = {"venue": "kalshi", "started_at": NOW, "ok": True, "error": None, "failed_1d": 0, "last_ok": NOW}
    assert by_id(lanes.cards(empty(recorder=[venue]), NOW))["recorder"]["level"] == "green"
    for newest in ({}, {"nws_high": NOW - dt.timedelta(hours=4)}):
        card = by_id(lanes.cards(empty(recorder=[venue], inputs=newest), NOW))["recorder"]
        assert card["level"] == "amber" and card["first"][0]["text"] == "nws_cli"  # the first of three, all stale
        assert {"label": "inputs fresh", "value": "0 of 3", "level": "amber"} in card["parts"]


def test_a_late_paper_pass_or_a_stale_price_turns_the_system_lane_amber():
    day = {"day": NOW.date(), "written_at": NOW - dt.timedelta(hours=2)}
    price = {"instrument": "BTC", "final_at": NOW - dt.timedelta(hours=1), "max_h": 32}
    fine = by_id(lanes.cards(empty(system_day=day, prices=[price]), NOW))["system"]
    assert fine["level"] == "green" and fine["big"] == "1"
    late = day | {"written_at": NOW - dt.timedelta(hours=40)}
    assert by_id(lanes.cards(empty(system_day=late, prices=[price]), NOW))["system"]["level"] == "amber"
    stale = price | {"final_at": NOW - dt.timedelta(hours=60)}
    card = by_id(lanes.cards(empty(system_day=day, prices=[stale]), NOW))["system"]
    assert card["level"] == "amber" and card["first"][0]["text"] == "BTC" and card["big"] == "0"
