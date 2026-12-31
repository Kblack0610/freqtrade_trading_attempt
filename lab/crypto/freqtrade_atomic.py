#!/usr/bin/env python3
"""Atomic candle writes for the lab PVC, and freqtrade's own CLI with them.

freqtrade's feather handler rewrites each series in place, so a reader of the lab PVC (the nightly analysis and its
reproduce step, the snapshot publish) could open a half-written file: a reproduce fold that read okx 1m while
backfill-research appended to it failed with "Not an Arrow file" (ar-8905), and a run killed mid-write left a
truncated file (tr-490). backfill.handler writes through atomic_feather, and backfill.Cli runs
`python -m lab.crypto.freqtrade_atomic download-data ...` in place of `freqtrade download-data`.
"""

import os
import socket
import time
from pathlib import Path

from freqtrade.data.history.datahandlers.featherdatahandler import FeatherDataHandler
from pandas import DataFrame

# A temp file older than this belongs to a writer that died before its except ran (SIGKILL, OOM, deadline): no pod
# that writes the lab PVC lives longer (activeDeadlineSeconds: backfill and backfill-research 6 h, walkforward 8 h).
STALE_TMP_S = 12 * 3600


def sweep_stale(filename: Path) -> None:
    """Delete the temp files a killed writer left beside filename; a pod-named one is never reused by a later run."""
    cutoff = time.time() - STALE_TMP_S
    for left in filename.parent.glob(f"{filename.name}.*.tmp"):
        try:
            if left.stat().st_mtime < cutoff:
                left.unlink()
        except FileNotFoundError:  # another writer swept it first
            pass


def atomic_feather() -> None:
    """Make every feather series this process writes go to a temp file of its own, renamed over the old one.
    Patched on freqtrade's class, since download-data picks its handler by name. Idempotent."""
    store = FeatherDataHandler._store_dataframe
    if getattr(store, "atomic", False):
        return

    def store_atomic(self, data: DataFrame, filename: Path) -> None:
        # One name per writer: every pod's writer is PID 1, so a pid alone collided when backfill and
        # backfill-research both ran the binanceus listings step on the shared PVC (ar-11836); the pod name parts them.
        tmp = filename.with_name(f"{filename.name}.{socket.gethostname()}.{os.getpid()}.tmp")
        sweep_stale(filename)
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
