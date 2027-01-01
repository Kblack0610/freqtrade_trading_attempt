# Operating rules

Written before any real money, so no rule gets made up on a bad day. They bind the human who runs the system as much as the code. Nothing trades money today (`docs/live.md`), and these rules hold for the paper league too, so the habits exist before the stakes do.

The reason is plain: the operator is the likeliest failure of an automated system. People drop an algorithm after one visible mistake, close winners early, buy what is in the news, and look more often the more it hurts.

## What the operator may do

Three actions, nothing else:

- **Pause.** Stop an account's entries (README, Watcher, the drill on a paper account). Open positions stay managed.
- **Size down.** Lower the stake or the open-position cap. Raising either is a stage change, which goes through `[[book.stages]]` and a PR.
- **Kill switch.** Stop every money account's entries: the bankroll stop, which `lab/money/watcher.py` holds until a human runs `--bankroll-clear`. Open positions are not exited by it.

## What the operator never does

- **No manual trade.** No forced entry, no forced exit, no order placed or closed by hand in the exchange UI, and no position added to. A system that is wrong is paused, not overruled.
- **No parameter edit outside a PR.** The rules, instruments, weights and caps (`lab/system/*.toml`, `lab/core/gates.toml`) change through a reviewed PR, and a changed rule set registers as a new trial.
- **No edit during a drawdown.** A bad week is not evidence. Retiring a strategy needs the stated decay test (the "not decayed" gate of `lab/system/gates.py`).
- **No promotion off the news.** A strategy goes to money through the trial register and the applicable readiness gates only. A coin in the headlines or a hot week is not a reason.
- **News makes calls, never trades.** An event rule (`lab/inputs/call_rules.py`) may turn a feed item into a scored paper call; it never places an order and never promotes a strategy.

## Cadence

- Read P&L once a week, on a fixed day. The daily loss watcher acts on its own and is not a prompt to decide anything.
- Judge a decision by whether these rules were followed over a full sample, not by last week's result.
- Record every override, including a kill switch pull, and every trade idea of your own as a call before it plays out: `python -m lab.inputs.calls add` with the thesis as the reason (README, Calls). The server stamps it and the row cannot be edited, so the record is the one `lab.inputs.calls score` scores. An override with no call did not happen under the rules.

## What the code enforces

`lab/stages/live.py` is the one way to a real-money order, and it refuses every one (`GUARD_LIFTED` in `lab/money/guard.py`). What still holds once a human lifts the guard is listed in [live.md](live.md#what-the-guard-checks).

| Rule | Enforcement | Test |
|---|---|---|
| No order while the guard is on | `place()` raises before it reads the client or the database | `test_the_shipped_guard_refuses_whatever_else_holds` |
| Size stays in the stage | A stake or position count past the stage is refused | `lab/tests/test_guard.py` |
| Kill switch holds | A stopped bankroll refuses every order until a human clears it | `lab/tests/test_stages_live.py`, `lab/tests/test_watcher.py` |
| The system places nothing | Every outbound client is on the money map, and the engine has no order client there | `test_every_outbound_client_is_on_the_money_map` |

## What the code cannot enforce

- **A trade placed in the exchange UI.** The exchange allows it, and the code cannot tell. The reconciliation in `docs/live.md` would catch it as a mismatch, and an unexplained mismatch demotes the strategy to Stage 0.
