import datetime as dt

import numpy as np
import pandas as pd
import pytest
from psycopg.types.json import Jsonb

from lab.core import config as core_config
from lab.crypto import confidence, robustness, suggest
from lab import metrics

CFG = core_config.load_config()
C = CFG["confidence"]
NOW = dt.datetime(2026, 11, 5, tzinfo=dt.timezone.utc)
PAIR = ("Good", "binanceus")


def folds(returns, months=6):
    return [{"tuned_returns": list(part), "tuned_trades": len(part), "tuned_expectancy": float(np.mean(part)),
             "fold_start": dt.date(2023 + i // 12, i % 12 + 1, 1), "test_end": dt.date(2023 + (i + 1) // 12, (i + 1) % 12 + 1, 1),
             "params": {"buy": {"x": 10}},
             "robustness": {"_settings": robustness.settings(C), **{name: {"ok": True, "returns": list(part)}
                            for name in robustness.plan(C, {"buy": {"x": 10}})}}} for i, part in enumerate(np.array_split(returns, months))]


def population(rng, noise, planted=0, edge=0.2, trades=400):
    wf = {(f"noise{i}", "x"): folds(rng.normal(0, 1, trades)) for i in range(noise)}
    wf.update({(f"edge{i}", "x"): folds(rng.normal(edge, 1, trades)) for i in range(planted)})
    return wf


def days(n=1500):
    return [dt.date(2022, 1, 1) + dt.timedelta(days=i) for i in range(n)]


def good_facts():
    """A pair that clears every gate: an edge in every BTC trend, a population of others around it."""
    rng = np.random.default_rng(1)
    d = days()
    close = pd.Series(100 * np.exp(0.12 * np.sin(np.arange(len(d)) / 60)) + 100, index=d)
    daily = pd.Series(rng.normal(0.004, 0.01, len(d)), index=d)
    wf = {PAIR: folds(rng.normal(0.02, 0.03, 300), months=40)}
    wf[("Good", "okx")] = folds(rng.normal(0.02, 0.03, 300))
    wf.update({(f"o{i}", "binanceus"): folds(rng.normal(0.001, 0.03, 300)) for i in range(24)})
    w = {"trials": 10.0, "trials_raw": 20, "start_day": d[0], "end_day": d[-1], "hold_excess_lo": 0.05,
         "worst_open": -0.12, "fee_per_trade": 0.0014}
    oos = pd.Series(rng.normal(0.004, 0.01, len(d)), index=pd.to_datetime(d))
    return {"oos": {PAIR: oos}, "strategies": {"Good": {"lookahead": False, "recursive": False}},
            "series": {PAIR: {"windows": {"all": w}}}, "walkforward": wf, "daily": {PAIR: daily}, "close": close,
            "trend": metrics.regimes(close, C["trend_band"], 90).set_index("day")["trend"],
            "overfit": {("binanceus", "all"): 0.1}, "pairs": {PAIR: [(100, 2.0), (100, 1.5), (100, 1.0)]}, "drift": {PAIR: {"gap": 0.0005, "trades": 400, "gaps": list(np.random.default_rng(4).normal(0.0005, 0.002, 400))}},
            "live": {PAIR: {"since": dt.datetime(2025, 1, 1, tzinfo=dt.timezone.utc), "closed": 300, "stopouts": 3}},
            "live_returns": {PAIR: list(np.random.default_rng(2).normal(0.02, 0.03, 300))}, "roster": {PAIR: ["bot-good"]},
            "now": NOW}


def result(facts, trials=30):
    return next(r for r in confidence.rows(facts, trials, CFG) if (r["strategy"], r["venue"]) == PAIR)


def failed(row):
    return [g["gate"] for g in row["gates"].obj if not g["pass"]]


def test_pure_noise_clears_the_score_and_interval_under_five_percent_of_the_time():
    rng = np.random.default_rng(7)
    passed = total = 0
    for _ in range(4):
        ev = confidence.evidence(population(rng, 100), C)
        score = confidence.scores(ev, C)
        passed += sum(score[p] >= C["ready_score"] and ev[p]["lo"] > 0 for p in ev)
        total += len(ev)
    assert passed / total < 0.05


def test_a_market_lifting_every_strategy_does_not_lift_the_score():
    wf = population(np.random.default_rng(3), 60, edge=0.0)
    lifted = {p: [{**f, "tuned_returns": [r + 0.05 for r in f["tuned_returns"]]} for f in v] for p, v in wf.items()}
    score = confidence.scores(confidence.evidence(lifted, C), C)
    assert sum(s >= C["ready_score"] for s in score.values()) / len(score) < 0.05


def test_a_planted_edge_scores_ready_among_noise():
    ev = confidence.evidence(population(np.random.default_rng(11), 95, planted=5, edge=0.3), C)
    score = confidence.scores(ev, C)
    assert all(score[f"edge{i}", "x"] >= C["ready_score"] and ev[f"edge{i}", "x"]["lo"] > 0 for i in range(5))
    assert np.median([s for p, s in score.items() if p[0].startswith("noise")]) < C["ready_score"]


def test_no_score_without_a_population():
    ev = confidence.evidence(population(np.random.default_rng(5), C["min_population"] - 1), C)
    assert confidence.scores(ev, C) == {}


def test_a_planted_edge_cannot_be_ready_without_historical_universe_research():
    row = result(good_facts())
    assert failed(row) == ["survivorship"] and not row["ready"]
    assert row["passed"] == len(row["gates"].obj) - 1 == 25
    assert row["score"] >= C["ready_score"]
    g = next(g for g in row["gates"].obj if g["gate"] == "survivorship")
    assert g["value"].startswith("not run: no fold rerun")
    assert row["trades"] == 300


def rerun(facts, mean, sd=0.03, coverage=0.95, seed=8):
    """PAIR's newest survivorship_folds folds as lab/crypto/survivorship.py stores them: 30 trades each at `mean` over a
    universe of 120 listed pairs whose candles are `coverage` present."""
    rng = np.random.default_rng(seed)
    expected = 120 * 720
    doc = {"settings": {}, "listed": 120, "covered_pairs": 110, "expected": expected, "present": int(coverage * expected),
           "coverage": coverage}
    for f in facts["walkforward"][PAIR][-C["survivorship_folds"]:]:
        if coverage < C["survivorship_min_coverage"]:
            f["survivorship"] = {**doc, "ok": False, "error": "not run: coverage under survivorship_min_coverage", "returns": []}
        else:
            r = list(rng.normal(mean, sd, 30))
            f["survivorship"] = {**doc, "ok": True, "error": None, "returns": r, "trades": 30, "expectancy": float(np.mean(r))}
    return facts


def survivorship(row):
    return next(g for g in row["gates"].obj if g["gate"] == "survivorship")


def test_an_edge_that_holds_on_its_point_in_time_universe_passes_survivorship():
    row = result(rerun(good_facts(), 0.02))
    g = survivorship(row)
    assert g["pass"] and failed(row) == [] and row["ready"]
    assert g["value"].startswith(f"{C['survivorship_folds']} of {C['survivorship_folds']} folds rerun") and "gap" in g["value"]


def test_an_edge_that_vanishes_on_its_point_in_time_universe_fails_and_names_the_gap():
    row = result(rerun(good_facts(), -0.01))
    g = survivorship(row)
    assert not g["pass"] and failed(row) == ["survivorship"] and not row["ready"]
    gap = float(g["value"].split("(gap ")[1].split(")")[0])
    assert gap < -0.02, "the reruns' mean a trade falls about 0.03 below the whitelist's"


def test_too_little_delisted_candle_coverage_fails_on_coverage():
    g = survivorship(result(rerun(good_facts(), 0.02, coverage=0.6)))
    assert not g["pass"] and "60% covered: under the coverage bar" in g["value"]


def test_a_failed_rerun_fails_the_gate_and_names_its_error():
    facts = rerun(good_facts(), 0.02)
    facts["walkforward"][PAIR][-1]["survivorship"] |= {"ok": False, "error": "backtest failed: no data", "returns": []}
    g = survivorship(result(facts))
    assert not g["pass"] and "1 reruns failed: backtest failed: no data" in g["value"]


def test_a_venue_without_a_point_in_time_universe_is_not_tested():
    pair = ("Good", "okx")
    assert "okx" not in C["survivorship_venues"]
    g = confidence.survivorship_gate(pair, good_facts()["walkforward"][pair], C)
    assert not g["pass"] and g["value"] == "not tested: no point-in-time universe on okx"


def spoil(facts, name):
    w = facts["series"][PAIR]["windows"]["all"]
    if name == "bias":
        facts["strategies"]["Good"]["recursive"] = None
    elif name == "costs":
        w["fee_per_trade"] = 0.004
    elif name == "overfit probability":
        facts["overfit"][("binanceus", "all")] = 0.3
    elif name == "excess over hold, low":
        w["hold_excess_lo"] = -0.01
    elif name == "worst open loss":
        w["worst_open"] = -0.75
    elif name == "drift":
        facts["drift"][PAIR]["gaps"] = [-0.05] * 400
    elif name == "minimum backtest length":
        facts["oos"][PAIR] = pd.Series(np.random.default_rng(3).normal(0.0003, 0.01, 1500), index=facts["oos"][PAIR].index)
    elif name == "dry run":
        facts["live"][PAIR]["since"] = NOW - dt.timedelta(days=10)
    elif name == "not decayed":
        facts["live_returns"][PAIR] = list(np.random.default_rng(3).normal(-0.02, 0.03, 80))
    return facts


def test_one_bad_gate_is_named_and_blocks_ready_whatever_the_score():
    for name in ("bias", "costs", "overfit probability", "minimum backtest length", "excess over hold, low", "worst open loss", "drift", "dry run",
                 "not decayed"):
        row = result(spoil(good_facts(), name))
        # losing live trades fail the dry run's expectancy sequence as well as the decay test
        assert set(failed(row)) == {"survivorship", name} | ({"dry run"} if name == "not decayed" else set())
        assert not row["ready"] and row["score"] >= C["ready_score"]


def test_a_broken_paper_bot_fails_the_dry_run_early_and_says_so():
    facts = good_facts()
    facts["live_returns"][PAIR] = [-0.05] * 120
    row = result(facts)
    value = next(g["value"] for g in row["gates"].obj if g["gate"] == "dry run")
    assert "dry run" in failed(row) and "failed early" in value


def test_alpha_is_split_over_the_live_bots():
    facts = good_facts()
    assert confidence.league_alpha(facts, C) == C["anytime_alpha"]
    facts["live"].update({("B", "okx"): {}, ("C", "okx"): {}})
    assert confidence.league_alpha(facts, C) == C["anytime_alpha"] / 3


def test_a_bull_only_strategy_fails_the_regime_spread():
    facts = good_facts()
    up = facts["trend"] == "up"
    facts["daily"][PAIR] = facts["daily"][PAIR].where(up.reindex(facts["daily"][PAIR].index, fill_value=False), 0.0)
    assert "regime spread" in failed(result(facts))


def test_an_edge_smaller_than_slippage_fails_only_that_room():
    facts = good_facts()
    facts["walkforward"][PAIR] = folds(np.tile([0.0005, 0.0025], 150))
    assert "slippage sweep" in failed(result(facts))


def test_one_pair_carrying_the_profit_fails_the_holdout():
    facts = good_facts()
    facts["pairs"][PAIR] = [(50, 9.0), (100, -1.0), (100, -0.5)]
    assert "without its best pair" in failed(result(facts))
    assert confidence.without_best_pair([(10, 1.0)]) is None


def test_one_venue_alone_fails_agreement():
    facts = good_facts()
    del facts["walkforward"][("Good", "okx")]
    assert "venues agreeing" in failed(result(facts))
    facts["walkforward"][("Good", "okx")] = folds(np.random.default_rng(2).normal(-0.02, 0.03, 300))
    assert "venues agreeing" in failed(result(facts))


def test_a_large_loss_run_fails_the_reorder_at_stage_one_stake():
    facts = good_facts()
    facts["walkforward"][PAIR] = folds(np.tile([0.6, -0.5], 150))
    assert "trades reordered, worst fall" in failed(result(facts))
    assert metrics.reorder_drawdown(np.full(50, 0.01), 1) == 0


def test_more_trials_raise_the_bar():
    low = next(g for g in result(good_facts(), trials=30)["gates"].obj if g["gate"].startswith("deflated"))
    facts = good_facts()
    facts["daily"][PAIR] = facts["daily"][PAIR] * 0.0 + np.random.default_rng(2).normal(0.0006, 0.01, 1500)
    thin = [next(g for g in result(facts, trials=n)["gates"].obj if g["gate"].startswith("deflated")) for n in (30, 3000)]
    assert low["pass"] and thin[0]["value"] > thin[1]["value"]


def test_the_backtest_must_be_longer_than_the_trial_count_asks():
    f = good_facts()
    years, need, ok = confidence.backtest_length(f["walkforward"][PAIR], f["oos"][PAIR], 30, C)
    assert 3.3 <= years < 3.4 and need < years and ok
    assert not confidence.backtest_length(f["walkforward"][PAIR][:1], f["oos"][PAIR], 30, C)[2]
    assert confidence.backtest_length(f["walkforward"][PAIR], f["oos"][PAIR], 3000, C)[1] > need
    assert not confidence.backtest_length(f["walkforward"][PAIR], -f["oos"][PAIR], 30, C)[2]


def test_a_dry_run_needs_a_real_btc_fall():
    facts = good_facts()
    facts["close"] = pd.Series(np.linspace(100, 200, 1500), index=days())
    facts["live"][PAIR]["since"] = dt.datetime(2025, 6, 1, tzinfo=dt.timezone.utc)
    assert "dry run" in failed(result(facts))


def edge(n=300, mean=0.02, sd=0.03, seed=5):
    return confidence.interval(np.random.default_rng(seed).normal(mean, sd, n), 1, C)


def test_live_trades_at_the_true_edge_do_not_decay_and_at_the_low_end_rarely_do():
    ev = edge()
    sd = ev["returns"].std()
    at_edge = [confidence.decay(np.random.default_rng(i).normal(0.02, sd, 1000), ev, C)["at"] for i in range(40)]
    assert at_edge == [None] * 40
    at_low = [confidence.decay(np.random.default_rng(i).normal(ev["lo"], sd, 1000), ev, C)["at"] for i in range(40)]
    assert sum(a is not None for a in at_low) <= 12  # Lorden: one alarm in 1000 trades on average, so far under 63% in 1000


def test_a_sustained_loss_run_decays_but_one_bad_week_does_not():
    ev = edge()
    good = list(np.random.default_rng(6).normal(0.02, 0.03, 200))
    week = [-0.03] * 5
    assert confidence.decay(good + week + good, ev, C)["at"] is None
    d = confidence.decay(good + [-0.02] * 120, ev, C)
    assert d["at"] is not None and 200 < d["at"] < 320


def test_decay_waits_for_a_trade_and_an_edge_to_decay_from():
    ev = edge()
    assert confidence.decay([], ev, C) is None
    assert confidence.decay([-0.05] * 50, edge(mean=0.0), C) is None
    assert confidence.decay([-0.05] * 50, edge(n=10), C) is None
    assert confidence.decay_gate(None, C)["pass"]


def test_old_good_trades_bank_nothing_against_a_later_decay():
    ev = edge()
    bad = [-0.02] * 120
    alone = confidence.decay(bad, ev, C)["at"]
    after = confidence.decay([0.05] * 2000 + bad, ev, C)["at"]
    assert alone is not None and after == alone + 2000


def test_decay_retires_only_roster_bots_and_leaves_the_hard_stop_alone():
    facts = good_facts()
    assert confidence.retire_rows(facts, CFG) == []
    facts["live_returns"][PAIR] = list(np.random.default_rng(3).normal(-0.02, 0.03, 200))
    [r] = confidence.retire_rows(facts, CFG)
    assert (r["kind"], r["strategy"], r["exchange"], r["bot"]) == ("retire", "Good", "binanceus", "bot-good")
    assert "not decayed" in failed(result(facts)) and "trades reordered, worst fall" not in failed(result(facts))
    facts["roster"] = {}
    assert confidence.retire_rows(facts, CFG) == []


def test_a_decayed_bot_is_retired_through_the_database_and_cleared_when_it_recovers(conn):
    conn.execute("INSERT INTO strategies (name, file, file_hash) VALUES ('S', 'x', 'h')")
    for i, part in enumerate(np.array_split(np.random.default_rng(1).normal(0.02, 0.03, 300), 6)):
        conn.execute("INSERT INTO walkforward (strategy, exchange, fold_start, train_start, test_end, cache_key, ok, "
                     "tuned_trades, tuned_expectancy, tuned_returns) VALUES ('S', 'binanceus', %s, %s, %s, 'k', true, %s, %s, %s)",
                     (dt.date(2023, 1 + i, 1), dt.date(2022, 1, 1), dt.date(2023, 2 + i, 1), len(part), part.mean(),
                      list(part)))
    conn.execute("INSERT INTO bots (name, strategy, exchange) VALUES ('bot-s', 'S', 'binanceus')")

    def trades(returns):
        conn.execute("DELETE FROM bot_trades")
        for i, r in enumerate(returns):
            day = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc) + dt.timedelta(hours=i)
            conn.execute("INSERT INTO bot_trades (bot, trade_id, open_date, pair, is_open, close_date, profit_ratio, raw) "
                         "VALUES ('bot-s', %s, %s, 'BTC/USDT', false, %s, %s, '{}')", (i, day, day, r))

    def retires():
        return conn.execute("SELECT bot FROM suggestions WHERE kind = 'retire' AND exchange <> ''").fetchall()

    trades([0.02] * 150 + [-0.02] * 150)
    assert confidence.run(conn)["decayed"] == 1 and retires() == [("bot-s",)]
    suggest.run(conn)
    assert retires() == [("bot-s",)]
    trades([0.02] * 150)
    assert confidence.run(conn)["decayed"] == 0 and retires() == []
    gate = conn.execute("SELECT gates FROM readiness").fetchone()[0]
    assert next(g for g in gate if g["gate"] == "not decayed")["pass"]


