"""lab/system/prices.py: two calendars, finished closes only, a changed past close refetched whole, funding per day."""

import datetime as dt

from lab.futures import funding
from lab.inputs import calls
from lab.system import prices
from lab.system.instruments import Instrument, Registry, load_registry

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 31, 18, 0, tzinfo=UTC)  # 13:00 in New York: the 31st's ETF bar is not final yet
SPY = Instrument("SPY", "etf", "equity", "alpaca", "SPY", 252, True, 2, 0.001)
BTC = Instrument("BTC", "crypto", "crypto", "okx", "BTC/USDT:USDT", 365, True, 6, 0.0001, funding_assumed=0.10)
ETH = Instrument("ETH", "crypto", "crypto", "okx", "ETH/USDT:USDT", 365, True, 6, 0.01, funding_assumed=0.10)
REG = Registry({"SPY": SPY, "BTC": BTC, "ETH": ETH}, {"equity": 1.0, "crypto": 1.0})


def days(start: dt.date, end: dt.date, weekdays_only=False) -> list[dt.date]:
    out, d = [], start
    while d <= end:
        if not weekdays_only or d.weekday() < 5:
            out.append(d)
        d += dt.timedelta(days=1)
    return out


class FakeAlpaca:
    def __init__(self):
        self.history = {"SPY": {d: 500.0 + i for i, d in enumerate(days(dt.date(2026, 12, 1), dt.date(2026, 12, 31), True))}}
        self.calls = []

    def closes(self, symbols, start, end=None):
        self.calls.append((tuple(symbols), start))
        return {s: sorted((d, c) for d, c in self.history[s].items() if d >= start) for s in symbols}


class FakeOkx:
    def __init__(self, broken=()):
        self.history = {s: {d: 100.0 + i for i, d in enumerate(days(dt.date(2026, 12, 1), dt.date(2026, 12, 31)))}
                        for s in ("BTC/USDT:USDT", "ETH/USDT:USDT")}
        self.broken, self.calls = set(broken), []

    def daily_closes(self, symbol, since):
        self.calls.append((symbol, since))
        if symbol in self.broken:
            raise RuntimeError("throttled")
        return [(prices.day_ms(d), c) for d, c in sorted(self.history[symbol].items())
                if since is None or prices.day_ms(d) >= since]


def run(conn, alpaca, okx, now=NOW, registry=REG):
    return prices.collect_prices(conn, registry, alpaca, lambda venue: okx, now, 2)


def rows(conn, name):
    return conn.execute("SELECT day, close, final_at, funding FROM instrument_prices WHERE instrument = %s "
                        "ORDER BY day", (name,)).fetchall()


def test_first_run_stores_finished_closes_on_two_calendars(conn):
    assert run(conn, FakeAlpaca(), FakeOkx()) == []
    spy, btc = rows(conn, "SPY"), rows(conn, "BTC")
    assert spy[0][0] == dt.date(2026, 12, 1) and spy[-1][0] == dt.date(2026, 12, 30)  # the 31st settles at 18:00 ET
    assert spy[-1][2] == dt.datetime(2026, 12, 30, 21, 0, tzinfo=UTC)  # 16:00 New York
    assert btc[-1][0] == dt.date(2026, 12, 30)  # the 31st's UTC day is still open
    assert btc[-1][2] == dt.datetime(2026, 12, 31, 0, 0, tzinfo=UTC)
    assert len(btc) == 30 and all(r[3] is None for r in spy + btc)


def test_a_later_run_reads_only_the_overlap_and_appends(conn):
    alpaca, okx = FakeAlpaca(), FakeOkx()
    run(conn, alpaca, okx)
    alpaca.calls.clear(), okx.calls.clear()
    assert run(conn, alpaca, okx, now=NOW + dt.timedelta(days=1)) == []
    assert alpaca.calls == [(("SPY",), dt.date(2026, 12, 30) - dt.timedelta(days=prices.OVERLAP_DAYS))]
    assert okx.calls[0] == ("BTC/USDT:USDT", prices.day_ms(dt.date(2026, 12, 30) - dt.timedelta(days=prices.OVERLAP_DAYS)))
    assert rows(conn, "SPY")[-1][0] == rows(conn, "BTC")[-1][0] == dt.date(2026, 12, 31)


def test_a_changed_past_close_refetches_the_whole_history(conn, capsys):
    alpaca, okx = FakeAlpaca(), FakeOkx()
    run(conn, alpaca, okx)
    # a dividend: Alpaca re-adjusts every earlier close, and its oldest bar is gone from the adjusted series
    alpaca.history["SPY"] = {d: c * 0.99 for d, c in alpaca.history["SPY"].items() if d > dt.date(2026, 12, 1)}
    alpaca.calls.clear()
    assert run(conn, alpaca, okx) == []
    assert alpaca.calls[-1] == (("SPY",), prices.ETF_FROM)
    spy = rows(conn, "SPY")
    assert spy[0][0] == dt.date(2026, 12, 2) and spy[0][1] == 501.0 * 0.99  # replaced, not merged
    assert "SPY: 4 stored closes changed at the source (2026-12-25 to 2026-12-30)" in capsys.readouterr().out


