"""A PostgreSQL crash takes back unflushed progress; readers must notice (``crash_marker``)."""
import os
import signal
import time

import psycopg2
import pytest

from app.api.events import _resume_check
from app.db import base, crash_marker, session_events
from app.db.database import init_database
from tests.db import schema_lifecycle_helpers as lifecycle

SID = "crash-marker"


@pytest.fixture(scope="module")
def cluster(tmp_path_factory):
    bindir = lifecycle.pg16_bindir()
    if bindir is None:
        pytest.skip("PostgreSQL 16 server binaries not available")
    # At the default 0.2 s the background writer usually saves the rows before the kill.
    with lifecycle.private_postgres(bindir, tmp_path_factory.mktemp("crash-marker-pg"),
                                    admin_sql="ALTER SYSTEM SET wal_writer_delay = '10s';") as descriptor:
        yield descriptor


def open_pool(cluster, monkeypatch):
    params = {k: cluster[k] for k in ("host", "port", "user", "password")}
    pool = base._RetainingThreadedConnectionPool(1, 4, reserved=2, dbname=cluster["database"], **params)
    monkeypatch.setattr(base, "_pg_pool", pool)
    monkeypatch.setattr(base, "get_connection", base._get_pg_connection)
    return pool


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


def token():
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT rewrite_token FROM session_event_counters WHERE session_id = 'before'")
        return cur.fetchone()["rewrite_token"]


def test_an_older_database_opens_migrates_and_keeps_its_readers(cluster, monkeypatch):
    """Runs first: the counters as every release before the rewrite token left them."""
    raw = lifecycle.pg_connect(cluster)
    with raw:
        raw.cursor().execute("CREATE TABLE session_event_counters "
                             "(session_id TEXT PRIMARY KEY, next_seq BIGINT NOT NULL DEFAULT 0)")
        raw.cursor().execute("INSERT INTO session_event_counters VALUES ('before', 7)")
    raw.close()
    pool = open_pool(cluster, monkeypatch)
    try:
        init_database()
        for _ in range(2):  # every start runs it
            with base.get_db() as conn:
                crash_marker.install(conn)
            pool.closeall()
            pool = open_pool(cluster, monkeypatch)
        assert token() is None, "nothing was lost, so nobody reloads"
    finally:
        pool.closeall()


def test_a_reader_reloads_when_a_crash_took_back_what_it_was_shown(cluster, monkeypatch):
    pool = open_pool(cluster, monkeypatch)
    try:
        with base.get_db() as conn:
            conn.cursor().execute("INSERT INTO sessions(id) VALUES (%s)", (SID,))
        append("kept")
        with base.get_db() as conn:  # an ordinary commit saves everything before it
            conn.cursor().execute("UPDATE sessions SET title = 'x' WHERE id = %s", (SID,))
        shown = append("lost")
        epoch = session_events.get_reader_epoch(SID)

        pool.closeall()
        pool = open_pool(cluster, monkeypatch)
        assert _resume_check(SID, shown, epoch) == (epoch, None), "a new connection alone changes nothing"

        crash(cluster)
        pool.closeall()
        pool = open_pool(cluster, monkeypatch)
        assert append("something else") == shown, "the crash must have taken the row back"
        current, reset = _resume_check(SID, shown, epoch)
        assert reset == "epoch"
        pool.closeall()
        pool = open_pool(cluster, monkeypatch)
        assert _resume_check(SID, shown, current) == (current, None), "one reload is enough"
    finally:
        pool.closeall()


def test_a_tool_call_survives_a_crash_right_after_it(cluster, monkeypatch):
    pool = open_pool(cluster, monkeypatch)
    try:
        append("before it")
        kept = session_events.append_events(SID, [{"type": "tool.use", "payload": {"id": "t"}}])[-1]
        crash(cluster)
        pool.closeall()
        pool = open_pool(cluster, monkeypatch)
        assert append("after") == kept + 1
    finally:
        pool.closeall()


def test_a_refused_check_gives_the_connection_back(cluster, monkeypatch):
    """The driver files a connection before the check runs, so failures must unfile it."""
    pool = open_pool(cluster, monkeypatch)
    try:
        held = [base.get_connection()]

        def refuse(conn):
            refused.append(conn)
            raise psycopg2.OperationalError("lock timeout")

        refused = []
        with monkeypatch.context() as patch:
            patch.setattr(base.crash_marker, "check", refuse)
            for key in (None, "keyed"):
                with pytest.raises(psycopg2.OperationalError):
                    pool._connect(key)
        assert all(conn.closed for conn in refused) and len(refused) == 2
        assert len(pool._used) == 1 and not pool._pool
        base._close_connection(held.pop())
    finally:
        pool.closeall()
