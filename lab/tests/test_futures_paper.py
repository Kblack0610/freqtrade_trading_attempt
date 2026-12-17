"""The futures league (lab/futures/paper.py) on a fake ticker client: longs and shorts open, fill, mark and settle, and
funding changes the profit by the recorded rate."""

import copy
import datetime as dt

import pytest

from lab.futures import paper as futures
from lab.futures.paper import Quote

NOW = dt.datetime(2026, 11, 20, 12, tzinfo=dt.timezone.utc)
LATER = NOW + dt.timedelta(hours=24)
SHORT, LONG = "BTC/USDT:USDT", "ETH/USDT:USDT"
PARAMS = {"threshold": 0.0001, "hold_hours": 24}
ACCOUNT = futures.account_of("funding", futures.variant_of(PARAMS))


def cfg(**over):
    c = copy.deepcopy(futures.load_config())
    c["families"] = {"funding": PARAMS}
    c["venues"] = ["okx"]
    c["paper"] |= {"stake": 1000.0, "capital": 10000.0, "taker_bps": 5, "max_open": 4, "max_spread_bps": 30, **over}
    return c


class Tickers:
    def __init__(self, books, at):
        self.books, self.at = books, at

    def quotes(self, symbols):
        return {("okx", s): Quote(b, a, self.at) for s, (b, a) in self.books.items() if s in symbols.get("okx", [])}


def rates(conn, pair, *rows):
    """Funding rows of one swap: (hours from NOW, rate) each."""
    for h, r in rows:
        conn.execute("INSERT INTO funding_rates (exchange, pair, ts, rate) VALUES ('okx', %s, %s, %s)",
                     (pair, NOW + dt.timedelta(hours=h), r))


def run(conn, books, now, quoted=None, **over):
    return futures.run_pass(conn, cfg(**over), Tickers(books, quoted or now), now)


def positions(conn):
    return {m: r for m, *r in conn.execute(
        "SELECT market_id, side, contracts, price, fee, settled_at, payout, profit FROM paper_orders").fetchall()}


BOOKS = {SHORT: (100.0, 100.2), LONG: (50.0, 50.1)}


def test_a_high_funding_swap_opens_a_short_and_a_negative_one_a_long(conn):
    rates(conn, SHORT, (-1, 0.0005))
    rates(conn, LONG, (-1, -0.0004))
    out = run(conn, BOOKS, NOW)
    assert out["accounts"][ACCOUNT]["entries"] == 2
    got = positions(conn)
    side, n, price, fee, *_ = got[f"okx:{SHORT}"]
    assert (side, price) == ("short", 100.0) and n == pytest.approx(10) and fee == pytest.approx(0.5)
    side, n, price, fee, *_ = got[f"okx:{LONG}"]
    assert (side, price) == ("long", 50.1) and n == pytest.approx(1000 / 50.1)
    assert conn.execute("SELECT venue FROM paper_accounts WHERE account = %s", (ACCOUNT,)).fetchone() == ("futures",)
    assert conn.execute("SELECT count(*) FROM decisions WHERE league = 'futures' AND action = 'enter'").fetchone()[0] == 2


def test_a_position_marks_at_its_exit_price_with_a_short_gaining_when_the_price_falls(conn):
    rates(conn, SHORT, (-1, 0.0005))
    run(conn, BOOKS, NOW)
    run(conn, {SHORT: (89.8, 90.0)}, NOW + dt.timedelta(hours=1))  # held, marks: a short buys back at the ask
    eq, n = conn.execute("SELECT equity, open_positions FROM paper_accounts WHERE account = %s", (ACCOUNT,)).fetchone()
    assert n == 1 and eq == pytest.approx(10000 + 10 * (100.0 - 90.0) - 0.5)


