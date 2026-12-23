"""Which turn writes wait for the disk (``base.get_event_db``, ``base.skip_flush_wait``).

``tests/db/test_crash_marker_postgres.py`` proves what a real crash then keeps.
"""
import asyncio
from dataclasses import replace
from uuid import uuid4

import pytest

from app.db import base, runs, session_events
from app.db.shared_flush import SharedFlush
from tests.db.postgres_harness import pg_schema, requires_real_pg  # noqa: F401  (pg_schema: autouse fixture)

pytestmark = requires_real_pg


@pytest.fixture
def flushed(monkeypatch):
    """Whether anything waited for a flush since the last call. The flush still happens."""
    count = []

    def flush():
        count.append(1)
        return base._flush_log()

    monkeypatch.setattr(base, "_shared_flush", SharedFlush(flush))

    def since():
        waited, count[:] = bool(count), []
        return waited
    return since


@pytest.fixture
def session():
    sid = uuid4().hex
    with base.get_db() as conn:
        conn.cursor().execute("INSERT INTO sessions(id) VALUES (%s)", (sid,))
    return sid


def test_streaming_progress_does_not_wait_and_leaves_no_trace_on_the_connection(session, flushed):
    session_events.append_events(session, [
        {"type": "assistant.text_delta", "payload": {"text": "a"}},
        {"type": "tool.input_delta", "payload": {"id": "t"}},
    ])
    assert not flushed()
    # The pool hands the same connections to everyone else.
    for _ in range(8):
        with base.get_db() as conn:
            cur = conn.cursor()
            cur.execute("SHOW synchronous_commit")
            assert cur.fetchone()["synchronous_commit"] == "on"


@pytest.mark.parametrize("kind", [
    "message.user", "turn.started", "turn.completed", "turn.aborted", "turn.parked",
    "interaction.requested", "system.note", "transcript.rewound",
    # Things that happened outside the database, with no other record of some.
    "tool.use", "tool.result", "turn.usage",
])
def test_one_event_that_matters_makes_the_whole_batch_wait(session, flushed, kind):
    session_events.append_events(session, [
        {"type": "assistant.text_delta", "payload": {"text": "a"}},
        {"type": kind, "payload": {}},
    ])
    assert flushed()


def test_a_flush_covers_every_earlier_commit():
    with base.get_db() as conn:
        base.skip_flush_wait(conn)
        cur = conn.cursor()
        cur.execute("CREATE TABLE flushed_rows AS SELECT 1 AS id")
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT pg_current_wal_insert_lsn() AS written")
        written = cur.fetchone()["written"]
    base._flush_log()
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT pg_current_wal_flush_lsn() >= %s::pg_lsn AS saved", (written,))
        assert cur.fetchone()["saved"]
        cur.execute("DROP TABLE flushed_rows")


def test_no_connection_or_slot_is_held_while_waiting(session, monkeypatch):
    def flush():
        with base._event_pressure_lock:
            assert not base._event_active
        assert all(base._event_write_slots.acquire(blocking=False) for _ in range(4))
        base._event_write_slots.release(4)

    monkeypatch.setattr(base, "_shared_flush", SharedFlush(flush))
    session_events.append_events(session, [{"type": "turn.started", "payload": {}}])


def test_a_heartbeat_does_not_wait_but_a_claim_does(session, monkeypatch):
    relaxed = []
    monkeypatch.setattr(runs, "skip_flush_wait", relaxed.append)
    run = runs.claim_run(session, "me", 60)
    assert not relaxed
    assert runs.renew_run(run["id"], "me", run["fence_token"], 60)
    assert len(relaxed) == 1


def test_engine_log_waits_only_for_events_outside_streamed_output(flushed):
    from app.core.provider.fluid_pg_store import PgFluidStore
    from fluid.events.model import TextDelta, ToolResult, ToolUse, TurnComplete, TurnStarted, Usage

    async def run():
        store = PgFluidStore()
        sid = (await store.create_session()).session_id
        await store.append_event(sid, TurnStarted(session_id=sid, seq=1, model="m", provider="p"))
        assert flushed()
        for seq in range(2, 2 + store.STREAM_BATCH_LIMIT):
            await store.append_stream_event(sid, TextDelta(session_id=sid, seq=seq, index=0, text="x"))
        assert not flushed()
        # A buffered delta is committed with the ending, under the ending's rule.
        last = 2 + store.STREAM_BATCH_LIMIT
        await store.append_stream_event(sid, TextDelta(session_id=sid, seq=last, index=0, text="x"))
        for event in (
                TurnComplete(session_id=sid, seq=0, stop_reason="end_turn", num_model_calls=1),
                ToolUse(session_id=sid, seq=0, tool_use_id="t", name="Bash", input={}),
                ToolResult(session_id=sid, seq=0, tool_use_id="t", name="Bash", output=""),
                Usage(session_id=sid, seq=0)):
            last += 1
            await store.append_event(sid, replace(event, seq=last))
            assert flushed(), type(event).__name__
        assert [event.seq async for event in store.iter_events(sid, 0)] == list(range(1, last + 1))

    asyncio.run(run())


def test_a_full_pool_does_not_hold_up_the_flush():
    held = []
    try:
        while len(held) < base._pg_pool.maxconn - base._pg_pool._reserved:
            held.append(base._pg_pool.getconn())
        base._flush_log()
    finally:
        for conn in held:
            base._pg_pool.putconn(conn)
