import datetime as dt

import pytest
from prometheus_client import CollectorRegistry, generate_latest


def scrape(collector) -> dict[str, float]:
    registry = CollectorRegistry()
    registry.register(collector)
    out = {}
    for line in generate_latest(registry).decode().splitlines():
        if line and not line.startswith("#"):
            key, value = line.rsplit(" ", 1)
            out[key] = float(value)
    return out


def test_metrics_read_the_newest_state(conn):
    from lab.core import db
    from web.exporter import TraderCollector

    NOW = dt.datetime.now(dt.timezone.utc)  # at the test, not at import: the ages below are read against the clock

    conn.execute("INSERT INTO funding_rates (exchange, pair, ts, rate) VALUES ('okx', 'BTC/USDT:USDT', %s, 0.0001), "
                 "('kucoin', 'BTC/USDT:USDT', %s, 0.0001)", (NOW - dt.timedelta(hours=8), NOW - dt.timedelta(days=3)))
    conn.execute("INSERT INTO open_interest (exchange, pair, ts, value_usd) VALUES ('kucoin', 'BTC/USDT:USDT', %s, 1)",
                 (NOW - dt.timedelta(days=3),))
    m = scrape(TraderCollector(db.connect))
    assert m["trader_db_up"] == 1
    assert not [key for key in m if key.startswith(("trader_run_", "trader_repro_", "trader_bot", "trader_ingest", "trader_shortfall", "trader_candle", "trader_coverage"))]
    assert 28700 < m['trader_futures_age_seconds{exchange="okx",kind="funding"}'] < 28900
    assert 'trader_futures_age_seconds{exchange="okx",kind="open_interest"}' not in m
    assert not [k for k in m if k.startswith("trader_futures_age_seconds") and 'exchange="kucoin"' in k]  # no swap of the registry is on kucoin


def test_an_unreadable_database_reports_down():
    from web.exporter import TraderCollector

    def broken():
        raise OSError("no route to host")

    assert scrape(TraderCollector(broken)) == {"trader_db_up": 0.0}


def test_watch_metrics(conn):
    from lab.core import db
    from web.exporter import TraderCollector

    now = dt.datetime.now(dt.timezone.utc)  # not the module's NOW: the age check is relative to the scrape
    conn.execute("INSERT INTO watch (bot, checked_at, seen_at, state, capital, equity, day_open, breached_at) VALUES "
                 "('a', %s, %s, 'paused', 1000, 960, 1000, %s)", (now, now - dt.timedelta(minutes=6), now))
    conn.execute("INSERT INTO watch (bot, checked_at, seen_at, error) VALUES ('new', %s, %s, 'refused')", (now, now))
    conn.commit()
    m = scrape(TraderCollector(db.connect))
    assert m['trader_watch_day_loss_ratio{bot="a"}'] == 0.04
    assert m['trader_watch_breached{bot="a"}'] == 1 and m['trader_watch_breached{bot="new"}'] == 0
    assert m['trader_watch_running{bot="a"}'] == 0 and 'trader_watch_running{bot="new"}' not in m
    assert m['trader_watch_unseen_seconds{bot="a"}'] >= 360 and m["trader_watch_age_seconds"] < 60
    assert m['trader_watch_unseen_limit_seconds{bot="a"}'] == 300
    assert "trader_bankroll_breached" not in m  # no bankroll row yet: no money account was ever watched


def test_a_stopped_bankroll_is_exported(conn):
    from lab.core import db
    from web.exporter import TraderCollector

    conn.execute("INSERT INTO bankroll (checked_at, stage, cap, hard_stop, accounts, capital, equity, peak, breached_at, "
                 "reason) VALUES (now(), 'Stage 1', 500, 0.15, 1, 25, 20, 0, now(), 'day stop')")
    conn.commit()
    assert scrape(TraderCollector(db.connect))["trader_bankroll_breached"] == 1


def test_an_account_the_newest_pass_did_not_write_is_not_exported_and_a_down_one_is(conn):
    """A renamed account's old row is read by no pass, so it aged as unseen forever (TraderWatchBotBlind on the 2026-11-10
    renames, still firing five days later). The row stays, with its stop, for the kill switch."""
    from lab.core import db
    from web.exporter import TraderCollector

    now = dt.datetime.now(dt.timezone.utc)
    old = now - dt.timedelta(days=5)
    conn.execute("INSERT INTO watch (bot, checked_at, seen_at, stopped_at) VALUES ('old', %s, %s, %s)", (old, old, old))
    conn.execute("INSERT INTO watch (bot, checked_at, seen_at, error) VALUES ('down', %s, %s, 'refused'), "
                 "('up', %s, %s, NULL)", (now, now - dt.timedelta(minutes=6), now, now))
    conn.commit()
    m = scrape(TraderCollector(db.connect))
    assert not [k for k in m if 'bot="old"' in k]
    assert m['trader_watch_unseen_seconds{bot="down"}'] >= 360 and m['trader_watch_unseen_seconds{bot="up"}'] < 60
    assert conn.execute("SELECT stopped_at FROM watch WHERE bot = 'old'").fetchone()[0] == old