def test_the_decay_retire_survives_suggest_and_goes_when_the_decay_does(conn):
    keep = dict(kind="retire", strategy="S", exchange="binanceus", bot="b", score=None, summary="s", action="a", gates=[])
    gone = dict(kind="retire", strategy="L", exchange="", bot="", score=None, summary="s", action="a", gates=[])
    suggest.store(conn, [keep])
    suggest.store(conn, [gone])
    assert conn.execute("SELECT strategy FROM suggestions ORDER BY 1").fetchall() == [("L",), ("S",)]
    suggest.store(conn, [])
    assert conn.execute("SELECT strategy FROM suggestions").fetchall() == [("S",)]
    suggest.store(conn, [], suggest.DECAY)
    assert conn.execute("SELECT count(*) FROM suggestions").fetchone()[0] == 0


def test_no_walkforward_is_not_ready_and_says_so():
    facts = good_facts()
    facts["walkforward"] = {}
    row = result(facts)
    assert row["score"] is None and not row["ready"] and row["trades"] == 0
    assert {"out-of-sample trades", "expectancy interval low", "months positive", "score"} <= set(failed(row))


def test_the_register_keeps_a_strategy_that_is_gone(conn):
    conn.execute("TRUNCATE trials")
    conn.execute("INSERT INTO strategies (name, file, file_hash, load_error) VALUES ('Gone', 'g.py', 'h', 'no import')")
    assert confidence.register(conn) == 1
    conn.execute("DELETE FROM strategies")
    assert confidence.register(conn) == 1


