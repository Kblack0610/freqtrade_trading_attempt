# Systematic Trading ledger

This ledger maps each rule of Robert Carver's *Systematic Trading* (Harriman House, 2015) to the trader repo: what the book says in our words, whether we follow it, where the code or doc lives, and the phase of the [Carver framework plan](#the-phases) that closes the gap. Rules that live in the other book are in [carver-afts.md](carver-afts.md). Status is `follows`, `differs` (with the reason) or `missing`. Code references are to master at 1f6d82c; the rows whose phase landed were re-read against master on 2026-12-31 (tr-673).

The book is paraphrased and cited by chapter and table number, never quoted past a phrase, because this repo is public and the epub stays out of it. Numbers come from the book's text and tables, checked on 2026-12-07 against every chapter, the Epilogue, the Glossary and Appendices A to D.

Where the repo stands: the lab's statistics follow Lopez de Prado more than Carver, and on statistics they are stronger (a block-bootstrap Sharpe interval, deflated Sharpe, a trial register, a lockbox). Part three, the Framework, is in place since all six phases landed: one system, SystemD, with a combined forecast, volatility-targeted sizing and an inertia buffer, replaced the 208 on/off strategy files. A row whose Closes cell is `-` names a gap no phase closes.

## The phases

The six phases of epic tr-570. This phase (P1) is the ledger itself.

| Phase | Closes |
|---|---|
| P1 | This ledger and the avenues rows for wishes outside the book |
| P2 | (landed) `lab/core/risk.py` stats half: one annualisation constant, one deflated-Sharpe helper and trial count, skew, kurtosis, turnover, standardised cost, the speed-limit gate and the negative-skew flag |
| P3 | (landed) One volatility estimator, FDM and IDM, one book volatility target |
| P4 | (landed) The `system` family: combined forecast, forecast/10 sizing, instrument weight, IDM, 10% inertia, expanding pooled fit |
| P5 | (landed) Retire the families that cannot be a volatility-standardised forecast or fail the speed limit; fold the promotion paths (tr-575, tr-606) |
| P6 | (landed) `/calendar`: per day, each rule variation's would-have return and the system's |

## Introduction

The book's frame is three trader types: the asset allocating investor, the semi-automatic trader and the staunch systems trader, each with its own framework settings (Part 3 and 4). The Introduction's own example is a trade made on analysis that a simple rule would have beaten, which is the case for a framework.

| Rule | Status | Where | Closes |
|---|---|---|---|
| Intro: pick the trader type, because the type sets the achievable Sharpe, volatility target and speed limit (Ch12 Table 34 and 35, Ch9 Table 25) | follows: the zoo retired (tr-575); one framework, SystemD, runs as the Ch15 staunch systems trader on three paper bots | `user_data/strategies/system/family.toml` | P4, P5 |

## Chapter 1, The Flawed Human Brain

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch1: people take small profits early and hold losses (prospect theory); the book back-tests the mirror rule, an early loss taker, and it beat the early profit taker on 27 of 31 futures | follows: the system has no ROI target and no stop (ROI 100, stoploss -0.99), so the forecast alone closes a trade; the ROI tables left with the zoo (tr-575) | `user_data/strategies/system/SystemD.py` (`minimal_roi`, `stoploss`) | P4, P5 |
| Ch1: be objective, so a computer can run the system and a back-test can check it; automate end to end to resist meddling, with an override that is rarely used | follows: every strategy is code, dry run only, no manual trades | `lab/crypto/live.py`, `docs/operating-rules.md` | - |
| Ch1: meddling comes from overconfidence; a commitment mechanism (Odysseus, the loss limit) stops it | follows in part: the guard and the lockbox are commitment mechanisms; "news makes calls, never trades" is the same rule for news | `docs/operating-rules.md`, `lab/core/gates.toml` | - |
| Ch1: three design pitfalls, over-fitting, overtrading (costs and overconfidence) and over-betting (leverage) | follows: daily bars only; a pair trades only under a standardised cost of 0.01 a round trip (`max_std_cost`), a rule under the 0.13 speed limit (`max_cost_sr`), and the book sizes to one 20% volatility target with no leverage | `user_data/strategies/system/family.toml` `[instruments]`, `lab/core/gates.toml` `[risk]` | P4, P5 |
| Ch1: prefer simple, transparent systems with an explanation for why they earn, over data-mined ones | follows: the 208 back-test-picked strategies retired (tr-575); the system runs three EWMAC variations set once from the book | `user_data/strategies/system/family.toml` | P5 |
| Ch1: normal returns understate bad days (the Dow fell more than 4 sigma about 30 times in a century); annualise daily volatility by the square root of a year | differs: sqrt(365), because crypto trades every day, and the book's 256 (16) is a futures business-day count; kept, recorded here; stats and the volatility estimator use the one constant `risk.YEAR` | `lab/core/risk.py` `YEAR`, `lab/channels.py` `vol_scale` | - |

