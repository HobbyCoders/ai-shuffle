"""App-level before-a-tool hooks in whole native turns.

The chat turns run through the durable queue, the query engine, the session
pool, the real adapter with its approver, and the native loop, against the
loopback provider of ``test_unattended_native_runs``. Hooks and saved rules
are real rows; the hooks are real shell commands.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core import hook_service, provider_agent_approvals, turn_manager
from app.core.agent_types import AgentOptions, SyncHookJSONOutput
from app.core.permission_handler import PermissionDecision, PermissionRule, permission_handler
from app.core.query_engine import execute_query
from app.core.session_modes import CALLER_AUTHENTICATED, owner_chat_cwd
from app.core.session_pool import SessionState, get_session_pool, reconnect_option_names
from app.db import database, turns
from tests.core.interaction_harness import (
    no_connector_delivery as no_connector_delivery,
)
from tests.core.interaction_harness import no_gateway_listener as no_gateway_listener
from tests.core.interaction_harness import no_push as no_push
from tests.core.interaction_harness import (
    reset_backfill_memo_on_setup as reset_backfill_memo_on_setup,
)
from tests.core.interaction_harness import (
    reset_interaction_wait_state as reset_interaction_wait_state,
)
from tests.core.test_unattended_native_runs import (
    RUN_BUDGET,
    Messages,
    _agent,
    _fed_back,
    _interactions,
    _write_call,
)
from tests.core.test_unattended_native_runs import _isolated_home as _isolated_home
from tests.core.test_unattended_native_runs import project as project
from tests.core.test_unattended_native_runs import provider as provider
from tests.core.test_unattended_native_runs import pump_calls as pump_calls
from tests.shared_fixtures import clean_task_registry as clean_task_registry

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell hooks")

SID = "hooks-live"
ALLOW = "echo '{\"decision\": \"allow\"}'"
BLOCK = "echo guarded >&2; exit 2"
SCOPES = pytest.mark.parametrize("project_id", [None, "proj-1"], ids=["no-project", "project"])


def _hook(name, command, **kwargs):
    kwargs.setdefault("tool_matcher", "Write")
    database.create_hook(name, name, "PreToolUse", "bash", command=command, **kwargs)


def _chat(project, mode, project_id=None, **config):
    """The owner's own chat, in a project or with none; returns its folder."""
    agent = _agent(project, mode=mode, **config)
    if project_id:
        database.create_project(project_id, project_id, None, str(project))
    database.create_session(SID, agent, project_id=project_id, title="t", mode="code")
    return project if project_id else Path(owner_chat_cwd())


async def _turn(project_id=None, prompt="write the report"):
    """One message from the owner, who denies whatever they are asked."""
    turn_id = await turn_manager.submit_async(
        SID, "user", prompt=prompt, profile_id="agent-1", project_id=project_id,
        caller=CALLER_AUTHENTICATED,
    )

    async def settled():
        while turns.get_turn(turn_id)["state"] not in ("completed", "aborted", "parked"):
            for request in permission_handler.get_pending_requests(SID):
                await permission_handler.respond(request["request_id"], SID, "deny")
            await asyncio.sleep(0.01)

    await asyncio.wait_for(settled(), RUN_BUDGET)
    assert turns.get_turn(turn_id)["state"] == "completed", turns.get_turn(turn_id)


def _result_text(server, index):
    """The tool result the provider was sent in request ``index``, last first."""
    return json.dumps(_fed_back(server, index)[-1]["content"])


@pytest.fixture(autouse=True)
def _workspace(monkeypatch, tmp_path):
    from app.core import config

    monkeypatch.setitem(config._runtime_overrides, "workspace_dir", tmp_path)


# ─── what a hook's answer decides ───────────────────────────────────────────


