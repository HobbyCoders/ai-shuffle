"""A turn whose process died while the reply streamed, then ran again.

The dead run is written by the real recorder, the lease is reaped and the real
runtime starts the same turn again, so both halves come from the code that
writes them in production.
"""
import json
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
from app.db.database import get_db
from app.db.session_questions import surviving_events
from tests.core.helpers import make_pump
from tests.core.test_session_runtime import _clean_module_state, _runtime_env  # noqa: F401 — fixture
from tests.shared_fixtures import seed_session

SID = "crash-retry"
PROMPT = "tell me"


async def _dead_run(turn: dict, *, record_user: bool = True, wrote: tuple = (("assistant.text_delta", {"text": "The ans"}),)) -> None:
    run = runs_db.claim_run(SID, "dead-runner", 60)
    assert run is not None
    assert turns_db.start_turn(turn["id"], run["id"], "dead-runner") is not None
    recorder = TurnRecorder(SID, None, run["id"], run["fence_token"], "dead-runner")
    recorder.turn_id = turn["id"]
    await recorder.start(PROMPT, source="user", record_user=record_user)
    _write(turn, *wrote)
    assert runs_db.release_run(run["id"], run["fence_token"])
    assert [row["id"] for row in turns_db.reap_expired()] == [turn["id"]]


def _write(turn: dict, *events: tuple) -> None:
    session_events.append_events(SID, [
        {"type": kind, "turn_id": turn["id"], "payload": payload} for kind, payload in events
    ])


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


def _retry_notes() -> list[dict]:
    return [event for event in _events("system.note") if event["payload"].get("subtype") == "provider_retry"]


async def test_the_retry_takes_the_dead_reply_back_and_records_no_second_message(turn: dict) -> None:
    await _dead_run(turn)
    await _run_again(turn)
    assert [event["payload"]["content"] for event in _events("message.user")] == [PROMPT]
    first, second = _events("turn.started")
    assert first["turn_id"] == second["turn_id"] == turn["id"]
    # The note every client folds a dropped connection by, right before the retry.
    note, = _retry_notes()
    assert note["payload"]["data"]["cause"] == "connection_dropped"
    assert note["seq"] == second["seq"] - 1


async def test_a_call_the_dead_run_left_open_is_closed_and_one_that_returned_is_not(turn: dict) -> None:
    await _dead_run(turn, wrote=(
        ("tool.use", {"tool_use_id": "done", "name": "Read", "input": {}}),
        ("tool.result", {"tool_use_id": "done", "content_preview": "ok"}),
        ("tool.use", {"tool_use_id": "open", "name": "Bash", "input": {}}),
        ("tool.use", {"tool_use_id": "worker", "name": "Task", "input": {}}),
        ("subagent.started", {"task_id": "worker"}),
    ))
    await _run_again(turn)
    results = [(e["payload"]["tool_use_id"], bool(e["payload"].get("is_error"))) for e in _events("tool.result")]
    assert results == [("done", False), ("open", True)]
    assert _events("tool.result")[-1]["seq"] < _retry_notes()[0]["seq"]


async def test_a_call_a_safety_check_took_back_is_not_closed_and_the_cut_text_still_goes(turn: dict) -> None:
    await _dead_run(turn, wrote=(
        ("tool.use", {"tool_use_id": "declined", "name": "Bash", "input": {}}),
        ("system.note", {"subtype": "attempt_discarded", "data": {"reason": "guardrail"}}),
        ("assistant.text_delta", {"text": "The ans"}),
    ))
    await _run_again(turn)
    assert _events("tool.result") == []
    assert len(_retry_notes()) == 1
    # Read back from the log: the partial answer goes with the note. The page's
    # own replay of these rows is in reducer.test.ts.
    kept = surviving_events(session_events.get_events(SID))
    assert [e["payload"]["text"] for e in kept if e["event_type"] == "assistant.text_delta"] == ["The answer."]


async def test_a_run_that_died_before_recording_its_message_still_shows_it(turn: dict) -> None:
    # Messages steered into the dead run carry this turn's id but are not its
    # prompt. An owner's steer has no queue id, only the checkpoint mark.
    await _dead_run(turn, record_user=False, wrote=(
        ("message.user", {"content": "agent steer", "queued_turn_id": "other", "checkpoint_backed": False}),
        ("message.user", {"content": "owner steer", "checkpoint_backed": False}),
    ))
    await _run_again(turn)
    assert [event["payload"]["content"] for event in _events("message.user")] == ["agent steer", "owner steer", PROMPT]
    assert len(_retry_notes()) == 1


async def test_a_turn_whose_message_someone_else_recorded_is_still_a_retry(mock_db) -> None:
    seed_session(SID)
    turn = turns_db.enqueue_turn(SID, "user", prompt=PROMPT, payload={"user_message_already_recorded": True})
    await _dead_run(turn, record_user=False)
    await _run_again(turn)
    assert _events("message.user") == []
    assert len(_retry_notes()) == 1
    assert voice_stream._turn_reply(SID, turn["id"]) == "The answer."


async def test_a_crash_while_answering_a_wake_leaves_the_earlier_reply_alone(turn: dict) -> None:
    await _dead_run(turn, wrote=(
        ("assistant.text_delta", {"text": "Report."}), ("turn.completed", {}), ("turn.parked", {}),
        ("turn.started", {"continued": True}), ("assistant.text_delta", {"text": "Wak"}),
    ))
    await _run_again(turn)
    assert len(_retry_notes()) == 1
    kept = "".join(e["payload"].get("text", "") for e in surviving_events(session_events.get_events(SID)))
    assert kept == "Report.The answer."


