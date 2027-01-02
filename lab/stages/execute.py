#!/usr/bin/env python3
"""The system's paper orders at a broker: each book whose account says `orders = "paper_api"` (lab/system/accounts.toml) is
held at the Alpaca paper account too, so its assumed fills can be compared with a broker's.

  python -m lab.stages.execute

Run after lab.system.run (the `system` job). For each such book: read back every order not yet done, store what Alpaca
holds beside the book's own shares, then send the shares that take Alpaca to where the book will be once its stored
trades fill. That is the book's trade when the two agree, and the trade plus the shortfall after a refused order. Each is
a whole-share market-on-close order, because the book assumes the next session's close.

An order's row is written before it is sent, keyed by book, decision day and instrument, so a second run the same day
sends nothing. The broker's id for it comes from that key: a send whose answer was lost is looked up by it, never
guessed at. Money cannot move from here: the one client is AlpacaPaper, which refuses any host but the paper API.
"""

import dataclasses
import datetime as dt
import os
import sys
import tomllib

from lab.core.api import num, when
from lab.core.consts import UTC
from lab.core.db import connect
from lab.money.broker import CONFIG, DRILLS, AlpacaPaper, Refused
from lab.system import books, store

PAPER_API = "paper_api"


@dataclasses.dataclass(frozen=True)
class Order:
    day: dt.date
    instrument: str
    symbol: str
    qty: int  # negative sells


def note(conn, client_id: str, order: dict, client: AlpacaPaper, now: dt.datetime) -> None:
    """The broker's answer about one order, into its row."""
    conn.execute(
        "UPDATE system_orders SET order_id = %s, status = %s, done = %s, filled_qty = sign(qty) * %s, price = %s, "
        "filled_at = %s, checked_at = %s WHERE client_id = %s",
        (order["id"], order["status"], order["status"] in client.terminal, num(order.get("filled_qty")) or 0.0,
         num(order.get("filled_avg_price")), when(order.get("filled_at")), now, client_id))


def refresh(conn, client: AlpacaPaper, book: str, now: dt.datetime) -> None:
    """Read back every order of the book not yet done. One the broker never received loses its row: nothing was sent, so
    its key is free."""
    for client_id, order_id in conn.execute(
            "SELECT client_id, order_id FROM system_orders WHERE book = %s AND NOT done ORDER BY client_id", (book,)).fetchall():
        order = client.order(order_id) if order_id else client.order_by_client_id(client_id)
        if order is None:
            conn.execute("DELETE FROM system_orders WHERE client_id = %s", (client_id,))
        else:
            note(conn, client_id, order, client, now)


def missing(spec: books.Spec, state, last: dt.date, at_broker: dict[str, float], working: set[str]) -> list[Order]:
    """The orders that take the broker to the book's shares once its pending trades fill. An instrument with an order
    still working waits for it; one off the account's list is sold out of. One order cannot cross zero at Alpaca, so a
    change of side closes first and the next pass opens the rest."""
    out = []
    for name, inst in sorted(spec.registry.known.items()):
        if name in working:
            continue
        day, trade = state.pending.get(name, (last, 0.0))
        want, have = state.held.get(name, 0.0) + trade, at_broker.get(inst.symbol, 0.0)
        qty = -have if want * have < 0 else want - have
        if qty != int(qty):
            raise ValueError(f"book {spec.name}: {name} needs {qty:g} shares, and a market-on-close order takes whole ones")
        if qty:
            out.append(Order(day, name, inst.symbol, int(qty)))
    return out


def send(conn, client: AlpacaPaper, book: str, order: Order, now: dt.datetime) -> bool:
    """Send one order unless its key was already used; True when it was sent. A refusal is the order's own end and is
    stored; no answer leaves the row open for refresh() and raises."""
    client_id = f"{book}-{order.day}-{order.instrument}"
    if not conn.execute("INSERT INTO system_orders (book, day, instrument, client_id, qty, status, sent_at, checked_at) "
                        "VALUES (%s, %s, %s, %s, %s, 'sending', %s, %s) ON CONFLICT DO NOTHING",
                        (book, order.day, order.instrument, client_id, order.qty, now, now)).rowcount:
        return False
    try:
        answer = client.market_on_close(order.symbol, order.qty, client_id)
    except Refused as e:
        # A repeat of an id the broker already has is refused too, and then the first one stands.
        answer = client.order_by_client_id(client_id)
        if answer is None:
            conn.execute("UPDATE system_orders SET status = 'refused', done = true, error = %s WHERE client_id = %s",
                         (str(e), client_id))
            return True
    note(conn, client_id, answer, client, now)
    return True


