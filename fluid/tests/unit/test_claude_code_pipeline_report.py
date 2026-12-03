"""Claude Code's own Bash tool reports a hidden failed pipeline stage too.

The CLI runs each Bash command as ``bash -c "source <snapshot> 2>/dev/null ||
true && … && eval '<command>' < /dev/null && pwd -P >| <cwd file>"``. Fluid
hands the CLI a ``BASH_ENV`` startup file (:func:`shell.pipeline_report_bash_env`)
whose function named ``eval`` reaches every tool shell through that snapshot.
These tests launch commands the way the CLI does, with and without that
function, and require the same stdout, stderr, status and cwd file for every
row of the differential table in ``test_pipeline_report`` and for the rows
that only mean something inside a function. The only differences allowed are
the ones the owner accepted, each asserted below, and the hidden-failure rows.

``test_delegated_pipeline_report`` runs the real CLI.
"""
from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from fluid.engine.delegated import PIPELINE_REPORT_BASH_ENV_FILE, DelegatedLoop
from fluid.store.base import MemoryStore
from fluid.tools import shell
from fluid.tools.registry import ToolRegistry
from tests.unit.test_pipeline_report import (
    BASH,
    GATED,
    IS_WINDOWS,
    LAUNCH_SKIPS,
    OVERSIZE,
    SAME,
    TABLE,
    bash_info,
    hidden,
)

pytestmark = pytest.mark.skipif(
    BASH is None, reason="needs bash (on Windows, Git Bash; the WSL launcher does not count)"
)
# Launching the CLI's line: a POSIX host. On Windows only the text checks run.
posix_launch = pytest.mark.skipif(IS_WINDOWS, reason="CLI-shaped launches run on POSIX hosts")

# The rows that only mean something here. ACCEPTED rows differ in a way the
# owner accepted; ``check`` asserts the difference exactly.
ACCEPTED = "accepted"


def accepted(check):
    return (ACCEPTED, check)


def _top_level_return(today, now, ctx):
    assert today.returncode != 0 and "return: can only" in today.stderr
    assert (now.returncode, now.stdout, now.stderr, now.cwd) == (3, "", "", "")


def _top_level_local(today, now, ctx):
    assert "local: can only be used in a function" in today.stderr
    assert (now.returncode, now.stdout, now.stderr) == (0, "2\n", "")


def _funcname(today, now, ctx):
    assert today.stdout == "none\n" and now.stdout == "eval\n"
    assert today.stderr == now.stderr == "" and today.returncode == now.returncode == 0


def _bash_source(today, now, ctx):
    assert today.stdout == "none\n" and now.stdout == f"{ctx['snapshot']}\n"
    assert today.stderr == now.stderr == "" and today.returncode == now.returncode == 0


def _error_location(today, now, ctx):
    # The exact new wording: the snapshot file and a line in it.
    assert today.stderr == f"{BASH}: line 1: nosuch-cmd-zz: command not found\n"
    assert re.fullmatch(rf"{re.escape(ctx['snapshot'])}: line \d+: nosuch-cmd-zz: command not found\n",
                        now.stderr), now.stderr
    assert today.returncode == now.returncode == 127 and today.stdout == now.stdout == ""
    assert today.cwd == now.cwd == ""


def _caller(today, now, ctx):
    # ``caller`` at the top level fails; inside the function it names the
    # CLI's line (``1 NULL``: line 1 of the ``-c`` text, which has no file).
    assert today.stdout == "status 1\n"
    assert re.fullmatch(r"\d+ \S+\nstatus 0\n", now.stdout), now.stdout


def _lineno(today, now, ctx):
    assert today.stdout == "1\n"
    assert re.fullmatch(r"\d+\n", now.stdout) and now.stdout != "1\n"


def _return_trap(today, now, ctx):
    # NOT in the owner's list (reported for a decision): a RETURN trap the
    # command sets runs once more, as the function returns.
    assert now.stdout == today.stdout + "ret\n"
    assert today.stderr == now.stderr == "" and today.returncode == now.returncode == 0
    assert today.cwd == now.cwd == "work"


def _listing(today, now, ctx):
    # A variable listing gains only the function-call variables bash keeps
    # (FUNCNAME, BASH_SOURCE, BASH_LINENO, BASH_ARGV/ARGC), never a variable
    # of Fluid's own.
    def names(text):
        return {line.split("=", 1)[0] for line in text.splitlines()}

    gained = names(now.stdout) - names(today.stdout)
    assert gained <= {"FUNCNAME", "BASH_SOURCE", "BASH_LINENO"}, gained
    assert not [n for n in names(now.stdout) if n.startswith("__fluid")]
    assert today.returncode == now.returncode == 0


