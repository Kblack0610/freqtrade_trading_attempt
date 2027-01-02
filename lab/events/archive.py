#!/usr/bin/env python3
"""Copy settled markets from Postgres to the object store, one venue and UTC settle date at a time, and back.

  python -m lab.events.archive archive [venue ...] [--date D ...]   # default: every date past keep_days that is due
  python -m lab.events.archive verify  [venue ...] [--date D ...]   # default: every archived date
  python -m lab.events.archive restore <venue ...> --date D ...     # the dates' rows back into DATABASE_URL

With no venue named, archive and verify take every venue but [archive] keep_venues, which stay in Postgres. Nothing
here deletes a row.

A date is the markets whose resolution settled on it: their rows in TABLES, each table in its own object,
<bucket>/<prefix>/<table>/venue=<v>/date=<YYYY-MM-DD>.parquet, sorted by key. archive reads the three in one
snapshot and merges them by key over what the objects hold (the live row wins), so a rerun adds rows and never drops
one. Each merged table is written to <object>.tmp, read back and compared row by row, and only then moved into place.
market_archive records the date last, with its rows over the three objects. A merge that holds fewer rows than were
recorded, or a pruned date with an object missing, means archived rows were lost; it raises and writes nothing.

A date is due when it was never archived, or a resolution was stored since it was. verify fails on a live row that is
absent from the objects or differs there. restore keeps a row Postgres already has, and clears the date's pruned_at,
since Postgres holds it whole again. Exits 1 if any date failed; the others still run. An archive of the due dates keeps
each venue's progress in market_archive_runs, which web/exporter.py reads.
"""

import argparse
import datetime as dt
import sys
import traceback

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
from pyarrow import fs as pafs

from lab.core.db import Reconnecting, atomically
from lab.core.util import s3_from_env
from lab.events import archive_venues
from lab.events.history import _midnight, TS
from lab.stages.recorder import BOOK, load_config

TEXT, NUM = pa.string(), pa.float64()
# Every column of each table, its key first; snapshot() refuses a table that has gained or lost one. In the order
# restore inserts them: outcomes reference markets.
SCHEMAS = {
    "markets": pa.schema([
        *[(c, TEXT) for c in ("venue", "market_id", "event_id", "series_id", "title", "subtitle", "market_type", "status")],
        *[(c, TS) for c in ("open_time", "close_time", "first_seen", "updated_at")]]),
    "outcomes": pa.schema([
        *[(c, TEXT) for c in ("venue", "market_id", "outcome")], *[(c, NUM) for c in BOOK], ("quoted_at", TS)]),
    "resolutions": pa.schema([
        *[(c, TEXT) for c in ("venue", "market_id", "result")], ("value", NUM), ("settled_at", TS), ("recorded_at", TS),
        ("volume", NUM)]),
}
KEYS = {"markets": 2, "outcomes": 3, "resolutions": 2}  # leading columns that are the primary key
TABLES = tuple(SCHEMAS)
# recorded_at is when the writer's transaction began, so a row committed after an archive's snapshot can carry an
# earlier time. No writer's transaction lasts near this long (a recorder Job's deadline is 15 min).
LATE = dt.timedelta(hours=1)
BATCH = 50_000  # rows held as Python values at once; the largest date (polymarket_us 2026-09-25) has 569k markets


def object_key(root: str, table: str, venue: str, d: dt.date) -> str:
    return f"{root}/{table}/venue={venue}/date={d.isoformat()}.parquet"


def key_of(table: str) -> list[str]:
    return SCHEMAS[table].names[:KEYS[table]]


def ordered(table: str, t: pa.Table) -> pa.Table:
    return t.sort_by([(c, "ascending") for c in key_of(table)]).combine_chunks()


def read_object(fs: pafs.FileSystem, root: str, table: str, venue: str, d: dt.date) -> pa.Table | None:
    """What a date's object holds, sorted by key, or None when there is no object."""
    key = object_key(root, table, venue, d)
    if fs.get_file_info(key).type == pafs.FileType.NotFound:
        return None
    return pq.ParquetFile(key, filesystem=fs).read()


