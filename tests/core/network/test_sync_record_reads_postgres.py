"""The scanner's recurring reads: same answers as before, few table pages.

A worker with a long history re-read hundreds of MB of ``sync_records`` and of
the ``session_events`` index on every pass, which kept gigabytes of page cache
active. The page tests count the blocks PostgreSQL 16 really touches.
Only hosts without server binaries skip; no configured database is consulted.
"""
import itertools
import json
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import psycopg2
import pytest
from psycopg2.extras import RealDictCursor

from app.db import base, database, session_events as events_db, sync_record_index, turns
from app.db import network as store
from app.db.schema_postgres import create_postgres_schema
from app.network import catalog, engine
from tests.core.network.harness import converge, join
from tests.db.schema_lifecycle_helpers import pg16_bindir, pg_connect, private_postgres

ME, PEER, INSTANCE = "device-me", "device-peer", "this-install"


@pytest.fixture(scope="module")
def private_cluster(tmp_path_factory):
    bindir = pg16_bindir()
    if bindir is None:
        pytest.skip("page-read tests require PostgreSQL 16 server binaries")
    with private_postgres(bindir, tmp_path_factory.mktemp("sync-reads-pg")) as descriptor:
        yield descriptor


@pytest.fixture
def pg(private_cluster, monkeypatch):
    """A fresh application schema behind the app's own ``get_db``."""
    schema = "sync_reads_" + uuid4().hex
    with closing(pg_connect(private_cluster)) as admin:
        admin.cursor().execute("CREATE SCHEMA " + schema)

    def connect():
        conn = pg_connect(private_cluster)
        conn.cursor().execute("SET search_path TO " + schema)
        conn.autocommit = False
        return base._PgDictConnection(conn)

    try:
        with closing(connect()) as conn:
            create_postgres_schema(conn.cursor())
            conn.commit()
        monkeypatch.setattr(base, "get_connection", connect)
        monkeypatch.setattr(database, "get_connection", connect)
        monkeypatch.setattr(base, "_close_connection", lambda conn: conn.close())
        monkeypatch.setattr(catalog, "_my_instance_id", lambda: INSTANCE)
        yield connect
    finally:
        with closing(pg_connect(private_cluster)) as admin:
            admin.cursor().execute("DROP SCHEMA " + schema + " CASCADE")


@contextmanager
def autocommit(connect):
    with closing(connect()) as conn:
        conn._conn.autocommit = True
        yield conn.cursor()


def blocks(cursor, sql, params=()):
    """(shared blocks touched, plan text) of one statement."""
    cursor.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, params)
    plan = cursor.fetchone()["QUERY PLAN"][0]["Plan"]
    return plan["Shared Hit Blocks"] + plan["Shared Read Blocks"], json.dumps(plan)


def statements(cursor, call):
    """The SELECTs ``call(cursor)`` sends, with their parameters inlined."""
    seen = []

    class Recording(RealDictCursor):
        def execute(self, sql, params=None):
            super().execute(sql, params)
            seen.append(self.query.decode())

    with cursor.connection.cursor(cursor_factory=Recording) as recording:
        call(recording)
    return seen


# ---------------------------------------------------------------------------
# Same answers
# ---------------------------------------------------------------------------

def previous_owned_session_ids(cursor, device_id, *, recent_only, include_held=False,
                               unpublished_only=False, session_ids=None, published_tails=False):
    """The query this replaced, kept verbatim as the oracle."""
    sql = ("SELECT id, updated_at, is_worker FROM sessions "
           "WHERE (owner_device_id = %s OR (owner_device_id IS NULL AND instance_id = %s))")
    params = [device_id, INSTANCE]
    if include_held:
        sql = ("SELECT s.id, s.updated_at, s.is_worker FROM sessions s "
               "LEFT JOIN sync_records r ON r.collection = 'sessions' AND r.record_id = s.id "
               "WHERE (s.owner_device_id = %s OR (s.owner_device_id IS NULL AND s.instance_id = %s) "
               "OR (s.owner_device_id IS NOT NULL AND s.owner_device_id <> %s AND s.instance_id IS NOT NULL "
               "AND (r.origin_device_id IS NULL OR r.origin_device_id = %s)))")
        params = [device_id, INSTANCE, device_id, device_id]
    if session_ids is not None:
        if not session_ids:
            return []
        sql += f" AND {'s.id' if include_held else 'id'} IN ({', '.join(['%s'] * len(session_ids))})"
        params.extend(session_ids)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=catalog.HISTORY_DAYS)).isoformat() if recent_only else None
    tails = cutoff is not None and unpublished_only and published_tails
    if cutoff is not None and not tails:
        column = "s.updated_at" if include_held else "updated_at"
        sql += f" AND ({column} >= %s OR {column} IS NULL)"
        params.append(cutoff)
    if unpublished_only:
        recent = ""
        if tails:
            recent = "(owned.updated_at >= %s OR owned.updated_at IS NULL OR c.published_seq > 0) AND "
            params.append(cutoff)
        sql = (f"SELECT owned.id FROM ({sql}) owned "
               "LEFT JOIN network_catalog_cursors c ON c.session_id = owned.id "
               f"WHERE {recent}(c.published_seq IS NULL OR c.published_seq = 0 OR EXISTS ("
               "SELECT 1 FROM session_events e WHERE e.session_id = owned.id AND e.seq > c.published_seq)) "
               "ORDER BY COALESCE(owned.is_worker, FALSE), owned.updated_at DESC, owned.id")
    cursor.execute(sql, tuple(params))
    return [r["id"] for r in cursor.fetchall()]


