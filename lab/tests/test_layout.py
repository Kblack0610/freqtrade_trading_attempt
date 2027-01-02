"""The layout rule (README, Layout): the core never imports a market package, so a market is an adapter of the core and
never the other way round."""

import ast
import pkgutil
import sys
from pathlib import Path

LAB = Path(__file__).resolve().parents[1]
MARKETS = ("events", "sports", "futures")


def lab_imports(path: Path) -> set[str]:
    """Every lab module a file names in an import, as its dotted path (`from lab import x` gives lab.x)."""
    out = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names if a.name.split(".")[0] == "lab"}
        elif isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] == "lab":
            out |= {node.module} if node.module != "lab" else {f"lab.{a.name}" for a in node.names}
    return out


def test_no_lab_module_shadows_an_installed_one():
    """A module run as a script (`python /repo/lab/money/<module>.py`) puts its own directory first on sys.path, and
    the image's PYTHONPATH=/repo puts the lab and web packages ahead of site-packages, so no name in lab/ or in any of
    its package directories may be an installed one."""
    dirs = [LAB, *(p for p in LAB.iterdir() if (p / "__init__.py").is_file() and p.name != "tests")]
    lab = {p.stem for d in dirs for p in d.glob("*.py")} | {p.name for d in dirs for p in d.iterdir()
                                                             if p.is_dir() and not p.name.startswith(("_", "."))}
    lab -= {"__init__", "__main__"}
    repo = {"lab", "web"}
    installed = {m.name for m in pkgutil.iter_modules([p for p in sys.path if p and Path(p).resolve() not in (LAB, LAB.parent)])}
    assert (lab | repo) & (installed | set(sys.stdlib_module_names)) == set()


def test_core_imports_no_market_package():
    found = {f"{p.relative_to(LAB.parent)}: {m}" for p in (LAB / "core").glob("*.py") for m in lab_imports(p)
             if m.split(".")[1] in MARKETS}
    assert found == set()


def test_every_market_package_exists():
    """A renamed market package would let the rule above pass on nothing."""
    assert all((LAB / m / "__init__.py").is_file() for m in MARKETS)


def test_lab_imports_sees_a_market_import(tmp_path):
    """Negative control: the scanner catches both import forms."""
    f = tmp_path / "x.py"
    f.write_text("from lab import events\nfrom lab.futures.funding import main\nimport lab.sports.odds\n")
    assert lab_imports(f) == {"lab.events", "lab.futures.funding", "lab.sports.odds"}


# The clean-root guard (docs/systematic-trading.md): one system and one risk module. Each scan takes
# a root so a negative control can plant a violation under tmp_path.

ROOT = LAB.parent
LANES = ("events", "sports", "futures", "money", "inputs", "stages")
ESTIMATORS = {"ewma_vol", "price_vol", "deflated_sharpe"}


def py_files(root: Path, *parts: str):
    return [p for d in parts for p in sorted((root / d).rglob("*.py")) if "tests" not in p.relative_to(root).parts]


def strategy_classes(root: Path) -> list[str]:
    """A Freqtrade strategy class anywhere in lab or web: the engine in lab/system is the one system."""
    return [f"{p.relative_to(root)}: {n.name}" for p in py_files(root, "lab", "web") for n in ast.walk(ast.parse(p.read_text()))
            if isinstance(n, ast.ClassDef) and any("Strategy" in ast.unparse(b) for b in n.bases)]


def second_risk_math(root: Path) -> list[str]:
    """The volatility estimate, its annualisation and deflated_sharpe live in lab/core/risk.py alone: no other
    `def` of those names, and no `sqrt(365)` or `365 ** 0.5` written out."""
    out = []
    for p in py_files(root, "lab", "web", "ci"):
        rel = p.relative_to(root)
        if rel == Path("lab/core/risk.py"):
            continue
        for n in ast.walk(ast.parse(p.read_text())):
            if isinstance(n, ast.FunctionDef) and n.name in ESTIMATORS:
                out.append(f"{rel}:{n.lineno} def {n.name}")
            if isinstance(n, ast.Call) and n.args and ast.unparse(n.func).endswith("sqrt") and ast.unparse(n.args[0]) == "365":
                out.append(f"{rel}:{n.lineno} sqrt(365)")
            if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Pow) and ast.unparse(n.left) == "365" \
                    and ast.unparse(n.right) == "0.5":
                out.append(f"{rel}:{n.lineno} 365 ** 0.5")
    return out


def test_no_strategy_class():
    assert strategy_classes(ROOT) == []


def test_one_risk_module():
    assert second_risk_math(ROOT) == []
    assert (LAB / "core" / "risk.py").is_file()


def plant(root: Path, rel: str, text: str):
    f = root / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)


def test_the_guard_fails_on_each_planted_violation(tmp_path):
    """Negative control: a clean tree passes every scan, and one planted violation of each kind fails its own."""
    plant(tmp_path, "lab/core/risk.py", "def ewma_vol(): pass\ndef deflated_sharpe(): pass\n")
    for lane in LANES:
        plant(tmp_path, f"lab/{lane}/x.py", "from lab.core import db\n")
    plant(tmp_path, "web/app.py", "x = 1\n")
    plant(tmp_path, "ci/x.py", "x = 1\n")
    scans = (strategy_classes, second_risk_math)
    assert [s(tmp_path) for s in scans] == [[], []]
    plants = [
        ("lab/other.py", "class Z(IStrategy):\n    pass\n", strategy_classes),
        ("lab/a.py", "def deflated_sharpe(r): pass\n", second_risk_math),
        ("lab/b.py", "def ewma_vol(r): pass\n", second_risk_math),
        ("lab/c.py", "import math\nv = s * math.sqrt(365)\n", second_risk_math),
    ]
    for rel, text, scan in plants:
        plant(tmp_path, rel, text)
        assert scan(tmp_path), rel
        (tmp_path / rel).unlink()
    assert [s(tmp_path) for s in scans] == [[], []]


def readme_tree() -> str:
    text = (ROOT / "README.md").read_text()
    return text.split("```\nfreqtrade_trading_attempt/", 1)[1].split("```", 1)[0]


def missing_from_tree(tree: str, root: Path) -> list[str]:
    """Each top-level file or directory and each lab package the tree does not name."""
    want = [p.name for p in root.iterdir() if not p.name.startswith(".") and p.name not in ("node_modules", "__pycache__")]
    want += [f"lab/{p.name}" for p in (root / "lab").iterdir() if p.is_dir() and p.name not in ("__pycache__",)]
    return [w for w in want if (w.split("/")[-1] + ("/" if (root / w).is_dir() else "")) not in tree]


def test_readme_tree_names_every_root_entry():
    assert missing_from_tree(readme_tree(), ROOT) == []


def test_readme_tree_check_sees_a_missing_entry(tmp_path):
    """Negative control: an entry the tree leaves out is reported."""
    (tmp_path / "lab" / "core").mkdir(parents=True)
    (tmp_path / "newdir").mkdir()
    assert missing_from_tree("lab/\n  core/\n", tmp_path) == ["newdir"]
