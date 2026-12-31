#!/usr/bin/env python3
"""The real-money gates on the engine (P7), and the one verdict on whether the system has an edge. Advice for a human:
nothing here sends an order, and lab/money/guard.py's GUARD_LIFTED stays False until a human lifts it by PR.

  python -m lab.system.gates          # read the books, store the readiness row, print the verdict
  python -m lab.system.gates parity   # SystemD against the engine on the stored closes of every coin

The numbers are the ones of lab/core/gates.toml [confidence], set on 2026-11-30 and unchanged. Gates that read daily net
returns read the replay's `system_daily` (every day before the lockbox date) and the paper book's. Five of the old gates
had no meaning for this engine and read like this instead:

  at least one stop-out on paper   -> a paper position closed or reversed at a loss by its forecast
  beats holding BTC                -> beats holding the same instruments, equal by group, at the same average exposure
  positive on 2 venues             -> positive in 2 asset groups (the price move of each group's positions)
  holds without its best pair      -> holds without its best instrument
  replay on 1-minute candles       -> dropped: the engine trades daily bars. The one-day delay replay stays

The delay replay and the group and instrument splits are worked from the stored positions: each day's move is the
position held at the end of the day before, times the close's change. Costs, funding and borrow are not split by
instrument, so a group's or an instrument's figure is its price move before them.

The verdict is `edge` when the replay's expectancy interval low is above zero, the deflated Sharpe clears its bar and
the system beats holding; `ready` when every gate passes, which includes 90 paper days and so cannot be true early. With
no replay stored it is `not tested`, which refuses like a failure. Survivorship is a gate that fails as not tested until
the delisted-coin prices are in the database (P8).
"""

import ast
import datetime as dt
import math
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
from psycopg.types.json import Jsonb

from lab import forecasts, metrics
from lab.core import config as core_config
from lab.core import readiness, risk
from lab.core.config import gate
from lab.system import engine, store
from lab.system.instruments import Registry, load_registry
from lab.system.rules import RuleSet, load_rules

YEAR = risk.YEAR
HOLD_LEVEL = 0.90  # the level of the beats-holding interval, as metrics.hold_excess
PAPER_BOUNDS = (-0.10, 0.10)  # the range a day's paper return is assumed to stay in, for the anytime-valid interval
BOOK_NAME, VENUE = "system", "engine"
SYSTEMD = Path(__file__).resolve().parents[2] / "user_data" / "strategies" / "system" / "SystemD.py"
PARITY_TOLERANCE = 1e-9
NOT_TESTED = "not tested"


@dataclass(frozen=True)
class Rows:
    """One book's stored rows: net daily return, the units held at each day's end, the fills."""
    daily: pd.DataFrame  # indexed by day: equity, pnl, cost, funding, gross, borrow
    held: pd.DataFrame   # day x instrument
    fills: pd.DataFrame  # day, instrument, qty, price

    @property
    def returns(self) -> pd.Series:
        """Each day's profit over the equity it started with."""
        d = self.daily
        return (d["pnl"] / (d["equity"] - d["pnl"])).rename("ret")

    @property
    def start_equity(self) -> pd.Series:
        return self.daily["equity"] - self.daily["pnl"]


def rows_of(frames: dict[str, pd.DataFrame]) -> Rows:
    return Rows(frames["daily"], frames["held"], frames["fills"])


def last_marks(closes: dict[str, pd.Series], index: pd.DatetimeIndex) -> pd.DataFrame:
    """Each instrument's last close up to every day of `index`, however old (what the engine marks a position at)."""
    return pd.DataFrame({n: s.reindex(s.index.union(index)).ffill().reindex(index) for n, s in closes.items()})


def moves(held: pd.DataFrame, closes: dict[str, pd.Series], lag: int = 1) -> pd.DataFrame:
    """Each instrument's price move a day, in cash: the units held `lag` days before the day's start times the change of
    its mark. lag 1 is the book as run; lag 2 is every order filled a day later."""
    px = last_marks({n: closes[n] for n in held.columns if n in closes}, held.index)
    return (held.shift(lag)[px.columns] * px.diff()).fillna(0.0)


def monthly(r: pd.Series) -> pd.Series:
    return (1 + r).groupby(r.index.to_period("M")).prod() - 1


def ci_low(x, name: str, level: float) -> tuple[float | None, float | None]:
    return metrics.block_mean_ci(np.asarray(x, dtype=float), metrics.seed_of(BOOK_NAME, name), level=level)