def previous_backlog(cursor):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=catalog.HISTORY_DAYS)).isoformat()
    cursor.execute("""
        SELECT 1 FROM sessions s
        LEFT JOIN network_catalog_cursors c ON c.session_id = s.id
        WHERE (s.owner_device_id = %s OR (s.owner_device_id IS NULL AND s.instance_id = %s))
            AND (s.updated_at >= %s OR s.updated_at IS NULL)
            AND EXISTS (SELECT 1 FROM session_events e WHERE e.session_id = s.id
                AND e.seq > COALESCE(c.published_seq, 0))
        LIMIT 1
    """, (ME, INSTANCE, cutoff))
    return cursor.fetchone() is not None


OWNERS = ((ME, INSTANCE), (ME, None), (None, INSTANCE), (None, None), (None, "other"), (PEER, INSTANCE),
          (PEER, "other"), (PEER, None))
RECORDS = (None, (ME, False), (PEER, False), (ME, True), (PEER, True))
# (published cursor, counter, log seqs): never published, a cleared stream (its
# cursor and counter are gone, or restarted), up to date, new events, a cursor
# ahead of a log that lost its tail, a counter ahead of a merged tail, a log
# from before counters, and a counter an old import left behind its log.
LOGS = ((1, 1, (1, 2, 3)), (1, 0, (1, 2, 3)), (None, None, ()), (None, 3, (1, 2, 3)), (0, 2, (1, 2)), (0, None, ()), (3, 3, (1, 2, 3)), (2, 3, (1, 2, 3)),
        (3, 1, (1,)), (3, 5, (1, 2, 3)), (3, 5, (1, 5)), (2, None, (1, 2, 3)), (3, None, (1, 2, 3)), (3, 0, ()))
AGES = (1, 400, None)


def seed_every_shape(cursor):
    rng, now, ids = random.Random(4), datetime.now(timezone.utc), []
    for number, ((owner, instance), record, (published, counter, seqs), age) in enumerate(
            itertools.product(OWNERS, RECORDS, LOGS, AGES)):
        sid = f"s-{number:04d}"
        ids.append(sid)
        cursor.execute(
            "INSERT INTO sessions (id, owner_device_id, instance_id, is_worker, updated_at) VALUES (%s,%s,%s,%s,%s)",
            (sid, owner, instance, rng.choice((True, False, None)),
             None if age is None else now - timedelta(days=age, minutes=rng.randrange(50))))
        if record is not None:
            store.put_record(cursor, "sessions", sid, clock=number, origin_device_id=record[0],
                             content_hash=f"h{number}", deleted=record[1])
        if published is not None:
            store.set_catalog_cursor(cursor, sid, published)
        if counter is not None:
            cursor.execute("INSERT INTO session_event_counters (session_id, next_seq) VALUES (%s,%s)", (sid, counter))
        for seq in seqs:
            cursor.execute("INSERT INTO session_events (id, session_id, seq, event_type, payload) "
                           "VALUES (%s,%s,%s,'message.user','{}')", (f"{sid}-{seq}", sid, seq))
    return ids


def test_owned_and_unpublished_sessions_match_the_previous_queries(pg):
    with closing(pg()) as conn:
        cursor = conn.cursor()
        ids = seed_every_shape(cursor)
        picked = random.Random(5).sample(ids, 200) + ["missing"]
        conn.commit()
        answers = set()
        for known in (False, True):  # every log, then only those the counters leave
            if known:
                catalog._find_lagging_counters()
                assert 0 < len(catalog._lagging_counters) < len(ids) / 2
            for recent, held, unpublished, tails, among in itertools.product(
                    (True, False), (True, False), (True, False), (True, False), (None, picked, [])):
                options = dict(recent_only=recent, include_held=held, unpublished_only=unpublished,
                               published_tails=tails, session_ids=among)
                old = previous_owned_session_ids(cursor, ME, **options)
                new = catalog._owned_session_ids(cursor, ME, **options)
                if not unpublished:  # only the unpublished form promises an order
                    old, new = sorted(old), sorted(new)
                assert new == old, (known, options)
                answers.add(tuple(new))
        assert len(answers) > 10  # the options really select different sessions


