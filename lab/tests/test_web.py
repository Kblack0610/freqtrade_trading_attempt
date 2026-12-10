import datetime as dt
import json
import re
import pathlib
import urllib.parse

import pytest
from psycopg.types.json import Jsonb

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
    c.execute("INSERT INTO bots (name, exchange, strategy) VALUES ('kraken-s001', 'kraken', 'Strategy001')")
    c.execute("INSERT INTO drift (bot, strategy, exchange, since, bt_start, bt_end, live_entries, bt_entries, matched, "
              "live_closed, bt_closed, live_expectancy, bt_expectancy, live_profit, bt_profit, gap, gap_trades) VALUES "
              "('kraken-s001', 'Strategy001', 'kraken', %s, %s, %s, 4, 6, 3, 3, 5, 0.012, 0.0185, 4, 9.25, -0.0065, 3)",
              (NOW - dt.timedelta(days=2), NOW - dt.timedelta(days=2), NOW))
    for h, pct in ((3, 1.0), (2, -0.5), (1, 2.5)):
        c.execute("INSERT INTO bot_snapshots (bot, ts, dry_run, closed_trades, open_trades, profit_all_pct, "
                  "profit_all_abs, winrate_pct, max_drawdown_pct, balance_total) "
                  "VALUES ('kraken-s001', %s, true, 3, 1, %s, 25, 66, 1.2, 1025)", (NOW - dt.timedelta(hours=h), pct))
    c.execute("INSERT INTO bot_trades (bot, trade_id, open_date, pair, is_open, close_date, stake_amount, profit_ratio, "
              "profit_abs, exit_reason, raw) VALUES ('kraken-s001', 1, %s, 'BTC/USD', false, %s, 330, 0.012, 4, 'roi', "
              "'{}')", (NOW - dt.timedelta(hours=5), NOW - dt.timedelta(hours=4)))
    c.execute("INSERT INTO runs (kind, name, raw, started_at, finished_at, ok) VALUES ('analysis', '2026-11-04 03:00:00', "
              "%s, now() - interval '1 hour', now(), true)",
              (json.dumps({"strategies": 3, "chunks_run": 4, "chunks_cached": 10, "chunks_failed": 1, "bias_run": 2,
                           "skipped": ["Scalp on binanceus: no 1m candles"] + [f"S{i} on okx: 5m not fully backfilled" for i in range(4)]}),))
    c.execute("INSERT INTO strategies (name, file, file_hash, timeframe, load_error) VALUES "
              "('Strategy001', 'user_data/strategies/Strategy001.py', 'h1', '5m', NULL), "
              "('Planted', 'user_data/strategies/Planted.py', 'h2', '5m', NULL), "
              "('Broken', 'user_data/strategies/Broken.py', 'h3', NULL, 'failed to import')")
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
    c.execute("INSERT INTO data_coverage (exchange, pair, timeframe, first_ts, last_ts, rows, oldest_reached) "
              "VALUES ('binanceus', 'BTC/USD', '5m', '2019-09-01', %s, 700000, true)", (NOW,))
    c.execute("INSERT INTO open_interest (exchange, pair, ts, value_usd) VALUES ('okx', 'BTC/USDT:USDT', '2026-08-03', 3.6e9)")


def test_healthz_needs_no_sign_in(site):
    assert site[1].get("/healthz").text == "ok"


@pytest.mark.parametrize("path", ["/", "/live", "/live/rows", "/bots/x", "/strategies", "/strategies/x", "/suggestions", "/confidence", "/book", "/coverage", "/guide", "/data", "/runs", "/runs/1", "/markets", "/links", "/markets/book", "/accounts", "/leagues", "/today", "/history", "/trades/paper/1"])
def test_signed_out_goes_to_login(site, path):
    r = site[1].get(path)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_a_signed_out_poll_redirects_the_page_not_the_table(site):
    r = site[1].get("/live/rows", headers={"HX-Request": "true"})
    assert r.status_code == 204 and r.headers["HX-Redirect"] == "/login"


def test_live_shows_open_positions_with_candle_and_snapshot_age(conn, signed_in):
    seed(conn)
    conn.execute("INSERT INTO bots (name, exchange, strategy) VALUES ('okx-idle', 'okx', 'Idle')")
    snap = NOW - dt.timedelta(minutes=3)
    late = NOW - dt.timedelta(minutes=30)  # 27 min before the snapshot: over two 5m candles
    conn.execute("INSERT INTO bot_snapshots (bot, ts, dry_run, raw) VALUES ('kraken-s001', %s, true, %s)",
                 (snap, Jsonb({"timeframe": "5m", "candles": {"ETH/USD": int((snap - dt.timedelta(minutes=5)).timestamp() * 1000),
                                                              "SOL/USD": int(late.timestamp() * 1000)}})))
    for tid, pair, ratio, usd, price in ((7, "ETH/USD", 0.021, 6.93, 3063.0), (8, "SOL/USD", -0.04, -13.2, 144.0)):
        conn.execute("INSERT INTO bot_trades (bot, trade_id, open_date, pair, is_open, open_rate, stake_amount, profit_ratio, "
                     "profit_abs, raw) VALUES ('kraken-s001', %s, %s, %s, true, 3000, 330, %s, %s, %s)",
                     (tid, NOW - dt.timedelta(hours=tid), pair, ratio, usd, Jsonb({"current_rate": price})))
    _, client = signed_in
    page = client.get("/live")
    assert page.status_code == 200 and 'hx-get="/live/rows"' in page.text and "every 30s" in page.text
    assert "/static/htmx.min.js" in page.text
    rows_ = client.get("/live/rows", headers={"HX-Request": "true"})
    assert rows_.status_code == 200 and "<header" not in rows_.text
    for needle in ("ETH/USD", "3,063.0000", "2.10%", "6.93", "SOL/USD", "-4.00%", "-6.27 USD", "660.00 USD",
                   "3m ago", "8m ago", '<td class="down" title="5m candles">30m ago</td>', "okx-idle", "no open positions"):
        assert needle in rows_.text, needle
    assert '<td class="" title="5m candles">8m ago</td>' in rows_.text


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


def test_every_page_renders_with_data(conn, signed_in):
    seed(conn)
    _, client = signed_in
    pages = {"/": ["kraken-s001", "2.50%", "binanceus", "Best strategies", "/strategies/Strategy001?exchange=binanceus",
                   "Crypto league", "of 1 bots reporting", "Research gates", "Money and guard", "Dry run"],
             "/bots/kraken-s001": ["Strategy001 on kraken", "<svg", "BTC/USD", "1.20%", "Dry run against backtest", "1.85%",
                                   "3 of 4 dry-run entries matched the backtest; the gap is -0.65%"],
             "/strategies": ["Strategy001", "0.40", "62%", "-5% / ", "3.2%", "1.20%", "lookahead bias", "Broken", "failed to import",
                             "binanceus: no 1m candles: Scalp", 'okx: 5m not fully backfilled: <span title="S0, S1, S2, S3">4 strategies</span>', "Fees by venue", "0.25%", "1.45%", "worth 1.7 independent",
                             "4321", '<td class="n down" title="2 strategies">64%</td>'],
             "/strategies?win=all": ["No results for this window yet"],
             "/strategies/Strategy001": ["binanceus", "<svg", "3.2%", "Strategy002: 0.83", "up", "ETH/USD",
                                         "exit 2: boom", "not checked", "clean", "31%", "1.45%", "0.25%", "20%", "12.3%",
                                         "-5.0%", "-27.1%", "4321", "At a glance on binanceus", "no out-of-sample months",
                                         "not measured yet", "no climate scorecard", "not scored", "Payoff ratio",
                                         "Wins cut to 50%"],
             "/coverage": ["Diversity archive", "cells filled: 1, from 1 strategy", "/strategies/Strategy001?exchange=binanceus",
                           "Sharpe low 0.40", "By climate it earns in", "untested", "Residual clusters",
                           "3 strategies, 2 clusters, residual effective count 2.4", "1 strategies sit alone"],
             "/data": ["BTC/USD", "700,000", "2019-09-01", "Open interest", "<td>okx</td>", "2026-08-03"],
             "/runs": ["2026-11-04 03:00:00", "ok", "60 min"],
             "/runs/1": ["exit 2: boom", "binanceus: no 1m candles: Scalp", "4 strategies", "Strategy001"]}
    for path, needles in pages.items():
        r = client.get(path)
        assert r.status_code == 200, path
        for n in needles:
            assert n in r.text, (path, n)
    assert "Not dry run" not in client.get("/").text
    assert client.get("/bots/nobody").status_code == 404
    assert client.get("/runs/99").status_code == 404
    assert client.get("/strategies/Nope").status_code == 404
    assert client.get("/strategies?win=7d").status_code == 404


def test_each_strategy_displays_its_sharpe(conn, signed_in):
    seed(conn)
    conn.execute("UPDATE strategy_windows SET sharpe = -0.75 WHERE strategy = 'Planted'")
    _, client = signed_in
    response = client.get("/strategies")
    assert response.status_code == 200
    assert "Sharpe (90% CI)" in response.text
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", response.text, re.S)
    for name, value in (("Strategy001", "1.10"), ("Planted", "-0.75")):
        row = next(row for row in rows if f"/strategies/{name}?" in row)
        assert f'<td class="n">{value} <span class="muted">(' in row
        detail = client.get(f"/strategies/{name}?exchange=binanceus")
        assert detail.status_code == 200
        assert "Sharpe (90% CI)" in detail.text
        assert f'<td class="n">{value} <span class="muted">(' in detail.text