def test_each_register_statement_adds_exactly_its_trials(conn):
    """A known fixture through REGISTER one statement at a time: each adds what it counts, once, however many
    windows, folds or runs repeat it."""
    conn.execute("TRUNCATE trials")
    conn.execute("INSERT INTO strategies (name, file, file_hash, load_error) VALUES ('Broken', 'b.py', 'h', 'boom'), "
                 "('A', 'a.py', 'h', NULL)")
    for s, ex in (("A", "binanceus"), ("A", "okx"), ("B", "binanceus")):
        for win, days in (("90d", 90), ("365d", 365)):  # windows of one series are one trial
            conn.execute("INSERT INTO strategy_windows (strategy, exchange, win, days, trades) VALUES (%s, %s, %s, %s, 5)",
                         (s, ex, win, days))
    for overlay in ("tight", "wide"):
        for win, days in (("90d", 90), ("365d", 365)):
            conn.execute("INSERT INTO overlay_windows (overlay, strategy, exchange, win, days, trades) "
                         "VALUES (%s, 'A', 'binanceus', %s, %s, 5)", (overlay, win, days))
    tuned, other = {"roi": {"0": 0.03}}, {"roi": {"0": 0.05}}
    robust = {"_settings": {"v": 1}, "delay:1": {"ok": True}, "detail:1m": {"ok": True}}
    for month, params, rob in ((1, tuned, robust), (2, tuned, robust), (3, other, None), (4, None, None)):
        conn.execute("INSERT INTO walkforward (strategy, exchange, fold_start, train_start, test_end, cache_key, ok, params, "
                     "robustness) VALUES ('A', 'binanceus', %s, %s, %s, 'k', true, %s, %s)",
                     (dt.date(2026, month, 1), dt.date(2025, 6, 1), dt.date(2026, month + 1, 1),
                      Jsonb(params) if params else None, Jsonb(rob) if rob else None))
    added = []
    for sql in confidence.REGISTER:
        before = conn.execute("SELECT count(*) FROM trials").fetchone()[0]
        conn.execute(sql)
        added.append(conn.execute("SELECT count(*) FROM trials").fetchone()[0] - before)
    # as-is per series; per overlay; per distinct tuned set; per scenario of each distinct (params, settings); load-failed
    assert added == [3, 2, 2, 2, 1]
    assert confidence.register(conn) == 10