def test_a_paper_account_on_a_slow_venue_is_blind_only_past_its_venue_limit(conn):
    """odds_api is swept every 6 h, so its accounts are marked every 6 h: a 5-minute limit called them blind all day."""
    from lab.core import db
    from web.exporter import TraderCollector

    now = dt.datetime.now(dt.timezone.utc)
    conn.execute("INSERT INTO paper_accounts (account, family, venue, variant, params, capital, started_at) VALUES "
                 "('paper-tt', 'tt_totals', 'odds_api', 'v', '{}', 100, %s), ('paper-ls', 'longshot', 'kalshi', 'v', '{}', 100, %s)",
                 (now, now))
    conn.execute("INSERT INTO watch (bot, checked_at, seen_at) VALUES ('paper-tt', %s, %s), ('paper-ls', %s, %s)",
                 (now, now - dt.timedelta(hours=1), now, now))
    conn.commit()
    m = scrape(TraderCollector(db.connect))
    from lab.events import sweep_ages
    book, venues = sweep_ages()
    assert venues["odds_api"] > book  # the premise: odds_api is swept slower than the paper book age
    assert m['trader_watch_unseen_limit_seconds{bot="paper-tt"}'] == venues["odds_api"] * 60
    assert m['trader_watch_unseen_limit_seconds{bot="paper-ls"}'] == book * 60  # kalshi: the paper book age


def test_an_account_marked_by_a_5_minute_pass_is_not_blind_when_one_pass_ends_late(conn):
    """A kalshi account is marked once a */5 pass, so a 300 s limit was one pass with no slack: half the gaps
    run 300 to 412 s, and TraderWatchBotBlind fired for a dozen accounts every hour (2026-11-18). An account of no
    paper venue keeps [watcher] unseen_after_seconds."""
    from lab.core import db
    from web.exporter import TraderCollector

    now = dt.datetime.now(dt.timezone.utc)
    late = now - dt.timedelta(seconds=380)  # one pass that ended 80 s after the one before
    conn.execute("INSERT INTO paper_accounts (account, family, venue, variant, params, capital, started_at) VALUES "
                 "('paper-ls', 'longshot', 'kalshi', 'v', '{}', 100, %s)", (now,))
    conn.execute("INSERT INTO watch (bot, checked_at, seen_at) VALUES ('paper-ls', %s, %s), ('bot', %s, %s)",
                 (now, late, now, late))
    conn.commit()
    m = scrape(TraderCollector(db.connect))
    assert m['trader_watch_unseen_seconds{bot="paper-ls"}'] < m['trader_watch_unseen_limit_seconds{bot="paper-ls"}']
    assert m['trader_watch_unseen_limit_seconds{bot="bot"}'] == 300
    assert m['trader_watch_unseen_seconds{bot="bot"}'] > 300


def test_a_league_limit_under_the_watcher_default_keeps_the_default(conn, monkeypatch):
    from lab.core import db
    from web import exporter

    now = dt.datetime.now(dt.timezone.utc)
    monkeypatch.setattr(exporter, "sweep_ages", lambda: (2, {}))  # a 2-minute paper book age, under 300 s
    conn.execute("INSERT INTO paper_accounts (account, family, venue, variant, params, capital, started_at) VALUES "
                 "('paper-ls', 'longshot', 'kalshi', 'v', '{}', 100, %s)", (now,))
    conn.execute("INSERT INTO watch (bot, checked_at, seen_at) VALUES ('paper-ls', %s, %s)", (now, now))
    conn.commit()
    assert scrape(exporter.TraderCollector(db.connect))['trader_watch_unseen_limit_seconds{bot="paper-ls"}'] == 300


