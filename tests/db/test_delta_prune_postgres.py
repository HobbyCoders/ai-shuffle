"""Focused real-PostgreSQL regressions for bounded event pruning and online vacuum."""
import contextlib
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import threading
import time

import psycopg2
from psycopg2.extras import RealDictCursor
import pytest

from app.db import (base, database, fluid_events, retention, session_event_packing, session_events, sql_timeouts,
                    table_rebuild)
from tests.db.postgres_harness import pg as pg, short_timeout  # noqa: F401
from tests.db.schema_lifecycle_helpers import pg16_bindir, private_postgres


@pytest.fixture(scope="module")
def cluster(tmp_path_factory):
    bindir = pg16_bindir()
    if not bindir:
        pytest.skip("PostgreSQL 16 binaries required")
    with private_postgres(bindir, tmp_path_factory.mktemp("delta-prune-pg")) as descriptor:
        yield descriptor


def seed(connect, name, count=6):
    with connect() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO sessions VALUES (%s,%s,%s)",
                    (name, name, datetime.now(timezone.utc) - timedelta(days=30)))
        cur.execute("INSERT INTO fluid_session_events SELECT %s,g,jsonb_build_object('_cls','ToolArgsDelta') "
                    "FROM generate_series(0,%s) g", (name, count - 1))


def remaining(connect):
    with connect() as conn:
        cur = conn.cursor()
        cur.execute("SELECT session_id,seq FROM fluid_session_events ORDER BY session_id,seq")
        return [(r["session_id"], r["seq"]) for r in cur.fetchall()]


def counting_get_db(open_connection, counts, fail=None):
    """A checkout whose cursor counts SELECT/DELETE range statements and can
    inject a failure into a chosen one (``fail(kind, n) -> bool``)."""
    class Cursor(RealDictCursor):
        def execute(self, query, params=None):
            text = str(query)
            kind = ("select" if text.startswith("SELECT seq FROM fluid_session_events")
                    else "delete" if text.startswith("DELETE ") else None)
            if kind:
                counts[kind] += 1
                if fail is not None and fail(kind, counts[kind]):
                    raise psycopg2.OperationalError(f"injected {kind} failure")
            return super().execute(query, params)

    @contextmanager
    def connect():
        conn = open_connection()
        conn.cursor_factory = Cursor
        try:
            with conn:
                yield conn
            # The connection must be usable (not in an aborted transaction).
            check = conn.cursor()
            check.execute("SELECT 1 AS ok")
            assert check.fetchone()["ok"] == 1
            conn.rollback()
        finally:
            conn.close()
    return connect


def test_blocked_middle_range_lets_later_ranges_progress_and_retries(pg, monkeypatch, caplog):
    """#1335: a range whose DELETE always times out must not stall the rest of its session."""
    connect, open_connection = pg
    seed(connect, "a", 8)
    seed(connect, "b", 2)
    monkeypatch.setattr(fluid_events, "set_timeout", short_timeout)
    blocker = open_connection()
    try:
        blocker.cursor().execute("SELECT seq FROM fluid_session_events WHERE session_id='a' AND seq=2 FOR UPDATE")
        # Ranges [0,1], [4,5], [6,7] of "a" and all of "b" commit; [2,3] is skipped.
        with pytest.raises(RuntimeError, match=r"1 session.*pruned 8 rows.*will retry"):
            fluid_events.prune_fluid_delta_events()
        assert remaining(connect) == [("a", 2), ("a", 3)]
        assert "skipping to the next range" in caplog.text
        # The lock persists across passes: the same range is retried, reported, kept.
        with pytest.raises(RuntimeError, match=r"1 session.*pruned 0 rows"):
            fluid_events.prune_fluid_delta_events()
        assert remaining(connect) == [("a", 2), ("a", 3)]
    finally:
        blocker.rollback()
        blocker.close()
    assert fluid_events.prune_fluid_delta_events() == 2
    assert remaining(connect) == []


