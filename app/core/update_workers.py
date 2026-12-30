"""One-shot update fanout over the existing authenticated worker network.

An all-worker request also tells every worker that something changed, and the
install it started, so the update shown on each of them is the same one. That
message never asks a worker to do anything.

No synced command rows, offline queues, URLs, shell commands or recursive fanout.
Each recipient independently checks its own policy, phase and live sessions.
"""
import asyncio
import logging
import re
import time
import uuid
from collections import OrderedDict

from app.core import application_updates as updates
from app.core import provider_updates
from app.core import update_progress as progress
from app.db.async_database import run_sync
from app.network import control, engine, membership, runners

_receipts = OrderedDict()
_dispatch_lock = asyncio.Lock()
# Peer status is a network round trip (often through the peer's tunnel), and the
# sidebar polls the snapshot. While no install is being verified, a reading is
# reused for PEER_STATUS_TTL seconds and then refreshed in the background, so a
# slow peer never holds up the poll. A peer that is checking or downloading is
# re-read sooner. Concurrent snapshots share one in-flight read per peer.
PEER_STATUS_TTL = 30
PEER_STATUS_BUSY_TTL = 3
_peer_status = {}
# Why each worker refused the last dispatch: {device_id: reason}, stamped with
# when it was set. A refused worker that is not preparing or staged would be
# left behind, so restart waits until a new request reaches it.
_refusals = {}
_refusals_at = 0.0
# A worker's refusal while its own check or download runs. Settings and the
# sidebar wait for that worker's result rather than showing this as final.
IN_PROGRESS_REASON = "An update is already in progress"
# Containers check their feed on their own only once a day, so a worker that has
# not checked since another one found an update is sent a check: at most once
# per DISCOVERY_SECONDS per worker, never while an action or install is running.
DISCOVERY_SECONDS = 600
_discovery = {}
_discovery_tasks = set()
NOT_CHECKED = "Not checked yet; will check and download"
# Starts only the outstanding Claude Code and Antigravity updates. The button
# sends "download", which prepares everything a worker needs; this one is for a
# worker whose app update only the installer can finish.
PROVIDERS_ACTION = "update-providers"
# "Restart when they finish" (#1818): this worker's waiting restart, if any:
# {"id", "expires_at", "task"}. In memory only; a restart of the worker drops it.
_deferred = None
DEFER_SECONDS = 12 * 60 * 60
DEFER_POLL_SECONDS = 5
# "Stop them and restart": how long stopped sessions get to wind down, and
# then how long forcing what is left may take per step before the install
# goes ahead without it.
STOP_WAIT_SECONDS = 60
FORCE_STOP_GRACE_SECONDS = 10
_stop_tasks = set()
_stop_result = None
# The open screens' name for "read the updates again" (resource-sync.ts).
RESOURCE = "updates"
# How long a changed worker's own reading may hold up telling this worker's screens.
CHANGE_READ_SECONDS = 2
_change_tasks = set()
logger = logging.getLogger(__name__)


class UpdateNotSent(ValueError):
    """A preflight refusal, before any update action was delivered.

    ``targets`` names the workers it was meant for, when they are known."""

    def __init__(self, reason, targets=None):
        super().__init__(reason)
        self.targets = targets


class WorkersChanged(UpdateNotSent):
    """The request reaches past the workers the person was shown (``targets``)."""

    def __init__(self):
        super().__init__("The workers changed. Nothing was sent.")


def _shown(rows, targets, kind):
    """Those of ``rows`` a request may act on: ``kind`` "app" or "providers".
    ``targets`` None is a plain request, bound to nobody."""
    return rows if targets is None else [row for row in rows if row["device_id"] in targets[kind]]


def _restart_pending(state):
    """Whether a restart would install something here now, or one is under way.

    Only then can running work hold it: a worker that is up to date has nothing
    to stop for, however busy it is."""
    if _stop_tasks or _deferred:
        return True
    return state.get("phase") == "ready" and not _same(state.get("version"), state.get("running_version"))


def waiting_status(state, *, busy_rows=None):
    """Owner-only restart state; staging and a busy install are independent.

    Call on the event loop, not in run_sync: runtime/registry liveness belongs
    to that loop. Do not attach session titles to the ordinary authenticated
    policy endpoint. Old producers only prove staging in the ready phase.
    """
    from app.core.desktop_lifecycle import active_session_ids, busy_work
    from app.core.session_runtime import active_executions, get_live_runtime
    from app.core.task_registry import task_registry
    from app.core.session_pool import get_session_pool
    from app.core.provider_agent_supervisor import live_workers
    from app.mcp.builtin_tools import is_background_shell_running
    from app.core.monitor_spawn import serving_idle_budget_seconds

    staged = state.get("staged_version") or (state.get("version") if state.get("phase") == "ready" else None)
    if _same(staged, state.get("running_version")):
        staged = None  # what runs already is not waiting for a restart
    blocked = []
    executing = set(active_executions().values())
    if not _restart_pending(state):
        rows = []
    else:
        rows = busy_work() if busy_rows is None else _fresh_busy_rows(busy_rows, set(active_session_ids()))
    for row in rows:
        sid = row["session_id"]
        base = {"session_id": sid, "title": row["title"],
                "running_turn": row.get("running_turn", sid in executing),
                "turn_ended_at": row.get("turn_ended_at"), "turn_state": row.get("turn_state")}
        details = {task["task_id"]: task for task in row.get("task_details", [])}
        tasks = task_registry.get_active(sid)
        if sid in executing:
            runtime = get_live_runtime(sid)
            turn = getattr(runtime, "turn", {})
            since = turn.get("started_at")
            if hasattr(since, "isoformat"):
                since = since.isoformat()
            blocked.append({**base, "kind": "turn", "since": since,
                            "live": True, "liveness": "live"})
        state_in_pool = get_session_pool().peek(sid)
        adapter = getattr(state_in_pool, "adapter", None)
        pending = getattr(getattr(adapter, "_engine", None), "_background_pending", None)
        workers = {worker.task_id for worker in live_workers(sid)}
        for task in tasks:
            tid = task["id"]
            detail = details.get(tid, {})
            kind = "remote" if task.get("worker") else detail.get("kind") or task.get("kind") or "registry"
            if kind == "remote":
                live, liveness = False, "unknown"
            elif kind in ("shell", "service"):
                live = is_background_shell_running(tid)
                liveness = "live" if live else "stale" if task_registry.is_user_stopped(sid) else "unknown"
            else:
                live = tid in workers or (isinstance(pending, dict) and tid in pending)
                liveness = "live" if live else "unknown"
            blocked.append({**base, **detail, "task_id": tid,
                            "kind": kind, "since": task.get("startedAt"),
                            "live": live, "liveness": liveness})
        if sid not in executing and not tasks:
            blocked.append({**base, "kind": "registry", "since": None,
                            "live": False, "liveness": "unknown"})
    if _stop_tasks:
        install, reason = "stopping", "stopping_work"
    elif _deferred:
        install, reason = "waiting_for_idle", "running_work"
    elif state.get("install_pending") and state.get("phase") == "ready":
        install, reason = "queued", "updater_acknowledgement"
    elif staged and state.get("phase") != "ready":
        install = "unavailable"
        reason = ("newer_offer" if state.get("phase") == "available" else
                  "preparing_update" if state.get("phase") in ("checking", "downloading") else
                  "updater_idle" if state.get("phase") == "idle" else "updater_error")
    elif staged:
        install, reason = ("blocked", "running_work") if blocked else ("ready", None)
        if blocked and _recent_stop_refusal(blocked):
            reason = "still_busy_after_stop"
    else:
        install, reason = "idle", None
    return {"staged_version": staged, "install_state": install,
            "blocked_by": blocked, "wait_reason": reason,
            "restart_expires_at": (_deferred or {}).get("expires_at"),
            "monitor_serving_idle_seconds": serving_idle_budget_seconds(), "stop_result": _stop_result}