def test_each_strategy_shows_its_fit_and_confidence_rating(conn, signed_in):
    seed(conn)
    conn.execute("UPDATE strategy_windows SET fit_rating = 'in sample', confidence_p = 0.977, confidence_grade = 'high' "
                 "WHERE strategy = 'Strategy001'")
    _, client = signed_in
    board = client.get("/strategies").text
    assert ">Fit</th>" in board and ">Confidence</th>" in board
    row = next(r for r in re.findall(r"<tr[^>]*>(.*?)</tr>", board, re.S) if "/strategies/Strategy001?" in r)
    assert "<td>in sample</td>" in row and '98% <span class="muted">high</span>' in row
    detail = client.get("/strategies/Strategy001?exchange=binanceus").text
    assert ">Fit</th>" in detail and ">Confidence</th>" in detail
    assert "<td>in sample</td>" in detail and '98% <span class="muted">high</span>' in detail


def test_a_biased_strategy_ranks_last_however_good_it_looks(conn, signed_in):
    seed(conn)
    text = signed_in[1].get("/strategies").text
    assert text.index("/strategies/Strategy001?") < text.index("/strategies/Planted?")
    top = signed_in[1].get("/").text
    assert "/strategies/Planted?" not in top


def test_recursive_bias_warns_but_does_not_sink_a_strategy(conn, signed_in):
    seed(conn)
    conn.execute("UPDATE bias_checks SET has_bias = true, biased_indicators = 'htsine' "
                 "WHERE strategy = 'Strategy001' AND kind = 'recursive'")
    text = signed_in[1].get("/strategies").text
    assert text.index("/strategies/Strategy001?") < text.index("/strategies/Planted?")
    assert ">short warmup</span>" in text
    assert "/strategies/Strategy001?" in signed_in[1].get("/").text


def test_overview_warns_when_a_bot_is_not_dry_run(conn, signed_in):
    seed(conn)
    conn.execute("INSERT INTO bot_snapshots (bot, ts, dry_run) VALUES ('kraken-s001', now(), false)")
    assert "Not dry run: kraken-s001" in signed_in[1].get("/").text


def test_pages_declare_no_icon_so_the_browser_skips_favicon_ico(signed_in):
    assert '<link rel="icon" href="data:,">' in signed_in[1].get("/").text


def test_kill_switch_lists_only_bots_the_watcher_still_reads(conn, signed_in):
    conn.execute("INSERT INTO watch (bot, checked_at, seen_at, state) VALUES ('live-bot', now(), now(), 'running'), "
                 "('retired-bot', now() - interval '3 days', now() - interval '3 days', 'running')")
    page = signed_in[1].get("/accounts").text
    assert "live-bot" in page and "retired-bot" not in page


def test_each_cohort_gets_a_row_and_profit_stays_inside_its_lane(conn, signed_in):
    seed(conn)
    conn.execute("INSERT INTO overlays (id, grp, params) VALUES ('ab12cd34', 'slots', '{\"max_open_trades\": 5}')")
    conn.execute("INSERT INTO bots (name, exchange, strategy, cohort, overlay) VALUES "
                 "('kraken-agg', 'kraken', 'Strategy001', 'aggressive', 'ab12cd34'), "
                 "('coinbase-agg', 'coinbase', 'Strategy001', 'aggressive', ''), ('new-agg', 'okx', 'S', 'aggressive', '')")
    conn.execute("INSERT INTO bot_snapshots (bot, ts, profit_all_pct, profit_all_abs, balance_total, closed_trades) VALUES "
                 "('kraken-agg', now(), 4, 40, 1040, 2), ('coinbase-agg', now(), -1, -10, 990, 1)")
    _, client = signed_in
    top = client.get("/").text
    assert "Total profit" not in top and "League profit" not in top
    crypto = top[top.index("Crypto league"):].split("</article>")[0]
    assert "55.00 USD" in crypto and "of 4 bots reporting" in crypto
    assert top.index('href="/cohorts#league"') < top.index('href="/cohorts#aggressive"')
    assert "2 of 3" in top and "1.50%" in top and "30.00" in top
    page = client.get("/cohorts").text
    assert '<h2 class="sec" id="aggressive">' in page and 'ab12cd34 <span class="muted">max_open_trades 5</span>' in page
    assert page.rindex("kraken-agg") > page.index('<h2 class="sec" id="aggressive">') > page.rindex("kraken-s001")
    assert ">Backtest match</th>" in page and "<td class=\"n\">3 of 4</td>" in page and "<td class=\"n\">66%</td>" in page  # moved off /


def test_the_event_contract_league_is_not_a_cohort_and_scores_beside_the_crypto_league(conn, signed_in):
    seed(conn)
    conn.execute("INSERT INTO paper_accounts (account, family, venue, variant, params, capital, started_at, equity, "
                 "realized, open_positions, marked_at) VALUES "
                 "('paper-longshot-aaaa1111', 'longshot', 'kalshi', 'aaaa1111', "
                 "'{\"buy\": \"yes\", \"lo\": 0.9, \"hi\": 0.99, \"hours\": 24}', 1000, now(), 1020, 20, 2, now()), "
                 "('paper-longshot-cccc3333', 'longshot', 'kalshi', 'cccc3333', '{}', 1000, now(), NULL, 0, 0, NULL)")
    for i, profit in enumerate((10, -30, 5)):  # settled profits in order: the curve falls 3% from its first peak
        conn.execute("INSERT INTO paper_orders (account, market_id, side, stake, sent_at, quoted_at, contracts, price, fee, "
                     "settled_at, payout, profit) VALUES ('paper-longshot-aaaa1111', %s, 'no', 10, now(), now(), 10, 0.9, 0, "
                     "now() + make_interval(mins => %s), 1, %s)", (f"M{i}", i, profit))
    _, client = signed_in
    top = client.get("/").text
    assert 'href="/cohorts#markets"' not in top and 'href="/cohorts#league"' in top
    assert "35.00 USD" not in top  # no total across lanes
    cohorts = client.get("/cohorts").text
    assert '<h2 class="sec" id="markets">' not in cohorts and "paper-longshot" not in cohorts
    page = client.get("/leagues").text
    crypto = page[page.index('<h2 class="sec" id="crypto">'):page.index('<h2 class="sec" id="event-contracts">')]
    events = page[page.index('<h2 class="sec" id="event-contracts">'):page.index('<h2 class="sec" id="stocks">')]
    assert "kraken-s001" in crypto and "Strategy001" in crypto
    assert "longshot: buy yes when the yes mid is 0.90-0.99, within 24 h of close" in events
    assert "2.00%" in events and "3.0%" in events and "paper-longshot-cccc3333" in events
    head = lambda t: re.findall(r"<th[^>]*>([^<]+)</th>", t[t.index("<thead>"):t.index("</thead>")])  # noqa: E731
    assert head(crypto) == head(events) and "Max drawdown" in head(events)  # one scorecard, the same columns
    stocks = page[page.index('<h2 class="sec" id="stocks">'):]
    assert "No accounts in this league yet" in stocks.split('<h2 class="sec" id="futures">')[0]  # no stock pass has run
    assert 'id="futures"' in page and "No accounts in this league yet" in page.split('<h2 class="sec" id="futures">')[1]


def test_the_crypto_league_shows_each_rows_tier_and_its_last_move(conn, signed_in):
    seed(conn)
    conn.execute("INSERT INTO tier_moves (strategy, exchange, day, from_tier, to_tier, reason) VALUES "
                 "('Strategy001', 'kraken', '2026-11-30', '', 'shadow', 'shadow-Strategy001-kraken opened 2026-11-30'), "
                 "('Strategy001', 'kraken', '2026-12-01', 'shadow', 'roster', 'roster pod kraken-s001')")
    page = signed_in[1].get("/leagues").text
    crypto = page[page.index('<h2 class="sec" id="crypto">'):page.index('<h2 class="sec" id="event-contracts">')]
    events = page[page.index('<h2 class="sec" id="event-contracts">'):page.index('<h2 class="sec" id="stocks">')]
    assert "<td>league</td>" in crypto and 'title="roster pod kraken-s001">replay -> league, 2026-12-01<' in crypto
    assert "Tier moves" in crypto and "new -> replay" in crypto and "Tier moves" not in events


def test_overview_puts_a_kpi_row_before_the_lanes(conn, signed_in):
    seed(conn)
    page = signed_in[1].get("/").text
    head, tiles, lanes = page.index('class="kb-phead"'), page.index('class="kb-tiles"'), page.index('class="lanes"')
    assert head < tiles < lanes
    row = page[tiles:lanes]
    assert re.search(r'Venues connected</span><span class="tv">\d+</span><span class="ts1">of \d+<', row), row
    assert 'Bots reporting</span><span class="tv">1</span><span class="ts1">of 1<' in row and "Lanes broken" in row


def test_pages_render_on_an_empty_database(conn, signed_in):
    assert signed_in[1].get("/").text.count('<span class="pill">No data</span>') == 10  # every lane but the guard
    for path in ("/", "/cohorts", "/data", "/runs", "/strategies", "/suggestions", "/walkforward", "/coverage", "/markets", "/links", "/markets/book", "/accounts", "/calls", "/leagues", "/today", "/history"):
        assert signed_in[1].get(path).status_code == 200, path


def test_suggestions_show_each_kind_with_its_gates(conn, signed_in):
    from lab.crypto import suggest

    seed(conn)
    assert suggest.run(conn)["suggestions"] == {"retire": 2, "fix": 1}
    text = signed_in[1].get("/suggestions").text
    for needle in ("Retire <span", "next_close", "Broken", "failed to import", "Fix <span", "startup_candle_count",
                   "Gates: 0 of 1 pass", "Promote <span"):
        assert needle in text, needle
    assert "1 fix, 2 retire" in signed_in[1].get("/").text
    assert "startup_candle_count" in signed_in[1].get("/strategies/Strategy001").text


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


