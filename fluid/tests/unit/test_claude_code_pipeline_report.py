"""Claude Code's own Bash tool reports a hidden failed pipeline stage too.

The CLI runs each Bash command as ``bash -c "source <snapshot> 2>/dev/null ||
true && … && eval '<command>' < /dev/null && pwd -P >| <cwd file>"``. Fluid
hands the CLI a ``BASH_ENV`` startup file (:func:`shell.pipeline_report_bash_env`)
whose trigger function named ``eval`` reaches every tool shell through that
snapshot and re-executes the same bash on the same line; the command itself
runs at the top level through the builtin, as on the stock CLI. These tests
launch commands the way the CLI does, with and without the trigger, and
require byte-identical stdout, stderr, status and cwd file for every row of
the differential table in ``test_pipeline_report`` and for the rows that
would tell a function from the top level. Only the hidden-failure rows
differ, by the note and the status.

``test_delegated_pipeline_report`` runs the real CLI.
"""
from __future__ import annotations

import os
import re
import shlex
import socket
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
    note,
    run_argv,
    traced,
)

pytestmark = pytest.mark.skipif(
    BASH is None, reason="needs bash (on Windows, Git Bash; the WSL launcher does not count)"
)
# Launching the CLI's line: a POSIX host (the report is off on Windows).
posix_launch = pytest.mark.skipif(IS_WINDOWS, reason="CLI-shaped launches run on POSIX hosts")

MARK = shell.PIPELINE_REEXEC_MARK
S4 = "declare -r dir=work; trap 'printf \"cleanup=<%s>\\n\" \"$dir\"' EXIT"