def execute_book(conn, client: AlpacaPaper, spec: books.Spec, now: dt.datetime) -> list[Order]:
    """One book's pass; the orders sent."""
    refresh(conn, client, spec.name, now)
    state, last = store.load_state(conn, spec.name, store.PAPER, 0.0)
    if last is None:
        raise RuntimeError(f"book {spec.name} has no paper day: run lab.system.run first")
    if (now.date() - last).days > 1:
        raise RuntimeError(f"book {spec.name}: its newest paper day is {last}, too old to trade on")
    at_broker = {p.ticker: p.count for p in client.positions()}
    with conn.cursor() as cur:
        # The day's first comparison stands: a later run may read the broker after another session's fills.
        cur.executemany("INSERT INTO system_broker_held (book, day, instrument, held) VALUES (%s, %s, %s, %s) "
                        "ON CONFLICT DO NOTHING",
                        [(spec.name, last, n, at_broker.get(i.symbol, 0.0)) for n, i in spec.registry.known.items()
                         if n in spec.registry.instruments or state.held.get(n) or at_broker.get(i.symbol)])
    working = {r[0] for r in conn.execute("SELECT instrument FROM system_orders WHERE book = %s AND NOT done", (spec.name,))}
    orders = missing(spec, state, last, at_broker, working)
    if orders and not client.takes_close_orders(now):
        raise RuntimeError(f"book {spec.name}: {len(orders)} order(s) not sent: Alpaca takes none for the close at this hour")
    return [o for o in orders if send(conn, client, spec.name, o, now)]


def difference_lines(conn, book: str) -> list[str]:
    """Where the broker differs from the book: orders that did not fill, shares held, and prices of the newest fills."""
    lines = [f"{day} {n}: {status}, {filled:g} of {qty:g} filled{f': {error}' if error else ''}"
             for day, n, status, filled, qty, error in conn.execute(
                 "SELECT day, instrument, status, filled_qty, qty, error FROM system_order_failures WHERE book = %s "
                 "ORDER BY day, instrument", (book,))]
    lines += [f"{day} {n}: Alpaca holds {broker:g}, the book {own:g}" for day, n, broker, own in conn.execute(
        "SELECT day, instrument, broker_held, book_held FROM system_held_gaps WHERE book = %s AND gap <> 0 "
        "ORDER BY instrument", (book,))]
    lines += [f"{day} {n}: filled at {broker:.4f}, the book assumed {own:.4f}, {bps:+.1f} bps" for day, n, broker, own, bps
              in conn.execute("SELECT day, instrument, broker_price, book_price, cost_bps FROM system_price_gaps WHERE book = %s "
                              "AND day = (SELECT max(day) FROM system_price_gaps WHERE book = %s) ORDER BY instrument",
                              (book, book))]
    return lines


def execute_all(session=None, sleep=None, now: dt.datetime | None = None) -> int:
    specs = [s for s in books.load_books().values() if s.account.orders == PAPER_API]
    keys = [os.environ.get(k) for k in DRILLS["alpaca"]]
    if not all(keys):
        print(f"execute: no {' and '.join(DRILLS['alpaca'])}", file=sys.stderr, flush=True)
        return 2
    client = AlpacaPaper(tomllib.loads(CONFIG.read_text())["alpaca"], *keys, session, sleep)
    failed = False
    with connect(autocommit=True) as conn:
        for spec in specs:
            try:
                sent = execute_book(conn, client, spec, now or dt.datetime.now(UTC))
                print(f"execute: {spec.name}: {len(sent)} order(s) sent", flush=True)
            except Exception as e:  # noqa: BLE001 - one book's failure must not stop another's, and the report still prints
                print(f"execute: {spec.name} FAILED: {e!r}", file=sys.stderr, flush=True)
                failed = True
            for line in difference_lines(conn, spec.name):
                print(f"execute: {spec.name} {line}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(execute_all())
