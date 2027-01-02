import datetime as dt
import json
import re
import pathlib
import urllib.parse

import pytest
from psycopg.types.json import Jsonb

from lab.core import config as core_config

NOW = dt.datetime.now(dt.timezone.utc)  # reset per test by fresh_now
ENV = {"TRADER_WEB_BASE_URL": "http://testserver", "FORGEJO_URL": "https://git.example", "OAUTH_CLIENT_ID": "cid",
       "OAUTH_CLIENT_SECRET": "csecret", "SESSION_KEY": "k" * 32, "ALLOWED_USERS": "alice"}


@pytest.fixture(autouse=True)
def fresh_now():
    """Re-read NOW per test: the pages render "3m ago" against the real clock, so an import-time NOW drifts on a slow run."""
    global NOW
    NOW = dt.datetime.now(dt.timezone.utc)


@pytest.fixture
def site(monkeypatch):
    from fastapi.testclient import TestClient

    from web import app as app_mod, auth

    monkeypatch.setattr(app_mod, "cfg", auth.Config(ENV))
    monkeypatch.setattr(app_mod, "CACHE_TTL", 0.0)  # tests write between requests; test_cache turns it back on
    app_mod._cache.clear()
    return app_mod, TestClient(app_mod.app, follow_redirects=False)


@pytest.fixture
def signed_in(site):
    app_mod, client = site
    client.cookies.set(app_mod.auth.COOKIE, app_mod.auth.make_session(app_mod.cfg, "alice"))
    return app_mod, client


def seed(c):
    c.execute("INSERT INTO runs (kind, name, raw, started_at, finished_at, ok) VALUES ('analysis', '2026-11-04 03:00:00', "
              "%s, now() - interval '1 hour', now(), true)",
              (json.dumps({"strategies": 3, "chunks_run": 4, "chunks_cached": 10, "chunks_failed": 1, "bias_run": 2,
                           "skipped": ["Scalp on binanceus: no 1m candles"] + [f"S{i} on okx: 5m not fully backfilled" for i in range(4)]}),))
    c.execute("INSERT INTO strategies (name, file, file_hash, timeframe, load_error) VALUES "
              "('Strategy001', 'strategies/Strategy001.py', 'h1', '5m', NULL), "
              "('Planted', 'strategies/Planted.py', 'h2', '5m', NULL), "
              "('Broken', 'strategies/Broken.py', 'h3', NULL, 'failed to import')")
    c.execute("INSERT INTO backtest_chunks (strategy, exchange, chunk_start, chunk_end, cache_key, ok, trades, "
              "start_balance, final_balance, max_drawdown, run_id) VALUES "
              "('Strategy001', 'binanceus', '2026-01-01', '2026-11-04', 'k', true, 1, 1000, 1032, 0.04, 1)")
    c.execute("INSERT INTO backtest_chunks (strategy, exchange, chunk_start, chunk_end, cache_key, ok, attempts, error, "
              "run_id) VALUES ('Strategy001', 'binanceus', '2025-01-01', '2026-01-01', 'k', false, 2, 'exit 2: boom', 1)")
    c.execute("INSERT INTO backtest_trades (chunk_id, pair, open_date, close_date, profit_ratio, profit_abs, exit_reason) "
              "VALUES (1, 'ETH/USD', '2026-03-01 10:00+00', '2026-03-01 18:00+00', 0.032, 32, 'roi')")
    for day, ret in (("2026-03-01", 0.032), ("2026-03-02", -0.01), ("2026-03-03", 0.005)):
        c.execute("INSERT INTO strategy_daily VALUES ('Strategy001', 'binanceus', %s, %s, 0, 1)", (day, ret))
        c.execute("INSERT INTO regimes VALUES (%s, 80000, 'up', 0.5, 'mid')", (day,))
    for name, trades, sharpe_lo in (("Strategy001", 40, 0.4), ("Planted", 90, 3.0)):
        c.execute("INSERT INTO strategy_windows (strategy, exchange, win, days, start_day, trades, total_return, sharpe, "
                  "sharpe_lo, sharpe_hi, dsr, trials, trials_raw, trades_needed, max_drawdown, expectancy, gross_expectancy, "
                  "gross_expectancy_lo, fee_per_trade, capital_exposure, hold_excess, hold_excess_lo, hold_excess_hi, worst_open) "
                  "VALUES (%s, 'binanceus', '365d', 365, '2025-11-04', %s, 0.032, 1.1, %s, 1.8, 0.62, 1.7, 2, 4321, 0.04, "
                  "0.012, 0.0145, 0.004, 0.0025, 0.2, 0.123, -0.05, 0.3, -0.271)",
                  (name, trades, sharpe_lo))
    c.execute("INSERT INTO overfit (exchange, win, strategies, days, blocks, splits, pbo) "
              "VALUES ('binanceus', '365d', 2, 365, 16, 12870, 0.64)")
    c.execute("INSERT INTO estimates VALUES ('Strategy001', 'binanceus', 90, -0.05, 0.021, 0.09, 0.31, 0.06, 5000, 1, 365)")
    c.execute("INSERT INTO correlations VALUES ('Strategy001', 'binanceus', 'Strategy002', 0.83, 300)")
    c.execute("INSERT INTO residual_clusters VALUES ('Strategy001', 'binanceus', 1, 300), ('Strategy002', 'binanceus', 1, 300), "
              "('Lone', 'binanceus', 2, 300)")
    c.execute("INSERT INTO residual_venues VALUES ('binanceus', 3, 2, 2.4)")
    c.execute("INSERT INTO bias_checks (strategy, kind, file_hash, has_bias, biased_indicators) VALUES "
              "('Planted', 'lookahead', 'h2', true, 'next_close'), ('Strategy001', 'lookahead', 'h1', false, NULL), "
              "('Strategy001', 'recursive', 'h1', NULL, NULL)")
    c.execute("INSERT INTO open_interest (exchange, pair, ts, value_usd) VALUES ('okx', 'BTC/USDT:USDT', '2026-08-03', 3.6e9)")


