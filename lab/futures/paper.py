#!/usr/bin/env python3
"""The futures league: paper accounts long or short on okx and kucoin perpetual swaps, filled at the exchange's public
ticker. It is a market adapter of the one paper pass (lab/stages/paper.py, Futures below); its accounts and positions are
paper_accounts (venue futures) and paper_orders rows, a position one order whose side is long or short and whose
market_id is `<exchange>:<swap symbol>`.

  python -m lab.futures.paper                # one pass
  python -m lab.futures.paper --check-due    # no pass: exits SKIP when a pass already marked today (UTC), else 0

Every family variant of lab/futures/futures.toml is one account with `[paper] capital`; a variant no longer in the toml is
retired: it takes no entries and its open positions still exit and mark. A pass:
1. Reads the ticker of every swap lab/futures/funding.py has recorded funding for, before the transaction opens, and,
   when a trend family is configured, the last `trend_days` complete daily candles of each from the same public client.
2. Exits first, at the opposite side of a fresh, valid, tight quote (a long sells at the bid, a short buys at the ask).
   funding: a position held `hold_hours`. trend: a position whose forecast no longer has its side's sign, or any position
   of a retired or stopped account.
3. Entries, `stake` of notional, unlevered; the account's cash must pay it.
   funding: a swap whose latest recorded funding rate is fresh and at least `threshold` opens a short at the bid; at most
   minus `threshold`, a long at the ask.
   trend: a swap whose fresh daily forecast (lab/forecasts.py: AFTS 21 breakout over `lookback` days, or EWMAC(`fast`))
   is above 0 opens a long, below 0 a short, the variant's own `stake` each, the strongest first, up to its `max_open`.
   A swap whose position just closed on a flip opens the other side in the same pass.
4. Each side pays `taker_bps` on its notional. Every funding settlement in funding_rates between the entry and the exit is
   charged on the entry notional: a long pays the rate, a short receives it. The profit on the order is net of both fees
   and all funding.
5. Marks each account: capital, realized profit, and each open position at its exit price less its entry fee. Funding
   accrued on an open position is not in the mark; it lands in profit when the position closes.
Every entry and exit is a `futures` decision. An account whose `watch` row is stopped takes no entries.
The futures job (lab/jobs.toml) starts with --check-due and its CronJob runs hourly from 05:35 UTC, so a run that
failed (the database down, or any other error) is retried the next hour and the day still gets one pass. Any pass that
marks today counts, a by-hand one too.
Paper only: the only exchange client here reads tickers, and nothing in this module can reach an order API.
"""

import argparse
import datetime as dt
import sys
import tomllib
from collections import Counter, namedtuple
from pathlib import Path

import pandas as pd

from lab import forecasts
from lab.core.consts import CCXT_ID, SKIP, SOURCE
from lab.core.db import connect
from lab.core.decisions import check, decide, funnel, quote_checks
from lab.core.grid import variant_of, variants
from lab.market import bps_fee
from lab.stages import paper as stage

CONFIG = Path(__file__).resolve().parent / "futures.toml"
LEAGUE = "futures"   # decisions.league
VENUE = "futures"    # paper_accounts.venue and decisions.venue
FAMILIES = ("funding", "trend")
DAY = dt.timedelta(days=1)

Quote = namedtuple("Quote", "bid ask ts")


def load_config(path: Path = CONFIG) -> dict:
    return tomllib.loads(path.read_text())