def traded(rows: Rows) -> pd.Series:
    """The value of each day's fills over the equity the day started with, by the day each order was decided."""
    f = rows.fills
    value = (f["qty"].abs() * f["price"]).groupby(f["day"]).sum()
    return (value / rows.start_equity.reindex(value.index)).reindex(rows.daily.index).fillna(0.0)


def paid(rows: Rows) -> pd.Series:
    """What each day cost, as a fraction of the equity it started with: trade cost, funding paid and borrow paid."""
    d = rows.daily
    return (d["cost"] - d["funding"] - d["borrow"]) / rows.start_equity


def delayed_returns(rows: Rows, closes: dict[str, pd.Series]) -> pd.Series:
    """The replay with every order filled a day later: the price moves of the positions held a day longer, with each
    day's costs, funding and borrow a day later too."""
    d = rows.daily
    rest = d["pnl"] - moves(rows.held, closes).sum(axis=1).reindex(d.index).fillna(0.0)
    pnl = moves(rows.held, closes, lag=2).sum(axis=1).reindex(d.index).fillna(0.0) + rest.shift(1).fillna(0.0)
    return pnl / rows.start_equity


def hold_returns(closes: dict[str, pd.Series], registry: Registry, index: pd.DatetimeIndex) -> pd.Series:
    """Holding the registry's instruments with their handcrafted weights (equal by group), each day over those with a
    price, unlevered."""
    names = [n for n in registry.instruments if n in closes and len(closes[n])]
    w = pd.Series(registry.weights(names))
    ret = last_marks({n: closes[n] for n in names}, index).pct_change(fill_method=None)
    live = ret.notna()
    return (ret.fillna(0.0) * w).sum(axis=1) / (live * w).sum(axis=1).replace(0.0, np.nan)


def losing_closes(fills: pd.DataFrame) -> int:
    """Positions closed or reversed by an order that fills worse than the position's average entry. A position is closed
    when an order opposite to it is at least as large; the rest of a reversal opens a new one at that price."""
    units: dict[str, float] = {}
    entry: dict[str, float] = {}
    lost = 0
    for name, qty, px in fills[["instrument", "qty", "price"]].itertuples(index=False):
        h = units.get(name, 0.0)
        if h and qty * h < 0 and abs(qty) >= abs(h) * (1 - 1e-9):
            lost += (px < entry[name]) if h > 0 else (px > entry[name])
            units[name], entry[name] = h + qty, px
        elif h and qty * h > 0:
            units[name], entry[name] = h + qty, (abs(h) * entry[name] + abs(qty) * px) / abs(h + qty)
        elif h:
            units[name] = h + qty
        else:
            units[name], entry[name] = qty, px
        if abs(units[name]) < 1e-12:
            units[name] = 0.0
    return int(lost)


