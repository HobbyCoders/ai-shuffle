"""The packing pass on PostgreSQL: retained operations, locks, the statistics of an
idle pass, and going back to rows for both packed logs with one command."""
import threading

import pytest

from app.db import (
    base, event_blocks, fluid_event_store, fluid_events, session_event_packing as packing,
    session_event_store as store, session_events, session_recall,
)
from app.maintenance import fluid_event_blocks as command
from tests.db import fluid_event_cases as fluid_cases, session_event_cases as cases
from tests.db.postgres_harness import pg_schema, requires_real_pg  # noqa: F401

pytestmark = requires_real_pg
CHATS = [f"chat-{at}" for at in range(4)]


def sql(statement, params=()):
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute(statement, params)
        return [dict(row) for row in cur.fetchall()] if cur.description else []


def _wipe():
    for table in ("session_event_blocks", "session_event_pack_marks", "session_events", "session_event_counters",
                  "fluid_session_event_blocks", "fluid_session_events", "turns", "sync_records", "sync_ops",
                  "sessions", "session_recall_text", "session_recall_backfill"):
        sql(f"DELETE FROM {table} WHERE TRUE")
    sql("DELETE FROM system_settings WHERE key LIKE 'migration:%%event%%'")


@pytest.fixture(autouse=True)
def chats(monkeypatch):
    with base.get_db() as conn:
        assert session_recall.install_objects(conn.cursor())
    assert session_recall.install_triggers()
    with base.get_db() as conn:
        store.create_schema(conn.cursor())
    _wipe()
    cases.small_blocks(monkeypatch)
    for session_id in CHATS:
        cases.add_chat(session_id, f"sdk-{session_id}")
        session_events.append_events(session_id, [
            {"id": f"{session_id}-{at}", "type": "message.user", "payload": {"content": f"{at} " * 100}}
            for at in range(20)])
        cases.age(session_id)
        sql("INSERT INTO sync_records (collection, record_id, clock, origin_device_id, content_hash, deleted, order_seq) "
            "SELECT 'session_events', session_id || '|' || seq, seq + 7, 'device', md5(id), FALSE, seq "
            "FROM session_events WHERE session_id = %s", (session_id,))
    cases.set_gate(24)
    yield
    _wipe()


def rows_and_versions():
    return (sql("SELECT *, CAST(payload AS TEXT) AS body FROM session_events ORDER BY session_id, seq"),
            sql("SELECT record_id, clock, origin_device_id, content_hash, deleted, order_seq FROM sync_records "
                "ORDER BY record_id"),
            sql("SELECT session_id, seq, CAST(event AS TEXT) AS body FROM fluid_session_events ORDER BY session_id, seq"),
            sql("SELECT session_id, next_seq FROM session_event_counters ORDER BY session_id"))


# ─── Which chats ─────────────────────────────────────────────────────────────

def _op(session_id, seq, number):
    sql("INSERT INTO sync_ops (origin_device_id, incarnation, seq, collection, record_id, op, clock, lane, envelope) "
        "VALUES ('device', 1, %s, 'session_events', %s, 'upsert', 1, 'history', '{}')",
        (number, f"{session_id}|{seq}"))


def test_an_operation_whose_event_is_gone_holds_nothing_back():
    _op(CHATS[0], 900, 1)
    _op(CHATS[0], 7, 2)
    sql("DELETE FROM session_events WHERE id = %s", (f"{CHATS[0]}-6",))  # That is seq 7.
    assert packing.run_pass()["sessions"] == len(CHATS)
    assert cases.counts(CHATS[0]) == (2, 17)
    # Nor does the chat wait for them: no later pass asks for it.
    assert sql("SELECT waits_for FROM session_event_pack_marks WHERE session_id = %s", (CHATS[0],)) == [
        {"waits_for": None}]


def test_a_chat_held_back_by_operations_waits_for_the_last_of_them(looked_at):
    for number, seq in enumerate((5, 6, 12), start=1):
        _op(CHATS[0], seq, number)
    packing.run_pass()
    assert cases.counts(CHATS[0])[0] == 5
    looked_at.clear()
    sql("DELETE FROM sync_ops WHERE seq <= 2")  # Retention removes the oldest first.
    packing.run_pass()
    assert looked_at == [] and cases.counts(CHATS[0])[0] == 5
    sql("DELETE FROM sync_ops WHERE TRUE")
    packing.run_pass()
    assert looked_at == [CHATS[0]] and cases.counts(CHATS[0]) == (2, 18)


@pytest.fixture
def looked_at(monkeypatch):
    seen, real = [], store.pack_chat
    monkeypatch.setattr(store, "pack_chat", lambda chat, *rest: (seen.append(chat), real(chat, *rest))[1])
    return seen


def _a_week_later():
    sql("UPDATE session_event_pack_marks SET looked_at = looked_at - INTERVAL '7 days'")


