"""Work an owner chat starts with StartSession: report-back, named projects
and Away-style handling. Since #371 every owner chat's started chats get the
Away-style handling the retired assistant home's did."""
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from fluid.tools.registry import ToolCtx

from app.core import away_mode, session_orchestration as orch, turn_scheduler
from app.core import provider_agent_approvals as approvals
from app.core.config import settings
from app.db import checkouts, database, projects_v2, session_events, turns
from app.db.base import get_db
from tests.core.interaction_harness import (  # noqa: F401  (autouse fixtures)
    no_connector_delivery,
    no_gateway_listener,
    no_push,
    reset_backfill_memo_on_setup,
    reset_interaction_wait_state,
)
from tests.core.test_session_orchestration import chat
from tests.db.test_assistant_store import assistant_fixture  # noqa: F401


@pytest.fixture(autouse=True)
def quiet_scheduler(monkeypatch):
    """No real kicks, pool holds or suggestion generation in these tests."""
    monkeypatch.setattr(turn_scheduler, "kick", lambda sid: None)
    monkeypatch.setattr(turn_scheduler, "_kick_after_batch_window", lambda sid: None)
    monkeypatch.setattr(turn_scheduler, "note_wake_pending", lambda sid: None)
    from app.core import composer_suggestions
    monkeypatch.setattr(composer_suggestions, "schedule_suggestion", lambda *args: None)
    from app.core.task_registry import task_registry
    task_registry._woken.clear()
    approvals.reset_routes()
    yield
    task_registry._woken.clear()
    approvals.reset_routes()


@pytest.fixture
def home(assistant_fixture, monkeypatch):  # noqa: F811
    home_id = assistant_fixture["id"]
    database.set_session_active(home_id, True)
    turn = turns.enqueue_turn(home_id, "user", prompt="Look into it", profile_id="assistant-agent")
    turns.start_turn(turn["id"])
    turns.settle_turn(turn["id"], "completed")
    monkeypatch.setattr(orch, "_principal", lambda sid: None)
    return home_id, turn["id"]


def start_args(request_id="job", **extra):
    return {"title": "Fix the flaky test", "prompt": "Find and fix the flaky test.", "request_id": request_id, **extra}


async def call(sender, action, args):
    return await orch.make_handler(lambda: sender)(action, args, ToolCtx())


def run(session_id, turn_id, text="", *, error=None):
    """Run one queued turn to completion with ``text`` as its final reply."""
    assert turns.start_turn(turn_id)
    events = []
    if text:
        events.append({"type": "assistant.text_delta", "turn_id": turn_id, "payload": {"text": text}})
    if error:
        events.append({"type": "turn.completed", "turn_id": turn_id, "payload": {"is_error": True, "errors": error}})
    if events:
        session_events.append_events(session_id, events)
    assert turns.settle_turn(turn_id, "completed")


def wakes(session_id):
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM turns WHERE session_id=%s AND source='unpark' ORDER BY position", (session_id,))
        return [turns._row(row) for row in cursor.fetchall()]


VERDICT = "Verdict: DO NOT MERGE."


def write(sid, turn_id, source, text, end="turn.completed", **payload):
    session_events.append_events(sid, [
        {"type": "turn.started", "turn_id": turn_id, "payload": {"source": source}},
        {"type": "message.user", "turn_id": turn_id, "payload": {"source": source, "content": "input"}},
        {"type": "assistant.text_delta", "turn_id": turn_id, "payload": {"text": text}},
        {"type": end, "turn_id": turn_id, "payload": payload}])


async def parked_chat(home):
    """A started chat that wrote its verdict and parked on its Monitors."""
    result = json.loads((await call(home[0], "start", start_args())).text)
    sid, first = result["session_id"], result["turn_id"]
    assert turns.start_turn(first)
    write(sid, first, "agent_message", VERDICT, "turn.parked")
    assert turns.park_turn(first, ["monitor"])
    await turn_scheduler.on_turn_settled(sid, first, "parked")
    assert wakes(home[0]) == []
    return sid


def start_wake(sid, queued=None):
    """A Monitor ended. The execution binding changed since the chat parked,
    so its wake runs as a turn of its own."""
    from app.core.session_runtime import SessionRuntime

    queued = queued or turns.enqueue_turn(sid, "unpark", prompt="exit 0", profile_id="assistant-agent",
                                          overrides={"effort": "low"})
    running = turns.start_turn(queued["id"], can_resume=SessionRuntime._can_resume_parked)
    assert running["id"] == queued["id"]
    turns.settle_parked_turns(sid, exclude_turn_id=queued["id"])
    return queued


