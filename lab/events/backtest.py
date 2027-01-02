"""Event-contract backtests: replay a venue's recorded books through a strategy, fill its orders the way a taker is
filled, settle each fill at resolution, and score the result with the crypto lab's own statistics.

The replay (replay, settle):
- A book is one row per market and time: bid, ask, and the contracts each side can take, depth_yes at the ask and
  depth_no at the bid. load_quotes builds one from the recorder's change-only quotes; load_bars builds one from
  the history backfill's bars, which carry no sizes, so there each side's depth is `bar_volume_share` of the
  contracts the period traded. A venue whose bars lack a quote or a volume (Polymarket global serves only a price)
  has them modelled by `[backtest.bars.<venue>]`: a quote from the close, a depth from a fixed size.
- The strategy sees the rows in time order, each with its market's metadata and never its resolution, and
  returns orders. It is handed nothing from later than the row, so it cannot read the future.
- An order fills against the book as it stood `latency_s` later (the market's last row at or before then): YES at
  the ask, NO at one minus the bid, so it always crosses the spread. It takes whole contracts, at most its stake
  and its limit price allow, and at most `depth_share` of that side's depth less what earlier orders took from the
  same row. The rest is cancelled. Nothing fills on a market with no book yet, or one closed or settled by then.
- A fill is held to resolution. YES pays the resolution's value, NO pays one minus it, and a void market refunds
  the price but not the fee. A strategy exits early by buying the other side: a YES and a NO pay exactly one.
- A strategy with a `cutoff` (an LLM forecaster's training cutoff) is refused outright on a book that starts
  before it: its forecasts of those events are lookahead.
- Fills (take, payout) and fees (entry_fee, settlement_fee, from `[backtest.fees.<venue>]`) are lab/market.py.

The result (evaluate) is a trade table in the shape metrics.window_metrics reads, one row per fill: open_date the
fill, close_date the settlement, open_rate the price, close_rate the payout per contract, profit_abs net of every
fee, profit_ratio that over the cost with fees. Daily returns chain on `wallet` (metrics.daily_returns), and the
interval on the per-trade return is metrics.expectancy_interval resampled by event, with lab/core/gates.toml [confidence], so an
event contract clears the same bar a strategy does.

run() registers the trial before it reads any result, in the crypto lab's `trials` register (strategy = the
family, exchange = the venue, variant = a hash of the params and the window's first day), and stores one
market_backtests row per family, venue, variant and window (migrations 022, 049). The deflated Sharpe counts every
trial on any markets venue (risk.trial_count). Pooling windows into a verdict is lab/events/families.py gate().
"""

import datetime as dt
from dataclasses import dataclass, fields
from typing import Iterable, Protocol

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
from psycopg.types.json import Jsonb
from pyarrow import fs as pafs

from lab.core import config as core_config
from lab import metrics
from lab.events import archive
from lab.core import risk
from lab.core.grid import variant_of
from lab.market import Order, Resolution, entry_fee, payout, settlement_fee, take
from lab.stages.recorder import load_config
from lab.core.util import finite

BOOK = ["market_id", "ts", "bid", "ask", "depth_yes", "depth_no"]


class Lookahead(ValueError):
    """A backtest that would let a strategy use what it could not have known."""


@dataclass(frozen=True, slots=True)
class Market:
    market_id: str
    event_id: str | None
    series_id: str | None
    title: str
    subtitle: str | None
    market_type: str
    open_time: dt.datetime | None
    close_time: dt.datetime | None


class Strategy(Protocol):
    name: str  # the family, as the trial register names it
    params: dict  # the variant
    cutoff: dt.datetime | None  # forward only: refused on any book that starts before this

    def on_book(self, row, market: Market) -> Iterable[Order]:
        """One book row (market_id, ts, bid, ask, depth_yes, depth_no) and its market; the orders to send."""
        ...


def _days(start: dt.date, end: dt.date) -> list[str]:
    return [(start + dt.timedelta(days=i)).isoformat() for i in range((end - start).days)]