def _recent_stop_refusal(blocked):
    """Do not attribute new work to an old Stop, even in the same chat."""
    from datetime import datetime, timezone

    result = _stop_result or {}
    completed = result.get("completed_at")
    if result.get("accepted") is not False or not isinstance(completed, (int, float)):
        return False
    if not 0 <= time.time() - completed <= 10 * 60:
        return False
    sessions = {row["session_id"] for row in result.get("busy", [])}
    for blocker in blocked:
        if blocker["session_id"] not in sessions:
            return False
        since = blocker.get("started_at") or blocker.get("since")
        if since:
            try:
                started = datetime.fromisoformat(since.replace("Z", "+00:00"))
                if started.tzinfo is None:
                    started = started.replace(tzinfo=timezone.utc)
                if started.timestamp() > completed:
                    return False
            except (ValueError, TypeError, AttributeError):
                return False  # Unknown incarnation: plain running work is safer.
    return True


def _waiting_unavailable():
    return {key: None for key in ("staged_version", "install_state", "blocked_by", "wait_reason",
                                  "restart_expires_at", "monitor_serving_idle_seconds", "stop_result")}


def _safe_waiting_status(state, busy_rows):
    try:
        return waiting_status(state, busy_rows=busy_rows)
    except Exception as exc:  # Display metadata must never undo a queued action.
        logger.warning("Application update: waiting state unavailable (%s)", type(exc).__name__)
        return _waiting_unavailable()


def _fresh_busy_rows(rows, active):
    """Use fresh membership, retaining bounded names from the earlier DB read."""
    from app.core.desktop_lifecycle import BUSY_LIMIT

    busy = [row for row in rows if row["session_id"] in active][:BUSY_LIMIT]
    named = {row["session_id"] for row in busy}
    for sid in sorted(active - named)[:BUSY_LIMIT - len(busy)]:
        busy.append({"session_id": sid, "title": "Running chat", "tasks": []})
    return busy


async def _async_waiting_status(state):
    from app.core.desktop_lifecycle import busy_work, reconciled_active_session_ids
    try:
        rows = []
        if _restart_pending(state):
            await reconciled_active_session_ids()
            rows = await run_sync(busy_work)
    except Exception as exc:
        logger.warning("Application update: waiting state unavailable (%s)", type(exc).__name__)
        return _waiting_unavailable()
    return _safe_waiting_status(state, rows)


async def _local_action(action, request_id, mode=None, *, for_peer=False, all_workers=False):
    if action == PROVIDERS_ACTION:
        previous = _receipts.get(request_id)
        if previous and previous[0] > time.monotonic():
            return previous[1]
        result = await provider_updates.start(for_peer=for_peer)
        _receipts[request_id] = (time.monotonic() + 60, result)
        return result
    if action == "check":
        # One "Check for updates" covers everything the update button installs.
        provider_updates.check()
    # Keep registry/engine decisions and atomic enqueue on the loop; only the
    # optional owner-display DB reads run in a thread. Recheck busy after await.
    from app.core.desktop_lifecycle import busy_work, reconciled_active_session_ids
    rows, unavailable = [], False
    if action == "install":
        try:
            # A turn that already ended is not running work, even when its
            # execution never unwound: never refuse a restart over one.
            await reconciled_active_session_ids()
            rows = await run_sync(busy_work)
        except Exception as exc:
            logger.warning("Application update: waiting state unavailable (%s)", type(exc).__name__)
            unavailable = True
    result = local_action(action, request_id, mode, busy_rows=rows, all_workers=all_workers)
    if unavailable:
        result.update(_waiting_unavailable())
    return result


def _busy_reason(busy):
    names = []
    for row in busy:
        services = [task for task in row.get("task_details", []) if task.get("kind") == "service"]
        if not services:
            names.append(row["title"])
        for task in services:
            details = [f"port {task['port']}"] if task.get("port") else []
            if task.get("started_at"):
                details.append(f"started {task['started_at']}")
            if not row.get("running_turn"):
                details.append(f"chat turn ended {row['turn_ended_at']}" if row.get("turn_ended_at") else "chat has no running turn")
            name = "Preview server" if "preview" in task.get("label", "").lower() else "Service"
            status = "still running" if task.get("live") else "still registered (process not confirmed)"
            names.append(f"{name} {status} for {row['title']} ({'; '.join(details)})")
    return "Busy with running work: " + (", ".join(names) or "a chat")


def _cancel_deferred():
    global _deferred
    task, _deferred = (_deferred or {}).get("task"), None
    if task is not None and not task.done() and task is not asyncio.current_task():
        task.cancel()
    return task is not None


async def _restart_when_idle(request_id):
    """Install once no session runs here (#1818). Never outlives DEFER_SECONDS."""
    global _deferred
    try:
        while _deferred and _deferred["id"] == request_id and time.time() < _deferred["expires_at"]:
            await asyncio.sleep(DEFER_POLL_SECONDS)
            # A cheap pre-filter only. The container supervisor reserves the
            # admission fence (restart_fence) before verifying the update and
            # refuses, without stopping anything, if work started meanwhile.
            from app.core.desktop_lifecycle import reconciled_active_session_ids
            if await reconciled_active_session_ids() or provider_updates.running():
                continue
            result = await _start_deferred(f"{request_id[:64]}:idle:{uuid.uuid4().hex[:8]}", _deferred["all_workers"])
            if result.get("busy") or (not result["accepted"] and provider_updates.running()):
                continue  # work started between the two reads
            logger.info("Application update: deferred restart %s", result["reason"])
            return
    finally:
        if _deferred and _deferred["id"] == request_id:
            _deferred = None


async def _own_restart():
    """This worker's row for ``progress.begin``, with its updater's phase."""
    state = await run_sync(updates.status)
    return {"device_id": (await run_sync(runners.directory)).get("self_device_id") or "local", "device_name": "Current worker",
            "target_version": state.get("version"), "from_version": state.get("running_version"), "phase": state["phase"]}


async def _start_deferred(request_id, all_workers):
    """The waiting restart starts now. Nothing was recorded while it waited, so
    this worker says so before it goes away: the worker it was asked on may be
    restarting itself. A failure nobody may have seen yet stays."""
    async with _dispatch_lock:
        operation, queued = uuid.uuid4().hex, False
        try:
            try:
                own = await _own_restart()
                if own["phase"] == "ready":
                    # Not in a thread: one a cancel left behind would write the record after it was dropped.
                    progress.discard(workers=[row for row in (progress.load() or {"workers": ()})["workers"]
                                              if row.get("status") in progress.DONE])
                    progress.begin(operation, [own], all_workers=all_workers)
                    if all_workers:
                        await _tell_peers_install()
            except Exception:  # noqa: BLE001 - what the screens show never stops the restart.
                logger.warning("Application update: could not show the scheduled restart", exc_info=True)
            result = await _local_action("install", request_id)
            queued = result["accepted"]
            return result
        finally:
            if not queued:  # work started again, it was cancelled, or there is nothing to install any more
                progress.discard(operation)
                if all_workers:
                    _in_background(_tell_peers(discarded=operation))
            _announce()


async def _busy_rows_or_empty():
    from app.core.desktop_lifecycle import busy_work
    try:
        return await run_sync(busy_work)
    except Exception:  # noqa: BLE001 — names only; the session id stands in.
        return []


