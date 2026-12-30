# ruff: noqa: F811
"""A chat with packed display events syncs as if every event were still a row.

Two workers with their own PostgreSQL schemas and the real engine between them.
Blocks never travel: whatever a peer is sent must be what it was before packing.
"""
import json
import threading
import time

import httpx
import psycopg2
import psycopg2.errors
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.api.auth import require_auth
from app.api.sessions_fork import fork_router
from app.db import (database, mobile_tool_identity, session_event_store as events_store, session_events as events_db,
                    session_recall, task_runs)
from app.db import network as store
from app.db.base import get_db
from app.network import catalog, engine, envelope, handoff, peer_snapshot, policy, transcripts, transport
from tests.api.test_sessions_fork_inheritance import PARENT_SID, _seed_parent
from tests.core.network.harness import exchange
from tests.core.network.test_control import _served_client
from tests.core.network.test_transcript_op_retention_postgres import cluster, pg_workers, transcript  # noqa: F401
from tests.core.network.test_transport import ServedBy
from tests.db import session_event_cases as cases
from tests.db.session_event_cases import CHAT

COLL = "session_events"
#: Sorts between the record ids of CHAT and its neighbours in a text order.
NEIGHBOURS = ("chat-packe", CHAT + "2", "zz")


def publish(worker):
    with worker.active():
        catalog.publish_owned()
        catalog.publish_events(recent_only=False, limit=100_000)


def make_chat(worker, session_id=CHAT, turns=cases.TURNS):
    with worker.active():
        database.create_session(session_id=session_id, profile_id="default", project_id=None, title=session_id)
        for name in turns:
            events_db.append_events(session_id, [
                {**event, "id": event["id"].replace(CHAT, session_id)} for event in cases.turn_events(name)])
        cases.age(session_id)
    publish(worker)


def forget_ops(worker):
    """What op retention leaves of a transcript: the stream's head."""
    worker.sql("DELETE FROM sync_ops WHERE collection = %s AND seq < (SELECT MAX(seq) FROM sync_ops)", (COLL,))


def pack(worker, session_id=CHAT):
    forget_ops(worker)
    worker.sql("UPDATE sessions SET updated_at = '2026-01-02' WHERE id = %s", (session_id,))
    with worker.active():
        packed = cases.pack(session_id)
        assert packed["blocks"] > 3 and cases.counts(session_id)[0] < 15, packed
    return packed


def log(worker, session_id=CHAT):
    with worker.active():
        return events_db.get_events(session_id, 0, limit=10_000)


def versions(worker, session_id=CHAT):
    """Every event's version through the one accessor, hash included."""
    with worker.active(), store.get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT next_seq FROM session_event_counters WHERE session_id = %s", (session_id,))
        row = cursor.fetchone()
        ids = [f"{session_id}|{seq}" for seq in range(1, (row["next_seq"] if row else 0) + 5)]
        found = store.records_for_ids(cursor, COLL, ids)
        for record_id in ids[::17]:
            one = store.get_record(cursor, COLL, record_id)
            assert (one and one["clock"]) == (found.get(record_id) and found[record_id]["clock"])
        return {record_id: tuple(record[name] for name in ("clock", "origin_device_id", "content_hash", "deleted"))
                for record_id, record in found.items()}


@pytest.fixture
def pair(pg_workers, monkeypatch):
    events_store._left_out.clear()
    cases.small_blocks(monkeypatch)
    a, b = pg_workers("a"), pg_workers("b")
    for worker in (a, b):
        with worker.active():
            mobile_tool_identity.init_schema()  # The app creates it as it starts.
    with a.active():
        engine.create_network("Home", device_name="a")
        admission = engine.admit_device(device_id=b.device_id, signing_public=b.identity.signing_public,
                                        encryption_public=b.identity.encryption_public, name="b")
    with b.active():
        engine.enroll_from_response(admission, device_name="b")
        engine.finish_bootstrap()
    make_chat(a)
    result = exchange(a, b, limit=100_000)
    assert not result.rejected and log(a) == log(b)
    return a, b


def pages(worker, limit, **options):
    """Every state-copy page of the events, as the plaintext the peer opens."""
    found, after, offset = [], None, 0
    with worker.active(), store.get_db() as conn:
        conn.cursor().execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        ctx = engine.require_context()
        while True:
            chunk, after = engine.snapshot_page(COLL, offset, after_record_id=after, ctx=ctx, limit=limit,
                                                _conn=conn, **options)
            found.append(envelope.record_bytes(engine.open_snapshot_chunk(chunk, ctx=ctx)))
            offset += chunk["count"]
            if not chunk["more"]:
                return found


# ─── Sending ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("limit", [7, 50, 5000])
def test_state_copies_have_the_same_bytes_in_both_formats(pair, limit):
    a, _ = pair
    for name in NEIGHBOURS:
        make_chat(a, name, ("one",))
    # A tombstone of a packed event, one of an event nobody has, and a gap.
    a.sql("UPDATE sync_records SET deleted = TRUE WHERE record_id = %s", (f"{CHAT}|40",))
    a.sql("DELETE FROM session_events WHERE session_id = %s AND seq = 40", (CHAT,))
    before = {"1": pages(a, limit), "2": pages(a, limit, encoding="zlib")}
    legacy = _offset_pages(a, limit)
    pack(a)
    pack_small(a, NEIGHBOURS[1])
    assert {"1": pages(a, limit), "2": pages(a, limit, encoding="zlib")} == before
    assert _offset_pages(a, limit) == legacy


def pack_small(worker, session_id):
    forget_ops(worker)
    worker.sql("UPDATE sessions SET updated_at = '2026-01-02' WHERE id = %s", (session_id,))
    with worker.active():
        assert cases.pack(session_id)["blocks"]


def _offset_pages(worker, limit):
    found, offset = [], 0
    with worker.active():
        while True:
            chunk = engine.snapshot_chunk(COLL, offset, limit=limit)
            found.append(chunk["content_hash"])
            offset += chunk["count"]
            if not chunk["more"]:
                return found


def test_versions_and_catalog_answers_are_the_same(pair):
    a, b = pair
    before = [versions(a), versions(b)]
    assert len(before[0]) > 100
    pack(a)
    pack(b)
    assert [versions(a), versions(b)] == before
    # Nothing is new, so nothing is published again.
    ops = a.sql("SELECT COUNT(*) AS n FROM sync_ops")[0]["n"]
    publish(a)
    assert a.sql("SELECT COUNT(*) AS n FROM sync_ops")[0]["n"] == ops
    # Unpacked, every version is a row of its own again.
    for worker, held in zip(pair, before):
        with worker.active():
            assert cases.unpack_all()
        assert versions(worker) == held
        rows = worker.sql("SELECT COUNT(*) AS n FROM sync_records WHERE collection = %s AND record_id LIKE %s",
                          (COLL, f"{CHAT}|%"))[0]["n"]
        assert rows == len(held)
    publish(a)
    assert a.sql("SELECT COUNT(*) AS n FROM sync_ops")[0]["n"] == ops


def test_an_explicit_record_overrides_the_version_in_a_block(pair):
    a, _ = pair
    pack(a)
    first = a.sql("SELECT first_seq FROM session_event_blocks ORDER BY first_seq OFFSET 1 LIMIT 1")[0]["first_seq"]
    record_id = f"{CHAT}|{first}"
    a.sql("INSERT INTO sync_records (collection, record_id, clock, origin_device_id, content_hash, deleted, order_seq, "
          "updated_at) VALUES (%s, %s, 987654321, 'd', 'h', TRUE, %s, NOW())", (COLL, record_id, first))

    def seen():
        with a.active(), store.get_db() as conn:
            cursor = conn.cursor()
            return [(record["clock"], record["deleted"]) for record in (
                store.get_record(cursor, COLL, record_id),
                store.records_for_ids(cursor, COLL, [record_id, f"{CHAT}|{first + 1}"], hashes=False)[record_id],
                store.records_with_prefixes(cursor, COLL, [f"{CHAT}|"])[record_id],
                next(row for row in events_store.versions_after(cursor, None, 100_000)
                     if row["record_id"] == record_id))]

    assert seen() == [(987654321, True)] * 4
    with a.active():
        cases.unpack_all()
    assert seen() == [(987654321, True)] * 4


