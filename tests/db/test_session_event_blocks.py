"""A chat's packed display events read, change and go as if they were still rows.

The same corpus runs on PostgreSQL in ``test_session_event_blocks_postgres.py``,
with what needs a real server: locks, triggers, search, a killed packer.
"""
import json

import pytest

from app.db import event_blocks, session_event_store as store, session_events, session_locks
from app.db.base import get_db
from app.db.event_blocks import ChatInUse, DamagedBlockError
from tests.db import session_event_cases as cases
from tests.db.session_event_cases import CHAT


@pytest.fixture
def chat(monkeypatch):
    cases.small_blocks(monkeypatch)
    cases.seed()


def sql(statement, params=()):
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(statement, params)
        return [dict(row) for row in cur.fetchall()] if cur.description else []


def next_seq():
    return sql("SELECT next_seq FROM session_event_counters WHERE session_id = %s", (CHAT,))[0]["next_seq"]


def test_every_reader_gives_the_same_for_rows_and_blocks(chat):
    before, rows = cases.snapshot(), cases.raw_rows()
    packed = cases.pack()
    live, in_blocks = cases.counts()
    assert packed["blocks"] > 3 and packed["rows"] == in_blocks > 100 and live + in_blocks == len(rows)
    after = cases.snapshot()
    for name in before:
        assert after[name] == before[name], name
    # And again half way, with blocks and rows mixed.
    with get_db() as conn:
        cur = conn.cursor()
        assert store.unpack(cur, CHAT, store.ranges(cur, CHAT)[1][0])
    assert cases.snapshot() == before
    cases.unpack_all()
    assert cases.raw_rows() == rows
    assert cases.snapshot() == before


def test_the_kept_rows_and_the_counter(monkeypatch):
    cases.small_blocks(monkeypatch)
    cases.add_chat()
    session_events.append_events(CHAT, [
        {"id": "c1", "type": "queue.cancelled", "payload": {}},
        {"id": "c2", "type": "queued_message.withdrawn", "payload": {"message_id": "m"}},
        *({"id": f"e{at}", "type": "message.user", "payload": {"content": str(at)}} for at in range(30))])
    cases.age()
    epoch, counter = session_events.get_reader_epoch(CHAT), next_seq()
    cases.pack()
    kept = sql("SELECT id FROM session_events WHERE session_id = %s ORDER BY seq", (CHAT,))
    # The first row, the first that counts as history (with what lies between), the last.
    assert [row["id"] for row in kept] == ["c1", "c2", "e0", "e29"]
    assert session_events.get_reader_epoch(CHAT) == epoch
    assert session_events.get_max_seq(CHAT) == 32 and next_seq() == counter == 32
    from app.db import network
    assert network.max_event_seq(CHAT) == 32
    assert session_events.append_events(CHAT, [{"type": "message.user", "payload": {"content": "new"}}]) == (33, 33)


@pytest.mark.parametrize("kind", store.NOT_HISTORY)
def test_a_packed_chat_takes_no_backfill_whatever_its_ends_are(monkeypatch, kind):
    # A mid-session fork starts with references to the pages it kept, and its
    # last event may be one of these too: only the row between them can tell.
    cases.small_blocks(monkeypatch)
    cases.add_chat()
    ends = [{"id": f"{at}", "type": kind, "payload": {"hash": f"page-{at}"}} for at in range(6)]
    session_events.append_events(CHAT, ends[:2])
    assert session_events.can_backfill_events(CHAT)
    session_events.append_events(CHAT, [
        *({"id": f"e{at}", "type": "message.user", "payload": {"content": str(at)}} for at in range(30)), *ends[2:]])
    cases.age()
    assert cases.pack()["rows"] == 32
    kept = sql("SELECT id FROM session_events WHERE session_id = %s ORDER BY seq", (CHAT,))
    assert [row["id"] for row in kept] == ["0", "1", "e0", "5"]
    assert not session_events.can_backfill_events(CHAT)
    assert not session_events.can_backfill_events(CHAT, allow_empty=False)
    old = [{"type": "message.user", "payload": {"content": "imported again"}}]
    assert session_events.append_backfill_events(CHAT, old) is None