EXTRA = [
    # The function's own arguments never reach the command.
    pytest.param('echo "$#:$*:${1-unset}" | cat', SAME, id="cli-positional"),
    pytest.param('echo "[$_]" | cat; echo "[$?]"', SAME, id="cli-last-argument"),
    pytest.param('echo "[$_]"', SAME, id="cli-last-argument-plain"),
    pytest.param("declare x=1; typeset y=2; f() { echo \"$x$y\"; }; f | cat; declare -p x y", SAME,
                 id="cli-declare-without-g"),
    pytest.param("eval 'echo nested' | cat; eval 'type -t eval' | cat", SAME, id="cli-nested-eval"),
    pytest.param("printf 'type -t eval\\n' > s.sh; eval '. ./s.sh' | cat; . ./s.sh", SAME,
                 id="cli-eval-in-sourced-file"),
    pytest.param("g() { eval 'type -t eval'; }; g | cat", SAME, id="cli-eval-in-function"),
    pytest.param("type -t eval | cat; declare -F | cat; compgen -A function | cat", SAME,
                 id="cli-no-function-left"),
    pytest.param("exec sh -c 'echo replaced; exit 5'", SAME, id="cli-exec"),
    pytest.param("echo a | cat; exec 2>&1; nosuch-cmd-zz", SAME, id="cli-exec-redirect"),
    pytest.param("exit 4", SAME, id="cli-exit"),
    pytest.param("echo a | cat; exit 0", SAME, id="cli-exit-after-pipe"),
    pytest.param("read -r line; echo \"[$line]\" | cat", SAME, id="cli-reads-stdin"),
    pytest.param("cat | wc -c", SAME, id="cli-stdin-pipeline"),
    pytest.param("sleep 0 & wait $!; echo $? | cat", SAME, id="cli-background-wait"),
    pytest.param("(sleep 0.1; echo late) & echo now | cat", SAME, id="cli-background-output"),
    pytest.param("sh -c 'exit 3' | cat & wait; jobs | cat", SAME, id="cli-background-jobs"),
    pytest.param("cd sub && pwd | cat", SAME, id="cli-cd-tracked"),
    pytest.param("cd sub && sh -c 'exit 3' | cat", hidden(3, 1, 2), id="cli-cd-then-hidden"),
    pytest.param("cd sub && false", SAME, id="cli-cd-then-failure"),
    pytest.param("echo $BASH_ENV | cat; bash -c 'type -t eval; echo \"[$BASH_ENV]\"' | cat", SAME,
                 id="cli-child-bash"),
    pytest.param("env | grep -c -e '^BASH_FUNC_' -e fluid | cat", SAME, id="cli-child-env"),
    pytest.param("nosuch-cmd-zz", accepted(_error_location), id="cli-error-location"),
    pytest.param("nosuch-cmd-zz | cat", hidden(127, 1, 2), id="cli-error-location-hidden"),
    pytest.param("return 3", accepted(_top_level_return), id="cli-top-level-return"),
    pytest.param("local w=2; echo \"$w\"", accepted(_top_level_local), id="cli-top-level-local"),
    pytest.param("echo \"${FUNCNAME[*]-none}\" | cat", accepted(_funcname), id="cli-funcname"),
    pytest.param("echo \"${BASH_SOURCE[*]-none}\" | cat", accepted(_bash_source), id="cli-bash-source"),
    pytest.param("caller | cat; caller >/dev/null; echo \"status $?\"", accepted(_caller), id="cli-caller"),
    pytest.param("echo $LINENO | cat", accepted(_lineno), id="cli-lineno"),
    pytest.param("trap 'echo ret' RETURN; echo a | cat", accepted(_return_trap), id="cli-return-trap"),
    pytest.param("set | cut -c1-60", accepted(_listing), id="cli-set-listing"),
    pytest.param("declare -p | sed 's/^declare -[^ ]* //' | cut -c1-60", accepted(_listing),
                 id="cli-declare-p-listing"),
    pytest.param("compgen -v | sed 's/$/=/'", accepted(_listing), id="cli-compgen-listing"),
]

TABLE_COMMANDS = {param.values[0] for param in TABLE}

