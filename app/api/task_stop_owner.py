"""Stopping one background task (or swarm) of a chat that runs on another worker.

A chat owned by another worker is a read-only mirror here: its shells and
subagents run there, and this worker has nothing of theirs to stop. The "x"
on a running task is forwarded to the owner, as the chat's Stop already is.
"""
import logging
from typing import Callable, Optional

from app.db.async_database import run_sync
from app.network import control, engine

logger = logging.getLogger(__name__)

ACTION = "session-task-stop"


async def forward_task_stop(session: dict, task_id: str) -> Optional[dict]:
    """The owner's answer to stopping ``task_id``, or None when the chat is ours.

    Never raises for a network failure: the answer is ``ok: false`` with a
    ``detail`` that says why, so the UI can show it.
    """
    owner = await run_sync(control.owner_of, session)
    if owner is None:
        return None
    try:
        result = await control.call(owner, ACTION, {"session_id": session["id"], "task_id": task_id})
    except control.ControlRefused as exc:
        if "Unknown control action" in str(exc):
            name, _ = await run_sync(control._names, engine.require_context(), owner)
            detail = (f"{name} needs an update to stop a single task. "
                      "Update it, or use Stop to stop everything in this chat.")
        else:
            detail = str(exc) or "The worker that runs this chat refused the stop."
        return _failed(task_id, detail)
    except control.RunnerUnreachable as exc:
        # maybe-applied: the stop may have landed, and the row will
        # settle from the owner's events if it did.
        logger.info("Task stop for %s/%s did not reach %s: %s", session.get("id"), task_id, owner, exc)
        return _failed(task_id, str(exc))
    if not isinstance(result, dict) or not isinstance(result.get("ok"), bool):
        return _failed(task_id, "The worker that runs this chat sent an answer that could not be read.")
    return result


def _failed(task_id: str, detail: str) -> dict:
    # ``message`` is for the person: the UI shows it in place of its own guess.
    return {"ok": False, "kind": "agent", "task_id": task_id, "detail": detail,
            "message": f"Couldn't stop the task. {detail}"}


async def handle_task_stop(body: dict, from_device: str) -> dict:
    """Owner side: stop one background task of a chat this worker runs.

    Device-token authentication is enforced by /peer/control. Ownership is
    checked again here so a peer cannot turn this worker into a relay or make
    it act on a mirror of its own.
    """
    from app.core.query_engine import stop_session_task

    session_id = str(body.get("session_id") or "")
    task_id = body.get("task_id")
    if not isinstance(task_id, str) or not task_id or len(task_id) > 200:
        raise ValueError("Invalid task id")
    await run_sync(control._require_owned, session_id)
    logger.info("Worker %s stopped task %s of %s", from_device, task_id, session_id)
    return await stop_session_task(session_id, task_id)


# A swarm row's "x" (cancel the whole workflow) has the same problem: its
# coordinator runs on the worker that runs the chat.
SWARM_ACTION = "session-swarm-cancel"


async def forward_swarm_cancel(session: dict, swarm_id: str) -> Optional[dict]:
    """The owner's answer to cancelling ``swarm_id``, or None when the chat is ours.

    The answer is ``{"swarm": ...}`` on success, else ``{"error": "unknown" |
    "unavailable", "detail": ...}`` so the caller keeps its 404/409 split.
    """
    owner = await run_sync(control.owner_of, session)
    if owner is None:
        return None
    try:
        result = await control.call(owner, SWARM_ACTION, {"session_id": session["id"], "swarm_id": swarm_id})
    except control.ControlRefused as exc:
        if "Unknown control action" in str(exc):
            name, _ = await run_sync(control._names, engine.require_context(), owner)
            return {"error": "unavailable", "detail": f"{name} needs an update to cancel a swarm from here. "
                    "Update it, or use Stop to stop everything in this chat."}
        return {"error": "unavailable", "detail": str(exc) or "The worker that runs this chat refused."}
    except control.RunnerUnreachable as exc:  # maybe-applied: cancel repeats safely; the owner's events settle it
        logger.info("Swarm cancel for %s/%s did not reach %s: %s", session.get("id"), swarm_id, owner, exc)
        return {"error": "unavailable", "detail": f"Couldn't cancel the swarm. {exc}"}
    if not isinstance(result, dict) or not ("swarm" in result or result.get("error") in ("unknown", "unavailable")):
        return {"error": "unavailable", "detail": "The worker that runs this chat sent an answer that could not be read."}
    return result


async def handle_swarm_cancel(body: dict, from_device: str) -> dict:
    """Owner side: cancel one swarm of a chat this worker runs."""
    from app.core import swarm

    session_id = str(body.get("session_id") or "")
    swarm_id = body.get("swarm_id")
    if not isinstance(swarm_id, str) or not swarm_id or len(swarm_id) > 200:
        raise ValueError("Invalid swarm id")
    await run_sync(control._require_owned, session_id)
    logger.info("Worker %s cancelled swarm %s of %s", from_device, swarm_id, session_id)
    try:
        snapshot = await swarm.cancel(session_id, swarm_id)
    except ValueError as exc:
        return {"error": "unknown", "detail": str(exc)}
    except swarm.SwarmUnavailableError as exc:
        return {"error": "unavailable", "detail": str(exc)}
    # The snapshot carries task briefs and reports. Control may travel as
    # plain HTTP on a LAN, so send them only over HTTPS; otherwise the viewing
    # worker reads them from its copy, which arrives by the encrypted sync.
    return {"swarm": snapshot if control.inbound_https.get() else swarm_receipt(snapshot)}