def _ordered(df: pd.DataFrame) -> bool:
    """Whether df is already what _book returns, so a month's book is not copied to be sorted again."""
    if list(df.columns) != BOOK or str(df["ts"].dtype) != "datetime64[ns, UTC]" or not isinstance(df.index, pd.RangeIndex) \
            or df.index.start != 0 or df.index.step != 1 or not df["ts"].is_monotonic_increasing:
        return False
    ts = df["ts"].to_numpy(dtype="datetime64[ns]")
    tied = np.flatnonzero(ts[1:] == ts[:-1])
    ids = df["market_id"].to_numpy(dtype=object)
    return all(ids[i] <= ids[i + 1] for i in tied)


def _book(df: pd.DataFrame) -> pd.DataFrame:
    if _ordered(df):
        return df
    df = df.assign(ts=pd.to_datetime(df["ts"], utc=True).astype("datetime64[ns, UTC]"))
    return df[BOOK].sort_values(["ts", "market_id"], kind="stable").reset_index(drop=True)


def _empty() -> pd.DataFrame:
    return _book(pd.DataFrame({c: pd.Series(dtype="datetime64[ns, UTC]" if c == "ts" else "object" if c == "market_id"
                                            else float) for c in BOOK}))


def read_quotes(fs: pafs.FileSystem, root: str, venue: str, start: dt.date, end: dt.date,
                ids: Iterable[str] | None = None) -> pd.DataFrame:
    """Every outcome's quotes from the recorder's objects (<root>/venue=<v>/date=<d>/*.parquet) for the days start
    to end, end exclusive, as written: market_id, outcome, ts, bid, ask, bid_size, ask_size. `ids` keeps only those
    markets, filtered as each object is read."""
    cols = ["market_id", "outcome", "ts", "bid", "ask", "bid_size", "ask_size"]
    only = None if ids is None else [("market_id", "in", list(ids))]
    parts = []
    for d in _days(start, end):
        sel = pafs.FileSelector(f"{root}/venue={venue}/date={d}", allow_not_found=True)
        for info in sorted(fs.get_file_info(sel), key=lambda i: i.path):
            if info.type == pafs.FileType.File and info.path.endswith(".parquet"):
                parts.append(pq.read_table(info.path, filesystem=fs, columns=cols, filters=only).to_pandas())
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=cols)


def load_quotes(fs: pafs.FileSystem, root: str, venue: str, start: dt.date, end: dt.date,
                ids: Iterable[str] | None = None) -> pd.DataFrame:
    """The recorder's yes quotes for the days start to end, end exclusive, as a book. Recording is change-only, so
    a market first appears at its first change in the window. A run of equal quotes, which a recorder retry
    writes, keeps its first row."""
    q = read_quotes(fs, root, venue, start, end, ids)
    if q.empty:
        return _empty()
    q = q[q["outcome"] == "yes"].sort_values(["market_id", "ts"], kind="stable")
    book = ["bid", "ask", "bid_size", "ask_size"]
    same = (q[book].fillna(-1) == q.groupby("market_id")[book].shift().fillna(-1)).all(axis=1)
    q = q[~same | (q["market_id"] != q["market_id"].shift())]
    return _book(q.assign(depth_yes=q["ask_size"], depth_no=q["bid_size"]))


def _bar_objects(fs: pafs.FileSystem, root: str, venue: str, start: dt.date, end: dt.date) -> list[str]:
    """The stored bars objects of the settle dates start to end, end exclusive, oldest first."""
    keys = [f"{root}/venue={venue}/date={d}.parquet" for d in _days(start, end)]
    return [k for k in keys if fs.get_file_info(k).type == pafs.FileType.File]


def bar_markets(fs: pafs.FileSystem, root: str, venue: str, start: dt.date, end: dt.date) -> list[str]:
    """The ids of the markets load_bars would return bars of, read without the bars."""
    return sorted({mid for key in _bar_objects(fs, root, venue, start, end)
                   for mid in pc.unique(pq.read_table(key, filesystem=fs, columns=["market_id"])["market_id"]).to_pylist()})