async def _stop_work_in_time(sessions):
    """Stop ``sessions`` as their Stop buttons do; wait at most STOP_WAIT_SECONDS.

    Returns the sessions still running work afterwards. A stop call that has
    not returned by then keeps running in the background (cancelling a stop
    halfway helps nothing); what it was stopping is forced next.
    """
    from app.core import desktop_lifecycle
    deadline = time.monotonic() + STOP_WAIT_SECONDS

    def logged(sid):
        def done(task):
            if not task.cancelled() and task.exception() is not None:
                logger.warning("Application update: could not stop %s before restarting", sid,
                               exc_info=task.exception())
        return done

    stops = {}
    for sid in sessions:
        stop = asyncio.ensure_future(desktop_lifecycle.stop_session_work(sid, source="worker_update"))
        stop.add_done_callback(logged(sid))
        stops[stop] = sid
    if stops:
        _, pending = await asyncio.wait(set(stops), timeout=STOP_WAIT_SECONDS)
        for stop in pending:
            logger.warning("Application update: stopping %s did not finish within %ss", stops[stop],
                           STOP_WAIT_SECONDS)
    while True:
        remaining = await desktop_lifecycle.reconciled_active_session_ids()
        if not remaining or time.monotonic() >= deadline:
            return remaining
        await asyncio.sleep(min(1, max(0, deadline - time.monotonic())))


def _install_id(request_id):
    """A worker knows the request of another one as "<device>:<install>"."""
    return str(request_id or "").rsplit(":", 1)[-1]


async def _stop_then_restart(request_id):
    """Stop this worker's running work as its Stop buttons do, then install.

    Bounded: work that has not stopped after STOP_WAIT_SECONDS is force-stopped
    (the restart would end it anyway) and the install goes ahead with a note
    naming it. Whatever happens, the outcome is recorded and this task ends,
    so a failed attempt never leaves the worker "stopping" for good.
    """
    from app.core import desktop_lifecycle
    global _stop_result
    sessions = sorted(desktop_lifecycle.active_session_ids())
    forced = []
    try:
        remaining = await _stop_work_in_time(sessions)
        if remaining:
            titles = {row["session_id"]: row["title"] for row in await _busy_rows_or_empty()}
            forced = [titles.get(sid) or sid for sid in await desktop_lifecycle.force_stop_sessions(
                set(remaining), source="worker_update", grace=FORCE_STOP_GRACE_SECONDS)]
            if forced:
                logger.warning("Application update: force-stopped work that did not stop within %ss: %s",
                               STOP_WAIT_SECONDS, ", ".join(forced))
        # Timed-out stops were force-ended above so the update can proceed.
        # Keep the normal guard: newly started work can still refuse the install.
        result = await _local_action("install", f"{request_id[:64]}:stopped:{uuid.uuid4().hex[:8]}")
    except Exception:  # noqa: BLE001 — a refusal must be recorded, never a stuck "stopping".
        logger.warning("Application update: stop then restart failed for %s", request_id, exc_info=True)
        result = {"accepted": False, "reason": "Could not stop running work before restarting; nothing was installed"}
    if forced and result.get("accepted"):
        result = {**result, "reason": f"{result['reason']}; force-stopped work that did not stop within "
                                      f"{STOP_WAIT_SECONDS}s: {', '.join(forced)}"}
    _stop_result = {"request_id": request_id, "accepted": result.get("accepted", False), "reason": result["reason"],
                    "completed_at": time.time(), "busy": result.get("busy", []), "forced": forced}
    logger.info("Application update after stopping %d session(s): %s", len(sessions), result["reason"])
    if not result.get("accepted"):
        # Publish after dispatch releases its lock, and only to the same install
        # operation. A newer dispatch must not inherit this old stop's refusal.
        global _refusals_at
        try:
            listing = await run_sync(runners.directory)
            async with _dispatch_lock:
                self_id, install = listing.get("self_device_id") or "local", _install_id(request_id)
                await run_sync(progress.record, install, self_id, result=result)
                operation = await run_sync(progress.load)
                if install not in [row["install"] for row in (operation or {"workers": ()})["workers"] if row["device_id"] == self_id]:
                    return
                _refusals[self_id] = result["reason"]
                _refusals_at = time.time()
        except Exception:  # noqa: BLE001 — a reporting failure must still leave the refusal logged.
            logger.warning("Application update: could not publish stop refusal for %s", request_id, exc_info=True)


def local_action(action, request_id, mode=None, *, busy_rows=None, all_workers=False):
    """One worker's part of an update action. ``mode`` only applies to install.

    A busy install is refused with the running chats named in ``busy``, unless
    ``mode`` is "when_idle" (restart once they finish) or "stop" (stop them,
    then restart). "cancel" drops a waiting "when_idle" restart, which shows on
    the other workers too once it starts if it was asked of ``all_workers``.
    """
    global _deferred, _stop_result
    if action not in ("check", "download", "install", "cancel"):
        raise ValueError("Unknown update action")
    if mode not in (None, "when_idle", "stop"):
        raise ValueError("Unknown update mode")
    if not isinstance(request_id, str) or not 1 <= len(request_id) <= 100:
        raise ValueError("Invalid update request id")
    # Called on the event-loop thread: no awaits between dedupe and enqueue.
    previous = _receipts.get(request_id)
    if previous and previous[0] > time.monotonic():
        return previous[1]
    if action == "cancel":
        cancelled = _cancel_deferred()
        result = {"accepted": cancelled, "reason": "Scheduled restart cancelled" if cancelled
                  else "No restart was scheduled"}
        _receipts[request_id] = (time.monotonic() + 60, result)
        return result
    state = updates.status()
    reason = None
    if not state["allow_updates"]:
        reason = "Updates disabled"
    elif not state["supported"]:
        reason = "Updater unavailable; install a release with update support"
    elif state["phase"] in ("checking", "downloading"):
        reason = IN_PROGRESS_REASON
    elif state["phase"] == "image-required":
        reason = "A newer runtime release is required"
    elif action == "download" and state["phase"] == "ready":
        reason = "Already staged; ready to restart"
    elif action == "download" and state["phase"] not in ("idle", "available", "error"):
        reason = f"Cannot download while the updater is {state['phase']}"
    elif action == "install" and mode in ("stop", "when_idle") and _stop_tasks:
        # Another tab/request joins the existing stop, rather than recording a
        # skipped worker in its fleet progress. Never spawn a second stop.
        result = {"accepted": True, "reason": "A stop and restart request is already in progress",
                  "phase": state["phase"], "version": state.get("version"),
                  **_safe_waiting_status(state, busy_rows or [])}
        _receipts[request_id] = (time.monotonic() + 60, result)
        return result
    elif action == "install" and state["phase"] == "ready" and not _restart_pending(state):
        reason = "Already up to date; nothing to install"
    elif action == "install" and state["phase"] != "ready":
        reason = ("A previous download is retained; finish checking or downloading the offered update before restarting"
                  if state.get("staged_version") else "No staged update; current version left running")
    busy = None
    if action == "install" and not reason:
        from app.core.desktop_lifecycle import active_session_ids, busy_work
        active = set(active_session_ids())
        # The restart would cut a provider's install off, whoever asked for either.
        providers = provider_updates.running()
        if providers and mode != "when_idle":
            reason = f"{' and '.join(providers)} is still updating; restart once it finishes"
        elif active or providers:
            busy = _fresh_busy_rows(busy_work() if busy_rows is None else busy_rows, active)
            if mode is None:
                reason = _busy_reason(busy)
                omitted = len(active) - len(busy)
                if omitted:
                    reason += f", and {omitted} more"
            else:
                # Restart later: when the work ends, or once it is stopped.
                _cancel_deferred()
                _stop_result = None
                if mode == "when_idle":
                    _deferred = {"id": request_id, "expires_at": time.time() + DEFER_SECONDS, "all_workers": all_workers}
                    _deferred["task"] = asyncio.ensure_future(_restart_when_idle(request_id))
                    reason, queued = None, "Restarts when running work finishes"
                else:
                    task = asyncio.ensure_future(_stop_then_restart(request_id))
                    _stop_tasks.add(task)
                    task.add_done_callback(_stop_tasks.discard)
                    queued = "Stopping running work, then restarting"
                result = {"accepted": True, "reason": queued, "phase": state["phase"],
                          "version": state.get("version"), "busy": busy,
                          "deferred": mode == "when_idle", **_safe_waiting_status(state, busy)}
                _receipts[request_id] = (time.monotonic() + 60, result)
                return result
    if not reason:
        try:
            updates.enqueue(action)
        except ValueError as exc:
            reason = str(exc)
    queued = "Request queued"
    if action == "download" and state["phase"] == "idle":
        # Peers check on their own only once a day, so a fanned-out download
        # usually finds one that has not seen the new revision yet. The updater
        # checks first and downloads only if the check finds an update.
        queued = "Checking for an update to download"
    result = {"accepted": reason is None, "reason": reason or queued, "phase": state["phase"],
              "version": state.get("version")}
    if busy:
        result["busy"] = busy
    if action == "install":
        result.update(_safe_waiting_status({**state, "install_pending": reason is None or state.get("install_pending", False)}, busy or []))
    _receipts[request_id] = (time.monotonic() + 60, result)
    while len(_receipts) > 256:
        _receipts.popitem(last=False)
    return result


