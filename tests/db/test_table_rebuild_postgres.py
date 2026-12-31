"""The online table rebuild on a disposable PostgreSQL.

Everything here drives the real rebuild. ``_reached`` and ``_batch_ready`` are
the two places where a test steps in between its transactions.
"""
from contextlib import contextmanager
import hashlib
import json
import logging
import os
from pathlib import Path
import random
import signal
import subprocess
import sys
import threading
import time

import psycopg2
from psycopg2.extras import Json, RealDictCursor
import pytest

from app.db import base, history_indexing, recall_index_retirement, session_recall, sync_record_index
from app.db import table_rebuild as rebuild
from tests.db.postgres_harness import pg_schema, requires_real_pg  # noqa: F401

pytestmark = requires_real_pg
REAL_VOLUMES = history_indexing._volumes  # before the shared harness replaces it

ROWS = 400
KEYS = {
    "fluid_session_nodes": "session_id, node_id",
    "fluid_session_events": "session_id, seq",
    "session_events": "id",
    "sync_ops": "ingest_id",
    "sync_records": "collection, record_id",
}
OWNER = {table: "origin_device_id" if table.startswith("sync_") else "session_id" for table in KEYS}


def test_every_rebuilt_table_is_covered_here():
    assert set(KEYS) == set(rebuild.TABLES)


@contextmanager
def connection():
    """A client of its own, outside the app's pool."""
    conn = psycopg2.connect(**base.settings.get_database_connection(), cursor_factory=RealDictCursor)
    try:
        yield conn
    finally:
        conn.close()


def run(sql, params=()):
    with connection() as conn, conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return [dict(row) for row in cur.fetchall()] if cur.description else cur.rowcount


def content(n):
    """Compresses badly, so larger rows really go to TOAST."""
    text = "".join(hashlib.sha256(f"{n}-{i}".encode()).hexdigest() for i in range(1 + (n % 7) * 20))
    return {"role": "user", "n": n, "exact": 1.50, "content": [{"kind": "text", "text": text}]}


def hashed(value):
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()


def insert(cur, table, sid, n, value=None):
    value = Json(value if value is not None else content(n))
    if table == "fluid_session_nodes":
        cur.execute("INSERT INTO fluid_session_nodes(session_id, node_id, parent_id, ts, message) "
                    "VALUES (%s, %s, %s, %s, %s)", (sid, f"node-{n:05}", None if n % 2 else "p", n / 3, value))
    elif table == "fluid_session_events":
        cur.execute("INSERT INTO fluid_session_events(session_id, seq, event) VALUES (%s, %s, %s)", (sid, n, value))
    elif table == "session_events":
        cur.execute("INSERT INTO session_events(id, session_id, seq, event_type, payload) VALUES (%s, %s, %s, %s, %s)",
                    (f"{sid}-{n:05}", sid, n, "message.user" if n % 2 else "tool.use", value))
    elif table == "sync_ops":
        cur.execute("INSERT INTO sync_ops(origin_device_id, incarnation, seq, collection, record_id, op, clock, envelope) "
                    "VALUES (%s, 1, %s, 'c', %s, 'upsert', %s, %s)", (sid, n, f"r{n}", n, value))
    else:
        cur.execute("INSERT INTO sync_records(collection, record_id, clock, origin_device_id, content_hash) "
                    "VALUES (%s, %s, %s, %s, %s)", (f"c{n % 3}", f"{sid}-{n:05}", n, sid, hashed(value.adapted)))


def clean(cur):
    for table, column in OWNER.items():
        cur.execute(f"DELETE FROM {table} WHERE {column} LIKE 'rebuild-%%'")
    cur.execute("DELETE FROM session_recall_text WHERE session_id LIKE 'rebuild-%%'")
    cur.execute("DELETE FROM system_settings WHERE key = %s", (rebuild.STATE_KEY,))


@pytest.fixture(scope="module", autouse=True)
def ready_worker(pg_schema):  # noqa: F811
    """The tables as a worker in use has them: recall triggers and history columns.

    Other files share this database and expect neither the history marker nor
    a finished projection, so both stamps go again afterwards.
    """
    with base.get_db() as conn:
        cur = conn.cursor()
        clean(cur)
        cur.execute("SELECT value FROM system_settings WHERE key = %s", (history_indexing.KEY,))
        previous = cur.fetchone()
    assert session_recall.run_backfill(max_seconds=10, pause_seconds=0)
    assert recall_index_retirement.run_pass(seconds=10)
    assert any(history_indexing.migrate() for _ in range(12))
    yield
    with base.get_db() as conn:
        cur = conn.cursor()
        clean(cur)
        cur.execute("DELETE FROM session_recall_backfill")
        if previous is None:
            cur.execute("DELETE FROM system_settings WHERE key = %s", (history_indexing.KEY,))


@pytest.fixture(autouse=True)
def small_tables(monkeypatch):
    """Rebuild tables of a few hundred rows, in many batches and without rests."""
    # Below zero: rows written between the two readings can make the estimate exceed the size.
    monkeypatch.setattr(rebuild, "MIN_RECLAIM_BYTES", -2 ** 40)
    monkeypatch.setattr(rebuild, "MIN_RECLAIM_SHARE", -100.0)
    monkeypatch.setattr(rebuild, "BATCH_ROWS", 40)
    monkeypatch.setattr(rebuild, "VERIFY_ROWS", 150)
    monkeypatch.setattr(rebuild, "FLUSH_REST", 0.0)
    with base.get_db() as conn:
        clean(conn.cursor())
    yield
    assert rebuild.clean_up()
    assert leftovers() == []


def leftovers():
    return run("SELECT relname::text AS name FROM pg_class WHERE relname LIKE '%%\\_\\_rebuild%%' UNION ALL "
               "SELECT proname::text FROM pg_proc WHERE proname LIKE '%%\\_\\_rebuild%%' UNION ALL "
               "SELECT tgname::text FROM pg_trigger WHERE tgname LIKE '%%\\_\\_rebuild%%'")


def seed(table, rows=ROWS):
    """Rows of three owners, and as many deleted and rewritten ones between them."""
    with connection() as conn, conn, conn.cursor() as cur:
        for n in range(rows):
            insert(cur, table, f"rebuild-{n % 3}", n)
            insert(cur, table, "rebuild-gone", n + 50_000)
        cur.execute(f"DELETE FROM {table} WHERE {OWNER[table]} = 'rebuild-gone'")


def only(monkeypatch, table):
    monkeypatch.setattr(rebuild, "TABLES", (table,))


def at(monkeypatch, stage, action):
    """Run ``action`` once when the rebuild reaches ``stage``."""
    pending = [action]
    monkeypatch.setattr(rebuild, "_reached", lambda name: pending.pop()() if name == stage and pending else None)


def fingerprint(table):
    """Every byte of every row, by key."""
    return run(f"SELECT count(*) AS n, md5(string_agg(md5(t::text), '' ORDER BY {KEYS[table]})) AS rows FROM {table} t")


def described(table):
    with base.get_db() as conn:
        return rebuild.definition(conn.cursor(), table)


def oid(table):
    return run("SELECT to_regclass(%s)::oid AS oid", (table,))[0]["oid"]


@pytest.mark.parametrize("table", rebuild.TABLES)
def test_rows_and_definition_are_identical_afterwards(monkeypatch, table):
    only(monkeypatch, table)
    seed(table)
    column = {"sync_records": "content_hash", "sync_ops": "envelope", "session_events": "payload",
              "fluid_session_nodes": "message", "fluid_session_events": "event"}[table]
    extras = [f"COMMENT ON TABLE {table} IS 'it''s a table'", f"COMMENT ON COLUMN {table}.{column} IS 'a column'",
              f"COMMENT ON INDEX {table}_pkey IS 'an index'",
              f"COMMENT ON CONSTRAINT {table}_pkey ON {table} IS 'a key'",
              f"ALTER TABLE {table} SET (autovacuum_vacuum_scale_factor = 0.05, toast.autovacuum_vacuum_threshold = 77)",
              f"ALTER TABLE {table} ALTER COLUMN {column} SET STORAGE EXTERNAL",
              f"CREATE INDEX rebuild_extra ON {table} (md5({column}::text)) WHERE {column} IS NOT NULL",
              "COMMENT ON INDEX rebuild_extra IS 'extra'",
              f"ALTER TABLE {table} ADD CONSTRAINT \"Rebuild check\" CHECK ({column} IS NOT NULL)",
              f"GRANT SELECT ON {table} TO PUBLIC"]
    with connection() as conn, conn, conn.cursor() as cur:
        for sql in extras:
            cur.execute(sql)
    try:
        before = described(table)
        rows, old = fingerprint(table), oid(table)
        # The comparison below would prove nothing if these were not in it.
        for word in ("it's a table", "a column", "a key", "extra", "Rebuild check", "0.05", "77", '"storage": "e"'):
            assert word in json.dumps(before)
        if table in ("fluid_session_nodes", "session_events"):
            guard = {"trg_session_events_p"} if table == "session_events" else set()  # refuses writes to packed ranges
            assert {"trg_session_recall", f"trg_{table}_h"} | guard == {
                t["name"][:len("trg_session_recall") if "recall" in t["name"] else len(f"trg_{table}_h")]
                for t in before["triggers"]}
            assert any(c["name"] == history_indexing.COLUMN and "current_setting" in c["default"]
                       for c in before["columns"])

        result = rebuild.run_pass()

        assert result["result"] == "rebuilt", result
        assert result["rows"] == ROWS
        assert result["bytes_returned"] == result["bytes_before"] - result["bytes_after"] > 0
        assert oid(table) != old
        assert fingerprint(table) == rows
        assert described(table) == before
        assert leftovers() == []
    finally:
        with connection() as conn, conn, conn.cursor() as cur:
            cur.execute(f"COMMENT ON TABLE {table} IS NULL")
            cur.execute(f"COMMENT ON COLUMN {table}.{column} IS NULL")
            cur.execute(f"ALTER TABLE {table} RESET (autovacuum_vacuum_scale_factor, toast.autovacuum_vacuum_threshold)")
            cur.execute(f"ALTER TABLE {table} ALTER COLUMN {column} SET STORAGE EXTENDED")
            cur.execute(f'ALTER TABLE {table} DROP CONSTRAINT IF EXISTS "Rebuild check"')
            cur.execute("DROP INDEX IF EXISTS rebuild_extra")
            cur.execute(f"REVOKE SELECT ON {table} FROM PUBLIC")


def test_sync_ops_keeps_its_sequence(monkeypatch):
    only(monkeypatch, "sync_ops")
    seed("sync_ops")
    last = run("SELECT max(ingest_id) AS id FROM sync_ops")[0]["id"]
    assert rebuild.run_pass()["result"] == "rebuilt"
    assert run("SELECT pg_get_serial_sequence('sync_ops', 'ingest_id') AS name")[0]["name"].endswith(
        "sync_ops_ingest_id_seq")
    with connection() as conn, conn, conn.cursor() as cur:
        insert(cur, "sync_ops", "rebuild-0", 99_999)
        cur.execute("SELECT ingest_id FROM sync_ops WHERE origin_device_id = 'rebuild-0' AND seq = 99999")
        assert cur.fetchone()["ingest_id"] > last


