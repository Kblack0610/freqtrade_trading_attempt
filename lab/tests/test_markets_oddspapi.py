"""Contract tests for the OddsPapi adapter, on responses shaped from its v5 OpenAPI spec (read 2026-12-01; no key
to record live yet)."""

import datetime as dt

import pandas as pd
import pytest
import requests
from lab.tests.markets_fakes import Resp, Session

from lab.events import families
from lab.events.backtest import Market
from lab.sports.oddspapi import OddsPapi

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 2, 6, tzinfo=UTC)


def cfg(**kw):
    return {"base_url": "https://papi.test/en", "sport_id": 25, "tournaments": [770], "hours_ahead": 24,
            "max_fixtures": 10, "page_gap_s": 0, "retries": 1, **kw}


def papi(session, **kw):
    return OddsPapi(cfg(**kw), session, sleep=lambda _: None, key="k", now=lambda: NOW)


def test_a_sweep_reads_the_upcoming_fixtures_then_each_full_match_totals_line_of_each_book():
    s = Session((200, "oddspapi_fixtures.json"), (200, "oddspapi_markets.json"), (200, "oddspapi_odds.json"))
    [page] = list(papi(s, bookmakers=["bet365", "pinnacle"]).open_markets())
    start = int(NOW.timestamp())
    assert s.calls == [
        ("https://papi.test/en/fixtures", {"apiKey": "k", "sportId": 25, "startTimeFrom": start,
                                           "startTimeTo": start + 86400}),
        ("https://papi.test/en/markets", {"apiKey": "k", "sportId": 25}),
        ("https://papi.test/en/fixtures/odds", {"apiKey": "k", "fixtureId": "id2500077001",
                                                "bookmakers": "bet365,pinnacle"})]  # TT Cup is not a configured tournament
    # the game-1 total, the moneyline and the inactive pinnacle over are left out
    assert [q.outcome for q in page] == ["bet365:Over 74.5", "bet365:Under 74.5", "pinnacle:Over 74.5",
                                         "pinnacle:Under 74.5", "pinnacle:Under 76.5"]
    q = page[2]
    assert (q.market_id, q.market_type, q.series_id, q.title, q.subtitle) == (
        "id2500077001:totals", "totals", "tabletennis_770", "Ann Svoboda at Bea Novak", "Liga Pro")
    assert q.ask == pytest.approx(1 / 1.87) and q.bid is None
    assert q.close_time == dt.datetime(2026, 12, 2, 16, tzinfo=UTC)


def test_max_fixtures_takes_the_soonest_and_no_fixture_costs_no_markets_call():
    s = Session((200, "oddspapi_fixtures.json"), (200, "oddspapi_markets.json"), (200, "oddspapi_odds.json"))
    pages = list(papi(s, tournaments=[], max_fixtures=1).open_markets())
    assert len(pages) == 1 and s.calls[2][1]["fixtureId"] == "id2500088001"  # TT Cup starts 20 min earlier
    s = Session((200, []))
    assert list(papi(s).open_markets()) == [] and len(s.calls) == 1


def test_a_finished_fixture_resolves_to_the_points_of_every_game():
    s = Session((200, "oddspapi_fixtures.json"))
    [(rs, cursor)] = list(papi(s).resolutions(NOW - dt.timedelta(hours=1)))
    assert cursor is None and s.calls[0][1]["startTimeFrom"] == int((NOW - dt.timedelta(hours=25)).timestamp())
    # 11+8, 9+11, 12+10, 11+6; the 3-0 with no per-game scores and the cancelled one are not resolved
    assert [(r.market_id, r.result, r.value) for r in rs] == [("id2500077002:totals", "Total 78", 1.0)]
    assert rs[0].settled_at == dt.datetime(2026, 12, 1, 17, 31, 5, tzinfo=UTC)


def test_the_recorded_quotes_make_a_line_book_tt_totals_reads():
    s = Session((200, "oddspapi_fixtures.json"), (200, "oddspapi_markets.json"), (200, "oddspapi_odds.json"))
    [page] = list(papi(s).open_markets())
    quotes = pd.DataFrame([{"market_id": q.market_id, "outcome": q.outcome, "ts": NOW, "bid": q.bid, "ask": q.ask}
                           for q in page])
    m = page[0]
    markets = {m.market_id: Market(m.market_id, None, m.series_id, m.title, m.subtitle, m.market_type, None,
                                   m.close_time)}
    book, lm, _, fair = families.line_book(quotes, markets, {}, 1000)
    assert list(lm) == ["id2500077001:totals|74.5"]  # 76.5 has no live over, so no row
    row = book.iloc[0]
    assert row["ask"] == pytest.approx(1 / 1.87) and row["bid"] == pytest.approx(1 - 1 / 1.95)  # best book each side
    assert fair[("id2500077001:totals|74.5", pd.Timestamp(NOW).value)] == pytest.approx(0.5, abs=0.03)


class HttpErr(Resp):
    def raise_for_status(self):
        e = requests.HTTPError("401 for url https://papi.test/en/fixtures?apiKey=secret-key")
        e.response = self
        raise e


def test_an_http_error_names_the_path_and_never_the_key():
    s = Session(HttpErr(401))
    with pytest.raises(RuntimeError, match=r"^oddspapi: HTTP 401 on /fixtures$") as e:
        list(OddsPapi(cfg(), s, sleep=lambda _: None, key="secret-key", now=lambda: NOW).open_markets())
    assert e.value.__cause__ is None and e.value.__suppress_context__


def test_no_key_refuses_to_start(monkeypatch):
    monkeypatch.delenv("ODDSPAPI_KEY", raising=False)
    with pytest.raises(RuntimeError, match="ODDSPAPI_KEY"):
        OddsPapi(cfg(), Session())