def test_confidence_shows_every_gate_and_the_first_it_fails(conn, signed_in):
    assert "Nothing scored yet" in signed_in[1].get("/confidence").text
    gates = [{"gate": "bias", "value": "clean", "need": "clean", "pass": True},
             {"gate": "drift", "value": None, "need": "inside the interval", "pass": False}]
    conn.execute("INSERT INTO readiness (market, strategy, venue, score, ready, passed, trades, gates) "
                 "VALUES ('crypto', 'Alpha', 'binanceus', 71.4, false, 1, 42, %s)", (Jsonb(gates),))
    body = signed_in[1].get("/confidence").text
    assert "not ready: drift" in body and "1 of 2 gates" in body and "inside the interval" in body


def test_a_page_holds_one_pooled_connection_and_gives_it_back(conn, signed_in, monkeypatch):
    seed(conn)
    app_mod, client = signed_in
    pool, taken, given = app_mod.pool(), [], []
    monkeypatch.setattr(pool, "getconn", lambda real=pool.getconn: taken.append(1) or real())
    monkeypatch.setattr(pool, "putconn", lambda c, real=pool.putconn: given.append(1) or real(c))
    assert client.get("/strategies/Strategy001").status_code == 200
    assert len(taken) == len(given) == 1


def test_cache_serves_until_a_run_finishes(conn, signed_in, monkeypatch):
    app_mod, client = signed_in
    monkeypatch.setattr(app_mod, "CACHE_TTL", 60.0)
    assert "Nothing scored yet" in client.get("/confidence").text
    gates = [{"gate": "bias", "value": "clean", "need": "clean", "pass": True}]
    conn.execute("INSERT INTO readiness (market, strategy, venue, score, ready, passed, trades, gates) "
                 "VALUES ('crypto', 'Alpha', 'binanceus', 71.4, true, 1, 42, %s)", (Jsonb(gates),))
    assert "Nothing scored yet" in client.get("/confidence").text
    conn.execute("INSERT INTO runs (kind, name, raw, started_at, finished_at, ok) VALUES ('analysis', 'a', '{}', now(), now(), true)")
    assert "Nothing scored yet" not in client.get("/confidence").text


def test_book_shows_no_number_until_a_strategy_is_scored(conn, signed_in):
    body = signed_in[1].get("/book").text
    assert "Not enough evidence" in body and "0 of 20" in body and "Stage 1" in body
    conn.execute("INSERT INTO readiness (market, strategy, venue, score, ready, passed, trades, gates) "
                 "VALUES ('crypto', 'Alpha', 'binanceus', 71.4, false, 1, 42, %s)", (Jsonb([{"gate": "bias", "pass": True}],),))
    assert "not enough months" in signed_in[1].get("/book").text


def test_until_scored_both_pages_show_how_far_the_population_is(conn, signed_in):
    gates = Jsonb([{"gate": "bias", "pass": True}, {"gate": "score", "pass": False}])
    for name, trades, mean in (("Alpha", 42, 0.0123), ("Beta", 12, -0.004)):
        conn.execute("INSERT INTO readiness (market, strategy, venue, score, ready, passed, trades, expectancy, gates) "
                     "VALUES ('crypto', %s, 'okx', NULL, false, 1, %s, %s, %s)", (name, trades, mean, gates))
    for path in ("/book", "/confidence"):
        body = signed_in[1].get(path).text
        assert "<strong>1 of 20</strong>" in body and "Unscored" in body, path
        assert "1.23%" in body and "-0.40%" in body and "no, 18 short" in body, path
        assert body.index("Alpha") < body.index("Beta"), path
    # Negative control: once anything is scored, the scored board replaces the panel.
    conn.execute("UPDATE readiness SET score = 71.4 WHERE strategy = 'Alpha'")
    for path in ("/book", "/confidence"):
        assert "How close the score is" not in signed_in[1].get(path).text, path


def test_guide_lists_every_page_in_reading_order(conn, signed_in):
    body = signed_in[1].get("/guide").text
    order = [body.index(f'<li><a href="{p}">') for p in ("/", "/cohorts", "/data", "/strategies", "/walkforward", "/suggestions",
                                                          "/confidence", "/book", "/coverage", "/markets", "/accounts", "/runs")]
    assert order == sorted(order) and "needs 20 strategies with at least 30" in body and "trial register" in body


def test_book_sets_a_strategy_beside_hold(conn, signed_in):
    conn.execute("INSERT INTO readiness (market, strategy, venue, score, ready, passed, trades, gates) "
                 "VALUES ('crypto', 'Alpha', 'binanceus', 71.4, false, 1, 42, %s)", (Jsonb([{"gate": "bias", "pass": True}],),))
    for basis, mid in (("strategy", 0.31), ("hold", 0.12)):
        for months in (12, 60):
            conn.execute("INSERT INTO book (strategy, exchange, basis, horizon_months, p5, p50, p95, prob_loss, "
                         "exp_max_drawdown, paths, basis_months) VALUES ('Alpha', 'binanceus', %s, %s, -0.2, %s, 0.9, "
                         "0.25, 0.3, 5000, 12)", (basis, months, mid))
    body = signed_in[1].get("/book").text
    assert "Alpha" in body and "31%" in body and "12%" in body and "Not enough evidence" not in body
    assert "Quarter-Kelly ceiling: unknown" in body
    # 0.3 a year over 9 years at basket sigma 0.220605: 0.919699 of Stage 1's $500 (test_book's hand-computed case).
    conn.execute("INSERT INTO book_edge (strategy, exchange, mu, years, sigma) VALUES ('Alpha', 'binanceus', 0.3, 9, 0.220605)")
    body = signed_in[1].get("/book").text
    assert "<td class=\"n\">$459</td>" in body and "from Alpha on binanceus" in body and "30.0% a year over 9.0 years" in body
    for needle in ("24% / 9%", "T-bills at 4.4%", "USDT", "No mixture yet"):
        assert needle in body, needle
    conn.execute("INSERT INTO mixtures (variant, name, spec, weighting, gated, baseline, sleeves, months, days, annual, lo, hi, "
                 "sharpe, max_drawdown, dsr, trials, pbo, weights) VALUES ('v1', '1/N: Alpha binanceus, Beta okx', '{}', "
                 "'equal', false, true, 2, 4, 120, 0.2, -0.1, 0.5, 1.1, 0.07, 0.31, 96, 0.42, %s)",
                 (Jsonb({"Alpha binanceus": 0.5, "Beta okx": 0.5}),))
    body = signed_in[1].get("/book").text.split("Running bots")[1]
    assert "(baseline)" in body and "Alpha binanceus 50%" in body and "96 in the register" in body and "0.42" in body


def test_book_flags_venues_whose_pairs_are_today_survivors(conn, signed_in):
    body = signed_in[1].get("/book").text
    assert "Survivors only" not in body
    universe = {"okx": {"source": "current-listing", "recorded": True, "pairs": 22, "as_of": "2026-11-07",
                        "listed_by": "2022-01-01", "min_volume": 2e6},
                "binanceus": {"source": "current-listing", "recorded": False, "pairs": 10},
                "kucoin": {"source": "point-in-time", "recorded": True, "pairs": 18, "as_of": "2026-11-07",
                           "listed_by": "2022-01-01", "min_volume": 2e6}}
    conn.execute("INSERT INTO runs (kind, name, raw, started_at, finished_at, ok) VALUES ('analysis', 'a', %s, now(), now(), true)",
                 (Jsonb({"universe": universe}),))
    body = signed_in[1].get("/book").text
    assert "Survivors only" in body and "okx: 22 pairs, volume floor $2M a day, picked 2026-11-07" in body
    assert "binanceus: no pick record, 10 pairs" in body and "kucoin:" not in body


def test_book_shows_whether_har_beats_the_plain_forecasts(conn, signed_in):
    assert "No forecast scores yet" in signed_in[1].get("/book").text
    conn.execute("INSERT INTO vol_verdict VALUES ('binanceus', 'mean', 12, 900, 0.21, 0.27, -0.08, -0.03, true), "
                 "('binanceus', 'ewma', 12, 900, 0.21, 0.22, -0.04, 0.01, false)")
    body = signed_in[1].get("/book").text
    for needle in ("Forecasting volatility", "30-day mean", "EWMA", "-0.080 to -0.030", "0.270"):
        assert needle in body, needle


def test_chart_draws_only_with_two_points():
    from web import charts

    assert "Not enough points" in charts.line([])
    svg = charts.line([(NOW - dt.timedelta(hours=1), -1.0), (NOW, 2.0)], label="x")
    assert svg.startswith("<svg") and "series up" in svg and json.dumps("x")[1:-1] in svg


def test_walkforward_pools_the_months_with_intervals_and_efficiency(conn, signed_in):
    seed(conn)
    for month, base, tuned, err in ((9, 0.01, 0.03, None), (10, 0.02, 0.01, None), (8, None, None, "hyperopt exit 2: boom")):
        start = dt.date(2026, month, 1)
        ok = err is None
        conn.execute("INSERT INTO walkforward (strategy, exchange, fold_start, train_start, test_end, cache_key, ok, attempts, "
                     "error, epochs, loss, params, is_trades, is_profit, base_trades, base_profit, base_returns, tuned_trades, "
                     "tuned_profit, tuned_returns) VALUES ('Strategy001', 'binanceus', %s, %s, %s, 'k', %s, 1, %s, 150, 'L', "
                     "%s, 60, 0.18, 4, %s, %s, 4, %s, %s)",
                     (start, start - dt.timedelta(days=180), (start + dt.timedelta(days=31)).replace(day=1), ok, err,
                      json.dumps({"roi": {"0": 0.02}}) if ok else None, base, [base / 4] * 4 if ok else None, tuned,
                      [tuned / 4 + d for d in (0.001, -0.001, 0.001, -0.001)] if ok else None))
    conn.execute("INSERT INTO runs (kind, name, raw, started_at, finished_at, ok) VALUES ('walkforward', 'wf-1', %s, now(), "
                 "now(), true)", (json.dumps({"folds_run": 3, "folds_cached": 0, "folds_failed": 1}),))
    text = signed_in[1].get("/walkforward").text
    for needle in ("/strategies/Strategy001?exchange=binanceus#walk-forward", "1 of 2", "(1 failed)", "0.50%",
                   "3 folds run, 0 cached, 1 failed", ">8<", "0.66"):
        assert needle in text, needle
    page = signed_in[1].get("/strategies/Strategy001").text
    for needle in ('id="walk-forward"', "2026-09", "2026-03-05 to 2026-09-01", "hyperopt exit 2: boom", "beat as is in 1 of 2"):
        assert needle in page, needle
    assert "Not a walk-forward candidate yet" in signed_in[1].get("/strategies/Planted").text
    assert "2 walk-forward months" in page