@pytest.mark.parametrize("table", rebuild.TABLES)
def test_concurrent_writers_lose_nothing(monkeypatch, table):
    """Four writers insert, update, delete, re-insert and change keys through every
    step. Each remembers what it committed; the table must hold exactly that. A writer that
    waits longer for a lock than the managed server allows fails the test."""
    only(monkeypatch, table)
    seed(table)
    rows = fingerprint(table)
    value, number = {"fluid_session_nodes": ("message", "node_id"), "fluid_session_events": ("event", "seq"),
                     "session_events": ("payload", "seq"), "sync_ops": ("envelope", "seq"),
                     "sync_records": ("content_hash", "clock")}[table]
    done, failures, written = threading.Event(), [], {}

    def name(n):
        return f"node-{n:05}" if number == "node_id" else n

    def write(writer):
        rng, sid, mine = random.Random(writer), f"rebuild-w{writer}", {}
        try:
            with connection() as conn, conn.cursor() as cur:
                cur.execute("SET lock_timeout = '5s'")  # the managed server's own limit
                conn.commit()
                step = 0
                while not done.is_set():
                    step += 1
                    planned = dict(mine)
                    for _ in range(rng.randint(1, 4)):
                        n = rng.randrange(400)
                        new = {"writer": writer, "step": step, "text": "x" * rng.choice((10, 3000))}
                        where = f"{OWNER[table]} = %s AND {number} = %s"
                        if n not in planned:
                            insert(cur, table, sid, n, new)
                            planned[n] = new
                        elif rng.random() < 0.4:
                            cur.execute(f"DELETE FROM {table} WHERE {where}", (sid, name(n)))
                            del planned[n]
                        elif rng.random() < 0.3 and table != "sync_records" and n + 1000 not in planned:
                            cur.execute(f"UPDATE {table} SET {number} = %s"
                                        + (", id = id || '-moved'" if table == "session_events" else "")
                                        + (", ingest_id = nextval('sync_ops_ingest_id_seq')" if table == "sync_ops" else "")
                                        + f" WHERE {where}", (name(n + 1000), sid, name(n)))
                            planned[n + 1000] = planned.pop(n)
                        else:
                            cur.execute(f"UPDATE {table} SET {value} = %s WHERE {where}",
                                        (hashed(new) if table == "sync_records" else Json(new), sid, name(n)))
                            planned[n] = new
                    if rng.random() < 0.15:
                        conn.rollback()
                    else:
                        conn.commit()
                        mine = planned
                    if len(mine) > 250:  # free moved keys for the next moves
                        cur.execute(f"DELETE FROM {table} WHERE {OWNER[table]} = %s", (sid,))
                        conn.commit()
                        mine = {}
            written[sid] = mine
        except Exception as exc:  # noqa: BLE001 - reported by the test below
            failures.append(exc)

    monkeypatch.setattr(rebuild, "_reached", lambda stage: time.sleep(0.02 if stage == "batch" else 0.15))
    writers = [threading.Thread(target=write, args=(w,)) for w in range(4)]
    for thread in writers:
        thread.start()
    try:
        result = rebuild.run_pass()
    finally:
        time.sleep(0.2)  # some writes against the new table
        done.set()
        for thread in writers:
            thread.join(30)
    assert not failures, failures
    assert result["result"] == "rebuilt", result
    for sid, expected in written.items():
        found = run(f"SELECT {number} AS n, {value} AS v FROM {table} WHERE {OWNER[table]} = %s", (sid,))
        assert {row["n"]: row["v"] for row in found} == {
            name(n): hashed(v) if table == "sync_records" else v for n, v in expected.items()}
        run(f"DELETE FROM {table} WHERE {OWNER[table]} = %s", (sid,))
    assert fingerprint(table) == rows


def test_packing_and_unpacking_during_a_rebuild_keeps_the_chat_whole(monkeypatch):
    """The packer deletes a chat's rows and an unpack puts them back, over and over
    through every step. Every read in between, the one across the swap too, gives
    the same log, and so do the blocks and rows left at the end."""
    from app.db import fluid_event_store as store
    from tests.db import fluid_event_cases as cases

    table = store.ROWS
    only(monkeypatch, table)
    cases.small_blocks(monkeypatch)
    seed(table)
    with base.get_db() as conn:
        cases.add_chat(conn.cursor())
    others = f"SELECT count(*) AS n, md5(string_agg(md5(t::text), '' ORDER BY session_id, seq)) AS rows FROM {table} t " \
             "WHERE session_id <> %s"
    done, failures, passes, reads = threading.Event(), [], [], []
    try:
        for start in range(1, 200, 14):
            cases.write(cases.turn(start, "one" if start == 1 else f"t{start}"))
        cases.close_gate()
        cases.fluid_events.maintain_fluid_event_log(7)  # deltas go before anything is packed
        rows, before = run(others, (cases.SDK,)), cases._with_cursor(lambda cur: store.read(cur, cases.SDK))
        assert len(before) > 100

        def pack_and_unpack():
            try:
                while not done.is_set():
                    packed = cases.pack()
                    assert packed["blocks"] and not packed["failed"], packed
                    with base.get_db() as conn:
                        cur = conn.cursor()
                        for session_id, first in store.block_keys(cur):
                            store.unpack(cur, session_id, first)
                    passes.append(1)
            except Exception as exc:  # noqa: BLE001 - reported below
                failures.append(exc)

        def read():
            try:
                while not done.is_set():
                    assert cases._with_cursor(lambda cur: store.read(cur, cases.SDK)) == before
                    reads.append(1)
            except BaseException as exc:  # noqa: BLE001 - reported below
                failures.append(exc)

        at_stage = {}

        def reached(stage):
            at_stage.setdefault(stage, len(passes))
            time.sleep(0.02 if stage == "batch" else 0.3)

        monkeypatch.setattr(rebuild, "_reached", reached)
        threads = [threading.Thread(target=pack_and_unpack), threading.Thread(target=read)]
        for thread in threads:
            thread.start()
        old = oid(table)
        try:
            result = rebuild.run_pass()
            time.sleep(0.3)
        finally:
            done.set()
            for thread in threads:
                thread.join(30)
        assert not failures, failures
        assert result["result"] == "rebuilt" and oid(table) != old, result
        assert at_stage["compared"] > at_stage["copied"] > at_stage["created"] and len(passes) > at_stage["swapped"]
        assert len(reads) > 20
        assert cases._with_cursor(lambda cur: store.read(cur, cases.SDK)) == before
        assert cases.pack()["blocks"] and cases.counts()[1] == len(before)
        assert cases._with_cursor(lambda cur: store.read(cur, cases.SDK)) == before
        assert run(others, (cases.SDK,)) == rows
    finally:
        cases.close_gate()
        with base.get_db() as conn:
            cur = conn.cursor()
            store.delete(cur, [cases.SDK])
            cur.execute("DELETE FROM fluid_sessions WHERE session_id = %s", (cases.SDK,))
            cur.execute("DELETE FROM sessions WHERE id = %s", (cases.CHAT,))


@pytest.mark.parametrize("table", ("session_events", "sync_records"))
def test_packing_the_display_log_during_a_rebuild_keeps_events_and_versions(monkeypatch, table):
    """The same for the display log, whose packing moves rows out of two rebuilt
    tables at once, past the trigger that guards packed ranges. Each event's sync
    version goes into the block and comes back with it."""
    from app.db import session_event_store as store
    from tests.db import session_event_cases as cases

    def look():
        with base.get_db() as conn:
            cur = conn.cursor()
            events = store.read(cur, cases.CHAT)
            versions = store.records(cur, [f"{cases.CHAT}|{event['seq']}" for event in events])
        # A block keeps no updated_at, so unpacking gives a new one.
        return events, {key: {name: value for name, value in dict(version).items() if name != "updated_at"}
                        for key, version in versions.items()}

    def versions_held():
        """How many of the chat's versions are rows, and how many are in blocks."""
        with base.get_db() as conn:
            cur = conn.cursor()
            packed = len(store.packed_records(cur, cases.CHAT))
        return run("SELECT count(*) AS n FROM sync_records WHERE origin_device_id = 'device-packing'")[0]["n"], packed

    only(monkeypatch, table)
    cases.small_blocks(monkeypatch)
    seed(table)
    others = f"SELECT count(*) AS n, md5(string_agg(md5(t::text), '' ORDER BY {KEYS[table]})) AS rows " \
             f"FROM {table} t WHERE {OWNER[table]} LIKE 'rebuild-%%'"
    done, failures, passes, reads = threading.Event(), [], [], []
    at_stage = {}
    try:
        cases.seed()
        run("INSERT INTO sync_records(collection, record_id, clock, origin_device_id, content_hash, order_seq) "
            "SELECT 'session_events', session_id || '|' || seq, 1000 + seq, 'device-packing', md5(id), seq "
            "FROM session_events WHERE session_id = %s", (cases.CHAT,))
        rows, before, guard = run(others), look(), described("session_events")["triggers"]
        assert len(before[0]) > 100 and len(before[1]) == len(before[0])
        assert versions_held() == (len(before[1]), 0)
        assert store.GUARD in {trigger["name"] for trigger in guard}

        def pack_and_unpack():
            try:
                while not done.is_set():
                    assert cases.pack()["blocks"]
                    live, packed = versions_held()
                    assert packed > 100 and live + packed == len(before[1])
                    cases.unpack_all()
                    assert versions_held() == (len(before[1]), 0)
                    passes.append(1)
            except BaseException as exc:  # noqa: BLE001 - reported below
                failures.append(exc)

        def read():
            try:
                while not done.is_set():
                    assert look() == before
                    reads.append(1)
            except BaseException as exc:  # noqa: BLE001 - reported below
                failures.append(exc)

        def reached(stage):
            at_stage.setdefault(stage, len(passes))
            time.sleep(0.02 if stage == "batch" else 0.5)

        monkeypatch.setattr(rebuild, "_reached", reached)
        threads = [threading.Thread(target=pack_and_unpack), threading.Thread(target=read)]
        for thread in threads:
            thread.start()
        old = oid(table)
        try:
            result = rebuild.run_pass()
            time.sleep(0.5)
        finally:
            done.set()
            for thread in threads:
                thread.join(30)
        assert not failures, failures
        assert result["result"] == "rebuilt" and oid(table) != old, result
        assert at_stage["compared"] > at_stage["created"] and len(passes) > at_stage["swapped"]
        assert len(reads) > 5
        assert look() == before and run(others) == rows
        assert cases.pack()["blocks"] and cases.counts()[1] > 100 and versions_held()[1] > 100
        assert look() == before
        # The guard came along: a write into a packed range is still refused.
        assert described("session_events")["triggers"] == guard
        with pytest.raises(psycopg2.Error) as refused:
            run("INSERT INTO session_events(id, session_id, seq, event_type, payload) "
                "SELECT 'late', session_id, first_seq, 'message.user', '{}' FROM session_event_blocks "
                "WHERE session_id = %s LIMIT 1", (cases.CHAT,))
        assert refused.value.pgcode == store.REFUSED
    finally:
        with base.get_db() as conn:
            cur = conn.cursor()
            store.delete(cur, cases.CHAT, keep_versions=False)
            cur.execute("DELETE FROM sync_records WHERE origin_device_id = 'device-packing'")
            cur.execute("DELETE FROM sessions WHERE id = %s", (cases.CHAT,))


