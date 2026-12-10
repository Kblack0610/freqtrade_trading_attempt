"""The layout rule (README, Layout): the core never imports a market package, so a market is an adapter of the core and
never the other way round."""

import ast
from pathlib import Path

LAB = Path(__file__).resolve().parents[1]
MARKETS = ("crypto", "events", "sports", "stocks", "futures")


def lab_imports(path: Path) -> set[str]:
    """Every lab module a file names in an import, as its dotted path (`from lab import x` gives lab.x)."""
    out = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names if a.name.split(".")[0] == "lab"}
        elif isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] == "lab":
            out |= {node.module} if node.module != "lab" else {f"lab.{a.name}" for a in node.names}
    return out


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
    f.write_text("from lab import events\nfrom lab.crypto.analyze import main\nimport lab.sports.odds\n")
    assert lab_imports(f) == {"lab.events", "lab.crypto.analyze", "lab.sports.odds"}


# The clean-root guard (docs/systematic-trading.md): one system, one risk module, no ROI table, no lane reaching into
# the crypto adapter. Each scan takes a root so a negative control can plant a violation under tmp_path.
import json
import tomllib

ROOT = LAB.parent
LANES = ("events", "sports", "stocks", "futures", "money", "inputs", "stages")
STRATEGY_HOMES = ("system", "lookahead_bias")
RESEARCH = Path("lab/futures/research")  # by-hand futures research strategies, the futures lane's own
ESTIMATORS = {"ewma_vol", "price_vol", "deflated_sharpe"}


def py_files(root: Path, *parts: str):
    return [p for d in parts for p in sorted((root / d).rglob("*.py")) if "tests" not in p.relative_to(root).parts]


def strays(root: Path) -> list[str]:
    """Strategy files outside user_data/strategies/{system,lookahead_bias}: any .py under strategies in another
    directory or loose, and an IStrategy subclass anywhere in lab or web outside the futures research."""
    out = [str(p.relative_to(root)) for p in sorted((root / "user_data" / "strategies").rglob("*.py"))
           if p.relative_to(root / "user_data" / "strategies").parts[0] not in STRATEGY_HOMES]
    for p in py_files(root, "lab", "web"):
        if RESEARCH in p.relative_to(root).parents:
            continue
        for n in ast.walk(ast.parse(p.read_text())):
            if isinstance(n, ast.ClassDef) and any("Strategy" in ast.unparse(b) for b in n.bases):
                out.append(f"{p.relative_to(root)}: {n.name}")
    return out


def second_risk_math(root: Path) -> list[str]:
    """The volatility estimate, its annualisation and deflated_sharpe live in lab/core/risk.py alone: no other
    `def` of those names, and no `sqrt(365)` or `365 ** 0.5` written out."""
    out = []
    for p in py_files(root, "lab", "web", "ci", "user_data"):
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


def roi_tables(root: Path) -> list[str]:
    """Every `minimal_roi` written in code or config other than {"0": 100}, the book's no-ROI rule: a bot holds
    until its forecast says otherwise. The lookahead_bias controls keep the published tables they were taken with."""
    bad = []
    for p in [*py_files(root, "lab", "user_data"), *(root / "user_data").rglob("*.toml"), *(root / "lab").rglob("*.toml"),
              *(root / "user_data").rglob("*.json")]:
        rel = p.relative_to(root)
        if "lookahead_bias" in rel.parts or "tests" in rel.parts:
            continue
        if p.suffix == ".py":
            vals = [(n.lineno, n.value) for n in ast.walk(ast.parse(p.read_text())) if isinstance(n, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == "minimal_roi" for t in n.targets)]
            for line, v in vals:
                try:
                    if ast.literal_eval(v) != {"0": 100}:
                        bad.append(f"{rel}:{line}")
                except ValueError:
                    pass  # read from a settings file, which this scan reads too
        else:
            stack = [tomllib.loads(p.read_text()) if p.suffix == ".toml" else json.loads(p.read_text())]
            while stack:
                for k, v in stack.pop().items():
                    if k == "minimal_roi" and v != {"0": 100}:
                        bad.append(f"{rel}: {k} = {v}")
                    if isinstance(v, dict):
                        stack.append(v)
    return bad


def lane_crypto_imports(root: Path) -> list[str]:
    return [f"{p.relative_to(root)}: {m}" for lane in LANES for p in sorted((root / "lab" / lane).rglob("*.py"))
            if "tests" not in p.parts for m in lab_imports(p) if m == "lab.crypto" or m.startswith("lab.crypto.")]


def test_no_strategy_outside_system_or_lookahead_bias():
    assert strays(ROOT) == []


def test_one_risk_module():
    assert second_risk_math(ROOT) == []
    assert (LAB / "core" / "risk.py").is_file()


def test_no_roi_table():
    assert roi_tables(ROOT) == []


def test_no_lane_imports_the_crypto_adapter():
    assert lane_crypto_imports(ROOT) == []


def plant(root: Path, rel: str, text: str):
    f = root / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)


def test_the_guard_fails_on_each_planted_violation(tmp_path):
    """Negative control: a clean tree passes every scan, and one planted violation of each kind fails its own."""
    plant(tmp_path, "user_data/strategies/system/S.py", "class S(IStrategy):\n    minimal_roi = {'0': 100}\n")
    plant(tmp_path, "lab/core/risk.py", "def ewma_vol(): pass\ndef deflated_sharpe(): pass\n")
    for lane in LANES:
        plant(tmp_path, f"lab/{lane}/x.py", "from lab.core import db\n")
    plant(tmp_path, "web/app.py", "x = 1\n")
    plant(tmp_path, "ci/x.py", "x = 1\n")
    scans = (strays, second_risk_math, roi_tables, lane_crypto_imports)
    assert [s(tmp_path) for s in scans] == [[], [], [], []]
    plants = [
        ("user_data/strategies/zoo/Z.py", "x = 1\n", strays),
        ("lab/other.py", "class Z(IStrategy):\n    pass\n", strays),
        ("lab/a.py", "def deflated_sharpe(r): pass\n", second_risk_math),
        ("lab/b.py", "def ewma_vol(r): pass\n", second_risk_math),
        ("lab/c.py", "import math\nv = s * math.sqrt(365)\n", second_risk_math),
        ("user_data/strategies/system/R.py", "minimal_roi = {'0': 0.02}\n", roi_tables),
        ("user_data/strategies/system/config.json", '{"minimal_roi": {"60": 0.1}}', roi_tables),
        ("lab/futures/research/settings.toml", "[a]\nminimal_roi = { '0' = 0.5 }\n", roi_tables),
        ("lab/events/y.py", "from lab.crypto import confidence\n", lane_crypto_imports),
        ("lab/inputs/y.py", "import lab.crypto.pairs\n", lane_crypto_imports),
    ]
    for rel, text, scan in plants:
        plant(tmp_path, rel, text)
        assert scan(tmp_path), rel
        (tmp_path / rel).unlink()
    assert [s(tmp_path) for s in scans] == [[], [], [], []]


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