def test_failed_range_select_stops_session_without_reusing_stale_high_key(pg, monkeypatch):
    connect, open_connection = pg
    seed(connect, "a", 6)
    counts = {"select": 0, "delete": 0}
    # The first range of "a" commits (high key 1); its second SELECT fails.
    monkeypatch.setattr(retention, "get_db", counting_get_db(
        open_connection, counts, fail=lambda kind, n: kind == "select" and n == 2))
    with pytest.raises(RuntimeError, match=r"1 session.*pruned 2 rows"):
        fluid_events.prune_fluid_delta_events()
    # No guess past the failed selection: nothing after it was touched this pass.
    assert counts == {"select": 2, "delete": 1}
    assert remaining(connect) == [("a", s) for s in range(2, 6)]
    monkeypatch.setattr(retention, "get_db", connect)
    assert fluid_events.prune_fluid_delta_events() == 4


def test_every_delete_failing_is_bounded_per_session(pg, monkeypatch):
    connect, open_connection = pg
    seed(connect, "a", 40)
    seed(connect, "b", 2)
    counts = {"select": 0, "delete": 0}
    monkeypatch.setattr(retention, "get_db", counting_get_db(
        open_connection, counts, fail=lambda kind, n: kind == "delete" and n <= 100))
    with pytest.raises(RuntimeError, match=r"2 session.*pruned 0 rows"):
        fluid_events.prune_fluid_delta_events()
    # Each session stops after the consecutive-failure bound, not 20 timeouts.
    bound = fluid_events.MAX_CONSECUTIVE_FAILED_RANGES
    assert counts["delete"] == bound + 1  # "a" hits the bound; "b" has one range.
    assert len(remaining(connect)) == 42


def test_stop_after_skipped_range_still_reports_the_session_failed(pg, monkeypatch):
    connect, open_connection = pg
    seed(connect, "a", 6)
    counts = {"select": 0, "delete": 0}
    stopped = threading.Event()

    def fail_second_delete_then_stop(kind, n):
        if kind == "delete" and n == 2:
            stopped.set()
            return True
        return False

    monkeypatch.setattr(retention, "get_db", counting_get_db(
        open_connection, counts, fail=fail_second_delete_then_stop))
    with pytest.raises(RuntimeError, match=r"1 session.*pruned 2 rows"):
        fluid_events.prune_fluid_delta_events(stop=stopped)
    assert counts == {"select": 2, "delete": 2}  # Nothing ran after the stop.
    assert remaining(connect) == [("a", s) for s in range(2, 6)]


def test_delete_rechecks_idle_and_stop_is_immediate(pg, monkeypatch):
    connect, _ = pg
    seed(connect, "a")
    original = fluid_events.set_timeout
    calls = 0

    def refresh_between_selection_and_delete(cur):
        nonlocal calls
        original(cur)
        calls += 1
        if calls == 2:
            with connect() as writer:
                writer.cursor().execute("UPDATE sessions SET updated_at=now() WHERE id='a'")

    monkeypatch.setattr(fluid_events, "set_timeout", refresh_between_selection_and_delete)
    assert fluid_events.prune_fluid_delta_events() == 0
    stopped = threading.Event()
    stopped.set()
    before = calls
    assert fluid_events.prune_fluid_delta_events(stop=stopped) == 0
    assert calls == before


@pytest.mark.parametrize("released", [True, False])
def test_statistics_of_a_locked_table_are_waited_for_and_never_cost_the_others_theirs(pg, monkeypatch, released):
    connect, open_connection = pg
    with connect() as conn:
        for table in ("unlocked", "locked"):
            conn.cursor().execute(f"DROP TABLE IF EXISTS {table}")
            conn.cursor().execute(f"CREATE TABLE {table} AS SELECT generate_series(1,500) AS x")
    monkeypatch.setattr(database, "get_db", connect)
    monkeypatch.setattr(database, "get_connection", open_connection)
    monkeypatch.setattr(database, "exempt_from_start_pressure", lambda conn: None)
    monkeypatch.setattr(retention, "mutate_batches", lambda *a, **k: 0)
    monkeypatch.setattr(database, "_prune_notifications_cap", lambda *a, **k: 0)
    monkeypatch.setattr(table_rebuild, "run_pass", lambda **k: {"result": "nothing to do"})
    monkeypatch.setattr(database, "analyze_timeouts", lambda cursor: cursor.execute(
        f"SET LOCAL lock_timeout = '{30 if released else 1}s'"))
    holder = open_connection()
    holder.cursor().execute("LOCK TABLE locked IN SHARE UPDATE EXCLUSIVE MODE")
    blocked = []

    def release_when_analyze_waits() -> None:
        probe, deadline = open_connection(), time.monotonic() + 25
        probe.autocommit = True
        with contextlib.closing(probe), probe.cursor() as cur:
            while not blocked and time.monotonic() < deadline:
                cur.execute("SELECT query FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))",
                            (holder.info.backend_pid,))
                blocked.extend(row["query"] for row in cur.fetchall())
                time.sleep(0.02)
        holder.rollback()

    release = threading.Thread(target=release_when_analyze_waits)
    if released:
        release.start()
    try:
        result = database.run_database_maintenance()
    finally:
        if released:
            release.join(30)
        holder.close()
    assert blocked == (["ANALYZE"] if released else [])
    assert result["vacuum"] == "ok" and (result["analyze"] == "ok") is released
    with connect() as conn:
        cur = conn.cursor()
        cur.execute("SELECT tablename FROM pg_stats WHERE tablename IN ('locked','unlocked')")
        assert {row["tablename"] for row in cur.fetchall()} == ({"locked", "unlocked"} if released else {"unlocked"})