def test_a_row_deleted_while_its_batch_commits_stays_deleted(monkeypatch):
    """The race: the batch has read and inserted the row, the delete commits before
    the batch does and cannot see the copy, so the copy brings the row back."""
    table = "fluid_session_nodes"
    only(monkeypatch, table)
    seed(table)
    seen, reinserting = [], []

    def race(self):
        if seen:
            return
        # The copy starts at the highest keys, so these are in its first batch.
        first = run(f"SELECT node_id FROM {table} WHERE session_id = 'rebuild-2' ORDER BY node_id DESC LIMIT 3")
        deleted, moved, replaced = (row["node_id"] for row in first)
        seen.extend((deleted, moved, replaced))
        run(f"DELETE FROM {table} WHERE session_id = 'rebuild-2' AND node_id = %s", (deleted,))

        def move_and_replace():  # both wait for the batch, which holds the same new keys
            run(f"DELETE FROM {table} WHERE session_id = 'rebuild-2' AND node_id = %s", (replaced,))
            run(f"INSERT INTO {table}(session_id, node_id, ts, message) VALUES ('rebuild-2', %s, 1, '\"second\"')", (replaced,))

        run(f"UPDATE {table} SET node_id = 'z-moved' WHERE session_id = 'rebuild-2' AND node_id = %s", (moved,))
        reinserting.append(threading.Thread(target=move_and_replace))
        reinserting[0].start()
        time.sleep(0.3)

    returned = []

    def copied():
        reinserting[0].join(10)
        returned.extend(row["node_id"] for row in run(
            f"SELECT node_id FROM {table}{rebuild.SHADOW} WHERE session_id = 'rebuild-2' AND node_id = ANY(%s)",
            (seen,)))

    monkeypatch.setattr(rebuild._Rebuild, "_batch_ready", race)
    at(monkeypatch, "copied", copied)
    result = rebuild.run_pass()
    deleted, moved, replaced = seen
    assert set(returned) == set(seen), "the race did not happen, so this test proves nothing"
    assert result["result"] == "rebuilt", result
    left = {row["node_id"]: row["message"] for row in run(
        f"SELECT node_id, message FROM {table} WHERE session_id = 'rebuild-2' AND node_id = ANY(%s)",
        ([*seen, "z-moved"],))}
    assert set(left) == {"z-moved", replaced}
    assert left[replaced] == "second"


@pytest.mark.parametrize("stage", ["batch", "compared"])
@pytest.mark.parametrize("change", [
    "TRUNCATE {0}",
    "TRUNCATE {0}; INSERT INTO {0} VALUES ('rebuild-0', 7, '\"new\"')",
    "CREATE TABLE rebuild_kept AS SELECT * FROM {0}; TRUNCATE {0}; INSERT INTO {0} SELECT * FROM rebuild_kept; "
    "DROP TABLE rebuild_kept",
    "ALTER TABLE {0} DISABLE TRIGGER USER; DELETE FROM {0} WHERE session_id = 'rebuild-0'; "
    "ALTER TABLE {0} ENABLE TRIGGER USER",
], ids=["truncate", "truncate-and-insert", "truncate-and-insert-the-same", "trigger-off-for-a-moment"])
def test_a_write_the_trigger_cannot_see_ends_the_rebuild(monkeypatch, change, stage):
    """The swap would undo it, however late it comes."""
    table = "fluid_session_events"
    only(monkeypatch, table)
    seed(table)
    after = []

    def write():
        run(change.format(table))
        after.append((oid(table), fingerprint(table)))

    at(monkeypatch, stage, write)
    result = rebuild.run_pass()
    assert result["result"] == "kept the original" and "truncated" in result["reason"], result
    assert after == [(oid(table), fingerprint(table))]
    assert leftovers() == []


@pytest.mark.parametrize("stage", ["batch", "compared"])
def test_writes_of_a_session_without_ordinary_triggers_are_mirrored_too(monkeypatch, stage):
    """Restores and replication clients turn ordinary triggers off for themselves.

    That takes a right of its own, which CI's unprivileged role is given.
    """
    if not run("SELECT has_parameter_privilege('session_replication_role', 'SET') AS may")[0]["may"]:
        pytest.skip("needs the right to set session_replication_role")
    table = "fluid_session_events"
    only(monkeypatch, table)
    seed(table)

    def write():
        with connection() as conn, conn, conn.cursor() as cur:
            cur.execute("SET session_replication_role = replica")
            cur.execute(f"DELETE FROM {table} WHERE session_id = 'rebuild-0' AND seq < 30")
            cur.execute(f"UPDATE {table} SET event = '2' WHERE session_id = 'rebuild-1' AND seq < 30")
            insert(cur, table, "rebuild-2", 90_000)

    expected = []
    at(monkeypatch, stage, lambda: (write(), expected.extend(fingerprint(table))))
    assert rebuild.run_pass()["result"] == "rebuilt"
    assert fingerprint(table) == expected


def test_a_rewritten_table_ends_the_rebuild(monkeypatch):
    table = "sync_records"
    only(monkeypatch, table)
    seed(table)
    rows, old = fingerprint(table), oid(table)

    def rewrite():
        with connection() as conn:
            conn.autocommit = True
            conn.cursor().execute(f"VACUUM FULL {table}")

    at(monkeypatch, "compared", rewrite)
    result = rebuild.run_pass()
    assert result["result"] == "kept the original" and "rewritten" in result["reason"], result
    assert (oid(table), fingerprint(table)) == (old, rows)


def test_a_large_delete_during_the_copy_never_blocks_a_writer_for_long(monkeypatch):
    """A chat's rows are deleted, but the delete commits only after they were all
    copied, so all come back. Taking them out again takes longer in total than a
    writer waits for a lock on the managed server."""
    table = "fluid_session_events"
    only(monkeypatch, table)
    seed(table)
    expected = run(f"SELECT count(*) AS n FROM {table} WHERE session_id = 'rebuild-0'")[0]["n"]
    others = f"SELECT md5(string_agg(md5(t::text), '' ORDER BY session_id, seq)) AS rows FROM {table} t " \
             "WHERE session_id IN ('rebuild-1', 'rebuild-2')"
    before, shadow = run(others), table + rebuild.SHADOW
    last = run(f"SELECT max(seq) AS n FROM {table} WHERE session_id = 'rebuild-0'")[0]["n"]
    done, failures, waits, came_back, steps = threading.Event(), [], [], [], []

    def write():
        try:
            with connection() as conn, conn.cursor() as cur:
                cur.execute("SET lock_timeout = '5s'")  # the managed server's own limit
                conn.commit()
                n = 0
                while not done.is_set():
                    n += 1
                    started = time.monotonic()
                    insert(cur, table, "rebuild-w", n, {})
                    conn.commit()
                    waits.append(time.monotonic() - started)
                    time.sleep(0.01)
        except psycopg2.Error as exc:
            failures.append(exc)

    with connection() as deleter:
        def reached(stage):
            if stage == "created":
                deleter.cursor().execute(f"DELETE FROM {table} WHERE session_id = 'rebuild-0'")
            elif stage == "copied":
                deleter.commit()
                came_back.append(run(f"SELECT count(*) AS n FROM {shadow} WHERE session_id = 'rebuild-0'")[0]["n"])
                run("CREATE FUNCTION rebuild_crawl() RETURNS trigger LANGUAGE plpgsql AS "
                    "'BEGIN PERFORM pg_sleep(0.05); RETURN OLD; END'")
                run(f"CREATE TRIGGER rebuild_crawl BEFORE DELETE ON {shadow} FOR EACH ROW EXECUTE FUNCTION rebuild_crawl()")
            elif stage == "some deletes applied":
                steps.append(stage)
                if len(steps) == 1:  # found, about to be taken out, and now written again
                    run(f"INSERT INTO {table} VALUES ('rebuild-0', %s, '\"again\"')", (last,))
                # Deleted and written again after the search: nothing of it may be lost.
                run(f"INSERT INTO {table} VALUES ('rebuild-late', %s, '{{}}')", (len(steps),))
                run(f"DELETE FROM {table} WHERE session_id = 'rebuild-late' AND seq = %s", (len(steps) - 1,))
            elif stage == "deletes applied":
                run("DROP FUNCTION rebuild_crawl() CASCADE")

        monkeypatch.setattr(rebuild, "_reached", reached)
        writer = threading.Thread(target=write)
        writer.start()
        try:
            result = rebuild.run_pass()
        finally:
            done.set()
            writer.join(10)
            run("DROP FUNCTION IF EXISTS rebuild_crawl() CASCADE")
    assert came_back == [expected] and expected * 0.05 > 5, "this proves nothing without that many rows"
    assert result["result"] == "rebuilt", result
    assert not failures, failures
    assert len(steps) > 10 and max(waits) < 2 and result["longest_lock_ms"] < 2000, (max(waits), result)
    assert run(f"SELECT seq, event FROM {table} WHERE session_id = 'rebuild-0'") == [{"seq": last, "event": "again"}]
    assert run(others) == before
    assert run(f"SELECT array_agg(seq) AS n FROM {table} WHERE session_id = 'rebuild-late'")[0]["n"] == [len(steps)]
    assert run(f"SELECT count(*) AS n FROM {table} WHERE session_id = 'rebuild-w'")[0]["n"] == len(waits)


def test_deletes_just_before_the_swap_are_not_checked_under_its_lock(monkeypatch):
    """More than the last step may look at: it lets go, and tries again without them."""
    table = "fluid_session_events"
    only(monkeypatch, table)
    seed(table)
    monkeypatch.setattr(rebuild, "FINAL_DELETES", 20)
    logged, tries, swap, count = [], [], rebuild._Rebuild._swap, rebuild._Rebuild._logged

    def after_the_look(self):
        if not tries:  # committed between the look without a lock and the lock
            tries.append("deleted")
            run(f"DELETE FROM {table} WHERE session_id = 'rebuild-0'")
        logged.append(count(self))
        tries.append("swap")
        swap(self)

    monkeypatch.setattr(rebuild._Rebuild, "_swap", after_the_look)
    assert rebuild.run_pass()["result"] == "rebuilt"
    assert logged[0] > 20 and logged[-1] == 0 and tries == ["deleted", "swap", "swap"]
    assert not run(f"SELECT 1 FROM {table} WHERE session_id = 'rebuild-0'")


