"""Which shell runs Bash and Monitor commands.

Models write POSIX shell far more reliably than cmd.exe, and the read-only
classifier in ``bash_risk`` parses POSIX syntax. Claude Code runs its Bash tool
through Git Bash on Windows for the same reason, so fluid does too: when Git
Bash is installed, commands go through ``bash.exe -c``; only when it is missing
do they fall back to ``cmd.exe``. On POSIX the user's ``$SHELL`` is used when it
is a Bourne-style shell, otherwise ``/bin/sh``.

:func:`resolve_shell` is cached for the process; :func:`describe` renders the
``Shell:`` line of the environment block so the prompt always names the shell
that actually runs, with the syntax the model should write for it.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

ENV_OVERRIDE = "FLUID_SHELL"

_POSIX_SHELL_NAMES = {"sh", "bash", "zsh", "dash", "ash", "ksh"}


@dataclass(frozen=True)
class ShellInfo:
    """How to launch a command string: ``argv_prefix + [command]``."""

    name: str  # "posix" | "git-bash" | "cmd"
    path: str
    argv_prefix: tuple[str, ...]

    @property
    def posix(self) -> bool:
        return self.name != "cmd"


def _is_wsl_bash(candidate: str) -> bool:
    """``System32\\bash.exe`` is the WSL launcher, not a shell for this host."""
    parts = [p.lower() for p in Path(candidate).parts]
    return "system32" in parts


def _windows_candidates() -> list[str]:
    env = os.environ
    found: list[str] = []
    override = env.get(ENV_OVERRIDE)
    if override:
        found.append(override)
    for root_var in ("ProgramFiles", "ProgramFiles(x86)"):
        root = env.get(root_var)
        if root:
            found.append(os.path.join(root, "Git", "bin", "bash.exe"))
    local = env.get("LOCALAPPDATA")
    if local:
        found.append(os.path.join(local, "Programs", "Git", "bin", "bash.exe"))
    on_path = shutil.which("bash.exe") or shutil.which("bash")
    if on_path:
        found.append(on_path)
    return found


def _resolve_windows() -> ShellInfo:
    for candidate in _windows_candidates():
        if _is_wsl_bash(candidate):
            continue
        if os.path.isfile(candidate):
            return ShellInfo(name="git-bash", path=candidate, argv_prefix=(candidate, "-c"))
    comspec = os.environ.get("COMSPEC") or "cmd.exe"
    return ShellInfo(name="cmd", path=comspec, argv_prefix=(comspec, "/d", "/s", "/c"))


def _resolve_posix() -> ShellInfo:
    user_shell = os.environ.get("SHELL") or ""
    if (
        user_shell
        and os.path.basename(user_shell) in _POSIX_SHELL_NAMES
        and os.path.isfile(user_shell)
    ):
        path = user_shell
    else:
        path = "/bin/sh"
    return ShellInfo(name="posix", path=path, argv_prefix=(path, "-c"))


@lru_cache(maxsize=1)
def resolve_shell() -> ShellInfo:
    """The shell the Bash and Monitor tools run commands through (cached)."""
    if sys.platform == "win32" or os.name == "nt":
        return _resolve_windows()
    return _resolve_posix()


# ── A failed pipeline stage hidden behind the last one ──
#
# Without pipefail a shell reports only the last stage of a pipeline, so
# ``pytest | tail -20`` exits 0 when the tests failed. pipefail is not the
# answer: it changes how the command runs (``seq 1 200000 | head -1 && echo
# next`` stops before ``next``, ``if … | grep -q`` takes the wrong branch).
# Instead the command runs exactly as written, and this snippet, appended on
# its own line, reads the statuses of the last pipeline it executed. Only
# when the command ended with status 0, started no background job, the last
# stage of that pipeline exited 0 and an earlier stage exited non-zero
# (other than 141, the SIGPIPE a stage gets when ``head`` stops reading) does
# it print one line naming the stage and exit with that stage's status;
# otherwise it exits with the command's own status. (``! a | b`` can end 0
# with its last stage failed: nothing is hidden there. After a background
# job PIPESTATUS may describe an earlier pipeline, so ``$!`` being set means
# nothing is reported.) An EXIT trap that arrived without the word ``trap``
# in the command (a sourced file) keeps the command's status: the trap reads
# ``$?``. (In POSIX mode bash shows a reset EXIT trap inside ``$( )``, so
# there nothing is reported either.) The note is printed only when the
# status is changed, never beside a kept one.
#
# It must be the first thing to run after the command (any command resets
# PIPESTATUS) and bash only: dash has no PIPESTATUS and rejects the array
# syntax. It runs no command that can fail or fire an ERR trap: assignments,
# arithmetic and ``[[ ]]`` conditions, a note whose failure is absorbed, and
# ``exit``. Its stderr, where xtrace writes, is /dev/null; the note leaves on
# fd 3, a copy of the real stderr, and when that copy cannot be made (stderr
# closed) the note is dropped and the status logic runs the same.
PIPELINE_SIGPIPE_STATUS = 141


def _report_snippet(leave: str) -> str:
    """The snippet, ending in ``leave`` (``exit``, or ``return`` inside the
    function of :func:`pipeline_report_bash_env`)."""
    return (
        '{ __fluid_rc=$? __fluid_ps=("${PIPESTATUS[@]}") __fluid_bg=${!:-}'
        " __fluid_i=0 __fluid_hit=0 __fluid_at=0\n"
        "while (( __fluid_rc == 0 && __fluid_hit == 0 && ${#__fluid_bg} == 0"
        " && __fluid_ps[${#__fluid_ps[@]} - 1] == 0 && __fluid_i < ${#__fluid_ps[@]} - 1 )); do\n"
        "if (( __fluid_ps[__fluid_i] != 0"
        f" && __fluid_ps[__fluid_i] != {PIPELINE_SIGPIPE_STATUS} )); then"
        " __fluid_hit=${__fluid_ps[__fluid_i]} __fluid_at=$((__fluid_i + 1)); fi\n"
        "__fluid_i=$((__fluid_i + 1))\n"
        "done\n"
        "__fluid_out=$__fluid_rc\n"
        "if (( __fluid_hit )) && [[ -z $(\\builtin trap -p EXIT) ]]; then __fluid_out=$__fluid_hit; fi\n"
        "} 2>/dev/null\n"
        "{ (( __fluid_out == __fluid_rc )) || \\builtin printf"
        " 'pipeline stage %d of %d exited %d; the last stage exited 0\\n'"
        ' "$__fluid_at" "${#__fluid_ps[@]}" "$__fluid_hit" >&3 || __fluid_at=0\n'
        f'\\builtin {leave} "$__fluid_out"; }} 3>&2 2>/dev/null || \\builtin {leave} "$__fluid_out"'
    )


PIPELINE_REPORT_SNIPPET = _report_snippet("exit")
# Claude Code runs ``eval '<command>' && pwd -P >| <file>``: the shell must
# go on to its ``pwd`` (how the CLI follows a ``cd``), so inside the function
# the snippet returns the status it would have exited with. A changed status
# is non-zero, so the CLI skips ``pwd`` exactly as after any failed command.
PIPELINE_REPORT_FUNCTION_SNIPPET = _report_snippet("return")

# Only plain commands get the snippet; everything else runs exactly as
# today. Left alone: no ``|``; longer than the cap (the snippet must not
# push a launch past E2BIG on Linux or the 32,767-character command line on
# Windows); ending in a backslash (it would join the appended line); not
# parsing cleanly on its own (an unbalanced quote or an unterminated
# here-document would swallow the appended line; a warning counts as not
# clean); and any command that could change what the snippet sees or does:
# the word ``trap`` (an EXIT trap reads ``$?`` and PIPESTATUS, an ERR or
# DEBUG trap would run around the snippet), ``alias`` (an alias can rename
# a reserved word the snippet uses), ``builtin`` (a function of that name
# would replace it), ``enable`` (it can switch off ``exit``), the names
# ``BASH_ALIASES`` (aliases without the word), ``BASH_XTRACEFD`` (xtrace
# leaving the snippet's /dev/null) and ``__fluid_`` (the snippet's own
# variables, which a ``readonly`` would break), and ``set``/``shopt``
# touching verbose (it echoes the snippet's lines as bash reads them; plain
# xtrace needs no gate, the snippet traces into /dev/null).
#
# One rule, two readers: :func:`_plain` here and :data:`PIPELINE_TEXT_GATE`
# inside Claude Code's shell are both built from the constants below and
# kept to ASCII (a word character is ``[A-Za-z0-9_-]``, a separator inside
# a ``set`` line is ASCII white space), so they decide alike on any text.
# ``set``/``shopt`` is read segment by segment (the text between ``\n``,
# ``;``, ``&`` and ``|``): from its first standalone ``set`` or ``shopt``,
# the words to the segment's end.
PIPELINE_REPORT_MAX_CHARS = 8192
_WORD_CHARS = "A-Za-z0-9_-"
_UNINSTRUMENTED_COMMANDS = ("trap", "alias", "builtin", "enable")
_UNINSTRUMENTED_NAMES = ("BASH_ALIASES", "BASH_XTRACEFD", "__fluid_")
_OPTION_COMMANDS = ("set", "shopt")
_SEGMENT_ENDS = "\n;&|"
_OPTION_SPACE = " \t\r\f\v"
_VERBOSE_WORD = "verbose"
_VERBOSE_FLAG_PATTERN = "[-+][A-Za-z]*v[A-Za-z]*"

_UNINSTRUMENTED_WORDS = re.compile(
    rf"(?:^|[^{_WORD_CHARS}])(?:{'|'.join(_UNINSTRUMENTED_COMMANDS)})(?:[^{_WORD_CHARS}]|$)"
)
_SEGMENT_SPLIT = re.compile(f"[{re.escape(_SEGMENT_ENDS)}]")
_OPTION_COMMAND = re.compile(
    rf"(?:^|[^{_WORD_CHARS}])(?:{'|'.join(_OPTION_COMMANDS)})((?:[^{_WORD_CHARS}].*)?)$", re.DOTALL,
)
_OPTION_WORD_SPLIT = re.compile(f"[{re.escape(_OPTION_SPACE)}]+")
_VERBOSE_FLAG = re.compile(_VERBOSE_FLAG_PATTERN)


def _is_bash(info: ShellInfo) -> bool:
    path = getattr(info, "path", "")
    return getattr(info, "posix", False) and os.path.basename(path).lower() in ("bash", "bash.exe")


def _plain(command: str) -> bool:
    """Whether the text alone allows the snippet (see above)."""
    if "|" not in command or len(command) > PIPELINE_REPORT_MAX_CHARS or command.endswith("\\"):
        return False
    if _UNINSTRUMENTED_WORDS.search(command) or any(n in command for n in _UNINSTRUMENTED_NAMES):
        return False
    for segment in _SEGMENT_SPLIT.split(command):
        options = _OPTION_COMMAND.search(segment)
        if options is None:
            continue
        for word in _OPTION_WORD_SPLIT.split(options.group(1)):
            if word == _VERBOSE_WORD or _VERBOSE_FLAG.fullmatch(word):
                return False
    return True


def _bash_quote(text: str) -> str:
    """``text`` as one bash word (ANSI-C quoted: holds any character)."""
    escaped = "".join(
        "\\\\" if ch == "\\" else "\\'" if ch == "'" else
        f"\\x{ord(ch):02x}" if ord(ch) < 0x20 or ord(ch) == 0x7F else ch
        for ch in text
    )
    return f"$'{escaped}'"


# :func:`_plain` as bash, for the text in ``$1``: run as ``"$BASH" -c GATE
# fluid "$command"`` (no startup file), it exits 0 with no output only when
# the command is plain and ``bash -n`` passes it without a word, as
# :func:`pipeline_report_command` requires. A fresh bash of its own: the
# command's shell keeps no variable and no locale change of it. C locale, so
# every class is bytes; a UTF-8 character counts once in the length (its
# continuation bytes are not counted), as Python counts it.
PIPELINE_TEXT_GATE = "\n".join([
    "{ \\builtin set +euvx -f +o posix; \\builtin shopt -u nocasematch",
    "if [[ ${LC_ALL+set} ]]; then __fluid_lc=$LC_ALL; fi",
    "LC_ALL=C",
    "__fluid_c=$1",
    f"__fluid_w={_bash_quote(f'(^|[^{_WORD_CHARS}])(' + '|'.join(_UNINSTRUMENTED_COMMANDS) + f')([^{_WORD_CHARS}]|$)')}",
    f"__fluid_o={_bash_quote(f'(^|[^{_WORD_CHARS}])(' + '|'.join(_OPTION_COMMANDS) + f')(([^{_WORD_CHARS}].*)?)$')}",
    f"__fluid_v={_bash_quote('^' + _VERBOSE_FLAG_PATTERN + '$')}",
    "[[ $__fluid_c == *'|'* && $__fluid_c != *'\\' ]] || \\builtin exit 1",
    "__fluid_n=${__fluid_c//[$'\\x80'-$'\\xbf']/}",
    f"(( ${{#__fluid_n}} <= {PIPELINE_REPORT_MAX_CHARS} )) || \\builtin exit 1",
    "[[ $__fluid_c =~ $__fluid_w ]] && \\builtin exit 1",
    *(f"[[ $__fluid_c == *{_bash_quote(name)}* ]] && \\builtin exit 1" for name in _UNINSTRUMENTED_NAMES),
    f"IFS={_bash_quote(_SEGMENT_ENDS)}",
    "for __fluid_s in $__fluid_c; do",
    "  [[ $__fluid_s =~ $__fluid_o ]] || \\builtin continue",
    f"  IFS={_bash_quote(_OPTION_SPACE)}",
    "  for __fluid_x in ${BASH_REMATCH[3]}; do",
    f"    [[ $__fluid_x == {_VERBOSE_WORD} || $__fluid_x =~ $__fluid_v ]] && \\builtin exit 1",
    "  done",
    "done",
    "if [[ ${__fluid_lc+set} ]]; then LC_ALL=$__fluid_lc; else \\builtin unset LC_ALL; fi",
    "\\builtin unset BASH_ENV ENV; } 2>/dev/null",
    '\\builtin exec "$BASH" -n -c "$1"',
])


def _parses_cleanly(command: str, info: ShellInfo) -> bool:
    """``bash -n``: nothing of the command runs, and any message means no."""
    env = {k: v for k, v in os.environ.items() if k not in ("BASH_ENV", "ENV")}
    try:
        done = subprocess.run(
            [info.path, "-n", "-c", command],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=5, env=env, check=False,
            **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}),
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return done.returncode == 0 and not done.stdout and not done.stderr


def pipeline_report_command(command: str, info: ShellInfo | None = None) -> str | None:
    """``command`` with :data:`PIPELINE_REPORT_SNIPPET` on a line after it,
    or None when it must run exactly as given.

    Unchanged: a shell other than bash, and every command that is not plain
    (see above). Blocking (the parse check starts bash): async callers run
    it in a thread."""
    info = info or resolve_shell()
    if not _is_bash(info) or not _plain(command) or not _parses_cleanly(command, info):
        return None
    return f"{command}\n{PIPELINE_REPORT_SNIPPET}"


def pipeline_argv(command: str, info: ShellInfo | None = None) -> list[str]:
    """The argv that runs ``command`` and reports a hidden failed stage.

    Byte-for-byte ``[*argv_prefix, command]`` wherever
    :func:`pipeline_report_command` leaves the command alone."""
    info = info or resolve_shell()
    return [*info.argv_prefix, pipeline_report_command(command, info) or command]


# ── The same report on Claude Code's own Bash tool ──
#
# The CLI runs each command as ``bash -c "source <snapshot> 2>/dev/null ||
# true && … && eval '<command>' < /dev/null && pwd -P >| <file>"`` and builds
# the snapshot once per process, in a bash whose ``-c`` text sets
# ``SNAPSHOT_FILE=``, saving every shell function that bash has (only once
# it has sourced a startup file of the user's). That snapshot bash reads
# ``BASH_ENV``; a tool shell may not (with a socket on stdin and ``SHLVL``
# unset bash reads ``~/.bashrc`` instead). So the startup file below defines
# a function named ``eval`` in the snapshot bash alone, the snapshot carries
# it into every tool shell, and the CLI's own top-level ``eval '<command>'``
# calls it. The permission check, hooks, transcript and UI only ever see the
# command the model wrote: nothing is rewritten where the CLI can see it.
# The snapshot bash's ``-c`` text begins with ``SNAPSHOT_FILE=`` (checked on
# 2.1.286 to 2.1.335); a tool shell's begins with ``source <snapshot>``, so
# a command that sets ``SNAPSHOT_FILE=`` itself is never taken for it.
PIPELINE_SNAPSHOT_MARK = "SNAPSHOT_FILE="


def pipeline_report_bash_env() -> str:
    """The ``BASH_ENV`` startup file for one Claude Code process.

    Only for a CLI started with no ``BASH_ENV`` of the user's
    (``DelegatedLoop._pipeline_report_env``): every bash that reads it
    unsets ``BASH_ENV``, so nothing it starts sees this file, and only the
    CLI's snapshot bash also gets the function. Called from the top level
    with one argument (the CLI's call), in a tool shell, the function removes
    itself (so an ``eval`` inside the command, a sourced file or a function
    is the builtin), unsets ``BASH_ENV``, and evaluates the command with
    :data:`PIPELINE_REPORT_FUNCTION_SNIPPET` on a line after it when
    :data:`PIPELINE_TEXT_GATE` passes it, else exactly as written. The
    command runs with no positional parameters and no variable of the
    function set, as at the top level. Any other call (the snapshot's own
    ``eval`` lines, one in the snapshot bash) is ``builtin eval "$@"``.

    The command runs inside the function, which the owner accepted: shell
    error messages name the snapshot file and a line in it where they named
    ``bash`` and the command's line; a top-level ``return`` or ``local``
    works instead of failing; FUNCNAME, BASH_SOURCE and ``caller`` show the
    function. A CLI that stops calling plain ``eval`` or saving functions,
    and a user with no startup file, get the command exactly as before."""
    snapshot = f"${{BASH_EXECUTION_STRING-}} == {PIPELINE_SNAPSHOT_MARK}*"
    lines = [
        "# Written by Fluid for one Claude Code process: reports a pipeline stage",
        "# that failed behind a last stage that exited 0. See fluid/tools/shell.py.",
        "\\builtin unset BASH_ENV",
        f"if [[ {snapshot} ]]; then",
        "eval() {",
        '  \\builtin set -- "$_" "$@"',
        "  if [[ $# -ne 2 || ${#FUNCNAME[@]} -gt 2 || ${FUNCNAME[1]-main} != main"
        f" || {snapshot} ]]; then",
        "    \\builtin shift",
        '    \\builtin eval "$@"',
        "    \\builtin return",
        "  fi",
        "  \\builtin unset -f eval",
        "  \\builtin unset BASH_ENV",
        f"  if [[ $2 == *'|'* && $(BASH_ENV= ENV= \"$BASH\" -c {shlex.quote(PIPELINE_TEXT_GATE)}"
        ' fluid "$2" 2>&1 </dev/null; \\builtin echo "/$?") == /0 ]]; then',
        f"    \\builtin set -- \"$1\" \"$2\"$'\\n'{shlex.quote(PIPELINE_REPORT_FUNCTION_SNIPPET)}",
        "  fi",
        # No positional parameter, and ``$_`` as the CLI's line left it.
        '  \\builtin eval "\\\\builtin set --; \\\\builtin : $(\\builtin printf %q "$1")"$\'\\n\'"$2"',
        "}",
        "fi",
        "",
    ]
    return "\n".join(lines)


def bash_env_value(path: str) -> str:
    """``path`` as the value of ``BASH_ENV``: bash expands the value as if
    double-quoted, and Git Bash reads ``C:/…`` but not every ``C:\\…``."""
    if os.name == "nt":
        path = Path(path).as_posix()
    return path.replace("\\", "\\\\").replace("$", "\\$").replace("`", "\\`").replace('"', '\\"')


def claude_code_bash(env: Mapping[str, str]) -> ShellInfo | None:
    """The bash Claude Code's own Bash tool runs commands through, given the
    CLI's environment, or None when it would run another shell.

    Not :func:`resolve_shell`: Claude Code honours ``CLAUDE_CODE_SHELL``, then a
    bash or zsh ``$SHELL``, and otherwise finds bash itself (checked on the
    real CLI: with ``SHELL=/bin/sh`` or no ``SHELL`` it still ran bash). On
    Windows the CLI runs Git Bash, from ``CLAUDE_CODE_GIT_BASH_PATH`` when
    that is set (a path that is not a file: None, the CLI will not use it)."""
    if sys.platform == "win32" or os.name == "nt":
        override = env.get("CLAUDE_CODE_GIT_BASH_PATH")
        if override:
            if not os.path.isfile(override):
                return None
            return ShellInfo(name="git-bash", path=override, argv_prefix=(override, "-c"))
        info = _resolve_windows()
        return info if info.name == "git-bash" else None
    for candidate in (env.get("CLAUDE_CODE_SHELL"), env.get("SHELL")):
        if not candidate:
            continue
        name = os.path.basename(candidate)
        if name == "bash" and os.path.isfile(candidate):
            return ShellInfo(name="posix", path=candidate, argv_prefix=(candidate, "-c"))
        if name == "zsh" or candidate == env.get("CLAUDE_CODE_SHELL"):
            return None
    found = shutil.which("bash", path=env.get("PATH"))
    return ShellInfo(name="posix", path=found, argv_prefix=(found, "-c")) if found else None


def describe(info: ShellInfo | None = None) -> str:
    """The text after ``Shell:`` in the environment block."""
    info = info or resolve_shell()
    if info.name == "git-bash":
        return (
            f"Git Bash ({info.path}): the Bash tool runs POSIX sh syntax; "
            "Windows paths with backslashes must be quoted or written with "
            "forward slashes"
        )
    if info.name == "cmd":
        return (
            f"cmd.exe ({info.path}): the Bash tool uses Windows cmd syntax, not "
            "PowerShell or POSIX shell syntax"
        )
    return f"{info.path} (the Bash tool uses POSIX shell syntax)"