def _build():
    """The source revision and app version this worker runs, for a peer's deploy status."""
    from app.core.config import settings
    from app.core.file_logging import source_revision
    revision = source_revision()
    return {"revision": None if revision == "unknown" else revision, "app_version": settings.version}


def _in_background(coroutine):
    task = asyncio.ensure_future(coroutine)
    _change_tasks.add(task)

    def done(finished):
        _change_tasks.discard(finished)
        if not finished.cancelled() and finished.exception() is not None:
            logger.warning("Application update: could not show a change", exc_info=finished.exception())
    task.add_done_callback(done)


def _announce():
    """Have the screens open on this worker read the updates again now."""
    from app.core.global_events import global_events
    try:
        for kind in ("admin", "account", "paired"):
            global_events.resources_changed(RESOURCE, user_type=kind)
    except Exception:  # noqa: BLE001 - they also poll
        logger.debug("Application update: announcement failed", exc_info=True)


async def _tell_peers(**change):
    """Tell every reachable worker what changed. Builds that predate this decline it."""
    listing = await run_sync(runners.directory)
    await asyncio.gather(*(_remote(row, {"operation": "changed", **change}) for row in listing["runners"]
                           if not row["is_self"] and row["online"]))


async def _tell_peers_install():
    await _tell_peers(**await run_sync(_shared))


def _known(listing):
    """The workers there are, removed ones left out. None when the directory cannot say."""
    ids = {row["device_id"] for row in listing["runners"]}
    return ids if listing.get("self_device_id") in ids else None


def _shared():
    known = _known(runners.directory())
    return {"install": progress.shared(known), "cleared": progress.cleared(known)}


async def _follow(device_id, install, asked_at, cleared=None):
    """Take over what a peer says about the all-worker restarts it knows of."""
    def save():
        if updates.all_workers() or (install is None and cleared is None):
            listing = runners.directory()
            names = {row["device_id"]: "Current worker" if row["is_self"] else row["device_name"] for row in listing["runners"]}
            progress.follow(device_id, install, names if _known(listing) else {}, asked_at=asked_at,
                            cleared=cleared, me=listing.get("self_device_id"))
    try:
        await run_sync(save)
    except Exception:  # noqa: BLE001 - display only: never fail the status or the action it came with.
        logger.warning("Application update: could not follow the install of %s", device_id, exc_info=True)


def _load_operation():
    """The install to show and to wait for. What only peers told counts only
    while this worker takes part in all-worker updates."""
    return progress.load(known=_known(runners.directory()), copies=updates.all_workers())


async def _show_change():
    """Read every peer anew, then tell the open screens. A screen that read the
    old phases would see nothing moving and wait a minute to look again."""
    if await run_sync(updates.all_workers):
        reads = set()
        for row in (await run_sync(runners.directory))["runners"]:
            if row["is_self"] or not row["online"]:
                continue
            # A read already under way may have been answered before the change.
            _expire_peer(row["device_id"], accepted=False)
            reads.add(asyncio.ensure_future(_peer_status_for(row["device_id"], fresh=True)))
        if reads:
            _, late = await asyncio.wait(reads, timeout=CHANGE_READ_SECONDS)
            if late:
                _announce()  # what is known now, then again with the slow answer
                await asyncio.wait(late)
    _announce()


async def _record_own(act, body):
    """Do what a peer asked and keep this worker's restart before it goes away. Its number is this worker's to give."""
    own, install, number, result = {}, body["request_id"], body.get("number"), {"accepted": False}
    try:
        own = await _own_restart()
        number = progress.begin(install, [own], all_workers=True, asking=True,
                                number=number if type(number) is int and 0 <= number < 2**53 else 0)[own["device_id"]]
    except Exception:  # noqa: BLE001 - what the screens show never stops the restart.
        logger.warning("Application update: could not record this worker's restart", exc_info=True)
    try:
        result = await act
        return {**result, "number": number} if own and result["accepted"] else result
    finally:
        if own:
            progress.record(install, own["device_id"], result={**result, "version": None})


async def peer_action(body, from_device):
    context = engine.context()
    member = context.member(from_device) if context else None
    if not member or member.kind != membership.KIND_WORKER or member.status != membership.STATUS_ACTIVE:
        raise PermissionError("Only active account workers may request application updates")
    if body.get("operation") == "action" and isinstance(body.get("action"), dict):
        # Machine settings adds only a typed channel operation to this family.
        from app.core.worker_settings import ActionRequest, ReleaseChannel, apply_once, parse_request
        request = parse_request(body)
        if not isinstance(request, ActionRequest) or not isinstance(request.action, ReleaseChannel):
            raise ValueError("Only release-channel is supported by this update operation")
        return await apply_once(request, from_device)
    if body.get("operation") == "status":
        if "cleared" in body:  # what the asking worker knows, first: the answer then settles both
            await _follow(from_device, body.get("install"), time.time(), body["cleared"])
        state, known = await run_sync(updates.status), await run_sync(_shared)
        return {**state, **await _async_waiting_status(state), **_build(), "deferred": _deferred is not None,
                **await provider_updates.report(for_peer=True),
                "shared_install": known["install"], "cleared_installs": known["cleared"]}
    if body.get("operation") == "changed":
        if isinstance(body.get("discarded"), str):
            await run_sync(progress.discard, body["discarded"])
        if "install" in body:
            await _follow(from_device, body["install"], time.time(), body.get("cleared"))
        _in_background(_show_change())
        return {"accepted": True, "reason": "Noted"}
    if body.get("operation") != "action":
        raise ValueError("Unknown update operation")
    if not isinstance(body.get("request_id"), str) or not body["request_id"]:
        raise ValueError("Invalid update request id")
    expiry = body.get("expires_at")
    if type(expiry) not in (int, float) or not time.time() <= expiry <= time.time() + 15:
        raise ValueError("Update request expired; offline commands are not replayed")
    act = _local_action(body.get("action"), from_device + ":" + body["request_id"], body.get("mode"), for_peer=True, all_workers=True)
    result = await (_record_own(act, body) if body.get("action") == "install" and await run_sync(updates.all_workers) else act)
    logger.info("Application update action=%s mode=%s scope=current requested by worker %s: %s",
                body.get("action"), body.get("mode"), from_device, result["reason"])
    if result.get("accepted"):
        # The others in an install asked on a version that does not pass them on.
        if body.get("action") == "install" and body.get("install") and "number" not in body and not result.get("deferred"):
            await _follow(from_device, body["install"], time.time())
        _announce()
    return result


