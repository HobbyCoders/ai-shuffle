"""Protected, nonactivating Windows indicators for computer use.

A single Tk thread owns the chat pill, z-ordered pointer and call layers.
"""

from __future__ import annotations

import logging
import sys
import threading
import time

logger = logging.getLogger(__name__)

_manager = None
_lock = threading.Lock()
# Sticky failure: once a frame could be visible in captures, never use its
# animation as evidence that an application responded to an input.
capture_unreliable = False

_TRANSPARENT_KEY = "#010102"
_BADGE_H = 50


def status() -> dict:
    return {"available": bool(_manager and getattr(_manager, "ready", False)),
            "error": getattr(_manager, "error", None) if _manager else None}


def frame_for(snap: dict) -> "tuple[tuple[int, int, int, int] | None, str]":
    """What the overlay frames for an activity snapshot, and its badge name.

    Returns ``((left, top, width, height), label)`` in physical pixels: the
    session's granted app window clipped to its display (labelled with the app
    name) when the snapshot carries one, otherwise the whole display
    ("Display N"). The geometry is None when there is nothing to frame.
    """
    geo = snap.get("geometry")
    if not geo:
        return None, ""
    display = (int(geo["left"]), int(geo["top"]), int(geo["width"]), int(geo["height"]))
    window = snap.get("window")
    if window:
        try:
            x, y = int(window["left"]), int(window["top"])
            x1, y1 = x + int(window["width"]), y + int(window["height"])
        except (KeyError, TypeError, ValueError):
            x1 = y1 = None
        if x1 is not None:
            x0, y0 = max(x, display[0]), max(y, display[1])
            x1, y1 = min(x1, display[0] + display[2]), min(y1, display[1] + display[3])
            if x1 > x0 and y1 > y0:
                name = str(window.get("app") or window.get("title") or "").strip()
                return (x0, y0, x1 - x0, y1 - y0), name or f"Display {snap.get('display')}"
    return display, f"Display {snap.get('display')}"


def ensure_started() -> None:
    """Start the overlay thread once (idempotent). Safe to call repeatedly."""
    global _manager
    with _lock:
        if _manager is not None:
            return
        try:
            import tkinter  # noqa: F401  — probe availability before spawning
            _manager = _OverlayManager()
            _manager.start()
            logger.info("computer-use on-screen overlay started")
        except Exception:
            logger.debug("computer-use overlay unavailable; continuing without it", exc_info=True)
            _manager = _Noop()


class _Noop:
    def start(self) -> None:  # pragma: no cover - trivial
        pass