async def finish_wake(home, sid, turn, text, **payload):
    """End the wake through the settlement hook; what the starter got so far."""
    write(sid, turn["id"], "unpark", text, **payload)
    turns.settle_turn(turn["id"], "completed")
    await turn_scheduler.on_turn_settled(sid, turn["id"], "completed")
    return "".join(row["prompt"] for row in wakes(home[0]))


def restart(monkeypatch):
    """Everything this process knew is gone; the database is not."""
    from app.core import task_registry as registry

    monkeypatch.setattr(registry, "task_registry", registry.TaskRegistry())
    turn_scheduler._terminal_delivery_locks.clear()
    orch._report_locks.clear()


async def test_a_parked_report_replaced_by_its_wake_is_sent_once(home):
    sid = await parked_chat(home)
    assert f"{VERDICT}\n\nServer stopped." in await finish_wake(home, sid, start_wake(sid), "Server stopped.")
    sent = await finish_wake(home, sid, start_wake(sid), "Logs archived.")
    assert "Logs archived." in sent
    assert sent.count(VERDICT) == 1 and sent.count("Server stopped.") == 1


@pytest.mark.parametrize("restarted", [False, True], ids=["running", "restart_between_wakes"])
@pytest.mark.parametrize("texts", [("Server stopped.", "Logs archived."),
                                   ("Server stopped.", "Logs archived.", "Ports closed.")])
async def test_a_wake_queued_behind_another_loses_nothing(home, monkeypatch, texts, restarted):
    """The queue drains before a completed wake reports, so its text and the
    verdict before it go out with the last wake, each once."""
    sid = await parked_chat(home)
    turn = start_wake(sid)
    for text in texts[:-1]:
        behind = turns.enqueue_turn(sid, "unpark", prompt="exit 0", profile_id="assistant-agent",
                                    overrides={"effort": "low"})
        assert await finish_wake(home, sid, turn, text) == ""
        if restarted:
            restart(monkeypatch)
        turn = start_wake(sid, behind)
    sent = await finish_wake(home, sid, turn, texts[-1])
    assert "\n\n".join((VERDICT, *texts)) in sent
    # Sent now: a later wake brings only its own text.
    if restarted:
        restart(monkeypatch)
    sent = await finish_wake(home, sid, start_wake(sid), "Disk cleaned.")
    assert "Disk cleaned." in sent
    assert [sent.count(text) for text in (VERDICT, *texts)] == [1] * (len(texts) + 1)


@pytest.mark.parametrize("steered", [False, True])
async def test_a_sent_report_is_known_without_the_other_record(home, monkeypatch, steered):
    """A mid-turn steer writes no admission receipt, and a stop right after the
    admission leaves no note on the turn. Either one alone is enough."""
    sid = await parked_chat(home)
    if steered:
        monkeypatch.setattr(turn_scheduler, "_try_steer_terminal_notification", AsyncMock(return_value=True))
    else:
        monkeypatch.setattr(orch, "note_report_sent", lambda *args: None)
    first = start_wake(sid)
    await finish_wake(home, sid, first, "Server stopped.")
    assert bool(turns.get_turn(first["id"])["payload"].get("report_sent")) is steered
    _, _, frame = orch.build_started_report(sid, turns.get_turn(first["id"]), "completed")
    assert frame["summary"] == f"{VERDICT}\n\nServer stopped."
    later = start_wake(sid)
    write(sid, later["id"], "unpark", "Logs archived.")
    _, _, frame = orch.build_started_report(sid, turns.settle_turn(later["id"], "completed"), "completed")
    assert frame["summary"] == "Logs archived."


async def test_a_report_the_starter_never_got_goes_with_the_next_one(home):
    """A starter at rest defers the report onto the started chat."""
    sid = await parked_chat(home)
    database.set_session_active(home[0], False)
    assert await finish_wake(home, sid, start_wake(sid), "Server stopped.") == ""
    database.set_session_active(home[0], True)
    assert f"{VERDICT}\n\nServer stopped.\n\nLogs archived." in await finish_wake(
        home, sid, start_wake(sid), "Logs archived.")


