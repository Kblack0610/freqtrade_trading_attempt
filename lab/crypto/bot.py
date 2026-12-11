"""Run one dry-run league bot, then freqtrade inside it with Python's own old-generation GC thresholds.

`python -m lab.crypto.bot` (the `league` job) is one pod: a StatefulSet pod named <set>-<N> runs roster row N (blank lines
and # comments skipped). A row is `name exchange strategy [cohort overlay] [ws=off]`: the cohort is the league it reports
in (the site and the exporter group by it). Overlays retired with the variants sweep (tr-606), so a row's overlay must be
`base`. The optional trailing `ws=off` disables exchange market-data WebSockets for that bot.
Before handing over to freqtrade it refuses anything that could trade real money:
the effective config (files plus FREQTRADE__ env overrides) must be dry run, spot, and carry
no exchange key or secret, and no FREQTRADE__ env var may be set at all.

`python -m lab.crypto.bot trade ...` is freqtrade itself, which the pod and lab/crypto/live.py exec. freqtrade's main()
sets gc.set_threshold(50_000, 500, 1000), tuned for the generational GC. Python 3.14's incremental GC reads threshold 1 as
how slowly to scan the old generation, so at 500 the cycles every API read of trades and orders leaves behind are never
collected: a league bot grew about 5 MiB per /balance call into its 768Mi limit (tr-508). This keeps freqtrade's young
threshold and puts back Python's default for the rest. lab/tests/test_league.py checks it.
"""

import datetime as dt
import gc
import json
import os
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from lab.core import config as core_config
from lab.core.consts import API_PORT, ROSTER, USER_DATA
from lab.core.roster import roster_rows

STATE = Path(os.environ.get("LEAGUE_STATE", "/freqtrade/state"))


def die(msg: str, tool: str = "league") -> None:
    """Stops the entrypoint with exit 2, `msg` on stderr under the tool's name (live.py passes its own)."""
    print(f"{tool}: {msg}", file=sys.stderr)
    sys.exit(2)


def ordinal() -> int:
    if "LEAGUE_INDEX" in os.environ:
        return int(os.environ["LEAGUE_INDEX"])
    m = re.search(r"-(\d+)$", os.environ.get("HOSTNAME", ""))
    if not m:
        die("no LEAGUE_INDEX and HOSTNAME has no -<ordinal> suffix")
    return int(m.group(1))


def guard(configs: list[Path]) -> None:
    """Refuse to start unless the effective config is spot dry run with no exchange credentials."""
    env_overrides = sorted(k for k in os.environ if k.startswith("FREQTRADE__"))
    if env_overrides:
        die(f"FREQTRADE__ env overrides are not allowed in the league: {env_overrides}")

    from freqtrade.configuration import Configuration

    cfg = Configuration.from_files([str(p) for p in configs])
    ex = cfg.get("exchange", {})
    problems = []
    if cfg.get("dry_run") is not True:
        problems.append("dry_run is not true")
    if cfg.get("trading_mode", "spot") != "spot":
        problems.append(f"trading_mode is {cfg.get('trading_mode')!r}, want spot")
    for field in ("key", "secret", "password", "uid", "private_key", "walletAddress"):
        if ex.get(field):
            problems.append(f"exchange.{field} is set")
    if problems:
        # A config that could trade money is a live start, and lab/money/guard.py is the one door for those, so its reasons
        # are named here too. The league reads neither readiness nor the bankroll, so those two are not asked. It
        # refuses whatever the guard says, even when the guard cannot be read: a live bot starts through lab/crypto/live.py.
        from lab.money import guard as door

        try:
            config = core_config.load_config()
            problems += door.refusals(ex.get("name"), cfg.get("stake_amount"), cfg.get("max_open_trades"),
                                      config["live"], door.stage_of(config["live"], config["book"]), True, None)
        except Exception as e:
            problems.append(f"the guard could not read {core_config.CONFIG}: {e!r}")
        die("refusing to start: " + "; ".join(problems))


