"""When a chat's running agents last did something (its running-tasks list)."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.background_activity import describe_running, last_activity
from app.core.task_registry import task_registry
from app.db import database, session_events, sessions, turns
from app.db.background_tasks import upsert_background_task
from app.db.base import get_db

OLD = "2000-01-01T00:00:00+00:00"


@pytest.fixture(autouse=True)
def _registry():
    task_registry.reset_all()
    yield
    task_registry.reset_all()


def _writes(session_id, *stamps):
    for stamp in stamps:
        session_events.append_events(session_id, [
            {"type": "message.assistant", "payload": {"text": "working"}}])
        with get_db() as conn:
            conn.cursor().execute(
                "UPDATE session_events SET created_at=%s WHERE session_id=%s AND seq="
                "(SELECT MAX(seq) FROM session_events WHERE session_id=%s)",
                (stamp, session_id, session_id))


def _chat():
    for session_id in ("chat", "solo", "busy", "done"):
        database.create_session(session_id=session_id, profile_id=None, title=session_id)
    task_registry.start_task("chat", "solo", "agent", "solo")
    task_registry.start_task("chat", "cmd", "shell", "npm test")
    _writes("solo", OLD, "2026-01-02T00:00:00+00:00")
    _writes("busy", "2026-01-03T00:00:00+00:00")
    _writes("done", "2026-01-09T00:00:00+00:00")
    member = {"id": "m", "worker_session_id": "busy", "status": "running"}
    session_events.append_events("chat", [
        {"type": "swarm.updated", "payload": {"swarm": swarm}} for swarm in (
            {"id": "swarm_1", "status": "running", "updated_at": OLD, "tasks": [
                member, {"id": "d", "worker_session_id": "done", "status": "completed"}]},
            {"id": "swarm_over", "status": "completed", "updated_at": OLD, "tasks": [member]},
        )])


def _day(stamp):
    return str(stamp)[:10]


def test_each_running_agent_and_swarm_reports_its_newest_activity(mock_db):
    _chat()

    activity, waiting = last_activity("chat")

    # The finished member's later write is not the running swarm's activity.
    assert {key: _day(value) for key, value in activity.items()} == {
        "solo": "2026-01-02", "busy": "2026-01-03", "swarm_1": "2026-01-03"}
    assert waiting == set()


def _starts_work(session_id, status="running"):
    upsert_background_task({
        "task_id": f"{session_id}-tests", "session_id": session_id, "kind": "shell", "title": "npm test",
        "status": status, "started_at": OLD, "updated_at": OLD})


def test_an_agent_that_waits_for_its_own_work_is_told_from_a_silent_one(mock_db):
    _chat()
    _starts_work("solo")
    assert last_activity("chat")[1] == {"solo"}
    found = describe_running("chat", task_registry.get_active("chat"))
    assert found["solo"]["waiting_for"] == "background work of its own"

    # A swarm waits when all its running members do.
    _starts_work("busy")
    assert last_activity("chat")[1] == {"solo", "busy", "swarm_1"}

    # A turn that runs is not waiting, whatever runs beside it.
    turns.enqueue_turn("busy", "user", prompt="go on")
    # The parked marker without any work left is a lost wake: still a warning.
    _starts_work("solo", "completed")
    sessions.set_session_parked_task_kind("solo", "shell")
    assert last_activity("chat")[1] == set()


def test_the_worker_running_an_agent_says_whether_it_waits(mock_db, monkeypatch):
    import json

    from app.core import background_activity

    _chat()
    monkeypatch.setattr(background_activity, "_remote", {})

    def far_waits():
        answer = json.loads(json.dumps(background_activity.activity_answer(["solo"])))["solo"]
        background_activity.note_remote("far", answer)
        assert "waiting" not in background_activity.agent_activity(["far"])["far"]
        return background_activity.waiting_agents(["far"]) == {"far"}

    assert not far_waits()
    _starts_work("solo")
    assert far_waits()
    # A lost wake there: only the parked marker is left, and it is published.
    _starts_work("solo", "completed")
    sessions.set_session_parked_task_kind("solo", "shell")
    assert not far_waits()
    # An earlier release does not say.
    background_activity.note_remote("far", {"idle_seconds": 9})
    assert background_activity.waiting_agents(["far"]) == set()


def test_a_copied_chat_shows_the_state_the_running_worker_publishes(mock_db, monkeypatch):
    from app.core import background_activity
    from app.db import remote_tasks

    _chat()
    # A copy: the chat and its agents belong to other workers.
    task_registry.reset_all()
    session_events.append_events("chat", [
        {"type": "task.updated", "payload": {"task_id": "solo", "state": "running", "kind": "agent"}}])
    monkeypatch.setattr(background_activity, "_remote", {})
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE sessions SET owner_device_id='dev-c' WHERE id='chat'")
        cursor.execute("UPDATE sessions SET owner_device_id='dev-b' WHERE id IN ('solo', 'busy')")
        cursor.execute(
            "INSERT INTO network_session_runtime (session_id, owner_device_id, state) "
            "VALUES ('solo', 'dev-b', 'parked'), ('busy', 'dev-b', 'working')")

    assert last_activity("chat")[1] == {"solo"}

    # The worker that sent the agent there asks about it. An earlier release
    # answers with a state only, and its parked marker can be a lost wake.
    with get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET owner_device_id=NULL WHERE id='chat'")
    task_registry.start_task("chat", "solo", "agent", "solo")
    remote_tasks.record_dispatch(
        worker_session_id="solo", target_device_id="dev-b", owner_session_id="chat",
        root_session_id="chat", tool_use_id=None, mode="background", label="solo", agent="a")
    background_activity.note_remote("solo", None)
    assert last_activity("chat")[1] == set()

    for says in (True, False):
        background_activity.note_remote("solo", {"idle_seconds": 9, "waiting": says})
        assert last_activity("chat")[1] == ({"solo"} if says else set())


def test_the_endpoint_answers_for_the_chat_and_refuses_strangers(mock_db, monkeypatch):
    from app.api import swarms
    from app.api.auth import require_auth

    _chat()
    app = FastAPI()
    app.include_router(swarms.router, prefix="/api/sessions")
    app.dependency_overrides[require_auth] = lambda: "token"
    client = TestClient(app)

    body = client.get("/api/sessions/chat/background-activity").json()
    assert _day(body["activity"]["swarm_1"]) == "2026-01-03"
    assert body["waiting"] == []

    monkeypatch.setattr(swarms, "get_api_user_from_request", lambda _request: {"id": "someone"})
    assert client.get("/api/sessions/chat/background-activity").status_code == 403


def test_a_mirrored_chats_agents_are_found_without_a_registry(mock_db):
    _chat()
    session_events.append_events("chat", [
        {"type": "task.updated", "payload": {"task_id": task, "state": state, "kind": kind}}
        for task, state, kind in (
            ("solo", "running", "agent"), ("cmd", "running", "shell"), ("done", "completed", "agent"))])
    task_registry.reset_all()

    assert set(last_activity("chat")[0]) == {"solo", "busy", "swarm_1"}


async def test_the_task_list_says_what_each_running_agent_is_doing(mock_db, monkeypatch):
    """The chat's model reads this; the swarm shows its members."""
    import json

    from app.core import background_activity
    from app.mcp.builtin_tools import _running_activity

    _chat()
    task_registry.start_task("chat", "swarm_1", "agent", "batch")
    session_events.append_events("solo", [
        {"type": "tool.use", "payload": {"tool_use_id": "t", "name": "Bash", "input": {
            "command": "npm test", "description": "Run the tests"}}},
        {"type": "message.assistant", "payload": {"kind": "thinking", "content": "hmm"}}])
    monkeypatch.setattr(background_activity, "_remote", {})
    # The worker running "far" is asked every minute; its clock is its own.
    answer = json.loads(json.dumps(background_activity.activity_answer(["solo", "unknown"])))
    assert set(answer) == {"solo"}
    background_activity.note_remote("far", answer["solo"])
    background_activity.note_remote("odd", {"idle_seconds": "soon"})
    task_registry.start_task("chat", "far", "agent", "far")

    found = await _running_activity("chat", task_registry.get_active("chat"))

    assert found["solo"]["doing"] == found["far"]["doing"] == "Bash: Run the tests"
    assert "cmd" not in found
    member, done = found["swarm_1"]["members"]
    assert (member["id"], _day(member["last_active"])) == ("m", "2026-01-03")
    assert done == {"id": "d", "status": "completed"}
    assert "far" in last_activity("chat")[0]

    background_activity.forget_remote([])
    assert background_activity._remote == {}