def test_run_stores_a_row_and_replaces_the_last(conn):
    conn.execute("INSERT INTO strategy_windows (strategy, exchange, win, days, trades) VALUES ('S', 'binanceus', 'all', 10, 3)")
    assert confidence.run(conn)["confidence"] == 1
    conn.execute("DELETE FROM strategy_windows")
    assert confidence.run(conn)["confidence"] == 0
    assert conn.execute("SELECT count(*) FROM readiness").fetchone()[0] == 0


def test_nothing_inside_the_lockbox_reaches_the_score(conn):
    cfg = {**core_config.load_config(), "lockbox": {"start": dt.date(2026, 5, 1)}}
    conn.execute("INSERT INTO strategies (name, file, file_hash) VALUES ('S', 'x', 'h')")
    for start, end in ((dt.date(2026, 4, 1), dt.date(2026, 5, 1)), (dt.date(2026, 5, 1), dt.date(2026, 6, 1))):
        conn.execute("INSERT INTO walkforward (strategy, exchange, fold_start, train_start, test_end, cache_key, ok) "
                     "VALUES ('S', 'kraken', %s, %s, %s, 'k', true)", (start, start, end))
    for day in (dt.date(2026, 4, 30), dt.date(2026, 5, 1)):
        conn.execute("INSERT INTO strategy_daily (strategy, exchange, day, ret, pnl, trades) "
                     "VALUES ('S', 'kraken', %s, 0.01, 1, 1)", (day,))
    chunk = conn.execute("INSERT INTO backtest_chunks (strategy, exchange, chunk_start, chunk_end, cache_key, ok) "
                         "VALUES ('S', 'kraken', '2026-01-01', '2026-12-31', 'k', true) RETURNING id").fetchone()[0]
    for day in ("2026-04-30", "2026-05-01"):
        conn.execute("INSERT INTO backtest_trades (chunk_id, pair, open_date, close_date, profit_ratio, profit_abs) "
                     "VALUES (%s, %s, %s, %s, 0.01, 1)", (chunk, f"P{day}", day, day))
    facts = confidence.load(conn, cfg)
    key = ("S", "kraken")
    assert [f["fold_start"] for f in facts["walkforward"][key]] == [dt.date(2026, 4, 1)]
    assert list(facts["daily"][key].index) == [dt.date(2026, 4, 30)]
    assert key not in facts["pairs"]  # Whole-history trades cannot satisfy the OOS holdout.


