"""A PostgreSQL crash takes back unflushed progress; readers must notice (``crash_marker``)."""
import os
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import psycopg2
import pytest

from app.api.events import _resume_check
from app.db import base, crash_marker, session_events
from app.db.database import init_database
from app.db.shared_flush import SharedFlush
from tests.db import schema_lifecycle_helpers as lifecycle

SID = "crash-marker"


def start_cluster(directory):
    bindir = lifecycle.pg16_bindir()
    if bindir is None:
        pytest.skip("PostgreSQL 16 server binaries not available")
    # At the default 0.2 s the background writer usually saves the rows before the kill.
    return lifecycle.private_postgres(bindir, directory, admin_sql="ALTER SYSTEM SET wal_writer_delay = '10s';")


@pytest.fixture(scope="module")
def cluster(tmp_path_factory):
    with start_cluster(tmp_path_factory.mktemp("crash-marker-pg")) as descriptor:
        yield descriptor


class Pool:
    """The app's pool on this cluster, which a test can drop and open again."""

    def __init__(self, cluster, monkeypatch):
        self.cluster, self.monkeypatch = cluster, monkeypatch
        self.open()

    def open(self):
        params = {k: self.cluster[k] for k in ("host", "port", "user", "password")}
        self.pool = base._RetainingThreadedConnectionPool(
            1, 4, reserved=2, dbname=self.cluster["database"], **params)
        self.monkeypatch.setattr(base, "_pg_pool", self.pool)
        self.monkeypatch.setattr(base, "get_connection", base._get_pg_connection)

    def reopen(self):
        self.pool.closeall()
        self.open()


@pytest.fixture
def pool(cluster, monkeypatch):
    """A current schema with the marker and one session, as after startup."""
    pool = Pool(cluster, monkeypatch)
    try:
        init_database()
        with base.get_db() as conn:
            crash_marker.install(conn)
            conn.cursor().execute("INSERT INTO sessions(id) VALUES (%s) ON CONFLICT DO NOTHING", (SID,))
        yield pool
    finally:
        pool.pool.closeall()


def append(text):
    """The producing path: a batch of streamed text, committed without the disk."""
    return session_events.append_events(
        SID, [{"type": "assistant.text_delta", "payload": {"text": text}}])[-1]


def crash(cluster):
    """Kill a backend: the server drops its memory and replays its log."""
    raw = lifecycle.pg_connect(cluster)
    os.kill(raw.info.backend_pid, signal.SIGKILL)
    for _ in range(200):
        time.sleep(0.05)
        try:
            lifecycle.pg_connect(cluster).close()
            return
        except psycopg2.OperationalError:
            continue
    pytest.fail("PostgreSQL did not come back")


def test_an_older_database_opens_migrates_and_keeps_its_readers(tmp_path_factory, monkeypatch):
    """The counters as every release before the rewrite token left them."""
    with start_cluster(tmp_path_factory.mktemp("crash-marker-old-pg")) as old:
        raw = lifecycle.pg_connect(old)
        with raw:
            raw.cursor().execute("CREATE TABLE session_event_counters "
                                 "(session_id TEXT PRIMARY KEY, next_seq BIGINT NOT NULL DEFAULT 0)")
            raw.cursor().execute("INSERT INTO session_event_counters VALUES ('before', 7)")
        raw.close()
        pool = Pool(old, monkeypatch)
        try:
            init_database()
            for _ in range(2):  # every start runs it
                with base.get_db() as conn:
                    crash_marker.install(conn)
                    conn.cursor().execute("INSERT INTO sessions(id) VALUES (%s) ON CONFLICT DO NOTHING", (SID,))
                # On a connection from before the marker and, the second time, one from after.
                session_events.append_events(SID, [{"type": "turn.started", "payload": {}}])
                pool.reopen()
            with base.get_db() as conn:
                cur = conn.cursor()
                cur.execute("SELECT rewrite_token FROM session_event_counters")
                assert {row["rewrite_token"] for row in cur.fetchall()} == {None}, "nobody reloads"
        finally:
            pool.pool.closeall()


def test_a_reader_reloads_when_a_crash_took_back_what_it_was_shown(cluster, pool):
    append("kept")
    with base.get_db() as conn:  # an ordinary commit saves everything before it
        conn.cursor().execute("UPDATE sessions SET title = 'x' WHERE id = %s", (SID,))
    shown = append("lost")
    epoch = session_events.get_reader_epoch(SID)

    pool.reopen()
    assert _resume_check(SID, shown, epoch) == (epoch, None), "a new connection alone changes nothing"

    crash(cluster)
    pool.reopen()
    assert append("something else") == shown, "the crash must have taken the row back"
    current, reset = _resume_check(SID, shown, epoch)
    assert reset == "epoch"
    pool.reopen()
    assert _resume_check(SID, shown, current) == (current, None), "one reload is enough"


def test_a_tool_call_survives_a_crash_right_after_it(cluster, pool):
    append("before it")
    kept = session_events.append_events(SID, [{"type": "tool.use", "payload": {"id": "t"}}])[-1]
    crash(cluster)
    pool.reopen()
    assert append("after") == kept + 1


def test_a_flush_after_a_crash_does_not_vouch_for_a_write_before_it(cluster, pool, monkeypatch):
    waiting, resume = threading.Event(), threading.Event()

    def late():
        waiting.set()
        assert resume.wait(30)
        return base._flush_log()

    monkeypatch.setattr(base, "_shared_flush", SharedFlush(late))
    with ThreadPoolExecutor(1) as thread:
        write = thread.submit(session_events.append_events, SID, [{"type": "tool.use", "payload": {"id": "t"}}])
        assert waiting.wait(30)
        crash(cluster)
        pool.reopen()
        resume.set()
        with pytest.raises(psycopg2.OperationalError, match="outcome may be unknown"):
            write.result(30)


def test_a_refused_check_gives_the_connection_back(pool, monkeypatch):
    """The driver files a connection before the check runs, so failures must unfile it."""
    driver, refused = pool.pool, []
    held = base.get_connection()

    def refuse(conn):
        refused.append(conn)
        raise psycopg2.OperationalError("lock timeout")

    idle = len(driver._pool)
    with monkeypatch.context() as patch:
        patch.setattr(base.crash_marker, "check", refuse)
        for key in (None, "keyed"):
            with pytest.raises(psycopg2.OperationalError):
                driver._connect(key)
    assert all(conn.closed for conn in refused) and len(refused) == 2
    assert len(driver._used) == 1 and len(driver._pool) == idle
    base._close_connection(held)