def test_the_card_lists_climates_that_clear_zero_in_order_and_the_gates_missed():
    from web import app as app_mod
    w = {"win": "365d", "cagr": 0.2, "sharpe_lo": 0.1, "sharpe_hi": 1.0, "expectancy": 0.01, "expectancy_lo": 0.0,
         "expectancy_hi": 0.02, "winrate": 0.55, "trades": 120, "days": 365, "median_hold_hours": 5.0}
    climates = [{"cell": "down/high", "lo": 0.2}, {"cell": "up/low", "lo": 0.1}, {"cell": "up/low", "lo": -0.1},
                {"cell": "flat/mid", "lo": None}]
    gates = [{"gate": "bias", "pass": True}, {"gate": "costs", "pass": False}]
    c = app_mod.card([w], [{"passed": 1, "ready": False, "gates": gates}], climates, [], 0.5)
    assert c["climates"] == ["up/low", "down/high"]
    assert c["payoff"] is None and c["haircut"] is None  # a window from before avg_win and avg_loss were stored
    assert c["missed"] == ["costs"] and c["gates"] == 2
    assert round(c["per_month"], 1) == 10.0 and c["oos_months"] == 0
    empty = app_mod.card([], [], [], [], 0.5)
    assert empty["window"] is None and empty["gates"] is None and not empty["climates_tested"]


def test_the_card_payoff_ratio_and_its_haircut_can_turn_a_winner_into_a_loser():
    from web import app as app_mod
    w = {"win": "365d", "cagr": 0.1, "sharpe_lo": 0.1, "sharpe_hi": 1.0, "expectancy": 0.006, "expectancy_lo": 0.0,
         "expectancy_hi": 0.01, "winrate": 0.4, "avg_win": 0.03, "avg_loss": 0.01, "trades": 100, "days": 365}
    c = app_mod.card([w], [], [], [], 0.5)
    assert round(c["payoff"], 6) == 3.0
    # 0.4 x 1.5% - 0.6 x 1% = 0: half-size wins leave nothing; full size makes 0.6% a trade.
    assert abs(c["haircut"]) < 1e-12 and round(0.4 * 0.03 - 0.6 * 0.01, 6) == 0.006
    assert app_mod.card([{**w, "avg_win": 0.02}], [], [], [], 0.5)["haircut"] < 0
    no_loss = app_mod.card([{**w, "winrate": 1.0, "avg_loss": None}], [], [], [], 0.5)
    assert no_loss["payoff"] is None and round(no_loss["haircut"], 6) == 0.015


def families():
    from web import app as app_mod

    return app_mod.suggest.load_all(app_mod.FAMILIES)


def test_every_strategy_class_has_a_family():
    from web import app as app_mod

    toml, on_disk = families(), app_mod.strategy_classes()
    assert {"SystemD", "DevilStra", "wtc"} <= on_disk and "StrategyHelper" not in on_disk
    research = {c for f in (app_mod.HERE.parent / "lab/futures/research").glob("*.py") for c in app_mod.STRATEGY_CLASS.findall(f.read_text())}
    assert set(toml["strategies"]) == on_disk | set(research), "add the class to lab/crypto/families.toml, or drop a stale line"
    assert {t["family"] for t in toml["strategies"].values()} <= set(toml["families"])
    assert all(t["inputs"] for t in toml["strategies"].values())


def coverage_pages(client, query: str = "") -> str:
    """Every page of /coverage joined in order: the Strategies table is paged (COVERAGE_PAGE rows a page)."""
    first = client.get(f"/coverage?{query}").text
    pages = int(m.group(1)) if (m := re.search(r"Page 1 of (\d+)", first)) else 1
    return first + "".join(client.get(f"/coverage?{query}{'&' if query else ''}page={n}").text for n in range(2, pages + 1))


def test_coverage_joins_the_families_to_the_results(conn, signed_in):
    seed(conn)
    conn.execute("TRUNCATE trials")  # family totals must exclude migration seeds and earlier tests' trials
    conn.execute("INSERT INTO strategies (name, file, file_hash, timeframe) VALUES ('Mystery', 'x.py', 'h4', '5m'), "
                 "('SystemD', 'user_data/strategies/system/SystemD.py', 'h5', '1d')")
    for name, exchange, trades in (("SystemD", "binanceus", 120), ("SystemD", "kraken", 30), ("Mystery", "binanceus", 7)):
        conn.execute("INSERT INTO strategy_windows (strategy, exchange, win, days, trades) VALUES (%s, %s, 'all', 900, %s)",
                     (name, exchange, trades))
    for month, ok in ((8, False), (9, True), (10, True)):
        start = dt.date(2026, month, 1)
        conn.execute("INSERT INTO walkforward (strategy, exchange, fold_start, train_start, test_end, cache_key, ok) "
                     "VALUES ('SystemD', 'binanceus', %s, %s, %s, 'k', %s)", (start, start - dt.timedelta(days=180), start, ok))
    conn.execute("INSERT INTO trials (strategy, exchange, variant) VALUES ('SystemD', 'binanceus', 'as-is'), "
                 "('SystemD', 'binanceus', 'p1'), ('SystemD', 'kraken', 'as-is'), ('Mystery', 'binanceus', 'as-is')")
    gates = [{"gate": g, "pass": True} for g in "abcde"]
    for exchange, passed, oos in (("binanceus", 3, 42), ("kraken", 4, 8)):
        conn.execute("INSERT INTO readiness (market, strategy, venue, score, ready, passed, trades, gates) "
                     "VALUES ('crypto', 'SystemD', %s, NULL, false, %s, %s, %s)", (exchange, passed, oos, Jsonb(gates)))
    trend = sum(t["family"] == "trend" for t in families()["strategies"].values())
    body = coverage_pages(signed_in[1])
    for needle in (f'1 of {trend}<br><span class="muted">2 months, 2 trials</span>',  # binanceus: a failed fold is no month
                   f'1 of {trend}<br><span class="muted">0 months, 1 trials</span>',  # kraken
                   f'1 of {trend}<br><span class="muted">2 months, 3 trials</span>',  # all venues
                   "binanceus, kraken", ">150<", ">50<", "4 of 5 on kraken",
                   '<td title="In the results only, not on disk.">gone</td>'):
        assert needle in body, needle
    # Mystery has results but no file and no toml line: gone, not untagged, and listed after every family.
    assert re.search(r"<td>Mystery</td>\s*<td>gone</td>", body) and ">untagged<" not in body
    assert body.index("/strategies/SystemD") < body.index(">Mystery<")


def test_coverage_on_an_empty_database_has_no_untagged_row(conn, signed_in):
    body = coverage_pages(signed_in[1])
    assert ">untagged<" not in body and ">SystemD</a>" in body and ">BustShort<" in body


def test_a_strategy_class_missing_from_the_toml_shows_untagged(conn, signed_in, tmp_path, monkeypatch):
    app_mod, client = signed_in
    (tmp_path / "Strategy001.py").write_text("class Strategy001(IStrategy):\n    pass\n")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "Ghost.py").write_text("class Ghost(IStrategy):\n    pass\n\n\nclass Helper:\n    pass\n")
    monkeypatch.setattr(app_mod, "STRATEGY_DIR", tmp_path)
    assert app_mod.strategy_classes() == {"Strategy001", "Ghost"}
    body = coverage_pages(client)
    assert '<td class="down">untagged</td>' in body and ">Ghost</a>" in body and ">Helper<" not in body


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
             "/leagues": ["paper-longshot-abcdef01", "987.50", "-1.25%", "stopped", "-8.10% to -1.20% drifted", "15%"]}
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
    assert body.count("<form") == 1 and 'action="/logout"' in body  # research choices persist in the browser; no account-changing endpoint
    # ui.md rule 7: the setup form opens in the kit dialog from the head's button, never inline on the page
    assert '<template id="setup-fields">' in body and 'id="create-setup" class="btn primary"' in body
    assert 'id="setup-form"' not in body and "kbUi.dialogMount(\"setup\"" in (pathlib.Path(__file__).parents[2] / "web/static/account-setups.js").read_text()


def test_book_lists_the_strategies_clearing_zero_in_each_climate(conn, signed_in):
    body = signed_in[1].get("/book").text
    assert "No climate table yet" in body
    conn.execute("INSERT INTO climate_scorecard (kind, name, exchange, variant, cell, days, trades, annual, lo, hi, trials) VALUES "
                 "('benchmark', 'hold BTC', '', '', 'up/low', 120, 0, 0.80, 0.30, 1.40, 94), "
                 "('strategy', 'Alpha', 'binanceus', 'tuned', 'up/low', 90, 40, 0.50, 0.12, 0.90, 94), "
                 "('strategy', 'Beta', 'binanceus', 'tuned', 'up/low', 90, 40, 0.10, -0.20, 0.40, 94), "
                 "('strategy', 'Beta', 'binanceus', 'tuned', 'down/high', 10, 3, 0.10, NULL, NULL, 94)")
    body = signed_in[1].get("/book").text
    assert "By market climate" in body and "up/low" in body and "12%" in body and "94 trials" in body
    table = body.split("By market climate")[1].split("Running bots")[0]
    assert "Beta" not in table and "Alpha" in table and "<td>down/high</td>" in table


