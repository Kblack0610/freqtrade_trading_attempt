#!/usr/bin/env python3
"""By hand: how long after a feed item about a coin does that coin's price move, on 1m candles. A measurement, not a rule.

  FEED_DATABASE_URL=... python -m lab.events.research.news_latency --since 2026-11-15 [--until 2026-12-09] [--json out.json]

Items are feed-ingest's `feed_items` (the read-only feed_reader role, as lab/inputs/call_rules.py reads them) whose text
names one of COINS. Each item's own `ts` is its time: for bluesky the post time, for rss and edgar the publication or
filing time. `gdelt` is left out: its `ts` is the 15-minute batch label, later than the insert time, not a publication
time. Candles are Binance.US 1m klines of the coin's USDT pair, public, through lab/core/api.py.

Per coin, an item starting less than DECLUSTER_MIN after the last kept item of that coin is dropped, so one story does
not count once per post and no two windows overlap. For a kept item at t0, `base` is the close of the last candle
closed at or before t0 and sigma the standard deviation of the 1m log returns over the SIGMA_MIN candles before it. The
move is the first candle k (0 is the one holding t0) with |log(close_k / base)| >= Z * sigma * sqrt(k + 1); its latency
is that candle's close time minus t0. An item with no such candle within HORIZON_MIN has no move. The sign is not tested.

Every item has a placebo: the same coin and clock time PLACEBO_DAYS earlier, measured the same way. Because the test
looks at HORIZON_MIN candles, a share of placebos move by chance; the item's number means something only above it. `share_diff` is the item share minus the placebo share, with its
standard error (the two shares are treated as independent, which slightly overstates the error).
"""

import argparse
import datetime as dt
import json
import math
import os
import re
import statistics
import sys
from collections import defaultdict

import numpy as np

from lab.core import db
from lab.core.api import Api

# coin -> (Binance.US symbol, regex on the item's text). Names that are also common words (sol, ether) are left out.
COINS = {
    "BTC": ("BTCUSDT", r"\b(bitcoin|btc)\b"),
    "ETH": ("ETHUSDT", r"\b(ethereum|eth)\b"),
    "SOL": ("SOLUSDT", r"\bsolana\b"),
    "DOGE": ("DOGEUSDT", r"\b(dogecoin|doge)\b"),
    "XRP": ("XRPUSDT", r"\bxrp\b"),
}
SOURCES = ("bluesky", "rss", "edgar")
DECLUSTER_MIN = 30
SIGMA_MIN = 120
HORIZON_MIN = 60
Z = 3.0
PLACEBO_DAYS = 7
KLINE_LIMIT = 1000
API = Api("binanceus_candles", {"base_url": "https://api.binance.us/api/v3", "page_gap_s": 0.25, "retries": 4, "timeout_s": 30})
ITEMS = ("SELECT source, id, ts, text FROM feed_items WHERE ts >= %s AND ts < %s AND source = ANY(%s) "
         "AND text ~* %s ORDER BY ts, source, id")


def mentions(text: str) -> list[str]:
    return [c for c, (_, rx) in COINS.items() if re.search(rx, text, re.I)]


def decluster(events: list[tuple[dt.datetime, str]], minutes: int = DECLUSTER_MIN) -> list[tuple[dt.datetime, str]]:
    """Events (time, source) of one coin in time order, keeping one that starts `minutes` or more after the last kept."""
    out: list = []
    for e in events:
        if not out or e[0] - out[-1][0] >= dt.timedelta(minutes=minutes):
            out.append(e)
    return out


