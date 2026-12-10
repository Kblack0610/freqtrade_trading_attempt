#!/usr/bin/env python3
"""Whether the system on an exchange has earned real money (tr-500). Advice for a human: nothing here touches a bot,
and lab/crypto/bot.py refuses real money whatever this says. Only the system's strategies (lab/families/generate.py
system_names) get a row; every walk-forward result still forms the population the score shrinks toward.

The score is 100 x P(true net expectancy per trade > 0): each strategy's pooled walk-forward result, shrunk
toward the population of everything walk-forward has tried (metrics.shrink). It is one number beside hard gates,
not a blend of them, because no weighting of these gates has any evidence behind it. Ready means every gate in
lab/core/gates.toml [confidence] passes, the score included. It means worth a small capped experiment, not safe.

Out of sample means the tuned returns: months hyperopt never saw. So the score is about tuning on the months
before and trading the next, and the walk-forward candidates were themselves chosen on a trailing year.

Retiring is its own test, apart from lab/money/watcher.py's hard stop on capital: decay() runs a one-sided CUSUM (Page 1954;
a sequential probability ratio test restarted at zero) over a bot's closed dry-run trades, against the low end of
the strategy's out-of-sample interval. A crossing is the "not decayed" gate failing. One bad week cannot cross the bar; a sustained run of trades below the out-of-sample edge does.

Every run first adds what was tried to the trial register, `trials`, which keeps a row when its strategy goes:
each strategy x exchange as it stands and with each tuned parameter set. The effective trial count is the crypto
lab's share of the register (risk.trial_count over every venue but other_lanes) at the window's effective share
(metrics.effective_trials).

Run alone with `python lab/crypto/confidence.py`; lab/crypto/analyze.py and lab/crypto/walkforward.py run it.
"""

import datetime as dt
import json
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from psycopg.types.json import Jsonb
from scipy.stats import norm

from lab.core import config as core_config
from lab.inputs import call_rules
from lab import metrics
from lab.core import risk
from lab.core import readiness
from lab.crypto import robustness
from lab.families import generate
from lab.core.db import connect
from lab.events import venues as market_venues
from lab.core.config import gate

USER_DATA = Path(os.environ.get("FT_USER_DATA", Path(__file__).resolve().parents[2] / "user_data"))
REGISTER = [
    "INSERT INTO trials (strategy, exchange, variant) SELECT DISTINCT strategy, exchange, 'as-is' "
    "FROM strategy_windows ON CONFLICT DO NOTHING",
    "INSERT INTO trials (strategy, exchange, variant) SELECT DISTINCT strategy, exchange, md5(params::text) "
    "FROM walkforward WHERE params IS NOT NULL ON CONFLICT DO NOTHING",
    "INSERT INTO trials (strategy, exchange, variant) SELECT w.strategy, w.exchange, "
    "'robustness:' || md5(jsonb_build_array(w.params, w.robustness->'_settings', r.key)::text) "
    "FROM walkforward w CROSS JOIN LATERAL jsonb_each(coalesce(w.robustness, '{}'::jsonb)) r "
    "WHERE r.key <> '_settings' ON CONFLICT DO NOTHING",
    "INSERT INTO trials (strategy, exchange, variant) SELECT name, '', 'load-failed' "
    "FROM strategies WHERE load_error IS NOT NULL ON CONFLICT DO NOTHING",
]
# Live trading as the fills view (migration 047) holds it, on this lane's venues only: a market venue's fills are the
# betting lane's, a drill's proves an order path, not a strategy, a call (lab/inputs/calls.py) is scored on its own page,
# and a paper fill, event contract or stock (lab/stocks/paper.py), is the paper league's. The venue list binds market_venues().
LIVE = """
SELECT strategy, venue, min(open_date), count(*) FILTER (WHERE NOT is_open),
       count(*) FILTER (WHERE NOT is_open AND exit_reason ILIKE '%%stop%%')
FROM fills WHERE source NOT IN ('drill', 'call', 'paper') AND NOT (venue = ANY(%s)) GROUP BY 1, 2
"""


LIVE_RETURNS = """
SELECT strategy, venue, profit_ratio FROM fills
WHERE source NOT IN ('drill', 'call', 'paper') AND NOT (venue = ANY(%s)) AND NOT is_open AND profit_ratio IS NOT NULL
ORDER BY close_date, fill_id
"""

PAIRS = """
SELECT t.strategy, t.exchange, count(*), sum(t.profit_ratio)
FROM walkforward_trades t JOIN walkforward w USING (strategy, exchange, fold_start)
WHERE t.variant = 'tuned' AND w.ok AND w.test_end <= %s AND t.close_date < %s
GROUP BY t.strategy, t.exchange, t.pair
"""


