# freqtrade_trading_attempt

Strategy code and tooling for a Freqtrade paper-trading league: a set of bots, each running one strategy on one exchange, plus a nightly analysis that backtests every strategy over all the price history there is and ranks them with confidence intervals, bias checks and return estimates. Every bot is dry run; real money waits on a written bar ([The real-money bar](docs/pipeline.md#the-real-money-bar)).

The league runs on home-k3s. Its deploy (roster, StatefulSet, CronJobs, secrets) lives in home-config at `apps/freqtrade/`. Every pod runs one image, `ghcr.io/kblack0610/trader`: the `freqtradeorg/freqtrade:2026.10` release, pinned by digest in the `Dockerfile`, plus psycopg plus this repo at `/repo`. GitHub Actions builds it on each push to master (tags `sha-<7>` and `latest`), and home-config pins it by digest, so a change here goes live only when home-config bumps the digest.

Results go to the `trader` database in the cluster's shared Postgres, which the nightly `pg_dumpall` backs up. The site in `web/` shows them, behind a Forgejo sign-in; home-config deploys it.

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
  docs/                   the ledger (systematic-trading.md), architecture.md, pipeline.md and the lane docs
  lab/
    core/                 what every market shares, and risk.py, the one volatility, deflated Sharpe and sizing module
    crypto/               crypto spot, the freqtrade adapter: data, the nightly analysis, walk-forward, confidence, live
    families/             the generator: the `system` kind only
    events/ sports/ stocks/ futures/    one adapter per other market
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
| `lab/market.py` | The contract every market adapter implements, with the cost and fill models |
| `lab/stages/` | One driver per stage, each over any adapter: `recorder.py` (record), `paper.py` (the one paper pass), `live.py` (the one live door), `drill.py` (an order path proven on mock funds, and the `balance` and `drill` command line every `lab/events/*_trade.py` shares) |
| `lab/money/` | The live guard, broker and wallet reads, the league scorecard (`leagues.py`) and the loss watcher |
| `lab/inputs/` | Exogenous feeds any market's family can read: the registry (`__init__.py`, `inputs.toml`), NWS, and calls and call rules |
| `lab/crypto/` | Crypto spot, the freqtrade adapter: league, backfill, ingest, the nightly analysis, walk-forward and the gates and tables built on them |
| `lab/events/` | Event contracts: Kalshi, Polymarket, PredictIt, Manifold, their backtester, families, history, links and paper adapter (`markets.toml`) |
| `lab/sports/` | Sportsbook odds, read-only: The Odds API (`odds.py`) and OddsPapi table tennis (`oddspapi.py`, no job sweeps it yet) |
| `lab/stocks/` | The Alpaca stock adapter, its paper league (`paper.py`, `stocks.toml`) and its walk-forward backtest (`backtest.py`) and its readiness gate (`gate.py`) |
| `lab/futures/` | Perpetual funding and open interest (`funding.py`) and the by-hand carry and short research (`research/`) |
| `lab/events/research/news_latency.py` | By hand: seconds from a feed item naming a coin to a 3-sigma move on 1m candles, against a placebo hour (docs/news-latency.md) |
| `lab/` root | The job runner (`__main__.py`, `jobs.toml`), migrations, the healthcheck, and the strategy library: `metrics.py`, `forecasts.py`, `exit_hold.py`, `god_genes.py` (the bias controls' genes), `channels.py` (the futures research's signals) and the family generator `families/`. Strategies import these by path and generated strategies stamp their paths and hashes into their own text, which feeds every stored backtest and fold key, so moving one reruns every stored result of the strategies that use it |

Each file:

| Path | What it is |
|---|---|
| `user_data/strategies/` | Strategies, found with `--recursive-strategy-search`: `system/` (SystemD, the one system) and `lookahead_bias/` (the bias controls). The zoo that stood beside them retired in tr-575; its trials stay in the register |
| `lab/families/` | The family generator: writes `system/SystemD.py` and its `config.json` from `system/family.toml` |
| `user_data/config.base.json` | Shared config: dry run, 1000 USD wallet, spot, static pair list |
| `user_data/exchanges/<name>.json` | Per-exchange overlay: name, pair whitelist, pricing quirks; no keys |
| `lab/healthcheck.py` | The image's Docker `HEALTHCHECK`: healthy when the bot API (:8080) or the site (:8000) answers; k8s ignores it and uses home-config's probes |
| `lab/crypto/bot.py` | Bot entrypoint: picks its roster row from the pod ordinal, refuses anything but key-less spot dry run and a non-base overlay (retired, tr-606), writes the API config, execs `freqtrade trade` through a GC-threshold wrapper (see Cohorts) |
| `lab/crypto/pairs.py`, `lab/crypto/universe.py` | By hand: a research venue's whitelist, its most traded pairs with history since 2022 and a volume floor then and now; `user_data/universe.json` records where each list came from and analysis and walk-forward copy it onto their run |
| `lab/futures/funding.py` | Daily job: funding rates and open interest for the okx and kucoin swaps into `funding_rates` and `open_interest` (see Price data) |
| `lab/market.py` | The one market contract every market implements: the `Venue`, `History` and `Orders` interfaces and their records, the cost model (per-venue event-contract fees, and `cost_bps` for stocks) and the fill model (depth-limited taker fills, settlement at resolution) that the backtest and paper stages share. Adapters: `lab/events/` for event contracts, `lab/sports/odds.py` for sportsbooks, `lab/stocks/paper.py` `AlpacaStocks` for stocks |
| `lab/events/`, `lab/events/markets.toml` | Event contracts, kept out of the Freqtrade runtime: read-only `lab/market.py` adapters for Kalshi, Polymarket US and global, PredictIt and Manifold (sportsbook odds are `lab/sports/odds.py`), the cross-venue linker (`links.py`: rules, LLM proposals, confirmation by resolution), the recorder (`lab/stages/recorder.py`), a 5-min job writing change-only quotes to MinIO parquet and market metadata to Postgres, its nightly compaction (`compact.py`: one object per venue and day), the history backfill (`history.py`: settled markets, price bars and Kalshi trades from before the recorder started), the backtester (`backtest.py`, with `lab/market.py` depth-limited taker fills, per-venue fees and settlement at resolution, scored through `metrics.py` and `confidence.py`), and the strategy families (`families.py`: favourite-longshot, base-rate calibration, cross-venue gaps, and a forward-only LLM forecaster), the paper league (`paper.py`: each variant the readiness gate passed trades paper money against the recorder's live books, watched by `lab/money/watcher.py`) and the order drills on the Kalshi demo exchange (`kalshi_trade.py`, demo hosts only) and on Manifold play money (`manifold_trade.py`); see `docs/markets.md`, Recorder, History, Backtest, Families, Paper league and Demo orders |
| `lab/futures/gate.py` | By hand, `python -m lab.futures.gate <userdir>` inside the image with `DATABASE_URL`: the futures gate. Backtests the `[gate] strategies` of `lab/futures/futures.toml` on okx swap candles (`research/bust.py`), takes each trade net of one venue's recorded `funding_rates` (only the trades that series covers, nothing guessed), cuts them into `window_days` windows with the newest `lockbox_windows` as the lockbox, and writes one `readiness` row per strategy per venue of `funding.py` `VENUES`, market `futures`, judged by the `lab/core/gates.toml` `[confidence]` gates. Not scheduled: rerun it by hand after a change to the gate or its strategies (first run 2026-12-07, docs/short-bust.md) |
| `lab/futures/paper.py`, `lab/futures/futures.toml` | The futures adapter of the one paper pass (`lab/stages/paper.py`): `python -m lab.futures.paper` runs one pass. One paper account per family variant (`funding`: short a swap whose recorded funding rate is high, long one whose rate is low, close after `hold_hours`) on the okx and kucoin swaps `lab/futures/funding.py` records; longs fill at the ask and shorts at the bid of the ccxt public ticker, each side pays `taker_bps`, and every recorded funding settlement while held is charged (a long pays the rate, a short receives it) into the order's profit. Accounts are `paper_accounts` venue `futures`, positions `paper_orders` with side `long` or `short`. Scheduled: `python -m lab run futures` runs `funding.py` and then this pass, once a day, so an account is marked daily (`[paper] max_mark_age_h` is its stale limit on the overview lane and the watcher). `/leagues#futures` is its scorecard. Paper only: nothing here can reach an order API |
| `lab/stocks/paper.py`, `lab/stocks/stocks.toml`, `lab/stages/paper.py` | The one paper pass (`stages/paper.py`: open and retire accounts, exits, entries, mark, decisions, one ledger) and its two adapters, `lab/events/paper.py` and `lab/stocks/paper.py`. The stock league: every 5 minutes, ETF paper accounts (trend and reversion families) enter at the ask and exit at the bid on Alpaca quotes read through `AlpacaStocks` (a `lab/market.py` venue), each order a `decisions` row (see Stocks) |
| `lab/money/broker.py`, `lab/money/broker.toml` | Broker accounts into `broker_balances`: the Alpaca paper balance and an order drill, and read-only reads of Robinhood Crypto, Fidelity through SnapTrade, and Kraken (see [platforms.md](docs/platforms.md#brokers-without-a-full-api)) |
| `lab/crypto/backfill.py` | Hourly job: price history for every exchange x pair x timeframe into `data/<exchange>/` on the lab PVC, and what it holds into `data_coverage` (see Price data) |
| `lab/crypto/listings.py` | Runs after the backfill: binanceus USDT pairs (TRADING and BREAK in `api/v3/exchangeInfo`) with each pair's window from its first and last 1h kline into `pair_windows`, the months each was listed into `pair_listings`, and every listed pair's candles into `data/binanceus/` and `data_coverage`: a delisted pair's whole window, a live one's from `UNIVERSE_FROM` at `UNIVERSE_TIMEFRAMES`, tail only once on disk, starting no series after `UNIVERSE_BUDGET_S` |
| `lab/crypto/survivorship.py` | The analysis job's first step: each binanceus strategy's newest tuned walk-forward folds rerun over the pairs `pair_listings` lists in the test month, delisted ones included, with their candle coverage, into `walkforward.survivorship` for the confidence survivorship gate |
| `lab/crypto/survivorship_bands.py` | By hand: splits a strategy's survivorship gap by each pair's median daily volume and a high-low spread estimate in the test month, and gives the gap again on fillable pairs only (`--rerun` for rows stored before the reruns kept pairs) |
| `lab/crypto/okx_listings.py` | Job `okx-listings`, run on its own (two archive files per id): OKX USDT spot ids from Tardis's okex metadata, ended ones included, each window from the first and last candle in OKX's monthly archive files, into `pair_windows` and `pair_listings` with exchange `okx`; ids with no archive file are counted in its log line |
| `lab/crypto/kucoin_listings.py` | Job `kucoin-listings`, run on its own: KuCoin USDT symbols from the `historical-data.kucoin.com` kline archive (daily zips, delisted ones included), each window from the first and last 1h candle, into `pair_windows` and `pair_listings` with exchange `kucoin` from 2023-01; `candles()` reads a series |
| `lab/crypto/analyze.py` | Nightly job: every strategy x exchange backtested in calendar-year chunks over the whole history, lookahead and recursive bias checks, then the derived tables (see The analysis) |
| `lab/core/grid.py` | The one grid expander the event-contract families share |
| `lab/crypto/walkforward.py` | Nightly job: hyperopt on the months before each whole month since the venue's first training span, then that unseen month backtested as is and tuned (see Walk-forward), split over `WF_SHARDS` pods |
| `lab/crypto/snapshot.py` | `publish`: the lab PVC's candle files to MinIO, content-addressed, with a manifest; `fetch`: the latest manifest's files to a pod's disk (for a named exchange, only its whitelist and informative series), so walk-forward pods run on any node (see Walk-forward, Candles) |
| `lab/crypto/reproduce.py` | Nightly step after the analysis: a random sample of cached chunks and folds run again and compared with what is stored (see Reproduce) |
| `lab/metrics.py` | Pure functions behind the derived tables: daily returns, Sharpe, Sortino, drawdown, block-bootstrap intervals, deflated Sharpe with effective trials, overfit probability (CSCV), trades still needed, Monte Carlo, BTC regimes (`regimes()`, the one labeler: trend up, down or flat, volatility terciles of the volatility seen so far, so a day's label never changes) |
| `lab/core/config.py`, `lab/core/gates.toml`, `lab/core/taxonomy.py`, `lab/core/roster.py` | Shared by every lane: `load_config` and `gate` over the shared thresholds (`[confidence]`, `[lockbox]`, `[risk]`, `[book]`, `[bankroll]`, `[live]`, `[watcher]`, `[diagnostics]` and the research sections the analysis reads), the signal taxonomy, and the roster rows (`Fetch` and `http_fetch`, the bot API client, are in `lab/core/api.py`). The nightly diagnostic bands are `[diagnostics]`. |
| `lab/crypto/confidence.py` | After each analysis and walk-forward: the score and gates that say whether the system's strategies (`lab/families/generate.py` `system_names()`) have earned real money, and the trial register (see Confidence) |
| `lab/crypto/families.toml` | By hand: each strategy class's method family (trend, mean-reversion, momentum and the rest) and data inputs |
| `lab/crypto/volatility.py` | After the derived tables: HAR against a 30-day mean and an EWMA as daily variance forecasts, scored by QLIKE on months before the lockbox. |
| `lab/crypto/variations.py` | After the volatility step: each EWMAC variation of the system (16:64, 32:128, 64:256) as its own daily would-have return series per venue in `variation_daily`, sized as the system sizes a position, before costs and without the inertia buffer, for the `/calendar` page. Not in `strategy_daily`, which the promotion steps read as the league. |
| `lab/crypto/book.py` | After the score: what each scored strategy might return beside holding BTC, and what each stage costs and can lose. |
| `lab/crypto/mixtures.py` | After the book: strategies run together (1/N, inverse volatility, HRP, each with or without a regime gate), weights and gates fit on earlier walk-forward months and scored on the next, every mixture a `trials` row, PBO across the set; "Running bots together" on `/book`. Spec space and budget: `lab/core/gates.toml` [mixtures]. |
| `lab/crypto/diagnostics.py` | Last step of each analysis: five checks per system strategy x venue x night (realised vol against the book target, mean absolute forecast near 10, turnover against the speed limit, a year's cost in SR against `[risk] max_cost_sr`, smallest position against the minimum order), written to `system_diagnostics`; report only, nothing refits from it |
| `lab/inputs/call_rules.py`, `lab/inputs/call_rules.toml` | Event-to-call rules: every 15 minutes, tagged feed-ingest items a rule matches become `who=rule` calls, each rule a registered trial (see Calls) |
| `lab/inputs/calls.py`, `lab/inputs/calls.toml` | Every trade idea before its outcome: `add` records a call (who, thesis, ticker, direction, entry close, horizons, benchmark), and the last analysis step scores it at each horizon from Alpaca daily closes (see Calls) |
| `lab/money/guard.py`, `lab/stages/live.py` | The one live door: `guard.refusals` (`GUARD_LIFTED`, stage caps, venue list, ready, the bankroll kill switch) is what every real-money start runs, whatever the engine. `stages/live.py` places through it for any `Orders` adapter, and `lab/crypto/bot.py` names its reasons when it refuses a config. See `docs/live.md` |
| `lab/crypto/live.py` | Live Freqtrade bot entry point: always refuses, nothing deploys it. Its config checks sit on `lab/money/guard.py`. See `docs/live.md` and the operator rules in `docs/operating-rules.md` |
| `lab/crypto/ingest.py` | Job run every 5 minutes: every bot's trades (closed and open) and a snapshot (profit, balance, dry-run flag, each open pair's newest candle time) into Postgres |
| `lab/money/watcher.py` | Daily loss watch: each bot's marked-to-market equity every 60 s into `watch`, and the kill drill. See Watcher |
| `lab/migrate.py`, `lab/migrations/` | Schema: numbered SQL files applied once each, in order, under an advisory lock; runs as the init container of every job |
| `lab/core/db.py` | The one Postgres connection: `DATABASE_URL`; `Reconnecting`, the walk-forward and analysis connection that outlives a Postgres restart or a dropped connection, and `atomically()`, which reruns a whole write transaction on a fresh one |
| `lab/core/util.py` | `utc()`, any timestamp (epoch ms, ISO string, datetime) as UTC, and `finite()`, NaN and infinity as null before Postgres or jsonb |
| `lab/core/consts.py` | Constants two or more lab modules share: `UTC`, `EASTERN`, `REPO_ENV` (the `REPO` variable or `/repo`) and `REPO_ROOT` (this checkout), `RESULTS`, `USER_DATA`, `ROSTER`, `API_PORT`, `SHARD`, `TRAIN_DAYS`, `BASE`, `QUOTE`, `SOURCE`, `CCXT_ID`; a module imports a name instead of re-declaring it (stdlib only) |
| `web/` | The site (`/accounts` lists every venue in `web/venues.toml` as connected or with the step that connects it): FastAPI and Jinja, read-only, Forgejo sign-in (`web/auth.py`), site and exporter SQL (`web/queries.py`), server-drawn SVG charts (`web/charts.py`), htmx (`web/static/htmx.min.js`, 2.0.4) for the one polled table; the shell (tokens, fonts, grouped sidebar, phone menu) is the dotfiles web-kit, pinned in `web/kit.lock` and fetched into `web/static/kit/` by the dotfiles `fetch-kit.py` (the Dockerfile runs it; local dev: `python ~/.dotfiles/.local/src/web-kit/fetch-kit.py web/kit.lock web/static/kit` once), tabs grouped Now, Evidence and Pipeline in `web/nav.py`; pages Today (`/today?day=`), History (`/history?from=&to=&by=` with repeatable `source`, `venue`, `family`, `account` filters: the paper ledger over any UTC range, grouped by day, week, month or category, totals beside the previous period; `web/history.py` is the one definition both read), Overview, Live (every bot's open positions, re-fetched every 30s), bot detail, Strategies, strategy detail, Walk-forward, Calendar (`/calendar?exchange=&month=YYYY-MM`: a Monday-first UTC month grid of signed daily system returns, with climate, EWMAC variation returns from `variation_daily` and compounded month-to-date return in each day's expandable detail; missing and future days are labelled), Confidence, Book, Markets (`/markets`, `/links`, `/markets/book`), Accounts (every broker balance, watch-only wallet and the watcher kill-switch state, read only), Guide, Data, Runs; `/guide` is the reading order (see The site) |
| `lab/tests/` | pytest; the DB tests need `DATABASE_URL` pointing at a throwaway database |
| `Dockerfile`, `lab/requirements.txt`, `lab/requirements.lock` | The `trader` image. `requirements.txt` names the top-level pins; the image installs only `requirements.lock`, every added package by hash |
| `ci/lock_requirements.sh` | Rewrites `lab/requirements.lock` against the base image; run it after editing `lab/requirements.txt` or bumping the base digest (needs docker and uv) |
| `.github/workflows/image.yml` | CI: build, migrate twice, tests, every strategy loads; on master also push to GHCR and open and merge the home-config digest-bump PR. See CI |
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

A quick analysis of two strategies: run a backfill into the mounted `/lab` first (below), then `python lab/migrate.py && python lab/crypto/analyze.py` in the test container with `-e LAB_RESULTS=/lab -e ANALYZE_EXCHANGES=binanceus -e REGIME_EXCHANGE=binanceus -e "ANALYZE_STRATEGIES=Strategy001 SampleStrategy"`. It reads which candles exist from `data_coverage`, so the backfill has to write there too. A venue x timeframe is analyzed only once every whitelisted pair has been backfilled to its oldest candle, so a venue mid-backfill (okx's first pass) is skipped with `not fully backfilled` instead of caching years run on a few pairs. Two strategies over about a year of binanceus data took under a minute.

Analysis knobs (env): `ANALYZE_EXCHANGES` (`binanceus coinbase`), `ANALYZE_STRATEGIES` (empty means all), `ANALYZE_WORKERS` (at most 6 backtests at once), `ANALYZE_MEMORY_GB` (10: the estimated memory of the tasks in flight together; keep it 2 GB under the pod limit), `BIAS_EXCHANGE` (`binanceus`), `LOOKAHEAD_DAYS` (120), `RECURSIVE_DAYS` (30), `REGIME_EXCHANGE` (`coinbase`, the longest BTC history), `CHUNK_TIMEOUT` (3600 s), `ANALYZE_BUDGET_S` (0: no limit; seconds from the Job's first shard start after which no backtest, bias check or drift backtest starts, so the run still derives and records with `chunks_left`; keep it under the job's deadline by `CHUNK_TIMEOUT` plus the derive and post steps).

Backfill knobs (env): `BACKFILL_EXCHANGES` (`binanceus coinbase kraken`), `TIMEFRAMES` (`1m 5m 15m 30m 1h 4h 1d`, each capped at what the exchange offers), `FORWARD_EXCHANGES` (`kraken`), `PREPEND_FROM` (`20150101`), `PREPEND_FLOORS` (`1m=20240101`: space-separated `<timeframe>=<date>` pairs, the oldest candle a timeframe is prepended to), `HALT_DAYS` (`7`: a run of flat, zero-volume candles at least this long is a suspended market the exchange padded, and is dropped), `LAB_RESULTS` (`/lab`). For a quick local run, add `-e TIMEFRAMES='4h 1d' -v "$HOME/.cache/trader-lab:/lab"` to the test container and run `python lab/crypto/backfill.py`.

The listings summary splits work deferred by `UNIVERSE_BUDGET_S` into `first-fill left` (files that have not reached the requested start) and `tail left` (files that reach the start but need newer candles). `0 first-fill left` with a positive `tail left` means the initial fill is done for the deferred series; tail refreshes remain for the next run. Check `ok` for fetch failures separately.

## CI

`.github/workflows/image.yml` runs on every pull request and on each push to master. `secrets` runs gitleaks v8.28.0 over the commits the PR or push adds and fails on any finding. It does not scan all history: one full scan on 2026-11-06 found 801 hits in 94 commits, all freqtrade API JWTs in logs committed in 2023-2025 and an old `jwt_secret_key` and `ws_token` in old config files, none of them still in HEAD. To repeat that scan:

```sh
docker run --rm -v "$PWD:/repo:ro" zricethezav/gitleaks:v8.28.0 git /repo --redact --no-banner
```

`quality` sets up uv and runs `npm run typecheck` and `npm run lint`, the same commands a local run uses: each first syncs `.venv-checks` (gitignored, Python 3.12) from the hash-pinned `lab/requirements-dev.lock` (generated from `lab/requirements-dev.txt` by `ci/lock_requirements.sh`) with `uv pip sync --require-hashes`. [package.json](package.json) is a private command manifest with no Node dependencies; Python remains the runtime. [pyproject.toml](pyproject.toml) owns the initial mypy module scope and Ruff rule selection; [standards](docs/standards.md) explains their limits. The image test job reads `scripts.test` from the same manifest and executes it inside the Python image, after migrations.

`copies` runs only on a pull request. It runs jscpd 5.4.3 (pinned by sha256) with [.jscpd.json](.jscpd.json) over the PR's merge base and over the PR, and fails on any clone that only the PR has, so copies that already exist pass. If a copy has to stay, put it between `# jscpd:ignore-start` and `# jscpd:ignore-end`. Branch protection on master requires `secrets`, `quality`, `copies`, and the four `test` shards, with admins included.

Static checks need only uv and npm on the machine; no Python package has to be installed first:

```sh
npm run typecheck
npm run lint
```

`npm test` runs pytest using the active Python environment. The Docker commands under [Run locally](#run-locally) supply the runtime dependencies and disposable database for the full suite. An unset `DATABASE_URL` skips database tests.

`secrets` and the migrate-and-test step each stop after 10 minutes (`timeout-minutes`), so a hung test fails the run instead of holding a runner for six hours. `test` is 4 parallel shards (`TEST_SHARD` and `TEST_SHARDS` in `lab/tests/conftest.py` keep every 4th collected test; the suite took 395 to 596s as one job against its 10-minute guard). Each shard builds the image, runs the migrations twice and its tests against its own Postgres 17 service; the second run must report `0 new`, which proves a migration applies once and a rerun is a no-op:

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

`publish` runs only on a push to master, after `secrets`, `quality` and `test` pass, and pushes `trader` to GHCR as `sha-<7>` and `latest`.

`bump-home-config` then runs `ci/bump_home_config.py`: it sets the `trader` digest in home-config `apps/freqtrade/kustomization.yaml` (`images:`) to the one just pushed, opens that change on Forgejo as PR `trader-sha-<7>` through the public API at git.kennethblack.me, closes the older open `trader-sha-*` PRs it supersedes, then squash-merges its own once Forgejo lets it: home-config's master branch protection requires its PR checks (about 90 s), and the merge call's 405 until then is retried for up to 15 min, as is a merge-step call that times out, drops or gets a 5xx. That merge is the deploy: Flux rolls the bots onto the new digest. A bump that cannot merge fails the job and stays open for a person. It skips when master has already moved past the commit (the newer build opens the bump) and warns and skips when the repo secret `FORGEJO_DEPLOY_TOKEN` is unset. That secret is a Forgejo token with write on home-config, the same one the Forgejo deploy workflows use:

```sh
gh secret set FORGEJO_DEPLOY_TOKEN -R Kblack0610/freqtrade_trading_attempt --body "$(rbw get forgejo_deploy)"
```

## The analysis

`lab/crypto/analyze.py` runs nightly and is incremental:

- **Chunks.** Each strategy x exchange is backtested per past calendar year, from the first year with candles, then per month of the current year up to today, each chunk from the same 1000 USD wallet. A chunk is keyed by the strategy file's hash, both config files, the freqtrade version, its dates and a digest of its year's or month's candles, so a past year or month runs once and is cached; a normal night redoes only the current month. On January 1 the year just ended runs again as one chunk, and storing a chunk deletes every stored chunk of the series it overlaps, so no day is counted twice. A trade still open at a chunk's end is closed there, so the current year has a forced close at each month end. Changing a strategy or a config reruns all of its years. A failed chunk is retried on the next two nights, then left failed until its key changes. A run is marked failed when more than 10% of its chunks fail.
- **Trades.** Every backtest trade is stored (`backtest_trades`), so every metric is recomputed from trades, never copied from freqtrade's summary.
- **Bias.** `lookahead-analysis` on `LOOKAHEAD_DAYS` of binanceus and `recursive-analysis` on `RECURSIVE_DAYS`, rerun when the file changes. Lookahead bias means the backtest saw the future: the strategy ranks last and is never suggested. Recursive bias means an indicator still moves at the strategy's own startup candle count; it is shown as a warning, because the indicator may not feed a signal. A check freqtrade refuses (for example a startup candle count of 0) is stored as "not checked" with freqtrade's reason and retried weekly.
- **Windows.** The chunks are chained into one daily return series per strategy x exchange, then measured over the last 30, 90, 180 and 365 days and the whole history: return, CAGR, Sharpe with a 90% block-bootstrap interval, deflated Sharpe, Sortino, Calmar, sample skew of daily wallet returns (including days with no trades), max drawdown, profit factor, expectancy with its interval, win rate, exposure and the share of months up.
- **Fees.** Each window also has the per-trade edge before fees (close over open, since research trades spot and long only) with its own 90% interval, and the mean round-trip fee a trade paid. A venue whose round-trip fee is below the low end of that interval keeps the edge. The Strategies page has a fees-by-venue table counting the strategies with an edge before and after fees. Backtests use each exchange's retail taker fee: binanceus is about 0.2% a round trip, coinbase about 2.4% (1.2% a side), which is why every coinbase backtest ends close to ruin. More coinbase pairs would add compute and no information; research scale goes to the cheap venues.
- **Real fees.** Each `user_data/exchanges/*.json` sets `fee`: the venue's entry-tier taker fee plus 0.05% slippage per side (binanceus 0.02%, kraken 0.80%, coinbase 0.90%; checked 2026-11, the coinbase tier from a search snippet only). Freqtrade uses it in backtests and dry runs, and without it falls back to ccxt's stale defaults, which understated kraken about fivefold. The 0.05% is a guess until live fills can measure it. Update it when a schedule changes: that reruns every chunk. Dry-run trades closed before 2026-11-05 carry the old fee, so drift on them is overstated.
- **Worst open.** Returns and drawdown are realized on close, so a strategy that sits on its losers looks perfect until a stop hits: UniversalMACD's exit signal can never fire, and it showed 0% drawdown over 180 days against 75% over its whole history. Worst open is the deepest any trade went against its entry, from the candle lows it lived through.
- **Over hold.** Each window compares the strategy with holding BTC with the same share of capital: daily return less capital share times BTC's daily return (Coinbase closes), annualised, with a 90% block-bootstrap interval. Capital share is each trade's stake over its chunk's starting wallet, weighted by time held, so one open trade of three counts as a third. A long-only strategy that only rode the market scores about zero. Most strategies trade alts, so this measures against the market leader, not against their own pairs.
- **Deflated Sharpe** is the probability that a Sharpe beats the best one luck alone would give across every strategy tried in that window: the expected best of that many strategies with a true Sharpe of zero, whose estimates vary only by sampling noise. It does not use the spread of the strategies' own Sharpes, which is mostly fee drag and would set the bar near an annualized 10. With 89 strategy x exchange series over a year, the bar is about an annualized 2.5, so a raw Sharpe of 1 is not evidence; a DSR near 1 is. The number of strategies is the effective count: the participation ratio of the eigenvalues of the correlation matrix of their daily returns, (sum l)^2 / sum l^2. Independent series count once each and copies count once together, so the same strategy on five venues, or five near-copies, no longer raise the bar five times. `trials_raw` keeps the plain count.
- **Overfit.** The probability of backtest overfitting, per exchange and window of 90 days or more (`overfit`), by combinatorially symmetric cross-validation (Bailey, Borwein, Lopez de Prado and Zhu): the days of every strategy tested there split into 16 blocks, and each of the 12,870 ways to take half of them in sample asks whether the in-sample best strategy lands below the median on the other half. Near 0 means the best backtest there tends to stay good; above 0.5 means picking it is worse than picking at random. A strategy needs 90% of the window's days to be ranked; its missing days count as flat.
- **Trades still needed.** Per window, (1.645 x per-trade spread / mean per trade)^2 less the trades so far: how many more trades the low end of the 90% interval needs to clear zero if the mean and spread hold. Empty when the mean is not positive, since no sample size gets there. At a per-trade spread of 4.9%, an edge of +0.5% needs about 260 trades, +0.2% about 1,600 and +0.1% about 6,500.
- **Estimates.** A seeded block bootstrap (10-day blocks, 5000 paths) of the last 365 days gives 30 and 90-day return bands (p10, p50, p90), the chance of a loss and the expected worst drawdown. Same data, same bands. It needs at least 180 days.
- **Regimes.** Every day gets a BTC trend (up, down or flat, with a 5% band around its 200-day mean) and a volatility third (30-day realized volatility against expanding history, after 90 days), and the strategy page splits returns by both.
- **Drift.** Each league bot's strategy is backtested on its own exchange from the bot's start to now, with the bot's config, and set against its dry-run trades (`drift`). An entry matches when the backtest entered the same pair within one candle; the gap is live minus backtest profit per trade over trades closed on both sides. A low match rate says the backtest does not model what the bot does (startup candles, data gaps, a different pairlist); a steady negative gap is fill or fee error the backtests leave out. It needs weeks of trades to mean anything. Each bot page has the comparison. `reconcile` keeps the same match trade by trade, split the way implementation shortfall splits it (Perold): entry delay, price paid over the backtest's, fee, and the fills the bot missed (`bt_only`).
- **Correlations.** Each strategy's daily returns against every strategy the league runs on that exchange, over the last 365 days; near 1 means it would only duplicate a bot already running.

The leaderboard ranks by the low end of the Sharpe interval, so a strategy has to look good on its unlucky draw. Rows under 20 trades sink, and lookahead-biased rows go last. A bot reaches a pod only as a person's roster edit (Cohorts).

## Walk-forward

A backtest of a strategy as it is says nothing about tuning it, and hyperopt's best result on a span is fitted to that span. `lab/crypto/walkforward.py` runs nightly to measure how much of hyperopt's gain survives on data it never saw: Each test-month trade, dated and purged, is also kept in `walkforward_trades` (variant `base` or `tuned`), with `walkforward_daily` summing profit ratio per UTC close day: the dated out-of-sample series.

- **Candidates.** The pre-registered strategies, then the live bots' strategies, then the best 365-day expectancy low end on each venue in `WF_EXCHANGES`, taking one venue's next best after another, all loadable and lookahead-clean, up to `WF_LIMIT`. coinbase is not a walk-forward venue: its 2.4% round trip leaves nothing to tune. A strategy in `lab/core/gates.toml` `[preregistered]` comes first whatever its rank, walks on its listed venues as well as `WF_EXCHANGES`, and is never tuned: each fold runs the parameter defaults its source declares, so its whole walk is one parameter set in the trial register (BtcTrend200, the real-money candidate, tr-8 P3).
- **Venues.** Every candidate runs on every venue in `WF_EXCHANGES`, one fold row per venue, once that venue's candles for its timeframe are fully backfilled (the same coverage guard as the analysis). A fold whose training span starts before the venue's first candle is skipped, and the run's `skipped` list says why.
- **Memory.** Folds share `WF_MEMORY_GB` by their estimated size (training days plus a month of candles across the venue's pairs, at twice a backtest's load), so a 22-pair venue does not start ten hyperopts at once.
- **Folds.** For each whole calendar month before the lockbox whose `WF_TRAIN_DAYS` training span starts on or after the venue's first candle (about 60 to 80 months on venues with candles from 2019; `WF_FOLDS` caps it to the newest few), hyperopt tunes the strategy on the `WF_TRAIN_DAYS` before it (`--spaces default`: ROI, stoploss, trailing, max open trades and any declared buy and sell parameters) with a random state seeded by strategy and month, so a rerun gives the same answer. Then the month is backtested as is and with the tuned parameters, and the training span is backtested with them too (in sample). Every per-trade profit ratio is kept.
- **Purge and embargo.** Training stops `WF_EMBARGO_DAYS` short of the test month, so no training trade is still open when the test begins. A trade the backtest force-closes at the end of a span (the training span or the month) straddles a fold boundary and is dropped from that span's trades and return. Changing the embargo reruns every fold.
- **Shards.** The job is an Indexed Job of `WF_SHARDS` pods, each running the strategy x venue pairs that hash to its index (`JOB_COMPLETION_INDEX`), so the pods plan the same split without talking. Each records a `walkforward_shard` run row named `WF_JOB#index`; the last to finish, under a Postgres advisory lock, runs the post steps (confidence, book, mixtures) once and records the night's `walkforward` row with the shards' counts summed. A shard killed before it records leaves the night without that row, and its folds run the next night.
- **Candles.** The pods run on any amd64 node, so they do not mount the lab PVC: an init container runs `lab/crypto/snapshot.py fetch` to copy the latest candle snapshot from MinIO to the pod's disk. `lab/crypto/snapshot.py publish` (CronJob `freqtrade-candles-publish`, 00:45, on the PVC's node) uploads each changed candle file by its sha256 plus a manifest and keeps two manifests. The copy is byte for byte, so the fold cache keys do not change.
- **Isolation.** Hyperopt works on a copy of the strategy's folder in a temporary userdir, because it writes its params file next to the strategy, where every nightly backtest would load it.
- **Cache.** A fold is keyed by the strategy file, both configs, the freqtrade version, its dates, the hyperopt settings and a digest of its candles from training start to test end, so a normal night skips stored folds, and a changed file reruns all of that strategy's months. Failures retry like analysis chunks; a month freqtrade has nothing to run in (no candles, none left after the warm-up, or a warm-up the venue refuses) is stored once. A fold where no epoch reached `WF_MIN_TRADES` training trades is kept, untuned, with that as its note.
- **Reading it.** The Walk-forward page pools each strategy's months: how many the tuned parameters beat, the per-trade profit as is and tuned with 90% bootstrap intervals, and walk-forward efficiency, the tuned return per day out of sample over the same in sample. Near 1 the tuning carries over; near 0 or below, hyperopt fitted noise. The strategy page has the months one by one.

| Env | Default | What it is |
|---|---|---|
| `WF_EXCHANGES` | `binanceus` | Space-separated venues folds run on |
| `WF_FOLDS` | `0` | Test months, the newest whole ones; 0 reaches back to each venue's first `WF_TRAIN_DAYS` of candles |
| `WF_TRAIN_DAYS` | `180` | Training span before each test month |
| `WF_EMBARGO_DAYS` | `7` | Days between the end of training and the test month; longer than any trade's hold |
| `WF_EPOCHS` | `150` | Hyperopt epochs per fold |
| `WF_EPOCHS_ROI` | `60` | Hyperopt epochs for a strategy with no parameters of its own (ROI and stoploss only) |
| `WF_EARLY_STOP` | `40` | Stop hyperopt after this many epochs without a better loss; 0 turns it off, and freqtrade raises a value under 20 to 20 |
| `WF_SAMPLERS` | `NSGAIIISampler TPESampler` | Optuna sampler arms; each fold takes one by its seed (the A/B in the run report's `arms`) |
| `WF_LOSS` | `SharpeHyperOptLossDaily` | Hyperopt loss |
| `WF_MIN_TRADES` | `10` | Training trades an epoch needs to count |
| `WF_LIMIT` | `16` | Candidates per run |
| `WF_WORKERS` | `6` | Folds at once; each hyperopt runs on one core (`-j 1`) |
| `WF_TIMEOUT` | `10800` | Seconds before one hyperopt is stopped; the fold keeps the best epoch it saved, and fails only with none |
| `WF_BUDGET_S` | `0` | Seconds after which a run starts no more folds (0: no limit). Keep it under the job's deadline by `WF_TIMEOUT` plus the post steps; the run records `folds_left` and the next one carries on by cache key |
| `WF_MEMORY_GB` | `10` | Estimated memory the folds running at once may hold |
| `WF_STRATEGIES` | all | Space-separated names to limit a run to |

## Reproduce

A cached result is trusted because its key still matches, which holds only if the same inputs give the same output. `lab/crypto/reproduce.py` checks that every night, as the last step of the analysis job: it takes `REPRO_CHUNKS` (3) backtest chunks and `REPRO_FOLDS` (1) walk-forward folds at random among those whose stored cache key equals the key their inputs give now, runs them again, and compares trades and final balance (chunks) or tuned parameters and trade counts and returns (folds). Both keys also carry the whitelist pairs a run leaves out because the venue no longer lists them (`analyze.dropped_pairs`: freqtrade's own `PairListManager` over the venue's live markets, loaded once a run), so a delisting such as KuCoin's XMR/USDT on 2026-11-30 reruns that venue's results instead of serving ones made with the pair; a venue that drops nothing keeps its keys, and one whose markets cannot load is skipped for the night (tr-503). Its `runs` row (kind `reproduce`) lists each result and any difference; the exporter publishes `trader_repro_checked` and `trader_repro_mismatch`, and home-config alerts `TraderReproMismatch` on any mismatch. A rerun that fails makes the run fail (`TraderRunFailed`) without counting as checked.

Every chunk and fold also stores its provenance: `revision` (the commit the image was built from; GHCR tags it `sha-<7>`, which names the digest home-config pinned), `config_digest`, `candles` (the digest in its key) and, for a fold, its hyperopt `seed`. `lab/tests/test_golden.py` is the proof underneath: one strategy backtested twice on fixed candles gives the same trades byte for byte, and one changed candle changes its digest, the trades, and what the reproduce check reports.

## Stress gates

Confidence requires seven stress checks. A slippage sweep subtracts each additional round-trip cost in `[confidence] slippage_sweep` from the out-of-sample expectancy interval. Trade reordering must stay inside the hard stop at Stage 1 stake; pair holdout must remain positive without the most profitable pair, using tuned walk-forward trades before the lockbox; venue agreement requires positive tuned expectancy on at least two venues. These reuse trades and add no trials.

`lab/crypto/robustness.py` also replays each tuned walk-forward test month with delayed entry signals, one numeric buy/sell parameter nudged at a time in both directions, and `--timeframe-detail` using `[confidence] detail_timeframe` candles. The detail replay runs in `detail_chunk_days` pieces joined into one result (balances compounded, trades cut at inner boundaries kept as `boundary_exit` and counted in `boundary_exits`), each piece holding its own share of `WF_MEMORY_GB` while the fold's hyperopt hold is released. Each scenario pools its own months and needs at least `min_member_trades` trades with its bootstrap expectancy interval low above zero. Scenarios never tune on the test month. Missing, failed, unsupported, stale or empty evidence blocks readiness; a valid baseline remains usable for scoring. Strategies without numeric buy/sell parameters cannot clear parameter nudges. A requested nudge outside declared bounds or decimal precision also blocks the gate; values are never clamped back to the baseline. A strategy at or below the detail timeframe cannot clear the detail gate with that setting.

Timeframe detail runs inside every fold. Entry delay and parameter nudges run in a second pass after the folds, only for strategy x venue pairs that pass every gate in `[confidence] replay_after`; any other pair reads them as "not run: other gates not cleared" and failing (`lab/crypto/walkforward.py` `replay_folds`). Walk-forward stores scenarios in `walkforward.robustness`; their specification and tuned parameters enter the persistent trial register. Its cache includes the experiment settings, the `robustness.IMPLEMENTATION` version (change it when an edit changes a scenario's result; `test_robustness.py` pins the scenario code) and finer-candle digests, so existing folds rerun through the normal budget. The confidence page displays every gate and its evidence. To populate the new evidence, run the usual walk-forward job with finer candles present for every whitelisted pair over the test months, then rescore confidence. No gate authorizes a bot or changes live-entry controls.

The survivorship gate tests whether an edge survives the pairs a venue listed at the time rather than today's liquid survivors (`lab/crypto/pairs.py`, provenance in `lab/crypto/universe.py`). On each venue in `[confidence] survivorship_venues` (binanceus today; okx and kucoin follow), `lab/crypto/survivorship.py` reruns each strategy's newest `survivorship_folds` tuned folds over the USDT pairs `pair_listings` lists in the test month, delisted ones included (`StaticPairList` `allow_inactive`), keeping the force exit of a pair whose candles end inside the month. The gate passes when every one of those folds was rerun, the candles cover `survivorship_min_coverage` of what the listed pairs should hold, the reruns pool `min_member_trades`, and their interval low is above zero; its value names the gap between the reruns' mean a trade and the same folds' on the whitelist. A fold under the coverage bar records its coverage without a backtest. Strategies whose files are absent from the image are counted in one log line and left out. Stored backtest failures retry on the next run; coverage skips stay cached until their candles or settings change. A venue with no point-in-time universe fails as not tested. Knob: `SURVIVORSHIP_BUDGET_S` (3600: no rerun starts after it; the rest run next night). A fold reruns when its walk-forward result changes (`walkforward.store` clears it), its universe's candles change, or the settings do (`lab/tests/test_survivorship.py`, `lab/tests/test_confidence.py`). A pass is not evidence of edge until its gap holds on liquid pairs: the first binanceus passes came from pairs under 10k USDT a day ([docs/survivorship-bands.md](docs/survivorship-bands.md), `lab/crypto/survivorship_bands.py`).

| Symptom | Check and action |
|---|---|
| Survivorship says `N reruns failed: exit 1: Fatal exception!` | The strategy raised on a pair with a few candles (listed or delisted inside the test month), which the whitelist never feeds it. Read the error in `walkforward.survivorship`, reproduce it with a short frame as `lab/tests/test_short_history.py` does, and guard the strategy (ReinforcedAverageStrategy's 1-bar `resampled_merge`, tr-583). |
| Survivorship reports `Impossible to load Strategy` for a retired strategy | Deploy the current planner: it leaves out files absent from the image and retries stored backtest failures for strategies still present. Do not restore retired files. |
| Survivorship stays under the coverage bar on a 1m strategy | Expected: `UNIVERSE_TIMEFRAMES` leaves out 1m, so BinHV45, Scalp, SmoothScalp and ReinforcedSmoothScalp cover about 5% and are not rerun. |
| Entry delay, parameter nudges or timeframe detail says missing evidence | Run walk-forward after migration 038; older folds have no scenario evidence. |
| Timeframe detail cannot run | Backfill the configured smaller timeframe for every venue pair and test month, then rerun walk-forward. |
| Parameter nudge is unsupported | Inspect the strategy's tuned buy/sell parameters and declared bounds; unsupported experiments block readiness. |


## Book

`lab/crypto/book.py` runs after the score (alone: `python lab/crypto/book.py`) and rebuilds `book`, shown at `/book`, and `book_stops`: for each strategy and stage, the share of its 12-month paths that fall from peak by [book] hard_stop (not shown yet), and `book_days`: for each strategy and stage, the share of its tuned out-of-sample calendar days before the lockbox, zero where it did not trade, whose return scaled by stake x max_open / capital reaches -[watcher] day_loss (a count, not a bootstrap; not shown yet). It also rebuilds `book_edge`, each scored strategy's Kelly inputs: mu, 12 x its mean tuned monthly return; years, its fold months / 12; sigma, the annualized volatility of the equal-weight [book] kelly_basket from `REGIME_EXCHANGE` 1d closes (NULL with no closes). Each scored strategy with enough walk-forward months gets a 5th, 50th and 95th percentile return over 1 and 5 years, from a block bootstrap of its out-of-sample monthly wallet returns, and the same for BTC over those months. With no score there is no number: the page says there is not enough evidence. The ranges assume the tested months repeat, so a short basis makes a 5-year range look firmer than it is. The page also lists each stage's capital, what it can lose at each limit, its quarter-Kelly ceiling from the `book_edge` row of the board's top strategy (unknown without one), and its running costs, from `lab/core/gates.toml` [book].

`lab/crypto/mixtures.py` runs after the book (alone: `python -m lab.crypto.mixtures`) and rebuilds `mixtures` and `mixture_daily`. A mixture is a set of sleeves (one strategy on one exchange, its daily return the walk-forward test months' trades from `walkforward_daily`), a weighting (1/N, inverse volatility, or hierarchical risk parity) and an optional regime gate, which keeps a sleeve in cash on days whose climate lost it money in training. For each month the sleeves share, after the first `min_train_months`, weights and gates are fit on the months before it and scored on it; `fit()` refuses a training day inside the month it sizes. Each mixture is a `trials` row (strategy `mixture`, variant the md5 of its spec), so every spec searched raises the deflated Sharpe bar, and the overfit probability is computed across the set. The specs come in a fixed order cut at `budget`, with sleeves sorted inside each spec and combinations taken over the sorted pool, so a rerun on the same pool, or one where two sleeves swap rank, adds no trials (only the baseline follows rank). The 1/N mixture of the best-scored pool members, ungated, is the baseline. Markets backtests store no dated returns yet, so they cannot be sleeves until they do.

Analysis also fills `benchmarks` from the regime venue's daily closes: holding BTC, holding BTC and ETH, monthly DCA into BTC, and BTC only above its 200-day mean, each over the last 1, 3 and 5 years and the whole shared history. Tax rates there are guesses, in config.

Analysis also scores a volatility forecast (`lab/crypto/volatility.py`, knobs in `lab/core/gates.toml` [volatility]): per analysis venue and whitelisted pair, daily realized variance from 5m candles, forecast the day before by HAR (log variance on its 1, 7 and 30-day means, refit each month on the days before it) and by two plain baselines, a 30-day mean and an EWMA. Each is scored by QLIKE on every month before the lockbox into `vol_scores`; `vol_verdict` says per venue whether HAR beats both, by a block-bootstrap interval on the daily QLIKE difference that has to sit below zero. `/book` shows the verdict.

`vol_forecasts` keeps each daily HAR forecast and a monthly eligibility flag: before the month starts, at least `[volatility] target_min_score_days` prior scored days must beat both baselines by the same interval test. The study sizes nothing: every sleeve sizes by `lab/core/risk.py` `ewma_vol` (Ch10, App D: EWMA of squared daily returns, look-back 36) against the one book target, `book_vol_target` from `[risk]`.

## Nightly schedule

Walk-forward (01:00 UTC) adds folds it has not stored and analysis (02:45) rescores everything: confidence, book, mixtures, calls, then the diagnostics. The jobs can overlap; each scores the folds available at its own finish, so analysis can publish before that night's new folds arrive. Nothing files board rows or opens roster PRs: a bot joins the league only as a person's roster edit, and `trials` counts every venue the system tries (see Confidence).

## Confidence

`lab/crypto/confidence.py` runs after analysis (alone: `python lab/crypto/confidence.py`) and rebuilds the `crypto` rows of `readiness` (lab/core/readiness.py, the one writer), one per strategy and exchange, shown on `/confidence`. It gates only the system's strategies (`lab/families/generate.py` `system_names()`); every walk-forward result still forms the population the score shrinks toward. It is advice: nothing here touches a bot, and `lab/crypto/bot.py` still refuses real money.

- **Score**: 100 x P(true net expectancy per trade > 0). Each strategy's pooled tuned walk-forward trades, shrunk toward every strategy walk-forward has tried. The population mean is capped at zero, so a rising market does not lift everyone. No score below 20 strategies with 30 trades each. Until then `/confidence` and `/book` show how many count so far and each strategy's raw out-of-sample average per trade, marked unscored.
- **Ready**: every gate passes and the score is at least 90. A failed gate shows as "not ready: <gate>" whatever the score. Ready means worth a small capped experiment, not safe. The whole bar for real money (3 years out of sample, 90 days on paper, one rule on Kraken BTC/USD, $500 ceiling, $25 stake) is [The real-money bar](docs/pipeline.md#the-real-money-bar); it admits nothing today.
- **Gates**, thresholds in `lab/core/gates.toml` [confidence]: bias, costs at the venue's configured fee, 250 out-of-sample trades, expectancy interval low above zero, deflated Sharpe, overfit probability, minimum backtest length (the tuned out-of-sample years must reach `min_btl_ratio` x 2 ln(N) / SR^2, Bailey et al 2014 theorem 3.1, N the register's size and SR the annualized Sharpe of those days), months positive, BTC regime spread, excess over hold, worst open loss, cost stress, drift, dry run length (90 days), not decayed, score.
- **Out of sample** means the tuned returns, months hyperopt never saw. So the score speaks for tuning monthly and trading the next month, not for the file as it stands, and candidates were chosen on a trailing year that overlaps those months.
- **Lockbox**: months from `[lockbox] start` on stay out of walk-forward, retune, the score, the book and mixtures; a fold stored before the box existed is dropped by every reader (`test_no_reader_takes_a_stored_fold_whose_test_month_is_in_the_lockbox`). The date is fixed, so the box grows until a strategy clears everything else. Then it gets one look: a PR moves the date, and a migration in that PR adds the look to `trials`. Two limits: `strategy_windows` still covers those months, so the gates reading it (overfit, excess over hold) have seen them, and the candidates were chosen on a trailing year that overlaps the box. Folds stored before the lockbox stay on `/walkforward`.
- **Decay test**: retiring is separate from the hard stop. The hard stop (`[book] hard_stop`, `lab/money/watcher.py`) acts on capital falling from its peak and pauses a bot; the decay test asks whether live trades are still drawn from what walk-forward measured. It is a one-sided CUSUM (Page 1954) of the log-likelihood ratio, per live closed trade in close order, of "mean is zero" against "mean is the low end of the out-of-sample 95% interval", with the pooled out-of-sample standard deviation. It floors at zero, so old good trades bank nothing, and alarms at ln(`decay_false_alarm_trades`) (Lorden's bound: if the edge is at least that low end, a false alarm takes that many trades on average). One bad week cannot cross it; a sustained run below the low end does. A crossing is the "not decayed" gate failing; nothing is tested for a strategy with no positive low end or no live trade. A deep drawdown inside the strategy's out-of-sample range does not retire it.
- **Stop rule**, written before the Saturday 2026-11-07 run: if no strategy reaches ready after that run and the remaining stress tests, the recommendation is core hold only and the live work ends. Results do not move a threshold afterwards.
- **Trial register**: `trials` (`lab/core/risk.py` `trial_count`, one count for every lane; crypto counts every venue except `confidence.other_lanes()`) counts every strategy, exchange and tuned parameter set ever tried, and keeps a row when its strategy goes, so the bar never falls. The deflated Sharpe uses that count at the window's effective share.

## Calls

Signal categories live in `lab/crypto/families.toml`: `[signal_sources]` names the allowed origins, `[family_categories]` classifies every crypto method family and `[market_categories]` classifies the event-contract families. `inputs` remains a data dependency, each one an entry of the inputs registry `lab/inputs/inputs.toml` (docs/markets.md, Inputs). Crypto horizons are strategy exits (measured holding periods stay in the diversity archive); event contracts hold to resolution, and calls carry their own session horizons. `/avenues` shows the [avenues register](docs/avenues.md). `/markets/book` filters results by signal source; `/calls` keeps source, instrument and horizon separate when scoring groups.

A call is any trade idea a person, an agent or a rule makes outside the strategies: `python -m lab.inputs.calls add --who human --author <name> --ticker NVDA --direction short --benchmark SMH --signal-source event --thesis "..."` records it in `calls`. It enters at the next regular close still to print (`--entry` picks a later one; one that has printed is refused) and is scored at 1, 5 and 20 sessions (`--horizons`). Rows are append-only (migration 048 refuses UPDATE and DELETE): a changed mind is a new call.

`lab/inputs/calls.py` runs last in each analysis and is the only writer of `call_scores`. It reads split- and dividend-adjusted daily closes for every pending symbol from Alpaca market data (`lab/money/broker.py` AlpacaData on the paper key, GET to `data.alpaca.markets` only, SIP feed: `lab/money/broker.toml` [alpaca_data]) and scores each horizon whose exit close has settled: `ret` the close-to-close return, `pnl` the call's return after borrow on a short and a per-side cost (`lab/inputs/calls.toml`), `excess` the direction times the return beyond the benchmark over the same sessions. A horizon overdue with no score (no key, a failed read, a ticker with no bars) makes the analysis exit 1. Each call is also a `fills` row, source `call`, closed at its longest horizon; `lab/crypto/confidence.py` leaves calls out. `/calls` lists every call and the record per who, instrument and horizon with its anytime-valid interval (`lab/metrics.py` confidence_sequence). The analysis CronJob gets the two paper-key variables from the `trader-brokers` Secret (home-config `apps/freqtrade/analysis-cronjob.yaml`).

Event rules (`lab/inputs/call_rules.py`, `lab/inputs/call_rules.toml`) make calls from news. Each run, every 15 minutes in the `freqtrade-call-rules` CronJob, first registers each rule as a trial (`rule:<name>`, exchange `calls`, variant the md5 of its settings), so a rule and every edit of one count before it makes a call; `lab/crypto/confidence.py` leaves those trials out of the crypto bar. It then reads the last `max_age_hours` of feed-ingest's `feed_items` (`FEED_DATABASE_URL` from Secret `trader-feeds`, role `feed_reader`; home-config `apps/feed-ingest`), keeps watchlist-matched, tagged items, and for each one a rule matches (source, event type, abs(sentiment) floor) writes a `who=rule` call short on negative sentiment and long on positive, entering at the next close still ahead. Tickers come from the watchlist match, not the model. One call per rule, ticker, direction and entry close: a later event before that close joins it in `call_rule_events` (migration 051, append-only). `/calls` shows each rule's record per horizon with its deflated Sharpe over every rule trial, and calls it an edge only past `[record]`'s bar. A rule call is scored like any other and never trades (`docs/operating-rules.md`).

### Stocks

`lab/stocks/paper.py` is the stock league, run every 5 minutes (`python -m lab run stocks`). Every family variant of `lab/stocks/stocks.toml` (knobs in its `[paper]` table, as `lab/events/markets.toml` has) (`trend`: hold while the daily close is above its average; `reversion`: buy an n-session fall, sell on a close back above a short average or after max days) is one paper account with `capital`; a variant dropped from the toml is retired, and takes no entries while its open positions still exit. Each pass reads the universe's completed daily bars (SIP, older than 15 minutes) and, inside the regular session only, the latest IEX quotes, both by GET from Alpaca market data on the paper key. Outside the session, or when no quote is fresh (a holiday), the pass writes funnel `market_closed` per account and marks at the last close. In session, exits sell at the bid and entries buy `stake` at the ask, each side paying `lab/inputs/calls.toml` `cost_bps`; a quote older than `max_quote_age_min` or wider than `max_spread_bps` holds the order. Every entry and exit is a `decisions` row (`lab/core/decisions.py`, shared with `lab/events/paper.py`), every ticker lands in the funnel by its first failed check, and near-misses are capped. A watcher drill (`lab/money/watcher.py --drill <account>`) stops entries. Accounts and positions are `paper_accounts` (venue `alpaca`) and `paper_orders` rows, the one ledger the event-contract league uses (shares in `contracts`, the exit on the order); fills are `fills` rows, source `paper`, venue `alpaca`, on `/leagues#stocks` and `/trades/paper/<id>`; `lab/crypto/confidence.py` leaves them out. Paper only: nothing here can reach an order API.

`python -m lab.stocks.backtest` walks every variant forward over the last `[backtest] windows` windows of `window_days` calendar days (`lab/stocks/stocks.toml`), with the paper pass's own `Trend` and `Reversion` checks: a decision reads only closes final before the session's close (`Tape.read` raises `Lookahead` on a later bar) and fills at that close, paying `cost_bps` a side. Each variant and window is one `market_backtests` row, venue `alpaca`, and a trial of that exchange; a position open at a window's end is `open_fills`, not a trade. 2026-11-25 dry run on Alpaca closes: 24 rows (4 variants, 6 windows). No nightly job runs it yet. A trade's event is its close session.

`python -m lab.stocks.gate` is the stock gate: it reads the newest run's windows, holds back the newest `[backtest] lockbox_months` months as the lockbox, and judges each variant with `lab/events/families.py` `verdict()` at the `lab/core/gates.toml` `[confidence]` thresholds (PBO over `pbo_blocks` blocks of the family's daily returns). Only a variant passing every other gate reads the lockbox. One `readiness` row per variant, market `stocks`, through `lab/core/readiness.py` `store()`. No nightly job runs it yet.

Live 2026-11-16, the first session (CronJob `trader-stocks`, home-config #1021): passes before 14:30 UTC wrote funnel `market_closed` for all 4 accounts. The 14:30 pass at the open read 10 quotes and opened 11 positions, each with its `decisions` row: trend-25aff1b5 SPY, DIA, XLE, XLF, XLV; trend-45eb5936 DIA, XLE, XLF, XLV; reversion-c2835e6e TLT, GLD. Later passes held those and stopped the rest at `close above average` or `5-session return`; reversion-a2118773 (5% fall) entered nothing. `/leagues#stocks` lists them and `/trades/stock/1` shows the rule and checks. A position's `quoted_at` is about a second after its `entered_at`, because `entered_at` is the pass start.

## Adding a strategy

Drop the `.py` in `user_data/strategies/` (any subfolder). It must import on the pinned image: Python 3.14, NumPy 2 (`np.nan`, not `np.NaN`), no `ta` package. Check with `freqtrade list-strategies --recursive-strategy-search --userdir user_data -c user_data/config.base.json -c user_data/exchanges/binanceus.json`. The next nightly analysis backtests its whole history and checks it for bias. Give its class a line in `lab/crypto/families.toml`, or it shows as untagged and the tests fail. List `ExitHold` (`lab/exit_hold.py`) first in every strategy's bases (`test_exit_hold.py` fails without it): in dry run and live it refuses a new exit while the trade has an open exit order, so the order rests until `unfilledtimeout` and `exit_timeout_count` bounds its re-pegs, where freqtrade alone cancels and replaces it once a candle per exit reason.

## Generated families

`user_data/strategies/system/` is generated: `lab/families/generate.py` writes `SystemD.py` and `config.json` from its `family.toml` (kind `system`, the only kind left). Edit the toml, then run `python lab/families/generate.py`; `lab/tests/test_families.py` fails while a file is stale. The generated file embeds its config, so a config change changes its hash and reruns its stored results. CI checks that it loads and passes the lookahead check on synthetic prices. The nightly lookahead check covers at least `LOOKAHEAD_CANDLES` (900) candles, so a 1d strategy gets 900 days rather than `LOOKAHEAD_DAYS` (120).

## Price data

`lab/crypto/backfill.py` owns the candles; nothing else downloads them. Per exchange and timeframe:

- A series that has not reached the exchange's oldest candle gets a `download-data --prepend --timerange 20150101-` pass. One call reaches the listing date (binanceus from 2019, coinbase from 2015 for BTC). 1m stops at its `PREPEND_FLOORS` date, 2024-01-01: the 1m files are about 30 times the 30m ones, and only a few scalping strategies (BinHV45, CCIStrategy, Low_BB, ReinforcedSmoothScalp, Scalp, SmoothScalp) trade on 1m.
- The pairs are each exchange's `pair_whitelist` plus the informative pairs strategies name in their source (`backfill.declared_informative`: an `@informative(timeframe, asset)` decorator or a literal `informative_pairs()` return, `{stake}` resolved to the exchange's stake currency), each only at its own timeframe. multi_tf's `ETH/BTC` 1h is the one outside every whitelist today. The whitelist alone stays the trading universe: the analysis' chunk digests and coverage gate read only it.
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

**Survivorship.** Those whitelists are today's liquid survivors. A coin that was liquid in 2022 and died since is not in them, so the research venues' early years flatter every strategy a little. Freqtrade cannot backtest a point-in-time volume list, so every list `lab/crypto/pairs.py` writes is recorded as `current-listing` in `user_data/universe.json` (source, date, floor, per-pair volume then and now); a whitelist with no record, or edited since its record, counts as `current-listing` too. Each analysis and walk-forward run stores that record per venue in `runs.raw.universe`, and `/book` shows a "Survivors only" notice for every venue of the latest analysis that is not `point-in-time`, with the pairs, floor and pick date: read those results as an upper bound and look for agreement with a venue not marked. A venue becomes `point-in-time` only when a backtester that takes a per-year pair list exists and `pairs.py` writes that source.

The research venues are backfilled by their own job (1m listed last, so the other timeframes append first), so their slow first pass never holds back the hourly candles of the bot venues. OKX serves 100 candles per request, so its first pass of 5m and up took several runs, each keeping the pairs it finished; its 1m comes from the monthly files above. KuCoin serves 1500 per call and pages its 1m in about 25 minutes.

**Perpetual swaps.** `lab/futures/funding.py` collects funding rates and daily open interest for the okx and kucoin swap of each whitelisted pair through ccxt (Freqtrade cannot download kucoin futures) into `funding_rates` and `open_interest`, and is their only writer. Free history is short: okx serves funding from about three months back and open interest from 100 days, read on its UTC day (`1Dutc`; its `1D` day opens at 16:00 UTC); kucoin serves funding from 2024 (`FUNDING_FROM`, the first run's floor) and open interest from about 98 days. So collection runs daily and the rows are kept forever. Each run resumes funding from the newest stored row; open interest is refetched over its window, so a missed day is refilled. okx rows from before 2026-11-18 are on its UTC+8 day (ts 16:00 UTC); a run drops each one its UTC rows now cover, so a day is read once. Knobs: `FUTURES_EXCHANGES` (`okx kucoin`), `FUNDING_FROM` (`2024-01-01`). The first run took about two minutes, later ones about 30 seconds.

The first run fetches full history (5m since 2019 on binanceus is the long pole) and can take hours; later runs take under a minute. Exchanges run in parallel, each with its own rate limit.

## The database

- `001`: `bots`, `bot_trades` (one row per trade, keyed by bot, trade id and open date, so a bot whose sqlite is lost keeps its old trades), `bot_snapshots` (one row per bot per ingest; rows with `source = 'report'` came from the retired daily report; each ingest thins it to every row for 7 days, the last of each hour to 90 days and the last of each UTC day after that, and never prunes a row showing a bot was not dry run), `runs`.
- `002`: `data_coverage`, first and last candle, rows, gaps and missing candles per exchange x pair x timeframe, written by every backfill run.
- `003`: the analysis. `strategies` (every file found, its hash and load error), `backtest_chunks` and `backtest_trades` (the cache and its trades), `bias_checks`; derived, rebuilt in one transaction at the end of each run: `strategy_daily`, `strategy_windows`, `estimates`, `regimes`, `correlations`. `runs` rows of kind `analysis` carry the run summary in `raw`.
- `004`: clears bias checks that errored before subfolder strategies could load, so they rerun.
- `005`: `suggestions`, one row per kind, strategy, exchange and bot, with its gates as JSON and when it was first and last seen (no longer written, tr-606).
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
- `029`: `vol_scores` and `vol_verdict`, the volatility forecast's QLIKE per venue, pair, model and month, and whether HAR beats each baseline, rebuilt by `lab/crypto/volatility.py` on every analysis.
- `031`: `mixtures` and `mixture_daily`, written by `lab/crypto/mixtures.py`; drops `portfolio` (016), the equal-weight pick on in-sample backtest returns it replaces.
- `033`: `research_state` and `research_events`, the nightly research loop's passing sets and their changes, written by `lab/crypto/loop.py` and marked reported by `ci/research_sync.py` (no longer written, tr-606).
- `034`: provenance on `backtest_chunks` and `walkforward`: `revision`, `config_digest`, `candles`, and a fold's `seed` (see Reproduce).
- `037`: `vol_forecasts`, daily HAR variance and eligibility from prior months; permits the `har_target` research sleeve in the dated trade store.
- `038`: `walkforward.robustness`, scenario outcomes and their specification for the confidence stress gates.
- `039`: permits monthly retune fits in the research loop state and event stream.
- `045`: `shadow_accounts` and `shadow_marks`, the shadow paper accounts and their appended daily marks, written by `lab/crypto/shadow.py` (no longer written, tr-606).
- `046`: `overlay_daily`, each strategy x exchange x overlay's daily returns, rebuilt by the analysis like `strategy_daily`; overlay shadow accounts are marked from it (no longer written, tr-606).
- `047`: the money layer. `fills`, a read-only view of what traded on every engine (`bot_trades`, filled `paper_orders`, executed `demo_orders`), which `lab/crypto/confidence.py` scores live trading from; and `bankroll`, the one cross-venue bankroll row `lab/money/watcher.py` rewrites each pass (Watcher).
- `048`: `calls` and `call_scores`, append-only, written by `lab.inputs.calls add` and the analysis (Calls); `fills` gains the `call` source.
- `050`: required signal source on calls; classifies the Phase 1 event seed and refuses unclassified legacy calls.
- `052`: permits the betting signals (`bet-ready`, `bet-drift`) in the research loop state.
- `055`: `decisions` (why each paper order was made: rule, checks, inputs, sizing, its `fills` row; and capped near-misses) and `decision_funnel` (book rows per pass and account by the first check failed), written by `lab/events/paper.py`.
- `062`: `readiness`, the one verdict table keyed (market, venue, strategy), written only by `lab/core/readiness.py` `store()`. It replaces `confidence` (market `crypto`) and `market_readiness` (market `events`, strategy `family/variant`); rows are copied over and both tables are dropped.
- `063`: one paper ledger. `stock_accounts` and `stock_positions` fold into `paper_accounts` (venue `alpaca`) and `paper_orders` (`contracts` becomes fractional, `exit_fee` and `exit_reason` join, one open order per account and market), `decisions` keyed `stock` re-key to `paper`, and `fills` drops its stock union.
- `058`: `stock_accounts` and `stock_positions`, the stock league's paper accounts and positions (`lab/stocks/paper.py`); `fills` gains the `stock` source.
- `056`: `input_readings`, what our own input readers read (`lab/inputs/__init__.py`; the first is `lab/inputs/nws.py`), one row per input, key and read time.
- `057`: `decisions` keyed by fill source, account, fill id and decided_at, so league bots (whose trade ids repeat across bots) join it: `lab/crypto/ingest.py` writes one `crypto` decision per traced bot trade.
- `069`: the bankroll's day stop (`day`, `day_open`, `day_stop`) and `blind`, its cap now `[bankroll] ceiling`; `paper_accounts.money`, a lane account the bankroll sums.
- `080`: `system_diagnostics`, the nightly diagnostics: as_of, strategy, exchange, diagnostic, value, low, high and ok per system strategy x venue, written by `lab/crypto/diagnostics.py` (report only).
- `076`: range indexes on `paper_orders (sent_at)`, `paper_orders (settled_at)`, `bot_trades (open_date)` and `bot_trades (close_date)`, so `web/history.py`, the one definition of orders, fills, markets and P&L over a date range that `/today` reads, does not scan the ledger (tr-609).
- `075`: `variation_daily`, one daily would-have return per EWMAC variation and venue, rebuilt by `lab/crypto/variations.py` on every analysis (tr-604).
- `074`: drops the `har_target` research sleeve's rows from `walkforward_trades`; sizing uses the one estimator and book target in `lab/core/risk.py` (docs/systematic-trading.md Ch9, Ch10), and its `trials` rows stay counted.
- `072`: `walkforward.survivorship`, a tuned fold's rerun over its venue's point-in-time universe with its candle coverage, written by `lab/crypto/survivorship.py`.
- `071`: `tier_moves`, each strategy x venue's appended moves between paper tiers, and the `tiers` view of its newest one, written by `lab/crypto/tiers.py` (no longer written, tr-606).
- `067`: `pair_windows` and `pair_listings`, the binanceus historical universe written by `lab/crypto/listings.py`: a pair's first and last candle, and the months it was listed.
- `049`: the event-contract walk-forward. `market_backtests` keeps one row per test window (key gains `start_at`, `score` goes, each trade's event and the window's daily returns come in), `market_category_results` follows it, and `market_readiness` holds the markets readiness gate, one row per variant (`lab/events/families.py`).

 A schema change is a new numbered file; never edit an applied one.

## The site

`web/app.py` reads the `trader` database through a role that only has SELECT, and has no trade controls. Every page but `/healthz` needs a Forgejo sign-in: `/login` sends the browser to Forgejo's OAuth2 authorize page, `/oauth/callback` swaps the code for the Forgejo login, and only logins in `ALLOWED_USERS` get a 30-day cookie signed with `SESSION_KEY`. The site keeps no session store, so a restart signs nobody out and rotating `SESSION_KEY` signs everyone out.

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
| `trader_watch_unseen_limit_seconds` | `bot` | Unread past this, the bot is blind (TraderWatchBotBlind): `[watcher] unseen_after_seconds`, or for a paper or stock account, marked once its league's 5-min (or slower) pass, that league's freshness limit if longer: its venue's `stale_after_min` or `[paper] max_book_age_min`, or `lab/stocks/stocks.toml` `max_quote_age_min` |
| `trader_run_started_timestamp_seconds`, `trader_run_finished_timestamp_seconds`, `trader_run_ok`, `trader_run_last_ok_timestamp_seconds` | `kind` (`analysis`, `walkforward`, `reproduce`) | Newest run started, newest run finished and whether it succeeded, newest success |
| `trader_candle_age_seconds`, `trader_coverage_age_seconds`, `trader_coverage_series` | `exchange` | Newest stored candle, newest backfill write, series stored |
| `trader_futures_age_seconds` | `kind`, `exchange` | Newest funding (`funding`) or open interest (`open_interest`) row |
| `trader_input_age_seconds`, `trader_input_fresh_seconds` | `input` | Since the newest reading of each input with a reader (`lab/inputs/inputs.toml`), and its `fresh_min`; an input never read has no age |
| `trader_markets_sweep_age_seconds`, `trader_markets_sweep_ok` | `venue` | Since the newest successful recorder sweep ended, and 1 when the newest sweep succeeded. A venue reports while it has a sweep in the last 7 days |
| `trader_markets_sweeps_1h`, `trader_markets_sweeps_failed_1h` | `venue` | Recorder sweeps started in the last hour, and those that failed (an adapter or venue error each) |
| `trader_markets_sweep_seen`, `trader_markets_sweep_changes`, `trader_markets_sweep_duration_seconds` | `venue` | The newest successful sweep's open outcomes, changed quotes written, and run time |
| `trader_markets_links` | `source` (`rule`, `llm`), `status` | Cross-venue links |
| `trader_broker_equity`, `trader_broker_read_age_seconds` | `broker` | A broker paper account's equity at its last good read, and the time since. A real account exports only its read age |
| `trader_paper_equity`, `trader_paper_capital`, `trader_paper_open_positions`, `trader_paper_marked_age_seconds` | `account` | Each marked paper account's equity, starting capital, open positions and time since its last mark |
| `trader_paper_order_age_seconds`, `trader_paper_order_quiet_seconds` | `venue` | Since the venue's newest paper order, filled or not (`+Inf` when it never sent one), and its `quiet_after_h` (`lab/events/markets.toml`: `[paper]`, or the venue's own), for each venue in `[paper] venues`. The Sentinel watch `trader-paper-volume` goes red when the age passes the limit while that venue's sweep is fresh |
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
| A master build went green but no home-config PR appeared | `FORGEJO_DEPLOY_TOKEN` is unset (the `bump-home-config` log warns), or master moved on and the newer build owns the bump | Set the secret (see CI) and re-run the job; a 401 or 403 in its log means the token expired or lost write on home-config |
| A league bot's memory climbs a few MiB per API call until it is `OOMKilled` (pods 12, 27, 52 about every 75 min in Dec 2026) | freqtrade's main() sets `gc.set_threshold(50000, 500, 1000)`; on Python 3.14's incremental GC a threshold 1 of 500 leaves the old generation all but unscanned, so the cycles each `/balance` or `/trades` read of every trade and order leaves behind pile up (about 5 MiB a call at 3,665 orders; the money watcher calls `/balance` every 60s). Allocator settings (`MALLOC_ARENA_MAX`) made no difference | The bots exec `python -m lab.crypto.bot`, which keeps freqtrade's young threshold and Python's default for the rest (tr-508; `lab/tests/test_league.py` checks it). With tr-551 (ingest reads only new closes) live, no league pod was `OOMKilled` in the 25h to 2026-12-06 12:37 UTC and league-52 held near 650 of 768 MiB. If freqtrade renames `gc_set_threshold`, the bot refuses to start: recheck the GC thresholds before changing `bot.py`. Do not raise the 768Mi limit |
| A trade that re-pegged its exit shows only 2 orders in `/api/v1/trades` (scalp trade 742 re-pegged 129 times and reads 2) | freqtrade's API lists only filled or open orders, so a cancelled re-peg with no fill never appears | Count the bot log lines in Loki instead: `sum by (pod,tid) (count_over_time({namespace="freqtrade",pod=~"freqtrade-league-.*"} \|= "Sell order cancelled to be replaced by new limit order" \| regexp "Trade\\(id=(?P<tid>[0-9]+)" [24h]))`. Read 2026-12-08 (tr-578): 144 exit re-pegs on 73 trades in the 24h before `ExitHold` went live, 0 in the 24h after; exits now cancel only by timeout, at most 3 per trade (`exit_timeout_count`) |
| `migrate: 00N_x.sql changed after it was applied` | An applied migration file was edited | Revert the edit and put the change in the next numbered file |
| `DATABASE_URL is not set` (exit 2) | The job has no `trader-db` secret mounted | home-config `apps/freqtrade/trader-db-secret.sops.yaml` holds it |
| An ingest snapshot has `error` set and no trades moved | That bot's API was unreachable that hour | The next run catches up: trades are upserted from the bot's own history |
| `FileExistsError: [Errno 17] File exists: '/repo/user_data/hyperopts'` (or `exists already and is not a directory`) | freqtrade's userdir check-then-mkdir races when several freqtrade processes start at once (one per backfill exchange, one per analysis worker) | The image runs `freqtrade create-userdir`, freqtrade's own list (`Dockerfile`); `test_the_image_has_every_userdir_folder` fails when one is missing |
| `Historic klines not available for Kraken` | Kraken serves no OHLCV history through ccxt | Backfill collects Kraken forward (`FORWARD_EXCHANGES`); the analysis leaves it out of `ANALYZE_EXCHANGES` until months of candles exist |
| Kraken `--dl-trades` crawls (minutes per day of history) | BTC/USD prints about 300k trades a day, and freqtrade reloads and re-converts the whole trades file every run | Not used: forward OHLCV collection gets the same candles in one call per series |
| A Kraken series in `data_coverage` has `gaps` above 0 | The backfill job did not run for longer than 720 candles of that timeframe (60h at 5m) | The gap is permanent; check why the CronJob stopped |
| `backfill: <ex>: no 4h candles on this exchange, built from 1h` | coinbase offers no 4h | Expected; the 4h file is resampled from 1h. `skipped` (not `built from`) means no served timeframe divides it |
| A series stays `oldest_reached = false` | The prepend pass failed or still moved the first candle | It is retried next hour; the job log line `backfill: <ex>: ... ERROR` says why |
| `Orderbook not available for Coinbase Advanced` | freqtrade has no order book for coinbase | `exchanges/coinbase.json` sets `use_order_book: false` for entry and exit pricing |
| A chunk failed with `exit 0: ...` | freqtrade exited 0 on an error and wrote no result zip | The zip is the proof of a run; the chunk's `error` holds freqtrade's last error lines, shown on the run page |
| A run's Skipped list says `<strategy> on <ex>: no 1m candles` | The strategy's timeframe is not backfilled there (BinHV45 wants 1m) | 1m is backfilled from 2024-01-01; until the first pass finishes, or on an exchange that serves no 1m, this is expected |
| Bias checks or chunks fail with `Impossible to load Strategy '<name>'` while `list-strategies` finds it | The command ran without `--recursive-strategy-search`, so only top-level files resolve | Every freqtrade call in `lab/` passes it; `test_a_strategy_in_a_subfolder_backtests_and_checks` covers backtest and bias |
| One strategy still fails with `Impossible to load Strategy` even with recursive search | freqtrade finds a strategy by grepping its file for the literal `class <name>(`; `class <name> (IStrategy)` imports fine but never matches | Remove the space. Discovery stores this as the strategy's load error, so it shows on the site instead of failing every chunk (`test_a_class_freqtrade_cannot_find_by_name_is_a_load_error`) |
| A strategy shows `fails to load` | It does not import on the pinned image | Fix it or delete it; CI fails on a load error, so this only shows for a file that broke after a freqtrade bump |
| The analysis stops logging progress for hours while its pods stay busy, and Postgres logs `invalid input syntax for type json` `Token "NaN" is invalid` | A recursive check's diff held NaN, which Python's json writes and jsonb rejects; leaving the worker pool then waited for every queued chunk before the error surfaced | Non-finite numbers are stored as null (`test_a_non_finite_number_in_a_check_is_stored_as_null`), and an error in the result loop cancels the queue so the run fails within one chunk (`test_a_store_error_ends_the_run_without_running_the_queue`) |
| Recursive check `not checked: invalid startup candle count of 0` | The strategy sets no `startup_candle_count` | Set one in the strategy; the lookahead verdict still counts |
| `pandas` `get_loc() got an unexpected keyword argument 'method'` or `fillna(method=...)` | pandas 3 removed both | Use `get_indexer(..., method=...)` and `ffill()`; FixedRiskRewardLoss was deleted for the first |
| kucoin backfill fails with `429000 Too many requests. User-level rate limit exceeded` and no series reaches its oldest candle | ccxt's default kucoin pace (7.5 ms x cost 3 per candle request) outruns kucoin's public limit, so prepends and even market loads fail every run | `user_data/exchanges/kucoin.json` sets `rateLimit` 25 in `ccxt_config` and `ccxt_async_config` (75 ms per candle request, about 13 a second) |
| coinbase backfill logs hundreds of `429 Too Many Requests` on its first run | The first deep 5m prepend pulls ten years of candles and outruns coinbase's public rate limit | freqtrade retries; the run that fails is finished by the next hour's run, and later runs append about 300 candles each |
| The site answers `Sign-in expired or was not started here` (400) | The callback arrived without the state cookie `/login` set, or more than 10 minutes later | Open `/login` again; a link to `/oauth/callback` from history cannot sign in |
| The site exits with `trader-web: missing ...` | A sign-in variable is not set | home-config `apps/freqtrade/trader-web-oauth-secret.sops.yaml` holds them |
| A walk-forward month says `no hyperopt epoch reached N training trades` | The strategy trades too rarely on the training span for any epoch to count | Expected for slow strategies; the month keeps its as-is backtest. Lower `WF_MIN_TRADES` or raise `WF_TRAIN_DAYS` to tune it |
| `The following spaces were not found in the strategy: buy, sell` in a walk-forward log | The strategy declares no hyperopt parameters | Harmless: `--ignore-missing-spaces` tunes ROI, stoploss, trailing and max open trades anyway |
| `token is a required property` | The config schema checks the telegram block even when disabled | There is no telegram block; do not add one back empty |
| `'' is too short` or a JWT length error | `api_server` secrets are validated at load | `bot.py` writes them from env at start; use `openssl rand -hex 32` for the JWT secret |
| `ModuleNotFoundError: ta` | The image has no `ta` package | GodStra, Heracles and Zeus were deleted for this |
| Futures strategies missing | US exchanges are spot only | `user_data/strategies/futures/` was deleted |
| binance.com or bybit refuse to connect (451, 403) | They geo-block US IPs, market data included | okx and kucoin serve public market data to US IPs; they are research venues, with no account |
| The analysis pod is `OOMKilled` within a minute | Too many 1m tasks at once: a year of 1m on 10 pairs peaks at 4 GB, a 5m year at 1.1 GB | The pool admits tasks by estimated memory (`ANALYZE_MEMORY_GB`); if a new venue or timeframe still overflows, re-measure and update `TASK_BASE_GB` and `GB_PER_MCANDLE` in `analyze.py` |
| The analysis pod is `OOMKilled` hours in, near the last chunk | Before 2026-11-13 the parent kept every finished chunk's trades until the loop ended; a full rerun (17k chunks, 4.9M trades, every cache key moved) passed 14Gi | Fixed: each result is freed once stored, so the parent holds only the tasks in flight |
| The analysis sits at 0 CPU with a chunk or two left until its deadline | A task estimated above `ANALYZE_MEMORY_GB` runs alone, and the float GB budget never drained to exactly 0 (2026-11-13) | Fixed: the budget counts whole MB |
| Every walk-forward fold fails with `Fatal exception! \| 1` | Hyperopt's `--random-state` must fit in 32 bits for numpy and optuna | Fixed in `metrics.seed_of`; the fold error now keeps the whole message |
| `pod ordinal N has no roster row` | StatefulSet replicas exceed roster rows | Set replicas to the roster row count in home-config |
| A bot needs exchange WebSockets disabled | Its exchange market-data connection needs a per-bot opt-out | Append `ws=off` to its roster row in home-config and restart that bot; omit the token to use the venue's setting |
| `overlays retired with the variants sweep (tr-606)` | A roster row names an overlay other than `base`; `lab/crypto/bot.py` refuses it | Set the row's overlay to `base` |