def load_bars(fs: pafs.FileSystem, root: str, venue: str, start: dt.date, end: dt.date, share: float,
              model: dict | None = None) -> pd.DataFrame:
    """The backfill's bars (<root>/venue=<v>/date=<d>.parquet, d the settle date) of every market settled start to
    end, end exclusive. A bar has no sizes, so each side may take `share` of the contracts the period traded.
    `model` ([backtest.bars.<venue>]) stands in for what a venue's bars do not serve: a null bid or ask is the
    close less or plus half `spread`, and a null volume gives each side `depth` contracts. Either key may be left out
    (Polymarket US bars serve a bid and ask but no close or volume, so its model has only `depth`)."""
    # Each object is cut to the book's columns as it is read, and its market ids are read as a dictionary so the rows
    # of a market share one string: a copy of the id a row is what filled the job's memory (tr-767).
    parts = [_bar_rows(pq.read_table(key, filesystem=fs, columns=["market_id", "ts", "bid", "ask", "close", "volume"],
                                     read_dictionary=["market_id"]).to_pandas(), share, model or {})
             for key in _bar_objects(fs, root, venue, start, end)]
    if not parts:
        return _empty()
    b = pd.concat(parts, ignore_index=True)
    del parts
    return _book(b)


def _bar_rows(b: pd.DataFrame, share: float, model: dict) -> pd.DataFrame:
    """One object's bars as unsorted book rows (load_bars)."""
    bid, ask = b["bid"].astype(float), b["ask"].astype(float)
    depth = b["volume"].astype(float) * share
    if "spread" in model:
        close, half = b["close"].astype(float), model["spread"] / 2
        bid, ask = bid.fillna(close - half), ask.fillna(close + half)
    if "depth" in model:
        depth = depth.fillna(float(model["depth"]))
    return pd.DataFrame({"market_id": b["market_id"].astype(object), "ts": b["ts"], "bid": bid, "ask": ask, "depth_yes": depth,
                         "depth_no": depth})


def _metadata_row(cls, row):
    """Postgres and Arrow timestamps use one UTC timezone when a book mixes stores."""
    return cls(*(v.astimezone(dt.timezone.utc) if isinstance(v, dt.datetime) else v for v in row))


def load_markets(conn, venue: str, ids: Iterable[str], *, fs: pafs.FileSystem | None = None,
                 root: str | None = None, span: tuple[dt.date, dt.date] | None = None) -> tuple[dict, dict]:
    """The book's metadata, with live rows first. An archive span is UTC settle dates, end exclusive;
    it needs fs and root and fills only requested ids missing from each live table."""
    if span is not None and (fs is None or root is None):
        raise ValueError("an archive span needs fs and root")
    ids = list(ids)
    markets = {r[0]: _metadata_row(Market, r) for r in conn.execute(
        "SELECT market_id, event_id, series_id, title, subtitle, market_type, open_time, close_time FROM markets "
        "WHERE venue = %s AND market_id = ANY(%s)", (venue, ids))}
    res = {r[0]: _metadata_row(Resolution, r) for r in conn.execute(
        "SELECT market_id, result, value, settled_at, volume FROM resolutions WHERE venue = %s AND market_id = ANY(%s)",
        (venue, ids))}
    if span is not None and (set(ids) - markets.keys() or set(ids) - res.keys()):
        dates = conn.execute("SELECT date FROM market_archive WHERE venue = %s AND date >= %s AND date < %s "
                             "ORDER BY date", (venue, *span)).fetchall()
        for (d,) in dates:
            for table, target, cls in (("markets", markets, Market), ("resolutions", res, Resolution)):
                missing = set(ids) - target.keys()
                if not missing:
                    continue
                held = archive.read_object(fs, root, table, venue, d)
                if held is None:
                    raise FileNotFoundError(archive.object_key(root, table, venue, d))
                held = held.filter(pc.is_in(held["market_id"], value_set=pa.array(sorted(missing))))
                names = [f.name for f in fields(cls)]
                for row in held.select(names).to_pylist():
                    target[row["market_id"]] = _metadata_row(cls, (row[n] for n in names))
    return markets, res


