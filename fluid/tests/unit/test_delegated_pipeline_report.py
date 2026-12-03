"""Offline stock-CLI contract: Claude Code's own Bash tool reports a pipeline
stage that failed behind a last stage that exited 0 (``pytest | tail``).

Set FLUID_TEST_CLAUDE_BIN to opt in (the "delegated tool-output contract" CI
job does, for each pinned CLI build). No credentials: the isolated CLI runs
real bash against a local scripted provider. Fluid only sets ``BASH_ENV`` for
the CLI it starts, only when the user has none and has the startup file that
makes the CLI save shell functions (``DelegatedLoop._pipeline_report_env``);
these tests catch a CLI that stops passing it to its snapshot shell, stops
saving shell functions into the snapshot, or stops running the command
through a plain top-level ``eval``. Each test writes an empty ``~/.bashrc``
first. Commands must read exactly as with the report off (the command runs
at the top level, never inside Fluid's function), with ``SHLVL`` set and
unset. They also check that the permission policy, Fluid's hooks, the
permission prompt, the event stream and the model's own history saw only the
command the model wrote, once.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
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
SIGPIPE = "seq 100000 | head -1"
SNAPSHOT_NAMED = "SNAPSHOT_FILE=report.json sh -c 'exit 3' | tail -1"
NOTE = "pipeline stage 1 of 2 exited 3; the last stage exited 0"
# Sol round 2: on the stock CLI this prints cleanup=<work>.
S4 = "declare -r dir=work; trap 'printf \"cleanup=<%s>\\n\" \"$dir\"' EXIT"
# Sol round 3: with its own stdin redirect the CLI leaves out its
# ``< /dev/null``, so the tool shell keeps its socket on stdin.
S4_OWN_REDIRECT = S4 + "; cat < /dev/null"
HIDDEN_OWN_REDIRECT = "sh -c 'exit 3' < /dev/null | cat"
ENV_CHECK = 'echo "[${BASH_ENV-}][${__FLUID_PIPELINE_REEXEC-}]"; type -t eval'
# Read the same with the report on and off.
AS_STOCK = [
    "nosuch-cmd-zz",
    "echo 'unterminated",
    S4,
    S4_OWN_REDIRECT,
    "nosuch-cmd-zz < /dev/null",
    ENV_CHECK,
    'echo "[${FUNCNAME[*]-}][$LINENO][$0][$-][$SHLVL]"; caller; echo "[$?]"',
    "return 3; echo after",
    'local x=1; echo "[$?]"',
    "printf '%s\\n' one two | cat; echo \"[$_]\"",
    "f() { echo in-f; }; f | cat; declare -F; alias; trap -p; shopt -p expand_aliases",
    "bash -c 'echo \"[${BASH_ENV-}]\"; type -t eval' | cat",
    "echo one\nnosuch-cmd-zz | cat\necho \"[$LINENO]\"",
]


def _results(provider: ScriptedProvider) -> dict[str, tuple[str, bool]]:
    blocks = [b for m in provider.requests[-1]["messages"]
              for b in (m["content"] if isinstance(m["content"], list) else []) if isinstance(b, dict)]
    out = {}
    for b in blocks:
        if b.get("type") == "tool_result":
            c = b["content"]
            text = c if isinstance(c, str) else "\n".join(x.get("text", "") for x in c)
            # Newer CLIs append a reminder (tokens left) after the output.
            text = re.split(r"\n*<system\W?reminder>", text)[0]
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
    # One call per response: in order, so a ``cd`` is seen by the next call.
    provider = ScriptedProvider([tool_call(f"toolu_{i}", "Bash", command=c) for i, c in enumerate(calls)],
                                one_per_turn=True)
    server = await asyncio.start_server(provider.handle, "127.0.0.1", 0)
    policy_seen, hook_seen = [], []
    loop = _loop(tmp_path, stock_cli, server.sockets[0].getsockname()[1],
                 permission_mode="bypassPermissions", policy_seen=policy_seen, hook_seen=hook_seen,
                 extra_env=extra_env)
    startup = None
    try:
        await loop.submit(UserTurn(content="Run the checks."))
        await asyncio.wait_for(loop.wait_turn(), 60)
        _assert_seen_as_written(loop, provider, policy_seen, hook_seen, calls)
        startup = Path(loop._tmpdir) / "bash-env.sh" if loop._tmpdir else None
        results = _results(provider)
        return [results[f"toolu_{i}"] for i in range(len(calls))]
    finally:
        await loop.aclose()
        server.close()
        await server.wait_closed()
        # The startup file goes with the loop.
        assert startup is None or not startup.exists()


@pytest.fixture(params=["1", None], ids=["shlvl-1", "shlvl-unset"])
def shlvl(request, monkeypatch):
    # The CLI's SHLVL decides whether its tool shells read BASH_ENV: with it
    # unset (as in a container) and a socket on stdin, bash takes them for a
    # remote shell and reads ~/.bashrc instead.
    if request.param is None:
        monkeypatch.delenv("SHLVL", raising=False)
    else:
        monkeypatch.setenv("SHLVL", request.param)
    return request.param


async def test_claude_code_bash_reports_the_hidden_stage(tmp_path, stock_cli, shlvl):
    (text, failed), (text2, failed2), (text3, failed3), (text4, failed4), (text5, failed5), (text6, failed6) = (
        await _run(tmp_path, stock_cli, [HIDDEN, SIGPIPE, SNAPSHOT_NAMED, S4, S4_OWN_REDIRECT, HIDDEN_OWN_REDIRECT]))
    assert failed, text
    assert "Exit code 3" in text and "1 failed" in text and NOTE in text, text
    assert not failed2 and text2.strip() == "1" and "pipeline stage" not in text2, text2
    # A command that sets SNAPSHOT_FILE itself is not taken for the CLI's
    # snapshot setup.
    assert failed3 and "Exit code 3" in text3 and NOTE in text3, text3
    # The command runs at the top level: its variables outlive it.
    assert not failed4 and text4.strip() == "cleanup=<work>", text4
    # The same with the command's own stdin redirect (no ``< /dev/null`` in
    # the CLI's line): still at the top level, and still reported.
    assert not failed5 and text5.strip() == "cleanup=<work>", text5
    assert failed6 and "Exit code 3" in text6 and NOTE in text6, text6


async def test_commands_read_as_on_the_stock_cli(tmp_path, stock_cli, shlvl, monkeypatch):
    # The same calls with the report off: every text and status is the same.
    on = await _run(tmp_path, stock_cli, [*AS_STOCK, HIDDEN])
    assert on[-1][1] and NOTE in on[-1][0], on[-1]
    monkeypatch.setattr(DelegatedLoop, "_pipeline_report_env", lambda self, env: {})
    off = await _run(tmp_path, stock_cli, AS_STOCK)
    assert on[:-1] == off
    by_command = dict(zip(AS_STOCK, off))
    assert re.fullmatch(r"(?:Exit code 127\n)?\S*bash: line \d+: nosuch-cmd-zz: command not found\s*",
                        by_command["nosuch-cmd-zz"][0]), by_command["nosuch-cmd-zz"]
    assert by_command[ENV_CHECK][0].strip() == "[][]\nbuiltin", by_command[ENV_CHECK]


async def test_a_cd_is_tracked(tmp_path, stock_cli, shlvl):
    (tmp_path / "sub").mkdir()
    calls = ["cd sub && echo in | cat", "pwd | cat", "cd .. && pwd",
             "cd sub && sh -c 'exit 3' | tail -1", "pwd", "cd sub && false", "pwd"]
    ((cd, _), (pwd, _), (back, _),
     (reported, reported_failed), (after_report, _), (_, plain_failed), (after_plain, _)) = await _run(
        tmp_path, stock_cli, calls)
    assert cd.strip() == "in"
    # The CLI's ``pwd -P`` after the ``eval`` still ran.
    assert pwd.strip() == str((tmp_path / "sub").resolve()), pwd
    assert back.strip() == str(tmp_path.resolve()), back
    # A reported failure is a failed command: the CLI keeps the directory it
    # had, exactly as after any other failed ``cd ... && ...``.
    assert reported_failed and NOTE in reported, reported
    assert plain_failed
    assert after_report.strip() == after_plain.strip() == str(tmp_path.resolve()), (after_report, after_plain)


async def test_a_users_bash_env_runs_as_before(tmp_path, stock_cli):
    # A CLI started with the user's own BASH_ENV gets nothing from Fluid:
    # bash reads the user's file itself, and no failure is reported.
    user = tmp_path / "user env.sh"
    user.write_text("user_fn() { echo from-user; }\n", encoding="utf-8")
    check = "user_fn; bash -c 'type -t eval; echo \"$BASH_ENV\"' | cat"
    (text, failed), (text2, failed2) = await _run(
        tmp_path, stock_cli, [check, HIDDEN], extra_env={"BASH_ENV": str(user), "SHLVL": "2"})
    assert not failed and f"from-user\nbuiltin\n{user}" in text, text
    assert not failed2 and "1 failed" in text2 and "pipeline stage" not in text2, text2


async def test_without_a_bashrc_nothing_changes(tmp_path, stock_cli, shlvl):
    # No startup file: the CLI saves no functions, so Fluid sets no BASH_ENV
    # (nothing would unset it in a tool shell that does not read it), and the
    # command runs as it always has.
    check = 'echo "benv=${BASH_ENV-unset}"; bash -c \'echo "child=${BASH_ENV-unset}"\''
    (text, failed), (text2, failed2) = await _run(tmp_path, stock_cli, [HIDDEN, check], bashrc=False)
    assert not failed and "1 failed" in text and "pipeline stage" not in text, text
    assert not failed2 and text2.strip() == "benv=unset\nchild=unset", text2


async def test_zsh_gets_no_startup_file(tmp_path, stock_cli):
    # A CLI told to run zsh gets the environment it had before.
    loop = DelegatedLoop(store=MemoryStore(), model="claude-sonnet-4-6", claude_cmd=[stock_cli],
                         cwd=str(tmp_path), registry=ToolRegistry())
    try:
        assert loop._pipeline_report_env({"CLAUDE_CODE_SHELL": "/bin/zsh", "PATH": os.environ["PATH"]}) == {}
    finally:
        await loop.aclose()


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
        await asyncio.wait_for(loop.wait_turn(), 60)
        text, failed = _results(provider)["toolu_hidden"]
        # Fluid allowed nothing on the model's behalf: the one prompt, for
        # the command as written.
        assert [(p.name, p.input.get("command")) for p in prompts] == [("Bash", HIDDEN)]
        assert failed and NOTE in text, text
        _assert_seen_as_written(loop, provider, policy_seen, hook_seen, [HIDDEN])
    finally:
        watcher.cancel()
        await loop.aclose()
        server.close()
        await server.wait_closed()


async def test_a_respawned_cli_on_the_same_session_still_reports(tmp_path, stock_cli):
    # A restart (resume) is a new CLI process: a new snapshot, a startup file
    # written again, never one that sources itself.
    _bashrc()
    store = MemoryStore()
    sid = (await store.create_session()).session_id
    for turn in range(2):
        provider = ScriptedProvider([tool_call(f"toolu_{turn}", "Bash", command=HIDDEN)])
        server = await asyncio.start_server(provider.handle, "127.0.0.1", 0)
        policy_seen, hook_seen = [], []
        loop = _loop(tmp_path, stock_cli, server.sockets[0].getsockname()[1],
                     permission_mode="bypassPermissions", policy_seen=policy_seen, hook_seen=hook_seen,
                     store=store, session_id=sid)
        try:
            await loop.submit(UserTurn(content=f"Run the check again ({turn})."))
            await asyncio.wait_for(loop.wait_turn(), 60)
            text, failed = _results(provider)[f"toolu_{turn}"]
            assert failed and NOTE in text, (turn, text)
        finally:
            await loop.aclose()
            server.close()
            await server.wait_closed()
