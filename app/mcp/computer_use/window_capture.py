"""Covered Windows views: render the granted window, never pixels of its neighbours."""
from __future__ import annotations

import struct
import threading
from concurrent.futures import Future

from app.mcp.computer_use import windows
from app.mcp.computer_use.errors import ActionError


# PrintWindow calls another process synchronously. A hung renderer must not hold
# the desktop lock indefinitely, or create an unbounded number of stuck workers.
_slots = threading.BoundedSemaphore(2)


def capture(win, region, validate):
    if not _slots.acquire(False):
        raise ActionError("ACTION_FAILED", "Window capture is still blocked.")
    future = Future()

    def run():
        try:
            future.set_result(_render(win, region, validate))
        except Exception as exc:
            future.set_exception(exc)
        finally:
            _slots.release()

    threading.Thread(target=run, daemon=True, name="cu-print").start()
    try:
        return future.result(1.5)
    except TimeoutError:
        raise ActionError("ACTION_FAILED", "Window capture timed out. Observe again.") from None


def _render(win, region, validate):
    from PIL import Image
    from app.mcp.computer_use.scaling import _ensure_dpi_awareness

    _ensure_dpi_awareness()
    c, w, u = windows._api()[:3]
    rect = windows._window_rect(win.id)
    affinity = w.DWORD()
    if (not rect or u.IsIconic(win.id) or
            (u.GetWindowDisplayAffinity(win.id, c.byref(affinity)) and affinity.value)):
        raise ActionError("ACTION_FAILED", "Minimized or protected window. Cannot capture.")
    x, y, right, bottom = rect
    width, height = right - x, bottom - y
    if min(width, height) <= 0 or width * height > 40_000_000:
        raise ActionError("ACTION_FAILED", "Window size outside capture limits.")
    g = c.WinDLL("gdi32")
    handle = w.HANDLE
    for name, args, result in (
        ("CreateCompatibleDC", [handle], handle),
        ("CreateDIBSection", [handle, c.c_void_p, w.UINT, c.POINTER(c.c_void_p), handle, w.DWORD], handle),
        ("SelectObject", [handle, handle], handle), ("DeleteDC", [handle], w.BOOL),
        ("DeleteObject", [handle], w.BOOL),
    ):
        fn = getattr(g, name)
        fn.argtypes, fn.restype = args, result
    bits = c.c_void_p()
    header = struct.pack("<IiiHH6I", 40, width, -height, 1, 32, 0, 0, 0, 0, 0, 0)
    dc = g.CreateCompatibleDC(None)
    bitmap = g.CreateDIBSection(dc, header, 0, c.byref(bits), None, 0)
    try:
        if not dc or not bitmap or not bits.value or not g.SelectObject(dc, bitmap):
            raise ActionError("ACTION_FAILED", "Cannot allocate a window frame.")
        c.memset(bits, 0, width * height * 4)
        validate(win)
        if not u.PrintWindow(win.id, dc, 2):  # PW_RENDERFULLCONTENT
            raise ActionError("ACTION_FAILED", "Protected or unavailable window.")
        g.GdiFlush()
        validate(win)
        data = c.string_at(bits, width * height * 4)
    finally:
        g.DeleteDC(dc)
        g.DeleteObject(bitmap)
    frame = Image.frombytes("RGB", (width, height), data, "raw", "BGRX")
    left, top = region["left"] - x, region["top"] - y
    crop = frame.crop((left, top, left + region["width"], top + region["height"]))
    if not crop.getbbox():
        raise ActionError("ACTION_FAILED", "Black or protected window capture. No image returned.")
    return crop


def possibly_stale(win):
    # A covered Chromium surface stops drawing. Even one visible pixel might
    # belong to non-client chrome; err on the side of reporting uncertainty.
    from app.mcp.computer_use.background import chromium

    if not chromium(windows.class_name(win.id)):
        return False
    x, y, width, height = win.bounds
    def probes(size):
        return (size // 2, size // 4, 3 * size // 4, 0, size - 1)

    return not any(windows.window_at((x + i, y + j)) == win.id
                   for i in probes(width) for j in probes(height))
