"""Prometheus metrics for the paper books and the lab, read from the trader database at scrape time.

Served on its own port (METRICS_PORT, default 9100) so the public Ingress, which routes only the
site port, never exposes it. home-config scrapes it with a ServiceMonitor and alerts on it.
"""

import datetime as dt
import math
import os

from prometheus_client import CollectorRegistry, start_http_server
from prometheus_client.core import GaugeMetricFamily
from psycopg.rows import dict_row

from lab import inputs
from lab.core.db import connect
from lab.events import archive_venues, paper_venues, quiet_limits, results_watch, sweep_ages
from lab.core.config import load_config
from lab.futures.funding import swap_venues
from lab.money.watcher import BOOK, BOOK_NAME, BOOK_ROW, BOOK_RUN
from lab.system import store
from lab.system.instruments import load_registry
from web.queries import BROKER_EQUITY, METRIC_FUTURES

# Every row one watcher pass writes, read or failed, gets that pass's checked_at. A row the newest pass did not write
# is an account gone from its league: no pass reads it again, so it would age as blind forever. It stays in the table
# with its breach and stop state; only the per-account series skip it, and a dead watcher still ages every row of its last pass.
WATCH = ("SELECT w.bot, w.checked_at, w.seen_at, w.state, w.capital, w.equity, w.day_open, w.breached_at, p.venue, "
         "w.checked_at = max(w.checked_at) OVER () AS current "
         "FROM watch w LEFT JOIN paper_accounts p ON p.account = w.bot")
# Event-contract markets (lab/events). A venue counts while it has a recorder sweep in the last week, so a venue
# whose CronJob is removed stops reporting instead of alerting stale forever.
SWEEPS = """
SELECT DISTINCT ON (venue) venue, ok,
       max(finished_at) FILTER (WHERE ok) OVER w AS last_ok,
       count(*) FILTER (WHERE started_at > now() - interval '1 hour') OVER w AS runs_1h,
       count(*) FILTER (WHERE NOT ok AND started_at > now() - interval '1 hour') OVER w AS failed_1h
FROM market_sweeps WHERE started_at > now() - interval '7 days'
WINDOW w AS (PARTITION BY venue)
ORDER BY venue, started_at DESC
"""
LAST_SWEEP = """
SELECT DISTINCT ON (venue) venue, seen, changes, extract(epoch FROM finished_at - started_at) AS took
FROM market_sweeps WHERE ok AND started_at > now() - interval '7 days' ORDER BY venue, started_at DESC
"""
# Each venue's results stored by its good sweeps in the last 24 h, and its usual day: the 75th percentile of the 24 h
# windows before, none until it has a week of them. Counted from the sweeps, so a history refill never moves it.
# A window with no good sweep is left out, never read as 0: an outage must not lower the usual day, and a venue with no
# good sweep in 24 h has no reading here because TraderMarketsRecorderStale owns it.
RESULTS = """
SELECT venue, max(n) FILTER (WHERE ago = 0) AS day,
       CASE WHEN count(*) FILTER (WHERE ago > 0) >= 7
            THEN percentile_cont(0.75) WITHIN GROUP (ORDER BY n) FILTER (WHERE ago > 0) END AS usual
FROM (SELECT venue, floor(extract(epoch FROM now() - started_at) / 86400) AS ago, sum(resolved) AS n FROM market_sweeps
      WHERE ok AND started_at > now() - make_interval(days => %s) GROUP BY 1, 2) d
GROUP BY venue
"""
# The newest archive run over each venue (lab/events/archive.py, migration 100).
ARCHIVE_RUNS = "SELECT venue, finished_at, due - archived AS remaining FROM market_archive_runs"
LINKS = "SELECT split_part(source, ':', 1) AS source, status, count(*) AS n FROM market_links GROUP BY 1, 2"
# Each venue's newest paper order, filled or not: a venue in [paper] venues past its quiet_after_h while its recorder is
# fresh is a league that stopped placing orders (0 from 2026-11-15 to 11-17 with every job green; tr-327).
# Read per account from paper_orders_account_sent_at: a GROUP BY over the join seq-scans every order each scrape (tr-667).
PAPER_ORDERS = """
SELECT a.venue, max(o.sent_at) AS newest FROM paper_accounts a
CROSS JOIN LATERAL (SELECT sent_at FROM paper_orders WHERE account = a.account ORDER BY sent_at DESC LIMIT 1) o
GROUP BY 1
"""
# Only [paper] venues' accounts, as PAPER_ORDERS: a venue taken out of [paper] has no pass to mark its accounts again.
PAPER = ("SELECT account, capital, equity, open_positions, marked_at FROM paper_accounts "
         "WHERE marked_at IS NOT NULL AND venue = ANY(%s)")