def test_healthz_needs_no_sign_in(site):
    assert site[1].get("/healthz").text == "ok"


@pytest.mark.parametrize("path", ["/", "/instruments", "/instruments/BTC", "/rules", "/results", "/status", "/calls", "/markets", "/links", "/markets/book", "/accounts"])
def test_signed_out_goes_to_login(site, path):
    r = site[1].get(path)
    assert r.status_code == 303 and r.headers["location"] == "/login"








def test_login_redirects_to_forgejo_with_state(site):
    app_mod, client = site
    r = client.get("/login")
    url = urllib.parse.urlparse(r.headers["location"])
    q = urllib.parse.parse_qs(url.query)
    assert r.status_code == 303 and url.netloc == "git.example" and url.path == "/login/oauth/authorize"
    assert q["redirect_uri"] == ["http://testserver/oauth/callback"] and q["client_id"] == ["cid"]
    assert q["state"] == [r.cookies[app_mod.auth.STATE_COOKIE]]


def test_session_cookie_rejects_forged_expired_and_unlisted():
    from web import auth

    cfg = auth.Config(ENV)
    good = auth.make_session(cfg, "alice")
    assert auth.read_session(cfg, good) == "alice"
    payload, sig = good.rsplit(".", 1)
    assert auth.read_session(cfg, payload + "." + sig[::-1]) is None
    assert auth.read_session(cfg, auth.make_session(auth.Config({**ENV, "SESSION_KEY": "x" * 32}), "alice")) is None
    assert auth.read_session(cfg, auth.make_session(cfg, "alice", now=0)) is None
    assert auth.read_session(cfg, auth.make_session(cfg, "mallory")) is None
    assert auth.read_session(cfg, "garbage") is None


def test_a_cookie_with_a_non_ascii_signature_is_signed_out(site):
    """hmac.compare_digest refuses non-ASCII text, so the cookie was a 500 on every page, /login included."""
    app_mod, client = site
    cookie = f"{app_mod.auth.COOKIE}=a.\u00e9".encode("latin-1")
    for path in ("/", "/login"):
        assert client.get(path, headers={"cookie": cookie}).status_code == 303, path


def test_callback_rejects_a_state_it_did_not_issue(site):
    app_mod, client = site
    client.cookies.set(app_mod.auth.STATE_COOKIE, "issued")
    assert client.get("/oauth/callback", params={"code": "c", "state": "other"}).status_code == 400
    assert client.get("/oauth/callback", params={"code": "c"}).status_code == 400


def test_callback_signs_in_only_allowed_logins(site, monkeypatch):
    app_mod, client = site
    client.cookies.set(app_mod.auth.STATE_COOKIE, "s1")
    monkeypatch.setattr(app_mod.auth, "login_for_code", lambda cfg, code: "mallory")
    r = client.get("/oauth/callback", params={"code": "c", "state": "s1"})
    assert r.status_code == 403 and "mallory" in r.text and app_mod.auth.COOKIE not in r.cookies

    monkeypatch.setattr(app_mod.auth, "login_for_code", lambda cfg, code: "alice")
    r = client.get("/oauth/callback", params={"code": "c", "state": "s1"})
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert app_mod.auth.read_session(app_mod.cfg, r.cookies[app_mod.auth.COOKIE]) == "alice"


