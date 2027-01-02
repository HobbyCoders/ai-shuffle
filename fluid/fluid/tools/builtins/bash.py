"""Bash — run a shell command with a timeout and output truncation."""

from __future__ import annotations

import asyncio
import contextlib
import math
import re
import sys
from typing import Any

# ``shell_env`` reads the settings layers when a command starts. Load that
# module with the tool, as before, so a host that gives up its access to the
# code after importing it (a privilege drop) still finds it.
import fluid.context.settings_stack  # noqa: F401
from fluid.tools import agent_runner
from fluid.tools.builtins._util import _TRUNCATE_LIMIT, strip_ansi, truncate
from fluid.tools.builtins.bash_risk import classify as classify_bash_risk
from fluid.tools.builtins.bash_risk import session_scope as bash_session_scope
from fluid.tools.child_env import shell_env
from fluid.tools.fragments import CWD_PARAM, FRESH_PROCESS, ONE_SHOT_RUN_KEY
from fluid.tools.hardening import fence_shell_output
from fluid.tools.priority import (
    lower_process_group_priority,
    priority_creationflags,
    raise_oom_score_adj,
)
# ``kill_tree`` is re-exported: other modules end their trees through it.
from fluid.tools.process_tree import kill_tree, release_tree, spawn_tree
from fluid.tools.registry import (
    ToolCtx,
    ToolOutcome,
    ToolSpec,
    current_call_in_cell,
    current_call_time_left,
)
from fluid.tools.shell import cwd_problem, pipeline_argv, resolve_shell, shell_cwd

DEFAULT_TIMEOUT_S = 120.0
MIN_TIMEOUT_S = 1.0
MAX_TIMEOUT_S = 600.0
# Other harnesses' shell tools take milliseconds, and models write 120000 here
# whatever the description says (1,796 of 2,974 timeouts in one measured set of
# runs). Nobody asks for 10,000 seconds, and no useful timeout is under ten.
MILLISECONDS_FROM = 10_000
# Seconds kept clear, after a timeout, for the kill, the 2s drain of the pipe
# and the result's way back, when a code-mode cell's per-call ceiling bounds
# the call: the timeout is cut so the whole run ends inside it (#1549).
KILL_GRACE_S = 5.0
_DRAIN_S = 2.0
# Bytes of a command's output kept in memory while it runs: the first half
# and the last half, the middle dropped as it streams. Far above what the
# model sees inline, so the spill file holds the whole output of all but a
# runaway command (and its marker says when it does not).
MAX_CAPTURE_BYTES = 1024 * 1024
# The cut limit for Bash called from a code-mode cell. The value goes to the
# cell, not to the model: the cell's stdout cap bounds what the model sees and
# a big result rides behind a ResultRef, so a `git diff` or `gh ... --json`
# the cell slices or parses arrives whole. Above this it still spills.
CELL_TRUNCATE_LIMIT = 50_000
# Share of the inline budget given to the head; the tail gets the rest, since
# errors, tracebacks and exit summaries come last.
_HEAD_SHARE = 1 / 3
# The host this process runs on; describe() reads it at call time so a
# measurement fixture can declare the platform it renders for.
HOST_IS_WINDOWS = sys.platform == "win32"


_USE_MONITOR = " Use Monitor so completion wakes the session."
NO_DETACHED_WORK = (
    "- Never start background work with a trailing `&`, nohup or setsid; "
    "it outlives the call untracked."
)
# A one-shot run ends its own background tasks with itself, so detaching is the
# only way to leave something running. The parentheses matter: in
# `a && b && nohup c > log &` the shell that runs the chain goes to the
# background with the call's output open, and the call waits until its timeout.
DETACHED_SERVER = (
    "`(nohup COMMAND > LOG 2>&1 < /dev/null &)` in a POSIX shell or Git Bash, "
    "then check that it answers."
)
NO_DETACHED_WORK_UNATTENDED = (
    NO_DETACHED_WORK + " The one exception is a server that must stay up after "
    "this run ends: " + DETACHED_SERVER
)
# Closing the ``claude`` CLI ends its process group, detached commands included.
NOT_THE_CLI_BASH = (
    " Only this tool can do that: what the CLI's own Bash starts ends with the run."
)


