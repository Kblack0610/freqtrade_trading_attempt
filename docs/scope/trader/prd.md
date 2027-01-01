# Trader PRD

## Problem

Picking a trading strategy by a backtest alone overfits: a lucky run looks like an edge. The operator needs a way to find out whether any strategy has an edge at all before any real money goes near it, and to see that evidence in one place.

## Users

One: the operator, plus the agent sessions that work the trader board. There are no external users (`docs/support.md`).

## Scope

In:

- One systematic paper book across ETFs and crypto (`lab/system/`), and a paper league of event-contract accounts (`lab/events/paper.py`).
- A daily systematic paper pass and lockboxed backtest judged by the stored engine gates.
- Event-contract and stock paper accounts on the same evidence standard.
- A read-only site showing results, coverage and accounts.

Out: real-money trading (guarded off, `docs/live.md`), a public product, user accounts beyond the operator's Forgejo sign-in.

## Requirements and acceptance criteria

1. AC1: no order reaches a real-money venue while the guard is on. Check: `lab/tests/test_guard.py`, `lab/tests/test_stages_live.py`, `lab/tests/test_money.py`.
2. AC2: paper money adds up and every outbound client is on the money map. Check: `lab/tests/test_money.py`.
3. AC3: every nightly job runs by name from `lab/jobs.toml`. Check: `lab/tests/test_jobs.py`.
4. AC4: a result states its uncertainty, so the system goes to real money only past the gates in `lab/core/gates.toml`. Check: `lab/tests/` for `metrics` and `system_gates`.
5. AC5: the site needs a Forgejo sign-in on every page but `/healthz` and offers no trade control. Check: `lab/tests/test_web.py`.

## Success metrics

- The operator can answer "does anything here have an edge, and how sure are we" from the site.
- The system stores daily prices, positions and results with the gate evidence shown beside them.
- Scheduled jobs finish; Status shows the system pass and price freshness.