def test_evidence_and_scores_are_unchanged_by_the_returns_input():
    # Golden values from master before confidence.interval was split out of evidence (P5 of the markets plan).
    rng = np.random.default_rng(42)
    wf = {(f"S{i}", "okx"): [
        {"tuned_returns": list(rng.normal(0.002 * (i - 10), 0.03, 40)), "tuned_expectancy": 0.001, "tuned_trades": 40},
        {"tuned_returns": list(rng.normal(0.001, 0.03, 30)), "tuned_expectancy": -0.001, "tuned_trades": 30}]
        for i in range(22)}
    ev = confidence.evidence(wf, C)
    s = confidence.scores(ev, C)
    for k, mean, lo, hi, score in [
            ("S0", -0.009282064138291163, -0.01622398703761035, -0.0010675201060717546, 2.041151978047268),
            ("S15", 0.010890307166464469, 0.004794840497024354, 0.017003900255372965, 99.91366937280887),
            ("S21", 0.009201126807628404, -0.0028057990507848593, 0.018756305800261462, 89.6049698260757)]:
        e = ev[(k, "okx")]
        assert (e["mean"], e["lo"], e["hi"], s[(k, "okx")]) == (mean, lo, hi, score)
        assert e["trades"] == 70 and e["months"] == [0.001, -0.001]


