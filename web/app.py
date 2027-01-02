"""The trader site: a read-only view of the league and the lab, from the trader database.

Every page needs a Forgejo sign-in (web/auth.py) except /healthz. The site only reads: its
database role has SELECT grants and nothing else, and there are no trade controls.

Run: uvicorn web.app:app (env: DATABASE_URL plus the web/auth.py Config variables).
"""

import atexit
import datetime as dt
import os
import threading
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from lab.core import config as core_config
from lab.money import guard as guard_lab
from lab import inputs as inputs_lab
from lab.inputs import call_rules
from lab.inputs import calls as calls_lab
from lab.core import db, readiness
from lab.core import taxonomy
from lab.money import leagues as league_rows
from lab.events import paper as paper_lab, paper_venues, sweep_ages as market_sweep_ages
from lab.system import store as system_store
from lab.system import books as system_books
from web import auth, charts, exporter, history, lanes, nav, results, system
from web import venues as venue_roster
from web.queries import FUTURES_COVERAGE

HERE = Path(__file__).resolve().parent
TZ = ZoneInfo(os.environ.get("TRADER_WEB_TZ", "UTC"))
STALE = dt.timedelta(hours=2)
POOL_MAX = 4  # connections per pod; a request holds one for its whole life, the rest wait for it
CACHE_TTL = 60.0  # seconds a query's rows are reused, so a job's new rows show within it
CACHE_MAX = 512  # entries; the oldest goes first
MARKETS = HERE.parent / "lab" / "events" / "markets.toml"

# Event-contract markets (lab/events): the recorder's health per venue, the history backfill, cross-venue links,
# backtests and the paper league. Counts come from the sweeps, never count(*) over markets: the archive is millions.
MARKET_VENUES = """
SELECT v.venue, v.title, v.kind, s.started_at, s.ok, s.error, ok.finished_at AS last_ok, ok.seen, ok.changes,
       ok.new_markets, ok.resolved, ok.finished_at - ok.started_at AS took,
       (SELECT count(*) FROM market_sweeps f WHERE f.venue = v.venue AND NOT f.ok
        AND f.started_at > now() - interval '1 day') AS failed_1d
FROM venues v
LEFT JOIN LATERAL (SELECT * FROM market_sweeps WHERE venue = v.venue ORDER BY started_at DESC LIMIT 1) s ON true
LEFT JOIN LATERAL (SELECT * FROM market_sweeps WHERE venue = v.venue AND ok ORDER BY started_at DESC LIMIT 1) ok ON true
ORDER BY s.started_at IS NULL, v.venue
"""
SWEEP_ERRORS = """SELECT venue, started_at, error FROM market_sweeps WHERE NOT ok AND started_at > now() - interval '7 days'
ORDER BY started_at DESC LIMIT 20"""
BACKFILL = """
SELECT venue, job, count(*) AS units, count(*) FILTER (WHERE done) AS done, sum(rows) AS rows, max(updated_at) AS updated,
       min(unit) FILTER (WHERE unit <> '') AS first_unit, max(unit) FILTER (WHERE unit <> '') AS last_unit
FROM market_backfill GROUP BY venue, job ORDER BY venue, job
"""
LINK_STATUSES = ("proposed", "confirmed", "rejected")
LINK_SUMMARY = """
SELECT source, status, count(*) AS n, count(*) FILTER (WHERE resolved_agrees IS false) AS disagreed
FROM market_links GROUP BY source, status ORDER BY source, array_position(%s, status)
"""
LINKS = """
SELECT l.*, a.title AS title_a, a.subtitle AS subtitle_a, a.close_time AS close_a, b.title AS title_b, b.subtitle AS subtitle_b
FROM market_links l
JOIN markets a ON a.venue = l.venue_a AND a.market_id = l.market_id_a
JOIN markets b ON b.venue = l.venue_b AND b.market_id = l.market_id_b
WHERE %s = '' OR l.status = %s
ORDER BY l.proposed_at DESC, l.id DESC LIMIT 200
"""
LINK_ASKS = "SELECT model, venue_b, count(*) AS asked, sum(proposed) AS proposed, max(asked_at) AS last FROM market_link_asks GROUP BY model, venue_b ORDER BY model, venue_b"
MARKET_BACKTESTS = "SELECT * FROM market_backtests ORDER BY start_at DESC, expectancy_lo DESC NULLS LAST, family, venue, variant"
MARKET_READINESS = f"SELECT * FROM ({readiness.EVENT_ROWS}) r ORDER BY ready DESC, passed DESC, expectancy_lo DESC NULLS LAST, family, venue, variant"
MARKET_CATEGORIES = "SELECT * FROM market_category_results ORDER BY category, lo DESC NULLS LAST, family, venue, variant"
PAPER_ACCOUNTS = """
SELECT a.*, w.state, w.breached_at, w.stopped_at,
       (SELECT count(*) FROM paper_orders o WHERE o.account = a.account AND o.contracts > 0) AS fills,
       (SELECT count(*) FROM paper_orders o WHERE o.account = a.account AND o.contracts > 0 AND o.settled_at IS NOT NULL) AS settled
FROM paper_accounts a LEFT JOIN watch w ON w.bot = a.account
WHERE a.venue = ANY(%s)
ORDER BY a.equity DESC NULLS LAST, a.account
"""
DEMO_ORDERS = "SELECT * FROM demo_orders ORDER BY placed_at DESC, id DESC LIMIT 20"
BROKERS = "SELECT DISTINCT ON (broker) * FROM broker_balances ORDER BY broker, read_at DESC"
WALLETS = "SELECT DISTINCT ON (account, coin) * FROM wallet_balances ORDER BY account, coin, read_at DESC"
# Only the newest pass: an account the watcher no longer reads keeps its last row, with a checked_at that stopped advancing.
KILL_SWITCH = """
SELECT * FROM watch WHERE checked_at = (SELECT max(checked_at) FROM watch)
ORDER BY stopped_at IS NULL, breached_at IS NULL, bot"""

