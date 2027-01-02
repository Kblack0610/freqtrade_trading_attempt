# The trader image: a plain Python base plus this repo, so the jobs, the watcher and the site all run one artifact.
# home-config pins it by digest. The base is pinned by version and digest, so a re-pushed tag cannot change the
# runtime behind an image build.
ARG PYTHON_IMAGE=python:3.14.11-slim@sha256:6d1ef73b35eb9aa9e2e268517bc82e2e8ec7a74dbac397b46c70b020331084d0
FROM ${PYTHON_IMAGE}

# Every workload in home-config runs as user id 1000 (runAsUser, fsGroup), and the volumes are owned by it.
RUN groupadd --gid 1000 trader && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin trader

# lab/requirements.lock pins every package, transitive ones too, by hash (ci/lock_requirements.sh writes it).
# --no-deps installs exactly that set; pip check fails the build when the set is not self-consistent.
COPY lab/requirements.lock /tmp/lab-requirements.lock
RUN pip install --no-cache-dir --require-hashes --no-deps -r /tmp/lab-requirements.lock && pip check && rm /tmp/lab-requirements.lock

COPY --chown=trader:trader . /repo
WORKDIR /repo
USER 1000:1000
# lab and web are packages imported from the repo root (`from lab import metrics`, `uvicorn web.app:app`).
# A job run as `python /repo/lab/<job>.py` also has lab/ first on sys.path, so no lab module shares a name
# with an installed one; lab/tests/test_layout.py checks that.
ENV PYTHONPATH=/repo
# The site's shell and shared parts (tokens, fonts, <kb-shell>, ui.css, kb-ui.js) are the pinned web-kit: the dotfiles fetch-kit.py, itself pinned by
# commit and sha256 below, downloads it and checks every file against web/kit.lock, so a bad checksum fails the build. Needs no pip package.
# After a kit bump run `kit-lock bump web/kit.lock`, which rewrites this ADD line too.
# Both fetches read Forgejo's mirror of dotfiles: inside the runners' BuildKit, raw.githubusercontent.com
# served a different wrong body on each of runs 5 and 7. A bumped commit must have reached the mirror first.
ADD --chown=trader:trader --chmod=644 --checksum=sha256:37527446e053ddcaf0c00abc9fdf163db3b63f3be824e5c030c2b27b3ddb4e0d https://git.kblab.me/kblack0610/.dotfiles/raw/commit/ee216bc52e8e26b08396c42bb813b06f98bb8c06/.local/src/web-kit/fetch-kit.py /tmp/fetch-kit.py
RUN python /tmp/fetch-kit.py web/kit.lock web/static/kit --url 'https://git.kblab.me/kblack0610/.dotfiles/raw/commit/{commit}/{path}/{name}'
# No entrypoint: every workload in home-config sets its own command.
# Healthy when the site (web/app.py, :8000) answers. Docker and compose read this; k8s ignores it and uses the
# probes in home-config. A job has no port, so it shows unhealthy under docker until it exits.
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 CMD ["python", "/repo/lab/healthcheck.py"]
# The commit this image was built from, stored on every backtest chunk and walk-forward fold as their revision
# (CI passes it; the registry tags the image sha-<first 7>). Last, so a new commit does not bust the layers above.
ARG REVISION=dev
ENV TRADER_REVISION=${REVISION}