@pytest.fixture
def vacuumed(pg, monkeypatch):
    """Tables with old rows, small ones around a large one, and which of them a
    VACUUM has been through since."""
    connect, open_connection = pg
    large, small = "vacuumed_large", ["vacuumed_1", "vacuumed_2", "vacuumed_3"]

    def drop():
        for table in (large, *small):
            conn.cursor().execute(f"DROP TABLE IF EXISTS {table}")

    with connect() as conn:
        drop()
        for table in (small[0], large, *small[1:]):  # one row on each page
            conn.cursor().execute(f"CREATE TABLE {table} (x text) WITH (fillfactor = 10, autovacuum_enabled = off)")
            conn.cursor().execute(f"INSERT INTO {table} SELECT repeat('x', 900) FROM generate_series(1, %s)",
                                  (6000 if table == large else 20,))
    with connect() as conn:
        for table in (large, *small):
            conn.cursor().execute(f"DELETE FROM {table}")
    monkeypatch.setattr(database, "get_db", connect)
    monkeypatch.setattr(database, "exempt_from_start_pressure", lambda conn: None)
    monkeypatch.setattr(retention, "mutate_batches", lambda *a, **k: 0)
    monkeypatch.setattr(database, "_prune_notifications_cap", lambda *a, **k: 0)
    monkeypatch.setattr(table_rebuild, "run_pass", lambda **k: {"result": "nothing to do"})

    def run(cursor_factory=RealDictCursor, **kwargs):
        def connection():
            conn = open_connection()
            conn.cursor_factory = cursor_factory
            return conn
        monkeypatch.setattr(database, "get_connection", connection)
        result = database.run_database_maintenance(**kwargs)["vacuum"]
        with connect() as conn:
            cur = conn.cursor()
            cur.execute("SELECT relname FROM pg_stat_user_tables WHERE last_vacuum IS NOT NULL AND relname = ANY(%s)",
                        ([large, *small],))
            return result, {row["relname"] for row in cur.fetchall()}

    yield large, set(small), run
    with connect() as conn:
        drop()


def test_what_a_retention_batch_changes_goes_to_the_disk_soon(pg):
    with pg[0]() as conn:
        cur = conn.cursor()
        for expected in ("256kB", "0"):  # for its transaction only
            if expected != "0":
                retention.set_timeout(cur)
            cur.execute("SELECT current_setting('backend_flush_after') AS flush")
            assert cur.fetchone()["flush"] == expected
            conn.commit()


def test_a_table_over_its_time_limit_costs_no_other_table_its_turn(vacuumed):
    large, small, run = vacuumed

    class ShortLimit(RealDictCursor):
        def execute(self, query, params=None):
            # The large table takes 3 seconds then, and the others next to nothing.
            query = {"SET statement_timeout": "SET statement_timeout = '1s'",
                     "SET vacuum_cost_delay": "SET vacuum_cost_delay = '100ms'"}.get(str(query).split(" =")[0], query)
            return super().execute(query, params)

    result, done = run(ShortLimit)
    assert done == small
    assert result.startswith("error: ") and large in result and not any(table in result for table in small)
    result, done = run()
    assert result == "ok" and done == {large, *small}