class _OverlayManager:
    POLL_MS = 33

    def __init__(self) -> None:
        self._thread = threading.Thread(target=self._run, name="cu-overlay", daemon=True)
        self._root = None
        self._pill = self._pointer = None
        self.ready = False
        self.error = None
        self._call = None
        self._call_failed = False
        self._in_call = self._showing = False

    def start(self) -> None:
        self._thread.start()

    # ----- tk thread ---------------------------------------------------------

    def _run(self) -> None:
        try:
            self._mainloop()
        except Exception as e:
            self.error = str(e)
            logger.exception("Computer-use overlay failed")
        finally:
            self.ready = False

    def _mainloop(self) -> None:
        import tkinter as tk
        from app.mcp.computer_use import theme
        from app.mcp.computer_use.scaling import _ensure_dpi_awareness

        _ensure_dpi_awareness()
        # Never cover a desktop with an opaque, input-blocking fallback window.
        if sys.platform != "win32":
            self.error = "Native agent overlay currently requires Windows"
            return

        root = tk.Tk()
        self._root = root
        root.withdraw()
        root.overrideredirect(True)
        root.update_idletasks()
        theme.colors()  # start reading the saved theme before the first pill
        self.ready = True
        self._tick()
        root.mainloop()

    def _tick(self) -> None:
        try:
            self._update()
        except Exception:
            logger.debug("overlay tick failed", exc_info=True)
            self.ready = False
            self._hide_chat()
        else:
            self.ready = True
        finally:
            if self._root is not None:
                self._root.after(self.POLL_MS, self._tick)

    def _update_call(self, active_session: str | None) -> bool:
        """Return whether the protected pill replaces this activity's frame."""
        from app.core import talk_control

        try:
            call = talk_control.overlay_state()
            self._in_call = bool(call)
            if call and not self._call_failed:
                if not self._call:
                    self._call = _CallOverlay(self._root)
                same = active_session == call["session_id"]
                self._call.update(call, reserve_badge=bool(active_session and not same))
                return same
            if not call:
                self._call_failed = False
        except Exception:
            # Never log a Tcl error containing a reply. Keep the ordinary
            # safety indicator if Windows can't protect the call window.
            if not self._call_failed:
                logger.warning("Computer call overlay unavailable")
            self._call_failed = True
        if self._call:
            self._call.window.destroy()
            self._call = None
        return False

    def _update(self) -> None:
        from app.mcp.computer_use import activity, theme

        snap = activity.snapshot()
        show = bool(snap["active"]) and snap["geometry"] is not None
        # Poll even between turns; never suppress a different chat's safety frame.
        in_call = self._update_call(snap["session_id"] if show else None)
        # Read the theme again for each task or call: the worker's owner, and so
        # whose theme applies, can change without anyone saving a theme.
        showing = show or self._in_call
        if showing and not self._showing:
            theme.changed()
        self._showing = showing
        if not show or in_call:
            self._hide_chat()
            return
        _, name = frame_for(snap)
        self._draw(name, snap)

    def _hide_chat(self):
        for layer in (self._pill, self._pointer):
            if layer:
                layer.window.destroy()
        self._pill = self._pointer = None

    def _draw(self, name, snap):
        from app.mcp.computer_use import call_paint, safety, theme, windows

        if not self._pill:
            self._pill = _CallOverlay(self._root)
        left, top, width, _, dpi = _primary_work_area()
        scale = min(dpi, width / 480, 1 if self._call else dpi)
        label = chat_label(snap.get("mode"), snap.get("app") or name)
        stop = "Esc to stop" if safety.escape_armed(snap) else "Stop in AI Shuffle"
        frame = round(480 * scale), round(46 * scale), scale, label, stop, ""
        colors = theme.colors()
        key = left, top, width, frame, colors
        if key != self._pill._painted:
            _position(self._pill.hwnd, left + (width-frame[0])//2, top + round(6*scale), *frame[:2])
            _paint_call(self._pill.hwnd, *frame, colors=colors)
            self._pill._painted = key

        target = snap.get("window") or {}
        hwnd = target.get("id")
        cursor = snap.get("cursor")
        u = windows._api()[2]
        rect = windows._frame_rect(hwnd) if hwnd else None
        if (not rect or not cursor or not u.IsWindowVisible(hwnd) or u.IsIconic(hwnd)
                or windows._cloaked(hwnd) or not (rect[0] <= cursor[0] < rect[2]
                                                  and rect[1] <= cursor[1] < rect[3])):
            if self._pointer:
                self._pointer.window.destroy()
                self._pointer = None
            return
        if not self._pointer:
            self._pointer = _CallOverlay(self._root, topmost=False)
        layer = self._pointer
        x, y = cursor
        dpi = call_paint.dpi_scale(hwnd)
        above = u.GetWindow(hwnd, 3)  # GW_HWNDPREV. Re-pair after z-order changes.
        if layer._painted != (x, y, dpi) or above != layer.hwnd:
            if above == layer.hwnd:
                above = u.GetWindow(layer.hwnd, 3)
            art = agent_pointer(dpi)
            if not u.SetWindowPos(layer.hwnd, above or 0, x-round(2*dpi), y-round(2*dpi),
                                  *art.size, 0x10 | 0x40):
                raise RuntimeError("Cannot place agent pointer")
            call_paint.present(layer.hwnd, art)
            layer._painted = (x, y, dpi)


def chat_label(mode, app):
    if mode == "paused":
        return "Paused. You have control"
    if mode == "waiting":
        return "Waiting to use the mouse"
    if mode in ("borrowing", "foreground"):
        return "Using the mouse"
    return f"Working in {app}"


def agent_pointer(scale):
    from PIL import Image, ImageDraw, ImageFont

    def px(n):
        return round(n * scale * 3)

    image = Image.new("RGBA", (px(71), px(41)))
    draw = ImageDraw.Draw(image)
    points = [(px(x), px(y)) for x, y in ((2, 2), (2, 19), (7, 15), (10, 22),
                                          (13, 21), (10, 14), (17, 14), (2, 2))]
    draw.polygon(points, fill="#4f8cff")
    draw.line(points, fill="white", width=px(1.5), joint="curve")
    draw.rounded_rectangle((px(17), px(18), px(69), px(39)), px(9), fill="#215fe2")
    draw.text((px(43), px(28)), "Agent", font=ImageFont.truetype("seguisb.ttf", px(12)),
              anchor="mm", fill="white")
    return image.resize((round(71*scale), round(41*scale)), Image.Resampling.LANCZOS)


def _position(hwnd: int, left: int, top: int, width: int, height: int) -> None:
    # Tk negative offsets mean "from the right/bottom edge", not virtual
    # desktop coordinates. Win32 accepts actual signed physical positions.
    import ctypes
    from ctypes import wintypes

    position = ctypes.windll.user32.SetWindowPos
    position.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    position.restype = wintypes.BOOL
    if not position(hwnd, -1, left, top, width, height, 0x0010 | 0x0040):
        raise RuntimeError("Could not position the computer-use overlay")


def _protect(window, *, require_exclusion: bool = False) -> int:
    """Protect the top-level wrapper (not the Tk child) before drawing."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32")
    user32.GetParent.argtypes = [wintypes.HWND]
    user32.GetParent.restype = wintypes.HWND
    hwnd = user32.GetParent(window.winfo_id()) or window.winfo_id()
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
    flags = (
        0x80000 | 0x20 | 0x80 | 0x08000000
    )  # LAYERED, TRANSPARENT, TOOLWINDOW, NOACTIVATE
    style = user32.GetWindowLongW(hwnd, -20)
    user32.SetWindowLongW(hwnd, -20, style | flags)
    if user32.GetWindowLongW(hwnd, -20) & flags != flags:
        raise RuntimeError("Could not make the computer-use overlay click-through")

    # Earlier builds interpret WDA_EXCLUDEFROMCAPTURE as a black capture.
    if sys.getwindowsversion().build >= 19041:
        user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        if user32.SetWindowDisplayAffinity(hwnd, 0x11):
            return hwnd
        logger.warning("Computer-use overlay could not be excluded from screenshots")
    global capture_unreliable
    capture_unreliable = True
    if require_exclusion:
        raise RuntimeError("Could not exclude the call from capture")
    return hwnd


def _primary_work_area() -> tuple[int, int, int, int, float]:
    """SPI_GETWORKAREA excludes taskbars and always targets the primary display."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32")
    area = wintypes.RECT()
    if not user32.SystemParametersInfoW(0x30, 0, ctypes.byref(area), 0):
        raise RuntimeError("Primary work area unavailable")
    user32.MonitorFromWindow.restype = wintypes.HANDLE
    primary = user32.MonitorFromWindow(None, 1)  # MONITOR_DEFAULTTOPRIMARY
    x, y = wintypes.UINT(), wintypes.UINT()
    get_dpi = ctypes.WinDLL("shcore").GetDpiForMonitor
    if get_dpi(wintypes.HANDLE(primary), 0, ctypes.byref(x), ctypes.byref(y)):
        raise RuntimeError("Primary display DPI unavailable")
    return (
        area.left,
        area.top,
        area.right - area.left,
        area.bottom - area.top,
        x.value / 96,
    )


