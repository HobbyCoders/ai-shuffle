"""Which turn writes wait for the disk (``base.skip_flush_wait``).

A trigger on each log records the ``synchronous_commit`` its own transaction runs
under, so these read what PostgreSQL was really told by the producing write paths.
"""
import asyncio
from dataclasses import replace
from uuid import uuid4

import pytest

from app.db import base, runs, session_events
from tests.db.postgres_harness import pg_schema, requires_real_pg  # noqa: F401  (pg_schema: autouse fixture)

pytestmark = requires_real_pg


@pytest.fixture(autouse=True)
def seen(pg_schema):  # noqa: F811
    tables = ("session_events", "fluid_session_events", "runs")
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("CREATE TABLE commit_modes(source TEXT, mode TEXT)")
        cur.execute("""CREATE FUNCTION note_commit_mode() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN INSERT INTO commit_modes VALUES (TG_TABLE_NAME, current_setting('synchronous_commit'));
            RETURN NULL; END $$""")
        for table in tables:
            cur.execute(f"CREATE TRIGGER note_mode AFTER INSERT OR UPDATE ON {table} "
                        "FOR EACH STATEMENT EXECUTE FUNCTION note_commit_mode()")

    def modes(source):
        with base.get_db() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM commit_modes WHERE source = %s RETURNING mode", (source,))
            return {row["mode"] for row in cur.fetchall()}

    yield modes
    with base.get_db() as conn:
        for table in tables:
            conn.cursor().execute(f"DROP TRIGGER note_mode ON {table}")
        conn.cursor().execute("DROP FUNCTION note_commit_mode; DROP TABLE commit_modes")


@pytest.fixture
def session():
    sid = uuid4().hex
    with base.get_db() as conn:
        conn.cursor().execute("INSERT INTO sessions(id) VALUES (%s)", (sid,))
    return sid


def test_streaming_progress_does_not_wait_and_leaves_no_trace_on_the_connection(session, seen):
    session_events.append_events(session, [
        {"type": "assistant.text_delta", "payload": {"text": "a"}},
        {"type": "tool.input_delta", "payload": {"id": "t"}},
    ])
    assert seen("session_events") == {"off"}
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
def test_one_event_that_matters_makes_the_whole_batch_wait(session, seen, kind):
    session_events.append_events(session, [
        {"type": "assistant.text_delta", "payload": {"text": "a"}},
        {"type": kind, "payload": {}},
    ])
    assert seen("session_events") == {"on"}


def test_a_heartbeat_does_not_wait_but_a_claim_does(session, seen):
    run = runs.claim_run(session, "me", 60)
    assert seen("runs") == {"on"}
    assert runs.renew_run(run["id"], "me", run["fence_token"], 60)
    assert seen("runs") == {"off"}


def test_engine_log_waits_only_for_events_outside_a_model_call(seen):
    from app.core.provider.fluid_pg_store import PgFluidStore
    from fluid.events.model import TextDelta, ToolResult, ToolUse, TurnComplete, TurnStarted, Usage

    async def run():
        store = PgFluidStore()
        sid = (await store.create_session()).session_id
        await store.append_event(sid, TurnStarted(session_id=sid, seq=1, model="m", provider="p"))
        started = seen("fluid_session_events")
        for seq in range(2, 2 + store.STREAM_BATCH_LIMIT):
            await store.append_stream_event(sid, TextDelta(session_id=sid, seq=seq, index=0, text="x"))
        streamed = seen("fluid_session_events")
        # A buffered delta is committed with the ending, under the ending's rule.
        last = 2 + store.STREAM_BATCH_LIMIT
        await store.append_stream_event(sid, TextDelta(session_id=sid, seq=last, index=0, text="x"))
        await store.append_event(sid, TurnComplete(
                session_id=sid, seq=last + 1, stop_reason="end_turn", num_model_calls=1))
        ended = seen("fluid_session_events")
        for seq, event in enumerate((
                ToolUse(session_id=sid, seq=0, tool_use_id="t", name="Bash", input={}),
                ToolResult(session_id=sid, seq=0, tool_use_id="t", name="Bash", output=""),
                Usage(session_id=sid, seq=0)), last + 2):
            await store.append_event(sid, replace(event, seq=seq))
            assert seen("fluid_session_events") == {"on"}, type(event).__name__
        last += 3
        stored = [event.seq async for event in store.iter_events(sid, 0)]
        return started, streamed, ended, stored == list(range(1, last + 2))

    assert asyncio.run(run()) == ({"on"}, {"off"}, {"on"}, True)