def unattended_description(text: str, *, delegated: bool = False) -> str:
    """``text`` (a :func:`describe` result) for a one-shot run. It travels with
    the tool, so a subagent and a restricted session read it too."""
    return text.replace(NO_DETACHED_WORK + _USE_MONITOR, NO_DETACHED_WORK).replace(
        NO_DETACHED_WORK,
        NO_DETACHED_WORK_UNATTENDED + (NOT_THE_CLI_BASH if delegated else ""))


def describe(tools: frozenset[str] | None = None, *, windows: bool | None = None) -> str:
    """Bash's description, specialized to the session's tool surface.

    ``tools=None`` means the full builtin surface (the module-constant SPEC).
    ``windows`` (default: this process's platform) adds the Git Bash notes,
    which only describe a Windows host; elsewhere they are dead prompt.
    Cross-tool routing clauses are emitted only when the named tool exists in
    the surface — prose about an absent tool is hallucinated-call bait.
    """
    has = (lambda name: tools is None or name in tools)
    alternatives = []
    if has("Read"):
        alternatives.append("Read instead of cat/head/tail")
    if has("Grep"):
        alternatives.append("Grep instead of grep/rg")
    if has("Glob"):
        alternatives.append("Glob instead of find/ls")
    if has("Edit") and has("Write"):
        alternatives.append("Edit/Write instead of sed or echo redirection")
    elif has("Edit"):
        alternatives.append("Edit instead of sed")
    elif has("Write"):
        alternatives.append("Write instead of echo redirection")
    prefer_bullet = (
        "- Prefer the dedicated tools: " + ", ".join(alternatives) + ".\n"
        if alternatives
        else ""
    )
    background_bullet = (
        NO_DETACHED_WORK
        + (f"{_USE_MONITOR}\n" if has("Monitor") else "\n")
    )
    readers = " or ".join(name for name in ("Read", "Grep") if has(name))
    read_back = f"; {readers} that file" if readers else "; read that file"
    ps1_route = (
        "save the script to a .ps1 file with Write"
        if has("Write")
        else "put the script in a .ps1 file"
    )
    if windows is None:
        windows = HOST_IS_WINDOWS
    windows_shell_bullet = (
        "- On Windows that shell is Git Bash, not PowerShell or cmd. "
        "PowerShell syntax is not rejected there, it is MANGLED: bash expands "
        "`$_`, `$var` and `$env:NAME` itself and eats backtick escapes, so a "
        "different command runs and can still exit 0. Use the bash equivalent, or "
        f"{ps1_route} and run it with `powershell -File script.ps1`.\n"
    )
    return (
        "Execute a shell command and return its combined stdout+stderr. It runs "
        "through a POSIX shell (Git Bash on Windows) unless the environment "
        "block's Shell line names another. Use it for git, builds, tests, "
        "package managers and other command-line programs.\n"
        "\n"
        "Usage notes:\n"
        f"- {FRESH_PROCESS}\n"
        + prefer_bullet +
        "- Provably read-only commands (listings, git status/log/diff, plain "
        "searches) skip the permission prompt; writes, redirects, `$(...)` or "
        "credential files may ask first. \"Always allow\" covers the programs "
        "that command ran (for sudo, npm, uv, make and the like, the program "
        "with what it ran), not every future command.\n"
        "- No stdin: a command that prompts hangs until the timeout. Pass "
        "non-interactive flags (--yes); `git rebase -i` and the like are not "
        "supported.\n"
        f"- Output over {_TRUNCATE_LIMIT:,} characters ({CELL_TRUNCATE_LIMIT:,} "
        "in code mode) keeps its head and a longer tail; the cut marker names "
        f"a file with the saved output{read_back} instead of re-running. "
        "NEVER pipe a build or test through tail/head/cat: the cap handles size "
        "and the pipe masks the exit code, as `cmd || echo failed` does; run it "
        "bare.\n"
        + background_bullet +
        "- A non-zero exit appends `[exit code N]` and flags an error; read it "
        "before retrying. In code mode the text is returned, not raised, so exit "
        "codes can be tested in Python (git merge-base, grep -q, test).\n"
        "- No output returns `(no output) [exit code N]`; 0 means SUCCESS, so do "
        "not re-run it to check, least of all after a merge, push or delete. That "
        "text is a NON-EMPTY string: in code mode test `'[exit code' in out`, "
        "never `if out:` or `out or fallback`.\n"
        "- Quote file paths that contain spaces."
        + (" Under Git Bash, write Windows paths with forward slashes or inside "
           "quotes so backslashes survive.\n" + windows_shell_bullet
           if windows else "\n")
    )