class _CallOverlay:
    """One click-through window per call, owned by the existing Tk thread."""

    def __init__(self, root, *, topmost=True) -> None:
        import tkinter as tk

        window = self.window = tk.Toplevel(root, bg=_TRANSPARENT_KEY)
        try:
            window.withdraw()
            window.overrideredirect(True)
            window.attributes("-topmost", topmost)
            # A colour key forces binary edges and disables UpdateLayeredWindow.
            # Let the protected layered window stay invisible until its first frame.
            window.update_idletasks()
            _protect(window, require_exclusion=True)
            window.deiconify()
            self.hwnd = _protect(window, require_exclusion=True)
        except Exception:
            window.destroy()
            raise
        self._check_display = 0.0
        self._last_reply = None
        self._expires = 0.0
        self._painted = None
        self._geometry = None
        self._mark = None
        self._ink = None

    def _clear_ink(self):
        if self._ink:
            self._ink.destroy()
            self._ink = None

    def _update_mark(self, mark, now):
        from . import call_guidance, theme

        # A moved window invalidates the mark permanently, even if it moves back.
        changed = mark is not self._mark
        self._mark = mark
        if not mark or now >= mark.expires:
            self._clear_ink()
            return
        if not changed and not self._ink:
            return
        try:
            from . import call_paint

            pointer = isinstance(mark, call_guidance.Pointer)
            if not pointer and not mark.visible():
                self._clear_ink()
                return
            # Reuse one protected layer across drag samples and click pulses.
            fresh = not self._ink
            if fresh:
                import tkinter as tk

                ink = self._ink = tk.Toplevel(self.window, bg=_TRANSPARENT_KEY)
                ink.withdraw()
                ink.overrideredirect(True)
                ink.attributes("-topmost", True)
                ink.update_idletasks()
                _protect(ink, require_exclusion=True)
                ink.deiconify()
                self._ink_hwnd = _protect(ink, require_exclusion=True)
            hwnd = self._ink_hwnd
            if pointer:
                if fresh:
                    _position(hwnd, *mark.position(now), 1, 1)
                left, top, image = call_guidance.render_pointer(mark, call_paint.dpi_scale(hwnd), now)
            else:
                count, colors = mark.characters(now), theme.colors()
                if not changed and (count, colors) == self._inked:
                    return
                if changed:
                    _position(hwnd, *mark.points[0], 1, 1)
                self._inked = count, colors
                left, top, image = call_guidance.render(mark, call_paint.dpi_scale(hwnd), count, colors=colors)
            _position(hwnd, left, top, *image.size)
            call_paint.present(hwnd, image)
        except Exception:
            self._clear_ink()
            logger.warning("Could not draw the desktop mark")

    def update(self, call: dict, *, reserve_badge: bool) -> None:
        from app.mcp.computer_use import theme
        from app.mcp.computer_use.safety import escape_available

        now = time.monotonic()
        self._update_mark(call.get("mark") or call.get("pointer"), now)
        if now >= self._check_display:
            self._area = _primary_work_area()
            self._check_display = now + 1
        left, top, width, height, dpi = self._area
        offset = _BADGE_H if reserve_badge else 0
        scale = min(dpi, width / 340, (height - offset) / 168)
        w, h = min(round(460 * scale), width - round(16 * scale)), round(150 * scale)
        geometry = left + (width - w) // 2, top + offset + round(10 * scale), w, h
        if geometry != self._geometry:
            _position(self.hwnd, *geometry)
            self._geometry = geometry

        # Keep only the streaming tail. Idle ticks and status changes must not
        # bring an expired caption back or keep repainting the same screen.
        response = call["response"]
        tail = response[-320:]
        key = call["session_id"], call.get("response_at"), len(response), tail
        if key != self._last_reply:
            self._last_reply = key
            self._expires = now + 8
        status = call["status"] + (" · PC audio" if call["pc_audio"] else "")
        stop = "Esc to stop" if escape_available() else "Stop in AI Shuffle"
        frame = w, h, scale, status, stop, tail if call.get("sticky") or now < self._expires else ""
        colors = theme.colors()
        if (frame, colors) != self._painted:
            _paint_call(self.hwnd, *frame, colors=colors)
            self._painted = frame, colors


def _paint_call(hwnd, *frame, colors) -> None:
    from app.mcp.computer_use.call_paint import paint

    paint(hwnd, *frame, colors=colors)