class Tickers:
    """The exchanges' public tickers through ccxt, GET only: {(exchange, swap symbol): Quote}."""

    def __init__(self, exchanges: list[str]):
        import ccxt
        self.ex = {e: getattr(ccxt, CCXT_ID[e])({"enableRateLimit": True}) for e in exchanges}

    def quotes(self, symbols: dict[str, list[str]]) -> dict[tuple[str, str], Quote]:
        """kucoinfutures' bulk tickers carry no bid, ask or timestamp; its bids-asks call does, so an exchange that has
        one is read through it."""
        out = {}
        for exchange, names in symbols.items():
            ex = self.ex[exchange]
            fetch = ex.fetch_bids_asks if ex.has.get("fetchBidsAsks") else ex.fetch_tickers
            for s, t in fetch(names).items():
                if t.get("bid") and t.get("ask") and t.get("timestamp"):
                    out[(exchange, s)] = Quote(t["bid"], t["ask"],
                                               dt.datetime.fromtimestamp(t["timestamp"] / 1000, dt.timezone.utc))
        return out

    def closes(self, symbols: dict[str, list[str]], days: int, now: dt.datetime) -> dict[tuple[str, str], pd.Series]:
        """{(exchange, swap symbol): the daily closes, indexed by each candle's close time}, complete candles only.
        A swap the exchange will not serve is left out, so one delisting does not stop the pass."""
        out = {}
        for exchange, names in symbols.items():
            for s in names:
                try:
                    rows = self.ex[exchange].fetch_ohlcv(s, "1d", limit=days + 1)
                except Exception as e:
                    print(f"futures: {exchange}: {s}: no daily candles: {type(e).__name__}: {e}", flush=True)
                    continue
                done = [(dt.datetime.fromtimestamp(r[0] / 1000, dt.timezone.utc) + DAY, r[4]) for r in rows]
                done = [(t, c) for t, c in done if t <= now and c]
                if done:
                    out[(exchange, s)] = pd.Series([c for _, c in done], index=[t for t, _ in done], dtype=float)
        return out


def account_of(family: str, variant: str) -> str:
    return f"futures-{family}-{variant[:8]}"


def market_of(exchange: str, symbol: str) -> str:
    return f"{exchange}:{symbol}"


def league_of(cfg: dict) -> list[tuple[str, str, dict]]:
    return sorted((account_of(f, variant_of(p)), f, p) for f, grid in cfg["families"].items() for p in variants(grid))


def rule_of(family: str, params: dict) -> str:
    if family == "trend":
        what = (f"close in its {params['lookback']}-day high-low range (AFTS 21 breakout)" if params["signal"] == "breakout"
                else f"EWMAC({params['fast']},{4 * params['fast']}) forecast")
        return (f"trend: long a swap whose {what} is above 0, short one below, reverse when it flips; "
                f"${params['stake']:,.0f} each, {params['max_open']} open at most")
    return (f"funding: short a swap whose funding rate is at least {params['threshold']:.4%}, long one at or below its "
            f"negative, close after {params['hold_hours']} h")


def funding_paid(conn, market_id: str, side: str, notional: float, since: dt.datetime, until: dt.datetime) -> float:
    """What a position pays in funding between `since` (exclusive) and `until`: a long pays the recorded rate on its
    notional at each settlement, a short receives it, so a negative result is income."""
    exchange, symbol = market_id.split(":", 1)
    total = conn.execute("SELECT coalesce(sum(rate), 0) FROM funding_rates WHERE exchange = %s AND pair = %s "
                         "AND ts > %s AND ts <= %s", (exchange, symbol, since, until)).fetchone()[0]
    return notional * total * (1 if side == "long" else -1)


def forecast_of(params: dict, close: pd.Series) -> float | None:
    """The trend variant's forecast on the newest daily close, -20 to +20; None until the history covers it."""
    f = (forecasts.breakout_forecast(close, params["lookback"]) if params["signal"] == "breakout"
         else forecasts.ewmac(close, params["fast"]))
    v = f.iloc[-1] if len(f) else float("nan")
    return None if pd.isna(v) else float(v)


def side_of(forecast: float | None) -> str | None:
    if forecast is None or forecast == 0:
        return None
    return "long" if forecast > 0 else "short"


def inputs_of(market_id: str, q: Quote | None, rate: float | None, rate_at: dt.datetime | None) -> list[dict]:
    out = []
    if rate is not None:
        out.append({"name": "funding_rate", "value": rate, "as_of": rate_at, "source": "ccxt funding history"})
    if q is not None:
        out += [{"name": "swap_bid", "value": q.bid, "as_of": q.ts, "source": "ccxt ticker"},
                {"name": "swap_ask", "value": q.ask, "as_of": q.ts, "source": "ccxt ticker"}]
    return [{**i, "instrument": market_id} for i in out]


def trend_inputs(market_id: str, q: Quote | None, close: pd.Series | None, forecast: float | None) -> list[dict]:
    out = inputs_of(market_id, q, None, None)
    if close is not None and len(close):
        out += [{"name": "daily_close", "value": float(close.iloc[-1]), "as_of": close.index[-1],
                 "source": "ccxt 1d swap candles", "instrument": market_id},
                {"name": "trend_forecast", "value": forecast, "as_of": close.index[-1],
                 "source": "lab/forecasts.py on ccxt 1d swap candles", "instrument": market_id}]
    return out