def venue_fee(exchange: str) -> float | None:
    path = USER_DATA / "exchanges" / f"{exchange}.json"
    return json.loads(path.read_text()).get("fee") if path.is_file() else None


def other_lanes() -> list[str]:
    """The venues whose trials are other lanes' tries: lab/events/backtest.py registers event-contract variants under
    their venue and lab/inputs/call_rules.py its rules under 'calls'. The crypto lab's count is everything else."""
    return [*market_venues(), call_rules.EXCHANGE]


def register(conn) -> int:
    for sql in REGISTER:
        conn.execute(sql)
    return risk.trial_count(conn, other_lanes(), others=True)


def load_facts(conn, cfg: dict) -> dict:
    """Each strategy's bias checks, its analysis windows, yearly returns and most correlated peer, its walk-forward folds
    before the lockbox, and each venue's overfit probability."""
    strategies = {}
    for name, file, startup, err in conn.execute("SELECT name, file, startup_candle_count, load_error FROM strategies"):
        strategies[name] = {"file": file, "startup": startup, "load_error": err, "lookahead": None,
                            "lookahead_indicators": None, "recursive": None, "recursive_indicators": None}
    for name, kind, has_bias, ind in conn.execute("SELECT strategy, kind, has_bias, biased_indicators FROM bias_checks"):
        if name in strategies:
            strategies[name][kind] = has_bias
            strategies[name][f"{kind}_indicators"] = ind
    series: dict = {}
    cur = conn.cursor()
    cur.execute("SELECT * FROM strategy_windows")
    cols = [c.name for c in cur.description]
    for row in cur:
        r = dict(zip(cols, row))
        series.setdefault((r["strategy"], r["exchange"]), {"windows": {}, "years": [], "max_rho": None})
        series[(r["strategy"], r["exchange"])]["windows"][r["win"]] = r
    for s, e, year, days, ret in conn.execute(
            "SELECT strategy, exchange, extract(year FROM day)::int, count(*), "
            "exp(sum(ln(greatest(1 + ret, 1e-9)))) - 1 FROM strategy_daily GROUP BY 1, 2, 3 ORDER BY 1, 2, 3"):
        if (s, e) in series:
            series[(s, e)]["years"].append({"year": year, "days": days, "ret": ret})
    for s, e, other, rho in conn.execute(
            "SELECT DISTINCT ON (strategy, exchange) strategy, exchange, other, rho FROM correlations "
            "ORDER BY strategy, exchange, abs(rho) DESC"):
        if (s, e) in series:
            series[(s, e)]["max_rho"] = (rho, other)
    walkforward: dict = {}
    cur.execute("SELECT * FROM walkforward WHERE ok AND test_end <= %s ORDER BY strategy, exchange, fold_start",
                (cfg["lockbox"]["start"],))
    cols = [c.name for c in cur.description]
    for row in cur:
        r = dict(zip(cols, row))
        walkforward.setdefault((r["strategy"], r["exchange"]), []).append(r)
    overfit = {(e, w): pbo for e, w, pbo in conn.execute("SELECT exchange, win, pbo FROM overfit")}
    return {"strategies": strategies, "series": series, "walkforward": walkforward, "overfit": overfit,
            "system": generate.system_names()}


def load(conn, cfg: dict, now: dt.datetime | None = None) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc)
    facts = load_facts(conn, cfg)
    daily: dict = {}
    lockbox = cfg["lockbox"]["start"]
    for s, e, day, ret in conn.execute("SELECT strategy, exchange, day, ret FROM strategy_daily WHERE day < %s "
                                       "ORDER BY 1, 2, 3", (lockbox,)):
        daily.setdefault((s, e), []).append((day, ret))
    facts["daily"] = {k: pd.Series(dict(v), dtype=float) for k, v in daily.items()}
    reg = pd.DataFrame(conn.execute("SELECT day, btc_close, trend FROM regimes ORDER BY day").fetchall(),
                       columns=["day", "btc_close", "trend"]).set_index("day")
    facts["close"], facts["trend"] = reg["btc_close"].astype(float), reg["trend"]
    oos: dict = {}
    for s, e, day, ret in conn.execute("SELECT strategy, exchange, day, ret FROM walkforward_daily WHERE variant = 'tuned' "
                                       "AND day < %s ORDER BY 1, 2, 3", (lockbox,)):
        oos.setdefault((s, e), {})[pd.Timestamp(day)] = ret
    facts["oos"] = {k: pd.Series(v, dtype=float) for k, v in oos.items()}
    facts["drift"] = {}
    for s, e, gap, n, gaps in conn.execute("SELECT strategy, exchange, gap, gap_trades, gaps FROM drift "
                                           "WHERE gap IS NOT NULL ORDER BY gap_trades"):
        facts["drift"][(s, e)] = {"gap": gap, "trades": n, "gaps": gaps or []}  # most trades last, so that bot's gap stands
    facts["live"] = {(s, e): {"since": since, "closed": closed, "stopouts": stops}
                     for s, e, since, closed, stops in conn.execute(LIVE, (market_venues(),))}
    facts["live_returns"] = {}
    for s, e, ret in conn.execute(LIVE_RETURNS, (market_venues(),)):
        facts["live_returns"].setdefault((s, e), []).append(ret)
    facts["pairs"] = {}
    for s, e, n, total in conn.execute(PAIRS, (lockbox, lockbox)):
        facts["pairs"].setdefault((s, e), []).append((n, total))
    facts["now"] = now
    return facts


