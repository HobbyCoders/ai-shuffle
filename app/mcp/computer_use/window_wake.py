"""Briefly uncover a sleeping Chromium surface. No activation, move or topmost.

The restore path also runs standalone (stdlib only). A pipe closing without a
normal completion byte means the host exited while the window could be raised.
"""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import time
from ctypes import wintypes as w
from functools import lru_cache

_FLAGS = 0x13 | 0x200  # NOSIZE | NOMOVE | NOACTIVATE | NOOWNERZORDER


@lru_cache(1)
def _api():
    u = ctypes.WinDLL("user32")
    h = w.HWND
    u.GetWindowLongW.argtypes = [h, ctypes.c_int]
    u.GetWindowThreadProcessId.argtypes = [h, ctypes.POINTER(w.DWORD)]
    u.IsWindowVisible.argtypes = [h]
    u.SetWindowPos.argtypes = [h, h, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, w.UINT]
    return u


def _order(host):
    """Visible, non-topmost peers. Ignore the host's moving indicator layers."""
    u = _api()
    order = []

    @ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def add(hwnd, _):
        pid = w.DWORD()
        if u.IsWindowVisible(hwnd) and not u.GetWindowLongW(hwnd, -20) & 8:
            u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value and pid.value != host:
                order.append([hwnd, pid.value])
        return True

    if not u.EnumWindows(add, 0):
        return []
    return order


def _restore(host, original, index):
    current = _order(host)
    target = original[index]
    if current == original:
        return True
    if current != [target, *original[:index], *original[index+1:]]:
        return False  # user reordered windows, cover closed or handle reused
    above = original[index - 1][0]
    if _api().GetWindowLongW(above, -20) & 8:
        return False
    return bool(_api().SetWindowPos(target[0], above, 0, 0, 0, 0, _FLAGS))


def refresh(win, inputs, validate, *, duration=.350):
    """A short visibility pulse, not an input retry. Never wait for idle here."""
    from app.mcp.computer_use import background, safety, windows
    from app.mcp.computer_use.window_capture import possibly_stale
    from fluid.tools.child_env import scrub_child_env

    stamp = safety._physical
    if (not safety.hooks_ready() or time.monotonic() - stamp < background.QUIET
            or not possibly_stale(win) or getattr(sys, "frozen", False)):
        return False
    host = os.getpid()
    original = _order(host)
    target = [win.id, win.pid]
    if target not in original or original[0] == target:
        return False
    index = original.index(target)
    # Arm a one-shot cleanup process before raising. It never performs a
    # raise and checks the *entire* order before undoing this exact change.
    try:
        guard = subprocess.Popen([sys.executable, "-I", "-S", os.path.abspath(__file__)],
                                 stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 creationflags=subprocess.CREATE_NO_WINDOW, env=scrub_child_env())
    except OSError:
        return False
    try:
        guard.stdin.write(json.dumps([host, original, index]).encode() + b"\n")
        guard.stdin.flush()
        validate()
        front = windows.foreground_window()
        if _order(host) != original or safety._physical != stamp or guard.poll() is not None:
            return False
        inputs.check()
        try:
            if not _api().SetWindowPos(win.id, 0, 0, 0, 0, 0, _FLAGS):
                return False
            end = time.monotonic() + duration
            while time.monotonic() < end:
                if safety._physical != stamp or not safety.hooks_ready() or windows.foreground_window() != front:
                    return False
                inputs.sleep(.005)
            visible = not possibly_stale(win)
        finally:
            restored = _restore(host, original, index)
        return visible and restored
    finally:
        try:
            guard.stdin.write(b"done")
            guard.stdin.close()
        except OSError:
            pass
        guard.wait(timeout=2)


if __name__ == "__main__":
    state = json.loads(sys.stdin.buffer.readline())
    if not sys.stdin.buffer.read():
        _restore(*state)
