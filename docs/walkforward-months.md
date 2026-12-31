# Walk-forward out-of-sample months

Historical report: scoring modules named below describe revision `6c8a640`; those modules and their scheduled jobs are retired. Current engine evidence is described in [the pipeline](pipeline.md#system-results-and-gates).

Which test months the nightly walk-forward (`walkforward.py`) holds per strategy x venue, and why each month it lacks is missing. Each section is one dated read of the live `walkforward` table against one named run; a newer section supersedes the older one.

How a section is read: the expected months are `walkforward.folds()` for the live settings (every whole month before the lockbox whose 180-day training span starts on or after the venue's first candle), the first candle is `analyze.coverage()` over `data_coverage`, and each expected month is either an ok row, a failed row (its stored error), or no row. The rows' fold keys cannot be recomputed off the cluster (the candle digests read the lab's candle files), so a stored ok row may still be one the run counts in `folds_left`; the run's own counts say how many.

## 2026-12-11: run 227, drained, no key change

Run: `runs.id` 227, Job `freqtrade-walkforward-29949180`, 2026-12-11 01:00 to 01:05 UTC, ok, 4 shards, image `sha256:6d087e83...`. Live CronJob env as in the run-194 section; lockbox 2026-05-01, so the last OOS month is 2026-04. Candidates: SystemD (1d, pre-registered, expanding window) and DevilStra (4h).

This read meets the bar in CLAUDE.md "Reading runs": run 227 recorded `folds_left` 0 with `folds_run` 0, `folds_cached` 524, `folds_failed` 0, and the night before, run 222, ran exactly those 524 folds from scratch (0 cached), so no fold key changed between the two nights. The `walkforward` table holds 524 rows, all before the lockbox, all for these two strategies (the zoo's rows went with tr-575), and none was written after run 222. Every expected month therefore has a row: the "No row" column of the run-194 section is empty for both, and each pair's rows run unbroken from its first OOS month to 2026-04.

| Strategy | Venue | TF | OOS months | Rows | OK | OK spans | Failed (attempts 3) |
|---|---|---|---|---|---|---|---|
| DevilStra | binanceus | 4h | 2020-04 to 2026-04 | 73 | 54 | 2020-04 to 2023-07, 2025-03 to 2026-04 | 19 (2023-08 to 2025-02): base: no candles in this period (18); hyperopt: no candles in this period (2025-02) |
| DevilStra | kucoin | 4h | 2018-05 to 2026-04 | 96 | 96 | 2018-05 to 2026-04 | - |
| DevilStra | okx | 4h | 2018-08 to 2026-04 | 93 | 93 | 2018-08 to 2026-04 | - |
| SystemD | binanceus | 1d | 2020-04 to 2026-04 | 73 | 41 | 2020-08 to 2023-07, 2025-12 to 2026-04 | 32: warm-up 2020-04 to 2020-07 (4), warm-up 2023-08 to 2024-05 (10), no candles in this period 2024-06 to 2025-01 (8), warm-up 2025-02 to 2025-11 (10) |
| SystemD | kucoin | 1d | 2018-05 to 2026-04 | 96 | 92 | 2018-09 to 2026-04 | 4 (2018-05 to 2018-08): warm-up |
| SystemD | okx | 1d | 2018-08 to 2026-04 | 93 | 89 | 2018-12 to 2026-04 | 4 (2018-08 to 2018-11): warm-up |

"Warm-up" is `no candles left after the strategy's warm-up`, on the base test month, except the last month of each start-of-venue run (2020-07 binanceus, 2018-08 kucoin, 2018-11 okx), which fails it on the in-sample span (`is:`). Both causes are the candle limits the run-194 section names: the binanceus USD-pair hole (2023-08 to 2025-02) and the first months after a venue's first candle. SystemD on binanceus also fails warm-up on the 10 months before the hole's no-candle months and the 10 after them, so its first ok month after the hole is 2025-12, where DevilStra's is 2025-03. No defect: all 59 failed rows carry one of these errors.

## 2026-12-06: run 194, not yet drained

A snapshot from before tr-575 (#361) retired the zoo: every strategy below except the pre-registered system is gone from the repo, so its rows and defects 1 and 3 describe strategies the nightly no longer walks.

Run: `runs.id` 194, Job `freqtrade-walkforward-29941980`, started 2026-12-06 01:01 UTC, finished 06:01, ok, 4 shards. Live CronJob env: `WF_EXCHANGES=binanceus okx kucoin`, `WF_FOLDS` unset (0: full history), `WF_TRAIN_DAYS` default 180, `WF_SHARDS=4`, `WF_WORKERS=2`, `WF_BUDGET_S=16200`; lockbox 2026-05-01, so the last OOS month is 2026-04.

This read does not meet the bar in CLAUDE.md "Reading runs": no walk-forward run has recorded `folds_left` 0 since full history began (runs 41 to 194, 2026-11-14 to 2026-12-06, left 2,400 to 3,843). Run 194 planned 3,496 folds for its 16 candidates: 480 cached, 104 stored, 2,912 left. Of the 2,912, 2,486 are candidate months with no row; the other 426 (2,912 less 2,486, inferred, since the keys cannot be recomputed here) are stored rows whose key moved. At about 80 to 100 folds a night the backlog drains in about a month with no fold_key change, and a change to any fold_key input starts it over (cached fell to 38 on run 137). So for the candidates every "no row yet" month below is in `folds_left`. Read the table as a snapshot of a backlog still filling, which can name gaps but cannot judge a strategy yet.

First candle per venue (all whitelisted pairs backfilled), which bounds the first OOS month at first candle plus 180 days:

| Venue | 5m, 15m, 30m, 1h | 4h | 1d | 1m |
|---|---|---|---|---|
| binanceus | 2019-09-17 | 2019-09-17 | 2019-09-17 | 2025-02-19 |
| okx | 2018-01-11 | 2018-01-11 | 2018-01-11 | 2024-01-01 |
| kucoin | 2017-10-04 | 2017-10-18 | 2017-10-19 | 2024-01-01 |
| kraken | 2013-10-06 | 2013-10-06 | 2013-10-06 | 2024-01-01 |

### Gaps and their causes

No strategy x venue has a hole in the middle of its history: every month with no row is older than every stored month, the tail a newest-first walk has not reached.

- **Training span before the first candle.** No month before the "OOS months expected" start is walked: that month is the bound. The 1m strategies (BinHV45, ReinforcedSmoothScalp, Scalp, SmoothScalp) start at 2024-07 on okx and kucoin and 2025-09 on binanceus because 1m candles start 2024-01-01 there (2025-02-19 on binanceus).
- **Still in `folds_left`.** Every "No row yet" month of a run-194 candidate: 2,486 months over 49 strategy x venue pairs.
- **Not a candidate.** 11 strategies hold rows from before they left the top `WF_LIMIT` (16): ASDTSRockwellTrading, AverageStrategy, Bandtastic, CMCWinner, CandleBREAKAWAY, DevilStra, ReinforcedAverageStrategy, SampleStrategy, Strategy001, Supertrend, TechnicalExampleStrategy. Their 2,390 months with no row do not run while they stay out of the list. By design.
- **binanceus has no USD-pair candles 2023-08 to 2025-02.** Every binanceus fold whose test month falls there and that the walk has reached fails `base: no candles in this period` (or `hyperopt:` for its training span) and is stored with attempts 3, so it does not retry: 102 rows over Bandtastic, CMCWinner, CombinedBinHAndCluc, DCASafetyOrders, MultiRSI, UniversalMACD. Each strategy's failed span starts where its newest-first walk has reached so far (2023-08 to 2024-03); the earliest, 2023-08, is the nearest read of where the hole starts. The whitelist is all `/USD` pairs, and the span is when Binance.US ran without USD trading. A candle limit.
- **BtcTrend200 binanceus 2025-02 to 2025-10, warm-up after that hole.** 9 rows `no candles left after the strategy's warm-up`: its 200-day average needs 200 days of candles after binanceus USD trading came back. A candle limit.
- **Lockbox.** 36 binanceus rows (6 each for Bandtastic, CombinedBinHAndCluc, SampleStrategy, Strategy001, Supertrend, UniversalMACD) test months from 2026-05 on, stored before the lockbox moved; no reader takes them (`test_no_reader_takes_a_stored_fold_whose_test_month_is_in_the_lockbox`). Not counted below.

Defects, one fix row each. None is on the board yet: `notes ptask add` refuses them under the intake hold the human set 2026-12-05, and ask RYEEQS (2026-12-06) asks whether to file them anyway. Until then this list is their record.

1. **Closed moot (tr-631, 2026-12-09). BtcTrend200 on kraken has 0 OOS months.** tr-575 deleted BtcTrend200, and `[preregistered]` (in `lab/core/gates.toml`, merged in by `load_config()`) now holds only `SystemD = []`, which adds no venue. The gap below returns only if a pre-registered strategy adds a venue outside `WF_EXCHANGES`. `lab/jobs.toml:22` runs `snapshot fetch $WF_EXCHANGES`, so the walk-forward pod has no kraken candle files, though `[preregistered]` added kraken for BtcTrend200 and `plan()` trusts `data_coverage`. All 5 kraken rows (2025-12 to 2026-04) store `base: no candles in this period` with attempts 3 and the same candle digest. Fix: fetch every venue `venues()` returns, and have `plan()` skip a venue with no candle files instead of storing no-data folds; the digest moves once the files exist, so the folds rerun on their own.
2. **Closed (tr-633, 2026-12-10). No run had reached `folds_left` 0** (runs 41 to 208). Run 222 (job freqtrade-walkforward-29947740, 2026-12-10 01:01 to 04:05 UTC, image sha-da36aee, which carries tr-629 #372) recorded `folds_left` 0: 524 folds stored, 0 cached, 0 failed, and 205 table strategies with no file in the image left out. The 12-08 run had left 3,423. Before: measured over runs 137 to 208 (tr-629), about 3,500 folds planned over 16 zoo candidates and about 90 stored a night, so a clean drain needed about 39 nights. #361 retired the zoo and tr-629 made the walk-forward skip a strategy whose file the image no longer has. Run 222 cached 0 folds, so every fold key changed that night; per CLAUDE.md "Reading runs" the section from a drained run waits for the next night with no key change.
3. **Closed moot (tr-631, 2026-12-09). SqueezeBreakout binanceus 2025-03 crashed hyperopt.** `hyperopt exit 1: Fatal exception! | ValueError: min() iterable argument is empty`, attempts 1 (it retries up to 3). The cause was never found: the 2025-03 binanceus folds of CMCWinner, CombinedBinHAndCluc, DCASafetyOrders, MultiRSI and UniversalMACD, with the same training span, stored ok, so it is specific to SqueezeBreakout on that span. tr-575 (#361) deleted SqueezeBreakout with the zoo, so the fold never runs again, and SystemD, the one strategy still walked, is pre-registered (`lab/core/gates.toml` `[preregistered]`), so its folds never call hyperopt.

### Per strategy x venue

"OK first to last" is the span of ok rows; "Failed" counts failed rows before the lockbox with their stored errors; "No row yet" counts expected months with no row, oldest to newest.

Run-194 candidates:

| Strategy | Venue | TF | OOS months expected | Expected | OK stored | OK first to last | Failed | No row yet |
|---|---|---|---|---|---|---|---|---|
| ADXMomentum | binanceus | 1h | 2020-04 to 2026-04 | 73 | 12 | 2025-05 to 2026-04 | - | 61 (2020-04 to 2025-04) |
| ADXMomentum | kucoin | 1h | 2018-05 to 2026-04 | 96 | 49 | 2022-04 to 2026-04 | - | 47 (2018-05 to 2022-03) |
| ADXMomentum | okx | 1h | 2018-08 to 2026-04 | 93 | 32 | 2023-09 to 2026-04 | - | 61 (2018-08 to 2023-08) |
| BinHV27 | binanceus | 5m | 2020-04 to 2026-04 | 73 | 12 | 2025-05 to 2026-04 | - | 61 (2020-04 to 2025-04) |
| BinHV27 | kucoin | 5m | 2018-05 to 2026-04 | 96 | 11 | 2025-06 to 2026-04 | - | 85 (2018-05 to 2025-05) |
| BinHV27 | okx | 5m | 2018-08 to 2026-04 | 93 | 12 | 2025-05 to 2026-04 | - | 81 (2018-08 to 2025-04) |
| BinHV45 | binanceus | 1m | 2025-09 to 2026-04 | 8 | 8 | 2025-09 to 2026-04 | - | - |
| BinHV45 | kucoin | 1m | 2024-07 to 2026-04 | 22 | 6 | 2025-11 to 2026-04 | - | 16 (2024-07 to 2025-10) |
| BinHV45 | okx | 1m | 2024-07 to 2026-04 | 22 | 22 | 2024-07 to 2026-04 | - | - |
| BtcTrend200 | binanceus | 1d | 2020-04 to 2026-04 | 73 | 6 | 2025-11 to 2026-04 | 9 (2025-02 to 2025-10): no candles left after the strategy's warm-up (base and is) | 58 (2020-04 to 2025-01) |
| BtcTrend200 | kraken | 1d | 2014-05 to 2026-04 | 144 | 0 | none | 5 (2025-12 to 2026-04): base: no candles in this period | 139 (2014-05 to 2025-11) |
| BtcTrend200 | kucoin | 1d | 2018-05 to 2026-04 | 96 | 15 | 2025-02 to 2026-04 | - | 81 (2018-05 to 2025-01) |
| BtcTrend200 | okx | 1d | 2018-08 to 2026-04 | 93 | 27 | 2024-02 to 2026-04 | - | 66 (2018-08 to 2024-01) |
| ClucMay72018 | binanceus | 5m | 2020-04 to 2026-04 | 73 | 12 | 2025-05 to 2026-04 | - | 61 (2020-04 to 2025-04) |
| ClucMay72018 | kucoin | 5m | 2018-05 to 2026-04 | 96 | 27 | 2024-02 to 2026-04 | - | 69 (2018-05 to 2024-01) |
| ClucMay72018 | okx | 5m | 2018-08 to 2026-04 | 93 | 32 | 2023-09 to 2026-04 | - | 61 (2018-08 to 2023-08) |
| CofiBitStrategy | binanceus | 5m | 2020-04 to 2026-04 | 73 | 12 | 2025-05 to 2026-04 | - | 61 (2020-04 to 2025-04) |
| CofiBitStrategy | kucoin | 5m | 2018-05 to 2026-04 | 96 | 26 | 2024-03 to 2026-04 | - | 70 (2018-05 to 2024-02) |
| CofiBitStrategy | okx | 5m | 2018-08 to 2026-04 | 93 | 11 | 2025-06 to 2026-04 | - | 82 (2018-08 to 2025-05) |
| CombinedBinHAndCluc | binanceus | 5m | 2020-04 to 2026-04 | 73 | 14 | 2025-03 to 2026-04 | 18 (2023-09 to 2025-02): base: no candles in this period; hyperopt: no candles in this period | 41 (2020-04 to 2023-08) |
| CombinedBinHAndCluc | kucoin | 5m | 2018-05 to 2026-04 | 96 | 12 | 2025-05 to 2026-04 | - | 84 (2018-05 to 2025-04) |
| CombinedBinHAndCluc | okx | 5m | 2018-08 to 2026-04 | 93 | 49 | 2022-04 to 2026-04 | - | 44 (2018-08 to 2022-03) |
| DCASafetyOrders | binanceus | 1h | 2020-04 to 2026-04 | 73 | 14 | 2025-03 to 2026-04 | 12 (2024-03 to 2025-02): base: no candles in this period; hyperopt: no candles in this period | 47 (2020-04 to 2024-02) |
| DCASafetyOrders | kucoin | 1h | 2018-05 to 2026-04 | 96 | 49 | 2022-04 to 2026-04 | - | 47 (2018-05 to 2022-03) |
| DCASafetyOrders | okx | 1h | 2018-08 to 2026-04 | 93 | 6 | 2025-11 to 2026-04 | - | 87 (2018-08 to 2025-10) |
| EMASkipPump | binanceus | 5m | 2020-04 to 2026-04 | 73 | 12 | 2025-05 to 2026-04 | - | 61 (2020-04 to 2025-04) |
| EMASkipPump | kucoin | 5m | 2018-05 to 2026-04 | 96 | 48 | 2022-05 to 2026-04 | - | 48 (2018-05 to 2022-04) |
| EMASkipPump | okx | 5m | 2018-08 to 2026-04 | 93 | 26 | 2024-03 to 2026-04 | - | 67 (2018-08 to 2024-02) |
| GridLadder | binanceus | 1h | 2020-04 to 2026-04 | 73 | 6 | 2025-11 to 2026-04 | - | 67 (2020-04 to 2025-10) |
| GridLadder | kucoin | 1h | 2018-05 to 2026-04 | 96 | 32 | 2023-09 to 2026-04 | - | 64 (2018-05 to 2023-08) |
| GridLadder | okx | 1h | 2018-08 to 2026-04 | 93 | 49 | 2022-04 to 2026-04 | - | 44 (2018-08 to 2022-03) |
| MultiRSI | binanceus | 5m | 2020-04 to 2026-04 | 73 | 14 | 2025-03 to 2026-04 | 18 (2023-09 to 2025-02): base: no candles in this period; hyperopt: no candles in this period | 41 (2020-04 to 2023-08) |
| MultiRSI | kucoin | 5m | 2018-05 to 2026-04 | 96 | 48 | 2022-05 to 2026-04 | - | 48 (2018-05 to 2022-04) |
| MultiRSI | okx | 5m | 2018-08 to 2026-04 | 93 | 31 | 2023-10 to 2026-04 | - | 62 (2018-08 to 2023-09) |
| ReinforcedSmoothScalp | binanceus | 1m | 2025-09 to 2026-04 | 8 | 6 | 2025-11 to 2026-04 | - | 2 (2025-09 to 2025-10) |
| ReinforcedSmoothScalp | kucoin | 1m | 2024-07 to 2026-04 | 22 | 22 | 2024-07 to 2026-04 | - | - |
| ReinforcedSmoothScalp | okx | 1m | 2024-07 to 2026-04 | 22 | 6 | 2025-11 to 2026-04 | - | 16 (2024-07 to 2025-10) |
| Scalp | binanceus | 1m | 2025-09 to 2026-04 | 8 | 6 | 2025-11 to 2026-04 | - | 2 (2025-09 to 2025-10) |
| Scalp | kucoin | 1m | 2024-07 to 2026-04 | 22 | 6 | 2025-11 to 2026-04 | - | 16 (2024-07 to 2025-10) |
| Scalp | okx | 1m | 2024-07 to 2026-04 | 22 | 6 | 2025-11 to 2026-04 | - | 16 (2024-07 to 2025-10) |
| SmoothScalp | binanceus | 1m | 2025-09 to 2026-04 | 8 | 8 | 2025-09 to 2026-04 | - | - |
| SmoothScalp | kucoin | 1m | 2024-07 to 2026-04 | 22 | 22 | 2024-07 to 2026-04 | - | - |
| SmoothScalp | okx | 1m | 2024-07 to 2026-04 | 22 | 5 | 2025-12 to 2026-04 | - | 17 (2024-07 to 2025-11) |
| SqueezeBreakout | binanceus | 1h | 2020-04 to 2026-04 | 73 | 13 | 2025-04 to 2026-04 | 1 (2025-03): hyperopt exit 1, ValueError: min() iterable argument is empty | 59 (2020-04 to 2025-02) |
| SqueezeBreakout | kucoin | 1h | 2018-05 to 2026-04 | 96 | 26 | 2024-03 to 2026-04 | - | 70 (2018-05 to 2024-02) |
| SqueezeBreakout | okx | 1h | 2018-08 to 2026-04 | 93 | 26 | 2024-03 to 2026-04 | - | 67 (2018-08 to 2024-02) |
| UniversalMACD | binanceus | 5m | 2020-04 to 2026-04 | 73 | 14 | 2025-03 to 2026-04 | 17 (2023-10 to 2025-02): base: no candles in this period; hyperopt: no candles in this period | 42 (2020-04 to 2023-09) |
| UniversalMACD | kucoin | 5m | 2018-05 to 2026-04 | 96 | 11 | 2025-06 to 2026-04 | - | 85 (2018-05 to 2025-05) |
| UniversalMACD | okx | 5m | 2018-08 to 2026-04 | 93 | 11 | 2025-06 to 2026-04 | - | 82 (2018-08 to 2025-05) |

Not candidates in run 194 (their months with no row do not run):

| Strategy | Venue | TF | OOS months expected | Expected | OK stored | OK first to last | Failed | No row |
|---|---|---|---|---|---|---|---|---|
| ASDTSRockwellTrading | binanceus | 5m | 2020-04 to 2026-04 | 73 | 12 | 2025-05 to 2026-04 | - | 61 (2020-04 to 2025-04) |
| ASDTSRockwellTrading | kucoin | 5m | 2018-05 to 2026-04 | 96 | 12 | 2025-05 to 2026-04 | - | 84 (2018-05 to 2025-04) |
| ASDTSRockwellTrading | okx | 5m | 2018-08 to 2026-04 | 93 | 12 | 2025-05 to 2026-04 | - | 81 (2018-08 to 2025-04) |
| AverageStrategy | binanceus | 4h | 2020-04 to 2026-04 | 73 | 12 | 2025-05 to 2026-04 | - | 61 (2020-04 to 2025-04) |
| AverageStrategy | kucoin | 4h | 2018-05 to 2026-04 | 96 | 12 | 2025-05 to 2026-04 | - | 84 (2018-05 to 2025-04) |
| AverageStrategy | okx | 4h | 2018-08 to 2026-04 | 93 | 12 | 2025-05 to 2026-04 | - | 81 (2018-08 to 2025-04) |
| Bandtastic | binanceus | 15m | 2020-04 to 2026-04 | 73 | 30 | 2022-04 to 2026-04 | 19 (2023-08 to 2025-02): base: no candles in this period; hyperopt: no candles in this period | 24 (2020-04 to 2022-03) |
| Bandtastic | kucoin | 15m | 2018-05 to 2026-04 | 96 | 18 | 2024-11 to 2026-04 | - | 78 (2018-05 to 2024-10) |
| Bandtastic | okx | 15m | 2018-08 to 2026-04 | 93 | 32 | 2023-09 to 2026-04 | - | 61 (2018-08 to 2023-08) |
| CMCWinner | binanceus | 15m | 2020-04 to 2026-04 | 73 | 14 | 2025-03 to 2026-04 | 18 (2023-09 to 2025-02): base: no candles in this period; hyperopt: no candles in this period | 41 (2020-04 to 2023-08) |
| CMCWinner | kucoin | 15m | 2018-05 to 2026-04 | 96 | 32 | 2023-09 to 2026-04 | - | 64 (2018-05 to 2023-08) |
| CMCWinner | okx | 15m | 2018-08 to 2026-04 | 93 | 49 | 2022-04 to 2026-04 | - | 44 (2018-08 to 2022-03) |
| CandleBREAKAWAY | binanceus | 1h | 2020-04 to 2026-04 | 73 | 3 | 2026-02 to 2026-04 | - | 70 (2020-04 to 2026-01) |
| CandleBREAKAWAY | kucoin | 1h | 2018-05 to 2026-04 | 96 | 9 | 2025-08 to 2026-04 | - | 87 (2018-05 to 2025-07) |
| CandleBREAKAWAY | okx | 1h | 2018-08 to 2026-04 | 93 | 10 | 2025-07 to 2026-04 | - | 83 (2018-08 to 2025-06) |
| DevilStra | binanceus | 4h | 2020-04 to 2026-04 | 73 | 9 | 2025-08 to 2026-04 | - | 64 (2020-04 to 2025-07) |
| DevilStra | kucoin | 4h | 2018-05 to 2026-04 | 96 | 9 | 2025-08 to 2026-04 | - | 87 (2018-05 to 2025-07) |
| DevilStra | okx | 4h | 2018-08 to 2026-04 | 93 | 2 | 2026-03 to 2026-04 | - | 91 (2018-08 to 2026-02) |
| ReinforcedAverageStrategy | binanceus | 4h | 2020-04 to 2026-04 | 73 | 12 | 2025-05 to 2026-04 | - | 61 (2020-04 to 2025-04) |
| ReinforcedAverageStrategy | kucoin | 4h | 2018-05 to 2026-04 | 96 | 11 | 2025-06 to 2026-04 | - | 85 (2018-05 to 2025-05) |
| ReinforcedAverageStrategy | okx | 4h | 2018-08 to 2026-04 | 93 | 11 | 2025-06 to 2026-04 | - | 82 (2018-08 to 2025-05) |
| SampleStrategy | binanceus | 5m | 2020-04 to 2026-04 | 73 | 11 | 2025-06 to 2026-04 | - | 62 (2020-04 to 2025-05) |
| SampleStrategy | kucoin | 5m | 2018-05 to 2026-04 | 96 | 11 | 2025-06 to 2026-04 | - | 85 (2018-05 to 2025-05) |
| SampleStrategy | okx | 5m | 2018-08 to 2026-04 | 93 | 11 | 2025-06 to 2026-04 | - | 82 (2018-08 to 2025-05) |
| Strategy001 | binanceus | 5m | 2020-04 to 2026-04 | 73 | 11 | 2025-06 to 2026-04 | - | 62 (2020-04 to 2025-05) |
| Strategy001 | kucoin | 5m | 2018-05 to 2026-04 | 96 | 11 | 2025-06 to 2026-04 | - | 85 (2018-05 to 2025-05) |
| Strategy001 | okx | 5m | 2018-08 to 2026-04 | 93 | 11 | 2025-06 to 2026-04 | - | 82 (2018-08 to 2025-05) |
| Supertrend | binanceus | 1h | 2020-04 to 2026-04 | 73 | 11 | 2025-06 to 2026-04 | - | 62 (2020-04 to 2025-05) |
| Supertrend | kucoin | 1h | 2018-05 to 2026-04 | 96 | 11 | 2025-06 to 2026-04 | - | 85 (2018-05 to 2025-05) |
| Supertrend | okx | 1h | 2018-08 to 2026-04 | 93 | 11 | 2025-06 to 2026-04 | - | 82 (2018-08 to 2025-05) |
| TechnicalExampleStrategy | binanceus | 5m | 2020-04 to 2026-04 | 73 | 11 | 2025-06 to 2026-04 | - | 62 (2020-04 to 2025-05) |
| TechnicalExampleStrategy | kucoin | 5m | 2018-05 to 2026-04 | 96 | 11 | 2025-06 to 2026-04 | - | 85 (2018-05 to 2025-05) |
| TechnicalExampleStrategy | okx | 5m | 2018-08 to 2026-04 | 93 | 11 | 2025-06 to 2026-04 | - | 82 (2018-08 to 2025-05) |