EXTRA = [
    # S4: a declare and an EXIT trap see the top level, as on the stock CLI.
    pytest.param(S4, SAME, id="cli-exit-trap-sees-declare"),
    pytest.param("eval \"declare -a arr=(1 2)\"; trap 'echo \"arr=${arr[1]-gone}\"' EXIT", SAME,
                 id="cli-exit-trap-sees-eval-declare"),
    pytest.param("declare x=1; typeset y=2; f() { echo \"$x$y\"; }; f | cat; declare -p x y", SAME,
                 id="cli-declare-without-g"),
    # What a function would show: the same as at the top level.
    pytest.param('echo "$#:$*:${1-unset}" | cat', SAME, id="cli-positional"),
    pytest.param('echo "$#:$*"; set -- a b; echo "$#:$*"', SAME, id="cli-set-positional"),
    pytest.param('echo "[$_]" | cat; echo "[$?]"', SAME, id="cli-last-argument"),
    pytest.param('echo "[$_]"', SAME, id="cli-last-argument-plain"),
    pytest.param('echo "[$_][$0][$-][$SHLVL][${#BASH_EXECUTION_STRING}]"; shopt -p expand_aliases extglob;'
                 f' alias; declare -F; trap -p; echo "${{BASH_ENV-unset}}|${{{MARK}-unset}}"', SAME,
                 id="cli-shell-state"),
    pytest.param("nosuch-cmd-zz", SAME, id="cli-error-location"),
    pytest.param('nosuchcmd; echo "rc=$?"', SAME, id="cli-error-location-then-echo"),
    pytest.param("nosuch-cmd-zz | cat", hidden(127, 1, 2), id="cli-error-location-hidden"),
    pytest.param("return 3", SAME, id="cli-top-level-return"),
    pytest.param('local w=2; echo "rc=$? $w"', SAME, id="cli-top-level-local"),
    pytest.param('echo "${FUNCNAME[*]-none} $LINENO"; caller; echo "rc=$?"', SAME, id="cli-funcname-caller"),
    pytest.param("echo \"${FUNCNAME[*]-none}\" | cat", SAME, id="cli-funcname"),
    pytest.param("echo \"${BASH_SOURCE[*]-none}\" | cat", SAME, id="cli-bash-source"),
    pytest.param("caller | cat; caller >/dev/null; echo \"status $?\"", SAME, id="cli-caller"),
    pytest.param("echo $LINENO | cat", SAME, id="cli-lineno"),
    pytest.param("trap 'echo ret' RETURN; echo a | cat", SAME, id="cli-return-trap"),
    pytest.param("set | cut -c1-60", SAME, id="cli-set-listing"),
    pytest.param("declare -p | sed 's/^declare -[^ ]* //' | cut -c1-60", SAME, id="cli-declare-p-listing"),
    pytest.param("compgen -v | sed 's/$/=/'", SAME, id="cli-compgen-listing"),
    pytest.param("! eval false; echo \"rc=$?\"", SAME, id="cli-negated-eval"),
    pytest.param("eval 'echo nested' | cat; eval 'type -t eval' | cat", SAME, id="cli-nested-eval"),
    pytest.param("printf 'type -t eval\\n' > s.sh; eval '. ./s.sh' | cat; . ./s.sh", SAME,
                 id="cli-eval-in-sourced-file"),
    pytest.param("g() { eval 'type -t eval'; }; g | cat", SAME, id="cli-eval-in-function"),
    pytest.param("type -t eval | cat; declare -F | cat; compgen -A function | cat; alias | cat", SAME,
                 id="cli-no-function-left"),
    # The user's snapshot: its alias and function work, as before.
    pytest.param("ll -d / | wc -l; greet; type eval", SAME, id="cli-snapshot-alias-and-function"),
    pytest.param("cat <<EOF\nhere $((1+1))\nEOF\n(exit 7)", SAME, id="cli-here-document"),
    pytest.param("x=$(printf '%s' \"it's\"); echo \"$x\"; if then", SAME, id="cli-syntax-error"),
    pytest.param("echo $$ $PPID >/dev/null; exec 3>&1; echo fd3 >&3; read -t 1 v; echo \"read=$? [$v]\"",
                 SAME, id="cli-fd-and-read"),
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
    pytest.param("cd .. && echo moved", SAME, id="cli-cd-up"),
    pytest.param("cd sub && sh -c 'exit 3' | cat", hidden(3, 1, 2), id="cli-cd-then-hidden"),
    pytest.param("cd sub && false", SAME, id="cli-cd-then-failure"),
    # Nothing the command starts sees the function, the mark or Fluid's file.
    pytest.param(f"echo $BASH_ENV | cat; bash -c 'type -t eval; echo \"[${{BASH_ENV-unset}}:${{{MARK}-unset}}]\"'"
                 " | cat", SAME, id="cli-child-bash"),
    pytest.param("env | grep -ci -e '^BASH_FUNC_' -e fluid -e bash_env | cat", SAME, id="cli-child-env"),
    # The snapshot bash is told by how the CLI's line begins, never by the
    # command's text.
    pytest.param("SNAPSHOT_FILE=report.json sh -c 'exit 3' | tail -1", hidden(3, 1, 2),
                 id="cli-command-sets-snapshot-file"),
    pytest.param("echo SNAPSHOT_FILE=x | cat; type -t eval | cat", SAME, id="cli-command-names-snapshot-file"),
    # Both quotings of a single quote the CLI has used for its ``eval`` word.
    pytest.param("echo \"it's\" | cat; sh -c 'exit 3' | tail -1", hidden(3, 1, 2), id="cli-quote-in-command"),
    # S4 with the command's own stdin redirect: the CLI then leaves out its
    # ``< /dev/null``, and the tool shell keeps its own stdin.
    pytest.param(S4 + "; cat < /dev/null", SAME, id="cli-exit-trap-own-redirect"),
    pytest.param("nosuch-cmd-zz < /dev/null", SAME, id="cli-error-location-own-redirect"),
    # S7: the form without ``< /dev/null`` is reported too.
    pytest.param("sh -c 'exit 3' < /dev/null | cat", hidden(3, 1, 2), id="cli-hidden-own-redirect"),
    pytest.param("sh -c 'exit 3' <<< x | cat", hidden(3, 1, 2), id="cli-hidden-here-string"),
    pytest.param("cat <<EOF | sh -c 'cat >/dev/null; exit 3' | cat\nx\nEOF", hidden(3, 2, 3),
                 id="cli-hidden-here-document"),
    pytest.param('echo "[$SHLVL][${RC_EXPORTED-}]"; bash -c \'echo "child=$SHLVL"\'; type eval | head -1', SAME,
                 id="cli-shlvl"),
    # The command names the eval/pwd joint itself: the joint with the quoted
    # command still occurs once, so the line splits exactly and reports.
    pytest.param("echo ' eval x < /dev/null && pwd -P >| ' | cat; sh -c 'exit 3' | tail -1", hidden(3, 1, 2),
                 id="cli-joint-in-command"),
]

TABLE_COMMANDS = {param.values[0] for param in TABLE}

# Commands Python's ``_plain`` passes and the CLI's bash gate refuses (it may
# refuse more, never less): under the CLI's line they run exactly as today.
CLI_REFUSES = {
    "cat 'fixtures/例alias.txt' | tail -20",
}


def gate_passes(command: str) -> bool:
    done = subprocess.run([BASH, "-c", shell.PIPELINE_TEXT_GATE, "fluid", command],
                          capture_output=True, stdin=subprocess.DEVNULL, timeout=30, check=False)
    return done.returncode == 0 and not done.stdout and not done.stderr


