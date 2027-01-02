"""lab/stages/execute.py against a fake Alpaca paper account: the book's trades go out once as whole-share market-on-close
orders, the fills come back into system_orders, and every way the two can differ is reported."""

import dataclasses
import datetime as dt
import tomllib

import pytest
import requests

from lab.money import broker
from lab.stages import execute
from lab.system import books
from lab.system.instruments import load_registry
from lab.tests.test_broker import PAPER, Resp

UTC = dt.timezone.utc
BOOK = "alpaca_paper"
DAY = dt.date(2027, 1, 7)                             # a Thursday
NIGHT = dt.datetime(2027, 1, 8, 5, 55, tzinfo=UTC)    # the system job that follows it
ONE = dt.timedelta(days=1)


class Alpaca:
    """A paper account that keeps its orders by client id, refuses what `refuse` names and loses the answer to what
    `lose` names, after placing it or before."""

    def __init__(self, held=None):
        self.held, self.orders, self.posts = dict(held or {}), {}, []
        self.refuse, self.lose, self.placed_before_loss = set(), set(), True

    def request(self, method, url, json, timeout, headers, params=None):
        path = url.removeprefix("https://paper-api.alpaca.markets")
        if path == "/v2/positions":
            return Resp(200, [{"symbol": s, "qty": str(q), "cost_basis": "1"} for s, q in self.held.items() if q])
        if method == "POST":
            self.posts.append(json)
            cid, symbol = json["client_order_id"], json["symbol"]
            if cid in self.orders:
                return Resp(422, {"message": "client_order_id must be unique"})
            if symbol in self.refuse:
                return Resp(403, {"message": "insufficient qty available for order"})
            if symbol not in self.lose or self.placed_before_loss:
                self.orders[cid] = {**json, "id": f"id-{cid}", "status": "accepted", "filled_qty": "0",
                                    "filled_avg_price": None, "filled_at": None}
            if symbol in self.lose:
                raise requests.Timeout("no answer")
            return Resp(200, self.orders[cid])
        found = self.orders.get(params["client_order_id"]) if path == "/v2/orders:by_client_order_id" else \
            next((o for o in self.orders.values() if path == f"/v2/orders/{o['id']}"), None)
        return Resp(200, found) if found else Resp(404, {"message": "order not found"})

    def close(self, at, price, status="filled"):
        """The closing auction: every open order ends in `status`."""
        for o in self.orders.values():
            if o["status"] == "accepted":
                o["status"] = status
                if status == "filled":
                    o |= {"filled_qty": o["qty"], "filled_avg_price": str(price), "filled_at": at.isoformat()}
                    self.held[o["symbol"]] = self.held.get(o["symbol"], 0) + int(o["qty"]) * (1 if o["side"] == "buy" else -1)


def client(s):
    return broker.AlpacaPaper(PAPER, "k", "s", s, lambda _: None)


def paper_day(conn, day, lines):
    """One stored paper day: instrument -> (held, trade)."""
    conn.execute("INSERT INTO system_daily (book, run, day, equity, pnl, cost, funding, gross, idm, scale) "
                 "VALUES (%s, 'paper', %s, 1000, 0, 0, 0, 0, 1, 1)", (BOOK, day))
    for n, (held, trade) in lines.items():
        conn.execute("INSERT INTO system_positions (book, run, day, instrument, weight, target, held, trade, action, reason) "
                     "VALUES (%s, 'paper', %s, %s, 1, %s, %s, %s, 'hold', '')", (BOOK, day, n, held + trade, held, trade))


def book_fill(conn, decided, n, qty, price, at):
    conn.execute("INSERT INTO system_fills (book, run, day, instrument, qty, price, cost, filled_at) "
                 "VALUES (%s, 'paper', %s, %s, %s, %s, 0, %s)", (BOOK, decided, n, qty, price, at))


def rows(conn, cols="instrument, qty, status"):
    return conn.execute(f"SELECT {cols} FROM system_orders ORDER BY day, instrument").fetchall()


def run(conn, s, now=NIGHT):
    return execute.execute_book(conn, client(s), books.load_spec(BOOK), now)


def test_a_session_is_sent_filled_and_compared_and_a_second_run_sends_nothing(conn):
    s = Alpaca()
    paper_day(conn, DAY, {"SPY": (0, 3), "TLT": (0, -2), "GLD": (0, 0)})
    assert len(run(conn, s)) == 2
    assert [{k: p[k] for k in ("symbol", "qty", "side", "type", "time_in_force")} for p in s.posts] == [
        {"symbol": "SPY", "qty": "3", "side": "buy", "type": "market", "time_in_force": "cls"},
        {"symbol": "TLT", "qty": "2", "side": "sell", "type": "market", "time_in_force": "cls"}]
    assert run(conn, s) == [] and len(s.posts) == 2
    assert rows(conn) == [("SPY", 3, "accepted"), ("TLT", -2, "accepted")]

    close = dt.datetime(2027, 1, 8, 21, tzinfo=UTC)
    s.close(close, 101.0)
    book_fill(conn, DAY, "SPY", 3, 100.0, close)
    book_fill(conn, DAY, "TLT", -2, 100.0, close)
    paper_day(conn, DAY + ONE, {"SPY": (3, 0), "TLT": (-2, 0), "GLD": (0, 0)})
    assert run(conn, s, NIGHT + ONE) == [] and len(s.posts) == 2
    assert rows(conn, "instrument, filled_qty, price, filled_at, done") == [
        ("SPY", 3, 101.0, close, True), ("TLT", -2, 101.0, close, True)]
    assert dict(conn.execute("SELECT instrument, cost_bps FROM system_price_gaps")) == pytest.approx(
        {"SPY": 100.0, "TLT": -100.0})   # a dearer buy is worse, a dearer sell better
    assert conn.execute("SELECT count(*), sum(abs(gap)) FROM system_held_gaps").fetchone() == (3, 0)
    assert [ln for ln in execute.difference_lines(conn, BOOK) if "holds" in ln] == []


