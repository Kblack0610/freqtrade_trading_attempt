"""What the system plan retired must not return: the scoring jobs (P10), the Freqtrade bots (P9), the candles (P11) and their
tables (P13), the stock league and the old pages (P6) as files, imports, jobs, metrics, SQL or documented entry points, and the
shared code and settings only they called (P14) as definitions or references."""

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
CANDLES = ("archive", "backfill", "freqtrade_atomic", "listings", "pairs", "snapshot", "universe")
MODULES = SCORING + BOTS + CANDLES
PAGES = ("avenues", "book", "bot", "confidence", "desk", "guide", "history", "leagues", "live", "overview", "strategies",
         "strategy", "today", "trade", "walkforward")
FILES = ("lab/core/roster.py", "lab/exit_hold.py", "lab/crypto", "lab/families", "lab/stocks", "user_data",
         *(f"web/templates/{page}.html" for page in PAGES))
# Module -> the names it lost when their last caller went.
PRUNED = {
    "lab/core/consts.py": ("REPO_ROOT", "SHARD", "TRAIN_DAYS", "SOURCE", "KUCOIN"),
    "lab/core/db.py": ("close_shard",),
    "lab/core/decisions.py": ("check", "quote_checks"),
    "lab/core/readiness.py": ("CRYPTO", "CRYPTO_ROWS"),
    "lab/core/risk.py": ("IN_SAMPLE", "OUT_OF_SAMPLE", "confidence_grade", "contrarian", "fit_factor", "fit_normal",
                         "negative_skew", "position_turnover", "realistic_sharpe", "sharpe_confidence", "speed_limit_ok"),
    "lab/events/__init__.py": ("venues",),
    "lab/forecasts.py": ("acceleration", "combined", "ewmac_mix", "hold_forecast", "regime_mix", "skew_forecast",
                         "vol_multiplier"),
    "lab/metrics.py": ("HELD", "RECONCILE_COLS", "drift", "effective_trials", "hard_stop_share", "hold_excess",
                       "marked_returns", "monte_carlo", "order_costs", "projection", "reconcile", "regimes", "shrink"),
    "lab/stages/paper.py": ("entered", "failed_entry", "open_orders", "sizing", "tally"),
}
# gates.toml: a section that is gone whole (no keys named), or the keys a kept section lost.
SETTINGS: dict[str, tuple[str, ...]] = {
    "preregistered": (), "volatility": (), "mixtures": (), "diversity": (), "diagnostics": (), "promote": (),
    "risk": ("fit_in_sample", "fit_out_of_sample", "skew_floor", "confidence_high", "confidence_medium"),
    "confidence": ("ready_score", "window", "min_population", "vol_min_days", "max_open_loss", "fee_tolerance",
                   "entry_delay_candles", "parameter_nudge_fraction", "detail_timeframe", "detail_chunk_days",
                   "survivorship_venues", "survivorship_folds", "replay_after", "drift_bound", "live_return_bounds"),
    "book": ("horizon_months", "block_months", "vps_per_month", "cpa_once", "benchmark_years", "benchmark_fee", "trend_days",
             "tax_short", "tax_long", "tbill_yield", "kelly_fraction", "kelly_z", "kelly_basket"),
}
JOBS = {"analysis", "walkforward", "league", "ingest", "backfill", "snapshot-publish", "stocks"}
REFERENCE = re.compile(r"lab[/.]crypto[/.](?:" + "|".join(MODULES) + r")(?![\w])"
                       r"|lab[/.]core[/.]roster(?![\w])|lab[/.]crypto[/.]families\.toml|freqtrade-(?:league|ingest|api|backfill|candles-publish|lab-backup)(?![\w])"
                       r"|trader_(?:bot|ingest|candle|coverage)_|LEAGUE_ROSTER|lab[/.]stocks(?![\w])"
                       r"|\[(?:" + "|".join(s for s, keys in SETTINGS.items() if not keys) + r")\]"
                       r"|(?<![\w.])(?:" + "|".join(
                           rf"{Path(module).stem}\.(?:{'|'.join(names)})" for module, names in PRUNED.items()
                           if module != "lab/events/__init__.py") + r")(?![\w.])")


def defined(source: str) -> set[str]:
    """The names a module's top level defines."""
    names = set()
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            names |= {n.id for target in (node.targets if isinstance(node, ast.Assign) else [node.target]) for n in ast.walk(target) if isinstance(n, ast.Name)}
    return names


