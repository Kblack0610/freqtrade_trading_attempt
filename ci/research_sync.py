#!/usr/bin/env python3
"""Carry the nightly research loop's changes to the agent board.

Runs on the fleet machine after the nightly analysis (the agentctl runner `trader-research-sync`), from this repo's
origin/master, never from a checkout. It reads the events lab/crypto/loop.py wrote that are not yet reported, through
the deployed image (`kubectl exec deploy/trader-web -- python -m lab.crypto.loop pending`, the site's read-only role), then:

- climate changes (a strategy or mixture entering or leaving a market climate's passing set): acked with one log line
  and no board row. /book shows the sets, and their follow-up is the promote gates below and the shadow accounts; a
  nightly "read /book and pick follow-ups" row had no done line, so dispatch skipped it every night (tr-491);
- a promotion that enters or leaves: a board row (`notes ptask trader --agent add`). Forward testing is
  lab/crypto/shadow.py's shadow accounts, database rows with no pod; a pod is a person's pick through ci/cohort_roster.py, so this sync opens no roster PR;
- a monthly retune fit entering or leaving qualification: a review row with its parameter artifact. Parameters
  are never saved to a strategy or applied to a bot by this sync;
- betting: one row per night for the event-contract variants that entered or left the markets readiness gate's
  ready set (the paper league follows that set), and one for the paper accounts whose forward check drifted from
  their backtest or came back in line. Paper money only; a live stage stays a person's pick.

Each event is acked (`python -m lab.crypto.loop ack`, in deploy/freqtrade-watcher: the site's role cannot write) once its
row is filed, so a failed night retries the rest.

Env: KUBE_CONTEXT (default home-k3s), DRY_RUN=1 to print only.
"""
import json
import os
import subprocess
import sys

AVENUES = "https://trader.kblab.me/avenues"
BOOK = "https://trader.kblab.me/book"
MOST_DETAILS = 40  # a board row past this many detail lines points at /book instead


BETTING = {
    "bet-ready": ("betting gate {day}: {enters} enter and {leaves} leave the markets readiness gate's ready set; "
                  "the paper league follows it", "https://trader.kblab.me/markets/book"),
    "bet-drift": ("paper drift {day}: {enters} paper accounts drifted from their backtest and {leaves} came back in "
                  "line; say whether the fill model or the variant is wrong", "https://trader.kblab.me/markets/book"),
}


def bet_label(e: dict) -> str:
    who = f"{e['name']}/{e['variant'][:8]} on {e['exchange']}" + (f" ({e['cell']})" if e["cell"] else "")
    nums = "" if e["lo"] is None else (f", low end {e['lo']:+.2%} per trade" if e["signal"] == "bet-ready"
                                       else f", gap low end {e['lo']:+.2%}")
    return f"{e['change']}: {who}{nums}" + (f": {e['action']}" if e["signal"] == "bet-drift" and e["action"] else "")


def bet_row(signal: str, events: list[dict]) -> tuple[str, list[str]]:
    head, page = BETTING[signal]
    enters = sum(e["change"] == "enters" for e in events)
    text = "check(trader): " + head.format(day=min(e["at"] for e in events)[:10], enters=enters,
                                           leaves=len(events) - enters) + " #size/s"
    details = [bet_label(e) for e in events[:MOST_DETAILS]]
    if len(events) > MOST_DETAILS:
        details.append(f"and {len(events) - MOST_DETAILS} more: {page}")
    details += [page, f"markets trial register at {events[-1]['trials']}; avenues: {AVENUES}"]
    return text, details


READER = ("deploy/trader-web", "web")  # the site: DATABASE_URL is the read-only role
WRITER = ("deploy/freqtrade-watcher", "watcher")  # DATABASE_URL is the writer role; ack is an UPDATE


def kubectl_research(*args: str) -> str:
    target, container = WRITER if args[:1] == ("ack",) else READER
    cmd = ["kubectl", "--context", os.environ.get("KUBE_CONTEXT", "home-k3s"), "-n", "freqtrade", "exec",
           target, "-c", container, "--", "python", "-m", "lab.crypto.loop", *args]
    run = subprocess.run(cmd, capture_output=True, text=True)
    if run.returncode:
        sys.stderr.write(run.stderr)  # the whole error for the runner's log; the exit line is its outcome
        why = (run.stderr.strip().splitlines() or ["no stderr"])[-1]
        raise SystemExit(f"lab.crypto.loop {args[0]} on {target} exited {run.returncode}: {why}")
    return run.stdout


def board(text: str, details: list[str]) -> None:
    cmd = ["notes", "ptask", "trader", "--agent", "add", text] + [a for d in details for a in ("--detail", d)]
    code = subprocess.run(cmd).returncode
    # 3: the same open row is already there. 4: the line went to the outbox, where inbox-triage files it;
    # a caller reads 4 as filed (dotfiles QUEUE.md, "Board contract").
    if code not in (0, 3, 4):
        raise SystemExit(f"notes ptask add exited {code}")


def main() -> int:
    dry = os.environ.get("DRY_RUN") == "1"
    events = json.loads(kubectl_research("pending"))
    if not events:
        print("research sync: nothing new")
        return 0
    done: list[int] = []
    climate = [e for e in events if e["signal"] == "climate"]
    if climate:
        enters = sum(e["change"] == "enters" for e in climate)
        print(f"climate: {enters} enter and {len(climate) - enters} leave a passing set, no board row: {BOOK}")
        if not dry:
            done += [e["id"] for e in climate]
    for e in (e for e in events if e["signal"] == "promote"):
        if e["change"] == "enters":
            text = (f"check(trader): {e['name']} on {e['exchange']} cleared the promote gates; its shadow account "
                    "forward-tests it on /accounts, and a pod is a person's pick (ci/cohort_roster.py) #size/s")
            details = ["https://trader.kblab.me/accounts", f"roster row if picked: {e['action']}"]
        else:
            text = (f"check(trader): {e['name']} on {e['exchange']} no longer clears the promote gates; retire "
                    "its bot if a person rostered one #size/s")
            details = ["https://trader.kblab.me/suggestions"]
        details.append(f"avenues: {AVENUES}")
        print(text, *details, sep="\n  ")
        if not dry:
            board(text, details)
            done.append(e["id"])
    for e in (e for e in events if e["signal"] == "retune"):
        state = "review monthly retune" if e["change"] == "enters" else "monthly retune fit superseded or no longer qualifies"
        text = f"check(trader): {state} for {e['name']} on {e['exchange']} (fit {e['variant'][:12]}) #size/s"
        details = [e["action"], "Research only: review the fit before applying parameters; bots keep their current settings."]
        details.append(f"avenues: {AVENUES}")
        print(text, *details, sep="\n  ")
        if not dry:
            board(text, details)
            done.append(e["id"])
    for signal in BETTING:
        bets = [e for e in events if e["signal"] == signal]
        if bets:
            text, details = bet_row(signal, bets)
            print(text, *details, sep="\n  ")
            if not dry:
                board(text, details)
                done += [e["id"] for e in bets]
    if done:
        print(kubectl_research("ack", *map(str, done)).strip())
    return 0


if __name__ == "__main__":
    sys.exit(main())