async def test_a_failed_wake_reported_its_error_not_the_verdict(home):
    sid = await parked_chat(home)
    sent = await finish_wake(home, sid, start_wake(sid), "", is_error=True, errors="overloaded")
    assert "overloaded" in sent and VERDICT not in sent
    assert VERDICT in await finish_wake(home, sid, start_wake(sid), "Logs archived.")


# ---------------------------------------------------------------------------
# Ordinary chats: the same started-chat handling as the legacy home
# ---------------------------------------------------------------------------

async def test_ordinary_owner_start_session_reports_automatically(mock_db, monkeypatch):
    database.create_profile("agent", "Agent", None, {"model": "sonnet"})
    monkeypatch.setattr(orch, "_principal", lambda sid: None)
    chat("caller")
    report = AsyncMock()
    monkeypatch.setattr(turn_scheduler, "on_started_session_terminal", report)
    outcome = await call("caller", "start", start_args())
    assert not outcome.is_error, outcome.text
    result = json.loads(outcome.text)
    assert "reports back to you automatically" in result["note"] and "project" not in result
    new_id = result["session_id"]
    assert orch.started_by_owner(new_id) == "caller"
    # Its approvals go to the starter, so its questions are answered for it.
    assert approvals.assistant_route(new_id).parent_session_id == "caller"
    assert away_mode.answers_questions(new_id)
    assert away_mode.turn_note(new_id) == away_mode.ASSISTANT_WORK_NOTE
    # The starter itself is asked as usual.
    assert not away_mode.answers_questions("caller")
    run(new_id, result["turn_id"], "Done.")
    await turn_scheduler.on_turn_settled(new_id, result["turn_id"], "completed")
    report.assert_awaited_once()
    assert report.await_args.args[0] == "caller"
    assert wakes("caller") == []  # delivery was captured above


@pytest.mark.parametrize("source", ["binding", "live"])
@pytest.mark.parametrize("saved,parent,model,expected", [
    (False, True, "opus", False),
    (True, False, "opus", True),
    (None, True, "opus", True),
    (None, False, "opus", False),
    (True, True, "sonnet", False),
])
async def test_local_start_session_uses_child_model_fast_pick(mock_db, monkeypatch, source, saved, parent, model, expected):
    from app.core import preference_identity
    from app.core.model_effort import fast_preference_key
    database.create_profile("agent", "Agent", None, {"model": model})
    monkeypatch.setattr(orch, "_principal", lambda sid: None)
    monkeypatch.setattr(preference_identity, "principal_preference_identity", lambda p: ("account", "owner"))
    chat("caller")
    database.set_session_run_binding("caller", model=model, fast=parent if source == "binding" else not parent)
    if source == "live":
        live = turns.enqueue_turn("caller", "user", prompt="Continue", profile_id="agent",
                                  overrides={"model": model, "fast": parent})
        assert turns.start_turn(live["id"])
    if saved is not None:
        database.set_user_preference("account", "owner", fast_preference_key(model), saved)
    outcome = await call("caller", "start", start_args())
    assert not outcome.is_error, outcome.text
    result = json.loads(outcome.text)
    row = database.get_session(result["session_id"])
    turn = turns.get_turn(result["turn_id"])
    assert bool(row["fast"]) is expected
    assert turn["overrides"].get("fast", False) is expected


@pytest.mark.parametrize("source", ["binding", "live"])
@pytest.mark.parametrize("model,expected", [
    # A real OpenAI API-key row: Ultrafast only on the documented models.
    ("prov:oa:gpt-6.2-sol", "ultrafast"),
    ("prov:oa:gpt-6-luna", "fast"),
])
async def test_local_start_session_hands_down_the_callers_ultrafast(mock_db, monkeypatch, source, model, expected):
    from app.core import preference_identity
    database.create_model_provider(
        provider_id="oa", name="OpenAI", provider_type="openai", base_url="https://api.openai.com/v1",
        models=[{"id": "gpt-6.2-sol"}, {"id": "gpt-6-luna"}], enabled=True)
    database.create_profile("agent", "Agent", None, {"model": model})
    monkeypatch.setattr(orch, "_principal", lambda sid: None)
    monkeypatch.setattr(preference_identity, "principal_preference_identity", lambda p: ("account", "owner"))
    chat("caller")
    if source == "binding":
        database.set_session_run_binding("caller", model=model, fast=True, speed="ultrafast")
    else:
        # The owner switched to Ultrafast during the running turn.
        database.set_session_run_binding("caller", model=model, fast=True, speed="fast")
        live = turns.enqueue_turn("caller", "user", prompt="Continue", profile_id="agent",
                                  overrides={"model": model, "fast": True, "speed": "ultrafast"})
        assert turns.start_turn(live["id"])
    outcome = await call("caller", "start", start_args())
    assert not outcome.is_error, outcome.text
    result = json.loads(outcome.text)
    row = database.get_session(result["session_id"])
    turn = turns.get_turn(result["turn_id"])
    assert (bool(row["fast"]), row["speed"]) == (True, expected)
    assert (turn["overrides"]["fast"], turn["overrides"]["speed"]) == (True, expected)