@pytest.mark.parametrize("helper", [rebuild.SHADOW, rebuild.DELETED])
def test_the_original_is_not_locked_while_a_helper_table_is_busy(monkeypatch, helper):
    """An autovacuum of the shadow or the log holds this lock too. Waiting for it with
    the original locked would stall every writer, and three such stalls end the rebuild."""
    table, waits, held = "sync_records", [], []
    only(monkeypatch, table)
    seed(table)
    swap, pause = rebuild._Rebuild._swap, rebuild._Rebuild._pause

    def write():
        with connection() as conn, conn.cursor() as cur:
            while held:
                started = time.monotonic()
                cur.execute(f"UPDATE {table} SET clock = clock WHERE origin_device_id = 'rebuild-1'")
                conn.commit()
                waits.append(time.monotonic() - started)

    def busy_swap(self):
        if not held and not waits:
            holder = psycopg2.connect(**base.settings.get_database_connection())
            holder.cursor().execute(f"LOCK TABLE {table}{helper} IN SHARE UPDATE EXCLUSIVE MODE")
            held.append(holder)
            writer = threading.Thread(target=write)
            writer.start()

            def let_go():
                held.clear()
                holder.close()
                writer.join(30)

            threading.Timer(3.0, let_go).start()
        swap(self)

    def no_long_rest(self, seconds):
        assert seconds < 30, "a step under the lock was cut off"
        pause(self, seconds)

    monkeypatch.setattr(rebuild._Rebuild, "_swap", busy_swap)
    monkeypatch.setattr(rebuild._Rebuild, "_pause", no_long_rest)
    result = rebuild.run_pass()
    assert result["result"] == "rebuilt", result
    assert waits and max(waits) < 0.9, max(waits)
    assert result["longest_lock_ms"] < 900


def test_a_failed_batch_leaves_nothing_behind(monkeypatch):
    """A full disk ends a batch with an ordinary SQL error inside its transaction."""
    table = "sync_ops"
    only(monkeypatch, table)
    seed(table)
    old, rows = oid(table), fingerprint(table)
    monkeypatch.setattr(rebuild._Rebuild, "_batch_ready", lambda self: self.cur.execute("SELECT 1 / 0"))
    result = rebuild.run_pass()
    assert leftovers() == []
    assert (result["result"], result["reason"]) == ("failed", "DivisionByZero")
    assert (oid(table), fingerprint(table)) == (old, rows)
    assert rebuild.run_pass() == {"result": "nothing to do"}, "the failure and its rest were not recorded"


def test_no_transaction_is_open_while_the_rebuild_rests(monkeypatch):
    """An open one, or its snapshot, would keep VACUUM from cleaning the whole database."""
    table = "fluid_session_events"
    only(monkeypatch, table)
    seed(table)
    states, stages, pause = [], [], rebuild._Rebuild._pause

    def look(self, seconds):
        states.append((stages[-1] if stages else "", *run(
            "SELECT state, backend_xid::text, backend_xmin::text FROM pg_stat_activity WHERE pid = %s",
            (self.cur.connection.get_backend_pid(),))[0].values()))
        pause(self, seconds)

    monkeypatch.setattr(rebuild._Rebuild, "_pause", look)
    monkeypatch.setattr(rebuild, "_reached", stages.append)
    assert rebuild.run_pass()["result"] == "rebuilt"
    assert [state[0] for state in states].count("range compared") == ROWS // 150
    assert {state[1:] for state in states} == {("idle", None, None)}


def test_rows_that_move_and_arrive_while_ranges_are_compared(monkeypatch):
    """Keys move into ranges already compared and out of ones that are not, and new
    rows fill more than a range past the end for as long as the comparison lasts."""
    table = "fluid_session_events"
    only(monkeypatch, table)
    seed(table)
    ranges = []

    def reached(stage):
        if stage != "range compared":
            return
        ranges.append(stage)
        assert len(ranges) < 20, "the comparison follows new rows for ever"
        run(f"UPDATE {table} SET session_id = 'rebuild-', seq = seq + %s WHERE session_id = 'rebuild-2' "
            f"AND seq < %s", (1000 * len(ranges), 50 * len(ranges)))
        run(f"UPDATE {table} SET session_id = 'rebuild-3' WHERE session_id = 'rebuild-0' AND seq < %s", (50 * len(ranges),))
        run(f"INSERT INTO {table} SELECT 'rebuild-9', %s + n, '{{}}' FROM generate_series(1, 200) n", (1000 * len(ranges),))

    monkeypatch.setattr(rebuild, "_reached", reached)
    assert rebuild.run_pass()["result"] == "rebuilt"
    assert len(ranges) >= 2
    assert run(f"SELECT count(*) AS n FROM {table} WHERE session_id LIKE 'rebuild-%%'")[0]["n"] == ROWS + 200 * len(ranges)


@pytest.mark.parametrize("stage", ["batch", "range compared"])
def test_a_chat_that_grows_in_the_middle_never_holds_the_rebuild_up(monkeypatch, stage):
    """It gets more new events per step than a batch or a range takes, and there is
    another chat after it, so the end of the table is no end for it."""
    table = "fluid_session_events"
    only(monkeypatch, table)
    seed(table)
    steps = []

    def reached(name):
        if name == stage:
            steps.append(name)
            assert len(steps) < 60, "the rebuild follows the new events for ever"
            run(f"INSERT INTO {table} SELECT 'rebuild-1', %s + n, '{{}}' FROM generate_series(1, 200) n",
                (1000 * len(steps),))

    monkeypatch.setattr(rebuild, "_reached", reached)
    result = rebuild.run_pass()
    assert result["result"] == "rebuilt", result
    assert len(steps) >= 2
    assert run(f"SELECT count(*) AS n FROM {table} WHERE session_id LIKE 'rebuild-%%'")[0]["n"] == ROWS + 200 * len(steps)


def test_a_chat_is_stored_in_reading_order(monkeypatch):
    """The copy goes down the key batch by batch, but not row by row."""
    table = "fluid_session_events"
    only(monkeypatch, table)
    seed(table)
    assert rebuild.run_pass()["result"] == "rebuilt"
    steps = run(f"SELECT count(*) FILTER (WHERE ctid < before) AS back, count(*) AS n FROM (SELECT ctid, lag(ctid) "
                f"OVER (ORDER BY session_id, seq) AS before FROM {table} WHERE session_id LIKE 'rebuild-%%') t")[0]
    assert steps["n"] == ROWS and steps["back"] < ROWS / 10


def test_each_batch_is_on_disk_before_the_next(monkeypatch):
    """Or a turn's next commit would have to write what the rebuild left behind."""
    table = "sync_records"
    only(monkeypatch, table)
    seed(table)
    flush, behind = rebuild._Rebuild._flush, []

    def checked(self):
        self.cur.execute("SELECT pg_current_wal_insert_lsn()::text AS batch")
        batch = self.cur.fetchone()["batch"]
        took = flush(self)
        self.cur.execute("SELECT pg_current_wal_flush_lsn() < %s::pg_lsn AS behind", (batch,))
        behind.append(self.cur.fetchone()["behind"])
        return took

    monkeypatch.setattr(rebuild._Rebuild, "_flush", checked)
    assert rebuild.run_pass()["result"] == "rebuilt"
    assert len(behind) >= ROWS / 40 and not any(behind)


def test_the_rebuild_rests_by_what_the_disk_needs(monkeypatch):
    """Ten times as long as the disk took for the log of a batch. A step without rests
    waits until the disk is quick again."""
    table = "sync_ops"
    only(monkeypatch, table)
    seed(table)
    monkeypatch.setattr(rebuild, "FLUSH_REST", 10.0)
    slow, rests, stages, at_calm, pause = [0.02], [], [], [], rebuild._Rebuild._pause

    def flush(self):
        if stages and stages[-1] == "deletes applied":
            at_calm.append(slow.pop() if len(slow) > 1 else 0.02)
            return at_calm[-1]
        return slow[0]

    def rest(self, seconds):
        rests.append((stages[-1] if stages else "", seconds))
        pause(self, 0)

    def reached(stage):
        stages.append(stage)
        if stage == "deletes applied":
            slow.extend([0.7, 100.0])

    monkeypatch.setattr(rebuild._Rebuild, "_flush", flush)
    monkeypatch.setattr(rebuild._Rebuild, "_pause", rest)
    monkeypatch.setattr(rebuild, "_reached", reached)
    assert rebuild.run_pass()["result"] == "rebuilt"
    batches = [seconds for stage, seconds in rests if stage == "batch"]
    assert len(batches) >= ROWS / 40 and min(batches) >= 0.2
    assert at_calm == [100.0, 0.7, 0.02]
    assert [seconds for stage, seconds in rests if stage == "deletes applied"] == [60.0, 7.0]


def test_the_rebuild_hands_its_pages_to_the_disk_at_once():
    with history_indexing._online_cursor(rebuild.LOCK_NAME, schema_lock=False) as cur:
        rebuild._session_settings(cur)
        cur.execute("SHOW backend_flush_after")
        assert cur.fetchone()["backend_flush_after"] == ("256kB" if sys.platform == "linux" else "0")


def test_the_copy_ends_on_a_growing_table_and_a_slow_disk(monkeypatch):
    """The table grows by more than a batch during each batch, and every flush is slow."""
    table = "sync_ops"
    only(monkeypatch, table)
    seed(table)
    flush, batches = rebuild._Rebuild._flush, []

    def slow(self):
        flush(self)
        batches.append(self.rows)
        assert len(batches) < 40, "the copy chases rows that are already mirrored"
        with connection() as conn, conn, conn.cursor() as cur:
            for n in range(60):
                insert(cur, table, "rebuild-new", len(batches) * 100 + n, {})
        time.sleep(0.15)
        return 0.15

    monkeypatch.setattr(rebuild._Rebuild, "_flush", slow)
    assert rebuild.run_pass()["result"] == "rebuilt"
    assert len(batches) < ROWS / 40 * 2  # and they did not shrink with the slow flush
    assert run("SELECT count(*) AS n FROM sync_ops WHERE origin_device_id = 'rebuild-new'")[0]["n"] == 60 * len(batches)


def test_late_deletes_are_looked_up_not_joined(monkeypatch):
    """Joined, the lookup read a table of millions of rows in full, while writers
    waited for the lock. PostgreSQL knows nothing about the size of the log."""
    table = "fluid_session_events"
    only(monkeypatch, table)
    seed(table)
    plans = []

    def explain(self, first_page=None):
        self.cur.execute("EXPLAIN " + self._brought_back_sql(
            "TRUE" if first_page is None else "d.ctid >= '(0,0)'::tid AND d.ctid < '(64,0)'::tid"))
        plans.append((first_page, "\n".join(row["QUERY PLAN"] for row in self.cur.fetchall())))
        return original(self, first_page)

    original = rebuild._Rebuild._brought_back
    monkeypatch.setattr(rebuild._Rebuild, "_brought_back", explain)
    at(monkeypatch, "copied", lambda: run(f"DELETE FROM {table} WHERE session_id = 'rebuild-0'"))
    assert rebuild.run_pass()["result"] == "rebuilt"
    assert [page for page, _ in plans] == [0, None]  # before the indexes, and in the swap
    assert "Tid Range Scan" in plans[0][1], "every part of a long log would read all of it"
    for _, plan in plans:
        assert "Join" not in plan and "Nested Loop" not in plan, plan
        assert plan.count("Index Cond: ((session_id = d.session_id) AND (seq = d.seq))") == 2, plan