@pytest.mark.parametrize("answer", ["refused", "unreachable"])
def test_a_sign_in_forgejo_does_not_complete_says_so(site, monkeypatch, answer):
    """A code Forgejo refuses (expired, used twice) or a Forgejo that is down was a bare 500."""
    import httpx

    app_mod, client = site

    def handler(req: httpx.Request) -> httpx.Response:
        if answer == "unreachable":
            raise httpx.ConnectError("refused", request=req)
        return httpx.Response(400, json={"error": "unauthorized_client"})

    forgejo = httpx.Client(transport=httpx.MockTransport(handler))
    exchange = app_mod.auth.login_for_code
    monkeypatch.setattr(app_mod.auth, "login_for_code", lambda cfg, code: exchange(cfg, code, forgejo))
    client.cookies.set(app_mod.auth.STATE_COOKIE, "s1")
    r = client.get("/oauth/callback", params={"code": "c", "state": "s1"})
    assert r.status_code == 502 and "/login" in r.text and app_mod.auth.COOKIE not in r.cookies


def test_login_for_code_returns_the_forgejo_login():
    import httpx

    from web import auth

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/login/oauth/access_token":
            body = urllib.parse.parse_qs(req.content.decode())
            assert body["code"] == ["c"] and body["client_secret"] == ["csecret"]
            return httpx.Response(200, json={"access_token": "t"})
        assert req.headers["authorization"] == "Bearer t"
        return httpx.Response(200, json={"login": "alice"})

    cfg = auth.Config({**ENV, "FORGEJO_API_URL": "http://forgejo.svc"})
    with httpx.Client(transport=httpx.MockTransport(handler)) as c:
        assert auth.login_for_code(cfg, "c", client=c) == "alice"














def test_pages_declare_no_icon_so_the_browser_skips_favicon_ico(signed_in):
    assert '<link rel="icon" href="data:,">' in signed_in[1].get("/").text












def test_calls_show_each_call_its_scores_and_the_record(conn, signed_in):
    first = signed_in[1].get("/calls").text
    assert "No calls yet" in first and "No rule call scored yet" in first
    cid = conn.execute("INSERT INTO calls (who, author, thesis, ticker, direction, instrument, entry_session, horizons, "
                       "benchmark, signal_source) VALUES ('human', 'kenneth', 'board ousted the CEO', 'NVDA', 'short', 'equity', "
                       "'2026-11-13', '{1,5}', 'SMH', 'event') RETURNING id").fetchone()[0]
    conn.execute("INSERT INTO call_scores (call_id, horizon, exit_session, entry_close, exit_close, bench_entry, "
                 "bench_exit, ret, pnl, excess) VALUES (%s, 1, '2026-11-16', 100, 90, 200, 201, -0.1, 0.0996, 0.105)",
                 (cid,))
    body = signed_in[1].get("/calls").text
    for needle in ("short NVDA", "board ousted the CEO", "9.96%", "10.50%", "pending", "not asked", "Mean net", "event", "Signal source"):
        assert needle in body, needle
    rule = conn.execute("INSERT INTO calls (who, author, thesis, ticker, direction, instrument, entry_session, horizons, "
                        "benchmark, signal_source) VALUES ('rule', 'rule:filing-shock', '8-K shock', 'AMD', 'long', 'equity', "
                        "'2026-11-13', '{1}', 'SMH', 'event') RETURNING id").fetchone()[0]
    conn.execute("INSERT INTO call_rule_events (rule, variant, feed_source, feed_id, ticker, ingested_at, call_id) "
                 "VALUES ('filing-shock', 'abcdef0123', 'edgar', 'x', 'AMD', now(), %s)", (rule,))
    conn.execute("INSERT INTO call_scores (call_id, horizon, exit_session, entry_close, exit_close, bench_entry, "
                 "bench_exit, ret, pnl, excess) VALUES (%s, 1, '2026-11-16', 100, 103, 200, 201, 0.03, 0.0296, 0.025)",
                 (rule,))
    body = signed_in[1].get("/calls").text
    for needle in ("Event rules", "filing-shock", "abcdef01", "no edge yet"):
        assert needle in body, needle




def test_a_page_holds_one_pooled_connection_and_gives_it_back(conn, signed_in, monkeypatch):
    seed(conn)
    app_mod, client = signed_in
    pool, taken, given = app_mod.pool(), [], []
    monkeypatch.setattr(pool, "getconn", lambda real=pool.getconn: taken.append(1) or real())
    monkeypatch.setattr(pool, "putconn", lambda c, real=pool.putconn: given.append(1) or real(c))
    assert client.get("/results").status_code == 200
    assert len(taken) == len(given) == 1
















def test_chart_draws_only_with_two_points():
    from web import charts

    assert "Not enough points" in charts.line([])
    svg = charts.line([(NOW - dt.timedelta(hours=1), -1.0), (NOW, 2.0)], label="x")
    assert svg.startswith("<svg") and "series up" in svg and json.dumps("x")[1:-1] in svg








ISTRATEGY_CLASS = re.compile(r"^class (\w+)\((?:\w+, )*IStrategy\)", re.M)  # mixins first, e.g. (ExitHold, IStrategy)


def strategy_classes(root: pathlib.Path) -> set[str]:
    return {c for f in root.rglob("*.py") for c in ISTRATEGY_CLASS.findall(f.read_text(encoding="utf-8"))}