def test_a_planted_change_in_the_store_refetches_and_an_unchanged_one_does_not(conn):
    okx = FakeOkx()
    run(conn, FakeAlpaca(), okx)
    okx.calls.clear()
    run(conn, FakeAlpaca(), okx)
    assert all(since is not None for _, since in okx.calls)  # control: nothing changed, nothing refetched
    conn.execute("UPDATE instrument_prices SET close = 1 WHERE instrument = 'BTC' AND day = '2026-12-28'")
    conn.execute("UPDATE instrument_prices SET close = 1 WHERE instrument = 'BTC' AND day = '2026-12-02'")
    okx.calls.clear()
    run(conn, FakeAlpaca(), okx)
    assert okx.calls[-1] == ("BTC/USDT:USDT", None)
    assert ("ETH/USDT:USDT", None) not in okx.calls
    assert dict((d, c) for d, c, _, _ in rows(conn, "BTC"))[dt.date(2026, 12, 2)] == 101.0  # an old day restored too


def test_funding_is_summed_per_utc_day_and_a_late_settlement_is_counted_next_run(conn):
    def settle(day, hour, rate):
        conn.execute("INSERT INTO funding_rates (exchange, pair, ts, rate) VALUES ('okx', 'BTC/USDT:USDT', %s, %s)",
                     (dt.datetime.combine(day, dt.time(hour), UTC), rate))
    d = dt.date(2026, 12, 29)
    settle(d, 0, 0.0001), settle(d, 8, 0.0002)
    run(conn, FakeAlpaca(), FakeOkx())
    by_day = {r[0]: r[3] for r in rows(conn, "BTC")}
    assert by_day[d] == 0.0001 + 0.0002 and by_day[dt.date(2026, 12, 28)] is None
    settle(d, 16, 0.0003)
    run(conn, FakeAlpaca(), FakeOkx())
    assert {r[0]: r[3] for r in rows(conn, "BTC")}[d] == 0.0001 + 0.0002 + 0.0003
    assert {r[3] for r in rows(conn, "ETH") + rows(conn, "SPY")} == {None}


def test_one_failing_swap_fails_alone_and_a_failed_refetch_keeps_its_rows(conn):
    run(conn, FakeAlpaca(), FakeOkx())
    conn.execute("UPDATE instrument_prices SET close = 1 WHERE instrument = 'ETH' AND day = '2026-12-29'")
    okx = FakeOkx()
    real = okx.daily_closes

    def refetch_fails(symbol, since):
        if symbol == "ETH/USDT:USDT" and since is None:
            raise RuntimeError("throttled")
        return real(symbol, since)
    okx.daily_closes = refetch_fails
    failed = run(conn, FakeAlpaca(), okx)
    assert failed == ["ETH: RuntimeError: throttled"]
    assert len(rows(conn, "ETH")) == 30 and len(rows(conn, "BTC")) == 30


def test_no_alpaca_keys_fails_the_etfs_and_still_writes_the_coins(conn):
    failed = run(conn, None, FakeOkx(broken={"ETH/USDT:USDT"}))
    assert failed == ["SPY: RuntimeError: no ALPACA_PAPER_KEY_ID and ALPACA_PAPER_SECRET_KEY",
                      "ETH: RuntimeError: throttled"]
    assert rows(conn, "SPY") == [] and len(rows(conn, "BTC")) == 30


def test_a_candle_off_the_utc_day_is_refused(conn):
    okx = FakeOkx()
    okx.daily_closes = lambda symbol, since: [(prices.day_ms(dt.date(2026, 12, 1)) - 8 * 3_600_000, 1.0)]
    failed = run(conn, FakeAlpaca(), okx)
    assert len(failed) == 2 and "not on a UTC day" in failed[0]


def test_every_registry_venue_has_a_price_source_and_funding_reads_the_registry():
    reg = load_registry()
    assert {i.venue for i in reg.instruments.values()} <= {prices.ETF_VENUE, *prices.PRICE_CCXT}
    assert funding.swaps_of("okx") == [i.symbol for i in reg.instruments.values() if i.venue == "okx"]
    assert len(funding.swaps_of("okx")) == 10 and funding.swaps_of("kucoin") == []
    assert funding.swap_venues() == ["okx"]


def test_an_etf_close_is_final_at_16_new_york():
    assert calls.close_at(dt.date(2026, 7, 1)).astimezone(UTC).hour == 20  # summer time
    assert calls.close_at(dt.date(2026, 12, 1)).astimezone(UTC).hour == 21
