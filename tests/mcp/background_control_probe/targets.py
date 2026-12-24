"""Target apps for the probe, run as ``python targets.py win32|tk|cover DIR [offscreen]``.

Every target has the same controls and writes what happened to it to
DIR/state.json, so an effect is read from the app itself and never inferred
from a call that returned success. DIR/cmd.txt ("N|command|arg") drives resets.
"""

from __future__ import annotations

import ctypes
import json
import os
import sys
from ctypes import wintypes as wt
from pathlib import Path

DIR = Path(sys.argv[2])
OFFSCREEN = "offscreen" in sys.argv[3:]
S: dict = {"presses": 0, "saves": 0, "downs": 0, "ups": 0, "moves": 0, "wheels": 0, "rclicks": 0,
           "picks": 0, "keys": 0, "ack": 0, "color": "c81e64"}
_last = [""]


def save() -> None:
    text = json.dumps(S)
    if text == _last[0]:
        return
    try:
        (DIR / "state.json").write_text(text, encoding="utf-8")
        _last[0] = text
    except OSError:
        pass


def next_cmd():
    try:
        n, cmd, arg = (DIR / "cmd.txt").read_text(encoding="utf-8").split("|")
        if int(n) <= S["ack"]:
            return None
    except (OSError, ValueError):
        return None
    S["ack"] = int(n)
    return cmd, arg


