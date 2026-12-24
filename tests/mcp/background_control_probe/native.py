"""Win32 plumbing for the background-control probe (measurement only)."""

from __future__ import annotations

import ctypes
import threading
import time
from ctypes import wintypes as wt

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi")

LRESULT = ctypes.c_ssize_t
ULONG_PTR = ctypes.c_size_t
WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wt.WPARAM, wt.LPARAM)
WINEVENTPROC = ctypes.WINFUNCTYPE(None, wt.HANDLE, wt.DWORD, wt.HWND, wt.LONG, wt.LONG,
                                  wt.DWORD, wt.DWORD)


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD), ("dwFlags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]


class _U(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wt.DWORD), ("u", _U)]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("pt", wt.POINT), ("mouseData", wt.DWORD), ("flags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wt.DWORD), ("scanCode", wt.DWORD), ("flags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.UINT), ("dwTime", wt.DWORD)]


for _name, _args, _res in (
    ("PostMessageW", [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM], wt.BOOL),
    ("SendMessageTimeoutW", [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM, wt.UINT, wt.UINT,
                             ctypes.POINTER(ULONG_PTR)], LRESULT),
    ("GetForegroundWindow", [], wt.HWND),
    ("SetForegroundWindow", [wt.HWND], wt.BOOL),
    ("BringWindowToTop", [wt.HWND], wt.BOOL),
    ("SetFocus", [wt.HWND], wt.HWND),
    ("GetFocus", [], wt.HWND),
    ("GetCursorPos", [ctypes.POINTER(wt.POINT)], wt.BOOL),
    ("SetCursorPos", [ctypes.c_int, ctypes.c_int], wt.BOOL),
    ("GetWindowRect", [wt.HWND, ctypes.POINTER(wt.RECT)], wt.BOOL),
    ("GetClientRect", [wt.HWND, ctypes.POINTER(wt.RECT)], wt.BOOL),
    ("ScreenToClient", [wt.HWND, ctypes.POINTER(wt.POINT)], wt.BOOL),
    ("ClientToScreen", [wt.HWND, ctypes.POINTER(wt.POINT)], wt.BOOL),
    ("ChildWindowFromPointEx", [wt.HWND, wt.POINT, wt.UINT], wt.HWND),
    ("WindowFromPoint", [wt.POINT], wt.HWND),
    ("GetAncestor", [wt.HWND, wt.UINT], wt.HWND),
    ("GetWindow", [wt.HWND, wt.UINT], wt.HWND),
    ("GetWindowThreadProcessId", [wt.HWND, ctypes.POINTER(wt.DWORD)], wt.DWORD),
    ("AttachThreadInput", [wt.DWORD, wt.DWORD, wt.BOOL], wt.BOOL),
    ("GetKeyboardState", [ctypes.c_void_p], wt.BOOL),
    ("SetKeyboardState", [ctypes.c_void_p], wt.BOOL),
    ("MapVirtualKeyW", [wt.UINT, wt.UINT], wt.UINT),
    ("EnumWindows", [WNDENUMPROC, wt.LPARAM], wt.BOOL),
    ("EnumChildWindows", [wt.HWND, WNDENUMPROC, wt.LPARAM], wt.BOOL),
    ("IsWindowVisible", [wt.HWND], wt.BOOL),
    ("IsWindow", [wt.HWND], wt.BOOL),
    ("GetClassNameW", [wt.HWND, wt.LPWSTR, ctypes.c_int], ctypes.c_int),
    ("GetWindowTextW", [wt.HWND, wt.LPWSTR, ctypes.c_int], ctypes.c_int),
    ("SetWindowPos", [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                      wt.UINT], wt.BOOL),
    ("PrintWindow", [wt.HWND, wt.HDC, wt.UINT], wt.BOOL),
    ("SendInput", [wt.UINT, ctypes.POINTER(INPUT), ctypes.c_int], wt.UINT),
    ("SetWindowsHookExW", [ctypes.c_int, HOOKPROC, wt.HINSTANCE, wt.DWORD], wt.HANDLE),
    ("CallNextHookEx", [wt.HANDLE, ctypes.c_int, wt.WPARAM, wt.LPARAM], LRESULT),
    ("UnhookWindowsHookEx", [wt.HANDLE], wt.BOOL),
    ("SetWinEventHook", [wt.DWORD, wt.DWORD, wt.HMODULE, WINEVENTPROC, wt.DWORD, wt.DWORD,
                         wt.UINT], wt.HANDLE),
    ("GetMessageW", [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT], ctypes.c_int),
    ("PostThreadMessageW", [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM], wt.BOOL),
    ("GetLastInputInfo", [ctypes.POINTER(LASTINPUTINFO)], wt.BOOL),
    ("SystemParametersInfoW", [wt.UINT, wt.UINT, ctypes.c_void_p, wt.UINT], wt.BOOL),
    ("GetSystemMetrics", [ctypes.c_int], ctypes.c_int),
    ("GetWindowDC", [wt.HWND], wt.HDC),
    ("ReleaseDC", [wt.HWND, wt.HDC], ctypes.c_int),
    ("GetWindowLongPtrW", [wt.HWND, ctypes.c_int], ctypes.c_ssize_t),
    ("SetWindowLongPtrW", [wt.HWND, ctypes.c_int, ctypes.c_ssize_t], ctypes.c_ssize_t),
    ("ShowWindow", [wt.HWND, ctypes.c_int], wt.BOOL),
):
    _fn = getattr(user32, _name)
    _fn.argtypes, _fn.restype = _args, _res
