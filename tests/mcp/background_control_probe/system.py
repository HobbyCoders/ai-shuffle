"""App-independent measurements: borrowing real input, telling injected input
apart, touch/pen injection, and an overlay that sits just above its target."""

from __future__ import annotations

import ctypes
import statistics
import subprocess
import time
from ctypes import wintypes as wt
from pathlib import Path

from tests.mcp.background_control_probe import native as n


def _log(*parts):
    from tests.mcp.background_control_probe.run import log
    log(*parts)


def run(bench, uia) -> None:
    for part in (borrowing, idle, touch, overlay):
        try:
            part(bench, uia)
        except Exception:  # noqa: BLE001 - keep the other measurements
            import traceback
            _log("PART FAILED", part.__name__, traceback.format_exc()[-1200:])


def _set_fg(method: str, hwnd: int) -> None:
    me, other = n.kernel32.GetCurrentThreadId(), n.tid_of(n.fg())
    if method == "plain":
        n.user32.SetForegroundWindow(hwnd)
    elif method == "attach":
        ok = n.user32.AttachThreadInput(me, other, True)
        n.user32.BringWindowToTop(hwnd)
        n.user32.SetForegroundWindow(hwnd)
        if ok:
            n.user32.AttachThreadInput(me, other, False)


def borrowing(bench, _uia, rounds: int = 25) -> None:
    app, cover = bench.app, bench.cover
    timeout = wt.DWORD()
    n.user32.SystemParametersInfoW(0x2000, 0, ctypes.byref(timeout), 0)
    _log("foreground lock timeout", timeout.value)
    for method, locked in (("plain", False), ("attach", False), ("plain", True), ("attach", True)):
        took, gave = [], []
        for _ in range(rounds):
            bench.cover_up()
            # The person's last input went to the covering window.
            n.real_click((400, 680))
            time.sleep(0.05)
            if locked:
                cover.cmd("lock")
            t0 = time.perf_counter()
            _set_fg(method, app.hwnd)
            t = time.perf_counter()
            while n.fg() != app.hwnd and time.perf_counter() - t < 0.3:
                time.sleep(0.001)
            took.append((n.fg() == app.hwnd, (time.perf_counter() - t0) * 1000))
            n.force_foreground(app.hwnd)
            t0 = time.perf_counter()
            _set_fg(method, cover.hwnd)
            t = time.perf_counter()
            while n.fg() != cover.hwnd and time.perf_counter() - t < 0.3:
                time.sleep(0.001)
            gave.append((n.fg() == cover.hwnd, (time.perf_counter() - t0) * 1000))
        for name, got in (("take", took), ("give back", gave)):
            _log(f"foreground {name} [{method}, locked={locked}]: {sum(ok for ok, _ in got)}/{rounds}, median "
                 f"{statistics.median(ms for _, ms in got):.1f} ms, max {max(ms for _, ms in got):.0f} ms")

    # How soon may the foreground go back after SendInput returns?
    button, field = (bench.app.rects()[k] for k in ("button", "a"))
    from tests.mcp.background_control_probe.run import mid
    for what in ("click", "type"):
        for settle in (0.0, 0.01, 0.03):
            hit = lost = restored = focus_kept = 0
            times = []
            for i in range(rounds):
                bench.cover_up()
                app.cmd("reset")
                cover.cmd("reset")
                s0, c0 = app.state(), cover.state()
                fg0, p0 = n.fg(), n.cursor()
                t0 = time.perf_counter()
                _set_fg("attach", app.hwnd)
                t = time.perf_counter()
                while n.fg() != app.hwnd and time.perf_counter() - t < 0.3:
                    time.sleep(0.0005)
                if what == "click":
                    n.real_click(mid(button))
                else:
                    n.real_click(mid(field))
                    n.real_type("0123456789")
                if settle:
                    time.sleep(settle)
                _set_fg("attach", fg0)
                n.user32.SetCursorPos(*p0)
                t = time.perf_counter()
                while n.fg() != fg0 and time.perf_counter() - t < 0.3:
                    time.sleep(0.0005)
                times.append((time.perf_counter() - t0) * 1000)
                restored += n.fg() == fg0 and n.cursor() == p0
                time.sleep(0.12)
                s1, c1 = app.state(), cover.state()
                hit += (s1["presses"] == s0["presses"] + 1 if what == "click"
                        else s1["a"] == "0123456789")
                lost += (c1["keys"], c1["downs"]) != (c0["keys"], c0["downs"])
                focus_kept += bool(c1.get("entry_focus"))
            _log(f"borrow {what}, give back {settle * 1000:.0f} ms after SendInput: worked {hit}/{rounds}, "
                 f"input leaked to the person's window {lost}, restored {restored}/{rounds}, "
                 f"their field still focused {focus_kept}/{rounds}, disruption median "
                 f"{statistics.median(times):.0f} ms max {max(times):.0f} ms")


