#!/usr/bin/env python3
"""Candle snapshot: the backfill PVC's candles as a read-only copy in the object store, so lab pods on any node
read the same candles without mounting the PVC (which pins them to its node).

publish (on the PVC's node, after a backfill): uploads each candle file under LAB_RESULTS/data whose content is not
stored yet, by its sha256 (<root>/blobs/<sha>), then a manifest of {"<exchange>/<file>": sha}
(<root>/manifests/<digest>.json, digest the sha256 of that manifest) and <root>/latest naming it. A file that did not
change is not uploaded again, and a reader always sees one whole manifest. It keeps the newest SNAPSHOT_KEEP
manifests and deletes the blobs none of them names.

publish hashes and uploads each file from one open of it. The hourly backfill replaces a file by renaming a new one over
it (atomic_feather) while the 00:45 publish runs, and an open handle keeps reading the version it opened, so a blob
always holds the bytes its name hashes. Hashing every file first and opening it again to upload stored a rewritten
file under its old sha, and every fetch of that manifest failed (2026-12-15, ar-9696). The upload is hashed too: a
writer that changes a file in place fails the publish and leaves <root>/latest on the last good manifest, and an upload
that fails partway deletes its blob, since closing an S3 stream stores what was written. Each file is one whole
version, but files are read one after another, so a manifest can hold some series from before an overlapping backfill
and some from after it.

fetch [exchange ...] (in each lab pod, before its job): downloads the latest manifest's files for those exchanges
(all, with none named) into LAB_RESULTS/data and prints the manifest digest. A named exchange gets only the series of
its whitelist and informative pairs (backfill.read_pairs): the listings' universe stays on the PVC. Its finished
daily closes are copied to pair_closes for lab/system/survivorship.py.

Every fetch read and download retries a transient object-store error (a 503, a throttle, a dropped connection,
a blob whose sha256 does not match: transient()) after each of RETRY_WAITS_S, jittered so shards that failed together
do not retry together, past the SDK's own 3 quick attempts. publish does not retry: its next run is the retry. A CI pod preempts a walk-forward shard on the CI hosts, and
each replacement pod fetches the whole snapshot again, so a short MinIO blip failed every index at once on
2026-12-09 (tr-632). A missing key or a denied read is no blip and raises at once.

The cache keys are unchanged: walk-forward and analysis still digest the candles they read (analyze.candle_digests),
and the copy is byte for byte, so a fold run from the snapshot keys the same as one run on the PVC.
"""

import datetime as dt
import hashlib
import json
import os
import random
import re
import sys
import time
from pathlib import Path
from typing import BinaryIO

from freqtrade.misc import pair_to_filename
from pyarrow import fs as pafs

from lab.core.consts import RESULTS
from lab.core.util import s3_from_env

ROOT = os.environ.get("SNAPSHOT_ROOT", "trader-markets/candles")  # bucket/prefix
KEEP = int(os.environ.get("SNAPSHOT_KEEP", "2"))  # the one a running job may still read, and the new one
CHUNK = 8 << 20
RETRY_WAITS_S = (5, 10, 20, 40, 60)  # about 2 min 15 s in all, then the error stands
# AWS SDK error names pyarrow puts in an OSError's message, and any 5xx it reports by status alone
TRANSIENT = re.compile(r"AWS Error (SERVICE_UNAVAILABLE|SLOW_DOWN|THROTTLING|REQUEST_TIMEOUT|NETWORK_CONNECTION"
                       r"|INTERNAL_FAILURE)|HTTP status (5\d\d|429)")


def _sha256(f: BinaryIO) -> str:
    h = hashlib.sha256()
    while b := f.read(CHUNK):
        h.update(b)
    return h.hexdigest()


def sha256_file(path: Path) -> str:
    with path.open("rb") as f:
        return _sha256(f)


def candle_files(data: Path) -> list[Path]:
    return [p for p in sorted(data.glob("*/*.feather")) if p.is_file()]


def local_manifest(data: Path) -> dict[str, str]:
    """{"<exchange>/<file>": sha256} for every candle file under data."""
    return {f"{p.parent.name}/{p.name}": sha256_file(p) for p in candle_files(data)}


