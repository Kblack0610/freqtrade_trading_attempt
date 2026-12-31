"""The status page's lane cards (web/lanes.toml): one per lane, a big counted number in its state hue, labelled parts and
up to three rows to look at first.

A card counts nothing of its own: it maps rows the lane's tab already reads (web/app.py passes them in), under the
tab's own staleness rule, so card and tab cannot disagree. Levels are red (broken), amber (needs a look), nodata
(nothing to count yet, never green) and green (counted and fine); cards sort in that order, toml order within a level.
"""

import datetime as dt
import tomllib
from collections.abc import Callable
from pathlib import Path

from lab.inputs import calls as calls_lab
from lab import inputs as inputs_lab

CONFIG = Path(__file__).resolve().parent / "lanes.toml"
LEVELS = ("red", "amber", "nodata", "green")  # first is worst
TONES = {"red": "bad", "amber": "warn", "green": "ok"}  # the kit's kb-tile data-tone per level; nodata has none
SHOWN_FIRST = 3


def load() -> list[dict]:
    return tomllib.loads(CONFIG.read_text())["lane"]


def usd(v: float) -> str:
    return f"{v:,.2f} USD"


def part(label: str, value, level: str = "") -> dict:
    return {"label": label, "value": str(value), "level": level}


def row(text: str, sub: str, level: str, href: str = "", at: dt.datetime | None = None) -> dict:
    return {"text": text, "sub": sub, "level": level, "href": href, "at": at}


def old(t: dt.datetime | None, now: dt.datetime, hours: float) -> bool:
    return t is None or now - t > dt.timedelta(hours=hours)


def card(big, unit: str, level: str, counted: str, parts: list | None = None, first: list | None = None) -> dict:
    return {"big": str(big), "unit": unit, "level": level, "counted": counted, "parts": parts or [],
            "first": (first or [])[:SHOWN_FIRST], "more": max(0, len(first or []) - SHOWN_FIRST)}


def empty(unit: str, counted: str) -> dict:
    return card("-", unit, "nodata", counted)


def system_book(read: dict, now: dt.datetime, cfg: dict) -> dict:
    day, prices = read["system_day"], read["prices"]
    if not day:
        return empty("no paper pass yet", "system_daily: no paper rows")
    late = old(day["written_at"], now, read["book_late_h"])
    stale = [p for p in prices if old(p["final_at"], now, p["max_h"])]
    parts = [part("newest day", day["day"].isoformat()), part("instruments priced", len(prices) - len(stale))]
    parts += [part("stale prices", len(stale), "amber")] if stale else []
    first = [row("paper pass", "last written", "amber", "/", day["written_at"])] if late else []
    first += [row(p["instrument"], "newest close final" if p["final_at"] else "no close", "amber", f"/instruments/{p['instrument']}",
                  p["final_at"]) for p in stale]
    return card(len(prices) - len(stale), f"of {len(prices)} instruments priced", "amber" if late or stale else "green",
                f"the paper book's newest write, stale past {read['book_late_h']:g} h; each instrument's newest final close, "
                "stale past its class's price_stale_hours (lab/core/gates.toml [watcher])", parts, first)


def betting(read: dict, now: dt.datetime, cfg: dict) -> dict:
    accounts = read["paper"]
    if not accounts:
        return empty("no paper accounts", "paper_accounts: no rows")
    ages = read["paper_max_age_h"]
    late = [a for a in accounts if old(a["marked_at"], now, ages.get(a["venue"], read["stale_h"]))]
    marked = [a for a in accounts if a["marked_at"] and a["equity"] is not None]
    venues = sorted({a["venue"] for a in accounts})
    parts = [part("venues", ", ".join(venues)), part("fills", sum(a["fills"] for a in accounts)),
             part("settled", sum(a["settled"] for a in accounts)),
             part("open positions", sum(a["open_positions"] or 0 for a in marked)),
             part("paper P&L", usd(sum(a["equity"] - a["capital"] for a in marked)))]
    parts += [part("stale", len(late), "amber")] if late else []
    first = [row(a["account"], "never marked" if not a["marked_at"] else "last marked", "amber", "/results#event-contracts",
                 a["marked_at"]) for a in late]
    return card(len(accounts) - len(late), f"of {len(accounts)} accounts marked", "amber" if late else "green",
                "each account's newest mark; stale past its venue's paper age in web/venues.toml", parts, first)


def calls(read: dict, now: dt.datetime, cfg: dict) -> dict:
    found = read["calls"]
    if not found:
        return empty("no calls recorded", "calls: no rows")
    slack, today = read["calls_cfg"]["slack_days"], now.date()
    scored = waiting = 0
    first = []
    for c in found:
        for h in c["horizons"]:
            if str(h) in c["scores"]:
                scored += 1
            elif calls_lab.overdue(c["entry_session"], h, today, slack):
                first.append(row(f"{c['ticker']} {c['direction']}", f"{h}-session horizon unscored", "red", "/calls"))
            else:
                waiting += 1
    parts = [part("horizons scored", scored), part("waiting", waiting)]
    parts += [part("overdue", len(first), "red")] if first else []
    return card(len(found), "calls recorded", "red" if first else "green",
                f"every call and horizon; overdue past its span plus {slack} days", parts, first)