def test_book_sets_each_strategy_against_holding(conn, signed_in):
    assert "No strategy comparison yet" in signed_in[1].get("/book").text
    conn.execute("INSERT INTO horizon_verdict (strategy, exchange, variant, plan, days, strat_annual, plan_annual, diff_lo, diff_hi, verdict) VALUES "
                 "('Alpha', 'binanceus', 'tuned', 'hold', 200, 0.50, 0.20, 0.10, 0.50, 'beats'), "
                 "('Alpha', 'binanceus', 'tuned', 'trend', 200, 0.50, 0.30, -0.10, 0.50, 'open')")
    body = signed_in[1].get("/book").text
    assert "Each strategy against holding" in body and "1 of 2 comparisons beat a passive plan" in body
    assert "200-day filter" in body and ">beats<" in body


def test_desk_shows_lot_size_and_weather_bets_and_links_best_of_day_to_history(conn, signed_in):
    day = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)
    seed(conn)
    conn.execute("INSERT INTO paper_accounts (account, family, venue, variant, params, capital, started_at, retired_at) VALUES "
                 "('paper-weather-bbbb2222', 'weather', 'kalshi', 'bbbb2222', '{}', 1000, now(), NULL)")
    for market, price, profit in (("W1", 0.95, 0.5), ("W2", 0.4, -5.0)):
        conn.execute("INSERT INTO paper_orders (account, market_id, side, stake, sent_at, quoted_at, contracts, price, fee, "
                     "settled_at, payout, profit) VALUES ('paper-weather-bbbb2222', %s, 'yes', 10, %s, %s, 10, %s, 0, %s, 1, %s)",
                     (market, day, day, price, day, profit))
    _, client = signed_in
    page = client.get("/desk").text
    assert "Lot size" in page and "Best dry run of each day" not in page and 'href="/history?from=' in page
    assert page.count("<strong>extreme</strong>") == 1 and page.index("0.95") < page.index("0.40")


def test_nav_groups_render_in_order(signed_in):
    _, client = signed_in
    html = client.get("/").text
    heads = re.findall(r'<div class="kb-group">(\w+)</div>', html)
    assert heads == ["Now", "Evidence", "Pipeline"]
    assert 'class="kb-nav"' in html and '<kb-shell>' in html and "/static/kit/kb-shell.js" in html
    assert "/static/kit/ui.css" in html and "/static/kit/kb-ui.js" in html
    assert html.index("/static/kit/components.css") < html.index("/static/style.css")


@pytest.mark.parametrize("path,tab", [("/", "Overview"), ("/bots/kraken-s001", "Overview"), ("/strategies/Strategy001", "Strategies"),
                                      ("/runs/1", "Runs"), ("/links", "Markets"), ("/walkforward", "Walk-forward")])
def test_nav_marks_the_current_tab(path, tab):
    from web import nav

    current = [t["title"] for g in nav.groups(path) for t in g["tabs"] if t["current"]]
    assert current == [tab]


def test_every_tab_path_is_a_route(site):
    app_mod, _ = site
    from web import nav

    routes = {r.path for r in app_mod.app.routes}
    assert all(t[1] in routes for _, tabs in nav.TABS for t in tabs)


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


def test_account_setup_catalog_uses_typed_refs_and_latest_observations(conn, signed_in):
    seed(conn)
    seed_markets(conn)
    conn.execute("INSERT INTO wallet_balances (account, read_at, coin, confirmed_sat) VALUES "
                 "('kraken-s001', now(), 'btc', 42)")
    conn.execute("UPDATE bot_snapshots SET balance_total = 2345.67 "
                 "WHERE ts = (SELECT max(ts) FROM bot_snapshots WHERE bot = 'kraken-s001')")
    app_mod, client = signed_in
    response = client.get('/accounts')
    assert response.status_code == 200
    data = json.loads(re.search(r'<script[^>]*id="research-data"[^>]*>(.*?)</script>', response.text, re.S).group(1))
    refs = {a['id'] for a in data['accounts']}
    assert {'bot:kraken-s001', 'wallet:btc:kraken-s001', 'broker:alpaca_paper',
            'paper:paper-longshot-abcdef01'} <= refs
    assert all(set(a) == {'id', 'label'} for a in data['accounts'])
    strategy = next(s for s in data['strategies'] if s['name'] == 'Strategy001')
    # A retired class keeps its results but no families.toml line.
    assert strategy['family'] == 'Not classified' and strategy['venues'] == ['binanceus', 'kraken']
    assert strategy['description'] == app_mod.strategy_method('Strategy001')['description']
    assert '2,345.67' in response.text and 'Unknown reported units' in response.text


def test_account_evidence_is_exact_pair_and_explicit_window(conn, signed_in):
    seed(conn)
    conn.execute("INSERT INTO strategy_windows (strategy, exchange, win, days, trades, total_return) "
                 "VALUES ('Strategy001', 'kraken', '365d', 12, 2, -0.8), "
                 "('Strategy001', 'binanceus', 'all', 900, 100, 9)")
    conn.execute("INSERT INTO readiness (market, strategy, venue, ready, passed, trades, gates) "
                 "VALUES ('crypto', 'Strategy001', 'binanceus', false, 1, 40, '[]')")
    client = signed_in[1]
    found = client.get('/accounts/evidence', params={'strategy': 'Strategy001', 'exchange': 'binanceus'}).json()
    assert found['available'] and found['window'] == '365d'
    assert found['total_return'] == 0.032 and found['trades'] == 40
    assert found['max_drawdown'] == 0.04 and found['start_day'] == '2025-11-04'
    assert found['bias'] == 'clean' and found['confidence'] == 'not ready'
    other = client.get('/accounts/evidence', params={'strategy': 'Strategy001', 'exchange': 'kraken'}).json()
    assert other['total_return'] == -0.8 and other['confidence'] == 'not checked'
    assert client.post('/accounts/evidence').status_code == 405


def test_account_evidence_missing_results_are_not_zero(conn, signed_in):
    seed(conn)
    client = signed_in[1]
    found = client.get('/accounts/evidence', params={'strategy': 'Strategy001', 'exchange': 'kraken'}).json()
    assert found['available'] is False
    assert found['total_return'] is None and found['trades'] is None and found['max_drawdown'] is None
    biased = client.get('/accounts/evidence', params={'strategy': 'Planted', 'exchange': 'binanceus'}).json()
    assert biased['bias'] == 'biased' and biased['family'] == 'Not classified'


@pytest.mark.parametrize('strategy,exchange', [('Unknown', 'binanceus'), ('Strategy001', 'bogus'),
                                               ("Strategy001' OR 1=1 --", 'kraken')])
def test_account_evidence_rejects_unknown_choices(conn, signed_in, strategy, exchange):
    seed(conn)
    assert signed_in[1].get('/accounts/evidence', params={'strategy': strategy, 'exchange': exchange}).status_code == 404


def test_account_evidence_requires_sign_in(site):
    r = site[1].get('/accounts/evidence?strategy=Strategy001&exchange=kraken')
    assert r.status_code == 303 and r.headers['location'] == '/login'


def test_strategy_method_and_setup_metadata_are_escaped(conn, signed_in, tmp_path, monkeypatch):
    seed(conn)
    app_mod, client = signed_in
    cfg = tmp_path / 'families.toml'
    cfg.write_text('[families]\ntrend = "<script>bad()</script>"\n[strategies]\n'
                   'Strategy001 = {family="trend", inputs=["ohlcv"], note="<img src=x onerror=bad()>"}\n')
    monkeypatch.setattr(app_mod, 'FAMILIES', cfg)
    body = client.get('/strategies/Strategy001').text
    assert '&lt;script&gt;bad()&lt;/script&gt;' in body and '<script>bad()' not in body
    body = client.get('/accounts').text
    assert '<img src=x onerror=bad()>' not in body
    assert r'\u003cscript\u003e' in body


def test_account_setup_catalog_empty_and_stale_states(conn, signed_in):
    client = signed_in[1]
    assert client.get('/accounts').status_code == 200
    seed(conn)
    conn.execute("UPDATE bot_snapshots SET ts = ts - interval '3 hours'")
    body = client.get('/accounts').text
    assert 'stale' in body.lower()
    assert 'Strategy001' in body


def test_account_balances_preserve_reported_stake_units(conn, signed_in):
    seed(conn)
    conn.execute("UPDATE bot_snapshots SET raw = %s", (Jsonb({'balance': {'stake': 'USDT'}}),))
    body = signed_in[1].get('/accounts').text
    assert 'USDT' in body
    assert 'Equity (USD)' not in body.split('<h2 class="sec">Prediction-market paper accounts</h2>')[0]


def test_account_evidence_distinguishes_recursive_instability(conn, signed_in):
    seed(conn)
    conn.execute("UPDATE bias_checks SET has_bias = true WHERE strategy = 'Strategy001' AND kind = 'recursive'")
    data = signed_in[1].get('/accounts/evidence?strategy=Strategy001&exchange=binanceus').json()
    assert data['bias'] == 'clean' and data['stability'] == 'unstable'