@pytest.mark.parametrize("change", [
    "set_byte(versions, 0, get_byte(versions, 0) # 1)",
    "set_byte(versions, length(versions) - 1, get_byte(versions, length(versions) - 1) # 1)",
    "(SELECT versions FROM session_event_blocks ORDER BY first_seq LIMIT 1)"])
def test_damaged_versions_are_never_a_partial_answer(pair, change):
    a, _ = pair
    pack(a)
    first = a.sql("SELECT first_seq FROM session_event_blocks ORDER BY first_seq OFFSET 1 LIMIT 1")[0]["first_seq"]
    a.sql(f"UPDATE session_event_blocks SET versions = {change} WHERE first_seq = %s", (first,))

    def record():
        with a.active(), store.get_db() as conn:
            store.get_record(conn.cursor(), COLL, f"{CHAT}|{first}")

    def unpack():
        with a.active():
            cases.unpack_all()

    for read in (record, unpack, lambda: versions(a), lambda: pages(a, 50)):
        with pytest.raises(events_store.DamagedBlockError, match="sync versions"):
            read()
    # The events themselves are whole, and the chat can be deleted.
    assert log(a)
    with a.active(), store.get_db() as conn:
        events_store.delete(conn.cursor(), CHAT, keep_versions=True)
    assert not a.sql("SELECT 1 FROM session_event_blocks")


def test_only_new_events_are_published_after_packing(pair):
    a, b = pair
    pack(a)
    pack(b)
    with a.active():
        events_db.append_events(CHAT, [{"type": "message.user", "payload": {"content": "back again"}}])
    publish(a)
    sent = a.sql("SELECT record_id FROM sync_ops WHERE collection = %s", (COLL,))
    assert len(sent) == 2  # the retained head and the new one
    exchange(a, b, limit=100_000)
    assert log(a) == log(b) and log(b)[-1]["payload"]["content"] == "back again"
    assert b.sql("SELECT COUNT(*) AS n FROM session_event_blocks")[0]["n"] > 3


async def test_a_new_worker_gets_the_whole_transcript_from_a_packed_chat(pair, pg_workers, monkeypatch):
    a, _ = pair
    pack(a)
    c = pg_workers("c")
    with a.active():
        admission = engine.admit_device(device_id=c.device_id, signing_public=c.identity.signing_public,
                                        encryption_public=c.identity.encryption_public, name="c")
    with c.active():
        engine.enroll_from_response(admission, device_name="c")
    served = ServedBy(a, "https://a.example.com")
    monkeypatch.setattr(transcripts, "_link", lambda device_id: transport.PeerLink(device_id, [served.base_url]))
    with c.active():
        async with httpx.AsyncClient(transport=served.transport()) as client:
            await transport.PeerLink(a.device_id, [served.base_url]).receive_state(client, engine.context())
            engine.finish_bootstrap()
            assert transcripts.pending()
            # A chat whose copy is still on its way is not packed.
            with store.get_db() as conn:
                assert events_store._in_use(conn.cursor(), CHAT, "2100-01-01")
            while transcripts.pending():
                assert await transcripts.run_once(client)
    assert log(c) == log(a) and versions(c) == versions(a)
    assert c.sql("SELECT COUNT(*) AS n FROM session_event_blocks")[0]["n"] == 0


# ─── Receiving ───────────────────────────────────────────────────────────────

def stored(worker, sid=""):
    def text(value):
        return bytes(value).hex() if isinstance(value, memoryview) else str(value)

    # Not when a record was written: an event that is a row is written again, as ever.
    return {table: [row for row in sorted(json.dumps({**row, "updated_at": None}, sort_keys=True, default=text)
                                          for row in worker.sql(f"SELECT * FROM {table}")) if sid in row]
            for table in ("session_events", "session_event_blocks", "sync_records", "session_event_counters")}


def deliver(a, b, ops, size):
    """``ops`` reach ``b``, ``size`` at a time, as if none of them had come before."""
    b.sql("DELETE FROM sync_ops WHERE origin_device_id = %s", (a.device_id,))
    with b.active():
        for start in range(0, len(ops), size):
            part = ops[start:start + size]
            b.sql("UPDATE sync_watermarks SET last_seq = %s WHERE origin_device_id = %s",
                  (part[0]["origin_seq"] - 1, a.device_id))
            result = engine.apply_batch(part)
            assert (result.applied + result.duplicate + result.lost, result.pending, result.reasons) == (len(part), 0, [])


@pytest.mark.parametrize("way", ["operations", "one operation", "state copy"])
def test_a_packed_event_that_arrives_again_changes_nothing(pair, way):
    a, b = pair
    with a.active():
        ops = [op for op in store.ops_since({}, limit=100_000) if op["collection"] == COLL]
        chunk = engine.snapshot_chunk(COLL, 0, limit=5000)
    assert len(ops) > 100
    pack(b)
    before = stored(b)
    if way == "state copy":
        with b.active():
            engine.apply_snapshot_chunk(chunk)
    else:
        deliver(a, b, ops, 1 if way == "one operation" else 100)
    assert stored(b)["session_events"] == before["session_events"]
    assert stored(b)["session_event_blocks"] == before["session_event_blocks"]
    assert stored(b)["sync_records"] == before["sync_records"]
    assert log(b) == log(a)


@pytest.mark.parametrize("packed", [False, True])
@pytest.mark.parametrize("way", ["operations", "one operation", "state copy"])
def test_the_owners_events_replace_those_of_a_copy_without_versions(pair, way, packed):
    """One event of the copy has another id at its place, and no version says so."""
    a, b = pair
    with a.active():
        ops = [op for op in store.ops_since({}, limit=100_000) if op["collection"] == COLL]
        chunk = engine.snapshot_chunk(COLL, 0, limit=5000)
    b.sql("UPDATE session_events SET id = 'another' WHERE id = %s", (log(b)[50]["id"],))
    b.sql("DELETE FROM sync_records WHERE collection = %s", (COLL,))
    if packed:
        pack(b)
    if way == "state copy":
        with b.active():
            engine.apply_snapshot_chunk(chunk)
    else:
        deliver(a, b, ops, 1 if way == "one operation" else 25)
    assert log(b) == log(a) and versions(b) == versions(a)


@pytest.mark.parametrize("packed", [False, True])
def test_an_id_that_arrives_at_another_place_is_not_held_twice(pair, packed):
    """No key of the table can refuse an id that is only in a block."""
    a, b = pair
    if packed:
        pack(b)
    moved = next(row for row in log(a)[40:] if row["event_type"] == "system.note")
    a.sql("DELETE FROM session_events WHERE id = %s", (moved["id"],))
    with a.active():
        events_db.append_events(CHAT, [{"type": "message.user", "payload": {"content": "back again"}},
                                       {"id": moved["id"], "type": "system.note", "payload": moved["payload"]}])
    publish(a)
    with a.active():
        ops = [op for op in store.ops_since({}, limit=100_000) if op["collection"] == COLL][-2:]
    before = log(b)
    b.sql("UPDATE sync_watermarks SET last_seq = %s WHERE origin_device_id = %s",
          (ops[0]["origin_seq"] - 1, a.device_id))
    with b.active():
        result = engine.apply_batch(ops)
    assert (result.applied, result.reasons) == (1, ["storage refused the record: UniqueViolation"])
    assert log(b)[:-1] == before and log(b)[-1]["payload"] == {"content": "back again"}


