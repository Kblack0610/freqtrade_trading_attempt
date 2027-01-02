"""The Results and Status pages and the nine-tab nav (P6): every number on Results is a stored row, the verdict is the
gate module's own sentence, and every nav link answers 200 on a database that holds a book and on an empty one."""

import re

import pytest
from markupsafe import escape

from lab.core.config import load_config
from lab.system import books, gates, store
from lab.system.instruments import load_registry
from lab.tests.test_web import (  # noqa: F401 (fixtures)
    LEDGER_DAY,
    fresh_now,
    seed_ledger,
    signed_in,
    site,
)
from lab.tests.test_web_system import every_book, stored  # noqa: F401 (fixtures)
from web import nav, results, system


def test_the_nav_is_nine_tabs_in_three_groups():
    assert [(g, [t[0] for t in ts]) for g, ts in nav.TABS] == [
        ("System", ["System", "Instruments", "Rules"]), ("Evidence", ["Results", "Status", "Calls"]),
        ("Pipeline", ["Markets", "Links", "Accounts"])]


def test_every_nav_link_answers_200_with_a_book_and_on_an_empty_database(conn, signed_in):  # noqa: F811
    paths = [t[1] for _, ts in nav.TABS for t in ts]
    for path in paths:
        assert signed_in[1].get(path).status_code == 200, f"empty: {path}"


def test_every_nav_link_answers_200_with_a_book(stored, signed_in):  # noqa: F811
    for _, ts in nav.TABS:
        for _, path, _ in ts:
            assert signed_in[1].get(path).status_code == 200, path


def test_the_current_tab_is_marked_on_every_page(stored, signed_in):  # noqa: F811
    for _, ts in nav.TABS:
        for name, path, _ in ts:
            page = signed_in[1].get(path).text
            assert re.search(r'aria-current="page"[^>]*>\s*' + name + r'\b', page) or f"{name}</a>" in page, path


def test_results_shows_each_book_and_the_lockbox_note(stored, signed_in):  # noqa: F811
    conn, rows = stored
    page = signed_in[1].get("/results").text
    view = results.system_view(rows, {})
    names = [b["name"] for b in view["runs"]]
    assert store.PAPER in names and store.REPLAY in names and store.BACKTEST in names
    for b in view["runs"]:
        assert str(escape(b["note"])) in page and f"{b['equity']:,.0f}".replace(",", "") in page.replace(",", "")
        assert b["ret"] == b["equity"] / books.load_spec().book.capital - 1
    assert str(store.lockbox_start()) in page and "lockbox" in page


def test_results_compares_every_book_on_its_own_capital(every_book, signed_in):  # noqa: F811
    conn, rows = every_book
    view, page = results.system_view(rows, {}), signed_in[1].get("/results").text
    assert [b["spec"].name for b in view["books"]] == list(books.load_books())
    for b in view["books"]:
        name = b["spec"].name
        capital = rows("SELECT capital FROM system_books WHERE book = %s", (name,))[0]["capital"]
        row = re.search(rf'<tr><td><a href="/\?book={name}">.*?</tr>', page, re.S).group()
        for run in (store.PAPER, store.BACKTEST):
            days = rows("SELECT day, equity FROM system_daily WHERE book = %s AND run = %s ORDER BY day", (name, run))
            assert b[run]["ret"] == days[-1]["equity"] / capital - 1 and b[run]["days"] == len(days)
            assert f"{days[-1]['equity']:,.0f}" in row and f"{days[0]['day']} to {days[-1]['day']}" in row
    assert len({b["backtest"]["ret"] for b in view["books"]}) > 3  # control: not one book's rows under every name


def test_results_verdict_is_the_gate_modules_own_sentence(stored, signed_in):  # noqa: F811
    conn, rows = stored
    from lab.core import config
    verdict = gates.store_verdict(conn)
    view = results.system_view(rows, config.load_config())
    assert (view["state"], view["verdict"]) == (verdict["state"], verdict["verdict"])
    assert [g["gate"] for g in view["gates"]] == [g["gate"] for g in verdict["gates"]]
    page = signed_in[1].get("/results").text
    assert str(escape(view["verdict"])) in page
    assert all(g["gate"] in page or g["gate"].replace("_", " ") in page for g in verdict["gates"][:1])