def replay_gates(rows: Rows, closes: dict[str, pd.Series], registry: Registry, trials: int, cfg: dict) -> list[dict]:
    """Every gate that reads the replay."""
    c = cfg["confidence"]
    r = rows.returns
    level = c["expectancy_level"]
    lo, hi = ci_low(r, "expectancy", level)
    sd = r.std(ddof=1) if len(r) > 1 else 0.0
    sharpe = float(r.mean() / sd * math.sqrt(YEAR)) if sd and np.isfinite(sd) else None
    years = len(r) / YEAR
    need = metrics.min_backtest_years(sharpe, max(trials, 1))
    dsr = risk.deflated_sharpe(r, trials) if len(r) else None
    months = monthly(r)
    share = float((months > 0).mean()) if len(months) else None
    btc = closes.get("BTC")
    trend = metrics.trend_buckets(btc, c["trend_band"]) if btc is not None else pd.Series(dtype=object)
    spanned = sorted(k for k, n in trend.reindex(r.index).value_counts().items() if n >= c["min_regime_days"])
    regime, regime_ok = metrics.bucket_spread(r, trend, c) if len(trend) else (None, False)
    recent = r[r.index > r.index.max() - pd.DateOffset(months=c["recent_months"])] if len(r) else r

    names = [n for n in registry.instruments if n in closes]
    hold = hold_returns(closes, registry, r.index)
    exposure = float((rows.daily["gross"] / rows.start_equity).mean())
    excess_lo, _ = ci_low(r - exposure * hold.fillna(0.0), "hold", HOLD_LEVEL)
    gross_cost = paid(rows)
    stressed = float((r.mean() + gross_cost.mean()) * c["stress_gross_share"] - gross_cost.mean())
    flow = traded(rows)
    sweep = {cost: ci_low(r - flow * cost / 2, f"slip{cost}", level)[0] for cost in c["slippage_sweep"]}
    delayed = delayed_returns(rows, closes)
    delay_lo, _ = ci_low(delayed, "delay", level)
    fall = metrics.reorder_drawdown(r.to_numpy(), metrics.seed_of(BOOK_NAME, "reorder")) if len(r) else None

    contrib = moves(rows.held, closes)
    by_instrument = contrib.sum()
    by_group = by_instrument.groupby(lambda n: registry.instruments[n].group).sum()
    rest = float(rows.daily["pnl"].sum() - by_instrument.max()) if len(by_instrument) else None
    return [
        gate("out-of-sample years", f"{years:.1f} y, {len(spanned)} of 3 trend buckets",
             f">= {c['min_oos_years']} y spanning 3 trend buckets of >= {c['min_regime_days']} days",
             years >= c["min_oos_years"] and len(spanned) == 3),
        gate("recent months", f"{recent.sum():+.1%}" if len(recent) else None,
             f"replay return of the newest {c['recent_months']} months >= 0", bool(len(recent)) and recent.sum() >= 0),
        gate("expectancy interval low", lo, f"> 0 at {level:.0%} of the daily mean", lo is not None and lo > 0),
        gate(f"deflated Sharpe, {trials} trials", dsr, f">= {c['min_dsr']}", dsr is not None and dsr >= c["min_dsr"]),
        gate("minimum backtest length", None if need is None else f"{years:.1f} y of {need:.1f} y",
             f"replay years >= {c['min_btl_ratio']:g} x 2 ln({trials}) / SR^2", need is not None and years >= c["min_btl_ratio"] * need),
        gate("months positive", None if share is None else f"{int((months > 0).sum())} of {len(months)}",
             f">= {c['min_folds_positive']:.0%} of >= {c['min_folds']}", len(months) >= c["min_folds"] and share >= c["min_folds_positive"]),
        gate("regime spread", regime, f"3 buckets, <= {c['max_negative_regimes']} negative, none over "
             f"{c['max_regime_share']:.0%} of profit", regime_ok),
        gate("excess over holding, low", excess_lo, f"> {c['hold_excess_lo_above']} at {HOLD_LEVEL:.0%}, over the same "
             f"{len(names)} instruments equal by group at {exposure:.0%} exposure",
             excess_lo is not None and excess_lo > c["hold_excess_lo_above"]),
        gate("cost stress", stressed, f"> 0 at {c['stress_gross_share']:.0%} of the gross edge", stressed > 0),
        gate("slippage sweep", ", ".join(f"{k:.2%}: {'n/a' if v is None else f'{v:+.5f}'}" for k, v in sweep.items()) or None,
             "interval low > 0 at every extra round-trip cost",
             bool(sweep) and all(v is not None and v > 0 for v in sweep.values())),
        gate("one-day delay", delay_lo, "interval low > 0 with every order filled a day later", delay_lo is not None and delay_lo > 0),
        gate("trades reordered, worst fall", fall, f"<= {cfg['book']['hard_stop']} of capital",
             fall is not None and fall <= cfg["book"]["hard_stop"]),
        gate("asset groups positive", ", ".join(f"{g} {v:+,.0f}" for g, v in by_group.items()) or None,
             f">= {c['min_venues_agreeing']} groups with a positive price move",
             int((by_group > 0).sum()) >= c["min_venues_agreeing"]),
        gate("without its best instrument", rest, "> 0 (total profit less the best instrument's price move)",
             rest is not None and rest > 0),
        gate("survivorship", f"{NOT_TESTED}: no delisted-coin prices in the database yet (P8)",
             "the replay on every listed and delisted pair, interval low > 0", False),
    ]


