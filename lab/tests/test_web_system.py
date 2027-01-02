"""web/system.py and its pages against a database the real paper pass and replay wrote: each of an instrument's five
steps is recomputed from the stored inputs the page shows with lab/system/engine.py's own functions, and the pages
show those stored numbers."""

import datetime as dt
import math
import re

import pytest
from markupsafe import escape
from psycopg.rows import dict_row

from lab.core import risk
from lab.system import backtest, books, engine, run, store
from lab.system.instruments import load_registry
from lab.system.rules import load_rules
from lab.tests.test_account_copies import seed_balances
from lab.tests.test_system_run import LOCKBOX, fill_prices, now_after, paper_pass
from lab.tests.test_web import fresh_now, signed_in, site  # noqa: F401 (fixtures)
from web import system

END = dt.date(2027, 1, 10)
REG = books.load_spec().registry
RULES = load_rules()


def close(a, b) -> bool:
    return (a is None and b is None) or (a is not None and b is not None and math.isclose(a, b, rel_tol=1e-9,
                                                                                         abs_tol=1e-9))


def reader(conn):
    """The site's rows() on a test connection."""
    def rows(sql, params=()):
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(sql, params)
            return cur.fetchall()
    return rows


@pytest.fixture
def every_book(conn):
    """Every book opened from a balance read and run for four days by the nightly pass, then replayed to the lockbox."""
    fill_prices(conn, END, n=800)
    for name, inst in load_registry().instruments.items():  # the copies' own instruments, on their class's closes
        conn.execute("INSERT INTO instrument_prices (instrument, day, close, final_at, funding) SELECT %s, day, close, final_at, "
                     "NULL FROM instrument_prices WHERE instrument = %s ON CONFLICT DO NOTHING",
                     (name, "SPY" if inst.asset_class == "etf" else "BTC"))
    first = now_after(END - dt.timedelta(days=3))
    seed_balances(conn, at=first)
    run.paper_pass(conn, first)
    run.paper_pass(conn, now_after(END))
    for name in books.load_books():
        backtest.replay_book(conn, now_after(END), spec=books.load_spec(name))
    return conn, reader(conn)


@pytest.fixture
def stored(conn):
    """A replay up to the lockbox and a paper book of four days, so some decisions have filled; the site's rows()."""
    fill_prices(conn, END, n=800)
    backtest.replay_book(conn, now_after(END))
    paper_pass(conn, now_after(END - dt.timedelta(days=3)))
    paper_pass(conn, now_after(END))

    return conn, reader(conn)


def test_each_step_recomputes_from_the_stored_inputs(stored):
    conn, rows = stored
    spec = books.load_spec()
    book = spec.book
    days = [r["day"] for r in rows("SELECT day FROM system_daily WHERE book = 'main' AND run = 'paper' ORDER BY day")]
    assert len(days) == 4
    checked = {"forecast": 0, "portfolio": 0, "trade": 0, "fill": 0, "excluded": 0}
    for day in days:
        for name, inst in REG.instruments.items():
            s = system.steps(rows, spec, name, store.PAPER, day)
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
    spec = books.load_spec()
    book = spec.book
    day = rows("SELECT max(day) AS day FROM system_daily WHERE book = 'main' AND run = 'paper'")[0]["day"]
    name = rows("SELECT instrument FROM system_positions WHERE book = 'main' AND run = 'paper' AND day = %s AND vol IS NOT NULL "
                "LIMIT 1", (day,))[0]["instrument"]
    conn.execute("UPDATE system_positions SET cash_at_ten = cash_at_ten * 1.01 WHERE book = 'main' AND run = 'paper' AND day = %s "
                 "AND instrument = %s", (day, name))
    p = system.steps(rows, spec, name, store.PAPER, day)["p"]
    assert not close(p["cash_at_ten"], engine.cash_at_ten(book.capital, book.vol_target, p["vol"]))


