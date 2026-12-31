# Survivorship gain by liquidity band (2026-12-09, tr-600)

On binanceus the survivorship reruns of 2026-12-08 (tr-583) beat their whitelist folds by +0.005 to +0.045 a trade on all 11 strategies that passed the gate. This read asks whether that gain comes from pairs a real order could not fill. It does: on these numbers the gain is a thin-pair artefact and is not evidence of edge.

## Findings

- 91% to 100% of each strategy's summed universe return comes from pairs whose median daily volume in the test month was under 10k USDT. Universe trades on pairs at 100k USDT a day or more are 0 to 13% of the total.
- On fillable pairs only (median daily volume at least 100k USDT, spread estimate under 0.6%, still listed at month end) the universe's mean a trade is below the whitelist's for 10 of 11 strategies, from -0.0002 to -0.0126. The exception, ClucMay72018 (+0.0047), rests on 6 trades.
- Delisting pairs do not explain the gain. Leaving them out moves no gap by more than 0.0002, and they hold 0 to 51 trades a strategy.
- The spread estimate separates less: the universe beats the whitelist in every spread band. It is a high-low proxy on 1h bars, and a pair with no trade in most hours reads low on it, so volume is the better thinness measure here.
- The whitelist itself is not liquid on this venue. Many of its USD pairs trade under 10k a day too (DOT/USD about 6k in 2025-10), so the whitelist folds carry some of the same fill risk.

## Method

`python -m lab.crypto.survivorship_bands --rerun STRATEGY ...` (the script and its test `lab/tests/test_survivorship_bands.py` left the repo once the study was done, tr-676; `b37ef82` is the last commit holding them) reran each strategy's 12 survivorship folds over the same pairs, with the same tuned parameters and the same runner as the analysis job, in the `sha-0632db5` image. That image still holds the strategies #361 retired. Each rerun matched its stored trade count and expectancy exactly. Candles came from the 2026-12-09 candle snapshot (MinIO `trader-markets/candles`). The gap column is the gate's own, against every whitelist trade of the same folds (`walkforward.tuned_returns`). The whitelist side of a band counts only folds whose trades `walkforward_trades` dates in full ("W dated").

Liquidity per pair and test month, from its 1h candles: the median daily quote volume, and the Abdi-Ranaldo (2017) close-high-low spread estimate. The estimate ranks pairs (BTC/USDT about 0.3%), but its absolute level is too high to price a fill.

## Report

| Strategy | Gap | Universe trades on fillable pairs | Gap, fillable pairs only | Share of the universe's summed return from <10k pairs | Gap without delisting pairs | Delisting trades |
|---|---|---|---|---|---|---|
| DCASafetyOrders | +0.0348 | 15 of 823 | -0.0017 | 97% | +0.0348 | 4 |
| GridLadder | +0.0453 | 7 of 465 | -0.0110 | 97% | +0.0451 | 1 |
| CombinedBinHAndCluc | +0.0266 | 4 of 2289 | -0.0011 | 98% | +0.0266 | 17 |
| Bandtastic | +0.0265 | 17 of 1149 | -0.0024 | 99% | +0.0265 | 9 |
| UniversalMACD | +0.0255 | 5 of 2329 | -0.0048 | 98% | +0.0255 | 12 |
| CMCWinner | +0.0245 | 6 of 1242 | -0.0009 | 101% | +0.0246 | 7 |
| ClucMay72018 | +0.0240 | 6 of 2880 | +0.0047 | 99% | +0.0239 | 30 |
| BinHV27 | +0.0214 | 4 of 1587 | -0.0126 | 100% | +0.0215 | 5 |
| EMASkipPump | +0.0168 | 95 of 2366 | -0.0002 | 98% | +0.0169 | 3 |
| SampleStrategy | +0.0074 | 44 of 802 | -0.0047 | 91% | +0.0074 | 0 |
| CofiBitStrategy | +0.0049 | 1532 of 14662 | -0.0005 | 95% | +0.0048 | 51 |

By median daily volume, USDT. U: universe trades, mean a trade, share of the universe's summed return. W: whitelist trades (folds with dated trades only), mean a trade.

