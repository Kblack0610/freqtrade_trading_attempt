import pytest

from lab.events import paper
from lab.money import leagues


def test_drawdown_is_the_fall_from_the_curves_peak():
    assert leagues.drawdown(1000, [10, -30, 5]) == pytest.approx(30 / 1010)
    assert leagues.drawdown(1000, [10, 10]) == 0.0  # only rising: a drawdown of nothing, not unknown
    assert leagues.drawdown(1000, []) is None and leagues.drawdown(0, [5]) is None


def test_an_event_row_has_every_scorecard_column():
    event = leagues.event_rows([{"account": "a", "family": "longshot", "params": {}, "capital": 1000, "equity": 1100,
                                 "realized": 90, "open_positions": 1, "fills": 4, "settled": 3, "retired_at": None,
                                 "stopped_at": None, "breached_at": None, "state": "running", "marked_at": None}],
                               {"a": [50, 40]}, paper.rule_of)[0]
    assert tuple(k for k in event if k != "href") == leagues.COLUMNS
    assert event["ret"] == pytest.approx(0.1) and event["watch"] == "running"


def test_an_unmarked_account_has_no_return_and_a_retired_one_says_so():
    row = leagues.row("a", "", "r", 1000, None, 0, 0, 0, 0, None, leagues.watch_state(retired_at=1, stopped_at=1), None)
    assert row["ret"] is None and row["watch"] == "retired"


def test_a_rule_reads_in_words_and_a_params_mismatch_falls_back_to_the_family():
    params = {"buy": "yes", "lo": 0.9, "hi": 0.99, "hours": 24}
    assert paper.rule_of("longshot", params) == "longshot: buy yes when the yes mid is 0.90-0.99, within 24 h of close"
    assert paper.rule_of("longshot", {}) == "longshot"