def digest(manifest: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()


def transient(e: OSError) -> bool:
    if isinstance(e, FileNotFoundError):
        return False
    return isinstance(e, (ConnectionError, TimeoutError)) or bool(TRANSIENT.search(str(e)))


def retrying(what: str, call, sleep=time.sleep):
    """call(), again after each RETRY_WAITS_S wait (times 0.5 to 1.5) while it raises a transient object-store error."""
    for n, wait in enumerate((*RETRY_WAITS_S, None), 1):
        try:
            return call()
        except OSError as e:
            if wait is None or not transient(e):
                raise
            wait = round(wait * random.uniform(0.5, 1.5), 1)
            print(f"snapshot: {what}: retry {n}/{len(RETRY_WAITS_S)} in {wait}s: {e}", file=sys.stderr, flush=True)
            sleep(wait)


def _names(fs: pafs.FileSystem, base: str) -> list[pafs.FileInfo]:
    return [i for i in fs.get_file_info(pafs.FileSelector(base, allow_not_found=True))
            if i.type == pafs.FileType.File]


def _write(fs: pafs.FileSystem, path: str, data: bytes) -> None:
    with fs.open_output_stream(path) as out:
        out.write(data)


def _read(fs: pafs.FileSystem, path: str, sleep=time.sleep) -> bytes:
    def read():
        with fs.open_input_stream(path) as f:
            return f.read()
    return retrying(path, read, sleep)


def _download(fs: pafs.FileSystem, path: str, part: Path, sha: str, sleep=time.sleep) -> None:
    """Copies path to part, whole, and checks it against sha: a retry after a blip mid-file starts the file over."""
    def copy():
        with fs.open_input_stream(path) as src, part.open("wb") as out:
            while b := src.read(CHUNK):
                out.write(b)
        if sha256_file(part) != sha:
            raise ConnectionError(f"{path}: the copy's sha256 does not match, a short read")
    retrying(path, copy, sleep)


def _upload(fs: pafs.FileSystem, src: BinaryIO, path: str, sha: str) -> None:
    """Copies src from its start to path and checks the bytes sent hash to sha, deleting the blob when they do not."""
    src.seek(0)
    h = hashlib.sha256()
    try:
        with fs.open_output_stream(path) as out:
            while b := src.read(CHUNK):
                h.update(b)
                out.write(b)
    except BaseException:
        try:
            fs.delete_file(path)
        except OSError:
            pass  # never stored; the upload's own error is the one to raise
        raise
    if h.hexdigest() != sha:
        fs.delete_file(path)
        raise RuntimeError(f"snapshot: {src.name} changed while it was uploaded, so something writes it in place; "
                           "not publishing")


def publish(fs: pafs.FileSystem, root: str = ROOT, data: Path | None = None, keep: int = KEEP) -> dict:
    data = data or RESULTS / "data"
    files = candle_files(data)
    if not files:
        raise SystemExit(f"snapshot: no candle files under {data}; is the PVC mounted? Not publishing.")
    if fs.type_name == "local":  # an object store has no directories to make
        for sub in ("blobs", "manifests"):
            fs.create_dir(f"{root}/{sub}", recursive=True)
    stored = {i.base_name for i in _names(fs, f"{root}/blobs")}
    manifest: dict[str, str] = {}
    uploaded = size = 0
    for p in files:
        with p.open("rb") as src:  # one open for the hash and the upload: see the module doc
            sha = _sha256(src)
            size += os.fstat(src.fileno()).st_size
            if sha not in stored:
                _upload(fs, src, f"{root}/blobs/{sha}", sha)
                stored.add(sha)
                uploaded += 1
        manifest[f"{p.parent.name}/{p.name}"] = sha
    d = digest(manifest)
    _write(fs, f"{root}/manifests/{d}.json", json.dumps(
        {"files": manifest, "published_at": dt.datetime.now(dt.timezone.utc).isoformat()}, sort_keys=True).encode())
    _write(fs, f"{root}/latest", d.encode())
    # newest first by publish time, the one just written always kept
    kept = sorted(_names(fs, f"{root}/manifests"), key=lambda i: (i.base_name != f"{d}.json", -(i.mtime_ns or 0)))[:keep]
    for i in _names(fs, f"{root}/manifests"):
        if i.path not in {k.path for k in kept}:
            fs.delete_file(i.path)
    live = {sha for i in kept for sha in json.loads(_read(fs, i.path))["files"].values()}
    gone = [i for i in _names(fs, f"{root}/blobs") if i.base_name not in live]
    for i in gone:
        fs.delete_file(i.path)
    return {"digest": d, "files": len(manifest), "uploaded": uploaded, "deleted": len(gone), "bytes": size}


def wanted(name: str, exchanges: list[str], stems: dict[str, set[str]]) -> bool:
    """Whether a manifest file "<exchange>/<PAIR_FILE>-<tf>.feather" is fetched: its exchange is named (or none is), and
    when `stems` names that exchange, its PAIR_FILE is one of them."""
    ex, file = name.split("/", 1)
    if exchanges and ex not in exchanges:
        return False
    return ex not in stems or file.rsplit("-", 1)[0] in stems[ex]


def fetch(fs: pafs.FileSystem, exchanges: list[str], root: str = ROOT, data: Path | None = None,
          pairs: dict[str, set[str]] | None = None, sleep=time.sleep) -> dict:
    data = data or RESULTS / "data"
    d = _read(fs, f"{root}/latest", sleep).decode().strip()
    files = json.loads(_read(fs, f"{root}/manifests/{d}.json", sleep))["files"]
    stems = {ex: {pair_to_filename(p) for p in ps} for ex, ps in (pairs or {}).items()}
    want = {n: sha for n, sha in files.items() if wanted(n, exchanges, stems)}
    for name, sha in want.items():
        dest = data / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists() and sha256_file(dest) == sha:
            continue
        part = dest.with_name(dest.name + ".part")
        _download(fs, f"{root}/blobs/{sha}", part, sha, sleep)
        part.replace(dest)
    return {"digest": d, "files": len(want)}


def main(argv: list[str] | None = None, fs: pafs.FileSystem | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] not in ("publish", "fetch"):
        print("usage: snapshot.py publish | fetch [exchange ...]", file=sys.stderr)
        return 2
    fs = fs or s3_from_env()
    if argv[0] == "publish":
        out = publish(fs)
    else:
        from lab.crypto import backfill
        out = fetch(fs, argv[1:], pairs={ex: backfill.read_pairs(ex) for ex in argv[1:]})
    print(f"snapshot: {argv[0]}: {json.dumps(out)}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
