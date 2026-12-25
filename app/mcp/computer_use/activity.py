"""Session activity retained until control is released, with physical geometry.

The agent marker retains its last input position when the human moves the mouse.
"""

from __future__ import annotations

import threading
import time
from uuid import uuid4

_LOCK = threading.RLock()
_sessions: dict[str, dict] = {}
_last_stop: str | None = None
_last_owner: str | None = None


def record(display: int | None, *, session_id: str | None = None,
           action: str = "screenshot", geometry: dict | None = None,
           cursor: tuple[int, int] | None = None, window: dict | None = None,
           mode=None, route=None, waiting_reason=None, app=None) -> None:
    """Record the session's latest action for the overlay and the status API.

    ``window`` is the granted app window the action works in, as
    ``{"id", "title", "app", "display", "left", "top", "width", "height"}``
    (physical pixels), or None for a display-wide action. The overlay frames
    it instead of the whole display.
    """
    global _last_stop
    key = session_id or "_global"
    with _LOCK:
        previous = _sessions.get(key, {})
        same_display = previous.get("display") == display
        same_target = all((previous.get("window") or {}).get(k) == (window or {}).get(k)
                          for k in ("id", "pid"))
        # A frame belongs to a specific target. Never expose it through the
        # overlay snapshot or carry it over to a different window.
        # One-borrow approval spans the gap between waits on this target only.
        if not previous or not same_display or not same_target:
            previous.pop("_frame", None)
            previous.pop("_borrow", None)
            previous["control_id"] = uuid4().hex
        _sessions[key] = {
            **previous,
            "session_id": key, "display": display, "action": action,
            "busy": True,
            "mode": mode, "route": route, "waiting_reason": waiting_reason,
            "app": app or (window or {}).get("app"),
            "geometry": geometry or (previous.get("geometry") if same_display else None),
            "cursor": list(cursor) if cursor is not None else (
                previous.get("cursor") if same_display and same_target else None),
            "window": dict(window) if window else None,
            "at": time.monotonic(),
        }
        _last_stop = None


def idle(session_id: str | None) -> None:
    with _LOCK:
        state = _sessions.get(session_id or "_global")
        if state:
            state["busy"] = False
            # Cancellation can invalidate the final guarded status update.
            if state["mode"] in ("waiting", "borrowing"):
                state.update(mode="working", waiting_reason=None)


def finish(session_id: str | None = None, *, reason: str | None = None) -> None:
    global _last_stop, _last_owner
    with _LOCK:
        removed = _sessions.pop(session_id or "_global", None)
        if removed:
            _last_stop, _last_owner = reason, session_id
    from app.mcp.computer_use import safety
    safety.stop_idle_watch(session_id)


def release(session_id: str | None) -> None:
    """The agent can relinquish its claim, never the user's pause."""
    with _LOCK:
        state = _sessions.get(session_id or "_global")
        if state and state.get("_paused"):
            state["_released"] = True
            return
    finish(session_id)


def uses_real_input(state: dict) -> bool:
    # Only background Windows sessions lend the desktop intermittently.
    # Live and promoted tasks can own it before their first action (mode None).
    return state.get("mode") in (None, "foreground", "borrowing")


def active_sessions(*, escape_only: bool = False) -> list[str]:
    with _LOCK:
        return [sid for sid, state in _sessions.items() if not escape_only or uses_real_input(state)]


def paused(session_id):
    with _LOCK:
        return bool(_sessions.get(session_id or "_global", {}).get("_paused"))


def needs_view(session_id):
    with _LOCK:
        return bool(_sessions.get(session_id or "_global", {}).get("_needs_view"))


def handover(session_id, control_id, pause):
    """Called under the abort fence. Rotate the id so a late resume cannot
    hand back a second pause, even in the same turn."""
    with _LOCK:
        state = _sessions.get(session_id)
        if not state or state.get("action") == "live":
            return False
        if pause and state.get("_paused"):
            return True
        if not pause and (not state.get("_paused") or state["control_id"] != control_id):
            return False
        if pause or not state.get("_released"):
            # A background borrow ends at takeover. Only continuous foreground
            # control (including non-Windows) re-arms Esc on hand back.
            if pause:
                state["_resume_mode"] = "foreground" if state.get("mode") == "foreground" else "working"
            state.update(_paused=pause, _needs_view=True, control_id=uuid4().hex,
                         waiting_reason=None, cursor=None, mode="paused" if pause else state.pop("_resume_mode"))
            state.pop("_frame", None)
            state.pop("_borrow", None)
            return True
    # The agent already released control. Finish without announcing work or
    # holding the activity lock while the idle watcher shuts down.
    finish(session_id)
    return True


def allow_borrow(session_id, control_id, stamp):
    with _LOCK:
        state = _sessions.get(session_id)
        if not state or state["control_id"] != control_id or state.get("_paused"):
            return False
        state["_borrow"] = (stamp, time.monotonic() + 3)
        state["control_id"] = uuid4().hex
        return True


def consume_borrow(session_id, stamp):
    with _LOCK:
        grant = _sessions.get(session_id, {}).pop("_borrow", None)
        return bool(grant and grant[0] == stamp and grant[1] >= time.monotonic())


def observed(session_id, info=None, image=None, digest=None):
    """Reuse the already encoded response. Keep one granted window, never
    a whole display, clipboard, UI tree, window title or action parameters."""
    with _LOCK:
        state = _sessions.get(session_id)
        if not state or state.get("_paused"):
            return
        state.pop("_needs_view", None)
        if info is None:  # A UI tree is a fresh observation, not a new image.
            return
        old = state.pop("_frame", None)
        if not info.get("window_id") or info["window_id"] != (state["window"] or {}).get("id"):
            return
        same = old and old["digest"] == digest
        state["_frame"] = dict(id=old["id"] if same else uuid4().hex, digest=digest,
                               image=image, region=info["region"], at=time.monotonic(),
                               stale=bool(info.get("possibly_stale") or info.get("occluded_by")))


def completed(session_id, action, duration_ms, route):
    with _LOCK:
        state = _sessions.get(session_id)
        if state and not state.get("_paused"):
            entry = dict(action=action, duration_ms=duration_ms, route=route)
            state["_recent"] = [*state.get("_recent", [])[-4:], entry]


def inactive(stop_reason=None):
    return {"active": False, "display": None, "seconds_since": None, "busy": False,
            "session_id": None, "action": None, "geometry": None,
            "cursor": None, "window": None, "stop_reason": stop_reason}


def snapshot(session_id=None, *, panel=False, known=None) -> dict:
    with _LOCK:
        latest = (_sessions.get(session_id) if session_id else
                  max(_sessions.values(), key=lambda s: s["at"], default=None))
        if latest is None:
            return inactive(_last_stop if not session_id or session_id == _last_owner else None)
        public = {k: v for k, v in latest.items() if not k.startswith("_")}
        now = time.monotonic()
        if panel:
            public["recent"] = latest.get("_recent", [])
            if frame := latest.get("_frame"):
                public.update(frame_id=frame["id"], possibly_stale=frame["stale"],
                              frame_age=round(now - frame["at"]), region=frame["region"])
                if frame["id"] != known:
                    public["image"] = frame["image"]
        return {**public, "active": True, "stop_reason": None,
                "seconds_since": round(now - latest["at"], 1)}
