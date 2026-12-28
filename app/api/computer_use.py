"""Computer-use control endpoints.

Backs the global computer-use toggle (Settings > Security > Computer use) and the live
status the UI's indicators consume. The toggle is a system setting consulted
by ``query_options`` when wiring the computer-use tools; the per-session halt
switch is driven by chat Stop, physical Escape, and the host stop endpoint.
"""

import asyncio
import logging
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, ValidationError

from app.core import preview_access, talk_control
from app.network import control

from app.api import desktop_live
from app.api.auth import require_admin, require_auth
from app.db.async_database import run_sync
from app.db.settings import get_system_setting, set_system_setting
from app.mcp.computer_use import access, activity, abort, safety, overlay
from app.mcp.computer_use.scaling import computer_use_available, last_availability

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/computer-use", tags=["Computer Use"])
router.include_router(desktop_live.router)

# System-settings key the global toggle persists under. Read on the hot
# query-options path via get_system_setting_cached, so writes here take
# effect immediately in this process (and within its short TTL elsewhere).
ENABLED_SETTING_KEY = "computer_use_enabled"
# Who else uses this worker's desktop. "shared_desktop" (the default): a person
# works at this screen too, so each session's first access request asks them.
# "dedicated_desktop": only agents use it (a VM, a spare machine), so access
# follows the session's permission mode like any other tool.
INPUT_MODE_SETTING_KEY = "computer_use_input_mode"
InputMode = Literal["shared_desktop", "dedicated_desktop"]


class EnabledStateResponse(BaseModel):
    """Current global toggle state."""
    enabled: bool


class SetEnabledRequest(BaseModel):
    """Payload for the global toggle."""
    enabled: bool


class StatusResponse(BaseModel):
    """Host capability + toggle state for the global toggle, plus a live
    'is the agent controlling the screen right now, and which one' signal for
    the in-app notification banner."""
    available: bool
    reason: str  # "ok" when available; otherwise why not (docker, no-display, wayland, ...)
    detail: Optional[str] = None  # when unavailable: what is wrong and how to fix it
    missing: list[str] = []  # packages to install, when that is the cause
    enabled: bool
    active: bool = False               # desktop control is owned by a chat
    voice_control: bool = False
    approved_task: bool = False
    taken_over: bool = False  # the owner's own mouse or keyboard paused the approved task
    display: Optional[int] = None      # which monitor it's acting on (when active)
    display_label: Optional[str] = None  # human label, e.g. "Display 1 · 3440×1440 (primary)"
    action: Optional[str] = None
    busy: bool = False
    mode: Optional[str] = None
    app: Optional[str] = None
    route: Optional[str] = None
    waiting_reason: Optional[str] = None
    control_id: str | None = None
    can_front: bool = False
    can_authorize: bool = False
    remote: bool = False
    host_session_id: str | None = None
    chat_title: str | None = None
    recent: list[dict] = []
    frame_id: str | None = None
    frame_age: int | None = None
    region: list[int] | None = None
    possibly_stale: bool = False
    image: str | None = None
    cursor: Optional[list[int]] = None
    geometry: Optional[dict] = None
    apps: list[str] = []  # apps the controlling chat was granted (when active)
    seconds_since: Optional[float] = None
    stop_reason: Optional[str] = None
    escape_available: bool = False
    overlay_available: bool = False
    input_mode: InputMode = "shared_desktop"


class InputModeState(BaseModel):
    """Whether a person shares this worker's desktop with the agents."""
    input_mode: InputMode


def get_computer_use_enabled() -> bool:
    """Read the persisted global toggle (the hot-path seam query_options uses)."""
    return get_system_setting(ENABLED_SETTING_KEY) == "true"


def get_computer_use_input_mode() -> InputMode:
    """Read the persisted desktop mode; anything unexpected reads as shared."""
    value = get_system_setting(INPUT_MODE_SETTING_KEY)
    return "dedicated_desktop" if value == "dedicated_desktop" else "shared_desktop"


def is_dedicated_desktop() -> bool:
    """True when only agents use this desktop, so no first-use prompt is needed.

    Fails closed: a read error means shared, which keeps the prompt.
    """
    try:
        return get_computer_use_input_mode() == "dedicated_desktop"
    except Exception:
        logger.warning("computer-use: desktop mode read failed; treating as shared", exc_info=True)
        return False


def _display_label(index: int) -> str:
    """Build a human label for the active display; best-effort."""
    try:
        from app.mcp.computer_use.scaling import enumerate_displays
        for d in enumerate_displays():
            if d.index == index:
                tag = " (primary)" if d.primary else ""
                return f"Display {d.index} · {d.width}×{d.height}{tag}"
    except Exception:
        pass
    return f"Display {index}"


class PanelQuery(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)
    panel: bool = False
    known: str | None = None


class PanelCommand(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)
    control_id: str | None = None
    command: Literal["pause", "resume", "stop", "borrow", "front"]


def _restricted(request, token):
    return (token.startswith(("preview:", "api_key:")) or preview_access.grant(request) is not None
            or getattr(request.state, "api_user", None) is not None)