async def _remote(row, body):
    try:
        result = await asyncio.wait_for(control.call(row["device_id"], "application-update", body, timeout=3), timeout=5)
        if not isinstance(result, dict):
            raise ValueError("Invalid peer update response")
        fields = ("accepted", "reason", "supported", "allow_updates", "phase", "version", "running_version", "percent", "message", "error",
                  "request_pending", "checked_at", "channel", "release", "notes", "kind", "updater", "diagnostics",
                  "revision", "app_version", "busy", "deferred", "notice", "installer_newer", "retry_start", "installer_recommended",
                  "staged_version", "install_state", "blocked_by", "wait_reason", "restart_expires_at", "monitor_serving_idle_seconds", "stop_result",
                  "shared_install", "cleared_installs", "number")
        safe = updates.safe_update_metadata({key: result[key] for key in fields if key in result})
        safe.setdefault("channel", updates.reported_channel(result))  # a desktop that predates naming it
        if "providers" in result:  # peers that predate provider updates send none
            safe["providers"] = provider_updates.safe_rows(result["providers"])
            safe["providers_checking"] = result.get("providers_checking") is True
        return safe
    except control.ControlRefused:
        # The peer answered and declined (an older build without the updater
        # endpoint answers 404): it is definitively outside this update.
        return updates.safe_update_metadata({"accepted": None, "reason": "Worker declined application updates; not included",
                                             "supported": False, "phase": "unsupported"})
    except Exception:
        # "unknown", not "unsupported": an online worker whose status cannot be
        # read may still be preparing, so it must never count as excluded.
        return updates.safe_update_metadata({"accepted": None, "reason": "Worker unavailable or does not support application updates",
                                             "supported": False, "phase": "unknown"})


def _peer_entry(device_id):
    return _peer_status.setdefault(device_id, {"at": float("-inf"), "value": None, "task": None})


def _expire_peer(device_id, accepted=True):
    """An action was sent: read this peer anew, without forgetting it meanwhile.

    Dropping the reading made the next snapshot call the peer "Status
    unavailable" and hold the restart for it. Until the new reading lands, a
    peer that took the request shows it as queued. The new entry also orphans a
    read that started before the action."""
    value = _peer_entry(device_id)["value"]
    if value is not None and accepted:
        value = {**value, "request_pending": True}
    _peer_status[device_id] = {"at": float("-inf"), "value": value, "task": None, "changed": True}


async def _read_peer(device_id, entry):
    try:
        asked_at = time.time()
        value = await _remote({"device_id": device_id}, {"operation": "status", **await run_sync(_shared)})
        if "shared_install" in value:
            await _follow(device_id, value.pop("shared_install"), asked_at, value.pop("cleared_installs", None))
        entry.update(at=time.monotonic(), value=value, changed=False)
        return value
    finally:
        entry["task"] = None


async def _peer_status_for(device_id, *, fresh):
    """A peer's status: awaited when ``fresh``, else cached and refreshed behind the reply."""
    entry = _peer_entry(device_id)
    value = entry["value"]
    if not fresh and value is not None:
        busy = (value.get("phase") in ("checking", "downloading") or value.get("request_pending") or value.get("providers_checking")
                or provider_updates.outstanding(value, "updating"))
        ttl = PEER_STATUS_BUSY_TTL if busy else PEER_STATUS_TTL
        if time.monotonic() - entry["at"] < ttl:
            return value
    if entry["task"] is None:
        entry["task"] = asyncio.ensure_future(_read_peer(device_id, entry))
    task = entry["task"]
    if fresh:
        return await asyncio.shield(task)
    if value is not None and not entry.get("changed"):
        return value
    # A cold sidebar poll need not wait for the tunnel. The shared read
    # continues; only a real answer can include or exclude this worker.
    # ``reading`` tells the sidebar to ask again soon rather than report it.
    done, _ = await asyncio.wait({task}, timeout=0.1)
    if done:
        return task.result()
    return value or {"supported": False, "phase": "unknown", "reason": "Checking worker status", "reading": True}


def _verifying(operation):
    # An install being verified needs live readings; a timed-out one is settled.
    return (operation is not None and operation["phase"] != "complete"
            and any(time.time() - row["started_at"] < progress.STARTUP_TIMEOUT for row in operation["workers"]))


def _same(a, b):
    return bool(a and b and (a.startswith(b) or b.startswith(a)))


def _offers(rows, all_workers):
    """The updates included workers have found: [{version, channel, checked_at}]."""
    return [{"version": row["version"], "channel": row.get("channel"), "checked_at": row.get("checked_at")}
            for row in rows
            if (all_workers or row.get("is_self")) and row.get("online", True) and row.get("supported")
            and row.get("allow_updates") and row.get("phase") in ("available", "downloading", "ready")
            and row.get("version") and not _same(row["version"], row.get("running_version"))]


def _newer_offers(row, offers):
    """The ``offers`` on this worker's channel that it does not run."""
    return [offer for offer in offers if not _same(offer["version"], row.get("running_version"))
            and not (offer["channel"] and row.get("channel") and offer["channel"] != row["channel"])]


def _not_checked(row, offers):
    """An idle worker that has not read its feed since another worker found ``offers``."""
    for offer in _newer_offers(row, offers):
        checked, found = row.get("checked_at"), offer["checked_at"]
        if not isinstance(checked, (int, float)) or (isinstance(found, (int, float)) and checked < found):
            return True
    return False


def _check_first(row):
    """A retained idle download is not an offer to download or install yet."""
    return row.get("phase") == "idle" and bool(row.get("staged_version"))


def classify(row, all_workers, offers=(), refusals=None):
    """A worker's part in the next update: ``{"role", "label"}``.

    Roles: excluded (not part of this update), preparing, available, staged,
    and unknown (an included worker whose state cannot be trusted; restart
    waits for it). DesktopUpdateButton.svelte keeps a fallback copy of this for
    workers that predate it; keep the two in step.
    """
    phase = row.get("phase")
    if not all_workers and row.get("is_self") is False:
        # A peer read only to verify an earlier all-worker install.
        return {"role": "excluded", "label": "Not in scope; current worker only"}
    if not row.get("online", True):
        return {"role": "excluded", "label": row.get("reason") or "Offline; not included"}
    # A failed status read is not proof the worker sits this update out.
    if phase == "unknown":
        return {"role": "unknown", "label": "Checking worker status…" if row.get("reading") else "Status unavailable"}
    if not row.get("supported"):
        return {"role": "excluded", "label": row.get("reason") or "No application updater; not included"}
    if not row.get("allow_updates"):
        return {"role": "excluded", "label": "Updates disabled on this worker; not included"}
    # Before the same-version test: the container updater fills ``version``
    # with the RUNNING revision on this phase, so it would read as current (#1901).
    if phase == "image-required":
        return {"role": "excluded", "label": row.get("message") or "Needs a new Docker image; not included"}
    if _check_first(row):
        if row.get("request_pending"):
            return {"role": "preparing", "label": "Request queued; waiting for the updater"}
        return {"role": "available", "label": "Check for updates before restarting"}
    # Containers name the RUNNING revision while idle, checking or after an error.
    # Only a check that succeeded says "current", and only one as recent as the
    # offer another worker found. An error is never that: the feed may have been
    # read just before the download it names failed.
    names_running = _same(row.get("version"), row.get("running_version"))
    unseen = phase in ("idle", "checking") and _not_checked(row, offers)
    if names_running and phase not in ("downloading", "error") and not unseen:
        return {"role": "excluded", "label": "Already up to date"}
    # Queued but not yet taken (a desktop takes requests on its 30 s report).
    if row.get("request_pending") and phase != "ready":
        return {"role": "preparing", "label": "Request queued; waiting for the updater"}
    refused = (refusals or {}).get(row.get("device_id"))
    if refused and phase not in ("checking", "downloading", "ready", "image-required"):
        return {"role": "unknown", "label": f"Refused: {refused}"}
    if phase == "checking":
        return {"role": "preparing", "label": "Checking for updates…"}
    if phase == "downloading":
        percent = row.get("percent")
        suffix = f" {round(percent)}%" if isinstance(percent, (int, float)) else ""
        return {"role": "preparing", "label": f"{row.get('message') or 'Downloading update…'}{suffix}"}
    if phase == "ready":
        if row.get("deferred"):
            return {"role": "staged", "label": "Restarts when work finishes"}
        error = row.get("error")
        return {"role": "staged", "label": f"Staged, awaiting restart. {error}" if error else "Staged, awaiting restart"}
    if phase == "available":
        # A desktop says why it offers an update again: its last first start did not finish.
        label = (row.get("retry_start") is True and row.get("message")) or "Update available; not downloaded"
        return ({"role": "available", "label": label} if row.get("version")
                else {"role": "excluded", "label": "No update offered"})
    if phase == "error":
        return ({"role": "available", "label": row.get("error") or "Download failed; retry"}
                if row.get("version") and (not names_running or _newer_offers(row, offers))
                else {"role": "unknown", "label": row.get("error") or "Update check failed"})
    if phase == "idle" and unseen:
        return {"role": "available", "label": NOT_CHECKED}
    message = row.get("message")
    # An idle desktop names no version; its own check having run is the answer.
    checked = phase == "idle" and isinstance(row.get("checked_at"), (int, float)) and not row.get("error")
    return {"role": "excluded", "label": (message if message and not updates.IN_PROGRESS.search(message) else "")
            or ("Already up to date" if checked else "No update offered")}


