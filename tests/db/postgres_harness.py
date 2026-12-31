"""Shared set-up for the opt-in ``tests/db/*_postgres.py`` suites.

A plain module: a suite opts in with
``from tests.db.postgres_harness import pg_schema, requires_real_pg  # noqa: F401``
and ``pytestmark = requires_real_pg``. The imported ``pg_schema`` is a
module-scoped autouse fixture, so it builds the schema once per importing file.

``pg`` and ``short_timeout`` serve suites that start their own private cluster:
the importing file defines a ``cluster`` fixture that ``pg`` connects to.
"""
from contextlib import contextmanager
import os
import time

import psycopg2
from psycopg2.extras import RealDictCursor
import pytest

# As app/db/schema_postgres.py creates it, for a file that makes its own tables:
# every read and write of fluid_session_events covers its blocks too.
EVENT_BLOCKS_DDL = (
    "CREATE TABLE IF NOT EXISTS fluid_session_event_blocks (session_id TEXT NOT NULL, first_seq BIGINT NOT NULL, "
    "last_seq BIGINT NOT NULL, row_count INTEGER NOT NULL, classes TEXT NOT NULL, raw_bytes BIGINT NOT NULL, "
    "codec TEXT NOT NULL, checksum TEXT NOT NULL, data BYTEA STORAGE EXTERNAL NOT NULL, "
    "PRIMARY KEY (session_id, first_seq))")

requires_real_pg = pytest.mark.skipif(os.environ.get("ALLOW_REAL_PG") != "1",
                                      reason="requires disposable TEST_POSTGRES_DSN")


@pytest.fixture(scope="module", autouse=True)
def pg_schema():
    """Open the pool on TEST_POSTGRES_DSN and create the schema for this module.

    Every module shares one database, so an earlier module's
    ``init_database()`` leaves the migration fingerprint stamped. Clearing it
    here means a module's own ``init_database()`` always runs the column pass
    (as on an upgrade), whatever ran before it in the same pytest process.
    """
    from app.db import base, history_indexing
    from app.db.database import MIGRATIONS_FINGERPRINT_KEY
    from app.db.schema_postgres import create_postgres_schema
    assert os.environ.get("TEST_POSTGRES_DSN")
    # A disposable cluster is not laid out like a worker's managed database, so
    # its disk cannot be measured. tests that cover the guard replace this.
    measure_volumes = history_indexing._volumes
    history_indexing._volumes = lambda cur, size: []
    base.init_pool(min_conn=1, max_conn=6)
    try:
        with base.get_db() as conn:
            cursor = conn.cursor()
            create_postgres_schema(cursor)
            cursor.execute("DELETE FROM system_settings WHERE key = %s",
                           (MIGRATIONS_FINGERPRINT_KEY,))
        # Startup-owned extension schemas are not part of create_postgres_schema
        # (the shim's conftest makes the same one): every owner check reads it,
        # including a clear's or delete's spend kept for the owner's limits.
        from app.db import mobile_tool_identity
        mobile_tool_identity.init_schema()
        yield
    finally:
        history_indexing._volumes = measure_volumes
        base.close_pool()


def build_search_indexes(seconds: float = 20) -> None:
    """Build the indexes of ``search_index`` for a test that needs them.

    One pass gives up when a table is locked for 250 ms, as by an autovacuum that
    earlier tests gave rise to, and leaves the rest to a later pass, as in the app.
    """
    from app.db import search_index

    deadline = time.monotonic() + seconds
    while not search_index.run_pass():
        assert time.monotonic() < deadline, f"no pass could build the search indexes in {seconds} s"
        time.sleep(0.05)
    assert search_index.ready()


@pytest.fixture
def pg(cluster, monkeypatch):
    """Fresh ``sessions`` and ``fluid_session_events`` tables on the file's
    ``cluster``, with retention reading through them; returns
    ``(connect, open_connection)``."""
    from app.db import fluid_events, retention
    args = dict(host="127.0.0.1", port=cluster["port"], user=cluster["user"],
                password=cluster["password"], dbname=cluster["database"],
                cursor_factory=RealDictCursor)

    def open_connection():
        return psycopg2.connect(**args)

    @contextmanager
    def connect():
        conn = open_connection()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    with connect() as conn:
        cur = conn.cursor()
        cur.execute("DROP TABLE IF EXISTS fluid_session_events, fluid_session_event_blocks, sessions")
        cur.execute("CREATE TABLE sessions(id TEXT PRIMARY KEY, sdk_session_id TEXT, updated_at TIMESTAMPTZ)")
        cur.execute("CREATE TABLE fluid_session_events(session_id TEXT, seq BIGINT, event JSONB, "
                    "PRIMARY KEY(session_id,seq))")
        cur.execute(EVENT_BLOCKS_DDL)
    monkeypatch.setattr(retention, "get_db", connect)
    monkeypatch.setattr(fluid_events, "BATCH_SIZE", 2)
    return connect, open_connection


def short_timeout(cur):
    cur.execute("SET LOCAL statement_timeout = '100ms'")
    cur.execute("SET LOCAL lock_timeout = 0")
