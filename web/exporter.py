"""Prometheus metrics for the league and the lab, read from the trader database at scrape time.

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
from lab.events import paper_venues, quiet_limits, sweep_ages
from lab.core.config import load_config
from lab.futures.funding import swap_venues
from lab.money.watcher import BOOK, BOOK_ROW
from lab.system import store
from lab.system.instruments import load_registry
from web.queries import METRIC_BOTS, METRIC_RUNS, METRIC_FUTURES

RUN_KINDS = ("analysis", "walkforward", "reproduce")

# Every row one watcher pass writes, read or failed, gets that pass's checked_at. A row the newest pass did not write
# is a bot gone from the roster or an account gone from its league: no pass reads it again, so it would age as blind
# forever (the agg bots renamed 2026-11-10). It stays in the table with its breach and stop state; only the
# per-bot series skip it, and a dead watcher still ages every row of its last pass.
WATCH = ("SELECT w.bot, w.checked_at, w.seen_at, w.state, w.capital, w.equity, w.day_open, w.breached_at, p.venue, "
         "w.checked_at = max(w.checked_at) OVER () AS current "
         "FROM watch w LEFT JOIN paper_accounts p ON p.account = w.bot")
CANDLES = """
SELECT exchange, max(last_ts) AS newest, max(updated_at) AS updated, count(*) AS series
FROM data_coverage GROUP BY exchange
"""
# lab/crypto/reproduce.py: the newest finished reproduce run's counts.
REPRO = ("SELECT (raw->>'checked')::int AS checked, (raw->>'mismatch')::int AS mismatch FROM runs "
         "WHERE kind = 'reproduce' AND finished_at IS NOT NULL ORDER BY finished_at DESC LIMIT 1")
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
LINKS = "SELECT split_part(source, ':', 1) AS source, status, count(*) AS n FROM market_links GROUP BY 1, 2"
# metrics.reconcile: per bot, paper trades against the drift backtest and the shortfall.
RECONCILE = ("SELECT bot, kind, count(*) AS n, avg(delay_s) AS delay_s, avg(price_gap) AS price, avg(fee_gap) AS fee, "
             "avg(profit_gap) AS profit FROM reconcile GROUP BY 1, 2")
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
UNTRACED = """
SELECT 'event_contracts' AS league, count(*) AS n FROM paper_orders o JOIN paper_accounts a USING (account)
WHERE o.contracts > 0 AND a.venue <> 'alpaca'  -- the retired stock league's orders (migration 063), kept as history
  AND o.sent_at >= (SELECT min(decided_at) FROM decisions WHERE league = 'event_contracts' AND action = 'enter')
  AND NOT EXISTS (SELECT 1 FROM decisions d WHERE d.fill_source = 'paper' AND d.fill_id = o.id)
