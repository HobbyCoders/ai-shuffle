"""A chat deleted on its owner leaves no transcript on the workers that mirror it."""
import json

import pytest

from app.db import database
from app.db import network as store
from app.db import sessions
from app.db.async_database import run_sync
from app.db.base import get_db
from app.network import engine, policy
from tests.core.network.harness import converge, exchange, join
from tests.core.network.test_control import _new_session


def _held(worker, session_id):
    """What ``worker`` still holds of one chat: rows and event sync records."""
    counts = {}
    for table in ("session_events", "session_event_counters", "turns"):
        counts[table] = worker.sql(f"SELECT COUNT(*) AS n FROM {table} WHERE session_id = ?", (session_id,))[0]["n"]
    counts["event_records"] = len([r for r in worker.sql(
        "SELECT record_id FROM sync_records WHERE collection = 'session_events'")
        if r["record_id"].split("|", 1)[0] == session_id])
    return counts


def _own_ops(worker):
    return worker.sql("SELECT COUNT(*) AS n FROM sync_ops WHERE origin_device_id = ?", (worker.device_id,))[0]["n"]


def test_a_peer_delete_clears_the_mirrored_transcript(workers):
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    _new_session(a, "gone", "Gone")
    _new_session(a, "kept", "Kept")
    converge([a, b])
    with b.active():
        # A queued turn of the chat held here too (one that ran here before a move).
        b.sql("INSERT INTO turns (id, session_id, state, source, prompt) "
              "VALUES ('turn-held', 'gone', 'completed', 'user', 'a private prompt')")
    before = _held(b, "gone")
    assert before["session_events"] == 2 and before["session_event_counters"] == 1, before
    assert before["event_records"] == 2 and before["turns"] == 1, before
    kept = _held(b, "kept")
    assert kept["session_events"] == 2 and kept["event_records"] == 2, kept
    own_ops = _own_ops(b)

    with a.active():
        assert sessions.delete_session("gone")
        engine.scan_all()
    converge([a, b])

    with b.active():
        assert database.get_session("gone") is None
        assert sessions.chat_was_deleted("gone")
        # The mirror publishes nothing for the deletion it applied.
        assert engine.scan_all() == 0
    # The counter (a number, no text) stays: removing it would take C, a lock
    # the tombstone's apply never took.
    assert _held(b, "gone") == {"session_events": 0, "session_event_counters": 1, "turns": 0,
                                "event_records": 0}
    assert _held(b, "kept") == kept
    assert _own_ops(b) == own_ops
    # The chat's own tombstone stays: it is what refuses a late event (#1222).
    with b.active():
        with get_db() as conn:
            record = store.get_record(conn.cursor(), "sessions", "gone")
    assert record["deleted"] and record["origin_device_id"] == a.device_id, record


def test_a_late_event_for_a_mirrored_deleted_chat_is_still_refused(workers, monkeypatch):
    """The counter left behind does not let a late copy of an event back in (#1222)."""
    from app.db import session_locks

    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    _new_session(a, "gone", "Gone")
    converge([a, b])
    with a.active():
        late = engine.snapshot_chunk("session_events", 0)  # copies made before the delete
        assert sessions.delete_session("gone")
        engine.scan_all()
    converge([a, b])
    assert _held(b, "gone")["session_event_counters"] == 1
    monkeypatch.setattr(session_locks, "_DELETED", {})  # a restart: only the durable record answers
    with b.active():
        engine.apply_snapshot_chunk(late)
    assert _held(b, "gone") == {"session_events": 0, "session_event_counters": 1, "turns": 0,
                                "event_records": 0}


def test_an_owners_snapshot_tombstone_clears_the_mirrored_transcript(workers):
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    _new_session(a, "gone", "Gone")
    _new_session(a, "kept", "Kept")
    converge([a, b])
    kept = _held(b, "kept")
    with a.active():
        assert sessions.delete_session("gone")
        engine.scan_all()
        chunk = engine.snapshot_chunk("sessions", 0)
    with b.active():
        engine.apply_snapshot_chunk(chunk)
        assert database.get_session("gone") is None
    assert _held(b, "gone") == {"session_events": 0, "session_event_counters": 1, "turns": 0,
                                "event_records": 0}
    assert _held(b, "kept") == kept


