# freqtrade_trading_attempt

Research and paper trading across ETFs, crypto and event contracts. The systematic engine stores daily forecasts, positions, fills, backtest results and gate verdicts. The remaining Freqtrade bots run dry; real money waits on a written bar ([The real-money bar](docs/pipeline.md#the-real-money-bar)).

The league runs on home-k3s. Its deploy (roster, StatefulSet, CronJobs, secrets) lives in home-config at `apps/freqtrade/`. Every pod runs one image, `git.kblab.me/kblack0610/trader`: the `freqtradeorg/freqtrade:2026.10` release, pinned by digest in the `Dockerfile`, plus psycopg plus this repo at `/repo`. Forgejo Actions builds it on each push to master (tags `sha-<7>` and `latest`), and home-config pins its name and digest, so a change here goes live only when home-config bumps the digest.

Results go to the `trader` database on its own Postgres, home-config's StatefulSet `trader-postgres` (namespace `freqtrade`), which the `trader-postgres-backup` CronJob dumps to the NAS daily at 03:20 UTC. The site in `web/` shows them, behind a Forgejo sign-in; home-config deploys it.

## Documentation

[Overview](docs/overview.md) describes features and status. [Architecture](docs/architecture.md) maps code and storage boundaries. [Contributor standards](docs/standards.md) defines the check scope; [deployment](docs/operations/deploy.md) describes the home-k3s delivery path. The [docs index](docs/README.md) links the subject references.

## Layout

`lab` and `web` are packages imported from the repo root: `from lab import metrics`, `from lab.core import db`, `from lab.market import entry_fee`. The image sets `PYTHONPATH=/repo`; a job runs by name, `python -m lab run <job>`, from the registry `lab/jobs.toml` (`python -m lab list` prints the names; an unknown name exits 2). Each step is a `python -m <module>` process, every step runs (a `stop_on_failure` job stops at its first failure), the exit code is the first nonzero one, and the last step execs in place of the runner when every step before it passed, so a one-step job stays PID 1 and gets the pod's SIGTERM. Home-config CronJobs name jobs and never module paths, so moving a module edits `jobs.toml` only (`lab/tests/test_jobs.py` checks every step resolves).

`lab/` is one core and one adapter per market. The core never imports a market package (`lab/tests/test_layout.py`).

The root, which `test_layout.py` checks entry by entry (a top-level path or a `lab/` package missing here fails it):

```
freqtrade_trading_attempt/
  README.md CLAUDE.md CHANGELOG.md Dockerfile pyproject.toml package.json
  ci/                     bump_home_config.py lock_requirements.sh ruff.sh
  config/                 ci/ci-budgets.json, the cut workflow's budget the release-cut lane reads
  docs/                   the ledger (systematic-trading.md), architecture.md, pipeline.md and the lane docs
  lab/
    core/                 what every market shares, and risk.py, the one volatility, deflated Sharpe and sizing module
    crypto/               remaining Freqtrade adapter: candles, bots and ingest
    families/             the generator: the `system` kind only
    events/ sports/ futures/    one adapter per other market
    money/ inputs/ stages/              the live guard and broker, exogenous feeds, one driver per stage
    migrations/ tests/
  user_data/
    strategies/           system/ (SystemD) and lookahead_bias/ (the controls)
    exchanges/
  web/                    the site
```

| Package | What it holds |
|---|---|
| `lab/core/` | What every market shares: `db.py`, `util.py`, `decisions.py` (the decision record), `readiness.py` (the one gate table and writer), `grid.py`, and `api.py` with `budget.py`, the one paced HTTP client |
| `lab/system/` | The systematic engine, one book across ETFs and crypto: the registries `instruments.toml` and `rules.toml`, the book's settings `book.toml`, and the pure modules `instruments.py` (weights, cost and size filters), `rules.py` (forecasts, carry, calls) and `engine.py` (combine, size, portfolio, buffer: `rebalance`). No database or venue import (`lab/tests/test_system.py`). `sim.py` is the one daily step, pure over pandas: closes up to the day in, forecasts, positions, fills and the day's result out through `engine.rebalance`. Orders fill at the instrument's next stored close, never the close they read, and a day's result charges cost_bps, a swap's funding (okx, else kucoin, else `funding_assumed`) and a short ETF's `borrow`. Its edges, the only modules that touch a database or venue: `prices.py` writes `instrument_prices` (see Price data), `store.py` reads them and writes the four result tables, `run.py` is the paper pass (book `paper`, each stored day not yet run) and `backtest.py` the replay (book `backtest`, rewritten each run, nothing on or after `[lockbox] start` of `lab/core/gates.toml`, the rule set registered as one trial in `trials`). `survivorship.py` replays the same call over every binanceus USDT pair in `pair_windows`, from `pair_closes`, each traded as the registry trades a coin, into books `survivorship` (every pair listed at the time, delisted ones included) and `survivors` (pairs still trading), both cut at the lockbox; its gate passes when the closes cover `[confidence] survivorship_min_coverage` of the listed days and the `survivorship` book's daily mean interval low is above zero, with the survivors' mean beside it. The `system` job runs funding, prices, `run`, `backtest` and `survivorship` nightly. `gates.py` reads the stored books with the real-money bar's gates and writes one verdict (`python -m lab.system.gates [parity]`, readiness market `system`; see docs/pipeline.md, The real-money bar). Tests: `test_sim.py` (look-ahead, fills, funding, borrow), `test_system_run.py` (paper days replay to the same targets, the lockbox), `test_system_survivorship.py` (the copy, the two books, the gate) |
| `lab/market.py` | The contract every market adapter implements, with the cost and fill models |
| `lab/stages/` | One driver per stage, each over any adapter: `recorder.py` (record), `paper.py` (the one paper pass), `live.py` (the one live door), `drill.py` (an order path proven on mock funds, and the `balance` and `drill` command line every `lab/events/*_trade.py` shares) |
| `lab/money/` | The live guard, broker and wallet reads, the league scorecard (`leagues.py`) and the loss watcher |
| `lab/inputs/` | Exogenous feeds any market's family can read: the registry (`__init__.py`, `inputs.toml`), NWS, and calls and call rules |
| `lab/crypto/` | Remaining Freqtrade adapter: league, backfill, listings, snapshot publication and ingest |
| `lab/events/` | Event contracts: Kalshi, Polymarket, PredictIt, Manifold, their backtester, families, history, links and paper adapter (`markets.toml`) |
| `lab/sports/` | Sportsbook odds, read-only: The Odds API (`odds.py`) |
| `lab/futures/` | Perpetual funding and open interest (`funding.py`) |
| `lab/` root | The job runner (`__main__.py`, `jobs.toml`), migrations, the healthcheck, and the strategy library: `metrics.py`, `forecasts.py`, `exit_hold.py` and the family generator `families/`. Strategies import these by path and generated strategies stamp their paths and hashes into their own text, which feeds every stored backtest and fold key, so moving one reruns every stored result of the strategies that use it |

Each file:

| Path | What it is |
|---|---|
| `user_data/strategies/` | Strategies, found with `--recursive-strategy-search`: `system/` (SystemD, the one system) and `lookahead_bias/` (the bias controls). The zoo that stood beside them retired in tr-575; its trials stay in the register |
| `lab/families/` | The family generator: writes `system/SystemD.py` and its `config.json` from `system/family.toml` |
| `user_data/config.base.json` | Shared config: dry run, 1000 USD wallet, spot, static pair list |
| `user_data/exchanges/<name>.json` | Per-exchange overlay: name, pair whitelist, pricing quirks; no keys |
| `lab/healthcheck.py` | The image's Docker `HEALTHCHECK`: healthy when the bot API (:8080) or the site (:8000) answers; k8s ignores it and uses home-config's probes |
| `lab/crypto/bot.py` | Bot entrypoint: picks its roster row from the pod ordinal, refuses anything but key-less spot dry run and a non-base overlay (retired, tr-606), writes the API config, execs `freqtrade trade` through a GC-threshold wrapper (see Cohorts) |
| `lab/crypto/pairs.py`, `lab/crypto/universe.py` | By hand: a research venue's whitelist, its most traded pairs with history since 2022 and a volume floor then and now; `user_data/universe.json` records where each list came from as price-list provenance |
| `lab/futures/funding.py` | Daily, in the funding job: funding rates and open interest for the swaps of `lab/system/instruments.toml` into `funding_rates` and `open_interest` (see Price data) |
| `lab/market.py` | The one market contract every market implements: the `Venue`, `History` and `Orders` interfaces and their records, the cost model (per-venue event-contract fees, and `cost_bps` for a call on a stock) and the fill model (depth-limited taker fills, settlement at resolution) that the backtest and paper stages share. Adapters: `lab/events/` for event contracts, `lab/sports/odds.py` for sportsbooks |
| `lab/events/`, `lab/events/markets.toml` | Event contracts, kept out of the Freqtrade runtime: read-only `lab/market.py` adapters for Kalshi, Polymarket US and global, PredictIt and Manifold (sportsbook odds are `lab/sports/odds.py`), the cross-venue linker (`links.py`: rules, LLM proposals, confirmation by resolution), the recorder (`lab/stages/recorder.py`), a 5-min job writing change-only quotes to MinIO parquet and market metadata to Postgres, its nightly compaction (`compact.py`: one object per venue and day), the history backfill (`history.py`: settled markets, price bars and Kalshi trades from before the recorder started), the backtester (`backtest.py`, with `lab/market.py` depth-limited taker fills, per-venue fees and settlement at resolution, scored through `metrics.py` and `confidence.py`), and the strategy families (`families.py`: favourite-longshot, base-rate calibration, cross-venue gaps, and a forward-only LLM forecaster), the paper league (`paper.py`: each variant the readiness gate passed trades paper money against the recorder's live books, watched by `lab/money/watcher.py`) and the order drills on the Kalshi demo exchange (`kalshi_trade.py`, demo hosts only) and on Manifold play money (`manifold_trade.py`); see `docs/markets.md`, Recorder, History, Backtest, Families, Paper league and Demo orders |
| `lab/stages/paper.py` | The one paper pass (`stages/paper.py`: open and retire accounts, exits, entries, mark, decisions, one ledger) and its adapter, `lab/events/paper.py` |
| `lab/money/broker.py`, `lab/money/broker.toml` | Broker accounts into `broker_balances`: the Alpaca paper balance and an order drill, and read-only reads of Robinhood Crypto, Fidelity through SnapTrade, and Kraken (see [platforms.md](docs/platforms.md#brokers-without-a-full-api)) |
| `lab/crypto/backfill.py` | Hourly job: price history for every exchange x pair x timeframe into `data/<exchange>/` on the lab PVC, and what it holds into `data_coverage` (see Price data) |
| `lab/crypto/listings.py` | Runs after the backfill: binanceus USDT pairs (TRADING and BREAK in `api/v3/exchangeInfo`) with each pair's window from its first and last 1h kline into `pair_windows`, the months each was listed into `pair_listings`, and every listed pair's candles into `data/binanceus/` and `data_coverage`: a delisted pair's whole window, a live one's from `UNIVERSE_FROM` at `UNIVERSE_TIMEFRAMES` (1d over its whole window), tail only once on disk, starting no series after `UNIVERSE_BUDGET_S`; then every pair's finished daily closes into `pair_closes`, rewriting only a pair whose days changed |
| `lab/core/grid.py` | The one grid expander the event-contract families share |
| `lab/crypto/snapshot.py` | `publish`: the lab PVC's candle files to MinIO, content-addressed, with a manifest; `fetch`: the latest manifest's files to a pod's disk (for a named exchange, only its whitelist and informative series), for callers that need a local copy |
| `lab/metrics.py` | Pure functions behind the derived tables: daily returns, Sharpe, Sortino, drawdown, block-bootstrap intervals, deflated Sharpe with effective trials, overfit probability (CSCV), trades still needed, Monte Carlo, BTC regimes (`regimes()`, the one labeler: trend up, down or flat, volatility terciles of the volatility seen so far, so a day's label never changes) |
| `lab/core/config.py`, `lab/core/gates.toml`, `lab/core/taxonomy.py`, `lab/core/roster.py` | Shared by every lane: `load_config` and `gate` over the shared thresholds (`[confidence]`, `[lockbox]`, `[risk]`, `[book]`, `[bankroll]`, `[live]`, `[watcher]`, `[diagnostics]` and retained research settings), the signal taxonomy, and the roster rows (`Fetch` and `http_fetch`, the bot API client, are in `lab/core/api.py`). |
| `lab/crypto/families.toml` | By hand: each strategy class's method family (trend, mean-reversion, momentum and the rest) and data inputs |
| `lab/inputs/call_rules.py`, `lab/inputs/call_rules.toml` | Event-to-call rules: every 15 minutes, tagged feed-ingest items a rule matches become `who=rule` calls, each rule a registered trial (see Calls) |
| `lab/inputs/calls.py`, `lab/inputs/calls.toml` | Every trade idea before its outcome: `add` records a call (who, thesis, ticker, direction, entry close, horizons, benchmark), and `score` scores settled horizons from Alpaca daily closes in the `call-rules` job (see Calls) |
| `lab/money/guard.py`, `lab/stages/live.py` | The one live door: `guard.refusals` (`GUARD_LIFTED`, stage caps, venue list, ready, the bankroll kill switch) is what every real-money start runs, whatever the engine. `stages/live.py` places through it for any `Orders` adapter, and `lab/crypto/bot.py` names its reasons when it refuses a config. See `docs/live.md` |
| `lab/crypto/live.py` | Live Freqtrade bot entry point: always refuses, nothing deploys it. Its config checks sit on `lab/money/guard.py`. See `docs/live.md` and the operator rules in `docs/operating-rules.md` |
| `lab/crypto/ingest.py` | Job run every 5 minutes: every bot's trades (closed and open) and a snapshot (profit, balance, dry-run flag, each open pair's newest candle time) into Postgres |
| `lab/money/watcher.py` | Daily loss watch: each bot's marked-to-market equity every 60 s into `watch`, and the kill drill. See Watcher |
| `lab/migrate.py`, `lab/migrations/` | Schema: numbered SQL files applied once each, in order, under an advisory lock; runs as the init container of every job |
| `lab/core/db.py` | The one Postgres connection: `DATABASE_URL`; `Reconnecting`, a connection that outlives a Postgres restart or a dropped connection, and `atomically()`, which reruns a whole write transaction on a fresh one |
| `lab/core/util.py` | `utc()`, any timestamp (epoch ms, ISO string, datetime) as UTC, and `finite()`, NaN and infinity as null before Postgres or jsonb |
| `lab/core/consts.py` | Constants two or more lab modules share: `UTC`, `EASTERN`, `REPO_ENV` (the `REPO` variable or `/repo`) and `REPO_ROOT` (this checkout), `RESULTS`, `USER_DATA`, `ROSTER`, `API_PORT`, `SHARD`, `TRAIN_DAYS`, `BASE`, `QUOTE`, `SOURCE`, `CCXT_ID`; a module imports a name instead of re-declaring it (stdlib only) |
| `web/` | The site (`/accounts` lists every venue in `web/venues.toml` as connected or with the step that connects it): FastAPI and Jinja, read-only, Forgejo sign-in (`web/auth.py`), site and exporter SQL (`web/queries.py`), server-drawn SVG charts (`web/charts.py`), htmx (`web/static/htmx.min.js`, 2.0.4) for the one polled table; the shell (tokens, fonts, grouped sidebar, phone menu) is the dotfiles web-kit, pinned in `web/kit.lock` and fetched into `web/static/kit/` by the dotfiles `fetch-kit.py` (the Dockerfile runs it; local dev: `python ~/.dotfiles/.local/src/web-kit/fetch-kit.py web/kit.lock web/static/kit` once), tabs grouped Now, Evidence and Pipeline in `web/nav.py`; pages Leagues (`/leagues?day=`: the scorecards, and a daily contest table ranking every account by that UTC day's closed P&L with long and short fills and P&L, read from `web/history.py`; the `fills` view's `side` is NULL for event contracts, which have no split), Today (`/today?day=`), History (`/history?from=&to=&by=` with repeatable `source`, `venue`, `family`, `account` filters: the paper ledger over any UTC range, grouped by day, week, month or category, totals beside the previous period; `web/history.py` is the one definition both read), Overview, Live (every bot's open positions, re-fetched every 30s), bot detail, Strategies, strategy detail, Walk-forward, Calendar (`/calendar?exchange=&month=YYYY-MM`: a Monday-first UTC month grid of signed daily system returns, with climate, EWMAC variation returns from `variation_daily` and compounded month-to-date return in each day's expandable detail; missing and future days are labelled), Confidence, Book, Markets (`/markets`, `/links`, `/markets/book`), Accounts (every broker balance, watch-only wallet and the watcher kill-switch state, read only), Guide, Data, Runs; `/guide` is the reading order (see The site) |
| `lab/tests/` | pytest; the DB tests need `DATABASE_URL` pointing at a throwaway database |
| `Dockerfile`, `lab/requirements.txt`, `lab/requirements.lock` | The `trader` image. `requirements.txt` names the top-level pins; the image installs only `requirements.lock`, every added package by hash |
| `ci/lock_requirements.sh` | Rewrites `lab/requirements.lock` against the base image; run it after editing `lab/requirements.txt` or bumping the base digest (needs docker and uv) |
| `.forgejo/workflows/image.yml` | CI: build, migrate twice, tests, every strategy loads; on master also push to the Forgejo registry and open and merge the home-config digest-bump PR. See CI |
| `ci/bump_home_config.py` | Opens and merges the home-config digest-bump PR after each master build (the deploy). See CI |
| `docs/README.md` | Index of the pages in `docs/` |

## The no-real-money guard

`lab/crypto/bot.py` exits 2 before freqtrade starts if any `FREQTRADE__` env var is set, if the merged config is not `dry_run: true`, if it is not spot, or if the exchange block carries a key, secret, password, uid, private key or wallet address. Public market data needs no keys, so the exchange files keep them empty. `lab/crypto/ingest.py` exits 1 if any bot's `show_config` says it is not dry run. `lab/crypto/live.py` is the entry point a live Freqtrade bot would use and `lab/stages/live.py` the one an order client would; both refuse while `lab/money/guard.py` is on, and nothing deploys either (`docs/live.md`). `lab/tests/test_money.py` proves these refusals, that paper money adds up, and that each outbound client sends only where its money-map row allows.

## Cohorts

A roster row is `name exchange strategy [cohort overlay] [ws=off]`. The cohort is the league the bot reports in; the overlay must be `base` (the strategy's own settings): overlays retired with the variants sweep (tr-606) and `lab/crypto/bot.py` refuses a row that names another. A 3-column row is cohort `league`, overlay `base`. Ingest copies both columns to `bots` on every run, the overview shows one row per cohort, and `trader_bot_profit_pct` carries a `cohort` label. A person edits the roster; nothing picks rows or opens roster PRs. Cost per bot, why one venue and why not many strategies per bot: [strategy-coverage.md](docs/strategy-coverage.md).

Append `ws=off` to either row form to set `exchange.enable_ws=false` for that bot, for example `k-s kraken SampleStrategy ws=off` or `k-a kraken SampleStrategy league base ws=off`. Omitting it preserves the venue's WebSocket setting. This affects exchange market data; API WebSocket authentication stays configured. The override is written to the bot's final runtime config, so venue files and other bots keep their settings.

The event-contract league (`lab/events/paper.py`) is not a cohort: it is one paper account per variant of each family in `lab/events/markets.toml` [paper], with no roster rows, and it is scored on `/leagues` with the crypto league's bots in the same columns (`lab/money/leagues.py`). The overview's Event-contract league card counts it on its own, never added to the crypto bots' profit. It fills only while `python -m lab.events.paper` runs after each recorder sweep (the CronJob is in home-config `apps/freqtrade/`).

## Run locally

Build the image once: `docker build -t trader .` The commands below use it; mount `-v "$PWD:/repo"` to run uncommitted code.

One bot (roster row 0), API on localhost:8080:

```sh
printf 'kraken-sample kraken SampleStrategy\n' > /tmp/roster.tsv
docker run --rm -p 8080:8080 -v "$PWD:/repo" -v /tmp/roster.tsv:/etc/freqtrade-league/roster.tsv \
  -e LEAGUE_INDEX=0 -e FT_API_PASSWORD=change-me \
  -e FT_API_JWT_SECRET="$(openssl rand -hex 32)" -e FT_API_WS_TOKEN="$(openssl rand -hex 16)" \
  --entrypoint python trader -m lab run league
```

Migrations and tests against a throwaway Postgres:

```sh
docker network create trader-test
docker run -d --rm --name trader-pg --network trader-test -e POSTGRES_PASSWORD=test -e POSTGRES_DB=trader postgres:17
export DATABASE_URL=postgresql://postgres:test@trader-pg/trader
docker run --rm --network trader-test -e DATABASE_URL -v "$PWD:/repo" --entrypoint bash trader \
  -c 'python lab/migrate.py && python lab/migrate.py | grep -q "0 new" && python -m pytest -q -p no:cacheprovider lab/tests'
docker rm -f trader-pg && docker network rm trader-test
```

Analysis knobs (env): `ANALYZE_EXCHANGES` (`binanceus coinbase`), `ANALYZE_STRATEGIES` (empty means all), `ANALYZE_WORKERS` (at most 6 backtests at once), `ANALYZE_MEMORY_GB` (10: the estimated memory of the tasks in flight together; keep it 2 GB under the pod limit), `BIAS_EXCHANGE` (`binanceus`), `LOOKAHEAD_DAYS` (120), `RECURSIVE_DAYS` (30), `REGIME_EXCHANGE` (`coinbase`, the longest BTC history), `CHUNK_TIMEOUT` (3600 s), `ANALYZE_BUDGET_S` (0: no limit; seconds from the Job's first shard start after which no backtest, bias check or drift backtest starts, so the run still derives and records with `chunks_left`; keep it under the job's deadline by `CHUNK_TIMEOUT` plus the derive and post steps).

Backfill knobs (env): `BACKFILL_EXCHANGES` (`binanceus coinbase kraken`), `TIMEFRAMES` (`1m 5m 15m 30m 1h 4h 1d`, each capped at what the exchange offers), `FORWARD_EXCHANGES` (`kraken`), `PREPEND_FROM` (`20150101`), `PREPEND_FLOORS` (`1m=20240101`: space-separated `<timeframe>=<date>` pairs, the oldest candle a timeframe is prepended to), `HALT_DAYS` (`7`: a run of flat, zero-volume candles at least this long is a suspended market the exchange padded, and is dropped), `LAB_RESULTS` (`/lab`). For a quick local run, add `-e TIMEFRAMES='4h 1d' -v "$HOME/.cache/trader-lab:/lab"` to the test container and run `python lab/crypto/backfill.py`.

The listings summary splits work deferred by `UNIVERSE_BUDGET_S` into `first-fill left` (files that have not reached the requested start) and `tail left` (files that reach the start but need newer candles). `0 first-fill left` with a positive `tail left` means the initial fill is done for the deferred series; tail refreshes remain for the next run. Check `ok` for fetch failures separately.

## CI

`.forgejo/workflows/image.yml` runs on Forgejo's runners (git.kblab.me) on every pull request and on each push to master: the jobs that use docker (`build`, `test`, `publish`) on the `build` label, which has the dind socket, the rest on `docker`. `secrets` runs gitleaks v8.28.0 as a pinned binary over the commits the PR or push adds and fails on any finding. It does not scan all history: one full scan on 2026-11-06 found 801 hits in 94 commits, all freqtrade API JWTs in logs committed in 2023-2025 and an old `jwt_secret_key` and `ws_token` in old config files, none of them still in HEAD. To repeat that scan:

```sh
docker run --rm -v "$PWD:/repo:ro" zricethezav/gitleaks:v8.28.0 git /repo --redact --no-banner
```

`quality` sets up uv and runs `npm run typecheck` and `npm run lint`, the same commands a local run uses: each first syncs `.venv-checks` (gitignored, Python 3.12) from the hash-pinned `lab/requirements-dev.lock` (generated from `lab/requirements-dev.txt` by `ci/lock_requirements.sh`) with `uv pip sync --require-hashes`. [package.json](package.json) is a private command manifest with no Node dependencies; Python remains the runtime. [pyproject.toml](pyproject.toml) owns the initial mypy module scope and Ruff rule selection; [standards](docs/standards.md) explains their limits. The image test job reads `scripts.test` from the same manifest and executes it inside the Python image, after migrations.

`copies` runs only on a pull request. It runs jscpd 5.4.3 (pinned by sha256) with [.jscpd.json](.jscpd.json) over the PR's merge base and over the PR, and fails on any clone that only the PR has, so copies that already exist pass. If a copy has to stay, put it between `# jscpd:ignore-start` and `# jscpd:ignore-end`. Branch protection on Forgejo master requires `secrets`, `quality`, `copies`, and the four `test` shards.

Static checks need only uv and npm on the machine; no Python package has to be installed first:

```sh
npm run typecheck
npm run lint
```

`npm test` runs pytest using the active Python environment. The Docker commands under [Run locally](#run-locally) supply the runtime dependencies and disposable database for the full suite. An unset `DATABASE_URL` skips database tests.

`secrets` and the migrate-and-test step each stop after 10 minutes (`timeout-minutes`), so a hung test fails the run instead of holding a runner for six hours. `test` is 4 parallel shards (`TEST_SHARD` and `TEST_SHARDS` in `lab/tests/conftest.py` keep every 4th collected test; the suite took 395 to 596s as one job against its 10-minute guard). `build` builds the image once per run and pushes it as `ci-<sha>`, fetching the web-kit from Forgejo's dotfiles mirror (raw.githubusercontent.com served wrong bytes inside the runners' BuildKit); each shard pulls it, runs the migrations twice and its tests against its own Postgres 17 service; the second run must report `0 new`, which proves a migration applies once and a rerun is a no-op:

```sh
python lab/migrate.py && python lab/migrate.py | grep -q "0 new" && python -m pytest -q -p no:cacheprovider lab/tests
```

It then lists the strategies and fails on a load error or a duplicate name:

```sh
freqtrade list-strategies --recursive-strategy-search \
  --userdir /repo/user_data -c /repo/user_data/config.base.json -c /repo/user_data/exchanges/binanceus.json \
  | tee strategies.txt
! grep -E 'LOAD FAILED|DUPLICATE' strategies.txt
```

`publish` runs only on a push to master, after `secrets`, `quality` and `test` pass, and pushes the tested `ci-<sha>` image of `git.kblab.me/kblack0610/trader` again as `sha-<7>` and `latest`, with no build cache.

`bump-home-config` then runs `ci/bump_home_config.py`: it sets the `trader` entry in home-config `apps/freqtrade/kustomization.yaml` (`images:`) to the name and digest just pushed, both in one commit, opens that change on Forgejo as PR `trader-sha-<7>` through the public API at git.kennethblack.me, closes the older open `trader-sha-*` PRs it supersedes, then squash-merges its own once Forgejo lets it: home-config's master branch protection requires its PR checks (p50 about 5 min, 19 min seen on a busy runner pool), and the merge call's 405 until then is retried for up to 15 min, as is a merge-step call that times out, drops or gets a 5xx. The first refused merge also schedules Forgejo auto-merge, so checks that outlast those 15 min still merge the PR, and the job ends green. A 409 on the merge call whose body says the PR has already merged (auto-merge got there first) is read back as merged, not failed; any other 409, such as a conflict, fails the job at once. That merge is the deploy: Flux rolls the bots onto the new digest. At the deadline the job passes only while the PR is open, mergeable and its checks still read pending; any other state (red checks, an approval rule, auto-merge never scheduled) fails the job and leaves the PR open for a person. It skips when master has already moved past the commit (the newer build opens the bump) and warns and skips when the repo secret `DEPLOY_TOKEN` is unset. That secret is a Forgejo token with write on home-config, the same one the Forgejo deploy workflows use:

```sh
jq -n --arg v "$(rbw get forgejo_deploy)" '{data:$v}' | curl -sf -X PUT -H "Authorization: token $(rbw get forgejo_repo_admin)" \
  -H "Content-Type: application/json" -d @- \
  https://git.kblab.me/api/v1/repos/kblack0610/freqtrade_trading_attempt/actions/secrets/DEPLOY_TOKEN
```

### GitHub mirror

github.com/Kblack0610/freqtrade_trading_attempt is a passive recovery copy. `.forgejo/workflows/mirror-to-github.yaml` pushes master and the tags there on every master push, fast-forward only and never forced, with the Forgejo secret `MIRROR_DEPLOY_KEY` (a write deploy key on that one GitHub repo, made with home-config `scripts/forgejo/mirror-deploy-key.sh`). A red run means GitHub holds a commit Forgejo lacks. After a failover, `forge-failover off trader` (dotfiles) fast-forwards Forgejo; with failover off it does nothing, so push GitHub's master to a Forgejo branch and land it as a PR there. Then re-run the mirror. `.github/workflows/reject-pull-requests.yml` closes any PR opened on GitHub unless `forge-failover on trader` set `FORGE_FAILOVER=1`.

### Releases

`.forgejo/workflows/cut.yml` is the only way a `v*` tag is made. The dotfiles release-cut lane dispatches it with `version` (the open version, `notes projects --version-of trader`) and `sha` (the newest master commit with a green `image.yml` push run) when the trader window is due. It checks again that the commit is on master with a green `image.yml` push run and that the version is not older than the newest tag, then creates the tag and its Forgejo release at that commit; a version already tagged is a no-op. Its budget is `config/ci/ci-budgets.json` (`workflows.cut`, p90 in minutes), which the lane reads to bound its wait on the run; the job's `timeout-minutes` is about twice that. `version` `0.0.0-test` proves the workflow with a prerelease the lane never cuts.

## Calls

Signal categories live in `lab/crypto/families.toml`: `[signal_sources]` names the allowed origins, `[family_categories]` classifies every crypto method family and `[market_categories]` classifies the event-contract families. `inputs` remains a data dependency, each one an entry of the inputs registry `lab/inputs/inputs.toml` (docs/markets.md, Inputs). Crypto horizons are strategy exits (measured holding periods stay in the diversity archive); event contracts hold to resolution, and calls carry their own session horizons. `/avenues` shows the [avenues register](docs/avenues.md). `/markets/book` filters results by signal source; `/calls` keeps source, instrument and horizon separate when scoring groups.

A call is any trade idea a person, an agent or a rule makes outside the strategies: `python -m lab.inputs.calls add --who human --author <name> --ticker NVDA --direction short --benchmark SMH --signal-source event --thesis "..."` records it in `calls`. It enters at the next regular close still to print (`--entry` picks a later one; one that has printed is refused) and is scored at 1, 5 and 20 sessions (`--horizons`). Rows are append-only (migration 048 refuses UPDATE and DELETE): a changed mind is a new call.

`python -m lab.inputs.calls score` runs after call generation in the `call-rules` job every 15 minutes and is the only writer of `call_scores`. It reads split- and dividend-adjusted daily closes for every pending symbol from Alpaca market data (`lab/money/broker.py` AlpacaData on the paper key, GET to `data.alpaca.markets` only, SIP feed: `lab/money/broker.toml` [alpaca_data]) and scores each horizon whose exit close has settled: `ret` the close-to-close return, `pnl` the call's return after borrow on a short and a per-side cost (`lab/inputs/calls.toml`), `excess` the direction times the return beyond the benchmark over the same sessions. A horizon overdue with no score (no key, a failed read, a ticker with no bars) makes the job exit 1. Each call is also a `fills` row, source `call`, closed at its longest horizon. `/calls` lists every call and the record per who, instrument and horizon with its anytime-valid interval (`lab/metrics.py` confidence_sequence). The call-rules CronJob gets the two paper-key variables from the `trader-brokers` Secret (home-config `apps/freqtrade/call-rules-cronjob.yaml`).

Event rules (`lab/inputs/call_rules.py`, `lab/inputs/call_rules.toml`) make calls from news. Each run, every 15 minutes in the `freqtrade-call-rules` CronJob, first registers each rule as a trial (`rule:<name>`, exchange `calls`, variant the md5 of its settings), so a rule and every edit of one count before it makes a call. It then reads the last `max_age_hours` of feed-ingest's `feed_items` (`FEED_DATABASE_URL` from Secret `trader-feeds`, role `feed_reader`; home-config `apps/feed-ingest`), keeps watchlist-matched, tagged items, and for each one a rule matches (source, event type, abs(sentiment) floor) writes a `who=rule` call short on negative sentiment and long on positive, entering at the next close still ahead. The watchlist match supplies each ticker. One call per rule, ticker, direction and entry close: a later event before that close joins it in `call_rule_events` (migration 051, append-only). `/calls` shows each rule's record per horizon with its deflated Sharpe over every rule trial, and calls it an edge only past `[record]`'s bar. A rule call is scored like any other and never trades (`docs/operating-rules.md`). The system's rule `calls20` (`lab/system/rules.toml`) reads the rule calls on its own instruments as a forecast at weight 0, shown and stored but sizing nothing; a ticker outside `lab/system/instruments.toml` has none.

## Adding a strategy

Drop the `.py` in `user_data/strategies/` (any subfolder). It must import on the pinned image: Python 3.14, NumPy 2 (`np.nan`), no `ta` package. Check with `freqtrade list-strategies --recursive-strategy-search --userdir user_data -c user_data/config.base.json -c user_data/exchanges/binanceus.json`. Give its class a line in `lab/crypto/families.toml`, or it shows as untagged and the tests fail. List `ExitHold` (`lab/exit_hold.py`) first in every strategy's bases (`test_exit_hold.py` fails without it): in dry run and live it refuses a new exit while the trade has an open exit order, so the order rests until `unfilledtimeout` and `exit_timeout_count` bounds its re-pegs, where freqtrade alone cancels and replaces it once a candle per exit reason.

## Generated families

`user_data/strategies/system/` is generated: `lab/families/generate.py` writes `SystemD.py` and `config.json` from its `family.toml` (kind `system`, the only kind left). Edit the toml, then run `python lab/families/generate.py`; `lab/tests/test_families.py` fails while a file is stale. The generated file embeds its config, so a config change changes its hash and reruns its stored results. CI checks that it loads and passes the lookahead check on synthetic prices. The nightly lookahead check covers at least `LOOKAHEAD_CANDLES` (900) candles, so a 1d strategy gets 900 days rather than `LOOKAHEAD_DAYS` (120).

## Price data

`lab/crypto/backfill.py` owns the candles; nothing else downloads them. Per exchange and timeframe:

- A series that has not reached the exchange's oldest candle gets a `download-data --prepend --timerange 20150101-` pass. One call reaches the listing date (binanceus from 2019, coinbase from 2015 for BTC). 1m stops at its `PREPEND_FLOORS` date, 2024-01-01: the 1m files are about 30 times the 30m ones, and only a few scalping strategies (BinHV45, CCIStrategy, Low_BB, ReinforcedSmoothScalp, Scalp, SmoothScalp) trade on 1m.
- The pairs are each exchange's `pair_whitelist` plus the informative pairs strategies name in their source (`backfill.declared_informative`: an `@informative(timeframe, asset)` decorator or a literal `informative_pairs()` return, `{stake}` resolved to the exchange's stake currency), each only at its own timeframe. multi_tf's `ETH/BTC` 1h is the one outside every whitelist today. The whitelist remains the bot trading universe.
- Then every series gets an append pass up to now. A prepend drops a series' newest candle, so the append always runs after it.
- When a prepend leaves the first candle where it was, the series is marked `oldest_reached` and only appended from then on.
- Kraken serves no OHLCV history, only its newest 720 candles per timeframe. It is collected forward through ccxt and merged into the same Freqtrade files. A run at least every 60 hours keeps 5m gap-free; a longer outage leaves a gap that `data_coverage` counts. These candles exist nowhere else until the next quarterly archive.
- Kraken's past comes from its published OHLCVT archive instead (`lab/crypto/archive.py`): the first backfill reads each series from the five-part zip by HTTP range, so the 10 GB file is never downloaded or unpacked, and marks it `oldest_reached`. A failed read is retried next hour and does not stop collection. The archive leaves out candles with no trades, so old thin periods count as gaps in `data_coverage`; Freqtrade fills those on load. It has no 30m, which is built from 15m, and 1m keeps the `PREPEND_FLOORS` date.
- OKX 1m comes from its published monthly files (`archive.okx_candles`, the `market-data-history` listing, no key): a series with no candles yet reads one zip per month from the 1m floor, then the prepend and append passes page only what is left (the current month). The API's 100 candles a call would take about 25 hours for 22 pairs; the files take minutes. A failed read only costs time, since the prepend pages the same history.
- A timeframe the exchange does not serve is built from the longest one it does that divides it: coinbase has no 4h, so 4h is resampled from 1h after each run (the last, unfinished bucket left out) and is `oldest_reached` when its 1h is. freqtrade backtests it like any other file; a live coinbase bot still cannot run 4h.
- The full archive ends at 2026-09-30, so a hole runs from there to the first collected candle of each timeframe. Kraken publishes each quarter after it ends: once `Kraken_OHLCVT_2026Q4.zip` is out, run `python lab/crypto/archive.py <url>` once in a backfill-mounted pod, between backfills, to close it.

### Venues

| Venue | Pairs | Fee per side in backtests | Used by |
|---|---|---|---|
| binanceus | 10 USD | ccxt's default | league bots, research |
| coinbase | 10 USD | ccxt's default | league bots, research |
| kraken | 10 USD | ccxt's default | league bots (forward candles only) |
| okx | 22 USDT | 0.20%: 0.15% taker plus 0.05% slippage | research only, no bot |
| kucoin | 18 USDT | 0.15%: 0.10% taker plus 0.05% slippage | research only, no bot |

binanceus has no USD pair trading $5M a day, so its backtests assume fills its books may not give; okx and kucoin add pairs that trade millions a day, where a backtest's fills are believable. Their whitelists come from `python lab/crypto/pairs.py <exchange>`: pairs over $2M a day both for the last 30 days and for the 30 days from 2022-01-01, with a daily candle by then, at most 40. Their `fee` key is the stressed cost, set by hand in the exchange file; Freqtrade applies a `fee` key to dry-run fills too, which is why the bot venues do not get one here.

**Survivorship.** The systematic engine reads listed and delisted binanceus daily closes from `pair_closes`; its replay and coverage gate live in `lab/system/survivorship.py` (see the `lab/system/` layout row).

The research venues are backfilled by their own job (1m listed last, so the other timeframes append first), so their slow first pass never holds back the hourly candles of the bot venues. OKX serves 100 candles per request, so its first pass of 5m and up took several runs, each keeping the pairs it finished; its 1m comes from the monthly files above. KuCoin serves 1500 per call and pages its 1m in about 25 minutes.

**Perpetual swaps.** `lab/futures/funding.py` collects funding rates and daily open interest for each swap of `lab/system/instruments.toml`, on the venue it names, through ccxt (Freqtrade cannot download kucoin futures; no registry coin is on kucoin, so its collection stopped on 2026-12-31) into `funding_rates` and `open_interest`, and is their only writer. Free history is short: okx serves funding from about three months back and open interest from 100 days, read on its UTC day (`1Dutc`; its `1D` day opens at 16:00 UTC); kucoin serves funding from 2024 (`FUNDING_FROM`, the first run's floor) and open interest from about 98 days. So collection runs daily and the rows are kept forever. Each run resumes funding from the newest stored row; open interest is refetched over its window, so a missed day is refilled. okx rows from before 2026-11-18 are on its UTC+8 day (ts 16:00 UTC); a run drops each one its UTC rows now cover, so a day is read once. The venues are those of the registry's crypto swaps (`swap_venues`), and only those export `trader_futures_age_seconds`; stored rows of a stopped venue are kept. Knob: `FUNDING_FROM` (`2024-01-01`). The first run took about two minutes, later ones about 30 seconds.

**Engine prices.** `python -m lab.system.prices` writes every registry instrument's daily close into `instrument_prices`, its only writer: an ETF's split- and dividend-adjusted close from Alpaca (from 2016, final at 16:00 New York), a coin's okx swap close of the UTC day (from its listing, final at 00:00 UTC), each with `final_at`, and only finished days. A swap's day also gets its funding, the day's settlements in `funding_rates` summed. Each run re-reads five days before the newest stored one; a stored close that differs refetches that instrument's whole history and logs it, since a dividend re-adjusts every earlier close. Needs `ALPACA_PAPER_KEY_ID` and `ALPACA_PAPER_SECRET_KEY` for the ETFs. The first run read 60,271 closes in about a minute, a rerun takes about five seconds.

The first run fetches full history (5m since 2019 on binanceus is the long pole) and can take hours; later runs take under a minute. Exchanges run in parallel, each with its own rate limit.

## The database

- `001`: `bots`, `bot_trades` (one row per trade, keyed by bot, trade id and open date, so a bot whose sqlite is lost keeps its old trades), `bot_snapshots` (one row per bot per ingest; rows with `source = 'report'` came from the retired daily report; each ingest thins it to every row for 7 days, the last of each hour to 90 days and the last of each UTC day after that, and never prunes a row showing a bot was not dry run), `runs`.
- `002`: `data_coverage`, first and last candle, rows, gaps and missing candles per exchange x pair x timeframe, written by every backfill run.
- `003`: the analysis. `strategies` (every file found, its hash and load error), `backtest_chunks` and `backtest_trades` (the cache and its trades), `bias_checks`; derived, rebuilt in one transaction at the end of each run: `strategy_daily`, `strategy_windows`, `estimates`, `regimes`, `correlations`. `runs` rows of kind `analysis` carry the run summary in `raw`.
- `004`: clears bias checks that errored before subfolder strategies could load, so they rerun.
- `012`: `trials`, the register of everything tried, and `confidence` (since `062`, `readiness`), the score and gates per strategy and exchange.
- `013`: `watch`, one row per bot rewritten by `lab/money/watcher.py`: equity, the day's opening equity, breach, drill
- `014`: `book`, projected return ranges per scored strategy and for holding BTC.
- `015`: `benchmarks`, the plain alternatives to an active strategy.
- `018`: `funding_rates` and `open_interest`, measured swap data per exchange, swap symbol and time, written by `lab/futures/funding.py`.
- `019`: `venues`, `markets`, `outcomes` (each outcome's latest quote), `resolutions` and `market_sweeps` (one row per recorder run), written by `lab/stages/recorder.py`. Quote history is parquet in MinIO, never Postgres.
- `020`: `market_links` (the same event across venues, proposed, confirmed or rejected) and `market_link_asks` (each market the LLM was asked about), written by `lab/events/links.py`.
- `021`: `resolutions.volume` (each settled market's lifetime volume) and `market_backfill` (progress of each history job, per venue and unit), written by `lab/events/history.py`.
- `023`: `paper_accounts` and `paper_orders` (the event-contract paper league, written by `lab/events/paper.py`) and `demo_orders` (each drill order, written by `lab/events/kalshi_trade.py`, `lab/events/manifold_trade.py` and `lab/money/broker.py`).
- `025`: `broker_balances`, each read of a broker paper account, written by `lab/money/broker.py`. Its drill writes to `demo_orders`.
- `026`: `broker_balances.paper`, since the table now also holds read-only reads of real accounts.
- `029`: `vol_scores` and `vol_verdict`, the volatility forecast's QLIKE per venue, pair, model and month, and whether HAR beats each baseline; retained historical results.
- `031`: `mixtures` and `mixture_daily`, retained historical mixtures; drops `portfolio` (016), the equal-weight pick on in-sample backtest returns it replaces.
- `034`: provenance on `backtest_chunks` and `walkforward`: `revision`, `config_digest`, `candles`, and a fold's `seed` (historical provenance).
- `037`: `vol_forecasts`, daily HAR variance and eligibility from prior months; permits the `har_target` research sleeve in the dated trade store.
- `038`: `walkforward.robustness`, scenario outcomes and their specification for the confidence stress gates.
- `047`: the money layer. `fills`, a read-only view of what traded on every engine (`bot_trades`, filled `paper_orders`, executed `demo_orders`); and `bankroll`, the one cross-venue bankroll row `lab/money/watcher.py` rewrites each pass (Watcher).
- `048`: `calls` and `call_scores`, append-only, written by `lab.inputs.calls add` and `lab.inputs.calls score` (Calls); `fills` gains the `call` source.
- `050`: required signal source on calls; classifies the Phase 1 event seed and refuses unclassified legacy calls.
- `055`: `decisions` (why each paper order was made: rule, checks, inputs, sizing, its `fills` row; and capped near-misses) and `decision_funnel` (book rows per pass and account by the first check failed), written by `lab/events/paper.py`.
- `062`: `readiness`, the one verdict table keyed (market, venue, strategy), written only by `lab/core/readiness.py` `store()`. It replaces `confidence` (market `crypto`) and `market_readiness` (market `events`, strategy `family/variant`); rows are copied over and both tables are dropped.
- `063`: one paper ledger. `stock_accounts` and `stock_positions` fold into `paper_accounts` (venue `alpaca`) and `paper_orders` (`contracts` becomes fractional, `exit_fee` and `exit_reason` join, one open order per account and market), `decisions` keyed `stock` re-key to `paper`, and `fills` drops its stock union.
- `058`: `stock_accounts` and `stock_positions`, the stock league's paper accounts and positions (the league was removed by tr-688; its rows stay); `fills` gains the `stock` source.
- `056`: `input_readings`, what our own input readers read (`lab/inputs/__init__.py`; the first is `lab/inputs/nws.py`), one row per input, key and read time.
- `057`: `decisions` keyed by fill source, account, fill id and decided_at, so league bots (whose trade ids repeat across bots) join it: `lab/crypto/ingest.py` writes one `crypto` decision per traced bot trade.
- `069`: the bankroll's day stop (`day`, `day_open`, `day_stop`) and `blind`, its cap now `[bankroll] ceiling`; `paper_accounts.money`, a lane account the bankroll sums.
- `086`: an index on `paper_orders (account, sent_at)`, so a read of one account's orders (the paper pass, `/markets`, the exporter's newest order per venue) does not scan the ledger (tr-667).
- `093`: `system_daily.written_at`, when a row was written: the paper book's newest is its last good pass, which the watcher and `TraderSystemPassLate` read; and the book `replay` beside `paper` and `backtest`.
- `094`: `pair_closes`, the daily close of every binanceus USDT pair `pair_windows` names, delisted ones included, copied from the lab volume by `lab/crypto/listings.py` so `lab/system/survivorship.py` can read them once the volume is gone.
- `091`: the engine's five tables: `instrument_prices` (written by `lab/system/prices.py`), and `system_forecasts`, `system_positions`, `system_fills` and `system_daily` for its paper book and backtest, each row keyed by `book`.
- `089`: `walkforward_daily` becomes a table of each fold's test-month days marked to market, retained from the retired scorer, in place of the view that summed closed trades by close day.
- `088`: `backtest_trades` keeps each trade's filled orders, both fee rates and its largest stake, so a resized position is marked daily and pays each order's fee (tr-669). It cleared the as-is chunks for a rerun.
- `087`: drops the tables whose writers tr-606 deleted: `suggestions`, `tier_moves` and its `tiers` view, `shadow_accounts`, `shadow_marks`, `overlays`, `overlay_windows`, `overlay_daily`, `research_state`, `research_events`, `markouts`, `calibration`, `calibration_outcomes`, `horizon_verdict` and `climate_scorecard` (tr-673). The `trader-postgres-backup` dump of 2026-12-30 holds their last rows.
- `080`: `system_diagnostics`, the nightly diagnostics: as_of, strategy, exchange, diagnostic, value, low, high and ok per system strategy x venue, retained historical diagnostics.
- `076`: range indexes on `paper_orders (sent_at)`, `paper_orders (settled_at)`, `bot_trades (open_date)` and `bot_trades (close_date)`, so `web/history.py`, the one definition of orders, fills, markets and P&L over a date range that `/today` reads, does not scan the ledger (tr-609).
- `075`: `variation_daily`, one daily would-have return per EWMAC variation and venue, retained historical variation returns (tr-604).
- `074`: drops the `har_target` research sleeve's rows from `walkforward_trades`; sizing uses the one estimator and book target in `lab/core/risk.py` (docs/systematic-trading.md Ch9, Ch10), and its `trials` rows stay counted.
- `072`: `walkforward.survivorship`, a tuned fold's rerun over its venue's point-in-time universe with its candle coverage, retained from the retired scorer.
- `067`: `pair_windows` and `pair_listings`, the binanceus historical universe written by `lab/crypto/listings.py`: a pair's first and last candle, and the months it was listed.
- `049`: the event-contract walk-forward. `market_backtests` keeps one row per test window (key gains `start_at`, `score` goes, each trade's event and the window's daily returns come in), `market_category_results` follows it, and `market_readiness` holds the markets readiness gate, one row per variant (`lab/events/families.py`).

 A schema change is a new numbered file; never edit an applied one.

## The site

`web/app.py` reads the `trader` database through a role that only has SELECT, and has no trade controls. Every page but `/healthz` needs a Forgejo sign-in: `/login` sends the browser to Forgejo's OAuth2 authorize page, `/oauth/callback` swaps the code for the Forgejo login, and only logins in `ALLOWED_USERS` get a 30-day cookie signed with `SESSION_KEY`. The site keeps no session store, so a restart signs nobody out and rotating `SESSION_KEY` signs everyone out.

The home page is System: the book's latest stored day (equity, P&L, exposure, and each instrument's price, forecast, target, held position and trade) with the paper equity and the backtest up to the lockbox. Instruments lists the roster, and `/instruments/<name>` walks one instrument through the five steps for a day of the paper book or the backtest: forecast, size, portfolio, buffer, execute, every number a stored row from the `system_*` tables (`web/system.py`); `lab/tests/test_web_system.py` recomputes each step from those inputs. Rules shows `lab/system/rules.toml`, its forecast correlations and the day's forecasts per instrument. The older Overview moved to `/overview`.

Accounts shows connected balances, dry-run bots, prediction-market paper accounts and kill-switch observations. Under Research setups, choose Create setup at the right of its head; the form opens in a dialog (a bottom sheet on a phone) beside the strategy's method and historical evidence. Name the setup, select a strategy and venue, and enter a hypothetical USD budget and drawdown preference. An account reference is optional. Save setup keeps these choices in this browser for the signed-in login; Edit and Delete manage them. Other browsers do not share the setups. The editor stores no balances or credentials and changes no running account or bot.

The method explanation comes from [the strategy family catalog](lab/crypto/families.toml). Historical evidence uses the selected strategy and venue's 365-day summary, with its dates and bias/confidence checks. A drawdown warning compares past observations with the preference; it is no enforcement or prediction of a future loss limit. The budget does not rerun a backtest or change displayed account balances. `npm run test:web` checks setup validation and storage conflict detection without a browser; CI runs it alongside static checks.

| Env | What it is |
|---|---|
| `DATABASE_URL` | The read-only role's connection string |
| `TRADER_WEB_BASE_URL` | The site's own URL; the OAuth redirect is `<base>/oauth/callback`, and cookies are `Secure` when it is https |
| `FORGEJO_URL` | Forgejo's public URL (its `ROOT_URL`), where the browser signs in |
| `FORGEJO_API_URL` | Where the server swaps the code and reads the user; defaults to `FORGEJO_URL`, in-cluster it is the Forgejo service |
| `OAUTH_CLIENT_ID`, `OAUTH_CLIENT_SECRET` | The Forgejo OAuth2 application |
| `SESSION_KEY` | Cookie signing key, `openssl rand -hex 32` |
| `ALLOWED_USERS` | Comma-separated Forgejo logins, default `kblack0610` |
| `TRADER_WEB_TZ` | Time zone pages show times in, default UTC |
| `METRICS_PORT` | When set, Prometheus metrics are served on this port (home-config uses 9100), apart from the site port so the Ingress never exposes them |

The site refuses to start when a sign-in variable is missing. Locally, against a copy of the data:

```sh
docker run --rm -p 127.0.0.1:18765:8000 --entrypoint uvicorn -e DATABASE_URL=... -e FORGEJO_URL=https://git.example \
  -e OAUTH_CLIENT_ID=x -e OAUTH_CLIENT_SECRET=x -e SESSION_KEY=$(openssl rand -hex 32) trader web.app:app --host 0.0.0.0 --port 8000
```

Sign-in cannot complete against a fake Forgejo; mint a cookie with `auth.make_session(auth.Config(), "kblack0610")` under the same `SESSION_KEY` and send it as `trader_session`.

`/leagues` is the one scorecard: `lab/money/leagues.py` maps the crypto bots and the event-contract accounts into the same columns (account, rule in words, capital, equity, return, realized, open, fills, closed, max drawdown, watch, marked), with each league's newest fills. The vocabulary (paper, league, account, cohort, lane, decision) is `web/glossary.toml`, rendered on `/guide#glossary` with the Moved and removed table.

`/trades/{source}/{id}` opens one row of the `fills` view (source `paper` (event contracts and stocks), `freqtrade`, `drill` or `call`; a freqtrade id is per bot, so it takes `?bot=<name>`). It shows the fill's `decisions` row (rule, each check against its threshold, each input with its source and time, sizing and fees), that pass's funnel and near-misses for the account, and per source the order, market and resolution, the trade's reconcile rows, the drill order, or the call's scores. A fill with no decision row says it was recorded before decisions were traced. The newest paper fills and demo orders on `/markets/book`, a bot's trades, `/live` positions and `/calls` link there.


### Watcher

`lab/money/watcher.py` is a Deployment, not a job. Every 60 seconds it reads `/show_config`, `/profit` and `/balance` from each bot and writes one `watch` row per bot. A bot gone from the roster or a league keeps its row, breach and stop included, but the exporter skips any row the newest pass did not write, so it never reads as a blind bot. Equity is `starting_capital` plus `profit_all_coin`, which values open trades at the current rate. The bot's `/balance` total is not used, since its wallet refreshes at most hourly.

A bot is breached when equity falls `[watcher] day_loss` of capital below the first reading of the UTC day, and stays breached until the next one. This is Stage 0, so a day-loss breach only raises an alert. The day opens at the first reading, so a bot unseen at 00:00 UTC opens late, and a watcher started mid-day counts from then.

The drill proves the stopping path on one dry-run bot. Run each as a one-off Job built from the `freqtrade-watcher` Deployment's pod spec (its image, env and roster mount, without the `migrate` init container), never by `kubectl exec` into the watcher pod, which would share its memory limit:

```
python lab/money/watcher.py --drill <bot>
python lab/money/watcher.py --drill-end <bot>
```

The first flags the bot; the next pass marks it breached and POSTs `/stopentry`, which keeps managing open trades. `stopped_at` minus `drill_at` in `watch` is the time taken, and the plan's gate is two cadences. The pass repeats the stop while the drill lasts, because a restarted bot comes back running. The second clears the breach and POSTs `/start`.

First cluster drill, 2026-12-06 (tr-523, on `str-binanceus-scalp`, 79 entries in the 24 hours before it): `--drill` at 22:31:10 UTC, `stopped_at` 10.5 s later on the next pass (gate: 120 s), and the bot read `paused`. It opened no trade during the drill, which lasted until `--drill-end` at 01:21:49 UTC. After that the watch row was clear and the bot read `running`. The page (`TraderDailyLossBreach`, ntfy topic `homelab-trading`) arrived at 23:00:04, 29 minutes after the stop: Alertmanager groups that alert by name with a 1 h `group_interval`, so while another account already breaches, a new bot pages only at the group's next hourly send. `TraderBotNotTakingEntries` then paged at 23:50 and 00:58 with the `--drill-end` command. `/book`'s Budget read "$500 ceiling ... day stop $100 ... Not stopped".

**One bankroll.** Each pass also rewrites the one `bankroll` row: every money (not dry-run) account in every lane, summed: a Freqtrade bot, or a lane account (`paper_accounts.money`, set only by a lane's live pass, which nothing deploys yet). `lab/core/gates.toml` `[bankroll]` bounds it, one $500 ceiling across crypto and event contracts ([The real-money bar](docs/pipeline.md#the-real-money-bar)). It breaches on the first of these: a money account unread past `blind_after_seconds` (it fails closed; until then an unseen bot counts at its last good read), summed capital over `ceiling`, a fall of `day_stop` dollars of summed profit since the UTC day's first pass, or a fall of `[book] hard_stop` of the ceiling below the summed profit's peak. Falls are measured on summed profit (equity less capital), so an account joining or leaving moves them only by its own profit. Once breached, each pass sends every money bot `/stopentry` and cancels its resting entry orders (`DELETE /trades/<id>/open-order`; `/stopentry` alone leaves a placed entry resting), stops every money lane account's watch row, which its pass obeys, holds `stopped_at` past the UTC day, and `lab/money/guard.py` refuses any live start. `trader_bankroll_breached` exports it. Open positions are not exited automatically. The breach, the day stop's included, holds until a human clears it, which restarts the peak and the day's open at today's profit and starts nothing:

```
python lab/money/watcher.py --bankroll-clear
```

Dry-run bots and paper accounts are never in the bankroll, so today it reads 0 accounts. `/book` shows it under Budget.

**The systematic book.** The engine's paper book (`lab/system`) gets one watch row, `system`, read from its newest `system_daily` day: that day's equity, the capital its first day opened with, and `seen_at` the time the `system` job's pass wrote it. Unwritten past `[watcher] book_late_seconds` (30 h) is a late pass (`TraderSystemPassLate`); a day's fall past `day_loss` breaches it like a bot, an alert only. It is paper by construction, so it never counts in the bankroll. Each paper pass also replays every paper day, flat from the paper's first day on the closes stored now, into the book `replay`: paper and replay part only when a pass read a close that later changed, or ran before every close was final, and `TraderSystemPaperDrift` fires once the gap passes `[watcher] book_drift` of capital. An instrument whose newest close is older than its class's `price_stale_hours` is `TraderSystemPriceStale`; the engine already trades nothing on a day an instrument has no close, and drops it after `STALE_DAYS` (`lab/system/sim.py`).

The event-contract paper league's accounts (`paper-<venue>-<family>-<variant>`, `paper-<family>-<variant>` on Kalshi) get watch rows too, read from `paper_accounts` rather than an API, with `seen_at` the last paper pass. A drill on one sets `stopped_at`, and the next `markets.paper` pass takes no entries for it while its open fills still settle and mark; `--drill-end` clears the row, which is all that starts it again.

### Metrics

`web/exporter.py` reads the database on each scrape, so the numbers are as fresh as the tables: bot state is as old as the newest ingest (every 5 minutes). home-config alerts on these:

| Metric | Labels | Meaning |
|---|---|---|
| `trader_db_up` | | 0 when the scrape could not read the database; every other metric is absent then |
| `trader_bot_dry_run` | `bot` | 1 dry run, 0 trading real money, per the newest snapshot |
| `trader_bot_snapshot_age_seconds`, `trader_bot_snapshot_error` | `bot` | Age of the newest snapshot, and 1 when ingest got an API error instead of numbers. Every `trader_bot_*` series of a bot is exported while its newest snapshot is from one of the two newest ingest passes, so a bot taken off the roster drops out two passes later |
| `trader_bot_open_trades`, `trader_bot_closed_trades` | `bot` | The newest snapshot's numbers |
| `trader_bot_profit_pct` | `bot`, `cohort` | The newest snapshot's profit of all trades, percent of starting balance |
| `trader_ingest_age_seconds` | | Since any snapshot was written |
| `trader_watch_age_seconds` | | Since the watcher last finished a pass |
| `trader_watch_unseen_seconds`, `trader_watch_running`, `trader_watch_breached`, `trader_watch_day_loss_ratio` | `bot` | Since the last good read, 1 when taking entries, 1 after a daily loss breach, and the loss so far today as a share of capital |
| `trader_watch_unseen_limit_seconds` | `bot` | Unread past this, the bot is blind (TraderWatchBotBlind): `[watcher] unseen_after_seconds`; for the book row `system`, `book_late_seconds`; or for a paper account, marked once its league's 5-min (or slower) pass, that league's freshness limit if longer: its venue's `stale_after_min` or `[paper] max_book_age_min` |
| `trader_candle_age_seconds`, `trader_coverage_age_seconds`, `trader_coverage_series` | `exchange` | Newest stored candle, newest backfill write, series stored |
| `trader_futures_age_seconds` | `kind`, `exchange` | Newest funding (`funding`) or open interest (`open_interest`) row |
| `trader_input_age_seconds`, `trader_input_fresh_seconds` | `input` | Since the newest reading of each input with a reader (`lab/inputs/inputs.toml`), and its `fresh_min`; an input never read has no age |
| `trader_markets_sweep_age_seconds`, `trader_markets_sweep_ok` | `venue` | Since the newest successful recorder sweep ended, and 1 when the newest sweep succeeded. A venue reports while it has a sweep in the last 7 days |
| `trader_markets_sweeps_1h`, `trader_markets_sweeps_failed_1h` | `venue` | Recorder sweeps started in the last hour, and those that failed (an adapter or venue error each) |
| `trader_markets_sweep_seen`, `trader_markets_sweep_changes`, `trader_markets_sweep_duration_seconds` | `venue` | The newest successful sweep's open outcomes, changed quotes written, and run time |
| `trader_markets_links` | `source` (`rule`, `llm`), `status` | Cross-venue links |
| `trader_broker_equity`, `trader_broker_read_age_seconds` | `broker` | A broker paper account's equity at its last good read, and the time since. A real account exports only its read age |
| `trader_broker_failed_reads` | `broker` | Failed reads of an account or source in the last 3h30m, 0 when it also read well then. A failed login counts under the source's name (`tastytrade`), so a key that never worked shows here |
| `trader_paper_equity`, `trader_paper_capital`, `trader_paper_open_positions`, `trader_paper_marked_age_seconds` | `account` | Each marked paper account's equity, starting capital, open positions and time since its last mark |
| `trader_paper_order_age_seconds`, `trader_paper_order_quiet_seconds` | `venue` | Since the venue's newest paper order, filled or not (`+Inf` when it never sent one), and its `quiet_after_h` (`lab/events/markets.toml`: `[paper]`, or the venue's own), for each venue in `[paper] venues`. The Sentinel watch `trader-paper-volume` goes red when the age passes the limit while that venue's sweep is fresh |
| `trader_system_equity` | `book` (`paper`, `replay`, `backtest`) | Each book's equity on its newest day |
| `trader_system_capital`, `trader_system_drawdown_limit_ratio` | | The paper book's capital (its first day's opening equity) and `[book] hard_stop`: a fall from the 30-day peak past that share of capital is `TraderSystemDrawdown` |
| `trader_system_drift_ratio`, `trader_system_drift_limit_ratio` | | The paper book's equity away from its replay on the paper's newest day, a share of capital, and `[watcher] book_drift` (TraderSystemPaperDrift); no paper day with a replay, no series |
| `trader_system_price_age_seconds`, `trader_system_price_stale_seconds` | `instrument` | Since the instrument's newest stored close became final (none for one never stored), and its class's `[watcher] price_stale_hours` (TraderSystemPriceStale) |
| `trader_reconcile_trades` | `bot`, `kind` (`matched`, `live_only`, `bt_only`) | Paper trades against the drift backtest, from `reconcile` |
| `trader_shortfall`, `trader_shortfall_delay_seconds` | `bot`, `component` (`price`, `fee`, `profit`) | Mean paper minus backtest gap per matched trade, and the mean entry delay |

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Research setup cannot be saved | Browser storage is unavailable or full | Keep the editor open to inspect the unsaved setup; allow site storage or free space before saving |
| Research setups show invalid saved data | The browser's saved setup data cannot be read or validated | Use the explicit remove-saved-data action to discard it, then create a setup again |
| Saving asks you to reload current setups | Storage could not be read initially, or another tab changed the saved setups | Keep any unsaved choices separately, then reload before saving to preserve the current saved data |
| A setup has no historical evidence or an unavailable selection | That strategy/venue has no 365-day summary yet, or a saved choice has left the catalog | Choose an available pair or keep the setup for reference; check Runs for analysis progress |
| An account observation is stale | The newest ingested snapshot is older than the site's stale interval | Check the ingest or paper job; changing a research setup does not refresh account data |
| A `watch` row has `error` set and `seen_at` falling behind | That bot's API did not answer, or an open trade has no price so `profit_all_coin` is NaN | The row clears on the next good read; TraderWatchBotBlind fires past the bot's `trader_watch_unseen_limit_seconds` (5 minutes for a bot, its league's limit for a paper or stock account) |
| `pre-push` fails with `ci/ruff.sh: uv is not on PATH` | The hook and `npm run lint` run Ruff through `ci/ruff.sh`, which installs the hash-pinned `lab/requirements-dev.lock` into `.venv-checks` with uv | Install uv (https://docs.astral.sh/uv/getting-started/installation/); do not skip the hook |
| A master build went green but no home-config PR appeared | `DEPLOY_TOKEN` is unset (the `bump-home-config` log warns), or master moved on and the newer build owns the bump | Set the secret (see CI) and re-run the job; a 401 or 403 in its log means the token expired or lost write on home-config |
| A league bot's memory climbs a few MiB per API call until it is `OOMKilled` (pods 12, 27, 52 about every 75 min in Dec 2026) | freqtrade's main() sets `gc.set_threshold(50000, 500, 1000)`; on Python 3.14's incremental GC a threshold 1 of 500 leaves the old generation all but unscanned, so the cycles each `/balance` or `/trades` read of every trade and order leaves behind pile up (about 5 MiB a call at 3,665 orders; the money watcher calls `/balance` every 60s). Allocator settings (`MALLOC_ARENA_MAX`) made no difference | The bots exec `python -m lab.crypto.bot`, which keeps freqtrade's young threshold and Python's default for the rest (tr-508; `lab/tests/test_league.py` checks it). With tr-551 (ingest reads only new closes) live, no league pod was `OOMKilled` in the 25h to 2026-12-06 12:37 UTC and league-52 held near 650 of 768 MiB. If freqtrade renames `gc_set_threshold`, the bot refuses to start: recheck the GC thresholds before changing `bot.py`. Do not raise the 768Mi limit |
| A trade that re-pegged its exit shows only 2 orders in `/api/v1/trades` (scalp trade 742 re-pegged 129 times and reads 2) | freqtrade's API lists only filled or open orders, so a cancelled re-peg with no fill never appears | Count the bot log lines in Loki instead: `sum by (pod,tid) (count_over_time({namespace="freqtrade",pod=~"freqtrade-league-.*"} \|= "Sell order cancelled to be replaced by new limit order" \| regexp "Trade\\(id=(?P<tid>[0-9]+)" [24h]))`. Read 2026-12-08 (tr-578): 144 exit re-pegs on 73 trades in the 24h before `ExitHold` went live, 0 in the 24h after; exits now cancel only by timeout, at most 3 per trade (`exit_timeout_count`) |
| `migrate: 00N_x.sql changed after it was applied` | An applied migration file was edited | Revert the edit and put the change in the next numbered file |
| `DATABASE_URL is not set` (exit 2) | The job has no `trader-db` secret mounted | home-config `apps/freqtrade/trader-db-secret.sops.yaml` holds it |
| An ingest snapshot has `error` set and no trades moved | That bot's API was unreachable that hour | The next run catches up: trades are upserted from the bot's own history |
| `FileExistsError: [Errno 17] File exists: '/repo/user_data/hyperopts'` (or `exists already and is not a directory`) | freqtrade's userdir check-then-mkdir races when several freqtrade processes start at once (one per backfill exchange) | The image runs `freqtrade create-userdir`, freqtrade's own list (`Dockerfile`); `test_the_image_has_every_userdir_folder` fails when one is missing |
| `Historic klines not available for Kraken` | Kraken serves no OHLCV history through ccxt | Backfill collects Kraken forward (`FORWARD_EXCHANGES`) |
| Kraken `--dl-trades` crawls (minutes per day of history) | BTC/USD prints about 300k trades a day, and freqtrade reloads and re-converts the whole trades file every run | Not used: forward OHLCV collection gets the same candles in one call per series |
| A Kraken series in `data_coverage` has `gaps` above 0 | The backfill job did not run for longer than 720 candles of that timeframe (60h at 5m) | The gap is permanent; check why the CronJob stopped |
| `backfill: <ex>: no 4h candles on this exchange, built from 1h` | coinbase offers no 4h | Expected; the 4h file is resampled from 1h. `skipped` (not `built from`) means no served timeframe divides it |
| A series stays `oldest_reached = false` | The prepend pass failed or still moved the first candle | It is retried next hour; the job log line `backfill: <ex>: ... ERROR` says why |
| `Orderbook not available for Coinbase Advanced` | freqtrade has no order book for coinbase | `exchanges/coinbase.json` sets `use_order_book: false` for entry and exit pricing |
| `pandas` `get_loc() got an unexpected keyword argument 'method'` or `fillna(method=...)` | pandas 3 removed both | Use `get_indexer(..., method=...)` and `ffill()`; FixedRiskRewardLoss was deleted for the first |
| kucoin backfill fails with `429000 Too many requests. User-level rate limit exceeded` and no series reaches its oldest candle | ccxt's default kucoin pace (7.5 ms x cost 3 per candle request) outruns kucoin's public limit, so prepends and even market loads fail every run | `user_data/exchanges/kucoin.json` sets `rateLimit` 25 in `ccxt_config` and `ccxt_async_config` (75 ms per candle request, about 13 a second) |
| coinbase backfill logs hundreds of `429 Too Many Requests` on its first run | The first deep 5m prepend pulls ten years of candles and outruns coinbase's public rate limit | freqtrade retries; the run that fails is finished by the next hour's run, and later runs append about 300 candles each |
| The site answers `Sign-in expired or was not started here` (400) | The callback arrived without the state cookie `/login` set, or more than 10 minutes later | Open `/login` again; a link to `/oauth/callback` from history cannot sign in |
| The site exits with `trader-web: missing ...` | A sign-in variable is not set | home-config `apps/freqtrade/trader-web-oauth-secret.sops.yaml` holds them |
| `token is a required property` | The config schema checks the telegram block even when disabled | There is no telegram block; do not add one back empty |
| `'' is too short` or a JWT length error | `api_server` secrets are validated at load | `bot.py` writes them from env at start; use `openssl rand -hex 32` for the JWT secret |
| `ModuleNotFoundError: ta` | The image has no `ta` package | GodStra, Heracles and Zeus were deleted for this |
| Futures strategies missing | US exchanges are spot only | `user_data/strategies/futures/` was deleted |
| binance.com or bybit refuse to connect (451, 403) | They geo-block US IPs, market data included | okx and kucoin serve public market data to US IPs; they are research venues, with no account |
| `pod ordinal N has no roster row` | StatefulSet replicas exceed roster rows | Set replicas to the roster row count in home-config |
| A bot needs exchange WebSockets disabled | Its exchange market-data connection needs a per-bot opt-out | Append `ws=off` to its roster row in home-config and restart that bot; omit the token to use the venue's setting |
| `overlays retired with the variants sweep (tr-606)` | A roster row names an overlay other than `base`; `lab/crypto/bot.py` refuses it | Set the row's overlay to `base` |