def interval(returns, seed: int, cfg: dict, groups=None) -> dict:
    """Per-trade net returns in time order with the mean's block-bootstrap interval: what scores() reads. Its callers
    are walk-forward folds here and event-contract backtests (lab/events/backtest.py). With `groups` (each trade's
    event) the bootstrap resamples whole events instead of blocks, since contracts on one event move together."""
    x = np.asarray(returns, dtype=float)
    lo, hi = (metrics.block_mean_ci(x, seed, level=cfg["expectancy_level"]) if groups is None else
              metrics.cluster_mean_ci(x, groups, seed, level=cfg["expectancy_level"]))
    return {"returns": x, "trades": len(x), "mean": float(x.mean()) if len(x) else None, "lo": lo, "hi": hi}


def evidence(walkforward: dict, cfg: dict) -> dict:
    """Each pair's pooled tuned returns, in fold order, with their interval and each month's expectancy."""
    return {(s, e): {**interval(np.concatenate([np.asarray(f["tuned_returns"] or [], dtype=float) for f in folds]),
                                metrics.seed_of(s, e, "confidence"), cfg),
                     "months": [f["tuned_expectancy"] for f in folds if f["tuned_trades"]]}
            for (s, e), folds in walkforward.items()}


def scores(ev: dict, cfg: dict) -> dict:
    """100 x P(true expectancy > 0) for every pair with enough trades, once there are enough such pairs."""
    members = [p for p, e in ev.items() if e["trades"] >= cfg["min_member_trades"] and e["lo"] is not None
               and e["hi"] > e["lo"]]
    if len(members) < cfg["min_population"]:
        return {}
    z = norm.ppf((1 + cfg["expectancy_level"]) / 2)
    mean, sd = metrics.shrink(np.array([ev[p]["mean"] for p in members]),
                              np.array([(ev[p]["hi"] - ev[p]["lo"]) / (2 * z) for p in members]))
    return {p: float(100 * norm.cdf(m / s)) for p, m, s in zip(members, mean, sd)}


def deflated(daily: pd.Series | None, w: dict, trials: int) -> tuple[float | None, float | None]:
    """The window's deflated Sharpe with the register's trial count, and that count."""
    if daily is None or not w.get("start_day") or not w.get("trials") or not w.get("trials_raw"):
        return None, None
    r = daily[(daily.index >= w["start_day"]) & (daily.index <= w["end_day"])]
    n = max(trials, w["trials_raw"]) * w["trials"] / w["trials_raw"]
    dsr = risk.deflated_sharpe(r, n)
    return (None, None) if dsr is None else (dsr, n)


def oos_daily(folds: list[dict], oos: pd.Series | None) -> pd.Series:
    """The tuned out-of-sample daily returns over every calendar day of the test months, zero where nothing closed."""
    days = [d for f in folds if f.get("params") for d in pd.date_range(f["fold_start"], f["test_end"], inclusive="left")]
    return (oos if oos is not None else pd.Series(dtype=float)).reindex(pd.DatetimeIndex(days)).fillna(0.0)


def backtest_length(folds: list[dict], oos: pd.Series | None, trials: int, c: dict) -> tuple[float, float | None, bool]:
    """The tuned out-of-sample years (calendar days of the test months, zero where nothing closed), the years
    metrics.min_backtest_years asks for at the register's size, and whether the first reaches min_btl_ratio times
    the second."""
    r = oos_daily(folds, oos)
    years = len(r) / risk.YEAR
    sd = r.std(ddof=1) if len(r) > 1 else 0.0
    sharpe = float(r.mean() / sd * np.sqrt(risk.YEAR)) if sd and np.isfinite(sd) else None
    need = metrics.min_backtest_years(sharpe, trials)
    return years, need, need is not None and years >= c["min_btl_ratio"] * need