def test_backlog_answer_matches_the_previous_query(pg, monkeypatch):
    ctx = SimpleNamespace(device_id=ME, bootstrap_state=engine.BOOTSTRAP_READY)
    answers = []
    with closing(pg()) as conn:
        cursor = conn.cursor()
        for owner, (published, counter, seqs), age in itertools.product(OWNERS, LOGS, AGES):
            for table in ("session_events", "session_event_counters", "network_catalog_cursors", "sessions"):
                cursor.execute(f"DELETE FROM {table}")
            cursor.execute("INSERT INTO sessions (id, owner_device_id, instance_id, updated_at) VALUES ('s',%s,%s,%s)",
                           (*owner, None if age is None else datetime.now(timezone.utc) - timedelta(days=age)))
            if published is not None:
                store.set_catalog_cursor(cursor, "s", published)
            if counter is not None:
                cursor.execute("INSERT INTO session_event_counters (session_id, next_seq) VALUES ('s',%s)", (counter,))
            for seq in seqs:
                cursor.execute("INSERT INTO session_events (id, session_id, seq, event_type, payload) "
                               "VALUES (%s,'s',%s,'message.user','{}')", (f"s-{seq}", seq))
            expected = previous_backlog(cursor)
            conn.commit()
            shape = (owner, published, counter, seqs, age)
            monkeypatch.setattr(catalog, "_lagging_counters", None)
            assert catalog.has_events_backlog(ctx=ctx) is expected, shape
            catalog._find_lagging_counters()
            assert catalog._lagging_counters is not None
            assert catalog.has_events_backlog(ctx=ctx) is expected, shape
            answers.append(expected)
    assert 10 < sum(answers) < len(answers) - 10


def assert_counters_reach_the_log(worker):
    """What lets the probe skip the log: no session's highest seq is past its counter, or has none."""
    behind = worker.sql("SELECT h.session_id, h.top, k.next_seq FROM (SELECT session_id, MAX(seq) AS top "
                        "FROM session_events GROUP BY session_id) h LEFT JOIN session_event_counters k "
                        "ON k.session_id = h.session_id WHERE k.next_seq IS NULL OR k.next_seq < h.top")
    assert behind == []


MESSAGE = {"type": "message.user", "payload": {"type": "message.user", "content": "hi"}}


def leave_counter_behind(worker, sid, counter, first=2, last=3):
    """What the old import script left: rows past the cursor, the counter not raised (None: no row)."""
    for seq in range(first, last + 1):
        worker.sql("INSERT INTO session_events (id, session_id, seq, event_type, payload) "
                   "VALUES (?, ?, ?, 'message.user', '{\"type\": \"message.user\", \"content\": \"old\"}')",
                   (f"{sid}-{seq}", sid, seq))
    worker.sql("DELETE FROM session_event_counters WHERE session_id = ?", (sid,))
    if counter is not None:
        worker.sql("INSERT INTO session_event_counters (session_id, next_seq) VALUES (?, ?)", (sid, counter))
    worker.raw.commit()


@pytest.mark.parametrize("counter", [1, 0, None])
def test_events_an_old_import_hid_reach_the_other_worker_after_an_upgrade(workers, monkeypatch, counter):
    from app.db.session_locks import lock_session_runtime
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Upgrade")
        for sid in ("chat", "ahead"):
            database.create_session(session_id=sid, profile_id="default", project_id=None, title=sid)
            events_db.append_events(sid, [MESSAGE])
    join(a, b)
    with a.active():
        engine.scan_all(strict=True)
    converge([a, b])
    leave_counter_behind(a, "chat", counter)
    a.sql("UPDATE session_event_counters SET next_seq = 9 WHERE session_id = 'ahead'")
    a.raw.commit()

    monkeypatch.setattr(catalog, "_lagging_counters", None)  # the upgraded app starts
    with a.active():
        catalog._find_lagging_counters()
        assert catalog._lagging_counters == ("chat",)
        with base.get_db() as conn:  # a run's lock turns a missing counter into zero
            lock_session_runtime(conn.cursor(), "chat")
        assert catalog.has_events_backlog() is True
        engine.scan_all(strict=True)
        assert catalog.has_events_backlog() is False
    converge([a, b])
    assert [r["seq"] for r in b.sql("SELECT seq FROM session_events WHERE session_id = 'chat' ORDER BY seq")] == [1, 2, 3]
    counters = {r["session_id"]: r["next_seq"] for r in a.sql("SELECT * FROM session_event_counters")}
    assert counters == {"chat": counter or 0, "ahead": 9}  # nothing was written


def test_the_probes_stay_exact_while_the_counters_cannot_be_checked(workers, monkeypatch):
    worker = workers("a")
    with worker.active():
        engine.create_network("Exact")
        database.create_session(session_id="chat", profile_id="default", project_id=None, title="chat")
        events_db.append_events("chat", [MESSAGE])
        engine.scan_all(strict=True)
        assert catalog.has_events_backlog() is False
        leave_counter_behind(worker, "chat", 1)
        monkeypatch.setattr(catalog, "_lagging_counters", None)
        with monkeypatch.context() as patch:
            failing = Mock(side_effect=RuntimeError("timed out"))
            patch.setattr(catalog, "get_db", failing)
            for _pass in range(3):
                catalog._find_lagging_counters()
            assert failing.call_count == 1  # the next passes do not repeat it
        assert catalog._lagging_counters is None and catalog.has_events_backlog() is True
        monkeypatch.setattr(catalog, "_lagging_retry_at", time.monotonic())
        catalog._find_lagging_counters()
        assert catalog._lagging_counters == ("chat",) and catalog.has_events_backlog() is True