def test_market_metrics(conn):
    from lab.core import db
    from web.exporter import TraderCollector

    now = dt.datetime.now(dt.timezone.utc)
    conn.execute("INSERT INTO market_sweeps (venue, started_at, finished_at, seen, new_markets, changes, resolved, ok, error) VALUES "
                 "('kalshi', %s, %s, 179000, 0, 12000, 40, true, NULL), ('kalshi', %s, %s, 0, 0, 0, 0, false, 'boom'), "
                 "('kalshi', %s, %s, 0, 0, 0, 0, false, 'boom'), ('manifold', %s, %s, 26000, 0, 9, 0, true, NULL), "
                 "('predictit', %s, %s, 900, 0, 1, 0, true, NULL)",
                 (now - dt.timedelta(minutes=30), now - dt.timedelta(minutes=27), now - dt.timedelta(minutes=10),
                  now - dt.timedelta(minutes=10), now - dt.timedelta(minutes=5), now - dt.timedelta(minutes=5),
                  now - dt.timedelta(minutes=3), now - dt.timedelta(minutes=2), now - dt.timedelta(days=8),
                  now - dt.timedelta(days=8)))
    conn.execute("INSERT INTO venues (venue, title, kind) VALUES ('kalshi', 'Kalshi', 'exchange'), ('odds_api', 'Odds', 'sportsbook')")
    conn.execute("INSERT INTO markets (venue, market_id, title, market_type, status, first_seen, updated_at) VALUES "
                 "('kalshi', 'K', 't', 'binary', 'open', now(), now()), ('odds_api', 'g', 't', 'binary', 'open', now(), now())")
    conn.execute("INSERT INTO market_links (venue_a, market_id_a, outcome_a, venue_b, market_id_b, outcome_b, source, status) VALUES "
                 "('odds_api', 'g', 'A', 'kalshi', 'K', 'yes', 'rule:kalshi_game', 'confirmed'), "
                 "('odds_api', 'g', 'B', 'kalshi', 'K', 'no', 'llm:claude-haiku', 'proposed')")
    conn.execute("INSERT INTO paper_accounts (account, family, venue, variant, params, capital, started_at, equity, open_positions, marked_at) "
                 "VALUES ('paper-a', 'longshot', 'kalshi', 'v', '{}', 1000, %s, 900, 4, %s), "
                 "('paper-new', 'longshot', 'kalshi', 'w', '{}', 1000, %s, NULL, NULL, NULL), "
                 "('paper-gone', 'tt_totals', 'odds_api', 'v', '{}', 1000, %s, 1000, 0, %s)",
                 (now, now - dt.timedelta(minutes=5), now, now, now - dt.timedelta(days=1)))
    for mid, at in (("K1", now - dt.timedelta(hours=1)), ("K0", now - dt.timedelta(hours=25))):
        conn.execute("INSERT INTO paper_orders (account, market_id, side, stake, sent_at, quoted_at, contracts, price, "
                     "fee) VALUES ('paper-a', %s, 'no', 10, %s, %s, 0, NULL, 0)", (mid, at, at))
    conn.execute("INSERT INTO broker_balances (broker, read_at, paper, equity, error) VALUES ('alpaca_paper', %s, true, 100000, NULL), "
                 "('alpaca_paper', %s, true, NULL, 'HTTP 503'), ('robinhood_crypto', %s, false, 5000, NULL)",
                 (now - dt.timedelta(minutes=10), now, now - dt.timedelta(minutes=10)))
    m = scrape(TraderCollector(db.connect))
    assert 1600 < m['trader_markets_sweep_age_seconds{venue="kalshi"}'] < 1700
    assert m['trader_markets_sweep_ok{venue="kalshi"}'] == 0 and m['trader_markets_sweep_ok{venue="manifold"}'] == 1
    assert m['trader_markets_sweeps_failed_1h{venue="kalshi"}'] == 2 and m['trader_markets_sweeps_1h{venue="kalshi"}'] == 3
    assert m['trader_markets_sweep_seen{venue="kalshi"}'] == 179000 and m['trader_markets_sweep_changes{venue="kalshi"}'] == 12000
    assert m['trader_markets_sweep_duration_seconds{venue="kalshi"}'] == 180
    assert not any('venue="predictit"' in k for k in m if k.startswith("trader_markets_sweep"))  # no sweep in a week: the venue is not recorded any more
    assert m['trader_markets_links{source="rule",status="confirmed"}'] == 1
    assert m['trader_markets_links{source="llm",status="proposed"}'] == 1
    assert m['trader_paper_equity{account="paper-a"}'] == 900 and m['trader_paper_capital{account="paper-a"}'] == 1000
    assert m['trader_paper_open_positions{account="paper-a"}'] == 4
    assert 290 < m['trader_paper_marked_age_seconds{account="paper-a"}'] < 320
    assert 3590 < m['trader_paper_order_age_seconds{venue="kalshi"}'] < 3620  # K1, the newest, though unfilled
    assert m['trader_paper_order_age_seconds{venue="polymarket_us"}'] == float("inf")  # a paper venue that never sent one
    assert 'trader_paper_order_age_seconds{venue="odds_api"}' not in m  # not a paper venue: no series for the watch to read
    assert m['trader_paper_order_quiet_seconds{venue="kalshi"}'] == 24 * 3600
    assert m['trader_paper_order_quiet_seconds{venue="predictit"}'] == 168 * 3600  # weekly batches (ar-2791)
    assert not any('account="paper-new"' in k for k in m)  # never marked: no equity to alert on yet
    assert not any('account="paper-gone"' in k for k in m)  # its venue left [paper]: no pass marks it again
    assert m['trader_broker_equity{broker="alpaca_paper"}'] == 100000  # the good read, not the failed newer one
    assert 590 < m['trader_broker_read_age_seconds{broker="alpaca_paper"}'] < 620
    # a real account exports its read age, never its balance
    assert 'trader_broker_equity{broker="robinhood_crypto"}' not in m
    assert 590 < m['trader_broker_read_age_seconds{broker="robinhood_crypto"}'] < 620