def _moved_to(worker, session_id, owner):
    """The chat as a hand-off leaves it: ``owner`` runs it from now on."""
    worker.sql("UPDATE sessions SET owner_device_id = ? WHERE id = ?", (owner.device_id, session_id))


def _session_record(worker, session_id):
    with worker.active():
        with get_db() as conn:
            return store.get_record(conn.cursor(), "sessions", session_id)


def test_a_scan_that_missed_a_handoff_signs_no_tombstone(workers):
    """The scan read its held list before the move committed, then the row after.

    The chat is absent from the owner query only because it moved: the scan
    must not sign a deletion for it.
    """
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    _new_session(a, "moved", "Moved")
    _moved_to(a, "moved", b)
    with a.active():
        engine.record_after_commit("sessions", "moved")  # the move, signed by A
        assert not _session_record(a, "moved")["deleted"]
        engine.scan_collection("sessions", owner_only=True, retain=())  # the stale held list
    assert database_row(a, "moved")
    record = _session_record(a, "moved")
    assert not record["deleted"] and record["origin_device_id"] == a.device_id, record


def test_a_scan_signs_no_tombstone_for_a_chat_handed_back_meanwhile(workers, monkeypatch):
    """Phase one saw another owner; by the reread the chat is this worker's again.

    A delete signed by the owner would clear the transcript on every mirror:
    the scan skips it, and the next scan publishes the row.
    """
    a = workers("a")
    with a.active():
        engine.create_network("Home")
        _new_session(a, "back", "Back")
    a.sql("UPDATE sessions SET owner_device_id = 'elsewhere-device' WHERE id = 'back'")
    with a.active():
        engine.record_after_commit("sessions", "back")  # the move, signed by A
    real_read_row = engine._read_row

    def handed_back(cursor, coll, record_id):
        if coll.name == "sessions" and record_id == "back":
            cursor.execute("UPDATE sessions SET owner_device_id = %s WHERE id = 'back'", (a.device_id,))
        return real_read_row(cursor, coll, record_id)

    def ops():
        return [r["op"] for r in a.sql("SELECT op FROM sync_ops WHERE collection = 'sessions' "
                                       "AND record_id = 'back' ORDER BY seq")]

    before = ops()
    with a.active():
        monkeypatch.setattr(engine, "_read_row", handed_back)
        engine.scan_collection("sessions", owner_only=True, retain=())
        monkeypatch.setattr(engine, "_read_row", real_read_row)
        assert ops() == before
        engine.scan_collection("sessions", owner_only=True, retain=())
    assert ops() == before + ["upsert"]
    record = _session_record(a, "back")
    assert not record["deleted"] and record["origin_device_id"] == a.device_id, record


def test_a_scan_retracts_once_a_row_owned_by_no_member(workers):
    """An owner nobody in the network will hear from: the chat is retracted once, as before."""
    a = workers("a")
    with a.active():
        engine.create_network("Home")
        _new_session(a, "orphan", "Orphan")
    a.sql("UPDATE sessions SET owner_device_id = 'not-a-member-device', instance_id = NULL WHERE id = 'orphan'")
    with a.active():
        engine.record_after_commit("sessions", "orphan")  # its last version, signed here
        for _ in range(3):
            engine.scan_collection("sessions", owner_only=True, retain=())
    ops = [r["op"] for r in a.sql("SELECT op FROM sync_ops WHERE collection = 'sessions' "
                                  "AND record_id = 'orphan' ORDER BY seq")]
    assert ops.count("delete") == 1 and ops[-1] == "delete", ops
    assert _session_record(a, "orphan")["deleted"]


def database_row(worker, session_id):
    with worker.active():
        return database.get_session(session_id)


@pytest.mark.parametrize("path", ["envelope", "snapshot"])
def test_a_former_owners_tombstone_keeps_the_new_owners_transcript(workers, path):
    """A hand-off race: the former owner's tombstone reaches the new owner.

    It applies as any winning tombstone always did (the row goes), but it
    does not come from the chat's owner here, so the transcript stays.
    """
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    _new_session(a, "moved", "Moved")
    converge([a, b])
    _moved_to(b, "moved", b)  # B accepted the move; its own version is not out yet
    b.sql("INSERT INTO turns (id, session_id, state, source, prompt) "
          "VALUES ('turn-on-b', 'moved', 'completed', 'user', 'asked on the new owner')")
    with a.active():
        with get_db() as conn:  # what the stale scan signs
            assert engine.record(conn.cursor(), "sessions", "moved", None, ctx=engine.context()) is not None
        chunk = engine.snapshot_chunk("sessions", 0) if path == "snapshot" else None
    if path == "snapshot":
        with b.active():
            engine.apply_snapshot_chunk(chunk)
    else:
        exchange(a, b)
    assert database_row(b, "moved") is None
    record = _session_record(b, "moved")
    assert record["deleted"] and record["origin_device_id"] == a.device_id, record
    held = _held(b, "moved")
    assert held == {"session_events": 2, "session_event_counters": 1, "turns": 1, "event_records": 2}, held


