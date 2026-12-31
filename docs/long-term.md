# Long term against short term

Historical report: scoring modules named below describe revision `6c8a640`; those modules and their scheduled jobs are retired. Current engine evidence is described in [the pipeline](pipeline.md#system-results-and-gates).

The written answer to work order 7 of the real-money plan (calm-lagoon, tr-110): does an active strategy beat holding BTC, BTC and ETH, monthly DCA, a 200-day trend filter, or cash in T-bills, on return, drawdown and tax drag? Numbers are from the live trader DB, read on 2026-12-01 after the 02:45 analysis and the 01:00 walk-forward. Nothing here trades: a core holding is the human's own purchase, and the guard rules in [live.md](live.md) and [the real-money bar](pipeline.md#the-real-money-bar) still govern any active sleeve.

## Recommendation

Hold a core position of BTC and keep the active sleeve at zero for now. Active money waits until a strategy clears the real-money bar. When one does, it gets its own sleeve, inside the $500 Stage 1 cap, held apart from the core.

- **Core: buy and hold BTC.** Over the whole shared history (2016-12-05 to 2026-11-30) it made 77.5x before tax and 65.9x after, 52% a year after tax, and tax took 15% of the gain because every lot is long term. The cost is drawdown: 84% at worst, 73% in the last 5 years, 40% in the last year. Size it so an 80% fall is bearable.
- **Lower-drawdown core: BTC above its 200-day mean.** It roughly halves the drawdown (34% over 3 and 5 years, against 53% and 73% for hold) and beat hold before tax over the last 1, 3 and 5 years. Over the whole history it made less (60.3x before tax, 39.0x after), and tax drag is twice as heavy: 28% to 35% of the gain, because 30 to 72 switches over a window realize short-term gains. In a taxable account, hold wins after tax over the long run. The filter is the right pick only where its drawdown matters more than that drag, or in an account where the switches are not taxed (a CPA question, Human decision 7). The pre-registered `BtcTrend200` candidate (tr-8 P3, PR #298) is the same rule, run as a paper strategy on Kraken.
- **Not BTC and ETH, half each.** It led over the whole history (160.5x) only because of ETH's 2017 run. It lost in the last 1, 3 and 5 years (-39.7%, +18.5%, -30.4%) and had the deepest drawdown of any row, 93%.
- **Monthly DCA is a habit with no edge.** Lump-sum hold beat it over the last 3 years (+56.5% against -16.7%) and the whole history (+7,754% against +597%). DCA did better over the last 1 and 5 years (-21.1% against -34.6%, +36.2% against +3.6%), because it kept buying through the falls. Use it if buying in steps makes the core easier to hold; it adds no return.
- **Cash at 4.4% beat everything over the last year.** BTC fell 35% from 2025-11-30 to 2026-11-30. T-bills returned 4.4% (3.3% after tax at the 24% guess), and the trend filter was the only crypto row above zero (+2.2%). Over 3 and 5 years cash is the floor: 13.8% and 24.0% before tax, 10.4% and 17.9% after.
- **Active sleeve: zero today.** On the same DB, 71 of 1,013 strategy-venue rows are scored and none is ready. Ten rows clear the excess-over-hold gate (the low end of the capital-share excess return over hold is above zero), and every one of them fails other gates (next section). An active strategy also pays the heaviest tax drag: at the 24% short-term guess against hold's 15% long-term, it must make about 12% more gain than hold before tax (0.85 / 0.76) just to match it after tax, and more again because hold defers its tax to the sale.

## The benchmark rows

From the `benchmarks` table, rebuilt by every analysis from daily BTC and ETH closes (`book.py` `benchmark_rows`). Every row in a window starts on the same day. A fee of 0.4% a side (`[book] benchmark_fee`) is taken on each buy and sell. Tax is 24% short term and 15% long term (`[book] tax_short`, `tax_long`), labelled guesses until a CPA answers; this is not tax advice. Drag is the share of the pre-tax gain that tax takes. DCA's return is the mean over its monthly lots, so it has no annual rate.

| Window | Row | Return | A year | Worst drawdown | After tax | Drag | Trades |
|---|---|---|---|---|---|---|---|
| 1y (from 2025-11-30) | Hold BTC | -34.6% | -34.7% | 39.6% | -34.6% | none (a loss) | 2 |
| 1y | Hold BTC and ETH, half each | -39.7% | -39.8% | 46.6% | -39.7% | none (a loss) | 4 |
| 1y | Monthly DCA into BTC | -21.1% | | 33.1% | -21.1% | none (a loss) | monthly |
| 1y | BTC above its 200-day mean | +2.2% | +2.2% | 17.9% | +1.6% | 27% | 2 |
| 1y | T-bills at 4.4% | +4.4% | +4.4% | 0% | +3.3% | 24% | |
| 3y (from 2023-11-30) | Hold BTC | +56.5% | +16.1% | 53.1% | +48.1% | 15% | 2 |
| 3y | Hold BTC and ETH, half each | +18.5% | +5.8% | 58.6% | +14.2% | 23% | 4 |
| 3y | Monthly DCA into BTC | -16.7% | | 56.5% | -17.5% | none (a loss) | monthly |
| 3y | BTC above its 200-day mean | +57.7% | +16.4% | 33.7% | +41.2% | 29% | 30 |
| 3y | T-bills at 4.4% | +13.8% | +4.4% | 0% | +10.4% | 24% | |
| 5y (from 2021-11-30) | Hold BTC | +3.6% | +0.7% | 72.5% | +3.1% | 14% | 2 |
| 5y | Hold BTC and ETH, half each | -30.4% | -7.0% | 74.2% | -30.6% | none (a loss) | 4 |
| 5y | Monthly DCA into BTC | +36.2% | | 58.5% | +28.8% | 20% | monthly |
| 5y | BTC above its 200-day mean | +100.6% | +14.9% | 33.7% | +72.9% | 28% | 40 |
| 5y | T-bills at 4.4% | +24.0% | +4.4% | 0% | +17.9% | 24% | |
| all (from 2016-12-05) | Hold BTC | +7,754% | +54.8% | 83.8% | +6,591% | 15% | 2 |
| all | Hold BTC and ETH, half each | +16,051% | +66.4% | 92.6% | +13,643% | 15% | 4 |
| all | Monthly DCA into BTC | +597% | | 89.8% | +507% | 15% | monthly |
| all | BTC above its 200-day mean | +6,026% | +51.0% | 71.4% | +3,901% | 35% | 72 |

The whole-history window starts on 2016-12-05, the first day BTC's 200-day mean exists in the shared BTC and ETH series. The T-bill rows are computed from `[book] tbill_yield` (0.044, the 1-year Treasury near 4.4% on 2026-11-04, set by hand) held flat, as `/book` does; no real rate stays flat for 5 years.

## The active book against the same rows

Two stores compare strategies with hold, and they disagree. Only one of them measures wallet returns.

**The readiness gate is the one to read.** `readiness` (`confidence.py`) scores each strategy and venue on out-of-sample walk-forward trades. Its excess-over-hold gate weights each trade by its capital share, so it is a wallet return set against hold over the same days. Of 1,013 crypto rows, 71 have a score, 0 are ready, and 10 have the low end of that excess above zero. All 10 fail other gates:

| Venue | Strategy | Score | Excess over hold, low | Gates failed include |
|---|---|---|---|---|
| binanceus | BinHV45 | 98.5 | +2.32 | bias (lookahead not clean), survivorship, overfit probability, entry delay, parameter nudges, dry run |
| binanceus | CombinedBinHAndCluc | 99.6 | +1.09 | bias, survivorship, regime spread, worst open loss (-93%), dry run |
| binanceus | BinHV27 | 100.0 | +0.88 | bias, minimum backtest length, regime spread, worst open loss (-40%), venues agreeing |
| binanceus | ClucMay72018 | 87.0 | +0.23 | bias, out-of-sample trades, deflated Sharpe, worst open loss (-93%) |
| binanceus | UniversalMACD | 42.0 | +0.39 | expectancy interval low, deflated Sharpe, worst open loss, score |
| kucoin, okx | UniversalMACD, CombinedBinHAndCluc, MultiMa, ChartBullFlag_1d | 13 to 14, or unscored | +0.01 to +0.36 | expectancy interval low, deflated Sharpe, months positive, score |

Every row failed survivorship when this table was read. The first binanceus point-in-time reruns (2026-12-08 analysis, tr-583) then measured it: 11 of 26 strategies with tuned folds pass, CombinedBinHAndCluc (+0.027 a trade over its whitelist folds), BinHV27 (+0.021) and ClucMay72018 (+0.024) among them, while BinHV45 is still not measured (1m, see the survivorship troubleshooting row in the README). Those gains come from pairs under 10k USDT a day; on fillable pairs 10 of the 11 fall below their whitelist ([survivorship-bands.md](survivorship-bands.md), tr-600). okx and kucoin rows still fail it as not tested, and every row fails dry run until it has paper time. The four strongest rows also fail the bias gate, so their backtests may see the future.

**The horizon verdict overstates strategies.** `horizon_verdict` (`lab/crypto/horizon.py`, retired in tr-606; the table dropped by migration `087`) calls 35 strategy rows "beats hold" and 37 "beats the trend filter", with annual returns up to 958% (BinHV45 on binanceus 958%, DCASafetyOrders on binanceus 839%, GridLadder on kucoin 843%). Those are not wallet returns. Its daily series is `walkforward_daily`, the plain sum of each closed trade's profit ratio per day: with 3 slots of a third of the wallet each, that is not weighted by capital share. It also leaves out trades still open at a fold's end and the open losses the readiness gate measures (worst open loss -55% to -99% on the DCASafetyOrders and GridLadder rows). The same rows fail excess over hold on a capital basis (-0.28 to -0.68). The `/book` projections are a separate store: they compound 6 to 14 tuned walk-forward months over 5 years (BinHV45 on binanceus: a median of 77,378x, from a strategy that fails the bias gate), so they carry whatever those few months got wrong. Since tr-549 the horizon verdict divides each day's sum by `max_open_trades` (a trade's share of the wallet) and holds the plan at the strategy's capital exposure, as readiness does, so the counts and annual returns above are the pre-fix reading and the next analysis rewrites them. Open losses are still not in `walkforward_daily`, so a row can still look better than readiness's worst open loss gate allows: read hold-against-strategy from the readiness gate first.

**The strategy side is provisional.** The 2026-12-01 walk-forward ended with 2,991 folds left (`runs.raw` `folds_left`), so the scored set will move as the backlog drains ([pipeline.md](pipeline.md)). The benchmark rows do not depend on it: they are price history.

## What would change this

- A strategy reaches ready under [the real-money bar](pipeline.md#the-real-money-bar) and beats hold on the capital-share excess after costs and the 24% short-term tax. Then it earns a capped sleeve beside the core, never in place of it.
- A CPA answer on the bracket (Human decision 7) moves every after-tax column. A tax-deferred account removes most of the trend filter's extra drag.
- A different T-bill yield moves the cash row: edit `[book] tbill_yield`.
- The horizon fix lands and the passive rows still lose to some strategy on wallet returns over a backlog-free walk-forward.

## Limits

- One BTC history, about 10 years long, with 3 large falls. The 200-day length was not tuned here; it is the common choice, and the filter has that one parameter.
- Stocks, bonds and other funds are outside this data, so the comparison is crypto against crypto and cash. The Buffett-style answer, a low-turnover core, is as far as this stack can go: he holds no crypto and does not short.
- Fees are Kraken's entry maker tier on both legs. Slippage on a core buy is ignored.
- DCA's drawdown is of the value per dollar paid in, so it is not directly comparable with a lump sum's.
