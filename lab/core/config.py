"""The shared thresholds every lane reads, and the one gate row they produce.

load_config reads lab/core/gates.toml ([confidence], [lockbox], [risk], [book], [bankroll], [live], [watcher] and the
research sections the surviving analysis reads). Crypto-only suggestion settings stay in lab/crypto/suggest.toml.
"""

import os
import tomllib
from pathlib import Path

from lab.core.util import finite

CONFIG = Path(os.environ.get("GATES_CONFIG", Path(__file__).resolve().parent / "gates.toml"))


def load_config(path: Path = CONFIG) -> dict:
    return tomllib.loads(path.read_text())


def gate(name: str, value, need: str, ok: bool) -> dict:
    return {"gate": name, "value": finite(value), "need": need, "pass": bool(ok)}