def low_turnover(pair: tuple, facts: dict, ev: dict, c: dict) -> dict | None:
    """The daily-return path for a rule that trades too rarely to reach min_oos_trades: judged instead on at least
    min_oos_years of daily returns, with the mean's block-bootstrap interval and a score of 100 x P(daily mean > 0)
    read off that interval. None for a rule with enough trades, or too few years to be judged this way."""
    r = oos_daily(facts["walkforward"].get(pair, []), facts["oos"].get(pair))
    if ev["trades"] >= c["min_oos_trades"] or len(r) / risk.YEAR < c["min_oos_years"]:
        return None
    lo, hi = metrics.block_mean_ci(r.to_numpy(), metrics.seed_of(*pair, "daily"), level=c["expectancy_level"])
    mean = float(r.mean())
    se = None if lo is None else (hi - lo) / (2 * norm.ppf((1 + c["expectancy_level"]) / 2))
    return {"days": len(r), "mean": mean, "lo": lo, "hi": hi, "score": float(100 * norm.cdf(mean / se)) if se else None}


def longevity_gates(pair: tuple, facts: dict, c: dict) -> list[dict]:
    """At least min_oos_years of out-of-sample days spanning all 3 BTC trend buckets, and the newest recent_months of
    them not negative."""
    r = oos_daily(facts["walkforward"].get(pair, []), facts["oos"].get(pair))
    years = len(r) / risk.YEAR
    buckets = facts["trend"].reindex(r.index.date).value_counts() if len(r) else pd.Series(dtype=int)
    spanned = sorted(k for k, n in buckets.items() if n >= c["min_regime_days"])
    recent = r[r.index > r.index.max() - pd.DateOffset(months=c["recent_months"])] if len(r) else r
    return [
        gate("out-of-sample years", f"{years:.1f} y, {len(spanned)} of 3 trend buckets",
             f">= {c['min_oos_years']} y spanning 3 trend buckets of >= {c['min_regime_days']} days",
             years >= c["min_oos_years"] and len(spanned) == 3),
        gate("recent months", f"{recent.sum():+.1%}" if len(recent) else None,
             f"out-of-sample return of the newest {c['recent_months']} months >= 0", bool(len(recent)) and recent.sum() >= 0),
    ]


def regime_spread(daily: pd.Series | None, trend: pd.Series, cfg: dict) -> tuple[str | None, bool]:
    if daily is None or trend.empty:
        return None, False
    bucket = trend.reindex(daily.index)
    by = daily.groupby(bucket).agg(["sum", "count"])
    by = by[by["count"] >= cfg["min_regime_days"]]["sum"]
    gain = by[by > 0].sum()
    ok = (len(by) == 3 and int((by < 0).sum()) <= cfg["max_negative_regimes"]
          and gain > 0 and by.max() / gain <= cfg["max_regime_share"])
    return ", ".join(f"{k} {v:+.0%}" for k, v in by.items()) or None, bool(ok)


def league_alpha(facts: dict, c: dict) -> float:
    """The anytime-valid level for one sequence: alpha split by Bonferroni over the paper bots live now, so the
    league-wide false pass rate stays at alpha however often the nightly job reads them."""
    return c["anytime_alpha"] / max(1, len(facts["live"]))


def expectancy_bound(returns, alpha: float, c: dict) -> tuple[float | None, float | None]:
    """The anytime-valid interval of the mean paper return per closed trade, as of the last one."""
    if not len(returns):
        return None, None
    lo, hi = metrics.confidence_sequence(returns, *c["live_return_bounds"], alpha)
    return float(lo[-1]), float(hi[-1])