def test_with_the_order_rows_gone_the_second_run_would_reach_the_broker_again(conn):
    """The control of the test above: the key in system_orders is what keeps the second run quiet, and the broker's
    own check on the id still stops a double."""
    s = Alpaca()
    paper_day(conn, DAY, {"SPY": (0, 3)})
    run(conn, s)
    conn.execute("DELETE FROM system_orders")
    run(conn, s)
    assert len(s.posts) == 2 and len(s.orders) == 1
    assert rows(conn, "status, order_id") == [("accepted", f"id-{BOOK}-{DAY}-SPY")]


def test_a_refused_order_is_stored_reported_and_made_up_by_the_next_day(conn):
    s, now = Alpaca(), dt.datetime.now(UTC)   # the failures view keeps a day, by the database's clock
    day = now.date() - ONE
    s.refuse = {"SPY"}
    paper_day(conn, day, {"SPY": (0, 3), "TLT": (0, 2)})
    noon = now.replace(hour=12)
    assert len(run(conn, s, noon)) == 2
    assert rows(conn, "instrument, status, done") == [("SPY", "refused", True), ("TLT", "accepted", False)]
    line, = execute.difference_lines(conn, BOOK)
    assert "SPY: refused, 0 of 3 filled" in line and "insufficient qty" in line
    run(conn, s, noon)
    assert len(s.posts) == 2

    s.refuse = set()
    s.close(noon, 100.0)
    paper_day(conn, day + ONE, {"SPY": (3, 1), "TLT": (2, 0)})
    sent, = run(conn, s, noon + ONE)
    assert (sent.instrument, sent.qty) == ("SPY", 4)   # today's share and the three refused
    assert any("SPY: Alpaca holds 0, the book 3" in ln for ln in execute.difference_lines(conn, BOOK))


@pytest.mark.parametrize("placed", [True, False])
def test_a_lost_answer_is_looked_up_and_never_doubled(conn, placed):
    s = Alpaca()
    s.lose, s.placed_before_loss = {"SPY"}, placed
    paper_day(conn, DAY, {"SPY": (0, 3)})
    with pytest.raises(requests.Timeout):
        run(conn, s)
    assert rows(conn) == [("SPY", 3, "sending")]
    s.lose = set()
    run(conn, s)
    assert rows(conn) == [("SPY", 3, "accepted")]
    assert len(s.orders) == 1 and len(s.posts) == (1 if placed else 2)


def test_an_order_still_open_after_its_session_or_cancelled_is_a_failure(conn):
    s, now = Alpaca(), dt.datetime.now(UTC).replace(hour=12)
    day = now.date() - ONE
    paper_day(conn, day, {"SPY": (0, 3), "TLT": (0, 2)})
    run(conn, s, now)
    failures = "SELECT instrument FROM system_order_failures"
    assert conn.execute(failures).fetchall() == []   # control: no session has closed yet
    conn.execute("INSERT INTO instrument_prices (instrument, day, close, final_at) VALUES ('SPY', %s, 100, %s)",
                 (now.date(), now + dt.timedelta(hours=9)))
    assert conn.execute(failures).fetchall() == [("SPY",)]
    s.close(now, 0, status="canceled")
    execute.refresh(conn, client(s), BOOK, dt.datetime.now(UTC))
    assert conn.execute(failures + " ORDER BY 1").fetchall() == [("SPY",), ("TLT",)]


def test_a_change_of_side_closes_first_and_opens_the_rest_on_the_next_pass(conn):
    s = Alpaca({"SPY": 5})
    paper_day(conn, DAY, {"SPY": (5, -8)})
    sent, = run(conn, s)
    assert sent.qty == -5
    s.close(NIGHT, 100.0)
    book_fill(conn, DAY, "SPY", -8, 100.0, NIGHT)
    paper_day(conn, DAY + ONE, {"SPY": (-3, 0)})
    sent, = run(conn, s, NIGHT + ONE)
    assert sent.qty == -3


