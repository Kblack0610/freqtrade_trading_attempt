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
from lab.futures import paper as futures
from lab.stocks import paper as stocks
from lab.core.db import connect
from lab.events import paper_venues, quiet_limits, sweep_ages
from lab.crypto.suggest import load_config

RUN_KINDS = ("analysis", "walkforward", "reproduce", "calibration")

BOTS = """
SELECT DISTINCT ON (s.bot) s.bot, b.cohort, s.ts, s.dry_run, s.error, s.open_trades, s.closed_trades,
       s.profit_all_pct, s.balance_total
FROM bot_snapshots s JOIN bots b ON b.name = s.bot ORDER BY s.bot, s.ts DESC
"""
# Every row one watcher pass writes, read or failed, gets that pass's checked_at. A row the newest pass did not write
# is a bot gone from the roster or an account gone from its league: no pass reads it again, so it would age as blind
# forever (the agg bots renamed 2026-11-10). It stays in the table with its breach and stop state; only the
# per-bot series skip it, and a dead watcher still ages every row of its last pass.
WATCH = ("SELECT w.bot, w.checked_at, w.seen_at, w.state, w.capital, w.equity, w.day_open, w.breached_at, p.venue, "
         "p.venue = 'alpaca' AS stock, w.checked_at = max(w.checked_at) OVER () AS current "
         "FROM watch w LEFT JOIN paper_accounts p ON p.account = w.bot")
RUNS = """
SELECT k AS kind,
       (SELECT max(started_at) FROM runs WHERE kind = k) AS started_at,
       (SELECT max(finished_at) FROM runs WHERE kind = k) AS finished_at,
       (SELECT ok FROM runs WHERE kind = k AND finished_at IS NOT NULL ORDER BY finished_at DESC LIMIT 1) AS ok,
       (SELECT max(finished_at) FROM runs WHERE kind = k AND ok) AS last_ok_at
FROM unnest(%s::text[]) AS k
"""
CANDLES = """
SELECT exchange, max(last_ts) AS newest, max(updated_at) AS updated, count(*) AS series
FROM data_coverage GROUP BY exchange
"""
FUTURES = """
SELECT 'funding' AS kind, exchange, max(ts) AS newest FROM funding_rates GROUP BY exchange
UNION ALL SELECT 'open_interest', exchange, max(ts) FROM open_interest GROUP BY exchange
"""
# lab/crypto/reproduce.py: the newest finished reproduce run's counts.
REPRO = ("SELECT (raw->>'checked')::int AS checked, (raw->>'mismatch')::int AS mismatch FROM runs "
         "WHERE kind = 'reproduce' AND finished_at IS NOT NULL ORDER BY finished_at DESC LIMIT 1")
SUGGESTIONS = "SELECT kind, count(*) AS n FROM suggestions GROUP BY kind"
CLIMATE = "SELECT cell, kind, count(*) FILTER (WHERE lo > 0) AS n FROM climate_scorecard WHERE kind <> 'benchmark' GROUP BY 1, 2"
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
# lab/crypto/calibration.py: each gate's pass rate on the synthetic nulls (edge 0) and planted edges.
CALIBRATION = "SELECT gate, edge, oos_months, rate FROM calibration"
LINKS = "SELECT split_part(source, ':', 1) AS source, status, count(*) AS n FROM market_links GROUP BY 1, 2"
# lab/crypto/markouts.py and metrics.reconcile: per bot, the mean markout against its random-entry null, and the shortfall.
MARKOUTS = ("SELECT bot, horizon_min, count(net) AS n, avg(net) AS net, avg(null_net) AS null_net, avg(fill_slip) AS slip "
            "FROM markouts GROUP BY 1, 2")
RECONCILE = ("SELECT bot, kind, count(*) AS n, avg(delay_s) AS delay_s, avg(price_gap) AS price, avg(fee_gap) AS fee, "
             "avg(profit_gap) AS profit FROM reconcile GROUP BY 1, 2")
# Each venue's newest paper order, filled or not: a venue in [paper] venues past its quiet_after_h while its recorder is
# fresh is a league that stopped placing orders (0 from 2026-11-15 to 11-17 with every job green; tr-327).
PAPER_ORDERS = ("SELECT a.venue, max(o.sent_at) AS newest FROM paper_orders o JOIN paper_accounts a USING (account) "
                "GROUP BY 1")
# Only [paper] venues' accounts, as PAPER_ORDERS: a venue taken out of [paper] has no pass to mark its accounts again.
PAPER = ("SELECT account, capital, equity, open_positions, marked_at FROM paper_accounts "
         "WHERE marked_at IS NOT NULL AND venue = ANY(%s)")