def live_gate(live: dict | None, returns, close: pd.Series, now: dt.datetime, c: dict, alpha: float) -> dict:
    need = (f"paper expectancy sequence low > 0 at alpha {alpha:.4f}; >= {c['min_live_days']} days, "
            f"BTC down {c['min_live_btc_drop']:.0%}, {c['min_live_stopouts']} stop-out")
    if not live:
        return gate("dry run", "no bot", need, False)
    days = (now - live["since"]).days
    seen = close[close.index >= live["since"].date()]
    drop = metrics.max_drawdown(seen.pct_change().dropna().to_numpy()) if len(seen) > 1 else 0.0
    lo, hi = expectancy_bound(returns, alpha, c)
    seq = "no trades" if lo is None else f"expectancy {lo:+.4f} to {hi:+.4f}" + (" (failed early)" if hi < 0 else "")
    return gate("dry run", f"{days} days, {live['closed']} trades, {seq}, BTC down {drop:.0%}, {live['stopouts']} stop-outs",
                need, lo is not None and lo > 0 and days >= c["min_live_days"]
                and drop >= c["min_live_btc_drop"] and live["stopouts"] >= c["min_live_stopouts"])


def drift_gate(d: dict | None, width: float | None, alpha: float, c: dict) -> dict:
    """The paper-minus-backtest gap sequence sits inside the expectancy interval's half width: an equivalence test."""
    need = f"gap sequence inside +-the expectancy interval half width at alpha {alpha:.4f}"
    if d is None or width is None or not d.get("gaps"):
        return gate("drift", None if d is None else d["gap"], need, False)
    b = c["drift_bound"]
    lo, hi = metrics.confidence_sequence(d["gaps"], -b, b, alpha)
    lo, hi = float(lo[-1]), float(hi[-1])
    note = " (failed early)" if lo > width or hi < -width else ""
    return gate("drift", f"{d['gap']:+.4f}, sequence {lo:+.4f} to {hi:+.4f} over {len(d['gaps'])} trades{note}", need,
                lo >= -width and hi <= width)


def decay(live, ev: dict, c: dict) -> dict | None:
    """CUSUM of the log-likelihood ratio, no edge against the out-of-sample low end, over live trades in close order.

    Normal trades with the pooled out-of-sample standard deviation: H0 mean is the interval's low end (the worst edge
    the walk-forward still supports), H1 mean is zero. The statistic floors at zero, so old good trades bank nothing.
    The bar is ln(decay_false_alarm_trades), Lorden's bound: if the edge is at least the low end, one false alarm
    takes that many trades on average. None when there is no edge to decay from or no live trade."""
    x = np.asarray(live, dtype=float)
    r = np.asarray(ev["returns"], dtype=float)
    if not len(x) or ev["lo"] is None or ev["lo"] <= 0 or len(r) < c["min_member_trades"] or not r.std(ddof=1):
        return None
    mu0, var = ev["lo"], r.var(ddof=1)
    step = (mu0 / var) * (mu0 / 2 - x)
    stat, peak, at = 0.0, 0.0, None
    bar = float(np.log(c["decay_false_alarm_trades"]))
    for i, v in enumerate(step, 1):
        stat = max(0.0, stat + v)
        peak = max(peak, stat)
        if at is None and stat >= bar:
            at = i
    return {"stat": stat, "peak": peak, "bar": bar, "trades": len(x), "at": at}


def decay_gate(d: dict | None, c: dict) -> dict:
    need = (f"CUSUM under ln({c['decay_false_alarm_trades']}) = {np.log(c['decay_false_alarm_trades']):.1f}: live trades "
            "not sustained below the out-of-sample low end")
    if d is None:
        return gate("not decayed", "nothing to test", need, True)
    value = (f"decayed at trade {d['at']} of {d['trades']}" if d["at"]
             else f"{d['stat']:.1f} of {d['bar']:.1f}, {d['trades']} trades")
    return gate("not decayed", value, need, d["at"] is None)


def without_best_pair(pairs: list[tuple] | None) -> float | None:
    """Expectancy of every trade outside the strategy's most profitable pair, from (trades, summed return) per pair."""
    if not pairs or len(pairs) < 2:
        return None
    rest = sorted(pairs, key=lambda p: p[1])[:-1]
    return sum(p[1] for p in rest) / sum(p[0] for p in rest)


def venue_agreement(strategy: str, ev: dict, cfg: dict) -> tuple[int, int]:
    """On how many venues this strategy's out-of-sample expectancy is positive, of those with enough trades."""
    means = [v["mean"] for (s, _), v in ev.items() if s == strategy and v["trades"] >= cfg["min_member_trades"]]
    return sum(m > 0 for m in means), len(means)


def slippage_gate(ev: dict, c: dict) -> dict:
    sweep = c["slippage_sweep"]
    values = [f"{cost:.2%}: {ev['lo'] - cost:+.4f}" for cost in sweep] if ev["lo"] is not None else []
    return gate("slippage sweep", ", ".join(values) or None, "interval low > 0 at every extra round-trip cost",
                bool(sweep) and ev["lo"] is not None and all(ev["lo"] > cost for cost in sweep))


