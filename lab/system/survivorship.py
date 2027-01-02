#!/usr/bin/env python3
"""The survivorship test through the engine: does the rule set's result hold over every coin a venue listed at the
time, the ones it later delisted included, and not only over today's survivors?

  python -m lab.system.survivorship

The registry's coins are today's liquid survivors. This replays the same rule set, book and sim.simulate call as
lab/system/backtest.py over every binanceus USDT pair in pair_windows, from the daily closes in pair_closes
(frozen since 2027-01-02: no job adds a pair, a close or a delisting), into two books cut at the lockbox date and rewritten on each
run:

  survivorship  every pair, each tradable only while it has closes: listed pairs join as their history starts, a
                delisted pair's last close is its last price, and a position still held then stays at that mark
  survivors     only the pairs still TRADING today, over the same days

Each pair is traded as the registry trades a coin (`coin`): the coins' shared cost, short and funding_assumed, in one
group, funding from kucoin's stored rate for the same coin where there is one. binanceus sells no swaps; the test asks
whether the rules' edge depends on picking survivors, not what binanceus would have filled.

The gate (`survivorship_verdict`) passes when the closes cover lab/core/gates.toml [confidence] survivorship_min_coverage of the
days the pairs were listed, and the survivorship book's daily net returns, from its first held day, have a
block-bootstrap mean interval whose low is above zero. The survivors book's mean is shown beside it: the gap is what
picking survivors added. A failing gate is a result, not a failed run.
"""

import dataclasses
import datetime as dt
import json
import sys

import pandas as pd

from lab import metrics
from lab.core import config
from lab.core.consts import UTC
from lab.system import books, sim, store
from lab.system.instruments import Instrument, Registry, load_registry
from lab.system.rules import load_rules

LISTINGS_VENUE = "binanceus"  # the venue of pair_windows and pair_closes (frozen, nothing writes them)
BLOCK = 1e-8  # the finest step a binanceus symbol has: its own lot sizes are not stored, so the size filter does not bind
RUNS = (store.SURVIVORSHIP, store.SURVIVORS)


@dataclasses.dataclass(frozen=True)
class Listed:
    """pair_windows and pair_closes for the venue: each pair's status and first and last candle, and its closes."""
    windows: dict[str, tuple[str, dt.date, dt.date]]
    closes: dict[str, pd.Series]


def coin(registry: Registry) -> Instrument:
    """The settings every coin of the registry shares, as a template; raises when the coins differ in any of them."""
    coins = [i for i in registry.instruments.values() if i.asset_class == "crypto"]
    shared = {(i.group, i.days, i.can_short, i.cost_bps, i.funding_assumed) for i in coins}
    if len(shared) != 1:
        raise ValueError(f"the registry's coins do not share group, days, short, cost and funding: {sorted(shared)}")
    return coins[0]


def universe(pairs, template: Instrument) -> Registry:
    """Each pair as an instrument made from the coin template, in its one group."""
    insts = {p: dataclasses.replace(template, name=p, venue=LISTINGS_VENUE, symbol=p, block=BLOCK) for p in pairs}
    return Registry(insts, {template.group: 1.0})


def swap_symbol(pair: str) -> str:
    """The kucoin swap of a spot pair's coin: ADA/USDT -> ADA/USDT:USDT."""
    base, quote = pair.split("/", 1)
    return f"{base}/{quote}:{quote}"


def load_listed(conn, until: dt.date) -> Listed:
    windows = {p: (s, f.astimezone(UTC).date(), l.astimezone(UTC).date()) for p, s, f, l in conn.execute(
        "SELECT pair, status, first_ts, last_ts FROM pair_windows WHERE exchange = %s", (LISTINGS_VENUE,))}
    rows = conn.execute("SELECT pair, day, close FROM pair_closes WHERE exchange = %s AND day < %s ORDER BY pair, day",
                        (LISTINGS_VENUE, until)).fetchall()
    closes: dict[str, dict] = {}
    for p, d, c in rows:
        if p in windows:
            closes.setdefault(p, {})[pd.Timestamp(d)] = c
    return Listed(windows, {p: pd.Series(d, dtype=float) for p, d in closes.items()})


def close_coverage(listed: Listed, start: dt.date, end: dt.date) -> dict:
    """The stored closes against the days each pair was listed inside [start, end): every pair of pair_windows counts,
    one with no closes at all too."""
    present = expected = 0
    lo, hi = pd.Timestamp(start), pd.Timestamp(end)
    for p, (_, first, last) in listed.windows.items():
        a, b = max(pd.Timestamp(first), lo), min(pd.Timestamp(last) + pd.Timedelta(days=1), hi)
        if b <= a:
            continue
        expected += (b - a).days
        s = listed.closes.get(p)
        if s is not None:
            present += int(((s.index >= a) & (s.index < b)).sum())
    return {"present": present, "expected": expected, "share": present / expected if expected else None}


