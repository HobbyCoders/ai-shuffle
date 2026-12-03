"""Offline stock-CLI contract: Claude Code's own Bash tool reports a failed
pipeline stage hidden behind the last one (``pytest | tail``).

Set FLUID_TEST_CLAUDE_BIN to opt in (the "delegated tool-output contract" CI
job does). No credentials: the isolated CLI runs real bash against a local
scripted provider. Fluid only sets BASH_ENV for the CLI it starts; these
tests catch a CLI that stops passing it to its shells, stops saving the
shell's functions into its snapshot, or stops running the command through a
plain ``eval``. The CLI saves functions only when the user has a shell
startup file, so each test writes an empty ``~/.bashrc`` first. They also check that the permission
policy, Fluid's hooks, the permission prompt, the event stream and the
model's own history saw only the command the model wrote, once.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

from fluid.engine.delegated import DelegatedLoop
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


def _loop(tmp_path, cli, port, *, permission_mode, policy_seen, hook_seen, store=None, session_id=None,
          extra_env=None):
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
             "SHELL": "/bin/sh", **(extra_env or {})},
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


def _bashrc():
    # The isolated HOME every test gets (tests/conftest.py).
    Path(os.environ["HOME"], ".bashrc").write_text("", encoding="utf-8")


async def _run(tmp_path, stock_cli, calls, *, extra_env=None, bashrc=True):
    if bashrc:
        _bashrc()
    provider = ScriptedProvider([tool_call(f"toolu_{i}", "Bash", command=c) for i, c in enumerate(calls)])
    server = await asyncio.start_server(provider.handle, "127.0.0.1", 0)
    policy_seen, hook_seen = [], []
    loop = _loop(tmp_path, stock_cli, server.sockets[0].getsockname()[1],
                 permission_mode="bypassPermissions", policy_seen=policy_seen, hook_seen=hook_seen,
                 extra_env=extra_env)
    try:
        await loop.submit(UserTurn(content="Run the checks."))
        await asyncio.wait_for(loop.wait_turn(), 40)
        _assert_seen_as_written(loop, provider, policy_seen, hook_seen, calls)
        results = _results(provider)
        return [results[f"toolu_{i}"] for i in range(len(calls))]
    finally:
        await loop.aclose()
        server.close()
        await server.wait_closed()


async def test_claude_code_bash_reports_the_hidden_stage(tmp_path, stock_cli):
    (text, failed), (text2, failed2) = await _run(tmp_path, stock_cli, [HIDDEN, SIGPIPE])
    assert failed, text
    assert "Exit code 3" in text and "1 failed" in text and NOTE in text
    assert not failed2 and "next" in text2 and "pipeline stage" not in text2


async def test_users_bash_env_and_a_nested_shell_level_still_report(tmp_path, stock_cli):
    user = tmp_path / "user env.sh"
    user.write_text("user_fn() { echo from-user; }\n", encoding="utf-8")
    check = "user_fn; bash -c 'type -t eval; echo \"$BASH_ENV\"' | cat"
    (text, failed), (text2, failed2) = await _run(
        tmp_path, stock_cli, [check, HIDDEN], extra_env={"BASH_ENV": str(user), "SHLVL": "2"})
    assert not failed and f"from-user\nbuiltin\n{user}" in text, text
    assert failed2 and NOTE in text2, text2


async def test_without_a_bashrc_nothing_changes(tmp_path, stock_cli):
    # No startup file: the CLI saves no functions, and the command runs as
    # it always has.
    (text, failed), = await _run(tmp_path, stock_cli, [HIDDEN], bashrc=False)
    assert not failed and "1 failed" in text and "pipeline stage" not in text


async def test_spawn_env_names_a_startup_file_only_for_bash(tmp_path):
    # Runs without the CLI: what one spawn adds to the CLI's environment.
    bash_dir = os.path.dirname(shutil.which("bash"))
    loop = DelegatedLoop(store=MemoryStore(), model="claude-sonnet-4-6", claude_cmd=["claude"],
                         cwd=str(tmp_path), registry=ToolRegistry())
    try:
        assert loop._pipeline_report_env({"SHELL": "/bin/zsh", "PATH": bash_dir}) == {}
        user = str(tmp_path / "user.sh")
        added = loop._pipeline_report_env({"SHELL": "/bin/sh", "PATH": bash_dir, "BASH_ENV": user})
        startup = Path(added["BASH_ENV"])
        assert startup.parent == Path(loop._tmpdir)
        text = startup.read_bytes().decode("utf-8")
        assert "\r" not in text and user in text
        # Handed its own file back (a respawn), it never sources itself.
        again = loop._pipeline_report_env({"SHELL": "/bin/sh", "PATH": bash_dir, **added})
        assert again == added and str(startup) not in startup.read_text(encoding="utf-8")
    finally:
        await loop.aclose()
    assert not startup.exists()


async def test_permission_prompt_shows_the_command_as_written(tmp_path, stock_cli):
    _bashrc()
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
        assert [(p.name, p.input.get("command")) for p in prompts] == [("Bash", HIDDEN)]
        assert failed and NOTE in text, text
        _assert_seen_as_written(loop, provider, policy_seen, hook_seen, [HIDDEN])
    finally:
        watcher.cancel()
        await loop.aclose()
        server.close()
        await server.wait_closed()
