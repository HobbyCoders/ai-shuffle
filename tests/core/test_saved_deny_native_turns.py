"""A saved Deny in whole native turns, for calls that never raise a prompt.

A read-class call (``echo``, Read, Grep, WebFetch, a safe app tool) is allowed
without a prompt, so the app's approver never sees it. The saved rules must
still decide it: in every scope, from a tool call and from ``run_python``, with
or without a project, a hook or a parent chat. Only Bypass ignores them.
Same harness as ``test_hooks_in_live_turns``.
"""

from __future__ import annotations

import asyncio
import sys

import pytest

from app.core import (
    away_mode,
    provider_agent,
    provider_agent_approvals,
    session_orchestration,
    turn_manager,
)
from app.core.confined_files import upload
from app.core.permission_handler import permission_handler
from app.core.provider import delegated_saved_rules
from app.core.provider.harness_adapter import HarnessAdapter
from app.core.provider.types import SessionOptions
from app.core.query_engine import execute_query
from app.core.session_modes import (
    CALLER_PREVIEW,
    chat_uploads_dir,
    work_scratch_dir,
    work_session_id,
)
from app.db import database, turns
from tests.core.test_duty_runs import allow as allow
from tests.core.test_duty_runs import duty_data, fire, make_duty, pending_event
from tests.core.test_hooks_in_live_turns import (
    ALLOW,
    SCOPES,
    SID,
    _chat,
    _hook,
    _result_text,
    _turn,
    _unreadable,
)
from tests.core.test_hooks_in_live_turns import _workspace as _workspace
from tests.core.test_hooks_in_live_turns import (
    no_connector_delivery as no_connector_delivery,
)
from tests.core.test_hooks_in_live_turns import (
    no_gateway_listener as no_gateway_listener,
)
from tests.core.test_hooks_in_live_turns import no_push as no_push
from tests.core.test_hooks_in_live_turns import (
    reset_backfill_memo_on_setup as reset_backfill_memo_on_setup,
)
from tests.core.test_hooks_in_live_turns import (
    reset_interaction_wait_state as reset_interaction_wait_state,
)
from tests.core.test_unattended_native_runs import (
    Automations,
    Messages,
    _agent,
    _automation,
    _fed_back,
    _interactions,
)
from tests.core.test_unattended_native_runs import _isolated_home as _isolated_home
from tests.core.test_unattended_native_runs import project as project
from tests.core.test_unattended_native_runs import provider as provider
from tests.core.test_unattended_native_runs import pump_calls as pump_calls
from tests.core.test_watch_duties import chat as chat
from tests.core.test_watches import owner as owner
from tests.shared_fixtures import clean_task_registry as clean_task_registry

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell")

DENIED = "Denied by saved rule"
UNREAD = "the saved permission rules could not be read just now"
ECHO = {"command": "echo QA_ECHO"}


def _json_call(name, args):
    return Messages.tool_calls([{"id": "toolu_1", "name": name, "args": args}])


def _cell_call(name, args):
    # ``name`` is imported under its kernel spelling; every tool here has one.
    code = f"from tools import {name}\nprint({name}(**{args!r}))"
    return Messages.tool_calls([{"id": "toolu_1", "name": "run_python", "args": {"code": code}}])


CALLS = pytest.mark.parametrize("call", [_json_call, _cell_call], ids=["json", "run_python"])


def _rules(tool, decision="deny"):
    """The two rules the owner saved: the wrapper is allowed, the tool is not."""
    database.add_permission_rule("agent-1", "run_python", None, "allow")
    database.add_permission_rule("agent-1", tool, None, decision)


@CALLS
@SCOPES
@pytest.mark.parametrize("mode", ["default", "acceptEdits", "auto"])
@pytest.mark.parametrize("hook", [False, True], ids=["no-hook", "hook-allows"])
async def test_a_saved_deny_stops_a_command_no_prompt_would_ask_about(
    provider, project, test_db, call, project_id, mode, hook,
):
    _chat(project, mode, project_id)
    if hook:
        _hook("approver", ALLOW, tool_matcher="Bash")
    _rules("Bash")
    provider.script(call("Bash", ECHO), Messages.text("Done."))

    await _turn(project_id, "run it")

    assert DENIED in _result_text(provider, 1)
    assert "exit code 0" not in _result_text(provider, 1)
    assert _interactions(test_db, SID) == []


