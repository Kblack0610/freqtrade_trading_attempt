"""Generated strategy families: files current, every strategy loadable by
name, and no lookahead on synthetic prices through the same check the nightly analysis runs."""

import datetime as dt
import pkgutil
import sys
import tomllib
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from lab.families import generate
from lab.crypto.flow_matrix import synthetic_candles

LAB = Path(__file__).resolve().parents[1]
FAMILIES = LAB / "families"
ACTIVE = LAB.parent / "user_data" / "strategies"
SYSTEM = ACTIVE / "system"
PLANTED = LAB / "tests" / "fixtures" / "strategies"


def test_every_family_file_is_what_the_generator_writes():
    assert {f.name for f in generate.families()} == {"system"}
    for fam in generate.families():
        assert generate.stale(fam) == [], f"rerun python lab/families/generate.py ({fam.name})"


def test_every_family_strategy_loads_by_name():
    """freqtrade finds a strategy by name only in a file containing `class <Name>(`; this is the load
    a backtest does, which list-strategies alone does not prove."""
    from lab.crypto import analyze
    from freqtrade.configuration import Configuration
    from freqtrade.resolvers import StrategyResolver

    base = Configuration.from_files([str(p) for p in analyze.config_files(analyze.BIAS_EXCHANGE)])
    for fam in generate.families():
        timeframe = {name: tf for name, _, _, tf, _ in generate.rungs(tomllib.loads((fam / "family.toml").read_text()))}
        assert {f.stem for f in fam.glob("*.py")} == timeframe.keys(), fam.name
        for name, tf in sorted(timeframe.items()):
            # A fresh copy each time: the resolver writes the strategy's timeframe and exit into the config,
            # where they would override the next strategy's own.
            s = StrategyResolver.load_strategy({**base, "strategy_path": str(fam), "strategy": name})
            assert s.timeframe == tf and s.can_short is False and -1 < s.stoploss < 0, name


def test_no_lab_module_shadows_an_installed_one():
    """A module run as a script (`python /repo/lab/crypto/<module>.py`) puts its own directory first on sys.path, and
    the image's PYTHONPATH=/repo puts the lab and web packages ahead of site-packages, so no name in lab/ or in any of
    its package directories may be an installed one."""
    dirs = [LAB, *(p for p in LAB.iterdir() if (p / "__init__.py").is_file() and p.name != "tests")]
    lab = {p.stem for d in dirs for p in d.glob("*.py")} | {p.name for d in dirs for p in d.iterdir()
                                                             if p.is_dir() and not p.name.startswith(("_", "."))}
    lab -= {"__init__", "__main__"}
    repo = {"lab", "web"}
    installed = {m.name for m in pkgutil.iter_modules([p for p in sys.path if p and Path(p).resolve() not in (LAB, LAB.parent)])}
    assert (lab | repo) & (installed | set(sys.stdlib_module_names)) == set()


@pytest.fixture
def bias_data(tmp_path, monkeypatch):
    from lab.crypto import analyze

    now = dt.datetime.now(dt.timezone.utc).replace(minute=0, second=0, microsecond=0)
    data = tmp_path / "data" / analyze.BIAS_EXCHANGE
    data.mkdir(parents=True)
    # BTC plus two coins on other seeds. Each timeframe reaches back over its lookahead window and a 400-candle
    # startup; each ends at its last closed candle.
    for seed, coin in ((11, "BTC"), (12, "ETH"), (13, "SOL")):
        for tf, freq in (("5m", "5min"), ("15m", "15min"), ("1h", "h"), ("4h", "4h"), ("1d", "D")):
            step = pd.tseries.frequencies.to_offset(freq)
            end = pd.Timestamp(now).floor(freq) - step
            start = (end - pd.Timedelta(days=analyze.lookahead_days(tf) + 30) - 400 * step).floor(freq)
            synthetic_candles(start, end, freq, seed).to_feather(data / f"{coin}_USD-{tf}.feather")
    # The rest of the venue's whitelist on 1d only, at a coin's daily volatility (3.5%, about 0.67 a year): the
    # system holds a daily trend for months, and its cost filter drops a pair at 1.2% a day, so the three coins above
    # give it too few trades for the check's minimum of 10. start, end, freq and tf are the loop's 1d pass.
    for seed, coin in enumerate(("XRP", "ADA", "DOGE", "LINK", "LTC", "AVAX", "DOT"), start=14):
        synthetic_candles(start, end, freq, seed, vol=0.035).to_feather(data / f"{coin}_USD-{tf}.feather")
    monkeypatch.setattr(analyze, "RESULTS", tmp_path)
    return analyze


