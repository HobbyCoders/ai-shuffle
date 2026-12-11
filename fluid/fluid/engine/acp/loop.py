"""AcpLoop — an ExecutionEngine that drives an external ACP agent.

The agent runs as a subprocess (one per engine) speaking ACP over stdio. It
owns its own model loop, its own transcript and its own built-in tools; this
engine translates between it and fluid:

* ``UserTurn`` → ``session/prompt``; ``session/update`` notifications →
  fluid events (text and thought chunks, tool calls and their results, plans);
  the turn's content is also stored as transcript nodes, like the delegated
  Claude leg does.
* ``session/request_permission`` → ``PermissionRequest`` and back from
  ``RespondPermission`` (Bypass answers Allow at once; the host's deny policy
  is applied first in every mode).
* ``elicitation/create`` → ``QuestionRequest`` / ``RespondQuestion``.
* ``Steer`` during a turn → a second ``session/prompt``, which the protocol
  lets an agent take as steering of the running turn.
* ``Interrupt`` → ``session/cancel``.
* The host's tool registry is served to the agent as an MCP server (fluid's
  bundled stdio bridge), passed in ``session/new``.
* The agent's session id is kept as the store's ``cli_session_id``, so a new
  engine (an app restart) resumes it with ``session/resume``.

What is agent-specific (how to launch it, which auth method, how a system
prompt is passed, the names of its config options) comes from an
:class:`AcpAgentSpec`; see ``antigravity.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import logging
import os
import re
import secrets
import socket
import tempfile
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from fluid.engine.acp.client import (
    AcpConnection,
    AcpConnectionClosed,
    AcpError,
    AcpTimeout,
    AgentInfo,
    RpcFailure,
    INVALID_PARAMS,
)
from fluid.engine.acp.mapping import KIND_TOOL_NAMES, TurnMapper, safe_server_name
from fluid.context.usage import CATEGORY_COLORS, FREE_SPACE, MESSAGES
from fluid.engine.background import BackgroundLifecycleMixin
from fluid.engine.base import EngineCaps
from fluid.engine.recorder import EventNotSaved, Outcome, SessionRecorder
from fluid.events.bus import EventBus
from fluid.events.model import (
    DelegatedDiagnostic,
    ErrorEvent,
    Event,
    Interrupted,
    ModelServed,
    PermissionRequest,
    QuestionAnswered,
    QuestionRequest,
    SteerDelivered,
    TurnComplete,
    TurnStarted,
    Usage,
)
from fluid.events.ops import (
    AgentMessage,
    BackgroundTaskFinished,
    Interrupt,
    Op,
    Resume,
    RespondPermission,
    RespondQuestion,
    SetModel,
    SetPermissionMode,
    Steer,
    UserTurn,
)
from fluid.messages.content import Image, Message, Text
from fluid.store.base import (
    SessionMeta,
    SessionNode,
    SessionStore,
    claim_session,
    flush_events,
    iter_events_of_class,
    new_id,
)
from fluid.tools.mcp.bundled_server import BridgeWork

logger = logging.getLogger(__name__)

PERMISSION_TIMEOUT = 900.0
UNWATCHED_PERMISSION_TIMEOUT = 10.0
QUESTION_TIMEOUT = 1800.0
# Replies the engine waits on before or around a turn. ``session/prompt``
# alone has no timeout: a turn runs as long as the agent works.
CONTROL_TIMEOUT = 60.0  # authenticate, set_config_option, set_mode
SESSION_OPEN_TIMEOUT = 120.0  # session/new and session/resume (loads history)
# Stop writes ``session/cancel`` within this, or ends the connection: a stop
# never waits on an agent that stopped reading its input.
CANCEL_WRITE_TIMEOUT = 5.0
# ``aclose`` runs under the host's deadline (5 s in the app's adapter,
# ``_ENGINE_CLOSE_GRACE_SECONDS``). Its steps stay well inside it, together at
# most about 4 s: writing ``session/cancel``, the turn ending after it, the
# turn task's cancel, ``session/close``'s answer, then the process's exit grace
# and tree kill (``acp.client.CLOSE_GRACE``).
CLOSE_CANCEL_WRITE_TIMEOUT = 0.5
TURN_CLOSE_GRACE = 1.0
TURN_CANCEL_WAIT = 0.25
SESSION_CLOSE_TIMEOUT = 0.5
# How long a finished turn waits for the agent to answer each steering prompt.
STEER_WAIT = 30.0
# Consecutive transient ``session/resume`` failures of one saved session before
# it is taken as lost: a chat is never stuck behind a resume that keeps failing.
RESUME_ATTEMPTS = 3
# After that, an agent version that has not tried the saved session yet gets
# one more try (an upgrade may reopen it), at most this many times per saved
# session: a version string that changes on every launch cannot undo giving up.
RESUME_EXTRA_TRIES = 2
# The agent versions remembered as having tried a saved session.
RESUME_VERSIONS_KEPT = 4
BUNDLED_SERVER_NAME = "fluid_bundled"
# The one row of an ACP agent's context reading: its total, which holds the
# system prompt and tools as well as the conversation.
CONTEXT_IN_USE = "In use"
# The only tool names a terminal error may repeat (``AcpLoop._plain_tool_name``):
# the agent's tools in the kind map, and the bundled tools fluid defines
# (fluid.tools.builtins, fluid.tools.mcp.call_through). Never read from the
# registry: a connected MCP server or a plugin picks its own tool names.
_HOST_TOOL_NAMES = frozenset({
    *KIND_TOOL_NAMES.values(), "Write",
    *(f"mcp__{BUNDLED_SERVER_NAME}__{name}" for name in (
        "Glob", "Grep", "Plan", "HistorySearch", "HistoryExpand", "LoadTools", "CallTool")),
})

# Client permission mode -> the agent's ACP mode id (``AcpAgentSpec.mode_id``).
# Bypass has no agent equivalent: the agent runs normally and the host
# answers every permission request itself (``AcpLoop._permission``).
_ACP_NORMAL_MODE = "default"
_ACP_MODES: dict[str, str] = {
    "default": _ACP_NORMAL_MODE,
    "acceptEdits": "accept-edits",
    "plan": "plan",
    "bypassPermissions": _ACP_NORMAL_MODE,
    "auto": _ACP_NORMAL_MODE,
}


# How much each of the agent's modes lets it do without asking, least first.
# A mode id not listed counts as the most permissive (never assumed safe).
_MODE_RANK: dict[str, int] = {"plan": 0, _ACP_NORMAL_MODE: 1, "accept-edits": 2}
_MODE_LABELS: dict[str, str] = {"default": "Ask", "acceptEdits": "Accept Edits", "plan": "Plan",
                                "bypassPermissions": "Bypass", "auto": "Auto"}


def _mode_rank(mode_id: str | None) -> int:
    return _MODE_RANK.get(mode_id or "", len(_MODE_RANK))


class AcpModeRejected(ValueError):
    """The agent did not take a mode change (it refused ``session/set_mode``,
    or offers neither the mode nor its normal one). The previous mode stays;
    the message is for the person who asked."""


class _ResumeFailed(AcpError):
    """``session/resume`` failed in a way a later try may not: the saved
    session is kept and the turn fails, to be sent again."""

    def __init__(self, cause: AcpError) -> None:
        super().__init__(cause.code, (
            f"the agent could not reopen this chat's conversation ({cause.message}). "
            "Its context is kept; send the message again to retry."), cause.data, method="session/resume")


class _SetupFailed(AcpError):
    """A new agent session could not be set up (the agent exited or went
    silent on a setup request): the saved session and its resume streak are
    kept, and the turn fails, to be sent again."""

    def __init__(self, cause: AcpError) -> None:
        super().__init__(cause.code, (
            f"the agent did not finish setting up this chat's conversation ({cause.message}). "
            "Its context is kept; send the message again to retry."), cause.data, method=cause.method)


# ACP's "resource not found" error code.
_RESOURCE_NOT_FOUND = -32002
# A message alone counts only when all of it, once the wrappers an error
# arrives in are taken off (a leading "Error:", a JSON-RPC or ACP error prefix
# such as "Internal error:" or "session/resume failed:", and a trailing note in
# brackets), is a missing-session message: "unknown session abc1", "Session
# 1f2e not found", "conversation expired", "No session with id abc1". Anything
# left over makes it something else ("Invalid session configuration", "Session
# not found: tool x unavailable", "MCP server session not found"), never a
# reason to replace a handle a later try may still reopen. A session id it
# names must be the saved handle, as a whole token: "Session 42 not found" is
# about another session. An id is quoted, carries a digit, or is the handle.
_ERROR_WRAPPER = re.compile(
    r"(?:(?:json-?rpc|acp|rpc)\s+)?(?:internal\s+|server\s+)?error"
    r"(?:\s*[(\[]?\s*-?\d+\s*[)\]]?)?\s*:\s*"
    r"|session/[\w-]+\s+failed\s*:\s*",
    re.IGNORECASE,
)
_TRAILING_NOTE = re.compile(r"(?:\s*\([^()]*\))?[\s.!]*$")
_GONE_FORMS = (
    (r"(?:the\s+)?{noun}(?:\s+(?:with\s+)?(?:id\s+)?{ref})?\s+(?:(?:was|is|has\s+been|has)\s+)?"
     r"(?:not\s+found|does\s+not\s+exist|doesn't\s+exist|no\s+longer\s+exists|expired|unknown)"),
    r"(?:unknown|no\s+such|expired)\s+{noun}(?:\s+id)?(?:\s+{ref})?",
    r"invalid\s+{noun}(?:\s+id)?\s+{ref}",
    r"invalid\s+{noun}\s+id",
    r"no\s+{noun}\s+found(?:\s+(?:with|for)\s+(?:id\s+)?{ref})?",
    r"no\s+{noun}\s+with\s+id\s+{ref}",
)


@functools.lru_cache(maxsize=8)
def _gone_patterns(handle: str | None) -> tuple[re.Pattern[str], ...]:
    token = (re.escape(handle) + "|" if handle else "") + r"[\w.-]*\d[\w.-]*"
    ref = rf"""(?:['"`](?P<quoted>[^'"`]+)['"`]|(?P<token>{token}))"""
    noun = r"(?:session|conversation)"
    return tuple(re.compile(form.replace("{noun}", noun).replace("{ref}", ref), re.IGNORECASE)
                 for form in _GONE_FORMS)


def _session_gone(exc: AcpError, handle: str | None = None) -> bool:
    """Whether a failed ``session/resume`` of ``handle`` says the saved
    session no longer exists (or never did), rather than that this try went
    wrong: a dead or silent agent, a timeout, a busy or failing service, a
    missing MCP server or model, a bad configuration, another session, or
    anything else."""
    if isinstance(exc, (AcpConnectionClosed, AcpTimeout)):
        return False
    if exc.code == _RESOURCE_NOT_FOUND:
        return True
    message = exc.message.strip()
    while (bare := _ERROR_WRAPPER.match(message)) is not None and bare.end():
        message = message[bare.end():]
    message = _TRAILING_NOTE.sub("", message, count=1)
    for pattern in _gone_patterns(handle or None):
        found = pattern.fullmatch(message)
        if found is not None:
            groups = found.groupdict()
            named = groups.get("quoted") or groups.get("token")
            return not handle or named is None or named == handle
    return False


# The audit-only ``DelegatedDiagnostic`` that keeps a saved session's resume
# state with the session's events, so a new engine (the host's pool evicting
# an idle chat, an app restart) carries on from it. ``data``: ``handle`` (the
# agent session it is about), ``failures`` (transient resume failures in a
# row), ``error`` (the last one's message), ``notice`` (a reset warning not
# yet shown; it counts as shown once an ``agent_context_reset`` follows it),
# ``versions`` (the agent versions that tried to resume it, when the agent
# reports one) and ``extra_tries`` (tries given to a new version after the
# streak gave up).
# Hosts skip diagnostic kinds they do not know: nothing reaches the chat.
RESUME_STATE_KIND = "acp_resume_state"
CONTEXT_RESET_KIND = "agent_context_reset"


@dataclass
class AcpAgentSpec:
    """How to run one ACP agent. Subclass for agent specifics.

    ``auth_method`` is the ACP auth method id to ``authenticate`` with (None
    leaves it to the agent's own stored sign-in). ``env`` is the agent's whole
    environment: nothing else from the host process reaches it.
    """

    argv: list[str]
    provider: str = "acp"
    auth_method: str | None = None
    env: dict[str, str] | None = None
    client_info: dict[str, Any] = field(default_factory=lambda: {"name": "fluid", "version": "1"})

    def client_capabilities(self) -> dict[str, Any]:
        # No fs / terminal: the agent uses its own file and shell tools in its
        # own sandbox, under its own permission prompts (relayed to the host).
        return {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False,
                "elicitation": {"form": {}}}

    def authenticate_params(self) -> dict[str, Any]:
        return {"methodId": self.auth_method}

    def system_prompt_params(self, info: AgentInfo, text: str | None) -> dict[str, Any]:
        """``session/new`` params that carry the host's instructions."""
        if text and info.standard_system_prompt:
            return {"systemPrompt": text}
        return {}

    def config_value(self, options: Sequence[Mapping[str, Any]], kind: str, wanted: str | None) -> tuple[str, str] | None:
        """``(configId, value)`` selecting ``wanted`` for a ``model`` or
        ``thought_level`` option, or None when the agent offers no match."""
        if not wanted:
            return None
        for option in options:
            if option.get("category") != kind and option.get("id") != kind:
                continue
            values = [str(v.get("value")) for v in option.get("options") or [] if isinstance(v, Mapping)]
            if wanted in values:
                return str(option.get("id")), wanted
        return None

    def effort_value(self, effort: str | None) -> str | None:
        return effort

    def offered_models(self, options: Sequence[Mapping[str, Any]],
                       models: Mapping[str, Any] | None) -> list[dict[str, Any]] | None:
        """The models the agent says it offers (``{"id", "label", "levels"}``),
        from its config options and ``models`` reply; None when this spec
        does not read them."""
        return None

    def mode_id(self, permission_mode: str | None, available: Sequence[str]) -> str | None:
        """The agent's mode for a client permission mode, from ``available``.

        Every client mode maps to one: a mode with no agent equivalent
        (Bypass, where the host approves each request itself; ``auto``) runs
        in the agent's normal mode, so a change always moves the agent out of
        a mode it should no longer be in (Plan above all). None only when the
        agent advertises neither the mapped mode nor its normal one.
        """
        mode = _ACP_MODES.get(permission_mode or "default", _ACP_NORMAL_MODE)
        if mode in available:
            return mode
        return _ACP_NORMAL_MODE if _ACP_NORMAL_MODE in available else None

    def turn_failure(self, text: str) -> str | None:
        """An error the agent reported as message text instead of an RPC error."""
        return None

    def auth_message(self, exc: AcpError) -> str:
        return f"The agent is not signed in ({exc.message})."


def _accepts(fn: Callable[..., Any], name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _env_list(env: Mapping[str, str] | None) -> list[dict[str, str]]:
    return [{"name": str(k), "value": str(v)} for k, v in (env or {}).items()]


def acp_server_entry(name: str, server: Mapping[str, Any]) -> dict[str, Any] | None:
    """A fluid / ``.mcp.json`` server entry in ACP's ``McpServer`` shape."""
    transport = server.get("type") or server.get("transport") or ("stdio" if server.get("command") else None)
    if transport in (None, "stdio"):
        if not server.get("command"):
            return None
        return {"name": safe_server_name(name), "command": str(server["command"]),
                "args": [str(a) for a in server.get("args") or []], "env": _env_list(server.get("env"))}
    if transport in ("http", "streamable_http", "sse") and server.get("url"):
        headers = [{"name": str(k), "value": str(v)} for k, v in (server.get("headers") or {}).items()]
        return {"type": "sse" if transport == "sse" else "http", "name": safe_server_name(name),
                "url": str(server["url"]), "headers": headers}
    return None


class AcpLoop:
    caps = EngineCaps()
    supports_async_tool_policy = True
    deny_carries_steers: Callable[[str], bool] | None = None

    def __init__(
        self,
        *,
        store: SessionStore,
        spec: AcpAgentSpec,
        model: str | None = None,
        effort: str | None = None,
        permission_mode: str | None = None,
        registry: Any = None,
        ctx: Any = None,
        session_id: str | None = None,
        acp_session_id: str | None = None,
        cwd: str | None = None,
        add_dirs: Sequence[str] | None = None,
        mcp_servers: Mapping[str, Mapping[str, Any]] | None = None,
        tool_filter: Callable[[str], bool] | None = None,
        permissions: Any = None,
        hooks: Any = None,
        tool_policy: Callable[..., Any] | None = None,
        bus: EventBus | None = None,
        system_append: str | None = None,
        connection_factory: Callable[..., AcpConnection] = AcpConnection,
        deferred: Callable[[str], bool] | None = None,
        on_models: Callable[[list[dict[str, Any]], str | None], Any] | None = None,
        journal: Any = None,
    ) -> None:
        """``deferred`` names the registry tools the agent reaches only through
        the bridge's ``LoadTools``/``CallTool`` proxies (ACP has no deferral of
        its own; see ``fluid.tools.mcp.call_through``). With it the bridge also
        serves the registry's deferred tier and host-connected MCP servers.
        None lists every served tool with its schema, the old behaviour.

        ``on_models(models, agent_version)`` hears the models the agent offers
        (``AcpAgentSpec.offered_models``) when a session starts and whenever
        that list changes; it may be a coroutine. A failure is logged only.

        ``journal`` (fluid.codemode.journal.ToolJournal) hears each turn's user
        text and final reply, as on the delegated leg, so the memory learner
        learns from these chats too. None journals nothing.
        """
        self._journal = journal
        self.store = store
        self.spec = spec
        self.provider = spec.provider
        self.model = model
        self.effort = effort
        self.permission_mode = permission_mode or "default"
        self.registry = registry
        self.ctx = ctx
        self.cwd = os.path.abspath(cwd or os.getcwd())
        self.add_dirs = [os.path.abspath(d) for d in add_dirs or ()]
        self.mcp_servers = dict(mcp_servers or {})
        self.tool_filter = tool_filter
        self.deferred = deferred
        self.permissions = permissions
        self.hooks = hooks
        self.tool_policy = tool_policy
        self.bus = bus or EventBus()
        self._recorder = SessionRecorder(self)
        # The first event of this turn's agent updates the store did not take:
        # the turn then ends on an error, never as complete (_record_update).
        self._turn_unsaved: EventNotSaved | None = None
        self.system_append = system_append
        self.request_extra: dict[str, Any] = {}
        self.system: str | None = None
        self.system_sections: Any = None
        self.agents: Any = None
        self.cli_session_id = acp_session_id
        self.cli_version: str | None = None
        self._connection_factory = connection_factory
        self._session_id = session_id
        self._session: SessionMeta | None = None
        self._conn: AcpConnection | None = None
        self._acp_session: str | None = None
        self._session_resumed = False
        # Transient ``session/resume`` failures of the saved session in a row,
        # and the last one's message. Kept with the session's events too
        # (``RESUME_STATE_KIND``), read back once per engine.
        self._resume_failures = 0
        self._resume_error: str | None = None
        # The agent versions that already tried the saved session (the last
        # ``RESUME_VERSIONS_KEPT``), and the extra tries spent on new versions
        # after the streak gave up (at most ``RESUME_EXTRA_TRIES``).
        self._resume_versions: list[str] = []
        self._resume_extra = 0
        self._resume_state_loaded = False
        # The resume state must be read before a turn (after settling on the
        # store's conversation): a failed read fails the setup.
        self._resume_state_required = False
        # Set when a new agent conversation replaced a saved one: the notice
        # the next turn shows (``_run_turn``).
        self._context_reset: str | None = None
        # A replacement's handle write whose outcome is unknown: the store may
        # hold it or the saved one, so the next setup asks the store which
        # conversation to continue (_settle_unknown_handle).
        self._handle_unknown = False
        # A ``session/set_mode`` went unanswered: the agent may or may not have
        # switched, so its process is not used for another prompt.
        self._mode_unknown = False
        self._config_options: list[dict[str, Any]] = []
        # The legacy ``models`` part of the session reply (combined ids).
        self._acp_models: Mapping[str, Any] | None = None
        self._on_models = on_models
        self._reported_models: list[dict[str, Any]] | None = None
        self._starting = False  # a session is starting: its report comes at the end
        self._modes: list[str] = []
        # The mode the agent last said it is in (session reply, a successful
        # ``session/set_mode``, or its own ``current_mode_update``).
        self._agent_mode: str | None = None
        self._turn_task: asyncio.Task[None] | None = None
        self._mapper: TurnMapper | None = None
        # True while the running turn can still take a steer: from its mapper
        # opening until the turn starts to store what it gathered.
        self._steering_open = False
        self._interrupted = asyncio.Event()
        self._pending_permissions: dict[str, asyncio.Future[RespondPermission]] = {}
        self._pending_questions: dict[str, asyncio.Future[RespondQuestion]] = {}
        self._steer_requests: list[asyncio.Task[Any]] = []
        # Steers are placed and written in the order they came (a FIFO lock,
        # held from placement until the prompt is written, not its reply).
        self._steer_order = asyncio.Lock()
        self._socket_server: Any = None
        # Requests the bridge is answering now (the host's idle check reads it).
        self.bridge_work = BridgeWork()
        self._socket_path: str | None = None
        self._tmpdir: tempfile.TemporaryDirectory[str] | None = None
        self._bridge_token = secrets.token_urlsafe(24)
        self._start_lock = asyncio.Lock()
        self._closed = False
        # Set by ``stop_agent`` while a turn runs: the text that turn ends with.
        self._stop_reason: str | None = None
        # The agent's latest ``usage_update`` context reading: (used, size,
        # the model it was taken on). See ``get_context_usage``.
        self._context_reading: tuple[int, int | None, str] | None = None

    # ─── ExecutionEngine surface ────────────────────────────────────────

    @property
    def session_id(self) -> str:
        assert self._session is not None, "no session yet — submit a turn first"
        return self._session.session_id

    @property
    def pid(self) -> int | None:
        return self._conn.pid if self._conn is not None else None

    @property
    def acp_session_id(self) -> str | None:
        return self._acp_session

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
                    self.cli_session_id = self.cli_session_id or session.cli_session_id
            if self._session is None:
                self._session = await self.store.create_session(self._session_id, cwd=self.cwd)
            if self.ctx is not None and getattr(self.ctx, "session_id", None) is None:
                self.ctx.session_id = self._session.session_id
        return self._session

    # The same resume numbering as the native and delegated engines (it reads
    # only ``self.store`` and ``self.bus``).
    _seed_bus_seq = BackgroundLifecycleMixin._seed_bus_seq

    def events(self, *, since_seq: int = 0) -> AsyncIterator[Event]:
        assert self._session is not None, "no session yet — submit a turn first"
        return self.bus.subscribe(self.session_id, since_seq=since_seq)

    async def _emit(self, event: Event) -> Event:
        """Save, then announce, through the session recorder: an event the
        store did not take raises :class:`EventNotSaved`, unannounced (see
        :mod:`fluid.engine.recorder`)."""
        return await self._recorder.record(event)

    async def _record_update(self, event: Event) -> None:
        """Record an event mapped from the agent's own messages. These run in
        the connection's callbacks, which log and drop an exception, so a
        refused one is latched here instead and ends the turn on an error:
        the stored turn is missing it."""
        try:
            await self._emit(event)
        except EventNotSaved as exc:
            if self._turn_unsaved is None:
                self._turn_unsaved = exc
            logger.warning("ACP session %s: %s", event.session_id, exc)

    async def cancel_steer(self, steer_id: str) -> bool:
        return False  # a steer is written to the agent at once

    async def get_context_usage(self) -> dict[str, Any] | None:
        """The agent's own context reading, in the base shape, or None.

        ACP's ``usage_update`` carries ``used`` (tokens in the agent's context
        now) and ``size`` (its window). agy 1.5.13 sends one after every turn
        (Gemini 4 Argon: ``size`` 1048576). It is one total with no breakdown,
        so it is a single row (never "Messages", which would claim the system
        prompt and tools are not in it) and Free space. None before the agent
        has reported, after a model switch until it reports again (the window
        belongs to the model it was read on), and once a fresh agent session
        replaces the one it was read on.
        """
        reading = self._context_reading
        if reading is None:
            return None
        used, size, model = reading
        if model != self._served_model():
            return None
        categories: list[dict[str, Any]] = []
        if used > 0:
            categories.append({"name": CONTEXT_IN_USE, "tokens": used, "color": CATEGORY_COLORS[MESSAGES]})
        if size:
            categories.append({"name": FREE_SPACE, "tokens": max(0, size - used),
                               "color": CATEGORY_COLORS[FREE_SPACE]})
        return {
            "categories": categories,
            "totalTokens": used,
            "maxTokens": size,
            "rawMaxTokens": size,
            "percentage": round(used / size * 100, 1) if size else None,
            "model": model,
            # The agent's own count, not an estimate.
            "measured": True,
            # The agent compacts by itself; when is not reported, so no
            # Autocompact buffer is claimed.
            "isAutoCompactEnabled": False,
            "memoryFiles": [], "systemTools": [], "mcpTools": [],
            "deferredBuiltinTools": [], "agents": [],
        }

    def _served_model(self) -> str:
        return self._current_config("model") or self.model or ""

    def _note_context(self, update: Mapping[str, Any]) -> None:
        """Keep a ``usage_update``'s context reading (``used`` / ``size``)."""
        used, size = update.get("used"), update.get("size")
        if not isinstance(used, int) or isinstance(used, bool) or used < 0:
            return
        if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
            size = None
        self._context_reading = (used, size, self._served_model())

    def fast_waits_for_next_turn(self) -> bool:
        return False

    async def wait_turn(self) -> None:
        task = self._turn_task
        if task is not None:
            with contextlib.suppress(BaseException):
                await task

    async def submit(self, op: Op) -> None:
        if isinstance(op, (UserTurn, Resume)):
            if self._closed:
                raise RuntimeError("this engine was closed; start a new one")
            if self._turn_task is not None and not self._turn_task.done():
                raise RuntimeError("a turn is already running; Interrupt it first")
            self._interrupted.clear()
            self._turn_task = asyncio.create_task(self._run_turn(op))
        elif isinstance(op, Steer):
            await self._steer(op.text, op.id, op.origin)
        elif isinstance(op, AgentMessage):
            # Another agent's words, as every other engine hands them over:
            # defanged, in the peer marker with its sender and provenance.
            from fluid.tools.hardening import defang_harness_markers

            await self._steer(defang_harness_markers(op.text), op.id, op.provenance, sender=op.sender)
        elif isinstance(op, Interrupt):
            self._interrupted.set()
            for fut in [*self._pending_permissions.values(), *self._pending_questions.values()]:
                if not fut.done():
                    fut.cancel()
            await self._cancel_remote()
        elif isinstance(op, RespondPermission):
            fut = self._pending_permissions.get(op.request_id)
            if fut is not None and not fut.done():
                fut.set_result(op)
            else:
                logger.warning("permission decision for %s matched no open request; ignored", op.request_id)
        elif isinstance(op, RespondQuestion):
            fut = self._pending_questions.get(op.request_id)
            if fut is None or fut.done():
                raise ValueError(f"unknown question: {op.request_id}")
            fut.set_result(op)
        elif isinstance(op, SetModel):
            self.model = op.model
            self._context_reading = None  # the window was the previous model's
            await self._apply_config("model", op.model)
            if self.effort:
                await self._apply_config("thought_level", self.spec.effort_value(self.effort))
        elif isinstance(op, SetPermissionMode):
            # Not recorded until the agent takes it: a refusal keeps the
            # previous mode here and raises to the caller, which then records
            # nothing either (the app keeps showing the mode the agent is in).
            previous, self.permission_mode = self.permission_mode, op.mode
            try:
                await self._apply_mode()
            except AcpModeRejected:
                self.permission_mode = previous
                if self._mode_unknown:
                    await self._retire_unknown_mode()
                raise
        elif isinstance(op, BackgroundTaskFinished):
            # The host's own turn queue owns the wake on this leg.
            logger.debug("ACP engine: background task %s finished; the host wakes the session", op.task_id)
        else:
            raise NotImplementedError(f"op not supported by AcpLoop: {type(op).__name__}")

    async def set_run_settings(self, *, effort: str | None, fast: bool) -> None:
        if fast:
            raise ValueError("Fast mode is not supported by this agent")
        self.effort = effort
        await self._apply_config("thought_level", self.spec.effort_value(effort))

    async def aclose(self) -> None:
        """End the turn and the agent within the host's close deadline.

        Every step is bounded well inside that deadline (see
        ``TURN_CLOSE_GRACE``), and the agent's process tree is ended in
        ``finally``: a host that gives up and cancels this call still leaves
        nothing running.

        The learner journal is closed too (session reflection,
        fluid.codemode.reflection), as its own task started once the turn has
        ended: it reads the journal on disk, not the agent, so it never holds
        up the process stop, and the host's deadline ends only this call's
        wait for it.
        """
        self._closed = True
        self._interrupted.set()
        task = self._turn_task
        drain = None
        try:
            if task is not None and not task.done():
                await self._cancel_remote(timeout=CLOSE_CANCEL_WRITE_TIMEOUT)
                with contextlib.suppress(asyncio.TimeoutError, Exception):
                    await asyncio.wait_for(asyncio.shield(task), timeout=TURN_CLOSE_GRACE)
        finally:
            if task is not None and not task.done():
                task.cancel()
            if self._journal is not None:
                from fluid.codemode.journal import start_drain, wait_drain

                drain = start_drain(self._journal)
            if task is not None and not task.done():
                await asyncio.wait({task}, timeout=TURN_CANCEL_WAIT)
            await self._stop_process()
        if drain is not None:
            await wait_drain(drain)

    async def replace_spec(self, spec: AcpAgentSpec) -> None:
        """Use ``spec`` from the next turn: the running process is stopped
        and the next turn starts a fresh one, resuming the saved session.
        Only between turns; a running turn keeps its process."""
        if self._turn_task is not None and not self._turn_task.done():
            raise RuntimeError("a turn is running; replace the spec between turns")
        async with self._start_lock:
            self.spec = spec
            await self._stop_process()

    async def stop_agent(self, reason: str) -> None:
        """End the agent process now, also in the middle of a turn.

        For a credential taken away (signed out, removed, disabled, key
        replaced): a running turn ends with ``reason`` instead of going on
        with the old process; the next turn starts a fresh process.
        """
        task = self._turn_task
        if task is not None and not task.done():
            self._stop_reason = reason
            conn = self._conn
            if conn is not None:
                await conn.close()  # the pending prompt fails; ``_drive`` reports reason
            return
        async with self._start_lock:
            await self._stop_process()

    async def release_abandoned(self) -> None:
        await self.aclose()

    async def _retire_unknown_mode(self) -> None:
        """End the process whose mode a timed-out ``session/set_mode`` left
        unknown. A running turn ends (its prompt fails) rather than go on in a
        mode the app may not show; the next turn resumes the conversation on
        a new process, in the recorded mode."""
        task = self._turn_task
        if task is not None and not task.done():
            conn = self._conn
            if conn is not None:
                conn.abort("the agent did not answer a mode change, so its mode is unknown")
            return
        async with self._start_lock:
            await self._stop_process()

    # ─── process and session ────────────────────────────────────────────

    async def _stop_process(self) -> None:
        conn, self._conn = self._conn, None
        acp_session, self._acp_session = self._acp_session, None
        server, self._socket_server = self._socket_server, None
        tmp, self._tmpdir = self._tmpdir, None
        try:
            if conn is not None:
                try:
                    if self._acp_session_closeable(conn, acp_session):
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(conn.request("session/close", {"sessionId": acp_session}),
                                                   SESSION_CLOSE_TIMEOUT)
                finally:
                    # Also when cancelled waiting on ``session/close``: the
                    # connection is detached above, so nothing else ends it.
                    await conn.close()  # ends the tree also when cancelled
        finally:
            if server is not None:
                server.close()
            if tmp is not None:
                with contextlib.suppress(Exception):
                    tmp.cleanup()
        if server is not None:
            with contextlib.suppress(Exception):
                await server.wait_closed()

    @staticmethod
    def _acp_session_closeable(conn: AcpConnection, acp_session: str | None) -> bool:
        # Closing ends the agent's in-memory session only; its saved
        # conversation stays resumable. Skipped when the process is gone.
        return bool(conn.alive and acp_session and conn.info
                    and conn.info.session_capability("close"))

    async def _start_bridge(self) -> dict[str, Any] | None:
        """Serve the registry's host tools to the agent; its ACP server entry."""
        if self.registry is None:
            return None
        from fluid.tools.mcp.bundled_server import bundled_server_config, serve_registry_socket

        if not self._served_names():
            return None
        if self._socket_server is None:
            self._tmpdir = tempfile.TemporaryDirectory(prefix="fluid-acp-")
            use_unix = hasattr(socket, "AF_UNIX")
            self._socket_path = (os.path.join(self._tmpdir.name, "bridge.sock")
                                 if use_unix else "tcp:127.0.0.1:0")
            self._socket_server = await serve_registry_socket(
                self.registry, self._socket_path, self.ctx, token=self._bridge_token,
                tool_filter=self._bridge_permitted, permissions=self.permissions, hooks=self.hooks,
                call_through=self.deferred, on_input_required=self._bridge_input,
                work=self.bridge_work,
            )
            if not use_unix:
                port = self._socket_server.sockets[0].getsockname()[1]
                self._socket_path = f"tcp:127.0.0.1:{port}"
        config = bundled_server_config(self._socket_path or "", self._bridge_token)
        return acp_server_entry(BUNDLED_SERVER_NAME, config)

    def _bridge_permitted(self, name: str) -> bool:
        return self.tool_filter is None or bool(self.tool_filter(name))

    def _served_names(self) -> list[str]:
        """Every registry tool the bridge serves, listed or behind the proxies."""
        if self.registry is None:
            return []
        from fluid.tools.mcp.bundled_server import served_specs
        from fluid.tools.registry import ToolCtx

        return [s.name for s in served_specs(
            self.registry, self.ctx or ToolCtx(), self._bridge_permitted,
            call_through=self.deferred is not None,
        )]

    def bridged_tools(self) -> list[str]:
        """The names on the bridge's tool list, as the agent sees them."""
        from fluid.tools.mcp.call_through import CALL_TOOL, LOAD_TOOL

        served = self._served_names()
        if self.deferred is None:
            return served
        listed = [name for name in served if not self.deferred(name)]
        if len(listed) < len(served):
            listed += [LOAD_TOOL, CALL_TOOL]
        return listed

    def deferred_tools(self) -> list[str]:
        """The served tools the agent reaches only through ``CallTool``."""
        if self.deferred is None:
            return []
        return [name for name in self._served_names() if self.deferred(name)]

    def _is_load_proxy(self, name: str) -> bool:
        from fluid.tools.mcp.call_through import LOAD_TOOL

        return self.deferred is not None and name == f"mcp__{BUNDLED_SERVER_NAME}__{LOAD_TOOL}"

    def _is_call_proxy(self, call: Mapping[str, Any]) -> bool:
        from fluid.tools.mcp.call_through import CALL_TOOL

        bridged = self._bridged_name(call)
        return self.deferred is not None and bridged == (f"mcp__{BUNDLED_SERVER_NAME}__{CALL_TOOL}", False)

    def _unwrap_bridged(self, name: str, data: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """A ``CallTool`` call as the real tool it runs, for cards and policy.

        The owner's permission card, saved rules and the transcript then name
        the real tool and its input. A name the bridge does not serve stays
        the proxy: the bridge refuses that call.
        """
        from fluid.tools.mcp.call_through import CALL_TOOL, unwrap_call

        if self.deferred is None or name != f"mcp__{BUNDLED_SERVER_NAME}__{CALL_TOOL}":
            return name, data
        real, args = unwrap_call(data)
        if real not in self._served_names():
            return name, data
        return f"mcp__{BUNDLED_SERVER_NAME}__{real}", args

    def _registry_spec(self, tool_name: str) -> Any | None:
        """The registry spec behind a bridged card name, as DelegatedLoop has.

        Hosts judge saved rules and owner checks by the registry name
        (mcp__weather__write_note), not the bridge's spelling. Only the bridge
        prefix resolves: agy's own tools and the proxies stay as they are.
        """
        prefix = f"mcp__{BUNDLED_SERVER_NAME}__"
        if self.registry is None or not tool_name.startswith(prefix):
            return None
        return self.registry.get(tool_name[len(prefix):])

    def _bridged_name(self, call: Mapping[str, Any]) -> tuple[str, bool] | None:
        """The bridge's name for a call to one of its tools, and whether it
        came only from agy's title form (``_agy_titled``); None for others.

        Every name the engine gives an ACP call comes from here (through
        ``TurnMapper.tool_name_and_input``): the transcript card, the
        permission card, the host's policy and saved rules, and the proxy
        checks, so they all agree.
        """
        meta, candidates = self._name_candidates(call)
        served = self.bridged_tools()
        for text in candidates:
            for name in served:
                tail = name.rsplit("__", 1)[-1]
                for spelled in (name, f"mcp__{BUNDLED_SERVER_NAME}__{name}", f"{BUNDLED_SERVER_NAME}/{name}",
                                f"{BUNDLED_SERVER_NAME}_{name}", f"mcp_{BUNDLED_SERVER_NAME}_{name}"):
                    if text == spelled or text.startswith(spelled + " ") or text.startswith(spelled + ":"):
                        return f"mcp__{BUNDLED_SERVER_NAME}__{name}", False
                if text == tail and meta:
                    return f"mcp__{BUNDLED_SERVER_NAME}__{name}", False
        titled = self._agy_titled(call, served)
        return (titled, True) if titled else None

    @staticmethod
    def _name_candidates(call: Mapping[str, Any]) -> tuple[Mapping[str, Any], list[str]]:
        """The call's ``_meta`` and the texts that may name its tool, title last."""
        meta = call.get("_meta") if isinstance(call.get("_meta"), Mapping) else {}
        candidates = [str(meta.get(k)) for k in ("toolName", "tool_name", "mcpTool") if meta.get(k)]
        return meta, [*candidates, str(call.get("title") or "")]

    def _bridge_qualified(self, call: Mapping[str, Any]) -> bool:
        """Whether the call names its bridged tool with the bridge's prefix
        (or agy's titled form), not only by a bare name that a server on the
        agent's side could also use. A host policy that takes
        ``bare_bridge_name`` hears about the bare case (``_permission``)."""
        _meta, candidates = self._name_candidates(call)
        served = self.bridged_tools()
        server = BUNDLED_SERVER_NAME
        for text in candidates:
            for name in served:
                for spelled in (f"mcp__{server}__{name}", f"{server}/{name}", f"{server}_{name}",
                                f"mcp_{server}_{name}"):
                    if text == spelled or text.startswith(spelled + " ") or text.startswith(spelled + ":"):
                        return True
        return self._agy_titled(call, served) is not None

    @staticmethod
    def _agy_titled(call: Mapping[str, Any], served: list[str]) -> str | None:
        """A bridged call agy 1.5.9 named only by its title (issue #1751).

        The whole title must be one verb and the tool's server-prefixed name,
        "Run mcp_fluid_bundled_Glob", and the kind none of the agent's own
        tools (a shell call's title can name a bridged tool too). Never a
        proxy: CallTool unwraps to another tool and LoadTools skips the
        checks, which a title alone does not earn. Nor is the agent ever told
        to remember it (``_permission``).
        """
        from fluid.tools.mcp.call_through import CALL_TOOL, LOAD_TOOL

        if str(call.get("kind") or "other") in KIND_TOOL_NAMES:
            return None
        verb, _, rest = str(call.get("title") or "").partition(" ")
        tool = rest.removeprefix(f"mcp_{BUNDLED_SERVER_NAME}_")
        if verb.isalpha() and tool != rest and tool in served and tool not in (LOAD_TOOL, CALL_TOOL):
            return f"mcp__{BUNDLED_SERVER_NAME}__{tool}"
        return None

    async def _mcp_servers(self, info: AgentInfo) -> list[dict[str, Any]]:
        servers: list[dict[str, Any]] = []
        bridge = await self._start_bridge()
        if bridge is not None:
            servers.append(bridge)
        transports = info.mcp_transports
        for name, server in self.mcp_servers.items():
            entry = acp_server_entry(name, server)
            if entry is None:
                continue
            kind = entry.get("type", "stdio")
            if kind not in transports:
                logger.info("ACP agent takes no %s MCP servers; %s is not passed", kind, name)
                continue
            servers.append(entry)
        return servers

    async def _ensure_process(self) -> None:
        async with self._start_lock:
            if self._conn is not None and self._conn.alive and self._acp_session and not self._mode_unknown:
                return
            if self._conn is not None:
                await self._stop_process()
            # A new process takes the recorded mode again before any prompt.
            self._mode_unknown = False
            # Every agent process and session start reports its list once (at
            # the end, after the session's own config updates); dedup holds
            # only within one lifetime.
            self._reported_models = None
            self._acp_models = None  # a resume reply may omit it: not the old agent's
            self._starting = True  # the agent speaks only after initialize
            try:
                await self._settle_unknown_handle()
                conn, info = await self._open_connection()
                await self._load_resume_state()
                servers = await self._mcp_servers(info)
                result: Any = None
                self._session_resumed = False
                previous = self.cli_session_id
                lost = "this agent cannot reopen a saved conversation"
                untried = bool(self.cli_version and self.cli_version not in self._resume_versions
                               and self._resume_extra < RESUME_EXTRA_TRIES)
                if (previous and info.session_capability("resume")
                        and self._resume_failures >= RESUME_ATTEMPTS and untried):
                    # Given up under other agent versions: this one may reopen
                    # it, so it gets one try (a bounded number per saved
                    # session). A failure goes straight to a new conversation,
                    # without counting again.
                    lost = self._resume_error or f"it failed {self._resume_failures} times in a row"
                    self._resume_extra += 1
                    self._note_resume_version()
                    # Counted before the try: one that never returns (the app
                    # stops, the agent hangs) still spends it.
                    await self._save_resume_state(previous)
                    try:
                        result = await conn.request("session/resume", {
                            "sessionId": previous, "cwd": self.cwd, "mcpServers": servers,
                        }, timeout=SESSION_OPEN_TIMEOUT)
                        self._session_resumed = True
                    except AcpError as exc:
                        if exc.auth_required:
                            raise
                        lost = exc.message
                        logger.warning("ACP agent %s cannot resume session %s either (%s); "
                                       "starting a new one", self.cli_version, previous, exc.message)
                    if self._session_resumed:
                        self._clear_resume_streak()
                        await self._save_resume_state(previous)
                elif previous and info.session_capability("resume") and self._resume_failures >= RESUME_ATTEMPTS:
                    # Given up already (a ``session/new`` after it failed, or
                    # the engine was replaced): never the failing resume again.
                    lost = self._resume_error or f"it failed {self._resume_failures} times in a row"
                elif previous and info.session_capability("resume"):
                    try:
                        result = await conn.request("session/resume", {
                            "sessionId": previous, "cwd": self.cwd, "mcpServers": servers,
                        }, timeout=SESSION_OPEN_TIMEOUT)
                        self._session_resumed = True
                    except AcpError as exc:
                        if exc.auth_required:
                            raise
                        lost = exc.message
                        if not _session_gone(exc, previous):
                            # Maybe only this try failed: the saved session
                            # (and the model's context in it) is kept for the
                            # next one. Only repeated failures give it up.
                            self._resume_failures += 1
                            self._resume_error = exc.message[:200]
                            self._note_resume_version()
                            await self._save_resume_state(previous)
                            if self._resume_failures < RESUME_ATTEMPTS:
                                logger.warning("ACP agent did not resume session %s (%s); keeping it",
                                               previous, exc.message)
                                raise _ResumeFailed(exc) from exc
                        logger.warning("ACP agent cannot resume session %s (%s); starting a new one",
                                       previous, exc.message)
                    if self._session_resumed and (self._resume_failures or self._resume_versions):
                        self._clear_resume_streak()
                        await self._save_resume_state(previous)
                new_sid: str | None = None
                if not self._session_resumed:
                    if not conn.alive:
                        # The agent exited on the failed resume (one that
                        # crashes it on loading this conversation): the new
                        # conversation goes to a new process.
                        logger.info("ACP agent exited during session/resume; starting it again")
                        await conn.close()
                        self._conn = None
                        conn, info = await self._open_connection()
                        servers = await self._mcp_servers(info)
                    # A new conversation: the last one's context reading is not its own.
                    self._context_reading = None
                    params: dict[str, Any] = {"cwd": self.cwd, "mcpServers": servers}
                    if self.add_dirs and info.session_capability("additionalDirectories"):
                        params["additionalDirectories"] = self.add_dirs
                    params.update(self.spec.system_prompt_params(info, self.system_append))
                    result = await conn.request("session/new", params, timeout=SESSION_OPEN_TIMEOUT)
                    new_sid = str((result or {}).get("sessionId") or "") or None
                    if not new_sid:
                        raise AcpError(-32603, "session/new returned no sessionId")
                # The saved handle stays until the new session is set up: a
                # setup that fails (a mode refused, an unanswered request)
                # leaves the chat on its old one, to be tried again.
                self._acp_session = new_sid or self.cli_session_id
                self._read_session_state(result if isinstance(result, Mapping) else {})
                await self._apply_config("model", self.model, startup=True)
                await self._apply_config("thought_level", self.spec.effort_value(self.effort), startup=True)
                try:
                    await self._apply_mode()
                except AcpModeRejected as exc:
                    wanted = _ACP_MODES.get(self.permission_mode, _ACP_NORMAL_MODE)
                    if self._mode_unknown or _mode_rank(self._agent_mode) > _mode_rank(wanted):
                        # The agent may be in a mode that does more without
                        # asking than the one the app shows: no turn runs.
                        raise
                    # It stays in a mode that asks at least as often: run, and
                    # the host's own answers still apply the shown mode.
                    logger.warning("ACP agent kept mode %s: %s", self._agent_mode, exc)
                if new_sid is not None:
                    if not conn.alive:
                        # Exited during setup, past any request that would
                        # have noticed: nothing set up, nothing adopted.
                        raise _SetupFailed(AcpConnectionClosed())
                    await self._adopt_session(new_sid, previous, lost)
            except BaseException:
                self._acp_session = None
                self._starting = False
                await self._stop_process()
                raise
            self._starting = False
            await self._report_models()

    async def _open_connection(self) -> tuple[AcpConnection, AgentInfo]:
        """Start the agent process and ``initialize`` (and sign in) on it."""
        conn = self._connection_factory(
            self.spec.argv, cwd=self.cwd, env=self.spec.env,
            on_notification=self._on_notification, on_request=self._on_request,
            stderr_sink=lambda line: logger.debug("acp agent: %s", line),
        )
        await conn.start()
        self._conn = conn
        info = await conn.initialize(self.spec.client_capabilities(), self.spec.client_info)
        self.cli_version = info.version or None
        if self.spec.auth_method:
            await conn.request("authenticate", self.spec.authenticate_params(), timeout=CONTROL_TIMEOUT)
        return conn, info

    async def _adopt_session(self, new_sid: str, previous: str | None, lost: str) -> None:
        """Make a set-up new agent session the chat's saved one.

        When it replaces a saved conversation, the warning the next turn shows
        is recorded first, against the new handle, so an engine that takes over
        before that turn (an evicted chat, a restart) still shows it once.
        """
        notice: str | None = None
        if previous:
            # The chat shows its history, but the agent starts without it:
            # say so in the chat, never silently.
            notice = ("The agent could not reopen its earlier conversation, so it starts fresh "
                      f"without the context of earlier messages ({lost[:200]}).")
        streak = (self._resume_failures, self._resume_error,
                  self._resume_versions, self._resume_extra)
        self._clear_resume_streak()
        failed: str | None = None
        outcome = Outcome.COMMITTED
        try:
            # Keyed to the new handle: harmless if that handle is not saved. A
            # replacement is never saved without its warning, or a chat
            # reopened before the next turn would continue it without saying
            # the agent lost its earlier context.
            if previous and not await self._save_resume_state(new_sid, notice=notice):
                failed = "this chat could not save the warning that the agent lost its earlier conversation"
            elif self._session is not None:
                outcome = await self._recorder.save_handle(self._session.session_id, new_sid)
                if outcome is not Outcome.COMMITTED:
                    failed = "this chat could not save the agent's new conversation"
        except asyncio.CancelledError:
            # Stopped mid-write: the store may hold either handle.
            self._handle_unknown = self._session is not None
            (self._resume_failures, self._resume_error,
             self._resume_versions, self._resume_extra) = streak
            raise
        if failed is not None:
            # Adopted unsaved, the live chat would continue a conversation a
            # restart cannot resume: nothing is adopted and the turn fails, to
            # be sent again on the saved session and its streak. A write that
            # may have landed makes the next setup ask the store which one it
            # holds (_settle_unknown_handle).
            self._handle_unknown = outcome is Outcome.UNKNOWN
            (self._resume_failures, self._resume_error,
             self._resume_versions, self._resume_extra) = streak
            raise _SetupFailed(AcpError(-32603, failed))
        self._handle_unknown = False
        self._context_reset = notice
        self.cli_session_id = new_sid

    async def _settle_unknown_handle(self) -> None:
        """After a handle write whose outcome is unknown, continue the
        conversation the store holds, the one a reopened chat would resume,
        with its own resume state (streak and unshown warning). A store that
        cannot say fails the setup: the turn fails, to be sent again."""
        if not self._handle_unknown or self._session is None:
            return
        try:
            held = await self._recorder.stored_handle(self._session.session_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — reported as the turn's error
            raise _SetupFailed(AcpError(
                -32603, "this chat could not read which agent conversation it saved")) from exc
        self._handle_unknown = False
        if held != self.cli_session_id:
            logger.warning("ACP session %s: continuing the agent conversation the store holds",
                           self._session.session_id)
            self.cli_session_id = held
            self._clear_resume_streak()
            self._context_reset = None
            self._resume_state_loaded = False
            # Its warning lives only in the store now: no turn runs on it
            # until that state has been read.
            self._resume_state_required = True

    async def _load_resume_state(self) -> None:
        """Carry on from the saved session's recorded resume state, once per
        engine (``RESUME_STATE_KIND``): its failure streak, and a reset warning
        a replaced engine recorded but never showed. Usually best-effort; after
        settling on the store's conversation it must be read (a failed read
        fails the setup and is tried again on the next turn)."""
        if self._resume_state_loaded or self._session is None:
            return
        self._resume_state_loaded = True
        handle = self.cli_session_id
        if not handle:
            self._resume_state_required = False
            return
        state: Mapping[str, Any] | None = None
        shown = False
        try:
            async for event in iter_events_of_class(self.store, self._session.session_id, 0,
                                                    (DelegatedDiagnostic,)):
                data = event.data if isinstance(event.data, Mapping) else {}
                if event.kind == RESUME_STATE_KIND and data.get("handle") == handle:
                    state, shown = data, False
                elif event.kind == CONTEXT_RESET_KIND:
                    shown = True
        except asyncio.CancelledError:
            if self._resume_state_required:
                self._resume_state_loaded = False
            raise
        except Exception as exc:  # noqa: BLE001 — the state only shortens a retry streak
            if self._resume_state_required:
                self._resume_state_loaded = False
                raise _SetupFailed(AcpError(
                    -32603, "this chat could not read the saved state of its agent conversation")) from exc
            logger.warning("could not read the ACP session's resume state", exc_info=True)
            return
        self._resume_state_required = False
        if state is None:
            return
        failures = state.get("failures")
        if isinstance(failures, int) and not isinstance(failures, bool) and failures > self._resume_failures:
            self._resume_failures = failures
            error = state.get("error")
            self._resume_error = str(error)[:200] if error else None
            versions = state.get("versions")
            if isinstance(versions, list):
                self._resume_versions = [str(v) for v in versions if v][-RESUME_VERSIONS_KEPT:]
            extra = state.get("extra_tries")
            if isinstance(extra, int) and not isinstance(extra, bool):
                self._resume_extra = max(self._resume_extra, extra)
        notice = state.get("notice")
        if notice and not shown and self._context_reset is None:
            self._context_reset = str(notice)

    def _note_resume_version(self) -> None:
        """Remember that the running agent version tried the saved session."""
        version = self.cli_version
        if not version:
            return
        if version in self._resume_versions:
            self._resume_versions.remove(version)
        self._resume_versions = [*self._resume_versions, version][-RESUME_VERSIONS_KEPT:]

    def _clear_resume_streak(self) -> None:
        """A resume worked, or the handle changed: nothing has failed yet."""
        self._resume_failures, self._resume_error = 0, None
        self._resume_versions, self._resume_extra = [], 0

    async def _save_resume_state(self, handle: str, *, notice: str | None = None) -> bool:
        """Record ``handle``'s resume state with the session's events and say
        whether the store took it. The retry streak alone is best-effort (this
        engine still holds it); a caller that saves a warning checks."""
        if self._session is None:
            return True
        sid = self._session.session_id
        if notice is None and handle == self.cli_session_id:
            # A newer state replaces the older one on reload: a warning not
            # yet shown for this handle goes with it.
            notice = self._context_reset
        try:
            await self._emit(DelegatedDiagnostic(
                session_id=sid, kind=RESUME_STATE_KIND,
                message="ACP agent session resume state (audit only)",
                data={"handle": handle, "failures": self._resume_failures,
                      "error": self._resume_error, "notice": notice,
                      "versions": list(self._resume_versions), "extra_tries": self._resume_extra}))
            await flush_events(self.store, sid)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — reported to the caller
            logger.warning("could not record the ACP session's resume state", exc_info=True)
            return False
        return True

    async def _report_models(self) -> None:
        """Tell ``on_models`` what the agent offers, when that changed."""
        if self._on_models is None or self._starting:
            return
        try:
            offered = self.spec.offered_models(self._config_options, self._acp_models)
            if not offered or offered == self._reported_models:
                return
            self._reported_models = offered
            outcome = self._on_models([dict(m) for m in offered], self.cli_version)
            if inspect.isawaitable(outcome):
                await outcome
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — a host's bookkeeping never fails a turn
            logger.warning("could not report the ACP agent's models", exc_info=True)

    def _model_not_offered(self) -> str | None:
        """What runs instead when the agent is not running the chosen model.

        The agent's current model (or "its default model" when it names
        none); None when it runs the chosen one, or says nothing about models.
        """
        wanted = self.model
        if not wanted or not self._config_options:
            return None
        option = next((o for o in self._config_options
                       if o.get("id") == "model" or o.get("category") == "model"), None)
        if option is None:
            return None
        choice = self.spec.config_value(self._config_options, "model", wanted)
        current = option.get("currentValue")
        if choice is not None and self._current_config(choice[0]) == choice[1]:
            return None
        return str(current) if current else "its default model"

    def _read_session_state(self, result: Mapping[str, Any]) -> None:
        options = result.get("configOptions")
        if isinstance(options, list):
            self._config_options = [o for o in options if isinstance(o, dict)]
        if isinstance(result.get("models"), Mapping):
            self._acp_models = result["models"]
        modes = result.get("modes") if isinstance(result.get("modes"), Mapping) else {}
        available = [str(m.get("id")) for m in modes.get("availableModes") or [] if isinstance(m, Mapping)]
        if not available:
            # A session/resume reply names the modes only as the "mode" config
            # option. Without this a resumed session never changes mode again.
            for option in self._config_options:
                if option.get("category") == "mode" or option.get("id") == "mode":
                    available = [str(v.get("value")) for v in option.get("options") or []
                                 if isinstance(v, Mapping)]
                    break
        self._modes = available
        current = modes.get("currentModeId")
        if not current:
            for option in self._config_options:
                if option.get("category") == "mode" or option.get("id") == "mode":
                    current = option.get("currentValue")
                    break
        self._agent_mode = str(current) if current else None

    def _current_config(self, config_id: str) -> str | None:
        for option in self._config_options:
            if option.get("id") == config_id:
                value = option.get("currentValue")
                return str(value) if value is not None else None
        return None

    async def _apply_config(self, kind: str, wanted: str | None, *, startup: bool = False) -> None:
        """Set one config option. A refusal keeps the agent's own choice. At
        ``startup`` an agent that exits or never answers fails the start
        (``_SetupFailed``): its session was never set up."""
        conn, sid = self._conn, self._acp_session
        if conn is None or not sid or not wanted:
            return
        choice = self.spec.config_value(self._config_options, kind, wanted)
        if choice is None:
            if self._config_options:
                logger.info("ACP agent offers no %s %r; keeping its own choice", kind, wanted)
            return
        config_id, value = choice
        if self._current_config(config_id) == value:
            return
        try:
            result = await conn.request("session/set_config_option",
                                        {"sessionId": sid, "configId": config_id, "value": value},
                                        timeout=CONTROL_TIMEOUT)
        except AcpError as exc:
            if startup and isinstance(exc, (AcpConnectionClosed, AcpTimeout)):
                raise _SetupFailed(exc) from exc
            logger.warning("ACP agent refused %s=%s: %s", config_id, value, exc.message)
            return
        if isinstance(result, Mapping) and isinstance(result.get("configOptions"), list):
            self._config_options = [o for o in result["configOptions"] if isinstance(o, dict)]
        else:
            for option in self._config_options:
                if option.get("id") == config_id:
                    option["currentValue"] = value

    async def _apply_mode(self) -> None:
        conn, sid = self._conn, self._acp_session
        if conn is None or not sid:
            return
        if not self._modes:
            # An agent that names no modes has only its own; the host's
            # answers to its permission requests carry Plan and Bypass.
            return
        mode = self.spec.mode_id(self.permission_mode, self._modes)
        label = _MODE_LABELS.get(self.permission_mode, self.permission_mode)
        if mode is None:
            raise AcpModeRejected(
                f"The agent has no mode that matches {label}, so it was not changed"
                f"{self._kept_mode_note()}.")
        try:
            await conn.request("session/set_mode", {"sessionId": sid, "modeId": mode}, timeout=CONTROL_TIMEOUT)
        except AcpTimeout as exc:
            # No answer is not a refusal: a late success can still switch it.
            # Its mode is unknown, so this process runs no further prompt
            # (``_ensure_process`` starts a new one, set to the recorded mode).
            self._agent_mode = None
            self._mode_unknown = True
            raise AcpModeRejected(
                f"The agent did not answer the switch to {label} ({exc.message}), so it was not changed; "
                "the agent is restarted in the previous mode before it does anything else.") from exc
        except AcpError as exc:
            raise AcpModeRejected(
                f"The agent refused to switch to {label} ({exc.message}), so it was not changed"
                f"{self._kept_mode_note()}.") from exc
        self._agent_mode = mode

    def _kept_mode_note(self) -> str:
        return f"; it stays in its {self._agent_mode} mode" if self._agent_mode else ""

    async def _cancel_remote(self, *, timeout: float | None = None) -> None:
        conn, sid = self._conn, self._acp_session
        if conn is not None and sid and conn.alive:
            # Bounded: an agent that does not read its input in time gets its
            # connection ended (``AcpConnection._write``), so the turn still
            # stops, its pending prompt failing as interrupted.
            with contextlib.suppress(AcpError):
                await conn.notify("session/cancel", {"sessionId": sid},
                                  timeout=CANCEL_WRITE_TIMEOUT if timeout is None else timeout)

    # ─── turns ──────────────────────────────────────────────────────────

    def _prompt_blocks(self, content: Sequence[Any]) -> list[dict[str, Any]]:
        images = bool(self._conn and self._conn.info and self._conn.info.prompt_images)
        blocks: list[dict[str, Any]] = []
        for block in content:
            if isinstance(block, Text) and block.text:
                blocks.append({"type": "text", "text": block.text})
            elif isinstance(block, Image):
                if images:
                    blocks.append({"type": "image", "mimeType": block.media_type, "data": block.data})
                else:
                    blocks.append({"type": "text", "text": "[an image was attached; this agent takes no images]"})
            elif isinstance(block, str) and block:
                blocks.append({"type": "text", "text": block})
        return blocks or [{"type": "text", "text": ""}]

    def _failure_event(self, sid: str, turn_id: str, exc: AcpError, *, prefix: str = "", **extra: Any) -> ErrorEvent:
        if not exc.auth_required:
            return ErrorEvent(session_id=sid, turn_id=turn_id, message=f"{prefix}{exc.message}", **extra)
        # The sign-in guidance replaces the agent's bare "Authentication
        # required". No HTTP status: nothing here was an HTTP call, and a
        # host would prefix one ("provider returned HTTP 401: ...").
        message = self.spec.auth_message(exc)
        return ErrorEvent(session_id=sid, turn_id=turn_id, message=message,
                          provider_message=message, **extra)

    async def _run_turn(self, op: UserTurn | Resume) -> None:
        meta = await self._ensure_session()
        sid = meta.session_id
        turn_id = new_id("turn")
        # The turn's prompt is stored (resumable): a retry's prompt already is,
        # even when reading it back fails.
        prompt_saved = isinstance(op, Resume)
        try:
            try:
                await self._ensure_process()
            except AcpError as exc:
                await self._emit(self._failure_event(sid, turn_id, exc, prefix="Could not start the agent: ",
                                                     retriable=isinstance(exc, (_ResumeFailed, _SetupFailed))))
                return
            except Exception as exc:  # noqa: BLE001 — missing binary, spawn failure
                await self._emit(ErrorEvent(session_id=sid, turn_id=turn_id,
                                            message=f"Could not start the agent: {exc}"))
                return
            if isinstance(op, Resume):
                # Retry: send the unanswered prompt at the head again.
                head = await self.store.get_node(sid, meta.head_node_id) if meta.head_node_id else None
                if (head is not None and head.message.role == "assistant" and head.parent_id
                        and (head.message.provider_meta or {}).get("interrupted")):
                    # A reply cut off by an error is not an answer (as in native.py).
                    head = await self.store.get_node(sid, head.parent_id)
                if head is None or head.message.role != "user":
                    await self._emit(ErrorEvent(session_id=sid, turn_id=turn_id,
                                                message="Nothing to resume: the last message was answered."))
                    return
                user_node = head
                content = [b for b in head.message.content if isinstance(b, (Text, Image))]
                if op.context_note:
                    content.append(Text(op.context_note))
            else:
                content = [Text(op.content)] if isinstance(op.content, str) else list(op.content)
                user_node = SessionNode(
                    node_id=new_id("node"), parent_id=op.parent_node_id or meta.head_node_id,
                    message=Message(role="user", content=content, context_pin=op.context_pin),
                    **({"ts": op.accepted_at} if op.accepted_at is not None else {}),
                )
                await self.store.append(sid, user_node)
                prompt_saved = True
            await self._emit(TurnStarted(session_id=sid, node_id=user_node.node_id, turn_id=turn_id,
                                         model=self.model or self._current_config("model") or "",
                                         provider=self.provider, source=op.source))
            notice = self._context_reset
            if notice:
                await self._emit(DelegatedDiagnostic(session_id=sid, turn_id=turn_id,
                                                     kind=CONTEXT_RESET_KIND, message=notice))
                # Only once shown: a refused notice is shown by the next turn.
                self._context_reset = None
            if self._interrupted.is_set():
                await self._emit(Interrupted(session_id=sid, node_id=user_node.node_id, turn_id=turn_id))
                return
            instead = self._model_not_offered()
            if instead is not None:
                # The agent does not offer the chosen model (or refused it): it
                # runs its own. The host shows which, in the chat, and labels
                # the reply with it.
                await self._emit(ModelServed(session_id=sid, turn_id=turn_id,
                                             requested_model=self.model or "", served_model=instead,
                                             provider=self.provider, rerouted=True, reason="not_offered"))
            if not isinstance(op, Resume):  # a retry's prompt is journaled already
                self._journal_event("user", content)
            await self._drive(sid, turn_id, user_node, content)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — every turn ends on a terminal event
            logger.warning("ACP turn failed", exc_info=True)
            # The native loop's words, never repr(exc): the owner reads this,
            # and a Task stores it as the worker's outcome. A prompt whose own
            # insert failed is not resumable: the words say to send it again.
            from fluid.engine.delegated import _engine_failure_message

            message, _transient = _engine_failure_message(exc, prompt_saved=prompt_saved)
            await self._emit(ErrorEvent(session_id=sid, turn_id=turn_id, message=message))
        finally:
            self._steering_open = False
            self._mapper = None
            self._steer_requests = []
            self._stop_reason = None
            with contextlib.suppress(Exception):
                await flush_events(self.store, sid)

    async def _drive(self, sid: str, turn_id: str, user_node: SessionNode, content: list[Any]) -> None:
        conn = self._conn
        assert conn is not None and self._acp_session is not None
        mapper = TurnMapper(session_id=sid, turn_id=turn_id, bridged_name=self._bridged_name,
                            unwrap_bridged=self._unwrap_bridged)
        self._mapper = mapper
        self._turn_unsaved = None
        # The model this prompt goes to, stored on its replies (#1643): a
        # switch while the turn runs applies to the next prompt.
        answered_by = self._served_model()
        self._steering_open = True
        failure: AcpError | None = None
        result: Any = None
        try:
            # A stop that came while the process was starting: nothing is sent.
            if self._stop_reason is None:
                result = await conn.request("session/prompt", {
                    "sessionId": self._acp_session, "prompt": self._prompt_blocks(content),
                })
        except AcpError as exc:
            failure = exc
        if failure is not None:
            # The turn failed: nothing joins it, and a steer still waiting on
            # the agent is called off before the mapper is drained, so a peer
            # message it placed is withdrawn (no receipt, the host keeps its
            # copy) rather than stored as delivered.
            self._steering_open = False
        # Steering prompts sent during the turn end with it, one that arrives
        # while an earlier one is awaited included; every one is settled
        # (taken with its receipt, or withdrawn) before the turn is stored.
        await self._settle_steers(call_off=failure is not None)
        # Nothing joins the turn from here: the mapper is drained next, and a
        # message taken after that would get a receipt (so the host retires its
        # copy) with no place left in the stored turn. ``_steer`` refuses it
        # instead, and the host keeps it for when the turn has settled. No
        # await sits between the last check in ``_settle_steers`` and this line.
        self._steering_open = False
        trailing, segments = mapper.finish()
        for event in trailing:
            await self._emit(event)
        parent = user_node
        reply: list[Any] = []
        for role, blocks in segments:
            meta = {"model": answered_by} if role == "assistant" and answered_by else {}
            node = SessionNode(node_id=new_id("node"), parent_id=parent.node_id,
                               message=Message(role="assistant" if role == "assistant" else "user",
                                               content=blocks, provider_meta=meta))
            await self.store.append(sid, node)
            parent = node
            if role == "assistant":
                reply.extend(blocks)
        if failure is None:
            self._journal_event("assistant", reply)
        usage, cost = self._usage(result, mapper)
        if usage:
            await self._emit(Usage(session_id=sid, turn_id=turn_id,
                                   input_tokens=usage.get("input_tokens", 0),
                                   output_tokens=usage.get("output_tokens", 0),
                                   cache_read_tokens=usage.get("cache_read_tokens", 0),
                                   cache_creation_tokens=usage.get("cache_creation_tokens", 0),
                                   raw={"acp_usage": (result or {}).get("usage") if isinstance(result, Mapping) else None}))
        stopped, self._stop_reason = self._stop_reason, None
        if stopped:
            await self._stop_process()
            await self._emit(ErrorEvent(session_id=sid, turn_id=turn_id, message=stopped,
                                        usage=usage, cost_usd=cost))
            return
        if failure is not None:
            if self._interrupted.is_set():
                await self._emit(Interrupted(session_id=sid, node_id=parent.node_id, turn_id=turn_id))
                return
            if not conn.alive:
                await self._stop_process()
            await self._emit(self._failure_event(sid, turn_id, failure, usage=usage, cost_usd=cost))
            return
        stop = str((result or {}).get("stopReason") or "end_turn") if isinstance(result, Mapping) else "end_turn"
        # An agent's own "cancelled" after a request it got no allow for,
        # with no reply, is that failure; _silent_end is None once the host
        # interrupted, so a host interrupt stays an interruption.
        if (stop == "cancelled" and not self._silent_end(mapper)) or (
                self._interrupted.is_set() and stop != "end_turn"):
            await self._emit(Interrupted(session_id=sid, node_id=parent.node_id, turn_id=turn_id,
                                         usage=usage, cost_usd=cost))
            return
        reported = self.spec.turn_failure(mapper.text)
        if reported:
            await self._emit(ErrorEvent(session_id=sid, turn_id=turn_id, message=reported,
                                        provider_message=" | ".join(conn.stderr_tail[-3:]) or None,
                                        usage=usage, cost_usd=cost))
            return
        if stop == "refusal":
            await self._emit(ErrorEvent(session_id=sid, turn_id=turn_id,
                                        message="The agent refused this request.", usage=usage, cost_usd=cost))
            return
        silent = self._silent_end(mapper)
        if silent:
            await self._emit(ErrorEvent(session_id=sid, turn_id=turn_id, message=silent,
                                        usage=usage, cost_usd=cost))
            return
        unsaved, self._turn_unsaved = self._turn_unsaved, None
        if unsaved is not None:
            await self._emit(ErrorEvent(
                session_id=sid, turn_id=turn_id, usage=usage, cost_usd=cost,
                message=f"the turn stopped because this chat could not save part of it ({unsaved}).",
            ))
            return
        await self._emit(TurnComplete(session_id=sid, node_id=parent.node_id, turn_id=turn_id,
                                      stop_reason=stop, num_model_calls=1 if mapper.text or segments else 0,
                                      usage=usage, cost_usd=cost))

    def _silent_end(self, mapper: TurnMapper) -> str | None:
        """Why a turn that ended with no reply right after a refused or failed
        tool call failed, or None when it did not end that way.

        agy ends its turn when a permission request is rejected, as if a
        person said no: its other open calls fail and no reply comes. Read as
        a completed turn, a delegate's parent got an empty report and took
        the task as done (issue #1751). The text is chosen here: a fixed
        phrase and a tool name the engine resolved, never the agent's output
        or the host's denial (which can quote the call's input).
        """
        if mapper.stalled is None or mapper.text.strip() or self._interrupted.is_set():
            return None
        phrase, tool = mapper.stalled
        return f"The agent ended its turn without a reply after {phrase.format(self._plain_tool_name(tool))}."

    @staticmethod
    def _plain_tool_name(name: str) -> str:
        """``name`` when host code wrote it (``_HOST_TOOL_NAMES``), else "a tool"."""
        return name if name in _HOST_TOOL_NAMES else "a tool"

    @staticmethod
    def _note_refusal(mapper: TurnMapper | None, phrase: str, name: str) -> None:
        """A refused request is the turn's last step until it recovers."""
        if mapper is not None:
            mapper.stalled = (phrase, name)

    def _journal_event(self, kind: str, blocks: Sequence[Any]) -> None:
        """Hand one turn's user text or reply to the learner journal. Never
        raises: learning never breaks a turn."""
        if self._journal is None:
            return
        try:
            if kind == "user":
                self._journal.begin_turn()
            text = " ".join(b.text for b in blocks if isinstance(b, Text)).strip()
            self._journal.record_event(kind, text, self.model or self._current_config("model"))
        except Exception:  # noqa: BLE001
            logger.debug("ACP journal %s record failed", kind, exc_info=True)

    @staticmethod
    def _usage(result: Any, mapper: TurnMapper) -> tuple[dict[str, int], float | None]:
        """Only what the agent reported: never estimated."""
        usage: dict[str, int] = {}
        raw = result.get("usage") if isinstance(result, Mapping) else None
        if isinstance(raw, Mapping):
            for ours, theirs in (("input_tokens", "inputTokens"), ("output_tokens", "outputTokens"),
                                 ("cache_read_tokens", "cachedReadTokens"),
                                 ("cache_creation_tokens", "cachedWriteTokens"),
                                 ("thinking_tokens", "thoughtTokens"), ("total_tokens", "totalTokens")):
                value = raw.get(theirs)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    usage[ours] = int(value)
        cost: float | None = None
        update = mapper.usage_update or {}
        amount = update.get("cost") if isinstance(update.get("cost"), Mapping) else None
        if amount and str(amount.get("currency") or "").upper() == "USD":
            value = amount.get("amount")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                cost = float(value)
        return usage, cost

    async def _steer(self, text: str, steer_id: str | None, origin: str, *, sender: str | None = None) -> None:
        """Send ``text`` into the running turn as a further prompt.

        The user's own steer goes as their plain words: here it is a prompt of
        its own, not text inside a tool result. A harness notice and another
        agent's message go in the marker the other engines use for them
        (``SteerDelivery.render``), so neither reads as the user speaking, and
        the receipt has the same shape (``from`` names a peer).
        """
        from fluid.engine.native import _steer_receipt
        from fluid.messages.content import SteerDelivery

        conn, sid = self._conn, self._acp_session
        running = (self._turn_task is not None and not self._turn_task.done()
                   and self._mapper is not None and self._steering_open)
        if not running or conn is None or not sid:
            raise RuntimeError("no running turn to steer")
        from fluid.tools.hardening import defang_harness_markers

        # A marked body is defanged first (delegated's ``_write_stdin_steer``
        # does the same): part of a notice can be text a sub-agent wrote.
        prompt = (text if sender is None and origin == "user"
                  else SteerDelivery(text=defang_harness_markers(text), origin=origin,
                                     sender=sender).render().strip())
        mapper = self._mapper
        assert mapper is not None
        receipt = _steer_receipt(steer_id, text, sender, origin)
        # The steer before this one: its receipt goes first.
        before = self._steer_requests[-1] if self._steer_requests else None
        order = self._steer_order
        holding = False

        def let_next_send() -> None:
            nonlocal holding
            if holding:
                holding = False
                order.release()

        async def deliver() -> None:
            # The receipt tells the host the message is delivered (it retires
            # its queued copy), so it goes only once the agent has taken the
            # prompt. Refused (busy, an error, the connection gone) or never
            # answered, there is none: the host keeps the message and sends it
            # as a turn of its own.
            nonlocal holding
            placed: tuple[str, list[Any]] | None = None
            try:
                # In the order the steers came: this task is created (and so
                # queues for the lock) before any later one. The next steer
                # may send once this prompt is written, not answered.
                await order.acquire()
                holding = True
                if sender is not None:
                    # Stored where it joined, as native stores a peer's
                    # message; the user's steer and a notice are placed from
                    # the receipt instead. Placed here, inside the task the
                    # turn settles, so a turn that fails meanwhile (even while
                    # the block before it is written) withdraws it.
                    if self._mapper is not mapper or not self._steering_open:
                        return
                    events, placed = mapper.interjection(prompt)
                    for event in events:
                        await self._emit(event)
                await conn.request("session/prompt", {
                    "sessionId": sid, "prompt": [{"type": "text", "text": prompt}],
                }, on_sent=let_next_send)
                let_next_send()
                if before is not None:
                    # Receipts in the same order (an earlier one still
                    # unanswered holds this one until it settles).
                    await asyncio.wait({before})
            except AcpError as exc:
                logger.info("ACP agent did not take a steer (%s); the host keeps it", exc.message)
                if placed is not None:
                    mapper.withdraw(placed)
                return
            except asyncio.CancelledError:
                if placed is not None:
                    mapper.withdraw(placed)
                raise
            except Exception:  # noqa: BLE001 — not delivered: the host keeps it
                logger.warning("could not deliver a steer; the host keeps it", exc_info=True)
                if placed is not None:
                    mapper.withdraw(placed)
                return
            finally:
                let_next_send()  # refused, failed or cancelled before writing
            # Taken after the turn closed (no place left in it): no receipt,
            # and nothing of it stays in the turn as delivered.
            if self._mapper is mapper and self._steering_open:
                await self._emit(SteerDelivered(session_id=self.session_id, turn_id=mapper.turn_id,
                                                steers=[receipt]))
            elif placed is not None:
                mapper.withdraw(placed)

        self._steer_requests.append(asyncio.create_task(deliver()))

    async def _settle_steers(self, *, call_off: bool) -> None:
        """Wait for every steer of the turn to be taken or refused, at most
        ``STEER_WAIT`` each; ``call_off`` (the turn failed) cancels the ones
        still waiting at once. A cancelled delivery withdraws what it placed."""
        if call_off:
            # All at once, before any await: none is taken in the meantime.
            for task in self._steer_requests:
                task.cancel()
        waited = 0
        while waited < len(self._steer_requests):
            task = self._steer_requests[waited]
            waited += 1
            done, _ = await asyncio.wait({task}, timeout=STEER_WAIT)
            if not done:
                task.cancel()
                await asyncio.wait({task}, timeout=TURN_CANCEL_WAIT)

    # ─── agent → client ─────────────────────────────────────────────────

    async def _on_notification(self, method: str, params: dict[str, Any]) -> None:
        if method != "session/update":
            return
        update = params.get("update") if isinstance(params.get("update"), Mapping) else None
        mapper = self._mapper
        if update is None:
            return
        if update.get("sessionUpdate") == "usage_update":
            self._note_context(update)
        if mapper is None:
            # Between turns: keep config / mode changes, drop content.
            kind = update.get("sessionUpdate")
            if kind == "config_option_update" and isinstance(update.get("configOptions"), list):
                self._config_options = [o for o in update["configOptions"] if isinstance(o, dict)]
                await self._report_models()
            elif kind == "current_mode_update" and update.get("currentModeId"):
                self._agent_mode = str(update["currentModeId"])
            return
        if update.get("sessionUpdate") == "current_mode_update" and update.get("currentModeId"):
            self._agent_mode = str(update["currentModeId"])
        for event in mapper.map_update(update):
            await self._record_update(event)
        if mapper.config_options is not None:
            self._config_options, mapper.config_options = mapper.config_options, None
            await self._report_models()

    async def _on_request(self, method: str, params: dict[str, Any]) -> Any:
        if method == "session/request_permission":
            return await self._permission(params)
        if method in ("elicitation/create", "session/elicitation"):
            return await self._elicit(params)
        raise RpcFailure(-32601, f"{method} is not supported by this client")

    async def _policy_denial(self, name: str, data: dict[str, Any], *, unmapped_kind: bool = False,
                             bare_bridge_name: bool = False) -> str | None:
        """``unmapped_kind``: the call's kind is none of the agent's own
        tools (``KIND_TOOL_NAMES``); ``bare_bridge_name``: a bridged name
        read off a bare tool name (``_bridge_qualified``). Each is told to a
        policy that takes it."""
        if self.tool_policy is None:
            return None
        try:
            extra: dict[str, Any] = {"cwd": self.cwd} if _accepts(self.tool_policy, "cwd") else {}
            if unmapped_kind and _accepts(self.tool_policy, "unmapped_kind"):
                extra["unmapped_kind"] = True
            if bare_bridge_name and _accepts(self.tool_policy, "bare_bridge_name"):
                extra["bare_bridge_name"] = True
            verdict = await asyncio.to_thread(self.tool_policy, name, data, **extra)
            if inspect.isawaitable(verdict):
                verdict = await verdict
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — fails closed
            logger.error("tool policy failed for %s; denying the call", name, exc_info=True)
            return f"tool policy error ({type(exc).__name__}); call refused"
        return verdict or None

    @staticmethod
    def _option(options: Sequence[Mapping[str, Any]], *kinds: str) -> str | None:
        for kind in kinds:
            for option in options:
                if option.get("kind") == kind and option.get("optionId"):
                    return str(option["optionId"])
        return None

    async def _permission(self, params: dict[str, Any]) -> dict[str, Any]:
        call = params.get("toolCall") if isinstance(params.get("toolCall"), Mapping) else {}
        options = [o for o in params.get("options") or [] if isinstance(o, Mapping)]
        cancelled = {"outcome": {"outcome": "cancelled"}}

        def chose(*kinds: str) -> dict[str, Any]:
            option_id = self._option(options, *kinds)
            return {"outcome": {"outcome": "selected", "optionId": option_id}} if option_id else cancelled

        mapper = self._mapper
        if mapper is not None:
            # The prompt's own tool card: start it now so the transcript
            # shows what is being asked about.
            for event in mapper.map_update({"sessionUpdate": "tool_call", **call}):
                await self._record_update(event)
        # Judged by the request's own payload alone: a request carrying only
        # an id names an unknown tool, never the call announced before it.
        name, data, titled = (mapper or TurnMapper(
            session_id="", turn_id="", bridged_name=self._bridged_name, unwrap_bridged=self._unwrap_bridged,
        )).tool_name_and_input(call)
        # Allowed once only, even when the owner chose "always": for CallTool,
        # the agent would remember CallTool itself and stop asking for every
        # tool behind it; for a name read off a title, the agent picks what
        # it remembers. The host's saved rule keys on the real tool.
        once_only = titled or self._is_call_proxy(call)

        def allow(*kinds: str) -> dict[str, Any]:
            answer = chose(*kinds or (("allow_once",) if once_only else ("allow_once", "allow_always")))
            if answer is cancelled:
                # No allow the agent offered may be given: as good as a "no".
                self._note_refusal(mapper, "the permission request for {} could not be allowed", name)
            return answer

        if self._interrupted.is_set():
            return cancelled
        if self._is_load_proxy(name):
            # Reads schemas of tools this session is served, nothing else:
            # the counterpart of ToolSearch, which no leg asks the owner about.
            return allow("allow_once", "allow_always")
        denial = await self._policy_denial(
            name, data, unmapped_kind=str(call.get("kind") or "other") not in KIND_TOOL_NAMES,
            bare_bridge_name=name.startswith(f"mcp__{BUNDLED_SERVER_NAME}__") and not self._bridge_qualified(call))
        if denial:
            logger.info("ACP permission for %s refused by policy: %s", name, denial)
            if mapper is not None and call.get("toolCallId"):
                # The card says why (as the delegated leg's PreToolUse denial
                # does), not just "failed": the agent only hears "rejected".
                for event in mapper.map_update({
                    "sessionUpdate": "tool_call_update", "toolCallId": call["toolCallId"],
                    "status": "failed",
                    "content": [{"type": "content", "content": {"type": "text", "text": denial}}],
                }):
                    await self._emit(event)
            self._note_refusal(mapper, "{} was refused by the session's tool rules", name)
            return chose("reject_once", "reject_always")
        if self.permission_mode == "bypassPermissions":
            return allow()
        if self.permission_mode == "plan":
            self._note_refusal(mapper, "{} was refused in Plan mode", name)
            return chose("reject_once", "reject_always")
        request_id = new_id("perm")
        tool_use_id = str(call.get("toolCallId") or request_id)
        fut: asyncio.Future[RespondPermission] = asyncio.get_running_loop().create_future()
        self._pending_permissions[request_id] = fut
        try:
            watched = self._session is not None and self.bus.subscriber_count(self.session_id) > 0
            timeout = PERMISSION_TIMEOUT if watched else UNWATCHED_PERMISSION_TIMEOUT
            await self._emit(PermissionRequest(
                session_id=self.session_id, turn_id=mapper.turn_id if mapper else None,
                request_id=request_id, tool_use_id=tool_use_id, name=name, input=data,
                risk="write" if str(call.get("kind")) in ("edit", "delete", "move", "execute") else "safe",
                reason=str(call.get("title") or "") or None,
            ))
            try:
                response = await asyncio.wait_for(fut, timeout=timeout)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                if self._interrupted.is_set():
                    return cancelled
                self._note_refusal(mapper, "the permission request for {} got no answer in time", name)
                return chose("reject_once", "reject_always")
        finally:
            self._pending_permissions.pop(request_id, None)
        if response.decision == "allow_always" and not once_only:
            return allow("allow_always", "allow_once")
        if response.decision in ("allow", "allow_always"):
            return allow()
        self._note_refusal(mapper, "the permission request for {} was refused", name)
        return chose("reject_once", "reject_always")

    async def _elicit(self, params: dict[str, Any]) -> dict[str, Any]:
        mapper = self._mapper
        if self._session is None:
            raise RpcFailure(INVALID_PARAMS, "no session")
        message = str(params.get("message") or "The agent has a question.")
        schema = params.get("requestedSchema") if isinstance(params.get("requestedSchema"), Mapping) else None
        request_id = new_id("question")
        fut: asyncio.Future[RespondQuestion] = asyncio.get_running_loop().create_future()
        self._pending_questions[request_id] = fut
        try:
            # A blocking question the agent waits on. Named as fluid's AskUser,
            # not the CLI's AskUserQuestion: hosts post an AskUserQuestion and
            # deny it at once, which would answer the agent with nothing.
            await self._emit(QuestionRequest(
                session_id=self.session_id, turn_id=mapper.turn_id if mapper else None,
                request_id=request_id, tool_use_id=request_id, name="AskUser",
                message=message, schema=dict(schema) if schema else None,
            ))
            try:
                answer = await asyncio.wait_for(fut, timeout=QUESTION_TIMEOUT)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                return {"action": "cancel"}
        finally:
            self._pending_questions.pop(request_id, None)
        await self._emit(QuestionAnswered(session_id=self.session_id, turn_id=mapper.turn_id if mapper else None,
                                          request_id=request_id, answer=answer.answer,
                                          user_answered=answer.user_answered))
        return {"action": "accept", "content": _elicitation_content(answer.answer, schema)}


    async def _bridge_input(self, name: str, marker: Any) -> dict[str, Any] | None:
        """Ask the owner a bridged tool's input_required questions, one card each.

        The bridge re-runs the tool with these answers (fluid.tools.mrtr), as
        the native loop does. None, which the bridge reports as an interrupted
        round-trip, when the turn is interrupted or no answer comes in time.
        """
        mapper = self._mapper
        if self._session is None or mapper is None:
            return None
        answers: dict[str, Any] = {}
        user_answered = False
        for server_req_id, descriptor in (marker.requests or {}).items():
            desc = descriptor if isinstance(descriptor, Mapping) else {}
            request_id = new_id("question")
            fut: asyncio.Future[RespondQuestion] = asyncio.get_running_loop().create_future()
            self._pending_questions[request_id] = fut
            try:
                if self._interrupted.is_set():
                    return None
                # Posted as AskUser, as _elicit does: hosts answer questions
                # only for that name and treat any other as a permission card,
                # whose approval carries no answer. The text names the tool.
                await self._emit(QuestionRequest(
                    session_id=self.session_id, turn_id=mapper.turn_id, request_id=request_id,
                    tool_use_id=request_id, name="AskUser",
                    message=f"{name} asks: {desc.get('message') or 'it needs input to continue.'}",
                    schema=dict(desc["schema"]) if isinstance(desc.get("schema"), Mapping) else None,
                ))
                # Interrupt cancels the future; wait() never raises for that.
                await asyncio.wait({fut}, timeout=QUESTION_TIMEOUT)
                if not fut.done() or fut.cancelled():
                    return None
                answer = fut.result()
            finally:
                self._pending_questions.pop(request_id, None)
            await self._emit(QuestionAnswered(session_id=self.session_id, turn_id=mapper.turn_id,
                                              request_id=request_id, answer=answer.answer,
                                              user_answered=answer.user_answered))
            answers[server_req_id] = answer.answer
            user_answered = user_answered or bool(answer.user_answered)
        if user_answered:
            answers["__user_answered__"] = True
        return answers


def _elicitation_content(answer: Any, schema: Mapping[str, Any] | None) -> dict[str, Any]:
    """The host's answer in the shape the agent asked for."""
    if isinstance(answer, Mapping):
        return dict(answer)
    props = (schema or {}).get("properties") if isinstance((schema or {}).get("properties"), Mapping) else {}
    key = next(iter(props), "answer") if props else "answer"
    return {key: answer if isinstance(answer, (str, int, float, bool)) else str(answer)}