# The decision record (lab/core/decisions.py, migration 055): decisions per action, each account's newest pass
# through the funnel, and the paper fills since a league's first traced entry that have no decision.
DECISIONS = "SELECT league, account, action, count(*) AS n FROM decisions GROUP BY 1, 2, 3"
# A GROUP BY over decision_funnel seq-scans its 1M+ rows each scrape (tr-636); the recursive CTE skip-scans the few
# (league, account) keys on the primary key instead, then reads each key's newest pass from the same index.
FUNNEL = """
WITH RECURSIVE k AS (
    (SELECT league, account FROM decision_funnel ORDER BY league, account LIMIT 1)
    UNION ALL
    SELECT n.league, n.account FROM k CROSS JOIN LATERAL (
        SELECT league, account FROM decision_funnel WHERE (league, account) > (k.league, k.account)
        ORDER BY league, account LIMIT 1) n
)
SELECT f.league, f.account, f.reason, f.n FROM k
CROSS JOIN LATERAL (SELECT max(pass_at) AS pass_at FROM decision_funnel
                    WHERE league = k.league AND account = k.account) l
JOIN decision_funnel f ON f.league = k.league AND f.account = k.account AND f.pass_at = l.pass_at
"""
# The decision side repeats the predicate of decisions_filled (migration 095) word for word: without it the anti-join
# reads every unfilled order's decision as well (tr-733).
UNTRACED = """
SELECT 'event_contracts' AS league, count(*) AS n FROM paper_orders o JOIN paper_accounts a USING (account)
WHERE o.contracts > 0 AND a.venue <> 'alpaca'  -- the retired stock league's orders (migration 063), kept as history
  AND o.sent_at >= (SELECT min(decided_at) FROM decisions WHERE league = 'event_contracts' AND action = 'enter')
  AND NOT EXISTS (SELECT 1 FROM decisions d WHERE d.fill_source = 'paper'
                  AND (d.sizing->>'contracts')::double precision > 0 AND d.fill_id = o.id)
"""
# The systematic book (lab/system): each book's newest day, the paper's newest day beside the replay of the same day
# (lab/system/run.py, none before its first replay), the paper's capital as the watcher reads it, and each instrument's newest close, read per instrument from the (instrument, day) key.
SYSTEM_BOOKS = "SELECT DISTINCT ON (book, run) book, run, equity FROM system_daily ORDER BY book, run, day DESC"
SYSTEM_DRIFT = """
SELECT p.equity AS paper, r.equity AS replay
FROM system_daily p LEFT JOIN system_daily r ON r.book = p.book AND r.run = %(replay)s AND r.day = p.day
WHERE p.book = %(book)s AND p.run = %(paper)s ORDER BY p.day DESC LIMIT 1
"""
SYSTEM_PRICES = """
SELECT i AS instrument, (SELECT final_at FROM instrument_prices WHERE instrument = i ORDER BY day DESC LIMIT 1) AS newest
FROM unnest(%s::text[]) AS i
"""
# The system's paper orders at a broker, on the views of migration 101 that lab/stages/execute.py reports from.
SYSTEM_ORDERS = {
    "failures": "SELECT book, (SELECT count(*) FROM system_order_failures f WHERE f.book = o.book) AS n "
                "FROM (SELECT DISTINCT book FROM system_orders) o",
    "held": "SELECT book, instrument, gap FROM system_held_gaps",
    "prices": "SELECT DISTINCT ON (book, instrument) book, instrument, cost_bps FROM system_price_gaps "
              "ORDER BY book, instrument, day DESC",
}
# Hourly reads in the last 3h30m (three or four runs): a name with no good read among them counts its failed ones. A
# failed login is stored under the source's name (tastytrade), a failed account under the account's (tastytrade_demo).
BROKER_FAILS = """
SELECT broker, CASE WHEN bool_and(error IS NOT NULL) THEN count(*) ELSE 0 END AS failed FROM broker_balances
WHERE read_at > now() - interval '3 hours 30 minutes' GROUP BY broker
"""