SPEC = ToolSpec(
    name="Bash",
    description=describe(),
    input_schema={
        "type": "object",
        "properties": {
            "command": {"type": "string", "description": "The command to execute."},
            "timeout": {
                "type": "number",
                "description": (
                    "Seconds before it is killed as a timeout error (default "
                    f"{DEFAULT_TIMEOUT_S:g}, at most {MAX_TIMEOUT_S:g})."
                ),
            },
            "cwd": {
                "type": "string",
                "description": CWD_PARAM,
            },
        },
        "required": ["command"],
    },
    risk="write",
    # Read-only commands (git status, ls, grep ...) are reported as safe per
    # call so the on_write policy does not prompt for them. See bash_risk.py.
    classify_risk=classify_bash_risk,
    session_scope=bash_session_scope,
)


# `cargo test | tail -20` on a command that printed nothing to the pipe reports
# tail's exit code (0) and no output — indistinguishable from a clean silent
# success. The description forbids the pipe; when it happens anyway and the
# result is the ambiguous empty one, say what it probably means.
_OUTPUT_PIPE_RE = re.compile(r"\|\s*(?:tail|head)\b")

_PIPE_ATE_OUTPUT = (
    "\nThe command pipes through tail/head: the pipe may have consumed the "
    "output and replaced the real exit code — re-run it without the pipe."
)


def _spawn_kwargs() -> dict[str, Any]:
    """Extra ``create_subprocess_exec`` kwargs so the tree can be killed later.

    POSIX: a fresh session (= fresh process group) lets ``os.killpg`` take out
    the shell *and* everything it spawned. Windows has no equivalent that
    ``asyncio`` exposes; a Job Object taken before the suspended shell runs
    holds the tree there instead (see ``fluid.tools.process_tree.spawn_tree``).
    On Windows the command also starts below normal priority unless
    ``FLUID_CHILD_NICE=0`` (see ``fluid.tools.priority``); on POSIX the
    handler lowers the new group's priority right after the spawn.
    """
    if sys.platform != "win32":
        return {"start_new_session": True}
    flags = priority_creationflags()
    return {"creationflags": flags} if flags else {}


def clamp_timeout(value: Any) -> float:
    """The timeout a call gets: the model's number held inside the bounds.

    A negative or zero timeout would kill every command at once; a huge one
    would let a hung command hold the turn for hours. Anything that is not a
    number falls back to the default. A number only milliseconds can explain is
    read as milliseconds: held to the maximum instead, a command meant to get
    two minutes hung for ten.
    """
    try:
        timeout = float(value)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_S
    if timeout != timeout:  # NaN
        return DEFAULT_TIMEOUT_S
    if timeout >= MILLISECONDS_FROM:
        timeout /= 1000
    return min(max(timeout, MIN_TIMEOUT_S), MAX_TIMEOUT_S)