# Main-table rows whose output differs here, though the command is left
# alone, in an accepted way.
CLI_KIND = {
    "set -T; trap 'echo ret' RETURN; f() { :; }; f; echo a | cat": accepted(_return_trap),
}
assert set(CLI_KIND) <= TABLE_COMMANDS


def located(name: str) -> re.Pattern[str]:
    """Where a shell message says it came from: ``<name>: [eval: ][line N: ]``.
    Under the CLI's line ``name`` is the bash it ran; inside the function it
    is the CLI's snapshot file, and the line is the function's."""
    return re.compile(rf"^{re.escape(name)}: (eval: )?(?:line \d+: )?", re.M)


_HEREDOC_LINE = re.compile(r"(warning: here-document at line )\d+")


def at(text: str, name: str) -> str:
    text = located(name).sub(lambda m: f"<shell>: {m.group(1) or ''}<line>: ", text)
    # The same offset inside bash's here-document warning.
    return _HEREDOC_LINE.sub(r"\1<line>", text)


# The accepted wording, from one real case: today ``/usr/bin/bash: line 1:
# nosuch: command not found``; now ``<snapshot>: line 51: nosuch: command
# not found``.
TODAY_LOCATION = located(BASH or "bash")


def now_location(snapshot: str) -> re.Pattern[str]:
    return located(snapshot)


# ── One rule: the bash gate decides as Python does ──


@pytest.mark.parametrize(("command", "kind"), TABLE + EXTRA)
def test_bash_gate_matches_python(command, kind):
    if IS_WINDOWS and command == OVERSIZE:
        pytest.skip("Windows refuses a command line over 32,767 characters: the gate's own launch "
                    "fails, which leaves the command alone")
    info = bash_info()
    python = shell._plain(command) and shell._parses_cleanly(command, info)
    gate = subprocess.run([BASH, "-c", shell.PIPELINE_TEXT_GATE, "fluid", command],
                          capture_output=True, stdin=subprocess.DEVNULL, timeout=30, check=False)
    assert (gate.returncode == 0 and not gate.stdout and not gate.stderr) == python
    # The main table names its decision: both gates make it. (An EXTRA row's
    # kind says how its output compares, plain or not.)
    if command in TABLE_COMMANDS:
        assert python == (kind != GATED)


@pytest.mark.parametrize("command", [
    "echo é | cat #" + "é" * (shell.PIPELINE_REPORT_MAX_CHARS - 14),  # at the cap, in characters
    "echo é | cat #" + "é" * (shell.PIPELINE_REPORT_MAX_CHARS - 13),  # one over
    "echo a | cat\tset\t-v", "echo a | cat; set\t+xv", "echo a | set -- verbose | cat",
    "echo a | cat; reset -v", "echo a | cat; set-v", "echo a | cat; x=set -v",
    "echo a | cat; TRAP=1", "echo a | cat; trap_x=1", "echo a | cat; x-trap", "echo a | cat; é trap",
    "echo a\r| cat", "echo a | cat; shopt -o -s verbose",
])
def test_bash_gate_matches_python_on_edges(command):
    info = bash_info()
    python = shell._plain(command) and shell._parses_cleanly(command, info)
    gate = subprocess.run([BASH, "-c", shell.PIPELINE_TEXT_GATE, "fluid", command],
                          capture_output=True, stdin=subprocess.DEVNULL, timeout=30, check=False)
    assert (gate.returncode == 0 and not gate.stdout and not gate.stderr) == python


def test_snippets_share_one_status_rule():
    # The function's variant differs from main's in how it leaves, nothing else.
    assert shell.PIPELINE_REPORT_FUNCTION_SNIPPET == shell.PIPELINE_REPORT_SNIPPET.replace(
        "\\builtin exit", "\\builtin return")
    assert shell.PIPELINE_REPORT_SNIPPET.count("\\builtin exit") == 2


# ── Launching the CLI's line ──


class Run:
    def __init__(self, done: subprocess.CompletedProcess, cwd: str):
        self.returncode, self.stdout, self.stderr, self.cwd = done.returncode, done.stdout, done.stderr, cwd


# 2.1.335 drops ``< /dev/null`` when the command reads a file on stdin.
_READS_STDIN = re.compile(r"(?:^|[\s;&|])<(?![<(])\s*\S+")