def test_an_operation_that_is_never_dropped_does_not_hold_a_chat_for_good(looked_at):
    """Retention keeps the last operation of every stream."""
    for number, seq in enumerate((5, 6, 12), start=1):
        _op(CHATS[0], seq, number)
    packing.run_pass()
    sql("DELETE FROM sync_ops WHERE seq <= 2")
    looked_at.clear()
    assert packing.run_pass()["rows"] == 0 and looked_at == []
    _a_week_later()
    # The chats that wait for nothing are not looked at again.
    assert packing.run_pass()["rows"] == 2 and looked_at == [CHATS[0]]
    assert [row["seq"] for row in sql("SELECT seq FROM session_events WHERE session_id = %s ORDER BY seq",
                                      (CHATS[0],))] == [1, 12, 20]
    looked_at.clear()
    assert packing.run_pass()["rows"] == 0 and looked_at == []


def test_a_stop_ends_the_look_through_a_chat_that_is_held_back(monkeypatch):
    for seq in range(1, 21):
        _op(CHATS[0], seq, seq)
    monkeypatch.setattr(store, "_FILL_ROWS", 5)
    stop, reads, real = threading.Event(), [], store._awaited

    def awaited(cur, session_id, spans):
        reads.append(session_id)
        stop.set()
        return real(cur, session_id, spans)

    monkeypatch.setattr(store, "_awaited", awaited)
    assert packing.run_pass(stop=stop) == event_blocks.nothing_packed() and reads == [CHATS[0]]
    # Not finished, so the next pass looks again, all the way.
    monkeypatch.setattr(store, "_awaited", real)
    assert packing.run_pass()["sessions"] == len(CHATS) - 1
    assert sql("SELECT waits_for FROM session_event_pack_marks WHERE session_id = %s", (CHATS[0],)) == [{"waits_for": 19}]


def test_a_merged_row_behind_a_block_waits_for_its_fragments():
    """Its fragments are asked for from the row before it, not from the block's end."""
    chat = CHATS[0]
    sql("DELETE FROM session_events WHERE session_id = %s AND seq BETWEEN 8 AND 11", (chat,))
    sql("UPDATE session_events SET event_type = 'assistant.text_delta', payload = %s WHERE session_id = %s AND seq = 12",
        ('{"text": "merged", "merged_from_seq": 8}', chat))
    _op(chat, 2, 1)
    _op(chat, 9, 2)

    def rows():
        return [row["seq"] for row in sql("SELECT seq FROM session_events WHERE session_id = %s ORDER BY seq", (chat,))]

    packing.run_pass()
    assert rows() == [1, 2, 12, 20]
    sql("DELETE FROM sync_ops WHERE seq = 1")
    _a_week_later()
    packing.run_pass()
    assert rows() == [1, 12, 20]
    sql("DELETE FROM sync_ops WHERE TRUE")
    packing.run_pass()
    assert rows() == [1, 20]


def _scans():
    sql("SELECT pg_stat_force_next_flush()")
    return {row["relname"]: row["scans"] for row in sql(
        "SELECT relname, seq_scan + COALESCE(idx_scan, 0) AS scans FROM pg_stat_user_tables "
        "WHERE schemaname = current_schema() AND relname IN ('session_events', 'sync_records', 'sync_ops', "
        "'session_event_blocks', 'session_event_pack_marks')")}


def test_a_pass_with_nothing_to_do_scans_no_large_table():
    packing.run_pass()
    before = _scans()
    assert packing.run_pass() == event_blocks.nothing_packed()
    after = _scans()
    changed = {name for name in before if after[name] != before[name]}
    assert changed <= {"session_event_pack_marks"}, (before, after)


# ─── Locks ───────────────────────────────────────────────────────────────────

def test_a_chat_that_someone_else_holds_is_left_for_the_next_pass():
    with base.get_db() as conn:
        store.lock(conn.cursor(), CHATS[1])
        assert packing.run_pass()["sessions"] == len(CHATS) - 1  # And it did not wait.
    assert cases.counts(CHATS[1]) == (20, 0)
    assert packing.run_pass()["sessions"] == 1


def test_turning_packing_off_waits_for_the_block_in_progress(monkeypatch):
    off, real = threading.Event(), store.move_into_block
    threads = []

    def turn_off():
        with base.get_db() as conn:
            store.gate.turn_off(conn.cursor())
        off.set()

    def move(*step):
        moved = real(*step)
        if not threads:
            threads.append(threading.Thread(target=turn_off))
            threads[0].start()
            assert not off.wait(0.5)
        return moved

    monkeypatch.setattr(store, "move_into_block", move)
    assert packing.run_pass()["blocks"] >= 1
    threads[0].join(10)
    assert off.is_set() and packing.run_pass() == "off"
    assert cases.counts(CHATS[-1]) == (20, 0)