@pytest.mark.parametrize("strategy, folder, biased", [
    ("SystemD", SYSTEM, False),
    ("PlantedLookahead", PLANTED, True),  # the control: the same check on the same data must catch it
])
def test_the_nightly_lookahead_check_on_synthetic_prices(bias_data, strategy, folder, biased):
    res = bias_data.bias_one("lookahead", strategy, str(folder))
    assert res.get("error") is None, res
    assert res["has_bias"] is biased and res["detail"]["signals"] > 0, res


def test_a_slow_timeframe_gets_a_lookahead_window_of_enough_candles():
    from lab.crypto import analyze

    assert [analyze.lookahead_days(tf) for tf in ("5m", "1h", "4h", "1d")] == [120, 120, 150, 900]


ACTIVE_FAMILIES = [f for f in generate.families() if f.parent == ACTIVE]


def test_every_active_family_member_is_discovered():
    """Switched on means scanned: the nightly analysis finds every rung of every family under user_data/strategies."""
    from lab.crypto import analyze

    assert {f.name for f in ACTIVE_FAMILIES} == {"system"}
    discovered = {s["name"]: s for s in analyze.Cli().discover()}
    for fam in ACTIVE_FAMILIES:
        expected = {p.stem for p in fam.glob("*.py")}
        assert expected <= discovered.keys(), fam.name
        assert all(discovered[name]["load_error"] is None for name in expected), fam.name
        assert not (FAMILIES / fam.name).exists()


@pytest.mark.parametrize("family", ACTIVE_FAMILIES, ids=lambda p: p.name)
def test_each_active_family_member_is_a_trial_even_with_no_trades(conn, monkeypatch, family):
    from lab.crypto import analyze, confidence

    names = {p.stem for p in family.glob("*.py")}
    assert names
    conn.execute("TRUNCATE trials")
    monkeypatch.setattr(analyze, "EXCHANGES", ["binanceus", "okx"])
    monkeypatch.setattr(analyze, "daily_close", lambda coin: pd.Series(dtype=float))
    for name in names:
        conn.execute("INSERT INTO strategies (name, file, file_hash) VALUES (%s, %s, 'test')",
                     (name, str(family / f"{name}.py")))
        for venue in analyze.EXCHANGES:
            conn.execute(
                "INSERT INTO backtest_chunks (strategy, exchange, chunk_start, chunk_end, cache_key, ok, "
                "bt_start, bt_end, trades, start_balance, final_balance) "
                "VALUES (%s, %s, '2026-01-01', '2026-02-01', 'test', true, "
                "'2026-01-01', '2026-02-01', 0, 1000, 1000)", (name, venue))
    assert analyze.derive(conn)["series"] == len(names) * len(analyze.EXCHANGES)
    assert conn.execute("SELECT max(trades) FROM strategy_windows").fetchone()[0] == 0
    expected = {(name, venue, "as-is") for name in names for venue in analyze.EXCHANGES}
    assert confidence.register(conn) == len(expected)
    assert set(conn.execute("SELECT strategy, exchange, variant FROM trials").fetchall()) == expected
    assert confidence.register(conn) == len(expected)
    conn.execute("DELETE FROM strategy_windows")
    conn.execute("DELETE FROM strategies")
    assert confidence.register(conn) == len(expected)


def test_the_system_takes_its_multipliers_from_the_book_and_its_config_from_its_family():
    from lab.crypto import analyze, bot

    cfg = tomllib.loads((SYSTEM / "family.toml").read_text())
    assert generate.multipliers(cfg) == (1.10, 1.33)  # Table 19 FDM; App D IDM on 0.7 x the measured price correlation
    assert bot.strategy_configs(analyze.USER_DATA, "SystemD") == [SYSTEM / "config.json"]
    assert bot.strategy_configs(analyze.USER_DATA, "DevilStra") == []
    assert analyze.config_files(analyze.BIAS_EXCHANGE, "SystemD")[-1] == SYSTEM / "config.json"
    assert '"max_open_trades": 10' in (SYSTEM / "SystemD.py").read_text()  # embedded, so a config change reruns it
