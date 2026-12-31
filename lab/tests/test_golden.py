"""The determinism proof under lab/crypto/reproduce.py: one strategy backtested twice on fixed candles gives the same
trades byte for byte, and one changed candle changes both its candle digest and the trades, which the
reproduce check reports as a mismatch. Runs real freqtrade backtests, so it needs the trader image."""

import datetime as dt

import pytest

pytest.importorskip("freqtrade")

from lab import metrics  # noqa: E402
from lab.crypto import analyze, reproduce, walkforward  # noqa: E402
from lab.tests.test_analyze import REPO  # noqa: E402
from lab.tests.candles import synthetic_candles  # noqa: E402

EX = "binanceus"
START, END = dt.date(2026, 1, 10), dt.date(2026, 2, 25)
STRATEGY = '''
from freqtrade.strategy import IStrategy


class GoldenCross(IStrategy):
    INTERFACE_VERSION = 3
    timeframe = "1h"
    minimal_roi = {"0": 0.02}
    stoploss = -0.03
    startup_candle_count = 30

    def populate_indicators(self, df, metadata):
        df["fast"] = df["close"].rolling(5).mean()
        df["slow"] = df["close"].rolling(20).mean()
        return df

    def populate_entry_trend(self, df, metadata):
        df.loc[(df["fast"] > df["slow"]) & (df["fast"].shift(1) <= df["slow"].shift(1)), "enter_long"] = 1
        return df

    def populate_exit_trend(self, df, metadata):
        df.loc[(df["fast"] < df["slow"]) & (df["fast"].shift(1) >= df["slow"].shift(1)), "exit_long"] = 1
        return df
'''


@pytest.fixture
def golden(tmp_path, monkeypatch):
    monkeypatch.setattr(analyze, "USER_DATA", REPO / "user_data")
    monkeypatch.setattr(analyze, "RESULTS", tmp_path)
    data = tmp_path / "data" / EX
    data.mkdir(parents=True)
    utc = dt.timezone.utc
    candles = synthetic_candles(dt.datetime(2026, 1, 1, tzinfo=utc), dt.datetime(2026, 3, 1, tzinfo=utc), "h")
    candles.to_feather(data / "BTC_USD-1h.feather")
    # the daily closes an open position is marked at (analyze.daily_closes), fetched beside every timeframe
    candles.groupby(candles["date"].dt.normalize())["close"].last().reset_index().to_feather(data / "BTC_USD-1d.feather")
    strategies = tmp_path / "strategies"
    strategies.mkdir()
    (strategies / "GoldenCross.py").write_text(STRATEGY)
    return data / "BTC_USD-1h.feather", strategies


def backtest(strategies) -> dict:
    res = analyze.Cli().backtest("GoldenCross", EX, START, END, strategy_path=strategies)
    assert res["ok"], res["error"]
    return res


def as_bytes(res: dict) -> bytes:
    return res["trades"][analyze.TRADE_COLS].to_csv(index=False, float_format="%.17g").encode()


def nudge_first_entry(feather, strategies):
    """Raise the open of the candle the first trade fills on: its signal is unchanged, its fill price is not."""
    import pandas as pd

    df = pd.read_feather(feather)
    first = backtest(strategies)["trades"]["open_date"].min()
    i = df.index[df["date"] == first][0]
    df.loc[i, "open"] *= 1.001
    df.loc[i, "high"] = max(df.loc[i, "high"], df.loc[i, "open"])
    df.to_feather(feather)
    return first.date()


def test_the_same_backtest_twice_gives_the_same_trades_byte_for_byte(golden):
    _, strategies = golden
    a, b = backtest(strategies), backtest(strategies)
    assert len(a["trades"]) >= 5
    assert as_bytes(a) == as_bytes(b)
    assert a["final_balance"] == b["final_balance"]
    assert reproduce.trade_rows(a["trades"][analyze.TRADE_COLS].itertuples(index=False)) == \
        reproduce.trade_rows(b["trades"][analyze.TRADE_COLS].itertuples(index=False))