def age(now: dt.datetime, t: dt.datetime | None) -> float | None:
    return None if t is None else (now - t).total_seconds()


class TraderCollector:
    """One read-only pass over the database per scrape; trader_db_up 0 when that pass fails."""

    def __init__(self, conn_factory=connect):
        self.conn_factory = conn_factory

    def describe(self):
        return []

    def collect(self):
        up = GaugeMetricFamily("trader_db_up", "1 when the exporter read the trader database on this scrape")
        try:
            with self.conn_factory() as c, c.cursor(row_factory=dict_row) as cur:
                now = cur.execute("SELECT now() AS now").fetchone()["now"]
                watch = cur.execute(WATCH).fetchall()
                bank = cur.execute("SELECT breached_at FROM bankroll").fetchall()
                futures = cur.execute(METRIC_FUTURES, {"venues": swap_venues()}).fetchall()
                sweeps = cur.execute(SWEEPS).fetchall()
                last_sweep = cur.execute(LAST_SWEEP).fetchall()
                results = cur.execute(RESULTS, (results_watch()["results_usual_days"] + 1,)).fetchall()
                links = cur.execute(LINKS).fetchall()
                archive_runs = cur.execute(ARCHIVE_RUNS).fetchall()
                paper = cur.execute(PAPER, (paper_venues(),)).fetchall()
                orders = {r["venue"]: r["newest"] for r in cur.execute(PAPER_ORDERS).fetchall()}
                decisions = cur.execute(DECISIONS).fetchall()
                funnel = cur.execute(FUNNEL).fetchall()
                untraced = cur.execute(UNTRACED).fetchall()
                brokers = cur.execute(BROKER_EQUITY).fetchall()
                broker_fails = cur.execute(BROKER_FAILS).fetchall()
                system_orders = {k: cur.execute(q).fetchall() for k, q in SYSTEM_ORDERS.items()}
                newest = {r["input"]: r["newest"] for r in cur.execute(inputs.NEWEST).fetchall()}
                registry = load_registry()
                books = cur.execute(SYSTEM_BOOKS).fetchall()
                drift = cur.execute(SYSTEM_DRIFT, {"book": BOOK_NAME, "paper": store.PAPER, "replay": store.REPLAY}).fetchone()
                paper_book = cur.execute(BOOK, {"book": BOOK_NAME, "run": BOOK_RUN}).fetchone()
                prices = cur.execute(SYSTEM_PRICES, (list(registry.instruments),)).fetchall()
        except Exception:  # noqa: BLE001 - any failure is reported as the db being unreadable
            up.add_metric([], 0)
            yield up
            return
        up.add_metric([], 1)
        yield up
        yield from watch_metrics(now, watch)
        yield family("trader_bankroll_breached", "1 while the one bankroll is stopped (lab/money/watcher.py): every "
                     "money account takes no entries until a human clears it", [],
                     (([], int(b["breached_at"] is not None)) for b in bank))
        yield family("trader_futures_age_seconds", "Seconds since the newest funding or open interest row of each exchange",
                     ["kind", "exchange"], (([f["kind"], f["exchange"]], age(now, f["newest"])) for f in futures))
        yield from market_metrics(now, sweeps, last_sweep, links)
        yield from result_metrics(results)
        yield from archive_metrics(now, archive_runs)
        yield from paper_metrics(now, paper, orders)
        yield from decision_metrics(decisions, funnel, untraced)
        yield from broker_metrics(now, brokers, broker_fails)
        yield from order_metrics(**system_orders)
        yield from input_metrics(now, newest)
        yield from system_metrics(now, registry, books, drift, paper_book, prices)


