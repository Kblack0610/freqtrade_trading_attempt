#!/usr/bin/env python3
"""The daily paper pass: every day of stored closes the paper book has not yet run, through the same sim.simulate the
replay uses, into the book 'paper' of system_forecasts, system_positions, system_fills and system_daily.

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

PAPER = "paper"


def paper_pass(conn, now: dt.datetime) -> list[dt.date]:
    """Run the paper days not yet stored, as of `now`; the days run."""
    registry, rules, book = load_registry(), load_rules(), engine.load_book()
    market = store.load_market(conn, registry, now)
    last = market.last_day()
    if last is None:
        raise RuntimeError("instrument_prices holds no closes: run lab.system.prices first")
    state, done = store.load_state(conn, PAPER, book.capital)
    first = last if done is None else done + sim.DAY
    days = [first + i * sim.DAY for i in range((last - first).days + 1)]
    if not days:
        return []
    result = sim.simulate(PAPER, book, registry, rules, sim.prepare(registry, rules, market), state, days,
                          market.final)
    store.write_result(conn, PAPER, result)
    return days


def run_paper(now: dt.datetime | None = None) -> int:
    with connect(autocommit=True) as conn:
        days = paper_pass(conn, now or dt.datetime.now(UTC))
    print(f"system: paper {days[0]} to {days[-1]}, {len(days)} day(s)" if days else "system: paper is up to date",
          flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(run_paper())
