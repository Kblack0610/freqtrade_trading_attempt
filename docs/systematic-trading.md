# Systematic Trading ledger

This ledger maps each rule of Robert Carver's *Systematic Trading* (Harriman House, 2015) to the trader repo: what the book says in our words, whether we follow it, where the code or doc lives, and the phase of the [Carver framework plan](#the-phases) that closes the gap. Rules that live in the other book are in [carver-afts.md](carver-afts.md). Status is `follows`, `differs` (with the reason) or `missing`. Code references name files and functions on master, re-read on 2027-01-02.

The book is paraphrased and cited by chapter and table number, never quoted past a phrase, because this repo is public and the epub stays out of it. Numbers come from the book's text and tables, checked on 2026-12-07 against every chapter, the Epilogue, the Glossary and Appendices A to D.

Where the repo stands: the lab's statistics follow Lopez de Prado more than Carver, and on statistics they are stronger (a block-bootstrap Sharpe interval, deflated Sharpe, a trial register, a lockbox). Part three, the Framework, is in place since all six phases landed: one engine, `lab/system/`, with a combined forecast, volatility-targeted sizing and an inertia buffer, replaced the 208 on/off strategy files. A row whose Closes cell is `-` names a gap no phase closes.

## The phases

The six phases of epic tr-570. P1 is the ledger itself.

| Phase | Closes |
|---|---|
| P1 | This ledger and the avenues rows for wishes outside the book |
| P2 | (landed) `lab/core/risk.py` stats half: one annualisation constant, one deflated-Sharpe helper and trial count, skew, kurtosis, turnover, standardised cost, the speed-limit gate and the negative-skew flag |
| P3 | (landed) One volatility estimator, FDM and IDM, one book volatility target |
| P4 | (landed) The `system` family: combined forecast, forecast/10 sizing, instrument weight, IDM, 10% inertia, expanding pooled fit |
| P5 | (landed) Retire the families that cannot be a volatility-standardised forecast or fail the speed limit; fold the promotion paths (tr-575, tr-606) |
| P6 | (landed, page since removed) `/calendar`: per day, each rule variation's would-have return and the system's |

## Introduction

The book's frame is three trader types: the asset allocating investor, the semi-automatic trader and the staunch systems trader, each with its own framework settings (Part 3 and 4). The Introduction's own example is a trade made on analysis that a simple rule would have beaten, which is the case for a framework.

| Rule | Status | Where | Closes |
|---|---|---|---|
| Intro: pick the trader type, because the type sets the achievable Sharpe, volatility target and speed limit (Ch12 Table 34 and 35, Ch9 Table 25) | follows: the zoo retired (tr-575); one engine runs as the Ch15 staunch systems trader, one paper book | `lab/system/engine.py` | P4, P5 |

## Chapter 1, The Flawed Human Brain

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch1: people take small profits early and hold losses (prospect theory); the book back-tests the mirror rule, an early loss taker, and it beat the early profit taker on 27 of 31 futures | follows: the engine has no profit target and no stop, so the forecast alone closes a trade; the ROI tables left with the zoo (tr-575) | `lab/system/engine.py` | P4, P5 |
| Ch1: be objective, so a computer can run the system and a back-test can check it; automate end to end to resist meddling, with an override that is rarely used | follows: every strategy is code, paper only, no manual trades | `lab/stages/live.py`, `docs/operating-rules.md` | - |
| Ch1: meddling comes from overconfidence; a commitment mechanism (Odysseus, the loss limit) stops it | follows in part: the guard and the lockbox are commitment mechanisms; "news makes calls, never trades" is the same rule for news | `docs/operating-rules.md`, `lab/core/gates.toml` | - |
| Ch1: three design pitfalls, over-fitting, overtrading (costs and overconfidence) and over-betting (leverage) | follows in part: daily closes only; an instrument trades only under a standardised cost of 0.01 a round trip (`max_std_cost`), and the book sizes to one 20% volatility target with gross exposure capped at its capital. The 0.13 speed limit gates nothing today (Ch12) | `lab/system/book.toml`, `lab/core/gates.toml` `[risk]` | P4, P5 |
| Ch1: prefer simple, transparent systems with an explanation for why they earn, over data-mined ones | follows: the 208 back-test-picked strategies retired (tr-575); the weighted rules are three EWMAC variations set once from the book | `lab/system/rules.toml` | P5 |
| Ch1: normal returns understate bad days (the Dow fell more than 4 sigma about 30 times in a century); annualise daily volatility by the square root of a year | differs: the engine annualises by each instrument's own trading days, 252 for an ETF and 365 for a coin, where the book uses 256; the return statistics use the one constant `risk.YEAR` (365), since the book marks every calendar day | `lab/system/engine.py` `instrument_vol`, `lab/core/risk.py` `YEAR` | - |