def test_a_backfill_over_a_packed_copy_adds_nothing(pair):
    a, b = pair
    pack(b)
    before = stored(b)
    with b.active():
        ctx = engine.require_context()
        with a.active():
            items = events_store_items(a)
        with store.get_db() as conn:
            cursor = conn.cursor()
            store.lock_state(cursor)
            engine.apply_snapshot_items(cursor, policy.collection(COLL), items, ctx=ctx)
    after = stored(b)
    assert {k: after[k] for k in ("session_events", "session_event_blocks", "sync_records")} == {
        k: before[k] for k in ("session_events", "session_event_blocks", "sync_records")}


def events_store_items(worker):
    with worker.active(), store.get_db() as conn:
        cursor = conn.cursor()
        coll = policy.collection(COLL)
        return [engine.snapshot_item(cursor, coll, version)
                for version in events_store.versions_after(cursor, None, 5000)]


def test_a_newer_version_of_a_packed_event_unpacks_its_block_only(pair):
    a, b = pair
    pack(a)
    pack(b)
    blocks = b.sql("SELECT COUNT(*) AS n FROM session_event_blocks")[0]["n"]
    note = next(row for row in log(a) if row["event_type"] == "system.note")
    with a.active(), store.get_db() as conn:
        from app.core.google_workspace import retention
        retention._publish(conn.cursor(), events_db.redact_note(conn.cursor(), CHAT, note["id"], {"text": "gone"}))
    exchange(a, b, limit=100_000)
    assert log(a) == log(b)
    assert next(row for row in log(b) if row["id"] == note["id"])["payload"]["data"]["text"] == "gone"
    assert b.sql("SELECT COUNT(*) AS n FROM session_event_blocks")[0]["n"] == blocks - 1
    assert versions(a) == versions(b)


@pytest.mark.parametrize("packed", ["owner", "mirror", "both"])
def test_clearing_and_deleting_reach_a_packed_copy(pair, packed):
    a, b = pair
    if packed != "mirror":
        pack(a)
    if packed != "owner":
        pack(b)
    known = set(versions(a))
    with a.active():
        database.clear_session_conversation(CHAT)
        events_db.append_events(CHAT, [{"type": "message.user", "payload": {"content": "new start"}}])
    publish(a)
    exchange(a, b, limit=100_000)
    assert [row["payload"].get("content") for row in log(b)][-1] == "new start"
    assert log(a) == log(b) and len(log(b)) < 5
    assert b.sql("SELECT COUNT(*) AS n FROM session_event_blocks")[0]["n"] == 0
    # The owner retracted every event it had published, the packed ones included.
    held = versions(a)
    assert {record_id for record_id in known if record_id in held and not held[record_id][3]} <= {
        f"{CHAT}|{row['seq']}" for row in log(a)}
    with a.active():
        database.delete_session(CHAT)
    publish(a)
    exchange(a, b, limit=100_000)
    for worker in pair:
        assert worker.sql("SELECT (SELECT COUNT(*) FROM session_events) + "
                          "(SELECT COUNT(*) FROM session_event_blocks) AS n")[0]["n"] == 0
    # A mirror keeps no version of an event it can no longer name.
    assert not b.sql("SELECT 1 FROM sync_records WHERE collection = %s AND NOT deleted", (COLL,))


@pytest.mark.parametrize("what", [("versions",), ("data", "versions")], ids="-".join)
def test_clearing_a_chat_with_damaged_versions_reaches_its_copies(pair, what):
    a, b = pair
    with a.active(), store.get_db() as conn:  # A tombstone among them, which stays as it is.
        cursor = conn.cursor()
        store.lock_state(cursor)
        cursor.execute("DELETE FROM session_events WHERE session_id = %s AND seq = 40", (CHAT,))
        engine.record(cursor, COLL, f"{CHAT}|40", None)
    exchange(a, b, limit=100_000)

    def held(worker, record="%"):
        return worker.sql("SELECT record_id, clock, origin_device_id, deleted FROM sync_records WHERE collection = %s "
                          "AND record_id LIKE %s AND (deleted OR %s = '%%')", (COLL, f"{CHAT}|{record}", record))

    gone = held(a, "40")
    pack(a)
    damage(a, what=what)
    with a.active():
        database.clear_session_conversation(CHAT)
        events_db.append_events(CHAT, [{"type": "message.user", "payload": {"content": "new start"}}])
    publish(a)
    exchange(a, b, limit=100_000)
    assert [row["payload"].get("content") for row in log(b)] == ["new start"] and log(a) == log(b)
    assert held(a, "40") == held(b, "40") == gone and len(gone) == 1
    assert [row["record_id"] for row in held(b) if not row["deleted"]] == [f"{CHAT}|1"]


def test_a_tombstone_of_a_packed_event_removes_it(pair):
    a, b = pair
    pack(b)
    gone = log(a)[40]
    with a.active(), store.get_db() as conn:
        cursor = conn.cursor()
        store.lock_state(cursor)
        cursor.execute("DELETE FROM session_events WHERE id = %s", (gone["id"],))
        engine.record(cursor, COLL, f"{CHAT}|{gone['seq']}", None)
    exchange(a, b, limit=100_000)
    assert log(a) == log(b) and gone["id"] not in {row["id"] for row in log(b)}


@pytest.mark.parametrize("at", [0, -1])
def test_a_tombstone_of_an_end_of_a_packed_log_leaves_a_row_at_that_end(pair, at):
    a, b = pair
    pack(b)
    gone = log(a)[at]
    with a.active(), store.get_db() as conn:
        cursor = conn.cursor()
        store.lock_state(cursor)
        cursor.execute("DELETE FROM session_events WHERE id = %s", (gone["id"],))
        engine.record(cursor, COLL, f"{CHAT}|{gone['seq']}", None)
    exchange(a, b, limit=100_000)
    assert log(a) == log(b) and b.sql("SELECT 1 FROM session_event_blocks")
    ends = []
    for worker in pair:
        with worker.active():
            ends.append((events_db.get_reader_epoch(CHAT), events_db.get_max_seq(CHAT), store.max_event_seq(CHAT)))
    assert ends[0] == ends[1]


def test_leaving_the_network_forgets_the_packed_versions(pair):
    a, _ = pair
    pack(a)
    before = log(a)
    with a.active():
        engine.leave_network()
    assert a.sql("SELECT COUNT(*) AS n FROM session_event_blocks WHERE versions IS NOT NULL")[0]["n"] == 0
    assert log(a) == before and versions(a) == {}


# ─── Hand-off ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("packed", ["sender", "receiver", "both"])
def test_a_hand_off_carries_and_meets_packed_events(pair, tmp_path, packed):
    a, b = pair
    with a.active():
        plain = json.dumps(handoff._history({"id": CHAT}), sort_keys=True, default=str)
    if packed != "receiver":
        pack(a)
    if packed != "sender":
        pack(b)
    with a.active():
        history = handoff._history({"id": CHAT})
        assert json.dumps(history, sort_keys=True, default=str) == plain
        events_db.append_events(CHAT, [{"type": "message.user", "payload": {"content": "moved with this"}}])
        history = json.loads(json.dumps(handoff._history({"id": CHAT}), default=str))
    with b.active():
        handoff.install_history(CHAT, {"history": history}, str(tmp_path))
        assert events_db.get_max_seq(CHAT) == history["session_events"][-1]["seq"]
        # The chat goes on here, and comes back.
        events_db.append_events(CHAT, [{"type": "message.user", "payload": {"content": "and on"}}])
        back = json.loads(json.dumps(handoff._history({"id": CHAT}), default=str))
    with a.active():
        handoff.install_history(CHAT, {"history": back}, str(tmp_path))
    assert log(a) == log(b) and [row["payload"].get("content") for row in log(a)[-2:]] == ["moved with this", "and on"]


