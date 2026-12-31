# Trader TSD

Implements the [PRD](prd.md). The component map is [architecture](../../architecture.md); the module inventory is the [README](../../../README.md#layout).

## Architecture

One image, `git.kblab.me/kblack0610/trader`, runs every part: bot pods, nightly and hourly jobs, and the site. Deploy manifests live in home-config `apps/freqtrade/`; a change goes live when home-config bumps the image digest (`docs/operations/deploy.md`).

- Bots: `lab/crypto/bot.py` picks a roster row by pod ordinal and starts `freqtrade trade` in dry run (job name `league`).
- Data: `lab/crypto/backfill.py` writes candles to the lab PVC; `lab/crypto/ingest.py` reads bot APIs; `lab/events/` records venue quotes to MinIO parquet and metadata to Postgres.
- System: `lab/system/run.py` and `lab/system/backtest.py` share the daily step in `sim.py`; `lab/system/gates.py` reads the stored books and writes the readiness verdict.
- Site: `web/app.py`, FastAPI and Jinja, reads Postgres through a SELECT-only role.

## Data model

Postgres database `trader`, schema from numbered files in `lab/migrations/` applied by `lab/migrate.py`. Tables hold trials, chunks, folds, derived metrics, paper accounts and decisions, market metadata and job runs.

## Acceptance criteria and verification

| AC | How it is satisfied | Verified by |
|---|---|---|
| AC1 | `lab/crypto/bot.py` refuses keys and non-dry-run config; `lab/crypto/live.py` refuses while `GUARD_LIFTED` is false | `lab/tests/test_league.py`, `test_live.py` |
| AC2 | One paper pass and ledger; every client listed on a money map | `lab/tests/test_money.py` |
| AC3 | Registry `lab/jobs.toml` resolved by `python -m lab run <job>` | `lab/tests/test_jobs.py` |
| AC4 | Block bootstrap intervals, deflated Sharpe over the one trial count (`risk.trial_count`) and gates as data in `lab/core/gates.toml` | `lab/tests/` for `metrics`, `risk` and `system_gates` |
| AC5 | `web/auth.py` gates every route; no write routes | `lab/tests/test_web.py` |

## Risks

Overfitting is the main one; the deflated-Sharpe gate over the trial register and the lockbox constrain it. Live job health must be read from home-k3s.