def paper_gates(paper: Rows | None, replay: Rows, closes: dict[str, pd.Series], cfg: dict) -> list[dict]:
    """Every gate that reads the paper book."""
    c = cfg["confidence"]
    if paper is None or paper.daily.empty:
        return [gate(n, f"{NOT_TESTED}: no paper day", need, False) for n, need in (
            ("paper days", f">= {c['min_live_days']} days"),
            ("paper BTC fall", f"BTC down >= {c['min_live_btc_drop']:.0%} while on paper"),
            ("paper stop-out", f">= {c['min_live_stopouts']} position closed or reversed at a loss by its forecast"),
            ("paper expectancy", "anytime-valid interval of the daily mean, low > 0"),
            ("not decayed", "CUSUM under its bar"))]
    r = paper.returns
    days = (r.index.max() - r.index.min()).days + 1
    btc = closes.get("BTC")
    seen = btc[(btc.index >= r.index.min()) & (btc.index <= r.index.max())] if btc is not None else pd.Series(dtype=float)
    drop = metrics.max_drawdown(seen.pct_change().dropna().to_numpy()) if len(seen) > 1 else 0.0
    stops = losing_closes(paper.fills)
    alpha = c["anytime_alpha"]
    lo_seq, hi_seq = metrics.confidence_sequence(r.to_numpy(), *PAPER_BOUNDS, alpha)
    lo, hi = float(lo_seq[-1]), float(hi_seq[-1])
    low, _ = ci_low(replay.returns, "expectancy", c["expectancy_level"])
    d = metrics.cusum_decay(r, replay.returns, low, c)
    cusum = ("nothing to test" if d is None else f"decayed on day {d['at']} of {d['n']}" if d["at"]
             else f"{d['stat']:.1f} of {d['bar']:.1f}, {d['n']} days")
    return [
        gate("paper days", days, f">= {c['min_live_days']} days", days >= c["min_live_days"]),
        gate("paper BTC fall", f"{drop:.0%}", f"BTC down >= {c['min_live_btc_drop']:.0%} while on paper", drop >= c["min_live_btc_drop"]),
        gate("paper stop-out", stops, f">= {c['min_live_stopouts']} position closed or reversed at a loss by its forecast",
             stops >= c["min_live_stopouts"]),
        gate("paper expectancy", f"{lo:+.5f} to {hi:+.5f}" + (" (failed early)" if hi < 0 else ""),
             f"daily mean sequence low > 0 at alpha {alpha}", lo > 0),
        gate("not decayed", cusum, f"CUSUM under ln({c['decay_false_alarm_trades']}): paper days not sustained below "
             "the replay's low end", d is None or d["at"] is None),
    ]


def evaluate_books(replay: Rows | None, paper: Rows | None, closes: dict[str, pd.Series], registry: Registry, trials: int,
             cfg: dict) -> list[dict]:
    """Every gate, passed or not, in a fixed order; with no replay stored none is tested and every one fails."""
    if replay is None or replay.daily.empty:
        return [gate("replay", f"{NOT_TESTED}: no replay stored", "the replay of every day before the lockbox date", False)]
    return [*replay_gates(replay, closes, registry, trials, cfg), *paper_gates(paper, replay, closes, cfg)]


def edge_verdict(gates: list[dict], cfg: dict) -> tuple[str, str]:
    """(state, sentence): `not tested`, `no edge`, `edge` or `ready`. An edge is a replay interval low above zero, a
    deflated Sharpe over its bar and a win over holding; ready is every gate."""
    by = {g["gate"].split(",")[0]: g for g in gates}
    failed = [g["gate"] for g in gates if not g["pass"]]
    if "replay" in by:
        return NOT_TESTED, "Not tested: no replay of the engine is stored, so no edge is claimed and money stays refused."
    edge = all(by[n]["pass"] for n in ("expectancy interval low", "deflated Sharpe", "excess over holding"))
    if not edge:
        why = [n for n in ("expectancy interval low", "deflated Sharpe", "excess over holding") if not by[n]["pass"]]
        return "no edge", f"No edge shown: {', '.join(why)} fail on the replay. Gates failing: {len(failed)} of {len(gates)}."
    if not failed:
        return "ready", "Ready: every gate passes. This earns a small capped experiment and a human lifting GUARD_LIFTED, nothing more."
    return "edge", (f"An edge on the replay, not ready for money: {len(gates) - len(failed)} of {len(gates)} gates pass; "
                    f"failing: {', '.join(failed)}.")


def systemd_params(path: Path = SYSTEMD) -> dict:
    """SystemD's own class attributes, read from its source so the parity check never keeps a second copy."""
    cls = next(n for n in ast.walk(ast.parse(path.read_text())) if isinstance(n, ast.ClassDef) and n.name == "SystemD")
    want = {"weights", "fdm", "idm", "weight", "vol_target"}
    return {t.id: ast.literal_eval(n.value) for n in cls.body if isinstance(n, ast.Assign)
            for t in n.targets if isinstance(t, ast.Name) and t.id in want}