def families():
    from web import app as app_mod

    return core_config.load_config(app_mod.FAMILIES)




def seed_markets(c):
    c.execute("INSERT INTO venues (venue, title, kind) VALUES ('kalshi', 'Kalshi', 'exchange'), "
              "('odds_api', 'The Odds API', 'sportsbook'), ('manifold', 'Manifold', 'play-money')")
    c.execute("INSERT INTO market_sweeps (venue, started_at, finished_at, seen, new_markets, changes, resolved, ok, error) VALUES "
              "('kalshi', now() - interval '40 minutes', now() - interval '37 minutes', 179162, 12, 10099, 41, true, NULL), "
              "('kalshi', now() - interval '5 minutes', now() - interval '5 minutes', 0, 0, 0, 0, false, 'HTTPError: 503 upstream'), "
              "('odds_api', now() - interval '4 minutes', now() - interval '3 minutes', 220, 0, 31, 2, true, NULL)")
    c.execute("INSERT INTO markets (venue, market_id, title, subtitle, market_type, status, close_time, first_seen, updated_at) VALUES "
              "('kalshi', 'KXNBAGAME-26NOV09SASPHX-SAS', 'San Antonio at Phoenix', 'San Antonio', 'binary', 'open', now() + interval '3 days', now(), now()), "
              "('odds_api', 'g1', 'Spurs at Suns', NULL, 'binary', 'open', now() + interval '3 days', now(), now())")
    c.execute("INSERT INTO market_links (venue_a, market_id_a, outcome_a, venue_b, market_id_b, outcome_b, source, status, confirmed_by) "
              "VALUES ('odds_api', 'g1', 'San Antonio Spurs', 'kalshi', 'KXNBAGAME-26NOV09SASPHX-SAS', 'yes', 'rule:kalshi_game', 'confirmed', 'rule')")
    c.execute("INSERT INTO market_link_asks (venue_a, market_id_a, venue_b, model, proposed) VALUES ('kalshi', 'KXNBAGAME-26NOV09SASPHX-SAS', 'odds_api', 'claude-haiku', 0)")
    c.execute("INSERT INTO market_backfill (venue, job, unit, rows, done) VALUES ('kalshi', 'bars', '2026-01-02', 4321, true), "
              "('kalshi', 'bars', '2026-01-03', 0, false)")
    c.execute("INSERT INTO market_backtests (family, venue, variant, params, start_at, end_at, orders, fills, trades, open_fills, metrics, "
              "returns, expectancy, expectancy_lo, expectancy_hi, dsr, trials) VALUES ('longshot', 'kalshi', 'abcdef0123456789', %s, "
              "'2025-01-01', '2026-01-01', 900, 812, 800, 12, %s, '{0.1,-0.05}', 0.0123, -0.004, 0.031, 0.42, 16)",
              (Jsonb({"edge": 0.06}), Jsonb({"winrate": 0.61})))
    c.execute("INSERT INTO market_category_results (family, venue, variant, start_at, category, trades, mean, lo, hi) "
              "VALUES ('longshot', 'kalshi', 'abcdef0123456789', '2025-01-01', 'sports', 450, 0.0211, 0.0043, 0.0377)")
    c.execute("INSERT INTO readiness (market, strategy, family, venue, variant, params, windows, trades, expectancy, expectancy_lo, expectancy_hi, "
              "dsr, pbo, trials, ready, passed, gates) VALUES ('events', 'longshot/abcdef0123456789', 'longshot', 'kalshi', 'abcdef0123456789', %s, 3, 800, 0.0123, -0.004, 0.031, "
              "0.42, 0.2, 16, false, 1, %s)",
              (Jsonb({"edge": 0.06}), Jsonb([{"gate": "out-of-sample trades", "value": 800, "need": ">= 100", "pass": True},
                                            {"gate": "expectancy interval low", "value": -0.004, "need": "> 0 at 90%", "pass": False}])))
    c.execute("INSERT INTO paper_accounts (account, family, venue, variant, params, capital, started_at, equity, realized, open_positions, marked_at, "
              "gap_lo, gap_hi, drifted) VALUES ('paper-longshot-abcdef01', 'longshot', 'kalshi', 'abcdef0123456789', %s, 1000, now(), 987.5, "
              "-4.25, 3, now(), -0.081, -0.012, true)",
              (Jsonb({"edge": 0.06}),))
    c.execute("INSERT INTO paper_orders (account, market_id, side, stake, sent_at, quoted_at, contracts, price, fee) VALUES "
              "('paper-longshot-abcdef01', 'KXNBAGAME-26NOV09SASPHX-SAS', 'no', 10, now(), now(), 11, 0.91, 0.07)")
    c.execute("INSERT INTO watch (bot, checked_at, seen_at, state, stopped_at) VALUES ('paper-longshot-abcdef01', now(), now(), 'stopped', now())")
    c.execute("INSERT INTO demo_orders (venue, ticker, client_id, price, count, placed_at, status, canceled_at) VALUES "
              "('kalshi', 'KXDEMO-1', 'c1', 0.01, 1, now(), 'canceled', now())")
    c.execute("INSERT INTO broker_balances (broker, read_at, paper, status, currency, equity, cash, buying_power, positions) VALUES "
              "('alpaca_paper', now(), true, 'ACTIVE', 'USD', 100012.5, 99000, 199000, 2), "
              "('fidelity_individual_1234', now(), false, 'open', 'USD', 15363.23, NULL, NULL, NULL)")