# The desktop launcher's own words when only a newer installer can finish the
# update (desktop/src/main/source-updates.ts and installed-entry.ts). The shell
# reports them as free text, so they are read here, on the worker that builds
# the snapshot: peers on older builds get the same answer.
_INSTALLER = re.compile(r"install the latest (?:ai shuffle installer|desktop launcher)"
                        r"|install a verified newer (?:build|release)", re.I)
# A revision whose first start failed is refused until a newer update. The
# installer helps only when it is a newer release than the one running, which
# the desktop reports as ``installer_newer``; otherwise its link is a dead end
# (it would reinstall the same version), so the owner checks again instead.
_FAILED_START = re.compile(r"this revision failed to start", re.I)
# Said only when the launcher kept the previous files and database: "Previous
# files and data have been retained", "Your files and data have been kept", or
# a missing restore point, which requireRestorePoint refuses before the update's
# first database start, so the database was never opened by the new build.
_KEPT = re.compile(r"(?:previous files and|your files and) data have been (?:retained|kept)"
                   r"|no verified database restore point exists", re.I)


def remedy(row):
    """What only the owner can do for a worker: ``{"remedy", "data_kept"}``.

    ``remedy`` is "installer" when the in-app updater cannot finish and the
    latest installer must be run (a desktop that cannot update itself, or one
    whose update needs a newer installer or launcher), else None. ``data_kept``
    is True only when the launcher said the previous data was kept.
    """
    if row.get("kind") != "desktop" or not row.get("online", True):
        return {"remedy": None, "data_kept": False}
    text = " ".join(str(row.get(key) or "") for key in ("error", "message"))
    needed = (row.get("phase") == "unsupported" or bool(_INSTALLER.search(text))
              or (bool(_FAILED_START.search(text)) and row.get("installer_newer") is True))
    return {"remedy": "installer" if needed else None, "data_kept": needed and bool(_KEPT.search(text))}


def installer_recommended(row):
    """True when a desktop's in-app updates work but the installed launcher
    stays older than its version's, so the latest installer is recommended
    (desktop/src/main/installer-advice.ts). Never alongside the "installer" remedy."""
    return (row.get("kind") == "desktop" and row.get("online", True) and row.get("installer_recommended") is True
            and row.get("phase") != "unsupported" and remedy(row)["remedy"] is None)


def plan(rows, operation=None):
    """What one click does next, from rows already carrying ``role`` and ``label``."""
    targets = [row for row in rows if row["role"] != "excluded"]
    preparing = any(row["role"] == "preparing" for row in targets)
    check_first = [row for row in targets if row["role"] == "available" and _check_first(row)]
    available = any(row["role"] == "available" and not _check_first(row) for row in targets)
    staged = sum(row["role"] == "staged" for row in targets)
    unknown = [row for row in targets if row["role"] == "unknown"]
    # A restart ends a provider update running on that worker, so its own come
    # first. A provider update on any other worker holds nothing back.
    own = [(row, item) for row in targets if row["role"] == "staged"
           for item in provider_updates.outstanding(row, "available", "updating")]
    outstanding = any(provider_updates.outstanding(row) for row in rows)
    # Restart is offered only once EVERY included worker is staged, never on the first one.
    ready = staged > 0 and not preparing and not available and not unknown and not check_first and not own
    waits = ", ".join(f"{row['device_name']} ({row['label']})" for row in unknown)
    held = f"Restart waits for {waits}." if staged and not preparing and not available and unknown else ""
    if own and not held:
        held = f"Restart waits for {', '.join(f'{item['name']} on {row['device_name']}' for row, item in own)}."
    if check_first:
        held = f"Check for updates needed on {', '.join(row['device_name'] for row in check_first)}; nothing was installed"
    return {"action": "check" if check_first else "install" if ready
            else "download" if available or outstanding else "check",
            "ready": ready, "preparing": preparing, "available": available, "staged": staged,
            "included": len(targets), "held": held,
            "waiting": bool(operation and operation.get("phase") == "waiting")}


def _discover(rows, busy):
    """Send a check to included workers that have not seen an update another worker found."""
    if busy or _dispatch_lock.locked():
        return
    now = time.monotonic()
    for row in rows:
        if row["label"] != NOT_CHECKED or now - _discovery.get(row["device_id"], -DISCOVERY_SECONDS) < DISCOVERY_SECONDS:
            continue
        _discovery[row["device_id"]] = now
        request_id = uuid.uuid4().hex
        logger.info("Application update: asking %s to check its feed; another worker found an update",
                    row["device_name"])
        if row.get("is_self"):
            local_action("check", request_id)
            continue
        task = asyncio.ensure_future(_remote(row, {"operation": "action", "action": "check", "request_id": request_id,
                                                   "expires_at": time.time() + 10}))
        _discovery_tasks.add(task)
        task.add_done_callback(_discovery_tasks.discard)
        # Its next status read must show the check rather than the cached idle.
        _expire_peer(row["device_id"])


async def _own_row(local, listing):
    return {"device_id": listing.get("self_device_id") or "local", "device_name": "Current worker", "is_self": True,
            "online": True, **local, **await _async_waiting_status(local), "deferred": _deferred is not None,
            **await provider_updates.report()}


async def _rows_in_scope(all_workers):
    """The rows an action may reach, already classified. Never reads a peer for
    an action that stays on this worker."""
    if all_workers:
        return [row for row in (await snapshot(fresh=True))["workers"] if row["online"]]
    row = await _own_row(await run_sync(updates.status), await run_sync(runners.directory))
    return [{**row, **classify(row, False, _offers([row], False), _refusals)}]