def test_the_pages_show_the_stored_numbers(stored, signed_in):  # noqa: F811
    conn, rows = stored
    client = signed_in[1]
    day = rows("SELECT * FROM system_daily WHERE book = 'main' AND run = 'paper' ORDER BY day DESC LIMIT 1")[0]
    home = client.get("/").text
    assert f"{day['equity']:,.0f}" in home and f"Book on {day['day']}" in home
    assert all(f'href="/instruments/{n}?book=main&day={day["day"]}"' in home for n in REG.instruments)
    assert f"From {LOCKBOX}" in home and "held back" in home

    p = rows("SELECT * FROM system_positions WHERE book = 'main' AND run = 'paper' AND day = %s AND instrument = 'BTC'",
             (day["day"],))[0]
    page = client.get(f"/instruments/BTC?day={day['day']}").text
    for step in ("1. Forecast", "2. Size", "3. Portfolio", "4. Buffer", "5. Execute"):
        assert step in page
    assert f"{p['combined']:,.2f}" in page and f"{p['cash_at_ten']:,.2f}" in page and f"{day['idm']:,.3f}" in page

    replay = client.get("/instruments/BTC?run=backtest").text
    last = rows("SELECT max(day) AS day FROM system_daily WHERE book = 'main' AND run = 'backtest'")[0]["day"]
    assert last < LOCKBOX and f"Day {last} of the backtest run of the book main" in replay

    rules_page = client.get("/rules").text
    assert all(f'id="{r}"' in rules_page for r in RULES.rules) and "registered as trial <code>rules-" in rules_page
    assert "not yet" not in rules_page  # the replay registered it


@pytest.mark.parametrize("path", ["/instruments/NOPE", "/instruments/BTC?run=live", "/instruments/BTC?day=2027-13-01",
                                  "/?book=nope", "/instruments/BTC?book=nope", "/instruments/BTC?book=roth_ira"])
def test_an_unknown_instrument_book_or_day_is_404(conn, signed_in, path):  # noqa: F811
    assert signed_in[1].get(path).status_code == 404


def test_the_day_links_skip_days_the_instrument_has_no_line(stored):
    """An instrument added to the registry later: "Day before" on its first day led to a page with no stored day."""
    conn, rows = stored
    spec = books.load_spec()
    days = [r["day"] for r in rows("SELECT day FROM system_daily WHERE book = 'main' AND run = 'paper' ORDER BY day")]
    for table in ("system_forecasts", "system_fills", "system_positions"):
        conn.execute(f"DELETE FROM {table} WHERE book = 'main' AND run = 'paper' AND instrument = 'SPY' AND day < %s", (days[2],))
    s = system.steps(rows, spec, "SPY", store.PAPER, days[2])
    assert (s["prev"], s["next"]) == (None, days[3])
    assert system.steps(rows, spec, "BTC", store.PAPER, days[2])["prev"] == days[1]


def test_every_system_tab_answers_200_with_a_book(stored, signed_in):  # noqa: F811
    from web import nav

    tabs = [t for g, ts in nav.TABS if g == "System" for t in ts]
    assert [t[0] for t in tabs] == ["System", "Instruments", "Rules"]
    for _, path, _ in tabs:
        assert signed_in[1].get(path).status_code == 200, path
    for n in load_registry().instruments:  # one main may not hold opens on the first book that may
        assert signed_in[1].get(f"/instruments/{n}").status_code == 200, n