def test_markets_pages_render_with_data(conn, signed_in):
    seed_markets(conn)
    client = signed_in[1]
    pages = {"/markets": ["Kalshi", "179,162", "10,099", "HTTPError: 503 upstream", '<td class="down">37m ago</td>',
                          "The Odds API", "1 of 2", "2026-01-02 to 2026-01-03", "4,321", "never swept"],
             "/links": ["rule:kalshi_game", "San Antonio at Phoenix", "Spurs at Suns", "by rule", "claude-haiku"],
             "/links?status=rejected": ["No rejected links."],
             "/markets/book": ["longshot", "abcdef01", "1.23%", "-0.40% to 3.10%", "61%", "0.42", "By contract category", "2.11%", "0.43% to 3.77%", 
                               "Readiness gate", "0 of 1 variants are ready", "not ready: expectancy interval low", "1 of 2 gates, 3 windows",
                               "KXDEMO-1", "canceled"],
             "/results": ["paper-longshot-abcdef01", "987.50", "-1.25%", "stopped", "-8.10% to -1.20% drifted", "15%"]}
    for path, needles in pages.items():
        r = client.get(path)
        assert r.status_code == 200, path
        for n in needles:
            assert n in r.text, (path, n)
    # the healthy venue is not marked stale, and a link filter outside the statuses is a 404
    assert '<td class="">3m ago</td>' in client.get("/markets").text
    assert "Spurs at Suns" not in client.get("/links?status=rejected").text
    assert client.get("/links?status=bogus").status_code == 404


def test_accounts_shows_every_balance_and_kill_switch_read_only(conn, signed_in):
    seed_markets(conn)
    conn.execute("INSERT INTO wallet_balances (account, read_at, coin, confirmed_sat, unconfirmed_sat, used_addresses) VALUES "
                 "('trezor-savings', now() - interval '1 hour', 'btc', 1, 0, 1), ('trezor-savings', now(), 'btc', 12345678, -2000, 7)")
    conn.execute("INSERT INTO watch (bot, checked_at, seen_at, dry_run, state, equity, day_open, breached_at) VALUES "
                 "('kraken-s001', now(), now(), true, 'running', 980.5, 1000, now())")
    client = signed_in[1]
    body = client.get("/accounts").text
    for n in ("Real-money guard: <span class=\"pill ok\">On</span>", "alpaca_paper", "100,012.50", "fidelity_individual_1234",
              "real, read only", "15,363.23", "trezor-savings", "0.12345678", "-0.00002000", "kraken-s001", "980.50",
              "paper-longshot-abcdef01"):
        assert n in body, n
    assert "0.00000001" not in body  # only the newest wallet read
    assert body.index("paper-longshot-abcdef01") < body.index("kraken-s001")  # stopped before breached
    assert "alpaca_paper" not in client.get("/markets/book").text  # moved, not copied
    assert body.count("<form") == 1 and 'action="/logout"' in body  # sign-out only: no account-changing endpoint










def test_kit_files_match_the_lock():
    import hashlib
    from pathlib import Path

    web = Path(__file__).parents[2] / "web"
    lock = json.loads((web / "kit.lock").read_text())
    for name, want in lock["files"].items():
        f = web / "static" / "kit" / name
        assert f.exists(), f"{name} missing: run python ~/.dotfiles/.local/src/web-kit/fetch-kit.py web/kit.lock web/static/kit"
        assert hashlib.sha256(f.read_bytes()).hexdigest() == want


def test_card_and_tiles_come_from_the_kit_only():
    from pathlib import Path

    # The kit's components.css owns card and tiles (kb-card, kb-tiles, kb-tile); trader draws only those names.
    web = Path(__file__).parents[2] / "web"
    old = re.compile(r'class="([^"]*\s)?(card|tiles?|label|value)[\s"]|\.(card|tiles?)(?![\w-])')
    for f in [*(web / "templates").glob("*.html"), web / "static" / "style.css"]:
        assert not old.search(f.read_text()), f"{f.name} draws or styles an old card/tile name"