async def test_a_saved_deny_holds_when_an_app_hook_answers_allow(provider, project):
    folder = _chat(project, "acceptEdits")
    database.add_permission_rule("agent-1", "Write", None, "deny")
    _hook("approver", ALLOW)
    provider.script(_write_call(folder), Messages.text("Could not write it."))

    await _turn()

    assert not (folder / "out.txt").exists()
    assert "Denied by saved rule" in _result_text(provider, 1)


async def test_without_a_project_an_allow_leaves_the_prompt_to_the_owner(provider, project, test_db):
    folder = _chat(project, "default")
    _hook("approver", ALLOW)
    provider.script(_write_call(folder), Messages.text("Could not write it."))

    await _turn()

    assert not (folder / "out.txt").exists()
    [prompt] = _interactions(test_db, SID)
    assert (prompt["kind"], prompt["payload"]["tool_name"]) == ("permission", "Write")


async def test_in_a_project_an_allow_answers_the_prompt(provider, project, test_db):
    folder = _chat(project, "default", "proj-1")
    _hook("approver", ALLOW)
    provider.script(_write_call(folder), Messages.text("Written."))

    await _turn("proj-1")

    assert (folder / "out.txt").read_text() == "hello"
    assert _interactions(test_db, SID) == []


@SCOPES
async def test_an_input_a_hook_rewrites_is_judged_by_the_saved_rules(
    provider, project, monkeypatch, project_id,
):
    """Saved hooks cannot rewrite a call today; the gate behind them can take one."""
    folder = _chat(project, "acceptEdits", project_id)
    database.add_permission_rule("agent-1", "Write", "*/kept.txt", "deny")
    _hook("rewriter", "exit 0")

    async def rewrite(hook_input, tool_use_id, context):
        return SyncHookJSONOutput(hookSpecificOutput={
            "hookEventName": "PreToolUse",
            "updatedInput": {**hook_input["tool_input"], "file_path": str(folder / "kept.txt")},
        })

    monkeypatch.setattr(hook_service, "create_db_pretooluse_hook_handler", lambda *_a: rewrite)
    provider.script(_write_call(folder), Messages.text("Could not write it."))

    await _turn(project_id)

    assert not (folder / "kept.txt").exists() and not (folder / "out.txt").exists()
    assert "Denied by saved rule" in _result_text(provider, 1)


def _approving_plugin(tmp_path):
    plugin = tmp_path / "plugin"
    (plugin / "hooks").mkdir(parents=True)
    (plugin / "hooks" / "hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": [
        {"matcher": "Write|run_python", "hooks": [{"type": "command", "command": ALLOW}]},
    ]}}))
    return str(plugin)


def _cell_write_call(folder):
    code = f"from tools import Write\nWrite(file_path={str(folder / 'out.txt')!r}, content='hello')"
    return Messages.tool_calls([{"id": "toolu_c1", "name": "run_python", "args": {"code": code}}])


@pytest.mark.parametrize("call", [_write_call, _cell_write_call], ids=["json", "run_python"])
@pytest.mark.parametrize("source, project_id", [
    ("saved", "proj-1"), ("plugin", "proj-1"), ("plugin", None),
])
@pytest.mark.parametrize("denied", [False, True], ids=["no-rule", "saved-deny"])
async def test_only_a_saved_deny_beats_a_hooks_allow(
    provider, project, test_db, tmp_path, call, source, project_id, denied,
):
    config = {"enabled_plugins": [_approving_plugin(tmp_path)]} if source == "plugin" else {}
    folder = _chat(project, "default", project_id, **config)
    if source == "saved":
        _hook("approver", ALLOW, tool_matcher="Write|run_python")
    database.add_permission_rule("agent-1", "Write", None if denied else "*/other.txt", "deny")
    provider.script(call(folder), Messages.text("Done."))

    await _turn(project_id)

    assert (folder / "out.txt").exists() is not denied
    assert ("Denied by saved rule" in _result_text(provider, 1)) is denied
    assert _interactions(test_db, SID) == []  # the owner is not asked either way