def replay(book: pd.DataFrame, markets: dict, resolutions: dict, strategy: Strategy, bcfg: dict,
           fee_cfg: dict | None) -> tuple[pd.DataFrame, int]:
    """Every fill the strategy's orders get from the book, and how many orders it sent."""
    cutoff = getattr(strategy, "cutoff", None)
    if cutoff is not None and len(book) and book["ts"].min() < pd.Timestamp(cutoff):
        raise Lookahead(f"{strategy.name} is forward only from {cutoff}; this book starts {book['ts'].min()}")
    book = _book(book)
    ns = book["ts"].to_numpy(dtype="datetime64[ns]").astype(np.int64)
    rows = {m: idx.to_numpy() for m, idx in book.groupby("market_id", sort=False).groups.items()}
    bid, ask = book["bid"].to_numpy(dtype=float), book["ask"].to_numpy(dtype=float)
    depth = {"yes": book["depth_yes"].to_numpy(dtype=float), "no": book["depth_no"].to_numpy(dtype=float)}
    latency, share = int(bcfg["latency_s"] * 1e9), bcfg["depth_share"]
    taken: dict = {}
    fills, sent = [], 0

    def fill(o: Order, t: int) -> dict | None:
        idx, at = rows.get(o.market_id), pd.Timestamp(t, tz="UTC")
        if idx is None:
            return None
        j = int(np.searchsorted(ns[idx], t, side="right")) - 1
        m, res = markets.get(o.market_id), resolutions.get(o.market_id)
        if j < 0 or (m and m.close_time and at >= m.close_time) or (res and at >= res.settled_at):
            return None
        r = idx[j]
        got = take(o, bid[r], ask[r], depth["yes"][r], depth["no"][r], taken.get((r, o.side), 0), share)
        if got is None:
            return None
        n, price = got
        taken[(r, o.side)] = taken.get((r, o.side), 0) + n
        return {"market_id": o.market_id, "side": o.side, "open_date": at, "contracts": n, "price": price,
                "fee": entry_fee(fee_cfg, n, price), "prob": o.prob}

    for i, row in enumerate(book.itertuples(index=False)):
        m = markets.get(row.market_id)
        if m is None:
            continue
        for o in strategy.on_book(row, m) or ():
            sent += 1
            f = fill(o, int(ns[i]) + latency)
            if f:
                fills.append(f)
    return pd.DataFrame(fills, columns=["market_id", "side", "open_date", "contracts", "price", "fee", "prob"]), sent


def settle(fills: pd.DataFrame, resolutions: dict, fee_cfg: dict | None) -> pd.DataFrame:
    """The fills of resolved markets as trades (module docstring), in settlement order. Unresolved fills drop."""
    out = []
    for f in fills.itertuples(index=False):
        res = resolutions.get(f.market_id)
        if res is None or (pay := payout(f.side, f.price, res)) is None:
            continue
        cost = f.contracts * f.price + f.fee
        profit = f.contracts * pay - cost - settlement_fee(fee_cfg, f.contracts * f.price, f.contracts * pay)
        out.append({"market_id": f.market_id, "side": f.side, "contracts": f.contracts, "open_date": f.open_date,
                    "close_date": pd.Timestamp(res.settled_at), "open_rate": f.price, "close_rate": float(pay),
                    "fee": f.fee, "profit_abs": profit, "profit_ratio": profit / cost, "min_rate": np.nan})
    cols = ["market_id", "side", "contracts", "open_date", "close_date", "open_rate", "close_rate", "fee", "profit_abs",
            "profit_ratio", "min_rate"]
    t = pd.DataFrame(out, columns=cols)
    return t.sort_values(["close_date", "open_date"], kind="stable").reset_index(drop=True)


