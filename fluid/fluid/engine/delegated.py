"""DelegatedLoop — the ``claude`` CLI stream-json backend.

This engine does *not* run the agent loop itself: the official ``claude`` CLI
owns model calls, tool dispatch, compaction and caching. The loop spawns the CLI
in ``-p --input-format stream-json --output-format stream-json`` mode, feeds it
user turns on stdin, and maps every frame it writes back (via
``delegated_proto``) onto the same ``Event`` model ``NativeLoop`` emits. A client
reading ``events()`` cannot tell the two engines apart, modulo the documented
capability matrix (``EngineCaps``): no code-mode, no
arbitrary-node fork/rewind (only ``--resume``), no cache-breakpoint metrics.

In-process tools reach the CLI through a bundled stdio MCP server fronting the
same ``ToolRegistry`` (``fluid.tools.mcp.bundled_server``); the CLI runs them and
sends the results back as ``user``/``tool_result`` frames, so the loop never
dispatches tools directly. Permission prompts arrive as ``can_use_tool``
control_requests: the loop surfaces a ``PermissionRequest`` event, parks until
``RespondPermission``, and replies with the matching ``control_response`` frame.

Exactly one reader owns the CLI's stdout at a time (``_stdout_lock``): a turn's
frame reader, or — between turns — the control pump behind ``_request_control``.
Ownership is not fixed for the life of a wait: the pump yields the lock as soon
as a turn task exists, so a snapshot query can never stall a turn behind it. The
handover needs no frame pushback buffer, because a turn cannot make the CLI emit
anything until it writes its user frame, and it cannot write that frame until it
holds the lock the pump is still holding — so every line the pump reads is
either a control reply (routed by request_id) or genuinely stale.

The process is kept alive across turns; ``cli_session_id`` (from the ``init``
frame) is the ``--resume`` handle for reconnecting to the same CLI conversation.
It is written back to the store's ``SessionMeta`` every time it changes, so a
process restart can hand the CLI a handle it actually recognises instead of an
fluid session id. A handle the CLI no longer accepts (its own store was pruned,
or the id came from another machine) makes the first turn fail before any
frame is mapped; the loop then drops the handle, restarts the CLI without
``--resume`` and replays the turn once, so a stale handle costs a fresh CLI
conversation rather than a session that fails forever while reporting success.
The same frame announces the child's tool surface, kept on the loop as
``cli_tools`` / ``cli_mcp_servers`` and published as ``DelegatedSurface``.

Hooks: with a ``HookBus`` (or a deny policy) the loop sends the CLI an
``initialize`` control_request registering its own hook callbacks, the same
mechanism the Agent SDK uses. The CLI then asks the loop over
``hook_callback`` control_requests, and each one is forwarded into the HookBus
event the native loop emits at the same point (PreToolUse, PostToolUse,
TurnStart for UserPromptSubmit, TurnEnd for Stop, SessionStart, PreCompact,
SubagentStop), so a host observing the native loop observes this one the same
way. PreToolUse also applies the deny policy (``tool_policy``, else the
permission engine's deny rules), and a deny from either the hooks or the policy
wins over any allow, and a PreToolUse answer that fails or overruns its
budget is a deny (fail closed: the CLI would otherwise carry on without it). A
SessionStart with source ``compact`` re-injects the session ledger, the way the
native loop recites it on every user turn, and then the host's turn note
(``compact_context``), which a mid-turn compaction folds into the summary. Notification (on parking for a
permission prompt) and SessionEnd (on ``aclose``) are raised by the loop
itself, as the native loop raises them, not by the CLI.

Continual learning rides along when the loader wires a ``journal``: every
tool result the CLI reports is journaled with the input that produced it, the
user and assistant text of each turn become episodic entries, and Recall and
Remember reach the model through the bundled bridge like any other builtin.
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import glob
import hashlib
import inspect
import json
import logging
import os
import re
import secrets
import shutil
import signal
import socket
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from typing import TYPE_CHECKING, Any, Literal

from fluid.engine import delegated_guard_policy as guard_policy
from fluid.engine.background import BackgroundLifecycleMixin, await_cancelled_child
from fluid.engine.base import EngineCaps, matches_tool_pattern
from fluid.engine.claude_mod_usage import USAGE_PATH, PlanUsageReport, parse_plan_usage_report
from fluid.engine.claude_mod_compaction import (
    COMPACT_PATH, MAX_COMPACT_BODY_BYTES, CompactionRefused, NothingToCompact, ReplayFilter,
    compact_messages,
)
from fluid.context.compaction import (
    flat_text, host_started, merge_told, render_told, still_missing, told_on_path,
)
from fluid.context.recall import HistoryRecall
from fluid.context.steering import STEER_CUT_TEXT, STEER_SKIP_TEXT
from fluid.engine.compact_restore import (
    SEPARATOR, RestorationQueue, RestorationSection, as_sections, utf16_len,
)
from fluid.engine.delegated_proto import (
    FORCED_CHILD_ENV,
    ControlReply,
    HookCallbackRequest,
    Mapped,
    PermissionBridge,
    StreamJsonMapper,
    compaction_from_boundary,
    flatten_tool_content,
    is_compact_boundary,
    is_cut_result,
    parse_control_cancel,
    parse_control_response,
    parse_hook_callback,
)
from fluid.engine.recorder import Outcome, SessionRecorder
from fluid.engine.step_cut import StepCut, live_cut
from fluid.events.bus import EventBus
from fluid.events.model import (
    AttemptDiscarded,
    CompactionCheckpoint,
    ContextArchived,
    ContextCompaction,
    ContextCompacting,
    DelegatedDiagnostic,
    DelegatedSurface,
    ErrorEvent,
    Event,
    FastModeOutcome,
    GuardrailBlocked,
    HookEvent,
    Interrupted,
    PermissionRequest,
    SteerDelivered,
    ToolResult,
    ToolStarted,
    TurnComplete,
    TurnStarted,
    Usage,
)
from fluid.engine.guardrail import (
    GUARDRAIL_TOOL,
    anthropic_fallback,
    prompt_input,
)
from fluid.events.ops import (
    AgentMessage,
    BackgroundTaskFinished,
    Interrupt,
    Op,
    RespondPermission,
    RespondQuestion,
    Resume,
    SetModel,
    SetPermissionMode,
    Steer,
    UserTurn,
)
from fluid.hooks.bus import (
    NOTIFICATION,
    POST_TOOL_USE,
    PRE_COMPACT,
    PRE_TOOL_USE,
    SESSION_END,
    SESSION_START,
    SUBAGENT_STOP,
    TURN_END,
    TURN_START,
)
from fluid.messages import Image, Message, Text
from fluid.messages.content import MID_TURN_META_KEY, SteerDelivery, ToolResultBlock, ToolUseBlock
from fluid.providers._retry import is_cli_usage_limit_text, is_usage_limit_text
from fluid.store.base import (
    SessionMeta,
    SessionNode,
    SessionStore,
    claim_session,
    discard_events,
    flush_events,
    iter_events_of_class,
    new_id,
    replay_source,
)
from fluid.tools.hardening import defang_harness_markers
from fluid.tools.mcp.bundled_server import STREAM_LINE_LIMIT, BridgeWork
from fluid.tools.job_object import assign_kill_on_close_job, close_job
from fluid.tools.registry import ToolCtx, ToolRegistry
from fluid.tools.shell import (
    bash_env_value,
    claude_code_bash,
    claude_code_saves_functions,
    claude_code_snapshot_reads_bash_env,
    pipeline_report_bash_env,
)

if TYPE_CHECKING:
    from fluid.hooks.bus import HookBus
    from fluid.permissions.engine import PermissionEngine

logger = logging.getLogger(__name__)

# The bundled bridge publishes each registry tool to the CLI under this MCP
# prefix; a session tool pattern may name either spelling.
_BUNDLED_PREFIX = "mcp__fluid_bundled__"


CLAUDE_CLI_MISSING_MESSAGE = (
    "Claude Code CLI not found. Install it with Anthropic's installer, "
    "then sign in with `claude`"
)


class ClaudeCliMissingError(RuntimeError):
    """The ``claude`` binary is not installed where the loop can run it.

    A setup problem, not a crash: the message is written for the user and a
    turn reports it as its error event. The CLI must come from Anthropic's own
    installer; nothing here falls back to another copy.
    """

    def __init__(self, message: str = CLAUDE_CLI_MISSING_MESSAGE) -> None:
        super().__init__(message)


# What the CLI says when ``--resume`` names a conversation it does not have
# (CLI 2.1.331: in the failed result's ``errors``; older builds: on stderr).
_NO_CONVERSATION = "No conversation found with session ID"
# How much of the CLI's stderr is kept (the newest bytes), only to find that
# diagnostic; and how long an exiting CLI's last stderr bytes are waited for.
_STDERR_TAIL_BYTES = 16 * 1024
_STDERR_SETTLE_S = 1.0
# The turn's stdout ended without a result frame: the CLI exited or crashed.
_STREAM_CLOSED = "claude stream closed before result"
# A resumed CLI that exits before writing a single frame, without saying it
# has no such conversation, may be refusing the handle silently (its
# transcript went away after this loop connected). After this many such exits
# in a row the host is asked whether the transcript is still there
# (``DelegatedLoop.recover_resume``).
_SILENT_RESUME_EXITS = 3
# The turn's error when the handle's transcript is still on disk but the CLI
# keeps exiting on it: retrying cannot help, so it says what to do instead.
RESUME_UNRECOVERABLE_MESSAGE = (
    "Claude Code could not resume this chat's saved conversation: it exited "
    "without replying on each of the last {count} tries, although the "
    "conversation's transcript is still on this computer. Start a new chat "
    "to continue."
)


@dataclass(frozen=True)
class ResumeRecovery:
    """What the host found for a resume handle the CLI keeps exiting on.

    ``reseeded``: the handle's transcript was gone, and the session's stored
    history was written out as ``cli_session_id``'s transcript. ``present``:
    the transcript is there. ``unknown``: the check or the re-seed failed.
    """

    status: Literal["reseeded", "present", "unknown"]
    cli_session_id: str | None = None


def _prompt_key(content: Any, question_ids: tuple[str, ...] = ()) -> str:
    """A short key of a submitted prompt (``SessionMeta.cli_resume_recovery``
    keeps this, not the text): its text, any non-text blocks (an image-only
    prompt is not empty) and the AskUser answers it delivers."""
    if isinstance(content, str):
        text = content
    else:
        text = "".join(block.text if isinstance(block, Text) else repr(block)
                       for block in content or ())
    text = text.strip()
    if question_ids:
        text += "\0" + "\0".join(question_ids)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


class ClaudeProjectGateError(RuntimeError):
    """This Claude Code cannot be held to the project's own files.

    Raised before the CLI is started when the loop was given a
    ``project_bound`` and the installed Claude Code is too old (or its version
    is unknown) to leave out the instruction files of other folders, or a
    folder name cannot be written as an exclude pattern. A setup problem: the
    message is written for the user.
    """


# The oldest Claude Code that keeps to a ``project_bound``. From 2.1.211 a
# project left out of ``--setting-sources`` also stays out of the rules the
# CLI loads while it works, and from 2.1.239 ``claudeMdExcludes`` matches a
# linked instruction file under the name it was found by, not only its target.
PROJECT_BOUND_SINCE = "2.1.239"

# Characters with a meaning in the exclude patterns' glob syntax, written as a
# one-character class so they match themselves.
_GLOB_LITERAL = {char: f"[{char}]" for char in "()[]{}?*"}


def _glob_literal(path: str, *, windows: bool | None = None) -> str | None:
    """``path`` as a glob pattern that matches only itself, or None.

    Patterns use forward slashes. A backslash is a folder separator on
    Windows and an ordinary character anywhere else, where it cannot be
    written so that every glob reader agrees: None.
    """
    if (os.name == "nt") if windows is None else windows:
        path = path.replace("\\", "/")
    elif "\\" in path:
        return None
    return "".join(_GLOB_LITERAL.get(char, char) for char in path)


def project_bound_excludes(
    bound: str | os.PathLike[str], config_dir: str | os.PathLike[str] | None = None,
    *, windows: bool | None = None,
) -> list[str] | None:
    """``claudeMdExcludes`` patterns for every folder above ``bound``.

    Claude Code reads ``CLAUDE.md``, ``CLAUDE.local.md`` and ``.claude/``
    rules from each folder above the one it starts in. These patterns leave
    out the ones above the trusted project, and keep the project's own.
    ``config_dir`` is the user's Claude folder: its files are the user's own
    and stay. None when a folder name cannot be written as a pattern.
    """
    real = os.path.realpath(os.fspath(bound))
    own = os.path.realpath(os.fspath(config_dir)) if config_dir else None
    patterns: list[str] = []
    folder = os.path.dirname(real)
    previous = real
    while folder and folder != previous:
        literal = _glob_literal(folder, windows=windows)
        if literal is None:
            return None
        prefix = literal.rstrip("/")
        patterns.append(f"{prefix}/*")
        if own is None or os.path.realpath(os.path.join(folder, ".claude")) != own:
            patterns.append(f"{prefix}/.claude/**")
        previous, folder = folder, os.path.dirname(folder)
    return patterns


def _spawn_failure_message(exc: BaseException) -> str:
    """User-facing text for a CLI that could not be started."""
    if isinstance(exc, (ClaudeCliMissingError, ClaudeProjectGateError)):
        return str(exc)
    return f"spawn failed: {exc!r}"


def _engine_failure_message(exc: BaseException, *, prompt_saved: bool = True) -> tuple[str, bool]:
    """A turn-ending loop exception in the native loop's words (a transient
    storage failure says so and that resuming works), and whether it was
    transient. Never ``repr(exc)``: that reached the owner and a Task's
    outcome as ``LockNotAvailable('canceling statement …')``.

    A failure before the turn's prompt was stored (its own insert rolled
    back) says to send it again: nothing holds it to resume from."""
    from fluid.engine.native import _describe_engine_failure, _is_transient_error

    transient = _is_transient_error(exc)
    if prompt_saved:
        return _describe_engine_failure(exc, transient=transient), transient
    cause = ("a transient storage or transport failure" if transient
             else "an unexpected harness error")
    detail = str(exc).strip() or repr(exc)
    return (
        f"the turn stopped on {cause} before its prompt was saved "
        f"({type(exc).__name__}: {detail}). The prompt was not sent — send it again.",
        transient,
    )


#: ``SessionMeta.cli_resume_recovery`` key: the CLI turn on that handle was cut
#: off by a loop failure, not by the user ("storage" or "internal").
ENGINE_STOP_KEY = "engine_stop"


def _engine_stop_note(kind: str) -> str:
    """What the next prompt tells the model about a turn a loop failure cut
    off. Stopping the CLI mid-tool makes Claude Code record "The user doesn't
    want to take this action right now. STOP …" as that call's result, which
    the model otherwise takes for a stop by the user."""
    cause = "storage error" if kind == "storage" else "error"
    tag = "system" + "-" + "reminder"
    return (
        f"<{tag}>\nYour previous turn was cut off by an internal AI Shuffle {cause}; "
        "the user did not stop it. Any cancelled tool call or \"the user doesn't want "
        f"to take this action\" message in that turn came from the error.\n</{tag}>"
    )


def _insert_note(
    content: list[Any], note: str, context_pin: tuple[int, int] | None,
) -> tuple[list[Any], tuple[int, int] | None]:
    """``note`` as its own text block: at the end, or just before a host-pinned
    context snapshot (which stays at the tail), the pin moved past it."""
    if context_pin is not None:
        offset = 0
        for i, block in enumerate(content):
            if isinstance(block, Text):
                if offset <= context_pin[0] <= offset + len(block.text):
                    at = context_pin[0] - offset
                    added = note + "\n\n"
                    return (
                        [*content[:i], Text(block.text[:at]), Text(added),
                         Text(block.text[at:]), *content[i + 1:]],
                        (context_pin[0] + len(added), context_pin[1] + len(added)),
                    )
                offset += len(block.text)
    return [*content, Text(note)], context_pin


# How long a control_request may wait for its control_response before the
# caller gives up and reports "unavailable". Short on purpose: these are
# snapshot queries a UI polls between turns, never something worth stalling on.
CONTROL_TIMEOUT = 5.0

# How long the CLI gets to answer the ``initialize`` request that registers
# the loop's hook callbacks. The SDK allows 60 s because MCP servers may still
# be starting. A CLI that never answers costs the hooks, never the turn.
INITIALIZE_TIMEOUT = 60.0

# The CLI hook events the loop registers when it has a HookBus, each with the
# HookBus event it forwards into (the one the native loop emits at the same
# point). PostToolUseFailure feeds PostToolUse with ``is_error`` set, which is
# how the native loop reports a failed call to the same hooks.
_CLI_HOOK_EVENTS: dict[str, str] = {
    "PreToolUse": PRE_TOOL_USE,
    "PostToolUse": POST_TOOL_USE,
    "PostToolUseFailure": POST_TOOL_USE,
    "UserPromptSubmit": TURN_START,
    "Stop": TURN_END,
    "SubagentStop": SUBAGENT_STOP,
    "PreCompact": PRE_COMPACT,
    "SessionStart": SESSION_START,
}
# Asked once every call of a model message has ended, denied ones included,
# before the model reads them (checked on 2.1.239 to 2.1.358). It feeds no
# HookBus event: it carries what waited on a denied permission request
# (``_batch_boundary``).
_BATCH_HOOK_EVENT = "PostToolBatch"
# Longest line read from the CLI. ``PostToolBatch`` repeats every result of a
# batch on one line, so several images pass what one result may take. More than
# this could not reach the model either: an API request holds 32 MB.
CLI_LINE_LIMIT = 4 * STREAM_LINE_LIMIT
# Without a HookBus: PreToolUse checks guard readiness for every session.
# A deny policy also needs that event, plus ledger re-injection on SessionStart.
_POLICY_HOOK_EVENTS = ("PreToolUse", "SessionStart")
# A compact_context provider adds SessionStart to the always-on PreToolUse
# registration, to re-supply context after a compaction.
# PreCompact says Claude Code's own summarizer took over from a Fluid answer.
_COMPACT_HOOK_EVENTS = ("SessionStart", "PreCompact")

# The host's note put back after a CLI compaction (``compact_context``): how
# long the provider may take, well inside the CLI's hook callback budget, and
# how many characters its sections may add together (``compact_restore``).
COMPACT_CONTEXT_TIMEOUT = 5.0
COMPACT_CONTEXT_MAX_CHARS = 24_000
# Claude Code saves hook context over 10,000 characters to a file and shows the
# model a 2 KB preview (2.1.316, ``USe``), so one answer stays under that. It checks
# JavaScript's ``length``, so this is in UTF-16 units (``utf16_len``), not Python
# characters. A note longer than this goes out in parts (``RestorationQueue``).
HOOK_CONTEXT_INLINE_CHARS = 9_500
# What the "instructions" section may repeat: the brief, then messages, newest first.
# Delivered messages a running leg remembers for that section.
MAX_REMEMBERED_DELIVERIES = 200
# Callback ids name their event, so an answer never depends on registration
# order surviving a respawn.
_HOOK_CALLBACK_PREFIX = "fluid_"

# The between-turn drain. A turn the CLI starts on its own (a wake) is read
# until its result before the user frame goes in, or its frames and result
# would be mapped as the user's turn. ``_STALE_QUIET`` of silence ends the
# drain; right after a result it keeps watching for ``_WAKE_SETTLE`` seconds,
# and a wake already in flight (one of ``_WAKE_FRAME_TYPES`` or a permission
# request was seen) gets up to ``_WAKE_DRAIN_TIMEOUT`` to finish.
_STALE_QUIET = 0.05
_WAKE_SETTLE = 0.2
_WAKE_DRAIN_TIMEOUT = 30.0
_WAKE_FRAME_TYPES = frozenset({"assistant", "user", "stream_event"})
# A Stop that cuts a model / mode switch short also stops the turn that switch
# was preparing (a host switches right before it submits the turn): a UserTurn
# submitted within this many seconds ends Interrupted without reaching the CLI.
_STOP_CARRYOVER = 15.0
_STALE_PERMISSION_DENIAL = (
    "denied: the claude CLI asked for this permission between turns, when "
    "no one could approve it"
)

# Longer than any host's own approval deadline (the app's is 300 s), so a
# host that answers late still wins; past it the call is denied, not parked.
PERMISSION_TIMEOUT = 900.0

# The wait when no host is subscribed to the session's events, so nobody can
# see the request: long enough for a reconnecting host to replay and answer
# it, short enough that a call nobody can approve fails at once (#105).
UNWATCHED_PERMISSION_TIMEOUT = 10.0

# The PreToolUse callback's deadline, sent to the CLI at ``initialize`` (in
# seconds, the unit of the CLI's matcher ``timeout``) instead of relying on its
# unpinned default. A callback the CLI gives up on counts as "no opinion", so a
# deny would be skipped: the loop answers within ``PRE_TOOL_USE_HOOK_BUDGET``,
# with a deny if the hooks have not decided by then.
PRE_TOOL_USE_CLI_TIMEOUT = 600
PRE_TOOL_USE_HOOK_BUDGET = 570.0

# The CLI hook events whose answer can carry a peer message into the running
# query (as ``additionalContext`` on that tool's result), and how long after
# the CLI asked an answer may still carry one. Their callbacks are registered
# without a ``timeout``, so the CLI's own default (60 s) applies; an answer
# readied later than this budget is still written but carries no peer, since a
# CLI that already gave up on it would drop the text the receipt vouches for.
_PEER_BOUNDARY_HOOK_EVENTS = ("PostToolUse", "PostToolUseFailure")
PEER_BOUNDARY_HOOK_BUDGET = 30.0

# How long a sync Task gets to move to the background on "Send now" before the
# CLI's step is interrupted anyway (the host answers at once when it can).
DETACH_GRACE_S = 5.0
# How long a cancelled turn waits for a message already on its way to the CLI.
_HAND_OVER_GRACE_S = 1.0
# How often a "Send now" that waits for a compaction looks whether it is over.
_COMPACTION_POLL_S = 0.25
# How the CLI words the result of a call our interrupt ended or kept from
# starting. Its own conversation keeps these; the frame that continues the turn
# explains them (STEER_CONTINUE_NOTE).
_CLI_CUT_TEXTS = (
    "The user doesn't want to proceed with this tool use.",
    "The user doesn't want to take this action right now.",
)
STEER_CONTINUE_NOTE = (
    "[AI Shuffle: the user pressed \"Send now\", so the step that was running "
    "was stopped to let you read the message above. This is not a refusal of "
    "that tool call, and any instruction to stop and wait no longer applies. "
    "Calls that were running may have partly run. Act on the message now, then "
    "carry on with your task as far as the message leaves it standing.]"
)


def _batch_calls(request: HookCallbackRequest) -> list[str]:
    """The calls a ``PostToolBatch`` question names, in order; none for another."""
    if request.callback_id != _HOOK_CALLBACK_PREFIX + _BATCH_HOOK_EVENT:
        return []
    calls = request.input.get("tool_calls")
    return [
        call["tool_use_id"] for call in (calls if isinstance(calls, list) else [])
        if isinstance(call, dict) and isinstance(call.get("tool_use_id"), str)
    ]


def _opens_main_call(frame: dict[str, Any], mapped: Mapped) -> bool:
    """Whether the main thread's next model call starts here: at its first
    stream event, or at its first whole block where the CLI streams none."""
    if frame.get("parent_tool_use_id"):
        return False
    event = frame.get("event")
    return mapped.opened_call is not None or (
        frame.get("type") == "stream_event" and isinstance(event, dict)
        and event.get("type") == "message_start"
    )


def _denies(output: dict[str, Any]) -> bool:
    """Whether a PreToolUse answer keeps the call from running."""
    specific = output.get("hookSpecificOutput")
    return output.get("continue") is False or (
        isinstance(specific, dict) and specific.get("permissionDecision") == "deny"
    )

# The CLI's spelling of a permission mode, by CLI version. 2.1.280's ``--help``
# lists ``manual`` and no longer lists ``default``, but both the flag and the
# ``set_permission_mode`` control request still accept ``default`` (``manual``
# is an alias the CLI maps back to it), and older CLIs may not know ``manual``.
# No CLI is known to reject ``default``, so every version is sent it: when one
# does, set ``CLI_MANUAL_PERMISSION_MODE_SINCE`` to that version (a semver
# string) and CLIs at or above it are sent ``manual``. ``permission_mode`` keeps
# fluid's name; only what goes on the wire changes.
CLI_MANUAL_PERMISSION_MODE_SINCE: str | None = None
_CLI_PERMISSION_MODE_RENAMES = {"default": "manual"}

# ``claude --version`` prints e.g. ``2.1.280 (Claude Code)``: the first
# ``X.Y.Z[-pre][+build]`` in the text is the version.
_SEMVER = re.compile(
    r"(?<![\w.])v?(\d+)\.(\d+)\.(\d+)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z.-]+)?"
)


def _version_key(text: str | None) -> tuple | None:
    """A sort key for the first semver in ``text``, or None if there is none.

    Semver precedence: a pre-release sorts below its release, and pre-release
    identifiers compare numerically when numeric, below any alphanumeric one.
    Build metadata is ignored.
    """
    match = _SEMVER.search(text or "")
    if match is None:
        return None
    major, minor, patch, pre = match.groups()
    if pre is None:
        pre_key: tuple = (1,)
    else:
        pre_key = (0, tuple(
            (0, int(part)) if part.isdigit() else (1, part) for part in pre.split(".")
        ))
    return (int(major), int(minor), int(patch), pre_key)


def _version_at_least(version: str | None, minimum: str) -> bool:
    """Whether ``version`` is ``minimum`` or newer; False if either is unparsable."""
    have, need = _version_key(version), _version_key(minimum)
    return have is not None and need is not None and have >= need


def _cli_permission_mode(mode: str, cli_version: str | None) -> str:
    """``mode`` as this CLI should be sent it (see ``CLI_MANUAL_PERMISSION_MODE_SINCE``).

    An unknown or unparsable version keeps fluid's name, which every CLI to
    date accepts.
    """
    renamed = _CLI_PERMISSION_MODE_RENAMES.get(mode)
    since = CLI_MANUAL_PERMISSION_MODE_SINCE
    if renamed is None or since is None or not _version_at_least(cli_version, since):
        return mode
    logger.info(
        "claude CLI %s (>= %s): sending permission mode %r as %r",
        cli_version, since, mode, renamed,
    )
    return renamed


# The oldest CLI the loop sends two newer flags: ``--allow-dangerously-skip-
# permissions`` (makes Bypass selectable mid-session without turning it on)
# and ``--append-system-prompt-file`` / ``--system-prompt-file`` (the prompt
# rides a file, not the command line). A CLI whose version is unknown is
# assumed to be newer: the installed CLI is unpinned and current ones have
# both. A known older CLI keeps the old argv.
_CLI_FLAGS_SINCE = "2.1.0"
#: First CLI releases with the flags a one-shot loop uses to drop its tool and
#: skill listings (checked against the published npm bundles). An older CLI
#: still gets the empty system prompt; it just keeps those listings.
_TOOLS_FLAG_SINCE = "2.0.31"
_DISABLE_SLASH_COMMANDS_SINCE = "2.0.60"

# AI Shuffle's Claude Code mod (``claude_mod/``, a plugin of function hooks,
# Claude Code's documented "mods"): it keeps the bash-first steer from reaching
# the model and gives a trimmed Bash description its pointer to the dedicated
# file tools back (``claude_mod/hooks/steer.ts``). AI Shuffle enables this
# optional mod from 2.1.287; older or unknown versions skip this copy, not
# the separate tool-output guard. ``FORCED_CHILD_ENV`` stays on either way:
# on 2.1.287 it already keeps the steer off, so the mod changes nothing the
# model reads; the mod takes
# over if a later CLI ignores that undocumented variable.
CLAUDE_MOD_SINCE = "2.1.287"
CLAUDE_MOD_SOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "claude_mod")
# Always staged, independent of FLUID_CLAUDE_MOD. Readiness, not a version
# guess or plugin listing, detects unavailable function hooks. The separate
# compatibility policy decides whether to warn or deny CLI-owned calls.
TOOL_OUTPUT_GUARD_SOURCE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "claude_output_guard",
)
TOOL_OUTPUT_GUARD_ENV = "FLUID_TOOL_OUTPUT_GUARD_"
TOOL_OUTPUT_GUARD_MESSAGE = (
    "Claude Code tool-output guard is unavailable; the tool was not run. "
    "Update Claude Code and retry the session."
)
# How the CLI's init frame lists a --plugin-dir plugin: ``<name>@inline``.
CLAUDE_MOD_PLUGIN = "ai-shuffle@inline"
# Unset leaves the mod on; otherwise only 1, true, yes or on keep it on.
CLAUDE_MOD_ENV = "FLUID_CLAUDE_MOD"
# The ``BASH_ENV`` startup file in the session's scratch folder through which
# Claude Code's own Bash tool reports a pipeline stage that failed behind a
# last stage that exited 0 (:func:`fluid.tools.shell.pipeline_report_bash_env`).
PIPELINE_REPORT_BASH_ENV_FILE = "bash-env.sh"
# Where the mod posts the plan usage the CLI measures (``claude_mod/hooks/
# usage.ts``, contract in ``claude_mod_usage``): the bridge's HTTP route, the
# unix socket it goes over (unset on a loopback port), and a per-session token
# that authorizes only the mod's usage and compaction routes, never a
# tool call. Set in the CLI's env only when the mod is loaded and either route
# is mounted; the mod reads them once and unsets them, so the
# commands the model runs do not inherit them.
CLAUDE_MOD_URL_ENV = "FLUID_CLAUDE_MOD_URL"
CLAUDE_MOD_SOCKET_ENV = "FLUID_CLAUDE_MOD_SOCKET"
CLAUDE_MOD_TOKEN_ENV = "FLUID_CLAUDE_MOD_TOKEN"
# The compaction route's URL, set only when this spawn's bridge mounts it: the
# mod's handshake that the route exists (``claude_mod/hooks/mechanical.ts``,
# ``mounted``), never a switch. Always dropped from the inherited environment.
CLAUDE_MOD_COMPACT_URL_ENV = "FLUID_CLAUDE_MOD_COMPACT_URL"


def claude_mod_enabled(env: dict[str, str] | None = None) -> bool:
    """The ``FLUID_CLAUDE_MOD`` switch: on unless set to a false value."""
    raw = (os.environ if env is None else env).get(CLAUDE_MOD_ENV)
    return raw is None or raw.strip().lower() in ("1", "true", "yes", "on")


def register_recall_tools(registry: Any, *, claude_mod: bool, claude_mod_compaction: bool) -> bool:
    """Register HistoryExpand and HistorySearch for a session whose compaction
    runs through the mod; return whether the session offers them.

    Decided from the two switches alone, at construction, never at spawn: a
    host fixes its system prompt from this same registry (the bridge lists
    from it) before the CLI starts, and the answer must not move between
    respawns. The tools read fluid's own store (``HistoryRecall``), so they
    still work when a spawn cannot load the mod (older CLI, staging error)
    and the CLI compacts on its own.
    """
    if registry is None or not (claude_mod and claude_mod_compaction):
        return False
    from fluid.tools.builtins import history_expand, history_search
    for tool in (history_expand, history_search):
        if registry.get(tool.SPEC.name) is None:
            registry.register_builtin(tool.SPEC, tool.handler)
    return True


def _stage_claude_mod(tmpdir: str) -> str:
    """Copy the shipped mod into ``tmpdir`` (once) and return the copy's path.

    Claude Code writes type declarations and a ``tsconfig.json`` into every
    --plugin-dir folder it loads, ``-p`` included, so it is never handed the
    shipped folder: that lives in site-packages or in a signed source update
    whose file digest is checked again before every launch. The mod's tests
    stay behind; only the files the CLI loads are copied.
    """
    dest = os.path.join(tmpdir, "claude-mod")
    if not os.path.isfile(os.path.join(dest, ".claude-plugin", "plugin.json")):
        shutil.copytree(
            CLAUDE_MOD_SOURCE, dest, dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("tests", "types", "tsconfig.json", "__pycache__"),
        )
    return dest


_ON_WINDOWS = os.name == "nt"


def _root_outside_deliberate_sandbox(env: dict[str, str]) -> bool:
    """Whether the CLI would refuse ``--allow-dangerously-skip-permissions``.

    Mirrors CLI 2.1.285's ``isRootOutsideDeliberateSandbox``: not Windows,
    uid 0, ``IS_SANDBOX`` not ``"1"`` and ``CLAUDE_CODE_BUBBLEWRAP`` unset in
    the child's env. The CLI applies it to that flag as well as to a Bypass
    launch and exits 1, so sending the flag there would stop every session,
    not only Bypass ones.
    """
    if _ON_WINDOWS:
        return False
    getuid = getattr(os, "getuid", None)
    if getuid is None or getuid() != 0:
        return False
    return env.get("IS_SANDBOX") != "1" and not env.get("CLAUDE_CODE_BUBBLEWRAP")


# The steer check reads at most this much of the end of a CLI transcript.
_STEER_SCAN_BYTES = 8 * 1024 * 1024


def _cli_transcript_path(config_dir: str, cli_session_id: str) -> str | None:
    """The CLI's transcript for ``cli_session_id``, or None.

    The CLI writes it to ``<config>/projects/<slug>/<session id>.jsonl``. The
    slug is derived from the working directory, so the file is found by glob.
    Blocking; run it off the loop.
    """
    if not cli_session_id or any(c in cli_session_id for c in "/\\:") or ".." in cli_session_id:
        return None  # an id is a bare name; never let one walk the tree
    paths = glob.glob(os.path.join(
        glob.escape(config_dir), "projects", "*", f"{glob.escape(cli_session_id)}.jsonl",
    ))
    if not paths:
        return None
    return max(paths, key=lambda p: os.path.getmtime(p))


def _find_bash_first_steer(config_dir: str, cli_session_id: str) -> dict[str, Any] | None:
    """The bash-first steer the CLI recorded for ``cli_session_id``, or None.

    The CLI writes every ``auto_mode`` attachment it adds to a turn into its
    transcript (:func:`_cli_transcript_path`). See
    :func:`bash_first_steer_in_transcript`. Blocking; run it off the loop.
    """
    path = _cli_transcript_path(config_dir, cli_session_id)
    if path is None:
        return None
    return bash_first_steer_in_transcript(path)


# What a manual compaction Fluid could not shrink any further says, to the
# mod (its skip reason, which Claude Code prints after "Not compacted · ")
# and on the host's card. Plain words: it is a no-op, not a failure.
NOTHING_TO_COMPACT = (
    "Nothing more to compact: the context is already as small as Fluid's "
    "compaction makes it while keeping the current work as it is"
)
# How Claude Code 2.1.312 reports a compaction a ``session.compact`` hook left
# as it is: the closing status says ``compact_result: failed`` with
# ``compact_error: "skipped: <reason>"``. Only NOTHING_TO_COMPACT is a no-op;
# the mod also skips when the bridge or history archive fails.
COMPACT_SKIPPED_PREFIX = "skipped:"

# A typed ``/compact`` (with or without the CLI's custom summary instructions).
_COMPACT_COMMAND = re.compile(r"^/compact(?:\s|$)")
_SLASH_COMMAND = re.compile(r"^/[A-Za-z][\w:.-]*(?:\s|$)")

# Reading back the summary of a compaction the CLI just reported: it writes
# the summary entry to its transcript next to the boundary, so the read is
# retried briefly in case the stream frame beat the file write.
COMPACTION_SUMMARY_ATTEMPTS = 10
COMPACTION_SUMMARY_INTERVAL = 0.2
COMPACTION_SUMMARY_MAX_CHARS = 200_000
# Without a matching uuid, the transcript's last boundary counts as the one
# just reported only when it is this recent (seconds); an older one is an
# earlier compaction whose summary must not be taken for the new one.
_COMPACTION_SUMMARY_MAX_AGE = 600.0

# A compaction Fluid answered through the mod's bridge is a transaction with a
# stable id (``cmp_…``), carried by the answer, the ``ContextCompaction`` for
# the boundary that applied it and the ``CompactionCheckpoint`` written for it
# (#755). Claude Code's boundary names the conversation it compacted: its
# ``logical_parent_uuid`` is the uuid of the last message before the
# compaction (CLI 2.1.312), and the rows the mod posts carry those uuids as
# their handles. So a boundary is matched to the answer whose posted rows
# end with (or else hold) it, whatever the timing: two compactions close
# together, or a boundary read long after the answer, still pair up. An answer
# the boundary does not name was not applied and gets no checkpoint. A CLI
# whose boundary has no ``logical_parent_uuid`` falls back to the newest open
# answer, as before.
# Answers kept open for a boundary at most; older ones were never applied.
MAX_OPEN_COMPACTIONS = 8
# The mod's own wait for an answer (``COMPACT_TIMEOUT_MS`` in
# claude_mod/hooks/mechanical.ts). An answer Fluid only had ready after it
# reached a mod that had already given up: it opens no transaction.
MOD_COMPACT_WAIT_S = 60.0


# The variable a host pins Claude Code's auto-compact window with; the CLI's
# first context-usage report is checked against it (#754).
AUTO_COMPACT_WINDOW_ENV = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"


def _positive_int(value: Any) -> int | None:
    """``value`` as a positive int (an int or a digit string), else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value.isdigit():
            return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


@dataclass
class _StagedNote:
    """Restoration text composed for one write that has not happened yet: a hook
    answer's part, or the next turn's tail (``tail``). None of it counts until
    that write succeeds (:meth:`DelegatedLoop._acknowledge_note`)."""

    queue: RestorationQueue | None
    text: str
    late: bool = False
    session_start: bool = False
    # The next turn's tail: that turn as it was before the tail, for a retry.
    turn: tuple[list[Any], str | None] | None = None


@dataclass
class _CompactionTxn:
    """One compaction Fluid answered through the bridge, until its boundary."""

    compaction_id: str
    handles: tuple[str, ...]
    rows: list[dict[str, Any]]
    checkpoint: dict[str, Any] | None
    # When Fluid answered (monotonic): the mod applies an answer at once or
    # never (``MOD_COMPACT_WAIT_S``).
    answered: float = field(default_factory=time.monotonic)

    def shows(self) -> tuple[str, set[str]]:
        """What this answer leaves readable: its rows' text (whitespace
        collapsed, as a digest collapses it), and the tool calls whose rows stay
        with their handle, so the hook context grouped on them stays too."""
        texts: list[str] = []
        kept: set[str] = set()
        for row in self.rows:
            texts.append(str(row.get("text") or ""))
            for result in row.get("toolResults") or []:
                texts.append(str(result.get("text") or ""))
                if row.get("handle"):
                    kept.add(str(result.get("tool_use_id") or ""))
        return " ".join(" ".join(texts).split()), kept

    def names(self, parent: str) -> int:
        """2 when ``parent`` is the last row this answer compacted, 1 when it
        is one of its rows, else 0."""
        if self.handles and self.handles[-1] == parent:
            return 2
        return 1 if parent in self.handles else 0


def _summarizer_boundary(frame: dict[str, Any]) -> bool:
    """Only Claude Code's own summarizer keeps rows beside its summary; the mod's
    mechanical boundary has none (2.1.312-2.1.316)."""
    metadata = frame.get("compact_metadata")
    return isinstance(metadata, dict) and bool(
        metadata.get("preserved_segment") or metadata.get("preserved_messages")
    )


def _posted_handles(rows: Any) -> tuple[str, ...]:
    """The handles (Claude Code message uuids) of the rows the mod posted, in
    order: the conversation a boundary's ``logical_parent_uuid`` points into."""
    if not isinstance(rows, list):
        return ()
    return tuple(
        handle for row in rows if isinstance(row, dict)
        and isinstance(handle := row.get("handle"), str) and handle
    )


def _entry_epoch(entry: dict[str, Any]) -> float | None:
    """A transcript entry's ``timestamp`` as epoch seconds, or None."""
    stamp = entry.get("timestamp")
    if not isinstance(stamp, str) or not stamp:
        return None
    try:
        from datetime import datetime

        return datetime.fromisoformat(stamp).timestamp()
    except ValueError:
        return None


# A ToolSearch result as stored: Claude Code's tool_reference blocks, each
# flattened to its JSON (``flatten_tool_content``).
_TOOL_REFERENCE = re.compile(r'\{[^{}]*"tool_reference"[^{}]*\}')
UNLOADED_TOOLS_NOTE = (
    "Tools you loaded with ToolSearch before this compaction may be unloaded again: "
    "{names}. A call to one that is not in your tool list fails, so if one is "
    'missing and ToolSearch is available, first call ToolSearch with query "select:{select}".'
)


def tools_loaded_by_search(
    nodes: Sequence[SessionNode], since: str | None = None,
) -> dict[str, set[str]]:
    """Per ToolSearch call id on ``nodes``, the tool names its result loaded.
    With ``since`` (a node id on ``nodes``), only results stored after it."""
    searches = {
        block.id for node in nodes for block in node.message.content
        if isinstance(block, ToolUseBlock) and block.name == "ToolSearch"
    }
    ids = [node.node_id for node in nodes]
    start = ids.index(since) + 1 if since in ids else 0
    loaded: dict[str, set[str]] = {}
    for node in nodes[start:]:
        for block in node.message.content:
            if not isinstance(block, ToolResultBlock) or block.tool_use_id not in searches:
                continue
            names: set[str] = set()
            for inner in block.content or ():
                for found in _TOOL_REFERENCE.findall(inner.text if isinstance(inner, Text) else ""):
                    try:
                        ref = json.loads(found)
                    except ValueError:
                        continue
                    name = ref.get("tool_name")
                    if ref.get("type") == "tool_reference" and isinstance(name, str) and name:
                        names.add(name)
            if names:
                loaded[block.tool_use_id] = names
    return loaded


def _summary_text(entry: dict[str, Any]) -> str:
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return "\n".join(
            block.get("text") or "" for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ).strip()
    return ""


def compaction_summary_in_transcript(
    path: str, boundary_uuid: str | None = None, *, now: float | None = None,
) -> str:
    """The summary the CLI wrote for a compaction, from its transcript; "" if
    it is not (yet) there.

    The CLI records a compaction as a ``system/compact_boundary`` entry
    followed by a ``user`` entry flagged ``isCompactSummary`` that holds the
    summary text. The boundary whose ``uuid`` is ``boundary_uuid`` is the one
    wanted; when it is absent, return "" so the reader can retry. Only when
    no UUID was given is the last boundary taken if it was written within
    ``_COMPACTION_SUMMARY_MAX_AGE`` of ``now``. Reads at most the last
    ``_STEER_SCAN_BYTES``. Blocking.
    """
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        fh.seek(max(0, size - _STEER_SCAN_BYTES))
        tail = fh.read()
    lines = tail.split(b"\n")
    if size > _STEER_SCAN_BYTES:
        lines = lines[1:]  # the first line was cut by the seek
    # [uuid, epoch, summary] per boundary, in file order.
    boundaries: list[list[Any]] = []
    for raw in lines:
        if b"compact_boundary" not in raw and b"isCompactSummary" not in raw:
            continue
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("type") == "system" and entry.get("subtype") == "compact_boundary":
            boundaries.append([entry.get("uuid"), _entry_epoch(entry), None])
        elif (
            # A later compaction that kept an old summary row copies it after
            # its own boundary: that is not a summary of this compaction.
            entry.get("type") == "user" and entry.get("isCompactSummary")
            and not entry.get("copyOf")
            and boundaries and boundaries[-1][2] is None
        ):
            boundaries[-1][2] = _summary_text(entry)
    if not boundaries:
        return ""
    if boundary_uuid is not None:
        chosen = next((b for b in boundaries if b[0] == boundary_uuid), None)
        if chosen is None:
            return ""
    else:
        last = boundaries[-1]
        current = time.time() if now is None else now
        if last[1] is None or current - last[1] > _COMPACTION_SUMMARY_MAX_AGE:
            return ""
        chosen = last
    summary = chosen[2] or ""
    if len(summary) > COMPACTION_SUMMARY_MAX_CHARS:
        summary = summary[:COMPACTION_SUMMARY_MAX_CHARS]
    return summary


def _find_compaction_summary(
    config_dir: str, cli_session_id: str, boundary_uuid: str | None,
) -> str | None:
    """:func:`compaction_summary_in_transcript` for a CLI session; None when
    the session has no transcript on this machine. Blocking."""
    path = _cli_transcript_path(config_dir, cli_session_id)
    if path is None:
        return None
    return compaction_summary_in_transcript(path, boundary_uuid)


def bash_first_steer_in_transcript(path: str) -> dict[str, Any] | None:
    """The bash-first ``auto_mode`` attachment in a CLI transcript, or None.

    Only entries after the last compact boundary count: a compaction drops
    older attachments from the model's context. The CLI adds the attachment
    once per conversation, so a transcript written while the steer was on
    keeps it on every ``--resume`` until the CLI compacts. Reads at most the
    last ``_STEER_SCAN_BYTES``. Blocking; run it off the loop.
    """
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        fh.seek(max(0, size - _STEER_SCAN_BYTES))
        tail = fh.read()
    lines = tail.split(b"\n")
    if size > _STEER_SCAN_BYTES:
        lines = lines[1:]  # the first line was cut by the seek
    found: dict[str, Any] | None = None
    for raw in lines:
        if b"compact_boundary" not in raw and b"auto_mode" not in raw:
            continue
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("type") == "system" and entry.get("subtype") == "compact_boundary":
            found = None
            continue
        attachment = entry.get("attachment")
        if (
            entry.get("type") == "attachment"
            and isinstance(attachment, dict)
            and attachment.get("type") == "auto_mode"
            and attachment.get("bashFirst") is True
        ):
            found = attachment
    return found


def _cli_older_than(version: str | None, minimum: str) -> bool:
    """True only when ``version`` parses and sorts below ``minimum``; an
    unknown or unparsable version counts as current."""
    have, need = _version_key(version), _version_key(minimum)
    return have is not None and need is not None and have < need


#: Claude Code's ``skillListingMaxDescChars``: the most characters of one
#: skill's description in the skill list it attaches at every session start and
#: again after every compaction (its default is 1536; checked against 2.1.330).
#: Every skill stays listed and loadable; only a long description ends in "…".
#: The CLI's total budget (``SLASH_COMMAND_TOOL_CHAR_BUDGET``) is no substitute:
#: it never shortens the CLI's own bundled skills, which are the long ones, and
#: drops the descriptions of the user's skills instead.
#: This is the host's value, like its attribution: ``--settings`` outranks the
#: CLI's user, project and local settings files, so the key in one of those
#: does not change it. Only the host's own settings do.
SKILL_LISTING_DESC_CHARS = 300

#: Skills Claude Code lists by itself that AI Shuffle hides from the model:
#: its bundled skills that configure or automate Claude Code itself
#: (key bindings, permission allowlists, Claude Approvals, workflow scripts,
#: mods) and mean nothing inside AI Shuffle. Owner decision (2026-12-08):
#: these five are hidden from the model's skill list in every AI Shuffle
#: Claude chat, sent as the CLI's ``skillOverrides`` state
#: ``user-invocable-only``, so a typed ``/name`` still works where the CLI
#: offers one (keybindings-help has none and becomes unreachable). This
#: deliberately outranks a Claude settings file's entry for the same name
#: (the flag layer wins per key), and a custom skill with one of these exact
#: names is hidden too; only the host's own ``skillOverrides`` entry turns
#: one back on. No settings file or skill folder is read for this. The two
#: ``anthropic-skills:`` widget builders come from a signed-in claude.ai
#: account and publish Home Screen widgets of the Claude phone app as private
#: artifacts, which no AI Shuffle chat can do. The prefix is part of the key,
#: so a project's own skill of the bare name stays listed, and so does every
#: other claude.ai skill (``syncClaudeAiSkills: false`` would hide the user's
#: own ones too). Checked on 2.1.355: a typed ``/name`` still runs. Generic
#: names a project could reuse for its own skill (init, loop, schedule,
#: update-config) are left listed on purpose.
#: Measured on Claude Code 2.1.337 with a one-word turn: the first request's
#: input fell from 9,733 to 9,347 tokens with these hidden and the CLI's
#: DesignSync, SendToProject, SendToProjectContext and McpTaskCheck walled by
#: the host (skill listing 1,205 -> 829, deferred-tool list 160 -> 82 by the
#: CLI's own context report).
#: ``anthropic-skills:computer-use`` comes from the same claude.ai account. It
#: teaches the Claude desktop app's own computer-use tools and tells the model
#: to read it before any desktop step, against AI Shuffle's desktop tools and
#: rules (owner request, 2026-12-27).
HIDDEN_BUNDLED_SKILLS = (
    "anthropic-skills:android-widget-builder", "anthropic-skills:computer-use",
    "anthropic-skills:iphone-widget-builder",
    "claude-approvals", "fewer-permission-prompts", "keybindings-help",
    "plugin-authoring", "workflow-authoring",
)


def _with_forced_env(settings: dict[str, Any]) -> dict[str, Any]:
    """``settings`` with ``FORCED_CHILD_ENV`` on top of its ``env`` block."""
    env = settings.get("env")
    return {**settings, "env": {**(env if isinstance(env, dict) else {}), **FORCED_CHILD_ENV}}


#: How long the CLI's leftover process group gets after SIGTERM before SIGKILL.
_GROUP_TERM_GRACE_S = 2.0
#: How long the CLI gets to exit once its stdin closes.
_CLI_EXIT_GRACE_S = 5.0
# A close may not wait on a CLI that stopped reading its input pipe.
_CLI_CLOSE_INTERRUPT_S = 0.5
#: The same, when the close has no time left or the session was given up on.
_CANCELLED_EXIT_GRACE_S = 1.0
# How long a cancelled close waits to reap the CLI after killing its tree.
_CANCELLED_KILL_WAIT_S = 2.0
# How long an uncancelled close waits for the same.
_KILLED_CLI_WAIT_S = 5.0

# uvloop keeps a TCP server alive until it is closed, but not a unix one. If the
# garbage collector takes an open unix server, Python's socket finalizer closes
# the descriptor and then uvloop's handle closes the same number again, which
# can land on a file another thread has just opened. Holding every open bridge
# here means an owner that forgets to close one costs a leak, never that.
_OPEN_BRIDGE_SERVERS: set[Any] = set()


async def _end_process_group(pid: int | None, *, grace: float = _GROUP_TERM_GRACE_S) -> None:
    """End what is left of the process group an exited CLI led (POSIX only).

    The CLI was spawned with ``start_new_session``, so its pid is the id of
    the group its shell commands run in. Once the CLI has been reaped, any
    process still in that group is something the model started that would
    otherwise run on with no owner. A pid that a live process holds again is
    left alone: the kernel does not hand out a pid still used as a group id,
    so a live holder means the old group is already empty. Never raises.
    """
    if os.name == "nt" or not isinstance(pid, int) or pid <= 0:
        return
    try:
        os.kill(pid, 0)
        return  # a live process owns this pid: not the CLI's leftover group
    except ProcessLookupError:
        pass
    except OSError:
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        return  # no such group (nothing left) or not ours to signal
    deadline = time.monotonic() + grace
    try:
        while time.monotonic() < deadline:
            await asyncio.sleep(0.05)
            try:
                os.killpg(pid, 0)
            except OSError:
                return
    except asyncio.CancelledError:
        # No more time to wait, and no one else will end this group.
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass
        raise
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass


async def _kill_cli_tree(proc: asyncio.subprocess.Process, *, group_grace: float = _GROUP_TERM_GRACE_S) -> None:
    """Kill the CLI and what it started, whether or not the CLI has exited.

    ``proc.wait()`` also waits for the pipes, so a child holding stdout keeps it
    pending after the CLI itself is gone. ``kill_tree`` does nothing for an
    exited process, which would leave that child running.
    """
    from fluid.tools.builtins.bash import kill_tree

    if proc.returncode is None:
        await kill_tree(proc)
    else:
        await _end_process_group(proc.pid, grace=group_grace)


def _settings_json(settings: dict[str, Any]) -> str:
    """Deterministic JSON: the same settings are the same bytes every spawn."""
    return json.dumps(settings, sort_keys=True, separators=(",", ":"))


# Poll interval while another reader (a live turn) owns stdout and is expected
# to deliver our reply. Also caps a single pump read, so the pump notices a turn
# starting within one interval instead of sitting in ``readline`` until the
# control deadline.
_CONTROL_POLL = 0.05


class _PumpOutcome(enum.Enum):
    """Why ``_pump_control_stdout`` stopped reading.

    Four distinct reasons, four distinct values: overloading a bool here is what
    made "the CLI is gone" and "a turn wants stdout back" indistinguishable to
    the caller.
    """

    REPLY = "reply"  # the awaited control_response landed
    DEADLINE = "deadline"  # the caller's timeout expired first
    EOF = "eof"  # stdout closed — no reply will ever arrive
    YIELDED = "yielded"  # a turn started; stdout handed back to its reader


class DelegatedLoop(BackgroundLifecycleMixin):
    caps = EngineCaps(
        code_mode=False,
        inproc_tools=True,
        fork=False,
        rewind=False,
        subagents=True,
        cache_metrics=False,
        context_usage=True,
    )

    provider = "claude"

    # ``tool_policy`` may return an awaitable (an async saved-rule check). A
    # host passes an async policy only when this attribute exists, so an older
    # loop is never handed a coroutine it would read as a denial text.
    supports_async_tool_policy = True

    # Which host denials may carry the user steers and peers waiting for a tool
    # boundary (``_deny_may_carry``): called with the deny's text, True to carry.
    # None (the default) carries nothing, so a deny caused by Stop, settle, a
    # timeout or a cancelled prompt never receipts a steer the dying turn will
    # not deliver. A host sets it after construction; an older loop simply
    # lacks the behaviour.
    deny_carries_steers: Callable[[str], bool] | None = None

    def __init__(
        self,
        *,
        store: SessionStore,
        model: str,
        bus: EventBus | None = None,
        session_id: str | None = None,
        claude_path: str = "claude",
        claude_cmd: list[str] | None = None,
        system: str | None = None,
        append_system_prompt: str | None = None,
        permission_mode: str | None = None,
        registry: ToolRegistry | None = None,
        ctx: ToolCtx | None = None,
        cli_session_id: str | None = None,
        partial: bool = False,
        mcp_servers: dict[str, Any] | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        add_dirs: list[str] | None = None,
        allowed_tools: list[str] | None = None,
        disallowed_tools: list[str] | None = None,
        permission_grants: list[str] | None = None,
        effort: str | None = None,
        settings: str | None = None,
        commit_attribution: bool = True,
        setting_sources: tuple[str, ...] | None = None,
        project_bound: str | os.PathLike[str] | None = None,
        permissions: PermissionEngine | None = None,
        hooks: HookBus | None = None,
        tool_policy: Callable[
            [str, dict[str, Any]], str | None | Awaitable[str | None]
        ] | None = None,
        journal: Any | None = None,
        claude_mod: bool | None = None,
        claude_mod_compaction: bool = True,
        compaction_window: int | None = None,
        plan_usage_sink: Callable[[PlanUsageReport], Awaitable[None]] | None = None,
        on_initialize: Callable[[dict[str, Any]], None] | None = None,
        compact_context: Callable[
            [], Awaitable[str | Sequence[RestorationSection] | None]
        ] | None = None,
        fresh_context: Callable[[list[Any], tuple[int, int] | None], Awaitable[str | None]] | None = None,
        bridge_deferred: Callable[[str], bool] | None = None,
        recover_resume: Callable[..., Awaitable[ResumeRecovery]] | None = None,
        one_shot: bool = False,
    ) -> None:
        self.store = store
        # A one-shot text generation (commit message, branch name, reply
        # hint): the CLI runs with an empty system prompt, no tools, no
        # skills or slash commands, no MCP servers and no plugins, so the
        # model reads the caller's prompt and nothing else (see
        # _one_shot_argv). ``system`` and ``append_system_prompt`` are ignored.
        self.one_shot = one_shot
        self.model = model
        self.bus = bus or EventBus()
        self._recorder = SessionRecorder(self)
        if self.store is not None and self.bus.replay_source is None:
            self.bus.set_replay_source(replay_source(self.store))
        self.claude_cmd = claude_cmd or [claude_path]
        self.system = system
        self.append_system_prompt = append_system_prompt
        self.commit_attribution = commit_attribution
        # Always set a mode so old CLI settings or resumed sessions cannot
        # restore the retired planning mode.
        self.permission_mode = "default" if permission_mode in (None, "plan") else permission_mode
        self.registry = registry
        self.ctx = ctx or ToolCtx()
        self.cli_session_id = cli_session_id  # --resume handle; refreshed each turn
        self.partial = partial
        self.mcp_servers = mcp_servers
        self.cwd = cwd
        self.env = env
        self.add_dirs = add_dirs
        # Tool restriction (ruling CE12). ``allowed_tools`` is the surface the
        # bundled bridge serves (None serves everything); it never reaches the
        # CLI's argv, because the CLI reads a bare name on --allowed-tools as a
        # blanket pre-approval, not a restriction. ``disallowed_tools`` goes out
        # as --disallowed-tools, which hides a CLI tool, and also subtracts
        # from the bridge.
        self.allowed_tools = allowed_tools
        # The delegated CLI supplies these tools itself; keep them off its surface.
        self.disallowed_tools = list(dict.fromkeys([
            *(disallowed_tools or ()), "EnterPlanMode", "ExitPlanMode",
        ]))
        # CLI permission rules (tools that run without a prompt), in the names
        # the CLI calls them. The whole of --allowed-tools; they never narrow
        # the bridge's surface.
        self.permission_grants = list(permission_grants or ())
        # Gates for the bundled bridge only: the CLI owns its own tools, but a
        # registry tool served over the bridge is harness dispatch and gets the
        # native loop's hook + permission treatment. Optional; None skips.
        self.permissions = permissions
        self.hooks = hooks
        # Deny-only policy for the CLI's own tool calls, applied at the
        # PreToolUse hook: (tool name, input) -> the denial text, or None to
        # let the CLI's permission flow decide; it may also return an
        # awaitable of either. A policy with a ``cwd`` keyword also gets the
        # CLI's working directory for the call. A policy that raises denies
        # the call. None falls back to the permission engine's deny rules. Bridge-served
        # calls are gated at the bridge instead and never reach it.
        self.tool_policy = tool_policy
        # The host's per-turn note (memory, Away mode, date and branch), put
        # back after a CLI compaction of the main conversation: an async
        # callable returning the text, or None. The CLI folds the user
        # message that carried it into its summary when it compacts mid-turn.
        self.compact_context = compact_context
        # Tail context for a fresh CLI conversation, including a rejected
        # --resume retry. The host decides what is missing from this turn.
        self.fresh_context = fresh_context
        # Registry names of bridge tools the CLI keeps behind its ToolSearch
        # (listed with ``_meta`` ``anthropic/alwaysLoad`` false): announced by
        # name, schema loaded on demand, every one still callable. None loads
        # them all, as before tiering.
        self.bridge_deferred = bridge_deferred
        # The host's answer to a resume handle the CLI keeps exiting on
        # without a frame (``_SILENT_RESUME_EXITS`` in a row): called with the
        # handle, the running turn's user node id and ``recovery=`` (the
        # ``SessionMeta.cli_resume_recovery`` to store with a new handle), it
        # checks the handle's transcript and, when it is gone, writes the
        # session's history before that node out as a new one
        # (:class:`ResumeRecovery`). With ``restore=True`` it writes that
        # history out without the check (:meth:`_restore_owed_replay`). None:
        # such a turn just fails, retriable, as any crash does.
        self.recover_resume = recover_resume
        # Those exits in a row on this loop (reset by any frame the CLI writes).
        self._silent_resume_exits = 0
        # ``SessionMeta.cli_resume_recovery``: what a re-seed this loop (or an
        # earlier one on this session) made left owing on its handle. Read
        # from the stored meta on the first turn, so it outlives the adapter.
        self._resume_recovery: dict[str, Any] | None = None
        self._resume_recovery_loaded = False
        # The running turn's frame reached the CLI (it is working on it).
        self._turn_frame_sent = False
        # The running turn's prompt is stored (a failure after it can resume).
        self._turn_prompt_saved = False
        # The running turn carries the note about a turn a loop failure cut
        # off (``ENGINE_STOP_KEY``); cleared once its frame is written.
        self._turn_engine_stop_note = False
        # A key of the running turn's prompt as submitted (``submitted_prompt``
        # when the host added a note or expanded a command, before any note
        # this loop adds), to tell a retry of an owed prompt from a new one.
        self._turn_prompt_key: str | None = None
        # Frames read from the live CLI (reset on every spawn).
        self._proc_frames = 0
        # Parent-owned identity, keyed by the CLI's tool id (never model arguments).
        self._bridge_agents: dict[str, str | None] = {}
        # The main conversation is compacting: set by the CLI's
        # ``system/status`` frame (``compacting``, then null), which it sends
        # before the SessionStart(compact) callback for the main thread only.
        # A subagent's compaction fires the same callback with no status
        # frame and no ``agent_id`` (2.1.289), so this is what tells them apart.
        self._main_compacting = False
        # A main-thread compaction started (its ``compacting`` status frame)
        # and its ``compact_boundary`` has not arrived yet. The boundary comes
        # after the null status, so ``_main_compacting`` is already off by
        # then; this is what says the boundary is the main conversation's.
        self._main_boundary_due = False
        # Whether the current compaction's hook restored host context. A
        # boundary drained between turns may otherwise invalidate the note
        # the host planned before this drain; restore it on this turn's tail.
        self._compaction_context_restored = False
        self._context_restore_pending = False
        # The running turn is a typed ``/compact``, how many main-conversation
        # compactions it reported, and the error a failed one gave. A
        # ``/compact`` turn that ends without a boundary says why in a
        # ``compaction_failed`` diagnostic, so no one is told it compacted.
        self._turn_compact_requested = False
        self._turn_compactions = 0
        self._turn_compact_error: str | None = None
        # True once the CLI accepted the ``initialize`` request that registered
        # this loop's hook callbacks (per process; reset on every spawn).
        self.cli_hooks_registered = False
        # Frames read while waiting for the ``initialize`` reply that belong
        # to the turn about to start (the CLI's init frame among them). The
        # turn's reader drains these before it reads stdout.
        self._stdout_backlog: list[bytes] = []
        # Stop hooks that sent the model back to work this turn (capped the
        # way the native loop caps them).
        self._stop_continuations = 0
        # The continual journal (fluid.codemode.journal.ToolJournal), fed from
        # the frames the CLI reports; None when learning is off.
        self._journal = journal
        # In-flight skill-load counts (see _note_skill_read); held so a
        # pending one is not garbage-collected mid-write.
        self._skill_read_tasks: set[asyncio.Task] = set()
        # "Allow always" answers to the CLI's own permission prompts, keyed by
        # tool name. Scoped the way PermissionEngine.allow_always scopes: the
        # registry spec of the same name (Bash) narrows it to the programs the
        # call ran; a tool without one is allowed outright. The CLI also gets
        # its ``permission_suggestions`` echoed back as ``updatedPermissions``,
        # so a CLI that honours them never asks again either way.
        self._always_allowed: dict[str, set[str] | None] = {}
        # The --resume handle the live process was spawned with, and how many
        # turns it has completed (see _resume_handle_rejected and
        # _silent_resume_exit for what a failed first turn says about it).
        self._spawn_resume: str | None = None
        self._proc_results = 0
        # The live CLI's running total_cost_usd after the last result this
        # loop booked: the baseline its next result's cost is measured from
        # (the CLI reports the process total, not the turn's). None on a
        # process spawned with --resume until its first result.
        self._cli_cost_total: float | None = 0.0
        # Loop time the last turn's result was read (see _discard_stale_stdout).
        self._last_result_at: float | None = None
        # The CLI started a turn of its own (a wake) whose result has not been
        # read yet. Kept across drains: a Stop ends the drain, not the wake,
        # and the next drain must still wait for that result.
        self._wake_in_flight = False
        # The mapper of the turn the CLI is running: from sending it until its
        # result. None between turns.
        self._live_mapper: StreamJsonMapper | None = None
        # Positions on stdin of the frames whose order decides what Fast setting
        # a turn started with (_stdin_mark).
        self._stdin_marks = 0
        # Peer input may not start a CLI cycle after the admitted host turn ends.
        self._peer_admission_open = False
        # Peer messages and user steers admitted to the running turn and
        # waiting for its next main-thread tool boundary (see ``_admit_peer``
        # and ``_deliver_steer``), in arrival order, and every id this turn
        # admitted, so a resubmitted id is never delivered twice.
        self._pending_peers: list[AgentMessage | Steer] = []
        self._turn_peer_ids: set[str] = set()
        # "Send now" (send_steer_now): live from the press until a waiting user
        # steer went out. Once it asked the CLI to end its step, the steers stay
        # here for the frame that continues the turn.
        self.step_cut: StepCut | None = None
        self._cut_timer: asyncio.Task | None = None
        # The model message whose remaining calls must not start: the user's
        # message reached one of its results (or denials) already.
        self._steered_message: str | None = None
        # Calls of this turn answered "not run" for that reason, and those the
        # CLI was allowed to start.
        self._steer_skips: dict[str, str] = {}
        self._started_calls: set[str] = set()
        # Main-thread calls between their PreToolUse go-ahead and their end.
        self._running_calls: set[str] = set()
        # A user message was kept off a finished call's result because another
        # call of the batch still ran: that one's end carries it, denied or not.
        self._held_back = False
        # Ended calls the waiting text could not go out with: the end of their
        # batch carries it (_batch_boundary) unless a later call did. Results
        # that land just before that end are stored after it, so that a stored
        # result records what was delivered with it.
        self._batch_owed: set[str] = set()
        self._held_results: list[SessionNode] = []
        # Messages being written to the CLI, each with its receipt (_hand_over).
        self._hand_overs: set[asyncio.Future[Exception | None]] = set()
        # The permission request the turn's reader is parked on.
        self._parked_permission: PermissionBridge | None = None
        # The PreToolUse decision the reader waits for, only for a call that is
        # known to be the main thread's.
        self._pre_tool_wait: asyncio.Future | None = None
        # Host hook: move the sync subagents this loop waits on to the
        # background instead of losing them to a cut. True when any was asked.
        self.detach_tasks: Callable[[], bool] | None = None
        # Main-thread calls a cut made the CLI give up on. The app's own tools
        # run here, not in the CLI, so such a call can still be on its way: the
        # host asks call_dropped before it asks a person about one or runs it,
        # and is told of new ones to take down what it is asking already.
        self._dropped_calls: set[str] = set()
        self.on_calls_dropped: Callable[[], Awaitable[None]] | None = None
        # Stdin-lane steers (``_deliver_steer``) not written yet, in arrival
        # order: any that arrived while the main conversation was compacting,
        # and harness notices that arrived while no main-thread tool call was
        # running. The CLI would queue such a frame until its model call ends
        # and, if that call ends the turn, run it as a follow-up cycle after
        # its ``result`` that no turn reads (#1987). They are written once a
        # main-thread tool call runs (outside a compaction), or dropped
        # unreceipted when the turn ends first.
        self._held_stdin_steers: list[Steer] = []
        # Ids of the main thread's tool calls that have no result yet.
        self._main_tools_open: set[str] = set()
        # Harness notices written to stdin and not yet receipted: the record
        # for ``SteerDelivered`` and whether a main-thread tool result has been
        # read since the write. The CLI folds a stdin frame into the model call
        # after the next tool result; one that opens after such a result is the
        # proof the model got it. Dropped unreceipted when the result comes
        # first, so the host hands the notice to its at-rest wake.
        self._unacked_notices: list[tuple[dict[str, Any], bool]] = []
        # The running turn's ``result`` was read (or its terminal published):
        # a stdin frame written now could only start a CLI cycle nobody reads.
        self._stdin_lane_closed = False
        # A hook on a bridge-served call answered ``continue: false``: the
        # reason, reported as the turn's ErrorEvent once the CLI's result
        # lands (the native loop ends its turn the same way).
        self._hook_stop_reason: str | None = None
        # Per-session shared secret every bridge request must carry. The socket
        # (a loopback port on Windows) is reachable by any local process; the
        # token is what makes it the CLI child's and nobody else's.
        self._bridge_token = secrets.token_urlsafe(32)
        # Reasoning-depth knob — forwarded verbatim as the CLI's --effort flag.
        self.effort = effort
        # A settings JSON blob, forwarded verbatim as the CLI's --settings flag.
        # The CLI accepts either a file path or inline JSON; the host decides
        # which and what goes in it (``fastMode``, ``env``, hooks, …). None
        # omits the flag entirely, leaving the CLI on its own settings files.
        self.settings = settings
        self.setting_sources = setting_sources
        # The folder whose own instruction files the CLI may load; nothing
        # from the folders above it (the ``fluid`` CLI's project trust gate
        # sets this; None leaves the CLI's own discovery alone). Enforced in
        # ``_check_project_bound`` and ``_settings_object``.
        self.project_bound = os.fspath(project_bound) if project_bound else None
        self.cli_version: str | None = None
        # The tool surface the child CLI announced in its `init` frame — the
        # names it will actually accept, MCP servers included. The CLI decides
        # that surface from its own settings/flags, so this is the only place
        # the harness learns it. None until an init frame announces a tool
        # list; also published as a DelegatedSurface event.
        self.cli_tools: tuple[str, ...] | None = None
        self.cli_mcp_servers: tuple[dict[str, Any], ...] | None = None
        # Per-session scratch directory: the bundled bridge's mcp.json and
        # socket, and the prompt file. Created on first use.
        self._tmpdir: str | None = None
        # The file the appended (or replacing) system prompt rides in, and the
        # text last written to it: rewritten only when the text changes, so
        # every spawn reads the same bytes.
        self._prompt_file: str | None = None
        self._prompt_file_text: str | None = None
        # The steer check (see ``_scan_for_bash_first_steer``): armed on every
        # spawn, run once after that process's first terminal event.
        self._steer_scan_armed = False
        self._steer_scans: set[asyncio.Task] = set()
        # The CLI's own session id from the latest DelegatedSurface, which
        # names its transcript as the CLI reports it.
        self._surface_cli_session_id: str | None = None
        self._surface_cli_version: str | None = None
        # The conversation the running CLI carries on when the store would not
        # save it as the resume handle: that CLI takes no further turn, so the
        # next one resumes what a restart would (see _keep_cli_conversation).
        self._conversation_unsaved: str | None = None
        # The same, when whether the store took it is unknown: the next spawn
        # asks the store which handle it holds (_settle_unknown_conversation).
        self._conversation_unknown: str | None = None
        # AI Shuffle's Claude Code mod (see ``CLAUDE_MOD_SINCE``): None reads
        # the ``FLUID_CLAUDE_MOD`` switch. Per spawn: the staged copy handed
        # to --plugin-dir (None when the spawn went without it), what the
        # startup log says about it, and whether that process's init frame
        # listed it (None until checked).
        self.claude_mod = claude_mod_enabled() if claude_mod is None else bool(claude_mod)
        self._claude_mod_dir: str | None = None
        self._claude_mod_state = "off"
        self._claude_mod_listed: bool | None = None
        self._tool_output_guard_required = False  # armed for each child process
        self._tool_output_guard_ready = False
        # Session-level warning: only a genuine guard problem consumes it,
        # not an unrelated SDK hook failure or a process restart.
        self._tool_output_guard_reported = False
        self._tool_output_guard_nonce = ""
        self._tool_output_guard_receipt: str | None = None
        # The host's taker of the plan usage the mod reports (see
        # ``CLAUDE_MOD_URL_ENV``), and the token for that route alone.
        self.plan_usage_sink = plan_usage_sink
        # Called with (Claude folder, CLI session id) when a turn or the process
        # ended, i.e. when nothing is about to read the CLI's transcript. Set by
        # the host.
        self.on_transcript_idle: Callable[[str, str], None] | None = None
        # The host's taker of the CLI's ``initialize`` reply payload (its
        # model list and version). Called once per spawned process; it must
        # not raise or block.
        self.on_initialize = on_initialize
        self._mod_token = secrets.token_urlsafe(32)
        self._usage_route = False
        # Main-conversation compaction through Fluid (``claude_mod_compaction``)
        # instead of the CLI's own summary. The host decides; nothing reads
        # the environment for it. A spawn without the mod (older CLI, mod
        # off) compacts on the CLI's own, the same as off.
        self.claude_mod_compaction = bool(claude_mod_compaction)
        register_recall_tools(
            registry, claude_mod=self.claude_mod,
            claude_mod_compaction=self.claude_mod_compaction,
        )
        self._compaction_route = False
        # The model's context window when the host knows it: what Fluid's
        # compaction sizes its target and its recency tail against.
        self.compaction_window = (
            compaction_window if compaction_window and compaction_window > 0 else None
        )
        # A manual compaction this turn that Fluid answered as a no-op:
        # nothing more could be reclaimed, so the conversation stays as it is.
        self._compact_noop = False
        # This turn is the host's emergency compaction (UserTurn
        # ``emergency_compaction``): a Fluid no-op falls back to Claude Code.
        self._turn_emergency_compaction = False
        # Claude Code's replay of compacted rows, told from new work (#679).
        self._replays = ReplayFilter()
        # Compactions this leg answered through the bridge whose boundary has
        # not been read yet, oldest first (see ``_CompactionTxn``), and the
        # ones a boundary applied whose checkpoint is still to be written,
        # by transaction id.
        self._compaction_txns: list[_CompactionTxn] = []
        # The stored node the last "tools" put-back was made at: ToolSearch
        # loads before it were already named (``_unloaded_tools_section``).
        self._tools_note_through: str | None = None
        self._applied_txns: dict[str, _CompactionTxn] = {}
        # What the last SessionStart(compact) put back (#755), for audits.
        self.last_restoration: dict[str, Any] | None = None
        # The effective window check runs once per CLI process, on its first
        # context-usage report (#754); each mismatch is reported once.
        self._window_check_due = False
        self._window_pinned: int | None = None
        self._window_mismatches: set[tuple[int, int]] = set()

        self._session: SessionMeta | None = None
        self._session_id = session_id
        self._proc: asyncio.subprocess.Process | None = None
        # Windows kill-on-close job holding the CLI's whole process tree.
        self._proc_job: int | None = None
        self._req_counter = 0
        self._interrupted = asyncio.Event()
        # Set (and replaced by a fresh one) on every Interrupt: a wait that
        # captured it wakes on a Stop that lands during the wait, never on one
        # left over from an earlier turn (``_interrupted`` stays set until the
        # next UserTurn clears it).
        self._stop_pulse = asyncio.Event()
        self._turn_task: asyncio.Task | None = None
        # Set by release_abandoned(): another engine may own this session now.
        self._abandoned = False
        self._pending_permissions: dict[str, asyncio.Future] = {}
        # Told the request_id of a PermissionRequest that ended with no answer
        # from the host (the CLI withdrew it, the wait timed out or the turn
        # was stopped), so the host can take its own prompt down.
        self.on_permission_abandoned: Callable[[str], None] | None = None
        # Loop-issued control_requests awaiting their control_response, by
        # request_id (the outbound mirror of _pending_permissions).
        self._pending_controls: dict[str, asyncio.Future] = {}
        self._control_acks: dict[str, Callable[[], None]] = {}
        # set_model / set_permission_mode switches whose outcome is unknown: the
        # frame reached the CLI, but a Stop or the deadline ended the wait, so
        # the CLI may be on the new value while ``model`` / ``permission_mode``
        # keep the old one. The next turn re-sends the recorded value first.
        self._unconfirmed_settings: set[str] = set()
        # Safety-check prompts raised in the running turn: {turn_id: count}.
        self._turn_guardrail_prompts: dict[str, int] = {}
        # Loop time until which a Stop that cut a switch short still stops the
        # next UserTurn (see ``_STOP_CARRYOVER``).
        self._stop_carryover_until: float | None = None
        # Context-usage snapshots asked for mid-turn, one per model call the
        # CLI reports: request_id -> the node that call produced. Answered
        # through the turn's own frame reader (see _read_until_result);
        # anything still outstanding when the turn ends is dropped.
        self._pending_usage_snapshots: dict[str, str] = {}
        # The same requests' model_call_index, so the snapshot record carries
        # the index of the call it describes (hosts dedupe by it).
        self._snapshot_call_index: dict[str, int] = {}
        # Only one reader may consume the CLI's stdout at a time: a turn's
        # frame reader, or a between-turns control pump.
        self._stdout_lock = asyncio.Lock()
        # SessionEnd hooks run once, on the first aclose.
        self._session_ended = False

        # Bundled inproc/builtin tool server (lazy — only if a registry is set).
        self._mcp_config_path: str | None = None
        self._socket_path: str | None = None
        self._socket_server: Any | None = None
        # Requests the bridge is answering now: work done on the session's
        # behalf while no turn runs (the host's idle check reads it).
        self.bridge_work = BridgeWork()
        self._init_background_lifecycle()

    # ─── session plumbing (mirrors NativeLoop) ───────────────────────────

    async def _ensure_session(self) -> SessionMeta:
        if self._session is None:
            if self._session_id is not None:
                # Lock before reading the head and the last event seq, so
                # both include another process's writes (claim_session).
                claim_session(self.store, self._session_id)
                session = await self.store.get_session(self._session_id)
                if session is not None:
                    await self._seed_bus_seq(session.session_id)
                    self._session = session
            if self._session is None:
                self._session = await self.store.create_session(
                    self._session_id, cwd=self.cwd
                )
            if self.ctx.session_id is None:
                self.ctx.session_id = self._session.session_id
            if self.claude_mod_compaction:
                self.ctx.extra["history_recall"] = HistoryRecall(self.store, self._session.session_id)
        return self._session

    @property
    def session_id(self) -> str:
        assert self._session is not None, "no session yet — submit a turn first"
        return self._session.session_id

    @property
    def pid(self) -> int | None:
        """PID of the running CLI process; None before the first turn spawns
        it, after it exits, and after ``aclose``."""
        proc = self._proc
        if proc is None or proc.returncode is not None:
            return None
        return proc.pid

    async def _emit(self, event: Event) -> Event:
        """Save, then announce, one event through the session recorder.

        Same durability contract as NativeLoop (:mod:`fluid.engine.recorder`):
        live clients are told only what the store holds, and a load-bearing
        event the store does not take raises :class:`EventNotSaved` into the
        turn, unannounced, which ends it on an ErrorEvent. Streamed deltas are
        announced first and saved best-effort: a store that batches
        (``append_stream_event``) may hold them uncommitted until its batch
        fills or ages out, or until the next durable event, which
        commits the held deltas and itself in one transaction, in seq order.
        A rejected delta stays batched for that write and never costs the
        turn: the assistant node the CLI's ``assistant`` frame stores carries
        its text.

        Crash-loss window: an abrupt process exit loses at most the batched
        tail of deltas since the last commit, never a durable event, and a
        restarted producer continues numbering after the committed head, so
        the lost deltas' seqs are issued again.

        An abandoned loop writes nothing: a tool call still in flight when it was
        given up on must not number events against its replacement.
        """
        if self._abandoned:
            return event
        if isinstance(event, (TurnComplete, Interrupted, ErrorEvent)):
            self._peer_admission_open = False
            self._stdin_lane_closed = True
            self._drop_pending_peers()
        elif isinstance(event, DelegatedSurface):
            # What the running CLI is, whether or not the store keeps the event.
            self._surface_cli_session_id = event.cli_session_id or self._surface_cli_session_id
            self._surface_cli_version = event.cli_version or self._surface_cli_version
        sequenced = await self._recorder.record(event)
        if isinstance(event, (TurnComplete, ErrorEvent, Interrupted)):
            self._start_steer_scan(event.session_id)
            self._transcript_idle()
        return sequenced

    def _transcript_idle(self) -> None:
        """Tell the host nothing is about to read this CLI's transcript."""
        cli_session_id = self._surface_cli_session_id or self.cli_session_id
        if self.on_transcript_idle is None or not cli_session_id:
            return
        try:
            self.on_transcript_idle(self._child_env().get("CLAUDE_CONFIG_DIR") or os.path.join(
                os.path.expanduser("~"), ".claude",
            ), cli_session_id)
        except Exception:  # noqa: BLE001 — housekeeping never fails a turn or a close
            logger.debug("reporting an idle transcript failed", exc_info=True)

    async def _flush_events(self, sid: str) -> None:
        """Commit any batched deltas when a turn ends without a durable
        terminal write behind them (cancellation, or a terminal that failed).

        Runs from ``finally``, so it can only log: the turn's own error, or
        its cancellation, is what the caller sees.
        """
        try:
            await flush_events(self.store, sid)
        except Exception:  # noqa: BLE001 — reported, never masks the turn's outcome
            logger.warning(
                "could not commit batched delegated deltas for %s; they stay "
                "queued for the session's next durable write", sid, exc_info=True,
            )

    def events(self, *, since_seq: int = 0) -> AsyncIterator[Event]:
        assert self._session is not None, "no session yet — submit a turn first"
        return self.bus.subscribe(self.session_id, since_seq=since_seq)

    async def wait_turn(self) -> None:
        await self._wait_background_turns()

    async def cancel_steer(self, steer_id: str) -> bool:
        """True when the message is still waiting for its tool boundary.

        A peer message (``_admit_peer``) or a user steer held for the hook
        lane (``_deliver_steer``) has not reached the CLI yet, and the
        boundary that would deliver it runs on this event loop without
        suspending between taking the batch and writing it, so removing it
        here is atomic against that delivery.

        False for everything else, including a steer that took the stdin
        fallback (no tool-boundary hooks on this CLI process): that write is
        the delivery, so by the time any caller could ask to cancel, the CLI
        already owns the message. Saying False keeps the host honest: the
        text is part of the conversation and must be treated as sent. Nor can
        one be recalled after "Send now": the step is being cut for it.
        """
        return live_cut(self) is None and self._take_back(steer_id)

    async def recall_steer(self, steer_id: str) -> bool:
        """Take a held message back for a Stop, "Send now" or not. True: the CLI
        never got it and never will. False: the log has its ``SteerDelivered``,
        or never will (unknown, or the CLI did not take it): a write under way
        is waited for."""
        if self._take_back(steer_id):
            return True
        if self._hand_overs:
            await asyncio.wait(set(self._hand_overs))
        return False

    def _take_back(self, steer_id: str) -> bool:
        for index, pending in enumerate(self._pending_peers):
            if steer_id and pending.id == steer_id:
                del self._pending_peers[index]
                self._turn_peer_ids.discard(steer_id)
                return True
        for index, held in enumerate(self._held_stdin_steers):
            if steer_id and held.id == steer_id:
                # A held stdin-lane steer: not written yet either.
                del self._held_stdin_steers[index]
                return True
        return False

    async def send_steer_now(self, steer_id: str) -> bool:
        """End the CLI's running step so the held user steer is read now.

        The turn goes on: the CLI is interrupted, the ``result`` that ends its
        own turn is absorbed (:meth:`_continue_after_cut`), and every waiting
        message follows as the next frame of the same fluid turn. A stdin frame
        alone is not enough: the CLI holds it to the end of the batch, or with
        its own preemption lets the running tool go on for seconds.

        True when the message was still held here, so this turn delivers it.
        False for anything else (already delivered, never held, no live turn, a
        Stop, a turn whose result is read): there is nothing to cut for.
        """
        if (
            not self._peer_admission_open or self._interrupted.is_set()
            or self._hook_stop_reason is not None
            or self._proc is None or self._proc.returncode is not None
            or not any(
                isinstance(op, Steer) and op.origin == "user" and op.id == steer_id
                for op in self._pending_peers
            )
        ):
            return False
        cut = live_cut(self)
        if cut is not None:
            cut.wanted.add(steer_id)
            return True
        self.step_cut = StepCut(wanted={steer_id})
        await self._cut_step(self.step_cut)
        return True

    @property
    def _cut_sent(self) -> bool:
        cut = live_cut(self)
        return cut is not None and cut.interrupt_sent

    async def _cut_step(self, cut: StepCut) -> None:
        """Do what "Send now" asked for, in the way the current step allows."""
        if self._main_compaction_running():
            # It finishes first: cutting a compaction would only repeat it.
            self._cut_timer = asyncio.create_task(self._cut_after_compaction(cut))
            return
        # A call that has not started is denied, and its denial carries the
        # message; nothing needs an interrupt unless another call still runs.
        denied: str | None = None
        parked = self._parked_permission
        if self._pre_tool_wait is not None and not self._pre_tool_wait.done():
            denied = ""
            self._pre_tool_wait.cancel()
        elif parked is not None:
            fut = self._pending_permissions.get(parked.fluid_request_id)
            if fut is not None and not fut.done():
                denied = parked.tool_use_id or ""
                fut.set_result(RespondPermission(
                    request_id=parked.fluid_request_id, decision="deny",
                    message=STEER_SKIP_TEXT,
                ))
        if denied is not None and not self._runs_beside(denied):
            cut.stopping()
            return
        if self._detach_open_tasks():
            # The moved Task returns at once, and that result carries the
            # message. The interrupt stays the fallback.
            self._cut_timer = asyncio.create_task(self._cut_after(cut, DETACH_GRACE_S))
            return
        await self._interrupt_for_cut(cut)

    async def _interrupt_for_cut(self, cut: StepCut) -> None:
        if cut.ended or cut.interrupt_sent or self._interrupted.is_set():
            return
        cut.interrupt_sent = True
        cut.stopping()
        self._dropped_calls |= self._main_tools_open
        await self._send_interrupt()
        if self.on_calls_dropped is not None:
            try:
                await self.on_calls_dropped()
            except Exception:  # noqa: BLE001 - the cut itself is done
                logger.warning("could not withdraw what a cut call asked", exc_info=True)

    def call_dropped(self, tool_use_id: str) -> bool:
        """Whether "Send now" made the CLI give up on this call."""
        return tool_use_id in self._dropped_calls

    async def _cut_after(self, cut: StepCut, delay: float) -> None:
        await asyncio.sleep(delay)
        await self._interrupt_for_cut(cut)

    async def _cut_after_compaction(self, cut: StepCut) -> None:
        while self._main_compaction_running():
            await asyncio.sleep(_COMPACTION_POLL_S)
        if not cut.ended and not self._interrupted.is_set():
            self._cut_timer = None
            await self._cut_step(cut)

    def _detach_open_tasks(self) -> bool:
        """Ask the host to move the running sync subagents to the background."""
        if self.detach_tasks is None or not self._running_calls:
            return False
        try:
            return bool(self.detach_tasks())
        except Exception:  # noqa: BLE001 - the cut goes ahead without it
            logger.warning("could not move a Task to the background", exc_info=True)
            return False

    def _end_cut(self) -> None:
        if self.step_cut is not None:
            self.step_cut.ended = True
        timer, self._cut_timer = self._cut_timer, None
        if timer is not None:
            timer.cancel()

    async def _continue_after_cut(
        self, sid: str, turn_id: str, mapper: StreamJsonMapper,
        ended: TurnComplete | None, held: list[AgentMessage | Steer], parent: SessionNode,
    ) -> SessionNode | None:
        """The CLI ended its turn because "Send now" cut it (or it finished as
        the interrupt went out): go on with the messages as the same turn.
        The node that holds them, or None when the CLI is gone."""
        text = self._boundary_text(held)
        node = SessionNode(
            node_id=new_id("node"), parent_id=parent.node_id,
            message=Message(role="user", content=[Text(text)],
                            provider_meta={MID_TURN_META_KEY: True}),
        )
        mapper.fast_sent_at = self._stdin_mark()
        failed = await self._hand_over({"type": "user", "message": {
            "role": "user", "content": [
                {"type": "text", "text": text}, {"type": "text", "text": STEER_CONTINUE_NOTE},
            ],
        }}, held, None, node=node)
        if failed is not None:
            logger.warning("could not continue the turn after a cut", exc_info=failed)
            return None
        # What the ended CLI turn billed rides into the turn's next result.
        mapper.carry_attempt(
            dict(ended.usage) if ended is not None else dict(mapper.failed_usage),
            ended.cost_usd if ended is not None else mapper.failed_cost_usd,
            ended.num_model_calls if ended is not None else mapper.model_calls or 1,
        )
        self._peer_admission_open = not self._interrupted.is_set()
        self._stdin_lane_closed = False
        return node

    async def _hand_over(
        self, frame: dict[str, Any], carried: list[AgentMessage | Steer],
        tool_use_id: str | None, *, node: SessionNode | None = None,
    ) -> Exception | None:
        """Write the frame that hands ``carried`` to the CLI, and receipt it, as
        one piece of work: a turn cancelled in between would leave the CLI with a
        message its host still holds as unsent, and would send again. Returns why
        the CLI did not take the frame, or None."""
        turn_id = self._active_turn_id
        taken = False

        async def write() -> Exception | None:
            nonlocal taken
            if node is not None and self._interrupted.is_set():
                self._forget_boundary(carried)  # a Stop: the turn does not go on
                return RuntimeError("the turn was interrupted")
            try:
                await self._write_frame(frame)
                taken = True
            except (OSError, RuntimeError) as exc:
                self._forget_boundary(carried)
                return exc
            except BaseException:
                self._forget_boundary(carried)
                raise
            if node is not None:
                await self.store.append(self.session_id, node)
            if carried:
                await self._receipt_boundary(
                    carried, tool_use_id, turn_id, node_id=node.node_id if node else None)
            return None

        task = asyncio.ensure_future(write())
        self._hand_overs.add(task)
        task.add_done_callback(self._hand_overs.discard)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # Bounded only until the CLI has the frame: one that no longer reads
            # its stdin never takes it, but a taken one is receipted however
            # slow the store is.
            await asyncio.wait({task}, timeout=_HAND_OVER_GRACE_S)
            if not taken:
                task.cancel()
            await asyncio.wait({task})
            raise

    # ─── ExecutionEngine interface ───────────────────────────────────────

    async def submit(self, op: Op) -> None:
        if isinstance(op, BackgroundTaskFinished):
            await self._finish_background_task(op)
        elif isinstance(op, UserTurn):
            if self._abandoned:
                raise RuntimeError("this engine was released; start a new one")
            if self._turn_task and not self._turn_task.done():
                raise RuntimeError("a turn is already running; Interrupt it first")
            self._interrupted.clear()
            self._stdin_lane_closed = False
            if self._stop_carryover_until is not None:
                # The Stop that cut this turn's switch short is this turn's.
                if asyncio.get_running_loop().time() <= self._stop_carryover_until:
                    self._interrupted.set()
                self._stop_carryover_until = None
            self._turn_task = asyncio.create_task(self._run_turn(op))
        elif isinstance(op, Resume):
            # The CLI owns its own transcript; fluid cannot hand it a head node
            # to continue from. Say so plainly rather than dropping the op.
            raise NotImplementedError("Resume is not supported by the delegated engine")
        elif isinstance(op, AgentMessage):
            self._admit_peer(op)
        elif isinstance(op, Steer):
            await self._deliver_steer(op)
        elif isinstance(op, Interrupt):
            self._peer_admission_open = False
            self._drop_pending_peers()
            self._interrupted.set()
            self._clear_main_compaction()
            pulse, self._stop_pulse = self._stop_pulse, asyncio.Event()
            pulse.set()
            await self._send_interrupt()
        elif isinstance(op, RespondQuestion):
            if not await self._answer_question(op):
                raise ValueError(f"unknown question: {op.request_id}")
        elif isinstance(op, RespondPermission):
            fut = self._pending_permissions.get(op.request_id)
            if fut is not None and not fut.done():
                fut.set_result(op)
            else:
                # Never silent: a decision nobody waits for leaves the CLI
                # parked on its request until the timeout denies it.
                logger.warning(
                    "permission decision for %s matched no open request; ignored",
                    op.request_id,
                )
        elif isinstance(op, SetModel):
            await self._apply_setting({"subtype": "set_model", "model": op.model})
            self.model = op.model
        elif isinstance(op, SetPermissionMode):
            mode = "default" if op.mode == "plan" else op.mode
            await self._apply_setting({
                "subtype": "set_permission_mode",
                "mode": _cli_permission_mode(mode, self.cli_version),
            })
            self.permission_mode = mode
        else:  # Fork / Rewind: unsupported under delegation (see EngineCaps)
            raise NotImplementedError(f"op not supported by DelegatedLoop: {type(op).__name__}")

    async def set_run_settings(self, *, effort: str | None, fast: bool) -> None:
        """Session-only flag settings; never write account/project configuration.

        The CLI acknowledges the change at once but reads Fast mode once, when
        a turn starts: a change during a running turn takes effect on the next
        turn, and every remaining request of this one keeps the speed it began
        with (Claude Code 2.1.316). :meth:`fast_waits_for_next_turn` reports
        that state.

        Only an acknowledged change reaches the running turn's record. A result
        that lands first reports no change, and a refused or unanswered change
        leaves nothing to take back. Whether a change came before or after the
        attempt now running is read from their order on stdin, because that is
        what the CLI saw: a turn can be sent between this call and its frame.

        The payload keeps the settings' ``env`` block with ``FORCED_CHILD_ENV``
        on top, as ``--settings`` does, so a re-sent flag layer never drops
        the steer override.
        """
        base = self._settings_object()
        if base is None:
            raise ValueError(
                "the delegated loop's settings name a file, so run settings "
                "cannot be merged into them"
            )
        settings = _with_forced_env({**base, "effortLevel": effort, "fastMode": fast})
        # Only the run settings join the host's own: what _settings_object
        # derives (skill overrides from the settings files, attribution, ...)
        # is derived again for every payload, so a later file edit still counts.
        saved = _with_forced_env(
            {**(self._host_settings() or {}), "effortLevel": effort, "fastMode": fast},
        )

        def acknowledged(sent_at: int) -> None:
            self.effort = effort
            self.settings = _settings_json(saved)
            live = self._live_mapper
            if live is None:
                return
            live.fast_acked = fast
            if sent_at < live.fast_sent_at:
                # The attempt's user frame came after this one, even if its
                # answer did not, so the attempt started with this setting.
                live.fast_at_start = fast

        await self._apply_setting(
            {"subtype": "apply_flag_settings", "settings": settings}, on_ack=acknowledged,
        )

    def fast_waits_for_next_turn(self) -> bool:
        """True while the running turn's speed differs from the Fast setting."""
        mapper = self._live_mapper
        return mapper is not None and mapper.fast_waits

    def _fast_setting(self) -> bool:
        """The Fast setting a turn sent now starts with."""
        return (self._host_settings() or {}).get("fastMode") is True

    def _host_settings(self) -> dict[str, Any] | None:
        """The host's settings JSON object as given, or None for non-object input."""
        raw = getattr(self, "settings", None)
        try:
            parsed = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            return None
        return parsed if isinstance(parsed, dict) else None

    def _settings_object(self) -> dict[str, Any] | None:
        """Host settings with owned attribution, or None for non-object input.

        The CLI accepts file paths too, but those cannot enforce this policy.
        The skill list's description cap (``SKILL_LISTING_DESC_CHARS``) is
        sent unless the host's settings name their own value, and so is the
        ``skillOverrides`` state of each ``HIDDEN_BUNDLED_SKILLS`` entry the
        host's own ``skillOverrides`` does not name.
        """
        parsed = self._host_settings()
        if parsed is None:
            return None
        from fluid.context.attribution import cli_attribution

        settings = {
            "skillListingMaxDescChars": SKILL_LISTING_DESC_CHARS,
            **parsed,
            "attribution": cli_attribution(self.commit_attribution),
        }
        given = parsed.get("skillOverrides")
        settings["skillOverrides"] = {
            **{name: "user-invocable-only" for name in HIDDEN_BUNDLED_SKILLS},
            **(given if isinstance(given, dict) else {}),
        }
        excludes = self._project_bound_excludes()
        if excludes:
            given = parsed.get("claudeMdExcludes")
            kept = [p for p in given if isinstance(p, str)] if isinstance(given, list) else []
            settings["claudeMdExcludes"] = [*kept, *(p for p in excludes if p not in kept)]
        return settings

    def _project_bound_excludes(self) -> list[str] | None:
        """Exclude patterns for the folders above ``project_bound``.

        ``[]`` without a bound; None when one cannot be written (the spawn
        then stops in ``_check_project_bound``).
        """
        bound = getattr(self, "project_bound", None)
        if not bound:
            return []
        config_dir = self._child_env().get("CLAUDE_CONFIG_DIR") or os.path.join(
            os.path.expanduser("~"), ".claude",
        )
        try:
            return project_bound_excludes(bound, config_dir)
        except (OSError, ValueError):
            return None

    def _check_project_bound(self) -> None:
        """Stop a spawn that could load files from outside ``project_bound``.

        Called after ``_version_guard``. An unknown version stops it too: the
        older CLIs load a project's rules whatever the flags say.
        """
        if not getattr(self, "project_bound", None):
            return
        if not _version_at_least(self.cli_version, PROJECT_BOUND_SINCE):
            found = self.cli_version or "an unknown version"
            raise ClaudeProjectGateError(
                f"Claude Code {PROJECT_BOUND_SINCE} or newer is needed to keep "
                f"other folders' instruction files out of this run (found "
                f"{found}). Update it with `claude update`."
            )
        if self._project_bound_excludes() is None:
            raise ClaudeProjectGateError(
                "A folder above this project has a name Claude Code's exclude "
                "patterns cannot express (a backslash), so the instruction "
                "files above the project cannot be kept out. Move the project "
                "or use another provider."
            )

    async def aclose(self) -> None:
        """End the session and give back everything the loop holds.

        A caller may close the loop under a deadline, so the steps that only
        wait can be cancelled, and any step can fail. What holds an OS resource
        is released regardless. A bridge server left open matters beyond a
        leak: uvloop keeps only TCP servers alive, so the garbage collector
        takes a dropped unix one, and its descriptor is closed twice. The second
        close can land on a file another thread has just opened with that
        number, which then reads short or gets another file's bytes.
        """
        drain = None
        try:
            try:
                await self._stop_live_work()
            finally:
                self._release_bridge_resources()
            # The learner's drain (session reflection) starts only once the CLI
            # is stopped, so a close cancelled before then starts none. It is
            # its own task with its own bounded budget: the caller's deadline
            # (five seconds) ends this close's wait for it, never the call.
            if self._journal is not None:
                from fluid.codemode.journal import start_drain, wait_drain

                drain = start_drain(self._journal)
            if self._socket_server is not None:
                try:
                    await self._socket_server.wait_closed()
                except Exception:
                    pass
            # A steer check still reading a transcript gets a moment to report.
            if self._steer_scans:
                try:
                    await asyncio.wait(set(self._steer_scans), timeout=2)
                except Exception:
                    logger.debug("waiting for the steer check failed", exc_info=True)
                for task in list(self._steer_scans):
                    task.cancel()
            if drain is not None:
                await wait_drain(drain)
        finally:
            await self.bus.close()

    async def _stop_live_work(self) -> None:
        """Settle waiters, end the running turn, and stop the CLI.

        The CLI is stopped however the steps before it end: nothing else holds
        its handle once the loop is dropped. A cancelled close gives it only a
        moment to exit, because the caller's deadline has already passed.

        Anything still running is cancelled first, however this ends: a resumed
        turn would read the CLI's exit as a refused ``--resume``, wipe the valid
        handle and start another CLI.
        """
        grace = _CLI_EXIT_GRACE_S
        try:
            self._peer_admission_open = False
            self._drop_pending_peers()
            # Close wake admission before the interrupt's first await. Lifecycle
            # cleanup cancels a question wake AND the turn it directly awaits,
            # so the active-turn check and interrupt must precede that cleanup.
            self._background_closed = True
            # The reader may map the CLI's result while the interrupt write
            # yields: it must already know this is a stopped turn, not a
            # rejected resume handle to discard and replay.
            self._interrupted.set()
            if self._turn_task and not self._turn_task.done():
                # EOF closes input, not an in-flight provider reply. Ask the CLI
                # to abort without letting a blocked stdin hold up close.
                try:
                    await asyncio.wait_for(self._send_interrupt(), timeout=_CLI_CLOSE_INTERRUPT_S)
                except Exception:
                    logger.debug("interrupting the closing claude CLI failed", exc_info=True)
            await self._close_background_lifecycle()
            # Settle anyone parked on a control reply: the CLI is going away, so
            # they get "unavailable" now instead of waiting out the timeout.
            for request_id, fut in list(self._pending_controls.items()):
                if not fut.done():
                    fut.set_result(ControlReply(
                        request_id=request_id, ok=False, error="engine closed",
                    ))
            if self._turn_task and not self._turn_task.done():
                self._turn_task.cancel()
                await await_cancelled_child(self._turn_task)
            await self._emit_session_end()
        except asyncio.CancelledError:
            grace = _CANCELLED_EXIT_GRACE_S
            raise
        finally:
            self._cancel_running_work()
            await self._stop_process(grace=grace)

    async def release_abandoned(self) -> None:
        """Give back the OS resources of a session already given up on.

        For a loop whose owner has moved on, so a replacement engine may be
        writing this session's events by now. That rules out ``aclose()``: its
        ``SessionEnd`` hook and journal drain would make this loop a second
        writer, and sequence numbers would collide. So this stops the CLI and
        frees the bridge, and publishes nothing.

        Whatever is still running is cancelled before the CLI stops. A resumed
        turn waiting on its first frame would otherwise read that stop as the
        CLI refusing ``--resume``, wipe the valid handle and start another CLI.
        """
        self._abandoned = True
        self._background_closed = True  # no new wake, which would spawn a CLI
        try:
            await self._cancel_abandoned_work()
        finally:
            if self._session is not None:
                discard_events(self.store, self._session.session_id)
            try:
                await self._stop_process(grace=_CANCELLED_EXIT_GRACE_S)
            finally:
                self._release_bridge_resources()

    def _cancel_running_work(self) -> set[asyncio.Task]:
        """Cancel the running turn and any wake; returns those still finishing.

        Synchronous, so it cannot be cut short, and a turn waiting on the CLI
        takes this cancellation ahead of any end of output that follows.
        """
        if self._background_wake_retry is not None:
            self._background_wake_retry.cancel()
            self._background_wake_retry = None
        running = {
            task
            for task in (self._turn_task, self._background_wake_task, self._question_wake_task)
            if task is not None and not task.done()
        }
        for task in running:
            task.cancel()
        return running

    async def _cancel_abandoned_work(self) -> None:
        """End the running turn and any wake; never held up past a short wait."""
        running = self._cancel_running_work()
        if running:
            await asyncio.wait(running, timeout=_CANCELLED_EXIT_GRACE_S)

    def _release_bridge_resources(self) -> None:
        """Close the bridge server and remove this loop's files.

        Synchronous on purpose: with no await in it, a cancelled close cannot
        stop part way through.
        """
        if self._socket_server is not None:
            try:
                self._socket_server.close()
            except Exception:
                logger.warning("closing the bundled tool server failed", exc_info=True)
            _OPEN_BRIDGE_SERVERS.discard(self._socket_server)
        # A "tcp:..." bridge address names no file — closing the server above is
        # the whole cleanup; only real paths get unlinked.
        for path in (self._socket_path, self._mcp_config_path, self._prompt_file):
            if path and not path.startswith("tcp:") and os.path.exists(path):
                try:
                    os.unlink(path)
                except OSError:
                    pass
        self._prompt_file = self._prompt_file_text = None
        if self._tmpdir is not None:
            bash_env = os.path.join(self._tmpdir, PIPELINE_REPORT_BASH_ENV_FILE)
            if os.path.exists(bash_env):
                try:
                    os.unlink(bash_env)
                except OSError:
                    pass
            # Only this loop's own staged plugin copies are removed as trees.
            for name in ("claude-mod", "tool-output-guard"):
                staged = os.path.join(self._tmpdir, name)
                if os.path.isdir(staged):
                    shutil.rmtree(staged, ignore_errors=True)
            self._claude_mod_dir = None
            try:
                os.rmdir(self._tmpdir)  # only once empty; never a tree delete
            except OSError:
                pass
            self._tmpdir = None

    # ─── process lifecycle ───────────────────────────────────────────────

    async def _version_guard(self) -> None:
        """Best-effort ``claude --version`` capture.

        Fatal only when the binary does not exist: that raises
        :class:`ClaudeCliMissingError` so the turn reports a setup message.
        Any other failure just leaves ``cli_version`` unset.
        """
        try:
            from fluid.tools import agent_runner

            argv, cwd, env = agent_runner.wrap([*self.claude_cmd, "--version"], None, self._child_env())
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                env=env, **({"cwd": cwd} if cwd is not None else {}),
            )
        except FileNotFoundError as exc:
            self.cli_version = None
            raise ClaudeCliMissingError() from exc
        except Exception:
            self.cli_version = None
            return
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
            text = out.decode(errors="replace").strip()
            self.cli_version = text or None
        except Exception:
            self.cli_version = None

    def _child_env(self) -> dict[str, str]:
        # The CLI child runs the model's Bash and tools, so it inherits the
        # host environment minus host secrets. ``self.env`` is what the caller
        # hands over on purpose (provider keys, fal.ai key) and goes on top.
        # A caller may also name inherited variables this child must not see
        # (``FLUID_CHILD_ENV_UNSET``), e.g. a host Anthropic key while the
        # user chose to run the CLI on their subscription.
        from fluid.tools.child_env import claude_cli_env_with_overlay

        env = claude_cli_env_with_overlay(self.env, os.environ)
        # ``FORCED_CHILD_ENV`` goes on last, so neither the host environment
        # nor the caller's overlay can change it:
        #
        # * CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1. The loop reads stdout only
        #   during its own turns, so the CLI's background jobs
        #   (run_in_background, auto-backgrounding, Monitor) would report into
        #   a between-turn wake no one reads. A no-op on a CLI that predates
        #   the switch.
        # * CLAUDE_CODE_THRIFTY_SONIC=0. In bypassPermissions and auto modes
        #   CLI 2.1.285 attaches a per-turn "do your work through Bash" steer
        #   that moves reads, searches and edits off Read/Grep/Glob/Edit onto
        #   cat/grep/sed, and the same switch trims the Read/Edit/Write tool
        #   descriptions. It is forced on for the Opus 5.5 and Fable 5.1
        #   prompt bundles (every session on those models) and cohort-gated
        #   for other models. The variable is read before either gate, so
        #   this override must stay unconditional. It is undocumented: a CLI
        #   that renames it ignores it, which the steer check after each
        #   spawn's first turn reports (``_scan_for_bash_first_steer``).
        #
        # Settings-file env blocks are applied over the process env at CLI
        # startup, so ``_build_argv`` also sends these through ``--settings``.
        env.update(FORCED_CHILD_ENV)
        return env

    async def _stop_process(self, *, grace: float = _CLI_EXIT_GRACE_S) -> None:
        """End the CLI process and everything it spawned.

        Closing stdin is the stream-json CLI's own exit signal, and the clean
        path lets it shut down its MCP children itself. A process still alive
        after ``grace`` seconds is killed as a tree: on POSIX the CLI runs in
        its own session so its whole process group goes, on Windows
        ``taskkill /T`` walks the descendants. Plain ``terminate()`` reached
        only the CLI and left those children orphaned.

        A clean exit is not the end of the tree either: the CLI closes its MCP
        servers, but a shell command the model backgrounded (a dev server, a
        test run, ``nohup``) is still in the CLI's process group and outlives
        it. On POSIX that group is ended as soon as the CLI is gone (#436).
        """
        self._clear_main_compaction()
        self._tool_output_guard_ready = False
        self._tool_output_guard_nonce = ""
        receipt = getattr(self, "_tool_output_guard_receipt", None)
        self._tool_output_guard_receipt = None
        proc, self._proc = self._proc, None
        job, self._proc_job = getattr(self, "_proc_job", None), None
        self._stdout_backlog.clear()
        self._stdout_desynced = False
        # Its replay tracking goes with it: the next CLI has compacted nothing.
        self.__dict__.pop("_replays", None)
        try:
            if proc is not None:
                await self._end_process(proc, grace)
        finally:
            if proc is not None:
                self._transcript_idle()
            self._stop_stderr_tail()
            # Windows: whatever the CLI started, orphans included, ends here.
            close_job(job)
            # After the process stops, so session.start cannot recreate it.
            if receipt:
                try:
                    os.unlink(receipt)
                except OSError:
                    pass

    async def _end_process(self, proc: asyncio.subprocess.Process, grace: float) -> None:
        if proc.returncode is not None:
            await _end_process_group(proc.pid)
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception:  # noqa: BLE001 — a closed pipe is the goal
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=grace)
            await _end_process_group(proc.pid)
            return
        except (TimeoutError, ProcessLookupError):
            pass
        except asyncio.CancelledError:
            # The caller's deadline came before the grace ran out. The CLI and
            # what it started must still go: nothing else holds their handle.
            logger.info("ending the claude CLI tree: its close was cancelled during the exit grace")
            try:
                await asyncio.wait_for(_kill_cli_tree(proc, group_grace=0), timeout=_CANCELLED_KILL_WAIT_S)
            except Exception:  # best effort; the cancel still goes on
                logger.debug("killing the claude CLI tree failed", exc_info=True)
            raise
        logger.info("ending the claude CLI tree: still running %.1fs after its stdin closed", grace)
        try:
            await asyncio.wait_for(_kill_cli_tree(proc), timeout=_KILLED_CLI_WAIT_S)
        except Exception:  # noqa: BLE001 — best effort; the loop is closing
            pass

    def _bridge_tool_permitted(self, name: str) -> bool:
        """The session tool restriction, applied to a bridge-served tool.

        Mirrors ``NativeLoop._tool_permitted``: ``allowed_tools=None`` permits
        everything, otherwise the name must match; ``disallowed_tools`` then
        subtracts. The CLI sees the tool as ``mcp__fluid_bundled__<name>``, so
        a pattern written against either spelling counts. The CLI's own
        ``--disallowed-tools`` flag never reaches a bridge tool on its own:
        it matches the registry name while the CLI calls the prefixed one.
        A one-shot loop permits no tool at all.
        """
        if getattr(self, "one_shot", False):
            return False
        spellings = (name, _BUNDLED_PREFIX + name)
        if self.disallowed_tools and any(
            matches_tool_pattern(s, self.disallowed_tools) for s in spellings
        ):
            return False
        if self.allowed_tools is None:
            return True
        return any(matches_tool_pattern(s, self.allowed_tools) for s in spellings)

    async def _start_bundled_server(self) -> None:
        """Expose the registry's inproc/builtin tools over a local socket and
        point ``--mcp-config`` at a bundled stdio server that bridges to it.

        Transport: a unix domain socket where the platform has one, otherwise
        (Windows — no ``AF_UNIX``) a **loopback-only** TCP socket on an
        ephemeral port. Either way every request must carry this session's
        bridge token, handed to the child through the config's ``env``; the
        server also applies the session tool filter and, when the loop has
        them, the permission engine and hooks.
        """
        if self.registry is None or self._socket_server is not None:
            return
        from fluid.tools.mcp.bundled_server import (
            JsonHttpRoute,
            serve_registry_socket,
            write_bundled_config,
        )

        specs = [
            s for s in self.registry.list_tools(loaded_only=True)
            if s.source in ("inproc", "builtin") and self._bridge_tool_permitted(s.name)
        ]
        # The mod's usage reports ride the same socket as an HTTP route, so
        # the socket also runs for a session whose bridge serves no tool.
        usage_route = self.claude_mod and self.plan_usage_sink is not None
        compaction_route = self.claude_mod and self.claude_mod_compaction
        routes = {}
        if usage_route:
            routes[USAGE_PATH] = self._take_plan_usage
        if compaction_route:
            routes[COMPACT_PATH] = JsonHttpRoute(self._compact_mod_messages, MAX_COMPACT_BODY_BYTES)
        # Written even when it names no server: the config is what carries
        # --strict-mcp-config, and an empty one is how the child is told to
        # connect none of the user's own servers.
        tmpdir = self._ensure_tmpdir()
        self._mcp_config_path = os.path.join(tmpdir, "mcp.json")
        use_unix = hasattr(socket, "AF_UNIX")
        self._socket_path = (
            os.path.join(tmpdir, "bundled.sock") if use_unix else "tcp:127.0.0.1:0"
        )
        if specs or routes:
            self._socket_server = await serve_registry_socket(
                self.registry, self._socket_path, self.ctx,
                token=self._bridge_token,
                tool_filter=self._bridge_tool_permitted,
                permissions=self.permissions,
                hooks=self.hooks,
                on_stop=self._hook_stop,
                http_token=self._mod_token if routes else None,
                http_routes=routes or None,
                deferred=self.bridge_deferred,
                read_only_hints=True,
                agent_id_for_tool=self._bridge_agent_id,
                work=self.bridge_work,
            )
            _OPEN_BRIDGE_SERVERS.add(self._socket_server)
            self._usage_route = usage_route
            self._compaction_route = compaction_route
            if not use_unix:
                # Port 0 was an ask for *any* free port — resolve what we got so
                # the child config names the port it can actually dial.
                port = self._socket_server.sockets[0].getsockname()[1]
                self._socket_path = f"tcp:127.0.0.1:{port}"
        write_bundled_config(
            self.registry, self._mcp_config_path,
            # A one-shot loop connects none of the user's own servers either.
            socket_path=self._socket_path,
            user_servers=None if getattr(self, "one_shot", False) else self.mcp_servers,
            token=self._bridge_token, tool_filter=self._bridge_tool_permitted,
            cli_env=self._child_env(),
        )

    def _build_argv(self) -> list[str]:
        argv = list(self.claude_cmd) + [
            "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
        ]
        if self.model:
            argv += ["--model", self.model]
        if self.permission_mode:
            argv += [
                "--permission-mode", _cli_permission_mode(self.permission_mode, self.cli_version),
            ]
            if not _cli_older_than(
                self.cli_version, _CLI_FLAGS_SINCE,
            ) and not _root_outside_deliberate_sandbox(self._child_env()):
                # Makes Bypass selectable later without turning it on. The
                # CLI refuses ``set_permission_mode bypassPermissions`` from a
                # process launched in another mode unless this flag was given
                # (``bypass_not_launched``), and a switch to Bypass then fails.
                # Left off for a root-run CLI outside a sandbox, which exits
                # on this flag: there only a later switch to Bypass fails,
                # as a Bypass launch would.
                argv += ["--allow-dangerously-skip-permissions"]
        # Route permission decisions to the harness: without this the headless
        # CLI never emits ``can_use_tool`` control_requests (it silently
        # auto-denies), so the PermissionBridge below would never fire.
        argv += ["--permission-prompt-tool", "stdio"]
        if self.cli_session_id:
            argv += ["--resume", self.cli_session_id]
        if self._mcp_config_path:
            # Strict: the child connects the servers fluid wrote (the bundled
            # bridge plus the session's configured servers) and none of the
            # ones its own settings files name.
            argv += ["--mcp-config", self._mcp_config_path, "--strict-mcp-config"]
        argv += self._prompt_argv()
        argv += self._one_shot_argv()
        for d in self.add_dirs or ():
            argv += ["--add-dir", d]
        granted = list(dict.fromkeys(self.permission_grants))
        if granted:
            argv += ["--allowed-tools", ",".join(granted)]
        if self.disallowed_tools:
            argv += ["--disallowed-tools", ",".join(self.disallowed_tools)]
        if self.effort:
            argv += ["--effort", self.effort]
        argv += ["--settings", self._settings_arg()]
        if self.setting_sources is not None:
            argv += ["--setting-sources", ",".join(self.setting_sources)]
        argv += self._claude_mod_argv()
        if self.partial:
            argv += ["--include-partial-messages"]
        return argv

    def _one_shot_argv(self) -> list[str]:
        """A one-shot loop's CLI surface: no built-in tools, no skills.

        ``--tools ""`` drops every built-in tool definition (and with them the
        deferred-tool, agent and skill listings the CLI attaches to the first
        message); ``--disable-slash-commands`` drops the skill listing that
        would otherwise remain. The bridge serves no tool either
        (_bridge_tool_permitted), so the request carries no tool at all. A CLI
        too old for a flag (``_TOOLS_FLAG_SINCE``,
        ``_DISABLE_SLASH_COMMANDS_SINCE``) runs without it rather than failing.
        """
        if not getattr(self, "one_shot", False):
            return []
        version = getattr(self, "cli_version", None)
        argv: list[str] = []
        if not _cli_older_than(version, _TOOLS_FLAG_SINCE):
            argv += ["--tools", ""]
        if not _cli_older_than(version, _DISABLE_SLASH_COMMANDS_SINCE):
            argv += ["--disable-slash-commands"]
        return argv

    def _claude_mod_argv(self) -> list[str]:
        """``--plugin-dir`` with this session's copy of the mod, or nothing.

        Nothing when the switch is off, when the CLI's version is unknown or
        older than ``CLAUDE_MOD_SINCE``, or when the copy cannot be made; the
        optional guidance is then absent, but the separate tool-output guard
        is still staged. A CLI that cannot load the optional mod still runs
        the turn: it lists the failure in its init frame (see
        ``_check_claude_mod``) and goes on without it.
        ``--setting-sources`` does not affect a --plugin-dir mod (checked on
        2.1.287 with an empty list, ``project`` and all three).
        """
        self._claude_mod_dir = None
        if not getattr(self, "claude_mod", False):
            self._claude_mod_state = "off"
            return []
        version = getattr(self, "cli_version", None)
        if not _version_at_least(version, CLAUDE_MOD_SINCE):
            self._claude_mod_state = (
                f"skipped: CLI {version} is older than {CLAUDE_MOD_SINCE}"
                if _version_key(version) is not None else "skipped: CLI version unknown"
            )
            return []
        try:
            path = _stage_claude_mod(self._ensure_tmpdir())
        except OSError as exc:
            logger.warning(
                "could not copy AI Shuffle's Claude Code mod into the session "
                "directory (%s); this CLI runs without it", exc,
            )
            self._claude_mod_state = "skipped: copy failed"
            return []
        self._claude_mod_dir = path
        self._claude_mod_state = "requested"
        return ["--plugin-dir", path]

    def _check_claude_mod(self, mapper: StreamJsonMapper) -> None:
        """Once per process: say whether the CLI loaded the mod it was given.

        The init frame lists every plugin the CLI loaded and every folder it
        could not read. A hooks module that fails inside a listed plugin is
        reported only in the CLI's debug log; its hooks are skipped and the
        CLI's own text goes out, as without the mod.
        """
        staged: str | None = getattr(self, "_claude_mod_dir", None)
        if staged is None:
            return
        if getattr(self, "_claude_mod_listed", None) is not None:
            return
        if mapper.cli_plugins is None:
            return
        self._claude_mod_listed = CLAUDE_MOD_PLUGIN in mapper.cli_plugins
        if self._claude_mod_listed:
            logger.info("claude CLI loaded AI Shuffle's mod (%s)", CLAUDE_MOD_PLUGIN)
            return
        errors = [
            str(e.get("message") or e.get("type") or e)
            for e in mapper.cli_plugin_errors
            if staged in str(e.get("path") or e.get("message") or "")
        ]
        logger.warning(
            "claude CLI did not list AI Shuffle's mod (%s)%s; the session runs "
            "without it", CLAUDE_MOD_PLUGIN,
            f": {'; '.join(errors)}" if errors else "",
        )

    def _claude_mod_env(self) -> dict[str, str]:
        """The mod-only bridge transport, when at least one route is mounted.

        Called after ``_build_argv``, which decides the mod per spawn. With
        compaction off the usage environment is unchanged.
        """
        if not (getattr(self, "_claude_mod_dir", None) and (
            getattr(self, "_usage_route", False) or self._compaction_route
        )):
            return {}
        address = self._socket_path or ""
        origin = f"http://{address[4:]}" if address.startswith("tcp:") else "http://localhost"
        env = {CLAUDE_MOD_URL_ENV: f"{origin}{USAGE_PATH}"}
        if not address.startswith("tcp:"):
            env[CLAUDE_MOD_SOCKET_ENV] = address
        env[CLAUDE_MOD_TOKEN_ENV] = self._mod_token
        if self._compaction_route:
            env[CLAUDE_MOD_COMPACT_URL_ENV] = f"{origin}{COMPACT_PATH}"
        return env

    def _pipeline_report_env(self, child_env: dict[str, str]) -> dict[str, str]:
        """``BASH_ENV`` for this spawn when the CLI's Bash tool runs bash.

        Claude Code's own Bash tool then reports a pipeline stage that failed
        behind a last stage that exited 0, as Fluid's Bash does
        (:func:`fluid.tools.shell.pipeline_report_bash_env`); the command the
        model wrote is what every permission check, hook and transcript sees.
        Rewritten on every spawn. Nothing for a CLI whose environment already
        names a ``BASH_ENV`` (the user's file is read by bash itself, as
        before), zsh, a one-shot loop (it runs no tool), a POSIX user with
        no bash startup file or an environment in which bash reads no
        ``BASH_ENV`` (posix mode, an exported ``SHELLOPTS``, differing real
        and effective ids: the CLI's snapshot then carries no function, so
        nothing would ever unset ``BASH_ENV`` in a tool shell that does not
        read it), or a folder that cannot be written: the CLI then gets the
        environment it had before."""
        bash = claude_code_bash(child_env)
        if (
            getattr(self, "one_shot", False)
            or bash is None
            or (bash.name != "git-bash" and not claude_code_saves_functions(child_env))
            or not claude_code_snapshot_reads_bash_env(child_env)
        ):
            return {}
        try:
            path = os.path.join(self._ensure_tmpdir(), PIPELINE_REPORT_BASH_ENV_FILE)
        except OSError:
            return {}
        direct = bash.name == "git-bash"
        value = bash_env_value(path.replace("\\", "/") if direct else path)
        # Fluid's own file handed back (a respawn) counts as none.
        if child_env.get("BASH_ENV") not in (None, "", value):
            return {}
        try:
            with open(path, "w", encoding="utf-8", newline="") as fh:
                fh.write(pipeline_report_bash_env(value, direct=direct))
        except OSError:
            return {}
        return {"BASH_ENV": value}

    def _tool_output_guard_env(self) -> dict[str, str]:
        return {
            f"{TOOL_OUTPUT_GUARD_ENV}RECEIPT": self._tool_output_guard_receipt or "",
            f"{TOOL_OUTPUT_GUARD_ENV}NONCE": self._tool_output_guard_nonce,
        }

    def _check_tool_output_guard(self) -> bool:
        """Read only the host-chosen, per-process receipt; never tool content."""
        if self._tool_output_guard_ready:
            return True
        if not self._tool_output_guard_receipt or not self._tool_output_guard_nonce:
            return False
        try:
            with open(self._tool_output_guard_receipt, encoding="utf-8") as receipt:
                self._tool_output_guard_ready = receipt.read(256) == self._tool_output_guard_nonce
        except (OSError, UnicodeError):
            return False
        return self._tool_output_guard_ready

    async def _compact_mod_messages(self, body: Any) -> dict[str, Any]:
        """The bridge's compaction route (:meth:`_answer_mod_compaction`), with
        a logged reason whenever it does not answer with rows. The reason is
        kept for :meth:`_cli_pre_compact`, which says why Claude Code's own
        summarizer runs. Only a :class:`CompactionRefused` is quoted (its text
        never holds content); any other error is named by its type.
        """
        self._compaction_refusal = "Fluid's answer was not ready in time"
        trigger = body.get("trigger") if isinstance(body, dict) else None
        trigger = trigger if trigger in ("manual", "auto", "plugin") else "auto"
        try:
            answer = await self._answer_mod_compaction(body, trigger)
        except Exception as exc:
            reason = str(exc) if isinstance(exc, CompactionRefused) else type(exc).__name__
            self._compaction_refusal = reason
            # The mod falls back for an automatic compaction and leaves a
            # manual one as it is.
            logger.info("claude mod compaction refused (%s): %s", trigger, reason)
            raise
        if "messages" in answer:
            self._compaction_refusal = ""
        return answer

    async def _answer_mod_compaction(self, body: Any, trigger: str) -> dict[str, Any]:
        """Claude Code's rows, compacted.

        ``{"messages": [...]}`` when Fluid made them smaller. ``{"skip":
        reason}`` when it could not (:class:`NothingToCompact`): the mod
        leaves a manual compaction as it is (an honest no-op, never Claude
        Code's summarizer) and lets an automatic one at the context limit
        fall back to Claude Code. The host's emergency compaction (a
        ``/compact`` it sent for a turn the context limit cut off, after
        Fluid's own reclaimed nothing) answers ``{"fallback": reason}``
        instead: Claude Code's summarizer may stand in, as for an automatic
        one. ``ValueError`` (a 400) for a request or rows that do not
        validate.
        """
        if (not self._compaction_route or not isinstance(body, dict)
                or type(body.get("v")) is not int or body["v"] != 1
                or body.get("agentId") is not None):
            raise CompactionRefused("invalid compaction request")
        if self.registry is None or not all(
            self.registry.available(name) and self._bridge_tool_permitted(name)
            for name in ("HistoryExpand", "HistorySearch")
        ):
            raise CompactionRefused("this chat's tools do not include HistoryExpand and HistorySearch")
        received = time.monotonic()
        turn_id = self._active_turn_id
        meta = await self._ensure_session()
        nodes = await self.store.load_path(meta.session_id)
        host_turns = await self._host_turns(meta.session_id)
        started = time.monotonic()
        archive: list[dict[str, str]] = []
        checkpoint: dict[str, Any] = {}
        report: dict[str, Any] = {}
        # Once Claude Code compacts, it may print rows of the stored path again
        # (#679): their ids are not new activity. It compacts after a valid
        # answer, or with its own summarizer when the mod hands one back
        # unanswered: an automatic compaction (the mod falls back for a skip,
        # an error or an answer later than its wait) or the host's emergency
        # one. An automatic one turns the filter on now, before the slow work:
        # the mod may give up waiting and Claude Code reprint rows while it
        # runs. A manual one Fluid refuses or skips is left as it is, so the
        # filter stays off for it until it is answered in time.
        if trigger == "auto":
            self._replay_filter.seed(nodes)
        compaction_id = new_id("cmp")
        try:
            # Pure CPU over the whole path: off the event loop, so the turn's
            # stream and the bridge's other routes keep moving meanwhile.
            messages = await asyncio.to_thread(
                compact_messages, body.get("messages"), nodes,
                host_turns=host_turns, context_window=self.compaction_window, trigger=trigger,
                archive=archive, checkpoint=checkpoint, report=report,
            )
        except NothingToCompact as exc:
            self._compaction_refusal = str(exc)
            if trigger == "auto":
                logger.info("claude mod compaction fell back to the CLI summarizer: %s", exc)
            elif trigger == "manual" and self._turn_emergency_compaction:
                logger.info("emergency compaction at the context limit: Fluid has nothing "
                            "more to compact; Claude Code's summarizer stands in: %s", exc)
                self._replay_filter.seed(nodes)
                return {"fallback": NOTHING_TO_COMPACT}
            else:
                self._compact_noop = True
                logger.info("claude mod compaction (%s): nothing more to compact; "
                            "left as it is, no summarizer", trigger)
            return {"skip": NOTHING_TO_COMPACT}
        fresh = archive
        if archive:
            # Claude Code's own rows the answer leaves out are written first,
            # so the refs the note cites resolve before the model reads them.
            # A failed write refuses the compaction (manual: left as it is).
            # An entry already archived (its id is a hash of its text: an
            # earlier answer Claude Code never applied, its wait having run
            # out, dropped the same row) is not written again (#727).
            try:
                recall = self.ctx.extra.get("history_recall")
                known = await recall.archived_ids() if isinstance(recall, HistoryRecall) else set()
                fresh = [entry for entry in archive if entry["node_id"] not in known]
                if fresh:
                    await self._emit(ContextArchived(
                        session_id=meta.session_id, turn_id=self._active_turn_id,
                        entries=tuple(fresh),
                    ))
            except Exception as exc:
                logger.warning("claude mod compaction: could not archive dropped rows: %s",
                               type(exc).__name__)
                raise ValueError("could not archive the rows it would drop") from exc
        # The mod stopped waiting before this answer was ready: it fell back
        # (automatic) or skipped (manual), so no boundary will apply it.
        late = time.monotonic() - received > MOD_COMPACT_WAIT_S
        if not late:
            self._replay_filter.seed(nodes)
        # The answer's rows are expected only once a boundary says Claude Code
        # applied it (_bind_compaction). Set here, a late answer's text rows
        # would hide a fresh model reply with the same words.
        if checkpoint.get("skipped"):
            logger.warning("claude mod compaction %s: no portable checkpoint (%s); a re-seed "
                           "on another worker starts from the stored path, compacted to "
                           "fit its window", compaction_id, checkpoint["skipped"])
        if report.get("request_folded"):
            logger.info("claude mod compaction (%s): keeping the running request and what was "
                        "typed since whole would save too little; they fold like finished ones", trigger)
        if report.get("input_tokens_cut"):
            logger.info("claude mod compaction (%s) cut ~%d tokens of old tool call inputs",
                        trigger, report["input_tokens_cut"])
        if report and not report.get("met"):
            # The target is a soft goal, not the selected context window.
            # Preserving recent results/instructions can legitimately exceed it.
            at_limit = (self.compaction_window is not None
                        and report.get("after_tokens", 0) >= self.compaction_window)
            log = logger.warning if at_limit else logger.info
            log("claude mod compaction (%s) kept ~%d tokens, over its %d soft goal; "
                "what is left: %s", trigger, report.get("after_tokens", 0),
                report.get("target_tokens", 0), report.get("contributors"))
        if late:
            logger.warning("claude mod compaction %s (%s) answered after the mod's %.0fs "
                           "wait; it cannot be applied and gets no checkpoint",
                           compaction_id, trigger, MOD_COMPACT_WAIT_S)
        elif self._active_turn_id == turn_id and not self._interrupted.is_set():
            # An in-flight bridge request may outlive an interrupt or its turn.
            # It must not reopen an answer that the turn's cleanup dropped.
            self._open_compaction(_CompactionTxn(
                compaction_id=compaction_id,
                handles=_posted_handles(body["messages"]),
                rows=messages,
                checkpoint=checkpoint if checkpoint.get("through") else None,
            ))
        logger.info("claude mod compacted through Fluid (%s, %s): %d -> %d messages, %d "
                    "archived (%d new), %.3fs, no summarizer", trigger, compaction_id,
                    len(body["messages"]), len(messages), len(archive), len(fresh),
                    time.monotonic() - started)
        return {"messages": messages, "compaction_id": compaction_id}

    # The sections of the newest note not all out yet (#755), the provider call
    # that outlived its time, and the id of a compaction no Fluid answer carries,
    # set when its note goes out. Class defaults: a loop built without
    # ``__init__`` has them too, as it has ``_replay_filter``.
    _restoration: RestorationQueue | None = None
    _restoration_late: asyncio.Future[Any] | None = None
    _unanswered_compaction_id: str = ""
    # Why the compaction route gave no rows, until the summarizer that stands in
    # for it starts (``_cli_pre_compact``) or the turn ends.
    _compaction_refusal: str = ""
    _staged_note: _StagedNote | None = None
    # The note left out what an open Fluid answer showed. Only its boundary can
    # say whether that answer applied: if not, what was left out goes back.
    _note_trusted_answer: bool = False
    _instructions_due: bool = False
    # This CLI's stdout can no longer be matched to turns: a line overran the
    # stream limit, or a wake turn was still writing when the drain gave up.
    # The process is not reused; the next turn runs on a fresh CLI resumed
    # from the saved handle. ``_stop_process`` clears it.
    _stdout_desynced: bool = False
    # The newest bytes of this CLI's stderr and the task reading them
    # (``_start_stderr_tail``).
    _stderr_tail: bytearray | None = None
    _stderr_task: asyncio.Task[None] | None = None

    @property
    def _boundary_steers(self) -> dict[str, list[SteerDelivery]]:
        """Steers a tool-boundary answer carried, by tool call, until that call's
        result is stored."""
        return self.__dict__.setdefault("_boundary_steers_by_call", {})

    @property
    def _delivered(self) -> list[tuple[str | None, SteerDelivery, float]]:
        """What this leg delivered, with the call it rode and when, for the
        put-back."""
        return self.__dict__.setdefault("_delivered_steers", [])

    @property
    def _replay_filter(self) -> ReplayFilter:
        """This leg's :class:`ReplayFilter` (made on first use for a loop
        built without ``__init__``)."""
        found = self.__dict__.get("_replays")
        if found is None:
            found = self.__dict__["_replays"] = ReplayFilter()
        return found

    @property
    def _open_txns(self) -> list[_CompactionTxn]:
        """Answered compactions awaiting their boundary (made on first use for
        a loop built without ``__init__``)."""
        return self.__dict__.setdefault("_compaction_txns", [])

    @property
    def _applied(self) -> dict[str, _CompactionTxn]:
        """Applied compactions whose checkpoint is still to be written."""
        return self.__dict__.setdefault("_applied_txns", {})

    def _open_compaction(self, txn: _CompactionTxn) -> None:
        """Keep ``txn`` until a boundary applies it; the oldest go first."""
        txns = self._open_txns
        txns.append(txn)
        del txns[:-MAX_OPEN_COMPACTIONS]
        self._compaction_context_restored = False

    def _clear_main_compaction(self) -> None:
        """An ended/interrupted turn or a stopped CLI cannot apply its answers."""
        self._open_txns.clear()
        self._main_compacting = False
        self._main_boundary_due = False
        self._compaction_context_restored = False
        self._compaction_refusal = ""

    def _bind_compaction(self, frame: dict[str, Any], summary: str) -> str:
        """The compaction id of this main ``compact_boundary``: the id of the
        Fluid answer it applied, else the one its restoration note already used,
        else a fresh one.

        ``logical_parent_uuid`` is only a preference among several open answers:
        on real workers it is almost never a row the mod posted (an attachment or
        a stop-hook entry the mod's projection skips, or a uuid not in the
        transcript: 97 of 105 mechanical boundaries, Claude Code 2.1.312-2.1.316).
        The order of frames says nothing either, as a bridge answer can be given
        before stdout is read, so a ``compacting`` frame read after it may have
        been printed before it.

        A boundary from Claude Code's own summarizer has a summary or preserved
        rows, and every answer still open will never apply: compactions in one
        CLI run one at a time. Any other main boundary applied the answer it
        names, else the newest one the mod could still be applying. The applied
        answer and every older one leave the open list.

        A compaction whose note went out carries the note's id, whichever way it
        ended. A note that trusted an answer which did not apply left out what
        that answer showed, so it is owed again (``_instructions_due``).
        """
        trusted, self._note_trusted_answer = self._note_trusted_answer, False
        txns = self._open_txns
        if summary or _summarizer_boundary(frame):
            if txns:
                logger.info("compaction %s was summarized by Claude Code instead; "
                            "its Fluid answer was not applied", txns[-1].compaction_id)
                txns.clear()
            self._instructions_due = trusted
            return self._take_unanswered_id()
        parent = frame.get("logical_parent_uuid")
        chosen: int | None = None
        if txns and isinstance(parent, str) and parent:
            last = [i for i, txn in enumerate(txns) if txn.names(parent) == 2]
            held = [i for i, txn in enumerate(txns) if txn.names(parent) == 1]
            chosen = last[-1] if last else held[0] if held else None
        if chosen is None and self._latest_compaction_answer() is not None:
            chosen = len(txns) - 1
        if chosen is None:
            if txns:
                logger.info("a compaction boundary came after the mod stopped waiting for "
                            "the %d open Fluid answers; it gets no checkpoint", len(txns))
                txns.clear()
            self._instructions_due = trusted
            return self._take_unanswered_id()
        txn = txns[chosen]
        del txns[: chosen + 1]
        # The rows Claude Code may print next are this answer's (#679).
        self._replay_filter.expect(txn.rows)
        if txn.checkpoint is not None:
            applied = self._applied
            applied[txn.compaction_id] = txn
            for stale in list(applied)[:-MAX_OPEN_COMPACTIONS]:
                applied.pop(stale, None)
        self._unanswered_compaction_id = ""
        return txn.compaction_id

    def _take_unanswered_id(self) -> str:
        """The id of a compaction Fluid did not answer: its note (SessionStart
        comes before the boundary) named it first, so both carry one id."""
        compaction_id = self._unanswered_compaction_id or new_id("cmp")
        self._unanswered_compaction_id = ""
        return compaction_id

    async def _emit_compaction_checkpoint(self, event: ContextCompaction) -> None:
        """After Claude Code reports a compaction: persist the portable form
        of the answer it applied (#685), under the same transaction id.

        Only a boundary bound to one of this leg's answers
        (:meth:`_bind_compaction`) has one; a boundary from Claude Code's
        summarizer, or one naming no open answer, writes nothing. Never raises.
        """
        txn = self._applied.pop(event.compaction_id, None) if event.compaction_id else None
        if txn is None or txn.checkpoint is None or self._session is None:
            return
        checkpoint = txn.checkpoint
        try:
            await self._emit(CompactionCheckpoint(
                session_id=self._session.session_id, turn_id=event.turn_id,
                node_id=event.node_id, through=checkpoint["through"],
                rows=tuple(checkpoint["rows"]), compaction_id=txn.compaction_id,
            ))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — a re-seed aid never fails a turn
            logger.warning("could not persist the compaction checkpoint; a re-seed on "
                           "another worker would replay the whole conversation", exc_info=True)

    async def _take_plan_usage(self, body: Any) -> None:
        """The bridge's usage route: validate the mod's report, hand it on.

        ``ValueError`` (a 400 to the mod) for a body that is not a bounded
        report; the host's own failure is logged by the bridge and never
        reaches the turn.
        """
        sink = self.plan_usage_sink
        if sink is None:
            return
        await sink(parse_plan_usage_report(body, now=time.time()))

    def _ensure_tmpdir(self) -> str:
        """The per-session scratch directory, created on first use."""
        tmpdir = getattr(self, "_tmpdir", None)
        if tmpdir is None or not os.path.isdir(tmpdir):
            tmpdir = tempfile.mkdtemp(prefix="fluid-delegated-")
            self._tmpdir = tmpdir
        return tmpdir

    def _prompt_argv(self) -> list[str]:
        """The system prompt flag pair: a file flag naming the prompt file.

        The appended prompt is tens of thousands of characters once project
        AGENTS.md files join it. On the command line that breaks on Windows:
        CreateProcess refuses a command line over 32,767 characters (WinError
        206, reported as a failed spawn), and an npm ``claude.cmd`` shim cuts
        every argument at its first newline. A file has neither limit. Only a
        CLI known to be older than ``_CLI_FLAGS_SINCE`` gets the text inline.
        A one-shot loop replaces Claude Code's prompt with an empty one.
        """
        if getattr(self, "one_shot", False):
            return ["--system-prompt", ""]
        if self.append_system_prompt:
            flag, text = "--append-system-prompt", self.append_system_prompt
        elif self.system:
            flag, text = "--system-prompt", self.system
        else:
            return []
        if _cli_older_than(getattr(self, "cli_version", None), _CLI_FLAGS_SINCE):
            return [flag, text]
        return [f"{flag}-file", self._write_prompt_file(text)]

    def _write_prompt_file(self, text: str) -> str:
        """Write ``text`` to the session's prompt file when it changed; its path.

        Written as UTF-8 with no newline translation, so the CLI reads exactly
        the bytes of ``text`` on every spawn and its cached prefix holds.
        """
        path = getattr(self, "_prompt_file", None)
        if path is None or not os.path.isdir(os.path.dirname(path)):
            path = os.path.join(self._ensure_tmpdir(), "system-prompt.txt")
        if getattr(self, "_prompt_file_text", None) != text or not os.path.exists(path):
            with open(path, "w", encoding="utf-8", newline="") as fh:
                fh.write(text)
            self._prompt_file_text = text
        self._prompt_file = path
        return path

    def _settings_arg(self) -> str:
        """The ``--settings`` value: the host's settings with the forced env.

        At startup the CLI copies each settings source's ``env`` block into
        its process env (user, project, local, then flag settings, then
        policy), so a settings file could set CLAUDE_CODE_THRIFTY_SONIC back
        to 1 over the spawn env. Flag settings come after user, project and
        local, so ``FORCED_CHILD_ENV`` rides here too. Serialized with sorted
        keys and no spaces, so every spawn sends the same bytes. Attribution
        is always owned by the host. A file path or non-object is rejected:
        passing it unchanged could silently restore provider attribution.
        """
        base = self._settings_object()
        if base is None:
            raise ValueError(
                "delegated settings must be a JSON object, not a file path; "
                "cannot enforce attribution otherwise"
            )
        return _settings_json(_with_forced_env(base))

    def _proc_usable(self) -> bool:
        """True while the CLI process can still take a turn.

        ``returncode`` alone is not enough: it is set only once the child
        watcher reaps the process, and a CLI that crashed a moment ago (or
        closed stdout and is still shutting down) reads as alive until then.
        A stdout already at EOF can never deliver another frame, so such a
        process is finished whatever its returncode says. Nor does a CLI
        whose conversation the store would not save take another turn
        (``_conversation_unsaved``).
        """
        proc = self._proc
        if (proc is None or proc.returncode is not None or self._stdout_desynced
                or self._conversation_unsaved is not None):
            return False
        return proc.stdout is None or not proc.stdout.at_eof()

    async def _ensure_process(self) -> asyncio.subprocess.Process:
        if self._proc_usable():
            assert self._proc is not None
            return self._proc
        await self._settle_unknown_conversation()
        if self._proc is not None and self._proc.returncode is None:
            # stdout closed but not reaped yet, or out of step with turns
            # (``_stdout_desynced``): finish it off before the respawn, so the
            # next turn does not write into a dead or still-busy pipe.
            await self._stop_process(grace=1.0)
        elif self._proc is not None:
            # The previous CLI exited on its own (a crash, or the CLI's own
            # exit). Its process group may still hold commands it started;
            # end them and remove its receipt before replacing either record.
            await self._stop_process(grace=1.0)
        await self._version_guard()
        self._check_project_bound()
        spawn_kwargs: dict[str, Any] = {}
        if os.name != "nt":
            # Own session, so _stop_process can kill the CLI's whole process
            # group without touching ours.
            spawn_kwargs["start_new_session"] = True
        self._spawn_resume = self.cli_session_id
        self._proc_results = 0
        self._proc_frames = 0
        self._cli_cost_total = None if self._spawn_resume else 0.0
        self._claude_mod_listed = None
        argv = self._build_argv()
        self._tool_output_guard_required = True
        self._tool_output_guard_ready = False
        self._tool_output_guard_nonce = secrets.token_urlsafe(24)
        self._tool_output_guard_receipt = os.path.join(
            self._ensure_tmpdir(), f"guard-ready-{self._tool_output_guard_nonce}",
        )
        guard = os.path.join(self._ensure_tmpdir(), "tool-output-guard")
        guard_staged = False
        # A one-shot loop runs no tool (_one_shot_argv), so it has no output
        # to guard and stages no guard plugin. The guard stays required: a
        # tool call that still reached PreToolUse would meet the
        # missing-guard policy.
        one_shot = getattr(self, "one_shot", False)
        if not one_shot:
            try:
                shutil.copytree(
                    TOOL_OUTPUT_GUARD_SOURCE, guard, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("tests", "types", "tsconfig.json", "__pycache__"),
                )
            except OSError:
                # No readiness receipt: the separate unavailable-guard policy
                # decides whether tools are denied or warned about, never silence.
                pass
            else:
                guard_staged = True
                argv += ["--plugin-dir", guard]
        # Staging the mod registers its recall tools before the bridge decides
        # which tools to expose. The first spawn has no MCP config until now.
        await self._start_bundled_server()
        if self._mcp_config_path and "--mcp-config" not in argv:
            argv += ["--mcp-config", self._mcp_config_path, "--strict-mcp-config"]
        # After the argv, which decides whether this spawn gets the mod.
        child_env = self._child_env()
        # Only this spawn's own bridge may announce the compaction route.
        child_env.pop(CLAUDE_MOD_COMPACT_URL_ENV, None)
        child_env.update(self._claude_mod_env())
        child_env.update(self._tool_output_guard_env())
        child_env.update(self._pipeline_report_env(child_env))
        # The window this spawn pins, checked against the CLI's own first
        # context-usage report (#754).
        self._window_pinned = _positive_int(child_env.get(AUTO_COMPACT_WINDOW_ENV))
        self._window_check_due = True
        from fluid.tools import agent_runner

        argv, cwd, child_env = agent_runner.wrap(argv, self.cwd, child_env)
        self._proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=child_env,
            limit=CLI_LINE_LIMIT,
            **spawn_kwargs,
        )
        self._start_stderr_tail(self._proc)
        # Windows has no process group to end once the CLI is gone, and
        # ``taskkill /T`` cannot reach an orphaned grandchild. A kill-on-close
        # job holds the whole tree; _stop_process closes it (#436). A previous
        # CLI that exited on its own is replaced here, so its job ends now.
        close_job(self._proc_job)
        self._proc_job = assign_kill_on_close_job(self._proc.pid)
        self._stdout_backlog.clear()
        self.cli_hooks_registered = False
        # A new CLI: no wake of the old one to wait for, and the model and
        # mode it runs are the recorded ones (they are its argv).
        self._wake_in_flight = False
        self._unconfirmed_settings.clear()
        self._steer_scan_armed = True
        self._surface_cli_session_id = None
        self._surface_cli_version = None
        self._conversation_unsaved = None
        # Once per CLI process: the installed CLI is unpinned, and its version
        # is what ties a production report to the CLI behaviour behind it. The
        # forced env says whether the bash-first steer override was in force.
        logger.info(
            "claude CLI started: version=%s leg=delegated session=%s model=%s "
            "permission_mode=%s resume=%s pid=%s forced_env=%s settings_env=%s "
            "claude_mod=%s",
            self.cli_version or "unknown",
            self._session.session_id if self._session else None,
            self.model, self.permission_mode, bool(self._spawn_resume), self._proc.pid,
            ",".join(f"{k}={v}" for k, v in sorted(FORCED_CHILD_ENV.items())),
            "forced" if self._host_settings() is not None else "not-json",
            self._claude_mod_state,
        )
        if self._cli_hook_events():
            async with self._stdout_lock:
                outcome = await self._initialize_cli_hooks()
            if self._stdout_desynced:
                # A startup frame overran the line limit: nothing this CLI
                # prints can be matched to the turn, so it never gets one.
                await self._stop_process()
                raise RuntimeError(
                    f"the Claude CLI wrote a startup frame over the {CLI_LINE_LIMIT}-byte "
                    "limit; the turn was not started"
                )
            if outcome in ("refused", "timeout"):
                # Preserve the existing contract: losing hook registration
                # costs the hooks, not a plain chat. Only an existing deny
                # policy requires registration and fails closed here.
                if self._needs_policy_hook():
                    await self._stop_process()
                    raise RuntimeError(
                        f"the claude CLI did not register its hooks ({outcome}), so "
                        "the tool deny policy could not be enforced; the turn "
                        "was not started"
                    )
                if one_shot:
                    pass  # no tool runs, so no hook or guard has work to do
                elif not guard_staged:
                    await self._report_missing_output_guard(blocked=False)
                else:
                    # SDK callbacks and the plugin's function hooks are
                    # independent. Losing one does not diagnose the other
                    # or consume a later, genuine guard-availability warning.
                    logger.warning(
                        "claude CLI hook registration is unavailable (%s); "
                        "the session runs without hooks", outcome,
                    )
        return self._proc

    def _needs_policy_hook(self) -> bool:
        """True when a deny policy rides the CLI's PreToolUse hook."""
        return self.tool_policy is not None or self._has_deny_rules()

    # ─── bash-first steer check ──────────────────────────────────────────

    def _start_steer_scan(self, sid: str) -> None:
        """Start the steer check for this CLI process, once, after its first
        terminal event. Stays armed while no CLI session id is known yet
        (a turn stopped before it reached a fresh CLI)."""
        if not getattr(self, "_steer_scan_armed", False):
            return
        cli_session_id = self._surface_cli_session_id or self.cli_session_id
        if not cli_session_id:
            return
        self._steer_scan_armed = False
        try:
            task = asyncio.get_running_loop().create_task(self._scan_for_bash_first_steer(
                sid, cli_session_id,
                resumed=bool(self._spawn_resume),
                cli_version=self._surface_cli_version or self.cli_version,
            ))
        except RuntimeError:  # no running loop: nothing to check from
            return
        self._steer_scans.add(task)
        task.add_done_callback(self._steer_scans.discard)

    async def _scan_for_bash_first_steer(
        self, sid: str, cli_session_id: str, *, resumed: bool, cli_version: str | None,
    ) -> None:
        """Report a bash-first steer the CLI attached despite the override.

        The CLI records each steer it adds to a turn in its transcript, so
        this is the one place that shows whether ``CLAUDE_CODE_THRIFTY_SONIC``
        still works: a CLI that renamed it, or a settings layer that beat
        both overrides, shows up here. A transcript recorded before the
        override existed also keeps its steer after ``--resume`` until the
        CLI compacts, because bypass mode writes no ``auto_mode_exit``. On a
        hit: one WARNING and a ``DelegatedDiagnostic``. Never raises.
        """
        try:
            config_dir = self._child_env().get("CLAUDE_CONFIG_DIR") or os.path.join(
                os.path.expanduser("~"), ".claude",
            )
            steer = await asyncio.to_thread(_find_bash_first_steer, config_dir, cli_session_id)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — a diagnostic never fails a session
            logger.debug("bash-first steer check failed for %s", cli_session_id, exc_info=True)
            return
        if steer is None:
            logger.debug(
                "no bash-first steer (or no transcript) for claude CLI session %s",
                cli_session_id,
            )
            return
        variant = str(steer.get("bashFirstSteer") or "unknown")
        # The transcript keeps the CLI's own record of an attachment even when
        # the mod left it out of the request, so a hit says which happened.
        mod_loaded = getattr(self, "_claude_mod_listed", None) is True
        message = (
            f"claude CLI {cli_version or 'unknown'} attached its bash-first steer "
            f"({variant}) to session {cli_session_id} although "
            "CLAUDE_CODE_THRIFTY_SONIC=0 was set"
            + (
                "; the process was resumed, so the steer may predate the override "
                "and stays until the CLI compacts"
                if resumed else
                "; the CLI may have renamed the override or a settings layer beat it"
            )
            + (
                "; AI Shuffle's Claude Code mod was loaded and leaves the steer out "
                "of what the model reads"
                if mod_loaded else ""
            )
        )
        logger.warning(message)
        try:
            await self._emit(DelegatedDiagnostic(
                session_id=sid, kind="bash_first_steer", message=message,
                data={
                    "cli_version": cli_version, "variant": variant,
                    "resumed": resumed, "cli_session_id": cli_session_id,
                    "claude_mod_loaded": mod_loaded,
                },
            ))
        except Exception:  # noqa: BLE001 — the log line already reported it
            logger.debug("could not publish the bash-first steer diagnostic", exc_info=True)

    # ─── turn lifecycle ──────────────────────────────────────────────────

    async def _run_turn(self, op: UserTurn) -> None:
        meta = await self._ensure_session()
        sid = meta.session_id
        turn_id = new_id("turn")
        self._background_turn_terminal = False
        self._active_turn_id = turn_id
        self._stop_continuations = 0
        self._turn_frame_sent = False
        self._turn_prompt_saved = False
        self._turn_engine_stop_note = False
        # Everything from here to the result sits under one guard: a failure
        # anywhere in it must still end the turn with a terminal event, or
        # ``events()`` waits forever for one.
        try:
            # The CLI comes up before the user node is written: a wake whose
            # spawn fails must stay undelivered so the lifecycle retries it.
            async def spawned() -> bool:
                try:
                    await self._ensure_process()
                except Exception as exc:
                    await self._emit_terminal_with_park(ErrorEvent(
                        session_id=sid, turn_id=turn_id, message=_spawn_failure_message(exc)
                    ))
                    return False
                return True

            reused = self._proc_usable()
            if not await spawned():
                return
            if reused:
                async with self._stdout_lock:
                    await self._discard_stale_stdout()
                # Lines buffered ahead of EOF made a dead CLI look usable, and
                # the drain has just read them; or a wake is still writing past
                # the drain's bound. Resume on a fresh CLI, as for a dead pipe
                # found mid-turn, rather than write into this one.
                if not self._proc_usable() and not await spawned():
                    return
                if self._unconfirmed_settings and not self._interrupted.is_set():
                    # The drain re-sent the recorded model / mode and the CLI
                    # did not acknowledge it: its setting is still unknown. A
                    # fresh CLI takes both from its argv.
                    logger.warning(
                        "claude CLI did not confirm %s; restarting it on the "
                        "recorded values", ", ".join(sorted(self._unconfirmed_settings)),
                    )
                    await self._stop_process()
                    if not await spawned():
                        return
            # What was typed or scheduled, not what the host rendered around
            # it: a retried wake carries a fresh clock note each time.
            submitted = op.submitted_prompt if op.submitted_prompt is not None else op.content
            op, question_ids = await self._question_turn_content(op)
            # The question answers it carries are delivered once (marked so
            # below), so they belong to the key: a later turn without them,
            # or a question wake carrying other ones, is not a retry.
            self._turn_prompt_key = _prompt_key(submitted, question_ids)
            if not self._resume_recovery_loaded:
                self._resume_recovery_loaded = True
                stored = getattr(meta, "cli_resume_recovery", None)
                self._resume_recovery = dict(stored) if isinstance(stored, dict) else None
            self.ctx.extra["time_turn_source"] = op.source
            content = [Text(op.content)] if isinstance(op.content, str) else list(op.content)
            from fluid.tools.time_context import delegated_wake_time

            message = Message(role="user", content=content, context_pin=op.context_pin)
            context_pin = op.context_pin if message.pinned_text() else None
            before = len(message.text())
            content = await asyncio.to_thread(
                delegated_wake_time, content, self.ctx.extra, op.source, host_time_note=op.host_time_note,
                before_context=context_pin[0] if context_pin else None,
            )
            if context_pin:
                added = len(Message(role="user", content=content).text()) - before
                context_pin = (context_pin[0] + added, context_pin[1] + added)
            content, context_pin = self._with_engine_stop_note(content, context_pin)
            content, context_pin = await self._fresh_turn_content(content, context_pin)
            user_node = SessionNode(
                node_id=new_id("node"),
                parent_id=op.parent_node_id or meta.head_node_id,
                message=Message(role="user", content=content, context_pin=context_pin),
                **({"ts": op.accepted_at} if op.accepted_at is not None else {}),
            )
            await self.store.append(sid, user_node)
            self._turn_prompt_saved = True
            await self._mark_questions_delivered(question_ids)
            await self._mark_background_woken(op, sid, user_node.node_id, turn_id)
            # TurnStarted is emitted here (not from the init frame): a
            # persistent CLI process emits `init` only once, so per-turn
            # parity with NativeLoop requires the loop to own this event.
            await self._emit(TurnStarted(
                session_id=sid, node_id=user_node.node_id, turn_id=turn_id,
                model=self.model, provider=self.provider, source=op.source, automatic=op.automatic,
            ))
            self._journal_turn_start(content)
            self._turn_compact_requested = _is_compact_command(content)
            self._turn_emergency_compaction = (
                self._turn_compact_requested and bool(getattr(op, "emergency_compaction", False))
            )
            self._turn_compactions = 0
            self._turn_compact_error = None
            self._compact_noop = False
            await self._drive_turn(sid, turn_id, user_node, content, op)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            message, transient = _engine_failure_message(exc, prompt_saved=self._turn_prompt_saved)
            if self._turn_frame_sent:
                # A turn the user stopped stays theirs: the CLI is still
                # stopped, but no "not the user" note follows it.
                await self._end_cut_off_cli_turn(
                    sid, "storage" if transient else "internal",
                    mark=not self._interrupted.is_set(),
                )
            await self._emit_terminal_with_park(
                ErrorEvent(session_id=sid, turn_id=turn_id, message=message)
            )
        finally:
            self._reject_note()  # a turn that ended before its frame was written
            self._peer_admission_open = False
            self._drop_pending_peers()
            self._turn_peer_ids.clear()
            self._steered_message = None
            self._steer_skips.clear()
            self._started_calls.clear()
            self._running_calls.clear()
            self._held_back = False
            self._batch_owed.clear()
            self._clear_main_compaction()
            self._active_turn_id = None
            self._pending_usage_snapshots.clear()
            self._snapshot_call_index.clear()
            # The resume handle was kept as the CLI reported it
            # (_keep_cli_conversation). An abandoned turn's held deltas are
            # discarded, as a crash loses them: their numbers may be its
            # replacement's.
            if not self._abandoned:
                await self._flush_events(sid)

    async def _fresh_turn_content(
        self, content: list[Any], context_pin: tuple[int, int] | None,
    ) -> tuple[list[Any], tuple[int, int] | None]:
        """A fresh CLI does not see the host's stored transcript. Restore
        missing context at the tail, never by changing its cached system prompt.
        A valid --resume (or a later turn) needs no put-back unless a drained
        compaction lost context after the host planned this turn's note.

        A slash command stays verbatim (the CLI reads it from the last text
        block), so what is owed waits for the next turn the model reads. What this
        adds is only staged: :meth:`_acknowledge_note` when the frame is written.
        """
        staged = self._staged_note
        if staged is not None:
            if staged.turn is not None:  # a retry: compose it afresh for this CLI
                content, context_pin = staged.turn
            self._reject_note()
        fresh = self._spawn_resume is None and not self._proc_results
        due = fresh or self._context_restore_pending
        if _is_slash_command(content):
            self._context_restore_pending = due
            return content, context_pin
        note = None
        if due and self.fresh_context is not None:
            note = await self.fresh_context(content, context_pin)
        rest = await self._finish_restoration(
            "\n".join(part for part in (
                Message(role="user", content=content, context_pin=context_pin).pinned_text(), note,
            ) if part),
        )
        if due and self.fresh_context is not None or rest:
            self._context_restore_pending = False
            if self._staged_note is None:
                self._staged_note = _StagedNote(None, "")
        if self._staged_note is not None:
            self._staged_note.turn = (content, context_pin)
        if note:  # the fresh note replaces what the host pinned, as it always has
            context_pin = None
        note = SEPARATOR.join(part for part in (note, rest) if part)
        if not note:
            return content, context_pin
        restored = [*content, Text(note)]
        message = Message(role="user", content=restored).pin_context(note)
        return restored, _pin_with_host_note(message, context_pin)

    async def _drive_turn(
        self, sid: str, turn_id: str, user_node: SessionNode, content: list[Any],
        op: UserTurn | None = None,
    ) -> StreamJsonMapper | None:
        """Write the user frame and read to the result, emitting the terminal
        event; the mapper that saw the result, or None when the retry's CLI
        could not be spawned.

        One retry: when the process was spawned with ``--resume`` and the CLI
        says it has no such conversation (:meth:`_resume_handle_rejected`),
        the handle is dropped (and cleared in the store), the process
        restarted without it, and the same user frame replayed into a fresh
        CLI conversation. Or when the resumed CLI has exited without a frame
        ``_SILENT_RESUME_EXITS`` times in a row and the host found the
        handle's transcript gone and re-seeded it
        (:meth:`_recover_silent_resume`): the frame is replayed on the new one.
        """
        mapper: StreamJsonMapper | None = None
        for attempt in (1, 2):
            # A re-seeded handle still owes an earlier prompt: write it back
            # first (that stops this turn's process, so it spawns again).
            restored_handle = attempt == 1 and await self._restore_owed_replay(sid, user_node)
            if attempt == 2 or restored_handle:
                # The retry runs on a fresh process (the rejected handle's
                # was stopped), so there is no stale stdout to drain.
                try:
                    await self._ensure_process()
                except Exception as exc:
                    await self._emit_terminal_with_park(ErrorEvent(
                        session_id=sid, turn_id=turn_id, message=_spawn_failure_message(exc)
                    ))
                    return mapper
            if attempt == 2:
                restored, context_pin = await self._fresh_turn_content(
                    content, user_node.message.context_pin,
                )
                if restored is not content:
                    # The rejected frame never reached a model. Keep the old
                    # stored node immutable; record the replacement actually
                    # sent to the new CLI, under the same turn id.
                    content = restored
                    user_node = SessionNode(
                        node_id=new_id("node"), parent_id=user_node.node_id,
                        message=Message(role="user", content=content, context_pin=context_pin),
                    )
                    await self.store.append(sid, user_node)
                    await self._emit(TurnStarted(
                        session_id=sid, node_id=user_node.node_id, turn_id=turn_id,
                        model=self.model, provider=self.provider,
                        source=op.source if op else None, automatic=bool(op and op.automatic),
                    ))
            if self._interrupted.is_set():
                # Stopped while the CLI was still starting (or being drained):
                # never hand it the turn, or it would run the whole thing,
                # tools included, before the stop could reach it. The native
                # loop honours an interrupt that lands before its first call
                # the same way.
                await self._emit_terminal_with_park(Interrupted(
                    session_id=sid, node_id=user_node.node_id, turn_id=turn_id,
                ))
                return mapper
            mapper = StreamJsonMapper(
                session_id=sid, turn_id=turn_id, model=self.model,
                provider=self.provider, user_node_id=user_node.node_id,
                cost_baseline=self._cli_cost_total,
                fast_requested=self._fast_setting(),
            )
            failure: str | None
            # The CLI went away without a result frame (exited or crashed).
            crashed = False
            self._live_mapper = mapper
            try:
                try:
                    mapper.fast_sent_at = self._stdin_mark()
                    await self._write_frame({"type": "user", "message": {
                        "role": "user", "content": _content_to_cli(content),
                    }})
                except (OSError, RuntimeError) as exc:
                    # The CLI closed stdin before reading a turn (an older CLI
                    # refusing its resume handle exits this way, saying so on
                    # stderr).
                    failure = f"claude stdin closed before the turn was sent: {exc!r}"
                    crashed = True
                else:
                    self._turn_frame_sent = True
                    await self._acknowledge_note()
                    await self._acknowledge_engine_stop_note(sid)
                    self._peer_admission_open = not self._interrupted.is_set()
                    self._stdin_lane_closed = False  # a retried attempt reopens it
                    try:
                        async with self._stdout_lock:
                            failure = await self._read_until_result(sid, turn_id, mapper, user_node)
                    except Exception:
                        # A loop failure (a store write cut off) after the CLI
                        # answered this prompt: it has the prompt, so an owed
                        # replay is paid. Left owed, the next turn would write
                        # the host's history back over the CLI's transcript,
                        # dropping what this turn ran but could not save.
                        if mapper.answered:
                            with contextlib.suppress(Exception):
                                await self._settle_owed_replay(sid)
                        raise
                    crashed = failure == _STREAM_CLOSED
            finally:
                self._live_mapper = None
            if failure is None or mapper.produced_nodes:
                # The CLI took this prompt into its transcript: if it is the
                # owed one, nothing is owed any more.
                await self._settle_owed_replay(sid)
            if failure is None:
                return mapper
            self._peer_admission_open = False
            self._drop_pending_peers()
            if attempt == 1 and await self._resume_handle_rejected(mapper, failure, crashed=crashed):
                logger.warning(
                    "claude did not accept --resume %s (%s); starting a fresh "
                    "CLI conversation", self._spawn_resume, failure,
                )
                await self._drop_resume_handle(sid)
                continue
            if attempt == 1 and self._silent_resume_exit(mapper, failure, crashed=crashed):
                recovered = await self._recover_silent_resume(sid, user_node)
                if recovered:
                    continue
                if recovered is not None:
                    failure = RESUME_UNRECOVERABLE_MESSAGE.format(count=self._silent_resume_exits)
                    crashed = False  # the same handle would fail again
            if self._stdout_desynced:
                # The CLI is still running the turn it could not report. End
                # it now, not when the next turn comes: its tools must not run
                # on with nobody reading. The next turn resumes the handle.
                await self._stop_process(grace=1.0)
            await self._emit_terminal_with_park(ErrorEvent(
                session_id=sid, turn_id=turn_id, message=failure,
                # A CLI that died mid-turn kept its conversation: the next
                # turn resumes it on a fresh process.
                retriable=crashed,
                # A failed result still billed the turn; say what it cost.
                usage=dict(mapper.failed_usage),
                cost_usd=mapper.failed_cost_usd,
                num_model_calls=mapper.model_calls or None,
                # The HTTP status the CLI's result carried (429 for a
                # subscription usage limit, 401 for a lapsed login), so a
                # host handles it like the same status from any provider.
                status=mapper.failed_status,
                provider_message=mapper.failed_provider_message,
                # A 429 the CLI's own rate-limit verdict or words call a
                # spent allowance (session, five-hour, weekly), not a blip.
                usage_limit=self._is_usage_limit_failure(mapper, failure),
                # The CLI stopped at the context limit: the host compacts and
                # continues the work instead of leaving it cut off.
                outcome=mapper.failed_outcome,
            ))
            return mapper
        return mapper

    async def _hook_stop(self, reason: str) -> None:
        """A bridge-served tool's hook ended the turn: ask the CLI to stop
        after this result, and remember why for the terminal event."""
        self._hook_stop_reason = reason
        try:
            await self._send_control({"subtype": "interrupt"})
        except Exception:  # noqa: BLE001 — the result frame still ends the turn
            logger.debug("interrupt after hook stop failed", exc_info=True)

    @staticmethod
    def _is_usage_limit_failure(mapper: StreamJsonMapper, failure: str | None) -> bool:
        """Whether a failed turn's 429 is a spent usage allowance: the CLI
        rejected a rate-limit window this turn, or its result is one of the
        CLI's own plan-limit lines ("You've hit your session limit · resets
        …"). A provider's generic "usage limit on requests per minute" is a
        rate limit."""
        if mapper.failed_status != 429:
            return False
        return (
            mapper.limit_rejected
            or is_cli_usage_limit_text(failure)
            or is_cli_usage_limit_text(mapper.failed_provider_message)
        )

    async def _resume_handle_rejected(
        self, mapper: StreamJsonMapper, failure: str | None = None, *, crashed: bool = False,
    ) -> bool:
        """The CLI refused the saved ``--resume`` handle on a resumed process.

        Only the CLI's own "No conversation found" diagnostic counts, because
        dropping the handle throws the CLI's conversation away. Current CLIs
        put it in a failed result frame; older ones print it on stderr and
        exit, so a ``crashed`` turn waits (bounded) for the exiting CLI's last
        stderr bytes before looking there. A CLI that crashed or exited
        without saying so, before or after its init frame, keeps the handle:
        the turn fails, and the next one resumes the conversation on a fresh
        CLI. So does a provider error (a 503, a dropped connection).

        Never a usage limit: the CLI refuses a resumed turn at the session or
        weekly limit before any frame too, and replaying it into a fresh
        conversation would ask again (and throw the conversation away). The
        turn stops on the limit instead.
        """
        if mapper.failed_status == 429 or is_usage_limit_text(failure):
            return False
        if (self._spawn_resume is None or self._proc_results or mapper.produced_nodes
                or self._stdout_desynced):
            return False
        if _NO_CONVERSATION in (failure or ""):
            return True
        if crashed:
            await self._settle_stderr()
        return _NO_CONVERSATION in self._stderr_text()

    def _silent_resume_exit(
        self, mapper: StreamJsonMapper, failure: str | None, *, crashed: bool,
    ) -> bool:
        """Count a resumed CLI that exited before writing any frame without
        refusing its handle; True once ``_SILENT_RESUME_EXITS`` came in a row.

        Exit counts alone never drop the handle or replay the turn: they only
        make :meth:`_recover_silent_resume` ask the host about the transcript.
        A usage limit is not one (the CLI refuses a turn at the limit before
        any frame too).
        """
        if (not crashed or self._spawn_resume is None or self._proc_frames
                or mapper.produced_nodes or self._stdout_desynced):
            return False
        if (mapper.failed_status == 429 or is_usage_limit_text(failure)
                or is_usage_limit_text(self._stderr_text())):
            return False
        self._silent_resume_exits += 1
        return self._silent_resume_exits >= _SILENT_RESUME_EXITS

    async def _recover_silent_resume(self, sid: str, user_node: SessionNode) -> bool | None:
        """Ask the host about the handle the CLI keeps exiting on.

        True: its transcript was gone and the host re-seeded it; this loop now
        resumes the new handle (the store already holds it), on a fresh
        process. False: the transcript is there, or the handle is itself a
        re-seed (``_resume_recovery``, kept in the store, so a new adapter
        knows too), so the same handle cannot work; the turn ends with
        ``RESUME_UNRECOVERABLE_MESSAGE``. None: no answer (no host callback,
        or the check failed); the turn fails as an ordinary crash.

        The re-seed writes the history before ``user_node``, since the replay
        sends that turn again. Until the CLI records it, the new handle owes
        that prompt (:meth:`_restore_owed_replay`).
        """
        handle = self._spawn_resume
        if handle is None:
            return None
        if self._reseeded_handle(handle):
            return False
        if self.recover_resume is None:
            return None
        owed = {"pending": user_node.node_id, "prompt": self._turn_prompt_key}
        try:
            outcome = await self.recover_resume(handle, user_node.node_id, recovery=owed)
        except Exception:  # noqa: BLE001 — the turn still fails, retriable
            logger.warning("checking claude's resume handle %s failed", handle, exc_info=True)
            return None
        if outcome.status == "present":
            logger.warning(
                "claude keeps exiting on --resume %s although its transcript is "
                "there", handle,
            )
            return False
        if outcome.status != "reseeded" or not outcome.cli_session_id:
            return None
        logger.warning(
            "claude kept exiting on --resume %s and its transcript was gone; "
            "resuming re-seeded %s", handle, outcome.cli_session_id,
        )
        self._silent_resume_exits = 0
        self.cli_session_id = outcome.cli_session_id
        await self._save_resume_recovery(sid, {**owed, "handle": outcome.cli_session_id})
        await self._stop_process(grace=1.0)
        return True

    def _reseeded_handle(self, handle: str | None) -> bool:
        recovery = self._resume_recovery
        return (bool(handle) and recovery is not None and recovery.get("handle") == handle
                # A marker kept only for a cut-off turn (_end_cut_off_cli_turn)
                # says nothing about how the handle was made.
                and recovery.get("reseed") is not False)

    async def _end_cut_off_cli_turn(self, sid: str, kind: str, *, mark: bool = True) -> None:
        """A loop failure ended a turn the CLI is still running. Stop it now,
        as for a desynced stream: its tools must not run on with nobody
        reading. Then, unless ``mark`` is false (the user had stopped the
        turn), mark the handle, so the next prompt (on this loop or a
        recreated one) says the user did not stop that turn.

        The marker lives with the handle (``SessionMeta.cli_resume_recovery``),
        because the transcript that holds the CLI's cancel marker is the
        handle's: a new handle (a re-seed, a fresh conversation) replaces it
        and owes no note.
        """
        try:
            await self._stop_process(grace=1.0)
        except Exception:  # noqa: BLE001 — the turn must still end
            logger.warning("could not stop the claude CLI after a failed turn", exc_info=True)
        handle = self.cli_session_id
        if not handle or not mark:
            return
        recovery = self._resume_recovery
        if recovery is not None and recovery.get("handle") == handle:
            marked = {**recovery, ENGINE_STOP_KEY: kind}
        else:
            marked = {"handle": handle, "reseed": False, ENGINE_STOP_KEY: kind}
        await self._save_resume_recovery(sid, marked)

    def _with_engine_stop_note(
        self, content: list[Any], context_pin: tuple[int, int] | None,
    ) -> tuple[list[Any], tuple[int, int] | None]:
        """Add the cut-off turn's note (:func:`_engine_stop_note`) to this
        prompt when the handle it resumes carries the marker. A slash command
        stays verbatim; the note waits for the next prompt the model reads."""
        recovery = self._resume_recovery
        handle = self.cli_session_id
        kind = recovery.get(ENGINE_STOP_KEY) if recovery is not None else None
        if not kind or not handle or recovery.get("handle") != handle:
            return content, context_pin
        if _is_slash_command(content):
            return content, context_pin
        self._turn_engine_stop_note = True
        return _insert_note(content, _engine_stop_note(str(kind)), context_pin)

    async def _acknowledge_engine_stop_note(self, sid: str) -> None:
        """The note reached the CLI: it is said once."""
        if not self._turn_engine_stop_note:
            return
        self._turn_engine_stop_note = False
        recovery = self._resume_recovery
        if recovery is None or ENGINE_STOP_KEY not in recovery:
            return
        if recovery.get("reseed") is False:
            await self._save_resume_recovery(sid, None)
        else:
            await self._save_resume_recovery(
                sid, {k: v for k, v in recovery.items() if k != ENGINE_STOP_KEY},
            )

    async def _restore_owed_replay(self, sid: str, user_node: SessionNode) -> bool:
        """Before a turn on a re-seeded handle whose replay the CLI never
        recorded (it exited first): write that prompt back into the CLI's
        conversation. True when the handle changed (the process was stopped).

        A retry of the owed prompt (same text) needs nothing: sending it now
        restores it, and writing it back too would hand it over twice. Any
        other turn re-seeds the history before ``user_node`` once more: that
        is the path through the owed prompt, written once whether or not the
        CLI took part of it in before it exited. A failed re-seed leaves it
        owed and runs the turn on the current handle.
        """
        recovery = self._resume_recovery
        handle = self.cli_session_id
        if (recovery is None or not recovery.get("pending") or not self._reseeded_handle(handle)
                or self.recover_resume is None):
            return False
        if self._turn_prompt_key is not None and recovery.get("prompt") == self._turn_prompt_key:
            return False
        owed = {"pending": user_node.node_id, "prompt": self._turn_prompt_key}
        try:
            outcome = await self.recover_resume(
                handle, user_node.node_id, recovery=owed, restore=True,
            )
        except Exception:  # noqa: BLE001 — the turn runs on the handle it has
            logger.warning("restoring claude's owed prompt on %s failed", handle, exc_info=True)
            return False
        if outcome.status != "reseeded" or not outcome.cli_session_id:
            logger.warning(
                "could not restore the prompt claude's --resume %s never recorded (%s)",
                handle, outcome.status,
            )
            return False
        logger.warning(
            "claude never recorded the prompt replayed on --resume %s; resuming "
            "re-seeded %s, which holds it", handle, outcome.cli_session_id,
        )
        self.cli_session_id = outcome.cli_session_id
        await self._save_resume_recovery(sid, {**owed, "handle": outcome.cli_session_id})
        await self._stop_process(grace=1.0)
        return True

    async def _settle_owed_replay(self, sid: str) -> None:
        """The CLI recorded this turn's prompt. When that prompt is the owed
        one (a retry of it, or this turn's own replay after a re-seed or a
        restore, which owe this turn), the handle owes nothing. The handle
        stays marked as a re-seed (no second recovery re-seed).

        Any other prompt settles nothing: a turn that ran on the handle after
        a failed restore leaves the owed prompt still missing.
        """
        recovery = self._resume_recovery
        if recovery is None or not recovery.get("pending"):
            return
        if not self._reseeded_handle(self._spawn_resume):
            return
        key = self._turn_prompt_key
        if key is None or recovery.get("prompt") != key:
            return
        await self._save_resume_recovery(sid, {**recovery, "pending": None, "prompt": None})

    async def _save_resume_recovery(self, sid: str, recovery: dict[str, Any] | None) -> None:
        """Keep ``recovery`` here and in the session's stored meta (a store
        without ``set_cli_resume_recovery`` keeps it for this loop only)."""
        self._resume_recovery = recovery
        setter = getattr(self.store, "set_cli_resume_recovery", None)
        if setter is None:
            return
        try:
            await setter(sid, recovery)
        except Exception:  # noqa: BLE001 — this loop still holds it
            logger.warning("could not store claude's resume recovery for %s", sid, exc_info=True)

    def _start_stderr_tail(self, proc: asyncio.subprocess.Process) -> None:
        """Read the CLI's stderr for its whole life, keeping the newest
        ``_STDERR_TAIL_BYTES``. Read continuously, so a chatty CLI never
        blocks on a full pipe; kept only for :meth:`_resume_handle_rejected`."""
        tail = self._stderr_tail = bytearray()
        self._stderr_task = None
        stream = getattr(proc, "stderr", None)
        if stream is None:
            return

        async def drain() -> None:
            try:
                while chunk := await stream.read(4096):
                    tail.extend(chunk)
                    if len(tail) > _STDERR_TAIL_BYTES:
                        del tail[:len(tail) - _STDERR_TAIL_BYTES]
            except (OSError, ValueError):
                pass  # the pipe broke: the process is going away

        self._stderr_task = asyncio.get_running_loop().create_task(drain())

    async def _settle_stderr(self) -> None:
        """Give an exiting CLI's stderr reader up to ``_STDERR_SETTLE_S`` to
        take the last bytes it printed (its pipe closes as the CLI exits)."""
        task = self._stderr_task
        if task is None or task.done():
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), _STDERR_SETTLE_S)
        except TimeoutError:
            pass  # held open (a child kept it): judge by what has arrived

    def _stderr_text(self) -> str:
        return bytes(self._stderr_tail or b"").decode(errors="replace")

    def _stop_stderr_tail(self) -> None:
        task, self._stderr_task = self._stderr_task, None
        if task is not None:
            task.cancel()  # a no-op once the ended CLI's pipe closed

    async def _drop_resume_handle(self, sid: str) -> None:
        self.cli_session_id = None
        self._conversation_unknown = None  # dropped whichever the store held
        self._spawn_resume = None
        # The retry runs on a fresh process, whose cost total starts at zero.
        self._cli_cost_total = 0.0
        # A failed write is logged by the recorder; this loop drops the handle
        # either way, and a restart that resumes it is refused again.
        await self._recorder.save_handle(sid, None)
        await self._stop_process(grace=1.0)

    # ─── continual journal ───────────────────────────────────────────────

    def _journal_turn_start(self, content: list[Any]) -> None:
        if self._journal is None:
            return
        try:
            self._journal.begin_turn()
            text = " ".join(
                getattr(block, "text", "") for block in content
                if isinstance(block, Text)
            ).strip()
            self._journal.record_event("user", text, self.model)
        except Exception:  # noqa: BLE001 — learning never breaks a turn
            logger.debug("journal turn start failed", exc_info=True)

    def _journal_event(self, event: Event, mapper: StreamJsonMapper) -> None:
        """Feed the journal from the mapped stream: one entry per tool
        result (with the input the CLI reported for that call)."""
        if self._journal is None or not isinstance(event, ToolResult):
            return
        if event.tool_use_id in self._steer_skips:
            return  # it never ran: nothing to learn from, and no use of a skill
        try:
            self._journal.record_tool(
                event.name, mapper.tool_inputs.get(event.tool_use_id, {}),
                event.output, event.is_error,
            )
        except Exception:  # noqa: BLE001
            logger.debug("journal tool record failed", exc_info=True)

    def _journal_turn_end(self, message: Message | None) -> None:
        if self._journal is None or message is None:
            return
        try:
            self._journal.record_event("assistant", message.text())
        except Exception:  # noqa: BLE001
            logger.debug("journal turn end failed", exc_info=True)

    def _note_skill_read(self, event: Event, mapper: StreamJsonMapper) -> None:
        """Count a successful Read of a listed skill's SKILL.md as a load.

        This leg lists skills by path and the model Reads the file, where the
        native leg calls the Skill tool; both now reach ``.usage.json``.
        Discovery and the sidecar write run in a thread, off the turn.
        """
        if not isinstance(event, ToolResult) or event.is_error:
            return
        if event.tool_use_id in self._steer_skips or event.name.rsplit("__", 1)[-1] != "Read":
            return
        path = mapper.tool_inputs.get(event.tool_use_id, {}).get("file_path")
        if not isinstance(path, str) or os.path.basename(path).lower() != "skill.md":
            return
        from fluid.tools.builtins.skill import note_skill_file_read

        task = asyncio.get_running_loop().create_task(asyncio.to_thread(
            note_skill_file_read, path, self.cwd, self.setting_sources,
        ))
        self._skill_read_tasks.add(task)
        task.add_done_callback(self._skill_read_tasks.discard)

    # ─── mid-turn steering ───────────────────────────────────────────────

    async def _deliver_steer(self, op: Steer) -> None:
        """Hand mid-turn user text to the running CLI without interrupting it.

        The user's own words take the tool-boundary lane whenever this CLI
        process registered the PostToolUse hooks (``_peer_boundary_available``):
        held like a peer message and carried by the next main-thread
        PostToolUse/PostToolUseFailure answer as ``additionalContext``, inside
        fluid's steering marker, then receipted once that answer is written
        (``_answer_hook_request``). That is NativeLoop's fold-into-the-next-
        tool-result, and it cannot stop the running tool: the CLI blocks on
        the hook answer, so the text joins the turn after the tool finished.

        A stdin ``user`` frame is NOT safe for the user's text any more
        (#1786). In claude CLI 2.1.291 a human prompt arriving mid-turn is a
        follow-up the CLI may act on at once: it can preempt the running
        turn, which rejects the in-flight tool with "The user doesn't want to
        proceed with this tool use" and opens the next turn with "[Request
        interrupted by user for tool use]". A steer the turn ends without
        delivering (no further tool call, a Stop) is dropped with no receipt;
        the host's queued row runs as the turn it always was.

        The stdin frame below stays as the fallback when no hook lane exists,
        and for harness notices (``origin != "user"``), which must keep
        reaching a turn that has no further tool call. Writing a second
        ``{"type": "user", "message": {"role": "user", "content": [...]}}`` frame
        to its stdin mid-turn is the supported way in (validated against claude
        CLI 2.1.239: no crash, nothing on stderr; the CLI injects the text at the
        next boundary — observed right after a tool result, before the final
        assistant text — and still emits a single ``result`` with ``num_turns``
        incremented). One frame per Steer, written in submission order; there is
        no batching and no per-frame acknowledgement to wait for, since the loop
        does not run with ``--replay-user-messages``.

        For the user's own words (the no-hook fallback), written-to-stdin *is*
        delivery: from that byte on the CLI owns the message, so
        ``SteerDelivered`` is receipted as soon as the write drains. The event
        is published straight from ``submit`` rather than from the turn's frame
        reader; that is safe because ``_emit`` does not suspend between
        assigning a seq and queueing on the store's event lock, and the lock
        admits writers in arrival order. The steer receipt is a durable
        barrier, so it also commits any deltas the reader had batched before it.

        A harness notice is receipted later, by the turn's reader, once the CLI
        provably folded it into this turn: a main-thread tool result read after
        the write, then a model call opening (``_ack_stdin_notices``). A frame
        that lands while the model's last call of the turn is running is not
        folded into it; the CLI writes its ``result`` and then runs the frame as
        a self-initiated follow-up cycle that no turn reads (#1987). Such a
        notice is dropped unreceipted when the result is read, and the host
        hands it to its at-rest wake; that wake turn's between-turn drain
        (``_discard_stale_stdout``) reads the follow-up cycle to its result
        before writing, so the cycle is never orphaned. The model may then read
        the notice twice, which is the price of never losing it.

        So a notice is only written while a main-thread tool call is running,
        and no stdin-lane frame at all while the main conversation is
        compacting (``_main_compacting``): the CLI would hold it until the
        compaction ends and, if the model's first answer after it ends the
        turn, run it after the ``result`` (#1987). Such a steer is held
        (``_held_stdin_steers``) and written when the next main-thread tool
        call starts (``_stdin_lane_frame``), so the CLI attaches it to that
        tool's result. A turn that ends first drops it unreceipted: the user's
        queue row runs as its own turn, a notice goes to the wake.

        Raises ``RuntimeError`` when there is nothing live to steer into: no
        running turn (send a ``UserTurn`` instead), an interrupt already
        requested for the running turn, no live CLI process behind it, or the
        turn's result already read. The caller is expected to fall back to
        queueing the message. A peer's
        AgentMessage never takes this lane (see ``_admit_peer``): a stdin frame
        has no same-query binding, and the user's result-in-flight window above
        does not authorize a peer follow-up cycle.
        """
        if self._turn_task is None or self._turn_task.done():
            raise RuntimeError("no turn is running; submit a UserTurn instead")
        if self._interrupted.is_set():
            raise RuntimeError(
                "the running turn is being interrupted; queue the message instead"
            )
        if (
            self._proc is None
            or self._proc.returncode is not None
            or self._active_turn_id is None
        ):
            # The turn task exists but its CLI process has not come up (or has
            # died): there is no stdin to fold the text into.
            raise RuntimeError("no live CLI turn to steer; queue the message instead")
        if op.origin == "user" and self._peer_boundary_available():
            if not self._peer_admission_open:
                raise RuntimeError(
                    "the running turn is ending; queue the message instead"
                )
            if op.id is not None and op.id in self._turn_peer_ids:
                return  # already held (or delivered) this turn: never twice
            self._pending_peers.append(op)
            if op.id is not None:
                self._turn_peer_ids.add(op.id)
            return
        if self._stdin_lane_closed:
            raise RuntimeError(
                "the running turn's result is already read; queue the message instead"
            )
        if (
            self._main_compacting or self._held_stdin_steers
            or (op.origin != "user" and not self._main_tools_open)
        ):
            # Behind the compaction, and behind anything already held, so
            # steers still reach the CLI in submission order.
            if op.id is None or all(held.id != op.id for held in self._held_stdin_steers):
                self._held_stdin_steers.append(op)
            return
        await self._write_stdin_steer(op)

    async def _release_held_stdin_steers(self) -> None:
        """Write the held stdin-lane steers, in order.

        Called by the turn's reader once a main-thread tool call is running
        outside a compaction. Nothing is written once the turn is ending
        (result read, a Stop, a hook that ended the query): the held steers
        then stay put and are dropped unreceipted with the turn.
        """
        if (
            self._stdin_lane_closed
            or self._interrupted.is_set()
            or self._hook_stop_reason is not None
        ):
            return
        while self._held_stdin_steers and not self._interrupted.is_set():
            op = self._held_stdin_steers.pop(0)  # from here on not recallable
            try:
                await self._write_stdin_steer(op)
            except (OSError, RuntimeError):
                # The CLI never got it: no receipt, so the host's fallback
                # (the queue row, or the wake for a notice) still owns it.
                logger.warning(
                    "could not write a held steer after a compaction (%d more held)",
                    len(self._held_stdin_steers), exc_info=True,
                )
                return

    async def _write_stdin_steer(self, op: Steer) -> None:
        """Write one steer as a stdin ``user`` frame (see ``_deliver_steer``)."""
        text = op.text
        if op.origin != "user":
            # A harness notice rides the same user frame — the CLI has no other
            # mid-turn channel — so the marker is the only thing separating it
            # from the user's own words. Wrap it, and defang the body first:
            # part of it can be text a sub-agent wrote.
            from fluid.context.steering import format_system_notice

            text = format_system_notice(defang_harness_markers(op.text)).strip()
        frame = {"type": "user", "message": {
            "role": "user", "content": [{"type": "text", "text": text}],
        }}
        if op.origin != "user":
            await self._write_frame(frame)
            self._unacked_notices.append(
                ({"id": op.id, "text": op.text, "origin": op.origin}, False))
            return
        failed = await self._hand_over(frame, [op], None)
        if failed is not None:
            raise failed

    async def _stdin_lane_frame(self, frame: dict[str, Any], mapped: Any) -> None:
        """Follow the main thread's open tool calls for the stdin lane.

        Receipts the notices this frame proves were folded in, then writes
        any held steers once a main-thread tool call is running and no
        compaction is: the CLI attaches input queued while a tool runs to
        that tool's result, so the model reads it before it can end the turn.
        """
        if frame.get("parent_tool_use_id"):
            return  # a subagent's frame: neither a main tool call nor proof
        message = frame.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        if frame.get("type") == "assistant":
            opened = {str(b["id"]) for b in blocks if b.get("type") == "tool_use" and b.get("id")}
            self._main_tools_open |= opened
            if self._cut_sent:
                self._dropped_calls |= opened  # printed before the interrupt reached it
        elif frame.get("type") == "user":
            ended = {str(b.get("tool_use_id")) for b in blocks if b.get("type") == "tool_result"}
            self._main_tools_open -= ended
            self._running_calls -= ended  # one that ended without its hook
        await self._ack_stdin_notices(frame, mapped, blocks)
        if self._held_stdin_steers and self._main_tools_open and not self._main_compacting:
            await self._release_held_stdin_steers()

    async def _ack_stdin_notices(
        self, frame: dict[str, Any], mapped: Any, blocks: list[dict[str, Any]],
    ) -> None:
        """Receipt the stdin notices this frame proves the model received.

        A main-thread tool result marks every notice written before it: the
        CLI attaches queued input right after a tool result. The next
        main-thread model call that opens then carries them, and they are
        receipted before that call's events.
        """
        if not self._unacked_notices:
            return
        kind = frame.get("type")
        if kind == "user":
            if any(block.get("type") == "tool_result" for block in blocks):
                self._unacked_notices = [(record, True) for record, _ in self._unacked_notices]
            return
        if kind != "assistant" or mapped.opened_call is None:
            return
        acked = [record for record, boundary in self._unacked_notices if boundary]
        if not acked:
            return
        self._unacked_notices = [
            (record, boundary) for record, boundary in self._unacked_notices if not boundary
        ]
        await self._emit(SteerDelivered(
            session_id=self.session_id, turn_id=self._active_turn_id, steers=acked,
        ))

    def _admit_peer(self, op: AgentMessage) -> None:
        """Hold a peer's message for the running query's next tool boundary.

        A stdin ``user`` frame cannot carry a peer: nothing binds it to the
        query that is running, and one that lands after the CLI finished
        (its ``result`` written but not read yet) starts a follow-up CLI cycle
        nobody admitted. So a peer waits here instead, and the answer to the
        next ``PostToolUse`` (or ``PostToolUseFailure``) hook callback of a
        tool THIS turn's main thread called carries it, as the hook's
        ``additionalContext`` on that tool's result (``_peer_boundary``). The
        CLI blocks on that answer, so the query cannot have ended: the text
        joins the original query at its next model call, exactly once, and
        no extra cycle can follow. The analogue of NativeLoop folding a peer
        into the next tool result.

        Raises ``RuntimeError`` (so the host keeps the message durably
        queued for its own scheduling) when no such boundary can come: no
        running turn, a Stop already requested, no live CLI, the turn's
        result already read or its terminal event published, or no
        PostToolUse callback registered with this CLI process. A message
        accepted here that the turn then ends without delivering (no further
        tool call, a Stop, a failure) is dropped without a receipt; the host's
        queued row stays and runs as the turn it always was.
        """
        if self._turn_task is None or self._turn_task.done():
            raise RuntimeError("peer message not admitted: no turn is running; queue it instead")
        if self._interrupted.is_set() or not self._peer_admission_open:
            raise RuntimeError(
                "peer message not admitted: the running turn is ending or "
                "being interrupted; queue it instead"
            )
        if (
            self._proc is None
            or self._proc.returncode is not None
            or self._active_turn_id is None
        ):
            raise RuntimeError("peer message not admitted: no live CLI turn; queue it instead")
        if not self._peer_boundary_available():
            raise RuntimeError(
                "peer message not admitted: the CLI has no PostToolUse "
                "callback to carry it; queue it instead"
            )
        if op.id is not None and op.id in self._turn_peer_ids:
            return  # already admitted (or delivered) this turn: never twice
        self._pending_peers.append(replace(op, text=defang_harness_markers(op.text)))
        if op.id is not None:
            self._turn_peer_ids.add(op.id)

    def _peer_boundary_available(self) -> bool:
        """True when this CLI process will ask the loop at each tool boundary."""
        return self.cli_hooks_registered and all(
            event in self._cli_hook_events() for event in _PEER_BOUNDARY_HOOK_EVENTS
        )

    def _drop_pending_peers(self) -> None:
        """Forget peers no boundary of this turn can deliver any more.

        No receipt is emitted for them: the host's durable row is the record,
        and it runs through ordinary scheduling. Steers held through a
        compaction and notices the model never acknowledged go the same way
        (a notice's host fallback is the at-rest wake).
        """
        for op in self._pending_peers:
            if op.id is not None:
                self._turn_peer_ids.discard(op.id)
        self._pending_peers.clear()
        self._end_cut()
        if self._held_stdin_steers or self._unacked_notices:
            logger.info(
                "dropping %d held and %d unacknowledged stdin steer(s) at turn end; "
                "the host's fallback delivers them",
                len(self._held_stdin_steers), len(self._unacked_notices),
            )
        self._held_stdin_steers.clear()
        self._unacked_notices.clear()

    def _peer_boundary(
        self,
        request: HookCallbackRequest,
        event: str | None,
        output: dict[str, Any],
        mapper: StreamJsonMapper | None,
        asked_at: float,
    ) -> list[AgentMessage | Steer]:
        """Take the pending peers and user steers this hook answer may carry,
        folded into ``output`` in arrival order: a peer in its peer marker, a
        user steer in fluid's steering marker.

        Only an answer the running turn's own reader is giving (``mapper``),
        for a PostToolUse/PostToolUseFailure of a tool that turn's main thread
        called, while admission is still open (no result read, no terminal
        published, no Stop) and the answer does not end the query
        (``continue: false``). Anything else carries nothing and the peers
        keep waiting. Synchronous on purpose: nothing can cancel or add a
        peer between taking the batch and writing the answer.
        """
        if not self._pending_peers or mapper is None or event not in _PEER_BOUNDARY_HOOK_EVENTS:
            return []
        if (
            not self._peer_admission_open
            or self._interrupted.is_set()
            or self._hook_stop_reason is not None
            or output.get("continue") is False
            or mapper.turn_id != self._active_turn_id
            or self._cut_sent  # the frame that continues the turn carries them
        ):
            return []
        tool_use_id = request.tool_use_id or request.input.get("tool_use_id")
        if not tool_use_id or tool_use_id not in mapper.main_tool_use_ids:
            return []
        if request.input.get("agent_id"):
            return []  # a subagent's call, whatever id it reuses
        if self._waits_for_the_batch(tool_use_id):
            return []
        if asyncio.get_running_loop().time() - asked_at > PEER_BOUNDARY_HOOK_BUDGET:
            return []
        return self._carry_as_context(event, output, tool_use_id, mapper)

    def _carry_as_context(
        self, event: str, output: dict[str, Any], tool_use_id: str, mapper: StreamJsonMapper,
    ) -> list[AgentMessage | Steer]:
        """Take the waiting text this hook answer has room for, as its
        ``additionalContext``.

        The CLI shows that as host context beside the result. It is never part
        of the result's own text, where the output guard rewrites every marker
        (nothing in the text could prove who wrote it) and where another hook's
        denial can replace ours."""
        # The whole answer stays inline, with what the hook already said: over
        # the CLI's limit the model would read only a preview. The rest wait for
        # the next boundary, in order. A single message over the limit goes on an
        # answer with nothing else in it (its whole text is saved to the CLI's
        # file); there is no way to make it fit. Not under "Send now": the frame
        # that goes on with the turn takes any length.
        cut = live_cut(self)
        specific = output.get("hookSpecificOutput")
        existing = specific.get("additionalContext") if isinstance(specific, dict) else None
        lead = f"{existing}\n\n" if existing else ""
        peers: list[AgentMessage | Steer] = []
        for op in self._pending_peers:
            if (peers or lead or cut is not None) and (
                utf16_len(lead + self._boundary_text([*peers, op])) > HOOK_CONTEXT_INLINE_CHARS
            ):
                break
            peers.append(op)
        if cut is not None and any(
            op.id in cut.wanted for op in self._pending_peers[len(peers):]
        ):
            # "Send now" is for a message with no room here. The next model
            # call is interrupted instead (_map_until_result): the frame that
            # goes on with the turn has room for every waiting message, in
            # order. Not this hook: Claude Code 2.1.286 crashes when it is
            # interrupted while a PostToolBatch answer is due. That call may
            # take long to open, so the clock on the step starts with the
            # interrupt, not with the denial.
            cut.outgrown = True
            cut.stopping_since = None
            return []
        if not peers:
            return []
        self._pending_peers = self._pending_peers[len(peers):]
        if not isinstance(specific, dict):
            specific = {"hookEventName": event}
            output["hookSpecificOutput"] = specific
        specific["additionalContext"] = lead + self._boundary_text(peers)
        self._note_steered(peers, tool_use_id, mapper)
        return peers

    def _runs_beside(self, tool_use_id: str) -> bool:
        """Whether another main-thread call of the batch still runs."""
        return bool(self._running_calls - {tool_use_id})

    def _waits_for_the_batch(self, tool_use_id: str) -> bool:
        """The model reads a batch's results together, after its last call. While
        another call runs, a user message put on this one would be receipted as
        read when it is not, and "Send now" would be gone while it can still
        help. So it stays for the call that ends last, or, if that one ends with
        no boundary of its own, for the end of the batch."""
        if self._user_steer_waiting() and self._runs_beside(tool_use_id):
            self._held_back = True
            self._batch_owed.add(tool_use_id)
            return True
        return False

    def _user_steer_waiting(self) -> bool:
        return any(isinstance(op, Steer) and op.origin == "user" for op in self._pending_peers)

    def _note_steered(
        self, carried: list[AgentMessage | Steer], tool_use_id: str, mapper: StreamJsonMapper,
    ) -> None:
        """A user steer goes out on this call: the calls of the same model
        message that have not started wait until the model has read it."""
        self._held_back = False
        if any(isinstance(op, Steer) and op.origin == "user" for op in carried):
            self._steered_message = mapper.main_tool_message.get(tool_use_id)
            self._end_cut()

    def _skips_for_steer(self, tool_use_id: str | None, mapper: StreamJsonMapper | None) -> bool:
        """Whether this main-thread call must not start, because a message the
        user sent waits to be read (or just went out on the same batch)."""
        if (
            mapper is None or not tool_use_id or tool_use_id not in mapper.main_tool_use_ids
            or not self._peer_admission_open or self._interrupted.is_set()
            or self._hook_stop_reason is not None or mapper.turn_id != self._active_turn_id
        ):
            return False
        return (
            self._user_steer_waiting()
            or (self._steered_message is not None
                and mapper.main_tool_message.get(tool_use_id) == self._steered_message)
        )

    def _as_skipped(self, frame: dict[str, Any]) -> None:
        """Say plainly what happened to calls a mid-turn message kept from
        running or cut: the CLI's own words for both read as an error, or as
        the user refusing the call."""
        message = frame.get("message")
        blocks = message.get("content") if isinstance(message, dict) else None
        for block in blocks if isinstance(blocks, list) else []:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            call = str(block.get("tool_use_id"))
            skipped = self._steer_skips.get(call)
            if skipped is not None:
                block["content"], block["is_error"] = skipped, False
            elif self._cut_sent and block.get("is_error") and flatten_tool_content(
                block.get("content")
            ).startswith(_CLI_CUT_TEXTS):
                started = call in self._started_calls
                block["content"] = STEER_CUT_TEXT if started else STEER_SKIP_TEXT
                block["is_error"] = started
                if not started:
                    self._steer_skips[call] = STEER_SKIP_TEXT

    @staticmethod
    def _boundary_text(peers: list[AgentMessage | Steer]) -> str:
        """``peers`` in arrival order: a peer in its peer marker, a user steer
        in fluid's steering marker."""
        from fluid.context.peer import format_peer_message
        from fluid.context.steering import format_steer

        return "".join(
            format_steer(op.text) if isinstance(op, Steer)
            else format_peer_message(op.sender, op.text, op.provenance)
            for op in peers
        ).strip()

    def _deny_may_carry(
        self, tool_use_id: str | None, mapper: StreamJsonMapper | None,
        message: str | None,
    ) -> bool:
        """Whether a main-thread DENY brings the waiting peers and user steers
        to the model.

        A call the host denies (a permission prompt answered with a deny, or
        a PreToolUse deny) never runs, so no PostToolUse boundary follows it;
        held text would wait for a later tool call or the next turn. An owner
        chat relies on this when it answers a call waiting on approval with
        "not run yet" so the owner's other message reaches the model in the
        same turn (#523). The text goes beside the denial, never in it (see
        :meth:`_carry_as_context`): on the PreToolUse answer itself, or, as a
        permission reply has no field for it, on the end of the batch
        (:meth:`_batch_boundary`).

        Only a deny the host opted in carries anything
        (:attr:`deny_carries_steers` answers True for ``message``), or one that
        ends a batch the message was held back for. Same guards
        as :meth:`_peer_boundary`, minus the hook budget (a permission reply has
        no CLI timeout, and a PreToolUse answer is bounded by
        ``PRE_TOOL_USE_HOOK_BUDGET``): never after a Stop or a hook stop, never
        for another turn's call, never off the main thread. A PreToolUse deny
        that ends the query (``continue: false``) or names a subagent
        (``agent_id``) is refused earlier, in :meth:`_pre_tool_use_deny_boundary`.
        """
        if not self._pending_peers or mapper is None:
            return False
        carries = self.deny_carries_steers
        try:
            if not self._held_back and message != STEER_SKIP_TEXT and (
                carries is None or not carries(message or "")
            ):
                return False
        except Exception:  # noqa: BLE001 — a failing predicate carries nothing
            logger.warning("deny_carries_steers failed; the deny carries nothing", exc_info=True)
            return False
        return (
            self._peer_admission_open
            and not self._interrupted.is_set()
            and self._hook_stop_reason is None
            and mapper.turn_id == self._active_turn_id
            and not self._cut_sent
            and bool(tool_use_id) and tool_use_id in mapper.main_tool_use_ids
        )

    def _batch_boundary(
        self, request: HookCallbackRequest, output: dict[str, Any],
        mapper: StreamJsonMapper | None,
    ) -> tuple[list[AgentMessage | Steer], str | None]:
        """Take the text a call of this batch could not go out with (a denied
        permission request, or a call that ended while another still ran), and
        the call it goes with.

        The host's own record of those calls decides (``_batch_owed``), by id,
        never anything a result says. A later call of the batch may have carried
        the text already; a Stop, or a message taken back, leaves nothing.

        It goes with the batch's last result that is not stored yet, which is
        often not the owed one: only there can the stored conversation record
        it, after what an earlier answer carried. With none left the message
        keeps waiting, for the next boundary or for its own turn."""
        calls = _batch_calls(request)
        owed = self._batch_owed.intersection(calls)
        if mapper is None or not owed or request.input.get("agent_id"):
            return [], None
        self._batch_owed -= owed
        unstored = [
            *(block.tool_use_id for node in self._held_results for block in node.message.content
              if isinstance(block, ToolResultBlock) and block.tool_use_id in calls),
            *(call for call in calls if call in self._main_tools_open),
        ]
        if (
            not unstored or not self._pending_peers or not self._peer_admission_open
            or self._interrupted.is_set() or self._hook_stop_reason is not None
            or mapper.turn_id != self._active_turn_id or self._cut_sent
        ):
            return [], None
        call = unstored[-1]
        return self._carry_as_context(_BATCH_HOOK_EVENT, output, call, mapper), call

    async def _store_held_results(self) -> None:
        """Store the results held back for their batch's end, in order."""
        while self._held_results:
            node = self._held_results[0]
            self._record_boundary_steers(node.message)
            await self.store.append(self.session_id, node)
            self._held_results.pop(0)

    def _delivered_on(
        self, tool_use_id: str | None, deliveries: list[SteerDelivery],
    ) -> None:
        """Remember what a tool boundary carried (#996). The CLI keeps it as an
        attachment grouped on a row, which a compaction loses with that row, so
        the stored result carries it too, as NativeLoop's does. The CLI finishes
        the hook before it prints the result, so the node is written after this."""
        if tool_use_id:
            self._boundary_steers.setdefault(tool_use_id, []).extend(deliveries)
        self._delivered.extend((tool_use_id, delivery, time.time()) for delivery in deliveries)
        del self._delivered[:-MAX_REMEMBERED_DELIVERIES]

    def _record_boundary_steers(self, message: Message) -> None:
        """Put the steers carried by a tool's boundary on its stored result."""
        if not self._boundary_steers or message.role != "user":
            return
        for block in message.content:
            if isinstance(block, ToolResultBlock):
                carried = self._boundary_steers.pop(block.tool_use_id, None)
                if carried:
                    block.delivered_steers = [*block.delivered_steers, *carried]
                    block.delivery_metadata_version = 1

    def _forget_boundary(self, peers: list[AgentMessage | Steer]) -> None:
        """The CLI never got ``peers``: no receipt, and the host's queued row
        runs through ordinary scheduling."""
        for op in peers:
            if op.id is not None:
                self._turn_peer_ids.discard(op.id)

    async def _receipt_boundary(
        self, peers: list[AgentMessage | Steer], tool_use_id: str | None,
        turn_id: str | None, *, node_id: str | None = None,
    ) -> None:
        """``SteerDelivered`` for text a tool-boundary answer carried, or a
        user node of its own did (``node_id``).

        A user steer names the tool result it rode on: the CLI keeps the text
        as a hook attachment and never echoes it on
        stream-json, so this receipt is the only record that places it in
        the transcript.
        """
        deliveries = [
            SteerDelivery(id=op.id, text=op.text, accepted_at=op.accepted_at, automatic=op.automatic)
            if isinstance(op, Steer)
            else SteerDelivery(id=op.id, text=op.text, sender=op.sender, origin=op.provenance)
            for op in peers
        ]
        self._delivered_on(tool_use_id, deliveries)
        await self._emit(SteerDelivered(
            session_id=self.session_id, node_id=node_id, turn_id=turn_id,
            steers=[
                {"id": op.id, "text": op.text,
                 **({"tool_use_id": tool_use_id} if tool_use_id else {})}
                if isinstance(op, Steer)
                else {"id": op.id, "text": op.text, "from": op.sender,
                      **({"origin": op.provenance} if op.provenance != "peer" else {})}
                for op in peers
            ],
        ))

    async def _keep_cli_conversation(self, session_id: str, reported: str | None) -> None:
        """Save the conversation the CLI reports as the resume handle, then use it.

        Runs as each frame arrives, so the handle is saved before anything the
        turn records after the CLI names its conversation, its end included: a
        restart never finds a finished turn whose conversation it cannot
        resume. ``cli_session_id`` only ever names a saved handle. When the
        store does not take the new one, the running CLI finishes this turn
        on its own conversation but takes no further turn (``_proc_usable``),
        so the next turn resumes ``cli_session_id``, as a restart would, and
        live and reopened sessions continue the same conversation. The
        recorder logs the refusal as a warning.
        """
        if (not reported or reported == self.cli_session_id
                or reported == self._conversation_unsaved):
            return
        try:
            outcome = await self._recorder.save_handle(session_id, reported)
        except asyncio.CancelledError:
            # Whether it landed is unknown: this CLI takes no further turn.
            self._conversation_unsaved = self._conversation_unknown = reported
            raise
        if outcome is Outcome.COMMITTED:
            self.cli_session_id = reported
            self._conversation_unsaved = self._conversation_unknown = None
        else:
            self._conversation_unsaved = reported
            # Unknown: the store may hold either handle. The next spawn asks it
            # first (_settle_unknown_conversation).
            self._conversation_unknown = reported if outcome is Outcome.UNKNOWN else None

    async def _settle_unknown_conversation(self) -> None:
        """Take the handle the store holds as ``cli_session_id`` after a handle
        write whose outcome was unknown, so a respawn resumes what a restart
        would. Raises when the store cannot say: the turn fails rather than
        pick a conversation a reopened chat might not continue."""
        if self._conversation_unknown is None or self._session is None:
            return
        try:
            held = await self._recorder.stored_handle(self._session.session_id)
        except Exception as exc:
            raise RuntimeError(
                "this chat could not read which Claude Code conversation it saved"
            ) from exc
        self._conversation_unknown = None
        self.cli_session_id = held

    async def _discard_stale_stdout(self) -> None:
        """Drop frames the CLI emitted while no turn was active.

        ``_read_until_result`` only runs during a turn, so anything the CLI wrote
        between turns (e.g. an unsolicited wake) sits buffered in the
        StreamReader and would be consumed by the next turn's reader under that
        turn's mapper — and a stale ``result`` frame would end the fresh turn
        early. The CLI cannot emit this turn's frames until the user frame is
        written, so every line read before that is stale by construction.
        ``wait_for`` cancelling ``readline`` on timeout is safe — ``readuntil``
        only consumes from the buffer when a complete line is returned.

        A wake turn still running when the user frame goes in would answer in
        the user's place, so once one shows a frame the drain waits (bounded)
        for its result. If the wait runs out (or the line cap is hit) the
        stream is marked out of step (``_stdout_desynced``) and the caller
        starts the turn on a fresh CLI: a late wake result must not end the
        new turn. Requests it makes are answered, never dropped: the
        CLI blocks on each one, and an unanswered one wedges the next turn.

        A Stop ends the drain at once, whatever it was waiting for: the turn
        then ends as Interrupted without its message being sent. A wake the
        drain saw start stays owed its result (``_wake_in_flight``), so the
        next turn's drain still waits for it rather than writing into it.

        A model or mode switch whose outcome is unknown (``_unconfirmed_
        settings``) is re-sent here with the recorded value, and the drain
        holds (bounded) until the CLI acknowledges it.
        """
        assert self._proc is not None and self._proc.stdout is not None
        if self._interrupted.is_set():
            return
        loop = asyncio.get_running_loop()
        settle_until = (self._last_result_at or 0.0) + _WAKE_SETTLE
        wake_deadline: float | None = (
            loop.time() + _WAKE_DRAIN_TIMEOUT if self._wake_in_flight else None
        )
        resync = await self._send_setting_resync()
        resync_deadline = loop.time() + CONTROL_TIMEOUT
        try:
            for _ in range(1000):  # backstop against a continuously-spewing child
                if self._interrupted.is_set():
                    return
                now = loop.time()
                holds = [] if wake_deadline is None else [wake_deadline]
                if any(not fut.done() for _subtype, fut in resync.values()):
                    holds.append(resync_deadline)
                if holds:
                    timeout = max(holds) - now
                else:
                    timeout = max(_STALE_QUIET, settle_until - now)
                try:
                    # Lines a parked permission wait read ahead come first.
                    line = self._stdout_backlog.pop(0) if self._stdout_backlog else (
                        await self._readline_unless_stopped(max(timeout, 0.0))
                    )
                except TimeoutError:
                    if wake_deadline is not None:
                        # Its result may still come, and would end the new
                        # turn in its place: not on this process.
                        logger.warning(
                            "claude CLI wake turn did not finish within %.0fs; "
                            "restarting the CLI for the turn", _WAKE_DRAIN_TIMEOUT,
                        )
                        self._wake_in_flight = False
                        self._stdout_desynced = True
                    return
                if line is None:  # stopped: the turn is not going to the CLI
                    return
                if not line:  # EOF — let the turn's reader surface the closed stream
                    return
                text = line.decode(errors="replace").strip()
                if not text:
                    continue
                if self._route_control_response(text):
                    # A control reply is never stale: some caller is awaiting
                    # that exact request_id (a context-usage snapshot taken as
                    # this turn was starting, a re-sent setting). Route it
                    # instead of dropping it on the floor.
                    continue
                if await self._answer_hook_line(text):
                    # A hook the CLI is blocked on: never stale either.
                    continue
                try:
                    frame = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if not isinstance(frame, dict):
                    continue
                if await self._keep_between_turn_compaction(frame):
                    continue
                kind = frame.get("type")
                if kind == "control_request":
                    if not await self._answer_stale_control_request(frame):
                        continue
                elif kind == "result":
                    # Metadata only: the frame's text is conversation data.
                    logger.warning(
                        "discarding stale between-turn CLI result: subtype=%.40s "
                        "uuid=%.64s chars=%d",
                        frame.get("subtype"), frame.get("uuid"), len(text),
                    )
                    wake_deadline = None
                    self._wake_in_flight = False
                    settle_until = 0.0
                    continue
                else:
                    logger.warning(
                        "discarding stale between-turn CLI frame: type=%.40s "
                        "subtype=%.40s uuid=%.64s chars=%d",
                        kind, frame.get("subtype"), frame.get("uuid"), len(text),
                    )
                    # A lone system frame (a task_notification, say) is no proof
                    # a wake turn is running; only a turn's own frames arm the wait.
                    if kind not in _WAKE_FRAME_TYPES:
                        continue
                if wake_deadline is None:
                    wake_deadline = loop.time() + _WAKE_DRAIN_TIMEOUT
                    self._wake_in_flight = True
            logger.warning("stale-frame drain hit its line cap; restarting the CLI for the turn")
            self._wake_in_flight = False
            self._stdout_desynced = True
        finally:
            self._settle_setting_resync(resync)

    def _setting_request(self, subtype: str) -> dict[str, Any]:
        """The control_request that puts the CLI on the recorded value."""
        if subtype == "set_model":
            return {"subtype": "set_model", "model": self.model}
        if subtype == "apply_flag_settings":
            base = self._settings_object() or {}
            return {"subtype": subtype, "settings": _with_forced_env({
                **base, "effortLevel": self.effort,
                "fastMode": bool(base.get("fastMode", False)),
            })}
        return {
            "subtype": "set_permission_mode",
            "mode": _cli_permission_mode(self.permission_mode, self.cli_version),
        }

    async def _send_setting_resync(self) -> dict[str, tuple[str, asyncio.Future]]:
        """Re-send each unconfirmed setting's recorded value: request_id ->
        (subtype, reply future). Idempotent: a CLI already on the value just
        acknowledges it. The drain routes the replies."""
        sent: dict[str, tuple[str, asyncio.Future]] = {}
        loop = asyncio.get_running_loop()
        for subtype in sorted(self._unconfirmed_settings):
            request_id = self._next_req_id()
            fut: asyncio.Future = loop.create_future()
            self._pending_controls[request_id] = fut
            sent[request_id] = (subtype, fut)
            try:
                await self._write_frame({
                    "type": "control_request", "request_id": request_id,
                    "request": self._setting_request(subtype),
                })
            except (OSError, RuntimeError) as exc:
                fut.set_result(ControlReply(request_id=request_id, ok=False, error=repr(exc)))
        return sent

    def _settle_setting_resync(self, sent: dict[str, tuple[str, asyncio.Future]]) -> None:
        """Record which re-sent settings the CLI acknowledged; the rest stay
        unconfirmed (the turn then restarts the CLI, or the next one retries)."""
        for request_id, (subtype, fut) in sent.items():
            self._pending_controls.pop(request_id, None)
            if not fut.done():
                continue
            reply = fut.result()
            if reply.ok:
                self._unconfirmed_settings.discard(subtype)
            else:
                logger.warning("claude CLI refused the re-sent %s: %s", subtype, reply.error)

    async def _readline_unless_stopped(self, timeout: float) -> bytes | None:
        """One stdout line, or None once a Stop is requested; TimeoutError
        when neither comes within ``timeout``.

        A line already read wins over a Stop that lands at the same moment, so
        a hook or permission request the CLI is blocked on is still answered.
        The cancelled ``readline`` is awaited before returning: the stream
        admits one waiter at a time, and cancelling it consumes nothing.
        """
        assert self._proc is not None and self._proc.stdout is not None
        read = asyncio.ensure_future(self._read_stdout_line(self._proc.stdout))
        stop = asyncio.ensure_future(self._interrupted.wait())
        try:
            await asyncio.wait(
                {read, stop}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            stop.cancel()
            if not read.done():
                read.cancel()
            await asyncio.gather(read, stop, return_exceptions=True)
        if not read.cancelled():
            return read.result()  # a line (b"" at EOF), or the read's own error
        if self._interrupted.is_set():
            return None
        raise TimeoutError

    async def _answer_stale_control_request(self, frame: dict[str, Any]) -> bool:
        """Deny a between-turn ``can_use_tool`` (True); refuse anything else."""
        request = frame.get("request") or {}
        request_id = str(frame.get("request_id", ""))
        if request.get("subtype") == "can_use_tool":
            logger.warning(
                "denying between-turn permission request for %s",
                request.get("tool_name"),
            )
            try:
                await self._write_control_response(
                    request_id, False, request.get("input") or {},
                    message=_STALE_PERMISSION_DENIAL,
                )
            except (OSError, RuntimeError):
                logger.debug("could not answer a between-turn permission request", exc_info=True)
            return True
        await self._refuse_control_request(request_id, str(request.get("subtype") or ""))
        return False

    async def _refuse_control_request(self, request_id: str, subtype: str) -> None:
        """Answer a control_request the loop has no handler for with the
        error subtype, so the CLI does not wait on it forever."""
        logger.warning("claude CLI sent an unsupported control_request %r", subtype)
        try:
            await self._write_frame({"type": "control_response", "response": {
                "subtype": "error", "request_id": request_id,
                "error": f"unsupported control request: {subtype or 'unknown'}",
            }})
        except (OSError, RuntimeError):
            logger.debug("could not refuse the CLI's control_request", exc_info=True)

    async def _read_until_result(
        self, sid: str, turn_id: str, mapper: StreamJsonMapper, user_node: SessionNode,
    ) -> str | None:
        """Map frames until the turn's result. None on a completed turn (its
        TurnComplete or Interrupted already emitted); otherwise the failure,
        with no terminal event emitted yet, for the caller to report or
        retry.

        A read that ends early (the stream closed, the reader cancelled, or
        an exception) first emits the call whose Usage the mapper still
        holds for its final counts, and any snapshot waiting on it: the
        kill-path booking and the error roll-up sum those per-call records,
        and that call's input and cache tokens are most of its cost.
        """
        # Context snapshots (by model_call_index) whose call's own Usage is
        # still held by the mapper; each is emitted right after that Usage.
        held_snapshots: dict[int, Usage] = {}
        try:
            return await self._map_until_result(
                sid, turn_id, mapper, user_node, held_snapshots,
            )
        except BaseException:
            # A request armed before its event was published, whose publish
            # or save then failed, never reached ``_handle_permission`` (the
            # one place that drops it). Nothing can answer it any more.
            for fut in self._pending_permissions.values():
                fut.cancel()
            self._pending_permissions.clear()
            try:
                await self._release_held_usage(mapper, held_snapshots)
            except Exception:
                logger.debug("could not record the held model call's usage", exc_info=True)
            raise
        finally:
            try:
                await self._store_held_results()
            finally:
                self._held_results.clear()

    async def _release_held_usage(
        self, mapper: StreamJsonMapper, held_snapshots: dict[int, Usage],
    ) -> None:
        """Emit the call the mapper still holds, then its waiting snapshots."""
        for event in mapper.flush_usage():
            await self._emit(event)
        snapshots = list(held_snapshots.values())
        held_snapshots.clear()
        for snapshot in snapshots:
            await self._emit(snapshot)

    async def _map_until_result(
        self, sid: str, turn_id: str, mapper: StreamJsonMapper, user_node: SessionNode,
        held_snapshots: dict[int, Usage],
    ) -> str | None:
        """The frame loop of ``_read_until_result``."""
        assert self._proc is not None and self._proc.stdout is not None
        parent = user_node
        last_assistant: Message | None = None
        self._main_compacting = False
        self._main_tools_open.clear()
        posted_questions: dict[str, str] = {}
        while True:
            line = await self._next_stdout_line()
            if not line:
                # A model call whose Usage was held for its final counts is
                # still a call the turn paid for: record it before failing.
                await self._release_held_usage(mapper, held_snapshots)
                if self._stdout_desynced:
                    return (f"the Claude CLI wrote a reply frame over the {CLI_LINE_LIMIT}-byte "
                            "limit; the turn was stopped")
                return _STREAM_CLOSED
            text = line.decode(errors="replace").strip()
            if not text:
                continue
            try:
                frame = json.loads(text)
            except json.JSONDecodeError:
                continue  # non-JSON diagnostic line — skip
            if not isinstance(frame, dict):
                continue  # valid JSON but not a frame (a stray number, a list)
            if self._replay_filter.is_replay(frame):
                # Claude Code printing the conversation a compaction left it
                # with: history already stored, not new calls (#679).
                continue

            frame = self._replay_filter.fresh_results(frame)
            cut_steers: list[AgentMessage | Steer] = []
            if frame.get("type") == "result":
                if (
                    self._cut_sent and not self._interrupted.is_set()
                    and self._hook_stop_reason is None and mapper.refusal is None
                    and (not frame.get("is_error") or is_cut_result(frame))
                ):
                    # "Send now" ended the CLI's turn, not this one.
                    cut_steers, self._pending_peers = self._pending_peers, []
                # A completed CLI result cannot admit an unrequested peer cycle,
                # even while terminal publication or storage is still pending.
                self._peer_admission_open = False
                self._stdin_lane_closed = True
                self._main_tools_open.clear()
                self._drop_pending_peers()
            progress = self._track_main_compaction(frame)
            if progress is not None:
                # Shown while the CLI compacts; the boundary (or the failure)
                # that follows replaces it.
                await self._emit(replace(progress, session_id=sid, turn_id=turn_id))
                continue
            if is_compact_boundary(frame) and not self._take_main_boundary(frame):
                # Not the parent conversation's compaction: no event, so no
                # "Context Compacted" card in the parent's chat.
                logger.info("a subagent's compaction boundary; not reported")
                continue
            if frame.get("type") == "user":
                # The CLI represents our nonblocking question bridge as a tool
                # denial. Only its exact, successfully posted result is a
                # success in canonical events/history; real denials stay errors.
                message = frame.get("message")
                blocks = message.get("content") if isinstance(message, dict) else None
                for block in blocks if isinstance(blocks, list) else []:
                    if not isinstance(block, dict) or block.get("type") != "tool_result":
                        continue
                    posted = posted_questions.pop(block.get("tool_use_id"), None)
                    if posted is not None and flatten_tool_content(block.get("content")) == posted:
                        block["is_error"] = False
                self._as_skipped(frame)
            self._track_bridge_agents(frame)
            mapped = mapper.feed(frame)
            # Before anything this frame or the rest of the turn records: a
            # turn never ends in the store ahead of the conversation it ran on.
            await self._keep_cli_conversation(sid, mapper.cli_session_id)
            await self._stdin_lane_frame(frame, mapped)
            if mapped.hook_request is not None:
                # The CLI waits on this answer before it goes on, so it is
                # given here, in stream order.
                hook = mapped.hook_request
                if (hook.tool_use_id or hook.input.get("tool_use_id")) in mapper.main_tool_use_ids:
                    await self._store_held_results()  # another call follows
                await self._answer_hook_request(hook, mapper=mapper)
                # A subagent's hooks say nothing about this batch.
                if mapper.main_tool_use_ids.intersection(_batch_calls(hook)):
                    await self._store_held_results()
                del line, text, frame, mapped, hook  # a batch's results can be large
                continue
            next_call = _opens_main_call(frame, mapped)
            if mapped.is_result or next_call:
                await self._store_held_results()  # no batch end came
            cut = live_cut(self)
            if cut is not None and cut.outgrown and next_call:
                await self._interrupt_for_cut(cut)
            if mapped.unsupported_request is not None:
                await self._refuse_control_request(*mapped.unsupported_request)
                continue
            # Claude's native question tool is a posting operation, not a
            # permission decision. Never fabricate synchronous user answers.
            if mapped.permission is not None and mapped.permission.tool_name == "AskUserQuestion":
                from fluid.tools.builtins.ask_user import _validate

                bridge = mapped.permission
                questions = bridge.input.get("questions")
                error = _validate(questions)
                auto = self.ctx.extra.get("auto_answer_questions")
                answered = await auto(questions) if error is None and auto is not None else None
                if answered is not None:
                    # The host answered at once (e.g. the owner is away).
                    message = answered
                elif error is None:
                    ids = await self._post_questions(questions, tool_use_id=bridge.tool_use_id)
                    message = json.dumps({
                        "status": "queued", "request_ids": ids,
                        "message": "Questions posted. Continue independent work or end "
                        "your turn if blocked; answers arrive automatically. Do not poll.",
                    })
                else:
                    message = error
                if error is None:
                    posted_questions[bridge.tool_use_id] = message
                await self._write_control_response(
                    bridge.cli_request_id, False, bridge.input, message=message,
                )
                mapped.events = [e for e in mapped.events if not isinstance(e, PermissionRequest)]
                mapped.permission = None
            if mapper.cli_tools is not None and mapper.cli_tools != self.cli_tools:
                self.cli_tools = mapper.cli_tools
                self.cli_mcp_servers = mapper.cli_mcp_servers
            self._check_claude_mod(mapper)
            if mapped.is_result and mapped.error is None:
                await self._report_skipped_compaction(sid, turn_id, mapper)
            # An earlier "allow always" covers this request: answer it without
            # surfacing a prompt the host already answered.
            auto_allow = mapped.permission is not None and self._session_allows(
                mapped.permission.tool_name, mapped.permission.input,
            )
            # A call whose turn to run comes after the user wrote is not asked
            # about: it does not run before the model has read the message.
            steer_skip = mapped.permission is not None and self._skips_for_steer(
                mapped.permission.tool_use_id, mapper,
            )
            if auto_allow or steer_skip:
                mapped.events = [
                    e for e in mapped.events if not isinstance(e, PermissionRequest)
                ]
                if steer_skip and mapped.permission is not None:
                    self._arm_permission(mapped.permission).set_result(RespondPermission(
                        request_id=mapped.permission.fluid_request_id, decision="deny",
                        message=STEER_SKIP_TEXT,
                    ))
            elif mapped.permission is not None:
                # Armed BEFORE the PermissionRequest is published, as the
                # native loop does: a host that answers at once (Bypass
                # allows without asking anyone) can reply while the event is
                # still being persisted, and an answer with no waiter was
                # dropped, leaving the call parked for PERMISSION_TIMEOUT.
                self._arm_permission(mapped.permission)
            guardrail: tuple[dict[str, Any], TurnComplete | None] | None = None
            held_fast: list[Event] = []
            if mapped.is_result and mapper.refusal is not None and not self._interrupted.is_set():
                # A safety check declined the reply: hold the turn's end until
                # the person decides (see _guardrail_answer).
                held = next((e for e in mapped.events if isinstance(e, TurnComplete)), None)
                # The speed summary too: one app turn reports once, at its end.
                held_fast = [e for e in mapped.events if isinstance(e, FastModeOutcome)]
                mapped.events = [
                    e for e in mapped.events if not isinstance(e, (TurnComplete, FastModeOutcome))
                ]
                guardrail, mapper.refusal = (mapper.refusal, held), None
            cut_end: TurnComplete | None = None
            if cut_steers:
                cut_end = next((e for e in mapped.events if isinstance(e, TurnComplete)), None)
                mapped.events = [
                    e for e in mapped.events if not isinstance(e, (TurnComplete, FastModeOutcome))
                ]
                half_written = mapper.close_open_blocks()
                self._steer_skips.update(
                    (e.tool_use_id, e.output) for e in half_written if isinstance(e, ToolResult))
                mapped.events += half_written
            for event in mapped.events:
                if isinstance(event, ContextCompaction):
                    # The main conversation's (subagents' were dropped above).
                    self._turn_compactions += 1
                    event = await self._with_compaction_summary(event, frame, parent.node_id)
                if isinstance(event, TurnComplete) and self._hook_stop_reason is not None:
                    reason, self._hook_stop_reason = self._hook_stop_reason, None
                    event = ErrorEvent(
                        session_id=sid, node_id=event.node_id, turn_id=turn_id,
                        message=f"stopped by hook: {reason}", retriable=False,
                        usage=event.usage, cost_usd=event.cost_usd,
                        num_model_calls=event.num_model_calls,
                    )
                elif isinstance(event, TurnComplete) and self._interrupted.is_set():
                    # The CLI honoured the interrupt and closed the turn; say
                    # so the way the native loop does, cost and usage kept.
                    event = Interrupted(
                        session_id=sid, node_id=event.node_id, turn_id=turn_id,
                        usage=event.usage, cost_usd=event.cost_usd,
                        num_model_calls=event.num_model_calls,
                    )
                if isinstance(event, (TurnComplete, Interrupted, ErrorEvent)):
                    await self._emit_terminal_with_park(event)
                else:
                    await self._emit(event)
                if isinstance(event, ContextCompaction):
                    await self._emit_compaction_checkpoint(event)
                self._journal_event(event, mapper)
                self._note_skill_read(event, mapper)
                if isinstance(event, Usage) and not event.context_usage:
                    # The call's own record is out: a snapshot of it that
                    # arrived first follows it now.
                    held = held_snapshots.pop(event.raw.get("model_call_index"), None)
                    if held is not None:
                        await self._emit(held)
            if mapped.opened_call is not None and not getattr(self, "one_shot", False):
                # A model call started. Its context snapshot is asked now,
                # while its Usage waits for the final token counts; a reply
                # that beats that Usage is held (see _emit_usage_snapshot).
                # A one-shot loop skips it: the CLI prices the breakdown with
                # a burst of token-count calls, and nothing reads a
                # throwaway call's context.
                await self._ask_usage_snapshot(*mapped.opened_call)
            if mapped.message is not None and mapped.node_id is not None:
                if self.claude_mod_compaction and isinstance(frame.get("uuid"), str):
                    mapped.message.provider_meta["claude_uuid"] = frame["uuid"]
                node = SessionNode(
                    node_id=mapped.node_id, parent_id=parent.node_id, message=mapped.message,
                )
                if self._held_results or (
                    self._batch_owed and not self._running_calls and mapped.message.role == "user"
                ):
                    self._held_results.append(node)
                else:
                    self._record_boundary_steers(mapped.message)
                    await self.store.append(sid, node)
                self._replay_filter.note(mapped.message)
                parent = node
                if mapped.message.role == "assistant":
                    last_assistant = mapped.message
            if mapped.permission is not None:
                if auto_allow and not steer_skip:
                    await self._write_control_response(
                        mapped.permission.cli_request_id, True, mapped.permission.input,
                    )
                else:
                    await self._handle_permission(mapped.permission, mapper=mapper)
            if mapped.control_reply is not None:
                # A control call issued while this turn runs: the turn owns
                # stdout, so its reader is what delivers the answer.
                if not await self._emit_usage_snapshot(
                    sid, turn_id, mapped.control_reply, mapper=mapper, held=held_snapshots,
                ):
                    self._resolve_control(mapped.control_reply)
            if mapped.is_result:
                self._last_result_at = asyncio.get_running_loop().time()
                # The next turn's cost is measured from the total this result
                # reported, whether it completed, failed or was interrupted.
                if mapper.cli_total_cost_usd is not None:
                    self._cli_cost_total = mapper.cli_total_cost_usd
                # Snapshots the CLI never got round to answering die with the
                # turn — their Usage event already reported context_usage=None.
                self._pending_usage_snapshots.clear()
                self._snapshot_call_index.clear()
                if cut_steers:
                    if not self._interrupted.is_set():
                        self._proc_results += 1
                        node = await self._continue_after_cut(
                            sid, turn_id, mapper, cut_end, cut_steers, parent,
                        )
                        if node is not None:
                            parent = node
                            continue
                        if not self._interrupted.is_set():
                            return _STREAM_CLOSED
                        self._proc_results -= 1  # counted below, as any turn's end
                    if cut_end is not None:
                        # A Stop won over the message: the turn ends here, with
                        # what the CLI billed for the part it finished.
                        await self._emit_terminal_with_park(Interrupted(
                            session_id=sid, node_id=cut_end.node_id, turn_id=turn_id,
                            usage=cut_end.usage, cost_usd=cut_end.cost_usd,
                            num_model_calls=cut_end.num_model_calls,
                        ))
                if guardrail is not None:
                    self._proc_results += 1
                    # The declined reply is not the turn's, whatever the
                    # person picks: hosts take it out now (as the native loop).
                    await self._emit(AttemptDiscarded(
                        session_id=sid, node_id=mapper.last_node_id, turn_id=turn_id,
                        reason="guardrail",
                    ))
                    held = guardrail[1]
                    if await self._guardrail_answer(
                        sid, turn_id, guardrail[0], user_node, mapper,
                    ):
                        # The same turn, re-sent on the approved model. The
                        # declined request was billed: its totals ride into
                        # the turn's next result.
                        mapper.carry_attempt(
                            dict(held.usage) if held is not None else dict(mapper.failed_usage),
                            held.cost_usd if held is not None else mapper.failed_cost_usd,
                            held.num_model_calls if held is not None else mapper.model_calls or 1,
                        )
                        continue
                    for event in held_fast:
                        await self._emit(event)
                    await self._emit_terminal_with_park(TurnComplete(
                        session_id=sid, node_id=mapper.last_node_id, turn_id=turn_id,
                        stop_reason="refusal",
                        num_model_calls=(
                            held.num_model_calls if held is not None
                            else mapper.model_calls or 1
                        ),
                        usage=dict(held.usage) if held is not None else dict(mapper.failed_usage),
                        cost_usd=held.cost_usd if held is not None else mapper.failed_cost_usd,
                    ))
                    self._journal_turn_end(last_assistant)
                    return None
                if mapped.error is not None:
                    self._hook_stop_reason = None
                    if not self._interrupted.is_set():
                        return mapped.error
                    # The CLI can report a turn it cut short on our interrupt
                    # as failed (``error_during_execution``). The user stopped
                    # it: end it as Interrupted, billed, and never read it as
                    # a rejected --resume handle (that would replay the turn).
                    await self._emit_terminal_with_park(Interrupted(
                        session_id=sid, node_id=mapper.last_node_id, turn_id=turn_id,
                        usage=dict(mapper.failed_usage), cost_usd=mapper.failed_cost_usd,
                        num_model_calls=mapper.model_calls or None,
                    ))
                self._proc_results += 1
                self._journal_turn_end(last_assistant)
                return None

    # ─── provider safety check ───────────────────────────────────────────

    async def _guardrail_answer(
        self, sid: str, turn_id: str, refusal: dict[str, Any], user_node: SessionNode,
        mapper: StreamJsonMapper,
    ) -> bool:
        """Ask the person what to do with a reply Anthropic's safety check declined.

        The CLI has finished its turn (its auto fallback is off, see
        ``FORCED_CHILD_ENV``), so stdout is quiet and the turn's reader can wait
        here. On an allow the CLI is switched to the approved model and, once
        it acknowledges the switch, the turn's user message is sent again; the
        reader then maps that run as the rest of this turn, and True is
        returned. The switch lasts this
        turn only: ``set_model`` is left unconfirmed, so the next turn's drain
        puts the CLI back on the session's model (``self.model`` never
        changes). Anything else (deny, Stop, no answer in time, nothing to
        retry on, a switch the CLI refused or never acknowledged, a second
        block) records the stop and returns False.
        """
        requested = refusal.get("requested_model") or self.model
        category = refusal.get("category")
        explanation = refusal.get("explanation")
        request_id = refusal.get("request_id")
        suggested = anthropic_fallback(requested, category)

        async def stopped(reason: str) -> bool:
            await self._emit(GuardrailBlocked(
                session_id=sid, turn_id=turn_id, provider="anthropic",
                requested_model=requested, outcome="stopped", category=category,
                explanation=explanation, suggested_model=suggested, reason=reason,
                request_id=request_id,
            ))
            return False

        asked = self._turn_guardrail_prompts.get(turn_id, 0)
        if asked >= 2:
            return await stopped("blocked again after a retry")
        self._turn_guardrail_prompts = {turn_id: asked + 1}
        payload = prompt_input(
            provider="anthropic", requested_model=requested, category=category,
            explanation=explanation, suggested_model=suggested, request_id=request_id,
        )
        fluid_request_id = new_id("perm")
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending_permissions[fluid_request_id] = fut
        watched = self._session is None or self.bus.subscriber_count(self.session_id) > 0
        timeout = PERMISSION_TIMEOUT if watched else min(
            PERMISSION_TIMEOUT, UNWATCHED_PERMISSION_TIMEOUT,
        )
        interrupt_wait = asyncio.create_task(self._interrupted.wait())
        try:
            await self._emit(PermissionRequest(
                session_id=sid, turn_id=turn_id, request_id=fluid_request_id,
                tool_use_id=new_id("guardrail"), name=GUARDRAIL_TOOL, input=payload,
                risk="safe", reason=payload["message"],
            ))
            done, _ = await asyncio.wait(
                {fut, interrupt_wait}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            interrupt_wait.cancel()
            self._pending_permissions.pop(fluid_request_id, None)
        if fut not in done:
            if interrupt_wait in done:
                return await stopped("interrupted while awaiting permission")
            return await stopped(
                f"permission request timed out after {timeout:.0f}s with no decision"
            )
        resp: RespondPermission = fut.result()
        if resp.decision not in ("allow", "allow_always"):
            return await stopped(resp.message or "declined")
        chosen = (resp.updated_input or {}).get("model") or suggested
        if not isinstance(chosen, str) or not chosen.strip():
            return await stopped("no model to retry on")
        chosen = chosen.strip()
        if self._interrupted.is_set():
            return await stopped("interrupted while awaiting permission")
        # The turn is re-sent only on a switch the CLI acknowledged, the same
        # rule as every other setting (_apply_setting): a refused, unanswered
        # or stopped switch would re-send it on the declined model. This
        # reader owns stdout and is parked here, so a side reader routes the
        # reply and queues anything else for it (_watch_parked_stdout).
        watch = asyncio.create_task(self._watch_parked_stdout(""))
        switch = asyncio.create_task(self._apply_setting(
            {"subtype": "set_model", "model": chosen}, stop_carries_over=False,
        ))
        try:
            await asyncio.wait({switch, watch}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            watch.cancel()
            if not switch.done():
                switch.cancel()
            await asyncio.gather(watch, switch, return_exceptions=True)
        failure: str | None = None
        if switch.cancelled():
            failure = "the Claude CLI exited before acknowledging the model switch"
        elif switch.exception() is not None:
            failure = str(switch.exception())
        if failure is None and self._interrupted.is_set():
            failure = "interrupted while switching the model"
        # This turn only: the next turn's drain re-sends the session's model.
        self._unconfirmed_settings.add("set_model")
        if failure is not None:
            return await stopped(failure)
        try:
            mapper.fast_sent_at = self._stdin_mark()
            await self._write_frame({"type": "user", "message": {
                "role": "user", "content": _content_to_cli(list(user_node.message.content)),
            }})
        except (OSError, RuntimeError) as exc:
            return await stopped(f"could not re-send the turn to the Claude CLI: {exc!r}")
        self._peer_admission_open = not self._interrupted.is_set()
        self._stdin_lane_closed = False
        mapper.requested_model = chosen  # the retry asked for this model
        await self._emit(GuardrailBlocked(
            session_id=sid, turn_id=turn_id, provider="anthropic",
            requested_model=requested, outcome="continued", category=category,
            explanation=explanation, suggested_model=suggested, retry_model=chosen,
            request_id=request_id,
        ))
        return True

    # ─── permission bridge ───────────────────────────────────────────────

    def _arm_permission(self, bridge: PermissionBridge) -> asyncio.Future:
        """The future ``RespondPermission`` resolves for ``bridge``, created once."""
        fut = self._pending_permissions.get(bridge.fluid_request_id)
        if fut is None:
            fut = asyncio.get_running_loop().create_future()
            self._pending_permissions[bridge.fluid_request_id] = fut
        return fut

    async def _handle_permission(
        self, bridge: PermissionBridge, *, mapper: StreamJsonMapper | None = None,
    ) -> None:
        """Answer a ``can_use_tool`` request by parking on the host's
        ``RespondPermission`` (the reader emitted the PermissionRequest).

        A deny for a main-thread call also carries the peers and user steers
        waiting for a tool boundary (``_deny_may_carry``; ``mapper`` is the
        running turn's, passed by its reader).

        The wait also ends on an Interrupt. The turn's reader is what is
        parked here, holding stdout, so without that exit an interrupt could
        never be delivered: the CLI would sit on its unanswered request and
        the reader would sit on the future, each waiting for the other. It
        also ends after ``PERMISSION_TIMEOUT``, denying the call, so a host
        with nobody to answer cannot park the turn forever.

        The CLI keeps streaming while it waits, so stdout is read on the side
        (``_watch_parked_stdout``). Its frames are queued for the turn's
        reader, in order. A ``control_cancel_request`` for this request (a
        ``PermissionRequest`` hook in the CLI's own settings answered first,
        say) ends the wait with no reply: the CLI has moved on. The host is
        told (``on_permission_abandoned``); an answer that still comes finds no
        pending request and is dropped. EOF ends the wait the same
        way, and the turn's reader reports the closed stream.

        With no host subscribed to the session's events nobody can see the
        request, so the wait is cut to ``UNWATCHED_PERMISSION_TIMEOUT`` (a
        late subscriber still replays the request and may answer in time)
        and the model is told why the call was denied.
        """
        fut = self._arm_permission(bridge)
        if bridge.tool_use_id and mapper is not None and (
            bridge.tool_use_id in mapper.main_tool_use_ids
        ):
            self._parked_permission = bridge
        # A loop with no session yet (a direct call) cannot tell who listens;
        # it keeps the full wait.
        watched = self._session is None or self.bus.subscriber_count(self.session_id) > 0
        timeout = PERMISSION_TIMEOUT if watched else min(
            PERMISSION_TIMEOUT, UNWATCHED_PERMISSION_TIMEOUT,
        )
        logger.info(
            "claude CLI asks permission for %s in mode %s%s",
            bridge.tool_name, self.permission_mode or "default",
            f" ({bridge.reason})" if bridge.reason else "",
        )
        interrupt_wait = asyncio.create_task(self._interrupted.wait())
        watch = asyncio.create_task(self._watch_parked_stdout(bridge.cli_request_id))
        try:
            if not fut.done():
                await self._notify_permission_prompt(bridge)
            done, _ = await asyncio.wait(
                {fut, interrupt_wait, watch}, timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if fut not in done and watch in done:
                if watch.result() == "cancelled":  # re-raises a failed read
                    logger.info(
                        "claude CLI withdrew its permission request for %s (%s); "
                        "the host's decision is no longer needed",
                        bridge.tool_name, bridge.cli_request_id,
                    )
                return
            if fut not in done:
                if interrupt_wait in done:
                    message = "interrupted while awaiting permission"
                else:
                    logger.warning(
                        "no permission decision for %s within %.0fs%s; denying",
                        bridge.tool_name, timeout, "" if watched else " (no host attached)",
                    )
                    message = (
                        f"permission request timed out after {timeout:.0f}s "
                        "with no decision; the call was denied"
                    )
                    if not watched:
                        message += " (no one is attached to this session to answer it)"
                    if bridge.reason:
                        message += f". The CLI asked because: {bridge.reason}"
                self._running_calls.discard(str(bridge.tool_use_id))
                await self._write_control_response(
                    bridge.cli_request_id, False, bridge.input, message=message,
                )
                return
            resp: RespondPermission = fut.result()
        finally:
            interrupt_wait.cancel()
            watch.cancel()
            # The turn's reader resumes on the same stream: the side reader
            # must be gone first (a cancelled readline consumes nothing).
            await asyncio.gather(watch, return_exceptions=True)
            self._pending_permissions.pop(bridge.fluid_request_id, None)
            self._parked_permission = None
            if not fut.done() and self.on_permission_abandoned is not None:
                self.on_permission_abandoned(bridge.fluid_request_id)
        allow = resp.decision in ("allow", "allow_always")
        # An allow may carry a rewritten input (the SDK's ``updatedInput``) —
        # that is how a decider feeds data back into the tool call, e.g. the
        # answers collected for AskUserQuestion. Fall back to what the CLI asked
        # about when the responder had nothing to change.
        input = bridge.input
        if allow and resp.updated_input is not None:
            input = resp.updated_input
        suggestions: tuple[dict[str, Any], ...] = ()
        if resp.decision == "allow_always":
            self._remember_allow(bridge.tool_name, input)
            suggestions = bridge.suggestions
        message = resp.message
        if not allow:
            self._running_calls.discard(str(bridge.tool_use_id))
            if self._deny_may_carry(bridge.tool_use_id, mapper, message):
                self._batch_owed.add(bridge.tool_use_id)
        if not allow and message == STEER_SKIP_TEXT:
            self._steer_skips[bridge.tool_use_id] = message
        await self._write_control_response(
            bridge.cli_request_id, allow, input, message=message, permissions=suggestions,
        )

    async def _watch_parked_stdout(self, cli_request_id: str) -> str:
        """Read stdout while the turn's reader is parked on a permission.

        Every line goes to ``_stdout_backlog`` for the turn's reader, except a
        ``control_cancel_request`` for ``cli_request_id`` (returns
        ``"cancelled"``) and a reply to a control call someone is awaiting,
        which is routed now rather than after the click (usage snapshots stay
        queued: the turn's reader emits those). Returns ``"eof"`` when stdout
        closes, with the EOF queued too. With no process there is nothing to
        read, and it waits to be cancelled.
        """
        stdout = self._proc.stdout if self._proc is not None else None
        if stdout is None:
            await asyncio.get_running_loop().create_future()
            return "eof"  # never reached: the future is only ever cancelled

        def parse(line: bytes) -> Any:
            try:
                return json.loads(line)
            except (ValueError, UnicodeDecodeError):
                return None

        for i, line in enumerate(self._stdout_backlog):
            if parse_control_cancel(parse(line)) == cli_request_id:
                del self._stdout_backlog[i]
                return "cancelled"
        while True:
            line = await self._read_stdout_line(stdout)
            if not line:
                self._stdout_backlog.append(line)
                return "eof"
            frame = parse(line)
            if parse_control_cancel(frame) == cli_request_id:
                return "cancelled"
            if isinstance(frame, dict) and frame.get("type") == "control_response":
                reply = parse_control_response(frame)
                if reply is not None and reply.request_id not in self._pending_usage_snapshots:
                    self._resolve_control(reply)
                    continue
            self._stdout_backlog.append(line)

    async def _notify_permission_prompt(self, bridge: PermissionBridge) -> None:
        """Notification hooks, raised when the loop parks on a prompt as the
        native loop raises them; they never affect the prompt itself."""
        if self.hooks is None:
            return
        try:
            decision = await self.hooks.emit(NOTIFICATION, self._cli_hook_payload(
                {}, turn_id=self._active_turn_id, notification_type="permission_prompt",
                message=f"{bridge.tool_name} needs your permission to run",
                name=bridge.tool_name, tool_use_id=bridge.tool_use_id,
            ))
            await self._report_hook_warnings(NOTIFICATION, decision, bridge.tool_name)
        except Exception:  # noqa: BLE001 — a notification never blocks the prompt
            logger.warning("Notification hooks failed", exc_info=True)

    async def _emit_session_end(self) -> None:
        """SessionEnd hooks, once, on close: best effort, logged only (the
        event bus is on its way out), as on the native loop."""
        if self.hooks is None or self._session is None or self._session_ended:
            return
        self._session_ended = True
        try:
            decision = await self.hooks.emit(
                SESSION_END, self._cli_hook_payload({}, reason="other"),
            )
        except Exception:  # noqa: BLE001 — nothing may keep the loop from closing
            logger.warning("SessionEnd hooks failed", exc_info=True)
            return
        for message in [*decision.warnings, decision.system_message or ""]:
            if message:
                logger.warning("SessionEnd hook: %s", message)

    def _registry_spec(self, tool_name: str) -> Any | None:
        """The registry spec behind a CLI tool name, bridged prefix or not."""
        if self.registry is None:
            return None
        base = tool_name[len(_BUNDLED_PREFIX):] if tool_name.startswith(_BUNDLED_PREFIX) else tool_name
        return self.registry.get(base)

    def _remember_allow(self, tool_name: str, input: dict[str, Any]) -> None:
        """Record an ``allow_always`` answer for the rest of the session,
        scoped by the tool's own labels when the registry knows the tool."""
        spec = self._registry_spec(tool_name)
        scope = spec.scope_of(input) if spec is not None else None
        if scope is None:
            if spec is not None and spec.session_scope is not None:
                # The tool scopes its allows but could not label this call (a
                # Bash line with command substitution): recording it unscoped
                # would auto-allow every later call, so it stays one-shot, as
                # on the native leg.
                logger.info(
                    "allow_always for %s applied to this call only: the "
                    "command could not be scoped", tool_name,
                )
                return
            self._always_allowed[tool_name] = None
            return
        current = self._always_allowed.get(tool_name, set())
        if current is None:
            return
        current.update(scope)
        self._always_allowed[tool_name] = current

    def _session_allows(self, tool_name: str, input: dict[str, Any]) -> bool:
        if tool_name not in self._always_allowed:
            return False
        allowed = self._always_allowed[tool_name]
        if allowed is None:
            return True
        spec = self._registry_spec(tool_name)
        scope = spec.scope_of(input) if spec is not None else None
        return scope is not None and scope <= allowed

    async def _write_control_response(self, *args: Any, **kwargs: Any) -> None:
        await self._write_frame(self._control_response(*args, **kwargs))

    @staticmethod
    def _control_response(
        cli_request_id: str, allow: bool, input: dict[str, Any],
        *, message: str | None = None,
        permissions: tuple[dict[str, Any], ...] = (),
    ) -> dict[str, Any]:
        if allow:
            response_data: dict[str, Any] = {"behavior": "allow", "updatedInput": input}
            if permissions:
                # The CLI's own suggested rules for "always allow", handed
                # back so it stops asking about matching calls itself.
                response_data["updatedPermissions"] = list(permissions)
        else:
            # The CLI turns this message into the denied call's tool_result
            # text, so it is the only place a caller can explain the outcome to
            # the model. Generic default when the responder gave no reason.
            response_data = {"behavior": "deny", "message": message or "permission denied"}
        return {
            "type": "control_response",
            "response": {
                "subtype": "success",
                "request_id": cli_request_id,
                "response": response_data,
            },
        }

    # ─── Claude Code hooks ───────────────────────────────────────────────

    def _cli_hook_events(self) -> tuple[str, ...]:
        """CLI hook events; PreToolUse always checks output-guard readiness, and
        PreCompact always logs why Claude Code's own summarizer runs."""
        if self.hooks is not None:
            return (*_CLI_HOOK_EVENTS, _BATCH_HOOK_EVENT)
        if self._needs_policy_hook():
            return (*_POLICY_HOOK_EVENTS, "PreCompact")
        if self.compact_context is not None:
            return ("PreToolUse", *_COMPACT_HOOK_EVENTS)
        return ("PreToolUse", "PreCompact")

    def _has_deny_rules(self) -> bool:
        rules = getattr(self.permissions, "rules", None) or ()
        return any(getattr(rule, "decision", None) == "deny" for rule in rules)

    async def _initialize_cli_hooks(self) -> str:
        """Register this loop's hook callbacks with a freshly spawned CLI.

        Sends the ``initialize`` control_request the Agent SDK sends, with one
        callback per event, and reads stdout until its reply. The reply can
        trail frames that belong to the first turn (the CLI's ``init`` frame),
        so those are kept for the turn's reader, and a hook the CLI fires in
        the meantime is answered. Never raises. Returns ``"ok"``,
        ``"refused"`` or ``"timeout"``, or ``"closed"`` when the CLI already
        closed stdin or stdout: that process is dying, and the turn reports
        what is wrong with it (a rejected ``--resume`` handle exits this way,
        and the turn's retry spawns a fresh process). Also ``"closed"`` when
        a line overran the stream limit (``_stdout_desynced``), which the
        caller treats as a failed start.
        """
        assert self._proc is not None and self._proc.stdout is not None
        events = self._cli_hook_events()
        request_id = self._next_req_id()
        try:
            await self._write_frame({
                "type": "control_request",
                "request_id": request_id,
                "request": {
                    "subtype": "initialize",
                    "hooks": {
                        event: [{
                            "matcher": None,
                            "hookCallbackIds": [_HOOK_CALLBACK_PREFIX + event],
                            **({"timeout": PRE_TOOL_USE_CLI_TIMEOUT}
                               if event == "PreToolUse" else {}),
                        }]
                        for event in events
                    },
                },
            })
        except (OSError, RuntimeError):
            # The CLI already closed stdin (a rejected --resume handle does
            # that); the turn's own write meets the same error and retries.
            logger.debug("claude CLI closed stdin before initialize", exc_info=True)
            return "closed"
        loop = asyncio.get_running_loop()
        deadline = loop.time() + INITIALIZE_TIMEOUT
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                logger.warning(
                    "claude CLI did not answer initialize within %.0fs; its "
                    "hooks are not registered for this process", INITIALIZE_TIMEOUT,
                )
                return "timeout"
            try:
                line = await asyncio.wait_for(
                    self._read_stdout_line(self._proc.stdout), timeout=remaining,
                )
            except TimeoutError:
                continue
            if not line:
                return "closed"  # EOF: the turn's reader reports the closed stream
            text = line.decode(errors="replace").strip()
            try:
                frame = json.loads(text) if text else None
            except json.JSONDecodeError:
                frame = None
            if isinstance(frame, dict) and frame.get("type") == "control_response":
                reply = parse_control_response(frame)
                if reply is not None and reply.request_id == request_id:
                    if reply.ok:
                        self.cli_hooks_registered = True
                        if self.on_initialize is not None and reply.payload is not None:
                            try:
                                self.on_initialize(reply.payload)
                            except Exception:  # noqa: BLE001 - a host hook never fails the turn
                                logger.warning("on_initialize hook failed", exc_info=True)
                        return "ok"
                    logger.warning(
                        "claude CLI refused initialize (%s); its hooks are "
                        "not registered for this process", reply.error,
                    )
                    return "refused"
                if reply is not None:
                    self._resolve_control(reply)
                continue
            hook = parse_hook_callback(frame) if isinstance(frame, dict) else None
            if hook is not None:
                await self._answer_hook_request(hook)
                continue
            self._stdout_backlog.append(line)

    async def _next_stdout_line(self) -> bytes:
        """The turn reader's next line: what ``initialize`` read ahead first."""
        if self._stdout_backlog:
            return self._stdout_backlog.pop(0)
        assert self._proc is not None and self._proc.stdout is not None
        return await self._read_stdout_line(self._proc.stdout)

    async def _read_stdout_line(self, stdout: asyncio.StreamReader) -> bytes:
        """One line of the CLI's stdout; ``b""`` (end of stream) once a line
        overran ``CLI_LINE_LIMIT``.

        ``readline`` raises on such a line and leaves the rest of the frame in
        the pipe while the CLI goes on with its turn. Nothing read after it
        can be matched to a turn, so every reader sees the stream end there:
        the turn fails, and the next one runs on a fresh CLI resumed from the
        saved handle (``_stdout_desynced``).
        """
        if self._stdout_desynced:
            return b""
        try:
            line = await stdout.readline()
            if line:
                # The CLI got far enough to write: it is not refusing its
                # resume handle silently (``_silent_resume_exit``).
                self._proc_frames += 1
                self._silent_resume_exits = 0
            return line
        except ValueError:
            self._stdout_desynced = True
            logger.warning(
                "claude CLI wrote a stdout frame over the %d-byte line limit; "
                "ending this CLI process", CLI_LINE_LIMIT,
            )
            return b""

    async def _answer_hook_line(self, text: str) -> bool:
        """Answer ``text`` if it is a hook_callback control_request."""
        try:
            frame = json.loads(text)
        except json.JSONDecodeError:
            return False
        hook = parse_hook_callback(frame)
        if hook is None:
            return False
        await self._answer_hook_request(hook)
        return True

    async def _answer_hook_request(
        self, request: HookCallbackRequest, *, mapper: StreamJsonMapper | None = None,
    ) -> None:
        """Run one CLI hook through the HookBus and write the CLI's answer.

        An unknown callback id or a failure inside the forwarding answers with
        the error subtype, which the CLI treats as a failed hook and carries
        on; it never ends the turn.

        ``mapper`` is passed only by the running turn's own frame reader: a
        tool-boundary answer given there may carry waiting peer messages and
        user steers (``_peer_boundary``), receipted once the answer is written.
        A put-back part it carries counts only then too (:meth:`_acknowledge_note`).
        """
        self._reject_note(hook=True)  # an older answer that never got written
        asked_at = asyncio.get_running_loop().time()
        peers: list[AgentMessage | Steer] = []
        call = request.tool_use_id or request.input.get("tool_use_id")
        event = None
        started = False
        if request.callback_id.startswith(_HOOK_CALLBACK_PREFIX):
            event = request.callback_id[len(_HOOK_CALLBACK_PREFIX):]
        response: dict[str, Any]
        output: dict[str, Any] = {}
        try:
            if event not in _CLI_HOOK_EVENTS and event != _BATCH_HOOK_EVENT:
                raise ValueError(f"unknown hook callback: {request.callback_id!r}")
            if event == _BATCH_HOOK_EVENT:
                peers, call = self._batch_boundary(request, output, mapper)
            elif event == "PreToolUse":
                main = None if request.input.get("agent_id") else mapper
                skipped = self._skips_for_steer(call, main)
                if not skipped:
                    decided = await self._pre_tool_use_unless_cut(
                        request, main is not None and call in main.main_tool_use_ids)
                    # Checked again: the hooks may have waited on a person
                    # while the user wrote.
                    skipped = decided is None or (
                        self._skips_for_steer(call, main) and not _denies(decided))
                    output = decided or {}
                if skipped:
                    output = {"hookSpecificOutput": {
                        "hookEventName": "PreToolUse", "permissionDecision": "deny",
                        "permissionDecisionReason": STEER_SKIP_TEXT,
                    }}
                peers = self._pre_tool_use_deny_boundary(request, output, mapper)
                if skipped:
                    self._steer_skips[str(call)] = STEER_SKIP_TEXT
                elif call and not _denies(output):
                    self._started_calls.add(str(call))
                    if main is not None and call in main.main_tool_use_ids:
                        self._running_calls.add(str(call))
                        started = True
            else:
                if event in _PEER_BOUNDARY_HOOK_EVENTS and not request.input.get("agent_id"):
                    self._running_calls.discard(str(call))
                output = await self._run_cli_hook(event, request.input, request.tool_use_id)
                cut = live_cut(self)
                if cut is not None and self._running_calls:
                    # Another call of the batch still runs: this result cannot
                    # bring the message to the model before that one ends.
                    await self._interrupt_for_cut(cut)
                peers = self._peer_boundary(request, event, output, mapper, asked_at)
                await self._restoration_boundary(request, event, output, mapper, asked_at)
            response = {
                "subtype": "success",
                "request_id": request.cli_request_id,
                "response": output,
            }
        except Exception as exc:  # noqa: BLE001 — a hook never ends the turn
            logger.warning("delegated %s hook failed", event or request.callback_id, exc_info=True)
            response = {
                "subtype": "error",
                "request_id": request.cli_request_id,
                "error": str(exc) or type(exc).__name__,
            }
        if response["subtype"] != "success":  # the CLI drops a failed hook's context
            self._forget_boundary(peers)
            peers = []
        try:
            failed = await self._hand_over(
                {"type": "control_response", "response": response}, peers, call,
            )
        except asyncio.CancelledError:
            self._reject_note(hook=True)
            raise
        if failed is not None:
            logger.debug("could not answer the CLI's hook callback", exc_info=failed)
        if failed is not None or response["subtype"] != "success":
            self._reject_note(hook=True)
            return
        if started:
            await self._report_started(str(call))
        await self._acknowledge_note(hook=True)

    async def _report_started(self, call: str) -> None:
        """Say that ``call`` runs now: the CLI asks PreToolUse when it reaches
        the call, not when the model made it. Display only, so it never raises."""
        try:
            await self._emit(ToolStarted(
                session_id=self.session_id, turn_id=self._active_turn_id, tool_use_id=call))
        except Exception:  # noqa: BLE001 — a label never fails a turn
            logger.warning("could not report a started call", exc_info=True)

    async def _pre_tool_use_unless_cut(
        self, request: HookCallbackRequest, main: bool,
    ) -> dict[str, Any] | None:
        """The PreToolUse answer; None when "Send now" ended the wait for it (a
        hook can wait on a person, and the turn's reader waits with it).

        None is no decision, so the caller must deny the call. ``main`` is for a
        call known to be the main thread's: a hook that names no subagent proves
        nothing (an older CLI leaves ``agent_id`` out), and no other call's
        decision is the user's to cut short."""
        decide = asyncio.ensure_future(self._guarded_pre_tool_use(request))
        if main:
            self._pre_tool_wait = decide
        try:
            return await decide
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if not main or live_cut(self) is None or (
                task is not None and task.cancelling()
            ):
                raise
            return None
        finally:
            self._pre_tool_wait = None

    def _pre_tool_use_deny_boundary(
        self, request: HookCallbackRequest, output: dict[str, Any],
        mapper: StreamJsonMapper | None,
    ) -> list[AgentMessage | Steer]:
        """Carry waiting text on a PreToolUse DENY (see :meth:`_deny_may_carry`).

        The CLI reads ``permissionDecisionReason`` back to the model as the
        denied call's result, and shows ``additionalContext`` beside it: the
        text goes there. A deny that also ends the query carries nothing.
        """
        specific = output.get("hookSpecificOutput")
        if (
            not isinstance(specific, dict)
            or specific.get("permissionDecision") != "deny"
            or output.get("continue") is False
            or request.input.get("agent_id")
        ):
            return []
        call = request.tool_use_id or request.input.get("tool_use_id")
        if (
            mapper is None or not call
            or not self._deny_may_carry(call, mapper, specific.get("permissionDecisionReason"))
            or self._waits_for_the_batch(call)
        ):
            return []
        return self._carry_as_context("PreToolUse", output, call, mapper)

    def _missing_output_guard_denies(self) -> bool:
        policy = guard_policy.UNAVAILABLE_GUARD_POLICY
        if policy == "warn":
            return False
        if policy == "split":
            return (_version_key(self.cli_version) is None
                    or _version_at_least(self.cli_version, guard_policy.OLDEST_VERIFIED_GUARD_CLI))
        return True

    async def _report_missing_output_guard(
        self, *, blocked: bool, name: str | None = None,
    ) -> None:
        if self._tool_output_guard_reported:
            return
        self._tool_output_guard_reported = True
        message = TOOL_OUTPUT_GUARD_MESSAGE if blocked else guard_policy.UNGUARDED_WARNING
        logger.error("%s", message)
        # HookEvents are persisted, nonterminal system rows rendered in chat.
        # This warning is not a fabricated user/peer/model message.
        try:
            await self._hook_event("deny" if blocked else "warning", message, PRE_TOOL_USE, name)
        except Exception:  # noqa: BLE001 — guard reporting never ends a chat
            logger.debug("reporting tool-output guard status failed", exc_info=True)

    async def _guarded_pre_tool_use(self, request: HookCallbackRequest) -> dict[str, Any]:
        """PreToolUse, failing closed. The CLI treats a failed or late
        callback as "no opinion" and runs the call, so a hook or policy that
        raises, or has not decided within ``PRE_TOOL_USE_HOOK_BUDGET``, is
        answered with a deny carrying the reason."""
        name = str(request.input.get("tool_name") or "")
        if self._tool_output_guard_required and not self._check_tool_output_guard():
            blocked = self._missing_output_guard_denies()
            await self._report_missing_output_guard(blocked=blocked, name=name or None)
            if blocked:
                return {"hookSpecificOutput": {
                    "hookEventName": "PreToolUse", "permissionDecision": "deny",
                    "permissionDecisionReason": TOOL_OUTPUT_GUARD_MESSAGE,
                }}
        try:
            return await asyncio.wait_for(
                self._cli_pre_tool_use(request.input, request.tool_use_id),
                PRE_TOOL_USE_HOOK_BUDGET,
            )
        except asyncio.CancelledError:
            raise
        except TimeoutError as exc:
            error: BaseException = exc
            reason = f"PreToolUse hooks did not decide within {PRE_TOOL_USE_HOOK_BUDGET:.0f}s"
        except Exception as exc:  # noqa: BLE001 — answered as a deny below
            error = exc
            reason = f"PreToolUse hooks failed ({type(exc).__name__}: {exc})"
        logger.warning("denying %s: %s", name or "a tool call", reason, exc_info=error)
        try:
            await self._hook_event("deny", reason, PRE_TOOL_USE, name or None)
        except Exception:  # noqa: BLE001 — the deny still goes out
            logger.debug("reporting the PreToolUse failure failed", exc_info=True)
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": f"blocked: {reason}; the call was denied",
        }}

    async def _run_cli_hook(
        self, event: str, data: dict[str, Any], tool_use_id: str | None,
    ) -> dict[str, Any]:
        """The CLI's hook output for one ``event``, decided by the HookBus."""
        if event == "PreToolUse":
            return await self._cli_pre_tool_use(data, tool_use_id)
        if event in ("PostToolUse", "PostToolUseFailure"):
            return await self._cli_post_tool_use(event, data, tool_use_id)
        if event == "UserPromptSubmit":
            return await self._cli_prompt_submit(data)
        if event == "Stop":
            return await self._cli_stop(data)
        if event == "SubagentStop":
            return await self._cli_subagent_stop(data)
        if event == "PreCompact":
            return await self._cli_pre_compact(data)
        return await self._cli_session_start(data)

    def _cli_hook_payload(self, data: dict[str, Any], **fields: Any) -> dict[str, Any]:
        """The native loop's payload shape: fluid's session id, the transcript
        path (the CLI's own here), then the event's fields."""
        return {
            "session_id": self._session.session_id if self._session else "",
            "transcript_path": str(data.get("transcript_path") or ""),
            **fields,
        }

    async def _hook_event(
        self, level: str, message: str, hook_event: str, tool_name: str | None = None,
    ) -> None:
        if self._session is None:
            return
        await self._emit(HookEvent(
            session_id=self._session.session_id, turn_id=self._active_turn_id,
            level=level, message=message, hook_event=hook_event, tool_name=tool_name,
        ))

    async def _report_hook_warnings(
        self, hook_event: str, decision: Any, tool_name: str | None = None,
    ) -> None:
        """Hook diagnostics and ``systemMessage`` as warning HookEvents, as
        the native loop reports them."""
        messages = [*getattr(decision, "warnings", ())]
        if getattr(decision, "system_message", None):
            messages.append(decision.system_message)
        for message in messages:
            await self._hook_event("warning", message, hook_event, tool_name)

    def _remember_bridge_agent(self, tool_use_id: str, agent_id: str | None) -> None:
        # Keep background calls across turns, but bound long-lived sessions. An
        # evicted/unknown id is never treated as the main chat by the resolver.
        if len(self._bridge_agents) >= 4096 and tool_use_id not in self._bridge_agents:
            self._bridge_agents.pop(next(iter(self._bridge_agents)))
        if agent_id or tool_use_id not in self._bridge_agents:
            self._bridge_agents[tool_use_id] = agent_id

    def _track_bridge_agents(self, frame: dict[str, Any]) -> None:
        """Keep stream-json ancestry when a CLI version omits hook agent_id."""
        if frame.get("type") != "assistant":
            return
        message = frame.get("message")
        blocks = message.get("content") if isinstance(message, dict) else None
        parent = frame.get("parent_tool_use_id")
        agent = f"delegated-parent:{parent}" if isinstance(parent, str) and parent else None
        for block in blocks if isinstance(blocks, list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                tid = block.get("id")
                if isinstance(tid, str) and tid and not self._bridge_agents.get(tid):
                    self._remember_bridge_agent(tid, agent)

    def _bridge_agent_id(self, tool_use_id: str | None) -> str | None:
        """Unknown identity fails closed: only a known main call may spend a pass."""
        return self._bridge_agents.get(tool_use_id or "", "delegated:unknown")

    def _bridge_serves(self, tool_name: str) -> bool:
        """True for a call the bundled bridge serves: the bridge runs that
        call's hooks and gates it, so the CLI's hooks leave it alone."""
        return tool_name.startswith(_BUNDLED_PREFIX) and self._socket_server is not None

    @property
    def tool_calls_gated(self) -> bool:
        """Whether this CLI process asks the loop before every tool it runs.
        A host that narrows the tools mid-turn must not do so without it: the
        CLI's own tools would stay open."""
        return self.cli_hooks_registered and "PreToolUse" in self._cli_hook_events()

    def _surface_refusal(self, tool_name: str, bridged: bool, agent_id: Any) -> str | None:
        """Why the host's transient tool surface refuses this call, or None.

        The native loop swaps the tools it sends (``surface.project``). The
        CLI's tool list is fixed for the process, so calls outside the
        surface are refused here, in every permission mode.
        """
        surface = self.ctx.extra.get("primary_turn_surface")
        refuse = getattr(surface, "cli_refusal", None)
        if refuse is None:
            return None
        name = tool_name[len(_BUNDLED_PREFIX):] if bridged else tool_name
        return refuse(name, bridged=bridged, agent_id=agent_id if isinstance(agent_id, str) else None)

    async def _policy_denial(
        self, tool_name: str, tool_input: dict[str, Any], cwd: str | None = None,
        agent_id: str | None = None,
    ) -> str | None:
        """Why the deny policy refuses this call, or None.

        ``cwd`` is the CLI's working directory for this call, from the hook
        payload: its shell keeps a ``cd`` between calls, so it can differ from
        the session's. It reaches a policy that takes a ``cwd`` keyword.
        ``agent_id`` names the subagent making the call (None on the main
        thread); it reaches a policy that names an ``agent_id`` parameter.

        Fails closed: a ``tool_policy`` that raises, or returns an awaitable
        that raises, denies the call. Letting it through instead would turn
        the policy off for that call, and in Bypass mode nothing else gates
        it (a HookBus ``allow`` would even skip the CLI's own prompt).
        """
        if self.tool_policy is not None:
            try:
                # A sync policy may block on a DB read (the app's saved-rule
                # lookup), so it runs off the loop; an async policy returns
                # its coroutine from the thread and is awaited here.
                extra: dict[str, Any] = {"cwd": cwd} if _accepts_cwd(self.tool_policy) else {}
                if _names_param(self.tool_policy, "agent_id"):
                    extra["agent_id"] = agent_id
                verdict = await asyncio.to_thread(self.tool_policy, tool_name, tool_input, **extra)
                if inspect.isawaitable(verdict):
                    verdict = await verdict
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — answered as a deny
                logger.error("tool policy failed for %s; denying the call", tool_name, exc_info=True)
                return f"tool policy error ({type(exc).__name__}); call refused"
            return verdict or None
        if self.permissions is None:
            return None
        from fluid.permissions.engine import Verdict
        from fluid.permissions.rules import match_rule

        rule = match_rule(self.permissions.rules, tool_name, tool_input, cwd=self.ctx.cwd)
        if rule is None or rule.decision != "deny":
            return None
        return Verdict("deny", "rule", "", rule).deny_message()

    async def _cli_pre_tool_use(
        self, data: dict[str, Any], tool_use_id: str | None,
    ) -> dict[str, Any]:
        """PreToolUse: the HookBus first, then the deny policy; a deny from
        either wins, even over a hook's ``allow``."""
        name = str(data.get("tool_name") or "")
        raw_input = data.get("tool_input")
        tool_input: dict[str, Any] = raw_input if isinstance(raw_input, dict) else {}
        bridged = self._bridge_serves(name)
        refusal = self._surface_refusal(name, bridged, data.get("agent_id"))
        if refusal:
            return {"hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": refusal,
            }}
        if bridged:
            tid = data.get("tool_use_id") or tool_use_id
            agent = data.get("agent_id")
            # Missing hook agent_id is not proof of the main thread. Only a
            # main assistant frame establishes that; older subagent hooks may
            # omit the field entirely.
            if isinstance(tid, str) and tid and isinstance(agent, str) and agent:
                self._remember_bridge_agent(tid, agent)
            return {}
        specific: dict[str, Any] = {"hookEventName": "PreToolUse"}
        if self.hooks is not None:
            decision = await self.hooks.emit(PRE_TOOL_USE, self._cli_hook_payload(
                data, name=name, input=tool_input,
                tool_use_id=data.get("tool_use_id") or tool_use_id,
                turn_id=self._active_turn_id,
            ))
            await self._report_hook_warnings(PRE_TOOL_USE, decision, name)
            if decision.action == "deny" or decision.stop:
                reason = decision.note or ("stopped by hook" if decision.stop else "denied")
                await self._hook_event("deny", reason, PRE_TOOL_USE, name)
                output: dict[str, Any] = {"hookSpecificOutput": {
                    **specific,
                    "permissionDecision": "deny",
                    "permissionDecisionReason": f"blocked by hook: {reason}",
                }}
                if decision.stop:
                    self._hook_stop_reason = reason
                    output.update({"continue": False, "stopReason": reason})
                return output
            if decision.action == "modify" and decision.replacement_input is not None:
                tool_input = decision.replacement_input
                specific["updatedInput"] = tool_input
            if decision.permission_decision in ("allow", "ask"):
                specific["permissionDecision"] = decision.permission_decision
                if decision.note:
                    specific["permissionDecisionReason"] = decision.note
            if decision.additional_context:
                specific["additionalContext"] = defang_harness_markers(decision.additional_context)
        cli_cwd = data.get("cwd")
        agent = data.get("agent_id")
        denial = await self._policy_denial(
            name, tool_input, cli_cwd if isinstance(cli_cwd, str) and cli_cwd else None,
            agent_id=agent if isinstance(agent, str) and agent else None,
        )
        if denial is not None:
            return {"hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": denial,
            }}
        if specific.get("permissionDecision") == "allow":
            await self._hook_event(
                "info", f"hook approved {name}; permission prompt skipped", PRE_TOOL_USE, name,
            )
        return {"hookSpecificOutput": specific} if len(specific) > 1 else {}

    async def _cli_post_tool_use(
        self, event: str, data: dict[str, Any], tool_use_id: str | None,
    ) -> dict[str, Any]:
        name = str(data.get("tool_name") or "")
        if self.hooks is None or self._bridge_serves(name):
            return {}
        failed = event == "PostToolUseFailure"
        raw_input = data.get("tool_input")
        decision = await self.hooks.emit(POST_TOOL_USE, self._cli_hook_payload(
            data, name=name,
            tool_use_id=data.get("tool_use_id") or tool_use_id,
            input=raw_input if isinstance(raw_input, dict) else {},
            output=str(data.get("error") or "") if failed else _hook_text(data.get("tool_response")),
            is_error=failed, turn_id=self._active_turn_id,
        ))
        await self._report_hook_warnings(POST_TOOL_USE, decision, name)
        output: dict[str, Any] = {}
        if decision.stop:
            reason = decision.note or "stopped by hook"
            self._hook_stop_reason = reason
            await self._hook_event("warning", f"stopped by hook: {reason}", POST_TOOL_USE, name)
            output = {"continue": False, "stopReason": reason}
        elif decision.action == "deny":
            reason = decision.note or "blocked by hook"
            await self._hook_event("info", f"PostToolUse hook on {name}: {reason}", POST_TOOL_USE, name)
            output = {"decision": "block", "reason": defang_harness_markers(reason)}
        # Harness context (just-in-time memory) joins the hook's context: the
        # CLI attaches this answer's additionalContext to the call's result.
        # The output guard never sees it, and a hook may quote a file or a
        # command: its own text is defanged here, as ``hook_reminder`` does.
        context = "\n\n".join(c for c in (
            defang_harness_markers(decision.additional_context or ""),
            *(a.text for a in decision.attachments)) if c)
        if context:
            output["hookSpecificOutput"] = {"hookEventName": event, "additionalContext": context}
        for attachment in decision.attachments:
            attachment.settle(bool(attachment.text))
        return output

    async def _cli_prompt_submit(self, data: dict[str, Any]) -> dict[str, Any]:
        if self.hooks is None:
            return {}
        decision = await self.hooks.emit(TURN_START, self._cli_hook_payload(
            data, turn_id=self._active_turn_id, prompt=str(data.get("prompt") or ""),
        ))
        await self._report_hook_warnings(TURN_START, decision)
        if decision.action == "deny" or decision.stop:
            reason = decision.note or "blocked by hook"
            await self._hook_event("deny", reason, TURN_START)
            output: dict[str, Any] = {"decision": "block", "reason": reason}
            if decision.stop:
                output.update({"continue": False, "stopReason": reason})
            return output
        if decision.additional_context:
            return {"hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": defang_harness_markers(decision.additional_context),
            }}
        return {}

    async def _cli_stop(self, data: dict[str, Any]) -> dict[str, Any]:
        """Stop (TurnEnd): a deny sends the model back to work, capped per
        turn at the native loop's limit; ``continue: false`` just ends it."""
        if self.hooks is None:
            return {}
        from fluid.engine.native import MAX_STOP_HOOK_CONTINUATIONS

        decision = await self.hooks.emit(TURN_END, self._cli_hook_payload(
            data, turn_id=self._active_turn_id,
            text=str(data.get("last_assistant_message") or ""),
            stop_reason="end_turn",
            stop_hook_active=bool(data.get("stop_hook_active")),
        ))
        await self._report_hook_warnings(TURN_END, decision)
        if decision.stop:
            await self._hook_event(
                "warning", f"stopped by hook: {decision.note or 'no reason given'}", TURN_END,
            )
            return {}
        if decision.action != "deny":
            return {}
        reason = decision.note or "a Stop hook asked the model to continue"
        if self._stop_continuations >= MAX_STOP_HOOK_CONTINUATIONS:
            await self._hook_event(
                "warning",
                f"Stop hook asked to continue ({reason}) but the turn already "
                f"continued {self._stop_continuations} times; ending it",
                TURN_END,
            )
            return {}
        self._stop_continuations += 1
        await self._hook_event("info", f"Stop hook asked to continue: {reason}", TURN_END)
        return {"decision": "block", "reason": defang_harness_markers(reason)}

    async def _cli_subagent_stop(self, data: dict[str, Any]) -> dict[str, Any]:
        """SubagentStop: observational, as on the native host — the subagent
        has already finished, so a block is reported and nothing else."""
        if self.hooks is None:
            return {}
        decision = await self.hooks.emit(SUBAGENT_STOP, {
            "session_id": self._session.session_id if self._session else "",
            "turn_id": self._active_turn_id,
            "task_id": data.get("agent_id"),
            "worker_session_id": None,
            "status": "completed",
            "summary": str(data.get("last_assistant_message") or ""),
            "agent_type": data.get("agent_type"),
        })
        await self._report_hook_warnings(SUBAGENT_STOP, decision)
        if decision.action == "deny":
            logger.warning(
                "SubagentStop hook asked to block %s (%s) but the subagent had "
                "already finished", data.get("agent_id"), decision.note,
            )
        return {}

    async def _cli_pre_compact(self, data: dict[str, Any]) -> dict[str, Any]:
        """PreCompact: observational, as on the native loop. Claude Code only
        runs it for its own summarizer, and waits here for the answer, so every
        Fluid answer of the main conversation still open will never apply."""
        if not data.get("agent_id"):
            # Every summarizer run says why here, also one that never reached
            # the route (the request was too large, the mod did not load).
            reason, self._compaction_refusal = self._compaction_refusal, ""
            if self._open_txns:
                reason = (f"Fluid answered {self._open_txns[-1].compaction_id}, but Claude Code "
                          "did not apply it")
                self._open_txns.clear()
            elif not self._compaction_route:
                reason = "Fluid's compaction is off for this chat"
            elif not reason:
                reason = (f"no request reached Fluid (mod {self._claude_mod_state}); the mod "
                          "failed first or the bridge refused the request")
            logger.info("Claude Code's own summarizer is compacting (%s): %s",
                        "manual" if data.get("trigger") == "manual" else "auto", reason)
        if self.hooks is None:
            return {}
        decision = await self.hooks.emit(PRE_COMPACT, self._cli_hook_payload(
            data, turn_id=self._active_turn_id,
            trigger=str(data.get("trigger") or "auto"),
            custom_instructions=str(data.get("custom_instructions") or ""),
            tiers=[],
        ))
        await self._report_hook_warnings(PRE_COMPACT, decision)
        return {}

    async def _cli_session_start(self, data: dict[str, Any]) -> dict[str, Any]:
        """SessionStart. After a compaction (source ``compact``) the session
        ledger goes back into context first: the CLI's summary may have
        dropped it, and it is the state that must survive every compaction.
        The host's turn note (``compact_context``) follows it: a mid-turn
        compaction folds the user message that carried it into the summary.
        Only the main conversation's compaction (:meth:`_main_compaction_running`)
        gets the note; a subagent's fires the same callback and is left without."""
        source = str(data.get("source") or "startup")
        parts: list[str] = []
        # The standalone CLI owns this guidance, not embedded bare loops.
        # Deliver it as hook context (including after compaction), never as
        # user text: slash commands and journal entries must remain verbatim.
        if (
            "cli_host" in self.ctx.extra
            and "harness_state_root" not in self.ctx.extra
            and not data.get("agent_id")
        ):
            from fluid.state import scratch_prompt

            parts.append(scratch_prompt(self.ctx))
        if self._bridged_tool_name("Plan"):
            from fluid.tools.builtins.plan import reminder as plan_reminder
            plan_note = await asyncio.to_thread(plan_reminder, self.ctx)
            if plan_note:
                parts.append(plan_note.replace("Plan get", self._bridged_tool_name("Plan") + " get"))
        if source == "compact":
            ledger = self._ledger_context()
            if ledger:
                parts.append(ledger)
        hook_context = ""
        if self.hooks is not None:
            decision = await self.hooks.emit(
                SESSION_START, self._cli_hook_payload(data, source=source),
            )
            await self._report_hook_warnings(SESSION_START, decision)
            hook_context = defang_harness_markers(decision.additional_context or "")
        if source == "compact" and self._main_compaction_running() and not data.get("agent_id"):
            # Last, as it fits in what the rest of this answer leaves.
            taken = sum(utf16_len(part) + 2 for part in [*parts, hook_context] if part)
            note = await self._compact_context_note(HOOK_CONTEXT_INLINE_CHARS - taken)
            if note:
                parts.append(note)
        if hook_context:
            parts.append(hook_context)
        if not parts:
            return {}
        return {"hookSpecificOutput": {
            "hookEventName": "SessionStart", "additionalContext": "\n\n".join(parts),
        }}

    def _track_main_compaction(self, frame: dict[str, Any]) -> ContextCompacting | None:
        """Follow the main thread's ``system/status`` frames: ``compacting``
        while its compaction runs, null (with ``compact_result``) after.

        A ``compacting`` frame also makes the next ``compact_boundary`` the
        main conversation's (``_main_boundary_due``), and so does a closing
        ``compact_result: success``: when the mod answers an automatic
        compaction, Claude Code 2.1.312 skips the step that prints
        ``compacting`` and prints only the closing status, then the boundary
        (docs/internal/claude-code-compaction-protocol.md). A compaction that
        ends in anything but success has no boundary coming, so it clears it.
        A ``skipped:`` close is a no-op only for the bridge's fixed
        ``NOTHING_TO_COMPACT`` reason. Other skips (bridge, archive or recall
        failures) keep their error, even though the CLI leaves context as it is.

        Returns the progress event a turn's reader publishes (session and turn
        ids left for it to fill in): ``active`` when the compaction starts,
        inactive (with ``error`` on a failure) when it stops. None for every
        other frame, and for a status frame that changes nothing."""
        if not (
            frame.get("type") == "system" and frame.get("subtype") == "status"
            and not frame.get("parent_tool_use_id")
        ):
            return None
        was_compacting = self._main_compacting
        self._main_compacting = frame.get("status") == "compacting"
        trigger = "manual" if self._turn_compact_requested else "auto"
        if self._main_compacting:
            self._main_boundary_due = True
            if was_compacting:
                return None
            # A SessionStart hook can complete after its boundary. Any such
            # late credit belongs to that cycle, not this new status interval.
            self._compaction_context_restored = False
            return ContextCompacting(
                session_id="", turn_id=None, active=True, trigger=trigger,
            )
        error = ""
        result = frame.get("compact_result")
        reported = str(frame.get("compact_error") or "").strip()
        if result == "success":
            self._main_boundary_due = True
        elif result is not None:
            self._main_boundary_due = False
            self._unanswered_compaction_id = ""
            self._compact_noop = (
                reported.startswith(COMPACT_SKIPPED_PREFIX)
                and reported[len(COMPACT_SKIPPED_PREFIX):].strip() == NOTHING_TO_COMPACT
            )
            if not self._compact_noop:
                error = reported or "the compaction failed"
                self._turn_compact_error = error
        if not was_compacting and not error:
            return None  # nothing was shown as running: nothing to close
        return ContextCompacting(
            session_id="", turn_id=None, active=False, trigger=trigger, error=error,
        )

    def _take_main_boundary(self, frame: dict[str, Any]) -> bool:
        """True when this ``compact_boundary`` is the main conversation's.

        The CLI sends a status frame for the main thread's compaction
        (``compacting`` before, or only the closing ``compact_result``, see
        :meth:`_track_main_compaction`) and none for a subagent's (2.1.289,
        as for the SessionStart note above). A boundary whose
        ``logical_parent_uuid`` names a row of an open Fluid answer is the
        main thread's too: the mod only ever posts the main conversation. A
        frame naming a parent tool call is a subagent's whatever came before.
        Consumes the pending boundary.
        """
        main = not frame.get("parent_tool_use_id") and (
            self._main_boundary_due or self._main_compacting
            or self._names_open_answer(frame)
        )
        if main:
            self._main_boundary_due = False
            self._context_restore_pending = not self._compaction_context_restored
            # Consume credit with its boundary, not with a future status. A
            # later boundary must not inherit a previous cycle's put-back.
            self._compaction_context_restored = False
        return main

    def _main_compaction_running(self) -> bool:
        """The main conversation is compacting: its ``compacting`` status, or
        a Fluid answer the mod is applying right now. When the mod answers an
        automatic compaction, Claude Code 2.1.312 prints no ``compacting``
        status, yet fires SessionStart(compact) before the closing status
        (docs/internal/claude-code-compaction-protocol.md). The mod only
        compacts the main conversation, and applies an answer at once or not
        at all."""
        return self._main_compacting or self._latest_compaction_answer() is not None

    def _latest_compaction_answer(self) -> _CompactionTxn | None:
        """Only the latest, still-recent answer can identify the main chat.

        Older answers remain available to bind an explicitly main boundary to
        its checkpoint, but cannot claim a subagent's hook or bare boundary.
        """
        txns = self._open_txns
        if txns and time.monotonic() - txns[-1].answered <= MOD_COMPACT_WAIT_S:
            return txns[-1]
        return None

    def _names_open_answer(self, frame: dict[str, Any]) -> bool:
        """Whether the boundary names the latest, still-recent Fluid answer."""
        parent = frame.get("logical_parent_uuid")
        txn = self._latest_compaction_answer()
        return isinstance(parent, str) and bool(parent) and txn is not None and bool(txn.names(parent))

    async def _keep_between_turn_compaction_line(self, text: str) -> bool:
        """:meth:`_keep_between_turn_compaction` for a raw stdout line."""
        if "compact" not in text:  # cheap: most lines are not about compaction
            return False
        try:
            frame = json.loads(text)
        except ValueError:
            return False
        return isinstance(frame, dict) and await self._keep_between_turn_compaction(frame)

    async def _keep_between_turn_compaction(self, frame: dict[str, Any]) -> bool:
        """Handle a frame read with no turn reading stdout, if it is part of a
        compaction; True when it was a ``compact_boundary``.

        An idle compaction between turns would otherwise be discarded with
        the other stale frames, and the chat would never learn of it. The
        main conversation's boundary is published as the same
        ``ContextCompaction`` a turn's reader would publish (the host picks
        it up with the next turn's events); a subagent's is dropped. Its
        progress (``ContextCompacting``) is published the same way, so a
        compaction the next turn's drain waits on shows while it runs.
        """
        progress = self._track_main_compaction(frame)
        if progress is not None and self._session is not None:
            try:
                await self._emit(replace(
                    progress, session_id=self._session.session_id,
                    turn_id=self._active_turn_id,
                ))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — progress never fails the next turn
                logger.debug("could not publish between-turn compaction progress", exc_info=True)
        if not is_compact_boundary(frame):
            return False
        if not self._take_main_boundary(frame):
            logger.info("a subagent's compaction boundary between turns; not reported")
            return True
        if self._session is None:
            return True  # nothing to attach it to; not reachable with a CLI running
        try:
            event = await self._with_compaction_summary(compaction_from_boundary(
                frame, session_id=self._session.session_id, turn_id=self._active_turn_id,
            ), frame, None)
            await self._emit(event)
            await self._emit_compaction_checkpoint(event)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — a notice never fails the next turn
            logger.warning("could not keep a between-turn compaction boundary", exc_info=True)
            return True
        logger.info("kept a compaction boundary the CLI wrote between turns")
        return True

    async def _with_compaction_summary(
        self, event: ContextCompaction, frame: dict[str, Any], node_id: str | None,
    ) -> ContextCompaction:
        """``event`` with the CLI's summary, the node it compacted after and
        its compaction id.

        ``node_id`` is the last node of the turn when the boundary arrived (None
        between turns). Both are what a re-seed on another worker needs to
        rebuild the compacted context (see ``ContextCompaction.summary``). The
        id is the applied bridge answer's (:meth:`_bind_compaction`), so the
        checkpoint written next pairs with this event by id.
        Never raises: a summary that cannot be read leaves the field empty.
        """
        summary = await self._read_compaction_summary(frame)
        compaction_id = self._bind_compaction(frame, summary)
        if self._instructions_due:
            self._instructions_due = False
            await self._owe_instructions(compaction_id)
        return replace(
            event, node_id=node_id if node_id is not None else event.node_id,
            summary=summary, compaction_id=compaction_id,
        )

    async def _read_compaction_summary(self, frame: dict[str, Any]) -> str:
        """The summary the CLI wrote for the compaction ``frame`` reports.

        Read from the CLI's transcript, retried for up to
        ``COMPACTION_SUMMARY_ATTEMPTS * COMPACTION_SUMMARY_INTERVAL`` seconds in
        case the frame beat the file write. "" when it cannot be read.

        A Fluid answer the mod is applying has no summary to wait for, so that
        case reads once and says nothing: a summary found still means the
        summarizer stood in after all. A summarizer boundary with no preserved
        rows whose summary is not written yet is then taken for the answer, and
        its checkpoint holds the answer's rows, which are valid context.
        """
        settled = (self._latest_compaction_answer() is not None
                   and not _summarizer_boundary(frame))
        frame_sid = frame.get("session_id")
        cli_session_id = (
            (frame_sid if isinstance(frame_sid, str) and frame_sid else None)
            or getattr(self, "_surface_cli_session_id", None)
            or self.cli_session_id
        )
        if not cli_session_id:
            return ""
        boundary_uuid = frame.get("uuid") if isinstance(frame.get("uuid"), str) else None
        try:
            config_dir = self._child_env().get("CLAUDE_CONFIG_DIR") or os.path.join(
                os.path.expanduser("~"), ".claude",
            )
        except Exception:  # noqa: BLE001 — a summary never fails a turn
            logger.debug("no config dir for the compaction summary", exc_info=True)
            return ""
        for attempt in range(COMPACTION_SUMMARY_ATTEMPTS):
            try:
                summary = await asyncio.to_thread(
                    _find_compaction_summary, config_dir, cli_session_id, boundary_uuid,
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.debug("reading the compaction summary failed", exc_info=True)
                return ""
            if summary is None:
                return ""  # no transcript here: nothing will appear
            if summary:
                return summary
            if settled:
                return ""
            if attempt + 1 < COMPACTION_SUMMARY_ATTEMPTS:
                await asyncio.sleep(COMPACTION_SUMMARY_INTERVAL)
        logger.warning(
            "claude CLI session %s compacted but its summary was not in its "
            "transcript; a re-seed on another worker would replay the whole "
            "conversation", cli_session_id,
        )
        return ""

    async def _report_skipped_compaction(
        self, sid: str, turn_id: str, mapper: StreamJsonMapper,
    ) -> None:
        """A ``/compact`` turn ended without a compaction: say why.

        Published as a ``compaction_failed`` diagnostic before the turn's
        terminal event. The reason is the CLI's ``compact_error``, else the
        result text (the command's own output, e.g. "Not enough messages to
        compact."), else a plain statement that no compaction was reported.
        """
        if not self._turn_compact_requested or self._turn_compactions:
            return
        if self._compact_noop:
            # Fluid had nothing more to reclaim: an honest no-op, not a failure.
            reason = NOTHING_TO_COMPACT
            data: dict[str, Any] = {"nothing_to_compact": True}
            logger.info("/compact left the session as it is: nothing more to compact")
        else:
            reason = (
                self._turn_compact_error
                or mapper.result_text
                or "Claude Code finished the /compact turn without reporting a compaction"
            )
            data = {
                "compact_error": self._turn_compact_error,
                "result": mapper.result_text or None,
            }
            logger.warning("/compact did not compact the session: %s", reason)
        try:
            await self._emit(DelegatedDiagnostic(
                session_id=sid, turn_id=turn_id, kind="compaction_failed",
                message=reason, data=data,
            ))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — the log line already said it
            logger.debug("could not publish the compaction failure", exc_info=True)

    async def _compact_context_note(
        self, room: int = HOOK_CONTEXT_INLINE_CHARS,
    ) -> str | None:
        """The first part of what goes back after a compaction, or None.

        What goes back is the host's note (``compact_context``) and whatever the
        agent was told that the compacted conversation no longer shows
        (:meth:`_instructions_section`). Its sections are queued by priority in
        ``COMPACT_CONTEXT_MAX_CHARS`` (:class:`RestorationQueue`, a plain string
        is one cuttable section) and this answer carries as many as fit ``room``.
        The rest go out at the main thread's next tool results
        (:meth:`_restoration_boundary`) or on the next turn's tail
        (:meth:`_finish_restoration`). A section is credited only when all of it
        went out. The provider gets ``COMPACT_CONTEXT_TIMEOUT``, and one that
        overruns is left to finish: its sections join the queue when ready. What
        went out is logged, kept in ``last_restoration`` and recorded as a
        ``compaction_restoration`` diagnostic per part, each once the answer
        carrying it is written (#755).

        An open Fluid answer says what the compacted conversation should show,
        not that it does: the boundary settles that (:meth:`_bind_compaction`), and
        if it did not apply, what the note left out goes back then. The note names
        this id to the boundary either way.
        """
        txns = self._open_txns
        if txns:
            compaction_id = txns[-1].compaction_id
        else:
            compaction_id = self._unanswered_compaction_id or new_id("cmp")
        self._unanswered_compaction_id = compaction_id
        self._note_trusted_answer = bool(txns)
        if self._restoration_late is not None:
            self._restoration_late.cancel()  # for the compaction this one replaces
            self._restoration_late = None
        queue = RestorationQueue(compaction_id, COMPACT_CONTEXT_MAX_CHARS)
        self._restoration = queue
        nodes = await self._path_nodes()
        # The short tools note first: a long instructions section of the same
        # rank must not push it past the first answer.
        own = [
            self._unloaded_tools_section(nodes) if txns else None,
            await self._instructions_section(txns[-1] if txns else None, nodes),
        ]
        if any(own):
            queue.add([section for section in own if section is not None])
        late = False
        provider = self.compact_context
        if provider is not None:
            task = asyncio.ensure_future(provider())
            try:
                done, _ = await asyncio.wait({task}, timeout=COMPACT_CONTEXT_TIMEOUT)
            except asyncio.CancelledError:
                task.cancel()
                raise
            if done:
                self._queue_provided(queue, task)
            else:
                late = True
                self._restoration_late = task
                logger.warning(
                    "the compaction note was not ready within %.0fs; it follows when it is",
                    COMPACT_CONTEXT_TIMEOUT,
                )
        text = queue.take(max(0, room))
        if not queue.receipts() and not late:
            self._restoration = None
            return None
        self._staged_note = _StagedNote(queue, text, late=late, session_start=True)
        return text or None

    def _take_staged_note(self, hook: bool) -> _StagedNote | None:
        """The stage a write settles. A hook answer never settles a turn's tail."""
        staged = self._staged_note
        if staged is None or (hook and staged.turn is not None):
            return None
        self._staged_note = None
        return staged

    async def _acknowledge_note(self, *, hook: bool = False) -> None:
        """The write carrying the staged note succeeded: now it counts."""
        staged = self._take_staged_note(hook)
        if staged is None or staged.queue is None:
            return
        staged.queue.acknowledge()
        complete = await self._report_restoration(
            staged.queue, staged.text, late=staged.late, final=staged.turn is not None,
        )
        if staged.session_start:
            self._compaction_context_restored = complete
        if staged.turn is not None and self._restoration is staged.queue:
            self._restoration = None

    def _reject_note(self, *, hook: bool = False) -> None:
        """The staged note never reached the CLI: none of it counts. Its text is
        offered again at the next tool result or turn. A CLI whose stdin closed is
        gone, so a compaction it ran may not have been seen to its boundary: the
        next turn checks what is missing."""
        staged = self._take_staged_note(hook)
        if staged is None:
            return
        if staged.queue is not None:
            logger.warning("the put-back for compaction %s was not written; it stays queued",
                           staged.queue.compaction_id)
            staged.queue.rollback()
            self._restoration = self._restoration or staged.queue
            self._compaction_context_restored = False
        self._context_restore_pending = True

    async def _owe_instructions(self, compaction_id: str) -> None:
        """Queue all the agent was told, again: the note trusted a Fluid answer
        that did not apply, so what it left out is in no context (#996). Reaches
        the model like any other unfinished part, in the same bounded section."""
        instructions = await self._instructions_section(None)
        if instructions is None:
            return
        queue = self._restoration
        if queue is None:
            queue = self._restoration = RestorationQueue(compaction_id, COMPACT_CONTEXT_MAX_CHARS)
        queue.drop(instructions.name)  # what it had not sent is free again
        queue.add([instructions])  # ahead of memory and the record, within the total
        queue.settled = False
        self._compaction_context_restored = False

    @staticmethod
    def _queue_provided(queue: RestorationQueue, task: asyncio.Future[Any]) -> None:
        """Queue the sections a finished provider call gave, if it did."""
        try:
            queue.add(as_sections(task.result()))
        except asyncio.CancelledError:
            logger.debug("the compaction note was cancelled")
        except Exception:  # noqa: BLE001 — a reminder never fails a hook
            logger.warning("the compaction note failed; skipped", exc_info=True)

    async def _report_restoration(
        self, queue: RestorationQueue, text: str, *, late: bool = False, final: bool = False,
    ) -> bool:
        """Record where each section stands; True, and the put-back is over,
        when the last of them went out whole. ``final``: this was the turn's
        tail, the last write that carries any of it.

        A put-back larger than one hook answer goes out in parts by design
        (memory alone is often bigger than ``HOOK_CONTEXT_INLINE_CHARS``), so a
        part with more queued, or with a late note still to come, is logged at
        info. It is a warning only when nothing more follows (a section cut at
        the bound, or the tail itself left some): what did not go out is not
        put back."""
        receipts = queue.receipts()
        complete = queue.complete and not late
        record = {
            "compaction_id": queue.compaction_id,
            "complete": complete,
            "sections": [r.to_dict() for r in receipts],
            **({"provider": "late"} if late else {}),
        }
        self.last_restoration = record
        summary = ", ".join(f"{r.name}={r.status}" for r in receipts)
        if complete:
            logger.info("put back after the compaction (%d units): %s", utf16_len(text), summary)
        elif final or not (queue.waiting or late):
            logger.warning("put back after the compaction incomplete, nothing more follows "
                           "(%d units): %s", utf16_len(text), summary)
        else:
            logger.info("put back after the compaction only in part (%d units this time, "
                        "%d limit): %s; the rest follows", utf16_len(text),
                        HOOK_CONTEXT_INLINE_CHARS, summary)
        await self._record_restoration(record)
        queue.settled = not queue.waiting and not late
        if complete:
            self._context_restore_pending = False
            if self._restoration is queue:
                self._restoration = None
        # Otherwise nothing is credited: the boundary leaves the put-back
        # pending for the next turn's tail.
        return complete

    async def _restoration_boundary(
        self, request: HookCallbackRequest, event: str | None, output: dict[str, Any],
        mapper: StreamJsonMapper | None, asked_at: float,
    ) -> None:
        """Carry the next part of an unfinished put-back on this tool result.

        Long single-turn work has no next turn to put it back on. Same guards as
        :meth:`_peer_boundary`, and each part is smaller than what is left, so
        this always ends and never adds more than the one note.
        """
        queue = self._restoration
        if queue is None or mapper is None or event not in _PEER_BOUNDARY_HOOK_EVENTS:
            return
        if (
            not self._peer_admission_open
            or self._interrupted.is_set()
            or self._hook_stop_reason is not None
            or output.get("continue") is False
            or mapper.turn_id != self._active_turn_id
            or request.input.get("agent_id")
        ):
            return
        tool_use_id = request.tool_use_id or request.input.get("tool_use_id")
        if not tool_use_id or tool_use_id not in mapper.main_tool_use_ids:
            return
        if asyncio.get_running_loop().time() - asked_at > PEER_BOUNDARY_HOOK_BUDGET:
            return
        late = self._restoration_late
        if late is not None and late.done():
            self._restoration_late = None
            self._queue_provided(queue, late)
            late = None
            queue.settled = False
        if not queue.waiting:
            if late is None and not queue.settled:
                await self._report_restoration(queue, "")
            return
        specific = output.get("hookSpecificOutput")
        if not isinstance(specific, dict):
            specific = {"hookEventName": event}
            output["hookSpecificOutput"] = specific
        existing = specific.get("additionalContext") or ""
        taken = utf16_len(existing) + 2 if existing else 0
        part = queue.take(HOOK_CONTEXT_INLINE_CHARS - taken)
        if not part:
            return
        specific["additionalContext"] = f"{existing}\n\n{part}" if existing else part
        self._staged_note = _StagedNote(queue, part, late=late is not None)

    async def _finish_restoration(self, turn_text: str = "") -> str:
        """What the next turn's tail must carry of an unfinished put-back, staged
        for that turn's write. ``turn_text`` is what the turn already carries."""
        queue = self._restoration
        if queue is None:
            return ""
        late, self._restoration_late = self._restoration_late, None
        if late is not None:
            if late.done():
                self._queue_provided(queue, late)
            else:
                late.cancel()
        text = queue.finish(COMPACT_CONTEXT_MAX_CHARS, turn_text)
        self._staged_note = _StagedNote(queue, text)
        return text

    async def _host_turns(self, session_id: str) -> frozenset[str]:
        """The nodes of the turns the host started, by what each
        ``TurnStarted`` recorded (:func:`host_started`). The first event that names a node decides. On
        a failed read every turn counts as a person's."""
        host: dict[str, bool] = {}
        try:
            async for event in iter_events_of_class(self.store, session_id, 0, (TurnStarted,)):
                host.setdefault(event.node_id, host_started(event.source, event.automatic))
        except Exception as exc:  # noqa: BLE001 — never worth a refused compaction
            logger.warning("could not read what started the turns: %s", type(exc).__name__)
            return frozenset()
        return frozenset(node for node, started in host.items() if started)

    async def _path_nodes(self) -> list[SessionNode]:
        """The session's stored path, or [] when it cannot be read. Never raises."""
        if self._session is None:
            return []
        try:
            return await self.store.load_path(self._session.session_id)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.warning("could not read the path for the put-back", exc_info=True)
            return []

    def _unloaded_tools_section(self, nodes: list[SessionNode]) -> RestorationSection | None:
        """The deferred tools a Fluid answer leaves unloaded, as a section.

        Claude Code keeps a deferred tool's schema loaded while a ToolSearch
        result that loaded it is in the conversation. Its own summarizer carries
        the list across the boundary (``pre_compact_discovered_tools``); a
        compaction the mod answered does not, and the rows it replays carry
        text only, so even a ToolSearch row kept with its handle comes back
        empty (CLI 2.1.335, ``test_delegated_post_compaction_tools``). So every
        tool loaded since the previous Fluid answer is named, with the one call
        that loads them again. Tools the bridge always loads are left out. The
        mark moves past these loads only once the note went out whole, so a
        note a later compaction replaces names them again.
        """
        since = self.__dict__.get("_tools_note_through")
        through = nodes[-1].node_id if nodes else since

        def delivered() -> None:
            self._tools_note_through = through

        deferred = self.bridge_deferred
        names = sorted({
            name for found in tools_loaded_by_search(nodes, since).values() for name in found
            if not (name.startswith(_BUNDLED_PREFIX)
                    and (deferred is None or not deferred(name[len(_BUNDLED_PREFIX):])))
        })
        if not names:
            delivered()  # nothing to name: no load before here can be missed
            return None
        return RestorationSection(
            name="tools", priority=0, on_delivered=delivered,
            text=UNLOADED_TOOLS_NOTE.format(names=", ".join(names), select=",".join(names)),
        )

    async def _instructions_section(
        self, answer: _CompactionTxn | None, nodes: list[SessionNode] | None = None,
    ) -> RestorationSection | None:
        """What the agent was told that the compacted conversation may not show
        (#996), as a section, or None when it all still shows.

        The session's opening request (its brief) and the messages delivered to
        it, from the stored path and what this leg delivered. With a Fluid answer
        only what that answer no longer shows repeats: not its text, nor on a row
        that keeps its handle. Claude Code's summarizer may paraphrase anything,
        so with no answer it all repeats. It is the same bounded text each time,
        so it never accumulates. Never raises: a put-back never fails a hook.
        ``nodes`` is the stored path, read here when not given.
        """
        if self._session is None:
            return None
        if nodes is None:
            nodes = await self._path_nodes()
        shown, kept = answer.shows() if answer is not None else ("", set())

        brief, told = told_on_path(nodes)
        told = merge_told(told, self._delivered)
        text = render_told(
            brief if brief and (answer is None or flat_text(brief) not in shown) else "",
            [item.render(dated=True) for item in told] if answer is None else still_missing(told, shown, kept, dated=True),
            brief_at=nodes[0].ts if nodes else None,
        )
        if text is None:
            return None
        return RestorationSection(name="instructions", text=text, priority=0, cuttable=True)

    async def _record_restoration(self, record: dict[str, Any]) -> None:
        """Persist what a SessionStart(compact) put back, for audits. Never raises."""
        if self._session is None:
            return
        try:
            await self._emit(DelegatedDiagnostic(
                session_id=self._session.session_id, turn_id=self._active_turn_id,
                kind="compaction_restoration",
                message="complete" if record["complete"] else "partial",
                data=record,
            ))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — the log line already said it
            logger.debug("could not record the compaction restoration", exc_info=True)

    def _ledger_context(self) -> str | None:
        """The session ledger in the native loop's reminder form, or None.

        The ledger file exists only if something wrote it: a native-leg turn
        of this session, or the Ledger tool served through the bundled
        bridge. The reminder names that tool by its bridged name when the
        bridge serves it, and otherwise says the ledger is read-only here.
        """
        from fluid.tools.builtins.ledger import read_ledger, render_ledger_reminder

        try:
            text = read_ledger(self.ctx, self._session.session_id if self._session else None)
        except Exception:  # noqa: BLE001 — a reminder never fails a hook
            logger.debug("reading the session ledger failed", exc_info=True)
            return None
        if not text:
            return None
        return render_ledger_reminder(text, tool_name=self._bridged_tool_name("Ledger"))

    def _bridged_tool_name(self, name: str) -> str | None:
        """The name the CLI's model calls a registry tool by, or None when
        the bundled bridge does not serve it."""
        if self.registry is None or self._socket_server is None:
            return None
        spec = self.registry.get(name)
        if spec is None or spec.source not in ("inproc", "builtin"):
            return None
        if not self._bridge_tool_permitted(name):
            return None
        return _BUNDLED_PREFIX + name

    # ─── control frames ──────────────────────────────────────────────────

    def _next_req_id(self) -> str:
        self._req_counter += 1
        return f"req_{self._req_counter}_{os.urandom(4).hex()}"

    async def _send_control(self, request: dict[str, Any]) -> None:
        """Fire-and-forget control_request (set_model, interrupt, …)."""
        if self._proc is None or self._proc.returncode is not None:
            return
        await self._write_frame({
            "type": "control_request",
            "request_id": self._next_req_id(),
            "request": request,
        })

    def _route_control_response(self, text: str) -> bool:
        """Resolve a raw stdout line if it is a control_response; else False.

        Used by every stdout consumer that is not the turn's frame mapper (the
        stale-frame drain, the between-turns control pump), so a reply can never
        be discarded by whichever reader happens to see it first.
        """
        try:
            frame = json.loads(text)
        except json.JSONDecodeError:
            return False
        if not isinstance(frame, dict) or frame.get("type") != "control_response":
            return False
        reply = parse_control_response(frame)
        if reply is not None:
            self._resolve_control(reply)
        return True

    def _resolve_control(self, reply: ControlReply) -> None:
        """Hand a control_response to whoever is awaiting that request_id.

        Replies nobody is waiting for (a timed-out caller, a request from a
        previous engine object sharing the CLI process) are dropped.
        """
        fut = self._pending_controls.get(reply.request_id)
        if fut is not None and not fut.done():
            on_ack = self._control_acks.pop(reply.request_id, None)
            if reply.ok and on_ack is not None:
                on_ack()
            fut.set_result(reply)

    async def _apply_setting(
        self, request: dict[str, Any], *, stop_carries_over: bool = True,
        on_ack: Callable[[int], None] | None = None,
    ) -> None:
        """Send a ``set_model`` / ``set_permission_mode`` control_request and
        wait for the CLI's acknowledgement.

        The CLI answers every control_request with a control_response (success,
        or error with a reason), so the caller records the new value only once
        it is acknowledged: a refused or unanswered switch raises
        ``RuntimeError`` and the old value stays, and the host's next turn with
        the same value tries again instead of skipping a switch that never
        happened. With no CLI running the value just applies to the next spawn
        (its ``--model`` / ``--permission-mode`` argv), as before.

        ``stop_carries_over=False`` is for a switch made inside a running turn
        (the safety-check retry): a Stop then ends that turn, not the next.

        ``on_ack`` runs once if the value is accepted, as the reply is read: a
        turn's result can be the very next frame, read before this caller wakes.
        It gets the request's position on stdin (:meth:`_stdin_mark`).
        """
        if self._proc is None or self._proc.returncode is not None:
            if on_ack is not None:
                on_ack(self._stdin_mark())
            return
        subtype = request.get("subtype")
        # A Stop landing while the switch is unanswered ends the wait at once
        # (the old value stays, as for silence): the user asked for the loop to
        # stop, not to sit out the acknowledgement deadline.
        stop = asyncio.ensure_future(self._stop_pulse.wait())
        roundtrip = asyncio.ensure_future(
            self._control_roundtrip(request, CONTROL_TIMEOUT, on_ack=on_ack),
        )
        try:
            await asyncio.wait({roundtrip, stop}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stop.cancel()
            if not roundtrip.done():
                roundtrip.cancel()
            await asyncio.gather(roundtrip, stop, return_exceptions=True)
        if roundtrip.cancelled():
            # The frame already reached the CLI, which may apply it: the value
            # is unknown until the next turn re-sends the recorded one. The
            # Stop is also meant for the turn this switch was preparing.
            self._unconfirmed_settings.add(str(subtype))
            if stop_carries_over:
                self._stop_carryover_until = asyncio.get_running_loop().time() + _STOP_CARRYOVER
            raise RuntimeError(f"stopped before the Claude CLI acknowledged {subtype}")
        try:
            reply = roundtrip.result()
        except TimeoutError:
            self._unconfirmed_settings.add(str(subtype))
            raise RuntimeError(
                f"the Claude CLI did not acknowledge {subtype} within {CONTROL_TIMEOUT:.0f} s"
            ) from None
        if not reply.ok:
            raise RuntimeError(f"the Claude CLI refused {subtype}: {reply.error or 'no reason given'}")
        self._unconfirmed_settings.discard(str(subtype))

    async def _control_roundtrip(
        self, request: dict[str, Any], timeout: float, *,
        on_ack: Callable[[int], None] | None = None,
    ) -> ControlReply:
        """Write a control_request and wait for its reply (TimeoutError when
        none arrives). The pending entry is removed on every path, so a late
        reply simply finds nothing to resolve."""
        request_id = self._next_req_id()
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending_controls[request_id] = fut
        if on_ack is not None:
            self._control_acks[request_id] = partial(on_ack, self._stdin_mark())
        try:
            await self._write_frame({
                "type": "control_request",
                "request_id": request_id,
                "request": request,
            })
            await self._await_control_reply(fut, timeout)
            return fut.result()
        finally:
            self._pending_controls.pop(request_id, None)
            self._control_acks.pop(request_id, None)

    async def _request_control(
        self, request: dict[str, Any], *, timeout: float = CONTROL_TIMEOUT,
    ) -> dict[str, Any] | None:
        """Send a control_request and await its control_response.

        Returns the reply's payload dict, or None when the CLI is not running,
        answered with the error subtype, or did not answer within ``timeout``.
        """
        if self._proc is None or self._proc.returncode is not None:
            return None
        try:
            reply = await self._control_roundtrip(request, timeout)
        except TimeoutError:
            logger.debug("control_request %r timed out", request.get("subtype"))
            return None
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("control_request %r failed", request.get("subtype"), exc_info=True)
            return None
        if not reply.ok:
            logger.debug("control_request %r errored: %s", request.get("subtype"), reply.error)
            return None
        return reply.payload

    def _turn_is_active(self) -> bool:
        """True from the moment a turn task is created until it finishes.

        Deliberately keyed on the task, not on the user frame having been
        written: ``submit()`` creates the task before ``_run_turn`` writes
        anything, so this flips at the earliest instant a turn can exist.
        """
        return self._turn_task is not None and not self._turn_task.done()

    async def _await_control_reply(self, fut: asyncio.Future, timeout: float) -> None:
        """Wait for ``fut``, pumping stdout ourselves when nobody else is.

        Exactly one reader may consume the CLI's stdout. During a turn that is
        the turn's frame reader (which routes control replies through
        ``_resolve_control``), so here we only wait. Between turns nothing is
        reading, so this pumps lines itself under ``_stdout_lock`` and discards
        anything that is not the reply — matching ``_discard_stale_stdout``:
        frames arriving with no turn active are stale by construction.

        The two modes are not a one-time choice. A turn can start while we are
        pumping, and the pump then *yields*: it drops out of its read loop and
        releases the lock so the turn's own reader can take over (which is also
        what delivers our reply, via ``mapped.control_reply``). Without that,
        the pump would hold stdout for the rest of the deadline and the turn —
        which blocks on ``_stdout_lock`` before it can write its user frame —
        would stall for up to ``CONTROL_TIMEOUT`` behind a snapshot query.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while not fut.done():
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError
            if self._turn_is_active() or self._stdout_lock.locked():
                # Someone else owns stdout; poll so a turn ending mid-wait hands
                # the pump back to us before the deadline.
                await asyncio.wait({fut}, timeout=min(_CONTROL_POLL, remaining))
                continue
            async with self._stdout_lock:
                outcome = await self._pump_control_stdout(fut, deadline)
            if outcome is _PumpOutcome.EOF and not fut.done():
                # stdout hit EOF: the CLI is gone and no reply is coming — stop
                # rather than spinning on a closed stream until the deadline.
                raise TimeoutError
            # REPLY / DEADLINE / YIELDED all fall back to the loop head, which
            # re-derives the state: reply → exit, deadline → TimeoutError,
            # yielded → poll while the turn's reader owns stdout.
        if not fut.done():
            raise TimeoutError

    async def _pump_control_stdout(
        self, fut: asyncio.Future, deadline: float,
    ) -> _PumpOutcome:
        """Read frames until the reply lands, a turn wants stdout, or time is up.

        Each read is capped at ``_CONTROL_POLL`` rather than the whole remaining
        budget: the turn-active check below only helps if the loop actually
        comes back around to it, and a bare ``readline`` would otherwise sit
        blocked until the deadline. Cancelling ``readline`` on timeout consumes
        nothing — ``readuntil`` only takes from the buffer when it returns a
        complete line (same guarantee ``_discard_stale_stdout`` relies on).
        """
        assert self._proc is not None and self._proc.stdout is not None
        loop = asyncio.get_running_loop()
        while not fut.done():
            if self._turn_is_active():
                # Checked *before* the read on purpose: stopping here means we
                # never hold a frame we cannot classify. Anything already read
                # was read while no turn existed — and a turn cannot make the
                # CLI emit until it writes its user frame, which it cannot do
                # until we release this lock — so nothing in flight belongs to
                # it (see the stdout-ownership note in the module docstring).
                return _PumpOutcome.YIELDED
            remaining = deadline - loop.time()
            if remaining <= 0:
                return _PumpOutcome.DEADLINE
            try:
                line = await asyncio.wait_for(
                    self._read_stdout_line(self._proc.stdout), timeout=min(remaining, _CONTROL_POLL),
                )
            except TimeoutError:
                continue  # nothing to read yet — re-check turn/deadline
            if not line:  # EOF — the CLI is gone; no reply is coming
                return _PumpOutcome.EOF
            text = line.decode(errors="replace").strip()
            if not text:
                continue
            if self._route_control_response(text) or await self._answer_hook_line(text):
                continue
            if await self._keep_between_turn_compaction_line(text):
                continue
            kind = _frame_type(text)
            if kind == "result":
                self._wake_in_flight = False  # the wake a stopped drain saw start
            elif kind in _WAKE_FRAME_TYPES:
                # A wake that started while no drain was reading (a switch or a
                # context-usage capture between turns): the next turn's drain
                # must wait for its result, as it would had it seen this frame.
                self._wake_in_flight = True
            logger.warning("discarding between-turn CLI frame: type=%.40s chars=%d", kind, len(text))
        return _PumpOutcome.REPLY

    async def get_context_usage(self) -> dict[str, Any] | None:
        """The CLI's own ``/context`` breakdown, proxied verbatim.

        The delegated leg owns no context state — the CLI compiles the prompt,
        counts the tokens and knows the window — so this asks it and passes the
        answer straight through; it is already the documented shape (categories
        / totalTokens / maxTokens / rawMaxTokens / percentage / model /
        isAutoCompactEnabled). None when the CLI is not running, errored, or did
        not answer within ``CONTROL_TIMEOUT``. The native leg's ``compaction``
        stats field is absent here — the CLI compacts its own way, and reports
        each boundary as its own ``compact_boundary`` frame, which the mapper
        turns into a ``ContextCompaction`` event.
        """
        return await self._request_control({"subtype": "get_context_usage"})

    async def _ask_usage_snapshot(
        self, node_id: str, call_index: int | None = None,
    ) -> None:
        """Ask the CLI what the context looked like for the call just started
        (its first assistant frame arrived).

        Sent, not awaited. The turn's frame reader is the only stdout consumer
        while a turn runs, so awaiting the reply from inside that reader would
        deadlock against itself — the request goes out on stdin and the reply
        comes back through the same reader that would have been blocked
        (:meth:`_emit_usage_snapshot`), which is also why the answer arrives as
        a second ``Usage`` event rather than as a field on the first one.
        """
        if self._proc is None or self._proc.returncode is not None:
            return
        request_id = self._next_req_id()
        self._pending_usage_snapshots[request_id] = node_id
        if call_index is not None:
            self._snapshot_call_index[request_id] = call_index
        try:
            await self._write_frame({
                "type": "control_request",
                "request_id": request_id,
                "request": {"subtype": "get_context_usage"},
            })
        except Exception:
            self._pending_usage_snapshots.pop(request_id, None)
            self._snapshot_call_index.pop(request_id, None)
            logger.debug("context-usage snapshot request failed", exc_info=True)

    async def _check_effective_window(
        self, sid: str, turn_id: str | None, usage: Any,
    ) -> None:
        """Compare the CLI's effective context window with the host's, once
        per CLI process, on its first context-usage report that names one
        (#754).

        The host pins the window through ``CLAUDE_CODE_AUTO_COMPACT_WINDOW``
        (and its companions), but Claude Code applies the ``env`` block of the
        user's own ``settings.json`` over its process environment, so a value
        there silently wins inside the child. The report's ``maxTokens`` is
        the window the CLI really compacts against (``autocompactSource``
        says what decided it, CLI 2.1.312). The expected window is the pinned
        one, or with no pin the one Fluid's compactor sizes against.

        A mismatch is logged and published once per (expected, effective)
        pair as a ``context_window_mismatch`` diagnostic; a host shows it on
        the session. The turn is not refused: the only effect is when the CLI
        compacts, and a context-limit stop is already recovered by the
        compact-and-continue lifecycle. When the CLI's window is the smaller
        one, Fluid's compactor sizes against it from then on, so its answer
        still fits under the CLI's threshold. Never raises.
        """
        if not self.__dict__.get("_window_check_due") or not isinstance(usage, dict):
            return
        effective = _positive_int(usage.get("maxTokens"))
        if effective is None:
            return  # a report with no window: the next one is checked
        self._window_check_due = False
        pinned = self.__dict__.get("_window_pinned")
        expected = pinned or self.compaction_window
        if not expected:
            return
        if self.compaction_window and effective < self.compaction_window:
            logger.info("claude CLI compacts at a %d-token window; Fluid's compaction "
                        "now sizes against it instead of %d", effective, self.compaction_window)
            self.compaction_window = effective
        if effective == expected:
            logger.debug("claude CLI effective context window %d is the host's", effective)
            return
        mismatches = self.__dict__.setdefault("_window_mismatches", set())
        if (expected, effective) in mismatches:
            return
        mismatches.add((expected, effective))
        source = usage.get("autocompactSource")
        source = source if isinstance(source, str) and source else None
        cli_version = getattr(self, "_surface_cli_version", None) or self.cli_version
        if pinned:
            message = (
                f"Claude Code is using a {effective:,}-token context window, not the "
                f"{expected:,} tokens this chat is set to. A Claude Code setting overrides "
                f"it ({source or 'unknown source'}), for example CLAUDE_CODE_AUTO_COMPACT_WINDOW "
                "in the env block of ~/.claude/settings.json. Compaction now follows the "
                f"smaller window, {min(effective, expected):,} tokens."
            )
        else:
            message = (
                f"Claude Code is using a {effective:,}-token context window; AI Shuffle "
                f"assumed {expected:,} tokens for this model."
            )
        logger.warning(
            "claude CLI %s effective context window %d differs from the host's %d "
            "(pinned=%s, source=%s)", cli_version or "unknown", effective, expected,
            bool(pinned), source,
        )
        raw = _positive_int(usage.get("rawMaxTokens"))
        try:
            await self._emit(DelegatedDiagnostic(
                session_id=sid, turn_id=turn_id, kind="context_window_mismatch",
                message=message,
                data={
                    "expected": expected, "effective": effective, "pinned": bool(pinned),
                    "source": source, "raw_max_tokens": raw, "cli_version": cli_version,
                },
            ))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — the log line already said it
            logger.debug("could not publish the context window mismatch", exc_info=True)

    async def _emit_usage_snapshot(
        self, sid: str, turn_id: str, reply: ControlReply, *,
        mapper: StreamJsonMapper | None = None,
        held: dict[int, Usage] | None = None,
    ) -> bool:
        """Publish a snapshot reply as a second ``Usage`` for the same node.

        Token fields stay 0 — the call's tokens are reported by the call's
        own Usage, and double-counting them would inflate every host's spend
        accounting. That record must come first: a host counts a zero-token
        record with an index it has not seen as a call of its own. So while
        ``mapper`` still holds the call's Usage (waiting for its final token
        counts), the snapshot goes into ``held`` and the reader emits it right
        after that Usage. Returns False when the reply belongs to somebody
        else.
        """
        node_id = self._pending_usage_snapshots.pop(reply.request_id, None)
        call_index = self._snapshot_call_index.pop(reply.request_id, None)
        if node_id is None:
            return False
        if reply.ok and reply.payload is not None:
            await self._check_effective_window(sid, turn_id, reply.payload)
            snapshot = Usage(
                session_id=sid, node_id=node_id, turn_id=turn_id,
                context_usage=reply.payload,
                raw={"model_call_index": call_index} if call_index is not None else {},
            )
            if (
                held is not None and mapper is not None and call_index is not None
                and mapper.call_is_held(call_index)
            ):
                held[call_index] = snapshot
            else:
                await self._emit(snapshot)
        else:
            logger.debug("context-usage snapshot unavailable: %s", reply.error)
        return True

    async def _send_interrupt(self) -> None:
        """Send the documented interrupt control_request; fall back to SIGINT.

        The fallback is POSIX-only: Windows has no SIGINT to send a child
        (``send_signal`` raises there), and the only alternative is a hard
        kill, which is ``aclose``'s job, not an interrupt's.
        """
        if self._proc is None or self._proc.returncode is not None:
            return
        try:
            await self._send_control({"subtype": "interrupt"})
        except Exception:
            if os.name == "nt":
                return
            try:
                self._proc.send_signal(signal.SIGINT)
            except (ProcessLookupError, OSError):
                pass

    def _stdin_mark(self) -> int:
        """The position of the frame about to be written, among marked frames.

        Take it with no ``await`` before the write. Both then happen in one step
        of the event loop, so the positions follow the order on stdin.
        """
        self._stdin_marks += 1
        return self._stdin_marks

    async def _write_frame(self, frame: dict[str, Any]) -> None:
        """Write one JSON line to the CLI's stdin.

        No lock: the whole line goes into the transport in a single ``write``
        with no await inside it, so two writers (a turn, a mid-turn steer, a
        control frame) cannot interleave bytes — only ``drain`` suspends, and by
        then the line is already queued whole and in order.
        """
        assert self._proc is not None and self._proc.stdin is not None
        self._proc.stdin.write((json.dumps(frame) + "\n").encode())
        await self._proc.stdin.drain()


def _frame_type(text: str) -> Any:
    """A stdout line's frame ``type``, or None when it is not a JSON frame."""
    try:
        frame = json.loads(text)
    except json.JSONDecodeError:
        return None
    return frame.get("type") if isinstance(frame, dict) else None


def _accepts_cwd(policy: Any) -> bool:
    """Whether a ``tool_policy`` takes the ``cwd`` keyword; older two-argument
    policies keep being called with ``(tool name, input)``."""
    try:
        params = inspect.signature(policy).parameters
    except (TypeError, ValueError):
        return False
    return "cwd" in params or any(p.kind is p.VAR_KEYWORD for p in params.values())


def _names_param(policy: Any, name: str) -> bool:
    """Whether ``policy`` names parameter ``name`` explicitly (a ``**kwargs``
    catch-all does not count, so existing policies see no new keyword)."""
    try:
        return name in inspect.signature(policy).parameters
    except (TypeError, ValueError):
        return False


def _hook_text(value: Any) -> str:
    """A CLI ``tool_response`` as the text a PostToolUse hook sees.

    MCP tools answer with content blocks, the CLI's own tools with a dict
    (Bash: stdout/stderr/interrupted), so both are flattened to one string,
    the shape the native loop hands its hooks.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return flatten_tool_content(value)
    if value is None:
        return ""
    try:
        return json.dumps(value, default=str)
    except (TypeError, ValueError):
        return str(value)


def _pin_with_host_note(message: Message, host_pin: tuple[int, int] | None) -> tuple[int, int] | None:
    """The pin of a turn given a tail: the tail alone, or from the note the host
    already pinned when the tail follows it directly. Pinned to the tail alone,
    a turn's own # Memory snapshot would read as not held and go out again. Text
    between the two is not the host's, so it never gains a pin."""
    pin = message.context_pin
    if pin is None or host_pin is None:
        return pin or host_pin
    if message.text()[host_pin[1]:pin[0]].strip():
        return host_pin
    return host_pin[0], pin[1]


def _is_slash_command(content: list[Any]) -> bool:
    """Whether the CLI will read this turn as a slash command ("/name args";
    "/some/path ..." is not one). As :func:`_is_compact_command`, it reads a
    command from the last text block."""
    for block in reversed(content):
        text = block.text if isinstance(block, Text) else block if isinstance(block, str) else None
        if text is not None:
            return bool(_SLASH_COMMAND.match(text.strip()))
    return False


def _is_compact_command(content: list[Any]) -> bool:
    """Whether a turn's content is a typed ``/compact``.

    The CLI reads a command from the last text block (``rL`` in 2.1.x), so
    that is the block checked.
    """
    for block in reversed(content):
        text = block.text if isinstance(block, Text) else None
        if text is None and isinstance(block, str):
            text = block
        if text is not None:
            return bool(_COMPACT_COMMAND.match(text.strip()))
    return False


def _content_to_cli(content: list[Any]) -> list[dict[str, Any]]:
    """Normalized content blocks → Anthropic-style content for a user frame."""
    out: list[dict[str, Any]] = []
    for block in content:
        if isinstance(block, Text):
            out.append({"type": "text", "text": block.text})
        elif isinstance(block, Image):
            out.append({"type": "image", "source": {
                "type": "base64", "media_type": block.media_type, "data": block.data,
            }})
        else:
            out.append({"type": "text", "text": getattr(block, "text", "")})
    return out