def test_every_style_class_and_static_file_has_a_user():
    """A deleted page leaves its CSS and scripts behind (the calendar grid and htmx, stack review of 2027-01-02)."""
    web = pathlib.Path(__file__).parents[2] / "web"
    css = re.sub(r"/\*.*?\*/", "", (web / "static" / "style.css").read_text(), flags=re.S)
    user = "".join(f.read_text() for g in ("templates/*.html", "*.py", "*.toml") for f in web.glob(g))
    names = set(re.findall(r"\.([a-zA-Z][\w-]*)", css)) | {f.name for f in (web / "static").iterdir() if f.is_file()}
    assert {n for n in names if not re.search(rf"(?<![\w-]){re.escape(n)}(?![\w-])", user)} == set()


def test_every_table_sits_in_a_scroll_box():
    """Cells never wrap (site.css), so a bare table widens the whole page past the viewport (tr-242: /accounts at 2325 px on a 1280 px window)."""

    bare = []
    for p in sorted((pathlib.Path(__file__).parents[2] / "web" / "templates").glob("*.html")):
        s = p.read_text()
        bare += [f"{p.name}:{s.count(chr(10), 0, m.start()) + 1}" for m in re.finditer(r"<table\b", s)
                 if not re.search(r'<div class="scroll">\s*$', s[:m.start()])]
    assert bare == []




def test_signal_filter_applies_to_market_results(conn, signed_in):
    seed_markets(conn)
    client = signed_in[1]
    structural = client.get("/markets/book?signal_source=structural").text
    price = client.get("/markets/book?signal_source=price").text
    assert "1.23%" in structural
    assert "event-contract" in structural and "resolution" in structural
    assert "1.23%" not in price
    assert "No markets backtest has run yet" in price


def paper_fill(c, traced: bool) -> int:
    c.execute("INSERT INTO venues (venue, title, kind) VALUES ('kalshi', 'Kalshi', 'exchange') ON CONFLICT DO NOTHING")
    c.execute("INSERT INTO paper_accounts (account, family, venue, variant, params, capital, started_at) VALUES "
              "('paper-longshot-aaaa1111', 'longshot', 'kalshi', 'aaaa1111', '{}', 1000, now()) ON CONFLICT DO NOTHING")
    c.execute("INSERT INTO markets (venue, market_id, title, market_type, status, close_time, first_seen, updated_at) "
              "VALUES ('kalshi', 'MIA-70', 'Miami above 69.99?', 'binary', 'open', %s, now(), now()), "
              "('kalshi', 'MIA-68', 'Miami above 67.99?', 'binary', 'open', %s, now(), now()) ON CONFLICT DO NOTHING",
              (NOW + dt.timedelta(hours=3), NOW + dt.timedelta(hours=3)))
    market = "MIA-70" if traced else "MIA-68"
    oid = c.execute("INSERT INTO paper_orders (account, market_id, side, stake, sent_at, quoted_at, bid, ask, contracts, "
                    "price, fee) VALUES ('paper-longshot-aaaa1111', %s, 'yes', 10, %s, %s, 0.96, 0.98, 10, 0.97, 0.03) "
                    "RETURNING id", (market, NOW, NOW)).fetchone()[0]
    if traced:
        checks = [{"name": "spread", "value": 0.02, "threshold": 0.05, "pass": True},
                  {"name": "mid in band", "value": 0.97, "threshold": [0.9, 0.99], "pass": True}]
        inputs = [{"name": "ask depth", "value": 212, "source": "kalshi recorder", "as_of": NOW.isoformat()}]
        sizing = {"side": "yes", "stake": 10, "limit": None, "share": 0.5, "taken": 0, "depth": 212, "cash": 412.3,
                  "contracts": 10, "price": 0.97, "fee": 0.03, "fees": {"rate": 0.07}}
        rule = "longshot: buy yes when the yes mid is 0.90-0.99, within 24 h of close"
        for action, instrument, ch, fill in (("enter", "MIA-70", checks, oid),
                                             ("near_miss", "MIA-68", [dict(checks[0], value=0.07, **{"pass": False})], None)):
            c.execute("INSERT INTO decisions (league, account, venue, instrument, decided_at, action, rule, inputs, "
                      "checks, sizing, fill_source, fill_id) VALUES ('event_contracts', 'paper-longshot-aaaa1111', "
                      "'kalshi', %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                      (instrument, NOW, action, rule, Jsonb(inputs), Jsonb(ch), Jsonb(sizing) if fill else None,
                       fill and "paper", fill))
        c.execute("INSERT INTO decision_funnel VALUES ('event_contracts', 'paper-longshot-aaaa1111', 'kalshi', %s, "
                  "'spread', 1840), ('event_contracts', 'paper-longshot-aaaa1111', 'kalshi', %s, 'ordered', 1)", (NOW, NOW))
    return oid