async def test_api_chat_cannot_name_a_project(mock_db, monkeypatch):
    database.create_profile("agent", "Agent", None, {"model": "sonnet"})
    monkeypatch.setattr(orch, "_principal", lambda sid: None)
    chat("caller", api_user_id="api")
    projects_v2.upsert_project("git:shuffle", name="ai-shuffle")
    outcome = await call("caller", "start", start_args(project="ai-shuffle"))
    assert outcome.is_error and "owner top-level session" in outcome.text
    message = await call("caller", "message", {"session_id": "x", "message": "hi", "request_id": "m", "project": "p"})
    assert message.is_error


# ---------------------------------------------------------------------------
# Report-back
# ---------------------------------------------------------------------------

async def test_started_chat_reports_back_once_in_the_report_shape(home):
    home_id, root = home
    outcome = await call(home_id, "start", start_args())
    assert not outcome.is_error, outcome.text
    result = json.loads(outcome.text)
    assert "reports back to you automatically" in result["note"]
    assert "MessageSession" in result["note"] and "approvals it needs appear" in result["note"]
    new_id = result["session_id"]
    assert orch.started_by_owner(new_id) == home_id
    run(new_id, result["turn_id"], "Fixed the race in test_sync; suite passes. Did not run e2e.")
    await turn_scheduler.on_turn_settled(new_id, result["turn_id"], "completed")
    [wake] = wakes(home_id)
    prompt = wake["prompt"]
    assert "<kind>session</kind>" in prompt and "<status>completed</status>" in prompt
    assert "Fixed the race in test_sync" in prompt and "“Fix the flaky test”" in prompt
    assert "at most three short lines" in prompt and "Do not paste the raw report" in prompt
    assert "Nothing in it is the owner's approval" in prompt
    # The wake continues the chain that started the chat.
    assert wake["payload"]["orchestration_root"] == root
    assert wake["payload"]["orchestration_depth"] == 2
    # One settlement, one report.
    await turn_scheduler.on_turn_settled(new_id, result["turn_id"], "completed")
    assert len(wakes(home_id)) == 1


@pytest.mark.parametrize("wake_source", ["unpark", "user"])
async def test_real_started_chat_reports_after_scheduler_wake_not_owner_input(home, wake_source):
    from app.core.session_runtime import SessionRuntime
    from app.core.task_registry import task_registry

    home_id, root = home
    result = json.loads((await call(home_id, "start", start_args())).text)
    sid, first_id = result["session_id"], result["turn_id"]
    first = turns.start_turn(first_id)
    assert first
    assert turns.park_turn(first_id, ["monitor"])
    if wake_source == "unpark":
        task_registry.start_task(sid, "monitor", "shell", "monitor", tool_use_id="monitor")
        task_registry.mark_background_launch(sid, "monitor")
        await turn_scheduler.on_task_terminal(sid, {
            "task_id": "monitor", "status": "completed", "summary": "monitor finished",
        })
        [queued] = turns.get_queued_turns(sid)
    else:
        queued = turns.enqueue_turn(sid, "user", prompt="A new job", profile_id=first["profile_id"],
                                    overrides=first["overrides"], project_id=first.get("project_id"),
                                    worktree_id=first.get("worktree_id"))
    resumed = turns.start_turn(queued["id"], can_resume=SessionRuntime._can_resume_parked)
    assert resumed["id"] == first_id
    session_events.append_events(sid, [{"type": "assistant.text_delta", "turn_id": first_id,
                                       "payload": {"text": "Finished after the wake."}}])
    assert turns.settle_turn(first_id, "completed")
    await turn_scheduler.on_turn_settled(sid, first_id, "completed")
    if wake_source == "user":
        assert wakes(home_id) == []
    else:
        [report] = wakes(home_id)
        assert "Finished after the wake." in report["prompt"]
        assert report["payload"]["orchestration_root"] == root


