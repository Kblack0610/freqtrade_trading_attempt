"""The Results page: what every paper book has earned, whether `main` passes the real-money gates, and how the
event-contract paper accounts did. Every number is a stored row (system_daily, readiness, paper_accounts, the fills
ledger of web/history.py); the site calculates nothing.

The verdict sentence is lab/system/gates.py's own `edge_verdict` over the stored gate rows, so the page and the
`python -m lab.system.gates` report cannot disagree.
"""

import datetime as dt
from collections.abc import Callable
from urllib.parse import urlencode

from lab.core import readiness
from lab.system import books, gates, store
from web import history, system

Rows = Callable[..., list[dict]]

BOOK_ROWS = """
SELECT book, run, count(*) AS days, min(day) AS first, max(day) AS last, max(written_at) AS written_at,
       (array_agg(equity ORDER BY day DESC))[1] AS equity
FROM system_daily GROUP BY book, run
"""
VERDICT = "SELECT * FROM readiness WHERE market = %s AND venue = %s AND strategy = %s"

LEDGER_DAYS = 30  # the default range, ending today
LEDGER_PRESETS = (("7 days", 7), ("30 days", 30), ("90 days", 90))
LEDGER_BY = {"day": "Day", "week": "Week", "month": "Month", "venue": "Venue", "family": "Family", "account": "Account"}
LEDGER_FLOOR = dt.date(2000, 1, 1)  # older than any paper order, and far enough from year 1 for the period before a range
LEDGER_FIRST = "SELECT min(sent_at) AS first FROM paper_orders"
LEDGER_CHOICES = "SELECT 'venue' AS col, venue AS value FROM paper_accounts UNION SELECT 'family', family FROM paper_accounts ORDER BY 1, 2"
PAPER_PROFITS = """
SELECT account, array_agg(profit ORDER BY settled_at, id) AS profits FROM paper_orders
WHERE contracts > 0 AND settled_at IS NOT NULL GROUP BY account
"""


def system_view(rows: Rows, cfg: dict) -> dict:
    """Every book's paper run and backtest side by side, and the book `main`: the stored gate rows with the written
    verdict, and one line per run that holds days."""
    stored = rows(VERDICT, (readiness.SYSTEM, gates.VENUE, gates.BOOK_NAME))
    found = (stored[0]["gates"] or []) if stored else []
    state, sentence = gates.edge_verdict(found, cfg) if found else ("not tested", "No verdict is stored yet: the system job has not scored the books.")
    specs = system.opened(rows)
    held: dict[str, dict] = {n: {} for n in specs}
    for r in rows(BOOK_ROWS):
        if r["book"] in specs:  # a book taken out of books.toml keeps its rows, off the page
            held[r["book"]][r["run"]] = {**r, "ret": system.ret(r["equity"], specs[r["book"]].book.capital)}
    compared = [{"spec": s, "paper": held[n].get(store.PAPER), "backtest": held[n].get(store.BACKTEST)} for n, s in specs.items()]
    spec = specs[books.MAIN]
    capital = spec.book.capital
    runs = [{**held[spec.name][r], "name": r, "note": note} for r, note in books.run_notes().items() if r in held[spec.name]]
    return {"state": state, "verdict": sentence, "gates": found, "scored_at": stored[0].get("computed_at") if stored else None,
            "books": compared, "main": spec.name, "runs": runs, "lockbox": store.lockbox_start(),
            "paper": system._points(rows(system.EQUITY, (spec.name, store.PAPER)), capital),
            "backtest": system._points(rows(system.EQUITY, (spec.name, store.BACKTEST)), capital)}


def ledger_link(start: dt.date, end: dt.date, by: str, filters: dict) -> str:
    """The Results URL for one ledger view: the URL is the page's whole state."""
    q = [("from", start.isoformat()), ("to", end.isoformat()), ("by", by)]
    q += [(c, v) for c in history.COLUMNS for v in filters.get(c, [])]
    return "/results?" + urlencode(q) + "#ledger"


def ledger_drill(r: dict, by: str, first: dt.date, to: dt.date, filters: dict) -> str:
    """Where a bucket row leads: a day to that day by account, a week or month to its days, a category to the ledger narrowed to it."""
    if by == "day":
        return ledger_link(r["day"], r["day"], "account", filters)
    if by in history.TIME:
        return ledger_link(max(r[by], first), min(history.next_start(r[by], by) - dt.timedelta(days=1), to), "day", filters)
    return ledger_link(first, to, "day", {**filters, by: [r[by]]})