# ─── Rewriting old events ────────────────────────────────────────────────────

def test_a_merged_run_replaces_its_packed_fragments(pair):
    a, b = pair
    with a.active():
        events_db.append_events(CHAT, [{"type": "turn.started", "turn_id": "late", "run_id": "r", "payload": {}}, *(
            {"type": "assistant.text_delta", "turn_id": "late", "run_id": "r", "payload": {"text": f"part {n} "}}
            for n in range(30))])
        cases.age(CHAT)
    publish(a)
    exchange(a, b, limit=100_000)
    # This copy stopped inside the run; the owner merged the run before the rest came.
    run = [row["seq"] for row in log(a) if row["turn_id"] == "late"][1:]
    b.sql("DELETE FROM session_events WHERE seq > %s", (run[20],))
    b.sql("DELETE FROM sync_records WHERE collection = %s AND split_part(record_id, '|', 2)::int > %s", (COLL, run[20]))
    pack(b)
    assert b.sql("SELECT 1 AS n FROM session_event_blocks WHERE last_seq >= %s", (run[5],))
    blocks = b.sql("SELECT COUNT(*) AS n FROM session_event_blocks")[0]["n"]
    with a.active():
        runs, merged = events_db.compact_session_deltas(CHAT, keep_tail_events=0)
        assert runs and merged
        with store.get_db() as conn:
            items, _last, more, _used = transcripts._session_items(
                conn.cursor(), policy.collection(COLL), CHAT, 0, 1 << 30, held=events_db.get_max_seq(CHAT))
    assert not more
    with b.active(), store.get_db() as conn:
        engine.apply_snapshot_items(conn.cursor(), policy.collection(COLL), items, ctx=engine.require_context(),
                                    existed=[CHAT])
    # The run it held in part is now the owner's one row; older ones it has whole stay.
    assert [row for row in log(b) if row["seq"] >= run[0]] == [row for row in log(a) if row["seq"] >= run[0]]
    assert sum(row["turn_id"] == "late" and row["event_type"] == "assistant.text_delta" for row in log(b)) == 1
    assert b.sql("SELECT COUNT(*) AS n FROM session_event_blocks")[0]["n"] < blocks
    assert not b.sql("SELECT 1 AS n FROM network_transcript_repairs")


def test_compaction_leaves_packed_runs_and_never_joins_across_a_block(pair):
    a, _ = pair
    with a.active():
        events_db.append_events(CHAT, [{"type": "turn.started", "turn_id": "late", "run_id": "r", "payload": {}}, *(
            {"type": "assistant.text_delta", "turn_id": "late", "run_id": "r", "payload": {"text": f"part {n} "}}
            for n in range(30)), {"type": "turn.completed", "turn_id": "late", "run_id": "r", "payload": {}}])
        cases.age(CHAT)
    publish(a)
    run = [row["seq"] for row in log(a) if row["turn_id"] == "late"]
    # Two fragments stay rows, each for an operation, with a block between them.
    kept = [run[10], run[20]]
    a.sql("DELETE FROM sync_ops WHERE collection = %s AND record_id NOT IN (%s, %s)",
          (COLL, *(f"{CHAT}|{seq}" for seq in kept)))
    with a.active():
        cases.pack()
    assert kept == [row["seq"] for row in a.sql(
        "SELECT seq FROM session_events WHERE seq > %s AND seq < %s ORDER BY seq", (run[1], run[-1]))]
    before = log(a)
    with a.active():
        events_db.compact_session_deltas(CHAT, keep_tail_events=0)
    assert log(a) == before


@pytest.mark.parametrize("packed", [False, True])
def test_the_owners_log_replaces_a_packed_copy(pair, packed):
    a, b = pair
    lost = log(b)[50]
    # Something of its own in the place of the lost event, which the owner lacks.
    b.sql("UPDATE session_events SET id = 'own', event_type = 'system.note' WHERE id = %s", (lost["id"],))
    a.sql("DELETE FROM session_events WHERE id = %s", (lost["id"],))
    a.sql("DELETE FROM sync_records WHERE record_id = %s", (f"{CHAT}|{lost['seq']}",))
    b.sql("DELETE FROM session_events WHERE id = %s", (log(b)[60]["id"],))
    if packed:
        pack(b)
    assert log(b) != log(a)
    items = events_store_items(a)
    with b.active():
        with store.get_db() as conn:
            events_db._queue_reinstall(conn.cursor(), CHAT, lost["seq"], "test")
        assert transcripts.install_owner_log(CHAT, a.device_id, items, items[-1]["order_seq"], engine.require_context())
    assert log(b) == log(a)
    held = versions(b)
    # The owner says nothing of the event it lacks, so its old version is still here.
    assert held.pop(f"{CHAT}|{lost['seq']}") and held == versions(a)


# ─── The same id in two chats ────────────────────────────────────────────────

def arrive(a, b, way):
    if way == "one operation":
        while (result := exchange(a, b, limit=1)).applied + result.rejected + result.lost:
            pass
    else:
        exchange(a, b, limit=100_000)


def _same_id_twice(a, b, way):
    """The owner's malformed second chat reaches ``b`` with the id of an event of CHAT."""
    twin = log(a)[40]
    a.sql("UPDATE session_events SET id = 'moved-away' WHERE id = %s", (twin["id"],))
    with a.active():
        database.create_session(session_id="twin", profile_id="default", project_id=None, title="twin")
        events_db.append_events("twin", [{**event, "id": twin["id"] if at == 3 else f"twin-{at}"}
                                         for at, event in enumerate(cases.turn_events("one"))])
    publish(a)
    if way == "state copy":
        with a.active():
            copies = [engine.snapshot_chunk(name, 0, limit=5000) for name in ("sessions", COLL)]
        with b.active():
            for chunk in copies:
                engine.apply_snapshot_chunk(chunk)
    else:
        arrive(a, b, way)
    return twin


@pytest.mark.parametrize("way", ["operations", "one operation", "state copy"])
def test_an_id_that_another_chat_brings_again_harms_neither(pair, way):
    a, b = pair
    before = log(b)
    pack(b)
    twin = _same_id_twice(a, b, way)
    assert twin["id"] in {row["id"] for row in log(b, "twin")} and len(log(b, "twin")) == 24
    assert log(b) == before
    with b.active():
        restored, failed = events_store.unpack_all()
        assert failed == [CHAT] and restored > 80 and b.sql("SELECT COUNT(*) AS n FROM session_event_blocks")[0]["n"] == 1
        assert log(b) == before
        database.delete_session("twin")
        with get_db() as conn:
            events_store.delete(conn.cursor(), "twin", keep_versions=False)
        assert events_store.unpack_all()[1] == [] and log(b) == before


# ─── An empty hash ───────────────────────────────────────────────────────────

def test_an_event_that_must_be_published_again_is_so_after_packing(pair):
    a, b = pair
    pack(a)
    with a.active():
        database.clear_session_conversation(CHAT)
        events_db.append_events(CHAT, [{**event, "id": "again-" + event["id"], "turn_id": "again-" + name}
                                       for name in cases.TURNS for event in cases.turn_events(name)])
        cases.age(CHAT)
    # What the clear left: live versions of the old log's events, without a hash.
    empty = f"SELECT COUNT(*) AS n FROM sync_records WHERE collection = '{COLL}' AND content_hash = '' AND NOT deleted"
    assert a.sql(empty)[0]["n"] > 100
    owed = {record_id: held for record_id, held in versions(a).items() if held[2] == ""}
    pack(a)
    assert a.sql(empty)[0]["n"] < 15
    assert {record_id: versions(a)[record_id] for record_id in owed} == owed
    with a.active():
        cases.unpack_all()
    assert {record_id: versions(a)[record_id] for record_id in owed} == owed
    pack(a)
    publish(a)
    exchange(a, b, limit=100_000)
    assert log(b) == log(a) and log(b)[50]["id"].startswith("again-")


