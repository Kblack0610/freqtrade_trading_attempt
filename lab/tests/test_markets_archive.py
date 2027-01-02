import datetime as dt

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from pyarrow import fs as pafs

from lab.events import archive

UTC = dt.timezone.utc
DAY = dt.date(2026, 11, 6)
NOON = dt.datetime(2026, 11, 6, 12, tzinfo=UTC)
ALL = {t: f"SELECT * FROM {t} ORDER BY 1, 2, 3" for t in archive.TABLES}


@pytest.fixture
def fs():
    return pafs.LocalFileSystem()


@pytest.fixture
def root(tmp_path):
    return f"{tmp_path}/archive"


def settle(conn, mid, at=NOON, venue="kalshi", market=True, volume=5.0, bid=0.1):
    """One settled market with its outcome and resolution, recorded a minute after it settled."""
    conn.execute("INSERT INTO venues (venue, title, kind) VALUES (%s, %s, 'exchange') ON CONFLICT DO NOTHING", (venue, venue))
    if market:
        conn.execute("INSERT INTO markets (venue, market_id, title, market_type, status, close_time, first_seen, updated_at) "
                     "VALUES (%s, %s, %s, 'binary', 'settled', %s, %s, %s)", (venue, mid, f"title {mid}", at, at, at))
        conn.execute("INSERT INTO outcomes (venue, market_id, outcome, bid, quoted_at) VALUES (%s, %s, 'yes', %s, %s)",
                     (venue, mid, bid, at))
    conn.execute("INSERT INTO resolutions (venue, market_id, result, value, settled_at, recorded_at, volume) "
                 "VALUES (%s, %s, 'yes', 1, %s, %s, %s)", (venue, mid, at, at + dt.timedelta(minutes=1), volume))


def remove(conn, *mids):
    for t in reversed(archive.TABLES):
        conn.execute(f"DELETE FROM {t} WHERE market_id = ANY(%s)", (list(mids),))


def rows(conn):
    return {t: conn.execute(q).fetchall() for t, q in ALL.items()}


def ids(fs, root, table, d=DAY, venue="kalshi"):
    return archive.read_object(fs, root, table, venue, d)["market_id"].to_pylist()


def test_an_archived_date_restores_equal_to_what_was_deleted(conn, fs, root):
    settle(conn, "B", bid=float("nan"))
    settle(conn, "A", volume=None)
    settle(conn, "ORPHAN", market=False)  # a resolution with no market row is kept too
    settle(conn, "FIRST", dt.datetime(2026, 11, 6, tzinfo=UTC))
    settle(conn, "NEXT", dt.datetime(2026, 11, 7, tzinfo=UTC))
    settle(conn, "OTHER", venue="polymarket")
    before = rows(conn)

    assert archive.archive_date(conn, fs, root, "kalshi", DAY) == {"markets": 3, "outcomes": 3, "resolutions": 4}
    assert ids(fs, root, "resolutions") == ["A", "B", "FIRST", "ORPHAN"]
    assert conn.execute("SELECT venue, date, rows, pruned_rows, pruned_at FROM market_archive").fetchall() == [
        ("kalshi", DAY, 10, None, None)]
    assert str(rows(conn)) == str(before)  # archiving deletes nothing (str: a NaN is not equal to itself)
    assert archive.verify_date(conn, fs, root, "kalshi", DAY) == {"equal": 10, "archive_only": 0}

    remove(conn, "A", "B", "FIRST", "ORPHAN")
    conn.execute("UPDATE market_archive SET pruned_at = now(), pruned_rows = 10")
    assert archive.verify_date(conn, fs, root, "kalshi", DAY) == {"equal": 0, "archive_only": 10}
    assert archive.restore_date(conn, fs, root, "kalshi", DAY, {}) == {"markets": 3, "outcomes": 3, "resolutions": 4}
    assert str(rows(conn)) == str(before)
    assert conn.execute("SELECT pruned_rows, pruned_at FROM market_archive").fetchone() == (None, None)


def test_restore_fills_a_database_that_never_had_the_venue(conn, fs, root):
    settle(conn, "A")
    before = rows(conn)
    archive.archive_date(conn, fs, root, "kalshi", DAY)
    conn.execute("TRUNCATE venues, markets, outcomes, resolutions, market_archive CASCADE")
    archive.restore_date(conn, fs, root, "kalshi", DAY, {"title": "Kalshi"})
    assert rows(conn) == before
    assert conn.execute("SELECT title FROM venues").fetchall() == [("Kalshi",)]