def win32_app() -> None:
    sys.path.insert(0, str(Path(__file__).parent))
    import native as n
    u = n.user32
    WNDPROC = ctypes.WINFUNCTYPE(n.LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

    class WNDCLASS(ctypes.Structure):
        _fields_ = [("style", wt.UINT), ("proc", WNDPROC), ("a", ctypes.c_int), ("b", ctypes.c_int),
                    ("inst", wt.HANDLE), ("icon", wt.HANDLE), ("cursor", wt.HANDLE),
                    ("bg", wt.HANDLE), ("menu", wt.LPCWSTR), ("name", wt.LPCWSTR)]

    class ACCEL(ctypes.Structure):
        _fields_ = [("virt", ctypes.c_ubyte), ("key", wt.WORD), ("cmd", wt.WORD)]

    class PAINT(ctypes.Structure):
        _fields_ = [("hdc", wt.HDC), ("erase", wt.BOOL), ("rc", wt.RECT), ("r", wt.BOOL),
                    ("i", wt.BOOL), ("res", ctypes.c_ubyte * 32)]
    u.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    u.DefWindowProcW.restype = n.LRESULT
    u.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int,
                                  ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, wt.HANDLE,
                                  wt.HANDLE, ctypes.c_void_p]
    u.CreateWindowExW.restype = wt.HWND
    u.SetTimer.argtypes = [wt.HWND, ctypes.c_size_t, wt.UINT, ctypes.c_void_p]
    u.CreatePopupMenu.restype = wt.HANDLE
    u.AppendMenuW.argtypes = [wt.HANDLE, wt.UINT, ctypes.c_size_t, wt.LPCWSTR]
    u.TrackPopupMenu.argtypes = [wt.HANDLE, wt.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                 wt.HWND, ctypes.c_void_p]
    u.CreateAcceleratorTableW.argtypes = [ctypes.c_void_p, ctypes.c_int]
    u.CreateAcceleratorTableW.restype = wt.HANDLE
    u.TranslateAcceleratorW.argtypes = [wt.HWND, wt.HANDLE, ctypes.c_void_p]
    u.BeginPaint.argtypes = [wt.HWND, ctypes.c_void_p]
    u.BeginPaint.restype = wt.HDC
    u.EndPaint.argtypes = [wt.HWND, ctypes.c_void_p]
    u.FillRect.argtypes = [wt.HDC, ctypes.c_void_p, wt.HANDLE]
    u.InvalidateRect.argtypes = [wt.HWND, ctypes.c_void_p, wt.BOOL]
    u.SetWindowTextW.argtypes = [wt.HWND, wt.LPCWSTR]
    u.SetCapture.argtypes = [wt.HWND]
    n.gdi32.CreateSolidBrush.restype = wt.HANDLE
    ctl: dict[str, int] = {}

    def canvas_proc(h, msg, wp, lp):
        x, y = ctypes.c_short(lp & 0xFFFF).value, ctypes.c_short((lp >> 16) & 0xFFFF).value
        if msg == n.WM_LBUTTONDOWN:
            S["downs"] += 1
            S["down_at"] = [x, y]
            u.SetCapture(h)
        elif msg == n.WM_MOUSEMOVE and wp & 1:
            S["moves"] += 1
        elif msg == n.WM_LBUTTONUP:
            S["ups"] += 1
            S["up_at"] = [x, y]
            u.ReleaseCapture()
        elif msg == n.WM_MOUSEWHEEL:
            S["wheels"] += 1
        elif msg == 0x0F:
            ps = PAINT()
            dc = u.BeginPaint(h, ctypes.byref(ps))
            c = S["color"]
            brush = n.gdi32.CreateSolidBrush(int(c[4:6] + c[2:4] + c[0:2], 16))
            u.FillRect(dc, ctypes.byref(ps.rc), brush)
            n.gdi32.DeleteObject(brush)
            u.EndPaint(h, ctypes.byref(ps))
            return 0
        elif msg == n.WM_CONTEXTMENU:
            S["rclicks"] += 1
            save()
            menu = u.CreatePopupMenu()
            u.AppendMenuW(menu, 0, 77, "Ctx item")
            r = n.rect(h)
            u.TrackPopupMenu(menu, 0, r[0] + 40, r[1] + 40, 0, u.GetAncestor(h, 2), None)
            return 0
        else:
            return u.DefWindowProcW(h, msg, wp, lp)
        save()
        return u.DefWindowProcW(h, msg, wp, lp) if msg == n.WM_RBUTTONUP else 0

    def tick(h):
        cmd = next_cmd()
        if cmd:
            if cmd[0] == "reset":
                u.SetWindowTextW(ctl["a"], "")
                u.SetWindowTextW(ctl["b"], "")
                n.send(ctl["list"], 0x197, 0)  # LB_SETTOPINDEX
            elif cmd[0] == "color":
                S["color"] = cmd[1]
                u.InvalidateRect(ctl["canvas"], None, True)
        S["a"], S["b"] = n.text(ctl["a"]), n.text(ctl["b"])
        start, end = wt.DWORD(), wt.DWORD()
        u.SendMessageW(ctl["a"], 0xB0, ctypes.byref(start), ctypes.byref(end))
        S["sel"] = end.value - start.value
        S["scroll"] = n.send(ctl["list"], 0x18E)
        S["tick"] = bool(n.send(ctl["check"], 0xF0))
        S["rects"] = {k: n.rect(v) for k, v in ctl.items()}
        save()

    def main_proc(h, msg, wp, lp):
        if msg == 0x113:
            tick(h)
            return 0
        if msg == 0x111:
            ident, code = wp & 0xFFFF, wp >> 16 & 0xFFFF
            if ident == 900:
                S["saves"] += 1
            elif ident == 77:
                S["picks"] += 1
            elif ident == 3 and code == 0:
                S["presses"] += 1
            save()
            return 0
        if msg == 0x02:
            u.PostQuitMessage(0)
            return 0
        return u.DefWindowProcW(h, msg, wp, lp)
    procs = WNDPROC(main_proc), WNDPROC(canvas_proc)
    for proc, name in zip(procs, ("BgProbeMain", "BgProbeCanvas")):
        u.RegisterClassW(ctypes.byref(WNDCLASS(0, proc, 0, 0, None, None, None, 16, None, name)))
    x, y = (-4000, -4000) if OFFSCREEN else (30, 10)
    top = u.CreateWindowExW(0x08000000 if OFFSCREEN else 0, "BgProbeMain", "BGPROBE win32",
                            0x00CF0000, x, y, 720, 620, None, None, None, None)
    child = 0x50000000
    for key, wcls, label, style, ident, box in (
            ("a", "EDIT", "", 0x00810080, 1, (20, 20, 250, 26)),
            ("b", "EDIT", "", 0x00810080, 2, (20, 60, 250, 26)),
            ("button", "BUTTON", "Press", 0x10000, 3, (300, 20, 100, 30)),
            ("check", "BUTTON", "Tick", 0x10003, 4, (300, 60, 100, 24)),
            ("list", "LISTBOX", "", 0x00A10000, 5, (20, 100, 250, 150)),
            ("canvas", "BgProbeCanvas", "", 0, 6, (300, 100, 300, 250))):
        ctl[key] = u.CreateWindowExW(0, wcls, label, child | style, *box, top, ident, None, None)
    for i in range(100):
        ctypes.WinDLL("user32").SendMessageW(wt.HWND(ctl["list"]), 0x180, 0, f"Row {i}")
    S["hwnd"] = int(top)
    acc = u.CreateAcceleratorTableW(ctypes.byref(ACCEL(0x1 | 0x8, 0x53, 900)), 1)
    u.SetTimer(top, 1, 10, None)
    u.ShowWindow(top, 4 if OFFSCREEN else 5)
    if not OFFSCREEN:
        u.SetFocus(ctl["a"])
    msg = wt.MSG()
    while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        if u.TranslateAcceleratorW(top, acc, ctypes.byref(msg)):
            continue
        u.TranslateMessage(ctypes.byref(msg))
        u.DispatchMessageW(ctypes.byref(msg))