def test_no_reader_takes_a_stored_fold_whose_test_month_is_in_the_lockbox(conn):
    # Rows stored before the box existed (binanceus held 36): walk-forward no longer makes them, so every reader drops them.
    from lab.crypto import book, scorecard

    cfg = {**core_config.load_config(), "lockbox": {"start": dt.date(2026, 5, 1)}}
    box = (cfg["lockbox"]["start"],)
    conn.execute("INSERT INTO strategies (name, file, file_hash) VALUES ('S', 'x', 'h')")
    for start, end in ((dt.date(2026, 4, 1), dt.date(2026, 5, 1)), (dt.date(2026, 5, 1), dt.date(2026, 6, 1))):
        conn.execute("INSERT INTO walkforward (strategy, exchange, fold_start, train_start, test_end, cache_key, ok, params, "
                     "tuned_returns, tuned_profit) VALUES ('S', 'binanceus', %s, %s, %s, 'k', true, '{\"x\": 1}', "
                     "'{0.01}', 0.01)", (start, start, end))
        conn.execute("INSERT INTO walkforward_trades (strategy, exchange, variant, fold_start, pair, open_date, close_date, "
                     "profit_ratio) VALUES ('S', 'binanceus', 'tuned', %s, 'BTC/USD', %s, %s, 0.01)",
                     (start, start, start + dt.timedelta(days=2)))
    conn.execute("INSERT INTO readiness (market, strategy, venue, score, ready, passed, trades, gates) "
                 "VALUES ('crypto', 'S', 'binanceus', 50, false, 0, 1, '[]')")
    key, before = ("S", "binanceus"), dt.date(2026, 4, 1)
    facts = confidence.load(conn, cfg)  # the score and retune both read suggest.load_facts
    assert [f["fold_start"] for f in facts["walkforward"][key]] == [before]
    assert list(facts["oos"][key].index) == [pd.Timestamp("2026-04-03")]
    assert [r[2] for r in conn.execute(book.FOLDS, box)] == [before]
    assert conn.execute(scorecard.SPANS, box).fetchall() == [("S", "binanceus", before, dt.date(2026, 5, 1))]
    assert [r[3] for r in conn.execute(scorecard.DAILY, box)] == [dt.date(2026, 4, 3)]


def test_missing_stale_failed_and_empty_robustness_block_readiness():
    for damage in ("missing", "stale", "failed", "empty", "nonfinite", "negative"):
        facts = good_facts()
        for f in facts["walkforward"][PAIR]:
            name = next(n for n in f["robustness"] if n.startswith("delay:"))
            if damage == "missing":
                del f["robustness"][name]
            elif damage == "stale":
                f["robustness"]["_settings"] = {}
            elif damage == "failed":
                f["robustness"][name] = {"ok": False, "error": "execution failed"}
            else:
                f["robustness"][name]["returns"] = {"empty": [], "nonfinite": [float("nan")], "negative": [-0.1] * 40}[damage]
        assert "entry delay" in failed(result(facts))
        assert not result(facts)["ready"]


def test_each_robustness_family_independently_blocks_a_high_score():
    for prefix, label in (("delay:", "entry delay"), ("nudge:", "parameter nudges"), ("detail:", "timeframe detail")):
        facts = good_facts()
        f = facts["walkforward"][PAIR][0]
        del f["robustness"][next(n for n in f["robustness"] if n.startswith(prefix))]
        assert failed(result(facts)) == ["survivorship", label]


def test_slippage_sweep_reports_each_cost_and_uses_the_worst():
    g = confidence.slippage_gate({"lo": 0.003}, C)
    assert not g["pass"] and "0.10%" in g["value"] and "0.40%" in g["value"]
    assert confidence.slippage_gate({"lo": 0.005}, C)["pass"]


def test_robustness_and_trials_survive_database_roundtrip(conn):
    conn.execute("TRUNCATE trials")
    from lab.crypto import analyze, walkforward
    from lab.tests.test_analyze import REPO
    from unittest.mock import patch

    conn.execute("INSERT INTO strategies (name, file, file_hash) VALUES ('S', 'x', 'h')")
    params = {'buy': {'x': 10}}
    scenarios = {name: {'ok': False, 'error': 'missing candles', 'returns': []}
                 for name in robustness.plan(C, params)}
    task = {'name': 'S', 'exchange': 'binanceus', 'fold': (dt.date(2023, 1, 1), dt.date(2023, 7, 1), dt.date(2023, 8, 1)),
            'key': 'k', 'candles': 'c', 'seed': 1, 'attempts': 0,
            'tune': {'spaces': 'default', 'epochs': 150, 'early_stop': 40, 'sampler': 'NSGAIIISampler'}}
    with patch.object(analyze, 'USER_DATA', REPO / 'user_data'):
        walkforward.store(conn, task, {'ok': True, 'params': params, 'robustness': scenarios})
    [f] = confidence.load(conn, CFG)['walkforward'][('S', 'binanceus')]
    assert f['robustness']['delay:1']['error'] == 'missing candles'
    assert not any(g['pass'] for g in confidence.robustness_gates([f], ('S', 'binanceus'), C))
    before = confidence.register(conn)
    assert before == 1 + len(scenarios)
    assert confidence.register(conn) == before
    conn.execute('DELETE FROM walkforward')
    assert confidence.register(conn) == before