def test_a_rerun_merges_into_the_objects_and_the_live_row_wins(conn, fs, root):
    settle(conn, "A")
    settle(conn, "B", volume=None)
    archive.archive_date(conn, fs, root, "kalshi", DAY)
    remove(conn, "A")
    settle(conn, "C")
    conn.execute("UPDATE resolutions SET volume = 7 WHERE market_id = 'B'")
    assert archive.archive_date(conn, fs, root, "kalshi", DAY) == {"markets": 3, "outcomes": 3, "resolutions": 3}
    held = archive.read_object(fs, root, "resolutions", "kalshi", DAY)
    assert dict(zip(held["market_id"].to_pylist(), held["volume"].to_pylist())) == {"A": 5.0, "B": 7.0, "C": 5.0}
    assert conn.execute("SELECT rows FROM market_archive").fetchone() == (9,)


def test_restore_keeps_the_row_postgres_has(conn, fs, root):
    settle(conn, "A", volume=5.0)
    settle(conn, "B")
    archive.archive_date(conn, fs, root, "kalshi", DAY)
    remove(conn, "B")
    conn.execute("UPDATE resolutions SET volume = 9 WHERE market_id = 'A'")
    assert archive.restore_date(conn, fs, root, "kalshi", DAY, {}) == {"markets": 1, "outcomes": 1, "resolutions": 1}
    assert conn.execute("SELECT market_id, volume FROM resolutions ORDER BY 1").fetchall() == [("A", 9.0), ("B", 5.0)]


def test_verify_fails_on_an_absent_row_a_changed_row_and_a_missing_object(conn, fs, root):
    settle(conn, "A")
    settle(conn, "B")
    archive.archive_date(conn, fs, root, "kalshi", DAY)
    key = archive.object_key(root, "outcomes", "kalshi", DAY)
    whole = pq.read_table(key, partitioning=None)
    pq.write_table(whole.slice(1), key)
    with pytest.raises(ValueError, match="outcomes: 1 of 2 live rows are absent"):
        archive.verify_date(conn, fs, root, "kalshi", DAY)
    pq.write_table(whole.set_column(whole.schema.get_field_index("bid"), "bid", pa.array([0.1, 0.2])), key)
    with pytest.raises(ValueError, match="a row differs"):
        archive.verify_date(conn, fs, root, "kalshi", DAY)
    fs.delete_file(key)
    for job in (lambda: archive.verify_date(conn, fs, root, "kalshi", DAY),
                lambda: archive.restore_date(conn, fs, root, "kalshi", DAY, {})):
        with pytest.raises(FileNotFoundError, match="outcomes/venue=kalshi"):
            job()


def test_a_bad_write_leaves_the_old_object_and_no_record(conn, fs, root, monkeypatch):
    settle(conn, "A")
    archive.archive_date(conn, fs, root, "kalshi", DAY)
    recorded = conn.execute("SELECT * FROM market_archive").fetchall()
    settle(conn, "B")
    write = pq.write_table
    monkeypatch.setattr(archive.pq, "write_table", lambda t, *a, **k: write(t.slice(1), *a, **k))
    with pytest.raises(ValueError, match="does not read back"):
        archive.archive_date(conn, fs, root, "kalshi", DAY)
    assert ids(fs, root, "markets") == ["A"]
    assert conn.execute("SELECT * FROM market_archive").fetchall() == recorded


def test_a_lost_object_is_not_replaced_by_the_rows_postgres_has_left(conn, fs, root):
    settle(conn, "A")
    settle(conn, "B")
    archive.archive_date(conn, fs, root, "kalshi", DAY)
    fs.delete_file(archive.object_key(root, "markets", "kalshi", DAY))
    assert archive.archive_date(conn, fs, root, "kalshi", DAY)["markets"] == 2  # Postgres still has them all
    remove(conn, "A")
    fs.delete_file(archive.object_key(root, "markets", "kalshi", DAY))
    with pytest.raises(ValueError, match="6 rows were archived, the objects and Postgres now hold 5"):
        archive.archive_date(conn, fs, root, "kalshi", DAY)
    assert archive.read_object(fs, root, "markets", "kalshi", DAY) is None
    for late in "CDE":  # enough late rows to pass the count: a pruned date still needs its object
        settle(conn, late)
    conn.execute("UPDATE market_archive SET pruned_rows = 3")
    with pytest.raises(FileNotFoundError, match="markets/venue=kalshi"):
        archive.archive_date(conn, fs, root, "kalshi", DAY)


def test_a_column_the_archive_does_not_know_stops_it(conn, fs, root, monkeypatch):
    settle(conn, "A")
    short = archive.SCHEMAS["resolutions"]
    monkeypatch.setitem(archive.SCHEMAS, "resolutions", short.remove(short.get_field_index("volume")))
    with pytest.raises(ValueError, match=r"resolutions and its archive schema differ in \['volume'\]"):
        archive.archive_date(conn, fs, root, "kalshi", DAY)