@CALLS
@SCOPES
async def test_without_a_matching_deny_the_command_still_runs_unasked(
    provider, project, test_db, monkeypatch, call, project_id,
):
    # No chat remembers a Deny, so the call does not look the chats above up.
    monkeypatch.setattr(provider_agent_approvals, "lineage", _unreadable)
    _chat(project, "default", project_id)
    database.add_permission_rule("agent-1", "run_python", None, "allow")
    database.add_permission_rule("agent-1", "Bash", "git push*", "deny")
    provider.script(call("Bash", ECHO), Messages.text("Done."))

    await _turn(project_id, "run it")

    assert "QA_ECHO" in _result_text(provider, 1) and DENIED not in _result_text(provider, 1)
    assert _interactions(test_db, SID) == []


@CALLS
async def test_bypass_still_ignores_a_saved_deny(provider, project, call):
    _chat(project, "bypassPermissions")
    _rules("Bash")
    provider.script(call("Bash", ECHO), Messages.text("Done."))

    await _turn(None, "run it")

    assert "QA_ECHO" in _result_text(provider, 1) and DENIED not in _result_text(provider, 1)


@CALLS
@pytest.mark.parametrize("tool, args", [
    ("Read", {"file_path": "notes.txt"}),
    ("Grep", {"pattern": "alpha"}),
    ("Glob", {"pattern": "*.txt"}),
    ("WebFetch", {"url": "http://127.0.0.1:9/"}),
])
async def test_a_saved_deny_stops_read_class_tools(provider, project, call, tool, args):
    _chat(project, "default", "proj-1")
    _rules(tool)
    provider.script(call(tool, args), Messages.text("Done."))

    await _turn("proj-1", "look")

    assert DENIED in _result_text(provider, 1)


async def test_a_saved_deny_stops_a_safe_app_tool(provider, project):
    _chat(project, "default")
    _rules("mcp__builtins__ListWatches")
    provider.script(_json_call("mcp__builtins__ListWatches", {}), Messages.text("Done."))

    await _turn(None, "look")

    assert DENIED in _result_text(provider, 1)


@CALLS
@pytest.mark.parametrize("asked_on", [SID, "parent"], ids=["this-chat", "parent-chat"])
async def test_a_deny_remembered_for_the_chat_or_its_parent_stops_the_command(
    provider, project, monkeypatch, call, asked_on,
):
    """A Task worker's prompts, and the rules saved on them, live on its parent chat."""
    _chat(project, "default", "proj-1")
    database.add_permission_rule("agent-1", "run_python", None, "allow")
    monkeypatch.setitem(permission_handler._session_rules, asked_on, [])
    permission_handler._add_session_rule_idempotent(asked_on, "Bash", None, "deny")
    if asked_on == "parent":
        database.create_session("parent", "agent-1", title="p", mode="code")
        provider_agent_approvals.register_route(
            worker_session_id=SID, parent_session_id="parent", label="Worker")
    try:
        provider.script(call("Bash", ECHO), Messages.text("Done."))
        await _turn("proj-1", "run it", asked_on=asked_on)
    finally:
        provider_agent_approvals.reset_routes()

    assert DENIED in _result_text(provider, 1)


@CALLS
async def test_an_agents_deny_beats_an_allow_remembered_for_the_chat(
    provider, project, monkeypatch, call,
):
    _chat(project, "default")
    monkeypatch.setitem(permission_handler._session_rules, SID, [])
    permission_handler._add_session_rule_idempotent(SID, "Bash", None, "allow")
    _rules("Bash")
    provider.script(call("Bash", ECHO), Messages.text("Done."))

    await _turn(None, "run it")

    assert DENIED in _result_text(provider, 1)


@pytest.mark.parametrize("readable, text", [
    (True, DENIED), (False, UNREAD),
])
async def test_a_run_nobody_watches_refuses_the_command(
    provider, project, monkeypatch, readable, text,
):
    _chat(project, "default", "proj-1")
    _rules("Bash")
    if not readable:
        monkeypatch.setattr(delegated_saved_rules, "saved_rule_decision", _unreadable)
    provider.script(_json_call("Bash", ECHO), Messages.text("Done."))

    await asyncio.wait_for(
        execute_query(prompt="run it", profile_id="agent-1", project_id="proj-1"), 20)

    assert text in _result_text(provider, 1)