def test_an_app_stop_ends_the_cleaning_between_two_tables(vacuumed):
    large, small, run = vacuumed
    stop, started = threading.Event(), []

    class Stopping(RealDictCursor):
        def execute(self, query, params=None):
            if str(query).startswith("VACUUM"):
                started.append(query)
                stop.set()
            return super().execute(query, params)

    _, done = run(Stopping, stop=stop)
    assert len(started) == 1 and large not in done


@pytest.mark.parametrize("streaming", [True, False])
def test_plain_vacuum_during_streaming_restores_connection(pg, monkeypatch, streaming):
    connect, open_connection = pg
    seed(connect, "a")

    def samplings():
        with connect() as conn:
            cur = conn.cursor()
            cur.execute("SELECT analyze_count FROM pg_stat_user_tables WHERE relid='fluid_session_events'::regclass")
            return cur.fetchone()["analyze_count"]

    def pace(cur):
        cur.execute("SELECT current_setting('vacuum_cost_delay') AS pace, current_setting('vacuum_cost_limit') AS step, "
                    "current_setting('backend_flush_after') AS flush")
        return tuple(cur.fetchone().values())

    sampled, paces = samplings(), []
    queries, returned = [], []

    class Cursor(RealDictCursor):
        def execute(self, query, params=None):
            queries.append(str(query))
            if str(query).startswith("VACUUM"):
                paces.append(pace(super()))
            return super().execute(query, params)

    vacuum_connection = open_connection()
    vacuum_connection.cursor_factory = Cursor
    def analyze_timeouts(cur):
        sql_timeouts.analyze_timeouts(cur)
        assert pace(cur) == ("2ms", "200", "256kB")
        analyzed.append(cur)

    analyzed = []
    monkeypatch.setattr(database, "analyze_timeouts", analyze_timeouts)
    # No process-global pool or production database is consulted by this test.
    monkeypatch.setattr(database, "get_db", connect)
    monkeypatch.setattr(database, "get_connection", lambda: vacuum_connection)
    monkeypatch.setattr(database, "exempt_from_start_pressure", lambda conn: None)
    def close(conn):
        returned.append(conn.autocommit)
        cur = conn.cursor()
        cur.execute("SHOW statement_timeout")
        assert cur.fetchone()["statement_timeout"] == "30s"
        conn.rollback()
        conn.close()
    monkeypatch.setattr(base, "_close_connection", close)
    monkeypatch.setattr(retention, "mutate_batches", lambda *a, **k: 0)
    monkeypatch.setattr(database, "_prune_notifications_cap", lambda *a, **k: 0)
    monkeypatch.setattr(fluid_events, "maintain_fluid_event_log",
                        lambda *a, **k: {"pruned": 0, "compacted": 0})
    monkeypatch.setattr(session_events, "compact_idle_session_deltas", lambda **k: {"rows": 0})
    # These have connections of their own; the one asked about here is the VACUUM's.
    monkeypatch.setattr(session_event_packing, "run_pass", lambda **k: "waiting")
    monkeypatch.setattr(table_rebuild, "run_pass", lambda **k: {"result": "nothing to do"})
    writer = open_connection()
    try:
        writer.cursor().execute("UPDATE fluid_session_events SET event=event WHERE seq=0")
        result = database.run_database_maintenance(skip_vacuum=streaming)
        assert result["vacuum"] == "ok"
        assert returned == [False]
        assert analyzed and set(paces) == {("5ms", "200", "256kB")}
        vacuum = next(q for q in queries if q.startswith("VACUUM") and "fluid_session_events" in q)
        assert "TRUNCATE FALSE" in vacuum and "SKIP_LOCKED" in vacuum and "PARALLEL 0" in vacuum
        assert samplings() == sampled + 1  # reading the tables twice for it costs about 1 GB
        assert "FULL" not in vacuum
        writer.commit()
    finally:
        writer.close()


