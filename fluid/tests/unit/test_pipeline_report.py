"""A failed pipeline stage hidden behind the last one is reported, not changed.

``pytest | tail -20`` exits 0 when the tests failed: without pipefail the shell
reports only the last stage. These run real shells (bash, and dash where it is
installed); nothing mocks a status.

The core is a differential table: every command runs under plain ``bash -c``
and under :func:`shell.pipeline_argv`, and the two must agree on stdout,
stderr and exit status, except on the rows marked as hidden failures, where
the status is the failed stage's and stderr gains exactly the note.
"""
from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys

import pytest

from fluid.tools import shell
from fluid.tools.builtins import bash as bash_tool
from fluid.tools.registry import ToolCtx
from fluid.tools.shell import ShellInfo

IS_WINDOWS = os.name == "nt"
IS_LINUX = sys.platform.startswith("linux")


def _find_bash() -> str | None:
    """The bash the product would run. On Windows that is Git Bash, found the
    way :func:`shell.resolve_shell` finds it: ``shutil.which`` can return the
    WSL launcher in System32, which runs commands in another system."""
    if not IS_WINDOWS:
        return shutil.which("bash")
    info = shell._resolve_windows()
    if info.name != "git-bash" or os.path.basename(info.path).lower() not in ("bash", "bash.exe"):
        return None
    return info.path


BASH = _find_bash()
DASH = None if IS_WINDOWS else shutil.which("dash")
pytestmark = pytest.mark.skipif(
    BASH is None, reason="needs bash (on Windows, Git Bash; the WSL launcher does not count)"
)


def bash_info() -> ShellInfo:
    return ShellInfo(name="git-bash" if IS_WINDOWS else "posix", path=BASH, argv_prefix=(BASH, "-c"))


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


def note(stage: int, of: int, status: int) -> str:
    return f"pipeline stage {stage} of {of} exited {status}; the last stage exited 0\n"


def padded(length: int) -> str:
    """A plain pipeline padded with a comment to exactly ``length`` characters."""
    head = "printf ok | cat #"
    return head + "x" * (length - len(head))


CAP = shell.PIPELINE_REPORT_MAX_CHARS
OVERSIZE = padded(130_800)
NO_FREE_DESCRIPTORS = "ulimit -n 3; sh -c 'exit 3' | cat"
STAGE_KILLED = "sh -c 'kill -TERM $$' | cat"

# Rows whose plain ``bash -c`` launch only means something on some platforms.
# test_differential skips them elsewhere; test_which_rows_are_gated still
# checks every row everywhere.
LAUNCH_SKIPS = {
    OVERSIZE: (not IS_LINUX, "the 130,800-character launch is the Linux E2BIG regression; "
               "Windows refuses any command line over 32,767 characters before bash starts"),
    NO_FREE_DESCRIPTORS: (IS_WINDOWS, "descriptor limits are emulated by the MSYS runtime"),
    STAGE_KILLED: (IS_WINDOWS, "a signal death is emulated by the MSYS runtime, so 143 is not assured"),
}

# ── The differential table ──
#
# kind "same":   instrumented; output and status identical to plain bash.
# kind "gated":  left uninstrumented (today's argv byte for byte).
# kind "hidden": instrumented; the status becomes the failed stage's and
#                stderr gains the note (or nothing, where stderr is closed or
#                sent elsewhere by the command itself).
SAME, GATED = "same", "gated"


def hidden(status: int, stage: int | None = None, of: int | None = None):
    return ("hidden", status, note(stage, of, status) if stage else "")