for _name, _args, _res in (
    ("CreateCompatibleDC", [wt.HDC], wt.HDC),
    ("CreateDIBSection", [wt.HDC, ctypes.c_void_p, wt.UINT, ctypes.POINTER(ctypes.c_void_p),
                          wt.HANDLE, wt.DWORD], wt.HBITMAP),
    ("SelectObject", [wt.HDC, wt.HGDIOBJ], wt.HGDIOBJ),
    ("DeleteObject", [wt.HGDIOBJ], wt.BOOL),
    ("DeleteDC", [wt.HDC], wt.BOOL),
    ("BitBlt", [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HDC,
                ctypes.c_int, ctypes.c_int, wt.DWORD], wt.BOOL),
    ("GdiFlush", [], wt.BOOL),
):
    _fn = getattr(gdi32, _name)
    _fn.argtypes, _fn.restype = _args, _res
kernel32.GetCurrentThreadId.restype = wt.DWORD
kernel32.GetTickCount.restype = wt.DWORD
dwmapi.DwmGetWindowAttribute.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD]

WM_ACTIVATE, WM_SETFOCUS, WM_KILLFOCUS, WM_NCACTIVATE = 0x06, 0x07, 0x08, 0x86
WM_CONTEXTMENU, WM_KEYDOWN, WM_KEYUP, WM_CHAR = 0x7B, 0x100, 0x101, 0x102
WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP = 0x200, 0x201, 0x202
WM_RBUTTONDOWN, WM_RBUTTONUP, WM_MOUSEWHEEL, WM_VSCROLL = 0x204, 0x205, 0x20A, 0x115
WM_CANCELMODE = 0x1F
BM_CLICK = 0xF5
MK_LBUTTON, MK_RBUTTON = 1, 2
VK_CONTROL, VK_LBUTTON, VK_RBUTTON = 0x11, 0x01, 0x02
OUR_TAG = 0x5AFE0001  # dwExtraInfo we stamp on our own SendInput events


def lparam(x: int, y: int) -> int:
    return ((y & 0xFFFF) << 16) | (x & 0xFFFF)


def cursor() -> tuple[int, int]:
    p = wt.POINT()
    user32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


def fg() -> int:
    return int(user32.GetForegroundWindow() or 0)


def text(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buf, 512)
    return buf.value


def cls(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def pid_of(hwnd) -> int:
    d = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(d))
    return int(d.value)


def tid_of(hwnd) -> int:
    return int(user32.GetWindowThreadProcessId(hwnd, None))


def rect(hwnd) -> tuple[int, int, int, int]:
    r = wt.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    return r.left, r.top, r.right, r.bottom


def frame_rect(hwnd) -> tuple[int, int, int, int]:
    r = wt.RECT()
    if dwmapi.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(r), ctypes.sizeof(r)) != 0:
        return rect(hwnd)
    return r.left, r.top, r.right, r.bottom


def top_windows() -> list[int]:
    out: list[int] = []

    def cb(h, _):
        out.append(int(h))
        return True
    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return out


def children(hwnd) -> list[int]:
    out: list[int] = []

    def cb(h, _):
        out.append(int(h))
        return True
    user32.EnumChildWindows(hwnd, WNDENUMPROC(cb), 0)
    return out


def to_client(hwnd, pt) -> tuple[int, int]:
    p = wt.POINT(*pt)
    user32.ScreenToClient(hwnd, ctypes.byref(p))
    return p.x, p.y