def survivorship_gate(pair: tuple, folds: list[dict], c: dict) -> dict:
    """The newest survivorship_folds tuned folds rerun over the pairs the venue listed in each test month
    (lab/crypto/survivorship.py): every one rerun, their candles covering survivorship_min_coverage of what those pairs
    should hold, min_member_trades pooled, and the pooled interval low above zero. The value names the gap: the
    reruns' mean return a trade less the same folds' on the whitelist."""
    strategy, exchange = pair
    need = (f"point-in-time universe reruns of the newest {c['survivorship_folds']} folds: candles >= "
            f"{c['survivorship_min_coverage']:.0%} covered, >= {c['min_member_trades']} trades, interval low > 0")
    if exchange not in c["survivorship_venues"]:
        return gate("survivorship", f"not tested: no point-in-time universe on {exchange}", need, False)
    folds = sorted((f for f in folds if f.get("params")), key=lambda f: f["fold_start"])[-c["survivorship_folds"]:]
    done = [f["survivorship"] for f in folds if f.get("survivorship")]
    if not done:
        return gate("survivorship", "not run: no fold rerun on its point-in-time universe yet", need, False)
    expected = sum(d["expected"] for d in done)
    cov = sum(d["present"] for d in done) / expected if expected else 0.0
    failed = [d["error"] for d in done if not d["ok"] and not d["error"].startswith("not run")]
    ran = [f for f in folds if (f.get("survivorship") or {}).get("ok")]
    head = (f"{len(ran)} of {len(folds)} folds rerun on {sum(d['listed'] for d in done)} listed pair-months, "
            f"candles {cov:.0%} covered")
    if failed:
        return gate("survivorship", f"{head}; {len(failed)} reruns failed: {failed[0]}"[:300], need, False)
    if cov < c["survivorship_min_coverage"]:
        return gate("survivorship", f"{head}: under the coverage bar", need, False)
    ev = interval(np.concatenate([[], *(np.asarray(f["survivorship"]["returns"], dtype=float) for f in ran)]),
                  metrics.seed_of(strategy, exchange, "survivorship"), c)
    whitelist = np.concatenate([[], *(np.asarray(f["tuned_returns"] or [], dtype=float) for f in ran)])
    base = float(whitelist.mean()) if len(whitelist) else None
    gap = None if ev["mean"] is None or base is None else ev["mean"] - base
    fmt = lambda x: "n/a" if x is None else f"{x:+.4f}"  # noqa: E731
    value = (f"{head}; {ev['trades']} trades, mean {fmt(ev['mean'])} a trade against {fmt(base)} on the whitelist "
             f"(gap {fmt(gap)}), low {fmt(ev['lo'])}")
    ok = (len(ran) == len(folds) and ev["trades"] >= c["min_member_trades"] and ev["lo"] is not None and ev["lo"] > 0)
    return gate("survivorship", value, need, ok)


NOT_RUN = "not run: other gates not cleared"
FAMILIES = (("delay", "entry delay"), ("nudge", "parameter nudges"), ("detail", "timeframe detail"))
REPLAYED = tuple(label for _, label in FAMILIES[:2])  # the gates lab/crypto/walkforward.py replay_folds feeds


def cleared(others: list[dict], c: dict) -> bool:
    """Whether a pair passes every gate [confidence] replay_after names, so its entry delay and parameter nudge replays
    are worth running. A name matches its gate or one whose label it starts, as 'deflated Sharpe, 40 trials' does."""
    names = c["replay_after"]
    match = {n: [g for g in others if g["gate"] == n or g["gate"].startswith(n + ", ")] for n in names}
    if unknown := [n for n, found in match.items() if not found or n in REPLAYED]:
        raise ValueError(f"[confidence] replay_after names no prerequisite gate: {', '.join(unknown)}")
    return all(g["pass"] for found in match.values() for g in found)