async def snapshot(*, fresh=False):
    local = await run_sync(updates.status)
    listing = await run_sync(runners.directory)
    rows = [await _own_row(local, listing)]
    operation = await run_sync(_load_operation)
    # A worker that is done is not judged again, so it no longer needs reading.
    tracked = ({row["device_id"] for row in operation["workers"] if row.get("status") not in progress.DONE}
               if operation and operation["phase"] != "complete" else set())
    verifying = _verifying(operation)
    fresh = fresh or verifying
    if local["update_all_workers"] or tracked:
        async def read(row):
            # Directory/discovery records identify peers; only their status
            # producer may supply updater metadata. Offline rows stay unknown.
            row = {key: value for key, value in row.items() if key not in ("updater", "diagnostics")}
            if not row["online"]:
                return {**row, "supported": False, "phase": "unsupported", "reason": "Offline; not queued"}
            return {**row, **await _peer_status_for(row["device_id"], fresh=fresh)}
        rows.extend(await asyncio.gather(*(read(row) for row in listing["runners"]
                                          if not row["is_self"] and (local["update_all_workers"] or row["device_id"] in tracked))))
        # Those readings may have brought an install a peer started, or ended one.
        operation = await run_sync(_load_operation)
        verifying = _verifying(operation)
    # A peer's stop finishes after its action reply. Correlate the later status
    # receipt with this operation, never a historical failure or another sender.
    # record() fences the persisted write if a new dispatch races this snapshot.
    if operation:
        by_device = {row["device_id"]: row for row in rows}
        for target in operation["workers"]:
            outcome = by_device.get(target["device_id"], {}).get("stop_result") or {}
            if (_install_id(outcome.get("request_id")) == target["install"] and outcome.get("accepted") is False
                    and target.get("accepted") is not False):
                await run_sync(progress.record, target["install"], target["device_id"], result=outcome)
                target.update(accepted=False, reason=outcome.get("reason") or "Restart refused after stopping work")
    observed = await run_sync(progress.observe, operation, rows)
    global _refusals_at
    if (_refusals and observed and observed.get("phase") == "complete"
            and (observed.get("completed_at") or 0) >= _refusals_at):
        _refusals.clear()  # an install finished after them; they are history
    all_workers = local["update_all_workers"]
    offers = _offers(rows, all_workers)
    for row in rows:
        row.update(classify(row, all_workers, offers, _refusals), **remedy(row), installer_recommended=installer_recommended(row))
        if not (all_workers or row.get("is_self")):
            row.update(providers=[], providers_checking=False)  # read only to verify an earlier install
        if row.get("install_state") == "idle" and row.get("phase") != "ready":
            row["blocked_by"] = []  # older peers list their running work with nothing to restart for
    if all_workers:
        _discover(rows, verifying)
    # Only return display fields, never peer endpoints/certificates.
    fields = ("device_id", "device_name", "is_self", "online", "supported", "allow_updates", "phase", "version", "running_version", "percent", "message", "error", "reason",
              "request_pending", "checked_at", "channel", "release", "notes", "role", "label", "deferred", "notice", "updater", "diagnostics",
              "providers", "providers_checking", "reading", "remedy", "data_kept", "installer_recommended", "staged_version", "install_state", "blocked_by", "wait_reason", "restart_expires_at", "monitor_serving_idle_seconds", "stop_result")
    # server_time lets a browser judge how recent a completion is without
    # trusting its own clock (completed_at is stamped by this worker).
    return {"allow_updates": local["allow_updates"], "update_all_workers": all_workers,
            "server_time": time.time(),
            "operation": observed,
            "plan": plan(rows, observed),
            "refusals": dict(_refusals),
            "workers": [updates.safe_update_metadata({key: row.get(key) for key in fields}) for row in rows]}


async def dispatch(action, mode=None, scope=None, targets=None):
    """``scope`` "current" acts on this worker only, even when "Update all
    workers" is on (an agent updating its own worker must not restart peers).

    ``targets`` is what the person was shown, as device ids: ``{"app": [...],
    "providers": [...]}``, those whose AI Shuffle is updated or restarted and
    those whose Claude Code or Antigravity is. Nothing else is acted on, and a
    restart that would reach another worker is not sent to any."""
    async with _dispatch_lock:
        accepted = set()
        try:
            result = await _dispatch(action, mode, scope, targets)
            if result.get("sent") != "cancel":
                accepted = {row["device_id"] for row in result["results"] if row.get("accepted")}
            if result["scope"] == "all":
                _in_background(_tell_peers_install())
            _announce()
            return result
        except ValueError as exc:
            resolved_scope = "all" if await _in_scope(scope) else "current"
            logger.info("Application update refusal action=%s mode=%s scope=%s delivery=%s: %s",
                        action, mode, resolved_scope, "not_sent" if isinstance(exc, UpdateNotSent) else "unknown", exc)
            if isinstance(exc, WorkersChanged):
                return {"scope": resolved_scope, "sent": None, "action": action, "mode": mode, "request_state": "not_sent",
                        "changed": True, "reason": str(exc), "results": []}
            if not isinstance(exc, UpdateNotSent) or action != "install" or mode not in ("stop", "when_idle") or scope not in (None, "current"):
                raise
            targets = exc.targets
            if not targets:
                listing = await run_sync(runners.directory)
                targets = [row for row in listing["runners"] if resolved_scope == "all" and not row["is_self"]]
                targets.append({"device_id": listing.get("self_device_id") or "local", "device_name": "Current worker"})
            results = [{"device_id": row["device_id"], "device_name": row["device_name"], "accepted": False,
                        "request_state": "not_sent", "mode": mode,
                        "reason": str(exc)} for row in targets]
            # No delivery happened: preserve actual refusals from the active
            # operation. These request-local rows already explain non-delivery.
            return {"scope": resolved_scope, "sent": None, "action": action, "mode": mode,
                    "request_state": "not_sent", "results": results}
        finally:
            # An action changes peer phases: the next snapshot must read them anew.
            for device_id in list(_peer_status):
                _expire_peer(device_id, device_id in accepted)


async def _dispatch(action, mode=None, scope=None, targets=None):
    global _refusals_at
    if action not in ("check", "download", "install", "cancel", PROVIDERS_ACTION):
        raise ValueError("Unknown update action")
    if mode not in (None, "when_idle", "stop") or (mode and action != "install"):
        raise ValueError("Unknown update mode")
    if scope not in (None, "current"):
        raise ValueError("Unknown update scope")
    if targets is not None and action in ("check", "cancel"):
        raise ValueError(f"A {action} goes to every worker in scope and takes no targets")
    if action == "cancel":
        return await _send_cancel(scope)
    if action == PROVIDERS_ACTION:
        result = await _update_providers(scope, action, targets)
        if result is None:
            raise UpdateNotSent("No provider update to install")
        return result
    if not await run_sync(updates.allowed):
        # The switch covers AI Shuffle itself. Provider updates have their own,
        # and the button still installs those.
        result = await _update_providers(scope, action, targets) if action == "download" else None
        if result is None:
            raise UpdateNotSent("Application updates are disabled in Account settings")
        return result
    result = await _send(action, mode, scope, targets)
    # A refused check holds nothing back: the usual reason is a check or download
    # already running there, whose own result must still show. Disabled or
    # unsupported workers are already excluded by their status. The same goes
    # for a download or install refused by a worker that was checking or
    # downloading at the time (#519): what it then finds is its answer.
    refused = {} if result.get("sent", action) == "check" else {
        row["device_id"]: row.get("reason") or "Refused" for row in result["results"]
        if not row.get("accepted") and row.get("device_id") and not row.get("providers_only") and not _preparing_refusal(row)}
    _refusals.clear()
    _refusals.update(refused)
    _refusals_at = time.time()
    for row in result["results"]:
        logger.info("Application update action=%s mode=%s scope=%s for %s: %s (%s)",
                    result.get("sent", action), mode, result.get("scope"), row["device_name"],
                    "accepted" if row.get("accepted") else "refused", row.get("reason"))
    return result


def _preparing_refusal(row: dict) -> bool:
    """A refusal only because a check or download was already running on that worker."""
    preparing = row.get("phase") in ("checking", "downloading")
    return preparing or row.get("reason") == IN_PROGRESS_REASON


async def _in_scope(scope):
    """Whether an action fans out to every worker: the policy, unless the caller asked for this one."""
    return scope != "current" and await run_sync(updates.all_workers)


async def _send_cancel(scope=None):
    """Drop a waiting "Restart when they finish" on every worker in scope."""
    listing = await run_sync(runners.directory)
    request_id = uuid.uuid4().hex
    results = []
    all_workers = await _in_scope(scope)
    if all_workers:
        results = list(await asyncio.gather(*(_act(row, "cancel", request_id) for row in listing["runners"]
                                             if not row["is_self"] and row["online"])))
    self_row = {"device_id": listing.get("self_device_id") or "local", "device_name": "Current worker"}
    results.append({**self_row, **local_action("cancel", request_id)})
    return {"scope": "all" if all_workers else "current", "sent": "cancel", "results": results}