def test_one_changed_candle_changes_its_digest_and_the_trades(golden):
    feather, strategies = golden
    before, days = backtest(strategies), analyze.candle_digests(EX, "1h", by="day")
    day = nudge_first_entry(feather, strategies)
    after, days_after = backtest(strategies), analyze.candle_digests(EX, "1h", by="day")
    assert [d for d in days if days[d] != days_after[d]] == [day]
    assert analyze.span_digest(days, START, END) != analyze.span_digest(days_after, START, END)
    assert analyze.span_digest(days, day + dt.timedelta(days=1), END) == analyze.span_digest(days_after, day + dt.timedelta(days=1), END)
    assert as_bytes(before) != as_bytes(after)


def test_reproduce_reports_the_changed_candle_as_a_mismatch(golden, conn):
    feather, strategies = golden

    class Runner(analyze.Cli):
        def backtest(self, strategy, exchange, start, end, overlay=None, strategy_path=None):
            return super().backtest(strategy, exchange, start, end, overlay, strategy_path=strategies)

    task = {"strategy": "GoldenCross", "exchange": EX, "start": START, "end": END, "key": "k", "attempts": 0, "candles": "c"}
    analyze.store_chunk(conn, task, backtest(strategies), None)
    cid, final = conn.execute("SELECT id, final_balance FROM backtest_chunks").fetchone()
    chunk = {"id": cid, "strategy": "GoldenCross", "exchange": EX, "start": START, "end": END, "final_balance": final}
    assert reproduce.check_chunk(conn, Runner(), chunk) == {"diff": []}
    nudge_first_entry(feather, strategies)
    assert reproduce.check_chunk(conn, Runner(), chunk)["diff"][0].startswith("trades:")


def test_a_walkforward_fold_runs_real_hyperopt_with_its_sampler_and_times_each_step(golden, monkeypatch):
    """GoldenCross declares no parameters, so it tunes ROI and stoploss only; an unknown sampler failing proves
    the fold's sampler reaches freqtrade."""
    _, strategies = golden
    monkeypatch.setattr(analyze, "REPO", strategies.parent)
    monkeypatch.setattr(walkforward, "EPOCHS_ROI", 8)
    monkeypatch.setattr(walkforward, "EARLY_STOP", 4)
    monkeypatch.setattr(walkforward, "MIN_TRADES", 1)
    fold = (dt.date(2026, 1, 3), dt.date(2026, 2, 10), dt.date(2026, 2, 28))
    monkeypatch.setattr(walkforward, "SAMPLERS", ["NoSuchSampler"])
    bad = walkforward.Cli().fold("GoldenCross", "strategies/GoldenCross.py", EX, fold, 7)
    assert not bad["ok"] and "NoSuchSampler" in bad["error"] and bad["hyperopt_s"] > 0
    monkeypatch.setattr(walkforward, "SAMPLERS", ["TPESampler"])
    res = walkforward.Cli().fold("GoldenCross", "strategies/GoldenCross.py", EX, fold, 7)
    assert res["ok"], res["error"]
    assert {"roi", "stoploss"} <= set(res["params"]) and not {"buy", "sell"} & set(res["params"])
    assert 4 <= res["epochs_run"] <= 8
    assert res["hyperopt_s"] > 0 and res["backtest_s"] > 0
    assert res["duration_s"] == pytest.approx(res["hyperopt_s"] + res["backtest_s"])


def test_hyperopt_with_the_same_random_state_tunes_the_same_parameters(golden, monkeypatch):
    """A fold's seed is its whole randomness: the same seed twice gives the same parameters, another seed does not,
    so a cached fold can be reproduced and a changed result means a changed input."""
    _, strategies = golden
    monkeypatch.setattr(analyze, "REPO", strategies.parent)
    monkeypatch.setattr(walkforward, "EPOCHS_ROI", 8)
    monkeypatch.setattr(walkforward, "EARLY_STOP", 0)  # off: freqtrade refuses --early-stop 0, so it is not passed
    monkeypatch.setattr(walkforward, "MIN_TRADES", 1)
    monkeypatch.setattr(walkforward, "SAMPLERS", ["TPESampler"])
    monkeypatch.setattr(walkforward.robustness, "run", lambda *a, **k: {})
    fold = (dt.date(2026, 1, 3), dt.date(2026, 2, 10), dt.date(2026, 2, 28))

    def params(seed: int) -> dict:
        res = walkforward.Cli().fold("GoldenCross", "strategies/GoldenCross.py", EX, fold, seed)
        assert res["ok"] and res["params"], res["error"]
        return res["params"]

    first = params(7)
    assert params(7) == first
    assert params(8) != first