def swarm_receipt(snapshot) -> Optional[dict]:
    """A swarm snapshot without its task briefs and reports."""
    if not isinstance(snapshot, dict):
        return None
    return {key: snapshot.get(key) for key in ("id", "session_id", "status")}


# A row paused by a usage limit is stopped by cancelling its scheduled resume,
# and that wakeup is armed on the worker that runs the chat.
RESUME_ACTION = "session-paused-task-cancel"


async def forward_paused_task_cancel(session: dict, task_id: str) -> Optional[dict]:
    """The owner's ``{"cancelled": bool}``, ``{"error": "unknown" | "unavailable",
    "detail": ...}``, or None when the chat is ours."""
    owner = await run_sync(control.owner_of, session)
    if owner is None:
        return None
    try:
        result = await control.call(owner, RESUME_ACTION, {"session_id": session["id"], "task_id": task_id})
    except control.ControlRefused as exc:
        if "Unknown control action" in str(exc):
            name, _ = await run_sync(control._names, engine.require_context(), owner)
            return {"error": "unavailable", "detail": f"{name} needs an update to stop a paused task from here. "
                    "Update it, or use Stop to stop everything in this chat."}
        return {"error": "unavailable", "detail": str(exc) or "The worker that runs this chat refused."}
    except control.RunnerUnreachable as exc:  # maybe-applied: cancel repeats safely; the owner's events settle it
        logger.info("Paused task cancel for %s/%s did not reach %s: %s", session.get("id"), task_id, owner, exc)
        return {"error": "unavailable", "detail": str(exc)}
    if not isinstance(result, dict) or not (isinstance(result.get("cancelled"), bool)
                                            or result.get("error") == "unknown"):
        return {"error": "unavailable", "detail": "The worker that runs this chat sent an answer that could not be read."}
    return result


async def handle_paused_task_cancel(body: dict, from_device: str) -> dict:
    """Owner side: cancel the scheduled resume of one paused worker of a chat
    this worker runs. Only a worker of that chat: never another chat's."""
    from app.core import limit_resume

    session_id = str(body.get("session_id") or "")
    task_id = body.get("task_id")
    if not isinstance(task_id, str) or not task_id or len(task_id) > 200:
        raise ValueError("Invalid task id")
    await run_sync(control._require_owned, session_id)
    if task_id not in await run_sync(limit_resume.paused_workers_of, session_id):
        return {"error": "unknown", "detail": "No paused worker with that id"}
    logger.info("Worker %s cancelled the paused task %s of %s", from_device, task_id, session_id)
    return {"cancelled": await limit_resume.cancel(task_id)}


# The "x" on the wake-up a resting chat waits for. The wake is armed on the
# worker that runs the chat.
WAKE_ACTION = "session-wake-cancel"


async def cancel_wake_here(session_id: str, wake_at: float, *, authorize_once: Callable[[], None]) -> dict:
    """Cancel it on the worker that runs the chat, and say what the chat waits
    for now: the push that says so goes to the chat's own user, so an owner
    looking at an API user's chat would not hear of it."""
    from app.core import wakeup_service
    from app.db.background_tasks import get_running_task_presence

    cancelled = await wakeup_service.cancel_waiting_wake(session_id, wake_at, authorize_once=authorize_once)
    now = (await run_sync(get_running_task_presence, [session_id])).get(session_id, {})
    return {"cancelled": cancelled, "has_running_tasks": bool(now.get("has_running_tasks")),
            "next_wake_at": now.get("next_wake_at")}


async def forward_wake_cancel(session: dict, wake_at: float, *, as_admin: bool) -> Optional[dict]:
    """The owner's :func:`cancel_wake_here`, ``{"error": "forbidden" | "unavailable",
    "detail": ...}``, or None when the chat is ours. ``as_admin``: the person may
    also cancel a resume that was armed once, by hand."""
    owner = await run_sync(control.owner_of, session)
    if owner is None:
        return None
    try:
        result = await control.call(owner, WAKE_ACTION, {
            "session_id": session["id"], "wake_at": wake_at, "as_admin": as_admin})
    except control.ControlRefused as exc:
        if "Unknown control action" in str(exc):
            name, _ = await run_sync(control._names, engine.require_context(), owner)
            return {"error": "unavailable", "detail": f"{name} needs an update to cancel a wake-up from here."}
        return {"error": "unavailable", "detail": str(exc) or "The worker that runs this chat refused."}
    except control.RunnerUnreachable as exc:  # maybe-applied: cancel repeats safely; the owner's events settle it
        logger.info("Wake-up cancel for %s did not reach %s: %s", session.get("id"), owner, exc)
        return {"error": "unavailable", "detail": str(exc)}
    if not isinstance(result, dict) or not (isinstance(result.get("cancelled"), bool)
                                            or result.get("error") == "forbidden"):
        return {"error": "unavailable", "detail": "The worker that runs this chat sent an answer that could not be read."}
    return result


async def handle_wake_cancel(body: dict, from_device: str) -> dict:
    """Owner side: cancel the wake-up a chat this worker runs is waiting for."""
    session_id = str(body.get("session_id") or "")
    wake_at = body.get("wake_at")
    if isinstance(wake_at, bool) or not isinstance(wake_at, (int, float)):
        raise ValueError("Invalid wake-up time")
    await run_sync(control._require_owned, session_id)

    def authorize_once() -> None:
        if body.get("as_admin") is not True:
            raise PermissionError("Owner access required")

    logger.info("Worker %s cancelled the wake-up of %s", from_device, session_id)
    try:
        return await cancel_wake_here(session_id, float(wake_at), authorize_once=authorize_once)
    except PermissionError as exc:
        return {"error": "forbidden", "detail": str(exc)}
