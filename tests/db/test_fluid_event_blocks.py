"""Packed chat events read the same as rows, on the SQLite shim.

The packer's own guarantees (races, kills, rollback) need PostgreSQL and are in
``test_fluid_event_blocks_postgres.py``.
"""
import json
import time

import pytest

from app.db import event_blocks, fluid_event_store as store, fluid_events
from app.db.base import get_db
from app.db.event_blocks import DamagedBlockError, Row
from tests.db import fluid_event_cases as cases
from tests.db.fluid_event_cases import SDK, READERS

OLD = [*cases.turn(1, "one"), *cases.turn(15, "two", provider="acp")]
NEW = cases.turn(40, "three")


@pytest.fixture
def chat(monkeypatch):
    cases.small_blocks(monkeypatch)
    with get_db() as conn:
        cases.add_chat(conn.cursor())
    cases.close_gate()
    yield
    cases.close_gate()


def _forget() -> None:
    with get_db() as conn:
        store.delete(conn.cursor(), [SDK])


# ─── Readers ─────────────────────────────────────────────────────────────────

def test_every_reader_answers_the_same_for_rows_blocks_and_both(chat):
    cases.write(OLD)
    fluid_events.maintain_fluid_event_log(7)  # Today's pruning; the gate is closed.
    rows, packed = cases.counts()
    assert rows and not packed
    unpacked = cases.answers()
    # The comparison below proves nothing about a reader that found nothing.
    assert [name for name, answer in unpacked.items() if not answer] == ["store.read no class"]

    totals = cases.pack()
    assert cases.counts() == (0, rows)
    assert totals["blocks"] > 1 and totals["rows"] == rows and not totals["failed"]
    cases.assert_same(cases.answers(), unpacked)

    cases.write(NEW)
    assert cases.counts() == (len(NEW), rows)
    both = cases.answers()

    _forget()
    cases.write(OLD)
    cases.close_gate()
    fluid_events.maintain_fluid_event_log(7)
    cases.write(NEW)
    assert cases.counts() == (rows + len(NEW), 0)
    cases.assert_same(both, cases.answers())


def test_stored_text_comes_back_exactly(chat):
    cases.write(OLD)
    cases.close_gate()
    fluid_events.maintain_fluid_event_log(7)

    def texts():
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute(f"SELECT seq, event ->> '_cls' AS cls, CAST(event AS TEXT) AS text FROM {store.ROWS} "
                        "WHERE session_id = %s ORDER BY seq", (SDK,))
            return [tuple(row.values()) for row in map(dict, cur.fetchall())]

    before = texts()
    cases.pack()
    assert texts() == []
    with get_db() as conn:
        cur = conn.cursor()
        for key in store.block_keys(cur):
            store.unpack(cur, *key)
    assert texts() == before


def test_a_replayed_or_late_event_never_lands_beside_its_packed_copy(chat):
    cases.write(OLD)
    cases.pack()
    before = cases.answers()
    cases.write(OLD[-3:])  # The engine replays a tail after a reconnect.
    assert cases.counts()[0] == 0
    cases.assert_same(cases.answers(), before)

    late = cases.turn(1, "late")[0]
    object.__setattr__(late, "seq", 6)  # A number no stored event has, inside a block's range.
    cases.write([late])
    seqs = [row["seq"] for row in READERS["store.read"]()]
    assert 6 in seqs and seqs == sorted(set(seqs))
    assert [row["seq"] for row in cases._pages(3, 10 ** 9)] == seqs


# ─── Which chats are packed, and when ────────────────────────────────────────

def test_only_an_idle_chat_is_packed(chat):
    cases.write(OLD)
    with get_db() as conn:
        cur = conn.cursor()
        cases.add_chat(cur, chat="chat-busy", sdk="ses_busy", idle_days=1)
    cases.write(cases.turn(1, "busy", sdk="ses_busy"), "ses_busy")
    cases.pack()
    assert cases.counts("ses_busy")[1] == 0 and cases.counts()[1]


