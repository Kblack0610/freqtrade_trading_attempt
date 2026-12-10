import gc
import json
import sys

import pytest
from freqtrade.configuration import Configuration

from lab.crypto import bot
from lab.core.grid import variant_of

from lab.core.roster import Row, roster_rows

SLOTS5 = variant_of({"max_open_trades": 5})[:8]


@pytest.fixture
def pod(tmp_path, monkeypatch):
    """A league pod's files and env; run(row) execs nothing and returns the effective config freqtrade would get."""
    monkeypatch.setattr(bot, "STATE", tmp_path / "state")
    monkeypatch.setattr(bot, "ROSTER", tmp_path / "roster.tsv")
    for k in ("FT_API_PASSWORD", "FT_API_JWT_SECRET", "FT_API_WS_TOKEN"):
        monkeypatch.setenv(k, "x" * 32)
    monkeypatch.setenv("LEAGUE_INDEX", "0")
    monkeypatch.setattr(sys, "argv", ["bot"])
    seen = {}
    monkeypatch.setattr(bot.os, "execvp", lambda cmd, args: seen.update(args=args))

    def run(line: str) -> dict:
        (tmp_path / "roster.tsv").write_text(f"# name exchange strategy [cohort overlay]\n{line}\n")
        bot.main()
        args = seen["args"]
        return Configuration.from_files([args[i + 1] for i, a in enumerate(args) if a == "--config"])
    return run


def test_a_three_column_row_is_the_league_on_its_own_settings(tmp_path):
    (tmp_path / "r.tsv").write_text("# c\n\nk-s kraken S\nk-a kraken S aggressive " + SLOTS5 + "\nk-b kraken S league base\n")
    assert roster_rows(tmp_path / "r.tsv") == [Row("k-s", "kraken", "S", "league", ""),
                                                      Row("k-a", "kraken", "S", "aggressive", SLOTS5),
                                                      Row("k-b", "kraken", "S", "league", "")]


@pytest.mark.parametrize("line", ["k-s kraken", "k-s kraken S aggressive", "k-s kraken S ws=on",
                                  "k-s kraken S league base ws=of", "k-s kraken S league base ws=off extra",
                                  "k-s kraken S aggressive ws=off"])
def test_a_row_of_another_width_is_refused(tmp_path, line, capsys):
    (tmp_path / "r.tsv").write_text(line + "\n")
    with pytest.raises(SystemExit):
        roster_rows(tmp_path / "r.tsv")
    assert "want 'name exchange strategy [cohort overlay] [ws=off]'" in capsys.readouterr().err


def test_ws_off_preserves_roster_order_and_metadata(tmp_path):
    roster = tmp_path / "r.tsv"
    roster.write_text("# comment\n\nk-s kraken S ws=off\nk-a kraken S aggressive " + SLOTS5 +
                      " ws=off\nk-b kraken S league base ws=off\nk-c kraken S\n")
    assert roster_rows(roster) == [Row("k-s", "kraken", "S", ws_off=True),
                                        Row("k-a", "kraken", "S", "aggressive", SLOTS5, True),
                                        Row("k-b", "kraken", "S", ws_off=True),
                                        Row("k-c", "kraken", "S")]


@pytest.mark.parametrize("settings", ["", " league base"])
def test_ws_off_reaches_effective_config_without_changing_the_venue(pod, settings):
    line = "k-s kraken SampleStrategy" + settings
    original = json.loads((bot.USER_DATA / "exchanges" / "kraken.json").read_text())
    default = pod(line)
    assert default["exchange"].get("enable_ws") == original["exchange"].get("enable_ws")
    disabled = pod(line + " ws=off")
    assert disabled["exchange"]["enable_ws"] is False
    assert disabled["exchange"]["pair_whitelist"] == default["exchange"]["pair_whitelist"]
    assert disabled["max_open_trades"] == default["max_open_trades"]
    assert disabled["dry_run"] is True
    assert disabled["api_server"]["ws_token"] == default["api_server"]["ws_token"]
    assert json.loads((bot.USER_DATA / "exchanges" / "kraken.json").read_text()) == original


