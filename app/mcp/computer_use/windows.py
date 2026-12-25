"""Top-level window enumeration and control for computer use (Windows only).

Bounds are physical virtual-desktop pixels, the same space as ``mss`` monitor
geometry and ``list_displays`` (the process is per-monitor DPI aware, see
scaling.py). Only windows a user could Alt+Tab to are listed, and control is
limited to windows from that list: a stale or arbitrary handle is refused.

Uses a private ``WinDLL`` instance so the argtypes set here never leak into
other ctypes users of user32.
"""

from __future__ import annotations

import functools
import logging
import math
import os
import re
import sys
import time
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

from app.mcp.computer_use.errors import ActionError

logger = logging.getLogger(__name__)

WINDOWS_ONLY = "window tools are supported on Windows only"
_ELEVATED_HINT = (
    "Windows did not apply the change. The window may belong to an app running as "
    "administrator (or the UAC secure desktop), which this process cannot control; "
    "ask the user to do it."
)

# Shell surfaces that are not app windows.
_SKIP_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}

# Start-menu names whose executable and file description do not say the same.
_ALIASES = {
    "explorer": ("File Explorer",),
    "systemsettings": ("Settings",),
    "windowsterminal": ("Terminal", "Windows Terminal"),
    "cmd": ("Command Prompt",),
    "code": ("VS Code", "Visual Studio Code"),
}

_GW_OWNER = 4
_GWL_EXSTYLE = -20
_WS_EX_TOOLWINDOW = 0x80
_WS_EX_APPWINDOW = 0x40000
_WS_EX_NOACTIVATE = 0x08000000
_DWMWA_EXTENDED_FRAME_BOUNDS = 9
_DWMWA_CLOAKED = 14
_SW_MAXIMIZE, _SW_MINIMIZE, _SW_RESTORE = 3, 6, 9
_SWP_NOZORDER, _SWP_NOACTIVATE, _SWP_ASYNCWINDOWPOS = 0x4, 0x10, 0x4000
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_DESKTOP_READOBJECTS = 0x0001
_UOI_NAME = 2
_ERROR_ACCESS_DENIED = 5
_TOKEN_QUERY = 0x0008
_TOKEN_ELEVATION = 20  # TOKEN_INFORMATION_CLASS.TokenElevation

_MIN_SIZE = 64  # smallest width/height move_resize accepts
_SETTLE_S = 1.5  # how long to wait for another process to apply a change


@dataclass
class WindowInfo:
    id: int
    title: str
    app: str
    process: str
    pid: int
    state: str  # "normal" | "minimized" | "maximized"
    foreground: bool
    bounds: Optional[tuple[int, int, int, int]]  # x, y, width, height; None when minimized
    display: Optional[int]
    names: tuple[str, ...] = field(default=(), repr=False)  # identities for grant matching
    owner: Optional[int] = None  # listed root for an owned transient surface
    modal: bool = False
    menu: bool = False

    def to_dict(self) -> dict:
        return {
            "id": self.id, "title": self.title, "app": self.app,
            "process": self.process, "pid": self.pid, "state": self.state,
            "foreground": self.foreground,
            "bounds": list(self.bounds) if self.bounds else None,
            "display": self.display,
        }


# ---------------------------------------------------------------------------
# Grant matching (pure; tested on every platform)
# ---------------------------------------------------------------------------

def _tokens(name: str) -> list[str]:
    toks = re.findall(r"[a-z0-9]+", (name or "").lower())
    return toks[:-1] if len(toks) > 1 and toks[-1] == "exe" else toks


def name_matches(app_name: str, names: Iterable[str]) -> bool:
    """True when ``app_name`` (a Start-menu style name) names one of ``names``.

    Equal ignoring case/punctuation/spacing ('Windows Terminal' ==
    'WindowsTerminal', 'notepad.exe' == 'Notepad'), or a trailing-word match
    ('Edge' names 'Microsoft Edge'). A leading vendor word alone does not
    match: 'Microsoft' does not grant 'Microsoft Edge'.
    """
    want = _tokens(app_name)
    if not want:
        return False
    for name in names:
        have = _tokens(name)
        if not have:
            continue
        if "".join(have) == "".join(want):
            return True
        if len(want) < len(have) and have[-len(want):] == want:
            return True
    return False


def is_granted(win: WindowInfo, apps: Iterable[str]) -> bool:
    return any(name_matches(a, win.names) for a in apps)


def capture_allowed(win: WindowInfo, apps: Iterable[str]) -> bool:
    """Whether ``screenshot(window_id)`` may capture this window alone.

    A grant that names apps limits window captures to their windows. A grant
    with no apps limits nothing here: the full screenshot already shows it.
    """
    apps = [a for a in apps if a]
    return not apps or is_granted(win, apps)