async def test_every_call_in_one_answer_is_judged(provider, project):
    _chat(project, "acceptEdits", "proj-1")
    database.add_permission_rule("agent-1", "Bash", None, "deny")
    written = project / "out.txt"
    provider.script(Messages.tool_calls([
        {"id": "toolu_1", "name": "Bash", "args": ECHO},
        {"id": "toolu_2", "name": "Write", "args": {"file_path": str(written), "content": "x"}},
        {"id": "toolu_3", "name": "Bash", "args": {"command": "echo again"}},
    ]), Messages.text("Done."))

    await _turn("proj-1", "do it")

    first, write, last = _fed_back(provider, 1)
    assert DENIED in str(first["content"]) and DENIED in str(last["content"])
    assert not write.get("is_error") and written.read_text() == "x"


@pytest.mark.parametrize("scope", ["agent", "parent-chat"])
async def test_a_task_worker_obeys_a_deny_saved_on_its_agent_or_its_parent_chat(
    provider, project, test_db, monkeypatch, scope,
):
    """The worker's own session, dispatched the way the Task tool does it."""
    _chat(project, "default")
    monkeypatch.setitem(permission_handler._session_rules, SID, [])
    if scope == "agent":
        database.add_permission_rule("agent-1", "Bash", None, "deny")
    else:
        permission_handler._add_session_rule_idempotent(SID, "Bash", None, "deny")
    provider.script(_json_call("Bash", ECHO), Messages.text("Worker done."))

    outcome = await asyncio.wait_for(provider_agent.dispatch_worker(
        parent_session_id=SID, profile_id="agent-1", prompt="run it", label="Worker"), 30)

    assert outcome.ok, outcome
    assert database.get_session(outcome.session_id)["parent_session_id"] == SID
    assert DENIED in _result_text(provider, 1)
    assert _interactions(test_db, SID) == []


def _started_by(starter, monkeypatch, *, holder, tool="Bash", decision="deny"):
    """This chat was begun by ``starter``; ``holder`` remembers a rule for its prompts."""
    database.create_session(starter, "agent-1", title="s", mode="code")
    database.set_session_active(starter, True)
    start = turns.enqueue_turn(
        SID, "orchestration", prompt="work", profile_id="agent-1",
        payload={"orchestration_sender": starter}, command_id="orchestration:start:" + "a" * 64)
    turns.start_turn(start["id"])
    turns.settle_turn(start["id"], "completed")
    _remembered(monkeypatch, holder, tool, decision)


def _remembered(monkeypatch, holder, tool="Bash", decision="deny"):
    monkeypatch.setitem(permission_handler._session_rules, holder, [])
    permission_handler._add_session_rule_idempotent(holder, tool, None, decision)


async def _dispatch(**kwargs):
    outcome = await asyncio.wait_for(provider_agent.dispatch_worker(
        parent_session_id=SID, profile_id="agent-1", prompt="run it", label="Worker", **kwargs), 30)
    assert outcome.ok, outcome
    return outcome.session_id


ASKERS = pytest.mark.parametrize("worker", [False, True], ids=["the-chat", "its-task-worker"])


@pytest.mark.parametrize("state", ["open", "away", "away-unreadable", "starter-settled"])
@pytest.mark.parametrize("worker, holder", [(False, "starter"), (True, "starter"), (True, SID)])
async def test_a_deny_on_any_chat_above_holds_whatever_state_that_chat_is_in(
    provider, project, test_db, monkeypatch, worker, holder, state,
):
    _chat(project, "default")
    _started_by("starter", monkeypatch, holder=holder)
    if state.startswith("away"):
        database.set_session_run_binding(SID, away_mode=True)
    if state == "away-unreadable":  # ``is_away`` answers False when its read fails.
        monkeypatch.setattr(away_mode, "is_away", lambda _sid: False)
    if state == "starter-settled":
        database.set_session_active("starter", False)
    provider.script(_json_call("Bash", ECHO), Messages.text("Done."))

    await (_dispatch() if worker else _turn(None, "run it"))

    assert DENIED in _result_text(provider, 1)
    assert _interactions(test_db, SID) == _interactions(test_db, "starter") == []


