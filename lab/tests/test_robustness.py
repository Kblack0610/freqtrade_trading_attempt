import datetime as dt
import hashlib
import inspect
import json
from pathlib import Path

import pandas as pd
import pytest

from lab.crypto import analyze, robustness

CFG = {"entry_delay_candles": 1, "parameter_nudge_fraction": 0.1, "detail_timeframe": "1m", "detail_chunk_days": 7}
START, END = dt.date(2026, 10, 1), dt.date(2026, 11, 1)


def shaped(start, end, trades=None, final=1000.0, drawdown=0.0):
    """A result shaped like analyze.Cli.backtest's."""
    return {"ok": True, "error": None, "duration_s": 1.0, "start_balance": 1000.0, "final_balance": final,
            "max_drawdown": drawdown, "bt_start": pd.Timestamp(start, tz="UTC"), "bt_end": pd.Timestamp(end, tz="UTC"),
            "trades": trades if trades is not None else pd.DataFrame({"profit_abs": [], "exit_reason": []})}


def isolated(tmp_path):
    (tmp_path / "Example.py").write_text("class Example:\n    pass\n")
    path = tmp_path / "Example.json"
    path.write_text(json.dumps({"strategy_name": "Example", "params": {
        "buy": {"period": 20, "switch": True, "choice": "x", "ratio": 0.02}, "roi": {"0": 0.1}}}))
    return path


def test_fixed_plan_changes_one_numeric_buy_sell_leaf_at_a_time():
    params = {"buy": {"period": 20, "switch": False, "choice": "slow", "ratio": 0.02},
              "sell": {"period": 2}, "roi": {"0": 0.1}, "stoploss": {"stoploss": -0.1}}
    planned = robustness.plan(CFG, params)
    assert list(planned) == ["delay:1", "nudge:buy.period:down", "nudge:buy.period:up",
                             "nudge:buy.ratio:down", "nudge:buy.ratio:up",
                             "nudge:sell.period:down", "nudge:sell.period:up", "detail:1m"]
    assert planned["nudge:buy.period:down"]["value"] == 18
    assert planned["nudge:buy.ratio:up"]["value"] == pytest.approx(0.022)
    assert isinstance(planned["nudge:sell.period:down"]["value"], int)
    assert robustness.expected(planned) == list(planned)
    assert "nudge:unsupported" in robustness.plan(CFG, {})


@pytest.mark.parametrize("key,value", [("entry_delay_candles", 0), ("entry_delay_candles", True),
                                      ("parameter_nudge_fraction", 0), ("parameter_nudge_fraction", 1),
                                      ("detail_timeframe", ""), ("detail_chunk_days", 0),
                                      ("detail_chunk_days", True), ("detail_chunk_days", 1.5)])
def test_invalid_experiment_settings_are_rejected(key, value):
    with pytest.raises(ValueError):
        robustness.plan({**CFG, key: value}, {})


def test_every_replay_uses_original_parameters_and_restores_files_after_errors(tmp_path):
    path = isolated(tmp_path)
    original = path.read_bytes()
    seen = []

    class Runner:
        def backtest(self, strategy, exchange, start, end, **kwargs):
            assert path.read_bytes() == original
            if strategy.endswith("Robustness"):
                seen.append(json.loads((tmp_path / f"{strategy}.json").read_text())["params"])
            else:
                assert kwargs["detail"] == "1m"
            if len(seen) == 2:
                raise RuntimeError("scenario error")
            return shaped(start, end)

    results = robustness.run(Runner(), "Example", tmp_path, path, "venue", START, END, CFG,
                             lambda r: {"returns": [0.01], "trades": 1, "dated": [("non-json", object())]})
    assert list(results) == robustness.expected(robustness.plan(CFG, json.loads(original)["params"]))
    assert any(not r["ok"] and "scenario error" in r["error"] for r in results.values())
    assert all("dated" not in r for r in results.values())
    json.dumps(results)
    assert seen[1]["buy"]["period"] == 18 and seen[1]["buy"]["ratio"] == 0.02
    assert seen[2]["buy"]["period"] == 22 and seen[2]["buy"]["ratio"] == 0.02
    assert path.read_bytes() == original
    assert not list(tmp_path.glob("*Robustness.py"))
    assert not list(tmp_path.glob("*Robustness.json"))