def test_a_venue_whose_stored_results_collapse_falls_under_its_limit(conn):
    from lab.core import db
    from web.exporter import TraderCollector

    now = dt.datetime.now(dt.timezone.utc)
    half = dt.timedelta(hours=12)
    usual = {"polymarket": (40000, 300), "kalshi": (50000, 30000), "manifold": (40, 0)}  # a sweep: before, last 24 h
    rows = [(v, now - half - k * dt.timedelta(days=1), last if k == 0 else before, True)
            for v, (before, last) in usual.items() for k in range(29)]
    rows += [("polymarket", now - half, 90000, False)]  # a failed sweep stored nothing
    rows += [("polymarket_us", now - half - k * dt.timedelta(days=1), 5000, True) for k in range(4)]  # four days old
    rows += [("predictit", now - half - k * dt.timedelta(days=1), 5000, True) for k in range(2, 20)]  # not swept today
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO market_sweeps (venue, started_at, finished_at, seen, new_markets, changes, resolved, ok) "
                        "VALUES (%s, %s, now(), 0, 0, 0, %s, %s)", rows)
    m = scrape(TraderCollector(db.connect))
    day, low = 'trader_markets_results_1d{venue="%s"}', 'trader_markets_results_low_1d{venue="%s"}'
    assert m[day % "polymarket"] == 300 and m[low % "polymarket"] == pytest.approx(8000)  # the alert: day < low
    assert m[day % "kalshi"] == 30000 and m[low % "kalshi"] == pytest.approx(10000)
    assert m[day % "manifold"] == 0 and low % "manifold" not in m  # too few a day to judge
    assert low % "polymarket_us" not in m  # no usual day yet
    assert day % "predictit" not in m  # TraderMarketsRecorderStale's case, not this one


def test_a_collapse_stays_under_the_limit_for_three_weeks(conn):
    """The usual day is a high percentile, so a collapse does not become the new usual in a fortnight."""
    from lab.core import db
    from web.exporter import TraderCollector

    now = dt.datetime.now(dt.timezone.utc)
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO market_sweeps (venue, started_at, finished_at, seen, new_markets, changes, resolved, ok) "
                        "VALUES ('polymarket', %s, now(), 0, 0, 0, %s, true)",
                        [(now - dt.timedelta(days=k, hours=12), 300 if k < 20 else 40000) for k in range(29)])
    m = scrape(TraderCollector(db.connect))
    assert m['trader_markets_results_1d{venue="polymarket"}'] < m['trader_markets_results_low_1d{venue="polymarket"}']


def test_archive_metrics_cover_every_archived_venue(conn):
    from lab.core import db
    from web.exporter import TraderCollector

    conn.execute("INSERT INTO market_archive_runs (venue, started_at, due, archived, finished_at) VALUES "
                 "('kalshi', now() - interval '1 hour', 5, 3, now() - interval '1 day'), "
                 "('manifold', now() - interval '1 hour', 9, 0, NULL)")
    m = scrape(TraderCollector(db.connect))
    age, due = 'trader_markets_archive_age_seconds{venue="%s"}', 'trader_markets_archive_due{venue="%s"}'
    assert 86400 <= m[age % "kalshi"] < 86500 and m[due % "kalshi"] == 2
    assert m[age % "manifold"] == float("inf") and m[due % "manifold"] == 9  # started, never finished
    assert m[age % "polymarket"] == float("inf") and due % "polymarket" not in m  # no run has reached it
    assert age % "odds_api" not in m  # kept in Postgres, never archived


def test_a_broker_name_counts_its_failed_reads_only_while_it_has_no_good_one(conn):
    from lab.core import db
    from web.exporter import TraderCollector

    now = dt.datetime.now(dt.timezone.utc)
    h = dt.timedelta(hours=1)
    rows = [("tastytrade", now - k * h, "invalid_grant") for k in range(4)]  # a login that fails every hour, under the source's name
    rows += [("tastytrade", now - 720 * h, "HTTP 503")]  # a month ago: outside the window
    rows += [("kraken", now - k * h, None) for k in (1, 2, 3)] + [("kraken", now, "EGeneral")]  # one bad hour
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO broker_balances (broker, read_at, paper, error) VALUES (%s, %s, false, %s)", rows)
    m = scrape(TraderCollector(db.connect))
    assert m['trader_broker_failed_reads{broker="tastytrade"}'] == 4
    assert m['trader_broker_failed_reads{broker="kraken"}'] == 0
    assert 'trader_broker_read_age_seconds{broker="tastytrade"}' not in m  # never read well: only the count sees it