def family(name: str, doc: str, labels: list[str], items) -> GaugeMetricFamily:
    g = GaugeMetricFamily(name, doc, labels=labels)
    for values, v in items:
        if v is not None:
            g.add_metric(values, float(v))
    return g


def watch_metrics(now, watch):
    yield family("trader_watch_age_seconds", "Seconds since the watcher last finished a pass", [],
                 [([], age(now, max((w["checked_at"] for w in watch), default=None)))])
    watch = [w for w in watch if w["current"]]
    yield family("trader_watch_unseen_seconds", "Seconds since the watcher last read the account", ["bot"],
                 (([w["bot"]], age(now, w["seen_at"])) for w in watch))
    unseen = load_config()["watcher"]["unseen_after_seconds"]
    book, venues = sweep_ages()

    def limit(w):
        # A paper account is read only when its league's pass marks it, once a 5-min CronJob at the
        # fastest, so `unseen` (five watcher cadences) would be one pass with no slack: it gets its league's own
        # freshness limit, past which that league takes no entries either.
        if w["venue"]:
            return max(unseen, venues.get(w["venue"], book) * 60)
        if w["bot"] == BOOK_ROW:  # the systematic book, written by one daily pass
            return load_config()["watcher"]["book_late_seconds"]
        return unseen

    yield family("trader_watch_unseen_limit_seconds", "Seconds unread past which the account is blind: [watcher] "
                 "unseen_after_seconds, or for a paper account its league's freshness limit", ["bot"],
                 (([w["bot"]], limit(w)) for w in watch))
    yield family("trader_watch_running", "1 when the account takes entries, 0 when it is paused or stopped", ["bot"],
                 (([w["bot"]], None if w["state"] is None else int(w["state"] == "running")) for w in watch))
    yield family("trader_watch_breached", "1 when the account broke the daily loss limit this UTC day", ["bot"],
                 (([w["bot"]], int(w["breached_at"] is not None)) for w in watch))
    yield family("trader_watch_day_loss_ratio", "Equity lost since the UTC day's first reading, share of capital",
                 ["bot"], (([w["bot"]], None if w["equity"] is None else (w["day_open"] - w["equity"]) / w["capital"])
                           for w in watch))


def market_metrics(now, sweeps, last_sweep, links):
    default, limits = sweep_ages()
    yield family("trader_markets_sweep_stale_seconds", "Seconds past which the venue's recorder sweep is stale",
                 ["venue"], (([s["venue"]], limits.get(s["venue"], default) * 60) for s in sweeps))
    yield family("trader_markets_sweep_age_seconds", "Seconds since the venue's newest successful recorder sweep ended",
                 ["venue"], (([s["venue"]], age(now, s["last_ok"])) for s in sweeps))
    yield family("trader_markets_sweep_ok", "1 when the venue's newest recorder sweep succeeded", ["venue"],
                 (([s["venue"]], int(s["ok"])) for s in sweeps))
    yield family("trader_markets_sweeps_1h", "Recorder sweeps of the venue started in the last hour", ["venue"],
                 (([s["venue"]], s["runs_1h"]) for s in sweeps))
    yield family("trader_markets_sweeps_failed_1h", "Recorder sweeps of the venue that failed in the last hour, an "
                 "adapter or venue error each", ["venue"], (([s["venue"]], s["failed_1h"]) for s in sweeps))
    yield family("trader_markets_sweep_seen", "Open outcomes in the venue's newest successful sweep", ["venue"],
                 (([s["venue"]], s["seen"]) for s in last_sweep))
    yield family("trader_markets_sweep_changes", "Changed quotes the venue's newest successful sweep wrote", ["venue"],
                 (([s["venue"]], s["changes"]) for s in last_sweep))
    yield family("trader_markets_sweep_duration_seconds", "How long the venue's newest successful sweep took",
                 ["venue"], (([s["venue"]], s["took"]) for s in last_sweep))
    yield family("trader_markets_links", "Cross-venue links by how they were made (rule, llm) and their status",
                 ["source", "status"], (([r["source"], r["status"]], r["n"]) for r in links))