class _Capture:
    """The first and last ``MAX_CAPTURE_BYTES // 2`` bytes of a command's output.

    Owned by the caller and filled by :func:`_read_capped`, so what was read
    before a timeout cancelled the reader is still there to show.
    """

    def __init__(self) -> None:
        self.head = bytearray()
        self.tail = bytearray()
        self.total = 0

    def add(self, chunk: bytes) -> None:
        half = MAX_CAPTURE_BYTES // 2
        self.total += len(chunk)
        take = max(0, min(len(chunk), half - len(self.head)))
        self.head += chunk[:take]
        self.tail += chunk[take:]
        if len(self.tail) > 2 * half:
            del self.tail[:-half]

    @property
    def dropped(self) -> int:
        """Bytes between head and tail that were never kept."""
        return self.total - len(self.head) - min(len(self.tail), MAX_CAPTURE_BYTES // 2)

    def value(self) -> bytes:
        tail = bytes(self.tail[-(MAX_CAPTURE_BYTES // 2):])
        if self.dropped:
            marker = f"\n... [{self.dropped} bytes dropped while streaming] ...\n".encode()
            return bytes(self.head) + marker + tail
        return bytes(self.head) + tail


async def _read_capped(stream: asyncio.StreamReader, capture: _Capture | None = None) -> bytes:
    """Drain ``stream`` keeping the first and last ``MAX_CAPTURE_BYTES // 2``.

    ``communicate()`` buffers everything a command prints, so a runaway
    command (a build in a loop, a log tail) grows the host without bound.
    The middle is dropped from memory as it streams past, and the result says
    so (see :func:`_render`).
    """
    capture = capture if capture is not None else _Capture()
    while chunk := await stream.read(65536):
        capture.add(chunk)
    return capture.value()


def _render(capture: _Capture, ctx: ToolCtx, *, timed_out: bool = False) -> str:
    """The captured output, ANSI-stripped and cut to the inline cap (the
    higher :data:`CELL_TRUNCATE_LIMIT` when a code-mode cell called it).

    Over the cap, the same cleaned text is spilled once and the marker names
    it. It says "full output" only when nothing was dropped while capturing.
    """
    text = strip_ansi(capture.value().decode(errors="replace"))
    saved_as = "output up to the timeout" if timed_out else "full output"
    note = ""
    if capture.dropped:
        saved_as = "captured " + saved_as.removeprefix("full ")
        note = f"the middle ~{capture.dropped:,} bytes were not captured"
    # A timeout's partial output is an error message, not a value: it keeps
    # the direct cap even in a cell.
    in_cell = current_call_in_cell.get() and not timed_out
    limit = CELL_TRUNCATE_LIMIT if in_cell else _TRUNCATE_LIMIT
    return truncate(
        text, limit, ctx=ctx, tool="Bash", head_share=_HEAD_SHARE, saved_as=saved_as, note=note)


async def handler(input: dict[str, Any], ctx: ToolCtx) -> ToolOutcome:
    command = input["command"]
    timeout = clamp_timeout(input.get("timeout", DEFAULT_TIMEOUT_S))
    # Inside a cell the kernel cancels the call at its per-call ceiling, and a
    # cancelled call returns nothing. Read the time left now, on the input
    # that actually runs (after every hook and approval rewrite), and cut the
    # timeout so a timeout lands first and keeps the output (#1549).
    held = ""
    time_left = current_call_time_left.get()
    if time_left is not None:
        room = math.floor((time_left() - KILL_GRACE_S) * 10) / 10
        if room < MIN_TIMEOUT_S:
            return ToolOutcome(
                text=(
                    "Bash was not run: this cell's per-call ceiling has too "
                    "little time left for it. Call Bash outside the cell, or "
                    "give the cell a longer timeout."
                ),
                is_error=True,
            )
        if room < timeout:
            held = (
                f" (cut from {timeout:g}s to fit the time left on this cell's "
                "per-call ceiling; a longer run belongs outside the cell)")
            timeout = room
    cwd = shell_cwd(input.get("cwd"), ctx.cwd)
    if problem := cwd_problem(input.get("cwd"), cwd):
        return ToolOutcome(text=problem, is_error=True)
    # The settings stack's ``env`` (ctx.extra["settings_env"], set by the
    # loader) rides on top of the process environment for the child only;
    # os.environ itself is never changed. The inherited part is scrubbed of
    # host secrets first (see fluid.tools.child_env); settings env is a
    # deliberate hand-over and is layered on unchanged.
    # Git settings a repository's own config cannot override go on last.
    env = shell_env(ctx.extra.get("settings_env"))
    # Ask the child not to colourise; anything that ignores the hint gets
    # its escapes stripped from the captured output below.
    env.update(NO_COLOR="1", FORCE_COLOR="0")
    # Under Docker agent isolation the command starts through the spawn
    # runner as the agent account; otherwise all three come back unchanged.
    # A failed stage hidden behind the last one (``pytest | tail``) is
    # reported, never changed: see fluid.tools.shell.pipeline_report_command.
    shell_argv = await asyncio.to_thread(pipeline_argv, command, resolve_shell())
    argv, cwd, env = agent_runner.wrap(shell_argv, cwd, env)
    # Windows: the job that lets a kill reach descendants whose parent
    # exited, taken before the shell runs so none can start outside it.
    proc, job = await spawn_tree(
        *argv,
        # No stdin, as the description promises: a command that reads it
        # gets EOF instead of the user's next keystrokes.
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        cwd=cwd,
        env=env,
        **_spawn_kwargs(),
    )
    # Below the host's priority so a test run or build cannot starve the
    # host's event loop; it still gets all idle CPU. No-op on Windows (the
    # creationflags above do it there) and when FLUID_CHILD_NICE=0.
    lower_process_group_priority(proc.pid)
    # And the first thing the kernel kills when the host runs out of memory.
    raise_oom_score_adj(proc.pid)
    assert proc.stdout is not None
    capture = _Capture()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    try:
        await asyncio.wait_for(_read_capped(proc.stdout, capture), timeout=timeout)
        # One deadline for the whole run: a command that closes its output
        # and then hangs gets the time left, not a second full timeout.
        await asyncio.wait_for(proc.wait(), timeout=max(0.0, deadline - loop.time()))
    except TimeoutError:
        # Killed even when the shell already exited and only a descendant is
        # left holding the output pipe (the usual way a run hangs here).
        # "Terminated" only when the whole tree is known to have exited, which
        # only a Windows job can show. A process that left the command's
        # process group or session escapes the kill, and the output pipe still
        # reaches EOF when it redirected its output.
        exited = await kill_tree(proc, job, confirm=True)
        job = None
        drained = False
        with contextlib.suppress(TimeoutError, OSError):
            # What the command wrote just before the kill is still in the pipe.
            await asyncio.wait_for(_read_capped(proc.stdout, capture), timeout=_DRAIN_S)
            drained = True
        if exited and drained:
            ended = " and was terminated."
        elif not drained:
            # A pipe still held open is evidence of a survivor.
            ended = (
                "; termination was attempted, but a process it started still "
                "holds its output and may still be running (one that left the "
                "command's process group, as `timeout` without --foreground "
                "does). Check for it before re-running."
            )
        else:
            ended = (
                "; termination was attempted, but whether everything it "
                "started has exited cannot be confirmed (a process that left "
                "the command's process group or session, as `timeout` without "
                "--foreground or a daemon does, survives the kill even when "
                "its output goes to a file). Check for it before re-running."
            )
        # Say what the retry should change rather than leaving the model to
        # re-run the same command, and show what it printed before the kill:
        # the error that explains a hang is usually the last thing printed.
        text = (
            f"command timed out after {timeout:g}s{held}{ended} Raise "
            "the timeout parameter for a genuinely long command, narrow "
            "the command's scope, or use Monitor for a long-running job "
            + ("(not for a server that must stay up after this run ends: only "
               "that one is started detached). Do not append & to anything else, "
               "or poll for completion. "
               if ctx.extra.get(ONE_SHOT_RUN_KEY) else
               "(serves=true only for a service meant to stay up). Do not "
               "append & or poll for completion. ")
            + "Inspect any partial effects "
            "before retrying a command that may have changed state."
        )
        partial = _render(capture, ctx, timed_out=True)
        if partial.strip():
            text += "\n" + fence_shell_output(
                partial,
                "Bash partial output (command timed out; output up to the timeout, may be incomplete)")
        return ToolOutcome(text=text, is_error=True)
    except asyncio.CancelledError:
        # Any cancellation (a user stop, a turn cancel, a host deadline): this
        # task is being torn down mid-await and nothing downstream will ever
        # reap the process, so kill the tree here and let the cancellation
        # keep propagating. Nothing is spilled and nothing is claimed: the
        # file is written only for a finished result.
        await kill_tree(proc, job)
        job = None
        partial_output = ctx.extra.get("partial_output")
        if partial_output is not None:
            # The engine may keep the turn going ("Send now"): leave it what
            # the command had printed.
            partial = _render(capture, ctx, timed_out=True)
            if partial.strip():
                partial_output.append(fence_shell_output(
                    partial, "Bash partial output (stopped by the user; may be incomplete)"))
        raise
    except BaseException:
        # Any other abnormal exit (an exception out of the reader) must not
        # orphan the tree either, whether or not the shell is still alive.
        await kill_tree(proc, job)
        job = None
        raise
    # A command that finished on its own keeps whatever it left running.
    release_tree(job)
    text = _render(capture, ctx)
    code = proc.returncode or 0
    if not text.strip():
        # A bare "(no output)" is the one result that says nothing about what
        # happened: a silent success and a silent failure read identically, and
        # a `gh pr merge` that already went through invites a retry. Whenever
        # there is no output to judge by, the status is the whole answer.
        note = (
            _PIPE_ATE_OUTPUT
            if code == 0 and _OUTPUT_PIPE_RE.search(command)
            else ""
        )
        return ToolOutcome(
            text=f"(no output) [exit code {code}]{note}",
            is_error=bool(code),
            soft_error=bool(code),
            shell_result=(text, code),
        )
    if code:
        return ToolOutcome(
            text=f"{text.rstrip()}\n[exit code {code}]",
            is_error=True,
            soft_error=True,
            shell_result=(text, code),
        )
    return ToolOutcome(text=text, shell_result=(text, code))