def test_a_long_and_a_short_settle_after_the_hold_at_the_opposite_side(conn):
    rates(conn, SHORT, (-1, 0.0005))
    rates(conn, LONG, (-1, -0.0004))
    run(conn, BOOKS, NOW)
    out = run(conn, {SHORT: (95.0, 95.2), LONG: (52.0, 52.1)}, LATER)
    assert out["accounts"][ACCOUNT]["exits"] == 2
    short = positions(conn)[f"okx:{SHORT}"]
    long = positions(conn)[f"okx:{LONG}"]
    assert short[4] is not None and short[5] == 95.2 and long[5] == 52.0
    n = 10
    assert short[6] == pytest.approx(n * (100.0 - 95.2) - 0.5 - n * 95.2 * 5 / 1e4)
    m = 1000 / 50.1
    assert long[6] == pytest.approx(m * (52.0 - 50.1) - 0.5 - m * 52.0 * 5 / 1e4)
    eq, realized, n_open = conn.execute("SELECT equity, realized, open_positions FROM paper_accounts WHERE account = %s",
                                        (ACCOUNT,)).fetchone()
    assert n_open == 0 and realized == pytest.approx(short[6] + long[6]) and eq == pytest.approx(10000 + realized)


def test_funding_lowers_a_long_and_raises_a_short_by_the_recorded_rate(conn):
    rates(conn, SHORT, (-1, 0.0005))
    rates(conn, LONG, (-1, -0.0004))
    run(conn, BOOKS, NOW)
    # two settlements while held (the one before the entry is not charged): a short receives, a long pays
    rates(conn, SHORT, (8, 0.0005), (16, 0.0003))
    rates(conn, LONG, (8, -0.0004), (16, 0.0002))
    run(conn, BOOKS, LATER)  # flat prices: the profit is the fees and the funding
    got = positions(conn)
    short_fees = 0.5 + 10 * 100.2 * 5 / 1e4
    long_fees = 0.5 + (1000 / 50.1) * 50.0 * 5 / 1e4
    assert got[f"okx:{SHORT}"][6] == pytest.approx(10 * (100.0 - 100.2) - short_fees + 1000 * (0.0005 + 0.0003))
    assert got[f"okx:{LONG}"][6] == pytest.approx((1000 / 50.1) * (50.0 - 50.1) - long_fees - 1000 * (-0.0004 + 0.0002))
    d = conn.execute("SELECT sizing FROM decisions WHERE action = 'exit' AND instrument = %s", (f"okx:{SHORT}",)).fetchone()
    assert d[0]["funding"] == pytest.approx(-1000 * 0.0008)


def test_a_stale_funding_rate_or_a_stopped_account_takes_no_entry(conn):
    rates(conn, SHORT, (-20, 0.0005))
    run(conn, BOOKS, NOW)
    assert not positions(conn)
    rates(conn, SHORT, (-1, 0.0005))
    conn.execute("INSERT INTO watch (bot, checked_at, seen_at, stopped_at) VALUES (%s, now(), now(), now())", (ACCOUNT,))
    out = run(conn, BOOKS, NOW)
    assert out["stopped"] == [ACCOUNT] and not positions(conn)


def test_no_fresh_quote_is_idle_and_nothing_trades(conn):
    rates(conn, SHORT, (-1, 0.0005))
    run(conn, BOOKS, NOW, quoted=NOW - dt.timedelta(hours=1))
    assert not positions(conn)


def test_the_module_has_no_order_call():
    import inspect
    assert "create_order" not in inspect.getsource(futures)


def test_a_day_whose_run_failed_on_the_database_gets_one_pass_at_the_next_hourly_run(conn):
    """05:35 failed with the database down, so nothing marked; the 06:35 run passes once, 07:35 skips, the next day is
    due."""
    day = dt.datetime(2026, 12, 13, 5, 35, tzinfo=dt.timezone.utc)
    run(conn, BOOKS, day - dt.timedelta(days=1))
    assert not futures.passed_today(conn, day)
    run(conn, BOOKS, day + dt.timedelta(hours=1))
    assert futures.passed_today(conn, day + dt.timedelta(hours=2))
    assert not futures.passed_today(conn, day + dt.timedelta(days=1))


def test_check_due_exits_skip_after_todays_pass_and_fails_with_the_database_down(conn, monkeypatch):
    import contextlib

    import psycopg

    from lab.core.consts import SKIP

    monkeypatch.setattr(futures, "connect", lambda **kw: contextlib.nullcontext(conn))
    assert futures.main(["--check-due"]) == 0
    run(conn, BOOKS, dt.datetime.now(dt.timezone.utc))
    assert futures.main(["--check-due"]) == SKIP

    def down(**kw):
        raise psycopg.OperationalError("connection timeout expired")
    monkeypatch.setattr(futures, "connect", down)
    with pytest.raises(psycopg.OperationalError):
        futures.main(["--check-due"])


