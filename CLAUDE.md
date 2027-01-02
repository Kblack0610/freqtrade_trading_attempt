# trader: traps for a session

Repo rules live in [docs/standards.md](docs/standards.md); the layout and commands in [README.md](README.md). This file holds only the traps sessions keep hitting. Each line has its why.

## Landing and deploy

- Land with `agent-land <N>`: it waits for the Forgejo checks, then merges. `gh` does not reach git.kblab.me, and merging by hand landed PRs unchecked before (#17, #35).
- A master merge goes live on its own: the `bump-home-config` CI job opens the home-config digest PR after the image build and merges it once that PR's checks pass, about 2 min later. Do not bump by hand, queue a bump item, or write "not live until the bump" as Next. Check the live digest first: `kubectl --context home-k3s get deploy trader-web -n freqtrade`. Each merge's run finishes and bumps if it is newer than the pin, also in a run of merges. No bump PR after a green build means `DEPLOY_TOKEN` is unset, or a newer build is pinned or has its PR open.
- There is no hold on the bump (`ci/bump_home_config.py` has no skip switch).
- This repo and its deploy (home-config `apps/freqtrade/`) land on Forgejo (git.kblab.me, `origin`); `github` is a downstream copy: never push or open PRs there.

## Tests

- `test_kit_files_match_the_lock` fails in a fresh worktree or any `-v "$PWD:/repo"` run: `web/static/kit/` is gitignored and only the image build fetches it. Run `python ~/.dotfiles/.local/src/web-kit/fetch-kit.py web/kit.lock web/static/kit` once (needs a dotfiles checkout; in a container run, deselect that test); do not edit `kit.lock` or the test. At least 9 sessions re-diagnosed it.
- DB tests run only against a disposable Postgres: `lab/tests/conftest.py` truncates the schema.

## Cluster

- Never run Python or an analysis query inside a pod with `kubectl exec`: it shares the container memory limit (trader-web 512Mi OOM-killed by tr-213; league-52 by ar-4293). Read pod memory from Prometheus `container_memory_rss`; read data by port-forwarding `svc/trader-postgres` in namespace `freqtrade` (the host the Secret URL names since 2026-12-18, not `databases/svc/postgres`) with the `web-database-url` key of Secret `freqtrade/trader-db` (read-only role), started with run_in_background and stopped by its PID, never `pkill -f`.
- `OOMKilled` is not always the pod's own limit: check `kubectl get events -A | grep SystemOOM` first.
- Delete a Job by `job/<name>`, never by selector (a selector delete removed every completed Job in the namespace).

## Reading runs and dispatching

- A phase that reads a run or another phase carries `after` at queue time; an `at:` time starts it early.
- A "check after the next nightly" line gets done only if a queue item owns it: queue it before wind-down with `--tags at:<time>`.
- A dispatched item may already be landed or not yet runnable: check `git log origin/master`, the live digest and the latest job log first, then close it cancelled or move it to waiting.
- Do not post an ask for work that can run paper-only; release the hold and keep going.

## Money

- Money moves only past [the real-money bar](docs/pipeline.md#the-real-money-bar) and a human lifting `GUARD_LIFTED` by PR (`docs/live.md`); `lab/money/guard.py` refuses every live order until then. A hub or routing line names, per leg, API or person-only (Fidelity has no money-moving API).