TABLE = [
    # Review round 2 inputs.
    pytest.param("trap 'echo cleanup:$?' EXIT; trap 'exit 42' ERR; ! true | cat", GATED,
                 id="r2-err-trap-negated"),
    pytest.param("trap 'exit 42' ERR; false | cat", GATED, id="r2-err-trap"),
    pytest.param("sh -c 'exit 3' | tail -1; sleep 0 & # start it", SAME, id="r2-background-comment"),
    pytest.param("trap 'echo status=$? stages=${PIPESTATUS[*]}' EXIT; true | cat", GATED,
                 id="r2-exit-trap-pipestatus"),
    pytest.param("exec 2>&-; printf 'ok\\n' | cat", SAME, id="r2-stderr-closed"),
    pytest.param(OVERSIZE, GATED, id="r2-oversize"),
    # Review round 1 inputs.
    pytest.param("trap '[ $? -eq 0 ] && echo published' EXIT; sh -c 'exit 3' | tail -1", GATED,
                 id="r1-exit-trap-publishes"),
    pytest.param("! printf 'ok\\n' | grep error | grep fatal", SAME, id="r1-negated-last-failed"),
    pytest.param("false | cat <<'EOF'\nit's failing\nEOF", hidden(1, 1, 2), id="r1-heredoc-apostrophe"),
    pytest.param("true | true; sh -c 'exit 3' | cat &", SAME, id="r1-trailing-background"),
    # The required shapes.
    pytest.param("sh -c 'exit 3' | tail -5", hidden(3, 1, 2), id="hidden-behind-tail"),
    pytest.param("sh -c 'echo 1 failed; exit 3' | tail -5", hidden(3, 1, 2), id="hidden-with-output"),
    pytest.param("cd . && sh -c 'exit 3' | tail -1", hidden(3, 1, 2), id="after-cd"),
    pytest.param("printf 'a\\n' | grep zzz | cat", hidden(1, 2, 3), id="no-match-grep-named"),
    pytest.param(STAGE_KILLED, hidden(143, 1, 2), id="stage-killed"),
    pytest.param("seq 1 200000 | head -1 && echo next", SAME, id="sigpipe-chain-continues"),
    pytest.param("if seq 1 200000 | grep -q 5; then echo found; else echo missing; fi", SAME,
                 id="grep-q-branch"),
    pytest.param("yes | head -1", SAME, id="yes-head"),
    pytest.param("true | false", SAME, id="last-stage-fails"),
    pytest.param("sh -c 'exit 4'", GATED, id="no-pipe"),
    pytest.param("sh -c 'exit 3' | cat; echo done", SAME, id="pipeline-then-command"),
    pytest.param("sh -c 'exit 3' | cat; false", SAME, id="pipeline-then-failure"),
    # Shape of the text.
    pytest.param("sh -c 'exit 3' | cat <<EOF\nbody\nEOF", hidden(3, 1, 2), id="heredoc"),
    pytest.param("sh -c 'exit 0' | cat <<'EOF'\nbody ' with an apostrophe\nEOF", SAME,
                 id="heredoc-apostrophe"),
    pytest.param("cat <<'EOF' | cat\na & b |\nEOF", SAME, id="heredoc-body-ampersand"),
    pytest.param("false | cat <<'EOF'\nends &\nEOF", hidden(1, 1, 2), id="heredoc-body-ends-ampersand"),
    pytest.param("sh -c 'exit 3' | tail -1 # note", hidden(3, 1, 2), id="trailing-comment"),
    pytest.param("echo a | cat\n# a comment | with a pipe", SAME, id="comment-line"),
    pytest.param("echo a |\n  tr a b\necho done | cat", SAME, id="multi-line"),
    pytest.param("echo a | cat\n", SAME, id="trailing-newline"),
    pytest.param("echo x | cat; exit 7", SAME, id="own-exit"),
    pytest.param("echo x | cat; exit", SAME, id="own-bare-exit"),
    pytest.param("echo a | cat; exec sh -c 'echo replaced; exit 5'", SAME, id="exec-replaces"),
    pytest.param("echo 'abc | tail", GATED, id="unbalanced-quote"),
    pytest.param('echo "abc | tail', GATED, id="unbalanced-double-quote"),
    pytest.param("cat <<EOF | cat\nunterminated", GATED, id="unterminated-heredoc"),
    pytest.param("echo a | cat; echo b |", GATED, id="syntax-error"),
    pytest.param("echo a | cat \\", GATED, id="trailing-backslash"),
    pytest.param("echo $# \"${1-none}\" | cat", SAME, id="no-arguments"),
    pytest.param("echo a | cat\nnosuchcommand-xyz; true", SAME, id="error-line-number"),
    # Traps of every kind are gated, even a mention.
    pytest.param("trap 'echo debug' DEBUG; echo a | cat", GATED, id="debug-trap"),
    pytest.param("set -T; trap 'echo ret' RETURN; f() { :; }; f; echo a | cat", GATED, id="return-trap"),
    pytest.param("set -E; trap 'echo err' ERR; sh -c 'exit 3' | cat", GATED, id="errtrace"),
    pytest.param("echo trap | cat", GATED, id="trap-mentioned"),
    # Options.
    pytest.param("set -e; sh -c 'exit 3' | tail -1", hidden(3, 1, 2), id="errexit"),
    pytest.param("set -u; sh -c 'exit 3' | tail -1", hidden(3, 1, 2), id="nounset"),
    pytest.param("set -eu; true | cat; echo ok", SAME, id="errexit-nounset"),
    pytest.param("set -x; sh -c 'exit 3' | tail -1", hidden(3, 1, 2), id="xtrace-hidden"),
    pytest.param("set -ex; echo a | cat", SAME, id="xtrace"),
    pytest.param("set -o xtrace; seq 1 200000 | head -1", SAME, id="xtrace-long-option"),
    pytest.param("set -v; echo a | cat", GATED, id="verbose"),
    pytest.param("set -o verbose; echo a | cat", GATED, id="verbose-long-option"),
    pytest.param("shopt -os verbose; echo a | cat", GATED, id="verbose-shopt"),
    pytest.param("set -euo pipefail; echo a | cat", SAME, id="pipefail"),
    pytest.param("set -o pipefail; sh -c 'exit 3' | cat", SAME, id="pipefail-failure"),
    pytest.param("set -o pipefail; seq 1 200000 | head -1", SAME, id="pipefail-sigpipe"),
    pytest.param("set -n; sh -c 'exit 3' | cat", SAME, id="noexec"),
    pytest.param("set -C; echo a | cat", SAME, id="noclobber"),
    # POSIX mode shows a reset EXIT trap inside $( ), so it never reports.
    pytest.param("set -o posix; sh -c 'exit 3' | cat", SAME, id="posix"),
    pytest.param("POSIXLY_CORRECT=1; sh -c 'exit 3' | cat", SAME, id="posixly-correct"),
    pytest.param("shopt -s lastpipe; sh -c 'echo a; exit 3' | read x", hidden(3, 1, 2), id="lastpipe"),
    pytest.param("IFS=0123456789; sh -c 'exit 3' | cat", hidden(3, 1, 2), id="ifs-digits"),
    # Redirected or closed standard streams.
    pytest.param("exec 2>&-; sh -c 'exit 3' | cat", hidden(3), id="stderr-closed-hidden"),
    pytest.param("exec 2>/dev/null; sh -c 'exit 3' | cat", hidden(3), id="stderr-redirected-hidden"),
    pytest.param("exec >&-; true | true", SAME, id="stdout-closed"),
    pytest.param("exec >/dev/null; sh -c 'exit 3' | cat", hidden(3, 1, 2), id="stdout-redirected-hidden"),
    pytest.param("exec <&-; true | cat", SAME, id="stdin-closed"),
    pytest.param("exec 3>/dev/null; sh -c 'exit 3' | cat", hidden(3, 1, 2), id="fd3-taken"),
    # Background jobs: anything started in the background means no report.
    pytest.param("sh -c 'exit 3' | cat & wait", SAME, id="background-wait"),
    pytest.param("sleep 0 & sh -c 'exit 3' | cat", SAME, id="background-then-hidden"),
    pytest.param("sleep 0 & wait; sh -c 'exit 3' | cat", SAME, id="background-waited"),
    # Functions and aliases named like what the check uses.
    pytest.param("printf() { echo hijacked; }; sh -c 'exit 3' | cat", hidden(3, 1, 2),
                 id="printf-function"),
    pytest.param("exit() { echo hijacked; }; sh -c 'exit 3' | cat", hidden(3, 1, 2), id="exit-function"),
    pytest.param(":() { echo hijacked; }; sh -c 'exit 3' | cat", hidden(3, 1, 2), id="colon-function"),
    pytest.param("builtin() { echo hijacked; }; echo a | cat", GATED, id="builtin-function"),
    pytest.param("shopt -s expand_aliases; alias exit=true; echo a | cat", GATED, id="alias"),
    pytest.param("enable -n exit; echo a | cat", GATED, id="enable-n-exit"),
    pytest.param("shopt -s expand_aliases; BASH_ALIASES[exit]=true; echo a | cat", GATED,
                 id="bash-aliases"),
    pytest.param("readonly __fluid_rc=5; sh -c 'exit 3' | cat", GATED, id="snippet-variable-readonly"),
    pytest.param("BASH_XTRACEFD=1; set -x; sh -c 'exit 3' | cat", GATED, id="xtrace-fd"),
    pytest.param("set -x; PS4='+$(echo hi) '; sh -c 'exit 3' | cat", hidden(3, 1, 2),
                 id="xtrace-ps4-substitution"),
    pytest.param("set -H; sh -c 'exit 3' | cat", hidden(3, 1, 2), id="histexpand"),
    pytest.param("set -f; shopt -s failglob nullglob; sh -c 'exit 3' | cat", hidden(3, 1, 2),
                 id="glob-options"),
    pytest.param("set -am; sh -c 'exit 3' | cat", hidden(3, 1, 2), id="allexport-monitor"),
    pytest.param("unset PIPESTATUS; sh -c 'exit 3' | cat", hidden(3, 1, 2), id="pipestatus-unset"),
    pytest.param(NO_FREE_DESCRIPTORS, SAME, id="no-free-descriptors"),
    pytest.param("exec 3>&-; sh -c 'exit 3' | cat", hidden(3, 1, 2), id="fd3-closed"),
    pytest.param("cd ./missing-dir | cat", hidden(1, 1, 2), id="builtin-stage-fails"),
    # Compound commands, subshells and substitutions.
    pytest.param("(sh -c 'exit 3' | cat)", SAME, id="subshell"),
    pytest.param("x=$(sh -c 'exit 3' | cat); echo \"[$x]\" | cat", SAME, id="command-substitution"),
    pytest.param("{ sh -c 'exit 3' | cat; }", hidden(3, 1, 2), id="group"),
    pytest.param("if true; then sh -c 'exit 3' | cat; fi", hidden(3, 1, 2), id="if-body"),
    pytest.param("for i in 1; do sh -c 'exit 3' | cat; done", hidden(3, 1, 2), id="for-body"),
    # After a function call PIPESTATUS describes the call, not the body.
    pytest.param("f() { sh -c 'exit 3' | cat; }; f", SAME, id="function-body"),
    # Size: at the cap the snippet is added; above it, never.
    pytest.param(padded(CAP), SAME, id="at-cap"),
    pytest.param(padded(CAP + 1), GATED, id="over-cap"),
    pytest.param("sh -c 'exit 3' | cat #" + "x" * (CAP - 22), hidden(3, 1, 2), id="hidden-at-cap"),
]