@pytest.mark.parametrize("carry", [True, False])
def test_a_copy_takes_artifact_references_only_when_told_to(chat, carry):
    def copied(name):
        cases.add_chat(name, f"ses_{name}")
        made = session_events.copy_session_events(CHAT, name, carry_artifacts=carry)
        events = session_events.get_events(name, 0, limit=1000)
        assert made == len(events) == session_events.get_max_seq(name)
        return [(row["seq"], row["event_type"], row["payload"]) for row in events]

    from_rows = copied("copy-of-rows")
    cases.pack()
    assert not sql("SELECT 1 FROM session_events WHERE session_id = %s AND event_type = 'artifact.created'", (CHAT,))
    from_blocks = copied("copy-of-blocks")
    assert json.dumps(from_blocks).replace("copy-of-blocks", "copy-of-rows") == json.dumps(from_rows)
    assert ("artifact.created" in {row[1] for row in from_blocks}) is carry


def test_a_counter_behind_the_log_is_not_packed(chat):
    sql("UPDATE session_event_counters SET next_seq = 7 WHERE session_id = %s", (CHAT,))
    assert cases.pack()["blocks"] == 0


@pytest.mark.parametrize("put", [
    "UPDATE sessions SET updated_at = '2999-01-01T00:00:00+00:00' WHERE id = %s",
    "UPDATE sessions SET owner_device_id = NULL, instance_id = 'another-install' WHERE id = %s",
    "INSERT INTO turns (id, session_id, position, state, source, payload) VALUES ('t', %s, 1, 'queued', 'user', '{}')",
    "INSERT INTO runs (id, session_id, runner_id, fence_token, state, lease_expires_at) "
    "VALUES ('r', %s, 'w', 1, 'active', '2026-01-01')",
    "INSERT INTO handoff_history_chunks (token, session_id, table_name, batch_no, rows) "
    "VALUES ('t', %s, 'session_events', 0, '[]')",
    "INSERT INTO network_transcript_backfill (session_id, done) VALUES (%s, FALSE)",
    "INSERT INTO network_transcript_repairs (session_id, not_before) VALUES (%s, '2026-01-01')",
])
def test_a_chat_that_may_still_change_is_left_alone(chat, put):
    # Both before anything is read, and between reading and moving.
    cutoff = "2026-12-01T00:00:00+00:00"
    with get_db() as conn:
        found, _ = store.next_range(conn.cursor(), CHAT, cutoff)
    made = store.make_block(found)
    sql(put, (CHAT,))
    before = cases.counts()
    assert cases.pack()["blocks"] == 0
    with pytest.raises(ChatInUse), get_db() as conn:
        store.move_into_block(conn.cursor(), cutoff, found, made)
    assert cases.counts() == before


def test_only_an_operation_whose_event_still_exists_blocks_its_range(chat):
    def op(at, record_id):
        sql("INSERT INTO sync_ops (collection, record_id, origin_device_id, incarnation, seq, clock, op, envelope) "
            "VALUES ('session_events', %s, 'd', 1, %s, 1, 'upsert', '{}')",
            (record_id, at))

    op(1, f"{CHAT}|29")  # The event merged away: nothing waits for it.
    op(2, f"{CHAT}|60")
    cases.pack()
    held = {row["seq"] for row in sql("SELECT seq FROM session_events WHERE session_id = %s", (CHAT,))}
    assert 60 in held and len(held) < 10
    assert not any(first <= 60 <= last for first, last in ranges())
    assert not {28, 30} & held  # what lies on both sides of the event that is gone


def ranges():
    with get_db() as conn:
        return store.ranges(conn.cursor(), CHAT)


def _without_counter():
    return {name: value for name, value in cases.snapshot().items() if name != "get_max_seq"}


