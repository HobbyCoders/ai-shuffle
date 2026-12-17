"""On-screen indicator for which physical display the agent is controlling.

AI Shuffle is usually minimized while the agent drives the desktop, so the
"controlling your screen" indicator must live on the actual screen, not in the
web app. This draws a thin, always-on-top, **click-through** frame around the
active display (or the granted app window the agent works in, see
``frame_for``) plus a small badge, shown only while the agent is acting and
hidden when control stops or is paused. Computer calls instead keep a compact
status and a short-lived reply on the primary monitor, even between turns.

Implementation notes:
- Pure stdlib (tkinter); no new dependencies.
- Windows click-through/no-activate so it never blocks or steals input.
- A fully transparent center (Windows ``-transparentcolor``) means only the
  border + badge are painted, so almost nothing on screen is obscured.
- Runs its own Tk mainloop on a daemon thread and draws current session state.
  No-op if tkinter or native transparent windows are unavailable.
"""

from __future__ import annotations

import logging
import math
import sys
import threading
import time

logger = logging.getLogger(__name__)

_manager = None
_lock = threading.Lock()

# Magic colour treated as fully transparent + click-through on Windows.
_TRANSPARENT_KEY = "#010102"
_ACCENT = "#7c5cff"
_BADGE_BG = "#141417"
_TEXT = "#f4f4f5"
_BORDER_W = 4
_BADGE_H = 30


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
        self._canvas = None
        self._visible = False
        self._frame = 0
        self.ready = False
        self.error = None
        self._geometry = None
        self._hwnd = None
        self._call = None
        self._call_failed = False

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
        root.attributes("-topmost", True)
        root.attributes("-transparentcolor", _TRANSPARENT_KEY)
        self._canvas = tk.Canvas(root, highlightthickness=0, bd=0, bg=_TRANSPARENT_KEY)
        self._canvas.pack(fill="both", expand=True)
        root.update_idletasks()
        self._hwnd = _protect(root)
        self.ready = True
        self._tick()
        root.mainloop()

    def _tick(self) -> None:
        try:
            self._update()
        except Exception:
            logger.debug("overlay tick failed", exc_info=True)
            self.ready = False
            self._root.withdraw()
            self._visible = False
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
        from app.mcp.computer_use import activity

        snap = activity.snapshot()
        show = bool(snap["active"]) and snap["geometry"] is not None
        # Poll even between turns; never suppress a different chat's safety frame.
        in_call = self._update_call(snap["session_id"] if show else None)
        if not show or in_call:
            if self._visible:
                self._root.withdraw()
                self._visible = False
            return

        geometry, name = frame_for(snap)
        if not self._visible:
            self._root.deiconify()
            self._hwnd = _protect(self._root)
            self._visible = True
            self._geometry = None
        if geometry != self._geometry:
            _position(self._hwnd, *geometry)
            self._geometry = geometry
        self._draw(geometry, name, snap)

    def _draw(self, geometry: tuple, name: str, snap: dict) -> None:
        left, top, w, h = geometry
        self._frame = (self._frame + 1) % 1000
        # Pulse the accent between dim and bright.
        t = (math.sin(self._frame / (1000 / self.POLL_MS / 1.2)) + 1) / 2
        glow = _blend(_ACCENT, _BADGE_BG, 0.25 + 0.55 * t)

        c = self._canvas
        c.configure(width=w, height=h, bg=_TRANSPARENT_KEY)
        c.delete("all")
        # Transparent interior, painted accent border.
        c.create_rectangle(
            _BORDER_W // 2, _BORDER_W // 2, w - _BORDER_W // 2, h - _BORDER_W // 2,
            outline=glow, width=_BORDER_W, fill=_TRANSPARENT_KEY,
        )
        # Top-center badge.
        action = snap.get("action", "")
        labels = {"screenshot": "Looking at screen", "zoom": "Reading detail",
                  "type": "Typing", "key": "Pressing keys", "hold_key": "Holding keys",
                  "mouse_move": "Moving", "left_click_drag": "Dragging", "scroll": "Scrolling",
                  "switch_display": "Screen selected", "wait": "Waiting",
                  "list_windows": "Listing windows", "focus_window": "Switching windows",
                  "window_control": "Arranging a window", "open_application": "Opening an app",
                  "ui_tree": "Reading controls", "set_value": "Filling a field"}
        detail = labels.get(action, "Clicking" if "click" in action else "Using computer")
        if not snap.get("busy") and time.monotonic() - snap["at"] > 2:
            detail = "Thinking · control active"
        from app.mcp.computer_use.safety import escape_available
        stop_hint = "Esc to stop" if escape_available() else "Stop in AI Shuffle"
        label = f"  ●  AI Shuffle · {name} · {detail} · {stop_hint}  "
        font = ("Segoe UI", 11, "bold")
        # A small window frame can be narrower than the badge: keep it inside.
        approx_w = min(w, max(280, int(len(label) * 7.2)))
        bx0 = (w - approx_w) // 2
        bx1 = bx0 + approx_w
        c.create_rectangle(bx0, 0, bx1, _BADGE_H, fill=_BADGE_BG, outline=glow, width=2)
        c.create_text((bx0 + bx1) // 2, _BADGE_H // 2, text=label, fill=_TEXT, font=font)

        cursor = snap.get("cursor")
        if cursor:
            x, y = cursor[0] - left, cursor[1] - top
            if 0 <= x < w and 0 <= y < h:
                age = time.monotonic() - snap["at"]
                if ("click" in action or action == "left_mouse_down") and age < 0.8:
                    radius = 12 + age * 30
                    c.create_oval(x-radius, y-radius, x+radius, y+radius, outline=_ACCENT, width=3)
                c.create_polygon(x, y, x+5, y+27, x+11, y+19, x+21, y+18,
                                 fill=_ACCENT, outline="white", width=2)
                tx, ty = min(w - 80, x + 27), min(h - 25, y + 30)
                c.create_rectangle(tx-4, ty-11, tx+62, ty+11, fill=_BADGE_BG, outline=_ACCENT)
                c.create_text(tx+29, ty, text="Agent", fill=_TEXT, font=("Segoe UI", 10, "bold"))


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

    def __init__(self, root) -> None:
        import tkinter as tk

        window = self.window = tk.Toplevel(root, bg=_TRANSPARENT_KEY)
        try:
            window.withdraw()
            window.overrideredirect(True)
            window.attributes("-topmost", True)
            window.attributes("-transparentcolor", _TRANSPARENT_KEY)
            self.canvas = tk.Canvas(
                window, highlightthickness=0, bd=0, bg=_TRANSPARENT_KEY
            )
            self.canvas.pack(fill="both", expand=True)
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

    def update(self, call: dict, *, reserve_badge: bool) -> None:
        from app.mcp.computer_use.safety import escape_available

        now = time.monotonic()
        if now >= self._check_display:
            self._area = _primary_work_area()
            self._check_display = now + 1
        left, top, width, height, dpi = self._area
        offset = _BADGE_H if reserve_badge else 0
        scale = min(dpi, width / 340, (height - offset) / 168)
        w, h = min(round(460 * scale), width - round(16 * scale)), round(150 * scale)
        geometry = left + (width - w) // 2, top + offset + round(10 * scale), w, h
        if geometry != self._geometry:
            self.canvas.configure(width=w, height=h)
            _position(self.hwnd, *geometry)
            self._geometry = geometry

        # Keep only the streaming tail. Idle ticks and status changes must not
        # bring an expired caption back or keep repainting the same screen.
        response = call["response"]
        tail = response[-320:]
        key = call["session_id"], len(response), tail
        if key != self._last_reply:
            self._last_reply = key
            self._expires = now + 8
        status = call["status"] + (" · PC audio" if call["pc_audio"] else "")
        stop = "Esc to stop" if escape_available() else "Stop in AI Shuffle"
        frame = w, h, scale, status, stop, tail if now < self._expires else ""
        if frame != self._painted:
            _paint_call(self.canvas, *frame)
            self._painted = frame


def _rounded(canvas, x, y, w, h, radius, fill) -> None:
    r = min(radius, h / 2, w / 2)
    right, bottom = x + w, y + h
    canvas.create_polygon(
        (x + r, y), (right - r, y), (right, y), (right, y + r),
        (right, bottom - r), (right, bottom), (right - r, bottom), (x + r, bottom),
        (x, bottom), (x, bottom - r), (x, y + r), (x, y),
        smooth=True,
        fill=fill,
        outline="#b6cbea",
    )


def _paint_call(
    canvas, w: int, h: int, scale: float, status: str, stop: str, reply: str
) -> None:
    """Use Tk's actual pixel bounds, including fallback fonts for non-Latin text."""

    def px(n: int) -> int:
        return round(n * scale)

    canvas.delete("all")
    mid = w // 2
    cy = px(19)
    font = ("Segoe UI", -px(14), "bold")
    hint = canvas.create_text(0, cy, text=stop, font=font, fill="#902534")
    label = canvas.create_text(0, cy, font=font, fill="#102c57")

    def width(item) -> int:
        x0, _, x1, _ = canvas.bbox(item)
        return x1 - x0

    hint_width = width(hint)
    text = " ".join(status.split())[:48] or "Control active"
    canvas.itemconfigure(label, text=text)
    while width(label) + hint_width + px(88) > w and len(text) > 1:
        text = text[:-1]
        canvas.itemconfigure(label, text=text + "…")
    pill = px(84) + width(label) + hint_width
    x = mid - pill // 2
    _rounded(canvas, x, 2, pill, 2 * cy - 4, cy, "#edf5ff")
    canvas.tag_raise(label)
    canvas.tag_raise(hint)
    cx = x + cy
    for r, color in ((14, "#c7deff"), (11, "#006aff"), (7, "#248bff")):
        canvas.create_oval(
            cx - px(r), cy - px(r), cx + px(r), cy + px(r), fill=color, outline=""
        )
    canvas.coords(label, x + px(41) + width(label) // 2, cy)
    canvas.coords(hint, x + pill - px(14) - hint_width // 2, cy)
    divider = x + pill - hint_width - px(28)
    canvas.create_line(divider, px(10), divider, px(28), fill="#afc4e4")
    _rounded(canvas, divider + px(10), cy - px(4), px(8), px(8), px(2), "#dc3545")

    text = " ".join(reply.split())
    if not text:
        return
    caption = canvas.create_text(
        mid,
        px(57),
        anchor="n",
        width=w - px(36),
        font=("Segoe UI", -px(16)),
        fill="#112344",
    )
    # Follow the latest words rather than clipping the end of a long reply.
    start = 0
    while True:
        canvas.itemconfigure(caption, text=("…" if start else "") + text[start:])
        x0, y0, x1, y1 = canvas.bbox(caption)
        if y1 + px(11) < h or start >= len(text):
            break
        # Prefer a word boundary; still advance through unbroken strings.
        space = text.find(" ", start + 8, start + 24)
        start = space + 1 if space >= 0 else start + 12
    _rounded(
        canvas,
        x0 - px(14),
        y0 - px(10),
        x1 - x0 + px(28),
        y1 - y0 + px(20),
        px(15),
        "#ffffff",
    )
    canvas.tag_raise(caption)


def _blend(hex_a: str, hex_b: str, t: float) -> str:
    """Linear blend of two #rrggbb colours; t=0 -> a, t=1 -> b."""
    t = max(0.0, min(1.0, t))
    a = tuple(int(hex_a[i:i + 2], 16) for i in (1, 3, 5))
    b = tuple(int(hex_b[i:i + 2], 16) for i in (1, 3, 5))
    out = tuple(round(a[i] + (b[i] - a[i]) * (1 - t)) for i in range(3))
    return "#%02x%02x%02x" % out