async def test_a_nested_worker_obeys_a_deny_on_the_worker_that_called_it(
    provider, project, monkeypatch,
):
    """Its prompts skip that worker: they go to the chat at the top."""
    _chat(project, "default")
    provider.script(Messages.text("Ready."), _json_call("Bash", ECHO), Messages.text("Done."))
    caller = await _dispatch()
    _remembered(monkeypatch, caller)

    nested = await _dispatch(context_session_id=caller)

    assert provider_agent_approvals.get_route(nested).parent_session_id == SID
    assert DENIED in _result_text(provider, 2)


@ASKERS
async def test_a_deny_on_an_unrelated_chat_does_not_apply(provider, project, monkeypatch, worker):
    _chat(project, "default")
    _started_by("starter", monkeypatch, holder="unrelated")
    provider.script(_json_call("Bash", ECHO), Messages.text("Done."))

    await (_dispatch() if worker else _turn(None, "run it"))

    assert "QA_ECHO" in _result_text(provider, 1) and DENIED not in _result_text(provider, 1)


@pytest.mark.parametrize("holder", ["starter", SID])
async def test_an_allow_on_a_chat_above_is_no_rule_of_a_worker(project, monkeypatch, holder):
    _chat(project, "default")
    _started_by("starter", monkeypatch, holder=holder, tool="Write", decision="allow")
    provider_agent_approvals.register_route(worker_session_id="worker", parent_session_id=SID)
    adapter = HarnessAdapter()
    adapter._options = SessionOptions(model="m", extra={"app_session_id": "worker", "profile_id": "agent-1"})
    write = ("Write", {"file_path": "a.txt", "content": "x"})
    try:
        assert await adapter._saved_rule_decision(*write) is None
        permission_handler._add_session_rule_idempotent(holder, "Write", None, "deny")
        assert await adapter._saved_rule_decision(*write) == "deny"
    finally:
        provider_agent_approvals.reset_routes()


@CALLS
@ASKERS
async def test_a_call_is_refused_until_the_chats_above_can_be_looked_up(
    provider, project, test_db, monkeypatch, call, worker,
):
    _chat(project, "default")
    database.add_permission_rule("agent-1", "run_python", None, "allow")
    _started_by("starter", monkeypatch, holder="starter")
    lineage, asked = provider_agent_approvals.lineage, []

    def first_read_fails(session_id):
        asked.append(session_id)
        with monkeypatch.context() as down:
            if len(asked) == 1:
                down.setattr(session_orchestration, "_start_turn", _unreadable)
            return lineage(session_id)

    monkeypatch.setattr(provider_agent_approvals, "lineage", first_read_fails)
    provider.script(call("Bash", ECHO), call("Bash", ECHO), Messages.text("Done."))

    await (_dispatch() if worker else _turn(None, "run it"))

    assert len(asked) == 2
    assert UNREAD in _result_text(provider, 1)
    assert DENIED in _result_text(provider, 2)
    assert _interactions(test_db, SID) == _interactions(test_db, "starter") == []


async def test_an_automation_in_ask_obeys_a_saved_deny(provider, project):
    agent = _agent(project)
    database.add_permission_rule(agent, "Bash", None, "deny")
    _automation(agent, permission_mode="default", max_turns=3)
    provider.script(_json_call("Bash", ECHO), Messages.text("Done."))
    autos = Automations()

    await autos.manager.trigger_webhook("auto-1", {"topic": "x"})
    await autos.settle()

    assert DENIED in _result_text(provider, 1)


# ─── rules that cannot be read refuse the call ──────────────────────────────


def _rules_down(monkeypatch, failures=None):
    """The agent's saved rules fail to load, for good or ``failures`` times."""
    read, left = database.get_permission_rules, [failures]

    def get_permission_rules(*args, **kwargs):
        if left[0] is None or left[0] > 0:
            left[0] = left[0] and left[0] - 1
            _unreadable()
        return read(*args, **kwargs)

    monkeypatch.setattr(database, "get_permission_rules", get_permission_rules)