def frame(win: WindowInfo) -> Optional[dict]:
    """The window's visible frame for the on-screen overlay, or None when it
    is minimized or off every display."""
    if not win.bounds or win.display is None:
        return None
    left, top, width, height = win.bounds
    return {"id": win.id, "title": win.title, "app": win.app, "display": win.display,
            "left": left, "top": top, "width": width, "height": height}


def app_granted(name: str, apps: Iterable[str]) -> bool:
    """Launch names are full display names, not fuzzy window identifiers."""
    import unicodedata

    def canonical(label):
        return unicodedata.normalize("NFC", (label or "").strip()).casefold()

    want = canonical(name)
    return bool(want) and any(canonical(app) == want for app in apps)


#: The AI Shuffle desktop app's identity for grants. Its source-updated build
#: runs Electron's own ``electron.exe`` (file description "Electron") from the
#: app's data folder, so the executable alone does not name the app.
AI_SHUFFLE_APP = "AI Shuffle"
_AI_SHUFFLE_DATA_DIR = "ai-shuffle-desktop"


def identity_names(path: str, desc: str, product: str) -> tuple[str, ...]:
    """Names a window's app is granted under: executable, version strings, aliases."""
    parts = re.split(r"[\\/]", path or "")
    stem = os.path.splitext(parts[-1])[0]
    names = [stem, desc, product, *_ALIASES.get(stem.lower(), ())]
    folders = {part.lower() for part in parts[:-1]}
    if stem.lower() == "electron" and _AI_SHUFFLE_DATA_DIR in folders:
        names.append(AI_SHUFFLE_APP)
    return tuple(n for n in names if n)


# ---------------------------------------------------------------------------
# Win32 plumbing
# ---------------------------------------------------------------------------

def unicode_available() -> bool:
    return sys.platform == "win32"


def key_events(text: str) -> list[tuple[int, int, int]]:
    """(virtual key, UTF-16 unit, flags). No synthesized Shift state."""
    data = text.encode("utf-16-le")
    events = []
    for i in range(0, len(data), 2):
        unit = data[i] | data[i + 1] << 8
        if unit == 13:  # CRLF: the LF sends Enter
            continue
        vk, scan, flags = (13 if unit == 10 else 9, 0, 0) if unit in (10, 9) else (0, unit, 4)
        events.extend(((vk, scan, flags), (vk, scan, flags | 2)))  # KEYEVENTF_KEYUP
    return events


def send_text(chunk: str) -> int:
    """Send one bounded batch. INPUT's union is sized by MOUSEINPUT."""
    import ctypes as c
    from ctypes import wintypes as w

    class Keyboard(c.Structure):
        _fields_ = [("vk", w.WORD), ("scan", w.WORD), ("flags", w.DWORD),
                    ("time", w.DWORD), ("extra", c.c_size_t)]

    class Mouse(c.Structure):
        _fields_ = [("x", w.LONG), ("y", w.LONG), ("data", w.DWORD), ("flags", w.DWORD),
                    ("time", w.DWORD), ("extra", c.c_size_t)]

    class Data(c.Union):
        _fields_ = [("keyboard", Keyboard), ("mouse", Mouse)]

    class Input(c.Structure):
        _fields_ = [("type", w.DWORD), ("data", Data)]

    events = key_events(chunk)
    array = (Input * len(events))(*(Input(1, Data(keyboard=Keyboard(*event))) for event in events))
    send = _api()[2].SendInput
    sent = send(len(events), array, c.sizeof(Input))
    if sent % 2:  # A partial batch ended on a down event. Best-effort matching up only.
        send(1, c.byref(array[sent]), c.sizeof(Input))
    return sent


def unique_app(name: str, entries):
    matches = [item for label, item in entries if app_granted(name, (label,))]
    return matches[0] if len(matches) == 1 else None


def resolve_app(name: str):
    """Resolve by shell display name only. Launch the returned item, never a
    user-supplied path, verb or command line. Caller owns the COM apartment.
    """
    import comtypes.client

    shell = comtypes.client.CreateObject("Shell.Application", dynamic=True)
    items = shell.NameSpace("shell:AppsFolder").Items()
    entries = (items.Item(index) for index in range(items.Count))
    return unique_app(name, ((item.Name, item) for item in entries))


def launch_app(name: str, dispatch) -> bool:
    if sys.platform != "win32":
        return False
    import ctypes

    # Shell automation prefers an STA. Match comtypes' import-time apartment
    # on first use (UIA may already have selected MTA for this process).
    ole = ctypes.WinDLL("ole32")
    hr = ole.CoInitializeEx(None, getattr(sys, "coinit_flags", 2))
    try:
        try:
            item = resolve_app(name)
        except Exception:
            logger.debug("AppsFolder unavailable", exc_info=True)
            return False
        if item is None:
            return False
        # Never fall back to a second launch after an uncertain dispatch.
        dispatch(item.InvokeVerb)
        del item
        return True
    finally:
        if hr >= 0:
            ole.CoUninitialize()


