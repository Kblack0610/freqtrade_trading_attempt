# The research pipeline, step by step

This guide covers the paper research jobs and the requirements for a real-money test. The [README](../README.md) is the reference for every knob and table; each section here links to the part it summarises. Schedules, resources and environment values belong to home-config `apps/freqtrade/`, which wins wherever this page and it disagree.

## The question the pipeline answers

Every step serves one question: is there a strategy whose edge is real, survives fees, was not found by luck among everything tried, and behaves on paper the way its backtest says? The answer is one of three things for each strategy and exchange: not enough evidence yet, evidence against, or ready for a small capped experiment. Nothing in the pipeline trades money; `lab/stages/live.py` refuses it ([the guard](../README.md#the-no-real-money-guard)).

The stop rule set before the 2026-11-07 run said: if no strategy is ready after that run, the recommendation is to hold BTC and end the live-money work. That was read on 2026-11-09 with no strategy ready, so the pipeline now runs as paper research.

## The nightly clock

All times UTC. Home-config `apps/freqtrade/` owns the current schedules and placements.

| When | Job | What it does | Measured length |
|---|---|---|---|
| every 5 min | `trader-markets-recorder`, `-recorder-polymarket-us`, `-recorder-predictit`, `-recorder-manifold` | One sweep of every open market per venue (Kalshi, Polymarket US, PredictIt, Manifold) into Postgres and MinIO; the first three then run their paper accounts | Kalshi 3.5 to 5 min, the others 0.5 to 4 min |
| every 15 min | `trader-markets-recorder-polymarket` | The same sweep for Polymarket global | 1.5 to 3.5 min |
| every 6 h at :07 | `trader-markets-recorder-odds-api` | Sportsbook odds | under 1 min |
| every 3 h from 00:00, 01:00 and 02:00 | `trader-markets-history-settled`, `-history-bars`, `-history-trades` | Backfill of settled markets | settled under 1 min; bars and trades about 50 min |
| hourly at :37 | `trader-markets-links` | Links the same contract across venues | 3 to 4 min |
| every 15 min from :07 | `freqtrade-call-rules` | Event rules turn feed items into paper calls, then score them | not measured |
| hourly at :17, and every 5 min | `trader-inputs-nws`, `trader-inputs-nws-obs` | Weather forecasts and observations | not measured |
| hourly at :17 and :29 | `trader-broker-read`, `trader-wallet-read` | Broker and wallet balances, read only | wallet about 4 min |
| 01:30 | `trader-markets-compact` | Folds each settled day's quote parts into one object | not measured |
| 03:20 | `trader-postgres-backup` | Dumps the `trader` database | about 6 min |
| 05:35 | `freqtrade-funding` | Funding rates and open interest of the registry's swaps | not measured |
| 05:50 | `freqtrade-system` | Funding again, the day's closes, the paper step, the replay and the survivorship books; a failed step stops it | not measured |
| 07:00 | `trader-markets-archive` | Copies each settle date over 30 days old to MinIO | not measured |
| 12:30 | `trader-markets-families` | Walks each betting family's variants forward and gates them | seconds to 48 min, by backlog |
| 14:40 on weekdays, 14:50 | `trader-broker-drill`, `trader-kalshi-demo-drill` | Places and cancels orders on the Alpaca paper and Kalshi demo accounts | not measured |

Schedules were read from the live CronJobs on 2027-01-02, and each job's steps are in `lab/jobs.toml`; the markets jobs are described in [markets.md](markets.md). Lengths are start to completion of the Jobs the cluster still held that day.

## Price data

A backtest is only as good as its closes.

- `lab/system/prices.py` writes each registry instrument's daily close to `instrument_prices`. The candle collector retired in tr-697; `pair_closes` keeps the binanceus daily closes it left, delisted pairs included.
- **The registry is survivor-only.** Its coins (`lab/system/instruments.toml`) are today's liquid ones. The system's survivorship test instead reads the listed and delisted pairs from `pair_closes`.

Reference: [Price data](../README.md#price-data).

## System results and gates

The daily paper pass and lockboxed backtest use the same engine (`lab/system/run.py`, `backtest.py`, `sim.py`). The gate report reads their stored rows through `lab/system/gates.py`; the survivorship replay reads `pair_closes` through `lab/system/survivorship.py`. The [README layout](../README.md#layout) describes the modules and stored books.

## The real-money bar

The human set this on 2026-11-30 (tr-8, epic tr-500), with the steer "longevity on cleanest trades". It is the one answer to "what counts as confident enough to put real money in". The numbers live in `lab/core/gates.toml` (`[confidence]`, `[[book.stages]]`, `[live]`, `[bankroll]`) and `lab/events/markets.toml` (`[paper]`); this section is the prose, and nothing else restates it. The plan is `tr-8-decide-what-temporal-perlis`; its phases build the code behind each line, and a line the code does not enforce yet says so.

**Ready for Stage 1** means all of the following.

- Every applicable engine gate passes. The engine mapping below replaces the retired per-strategy scoring gates; the thresholds remain in the shared settings.
- Longevity (`min_oos_years` 3, `recent_months` 12): at least 3 years out of sample that span all 3 BTC trend buckets, and the newest 12 months of out-of-sample returns not negative. Gates `out-of-sample years` and `recent months` in `lab/system/gates.py`.
- Daily returns: a pre-registered rule (the system), whatever its trade count, and any rule that trades too rarely to reach `min_oos_trades` (250), is judged on at least 3 years of marked daily returns: a daily-return expectancy interval above 0, plus the deflated Sharpe and minimum backtest length gates. Month ends cut a held position into pieces, so the system's trades are not its bets (tr-670). A tuned rule with enough trades is judged on its trades. The daily path replaces the `out-of-sample trades` and `expectancy interval low` gates, `months positive` counts each test month's compounded marked return. The engine applies the daily-return gates in `lab/system/gates.py`.
- Paper (`min_live_days` 90, `min_live_btc_drop` 10%, `min_live_stopouts` 1): at least 90 days on paper, through a BTC fall of at least 10%, with at least one stop-out, a paper expectancy interval above 0, and not decayed.

**Stage 2** needs a score of at least 95, a quarter-Kelly ceiling on the lower bound of the edge (`docs/risk.md` in the lab project, section 4), and 90 days and 100 live trades at Stage 1. The engine stores no score, so nothing computes the first of these today. Its ask is separate.

**The first trade** has no candidate today: `BtcTrend200`, the pre-registered 200-day trend rule on Kraken BTC/USD (tr-8 P3), retired with the zoo in tr-575, and its trials stay in the register. The engine's rule set (`lab/system/rules.toml`) is the one system walking toward the bar. `[live]` allows `kraken` and `BTC/USD` only.

**Caps** (`[[book.stages]]` Stage 1 and `[bankroll]`): $500 total at risk across crypto and event contracts together, $25 a bet or stake with 3 open at most, and a $100 day loss that stops entries. The stake and slots are enforced at the door (`guard.refusals`). `lab/money/watcher.py` sums every money account across lanes against `[bankroll] ceiling`, and the day stop, the ceiling, the hard stop or a blind money account stops entries and cancels resting entry orders until a human clears it ([One bankroll](../README.md#watcher)).

**Betting** (the tt_totals bar with a 90-day floor): the same shared gates, plus at least 300 settled paper bets (`forward_bets`) over at least 90 days (`forward_days`), a closing-line value (CLV) 90% interval above 0, and ROI after fees above 0. The family verdict (`lab/events/families.py` `forward_of`, `verdict`) reads `[paper]` and `[confidence] clv_level` (0.90) and adds four `paper` gates after the lockbox; the weekly report reads the same keys.

**The engine's gates** (`lab/system/gates.py`, tr-689) read the stored rows of the engine's two books, `backtest` and `paper`, with the same `[confidence]` and `[book]` numbers and no new threshold. Five meanings changed for the engine: a stop-out is a paper position closed or reversed at a loss by its forecast; beats BTC is beating the same instruments held, equal by group, at the same exposure; 2 venues is 2 asset groups positive; without best pair is without the best instrument; the 1-minute replay is dropped (the one-day delay replay stays, as a shift of the stored positions). Bias, costs, pbo, drift, score and worst-open-loss are dropped. Survivorship reads the engine's listed and delisted pair replay and coverage result. The verdict is one sentence in one of four states: `not tested` (no replay stored, or a gate not tested), `no edge` (a replay gate fails), `edge` (replay passes, paper not yet), `ready` (every gate passes). The trial count is the engine lane's own `trials` rows. `python -m lab.system.gates` prints the gates and the verdict and stores one `readiness` row (market `system`); no scheduled job runs it. It has no way to send an order, and `GUARD_LIFTED` stays `False`. Without stored price and book rows the verdict reads `not tested`.

**What it admits today: nothing.** On the live database at 2026-11-30, 71 crypto strategy-venue rows were scored and 0 were ready; every betting family was net negative on paper. A score of 90 means worth a small capped experiment. It does not mean safe. With 3 years out of sample and 90 days on paper, spring 2027 is the earliest live date, and every threshold is one line of toml.

**What the bar does not do.** It lifts nothing: `GUARD_LIFTED` stays `False`, and lifting it, funding an account, the CPA check (tr-169) and deploying a live pass are the human's, one PR each (`docs/live.md`). It supersedes the proposal in `tr-495-real-money-confidence-bar.md`.

## The paper books

The engine's paper book (`lab/system/run.py`) takes one step a day, `lab/stages/execute.py` holds the `alpaca_paper` copy at the broker's paper account too, and the event-contract league (`lab/events/paper.py`) runs one paper account per variant, shown on `/results`. Paper is where the time-based gates fill up.

- `lab/money/watcher.py` marks an account breached when its equity falls past the day-loss limit. This is Stage 0, so one account's day-loss breach only raises an alert; a drill, or the one cross-lane bankroll passing its ceiling, its $100 day stop or its hard stop, or reading a money account blind, is what stops entries.

Reference: [Watcher](../README.md#watcher).