def idle(bench, uia) -> None:
    app = bench.app
    from tests.mcp.background_control_probe.run import borrow, mid, post_click
    bench.cover_up()
    button = mid(app.rects()["button"])
    child = n.child_at(app.hwnd, button)

    def invoke():
        uia.pattern(uia.at(app.hwnd, button, 30031), 10000, "IUIAutomationInvokePattern").Invoke()
    for name, act in (
            ("SendInput move", lambda: n._send(n.abs_move(940, 700))),
            ("SendInput click", lambda: n.real_click((400, 680))),
            ("SendInput key", lambda: (n.key(0x7E), n.key(0x7E, up=True))),
            ("SetCursorPos", lambda: n.user32.SetCursorPos(930, 690)),
            ("PostMessage click", lambda: post_click(child, button)),
            ("UIA Invoke", invoke),
            ("borrowed click", lambda: borrow(bench, lambda: n.real_click(button)))):
        time.sleep(0.4)
        tick, mark = n.last_input_tick(), bench.obs.mark()
        act()
        time.sleep(0.15)
        mouse = [(hex(m), hex(f), hex(e)) for _, m, f, e in bench.obs.mouse[mark[1]:]][:4]
        keys = [(hex(m), hex(f), hex(e)) for _, m, f, e in bench.obs.keys[mark[2]:]][:4]
        _log(f"idle clock: {name}: GetLastInputInfo advanced {n.last_input_tick() != tick}; "
             f"hook saw mouse {mouse} keys {keys} (msg, flags, extraInfo)")
    # pynput is what the product sends with: is its input flagged and tagged?
    from pynput.keyboard import Controller as Keys, Key
    from pynput.mouse import Button, Controller
    bench.cover_up()
    mouse = Controller()
    for name, act in (("position =", lambda: setattr(mouse, "position", (400, 680))),
                      ("click", lambda: mouse.click(Button.left)),
                      ("key", lambda: Keys().tap(Key.f15))):
        tick, mark = n.last_input_tick(), bench.obs.mark()
        act()
        time.sleep(0.15)
        got = bench.obs.mouse[mark[1]:] + bench.obs.keys[mark[2]:]
        _log(f"pynput {name}: idle clock advanced {n.last_input_tick() != tick}, hook saw",
             [(hex(m), hex(f), hex(e)) for _, m, f, e in got])


class _PointerInfo(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("id", wt.UINT), ("frame", wt.UINT), ("flags", wt.UINT),
                ("source", wt.HANDLE), ("target", wt.HWND), ("pt", wt.POINT), ("himetric", wt.POINT),
                ("raw", wt.POINT), ("rawhimetric", wt.POINT), ("time", wt.DWORD),
                ("history", wt.UINT), ("data", ctypes.c_int32), ("keys", wt.DWORD),
                ("perf", ctypes.c_uint64), ("change", ctypes.c_int)]


class _TouchInfo(ctypes.Structure):
    _fields_ = [("info", _PointerInfo), ("flags", wt.UINT), ("mask", wt.UINT), ("contact", wt.RECT),
                ("rawcontact", wt.RECT), ("orientation", wt.UINT), ("pressure", wt.UINT)]


class _PenInfo(ctypes.Structure):
    _fields_ = [("info", _PointerInfo), ("flags", wt.UINT), ("mask", wt.UINT), ("pressure", wt.UINT),
                ("rotation", wt.UINT), ("tiltx", ctypes.c_int32), ("tilty", ctypes.c_int32)]


class _TypeInfo(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("touch", _TouchInfo), ("pen", _PenInfo)]
    _fields_ = [("type", wt.DWORD), ("u", _U)]


