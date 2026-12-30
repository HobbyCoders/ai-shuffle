"""App-owned browser MCP actors, shared by panel viewers and agent proxies.

The MCP server owns tabs and control. This module only transports MCP messages;
it never connects to CDP or replays a failed browser command.
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import os
import time
from contextlib import suppress
from pathlib import Path
from uuid import UUID, uuid4

from fluid.tools.mcp.client import McpClient

from app.core import browser_control
from app.db.async_database import run_sync

logger = logging.getLogger(__name__)

IDLE_SECONDS = 900
READY_SECONDS = 45
MAX_CALLS = 32
TOOL_NAMES = frozenset({
    "browser_status", "browser_navigate", "browser_snapshot", "browser_act",
    "browser_screenshot", "browser_eval", "browser_find", "browser_read_text",
    "browser_console", "browser_network", "browser_resize", "browser_tabs",
    "browser_upload", "browser_batch", "browser_wait", "browser_record", "browser_watch",
})

# Tools the startup handshake itself depends on. A build that predates the
# shared-workspace runtime exposes neither, so the handshake would otherwise
# fail with an undiagnosable parse error (a 503 reading only "startup failed
# (KeyError)").
HANDSHAKE_TOOLS = ("browser_status", "browser_tabs")

STALE_BUILD_DETAIL = (
    "The browser tool build is out of date and cannot run the shared browser "
    "(it does not provide browser_status). Rebuild it with "
    "`npm --prefix browser-mcp ci && npm --prefix browser-mcp run build`, "
    "or redeploy the app image, then try again."
)

# Wall clock for one agent-facing browser tool call, measured at this host-call
# boundary. A page that stops answering (a modal dialog, a hung renderer, a
# navigation that never commits) must return an error to the model instead of
# holding the turn open. Override with
# BROWSER_TOOL_TIMEOUT_SECONDS; the underlying MCP call gets a slightly longer
# deadline so this boundary is the one that normally fires.
DEFAULT_CALL_TIMEOUT = 30.0
_MCP_TIMEOUT_SLACK = 10.0


def call_timeout():
    """Seconds one browser tool call may take, from BROWSER_TOOL_TIMEOUT_SECONDS."""
    try:
        value = float(os.environ.get("BROWSER_TOOL_TIMEOUT_SECONDS", ""))
    except (TypeError, ValueError):
        return DEFAULT_CALL_TIMEOUT
    return value if math.isfinite(value) and value > 0 else DEFAULT_CALL_TIMEOUT


CHECKOUT_MISMATCH_DETAIL = (
    "Browser unavailable: this session's checkout is not on its branch (detached "
    "or switched HEAD). Switch the worktree back to the session's branch."
)

# Closed wire codes; unknown exception text never becomes a reason.
_UNAVAILABLE_REASONS = {
    CHECKOUT_MISMATCH_DETAIL: 'checkout_branch_mismatch',
    'Session unavailable': 'session_unavailable',
    'Session profile unavailable': 'profile_unavailable',
    'Session project is not checked out on this device': 'project_not_checked_out',
    'Browser runtime unavailable': 'runtime_unavailable',
    'An existing browser runtime already owns this session': 'runtime_owned',
    'Browser runtime closed': 'runtime_closed',
    'Browser runtime did not report its expected identity': 'runtime_identity_mismatch',
    'Browser could not open its initial tab': 'initial_tab_failed',
    'Browser runtime expired': 'runtime_expired',
    'Browser runtime disconnected': 'runtime_disconnected',
    'Browser runtime busy': 'runtime_busy',
    'Browser runtime disconnected; outcome unknown': 'outcome_unknown',
    'Browser runtime could not start': 'start_failed',
    STALE_BUILD_DETAIL: "stale_build",
}


class RuntimeUnavailable(RuntimeError):
    def __init__(self, message):
        super().__init__(message)
        self.reason = _UNAVAILABLE_REASONS.get(message, "runtime_unavailable")


def timeout_result(tool, seconds):
    """An MCP-shaped error the model can read, for a call that outlived its deadline."""
    return {
        "content": [{
            "type": "text",
            "text": json.dumps({
                "ok": False,
                "error": (
                    f"{tool} did not finish within {seconds:g}s. The page stopped "
                    "responding; the outcome is unknown and was NOT replayed. Check "
                    "browser_status, then re-read the page before assuming anything "
                    "was applied."
                ),
            }),
        }],
        "isError": True,
    }


class RawMcpClient(McpClient):
    """Keep the vendored client's actor/transport lifetime, not its outcome mapper."""

    async def _do_call(self, session, tool, input, **kwargs):
        async with asyncio.timeout(self.call_timeout):
            result = await session.call_tool(tool, input)
            return result.model_dump(mode="json", by_alias=True, exclude_none=True)