def pruned(root: Path) -> list[str]:
    bad = []
    for module, names in PRUNED.items():
        if (root / module).exists():
            bad.extend(f"{module}:{name}" for name in sorted(defined((root / module).read_text()) & set(names)))
    gates = root / "lab/core/gates.toml"
    config = tomllib.loads(gates.read_text()) if gates.exists() else {}
    for section, keys in SETTINGS.items():
        if section in config and not keys:
            bad.append(f"[{section}]")
        bad.extend(f"[{section}] {key}" for key in keys if key in config.get(section, {}))
    return bad

TABLES = (
    "bots", "bot_snapshots", "bot_trades", "reconcile", "drift", "runs", "strategies", "backtest_chunks", "backtest_trades",
    "walkforward", "walkforward_trades", "walkforward_daily", "strategy_daily", "strategy_diversification", "strategy_windows",
    "vol_forecasts", "vol_scores", "vol_verdict", "variation_daily", "mixtures", "mixture_daily", "pair_listings",
    "data_coverage", "regimes", "system_diagnostics", "correlations", "residual_clusters", "residual_venues", "overfit",
    "estimates", "bias_checks", "benchmarks", "book", "book_days", "book_edge", "book_stops",
)
SQL = re.compile(r"\b(?:FROM|JOIN|INTO|UPDATE|TABLE)\s+(?:public\.)?(?:" + "|".join(TABLES) + r")\b(?!\.)")


def retired(root: Path) -> list[str]:
    bad = pruned(root)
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
            bad.extend(f"{rel}: {sql}" for sql in SQL.findall(text))
            for node in ast.walk(ast.parse(text)):
                if isinstance(node, ast.ImportFrom) and node.module == "lab.crypto":
                    if any(alias.name in MODULES for alias in node.names):
                        bad.append(f"{rel}:{node.lineno}")
    return bad


def test_nothing_retired_is_back():
    assert retired(ROOT) == []


@pytest.mark.parametrize("name", MODULES)
def test_each_module_and_its_test_are_forbidden(tmp_path, name):
    for rel in (f"lab/crypto/{name}.py", f"lab/tests/test_{name}.py"):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
        assert rel in retired(tmp_path)
        path.unlink()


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
    "from lab.crypto import listings",
    "python -m lab.crypto.snapshot publish",
    "See lab/crypto/families.toml",
    "kubectl logs job/freqtrade-backfill-research-1",
    "the trader_candle_age_seconds series",
    "See lab/stocks/paper.py",
    "`[diversity]` in the gates",
    "(`metrics.drift`, per trade)",
    "from lab.stocks import gate",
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


@pytest.mark.parametrize("rel", FILES)
def test_each_retired_file_is_forbidden(tmp_path, rel):
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")
    assert retired(tmp_path) == [rel]


@pytest.mark.parametrize("module,name", [(m, n) for m, names in PRUNED.items() for n in names])
def test_each_pruned_name_is_forbidden_as_a_function_and_as_a_constant(tmp_path, module, name):
    path = tmp_path / module
    path.parent.mkdir(parents=True)
    for source in (f"def {name}():\n    pass\n", f"{name} = 1\n", f"{name}: int = 1\n"):
        path.write_text(source)
        assert retired(tmp_path) == [f"{module}:{name}"]
    path.write_text(f"def kept({name}=False):\n    return {name}\n")  # a parameter of that name is fine
    assert retired(tmp_path) == []


@pytest.mark.parametrize("section,key", [(s, k) for s, keys in SETTINGS.items() for k in keys or ("any",)])
def test_each_pruned_setting_is_forbidden(tmp_path, section, key):
    path = tmp_path / "lab/core/gates.toml"
    path.parent.mkdir(parents=True)
    path.write_text(f"[{section}]\n{key} = 1\n")
    assert retired(tmp_path)


def test_system_survivorship_stays_allowed(tmp_path):
    path = tmp_path / "lab/kept.py"
    path.parent.mkdir()
    path.write_text("from lab.system import survivorship\n")
    assert retired(tmp_path) == []


@pytest.mark.parametrize("table", TABLES)
def test_sql_on_a_retired_table_is_forbidden(tmp_path, table):
    path = tmp_path / "web/page.py"
    path.parent.mkdir()
    path.write_text(f'rows("SELECT 1 FROM {table} WHERE true")\n')
    assert retired(tmp_path) == [f"web/page.py: FROM {table}"]


def test_the_retired_tables_are_gone_and_trials_stay(conn):
    """A later migration that makes one of them again fails here."""
    live = {r[0] for r in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")}
    assert live & set(TABLES) == set()
    assert {"trials", "funding_rates", "pair_closes", "pair_windows", "instrument_prices"} <= live