def snapshot(conn, venue: str, d: dt.date) -> tuple[dt.datetime, dict[str, pa.Table]]:
    """The date's live rows, all three tables as of one moment, and that moment."""
    def load():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        conn.execute("SET LOCAL cursor_tuple_fraction = 1")  # plan for the whole date, not for a fast first row
        taken, live = conn.execute("SELECT now()").fetchone()[0], {}
        for t, schema in SCHEMAS.items():
            have = {r[0] for r in conn.execute("SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass "
                                               "AND attnum > 0 AND NOT attisdropped", (t,))}
            if have != set(schema.names):
                raise ValueError(f"{t} and its archive schema differ in {sorted(have ^ set(schema.names))}")
            on = "t" if t == "resolutions" else "r"
            source = f"{t} t" + ("" if on == "t" else " JOIN resolutions r USING (venue, market_id)")
            batches = []
            with conn.cursor(name=f"archive_{t}") as cur:
                cur.execute(f"SELECT {', '.join(f't.{c}' for c in schema.names)} FROM {source} "
                            f"WHERE {on}.venue = %s AND {on}.settled_at >= %s AND {on}.settled_at < %s",
                            (venue, _midnight(d), _midnight(d + dt.timedelta(days=1))))
                while rows := cur.fetchmany(BATCH):
                    batches.append(pa.record_batch([pa.array(c, f.type) for c, f in zip(zip(*rows), schema)], schema=schema))
            live[t] = ordered(t, pa.Table.from_batches(batches, schema=schema))
        return taken, live
    return atomically(conn, load)


def merge_live(table: str, old: pa.Table | None, live: pa.Table) -> pa.Table:
    """The live rows, and the archived ones whose key is not among them."""
    if old is None:
        return live
    kept = old.join(live.select(key_of(table)), key_of(table), join_type="left anti")
    return ordered(table, pa.concat_tables([live, kept.select(live.schema.names).cast(live.schema)]))


def same(a: pa.Table, b: pa.Table) -> bool:
    """Equal row for row, in order. Arrow calls a NaN unequal to itself; here two NaNs are equal."""
    def column(x, y):
        if x.equals(y):
            return True
        return (pa.types.is_floating(x.type) and len(x) == len(y) and pc.is_nan(x).equals(pc.is_nan(y))
                and pc.if_else(pc.is_nan(x), 0.0, x).equals(pc.if_else(pc.is_nan(y), 0.0, y)))
    return a.schema.equals(b.schema) and all(column(x, y) for x, y in zip(a.columns, b.columns))


def publish(fs: pafs.FileSystem, key: str, rows: pa.Table) -> None:
    """Replace the object at `key` once a copy beside it reads back equal to `rows`."""
    if fs.type_name == "local":  # an object store has no directories to make
        fs.create_dir(key.rsplit("/", 1)[0], recursive=True)
    tmp = f"{key}.tmp"  # readers open only *.parquet, so a dead run's tmp is never read
    pq.write_table(rows, tmp, filesystem=fs, compression="zstd")
    if not same(rows, pq.ParquetFile(tmp, filesystem=fs).read()):
        raise ValueError(f"{tmp} does not read back as the {len(rows)} rows written")
    fs.move(tmp, key)


def archived(fs: pafs.FileSystem, root: str, venue: str, d: dt.date) -> dict[str, pa.Table]:
    """The date's three objects; raises when one is missing."""
    found = {t: read_object(fs, root, t, venue, d) for t in TABLES}
    missing = [object_key(root, t, venue, d) for t in TABLES if found[t] is None]
    if missing:
        raise FileNotFoundError(f"no archive object {', '.join(missing)}")
    return found


def archive_date(conn, fs: pafs.FileSystem, root: str, venue: str, d: dt.date) -> dict:
    taken, live = snapshot(conn, venue, d)
    recorded, pruned = conn.execute("SELECT rows, pruned_rows FROM market_archive WHERE venue = %s AND date = %s",
                                    (venue, d)).fetchone() or (0, None)
    # once rows left Postgres the objects are their only copy, so each must be there
    old = archived(fs, root, venue, d) if pruned else {t: read_object(fs, root, t, venue, d) for t in TABLES}
    merged = {t: merge_live(t, old[t], live[t]) for t in TABLES}
    total = sum(map(len, merged.values()))
    if total < recorded:
        raise ValueError(f"{venue} {d}: {recorded} rows were archived, the objects and Postgres now hold {total}")
    if total:
        for t in TABLES:
            publish(fs, object_key(root, t, venue, d), merged[t])
        conn.execute("INSERT INTO market_archive (venue, date, rows, archived_at) VALUES (%s, %s, %s, %s) "
                     "ON CONFLICT (venue, date) DO UPDATE SET rows = EXCLUDED.rows, archived_at = EXCLUDED.archived_at",
                     (venue, d, total, taken))
    return {t: len(merged[t]) for t in TABLES}


def verify_date(conn, fs: pafs.FileSystem, root: str, venue: str, d: dt.date) -> dict:
    """Every live row of the date is in its object, equal. `archive_only` counts archived rows Postgres lacks."""
    held = archived(fs, root, venue, d)
    _, live = snapshot(conn, venue, d)
    for t in TABLES:
        found = held[t].join(live[t].select(key_of(t)), key_of(t), join_type="left semi")
        if not same(live[t], ordered(t, found.select(live[t].schema.names).cast(live[t].schema))):
            raise ValueError(f"{venue} {d} {t}: {len(live[t]) - len(found)} of {len(live[t])} live rows are absent "
                             "from the archive, or a row differs there")
    rows = sum(map(len, live.values()))
    return {"equal": rows, "archive_only": sum(map(len, held.values())) - rows}