def exit_at(conn, account: str, rule: str, p: dict, q: Quote, inputs: list, checks: list, bps: float,
            now: dt.datetime) -> float:
    """Close one position at the opposite side of `q`, funding charged; returns the cash it frees."""
    market_id, sign = p["market_id"], 1 if p["side"] == "long" else -1
    price, n = (q.bid if sign == 1 else q.ask), p["contracts"]
    fee = bps_fee(bps, n * price)
    funding = funding_paid(conn, market_id, p["side"], n * p["price"], p["sent_at"], now)
    profit = sign * n * (price - p["price"]) - p["fee"] - fee - funding
    stage.close(conn, [(now, price, fee, profit, checks[0]["name"], p["id"])])
    decide(conn, LEAGUE, account, VENUE, market_id, now, "exit", rule, inputs, checks,
           {"position": p["id"], "side": p["side"], "contracts": n, "price": price, "cost_bps": bps, "cost": fee,
            "entry_price": p["price"], "entry_cost": p["fee"], "funding": funding, "profit": profit})
    return n * p["price"] + profit + p["fee"]


def missed(conn, account: str, rule: str, market_id: str, inputs: list, checks: list, pc: dict, now: dt.datetime,
           counts, near: int) -> tuple[bool, int]:
    """Whether an entry failed a check: counts its first failure, and stores a near miss when it failed only one, up to
    `near_misses` a pass. Returns (failed, near misses so far)."""
    failed = [c["name"] for c in checks if not c["pass"]]
    if not failed:
        return False, near
    counts[(account, failed[0])] += 1
    if len(failed) == 1 and near < pc["near_misses"]:
        decide(conn, LEAGUE, account, VENUE, market_id, now, "near_miss", rule, inputs, checks)
        near += 1
    return True, near


def enter_at(conn, account: str, rule: str, market_id: str, side: str, q: Quote, inputs: list, checks: list, pc: dict,
             stake: float, now: dt.datetime, left: float, open_: int, max_open: int, counts, out: dict) -> tuple[int, float]:
    """Open `side` for `stake` of notional at the quote's far side (a long at the ask, a short at the bid) when the
    cash pays it; returns the open count and cash after it."""
    bps = pc["taker_bps"]
    price = q.bid if side == "short" else q.ask
    fee = bps_fee(bps, stake)
    if stake + fee > left:
        stage.tally(counts, out, account, "no_cash", "no_cash")
        return open_, left
    n = stake / price
    pid = stage.enter(conn, account, market_id, side, stake, None, now, q.ts, q.bid, q.ask, n, price, fee)
    decide(conn, LEAGUE, account, VENUE, market_id, now, "enter", rule, inputs, checks,
           {"stake": stake, "side": side, "price": price, "contracts": n,
            **stage.sizing(bps, fee, left, open_, max_open)}, (SOURCE, pid))
    return stage.entered(counts, out, account, open_, left, stake + fee)


