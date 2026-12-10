# Strategy coverage: every strategy in dry run, every family as a trial

Two questions from 2026-11-09: can every strategy run as a dry-run bot, and does the repo cover every strategy family people trade. Numbers measured on home-k3s that day.

## Every strategy in dry run

### What one bot costs

| Resource | Per bot | Source |
|---|---|---|
| Memory in use | about 320 MiB (308 to 351 across the 12 league bots) | `kubectl top pods -n freqtrade` |
| Memory request / limit | 256 Mi / 768 Mi | home-config `apps/freqtrade/statefulset.yaml` |
| CPU | 6 to 15 m | `kubectl top pods` |
| PVC | 1 Gi claimed on local-path, under 1 MiB used (488 K after 5 days) | `du` in league-1 |
| Candle calls | one OHLCV call per pair per new candle: 10 pairs on a 5m strategy is 2 a minute, on a 1m strategy 10 | freqtrade refresh, 10-pair whitelists |

Freqtrade runs one strategy per process, so many strategies per bot means one process each anyway. Three ways to share a bot were looked at and dropped:

- Several freqtrade processes in one pod: each still needs its own roughly 300 MiB (Python, ccxt, pandas), so the only saving is the PVC, which local-path does not really reserve. It breaks the one-pod-one-row roster that ingest, the watcher and the metrics read.
- Producer and consumer mode: a consumer gets the producer's analysed dataframe, which holds one strategy's indicators, so the other strategies would not run their own logic.
- One strategy that ORs every signal: that is a new strategy, and it forward-tests none of the originals. Running strategies together is what `lab/crypto/mixtures.py` scores.

### What every strategy on one venue costs

This sizing is from before tr-575 retired the zoo; today the only tradable class is SystemD. Then, 61 strategy classes were on disk. Leaving out templates, exit examples, the lookahead-biased controls and the futures research (the `skip_families` of `[strategies]` in `lab/crypto/cohorts.toml`), 52 could trade: 23 on 5m, 12 on 1h, 6 on 1m, 5 on 4h, 3 on 15m, 3 on 1d.