def test_an_import_brings_back_an_event_missing_inside_a_packed_range(chat):
    from scripts import network_migrate

    sql("DELETE FROM session_events WHERE session_id = %s", ("nobody",))
    with get_db() as conn:
        rows = network_migrate._display_rows(conn.cursor(), [CHAT])
    whole = session_events.get_events(CHAT, 0, 1000)
    lost = [row["id"] for row in rows[40:42]] + [rows[80]["id"]]
    sql(f"DELETE FROM session_events WHERE id IN ({', '.join(['%s'] * len(lost))})", lost)
    cases.pack()
    blocks = ranges()
    bundle = json.loads(json.dumps({"version": network_migrate.BUNDLE_VERSION, "tables": {"session_events": rows}}))
    assert network_migrate.import_bundle(bundle, dry_run=True)["session_events"] == 3 and ranges() == blocks
    assert network_migrate.import_bundle(bundle)["session_events"] == 3
    assert session_events.get_events(CHAT, 0, 1000) == whole
    # Only the blocks that lacked something are rows now.
    assert set(ranges()) < set(blocks) and len(ranges()) >= len(blocks) - 2 and len(ranges()) > 1
    after = cases.counts()
    assert network_migrate.import_bundle(bundle)["session_events"] == 0 and cases.counts() == after
    cases.pack()
    held = cases.counts()
    assert network_migrate.import_bundle(bundle)["session_events"] == 0 and cases.counts() == held


def test_an_event_that_arrives_again_adds_nothing(chat):
    again = cases.turn_events("two")[3]
    before = _without_counter()
    seq, _ = session_events.append_events(CHAT, [again])  # to a row: a number goes unused, nothing else
    assert _without_counter() == before
    cases.age()
    cases.pack()
    assert session_events.append_events(CHAT, [again]) == (seq + 1, seq + 1)
    assert _without_counter() == before
    # Together with a new one, only the new one is added.
    first, last = session_events.append_events(CHAT, [
        cases.turn_events("two")[4], {"id": "fresh", "type": "message.user", "payload": {"content": "x"}}])
    assert (first, last) == (seq + 2, seq + 3)
    assert [e["id"] for e in session_events.get_events(CHAT, seq)] == ["fresh"]


@pytest.mark.parametrize("what", ["data", "types", "id_hashes", "message_marks", "row_count", "checksum"])
def test_a_damaged_block_is_never_a_partial_answer(chat, what):
    cases.pack()
    row = sql(f"SELECT first_seq, {what} AS value FROM session_event_blocks ORDER BY first_seq")[1]
    value = row["value"]
    broken = {"data": lambda: bytes(value)[:-1] + bytes([bytes(value)[-1] ^ 1]),
              "id_hashes": lambda: bytes(value)[1:] + b"x", "row_count": lambda: value + 1}.get(
        what, lambda: value + "1")()
    sql(f"UPDATE session_event_blocks SET {what} = %s WHERE first_seq = %s", (broken, row["first_seq"]))
    for read in (lambda: session_events.get_events(CHAT, 0), lambda: session_events.read_events(CHAT),
                 lambda: cases.unpack_all(), lambda: session_events.copy_session_events(CHAT, "chat-copy")):
        with pytest.raises(DamagedBlockError, match="damaged"):
            read()
    # What needs none of it still answers, and the chat can still be deleted.
    assert session_events.get_max_seq(CHAT)
    with get_db() as conn:
        store.delete(conn.cursor(), CHAT, keep_versions=True)
    assert cases.counts() == (0, 0)


@pytest.mark.parametrize("column, broken, notice", [
    ("id_hashes", b"x" * 9, ("by id", "ids", "unpack")), ("id_hashes", b"", ("unpack",)),
    ("versions", b"x", ("versions", "all versions", "page", "unpack")),
    ("versions", b"", ("versions", "all versions", "page", "unpack")),
    ("message_marks", "x", ("by id", "ids", "unpack")), ("types", "", ("by id", "ids", "unpack")),
    ("row_count", 0, ("by id", "ids", "unpack")), ("data", b"", ("by id", "ids", "unpack")),
    ("codec", "x", ("by id", "ids", "unpack")),
])
def test_a_column_that_cannot_be_parsed_is_damage_and_no_other_error(chat, column, broken, notice):
    cases.pack()
    event = session_events.get_events(CHAT, 0, 1000)[40]
    sql(f"UPDATE session_event_blocks SET {column} = %s", (broken,))
    record = f"{CHAT}|{event['seq']}"
    lookups = {
        "by id": lambda cur: store.by_id(cur, CHAT, [event["id"]]),
        "ids": lambda cur: store.packed_ids(cur, CHAT, [event["id"]]),
        "versions": lambda cur: store.records(cur, [record]),
        "all versions": lambda cur: store.packed_records(cur, CHAT),
        "page": lambda cur: store.versions_after(cur, None, 10),
        "unpack": lambda cur: store.make_writable(cur, CHAT),
    }
    noticed = []
    for name, lookup in lookups.items():
        try:
            with get_db() as conn:
                lookup(conn.cursor())
        except DamagedBlockError:
            noticed.append(name)
    assert tuple(noticed) == notice