def resolve_config(session_id):
    """Resolve the same profile env and project MCP scopes as query options."""
    from app.core.api_user_scope import session_api_user_id
    from app.core.config import settings
    from app.core.environment import _build_env_with_ai_tools, apply_provider_env
    from app.core.mcp_config import _build_mcp_servers_dict
    from app.core.profiles import get_profile
    from app.core.project_resolver import (
        describe_checkout_mismatch, follow_own_branch_switch, resolve_cwd,
        resolve_project_v2,
    )
    from app.db import database

    row = database.get_session(session_id)
    if not row:
        raise RuntimeUnavailable("Session unavailable")
    profile = get_profile(row.get("profile_id"))
    if not profile:
        raise RuntimeUnavailable("Session profile unavailable")
    config = profile.get("config", {})
    cwd = resolve_cwd(row)
    if cwd is None and follow_own_branch_switch(row):
        # The agent switched or renamed its own worktree's branch this turn.
        cwd = resolve_cwd(row)
    if cwd is None and resolve_project_v2(row):
        if describe_checkout_mismatch(row):
            raise RuntimeUnavailable(CHECKOUT_MISMATCH_DETAIL)
        raise RuntimeUnavailable("Session project is not checked out on this device")
    cwd = cwd or config.get("cwd") or str(settings.effective_workspace_dir)
    provider = row.get("provider_id")
    # A worker row may carry no key of its own; it runs as its parent's.
    env = _build_env_with_ai_tools(
        config.get("env"), config.get("ai_tools"), session_api_user_id(row), provider
    )
    if provider:
        apply_provider_env(
            env, provider, row.get("model") or config.get("model"), session_id=session_id
        )
    servers = _build_mcp_servers_dict(Path(cwd), env, session_id) or {}
    server = copy.deepcopy(servers.get("browser"))
    if not server or not server.get("command"):
        raise RuntimeUnavailable("Browser runtime unavailable")
    server.setdefault("env", {})["AIS_BROWSER_MODE"] = "runtime"
    # Only a server with the matching editor validator advertises typography.
    # An older server starting a newer runtime therefore still gets legacy fields.
    server["env"]["_AIS_BROWSER_EDITOR_STYLE"] = "1"
    server.update(
        cwd=cwd,
        connect_timeout=15,
        call_timeout=call_timeout() + _MCP_TIMEOUT_SLACK,
        shutdown_timeout=3,
    )
    return server


def _reported_runtime_id(status):
    """The runtime id a ``browser_status`` result claims, or None.

    Never raises. The server may answer with an error result (an unknown tool on
    a stale build, a workspace that refused the call) or with a status body that
    carries no identity at all; both are "this is not our child", not a crash.
    """
    if not isinstance(status, dict) or status.get("isError"):
        return None
    for item in status.get("content", []) or []:
        if not isinstance(item, dict) or item.get("type") != "text":
            continue
        try:
            body = json.loads(item.get("text") or "")
            return browser_control.identifier(body["runtime_id"])
        except (ValueError, TypeError, KeyError, browser_control.ControlError):
            return None
    return None


def _pages_dir():
    """One file per runtime, listing the browser targets it opened.

    The runtime closes its own pages when it ends. When it cannot (killed with
    the app, or out of time), the file says which pages it left in Chromium.
    """
    from app.core.config import settings

    # Absolute: the runtime that writes here runs in the chat's project folder.
    return (settings.effective_data_dir / "browser-pages").resolve()