| Venue | Calls a minute for 52 bots | Venue public limit | Fits |
|---|---|---|---|
| binanceus | 110 (about 220 request weight) | 1200 weight a minute per IP | yes, at 18% |
| kraken | 110 | about 1 call a second per IP (Kraken's published guidance; unmeasured) | no: almost twice the limit |
| coinbase | 110 | 10 calls a second per IP | yes, but its 2.4% round trip ends nearly every backtest in ruin, so the bots would mostly measure fees |

On binanceus the cohort needs about 16 GiB of memory in use, 13 GiB requested, and 52 PVCs. The amd64 nodes have room: requests sit at 13% (hp-victus), 19% (asus-laptop) and 21% (razer-laptop) of allocatable memory. Every pod shares the cluster's one public address with the backfill job, so the cohort gets half of binanceus' limit (`[strategies.budget]`) and the picker refuses a cohort over it.

### What dry run adds

Dry run adds no trial: a strategy file in the repo is a trial whether or not a bot runs it, and the nightly analysis reruns each strategy's current month every night, so every strategy is already tested on candles that did not exist when it was written. What a bot adds is what the backtest leaves out: live fills, fees on real order books, candles arriving late. The `drift` table compares the two, and it needs weeks of trades per bot. That is the reason to run every strategy: drift per strategy. Edge still comes from the backtests.

### Recommendation and what was built

Run every tradable strategy on binanceus only, one bot each, under its own settings: the `strategies` cohort.

- `python -m lab.crypto.cohorts pick strategies` prints the rows: every loadable, lookahead-clean strategy from the newest discovery outside the skipped families, overlay `base`, refused when the venue's candle calls pass its budget.
- `ci/cohort_roster.py strategies` opens the home-config PR that appends them. It now skips a row that would run a strategy, exchange and overlay a bot already runs, so the league's Bandtastic, Strategy001 and Supertrend on binanceus are not doubled: 49 new bots.
- Seeding waits for the image with this change to deploy; a person merges the roster PR, as with every cohort.

## Strategy families

Every family marked retired below left the repo with the zoo (tr-575, 2026-12): only the system (`user_data/strategies/system/`) and the bias controls (`lookahead_bias/`) are still scanned. Their trials stay in the register, so each one still counts toward deflation. The table records what was tried.

Status is `scanned` (in `user_data/strategies/`, backtested nightly, a counted trial), `staged` (in `lab/families/`, loads and is checked but adds no trials; none today) or `blocked`. The generated families run each strategy on a timeframe ladder (15m, 1h, 4h, 1d) for the holding-period axis below; the candlestick family stays on 1h, as it is already the largest. The family of each scanned class is in `lab/crypto/families.toml`.

| Family | Status | In the repo |
|---|---|---|
| Trend | retired | 10 hand-written (MA crosses, Supertrend, ADX); `user_data/strategies/trend/` Donchian ensemble, 2 settings on 4 timeframes |
| Breakout | retired | Diamond, SqueezeBreakout; `user_data/strategies/breakout/` ATR, Keltner and squeeze breakouts on 4 timeframes (squeeze on all but 1h, where SqueezeBreakout is) |
| Chart patterns | retired | `user_data/strategies/chart/`, 5 long signals from the causal numeric detector in `lab/patterns.py`, on 4 timeframes |
| Mean reversion | retired | 24 hand-written (RSI, Bollinger, CCI dips); `user_data/strategies/range/` flat-climate z-score, 2 windows on 4 timeframes |
| Momentum | retired | 8 MACD-style; TSMomentum and XSMomentumRotation (new): time-series and cross-sectional |
| Grid | retired | GridLadder (new): layers a step apart under a 72-hour mean, each sold a step up |
| DCA as a strategy | retired | DCASafetyOrders (new): base order, four scaled safety orders, one take profit on the average. Plain buy-every-week DCA has no exit, so it is not a trade strategy; the book scores holding BTC instead |
| Pairs, long leg | retired | RatioRevert (new): buy a coin cheap against BTC. Unhedged, so it carries the market as well |
| Candlestick and count patterns | retired | PatternRecognition, TDSequential; `user_data/strategies/candles/`, 47 bullish TA-Lib patterns with a fixed exit |
| Time based | retired | HourBasedStrategy; `user_data/strategies/clock/` a set UTC hour (20:00, held 8 h) and the weekend (Saturday 00:00, held 48 h), each on the timeframes whose candles close then |
| Volume flow | retired | `user_data/strategies/flow/` a volume surge on an up close and on-balance volume at a new high before the close, on 4 timeframes |
| FreqAI ML | retired | `user_data/strategies/ml/` LightGBM, over the last `ML_DAYS` on the trader-ml image (a load failure on the plain one); a bounded lookahead check, no recursive check or walk-forward yet (README, Generated families and Bias) |

| Pairs, market neutral | blocked | the short leg needs margin or futures; `lab/crypto/league.py` runs spot only |
| Funding carry and basis | paper, one leg | the futures league (`lab/futures/paper.py`, daily) shorts a perpetual whose funding is high, with funding charged; the long spot leg is not paired. Measured offline in [carry.md](carry.md): it paid in 2024 and not since |
| Shorts on a trend or a bust | gate by hand | futures: `lab/futures/gate.py` judges BustShort-family research (DonchianLongShort, CarverLongShort64 and 16, docs/short-bust.md) net of funding; the paper league trades funding only, not these yet |
| Cross-venue spread | blocked | needs inventory on two exchanges and two legs at once; a freqtrade bot trades one exchange. The event-contract version is `lab/events/` cross-venue gaps |
| Market making | blocked by the backtester | freqtrade fills a limit order when price touches it, with no queue position, so a maker's edge cannot be measured; it would read as free money |

The 30 strategies of Carver's *Advanced Futures Trading Strategies* map onto these families, with what each needs before we can use it, in [carver-afts.md](carver-afts.md).


`MLLightGBMBaseline`, the one FreqAI strategy, was retired with the zoo in tr-575 (#361, merged 2026-12-09 06:38 UTC). Its last nightly, analysis run 214 (2026-12-09 02:47 to 08:56 UTC, job freqtrade-analysis-29946405 Complete), ran 9,401 chunks over 209 strategies with 0 failed and `chunks_left` 0, skipped it only on Kraken (FreqAI needs OHLCV history that API lacks), and logged no FreqAI "removing model folder" line on binanceus, coinbase, kucoin or okx (tr-593). The 2026-12-10 run pruned its `backtest_chunks` rows, so only its four `as-is` rows in `trials` remain.


## Diversity: what "different" means here

The catalogue above says which mechanisms exist. A strategy's label does not prove it behaves differently, so diversity is defined by what each strategy does in its own results. The model is a quality-diversity archive (MAP-Elites, Mouret and Clune 2015): a few descriptor axes cut the space into cells, each cell keeps its best strategy (its elite), and an empty cell is a gap to fill in backtest. Every axis is read from tables the nightly analysis already writes.

| Axis | Buckets | Read from |
|---|---|---|
| Mechanism | the family in `lab/crypto/families.toml` | the family tag, checked against returns (below) |
| Holding period | median trade under 1 h, 1 h to 1 day, 1 to 7 days, over 7 days | trade durations |
| Climate it earns in | each BTC trend bucket (up, down, flat) by volatility tercile where the interval's low end is above 0 | `lab/crypto/scorecard.py`, /book "By market climate" |
| Venue | binanceus, coinbase, kraken, okx, kucoin | the backtest's exchange |
| Trade frequency | trades a month, in terciles across the scanned strategies | trade counts |

- **A cell's elite** is the strategy x venue with the highest low end of the 365-day Sharpe interval among those in the cell, the same score `aggressive` ranks by. `lab/crypto/diversity.py` builds the cells from `[diversity]` in `lab/crypto/suggest.toml`; /coverage shows them folded onto family x holding period and family x climate, a dash for each gap.
- **Two strategies are one** when their daily returns correlate at |rho| over 0.5 (the correlation matrix behind the `max_rho` promote gate), whatever cells they sit in. A family tag that disagrees with that, such as a "trend" strategy at rho 0.9 with a mean-reversion one, is fixed in `lab/crypto/families.toml`.
- **A diverse pick** is greedy: the best elite first, then each next elite whose edge before fees is above 0 on its own venue and on okx or kucoin, and whose BTC-residual daily returns have |rho| 0.5 or under to every one already picked (`kind = "archive"` in `lab/crypto/cohorts.toml`, `lab/crypto/cohorts.py` `pick_archive`). BTC is taken out first because it is the one source most strategies share: on 2026-11-09 the first principal component of the binanceus 365-day matrix was 28% of the variance at rho 0.84 with BTC, and the effective count was 10.9 raw, 27.6 with BTC removed (tr-211). The pick prints the picks' residual effective count beside that of the same number of best elites with no cut; it is a report, not a gate.
- **Residual clusters** are the bets the returns say there are, shown on /coverage beside the family labels, which are weak (within-family rho 0.28, across families 0.19, tr-211). The nightly analysis (`lab/crypto/analyze.py` `cluster_rows`, `lab/crypto/diversity.py` `clusters`) takes BTC out of each series' last 365 days per venue, then clusters on 1 - |rho| with average linkage cut at the same 0.5, into `residual_clusters`; `residual_venues` keeps each venue's cluster count and residual effective count. A cluster holding several families is one bet under several names.

### Search wide, forward-test few

New variants go into the backtest, where they are counted trials. Bots are the scarce part: one roster row each, about 320 MiB, a PVC, and a share of the venue's candle budget. So "more of everything" means more strategies, timeframes and venues backtested to fill empty cells, and "more cohorts" means a few cohorts, each answering one question.

Every cohort in `lab/crypto/cohorts.toml` states its question, pick rule, bot count and candle budget:

| Cohort | Question it answers | Pick rule | Bots |
|---|---|---|---|
| `league` | how do the hand-picked starters run live | by hand | 12 |
| `aggressive` | do the near-misses hold up live | top 4 by Sharpe low end, best overlay each, on 3 venues | 12 |
| `strategies` | what does every strategy leave out of its backtest (fills, fees, live candles) | every tradable strategy on binanceus | 49 |
| `diverse` | does each different way of making money hold up live | `kind = "archive"`: one diverse pick per filled cell on binanceus, 1 h or slower, at most 16 | up to 16 |

Each cohort's roster names start with its first three letters, so `lab/crypto/cohorts.py` refuses two cohorts that share them.

### The strategy card

What a strategy's page answers at a glance (its "At a glance" card, per venue): return a year over the 365-day window with the 90% intervals of its Sharpe and of its return per trade, win rate (wins-losses, against the breakeven win rate its prices imply: 1 over the average decimal odds for an event contract) beside the payoff ratio (average win over average loss) and the return per trade again with every win cut to half its size (`[diversity] payoff_haircut`, since backtest wins shrink out of sample), trades a month, median holding time, timeframe, the climates where its low end is above 0, walk-forward months out of sample, and which gates it passes or misses. Each field comes from a table above. A missing input reads as missing ("no out-of-sample months"), never as a blank or a zero.

## Every added strategy raises the bar

Each strategy added here is a trial, and so is each venue it runs on. The deflated Sharpe compares every strategy with the best Sharpe luck alone would give across the effective number of strategies tried, so six new families on five venues add about 30 series to the 251 behind the 365-day window. The effective count (12.1 on 2026-11-09) grows by less than that, since the count discounts correlated series. That is the cost of coverage, and it is why the trial register (922 rows) keeps every trial even after its file is gone.

How fast the bar rises: the best Sharpe luck gives grows about as the square root of 2 ln N over N effective trials, so 2.23 standard errors at an effective count of 12, 2.80 at 50 and 3.26 at 200. Going from 12 to 200 raises the bar by about 46%. A near-copy of a strategy already scanned barely moves the effective count, and it also finds nothing new, so a new strategy earns its place by filling an empty cell.

## Control set (tr-67)

Retiring strategies cannot lower the bar honestly: their trials stay in the register. Retiring saves compute and nothing else. On the 2026-11-09 365-day binanceus window, the proposal:

- Keep as the control set: the best of each family by the low end of the Sharpe interval (BinHV45, CombinedBinHAndCluc, ClucMay72018, BinHV27, UniversalMACD, SwingHighToSky, Bandtastic, MACDStrategy_crossed, MultiMa, PatternRecognition, Diamond, HourBasedStrategy), the null control DoesNothingStrategy, the three lookahead-biased controls and every strategy added here.
- Candidates to retire from the nightly backtests: the fee churners with thousands of trades and a Sharpe interval wholly under -5 (Scalp, ASDTSRockwellTrading, CofiBitStrategy, SmoothScalp, ReinforcedSmoothScalp). Retiring them is a separate PR and a person's call.