def touch(bench, _uia) -> None:
    """Synthetic touch and pen on a target that is uncovered but not in front."""
    from tests.mcp.background_control_probe.run import mid
    app, cover = bench.app, bench.cover
    u = n.user32
    u.CreateSyntheticPointerDevice.argtypes = [wt.DWORD, wt.ULONG, wt.DWORD]
    u.CreateSyntheticPointerDevice.restype = wt.HANDLE
    u.InjectSyntheticPointerInput.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.UINT]
    pt = mid(app.rects()["button"])
    for name, kind in (("touch", 2), ("pen", 3)):
        for covered in (True, False):
            bench.cover_up()
            if not covered:  # slide the cover off the button; it stays in front
                u.SetWindowPos(cover.hwnd, 0, 460, 0, 0, 0, 0x1 | 0x4 | 0x10)
                time.sleep(0.15)
            device = u.CreateSyntheticPointerDevice(kind, 1, 1)
            if not device:
                _log(f"{name}: no synthetic device, error {ctypes.get_last_error()}")
                continue
            s0, c0, p0 = app.state(), cover.state(), n.cursor()
            sent = []
            for flags in (0x2 | 0x4 | 0x10000, 0x2 | 0x4 | 0x20000, 0x40000):
                ti = _TypeInfo(type=kind)
                info = _PointerInfo(type=kind, id=0, flags=flags, pt=wt.POINT(*pt))
                if kind == 2:
                    ti.u.touch = _TouchInfo(info=info, mask=0x1 | 0x4, pressure=512,
                                            contact=wt.RECT(pt[0] - 2, pt[1] - 2, pt[0] + 2, pt[1] + 2))
                else:
                    ti.u.pen = _PenInfo(info=info, mask=0x1, pressure=512)
                sent.append(bool(u.InjectSyntheticPointerInput(device, ctypes.byref(ti), 1)))
                time.sleep(0.03)
            err = ctypes.get_last_error()
            time.sleep(0.4)
            s1, c1 = app.state(), cover.state()
            _log(f"{name} injection, target {'covered' if covered else 'visible but not in front'}: "
                 f"accepted {sent} (last error {err}), button pressed {s1['presses'] > s0['presses']}, "
                 f"landed on cover {c1['downs'] > c0['downs']}, pointer moved {n.cursor() != p0}, "
                 f"foreground changed {n.fg() != cover.hwnd}")
            u.DestroySyntheticPointerDevice.argtypes = [wt.HANDLE]
            u.DestroySyntheticPointerDevice(device)
            u.SetWindowPos(cover.hwnd, 0, 0, 0, 0, 0, 0x1 | 0x4 | 0x10)


def _order(*wanted) -> list[str]:
    names = dict(wanted)
    return [names[h] for h in n.top_windows() if h in names]


def overlay(bench, _uia) -> None:
    """The product's protected overlay window placed directly above the target."""
    import tkinter as tk
    from app.mcp.computer_use import overlay as product
    from tests.mcp.background_control_probe.run import colour_at, mid, near
    app, cover = bench.app, bench.cover
    bench.cover_up()
    root = tk.Tk()
    root.withdraw()
    root.overrideredirect(True)
    root.configure(bg="#ff00ff")
    root.update_idletasks()
    x, y, *_ = app.rects()["canvas"]
    root.geometry(f"60x60+{x + 120}+{y + 95}")
    mark = bench.obs.mark()
    root.deiconify()
    root.update()
    hwnd = product._protect(root)
    names = ((app.hwnd, "target"), (cover.hwnd, "cover"), (hwnd, "overlay"))
    flags = 0x1 | 0x2 | 0x10 | 0x40  # no size, no move, no activate, show

    def above_target():
        before = n.user32.GetWindow(app.hwnd, 3)  # GW_HWNDPREV
        if before == hwnd:
            return
        n.user32.SetWindowPos(hwnd, before or 0, 0, 0, 0, 0, flags)
    n.user32.SetWindowPos(hwnd, -2, 0, 0, 0, 0, flags)  # not topmost
    t0 = time.perf_counter()
    above_target()
    place = (time.perf_counter() - t0) * 1000
    root.update()
    time.sleep(0.2)
    _log("overlay placed above a covered target: order", _order(*names), f"{place:.2f} ms",
         "| foreground events", len(bench.obs.foreground) - mark[0],
         "| hidden under cover:", n.root_at((x + 150, y + 125)) == cover.hwnd)
    n.force_foreground(app.hwnd)
    time.sleep(0.2)
    root.update()
    _log("target raised without re-placing the overlay:", _order(*names))
    above_target()
    root.update()
    _log("after re-placing:", _order(*names), "| target still in front:", n.fg() == app.hwnd)
    import mss
    from PIL import Image
    time.sleep(0.2)
    with mss.mss() as sct:
        g = sct.grab({"left": x + 145, "top": y + 120, "width": 4, "height": 4})
    _log("BitBlt screen grab through the overlay sees", Image.frombytes("RGB", g.size, g.rgb).getpixel((1, 1)),
         "(overlay is ff00ff, excluded from capture)")
    img, origin = n.print_window(app.hwnd, 2)
    _log("PrintWindow of target sees overlay:", near(colour_at(img, origin, mid((x + 120, y + 95, x + 180, y + 155))), "ff00ff"))
    # Owned by the target: Windows then keeps it above the target by itself.
    ctypes.set_last_error(0)
    n.user32.SetWindowLongPtrW(hwnd, -8, app.hwnd)
    _log("owner set to the target, error", ctypes.get_last_error())
    bench.cover_up()
    root.update()
    _log("owned, cover raised:", _order(*names))
    n.force_foreground(app.hwnd)
    time.sleep(0.2)
    root.update()
    _log("owned, target raised, no re-placing:", _order(*names))
    n.user32.ShowWindow(app.hwnd, 6)
    time.sleep(0.4)
    _log("owned, target minimised: overlay visible", bool(n.user32.IsWindowVisible(hwnd)))
    img, origin = n.print_window(app.hwnd, 2)
    _log("PrintWindow of a minimised window gives", img.size, "colours", len(img.getcolors(1 << 24) or []))
    n.user32.ShowWindow(app.hwnd, 4)
    time.sleep(0.4)
    n.user32.SetWindowLongPtrW(hwnd, -8, 0)
    root.destroy()