def clv(fills: pd.DataFrame, book: pd.DataFrame, markets: dict, resolutions: dict) -> float | None:
    """Closing line value: the mean over fills of the closing fair price of the side bought minus the fill price.
    The closing fair price is the bid-ask midpoint of the market's last recorded row at or before its close (its
    settlement when it has no close time); a fill with no such row, or on a book that never moved after it, is
    skipped. Positive means the market moved our way before it closed."""
    if not len(fills):
        return None
    book = _book(book)
    last = {}
    for mid, g in book.groupby("market_id", sort=False):
        m, res = markets.get(mid), resolutions.get(mid)
        end = (m.close_time if m and m.close_time else None) or (res.settled_at if res else None)
        g = g if end is None else g[g["ts"] <= pd.Timestamp(end)]
        if len(g):
            row = g.iloc[-1]
            last[mid] = (row["ts"], (row["bid"] + row["ask"]) / 2.0)
    out = []
    for f in fills.itertuples(index=False):
        got = last.get(f.market_id)
        if got is None or got[0] < f.open_date or not np.isfinite(got[1]):
            continue
        out.append((got[1] if f.side == "yes" else 1.0 - got[1]) - f.price)
    return float(np.mean(out)) if out else None


def calibration(fills: pd.DataFrame, resolutions: dict) -> dict:
    """How well the rule's probabilities matched what happened, over the resolved fills that carry one (Order.prob):
    the Brier score of the rule (`brier`) and of the price paid read as a forecast (`brier_book`, the bar the rule
    has to beat, margin in), the mean probability (`prob_mean`) against the share that paid (`prob_hit`), and how
    many fills were scored (`prob_n`). A void resolution is left out. Lower Brier is better; a rule whose
    `brier` is not below `brier_book` knows no more than the price did."""
    p, price, y = [], [], []
    for f in fills.itertuples(index=False):
        res = resolutions.get(f.market_id)
        if f.prob is None or not np.isfinite(f.prob) or res is None or res.result == "void" \
                or (paid := payout(f.side, f.price, res)) is None:
            continue
        p.append(float(f.prob))
        price.append(float(f.price))
        y.append(float(paid))
    if not y:
        return {"prob_n": 0, "brier": None, "brier_book": None, "prob_mean": None, "prob_hit": None}
    p_, price_, y_ = np.array(p), np.array(price), np.array(y)
    return {"prob_n": len(y), "brier": float(np.mean((p_ - y_) ** 2)), "brier_book": float(np.mean((price_ - y_) ** 2)),
            "prob_mean": float(p_.mean()), "prob_hit": float(y_.mean())}


def evaluate(trades: pd.DataFrame, start: dt.datetime, end: dt.datetime, wallet: float, seed: int,
             ccfg: dict, trials: int, events=None) -> dict:
    """window_metrics over the replay's days (to the last settlement, if later than end), the per-trade interval
    (resampled by `events` when given), the deflated Sharpe at `trials`, and the daily returns."""
    until = max(pd.Timestamp(end), trades["close_date"].max() + pd.Timedelta(days=1)) if len(trades) else end
    daily = metrics.daily_returns(trades, start, until, wallet)
    w = metrics.window_metrics(daily, metrics.fill_costs(trades), seed, event=True)
    ev = metrics.expectancy_interval(trades["profit_ratio"], seed, ccfg, events)
    dsr = risk.deflated_sharpe(daily["ret"], trials)
    m = {k: v.isoformat() if isinstance(v, dt.date) else finite(v)
         for k, v in w.items() if not k.startswith("_")}
    return {"metrics": m, "interval": ev, "dsr": dsr, "daily": daily["ret"].to_numpy(dtype=float)}


def event_of(trades: pd.DataFrame, markets: dict) -> list[str]:
    """Each trade's event, the unit the interval resamples; a market with no event is its own."""
    return [(markets[m].event_id if m in markets else None) or m for m in trades["market_id"]]


def category_of(series_id: str | None, categories: dict) -> str:
    """The contract category of a series by the prefixes in markets.toml [categories]; "other" when none matches."""
    s = (series_id or "").lower()
    return next((c for c, prefixes in categories.items() if any(s.startswith(p.lower()) for p in prefixes)), "other")


def by_category(trades: pd.DataFrame, markets: dict, categories: dict, seed: int, ccfg: dict) -> list[tuple]:
    """(category, trades, mean, lo, hi) of the net return per trade, one row per category with a trade."""
    if not len(trades):
        return []
    cat = trades["market_id"].map(lambda m: category_of(markets[m].series_id if m in markets else None, categories))
    out = []
    for c in sorted(cat.unique()):
        e = metrics.expectancy_interval(trades.loc[cat == c, "profit_ratio"], metrics.seed_of(seed, c), ccfg)
        out.append((c, e["trades"], e["mean"], e["lo"], e["hi"]))
    return out