def test_a_date_is_due_until_archived_and_again_after_a_late_row(conn, fs, root):
    settle(conn, "A")
    settle(conn, "EDGE", dt.datetime(2026, 11, 7, tzinfo=UTC))
    assert archive.due_dates(conn, "kalshi", dt.date(2026, 11, 7)) == [DAY]
    archive.archive_date(conn, fs, root, "kalshi", DAY)
    assert archive.due_dates(conn, "kalshi", dt.date(2026, 11, 7)) == []
    settle(conn, "LATE")
    conn.execute("UPDATE resolutions SET recorded_at = now() WHERE market_id = 'LATE'")
    assert archive.due_dates(conn, "kalshi", dt.date(2026, 11, 7)) == [DAY]


def test_the_command_takes_old_dates_of_every_venue_but_the_kept_ones(conn, fs, tmp_path, monkeypatch, capsys):
    cfg = archive.load_config() | {"recorder": {"bucket": str(tmp_path)}}
    monkeypatch.setattr(archive, "load_config", lambda: cfg)
    monkeypatch.setattr(archive, "BATCH", 1)  # several batches a table
    settle(conn, "A")
    settle(conn, "A2")
    settle(conn, "P", venue="polymarket")
    settle(conn, "GAME", venue="odds_api")
    today = DAY + dt.timedelta(days=31)
    settle(conn, "RECENT", NOON + dt.timedelta(days=1))
    assert archive.archive_cli(["archive"], fs, today) == 0
    assert conn.execute("SELECT venue, date FROM market_archive ORDER BY 1").fetchall() == [
        ("kalshi", DAY), ("polymarket", DAY)]
    assert archive.archive_cli(["verify"], fs, today) == 0

    conn.execute("UPDATE outcomes SET bid = 0.9 WHERE market_id = 'A'")
    capsys.readouterr()
    assert archive.archive_cli(["verify"], fs, today) == 1  # and polymarket, after the failure, still ran
    out = capsys.readouterr()
    assert f"verify polymarket {DAY}: {{'equal': 3" in out.out and f"failed: kalshi/{DAY}" in out.err

    remove(conn, "A", "A2")
    assert archive.archive_cli(["restore", "kalshi", "--date", str(DAY)], fs, today) == 0
    assert conn.execute("SELECT count(*) FROM outcomes WHERE venue = 'kalshi'").fetchone() == (3,)
    with pytest.raises(SystemExit):
        archive.archive_cli(["restore", "kalshi"], fs, today)


def test_the_nightly_run_records_its_progress_and_a_killed_one_does_not_finish(conn, fs, tmp_path, monkeypatch):
    cfg = archive.load_config() | {"recorder": {"bucket": str(tmp_path)}}
    monkeypatch.setattr(archive, "load_config", lambda: cfg)
    today = DAY + dt.timedelta(days=40)
    for n in range(3):
        settle(conn, f"M{n}", NOON + dt.timedelta(days=n))
    bad, whole, stop = DAY + dt.timedelta(days=1), archive.archive_date, []

    def flaky(c, f, root, venue, d):
        if d == bad:
            raise KeyboardInterrupt if stop else ValueError("bad date")
        return whole(c, f, root, venue, d)

    def run():
        return conn.execute("SELECT due, archived, finished_at FROM market_archive_runs WHERE venue = 'kalshi'").fetchone()

    monkeypatch.setattr(archive, "archive_date", flaky)
    assert archive.archive_cli(["archive", "kalshi", "--date", str(DAY)], fs, today) == 0
    assert run() is None  # a date asked for by hand is not the nightly run
    conn.execute("TRUNCATE market_archive")
    assert archive.archive_cli(["archive"], fs, today) == 1
    due, done, finished = run()
    assert (due, done) == (3, 2) and finished is not None
    conn.execute("TRUNCATE market_archive")
    stop.append(True)
    with pytest.raises(KeyboardInterrupt):
        archive.archive_cli(["archive"], fs, today)
    assert run() == (3, 1, finished)  # killed on the second date: the age keeps counting from the last finished run
    monkeypatch.setattr(archive, "archive_date", whole)
    assert archive.archive_cli(["archive"], fs, today) == 0
    due, done, newer = run()
    assert (due, done) == (2, 2) and newer > finished


