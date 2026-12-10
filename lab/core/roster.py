"""The league roster: one row per bot, pod N runs row N (blank lines and # comments skipped).

A row is `name exchange strategy [cohort overlay] [ws=off]`; a 3-column row is cohort `league`, overlay `base`.
"""

import sys
from pathlib import Path
from typing import NamedTuple

from lab.core.consts import BASE


class Row(NamedTuple):
    name: str
    exchange: str
    strategy: str
    cohort: str = "league"
    overlay: str = ""  # '' or 'base'; lab/crypto/bot.py refuses any other since overlays retired (tr-606)
    ws_off: bool = False


def roster_rows(path: Path) -> list[Row]:
    rows = []
    for n, raw in enumerate(path.read_text().splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        ws_off = parts[-1] == "ws=off"
        if ws_off:
            parts.pop()
        if len(parts) not in (3, 5):
            print(f"league: {path}:{n}: want 'name exchange strategy [cohort overlay] [ws=off]', got {raw!r}", file=sys.stderr)
            sys.exit(2)
        if len(parts) == 5 and parts[4] == BASE:
            parts[4] = ""
        rows.append(Row(*parts, ws_off=ws_off))
    return rows