## Chapter 2, Systematic Trading Rules

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch2: prefer rules whose profit you can explain (behavioural or risk premia) over data-mined ones | follows: only EWMAC trend following, a rule whose profit the book explains, has a weight above 0 | `lab/system/rules.toml` | P4, P5 |
| Ch2: the Sharpe ratio is not enough; skew matters, and a steady stream of gains with few losses is the signature of negative skew that has not blown up yet | follows in part: the deflated Sharpe corrects for skew and fat tails, and `window_metrics` computes both for the event-contract backtest; no engine gate reads skew on its own | `lab/core/risk.py` `moments`, `deflated_sharpe`, `lab/metrics.py` `window_metrics` | P5 |
| Ch2: skew style: trend following is positive-skew; mean reversion, carry and short-volatility are negative-skew | differs: no rule declares a style. `risk.vol_target` can halve the target for negative skew, but the engine does not ask it to; its weighted rules are all trend | `lab/core/risk.py` `vol_target`, `book_vol_target` | - |
| Ch2: predictable risk is the one thing a rule can forecast; volatility is persistent, so size by recent volatility | follows: one estimator, `risk.ewma_vol`; the engine's sizing (`instrument_vol`) and the forecasts' denominators (`forecasts.points_vol`) call it through `price_vol` | `lab/core/risk.py` `ewma_vol`, `price_vol` | - |
| Ch2: realistic ceilings on Sharpe by asset class (about 0.40 for one instrument; diversified systems unlikely above 1.0) | follows for the stats and the volatility target: `achievable_sr` 0.40 caps the realistic Sharpe and sets the book target | `lab/core/gates.toml` `[risk]`, `lab/system/engine.py` | P5 |
| Ch2: Sharpe, the T-test and drawdown as the toolbox for judging a rule | follows: block-bootstrap intervals of the daily return, judged on the low end, beside the deflated Sharpe and the worst fall of reordered trades | `lab/metrics.py`, `lab/system/gates.py` | - |

## Chapter 3, Fitting

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch3 Tables 3 and 4: the alchemy experiment. With a pool of rules and a few years, the Sharpe needed to keep out a lucky bad rule is far above anything realistic (1.5 for 100 rules and 5 years; the table stops at 100, so our 200 is an extrapolation, and clustered families make the true bar somewhat lower) | follows in spirit: deflated Sharpe over the trial register; 0 of 71 rows ready on 2026-11-30 is the book's prediction | `lab/core/risk.py` `deflated_sharpe`, `docs/pipeline.md` | - |
| Ch3 Table 5: a true 0.5 Sharpe rule takes about 20 years to pass the T-test, so never promote on who won this week | follows: no league promotes or relegates on recent results (retired in tr-606); the pre-registered system alone faces the real-money bar | `lab/core/gates.toml`, `docs/pipeline.md` | P5 |
| Ch3: fit on an expanding window (preferred) or a rolling one of 5 to 10 years, never a short one; pool across instruments | follows for the engine: its rules are pre-registered; replay starts at the stored price history and fits no return weights | `lab/system/backtest.py`, `lab/system/rules.toml` | P4 |
| Ch3: choose variations by behaviour (speed, correlation, cost), never by performance; prune pairs above 0.95 correlation; hyperopt grids count as variations | follows for the engine: rules and weights are pre-registered; each rule-set edit registers a trial, and the engine gates use that lane's count | `lab/core/risk.py` `deflated_sharpe`, `lab/system/store.py` `register_trial`, `lab/system/gates.py` | - |
| Ch3: do not use a method blindly because it came packaged in software | follows: rules are our own code; commercial packages are a NO-GO ([avenues](avenues.md)) | `docs/avenues.md` | - |
| Ch3 Table 14: haircut a back-test Sharpe by how it was fitted, 0.75 for out-of-sample bootstrap, 0.60 to 0.70 in sample | differs: `achievable_sr` 0.40 sets the volatility target outright. The haircut (`fit_factor`, `realistic_sharpe`) and the confidence grade are functions no job calls since the per-strategy scorer retired | `lab/core/risk.py` `book_vol_target`, `fit_factor`, `realistic_sharpe`, `lab/core/gates.toml` `[risk]` | - |