def test_delay_shifts_entries_and_tags_preserving_exit_signals():
    class Base:
        def populate_entry_trend(self, dataframe, metadata):
            return dataframe

    name, source = robustness._wrapper("Example", "example_module", {"kind": "delay", "candles": 1})
    import sys
    import types
    module = types.ModuleType("example_module")
    module.Example = Base
    sys.modules["example_module"] = module
    try:
        namespace = {}
        exec(source, namespace)
        df = pd.DataFrame({"enter_long": [1, 0, 0], "enter_short": [0, 1, 0], "enter_tag": ["a", "b", "c"],
                           "exit_long": [0, 1, 0]})
        out = namespace[name]().populate_entry_trend(df, {})
        assert list(out.enter_long) == [0, 1, 0]
        assert list(out.enter_short) == [0, 0, 1]
        assert list(out.enter_tag)[1:] == ["a", "b"]
        assert list(out.exit_long) == [0, 1, 0]
    finally:
        del sys.modules["example_module"]


def test_a_strategy_without_numeric_parameters_reports_unsupported(tmp_path):
    path = isolated(tmp_path)
    path.write_text(json.dumps({"params": {}}))

    class Runner:
        def backtest(self, *args, **kwargs):
            return {"ok": False, "error": "no data"}

    results = robustness.run(Runner(), "Example", tmp_path, path, "venue", START, END, CFG, lambda r: {})
    assert not results["nudge:unsupported"]["ok"]
    assert not any(r["ok"] for r in results.values())


def test_settings_track_algorithm_and_configuration():
    original = robustness.settings(CFG)
    assert original["implementation"] == robustness.IMPLEMENTATION
    assert original != robustness.settings({**CFG, "entry_delay_candles": 2})
    assert original != robustness.settings({**CFG, "detail_chunk_days": 10})
    assert original == robustness.settings({**CFG, "replay_after": ["bias"]}), "only the scenario settings count"


SCENARIO_CODE = "3290a926fd13c1fbe5ca305cb1d3b29bafc6b927e8b78fac6e140363d8ab34ac"


def test_the_implementation_version_pins_the_scenario_code():
    """IMPLEMENTATION is in every fold's cache key, so it is a version, not a file digest. An edit to the code that
    makes the scenarios has to decide: a changed result changes IMPLEMENTATION (every fold reruns once), and either
    way SCENARIO_CODE becomes the new digest. analyze.detail_coverage decides whether the detail scenario replays at
    all: tr-646 changed it unpinned and the nightly reproduce flagged a stale fold (ar-10091)."""
    code = "".join(inspect.getsource(f) for f in (robustness.kind, robustness.plan, robustness.pieces, robustness.join,
                                                  robustness.detail_backtest, robustness._source,
                                                  robustness._wrapper, robustness.run, analyze.detail_coverage))
    assert hashlib.sha256(code.encode()).hexdigest() == SCENARIO_CODE


def test_kinds_keep_only_their_scenario_families_in_plan_order():
    params = {"buy": {"period": 20}}
    assert list(robustness.plan(CFG, params, {"detail"})) == ["detail:1m"]
    assert list(robustness.plan(CFG, params, {"delay", "nudge"})) == [
        "delay:1", "nudge:buy.period:down", "nudge:buy.period:up"]
    assert list(robustness.plan(CFG, {}, {"nudge"})) == ["nudge:unsupported"]
    assert {**robustness.plan(CFG, params, {"delay", "nudge"}), **robustness.plan(CFG, params, {"detail"})} == \
        robustness.plan(CFG, params), "the two halves make the whole plan"
    with pytest.raises(ValueError):
        robustness.plan({**CFG, "entry_delay_candles": 0}, params, {"detail"})


def test_run_with_kinds_backtests_only_those_scenarios(tmp_path):
    path = isolated(tmp_path)
    calls = []

    class Runner:
        def backtest(self, strategy, exchange, start, end, **kwargs):
            calls.append(kwargs.get("detail"))
            return shaped(start, end)

    summary = lambda r: {"returns": [0.01], "trades": 1}  # noqa: E731
    assert list(robustness.run(Runner(), "Example", tmp_path, path, "venue", START, END, CFG, summary, {"detail"})) == \
        ["detail:1m"]
    assert calls == ["1m"] * 5, "the detail scenario runs in 7-day pieces"
    calls.clear()
    replayed = robustness.run(Runner(), "Example", tmp_path, path, "venue", START, END, CFG, summary, {"delay", "nudge"})
    assert "detail:1m" not in replayed and len(replayed) == len(calls) == 5 and None in calls and "1m" not in calls