def _move_past(operation):
    return progress.discard(workers=[row for row in (operation or {"workers": ()})["workers"] if row.get("status") not in (None, "waiting")])


async def _send(action, mode=None, scope=None, targets=None):
    operation = await run_sync(_load_operation)
    if operation and operation["phase"] != "complete":
        operation = (await snapshot())["operation"]
        if operation and operation["phase"] == "waiting":
            raise UpdateNotSent("Waiting on workers to finish the previous update")
        if operation and operation["phase"] == "error" and action != "install":
            # A new check or download moves past a failed install. Live worker
            # errors still show on their rows; the old error could otherwise
            # stay on the button for good when its target can never run (the
            # worker was reinstalled). A worker still starting is waited for.
            for install in await run_sync(_move_past, operation):
                if await _in_scope(scope):
                    _in_background(_tell_peers(discarded=install))
    listing = await run_sync(runners.directory)
    all_workers = await _in_scope(scope)
    request_id = uuid.uuid4().hex
    self_row = {"device_id": listing.get("self_device_id") or "local", "device_name": "Current worker"}
    if action == "download":
        rows = await _rows_in_scope(all_workers)
        # Only the workers that are behind. When none is known to be, a download
        # asks every worker to look again, as a plain request always did.
        behind = _shown([row for row in rows if row["role"] in ("available", "unknown", "preparing")], targets, "app")
        providers = _shown([row for row in rows if provider_updates.outstanding(row)], targets, "providers")
        if not behind and not providers:
            if targets is not None:
                raise WorkersChanged
            behind = rows
        return {"scope": "all" if all_workers else "current", "sent": action,
                "results": await _prepare(behind, providers, request_id)}
    staged = None
    if action == "install" and all_workers:
        # Never restart part of the fleet: a worker that still has to download
        # (often one that has not checked yet) is sent the download instead,
        # and nothing installs until every included worker is staged.
        current = await snapshot(fresh=True)
        if current["plan"]["waiting"]:
            # That reading found an install another worker had already started.
            raise UpdateNotSent("Waiting on workers to finish the previous update")
        due = [row for row in current["workers"] if row["role"] in ("staged", "available")]
        operation = current.get("operation")
        if len(_shown(due, targets, "app")) < len(due):
            raise WorkersChanged
        if not current["plan"]["ready"]:
            included = [row for row in current["workers"] if row["role"] != "excluded"]
            providers = _shown([row for row in current["workers"] if provider_updates.outstanding(row)], targets, "providers")
            if targets is not None and not included and not providers:
                raise WorkersChanged  # the named ones are all done
            if mode in ("stop", "when_idle"):
                raise UpdateNotSent(current["plan"]["held"] or "Not every worker is staged yet; nothing was installed", included)
            check_first = [row for row in current["workers"] if row["role"] == "available" and _check_first(row)]
            behind = check_first or [row for row in current["workers"] if row["role"] == "available"]
            if not behind and not providers:
                raise UpdateNotSent(current["plan"]["held"] or "Not every worker is staged yet; nothing was installed", included)
            action = "check" if check_first else "download"
            results = (await asyncio.gather(*(_act(row, action, request_id) for row in behind)) if check_first
                       else await _prepare(behind, providers, request_id))
            return {"scope": "all", "sent": action,
                    "held": current["plan"]["held"] or "Not every worker is staged yet; nothing was installed",
                    "results": list(results)}
        # Restart the staged workers only. One that is up to date has nothing to
        # install: sending it the restart anyway got back a refusal listing its
        # running work, which read as work this update had to stop.
        staged = {row["device_id"] for row in current["workers"] if row["role"] == "staged"}
        listing = {**listing, "runners": [row for row in listing["runners"] if row["device_id"] in staged]}
        # Provider updates elsewhere need no restart and go along with it.
        elsewhere = _shown([row for row in current["workers"] if row["device_id"] not in staged
                            and provider_updates.outstanding(row, "available")], targets, "providers")
        await asyncio.gather(*(_act(row, PROVIDERS_ACTION, f"{request_id}:providers") for row in elsewhere))
    elif action == "install":
        if not _shown([self_row], targets, "app"):
            raise WorkersChanged
        state = await run_sync(updates.status)
        if state["phase"] != "ready" or _same(state.get("version"), state.get("running_version")):
            # Nothing here to install: the worker says so itself. A tracked
            # install would "verify" the version that already runs.
            return {"scope": "current", "sent": action, "results": [{**self_row, **await _local_action(action, request_id, mode)}]}
    include_self = staged is None or self_row["device_id"] in staged
    if action == "install":
        peers = [row for row in listing["runners"] if all_workers and not row["is_self"] and row["online"]]
        await run_sync(_move_past, operation)
        own = [await _own_restart()] if include_self else []
        numbers = await run_sync(lambda: progress.begin(request_id, [*peers, *own],
                                                        all_workers=all_workers, asking=True))
    results = []
    if all_workers:
        semaphore = asyncio.Semaphore(8)
        async def send(row):
            if not row["online"]:
                result = {"accepted": False, "reason": "Offline; not queued"}
            else:
                async with semaphore:
                    if action == "install":
                        state = await _remote(row, {"operation": "status"})
                        await run_sync(progress.record, request_id, row["device_id"], target_version=state.get("version"),
                                       from_version=state.get("running_version"))
                    body = {"operation": "action", "action": action, "request_id": request_id, "expires_at": time.time() + 10}
                    if mode:
                        body["mode"] = mode
                    if action == "install":
                        body.update(number=numbers[row["device_id"]],  # and for a version without numbers, the install
                                    install=await run_sync(lambda: progress.shared(asking=True)))
                    result = await _remote(row, body)
                    if action == "install":
                        await run_sync(progress.record, request_id, row["device_id"], result=result)
            return {"device_id": row["device_id"], "device_name": row["device_name"], **result}
        results = await asyncio.gather(*(send(row) for row in listing["runners"] if not row["is_self"]))
    # Queue the initiating worker LAST so its restart cannot strand the fanout.
    if include_self:
        local = await _local_action(action, request_id, mode, all_workers=all_workers)
        if action == "install":
            await run_sync(progress.record, request_id, self_row["device_id"], result=local)
        results.append({**self_row, **local})
    return {"scope": "all" if all_workers else "current", "sent": action, "results": results}


async def _update_providers(scope, sent, targets=None):
    """Only the provider updates, on every worker in scope that has one."""
    all_workers = await _in_scope(scope)
    rows = _shown([row for row in await _rows_in_scope(all_workers) if provider_updates.outstanding(row)], targets, "providers")
    if not rows:
        if targets is not None:
            raise WorkersChanged
        return None
    return {"scope": "all" if all_workers else "current", "sent": sent,
            "results": await _prepare([], rows, uuid.uuid4().hex)}


async def _prepare(app, providers, request_id):
    """Get workers ready: the app's download and each outstanding provider
    update. One result per worker; ``providers_only`` marks one that was not
    asked to download AI Shuffle, whose refusal says nothing about the app."""
    download = {row["device_id"] for row in app}
    update = {row["device_id"] for row in providers}
    rows = {row["device_id"]: row for row in [*app, *providers]}

    async def send(row):
        device_id, result = row["device_id"], None
        if device_id in update:
            result = {**await _act(row, PROVIDERS_ACTION, f"{request_id}:providers"), "providers_only": True}
        if device_id in download:
            result = await _act(row, "download", request_id)
        return result

    return list(await asyncio.gather(*(send(row) for row in rows.values())))


async def _act(row, action, request_id):
    """Send one action to one snapshot row, the current worker included."""
    if row.get("is_self"):
        result = await _local_action(action, request_id)
    else:
        result = await _remote(row, {"operation": "action", "action": action, "request_id": request_id,
                                     "expires_at": time.time() + 10})
    return {"device_id": row["device_id"], "device_name": row["device_name"], **result}