@contextmanager
def network_on(pg, workers):
    """A one-worker network whose app connections all go to the PostgreSQL schema."""
    with workers("reader").active(), pytest.MonkeyPatch.context() as patch:
        for module, name, value in ((base, "get_connection", pg), (database, "get_connection", pg),
                                    (base, "_close_connection", lambda conn: conn.close())):
            patch.setattr(module, name, value)
        engine.create_network("Reads")
        yield patch


@pytest.mark.parametrize("remove", [database.clear_session_conversation, database.delete_session])
def test_a_chat_cleared_or_deleted_while_the_counters_are_read_stays_so(pg, workers, remove):
    gone, commit = threading.Event(), threading.Event()

    class HeldCommit(base._PgDictConnection):
        def commit(self):
            cursor = self.cursor()
            cursor.execute("SELECT 1 FROM session_events WHERE session_id = 'chat'")
            if cursor.fetchone() is None and not gone.is_set():
                gone.set()
                assert commit.wait(20)
            super().commit()

    def connect():
        conn = pg()
        return HeldCommit(conn._conn) if threading.current_thread().name.startswith("remove") else conn

    with network_on(connect, workers), autocommit(pg) as cursor:
        database.create_session(session_id="chat", profile_id=None, project_id=None, title="chat")
        events_db.append_events("chat", [MESSAGE])
        engine.scan_all(strict=True)
        cursor.execute("INSERT INTO session_events (id, session_id, seq, event_type, payload) "
                       "SELECT 'old-' || n, 'chat', n, 'message.user', '{}' FROM generate_series(2, 3) n")
        catalog._lagging_counters = None
        with ThreadPoolExecutor(1, thread_name_prefix="remove") as pool:
            removal = pool.submit(remove, "chat")
            try:
                assert gone.wait(20)
                catalog._find_lagging_counters()  # does not wait for the removal's locks
                assert not removal.done() and catalog._lagging_counters == ("chat",)
                assert catalog._lagging_retry_at == 0.0  # it finished, no lock timed out
            finally:
                commit.set()
            removal.result(timeout=20)
        cursor.execute("SELECT * FROM session_event_counters WHERE session_id = 'chat'")
        assert cursor.fetchall() == []
        cleared = remove is database.clear_session_conversation
        if cleared:  # the stream restarts, and the peers' old rows are retracted
            assert events_db.append_events("chat", [MESSAGE]) == (1, 1)
        engine.scan_all(strict=True)
        cursor.execute("SELECT deleted FROM sync_records WHERE collection = 'sessions' AND record_id = 'chat'")
        assert cursor.fetchone()["deleted"] is not cleared
        assert catalog._owned_session_ids(cursor, engine.context().device_id, recent_only=True,
                                          unpublished_only=True) == []


def test_other_publications_never_wait_for_the_counters(pg, workers):
    """A held counter table: settings still go out, and a named chat's pass leaves the check alone."""
    with network_on(pg, workers):
        database.create_session(session_id="chat", profile_id=None, project_id=None, title="chat")
        database.set_system_setting("default_model", "one")
        with closing(pg()) as holder:
            holder.cursor().execute("LOCK TABLE session_event_counters IN ACCESS EXCLUSIVE MODE")
            assert engine.scan_all(collections={"system_settings"}, include_catalog=False, strict=True) > 0
        assert catalog._lagging_counters is None
        catalog.publish_owned(session_ids=["chat"])
        assert catalog._lagging_counters is None
        catalog.publish_owned()
        assert catalog._lagging_counters == ()


def test_every_transcript_writer_keeps_the_counter_at_the_log_head(workers):
    a, b, late = workers("a"), workers("b"), workers("late")
    delta = {"type": "assistant.text_delta", "payload": {"type": "assistant.text_delta", "content": "x"}}
    message = MESSAGE

    def settle(*network):
        for worker in network:
            with worker.active():
                engine.scan_all(strict=True)
        converge(list(network))
        for worker in network:
            assert_counters_reach_the_log(worker)

    with a.active():
        engine.create_network("Counters")
        for sid in ("chat", "fork"):
            database.create_session(session_id=sid, profile_id="default", project_id=None, title=sid)
        events_db.append_events("chat", [message, *[delta] * 8, message])
        assert events_db.copy_session_events("chat", "fork") == 10
    join(a, b)
    settle(a, b)
    with a.active():
        events_db.compact_session_deltas("chat", keep_tail_events=0)  # merged runs leave seq gaps
        events_db.append_events("chat", [message, delta])
    settle(a, b)
    with a.active():
        database.clear_session_conversation("chat")  # the stream restarts at seq 1
        events_db.append_events("chat", [message, delta])
    settle(a, b)
    join(a, late)  # a state copy, not operations
    settle(a, b, late)
    for worker in (b, late):
        assert [r["seq"] for r in worker.sql("SELECT seq FROM session_events WHERE session_id='chat' ORDER BY seq")] \
            == [1, 2]


