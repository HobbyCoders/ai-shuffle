"""A failed pipeline stage hidden behind the last one is reported, not changed.

``pytest | tail -20`` exits 0 when the tests failed: without pipefail the shell
reports only the last stage. These run real shells (bash, and dash where it is
installed); nothing mocks a status.
"""
from __future__ import annotations

import io
import shutil
import subprocess

import pytest

from fluid.tools import shell
from fluid.tools.builtins import bash as bash_tool
from fluid.tools.registry import ToolCtx
from fluid.tools.shell import ShellInfo

BASH = shutil.which("bash")
DASH = shutil.which("dash")
pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash")


def bash_info() -> ShellInfo:
    return ShellInfo(name="posix", path=BASH, argv_prefix=(BASH, "-c"))


@pytest.fixture
def on_bash(monkeypatch):
    """The Bash tool and every other caller resolve to bash, whatever $SHELL is."""
    info = bash_info()
    monkeypatch.setattr(shell, "resolve_shell", lambda: info)
    monkeypatch.setattr(bash_tool, "resolve_shell", lambda: info)
    return info


async def run_tool(command: str, cwd) -> tuple[bool, str]:
    out = await bash_tool.handler({"command": command}, ToolCtx(cwd=str(cwd)))
    return out.is_error, out.text


def run_argv(argv: list[str], cwd) -> subprocess.CompletedProcess:
    return subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True, timeout=30,
                          stdin=subprocess.DEVNULL, check=False)


NOTE = "pipeline stage"


# ── Required behaviour through the real Bash tool ──

async def test_failed_first_stage_behind_tail_is_a_failure(on_bash, tmp_path):
    failed, text = await run_tool("sh -c 'exit 3' | tail -5", tmp_path)
    assert failed
    assert "pipeline stage 1 of 2 exited 3; the last stage exited 0" in text
    assert "[exit code 3]" in text


async def test_sigpipe_behind_head_then_chain_continues(on_bash, tmp_path):
    failed, text = await run_tool("seq 1 200000 | head -1 && echo next", tmp_path)
    assert not failed
    assert "next" in text and NOTE not in text


async def test_grep_q_condition_takes_the_right_branch(on_bash, tmp_path):
    command = "if seq 1 200000 | grep -q 5; then echo found; else echo missing; fi"
    failed, text = await run_tool(command, tmp_path)
    assert not failed
    assert "found" in text and "missing" not in text and NOTE not in text


async def test_yes_into_head_is_success(on_bash, tmp_path):
    failed, text = await run_tool("yes | head -1", tmp_path)
    assert not failed
    assert text.strip() == "y"


async def test_failing_last_stage_and_plain_failure_unchanged(on_bash, tmp_path):
    failed, text = await run_tool("true | false", tmp_path)
    assert failed and "[exit code 1]" in text and NOTE not in text
    failed, text = await run_tool("sh -c 'exit 4'", tmp_path)
    assert failed and "[exit code 4]" in text and NOTE not in text


async def test_last_pipeline_after_cd_is_reported(on_bash, tmp_path):
    sub = tmp_path / "work"
    sub.mkdir()
    failed, text = await run_tool(f"cd {sub} && sh -c 'exit 3' | tail -1", tmp_path)
    assert failed
    assert "pipeline stage 1 of 2 exited 3" in text and "[exit code 3]" in text


async def test_no_match_grep_is_named_by_its_status(on_bash, tmp_path):
    # A model must be able to tell a no-match grep (1) from a failed test.
    failed, text = await run_tool("printf 'a\\n' | grep zzz | cat", tmp_path)
    assert failed and "pipeline stage 2 of 3 exited 1" in text


# ── The wrapper changes nothing else ──

SAME_AS_TODAY = [
    pytest.param("sh -c 'exit 0' | cat <<'EOF'\nbody ' with an apostrophe\nEOF", id="heredoc"),
    pytest.param("echo a | cat # trailing comment", id="comment"),
    pytest.param("echo a | cat\n# a comment | with a pipe", id="comment-line"),
    pytest.param("echo a |\n  tr a b\necho done | cat", id="multi-line"),
    pytest.param("echo x | cat; exit 7", id="own-exit"),
    pytest.param("echo 'abc | tail", id="unbalanced-quote"),
    pytest.param('echo "abc | tail', id="unbalanced-double-quote"),
    pytest.param("cat <<EOF | cat\nunterminated", id="unterminated-heredoc"),
    pytest.param("trap 'echo trapped' EXIT; echo a | cat", id="own-exit-trap"),
    pytest.param("set -euo pipefail; echo a | cat", id="own-pipefail"),
    pytest.param("echo a | cat \\", id="trailing-backslash"),
    pytest.param("! printf 'ok\\n' | grep error | grep fatal", id="negated"),
    pytest.param("echo $# \"${1-none}\" | cat", id="no-arguments"),
    pytest.param("echo a | cat\nnosuchcommand-xyz; true", id="error-line-number"),
]


@pytest.mark.parametrize("command", SAME_AS_TODAY)
def test_wrapper_keeps_output_and_status(command, tmp_path):
    info = bash_info()
    today = run_argv([BASH, "-c", command], tmp_path)
    now = run_argv(shell.pipeline_argv(command, info), tmp_path)
    assert (now.returncode, now.stdout, now.stderr) == (today.returncode, today.stdout, today.stderr)