def child_at(top: int, pt) -> int:
    """Deepest visible child of ``top`` under a screen point. Works while the
    window is covered, unlike WindowFromPoint."""
    hwnd = top
    while True:
        nxt = user32.ChildWindowFromPointEx(hwnd, wt.POINT(*to_client(hwnd, pt)), 0x1)
        if not nxt or int(nxt) == int(hwnd):
            return int(hwnd)
        hwnd = int(nxt)


def root_at(pt) -> int:
    h = user32.WindowFromPoint(wt.POINT(*pt))
    return int(user32.GetAncestor(h, 2) or h or 0) if h else 0


def post(hwnd, msg, wp=0, lp=0) -> None:
    if not user32.PostMessageW(hwnd, msg, wp, lp):
        raise ctypes.WinError(ctypes.get_last_error())


def send(hwnd, msg, wp=0, lp=0, timeout_ms=1000) -> int:
    res = ULONG_PTR()
    if not user32.SendMessageTimeoutW(hwnd, msg, wp, lp, 2, timeout_ms, ctypes.byref(res)):
        raise TimeoutError(f"SendMessage 0x{msg:x} timed out")
    return int(res.value)


class attached:
    """Share the target thread's input state (key state and per-thread focus)
    with this thread. Only the target's queue is touched, never the
    foreground app's, unless the target is the foreground app."""

    def __init__(self, hwnd):
        self.me, self.other = kernel32.GetCurrentThreadId(), tid_of(hwnd)

    def __enter__(self):
        user32.PeekMessageW(ctypes.byref(wt.MSG()), None, 0, 0, 0)  # ensure a queue
        if not user32.AttachThreadInput(self.me, self.other, True):
            raise ctypes.WinError(ctypes.get_last_error())
        return self

    def __exit__(self, *_):
        user32.AttachThreadInput(self.me, self.other, False)

    def keys(self, *down: int) -> None:
        state = (ctypes.c_ubyte * 256)()
        for vk in down:
            state[vk] = 0x80
        if not user32.SetKeyboardState(state):
            raise ctypes.WinError(ctypes.get_last_error())


def force_foreground(hwnd, tries: int = 6) -> bool:
    for i in range(tries):
        if fg() == int(hwnd):
            return True
        me, other = kernel32.GetCurrentThreadId(), tid_of(fg()) if fg() else 0
        att = bool(other and other != me and user32.AttachThreadInput(me, other, True))
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        if att:
            user32.AttachThreadInput(me, other, False)
        if i:  # lift the foreground lock with an Alt tap
            key(0x12)
            key(0x12, up=True)
            user32.SetForegroundWindow(hwnd)
        time.sleep(0.05)
    return fg() == int(hwnd)


# --- real input ---------------------------------------------------------------

def _send(*events: INPUT) -> int:
    arr = (INPUT * len(events))(*events)
    return user32.SendInput(len(events), arr, ctypes.sizeof(INPUT))


def mouse_event(flags: int, x: int = 0, y: int = 0, data: int = 0) -> INPUT:
    i = INPUT(type=0)
    i.mi = MOUSEINPUT(x, y, data & 0xFFFFFFFF, flags, 0, OUR_TAG)
    return i