def test_decision_metrics(conn):
    """Decisions per action, the newest pass's funnel, and a fill after the first traced entry with no decision."""
    from lab.core import db
    from web.exporter import TraderCollector

    now = dt.datetime.now(dt.timezone.utc)
    conn.execute("INSERT INTO paper_accounts (account, family, venue, variant, params, capital, started_at) "
                 "VALUES ('paper-a', 'longshot', 'kalshi', 'v', '{}', 1000, %s)", (now,))
    for mid, at in (("OLD", now - dt.timedelta(hours=2)), ("A", now), ("B", now)):
        conn.execute("INSERT INTO paper_orders (account, market_id, side, stake, sent_at, quoted_at, contracts, price, "
                     "fee) VALUES ('paper-a', %s, 'no', 10, %s, %s, 10, 0.95, 0.04)", (mid, at, at))
    conn.execute("INSERT INTO decisions (league, account, venue, instrument, decided_at, action, rule, sizing, "
                 "fill_source, fill_id) VALUES "
                 "('event_contracts', 'paper-a', 'kalshi', 'A', %s, 'enter', 'r', '{\"contracts\": 10}', 'paper', 2), "
                 "('event_contracts', 'paper-a', 'kalshi', 'C', %s, 'near_miss', 'r', NULL, NULL, NULL)", (now, now))
    conn.execute("INSERT INTO decision_funnel (league, account, venue, pass_at, reason, n) VALUES "
                 "('event_contracts', 'paper-a', 'kalshi', %s, 'spread', 9), "
                 "('event_contracts', 'paper-a', 'kalshi', %s, 'spread', 4), "
                 "('event_contracts', 'paper-a', 'kalshi', %s, 'ordered', 2), "
                 "('event_contracts', 'paper-b', 'kalshi', %s, 'spread', 7)",
                 (now - dt.timedelta(minutes=5), now, now, now - dt.timedelta(minutes=5)))
    m = scrape(TraderCollector(db.connect))
    assert m['trader_decisions_total{account="paper-a",action="enter",league="event_contracts"}'] == 1
    assert m['trader_decisions_total{account="paper-a",action="near_miss",league="event_contracts"}'] == 1
    assert m['trader_decision_funnel{account="paper-a",check="spread",league="event_contracts"}'] == 4
    assert m['trader_decision_funnel{account="paper-a",check="ordered",league="event_contracts"}'] == 2
    # a second account's newest pass is found too, not only the first key
    assert m['trader_decision_funnel{account="paper-b",check="spread",league="event_contracts"}'] == 7
    # B has no decision; OLD was sent before the first traced entry, so it is not counted
    assert m['trader_fills_untraced{league="event_contracts"}'] == 1
    # a retired stock league order (venue alpaca, kept as history) is not an event-contract fill
    conn.execute("INSERT INTO paper_accounts (account, family, venue, variant, params, capital, started_at) VALUES "
                 "('stock-a', 'trend', 'alpaca', 'v', '{}', 1000, now())")
    conn.execute("INSERT INTO paper_orders (account, market_id, side, stake, sent_at, quoted_at, contracts, price, fee) "
                 "VALUES ('stock-a', 'SPY', 'long', 600, now(), now(), 1, 600, 0.12)")
    m = scrape(TraderCollector(db.connect))
    assert m['trader_fills_untraced{league="event_contracts"}'] == 1 and 'trader_fills_untraced{league="stocks"}' not in m


@pytest.mark.parametrize("venue,minutes", [("kalshi", 15), ("polymarket", 45), ("odds_api", 390)])
def test_recorder_freshness_uses_venue_config(venue, minutes):
    from web.exporter import market_metrics

    sweeps = [{"venue": venue, "last_ok": None}]
    metric = next(market_metrics(None, sweeps, [], []))
    assert metric.name == "trader_markets_sweep_stale_seconds"
    assert metric.samples[0].labels == {"venue": venue}
    assert metric.samples[0].value == minutes * 60


def test_recorder_freshness_changes_with_config_and_only_reports_active_venues(tmp_path, monkeypatch):
    from lab import events
    from web.exporter import market_metrics

    cfg = tmp_path / "markets.toml"
    cfg.write_text('[paper]\nmax_book_age_min = 23\n[venues.odds_api]\nstale_after_min = 401\n[venues.retired]\n')
    monkeypatch.setattr(events, "CONFIG", cfg)
    sweeps = [{"venue": v, "last_ok": None} for v in ("odds_api", "kalshi")]
    metric = next(market_metrics(None, sweeps, [], []))
    assert [(s.labels["venue"], s.value) for s in metric.samples] == [("odds_api", 401 * 60), ("kalshi", 23 * 60)]
    assert not next(market_metrics(None, [], [], [])).samples


