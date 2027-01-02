#!/usr/bin/env python3
"""The daily paper pass: for each book of books.toml, every day of stored closes its paper run has not yet run, through
the same sim.simulate the replay uses, into the run 'paper' of system_forecasts, system_positions, system_fills and
system_daily. Then the paper's own days again, flat from its first day on the closes stored now, into the run 'replay':
the exporter's drift is paper against it.

  python -m lab.system.run

The first run of a book starts it flat on the latest stored day (its first real day) with its account's capital, both
stored once in system_books; a run after a missed night runs each missed day in order, each reading only the closes up
to that day. A book that fails does not stop the others: the job names each failed book and exits 1. Run after
lab.system.prices (the `system` job).
"""

import dataclasses
import datetime as dt
import sys

from lab.core.consts import UTC
from lab.core.db import connect
from lab.system import books, sim, store
from lab.system.instruments import load_registry
from lab.system.rules import load_rules


class BooksFailed(Exception):
    """One or more books raised; every other book ran. `failed` maps a book's name to its error, `ran` the others to
    their days."""

    def __init__(self, failed: dict[str, Exception], ran: dict[str, list[dt.date]]):
        super().__init__("; ".join(f"{n}: {e!r}" for n, e in failed.items()))
        self.failed, self.ran = failed, ran


def book_pass(conn, spec: books.Spec, market, now: dt.datetime | None = None,
              prepared: sim.Prepared | None = None) -> list[dt.date]:
    """Run one book's paper days not yet stored on `market`, then replay every paper day; the days run."""
    last, rules = market.last_day(), spec.rules
    if spec.trial:
        store.register_trial(conn, store.book_variant(spec))
    opened, capital = store.load_opening(conn, spec, last, now or dt.datetime.now(UTC))
    book = dataclasses.replace(spec.book, capital=capital)
    state, done = store.load_state(conn, spec.name, store.PAPER, capital)
    first = opened if done is None else done + sim.DAY
    days = [first + i * sim.DAY for i in range((last - first).days + 1)]
    if not days:
        return []
    prep = prepared.select(spec.registry.instruments) if prepared is not None else sim.prepare(spec.registry, rules, market)
    result = sim.simulate(book, spec.registry, rules, prep, state, days, market.final)
    store.write_result(conn, spec.name, store.PAPER, result)
    replay_paper(conn, spec.name, book, spec.registry, rules, prep, market.final)
    return days


def paper_pass(conn, now: dt.datetime) -> dict[str, list[dt.date]]:
    """Every book's paper pass as of `now`: the days each ran. Each book runs in its own transaction; one that raises is
    rolled back and reported in BooksFailed after the rest have run."""
    specs = books.load_books()
    market = store.load_market(conn, load_registry(), now)
    if market.last_day() is None:
        raise RuntimeError("instrument_prices holds no closes: run lab.system.prices first")
    prepared = sim.prepare(load_registry(), load_rules(), market)  # every rule's forecast; a book only weights them
    ran, failed = {}, {}
    for name, spec in specs.items():
        try:
            with conn.transaction():
                ran[name] = book_pass(conn, spec, market, now, prepared)
        except Exception as e:  # noqa: BLE001 - a book's failure must not stop the others
            failed[name] = e
    if failed:
        raise BooksFailed(failed, ran)
    return ran


def replay_paper(conn, name: str, book, registry, rules, prep: sim.Prepared, final) -> sim.Result:
    """Every paper day, flat from the paper's first day (where the paper started), on `prep`'s closes, into the run
    'replay', rewritten whole. Paper and replay differ only where a pass read what is no longer stored: a close revised
    since, or a day it ran before every close was final."""
    first, last = conn.execute("SELECT min(day), max(day) FROM system_daily WHERE book = %s AND run = %s",
                               (name, store.PAPER)).fetchone()
    days = [first + i * sim.DAY for i in range((last - first).days + 1)]
    result = sim.simulate(book, registry, rules, prep, sim.State(book.capital), days, final)
    store.write_result(conn, name, store.REPLAY, result, replace=True)
    return result


def run_paper(now: dt.datetime | None = None) -> int:
    with connect(autocommit=True) as conn:
        try:
            ran, failed = paper_pass(conn, now or dt.datetime.now(UTC)), {}
        except BooksFailed as e:
            ran, failed = e.ran, e.failed
    for name, days in ran.items():
        print(f"system: {name} paper {days[0]} to {days[-1]}, {len(days)} day(s), replayed" if days
              else f"system: {name} paper is up to date", flush=True)
    for name, err in failed.items():
        print(f"system: {name} paper FAILED: {err!r}", file=sys.stderr, flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(run_paper())