@pytest.mark.parametrize("failure", [
    "autocommit_on", "cursor", "budget_set", "worker_set", "vacuum", "worker_reset",
    "autocommit_off", "budget_restore",
])
def test_vacuum_failure_never_uses_released_analyze_cursor(pg, cluster, monkeypatch, failure):
    _, open_connection = pg
    state = {"released": False, "armed": False}
    late_analyze_sql, checked_out = [], []

    class AnalyzeCursor(RealDictCursor):
        def execute(self, query, params=None):
            if state["released"]:
                late_analyze_sql.append(str(query))
            return super().execute(query, params)

    analyze_conn = open_connection()
    analyze_conn.cursor_factory = AnalyzeCursor

    @contextmanager
    def analyze_checkout():
        try:
            with analyze_conn:
                yield analyze_conn
        finally:
            state["released"] = True  # A real pool could lend it to someone else now.

    class FaultCursor(RealDictCursor):
        def execute(self, query, params=None):
            triggers = {"budget_set": "SET lock_timeout",
                        "worker_set": "SET max_parallel_maintenance_workers",
                        "vacuum": "VACUUM", "worker_reset": "RESET max_parallel_maintenance_workers",
                        "budget_restore": "SELECT set_config('statement_timeout'"}
            if state["armed"] and str(query).startswith(triggers.get(failure, "never")):
                raise psycopg2.OperationalError("injected " + failure)
            return super().execute(query, params)

    class FaultConnection(psycopg2.extensions.connection):
        def __setattr__(self, name, value):
            if state["armed"] and name == "autocommit" and (
                (failure == "autocommit_on" and value is True)
                or (failure == "autocommit_off" and value is False)
            ):
                raise psycopg2.OperationalError("injected " + failure)
            super().__setattr__(name, value)

        def cursor(self, *args, **kwargs):
            if state["armed"] and failure == "cursor":
                raise psycopg2.OperationalError("injected cursor")
            return super().cursor(*args, **kwargs)

    pool = base._RetainingThreadedConnectionPool(
        1, 1, reserved=0, host="127.0.0.1", port=cluster["port"], user=cluster["user"],
        password=cluster["password"], dbname=cluster["database"],
        connection_factory=FaultConnection, cursor_factory=FaultCursor,  # an install with a pace of its own
        options="-c statement_timeout=30s -c lock_timeout=30s -c vacuum_cost_delay=1ms -c vacuum_cost_limit=50 "
                "-c backend_flush_after=64kB",
    )

    def vacuum_checkout():
        conn = pool.getconn()
        checked_out.append(conn)
        state["armed"] = True
        return conn

    monkeypatch.setattr(base, "_pg_pool", pool)  # Exercise the real slot-release helper.
    monkeypatch.setattr(database, "get_db", analyze_checkout)
    monkeypatch.setattr(database, "get_connection", vacuum_checkout)
    monkeypatch.setattr(database, "exempt_from_start_pressure", lambda conn: None)
    monkeypatch.setattr(retention, "mutate_batches", lambda *a, **k: 0)
    monkeypatch.setattr(database, "_prune_notifications_cap", lambda *a, **k: 0)
    monkeypatch.setattr(fluid_events, "maintain_fluid_event_log",
                        lambda *a, **k: {"pruned": 0, "compacted": 0})
    monkeypatch.setattr(session_events, "compact_idle_session_deltas", lambda **k: {"rows": 0})
    try:
        result = database.run_database_maintenance(skip_vacuum=True)
        assert result["analyze"] == "ok"
        assert state["released"] and not late_analyze_sql
        assert not pool._used and not pool._rused and not pool._returning
        conn = checked_out[0]
        discard = failure not in ("budget_set", "worker_set", "vacuum")
        assert bool(conn.closed) is discard
        state["armed"] = False
        if not discard:
            assert conn.autocommit is False
            cur = conn.cursor()
            cur.execute("SELECT current_setting('statement_timeout') AS statement, "
                        "current_setting('lock_timeout') AS lock, "
                        "current_setting('vacuum_cost_delay') AS pace, "
                        "current_setting('vacuum_cost_limit') AS step, "
                        "current_setting('backend_flush_after') AS flush, "
                        "current_setting('max_parallel_maintenance_workers') AS workers")
            assert cur.fetchone() == {"statement": "30s", "lock": "30s", "pace": "1ms", "step": "50",
                                      "flush": "64kB", "workers": "2"}
            conn.rollback()
    finally:
        state["armed"] = False
        analyze_conn.close()
        pool.closeall()