def test_a_venue_quiet_limit_falls_back_to_the_paper_default_and_covers_only_paper_venues(tmp_path, monkeypatch):
    from lab import events
    from web.exporter import paper_metrics

    cfg = tmp_path / "markets.toml"
    cfg.write_text('[paper]\nvenues = ["kalshi", "predictit"]\nquiet_after_h = 24\n'
                   '[venues.kalshi]\n[venues.predictit]\nquiet_after_h = 168\n[venues.odds_api]\nquiet_after_h = 1\n')
    monkeypatch.setattr(events, "CONFIG", cfg)
    now = dt.datetime(2026, 11, 21, 17, tzinfo=dt.timezone.utc)
    orders = {"predictit": now - dt.timedelta(hours=26), "odds_api": now - dt.timedelta(days=9)}
    age, quiet = list(paper_metrics(now, [], orders))[:2]
    assert {s.labels["venue"]: s.value for s in age.samples} == {"kalshi": float("inf"), "predictit": 26 * 3600}
    assert {s.labels["venue"]: s.value for s in quiet.samples} == {"kalshi": 24 * 3600, "predictit": 168 * 3600}


def test_decision_queries_read_the_action_index_not_the_table(conn):
    """ar-8708: DECISIONS and UNTRACED's first-entry lookup run on every scrape; a seq scan of decisions read 1.15 GB
    each time. With seq scans priced out, both must plan as index-only scans of decisions_action."""
    from web.exporter import DECISIONS, UNTRACED

    conn.execute("SET enable_seqscan = off")
    try:
        for sql in (DECISIONS, UNTRACED):
            plan = "\n".join(r[0] for r in conn.execute("EXPLAIN " + sql).fetchall())
            assert "Index Only Scan using decisions_action on decisions" in plan, plan
    finally:
        conn.execute("RESET enable_seqscan")


def vacuum(conn, table: str) -> None:
    """VACUUM ANALYZE that always sets the visibility map. An autovacuum worker's open snapshot would leave pages unmarked
    and send the planner back to a seq scan, so the test server runs with autovacuum off."""
    on = conn.execute("SHOW autovacuum").fetchone()[0]
    assert on == "off", "start the test Postgres with POSTGRES_INITDB_ARGS='-c autovacuum=off' (README, Run locally)"
    conn.execute(f"VACUUM ANALYZE {table}")


def test_decision_queries_choose_the_indexes_once_the_table_is_vacuumed(conn):
    """ar-11190: an empty visibility map sent both queries back to seq scans of a 1.6 GB table on every scrape. The
    planner is left free here: it must pick index-only scans by itself, and autovacuum must keep the map set."""
    from web.exporter import DECISIONS, UNTRACED

    conn.execute("INSERT INTO decisions (league, account, venue, instrument, decided_at, action, rule, inputs, "
                 "fill_source, fill_id) SELECT 'event_contracts', 'a' || n % 40, 'kalshi', 'm' || n, "
                 "now() - n * interval '1 minute', 'enter', 'r', "
                 "(SELECT jsonb_agg(md5((n * i)::text)) FROM generate_series(1, 30) i), 'paper', n "
                 "FROM generate_series(1, 20000) n")
    vacuum(conn, "decisions")
    for sql in (DECISIONS, UNTRACED):
        plan = "\n".join(r[0] for r in conn.execute("EXPLAIN " + sql).fetchall())
        assert "Seq Scan on decisions" not in plan, plan
        assert "Index Only Scan using decisions_action on decisions" in plan, plan
    options = conn.execute("SELECT reloptions FROM pg_class WHERE oid = 'decisions'::regclass").fetchone()[0]
    assert "autovacuum_vacuum_insert_scale_factor=0.02" in (options or []), options