def test_accounts_ranks_shadow_accounts_and_says_how_many_each_cohort_holds(conn, signed_in):
    client = signed_in[1]
    assert "No replay account yet" in client.get("/accounts").text
    conn.execute("INSERT INTO shadow_accounts (account, strategy, exchange, cohort, capital, promoted_on, entry, state, "
                 "retired_on, retired_why) VALUES "
                 "('shadow-A-binanceus', 'A', 'binanceus', 'short', 1000, '2026-10-01', '{}', 'trial', NULL, NULL), "
                 "('shadow-W-kraken', 'W', 'kraken', 'long', 1000, '2026-08-01', '{}', 'winning', NULL, NULL), "
                 "('shadow-R-binanceus', 'R', 'binanceus', 'short', 1000, '2026-09-01', '{}', 'retired', '2026-10-01', "
                 "'drawdown 25.0% past 20%')")
    conn.execute("INSERT INTO shadow_marks (account, day, ret, equity) VALUES "
                 "('shadow-A-binanceus', '2026-10-02', 0.10, 1100), ('shadow-A-binanceus', '2026-10-03', -0.05, 1045), "
                 "('shadow-W-kraken', '2026-08-02', 0.30, 1300)")
    body = client.get("/accounts").text
    assert "Active short 1, active long 1, winning 1, retired 1." in body
    table = body.split('id="shadow"')[1].split("Event-contract league accounts")[0]
    assert table.index("shadow-W-kraken") < table.index("shadow-A-binanceus") < table.index("shadow-R-binanceus")
    assert "+30.0%" in table and "+4.5%" in table and "5.0%" in table and "drawdown 25.0% past 20%" in table


def test_every_table_sits_in_a_scroll_box():
    """Cells never wrap (site.css), so a bare table widens the whole page past the viewport (tr-242: /accounts at 2325 px on a 1280 px window)."""

    bare = []
    for p in sorted((pathlib.Path(__file__).parents[2] / "web" / "templates").glob("*.html")):
        s = p.read_text()
        bare += [f"{p.name}:{s.count(chr(10), 0, m.start()) + 1}" for m in re.finditer(r"<table\b", s)
                 if not re.search(r'<div class="scroll">\s*$', s[:m.start()])]
    assert bare == []


def test_signal_filter_keeps_coverage_categories_separate(conn, signed_in):
    client = signed_in[1]
    price = coverage_pages(client, "signal_source=price")
    structural = coverage_pages(client, "signal_source=structural")
    assert ">SystemD</a>" in price and ">SystemD</a>" not in structural
    assert "Signal source" in structural  # no crypto family is structural since tr-575, so the table is empty
    assert '<h2 class="sec">Residual clusters</h2>' not in structural
    assert "Clear the signal source filter" in structural
    for path in ("/coverage", "/markets/book"):
        assert client.get(path + "?signal_source=unknown").status_code == 404