def cli_line(snapshot: Path, command: str, cwd_file: Path, *, call: str = "eval") -> str:
    stdin = "" if _READS_STDIN.search(command) else " < /dev/null"
    return (f"source {shlex.quote(str(snapshot))} 2>/dev/null || true"
            " && \\builtin shopt -u extglob 2>/dev/null || true"
            f" && {call} {shlex.quote(command)}{stdin} && pwd -P >| {shlex.quote(str(cwd_file))}")


def base_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS")}
    env.update(extra)
    return env


class Cli:
    """One CLI process's worth of shell: a snapshot and the tool shells."""

    def __init__(self, root: Path, *, fluid: bool, user_bash_env: str | None = None,
                 mark: str = shell.PIPELINE_SNAPSHOT_MARK):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        (root / "work" / "sub").mkdir(parents=True, exist_ok=True)
        self.user_bash_env = user_bash_env
        rc = root / "bashrc"
        rc.write_text("user_fn() { echo from-user-rc; }\n", encoding="utf-8")
        self.snapshot = root / "snapshot-bash.sh"
        if fluid:
            startup = root / PIPELINE_REPORT_BASH_ENV_FILE
            with open(startup, "w", encoding="utf-8", newline="") as fh:
                fh.write(shell.pipeline_report_bash_env(user_bash_env))
            self.bash_env = shell.bash_env_value(str(startup))
        else:
            self.bash_env = user_bash_env
        # What the CLI's snapshot shell does: source the user's startup file,
        # then save every function (not ``_x`` ones) as an ``eval`` line.
        build = (
            f"{mark}{shlex.quote(str(self.snapshot))}\n"
            f"source {shlex.quote(str(rc))} < /dev/null\n"
            'echo "# Snapshot file" >| "$SNAPSHOT_FILE"\n'
            "declare -F | while read func; do func=${func##* }\n"
            "  [[ $func == _[!_]* ]] || printf 'eval %q > /dev/null 2>&1\\n' \"$(declare -f \"$func\")\""
            ' >> "$SNAPSHOT_FILE"\n'
            "done\n"
        )
        if mark != shell.PIPELINE_SNAPSHOT_MARK:
            build = build.replace("$SNAPSHOT_FILE", shlex.quote(str(self.snapshot)))
        subprocess.run([BASH, "-c", build], env=self.env(), stdin=subprocess.DEVNULL,
                       capture_output=True, timeout=30, check=True)

    def env(self) -> dict[str, str]:
        return base_env(**({"BASH_ENV": self.bash_env} if self.bash_env else {}))

    def run(self, command: str, *, call: str = "eval") -> Run:
        cwd_file = self.root / "cwd"
        cwd_file.write_text("", encoding="utf-8")
        done = subprocess.run(
            [BASH, "-c", cli_line(self.snapshot, command, cwd_file, call=call)],
            cwd=str(self.root / "work"), env=self.env(), stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=30, check=False,
        )
        cwd = cwd_file.read_text(encoding="utf-8").strip()
        return Run(done, os.path.relpath(cwd, self.root) if cwd else "")


def compare(command, kind, tmp_path, *, user_bash_env=None):
    today_cli = Cli(tmp_path / "today", fluid=False, user_bash_env=user_bash_env)
    now_cli = Cli(tmp_path / "now", fluid=True, user_bash_env=user_bash_env)
    today, now = today_cli.run(command), now_cli.run(command)
    snapshot = str(now_cli.snapshot)
    # Paths differ only by the folder each launch got.
    today.stdout = today.stdout.replace(str(today_cli.root), "<root>")
    today.stderr = today.stderr.replace(str(today_cli.root), "<root>")
    # The accepted error-location change, in its exact new form: the only
    # thing normalised.
    # (stdout too: ``exec 2>&1`` sends the message there.)
    today_err, today_out = at(today.stderr, BASH), at(today.stdout, BASH)
    now_err = at(now.stderr, snapshot).replace(str(now_cli.root), "<root>")
    now_out = at(now.stdout, snapshot).replace(str(now_cli.root), "<root>")
    kind = CLI_KIND.get(command, kind)
    if kind == SAME or kind == GATED:
        assert (now.returncode, now_out, now_err, now.cwd) == (today.returncode, today_out, today_err,
                                                               today.cwd)
        return today, now
    if kind[0] == ACCEPTED:
        kind[1](today, now, {"snapshot": snapshot, "today_err": today_err, "now_err": now_err})
        return today, now
    _, status, expected_note = kind
    assert today.returncode == 0, "a hidden-failure row must succeed under the CLI's line"
    assert now.returncode == status
    assert now_out == today_out
    # Under xtrace the CLI's own ``pwd -P`` is traced only when it runs.
    assert now_err == re.sub(r"^\+\S* pwd -P\n", "", today_err, flags=re.M) + expected_note
    # A reported failure is a failed command: the CLI's ``pwd -P`` does not
    # run, as after ``cd sub && false``.
    assert now.cwd == ""
    return today, now


