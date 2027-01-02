"""Postgres connection for the lab: one env var, DATABASE_URL, and the one connect every lab connection goes through.

KEEPALIVE makes a connection notice a server that went away without closing it. On 2026-11-25 asus-laptop rebooted
at 07:03:56Z under Postgres: the jobs that held a connection then (the Kalshi and Polymarket recorders, history-bars)
waited on a reply that could never come, with nothing on the wire to tell them, until their Job deadline killed them,
so no Kalshi sweep ran for 20 minutes and TraderMarketsRecorderStale fired. Keepalives start probing a quiet
connection after 30 s, every 10 s; on Linux tcp_user_timeout then closes it once 60 s pass with no reply, to a probe
or to data sent (keepalives_count is the bound only where the platform has no TCP_USER_TIMEOUT). connect_timeout
bounds a connect to a host that does not answer. The run then fails at once and the next scheduled run starts clean.

A job that holds one connection through a long run uses Reconnecting, which reconnects instead of failing: on 2026-11-26
and 11-27 Postgres moved at 01:54 UTC and the nightly jobs' last writes hit a dead connection, so the night's work was never
recorded; on 2027-01-01 a Postgres restart 30 min into the hourly backfill failed it at its coverage write (ar-11836).
On 2026-12-06 the analysis lost its connection mid-transaction, in volatility.run's executemany after the chunks were
done; a transaction's earlier statements die with the connection, so such a write goes through atomically(), which
reruns the whole block.
"""

import contextlib
import os
import sys
import time

import psycopg
from psycopg.types.json import Jsonb

KEEPALIVE = {"keepalives": 1, "keepalives_idle": 30, "keepalives_interval": 10, "keepalives_count": 3,
             "tcp_user_timeout": 60_000, "connect_timeout": 10}


def url() -> str:
    found = os.environ.get("DATABASE_URL")
    if not found:
        print("DATABASE_URL is not set", file=sys.stderr)
        sys.exit(2)
    return found


def connect(autocommit: bool = False, dsn: str | None = None, options: str | None = None) -> psycopg.Connection:
    """A connection to `dsn`, by default DATABASE_URL, with KEEPALIVE set. `options` is libpq's: server settings for
    this session, as `-c name=value`."""
    return psycopg.connect(url() if dsn is None else dsn, autocommit=autocommit, options=options, **KEEPALIVE)


RECONNECT_S = 600  # how long Reconnecting retries a lost server: a Postgres pod rescheduled to another node is back in minutes


class Reconnecting:
    """An autocommit connection that outlives a Postgres restart. A statement that fails because the connection was
    lost reconnects, with backoff for up to RECONNECT_S, and runs once more; transaction() and cursor() first run a
    probe through the same path, since a connection lost while idle only shows on its next use. Inside a transaction a
    lost connection still raises: the block's earlier statements are gone, and only the caller can redo them, which
    atomically() does for a block it is handed.

    The rerun is safe for an upsert, a delete or an update by key, the writes these jobs make. A statement whose reply
    was lost after the server committed it runs twice; for an INSERT ... RETURNING that means one stray row."""

    def __init__(self, dsn: str | None = None, options: str | None = None):
        self._dsn, self._options = dsn, options
        self._depth = 0
        self.conn = connect(autocommit=True, dsn=dsn, options=options)

    def __enter__(self) -> "Reconnecting":
        return self

    def __exit__(self, *exc) -> None:
        self.conn.close()

    def __getattr__(self, name):
        return getattr(self.conn, name)

    def _reconnect(self) -> None:
        self.conn.close()
        give_up, delay = time.monotonic() + RECONNECT_S, 1.0
        while True:
            try:
                self.conn = connect(autocommit=True, dsn=self._dsn, options=self._options)
                print("db: reconnected to Postgres", file=sys.stderr, flush=True)
                return
            except psycopg.OperationalError:
                if time.monotonic() + delay > give_up:
                    raise
                time.sleep(delay)
                delay = min(delay * 2, 30.0)

    def _once_more(self, run):
        """run(), and once more on a fresh connection when the first try lost the connection outside a transaction."""
        try:
            return run()
        except psycopg.OperationalError as e:
            if self._depth or not self.conn.broken:
                raise
            print(f"db: connection lost ({str(e).strip()[:200]}), reconnecting", file=sys.stderr, flush=True)
            self._reconnect()
            return run()

    def execute(self, *args, **kwargs):
        return self._once_more(lambda: self.conn.execute(*args, **kwargs))

    def atomically(self, block):
        """block() in one transaction; a connection lost inside it reconnects and reruns the whole block. block must
        redo everything it writes through this connection (delete then insert, upserts), since nothing from the lost
        try was committed."""
        def run():
            with self.transaction():
                return block()
        return self._once_more(run)

    @contextlib.contextmanager
    def transaction(self, *args, **kwargs):
        if not self._depth:
            self.execute("SELECT 1")
        self._depth += 1
        try:
            with self.conn.transaction(*args, **kwargs) as tx:
                yield tx
        finally:
            self._depth -= 1

    def cursor(self, *args, **kwargs):
        if not self._depth:
            self.execute("SELECT 1")
        return self.conn.cursor(*args, **kwargs)


def atomically(conn, block):
    """block() in one transaction on conn, rerun on a fresh connection when conn is a Reconnecting that lost it."""
    if isinstance(conn, Reconnecting):
        return conn.atomically(block)
    with conn.transaction():
        return block()


def close_shard(conn, kind: str, shard_id: int, job: str, raw: dict, ok: bool, shards: int) -> list[tuple] | None:
    """Records this `{kind}_shard` row; when it is the last of the job's shards to finish, the finished shards'
    (started_at, ok, raw), else None. The advisory lock makes exactly one shard the last. Shared by the analysis
    (kind "analysis") and the walk-forward (kind "walkforward")."""
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"{kind}:{job}",))
        conn.execute("UPDATE runs SET raw = %s, finished_at = now(), ok = %s WHERE id = %s", (Jsonb(raw), ok, shard_id))
        rows = conn.execute("SELECT started_at, ok, raw FROM runs WHERE kind = %s AND split_part(name, '#', 1) = %s "
                            "AND finished_at IS NOT NULL", (f"{kind}_shard", job)).fetchall()
    return rows if len(rows) >= shards else None
