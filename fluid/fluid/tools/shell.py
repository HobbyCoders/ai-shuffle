"""Which shell runs Bash and Monitor commands.

Models write POSIX shell far more reliably than cmd.exe, and the read-only
classifier in ``bash_risk`` parses POSIX syntax. Claude Code runs its Bash tool
through Git Bash on Windows for the same reason, so fluid does too: when Git
Bash is installed, commands go through ``bash.exe -c``; only when it is missing
do they fall back to ``cmd.exe``. On POSIX the user's ``$SHELL`` is used when it
names an existing bash, zsh or ksh. Otherwise (unset, missing, ``sh``/``dash``/
``ash``, or not Bourne-style such as fish) bash is used when it is installed:
the tool is called Bash, models write bash syntax, and a failed pipeline stage
behind ``tail`` is reported only under bash (see below). Without bash it is an
existing Bourne-style ``$SHELL``, else ``/bin/sh``.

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
from pathlib import Path, PurePath
from typing import Any

ENV_OVERRIDE = "FLUID_SHELL"

_POSIX_SHELL_NAMES = {"sh", "bash", "zsh", "dash", "ash", "ksh"}
# A ``$SHELL`` someone chose to work in; kept as it is.
_INTERACTIVE_SHELL_NAMES = {"bash", "zsh", "ksh"}
# Where bash is looked for when PATH has none.
_BASH_FALLBACKS = ("/bin/bash", "/usr/bin/bash")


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


def _installed_bash() -> str | None:
    """bash on PATH, else at a fixed location: an absolute path to a file."""
    for candidate in (shutil.which("bash"), *_BASH_FALLBACKS):
        if candidate and os.path.isabs(candidate) and os.path.isfile(candidate):
            return candidate
    return None


def _resolve_posix() -> ShellInfo:
    user_shell = os.environ.get("SHELL") or ""
    name = os.path.basename(user_shell)
    usable = bool(user_shell) and name in _POSIX_SHELL_NAMES and os.path.isfile(user_shell)
    if usable and name in _INTERACTIVE_SHELL_NAMES:
        path = user_shell
    else:
        path = _installed_bash() or (user_shell if usable else "/bin/sh")
    return ShellInfo(name="posix", path=path, argv_prefix=(path, "-c"))


@lru_cache(maxsize=1)
def resolve_shell() -> ShellInfo:
    """The shell the Bash and Monitor tools run commands through (cached)."""
    if sys.platform == "win32" or os.name == "nt":
        return _resolve_windows()
    return _resolve_posix()


# ── Where a command starts ──


def shell_cwd(requested: Any, session_cwd: str | None) -> str | None:
    """The folder a Bash or Monitor call's ``cwd`` names.

    The one rule for running the command and for every check made on it
    first, so both speak of the same folder. No ``cwd`` is the session's
    folder and an absolute one is kept as written. A relative one starts from
    the session's folder, never from this process's own, which for a host
    that serves many sessions is its install folder (#2336). ``~`` is not
    expanded, as in the file tools. ``..`` is resolved here, with links
    followed, so that a check reads the folder the kernel would open.

    None when the text names no folder: a relative path in a session without
    one, a Windows path relative to a drive (``C:sub``), which only this
    process's own state could complete, or a ``..`` past something that is
    not a folder (``missing/..``), which resolving would quietly drop.
    """
    if not requested:
        return session_cwd
    if not isinstance(requested, (str, os.PathLike)):
        return None
    path = PurePath(requested)
    if path.is_absolute():
        return os.fspath(requested)
    if path.drive or not session_cwd:
        return None
    if not path.parts:  # "."
        return session_cwd
    joined = os.path.join(session_cwd, str(path))
    if ".." not in path.parts:
        return joined
    folder = session_cwd
    for part in path.parts:
        folder = os.path.join(folder, part)
        if not os.path.isdir(folder):
            return None
    try:
        return os.path.realpath(joined)
    except (OSError, ValueError):
        return None


def cwd_problem(requested: Any, cwd: str | None) -> str | None:
    """Why a command cannot start in ``cwd`` (:func:`shell_cwd` of
    ``requested``), or None. Only a ``cwd`` that had to be resolved is looked
    at; a missing absolute folder fails at the spawn, which names it."""
    if not requested:
        return None
    if cwd is None:
        return (
            f"Nothing was run: cwd {str(requested)!r} cannot be followed from this "
            "session's folder; every part of it must be an existing directory. "
            "Pass an absolute path."
        )
    if cwd != str(requested) and not os.path.isdir(cwd):
        return (
            f"Nothing was run: cwd {str(requested)!r} is relative to the session's "
            f"folder, and {cwd} is not an existing directory. `~` and variables "
            "are not expanded in cwd."
        )
    return None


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

PIPELINE_REPORT_SNIPPET = (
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
    '\\builtin exit "$__fluid_out"; } 3>&2 2>/dev/null || \\builtin exit "$__fluid_out"'
)

# Claude Code runs ``eval '<command>' < /dev/null && pwd -P >| <file>``: the
# shell must go on to its ``pwd`` (how the CLI follows a ``cd``) whenever the
# command ended 0. So the snippet it gets leaves only with a non-zero status
# (the CLI's ``&& pwd`` would be skipped then anyway, and nothing else
# follows it on the line) and otherwise ends with status 0, as the command
# did. The status rule is main's, unchanged.
PIPELINE_REPORT_CLI_SNIPPET = PIPELINE_REPORT_SNIPPET.replace(
    '\\builtin exit "$__fluid_out"', '(( __fluid_out == 0 )) || \\builtin exit "$__fluid_out"'
)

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
PIPELINE_REPORT_MAX_CHARS = 8192
_UNINSTRUMENTED_WORDS = re.compile(
    r"(?<![\w-])(?:trap|alias|builtin|enable)(?![\w-])|BASH_ALIASES|BASH_XTRACEFD|__fluid_"
)
_OPTION_COMMAND = re.compile(r"(?<![\w-])(?:set|shopt)(?![\w-])([^\n;&|]*)")
_VERBOSE_FLAG = re.compile(r"[-+][A-Za-z]*v[A-Za-z]*")


def _is_bash(info: ShellInfo) -> bool:
    path = getattr(info, "path", "")
    return getattr(info, "posix", False) and os.path.basename(path).lower() in ("bash", "bash.exe")


def _plain(command: str) -> bool:
    """Whether the text alone allows the snippet (see above)."""
    if "|" not in command or len(command) > PIPELINE_REPORT_MAX_CHARS or command.endswith("\\"):
        return False
    if _UNINSTRUMENTED_WORDS.search(command):
        return False
    for options in _OPTION_COMMAND.finditer(command):
        for word in options.group(1).split():
            if word == "verbose" or _VERBOSE_FLAG.fullmatch(word):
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


# :func:`_plain` as bash, for the text in ``$1``, for Claude Code's shell:
# run as ``"$BASH" -c GATE fluid "$command"`` (no startup file), it exits 0
# with no output only when the command is plain and ``bash -n`` passes it
# without a word, as :func:`pipeline_report_command` requires. It may refuse
# more than :func:`_plain`, never less. It runs in the C locale, so every
# class is bytes: a word character is ``[A-Za-z0-9_-]`` and any other byte
# (each byte of a non-ASCII character too) ends a word. Python's ``\w`` takes
# in more characters, so every word Python finds standing alone the gate
# finds too (``例alias`` is a word to Python, ``alias`` alone to the gate).
# ``set``/``shopt`` is read at every place it stands alone in a segment (the
# text between ``\n``, ``;``, ``&`` and ``|``), the words from there to the
# segment's end split on ASCII white space; a segment with a byte Python
# could also split on (``\x1c``-``\x1f``, non-ASCII) after it is refused. A
# UTF-8 character counts once in the length (its continuation bytes are not
# counted), as Python counts it. A fresh bash of its own: the command's
# shell keeps no variable and no locale change of it.
_WORD_CHARS = "A-Za-z0-9_-"
_UNINSTRUMENTED_COMMANDS = ("trap", "alias", "builtin", "enable")
_UNINSTRUMENTED_NAMES = ("BASH_ALIASES", "BASH_XTRACEFD", "__fluid_")
_OPTION_COMMANDS = ("set", "shopt")
_SEGMENT_ENDS = "\n;&|"
_OPTION_SPACE = " \t\r\f\v"
_VERBOSE_WORD = "verbose"
_VERBOSE_FLAG_PATTERN = "[-+][A-Za-z]*v[A-Za-z]*"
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
    "  while [[ $__fluid_s =~ $__fluid_o ]]; do",
    "    __fluid_s=${BASH_REMATCH[3]}",
    "    [[ $__fluid_s == *[$'\\x1c'-$'\\x1f'$'\\x80'-$'\\xff']* ]] && \\builtin exit 1",
    f"    IFS={_bash_quote(_OPTION_SPACE)}",
    "    for __fluid_x in $__fluid_s; do",
    f"      [[ $__fluid_x == {_VERBOSE_WORD} || $__fluid_x =~ $__fluid_v ]] && \\builtin exit 1",
    "    done",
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
# the snapshot once per process, in a bash whose ``-c`` text begins with
# ``SNAPSHOT_FILE=`` (checked on 2.1.286 to 2.1.335; a tool shell's begins
# with ``source <snapshot>``), saving every shell function that bash has,
# but only when the user has the bash startup file it sources
# (:func:`claude_code_saves_functions`). That snapshot bash reads
# ``BASH_ENV``, so the startup file below defines a function named ``eval``
# in it alone, the snapshot carries it into every tool shell, and the CLI's
# own top-level ``eval '<command>'`` calls it. The function is only a
# trigger: the user's command never runs in it. It re-executes the same
# bash on the same line with Fluid's file as ``BASH_ENV``; that file is read
# before bash parses the line and defines an alias named ``eval``, so the
# CLI's ``eval`` word becomes code that removes the alias and the function
# and then calls the builtin ``eval`` at the top level, exactly as the stock
# CLI does. The permission check, hooks, transcript and UI only ever see the
# command the model wrote: nothing is rewritten where the CLI can see it.
PIPELINE_SNAPSHOT_MARK = "SNAPSHOT_FILE="
# Set only for the re-executed shell, and unset before the command runs, to
# ``<on|off>:<u|s<value>>``: the tool shell's ``expand_aliases`` state and
# its ``SHLVL`` (``u`` unset, else ``s`` and the value).
PIPELINE_REEXEC_MARK = "__FLUID_PIPELINE_REEXEC"

def _cli_alias() -> str:
    """What the CLI's ``eval`` word becomes in the re-executed shell: remove
    the alias and the function, put ``expand_aliases`` back, unset the mark,
    and leave ``$_`` as the line left it (after ``eval`` returns, ``$_`` is
    its last argument; cut at the first control character, so nothing of it
    can end the ``#`` comment), then ``eval`` the command with the builtin."""
    mark = PIPELINE_REEXEC_MARK
    cleanup = (
        "{ \\builtin unalias eval; \\builtin unset -f eval;"
        f" if [[ ${{{mark}%%:*}} == off ]]; then \\builtin shopt -u expand_aliases; fi;"
        f" \\builtin unset {mark}; }} >/dev/null 2>&1; \\builtin :"
    )
    # The last word is a bare ``eval``: bash does not expand an alias inside
    # its own text, and the cleanup has removed the function by the time it
    # runs, so it is the builtin. ``\builtin eval`` there would make bash
    # start the simple command one word earlier and number the lines of a
    # multi-line command one lower than the stock CLI does.
    return f'\\builtin eval {shlex.quote(cleanup)} "#" "${{_%%[[:cntrl:]]*}}" && eval'


def _ansi_c_word(text: str) -> str:
    """``text`` as a bash ``$'...'`` quoted part whose raw text holds no
    newline. Bash numbers an ``eval``'s lines from the line on which eval's
    argument ends, so the check, joined straight onto the command's own
    quoted word (left as the CLI wrote it) in this form, leaves the command's
    line numbers exactly as on the stock CLI; with a literal newline before
    it, every line would be numbered one plus the check's length higher."""
    out = []
    for ch in text:
        if ch in "\\'":
            out.append("\\" + ch)
        elif ch == "\n":
            out.append("\\n")
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\x{ord(ch):02x}")
        else:
            out.append(ch)
    return "$'" + "".join(out) + "'"


def pipeline_report_bash_env(value: str, *, direct: bool = False) -> str:
    """The ``BASH_ENV`` startup file for one Claude Code process, whose
    ``BASH_ENV`` is ``value`` (:func:`bash_env_value` of the file's path).

    Only for a CLI started with no ``BASH_ENV`` of the user's and whose
    snapshot will carry functions (``DelegatedLoop._pipeline_report_env``).
    Every bash that reads it unsets ``BASH_ENV``, so nothing it starts sees
    this file. In the CLI's snapshot bash it also defines the trigger
    function ``eval``. Called from the top level with one argument (the
    CLI's call) in a tool shell, the function re-executes the same bash
    (``exec -a "$0" "$BASH" -c <line>``) with :data:`PIPELINE_REEXEC_MARK`
    and ``BASH_ENV`` set to this file. The line is ``$BASH_EXECUTION_STRING``
    unchanged, or, when :data:`PIPELINE_TEXT_GATE` passes the command and
    pure string comparison shows the line is exactly ``<head> eval <Q> <
    /dev/null && pwd -P >| <tail>`` with ``<Q>`` the single-quoted command
    (``'"'"'`` or ``'\\''`` escapes), the same line with a newline and
    :data:`PIPELINE_REPORT_CLI_SNIPPET` joined onto ``<Q>`` as one
    ``$'...'`` part (:func:`_ansi_c_word`), so eval gets the command, a
    newline and the check, and numbers the command's lines as stock. In the
    re-executed shell this file sees the mark and defines the alias of
    :func:`_cli_alias`, so the command runs at the top level through the
    builtin, as on the stock CLI. Any other call (the snapshot's own
    ``eval`` lines, one in the snapshot bash, a nested one) is ``builtin
    eval "$@"``.

    The line the CLI writes ends ``eval <Q> < /dev/null && pwd -P >|
    <file>``, or ``eval <Q> && pwd -P >| <file>`` when the command has its
    own stdin redirect (a ``<`` file, a here-document or here-string; seen on
    2.1.286 to 2.1.335); both are matched, each by exact comparison. The
    re-executed shell keeps the tool shell's stdin. It starts with
    ``SHLVL=2`` (``exec`` lowers it by one, the new bash raises it), so bash
    never takes it for a remote shell (a socket on stdin and ``SHLVL`` below
    2), which reads ``~/.bashrc`` and skips ``BASH_ENV``; the tool shell's
    ``SHLVL`` (or its absence) rides in the mark and is put back before the
    line runs, and after a failed ``exec``.

    Last resort only: a call with the mark still set means the re-executed
    shell did not read this file; the function then removes itself, unsets
    the mark and ``BASH_ENV``, and evaluates the command inside the
    function, with no positional parameters. Only a failed ``exec`` (or
    this file gone) reaches it. The other reasons a ``bash -c`` skips
    ``BASH_ENV`` cannot: a remote shell, by the ``SHLVL`` above; posix mode
    (``POSIXLY_CORRECT``, ``posix`` in an exported ``SHELLOPTS``, the name
    ``sh``, ``set -o posix`` replayed by the snapshot), because the
    re-executed shell is posix only when the tool shell is, and a posix
    shell finds the special builtin ``eval`` before any function, so it
    never calls this one; privileged mode or differing real and effective
    ids, because ``exec`` passes on neither (a bash started that way resets
    its ids, and ``set -p`` reaches a new bash only through an exported
    ``SHELLOPTS``), and Fluid sets no ``BASH_ENV`` at all for a CLI whose
    environment exports ``SHELLOPTS`` or ``POSIXLY_CORRECT`` or whose ids
    differ (:func:`claude_code_snapshot_reads_bash_env`).

    Differences from the stock CLI, accepted: one extra ``exec`` per Bash
    call and the snapshot sourced twice; ``$BASH_EXECUTION_STRING`` holds the
    appended check for a gated command; where bash takes the tool shell for
    a remote shell (a socket on stdin and ``SHLVL`` below 2) the first shell
    reads ``~/.bashrc`` and the re-executed one (stdin ``/dev/null``) does
    not, so what ``~/.bashrc`` set that is neither exported nor in the
    snapshot is not visible to the command; after a reported failure the
    CLI skips its ``pwd -P``. No report for zsh, a one-shot loop, a
    ``BASH_ENV`` of the user's, or a POSIX host without a bash startup file.

    Git Bash need not have a profile to snapshot. Install the same trigger
    directly in the CLI tool shell, not in arbitrary child shells."""
    mark = PIPELINE_REEXEC_MARK
    # Windows Claude Code 2.1.346 wraps eval in a group and saves a Windows
    # cwd with a POSIX fallback. Match the literal suffix; never evaluate it.
    grouped = shlex.quote("; } && { case ${PWD-} in /?|/?/*|//*) false;; esac && pwd -PW 2>/dev/null >| ")
    passthrough = (
        "[[ $# -ne 1 || ${#FUNCNAME[@]} -gt 2 || ${FUNCNAME[1]-main} != main"
        f" || ${{BASH_EXECUTION_STRING-}} == {PIPELINE_SNAPSHOT_MARK}* ]]"
    )
    gate = (
        f"$(BASH_ENV= ENV= \"$BASH\" -c {shlex.quote(PIPELINE_TEXT_GATE)}"
        ' fluid "$1" 2>&1 </dev/null; \\builtin echo "/$?") == /0'
    )
    lines = [
        "# Written by Fluid for one Claude Code process: reports a pipeline stage",
        "# that failed behind a last stage that exited 0. See fluid/tools/shell.py.",
        "\\builtin unset BASH_ENV",
        f"if [[ ${{{mark}+set}} ]]; then",
        f"\\builtin export -n {mark}",
        f"case ${mark} in *:u) \\builtin unset SHLVL ;; *:s*) SHLVL=${{{mark}#*:s}} ;; esac",
        "\\builtin shopt -s expand_aliases",
        f"\\builtin alias eval={shlex.quote(_cli_alias())}",
        ("elif [[ ${BASH_EXECUTION_STRING-} == *' eval '*' && pwd -P >| '* || "
         f"${{BASH_EXECUTION_STRING-}} == *' eval '*{grouped}* ]]; then" if direct else
         f"elif [[ ${{BASH_EXECUTION_STRING-}} == {PIPELINE_SNAPSHOT_MARK}* ]]; then"),
        "eval() {",
        f"  if {passthrough}; then",
        '    \\builtin eval "$@"',
        "    \\builtin return",
        "  fi",
        f"  if [[ -z ${{{mark}+set}} && -x ${{BASH-}} ]]; then",
        "    \\builtin local __fluid_line=\"${BASH_EXECUTION_STRING-}\" __fluid_al=off __fluid_xf=-u",
        "    \\builtin local __fluid_sq=\\' __fluid_e __fluid_r __fluid_q __fluid_mid __fluid_head __fluid_tail",
        "    \\builtin local __fluid_lv=u",
        "    [[ ${SHLVL+set} ]] && __fluid_lv=s$SHLVL",
        "    \\builtin shopt -q expand_aliases && __fluid_al=on",
        "    \\builtin shopt -q execfail && __fluid_xf=-s",
        f"    if [[ $1 == *'|'* && {gate} ]]; then",
        "      for __fluid_e in \"'\\\"'\\\"'\" \"'\\\\''\"; do",
        "        __fluid_q=\"'${1//\"$__fluid_sq\"/\"$__fluid_e\"}'\"",
        "        for __fluid_r in ' < /dev/null' ''; do",
        "          \\builtin local __fluid_end=' && pwd -P >| '",
        *([f"          [[ $__fluid_line == *{grouped}* ]] && __fluid_end={grouped}"] if direct else []),
        '          __fluid_mid=" eval $__fluid_q$__fluid_r$__fluid_end"',
        '          __fluid_head=${__fluid_line%%"$__fluid_mid"*}',
        '          __fluid_tail=${__fluid_line#*"$__fluid_mid"}',
        '          if [[ $__fluid_head != "$__fluid_line" && $__fluid_tail != *"$__fluid_mid"*'
        ' && $__fluid_head$__fluid_mid$__fluid_tail == "$__fluid_line" ]]; then',
        f"            __fluid_q+={shlex.quote(_ansi_c_word(chr(10) + PIPELINE_REPORT_CLI_SNIPPET))}",
        '            __fluid_line="$__fluid_head eval $__fluid_q$__fluid_r$__fluid_end$__fluid_tail"',
        "            \\builtin break 2",
        "          fi",
        "        done",
        "      done",
        "    fi",
        "    \\builtin shopt -s execfail",
        f"    {mark}=$__fluid_al:$__fluid_lv SHLVL=2 BASH_ENV={shlex.quote(value)}"
        ' \\builtin exec -a "$0" "$BASH" -c "$__fluid_line"',
        '    \\builtin shopt "$__fluid_xf" execfail',
        '    if [[ $__fluid_lv == u ]]; then \\builtin unset SHLVL; else SHLVL=${__fluid_lv#s}; fi',
        "  fi",
        "  \\builtin unset -f eval",
        f"  \\builtin unset {mark} BASH_ENV",
        "  \\builtin eval \"\\\\builtin set --\"$'\\n'\"$1\"",
        "}",
        "fi",
        "",
    ]
    return "\n".join(lines)


def bash_env_value(path: str) -> str:
    """``path`` as the value of ``BASH_ENV``: bash expands the value as if
    double-quoted."""
    return path.replace("\\", "\\\\").replace("$", "\\$").replace("`", "\\`").replace('"', '\\"')


def claude_code_saves_functions(env: Mapping[str, str]) -> bool:
    """Whether Claude Code's snapshot will carry shell functions, given the
    CLI's environment: only when the bash startup file it sources exists
    (``~/.bashrc``; on macOS the first of ``~/.bash_profile``,
    ``~/.bash_login``, ``~/.profile``). Checked on the real CLI (2.1.286,
    2.1.335) on Linux: with only ``~/.bash_profile`` or ``~/.profile``, or
    none, the snapshot had no function. The CLI finds the home folder from
    ``HOME``, else the password database."""
    home = env.get("HOME")
    if not home:
        try:
            import pwd
            home = pwd.getpwuid(os.getuid()).pw_dir
        except (ImportError, KeyError, OSError):
            return False
    names = (".bash_profile", ".bash_login", ".profile") if sys.platform == "darwin" else (".bashrc",)
    return any(os.path.isfile(os.path.join(home, name)) for name in names)


def claude_code_snapshot_reads_bash_env(env: Mapping[str, str]) -> bool:
    """Whether every bash the CLI starts with ``env`` reads ``BASH_ENV``
    (remote shells aside): not in posix mode (``POSIXLY_CORRECT``, or an
    exported ``SHELLOPTS``, which can also carry ``privileged``), and not
    when the real and effective ids differ (bash then reads no startup
    file). Otherwise the snapshot would carry no function, and nothing would
    unset Fluid's ``BASH_ENV`` for the command."""
    if "POSIXLY_CORRECT" in env or "SHELLOPTS" in env:
        return False
    if os.name == "nt":  # Git Bash does not use setuid/setgid.
        return True
    try:
        return os.getuid() == os.geteuid() and os.getgid() == os.getegid()
    except AttributeError:
        return False


def claude_code_bash(env: Mapping[str, str]) -> ShellInfo | None:
    """The bash Claude Code's own Bash tool runs commands through, given the
    CLI's environment, or None when it would run another shell.

    Not :func:`resolve_shell`: Claude Code honours ``CLAUDE_CODE_SHELL``, then a
    bash or zsh ``$SHELL``, and otherwise finds bash itself (checked on the
    real CLI: with ``SHELL=/bin/sh`` or no ``SHELL`` it still ran bash).
    On Windows require Git Bash, never cmd or the WSL launcher."""
    if sys.platform == "win32" or os.name == "nt":
        explicit = env.get("CLAUDE_CODE_SHELL") or env.get("CLAUDE_CODE_GIT_BASH_PATH")
        for candidate in ([explicit] if explicit else _windows_candidates()):
            if (os.path.basename(candidate).lower() == "bash.exe"
                    and not _is_wsl_bash(candidate) and os.path.isfile(candidate)):
                return ShellInfo("git-bash", candidate, (candidate, "-c"))
        return None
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
