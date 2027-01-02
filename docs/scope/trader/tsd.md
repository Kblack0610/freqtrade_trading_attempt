# Trader TSD

Implements the [PRD](prd.md). The component map is [architecture](../../architecture.md); the module inventory is the [README](../../../README.md#layout).

## Architecture

One image, `git.kblab.me/kblack0610/trader`, runs every part: nightly and hourly jobs, and the site. Deploy manifests live in home-config `apps/freqtrade/`; a change goes live when home-config bumps the image digest (`docs/operations/deploy.md`).

- Data: `lab/system/prices.py` writes daily closes to Postgres; `lab/events/` records venue quotes to MinIO parquet and metadata to Postgres.
- System: `lab/system/run.py` and `lab/system/backtest.py` share the daily step in `sim.py`; `lab/system/gates.py` reads the stored books and writes the readiness verdict.
- Site: `web/app.py`, FastAPI and Jinja, reads Postgres through a SELECT-only role.

## Data model

Postgres database `trader`, schema from numbered files in `lab/migrations/` applied by `lab/migrate.py`. Tables hold trials, daily closes, the system's books, paper accounts and decisions, readiness verdicts and market metadata.

## Acceptance criteria and verification

| AC | How it is satisfied | Verified by |
|---|---|---|
| AC1 | `lab/stages/live.py` places nothing while `GUARD_LIFTED` in `lab/money/guard.py` is false, and `lab/system` has no order path | `lab/tests/test_guard.py`, `test_stages_live.py`, `test_money.py` |
| AC2 | One paper pass and ledger; every client listed on a money map | `lab/tests/test_money.py` |
| AC3 | Registry `lab/jobs.toml` resolved by `python -m lab run <job>` | `lab/tests/test_jobs.py` |
| AC4 | Block bootstrap intervals, deflated Sharpe over the one trial count (`risk.trial_count`) and gates as data in `lab/core/gates.toml` | `lab/tests/` for `metrics`, `risk` and `system_gates` |
| AC5 | `web/auth.py` gates every route; no write routes | `lab/tests/test_web.py` |

## Risks

Overfitting is the main one; the deflated-Sharpe gate over the trial register and the lockbox constrain it. Live job health must be read from home-k3s.