# ── One rule: the bash gate refuses more than Python's, never less ──


@pytest.mark.parametrize(("command", "kind"), TABLE + EXTRA)
def test_bash_gate_never_passes_what_python_refuses(command, kind):
    if IS_WINDOWS and command == OVERSIZE:
        pytest.skip("Windows refuses a command line over 32,767 characters: the gate's own launch "
                    "fails, which leaves the command alone")
    info = bash_info()
    python = shell._plain(command) and shell._parses_cleanly(command, info)
    # Every row of these tables: the same decision.
    assert gate_passes(command) == python
    if command in TABLE_COMMANDS:
        assert python == (kind != GATED)


@pytest.mark.parametrize("command", [
    "echo é | cat #" + "é" * (shell.PIPELINE_REPORT_MAX_CHARS - 14),  # at the cap, in characters
    "echo é | cat #" + "é" * (shell.PIPELINE_REPORT_MAX_CHARS - 13),  # one over
    "echo a | cat\tset\t-v", "echo a | cat; set\t+xv", "echo a | set -- verbose | cat",
    "echo a | cat; reset -v", "echo a | cat; set-v", "echo a | cat; x=set -v",
    "echo a | cat; TRAP=1", "echo a | cat; trap_x=1", "echo a | cat; x-trap", "echo a | cat; é trap",
    "echo a\r| cat", "echo a | cat; shopt -o -s verbose", "echo a | cat; set x; set -v",
    "echo a | set -e | set -o verbose", "echo a | cat; set é -v", "echo a | cat; set \x1c -v",
    *sorted(CLI_REFUSES),
])
def test_bash_gate_never_passes_what_python_refuses_on_edges(command):
    info = bash_info()
    python = shell._plain(command) and shell._parses_cleanly(command, info)
    assert python or not gate_passes(command)
    if command in CLI_REFUSES:
        assert python and not gate_passes(command)


@pytest.mark.skipif(IS_WINDOWS, reason="a non-ASCII argv on Windows is the launcher's business")
def test_native_tools_report_behind_a_non_ascii_word(tmp_path):
    # S5: Fluid's own Bash, Monitor and host tools decide with main's
    # ``_plain``: a word character Python knows (``例``) joins ``alias`` into
    # one word, so the command is plain and its hidden failure is reported.
    command = "cat 'fixtures/例alias.txt' | tail -20"
    done = run_argv(shell.pipeline_argv(command, bash_info()), tmp_path)
    assert done.returncode == 1
    assert done.stderr.endswith(note(1, 2, 1)) and "No such file" in done.stderr


def test_cli_snippet_shares_mains_status_rule():
    # Main's snippet leaves with ``exit``; the CLI's leaves only with a
    # non-zero status, so the CLI's ``pwd -P`` still runs after status 0.
    assert shell.PIPELINE_REPORT_CLI_SNIPPET == shell.PIPELINE_REPORT_SNIPPET.replace(
        '\\builtin exit "$__fluid_out"', '(( __fluid_out == 0 )) || \\builtin exit "$__fluid_out"')
    assert shell.PIPELINE_REPORT_SNIPPET.count('\\builtin exit "$__fluid_out"') == 2
    assert not hasattr(shell, "PIPELINE_REPORT_FUNCTION_SNIPPET")


# ── Launching the CLI's line ──


class Run:
    def __init__(self, done: subprocess.CompletedProcess, cwd: str):
        self.returncode, self.stdout, self.stderr, self.cwd = done.returncode, done.stdout, done.stderr, cwd


# The CLI (2.1.286 to 2.1.335) leaves out its ``< /dev/null`` when the command
# has its own stdin redirect: ``< file``, a here-document or a here-string.
_READS_STDIN = re.compile(r"(?:^|[\s;&|])<(?!\()")


def cli_line(snapshot: Path, command: str, cwd_file: Path, *, call: str = "eval",
             quote: str = "'\"'\"'", dev_null: bool | None = None) -> str:
    """The CLI's tool line, as a live 2.1.x CLI writes it (its ``which``
    guard included), quoting a single quote in the command with ``quote``;
    ``dev_null`` forces either form."""
    if dev_null is None:
        dev_null = not _READS_STDIN.search(command)
    stdin = " < /dev/null" if dev_null else ""
    quoted = "'" + command.replace("'", quote) + "'"
    return (f"source {shlex.quote(str(snapshot))} 2>/dev/null || true"
            " && \\builtin shopt -u extglob 2>/dev/null || true"
            " && { \\builtin unalias -- 'which'; \\builtin unset -f -- 'which'; } >/dev/null 2>&1 || true"
            f" && {call} {quoted}{stdin} && pwd -P >| {shlex.quote(str(cwd_file))}")