def test_a_slow_step_under_the_lock_gives_up_before_writers_do(monkeypatch):
    table = "sync_records"
    only(monkeypatch, table)
    seed(table)
    old, slow = oid(table), []
    pause = rebuild._Rebuild._pause
    monkeypatch.setattr(rebuild._Rebuild, "_pause", lambda self, seconds: pause(self, min(seconds, 1.5)))

    def crawl(self):
        started = time.monotonic()
        try:
            self.cur.execute("SELECT pg_sleep(20)")
        finally:
            slow.append(time.monotonic() - started)

    monkeypatch.setattr(rebuild._Rebuild, "_restore_names", crawl)
    result = rebuild.run_pass()
    assert result["result"] == "failed"
    assert len(slow) == 3 and max(slow) < 4  # not the 20 s; the writers' own limit is 5 s
    assert result["longest_lock_ms"] < (max(slow) + 1) * 1000, "the rest after a slow try is not a lock"
    assert oid(table) == old


@contextmanager
def busy_writer(table):
    """Writes all the time with the managed server's lock timeout; yields how long each took."""
    waits, failures, done = [], [], threading.Event()

    def write():
        try:
            with connection() as conn, conn.cursor() as cur:
                cur.execute("SET lock_timeout = '5s'")
                conn.commit()
                while not done.is_set():
                    started = time.monotonic()
                    insert(cur, table, "rebuild-w", len(waits), {})
                    conn.commit()
                    waits.append(time.monotonic() - started)
                    time.sleep(0.01)
        except psycopg2.Error as exc:
            failures.append(exc)

    writer = threading.Thread(target=write)
    writer.start()
    try:
        yield waits
    finally:
        done.set()
        writer.join(30)
    assert waits and not failures, failures


@pytest.mark.parametrize("mode", ["SHARE ROW EXCLUSIVE", "SHARE", "ACCESS EXCLUSIVE"],
                         ids=["trigger", "deletes", "swap"])
def test_a_writer_outlasts_a_step_of_many_slow_statements(monkeypatch, mode):
    """Each statement stays under a second, all together take longer than a writer waits."""
    table = "fluid_session_events"
    only(monkeypatch, table)
    seed(table)
    lock, pause, tries = rebuild._Rebuild._lock, rebuild._Rebuild._pause, []

    def slowly(self, wanted):
        lock(self, wanted)
        if wanted == mode and len(tries) < 2:
            tries.append(mode)
            for _ in range(7):
                self.cur.execute("SELECT pg_sleep(0.9)")

    monkeypatch.setattr(rebuild._Rebuild, "_lock", slowly)
    monkeypatch.setattr(rebuild._Rebuild, "_pause", lambda self, seconds: pause(self, min(seconds, 0.5)))
    with busy_writer(table) as waits:
        result = rebuild.run_pass()
    assert result["result"] == "rebuilt" and len(tries) == 2, result
    assert max(waits) < 3.5 and 2000 < result["longest_lock_ms"] < 3500, (max(waits), result)
    assert run(f"SELECT count(*) AS n FROM {table} WHERE session_id = 'rebuild-w'")[0]["n"] == len(waits)


def test_no_step_locks_the_table_while_the_disk_is_slow(monkeypatch):
    """Its commit has to wait for the disk, and nothing can cut that short."""
    table = "sync_records"
    only(monkeypatch, table)
    seed(table)
    flush, lock, took, locked_after = rebuild._Rebuild._flush, rebuild._Rebuild._lock, [], []

    def slow(self):
        flush(self)
        took.append(0.9 if len(took) % 3 else 0.01)
        return took[-1]

    def locking(self, mode):
        locked_after.append(took[-1])
        lock(self, mode)

    monkeypatch.setattr(rebuild._Rebuild, "_flush", slow)
    monkeypatch.setattr(rebuild._Rebuild, "_lock", locking)
    assert rebuild.run_pass()["result"] == "rebuilt"
    assert len(locked_after) >= 3 and set(locked_after) == {0.01}


def test_removing_a_rebuild_never_holds_writers_behind_its_shadow():
    table = "sync_records"
    seed(table)
    with history_indexing._online_cursor(rebuild.LOCK_NAME, schema_lock=False) as cur:
        rebuild._session_settings(cur)
        unfinished = rebuild._Rebuild(cur, table, 0, None)
        unfinished._with_lock(unfinished._create)
    holder = psycopg2.connect(**base.settings.get_database_connection())
    holder.cursor().execute(f"LOCK TABLE {table}{rebuild.SHADOW} IN SHARE UPDATE EXCLUSIVE MODE")
    threading.Timer(3.0, holder.close).start()
    with busy_writer(table) as waits:
        assert rebuild.clean_up()
    assert max(waits) < 0.9, max(waits)
    assert leftovers() == []


@pytest.mark.parametrize("stage", ["created", "batch", "copied", "waited", "some deletes applied",
                                   "deletes applied", "index built", "indexed", "vacuumed", "range compared",
                                   "compared", "swapping", "swapped"])
def test_a_kill_at_any_step_keeps_the_table_and_the_next_start_cleans_up(stage):
    table = "session_events"
    seed(table, 60)
    before, rows, old = described(table), fingerprint(table), oid(table)
    child = subprocess.run([sys.executable, str(Path(__file__).with_name("table_rebuild_child.py")), table, stage],
                           env={**os.environ, "PYTHONPATH": os.pathsep.join([".", "fluid"])},
                           capture_output=True, text=True, timeout=60, cwd=Path(__file__).resolve().parents[2])
    assert child.returncode == -signal.SIGKILL, child.stdout + child.stderr
    if stage == "swapped":
        assert oid(table) != old and leftovers() == []
    else:
        assert oid(table) == old
        assert leftovers(), "nothing was left, so this kill tested nothing"
    # The app keeps writing before anything was cleaned up.
    with connection() as conn, conn, conn.cursor() as cur:
        insert(cur, table, "rebuild-0", 70_000)
        cur.execute(f"UPDATE {table} SET payload = '{{}}' WHERE seq = 70000 AND session_id = 'rebuild-0'")
        cur.execute(f"DELETE FROM {table} WHERE seq = 70000 AND session_id = 'rebuild-0'")
    deadline = time.monotonic() + 10
    while not rebuild.clean_up():  # until PostgreSQL has noticed the dead client
        assert time.monotonic() < deadline
        time.sleep(0.1)
    assert leftovers() == []
    assert described(table) == before
    assert fingerprint(table) == rows


@pytest.mark.parametrize("damage", [
    "UPDATE {0} SET event = jsonb_set(event, '{{exact}}', '1.500') WHERE session_id = 'rebuild-1' AND seq = 100",
    "DELETE FROM {0} WHERE session_id = 'rebuild-1' AND seq = 100",
    "INSERT INTO {0} VALUES ('rebuild-1', 1000000, '{{}}')",
    "UPDATE {0} SET event = '1' WHERE session_id = 'rebuild-0' AND seq = 0",
    "INSERT INTO {0} VALUES ('rebuild-', 0, '{{}}')",
    "DELETE FROM {0} WHERE session_id = 'rebuild-2' AND seq = 398",
    "INSERT INTO {0} VALUES ('rebuild-9', 0, '{{}}')",
], ids=["equal-number-other-digits", "missing-row", "extra-row", "first-row", "before-the-first-row",
        "last-row", "past-the-last-row"])
def test_a_damaged_copy_is_never_used(monkeypatch, caplog, damage):
    table = "fluid_session_events"
    only(monkeypatch, table)
    seed(table)
    before, rows, old = described(table), fingerprint(table), oid(table)
    at(monkeypatch, "vacuumed", lambda: run(damage.format(table + rebuild.SHADOW)))
    with caplog.at_level(logging.ERROR, logger=rebuild.__name__):
        result = rebuild.run_pass()
    assert result["result"] == "kept the original" and "differs from the original in 1 rows" in result["reason"]
    assert result["bytes_returned"] == 0
    assert [r.levelno for r in caplog.records] == [logging.ERROR]
    assert (oid(table), described(table), fingerprint(table)) == (old, before, rows)
    assert leftovers() == []
    assert rebuild.run_pass() == {"result": "nothing to do"}, "a failed table rests before the next attempt"


def test_a_definition_changed_meanwhile_keeps_the_original(monkeypatch):
    table = "sync_records"
    only(monkeypatch, table)
    seed(table)
    at(monkeypatch, "compared", lambda: run("CREATE INDEX rebuild_late ON sync_records(clock)"))
    try:
        result = rebuild.run_pass()
        assert result["result"] == "kept the original" and "definition changed" in result["reason"]
        assert run("SELECT to_regclass('rebuild_late') IS NOT NULL AS there")[0]["there"]
    finally:
        run("DROP INDEX rebuild_late")


def test_a_statistics_target_set_on_an_index_meanwhile_is_not_lost(monkeypatch):
    table = "sync_records"
    only(monkeypatch, table)
    seed(table)
    run("CREATE INDEX rebuild_index ON sync_records((clock * 2))")
    at(monkeypatch, "compared", lambda: run("ALTER INDEX rebuild_index ALTER COLUMN 1 SET STATISTICS 500"))
    try:
        result = rebuild.run_pass()
        assert result["result"] == "kept the original" and "definition changed" in result["reason"]
    finally:
        run("DROP INDEX rebuild_index")


@pytest.fixture
def no_sync_index(monkeypatch):
    """Without the two indexes that ``sync_record_index`` builds, before and after."""
    def drop():
        run(f"DROP INDEX IF EXISTS {sync_record_index.INDEX}, {sync_record_index.CONFLICT_INDEX}")

    monkeypatch.setattr(sync_record_index, "_next_cleanup", float("inf"))
    drop()
    yield
    drop()


def test_a_partial_covering_index_is_recreated_exactly(monkeypatch, no_sync_index):
    """The real one, which every sync read depends on."""
    table = "sync_records"
    only(monkeypatch, table)
    seed(table)
    assert sync_record_index.run_pass() and sync_record_index.ready()
    before = described(table)
    index = next(i for i in before["indexes"] if i["name"] == sync_record_index.INDEX)
    assert ("(collection, record_id) INCLUDE (origin_device_id, content_hash, deleted) "
            "WHERE (collection <> 'session_events'::text)") in index["sql"]
    old = oid(table)
    assert rebuild.run_pass()["result"] == "rebuilt"
    assert described(table) == before and oid(table) != old
    assert sync_record_index.ready() and sync_record_index.run_pass()