## Chapter 2, Systematic Trading Rules

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch2: prefer rules whose profit you can explain (behavioural or risk premia) over data-mined ones | follows: the system trades only EWMAC trend following, a rule whose profit the book explains | `user_data/strategies/system/family.toml` | P4, P5 |
| Ch2: the Sharpe ratio is not enough; skew matters, and a steady stream of gains with few losses is the signature of negative skew that has not blown up yet | follows for the window stats: skew, kurtosis and a `negative_skew` flag are stored per window and shown on the strategy page; the confidence score and Kelly ceiling still assume a normal | `lab/core/risk.py` `moments`, `negative_skew`, `lab/metrics.py` `window_metrics`, `lab/migrations/073_risk_stats.sql` | P5 |
| Ch2: skew style: trend following is positive-skew; mean reversion, carry and short-volatility are negative-skew | differs: the flag is measured from each window's returns, not declared per style; `risk.vol_target` halves the system's target on it | `lab/core/risk.py` `negative_skew`, `vol_target`, `lab/core/gates.toml` `[risk]` | - |
| Ch2: predictable risk is the one thing a rule can forecast; volatility is persistent, so size by recent volatility | follows: one estimator, `risk.ewma_vol`; sizing (`channels.vol_scale`) and the forecasts' denominators (`forecasts.points_vol`, `vol_multiplier`, `dip_forecast`) call it. `lab/crypto/volatility.py` stays as a research contest of HAR against two baselines and sizes nothing | `lab/core/risk.py` `ewma_vol`, `price_vol` | - |
| Ch2: realistic ceilings on Sharpe by asset class (about 0.40 for one instrument; diversified systems unlikely above 1.0) | follows for the stats and the volatility target: `achievable_sr` 0.40 caps the realistic Sharpe and sets the book target; the confidence score and Kelly ceiling still assume a normal | `lab/core/gates.toml` `[risk]`, `lab/crypto/confidence.py:158,284`, `lab/crypto/book.py:234` | P5 |
| Ch2: Sharpe, the T-test and drawdown as the toolbox for judging a rule | follows: daily-return Sharpe with an interval, ranked on the low end | `lab/metrics.py:58,104` | - |