def base_env(**extra: str | None) -> dict[str, str]:
    """The environment, with ``extra`` on top; a ``None`` value unsets."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS", "POSIXLY_CORRECT", MARK)}
    env.update(extra)
    return {k: v for k, v in env.items() if v is not None}


class Cli:
    """One CLI process's worth of shell: a snapshot and the tool shells."""

    def __init__(self, root: Path, *, fluid: bool, env: dict[str, str | None] | None = None,
                 mark: str = shell.PIPELINE_SNAPSHOT_MARK, baked: str | None = None):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        (root / "work" / "sub").mkdir(parents=True, exist_ok=True)
        # The CLI's environment as Fluid hands it over (a user's BASH_ENV
        # included), before Fluid's own startup file is added.
        self.extra_env = dict(env or {})
        rc = root / "bashrc"
        rc.write_text("user_fn() { echo from-user-rc; }\ngreet() { echo hi; }\nalias ll='ls -l'\n",
                      encoding="utf-8")
        self.snapshot = root / "snapshot-bash.sh"
        self.bash_env = None
        if fluid:
            startup = root / PIPELINE_REPORT_BASH_ENV_FILE
            self.bash_env = shell.bash_env_value(str(startup))
            with open(startup, "w", encoding="utf-8", newline="") as fh:
                fh.write(shell.pipeline_report_bash_env(self.bash_env if baked is None else baked))
        # What the CLI's snapshot shell does: source the user's startup file,
        # then save every function (not ``_x`` ones) as an ``eval`` line and
        # the aliases.
        build = (
            f"{mark}{shlex.quote(str(self.snapshot))}\n"
            f"source {shlex.quote(str(rc))} < /dev/null\n"
            'echo "# Snapshot file" >| "$SNAPSHOT_FILE"\n'
            'echo "unalias -a 2>/dev/null || true" >> "$SNAPSHOT_FILE"\n'
            "declare -F | while read func; do func=${func##* }\n"
            "  [[ $func == _[!_]* ]] || printf 'eval %q > /dev/null 2>&1\\n' \"$(declare -f \"$func\")\""
            ' >> "$SNAPSHOT_FILE"\n'
            "done\n"
            'echo "shopt -s expand_aliases" >> "$SNAPSHOT_FILE"\n'
            "alias | sed 's/^alias /alias -- /' >> \"$SNAPSHOT_FILE\"\n"
        )
        if mark != shell.PIPELINE_SNAPSHOT_MARK:
            build = build.replace("$SNAPSHOT_FILE", shlex.quote(str(self.snapshot)))
        subprocess.run([BASH, "-c", build], cwd=str(root / "work"), env=self.env(),
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=30, check=True)

    def env(self) -> dict[str, str]:
        return base_env(**self.extra_env, **({"BASH_ENV": self.bash_env} if self.bash_env else {}))

    def run(self, command: str, *, call: str = "eval", quote: str = "'\"'\"'",
            env: dict[str, str] | None = None, dev_null: bool | None = None,
            stdin_socket: bool = False) -> Run:
        cwd_file = self.root / "cwd"
        cwd_file.write_text("", encoding="utf-8")
        line = cli_line(self.snapshot, command, cwd_file, call=call, quote=quote, dev_null=dev_null)
        # The real CLI hands its tool shells a socket on stdin: with SHLVL
        # below 2 bash then takes them for a remote shell. Ours is shut for
        # writing, so a read sees end of file, as from /dev/null.
        ours, theirs = socket.socketpair() if stdin_socket else (None, None)
        try:
            if ours is not None:
                ours.shutdown(socket.SHUT_WR)
            done = subprocess.run(
                [BASH, "-c", line], cwd=str(self.root / "work"), env=self.env() if env is None else env,
                stdin=theirs.fileno() if theirs is not None else subprocess.DEVNULL,
                capture_output=True, text=True, timeout=30, check=False,
            )
        finally:
            for end in (ours, theirs):
                if end is not None:
                    end.close()
        cwd = cwd_file.read_text(encoding="utf-8").strip()
        return Run(done, os.path.relpath(cwd, self.root) if cwd else "")