@pytest.mark.parametrize("ran_before", [False, True], ids=["first_run_of_the_wake", "the_wake_crashed"])
async def test_a_wake_after_a_park_the_log_missed_is_no_retry(turn: dict, ran_before: bool) -> None:
    """``turn.parked`` is best effort: only the wake's own input tells the two apart."""
    wake = (("turn.started", {"continued": True}), ("message.user", {"content": "wake", "accepted_input_id": "w1"}),
            ("assistant.text_delta", {"text": "Wak"}))
    await _dead_run(turn, wrote=(("assistant.text_delta", {"text": "Report."}), *(wake if ran_before else ())))
    with get_db() as conn:
        conn.cursor().execute("UPDATE turns SET payload=%s WHERE id=%s", (
            json.dumps({**turn["payload"], "continued_turn": True, "accepted_input_id": "w1"}), turn["id"]))
        conn.commit()
    await _run_again(turn)
    assert len(_retry_notes()) == ran_before
    kept = "".join(e["payload"].get("text", "") for e in surviving_events(session_events.get_events(SID)))
    assert kept == "Report.The answer."


@pytest.mark.parametrize("extra", [{"voice_delegation": True}, {"requeued_from_turn_id": "swallowed"}], ids=["voice", "requeued_steer"])
async def test_a_recorded_message_that_resumes_a_turn_whose_park_is_missing_is_no_retry(turn: dict, extra: dict) -> None:
    run = runs_db.claim_run(SID, "first-runner", 60)
    assert run is not None
    turns_db.start_turn(turn["id"], run["id"], "first-runner")
    _write(turn, ("turn.started", {}), ("message.user", {"content": PROMPT}), ("assistant.text_delta", {"text": "Report."}))
    turns_db.park_turn(turn["id"], ["monitor"])  # The row parks; its event never reached the log.
    assert runs_db.release_run(run["id"], run["fence_token"])
    await _run_again(turns_db.enqueue_turn(
        SID, "user", prompt="next", payload={"user_message_already_recorded": True, **extra}))
    resumed = _events("turn.started")[-1]
    assert (resumed["turn_id"], resumed["payload"]["continued"]) == (turn["id"], True)
    assert _retry_notes() == []
    kept = "".join(e["payload"].get("text", "") for e in surviving_events(session_events.get_events(SID)))
    assert kept == "Report.The answer."


@pytest.mark.parametrize("ended", ["turn.completed", "turn.parked", "turn.aborted"])
async def test_a_run_that_ended_is_not_taken_back(turn: dict, ended: str) -> None:
    await _dead_run(turn, wrote=(("assistant.text_delta", {"text": "Said."}), (ended, {})))
    await _run_again(turn)
    assert _retry_notes() == []


async def test_no_reader_joins_the_interrupted_text_to_the_retried_reply(turn: dict) -> None:
    await _dead_run(turn)
    await _run_again(turn)
    last = session_events.get_events(SID)[-1]["seq"]
    tid = turn["id"]
    assert turn_outcome.extract_final_assistant_text(SID, tid) == "The answer."
    assert provider_agent.final_assistant_text(SID) == "The answer."
    assert session_orchestration._turn_report(SID, tid, "completed", tid)[1] == "The answer."
    assert composer_suggestions._final_answer(SID, tid) == "The answer."
    assert voice_stream._turn_reply(SID, tid) == "The answer."
    assert voice_progress.streamed_text(SID, tid, last) == "The answer."
    folded = _fold_events(session_events.get_events(SID))
    assert [(message.role, message.text) for message in folded] == [
        ("user", PROMPT), ("assistant", "The ans"), ("assistant", "The answer."),
    ]


def test_surviving_events_drops_only_what_the_attempt_wrote() -> None:
    def text(words: str, turn_id: str = "t") -> dict:
        return {"event_type": "assistant.text_delta", "turn_id": turn_id, "payload": {"text": words}}

    def note(**payload: object) -> dict:
        return {"event_type": "system.note", "turn_id": "t", "payload": payload}

    result = {"event_type": "tool.result", "turn_id": "t", "payload": {}}
    steer = {"event_type": "message.user", "turn_id": "t", "payload": {"content": "more"}}
    unsent = {"event_type": "message.user", "turn_id": "t", "payload": {"content": "no", "not_sent": True}}
    dropped = note(subtype="provider_retry", data={"cause": "connection_dropped"})

    def words(*events: dict) -> str:
        return "".join(e["payload"].get("text", "") for e in surviving_events(events))

    assert words(text("a"), result, text("b"), dropped, text("c")) == "ac"
    assert words(text("a"), steer, text("b"), note(subtype="attempt_discarded"), text("c")) == "ac"
    assert words(text("a"), unsent, text("b"), dropped, text("c")) == "c"
    assert words(text("a"), text("v", "voice-1"), dropped, text("c")) == "vc"
    # After the app stopped the whole run is made again, not only its last attempt.
    started = {"event_type": "turn.started", "turn_id": "t", "payload": {}}
    stopped = note(subtype="provider_retry", data={"cause": "connection_dropped", "app_stopped": True})
    assert words(text("z"), started, text("a"), result, text("b"), stopped, started, text("c")) == "zc"
    # A refused request that streamed nothing takes nothing back.
    assert words(text("a"), note(subtype="provider_retry", data={"cause": "rate_limited"}), text("c")) == "ac"