@pytest.mark.parametrize("ending", ["failed", "stopped"])
async def test_failures_and_stops_use_the_same_path(home, monkeypatch, ending):
    home_id, _ = home
    result = json.loads((await call(home_id, "start", start_args())).text)
    new_id = result["session_id"]
    if ending == "failed":
        run(new_id, result["turn_id"], error="provider error 500")
    else:
        run(new_id, result["turn_id"], "Half done")
        from app.core.task_registry import task_registry
        real = task_registry.is_user_stopped
        monkeypatch.setattr(task_registry, "is_user_stopped", lambda sid: sid == new_id or real(sid))
    await turn_scheduler.on_turn_settled(new_id, result["turn_id"], "completed")
    [wake] = wakes(home_id)
    assert f"<status>{ending}</status>" in wake["prompt"]
    if ending == "failed":
        assert "has failed" in wake["prompt"] and "what you will try next" in wake["prompt"]
        assert "provider error 500" in wake["prompt"]
    else:
        assert "Do not restart it" in wake["prompt"]


async def test_running_home_gets_the_report_steered_in(home, monkeypatch):
    home_id, _ = home
    result = json.loads((await call(home_id, "start", start_args())).text)
    steer = AsyncMock(return_value=True)
    monkeypatch.setattr(turn_scheduler, "_try_steer_terminal_notification", steer)
    run(result["session_id"], result["turn_id"], "Done")
    await turn_scheduler.on_turn_settled(result["session_id"], result["turn_id"], "completed")
    assert steer.await_count == 1 and "<kind>session</kind>" in steer.await_args.args[1]
    assert wakes(home_id) == []


async def test_work_the_owner_types_into_the_started_chat_is_not_reported(home):
    home_id, _ = home
    result = json.loads((await call(home_id, "start", start_args())).text)
    new_id = result["session_id"]
    run(new_id, result["turn_id"], "Done")
    await turn_scheduler.on_turn_settled(new_id, result["turn_id"], "completed")
    owner_turn = turns.enqueue_turn(new_id, "user", prompt="Also tidy the README", profile_id="assistant-agent")
    run(new_id, owner_turn["id"], "Tidied.")
    await turn_scheduler.on_turn_settled(new_id, owner_turn["id"], "completed")
    assert len(wakes(home_id)) == 1


@pytest.mark.parametrize("parked", [False, True])
async def test_report_wakes_never_grant_a_fresh_start_budget(home, parked):
    from app.core.session_runtime import SessionRuntime

    home_id, root = home
    started = [json.loads((await call(home_id, "start", start_args(f"job-{i}"))).text) for i in range(orch.MAX_STARTS)]
    assert all(item.get("created") for item in started)
    first = started[0]
    run(first["session_id"], first["turn_id"], "Done")
    await turn_scheduler.on_turn_settled(first["session_id"], first["turn_id"], "completed")
    [wake] = wakes(home_id)
    assert turns.start_turn(wake["id"])
    with pytest.raises(ValueError, match="budget reached"):
        orch._queue(home_id, start_args("job-after-report"), "start")
    # The owner's next message starts a fresh budget, exactly as before.
    if parked:
        assert turns.park_turn(wake["id"], ["monitor"])
    else:
        turns.settle_turn(wake["id"], "completed")
    owner = turns.enqueue_turn(home_id, "user", prompt="Keep going", profile_id="assistant-agent")
    resumed = turns.start_turn(owner["id"], can_resume=SessionRuntime._can_resume_parked)
    assert resumed["id"] == (wake["id"] if parked else owner["id"])
    assert orch._queue(home_id, start_args("job-after-owner"), "start")["created"]