def compare(command, kind, tmp_path, *, quote: str = "'\"'\"'", env: dict[str, str | None] | None = None,
            **how):
    # Names of one length: ``${#BASH_EXECUTION_STRING}`` holds both paths.
    today_cli = Cli(tmp_path / "stock", fluid=False, env=env)
    now_cli = Cli(tmp_path / "trial", fluid=True, env=env)
    today, now = today_cli.run(command, quote=quote, **how), now_cli.run(command, quote=quote, **how)
    # The stages of a traced pipeline each write their own trace line, in no
    # fixed order (a race in bash itself), so traced output is compared as a
    # sorted list of lines, as in ``test_pipeline_report``. Every other row
    # is compared byte for byte.
    if traced(command):
        def view(text: str):
            return sorted(text.splitlines(keepends=True))
    else:
        def view(text: str):
            return text
    # Paths differ only by the folder each launch got; nothing else is
    # normalised.
    today_out, today_err = (t.replace(str(today_cli.root), "<root>") for t in (today.stdout, today.stderr))
    now_out, now_err = (t.replace(str(now_cli.root), "<root>") for t in (now.stdout, now.stderr))
    if command in CLI_REFUSES:
        kind = SAME
    if kind == SAME or kind == GATED:
        assert (now.returncode, view(now_out), view(now_err), now.cwd) == (
            today.returncode, view(today_out), view(today_err), today.cwd)
        return today, now
    _, status, expected_note = kind
    assert today.returncode == 0, "a hidden-failure row must succeed under the CLI's line"
    assert now.returncode == status
    assert view(now_out) == view(today_out)
    # Under xtrace the CLI's own ``pwd -P`` is traced only when it runs.
    assert view(now_err) == view(re.sub(r"^\+\S* pwd -P\n", "", today_err, flags=re.M) + expected_note)
    # Whatever the trace order, the note is the last thing on stderr.
    assert now_err[len(now_err) - len(expected_note):] == expected_note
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
@pytest.mark.parametrize("shlvl", [None, "1"], ids=["shlvl-unset", "shlvl-1"])
@pytest.mark.parametrize("dev_null", [True, False], ids=["dev-null", "own-redirect"])
@pytest.mark.parametrize(("command", "kind"), TABLE + EXTRA)
def test_cli_line_with_a_socket_on_stdin(command, kind, dev_null, shlvl, tmp_path):
    # S4: the tool shell's real stdin. With SHLVL unset, bash takes the tool
    # shell for a remote shell and skips BASH_ENV; the re-executed one must
    # still read Fluid's file, in both forms of the CLI's line.
    if command == OVERSIZE:
        pytest.skip("the CLI's own line passes E2BIG (see test_cli_line_differential)")
    skip, reason = LAUNCH_SKIPS.get(command, (False, ""))
    if skip:
        pytest.skip(reason)
    home = tmp_path / "home"
    home.mkdir()
    # A remote shell reads ~/.bashrc: what it exports reaches the command.
    (home / ".bashrc").write_text("export RC_EXPORTED=yes\n", encoding="utf-8")
    compare(command, kind, tmp_path, env={"SHLVL": shlvl, "HOME": str(home)}, dev_null=dev_null,
            stdin_socket=True)


@posix_launch
def test_a_remote_tool_shell_is_really_remote(tmp_path):
    # The socket variant above does exercise bash's remote-shell rule: the
    # stock tool shell reads ~/.bashrc only with SHLVL below 2. The accepted
    # difference: what ~/.bashrc set without exporting it is not seen.
    home = tmp_path / "home"
    home.mkdir()
    (home / ".bashrc").write_text("export RC_EXPORTED=yes\nrc_local=yes\n", encoding="utf-8")
    command = 'echo "[${RC_EXPORTED-}][${rc_local-}][$SHLVL]"'
    seen = {}
    for shlvl in (None, "1"):
        for fluid in (False, True):
            cli = Cli(tmp_path / f"{shlvl}-{fluid}", fluid=fluid, env={"SHLVL": shlvl, "HOME": str(home)})
            seen[shlvl, fluid] = cli.run(command, stdin_socket=True).stdout
    assert seen == {(None, False): "[yes][yes][1]\n", (None, True): "[yes][][1]\n",
                    ("1", False): "[][][2]\n", ("1", True): "[][][2]\n"}


@posix_launch
def test_a_posix_tool_shell_never_calls_the_function(tmp_path):
    # The snapshot replays ``set -o posix`` from ~/.bashrc: a posix shell
    # finds the special builtin ``eval`` before any function, so the tool
    # shell runs stock, and the trigger never runs.
    command = "sh -c 'exit 3' | tail -1; echo \"[${BASH_ENV-unset}]\"; shopt -qo posix && echo posix"
    runs = []
    for name, fluid in (("stock", False), ("trial", True)):
        cli = Cli(tmp_path / name, fluid=fluid)
        if fluid:
            assert "eval ()" in cli.snapshot.read_text(encoding="utf-8")
        with open(cli.snapshot, "a", encoding="utf-8") as fh:
            fh.write("set -o posix\n")
        run = cli.run(command)
        runs.append((run.returncode, run.stdout, run.stderr, run.cwd))
    assert runs[0] == runs[1] == (0, "[unset]\nposix\n", "", "work")