JOINED_PROMPTS = "idx_fluid_nodes_joined_prompts"
JOINED = """jsonb_typeof(message->'submitted_prompt') = 'number'
  AND CASE WHEN jsonb_typeof(message->'submitted_prompt') = 'number'
      THEN (message->>'submitted_prompt')::numeric > COALESCE(length(
        jsonb_path_query_first(message, '$.content[*] ? (@.kind == "text")')->>'text'), 0) END"""


@pytest.fixture
def joined_prompts(monkeypatch):
    """Chat search's partial expression index, and rows inside and outside it. Yields its builder."""
    table = "fluid_session_nodes"
    only(monkeypatch, table)
    seed(table)
    with connection() as conn, conn, conn.cursor() as cur:
        for n, prompt in enumerate((9, 5.5, 4, 0, "9", None, ...) * 3):
            message = {"role": "user", "content": [{"kind": "image"}, {"kind": "text", "text": "four"}]}
            insert(cur, table, f"rebuild-{n % 2}", 1000 + n,
                   message if prompt is ... else {**message, "submitted_prompt": prompt})

    def build(timeout="0"):
        with connection() as conn, conn.cursor() as cur:
            conn.autocommit = True
            cur.execute(f"SET statement_timeout = '{timeout}'")
            cur.execute(f"CREATE INDEX CONCURRENTLY {JOINED_PROMPTS} ON {table} (session_id) WHERE {JOINED}")

    run(f"DROP INDEX IF EXISTS {JOINED_PROMPTS}")
    yield build
    run(f"DROP INDEX IF EXISTS {JOINED_PROMPTS}")


def through_joined_prompts():
    """The index as PostgreSQL describes it, and what a query that uses it finds."""
    query = f"SELECT session_id, node_id FROM fluid_session_nodes WHERE {JOINED}"
    with connection() as conn, conn.cursor() as cur:
        cur.execute("SET enable_seqscan = off")
        cur.execute("EXPLAIN " + query)
        plan = " ".join(row["QUERY PLAN"] for row in cur.fetchall())
        assert JOINED_PROMPTS in plan, plan
        cur.execute(query)
        rows = sorted((row["session_id"], row["node_id"]) for row in cur.fetchall())
        cur.execute("SELECT pg_get_indexdef(indexrelid) AS sql, indisvalid FROM pg_index "
                    "WHERE indexrelid = to_regclass(%s)", (JOINED_PROMPTS,))
        return rows, dict(cur.fetchone())


def test_a_partial_expression_index_is_recreated_exactly(joined_prompts):
    joined_prompts()
    before, old = through_joined_prompts(), oid("fluid_session_nodes")
    assert len(before[0]) == 6 and before[1]["indisvalid"]  # 9 and 5.5 are over four letters
    assert rebuild.run_pass()["result"] == "rebuilt"
    assert oid("fluid_session_nodes") != old
    assert through_joined_prompts() == before


def test_an_index_from_an_interrupted_build_only_postpones_the_rebuild(joined_prompts):
    table = "fluid_session_nodes"
    with connection() as writer:
        insert(writer.cursor(), table, "rebuild-open", 1)  # the build waits for this open write
        with pytest.raises(psycopg2.errors.QueryCanceled):
            joined_prompts(timeout="500ms")
    invalid = "SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(%s)"
    assert run(invalid, (JOINED_PROMPTS,)) == [{"indisvalid": False}]
    old, rows = oid(table), fingerprint(table)
    assert rebuild.run_pass() == {"table": table, "result": "skipped", "reason": "it has an unfinished index"}
    assert (oid(table), fingerprint(table), leftovers()) == (old, rows, [])
    assert run(invalid, (JOINED_PROMPTS,)) == [{"indisvalid": False}]  # its builder's to repair
    assert not run("SELECT 1 FROM system_settings WHERE key = %s", (rebuild.STATE_KEY,)), "no wait, no interruption"
    run(f"DROP INDEX {JOINED_PROMPTS}")
    joined_prompts()
    assert rebuild.run_pass()["result"] == "rebuilt"  # the next pass, without a rest


@pytest.mark.parametrize("finished", [True, False], ids=["added", "still-building"])
def test_an_index_added_during_the_copy_ends_the_rebuild(monkeypatch, no_sync_index, finished):
    """The new index stays on the original, and nothing after the copy is done."""
    table = "sync_records"
    only(monkeypatch, table)
    seed(table)
    monkeypatch.setattr(rebuild, "SPACE_CHECK_SECONDS", 0)
    rows, old, stages, builder = fingerprint(table), oid(table), [], []

    with connection() as writer:
        def add():
            if not finished:  # a concurrent build waits for this open write
                insert(writer.cursor(), table, "rebuild-open", 1)
            builder.append(threading.Thread(target=sync_record_index.run_pass))
            builder[0].start()
            if finished:
                builder[0].join(20)
            deadline = time.monotonic() + 20
            while not run("SELECT 1 FROM pg_class WHERE relname = %s", (sync_record_index.INDEX,)):
                assert time.monotonic() < deadline
                time.sleep(0.02)

        def reached(stage):
            stages.append(stage)
            if stages.count("batch") == 1 and stage == "batch":
                add()

        monkeypatch.setattr(rebuild, "_reached", reached)
        remove = rebuild._remove

        def finish_build_then_remove(*args):
            writer.rollback()
            builder[0].join(20)
            return remove(*args)

        monkeypatch.setattr(rebuild, "_remove", finish_build_then_remove)
        result = rebuild.run_pass()
        assert result["result"] == "kept the original" and "definition changed" in result["reason"]
        assert stages == ["created", "batch"]
        assert (oid(table), fingerprint(table)) == (old, rows)
        assert sync_record_index.ready()
        assert leftovers() == []


def test_a_refusal_is_no_interruption_even_if_the_clean_up_has_to_wait(monkeypatch, no_sync_index):
    """The index build still holds the schema lock when the clean-up gives up."""
    table = "sync_records"
    only(monkeypatch, table)
    seed(table)
    monkeypatch.setattr(rebuild, "SPACE_CHECK_SECONDS", 0)
    with base.get_db() as conn:
        rebuild._record(conn.cursor(), table, "stopped", 0, 2)

    def state():
        return json.loads(run("SELECT value FROM system_settings WHERE key = %s", (rebuild.STATE_KEY,))[0]["value"])[table]

    builder = threading.Thread(target=sync_record_index.run_pass)
    with connection() as writer:
        def build():
            insert(writer.cursor(), table, "rebuild-open", 1)  # the build waits for this open write
            builder.start()
            deadline = time.monotonic() + 20
            while not run("SELECT 1 FROM pg_class WHERE relname = %s", (sync_record_index.INDEX,)):
                assert time.monotonic() < deadline
                time.sleep(0.02)

        at(monkeypatch, "batch", build)
        result = rebuild.run_pass()
        assert result["result"] == "kept the original" and "definition changed" in result["reason"]
        assert builder.is_alive() and leftovers(), "the clean-up did not have to wait, so this test proves nothing"
        known = state()
        assert (known["result"], known["interrupted"]) == ("kept the original", 2)
        assert known["not_before"] - known["at"] == rebuild.REST_FAILED
    builder.join(20)
    assert rebuild.clean_up() and leftovers() == []
    assert state() == known


@pytest.mark.parametrize("step", ["created", "swapped"])
def test_the_daily_index_cleanup_and_the_rebuild_do_not_block_anyone(monkeypatch, no_sync_index, step):
    """The sync pass's long VACUUM holds the table exactly when the rebuild wants to
    add its trigger or to swap. The rebuild sees that and stays away, comes after
    it, both finish, and a writer never waits behind the two."""
    table = "sync_records"
    only(monkeypatch, table)
    seed(table)
    assert sync_record_index.run_pass()
    monkeypatch.setattr(sync_record_index, "_UNMARKED_PAGES_MAX", -1)
    ddl, times, results, failures, done = history_indexing._concurrent_ddl, {}, {}, [], threading.Event()
    long_lock, armed, refused = history_indexing.long_lock, [step == "created"], []

    def slowly(cur, name, statement):
        if statement.startswith("VACUUM"):
            # Three seconds at least, on any machine: the rebuild asks again after one, and
            # looks for a lock older than one. It reads every page of the table once and
            # sleeps four delays, the most there is, after each. The indexes would only add
            # time, how much depends on the dead rows.
            cur.execute("SELECT pg_relation_size(%s) / current_setting('block_size')::int AS pages", (table,))
            cur.execute(f"SET vacuum_cost_delay = {3000 / 4 / cur.fetchone()['pages']}")
            for setting, value in (("limit", 1), ("page_hit", 4), ("page_miss", 4)):
                cur.execute(f"SET vacuum_cost_{setting} = {value}")
            assert "INDEX_CLEANUP ON" in statement
            statement = statement.replace("INDEX_CLEANUP ON", "DISABLE_PAGE_SKIPPING, INDEX_CLEANUP OFF")
        ddl(cur, name, statement)
        times["cleaned"] = time.monotonic()

    monkeypatch.setattr(history_indexing, "_concurrent_ddl", slowly)

    def clean_up():
        results["cleanup"] = sync_record_index.run_pass()

    def write():
        try:
            with connection() as conn, conn.cursor() as cur:
                cur.execute("SET lock_timeout = '500ms'")
                n = 80_000
                while not done.is_set():
                    n += 1
                    insert(cur, table, "rebuild-0", n)
                    conn.commit()
                    time.sleep(0.01)
        except psycopg2.Error as exc:
            failures.append(exc)

    cleaner, writer = threading.Thread(target=clean_up), threading.Thread(target=write)

    def start_cleanup():
        monkeypatch.setattr(sync_record_index, "_next_cleanup", 0.0)
        cleaner.start()
        deadline = time.monotonic() + 20
        while not run("SELECT 1 FROM pg_locks l JOIN pg_stat_activity a USING (pid) WHERE l.granted "
                      "AND l.relation = to_regclass(%s) AND l.mode = 'ShareUpdateExclusiveLock' "
                      "AND a.query LIKE 'VACUUM%%'", (table,)):
            assert time.monotonic() < deadline and "cleanup" not in results
            time.sleep(0.01)
        times["holds"] = time.monotonic()

    def reached(stage):
        times.setdefault(stage, time.monotonic())
        armed[0] = armed[0] or (stage == "compared" and step == "swapped")

    def asked(cur, name, *, autovacuum=True):
        """The rebuild is about to take the table for this step: now the VACUUM gets it first."""
        if armed[0] and "holds" not in times:
            start_cleanup()
        busy = long_lock(cur, name, autovacuum=autovacuum)
        # An autovacuum of the table is not what this is about.
        if busy and "holds" in times and "cleaned" not in times and long_lock(cur, name, autovacuum=False):
            refused.append(time.monotonic() - times["holds"])
        return busy

    monkeypatch.setattr(rebuild, "_reached", reached)
    monkeypatch.setattr(history_indexing, "long_lock", asked)
    writer.start()
    try:
        result = rebuild.run_pass()
        cleaner.join(30)
    finally:
        done.set()
        writer.join(10)
    assert result["result"] == "rebuilt" and results["cleanup"] is True
    assert refused, "the cleanup was over before the two could meet"
    assert times[step] > times["cleaned"]
    assert not failures, failures
    assert sync_record_index.ready()