def result_metrics(results):
    cfg = results_watch()
    yield family("trader_markets_results_1d", "Results the venue's recorder sweeps stored in the last 24 h", ["venue"],
                 (([r["venue"]], r["day"]) for r in results))
    yield family("trader_markets_results_low_1d", "Fewer results than this in 24 h is a collapse: [recorder] "
                 "results_low_share of the venue's usual day; none for a venue under results_min_day", ["venue"],
                 (([r["venue"]], r["usual"] * cfg["results_low_share"]) for r in results
                  if r["usual"] is not None and r["usual"] >= cfg["results_min_day"]))


def archive_metrics(now, runs):
    runs = {r["venue"]: r for r in runs}
    ended = {v: runs[v]["finished_at"] if v in runs else None for v in archive_venues()}
    yield family("trader_markets_archive_age_seconds", "Seconds since an archive run last got through the venue's due "
                 "settle dates (+Inf when none has)", ["venue"],
                 (([v], math.inf if t is None else age(now, t)) for v, t in ended.items()))
    yield family("trader_markets_archive_due", "Settle dates due for the archive that the venue's newest run has not "
                 "archived: still to come, or failed", ["venue"],
                 (([v], runs[v]["remaining"]) for v in ended if v in runs))


def input_metrics(now, newest):
    """Each input with a reader (lab/inputs/inputs.toml): the age of its newest reading, and its limit, so a rule can compare
    the two; an input never read has no age, which absent() catches."""
    fed = inputs.freshness(newest, now)
    yield family("trader_input_age_seconds", "Seconds since the input's newest reading (input_readings)", ["input"],
                 (([i["input"]], age(now, i["newest"])) for i in fed))
    yield family("trader_input_fresh_seconds", "The input's fresh_min in lab/inputs/inputs.toml, in seconds", ["input"],
                 (([i["input"]], i["fresh_min"] * 60) for i in fed))


def system_metrics(now, registry, books, drift, paper_book, prices):
    """The systematic book: each book's equity, the paper's drift from the replay of its own days, and each
    instrument's price age beside its class's stale limit ([watcher] in lab/core/gates.toml)."""
    cfg = load_config()["watcher"]
    yield family("trader_system_equity", "A book's equity on its newest day, by run: paper, replay (the paper days "
                 "replayed on the closes stored now), backtest, survivorship or survivors", ["book", "run"],
                 (([b["book"], b["run"]], b["equity"]) for b in books))
    capital = None if paper_book is None else paper_book["capital"]
    gap = None if drift is None or drift["replay"] is None else abs(drift["paper"] - drift["replay"]) / capital
    yield family("trader_system_capital", "The paper book's capital, its first day's opening equity", [], [([], capital)])
    yield family("trader_system_drawdown_limit_ratio", "[book] hard_stop: a paper book fall from its peak past this "
                 "share of capital is TraderSystemDrawdown", [], [([], load_config()["book"]["hard_stop"])])
    yield family("trader_system_drift_ratio", "The paper book's equity away from its replay on the paper's newest day, "
                 "share of capital", [], [([], gap)])
    yield family("trader_system_drift_limit_ratio", "[watcher] book_drift: drift past it is TraderSystemPaperDrift",
                 [], [([], cfg["book_drift"])])
    stale = cfg["price_stale_hours"]
    yield family("trader_system_price_age_seconds", "Seconds since the instrument's newest stored close became final; "
                 "an instrument never stored has none", ["instrument"],
                 (([p["instrument"]], age(now, p["newest"])) for p in prices))
    yield family("trader_system_price_stale_seconds", "Past this age the instrument's price is stale: [watcher] "
                 "price_stale_hours of its class", ["instrument"],
                 (([n], stale[i.asset_class] * 3600) for n, i in registry.instruments.items()))