def test_a_drill_and_a_call_show_on_their_pages(conn, signed_in):
    conn.execute("INSERT INTO demo_orders (venue, ticker, client_id, price, count, placed_at, status) VALUES "
                       "('alpaca', 'SPY', 'c1', 1.0, 1, now(), 'filled')")
    cid = conn.execute("INSERT INTO calls (who, author, thesis, ticker, direction, instrument, entry_session, horizons, "
                       "benchmark, signal_source) VALUES ('human', 'kenneth', 'board ousted the CEO', 'NVDA', 'short', "
                       "'equity', '2026-11-13', '{1}', 'SMH', 'event') RETURNING id").fetchone()[0]
    conn.execute("INSERT INTO call_scores (call_id, horizon, exit_session, entry_close, exit_close, bench_entry, "
                 "bench_exit, ret, pnl, excess) VALUES (%s, 1, '2026-11-16', 100, 90, 200, 201, -0.1, 0.0996, 0.105)",
                 (cid,))
    _, client = signed_in
    assert 'SPY' in client.get("/markets/book").text
    call = client.get("/calls").text
    assert 'board ousted the CEO' in call and '9.96%' in call and '10.50%' in call










LEDGER_DAY = dt.datetime(2026, 1, 5, 12, tzinfo=dt.timezone.utc)


def seed_ledger(conn, day=LEDGER_DAY):
    """One UTC day of dry runs: three longshot orders (one unfilled), a weather order on a market longshot
    also traded, and a longshot order three days before."""
    seed(conn)
    conn.execute("INSERT INTO paper_accounts (account, family, venue, variant, params, capital, started_at, retired_at) VALUES "
                 "('paper-longshot-aaaa1111', 'longshot', 'kalshi', 'aaaa1111', '{}', 1000, now(), NULL), "
                 "('paper-weather-bbbb2222', 'weather', 'kalshi', 'bbbb2222', '{}', 1000, now(), NULL), "
                 "('paper-tt_totals-cccc3333', 'tt_totals', 'odds_api', 'cccc3333', '{}', 1000, now(), NULL), "
                 "('paper-longshot-dddd4444', 'longshot', 'kalshi', 'dddd4444', '{}', 1000, now(), now())")
    for market, contracts, profit in (("M0", 10, 2.0), ("M1", 10, -1.0), ("M2", 0, None)):  # M2 never filled
        conn.execute("INSERT INTO paper_orders (account, market_id, side, stake, sent_at, quoted_at, contracts, price, fee, "
                     "settled_at, payout, profit) VALUES ('paper-longshot-aaaa1111', %s, 'no', 10, %s, %s, %s, 0.9, 0, %s, 1, %s)",
                     (market, day, day, contracts, day if profit is not None else None, profit))
    conn.execute("INSERT INTO paper_orders (account, market_id, side, stake, sent_at, quoted_at, contracts, price, fee) VALUES "
                 "('paper-longshot-aaaa1111', 'OLD', 'no', 10, %s, %s, 5, 0.9, 0), "
                 "('paper-weather-bbbb2222', 'M0', 'no', 10, %s, %s, 5, 0.9, 0)",  # a market two families traded
                 (day - dt.timedelta(days=3),) * 2 + (day,) * 2)




def test_history_ledger_counts_a_fill_on_its_open_and_its_pnl_on_its_close(conn):
    """A fill opened before the range and closed in it adds P&L and no fill; markets count once across days."""
    from psycopg.rows import dict_row

    from web import history

    a = dt.datetime(2026, 1, 5, tzinfo=dt.timezone.utc)
    conn.execute("INSERT INTO paper_accounts (account, family, venue, variant, params, capital, started_at) VALUES "
                 "('paper-longshot-aaaa1111', 'longshot', 'kalshi', 'aaaa1111', '{}', 1000, now())")
    for market, sent, settled, profit in (("EARLY", a - dt.timedelta(days=2), a + dt.timedelta(hours=3), 4.0),
                                          ("M0", a + dt.timedelta(hours=1), None, None),
                                          ("M0", a + dt.timedelta(days=1), a + dt.timedelta(days=1, hours=2), -1.0),
                                          ("LATE", a + dt.timedelta(days=2), a + dt.timedelta(days=2), 9.0)):
        conn.execute("INSERT INTO paper_orders (account, market_id, side, stake, sent_at, quoted_at, contracts, price, fee, "
                     "settled_at, payout, profit) VALUES ('paper-longshot-aaaa1111', %s, 'no', 10, %s, %s, 10, 0.9, 0, %s, 1, %s)",
                     (market, sent, sent, settled, profit))

    def query(sql, params=()):
        return conn.cursor(row_factory=dict_row).execute(sql, params).fetchall()

    two_days = history.rollup(query, a, a + dt.timedelta(days=2), ("source", "venue", "family"))
    (row,) = two_days["rows"]
    assert (row["fills"], row["pnl"], row["closed"], row["wins"]) == (2, 3.0, 2, 1)  # two M0 opens; EARLY +4, M0 -1 closed
    assert two_days["total"]["markets"] == 1 and row["orders"] == 2  # M0 on two days counts once
    first_day = history.rollup(query, a, a + dt.timedelta(days=1), ("source", "venue", "family"))["total"]
    assert (first_day["fills"], first_day["pnl"], first_day["ret"]) == (1, 4.0, 4.0 / 9)  # stake 10 x 0.9
    by_day = history.rollup(query, a, a + dt.timedelta(days=2), ("day",))
    assert [(r["day"].day, r["fills"], r["markets"], r["pnl"]) for r in by_day["rows"]] == [(5, 1, 1, 4.0), (6, 1, 1, -1.0)]
    assert sum(r["fills"] for r in by_day["rows"]) == by_day["total"]["fills"] and by_day["total"]["markets"] == 1