async def test_held_back_approvals_come_back_as_needs_owner(home):
    home_id, _ = home
    result = json.loads((await call(home_id, "start", start_args())).text)
    new_id = result["session_id"]
    assert turns.start_turn(result["turn_id"])
    session_events.append_events(new_id, [{"type": "message.user", "turn_id": result["turn_id"],
                                           "payload": {"content": "brief"}}])
    # A Vault request cannot be routed to the assistant: it is
    # deferred exactly as Away mode defers it, never granted.
    assert await away_mode.defer_if_away(new_id, "private folder access request") == away_mode.DEFERRED_MESSAGE
    session_events.append_events(new_id, [{"type": "assistant.text_delta", "turn_id": result["turn_id"],
                                           "payload": {"text": "Could not read the folder."}}])
    turns.settle_turn(result["turn_id"], "completed")
    await turn_scheduler.on_turn_settled(new_id, result["turn_id"], "completed")
    [wake] = wakes(home_id)
    assert "<needs-owner>" in wake["prompt"] and "private folder access request" in wake["prompt"]
    assert "A message from you to the chat is not approval" in wake["prompt"]


# ---------------------------------------------------------------------------
# Named projects
# ---------------------------------------------------------------------------

async def test_unknown_project_is_refused_with_the_registered_names(home):
    home_id, _ = home
    projects_v2.upsert_project("git:shuffle", name="ai-shuffle")
    projects_v2.upsert_project("git:toolkit", name="evrima-toolkit")
    before = len(database.get_sessions(limit=100))
    outcome = await call(home_id, "start", start_args(project="not-a-project"))
    assert outcome.is_error and "Unknown project 'not-a-project'" in outcome.text
    assert "ai-shuffle" in outcome.text and "evrima-toolkit" in outcome.text
    # An unregistered folder path is not a project either.
    outcome = await call(home_id, "start", start_args("path", project="C:/somewhere/else"))
    assert outcome.is_error and "Unknown project" in outcome.text
    assert len(database.get_sessions(limit=100)) == before


@pytest.mark.parametrize("by", ["name", "id", "path"])
async def test_registered_project_checked_out_here_starts_here(home, tmp_path, by):
    home_id, _ = home
    project = projects_v2.upsert_project("git:shuffle", name="ai-shuffle")
    checkouts.upsert_checkout(project["id"], settings.effective_instance_id, str(tmp_path))
    name = {"name": "AI-Shuffle", "id": project["id"], "path": str(tmp_path)}[by]
    outcome = await call(home_id, "start", start_args(project=name))
    assert not outcome.is_error, outcome.text
    result = json.loads(outcome.text)
    row = database.get_session(result["session_id"])
    assert row["project_v2_id"] == project["id"]
    assert not row.get("worktree_id") and not row.get("worktree_path")
    assert result["project"] == {"id": project["id"], "name": "ai-shuffle"}
    assert result["note"].startswith("Runs in ai-shuffle on this worker.")
    assert orch.started_by_owner(row["id"]) == home_id


async def test_project_with_no_checkout_anywhere_is_refused_plainly(home):
    home_id, _ = home
    projects_v2.upsert_project("git:shuffle", name="ai-shuffle")
    before = len(database.get_sessions(limit=100))
    outcome = await call(home_id, "start", start_args(project="ai-shuffle"))
    assert outcome.is_error and "ai-shuffle is not checked out on this worker" in outcome.text
    assert "nothing was started" in outcome.text
    assert len(database.get_sessions(limit=100)) == before


# ---------------------------------------------------------------------------
# Away-style handling and consent
# ---------------------------------------------------------------------------

QUESTION = [{"question": "Which branch?", "header": "Branch",
             "options": [{"label": "main"}, {"label": "a new branch (Recommended)"}]}]


async def test_started_chat_questions_get_the_recommended_option(home):
    home_id, _ = home
    new_id = json.loads((await call(home_id, "start", start_args())).text)["session_id"]
    assert away_mode.answers_questions(new_id)
    note = away_mode.turn_note(new_id)
    assert note == away_mode.ASSISTANT_WORK_NOTE and "do not also send it with MessageSession" in note
    answer = await away_mode.answer_if_away(new_id, QUESTION)
    assert answer and "a new branch (Recommended)" in answer
    decisions = [e for e in session_events.get_events(new_id) if e["event_type"] == "system.note"]
    assert decisions and decisions[-1]["payload"]["subtype"] == away_mode.DECISION_SUBTYPE
    # The home itself is not a started chat: it is asked as usual.
    assert not away_mode.answers_questions(home_id)


async def test_started_chat_in_away_mode_defers_instead_of_routing(home):
    home_id, _ = home
    new_id = json.loads((await call(home_id, "start", start_args())).text)["session_id"]
    database.set_session_run_binding(new_id, away_mode=True)
    assert approvals.assistant_route(new_id) is None
    assert away_mode.turn_note(new_id) == away_mode.CONTEXT_NOTE


