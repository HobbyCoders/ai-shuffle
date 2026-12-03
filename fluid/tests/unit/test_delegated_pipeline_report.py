"""Offline stock-CLI contract: Claude Code's own Bash tool reports a failed
pipeline stage hidden behind the last one (``pytest | tail``).

Set FLUID_TEST_CLAUDE_BIN to opt in (the "delegated tool-output contract" CI
job does). No credentials: the isolated CLI runs real bash against a local
scripted provider. Asserts that the command the CLI ran carried the check
(its note reaches the model) while the permission policy, Fluid's hooks, the
permission prompt, the event stream and the model's own history saw only the
command the model wrote.
"""
from __future__ import annotations

import asyncio
import json
import shutil
import sys

import pytest

from fluid.engine.delegated import DelegatedLoop, _version_at_least
from fluid.events.model import ErrorEvent, PermissionRequest, ToolResult, ToolUse
from fluid.events.ops import RespondPermission, UserTurn
from fluid.hooks.bus import POST_TOOL_USE, PRE_TOOL_USE, HookBus
from fluid.store.base import MemoryStore
from fluid.tools.registry import ToolRegistry
from tests.unit.test_delegated_tool_markers import ScriptedProvider, stock_cli, tool_call  # noqa: F401

pytestmark = pytest.mark.skipif(sys.platform == "win32" or shutil.which("bash") is None,
                                reason="needs bash on a POSIX host")

HIDDEN = "sh -c 'echo 1 failed; exit 3' | tail -5"
SIGPIPE = "seq 1 200000 | head -1 && echo next"
NOTE = "pipeline stage 1 of 2 exited 3; the last stage exited 0"
# The first CLI release these tests found with the ``tool.run`` hook event
# (2.1.314 does not have it). On an older CLI the reporting plugin does not
# load, and every command must run exactly as before.
TOOL_RUN_SEEN_FROM = "2.1.332"


def _unreported(loop) -> bool:
    """True when this CLI cannot report, which only an older CLI may do."""
    if loop._pipeline_ready:
        return False
    assert not _version_at_least(loop.cli_version, TOOL_RUN_SEEN_FROM), loop.cli_version
    return True


def _results(provider: ScriptedProvider) -> dict[str, tuple[str, bool]]:
    blocks = [b for m in provider.requests[-1]["messages"]
              for b in (m["content"] if isinstance(m["content"], list) else []) if isinstance(b, dict)]
    out = {}
    for b in blocks:
        if b.get("type") == "tool_result":
            c = b["content"]
            text = c if isinstance(c, str) else "\n".join(x.get("text", "") for x in c)
            out[b["tool_use_id"]] = (text, bool(b.get("is_error")))
    return out


def _history_commands(provider: ScriptedProvider) -> list[str]:
    return [b["input"].get("command") for m in provider.requests[-1]["messages"]
            if m["role"] == "assistant" and isinstance(m["content"], list)
            for b in m["content"] if isinstance(b, dict) and b.get("type") == "tool_use"]


def _loop(tmp_path, cli, port, *, permission_mode, policy_seen, hook_seen, store=None, session_id=None):
    hooks = HookBus()

    async def pre(event, payload):
        hook_seen.append(("pre", payload["input"].get("command")))

    async def post(event, payload):
        hook_seen.append(("post", payload["input"].get("command")))

    hooks.on(PRE_TOOL_USE, pre)
    hooks.on(POST_TOOL_USE, post)

    def policy(name, tool_input):
        policy_seen.append((name, tool_input.get("command")))
        return None

    return DelegatedLoop(
        store=store or MemoryStore(), session_id=session_id, model="claude-sonnet-4-6", claude_cmd=[cli],
        cwd=str(tmp_path), permission_mode=permission_mode, hooks=hooks, tool_policy=policy,
        setting_sources=(), claude_mod=True, claude_mod_compaction=False, registry=ToolRegistry(),
        env={"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}", "ANTHROPIC_API_KEY": "fixture-only",
             "CLAUDE_CONFIG_DIR": str(tmp_path / "config"), "DISABLE_AUTOUPDATER": "1",
             "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_TELEMETRY": "1",
             "DISABLE_ERROR_REPORTING": "1", "ENABLE_TOOL_SEARCH": "false",
             # Claude Code finds bash itself when $SHELL is not bash.
             "SHELL": "/bin/sh"},
    )