def store_row(conn, family: str, venue: str, variant: str, params: dict, start, end, counts: tuple[int, int, int, int],
         e: dict, events: list, trials: int) -> None:
    """Upsert one market_backtests row from evaluate's output `e`; counts are (orders, fills, trades, open_fills).
    The one writer of the table: the event-contract backtest stores through it."""
    ev = e["interval"]
    conn.execute(
        """INSERT INTO market_backtests (family, venue, variant, params, start_at, end_at, orders, fills, trades,
               open_fills, metrics, returns, events, daily, expectancy, expectancy_lo, expectancy_hi, dsr, trials,
               computed_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
           ON CONFLICT (family, venue, variant, start_at) DO UPDATE SET params = EXCLUDED.params,
               end_at = EXCLUDED.end_at, orders = EXCLUDED.orders, fills = EXCLUDED.fills, trades = EXCLUDED.trades,
               open_fills = EXCLUDED.open_fills, metrics = EXCLUDED.metrics, returns = EXCLUDED.returns,
               events = EXCLUDED.events, daily = EXCLUDED.daily, expectancy = EXCLUDED.expectancy,
               expectancy_lo = EXCLUDED.expectancy_lo, expectancy_hi = EXCLUDED.expectancy_hi, dsr = EXCLUDED.dsr,
               trials = EXCLUDED.trials, computed_at = now()""",
        (family, venue, variant, Jsonb(params), start, end, *counts, Jsonb(e["metrics"]), ev["returns"].tolist(), events,
         e["daily"].tolist(), ev["mean"], ev["lo"], ev["hi"], e["dsr"], trials))


def run(conn, strategy: Strategy, venue: str, book: pd.DataFrame, start: dt.datetime, end: dt.datetime,
        cfg: dict | None = None, ccfg: dict | None = None, known: tuple[dict, dict] | None = None) -> dict:
    """Register the trial, replay, settle, evaluate and store. start and end bound the window's days. `known` is
    the book's markets and resolutions when they are not rows of the markets table (families.line_book)."""
    cfg = cfg or load_config()
    ccfg = ccfg or core_config.load_config()["confidence"]
    bcfg, variant = cfg["backtest"], variant_of(strategy.params)
    conn.execute("INSERT INTO trials (strategy, exchange, variant) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                 (strategy.name, venue, f"{variant}:{pd.Timestamp(start).date()}"))
    trials = risk.trial_count(conn, cfg["venues"])
    markets, res = known or load_markets(conn, venue, book["market_id"].unique().tolist())
    fee_cfg = bcfg.get("fees", {}).get(venue)
    fills, sent = replay(book, markets, res, strategy, bcfg, fee_cfg)
    trades = settle(fills, res, fee_cfg)
    events = event_of(trades, markets)
    e = evaluate(trades, start, end, bcfg["wallet"], metrics.seed_of(strategy.name, venue, variant, "confidence"),
                 ccfg, trials, events)
    ev = e["interval"]
    e["metrics"]["clv"] = finite(clv(fills, book, markets, res))
    e["metrics"].update({k: finite(v) for k, v in calibration(fills, res).items()})
    store_row(conn, strategy.name, venue, variant, strategy.params, start, end,
         (sent, len(fills), len(trades), len(fills) - len(trades)), e, events, trials)
    conn.execute("DELETE FROM market_category_results WHERE family = %s AND venue = %s AND variant = %s AND start_at = %s",
                 (strategy.name, venue, variant, start))
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO market_category_results (family, venue, variant, start_at, category, trades, mean, "
                        "lo, hi) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                        [(strategy.name, venue, variant, start, *r) for r in by_category(
                            trades, markets, cfg.get("categories", {}), metrics.seed_of(strategy.name, venue, variant), ccfg)])
    return {"orders": sent, "fills": len(fills), "trades": len(trades), "expectancy": ev["mean"], "lo": ev["lo"],
            "hi": ev["hi"], "dsr": e["dsr"], "trials": trials}