@pytest.mark.parametrize("statement", [
    "INSERT INTO runs (id, session_id, runner_id, fence_token, state, lease_expires_at) "
    "VALUES ('run-1', 'chat-packed', 'r', 1, 'active', '2099-01-01')",
    "INSERT INTO turns (id, session_id, source, prompt, position, state, created_at) "
    "VALUES ('turn-1', 'chat-packed', 'user', 'go', 1, 'queued', '2026-01-01')",
])
def test_a_chat_with_a_run_or_a_waiting_turn_is_not_packed(chat, statement):
    cases.write(OLD)
    with get_db() as conn:
        conn.cursor().execute(statement)
    assert cases.pack()["blocks"] == 0


def test_a_log_without_a_chat_is_dated_by_its_newest_event(chat):
    old, fresh, undated = "ses_orphan_old", "ses_orphan_new", "ses_orphan_undated"
    cases.write(cases.turn(1, "a", sdk=old), old)
    made = cases.turn(1, "b", sdk=fresh)
    object.__setattr__(made[-1], "ts", time.time())
    cases.write(made, fresh)
    made = cases.turn(1, "c", sdk=undated)
    for event in made:
        object.__setattr__(event, "ts", 0.0)
    cases.write(made, undated)

    # Today's delta pruning reaches it too: one TextDelta.
    assert fluid_events.prune_fluid_delta_events(7) == 1
    assert cases.counts(old) == (12, 0)
    cases.pack()
    assert cases.counts(old) == (0, 12)
    assert cases.counts(fresh) == cases.counts(undated) == (13, 0)


def test_a_move_in_progress_is_not_taken_for_a_log_without_a_chat(chat):
    sdk = "ses_arriving"
    cases.write(cases.turn(1, "a", sdk=sdk), sdk)
    with get_db() as conn:
        conn.cursor().execute(
            "INSERT INTO handoff_history_chunks (token, session_id, sdk_session_id, table_name, batch_no, rows) "
            "VALUES ('t', 'chat-packed', %s, '', 0, '[]')", (sdk,))
    cases.pack()
    assert cases.counts(sdk) == (13, 0)


def test_a_small_remainder_stays_as_rows(chat, monkeypatch):
    monkeypatch.setattr(event_blocks, "MIN_BLOCK_BYTES", 10 ** 6)
    cases.write(OLD)
    assert cases.pack()["blocks"] == 0
    assert cases.counts()[1] == 0


def _sized(*sizes: int) -> None:
    with get_db() as conn:
        store.append(conn.cursor(), SDK, [(seq, {"_cls": "ToolResult", "output": "x" * size})
                                          for seq, size in enumerate(sizes, start=1)])


@pytest.mark.parametrize("sizes, first", [
    ([1500] * 400, 3),  # As many as fill the block, not as many as a query asks for.
    ([10] * 400, 90),
    ([50_000] * 30, 1),
    ([10, 50_000, 10], 2),  # A short start before a very long row is not a remainder.
])
def test_a_step_reads_one_block_of_rows_and_at_most_one_row_more(chat, sizes, first):
    _sized(*sizes)
    cases.open_gate()
    with get_db() as conn:
        [idle] = [i for i in fluid_events._idle_sessions(store_cutoff(), cursor=conn.cursor(), stop=None)]
        rows = store.next_rows(conn.cursor(), idle)
    assert [row.seq for row in rows] == list(range(1, first + 1))
    assert sum(len(row.text) for row in rows[:-1]) < event_blocks.BLOCK_BYTES
    assert cases.pack()["rows"] == len(sizes)


def store_cutoff():
    from datetime import datetime, timedelta, timezone
    return datetime.now(timezone.utc) - timedelta(days=7)


# ─── The 24-hour gate ────────────────────────────────────────────────────────

class Worker:
    """One process with the timer that records its running time."""

    def __init__(self, monkeypatch, clock):
        self.clock, self.gate = clock, event_blocks.PackingGate(store.gate.key)
        monkeypatch.setattr(store, "gate", self.gate)

    def run(self, hours: float) -> None:
        for _ in range(round(hours * 60)):
            self.clock[0] += 60
            fluid_events.record_running_time()


