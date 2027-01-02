"""web/system.py and its pages against a database the real paper pass and replay wrote: each of an instrument's five
steps is recomputed from the stored inputs the page shows with lab/system/engine.py's own functions, and the pages
show those stored numbers."""

import datetime as dt
import math

import pytest
from psycopg.rows import dict_row

from lab.core import risk
from lab.system import backtest, books, engine, store
from lab.system.rules import load_rules
from lab.tests.test_system_run import LOCKBOX, fill_prices, now_after, paper_pass
from lab.tests.test_web import fresh_now, signed_in, site  # noqa: F401 (fixtures)
from web import system

END = dt.date(2027, 1, 10)
REG = books.load_spec().registry
RULES = load_rules()


def close(a, b) -> bool:
    return (a is None and b is None) or (a is not None and b is not None and math.isclose(a, b, rel_tol=1e-9,
                                                                                         abs_tol=1e-9))


@pytest.fixture
def stored(conn):
    """A replay up to the lockbox and a paper book of four days, so some decisions have filled; the site's rows()."""
    fill_prices(conn, END, n=800)
    backtest.replay_book(conn, now_after(END))
    paper_pass(conn, now_after(END - dt.timedelta(days=3)))
    paper_pass(conn, now_after(END))

    def rows(sql, params=()):
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(sql, params)
            return cur.fetchall()
    return conn, rows


def test_each_step_recomputes_from_the_stored_inputs(stored):
    conn, rows = stored
    book = books.load_spec().book
    days = [r["day"] for r in rows("SELECT day FROM system_daily WHERE book = 'main' AND run = 'paper' ORDER BY day")]
    assert len(days) == 4
    checked = {"forecast": 0, "portfolio": 0, "trade": 0, "fill": 0, "excluded": 0}
    for day in days:
        for name, inst in REG.instruments.items():
            s = system.steps(rows, name, store.PAPER, day, rule_set=RULES)
            p, d = s["p"], s["daily"]
            # 1. Forecast: the weighted rules' forecasts, renormalised weights, the FDM of that set, capped at 20
            used = {f["rule"]: f["weight"] for f in s["forecasts"] if f["weight"] > 0}
            if used:
                assert math.isclose(sum(used.values()), 1.0)
                fdm = risk.diversification_multiplier(list(used.values()), RULES.correlation(list(used)))
                assert close(p["fdm"], fdm)
                assert close(p["combined"], engine.combine({f["rule"]: f["forecast"] for f in s["forecasts"]}, used,
                                                           p["fdm"]))
                checked["forecast"] += 1
            # 2. Size: capital x volatility target / volatility
            if p["vol"] is not None:
                assert close(p["cash_at_ten"], engine.cash_at_ten(book.capital, book.vol_target, p["vol"]))
            # 3. Portfolio: cash at 10 x combined / 10 x weight x IDM; an excluded instrument is flat at weight 0
            if p["reason"] in ("too expensive", "too small", "no volatility"):
                assert p["weight"] == 0 and p["target_value"] in (0.0, None)
                checked["excluded"] += 1
            elif p["target_value"] is not None:
                assert close(p["target_value"], engine.position(book.capital, book.vol_target, p["combined"], p["vol"],
                                                                p["weight"], d["idm"], inst.can_short))
                assert close(p["target_value"], p["cash_at_ten"] * p["combined"] / 10 * p["weight"] * d["idm"]
                             if p["combined"] >= 0 or inst.can_short else 0.0)
                checked["portfolio"] += 1
            # 4. Buffer: scaled, rounded to blocks, traded only past the buffer
            if p["target"] is not None:
                assert close(p["target"], engine.rounded(p["target_value"] * d["scale"], p["price"], inst.block))
                assert close(p["trade"], engine.buffered_trade(p["held"], p["target"], book.buffer))
            else:
                assert p["trade"] == 0
            checked["trade"] += bool(p["trade"])
            # 5. Execute: the trade fills at the instrument's next stored close, cost_bps on the notional, and is
            # held from that day on
            if s["fill"]:
                f = s["fill"]
                nxt = rows("SELECT day, close FROM instrument_prices WHERE instrument = %s AND day > %s ORDER BY day "
                           "LIMIT 1", (name, day))[0]
                assert close(f["qty"], p["trade"]) and close(f["price"], nxt["close"])
                assert close(f["cost"], abs(f["qty"]) * f["price"] * inst.cost_bps / 1e4)
                later = rows("SELECT held FROM system_positions WHERE book = 'main' AND run = 'paper' AND instrument = %s AND day = %s",
                             (name, nxt["day"]))
                assert not later or close(later[0]["held"], p["held"] + f["qty"])
                checked["fill"] += 1
    assert all(checked.values()), checked  # every step was exercised, not skipped