# The trend family: daily closes from the same fake client, long above 0, short below, reversed on a flip.
import pandas as pd  # noqa: E402

TREND = {"signal": "ewmac", "fast": 16, "stake": 1000.0, "max_open": 8}
TREND_ACCOUNT = futures.account_of("trend", futures.variant_of(TREND))
UP, DOWN = [100.0 * 1.01 ** i for i in range(200)], [100.0 * 0.99 ** i for i in range(200)]


def daily(prices, last=NOW - dt.timedelta(hours=12)):
    return pd.Series(prices, index=[last - dt.timedelta(days=len(prices) - 1 - i) for i in range(len(prices))])


class TrendTickers(Tickers):
    def __init__(self, books, at, closes):
        super().__init__(books, at)
        self.daily = closes

    def closes(self, symbols, days, now):
        return {("okx", s): c for s, c in self.daily.items() if s in symbols.get("okx", [])}


def trend_cfg(families=None, **over):
    c = cfg(**over)
    c["families"] = families or {"trend": TREND}
    return c


def trend_run(conn, books, closes, now, families=None):
    return futures.run_pass(conn, trend_cfg(families), TrendTickers(books, now, closes), now)


def test_a_rising_swap_opens_a_long_and_a_falling_one_a_short(conn):
    rates(conn, SHORT, (-1, 0.0))   # the universe is the swaps with recorded funding; no threshold applies
    rates(conn, LONG, (-1, 0.0))
    out = trend_run(conn, BOOKS, {SHORT: daily(DOWN), LONG: daily(UP)}, NOW)
    assert out["accounts"][TREND_ACCOUNT]["entries"] == 2
    got = positions(conn)
    assert tuple(got[f"okx:{SHORT}"][:3]) == ("short", pytest.approx(10), 100.0)
    assert got[f"okx:{LONG}"][0] == "long" and got[f"okx:{LONG}"][2] == 50.1
    d = conn.execute("SELECT rule, inputs FROM decisions WHERE action = 'enter' AND instrument = %s",
                     (f"okx:{LONG}",)).fetchone()
    assert d[0].startswith("trend: long a swap whose EWMAC(16,64)")
    assert {i["name"] for i in d[1]} >= {"daily_close", "trend_forecast"}


def test_a_flip_closes_the_position_with_funding_and_opens_the_other_side(conn):
    rates(conn, LONG, (-1, 0.0))
    trend_run(conn, BOOKS, {LONG: daily(UP)}, NOW)
    rates(conn, LONG, (8, 0.0004), (16, 0.0002))  # a long pays both settlements
    out = trend_run(conn, {LONG: (52.0, 52.1)}, {LONG: daily(UP + DOWN[:120])[-200:]}, LATER)
    assert out["accounts"][TREND_ACCOUNT] == {"exits": 1, "entries": 1, "no_cash": 0, "capped": 0}
    rows = conn.execute("SELECT side, price, profit, exit_reason FROM paper_orders ORDER BY id").fetchall()
    m = 1000 / 50.1
    assert rows[0][0] == "long" and rows[0][3] == "forecast left the held side"
    assert rows[0][2] == pytest.approx(m * (52.0 - 50.1) - 0.5 - m * 52.0 * 5 / 1e4 - 1000 * 0.0006)
    assert rows[1][:2] == ("short", 52.0) and rows[1][2] is None


def test_a_held_side_stays_and_a_stale_close_neither_enters_nor_exits(conn):
    rates(conn, LONG, (-1, 0.0))
    rates(conn, SHORT, (-1, 0.0))
    trend_run(conn, BOOKS, {LONG: daily(UP)}, NOW)
    out = trend_run(conn, BOOKS, {LONG: daily(DOWN, NOW - dt.timedelta(days=3)), SHORT: daily(DOWN, NOW - dt.timedelta(days=3))},
                    LATER)
    assert out["accounts"][TREND_ACCOUNT]["exits"] == 0 and out["accounts"][TREND_ACCOUNT]["entries"] == 0
    out = trend_run(conn, BOOKS, {LONG: daily(UP)}, NOW + dt.timedelta(hours=1))
    assert out["accounts"][TREND_ACCOUNT]["exits"] == 0 and len(positions(conn)) == 1


