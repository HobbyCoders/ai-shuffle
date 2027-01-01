"""Autovacuum writes its changes out soon; the app's own connections stay as they were."""
import time

import psycopg2
import psycopg2.errors
from psycopg2.extras import RealDictCursor
import pytest

from app.core.config import Settings
from app.db import base, sql_timeouts
from tests.db import schema_lifecycle_helpers as lifecycle

SHOW = "SELECT current_setting('backend_flush_after') AS flush"


@pytest.fixture(scope="module")
def connection(tmp_path_factory):
    """As the app connects: to a cluster of the supervisor's, through its descriptor."""
    bindir = lifecycle.pg16_bindir()
    if bindir is None:
        pytest.skip("PostgreSQL 16 server binaries not found")
    data_dir = tmp_path_factory.mktemp("autovacuum-pg")
    with lifecycle.private_postgres(bindir, data_dir, admin_sql="ALTER SYSTEM SET autovacuum_naptime = '1s';"):
        yield Settings(_env_file=None, data_dir=data_dir).get_database_connection()


@pytest.fixture
def managed(connection, monkeypatch):
    with psycopg2.connect(**connection) as conn:
        conn.cursor().execute(f"ALTER DATABASE {connection['dbname']} RESET backend_flush_after")
    conn.close()
    pool = base._RetainingThreadedConnectionPool(1, 2, reserved=0, **connection)
    monkeypatch.setattr(base, "_pg_pool", pool)
    monkeypatch.setattr(base, "get_connection", base._get_pg_connection)
    yield connection
    pool.closeall()


def _set() -> None:
    with base.get_db() as conn:
        sql_timeouts.autovacuum_writes_soon(conn.cursor())


def _shown(connection) -> str:
    conn = psycopg2.connect(**connection)
    try:
        cur = conn.cursor()
        cur.execute(SHOW)
        return cur.fetchone()[0]
    finally:
        conn.close()


def test_the_database_asks_for_it_and_the_app_does_not(managed):
    autovacuum = {**managed, "options": ""}  # with the database's settings
    assert _shown(autovacuum) == "0"
    _set()
    assert _shown(autovacuum) == "256kB"
    assert _shown(managed) == "0"
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute(SHOW)
        assert cur.fetchone()["flush"] == "0"


def test_the_next_start_changes_nothing(managed):
    def version():
        with base.get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT xmin::text AS version FROM pg_db_role_setting WHERE setrole = 0 AND setdatabase = "
                        "(SELECT oid FROM pg_database WHERE datname = current_database())")
            return cur.fetchone()["version"]

    _set()
    before = version()
    _set()
    assert version() == before


def test_background_work_leaves_the_connection_at_0(managed):
    _set()
    conn = psycopg2.connect(**managed, cursor_factory=RealDictCursor)
    try:
        cur = conn.cursor()

        def shown():
            cur.execute(SHOW)
            return cur.fetchone()["flush"]

        sql_timeouts.write_soon(cur)
        assert shown() == "256kB"
        conn.commit()
        assert shown() == "0"
        conn.commit()
        conn.autocommit = True
        with sql_timeouts.vacuum_timeouts(cur):
            assert shown() == "256kB"
        assert shown() == "0"
    finally:
        conn.close()


def test_autovacuum_itself_follows_it(managed):
    """PostgreSQL schedules what a real autovacuum writes. This cluster runs without fsync,
    so whether the system then writes it sooner is not shown here."""
    def counted() -> tuple[int, int]:
        cur.execute("SELECT coalesce(sum(writes), 0)::bigint, coalesce(sum(writebacks), 0)::bigint "
                    "FROM pg_stat_io WHERE backend_type = 'autovacuum worker'")
        return cur.fetchone()

    def scheduled() -> int:
        """Of the first autovacuum of a new table. Most of the table is not in PostgreSQL's
        own cache: only what autovacuum reads itself it also writes itself."""
        cur.execute("DROP TABLE IF EXISTS filled")
        before = counted()
        cur.execute("CREATE TABLE filled WITH (autovacuum_vacuum_cost_delay = 0) AS "
                    "SELECT n, repeat('x', 1000) AS text FROM generate_series(1, 60000) n")
        end = time.monotonic() + 60
        while time.monotonic() < end:
            writes, writebacks = (now - then for now, then in zip(counted(), before))
            if writes > 1000:  # both are published at once, some time after the table counts as done
                return writebacks
            time.sleep(0.2)
        raise AssertionError("no autovacuum came")

    conn = psycopg2.connect(**managed)
    conn.autocommit = True
    cur = conn.cursor()
    try:
        assert scheduled() == 0
        _set()
        assert scheduled() > 1000
    finally:
        conn.close()


def test_a_refused_database_setting_does_not_stop_the_start(mock_db, monkeypatch, caplog):
    from app.core import startup
    from app.db import base, sql_timeouts

    class Later(Exception):
        pass

    def later():
        raise Later

    def refused(cursor):
        raise psycopg2.errors.InsufficientPrivilege("must be owner of database")

    for name in ("propagate_child_priority", "_reject_legacy_sqlite", "ensure_directories", "init_database"):
        monkeypatch.setattr(startup, name, lambda: None)
    monkeypatch.setattr(base, "init_pool", lambda **kwargs: None)
    monkeypatch.setattr(sql_timeouts, "autovacuum_writes_soon", refused)
    monkeypatch.setattr(startup, "run_migrations", later)
    with pytest.raises(Later):
        startup.init_core()
    assert caplog.text.count("Could not make autovacuum write out its changes soon") == 1