@pytest.mark.parametrize("unseen", ["elsewhere", None])
def test_a_swarm_with_a_member_it_cannot_see_reports_nothing(mock_db, unseen):
    """Its own old publication would read as silence while that member works."""
    _chat()
    session_events.append_events("chat", [{"type": "swarm.updated", "payload": {"swarm": {
        "id": "swarm_1", "status": "running", "updated_at": OLD, "tasks": [
            {"id": "m", "worker_session_id": "busy", "status": "running"},
            {"id": "far", "worker_session_id": unseen, "status": "running"}]}}}])

    assert "swarm_1" not in last_activity("chat")[0]


def test_a_live_turns_text_is_the_latest_step(mock_db):
    """It is recorded only as deltas; reasoning after it is not shown."""
    from app.core.background_activity import agent_activity

    _chat()
    session_events.append_events("solo", [
        {"type": "tool.use", "payload": {"tool_use_id": "t", "name": "Bash", "input": {"command": "npm test"}}},
        {"type": "assistant.text_delta", "payload": {"text": "Tests pass. "}},
        {"type": "assistant.text_delta", "payload": {"text": "Waiting for CI."}},
        {"type": "assistant.thinking_delta", "payload": {"text": "hmm"}}])
    assert agent_activity(["solo"])["solo"]["doing"] == "Tests pass. Waiting for CI."

    session_events.append_events("solo", [
        {"type": "assistant.text_delta", "payload": {"text": "x" * 500 + " Now the docs."}}])
    doing = agent_activity(["solo"])["solo"]["doing"]
    assert len(doing) == 160 and doing.startswith("…") and doing.endswith("Now the docs.")

    session_events.append_events("solo", [
        {"type": "message.user", "payload": {"content": "Again."}},
        {"type": "assistant.text_delta", "payload": {"text": "Second answer."}}])
    assert agent_activity(["solo"])["solo"]["doing"] == "Second answer."


def test_the_newer_of_the_copied_transcript_and_the_answer_counts(mock_db, monkeypatch):
    from app.core import background_activity

    _chat()  # "solo" wrote on 2026-01-02 as far as this worker knows
    for answered, expected in (("2026-02-01", "2026-02-01"), ("2026-01-01", "2026-01-02")):
        monkeypatch.setattr(background_activity, "_remote", {
            "solo": {"last_active": f"{answered}T00:00:00+00:00", "doing": "Read: a.py"}})
        entry = background_activity.agent_activity(["solo"])["solo"]
        assert _day(entry["last_active"]) == _day(last_activity("chat")[0]["solo"]) == expected
        assert ("doing" in entry) == (answered == expected)