# ─── Deleting ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("damage", [None, "versions", "data"])
def test_a_deleted_mirror_leaves_the_same_versions_packed_or_not(pair, damage):
    _, b = pair
    other = f"{CHAT}|{log(b)[-1]['seq'] + 500}"
    for record_id, deleted in ((f"{CHAT}|40", True), (other, False)):  # A gap's tombstone; an event yet to come.
        b.sql("INSERT INTO sync_records (collection, record_id, clock, origin_device_id, content_hash, deleted) "
              "VALUES (%s, %s, 7, 'd', 'h', %s) ON CONFLICT (collection, record_id) DO UPDATE SET deleted = %s",
              (COLL, record_id, deleted, deleted))
    b.sql("DELETE FROM session_events WHERE session_id = %s AND seq = 40", (CHAT,))

    def left():
        with b.active(), pytest.raises(ZeroDivisionError), get_db() as conn:
            cursor = conn.cursor()
            events_store.delete(cursor, CHAT, keep_versions=False)
            cursor.execute("SELECT record_id, deleted FROM sync_records WHERE collection = %s ORDER BY record_id", (COLL,))
            found.append([tuple(row.values()) for row in cursor.fetchall()])
            cursor.execute("SELECT (SELECT COUNT(*) FROM session_events) + (SELECT COUNT(*) FROM session_event_blocks) AS n")
            assert cursor.fetchone()["n"] == 0
            1 / 0  # Roll back: the packed copy of the same chat is next.

    found = []
    left()
    pack(b)
    if damage:
        b.sql(f"UPDATE session_event_blocks SET {damage} = set_byte({damage}, 0, get_byte({damage}, 0) # 1)"
              + (", versions = NULL" if damage == "data" else ""))
    left()
    assert found[0] == found[1] == [(f"{CHAT}|40", True), (other, False)]


# ─── Leaving the network ─────────────────────────────────────────────────────

@pytest.mark.parametrize("whole", [True, False], ids=["leave", "forget_versions"])
@pytest.mark.parametrize("moving", ["pack", "unpack"])
def test_leaving_the_network_waits_for_a_move_of_versions(pair, moving, whole):
    """``leave_network`` clears ``sync_records`` once more afterwards, so what
    ``forget_versions`` promises is checked by itself too."""
    a, _ = pair
    cutoff, done = "2026-12-01T00:00:00+00:00", threading.Event()
    if moving == "unpack":
        pack(a)
    else:
        forget_ops(a)
        a.sql("UPDATE sessions SET updated_at = '2026-01-02' WHERE id = %s", (CHAT,))
    before = log(a)

    def leave():
        if whole:
            engine.leave_network()
        else:
            with get_db() as conn:
                events_store.forget_versions(conn.cursor())
        done.set()

    with a.active():
        thread = threading.Thread(target=leave)
        with get_db() as conn:
            found = events_store.next_range(conn.cursor(), CHAT, cutoff)[0] if moving == "pack" else None
        made = events_store.make_block(found) if found else None
        with get_db() as conn:
            cursor = conn.cursor()
            events_store.lock(cursor, CHAT)
            if found:
                events_store.move_into_block(cursor, cutoff, found, made)
            else:
                assert events_store.make_writable(cursor, CHAT)
            thread.start()
            assert not done.wait(0.7)
        thread.join(20)
        assert done.is_set()
    assert a.sql("SELECT (SELECT COUNT(*) FROM sync_records WHERE collection = 'session_events') + "
                 "(SELECT COUNT(*) FROM session_event_blocks WHERE versions IS NOT NULL) AS n")[0]["n"] == 0
    assert versions(a) == {} and log(a) == before


# ─── A damaged block ─────────────────────────────────────────────────────────

def damage(worker, session_id=CHAT, what=("data",)):
    for column in what:
        worker.sql(f"UPDATE session_event_blocks SET {column} = set_byte({column}, 9, get_byte({column}, 9) # 1) "
                   "WHERE session_id = %s AND first_seq = (SELECT MIN(first_seq) FROM session_event_blocks "
                   "WHERE session_id = %s)", (session_id, session_id))


async def test_a_damaged_chat_is_left_out_of_what_a_new_worker_gets(pair, pg_workers, monkeypatch, caplog):
    a, _ = pair
    make_chat(a, "whole")
    pack(a)
    damage(a)
    c = pg_workers("c")
    with a.active():
        admission = engine.admit_device(device_id=c.device_id, signing_public=c.identity.signing_public,
                                        encryption_public=c.identity.encryption_public, name="c")
    with c.active():
        engine.enroll_from_response(admission, device_name="c")
    served = ServedBy(a, "https://a.example.com")
    monkeypatch.setattr(transcripts, "_link", lambda device_id: transport.PeerLink(device_id, [served.base_url]))
    with c.active():
        async with httpx.AsyncClient(transport=served.transport()) as client:
            await transport.PeerLink(a.device_id, [served.base_url]).receive_state(client, engine.context())
            engine.finish_bootstrap()
            for _ in range(4):
                await transcripts.run_once(client)
            assert transcripts.pending()  # It still wants the damaged one, from anyone.
    assert log(c, "whole") == log(a, "whole") and log(c) == []
    assert f"Sending transcripts without chat {CHAT}" in caplog.text


DAMAGE = pytest.mark.parametrize("what", [("data",), ("versions",), ("data", "versions")], ids="-".join)


def rewrite(a, b, text, sids=(CHAT, "whole")):
    """The owner replaces an event that ``b`` holds in its first block, and
    then adds a reply."""
    seq = b.sql("SELECT MIN(first_seq) AS seq FROM session_event_blocks WHERE session_id = %s", (CHAT,))[0]["seq"] + 1
    for sid in sids:
        a.sql("UPDATE session_events SET payload = %s WHERE session_id = %s AND seq = %s",
              (json.dumps({"text": text}), sid, seq))
        with a.active():
            with store.get_db() as conn:
                cursor = conn.cursor()
                store.lock_state(cursor)
                cursor.execute("SELECT * FROM session_events WHERE session_id = %s AND seq = %s", (sid, seq))
                engine.record(cursor, COLL, f"{sid}|{seq}", dict(cursor.fetchone()))
            events_db.append_events(sid, [{"type": "message.assistant", "payload": {"content": "reply " + text}}])
    publish(a)


def damaged_copy(a, b, what=("data",)):
    """``b`` holds two chats of ``a``, and a block of one of them is damaged."""
    make_chat(a, "whole", ("one",))
    exchange(a, b, limit=100_000)
    pack(b)
    damage(b, what=what)


def head(worker, origin):
    with worker.active(), get_db() as conn:
        return store.get_watermark(conn.cursor(), origin.device_id, 1)


def head_of(worker):
    return worker.sql("SELECT MAX(seq) AS n FROM sync_ops WHERE origin_device_id = %s", (worker.device_id,))[0]["n"]


def owed(worker):
    return worker.sql("SELECT * FROM network_transcript_repairs")


def listed(worker):
    """What is left of the copy: ``{chat: (after_seq, done)}``."""
    return {row["session_id"]: (row["after_seq"], row["done"])
            for row in worker.sql("SELECT * FROM network_transcript_backfill")}


def replies(worker, sid):
    return [row["payload"] for row in worker.sql(
        "SELECT payload FROM session_events WHERE session_id = %s ORDER BY seq", (sid,))
        if str(row["payload"].get("content")).startswith("reply")]


