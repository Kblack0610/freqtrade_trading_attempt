"""Generated strategy families: current files, strategy loading and shipped configuration."""

import pkgutil
import sys
import tomllib
from pathlib import Path

from lab.families import generate
from lab.core import consts

LAB = Path(__file__).resolve().parents[1]
ACTIVE = LAB.parent / "user_data" / "strategies"
SYSTEM = ACTIVE / "system"


def test_every_family_file_is_what_the_generator_writes():
    assert {f.name for f in generate.families()} == {"system"}
    for fam in generate.families():
        assert generate.stale(fam) == [], f"rerun python lab/families/generate.py ({fam.name})"


def test_every_family_strategy_loads_by_name():
    """freqtrade finds a strategy by name only in a file containing `class <Name>(`; this is the load
    a backtest does, which list-strategies alone does not prove."""
    from freqtrade.configuration import Configuration
    from freqtrade.resolvers import StrategyResolver

    user_data = consts.REPO_ROOT / "user_data"
    base = Configuration.from_files([str(user_data / "config.base.json"),
                                     str(user_data / "exchanges" / "binanceus.json")])
    for fam in generate.families():
        timeframe = {name: tf for name, _, _, tf, _ in generate.rungs(tomllib.loads((fam / "family.toml").read_text()))}
        assert {f.stem for f in fam.glob("*.py")} == timeframe.keys(), fam.name
        for name, tf in sorted(timeframe.items()):
            # A fresh copy each time: the resolver writes the strategy's timeframe and exit into the config,
            # where they would override the next strategy's own.
            s = StrategyResolver.load_strategy({**base, "strategy_path": str(fam), "strategy": name})
            assert s.timeframe == tf and s.can_short is False and -1 < s.stoploss < 0, name


def test_no_lab_module_shadows_an_installed_one():
    """A module run as a script (`python /repo/lab/crypto/<module>.py`) puts its own directory first on sys.path, and
    the image's PYTHONPATH=/repo puts the lab and web packages ahead of site-packages, so no name in lab/ or in any of
    its package directories may be an installed one."""
    dirs = [LAB, *(p for p in LAB.iterdir() if (p / "__init__.py").is_file() and p.name != "tests")]
    lab = {p.stem for d in dirs for p in d.glob("*.py")} | {p.name for d in dirs for p in d.iterdir()
                                                             if p.is_dir() and not p.name.startswith(("_", "."))}
    lab -= {"__init__", "__main__"}
    repo = {"lab", "web"}
    installed = {m.name for m in pkgutil.iter_modules([p for p in sys.path if p and Path(p).resolve() not in (LAB, LAB.parent)])}
    assert (lab | repo) & (installed | set(sys.stdlib_module_names)) == set()


def test_the_system_takes_its_multipliers_from_the_book_and_its_config_from_its_family():
    from lab.crypto import bot

    user_data = consts.REPO_ROOT / "user_data"
    cfg = tomllib.loads((SYSTEM / "family.toml").read_text())
    assert generate.multipliers(cfg) == (1.10, 1.33)  # Table 19 FDM; App D IDM on 0.7 x the measured price correlation
    assert bot.strategy_configs(user_data, "SystemD") == [SYSTEM / "config.json"]
    assert bot.strategy_configs(user_data, "wtc") == []
    assert '"max_open_trades": 10' in (SYSTEM / "SystemD.py").read_text()  # embedded, so a config change reruns it