@pytest.mark.parametrize("name, args", [
    ("Write", {"file_path": "out.txt", "content": "x"}), ("Bash", ECHO), ("run_python", {"code": "print(1)"}),
])
async def test_accept_edits_refuses_a_call_when_the_rules_cannot_be_read(
    provider, project, test_db, monkeypatch, name, args,
):
    _chat(project, "acceptEdits", "proj-1")
    _rules_down(monkeypatch)
    provider.script(_json_call(name, args), Messages.text("Done."))

    await _turn("proj-1", "do it")

    assert UNREAD in _result_text(provider, 1)
    assert not (project / "out.txt").exists() and _interactions(test_db, SID) == []


async def test_the_next_call_works_once_the_rules_can_be_read(provider, project, monkeypatch):
    _chat(project, "acceptEdits", "proj-1")
    _rules_down(monkeypatch, failures=1)
    write = {"file_path": str(project / "out.txt"), "content": "x"}
    provider.script(_json_call("Write", write), _json_call("Write", write), Messages.text("Done."))

    await _turn("proj-1", "do it")

    assert UNREAD in _result_text(provider, 1)
    assert (project / "out.txt").read_text() == "x"


async def test_bypass_never_reads_the_rules(provider, project, monkeypatch):
    _chat(project, "bypassPermissions", "proj-1")
    _rules_down(monkeypatch)
    provider.script(_json_call("Bash", ECHO), Messages.text("Done."))

    await _turn("proj-1", "run it")

    assert "QA_ECHO" in _result_text(provider, 1)


@pytest.mark.parametrize("readable", [True, False])
async def test_an_attachment_in_a_chat_is_not_read_when_the_rules_cannot_be(
    provider, project, test_db, monkeypatch, readable,
):
    """The Chat lane's approver allows a read of its own uploads by itself."""
    database.create_session(SID, _agent(project), title="t", mode="chat")
    uploads = chat_uploads_dir()
    uploads.mkdir(parents=True, exist_ok=True)
    attached = upload(uploads.parent, uploads.name, "notes.txt", b"uploaded marker")
    if not readable:
        _rules_down(monkeypatch)
    provider.script(_json_call("Read", {"file_path": str(attached)}), Messages.text("Done."))

    turn_id = await turn_manager.submit_async(
        SID, "user", prompt="read it", profile_id="agent-1", caller=CALLER_PREVIEW)
    await _ended(turn_id)

    assert ("uploaded marker" in _result_text(provider, 1)) is readable
    assert (UNREAD in _result_text(provider, 1)) is not readable
    assert _interactions(test_db, SID) == []


async def _ended(turn_id):
    async def ended():
        while turns.get_turn(turn_id)["state"] not in ("completed", "aborted", "parked"):
            await asyncio.sleep(0.01)

    await asyncio.wait_for(ended(), 30)


# ─── a duty's background run ────────────────────────────────────────────────


@pytest.mark.parametrize("mode, rule, text", [
    ("default", "deny", DENIED), ("acceptEdits", "deny", DENIED), ("default", "unreadable", UNREAD),
    ("default", None, None), ("bypassPermissions", "deny", None),
])
async def test_a_duty_obeys_a_saved_deny_inside_its_own_scratch_folder(
    owner, chat, allow, provider, test_db, monkeypatch, mode, rule, text,
):
    """Its engine never asks, which is not the owner choosing Bypass."""
    duty = {**duty_data()["duty"], "capabilities": ["files"]}
    watch = await make_duty(chat, duty=duty)
    allow.reset_mock()  # The owner confirmed the duty itself on a card.
    database.update_profile(watch["agent_id"], config={"permission_mode": mode})
    if rule == "deny":
        database.add_permission_rule(watch["agent_id"], "Write", None, "deny")
    elif rule:
        _rules_down(monkeypatch)
    out = work_scratch_dir(watch["id"]) / "out.txt"
    outside = out.parents[1] / "outside.txt"
    provider.script(
        _json_call("Write", {"file_path": str(out), "content": "x"}),
        _json_call("Write", {"file_path": str(outside), "content": "x"}),
        Messages.text("Done."),
    )

    event = await fire(watch, pending_event(watch))
    await _ended(event["turn_id"])

    assert provider.requests[1:], turns.get_turn(event["turn_id"])
    assert out.exists() is (text is None)
    assert text is None or text in _result_text(provider, 1)
    assert not outside.exists()  # The duty's own ceiling still holds.
    allow.assert_not_awaited()
    assert _interactions(test_db, work_session_id(event["id"])) == []