@pytest.fixture
def served(pair, monkeypatch):
    """``b`` reaches ``a`` at the address in the list; none, and ``a`` is offline."""
    a, _ = pair
    there = ServedBy(a, "https://a.example.com")
    there.addresses = [there.base_url]
    monkeypatch.setattr(transcripts, "_link", lambda device_id: transport.PeerLink(device_id, list(there.addresses)))
    return there


async def reinstall(worker, served):
    with worker.active():
        worker.sql("UPDATE network_transcript_repairs SET not_before = 0")
        async with httpx.AsyncClient(transport=served.transport()) as client:
            await transcripts.repair_queued(client)


async def copy_again(b, a, served):
    """``b`` fell behind: a new first copy, transcripts to follow."""
    with b.active():
        async with httpx.AsyncClient(transport=served.transport()) as client:
            await transport.PeerLink(a.device_id, [served.base_url]).receive_state(client, engine.context())


async def fetch(b, served):
    with b.active():
        async with httpx.AsyncClient(transport=served.transport()) as client:
            return await transcripts.run_once(client)


def test_a_copy_with_a_change_to_a_damaged_chat_fails_whole(pair):
    """Format 1, from an older worker: nothing is adopted, so it is asked for again."""
    a, b = pair
    damaged_copy(a, b)
    rewrite(a, b, "new")
    with a.active():
        manifest = peer_snapshot.capture(b.device_id, fmt=peer_snapshot.FORMAT_FULL)
        directory = peer_snapshot._directory(manifest["transfer"])
    before = head(b, a)
    assert before < head_of(a)
    with b.active():
        for _ in range(2):
            with pytest.raises(events_store.DamagedBlockError):
                peer_snapshot.apply(manifest, directory, a.device_id)
        assert head(b, a) == before and not transcripts.pending()
        with store.get_db() as conn:  # Then the block is whole again.
            events_store.drop_damaged(conn.cursor(), CHAT)
        peer_snapshot.apply(manifest, directory, a.device_id)
    assert head(b, a) == head_of(a) and log(b) == log(a) and log(b, "whole") == log(a, "whole")


@DAMAGE
@pytest.mark.parametrize("way", ["operations", "one operation", "transcript reply"])
async def test_a_change_to_a_damaged_copy_comes_with_the_owners_log(pair, served, way, what, caplog):
    a, b = pair
    damaged_copy(a, b, what)
    rewrite(a, b, "one")
    if way == "transcript reply":
        await copy_again(b, a, served)
        assert listed(b) == {CHAT: (0, False), "whole": (0, False)}
        assert await fetch(b, served) is True
    else:
        arrive(a, b, way)
    # Received, not stored: owed by the owner. The other chat is complete.
    [row] = owed(b)
    assert (row["session_id"], row["attempts"], row["not_before"]) == (CHAT, 0, 0) and "is damaged" in row["reason"]
    assert head(b, a) == head_of(a) and listed(b) == {}
    assert log(b, "whole") == log(a, "whole") and "is damaged" in caplog.text
    assert not b.sql("SELECT 1 FROM sync_pending") and not b.sql("SELECT 1 FROM sync_conflicts")
    with b.active(), store.get_db() as conn:
        assert events_store._in_use(conn.cursor(), CHAT, "2100-01-01")

    # Another change comes before the owner's log does.
    rewrite(a, b, "two")
    exchange(a, b, limit=100_000)
    assert [(r["session_id"], r["token"] != row["token"]) for r in owed(b)] == [(CHAT, True)]
    await reinstall(b, served)
    assert owed(b) == [] and log(b) == log(a) and versions(b) == versions(a)
    assert [r["content"] for r in replies(b, CHAT)] == ["reply one", "reply two"]
    # And it goes on as any chat.
    pack(b)
    rewrite(a, b, "three")
    exchange(a, b, limit=100_000)
    assert owed(b) == [] and log(b) == log(a) and versions(b) == versions(a)


async def test_a_page_refused_halfway_leaves_nothing_behind(pair, served):
    """The block opens but cannot be put back: another chat holds an id of it.
    By then the new events of the page are in the table."""
    a, b = pair
    make_chat(a, "whole", ("one",))
    exchange(a, b, limit=100_000)
    pack(b)
    seq = b.sql("SELECT MIN(first_seq) AS seq FROM session_event_blocks WHERE session_id = %s", (CHAT,))[0]["seq"] + 2
    twice = a.sql("SELECT id FROM session_events WHERE session_id = %s AND seq = %s", (CHAT, seq))[0]["id"]
    b.sql("UPDATE session_events SET id = %s WHERE session_id = 'whole' AND seq = 1", (twice,))
    rewrite(a, b, "one", sids=(CHAT,))
    await copy_again(b, a, served)
    before = stored(b, CHAT)
    assert await fetch(b, served) is True
    assert stored(b, CHAT) == before and [row["session_id"] for row in owed(b)] == [CHAT]


@DAMAGE
def test_a_change_during_the_reinstall_is_not_lost(pair, what):
    a, b = pair
    damaged_copy(a, b, what)
    rewrite(a, b, "one")
    exchange(a, b, limit=100_000)
    items = events_store_items(a)
    [row] = owed(b)
    rewrite(a, b, "two")
    exchange(a, b, limit=100_000)
    before = stored(b)
    with b.active():
        assert transcripts.install_owner_log(CHAT, a.device_id, items, items[-1]["order_seq"], engine.require_context(),
                                             token=row["token"]) is None
        assert stored(b) == before and owed(b)[0]["token"] != row["token"]
        # Nor does a copy older than what this worker holds replace it, damaged or not.
        b.sql("UPDATE sync_records SET clock = clock + 100000 WHERE record_id = %s", (f"{CHAT}|1",))
        before, items = stored(b), events_store_items(a)
        assert transcripts.install_owner_log(CHAT, a.device_id, items, items[-1]["order_seq"],
                                             engine.require_context()) is None
    assert stored(b) == before and len(owed(b)) == 1


async def test_a_chat_leaves_one_list_only_for_the_other(pair, served, monkeypatch):
    a, b = pair
    damaged_copy(a, b)
    rewrite(a, b, "new")

    def full(*_):
        raise OSError("no space left")

    # An operation: the watermark stays, and it comes again.
    before = head(b, a)
    with monkeypatch.context() as patch:
        patch.setattr(events_db, "queue_reinstall", full)
        exchange(a, b, limit=100_000)
    assert head(b, a) == before and owed(b) == []
    # A transcript reply: the chat stays on the list of the copy.
    await copy_again(b, a, served)
    with monkeypatch.context() as patch:
        patch.setattr(events_db, "queue_reinstall", full)
        with pytest.raises(OSError):
            await fetch(b, served)
    assert owed(b) == [] and listed(b)[CHAT] == (0, False)
    assert await fetch(b, served) is True
    assert len(owed(b)) == 1


async def test_a_chat_with_a_change_owed_is_not_passed_on(pair, served, pg_workers, tmp_path):
    a, b = pair
    damaged_copy(a, b)
    end = b.sql("SELECT MAX(last_seq) AS seq FROM session_event_blocks")[0]["seq"]
    rewrite(a, b, "new")
    exchange(a, b, limit=100_000)
    asked = [{"id": CHAT, "after": 0}, {"id": "whole", "after": 0}]
    with b.active():
        assert [part["session_id"] for part in transcripts.serve(a.device_id, asked)["parts"]] == ["whole"]
        # Past the damage everything can be read, and yet a change is missing.
        asked[0]["after"] = end
        assert [part["session_id"] for part in transcripts.serve(a.device_id, asked)["parts"]] == ["whole"]
        with pytest.raises(ValueError, match="damaged transcript"):
            peer_snapshot.capture(a.device_id, fmt=peer_snapshot.FORMAT_FULL)
        # Without transcripts it is complete.
        assert peer_snapshot.capture(a.device_id, fmt=peer_snapshot.FORMAT_DEFERRED)["deferred"] == [COLL]
    # A move here meets the damage and changes nothing. Once mended, it works.
    with a.active():
        history = json.loads(json.dumps(handoff._history({"id": CHAT}), default=str))
    before = stored(b)
    with b.active(), pytest.raises(events_store.DamagedBlockError):
        handoff.install_history(CHAT, {"history": history}, str(tmp_path))
    assert stored(b) == before
    await reinstall(b, served)
    with b.active():
        handoff.install_history(CHAT, {"history": history}, str(tmp_path))
        served_now = transcripts.serve(a.device_id, asked[:1])["parts"]
    assert log(b) == log(a) and [part["session_id"] for part in served_now] == [CHAT]