def test_coverage_pages_the_strategies_table(conn, signed_in, monkeypatch):
    app_mod, client = signed_in
    monkeypatch.setattr(app_mod, "COVERAGE_PAGE", 3)
    total = len(families()["strategies"])  # on an empty database, every row is a families.toml line
    pages = -(-total // app_mod.COVERAGE_PAGE)
    assert pages > 2
    first = client.get("/coverage").text
    rows = first[first.index('id="strategies"'):].count("<tr>") - 1
    assert rows == app_mod.COVERAGE_PAGE and f"Page 1 of {pages}" in first
    assert f'href="?page=2#strategies">Next</a>' in first and ">Previous</a>" not in first
    last = client.get(f"/coverage?page={pages}").text
    assert ">Next</a>" not in last and f'href="?page={pages - 1}#strategies">Previous</a>' in last
    filtered = client.get("/coverage?signal_source=price").text
    assert 'href="?signal_source=price&amp;page=2#strategies"' in filtered
    for bad in (0, pages + 1):
        assert client.get(f"/coverage?page={bad}").status_code == 404


def test_avenues_page_uses_the_canonical_register(conn, signed_in):
    from pathlib import Path

    body = signed_in[1].get("/avenues").text
    text = (Path(__file__).parents[2] / "docs/avenues.md").read_text()
    names = [line.split("|")[1].strip() for line in text.splitlines() if line.startswith("| ")][1:]
    assert names and all(name in body for name in names)
    assert 'href="https://github.com/Kblack0610/freqtrade_trading_attempt/blob/master/docs/strategy-coverage.md#strategy-families"' in body
    assert "[Strategy coverage](" not in body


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


def test_a_paper_fill_opens_its_decision(conn, signed_in):
    oid = paper_fill(conn, traced=True)
    _, client = signed_in
    body = client.get(f"/trades/paper/{oid}").text
    for needle in ("Miami above 69.99?", "yes 10 @ 0.97", "longshot: buy yes when the yes mid is 0.90-0.99",
                   "mid in band", "0.9 / 0.99", "ask depth", "kalshi recorder", "depth cap 0.5 x 212", "cash 412.30",
                   "fee 0.03", "rate 0.07", "spread 1,840", "1 near-miss: spread (1)", "Miami above 67.99?",
                   "profit if yes", "0.27", "-9.73"):
        assert needle in body, needle
    assert "Recorded before decisions were traced" not in body


def test_a_fill_from_before_the_record_says_so(conn, signed_in):
    oid = paper_fill(conn, traced=False)
    body = signed_in[1].get(f"/trades/paper/{oid}").text
    assert "Recorded before decisions were traced" in body and "Miami above 67.99?" in body


def test_a_crypto_trade_shows_its_markouts_and_reconcile(conn, signed_in):
    seed(conn)
    opened = conn.execute("SELECT open_date FROM bot_trades WHERE bot = 'kraken-s001'").fetchone()[0]
    conn.execute("INSERT INTO markouts (bot, trade_id, open_date, horizon_min, pair, exchange, side, fill_slip, ret, "
                 "btc_ret, beta, net, null_net, null_draws) VALUES ('kraken-s001', 1, %s, 60, 'BTC/USD', 'kraken', 1, "
                 "0.0004, 0.015, 0.01, 1.0, 0.0031, -0.0012, 200)", (opened,))
    conn.execute("INSERT INTO reconcile (bot, n, pair, kind, live_open, bt_open, delay_s, price_gap, fee_gap, profit_gap) "
                 "VALUES ('kraken-s001', 1, 'BTC/USD', 'matched', %s, %s, 42, 0.0002, 0, -0.0011)", (opened, opened))
    _, client = signed_in
    assert 'href="/trades/freqtrade/1?bot=kraken-s001"' in client.get("/bots/kraken-s001").text
    body = client.get("/trades/freqtrade/1?bot=kraken-s001").text
    for needle in ("BTC/USD", "60 min", "0.31%", "200 draws", "matched", "42 s", "-0.11%",
                   "Recorded before decisions were traced"):
        assert needle in body, needle
    assert client.get("/trades/freqtrade/1").status_code == 404  # a trade id is per bot
    assert client.get("/trades/freqtrade/1?bot=other").status_code == 404


def test_a_crypto_trade_shows_its_own_bots_entry_decision(conn, signed_in):
    """A trade id counts per bot: kraken-s001's trade 1 shows its decision, never another bot's trade 1."""
    from psycopg.types.json import Jsonb

    seed(conn)
    opened = conn.execute("SELECT open_date FROM bot_trades WHERE bot = 'kraken-s001'").fetchone()[0]
    conn.execute("INSERT INTO bots (name, exchange, strategy) VALUES ('kraken-x', 'kraken', 'BinHV45')")
    for bot, rsi, at in (("kraken-x", 91.234, opened), ("kraken-s001", 31.5, opened), ("kraken-s001", 87.654, NOW)):
        conn.execute("INSERT INTO decisions (league, account, venue, instrument, decided_at, action, rule, inputs, "
                     "sizing, fill_source, fill_id) VALUES ('crypto', %s, 'kraken', 'BTC/USD', %s, 'enter', "
                     "'Strategy001: entry signal', %s, %s, 'freqtrade', 1)",
                     (bot, at, Jsonb([{"name": "rsi", "value": rsi, "source": "kraken 5m candle",
                                       "as_of": "2026-11-04T12:15:00+00:00"}]),
                      Jsonb({"stake": 330.0, "amount": 0.004, "price": 78000.0, "fee_rate": 0.0026, "fee": 0.86})))
    _, client = signed_in
    body = client.get("/trades/freqtrade/1?bot=kraken-s001").text
    for needle in ("Strategy001: entry signal", "31.5", "kraken 5m candle", "2026-11-04 12:15:00", "stake 330.00",
                   "0.26%", "the candle it read is under Inputs"):
        assert needle in body, needle
    for absent in ("91.23", "87.65", "Recorded before decisions were traced", "Same pass", "contracts asked"):
        assert absent not in body, absent


def test_a_drill_and_a_call_open_their_page(conn, signed_in):
    did = conn.execute("INSERT INTO demo_orders (venue, ticker, client_id, price, count, placed_at, status) VALUES "
                       "('alpaca', 'SPY', 'c1', 1.0, 1, now(), 'filled') RETURNING id").fetchone()[0]
    cid = conn.execute("INSERT INTO calls (who, author, thesis, ticker, direction, instrument, entry_session, horizons, "
                       "benchmark, signal_source) VALUES ('human', 'kenneth', 'board ousted the CEO', 'NVDA', 'short', "
                       "'equity', '2026-11-13', '{1}', 'SMH', 'event') RETURNING id").fetchone()[0]
    conn.execute("INSERT INTO call_scores (call_id, horizon, exit_session, entry_close, exit_close, bench_entry, "
                 "bench_exit, ret, pnl, excess) VALUES (%s, 1, '2026-11-16', 100, 90, 200, 201, -0.1, 0.0996, 0.105)",
                 (cid,))
    _, client = signed_in
    assert f'href="/trades/drill/{did}"' in client.get("/markets/book").text
    assert f'href="/trades/call/{cid}"' in client.get("/calls").text
    drill = client.get(f"/trades/drill/{did}").text
    assert "SPY" in drill and "order path" in drill
    call = client.get(f"/trades/call/{cid}").text
    assert "board ousted the CEO" in call and "9.96%" in call and "10.50%" in call


def test_a_stock_fill_shows_its_rule_its_checks_and_its_exit(conn, signed_in):
    from lab.stocks import paper as stocks
    from lab.tests import test_stocks as ts
    ts.run(conn)
    fell = {**ts.CLOSES, "SPY": ts.CLOSES["SPY"][:-1] + [100]}
    ts.run(conn, ts.Data(fell, at=ts.LATER), now=ts.LATER)
    pid = conn.execute("SELECT id FROM paper_orders WHERE account = %s", (ts.TREND,)).fetchone()[0]
    _, client = signed_in
    page = client.get("/leagues").text
    tab = page[page.index('<h2 class="sec" id="stocks">'):page.index('<h2 class="sec" id="futures">')]
    assert ts.TREND in tab and "fills opened today" in tab
    assert stocks.rule_of("trend", {"sma": 3}) in tab and "No accounts in this league yet" not in tab
    body = client.get(f"/trades/paper/{pid}").text
    for needle in ("SPY", "Stocks", "close above average", "quote fresh", "alpaca latest quote", "Sizing and costs",
                   "2 bp of the notional", "sold at the bid 99.99", "close below average", "Exit checks"):
        assert needle in body, needle
    assert "Recorded before decisions were traced" not in body


@pytest.mark.parametrize("path", ["/trades/paper/999", "/trades/call/999", "/trades/drill/999",
                                  "/trades/nope/1"])
def test_an_unknown_trade_is_404_not_an_empty_page(conn, signed_in, path):
    assert signed_in[1].get(path).status_code == 404


@pytest.mark.parametrize("path,back", [("/bots/nobody", '<a href="/">Back to Overview</a>'),
                                       ("/trades/paper/999", '<a href="/">Back to Overview</a>'),
                                       ("/strategies/Nope", '<a href="/strategies">Back to Strategies</a>'),
                                       ("/runs/99", '<a href="/runs">Back to Runs</a>')])
def test_a_missing_record_is_a_site_page_with_a_way_back(conn, signed_in, path, back):
    r = signed_in[1].get(path)
    assert r.status_code == 404 and r.headers["content-type"].startswith("text/html")
    assert back in r.text and 'class="kb-nav"' in r.text and '{"detail"' not in r.text


def test_a_missing_record_signed_out_or_polled_is_no_page(conn, signed_in):
    _, client = signed_in
    polled = client.get("/runs/99", headers={"HX-Request": "true"})
    assert polled.status_code == 404 and "kb-nav" not in polled.text
    client.cookies.clear()
    assert client.get("/runs/99", follow_redirects=False).headers["location"] == "/login"


LEDGER_DAY = dt.datetime(2026, 1, 5, 12, tzinfo=dt.timezone.utc)


def seed_ledger(conn, day=LEDGER_DAY):
    """One UTC day of dry runs: a crypto fill, three longshot orders (one unfilled), a weather order on a market longshot
    also traded, and a longshot order three days before."""
    seed(conn)
    conn.execute("INSERT INTO bot_trades (bot, trade_id, open_date, pair, is_open, close_date, stake_amount, profit_ratio, "
                 "profit_abs, exit_reason, raw) VALUES ('kraken-s001', 9, %s, 'ETH/USD', false, %s, 100, 0.05, 5, 'roi', '{}')",
                 (day, day + dt.timedelta(hours=1)))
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


def test_today_counts_the_days_orders_fills_and_what_did_not_trade(conn, signed_in):
    seed_ledger(conn)
    _, client = signed_in
    page = client.get("/today?day=2026-01-05").text
    assert "<strong>5</strong> orders" in page  # 4 paper orders (one unfilled) and 1 crypto fill; OLD is another day
    assert "<strong>4</strong> fills" in page and "<strong>2</strong> venues" in page
    assert "<strong>3</strong> markets" in page  # M0 (two families), M1, ETH/USD: the per-row sum would be 4
    assert "kraken (1 bots)" in page and "longshot" in page
    assert "tt_totals on odds_api" in page and "weather on kalshi" not in page and "longshot on kalshi" not in page
    best = page[page.index('<h2 class="sec">Best</h2>'):page.index('<h2 class="sec">Worst</h2>')]
    assert best.index("M0") < best.index("ETH/USD") < best.index("M1") and "OLD" not in page  # by return: 22%, 5%, -11%
    assert "No dry run" in client.get("/today?day=2020-01-01").text and client.get("/today?day=nope").status_code == 404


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


def test_history_for_one_day_matches_today(conn, signed_in):
    seed_ledger(conn)
    _, client = signed_in
    today = client.get("/today?day=2026-01-05").text
    page = client.get("/history?from=2026-01-05&to=2026-01-05").text
    t = tiles(page)
    for label in ("orders", "fills", "markets"):
        n = re.search(rf"<strong>([\d,]+)</strong> {label}", today).group(1)
        assert t[label.capitalize()][0] == n, label
    assert t["P&amp;L"][0] == "6.00" and t["Closed"][0] == "3" and t["Win rate"][0] == "66.7%"  # ETH +5, M0 +2, M1 -1
    assert t["Orders"][1] == "0"  # the previous period is 2026-01-04; OLD went on 2026-01-02
    assert 'href="/today?day=2026-01-05"' in page


def test_history_best_column_is_the_best_return_of_each_bucket(conn, signed_in):
    seed_ledger(conn)
    _, client = signed_in
    day = client.get("/history?from=2026-01-05&to=2026-01-05").text
    assert "<th>Best fill</th>" in day and "22.2%" in day and "ETH/USD" not in day and "M1" not in day
    venue = client.get("/history?from=2026-01-05&to=2026-01-05&by=venue").text.split("<tbody>")[1]
    assert venue.count("<tr>") == 2 and "M0" in venue and "22.2%" in venue and "ETH/USD" in venue and "5.0%" in venue  # kalshi's best and kraken's
    assert 'href="/history?from=2026-01-05&amp;to=2026-01-05"' in client.get("/today?day=2026-01-05").text


def test_history_groups_filters_and_compares_with_the_previous_period(conn, signed_in):
    seed_ledger(conn)
    _, client = signed_in
    base = "/history?from=2026-01-01&to=2026-01-07"
    days = client.get(base).text
    t = tiles(days)
    assert (t["Orders"], t["Fills"], t["Markets"]) == (("6", "0"), ("5", "0"), ("4", "0"))  # OLD on 01-02 is in range
    rows_ = re.findall(r'<a href="/today\?day=(2026-01-0\d)">', days)
    assert rows_ == [f"2026-01-0{i}" for i in range(1, 8)]  # an empty day shows as a row of zeros
    assert "<svg" in days and "Cumulative P&amp;L" in days
    venue = client.get(base + "&by=venue").text
    assert "kalshi</a>" in venue and "kraken</a>" in venue and "odds_api" not in venue.split("<tbody>")[1]
    assert "/history?from=2026-01-01&amp;to=2026-01-07&amp;by=day&amp;venue=kalshi" in venue  # a category row narrows the page
    narrowed = tiles(client.get(base + "&venue=kalshi").text)
    assert (narrowed["Orders"][0], narrowed["Fills"][0], narrowed["Markets"][0]) == ("5", "4", "3")  # kraken's fill gone
    fam = client.get(base + "&by=family&source=paper").text
    assert "longshot</a>" in fam and "weather</a>" in fam and "freqtrade bots" not in fam and "Narrowed to" in fam
    crypto = client.get(base + "&by=family").text
    assert "freqtrade bots</a>" in crypto and "by=day&amp;source=freqtrade" in crypto
    week = client.get(base + "&by=week").text
    assert "2025-12-29</a>" in week and "/history?from=2026-01-01&amp;to=2026-01-04&amp;by=day" in week
    later = tiles(client.get("/history?from=2026-01-08&to=2026-01-14").text)
    assert later["Fills"] == ("0", "5") and later["P&amp;L"] == ("-", "6.00")  # the previous 7 days are the seeded week


def test_history_rejects_bad_ranges(conn, signed_in):
    _, client = signed_in
    assert client.get("/history?from=nope").status_code == 404 and client.get("/history?by=hour").status_code == 404
    flipped = client.get("/history?from=2026-01-07&to=2026-01-01")
    assert flipped.status_code == 200 and "is after the to date" in flipped.text and "<tbody>" not in flipped.text
    future = client.get("/history?from=2026-01-01&to=2999-01-01").text
    assert dt.datetime.now(dt.timezone.utc).date().isoformat() in future and "Next period" not in future


def test_coverage_shows_the_stage_gaps_red(conn, signed_in):
    body = signed_in[1].get("/coverage").text
    assert "Lifecycle stages" in body and '<td class="down">missing</td>' in body
    assert "<code>lab.stocks.paper</code>" in body


def test_coverage_shows_stocks_backtest_and_gate_present_only_when_rows_exist(conn, signed_in):
    def stocks_row():
        page = signed_in[1].get("/coverage").text
        return page[page.index("<td>stocks</td>"):].split("</tr>")[0]

    empty = stocks_row()
    assert "<code>lab.stocks.backtest</code>" not in empty and "<code>lab.stocks.gate</code>" not in empty
    assert empty.count('class="down"') == 3  # backtest, gate and live
    conn.execute("INSERT INTO market_backtests (family, venue, variant, params, start_at, end_at, orders, fills, trades, "
                 "open_fills, metrics, returns, events, daily, trials) VALUES ('trend', 'alpaca', 'v', '{}', now(), now(), "
                 "0, 0, 0, 0, '{}', '{}', '{}', '{}', 0)")
    conn.execute("INSERT INTO readiness (market, venue, strategy, ready, passed, trades, gates) "
                 "VALUES ('stocks', 'alpaca', 'trend/v', false, 0, 0, '[]')")
    full = stocks_row()
    assert "<code>lab.stocks.backtest</code>" in full and "<code>lab.stocks.gate</code>" in full
    assert full.count('class="down"') == 1  # live


def test_coverage_shows_futures_gate_and_paper_present_only_when_rows_exist(conn, signed_in):
    def futures_row():
        page = signed_in[1].get("/coverage").text
        return page[page.index("<td>futures</td>"):].split("</tr>")[0]

    empty = futures_row()
    assert "<code>lab.futures.gate</code>" not in empty and "<code>lab.futures.paper</code>" not in empty
    assert empty.count('class="down"') == 3  # gate, paper and live
    conn.execute("INSERT INTO readiness (market, venue, strategy, ready, passed, trades, gates) "
                 "VALUES ('futures', 'okx', 'DonchianLongShort', false, 0, 0, '[]')")
    conn.execute("INSERT INTO paper_accounts (account, family, variant, venue, params, capital, started_at) "
                 "VALUES ('futures-funding-aaaa1111', 'funding', 'aaaa1111', 'futures', '{}', 10000, now())")
    full = futures_row()
    assert "<code>lab.futures.gate</code>" in full and "<code>lab.futures.paper</code>" in full
    assert full.count('class="down"') == 1  # live


@pytest.fixture
def calendar_clock(monkeypatch):
    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 9, 0, 30, tzinfo=dt.timezone.utc).astimezone(tz)

    monkeypatch.setattr(dt, "datetime", Clock)