def test_shares_of_an_instrument_off_the_list_are_sold_at_the_broker_too(conn):
    spec = books.load_spec(BOOK)
    account = dataclasses.replace(spec.account, instruments=tuple(n for n in spec.account.instruments if n != "TLT"))
    spec = dataclasses.replace(spec, registry=books.holdable(load_registry(), account))
    s = Alpaca({"TLT": 4})
    paper_day(conn, DAY, {"TLT": (4, -4)})
    assert [(o.instrument, o.qty) for o in execute.execute_book(conn, client(s), spec, NIGHT)] == [("TLT", -4)]
    held = dict(conn.execute("SELECT instrument, held FROM system_broker_held").fetchall())
    assert held["TLT"] == 4 and held.keys() == {*spec.registry.instruments, "TLT"}


def test_a_weekend_pass_leaves_an_open_order_alone(conn):
    """Three shares made up on Friday night wait for Monday's close; the weekend's new days must not buy them again."""
    s = Alpaca()
    friday = DAY + ONE
    paper_day(conn, friday, {"SPY": (3, 0)})
    assert len(run(conn, s, NIGHT + ONE)) == 1
    paper_day(conn, friday + ONE, {"SPY": (3, 0)})
    assert run(conn, s, NIGHT + 2 * ONE) == [] and len(s.posts) == 1


def test_nothing_is_sent_on_a_stale_book_a_part_share_or_in_the_closing_hours(conn):
    s = Alpaca()
    with pytest.raises(RuntimeError, match="no paper day"):
        run(conn, s)
    paper_day(conn, DAY, {"SPY": (0, 3)})
    with pytest.raises(RuntimeError, match="too old"):
        run(conn, s, NIGHT + ONE)
    with pytest.raises(RuntimeError, match="not sent"):
        run(conn, s, dt.datetime(2027, 1, 8, 21, tzinfo=UTC))   # 16:00 New York
    conn.execute("UPDATE system_positions SET trade = 2.5")
    with pytest.raises(ValueError, match="2.5 shares"):
        run(conn, s)
    assert s.posts == [] and rows(conn) == []
    conn.execute("UPDATE system_positions SET trade = 3")
    assert len(run(conn, s)) == 1   # control


@pytest.mark.parametrize("hour, minute, taken", [(15, 49, True), (15, 50, False), (18, 59, False), (19, 0, True)])
def test_the_hours_alpaca_refuses_close_orders(hour, minute, taken):
    for month in (1, 7):   # both clocks
        at = dt.datetime(2027, month, 8, hour, minute, tzinfo=broker.NEW_YORK)
        assert client(None).takes_close_orders(at.astimezone(UTC)) is taken


def test_main_sends_only_for_books_that_say_so_and_only_to_the_paper_host(conn, monkeypatch, tmp_path, capsys):
    for k in broker.DRILLS["alpaca"]:
        monkeypatch.delenv(k, raising=False)
    assert execute.execute_all() == 2
    for k in broker.DRILLS["alpaca"]:
        monkeypatch.setenv(k, "x")
    s = Alpaca()
    paper_day(conn, DAY, {"SPY": (0, 3)})
    assert execute.execute_all(s, lambda _: None, NIGHT) == 0
    assert "alpaca_paper: 1 order(s) sent" in capsys.readouterr().out and len(s.posts) == 1
    assert conn.execute("SELECT DISTINCT book FROM system_orders").fetchall() == [(BOOK,)]
    cfg = tmp_path / "broker.toml"
    cfg.write_text(broker.CONFIG.read_text().replace("https://paper-api.alpaca.markets", "https://api.alpaca.markets"))
    monkeypatch.setattr(execute, "CONFIG", cfg)
    with pytest.raises(broker.NotPaper):
        execute.execute_all(s, lambda _: None, NIGHT)
    assert len(s.posts) == 1


def test_a_rate_limit_or_outage_is_not_a_refusal(conn):
    """A 429 or 5xx says nothing about the order, so its row must stay open for the next pass to look up."""
    paper_day(conn, DAY, {"SPY": (0, 3)})

    class Down(Alpaca):
        def request(self, method, *a, **kw):
            return Resp(503, "down") if method == "POST" else super().request(method, *a, **kw)
    with pytest.raises(RuntimeError) as e:
        run(conn, Down())
    assert not isinstance(e.value, broker.Refused)
    assert rows(conn) == [("SPY", 3, "sending")]


def test_the_drill_symbol_is_in_no_book_that_sends_orders():
    """Alpaca refuses the drill's buy while a market sell of the same symbol is open."""
    drill = tomllib.loads(broker.CONFIG.read_text())["alpaca"]["drill_symbol"]
    traded = {i.symbol for s in books.load_books().values() if s.account.orders == execute.PAPER_API
              for i in s.registry.instruments.values()}
    assert "SPY" in traded and drill not in traded


def test_two_books_cannot_send_to_one_account(tmp_path):
    path = tmp_path / "books.toml"
    path.write_text(books.BOOKS.read_text() + '\n[book.twin]\nnote = "a twin"\naccount = "alpaca_paper"\n')
    with pytest.raises(ValueError, match="send orders to one account"):
        books.load_books(path=path)
    path.write_text(books.BOOKS.read_text() + '\n[book.twin]\nnote = "a twin"\naccount = "kraken"\n')
    assert "twin" in books.load_books(path=path)   # control
