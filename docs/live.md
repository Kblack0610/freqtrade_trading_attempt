# Live orders

Nothing here trades money. `lab/stages/live.py` refuses every order, and no manifest runs it. This page says what it checks, what a human changes to lift the guard, and how live positions would be reconciled and backed up.

## What the guard checks

`lab/money/guard.py` `refusals()` is the one door every real-money order goes through, whatever the engine or venue. `lab/stages/live.py` `place()` calls it for any `Orders` adapter (Kalshi, Alpaca, Manifold), and the client is never asked to place while it names a reason. `GUARD_LIFTED` is False, so every `place()` is refused before the client or the database is read. With the guard lifted, an order still goes out only when all of these hold:

- The stake (price x count, before fees) is within the stage named in `[live]` of `lab/core/gates.toml`.
- The held positions plus this one are within the stage's `max_open`.
- The venue is in `[live] venues`.
- The strategy is at ready on that venue (`lab/core/readiness.py`).
- The bankroll is not stopped (`bankroll.breached_at` is empty; see Watcher in the README).

What the checks hold an order to is [The real-money bar](pipeline.md#the-real-money-bar). Stake and open positions have one home, the `[live]` stage of `[[book.stages]]`. The bankroll has one home, `[bankroll]`: its `ceiling` caps the summed capital of every money account across lanes, its `day_stop` stops entries on a $100 day loss, and `lab/money/watcher.py` enforces both with `[book] hard_stop` (README, One bankroll).

The systematic engine (`lab/system/`) has no order path: `lab/tests/test_money.py` lists every outbound client in the repo, and none of its rows is an order client of the engine.

## Lifting the guard

This is a human decision, made in one PR, and only after a strategy reaches ready and the Accounts and keys phase passes:

1. Set `GUARD_LIFTED = True` in `lab/money/guard.py` and change the tests that hold it False, `test_the_shipped_guard_refuses_whatever_else_holds` in `lab/tests/test_guard.py` and the assertion in `lab/tests/test_stages_live.py`.
2. Change the docs that state the rule: `docs/idea.md` in the lab project, the anchor, the running plan and the guard section of the README.
3. Deploy the live pass in home-config. Nothing does today.

## What these checks do not cover

- **Open loss.** The guard reads only the stake, so the bankroll's day stop and hard stop are the only limit on a position that falls.
- **Resting orders.** An order counts toward `max_open` once it fills, since `Orders` lists no resting orders, so a caller places one order at a time.
- **Liquidity over time.** BTC/USD on Kraken traded $384M in one 24-hour reading on 2026-11-05, against $3.6M on Binance.US. Measure again before Stage 1.

## Reconciliation

The exchange is the source of truth, and the stored book is our working notes. Compare each held position, open order and the cash balance with the exchange's, using a read key. This is not built, and needs that key, so it belongs to the Accounts and keys phase.

**When.** Before a human starts entries, and on each watcher pass once a read key exists. An order can fill between the two reads, so a mismatch counts only when it survives two passes.

**On a mismatch.** The watcher stops entries and pages the human. No automation edits the stored book or places an order to fix it. A human finds the cause and acts in the exchange UI. An unexplained mismatch demotes the strategy to Stage 0.

## Backups

- The `trader-postgres-backup` CronJob (home-config `apps/freqtrade/`) dumps `trader` to the NAS daily at 03:20 UTC. Test a restore from it before Stage 1.
- Orders, fills and fees are exported from the exchange monthly. That ledger is the tax record, and it survives losing everything else.
- Keys stay in SOPS in home-config. No backup holds them.