def uwp(work: Path) -> None:
    """A shipped UWP/XAML app (Settings). It reports no state of its own, so the
    search box is read back through UI Automation by a separate call."""
    from tests.mcp.background_control_probe import run as r
    from tests.mcp.background_control_probe import wgc
    bench = r.Bench("uwp", work)
    uia = r.Uia()  # before Windows.Graphics.Capture, which picks another COM mode
    before = set(n.top_windows())
    subprocess.run(["cmd", "/c", "start", "ms-settings:"], check=False)

    def find():
        return next((h for h in n.top_windows() if h not in before and n.user32.IsWindowVisible(h)
                     and n.cls(h) in ("ApplicationFrameWindow", "WinUIDesktopWin32WindowClass")
                     and n.text(h)), 0)
    r.wait(find, 20)
    top = find()
    if not top:
        _log("NOT MEASURED: no UWP window. Visible:", [(n.cls(h), n.text(h)) for h in n.top_windows()
                                                       if n.user32.IsWindowVisible(h)])
        return
    time.sleep(8)
    n.user32.SetWindowPos(top, 0, 20, 10, 780, 640, 0x10)
    n.force_foreground(top)
    time.sleep(1)
    _log("uwp window", n.cls(top), n.text(top), "children", [n.cls(h) for h in n.children(top)])
    import mss
    from PIL import Image, ImageChops, ImageStat
    with mss.mss() as sct:
        g = sct.grab(sct.monitors[1])
    ref = Image.frombytes("RGB", g.size, g.rgb)
    bench.cover_up()
    time.sleep(1)
    box = (200, 150, 700, 600)

    def one_shot():
        c = wgc.Capture(top)
        try:
            got = c.grab()
            if got is None:
                raise RuntimeError("no frame in 1 s")
            return got[0], n.frame_rect(top)[:2]
        finally:
            c.close()
    for name, shoot in (("PrintWindow(0)", lambda: n.print_window(top, 0)),
                        ("PrintWindow(2)", lambda: n.print_window(top, 2)),
                        ("BitBlt(windowDC)", lambda: n.blt_window(top)), ("WGC one-shot", one_shot)):
        try:
            t0 = time.perf_counter()
            img, o = shoot()
            ms = (time.perf_counter() - t0) * 1000
            crop = img.crop((box[0] - o[0], box[1] - o[1], box[2] - o[0], box[3] - o[1]))
            diff = sum(ImageStat.Stat(ImageChops.difference(crop, ref.crop(box))).mean) / 3
            hist = crop.convert("L").histogram()
            _log(f"uwp capture {name}: {ms:.0f} ms, difference from the screen {diff:.2f}, black "
                 f"{100 * hist[0] / (crop.width * crop.height):.0f}%")
        except Exception as exc:  # noqa: BLE001
            _log(f"uwp capture {name}: {exc!r}")
    t0 = time.perf_counter()
    flat = uia.snapshot(top)
    _log(f"uwp tree {len(flat)} elements in {(time.perf_counter() - t0) * 1000:.0f} ms")
    from collections import Counter
    _log("uwp types", dict(Counter(el.CachedControlType for el, *_ in flat)))
    _log("uwp interactive", [uia.name(el) for el, *_ in flat
                             if el.GetCachedPropertyValue(30031) or el.GetCachedPropertyValue(30036)][:40])
    opener = next((el for el, *_ in flat if el.CachedName == "Expand search box"), None)
    if opener:
        uia.pattern(opener, 10000, "IUIAutomationInvokePattern").Invoke()
        time.sleep(1)
        flat = uia.snapshot(top)
        _log("uwp search box opened, foreground kept", n.fg() == bench.cover.hwnd)
    edits = [(el, rc) for el, rc, *_ in flat if el.CachedControlType == 50004]
    items = [(el, rc) for el, rc, *_ in flat if el.CachedControlType == 50007 and el.CachedName]
    _log("uwp edits", [el.CachedName for el, _ in edits], "items", [el.CachedName for el, _ in items][:12])

    def state():
        out = {"presses": 0, "a": "", "names": ""}
        try:
            now = uia.snapshot(top)
            e = next((x for x, *_ in now if x.CachedControlType == 50004), None)
            out["a"] = e.GetCachedPropertyValue(30045) if e else ""
            out["names"] = "|".join(x.CachedName or "" for x, *_ in now)[:4000]
        except Exception as exc:  # noqa: BLE001
            out["error"] = repr(exc)
        return out

    class App:
        hwnd = top
        def state(self):
            return state()

        def cmd(self, *_):
            return True
    bench.app = App()
    core = next((h for h in n.children(top) if n.cls(h) == "Windows.UI.Core.CoreWindow"), top)
    if edits:
        el, rc = edits[0]
        p = r.mid(rc)

        def clear():
            uia.pattern(el, 10002, "IUIAutomationValuePattern").SetValue("")
            time.sleep(0.2)
        typed = r.eq("a", "display")
        for method, act in (
                ("uia ValuePattern", lambda: uia.pattern(el, 10002, "IUIAutomationValuePattern").SetValue("display")),
                ("WM_CHAR to CoreWindow", lambda: r.post_text(core, "display")),
                ("posted click + WM_CHAR to CoreWindow",
                 lambda: (r.post_click(core, p), time.sleep(0.2), r.post_text(core, "display"))),
                ("BORROWED SendInput", lambda: r.borrow(bench, lambda: (n.real_click(p), time.sleep(0.1),
                                                                         n.real_type("display")), 0.1))):
            try:
                clear()
            except Exception as exc:  # noqa: BLE001
                _log("clear failed", repr(exc))
            bench.cell("type", method, act, typed, timeout=2)
        try:
            clear()
        except Exception:  # noqa: BLE001
            pass
    def changed(a, b):
        return bool(b["names"]) and a["names"] != b["names"]
    for i, (method, act) in enumerate((
            ("posted click to CoreWindow", lambda rc: r.post_click(core, r.mid(rc))),
            ("uia Select/Invoke", lambda rc: _activate(uia, top, r.mid(rc))),
            ("BORROWED SendInput", lambda rc: r.borrow(bench, lambda: n.real_click(r.mid(rc)), 0.1)))):
        now = [(el.CachedName, rc) for el, rc, *_ in uia.snapshot(top)
               if el.CachedName and rc[2] > rc[0] and 60 < rc[1] < 600 and rc[3] - rc[1] < 120
               and (el.GetCachedPropertyValue(30031) or el.GetCachedPropertyValue(30036))]
        if len(now) < 2:
            _log("uwp: too few list items to click", now)
            break
        name, rc = now[1 + i if len(now) > 1 + i else 1]
        bench.cell("click list item", method, lambda: act(rc), changed, timeout=3, note=name[:40])
        time.sleep(1)
    subprocess.run(["taskkill", "/F", "/IM", "SystemSettings.exe"], capture_output=True)
    bench.cover.stop()


def _activate(uia, top, pt):
    for prop, pid, iface, verb in ((30036, 10010, "IUIAutomationSelectionItemPattern", "Select"),
                                   (30031, 10000, "IUIAutomationInvokePattern", "Invoke")):
        try:
            el = uia.at(top, pt, prop)
        except LookupError:
            continue
        getattr(uia.pattern(el, pid, iface), verb)()
        return f"{verb} on {uia.name(el)}"
    raise LookupError("no pattern")
