"""Signal categories are independent of the data a family reads; the data itself is lab/inputs/inputs.toml's."""

import tomllib
from pathlib import Path

from lab import inputs

CONFIG = Path(__file__).with_name("taxonomy.toml")


def load(path: Path = CONFIG) -> dict:
    cfg = tomllib.loads(path.read_text())
    for category in cfg["market_categories"].values():
        validate(category, cfg)
    for name, entry in inputs.load().items():
        if entry["signal_source"] not in cfg["signal_sources"]:
            raise ValueError(f"input {name}: signal_source must name a configured signal source")
    return cfg


def validate(category: dict, cfg: dict | None = None) -> None:
    cfg = cfg if cfg is not None else load()
    if category.get("signal_source") not in cfg["signal_sources"]:
        raise ValueError("signal_source must name a configured signal source")
    if not category.get("instrument") or not category.get("horizon"):
        raise ValueError("category needs instrument and horizon")