def abs_move(x: int, y: int) -> INPUT:
    vx, vy, vw, vh = (user32.GetSystemMetrics(n) for n in (76, 77, 78, 79))
    return mouse_event(0x8000 | 0x4000 | 0x1, ((x - vx) * 65536 + 32768) // vw,
                       ((y - vy) * 65536 + 32768) // vh)


def key_event(vk: int, up: bool = False, char: str | None = None) -> INPUT:
    i = INPUT(type=1)
    if char is not None:
        i.ki = KEYBDINPUT(0, ord(char), 0x4 | (0x2 if up else 0), 0, OUR_TAG)
    else:
        i.ki = KEYBDINPUT(vk, user32.MapVirtualKeyW(vk, 0), 0x2 if up else 0, 0, OUR_TAG)
    return i


def key(vk: int, up: bool = False) -> None:
    _send(key_event(vk, up))


def real_click(pt, right: bool = False) -> None:
    down, up = (0x8, 0x10) if right else (0x2, 0x4)
    _send(abs_move(*pt), mouse_event(down), mouse_event(up))


def real_type(s: str) -> None:
    ev = []
    for ch in s:
        ev += [key_event(0, char=ch), key_event(0, True, char=ch)]
    _send(*ev)


def real_chord(mod: int, vk: int) -> None:
    _send(key_event(mod), key_event(vk), key_event(vk, True), key_event(mod, True))


def real_wheel(pt, notches: int) -> None:
    _send(abs_move(*pt), mouse_event(0x800, data=notches * 120))


def real_drag(a, b, steps: int = 12, step_s: float = 0.012) -> None:
    _send(abs_move(*a))
    time.sleep(0.03)
    _send(mouse_event(0x2))
    for n in range(1, steps + 1):
        time.sleep(step_s)
        _send(abs_move(a[0] + (b[0] - a[0]) * n // steps, a[1] + (b[1] - a[1]) * n // steps))
    time.sleep(0.03)
    _send(mouse_event(0x4))


def last_input_tick() -> int:
    li = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO), 0)
    user32.GetLastInputInfo(ctypes.byref(li))
    return int(li.dwTime)


# --- observer -------------------------------------------------------------------

class Observer:
    """Records foreground changes and low-level input, so a transient focus
    steal or pointer jump shows up even if it is over before we look."""

    def __init__(self):
        self.foreground: list[tuple[float, int]] = []
        self.mouse: list[tuple[float, int, int, int]] = []  # t, msg, flags, extra
        self.keys: list[tuple[float, int, int, int]] = []
        self._ready = threading.Event()
        self.front: list[int] = []  # every window seen in front, polled each ms
        threading.Thread(target=self._run, daemon=True).start()
        threading.Thread(target=self._poll, daemon=True).start()
        self._ready.wait(5)

    def _poll(self):
        last = None
        while True:
            now = fg()
            if now != last:
                last = now
                self.front.append(now)
            time.sleep(0.001)

    def _run(self):
        def on_fg(_h, _e, hwnd, *_):
            self.foreground.append((time.perf_counter(), int(hwnd or 0)))

        def on_mouse(code, wp, lp):
            if code >= 0:
                d = ctypes.cast(lp, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                self.mouse.append((time.perf_counter(), int(wp), int(d.flags), int(d.dwExtraInfo)))
            return user32.CallNextHookEx(None, code, wp, lp)

        def on_key(code, wp, lp):
            if code >= 0:
                d = ctypes.cast(lp, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                self.keys.append((time.perf_counter(), int(wp), int(d.flags), int(d.dwExtraInfo)))
            return user32.CallNextHookEx(None, code, wp, lp)
        self._cbs = WINEVENTPROC(on_fg), HOOKPROC(on_mouse), HOOKPROC(on_key)
        user32.SetWinEventHook(3, 3, None, self._cbs[0], 0, 0, 0)
        self.mouse_hook = user32.SetWindowsHookExW(14, self._cbs[1], None, 0)
        self.key_hook = user32.SetWindowsHookExW(13, self._cbs[2], None, 0)
        self._ready.set()
        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    def mark(self) -> tuple[int, int, int, int]:
        return len(self.foreground), len(self.mouse), len(self.keys), len(self.front)


# --- GDI capture ------------------------------------------------------------------

def _dib(w: int, h: int, draw) -> bytes:
    import struct
    header = struct.pack("<IiiHH6I", 40, w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
    bits = ctypes.c_void_p()
    dc = gdi32.CreateCompatibleDC(None)
    bmp = gdi32.CreateDIBSection(dc, header, 0, ctypes.byref(bits), None, 0)
    try:
        old = gdi32.SelectObject(dc, bmp)
        ctypes.memset(bits, 0, w * h * 4)
        ok = draw(dc)
        gdi32.GdiFlush()
        data = ctypes.string_at(bits, w * h * 4)
        gdi32.SelectObject(dc, old)
        if not ok:
            raise RuntimeError("capture call returned 0")
        return data
    finally:
        gdi32.DeleteDC(dc)
        gdi32.DeleteObject(bmp)


def print_window(hwnd, flags: int):
    from PIL import Image
    x0, y0, x1, y1 = rect(hwnd)
    w, h = x1 - x0, y1 - y0
    data = _dib(w, h, lambda dc: user32.PrintWindow(hwnd, dc, flags))
    return Image.frombytes("RGB", (w, h), data, "raw", "BGRX"), (x0, y0)


def blt_window(hwnd):
    from PIL import Image
    x0, y0, x1, y1 = rect(hwnd)
    w, h = x1 - x0, y1 - y0

    def draw(dc):
        src = user32.GetWindowDC(hwnd)
        try:
            return gdi32.BitBlt(dc, 0, 0, w, h, src, 0, 0, 0x00CC0020)
        finally:
            user32.ReleaseDC(hwnd, src)
    return Image.frombytes("RGB", (w, h), _dib(w, h, draw), "raw", "BGRX"), (x0, y0)
