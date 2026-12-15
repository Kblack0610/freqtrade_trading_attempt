import pyarrow as pa
import pytest
from pyarrow import fs as pafs

from lab.crypto import snapshot


@pytest.fixture
def store(tmp_path):
    (tmp_path / "bucket").mkdir()
    return pafs.LocalFileSystem(), str(tmp_path / "bucket" / "candles")


def candles(data, files):
    for name, body in files.items():
        (data / name).parent.mkdir(parents=True, exist_ok=True)
        (data / name).write_bytes(body)


def test_publish_then_fetch_copies_the_candles_byte_for_byte(store, tmp_path):
    fs, root = store
    src, dst = tmp_path / "pvc", tmp_path / "pod"
    candles(src, {"okx/BTC_USDT-5m.feather": b"a" * 100, "okx/ETH_USDT-5m.feather": b"b", "kucoin/BTC_USDT-1m.feather": b"c"})
    out = snapshot.publish(fs, root, src)
    assert out["files"] == 3 and out["uploaded"] == 3
    got = snapshot.fetch(fs, ["okx"], root, dst)
    assert got["digest"] == out["digest"] and got["files"] == 2
    assert snapshot.local_manifest(dst) == {k: v for k, v in snapshot.local_manifest(src).items() if k.startswith("okx/")}
    assert not list(dst.rglob("*.part"))


def test_a_publish_uploads_only_changed_files_and_drops_blobs_no_kept_manifest_names(store, tmp_path):
    fs, root = store
    src = tmp_path / "pvc"
    candles(src, {"okx/A-5m.feather": b"1", "okx/B-5m.feather": b"2"})
    snapshot.publish(fs, root, src, keep=2)
    candles(src, {"okx/A-5m.feather": b"1+"})
    assert snapshot.publish(fs, root, src, keep=2)["uploaded"] == 1
    candles(src, {"okx/A-5m.feather": b"1++"})
    third = snapshot.publish(fs, root, src, keep=2)
    assert third["deleted"] == 1, "the first A is in neither kept manifest"
    assert len(snapshot._names(fs, f"{root}/manifests")) == 2
    dst = tmp_path / "pod"
    snapshot.fetch(fs, [], root, dst)
    assert (dst / "okx/A-5m.feather").read_bytes() == b"1++"


def test_an_empty_data_dir_publishes_nothing(store, tmp_path):
    fs, root = store
    with pytest.raises(SystemExit):
        snapshot.publish(fs, root, tmp_path / "missing")


class Blinking:
    """A store whose first `fails` reads of a blob raise what pyarrow's S3FileSystem raises on a MinIO 503."""

    def __init__(self, fs, fails, error="AWS Error SERVICE_UNAVAILABLE during GetObject operation: Service Unavailable",
                 on="/blobs/"):
        self.fs, self.fails, self.error, self.on, self.reads = fs, fails, error, on, 0

    def open_input_stream(self, path):
        if self.on in path:
            self.reads += 1
            if self.reads <= self.fails:
                raise OSError(f"When reading information for key '{path}' in bucket 'trader-markets': {self.error}")
        return self.fs.open_input_stream(path)

    def __getattr__(self, name):
        return getattr(self.fs, name)


def test_a_minio_service_unavailable_on_get_object_is_retried_and_the_fetch_completes(store, tmp_path):
    fs, root = store
    src, dst = tmp_path / "pvc", tmp_path / "pod"
    candles(src, {"okx/BTC_USDT-5m.feather": b"a" * 100, "okx/ETH_USDT-5m.feather": b"b"})
    out = snapshot.publish(fs, root, src)
    waits = []
    blinking = Blinking(fs, fails=2)
    got = snapshot.fetch(blinking, ["okx"], root, dst, sleep=waits.append)
    assert got == {"digest": out["digest"], "files": 2}
    assert len(waits) == 2 and all(0.5 * w <= g <= 1.5 * w for g, w in zip(waits, snapshot.RETRY_WAITS_S))
    assert snapshot.local_manifest(dst) == snapshot.local_manifest(src)
    assert not list(dst.rglob("*.part"))


def test_a_blip_longer_than_every_wait_raises(store, tmp_path):
    fs, root = store
    src = tmp_path / "pvc"
    candles(src, {"okx/A-5m.feather": b"1"})
    snapshot.publish(fs, root, src)
    waits = []
    with pytest.raises(OSError, match="SERVICE_UNAVAILABLE"):
        snapshot.fetch(Blinking(fs, fails=99), [], root, tmp_path / "pod", sleep=waits.append)
    assert len(waits) == len(snapshot.RETRY_WAITS_S)


@pytest.mark.parametrize("error", ["AWS Error ACCESS_DENIED during GetObject operation: Access Denied",
                                   "AWS Error NO_SUCH_KEY during GetObject operation: The specified key does not exist."])
def test_an_error_no_retry_changes_raises_at_once(store, tmp_path, error):
    fs, root = store
    src = tmp_path / "pvc"
    candles(src, {"okx/A-5m.feather": b"1"})
    snapshot.publish(fs, root, src)
    waits = []
    with pytest.raises(OSError):
        snapshot.fetch(Blinking(fs, fails=1, error=error), [], root, tmp_path / "pod", sleep=waits.append)
    assert waits == []