@pytest.mark.parametrize("before", ["mirrored", "absent", "imported by the old script"])
@pytest.mark.parametrize("bundled_counter", [True, False])
def test_an_imported_transcript_always_raises_its_counter(workers, before, bundled_counter):
    from scripts import network_migrate
    source, target = workers("source"), workers("target")

    def chat(count):
        database.create_session(session_id="chat", profile_id="default", project_id=None, title="chat")
        events_db.append_events("chat", [MESSAGE] * count)

    with source.active():
        chat(3)
        source.sql("UPDATE sessions SET instance_id = 'lab' WHERE id = 'chat'")
        bundle = network_migrate.export_bundle("lab")
    if not bundled_counter:
        del bundle["tables"]["session_event_counters"]
    with target.active():
        if before == "mirrored":
            chat(1)
        elif before == "imported by the old script":
            network_migrate.import_bundle(bundle)
            leave_counter_behind(target, "chat", 1, first=4, last=3)  # its rows are all there already
        network_migrate.import_bundle(bundle)
        assert_counters_reach_the_log(target)
        assert events_db.append_events("chat", [MESSAGE])[1] == 4


TURNS = (("completed", "end_turn", None), ("completed", "end_turn", ""), ("completed", None, "provider error"),
         ("aborted", "interrupt", None), ("aborted", "provider_error", None), ("aborted", "removed_from_queue", None),
         ("aborted", "stopped", "late error"), ("parked", None, None), ("parked", None, "provider error"),
         ("queued", None, None))


def test_a_catalog_wide_failure_read_matches_the_per_chat_one(pg):
    """Every pair of turns, under no baseline, a passed one and a failed one."""
    with closing(pg()) as conn:
        cursor, ids = conn.cursor(), []
        histories = [(), *((t,) for t in TURNS), *itertools.product(TURNS, TURNS)]
        for number, (history, (failed, order)) in enumerate(itertools.product(
                histories, ((False, None), (True, None), (True, 1), (False, 1), (True, 9)))):
            sid = f"t-{number:04d}"
            ids.append(sid)
            cursor.execute("INSERT INTO sessions (id, outcome_baseline_failed, outcome_baseline_order) "
                           "VALUES (%s,%s,%s)", (sid, failed, order))
            for place, (state, reason, error) in enumerate(history, 1):
                cursor.execute("INSERT INTO turns (id, session_id, state, stop_reason, error, source, prompt, "
                               "insert_order, position) VALUES (%s,%s,%s,%s,%s,'user','p',%s,%s)",
                               (f"{sid}-{place}", sid, state, reason, error, place, 9 - place))
        conn.commit()
    each = {sid for sid, outcome in turns.latest_turn_outcomes(ids).items() if outcome == "failed"}
    assert len(ids) > turns._FAILED_READ_CHUNK and 50 < len(each) < len(ids)
    assert turns.sessions_with_failed_latest_turn(ids) == each
    # Only the ids asked for, whoever else failed.
    some = ids[: turns._FAILED_READ_CHUNK + 1]
    assert turns.sessions_with_failed_latest_turn(some) == each.intersection(some)


# ---------------------------------------------------------------------------
# Few pages
# ---------------------------------------------------------------------------

CATALOG_ROWS = 1500
EVENT_ROWS = 60_000