def test_pair_holdout_reads_only_successful_tuned_oos_folds(conn):
    conn.execute("INSERT INTO strategies (name, file, file_hash) VALUES ('S', 'x', 'h')")
    for start, end, ok in (('2023-01-01', '2023-02-01', True), ('2023-02-01', '2023-03-01', False),
                           ('2026-05-01', '2026-06-01', True)):
        conn.execute("INSERT INTO walkforward (strategy, exchange, fold_start, train_start, test_end, cache_key, ok) "
                     "VALUES ('S', 'binanceus', %s, %s, %s, 'k', %s)", (start, start, end, ok))
        for variant in ('base', 'tuned'):
            for pair, ret in (('BTC/USD', 0.1), ('ETH/USD', 0.02)):
                conn.execute("INSERT INTO walkforward_trades (strategy, exchange, fold_start, variant, pair, open_date, "
                             "close_date, profit_ratio) VALUES ('S', 'binanceus', %s, %s, %s, %s, %s, %s)",
                             (start, variant, pair, start, start, ret))
    facts = confidence.load(conn, {**CFG, 'lockbox': {'start': dt.date(2026, 5, 1)}})
    assert sorted(facts['pairs'][('S', 'binanceus')]) == [(1, 0.02), (1, 0.1)]
    assert confidence.without_best_pair(facts['pairs'][('S', 'binanceus')]) == 0.02


def test_betting_trials_do_not_raise_the_crypto_bar(conn):
    before = confidence.trial_count(conn)
    rows = [("longshot", "kalshi", "lane-test"), ("gap", "odds_api", "lane-test"), ("Good", "kraken", "lane-test")]
    conn.execute("INSERT INTO trials (strategy, exchange, variant) VALUES (%s, %s, %s), (%s, %s, %s), (%s, %s, %s)",
                 [v for r in rows for v in r])
    try:
        assert confidence.trial_count(conn) == before + 1
        assert confidence.register(conn) == before + 1
    finally:
        conn.execute("DELETE FROM trials WHERE variant = 'lane-test'")


def test_live_reads_the_fills_view_on_this_lanes_venues_only(conn):
    """A league bot's trades count; a betting paper fill (a market venue) and a drill's fill do not."""
    from lab.events import venues as market_venues

    at = dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc)
    conn.execute("INSERT INTO bots (name, strategy, exchange) VALUES ('bot-s', 'S', 'binanceus')")
    conn.execute("INSERT INTO bot_trades (bot, trade_id, open_date, pair, is_open, close_date, profit_ratio, profit_abs, "
                 "exit_reason, raw) VALUES ('bot-s', 1, %s, 'BTC/USD', false, %s, -0.01, -0.5, 'stop_loss', '{}')", (at, at))
    conn.execute("INSERT INTO paper_accounts (account, family, venue, variant, params, capital, started_at) "
                 "VALUES ('paper-x', 'longshot', 'kalshi', 'v', '{}', 1000, %s)", (at,))
    conn.execute("INSERT INTO paper_orders (account, market_id, side, stake, sent_at, quoted_at, contracts, price, fee, "
                 "settled_at, profit) VALUES ('paper-x', 'M', 'yes', 10, %s, %s, 10, 0.05, 0.01, %s, 0.49)", (at, at, at))
    conn.execute("INSERT INTO paper_orders (account, market_id, side, stake, sent_at, quoted_at, contracts, fee) "
                 "VALUES ('paper-x', 'N', 'yes', 10, %s, %s, 0, 0)", (at, at))
    conn.execute("INSERT INTO demo_orders (venue, ticker, client_id, price, count, placed_at, status) "
                 "VALUES ('alpaca_paper', 'SPY', 'c1', 500, 1, %s, 'filled')", (at,))
    assert sorted(r[0] for r in conn.execute("SELECT source FROM fills")) == ["drill", "freqtrade", "paper"]
    paper = conn.execute("SELECT strategy, venue, stake, profit_abs, profit_ratio, is_open, exit_reason FROM fills "
                         "WHERE source = 'paper'").fetchone()
    assert paper == ("longshot", "kalshi", pytest.approx(0.51), 0.49, pytest.approx(0.49 / 0.51), False, "settled")
    venues = (market_venues(),)
    assert conn.execute(confidence.LIVE, venues).fetchall() == [("S", "binanceus", at, 1, 1)]
    assert conn.execute(confidence.LIVE_RETURNS, venues).fetchall() == [("S", "binanceus", -0.01)]
    trades = pd.DataFrame(conn.execute("SELECT close_date, profit_abs FROM fills WHERE source = 'freqtrade'").fetchall(),
                          columns=["close_date", "profit_abs"])
    assert metrics.daily_returns(trades, pd.Timestamp(at), pd.Timestamp(at) + pd.Timedelta(days=1), 50.0)["pnl"].tolist() == [-0.5]


def unreplayed(facts: dict) -> dict:
    """What a fold stores since tr-412: detail inline, delay and nudges only once the second pass replays them."""
    for f in facts["walkforward"][PAIR]:
        f["robustness"] = {k: v for k, v in f["robustness"].items() if not k.startswith(("delay:", "nudge:"))}
    return facts