def decision_metrics(decisions, funnel, untraced):
    yield family("trader_decisions_total", "Recorded decisions of each paper account: enter, exit or near_miss",
                 ["league", "account", "action"], (([d["league"], d["account"], d["action"]], d["n"]) for d in decisions))
    yield family("trader_decision_funnel", "Book rows of the account's newest pass by the first check they failed, or "
                 "what became of their order", ["league", "account", "check"],
                 (([f["league"], f["account"], f["reason"]], f["n"]) for f in funnel))
    yield family("trader_fills_untraced", "Fills since the league's first traced entry with no decision row",
                 ["league"], (([u["league"]], u["n"]) for u in untraced))


def paper_metrics(now, paper, orders):
    quiet = quiet_limits()
    yield family("trader_paper_order_age_seconds", "Seconds since the venue's newest paper order, filled or not, for "
                 "each venue in [paper] venues (+Inf when it never sent one)", ["venue"],
                 (([v], math.inf if orders.get(v) is None else age(now, orders[v])) for v in quiet))
    yield family("trader_paper_order_quiet_seconds", "The venue's quiet_after_h in lab/events/markets.toml, in seconds: "
                 "longer without an order is a stopped league", ["venue"], (([v], h * 3600) for v, h in quiet.items()))
    yield family("trader_paper_equity", "A paper account's equity at its last mark: capital, realized, open marked",
                 ["account"], (([p["account"]], p["equity"]) for p in paper))
    yield family("trader_paper_capital", "A paper account's starting capital", ["account"],
                 (([p["account"]], p["capital"]) for p in paper))
    yield family("trader_paper_open_positions", "A paper account's open filled positions", ["account"],
                 (([p["account"]], p["open_positions"]) for p in paper))
    yield family("trader_paper_marked_age_seconds", "Seconds since the paper league last marked the account",
                 ["account"], (([p["account"]], age(now, p["marked_at"])) for p in paper))


def order_metrics(failures, held, prices):
    yield family("trader_system_order_failures", "The book's broker paper orders that ended short of whole in the last "
                 "day, or are still open after a session closed: above 0 is TraderSystemOrderFailed", ["book"],
                 (([f["book"]], f["n"]) for f in failures))
    yield family("trader_system_held_gap_shares", "Shares the broker held beyond the book's own on the newest day "
                 "compared", ["book", "instrument"], (([h["book"], h["instrument"]], h["gap"]) for h in held))
    yield family("trader_system_fill_gap_bps", "The newest broker fill price against the book's assumed one, in basis "
                 "points; positive is worse for us", ["book", "instrument"],
                 (([p["book"], p["instrument"]], p["cost_bps"]) for p in prices))


def broker_metrics(now, brokers, fails):
    # A real account's balance stays on the signed-in site, out of Prometheus; only its read age is exported.
    yield family("trader_broker_equity", "A broker paper account's equity at its last good read", ["broker"],
                 (([b["broker"]], b["equity"]) for b in brokers if b["paper"]))
    yield family("trader_broker_read_age_seconds", "Seconds since the last good read of a broker account", ["broker"],
                 (([b["broker"]], age(now, b["read_at"])) for b in brokers))
    yield family("trader_broker_failed_reads", "Failed reads of a broker account or source in the last 3h30m, 0 when it "
                 "also read well in that time", ["broker"], (([f["broker"]], f["failed"]) for f in fails))


def serve(port: int | None = None) -> CollectorRegistry:
    registry = CollectorRegistry()
    registry.register(TraderCollector())
    start_http_server(port or int(os.environ.get("METRICS_PORT", "9100")), registry=registry)
    return registry