"""
# The systematic book (lab/system): each book's newest day, the paper's newest day beside the replay of the same day
# (lab/system/run.py, none before its first replay), the paper's capital as the watcher reads it, and each instrument's newest close, read per instrument from the (instrument, day) key.
SYSTEM_BOOKS = "SELECT DISTINCT ON (book) book, equity FROM system_daily ORDER BY book, day DESC"
SYSTEM_DRIFT = """
SELECT p.equity AS paper, r.equity AS replay
FROM system_daily p LEFT JOIN system_daily r ON r.book = %(replay)s AND r.day = p.day
WHERE p.book = %(paper)s ORDER BY p.day DESC LIMIT 1
"""
SYSTEM_PRICES = """
SELECT i AS instrument, (SELECT final_at FROM instrument_prices WHERE instrument = i ORDER BY day DESC LIMIT 1) AS newest
FROM unnest(%s::text[]) AS i
"""
BROKERS = "SELECT DISTINCT ON (broker) broker, paper, equity, read_at FROM broker_balances WHERE error IS NULL ORDER BY broker, read_at DESC"
# Hourly reads in the last 3h30m (three or four runs): a name with no good read among them counts its failed ones. A
# failed login is stored under the source's name (tastytrade), a failed account under the account's (tastytrade_7055).
BROKER_FAILS = """
SELECT broker, CASE WHEN bool_and(error IS NOT NULL) THEN count(*) ELSE 0 END AS failed FROM broker_balances
WHERE read_at > now() - interval '3 hours 30 minutes' GROUP BY broker
"""


def age(now: dt.datetime, t: dt.datetime | None) -> float | None:
    return None if t is None else (now - t).total_seconds()


def ts(t: dt.datetime | None) -> float | None:
    return None if t is None else t.timestamp()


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
                bots = cur.execute(METRIC_BOTS).fetchall()
                watch = cur.execute(WATCH).fetchall()
                bank = cur.execute("SELECT breached_at FROM bankroll").fetchall()
                runs = cur.execute(METRIC_RUNS, (list(RUN_KINDS),)).fetchall()
                repro = cur.execute(REPRO).fetchall()
                candles = cur.execute(CANDLES).fetchall()
                futures = cur.execute(METRIC_FUTURES, {"venues": swap_venues()}).fetchall()
                sweeps = cur.execute(SWEEPS).fetchall()
                last_sweep = cur.execute(LAST_SWEEP).fetchall()
                links = cur.execute(LINKS).fetchall()
                paper = cur.execute(PAPER, (paper_venues(),)).fetchall()
                orders = {r["venue"]: r["newest"] for r in cur.execute(PAPER_ORDERS).fetchall()}
                decisions = cur.execute(DECISIONS).fetchall()
                funnel = cur.execute(FUNNEL).fetchall()
                untraced = cur.execute(UNTRACED).fetchall()
                brokers = cur.execute(BROKERS).fetchall()
                broker_fails = cur.execute(BROKER_FAILS).fetchall()
                rec = cur.execute(RECONCILE).fetchall()
                newest = {r["input"]: r["newest"] for r in cur.execute(inputs.NEWEST).fetchall()}
                registry = load_registry()
                books = cur.execute(SYSTEM_BOOKS).fetchall()
                drift = cur.execute(SYSTEM_DRIFT, {"paper": store.PAPER, "replay": store.REPLAY}).fetchone()
                paper_book = cur.execute(BOOK, {"book": store.PAPER}).fetchone()
                prices = cur.execute(SYSTEM_PRICES, (list(registry.instruments),)).fetchall()
        except Exception:  # noqa: BLE001 - any failure is reported as the db being unreadable
            up.add_metric([], 0)
            yield up
            return
        up.add_metric([], 1)
        yield up
        yield from bot_metrics(now, bots)
        yield from watch_metrics(now, watch)
        yield family("trader_bankroll_breached", "1 while the one bankroll is stopped (lab/money/watcher.py): every "
                     "money account takes no entries until a human clears it", [],
                     (([], int(b["breached_at"] is not None)) for b in bank))
        yield from run_metrics(runs)
        yield family("trader_repro_checked", "Cached chunks and folds the newest reproduce run ran again and compared",
                     [], (([], r["checked"]) for r in repro))
        yield family("trader_repro_mismatch", "Of those, how many came out different from the stored result",
                     [], (([], r["mismatch"]) for r in repro))
        yield from candle_metrics(now, candles)
        yield family("trader_futures_age_seconds", "Seconds since the newest funding or open interest row of each exchange",
                     ["kind", "exchange"], (([f["kind"], f["exchange"]], age(now, f["newest"])) for f in futures))
        yield from market_metrics(now, sweeps, last_sweep, links)
        yield from paper_metrics(now, paper, orders)
        yield from decision_metrics(decisions, funnel, untraced)
        yield from broker_metrics(now, brokers, broker_fails)
        yield from reconcile_metrics(rec)
        yield from input_metrics(now, newest)
        yield from system_metrics(now, registry, books, drift, paper_book, prices)


def family(name: str, doc: str, labels: list[str], items) -> GaugeMetricFamily:
    g = GaugeMetricFamily(name, doc, labels=labels)
    for values, v in items:
        if v is not None:
            g.add_metric(values, float(v))
    return g


def bot_metrics(now, bots):
    yield family("trader_bot_dry_run", "1 when the bot's newest snapshot reports dry run, 0 when it trades for real",
                 ["bot"], (([b["bot"]], None if b["dry_run"] is None else int(b["dry_run"])) for b in bots))
    yield family("trader_bot_snapshot_age_seconds", "Seconds since the newest ingest snapshot of the bot",
                 ["bot"], (([b["bot"]], age(now, b["ts"])) for b in bots))
    yield family("trader_bot_snapshot_error", "1 when the newest snapshot holds an API error instead of numbers",
                 ["bot"], (([b["bot"]], int(b["error"] is not None)) for b in bots))
    yield family("trader_bot_open_trades", "Open trades in the newest snapshot", ["bot"],
                 (([b["bot"]], b["open_trades"]) for b in bots))
    yield family("trader_bot_closed_trades", "Closed trades in the newest snapshot", ["bot"],
                 (([b["bot"]], b["closed_trades"]) for b in bots))
    yield family("trader_bot_profit_pct", "Profit of all trades, percent of starting balance, newest snapshot",
                 ["bot", "cohort"], (([b["bot"], b["cohort"]], b["profit_all_pct"]) for b in bots))
    newest = max((b["ts"] for b in bots), default=None)
    yield family("trader_ingest_age_seconds", "Seconds since any bot snapshot was written", [],
                 [([], age(now, newest))])


def watch_metrics(now, watch):
    yield family("trader_watch_age_seconds", "Seconds since the watcher last finished a pass", [],
                 [([], age(now, max((w["checked_at"] for w in watch), default=None)))])
    watch = [w for w in watch if w["current"]]
    yield family("trader_watch_unseen_seconds", "Seconds since the watcher last read the bot", ["bot"],
                 (([w["bot"]], age(now, w["seen_at"])) for w in watch))
    unseen = load_config()["watcher"].get("unseen_after_seconds", 300)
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

    yield family("trader_watch_unseen_limit_seconds", "Seconds unread past which the bot is blind: [watcher] "
                 "unseen_after_seconds, or for a paper account its league's freshness limit", ["bot"],
                 (([w["bot"]], limit(w)) for w in watch))
    yield family("trader_watch_running", "1 when the bot takes entries, 0 when it is paused or stopped", ["bot"],
                 (([w["bot"]], None if w["state"] is None else int(w["state"] == "running")) for w in watch))
    yield family("trader_watch_breached", "1 when the bot broke the daily loss limit this UTC day", ["bot"],
                 (([w["bot"]], int(w["breached_at"] is not None)) for w in watch))
    yield family("trader_watch_day_loss_ratio", "Equity lost since the UTC day's first reading, share of capital",
                 ["bot"], (([w["bot"]], None if w["equity"] is None else (w["day_open"] - w["equity"]) / w["capital"])
                           for w in watch))


def run_metrics(runs):
    yield family("trader_run_started_timestamp_seconds", "Start of the newest run of each kind", ["kind"],
                 (([r["kind"]], ts(r["started_at"])) for r in runs))
    yield family("trader_run_finished_timestamp_seconds", "End of the newest finished run of each kind", ["kind"],
                 (([r["kind"]], ts(r["finished_at"])) for r in runs))
    yield family("trader_run_ok", "1 when the newest finished run of each kind succeeded", ["kind"],
                 (([r["kind"]], None if r["ok"] is None else int(r["ok"])) for r in runs))
    yield family("trader_run_last_ok_timestamp_seconds", "End of the newest successful run of each kind", ["kind"],
                 (([r["kind"]], ts(r["last_ok_at"])) for r in runs))


def candle_metrics(now, candles):
    yield family("trader_candle_age_seconds", "Seconds since the newest stored candle of each exchange",
                 ["exchange"], (([c["exchange"]], age(now, c["newest"])) for c in candles))
    yield family("trader_coverage_age_seconds", "Seconds since backfill last recorded coverage for each exchange",
                 ["exchange"], (([c["exchange"]], age(now, c["updated"])) for c in candles))
    yield family("trader_coverage_series", "Stored candle series of each exchange", ["exchange"],
                 (([c["exchange"]], c["series"]) for c in candles))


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
    yield family("trader_system_equity", "The book's equity on its newest day: paper, replay (the paper days replayed "
                 "on the closes stored now) or backtest", ["book"], (([b["book"]], b["equity"]) for b in books))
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


def broker_metrics(now, brokers, fails):
    # A real account's balance stays on the signed-in site, out of Prometheus; only its read age is exported.
    yield family("trader_broker_equity", "A broker paper account's equity at its last good read", ["broker"],
                 (([b["broker"]], b["equity"]) for b in brokers if b["paper"]))
    yield family("trader_broker_read_age_seconds", "Seconds since the last good read of a broker account", ["broker"],
                 (([b["broker"]], age(now, b["read_at"])) for b in brokers))
    yield family("trader_broker_failed_reads", "Failed reads of a broker account or source in the last 3h30m, 0 when it "
                 "also read well in that time", ["broker"], (([f["broker"]], f["failed"]) for f in fails))


def reconcile_metrics(rec):
    yield family("trader_reconcile_trades", "Paper trades against the drift backtest: matched, live_only or bt_only",
                 ["bot", "kind"], (([r["bot"], r["kind"]], r["n"]) for r in rec))
    matched = [r for r in rec if r["kind"] == "matched"]
    yield family("trader_shortfall", "Mean paper minus backtest gap per matched trade, as a ratio: price, fee or profit",
                 ["bot", "component"], (([r["bot"], c], r[c]) for r in matched for c in ("price", "fee", "profit")))
    yield family("trader_shortfall_delay_seconds", "Mean paper minus backtest entry time per matched trade", ["bot"],
                 (([r["bot"]], r["delay_s"]) for r in matched))


def serve(port: int | None = None) -> CollectorRegistry:
    registry = CollectorRegistry()
    registry.register(TraderCollector())
    start_http_server(port or int(os.environ.get("METRICS_PORT", "9100")), registry=registry)
    return registry