cfg = auth.Config()
_pool: ConnectionPool | None = None
_pool_lock = threading.Lock()
# The request's connection, filled on its first rows() call. Middleware sets it; the
# handler's thread sees the same dict because Starlette copies the context into it.
_request: ContextVar[dict | None] = ContextVar("request_db", default=None)
_cache: dict[tuple, tuple[float, list[dict]]] = {}
_cache_lock = threading.Lock()


def pool() -> ConnectionPool:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ConnectionPool(db.url(), min_size=1, max_size=POOL_MAX, kwargs={"autocommit": True, **db.KEEPALIVE},
                                  check=ConnectionPool.check_connection, open=True)
            atexit.register(_pool.close)
        return _pool


@asynccontextmanager
async def lifespan(_app: FastAPI):
    cfg.check()
    if os.environ.get("METRICS_PORT"):
        exporter.serve()
    yield


app = FastAPI(title="trader", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")


@app.middleware("http")
async def one_connection(request: Request, call_next):
    """Every rows() call in a request shares one pooled connection, given back when the handler returns."""
    slot: dict = {}
    token = _request.set(slot)
    try:
        return await call_next(request)
    finally:
        _request.reset(token)
        if "conn" in slot:
            await run_in_threadpool(pool().putconn, slot["conn"])


def local(t: dt.datetime | None, fmt: str = "%b %d %H:%M") -> str:
    return t.astimezone(TZ).strftime(fmt) if t else "-"


def ago(t: dt.datetime | None) -> str:
    if not t:
        return "never"
    s = int((dt.datetime.now(dt.timezone.utc) - t).total_seconds())
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{s // n}{unit} ago"
    return "just now"


def stale(t: dt.datetime | None, seconds: float | None = None) -> bool:
    limit = STALE if seconds is None else dt.timedelta(seconds=seconds)
    return t is None or dt.datetime.now(dt.timezone.utc) - t > limit


def num(v: float | None, digits: int = 2, unit: str = "") -> str:
    return "-" if v is None else f"{v:,.{digits}f}{unit}"


def pct(v: float | None, digits: int = 1) -> str:
    """A fraction as a percent."""
    return "-" if v is None else f"{100 * v:,.{digits}f}%"


def tone(v: float | None) -> str:
    return "" if not v else ("up" if v > 0 else "down")


def gv(v) -> str:
    """A gate's value: numbers to four significant digits, anything else as stored."""
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:.4g}"
    return str(v)


def tv(v) -> str:
    """A traced check or input value: numbers to four significant digits, a list joined, a dict as its pairs."""
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, (list, tuple)):
        return " / ".join(tv(x) for x in v)
    if isinstance(v, dict):
        return ", ".join(f"{k} {tv(x)}" for k, x in v.items())
    return gv(v)