def _assert_seen_as_written(loop, provider, policy_seen, hook_seen, commands):
    events = loop.bus.log(loop.session_id)
    assert not [e for e in events if isinstance(e, ErrorEvent)]
    # Every judge and every display saw the command the model wrote, once.
    assert sorted(c for n, c in policy_seen if n == "Bash") == sorted(commands)
    assert sorted(c for k, c in hook_seen if k == "pre") == sorted(commands)
    assert sorted(c for k, c in hook_seen if k == "post") == sorted(commands)
    shown = [e.input.get("command") for e in events if isinstance(e, ToolUse) and e.name == "Bash"]
    assert sorted(shown) == sorted(commands)
    assert sorted(_history_commands(provider)) == sorted(commands)
    assert len([e for e in events if isinstance(e, ToolResult) and e.name == "Bash"]) == len(commands)
    everything = json.dumps([policy_seen, hook_seen, shown, _history_commands(provider)])
    assert "__fluid" not in everything


async def test_claude_code_bash_reports_the_hidden_stage(tmp_path, stock_cli):
    provider = ScriptedProvider([tool_call("toolu_hidden", "Bash", command=HIDDEN),
                                 tool_call("toolu_sigpipe", "Bash", command=SIGPIPE)])
    server = await asyncio.start_server(provider.handle, "127.0.0.1", 0)
    policy_seen, hook_seen = [], []
    loop = _loop(tmp_path, stock_cli, server.sockets[0].getsockname()[1],
                 permission_mode="bypassPermissions", policy_seen=policy_seen, hook_seen=hook_seen)
    try:
        await loop.submit(UserTurn(content="Run the checks."))
        await asyncio.wait_for(loop.wait_turn(), 40)
        results = _results(provider)
        text, failed = results["toolu_hidden"]
        if _unreported(loop):
            assert not failed and NOTE not in text
            _assert_seen_as_written(loop, provider, policy_seen, hook_seen, [HIDDEN, SIGPIPE])
            return
        assert failed, text
        assert "1 failed" in text and NOTE in text
        text, failed = results["toolu_sigpipe"]
        assert not failed and "next" in text and "pipeline stage" not in text
        _assert_seen_as_written(loop, provider, policy_seen, hook_seen, [HIDDEN, SIGPIPE])
    finally:
        await loop.aclose()
        server.close()
        await server.wait_closed()


async def test_permission_prompt_shows_the_command_as_written(tmp_path, stock_cli):
    provider = ScriptedProvider([tool_call("toolu_hidden", "Bash", command=HIDDEN)])
    server = await asyncio.start_server(provider.handle, "127.0.0.1", 0)
    policy_seen, hook_seen = [], []
    store = MemoryStore()
    sid = (await store.create_session()).session_id
    loop = _loop(tmp_path, stock_cli, server.sockets[0].getsockname()[1], permission_mode="default",
                 policy_seen=policy_seen, hook_seen=hook_seen, store=store, session_id=sid)
    prompts = []

    async def responder() -> None:
        async for e in loop.bus.subscribe(sid):
            if isinstance(e, PermissionRequest):
                prompts.append(e)
                await loop.submit(RespondPermission(request_id=e.request_id, decision="allow"))

    watcher = asyncio.create_task(responder())
    try:
        await loop.submit(UserTurn(content="Run the check."))
        await asyncio.wait_for(loop.wait_turn(), 40)
        text, failed = _results(provider)["toolu_hidden"]
        # One prompt, for the command the model wrote; the re-issue that
        # carries the check is not asked about again.
        assert [(p.name, p.input.get("command")) for p in prompts] == [("Bash", HIDDEN)]
        if _unreported(loop):
            assert not failed and NOTE not in text
            _assert_seen_as_written(loop, provider, policy_seen, hook_seen, [HIDDEN])
            return
        assert failed and NOTE in text, text
        _assert_seen_as_written(loop, provider, policy_seen, hook_seen, [HIDDEN])
    finally:
        watcher.cancel()
        await loop.aclose()
        server.close()
        await server.wait_closed()
