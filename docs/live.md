# Live bots

Nothing here trades money. `lab/crypto/live.py` always refuses, and no manifest starts it. This page says what it would check, what a human changes to lift the guard, and how a live bot would be reconciled and backed up.

## What `lab/crypto/live.py` checks

The guard has two layers. `lab/money/guard.py` `refusals()` is the one door every real-money start runs, whatever the engine: `GUARD_LIFTED`, the stage caps, the venue list, ready (`lab/core/readiness.py`) and the bankroll kill switch. `lab/crypto/live.py` adds the Freqtrade config checks on top. `lab/stages/live.py` `place()` is the door for any `Orders` adapter (Kalshi, Alpaca, Manifold): it reads the stake (price x count), the open positions, ready and the bankroll, and the client is never asked to place while `refusals()` names a reason. A Kalshi or broker live path goes through it and adds only its own engine checks. `lab/crypto/bot.py` names the same reasons when it refuses a config that could trade money, and refuses it whatever they say.

`GUARD_LIFTED` is False, so `main()` exits 2 before it reads a config, a key or the database. With the guard lifted, it builds the config from the stage named in `[live]` of `lab/core/gates.toml` and exits 2 unless all of these hold on the merged config:

- Real orders, spot, no margin.
- Stake and open trades are numbers within the stage. `unlimited`, -1 and infinity are refused.
- `position_adjustment_enable` and `force_entry_enable` are false, so a position cannot grow past its stake.
- Telegram is off, since it carries `/forceexit`.
- `initial_state` is `stopped`.
- `stoploss_on_exchange` is true.
- The bot API is on, so the watcher can stop the bot.
- The venue is in `[live] venues`, the pair list is one `StaticPairList`, and every pair is in `[live] pairs`.
- Key and secret are set, and no `FREQTRADE__` env var is.
- `confidence.ready` is true for this strategy on this venue.
- The bankroll is not stopped (`bankroll.breached_at` is empty; see Watcher in the README).

A bot with open trades also refuses to start when its strategy, params, venue, pairs or caps differ from its last start. The rules behind these checks are in `docs/operating-rules.md`.

What the checks hold a start to is [The real-money bar](pipeline.md#the-real-money-bar): one strategy on Kraken BTC/USD, a $25 stake with 3 open at most, and $500 total at risk. Stake and open trades have one home, the `[live]` stage of `[[book.stages]]`, which `/book` reads too. The bankroll has one home, `[bankroll]`: its `ceiling` caps the summed capital of every money account across lanes, its `day_stop` stops entries on a $100 day loss, and `lab/money/watcher.py` enforces both with `[book] hard_stop`, cancelling a bot's resting entry orders too (README, One bankroll). The keys file loads last, and the checks run after it, so it cannot raise a cap.

## Lifting the guard

This is a human decision, made in one PR, and only after a strategy reaches ready and the Accounts and keys phase passes:

1. Set `GUARD_LIFTED = True` in `lab/money/guard.py` and change `test_the_guard_is_on` and `test_the_shipped_guard_refuses_whatever_else_holds`.
2. Change the docs that state the rule: `docs/idea.md` in the lab project, the anchor, the running plan and the guard section of the README.
3. Give `lab/crypto/ingest.py` and the not-dry-run alert their exception for the live namespace. Both refuse a live bot today.
4. Add `apps/freqtrade-live/` in home-config. `lab/crypto/bot.py` stays as it is, and it refuses this config.

## What these checks do not cover

- **A strategy's own stop.** `strategies` holds no stoploss, so a wide stop passes here. The Open loss gate in the score is the only limit on it.
- **A restart.** `initial_state: stopped` means a restarted bot runs no exit logic until a human calls `/start`. Open trades keep their exchange stops and nothing else. That is the price of a killed bot staying down.
- **A gap on a limit stop.** Kraken's limit stop can be passed by a fast fall, and it also offers a market stop. Binance.US is out of `[live] venues`, and its stop is limit only.
- **The narrower pair list.** Scores come from ten pairs and `[live] pairs` holds one, BTC/USD. Re-run the strategy on that pair before funding it.
- **Liquidity over time.** BTC/USD on Kraken traded $384M in one 24-hour reading on 2026-11-05, against $3.6M on Binance.US. Measure again before Stage 1.

## Reconciliation

The exchange is the source of truth. The bot's sqlite is its working notes.

**What to compare,** using the read key and the bot API:

| Exchange | Bot | Mismatch when |
|---|---|---|
| Balance of each coin | Sum of open trade amounts | They differ by more than dust, including a coin held with no open trade |
| Open orders | Open orders on open trades | The exchange has an order the bot does not, or the reverse |
| Stop order per position | `stoploss_on_exchange` order id | A position has no live stop |
| USD balance | Wallet less open stakes | Difference is above the fees of the day |

**When.** Before any human calls `/start`, and on each watcher pass once a read key exists. An order can fill between the two reads, so a mismatch counts only when it survives two passes.

**On a mismatch.** The watcher stops entries and pages the human. No automation edits sqlite or places an order to fix it. A human finds the cause and acts in the exchange UI. An unexplained mismatch demotes the strategy to Stage 0, per the plan's demotion row.

This needs the read key, so it gets built in the Accounts and keys phase. The watcher reads only the bot today.

## Backups

P1 chose not to back up bot sqlite, because a loss only restarted a dry run. For a live bot it is the record of which position belongs to which trade.

- Bot sqlite gets an online `.backup` every hour and on each stop, copied off the node, because a local-path PVC lives on one disk.
- `freqtrade-ingest` already copies each trade with its raw JSON to Postgres every 5 minutes. The `trader-postgres-backup` CronJob (home-config `apps/freqtrade/`) dumps `trader` to the NAS daily at 03:20 UTC. Test a restore from it before Stage 1.
- Orders, fills and fees are exported from the exchange monthly. That ledger is the tax record, and it survives losing everything else.
- Keys stay in SOPS in home-config. No backup holds them.

**If sqlite is lost,** do not restore blind. Keep the bot stopped, compare the newest backup with the exchange, and start from the backup only if every position matches. Otherwise close the positions in the exchange UI and start on an empty database. `bot_trades` keys on `open_date`, so the old life's trades stay in Postgres.
