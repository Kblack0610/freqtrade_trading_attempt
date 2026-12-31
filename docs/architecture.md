# Trader architecture

This reference maps the code and data boundaries. The [README layout](../README.md#layout) is the module inventory; [overview](overview.md) describes the product.

`lab/core/risk.py` owns shared return statistics. `fit_normal(returns)` fits a normal distribution and returns `(mean, deviation)` in the input's fractional units and period, without annualising. The maximum-likelihood deviation uses denominator N (ddof=0), unlike the sample deviation used for Sharpe and annual volatility. Supply a one-dimensional list, NumPy array or pandas Series with at least two finite returns; insufficient or non-finite data returns `None`, and other shapes raise `ValueError`. Flat returns give zero deviation. A fitted normal does not establish that returns follow a normal distribution.

## Layout

| Path | What it is |
|---|---|
| `lab/core/` | What every market shares: database, helpers, decision record, readiness table, the one paced HTTP client. It imports no market package |
| `lab/market.py` | The adapter contract every market implements, with the cost and fill models |
| `lab/stages/` | One driver per stage over any adapter: record, paper, live, drill |
| `lab/money/` | The live guard, broker and wallet reads, league scorecard and loss watcher |
| `lab/inputs/` | Exogenous feeds (NWS) and calls, readable by any market's family |
| `lab/crypto/`, `lab/events/`, `lab/sports/`, `lab/stocks/`, `lab/futures/` | One adapter package per market |
| `lab/` root | Job runner and registry (`jobs.toml`), migrations, healthcheck, and the strategy library strategies import (`metrics`, `forecasts`, `exit_hold`, `god_genes`, `families/`; `channels` serves the futures research) |
| `lab/tests/` | pytest, the package `lab.tests` |
| `web/` | The read-only site: app, templates, glossary and venue data |
| `user_data/` | Freqtrade configs, exchange overlays and strategies |
| `ci/` | Scripts the workflow runs: lock and lint helpers and the digest bump |
| `config/` | `ci/ci-budgets.json`: the p90 minutes of `cut.yml`, which the release-cut lane reads to bound its wait on a cut run |
| `docs/` | These references; the index is [README](README.md) |
| `Dockerfile` | The one image every pod runs |
| `package.json` | The `typecheck`, `lint` and `test` command manifest CI and contributors share |
| `pyproject.toml` | Ruff and mypy configuration |
| `.jscpd.json` | The jscpd settings of the `copies` CI job: minimum clone size, languages and ignored paths |
| `.config/` | Fleet tool settings read at the default branch tip: `shape-grow/copy.conf` is what the nightly copy-stock scan (dotfiles `shape-grow --stock`) skips here |
| `.githooks/` | The `pre-push` hook: Ruff on `lab`, `web`, `ci` and strategies, the same check CI runs |
| `.forgejo/workflows/` | The CI on Forgejo: `image.yml` (checks, build, test, push to `git.kblab.me/kblack0610/trader` and the home-config bump), `cut.yml`, which makes a `v*` tag and its release, and `mirror-to-github.yaml` |
| `.github/workflows/` | Only `reject-pull-requests.yml`, which closes PRs opened on the GitHub mirror |
| `.gitignore`, `.dockerignore`, `.gitleaks.toml` | Keep runtime data and secrets out of the tree and the image |
| `CHANGELOG.md` | Notable changes, newest first |
| `README.md` | Layout, the analysis, the site and run-locally commands |
| `CLAUDE.md` | The traps a session keeps hitting; rules live in [standards](standards.md) |

## Runtime and data flow

The [Dockerfile](../Dockerfile) layers this repo and `lab/requirements.lock` (hash-pinned, from `lab/requirements.txt` by `ci/lock_requirements.sh`) onto a digest-pinned Freqtrade image at `/repo`. It retains Freqtrade's entry point; callers override it for Python jobs or the web server. CI also builds a FreqAI variant for ML research.

1. `lab/crypto/bot.py` selects a roster row by ordinal, combines base and exchange configuration, applies its dry-run guard and starts Freqtrade. Strategies live in `user_data/strategies/`, the generated families among them (`lab/families/generate.py`). Bot state and candle files are runtime volume data.
2. `lab/crypto/ingest.py` reads bot APIs into Postgres. `lab/crypto/backfill.py` collects candles and records coverage. Analysis and walk-forward jobs read those candles, run Freqtrade and store results through `lab/core/db.py`.
3. Confidence, book, mixture and diagnostics modules derive decisions and checks from stored trials and results. Nothing files board rows or opens roster PRs: a pod is a person's roster edit.
4. `lab/stages/recorder.py` records venue data through each market's adapter (`lab/events/`, `lab/sports/`); `lab/events/` backfills history, links contracts and scores paper trades in separate market tables. Wallet and broker modules maintain their own balance and paper-execution records. Event-contract, stock and futures paper trading share one pass and one ledger: `lab/stages/paper.py` runs the pass, `lab/events/paper.py`, `lab/stocks/paper.py` and `lab/futures/paper.py` are its adapters, and `paper_accounts` with `paper_orders` hold both.
5. `web/app.py` reads Postgres using a SELECT-only deployment role. FastAPI renders Jinja templates, HTMX refreshes fragments, and `web/auth.py` handles Forgejo OAuth and signed cookies. The site exposes no trade controls. Accounts keeps editable research preferences in browser storage; [the site guide](../README.md#the-site) describes their scope and usage.

The stock walk-forward backtest (`lab/stocks/backtest.py`) stores one `market_backtests` row per grid variant and window (venue `alpaca`), and the stock gate (`lab/stocks/gate.py`) judges those. Each family also gets a fitted row per window, variant `fitted`: the result, on that window, of the grid variant with the highest expectancy interval low (by close session) pooled over the family's windows ending on or before the window's start, the statistic the gate's expectancy check reads. That row is the family's out-of-sample record of picking a variant walk forward; its `params` are the pick's. The first window has none, and neither does a window where no variant has an interval yet. It adds no trial and the gate does not read it.

## Storage and boundaries

`DATABASE_URL` is the connection source for [lab/core/db.py](../lab/core/db.py). Numbered SQL files in [lab/migrations](../lab/migrations/) are applied once by [lab/migrate.py](../lab/migrate.py), which records applied migrations. Database tests use a disposable migrated database and truncate tables through `lab/tests/conftest.py`.

Postgres holds research, snapshots and market records; Freqtrade uses per-bot sqlite state and filesystem candles/results. Those stores have different recovery needs; [deployment](operations/deploy.md) links their operational home. Credentials are supplied at runtime, outside tracked exchange configuration.

`lab/money/watcher.py` can stop bot entries; the read-only site cannot. Paper and live boundaries are enforced at their entry points, with the operating policy in [operating rules](operating-rules.md). `lab/healthcheck.py` accepts the bot API or site health endpoint for Docker; cluster probes are defined in home-config.

## Delivery

[image.yml](../.forgejo/workflows/image.yml) runs secret scanning, static checks, database tests, strategy loading and ML tests. Master builds publish image digests and invoke `ci/bump_home_config.py`. Home-config owns workload commands, schedules, volumes, ingress, roles and secrets. See [deployment](operations/deploy.md) for that handoff and [standards](standards.md) for the check scope.