def tk_app(cover: bool) -> None:
    import tkinter as tk
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
    root = tk.Tk()
    root.title("BGPROBE cover" if cover else "BGPROBE tk")
    if cover:
        # Fully covers the target. Records any input that lands here by mistake.
        root.geometry("830x700+0+0")
        root.configure(bg="#10b030")
        entry = tk.Entry(root)
        entry.place(x=5, y=660, width=300)
        entry.focus_set()

        def bump(key):
            S[key] += 1
        root.bind_all("<Key>", lambda e: bump("keys"))
        root.bind_all("<ButtonPress>", lambda e: bump("downs"))
        root.bind_all("<MouseWheel>", lambda e: bump("wheels"))

        def tick():
            S["hwnd"] = int(root.wm_frame(), 16)
            S["a"] = entry.get()
            S["entry_focus"] = root.focus_get() is entry
            cmd = next_cmd()
            if cmd and cmd[0] == "reset":
                entry.delete(0, "end")
            elif cmd and cmd[0] == "lock":
                # What Windows does by itself while a person works in a window:
                # other processes may not take the foreground.
                S["locked"] = bool(ctypes.windll.user32.LockSetForegroundWindow(1))
            save()
            root.after(10, tick)
        root.after(50, tick)
        root.mainloop()
        return
    root.geometry("720x620+-4000+-4000" if OFFSCREEN else "704x580+30+10")
    a, b = tk.Entry(root), tk.Entry(root)
    a.place(x=20, y=20, width=250, height=26)
    b.place(x=20, y=60, width=250, height=26)

    def press():
        S["presses"] += 1
    button = tk.Button(root, text="Press", command=press)
    button.place(x=300, y=20, width=100, height=30)
    ticked = tk.BooleanVar()
    check = tk.Checkbutton(root, text="Tick", variable=ticked)
    check.place(x=300, y=60, width=100, height=24)
    lst = tk.Listbox(root)
    lst.place(x=20, y=100, width=250, height=150)
    for i in range(100):
        lst.insert("end", f"Row {i}")
    canvas = tk.Canvas(root, bg="#" + S["color"], highlightthickness=0)
    canvas.place(x=300, y=100, width=300, height=250)
    menu = tk.Menu(root, tearoff=0)

    def pick():
        S["picks"] += 1
    menu.add_command(label="Ctx item", command=pick)

    def down(e):
        S["downs"] += 1
        S["down_at"] = [e.x, e.y]

    def move(_):
        S["moves"] += 1

    def up(e):
        S["ups"] += 1
        S["up_at"] = [e.x, e.y]

    def right(e):
        S["rclicks"] += 1
        save()
        menu.tk_popup(canvas.winfo_rootx() + 40, canvas.winfo_rooty() + 40)

    def ctrl_s(_):
        S["saves"] += 1

    def wheel(_):
        S["wheels"] += 1
    canvas.bind("<ButtonPress-1>", down)
    canvas.bind("<B1-Motion>", move)
    canvas.bind("<ButtonRelease-1>", up)
    canvas.bind("<ButtonRelease-3>", right)
    canvas.bind("<MouseWheel>", wheel)
    root.bind_all("<Control-s>", ctrl_s)
    a.focus_set()
    parts = {"a": a, "b": b, "button": button, "check": check, "list": lst, "canvas": canvas}

    def tick():
        cmd = next_cmd()
        if cmd and cmd[0] == "reset":
            a.delete(0, "end")
            b.delete(0, "end")
            lst.yview_moveto(0)
        elif cmd and cmd[0] == "color":
            S["color"] = cmd[1]
            canvas.configure(bg="#" + cmd[1])
        S["a"], S["b"], S["tick"] = a.get(), b.get(), ticked.get()
        S["sel"] = (a.index("sel.last") - a.index("sel.first")) if a.selection_present() else 0
        S["scroll"] = lst.nearest(0)
        S["hwnd"] = int(root.wm_frame(), 16)
        S["rects"] = {k: [w.winfo_rootx(), w.winfo_rooty(), w.winfo_rootx() + w.winfo_width(),
                          w.winfo_rooty() + w.winfo_height()] for k, w in parts.items()}
        save()
        root.after(10, tick)
    root.after(50, tick)
    root.mainloop()


if __name__ == "__main__":
    kind = sys.argv[1]
    if kind == "win32":
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        win32_app()
    else:
        tk_app(cover=kind == "cover")
    os._exit(0)
