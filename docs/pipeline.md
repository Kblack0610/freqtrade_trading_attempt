# The research pipeline, step by step

This guide walks through what happens between "a strategy file exists" and "the lab says whether it has earned a small real-money test", in plain words. The [README](../README.md) is the reference for every knob and table; each section here links to the part it summarises. Schedules, resources and environment values belong to home-config `apps/freqtrade/`, which wins wherever this page and it disagree.

## The question the pipeline answers

Every step serves one question: is there a strategy whose edge is real, survives fees, was not found by luck among everything tried, and behaves in a paper bot the way its backtest says? The answer is one of three things for each strategy and exchange: not enough evidence yet, evidence against, or ready for a small capped experiment. Nothing in the pipeline trades money; `lab/crypto/league.py` and `lab/crypto/live.py` refuse it ([the guard](../README.md#the-no-real-money-guard)).

The stop rule set before the 2026-11-07 run said: if no strategy is ready after that run, the recommendation is to hold BTC and end the live-money work. That was read on 2026-11-09 with no strategy ready, so the pipeline now runs as paper research.

## The whole flow

```
exchanges --backfill--> candle files --analysis--> backtest chunks --> windows and statistics
                                    \--walk-forward--> tuned months (out of sample) --> stress scenarios
windows + tuned months --> suggestions, confidence, book, mixtures --> research loop --> board rows
roster --> paper bots (the league) --ingest--> Postgres --> drift, watcher, decay test --> back into confidence
```

## The nightly clock

All times UTC. Backfill and analysis run on razer-laptop, because the candle files live on the `freqtrade-lab` volume there. Walk-forward runs as several pods on any amd64 node except hp-victus, from a copy of the candles in MinIO.

| When | Job | What it does | Measured length |
|---|---|---|---|
| every 5 min | `freqtrade-ingest` | Copies every paper bot's trades and a snapshot into Postgres | seconds |
| hourly at :20 | `freqtrade-backfill` | New candles for the league exchanges | about 2 minutes |
| hourly at :50 | `freqtrade-backfill-research` | New and older candles for okx and kucoin | about 1 minute once caught up |
| 00:45 | `freqtrade-candles-publish` | Copies the changed candle files to MinIO for the walk-forward pods | about 1 minute (0.02 h on 2026-11-12) |
| every 5 min | `trader-markets-recorder`, `-recorder-polymarket-us`, `-recorder-predictit`, `-recorder-manifold` | One sweep of every open market per venue (Kalshi, Polymarket US, PredictIt, Manifold) into Postgres and MinIO | a Kalshi sweep 3 to 4.5 minutes (measured 2026-11-06) |
| every 15 min | `trader-markets-recorder-polymarket` | The same sweep for Polymarket global | about 10 minutes |
| every 6 h at :07 | `trader-markets-recorder-odds-api` | Sportsbook odds | not measured |
| every 3 h at :00, :01, :02 | `trader-markets-history-settled`, `-history-bars` (`0 1-23/3`), `-history-trades` (`0 2-23/3`) | Backfill of markets that settled before the recorder started | settled 0.84 h; bars and trades hit their 2 h limit (DeadlineExceeded) on most runs |
| 01:30 | `trader-markets-compact` | Folds each settled day's quote parts into one object | about 1 minute |
| 01:00 | `freqtrade-walkforward` | Tunes and tests strategies month by month | 5.2 h to 6.1 h (2026-11-10 and 11); a run the 8 h limit ended, or with failed fold pods, shows Failed (2026-11-07, 09 and 12) |
| 02:45 | `freqtrade-analysis` | Backtests everything, then scores everything | 1.6 h on 2026-11-10; 7.1 h on 2026-11-09 and 7.7 h on 2026-11-11 after big changes. Not "under an hour" |
| 05:35 | `freqtrade-futures` | Funding rates and open interest | under a minute (0.01 h) |
| Saturday 10:00 | `freqtrade-calibration` | Gate calibration: null and planted-edge strategies through the whole pipeline on synthetic candles, resumed week to week | 6 h 38 min to 6 h 56 min over the two runs since 2026-11-28 (2026-12-06 read) |
| 10:00 | `trader-research-sync` (fleet machine) | Turns the night's changes into board rows (no roster PR) | minutes |
| Sunday 02:50 | `freqtrade-lab-backup` | Tars the lab volume to the NAS | 0.11 h (2026-11-08) |

Schedules are read from home-config `apps/freqtrade`; the markets jobs are described in [markets.md](markets.md). Lengths are start to completion of the Jobs `kubectl -n freqtrade get jobs` still holds (about 6 days, 2026-11-06 to 12); a Job past its deadline has no completion time and the column says so.

A missed 01:00 or 02:45 slot shows as a `*-manual-<MMDD>` Job (`freqtrade-analysis-manual-1111`, `freqtrade-walkforward-manual-1111`) started by hand. 2026-11-11 had no scheduled walk-forward or analysis Job, only the two manual ones at 08:43 UTC; look for that name before reading a missing night as a failure.

## Step 1: price data

A backtest is only as good as its candles. A candle is one time bar of a pair: open, high, low, close and volume.

- `lab/crypto/backfill.py` keeps, per exchange, pair and timeframe (1m to 1d), every candle the exchange will give, prepended back to a floor per timeframe, less the flat zero-volume padding an exchange serves for a suspended market (binanceus 1d across its 2023-07 to 2025-02 USD suspension), and writes what it holds to `data_coverage`.
- Kraken's past comes from its published archive and its present from the newest candles each hour, because Kraken's API only serves recent candles.
- OKX 1m history comes from OKX's monthly files, minutes instead of the day its API would take. Coinbase serves no 4h, so 4h is built from its 1h.
- **The coverage guard.** An exchange and timeframe joins the analysis only when every pair on its whitelist is filled back to its oldest candle. A half-filled exchange would quietly compare strategies on different histories. Until then the run's `skipped` list says "not fully backfilled".
- **The pair list is survivor-only.** Whitelists are today's most traded pairs, so coins that died are missing from history. `/book` flags this per venue.

Reference: [Price data](../README.md#price-data), [Venues](../README.md#venues).

## Step 2: the nightly analysis (backtests)

A backtest replays a strategy over past candles as if it had traded, with the exchange's real fee plus a slippage guess.

- **Chunks.** Each strategy on each exchange is backtested one past calendar year at a time, then one month at a time for the current year, each chunk from the same 1000 USD wallet. A chunk is remembered by a fingerprint of everything that could change its result: the strategy file, the configs, the freqtrade version, the dates and the candles. A past year or month therefore runs once; a normal night only redoes the current month. On January 1 the year just ended runs once more as one chunk and replaces its months. Editing a strategy reruns all its chunks.
- **Bias checks.** Lookahead bias means the strategy peeked at the future; such a strategy ranks last and is never suggested. Recursive bias means an indicator still shifts at the strategy's startup candle count; that is a warning.
- **Shards.** `ANALYZE_SHARDS` above 1 splits the backtests and bias checks over the pods of an Indexed Job by strategy and exchange, the way walk-forward does (`analyze.shard_of`, one hash for both). Each pod records an `analysis_shard` row named `ANALYZE_JOB#index`; the last to finish runs the derived tables and every later step once and writes the night's `analysis` row, its chunk counts summed. One pod (the default) behaves as before. A full rerun is about 194k chunk-seconds (measured 2026-11-13): 13.5 h at 4 workers, under 4 h from about 14 workers. The pods read the candle store, which today sits on one node's volume (`freqtrade-lab` PVC, razer-laptop): the manifest that spreads them lives in home-config and waits on a shared candle store, so until then the Job runs one pod.
- **Budget and carry-over.** After `ANALYZE_BUDGET_S` (0: no limit), counted from the Job's first shard start, a run starts no new backtest, bias check or drift backtest, keeps every chunk it stored, records `chunks_left`, and still runs the derived tables and every later step, so a backlog longer than the 18 h deadline ends in a recorded night instead of a DeadlineExceeded with no `analysis` row (2026-11-13). The next night carries on by cache key. Keep it under the deadline by `CHUNK_TIMEOUT` (1 h, the longest a chunk in flight runs on) plus the derive, post and reproduce steps: 64800 less 3600 less 2 h is 54000.
- **Windows.** The chunks are joined into one daily return series and measured over the last 30, 90, 180 and 365 days and the whole history.
- **Setup overlays.** The same strategy is also backtested with different account settings from `lab/crypto/variants.toml` (open-trade slots, stake, stoploss, fewer pairs). Overlays run only for a strategy and exchange that walk-forward has scored, at most `[sweep] max_chunks` overlay chunks a night; the rest wait, and the run's `overlay_chunks_waiting` counts them. The grid is also what shadow accounts spawn from: an overlay series that clears the shadow gates gets its own account, and its chunks then rerun every night outside the cap. Every overlay is a counted trial (see Step 5).

What the numbers mean:

| Number | Plain meaning |
|---|---|
| Sharpe interval low end | Return per unit of risk, on an unlucky draw (the bottom of a 90% range). The leaderboard ranks by this, so a strategy must look good even when luck goes against it |
| Edge before fees | Average profit per trade before fees. If the venue's fee is bigger than the low end of this, fees eat the edge |
| Over hold | Return beyond just holding the same share of capital in BTC. Near zero means the strategy only rode the market |
| Worst open | The deepest any trade went against its entry. Catches strategies that hide losers by never closing them |
| Deflated Sharpe | The chance this Sharpe beats the best one pure luck would produce across everything tried. Near 1 is evidence; a raw Sharpe of 1 is not |
| Overfit probability (PBO) | How often the best backtest on one half of the days lands in the bottom half on the other. Above 0.5 means picking the top backtest is worse than picking at random |
| Trades still needed | How many more trades the average needs before its low end clears zero, if it holds |
| Drift | For a strategy that is also a paper bot: how well the bot's trades match a backtest of the same days |

### Strategy diversification versus the league

`lab/crypto/analyze.py` builds `strategy_diversification` nightly from the same series map and league membership as `correlation_rows`. Candidate A is its raw daily fractional net return series, without BTC residualization. Basket B averages the other league strategies' returns on that exchange with equal fixed weights. A league candidate excludes itself. This reports the diversification benefit of a hypothetical 50/50 risk-weighted combination of A and B; it does not set allocations, promotion gates or forecast FDM/IDM settings.

Use A's latest `CORR_DAYS` dates (365). A peer needs at least `CORR_MIN_DAYS` (60) finite overlapping returns and nonzero sample variance on that overlap. Align A and every eligible peer on their common finite dates before averaging peers. Missing returns are never filled with zero, and peer weights never change by day. Compute Pearson rho on A and B and pass it to `lab/core/risk.py`'s `diversification_multiplier([0.5, 0.5], [[1, rho], [rho, 1]])`. The helper floors negative correlations at zero for the multiplier, whose range is 1 to sqrt(2); higher means more diversification benefit. The stored `rho` retains its sign.

Migration `078` keys the table by strategy and exchange. `as_of` is A's latest date, including when that date has a nonfinite return; it is null for an empty candidate. `days` counts common finite dates and `peers` lists eligible peer names. With no eligible peers, `days` counts A's finite dates in its window. A null multiplier carries one reason: `no_eligible_peers`, `insufficient_common_days`, `zero_candidate_variance`, `zero_basket_variance` or `nonfinite_rho`. The first applicable reason in that order wins. Unavailable rows retain their day and peer counts; rho is null. Each nightly refresh replaces all rows in the correlations transaction, removing stale strategies and exchanges.

Read the report directly from SQL:

```sql
SELECT strategy, exchange, multiplier, rho, days,
       cardinality(peers) AS peer_count, peers, as_of, unavailable_reason
FROM strategy_diversification
ORDER BY exchange, strategy;
```

| Symptom | Check |
|---|---|
| A diversification multiplier is null | Read `unavailable_reason`, `days` and `peers`; check peer overlap, then the variance of A and the aligned basket |

Reference: [The analysis](../README.md#the-analysis).

## Step 3: walk-forward (tuning tested on unseen months)

A backtest of a strategy as written says nothing about tuning it, and hyperopt (freqtrade's parameter tuner) always looks great on the data it tuned on. Walk-forward measures how much of that gain survives on data the tuner never saw.

- **A fold.** Take one whole month. Tune the strategy on the 180 days before it, stopping 7 days short so no trade spans the gap (the embargo). Then backtest the month as written and with the tuned settings. The tuned result on that month is out of sample: the tuner never saw it.
- **How many.** Up to `WF_LIMIT` candidate strategies whose file is in the job's image (the `strategies` table can still list a deleted one until the 02:45 analysis prunes it), on each walk-forward exchange (binanceus, okx, kucoin), for every whole month before the lockbox back to the first `WF_TRAIN_DAYS` (180) days of that venue's candles, about 60 to 80 test months a strategy where the candles start in 2019. The newest months run first, so a backlog fills backwards over nights. More test months add data and no new candidates, so the trial register count stays the same, and the climate scorecard (`lab/crypto/scorecard.py`) still reports the test days per BTC regime, so an older bull or bear market shows apart instead of blending into one number. Coinbase is left out because its fees leave nothing to tune.
- **Shards.** The night's folds are split over several pods by strategy and exchange; the last pod to finish runs the scoring steps once and writes the night's run row.
- **Budget and carry-over.** After `WF_BUDGET_S` (4.5 h), counted from the Job's first shard start so a shard rescheduled after a preemption stops in time, a run starts no new fold, records the run with `folds_left`, and the next night picks up where it stopped. A change that touches every fold's fingerprint (a new freqtrade version, new stress scenarios) puts every fold back in the queue, which takes several nights to drain.
- **How the tuner runs.** A strategy that declares its own parameters gets `WF_EPOCHS` (150) tries; one that declares none only has ROI and stoploss to tune, so it gets `WF_EPOCHS_ROI` (60). Hyperopt stops after `WF_EARLY_STOP` (40) tries with no better result. Each fold row keeps its hyperopt and backtest seconds apart (`hyperopt_s`, `backtest_s`), so the expensive step is measured.
- **Sampler A/B.** Each fold uses one of `WF_SAMPLERS` (NSGA-III, freqtrade's default, or TPE), picked from its seed, so every strategy has months in both arms. The run report's `arms` gives, per arm, the folds, mean hyperopt seconds, epochs run and the out-of-sample uplift (tuned minus as-written profit per trade). Pick the winner on that uplift, never on the in-sample score, then set `WF_SAMPLERS` to it alone. Both arms' tuned settings count in the trial register.
- **Stress scenarios.** Each tuned month is replayed with entries one candle late, each numeric parameter nudged 10% up and down, and fills checked on 1m candles. A strategy whose edge vanishes under any of these is fragile.
- **Months held.** [Walk-forward months](walkforward-months.md) lists, per strategy x venue, the out-of-sample months stored and why each missing one is missing, as dated reads of the live table.
- **Reading it.** Walk-forward efficiency is the tuned return per day out of sample over the same in sample. Near 1, the tuning carries over; near 0 or below, the tuner fitted noise.

Reference: [Walk-forward](../README.md#walk-forward), [Stress gates](../README.md#stress-gates).

## Step 4: the reproduce check

The cache is only safe if the same inputs give the same outputs. Each night `lab/crypto/reproduce.py` reruns a few cached chunks and one fold at random and compares them with what is stored; any difference alerts `TraderReproMismatch`. Reference: [Reproduce](../README.md#reproduce).

## Step 5: scoring and decisions

At the end of the analysis the derived tables are rebuilt from everything stored.

- **Suggestions** (`lab/crypto/suggest.py`): promote to the paper league, watch, demote, retire, fix or retune, each showing every gate it was held to. Promote decides who enters the paper league; it is the looser bar.
- **Confidence** (`lab/crypto/confidence.py`): a score from 0 to 100, the chance that the true profit per trade after fees is above zero, from the tuned out-of-sample trades, pulled toward the average of every strategy tried. No score exists until at least 20 strategies have 30 out-of-sample trades each.
- **Ready** means the score is at least 90 and every gate passes. It earns a small capped experiment and nothing more. The whole bar, with its longevity, paper and caps lines, is [The real-money bar](#the-real-money-bar).
- **The trial register.** `trials` counts every strategy, exchange, overlay, tuned setting, stress scenario, volatility-target variant and mixture ever tried, plus each strategy that failed to load, and never forgets one (`REGISTER` in `lab/crypto/confidence.py`, `lab/crypto/mixtures.py`, `lab/crypto/vol_target.py`). The more things are tried, the higher the bar for all of them, because more tries make a lucky winner more likely. The deflated-Sharpe formula has one home, `risk.deflated_sharpe` in `lab/core/risk.py`; the count it is given is the caller's: the nightly windows pass the effective number of independent series tried in the window (`metrics.effective_trials`), the confidence gate rescales that by the register's size (`confidence.deflated`), and the event, call and mixture gates pass the register's raw count.
- **The lockbox.** Months from `[lockbox] start` (2026-05-01) on are kept out of tuning and scoring. When a strategy clears everything else, a PR moves the date and it gets one look at those months.
- **Book and mixtures** (`lab/crypto/book.py`, `lab/crypto/mixtures.py`): what a scored strategy might return over 1 and 5 years next to holding BTC, the share of its 12-month paths that reach each stage's hard stop (`book_stops`), and portfolios of several strategies fitted on earlier months and tested on the next.

The confidence gates and what each one waits on. The thresholds live in `lab/crypto/suggest.toml` `[confidence]` and nowhere else; every confidence row shows the value each gate was held to.

| Gate | Tests | Waits on |
|---|---|---|
| bias | lookahead-analysis and recursive-analysis are clean | compute (nightly) |
| costs | the per-trade fee paid matches the venue's real fee | compute |
| out-of-sample trades | enough tuned out-of-sample trades | more walk-forward months, so time |
| expectancy interval low | the interval on profit per trade sits above zero | trades, so time |
| deflated Sharpe | the Sharpe deflated against the whole trial register | data length, and fewer trials |
| overfit probability | the probability of backtest overfitting (CSCV) on the venue | data length |
| minimum backtest length | out-of-sample years of at least 2 ln(N) / Sharpe^2, N the trial count | time: with 1,000 trials a Sharpe of 1 needs about 14 years, 2 about 3.5, 3 about 1.5 |
| months positive | enough out-of-sample months, and a share of them positive | months, so time |
| regime spread | across BTC up, down and flat, each bucket with enough days: at most one bucket negative, and no bucket earning most of the profit | the market visiting each climate |
| excess over hold, low | beats holding the same share of BTC at the low end | data |
| worst open loss | no trade deeper against its entry than the cap | compute |
| cost stress | still positive with only part of the gross edge | compute |
| slippage sweep | the interval low stays above zero at each extra round-trip cost | compute |
| entry delay, parameter nudges, timeframe detail | each tuned month survives entries one candle late, every numeric parameter nudged up and down, and fills checked on 1m candles; delay and nudges run only once the other gates in `[confidence] replay_after` pass | compute |
| trades reordered, worst fall | the worst drawdown over shuffled trade orders stays inside the book's hard stop | compute |
| without its best pair | still positive with its best pair removed | compute |
| venues agreeing | positive on enough exchanges | compute and data |
| drift | the gap sequence (paper minus backtest, per matched trade) sits inside the expectancy interval half width, anytime-valid ([design](anytime-gates.md)); fails early when it lies outside | paper bot running, so time |
| dry run | the paper expectancy sequence low end above zero, anytime-valid, after a minimum of days, through a BTC fall, with at least one real stop; fails early when its high end drops below zero | paper trades, and the market for the fall |
| not decayed | the decay test has not fired on paper or live trades | time |
| score | the confidence score clears the ready bar | the above |

Reference: [Suggestions](../README.md#suggestions), [Confidence](../README.md#confidence), [Book](../README.md#book).

## The real-money bar

The human set this on 2026-11-30 (tr-8, epic tr-500), with the steer "longevity on cleanest trades". It is the one answer to "what counts as confident enough to put real money in". The numbers live in `lab/crypto/suggest.toml` (`[confidence]`, `[[book.stages]]`, `[live]`, `[bankroll]`) and `lab/events/markets.toml` (`[paper]`); this section is the prose, and nothing else restates it. The plan is `tr-8-decide-what-temporal-perlis`; its phases build the code behind each line, and a line the code does not enforce yet says so.

**Ready for Stage 1** means all of the following.

- Every gate in the table above passes, and the score is at least 90 (`ready_score`). The score is P(net expectancy per trade > 0). Survivorship is measured only on binanceus, the one venue with a point-in-time universe (tr-541); elsewhere it fails as not tested.
- Longevity (`min_oos_years` 3, `recent_months` 12): at least 3 years out of sample that span all 3 BTC trend buckets, and the newest 12 months of out-of-sample returns not negative. Gates `out-of-sample years` and `recent months` in `lab/crypto/confidence.py`.
- Low turnover: a rule that trades too rarely to reach `min_oos_trades` (250) is judged on at least 3 years of daily returns instead: a daily-return expectancy interval above 0, plus the deflated Sharpe and minimum backtest length gates. A rule with enough trades is judged as today. The daily path replaces the `out-of-sample trades` and `expectancy interval low` gates, and the score becomes 100 x P(daily mean > 0) from that interval; `low_turnover()` in `lab/crypto/confidence.py`.
- Paper (`min_live_days` 90, `min_live_btc_drop` 10%, `min_live_stopouts` 1): at least 90 days on paper, through a BTC fall of at least 10%, with at least one stop-out, drift inside its interval, and not decayed.

**Stage 2** needs a score of at least 95, a quarter-Kelly ceiling on the lower bound of the edge (`kelly_fraction`, `docs/risk.md` in the lab project, section 4), and 90 days and 100 live trades at Stage 1. Its ask is separate.

**The first trade** has no candidate today: `BtcTrend200`, the pre-registered 200-day trend rule on Kraken BTC/USD (tr-8 P3), retired with the zoo in tr-575, and its trials stay in the register. The system (`SystemD`, `suggest.toml` `[preregistered]`) is the one strategy walking toward the bar. `[live]` allows `kraken` and `BTC/USD` only.

**Caps** (`[[book.stages]]` Stage 1 and `[bankroll]`): $500 total at risk across crypto and event contracts together, $25 a bet or stake with 3 open at most, and a $100 day loss that stops entries. The stake and slots are enforced at the door (`guard.refusals`). `lab/money/watcher.py` sums every money account across lanes against `[bankroll] ceiling`, and the day stop, the ceiling, the hard stop or a blind money account stops entries and cancels resting entry orders until a human clears it ([One bankroll](../README.md#watcher)).

**Betting** (the tt_totals bar with a 90-day floor): the same shared gates, plus at least 300 settled paper bets (`forward_bets`) over at least 90 days (`forward_days`), a closing-line value (CLV) 90% interval above 0, and ROI after fees above 0. The family verdict (`lab/events/families.py` `forward_of`, `verdict`) reads `[paper]` and `[confidence] clv_level` (0.90) and adds four `paper` gates after the lockbox; the weekly report reads the same keys.

**What it admits today: nothing.** On the live database at 2026-11-30, 71 crypto strategy-venue rows were scored and 0 were ready; every betting family was net negative on paper. A score of 90 means worth a small capped experiment. It does not mean safe. With 3 years out of sample and 90 days on paper, spring 2027 is the earliest live date, and every threshold is one line of toml.

**What the bar does not do.** It lifts nothing: `GUARD_LIFTED` stays `False`, and lifting it, funding an account, the CPA check (tr-169) and a roster PR that adds a bot are the human's, one PR each (`docs/live.md`). It supersedes the proposal in `tr-495-real-money-confidence-bar.md`.

## Step 6: the research loop and sync

`lab/crypto/loop.py`, the last step of the analysis, compares tonight's climate scorecard cells whose low end is above zero, promote suggestions, retune fits, ready betting variants and drifted paper accounts with last night's and writes what changed as `research_events`. At 10:00 UTC `ci/research_sync.py` on the fleet machine files one board row a night for each betting set's changes and a row for each promotion; it acks the climate changes with no row (they show on /book). `lab/crypto/shadow.py`, just before the loop, opens shadow paper accounts (database rows, no pod) for walk-forward-qualified, uncorrelated strategies, marks them forward from their promotion day and retires them by rule (the anytime-valid confidence sequence on the mean daily return, read every night: [Shadow judge](anytime-gates.md#shadow-judge)), toward 50 winners; `/accounts` ranks them. `python -m lab.crypto.shadow funnel` prints the funnel from the first ok night (series, each entry gate, eligible, admitted, retired early, winning) and which step holds the most candidates; the nightly `analysis` row carries tonight's gate counts as `shadow_funnel`. A pod is still a person's merge: the same 10:00 UTC runner runs `ci/cohort_roster.py winners`, which opens the `winners` roster PR and never merges it. Reference: [Nightly research loop](../README.md#nightly-research-loop).

## Step 7: the crypto league

Each row of home-config `apps/freqtrade/roster.tsv` is one paper bot: a strategy on an exchange with an optional overlay, grouped into cohorts (`strategies`, `aggressive`, `diverse`, `winners`); the event-contract league is a separate league, not a cohort. Both are scored on `/leagues`. The league is where the time-based gates fill up.

- `freqtrade-ingest` copies every bot's trades into Postgres every 5 minutes.
- Drift compares each bot's trades with a backtest of the same days. A low match rate means the backtest does not model what the bot does; a steady negative gap means fills or fees the backtest leaves out.
- Reconciliation (`reconcile`) keeps that match per trade and splits the gap into entry delay, price, fee and missed fills.
- Markouts (`markouts`) mark every entry at +5m, +1h and +4h, BTC hedged and net of fees, against random entries on the same pair and side. A random entry averages minus the round-trip fee, so an entry that beats the null shows skill long before profit can. They are a diagnostic only.
- `lab/money/watcher.py` marks a bot breached when its equity falls past the day-loss limit. This is Stage 0, so one bot's day-loss breach only raises an alert; a drill, or the one cross-lane bankroll passing its ceiling, its $100 day stop or its hard stop, or reading a money account blind, is what stops entries.
- The decay test (a CUSUM over closed trades) says when trades stop looking like what walk-forward measured, and suggests retiring the strategy.

Reference: [Cohorts](../README.md#cohorts), [Watcher](../README.md#watcher).

## Adding a strategy: what happens, and when

| When | What happens |
|---|---|
| Minutes | Drop the file in `user_data/strategies/`, add its class to `lab/crypto/families.toml`, check it loads (see [Adding a strategy](../README.md#adding-a-strategy)), merge. The image bump deploys it |
| The next night | Analysis backtests its whole history on every exchange and runs the bias checks. It appears on the leaderboard |
| When chosen | It becomes a walk-forward candidate only when it is in the league, suggested, or among the best on a venue. Then each exchange needs a fold for every month since its first training span, spread over nights by the budget, newest first |
| Weeks to months | It needs 250 tuned out-of-sample trades, 6 or more months mostly positive, and enough out-of-sample years for its Sharpe |
| 90 days or more after it starts paper trading | The dry-run gate, and only if BTC fell 10% or more in that time and a stop fired |

Writing the strategy is minutes; reaching a verdict is mostly waiting for months of evidence.

## Where the time goes

Two kinds of time limit the pipeline, and they need different fixes.

- **Compute time** is machine hours: walk-forward folds, overlay chunks, backfill. More or faster machines and less redundant work shorten it.
- **Calendar time** is evidence that only arrives as days pass: new out-of-sample months, paper trades, a BTC fall during the dry run. More machines do not shorten it; only a design that asks for less of it, or finds the same evidence in history, does.

To see the compute backlog, read the newest run of each kind:

```sh
kubectl --context home-k3s -n freqtrade exec deploy/trader-web -c web -- python -c "
import os, psycopg
c = psycopg.connect(os.environ['DATABASE_URL'])
for kind in ('analysis', 'walkforward'):
    r = c.execute('select started_at, finished_at, raw from runs where kind=%s and raw <> %s::jsonb order by id desc limit 1', (kind, '{}')).fetchone()
    keys = ('chunks_run', 'chunks_cached', 'overlay_chunks_run', 'overlay_chunks_waiting', 'folds_run', 'folds_left', 'trial_register', 'confidence_ready')
    print(kind, r[1] - r[0], {k: r[2][k] for k in keys if k in r[2]}, 'skipped', len(r[2].get('skipped', [])))
"
```

| Field | Read it as |
|---|---|
| `chunks_run`, `chunks_cached` | Backtests done tonight against those reused. Many runs on a quiet night mean something changed every fingerprint |
| `overlay_chunks_waiting` | Overlay backlog. Divide by `[sweep] max_chunks` for the nights it takes to drain |
| `stage_s` | Wall seconds per analysis step (plan, backtests, derive, then each step after it), so a slow night shows which step took the time |
| `chunks_left` | Backtests the analysis budget left for the next night. It should fall night over night |
| `folds_run`, `folds_left` | Walk-forward done and still queued. `folds_left` should fall night over night |
| `skipped` | Strategies and venues left out, with the reason (usually "not fully backfilled") |
| `trial_register` | Things tried so far. It only grows, and it raises the deflated Sharpe and minimum backtest length bars |
| `confidence_ready` | Strategies ready for a capped experiment |

The `/confidence` page shows each strategy's gates and which ones it fails.

Inside a night, freqtrade itself is nearly all of the compute (measured 2026-11-14, walk-forward run 41 and analysis run 38). Walk-forward folds spend 86% of their seconds in hyperopt and 14% in the plain backtests; the analysis spends 2738 of its 3241 wall seconds in `backtests`. A cheaper engine in front of freqtrade could only skip work it can prove has no result, and there is little of that: folds that end with too few training trades cost 0.28 of 35.75 fold-hours, and chunks with zero trades 4.3 of 59 chunk-hours. So there is no vectorized pre-screen: one that rejected on its own approximate profit would decide what freqtrade never sees, and leave gaps in a strategy's out-of-sample months. The lever is fewer hyperopt epochs where tuning adds nothing out of sample; read the `arms` field of the newest walk-forward run.

## How the pipeline is tested

The tests check that each stage gives the right answer on inputs whose answer is known:

- **Engine.** `test_engine.py` backtests hand-built candles whose trades are known first: each signal fills at the next open, ROI exits at its price on the pair's tick, a stop fills at its trigger or at the open of a candle that gaps through it, a trailing stop rises on the high before the low is tested, 1m detail decides whether ROI or the stop came first inside an hour, and a flat round trip loses exactly the venue's fee on both sides (a changed fee is the control). On random fat-tailed candles every fill lies inside its candle, no trade enters before its signal, each profit is the fee-net round trip, and the end balance is the start plus every trade. `test_golden.py` checks the same backtest twice gives the same trades byte for byte, one changed candle changes its digest and the trades, an overlay reaches freqtrade, and a walk-forward fold runs real hyperopt with its sampler; hyperopt with the same seed twice tunes the same parameters and another seed does not.
- **Walk-forward.** `test_walkforward.py` runs every fold back to 2019 through the real fold code and checks hyperopt and the in-sample backtest stop the embargo before the test month; a training span one day into the test month is the control.
- **Bias.** Every strategy gets lookahead-analysis and recursive-analysis each night, and the bias gate fails one that is not clean. `test_families.py` runs the nightly lookahead check on synthetic candles over SystemD, with the planted `PlantedLookahead` fixture as the control it must flag.
- **Cache.** The nightly reproduce check reruns cached chunks and a fold; `test_reproduce.py` checks a changed result counts as a mismatch and a failed rerun fails the run.
- **Scoring.** `test_confidence.py` has the known answers: pure noise clears the score and the interval under 5% of the time, a market lifting every strategy does not lift the score, and an edge planted among noise strategies scores ready. Each trial-register statement adds exactly its count on a fixture.
- **Paper.** The drift and dry run gates are anytime-valid sequences ([design](anytime-gates.md)), so reading them every night does not inflate their error rate. `test_metrics.py` checks each reconciliation split on hand-built trades. `test_markouts.py` checks BTC hedged on itself leaves exactly minus the fee, random entries sit on the null and the null near minus the fee, and a planted jump after each entry clears the null.
- **Every strategy, every avenue.** `lab/crypto/flow_matrix.py` runs the book (every class the analysis discovers, plus every `lab/crypto/families.toml` class outside the futures research in `lab/futures/research/`) through the real stage code on seeded synthetic candles in a scratch schema, and records one cell per strategy, avenue and exchange, ok, skip or fail with a reason, in its `runs` row (kind `flow_matrix`, `raw.cells`, totals in `raw.summary`). Nothing else reaches the production tables. The avenues:
  - backtest: last year's chunk on each analysis venue runs; a class with no `families.toml` line fails here.
  - bias: lookahead and recursive checks on `BIAS_EXCHANGE`; a check with nothing to judge (too few signals, no `startup_candle_count`) is a skip.
  - walkforward: one tiny fold (last December, a 30-day training span, 6 epochs) on each walk-forward venue, for every candidate.
  - reproduce: one cached chunk and the fold rerun through `lab/crypto/reproduce.py`'s checks, identical or fail.
  - confidence: the readiness row, and whether `lab/crypto/book.py` took it.
  - paper: the league's guard and a strategy load under the bot's config files, on the `strategies` cohort's venues.
  `test_flow_matrix.py` checks every cell is there, with three negative controls (the planted lookahead strategy fails bias, a class dropped from `families.toml` fails backtest, a strategy that raises in `populate_indicators` fails backtest) and the isolation check (no production table row and no new file under the real `user_data`). A failing cell is the strategy's finding, reported as xfail with its reason; the test fails only when a cell is missing, a control passes, an avenue reaches no verdict for any strategy (ok, a bias found, or one bias check clean), or the run touches a production table. CI's test-flow job runs one strategy per family in four parallel shards, `FLOW_SHARD` 0 to 3: `FLOW_MATRIX=gate FLOW_SHARD=0 FLOW_SHARDS=4 pytest -m flow_gate lab/tests/test_flow_matrix.py`. The whole book: `FLOW_MATRIX=full pytest lab/tests/test_flow_matrix.py`, or `python -m lab.crypto.flow_matrix [--sample] [NAME ...]` to record the run alone (the sample, or only the names).

- **The whole stack.** `lab/crypto/calibration.py` runs weekly: null strategies (random entries) and strategies with a planted edge go through the real analysis, walk-forward and confidence code on seeded synthetic candles, and `calibration` holds each gate's false pass rate (edge 0) and power (edge above 0) at 12 and 60 test months. `test_calibration.py` checks the candles carry the configured volatility, fat tails and signal and nothing from the hour itself, each strategy reads the signal at its edge, one small universe runs end to end without touching the production tables, and SPA and StepM find one real edge among noise and none in noise alone. Measured 2026-12-06 from the `runs` rows of kind `calibration` since 2026-11-28, one universe (`0001-2026-W46`) carried over through both because `folds_left` stayed above 0 under `WF_BUDGET_S`: 2026-11-28 ran 1200 folds of 20 candidates in 6 h 56 min and left 856; 2026-12-05 ran 856 folds (344 cached, 0 failed) in 6 h 38 min and left 437. The scratch schema `calibration_scratch` holds 122 MB. The pass rates wait on a recorded universe: none has finished, so `calibration` has no rate yet. Reference: [Calibration](../README.md#calibration).

## Troubleshooting

| Symptom | Cause and action |
|---|---|
| A strategy is missing from the leaderboard | It is in the run's `skipped` list. "Not fully backfilled" clears when backfill reaches the oldest candle; a load error needs the strategy fixed |
| `folds_left` stays high for days | A fingerprint change requeued every fold. It drains at roughly one budget per night; check `folds_run` is not zero and the job is not hitting its deadline |
| Analysis takes hours on a quiet night | Something changed every chunk's fingerprint: a strategy edit, a config or fee change, or a freqtrade bump |
| The score is high but the strategy is not ready | Ready needs every gate. Time-based gates (minimum backtest length, the dry run floor of 90 days, a BTC fall and a stop) cannot pass early; the drift and dry run sequences pass once enough paper trades say so |
| `folds_run` is 0 and the night's walk-forward or analysis never started | The pod is Pending. `kubectl -n freqtrade describe pod` says `Insufficient cpu` when the job requests more than its nodes have free (the analysis is pinned to razer-laptop by its volume; the walk-forward shards run on any node but hp-victus); TraderLabPodUnschedulable fires after 30 minutes and pages the fleet. The fix and the row for it are in home-config `apps/freqtrade/README.md` |
| The night has `walkforward_shard` rows but no `walkforward` row | A shard pod was killed (OOM, deadline) before it recorded itself, so no shard was last. `kubectl -n freqtrade get pods -l app=freqtrade-walkforward` shows which index failed; its folds run the next night |
| A walk-forward pod exits at once, its log ending in a `snapshot.py fetch` error | The snapshot is missing or stale: check the last `freqtrade-candles-publish` job's log, which prints the manifest digest and the files uploaded |
| A walk-forward index failed on `AWS Error SERVICE_UNAVAILABLE during GetObject` after `snapshot: ... retry 5/5` | MinIO answered 503 for longer than the fetch's retries (`RETRY_WAITS_S`, about 2 min, `lab/crypto/snapshot.py`). Shards on the CI hosts are preempted by CI pods (home-config `apps/actions-runner-controller/priorityclass.yaml`) and each replacement fetches the whole snapshot again, so a night of CI bursts puts many fetches on MinIO (tr-632). Check MinIO's pod and node; the folds run the next night |
| Every confidence row fails dry run and drift | Those gates need the strategy as a paper bot with enough closed trades for the sequences (a 0.3 SD edge takes about 130; drift rows written before migration 040 carry no gaps until the next analysis run); check it is in the roster |