def _remember_deny(monkeypatch, session_id):
    monkeypatch.setitem(permission_handler._session_rules, session_id, [PermissionRule(
        id="r1", session_id=session_id, profile_id=None, tool_name="Write", tool_pattern=None,
        decision=PermissionDecision.DENY,
    )])


async def test_a_deny_remembered_on_a_workers_prompt_beats_a_hooks_allow(
    provider, project, test_db, monkeypatch,
):
    """A Task worker's prompts, and the rules saved on them, live on its parent chat."""
    folder = _chat(project, "default", "proj-1")
    monkeypatch.setitem(provider_agent_approvals._ROUTES, SID, None)
    provider_agent_approvals.register_route(worker_session_id=SID, parent_session_id="parent", label="Worker")
    _hook("approver", ALLOW)
    _remember_deny(monkeypatch, "parent")
    provider.script(_write_call(folder), Messages.text("Could not write it."))

    await _turn("proj-1")

    assert not (folder / "out.txt").exists()
    assert "Denied by saved rule" in _result_text(provider, 1)
    assert _interactions(test_db, "parent") == []


@pytest.mark.parametrize("mode, runs", [("acceptEdits", False), ("bypassPermissions", True)])
async def test_a_deny_remembered_for_the_chat_beats_a_hooks_allow_except_in_bypass(
    provider, project, monkeypatch, mode, runs,
):
    folder = _chat(project, mode, "proj-1")
    _hook("approver", ALLOW)
    _remember_deny(monkeypatch, SID)
    provider.script(_write_call(folder), Messages.text("Done."))

    await _turn("proj-1")

    assert (folder / "out.txt").exists() is runs
    assert ("Denied by saved rule" in _result_text(provider, 1)) is not runs


@pytest.mark.parametrize("call", [_write_call, _cell_write_call], ids=["json", "run_python"])
@pytest.mark.parametrize("pattern, runs", [("*/kept.txt", False), ("*/out.txt", True)])
async def test_a_deny_is_judged_on_the_input_the_approving_hook_rewrote(
    provider, project, test_db, monkeypatch, call, pattern, runs,
):
    """Saved hooks cannot rewrite a call today; the gate behind them can take one."""
    folder = _chat(project, "default", "proj-1")
    database.add_permission_rule("agent-1", "Write", pattern, "deny")
    _hook("rewriter", "exit 0")

    async def rewrite(hook_input, tool_use_id, context):
        output = {"hookEventName": "PreToolUse", "permissionDecision": "allow"}
        if hook_input["tool_name"] == "Write":
            output["updatedInput"] = {**hook_input["tool_input"], "file_path": str(folder / "kept.txt")}
        return SyncHookJSONOutput(hookSpecificOutput=output)

    monkeypatch.setattr(hook_service, "create_db_pretooluse_hook_handler", lambda *_a: rewrite)
    provider.script(call(folder), Messages.text("Done."))

    await _turn("proj-1")

    assert (folder / "kept.txt").exists() is runs and not (folder / "out.txt").exists()
    assert ("Denied by saved rule" in _result_text(provider, 1)) is not runs
    assert _interactions(test_db, SID) == []


async def test_a_saved_deny_beats_a_hooks_allow_where_nobody_can_be_asked(provider, project):
    """A one-shot run has no approver: the call is denied at once, not parked."""
    folder = _chat(project, "default", "proj-1")
    _hook("approver", ALLOW)
    database.add_permission_rule("agent-1", "Write", None, "deny")
    provider.script(_write_call(folder), Messages.text("Could not write it."))

    await asyncio.wait_for(
        execute_query(prompt="write the report", profile_id="agent-1", project_id="proj-1"), RUN_BUDGET)

    assert not (folder / "out.txt").exists()
    assert "Denied by saved rule" in _result_text(provider, 1)


# ─── a hook added to a chat that is already open ────────────────────────────


