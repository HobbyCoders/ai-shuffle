"""Windows per-pixel alpha for the click-through call indicator. Tk owns the window."""
from __future__ import annotations

import ctypes
from contextlib import contextmanager
from ctypes import wintypes

import win32con as con
import win32gui as gui
from PIL import Image, ImageDraw

# Use our own signatures, not process-wide ctypes.windll attributes. GDI bitmap
# handles are pointer-sized. Keep the DC and all selected objects on the Tk thread.
_gdi = ctypes.WinDLL("gdi32")
_gdi.CreateBitmap.argtypes = [ctypes.c_int, ctypes.c_int, wintypes.UINT, wintypes.UINT, ctypes.c_void_p]
_gdi.CreateBitmap.restype = wintypes.HBITMAP
_gdi.GetBitmapBits.argtypes = [wintypes.HBITMAP, wintypes.LONG, ctypes.c_void_p]
_gdi.GetBitmapBits.restype = wintypes.LONG


@contextmanager
def _selected(dc, obj):
    try:
        previous = gui.SelectObject(dc, obj)
        try:
            yield
        finally:
            gui.SelectObject(dc, previous)
    finally:
        gui.DeleteObject(obj)


@contextmanager
def _bitmap(w, h, data):
    dc = gui.CreateCompatibleDC(0)
    try:
        bitmap = _gdi.CreateBitmap(w, h, 1, 32, data)
        if not bitmap:
            raise RuntimeError("Could not create the call bitmap")
        with _selected(dc, bitmap):
            yield dc, bitmap
    finally:
        gui.DeleteDC(dc)


def _font(size, weight):
    font = gui.LOGFONT()
    font.lfFaceName = "Segoe UI"
    font.lfHeight = -size
    font.lfWeight = weight
    font.lfQuality = con.ANTIALIASED_QUALITY
    return gui.CreateFontIndirect(font)


def render(w, h, scale, status, stop, reply, *, colors):
    """Render at twice the monitor's physical resolution, including font fallback."""
    output = w, h
    w, h, scale = w * 2, h * 2, scale * 2

    def px(n):
        return round(scale * n)

    # GDI text is drawn into a separate mask: drawing it on the alpha bitmap
    # directly clears opacity under the glyphs. Use the same flags for measuring.
    def measure(text, width, flags=con.DT_SINGLELINE):
        _, (_, _, right, bottom) = gui.DrawTextW(
            dc, text, -1, (0, 0, width, h), con.DT_NOPREFIX | con.DT_CALCRECT | flags)
        return right, bottom

    art = Image.new("RGBA", (w, h))
    draw = ImageDraw.Draw(art)

    def box(x, y, width, height, radius, fill, border=None):
        draw.rounded_rectangle((x, y, x + width - 1, y + height - 1), radius,
                               fill=fill, outline=border, width=max(1, px(1)))

    size = w * h * 4
    with _bitmap(w, h, bytes(size)) as (dc, bitmap):
        gui.SetTextColor(dc, 0xffffff)
        gui.SetBkMode(dc, con.TRANSPARENT)
        with _selected(dc, _font(px(14), 600)):
            hint, _ = measure(stop, w)
            label, _ = measure(status, w)
            # Reserve the whole hint, including an 8 px gap after the square.
            pad, mark, gap = px(14), px(9), px(8)
            lead = px(43)
            fixed = lead + pad * 3 + mark + gap + hint
            label = min(label, w - fixed - px(4))
            width = fixed + label
            left, cy = (w - width) // 2, px(22)
            box(left, px(2), width, px(40), px(20), colors["surface"], colors["edge"])
            cx = left + px(22)
            for radius, color in ((13, colors["halo"]), (10, colors["accent"])):
                r = px(radius)
                box(cx - r, cy - r, r * 2, r * 2, r, color)
            for offset, length in ((-4, 6), (0, 12), (4, 8)):
                box(cx + px(offset - 1), cy - px(length) // 2, px(2), px(length), px(1), colors["on_accent"])
            divider = left + lead + label + pad
            box(divider, cy - px(9), max(1, px(1)), px(18), 0, colors["edge"])
            box(divider + pad, cy - mark // 2, mark, mark, px(2), colors["stop"])
            flags = con.DT_NOPREFIX | con.DT_SINGLELINE | con.DT_VCENTER
            gui.DrawTextW(dc, status, -1, (left + lead, 0, divider - pad, cy * 2),
                          flags | con.DT_END_ELLIPSIS)
            gui.DrawTextW(dc, stop, -1, (divider + pad + mark + gap, 0, left + width, cy * 2), flags)

        text = " ".join(reply.replace("\0", "").split())
        if text:
            with _selected(dc, _font(px(16), 400)):
                top, limit = px(61), w - px(36)
                flags = con.DT_WORDBREAK | con.DT_EDITCONTROL | con.DT_CENTER
                # Keep the newest words, including long strings without spaces.
                start = 0
                while True:
                    visible = ("…" if start else "") + text[start:]
                    tw, th = measure(visible, limit, flags)
                    if (tw <= limit and top + th + px(12) <= h) or start >= len(text):
                        break
                    space = text.find(" ", start + 6, start + 24)
                    start = space + 1 if space >= 0 else start + 10
                width = tw + px(28)
                box((w - width) // 2, top - px(10), width, th + px(20), px(16), colors["surface"], colors["edge"])
                gui.DrawTextW(dc, visible, -1, ((w - limit) // 2, top, (w - limit) // 2 + limit,
                                               top + th), flags | con.DT_NOPREFIX)
        pixels = ctypes.create_string_buffer(size)
        if _gdi.GetBitmapBits(bitmap, size, pixels) != size:
            raise RuntimeError("Could not read the call text mask")
    mask = Image.frombytes("RGB", (w, h), pixels.raw, "raw", "BGRX").getchannel("G")
    art.paste(colors["ink"], (0, 0, w, h), mask)
    return art.resize(output, Image.Resampling.LANCZOS)


def dpi_scale(hwnd):
    dpi = ctypes.WinDLL("user32").GetDpiForWindow
    dpi.argtypes = [wintypes.HWND]
    dpi.restype = wintypes.UINT
    return (dpi(hwnd) or 96) / 96


def paint(hwnd, *frame, colors):
    present(hwnd, render(*frame, colors=colors))


def present(hwnd, image):
    pixels = image.convert("RGBa").tobytes("raw", "BGRa")
    with _bitmap(*image.size, pixels) as (dc, _):
        gui.UpdateLayeredWindow(hwnd, None, None, image.size, dc, (0, 0), 0,
                                (con.AC_SRC_OVER, 0, 255, con.AC_SRC_ALPHA), con.ULW_ALPHA)