def fresh_db(db: Path, strategy: str) -> None:
    """Move aside a trade db that another strategy wrote, so a roster row that changes strategy starts with no trades.

    The ingest files every trade a bot reports under its row's name, so a kept db would credit the old strategy's
    history and open trades to the new one. The old file stays on the PVC, renamed; its trades are already in Postgres
    under the old row's name."""
    if not db.is_file():
        return
    with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as c:
        try:
            others = sorted({s for (s,) in c.execute("SELECT DISTINCT strategy FROM trades")} - {strategy})
        except sqlite3.OperationalError:  # freqtrade has not created its tables yet
            return
    if not others:
        return
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for f in (db, db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm")):
        if f.is_file():
            f.rename(f.with_name(f"{f.name}.{'+'.join(others)}.{stamp}"))
    print(f"league: {db.name} held {', '.join(others)} trades, not {strategy}: moved aside, starting fresh", flush=True)


def pod() -> None:
    rows = roster_rows(ROSTER)
    i = ordinal()
    if i >= len(rows):
        die(f"pod ordinal {i} has no roster row ({len(rows)} rows): set replicas to the row count")
    name, exchange, strategy, cohort, overlay, ws_off = rows[i]

    if overlay:
        die(f"roster row {i} ({name}) names overlay {overlay!r}: overlays retired with the variants sweep (tr-606), use base")
    exchange_cfg = USER_DATA / "exchanges" / f"{exchange}.json"
    if not exchange_cfg.is_file():
        die(f"roster row {i} ({name}) names exchange {exchange!r} but {exchange_cfg} does not exist")

    secrets = {k: os.environ.get(k, "") for k in ("FT_API_PASSWORD", "FT_API_JWT_SECRET", "FT_API_WS_TOKEN")}
    missing = [k for k, v in secrets.items() if not v]
    if missing:
        die(f"missing API secrets: {missing}")

    STATE.mkdir(parents=True, exist_ok=True)
    api_cfg = STATE / "api.json"
    runtime_config = {
        "bot_name": name,
        "api_server": api_server(username=os.environ.get("FT_API_USERNAME", "freqtrader"), password=secrets["FT_API_PASSWORD"],
                                 jwt_secret_key=secrets["FT_API_JWT_SECRET"], ws_token=secrets["FT_API_WS_TOKEN"]),
    }
    if ws_off:
        runtime_config["exchange"] = {"enable_ws": False}
    api_cfg.write_text(json.dumps(runtime_config, indent=2))
    api_cfg.chmod(0o600)

    configs = [USER_DATA / "config.base.json", exchange_cfg, *strategy_configs(USER_DATA, strategy)]
    configs.append(api_cfg)
    guard(configs)
    fresh_db(trade_db(STATE), strategy)

    print(f"league: row {i} -> {name}: {strategy} on {exchange}, cohort {cohort} (dry run)",
          flush=True)
    args = command(USER_DATA, strategy, STATE, configs)
    os.execvp(args[0], args)

YOUNG = 50_000
OLD = gc.get_threshold()[1:]


def set_threshold() -> None:
    gc.set_threshold(YOUNG, *OLD)


def strategy_configs(user_data, strategy: str) -> list[Path]:
    """The config.json a strategy's family folder holds (the system's: its slots and paper wallet), layered over the base
    and venue files by the bots, the nightly analysis and the walk forward; none for any other strategy."""
    return [p.parent / "config.json" for p in sorted(Path(user_data).glob(f"strategies/*/{strategy}.py"))
            if (p.parent / "config.json").is_file()]


def api_server(**auth: str) -> dict:
    """Freqtrade's REST API block for a bot pod (the exporter and the site read it), with its credentials."""
    return {"enabled": True, "listen_ip_address": "0.0.0.0", "listen_port": API_PORT, "verbosity": "error",
            "enable_openapi": False, "CORS_origins": [], **auth}


def trade_db(state) -> Path:
    """The bot's sqlite trade history, on its own PVC."""
    return Path(state) / "tradesv3.sqlite"


def command(user_data, strategy: str, state, configs) -> list[str]:
    """The `freqtrade trade` command the pod and live.py exec, run through this module."""
    args = [sys.executable, "-m", "lab.crypto.bot", "trade", "--userdir", str(user_data), "--recursive-strategy-search",
            "--strategy", strategy, "--db-url", f"sqlite:///{trade_db(state)}"]
    for c in configs:
        args += ["--config", str(c)]
    return args


def run_freqtrade() -> None:
    import freqtrade.main as ft

    if not callable(getattr(ft, "gc_set_threshold", None)):
        sys.exit("bot: freqtrade.main no longer calls gc_set_threshold; recheck tr-508 before starting")
    ft.gc_set_threshold = set_threshold
    ft.main(sys.argv[1:])


def main() -> None:
    """No arguments: run this pod's roster row. Any arguments: they are freqtrade's own (`trade ...`)."""
    run_freqtrade() if sys.argv[1:] else pod()


if __name__ == "__main__":
    main()