def robustness_gates(folds: list[dict], pair: tuple, c: dict, others: list[dict] | None = None) -> list[dict]:
    """Entry delay, parameter nudges and timeframe detail. With others, the pair's remaining gates, entry delay or
    parameter nudges with a scenario not stored fail as not run unless cleared() passes on them and timeframe detail;
    stored evidence always shows, so a pair replayed once keeps its reading when the trial count moves."""
    pooled: dict = {}
    settings = robustness.settings(c)
    errors: dict = {kind: [] for kind, _ in FAMILIES}
    missing = {kind for kind, _ in FAMILIES} if not folds else set()
    for f in folds:
        expected = robustness.plan(c, f.get("params") or {})
        stored = f.get("robustness") or {}
        for name in expected:
            kind = robustness.kind(name)
            r = stored.get(name) or {}
            if not r or stored.get("_settings") != settings:
                missing.add(kind)
            if stored.get("_settings") != settings:
                r = {"error": "missing or stale experiment settings"}
            values = r.get("returns")
            if not r.get("ok") or values is None or not np.isfinite(values).all():
                errors[kind].append(f"{f['fold_start']}: {name}: {r.get('error') or 'missing or invalid evidence'}")
            else:
                pooled.setdefault(name, []).extend(values)
    out = []
    need = f"all scenarios, >= {c['min_member_trades']} trades each, interval low > 0"
    for kind, label in FAMILIES:
        tested = []
        ok = bool(folds) and not errors[kind]
        for name, values in pooled.items():
            if robustness.kind(name) != kind:
                continue
            ev = interval(values, metrics.seed_of(*pair, name), c)
            passed = ev["trades"] >= c["min_member_trades"] and ev["lo"] is not None and ev["lo"] > 0
            ok = ok and passed
            tested.append(f"{name}: {ev['trades']} trades, low {ev['lo']}")
        out.append(gate(label, "; ".join(errors[kind] + tested) or "no evidence", need, ok and bool(tested)))
    if others is not None and not cleared([*others, out[2]], c):
        out[:2] = [gate(label, NOT_RUN, need, False) if kind in missing else g for (kind, label), g in zip(FAMILIES[:2], out)]
    return out


def gates(pair: tuple, facts: dict, ev: dict | None, score: float | None, trials: int, cfg: dict,
          venues: tuple[int, int] = (0, 0)) -> list[dict]:
    """Every gate for one strategy and exchange, passed or not, in a fixed order."""
    c = cfg["confidence"]
    strategy, exchange = pair
    s = facts["strategies"].get(strategy) or {"lookahead": None, "recursive": None}
    series = facts["series"].get(pair) or {"windows": {}}
    w = series["windows"].get(c["window"]) or {}
    daily = facts["daily"].get(pair)
    ev = ev or {"returns": [], "trades": 0, "mean": None, "lo": None, "hi": None, "months": []}
    pbo = facts["overfit"].get((exchange, c["window"]))
    dsr, n = deflated(daily, w, trials)
    months = ev["months"]
    share = sum(m > 0 for m in months) / len(months) if months else None
    years, need_years, btl_ok = backtest_length(facts["walkforward"].get(pair, []), facts["oos"].get(pair), trials, c)
    regime, regime_ok = regime_spread(daily, facts["trend"], c)
    hold, worst, paid = w.get("hold_excess_lo"), w.get("worst_open"), w.get("fee_per_trade")
    fee = venue_fee(exchange)
    stressed = None if ev["mean"] is None or paid is None else (ev["mean"] + paid) * c["stress_gross_share"] - paid
    d = facts["drift"].get(pair)
    alpha = league_alpha(facts, c)
    width = None if ev["lo"] is None else (ev["hi"] - ev["lo"]) / 2
    bias = [k for k in ("lookahead", "recursive") if s[k] is not False]
    stage = cfg["book"]["stages"][0]
    fall = metrics.reorder_drawdown(np.asarray(ev["returns"]) * stage["stake"] / stage["capital"],
                                    metrics.seed_of(strategy, exchange, "reorder")) if ev["trades"] else None
    rest = without_best_pair(facts["pairs"].get(pair))
    low = low_turnover(pair, facts, ev, c)
    if low:
        score = low["score"]
    head = [
        gate("bias", ("not clean: " + ", ".join(bias)) if bias else "clean", "lookahead and recursive clean", not bias),
        survivorship_gate(pair, facts["walkforward"].get(pair, []), c),
        gate("costs", paid, f"within {c['fee_tolerance']:.0%} of 2 x {fee}",
             paid is not None and bool(fee) and abs(paid / (2 * fee) - 1) <= c["fee_tolerance"]),
        gate("out-of-sample trades", f"{ev['trades']}, judged on {low['days']} daily returns" if low else ev["trades"],
             f">= {c['min_oos_trades']}, or >= {c['min_oos_years']} y of daily returns", bool(low) or ev["trades"] >= c["min_oos_trades"]),
        gate("expectancy interval low", (low or ev)["lo"],
             f"> 0 at {c['expectancy_level']:.0%}" + (" of the daily mean" if low else ""), (low or ev)["lo"] is not None and (low or ev)["lo"] > 0),
        gate(f"deflated Sharpe, {n:.0f} trials" if n else "deflated Sharpe", dsr, f">= {c['min_dsr']}",
             dsr is not None and dsr >= c["min_dsr"]),
        gate("overfit probability", pbo, f"<= {c['max_pbo']}", pbo is not None and pbo <= c["max_pbo"]),
        gate("minimum backtest length", None if need_years is None else f"{years:.1f} y of {need_years:.1f} y",
             f"out-of-sample years >= {c['min_btl_ratio']:g} x 2 ln({trials}) / SR^2", btl_ok),
        gate("months positive", None if share is None else f"{sum(m > 0 for m in months)} of {len(months)}",
             f">= {c['min_folds_positive']:.0%} of >= {c['min_folds']}",
             len(months) >= c["min_folds"] and share >= c["min_folds_positive"]),
        gate("regime spread", regime, f"3 buckets, <= {c['max_negative_regimes']} negative, "
             f"none over {c['max_regime_share']:.0%} of profit", regime_ok),
        *longevity_gates(pair, facts, c),
        gate("excess over hold, low", hold, f"> {c['hold_excess_lo_above']}",
             hold is not None and hold > c["hold_excess_lo_above"]),
        gate("worst open loss", worst, f">= -{c['max_open_loss']}", worst is not None and worst >= -c["max_open_loss"]),
        gate("cost stress", stressed, f"> 0 at {c['stress_gross_share']:.0%} of the gross edge",
             stressed is not None and stressed > 0),
        slippage_gate(ev, c),
    ]
    tail = [
        gate("trades reordered, worst fall", fall, f"<= {cfg['book']['hard_stop']} at Stage 1 stake",
             fall is not None and fall <= cfg["book"]["hard_stop"]),
        gate("without its best pair", rest, "> 0", rest is not None and rest > 0),
        gate("venues agreeing", f"{venues[0]} of {venues[1]}", f">= {c['min_venues_agreeing']}",
             venues[0] >= c["min_venues_agreeing"]),
        drift_gate(d, width, alpha, c),
        live_gate(facts["live"].get(pair), facts["live_returns"].get(pair, []), facts["close"], facts["now"], c, alpha),
        decay_gate(decay(facts["live_returns"].get(pair, []), ev, c), c),
        gate("score", score, f">= {c['ready_score']}", score is not None and score >= c["ready_score"]),
    ]
    return [*head, *robustness_gates(facts["walkforward"].get(pair, []), pair, c, [*head, *tail]), *tail]