## Chapter 3, Fitting

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch3 Tables 3 and 4: the alchemy experiment. With a pool of rules and a few years, the Sharpe needed to keep out a lucky bad rule is far above anything realistic (1.5 for 100 rules and 5 years; the table stops at 100, so our 200 is an extrapolation, and clustered families make the true bar somewhat lower) | follows in spirit: deflated Sharpe over the trial register; 0 of 71 rows ready is the book's prediction | `lab/metrics.py:294`, `docs/pipeline.md:111` | - |
| Ch3 Table 5: a true 0.5 Sharpe rule takes about 20 years to pass the T-test, so never promote on who won this week | follows: no league promotes or relegates on recent results (retired in tr-606); the pre-registered system alone faces the real-money bar | `lab/core/gates.toml`, `docs/pipeline.md` | P5 |
| Ch3: fit on an expanding window (preferred) or a rolling one of 5 to 10 years, never a short one; pool across instruments | follows for the system: an expanding window from the venue's first candle, pooled per venue, and nothing fitted since it is pre-registered; every other strategy walks forward on a rolling 180-day window | `lab/crypto/walkforward.py` `folds`, `expanding`, `user_data/strategies/system/family.toml` `[walkforward]` | P4 |
| Ch3: choose variations by behaviour (speed, correlation, cost), never by performance; prune pairs above 0.95 correlation; hyperopt grids count as variations | differs: hyperopt epochs are not counted as trials; one `risk.deflated_sharpe` helper now, but the caller still picks the count (effective independent trials in the nightly windows, the register rescaled in the confidence gate, the raw register elsewhere) | `lab/core/risk.py` `deflated_sharpe`, `lab/crypto/analyze.py` `deflate`, `lab/crypto/confidence.py` `deflated` | - |
| Ch3: do not use a method blindly because it came packaged in software | follows: rules are our own code; commercial packages are a NO-GO ([avenues](avenues.md)) | `docs/avenues.md` | - |
| Ch3 Table 14: haircut a back-test Sharpe by how it was fitted, 0.75 for out-of-sample bootstrap, 0.60 to 0.70 in sample | follows: the haircut follows each window's `fit_rating`, 0.65 in sample (every nightly window today) and 0.75 out of sample; `realistic_sr` is the window Sharpe times it, capped at 0.40. Beside it, `confidence_p` is P(true Sharpe > 0) by the Lo (2002) standard error and `confidence_grade` grades it | `lab/core/risk.py` `fit_factor`, `realistic_sharpe`, `sharpe_confidence`, `lab/core/gates.toml` `[risk]` | - |

## Chapter 4, Portfolio Allocation

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch4 Table 8: handcrafted weights by grouping and correlation (round correlations to 0, 0.5, 0.9) | follows: the forecast weights 42/16/42 are Ch15's handcrafted set, the instrument weights equal by Ch11 handcrafting | `user_data/strategies/system/family.toml` `[forecast]`, `[instruments]` | P4 |
| Ch4, App C: or a bootstrap on volatility-normalised returns, block length 10% of history, about 100 runs, averaged | differs: weights are handcrafted instead (Ch4 Table 12: no Sharpe-based weights under 10 years of data); the block bootstrap serves the Sharpe interval only | `lab/metrics.py` | - |
| Ch4 Table 12: with under 10 years of data make no Sharpe-based weight change (column C), and use column A for costs, which are predictable | follows for the system: every weight is set once from the book's tables and correlations, none from Sharpe | `user_data/strategies/system/family.toml` | P4 |
| Ch4: an optimiser fed uncertain returns makes extreme, concentrated portfolios; equal weights are a hard benchmark to beat | follows: `mixtures.py` reports 1/N beside HRP | `lab/crypto/mixtures.py:43` | - |