def _require_windows() -> None:
    if sys.platform != "win32":
        raise ActionError("UNSUPPORTED_CAPABILITY", WINDOWS_ONLY)
    # Worker threads must read and set window rects in physical pixels too.
    from app.mcp.computer_use import scaling
    scaling._ensure_dpi_awareness()


@functools.lru_cache(maxsize=1)
def _api():
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    dwmapi = ctypes.WinDLL("dwmapi")
    version = ctypes.WinDLL("version")
    H, B, D = wintypes.HWND, wintypes.BOOL, wintypes.DWORD
    enum_proc = ctypes.WINFUNCTYPE(B, H, wintypes.LPARAM)
    sig = {
        (user32, "EnumWindows"): ([enum_proc, wintypes.LPARAM], B),
        (user32, "GetWindowDisplayAffinity"): ([H, ctypes.POINTER(D)], B),
        (user32, "ScreenToClient"): ([H, ctypes.POINTER(wintypes.POINT)], B),
        (user32, "ChildWindowFromPointEx"): ([H, wintypes.POINT, ctypes.c_uint], H),
        (user32, "PostMessageW"): ([H, ctypes.c_uint, wintypes.WPARAM, wintypes.LPARAM], B),
        (user32, "SendMessageTimeoutW"): ([H, ctypes.c_uint, wintypes.WPARAM, wintypes.LPARAM,
                                          ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p], wintypes.LPARAM),
        (user32, "GetDlgCtrlID"): ([H], ctypes.c_int),
        (user32, "GetDlgItem"): ([H, ctypes.c_int], H),
        (user32, "IsWindowEnabled"): ([H], B),
        (user32, "PrintWindow"): ([H, wintypes.HDC, ctypes.c_uint], B),
        (user32, "EnumChildWindows"): ([H, enum_proc, wintypes.LPARAM], B),
        (user32, "IsWindow"): ([H], B),
        (user32, "IsWindowVisible"): ([H], B),
        (user32, "IsIconic"): ([H], B),
        (user32, "IsZoomed"): ([H], B),
        (user32, "GetWindow"): ([H, ctypes.c_uint], H),
        (user32, "GetWindowLongW"): ([H, ctypes.c_int], ctypes.c_long),
        (user32, "GetWindowTextLengthW"): ([H], ctypes.c_int),
        (user32, "GetWindowTextW"): ([H, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
        (user32, "GetClassNameW"): ([H, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
        (user32, "GetWindowThreadProcessId"): ([H, ctypes.POINTER(D)], D),
        (user32, "GetWindowRect"): ([H, ctypes.POINTER(wintypes.RECT)], B),
        (user32, "GetForegroundWindow"): ([], H),
        (user32, "WindowFromPoint"): ([wintypes.POINT], H),
        (user32, "GetAncestor"): ([H, ctypes.c_uint], H),
        (user32, "SetForegroundWindow"): ([H], B),
        (user32, "BringWindowToTop"): ([H], B),
        (user32, "ShowWindowAsync"): ([H, ctypes.c_int], B),
        (user32, "SetWindowPos"): ([H, H, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_uint], B),
        (user32, "AttachThreadInput"): ([D, D, B], B),
        (user32, "OpenInputDesktop"): ([D, B, D], wintypes.HANDLE),
        (user32, "CloseDesktop"): ([wintypes.HANDLE], B),
        (user32, "GetUserObjectInformationW"): ([wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                 D, ctypes.POINTER(D)], B),
        (kernel32, "GetCurrentProcess"): ([], wintypes.HANDLE),
        (kernel32, "GetCurrentThreadId"): ([], D),
        (kernel32, "OpenProcess"): ([D, B, D], wintypes.HANDLE),
        (kernel32, "CloseHandle"): ([wintypes.HANDLE], B),
        (kernel32, "QueryFullProcessImageNameW"): ([wintypes.HANDLE, D, wintypes.LPWSTR,
                                                    ctypes.POINTER(D)], B),
        (dwmapi, "DwmGetWindowAttribute"): ([H, D, ctypes.c_void_p, D], ctypes.c_long),
        (version, "GetFileVersionInfoSizeW"): ([wintypes.LPCWSTR, ctypes.POINTER(D)], D),
        (version, "GetFileVersionInfoW"): ([wintypes.LPCWSTR, D, D, ctypes.c_void_p], B),
        (version, "VerQueryValueW"): ([ctypes.c_void_p, wintypes.LPCWSTR,
                                       ctypes.POINTER(ctypes.c_void_p),
                                       ctypes.POINTER(ctypes.c_uint)], B),
    }
    for (dll, name), (args, res) in sig.items():
        fn = getattr(dll, name)
        fn.argtypes, fn.restype = args, res
    return ctypes, wintypes, user32, kernel32, dwmapi, version, enum_proc


def _text(fn, hwnd, size: int) -> str:
    ctypes = _api()[0]
    buf = ctypes.create_unicode_buffer(size)
    fn(hwnd, buf, size)
    return buf.value


def _pid(hwnd) -> int:
    ctypes, wintypes, user32 = _api()[:3]
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _app_pid(hwnd, class_name: str) -> int:
    """The app's pid. UWP windows are hosted by ApplicationFrameHost; the app
    itself owns a child CoreWindow."""
    pid = _pid(hwnd)
    if class_name != "ApplicationFrameWindow":
        return pid
    _, _, user32, _, _, _, enum_proc = _api()
    found = []

    def child(h, _):
        cpid = _pid(h)
        if cpid != pid:
            found.append(cpid)
            return False
        return True
    user32.EnumChildWindows(hwnd, enum_proc(child), 0)
    return found[0] if found else pid


def _exe_path(pid: int) -> str:
    ctypes, wintypes, _, kernel32 = _api()[:4]
    h = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        kernel32.CloseHandle(h)


@functools.lru_cache(maxsize=256)
def _version_strings(path: str) -> tuple[str, str]:
    """(FileDescription, ProductName) from the executable's version resource."""
    if not path:
        return "", ""
    ctypes, _, _, _, _, version, _ = _api()
    try:
        size = version.GetFileVersionInfoSizeW(path, None)
        if not size:
            return "", ""
        data = ctypes.create_string_buffer(size)
        if not version.GetFileVersionInfoW(path, 0, size, data):
            return "", ""
        ptr, length = ctypes.c_void_p(), ctypes.c_uint()
        langs = []
        if version.VerQueryValueW(data, "\\VarFileInfo\\Translation", ctypes.byref(ptr),
                                  ctypes.byref(length)) and length.value >= 4:
            words = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_uint16))
            langs = [(words[i], words[i + 1]) for i in range(0, length.value // 2, 2)]
        langs += [(0x0409, 0x04B0), (0x0409, 0x04E4)]
        out = []
        for key in ("FileDescription", "ProductName"):
            value = ""
            for lang, cp in langs:
                q = f"\\StringFileInfo\\{lang:04x}{cp:04x}\\{key}"
                if version.VerQueryValueW(data, q, ctypes.byref(ptr), ctypes.byref(length)) \
                        and length.value:
                    value = ctypes.wstring_at(ptr, length.value).rstrip("\x00").strip()
                    if value:
                        break
            out.append(value)
        return out[0], out[1]
    except Exception:
        logger.debug("version info lookup failed for %s", path, exc_info=True)
        return "", ""


def _frame_rect(hwnd) -> Optional[tuple[int, int, int, int]]:
    """Visible frame (left, top, right, bottom), without invisible resize borders."""
    ctypes, wintypes, user32, _, dwmapi = _api()[:5]
    rect = wintypes.RECT()
    if dwmapi.DwmGetWindowAttribute(hwnd, _DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect),
                                    ctypes.sizeof(rect)) != 0:
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
    return rect.left, rect.top, rect.right, rect.bottom


def _window_rect(hwnd) -> Optional[tuple[int, int, int, int]]:
    ctypes, wintypes, user32 = _api()[:3]
    rect = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    return rect.left, rect.top, rect.right, rect.bottom


def _cloaked(hwnd) -> bool:
    ctypes, wintypes, _, _, dwmapi = _api()[:5]
    value = wintypes.DWORD()
    ok = dwmapi.DwmGetWindowAttribute(hwnd, _DWMWA_CLOAKED, ctypes.byref(value),
                                      ctypes.sizeof(value)) == 0
    return ok and value.value != 0


def _listable(hwnd) -> bool:
    """Alt+Tab-style filter: visible, uncloaked, titled app windows."""
    user32 = _api()[2]
    if not user32.IsWindowVisible(hwnd):
        return False
    ex = user32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
    app_window = bool(ex & _WS_EX_APPWINDOW)
    if not app_window and (ex & (_WS_EX_TOOLWINDOW | _WS_EX_NOACTIVATE)
                           or user32.GetWindow(hwnd, _GW_OWNER)):
        return False
    if user32.GetWindowTextLengthW(hwnd) <= 0 or _cloaked(hwnd):
        return False
    return True


def _overlap_display(rect, displays) -> Optional[int]:
    left, top, right, bottom = rect

    def area(d):
        return (max(0, min(right, d.left + d.width) - max(left, d.left)) *
                max(0, min(bottom, d.top + d.height) - max(top, d.top)))
    best = max(displays, key=area, default=None)
    return best.index if best is not None and area(best) > 0 else None


def _describe(hwnd, displays, foreground) -> WindowInfo:
    user32 = _api()[2]
    title = _text(user32.GetWindowTextW, hwnd, min(user32.GetWindowTextLengthW(hwnd) + 1, 512))
    class_name = _text(user32.GetClassNameW, hwnd, 256)
    pid = _app_pid(hwnd, class_name)
    path = _exe_path(pid)
    exe = os.path.basename(path) if path else ""
    stem = os.path.splitext(exe)[0]
    desc, product = _version_strings(path)
    names = identity_names(path, desc, product)
    if user32.IsIconic(hwnd):
        state, bounds, display = "minimized", None, None
    else:
        state = "maximized" if user32.IsZoomed(hwnd) else "normal"
        rect = _frame_rect(hwnd)
        bounds = (rect[0], rect[1], rect[2] - rect[0], rect[3] - rect[1]) if rect else None
        display = _overlap_display(rect, displays) if rect else None
    hv = int(hwnd or 0)
    # Some descriptions are just the file name ("Notepad.exe").
    app = product if desc.lower().endswith(".exe") and product else desc
    return WindowInfo(id=hv, title=title[:200], app=app or stem or "unknown", process=exe,
                      pid=pid, state=state, foreground=hv == int(foreground or 0),
                      bounds=bounds, display=display, names=names)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def list_windows(displays) -> list[WindowInfo]:
    """Open top-level app windows, front to back (Z order)."""
    _require_windows()
    _, _, user32, _, _, _, enum_proc = _api()
    handles: list = []

    def collect(hwnd, _):
        handles.append(hwnd)
        return True
    user32.EnumWindows(enum_proc(collect), 0)
    foreground = user32.GetForegroundWindow()
    own = os.getpid()
    out = []
    for hwnd in handles:
        try:
            if not _listable(hwnd):
                continue
            if _text(user32.GetClassNameW, hwnd, 256) in _SKIP_CLASSES or _pid(hwnd) == own:
                continue
            out.append(_describe(hwnd, displays, foreground))
        except Exception:
            logger.debug("skipping window %s", hwnd, exc_info=True)
    return out


def find_window(window_id, displays) -> WindowInfo:
    """The listed window with this id; refuses ids not in list_windows."""
    try:
        wid = int(window_id)
    except (TypeError, ValueError):
        raise ActionError("INVALID_ARGUMENT", "window_id must be an id from list_windows")
    for win in list_windows(displays):
        if win.id == wid:
            return win
    raise ActionError("TARGET_NOT_FOUND",
                      f"window {wid} is not open (or not an app window); call list_windows again")


def owned_by(parent, hwnd):
    if not parent or not hwnd:
        return False
    u = _api()[2]
    for _ in range(16):
        hwnd = u.GetWindow(hwnd, _GW_OWNER)
        if not hwnd or hwnd == parent:
            return bool(hwnd)
    return False


def owned_surfaces(parent, displays):
    """Return owned windows in z order without promoting a palette to modal."""
    if not parent.bounds:
        return []
    u = _api()[2]
    hwnd = parent.id
    candidates = []
    for _ in range(256):
        hwnd = u.GetWindow(hwnd, 3)  # GW_HWNDPREV
        if not hwnd:
            break
        if not u.IsWindowVisible(hwnd) or u.IsIconic(hwnd) or _cloaked(hwnd):
            continue
        owner = u.GetWindow(hwnd, _GW_OWNER)
        # Track the owner chain, not a second document in the same process.
        cls = class_name(hwnd)
        if cls in ("tooltips_class32", "SysShadow", "IME", "MSCTFIME UI"):
            continue
        if (owner and owned_by(parent.id, hwnd)) or (_pid(hwnd) == parent.pid and not owner
                                   and cls in ("#32768", "ComboLBox", "ComboBoxEx32")):
            candidates.append(hwnd)
    children = []
    disabled = not u.IsWindowEnabled(parent.id)
    for hwnd in reversed(candidates):
        if not related_window(parent.id, hwnd, displays):
            continue
        if not parent.pid or _pid(hwnd) != parent.pid:
            if not disabled:
                continue
            raise ActionError("PERMISSION_REQUIRED", "A dialog opened in a different process. "
                              "The app grant does not cover it. Ask the user to handle it.")
        child = _describe(hwnd, displays, foreground_window())
        if child.bounds and child.display and child.pid == parent.pid:
            child.owner = parent.id
            child.menu = class_name(hwnd) in ("#32768", "ComboLBox", "ComboBoxEx32")
            child.modal = disabled and bool(u.IsWindowEnabled(hwnd))
            children.append(child)
    return children


def disabled(hwnd):
    return not _api()[2].IsWindowEnabled(hwnd)


def popup_for(parent, displays):
    return next((item for item in owned_surfaces(parent, displays) if item.modal or item.menu), None)


def find_surface(window_id, displays):
    """A listed window or its currently open popup, never an arbitrary HWND."""
    try:
        return find_window(window_id, displays)
    except ActionError as exc:
        if exc.code != "TARGET_NOT_FOUND":
            raise
        for parent in list_windows(displays):
            if parent.pid and parent.pid == owner_pid(int(window_id)):
                for child in owned_surfaces(parent, displays):
                    if child.id == int(window_id):
                        return child
        raise


def _wait(check: Callable[[], bool], sleep: Callable[[float], None], timeout=_SETTLE_S) -> bool:
    end = time.monotonic() + timeout
    while True:
        if check():
            return True
        if time.monotonic() >= end:
            return False
        sleep(0.05)


def _set_foreground(hwnd, *, expected=...) -> None:
    _, _, user32, kernel32 = _api()[:4]
    # Windows only lets the foreground thread hand focus over; borrow its
    # input state for the call.
    current = kernel32.GetCurrentThreadId()
    front = user32.GetForegroundWindow()
    if expected is not ... and front and front != expected:
        return
    if user32.IsHungAppWindow(hwnd) or (front and user32.IsHungAppWindow(front)):
        return
    # A busy window can take seconds to acquire the hung flag. Never
    # synchronise input queues without a fresh, bounded WM_NULL reply.
    for target in (front, hwnd):
        if target and not user32.SendMessageTimeoutW(target, 0, 0, 0, 2, 12, None):  # SMTO_ABORTIFHUNG
            return
    if front != user32.GetForegroundWindow():
        return  # changed while probing; never attach to a new foreground
    fg_thread = user32.GetWindowThreadProcessId(front, None)
    attached = bool(fg_thread and fg_thread != current
                    and user32.AttachThreadInput(current, fg_thread, True))
    try:
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(current, fg_thread, False)


def focus(window_id: int, sleep: Callable[[float], None],
          nudge: Optional[Callable[[], None]] = None) -> bool:
    """Restore if minimized and bring to the foreground. True when it is in front."""
    _require_windows()
    user32 = _api()[2]
    hwnd = int(window_id)
    if user32.IsIconic(hwnd):
        user32.ShowWindowAsync(hwnd, _SW_RESTORE)
        _wait(lambda: not user32.IsIconic(hwnd), sleep)

    def in_front() -> bool:
        return int(user32.GetForegroundWindow() or 0) == hwnd
    if in_front():
        return True
    _set_foreground(hwnd)
    if _wait(in_front, sleep, 0.4):
        return True
    if nudge is not None:
        # Foreground lock: a fresh keyboard event from this process lifts it.
        nudge()
        _set_foreground(hwnd)
    return _wait(in_front, sleep, 0.6)


def set_state(window_id: int, action: str, sleep: Callable[[float], None]) -> str:
    """maximize / minimize / restore. Returns the resulting state."""
    _require_windows()
    user32 = _api()[2]
    hwnd = int(window_id)
    steps = {
        "maximize": [(_SW_MAXIMIZE, lambda: bool(user32.IsZoomed(hwnd)))],
        "minimize": [(_SW_MINIMIZE, lambda: bool(user32.IsIconic(hwnd)))],
        # A minimized window restores to its previous state, which may be
        # maximized; the second step takes it back to normal.
        "restore": [(_SW_RESTORE, lambda: not user32.IsIconic(hwnd)),
                    (_SW_RESTORE, lambda: not user32.IsZoomed(hwnd))],
    }[action]
    for cmd, done in steps:
        if not done():
            user32.ShowWindowAsync(hwnd, cmd)
            if not _wait(done, sleep):
                raise ActionError("PERMISSION_REQUIRED", _ELEVATED_HINT)
    return {"maximize": "maximized", "minimize": "minimized"}.get(action, "normal")


def move_resize(window_id: int, bounds, displays,
                sleep: Callable[[float], None]) -> tuple[int, int, int, int]:
    """Place the window's visible frame at ``bounds`` [x, y, width, height]
    (physical desktop pixels). Restores a maximized/minimized window first.
    Returns the bounds Windows applied (apps may enforce a minimum size)."""
    _require_windows()
    try:
        x, y, w, h = (float(v) for v in bounds)
    except (TypeError, ValueError):
        raise ValueError("bounds must be [x, y, width, height]")
    if not all(math.isfinite(v) for v in (x, y, w, h)):
        raise ValueError("bounds must be finite numbers")
    x, y, w, h = int(round(x)), int(round(y)), int(round(w)), int(round(h))
    if w < _MIN_SIZE or h < _MIN_SIZE:
        raise ValueError(f"width and height must be at least {_MIN_SIZE} pixels")
    # Keep the title bar reachable: the top strip must land on a display.
    if _overlap_display((x, y, x + w, y + min(h, 32)), displays) is None:
        raise ValueError("bounds would place the window's title bar off every display "
                         "(use list_displays geometry)")
    user32 = _api()[2]
    hwnd = int(window_id)
    if user32.IsIconic(hwnd) or user32.IsZoomed(hwnd):
        user32.ShowWindowAsync(hwnd, _SW_RESTORE)
        if not _wait(lambda: not user32.IsIconic(hwnd) and not user32.IsZoomed(hwnd), sleep):
            raise ActionError("PERMISSION_REQUIRED", _ELEVATED_HINT)
    before = _frame_rect(hwnd)
    outer = _window_rect(hwnd)
    if not before or not outer:
        raise ValueError("could not read the window's position")
    # SetWindowPos takes the outer rect, which includes invisible borders.
    dl, dt = before[0] - outer[0], before[1] - outer[1]
    dr, db = outer[2] - before[2], outer[3] - before[3]
    target = (x, y, x + w, y + h)
    user32.SetWindowPos(hwnd, None, x - dl, y - dt, w + dl + dr, h + dt + db,
                        _SWP_NOZORDER | _SWP_NOACTIVATE | _SWP_ASYNCWINDOWPOS)

    def close() -> bool:
        r = _frame_rect(hwnd)
        return bool(r) and all(abs(a - b) <= 2 for a, b in zip(r, target))
    _wait(close, sleep)
    after = _frame_rect(hwnd)
    if not after or (after == before and before != target):
        raise ActionError("PERMISSION_REQUIRED", _ELEVATED_HINT)
    return after[0], after[1], after[2] - after[0], after[3] - after[1]


# ---------------------------------------------------------------------------
# Input-readiness probes. Fail soft: None means "could not tell", and callers
# then proceed as before. Only a clear answer blocks an action.
# ---------------------------------------------------------------------------

def input_desktop_locked() -> Optional[bool]:
    """True when the lock screen or the UAC secure desktop owns input.

    A normal process cannot open the Winlogon desktop: OpenInputDesktop fails
    with access denied, or names a desktop other than "Default". Synthetic
    input and screenshots do not reach it (screenshots come back black).
    """
    if sys.platform != "win32":
        return None
    try:
        ctypes, wintypes, user32 = _api()[:3]
        handle = user32.OpenInputDesktop(0, False, _DESKTOP_READOBJECTS)
        if not handle:
            return True if ctypes.get_last_error() == _ERROR_ACCESS_DENIED else None
        try:
            buf = ctypes.create_unicode_buffer(256)
            needed = wintypes.DWORD()
            if not user32.GetUserObjectInformationW(handle, _UOI_NAME, buf,
                                                    ctypes.sizeof(buf), ctypes.byref(needed)):
                return None
            return buf.value.lower() != "default"
        finally:
            user32.CloseDesktop(handle)
    except Exception:
        logger.debug("input desktop probe failed", exc_info=True)
        return None


@functools.lru_cache(maxsize=1)
def _advapi():
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                          ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                             wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    return advapi32


def _elevated(process_handle) -> Optional[bool]:
    ctypes, wintypes, _, kernel32 = _api()[:4]
    advapi32 = _advapi()
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(process_handle, _TOKEN_QUERY, ctypes.byref(token)):
        return None
    try:
        value, size = wintypes.DWORD(), wintypes.DWORD()
        if not advapi32.GetTokenInformation(token, _TOKEN_ELEVATION, ctypes.byref(value),
                                            ctypes.sizeof(value), ctypes.byref(size)):
            return None
        return bool(value.value)
    finally:
        kernel32.CloseHandle(token)


def class_name(hwnd):
    return _text(_api()[2].GetClassNameW, hwnd, 256) if hwnd else ""


def owner_pid(hwnd):
    return _pid(hwnd) if hwnd else 0


def foreground(hwnd, *, return_by=None, expected=None, can_retry=None):
    """Our last input normally permits a direct, asynchronous handback."""
    if not hwnd:
        return False
    previous = foreground_window()
    if previous == hwnd:
        return True
    if return_by is None:
        _set_foreground(hwnd)
        return _wait(lambda: foreground_window() == hwnd, time.sleep, .2)
    if previous and previous != expected:
        return False
    direct = _api()[2].SetForegroundWindow(hwnd)
    if not direct and return_by - time.perf_counter() > .025:
        _set_foreground(hwnd, expected=previous)
    pending = False
    # Windows can accept activation while GetForegroundWindow still returns
    # NULL. Check until delivery, without reactivating over a user's choice.
    while (current := foreground_window()) != hwnd:
        remaining = return_by - time.perf_counter()
        if remaining <= 0:
            return False
        if not current:
            pending = True
        elif direct and pending and can_retry and can_retry(current) and foreground_window() == current:
            # A closing dialog can reactivate its owner *after* Windows
            # accepted our return (NULL -> owner). One direct retry only.
            direct = False
            previous = current
            _api()[2].SetForegroundWindow(hwnd)
        elif current != previous:
            return False
        time.sleep(min(.003, remaining))
    return True


def window_at(point) -> Optional[int]:
    """Root window under a physical desktop point, without requiring UIA/COM."""
    if sys.platform != "win32":
        return None
    _, wintypes, user32, *_ = _api()
    hwnd = user32.WindowFromPoint(wintypes.POINT(*point))
    return int(user32.GetAncestor(hwnd, 2) or hwnd) if hwnd else None


def foreground_window() -> Optional[int]:
    if sys.platform != "win32":
        return None
    hwnd = _api()[2].GetForegroundWindow()
    return int(hwnd) if hwnd else None


def related_window(target: int, other: Optional[int], displays) -> bool:
    """Same window/process or an owned popup (not the reverse ownership edge)."""
    if not other:
        return False
    if target == other:
        return True
    try:
        a, b = find_window(target, displays), find_window(other, displays)
        if a.pid and a.pid == b.pid:
            return True
    except ValueError:
        pass  # Owned popups need not appear in EnumWindows' visible app list.
    if sys.platform != "win32":
        return False
    user32 = _api()[2]
    if _pid(target) and _pid(target) == _pid(other):
        return True
    seen = set()
    while other and other not in seen:
        if other == target:
            return True
        seen.add(other)
        other = user32.GetWindow(other, 4)  # GW_OWNER
    return False


def is_shell_window(hwnd):
    return os.path.basename(_exe_path(_pid(hwnd))).casefold() == "explorer.exe"


def start_search_focused() -> bool:
    """Fail closed unless the focused shell host is Start/Search itself."""
    hwnd = foreground_window()
    if not hwnd:
        return False
    # Do not trust a window title (an arbitrary app can have a matching title).
    process = os.path.basename(_exe_path(_pid(hwnd))).lower()
    if process in {"startmenuexperiencehost.exe", "searchhost.exe", "searchapp.exe", "searchui.exe"}:
        return True
    if process == "explorer.exe":
        user32 = _api()[2]
        cls = _text(user32.GetClassNameW, hwnd, 256)
        if cls in {"DV2ControlHost", "ImmersiveLauncher", "SearchPane"}:
            return True
        # Some Windows builds host Start/Search as Explorer CoreWindows. Their
        # title is evidence only in combination with the trusted shell process/class.
        return cls == "Windows.UI.Core.CoreWindow" and _text(
            user32.GetWindowTextW, hwnd, 256).casefold() in {"start", "search"}
    return False


def occluders(win: WindowInfo, listed: list[WindowInfo]) -> list[int]:
    """Overlapping visible windows above win, in front-to-back EnumWindows order."""
    result = []
    if not win.bounds:
        return result
    x, y, w, h = win.bounds
    for other in listed:
        if other.id == win.id:
            break
        if other.bounds:
            ox, oy, ow, oh = other.bounds
            if max(x, ox) < min(x + w, ox + ow) and max(y, oy) < min(y + h, oy + oh):
                result.append(other.id)
    return result


def foreground_blocks_input() -> Optional[bool]:
    """True when the foreground window runs elevated and this process does not.

    Windows (UIPI) silently drops synthetic input into such a window, so the
    agent would type or click without effect. None when it cannot tell.
    """
    if sys.platform != "win32":
        return None
    try:
        hwnd = _api()[2].GetForegroundWindow()
    except Exception:
        logger.debug("foreground elevation probe failed", exc_info=True)
        return None
    return window_blocks_input(hwnd)


def window_blocks_input(hwnd) -> Optional[bool]:
    """True when ``hwnd`` runs elevated and this process does not: UIPI blocks
    both synthetic input and UI Automation into it. None when it cannot tell."""
    if sys.platform != "win32":
        return None
    try:
        kernel32 = _api()[3]
        if not hwnd:
            return None
        if _elevated(kernel32.GetCurrentProcess()):
            return False
        pid = _pid(hwnd)
        if not pid or pid == os.getpid():
            return False
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            return _elevated(handle)
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        logger.debug("window elevation probe failed", exc_info=True)
        return None
