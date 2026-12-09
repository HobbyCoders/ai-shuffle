"""Merging the app-config tools changed no permission (security-critical).

Each old tool became one action of a merged tool (``app.mcp.tool_aliases``).
Every place that decides a tool call by name now decides a merged call as the
old tool of its action, so a rule, list, hook matcher or "allow always" written
against either spelling applies to exactly the same operation, and the risk
of each action is its old tool's. Read (``list``), write (``create``) and
delete (``delete``) are covered on the native leg (a real ``NativeLoop``
turn, fluid's permission engine and rules, the code-mode host bridge) and on
the delegated leg (the bundled bridge, ACP ``CallTool``, the CLI grants and
auto-allow, the PreToolUse policy, and the Claude settings rules that name an
old tool).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

import app.core.provider.harness_adapter as ha
from app.core.agent_types import PermissionResultAllow, PermissionResultDeny
from app.core.provider.fluid_tool_bridge import register_recorded_sdk_servers
from app.core.provider.types import SessionOptions
from app.mcp import tool_aliases
from app.mcp.app_config_sdk import create_app_config_server
from fluid.engine.delegated import DelegatedLoop
from fluid.engine.native import NativeLoop
from fluid.events import ToolResult, UserTurn
from fluid.permissions.engine import PermissionEngine
from fluid.permissions.rules import Rule
from fluid.providers.base import ProviderCaps, ProviderRequest, StreamChunk
from fluid.store.base import MemoryStore
from fluid.tools import aliases
from fluid.tools.registry import ToolCtx, ToolRegistry

P = "mcp__app-config__"
CLI = "mcp__fluid_bundled__"
HOOKS = P + "hooks"
READ = {"action": "list"}
WRITE = {"action": "create", "name": "n", "event": "Stop", "hook_type": "webhook", "url": "https://example.test"}
DELETE = {"action": "delete", "hook_id": "h-1", "confirm": True}
# (merged input, the old tool it was, the old tool's input)
CASES = [
    pytest.param(READ, P + "listHooks", {}, id="read"),
    pytest.param(WRITE, P + "createHook", {k: v for k, v in WRITE.items() if k != "action"}, id="write"),
    pytest.param(DELETE, P + "deleteHook", {"hook_id": "h-1", "confirm": True}, id="delete"),
]


def _registry(tmp_path) -> ToolRegistry:
    """The family registered as every session registers it."""
    registry = ToolRegistry()
    server = create_app_config_server(is_admin=True, project_dir=str(tmp_path))
    register_recorded_sdk_servers(registry, {"app-config": server})
    return registry


def _legacy_input(alias: aliases.ActionAlias) -> dict[str, Any]:
    return {"action": alias.legacy_action} if alias.legacy_action else {}


# ── risk and approval: each action is its old tool, for every alias ──────────


@pytest.mark.parametrize("policy", ["never_ask", "on_write", "always_ask"])
def test_every_action_is_approved_as_its_old_tool_was(tmp_path, policy):
    registry = _registry(tmp_path)
    engine = PermissionEngine(policy)
    for alias in tool_aliases.APP_CONFIG_ALIASES:
        old = registry.get(alias.legacy)
        new = registry.get(alias.tool)
        legacy_input = _legacy_input(alias)
        assert old.effective_risk(legacy_input) == new.effective_risk({"action": alias.action}), alias
        assert engine.evaluate(old, legacy_input) == engine.evaluate(
            new, {"action": alias.action}
        ), alias
    # Reads stay reads, writes writes, deletes destructive.
    hooks = registry.get(HOOKS)
    assert [hooks.effective_risk(a) for a in (READ, WRITE, DELETE)] == ["safe", "write", "destructive"]
    # A call whose action is unknown keeps the tool's ceiling (refused by it).
    assert hooks.effective_risk({"action": "nope"}) == "destructive"


@pytest.mark.parametrize("merged,old,old_input", CASES)
def test_background_levels_follow_the_old_tool(tmp_path, merged, old, old_input):
    from app.core.background_permissions import HIGH, LOW, declared, level

    scope = {"session_id": "s", "home_session_id": "h", "roots": [str(tmp_path)], "cwd": str(tmp_path)}
    assert level(HOOKS, merged, scope) == level(old, old_input, scope)
    assert level(CLI + HOOKS, merged, scope) == level(CLI + old, old_input, scope)
    assert level(HOOKS, merged, scope) == (LOW if merged is READ else HIGH)
    assert level(HOOKS, {"action": "nope"}, scope) == HIGH
    assert declared(HOOKS)


# ── fluid rules and "allow always" (native and the bridge's engine) ──────────


@pytest.mark.parametrize("merged,old,old_input", CASES)
def test_a_rule_on_either_name_decides_the_same_action(tmp_path, merged, old, old_input):
    registry = _registry(tmp_path)
    hooks, legacy = registry.get(HOOKS), registry.get(old)
    other = READ if merged is not READ else DELETE
    # Deny written against the old name refuses the new action, and only it.
    engine = PermissionEngine("never_ask", [Rule(tool=old, decision="deny")])
    assert engine.evaluate(hooks, merged) == "deny"
    assert engine.evaluate(hooks, other) == "allow"
    # Deny written against the new name refuses the old name.
    engine = PermissionEngine("never_ask", [Rule(tool=HOOKS, decision="deny")])
    assert engine.evaluate(legacy, old_input) == "deny"
    # Allow on the old name pre-approves exactly that action under Ask.
    engine = PermissionEngine("always_ask", [Rule(tool=old, decision="allow")])
    assert engine.evaluate(hooks, merged) == "allow"
    assert engine.evaluate(hooks, other) == "ask"


def test_allow_always_covers_one_action_in_either_spelling(tmp_path):
    registry = _registry(tmp_path)
    hooks, create, delete = (registry.get(P + n) for n in ("hooks", "createHook", "deleteHook"))
    engine = PermissionEngine("always_ask")
    engine.allow_always(HOOKS, hooks.scope_of(WRITE))
    assert engine.evaluate(hooks, WRITE) == "allow"
    assert engine.evaluate(create, {}) == "allow"
    assert engine.evaluate(hooks, DELETE) == "ask"
    assert engine.evaluate(delete, {}) == "ask"
    engine = PermissionEngine("always_ask")
    engine.allow_always(P + "deleteHook", None)
    assert engine.evaluate(hooks, DELETE) == "allow"
    assert engine.evaluate(hooks, READ) == "ask"


# ── native leg: a real NativeLoop turn ───────────────────────────────────────


class _Provider:
    name = "anthropic"
    caps = ProviderCaps()

    def __init__(self, calls: list[tuple[str, dict[str, Any]]]) -> None:
        self.scripts = [_tool_call(f"t{i}", n, a) for i, (n, a) in enumerate(calls)] + [_text()]
        self.calls = 0

    async def stream(self, request: ProviderRequest) -> AsyncIterator[StreamChunk]:
        script = self.scripts[min(self.calls, len(self.scripts) - 1)]
        self.calls += 1
        for chunk in script:
            yield chunk


def _text() -> list[StreamChunk]:
    return [
        StreamChunk("message_start", {"usage": {"input_tokens": 1}}),
        StreamChunk("block_start", {"index": 0, "block_type": "text"}),
        StreamChunk("text_delta", {"index": 0, "text": "done"}),
        StreamChunk("block_stop", {"index": 0}),
        StreamChunk("usage", {"usage": {"output_tokens": 1}, "stop_reason": "end_turn"}),
        StreamChunk("message_stop", {}),
    ]


def _tool_call(tuid: str, name: str, args: dict[str, Any]) -> list[StreamChunk]:
    return [
        StreamChunk("message_start", {"usage": {"input_tokens": 1}}),
        StreamChunk("block_start",
                    {"index": 0, "block_type": "tool_use", "tool_name": name, "tool_use_id": tuid}),
        StreamChunk("tool_args_delta", {"index": 0, "partial_json": json.dumps(args)}),
        StreamChunk("block_stop", {"index": 0}),
        StreamChunk("usage", {"usage": {"output_tokens": 1}, "stop_reason": "tool_use"}),
        StreamChunk("message_stop", {}),
    ]


async def _native_turn(tmp_path, calls, **kw) -> list[ToolResult]:
    store = MemoryStore()
    sid = (await store.create_session()).session_id
    loop = NativeLoop(
        provider=_Provider(calls), store=store, model="m", session_id=sid,
        registry=_registry(tmp_path), permissions=PermissionEngine("never_ask"), **kw,
    )
    try:
        await loop.submit(UserTurn(content="go"))
        await loop.wait_turn()
        return [e for e in loop.bus.log(sid) if isinstance(e, ToolResult)]
    finally:
        await loop.aclose()


BLOCKED = "not available in this session"


@pytest.mark.asyncio
async def test_native_a_blocked_old_name_blocks_that_action_of_the_new_tool(tmp_path, mock_db):
    results = await _native_turn(
        tmp_path, [(HOOKS, DELETE), (HOOKS, WRITE), (HOOKS, READ)],
        disallowed_tools=[P + "deleteHook"],
    )
    assert [BLOCKED in r.output for r in results] == [True, False, False]


@pytest.mark.asyncio
async def test_native_a_blocked_new_name_blocks_every_old_name(tmp_path, mock_db):
    results = await _native_turn(
        tmp_path, [(P + "deleteHook", {"hook_id": "h-1", "confirm": True}), (P + "listHooks", {})],
        disallowed_tools=[HOOKS],
    )
    assert [BLOCKED in r.output for r in results] == [True, True]


@pytest.mark.asyncio
async def test_native_an_allow_list_of_old_names_runs_only_those_actions(tmp_path, mock_db):
    results = await _native_turn(
        tmp_path, [(HOOKS, READ), (HOOKS, WRITE), (HOOKS, DELETE), (P + "listHooks", {})],
        allowed_tools=[P + "listHooks"],
    )
    assert [BLOCKED in r.output for r in results] == [False, True, True, False]


@pytest.mark.asyncio
async def test_native_code_mode_host_calls_gate_per_action(tmp_path, mock_db):
    from fluid.codemode.bridge import HostBridge

    registry = _registry(tmp_path)
    bridge = HostBridge(
        registry, PermissionEngine("never_ask"), ctx=ToolCtx(cwd=str(tmp_path)),
        tool_filter=lambda n: aliases.surface_permits(n, None, lambda x: x == P + "deleteHook"),
    )
    denied = await bridge.on_host_call(HOOKS, DELETE)
    allowed = await bridge.on_host_call(HOOKS, READ)
    assert denied.error and BLOCKED in denied.error
    assert not (allowed.error or "").startswith("tool not available")


# ── delegated leg: the bundled bridge, ACP CallTool, grants, policies ────────


def _bridge_filter(options: SessionOptions, registry: ToolRegistry):
    blocked = ha._delegated_disallowed(options, registry)
    surface = ha._delegated_allowed(options)
    return lambda n: ha._bridged_tool_permitted(n, surface, blocked)


async def _bridge_call(tmp_path, registry, tool_filter, name, args, *, acp=False):
    from fluid.tools.mcp.bundled_server import _answer

    req = (
        {"op": "call", "name": "CallTool", "arguments": {"name": name, "input": args}}
        if acp else {"op": "call", "name": name, "arguments": args}
    )
    return await _answer(
        registry, ToolCtx(cwd=str(tmp_path)), req, tool_filter=tool_filter,
        permissions=PermissionEngine("never_ask"),
        call_through=(lambda n: True) if acp else None,
    )


def _refused(reply: dict[str, Any]) -> bool:
    return "not available" in str(reply.get("text", ""))


@pytest.mark.asyncio
@pytest.mark.parametrize("acp", [False, True], ids=["claude-cli", "acp-calltool"])
async def test_delegated_a_blocked_old_name_blocks_that_action(tmp_path, mock_db, acp):
    registry = _registry(tmp_path)
    options = SessionOptions(model="m", cwd=str(tmp_path), disallowed_tools=[P + "deleteHook"])
    permit = _bridge_filter(options, registry)
    assert _refused(await _bridge_call(tmp_path, registry, permit, HOOKS, DELETE, acp=acp))
    assert not _refused(await _bridge_call(tmp_path, registry, permit, HOOKS, READ, acp=acp))
    assert not _refused(await _bridge_call(tmp_path, registry, permit, HOOKS, WRITE, acp=acp))
    # The reverse: blocking the new tool blocks its old names.
    options = SessionOptions(model="m", cwd=str(tmp_path), disallowed_tools=[HOOKS])
    permit = _bridge_filter(options, registry)
    assert _refused(await _bridge_call(tmp_path, registry, permit, P + "listHooks", {}, acp=acp))


@pytest.mark.asyncio
async def test_acp_calltool_runs_an_old_name(tmp_path, mock_db):
    registry = _registry(tmp_path)
    old = await _bridge_call(tmp_path, registry, None, P + "getConfigCapabilities", {}, acp=True)
    new = await _bridge_call(tmp_path, registry, None, P + "config", {"action": "capabilities"}, acp=True)
    assert not _refused(old) and old.get("text") == new.get("text")
    assert '"success": false' not in str(new.get("text"))


def test_delegated_grants_are_per_action(tmp_path):
    options = SessionOptions(
        model="m", cwd=str(tmp_path), permission_mode="default",
        mcp_servers={"app-config": {"type": "sdk", "name": "app-config", "instance": object()}},
        allowed_tools=[HOOKS, P + "createHook", P + "listProfiles"],
    )
    grants = [g for g in ha._delegated_permission_grants(options) or () if "app-config" in g]
    # The reads of the merged tool, as the old names were granted; never the
    # merged tool itself (that would pre-approve delete) nor a write.
    assert grants == [CLI + P + "listHooks", CLI + P + "getHook", CLI + P + "listProfiles"]


@pytest.mark.parametrize("merged,old,old_input", CASES)
def test_delegated_cli_prompt_is_auto_allowed_only_for_a_granted_action(merged, old, old_input):
    loop = SimpleNamespace(
        _always_allowed={}, permission_grants=[CLI + P + "listHooks", CLI + P + "getHook"],
        _registry_spec=lambda n: None,
    )
    allowed = DelegatedLoop._session_allows(loop, CLI + HOOKS, merged)
    assert allowed is (merged is READ)
    # "Allow always" given for the old tool covers that action only.
    loop = SimpleNamespace(_always_allowed={CLI + old: None}, permission_grants=[], _registry_spec=lambda n: None)
    assert DelegatedLoop._session_allows(loop, CLI + HOOKS, merged) is True
    other = DELETE if merged is not DELETE else READ
    assert DelegatedLoop._session_allows(loop, CLI + HOOKS, other) is False


def test_delegated_argv_never_grants_an_old_name_the_cli_cannot_see():
    loop = DelegatedLoop(store=MemoryStore(), model="m", permission_grants=[CLI + P + "listHooks", "Grep"])
    argv = loop._build_argv()
    assert argv[argv.index("--allowed-tools") + 1] == "Grep"


def test_delegated_pretooluse_policy_refuses_a_blocked_old_names_action(tmp_path):
    options = SessionOptions(model="m", cwd=str(tmp_path), disallowed_tools=[P + "deleteHook"])
    registry = _registry(tmp_path)
    policy = ha._delegated_tool_policy(options, None, ha._delegated_disallowed(options, registry))
    assert policy(CLI + HOOKS, DELETE)
    assert policy(CLI + HOOKS, READ) is None
    assert policy(CLI + HOOKS, WRITE) is None


# ── delegated leg: Claude settings rules naming an old tool ──────────────────


def _settings(path, deny=(), ask=()):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"permissions": {"deny": list(deny), "ask": list(ask)}}))


def _guarded(tmp_path, *, sources=None, approver=None):
    adapter = ha.HarnessAdapter()
    adapter._cli_config_dir = tmp_path / "cli-home"
    adapter._can_use_tool = approver
    registry = _registry(tmp_path)
    options = SessionOptions(model="m", cwd=str(tmp_path / "project"), setting_sources=sources)
    adapter._guard_settings_old_names(registry, options)
    return registry


async def _run(registry, tmp_path, args):
    return await registry.dispatch(HOOKS, args, ToolCtx(cwd=str(tmp_path)))


@pytest.mark.asyncio
@pytest.mark.parametrize("rule", [CLI + P + "deleteHook", P + "deleteHook", CLI + "mcp__app-config__delete*"])
async def test_a_claude_settings_deny_on_an_old_name_refuses_that_action(tmp_path, mock_db, rule):
    _settings(tmp_path / "cli-home" / "settings.json", deny=[rule])
    registry = _guarded(tmp_path)
    refused = await _run(registry, tmp_path, DELETE)
    assert refused.is_error and f"`{rule}`" in refused.text and "user settings" in refused.text
    assert "hooks action=delete" in refused.text
    listed = await _run(registry, tmp_path, READ)
    assert not listed.is_error


@pytest.mark.asyncio
async def test_project_and_local_settings_count_and_setting_sources_are_honoured(tmp_path, mock_db):
    _settings(tmp_path / "project" / ".claude" / "settings.local.json", deny=[P + "deleteHook"])
    assert (await _run(_guarded(tmp_path), tmp_path, DELETE)).is_error
    # A session that does not load local settings is not bound by them.
    assert not (await _run(_guarded(tmp_path, sources=["user", "project"]), tmp_path, DELETE)).text.startswith("Denied by")


@pytest.mark.asyncio
async def test_a_rule_that_also_names_the_new_tool_is_left_to_the_cli(tmp_path, mock_db):
    # The CLI already applies this one to the merged tool it is shown.
    _settings(tmp_path / "cli-home" / "settings.json", deny=[CLI + "mcp__app-config__*"])
    outcome = await _run(_guarded(tmp_path), tmp_path, DELETE)
    assert not outcome.text.startswith("Denied by")


@pytest.mark.asyncio
async def test_a_claude_settings_ask_on_an_old_name_goes_to_the_app_approver(tmp_path, mock_db):
    _settings(tmp_path / "cli-home" / "settings.json", ask=[CLI + P + "createHook"])
    asked: list[tuple[str, dict]] = []

    async def deny(name, tool_input, context):
        asked.append((name, tool_input))
        return PermissionResultDeny(message="Denied: not now.")

    registry = _guarded(tmp_path, approver=deny)
    refused = await _run(registry, tmp_path, WRITE)
    assert refused.is_error and refused.text == "Denied: not now."
    assert asked == [(HOOKS, WRITE)]
    assert not (await _run(registry, tmp_path, READ)).is_error
    assert len(asked) == 1  # a read is not asked about

    async def allow(name, tool_input, context):
        return PermissionResultAllow()

    approved = await _run(_guarded(tmp_path, approver=allow), tmp_path, WRITE)
    assert not approved.text.startswith("Denied")
    # Nobody attached to approve: denied, never run.
    unattended = await _run(_guarded(tmp_path), tmp_path, WRITE)
    assert unattended.is_error and "ask rule" in unattended.text


# ── app-side name checks ─────────────────────────────────────────────────────


@pytest.mark.parametrize("merged,old,old_input", CASES)
def test_profile_lists_judge_the_action_as_its_old_tool(merged, old, old_input):
    from app.core.tool_access import call_allowed, call_denied, surface_names, tool_offered

    other = DELETE if merged is not DELETE else READ
    assert call_denied(HOOKS, merged, [old]) and not call_denied(HOOKS, other, [old])
    assert call_denied(old, old_input, [HOOKS])
    assert call_allowed(HOOKS, merged, [old]) and not call_allowed(HOOKS, other, [old])
    # A list naming one old tool still offers the merged tool, for that action.
    assert tool_offered(HOOKS, [old], None)
    assert surface_names(HOOKS, [old]) == [old]
    # Hidden only when every old name (or the merged tool) is blocked.
    assert tool_offered(HOOKS, None, [old])
    assert not tool_offered(HOOKS, None, list(aliases.legacy_of(HOOKS)))


@pytest.mark.parametrize("merged,old,old_input", CASES)
def test_saved_app_rules_and_remembered_answers_are_per_action(merged, old, old_input):
    from app.core.permission_handler import PermissionDecision, PermissionRule, remembered_tool_name

    other = DELETE if merged is not DELETE else READ
    rule = PermissionRule(id="r", session_id=None, profile_id=None, tool_name=old,
                          tool_pattern=None, decision=PermissionDecision.DENY)
    assert rule.matches(HOOKS, merged) and not rule.matches(HOOKS, other)
    rule = PermissionRule(id="r", session_id=None, profile_id=None, tool_name=HOOKS,
                          tool_pattern=None, decision=PermissionDecision.DENY)
    assert rule.matches(old, old_input)
    # "Always allow" on a merged call is saved under the old tool of its action.
    assert remembered_tool_name({"tool_name": HOOKS, "tool_input": merged}) == old
    assert remembered_tool_name({"tool_name": CLI + HOOKS, "tool_input": merged}) == CLI + old


@pytest.mark.parametrize("merged,old,old_input", CASES)
def test_hook_matchers_on_either_name_select_the_same_action(merged, old, old_input):
    from app.core.hook_executor import tool_matcher_matches
    from fluid.hooks.command import CommandHook

    other = DELETE if merged is not DELETE else READ
    hook = CommandHook(event="PreToolUse", command="true", matcher=old)
    assert hook.matches_call(HOOKS, merged) and not hook.matches_call(HOOKS, other)
    assert CommandHook(event="PreToolUse", command="true", matcher=HOOKS).matches_call(old, old_input)
    assert tool_matcher_matches(old, HOOKS, tool_input=merged)
    assert not tool_matcher_matches(old, HOOKS, tool_input=other)
    assert tool_matcher_matches(HOOKS, old, tool_input=old_input)