def test_a_pair_failing_a_prerequisite_gate_reads_delay_and_nudges_as_not_run():
    facts = unreplayed(good_facts())
    facts["strategies"]["Good"]["lookahead"] = True
    gates = {g["gate"]: g for g in result(facts)["gates"].obj}
    for label in confidence.REPLAYED:
        assert gates[label]["value"] == confidence.NOT_RUN and not gates[label]["pass"]
    assert gates["timeframe detail"]["pass"], "detail runs with every fold, whatever the other gates say"
    waiting = {g["gate"]: g for g in result(unreplayed(good_facts()))["gates"].obj}
    for label in confidence.REPLAYED:  # cleared but not yet replayed: the next walk-forward runs them
        assert waiting[label]["value"] != confidence.NOT_RUN and not waiting[label]["pass"]
    cleared = {g["gate"]: g for g in result(good_facts())["gates"].obj}
    for label in confidence.REPLAYED:
        assert cleared[label]["pass"] and cleared[label]["value"].startswith(("delay:", "nudge:"))


def test_survivorship_and_the_paper_gates_do_not_hold_back_the_replays():
    facts = good_facts()
    facts["live"].pop(PAIR)  # no paper bot yet: dry run fails
    row = result(facts)
    assert {"survivorship", "dry run"} <= set(failed(row)) and not set(confidence.REPLAYED) & set(failed(row))


def test_a_prerequisite_naming_no_gate_is_refused():
    with pytest.raises(ValueError, match="no prerequisite gate: bais"):
        confidence.cleared([core_config.gate("bias", "clean", "", True)], {**C, "replay_after": ["bias", "bais"]})
    with pytest.raises(ValueError, match="entry delay"):
        confidence.cleared([core_config.gate("entry delay", None, "", True)], {**C, "replay_after": ["entry delay"]})
    named = [core_config.gate("deflated Sharpe, 40 trials", 0.99, "", True), core_config.gate("bias", "clean", "", False)]
    assert confidence.cleared(named, {**C, "replay_after": ["deflated Sharpe"]})
    assert not confidence.cleared(named, {**C, "replay_after": ["deflated Sharpe", "bias"]})


def test_stored_replay_evidence_shows_even_once_a_prerequisite_fails():
    """The replays add trials, which can lower deflated Sharpe: a pair replayed once keeps its reading, not NOT_RUN."""
    facts = good_facts()
    facts["strategies"]["Good"]["lookahead"] = True
    gates = {g["gate"]: g for g in result(facts)["gates"].obj}
    for label in confidence.REPLAYED:
        assert gates[label]["pass"] and gates[label]["value"] != confidence.NOT_RUN


def oos_facts(n_days, trades, edge, recent_edge=None, seed=6):
    """One pair over n_days of test months, `trades` closed trades, a daily edge, and optionally another edge for the last year."""
    rng = np.random.default_rng(seed)
    f = good_facts()
    f["walkforward"][PAIR] = folds(rng.normal(0.02, 0.03, trades), months=n_days // 30)
    idx = pd.DatetimeIndex(oos_days_of(f["walkforward"][PAIR]))
    r = rng.normal(edge, 0.01, len(idx))
    if recent_edge is not None:
        r[-365:] = rng.normal(recent_edge, 0.01, 365)
    f["oos"][PAIR] = pd.Series(r, index=idx)
    return f


def oos_days_of(fl):
    return [d for x in fl for d in pd.date_range(x["fold_start"], x["test_end"], inclusive="left")]


def test_two_years_out_of_sample_fail_the_longevity_gate_and_three_pass_it():
    short = {g["gate"]: g for g in result(oos_facts(24 * 30, 300, 0.004))["gates"].obj}
    assert not short["out-of-sample years"]["pass"] and short["recent months"]["pass"]
    assert {g["gate"]: g for g in result(oos_facts(40 * 30, 300, 0.004))["gates"].obj}["out-of-sample years"]["pass"]


def test_an_edge_that_decays_in_the_last_year_fails_only_the_recent_months_gate():
    row = result(oos_facts(40 * 30, 300, 0.004, recent_edge=-0.004))
    assert "recent months" in failed(row) and "out-of-sample years" not in failed(row)


def test_a_low_turnover_edge_passes_on_daily_returns_and_a_high_turnover_one_is_unchanged():
    row = result(oos_facts(40 * 30, 12, 0.004))
    assert "out-of-sample trades" not in failed(row) and "expectancy interval low" not in failed(row)
    assert row["score"] >= C["ready_score"] and row["trades"] == 12
    assert result(good_facts())["score"] == pytest.approx(confidence.scores(confidence.evidence(good_facts()["walkforward"], C), C)[PAIR])


def test_a_low_turnover_noise_rule_fails_the_daily_interval():
    hits = 0
    for seed in range(20):
        row = result(oos_facts(40 * 30, 12, 0.0, seed=seed + 100))
        hits += "expectancy interval low" not in failed(row)
    assert hits / 20 < 0.05 + 0.10


def test_a_rule_with_too_few_years_gets_no_daily_path():
    row = result(oos_facts(24 * 30, 12, 0.004))
    assert {"out-of-sample trades", "out-of-sample years"} <= set(failed(row))