@pytest.fixture
def clock(chat, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(event_blocks.time, "monotonic", lambda: now[0])
    return now


def test_packing_waits_for_24_healthy_hours(clock, monkeypatch):
    cases.write(OLD)
    worker = Worker(monkeypatch, clock)
    worker.run(20)
    assert "packed" not in fluid_events.maintain_fluid_event_log(7)
    assert fluid_events.packing_status() == "waiting (19.8 of 24 healthy hours)"
    worker.run(4.5)
    assert fluid_events.packing_status() == "on"
    assert fluid_events.maintain_fluid_event_log(7)["packed"]["rows"] and cases.counts()[1]


def test_a_worker_that_runs_three_hours_a_day_gets_there(clock, monkeypatch):
    for day in range(1, 10):
        Worker(monkeypatch, clock).run(3)
        clock[0] += 21 * 3600  # Off, or running a version from before blocks.
        assert (fluid_events.packing_status() == "on") == (day == 9), fluid_events.packing_status()


def test_a_crash_loop_earns_nothing(clock, monkeypatch):
    for _ in range(1000):
        Worker(monkeypatch, clock).run(5 / 60)
    assert fluid_events.packing_status() == "waiting (0.0 of 24 healthy hours)"


def _healthy_seconds():
    with get_db() as conn:
        return store.gate._read(conn.cursor())["healthy_seconds"]


@pytest.mark.parametrize("asleep", [20 * 60, 1000 * 3600])
def test_a_sleep_earns_nothing(clock, monkeypatch, asleep):
    """time.monotonic() goes on while a Windows machine sleeps."""
    worker = Worker(monkeypatch, clock)
    worker.run(1)
    before = _healthy_seconds()
    clock[0] += asleep
    worker.run(1 / 60)
    assert _healthy_seconds() == before
    worker.run(1)  # And the time after it counts again.
    assert _healthy_seconds() == before + 3600


def test_a_long_sleep_too_short_to_notice_does_not_open_the_gate(clock, monkeypatch):
    worker = Worker(monkeypatch, clock)
    worker.run(23.5 + 1 / 60)  # The first minute only starts the count.
    assert _healthy_seconds() == 23.5 * 3600
    clock[0] += event_blocks.PackingGate.MAX_GAP_SECONDS - 60
    worker.run(1 / 60)
    assert _healthy_seconds() == 23.5 * 3600 + 20 * 60
    assert fluid_events.packing_status() == "waiting (23.8 of 24 healthy hours)"


def test_allowing_packing_again_counts_from_that_moment(clock, monkeypatch):
    worker = Worker(monkeypatch, clock)
    worker.run(30)
    assert fluid_events.packing_status() == "on"
    other_process = event_blocks.PackingGate(store.gate.key)
    with get_db() as conn:
        other_process.turn_off(conn.cursor())
    worker.run(30)
    assert fluid_events.packing_status() == "off"
    clock[0] += 9 * 60  # Nine minutes since the worker last recorded its time.
    with get_db() as conn:
        other_process.turn_on(conn.cursor())
    worker.run(3 / 60)
    assert fluid_events.packing_status() == "waiting (0.0 of 24 healthy hours)"
    worker.run(23.7)
    assert fluid_events.packing_status().startswith("waiting (23.")
    worker.run(0.5)
    assert fluid_events.packing_status() == "on"


def test_running_time_is_written_every_ten_minutes_not_every_minute(clock, monkeypatch):
    worker, writes = Worker(monkeypatch, clock), []
    real = worker.gate._write
    monkeypatch.setattr(worker.gate, "_write", lambda *args: (writes.append(1), real(*args)))
    worker.run(2)
    assert len(writes) == 12


def test_the_timer_runs_in_the_app():
    """The gate opens only if something in the running app records the time."""
    import inspect

    from app.core import startup
    assert "run_maintenance(record_running_time)" in inspect.getsource(startup)


def test_the_gate_is_local_to_this_worker():
    from app.network import policy

    assert not policy.is_shared_setting_key(store.gate.key)


# ─── Damage ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("change", [
    "UPDATE {t} SET data = substr(data, 1, 40)",
    "UPDATE {t} SET checksum = 'x'",
    "UPDATE {t} SET row_count = row_count + 1",
    "UPDATE {t} SET last_seq = last_seq + 1",
    "UPDATE {t} SET codec = 'zstd'",
    "UPDATE {t} SET classes = classes || 'NeverStored|'",
])
def test_a_damaged_block_is_an_error_for_every_reader_never_a_shorter_history(chat, change):
    cases.write(OLD)
    cases.pack()
    READERS["store.read"]()  # The decoded blocks are cached; damage must show all the same.
    with get_db() as conn:
        conn.cursor().execute(change.format(t=store.BLOCKS))
    # These answer from the blocks' own columns and open none.
    unopened = {"store.last_seq", "store.has", "engine last seq", "has event of class", "pending last seq",
                "store.read no class"}
    for name in READERS.keys() - unopened:
        with pytest.raises(DamagedBlockError, match=f"chat {SDK}"):
            READERS[name]()


