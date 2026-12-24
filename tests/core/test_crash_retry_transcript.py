"""A turn whose process died while the reply streamed, then ran again.

The dead run is written by the real recorder, the lease is reaped and the real
runtime starts the same turn again, so both halves come from the code that
writes them in production.
"""
from unittest.mock import AsyncMock, patch

import pytest

from app.core import (
    composer_suggestions,
    provider_agent,
    session_orchestration,
    session_runtime,
    turn_outcome,
    voice_progress,
    voice_stream,
)
from app.core.provider.fluid_pg_store import _fold_events
from app.core.turn_recorder import TurnRecorder
from app.db import runs as runs_db
from app.db import session_events
from app.db import turns as turns_db
from tests.core.helpers import make_pump
from tests.core.test_session_runtime import _clean_module_state, _runtime_env  # noqa: F401 — fixture
from tests.shared_fixtures import seed_session

SID = "crash-retry"
PROMPT = "tell me"


async def _dead_run(turn: dict, *, record_user: bool = True) -> None:
    run = runs_db.claim_run(SID, "dead-runner", 60)
    assert run is not None
    assert turns_db.start_turn(turn["id"], run["id"], "dead-runner") is not None
    recorder = TurnRecorder(SID, None, run["id"], run["fence_token"], "dead-runner")
    recorder.turn_id = turn["id"]
    await recorder.start(PROMPT, source="user", record_user=record_user)
    session_events.append_events(SID, [
        {"type": "assistant.text_delta", "turn_id": turn["id"], "payload": {"text": "The ans"}},
    ])
    assert runs_db.release_run(run["id"], run["fence_token"])
    assert [row["id"] for row in turns_db.reap_expired()] == [turn["id"]]


async def _run_again(turn: dict) -> None:
    real = TurnRecorder.create_for_run
    pump = make_pump([
        {"type": "stream_delta", "delta_type": "text", "content": "The answer."},
        {"type": "done", "metadata": {}},
    ])
    with _runtime_env(pump=pump), patch.object(session_runtime.TurnRecorder, "create_for_run", new=real), patch(
        "app.core.history_backfill.ensure_backfilled", new=AsyncMock()
    ):
        assert await session_runtime.SessionRuntime(turns_db.get_turn(turn["id"])).execute() == "completed"


def _events(kind: str) -> list[dict]:
    return [event for event in session_events.get_events(SID) if event["event_type"] == kind]


@pytest.fixture
def turn(mock_db) -> dict:
    seed_session(SID)
    return turns_db.enqueue_turn(SID, "user", prompt=PROMPT)


async def test_the_retry_records_no_second_message_and_marks_itself(turn: dict) -> None:
    await _dead_run(turn)
    await _run_again(turn)
    assert [event["payload"]["content"] for event in _events("message.user")] == [PROMPT]
    starts = _events("turn.started")
    assert [event["turn_id"] for event in starts] == [turn["id"], turn["id"]]
    assert [event["payload"].get("retried") for event in starts] == [None, True]


async def test_a_run_that_died_before_recording_its_message_still_shows_it(turn: dict) -> None:
    await _dead_run(turn, record_user=False)
    # A message steered into the dead run, and one Stop kept as "Not sent", carry
    # this turn's id but are not its prompt.
    session_events.append_events(SID, [
        {"type": "message.user", "turn_id": turn["id"],
         "payload": {"content": "steer", "queued_turn_id": "other"}},
    ])
    await _run_again(turn)
    assert [event["payload"]["content"] for event in _events("message.user")] == ["steer", PROMPT]
    assert "retried" not in _events("turn.started")[-1]["payload"]


async def test_no_reader_joins_the_interrupted_text_to_the_retried_reply(turn: dict) -> None:
    await _dead_run(turn)
    await _run_again(turn)
    last = session_events.get_events(SID)[-1]["seq"]
    tid = turn["id"]
    assert turn_outcome.extract_final_assistant_text(SID, tid) == "The answer."
    assert provider_agent.final_assistant_text(SID) == "The answer."
    assert composer_suggestions._final_answer(SID, tid) == "The answer."
    assert voice_stream._turn_reply(SID, tid) == "The answer."
    assert voice_progress.streamed_text(SID, tid, last) == "The answer."
    assert session_orchestration._turn_report(SID, tid, "completed", tid)[1] == "The answer."
    folded = _fold_events(session_events.get_events(SID))
    assert [(message.role, message.text) for message in folded] == [
        ("user", PROMPT), ("assistant", "The ans"), ("assistant", "The answer."),
    ]