def test_unsupported_shapes_are_left_alone(monkeypatch):
    table = "sync_records"
    only(monkeypatch, table)
    seed(table)
    old = oid(table)
    for make, undo, reason in (
        ("CREATE VIEW rebuild_view AS SELECT clock FROM sync_records", "DROP VIEW rebuild_view", "view"),
        ("CREATE TABLE rebuild_child(c text, r text, FOREIGN KEY (c, r) REFERENCES sync_records)",
         "DROP TABLE rebuild_child", "foreign key"),
        ("ALTER TABLE sync_records ADD COLUMN twice bigint GENERATED ALWAYS AS (clock * 2) STORED",
         "ALTER TABLE sync_records DROP COLUMN twice", "generated column"),
        ("ALTER TABLE sync_records ALTER COLUMN clock SET STATISTICS 500",
         "ALTER TABLE sync_records ALTER COLUMN clock SET STATISTICS -1", "single columns"),
        ("CREATE INDEX rebuild_index ON sync_records((clock * 2)); "
         "ALTER INDEX rebuild_index ALTER COLUMN 1 SET STATISTICS 500", "DROP INDEX rebuild_index", "index columns"),
        # Such a writer would have no right to write the copy.
        ("GRANT INSERT ON sync_records TO PUBLIC", "REVOKE INSERT ON sync_records FROM PUBLIC", "write grants"),
    ):
        run(make)
        try:
            result = rebuild.run_pass()
        finally:
            run(undo)
        assert result["result"] == "skipped" and reason in result["reason"], result
    assert oid(table) == old


@pytest.fixture
def other_role():
    """A role this one may act as. CI's unprivileged role is given one."""
    role = "rebuild_grants_test"
    held = run("SELECT rolsuper, EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %s) AS there FROM pg_roles "
               "WHERE rolname = current_user", (role,))[0]
    if not held["there"]:
        if not held["rolsuper"]:
            pytest.skip(f"needs the {role} role or a superuser")
        run(f"CREATE ROLE {role}")
    yield role
    if not held["there"]:
        run(f"DROP ROLE {role}")


def test_a_grant_made_by_another_role_is_left_alone(monkeypatch, other_role):
    table = "sync_records"
    only(monkeypatch, table)
    seed(table)
    old = oid(table)
    run(f"GRANT SELECT ON sync_records TO {other_role} WITH GRANT OPTION; "
        f"SET ROLE {other_role}; GRANT SELECT ON sync_records TO PUBLIC; RESET ROLE")
    try:
        result = rebuild.run_pass()
    finally:
        run(f"REVOKE SELECT ON sync_records FROM {other_role} CASCADE")
    assert result["result"] == "skipped" and "grants made by them" in result["reason"], result
    assert oid(table) == old


def test_disk_space_is_checked_before_and_during_the_copy(monkeypatch, caplog):
    table = "sync_ops"
    only(monkeypatch, table)
    seed(table)
    old = oid(table)
    free = [10 ** 6]
    monkeypatch.setattr(history_indexing, "_volumes", lambda cur, size: [("data", 1, free[0], size)])
    with caplog.at_level(logging.INFO, logger=rebuild.__name__):
        result = rebuild.run_pass()
    assert result["result"] == "skipped" and "free some disk space" in result["reason"]
    assert len(caplog.records) == 1 and "Not returning the free space of sync_ops" in caplog.text
    # Enough at the start, filled up by something else during the copy.
    free[0] = 10 ** 12
    monkeypatch.setattr(rebuild, "SPACE_CHECK_SECONDS", 0)
    at(monkeypatch, "batch", lambda: free.__setitem__(0, 0))
    result = rebuild.run_pass()
    assert result["result"] == "kept the original" and "free some disk space" in result["reason"]
    assert oid(table) == old


def test_disk_space_is_checked_during_a_long_rest(monkeypatch):
    table = "sync_ops"
    only(monkeypatch, table)
    seed(table)
    free, dropped = [10 ** 12], []
    monkeypatch.setattr(history_indexing, "_volumes", lambda cur, size: [("data", 1, free[0], size)])
    monkeypatch.setattr(rebuild, "SPACE_CHECK_SECONDS", 0.3)
    monkeypatch.setattr(rebuild._Rebuild, "_rest", staticmethod(lambda flushed: 8.0))

    def full():
        free[0] = 0
        dropped.append(time.monotonic())

    at(monkeypatch, "batch", full)
    result = rebuild.run_pass()
    assert result["result"] == "kept the original" and "free some disk space" in result["reason"]
    assert time.monotonic() - dropped[0] < 4


@pytest.mark.parametrize("stage", ["copied", "index built"])
def test_disk_space_is_checked_after_the_copy_too(monkeypatch, stage):
    table = "session_events"
    only(monkeypatch, table)
    seed(table)
    assert sum(not i["primary"] for i in described(table)["indexes"]) > 1
    old, free, asked, stages = oid(table), [10 ** 12], [], []

    def volumes(cur, size):
        asked.append(size)
        return [("data", 1, free[0], size)]

    def reached(name):
        stages.append(name)
        if name == stage:
            free[0] = 0

    monkeypatch.setattr(history_indexing, "_volumes", volumes)
    monkeypatch.setattr(rebuild, "_reached", reached)
    result = rebuild.run_pass()
    assert result["result"] == "kept the original" and "free some disk space" in result["reason"]
    assert stages.count("index built") == (stage == "index built") and "indexed" not in stages
    assert asked[0] > asked[-1] > 0  # less to do than at the start, but not nothing
    assert oid(table) == old and leftovers() == []


@pytest.mark.parametrize("problem", ["disk", "prepared", "stop"])
def test_a_long_index_build_is_ended_when_it_must_not_go_on(monkeypatch, problem):
    """The build waits for an old snapshot here, for longer than the test may take."""
    table = "sync_ops"
    only(monkeypatch, table)
    seed(table)
    old, free, stop, started = oid(table), [10 ** 12], threading.Event(), []
    monkeypatch.setattr(rebuild, "WATCH_SECONDS", 0.1)
    monkeypatch.setattr(history_indexing, "_volumes", lambda cur, size: [("data", 1, free[0], size)])
    prepared = []
    monkeypatch.setattr(rebuild, "_prepared", lambda cur: prepared and prepared[0] or None)
    with connection() as reader:
        def hold():
            cur = reader.cursor()
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            cur.execute("SELECT 1")

            def later():
                deadline = time.monotonic() + 20
                while not run("SELECT 1 FROM pg_stat_activity WHERE query LIKE 'CREATE INDEX CONCURRENTLY%%' "
                              "AND wait_event_type = 'Lock'") and time.monotonic() < deadline:
                    time.sleep(0.02)
                started.append(time.monotonic())
                {"disk": lambda: free.__setitem__(0, 0), "stop": stop.set,
                 "prepared": lambda: prepared.append("a prepared transaction")}[problem]()
                if not finished.wait(10):
                    reader.rollback()  # or the build, and this test, would wait for ever

            threading.Thread(target=later).start()

        at(monkeypatch, "deletes applied", hold)
        finished = threading.Event()
        result = rebuild.run_pass(stop=stop)
        finished.set()
        assert started and time.monotonic() - started[0] < 5
    if problem == "stop":
        assert result["result"] == "stopped"
    else:
        assert result["result"] == "kept the original"
        assert {"disk": "free some disk space", "prepared": "prepared transaction"}[problem] in result["reason"]
    assert oid(table) == old and leftovers() == []


def test_a_prepared_transaction_postpones_the_rebuild(monkeypatch):
    """At the start the table is skipped; later the rebuild waits until it is gone."""
    table = "sync_records"
    only(monkeypatch, table)
    seed(table)
    waiting, looked = ["a prepared transaction"], []

    def prepared(cur):
        looked.append(time.monotonic())
        return waiting[0] if waiting else None

    monkeypatch.setattr(rebuild, "_prepared", prepared)
    assert rebuild.run_pass() == {"table": table, "result": "skipped", "reason": waiting[0]}
    waiting.clear()
    stages, finish = [], rebuild._Rebuild._finish

    def appear():
        waiting.append("a prepared transaction")
        threading.Timer(0.6, waiting.clear).start()
        looked.clear()

    def reached(name):
        stages.append(name)
        if name == "copied":
            appear()
        elif name in ("waited", "swapped"):
            assert not waiting and len(looked) > 1, "it did not wait"

    def appear_before_the_lock(self):
        appear()
        finish(self)

    monkeypatch.setattr(rebuild, "_reached", reached)
    monkeypatch.setattr(rebuild._Rebuild, "_finish", appear_before_the_lock)
    assert rebuild.run_pass()["result"] == "rebuilt"
    assert "waited" in stages and "swapped" in stages


def test_a_really_prepared_transaction_is_seen(monkeypatch):
    if run("SHOW max_prepared_transactions")[0]["max_prepared_transactions"] == "0":
        pytest.skip("this server allows no prepared transactions")
    table = "sync_records"
    only(monkeypatch, table)
    seed(table)
    results = []

    def look():
        with base.get_db() as conn:
            return rebuild._prepared(conn.cursor())

    assert look() is None
    with connection() as conn:
        conn.tpc_begin(conn.xid(1, "rebuild", "test"))
        run_id = "rebuild-1"
        row = run(f"SELECT collection, record_id FROM {table} WHERE origin_device_id = %s LIMIT 1", (run_id,))[0]

        def delete():  # reaches the copy again: it commits after the copy read the row
            conn.cursor().execute(f"DELETE FROM {table} WHERE collection = %s AND record_id = %s",
                                  (row["collection"], row["record_id"]))
            conn.tpc_prepare()

        at(monkeypatch, "created", delete)
        thread = threading.Thread(target=lambda: results.append(rebuild.run_pass()))
        thread.start()
        try:
            time.sleep(2)
            assert not results and look()
        finally:
            conn.tpc_commit()
            thread.join(30)
    assert results[0]["result"] == "rebuilt", results
    assert not run(f"SELECT 1 FROM {table} WHERE collection = %s AND record_id = %s",
                   (row["collection"], row["record_id"]))


def test_a_database_that_is_not_this_workers_own_is_skipped(monkeypatch):
    only(monkeypatch, "sync_ops")
    seed("sync_ops")
    monkeypatch.setattr(history_indexing, "_volumes", REAL_VOLUMES)
    result = rebuild.run_pass()
    assert result["result"] == "skipped" and "not this worker's own managed database" in result["reason"]