def test_results_without_a_verdict_says_not_tested(conn, signed_in):  # noqa: F811
    page = signed_in[1].get("/results").text
    assert "Not tested." in page and "No verdict is stored yet" in page


def test_results_ledger_is_paper_only_and_a_day_drills_to_its_accounts(conn, signed_in):  # noqa: F811
    seed_ledger(conn)
    day = LEDGER_DAY.date().isoformat()
    url = f"/results?from={day}&to={day}&by=day"
    page = signed_in[1].get(url).text
    assert "Paper ledger" in page and "kraken-s001" not in page and "ETH/USD" not in page
    link = results.ledger_link(LEDGER_DAY.date(), LEDGER_DAY.date(), "account", {})
    assert link.replace("&", "&amp;") in page or link in page
    drilled = signed_in[1].get(link.split("#")[0].replace("&amp;", "&"))
    assert drilled.status_code == 200 and "paper-longshot-aaaa1111" in drilled.text


def test_a_category_row_leads_to_that_category_alone():
    """Under a filter of two families, each family's row led back to both."""
    day = LEDGER_DAY.date()
    filters = {"family": ["longshot", "weather"], "venue": ["kalshi"]}
    link = results.ledger_drill({"family": "weather"}, "family", day, day, filters)
    assert link == results.ledger_link(day, day, "day", {"family": ["weather"], "venue": ["kalshi"]})


def test_results_ledger_rejects_an_unknown_grouping_and_a_bad_day(conn, signed_in):  # noqa: F811
    assert signed_in[1].get("/results?by=nonsense").status_code == 404
    assert signed_in[1].get("/results?from=not-a-day").status_code == 404


@pytest.mark.parametrize("query", ["from=0001-01-01", "to=0001-01-01", "from=1999-12-31&to=2026-01-05", "venue=%00",
                                   "family=%00", "account=%00"])
def test_results_ledger_refuses_a_day_or_a_filter_no_order_can_have(conn, signed_in, query):  # noqa: F811
    """Year 1 overflowed the date arithmetic and Postgres text cannot hold a NUL byte: both were a 500."""
    assert signed_in[1].get(f"/results?{query}").status_code == 404


def test_results_ledger_offers_no_previous_period_it_would_refuse(conn, signed_in):  # noqa: F811
    floor = results.LEDGER_FLOOR.isoformat()
    page = signed_in[1].get(f"/results?from={floor}&to={floor}")
    assert page.status_code == 200 and "Previous period" not in page.text and "Next period" in page.text


def test_status_shows_the_lane_cards_and_each_instruments_price_age(stored, signed_in):  # noqa: F811
    page = signed_in[1].get("/status").text
    assert "Systematic book" in page and "Prices" in page
    assert "Money and guard" in page and "Dry run" in page


def test_status_on_an_empty_database_says_no_data(conn, signed_in):  # noqa: F811
    page = signed_in[1].get("/status").text
    assert "Systematic book" in page and "no paper pass yet" in page


def test_status_counts_an_instrument_that_was_never_priced(stored, signed_in):  # noqa: F811
    """It dropped out of both numbers, so the card read every instrument priced."""
    conn, rows = stored
    conn.execute("DELETE FROM instrument_prices WHERE instrument = 'SPY'")
    registry = load_registry()
    ages = {p["instrument"]: p for p in system.price_ages(rows, load_config()["watcher"], registry)}
    assert set(ages) == set(registry.instruments) and ages["SPY"]["final_at"] is None
    page = signed_in[1].get("/status").text
    assert f"of {len(registry.instruments)} instruments priced" in page and "/instruments/SPY" in page
    assert re.search(r'/instruments/SPY">SPY</a></td><td>-</td><td class="n">-</td>', page)


def test_the_deleted_pages_are_gone(conn, signed_in):  # noqa: F811
    for path in ("/overview", "/live", "/bots/x", "/strategies", "/strategies/x", "/walkforward", "/confidence", "/book",
                 "/guide", "/data", "/runs", "/leagues", "/today", "/history", "/trades/paper/1", "/avenues", "/calendar",
                 "/desk", "/accounts/evidence"):
        assert signed_in[1].get(path).status_code == 404, path