@pytest.fixture
def window(conn, fs, tmp_path):
    from lab.events import families, history

    conn.execute("SET TIME ZONE 'Etc/UTC'")  # Postgres names UTC differently from Arrow.
    cfg = archive.load_config() | {"recorder": {"bucket": str(tmp_path)}}
    for mid in ("A", "B", "UNUSED"):
        settle(conn, mid, volume=None if mid == "B" else 5.0)
    root = f"{tmp_path}/{cfg['archive']['prefix']}"
    archive.archive_date(conn, fs, root, "kalshi", DAY)
    bars = pa.Table.from_pylist([
        {"venue": "kalshi", "market_id": mid, "ts": NOON - dt.timedelta(hours=1), "period_s": 3600,
         "bid": 0.08, "ask": 0.10, "volume": 1000.0} for mid in ("A", "B")], schema=history.SCHEMAS["bars"])
    key = f"{tmp_path}/{cfg['history']['prefix']}/bars/venue=kalshi/date={DAY}.parquet"
    fs.create_dir(key.rsplit("/", 1)[0], recursive=True)
    pq.write_table(bars, key, filesystem=fs)
    return families.Loader(conn, fs, "kalshi", cfg), root


@pytest.mark.parametrize("removed", [("A",), ("A", "B")])
def test_a_bar_window_replays_and_scores_the_same_from_either_store(conn, window, removed):
    import pandas as pd

    from lab.events import backtest, families

    loader, _ = window
    end = DAY + dt.timedelta(days=1)
    params = {"stake": 10, "max_spread": 0.05, "hours": 24, "buy": "no", "lo": 0.01, "hi": 0.10}

    def score():
        loader.window()
        book = loader.book(DAY, end)
        markets, res = loader.known
        strategy = families.Longshot(params)
        fills, orders = backtest.replay(book, markets, res, strategy, loader.cfg["backtest"], None)
        trades = backtest.settle(fills, res, None)
        result = backtest.run(conn, families.Longshot(params), "kalshi", book,
                              dt.datetime.combine(DAY, dt.time(), UTC), dt.datetime.combine(end, dt.time(), UTC),
                              loader.cfg, known=loader.known)
        stored = conn.execute("SELECT orders, fills, trades, metrics, returns, events, daily, expectancy, "
                              "expectancy_lo, expectancy_hi, dsr, trials FROM market_backtests").fetchall()
        return markets, res, fills, orders, trades, result, stored

    before = score()
    assert before[3] == 2 and before[5]["trades"] == 2
    remove(conn, *removed)
    after = score()
    assert after[:2] == before[:2]
    pd.testing.assert_frame_equal(after[2], before[2])
    assert after[3] == before[3]
    pd.testing.assert_frame_equal(after[4], before[4])
    assert after[5:] == before[5:]
    assert set(after[0]) == {"A", "B"}
    assert after[1]["B"].volume is None
    assert all(m.close_time.tzinfo is UTC for m in after[0].values())
    assert all(r.settled_at.tzinfo is UTC for r in after[1].values())
    entered = loader.train(end, {"train_days": 1, "hours": 24, "max_spread": 0.05})
    assert {mid: e[3] for mid, e in entered.items()} == {mid: families._paid(r) for mid, r in before[1].items()}


def test_archive_reads_keep_live_rows_and_bound_the_venue_dates_and_ids(conn, window, fs):
    from lab.events import backtest

    loader, root = window
    end = DAY + dt.timedelta(days=1)
    settle(conn, "NEXT", NOON + dt.timedelta(days=1))
    settle(conn, "OTHER", venue="polymarket")
    archive.archive_date(conn, fs, root, "kalshi", end)
    archive.archive_date(conn, fs, root, "polymarket", DAY)
    remove(conn, "A", "NEXT", "OTHER")
    conn.execute("DELETE FROM resolutions WHERE market_id = 'B'")
    conn.execute("UPDATE markets SET title = 'live title' WHERE market_id = 'B'")
    kwargs = {"fs": fs, "root": root, "span": (DAY, end)}
    markets, res = backtest.load_markets(conn, "kalshi", iter(["A", "B", "NEXT", "OTHER"]), **kwargs)
    assert set(markets) == set(res) == {"A", "B"}
    assert markets["B"].title == "live title"
    assert res["B"].volume is None
    assert backtest.load_markets(conn, "kalshi", ["A"]) == ({}, {})
    assert backtest.load_markets(conn, "kalshi", [], **kwargs) == ({}, {})
    assert backtest.load_markets(conn, "kalshi", ["A"], fs=fs, root=root, span=(DAY - dt.timedelta(days=1), DAY)) == ({}, {})
    with pytest.raises(ValueError, match="needs fs and root"):
        backtest.load_markets(conn, "kalshi", ["A"], span=(DAY, end))
    fs.delete_file(archive.object_key(root, "markets", "kalshi", DAY))
    with pytest.raises(FileNotFoundError, match="markets/venue=kalshi"):
        backtest.load_markets(conn, "kalshi", ["A"], **kwargs)
