"""P10's scoring modules and jobs must not return as files, imports or documented entry points."""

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
JOBS = {"analysis", "walkforward"}
REFERENCE = re.compile(r"lab[/.]crypto[/.](?:" + "|".join(SCORING) + r")(?![\w])")


def retired(root: Path) -> list[str]:
    bad = []
    for name in SCORING:
        for rel in (f"lab/crypto/{name}.py", f"lab/tests/test_{name}.py"):
            if (root / rel).exists():
                bad.append(rel)
    registry = root / "lab/jobs.toml"
    if registry.exists():
        bad.extend(f"job:{name}" for name in sorted(JOBS & tomllib.loads(registry.read_text())["jobs"].keys()))
    files = [root / "README.md", root / "Dockerfile"]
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
                    if any(alias.name in SCORING for alias in node.names):
                        bad.append(f"{rel}:{node.lineno}")
    return bad


def test_scoring_is_retired():
    assert retired(ROOT) == []


@pytest.mark.parametrize("name", SCORING)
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


def test_system_survivorship_and_candle_modules_stay_allowed(tmp_path):
    path = tmp_path / "lab/kept.py"
    path.parent.mkdir()
    path.write_text("from lab.system import survivorship\nfrom lab.crypto import backfill, snapshot, listings\n")
    assert retired(tmp_path) == []
