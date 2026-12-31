#!/usr/bin/env python3
"""The daily paper pass: every day of stored closes the paper book has not yet run, through the same sim.simulate the
replay uses, into the book 'paper' of system_forecasts, system_positions, system_fills and system_daily. Then the
paper's own days again, flat from its first day on the closes stored now, into the book 'replay': the exporter's drift
is paper against it.

  python -m lab.system.run

The first run starts the book flat on the latest stored day (its first real day); a run after a missed night runs each
missed day in order, each reading only the closes up to that day. Run after lab.system.prices (the `system` job).
"""

import datetime as dt
import sys

from lab.core.consts import UTC
from lab.core.db import connect
from lab.system import engine, sim, store
from lab.system.instruments import load_registry
from lab.system.rules import load_rules

def paper_pass(conn, now: dt.datetime) -> list[dt.date]:
    """Run the paper days not yet stored, as of `now`, then replay every paper day; the days run."""
    registry, rules, book = load_registry(), load_rules(), engine.load_book()
    market = store.load_market(conn, registry, now)
    last = market.last_day()
    if last is None:
        raise RuntimeError("instrument_prices holds no closes: run lab.system.prices first")
    state, done = store.load_state(conn, store.PAPER, book.capital)
    first = last if done is None else done + sim.DAY
    days = [first + i * sim.DAY for i in range((last - first).days + 1)]
    if not days:
        return []
    prep = sim.prepare(registry, rules, market)
    result = sim.simulate(store.PAPER, book, registry, rules, prep, state, days, market.final)
    store.write_result(conn, store.PAPER, result)
    replay_paper(conn, book, registry, rules, prep, market.final)
    return days


def replay_paper(conn, book, registry, rules, prep: sim.Prepared, final) -> sim.Result:
    """Every paper day, flat from the paper's first day (where the paper started), on `prep`'s closes, into the book
    'replay', rewritten whole. Paper and replay differ only where a pass read what is no longer stored: a close revised
    since, or a day it ran before every close was final."""
    first, last = conn.execute("SELECT min(day), max(day) FROM system_daily WHERE book = %s",
                               (store.PAPER,)).fetchone()
    days = [first + i * sim.DAY for i in range((last - first).days + 1)]
    result = sim.simulate(store.REPLAY, book, registry, rules, prep, sim.State(book.capital), days, final)
    store.write_result(conn, store.REPLAY, result, replace=True)
    return result


def run_paper(now: dt.datetime | None = None) -> int:
    with connect(autocommit=True) as conn:
        days = paper_pass(conn, now or dt.datetime.now(UTC))
    print(f"system: paper {days[0]} to {days[-1]}, {len(days)} day(s), replayed" if days
          else "system: paper is up to date", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(run_paper())
