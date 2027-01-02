# Deploy trader

This runbook describes the repo's delivery path to home-k3s. The cluster's manifests are owned by home-config at `apps/freqtrade/`; consult that checkout for current commands, schedules, probes, secret sources and storage before operating the target.

## Build and promotion

[image.yml](../../.forgejo/workflows/image.yml) runs on Forgejo runners on PRs and master pushes. Its checks cover secrets, typecheck, lint, migrations and unit/database tests. Only master pushes publish to `git.kblab.me/kblack0610/trader`, tagged by commit (`sha-<7>`). A later merge never cancels an earlier push run. Its published digest is the deployment input.

After publish, [ci/bump_home_config.py](../../ci/bump_home_config.py) updates the `trader` image entry (name and digest) in home-config's `apps/freqtrade/kustomization.yaml`. It opens a Forgejo PR, closes superseded bump PRs and squash-merges its own bump once home-config's required PR checks pass (retried up to 15 min, then left to Forgejo auto-merge; see the README CI section). Flux reconciles that merge to home-k3s. The bump deploys any build newer than the pinned commit, even when master has moved on, and skips one older than the pin or than an open bump PR; a missing `DEPLOY_TOKEN` warns and skips promotion, and a failed merge leaves a PR for review. [README CI](../../README.md#ci) owns the token setup and exact workflow commands.

Merging this repo can therefore trigger deployment through that integration. Building an image locally or opening a PR does not promote it. Changes to schedules or workload resources belong in home-config rather than this repo.

## Configuration and verification

Runtime jobs receive `DATABASE_URL`. The web server additionally requires Forgejo OAuth and session configuration, listed by name in [the site reference](../../README.md#the-site). Keep values in the deployment's secret source. Local builds and tests are in [Run locally](../../README.md#run-locally).

Before promotion, confirm the image checks passed and the intended digest matches the build. After the home-config merge, verify Flux reconciliation, workload readiness and running image digests against that target's manifests. Check `/healthz` on the web service and job completion. Docker's [health check](../../lab/healthcheck.py) only tests HTTP reachability; it does not establish database readiness or fresh data. Check the site's data freshness and the exporter/watch signals in [Metrics](../../README.md#metrics).

## Recovery and rollback

For an image rollback, use a reviewed home-config PR restoring the previously verified `trader` digest in `apps/freqtrade/kustomization.yaml`, then verify Flux and workload health again. Keep the `# sha-<7>` comment true to the restored digest: the bump orders builds by it. A later master build, or one still running, can supersede that digest through the automatic bump, so coordinate subsequent merges with recovery. This is an operator action; this documentation change performs no rollback.

An image rollback does not undo SQL migrations or restore Postgres. Review migration compatibility before selecting an older image. The `trader-postgres` backup (`trader-postgres-backup`, a daily `pg_dump` to the NAS) is described in [the database](../../README.md#the-database) and [live backups and recovery](../live.md). Use home-config's storage and backup runbooks for the actual target.

The tables migration `098` dropped and the retired lab volume are in MinIO, bucket `trader-markets`: `archive/trader-tables/2027-01-02/` (a `pg_dump -Fc` with its row counts, read back with `pg_restore`) and `archive/freqtrade-lab/2027-01-02/` (one tar per venue with its `SHA256SUMS`). Both were restored once and matched their source before anything was deleted.

## Troubleshooting

| Symptom | Check and action |
|---|---|
| Image built, deployment unchanged | Check `bump-home-config` for a newer build already pinned or open, a missing token, a pin whose `# sha-<7>` comment names no master commit, or failed Forgejo merge; inspect the home-config digest and Flux reconciliation. |
| Static checks fail locally | Install uv, then run the matching `package.json` command from the repo root: it syncs `.venv-checks` from `lab/requirements-dev.lock` itself. A hash mismatch there means the lock is stale: run `ci/lock_requirements.sh`. |
| Image build fails at `pip install` (hash mismatch or missing package) or `pip check` | `lab/requirements.lock` no longer matches `lab/requirements.txt` or the Python base: run `ci/lock_requirements.sh` and commit the lock. |
| Database tests skip or fail | Use disposable Postgres and set `DATABASE_URL`; apply migrations before running tests. Never point the suite at the deployed database. |
| Pod ready, results stale | Inspect the `system` and recorder jobs' completion and the data freshness views; HTTP health alone does not cover the research pipeline. |

The [README troubleshooting table](../../README.md#troubleshooting) owns the failures of single jobs and pages.
