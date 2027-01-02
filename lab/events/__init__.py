"""Event contracts and odds: venue adapters, the recorder and (later) the backtester and paper broker.

Plan id-like-to-setup-abundant-seahorse;
venue facts in docs/markets.md.
"""

import os
import tomllib
from pathlib import Path

CONFIG = Path(os.environ.get("MARKETS_CONFIG", Path(__file__).with_name("markets.toml")))


def paper_venues(path: Path | None = None) -> list[str]:
    """The venues that run a paper league, `[paper] venues` of lab/events/markets.toml."""
    return tomllib.loads((path or CONFIG).read_text())["paper"]["venues"]


def archive_venues(path: Path | None = None) -> list[str]:
    """The venues whose settled markets are archived: all but `[archive] keep_venues` of lab/events/markets.toml."""
    cfg = tomllib.loads((path or CONFIG).read_text())
    return [v for v in cfg["venues"] if v not in cfg["archive"]["keep_venues"]]


def sweep_ages(path: Path | None = None) -> tuple[int, dict[str, int]]:
    """Recorder freshness limits in minutes, shared by the site and exporter."""
    cfg = tomllib.loads((path or CONFIG).read_text())
    default = cfg["paper"]["max_book_age_min"]
    return default, {v: c.get("stale_after_min", default) for v, c in cfg["venues"].items()}


def results_watch(path: Path | None = None) -> dict:
    """What a collapse of a venue's stored results is measured by: the `results_*` keys of `[recorder]`."""
    rec = tomllib.loads((path or CONFIG).read_text())["recorder"]
    return {k: rec[k] for k in ("results_usual_days", "results_low_share", "results_min_day")}


def quiet_limits(path: Path | None = None) -> dict[str, int]:
    """Hours each `[paper] venues` venue may go without a paper order before the volume watch calls its league
    stopped: its `[venues.<v>] quiet_after_h`, else `[paper] quiet_after_h`."""
    cfg = tomllib.loads((path or CONFIG).read_text())
    default = cfg["paper"]["quiet_after_h"]
    return {v: cfg["venues"].get(v, {}).get("quiet_after_h", default) for v in cfg["paper"]["venues"]}
