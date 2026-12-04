"""Run `freqtrade trade` with Python's own old-generation GC thresholds; league.py and live.py exec it.

freqtrade's main() sets gc.set_threshold(50_000, 500, 1000), tuned for the generational GC. Python 3.14's
incremental GC reads threshold 1 as how slowly to scan the old generation, so at 500 the cycles every API read
of trades and orders leaves behind are never collected: a league bot grew about 5 MiB per /balance call into
its 768Mi limit (tr-508). This keeps freqtrade's young threshold and puts back Python's default for the rest.
lab/tests/test_league.py checks it.
"""

import gc
import sys

YOUNG = 50_000
OLD = gc.get_threshold()[1:]


def set_threshold() -> None:
    gc.set_threshold(YOUNG, *OLD)


def command(user_data, strategy: str, state, configs) -> list[str]:
    """The `freqtrade trade` command league.py and live.py exec, run through this module."""
    args = [sys.executable, "-m", "lab.crypto.bot", "trade", "--userdir", str(user_data), "--recursive-strategy-search",
            "--strategy", strategy, "--db-url", f"sqlite:///{state}/tradesv3.sqlite"]
    for c in configs:
        args += ["--config", str(c)]
    return args


def main() -> None:
    import freqtrade.main as ft

    if not callable(getattr(ft, "gc_set_threshold", None)):
        sys.exit("bot: freqtrade.main no longer calls gc_set_threshold; recheck tr-508 before starting")
    ft.gc_set_threshold = set_threshold
    ft.main(sys.argv[1:])


if __name__ == "__main__":
    main()