templates.env.filters.update(local=local, ago=ago, num=num, pct=pct, tone=tone, gv=gv, tv=tv)
templates.env.globals.update(nav_groups=nav.groups, stale=stale, tz=str(TZ))


class SignIn(Exception):
    pass


@app.exception_handler(SignIn)
def _sign_in(request: Request, _exc: SignIn):
    if request.headers.get("HX-Request"):  # a poll: htmx loads /login as a page instead of swapping it into the table
        return Response(status_code=204, headers={"HX-Redirect": "/login"})
    return RedirectResponse("/login", status_code=303)


@app.exception_handler(StarletteHTTPException)
def _refused(request: Request, exc: StarletteHTTPException):
    """A refused page request (a 404 record, a bad filter) renders in the site with a link back to its section (ui-audit T8).

    An htmx poll gets plain text, since a page swapped into a table is worse than none, and so does a signed-out
    request: the site's pages need a sign-in, and a sign-in error (/oauth/callback) says what to do in its text."""
    user = auth.read_session(cfg, request.cookies.get(auth.COOKIE))
    if not user or request.headers.get("HX-Request"):
        return PlainTextResponse(str(exc.detail), status_code=exc.status_code, headers=exc.headers)
    back = next((t for g in nav.groups(request.url.path) for t in g["tabs"] if t["current"]),
                {"title": "System", "path": "/"})
    ctx = {"user": user, "detail": exc.detail, "back": back, "status": exc.status_code,
           "title": "Not found" if exc.status_code == 404 else "Not available"}
    return templates.TemplateResponse(request, "missing.html", ctx, status_code=exc.status_code, headers=exc.headers)


def user_of(request: Request) -> str:
    user = auth.read_session(cfg, request.cookies.get(auth.COOKIE))
    if not user:
        raise SignIn()
    return user


def paper_accounts() -> list[dict]:
    """The paper league's accounts: those of a venue in `[paper] venues`. One taken out keeps its rows, off every page."""
    return rows(PAPER_ACCOUNTS, (paper_venues(),))


def rows(sql: str, params: tuple = ()) -> list[dict]:
    """A query's rows, from the cache until CACHE_TTL has passed."""
    slot = _request.get()
    if slot is None:
        raise RuntimeError("rows() runs only inside a request")
    if "conn" not in slot:
        slot["conn"] = pool().getconn()
    key, now = (sql, repr(params)), time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
    if hit and now - hit[0] < CACHE_TTL:
        return [dict(r) for r in hit[1]]  # copies: handlers add fields to the rows they get
    with slot["conn"].cursor(row_factory=dict_row) as cur:
        cur.execute(sql, params)
        found = cur.fetchall()
    if CACHE_TTL > 0:
        with _cache_lock:
            _keep(key, now, found)
    return [dict(r) for r in found]


def _keep(key: tuple, now: float, found: list[dict]) -> None:
    """Stores one result after dropping expired ones and, past CACHE_MAX, the oldest."""
    for k in [k for k, (t, _) in _cache.items() if now - t >= CACHE_TTL]:
        del _cache[k]
    while len(_cache) >= CACHE_MAX:
        del _cache[next(iter(_cache))]
    _cache[key] = (now, found)


def page(request: Request, name: str, **ctx) -> HTMLResponse:
    return templates.TemplateResponse(request, name, {"user": user_of(request), **ctx})


@app.get("/healthz", response_class=PlainTextResponse)
def healthz() -> str:
    return "ok"


@app.get("/login")
def login(request: Request):
    if auth.read_session(cfg, request.cookies.get(auth.COOKIE)):
        return RedirectResponse("/", status_code=303)
    url, state = auth.authorize_url(cfg)
    resp = RedirectResponse(url, status_code=303)
    resp.set_cookie(auth.STATE_COOKIE, state, max_age=600, httponly=True, secure=cfg.secure, samesite="lax")
    return resp