@posix_launch
@pytest.mark.parametrize(("command", "kind"), TABLE + EXTRA)
def test_cli_line_differential(command, kind, tmp_path):
    if command == OVERSIZE:
        pytest.skip("the CLI's own line around 130,800 characters passes E2BIG; Fluid changes "
                    "nothing in it (the gate leaves the command alone, checked above)")
    skip, reason = LAUNCH_SKIPS.get(command, (False, ""))
    if skip:
        pytest.skip(reason)
    compare(command, kind, tmp_path)


@posix_launch
def test_users_bash_env_is_sourced_once_and_restored_everywhere(tmp_path):
    user = tmp_path / "user env.sh"
    user.write_text('echo "user-env:${BASH_EXECUTION_STRING:0:12}" >&2\nuser_env_fn() { echo from-env; }\n',
                    encoding="utf-8")
    command = ("user_env_fn | cat; echo \"[$BASH_ENV]\"; "
               "bash -c 'echo \"child[$BASH_ENV]\"; type -t eval; user_env_fn' | cat; "
               "sh -c 'sh -c \"echo grandchild[\\$BASH_ENV]\"' | cat")
    today, now = compare(command, SAME, tmp_path, user_bash_env=str(user))
    assert f"[{user}]\nchild[{user}]\nbuiltin\nfrom-env\ngrandchild[{user}]\n" in now.stdout
    # The tool shell and the child bash each sourced it once, as before.
    assert now.stderr.count("user-env:") == 2


@posix_launch
def test_hidden_failure_with_a_users_bash_env(tmp_path):
    user = tmp_path / "user.sh"
    user.write_text("export FROM_USER_ENV=1\n", encoding="utf-8")
    today, now = compare("echo \"[$FROM_USER_ENV]\" >&2; sh -c 'exit 3' | tail -5", hidden(3, 1, 2),
                         tmp_path, user_bash_env=str(user))
    assert now.stderr.startswith("[1]\n")


# ── Fails safe ──


@posix_launch
def test_a_cli_that_stops_calling_plain_eval_runs_the_command_as_before(tmp_path):
    cli = Cli(tmp_path / "now", fluid=True)
    for call in ("builtin eval", "command eval"):
        run = cli.run("sh -c 'exit 3' | tail -5; type -t eval", call=call)
        assert (run.returncode, run.stderr) == (0, "") and run.stdout == "function\n"


@posix_launch
def test_a_snapshot_shell_without_the_mark_defines_nothing(tmp_path):
    # A CLI that builds its snapshot differently (or saves no functions):
    # no function, every command as before.
    cli = Cli(tmp_path / "now", fluid=True, mark="SNAPSHOT_PATH=")
    assert "eval ()" not in cli.snapshot.read_text(encoding="utf-8")
    run = cli.run("sh -c 'exit 3' | tail -5; type -t eval")
    assert (run.returncode, run.stdout, run.stderr) == (0, "builtin\n", "")


@posix_launch
def test_a_shell_reading_the_startup_file_directly_defines_nothing(tmp_path):
    # Git Bash tool shells (stdin a pipe) and every child of the CLI that is
    # bash read BASH_ENV themselves: they only source and restore the user's.
    user = tmp_path / "user.sh"
    user.write_text("user_fn() { :; }\n", encoding="utf-8")
    startup = tmp_path / PIPELINE_REPORT_BASH_ENV_FILE
    for value in (None, str(user)):
        with open(startup, "w", encoding="utf-8", newline="") as fh:
            fh.write(shell.pipeline_report_bash_env(value))
        done = subprocess.run(
            [BASH, "-c", 'type -t eval; echo "[${BASH_ENV-unset}]"; type -t user_fn || echo none'],
            env=base_env(BASH_ENV=str(startup)), stdin=subprocess.PIPE, capture_output=True, text=True,
            timeout=30, check=False,
        )
        expected = f"builtin\n[{value}]\nfunction\n" if value else "builtin\n[unset]\nnone\n"
        assert (done.returncode, done.stdout, done.stderr) == (0, expected, "")