def rows(facts: dict, trials: int, cfg: dict) -> list[dict]:
    ev = evidence(facts["walkforward"], cfg["confidence"])
    score = scores(ev, cfg["confidence"])
    out = []
    for pair in sorted(p for p in set(facts["series"]) | set(ev) if p[0] in facts["system"]):
        g = gates(pair, facts, ev.get(pair), score.get(pair), trials, cfg, venue_agreement(pair[0], ev, cfg["confidence"]))
        e = ev.get(pair) or {}
        low = low_turnover(pair, facts, {"trades": e.get("trades", 0)}, cfg["confidence"])
        out.append({"venue": pair[1], "strategy": pair[0], "score": low["score"] if low else score.get(pair), "ready": all(x["pass"] for x in g),
                    "passed": sum(x["pass"] for x in g), "trades": e.get("trades", 0), "expectancy": e.get("mean"),
                    "trials": trials, "gates": Jsonb(g)})
    return out


def cleared_pairs(conn, cfg: dict) -> set[tuple]:
    """The strategy x exchange pairs passing cleared(): the ones lab/crypto/walkforward.py replays. It reads what run()
    reads, so the two agree."""
    trials = register(conn)
    facts = load(conn, cfg)
    return {(r["strategy"], r["venue"]) for r in rows(facts, trials, cfg)
            if cleared([g for g in r["gates"].obj if g["gate"] not in REPLAYED], cfg["confidence"])}


def run(conn, cfg: dict | None = None) -> dict:
    cfg = cfg or core_config.load_config()
    trials = register(conn)
    facts = load(conn, cfg)
    out = rows(facts, trials, cfg)
    readiness.store(conn, readiness.CRYPTO, out)
    return {"confidence": len(out), "confidence_ready": sum(r["ready"] for r in out), "trial_register": trials,
            "decayed": sum(not g["pass"] for r in out for g in r["gates"].obj if g["gate"] == "not decayed")}


if __name__ == "__main__":
    with connect(autocommit=True) as c:
        print(f"confidence: {run(c)}", flush=True)
    sys.exit(0)