@router.get("/status", response_model=StatusResponse)
async def get_status(request: Request, response: Response, token: str = Depends(require_auth),
                     session_id: str = Query("", max_length=128), panel: bool = False,
                     known: str | None = None):
    response.headers["Cache-Control"] = "no-store"
    if _restricted(request, token):
        # Preview and API clients poll on every chat. Don't resolve or route
        # the id: their status must not reveal whether the chat even exists.
        if panel:
            raise HTTPException(403, "Desktop access requires a signed-in viewer.")
        return await _status()
    if session_id:
        result = await _dispatch(request, PanelQuery(session_id=session_id, panel=panel, known=known))
        # require_auth validates owner cookies, local ingress and managed-owner
        # devices just like Live consent. Ordinary paired viewers may only stop
        # or pause input, not authorize it.
        result["can_authorize"] = getattr(request.state, "is_admin", False)
        return result
    return await _status(host_request=request)


async def _status(query: PanelQuery | None = None, *, host_request=None) -> StatusResponse:
    """Report capability, toggle state, and live control activity.

    ``available`` drives the toggle (greyed out + reason on unsupported hosts).
    ``active``/``display_label`` drive the "AI Shuffle is controlling <screen>"
    banner while the agent is acting.
    """
    available, reason = computer_use_available()
    found = None if available else last_availability(reason)
    enabled = await run_sync(get_computer_use_enabled)
    input_mode = await run_sync(get_computer_use_input_mode)
    if query and enabled:
        snap = activity.snapshot(query.session_id, panel=query.panel, known=query.known)
    elif host_request is not None:
        snap = activity.snapshot()
    else:
        snap = activity.inactive()
    # Determine the safety hint before redacting an unreadable chat's mode.
    escape_available = safety.escape_armed(snap)
    title = None
    if host_request is not None and snap["active"]:
        from app.api.sessions_helpers import require_transcript_session
        try:
            row = await require_transcript_session(host_request, snap["session_id"])
            title = row.get("title")
        except HTTPException:
            # The local safety switch is independent of transcript access.
            # No chat identifiers, app names, coordinates or images here.
            snap = {**activity.inactive(), "active": True}
    voice = talk_control.voice_activity(snap["session_id"]) or snap["action"] == "live"
    panel = query and not voice
    label = None
    apps = list(access.info(snap["session_id"])["apps"]) if snap["session_id"] else []
    apps = apps or talk_control.approved_apps(snap["session_id"])
    if snap["active"] and snap["display"] is not None:
        geo = snap.get("geometry")
        label = (f"Display {snap['display']} · {geo['width']}×{geo['height']}"
                 if geo else _display_label(snap["display"]))
    return StatusResponse(
        available=available,
        reason=reason,
        detail=(found.detail or None) if found else None,
        missing=list(found.missing) if found else [],
        enabled=enabled,
        active=bool(snap["active"]),
        voice_control=voice,
        approved_task=voice and talk_control.approved_task_active(snap["session_id"]),
        taken_over=voice and talk_control.taken_over(snap["session_id"]),
        chat_title=title,
        host_session_id=snap["session_id"] if host_request is not None else None,
        control_id=snap.get("control_id") if panel else None,
        can_front=bool(panel and not snap["busy"] and (snap.get("window") or {}).get("pid")
                       and access.is_granted(snap["session_id"])),
        recent=snap.get("recent", []) if panel else [],
        frame_id=snap.get("frame_id") if panel else None,
        frame_age=snap.get("frame_age") if panel else None,
        region=snap.get("region") if panel else None,
        possibly_stale=bool(panel and snap.get("possibly_stale")),
        image=snap.get("image") if panel else None,
        display=snap["display"],
        mode=snap.get("mode"), app=snap.get("app"), route=snap.get("route"),
        waiting_reason=snap.get("waiting_reason"),
        display_label=label,
        action=snap["action"], busy=snap["busy"], cursor=snap["cursor"], geometry=snap["geometry"],
        apps=apps, seconds_since=snap["seconds_since"], stop_reason=snap["stop_reason"],
        escape_available=escape_available, overlay_available=overlay.status()["available"],
        input_mode=input_mode,
    )


def _front(sid, control_id):
    from app.mcp.computer_use import windows
    from app.mcp.computer_use.errors import ActionError
    from app.mcp.computer_use.scaling import enumerate_displays

    if not safety.DESKTOP_LOCK.acquire(blocking=False):
        return False
    try:
        with abort._LOCK:
            state = activity.snapshot(sid)
            target = state.get("window") or {}
            if (state["busy"] or state.get("control_id") != control_id
                    or not target.get("pid") or not access.is_granted(sid)
                    or talk_control.current(sid) is not None or windows.input_desktop_locked()):
                return False
            win = windows.find_surface(target["id"], enumerate_displays())
            if (win.pid != target["pid"] or not windows.is_granted(win, access.info(sid)["apps"])
                    or windows.window_blocks_input(win.id)):
                return False
            return windows.foreground(win.id)
    except (ActionError, OSError, ValueError):
        return False
    finally:
        safety.DESKTOP_LOCK.release()


