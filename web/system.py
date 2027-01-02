"""The System pages: the paper book as the home page, the instruments with each one's five-step calculation, and the
rule set. Every number is a row lab/system/run.py or backtest.py stored, or a setting of the file the engine read
(instruments.toml, rules.toml, accounts.toml, books.toml, gates.toml); the site calculates nothing.
lab/tests/test_web_system.py recomputes each step from the stored inputs a page shows.

The five steps of one instrument's day, in lab/system/engine.py's order:
  1. Forecast   each rule's forecast times its weight, times the FDM, capped at 20 (Ch8)
  2. Size       capital times the volatility target over the instrument's volatility: the cash at forecast 10 (Ch10)
  3. Portfolio  times combined / 10, the instrument weight and the IDM (Ch11)
  4. Buffer     times the exposure scale, rounded to venue blocks; traded only past the buffer (Ch11)
  5. Execute    the trade fills at the instrument's next stored close, charged cost_bps

Functions take the site's `rows` (web/app.py), as web/history.py does.
"""

import dataclasses
import datetime as dt
from collections.abc import Callable

from lab.system import books, store
from lab.system.instruments import Registry, load_registry
from lab.system.rules import RuleSet, load_rules

Rows = Callable[..., list[dict]]
RUNS = (store.PAPER, store.BACKTEST)  # the runs an instrument page shows
CHART_POINTS = 400  # an equity line is thinned to this many points for the SVG

CAPITAL = "SELECT capital FROM system_books WHERE book = %s"
LAST_DAY = """SELECT * FROM system_daily WHERE book = %s AND run = %s AND (%s::date IS NULL OR day = %s)
ORDER BY day DESC LIMIT 1"""
NEIGHBOURS = """SELECT (SELECT max(day) FROM system_positions WHERE book = %(book)s AND run = %(run)s
                                AND instrument = %(name)s AND day < %(day)s) AS prev,
                       (SELECT min(day) FROM system_positions WHERE book = %(book)s AND run = %(run)s
                                AND instrument = %(name)s AND day > %(day)s) AS next"""
EQUITY = "SELECT day, equity FROM system_daily WHERE book = %s AND run = %s ORDER BY day"
POSITIONS = "SELECT * FROM system_positions WHERE book = %s AND run = %s AND day = %s ORDER BY instrument"
POSITION = "SELECT * FROM system_positions WHERE book = %s AND run = %s AND day = %s AND instrument = %s"
FORECASTS = """SELECT rule, forecast, weight FROM system_forecasts
WHERE book = %s AND run = %s AND day = %s AND instrument = %s"""
DAY_FORECASTS = "SELECT instrument, rule, forecast FROM system_forecasts WHERE book = %s AND run = %s AND day = %s"
FILL = "SELECT * FROM system_fills WHERE book = %s AND run = %s AND day = %s AND instrument = %s"
CLOSES = """SELECT DISTINCT ON (instrument) instrument, day, close, final_at FROM instrument_prices
ORDER BY instrument, day DESC"""
TRIAL = "SELECT first_seen FROM trials WHERE strategy = 'system' AND exchange = 'engine' AND variant = %s"