def test_untraced_reads_only_the_decisions_whose_order_filled(conn):
    """tr-733: an order that fills nothing gets a decision too, and UNTRACED read all of them on every scrape to check
    the few that filled. The count is the one the unnarrowed anti-join gives, from the small index alone."""
    from lab.core.decisions import decide
    from lab.stages import paper
    from web.exporter import UNTRACED

    every_decision = """
    SELECT 'event_contracts', count(*) FROM paper_orders o JOIN paper_accounts a USING (account)
    WHERE o.contracts > 0 AND a.venue <> 'alpaca'
      AND o.sent_at >= (SELECT min(decided_at) FROM decisions WHERE league = 'event_contracts' AND action = 'enter')
      AND NOT EXISTS (SELECT 1 FROM decisions d WHERE d.fill_source = 'paper' AND d.fill_id = o.id)"""
    now = dt.datetime.now(dt.timezone.utc)
    conn.execute("INSERT INTO paper_accounts (account, family, venue, variant, params, capital, started_at) VALUES "
                 "('a', 'longshot', 'kalshi', 'v', '{}', 1000, now()), ('stock', 'trend', 'alpaca', 'v', '{}', 1000, now())")

    def order(account: str, market: str, n: int, at: dt.datetime, traced: bool) -> None:
        stored = paper.enter(conn, account, market, "no", 10, None, at, at, 0.4, 0.5, n, 0.5 if n else None, 0.0)
        if traced:
            decide(conn, "event_contracts", account, "kalshi", market, at, "enter", "r", [], [],
                   {"contracts": n, "price": 0.5 if n else None}, ("paper", stored))

    assert conn.execute(UNTRACED).fetchall() == conn.execute(every_decision).fetchall() == [("event_contracts", 0)]
    order("a", "before the first trace", 10, now - dt.timedelta(hours=2), False)
    order("a", "traced fill", 10, now - dt.timedelta(hours=1), True)
    order("a", "traced, nothing filled", 0, now, True)
    order("a", "untraced, nothing filled", 0, now, False)
    order("stock", "SPY", 1, now, False)
    assert conn.execute(UNTRACED).fetchall() == conn.execute(every_decision).fetchall() == [("event_contracts", 0)]
    for market in ("untraced 1", "untraced 2"):
        order("a", market, 10, now, False)
    assert conn.execute(UNTRACED).fetchall() == conn.execute(every_decision).fetchall() == [("event_contracts", 2)]

    # production's shape: one order in twelve fills, each with its decision
    conn.execute("WITH o AS (INSERT INTO paper_orders (account, market_id, side, stake, sent_at, quoted_at, contracts, "
                 "price, fee) SELECT 'a', 'm' || n, 'no', 10, now(), now(), CASE WHEN n % 12 = 0 THEN 10 ELSE 0 END, 0.5, 0 "
                 "FROM generate_series(1, 24000) n RETURNING id, market_id, contracts) "
                 "INSERT INTO decisions (league, account, venue, instrument, decided_at, action, rule, sizing, fill_source, "
                 "fill_id) SELECT 'event_contracts', 'a', 'kalshi', market_id, now(), 'enter', 'r', "
                 "jsonb_build_object('contracts', contracts), 'paper', id FROM o")
    for table in ("decisions", "paper_orders", "paper_accounts"):
        vacuum(conn, table)
    assert conn.execute(UNTRACED).fetchall() == conn.execute(every_decision).fetchall() == [("event_contracts", 2)]
    plan = "\n".join(r[0] for r in conn.execute("EXPLAIN " + UNTRACED).fetchall())
    assert "Index Only Scan using decisions_filled on decisions" in plan, plan
    assert "decisions_fill " not in plan and "Seq Scan on decisions" not in plan, plan


def test_account_reads_of_the_paper_ledger_do_not_scan_it(conn):
    """tr-667: 063 dropped the only index over all of an account's orders, so each account's cash in a paper pass, and
    the newest order per venue on every scrape, read the whole table. The planner is left free; Postgres's own count of
    the transaction's seq scans is the check, so the callers run as they are."""
    from lab.stages import paper
    from web.exporter import PAPER_ORDERS

    conn.execute("INSERT INTO paper_accounts (account, family, venue, variant, params, capital, started_at) "
                 "SELECT 'a' || n, 'longshot', 'kalshi', 'v' || n, '{}', 1000, now() FROM generate_series(0, 399) n")
    conn.execute("INSERT INTO paper_accounts (account, family, venue, variant, params, capital, started_at) "
                 "VALUES ('idle', 'longshot', 'manifold', 'v', '{}', 1000, now())")
    conn.execute("INSERT INTO paper_orders (account, market_id, side, stake, sent_at, quoted_at, contracts, price, fee, "
                 "settled_at, profit) SELECT 'a' || n % 400, 'm' || n, 'no', 10, now() - n * interval '1 minute', now(), "
                 "10, 0.5, 0, now(), 1 FROM generate_series(1, 40000) n")
    vacuum(conn, "paper_accounts")
    vacuum(conn, "paper_orders")
    newest = conn.execute("SELECT max(sent_at) FROM paper_orders").fetchone()[0]

    def scans() -> int:
        return conn.execute("SELECT seq_scan FROM pg_stat_xact_user_tables WHERE relname = 'paper_orders'").fetchone()[0]

    with conn.transaction():
        before = scans()  # not 0: the fixture's TRUNCATE rebuilt each index with a scan
        assert paper.cash(conn, "a7", 1000) == 1100  # 100 settled orders, 1 profit each
        assert scans() == before
        # an account with no order gives its venue no row, as before
        assert conn.execute(PAPER_ORDERS).fetchall() == [("kalshi", newest)]
        assert scans() == before
    with conn.transaction(force_rollback=True):  # without the index the same read scans, so the count sees the fault
        conn.execute("DROP INDEX paper_orders_account_sent_at")
        before = scans()
        paper.cash(conn, "a7", 1000)
        assert scans() == before + 1