def test_the_rest_after_a_rebuild_depends_on_what_came_back(monkeypatch):
    table = "fluid_session_events"
    only(monkeypatch, table)
    seed(table)

    def rest():
        state = json.loads(run("SELECT value FROM system_settings WHERE key = %s", (rebuild.STATE_KEY,))[0]["value"])
        return state[table]["result"], round((state[table]["not_before"] - time.time()) / rebuild.DAY)

    assert rebuild.run_pass()["result"] == "rebuilt"
    assert rest() == ("rebuilt", 7)
    assert rebuild.run_pass() == {"result": "nothing to do"}
    # The estimate keeps promising a lot and nothing comes back: rest much longer.
    monkeypatch.setattr(rebuild, "MIN_RECLAIM_SHARE", 0.25)
    monkeypatch.setattr(rebuild, "estimate_live_bytes", lambda cur, table: 0)
    monkeypatch.setattr(rebuild, "time", type("Later", (), {
        "time": staticmethod(lambda: time.time() + 8 * rebuild.DAY),
        "monotonic": staticmethod(time.monotonic), "sleep": staticmethod(time.sleep)}))
    assert rebuild.run_pass()["result"] == "rebuilt"
    assert rest() == ("rebuilt", 38)
    assert rebuild.run_pass() == {"result": "nothing to do"}


def test_interrupted_rebuilds_wait_longer_and_let_other_tables_go_first(monkeypatch):
    """A computer that is on for minutes a day must not copy the same rows every day,
    nor keep the smaller tables from their turn."""
    large, small, hours = "fluid_session_events", "sync_records", [0.0]
    monkeypatch.setattr(rebuild, "TABLES", (large, small))
    seed(large, 1500)
    seed(small)
    monkeypatch.setattr(rebuild, "time", type("Later", (), {
        "time": staticmethod(lambda: time.time() + hours[0] * 3600),
        "monotonic": staticmethod(time.monotonic), "sleep": staticmethod(time.sleep)}))

    def state(table):
        found = json.loads(run("SELECT value FROM system_settings WHERE key = %s", (rebuild.STATE_KEY,))[0]["value"])[table]
        return found["interrupted"], round((found["not_before"] - rebuild.time.time()) / 3600)

    def interrupted():
        stop, counted = threading.Event(), []

        def reached(stage):
            if stage == "created":
                counted.append(state(large))  # a crash from here on writes nothing any more
                stop.set()

        monkeypatch.setattr(rebuild, "_reached", reached)
        result = rebuild.run_pass(stop=stop)
        monkeypatch.setattr(rebuild, "_reached", lambda stage: None)
        assert (result["table"], result["result"]) == (large, "stopped")
        assert counted == [state(large)]
        return state(large)

    assert interrupted() == (1, 1)
    hours[0] += 2
    result = rebuild.run_pass()
    assert (result["table"], result["result"]) == (small, "rebuilt"), "the interrupted one is larger, but had its turn"
    for expected in ((2, 24), (3, 72), (4, 168), (5, 168)):
        assert interrupted() == expected
        hours[0] += expected[1] - 1
        assert rebuild.run_pass().get("table") != large
        hours[0] += 2
        run("UPDATE system_settings SET value = (value::jsonb - %s)::text WHERE key = %s", (small, rebuild.STATE_KEY))
        monkeypatch.setattr(rebuild, "TABLES", (large,))
    assert rebuild.run_pass()["result"] == "rebuilt"
    assert state(large)[0] == 0


def test_only_a_table_with_enough_free_space_is_chosen(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(history_indexing, "_volumes", lambda cur, size: [])
    only(monkeypatch, "sync_records")
    seed("sync_records", 3000)
    size = run("SELECT pg_table_size('sync_records') AS n")[0]["n"]
    assert rebuild.run_pass() == {"result": "nothing to do"}  # far below 512 MB
    monkeypatch.setattr(rebuild, "MIN_RECLAIM_BYTES", size // 4)
    assert rebuild.run_pass()["result"] == "rebuilt"  # the half that seed() deleted
    run("DELETE FROM system_settings WHERE key = %s", (rebuild.STATE_KEY,))
    assert rebuild.run_pass() == {"result": "nothing to do"}  # full again, so not worth it


def test_the_estimate_leaves_dropped_columns_out(monkeypatch):
    seed("sync_records", 3000)
    with base.get_db() as conn:
        live = rebuild.estimate_live_bytes(conn.cursor(), "sync_records")
    run("ALTER TABLE sync_records ADD COLUMN copy text GENERATED ALWAYS AS (content_hash || 'x') STORED")
    size = run("SELECT pg_table_size('sync_records') AS n")[0]["n"]
    run("ALTER TABLE sync_records DROP COLUMN copy")
    with base.get_db() as conn:
        after = rebuild.estimate_live_bytes(conn.cursor(), "sync_records")
    assert after == live < size * 0.75


def test_an_old_snapshot_holds_the_swap_and_a_new_one_sees_every_row(monkeypatch):
    """A state copy for another worker reads several tables from one snapshot. One
    from before the copy would find its rows missing in the new table."""
    table = "sync_records"
    only(monkeypatch, table)
    seed(table)
    compared = threading.Event()
    results = []
    with connection() as old, connection() as new:
        reader = old.cursor()
        reader.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        reader.execute("SELECT 1")
        late = new.cursor()

        def snapshot():
            late.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            late.execute("SELECT 1")
            compared.set()

        at(monkeypatch, "compared", snapshot)
        # Hold the old transaction only until the deletes were applied would let it
        # end too early: it must still block the swap itself.
        monkeypatch.setattr(rebuild._Rebuild, "_wait_for", _wait_only_before_swap(rebuild._Rebuild._wait_for))
        thread = threading.Thread(target=lambda: results.append(rebuild.run_pass()))
        thread.start()
        assert compared.wait(20)
        time.sleep(0.5)
        assert not results
        reader.execute(f"SELECT count(*) AS n FROM {table} WHERE origin_device_id LIKE 'rebuild-%%'")
        assert reader.fetchone()["n"] == ROWS
        old.commit()
        thread.join(20)
        assert results[0]["result"] == "rebuilt", results
        late.execute(f"SELECT count(*) AS n FROM {table} WHERE origin_device_id LIKE 'rebuild-%%'")
        assert late.fetchone()["n"] == ROWS


def _wait_only_before_swap(wait):
    calls = []

    def waiting(self, transactions):
        calls.append(transactions)
        if len(calls) > 1:
            wait(self, transactions)
    return waiting


def test_a_second_process_never_joins_in(monkeypatch):
    table = "sync_records"
    only(monkeypatch, table)
    seed(table)
    second = []

    def other():
        second.append(rebuild.run_pass())
        second.append(rebuild.clean_up())

    at(monkeypatch, "copied", other)
    assert rebuild.run_pass()["result"] == "rebuilt"
    assert second == [{"result": "already running"}, False]


def test_startup_cleans_up_inside_its_own_lock():
    """init_core calls it with the boot lock held, which must not be the lock it needs."""
    from app.db.database import boot_init_lock
    run(f"CREATE TABLE sync_records{rebuild.SHADOW}(a int)")
    with boot_init_lock():
        assert rebuild.clean_up()
        assert leftovers() == []


def test_startup_is_not_kept_waiting_during_the_copy(monkeypatch):
    from app.db.database import SCHEMA_INIT_LOCK_KEY
    table = "sync_records"
    only(monkeypatch, table)
    seed(table)
    free = {}

    def look(stage):
        with connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_xact_lock(%s) AS ok", (SCHEMA_INIT_LOCK_KEY,))
            free[stage] = cur.fetchone()["ok"]

    monkeypatch.setattr(rebuild, "_reached", look)
    assert rebuild.run_pass()["result"] == "rebuilt"
    assert len(free) > 6 and all(free.values()), free


@pytest.mark.parametrize("stage", ["created", "batch", "copied", "indexed", "range compared", "compared"])
def test_a_shutdown_ends_the_rebuild_quickly(monkeypatch, stage):
    table = "session_events"
    only(monkeypatch, table)
    seed(table)
    old, stop = oid(table), threading.Event()
    at(monkeypatch, stage, stop.set)
    started = time.monotonic()
    result = rebuild.run_pass(stop=stop)
    assert result["result"] == "stopped" and time.monotonic() - started < 5
    assert oid(table) == old and leftovers() == []


def test_a_busy_table_is_not_queued_for(monkeypatch):
    """Behind a long reader the swap waits without a lock request, so writers go on."""
    table = "sync_records"
    only(monkeypatch, table)
    seed(table)
    results = []
    with connection() as reader:
        def hold():
            reader.cursor().execute(f"SELECT 1 FROM {table} LIMIT 1")
            time.sleep(1.1)

        at(monkeypatch, "compared", hold)
        thread = threading.Thread(target=lambda: results.append(rebuild.run_pass()))
        thread.start()
        deadline = time.monotonic() + 20
        while not reader.info.transaction_status and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(1.5)
        for n in range(20):
            with connection() as conn, conn, conn.cursor() as cur:
                cur.execute("SET lock_timeout = '500ms'")
                insert(cur, table, "rebuild-0", 80_000 + n)
            time.sleep(0.05)
        assert not results
        reader.commit()
        thread.join(20)
    assert results[0]["result"] == "rebuilt", results


def test_search_finds_old_text_and_indexes_new_messages(monkeypatch):
    from app.core.provider import fluid_pg_store as recall
    monkeypatch.setattr(recall, "_my_device_id", lambda: "test-local")

    def say(cur, node, text):
        cur.execute("INSERT INTO fluid_session_nodes(session_id, node_id, ts, message) VALUES ('rebuild-chat', %s, 1, %s)",
                    (node, Json({"role": "user", "content": [{"kind": "text", "text": text}]})))

    def found(word):
        return [hit.session_id for hit in recall._search_sync([word], 10, None)]

    with connection() as conn, conn, conn.cursor() as cur:
        say(cur, "one", "beforethe rebuildneedle")
    for table in ("fluid_session_nodes", "session_events"):
        only(monkeypatch, table)
        assert rebuild.run_pass()["result"] == "rebuilt"
    assert found("rebuildneedle") == ["rebuild-chat"]
    with connection() as conn, conn, conn.cursor() as cur:
        say(cur, "two", "afterneedle")
        assert session_recall.ready(cur)
    assert found("afterneedle") == ["rebuild-chat"]
    run("DELETE FROM fluid_session_nodes WHERE session_id = 'rebuild-chat' AND node_id = 'one'")
    assert found("rebuildneedle") == []


def test_maintenance_reports_the_rebuild(monkeypatch):
    from app.db import database
    only(monkeypatch, "sync_ops")
    seed("sync_ops")
    report = database.run_database_maintenance(skip_vacuum=True)["table_rebuild"]
    assert report["result"] == "rebuilt" and report["table"] == "sync_ops" and report["bytes_returned"] > 0
    json.dumps(report)  # the maintenance API returns it as it is


def test_the_kill_switch_starts_nothing(monkeypatch):
    monkeypatch.setenv(rebuild.ENABLED_ENV, "0")
    seed("sync_ops", 10)
    assert rebuild.run_pass() == {"result": "disabled"}
