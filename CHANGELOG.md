# Changelog

Notable changes to the trader strategy repo, newest first. The image is built on each push to `master` and tagged `sha-<7>`; home-config pins it by digest, so an entry is live only after that bump. Per-change detail is the merged PR list (`git log --oneline`).

## Unreleased

### Added

- Analysis: the nightly writes the system's diagnostics to `system_diagnostics` (migration `080`, `lab/crypto/diagnostics.py`): realised against target vol, mean absolute forecast near 10, turnover against the speed limit, cost in SR and the minimum position check, banded by `lab/core/gates.toml` `[diagnostics]` (tr-606).

- Strategies: each strategy and overlay window carries a fitting rating (`fit_rating`, in sample for a plain backtest, out of sample for tuned walk-forward folds) whose Ch3 Table 14 haircut, `fit_in_sample` 0.65 or `fit_out_of_sample` 0.75 in `lab/core/gates.toml` `[risk]`, now sets its realistic Sharpe in place of the one `fit_factor`, and a confidence rating (`confidence_p`, P(true Sharpe > 0) by the Lo (2002) standard error, graded high, medium or low by `confidence_high` and `confidence_medium`). Migration `079`; both show on /strategies and each strategy page (tr-623).
- Stocks: each family in `lab/stocks/stocks.toml` is fitted walk forward. For every backtest window after the first, `lab/stocks/backtest.py` picks the grid variant with the highest expectancy interval low on the windows ending by that window's start and stores the pick's result there as the family's `fitted` row, apart from the per-variant rows the gate judges (tr-624).
- Confidence: `lab/crypto/survivorship_bands.py` splits a strategy's survivorship gap by each pair's median daily volume and spread estimate, and survivorship reruns now keep each trade's pair (`dated`; `IMPLEMENTATION` tr-600, so stored reruns run once more). The first read: the binanceus passes' +0.005 to +0.045 gain comes from pairs under 10k USDT a day (`docs/survivorship-bands.md`, tr-600).
- Confidence: on binanceus the survivorship gate judges each strategy from reruns of its newest 12 tuned walk-forward folds over the USDT pairs listed in each test month, delisted ones included (`lab/crypto/survivorship.py`, the analysis job's first step, migration `072`). It passes on full reruns, candle coverage at or above 90%, enough trades and an interval low above zero, and names the gap to the whitelist folds; other venues still read not tested. The backfill's listings step now fetches every listed pair's candles, live ones from 2025 at 5m to 1d, and walk-forward pods fetch only their whitelist's series (tr-541).
- Markets: the nightly families walk-forward backtests every venue the bars backfill covers. Kalshi keeps its families; Polymarket US and Polymarket global run `longshot` and `calibration` (`[family_venues]` in `lab/events/markets.toml`), sharing `budget_min`, so the Polymarket US paper league's forward check has backtest rows to read (tr-38).
- Markets: an OddsPapi table tennis totals adapter (`lab/sports/oddspapi.py`, venue `oddspapi`) in the odds_api totals shape tt_totals reads, resolving a match to its total points from the per-game scores; no job sweeps it until its key is in SOPS. Event backtests now score calibration beside CLV: each order carries the rule's probability, and `market_backtests.metrics` gains `brier`, `brier_book`, `prob_mean`, `prob_hit` and `prob_n` (tr-272).
- `/desk` page: lot-size notes, the best dry run of each recent day and the weather bets on one page (ar-3306).
- Beta stage documents: this changelog, privacy and terms (`docs/legal/`), a PRD and TSD (`docs/scope/trader/`), and a `.githooks/pre-push` that runs Ruff.

### Removed

- One promotion path (tr-606): suggest, cohorts, shadow, tiers, loop, horizon, scorecard, variants, markouts, calibration and flow_matrix are gone, with the /suggestions, /cohorts, /coverage and /race pages, the overlays, the `calibration` job and the research-sync runner. `lab/crypto/bot.py` takes in the league runner (job name `league` kept), the trial counts collapse to `risk.trial_count`, and confidence gates the system alone. No table is dropped yet.

### Fixed

- Confidence: ReinforcedAverageStrategy no longer aborts a survivorship rerun on a pair with under two 48h bars (listed or delisted inside the test month); such a pair gets no entries, so its binanceus folds rerun instead of failing the gate (tr-583).
- Site at phone width: a field's text is 16px, so iOS no longer zooms on focus, and trader's own buttons and its links in tables, lists, navs and page heads are 44px tap targets; `/coverage` pages its Strategies table at 50 rows (`?page=N`), down from one 10,800px page at 390px to 5,700px (ui-audit T6, T7, tr-514).
- Site: a missing record (`/bots/<name>`, `/trades/...`, `/strategies/<name>`, `/runs/<id>`) or refused filter shows a site page that names what is missing and links back to its section, not the bare JSON error; an htmx poll or a signed-out request still gets plain text (ui-audit T8, tr-515).
- Site: every page declares an empty icon, so the browser no longer requests `/favicon.ico` and logs a 404 on loading Overview (ui-audit T9, tr-516).
- Backtests: chunk and fold cache keys carry the whitelist pairs freqtrade leaves out because the venue no longer lists them, so KuCoin's XMR/USDT delisting (2026-11-30) reruns KuCoin's results instead of serving ones made with 18 pairs to runs that use 17 (`TraderReproMismatch`, reproduce run 166). A venue that drops nothing keeps its keys; one whose markets cannot load is skipped for the night (tr-503).
- Data: the backfill's Kraken forward fetch retries a network error (timeout, rate limit) `API_RETRY_COUNT` times with freqtrade's `calculate_backoff`; once one fetch runs out of retries, the rest of that run tries Kraken once per series. One Kraken `RequestTimeout` (ETH/USD 4h) failed the whole hourly `freqtrade-backfill` run of 2026-12-02 03:20Z and fired `HomelabCronJobFailed` (ar-6380).
- The analysis counts a chunk whose informative pair has no candles in its window (multi_tf on Kraken's older years, a venue's pre-listing years) as empty, not failed (tr-486).
- Data: the backfill job's second step, `lab/crypto/listings.py`, records binanceus's historical universe (USDT pairs TRADING or BREAK in exchangeInfo, each window from its first and last 1h kline, the months listed) and downloads the delisted pairs' candles (tr-482).
- Data: `lab/crypto/kucoin_listings.py` (job `kucoin-listings`, run by hand until home-config schedules it) records KuCoin's historical USDT spot universe from the `k-line-history-data` archive into `pair_windows` and `pair_listings`: each window from the first and last 1h candle in the daily zips, months from 2023-01 (the archive starts 2022-12-31), and `candles()` reads a series by column name (tr-484).
- Data: `lab/crypto/okx_listings.py` (job `okx-listings`, run by hand until home-config schedules it) records OKX's historical USDT spot universe into `pair_windows` and `pair_listings`: ids from Tardis's okex metadata (ended ones included), each window from the first and last candle in the monthly archive files (`archive.okx_window`), ids with no archive file counted (tr-483).
- Checks: `npm run typecheck` and `npm run lint` need only uv; they sync the hash-pinned dev lock into `.venv-checks` themselves, and CI's quality job runs the same commands (tr-460).
- CI: the home-config digest bump retries its merge while Forgejo answers 405 (required checks not passed yet), for up to 15 min. Since home-config's master began requiring `checks / *` (2026-11-25 04:19Z), every bump's merge answered 405 and nothing deployed, so the keepalive fix (ar-5629) stayed off the cluster (ar-5150).
- Database: every lab connection and the web pool set TCP keepalives (`lab/core/db.py` `KEEPALIVE`), so a job whose Postgres vanishes mid-query (asus-laptop rebooted 2026-11-25 07:04Z) fails in about a minute instead of hanging to its Job deadline and stalling the recorder (ar-5629).
- CI: the quality job installs its static-check tools from the hash-pinned `lab/requirements-dev.lock`, so mypy and ruff's dependencies no longer float between runs (tr-321).
- Markets: `max_open` fills an account's entries best edge first, not oldest quote first, and keeps the best two it turned away per pass as `capped` decisions (tr-429).
- Walk-forward: a hyperopt stopped at `WF_TIMEOUT` keeps its best epoch instead of failing the fold (#236).
- Inputs: `nws_cli` freshness threshold sits above a healthy reader's daily peak (#234).
- Markets: the S3 client waits out a stalled home disk (#233); bars history covers one year for Kalshi and Polymarket so the backfill drains (#232).
- Calibration: a resumed universe migrates its scratch schema (#230).