def test_a_row_naming_an_overlay_is_refused(pod, capsys):
    with pytest.raises(SystemExit):
        pod(f"k-a kraken SampleStrategy aggressive {SLOTS5}")
    assert "overlays retired" in capsys.readouterr().err


@pytest.mark.parametrize("params", [{"dry_run": False}, {"exchange": {"key": "k"}}])
def test_a_config_that_could_trade_real_money_is_refused(tmp_path, params, capsys):
    over = tmp_path / "over.json"
    over.write_text(json.dumps(params))
    with pytest.raises(SystemExit):
        bot.guard([bot.USER_DATA / "config.base.json", bot.USER_DATA / "exchanges" / "kraken.json", over])
    assert "refusing to start" in capsys.readouterr().err


def test_an_exit_that_never_fills_is_bounded():
    # tr-395: unlimited exit re-placement left trades with hundreds of canceled orders.
    cfg = json.loads((bot.USER_DATA / "config.base.json").read_text())
    assert 0 < cfg["unfilledtimeout"]["exit_timeout_count"] <= 5


def test_the_bot_runs_freqtrade_with_pythons_old_generation_gc_thresholds(pod, monkeypatch):
    # tr-508: freqtrade's gc.set_threshold(50000, 500, 1000) starves Python 3.14's incremental GC, so every API read of
    # trades and orders stayed resident and league bots grew into their 768Mi limit.
    import freqtrade.main as ft
    from lab.crypto import bot

    started, fixture_exec = [], bot.os.execvp
    monkeypatch.setattr(bot.os, "execvp", lambda cmd, args: (started.append(args), fixture_exec(cmd, args)))
    pod("k-s kraken SampleStrategy")
    assert started[0][:4] == [sys.executable, "-m", "lab.crypto.bot", "trade"]

    seen = []
    monkeypatch.setattr(ft, "main", lambda argv: (ft.gc_set_threshold(), seen.append((argv, gc.get_threshold()))))
    monkeypatch.setattr(sys, "argv", ["bot", "trade", "--dry-run"])
    before = gc.get_threshold()
    try:
        bot.main()
    finally:
        gc.set_threshold(*before)
    assert seen == [(["trade", "--dry-run"], (50_000, *bot.OLD))]
    assert bot.OLD[0] < 500


def trades_db(path, *strategies):
    import sqlite3
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as c:
        c.execute("CREATE TABLE trades (id INTEGER PRIMARY KEY, strategy TEXT, is_open INTEGER)")
        c.executemany("INSERT INTO trades (strategy, is_open) VALUES (?, 1)", [(s,) for s in strategies])
    c.close()


def test_a_row_that_changes_strategy_starts_with_no_trades(pod, tmp_path, capsys):
    # tr-603: rows 1 to 3 swap SampleStrategy for SystemD on the same PVC; the ingest files every trade the bot reports
    # under the row's name, so the old db would credit SampleStrategy's history to the system.
    db = tmp_path / "state" / "tradesv3.sqlite"
    trades_db(db, "SampleStrategy", "SampleStrategy")
    pod("k-sys kraken SystemD")
    assert not db.exists()
    kept = list(db.parent.glob("tradesv3.sqlite.SampleStrategy.*"))
    assert len(kept) == 1
    assert "moved aside, starting fresh" in capsys.readouterr().out


def test_a_row_on_its_own_strategy_keeps_its_trades(pod, tmp_path):
    db = tmp_path / "state" / "tradesv3.sqlite"
    trades_db(db, "SampleStrategy")
    pod("k-s kraken SampleStrategy")
    assert db.exists()
    assert not list(db.parent.glob("tradesv3.sqlite.*"))