## Chapter 5, Framework Overview

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch5: the framework is instruments, forecasts, combined forecast, volatility target, position sizing, portfolio of instruments; one pipeline for all three trader types | follows for the system: one family runs instruments, combined forecast, volatility target, position and portfolio in that order on every venue; the other strategies are still their own pipelines until P5 | `user_data/strategies/system/SystemD.py`, `lab/families/generate.py` `render_system` | P4 |
| Ch5: stops come from market volatility, never from capital, and there are no profit targets; a trailing stop of about 4 daily price vols if you use one | follows for the system, which has no stop and no profit target (Ch15's staunch trader); differs elsewhere: ROI tables and fixed stoplosses | `user_data/strategies/system/SystemD.py:26-27`, `lab/families/generate.py:56,94` | P4, P5 |
| Ch5: run the framework in the same order for every trader type, only the settings differ | follows: the three system bots run one strategy with the same settings; only the venue differs | `user_data/strategies/system/SystemD.py` | P4 |

## Chapter 6, Instruments

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch6: drop instruments that are pegged, very low volatility, or near-duplicates; cost rises as liquidity falls | follows for the system: pegged and wrapped coins are dropped, and a pair whose standardised cost per round trip passes 0.01 SR is not traded (low volatility raises it); at kraken's and coinbase's fees every pair fails, so those two bots hold nothing | `user_data/strategies/system/SystemD.py:47`, `user_data/strategies/system/family.toml` `[instruments]` | P4 |
| Ch6: diversify across instruments, because overconfidence shows as a concentrated book | follows for the system: one slot per pair (10), each at an instrument weight of 0.1; still one asset class | `user_data/strategies/system/config.json`, `user_data/strategies/system/SystemD.py:33` | P4 |
| Ch6 and Ch12: instrument minimum size limits who can trade what; keep at least 4 minimum lots at forecast 20 | follows for the system: no entry unless the forecast-20 position is at least 4 venue minimum orders, on a $10,000 paper wallet; other bots keep $1,000 | `user_data/strategies/system/SystemD.py:69`, `user_data/strategies/system/config.json` | P4 |

## Chapter 7, Forecasts

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch7: a forecast is a volatility-standardised signal scaled to a mean absolute value of 10 and capped at 20, positive long and negative short | follows: SystemD's EWMAC forecasts are volatility-standardised, scaled to 10 and capped at 20; spot is long only, so the floor is 0 | `lab/forecasts.py` `ewmac`, `combined`, `user_data/strategies/system/family.toml` | P4, P5 |
| Ch7, App B Table 49: EWMAC 2:8 to 64:256 with fixed scalars (8:32 is 5.3, 16:64 3.75, 32:128 2.65, 64:256 1.87), denominator in price points | follows: the scalars are in code | `lab/forecasts.py:15,28` | - |
| Ch7: carry as a second rule, scalar 30 | missing: spot has no carry; the funding research is a separate avenue | `docs/carry.md`, `docs/avenues.md` | - |
| Ch7: any other rule gets its scalar as 10 over its mean absolute forecast, set without looking at returns | differs: `breakout_forecast` (the futures paper lane) has an approximate scalar; acceleration, skew and dip trade in no strategy since tr-575 | `lab/forecasts.py`, `lab/futures/paper.py` | - |
| Ch7: cap each rule at 20 before combining | follows in EWMAC; missing elsewhere | `lab/forecasts.py:28` | P4 |

## Chapter 8, Combined Forecasts

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch8: forecast weights by handcrafting; the combined forecast is the weighted mean times a forecast diversification multiplier, capped at 20 | follows for the system: EWMAC 16:64, 32:128, 64:256 at 42/16/42 (Ch15's weights without carry) times an FDM of 1.10 from Table 19's correlations, capped at 20; the forecast family keeps equal weights and its FDM 1.13 until it retires | `lab/forecasts.py` `combined`, `user_data/strategies/system/family.toml` `[forecast]` | P4 |
| Ch8, App D: FDM is 1 over the square root of w H w', on forecast correlations, negatives floored at 0; floor 1.0, cap 2.5 | follows: tested on two rules at 0.9 (1.026), three at 0 (1.73), seven at 0 (the 2.5 cap; six at 0 is 2.45) and a floored negative | `lab/core/risk.py` `diversification_multiplier` | - |
| Ch8: each variation running as its own bot is the overconfidence chapter three warns about | follows: one SystemD bot per venue combines the three variations into one forecast | `user_data/strategies/system/family.toml` | P4, P5 |

## Chapter 9, Volatility Targeting

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch9: one annual percentage volatility target on current capital, recomputed at least daily | follows for the system: `risk.book_vol_target` (20% at 0.40) on the wallet's current total each time a position is sized; the trend and forecast sleeves size once at entry | `lab/core/risk.py` `book_vol_target`, `position_value`, `user_data/strategies/system/SystemD.py:65` | P4 |
| Ch9: the maximum target is half Kelly on a realistic Sharpe, never above 50% | follows: `kelly` 0.5 and `vol_target_cap` 0.5; the `[book]` quarter-Kelly flag still sizes nothing | `lab/core/risk.py` `vol_target`, `lab/core/gates.toml` `[risk]`, `lab/crypto/book.py:234` | - |
| Ch9 Table 25: cut the system's target for negative skew (column B halves it); it applies to the system's target and leaves a rule's share alone | follows in the function (`negative_skew=True` halves it); the system passes its own skew | `lab/core/risk.py` `vol_target` | P4 |
| Ch9: a leveraged book needs a volatility target you can live with; losses scale with the target | follows in part: dry run only, no leverage | `lab/crypto/live.py` | - |

## Chapter 10, Position Sizing

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch10, App D: predictable risk is the EWMA of squared daily percentage returns with look-back 36 (A is 2/37), on daily data only (Ch15's "35" is the book's slip) | follows on daily candles: App D's recursion, started at the first squared return with no demeaning, tested against a hand loop and known daily closes (+10%, -10%, +20%), with fractional units and a 36-return warmup. Differs on the 15m, 1h and 4h rungs, which keep the look-back at 36 days of their bars until they retire | `lab/core/risk.py` `ewma_vol`, `lab/channels.py` `vol_scale` | P5 |
| Ch10: position = forecast over 10 times the volatility scalar, so a forecast of 20 doubles the position | follows for the system: forecast/10 times the volatility scalar, so forecast 20 doubles it, floored at 0 on spot; the forecast family still truncates at 10 until it retires | `lab/core/risk.py` `position_value`, `user_data/strategies/system/SystemD.py:65` | P4 |
| Ch10: a position is in instrument units, rounded to a whole lot | follows: spot sizes are near continuous | - | - |

## Chapter 11, Portfolios

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch11 Table 32: position = subsystem position times instrument weight times an instrument diversification multiplier | follows for the system: subsystem position times an instrument weight of 0.1 times an IDM of 1.33 | `user_data/strategies/system/SystemD.py:31-33`, `lab/families/generate.py` `multipliers` | P4 |
| Ch11: instrument weights handcrafted by correlation; subsystem return correlation is about 0.7 times the price correlation (App C); IDM capped at 2.5 | follows: equal weights for 10 similar coins; the IDM is App D's on 0.7 times their measured mean price correlation of 0.735 (binance.us, 637 days to 2026-12-09), 1.33 | `lab/core/risk.py` `subsystem_corr`, `diversification_multiplier`, `user_data/strategies/system/family.toml` `[instruments]` | P4 |
| Ch11 Table 33, "Position inertia" box: no trade while the current position is within 10% of the rounded target; fewer trades for slow rules | follows for the system in paper: no trade while the position is within 10% of its target, else a trade to the target; the live overlay still turns position adjustment off | `lab/core/risk.py` `inertia`, `user_data/strategies/system/SystemD.py:77-85`, `lab/crypto/live.py:42,70` | P4 |
| Ch11: no check that open positions are not all the same bet | differs: the IDM prices the coins' correlation into every position, but no check stops ten coins becoming one bet | `user_data/strategies/system/SystemD.py:32` | - |

## Chapter 12, Speed and Size

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch12: standardised cost per round trip is 2 times the cost per trade over 16 times annual cash volatility; cost in Sharpe units is that times turnover | follows with one deviation: our cost is the fees of the orders sent, as a share of equity a year, over the window's annual volatility of marked daily returns, annual already, so no 16; turnover is half the value traded over the average value held | `lab/metrics.py` `marked_returns`, `lab/core/risk.py` `position_turnover`; `docs/carver-afts.md:61` still carries the hand call | - |
| Ch12 Table 35, Table 34: speed limit, never pay more than a third of a realistic Sharpe in cost: 0.13 a year at 0.40, 0.08 at 0.25; the dearest instrument sets the rule set | follows as a promote gate (`max_cost_sr` 0.13, the staunch-trader number; Table 34's 0.08 waits for P3's realistic Sharpe); the 15m and 1h rungs are retired in P5 | `lab/core/gates.toml` `[promote]` | P5 |
| Ch12: cost adjust a rule's weight only within 0.95 to 1.05 once the limit applies | missing | - | - |
| Ch12: trade illiquid instruments slowly rather than underweight them; a position must be at least 4 minimum lots at forecast 20 | follows for the minimum: 4 minimum orders at forecast 20 before any entry; the system trades every pair at the same speed | `user_data/strategies/system/SystemD.py:69` | P4 |
| Ch12, App A: use conservative costs in every back-test | follows: taker fee plus 0.05% slippage per side, a gross-edge stress and a slippage sweep | `lab/core/gates.toml`, `user_data/exchanges/*.json` | - |

## Chapter 13, Semi-automatic Trader

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch13: a discretionary trader cannot back-test, so expect at most 0.25 Sharpe per instrument and 0.5 for the portfolio, size with a stop of volatility terms, and run at least 4 instruments | n/a: we are not a discretionary trader; the news lane is the nearest case and never trades | `docs/operating-rules.md` | - |
| Ch13: stop loss is a multiple of daily price volatility, never of capital; no profit targets | follows for the system, which runs Ch15's no-stop option; differs elsewhere, same as Ch5 | `user_data/strategies/system/SystemD.py:26-27`, `lab/families/generate.py:56` | P4 |

## Chapter 14, Asset Allocating Investor

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch14: the no-rule benchmark is a constant +10 forecast, volatility-targeted, rebalanced weekly with a 10% buffer, inside the 0.08 speed limit | differs: our benchmark is plain BTC buy and hold with no volatility target; a deviation | `docs/long-term.md`, `lab/forecasts.py:23` (`hold_forecast`) | - |
| Ch14: for an investor the portfolio comes from handcrafting over asset classes (cash, bonds, equities, property, commodities) | n/a: crypto is one asset class | - | - |
| Ch14: expect a Sharpe of at most 0.4 for a static portfolio | missing | - | - |

## Chapter 15, Staunch Systems Trader

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch15 Tables 42, 43: worked example, 4 rules weighted per Table 45 give an FDM of 1.31; turnover per rule variation and the cost ceiling it implies | follows for the FDM: weights 21/8/21/50 on Table 19's correlations give 1.31 in the tests; turnover per variation is the system's | `lab/core/risk.py` `diversification_multiplier`, `lab/tests/test_risk.py` | P4 |
| Ch15: the rule set is the slow EWMAC variations plus carry, run on daily data; the realised cost of the worked system is 0.113 SR, inside the 0.13 limit | follows for the system: EWMAC 16:64, 32:128 and 64:256 on daily bars, no carry on spot; 8:32 waits for a pair that passes the speed limit and a re-handcrafted weight set | `user_data/strategies/system/family.toml` `[forecast]` | P4 |
| Ch15: set the volatility target from realistic Sharpe, half Kelly and skew, then recompute daily | follows: the system sizes on the target and the wallet's current total at every daily candle | `lab/core/risk.py` `vol_target`, `book_vol_target`, `user_data/strategies/system/SystemD.py:65` | P4 |

## Epilogue

| Rule | Status | Where | Closes |
|---|---|---|---|
| Epilogue: be humble, sceptical and pessimistic; do not trust back-tests even out of sample; assume a diversified system rarely beats a Sharpe of 1.0 | follows: lockbox, deflated Sharpe and the real-money bar | `docs/pipeline.md#the-real-money-bar` | - |
| Epilogue: know your costs, stick to speed limits, use half Kelly, avoid low-volatility instruments | follows for costs, speed limit, half Kelly and, in the system, the instrument filter | `lab/core/risk.py`, `lab/core/gates.toml` `[risk]`, `[promote]`, `user_data/strategies/system/SystemD.py:47` | P4 |
| Epilogue: be diligent building, lazy running; do not meddle | follows: the guard, `GUARD_LIFTED` only by PR | `docs/live.md` | - |

## Glossary

| Rule | Status | Where | Closes |
|---|---|---|---|
| Glossary: definitions of standard deviation, Sharpe, skew, kurtosis, Kelly, EWMA, back-test, instrument | follows: [knowledge terms](knowledge/README.md) cover them; none is re-derived here | `docs/knowledge/README.md` | - |

## Appendix A, Resources

| Rule | Status | Where | Closes |
|---|---|---|---|
| App A: when buying commercial software, ask whether it can implement the rules in the right framework, back-test expanding out of sample or walk forward, fit across instruments and use conservative costs; we hold our own code to the same test | follows on back-tests and costs; on fitting the system walks forward on an expanding window and fits nothing, the rest roll 180 days pooled per venue | `lab/crypto/walkforward.py` `folds`, `expanding` | P4 |
| App A: further reading (Kahneman, Shefrin, Poundstone's *Fortune's Formula*, Taleb) and free data sources | n/a: reading list | [reading.md](knowledge/reading.md) | - |
| App A: do not hand your money to social trading platforms | follows: dry run only; see the social alerts row in [avenues](avenues.md) | `docs/avenues.md` | - |

## Appendix B, Trading Rules

| Rule | Status | Where | Closes |
|---|---|---|---|
| App B: the A and B system (early profit taker A=5, B=20; early loss taker A=20, B=5) with a trailing stop in volatility units | differs: not implemented; its stop idea is the Ch5 and Ch13 stop we lack | - | - |
| App B: EWMAC with look-backs 2:8, 4:16, 8:32, 16:64, 32:128, 64:256, decay A = 2/(L+1), assumes no weekends in the price series | differs: crypto trades weekends, so the spans mean calendar days; recorded as a deviation | `lab/forecasts.py:13-15` | - |
| App B: the carry rule | missing on spot | `docs/carry.md` | - |

## Appendix C, Portfolio Optimisation

| Rule | Status | Where | Closes |
|---|---|---|---|
| App C: handcrafting, the grouped weights of Table 8, and the correlation round-off | follows: the forecast weights are Ch15's handcrafted set; the FDM comes from Table 19's correlations, never from returns | `user_data/strategies/system/family.toml` `[forecast]` | P4 |
| App C: bootstrap with block resampling and averaging, which beats one optimiser run | differs: handcrafted weights instead (Ch4 Table 12); the bootstrap serves the Sharpe interval only | `lab/metrics.py` | - |
| App C: subsystem return correlation is about 0.7 times the price correlation | follows | `lab/core/risk.py` `subsystem_corr` | - |

## Appendix D, Framework Details

| Rule | Status | Where | Closes |
|---|---|---|---|
| App D: FDM and IDM formulas, scalar estimation without looking at returns, EWMA 36 volatility | follows for the formulas and the estimator; scalar estimation is the system's | `lab/core/risk.py` `diversification_multiplier`, `ewma_vol` | P4 |
| App D: the combined forecast is capped at 20 after the multiplier | follows in `ewmac_mix` | `lab/forecasts.py:35` | - |

## Beyond the book

Where the framework does not reach, with the book's reason:

- **Event and sports lanes.** The framework is for forecast-and-volatility sizing; a binary bet is sized by Kelly on the bet. Speed limits still apply: 17k Kalshi orders a day, every family net negative, is the book's overtrading warning. That lane's own plan applies it.
- **Spot, long only.** The book's forecasts run from -20 to +20 with shorts; ours floor at 0, so the combined forecast is a long-only version and the FDM stays small.
- **A year of 365 days.** See Chapter 1.

## What follows already and stays

Daily-return Sharpe with an interval and ranking on its low end (Ch3's two-sigma test), deflated Sharpe over trials, the lockbox, conservative costs, the BTC hold as a benchmark, EWMAC scalars, and dry run only.