| Strategy | W dated | <10k | 10k-100k | 100k-1M | >=1M | no candles |
|---|---|---|---|---|---|---|
| DCASafetyOrders | 454 of 454 | U 754 +0.0538 97%; W 153 +0.0233 | U 51 +0.0150 2%; W 119 +0.0171 | U 12 +0.0255 1%; W 139 +0.0075 | U 6 +0.0043 0%; W 43 +0.0123 |  |
| GridLadder | 253 of 253 | U 398 +0.0670 97%; W 69 +0.0240 | U 57 +0.0133 3%; W 44 +0.0081 | U 9 +0.0082 0%; W 96 +0.0097 | U 1 -0.0000 -0%; W 44 +0.0124 |  |
| CombinedBinHAndCluc | 657 of 657 | U 2154 +0.0370 98%; W 393 +0.0109 | U 111 +0.0096 1%; W 179 +0.0062 | U 24 +0.0093 0%; W 66 +0.0019 | U 0 n/a 0%; W 19 +0.0113 |  |
| Bandtastic | 586 of 586 | U 1087 +0.0327 99%; W 271 +0.0071 | U 40 +0.0036 0%; W 189 +0.0037 | U 19 +0.0066 0%; W 108 -0.0004 | U 3 -0.0038 -0%; W 18 +0.0065 |  |
| UniversalMACD | 400 of 400 | U 2234 +0.0317 98%; W 129 +0.0156 | U 87 +0.0141 2%; W 117 +0.0030 | U 8 -0.0105 -0%; W 125 -0.0012 | U 0 n/a 0%; W 29 -0.0022 |  |
| CMCWinner | 900 of 900 | U 1175 +0.0290 101%; W 399 +0.0054 | U 60 -0.0035 -1%; W 307 +0.0010 | U 7 +0.0049 0%; W 177 -0.0000 | U 0 n/a 0%; W 17 +0.0050 |  |
| ClucMay72018 | 120 of 193 | U 2746 +0.0431 99%; W 90 +0.0150 | U 104 +0.0117 1%; W 13 +0.0058 | U 30 +0.0099 0%; W 11 +0.0067 | U 0 n/a 0%; W 6 +0.0180 |  |
| BinHV27 | 1528 of 3327 | U 1475 +0.0251 100%; W 452 +0.0077 | U 108 -0.0004 -0%; W 474 +0.0001 | U 4 -0.0107 -0%; W 532 -0.0010 | U 0 n/a 0%; W 70 -0.0003 |  |
| EMASkipPump | 2373 of 4880 | U 1973 +0.0199 98%; W 391 +0.0074 | U 286 +0.0033 2%; W 492 -0.0010 | U 87 -0.0001 -0%; W 1117 -0.0011 | U 20 +0.0003 0%; W 373 -0.0013 |  |
| SampleStrategy | 82 of 601 | U 650 +0.0083 91%; W 39 +0.0080 | U 101 +0.0071 12%; W 29 +0.0004 | U 47 -0.0032 -3%; W 13 +0.0000 | U 4 +0.0009 0%; W 1 -0.0000 |  |
| CofiBitStrategy | 3587 of 7076 | U 7747 +0.0073 95%; W 230 +0.0021 | U 5214 +0.0008 7%; W 972 -0.0008 | U 1499 -0.0006 -1%; W 2034 -0.0012 | U 202 -0.0009 -0%; W 351 -0.0010 |  |

By spread estimate. U: universe trades, mean a trade, share of the universe's summed return. W: whitelist trades (folds with dated trades only), mean a trade.

| Strategy | W dated | <0.3% | 0.3%-0.6% | 0.6%-1.2% | >=1.2% | no candles |
|---|---|---|---|---|---|---|
| DCASafetyOrders | 454 of 454 | U 315 +0.0384 29%; W 298 +0.0130 | U 193 +0.0425 20%; W 115 +0.0196 | U 168 +0.0478 19%; W 31 +0.0227 | U 147 +0.0907 32%; W 10 +0.0335 |  |
| GridLadder | 253 of 253 | U 155 +0.0696 39%; W 182 +0.0116 | U 98 +0.0378 13%; W 58 +0.0180 | U 111 +0.0446 18%; W 7 +0.0196 | U 101 +0.0798 29%; W 6 +0.0335 |  |
| CombinedBinHAndCluc | 657 of 657 | U 554 +0.0306 21%; W 290 +0.0015 | U 436 +0.0265 14%; W 231 +0.0124 | U 713 +0.0324 29%; W 106 +0.0189 | U 586 +0.0500 36%; W 30 +0.0149 |  |
| Bandtastic | 586 of 586 | U 444 +0.0226 28%; W 343 +0.0019 | U 253 +0.0191 13%; W 160 +0.0054 | U 253 +0.0323 23%; W 69 +0.0097 | U 199 +0.0639 36%; W 14 +0.0368 |  |
| UniversalMACD | 400 of 400 | U 611 +0.0269 23%; W 209 +0.0035 | U 473 +0.0205 14%; W 164 +0.0018 | U 553 +0.0310 24%; W 22 +0.0363 | U 692 +0.0414 40%; W 5 +0.0620 |  |
| CMCWinner | 900 of 900 | U 462 +0.0285 39%; W 564 +0.0013 | U 283 +0.0153 13%; W 228 +0.0043 | U 275 +0.0282 23%; W 81 +0.0072 | U 222 +0.0389 25%; W 27 +0.0091 |  |
| ClucMay72018 | 120 of 193 | U 718 +0.0354 21%; W 43 +0.0105 | U 442 +0.0354 13%; W 48 +0.0169 | U 797 +0.0407 27%; W 21 +0.0152 | U 923 +0.0502 39%; W 8 +0.0030 |  |
| BinHV27 | 1528 of 3327 | U 639 +0.0196 34%; W 1051 +0.0002 | U 394 +0.0148 16%; W 386 +0.0046 | U 308 +0.0362 30%; W 69 +0.0109 | U 246 +0.0302 20%; W 22 +0.0093 |  |
| EMASkipPump | 2373 of 4880 | U 863 +0.0126 27%; W 1945 -0.0009 | U 612 +0.0103 16%; W 353 +0.0052 | U 539 +0.0255 34%; W 55 +0.0068 | U 352 +0.0263 23%; W 20 +0.0130 |  |
| SampleStrategy | 82 of 601 | U 256 +0.0067 29%; W 61 +0.0013 | U 226 +0.0035 13%; W 9 -0.0082 | U 198 +0.0088 29%; W 12 +0.0267 | U 122 +0.0139 28%; W 0 n/a |  |
| CofiBitStrategy | 3587 of 7076 | U 5175 +0.0010 9%; W 2973 -0.0011 | U 4718 +0.0020 16%; W 575 -0.0006 | U 3196 +0.0059 31%; W 32 +0.0065 | U 1573 +0.0166 44%; W 7 +0.0252 |  |