def _losers(worker, record_id):
    """Losing device -> winning device of each conflict recorded for the record."""
    return {r["losing_device_id"]: r["winning_device_id"] for r in worker.sql(
        "SELECT losing_device_id, winning_device_id FROM sync_conflicts WHERE record_id = ?", (record_id,))}


def test_a_new_owners_tombstone_reaching_a_mirror_that_still_names_the_old_owner(workers):
    """A hands the chat to B, B deletes it at once; C hears B's tombstone before A's move.

    C still names A as the owner. The tombstone is accepted on its version
    alone, so A's older move that arrives later cannot bring the chat back.
    """
    a, b, c = workers("a"), workers("b"), workers("c")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    join(a, c)
    _new_session(a, "moved", "Moved")
    converge([a, b, c])
    _moved_to(a, "moved", b)
    with a.active():
        engine.record_after_commit("sessions", "moved")  # the move, signed by A
        move_clock = _session_record(a, "moved")["clock"]
    _moved_to(b, "moved", b)  # B accepted the hand-off and saw A's clock
    with b.active():
        with get_db() as conn:
            store.observe_clock(conn.cursor(), move_clock)
        assert sessions.delete_session("moved")
        engine.scan_all()
    assert database_row(c, "moved")["owner_device_id"] == a.device_id

    exchange(b, c)  # B's tombstone first
    exchange(a, c)  # then A's move
    assert database_row(c, "moved") is None
    record = _session_record(c, "moved")
    assert record["deleted"] and record["origin_device_id"] == b.device_id, record
    # Nothing refused B's tombstone: only A's versions are recorded as losers to it.
    assert _losers(c, "moved") == {a.device_id: b.device_id}
    with c.active():
        assert sessions.chat_was_deleted("moved")
    # The accepted cost: C named A, so B's tombstone left the transcript there.
    assert _held(c, "moved")["session_events"] == 2


def test_a_chat_deleted_from_the_mirror_leaves_no_event_records(workers):
    """The mirror's UI asks the owner, then drops its copy before the tombstone arrives."""
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    _new_session(a, "gone", "Gone")
    _new_session(a, "kept", "Kept")
    converge([a, b])
    kept = _held(b, "kept")
    assert _held(b, "gone")["event_records"] == 2 and kept["event_records"] == 2
    own_ops = _own_ops(b)

    with a.active():  # the owner confirms the forwarded delete
        assert sessions.delete_session("gone")
    with b.active():  # then the mirror drops its copy (app/api/sessions.py)
        assert sessions.delete_session("gone")
    assert _held(b, "gone") == {"session_events": 0, "session_event_counters": 0, "turns": 0,
                                "event_records": 0}

    with a.active():
        engine.scan_all()
    converge([a, b])  # the owner's tombstone, through sync acceptance
    with b.active():
        assert engine.scan_all() == 0
        assert sessions.chat_was_deleted("gone")
    assert _held(b, "gone")["event_records"] == 0
    assert _held(b, "kept") == kept
    assert _own_ops(b) == own_ops
    # The owner keeps its own event versions for the 30-day prune.
    assert _held(a, "gone")["event_records"] == 2


@pytest.mark.asyncio
async def test_a_mirror_delete_whose_tombstone_arrived_first_succeeds(workers, monkeypatch):
    """The owner's tombstone removes the row on the mirror before its own cleanup runs."""
    from fastapi import BackgroundTasks

    from app.api import sessions as sessions_api
    from app.network import control

    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    _new_session(a, "gone", "Gone")
    converge([a, b])

    async def call(device, action, body, **kwargs):
        assert (device, action) == (a.device_id, "session-delete")
        with a.active():
            response = await control.handle(action, body, from_device=b.device_id)
            engine.scan_all()
        exchange(a, b)  # the tombstone lands before the mirror's cleanup
        return json.loads(response.body)  # what the control transport hands back

    monkeypatch.setattr(control, "call", call)
    existing = database_row(b, "gone")
    with b.active():
        await sessions_api._delete_session(existing, BackgroundTasks())
    assert database_row(b, "gone") is None
    with b.active():
        assert await run_sync(sessions.chat_was_deleted, "gone")
    # The absent-row cleanup still ran: the counter the tombstone left is gone.
    assert _held(b, "gone") == {"session_events": 0, "session_event_counters": 0, "turns": 0,
                                "event_records": 0}


