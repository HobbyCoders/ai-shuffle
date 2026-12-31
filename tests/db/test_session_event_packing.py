"""Which chats a maintenance pass packs, when, and in which order.

What needs a real server (locks, retained operations, going back) is in
``test_session_event_packing_postgres.py``.
"""
from contextlib import contextmanager
import json
import threading

import pytest

from app.db import (
    event_blocks, fluid_event_store, fluid_events, retention, session_event_packing as packing,
    session_event_store as store, session_events,
)
from app.db.base import get_db
from tests.db import session_event_cases as cases
from tests.db.session_event_cases import CHAT

CHATS = [f"chat-{at}" for at in range(6)]


def sql(statement, params=()):
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(statement, params)
        return [dict(row) for row in cur.fetchall()] if cur.description else []


def write(session_id, *, idle_days=30, events=20):
    cases.add_chat(session_id, f"sdk-{session_id}")
    session_events.append_events(session_id, [
        {"id": f"{session_id}-{at}", "type": "message.user", "payload": {"content": f"{at} " * 100}}
        for at in range(events)])
    cases.age(session_id, idle_days=idle_days)


def packed_chats():
    return [row["session_id"] for row in sql(
        "SELECT DISTINCT session_id FROM session_event_blocks ORDER BY session_id")]


@pytest.fixture
def chats(monkeypatch):
    cases.small_blocks(monkeypatch)
    cases.set_gate(24)
    for session_id in CHATS:
        write(session_id)


@pytest.fixture
def looked_at(monkeypatch):
    """The chats a pass turned to, in order."""
    seen, real = [], store.pack_chat
    monkeypatch.setattr(store, "pack_chat", lambda chat, *rest: (seen.append(chat), real(chat, *rest))[1])
    return seen


# ─── The gate ────────────────────────────────────────────────────────────────

def test_nothing_is_packed_before_this_logs_own_24_hours(chats):
    cases.set_gate(23.5)
    with get_db() as conn:  # The other log's time does not count here.
        fluid_event_store.gate._write(conn.cursor(), {"start": "x", "healthy_seconds": 90 * 3600})
    assert packing.run_pass() == "waiting (23.5 of 24 healthy hours)" and packed_chats() == []
    cases.set_gate(24)
    assert packing.run_pass()["sessions"] == len(CHATS) and packed_chats() == CHATS


