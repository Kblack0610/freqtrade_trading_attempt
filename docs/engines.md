# Other engines

Historical report: scoring modules named below describe revision `6c8a640`; those modules and their scheduled jobs are retired. Current engine evidence is described in [the pipeline](pipeline.md#system-results-and-gates).

Two engines were weighed against the ones trader runs: vectorbt as a fast pre-screen ahead of the Freqtrade backtest, and barter-rs as a Rust live executor. Both are NO-GO for now ([avenues register](avenues.md)). This page holds the evidence and what would change the verdict.

## vectorbt as a pre-screen

Question: can a vectorized engine rank parameter sets fast enough, and closely enough to Freqtrade, to decide which sets earn a full Freqtrade run?

**Method (2026-12-02).** BtcTrend200 on Kraken BTC/USD 1d, 4,799 candles from 2013-10-11, trades from 2014-06-08 to 2026-12-01. The Freqtrade side is the production path (`Cli.backtest` in `analyze.py`, one subprocess per run) with the pair whitelist cut to BTC/USD. The vectorbt side (1.2.2) uses the same candles and fee (0.0085 a side): the signal on a candle's close fills at the next open, the stop is checked on the low and priced from the fill, and the history before the start is the 240 candles Freqtrade loads. Five parameter sets (trend days, stop) went through both engines, then 1,000 sets (100 to 299 days, stops 5% to 25%) through vectorbt alone. It ran in the trader image at revision `0defb23` on asus-laptop, 4 CPUs, with vectorbt installed into the throwaway container. vectorbt is not in the image.

**Negative control.** The as-written set through Freqtrade twice gave identical trades.

**Results.**

| Trend days, stop | Freqtrade trades | vectorbt trades | Same trades | Agreement | Mean per-trade return gap |
|---|---|---|---|---|---|
| 200, 20% (as written) | 42 | 43 | 42 | 97.7% | 0.81 points |
| 100, 10% | 86 | 84 | 80 | 93.0% | 0.67 points |
| 150, 25% | 44 | 44 | 43 | 97.7% | 0.86 points |
| 250, 5% | 49 | 48 | 46 | 93.9% | 1.10 points |
| 300, 15% | 35 | 35 | 35 | 100% | 0.81 points |

A trade is the same when its entry and exit dates match. Most mismatches are Freqtrade trades stopped out on the candle they entered, and the re-entry the next day.

| Timing | Freqtrade | vectorbt |
|---|---|---|
| One run | 15.3 s mean (startup and data load included) | 14 ms warm, 20.4 s on the first call (numba compiles) |
| 1,000 sets | 15,266 s, extrapolated from the mean run | 13.1 s measured |

**Verdict: NO-GO.** The speed clears the 20x bar by far: about 1,160x against serial production runs. Agreement does not: two of five sets fall under 95%. Three more reasons hold it back:
- The 1,160x is against one subprocess per run. Walk-forward tunes with Freqtrade hyperopt, which loads data once per fold, so the gap there is smaller. That gap is unmeasured.
- This was the easiest rule in the repo to port: one rolling mean on one pair. Every strategy would need its own vectorbt port, with its ROI table, custom stoploss, informative pairs and TA-Lib indicators, and that port would have to be kept in step with the strategy.
- vectorbt brings about 40 packages (numba, matplotlib, plotly, ipython) and an Apache 2.0 licence with the Commons Clause.

The sweep also shows why a screen is risky here. On the full history its best set (135 days, 20% stop) returned about 4 times the as-written rule. That is in-sample tuning of a rule that is pre-registered so that it is never tuned ([the real-money bar](pipeline.md#the-real-money-bar)).

**Revisit when** a generated family needs hundreds of parameter sets screened and its signals already vectorize. Before that, fix the stop-on-the-entry-candle gap and measure against hyperopt.

## barter-rs as a live executor

barter-rs is an MIT-licensed Rust framework for event-driven trading. It is a workspace of crates: an engine, `barter-data` (market data streams), `barter-instrument` and `barter-execution` (the order client interface).

**Verdict: NO-GO.**
- On the main branch at 2026-12-02 (barter v0.14.0, barter-execution 0.9.0), `barter-execution/src/client/` has a working `mock` client and a one-line `binance` file. There is no live order client for any venue, and none for Kraken or binanceus. Kraken is in `barter-data` as public market data only.
- Its README says it is not intended or tested for live trading or production use.
- It is event-driven like Freqtrade, so it would not make backtests faster.
- trader places no live orders until a human lifts `GUARD_LIFTED` ([live](live.md)), and the first live trade is one Freqtrade rule. The executor is not the constraint.

**Revisit when** barter-execution ships a maintained Kraken client, and a live strategy needs something Freqtrade's order handling cannot do.