@pytest.mark.parametrize("extra", [{"POSIXLY_CORRECT": "1"}, {"SHELLOPTS": "braceexpand:hashall:posix"},
                                   {"SHELLOPTS": "braceexpand:hashall:privileged"}],
                         ids=["posixly-correct", "shellopts-posix", "shellopts-privileged"])
async def test_a_cli_whose_bash_reads_no_bash_env_gets_none(tmp_path, extra):
    # Every bash it starts would skip BASH_ENV: no function in the snapshot,
    # nothing to unset Fluid's file. So Fluid sets none.
    home = tmp_path / "home"
    home.mkdir()
    (home / ".bashrc").write_text("", encoding="utf-8")
    env = {"SHELL": "/bin/sh", "PATH": os.path.dirname(BASH), "HOME": str(home)}
    assert shell.claude_code_snapshot_reads_bash_env(env)
    assert not shell.claude_code_snapshot_reads_bash_env({**env, **extra})
    loop = DelegatedLoop(store=MemoryStore(), model="claude-sonnet-4-6", claude_cmd=["claude"],
                         cwd=str(tmp_path), registry=ToolRegistry())
    try:
        assert loop._pipeline_report_env({**env, **extra}) == {}
    finally:
        await loop.aclose()


@posix_launch
@pytest.mark.parametrize("command", [
    "echo \"it's\" | cat; sh -c 'exit 3' | tail -1",
    "echo \"it's\" | cat",
    "printf '%s\\n' \"a'b\" | cat; echo \"[$_]\"",
], ids=["hidden", "same", "last-argument"])
def test_cli_line_with_the_other_quote_escape(command, tmp_path):
    # Older CLIs wrote a single quote in the command as ``'\''``.
    kind = hidden(3, 1, 2) if "exit 3" in command else SAME
    compare(command, kind, tmp_path, quote="'\\''")


@posix_launch
def test_s4_cleanup_sees_the_variable(tmp_path):
    run = Cli(tmp_path / "now", fluid=True).run(S4)
    assert (run.returncode, run.stdout, run.stderr) == (0, "cleanup=<work>\n", "")


# ── A user's own BASH_ENV, or no startup file: no report, the spawn as before ──


