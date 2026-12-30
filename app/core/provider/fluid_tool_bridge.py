"""fluid_tool_bridge: the app's in-process ``@tool`` servers on fluid's ToolRegistry.

The app's tool modules (``app.mcp.inproc``: ``@tool`` handlers assembled by
``create_tool_server``) share their surface with fluid's ``fluid.tools.inproc``,
and ``ToolRegistry._normalize`` accepts the SDK result envelope
(``{"content": [{"type": "text", "text": ...}]}``), so conversion is mechanical.

``register_recorded_sdk_servers`` (called by the harness adapter) re-registers
every recorded in-proc server with per-tool risk classes. The lower-level
converters are ``sdk_tool_to_inproc`` and ``register_sdk_tools``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from types import SimpleNamespace
from typing import Any, Callable, Iterable, List, Mapping, Optional

from fluid.tools.inproc import InprocServer, InprocTool, create_inproc_server
from fluid.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)


def _input_schema(schema: Any) -> dict:
    from fluid.tools.inproc import input_schema
    return input_schema(schema)


def sdk_tool_to_inproc(
    sdk_tool: Any, *, risk: str = "safe",
    classify_risk: Optional[Callable[[dict], str]] = None,
) -> InprocTool:
    """Convert one Claude-Agent-SDK ``@tool`` object into a fluid ``InprocTool``.

    The SDK ``@tool`` decorator yields an object with ``.name``, ``.description``,
    ``.input_schema`` and ``.handler`` (an ``async def(args: dict)``) — the exact
    shape fluid's ``InprocTool`` needs. Attribute access is defensive so this also
    works with any duck-typed equivalent.
    """
    name = getattr(sdk_tool, "name", None)
    handler = getattr(sdk_tool, "handler", None)
    if name is None or handler is None:
        raise TypeError(
            f"not an SDK @tool object (missing name/handler): {sdk_tool!r}"
        )
    return InprocTool(
        name=name,
        description=getattr(sdk_tool, "description", "") or "",
        input_schema=_input_schema(getattr(sdk_tool, "input_schema", None)),
        handler=handler,
        risk=risk,
        classify_risk=classify_risk,
        discoverable=getattr(sdk_tool, "discoverable", True),
    )


def register_sdk_tools(
    registry: ToolRegistry,
    server_name: str,
    sdk_tools: Iterable[Any],
    *,
    version: str = "1.0.0",
    risk_map: Optional[Mapping[str, str]] = None,
    default_risk: str = "safe",
    defer: bool = False,
    call_timeouts: Optional[Mapping[str, Optional[float]]] = None,
    risk_classifiers: Optional[Mapping[str, Callable[[dict], str]]] = None,
) -> InprocServer:
    """Convert + register in one call. Each tool surfaces as
    ``mcp__<server_name>__<tool>`` (fluid's naming, matching Claude Code).

    ``default_risk`` applies to tools absent from ``risk_map`` — used by
    servers whose tool set is dynamic (connector gateway tools on ``builtins``,
    the ProviderAgent tool) so unknown tools default to gated, not open.

    ``defer=True`` registers the server's tools in fluid's deferred tier
    (announced by name + one-line description, schema loaded on demand via
    ToolSearch) instead of pushing every schema into the prompt prefix.

    ``call_timeouts`` ({tool name: seconds or None}) replaces the registry's
    per-call bound for the named tools (see ``ToolRegistry.register_inproc``).

    ``risk_classifiers`` ({tool name: fn(input) -> risk}) lowers the risk of
    individual calls below the tool's static risk (``ToolSpec.classify_risk``).
    """
    risk_map = risk_map or {}
    risk_classifiers = risk_classifiers or {}
    tools: List[InprocTool] = [
        sdk_tool_to_inproc(
            t, risk=risk_map.get(getattr(t, "name", ""), default_risk),
            classify_risk=risk_classifiers.get(getattr(t, "name", "")),
        )
        for t in sdk_tools
    ]
    server = create_inproc_server(server_name, tools, version=version)
    if call_timeouts:
        registry.register_inproc(server, defer=defer, call_timeouts=call_timeouts)
    else:
        registry.register_inproc(server, defer=defer)
    return server


# ─── Per-server risk classification ───────────────────────────────────────────
#
# The app assembles five in-proc SDK servers (query_options / app_config_sdk
# aggregate the individual app/mcp modules into these):
#
#   builtins        builtin_tools.py  (+ dynamic connector gateway tools)
#   app-config      app_config_sdk.py (aggregates all config_* modules)
#   ai-tools        ai_tools_sdk.py
#   computer-use    computer_use_sdk.py
#   provider-agent  provider_agent_sdk.py
#
# Every server passes through sdk_compat.patch_sdk_server, which records the
# raw @tool objects (see provider/sdk_tool_records.py);
# ``register_recorded_sdk_servers`` below re-registers them on a fluid
# ToolRegistry with the risk classifications here, so fluid's PermissionEngine
# gates writes/deletes the way the SDK path's permission callback did.

def _google_read_tools() -> tuple[str, ...]:
    from app.core.google_workspace.tools import CAPABILITY_TOOLS, STATUS_TOOL

    reads = (name for capability, names in CAPABILITY_TOOLS.items() if capability.endswith(".read")
             for name in names)
    return (*reads, STATUS_TOOL)


BUILTINS_RISK_MAP: Mapping[str, str] = {
    # The delegated leg's app-memory bridge — same risk fluid assigns the
    # bare-named originals. Explicit memory writes require the write policy.
    "Remember": "write",
    "Forget": "write",
    "Recall": "safe",
    "SessionSearch": "safe",
    "SessionView": "safe",
    "ListSessions": "safe",
    "MessageSession": "write",
    "StartSession": "write",
    "SettleSession": "write",
    "HandOffSession": "write",
    "WorkingRecord": "write",
    "UnsettleSession": "write",
    "ArchiveSession": "write",
    # Agent messaging with this session's Task workers and its parent — the
    # same risk fluid's bare-named originals carry.
    "ListAgents": "safe",
    "SendMessage": "write",
    "ScheduleWakeup": "safe",
    "NotifyDevices": "safe",
    # Listing the session's authorized phones reads state only. A phone
    # action changes the device, so it keeps the write gate (and most
    # actions also wait for an on-phone Allow).
    "AndroidDevices": "safe",
    "AndroidAction": "write",
    # Monitor runs a host shell command; fluid rates its own Monitor "write".
    "Monitor": "write",
    "TaskOutput": "safe",
    "TaskGet": "safe",
    "TaskList": "safe",
    "TaskStop": "write",
    "CronList": "safe",
    "CronCreate": "write",
    "CronDelete": "destructive",
    # The owner agent's actions (app.core.action_tools), in its conversation
    # and work runs only: no permission prompt on any lane, and saved
    # permission rules do not apply to these two tools. The action card and
    # the owner's own typed decision are the consent: PrepareAction only
    # stores a card, which is the ask; DecideAction acts only when the owner's
    # live message is exactly the decision, which its server-side gate checks.
    "PrepareAction": "safe",
    "DecideAction": "safe",
    "GetAppErrors": "safe",
    "GetAppLogs": "safe",
    "GetUsage": "safe",
    # Its handler is the consent gate: it acts only on the owner's own typed
    # request or their yes on its card, in every mode
    # (app.core.agent_usage_reset). A write gate here would ask twice.
    "UseUsageReset": "safe",
    "DeployStatus": "safe",
    # Plugins (app/mcp/plugin_tools.py). An install lands switched off and
    # pending; the owner enables it in Settings, so this gate is the first
    # of two.
    "FindPlugins": "safe",
    "CheckPlugin": "safe",
    "InstallPlugin": "write",
    "WorktreeReport": "safe",
    # Shows a page in this chat: it changes nothing, and reads a file only
    # where the chat may read without asking (app.core.show_page).
    "ShowPage": "safe",
    "ToolSearch": "safe",
    "RemoteTrigger": "write",
    # Dispatching an agent spawns a session that can act — gated like a write.
    "Task": "write",
    # A workflow of Task dispatches; its status action only reads
    # (BUILTINS_RISK_CLASSIFIERS), as on fluid's own Swarm.
    "Swarm": "write",
    # Google's read tools and the sign-in status only read
    # (app/core/google_workspace/tools.py); gmail_create_draft is not here and
    # keeps the default write gate.
    **{name: "safe" for name in _google_read_tools()},
}

# Per-call risk for builtins whose actions differ (``register_sdk_tools``).
def _swarm_risk(data: dict) -> str:
    from fluid.tools.builtins.swarm import SPEC

    return SPEC.classify_risk(data)


BUILTINS_RISK_CLASSIFIERS: Mapping[str, Callable[[dict], str]] = {
    "Swarm": _swarm_risk,
    "WorkingRecord": lambda data: "safe" if data.get("action") in ("list", "get") else "write",
}

# Dynamic gateway tools (per-connector, e.g. sending messages through a linked
# service) also land on the builtins server — unknown names default to "write".
BUILTINS_DEFAULT_RISK = "write"


def _classify_app_config(name: str) -> str:
    if name.startswith(("delete", "remove")):
        return "destructive"
    if name.startswith(("list", "get")):
        return "safe"
    # create*/update*/toggle*/add*/test*/trigger* mutate app configuration.
    return "write"


APP_CONFIG_RISK_MAP: Mapping[str, str] = {
    name: _classify_app_config(name)
    for name in (
        "getConfigCapabilities", "listHooks", "getHook", "createHook",
        "updateHook", "deleteHook", "toggleHook", "testHook",
        "listAutomations", "getAutomation", "getAutomationRuns",
        "createAutomation", "updateAutomation", "deleteAutomation",
        "toggleAutomation", "triggerAutomation",
        "listMcpServers", "addMcpServer", "removeMcpServer", "toggleMcpServer",
        "listProfiles", "getProfile", "createProfile", "updateProfile",
        "deleteProfile",
        "listProjects", "createProject", "changeProjectRepository",
        "listConnectors", "getConnectorStatus", "toggleConnector",
        "listSubagents", "getSubagent", "createSubagent", "updateSubagent",
        "deleteSubagent",
    )
}

AI_TOOLS_RISK_MAP: Mapping[str, str] = {
    # Generation tools spend provider credits and write artifacts.
    "generateImage": "write", "editImage": "write", "generateWithReference": "write",
    "generateVideo": "write", "imageToVideo": "write", "extendVideo": "write",
    "generateAudio": "write", "audioToAudio": "write",
    "imageTo3D": "write", "textTo3D": "write", "runFalModel": "write",
    "searchModels": "safe", "getGeneration": "safe",
}

COMPUTER_USE_RISK_MAP: Mapping[str, str] = {
    # Pure observation:
    "screenshot": "safe", "cursor_position": "safe", "list_displays": "safe",
    "list_granted_applications": "safe", "read_clipboard": "safe",
    "zoom": "safe", "wait": "safe", "release_control": "safe", "list_windows": "safe",
    "ui_tree": "safe",
    # Everything that drives the desktop mutates it:
    "left_click": "write", "right_click": "write", "middle_click": "write",
    "double_click": "write", "triple_click": "write", "left_click_drag": "write",
    "left_mouse_down": "write", "left_mouse_up": "write", "mouse_move": "write",
    "key": "write", "hold_key": "write", "type": "write", "scroll": "write",
    "switch_display": "write", "open_application": "write",
    "focus_window": "write", "window_control": "write",
    "click_element": "write", "set_value": "write",
    "write_clipboard": "write", "request_access": "write",
    "computer_batch": "write",
}

PROVIDER_AGENT_RISK_MAP: Mapping[str, str] = {
    "ProviderAgent": "write",  # spawns a worker agent that can act
}

SERVER_RISK_MAPS: Mapping[str, Mapping[str, str]] = {
    "builtins": BUILTINS_RISK_MAP,
    "app-config": APP_CONFIG_RISK_MAP,
    "ai-tools": AI_TOOLS_RISK_MAP,
    "computer-use": COMPUTER_USE_RISK_MAP,
    "provider-agent": PROVIDER_AGENT_RISK_MAP,
    # The broker enforces grants and per-action confirmation outside Bypass.
    # Gating writes/commands here too would ask the user twice.
    "chat-access": {
        "RequestChatAccess": "safe", "ChatResources": "safe", "ChatListFiles": "safe", "ChatReadFile": "safe",
        "ChatWriteFile": "safe", "ChatRunCommand": "safe", "ChatHttpRequest": "safe",
        # Asked on the Vault card in every permission mode.
        "ChatCopySecret": "safe",
    },
}

SERVER_DEFAULT_RISK: Mapping[str, str] = {
    "builtins": BUILTINS_DEFAULT_RISK,
    # Unknown/new tools on the other servers default to gated as well —
    # "safe" must be earned by an explicit entry above.
    "app-config": "write",
    "ai-tools": "write",
    "computer-use": "write",
    "provider-agent": "write",
}

# Servers whose schemas stay OUT of the prompt prefix on the native leg
# (deferred tier: announced by name, loaded on demand via ToolSearch). The
# app-config CRUD surface alone is ~35 schemas; pushing all of them into every
# coding session buried the core tools. ``builtins`` stays eager — its tools
# (the memory bridge, Monitor, task tools, scheduling) are the session's
# operating surface. Claude Code applies the same tiering to its MCP servers.
DEFERRED_SDK_SERVERS: frozenset[str] = frozenset({
    "app-config",
    "ai-tools",
    "computer-use",
    "provider-agent",
})

# Builtins whose ``mcp__builtins__`` copies are skipped on EVERY native leg:
# fluid registers its own bare-named versions there, so bridging
# the copy would show the model two of each. One set, two readers — the harness
# adapter's ``skip_tools`` (what actually drops them) and the tool catalog's
# availability marking (what tells the picker why the row is greyed). The
# memory four (Remember/Recall/SessionSearch/SessionView) are the delegated
# leg's app-memory bridge; native legs run fluid's originals over the same
# stores via ctx.extra. ListAgents/SendMessage are the delegated leg's route to
# its Task workers; native legs wire fluid's originals through agent_roster /
# agent_message on the engine ctx. Swarm is the delegated leg's copy of fluid's
# Swarm over the same app.core.swarm host.
NATIVE_SHADOWED_BUILTINS: frozenset[str] = frozenset({
    "Task", "Swarm", "Monitor", "ToolSearch", "GetUsage",
    "Remember", "Recall", "Forget", "SessionSearch", "SessionView",
    "ListSessions", "MessageSession", "StartSession",
    "SettleSession", "UnsettleSession", "ArchiveSession",
    "ListAgents", "SendMessage",
})

# The native leg's eager tier: the turn-by-turn core whose full docs (code
# mode) or schemas (JSON path) ride every first request. Every other tool on
# the registry when the session is built (fluid's memory, recall, session,
# scratch and web builtins, the remaining ``builtins`` bridge tools,
# vault) is moved to the deferred tier: announced by name, still
# callable, its docs loaded on demand by ``read_tool_docs`` under code mode or
# by ToolSearch on the JSON path. Before this allowlist those docs cost ~17k
# tokens per first request (Oct 2026). Registry names; an allowlist, so a tool
# added later starts deferred. Applied once at session build, so the prompt
# prefix stays byte-stable across turns.
NATIVE_EAGER_TOOLS: frozenset[str] = frozenset({
    "Read", "Edit", "Write", "Bash", "Grep", "Glob",
    "Task", "ToolSearch", "Monitor", "AskUser",
    # The skills index in every prompt points at it.
    "Skill",
    # The memory block asks for saves and recalls every session, and their
    # rules (user_requested for corrections, Recall's id/revision before a
    # correction, never a secret) must be in front of the model when it calls.
    "Remember", "Recall",
    # The chat instructions ask for a chart whenever numbers call for one; a
    # lookup first would cost most of those charts.
    "mcp__builtins__ShowPage",
})

# Also eager when the session runs JSON tool calls (no code mode). There a
# deferred tool costs a ToolSearch round trip on first use AND a rebuild of the
# cached prompt prefix (the loaded schema joins the request's tools array), so
# the tools a typical session reaches for are kept loaded. Code mode imports
# any tool from the kernel; its docs come from read_tool_docs, which leaves the
# prefix alone.
NATIVE_JSON_EAGER_TOOLS: frozenset[str] = frozenset({
    "mcp__builtins__TaskOutput", "mcp__builtins__TaskGet",
    "SendMessage", "SessionSearch", "WebSearch", "WebFetch",
})

# The delegated (Claude Code CLI) leg's always-loaded tier. Fluid's bundled
# bridge serves every app tool to the CLI as ``mcp__fluid_bundled__<registry
# name>``; with all ~90 schemas loaded they cost ~30.5k tokens of the CLI's
# context on every request (its /context "MCP tools" row, Oct 2026), and the
# earlier 23-tool tier still ~12k. Only the turn-by-turn core stays loaded:
# Task and Monitor (the CLI's own are banned on this leg) and the chat lane's
# attachment reader. Every other bridged tool (memory and recall, the task
# tools, peer sessions, hand-off, usage, Vault, app-config, ai-tools,
# Android, cron, plugins, sidebar organisation, the app's logs, and the
# Glob/Grep fallback) is listed with ``_meta anthropic/alwaysLoad: false``:
# the CLI shows it by name in its deferred-tools list and its own ToolSearch
# loads the schema on demand. Names never change, so permission rules, hooks
# and prompt references keep matching. An allowlist: a tool added to the
# bridge later starts deferred. The tier is priced in
# tests/core/test_delegated_bridge_tiers.py.
DELEGATED_LOADED_TOOLS: frozenset[str] = frozenset({
    "mcp__builtins__Task",
    "mcp__builtins__Monitor",
    # app.core.attachment_read.DELEGATED_READ: the chat lane's only reader.
    "mcp__attachments__Read",
    # Every trimmed result, digest and compaction stub tells the model to call
    # these. Deferred, the first call after a compaction failed and cost a
    # ToolSearch round trip (16 of 131 delegated tool errors in the 2026-12-02
    # audit were HistoryExpand). Both cost ~380 estimator tokens.
    "HistoryExpand",
    "HistorySearch",
    # As on the native leg: behind a lookup, agents answer with a table.
    "mcp__builtins__ShowPage",
})

# The Google Antigravity (ACP) leg's always-loaded tier. ACP has no deferral of
# its own, so the bundled bridge lists only these with their schemas, plus
# fluid's LoadTools (every other tool announced by name, grouped by server, its
# schema returned on demand) and CallTool (runs one by its real name, gated as
# that tool). Without it the bridge listed ~98 app tools, ~26.5k tokens of
# schemas on every request (Nov 2026), and the session's external MCP servers
# went to the agent whole on top. The same core as the delegated leg, for the
# same reasons: Task and Monitor carry the background-work routing the prompt
# leads with, and the chat lane's attachment reader is its only reader. Each
# other tool costs one LoadTools call the first time and a CallTool hop, never
# a prompt rebuild, since the agent's tool list is fixed for the session. An
# allowlist: a tool added later starts behind CallTool.
ACP_LOADED_TOOLS: frozenset[str] = frozenset({
    "mcp__builtins__Task",
    "mcp__builtins__Monitor",
    "mcp__attachments__Read",
    "mcp__builtins__ShowPage",
})

# Kill switch: AI_SHUFFLE_PERF_BRIDGE_DEFER=0 (or false/off/no) puts every
# bridged tool back on the always-loaded tier, and every native tool outside
# the deferred servers back on the eager tier, for sessions started afterwards.
BRIDGE_DEFER_ENV = "AI_SHUFFLE_PERF_BRIDGE_DEFER"


def delegated_bridge_deferred() -> Callable[[str], bool] | None:
    """The delegated bridge's deferral predicate, or None when switched off.

    The predicate takes a registry name and is True for every tool outside
    :data:`DELEGATED_LOADED_TOOLS`. Read once per session build, so a session's
    tool list stays stable across its turns.
    """
    flag = os.environ.get(BRIDGE_DEFER_ENV, "").strip().lower()
    if flag in ("0", "false", "off", "no"):
        return None
    return lambda name: name not in DELEGATED_LOADED_TOOLS


def acp_bridge_deferred(also_loaded: frozenset[str] = frozenset()) -> Callable[[str], bool] | None:
    """The ACP bridge's call-through predicate, or None when switched off.

    True for every registry name outside :data:`ACP_LOADED_TOOLS` and
    ``also_loaded`` (this session's own additions). Shares the
    :data:`BRIDGE_DEFER_ENV` kill switch, which restores the eager list (and
    hands the external MCP servers to the agent again).
    """
    if delegated_bridge_deferred() is None:
        return None
    return lambda name: name not in ACP_LOADED_TOOLS and name not in also_loaded


def defer_native_tools(
    registry: ToolRegistry, *, can_load: bool = True, code_mode: bool = True,
) -> List[str]:
    """Move every registered tool outside :data:`NATIVE_EAGER_TOOLS` (plus
    :data:`NATIVE_JSON_EAGER_TOOLS` when ``code_mode`` is False) into the
    registry's deferred tier.

    Returns the names deferred by this call. ``can_load`` False (the session
    may not call ToolSearch) defers nothing: a deferred tool would be
    unreachable. A vendored fluid without ``defer_schema`` leaves everything
    eager, the old behaviour; so does the :data:`BRIDGE_DEFER_ENV` kill switch.
    Either way only the deferred servers (:data:`DEFERRED_SDK_SERVERS`) stay
    out of the prefix.
    """
    defer = getattr(registry, "defer_schema", None)
    if not can_load or not callable(defer) or delegated_bridge_deferred() is None:
        return []
    eager = NATIVE_EAGER_TOOLS if code_mode else NATIVE_EAGER_TOOLS | NATIVE_JSON_EAGER_TOOLS
    already = {spec.name for spec in registry.deferred_tools()}
    names = sorted(
        spec.name for spec in registry.list_tools(loaded_only=False)
        if spec.name not in eager and spec.name not in already
    )
    return [name for name in names if defer(name)]


def _builtins_call_timeouts(registry: ToolRegistry) -> dict[str, Optional[float]]:
    """Per-tool call bounds for the ``builtins`` server, over the registry's.

    A synchronous Task blocks until its worker reports, and task_dispatch
    caps the run at ``task_worker_sync_max_seconds``. That cap starts only
    after the dispatch clears pool admission, which can queue for up to
    ``_ADMISSION_WAIT_SECONDS`` (or the longer provider-row queue budget),
    and a retry attempt queues for admission again inside the cap. The
    registry's general bound (330 s by default) would cancel such a call
    with ``tool_timeout`` before task_dispatch could return at the cap (a
    live worker moved to the background, or a stuck one's failure), and that
    cancel would stop a worker still in the foreground. So Task gets the
    sync cap plus two admission waits plus a margin for the report, or no
    bound when the cap is off.
    The general bound still applies if it is the larger one. Monitor's
    inline wait (at most 120 s) and TaskOutput (never blocks) fit under the
    general bound and keep it.
    """
    from app.core import task_dispatch

    cap = task_dispatch._sync_cap_seconds()
    if cap <= 0:
        return {"Task": None}
    general = getattr(registry, "external_call_timeout", None)
    if not general or general <= 0:
        return {"Task": None}
    queue = max(
        float(task_dispatch._ADMISSION_WAIT_SECONDS),
        task_dispatch._provider_queue_seconds(),
    )
    return {"Task": max(cap + 2 * queue + 60.0, float(general))}


# ─── computer-use: never cancel a desktop action from a timer ────────────────
#
# Desktop actions run on a worker thread, and a timer cancel in the middle of
# one leaves its outcome unknown. The registry's hang guard
# (``fluid_external_call_timeout_seconds``) and code mode's per-call ceiling
# both cancel by timer. So the computer-use server's tools are registered
# without the registry bound and wrapped: past the bound the call answers with
# an "outcome unknown" error (EXECUTION_OUTCOME_UNKNOWN, the desktop's own
# vocabulary) and the action keeps running to its end, holding the desktop
# lock, so a repeat is refused as DESKTOP_BUSY rather than performed twice.
# Cancelling the caller (a Stop, steering, an engine close) does cancel the
# action: the handler invalidates its input (``abort.cancel_inflight``)
# without halting the session, so a call reported cancelled is never still
# typing. A real Stop has already halted the desktop with its true reason
# (``abort.request_stop`` in the session runtime).
COMPUTER_USE_SERVER = "computer-use"
# Detached desktop calls still running, so they are not garbage-collected.
_DETACHED_CALLS: set = set()


def _still_running_result(tool: str, seconds: float) -> dict:
    payload = {
        "success": False,
        "error": (
            f"{tool} did not finish within {seconds:g} s and is still running on "
            "the desktop. Its outcome is unknown: do not repeat it. Desktop calls "
            "answer DESKTOP_BUSY until it ends; then take a screenshot to see what "
            "actually happened before acting again."
        ),
        "code": "EXECUTION_OUTCOME_UNKNOWN",
        "outcome": "unknown",
    }
    return {"isError": True, "content": [{"type": "text", "text": json.dumps(payload)}]}


def _forget_detached(task: "asyncio.Task") -> None:
    _DETACHED_CALLS.discard(task)
    if not task.cancelled():
        task.exception()  # retrieved, so a late failure is not logged as unhandled


def detach_on_timeout(
    tool_name: str, handler: Callable[[dict], Any], bound: Callable[[], Optional[float]],
) -> Callable[[dict], Any]:
    """``handler`` answered within ``bound()`` seconds, never cancelled by it.

    Cancelling the wrapper (a Stop, steering, an engine close) cancels the
    handler too, whose cancel path stops its input without halting the
    session. Only the timer leaves it running.
    """

    async def call(args: dict) -> Any:
        task = asyncio.ensure_future(handler(args))
        _DETACHED_CALLS.add(task)
        task.add_done_callback(_forget_detached)
        limit = bound()
        try:
            await asyncio.wait({task}, timeout=limit if limit and limit > 0 else None)
        except asyncio.CancelledError:
            task.cancel()
            raise
        if task.done():
            return task.result()
        logger.warning(
            "[fluid_tool_bridge] computer-use %s still running after %gs; answered "
            "without cancelling it", tool_name, limit,
        )
        return _still_running_result(tool_name, float(limit or 0))

    return call


def _detached_tools(registry: ToolRegistry, tools: List[Any]) -> List[Any]:
    """The computer-use tools with ``detach_on_timeout`` handlers."""

    def bound() -> Optional[float]:
        return getattr(registry, "external_call_timeout", None)

    out: List[Any] = []
    for tool in tools:
        name = getattr(tool, "name", "")
        out.append(SimpleNamespace(
            name=name,
            description=getattr(tool, "description", "") or "",
            input_schema=getattr(tool, "input_schema", None),
            handler=detach_on_timeout(name, tool.handler, bound),
        ))
    return out


def register_recorded_sdk_servers(
    registry: ToolRegistry,
    mcp_servers: Optional[Mapping[str, Any]],
    *,
    skip_tools: Optional[Mapping[str, Any]] = None,
    defer_servers: Optional[frozenset[str]] = None,
) -> List[str]:
    """Register every recorded in-proc SDK server from an ``mcp_servers``
    mapping onto ``registry``. Returns the server names registered.

    This is the whole port of the app's in-proc tool modules: the tools were
    recorded (per server INSTANCE, so per-session closures stay correct) when
    ``patch_sdk_server`` assembled each server; here they are re-registered on
    fluid's ToolRegistry with the risk maps above. Servers with no recording
    (e.g. built before sdk_compat imported, or non-dict configs) are skipped —
    the external stdio/sse/http entries are handled by ``connect_mcp`` instead.
    """
    from app.core.provider.sdk_tool_records import recorded_sdk_server_tools

    registered: List[str] = []
    for name, cfg in (mcp_servers or {}).items():
        if not (isinstance(cfg, dict) and cfg.get("type") == "sdk"):
            continue
        tools = recorded_sdk_server_tools(cfg)
        if not tools:
            logger.warning(
                "[fluid_tool_bridge] no recorded tools for sdk server %r — skipped",
                name,
            )
            continue
        # ``skip_tools``: {server_name: {tool names}} exclusions — used by the
        # native leg to drop mcp__builtins__Task when fluid's own bare-named
        # Task builtin is registered (one orchestration tool, not two).
        excluded = set((skip_tools or {}).get(name) or ())
        if excluded:
            tools = [t for t in tools if getattr(t, "name", "") not in excluded]
            if not tools:
                continue
        call_timeouts: Optional[Mapping[str, Optional[float]]] = None
        if name == "builtins":
            call_timeouts = _builtins_call_timeouts(registry)
        elif name == "ai-tools":
            # A paid tool may wait hours for its owner's approval, so only its
            # own steps are bounded (generation_resolver.bounded, generation_jobs,
            # generation_sources.NATIVE_SECONDS): a cut here would lose a paid result.
            call_timeouts = {tool: None for tool, risk in AI_TOOLS_RISK_MAP.items() if risk != "safe"}
        elif name == COMPUTER_USE_SERVER:
            tools = _detached_tools(registry, tools)
            call_timeouts = {getattr(t, "name", ""): None for t in tools}
        register_sdk_tools(
            registry,
            name,
            tools,
            risk_map=SERVER_RISK_MAPS.get(name),
            default_risk=SERVER_DEFAULT_RISK.get(name, "write"),
            defer=name in (defer_servers or ()),
            call_timeouts=call_timeouts,
            risk_classifiers=BUILTINS_RISK_CLASSIFIERS if name == "builtins" else None,
        )
        registered.append(name)
    return registered