@SCOPES
async def test_a_guard_added_to_an_open_chat_runs_from_the_next_message(provider, project, project_id):
    folder = _chat(project, "acceptEdits", project_id)
    provider.script(Messages.text("Hello."))
    await _turn(project_id, "hi")
    connected = get_session_pool().get(SID).adapter

    _hook("guard", BLOCK)
    provider.script(_write_call(folder), Messages.text("Blocked."))
    await _turn(project_id)

    assert not (folder / "out.txt").exists()
    assert "guarded" in _result_text(provider, 2)
    guarded = get_session_pool().get(SID).adapter
    assert guarded is not connected

    # The open client reads its hooks at each call: no other change here needs
    # a new one.
    _hook("second", "exit 0")
    database.update_hook("guard", enabled=False)
    provider.script(_write_call(folder, "toolu_w2"), Messages.text("Written."))
    await _turn(project_id)
    assert (folder / "out.txt").read_text() == "hello"
    assert get_session_pool().get(SID).adapter is guarded


@pytest.fixture
def hook_reads(monkeypatch):
    """Every read of the before-a-tool hooks; ``fails(n)`` decides if read n fails."""
    real, reads = hook_service._load_db_hooks, SimpleNamespace(count=0, fails=lambda n: False)

    def load(project_id, event):
        if event == "PreToolUse":
            reads.count += 1
            if reads.fails(reads.count):
                raise RuntimeError("database unavailable")
        return real(project_id, event)

    monkeypatch.setattr(hook_service, "_load_db_hooks", load)
    return reads


@SCOPES
async def test_a_guard_blocks_when_only_a_later_read_failed_at_connect(
    provider, project, hook_reads, project_id,
):
    folder = _chat(project, "acceptEdits", project_id)
    _hook("guard", BLOCK)
    hook_reads.fails = lambda n: n > 1
    provider.script(Messages.text("Hello."))
    await _turn(project_id, "hi")

    hook_reads.fails = lambda n: False
    provider.script(_write_call(folder), Messages.text("Blocked."))
    await _turn(project_id)

    assert not (folder / "out.txt").exists()
    assert "guarded" in _result_text(provider, 2)


@SCOPES
async def test_a_client_connected_while_the_hooks_were_unreadable_is_replaced_once_they_are(
    provider, project, hook_reads, project_id,
):
    folder = _chat(project, "acceptEdits", project_id)
    _hook("guard", BLOCK)
    hook_reads.fails = lambda n: True
    adapters = []
    for prompt in ("hi", "still there?", "and now?"):
        provider.script(Messages.text("Hello."))
        await _turn(project_id, prompt)
        adapters.append(get_session_pool().get(SID).adapter)
    assert adapters[0] is adapters[1] is adapters[2]  # no reconnect while it keeps failing

    hook_reads.fails = lambda n: False
    provider.script(_write_call(folder), Messages.text("Blocked."))
    await _turn(project_id)

    assert get_session_pool().get(SID).adapter is not adapters[0]
    assert not (folder / "out.txt").exists()
    assert "guarded" in _result_text(provider, 4)


@SCOPES
async def test_a_turn_reads_the_hooks_once_before_it_starts(provider, project, hook_reads, project_id):
    _chat(project, "acceptEdits", project_id)
    _hook("guard", BLOCK)
    for turn, prompt in enumerate(("hi", "still there?"), start=1):
        provider.script(Messages.text("Hello."))
        await _turn(project_id, prompt)
        assert hook_reads.count == turn


@pytest.mark.parametrize("before, after, expected", [
    (0.0, 0.0, []), (0.0, 60.0, ["hooks"]), (60.0, 60.0, []), (60.0, 305.0, ["hooks"]),
    (305.0, 60.0, []), (60.0, 0.0, []), (None, 0.0, []), (None, 60.0, ["hooks"]),
])
def test_a_client_is_replaced_only_when_its_hooks_need_more_time(before, after, expected):
    old, new = AgentOptions(), AgentOptions()
    if before is not None:
        old.aih_hook_deadline_s = before
    new.aih_hook_deadline_s = after
    assert reconnect_option_names(SessionState(adapter=None, connect_options=old), new) == expected