@pytest.mark.parametrize("rows", [
    [Row(5, "A", '{"a": 1}')],
    [Row(1, None, ""), Row(2, "B", "é\n🌱"), Row(900_000_000_000, "A", "x" * 5000)],
])
def test_a_block_round_trips(rows):
    block = event_blocks.encode(rows)
    decoded = event_blocks.decode(
        codec=block.codec, checksum=block.checksum, first_seq=block.first_seq, last_seq=block.last_seq,
        row_count=block.row_count, labels=block.labels, data=memoryview(block.data), where="here")
    assert list(decoded.rows()) == rows
    assert list(decoded.rows(after=rows[0].seq, labels={"A"})) == [r for r in rows[1:] if r.label == "A"]


def test_a_block_refuses_rows_out_of_order():
    with pytest.raises(ValueError):
        event_blocks.encode([Row(2, None, "b"), Row(1, None, "a")])


# ─── Changing a packed chat ──────────────────────────────────────────────────

def test_deleting_a_packed_chat_leaves_nothing(chat):
    from app.core.provider.fluid_transcript import delete_fluid_session_data

    cases.write(OLD)
    cases.pack()
    cases.write(NEW)
    rows, packed = cases.counts()
    assert delete_fluid_session_data(SDK) == rows + packed + 1  # And the fluid_sessions row.
    assert cases.counts() == (0, 0)


def test_a_secret_is_removed_from_rows_and_blocks(chat):
    from app.core.scrub import scrub_url_credentials

    # Stored before the write path scrubbed it. Split so the push scan does not take it for a real one.
    secret = "postgres://user:" + "synthetic-secret@db/x"
    with get_db() as conn:
        cur = conn.cursor()
        store.append(cur, SDK, [(seq, {"_cls": "ToolResult", "seq": seq, "output": secret if seq % 5 == 0 else "ok",
                                       "ts": 1.0}) for seq in range(1, 11)])
    cases.pack()
    with get_db() as conn:
        store.append(conn.cursor(), SDK, [(11, {"_cls": "ToolResult", "seq": 11, "output": secret})])
    before = READERS["store.read"]()
    with get_db() as conn:
        assert store.rewrite(conn.cursor(), SDK, scrub_url_credentials) == 3
    after = READERS["store.read"]()
    assert "synthetic-secret" not in json.dumps(after)
    assert after == scrub_url_credentials(before)
    assert cases.counts() == (1, 10)


def test_maintenance_reports_what_it_packed(chat, monkeypatch, caplog):
    from app.db import database

    cases.write(OLD)
    cases.open_gate()
    with caplog.at_level("INFO"):
        result = database.run_database_maintenance()["packed_fluid_events"]
    assert result["rows"] and result["bytes_before"] and result["bytes_after"]
    assert f"packed {result['rows']} rows of 1 idle sessions" in caplog.text
    cases.close_gate()
    assert database.run_database_maintenance()["packed_fluid_events"].startswith("waiting")
