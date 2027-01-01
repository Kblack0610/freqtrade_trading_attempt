"""Kalshi, read-only, through the public market-data REST API (no key).

`/markets` pages by cursor, up to 1000 a page; combos (multivariate events) are left out with mve_filter=exclude.
Prices come as dollar strings and sizes as fixed-point strings (docs/markets.md, Kalshi). An empty side shows as
a bid of 0 or an ask of 1, and is stored as the venue sends it. Requests are paced and backed off by
lab/core/api.py from `page_gap_s` and `budget_rps` in lab/events/markets.toml.

History (docs/markets.md, Kalshi): `/historical/cutoff` splits each record kind between the live endpoints and
`/historical/*`; a record lives on exactly one side. A settled-market walk reads the live side, then the historical
one. Candles of a market settled before `market_settled_ts` come from the historical side, one market and at most 5000
candles a request; the live side also answers up to 100 markets in one (`bars_many`);
a market's trades come from the historical side if any can predate `trades_created_ts`, and the live side if any
can follow it. Live candles carry `*_dollars` and `*_fp` fields, historical ones the bare names.
"""

import datetime as dt
from typing import Iterator

from lab.core.api import Api, epoch_s, num, when
from lab.market import Bar, Quote, Resolution, Settled, Span, Trade

MAX_CANDLES = 5000
# /markets/candlesticks: tickers a request, and candle periods a request (window periods x tickers;
# 10000 was answered and 10002 drew a 400, 2027-01-01).
BATCH_TICKERS, BATCH_PERIODS = 100, 10000


def quote(m: dict, ts: dt.datetime) -> Quote:
    event = m.get("event_ticker") or None
    return Quote(
        market_id=m["ticker"], outcome="yes", ts=ts,
        event_id=event, series_id=event.split("-")[0] if event else None,
        title=m.get("title") or "", subtitle=m.get("yes_sub_title") or None,
        market_type=m.get("market_type") or "binary", status=m.get("status") or "",
        open_time=when(m.get("open_time")), close_time=when(m.get("close_time")),
        bid=num(m.get("yes_bid_dollars")), ask=num(m.get("yes_ask_dollars")), last=num(m.get("last_price_dollars")),
        bid_size=num(m.get("yes_bid_size_fp")), ask_size=num(m.get("yes_ask_size_fp")),
        volume=num(m.get("volume_fp")), open_interest=num(m.get("open_interest_fp")),
    )


def resolution(m: dict) -> Resolution | None:
    settled = when(m.get("settlement_ts"))
    if not settled:
        return None
    return Resolution(market_id=m["ticker"], result=m.get("result") or "void",
                      value=num(m.get("settlement_value_dollars")), settled_at=settled, volume=num(m.get("volume_fp")))


def _px(side: dict | None, k: str) -> float | None:
    side = side or {}
    return num(side.get(f"{k}_dollars", side.get(k)))


def bar(ticker: str, c: dict, period_s: int) -> Bar:
    price = c.get("price") or {}
    return Bar(market_id=ticker, ts=epoch_s(c["end_period_ts"]), period_s=period_s,
               bid=_px(c.get("yes_bid"), "close"), ask=_px(c.get("yes_ask"), "close"),
               open=_px(price, "open"), high=_px(price, "high"), low=_px(price, "low"), close=_px(price, "close"),
               volume=num(c.get("volume_fp", c.get("volume"))),
               open_interest=num(c.get("open_interest_fp", c.get("open_interest"))))


def _window(span: Span, period_s: int) -> tuple[int, int]:
    end = int(span.settled_at.timestamp())
    return int(span.open_time.timestamp()) if span.open_time else end - period_s * MAX_CANDLES, end


def trade(t: dict) -> Trade:
    return Trade(market_id=t["ticker"], trade_id=t["trade_id"], ts=when(t["created_time"]),
                 price=num(t["yes_price_dollars"]), count=num(t["count_fp"]),
                 taker_side=t.get("taker_outcome_side") or t.get("taker_side"))