def _open_record(runtime_id):
    path = _pages_dir() / runtime_id
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    except OSError:
        logger.warning("Browser tabs of runtime %s cannot be recorded", runtime_id, exc_info=True)
        return None
    return str(path)


def _is_record(path):
    try:
        return str(UUID(path.name)) == path.name and path.is_file() and not path.is_symlink()
    except ValueError:
        return False


def _read_records():
    records = {}
    if _pages_dir().is_dir():
        for path in filter(_is_record, _pages_dir().iterdir()):
            try:
                records[path.name] = set(path.read_text().split())
            except (OSError, ValueError) as exc:
                logger.warning("Skipped an unreadable browser tab record (%s)", type(exc).__name__)
    return records


class Runtime:
    def __init__(self, session_id):
        self.session_id = session_id
        self.client = None
        self.ready = None
        self.calls = set()
        self.active = 0
        self.touched = time.monotonic()
        self.closed = False
        self.close_lock = asyncio.Lock()
        self.runtime_id = None
        self.idle = asyncio.create_task(self._idle())

    async def _start(self):
        from app.core.native_chrome import wait_for_recovery

        await wait_for_recovery()
        # Cold/reopened actors are busy before their first tool or viewer exists.
        # The idle timer must not cancel that connection or consume its grace.
        self.active += 1
        try:
            async with asyncio.timeout(READY_SECONDS + 15):
                await self._connect()
        finally:
            self.active -= 1
            self.touched = time.monotonic()

    async def _connect(self):
        broker = browser_control.get(self.session_id)
        if broker.runtime_id is not None:
            raise RuntimeUnavailable("An existing browser runtime already owns this session")
        try:
            # Start the native browser first: the server env built below flags
            # BROWSER_EGRESS_PROXY only while its supervisor is running.
            from app.core.native_chrome import _cdp_port, ensure_started
            await ensure_started()
            config = await run_sync(resolve_config, self.session_id)
            if self.closed:
                raise RuntimeUnavailable("Browser runtime closed")
            # Correlate this child before its bridge can register, even if MCP
            # initialization never returns. Never adopt an identity from status.
            self.runtime_id = str(uuid4())
            config.setdefault("env", {})["_AIS_BROWSER_RUNTIME_ID"] = self.runtime_id
            # A profile may point its runtime at another browser. The app does not
            # manage that one, so its tabs are not recorded or closed for it.
            port = str(_cdp_port())
            if config["env"].get("CHROME_CDP_PORT", port) == port:
                if record := await run_sync(_open_record, self.runtime_id):
                    config["env"]["_AIS_BROWSER_PAGES_FILE"] = record
            self.client = RawMcpClient("browser", config)
            await self.client.start()
            await self._require_handshake_tools()
            status = await self.client.call_tool("browser_status", {})
            if _reported_runtime_id(status) != self.runtime_id:
                raise RuntimeUnavailable("Browser runtime did not report its expected identity")
            # list ensures one initial page, unlike create (which adds a second).
            result = await self.client.call_tool("browser_tabs", {"op": "list"})
            if result.get("isError"):
                raise RuntimeUnavailable("Browser could not open its initial tab")
            async with asyncio.timeout(READY_SECONDS):
                while not (
                    broker.runtime_id == self.runtime_id
                    and broker.state.get("available")
                    and broker.state.get("target_id")
                ):
                    await asyncio.sleep(0.05)
        except BaseException:
            await self._dispose()
            raise

    async def _require_handshake_tools(self):
        """Fail early, and by name, when the spawned build is too old to drive.

        The app and the browser server are versioned together but deployed
        separately (a Docker image, or a local ``browser-mcp/dist`` a checkout
        update does not rebuild). Listing the tools first turns "the handshake
        answered something unparseable" into one sentence the operator can act on.
        """
        try:
            names = {tool.name for tool in await self.client.list_tools()}
        except Exception:
            return  # A listing we could not take is not evidence of a stale build.
        if not names.issuperset(HANDSHAKE_TOOLS):
            raise RuntimeUnavailable(STALE_BUILD_DETAIL)

    async def ensure(self):
        if self.closed:
            raise RuntimeUnavailable("Browser runtime closed")
        self.touched = time.monotonic()
        if self.ready is None:
            self.ready = asyncio.create_task(self._start())
        await asyncio.shield(self.ready)
        broker = browser_control.get(self.session_id)
        if broker.runtime_id != self.runtime_id or not broker.state.get("available"):
            raise RuntimeUnavailable("Browser runtime expired")
        actor = getattr(self.client, "_task", None)
        if actor is not None and actor.done():
            raise RuntimeUnavailable("Browser runtime disconnected")
        return copy.deepcopy(broker.state)

    async def call(self, tool, arguments):
        from app.core.native_chrome import wait_for_recovery

        await wait_for_recovery()
        if self.active >= MAX_CALLS:
            raise RuntimeUnavailable("Browser runtime busy")
        self.active += 1
        try:
            await self.ensure()
            return await self.client.call_tool(tool, arguments)
        except Exception as exc:
            # Unknown outcomes are never replayed. The next request may restart.
            # Preserve app-authored failures; unexpected transport errors still
            # get a generic unknown-outcome response without their details.
            reason = str(exc) if isinstance(exc, RuntimeUnavailable) else ""
            logger.warning(
                "Browser tool %s failed for session %s (%s%s)", tool, self.session_id,
                type(exc).__name__, f": {reason}" if reason else "",
            )
            await self.close()
            if isinstance(exc, RuntimeUnavailable):
                raise
            raise RuntimeUnavailable("Browser runtime disconnected; outcome unknown") from None
        finally:
            self.active -= 1
            self.touched = time.monotonic()

    async def _dispose(self):
        if self.client:
            await self.client.aclose()
            self.client = None
            broker = browser_control.get(self.session_id)
            if self.runtime_id is not None and broker.runtime_id == self.runtime_id:
                await broker.retire()

    async def close(self):
        async with self.close_lock:
            self.closed = True
            if self.idle is not asyncio.current_task():
                self.idle.cancel()
            if (
                self.ready and not self.ready.done()
                and self.ready is not asyncio.current_task()
            ):
                self.ready.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await self.ready
            await self._dispose()
            if _runtimes.get(self.session_id) is self:
                _runtimes.pop(self.session_id, None)
            if self.runtime_id is not None:
                reclaim_pages()
        # The actor has stopped, so outstanding HTTP jobs cannot mutate again.
        # Retire them too; proxy EOF alone never takes this path.
        pending = [
            job for job in self.calls
            if job is not asyncio.current_task() and not job.done()
        ]
        for job in pending:
            job.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def _gone(self):
        """Has the process ended? The broker drops one that stopped polling, for
        good, but one that only stalled (the machine slept) still owns its tabs."""
        broker = browser_control.get(self.session_id)
        if self.active or self.client is None or broker.runtime_id == self.runtime_id:
            return False
        try:
            async with asyncio.timeout(2):
                await self.client.call_tool("browser_status", {})
        except TimeoutError:
            return False
        except Exception:
            return True
        return False

    async def _idle(self):
        try:
            while not self.closed:
                await asyncio.sleep(min(IDLE_SECONDS, 30))
                # No viewer can use or keep what an ended process left.
                gone = await self._gone()
                broker = browser_control.get(self.session_id)
                if not self.active and (gone or (
                    not broker.viewers
                    # A viewer can stay longer than the last agent call.
                    # Start its grace at the actual final disconnect, not at
                    # that old call; duplicate disconnects cannot extend it.
                    and time.monotonic() - max(
                        self.touched, broker.last_viewer_detached
                    ) >= IDLE_SECONDS
                )):
                    await self.close()
        except asyncio.CancelledError:
            pass