def hyperopt_space(path) -> dict:
    """Each IStrategy class of a strategy file: its hyperopt parameters' ranges and defaults, loaded afresh."""
    import importlib.util

    from freqtrade.strategy import IStrategy
    from freqtrade.strategy.parameters import BaseParameter

    spec = importlib.util.spec_from_file_location(f"space_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return {name: {k: (repr(getattr(p, "opt_range", None)), repr(p.value)) for k, p in vars(cls).items()
                   if isinstance(p, BaseParameter)}
            for name, cls in vars(module).items() if isinstance(cls, type) and issubclass(cls, IStrategy)}


def test_a_strategy_draws_the_same_parameter_space_in_every_process():
    """The seed covers hyperopt, not a strategy that draws its own space at import: DevilStra drew its spell pot from
    the global random state, so each run tuned a different space and its cached fold could not reproduce."""
    import random

    from lab.tests.test_families import ACTIVE

    drawn = [p for p in sorted(ACTIVE.rglob("*.py")) if "random" in p.read_text(encoding="utf-8")]
    assert any(p.stem == "DevilStra" for p in drawn)
    for path in drawn:
        random.seed(1)
        first = hyperopt_space(path)
        random.seed(2)
        assert hyperopt_space(path) == first, path.name


RESIZED = '''
from freqtrade.strategy import IStrategy


class Resized(IStrategy):
    """Buys on the 12th day, adds on the 15th, sells half on the 20th, exits on the 35th, buys again on the 45th."""
    INTERFACE_VERSION = 3
    timeframe = "1h"
    minimal_roi = {"0": 100.0}
    stoploss = -0.99
    startup_candle_count = 0
    position_adjustment_enable = True

    def populate_indicators(self, df, metadata):
        return df

    def populate_entry_trend(self, df, metadata):
        df.loc[df["date"].dt.dayofyear.isin([12, 45]) & (df["date"].dt.hour == 0), "enter_long"] = 1
        return df

    def populate_exit_trend(self, df, metadata):
        df.loc[(df["date"].dt.dayofyear == 35) & (df["date"].dt.hour == 0), "exit_long"] = 1
        return df

    def custom_stake_amount(self, *args, **kwargs):
        return 200.0

    def adjust_trade_position(self, trade, current_time, *args, **kwargs):
        day, hour = current_time.timetuple().tm_yday, current_time.hour
        return {(15, 0): 100.0, (20, 0): -150.0}.get((day, hour))
'''


def test_marked_days_of_a_resized_position_end_at_freqtrades_own_balance(golden):
    import pandas as pd

    feather, strategies = golden
    (strategies / "Resized.py").write_text(RESIZED)
    res = analyze.Cli().backtest("Resized", EX, START, END, strategy_path=strategies)
    assert res["ok"], res["error"]
    t = res["trades"]
    assert len(t) == 2 and [len(o) for o in t["orders"]] == [4, 2], "one resized trade and one closed at the span's end"
    daily = metrics.marked_returns(t, analyze.daily_closes(EX, ["BTC/USD"]), res["bt_start"], res["bt_end"], res["start_balance"])
    assert res["start_balance"] + daily["pnl"].sum() == pytest.approx(res["final_balance"], abs=1e-4)
    assert (daily["ret"] != 0).sum() > 30, "every day held moves the series"
    fee = float(t["fee_open"].iloc[0])
    assert metrics.order_costs(t)["fee_ratio"].tolist() == pytest.approx([2 * fee, 2 * fee])