def _change(body: PanelCommand):
    sid, key = body.session_id, body.control_id
    if body.command == "stop":
        with abort._LOCK:
            voice = talk_control.voice_activity(sid)
            if voice or activity.snapshot(sid)["active"] or access.is_granted(sid):
                abort.request_stop(sid, reason="user")
                access.revoke(sid)
                if voice:
                    talk_control.stop("user", session_id=sid)
            return True
    if talk_control.voice_activity(sid) or activity.snapshot(sid).get("action") == "live":
        return False
    if body.command == "pause":
        return abort.handover(sid, None, pause=True)
    if not key:
        return False
    if body.command == "front":
        return _front(sid, key)
    if body.command == "resume":
        return abort.handover(sid, key, pause=False)
    with abort._LOCK:
        return talk_control.current(sid) is None and activity.allow_borrow(sid, key, safety._physical)


async def _local(body):
    if isinstance(body, PanelCommand):
        if body.command != "stop" and not await run_sync(get_computer_use_enabled):
            return {"ok": False}
        return {"ok": await asyncio.to_thread(_change, body)}
    return (await _status(body)).model_dump()


async def peer_action(body: dict, from_device: str) -> dict:
    if not control.inbound_https.get() or not await run_sync(desktop_live._active_worker, from_device):
        raise PermissionError("Desktop control requires an active worker over HTTPS.")
    model = PanelCommand if "command" in body else PanelQuery
    try:
        parsed = model.model_validate(body)
    except ValidationError:
        raise ValueError("Invalid desktop request.") from None
    await run_sync(control._require_owned, parsed.session_id)
    return await _local(parsed)


async def _dispatch(request, body):
    from app.api.sessions_helpers import require_transcript_session
    session = await require_transcript_session(request, body.session_id)
    owner = await run_sync(control.owner_of, session)
    if not owner:
        return await _local(body)
    if not await run_sync(desktop_live._active_worker, owner):
        raise HTTPException(503, "The chat's worker is unavailable.")
    try:
        async with asyncio.timeout(8):
            result = await control.call(owner, "computer-panel", body.model_dump(), secure=True, timeout=6)
            if isinstance(body, PanelQuery):
                result["remote"] = True
            return result
    except (control.ControlRefused, control.RunnerUnreachable, TimeoutError):
        # maybe-applied: never repeat a control command or fall back to this device.
        raise HTTPException(503, "Could not confirm desktop status on the chat's worker.") from None


@router.post("/control")
async def panel_action(body: PanelCommand, request: Request, token: str = Depends(require_auth)):
    if _restricted(request, token):
        raise HTTPException(403, "Desktop access requires a signed-in viewer.")
    if body.command in ("resume", "borrow") and not getattr(request.state, "is_admin", False):
        raise HTTPException(403, "Only the owner can hand back control or allow use of the mouse.")
    result = await _dispatch(request, body)
    if not result.get("ok"):
        raise HTTPException(409, "Desktop control changed or ended. Check the current status.")
    return {"ok": True}


@router.post("/stop")
async def stop_computer_use(request: Request, token: str = Depends(require_auth)) -> dict:
    """Local safety stop. Chat controls use the session-scoped command instead."""
    if _restricted(request, token):
        raise HTTPException(403, "Desktop access requires a signed-in viewer.")
    return {"stopped": abort.stop_active("user")}


@router.get("/enabled", response_model=EnabledStateResponse)
async def get_enabled(token: str = Depends(require_auth)) -> EnabledStateResponse:
    """Report the global toggle."""
    return EnabledStateResponse(enabled=await run_sync(get_computer_use_enabled))


@router.put("/enabled", response_model=EnabledStateResponse)
async def set_enabled(
    payload: SetEnabledRequest, token: str = Depends(require_admin)
) -> EnabledStateResponse:
    """Set the global computer-use toggle (admin — it grants host input access)."""
    await run_sync(
        set_system_setting, ENABLED_SETTING_KEY, "true" if payload.enabled else "false"
    )
    if not payload.enabled:
        abort.stop_active("disabled")
        await desktop_live.shutdown()
    logger.info("computer-use global toggle set to %s via API", payload.enabled)
    return EnabledStateResponse(enabled=payload.enabled)


@router.get("/input-mode", response_model=InputModeState)
async def get_input_mode(token: str = Depends(require_auth)) -> InputModeState:
    """Report whether a person shares this worker's desktop with the agents."""
    return InputModeState(input_mode=await run_sync(get_computer_use_input_mode))


@router.put("/input-mode", response_model=InputModeState)
async def set_input_mode(
    payload: InputModeState, token: str = Depends(require_admin)
) -> InputModeState:
    """Set the desktop mode (admin: dedicated skips the first-use prompt)."""
    await run_sync(set_system_setting, INPUT_MODE_SETTING_KEY, payload.input_mode)
    logger.info("computer-use desktop mode set to %s via API", payload.input_mode)
    return payload