def test_a_planted_wrong_input_fails_the_recompute(stored):
    """Control: the recompute catches a stored number that does not follow from its inputs."""
    conn, rows = stored
    book = books.load_spec().book
    day = rows("SELECT max(day) AS day FROM system_daily WHERE book = 'main' AND run = 'paper'")[0]["day"]
    name = rows("SELECT instrument FROM system_positions WHERE book = 'main' AND run = 'paper' AND day = %s AND vol IS NOT NULL "
                "LIMIT 1", (day,))[0]["instrument"]
    conn.execute("UPDATE system_positions SET cash_at_ten = cash_at_ten * 1.01 WHERE book = 'main' AND run = 'paper' AND day = %s "
                 "AND instrument = %s", (day, name))
    p = system.steps(rows, name, store.PAPER, day, rule_set=RULES)["p"]
    assert not close(p["cash_at_ten"], engine.cash_at_ten(book.capital, book.vol_target, p["vol"]))


def test_the_pages_show_the_stored_numbers(stored, signed_in):  # noqa: F811
    conn, rows = stored
    client = signed_in[1]
    day = rows("SELECT * FROM system_daily WHERE book = 'main' AND run = 'paper' ORDER BY day DESC LIMIT 1")[0]
    home = client.get("/").text
    assert f"{day['equity']:,.0f}" in home and f"Book on {day['day']}" in home
    assert all(f'href="/instruments/{n}?day={day["day"]}"' in home for n in REG.instruments)
    assert f"From {LOCKBOX}" in home and "held back" in home

    p = rows("SELECT * FROM system_positions WHERE book = 'main' AND run = 'paper' AND day = %s AND instrument = 'BTC'",
             (day["day"],))[0]
    page = client.get(f"/instruments/BTC?day={day['day']}").text
    for step in ("1. Forecast", "2. Size", "3. Portfolio", "4. Buffer", "5. Execute"):
        assert step in page
    assert f"{p['combined']:,.2f}" in page and f"{p['cash_at_ten']:,.2f}" in page and f"{day['idm']:,.3f}" in page

    replay = client.get("/instruments/BTC?run=backtest").text
    last = rows("SELECT max(day) AS day FROM system_daily WHERE book = 'main' AND run = 'backtest'")[0]["day"]
    assert last < LOCKBOX and f"Day {last} of the backtest" in replay

    rules_page = client.get("/rules").text
    assert all(f'id="{r}"' in rules_page for r in RULES.rules) and "registered as trial <code>rules-" in rules_page
    assert "not yet" not in rules_page  # the replay registered it


@pytest.mark.parametrize("path", ["/instruments/NOPE", "/instruments/BTC?run=live", "/instruments/BTC?day=2027-13-01"])
def test_an_unknown_instrument_book_or_day_is_404(conn, signed_in, path):  # noqa: F811
    assert signed_in[1].get(path).status_code == 404


def test_the_day_links_skip_days_the_instrument_has_no_line(stored):
    """An instrument added to the registry later: "Day before" on its first day led to a page with no stored day."""
    conn, rows = stored
    days = [r["day"] for r in rows("SELECT day FROM system_daily WHERE book = 'main' AND run = 'paper' ORDER BY day")]
    for table in ("system_forecasts", "system_fills", "system_positions"):
        conn.execute(f"DELETE FROM {table} WHERE book = 'main' AND run = 'paper' AND instrument = 'SPY' AND day < %s", (days[2],))
    s = system.steps(rows, "SPY", store.PAPER, days[2], rule_set=RULES)
    assert (s["prev"], s["next"]) == (None, days[3])
    assert system.steps(rows, "BTC", store.PAPER, days[2], rule_set=RULES)["prev"] == days[1]


def test_every_system_tab_answers_200_with_a_book(stored, signed_in):  # noqa: F811
    from web import nav

    tabs = [t for g, ts in nav.TABS if g == "System" for t in ts]
    assert [t[0] for t in tabs] == ["System", "Instruments", "Rules"]
    for _, path, _ in tabs:
        assert signed_in[1].get(path).status_code == 200, path
    for n in REG.instruments:
        assert signed_in[1].get(f"/instruments/{n}").status_code == 200, n