def _points(daily: list[dict], capital: float) -> list[tuple[dt.datetime, float]]:
    """Equity as a percent return on capital, thinned to CHART_POINTS."""
    step = max(1, -(-len(daily) // CHART_POINTS))
    return [(dt.datetime.combine(d["day"], dt.time(), dt.timezone.utc), 100 * (d["equity"] / capital - 1))
            for i, d in enumerate(daily) if i % step == 0 or i == len(daily) - 1]


def book_view(rows: Rows, registry: Registry | None = None) -> dict:
    """The home page: the paper book's newest day, its positions, and the paper and backtest equity lines with the
    held-back gap between them (the lockbox: the backtest stops at its date, the paper book starts on its first day)."""
    spec = books.load_spec(registry=registry)
    registry, book = spec.registry, spec.book
    opened = rows(CAPITAL, (spec.name,))
    if opened:
        book = dataclasses.replace(book, capital=opened[0]["capital"])
    day = (rows(LAST_DAY, (spec.name, store.PAPER, None, None)) or [None])[0]
    positions = rows(POSITIONS, (spec.name, store.PAPER, day["day"])) if day else []
    for p in positions:
        inst = registry.instruments.get(p["instrument"])
        p["group"] = inst.group if inst else "-"
    positions.sort(key=lambda p: (p["held"] == 0 and p["trade"] == 0, p["group"], p["instrument"]))
    backtest = rows(EQUITY, (spec.name, store.BACKTEST))
    paper = rows(EQUITY, (spec.name, store.PAPER))
    return {"day": day, "book": book, "positions": positions, "held": sum(1 for p in positions if p["held"]),
            "trades": sum(1 for p in positions if p["trade"]), "paper": _points(paper, book.capital),
            "backtest": _points(backtest, book.capital), "backtest_last": backtest[-1] if backtest else None,
            "paper_first": paper[0]["day"] if paper else None, "lockbox": store.lockbox_start()}


def instruments_view(rows: Rows, registry: Registry | None = None) -> dict:
    """The registry, each instrument with its newest stored close and the paper book's newest line for it."""
    registry = registry or load_registry()
    day = (rows(LAST_DAY, (books.MAIN, store.PAPER, None, None)) or [None])[0]
    lines = {p["instrument"]: p for p in rows(POSITIONS, (books.MAIN, store.PAPER, day["day"]))} if day else {}
    closes = {c["instrument"]: c for c in rows(CLOSES)}
    shown = [{"inst": i, "close": closes.get(n), "line": lines.get(n), "weight": registry.groups[i.group]}
             for n, i in registry.instruments.items()]
    shown.sort(key=lambda r: (r["inst"].group, r["inst"].name))
    return {"instruments": shown, "day": day, "groups": registry.groups}


def steps(rows: Rows, name: str, run: str = store.PAPER, day: dt.date | None = None,
          registry: Registry | None = None, rule_set: RuleSet | None = None, book_name: str = books.MAIN) -> dict | None:
    """One instrument's five steps on one stored day of a book's run (its newest when `day` is None), every input and
    output as stored; None when the run has no such day."""
    rule_set = rule_set or load_rules()
    spec = books.load_spec(book_name, registry=registry)
    registry = spec.registry
    daily = (rows(LAST_DAY, (book_name, run, day, day)) or [None])[0]
    if daily is None:
        return None
    d = daily["day"]
    found = rows(POSITION, (book_name, run, d, name))
    if not found:
        return None
    p, inst, book = found[0], registry.instruments[name], spec.book
    forecasts = []
    for f in sorted(rows(FORECASTS, (book_name, run, d, name)), key=lambda f: list(rule_set.rules).index(f["rule"])
                    if f["rule"] in rule_set.rules else len(rule_set.rules)):
        rule = rule_set.rules.get(f["rule"])
        forecasts.append({**f, "scalar": rule.scalar if rule else None, "function": rule.function if rule else "-",
                          "set_weight": rule.weight if rule else None})
    fill = (rows(FILL, (book_name, run, d, name)) or [None])[0]
    return {"p": p, "daily": daily, "inst": inst, "book": book, "run": run, "forecasts": forecasts,
            "fill": fill, **rows(NEIGHBOURS, {"book": book_name, "run": run, "day": d, "name": name})[0]}


def rules_view(rows: Rows, rule_set: RuleSet | None = None) -> dict:
    """The rule set as rules.toml has it, its registered trial, and each instrument's rule forecasts on the paper
    book's newest day beside the combined forecast."""
    rule_set = rule_set or load_rules()
    variant = store.rule_set_variant()
    day = (rows(LAST_DAY, (books.MAIN, store.PAPER, None, None)) or [None])[0]
    grid: dict[str, dict] = {}
    if day:
        for p in rows(POSITIONS, (books.MAIN, store.PAPER, day["day"])):
            grid[p["instrument"]] = {"combined": p["combined"], "fdm": p["fdm"], "rules": {}}
        for f in rows(DAY_FORECASTS, (books.MAIN, store.PAPER, day["day"])):
            grid.setdefault(f["instrument"], {"combined": None, "fdm": None, "rules": {}})["rules"][f["rule"]] = \
                f["forecast"]
    corr = sorted(((sorted(pair), c) for pair, c in rule_set.corr.items()), key=lambda x: x[0])
    return {"rules": list(rule_set.rules.values()), "corr": corr, "variant": variant,
            "trial": (rows(TRIAL, (variant,)) or [None])[0], "day": day, "grid": sorted(grid.items())}


def price_ages(rows: Rows, watcher: dict, registry: Registry | None = None) -> list[dict]:
    """Each registry instrument's newest stored close with the hours its class may go without a new final one
    (gates.toml [watcher] price_stale_hours), for the Status page. One never priced has no day, close or final_at."""
    registry = registry or load_registry()
    limits = watcher["price_stale_hours"]
    closes = {c["instrument"]: c for c in rows(CLOSES)}
    return [{"instrument": n, "day": None, "close": None, "final_at": None, **closes.get(n, {}),
             "max_h": limits[i.asset_class]} for n, i in registry.instruments.items()]