def test_a_tombstone_keeps_events_whose_row_never_arrived(workers):
    """No row here: nothing proves who owns the chat, so it is applied as before this fix."""
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    _new_session(a, "early", "Early")
    converge([a, b])
    # Its events came, its row did not (yet).
    b.sql("DELETE FROM sessions WHERE id = 'early'")
    b.sql("DELETE FROM sync_records WHERE collection = 'sessions' AND record_id = 'early'")
    assert _held(b, "early")["session_events"] == 2
    with a.active():
        assert sessions.delete_session("early")
        engine.scan_all()
    converge([a, b])
    with b.active():
        assert sessions.chat_was_deleted("early")
    assert _held(b, "early")["session_events"] == 2
    assert _held(b, "early")["event_records"] == 2


def _forged_page(publisher, session_id, origin):
    """A sessions snapshot page ``publisher`` signs, carrying a winning tombstone
    whose origin field names ``origin``: only the publisher is authenticated."""
    with publisher.active():
        with get_db() as conn:
            cursor = conn.cursor()
            clock = int(store.get_record(cursor, "sessions", session_id)["clock"]) + 100
            store.put_record(cursor, "sessions", session_id, clock=clock, origin_device_id=origin.device_id,
                             content_hash="", deleted=True)
        publisher.sql("DELETE FROM sessions WHERE id = ?", (session_id,))
        return engine.snapshot_chunk("sessions", 0)


@pytest.mark.parametrize("receiver", ["owner", "mirror"])
def test_a_page_from_a_non_owner_naming_the_owner_keeps_the_transcript(workers, receiver):
    a, b, c = workers("a"), workers("b"), workers("c")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    join(a, c)
    _new_session(b, "mine", "Mine")  # B owns it
    converge([a, b, c])
    target = b if receiver == "owner" else a
    target.sql("INSERT INTO turns (id, session_id, state, source, prompt) "
               "VALUES ('turn-mine', 'mine', 'completed', 'user', 'a private prompt')")
    before = _held(target, "mine")
    assert before["session_events"] == 2 and before["event_records"] == 2 and before["turns"] == 1, before

    chunk = _forged_page(c, "mine", b)
    with target.active():
        engine.apply_snapshot_chunk(chunk)
    assert database_row(target, "mine") is None  # the tombstone applies, as before this fix
    assert _held(target, "mine") == before


def test_a_second_tombstone_from_a_former_owner_keeps_the_transcript(workers):
    """The first removes the new owner's row (as before this fix); the second finds no row."""
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    _new_session(a, "moved", "Moved")
    converge([a, b])
    _moved_to(b, "moved", b)
    before = _held(b, "moved")
    for _ in range(2):
        with a.active():
            with get_db() as conn:
                cursor = conn.cursor()
                known = store.get_record(cursor, "sessions", "moved")
                if known["deleted"]:  # signable again: A holds a live version once more
                    store.put_record(cursor, "sessions", "moved", clock=int(known["clock"]),
                                     origin_device_id=a.device_id, content_hash="x", deleted=False)
                assert engine.record(cursor, "sessions", "moved", None, ctx=engine.context()) is not None
        exchange(a, b)
        assert database_row(b, "moved") is None
        assert _held(b, "moved") == before


def test_a_tombstone_for_the_receipt_id_keeps_the_receipts(workers):
    """``deleted-chats`` names the receipts of deleted chats, not a chat."""
    b = workers("b")
    with b.active():
        engine.create_network("Home")
        with get_db() as conn:
            engine.materialize(conn.cursor(), policy.collection("sessions"), "earlier", None)
        assert sessions.chat_was_deleted("earlier")
        with get_db() as conn:
            engine.materialize(conn.cursor(), policy.collection("sessions"), sessions.DELETED_CHATS, None)
        assert sessions.chat_was_deleted("earlier")