@pytest.mark.parametrize("owner", ["offline", "gone"])
async def test_an_owner_out_of_reach_holds_up_its_damaged_chat_only(pair, served, owner):
    a, b = pair
    damaged_copy(a, b)
    rewrite(a, b, "new")
    exchange(a, b, limit=100_000)
    if owner == "offline":
        served.addresses.clear()
    else:
        with b.active():
            engine.revoke_device(a.device_id)
    delays = []
    for _ in range(8):
        now = int(time.time())
        await reinstall(b, served)
        [row] = owed(b)
        delays.append(row["not_before"] - now)
    assert row["attempts"] == 8 and delays == sorted(delays)
    assert 60 <= delays[0] <= 65 and 3600 <= delays[-1] <= 3605
    assert replies(b, "whole") == replies(a, "whole") and b.sql("SELECT MAX(attempts) AS n FROM "
                                                             "network_transcript_repairs")[0]["n"] == 8
    if owner == "offline":
        rewrite(a, b, "later", ("whole",))
        exchange(a, b, limit=100_000)
        assert log(b, "whole") == log(a, "whole")
        served.addresses.append(served.base_url)
        await reinstall(b, served)
        assert owed(b) == [] and log(b) == log(a)


@pytest.mark.parametrize("way", ["operations", "one operation"])
def test_a_damaged_chat_that_runs_here_asks_nobody(pair, way):
    a, b = pair
    damaged_copy(a, b)
    rewrite(a, b, "late")  # Signed before the chat moved here.
    b.sql("UPDATE sessions SET owner_device_id = %s WHERE id = %s", (b.device_id, CHAT))
    arrive(a, b, way)
    # No better log exists. The change is kept as a conflict, for a person.
    assert owed(b) == [] and head(b, a) == head_of(a)
    [kept] = b.sql("SELECT losing_record FROM sync_conflicts WHERE record_id LIKE %s", (CHAT + "|%",))
    assert "late" in json.dumps(kept["losing_record"])
    assert log(b, "whole") == log(a, "whole")


@pytest.mark.parametrize("way", ["operations", "one operation"])
async def test_ids_that_cannot_be_parsed_hold_up_their_chat_only(pair, served, way):
    """An event that moved is looked up by its id, before anything checked the block."""
    a, b = pair
    make_chat(a, "whole", ("one",))
    exchange(a, b, limit=100_000)
    pack(b)
    b.sql("UPDATE session_event_blocks SET id_hashes = id_hashes || '\\x00'::bytea")
    moved = next(row for row in log(a)[40:] if row["event_type"] == "system.note")
    a.sql("DELETE FROM session_events WHERE id = %s", (moved["id"],))
    with a.active():
        events_db.append_events(CHAT, [{"id": moved["id"], "type": "system.note", "payload": moved["payload"]}])
    publish(a)
    with a.active():
        events_db.append_events("whole", [{"type": "message.user", "payload": {"content": "after it"}}])
    publish(a)
    arrive(a, b, way)
    assert head(b, a) == head_of(a) and log(b, "whole") == log(a, "whole")
    assert not b.sql("SELECT 1 FROM sync_pending")
    [row] = owed(b)
    assert row["session_id"] == CHAT and "is damaged" in row["reason"]
    await reinstall(b, served)
    assert owed(b) == [] and log(b) == log(a)


# ─── A block whose range is damaged ──────────────────────────────────────────

def widen(worker, beyond=0):
    """The chat's last block claims its last event too, which is a row, and
    ``beyond`` seqs after it. Returns that event's seq."""
    [row] = worker.sql("UPDATE session_event_blocks b SET last_seq = m.seq + %s FROM "
                       "(SELECT MAX(seq) AS seq FROM session_events WHERE session_id = %s) m WHERE session_id = %s "
                       "AND first_seq = (SELECT MAX(first_seq) FROM session_event_blocks WHERE session_id = %s) "
                       "RETURNING m.seq", (beyond, CHAT, CHAT, CHAT))
    return row["seq"]


def searchable(worker):
    worker.sql("DROP EXTENSION pg_trgm CASCADE")  # One per database, and the first worker's schema has it.
    with worker.active():
        with get_db() as conn:
            assert session_recall.install_objects(conn.cursor())
        assert session_recall.install_triggers()
        for source in session_recall.SOURCES:
            for _ in range(100):
                with get_db() as conn:
                    if session_recall.backfill_step(conn.cursor(), source, 500):
                        break


def left_of(worker, sid):
    """What there is of a chat's log. A tombstone is not of it."""
    return [worker.sql(f"SELECT COUNT(*) AS n FROM {table}", params)[0]["n"] for table, params in (
        ("session_events WHERE session_id = %s", (sid,)), ("session_event_blocks WHERE session_id = %s", (sid,)),
        ("session_recall_text WHERE session_id = %s", (sid,)),
        ("sync_records WHERE collection = 'session_events' AND NOT deleted AND record_id LIKE %s", (sid + "|%",)))]


@pytest.mark.parametrize("way", ["operations", "one operation"])
@pytest.mark.parametrize("blocks", ["none", "whole", "damaged"])
def test_a_chat_is_deleted_whatever_range_its_blocks_claim(pair, blocks, way):
    a, b = pair
    make_chat(a, "whole", ("one",))
    exchange(a, b, limit=100_000)
    searchable(b)
    if blocks != "none":
        pack(b)
    if blocks == "damaged":
        widen(b)
    before = left_of(b, CHAT)
    assert before[0] and bool(before[1]) == (blocks != "none") and before[2] > 5 and before[3]
    kept = left_of(b, "whole")
    with a.active():
        database.delete_session(CHAT)
    publish(a)
    with a.active():
        events_db.append_events("whole", [{"type": "message.user", "payload": {"content": "after it"}}])
    publish(a)
    arrive(a, b, way)
    assert head(b, a) == head_of(a) and log(b, "whole") == log(a, "whole")
    assert left_of(b, CHAT) == [0, 0, 0, 0] and owed(b) == [] and not b.sql("SELECT 1 FROM sync_pending")
    assert left_of(b, "whole") == [kept[0] + 1, 0, kept[2] + 1, kept[3] + 1]