def calendar_cell(body, day):
    return body.split(f'data-day="{day}"', 1)[1].split('<div class="calendar-', 1)[0]


def test_calendar_shows_a_month_of_days_and_a_missing_day_as_missing(conn, signed_in, calendar_clock):
    _, client = signed_in
    for day, sys_ret, climate in (("2026-11-29", 0.01, ("up", "mid")), ("2026-11-30", 0.02, ("up", "mid")),
                                  ("2026-12-01", 0.01, ("down", "high")), ("2026-12-02", None, (None, None)),
                                  ("2026-12-03", 0.02, ("down", None))):
        if sys_ret is not None:
            conn.execute("INSERT INTO strategy_daily VALUES ('SystemD', 'binanceus', %s, %s, 0, 1)", (day, sys_ret))
        conn.execute("INSERT INTO regimes VALUES (%s, 80000, %s, 0.5, %s)", (day, *climate))
        for variation, ret in (("16:64", 0.004), ("32:128", -0.002), ("64:256", 0.0)):
            if day != "2026-12-02" or variation == "16:64":
                conn.execute("INSERT INTO variation_daily VALUES (%s, 'binanceus', %s, %s)", (variation, day, ret))
    conn.execute("INSERT INTO variation_daily VALUES ('16:64', 'kraken', '2026-12-01', 0.003)")
    conn.execute("INSERT INTO strategy_daily VALUES ('Strategy001', 'okx', '2026-12-01', 0.5, 0, 1)")  # not the system

    body = client.get("/calendar").text  # the first venue, its newest month
    assert "December 2026" in body and 'href="/calendar?exchange=binanceus&amp;month=2026-11">Previous month' in body
    assert ">okx<" not in body and ">kraken<" in body and "Next month" not in body
    assert re.findall(r'data-day="(2026-\d\d-\d\d)"', body) == [f"2026-12-{n:02}" for n in range(1, 32)]
    day2 = calendar_cell(body, "2026-12-02")
    assert "no label" in day2 and day2.count(">Missing</span>") == 4 and "0.40%" in day2  # system, 32:128, 64:256, running total
    assert "0.00%" not in day2
    assert "down / high vol" in body and "down / unlabelled vol" in body
    assert "EWMAC 16:64" in body and "EWMAC 64:256" in body
    assert "3.02%" in calendar_cell(body, "2026-12-03")  # 1.01 x 1.02 - 1, the missing day skipped
    assert "SystemD over the month: 3.02%" in body
    assert 'class="up">+1.00%' in calendar_cell(body, "2026-12-01")
    assert 'aria-current="date"' in calendar_cell(body, "2026-12-09")
    assert "Today" in calendar_cell(body, "2026-12-09")
    assert "Missing" in calendar_cell(body, "2026-12-04")
    assert "Future" in calendar_cell(body, "2026-12-10")
    assert "<details" not in calendar_cell(body, "2026-12-10")
    assert "Backtested returns" in body and "Timezone: UTC" in body and 'href="/history"' in body
    assert 'href="/calendar" aria-current="page">Backtested returns</a>' in body
    assert 'href="/calendar?exchange=kraken&amp;month=2026-12"' in body

    nov = client.get("/calendar?exchange=binanceus&month=2026-11").text
    assert 'data-day="2026-11-29"' in nov and "3.02%" in nov and "Next month" in nov and "Previous month" not in nov
    assert 'data-day="2026-12-01"' in client.get("/calendar?exchange=kraken").text
    assert client.get("/calendar?exchange=nowhere").status_code == 404
    assert client.get("/calendar?month=2026-13").status_code == 404
    assert "No days for binanceus in January 2027" in client.get("/calendar?exchange=binanceus&month=2027-01").text


@pytest.mark.parametrize(("month", "count", "leading", "trailing"), [
    ("2024-02", 29, 3, 3), ("2026-11", 30, 6, 6), ("2026-12", 31, 1, 3),
])
def test_calendar_alignment_and_all_dates(conn, signed_in, calendar_clock, month, count, leading, trailing):
    conn.execute("INSERT INTO strategy_daily VALUES ('SystemD', 'kraken', '2024-02-01', 0.01, 0, 1)")
    body = signed_in[1].get(f"/calendar?exchange=kraken&month={month}").text
    assert re.findall(r'data-day="([^"]+)"', body) == [f"{month}-{n:02}" for n in range(1, count + 1)]
    assert re.findall(r'class="calendar-weekday">([^<]+)', body) == ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    grid = body.split('<div class="calendar-grid">')[1]
    assert grid.split('data-day=')[0].count('class="calendar-blank"') == leading
    assert grid.rsplit('data-day=', 1)[1].count('class="calendar-blank"') == trailing


def test_calendar_zero_loss_and_future_records(conn, signed_in, calendar_clock):
    for day, ret in (("2026-12-01", 0.01), ("2026-12-02", -0.02), ("2026-12-03", 0.0),
                     ("2026-12-10", 0.99)):
        conn.execute("INSERT INTO strategy_daily VALUES ('SystemD', 'kraken', %s, %s, 0, 1)", (day, ret))
    body = signed_in[1].get("/calendar?exchange=kraken").text
    assert 'class="down">-2.00%' in calendar_cell(body, "2026-12-02")
    assert "0.00%" in calendar_cell(body, "2026-12-03")
    assert "Missing" not in calendar_cell(body, "2026-12-03").split("</summary>")[0]
    assert "Future" in calendar_cell(body, "2026-12-10") and "99.00%" not in body
    assert "SystemD over the month: -1.02%" in body


def test_calendar_today_uses_utc_in_a_local_timezone(conn, signed_in, calendar_clock, monkeypatch):
    from zoneinfo import ZoneInfo

    app_mod, client = signed_in
    monkeypatch.setattr(app_mod, "TZ", ZoneInfo("America/Los_Angeles"))
    conn.execute("INSERT INTO strategy_daily VALUES ('SystemD', 'kraken', '2026-12-09', 0, 0, 1)")
    body = client.get("/calendar?exchange=kraken").text
    assert "Timezone: UTC" in body
    assert 'aria-current="date"' in calendar_cell(body, "2026-12-09")
    assert 'aria-current="date"' not in calendar_cell(body, "2026-12-08")


def test_calendar_on_an_empty_database_says_why(conn, signed_in):
    assert "No calendar yet" in signed_in[1].get("/calendar").text


def test_race_ranks_one_days_shadow_marks_by_equity_with_state_and_trades(conn, signed_in):
    client = signed_in[1]
    assert "No short account was marked" in client.get("/race").text
    conn.execute("INSERT INTO shadow_accounts (account, strategy, exchange, cohort, capital, promoted_on, entry, state) VALUES "
                 "('shadow-A-binanceus', 'A', 'binanceus', 'short', 1000, '2026-10-01', '{}', 'trial'), "
                 "('shadow-B-kraken', 'B', 'kraken', 'short', 1000, '2026-10-01', '{}', 'winning')")
    conn.execute("INSERT INTO shadow_marks (account, day, ret, equity) VALUES "
                 "('shadow-A-binanceus', '2026-10-02', 0.10, 1100), ('shadow-B-kraken', '2026-10-02', 0.20, 1200), "
                 "('shadow-A-binanceus', '2026-10-03', 0.01, 1111)")
    conn.execute("INSERT INTO strategy_daily (strategy, exchange, day, ret, pnl, trades) VALUES ('A', 'binanceus', '2026-10-02', 0.1, 100, 7)")
    body = client.get("/race?day=2026-10-02").text
    assert body.index("shadow-B-kraken") < body.index("shadow-A-binanceus")
    assert "Winning" in body and "Trial" in body and "winning 1" in body and "/strategies/A?exchange=binanceus" in body
    assert ">7<" in body and "Next day" in body and "Previous day" not in body
    newest = client.get("/race").text
    assert "2026-10-03 (UTC)" in newest and "Previous day" in newest and "Next day" not in newest