def test_an_id_that_another_chat_has_too_loses_nothing(chat):
    """No key of the table can refuse an id that is only in a block. Nothing in the
    app gives two chats the same one; a malformed copy may."""
    events = session_events.get_events(CHAT, 0, 1000)
    cases.pack()
    twin = events[50]
    with get_db() as conn:
        first = store.packed_ids(conn.cursor(), CHAT, [twin["id"]])[twin["id"]]
    cases.add_chat(cases.OTHER, "ses_other000001")
    session_events.append_events(cases.OTHER, [
        {"id": twin["id"], "type": "message.user", "payload": {"content": "other"}},
        {"type": "message.user", "payload": {"content": "last"}}])
    other = session_events.get_events(cases.OTHER, 0)
    assert len(other) == 2 and session_events.get_events(CHAT, 0, 1000) == events

    with pytest.raises(store.EventIdTaken, match="same id") as refused, get_db() as conn:
        store.unpack(conn.cursor(), CHAT, first)
    assert CHAT in str(refused.value) and cases.OTHER in str(refused.value) and twin["id"] in str(refused.value)
    held = cases.counts()
    assert session_events.get_events(CHAT, 0, 1000) == events and session_events.get_events(cases.OTHER, 0) == other
    # The other blocks of this chat, and those of other chats, are put back.
    restored, failed = store.unpack_all()
    assert failed == [CHAT] and [start for start, _ in ranges()] == [first] and restored == held[1] - cases.counts()[1]
    assert session_events.get_events(CHAT, 0, 1000) == events and session_events.get_events(cases.OTHER, 0) == other

    from app.db import sessions
    sessions.delete_session(cases.OTHER)
    assert store.unpack_all()[1] == [] and cases.counts()[1] == 0
    assert session_events.get_events(CHAT, 0, 1000) == events


def test_a_copy_of_a_packed_chat_is_the_copy_of_its_rows(chat):
    def copied(dest):
        cases.add_chat(dest, dest)
        session_events.copy_session_events(CHAT, dest)
        return [(e["seq"], e["event_type"], json.dumps(e["payload"], sort_keys=True), e["turn_id"], str(e["created_at"]))
                for e in session_events.get_events(dest, 0, limit=1000)]

    before = copied("fork-1")
    cases.pack()
    assert copied("fork-2") == before and len(before) > 100
    assert sum(cases.counts()) == len(cases.READERS["get_events"]())


def test_a_late_first_fragment_meets_its_merged_run_in_a_block(chat):
    def meet(packed):
        turn = "late-packed" if packed else "late-rows"
        first, _ = session_events.append_events(CHAT, [
            {"id": f"{turn}-{at}", "type": "assistant.text_delta", "turn_id": turn, "run_id": "r",
             "payload": {"text": f"part {at} "}} for at in range(4)])
        session_events.append_events(CHAT, [{"type": "turn.completed", "turn_id": turn, "payload": {}}])
        cases.age()
        [head] = session_events.get_events(CHAT, first - 1, limit=1)
        # Merged by a version that did not say where a run starts.
        sql("DELETE FROM session_events WHERE seq >= %s AND seq < %s", (first, first + 3))
        sql("UPDATE session_events SET id = %s, payload = %s WHERE seq = %s",
            (f"{turn}-0", json.dumps({"text": "part 0 part 1 part 2 part 3 "}), first + 3))
        cases.age()
        if packed:
            cases.pack()
            assert not sql("SELECT 1 FROM session_events WHERE seq = %s", (first + 3,))
        with get_db() as conn:
            store.lock(conn.cursor(), CHAT)
            assert session_events.fit_mirrored_delta(conn.cursor(), CHAT, first, head) is None
        [held] = session_events.get_events(CHAT, first - 1, limit=1)
        return held["seq"] - first, held["payload"][session_events.MERGED_FROM_KEY] - first, held["payload"]["text"]

    assert meet(False) == meet(True) == (3, 0, "part 0 part 1 part 2 part 3 ")