_runtimes = {}
_reclaimer = None
# The passes after the first confirm the pages are gone and cover a browser that
# did not answer. What is still left waits for the next runtime to end.
RECLAIM_DELAYS = (0, 5, 30, 300)


def reclaim_pages():
    """Close the pages of ended runtimes, in the background."""
    global _reclaimer
    if _reclaimer is not None:
        _reclaimer.cancel()
    _reclaimer = asyncio.create_task(_reclaim_pages())


async def _reclaim_pages():
    from app.core.native_chrome import close_abandoned_pages

    for delay in RECLAIM_DELAYS:
        await asyncio.sleep(delay)
        try:
            records = await asyncio.to_thread(_read_records)
            # Taken after the files are read: a runtime is listed here before
            # its file exists, so no file of a running one can look ended.
            live = {runtime.runtime_id for runtime in _runtimes.values()}
            if not records.keys() - live:
                return
            for runtime_id in await close_abandoned_pages(records, live):
                (_pages_dir() / runtime_id).unlink(missing_ok=True)
        except Exception:
            logger.warning("Could not close pages left in the browser", exc_info=True)



def recovery_blocked():
    """Includes cold connections and calls whose caller already timed out."""
    return any(runtime.active for runtime in _runtimes.values())


async def dialogs_block_recovery():
    """Read the runtime's existing no-page-I/O status, not a renderer probe.

    A new CDP connection itself stalls behind a pending JavaScript dialog.
    The runtime already owns that dialog and browser_status exposes it even
    while paused_by_dialog has returned and the tool call is no longer busy.
    Unknown/unreachable status is deliberately not evidence of a wedged page.
    """
    for runtime in list(_runtimes.values()):
        if runtime.client is None:
            return True
        try:
            async with asyncio.timeout(2):
                result = await runtime.client.call_tool("browser_status", {})
            bodies = [json.loads(item["text"]) for item in result.get("content", [])
                      if item.get("type") == "text"]
            if result.get("isError") or not bodies or any(body.get("pending_dialog") for body in bodies):
                return True
        except Exception:
            return True
    return False