def test_a_retired_trend_account_flattens(conn):
    rates(conn, LONG, (-1, 0.0))
    trend_run(conn, BOOKS, {LONG: daily(UP)}, NOW)
    out = trend_run(conn, BOOKS, {LONG: daily(UP)}, LATER, families={"funding": PARAMS})
    assert out["retired"] == [TREND_ACCOUNT] and out["accounts"][TREND_ACCOUNT]["exits"] == 1
    assert positions(conn)[f"okx:{LONG}"][4] is not None


def test_trend_takes_the_strongest_forecasts_up_to_its_max_open(conn):
    rates(conn, SHORT, (-1, 0.0))
    rates(conn, LONG, (-1, 0.0))
    one = {**TREND, "max_open": 1}
    acc = futures.account_of("trend", futures.variant_of(one))
    out = trend_run(conn, BOOKS, {SHORT: daily([100.0 * 0.97 ** i for i in range(200)]), LONG: daily(UP)}, NOW,
                    families={"trend": one})
    assert out["accounts"][acc] == {"exits": 0, "entries": 1, "no_cash": 0, "capped": 1}


def test_breakout_and_ewmac_forecasts_have_the_trend_sign_and_need_history():
    for p in ({"signal": "breakout", "lookback": 20}, {"signal": "ewmac", "fast": 32}):
        assert futures.forecast_of(p, daily(UP)) > 0 > futures.forecast_of(p, daily(DOWN))
        assert futures.forecast_of(p, daily(UP[:5])) is None
    assert futures.rule_of("trend", {"signal": "breakout", "lookback": 80, "stake": 200.0, "max_open": 45}).startswith(
        "trend: long a swap whose close in its 80-day high-low range")


def test_the_configured_league_has_at_least_two_trend_variants_beside_funding():
    fams = [f for _, f, _ in futures.league_of(futures.load_config())]
    assert fams.count("trend") >= 2 and "funding" in fams
    c = futures.load_config()
    trend = [p for _, f, p in futures.league_of(c) if f == "trend"]
    assert {p["signal"] for p in trend} == {"breakout", "ewmac"}
    for p in trend:  # every swap of a full book fits the account's cash, fees included
        assert p["max_open"] * p["stake"] * (1 + c["paper"]["taker_bps"] / 1e4) <= c["paper"]["capital"]


def test_closes_keeps_only_complete_daily_candles_and_skips_a_swap_that_fails():
    day = 86_400_000
    start = int((NOW - dt.timedelta(days=2)).replace(hour=0).timestamp() * 1000)

    class Ex:
        def fetch_ohlcv(self, s, tf, limit):
            if s == "BAD/USDT:USDT":
                raise RuntimeError("delisted")
            return [[start + i * day, 0, 0, 0, 10.0 + i, 0] for i in range(3)]  # the third opened today

    t = futures.Tickers.__new__(futures.Tickers)
    t.ex = {"okx": Ex()}
    got = t.closes({"okx": [LONG, "BAD/USDT:USDT"]}, 200, NOW)
    assert list(got) == [("okx", LONG)] and list(got[("okx", LONG)]) == [10.0, 11.0]


def test_quotes_read_bids_and_asks_where_the_bulk_ticker_has_none():
    """kucoinfutures' fetch_tickers has no bid, ask or timestamp, so the league had no kucoin quote until it read
    fetch_bids_asks; okx has no bids-asks call and its tickers carry them."""
    ts = int(NOW.timestamp() * 1000)
    full = {LONG: {"bid": 50.0, "ask": 50.1, "timestamp": ts}}

    class Kucoin:
        has = {"fetchBidsAsks": True}

        def fetch_tickers(self, names):
            return {LONG: {"bid": None, "ask": None, "timestamp": None}}

        def fetch_bids_asks(self, names):
            return full

    class Okx:
        has = {"fetchBidsAsks": None}

        def fetch_tickers(self, names):
            return full

    t = futures.Tickers.__new__(futures.Tickers)
    t.ex = {"kucoin": Kucoin(), "okx": Okx()}
    got = t.quotes({"kucoin": [LONG], "okx": [LONG]})
    assert got[("kucoin", LONG)] == got[("okx", LONG)] == Quote(50.0, 50.1, NOW)