# The decision record (lab/core/decisions.py, migration 055): decisions per action, each account's newest pass
# through the funnel, and the fills since a league's first traced entry that have no decision (a bot trade counts
# once an entry order filled; lab/crypto/ingest.py writes crypto decisions).
DECISIONS = "SELECT league, account, action, count(*) AS n FROM decisions GROUP BY 1, 2, 3"
FUNNEL = """
SELECT f.league, f.account, f.reason, f.n FROM decision_funnel f
JOIN (SELECT league, account, max(pass_at) AS pass_at FROM decision_funnel GROUP BY 1, 2) l USING (league, account, pass_at)
"""
UNTRACED = """
SELECT 'event_contracts' AS league, count(*) AS n FROM paper_orders o JOIN paper_accounts a USING (account)
WHERE o.contracts > 0 AND a.venue <> 'alpaca'
  AND o.sent_at >= (SELECT min(decided_at) FROM decisions WHERE league = 'event_contracts' AND action = 'enter')
  AND NOT EXISTS (SELECT 1 FROM decisions d WHERE d.fill_source = 'paper' AND d.fill_id = o.id)
UNION ALL
SELECT 'crypto', count(*) FROM bot_trades t
WHERE (t.raw->>'nr_of_successful_entries')::int > 0
  AND t.open_date >= (SELECT min(decided_at) FROM decisions WHERE league = 'crypto')
  AND NOT EXISTS (SELECT 1 FROM decisions d WHERE d.fill_source = 'freqtrade' AND d.account = t.bot
                  AND d.fill_id = t.trade_id AND d.decided_at = t.open_date)
UNION ALL
SELECT 'stocks', count(*) FROM paper_orders p JOIN paper_accounts a USING (account) WHERE a.venue = 'alpaca'
  AND NOT EXISTS (SELECT 1 FROM decisions d WHERE d.fill_source = 'paper' AND d.fill_id = p.id)
"""
# lab/crypto/shadow.py: accounts per cohort and state, and the newest day marked (a day's mark lands after it ends).
SHADOW = "SELECT cohort, state, count(*) AS n FROM shadow_accounts GROUP BY 1, 2"
SHADOW_MARKED = "SELECT max(day) + 1 AS newest FROM shadow_marks"
BROKERS = "SELECT DISTINCT ON (broker) broker, paper, equity, read_at FROM broker_balances WHERE error IS NULL ORDER BY broker, read_at DESC"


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
                bots = cur.execute(BOTS).fetchall()
                watch = cur.execute(WATCH).fetchall()
                bank = cur.execute("SELECT breached_at FROM bankroll").fetchall()
                runs = cur.execute(RUNS, (list(RUN_KINDS),)).fetchall()
                repro = cur.execute(REPRO).fetchall()
                candles = cur.execute(CANDLES).fetchall()
                futures = cur.execute(FUTURES).fetchall()
                suggestions = cur.execute(SUGGESTIONS).fetchall()
                climate = cur.execute(CLIMATE).fetchall()
                sweeps = cur.execute(SWEEPS).fetchall()
                last_sweep = cur.execute(LAST_SWEEP).fetchall()
                links = cur.execute(LINKS).fetchall()
                paper = cur.execute(PAPER, (paper_venues(),)).fetchall()
                orders = {r["venue"]: r["newest"] for r in cur.execute(PAPER_ORDERS).fetchall()}
                decisions = cur.execute(DECISIONS).fetchall()
                funnel = cur.execute(FUNNEL).fetchall()
                untraced = cur.execute(UNTRACED).fetchall()
                shadow = cur.execute(SHADOW).fetchall()
                shadow_marked = cur.execute(SHADOW_MARKED).fetchone()["newest"]
                brokers = cur.execute(BROKERS).fetchall()
                marks = cur.execute(MARKOUTS).fetchall()
                rec = cur.execute(RECONCILE).fetchall()
                calibration = cur.execute(CALIBRATION).fetchall()
                newest = {r["input"]: r["newest"] for r in cur.execute(inputs.NEWEST).fetchall()}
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
        yield from suggestion_metrics(suggestions)
        yield family("trader_climate_passing", "Strategies or mixtures whose out-of-sample interval in the market climate "
                     "clears zero at its low end", ["regime", "kind"], (([c["cell"], c["kind"]], c["n"]) for c in climate))
        yield from market_metrics(now, sweeps, last_sweep, links)
        yield from paper_metrics(now, paper, orders)
        yield from decision_metrics(decisions, funnel, untraced)
        yield from shadow_metrics(now, shadow, shadow_marked)
        yield from broker_metrics(now, brokers)
        yield from markout_metrics(marks, rec)
        yield from calibration_metrics(calibration)
        yield from input_metrics(now, newest)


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
    quote = stocks.load_config()["paper"]["max_quote_age_min"]

    def limit(w):
        # A paper or stock account is read only when its league's pass marks it, once a 5-min CronJob at the
        # fastest, so `unseen` (five watcher cadences) would be one pass with no slack: it gets its league's own
        # freshness limit, past which that league takes no entries either.
        if w["stock"]:
            return max(unseen, quote * 60)
        if w["venue"] == futures.VENUE:
            return max(unseen, futures.load_config()["paper"]["max_mark_age_h"] * 3600)
        if w["venue"]:
            return max(unseen, venues.get(w["venue"], book) * 60)
        return unseen

    yield family("trader_watch_unseen_limit_seconds", "Seconds unread past which the bot is blind: [watcher] "
                 "unseen_after_seconds, or for a paper or stock account its league's freshness limit", ["bot"],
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


def calibration_metrics(rows):
    yield family("trader_calibration_fpr", "Share of synthetic null strategies (no edge) a gate passed; gate stack: all "
                 "research gates together", ["gate", "oos_months"],
                 (([r["gate"], str(r["oos_months"])], r["rate"]) for r in rows if r["edge"] == 0))
    yield family("trader_calibration_power", "Share of synthetic strategies with a planted edge (correlation with the "
                 "next hour's return) a gate passed", ["gate", "edge", "oos_months"],
                 (([r["gate"], f"{r['edge']:g}", str(r["oos_months"])], r["rate"]) for r in rows if r["edge"] > 0))


def candle_metrics(now, candles):
    yield family("trader_candle_age_seconds", "Seconds since the newest stored candle of each exchange",
                 ["exchange"], (([c["exchange"]], age(now, c["newest"])) for c in candles))
    yield family("trader_coverage_age_seconds", "Seconds since backfill last recorded coverage for each exchange",
                 ["exchange"], (([c["exchange"]], age(now, c["updated"])) for c in candles))
    yield family("trader_coverage_series", "Stored candle series of each exchange", ["exchange"],
                 (([c["exchange"]], c["series"]) for c in candles))


def suggestion_metrics(suggestions):
    yield family("trader_suggestions", "Open suggestions of each kind", ["kind"],
                 (([s["kind"]], s["n"]) for s in suggestions))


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


def shadow_metrics(now, shadow, newest):
    yield family("trader_shadow_accounts", "Shadow paper accounts by cohort (short, long) and state (trial, winning, "
                 "retired)", ["cohort", "state"], (([r["cohort"], r["state"]], r["n"]) for r in shadow))
    end = None if newest is None else dt.datetime.combine(newest, dt.time(), dt.timezone.utc)
    yield family("trader_shadow_marked_age_seconds", "Seconds since the end of the newest day any shadow account was "
                 "marked", [], [([], age(now, end))])


def broker_metrics(now, brokers):
    # A real account's balance stays on the signed-in site, out of Prometheus; only its read age is exported.
    yield family("trader_broker_equity", "A broker paper account's equity at its last good read", ["broker"],
                 (([b["broker"]], b["equity"]) for b in brokers if b["paper"]))
    yield family("trader_broker_read_age_seconds", "Seconds since the last good read of a broker account", ["broker"],
                 (([b["broker"]], age(now, b["read_at"])) for b in brokers))


def markout_metrics(marks, rec):
    yield family("trader_markout_entries", "Paper entries marked at the horizon, with a net figure", ["bot", "horizon"],
                 (([m["bot"], f"{m['horizon_min']}m"], m["n"]) for m in marks))
    yield family("trader_markout_net", "Mean markout at the horizon: the move after the fill, BTC beta hedged, net of the "
                 "round-trip fee", ["bot", "horizon"], (([m["bot"], f"{m['horizon_min']}m"], m["net"]) for m in marks))
    yield family("trader_markout_null", "Mean markout of random entries on the same pairs and sides; near minus the fee",
                 ["bot", "horizon"], (([m["bot"], f"{m['horizon_min']}m"], m["null_net"]) for m in marks))
    yield family("trader_markout_fill_slip", "Mean fill over the entry candle's open, positive when worse", ["bot"],
                 (([bot], slip) for bot, slip in {m["bot"]: m["slip"] for m in marks}.items()))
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