def seed_scattered_records(cursor):
    """The live shape: catalog rows one or two to a page among transcript rows."""
    cursor.execute("""
        INSERT INTO sync_records (collection, record_id, clock, origin_device_id, content_hash, deleted)
        SELECT CASE WHEN n %% %(every)s = 0 THEN 'sessions' WHEN n %% %(every)s = 1 THEN 'session_runtime'
                    ELSE 'session_events' END,
               'record-' || n, n, CASE WHEN n %% 3 = 0 THEN %(peer)s ELSE %(me)s END, md5(n::text) || md5('x' || n),
               n %% 7 = 0
        FROM generate_series(1, %(total)s) n""",
                   {"every": EVENT_ROWS // CATALOG_ROWS, "total": EVENT_ROWS, "me": ME, "peer": PEER})


def test_a_whole_collection_is_read_from_the_index_with_the_same_versions(pg):
    with autocommit(pg) as cursor:
        seed_scattered_records(cursor)
        cursor.execute("VACUUM ANALYZE sync_records")
        cursor.execute("SELECT * FROM sync_records WHERE collection = 'sessions'")
        full = {r["record_id"]: dict(r) for r in cursor.fetchall()}
        assert len(full) == CATALOG_ROWS and any(r["deleted"] for r in full.values())
        wanted = {rid: {k: r[k] for k in ("record_id", "origin_device_id", "content_hash", "deleted")}
                  for rid, r in full.items()}
        before = {rid: dict(r) for rid, r in store.records_for_collection(cursor, "sessions").items()}
        cursor.execute("SELECT collection, COUNT(*) AS n FROM sync_records WHERE deleted = FALSE GROUP BY collection")
        counts = {r["collection"]: r["n"] for r in cursor.fetchall()}
        assert counts.pop("session_events") > 0  # the transcript's are left out
        assert store.count_records(_conn=engine._CursorConn(cursor)) == counts
        assert before == wanted  # correct while the index is still missing

        assert sync_record_index.run_pass() and sync_record_index.ready()
        assert {rid: dict(r) for rid, r in store.records_for_collection(cursor, "sessions").items()} == wanted
        assert store.count_records(_conn=engine._CursorConn(cursor)) == counts
        sql, = statements(cursor, lambda c: store.count_records(_conn=engine._CursorConn(c)))
        assert blocks(cursor, sql)[0] < 100

        sql, = statements(cursor, lambda c: store.records_for_collection(c, "sessions"))
        used, plan = blocks(cursor, sql)
        assert sync_record_index.INDEX in plan
        # One table page per record or two before (over 1,000); an index page holds dozens.
        assert used < 100, plan

        # A record changed since the last VACUUM costs its page again, not the collection's.
        store.put_record(cursor, "sessions", next(iter(full)), clock=10 ** 6, origin_device_id=ME,
                         content_hash="edited", deleted=False)
        assert store.records_for_collection(cursor, "sessions")[next(iter(full))]["content_hash"] == "edited"
        assert blocks(cursor, sql)[0] < 150

        # The transcript's own versions are never in it.
        events = store.records_for_collection(cursor, "session_events")
        assert len(events) == EVENT_ROWS - 2 * CATALOG_ROWS


SESSIONS = 1500
EVENTS_EACH = 40


def seed_published_sessions(cursor):
    cursor.execute("INSERT INTO sessions (id, owner_device_id, instance_id, updated_at) "
                   "SELECT 's-' || n, CASE WHEN n %% 4 = 0 THEN %s ELSE %s END, %s, NOW() "
                   "FROM generate_series(1, %s) n", (PEER, ME, INSTANCE, SESSIONS))
    cursor.execute("INSERT INTO session_events (id, session_id, seq, event_type, payload) "
                   "SELECT 's-' || n || '-' || q, 's-' || n, q, 'message.user', '{}' "
                   "FROM generate_series(1, %s) q, generate_series(1, %s) n", (EVENTS_EACH, SESSIONS))
    for table, column in (("session_event_counters", "next_seq"), ("network_catalog_cursors", "published_seq")):
        cursor.execute(f"INSERT INTO {table} (session_id, {column}) SELECT id, %s FROM sessions", (EVENTS_EACH,))
    cursor.execute("INSERT INTO sync_records (collection, record_id, clock, origin_device_id) "
                   "SELECT 'sessions', id, 1, owner_device_id FROM sessions")
    cursor.execute("VACUUM ANALYZE")


def test_a_quiet_transcript_probe_reads_neither_the_log_nor_the_records(pg):
    probe = dict(recent_only=True, include_held=True, unpublished_only=True)
    with autocommit(pg) as cursor:
        seed_published_sessions(cursor)
        catalog._find_lagging_counters()
        assert catalog._lagging_counters == ()
        cursor.execute("SELECT SUM(relpages) AS n FROM pg_class WHERE oid IN ('sessions'::regclass, "
                       "'session_event_counters'::regclass, 'network_catalog_cursors'::regclass)")
        tables = int(cursor.fetchone()["n"])
        for published_tails in (False, True):
            sql, = statements(cursor, lambda c: catalog._owned_session_ids(
                c, ME, published_tails=published_tails, **probe))
            used, plan = blocks(cursor, sql)
            # One read of each small table; before, at least two index pages per session.
            assert used <= tables + 20 < SESSIONS, plan
        cursor.execute("INSERT INTO session_events (id, session_id, seq, event_type, payload) "
                       "VALUES ('new', 's-1', %s, 'message.user', '{}')", (EVENTS_EACH + 1,))
        cursor.execute("UPDATE session_event_counters SET next_seq = next_seq + 1 WHERE session_id = 's-1'")
        assert catalog._owned_session_ids(cursor, ME, **probe) == ["s-1"]


def test_a_catalog_wide_failure_read_goes_over_the_turns_once(pg):
    """The scanner asks for every idle chat; ranking all their turns read each page many times."""
    chats = 2500
    with autocommit(pg) as cursor:
        cursor.execute("INSERT INTO sessions (id, owner_device_id) SELECT 's-' || n, %s FROM generate_series(1, %s) n",
                       (ME, chats))
        cursor.execute("INSERT INTO turns (id, session_id, state, source, prompt, insert_order, position) "
                       "SELECT 's-' || n || '-' || k, 's-' || n, CASE WHEN n %% 50 = 0 THEN 'aborted' ELSE 'completed' "
                       "END, 'user', repeat('p', 900), k, k FROM generate_series(1, 4) k, generate_series(1, %s) n",
                       (chats,))
        cursor.execute("VACUUM ANALYZE turns, sessions")
        cursor.execute("SELECT SUM(relpages) AS n FROM pg_class WHERE oid IN ('turns'::regclass, 'sessions'::regclass)")
        pages = int(cursor.fetchone()["n"])

        @contextmanager
        def same_connection():
            yield SimpleNamespace(cursor=lambda: recording)

        def read(_recording):
            nonlocal recording
            recording = _recording
            assert turns.sessions_with_failed_latest_turn([f"s-{n}" for n in range(1, chats + 1)]) == {
                f"s-{n}" for n in range(50, chats + 1, 50)}

        recording = None
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(turns, "get_db", same_connection)
            sent = statements(cursor, read)
        # Once over both tables, and the few chats that can have failed.
        assert sum(blocks(cursor, sql)[0] for sql in sent) < 1.5 * pages


def test_every_due_conflict_and_its_kept_bytes_go_without_reading_the_kept_ones(pg, workers, monkeypatch):
    from app.network import blobs
    monkeypatch.setattr(blobs, "KEPT_GRACE_SECONDS", 0)
    now = datetime.now(timezone.utc)
    kept, due = "a" * 64, "b" * 64
    with workers("reader").active(), pytest.MonkeyPatch.context() as patch, autocommit(pg) as cursor:
        for module, name, value in ((base, "get_connection", pg), (database, "get_connection", pg),
                                    (base, "_close_connection", lambda conn: conn.close())):
            patch.setattr(module, name, value)
        network_id = engine.create_network("Expiry").network_id
        cursor.execute("INSERT INTO sync_conflicts (collection, record_id, losing_clock, losing_device_id, "
                       "losing_record, winning_clock, winning_device_id, expires_at) "
                       "SELECT 'sessions', 'r' || n, n, 'd', to_jsonb(repeat(md5(n::text), 10)), n, 'd', "
                       "%s + n * interval '1 minute' FROM generate_series(-20, 8000) n", (now,))
        for digest, expires in ((kept, now + timedelta(days=9)), (due, now - timedelta(days=1))):
            # The newest ids of all: the clock was wrong when the due one was written.
            store.add_conflict(cursor, collection="note_attachments", record_id=digest, losing_clock=1,
                               losing_device_id="d", losing_record={"blob_hash": digest}, winning_clock=2,
                               winning_device_id="d")
            cursor.execute("UPDATE sync_conflicts SET expires_at = %s WHERE record_id = %s", (expires, digest))
            path = blobs._kept_path(digest, network_id)
            path.parent.mkdir(parents=True)
            path.write_bytes(b"bytes")
        cursor.execute("VACUUM ANALYZE sync_conflicts")
        assert sync_record_index.run_pass() and sync_record_index.ready()

        used, plan = blocks(cursor, "SELECT id FROM sync_conflicts WHERE (expires_at <= %s) ORDER BY id LIMIT 5000",
                            (now,))
        assert sync_record_index.CONFLICT_INDEX in plan and used < 50, plan
        assert store.expire_conflicts() == 22
        cursor.execute("SELECT COUNT(*) AS n FROM sync_conflicts WHERE expires_at <= %s", (now,))
        assert cursor.fetchone()["n"] == 0
        assert not blobs._kept_path(due, network_id).exists() and blobs._kept_path(kept, network_id).exists()


def touched(cursor):
    """Blocks of the two transcript-sized tables, their indexes included, read so far."""
    cursor.execute("SELECT relname, COALESCE(heap_blks_hit + heap_blks_read, 0) AS heap, "
                   "COALESCE(idx_blks_hit + idx_blks_read, 0) AS idx FROM pg_statio_user_tables "
                   "WHERE relid IN ('sync_records'::regclass, 'session_events'::regclass)")
    return {f"{r['relname']}.{kind}": int(r[kind]) for r in cursor.fetchall() for kind in ("heap", "idx")}


def test_a_whole_quiet_cycle_does_not_grow_with_the_transcript(pg, workers):
    """Every statement of the recurring sync work, whatever query it comes from."""
    chats, filler = 600, 40_000
    monkeypatch = pytest.MonkeyPatch()
    with workers("reader").active(), monkeypatch.context() as patch:
        patch.setattr(base, "get_connection", pg)
        patch.setattr(database, "get_connection", pg)
        patch.setattr(base, "_close_connection", lambda conn: conn.close())
        engine.create_network("Reads")
        ctx = engine.context()
        with autocommit(pg) as cursor:
            cursor.execute("INSERT INTO sessions (id, owner_device_id, instance_id, title, updated_at) "
                           "SELECT 'chat-' || n, %s, %s, 'Chat', NOW() FROM generate_series(1, %s) n",
                           (ctx.device_id, INSTANCE, chats))
            while engine.scan_all(strict=True):
                pass
            assert catalog._lagging_counters == ()  # the first pass looked

            def grow(first, last):
                """Published transcript rows, between and around the catalog's own."""
                cursor.execute("INSERT INTO session_events (id, session_id, seq, event_type, payload) "
                               "SELECT 'e-' || n, 'chat-' || (1 + n %% %s), n, 'message.user', '{}' "
                               "FROM generate_series(%s, %s) n", (chats, first, last))
                cursor.execute("INSERT INTO sync_records (collection, record_id, clock, origin_device_id, content_hash) "
                               "SELECT 'session_events', 'chat-' || (1 + n %% %s) || '|' || n, n, %s, md5(n::text) "
                               "FROM generate_series(%s, %s) n", (chats, ctx.device_id, first, last))
                for table, column in (("session_event_counters", "next_seq"),
                                      ("network_catalog_cursors", "published_seq")):
                    cursor.execute(f"INSERT INTO {table} (session_id, {column}) SELECT id, %s FROM sessions "
                                   f"ON CONFLICT (session_id) DO UPDATE SET {column} = EXCLUDED.{column}", (last,))
                cursor.execute("VACUUM ANALYZE")

            def cycle():
                before = touched(cursor)
                assert engine.scan_all(strict=True) == 0
                assert catalog.publish_owned(ctx=ctx, session_ids=["chat-1"]) == 0
                assert catalog.has_events_backlog(ctx=ctx) is False
                store.count_records()
                assert store.expire_conflicts() == 0
                after = touched(cursor)
                return {name: after[name] - before[name] for name in after}

            grow(1, filler)
            assert sync_record_index.run_pass()
            small = cycle()
            grow(filler + 1, 4 * filler)
            large = cycle()
            assert sum(large.values()) <= sum(small.values()) + 60, (small, large)
            cursor.execute("SELECT relpages FROM pg_class WHERE oid = 'sync_records'::regclass")
            assert sum(large.values()) < cursor.fetchone()["relpages"] / 4, large
            assert large["session_events.heap"] == 0


# ---------------------------------------------------------------------------
# The online build
# ---------------------------------------------------------------------------

def test_the_build_waits_its_turn_and_repairs_an_interrupted_one(pg, private_cluster):
    from app.db.database import SCHEMA_INIT_LOCK_KEY
    with autocommit(pg) as cursor:
        seed_scattered_records(cursor)
        cursor.execute("SELECT pg_advisory_lock(%s)", (SCHEMA_INIT_LOCK_KEY,))  # startup's own schema pass
        assert sync_record_index.run_pass() is False
        cursor.execute("SELECT pg_advisory_unlock(%s)", (SCHEMA_INIT_LOCK_KEY,))

        # A build that dies while waiting for an open transaction leaves an invalid index behind.
        with closing(pg()) as writer:
            writer.cursor().execute("INSERT INTO sync_records (collection, record_id, clock, origin_device_id) "
                                    "VALUES ('tags', 'open', 1, 'd')")
            cursor.execute("SET statement_timeout = '500ms'")
            with pytest.raises(Exception, match="statement timeout"):
                cursor.execute(sync_record_index._ddl(sync_record_index.INDEX))
            cursor.execute("SET statement_timeout = 0")
            writer.commit()
        cursor.execute("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(%s)", (sync_record_index.INDEX,))
        assert cursor.fetchone()["indisvalid"] is False and not sync_record_index.ready()
        assert store.records_for_collection(cursor, "tags").keys() == {"open"}

        assert sync_record_index.run_pass() and sync_record_index.ready()
        cursor.execute("SELECT to_regclass(%s)::oid AS oid", (sync_record_index.INDEX,))
        built = cursor.fetchone()["oid"]
        assert sync_record_index.run_pass()
        cursor.execute("SELECT to_regclass(%s)::oid AS oid", (sync_record_index.INDEX,))
        assert cursor.fetchone()["oid"] == built  # nothing left to do


def test_changed_records_are_cleaned_up_at_a_fixed_number_of_pages(pg, monkeypatch):
    """VACUUM alone leaves them until 2% of the table, a limit that grows with it."""
    monkeypatch.setattr(sync_record_index, "_next_cleanup", 0.0)
    monkeypatch.setattr(sync_record_index, "_UNMARKED_PAGES_MAX", 10)

    def unmarked(cursor):
        cursor.execute("SELECT relpages - relallvisible AS n FROM pg_class WHERE oid = 'sync_records'::regclass")
        return cursor.fetchone()["n"]

    with autocommit(pg) as cursor:
        seed_scattered_records(cursor)
        cursor.execute("VACUUM ANALYZE sync_records")
        assert sync_record_index.run_pass() and sync_record_index._next_cleanup == 0.0  # nothing to clean

        def change(number):
            cursor.execute("UPDATE sync_records SET content_hash = md5(content_hash) WHERE collection = 'sessions' "
                           "AND record_id IN (SELECT record_id FROM sync_records WHERE collection = 'sessions' "
                           "ORDER BY record_id LIMIT %s)", (number,))
            cursor.execute("VACUUM sync_records")

        change(16)
        assert unmarked(cursor) > 10  # the regular VACUUM went by and left them

        # Another maintenance job holds the table: nothing ran, so the next pass tries again.
        with closing(pg()) as other:
            other.cursor().execute("LOCK TABLE sync_records IN SHARE UPDATE EXCLUSIVE MODE")
            assert sync_record_index.run_pass() is False
        assert unmarked(cursor) > 10 and sync_record_index._next_cleanup <= time.monotonic()

        # A cleanup that was cut short is not tried again on every pass.
        ddl = sync_record_index.history_indexing._concurrent_ddl

        def cancelled(cur, table, statement):
            if statement.startswith("VACUUM"):
                raise psycopg2.errors.QueryCanceled("startup needs the lock")
            ddl(cur, table, statement)

        with monkeypatch.context() as patch:
            patch.setattr(sync_record_index.history_indexing, "_concurrent_ddl", cancelled)
            assert sync_record_index.run_pass() is False
        left = sync_record_index._next_cleanup - time.monotonic()
        assert 0 < left <= sync_record_index._CLEANUP_RETRY_SECONDS
        assert sync_record_index.run_pass() and unmarked(cursor) > 10

        monkeypatch.setattr(sync_record_index, "_next_cleanup", 0.0)  # that hour later
        assert sync_record_index.run_pass() and unmarked(cursor) == 0
        change(16)
        assert sync_record_index.run_pass() and unmarked(cursor) > 10  # once a day, no more
        assert sync_record_index._next_cleanup - time.monotonic() > sync_record_index._CLEANUP_RETRY_SECONDS