def parity(closes: dict[str, pd.Series], rules: RuleSet, capital: float, params: dict | None = None,
           days: int = YEAR) -> list[dict]:
    """SystemD's forecast and cash target against the engine's on the same closes, one row per instrument: the largest
    difference of each over every day, and whether both are within PARITY_TOLERANCE. SystemD's constants (weights, FDM,
    IDM, instrument weight, volatility target) go through both sides, so what is compared is the calculation, the rules
    and their sizing, not the numbers fed to it."""
    p = params or systemd_params()
    by_span = {r.params["fast"]: r for r in rules.rules.values() if r.function == "ewmac"}
    out = []
    for name, close in closes.items():
        close = close.astype(float)
        old_f = forecasts.combined(close, p["weights"], p["fdm"])
        frame = pd.DataFrame({span: by_span[span].forecast(close, days) for span in p["weights"]})
        new_f = pd.Series([engine.combine(row.to_dict(), p["weights"], p["fdm"]) if row.notna().all() else math.nan
                           for _, row in frame.iterrows()], index=close.index)
        vol = engine.instrument_vol(close, days)
        old_v = risk.price_vol(close) * math.sqrt(YEAR)
        old_t = pd.Series([risk.position_value(capital, p["vol_target"], f, v, p["weight"], p["idm"])
                           for f, v in zip(old_f, old_v)], index=close.index)
        new_t = pd.Series([engine.position(capital, p["vol_target"], f, v, p["weight"], p["idm"], can_short=False)
                           if math.isfinite(f) and math.isfinite(v) and v > 0 else 0.0 for f, v in zip(new_f, vol)], index=close.index)
        df = float((old_f - new_f).abs().max())
        dt_ = float((old_t - new_t).abs().max())
        out.append({"instrument": name, "days": int(old_f.notna().sum()), "forecast_diff": df, "target_diff": dt_,
                    "ok": bool(old_f.notna().any() and df <= PARITY_TOLERANCE and dt_ <= PARITY_TOLERANCE * max(capital, 1))})
    return out


def store_verdict(conn, now: dt.datetime | None = None) -> dict:
    """Read both books, score every gate, store the one readiness row and return the verdict."""
    cfg = core_config.load_config()
    registry = load_registry()
    now = now or dt.datetime.now(dt.timezone.utc)
    market = store.load_market(conn, registry, now)
    replay, paper = (rows_of(store.read_book(conn, b)) for b in (store.BACKTEST, "paper"))
    trials = max(risk.trial_count(conn, [VENUE]), 1)
    gates = evaluate_books(replay, paper, market.closes, registry, trials, cfg)
    state, sentence = edge_verdict(gates, cfg)
    r = replay.returns if len(replay.daily) else pd.Series(dtype=float)
    lo, hi = ci_low(r, "expectancy", cfg["confidence"]["expectancy_level"]) if len(r) else (None, None)
    readiness.store(conn, readiness.SYSTEM, [{
        "venue": VENUE, "strategy": BOOK_NAME, "score": None, "ready": state == "ready", "passed": sum(g["pass"] for g in gates),
        "trades": len(r), "expectancy": float(r.mean()) if len(r) else None, "expectancy_lo": lo, "expectancy_hi": hi,
        "dsr": next((g["value"] for g in gates if g["gate"].startswith("deflated")), None), "trials": trials,
        "gates": Jsonb(gates)}])
    return {"state": state, "verdict": sentence, "gates": gates}


def report_cli(argv: list[str]) -> int:
    from lab.core.db import connect
    if argv[:1] == ["parity"]:
        registry = load_registry()
        with connect(autocommit=True) as conn:
            market = store.load_market(conn, registry, dt.datetime.now(dt.timezone.utc))
        coins = {n: s for n, s in market.closes.items() if registry.instruments[n].asset_class == "crypto" and len(s)}
        if not coins:
            print("parity: instrument_prices holds no coin closes: nothing to compare", flush=True)
            return 1
        rows = parity(coins, load_rules(), engine.load_book().capital)
        for row in rows:
            print(f"{row['instrument']}: {row['days']} days, forecast diff {row['forecast_diff']:.2e}, target diff "
                  f"{row['target_diff']:.2e}, {'ok' if row['ok'] else 'DIFFERS'}", flush=True)
        return 0 if all(r["ok"] for r in rows) else 1
    with connect(autocommit=True) as conn:
        out = store_verdict(conn)
    for g in out["gates"]:
        print(f"{'pass' if g['pass'] else 'FAIL'}  {g['gate']}: {g['value']}  ({g['need']})", flush=True)
    print(f"verdict: {out['state']}. {out['verdict']}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(report_cli(sys.argv[1:]))