def get(session_id):
    runtime = _runtimes.get(session_id)
    if runtime is None:
        runtime = _runtimes[session_id] = Runtime(session_id)
    return runtime


async def start(session_id):
    runtime = get(session_id)
    warm = runtime.ready is not None and runtime.ready.done()
    try:
        async with asyncio.timeout(READY_SECONDS + 20):
            state = await runtime.ensure()
            if warm:
                await runtime.call("browser_status", {})
            return state
    except RuntimeUnavailable as exc:
        logger.warning("Browser runtime startup failed: %s", exc)
        await runtime.close()
        raise
    except Exception as exc:
        logger.warning(
            "Browser runtime startup failed (%s)", type(exc).__name__, exc_info=True
        )
        await runtime.close()
        raise RuntimeUnavailable("Browser runtime could not start") from None


async def call(session_id, tool, arguments):
    if tool not in TOOL_NAMES or not isinstance(arguments, dict):
        raise ValueError("Invalid browser tool call")
    browser_control.finite(arguments)
    runtime = get(session_id)
    # Request cancellation must not cancel an admitted mutation. Bound and retain
    # the job until its MCP deadline, even if the proxy exits mid-call.
    task = asyncio.create_task(runtime.call(tool, arguments))
    runtime.calls.add(task)
    def finished(job):
        runtime.calls.discard(job)
        if not job.cancelled():
            job.exception()
    task.add_done_callback(finished)
    deadline = call_timeout()
    try:
        return await asyncio.wait_for(asyncio.shield(task), deadline)
    except (asyncio.TimeoutError, TimeoutError):
        # The job keeps running to its own MCP deadline — an admitted mutation
        # is never cancelled and never replayed — but the caller stops waiting
        # so the turn is not held open by a page that will not answer.
        logger.warning(
            "Browser tool %s exceeded %gs for session %s", tool, deadline, session_id
        )
        return timeout_result(tool, deadline)


async def close_session(session_id):
    from app.core import browser_panel_registry
    runtime = _runtimes.get(session_id)
    if runtime:
        await runtime.close()
    browser_panel_registry.clear(session_id)


async def shutdown():
    await asyncio.gather(*(close_session(key) for key in list(_runtimes)))
    # Whatever could not be closed is on record for the next start.
    if _reclaimer is not None:
        _reclaimer.cancel()
