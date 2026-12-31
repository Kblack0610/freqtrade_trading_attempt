import datetime as dt
import math

from lab.core import config as core_config
from lab.crypto import diagnostics
from lab.families import generate
from lab.tests.candles import synthetic_candles

DAY = dt.date(2026, 12, 1)


def test_a_check_is_in_band_out_of_band_or_unknown():
    assert diagnostics.row("x", 1.0, 0.5, 1.5)["ok"] is True
    assert diagnostics.row("x", 2.0, 0.5, 1.5)["ok"] is False
    assert diagnostics.row("x", 0.1, 0.5, None)["ok"] is False
    assert diagnostics.row("x", 99.0, 0.5, None)["ok"] is True
    assert diagnostics.row("x", None, 0.5, 1.5)["ok"] is None
    assert diagnostics.row("x", math.nan, None, None)["ok"] is None


def venue(tmp_path) -> dict:
    out = {}
    for i, pair in enumerate(("BTC/USD", "ETH/USD")):
        path = tmp_path / f"{pair.replace('/', '_')}-1d.feather"
        synthetic_candles(dt.datetime(2025, 1, 1), dt.datetime(2026, 12, 1), "1D", seed=i).to_feather(path)
        out[pair] = path
    return out


def test_the_nightly_writes_five_checks_per_system_strategy_and_venue_and_replaces_its_own_date(conn, tmp_path):
    names = sorted(generate.system_names())
    name = names[0]
    for i in range(120):
        conn.execute("INSERT INTO strategy_daily (strategy, exchange, day, ret, pnl, trades) VALUES (%s, 'binanceus', %s, %s, 0, 0)",
                     (name, DAY - dt.timedelta(days=i), 0.01 if i % 2 else -0.01))
    conn.execute("INSERT INTO strategy_windows (strategy, exchange, win, days, trades, turnover, cost_sr) "
                 "VALUES (%s, 'binanceus', '365d', 365, 40, 20, 0.5)", (name,))
    cfg = core_config.load_config()
    got = diagnostics.run(conn, {"binanceus": venue(tmp_path)}, cfg, DAY)
    assert got["diagnostics"] == 5 * len(names)
    rows = {d: (v, ok) for d, v, ok in conn.execute(
        "SELECT diagnostic, value, ok FROM system_diagnostics WHERE strategy = %s AND as_of = %s", (name, DAY))}
    assert set(rows) == {"realised_vol", "forecast_abs", "turnover", "cost_sr", "min_position"}
    assert rows["cost_sr"] == (0.5, False), "0.5 SR of cost is past the speed limit"
    assert rows["turnover"][1] is False, "so is the turnover that pays it"
    assert rows["realised_vol"][0] > 0 and rows["forecast_abs"][0] > 0 and rows["min_position"][0] > 0
    assert got["diagnostics_failing"] >= 2
    diagnostics.run(conn, {"binanceus": venue(tmp_path)}, cfg, DAY)
    assert conn.execute("SELECT count(*) FROM system_diagnostics").fetchone()[0] == 5 * len(names)


def test_a_negative_cost_is_a_broken_fee_and_fails():
    low, high = 0.0, 0.13
    assert diagnostics.row("cost_sr", 0.05, low, high)["ok"] is True
    assert diagnostics.row("cost_sr", -144.2, low, high)["ok"] is False