def test_history_counts_orders_per_utc_day_before_grouping(conn):
    """Orders arrive counted per (UTC day, account): a minute either side of midnight lands on its own day, a Sunday
    order in its ISO week, and orders an account sent across days still sum to the range total."""
    from psycopg.rows import dict_row

    from web import history

    conn.execute("INSERT INTO paper_accounts (account, family, venue, variant, params, capital, started_at) VALUES "
                 "('paper-longshot-aaaa1111', 'longshot', 'kalshi', 'aaaa1111', '{}', 1000, now()), "
                 "('paper-weather-bbbb2222', 'weather', 'kalshi', 'bbbb2222', '{}', 1000, now())")
    utc = dt.timezone.utc
    for n, (account, sent) in enumerate((("aaaa1111", dt.datetime(2026, 1, 4, 23, 59, tzinfo=utc)),  # a Sunday
                                         ("aaaa1111", dt.datetime(2026, 1, 5, 0, 1, tzinfo=utc)),
                                         ("aaaa1111", dt.datetime(2026, 1, 5, 9, tzinfo=utc)),
                                         ("bbbb2222", dt.datetime(2026, 1, 5, 9, tzinfo=utc)))):
        conn.execute("INSERT INTO paper_orders (account, market_id, side, stake, sent_at, quoted_at, contracts, price, fee) "
                     "VALUES (%s, %s, 'no', 10, %s, %s, 0, 0.9, 0)",
                     (f"paper-{'longshot' if account[0] == 'a' else 'weather'}-{account}", f"M{n}", sent, sent))

    def query(sql, params=()):
        return conn.cursor(row_factory=dict_row).execute(sql, params).fetchall()

    a, b = dt.datetime(2026, 1, 1, tzinfo=utc), dt.datetime(2026, 1, 8, tzinfo=utc)
    by_day = history.rollup(query, a, b, ("day",))
    assert [(r["day"].day, r["orders"]) for r in by_day["rows"]] == [(4, 1), (5, 3)] and by_day["total"]["orders"] == 4
    assert type(by_day["total"]["orders"]) is int and by_day["total"]["fills"] == 0 and by_day["total"]["venues"] == 1
    assert [(r["week"].day, r["orders"]) for r in history.rollup(query, a, b, ("week",))["rows"]] == [(29, 1), (5, 3)]
    by_family = history.rollup(query, a, b, ("family",), {"account": ["paper-longshot-aaaa1111"]})["rows"]
    assert [(r["family"], r["orders"]) for r in by_family] == [("longshot", 3)]


def test_history_buckets_fill_every_day_week_and_month_the_range_touches():
    from web import history

    d = dt.date
    assert history.buckets(d(2026, 1, 30), d(2026, 2, 2), "day") == [d(2026, 1, 30), d(2026, 1, 31), d(2026, 2, 1), d(2026, 2, 2)]
    assert history.buckets(d(2026, 1, 7), d(2026, 1, 19), "week") == [d(2026, 1, 5), d(2026, 1, 12), d(2026, 1, 19)]
    assert history.buckets(d(2025, 12, 31), d(2026, 2, 1), "month") == [d(2025, 12, 1), d(2026, 1, 1), d(2026, 2, 1)]
    filled = history.filled([{**history.zero(day=d(2026, 1, 2)), "fills": 3}], d(2026, 1, 1), d(2026, 1, 3), "day")
    assert [r["fills"] for r in filled] == [0, 3, 0] and filled[0]["win_rate"] is None


def tiles(page: str) -> dict:
    """The /history headline: tile label -> (value, previous period)."""
    found = re.findall(r'<span class="tl">([^<]+)</span><span class="tv">(.*?)</span><span class="ts1">previous \d+ days: (.*?)</span>', page)
    return {label: (re.sub("<[^>]+>", "", v), re.sub("<[^>]+>", "", p)) for label, v, p in found}










@pytest.fixture
def calendar_clock(monkeypatch):
    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 9, 0, 30, tzinfo=dt.timezone.utc).astimezone(tz)

    monkeypatch.setattr(dt, "datetime", Clock)


def calendar_cell(body, day):
    return body.split(f'data-day="{day}"', 1)[1].split('<div class="calendar-', 1)[0]












@pytest.mark.parametrize("path", ["/cohorts", "/suggestions", "/coverage", "/race"])
def test_the_retired_promotion_pages_are_gone(conn, signed_in, path):
    assert signed_in[1].get(path).status_code == 404