# ─── Going back ──────────────────────────────────────────────────────────────

@pytest.fixture
def disk(monkeypatch, tmp_path):
    """The test cluster is not laid out like a worker's, so say where it is."""
    from app.maintenance import session_recall_cache
    monkeypatch.setattr(session_recall_cache, "managed_data_directory", lambda *_: tmp_path)

    def free(amount):
        monkeypatch.setattr(event_blocks.shutil, "disk_usage", lambda _: type("U", (), {"free": amount}))
    free(10 ** 12)
    return free


@pytest.fixture
def both(chats):
    """Both logs packed; what they were before."""
    fluid_cases.write(fluid_cases.turn(1, "x"))
    fluid_events.maintain_fluid_event_log(7)
    before = rows_and_versions()
    fluid_cases.pack()
    packing.run_pass()
    packed = rows_and_versions()
    assert packed[2] == [] and len(packed[0]) == len(packed[1]) == 2 * len(CHATS)
    return before


def status():
    with base.get_db() as conn:
        cur = conn.cursor()
        return fluid_event_store.gate.describe(cur), store.gate.describe(cur)


def test_one_command_puts_both_logs_back_and_turns_both_packers_off(both, disk):
    restored, failed = command.unpack_all()
    assert failed == [] and restored == len(both[2]) + 18 * len(CHATS)
    assert rows_and_versions() == both
    assert status() == ("off", "off") and packing.run_pass() == "off"
    assert "packed" not in fluid_events.maintain_fluid_event_log(7)


def test_it_goes_on_after_an_interruption(both, disk, monkeypatch):
    real, done = store.unpack, []

    def unpack(*args):
        if len(done) == 3:
            raise KeyboardInterrupt
        done.append(args)
        return real(*args)

    monkeypatch.setattr(store, "unpack", unpack)
    with pytest.raises(KeyboardInterrupt):
        command.unpack_all()
    assert status() == ("off", "off") and rows_and_versions()[2] == both[2]
    left = sql("SELECT COUNT(*) AS n FROM session_event_blocks")[0]["n"]
    assert left and rows_and_versions() != both
    monkeypatch.setattr(store, "unpack", real)
    assert command.unpack_all()[1] == [] and rows_and_versions() == both


def test_the_disk_must_take_both_logs_before_anything_changes(both, disk):
    from app.maintenance.session_recall_cache import ManagedDataDirectoryError

    with base.get_db() as conn:
        cur = conn.cursor()
        needs = (command.space_needed(fluid_event_store.packed_totals(cur)),
                 command.space_needed(store.packed_totals(cur), command.DISPLAY_ROW))
    assert min(needs) > 0
    before = rows_and_versions()
    disk(1024 ** 3 + max(needs) + 1)  # Enough for either log alone.
    with pytest.raises(ManagedDataDirectoryError, match="Not enough free disk space"):
        command.unpack_all()
    assert status() == ("on", "on") and rows_and_versions() == before
    disk(1024 ** 3 + sum(needs))
    assert command.unpack_all()[1] == []


def test_blocks_that_cannot_be_put_back_are_named_and_the_others_are(both, disk, caplog, capsys):
    sql("UPDATE session_event_blocks SET data = 'x' WHERE session_id = %s AND first_seq = 2", (CHATS[0],))
    sql("INSERT INTO session_events (id, session_id, seq, event_type) VALUES (%s, 'copy', 1, 'system.note')",
        (f"{CHATS[1]}-5",))
    sql("UPDATE fluid_session_event_blocks SET data = 'x' WHERE first_seq = 1")
    _, failed = command.unpack_all()
    assert failed == sorted([*CHATS[:2], fluid_cases.SDK])
    assert f"chat {CHATS[0]} " in caplog.text and "has the same id as event 1 of chat copy" in caplog.text
    assert "is damaged" in capsys.readouterr().out
    assert [row["session_id"] for row in sql(
        "SELECT session_id FROM session_event_blocks ORDER BY session_id")] == CHATS[:2]
    # With the other chat gone, a second run puts that block back.
    sql("DELETE FROM session_events WHERE session_id = 'copy'")
    assert command.unpack_all()[1] == sorted([CHATS[0], fluid_cases.SDK])


def test_allowing_packing_again_turns_both_on(both, disk, monkeypatch, capsys):
    monkeypatch.setattr(base, "init_pool", lambda **_: None)
    monkeypatch.setattr(base, "close_pool", lambda: None)
    assert command.main(["--unpack"]) == 0 and status() == ("off", "off")
    assert command.main(["--allow-packing"]) == 0
    assert status() == ("waiting (0.0 of 24 healthy hours)",) * 2
    cases.set_gate(24)
    assert packing.run_pass()["sessions"] == len(CHATS)  # What was unpacked is looked at again.