def test_the_picker_opens_every_book_on_its_own_rows(every_book, signed_in):  # noqa: F811
    conn, rows = every_book
    specs, seen = books.load_books(), {}
    for name, spec in specs.items():
        day = rows("SELECT * FROM system_daily WHERE book = %s AND run = 'paper' ORDER BY day DESC LIMIT 1", (name,))[0]
        capital = rows("SELECT capital FROM system_books WHERE book = %s", (name,))[0]["capital"]
        page = signed_in[1].get(f"/?book={name}").text
        assert f'href="/?book={name}" aria-current="page"' in page and page.count('aria-label="Book"') == 1
        assert all(f'href="/?book={other}"' in page for other in specs)
        assert f"{day['equity']:,.0f}" in page and f"from {capital:,.0f}" in page and str(escape(spec.note)) in page
        assert set(re.findall(r'href="/instruments/([^?"]+)\?book=' + name + "&day=", page)) == set(spec.registry.instruments)
        seen[name] = day["equity"]
    assert seen["main"] != seen["hold"] != seen["long_only"]  # control: the pages do not all read one book
    assert f"{seen['hold']:,.0f}" not in signed_in[1].get("/?book=main").text


def test_an_instrument_page_sizes_on_the_books_opening_capital(every_book, signed_in):  # noqa: F811
    """A copy's capital is a balance read, so books.toml has none: the page must read the stored opening."""
    conn, rows = every_book
    specs = system.opened(rows)
    assert books.load_spec("roth_ira").book.capital is None and specs["roth_ira"].book.capital == 25000.0
    s = system.steps(rows, specs["roth_ira"], "SPY")
    assert close(s["p"]["cash_at_ten"], engine.cash_at_ten(25000.0, s["book"].vol_target, s["p"]["vol"]))
    page = signed_in[1].get("/instruments/SPY?book=roth_ira").text
    assert "25,000.00 USD" in page and "run of the book roth_ira" in page
    assert "run of the book roth_ira" in signed_in[1].get("/instruments/IBIT").text  # main holds BTC, not the ETF
    assert "keeps only its backtest" in signed_in[1].get("/instruments/SPY?book=roth_ira&run=backtest").text


def test_accounts_puts_each_real_balance_beside_its_paper_copy(every_book, signed_in):  # noqa: F811
    conn, rows = every_book
    add = ("INSERT INTO broker_balances (broker, read_at, paper, currency, equity, error) "
           "VALUES (%s, %s, false, 'USD', %s, %s)")
    at = [now_after(END) + dt.timedelta(minutes=m) for m in (1, 2)]
    conn.execute(add, ("fidelity_roth_ira_demo", at[0], 26000.0, None))
    conn.execute(add, ("fidelity_roth_ira_demo", at[1], None, "HTTP 500"))  # a failed read leaves the good one standing
    conn.execute(add, ("fidelity_sep_ira_other", at[0], 1.0, None))
    conn.execute("INSERT INTO broker_balances (broker, read_at, paper, currency, equity) VALUES ('kraken', %s, false, 'EUR', 9.0)", at[:1])
    specs = books.load_books()
    view = {c["book"]: c for c in system.copies_view(rows, specs)}
    assert set(view) == {n for n, s in specs.items() if s.account.balance} and "main" not in view
    roth = view["roth_ira"]
    paper = rows("SELECT day, equity FROM system_daily WHERE book = 'roth_ira' AND run = 'paper' ORDER BY day DESC LIMIT 1")[0]
    assert roth["real"]["equity"] == 26000.0 and close(roth["real_ret"], 0.04)
    assert roth["paper"]["day"] == paper["day"] and close(roth["paper_ret"], paper["equity"] / 25000.0 - 1)
    assert close(roth["gap"], roth["paper_ret"] - 0.04)
    assert view["sep_ira"]["real"] is None and view["sep_ira"]["matched"] == 2  # two accounts match: neither is picked
    assert view["kraken"]["real"] is None  # its newest read is not in USD, the currency of its capital
    page = signed_in[1].get("/accounts").text
    assert "26,000.00" in page and f"{paper['equity']:,.2f}" in page and "2 accounts match, one is needed" in page


def test_accounts_lists_the_copies_before_any_has_opened(conn, signed_in):  # noqa: F811
    page = signed_in[1].get("/accounts").text
    assert 'id="account-copies"' in page and "no good balance read" in page and "not yet" in page
    assert signed_in[1].get("/?book=roth_ira").status_code == 200