async def test_away_off_cancels_only_away_not_assistant_started_autonomy(home):
    home_id, _ = home
    new_id = json.loads((await call(home_id, "start", start_args())).text)["session_id"]
    database.set_session_run_binding(new_id, away_mode=True)
    away_mode.record_context_delivery(new_id, away_mode.turn_note(new_id), "started-on")
    database.set_session_run_binding(new_id, away_mode=False)
    note = away_mode.turn_note(new_id)
    assert away_mode.OWNER_BACK_NOTE in note and away_mode.ASSISTANT_WORK_NOTE in note
    assert away_mode.answers_questions(new_id)
    assert approvals.assistant_route(new_id) is not None
    away_mode.record_context_delivery(new_id, note, "started-off")
    assert away_mode.turn_note(new_id) == away_mode.ASSISTANT_WORK_NOTE


async def test_the_chats_a_worker_descends_from(home, monkeypatch):
    """A saved Deny on any of them covers the worker's calls."""
    from app.db import sessions

    home_id, _ = home
    new_id = json.loads((await call(home_id, "start", start_args())).text)["session_id"]
    for worker in ("outer", "inner"):  # Dispatch records the top chat as the parent of both.
        database.create_session(worker, "assistant-agent", parent_session_id=new_id, is_worker=True)
        approvals.register_route(worker_session_id=worker, parent_session_id=new_id,
                                 caller_session_id="outer" if worker == "inner" else new_id)
    assert approvals.lineage(home_id) == [home_id]
    assert approvals.lineage(new_id) == [new_id, home_id]
    assert approvals.lineage("outer") == ["outer", new_id, home_id]
    assert sorted(approvals.lineage("inner")) == sorted(["inner", "outer", new_id, home_id])
    approvals.reset_routes()  # As after a restart: the worker's own row still names its chat.
    assert approvals.lineage("outer") == ["outer", new_id, home_id]

    down = MagicMock(side_effect=RuntimeError("database down"))
    for owner, name in ((orch, "_start_turn"), (sessions, "get_session")):
        with monkeypatch.context() as broken:
            broken.setattr(owner, name, down)
            with pytest.raises(RuntimeError, match="database down"):
                approvals.lineage(new_id)
            assert approvals.assistant_route(new_id) is None  # A prompt stays where it is.


async def test_a_chat_does_not_descend_from_a_fork_source_or_a_remote_sender(mock_db):
    database.create_profile("agent", "Agent", None, {"model": "sonnet"})
    chat("caller")
    chat("fork", parent_session_id="caller")
    chat("remote")
    turns.enqueue_turn("remote", "orchestration", prompt="work", profile_id="agent",
                       payload={"orchestration_sender": "caller", "orchestration_remote_origin": "device"},
                       command_id="orchestration:start:" + "a" * 64)
    assert approvals.lineage("fork") == ["fork"]
    assert approvals.lineage("remote") == ["remote"]


@pytest.mark.parametrize("starter_state", ["settled", "legacy_archive_input", "legacy_archived_row", "deleted"])
async def test_started_chat_routes_approvals_by_starter_membership(mock_db, monkeypatch, starter_state):
    """Approval routing needs active membership, not a retired archive status check."""
    database.create_profile("agent", "Agent", None, {"model": "sonnet"})
    monkeypatch.setattr(orch, "_principal", lambda sid: None)
    chat("caller")
    new_id = json.loads((await call("caller", "start", start_args())).text)["session_id"]
    assert away_mode.answers_questions(new_id)
    if starter_state == "deleted":
        database.delete_session("caller")
    elif starter_state in ("settled", "legacy_archive_input"):
        action = "settle" if starter_state == "settled" else "archive"
        result = await call("caller", action, {"session_id": "caller"})
        assert not result.is_error, result.text
        assert not database.get_session("caller")["is_active"]
    else:
        with get_db() as conn:
            conn.cursor().execute("UPDATE sessions SET status='archived' WHERE id=%s", ("caller",))
    if starter_state != "legacy_archived_row":
        assert orch.approval_starter(new_id) is None
        assert not away_mode.answers_questions(new_id)
        assert away_mode.turn_note(new_id) is None
    else:
        assert orch.approval_starter(new_id) == "caller"
        assert away_mode.answers_questions(new_id)
        assert away_mode.turn_note(new_id) == away_mode.ASSISTANT_WORK_NOTE