## Chapter 4, Portfolio Allocation

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch4 Table 8: handcrafted weights by grouping and correlation (round correlations to 0, 0.5, 0.9) | follows: the forecast weights 42/16/42 are handcrafted from Table 8 row 11; each asset group gets an equal share and each instrument an equal share of its group | `lab/system/rules.toml`, `lab/system/instruments.toml` `[groups]` | P4 |
| Ch4, App C: or a bootstrap on volatility-normalised returns, block length 10% of history, about 100 runs, averaged | differs: weights are handcrafted instead (Ch4 Table 12: no Sharpe-based weights under 10 years of data); the block bootstrap serves the Sharpe interval only | `lab/metrics.py` | - |
| Ch4 Table 12: with under 10 years of data make no Sharpe-based weight change (column C), and use column A for costs, which are predictable | follows: every weight is set once from the book's tables and correlations, none from Sharpe | `lab/system/rules.toml` | P4 |
| Ch4: an optimiser fed uncertain returns makes extreme, concentrated portfolios; equal weights are a hard benchmark to beat | follows for the engine: instrument weights are set by group and rules are pre-registered | `lab/system/instruments.toml`, `lab/system/rules.toml` | - |

## Chapter 5, Framework Overview

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch5: the framework is instruments, forecasts, combined forecast, volatility target, position sizing, portfolio of instruments; one pipeline for all three trader types | follows: one daily step runs instruments, combined forecast, volatility target, position and portfolio in that order | `lab/system/engine.py` `rebalance` | P4 |
| Ch5: stops come from market volatility, never from capital, and there are no profit targets; a trailing stop of about 4 daily price vols if you use one | follows: no stop and no profit target (Ch15's staunch trader) | `lab/system/engine.py` | P4, P5 |
| Ch5: run the framework in the same order for every trader type, only the settings differ | follows: every instrument goes through the one daily step with the same settings | `lab/system/engine.py` | P4 |

## Chapter 6, Instruments

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch6: drop instruments that are pegged, very low volatility, or near-duplicates; cost rises as liquidity falls | follows: the registry names its instruments by hand, and one whose standardised cost per round trip passes 0.01 SR is not traded (low volatility raises it) | `lab/system/instruments.py` `cheap_enough`, `lab/system/book.toml` | P4 |
| Ch6: diversify across instruments, because overconfidence shows as a concentrated book | follows: 23 instruments in six asset groups (equity, bonds, metals, commodities, fx, crypto), equal weight by group | `lab/system/instruments.toml` | P4 |
| Ch6 and Ch12: instrument minimum size limits who can trade what; keep at least 4 minimum lots at forecast 20 | follows: an instrument whose forecast-20 position is under 4 venue blocks (`min_blocks`) is dropped and the weights redone, on $10,000 of paper capital | `lab/system/instruments.py` `big_enough`, `lab/system/book.toml` | P4 |

## Chapter 7, Forecasts

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch7: a forecast is a volatility-standardised signal scaled to a mean absolute value of 10 and capped at 20, positive long and negative short | follows: EWMAC forecasts are volatility-standardised, scaled to 10 and capped at 20; a negative one sizes a short where the registry allows it | `lab/forecasts.py` `ewmac`, `lab/system/engine.py` `combine`, `position` | P4, P5 |
| Ch7, App B Table 49: EWMAC 2:8 to 64:256 with fixed scalars (8:32 is 5.3, 16:64 3.75, 32:128 2.65, 64:256 1.87), denominator in price points | follows: the scalars are in code | `lab/forecasts.py` `EWMAC_SCALAR`, `points_vol` | - |
| Ch7: carry as a second rule, scalar 30 | follows at weight 0: a swap's carry is minus its annualised funding over volatility, times 30; an ETF has none. The earlier funding research is a separate avenue | `lab/system/rules.py` `carry_forecast`, `lab/system/rules.toml`, `docs/carry.md` | - |
| Ch7: any other rule gets its scalar as 10 over its mean absolute forecast, set without looking at returns | differs: `breakout_forecast` has an approximate scalar, and acceleration and skew are in no rule. Follows for mean reversion: `meanrev16`'s 7.7 is 10 over its mean absolute raw forecast on the coins' daily closes | `lab/forecasts.py`, `lab/system/rules.toml` | - |
| Ch7: cap each rule at 20 before combining | follows: no rule's forecast passes 20 | `lab/forecasts.py`, `lab/system/rules.py` | P4 |

## Chapter 8, Combined Forecasts

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch8: forecast weights by handcrafting; the combined forecast is the weighted mean times a forecast diversification multiplier, capped at 20 | follows: EWMAC 16:64, 32:128, 64:256 at 42/16/42 times an FDM of 1.10 from Table 19's correlations, capped at 20; the weights and FDM are redone over the rules that have a value | `lab/system/engine.py` `combined_forecast`, `lab/system/rules.toml` | P4 |
| Ch8, App D: FDM is 1 over the square root of w H w', on forecast correlations, negatives floored at 0; floor 1.0, cap 2.5 | follows: tested on two rules at 0.9 (1.026), three at 0 (1.73), seven at 0 (the 2.5 cap; six at 0 is 2.45) and a floored negative | `lab/core/risk.py` `diversification_multiplier` | - |
| Ch8: each variation running as its own bot is the overconfidence chapter three warns about | follows: one book combines every rule variation into one forecast per instrument | `lab/system/engine.py` | P4, P5 |

## Chapter 9, Volatility Targeting

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch9: one annual percentage volatility target on current capital, recomputed at least daily | differs: the 20% target is recomputed daily, but on the fixed `capital` of 10,000, so gains and losses do not change the size | `lab/core/risk.py` `book_vol_target`, `position_value`, `lab/system/book.toml` | P4 |
| Ch9: the maximum target is half Kelly on a realistic Sharpe, never above 50% | follows: `kelly` 0.5 and `vol_target_cap` 0.5 | `lab/core/risk.py` `vol_target`, `lab/core/gates.toml` `[risk]` | - |
| Ch9 Table 25: cut the system's target for negative skew (column B halves it); it applies to the system's target and leaves a rule's share alone | follows in the function only (`negative_skew=True` halves it); the engine does not pass it | `lab/core/risk.py` `vol_target` | P4 |
| Ch9: a leveraged book needs a volatility target you can live with; losses scale with the target | follows in part: paper only, no leverage | `lab/stages/live.py` | - |

## Chapter 10, Position Sizing

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch10, App D: predictable risk is the EWMA of squared daily percentage returns with look-back 36 (A is 2/37), on daily data only (Ch15's "35" is the book's slip) | follows on daily closes: App D's recursion, started at the first squared return with no demeaning, tested against a hand loop and known daily closes (+10%, -10%, +20%), with a 36-return warmup | `lab/core/risk.py` `ewma_vol` | P5 |
| Ch10: position = forecast over 10 times the volatility scalar, so a forecast of 20 doubles the position | follows: forecast/10 times the volatility scalar, signed, so forecast 20 doubles it | `lab/system/engine.py` `position`, `lab/core/risk.py` `position_value` | P4 |
| Ch10: a position is in instrument units, rounded to a whole lot | follows: rounded to whole venue blocks | `lab/system/engine.py` `rounded`, `lab/system/instruments.toml` `block` | - |

## Chapter 11, Portfolios

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch11 Table 32: position = subsystem position times instrument weight times an instrument diversification multiplier | follows: subsystem position times the instrument weight times the IDM | `lab/system/engine.py` `position`, `idm` | P4 |
| Ch11: instrument weights handcrafted by correlation; subsystem return correlation is about 0.7 times the price correlation (App C); IDM capped at 2.5 | follows: weights by asset group; the IDM is App D's on 0.7 times the instruments' return correlations (weekly returns over three years), and a missing correlation counts as 1 | `lab/core/risk.py` `subsystem_corr`, `diversification_multiplier`, `lab/system/sim.py` | P4 |
| Ch11 Table 33, "Position inertia" box: no trade while the current position is within 10% of the rounded target; fewer trades for slow rules | follows: no trade while the position is within 10% of its rounded target, else a trade to the target | `lab/system/engine.py` `buffered_trade`, `lab/core/risk.py` `inertia` | P4 |
| Ch11: no check that open positions are not all the same bet | differs: the IDM prices correlation into every position and gross exposure is capped at the book's capital, but no check stops the coins becoming one bet | `lab/system/engine.py` `idm`, `exposure_scale` | - |

## Chapter 12, Speed and Size

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch7, Ch12: a discretionary or event call becomes a volatility-standardised forecast, slow enough for the speed limit | follows at weight 0: `calls20` reads an event rule's call as 10 in its direction on an instrument of the book, held 20 sessions with later calls ignored until it expires, so at most 12.6 round trips a year, 0.126 Sharpe units at `max_std_cost` 0.01 | `lab/system/rules.py` `calls_forecast`, `lab/system/rules.toml` | - |
| Ch12: standardised cost per round trip is 2 times the cost per trade over 16 times annual cash volatility; cost in Sharpe units is that times turnover | follows for the filter: cost per round trip over annual volatility, annual already, so no 16. No job turns it into Sharpe units with a turnover since the per-strategy scorer retired | `lab/core/risk.py` `standardised_cost`, `cost_in_sharpe`, `lab/system/instruments.py` | - |
| Ch12 Table 35, Table 34: speed limit, never pay more than a third of a realistic Sharpe in cost: 0.13 a year at 0.40, 0.08 at 0.25; the dearest instrument sets the rule set | missing as a gate: `max_cost_sr` 0.13 is set, and only the test of `calls20` reads it; the gate left with the per-strategy scorer | `lab/core/gates.toml` `[risk]`, `lab/tests/test_system.py` | P5 |
| Ch12: cost adjust a rule's weight only within 0.95 to 1.05 once the limit applies | missing | - | - |
| Ch12: trade illiquid instruments slowly rather than underweight them; a position must be at least 4 minimum lots at forecast 20 | follows for the minimum: 4 venue blocks at forecast 20; every instrument trades at the same speed | `lab/system/instruments.py` `big_enough`, `lab/system/book.toml` | P4 |
| Ch12, App A: use conservative costs in every back-test | follows: each instrument's `cost_bps` on every fill, funding and borrow charged daily, a gross-edge stress and a slippage sweep | `lab/system/instruments.toml`, `lab/system/sim.py`, `lab/system/gates.py` | - |

## Chapter 13, Semi-automatic Trader

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch13: a discretionary trader cannot back-test, so expect at most 0.25 Sharpe per instrument and 0.5 for the portfolio, size with a stop of volatility terms, and run at least 4 instruments | n/a: we are not a discretionary trader; the news lane is the nearest case and never trades | `docs/operating-rules.md` | - |
| Ch13: stop loss is a multiple of daily price volatility, never of capital; no profit targets | follows: the engine runs Ch15's no-stop option and has no profit target | `lab/system/engine.py` | P4 |

## Chapter 14, Asset Allocating Investor

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch14: the no-rule benchmark is a constant +10 forecast, volatility-targeted, rebalanced weekly with a 10% buffer, inside the 0.08 speed limit | differs: the benchmark is the same instruments held, equal by group, at the book's average exposure, with no volatility target | `lab/system/gates.py` | - |
| Ch14: for an investor the portfolio comes from handcrafting over asset classes (cash, bonds, equities, property, commodities) | follows in part: six asset groups share the weight equally; there is no property and no cash group | `lab/system/instruments.toml` `[groups]` | - |
| Ch14: expect a Sharpe of at most 0.4 for a static portfolio | missing | - | - |

## Chapter 15, Staunch Systems Trader

| Rule | Status | Where | Closes |
|---|---|---|---|
| Ch15 Tables 42, 43: worked example, 4 rules weighted per Table 45 give an FDM of 1.31; turnover per rule variation and the cost ceiling it implies | follows for the FDM: weights 21/8/21/50 on Table 19's correlations give 1.31 in the tests; turnover per variation is the system's | `lab/core/risk.py` `diversification_multiplier`, `lab/tests/test_risk.py` | P4 |
| Ch15: the rule set is the slow EWMAC variations plus carry, run on daily data; the realised cost of the worked system is 0.113 SR, inside the 0.13 limit | follows except for carry's weight: EWMAC 16:64, 32:128 and 64:256 on daily closes, with carry calculated at weight 0 | `lab/system/rules.toml` | P4 |
| Ch15: set the volatility target from realistic Sharpe, half Kelly and skew, then recompute daily | follows for the target; the capital it applies to is fixed (Ch9) | `lab/core/risk.py` `vol_target`, `book_vol_target` | P4 |

## Epilogue

| Rule | Status | Where | Closes |
|---|---|---|---|
| Epilogue: be humble, sceptical and pessimistic; do not trust back-tests even out of sample; assume a diversified system rarely beats a Sharpe of 1.0 | follows: lockbox, deflated Sharpe and the real-money bar | `docs/pipeline.md#the-real-money-bar` | - |
| Epilogue: know your costs, stick to speed limits, use half Kelly, avoid low-volatility instruments | follows for costs, half Kelly and the instrument filter; the speed limit gates nothing (Ch12) | `lab/core/risk.py`, `lab/core/gates.toml` `[risk]`, `lab/system/instruments.py` | P4 |
| Epilogue: be diligent building, lazy running; do not meddle | follows: the guard, `GUARD_LIFTED` only by PR | `docs/live.md` | - |

## Glossary

| Rule | Status | Where | Closes |
|---|---|---|---|
| Glossary: definitions of standard deviation, Sharpe, skew, kurtosis, Kelly, EWMA, back-test, instrument | missing: the repo keeps no glossary since the site's was removed | - | - |

## Appendix A, Resources

| Rule | Status | Where | Closes |
|---|---|---|---|
| App A: when buying commercial software, ask whether it can implement the rules in the right framework, back-test expanding out of sample or walk forward, fit across instruments and use conservative costs; we hold our own code to the same test | follows on backtests and costs: the engine uses pre-registered rules and next-price fills with funding and borrow charged | `lab/system/backtest.py`, `lab/system/sim.py` | P4 |
| App A: further reading (Kahneman, Shefrin, Poundstone's *Fortune's Formula*, Taleb) and free data sources | n/a: reading list | [reading.md](knowledge/reading.md) | - |
| App A: do not hand your money to social trading platforms | follows: dry run only; see the social alerts row in [avenues](avenues.md) | `docs/avenues.md` | - |

## Appendix B, Trading Rules

| Rule | Status | Where | Closes |
|---|---|---|---|
| App B: the A and B system (early profit taker A=5, B=20; early loss taker A=20, B=5) with a trailing stop in volatility units | differs: not implemented; its stop idea is the Ch5 and Ch13 stop we lack | - | - |
| App B: EWMAC with look-backs 2:8, 4:16, 8:32, 16:64, 32:128, 64:256, decay A = 2/(L+1), assumes no weekends in the price series | differs for coins, which trade weekends, so the spans mean calendar days; an ETF has no weekend closes, as the book assumes | `lab/forecasts.py` `ewmac` | - |
| App B: the carry rule | follows at weight 0 (Ch7) | `lab/system/rules.py` `carry_forecast` | - |

## Appendix C, Portfolio Optimisation

| Rule | Status | Where | Closes |
|---|---|---|---|
| App C: handcrafting, the grouped weights of Table 8, and the correlation round-off | follows: the forecast weights come from Table 8 and the FDM from Table 19's correlations, never from returns | `lab/system/rules.toml` | P4 |
| App C: bootstrap with block resampling and averaging, which beats one optimiser run | differs: handcrafted weights instead (Ch4 Table 12); the bootstrap serves the Sharpe interval only | `lab/metrics.py` | - |
| App C: subsystem return correlation is about 0.7 times the price correlation | follows | `lab/core/risk.py` `subsystem_corr` | - |

## Appendix D, Framework Details

| Rule | Status | Where | Closes |
|---|---|---|---|
| App D: FDM and IDM formulas, scalar estimation without looking at returns, EWMA 36 volatility | follows for the formulas and the estimator; scalar estimation is the system's | `lab/core/risk.py` `diversification_multiplier`, `ewma_vol` | P4 |
| App D: the combined forecast is capped at 20 after the multiplier | follows | `lab/system/engine.py` `combine` | - |

## Beyond the book

Where the framework does not reach, with the book's reason:

- **Event and sports lanes.** The framework is for forecast-and-volatility sizing; a binary bet is sized by Kelly on the bet. Speed limits still apply: 17k Kalshi orders a day, every family net negative, is the book's overtrading warning. That lane's own plan applies it.
- **A coin's year of 365 days.** See Chapter 1.

## What follows already and stays

Daily-return intervals judged on their low end (Ch3's two-sigma test), deflated Sharpe over trials, the lockbox, conservative costs, holding as a benchmark, EWMAC scalars, and paper only.