@posix_launch
@pytest.mark.parametrize("relative", [False, True], ids=["absolute", "relative"])
async def test_a_users_bash_env_leaves_the_spawn_alone(tmp_path, relative):
    # bash opens the BASH_ENV file itself, with no PATH search; Fluid does
    # not try to reproduce that, so it adds nothing to such a spawn.
    work = tmp_path / "cli" / "work"
    work.mkdir(parents=True)
    (work / "env.sh").write_text('echo user-env >&2\nuser_env_fn() { echo from-env; }\n', encoding="utf-8")
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    (decoy / "env.sh").write_text("echo decoy-env >&2\n", encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    (home / ".bashrc").write_text("", encoding="utf-8")
    value = "env.sh" if relative else str(work / "env.sh")
    child_env = {"SHELL": "/bin/sh", "PATH": f"{decoy}{os.pathsep}{os.path.dirname(BASH)}",
                 "HOME": str(home), "BASH_ENV": value}
    before = dict(child_env)
    loop = DelegatedLoop(store=MemoryStore(), model="claude-sonnet-4-6", claude_cmd=["claude"],
                         cwd=str(tmp_path), registry=ToolRegistry())
    try:
        assert loop._pipeline_report_env(child_env) == {}
        assert child_env == before
        assert loop._tmpdir is None or not (Path(loop._tmpdir) / PIPELINE_REPORT_BASH_ENV_FILE).exists()
    finally:
        await loop.aclose()
    # So the CLI's line runs as today: bash reads the user's own file, the
    # hidden failure is not reported, and no child sees a function.
    cli = Cli(tmp_path / "cli", fluid=False, env={"BASH_ENV": value, "PATH": child_env["PATH"]})
    run = cli.run("user_env_fn | cat; bash -c 'type -t eval' | cat; sh -c 'exit 3' | tail -1")
    assert (run.returncode, run.stdout, run.cwd) == (0, "from-env\nbuiltin\n", "work")
    assert "decoy-env" not in run.stderr and "user-env" in run.stderr and "pipeline stage" not in run.stderr


@pytest.mark.skipif(sys.platform != "linux", reason="the CLI's Linux startup file")
async def test_no_startup_file_means_no_bash_env(tmp_path):
    # S6: with no ``~/.bashrc`` the CLI's snapshot carries no function, and a
    # tool shell that does not read BASH_ENV (a socket on stdin, SHLVL below
    # 2) would hand Fluid's file to the command. So Fluid sets none.
    home = tmp_path / "home"
    home.mkdir()
    (home / ".profile").write_text("", encoding="utf-8")
    (home / ".bash_profile").write_text("", encoding="utf-8")
    env = {"SHELL": "/bin/sh", "PATH": os.path.dirname(BASH), "HOME": str(home)}
    loop = DelegatedLoop(store=MemoryStore(), model="claude-sonnet-4-6", claude_cmd=["claude"],
                         cwd=str(tmp_path), registry=ToolRegistry())
    try:
        assert loop._pipeline_report_env(dict(env)) == {}
        (home / ".bashrc").write_text("", encoding="utf-8")
        assert set(loop._pipeline_report_env(dict(env))) == {"BASH_ENV"}
    finally:
        await loop.aclose()


def test_claude_code_saves_functions_follows_the_startup_file(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(sys, "platform", "linux")
    assert not shell.claude_code_saves_functions({"HOME": str(home)})
    (home / ".profile").write_text("", encoding="utf-8")
    assert not shell.claude_code_saves_functions({"HOME": str(home)})
    (home / ".bashrc").mkdir()  # not a file
    assert not shell.claude_code_saves_functions({"HOME": str(home)})
    (home / ".bashrc").rmdir()
    (home / ".bashrc").write_text("", encoding="utf-8")
    assert shell.claude_code_saves_functions({"HOME": str(home)})
    monkeypatch.setattr(sys, "platform", "darwin")
    assert shell.claude_code_saves_functions({"HOME": str(home)})  # via ~/.profile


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
@pytest.mark.parametrize("shlvl", [None, "1"], ids=["shlvl-unset", "shlvl-1"])
def test_a_failed_exec_puts_shlvl_back_before_the_last_resort(tmp_path, shlvl):
    # ``exec`` of something that is not a program fails: the tool shell goes
    # on, with its own SHLVL, to the last resort.
    junk = tmp_path / "not-a-program"
    junk.write_bytes(b"\x7fELF\x00\x00junk")
    junk.chmod(0o755)
    command = 'echo "[$SHLVL][${FUNCNAME[0]-top}]"'
    seen = []
    for name, fluid in (("stock", False), ("trial", True)):
        cli = Cli(tmp_path / name, fluid=fluid, env={"SHLVL": shlvl})
        with open(cli.snapshot, "a", encoding="utf-8") as fh:
            fh.write(f"BASH={shlex.quote(str(junk))}\n")
        run = cli.run(command, stdin_socket=True)
        seen.append(run.stdout)
    level = "1" if shlvl is None else "2"
    assert seen == [f"[{level}][top]\n", f"[{level}][eval]\n"]


@posix_launch
@pytest.mark.parametrize("how", ["file-missing", "mark-inherited"])
def test_loop_guard_runs_the_command_in_the_function_as_a_last_resort(tmp_path, how):
    # The re-executed shell did not take the alias: its file is gone, or the
    # mark arrived from outside (so the first shell does not re-execute).
    # The command then runs once, inside the function, which is gone after.
    command = "echo \"once ${FUNCNAME[0]-top}\"; sh -c 'exit 3' | tail -1; type -t eval | cat"
    if how == "file-missing":
        cli = Cli(tmp_path / "now", fluid=True, baked=str(tmp_path / "gone.sh"))
        run = cli.run(command)
    else:
        cli = Cli(tmp_path / "now", fluid=True)
        run = cli.run(command, env=base_env(**{MARK: "off"}))
    assert (run.returncode, run.stdout, run.stderr, run.cwd) == (0, "once eval\nbuiltin\n", "", "work")


@posix_launch
@pytest.mark.parametrize("script", [
    'type -t eval; echo "[${BASH_ENV-unset}]"',
    # A launch string that names the mark later on, as a command can.
    'echo SNAPSHOT_FILE=x >/dev/null; type -t eval; echo "[${BASH_ENV-unset}]"',
], ids=["plain", "mark-not-first"])
def test_a_shell_reading_the_startup_file_directly_defines_nothing(tmp_path, script):
    # Every bash the command or the CLI starts reads BASH_ENV directly, if
    # it sees one: it only unsets it.
    startup = tmp_path / PIPELINE_REPORT_BASH_ENV_FILE
    with open(startup, "w", encoding="utf-8", newline="") as fh:
        fh.write(shell.pipeline_report_bash_env(str(startup)))
    done = subprocess.run(
        [BASH, "-c", script], env=base_env(BASH_ENV=str(startup)), stdin=subprocess.PIPE,
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert (done.returncode, done.stdout, done.stderr) == (0, "builtin\n[unset]\n", "")


def test_startup_file_sources_nothing_and_has_no_carriage_return():
    value = "/tmp/x/bash-env.sh"
    text = shell.pipeline_report_bash_env(value)
    assert "\r" not in text and text.startswith("#")
    # Every reader is left with no BASH_ENV; nothing of the user's is read.
    assert "\\builtin unset BASH_ENV\n" in text
    assert "\\builtin . " not in text and "source" not in text
    assert [line for line in text.splitlines() if "export" in line] == [f"\\builtin export -n {MARK}"]
    # The file's path is baked in: the snapshot carries no variables.
    assert f"BASH_ENV={value} " in text
    # The snapshot bash is told by how its launch string begins.
    mark = shell.PIPELINE_SNAPSHOT_MARK
    assert text.count(f"${{BASH_EXECUTION_STRING-}} == {mark}*") == 2
    assert f"*{mark}" not in text


# ── What one spawn adds to the CLI's environment ──


async def test_spawn_env_names_a_startup_file_only_for_bash(tmp_path):
    bash_dir = os.path.dirname(BASH)
    home = tmp_path / "home"
    home.mkdir()
    (home / ".bashrc").write_text("", encoding="utf-8")
    (home / ".profile").write_text("", encoding="utf-8")
    base = {"SHELL": "/bin/sh", "PATH": bash_dir, "HOME": str(home)}
    loop = DelegatedLoop(store=MemoryStore(), model="claude-sonnet-4-6", claude_cmd=["claude"],
                         cwd=str(tmp_path), registry=ToolRegistry())
    try:
        assert loop._pipeline_report_env({**base, "SHELL": "/bin/zsh"}) == {}
        assert loop._pipeline_report_env({**base, "CLAUDE_CODE_SHELL": "/bin/zsh"}) == {}
        if IS_WINDOWS:
            assert loop._pipeline_report_env(dict(base)) == {}
            return
        # An empty BASH_ENV names no file: bash reads nothing, so it counts as none.
        added = loop._pipeline_report_env({**base, "BASH_ENV": ""})
        startup = Path(loop._tmpdir) / PIPELINE_REPORT_BASH_ENV_FILE
        assert added == {"BASH_ENV": shell.bash_env_value(str(startup))}
        assert startup.read_bytes().decode("utf-8") == shell.pipeline_report_bash_env(added["BASH_ENV"])
        # Handed its own file back (a respawn), it is not taken for the user's.
        again = loop._pipeline_report_env({**base, **added})
        assert again == added
        # A second loop has a folder of its own.
        other = DelegatedLoop(store=MemoryStore(), model="claude-sonnet-4-6", claude_cmd=["claude"],
                              cwd=str(tmp_path), registry=ToolRegistry())
        try:
            assert other._pipeline_report_env(dict(base)) != added
        finally:
            await other.aclose()
        assert startup.exists()
        # A one-shot loop runs no tool and gets nothing.
        loop.one_shot = True
        assert loop._pipeline_report_env(dict(base)) == {}
    finally:
        await loop.aclose()
    assert not startup.exists()


@posix_launch
async def test_spawn_env_is_unchanged_when_the_file_cannot_be_written(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".bashrc").write_text("", encoding="utf-8")
    env = {"SHELL": "/bin/sh", "PATH": os.path.dirname(BASH), "HOME": str(home)}
    loop = DelegatedLoop(store=MemoryStore(), model="claude-sonnet-4-6", claude_cmd=["claude"],
                         cwd=str(tmp_path), registry=ToolRegistry())
    try:
        real_open = open

        def refuse(path, *args, **kwargs):
            if str(path).endswith(PIPELINE_REPORT_BASH_ENV_FILE):
                raise PermissionError(13, "read-only")
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr("builtins.open", refuse)
        assert loop._pipeline_report_env(dict(env)) == {}
        monkeypatch.undo()

        def no_tmp(self):
            raise OSError(28, "no space")

        monkeypatch.setattr(DelegatedLoop, "_ensure_tmpdir", no_tmp)
        assert loop._pipeline_report_env(dict(env)) == {}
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


def test_claude_code_bash_is_off_on_windows(monkeypatch):
    # Nothing of this has run on Windows: the CLI there runs stock.
    monkeypatch.setattr(sys, "platform", "win32")
    assert shell.claude_code_bash({"SHELL": BASH, "PATH": os.path.dirname(BASH)}) is None