@pytest.mark.parametrize("way", ["operations", "one operation", "transcript reply"])
@pytest.mark.parametrize("change", ["new", "last"])
@pytest.mark.parametrize("looks", [True, False])
async def test_a_range_that_claims_rows_holds_up_its_chat_only(pair, served, monkeypatch, change, looks, way):
    """Receiving looks for the block of an event before it writes one, and finds
    the damage. Where it would not look (``looks``), the guard refuses."""
    a, b = pair
    make_chat(a, "whole", ("one",))
    exchange(a, b, limit=100_000)
    pack(b)
    seq = widen(b, 0 if change == "last" else 50)
    if change == "last":
        a.sql("UPDATE session_events SET payload = %s WHERE session_id = %s AND seq = %s",
              (json.dumps({"text": "changed"}), CHAT, seq))
        with a.active(), store.get_db() as conn:
            cursor = conn.cursor()
            store.lock_state(cursor)
            cursor.execute("SELECT * FROM session_events WHERE session_id = %s AND seq = %s", (CHAT, seq))
            engine.record(cursor, COLL, f"{CHAT}|{seq}", dict(cursor.fetchone()))
    else:
        with a.active():
            events_db.append_events(CHAT, [{"type": "message.assistant", "payload": {"content": "reply"}}])
    with a.active():
        events_db.append_events("whole", [{"type": "message.user", "payload": {"content": "after it"}}])
    publish(a)
    if way == "transcript reply":
        await copy_again(b, a, served)
    with monkeypatch.context() as patch:
        if not looks:
            b.sql("UPDATE session_event_blocks SET versions = NULL")
            for name, nothing in (("make_writable", 0), ("in_blocks", set()), ("packed_ids", {})):
                patch.setattr(events_store, name, lambda *_, _found=nothing, **__: _found)
        if way == "transcript reply":
            assert await fetch(b, served) is True
        else:
            arrive(a, b, way)
    assert head(b, a) == head_of(a) and log(b, "whole") == log(a, "whole") and listed(b) == {}
    assert not b.sql("SELECT 1 FROM sync_pending") and not b.sql("SELECT 1 FROM sync_conflicts")
    [row] = owed(b)
    assert row["session_id"] == CHAT and "is damaged" in row["reason"]
    assert ("is in a packed range" in row["reason"]) is not looks
    await reinstall(b, served)
    assert owed(b) == [] and log(b) == log(a) and versions(b) == versions(a)


def test_only_the_guards_own_refusal_is_a_block_error(pair):
    _, b = pair
    pack(b)
    seq = widen(b)
    for statement, params, error in (
            ("UPDATE session_events SET command_id = 'x' WHERE session_id = %s AND seq = %s", (CHAT, seq),
             events_store.PackedRangeRefused),
            ("DO $$ BEGIN RAISE EXCEPTION 'x' USING ERRCODE = '55000'; END $$", (),
             psycopg2.errors.ObjectNotInPrerequisiteState)):
        with b.active(), pytest.raises(error), get_db() as conn, events_store.refusals_are_block_errors():
            conn.cursor().execute(statement, params)


# ─── Clearing a chat that waits for its owner's log ──────────────────────────

def _waits_for_its_owner(a, b, why):
    """Returns the copy a reinstall fetched, and the token it was asked with."""
    if why == "damaged":
        damaged_copy(a, b)
        rewrite(a, b, "one")
        exchange(a, b, limit=100_000)
    else:  # what a merged run that does not fit does, packed or not
        with b.active(), store.get_db() as conn:
            events_db.queue_reinstall(conn.cursor(), CHAT, "does not fit")
    [row] = owed(b)
    return events_store_items(a), row["token"]


def _install(a, items, token):
    return transcripts.install_owner_log(CHAT, a.device_id, items, items[-1]["order_seq"], engine.require_context(),
                                         token=token)


WAITS = pytest.mark.parametrize("why", ["damaged", "merged run"])


@WAITS
async def test_a_cleared_chat_no_longer_waits_for_its_owners_log(pair, served, why):
    a, b = pair
    items, token = _waits_for_its_owner(a, b, why)
    with b.active():
        database.clear_session_conversation(CHAT)
        assert owed(b) == [] and _install(a, items, token) is None
    await reinstall(b, served)
    assert log(b) == [] and owed(b) == []


@WAITS
@pytest.mark.parametrize("first", ["clear", "install"])
def test_a_chat_cleared_during_its_reinstall_stays_cleared(pair, monkeypatch, why, first):
    """The one that comes second waits for the first, whichever it is."""
    a, b = pair
    items, token = _waits_for_its_owner(a, b, why)
    inside, go, waited = threading.Event(), threading.Event(), threading.Event()
    results = {}
    where, name = (task_runs, "charge_cleared") if first == "clear" else (events_db, "note_log_rewritten")
    real = getattr(where, name)

    def pause(*args, **kwargs):
        inside.set()
        assert go.wait(20)
        return real(*args, **kwargs)

    def install():
        results["install"] = _install(a, items, token)

    def clear():
        results["clear"] = database.clear_session_conversation(CHAT)

    monkeypatch.setattr(where, name, pause)
    one, two = (clear, install) if first == "clear" else (install, clear)

    def second():
        two()
        waited.set()

    with b.active():
        threads = [threading.Thread(target=one), threading.Thread(target=second)]
        threads[0].start()
        assert inside.wait(20)
        threads[1].start()
        assert not waited.wait(0.7)
        go.set()
        for thread in threads:
            thread.join(20)
    assert set(results) == {"clear", "install"} and (results["install"] is None) == (first == "clear")
    assert log(b) == [] and owed(b) == [] and not b.sql("SELECT 1 FROM session_event_blocks WHERE session_id = %s",
                                                        (CHAT,))


# ─── A fork that the owner refuses ───────────────────────────────────────────

def test_a_fork_refused_by_the_owner_leaves_no_chat_on_either_worker(pair, monkeypatch):
    a, b = pair
    with a.active():
        _seed_parent()
        events_db.append_events(PARENT_SID, [
            {"type": "message.user", "payload": {"content": f"number {at}"}} for at in range(80)])
        cases.age(PARENT_SID)
    publish(a)
    exchange(a, b, limit=100_000)
    forget_ops(a)
    with a.active():
        assert cases.pack(PARENT_SID)["blocks"]
    served = _served_client(monkeypatch, a)
    with b.active():
        store.touch_member(a.device_id, endpoints=[served.base_url])
    app = FastAPI()

    def owner_login(request: Request):
        request.state.is_admin = True
        return "t"

    app.include_router(fork_router)
    app.dependency_overrides[require_auth] = owner_login

    def chats(worker):
        return {table: worker.sql(f"SELECT COUNT(*) AS n FROM {table}")[0]["n"]
                for table in ("sessions", "session_events", "fluid_sessions", "fluid_session_nodes")}

    before = chats(a), chats(b)
    damage(a, PARENT_SID)
    with b.active(), TestClient(app) as client:
        answer = client.post(f"/{PARENT_SID}/fork", json={})
    assert answer.status_code == 409 and "is damaged" in answer.json()["detail"]
    assert (chats(a), chats(b)) == before
    # Asked once: a refusal is not a lost answer.
    assert [path for _, path in served.requests].count("/api/v1/network/peer/control/session-fork") == 1
    damage(a, PARENT_SID)  # whole again
    with b.active(), TestClient(app) as client:
        assert client.post(f"/{PARENT_SID}/fork", json={}).status_code == 200
    assert chats(a)["sessions"] == before[0]["sessions"] + 1 and chats(b)["sessions"] == before[1]["sessions"] + 1


def test_publishing_goes_on_past_a_damaged_chat(pair, caplog, monkeypatch):
    a, b = pair
    make_chat(a, "whole", ("one",))
    publish(a)
    real = catalog._publish_session_events

    def reads_a_damaged_block(ctx, coll, session_id, remaining):
        if session_id == CHAT:
            raise events_store.DamagedBlockError("events 1 to 9 are damaged")
        return real(ctx, coll, session_id, remaining)

    monkeypatch.setattr(catalog, "_publish_session_events", reads_a_damaged_block)
    for sid in (CHAT, "whole"):
        with a.active():
            events_db.append_events(sid, [{"type": "message.user", "payload": {"content": "new"}}])
    publish(a)
    exchange(a, b, limit=100_000)
    assert log(b, "whole") == log(a, "whole") and log(b) == log(a)[:-1]
    assert f"Publishing transcripts without chat {CHAT}" in caplog.text
