# News latency study

A measurement only, filed under the avenues row "News latency study". It puts a number on how fast a coin's price moves after a feed item names it. Trading on news stays NO-GO ([avenues](avenues.md), "News latency trading"): nothing here trades, calls or promotes anything.

## Result

Run 2026-12-08 over items with `ts` from 2026-11-15 (the ledger's start) to 2026-12-09, five coins (BTC, ETH, SOL, DOGE, XRP), Binance.US 1m candles. A move is the first 1m candle whose cumulative log return from the pre-item close reaches 3 sigma of the preceding 2 hours, within 60 minutes. Every item is paired with a placebo: the same coin at the same clock time 7 days earlier, measured the same way.

| Source | Items kept | Moved within 60 min | Placebo moved | Difference (share, 1 se) | Median seconds to move, items | Same, placebo |
|---|---|---|---|---|---|---|
| bluesky | 1,480 (BTC 772, ETH 329, DOGE 177, SOL 147, XRP 55) | 210 (14.2%) | 13.1% | +1.1 points (1.3) | 406, quartiles 109 to 1,421 | 592 |
| rss | 9 | 0 | 22.2% | too few | none | 1,760 |
| edgar | 5 | 1 | 20.0% | too few | 2,685 (one move) | 2,626 |

- No lead is measurable. A bluesky item is followed by a 3-sigma move in the next hour 1.1 points more often than a placebo hour, inside one standard error. The 14% is what a 60-candle test finds by chance.
- The median latency of 406 s is not a reaction time: it is a median over the 14% that moved, and a placebo's is 592 s. Moves in the first minute (42 items against 29 placebos) are as likely a post that follows a move already under way: candle 0 holds the post, so the test cannot separate cause from effect and does not claim to.
- rss and edgar have too few coin items (9 and 5 after declustering) to say anything. The two RSS feeds are stock and macro news, and the edgar items are bitcoin ETF filings.
- gdelt is excluded: its `ts` is the 15-minute batch label, later than the insert time, so the real publication time is not recoverable.
- Feed-side delay: `ingested_at - ts` has a median of 1.2 s for bluesky, 147 s for edgar and 440 s for rss (read 2026-12-08, items naming a coin). A sub-minute edge would need a faster feed than rss or edgar before price is the limit.

What this does not say: that news never moves price (a large, scheduled or exchange-specific item may), or that the sentiment sign predicts direction (the sign was not tested). Only that a post naming a coin does not, on this sample, mark the start of a move. The NO-GO reopens on the avenues row's own condition: a measured sub-minute edge net of cost that clears the speed limit.

## Method and re-run

The script left the repo once the study was done (tr-676); `b37ef82` is the last commit holding it, `lab/events/research/news_latency.py` (tests: `lab/tests/test_news_latency.py`). Restore both from there to rerun. Inputs: feed-ingest's `feed_items` through the read-only `feed_reader` role (`FEED_DATABASE_URL`, Secret `freqtrade/trader-feeds`), items whose text names a coin (word match, `COINS` in the script), the item's own `ts`, and Binance.US 1m klines of the coin's USDT pair. Per coin, an item under 30 minutes after the last kept item is dropped. Constants: 120 candles for sigma, 60 for the horizon, Z of 3, placebo 7 days back. An item or placebo with a missing candle is dropped from both.

```
python -m lab.events.research.news_latency --since 2026-11-15 --until 2026-12-09 --json out.json
```

Port-forward `freqtrade/svc/trader-postgres` (never `kubectl exec` in a pod); the script prints the table above per source and writes every row to the JSON. The data window grows with the ledger: a rerun after a month or more adds items, and rss and edgar need far more before they say anything.