def test_freqtrade_resolver_loads_wrapper_parameters_and_rejects_ignored_nudges(tmp_path):
    pytest.importorskip("freqtrade")
    from freqtrade.configuration import Configuration
    from freqtrade.resolvers import StrategyResolver

    (tmp_path / "NudgeExample.py").write_text('''from freqtrade.strategy import IStrategy, IntParameter
class NudgeExample(IStrategy):
    timeframe = '5m'
    stoploss = -0.1
    period = IntParameter(1, 30, default=20, space='buy')
    def populate_indicators(self, dataframe, metadata):
        dataframe['period'] = self.period.value
        return dataframe
    def populate_entry_trend(self, dataframe, metadata):
        dataframe['enter_long'] = 1
        return dataframe
    def populate_exit_trend(self, dataframe, metadata):
        dataframe['exit_long'] = 0
        return dataframe
''')
    spec = {"kind": "nudge", "key": "period", "value": 22}
    name, source = robustness._wrapper("NudgeExample", "NudgeExample", spec)
    (tmp_path / f"{name}.py").write_text(source)
    (tmp_path / f"{name}.json").write_text(json.dumps({"strategy_name": name, "params": {"buy": {"period": 22}}}))
    repo = Path(__file__).resolve().parents[2]
    base = Configuration.from_files([str(repo / "user_data/config.base.json"),
                                     str(repo / "user_data/exchanges/binanceus.json")])
    strategy = StrategyResolver.load_strategy({**base, "strategy_path": str(tmp_path), "strategy": name})
    strategy.ft_load_hyper_params()
    assert list(strategy.populate_indicators(pd.DataFrame({"close": [1.0]}), {}).period) == [22]
    strategy.period.value = 20
    with pytest.raises(ValueError, match="did not apply"):
        strategy.populate_indicators(pd.DataFrame({"close": [1.0]}), {})
    strategy.period.value = 31
    other_name, out_of_bounds = robustness._wrapper("NudgeExample", "NudgeExample", {**spec, "value": 31})
    namespace = {}
    exec(out_of_bounds, namespace)
    instance = namespace[other_name]({})
    instance.period.value = 31
    with pytest.raises(ValueError, match="outside the declared bounds"):
        instance.populate_indicators(pd.DataFrame({"close": [1.0]}), {})


def test_nonfinite_replays_remain_serializable_failed_evidence(tmp_path):
    path = isolated(tmp_path)
    class Runner:
        def backtest(self, strategy, exchange, start, end, **kwargs):
            return shaped(start, end)
    results = robustness.run(Runner(), 'Example', tmp_path, path, 'venue', START, END, CFG,
                             lambda r: {'returns': [float('nan')]})
    assert all(not r['ok'] and 'nonfinite' in r['error'] for r in results.values())
    json.dumps(results, allow_nan=False)


def test_pieces_cover_the_span_back_to_back():
    assert robustness.pieces(START, END, 7)[-1] == (dt.date(2026, 10, 29), END)
    assert robustness.pieces(START, END, 31) == [(START, END)]
    assert robustness.pieces(START, END, 40) == [(START, END)]


def test_joined_pieces_compound_their_balances_and_count_boundary_force_exits():
    def trades(*rows):
        return pd.DataFrame(rows, columns=["profit_abs", "exit_reason"])

    a = shaped(START, dt.date(2026, 10, 8), trades((100.0, "roi"), (-10.0, "force_exit")), final=1090.0, drawdown=0.02)
    b = shaped(dt.date(2026, 10, 8), END, trades((50.0, "force_exit")), final=1050.0, drawdown=0.05)
    joined = robustness.join([a, b])
    assert joined["final_balance"] == pytest.approx(1000 * 1.09 * 1.05)
    assert list(joined["trades"]["profit_abs"]) == pytest.approx([100.0, -10.0, 50.0 * 1.09])
    assert list(joined["trades"]["exit_reason"]) == ["roi", "force_exit", "force_exit"], "a boundary force exit stays a trade"
    assert joined["trades"]["profit_abs"].sum() == pytest.approx(joined["final_balance"] - 1000)
    assert (joined["bt_start"], joined["bt_end"]) == (a["bt_start"], b["bt_end"])
    assert joined["max_drawdown"] == 0.05 and joined["duration_s"] == 2.0
    assert joined["boundary_exits"] == 1, "the last piece's force exit is the span's own end, as in one whole run"