def restore_date(conn, fs: pafs.FileSystem, root: str, venue: str, d: dt.date, vcfg: dict) -> dict:
    held = archived(fs, root, venue, d)

    def write():
        conn.execute("INSERT INTO venues (venue, title, kind, url) VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                     (venue, vcfg.get("title", venue), vcfg.get("kind", "exchange"), vcfg.get("url")))
        added = {}
        for t in TABLES:
            names = SCHEMAS[t].names
            added[t] = 0
            for b in held[t].to_batches(max_chunksize=BATCH):
                with conn.cursor() as cur:
                    cur.executemany(f"INSERT INTO {t} ({', '.join(names)}) VALUES ({', '.join(['%s'] * len(names))}) "
                                    "ON CONFLICT DO NOTHING", list(zip(*(c.to_pylist() for c in b.columns))))
                    added[t] += cur.rowcount
        conn.execute("UPDATE market_archive SET pruned_at = NULL, pruned_rows = NULL WHERE venue = %s AND date = %s",
                     (venue, d))
        return added
    return atomically(conn, write)


def due_dates(conn, venue: str, before: dt.date) -> list[dt.date]:
    """Settle dates before `before` with something to archive, oldest first."""
    return [r[0] for r in conn.execute(
        "SELECT s.date FROM (SELECT (settled_at AT TIME ZONE 'UTC')::date AS date, max(recorded_at) AS newest "
        "FROM resolutions WHERE venue = %s AND settled_at < %s GROUP BY 1) s "
        "LEFT JOIN market_archive a ON a.venue = %s AND a.date = s.date "
        "WHERE a.date IS NULL OR s.newest > a.archived_at - %s ORDER BY 1",
        (venue, _midnight(before), venue, LATE))]


def archived_dates(conn, venue: str) -> list[dt.date]:
    return [r[0] for r in conn.execute("SELECT date FROM market_archive WHERE venue = %s ORDER BY 1", (venue,))]


def start_run(conn, venue: str, due: int) -> None:
    conn.execute("INSERT INTO market_archive_runs (venue, started_at, due) VALUES (%s, now(), %s) ON CONFLICT (venue) "
                 "DO UPDATE SET started_at = EXCLUDED.started_at, due = EXCLUDED.due, archived = 0", (venue, due))


def archive_cli(argv: list[str] | None = None, fs: pafs.FileSystem | None = None, today: dt.date | None = None) -> int:
    p = argparse.ArgumentParser(prog="markets.archive")
    p.add_argument("job", choices=("archive", "verify", "restore"))
    p.add_argument("venues", nargs="*")
    p.add_argument("--date", dest="dates", action="append", type=dt.date.fromisoformat)
    a = p.parse_args(argv)
    if a.job == "restore" and not (a.venues and a.dates):
        p.error("restore needs a venue and a --date")
    cfg = load_config()
    acfg = cfg["archive"]
    if unknown := set(a.venues) - set(cfg["venues"]):
        p.error(f"no such venue: {' '.join(sorted(unknown))}")
    venues = a.venues or archive_venues()
    root = f"{cfg['recorder']['bucket']}/{acfg['prefix']}"
    before = (today or dt.datetime.now(dt.timezone.utc).date()) - dt.timedelta(days=acfg["keep_days"])
    fs = fs or s3_from_env()
    failed = []
    with Reconnecting() as conn:
        for v in venues:
            run = a.job == "archive" and not a.dates  # the nightly walk of what is due, not a date asked for by hand
            dates = a.dates or (due_dates(conn, v, before) if run else archived_dates(conn, v))
            if run:
                start_run(conn, v, len(dates))
            done = 0
            for d in dates:
                try:
                    stats = (archive_date(conn, fs, root, v, d) if a.job == "archive"
                             else verify_date(conn, fs, root, v, d) if a.job == "verify"
                             else restore_date(conn, fs, root, v, d, cfg["venues"][v]))
                    print(f"markets: {a.job} {v} {d}: {stats}", flush=True)
                    done += 1
                    if run:
                        conn.execute("UPDATE market_archive_runs SET archived = %s WHERE venue = %s", (done, v))
                except Exception:  # one bad date must not stop the rest
                    traceback.print_exc()
                    failed.append(f"{v}/{d}")
            if run:
                conn.execute("UPDATE market_archive_runs SET finished_at = now() WHERE venue = %s", (v,))
    if failed:
        print(f"markets: {a.job} failed: {' '.join(failed)}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(archive_cli())