@app.get("/oauth/callback")
def callback(request: Request, code: str = "", state: str = ""):
    expected = request.cookies.get(auth.STATE_COOKIE)
    if not code or not state or state != expected:
        raise HTTPException(400, "Sign-in expired or was not started here. Go to /login and try again.")
    try:
        login_name = auth.login_for_code(cfg, code)
    except httpx.HTTPError as e:
        raise HTTPException(502, "Forgejo did not complete the sign-in. Go to /login and try again.") from e
    if login_name not in cfg.allowed:
        return templates.TemplateResponse(request, "denied.html", {"user": None, "login": login_name}, status_code=403)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(auth.COOKIE, auth.make_session(cfg, login_name), max_age=auth.SESSION_DAYS * 86400,
                    httponly=True, secure=cfg.secure, samesite="lax")
    resp.delete_cookie(auth.STATE_COOKIE)
    return resp


@app.post("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(auth.COOKIE)
    return resp


@app.get("/", response_class=HTMLResponse)
def system_page(request: Request, book: str = system_books.MAIN):
    """One paper book: its newest day, every instrument's line and the equity lines (web/system.py)."""
    user_of(request)
    specs = system.opened(rows)
    if book not in specs:
        raise HTTPException(404, f"book is one of {', '.join(specs)}")
    v = system.book_view(rows, specs[book])
    return page(request, "system.html", **v, names=list(specs), paper_chart=charts.line(v["paper"], label="Paper equity", fmt="%Y-%m-%d"),
                backtest_chart=charts.line(v["backtest"], label="Backtest equity", fmt="%Y-%m-%d"))


@app.get("/instruments", response_class=HTMLResponse)
def instruments_page(request: Request):
    user_of(request)
    return page(request, "instruments.html", **system.instruments_view(rows))


@app.get("/instruments/{name}", response_class=HTMLResponse)
def instrument_page(request: Request, name: str, book: str = "", run: str = system_store.PAPER, day: str = ""):
    """One instrument's five-step calculation on one stored day of a book's run: `book`, or the first that may hold it."""
    user_of(request)
    holders = {n: s for n, s in system.opened(rows).items() if name in s.registry.instruments}
    if not holders:
        raise HTTPException(404, f"No book holds an instrument named {name}")
    book = book or next(iter(holders))
    if book not in holders:
        raise HTTPException(404, f"book is one of {', '.join(holders)} for {name}")
    if run not in system.RUNS:
        raise HTTPException(404, f"run is one of {', '.join(system.RUNS)}")
    found = system.steps(rows, holders[book], name, run, parse_day(day, "day") if day else None)
    return page(request, "instrument.html", instrument=name, names=list(holders), book=book, runs=system.RUNS, run=run, s=found)


@app.get("/rules", response_class=HTMLResponse)
def rules_page(request: Request):
    user_of(request)
    return page(request, "rules.html", **system.rules_view(rows))


@app.get("/results", response_class=HTMLResponse)
def results_page(request: Request, from_: str = Query("", alias="from"), to: str = "", by: str = "day",
                 venue: list[str] = Query([]), family: list[str] = Query([]), account: list[str] = Query([])):
    """What the book and the paper accounts earned: the systematic book against the real-money gates, the event-contract
    accounts' scorecard, and the paper ledger over any UTC date range (web/results.py, web/history.py)."""
    user_of(request)
    today_d = dt.datetime.now(dt.timezone.utc).date()
    if by not in results.LEDGER_BY:
        raise HTTPException(404, f"by is one of {', '.join(results.LEDGER_BY)}")
    end = min(ledger_day(to, "to") if to else today_d, today_d)
    start = ledger_day(from_, "from") if from_ else end - dt.timedelta(days=results.LEDGER_DAYS - 1)
    if any("\0" in v for v in (*venue, *family, *account)):  # Postgres text cannot hold one, so no account has it
        raise HTTPException(404, "No venue, family or account has that name")
    filters = {c: v for c, v in (("venue", venue), ("family", family), ("account", account)) if v}
    first = (rows(results.LEDGER_FIRST)[0]["first"] or utc_day(today_d)).astimezone(dt.timezone.utc).date()
    link = results.ledger_link
    presets = [(label, link(today_d - dt.timedelta(days=n - 1), today_d, by, filters)) for label, n in results.LEDGER_PRESETS]
    presets += [("Year to date", link(today_d.replace(month=1, day=1), today_d, by, filters)),
                ("All", link(min(first, today_d), today_d, by, filters))]
    choices: dict[str, list[str]] = {}
    for r in rows(results.LEDGER_CHOICES):
        choices.setdefault(r["col"], []).append(r["value"])
    accounts_ = paper_accounts()
    profits = {r["account"]: r["profits"] for r in rows(results.PAPER_PROFITS)}
    view = results.system_view(rows, core_config.load_config())
    ctx = {**view, "paper_chart": charts.line(view["paper"], label="Paper equity", fmt="%Y-%m-%d"),
           "backtest_chart": charts.line(view["backtest"], label="Backtest equity", fmt="%Y-%m-%d"), "start": start, "end": end, "by": by,
           "by_options": results.LEDGER_BY, "filters": filters, "presets": presets, "choices": choices,
           "unfilter": [(c, v, link(start, end, by, {**filters, c: [x for x in filters[c] if x != v]}))
                        for c in filters for v in filters[c]],
           "event_rows": league_rows.event_rows(accounts_, profits, paper_lab.rule_of),
           "forward": [a for a in accounts_ if a["drifted"] is not None],
           "hard_stop": core_config.load_config()["book"]["hard_stop"]}
    if start > end:
        return page(request, "results.html", **ctx, error=f"The from date {start} is after the to date {end}.")
    days = (end - start).days + 1
    a, b = utc_day(start), utc_day(end + dt.timedelta(days=1))
    prev_start, prev_end = start - dt.timedelta(days=days), start - dt.timedelta(days=1)
    now = history.rollup(rows, a, b, (by,), filters)
    prev = history.rollup(rows, utc_day(prev_start), a, (), filters)["total"]
    daily = now["rows"] if by == "day" else history.rollup(rows, a, b, ("day",), filters)["rows"]
    cum, points = 0.0, []
    for r in history.filled(daily, start, end, "day"):
        cum += r["pnl"] or 0.0
        points.append((utc_day(r["day"]), cum))
    if by in history.TIME:
        table = history.filled(now["rows"], start, end, by)
    else:
        table = sorted(now["rows"], key=lambda r: (-r["orders"], -r["fills"], str(r[by])))
    top = history.best(rows, a, b, by, filters)
    for r in table:
        r["link"] = results.ledger_drill(r, by, start, end, filters)
        r["best"] = top.get(r[by])
    return page(request, "results.html", **ctx, days=days, total=now["total"], prev=prev,
                prev_link=link(prev_start, prev_end, by, filters) if prev_start >= results.LEDGER_FLOOR else None,
                next_link=link(end + dt.timedelta(days=1), min(end + dt.timedelta(days=days), today_d), by, filters)
                if end < today_d else None,
                chart=charts.line(points, unit="", label="Cumulative P&L", fmt="%b %d"), table=table)


# The lanes' rows (web/lanes.py), each from the same SQL as the lane's own tab, so a card and its tab cannot disagree.
@app.get("/status", response_class=HTMLResponse)
def status_page(request: Request):
    """What is running and how fresh it is: a card per lane, the stored prices and the swap data the carry rule reads."""
    user_of(request)
    watcher = core_config.load_config()["watcher"]
    paper = paper_accounts()
    prices = system.price_ages(rows, watcher)
    paper_age = {c["match"]: c["max_age_h"] for v in venue_roster.load() for c in v["checks"] if c["source"] == "paper"}
    read = {"stale_h": STALE.total_seconds() / 3600, "paper": paper, "paper_max_age_h": paper_age, "calls": rows(CALLS),
            "calls_cfg": calls_lab.load_config(), "venues": venue_roster.rows(rows), "recorder": rows(MARKET_VENUES),
            "recorder_ages": sweep_ages(), "inputs": {r["input"]: r["newest"] for r in rows(inputs_lab.NEWEST)},
            "bankroll": next(iter(rows("SELECT * FROM bankroll")), None), "watch": rows(KILL_SWITCH),
            "guard_lifted": guard_lab.GUARD_LIFTED, "prices": prices, "book_late_h": watcher["book_late_seconds"] / 3600,
            "system_day": (rows(system.LAST_DAY, (system_books.MAIN, system_store.PAPER, None, None)) or [None])[0]}
    shown = lanes.cards(read)
    return page(request, "status.html", lanes=shown, kpis=lanes.kpis(read, shown), prices=prices, futures=rows(FUTURES_COVERAGE))














def utc_day(d: dt.date) -> dt.datetime:
    return dt.datetime.combine(d, dt.time(), dt.timezone.utc)


def parse_day(s: str, what: str) -> dt.date:
    try:
        return dt.date.fromisoformat(s)
    except ValueError:
        raise HTTPException(404, f"{what} is YYYY-MM-DD")






def ledger_day(s: str, what: str) -> dt.date:
    day = parse_day(s, what)
    if day < results.LEDGER_FLOOR:
        raise HTTPException(404, f"{what} is a day from {results.LEDGER_FLOOR} on")
    return day
































































def sweep_ages() -> tuple[int, dict[str, int]]:
    return market_sweep_ages(MARKETS)


@app.get("/markets", response_class=HTMLResponse)
def markets(request: Request):
    user_of(request)
    max_age, ages = sweep_ages()
    return page(request, "markets.html", venues=rows(MARKET_VENUES), errors=rows(SWEEP_ERRORS), backfill=rows(BACKFILL),
                max_age=max_age, ages=ages)


@app.get("/links", response_class=HTMLResponse)
def links(request: Request, status: str = ""):
    user_of(request)
    if status and status not in LINK_STATUSES:
        raise HTTPException(404, f"No link status {status}")
    return page(request, "links.html", status=status, statuses=LINK_STATUSES,
                summary=rows(LINK_SUMMARY, (list(LINK_STATUSES),)), links=rows(LINKS, (status, status)),
                asks=rows(LINK_ASKS))


@app.get("/markets/book", response_class=HTMLResponse)
def markets_book(request: Request, signal_source: str = ""):
    user_of(request)
    tax = taxonomy.load()
    if signal_source and signal_source not in tax["signal_sources"]:
        raise HTTPException(404, "Unknown signal source")
    def selected(found):
        return [r for r in found if not signal_source
                or tax["market_categories"].get(r["family"], {}).get("signal_source") == signal_source]
    return page(request, "markets_book.html", backtests=selected(rows(MARKET_BACKTESTS)), readiness=selected(rows(MARKET_READINESS)),
                categories=selected(rows(MARKET_CATEGORIES)), signal_source=signal_source, signal_sources=tax["signal_sources"],
                family_categories=tax["market_categories"], demo=rows(DEMO_ORDERS))


# Every call newest first with its scores by horizon (lab/inputs/calls.py), and the scored rows groups() summarizes.
CALLS = """
SELECT c.*, coalesce(jsonb_object_agg(s.horizon, jsonb_build_object('exit', s.exit_session, 'pnl', s.pnl,
       'excess', s.excess)) FILTER (WHERE s.call_id IS NOT NULL), '{}') AS scores
FROM calls c LEFT JOIN call_scores s ON s.call_id = c.id GROUP BY c.id ORDER BY c.created_at DESC, c.id DESC
"""


@app.get("/calls", response_class=HTMLResponse)
def calls(request: Request):
    """Every trade idea recorded before its outcome, each horizon's score once its exit close has printed, and the
    record per who, signal source, instrument and horizon, and each event rule's record against every rule trial."""
    trials = rows("SELECT count(*) AS n FROM trials WHERE exchange = %s", (call_rules.EXCHANGE,))[0]["n"]
    return page(request, "calls.html", calls=rows(CALLS), groups=calls_lab.groups(rows(calls_lab.SCORED)),
                rules=call_rules.records(rows(call_rules.RULE_SCORES), trials), rule_trials=trials)


@app.get("/accounts", response_class=HTMLResponse)
def accounts(request: Request):
    """Every account we hold or paper-trade, read only: the newest read of each, each broker account beside its paper
    copy, and the watcher's kill-switch state."""
    user_of(request)
    return page(request, "accounts.html", guard_lifted=guard_lab.GUARD_LIFTED,
                copies=system.copies_view(rows, system_books.load_books()), brokers=rows(BROKERS), wallets=rows(WALLETS),
                watch=rows(KILL_SWITCH), paper_accounts=paper_accounts(), venues=venue_roster.rows(rows),
                stale_before=dt.datetime.now(dt.timezone.utc) - STALE)