class Kalshi:
    name = "kalshi"

    def __init__(self, cfg: dict, session=None, sleep=None):
        self.api = Api(self.name, cfg, session, sleep)

        self._cutoff = None

    def _walk(self, params: dict, path: str = "/markets", key: str = "markets",
              cursor: str | None = None) -> Iterator[tuple[list[dict], dt.datetime, str | None]]:
        """Each page with the cursor of the next one (None after the last)."""
        while True:
            body = self.api.get(path, {**params, "limit": self.api.limit, **({"cursor": cursor} if cursor else {})})
            cursor = body.get("cursor") or None
            yield body.get(key) or [], dt.datetime.now(dt.timezone.utc), cursor
            if not cursor:
                return

    def open_markets(self) -> Iterator[list[Quote]]:
        for markets, ts, _ in self._walk({"status": "open", "mve_filter": "exclude"}):
            yield [quote(m, ts) for m in markets]

    def resolutions(self, since: dt.datetime, cursor: str | None = None) -> Iterator[tuple[list[Resolution], str | None]]:
        params = {"status": "settled", "mve_filter": "exclude", "min_settled_ts": int(since.timestamp())}
        for markets, _, nxt in self._walk(params, cursor=cursor):
            yield [r for m in markets if (r := resolution(m)) is not None], nxt

    def cutoff(self, field: str) -> dt.datetime:
        if self._cutoff is None:
            self._cutoff = self.api.get("/historical/cutoff")
        return when(self._cutoff[field])

    def settled(self, cursor: str | None) -> Iterator[tuple[list[Settled], str | None]]:
        """The live side's settled markets, then the historical side's; the cursor names its side, `live:<c>`."""
        side, _, c = (cursor or "live:").partition(":")
        sides = [("live", "/markets", {"status": "settled"}), ("historical", "/historical/markets", {})]
        for name, path, params in sides[side == "historical":]:
            for markets, _, nxt in self._walk({**params, "mve_filter": "exclude"}, path,
                                              cursor=(c if name == side else None) or None):
                page = [Settled(quote(m, r.settled_at), r) for m in markets if (r := resolution(m)) is not None]
                yield page, f"{name}:{nxt}" if nxt else ("historical:" if name == "live" else None)

    def bars_many(self, spans: list[Span], period_s: int) -> Iterator[tuple[int, list[Bar]]]:
        """The spans' bars in order, as (spans covered, their bars), one request a step where the live side can batch."""
        cut, group, lo, hi = self.cutoff("market_settled_ts"), [], 0, 0
        for s in spans:
            start, end = _window(s, period_s)
            if s.settled_at < cut or end - start > period_s * MAX_CANDLES:  # only the one-market endpoints serve it
                if group:
                    yield len(group), self._batch(group, lo, hi, period_s)
                    group = []
                yield 1, self.bars(s, period_s)
                continue
            a, b = (min(lo, start), max(hi, end)) if group else (start, end)
            if group and (len(group) == BATCH_TICKERS
                          or (len(group) + 1) * ((b - a) // period_s + 1) > BATCH_PERIODS):
                yield len(group), self._batch(group, lo, hi, period_s)
                group, a, b = [], start, end
            group.append(s)
            lo, hi = a, b
        if group:
            yield len(group), self._batch(group, lo, hi, period_s)

    def _batch(self, spans: list[Span], lo: int, hi: int, period_s: int) -> list[Bar]:
        body = self.api.get("/markets/candlesticks", {"market_tickers": ",".join(s.market_id for s in spans),
                                                      "start_ts": lo, "end_ts": hi, "period_interval": period_s // 60})
        got = {m["market_ticker"]: m.get("candlesticks") or [] for m in body["markets"]}
        out = []
        for s in spans:
            if s.market_id not in got:  # the venue drops a ticker it does not match; asked alone, it answers or fails
                out += self.bars(s, period_s)
                continue
            start, end = _window(s, period_s)  # the request's window is the whole group's
            out += [bar(s.market_id, c, period_s) for c in got[s.market_id] if start <= c["end_period_ts"] <= end]
        return out

    def bars(self, span: Span, period_s: int) -> list[Bar]:
        historical = span.settled_at < self.cutoff("market_settled_ts")
        path = (f"/historical/markets/{span.market_id}/candlesticks" if historical
                else f"/series/{span.series_id or span.market_id.split('-')[0]}/markets/{span.market_id}/candlesticks")
        start, end = _window(span, period_s)
        out = []
        while start < end:
            stop = min(end, start + period_s * MAX_CANDLES)
            body = self.api.get(path, {"start_ts": start, "end_ts": stop, "period_interval": period_s // 60})
            out += [bar(span.market_id, c, period_s) for c in body.get("candlesticks") or []]
            start = stop
        return out

    def trades(self, span: Span) -> Iterator[list[Trade]]:
        cut = self.cutoff("trades_created_ts")
        paths = (["/historical/trades"] if not span.open_time or span.open_time < cut else []) + \
                (["/markets/trades"] if span.settled_at >= cut else [])
        for path in paths:
            for rows, _, _ in self._walk({"ticker": span.market_id}, path, key="trades"):
                yield [trade(t) for t in rows]