def test_system_metrics(conn):
    from lab.core import db
    from lab.core.config import load_config
    from lab.money.watcher import BOOK_ROW
    from web.exporter import TraderCollector

    now = dt.datetime.now(dt.timezone.utc)
    day = now.date() - dt.timedelta(days=1)
    daily = ("INSERT INTO system_daily (book, run, day, equity, pnl, cost, funding, gross, idm, scale) VALUES "
             "('main', %s, %s, %s, %s, 0, 0, 0, 1, 1)")
    for book, first, newest in (("paper", 10_000.0, 10_200.0), ("replay", 10_000.0, 10_100.0)):
        conn.execute(daily, (book, day - dt.timedelta(days=1), first, 0.0))
        conn.execute(daily, (book, day, newest, newest - first))
    conn.execute(daily, ("backtest", dt.date(2026, 4, 30), 15_000.0, 10.0))
    conn.execute("INSERT INTO instrument_prices (instrument, day, close, final_at) VALUES ('BTC', %s, 1, %s), "
                 "('BTC', %s, 1, %s), ('SPY', %s, 1, %s)",
                 (day - dt.timedelta(days=1), now - dt.timedelta(days=2), day, now - dt.timedelta(hours=6),
                  day, now - dt.timedelta(hours=10)))
    conn.execute("INSERT INTO watch (bot, checked_at, seen_at, capital, equity, day_open) VALUES "
                 "(%s, %s, %s, 10000, 10200, 10200)", (BOOK_ROW, now, now - dt.timedelta(hours=20)))
    m = scrape(TraderCollector(db.connect))
    cfg = load_config()["watcher"]
    assert m['trader_system_equity{book="main",run="paper"}'] == 10_200
    assert m['trader_system_equity{book="main",run="backtest"}'] == 15_000
    assert m["trader_system_drift_ratio"] == pytest.approx(100 / 10_000)
    assert m["trader_system_drift_limit_ratio"] == cfg["book_drift"]
    assert m["trader_system_capital"] == 10_000
    assert m["trader_system_drawdown_limit_ratio"] == load_config()["book"]["hard_stop"]
    assert 6 * 3600 - 60 < m['trader_system_price_age_seconds{instrument="BTC"}'] < 6 * 3600 + 60
    assert 'trader_system_price_age_seconds{instrument="ETH"}' not in m   # never stored: no age
    assert m['trader_system_price_stale_seconds{instrument="BTC"}'] == cfg["price_stale_hours"]["crypto"] * 3600
    assert m['trader_system_price_stale_seconds{instrument="SPY"}'] == cfg["price_stale_hours"]["etf"] * 3600
    assert m[f'trader_watch_unseen_limit_seconds{{bot="{BOOK_ROW}"}}'] == cfg["book_late_seconds"]


def test_a_book_with_no_replay_day_reports_no_drift(conn):
    from lab.core import db
    from web.exporter import TraderCollector

    conn.execute("INSERT INTO system_daily (book, run, day, equity, pnl, cost, funding, gross, idm, scale) VALUES "
                 "('main', 'paper', '2027-01-02', 10000, 0, 0, 0, 0, 1, 1)")
    m = scrape(TraderCollector(db.connect))
    assert "trader_system_drift_ratio" not in m and m['trader_system_equity{book="main",run="paper"}'] == 10_000
    assert m["trader_system_capital"] == 10_000  # the drawdown alert reads it before any replay


def test_system_order_metrics(conn):
    """One filled order, one refused: the failure count, the shares apart and the price apart, read from the views."""
    from lab.core import db
    from web.exporter import TraderCollector

    day, now = dt.date(2027, 1, 7), dt.datetime.now(dt.timezone.utc)
    m = scrape(TraderCollector(db.connect))
    assert not any(k.startswith("trader_system_order_failures{") for k in m)   # no order yet: no series
    order = ("INSERT INTO system_orders (book, day, instrument, client_id, qty, status, done, sent_at, checked_at, filled_qty, "
             "price, filled_at) VALUES ('alpaca_paper', %s, %s, %s, 3, %s, true, %s, %s, %s, %s, %s)")
    conn.execute(order, (day, "SPY", "a", "filled", now, now, 3, 100.1, now))
    assert scrape(TraderCollector(db.connect))['trader_system_order_failures{book="alpaca_paper"}'] == 0
    conn.execute(order, (day, "TLT", "b", "refused", now, now, 0, None, None))
    conn.execute("INSERT INTO system_fills (book, run, day, instrument, qty, price, cost, filled_at) "
                 "VALUES ('alpaca_paper', 'paper', %s, 'SPY', 3, 100, 0, %s)", (day, now))
    for n, held, broker_held in (("SPY", 3, 3), ("TLT", 3, 0)):
        conn.execute("INSERT INTO system_positions (book, run, day, instrument, weight, target, held, trade, action, reason) "
                     "VALUES ('alpaca_paper', 'paper', %s, %s, 1, 3, %s, 0, 'hold', '')", (day, n, held))
        conn.execute("INSERT INTO system_broker_held VALUES ('alpaca_paper', %s, %s, %s)", (day, n, broker_held))
    m = scrape(TraderCollector(db.connect))
    assert m['trader_system_order_failures{book="alpaca_paper"}'] == 1
    assert m['trader_system_held_gap_shares{book="alpaca_paper",instrument="SPY"}'] == 0
    assert m['trader_system_held_gap_shares{book="alpaca_paper",instrument="TLT"}'] == -3
    assert m['trader_system_fill_gap_bps{book="alpaca_paper",instrument="SPY"}'] == pytest.approx(10)