def minute_closes(symbol: str, start: dt.datetime, end: dt.datetime) -> dict[int, float]:
    """Close of each 1m candle by its open time in epoch seconds, [start, end)."""
    out: dict[int, float] = {}
    at = int(start.timestamp() * 1000)
    stop = int(end.timestamp() * 1000)
    while at < stop:
        rows = API.get("/klines", {"symbol": symbol, "interval": "1m", "startTime": at, "endTime": stop, "limit": KLINE_LIMIT})
        if not rows:
            break
        for r in rows:
            out[r[0] // 1000] = float(r[4])
        at = rows[-1][0] + 60_000
    return out


def latency(closes: dict[int, float], t0: dt.datetime) -> tuple[bool, float | None]:
    """(measurable, seconds from t0 to the first candle close that moved). (False, None) when candles are missing."""
    t = int(t0.timestamp())
    open0 = t - t % 60
    history = [closes.get(open0 - 60 * (i + 1)) for i in range(SIGMA_MIN + 1)]
    if any(c is None for c in history):
        return False, None
    rets = np.diff(np.log(history[::-1]))
    sigma = float(rets.std(ddof=1))
    if not sigma > 0:
        return False, None
    base = history[0]
    for k in range(HORIZON_MIN):
        c = closes.get(open0 + 60 * k)
        if c is None:
            return False, None
        if abs(math.log(c / base)) >= Z * sigma * math.sqrt(k + 1):
            return True, open0 + 60 * (k + 1) - t0.timestamp()
    return True, None


def summarise(rows: list[dict]) -> dict:
    """Per source: kept items measured, the share that moved within the horizon, the same for the placebo, and the
    median and quartiles of the item latency in seconds among those that moved."""
    by: dict = defaultdict(list)
    for r in rows:
        by[r["source"]].append(r)
    out = {}
    for src, rs in sorted(by.items()):
        moved = sorted(r["seconds"] for r in rs if r["seconds"] is not None)
        placebo = sorted(r["placebo_seconds"] for r in rs if r["placebo_seconds"] is not None)
        diff = len(moved) / len(rs) - len(placebo) / len(rs)
        se = math.sqrt((len(moved) / len(rs)) * (1 - len(moved) / len(rs)) / len(rs) + (len(placebo) / len(rs)) * (1 - len(placebo) / len(rs)) / len(rs))
        q = statistics.quantiles(moved, n=4) if len(moved) >= 2 else [None, None, None]
        out[src] = {"n": len(rs), "moved": len(moved), "moved_share": len(moved) / len(rs),
                    "placebo_share": len(placebo) / len(rs),
                    "placebo_median_s": statistics.median(placebo) if placebo else None,
                    "share_diff": diff, "share_diff_se": se, "median_s": statistics.median(moved) if moved else None, "q1_s": q[0], "q3_s": q[2]}
    return out


def pair_with_placebo(events: dict[str, list[tuple[dt.datetime, str]]], closes: dict[str, dict[int, float]]) -> list[dict]:
    rows = []
    for coin, evs in events.items():
        for t0, src in decluster(evs):
            ok, sec = latency(closes[coin], t0)
            pok, psec = latency(closes[coin], t0 - dt.timedelta(days=PLACEBO_DAYS))
            if ok and pok:
                rows.append({"coin": coin, "source": src, "t0": t0.isoformat(), "seconds": sec, "placebo_seconds": psec})
    return rows


def latency_report(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", required=True)
    ap.add_argument("--until", required=True)
    ap.add_argument("--json")
    a = ap.parse_args(argv)
    since, until = (dt.datetime.fromisoformat(x).replace(tzinfo=dt.timezone.utc) for x in (a.since, a.until))
    rx = "|".join(rx for _, rx in COINS.values()).replace(r"\b", r"\y")
    events: dict[str, list] = defaultdict(list)
    with db.connect(dsn=os.environ["FEED_DATABASE_URL"]) as conn:
        for src, _id, ts, text in conn.execute(ITEMS, (since, until, list(SOURCES), rx)):
            for coin in mentions(text):
                events[coin].append((ts, src))
    pad = dt.timedelta(days=PLACEBO_DAYS, minutes=SIGMA_MIN + 2)
    closes = {c: minute_closes(COINS[c][0], since - pad, until + dt.timedelta(minutes=HORIZON_MIN + 1)) for c in events}
    rows = pair_with_placebo(events, closes)
    res = summarise(rows)
    for src, s in res.items():
        print(src, json.dumps(s), flush=True)
    print("total", len(rows), "coins", sorted(events), flush=True)
    if a.json:
        with open(a.json, "w") as f:
            json.dump({"since": a.since, "until": a.until, "summary": res, "rows": rows}, f)
    return 0


if __name__ == "__main__":
    sys.exit(latency_report())