def test_startup_file_has_no_carriage_return_and_quotes_the_users_path():
    text = shell.pipeline_report_bash_env("/tmp/it's a $dir/env.sh")
    assert "\r" not in text
    assert "\\builtin export BASH_ENV='/tmp/it'\"'\"'s a $dir/env.sh'" in text
    # No BASH_ENV of the user's: every reader is left with none.
    unset = shell.pipeline_report_bash_env(None)
    assert "export BASH_ENV" not in unset and unset.startswith("#") and "\\builtin unset BASH_ENV\n" in unset


# ── What one spawn adds to the CLI's environment ──


async def test_spawn_env_names_a_startup_file_only_for_bash(tmp_path):
    bash_dir = os.path.dirname(BASH)
    loop = DelegatedLoop(store=MemoryStore(), model="claude-sonnet-4-6", claude_cmd=["claude"],
                         cwd=str(tmp_path), registry=ToolRegistry())
    try:
        if not IS_WINDOWS:
            assert loop._pipeline_report_env({"SHELL": "/bin/zsh", "PATH": bash_dir}) == {}
            assert loop._pipeline_report_env({"CLAUDE_CODE_SHELL": "/bin/zsh", "PATH": bash_dir}) == {}
        user = str(tmp_path / "user.sh")
        added = loop._pipeline_report_env({"SHELL": "/bin/sh", "PATH": bash_dir, "BASH_ENV": user})
        startup = Path(loop._tmpdir) / PIPELINE_REPORT_BASH_ENV_FILE
        assert added == {"BASH_ENV": shell.bash_env_value(str(startup))}
        raw = startup.read_bytes().decode("utf-8")
        assert "\r" not in raw and user in raw
        # Handed its own file back (a respawn), it never sources itself.
        again = loop._pipeline_report_env({"SHELL": "/bin/sh", "PATH": bash_dir, **added})
        assert again == added and str(startup) not in startup.read_text(encoding="utf-8")
        # A second loop has a folder of its own.
        other = DelegatedLoop(store=MemoryStore(), model="claude-sonnet-4-6", claude_cmd=["claude"],
                              cwd=str(tmp_path), registry=ToolRegistry())
        try:
            assert other._pipeline_report_env({"SHELL": "/bin/sh", "PATH": bash_dir}) != added
        finally:
            await other.aclose()
        assert startup.exists()
        # A one-shot loop runs no tool and gets nothing.
        loop.one_shot = True
        assert loop._pipeline_report_env({"SHELL": "/bin/sh", "PATH": bash_dir}) == {}
    finally:
        await loop.aclose()
    assert not startup.exists()


async def test_spawn_env_is_unchanged_when_the_file_cannot_be_written(tmp_path, monkeypatch):
    loop = DelegatedLoop(store=MemoryStore(), model="claude-sonnet-4-6", claude_cmd=["claude"],
                         cwd=str(tmp_path), registry=ToolRegistry())
    try:
        real_open = open

        def refuse(path, *args, **kwargs):
            if str(path).endswith(PIPELINE_REPORT_BASH_ENV_FILE):
                raise PermissionError(13, "read-only")
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr("builtins.open", refuse)
        assert loop._pipeline_report_env({"SHELL": "/bin/sh", "PATH": os.path.dirname(BASH)}) == {}
        monkeypatch.undo()

        def no_tmp(self):
            raise OSError(28, "no space")

        monkeypatch.setattr(DelegatedLoop, "_ensure_tmpdir", no_tmp)
        assert loop._pipeline_report_env({"SHELL": "/bin/sh", "PATH": os.path.dirname(BASH)}) == {}
    finally:
        monkeypatch.undo()
        await loop.aclose()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell lookup")
def test_claude_code_bash_follows_the_clis_choice(tmp_path):
    bash_dir = os.path.dirname(BASH)
    assert shell.claude_code_bash({"SHELL": "/bin/zsh", "PATH": bash_dir}) is None
    assert shell.claude_code_bash({"CLAUDE_CODE_SHELL": "/bin/zsh", "PATH": bash_dir}) is None
    assert shell.claude_code_bash({"SHELL": BASH, "PATH": ""}).path == BASH
    assert shell.claude_code_bash({"SHELL": "/bin/sh", "PATH": bash_dir}) is not None
    assert shell.claude_code_bash({"PATH": str(tmp_path)}) is None
