"""Table tennis totals odds, read-only, through OddsPapi (`https://v5.oddspapi.io/en`, key in ODDSPAPI_KEY). We never
bet at a sportsbook.

Written to odds.py's totals shape, so families.line_book and tt_totals read it as they read the Odds API's: one
fixture is one market, `<fixtureId>:totals`, market_type `totals`, its outcomes each book's price on each side of
each full-match line, `<book>:Over 74.5`, priced as a buy (decimal d goes in `ask` as 1/d, `bid` stays empty, the
book's margin stays in). The title is `<participant 2> at <participant 1>` (OddsPapi's participant 1 is home or
first listed), the series `tabletennis_<tournamentId>` and the subtitle the tournament's name; close_time is the
start time.

A line is a market of OddsPapi's own (`/markets`: marketType `totals`, period `result`, its `handicap` the line, the
outcome names Over and Under), so a sweep reads the sport's markets once, then the fixtures starting within
`hours_ahead` (`/fixtures`), then each fixture's odds (`/fixtures/odds`), in start order, up to `max_fixtures`.
A finished fixture (statusId 2) resolves to its total points, `Total 78`: the sum of both players' points over the
numbered periods (`p1`, `p2`, ..., the games of a table tennis match). A fixture without per-game scores is not
resolved, since its games-won `result` row is not a points total. A cancelled one is left to the line's own void.

Requests (docs/markets.md, Table tennis data): a sweep costs 2 plus one per fixture; resolutions one a run. The
free tier is 250 a month, so `max_fixtures` and the cadence are the budget; each run prints its count. The key
rides in the query string, so an HTTP error is re-raised without the URL.
"""

import datetime as dt
import os
import re
from typing import Iterator

import requests

from lab.core.api import Api, num
from lab.market import Quote, Resolution

PERIOD = re.compile(r"p\d+")


def market_id(fixture_id: str) -> str:
    return f"{fixture_id}:totals"


def lines_of(markets: list[dict]) -> dict[int, str]:
    """outcomeId -> `Over 74.5` for every full-match totals line of the sport's markets."""
    out = {}
    for m in markets:
        line = num(m.get("handicap"))
        if m.get("marketType") != "totals" or m.get("period") != "result" or m.get("playerProp") or line is None:
            continue
        for o in m.get("outcomes") or []:
            if o.get("outcomeName") in ("Over", "Under"):
                out[int(o["outcomeId"])] = f"{o['outcomeName']} {line:g}"
    return out


def title_of(f: dict) -> str | None:
    p = f.get("participants") or {}
    home, away = p.get("participant1Name"), p.get("participant2Name")
    return f"{away} at {home}" if home and away else None


def start_of(f: dict) -> dt.datetime | None:
    s = f.get("startTime")
    return dt.datetime.fromtimestamp(s, dt.timezone.utc) if s is not None else None


def quotes(fixture: dict, odds: dict, lines: dict[int, str], ts: dt.datetime) -> list[Quote]:
    """Each active book price on a full-match totals line of one fixture (`/fixtures/odds` body's `odds`)."""
    title = title_of(fixture)
    if title is None:
        return []
    t = fixture.get("tournament") or {}
    base = dict(
        ts=ts, event_id=None, series_id=f"tabletennis_{t.get('tournamentId')}", title=title,
        subtitle=t.get("tournamentName"), status="open", open_time=None, close_time=start_of(fixture),
        bid=None, last=None, bid_size=None, ask_size=None, volume=None, open_interest=None,
    )
    out = []
    for book, prices in sorted((odds or {}).items()):
        for o in (prices or {}).values():
            word, price = lines.get(o.get("outcomeId")), num(o.get("price"))
            if word is None or not o.get("active", True) or not price or o.get("playerId"):
                continue
            out.append(Quote(market_id=market_id(fixture["fixtureId"]), market_type="totals",
                             outcome=f"{o.get('bookmaker') or book}:{word}", ask=1 / price, **base))
    return sorted(out, key=lambda q: q.outcome)


def resolution_of(fixture: dict) -> Resolution | None:
    """A finished fixture's totals market, resolved to both players' points over its games (module docstring)."""
    if (fixture.get("status") or {}).get("statusId") != 2:
        return None
    games = [s for k, s in (fixture.get("scores") or {}).items() if PERIOD.fullmatch(k)]
    points = [num(s.get(k)) for s in games for k in ("participant1Score", "participant2Score")]
    if not games or None in points:
        return None
    end = fixture.get("trueEndTime")
    settled = dt.datetime.fromisoformat(end.replace("Z", "+00:00")) if end else start_of(fixture)
    return Resolution(market_id=market_id(fixture["fixtureId"]), result=f"Total {sum(points):g}", value=1.0,
                      settled_at=settled)


class OddsPapi:
    name = "oddspapi"

    def __init__(self, cfg: dict, session=None, sleep=None, key: str | None = None, now=None):
        self.api = Api(self.name, cfg, session, sleep)
        self.sport = int(cfg["sport_id"])
        self.tournaments = set(cfg.get("tournaments") or ())
        self.bookmakers = ",".join(cfg.get("bookmakers") or ())
        self.hours = float(cfg.get("hours_ahead", 24))
        self.max_fixtures = int(cfg.get("max_fixtures", 10))
        self.now = now or (lambda: dt.datetime.now(dt.timezone.utc))
        self.requests = 0
        self.key = key or os.environ.get("ODDSPAPI_KEY")
        if not self.key:
            raise RuntimeError("oddspapi: ODDSPAPI_KEY is not set")

    def _get(self, path: str, params: dict):
        self.requests += 1
        try:
            return self.api.get(path, {"apiKey": self.key, **params})
        except requests.HTTPError as e:
            raise RuntimeError(f"oddspapi: HTTP {e.response.status_code} on {path}") from None
        finally:
            print(f"oddspapi: {path}, {self.requests} requests this run", flush=True)

    def fixtures(self, start: dt.datetime, end: dt.datetime) -> list[dict]:
        """The sport's fixtures starting from start to end in the configured tournaments (all when none is)."""
        got = self._get("/fixtures", {"sportId": self.sport, "startTimeFrom": int(start.timestamp()),
                                      "startTimeTo": int(end.timestamp())})
        return [f for f in got if not self.tournaments
                or (f.get("tournament") or {}).get("tournamentId") in self.tournaments]

    def open_markets(self) -> Iterator[list[Quote]]:
        now = self.now()
        upcoming = sorted((f for f in self.fixtures(now, now + dt.timedelta(hours=self.hours))
                           if (f.get("status") or {}).get("statusId") == 0 and title_of(f)),
                          key=lambda f: f.get("startTime") or 0)[:self.max_fixtures]
        if not upcoming:
            return
        lines = lines_of(self._get("/markets", {"sportId": self.sport}))
        for f in upcoming:
            params = {"fixtureId": f["fixtureId"], **({"bookmakers": self.bookmakers} if self.bookmakers else {})}
            body = self._get("/fixtures/odds", params)
            yield quotes(f, body.get("odds") or {}, lines, self.now())

    def resolutions(self, since: dt.datetime, cursor: str | None = None) -> Iterator[tuple[list[Resolution], str | None]]:
        """One page: every fixture that started from a day before `since` to now and has finished; storing one is
        idempotent, so the overlap only re-reads."""
        got = self.fixtures(since - dt.timedelta(days=1), self.now())
        yield [r for f in got if (r := resolution_of(f))], None