def test_redacting_a_packed_note_unpacks_its_block_only(chat):
    cases.pack()
    blocks = len(ranges())
    note = next(e for e in session_events.get_events(CHAT, 0, 1000) if (e["payload"] or {}).get("text") == "post two")
    with get_db() as conn:
        cur = conn.cursor()
        store.lock(cur, CHAT)
        assert session_events.redact_note(cur, CHAT, note["id"], {"post_id": "removed"})
    assert len(ranges()) == blocks - 1
    now = next(e for e in session_events.get_events(CHAT, 0, 1000) if e["id"] == note["id"])
    assert now["payload"]["data"]["post_id"] == "removed" and now["seq"] == note["seq"]
    assert cases.pack()["blocks"] and "post-two" not in json.dumps(cases.READERS["get_events"](), default=str)


def test_a_cleared_packed_chat_starts_a_new_log(chat):
    from app.db import sessions

    cases.pack()
    epoch = session_events.get_reader_epoch(CHAT)
    sessions.clear_session_conversation(CHAT)
    assert cases.counts() == (0, 0) and session_events.get_events(CHAT, 0) == []
    assert session_events.append_events(CHAT, [{"type": "message.user", "payload": {"content": "new"}}]) == (1, 1)
    assert session_events.get_reader_epoch(CHAT) != epoch
    assert len(session_events.get_events(CHAT, 0)) == 1


def test_deleting_a_packed_chat_removes_its_blocks(chat):
    from app.db import sessions

    cases.pack()
    assert sessions.delete_session(CHAT)
    assert sql("SELECT 1 AS x FROM session_event_blocks") == [] and cases.counts() == (0, 0)


def test_the_lock_order_is_documented():
    assert store.BLOCKS in session_locks.__doc__


def test_a_step_that_fails_leaves_the_chat_as_it_was(chat, monkeypatch):
    before, rows = cases.snapshot(), cases.raw_rows()
    held = store._versions_held

    def fails(cur, session_id, seqs, *, take=False):
        if take:
            raise RuntimeError("killed here")
        return held(cur, session_id, seqs)

    with monkeypatch.context() as scoped:
        scoped.setattr(store, "_versions_held", fails)
        cases.pack(failed=1)
    assert cases.raw_rows() == rows and cases.snapshot() == before
    assert cases.pack()["blocks"]


def test_an_event_changed_while_it_is_packed_stays(chat):
    cutoff = "2026-12-01T00:00:00+00:00"
    with get_db() as conn:
        found, _ = store.next_range(conn.cursor(), CHAT, cutoff)
    made = store.make_block(found)
    sql("UPDATE session_events SET command_id = 'other' WHERE session_id = %s AND seq = %s",
        (CHAT, found.rows[2].seq))
    before = cases.raw_rows()
    with pytest.raises(event_blocks.PackMismatch), get_db() as conn:
        store.move_into_block(conn.cursor(), cutoff, found, made)
    assert cases.raw_rows() == before


def test_a_version_changed_while_its_event_is_packed_stays(chat):
    cutoff = "2026-12-01T00:00:00+00:00"
    sql("INSERT INTO sync_records (collection, record_id, clock, origin_device_id, content_hash, deleted, order_seq) "
        "SELECT 'session_events', session_id || '|' || seq, seq, 'd', 'h', FALSE, seq FROM session_events")
    with get_db() as conn:
        found, _ = store.next_range(conn.cursor(), CHAT, cutoff)
    made = store.make_block(found)
    changed = f"{CHAT}|{found.rows[2].seq}"
    sql("UPDATE sync_records SET clock = 5000 WHERE record_id = %s", (changed,))
    before = cases.raw_rows()
    with pytest.raises(event_blocks.PackMismatch, match="versions changed"), get_db() as conn:
        store.move_into_block(conn.cursor(), cutoff, found, made)
    assert cases.raw_rows() == before
    assert sql("SELECT clock FROM sync_records WHERE record_id = %s", (changed,)) == [{"clock": 5000}]
