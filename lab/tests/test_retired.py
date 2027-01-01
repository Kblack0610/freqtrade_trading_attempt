"""The scoring jobs (P10) and the Freqtrade bots (P9) must not return as files, imports, jobs, metrics or documented entry points."""

import ast
from pathlib import Path
import re
import tomllib

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCORING = (
    "analyze", "walkforward", "confidence", "book", "mixtures", "robustness", "reproduce",
    "survivorship", "volatility", "diagnostics", "diversity", "variations",
)
BOTS = ("bot", "ingest", "live", "league")
MODULES = SCORING + BOTS
FILES = ("lab/core/roster.py",)
JOBS = {"analysis", "walkforward", "league", "ingest"}
REFERENCE = re.compile(r"lab[/.]crypto[/.](?:" + "|".join(MODULES) + r")(?![\w])"
                       r"|lab[/.]core[/.]roster(?![\w])|freqtrade-(?:league|ingest|api)(?![\w])|trader_(?:bot|ingest)_|LEAGUE_ROSTER")


def retired(root: Path) -> list[str]:
    bad = []
    bad.extend(rel for rel in FILES if (root / rel).exists())
    for name in MODULES:
        for rel in (f"lab/crypto/{name}.py", f"lab/tests/test_{name}.py"):
            if (root / rel).exists():
                bad.append(rel)
    registry = root / "lab/jobs.toml"
    if registry.exists():
        bad.extend(f"job:{name}" for name in sorted(JOBS & tomllib.loads(registry.read_text())["jobs"].keys()))
    files = [root / "README.md", root / "Dockerfile", root / "CLAUDE.md"]
    for directory in ("lab", "web", "ci", "docs", "config", ".forgejo"):
        files.extend((root / directory).rglob("*"))
    for path in files:
        if not path.is_file() or path.suffix not in (".py", ".md", ".toml", ".yaml", ".yml", ".html", ".json", ".sh", ""):
            continue
        rel = path.relative_to(root)
        if path == Path(__file__) or "migrations" in rel.parts or "__pycache__" in rel.parts:
            continue
        text = path.read_text()
        if REFERENCE.search(text):
            bad.append(str(rel))
        if path.suffix == ".py":
            for node in ast.walk(ast.parse(text)):
                if isinstance(node, ast.ImportFrom) and node.module == "lab.crypto":
                    if any(alias.name in MODULES for alias in node.names):
                        bad.append(f"{rel}:{node.lineno}")
    return bad


def test_scoring_and_the_bots_are_retired():
    assert retired(ROOT) == []


@pytest.mark.parametrize("name", MODULES)
def test_each_module_and_its_test_are_forbidden(tmp_path, name):
    for rel in (f"lab/crypto/{name}.py", f"lab/tests/test_{name}.py"):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
        assert retired(tmp_path) == [rel]
        path.unlink()
    assert retired(tmp_path) == []


@pytest.mark.parametrize("reference", [
    "from lab.crypto import analyze",
    "import lab.crypto.walkforward",
    "from lab.crypto.confidence import run",
    "python -m lab.crypto.reproduce",
    "See lab/crypto/diagnostics.py",
    "from lab.crypto import bot",
    "from lab.core.roster import rows",
    "python -m lab.crypto.ingest",
    "See lab/crypto/live.py",
    "kubectl logs job/freqtrade-ingest-1",
    "the trader_bot_dry_run series",
])
def test_imports_and_documented_commands_are_forbidden(tmp_path, reference):
    path = tmp_path / ("README.md" if not reference.startswith(("from", "import")) else "lab/caller.py")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(reference)
    assert retired(tmp_path)


@pytest.mark.parametrize("job", sorted(JOBS))
def test_retired_job_registration_is_forbidden(tmp_path, job):
    path = tmp_path / "lab/jobs.toml"
    path.parent.mkdir()
    path.write_text(f'[jobs]\n{job} = ["lab.migrate"]\n')
    assert retired(tmp_path) == [f"job:{job}"]


def test_the_roster_module_is_forbidden(tmp_path):
    path = tmp_path / "lab/core/roster.py"
    path.parent.mkdir(parents=True)
    path.write_text("")
    assert retired(tmp_path) == ["lab/core/roster.py"]


def test_system_survivorship_and_candle_modules_stay_allowed(tmp_path):
    path = tmp_path / "lab/kept.py"
    path.parent.mkdir()
    path.write_text("from lab.system import survivorship\nfrom lab.crypto import backfill, snapshot, listings\n")
    assert retired(tmp_path) == []