TRACED_MARKERS = ("set -x", "set -ex", "set -o xtrace")


def traced(command: str) -> bool:
    """Whether the command turns on xtrace (the table's rows spell it these ways)."""
    return any(marker in command for marker in TRACED_MARKERS)


@pytest.mark.parametrize(("command", "kind"), TABLE)
def test_differential(command, kind, tmp_path):
    skip, reason = LAUNCH_SKIPS.get(command, (False, ""))
    if skip:
        pytest.skip(reason)
    info = bash_info()
    today = run_argv([BASH, "-c", command], tmp_path)
    now = run_argv(shell.pipeline_argv(command, info), tmp_path)
    # The stages of a traced pipeline each write their own trace line, in no
    # fixed order (a race in bash itself), so traced output is compared as a
    # sorted list of lines. BASH_XTRACEFD=1 sends the trace to stdout, so both
    # streams get it. Every other row is compared byte for byte.
    if traced(command):
        def view(text: str):
            return sorted(text.splitlines(keepends=True))
    else:
        def view(text: str):
            return text
    if kind in (SAME, GATED):
        assert (now.returncode, view(now.stdout), view(now.stderr)) == (
            today.returncode, view(today.stdout), view(today.stderr))
        return
    _, status, expected_note = kind
    assert today.returncode == 0, "a hidden-failure row must succeed under plain bash"
    assert now.returncode == status
    assert view(now.stdout) == view(today.stdout)
    assert view(now.stderr) == view(today.stderr + expected_note)
    # Whatever the trace order, the note is the last thing on stderr.
    assert now.stderr[len(now.stderr) - len(expected_note):] == expected_note


@pytest.mark.parametrize(("command", "kind"), TABLE)
def test_which_rows_are_gated(command, kind):
    wrapped = shell.pipeline_report_command(command, bash_info())
    assert (wrapped is None) == (kind == GATED)


def test_cap_is_safe_for_both_platforms():
    # Linux refuses one argument over 128 KiB (E2BIG); Windows a command line
    # over 32,767 characters. The cap leaves room for the snippet, the shell's
    # path and Windows argument quoting doubling every character.
    longest = CAP + 1 + len(shell.PIPELINE_REPORT_SNIPPET)
    assert 4 * longest < 128 * 1024
    assert 2 * longest + 260 < 32_767


# ── Through the real Bash tool ──

async def test_failed_first_stage_behind_tail_is_a_failure(on_bash, tmp_path):
    failed, text = await run_tool("sh -c 'exit 3' | tail -5", tmp_path)
    assert failed
    assert "pipeline stage 1 of 2 exited 3; the last stage exited 0" in text
    assert "[exit code 3]" in text


async def test_sigpipe_behind_head_then_chain_continues(on_bash, tmp_path):
    failed, text = await run_tool("seq 1 200000 | head -1 && echo next", tmp_path)
    assert not failed
    assert "next" in text and NOTE not in text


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
