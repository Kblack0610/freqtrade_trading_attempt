#!/usr/bin/env python3
"""The replay: the whole stored history before the lockbox date through the same sim.simulate the paper pass uses,
into the run 'backtest' of the main book, rewritten on every run (an adjusted history changes after the fact).

  python -m lab.system.backtest

It reads no close on or after lockbox.start (lab/core/gates.toml): the market is cut there before anything is
calculated, and store.save refuses a backtest row past it. The rule set is registered as one trial in `trials`. The
run prints what share of coin-days each funding source covered, and a held coin-day with no rate at all fails it
(sim.MissingFunding).
"""

import datetime as dt
import sys

from lab.core.consts import UTC
from lab.core.db import connect
from lab.system import books, sim, store
from lab.system.instruments import load_registry
from lab.system.rules import load_rules



def replay_book(conn, now: dt.datetime, spec: books.Spec | None = None) -> sim.Result:
    """One book's backtest (`main` unless `spec` says otherwise) into its run 'backtest'."""
    spec, rules = store.frozen(conn, spec or books.load_spec()), load_rules()
    cut = store.lockbox_start()
    market = store.load_market(conn, load_registry(), now, until=cut)
    first, last = market.first_day(), market.last_day()
    if first is None or last is None:
        raise RuntimeError("instrument_prices holds no closes before the lockbox date")
    days = [first + i * sim.DAY for i in range((last - first).days + 1)]
    result = sim.simulate(spec.book, spec.registry, rules, sim.prepare(spec.registry, rules, market),
                          sim.State(spec.book.capital), days, market.final)
    store.write_result(conn, spec.name, store.BACKTEST, result, replace=True)
    store.register_trial(conn, store.rule_set_variant())
    return result


def run_replay(now: dt.datetime | None = None) -> int:
    with connect(autocommit=True) as conn:
        result = replay_book(conn, now or dt.datetime.now(UTC))
    share = ", ".join(f"{s} {v:.1%}" for s, v in result.funding_share().items())
    print(f"system: backtest {result.daily[0][0]} to {result.daily[-1][0]}, {len(result.daily)} days, "
          f"equity {result.daily[-1][1]:.2f}; coin-days of funding from {share}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(run_replay())
