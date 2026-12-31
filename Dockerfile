# The trader image: the pinned Freqtrade release plus this repo, so the bots, the jobs
# and the site all run one artifact. home-config pins it by digest.
# The base is pinned by digest, so a re-pushed tag cannot change what a cached backtest ran on (lab/crypto/reproduce.py).
ARG FREQTRADE_IMAGE=freqtradeorg/freqtrade:2026.10@sha256:0cc4b6dc9b16e0516d27efae1765e925da7d6aea5c8f3c3825930ffe3098d7c7
FROM ${FREQTRADE_IMAGE}

# lab/requirements.lock pins every package added on top of the base, transitive ones too, by hash
# (ci/lock_requirements.sh writes it). --no-deps installs exactly that set; pip check fails the build when the
# set no longer fits the base, which means the lock needs a re-run.
COPY lab/requirements.lock /tmp/lab-requirements.lock
RUN pip install --user --no-cache-dir --require-hashes --no-deps -r /tmp/lab-requirements.lock && pip check

COPY --chown=ftuser:ftuser . /repo
WORKDIR /repo
# lab and web are packages imported from the repo root (`from lab import forecasts`, `uvicorn web.app:app`).
# A job run as `python /repo/lab/<job>.py` also has lab/ first on sys.path, so no lab module shares a name
# with an installed one; lab/tests/test_families.py checks that.
ENV PYTHONPATH=/repo
# Every userdir subfolder, from freqtrade's own list. freqtrade creates missing ones itself, but its
# check-then-create races when several freqtrade processes start at once (lab/crypto/backfill.py runs one
# per exchange, the analysis one per worker) and the loser exits with FileExistsError.
# lab/tests/test_backfill.py checks the image has them all. It also copies freqtrade's sample strategy in, which
# the analysis would then scan as one of ours, so that file goes (the zoo and its samples retired in tr-575).
RUN freqtrade create-userdir --userdir user_data && rm user_data/strategies/sample_strategy.py
# The site's shell and shared parts (tokens, fonts, <kb-shell>, ui.css, kb-ui.js) are the pinned web-kit: the dotfiles fetch-kit.py, itself pinned by
# commit and sha256 below, downloads it and checks every file against web/kit.lock, so a bad checksum fails the build. Needs no pip package.
# After a kit bump run `kit-lock bump web/kit.lock`, which rewrites this ADD line too.
# Both fetches read Forgejo's mirror of dotfiles: inside the runners' BuildKit, raw.githubusercontent.com
# served a different wrong body on each of runs 5 and 7. A bumped commit must have reached the mirror first.
ADD --chown=ftuser:ftuser --chmod=644 --checksum=sha256:37527446e053ddcaf0c00abc9fdf163db3b63f3be824e5c030c2b27b3ddb4e0d https://git.kblab.me/kblack0610/.dotfiles/raw/commit/ee216bc52e8e26b08396c42bb813b06f98bb8c06/.local/src/web-kit/fetch-kit.py /tmp/fetch-kit.py
RUN python /tmp/fetch-kit.py web/kit.lock web/static/kit --url 'https://git.kblab.me/kblack0610/.dotfiles/raw/commit/{commit}/{path}/{name}'
# The entrypoint stays freqtrade's: every workload in home-config sets its own command.
# Healthy when the bot API (lab/crypto/bot.py, :8080) or the site (web/app.py, :8000) answers. Docker
# and compose read this; k8s ignores it and uses the probes in home-config. A one-shot job has
# neither port, so it shows unhealthy under docker until it exits.
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 CMD ["python", "/repo/lab/healthcheck.py"]
# The commit this image was built from, stored on every backtest chunk and walk-forward fold as their revision
# (CI passes it; the registry tags the image sha-<first 7>). Last, so a new commit does not bust the layers above.
ARG REVISION=dev
ENV TRADER_REVISION=${REVISION}