def market(conn, listed: Listed) -> sim.Market:
    """The pairs' closes, each final at the next 00:00 UTC, with kucoin's funding for the same coin."""
    final = {p: pd.Series([(t + pd.Timedelta(days=1)).tz_localize(UTC) for t in s.index], index=s.index)
             for p, s in listed.closes.items()}
    alt = store.kucoin_funding(conn, {swap_symbol(p): p for p in listed.closes})
    return sim.Market(listed.closes, final, {}, alt)


def replay_books(conn) -> dict[str, sim.Result]:
    """Both runs of `main` over every day from the first stored close to the day before the lockbox, written whole."""
    rules, spec = load_rules(), store.frozen(conn, books.load_spec())
    book = spec.book
    template = coin(load_registry())
    listed = load_listed(conn, store.lockbox_start())
    mkt = market(conn, listed)
    first, last = mkt.first_day(), mkt.last_day()
    if first is None or last is None:
        raise RuntimeError(f"pair_closes holds no {LISTINGS_VENUE} close before the lockbox date: restore it from a database backup")
    days = [first + i * sim.DAY for i in range((last - first).days + 1)]
    pairs = {store.SURVIVORSHIP: sorted(listed.closes),
             store.SURVIVORS: sorted(p for p in listed.closes if listed.windows[p][0] == "TRADING")}
    out = {}
    for run in RUNS:
        registry = universe(pairs[run], template)
        result = sim.simulate(book, registry, rules, sim.prepare(registry, rules, mkt), sim.State(book.capital),
                              days, mkt.final)
        store.write_result(conn, spec.name, run, result, replace=True)
        out[run] = result
    return out


def book_returns(rows) -> pd.Series:
    """A book's daily net returns, the day's pnl over the equity it started with, from its first day holding a
    position; `rows` are (day, equity, pnl, gross) in day order."""
    out, started = {}, False
    for day, equity, pnl, gross in rows:
        started = started or gross > 0
        if started:
            out[day] = pnl / (equity - pnl)
    return pd.Series(out, dtype=float)


def survivorship_verdict(pit: pd.Series, survivors: pd.Series, cov: dict, c: dict) -> dict:
    """The survivorship gate from the two books' daily returns and the closes' coverage."""
    need = (f"every {LISTINGS_VENUE} pair listed at the time through the engine: closes >= {c['survivorship_min_coverage']:.0%} "
            "of listed days, daily mean interval low > 0")
    share = cov["share"]
    if share is None or pit.empty:
        return config.gate("survivorship", f"not run: no {LISTINGS_VENUE} closes before the lockbox date", need, False)
    ev = metrics.expectancy_interval(pit.to_numpy(), metrics.seed_of("system", LISTINGS_VENUE, "survivorship"), c)
    base = float(survivors.mean()) if len(survivors) else None
    gap = None if base is None else ev["mean"] - base

    def fmt(x):
        return "n/a" if x is None else f"{x:+.5f}"
    value = (f"closes cover {share:.1%} of listed days; {len(pit)} days from {pit.index[0]}: mean {fmt(ev['mean'])} a day "
             f"against {fmt(base)} on today's survivors (gap {fmt(gap)}), low {fmt(ev['lo'])}")
    ok = share >= c["survivorship_min_coverage"] and ev["lo"] is not None and ev["lo"] > 0
    return config.gate("survivorship", value, need, ok)


def stored_gate(conn) -> dict:
    """The gate from the stored survivorship and survivors books."""
    def returns(run):
        return book_returns(conn.execute("SELECT day, equity, pnl, gross FROM system_daily WHERE book = %s AND run = %s "
                                          "ORDER BY day", (books.MAIN, run)).fetchall())
    pit, surv = returns(store.SURVIVORSHIP), returns(store.SURVIVORS)
    cut = store.lockbox_start()
    listed = load_listed(conn, cut)
    first = min((s.index[0] for s in listed.closes.values() if len(s)), default=None)
    cov = close_coverage(listed, first.date(), cut) if first is not None else {"share": None}
    return survivorship_verdict(pit, surv, cov, config.load_config()["confidence"])


def run_survivorship() -> int:
    from lab.core.db import connect

    with connect(autocommit=True) as conn:
        results = replay_books(conn)
        g = stored_gate(conn)
    for name, r in results.items():
        share = ", ".join(f"{s} {v:.1%}" for s, v in r.funding_share().items())
        print(f"system: {name} {r.daily[0][0]} to {r.daily[-1][0]}, equity {r.daily[-1][1]:.2f}; "
              f"coin-days of funding from {share}", flush=True)
    print(f"system: {json.dumps(g)}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(run_survivorship())