def test_own_exit_trap_sees_the_status_it_saw_before(tmp_path):
    # The trap reads $?: a command whose trap publishes only on success still
    # publishes; the note is printed, the status stays the command's own.
    command = "trap '[ $? -eq 0 ] && echo published' EXIT; sh -c 'exit 3' | tail -1"
    now = run_argv(shell.pipeline_argv(command, bash_info()), tmp_path)
    assert now.returncode == 0 and "published" in now.stdout
    assert "stage 1 of 2 exited 3" in now.stderr


def test_negated_pipeline_with_failed_last_stage_is_not_reported(tmp_path):
    # Statuses 0 1 1, final 0: the last stage failed, nothing is hidden.
    command = "! printf 'ok\\n' | grep error | grep fatal"
    now = run_argv(shell.pipeline_argv(command, bash_info()), tmp_path)
    assert (now.returncode, now.stdout, now.stderr) == (0, "", "")


def test_heredoc_body_with_apostrophe_is_reported(tmp_path):
    command = "false | cat <<'EOF'\nit's failing\nEOF"
    now = run_argv(shell.pipeline_argv(command, bash_info()), tmp_path)
    assert now.returncode == 1 and now.stdout == "it's failing\n"
    assert "stage 1 of 2 exited 1" in now.stderr


def test_failed_stage_with_heredoc_and_comment(tmp_path):
    info = bash_info()
    for command in ("sh -c 'exit 3' | cat <<EOF\nbody\nEOF", "sh -c 'exit 3' | tail -1 # note"):
        now = run_argv(shell.pipeline_argv(command, info), tmp_path)
        assert now.returncode == 3, command
        assert "stage 1 of 2 exited 3" in now.stderr, command


def test_command_ending_in_background_runs_unwrapped():
    # An asynchronous command does not update PIPESTATUS: the earlier
    # pipeline's statuses would be misreported, so nothing is appended.
    info = bash_info()
    for command in ("sh -c 'exit 3' | tail -1; sleep 0 &", "a | b &\n", "a | b &\n\n  "):
        assert shell.pipeline_report_command(command, info) is None, command
    assert shell.pipeline_report_command("a | b && c", info) is not None


def test_no_pipe_and_unparseable_commands_are_not_wrapped():
    info = bash_info()
    assert shell.pipeline_report_command("make test", info) is None
    assert shell.pipeline_report_command("echo 'a | b", info) is None
    assert shell.pipeline_report_command("echo a | cat \\", info) is None


def test_user_aliases_and_xtrace_do_not_leak_into_output(tmp_path):
    command = "set -x; sh -c 'exit 3' | tail -1"
    now = run_argv(shell.pipeline_argv(command, bash_info()), tmp_path)
    assert now.returncode == 3
    assert "__fluid" not in now.stderr and "__fluid" not in now.stdout


# ── Other shells: byte-for-byte today's argv ──

@pytest.mark.parametrize("info", [
    ShellInfo(name="posix", path="/bin/sh", argv_prefix=("/bin/sh", "-c")),
    ShellInfo(name="posix", path="/usr/bin/dash", argv_prefix=("/usr/bin/dash", "-c")),
    ShellInfo(name="posix", path="/bin/zsh", argv_prefix=("/bin/zsh", "-c")),
    ShellInfo(name="cmd", path="cmd.exe", argv_prefix=("cmd.exe", "/d", "/s", "/c")),
    ShellInfo(name="posix", path="powershell.exe",
              argv_prefix=("powershell.exe", "-NoProfile", "-NonInteractive", "-Command")),
], ids=["sh", "dash", "zsh", "cmd", "powershell"])
def test_other_shells_get_todays_argv(info):
    command = "sh -c 'exit 3' | tail -5"
    assert shell.pipeline_argv(command, info) == [*info.argv_prefix, command]


@pytest.mark.skipif(DASH is None, reason="needs dash")
async def test_dash_runs_the_command_as_today(monkeypatch, tmp_path):
    info = ShellInfo(name="posix", path=DASH, argv_prefix=(DASH, "-c"))
    monkeypatch.setattr(bash_tool, "resolve_shell", lambda: info)
    failed, text = await run_tool("sh -c 'exit 3' | tail -5", tmp_path)
    assert not failed and NOTE not in text


# ── The CLI host's Monitor ──

async def test_cli_host_monitor_settles_with_the_hidden_status(on_bash, tmp_path):
    from fluid.cli.__main__ import run_once
    from fluid.store.base import MemoryStore
    from tests.unit.test_cli_host import _allow, _config, _monitor_call
    from tests.unit.test_tool_loop import ScriptedProvider, _text

    provider = ScriptedProvider([
        _monitor_call("sh -c 'echo built; exit 3' | tail -5"),
        _text("waiting"),
        _text("noted"),
    ])
    out = io.StringIO()
    await run_once(_config(tmp_path), MemoryStore(), "go", provider=provider,
                   out=out, on_permission=_allow)
    assert "[background] failed" in out.getvalue()
    wake = provider.requests[-1].messages[-1].text()
    assert "exit code 3" in wake and "built" in wake