def test_the_timer_counts_for_both_logs(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(event_blocks.time, "monotonic", lambda: clock[0])
    gates = [event_blocks.PackingGate(gate.key) for gate in (fluid_event_store.gate, store.gate)]
    monkeypatch.setattr(fluid_event_store, "gate", gates[0])
    monkeypatch.setattr(store, "gate", gates[1])
    for _ in range(7):
        fluid_events.record_running_time()
        clock[0] += 10 * 60
    with get_db() as conn:
        assert [gate.describe(conn.cursor()) for gate in gates] == ["waiting (1.0 of 24 healthy hours)"] * 2


def test_packing_turned_off_in_a_pass_ends_it_before_the_next_block(chats, monkeypatch):
    real = store.make_block

    def make(found):
        with get_db() as conn:
            store.gate.turn_off(conn.cursor())
        return real(found)

    monkeypatch.setattr(store, "make_block", make)
    packed = packing.run_pass()
    assert packed["blocks"] == packed["failed"] == 0 and packed_chats() == []
    assert packing.run_pass() == "off"


def test_what_a_worker_records_stays_on_it():
    from app.network import policy

    assert not policy.is_shared_setting_key(store.gate.key)
    assert not policy.is_shared_setting_key(packing.POSITION)


# ─── Which chats ─────────────────────────────────────────────────────────────

def test_only_chats_idle_for_a_week_are_packed(chats):
    write("chat-new", idle_days=6.9)
    write("chat-running")
    sql("INSERT INTO turns (id, session_id, state, source) VALUES ('t', 'chat-running', 'queued', 'user')")
    logs = {chat: session_events.get_events(chat, 0) for chat in (*CHATS, "chat-new", "chat-running")}
    packed = packing.run_pass()
    assert packed_chats() == CHATS and packed["failed"] == 0
    assert packed["rows"] == 18 * len(CHATS)  # The first and the last event stay rows.
    assert {chat: session_events.get_events(chat, 0) for chat in logs} == logs
    # A chat in use costs a pass no write.
    assert len(sql("SELECT session_id FROM session_event_pack_marks")) == len(CHATS)


def test_a_pass_with_nothing_to_do_reads_no_event_and_no_version(chats, looked_at, monkeypatch):
    packing.run_pass()
    looked_at.clear()
    statements = []

    class Spy:
        def __init__(self, cur):
            self._cur = cur

        def execute(self, statement, params=()):
            statements.append(statement)
            return self._cur.execute(statement, params)

        def __getattr__(self, name):
            return getattr(self._cur, name)

    real = retention.get_db

    @contextmanager
    def spied():
        with real() as conn:
            yield type("Conn", (), {"cursor": lambda _: Spy(conn.cursor())})()

    monkeypatch.setattr(retention, "get_db", spied)
    assert packing.run_pass() == event_blocks.nothing_packed() and looked_at == []
    assert any("session_event_pack_marks" in statement for statement in statements)
    for table in ("session_events ", "sync_records", "sync_ops"):
        assert not [statement for statement in statements if table in statement]


def test_a_chat_that_goes_on_is_looked_at_again_and_only_that_one(chats, looked_at):
    packing.run_pass()
    looked_at.clear()
    session_events.append_events(CHATS[2], [
        {"id": f"more-{at}", "type": "message.user", "payload": {"content": "more " * 50}} for at in range(9)])
    sql("UPDATE sessions SET updated_at = '2026-01-01' WHERE id = %s", (CHATS[2],))
    # The former last row can go now; the new last one stays.
    assert packing.run_pass()["rows"] == 9 and looked_at == [CHATS[2]]
    looked_at.clear()
    assert packing.run_pass()["rows"] == 0 and looked_at == []


def test_a_small_remainder_is_not_looked_at_until_it_grows(chats, looked_at, monkeypatch):
    monkeypatch.setattr(event_blocks, "MIN_BLOCK_BYTES", 10 ** 6)
    assert packing.run_pass()["blocks"] == 0 and looked_at == CHATS
    looked_at.clear()
    assert packing.run_pass()["blocks"] == 0 and looked_at == []


def test_an_unpacked_chat_is_packed_again(chats, looked_at):
    packing.run_pass()
    looked_at.clear()
    assert cases.unpack_all(CHATS[1]) == 18
    assert packing.run_pass()["rows"] == 18 and looked_at == [CHATS[1]]


def test_an_unpack_during_a_look_is_not_forgotten(chats, monkeypatch):
    """The packer would else mark a chat done whose blocks have just become rows."""
    real = store._finish_look

    def finish(cur, session_id, *rest):
        if session_id == CHATS[0]:
            store.unpack(cur, session_id, store.ranges(cur, session_id)[0][0])
        real(cur, session_id, *rest)

    monkeypatch.setattr(store, "_finish_look", finish)
    packing.run_pass()
    monkeypatch.setattr(store, "_finish_look", real)
    assert cases.counts(CHATS[0])[0] > 2
    packing.run_pass()
    assert cases.counts(CHATS[0]) == (2, 18)


def test_a_mirrored_event_beneath_the_counter_is_seen(chats, looked_at):
    from app.network import catalog

    sql("DELETE FROM session_events WHERE id = %s", (f"{CHATS[3]}-9",))
    packing.run_pass()
    looked_at.clear()
    with get_db() as conn:
        cur = conn.cursor()
        store.make_writable(cur, CHATS[3], low=10, high=10)
        # The mark of a look that found nothing to unpack here:
        cur.execute("INSERT INTO session_event_pack_marks (session_id, next_seq) VALUES (%s, 20) "
                    "ON CONFLICT (session_id) DO UPDATE SET next_seq = 20", (CHATS[3],))
        cur.execute("INSERT INTO session_events (id, session_id, seq, event_type, payload) "
                    "VALUES ('late', %s, 10, 'message.user', '{}')", (CHATS[3],))
        catalog.after_event_mirrored(cur, {"session_id": CHATS[3], "seq": 10})
    packing.run_pass()
    assert looked_at == [CHATS[3]] and cases.counts(CHATS[3]) == (2, 18)


def test_a_bundle_that_fills_a_gap_beneath_the_counter_is_seen(chats, looked_at):
    from scripts import network_migrate

    with get_db() as conn:
        rows = json.loads(json.dumps(network_migrate._display_rows(conn.cursor(), [CHATS[3]])))
    sql("DELETE FROM session_events WHERE id = %s", (f"{CHATS[3]}-9",))
    sql("INSERT INTO session_event_pack_marks (session_id, next_seq) VALUES (%s, 20)", (CHATS[3],))
    bundle = {"version": network_migrate.BUNDLE_VERSION, "tables": {"session_events": rows}}
    assert network_migrate.import_bundle(bundle)["session_events"] == 1
    packing.run_pass()
    assert CHATS[3] in looked_at and cases.counts(CHATS[3]) == (2, 18)


def test_a_deleted_chat_leaves_no_mark(chats):
    from app.db import sessions

    packing.run_pass()
    sessions.delete_session(CHATS[0])
    assert [row["session_id"] for row in sql(
        "SELECT session_id FROM session_event_pack_marks ORDER BY session_id")] == CHATS[1:]


# ─── How long, and where the next pass goes on ───────────────────────────────

@pytest.fixture
def steps(monkeypatch):
    """``steps(n)``: a pass's time is up after ``n`` tries to make a block."""
    tried = []
    real = store.next_range

    def next_range(*args):
        found = real(*args)
        if found[0] is not None:
            tried.append(1)
        return found

    def limit(blocks):
        class Short(event_blocks.Pace):
            def __init__(self, stop=None):
                super().__init__(stop)
                tried.clear()

            def over(self):
                return len(tried) >= blocks

        monkeypatch.setattr(packing, "Pace", Short)

    monkeypatch.setattr(store, "next_range", next_range)
    return limit


def test_a_pass_ends_with_its_time_and_the_next_goes_on(chats, looked_at, steps):
    steps(3)
    seen = []
    for _ in range(40):
        looked_at.clear()
        if not packing.run_pass()["blocks"]:
            break
        seen.append(list(looked_at))
    assert len(seen) > 1
    # Each pass begins with the chat the last one was cut off in, never before it.
    assert [chats_seen[0] for chats_seen in seen] == sorted(chats_seen[0] for chats_seen in seen)
    assert packed_chats() == CHATS and all(cases.counts(chat) == (2, 18) for chat in CHATS)


def test_a_pass_that_was_cut_off_comes_round_to_the_first_chats(chats, looked_at, steps):
    steps(1)
    sql("INSERT INTO system_settings (key, value) VALUES (%s, %s)", (packing.POSITION, CHATS[3]))
    packing.run_pass()
    assert looked_at == [CHATS[4]]
    steps(10 ** 6)
    looked_at.clear()
    packing.run_pass()
    assert looked_at == [CHATS[4], CHATS[5], *CHATS[:4]]
    assert sql("SELECT value FROM system_settings WHERE key = %s", (packing.POSITION,)) == [{"value": ""}]


def test_a_chat_that_always_fails_does_not_keep_its_place(chats, looked_at, steps, monkeypatch):
    """Without the position the first chats would use up every pass."""
    real = store.make_block
    monkeypatch.setattr(store, "make_block", lambda found: 1 / 0 if found.session_id == CHATS[0] else real(found))
    steps(1)
    for _ in range(40):
        packing.run_pass()
    assert packed_chats() == CHATS[1:]


def test_a_stop_ends_the_pass_after_the_block_in_progress(chats, monkeypatch):
    stop, real = threading.Event(), store.move_into_block
    monkeypatch.setattr(store, "move_into_block", lambda *step: (real(*step), stop.set())[0])
    monkeypatch.setattr(event_blocks.Pace, "REST", 10 ** 6)  # A rest must end with the stop, too.
    packed = packing.run_pass(stop=stop)
    assert packed["blocks"] == 1 and packed_chats() == CHATS[:1]
    stop.clear()
    monkeypatch.setattr(event_blocks.Pace, "REST", 0)
    monkeypatch.setattr(store, "move_into_block", real)
    packing.run_pass()
    assert packed_chats() == CHATS


# ─── One chat does not stop the others ───────────────────────────────────────

def test_a_chat_that_fails_is_counted_and_tried_again(chats, monkeypatch, caplog):
    real = store.make_block
    monkeypatch.setattr(store, "make_block", lambda found: 1 / 0 if found.session_id == CHATS[2] else real(found))
    before = session_events.get_events(CHATS[2], 0)
    with caplog.at_level("INFO"):
        packed = packing.run_pass()
    assert packed["failed"] == 1 and packed["sessions"] == 5 and CHATS[2] not in packed_chats()
    assert session_events.get_events(CHATS[2], 0) == before and "1 sessions failed" in caplog.text
    monkeypatch.setattr(store, "make_block", real)
    assert packing.run_pass()["sessions"] == 1 and packed_chats() == CHATS


def test_a_chat_with_a_damaged_block_does_not_stop_the_others(chats):
    packing.run_pass()
    for chat in CHATS[:2]:
        session_events.append_events(chat, [
            {"id": f"{chat}-more-{at}", "type": "system.note", "payload": {"text": "m " * 90}} for at in range(5)])
        sql("UPDATE sessions SET updated_at = '2026-01-01' WHERE id = %s", (chat,))
    sql("UPDATE session_event_blocks SET data = %s WHERE session_id = %s", (b"x", CHATS[0]))
    # New rows after a damaged block can be packed: packing opens no other block.
    assert packing.run_pass()["rows"] == 10
    with pytest.raises(event_blocks.DamagedBlockError):
        session_events.get_events(CHATS[0], 0)
    assert len(session_events.get_events(CHATS[1], 0)) == 25


def test_a_chat_that_wakes_up_while_it_is_packed_stays_as_it_is(chats, looked_at, monkeypatch):
    real = store.make_block

    def make(found):
        if found.session_id == CHATS[1]:
            session_events.append_events(CHATS[1], [{"id": "awake", "type": "message.user", "payload": {}}])
            sql("UPDATE sessions SET updated_at = '2099-01-01' WHERE id = %s", (CHATS[1],))
        return real(found)

    monkeypatch.setattr(store, "make_block", make)
    packed = packing.run_pass()
    assert packed["failed"] == 0 and packed_chats() == [chat for chat in CHATS if chat != CHATS[1]]
    assert len(session_events.get_events(CHATS[1], 0)) == 21
    # Idle again, it has its turn.
    sql("UPDATE sessions SET updated_at = '2026-01-01' WHERE id = %s", (CHATS[1],))
    monkeypatch.setattr(store, "make_block", real)
    assert packing.run_pass()["rows"] == 19 and packed_chats() == CHATS


# ─── The report ──────────────────────────────────────────────────────────────

def test_maintenance_reports_what_it_packed(chats, caplog, monkeypatch):
    from app.db import database, table_rebuild

    order = []
    real = packing.run_pass
    monkeypatch.setattr(packing, "run_pass", lambda **kw: (order.append("pack"), real(**kw))[1])
    monkeypatch.setattr(table_rebuild, "run_pass", lambda **_: order.append("rebuild"))
    with caplog.at_level("INFO"):
        result = database.run_database_maintenance()["packed_session_events"]
    assert (result["sessions"], result["rows"], result["failed"]) == (6, 108, 0) and order == ["pack", "rebuild"]
    assert f"session_events: packed 108 rows of 6 idle sessions into {result['blocks']} blocks" in caplog.text
    assert "'packed_session_events': {'sessions': 6" in caplog.text
    cases.set_gate(3)
    assert database.run_database_maintenance()["packed_session_events"] == "waiting (3.0 of 24 healthy hours)"


def test_a_stopped_maintenance_does_not_begin_to_pack(chats):
    from app.db import database

    stop = threading.Event()
    stop.set()
    assert "packed_session_events" not in database.run_database_maintenance(stop=stop)
    assert packed_chats() == []


def test_the_seed_chat_reads_the_same_after_a_pass(monkeypatch):
    cases.small_blocks(monkeypatch)
    cases.seed()
    cases.set_gate(24)
    before = cases.snapshot()
    assert packing.run_pass()["blocks"] > 3 and cases.counts(CHAT)[1] > 100
    assert cases.snapshot() == before