def trade(conn, account: str, params: dict, cfg: dict, quotes: dict, universe: list[tuple[str, str]], capital: float,
          now: dt.datetime, entries: bool) -> dict:
    """One funding account's pass."""
    pc = cfg["paper"]
    bps, rule, counts, near = pc["taker_bps"], rule_of("funding", params), Counter(), 0
    hold = dt.timedelta(hours=params["hold_hours"])
    held, left = stage.open_orders(conn, account), stage.cash(conn, account, capital)
    out = {"exits": 0, "entries": 0, "no_cash": 0, "capped": 0}
    for market_id, p in held.items():
        q = quotes.get(tuple(market_id.split(":", 1)))
        age = now - p["sent_at"]
        want = [check("held long enough", age.total_seconds() / 3600, params["hold_hours"], age >= hold)]
        qc = quote_checks(q, now, pc)
        if not want[0]["pass"]:
            counts[(account, "held")] += 1
            continue
        if failed := [c["name"] for c in qc if not c["pass"]]:
            counts[(account, f"exit waits: {failed[0]}")] += 1
            continue
        left += exit_at(conn, account, rule, p, q, inputs_of(market_id, q, None, None), want + qc, bps, now)
        stage.tally(counts, out, account, "exited", "exits")
    open_ = len(held) - out["exits"]
    for exchange, symbol in universe if entries else ():
        market_id = market_of(exchange, symbol)
        if market_id in held:
            continue
        q = quotes.get((exchange, symbol))
        rate_at, rate = conn.execute("SELECT ts, rate FROM funding_rates WHERE exchange = %s AND pair = %s "
                                     "ORDER BY ts DESC LIMIT 1", (exchange, symbol)).fetchone()
        age_h = (now - rate_at).total_seconds() / 3600
        th = params["threshold"]
        checks = [check("funding fresh", age_h, pc["max_funding_age_h"], age_h <= pc["max_funding_age_h"]),
                  check("funding beyond threshold", rate, th, abs(rate) >= th)] + quote_checks(q, now, pc)
        inputs = inputs_of(market_id, q, rate, rate_at)
        failed, near = missed(conn, account, rule, market_id, inputs, checks, pc, now, counts, near)
        if failed:
            continue
        if open_ >= pc["max_open"]:
            stage.tally(counts, out, account, "max_open", "capped")
            continue
        side = "short" if rate > 0 else "long"
        open_, left = enter_at(conn, account, rule, market_id, side, q, inputs, checks, pc, pc["stake"], now, left,
                               open_, pc["max_open"], counts, out)
    funnel(conn, LEAGUE, VENUE, now, counts)
    return out


def trade_trend(conn, account: str, params: dict, cfg: dict, quotes: dict, closes: dict, universe: list[tuple[str, str]],
                capital: float, now: dt.datetime, entries: bool) -> dict:
    """One trend account's pass: hold each swap on its forecast's side, reverse on a flip, flatten when retired or
    stopped. A swap with no fresh daily close keeps what it holds and takes no entry."""
    pc = cfg["paper"]
    bps, rule, counts, near, max_open = pc["taker_bps"], rule_of("trend", params), Counter(), 0, params["max_open"]
    max_age = dt.timedelta(hours=pc["max_close_age_h"])
    held, left = stage.open_orders(conn, account), stage.cash(conn, account, capital)
    out = {"exits": 0, "entries": 0, "no_cash": 0, "capped": 0}
    signal = {}
    for exchange, symbol in universe:
        close = closes.get((exchange, symbol))
        fresh = close is not None and len(close) > 0 and now - close.index[-1] <= max_age
        signal[market_of(exchange, symbol)] = (close, forecast_of(params, close) if fresh else None, fresh)
    for market_id, p in held.items():
        q = quotes.get(tuple(market_id.split(":", 1)))
        close, f, fresh = signal.get(market_id, (None, None, False))
        if entries and not fresh:
            counts[(account, "exit waits: daily close fresh")] += 1
            continue
        why = (check("forecast left the held side", f, p["side"], side_of(f) != p["side"]) if entries
               else check("account retired or stopped", True, True, True))
        if not why["pass"]:
            counts[(account, "held")] += 1
            continue
        qc = quote_checks(q, now, pc)
        if failed := [c["name"] for c in qc if not c["pass"]]:
            counts[(account, f"exit waits: {failed[0]}")] += 1
            continue
        left += exit_at(conn, account, rule, p, q, trend_inputs(market_id, q, close, f), [why] + qc, bps, now)
        stage.tally(counts, out, account, "exited", "exits")
        held[market_id] = None  # closed: a flip opens the other side below
    open_ = sum(1 for p in held.values() if p is not None)
    ranked = sorted(signal.items(), key=lambda kv: -abs(kv[1][1] or 0.0))
    for market_id, (close, f, fresh) in ranked if entries else ():
        if held.get(market_id) is not None:
            continue
        q = quotes.get(tuple(market_id.split(":", 1)))
        age_h = (now - close.index[-1]).total_seconds() / 3600 if close is not None and len(close) else None
        checks = [check("daily close fresh", age_h, pc["max_close_age_h"], fresh),
                  check("forecast has a side", f, "not 0", side_of(f) is not None)] + quote_checks(q, now, pc)
        inputs = trend_inputs(market_id, q, close, f)
        failed, near = missed(conn, account, rule, market_id, inputs, checks, pc, now, counts, near)
        if failed:
            continue
        if open_ >= max_open:
            stage.tally(counts, out, account, "max_open", "capped")
            continue
        open_, left = enter_at(conn, account, rule, market_id, side_of(f), q, inputs, checks, pc, params["stake"], now,
                               left, open_, max_open, counts, out)
    funnel(conn, LEAGUE, VENUE, now, counts)
    return out