def test_a_missing_snapshot_raises_at_once(store, tmp_path):
    fs, root = store
    waits = []
    with pytest.raises(FileNotFoundError):
        snapshot.fetch(fs, [], root, tmp_path / "pod", sleep=waits.append)
    assert waits == []


@pytest.mark.parametrize("on", ["/latest", "/manifests/"])
def test_a_blip_on_the_latest_or_manifest_read_is_retried(store, tmp_path, on):
    fs, root = store
    src = tmp_path / "pvc"
    candles(src, {"okx/A-5m.feather": b"1"})
    out = snapshot.publish(fs, root, src)
    waits = []
    assert snapshot.fetch(Blinking(fs, fails=1, on=on), [], root, tmp_path / "pod", sleep=waits.append)["digest"] == out["digest"]
    assert len(waits) == 1


def test_a_connection_reset_and_a_short_copy_are_retried(store, tmp_path):
    fs, root = store
    src, dst = tmp_path / "pvc", tmp_path / "pod"
    candles(src, {"okx/A-5m.feather": b"1" * 64})
    snapshot.publish(fs, root, src)

    class Flaky(Blinking):
        def open_input_stream(self, path):
            if "/blobs/" in path:
                self.reads += 1
                if self.reads == 1:
                    raise ConnectionResetError(104, "Connection reset by peer")
                if self.reads == 2:
                    return pa.BufferReader(b"1" * 10)
            return self.fs.open_input_stream(path)

    waits = []
    snapshot.fetch(Flaky(fs, fails=0), [], root, dst, sleep=waits.append)
    assert len(waits) == 2
    assert (dst / "okx/A-5m.feather").read_bytes() == b"1" * 64


class Writing:
    """A store that runs `on_upload` the first time a blob upload opens, as the hourly backfill rewrites candles while
    the 00:45 publish runs."""

    def __init__(self, fs, on_upload):
        self.fs, self.on_upload, self.fired = fs, on_upload, False

    def open_output_stream(self, path):
        if "/blobs/" in path and not self.fired:
            self.fired = True
            self.on_upload()
        return self.fs.open_output_stream(path)

    def __getattr__(self, name):
        return getattr(self.fs, name)


def every_blob_matches_its_name(fs, root):
    return all(snapshot._sha256(fs.open_input_stream(i.path)) == i.base_name for i in snapshot._names(fs, f"{root}/blobs"))


def test_a_file_the_backfill_replaces_mid_publish_is_stored_under_the_sha_of_the_bytes_sent(store, tmp_path):
    fs, root = store
    src, dst = tmp_path / "pvc", tmp_path / "pod"
    candles(src, {"okx/A-5m.feather": b"a1", "okx/B-5m.feather": b"b1"})

    def backfill():  # atomic_feather: a new file renamed over the old one
        for name, body in {"okx/A-5m.feather": b"a2", "okx/B-5m.feather": b"b2"}.items():
            (src / "new.tmp").write_bytes(body)
            (src / "new.tmp").replace(src / name)

    snapshot.publish(Writing(fs, backfill), root, src)
    assert every_blob_matches_its_name(fs, root)
    snapshot.fetch(fs, [], root, dst)
    assert (dst / "okx/A-5m.feather").read_bytes() == b"a1", "A was open before the rename, so its old version is sent"
    assert (dst / "okx/B-5m.feather").read_bytes() == b"b2"


def test_a_file_changed_in_place_mid_upload_fails_the_publish_and_keeps_the_last_manifest(store, tmp_path):
    fs, root = store
    src = tmp_path / "pvc"
    candles(src, {"okx/A-5m.feather": b"a1"})
    first = snapshot.publish(fs, root, src)
    candles(src, {"okx/A-5m.feather": b"a2"})
    with pytest.raises(RuntimeError, match="in place"):
        snapshot.publish(Writing(fs, lambda: (src / "okx/A-5m.feather").write_bytes(b"a3")), root, src)
    assert every_blob_matches_its_name(fs, root)
    assert snapshot._read(fs, f"{root}/latest").decode() == first["digest"]


def test_an_upload_that_fails_partway_leaves_no_blob_to_skip_next_time(store, tmp_path):
    fs, root = store
    src = tmp_path / "pvc"
    candles(src, {"okx/A-5m.feather": b"a" * 64})

    class Dropping:
        def __init__(self, out):
            self.out = out

        def write(self, b):
            self.out.write(b[:10])
            raise ConnectionResetError(104, "Connection reset by peer")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.out.close()  # pyarrow's S3 stream completes the upload on close, whatever was written

    class Failing(Writing):
        def open_output_stream(self, path):
            out = self.fs.open_output_stream(path)
            return Dropping(out) if "/blobs/" in path else out

    with pytest.raises(ConnectionResetError):
        snapshot.publish(Failing(fs, lambda: None), root, src)
    assert snapshot._names(fs, f"{root}/blobs") == []
    assert snapshot.publish(fs, root, src)["uploaded"] == 1
    assert every_blob_matches_its_name(fs, root)
