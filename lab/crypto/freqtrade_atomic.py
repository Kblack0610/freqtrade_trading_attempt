#!/usr/bin/env python3
"""Atomic candle writes for the lab PVC, and freqtrade's own CLI with them.

freqtrade's feather handler rewrites each series in place, so a reader of the lab PVC (the nightly analysis and its
reproduce step, the snapshot publish) could open a half-written file: a reproduce fold that read okx 1m while
backfill-research appended to it failed with "Not an Arrow file" (ar-8905), and a run killed mid-write left a
truncated file (tr-490). backfill.handler writes through atomic_feather, and backfill.Cli runs
`python -m lab.crypto.freqtrade_atomic download-data ...` in place of `freqtrade download-data`.
"""

import os
from pathlib import Path

from freqtrade.data.history.datahandlers.featherdatahandler import FeatherDataHandler
from pandas import DataFrame


def atomic_feather() -> None:
    """Make every feather series this process writes go to a temp file of its own, renamed over the old one.
    Patched on freqtrade's class, since download-data picks its handler by name. Idempotent."""
    store = FeatherDataHandler._store_dataframe
    if getattr(store, "atomic", False):
        return

    def store_atomic(self, data: DataFrame, filename: Path) -> None:
        tmp = filename.with_name(f"{filename.name}.{os.getpid()}.tmp")  # one per writer, so two never share it
        try:
            store(self, data, tmp)
            os.replace(tmp, filename)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    store_atomic.atomic = True
    FeatherDataHandler._store_dataframe = store_atomic


if __name__ == "__main__":
    from freqtrade import main

    atomic_feather()
    main.main()