class Futures:
    """The futures league as a lab/stages/paper.py adapter; the tickers are read before the transaction opens."""
    league, venue = LEAGUE, VENUE
    exits_retired = True   # a retired or stopped account still closes what it holds

    def __init__(self, cfg: dict, quotes: dict, universe: list[tuple[str, str]], now: dt.datetime,
                 closes: dict | None = None):
        self.cfg, self.quotes, self.universe, self.closes = cfg, quotes, universe, closes or {}
        self.capital, self.trace_days = cfg["paper"]["capital"], cfg["paper"]["trace_days"]
        limit = dt.timedelta(minutes=cfg["paper"]["max_quote_age_min"])
        self.fresh = {k: q for k, q in quotes.items() if now - q.ts <= limit and 0 < q.bid <= q.ask}

    def accounts(self, conn):
        return league_of(self.cfg)

    def prepare(self, conn, now, league):
        return None

    def idle(self, ctx):
        return None if self.fresh else "no_quotes"

    def report(self, ctx):
        return {"quotes": len(self.fresh)}

    def trade(self, conn, ctx, account, family, params, capital, entries, now):
        if family == "trend":
            return trade_trend(conn, account, params, self.cfg, self.quotes, self.closes, self.universe, capital, now,
                               entries)
        return trade(conn, account, params, self.cfg, self.quotes, self.universe, capital, now, entries)

    def prices(self, conn, ctx, held):
        """A position marks at its exit price (a long at the bid, a short at the ask) of a fresh quote, else its cost."""
        out = {}
        for m, side in held:
            q = self.fresh.get(tuple(m.split(":", 1)))
            if q is not None:
                out[(m, side)] = q.bid if side == "long" else q.ask
        return out

    def after(self, conn, ctx, now):
        return {}


def universe_of(conn, cfg: dict) -> list[tuple[str, str]]:
    """Every (exchange, swap symbol) of the configured venues that has a recorded funding rate."""
    return [tuple(r) for r in conn.execute("SELECT DISTINCT exchange, pair FROM funding_rates WHERE exchange = ANY(%s) "
                                           "ORDER BY 1, 2", (cfg["venues"],)).fetchall()]


def run_pass(conn, cfg: dict, tickers, now: dt.datetime) -> dict:
    """One pass. `tickers.quotes({exchange: [symbol]})` returns {(exchange, symbol): Quote}, and
    `tickers.closes({exchange: [symbol]}, days, now)` the daily closes a trend family reads."""
    universe = universe_of(conn, cfg)
    by_exchange: dict[str, list[str]] = {}
    for e, s in universe:
        by_exchange.setdefault(e, []).append(s)
    closes = tickers.closes(by_exchange, cfg["paper"]["trend_days"], now) if "trend" in cfg["families"] else {}
    return stage.run_pass(conn, Futures(cfg, tickers.quotes(by_exchange), universe, now, closes), now)


def passed_today(conn, now: dt.datetime) -> bool:
    """Whether a pass already marked a futures account on now's UTC day (every pass moves marked_at, in its
    transaction)."""
    last = conn.execute("SELECT max(marked_at) FROM paper_accounts WHERE venue = %s", (VENUE,)).fetchone()[0]
    return last is not None and last.astimezone(dt.timezone.utc).date() == now.astimezone(dt.timezone.utc).date()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="lab.futures.paper", description="One futures league pass.")
    p.add_argument("--check-due", action="store_true",
                   help=f"run no pass; exit {SKIP} when a pass already marked today (UTC), else 0")
    args = p.parse_args(argv)
    if args.check_due:
        with connect(autocommit=True) as conn:
            done = passed_today(conn, dt.datetime.now(dt.timezone.utc))
        print(f"futures: {'a pass already marked today' if done else 'no pass yet today'}", flush=True)
        return SKIP if done else 0
    cfg = load_config()
    with connect(autocommit=True) as conn:
        out = run_pass(conn, cfg, Tickers(cfg["venues"]), dt.datetime.now(dt.timezone.utc))
    print(f"futures: {out}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