def venues(read: dict, now: dt.datetime, cfg: dict) -> dict:
    found = read["venues"]
    if not found:
        return empty("no venues", "web/venues.toml: no venues")
    n = {s: [v for v in found if v["status"] == s] for s in ("connected", "error", "stale", "missing")}
    parts = [part("connected", len(n["connected"]))]
    parts += [part("error", len(n["error"]), "red")] if n["error"] else []
    parts += [part("stale", len(n["stale"]), "amber")] if n["stale"] else []
    parts += [part("not read yet", len(n["missing"]))] if n["missing"] else []
    first = [row(v["name"], next((c["error"] for c in v["checks"] if c["error"]), "error"), "red", "/accounts")
             for v in n["error"]]
    first += [row(v["name"], "stale read or drill", "amber", "/accounts", max((c["at"] for c in v["checks"] if c["at"]),
                                                                           default=None)) for v in n["stale"]]
    first += [row(v["name"], v.get("human", ""), "", "/accounts") for v in n["missing"]]
    level = "red" if n["error"] else "amber" if n["stale"] else "green" if n["connected"] else "nodata"
    return card(len(n["connected"]), f"of {len(found)} venues connected", level,
                "web/venues.toml checks: a recent read or drill with no error", parts, first)


def recorder(read: dict, now: dt.datetime, cfg: dict) -> dict:
    found = read["recorder"]
    if not found:
        return empty("no venues recorded", "venues: no rows")
    max_min, ages = read["recorder_ages"]
    swept = [v for v in found if v["started_at"]]
    late = [v for v in swept if old(v["last_ok"], now, ages.get(v["venue"], max_min) / 60)]
    failing = sum(v["failed_1d"] for v in found)
    parts = [part("failed sweeps, 1 d", failing, "amber" if failing else "")]
    parts += [part("stale", len(late), "amber")] if late else []
    parts += [part("never swept", len(found) - len(swept))] if len(swept) < len(found) else []
    first = [row(v["venue"], f"sweep failed: {v['error']}" if v["ok"] is False else "last good sweep" if v["last_ok"] else "no good sweep", "amber",
                 "/markets", v["last_ok"]) for v in late]
    fed = inputs_lab.freshness(read["inputs"], now)
    stale = [i for i in fed if i["stale"]]
    parts += [part("inputs fresh", f"{len(fed) - len(stale)} of {len(fed)}", "amber" if stale else "")] if fed else []
    first += [row(i["input"], f"{i['title']}: newest reading" if i["newest"] else f"{i['title']}: never read", "amber",
                  "/markets", i["newest"]) for i in stale]
    level = "amber" if late or failing or stale else "green" if swept else "nodata"
    return card(len(swept) - len(late), f"of {len(found)} venues fresh", level,
                f"each venue's newest good sweep; stale past {max_min} min or its stale_after_min (lab/events/markets.toml); "
                "each input's newest reading, stale past its fresh_min (lab/inputs/inputs.toml)", parts, first)


def money(read: dict, now: dt.datetime, cfg: dict) -> dict:
    bank, watch = read["bankroll"], read["watch"]
    stopped = [w for w in watch if w["stopped_at"] or w["breached_at"]]
    first = []
    if bank and bank["breached_at"]:
        first.append(row("bankroll", f"stopped: {bank['reason']}", "red", "/accounts", bank["breached_at"]))
    first += [row(w["bot"], "entries stopped" if w["stopped_at"] else "loss limit breached", "amber", "/accounts",
                  w["stopped_at"] or w["breached_at"]) for w in stopped]
    parts = [part("guard", "lifted" if read["guard_lifted"] else "locked"),
             part("money accounts", bank["accounts"] if bank else 0),
             part("watched", len(watch))]
    parts += [part("stopped", len(stopped), "amber")] if stopped else []
    level = "red" if bank and bank["breached_at"] else "amber" if stopped else "green"
    if read["guard_lifted"] and bank:
        big, unit = f"{bank['equity']:,.0f}", f"USD equity of a {bank['cap']:,.0f} USD cap"
    else:
        big, unit = ("Dry run", "no real money can trade") if not read["guard_lifted"] else ("-", "bankroll not checked")
    return card(big, unit, level, "lab/money/guard.py GUARD_LIFTED, the bankroll row and every watch row", parts, first)


READERS: dict[str, Callable[[dict, dt.datetime, dict], dict]] = {
    "system": system_book, "betting": betting, "calls": calls, "venues": venues, "recorder": recorder, "money": money,
}


def cards(read: dict, now: dt.datetime | None = None) -> list[dict]:
    """Every lane in web/lanes.toml as a card, red then amber then no data then green, toml order within each."""
    now = now or dt.datetime.now(dt.timezone.utc)
    out = [{**lane, **READERS[lane["id"]](read, now, lane)} for lane in load()]
    return sorted(out, key=lambda c: LEVELS.index(c["level"]))


def kpis(read: dict, shown: list[dict]) -> list[dict]:
    """The status KPI row: the system and venues cards' big numbers, then how many lanes sit at each level but green.
    Counts the cards from cards(), so the row and the cards cannot disagree."""
    by = {c["id"]: c for c in shown}
    tiles = [{"label": "Instruments priced", "value": by["system"]["big"], "sub": f"of {len(read['prices'])}" if read["prices"] else "",
              "tone": TONES.get(by["system"]["level"], "")},
             {"label": "Venues connected", "value": by["venues"]["big"], "sub": f"of {len(read['venues'])}" if read["venues"] else "",
              "tone": TONES.get(by["venues"]["level"], "")}]
    for level, label in (("red", "Lanes broken"), ("amber", "Lanes to look at"), ("nodata", "Lanes with no data")):
        n = sum(c["level"] == level for c in shown)
        tiles.append({"label": label, "value": str(n), "sub": "", "tone": TONES.get(level, "") if n else ""})
    return tiles
