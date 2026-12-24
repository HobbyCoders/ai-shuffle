"""Measure which ways of driving an app work while it is covered and not in front.

``python -m tests.mcp.background_control_probe.run <kind> <workdir>`` where kind
is win32, winforms, wpf, tk, chrome, edge, electron, winui, uwp or system. Prints one ``PROBE`` row
per measured cell. It moves the pointer and takes the foreground, so it refuses to
run anywhere but a disposable GitHub runner.
"""

from __future__ import annotations

import ctypes
import http.server
import json
import os
import queue
import shutil
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

from tests.mcp.background_control_probe import native as n

HERE = Path(__file__).parent
CSC = r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
WPF = r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\WPF"
PARK = (950, 720)
TYPED = "Probe \u00e9\u20ac 42"
T0 = time.time()


def log(*parts) -> None:
    print(f"[{time.time() - T0:6.1f}]", *parts, flush=True)


# --- target apps --------------------------------------------------------------

class FileApp:
    """A target that talks through state.json and cmd.txt."""

    def __init__(self, argv, folder: Path, env=None):
        folder.mkdir(parents=True, exist_ok=True)
        self.dir, self.count = folder, 0
        self.proc = subprocess.Popen(argv, env=env, stdout=subprocess.DEVNULL,
                                     stderr=open(folder / "stderr.txt", "wb"))

    def state(self) -> dict:
        for _ in range(50):
            try:
                return json.loads((self.dir / "state.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                time.sleep(0.002)
        return {}

    def cmd(self, name: str, arg: str = "-") -> bool:
        self.count += 1
        tmp = self.dir / "cmd.tmp"
        tmp.write_text(f"{self.count}|{name}|{arg}", encoding="utf-8")
        for _ in range(100):
            try:
                os.replace(tmp, self.dir / "cmd.txt")
                break
            except OSError:
                time.sleep(0.005)
        return wait(lambda: self.state().get("ack") == self.count, 2)[0]

    def ready(self, timeout=90) -> None:
        if not wait(lambda: self.state().get("rects") and self.state().get("hwnd"), timeout)[0]:
            raise RuntimeError(f"target did not start, exit code {self.proc.poll()}, state "
                               f"{str(self.state())[:200]}: " + (self.dir / "stderr.txt").read_text(
                encoding="utf-8", errors="replace")[-800:])
        self.hwnd = int(self.state()["hwnd"])

    def rects(self) -> dict:
        return self.state()["rects"]

    def stop(self) -> None:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)], capture_output=True)


class WebApp(FileApp):
    """A browser page; state arrives by HTTP, commands leave by server-sent events."""

    def __init__(self, argv_for, folder: Path, env=None):
        app = self
        self._state: dict = {}
        self._subs: list[queue.Queue] = []
        self.origin = None

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                app._state = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                self.send_response(204)
                self.end_headers()

            def do_GET(self):
                self.send_response(200)
                if self.path == "/events":
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    q: queue.Queue = queue.Queue()
                    app._subs.append(q)
                    try:
                        while True:
                            self.wfile.write(f"data: {q.get()}\n\n".encode())
                            self.wfile.flush()
                    except OSError:
                        return
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write((HERE / "page.html").read_bytes())
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        super().__init__(argv_for(f"http://127.0.0.1:{self.server.server_port}/"), folder, env)

    def state(self) -> dict:
        return self._state

    def cmd(self, name, arg="-"):
        self.count += 1
        for q in self._subs:
            q.put(f"{self.count}|{name}|{arg}")
        return wait(lambda: self._state.get("ack") == self.count, 3)[0]

    def ready(self, timeout=60) -> None:
        def find():
            self.hwnd = next((h for h in n.top_windows() if n.user32.IsWindowVisible(h)
                              and n.cls(h).startswith("Chrome_WidgetWin")
                              and "BGPROBE web" in n.text(h)), 0)
            return self.hwnd and self._state.get("client") and self._subs
        if not wait(find, timeout)[0]:
            seen = [(n.cls(h), n.text(h)) for h in n.top_windows() if n.user32.IsWindowVisible(h)]
            raise RuntimeError(f"browser page did not start; windows: {seen}")
        wait(lambda: self.render(), 5)

    def render(self) -> int:
        return next((h for h in n.children(self.hwnd)
                     if n.cls(h) == "Chrome_RenderWidgetHostHWND"), 0)

    def rects(self) -> dict:
        # The legacy child window stops tracking the page once it is covered, so
        # its position is only read once, while the page is on screen.
        if self.origin is None:
            self.origin = n.rect(self.render())[:2]
        x, y = self.origin
        d = self._state.get("dpr", 1)
        out = {k: [round(x + r[0] * d), round(y + r[1] * d), round(x + r[2] * d),
                   round(y + r[3] * d)] for k, r in self._state["client"].items()}
        c = out.pop("checklabel")
        out["check"] = [c[0], c[1], c[0] + 26, c[3]]
        return out

    def stop(self):
        super().stop()
        self.server.shutdown()


def build_cs(name: str, out: Path) -> Path:
    exe = out / f"{name}.exe"
    refs = ["System.Web.Extensions.dll", "System.Drawing.dll", "System.Windows.Forms.dll"]
    if name == "WpfApp":
        refs = ["System.Web.Extensions.dll", "System.Xaml.dll", "WindowsBase.dll",
                "PresentationCore.dll", "PresentationFramework.dll"]
    r = subprocess.run([CSC, "/nologo", "/target:winexe", f"/out:{exe}", f"/lib:{WPF}",
                        *(f"/r:{x}" for x in refs), str(HERE / f"{name}.cs"),
                        str(HERE / "Shared.cs")], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(r.stdout + r.stderr)
    return exe


def browser_exe(kind: str) -> str:
    tail = {"chrome": r"Google\Chrome\Application\chrome.exe",
            "edge": r"Microsoft\Edge\Application\msedge.exe"}[kind]
    for base in (r"C:\Program Files", r"C:\Program Files (x86)"):
        if os.path.exists(os.path.join(base, tail)):
            return os.path.join(base, tail)
    raise RuntimeError(f"{kind} is not installed")


ELECTRON_MAIN = """
const { app, BrowserWindow } = require('electron');
app.whenReady().then(() => {
  const w = new BrowserWindow({ x: 30, y: 10, width: 720, height: 620 });
  w.loadURL(process.argv[process.argv.length - 1]);
});
"""


def launch(kind: str, work: Path):
    py = [sys.executable, str(HERE / "targets.py")]
    folder = work / "state"
    folder.mkdir(parents=True, exist_ok=True)
    if kind in ("win32", "tk"):
        app = FileApp([*py, kind, str(folder)], folder)
    elif kind in ("winforms", "wpf"):
        exe = build_cs({"winforms": "WinFormsApp", "wpf": "WpfApp"}[kind], work)
        app = FileApp([str(exe), str(folder)], folder)
    elif kind in ("chrome", "edge", "chrome-noocclusion"):
        exe = browser_exe(kind.split("-")[0])
        extra = ["--disable-features=CalculateNativeWinOcclusion"] if "-" in kind else []
        app = WebApp(lambda url: [exe, f"--user-data-dir={work / 'profile'}", "--no-first-run",
                                  "--no-default-browser-check", "--window-position=30,10",
                                  "--window-size=720,620", *extra, "--new-window", url], folder)
    elif kind == "electron":
        want = json.loads((HERE.parents[2] / "desktop/package.json").read_text("utf-8"))
        version = want["devDependencies"]["electron"]
        box = work / "electron"
        box.mkdir()
        (box / "package.json").write_text('{"name":"bgprobe","main":"main.js"}')
        (box / "main.js").write_text(ELECTRON_MAIN)
        subprocess.run([shutil.which("npm.cmd") or "npm", "install", "--no-audit", "--no-fund",
                        f"electron@{version}"], cwd=box, check=True, capture_output=True)
        exe = box / "node_modules/electron/dist/electron.exe"
        if not exe.exists():
            subprocess.run([shutil.which("node") or "node", "node_modules/electron/install.js"],
                           cwd=box, check=True)
        app = WebApp(lambda url: [str(exe), str(box), url], folder)
    elif kind == "winui":
        from tests.mcp.background_control_probe.winui import build
        app = FileApp([str(build(work)), str(folder)], folder)
    else:
        raise ValueError(kind)
    app.ready()
    return app


# --- measuring -------------------------------------------------------------------

def wait(check, timeout: float):
    t0 = time.perf_counter()
    while True:
        if check():
            return True, time.perf_counter() - t0
        if time.perf_counter() - t0 >= timeout:
            return False, time.perf_counter() - t0
        time.sleep(0.002)


def mid(r) -> tuple[int, int]:
    return (r[0] + r[2]) // 2, (r[1] + r[3]) // 2


class Bench:
    def __init__(self, kind: str, work: Path):
        from app.mcp.computer_use import scaling
        scaling._ensure_dpi_awareness()
        self.kind = kind
        self.obs = n.Observer()
        self.rows: list[dict] = []
        cover_dir = work / "cover"
        self.cover = FileApp([sys.executable, str(HERE / "targets.py"), "cover", str(cover_dir)],
                             cover_dir)
        wait(lambda: self.cover.state().get("hwnd"), 20)
        self.cover.hwnd = int(self.cover.state()["hwnd"])
        self.app = None

    def cover_up(self) -> bool:
        ok = n.force_foreground(self.cover.hwnd)
        n.user32.SetWindowPos(self.cover.hwnd, 0, 0, 0, 0, 0, 0x3 | 0x10)
        n.user32.SetCursorPos(*PARK)
        time.sleep(0.15)
        return ok

    def covered(self) -> bool:
        return all(n.root_at(mid(r)) == self.cover.hwnd for r in self.app.rects().values())

    def leaks(self) -> int:
        s = self.cover.state()
        return s["keys"] + s["downs"] + s["wheels"]

    def cell(self, action: str, method: str, act, check, *, timeout=1.0, reset=True, note="",
             lock=False, show=None):
        """Run one action and read its effect, and side effects, back."""
        app = self.app
        if n.fg() != self.cover.hwnd or n.cursor() != PARK:
            self.cover_up()
        if reset:
            app.cmd("reset")
            time.sleep(0.03)
        if lock:
            self.cover.cmd("lock")
            note = f"{note} [foreground locked: {self.cover.state().get('locked')}]".strip()
        before, leaks, mark = app.state(), self.leaks(), self.obs.mark()
        error = ""
        t0 = time.perf_counter()
        try:
            extra = act()
            if isinstance(extra, str):
                note = f"{note} {extra}".strip()
        except Exception as exc:  # noqa: BLE001 - the failure is the measurement
            error = f"{type(exc).__name__}: {str(exc)[:90]}"
        call_ms = (time.perf_counter() - t0) * 1000
        ok, _ = wait(lambda: check(before, app.state()), 0.05 if error else timeout)
        effect_ms = (time.perf_counter() - t0) * 1000
        time.sleep(0.1)
        names = {self.cover.hwnd: "cover", app.hwnd: "target", 0: "none"}
        seen = [names.get(h, n.cls(h)[:24]) for h in self.obs.front[mark[3]:]]
        if show:
            note = f"{note} got {str(app.state().get(show))[:60]!r}".strip()
        if f"{show}_events" in before:
            note += f" input events {app.state()[f'{show}_events'] - before[f'{show}_events']}"
        row = {"app": self.kind, "action": action, "method": method, "call": error or "ok",
               "effect": bool(ok), "call_ms": round(call_ms, 1),
               "effect_ms": round(effect_ms, 1) if ok else None,
               "pointer_moved": n.cursor() != PARK or len(self.obs.mouse) > mark[1],
               "fg_changed": n.fg() != self.cover.hwnd,
               "fg_seen": seen, "leaked": self.leaks() - leaks, "note": note}
        self.rows.append(row)
        print("PROBE", json.dumps(row, ensure_ascii=True), flush=True)
        return ok


def inc(key):
    return lambda a, b: b.get(key, 0) > a.get(key, 0)


def eq(key, value):
    return lambda a, b: b.get(key) == value


# --- UI Automation -----------------------------------------------------------------

class Uia:
    """UI Automation client. ``product`` uses the object the app creates today
    (CUIAutomation); otherwise CUIAutomation8 with AutoSetFocus turned off."""

    def __init__(self, product: bool = False):
        import comtypes.client
        from app.mcp.computer_use.uia import ComProvider
        self.p = ComProvider()
        self.U, self.auto = self.p.UIA, self.p.auto
        if product:
            try:
                self.auto.QueryInterface(self.U.IUIAutomation2)
                log("uia: the product's object offers IUIAutomation2")
            except Exception as exc:  # noqa: BLE001
                log("uia: the product's object has no IUIAutomation2, so its timeouts are not set:",
                    repr(exc)[:80])
        else:
            self.auto = comtypes.client.CreateObject(self.U.CUIAutomation8,
                                                     interface=self.U.IUIAutomation2)
            log("uia: CUIAutomation8 defaults: AutoSetFocus", bool(self.auto.AutoSetFocus),
                "timeouts", self.auto.ConnectionTimeout, self.auto.TransactionTimeout)
            self.auto.AutoSetFocus = False
        self.cache = self.auto.CreateCacheRequest()
        from app.mcp.computer_use import uia
        for pid in (*uia._PROPS, 30034):  # IsScrollPatternAvailable
            self.cache.AddProperty(pid)
        self.cache.TreeScope = 7  # element, children, descendants

    def snapshot(self, hwnd):
        """Whole subtree in one cross-process call, flattened with depth."""
        root = self.auto.ElementFromHandleBuildCache(hwnd, self.cache)
        flat, stack = [], [(root, 0, None)]
        while stack:
            el, depth, parent = stack.pop()
            r = el.CachedBoundingRectangle
            me = len(flat)
            flat.append((el, (r.left, r.top, r.right, r.bottom), depth, parent))
            kids = el.GetCachedChildren()
            if kids:
                for i in reversed(range(kids.Length)):
                    stack.append((kids.GetElement(i), depth + 1, me))
        return flat

    @staticmethod
    def hit(flat, pt):
        """Deepest element whose bounds contain the point (last sibling wins:
        providers list later siblings on top)."""
        best = None
        for i, (_, r, depth, _) in enumerate(flat):
            if r[0] <= pt[0] < r[2] and r[1] <= pt[1] < r[3]:
                if best is None or depth >= flat[best][2]:
                    best = i
        return best

    def climb(self, flat, i, prop):
        while i is not None:
            if flat[i][0].GetCachedPropertyValue(prop):
                return flat[i][0]
            i = flat[i][3]
        return None

    def at(self, hwnd, pt, prop):
        flat = self.snapshot(hwnd)
        el = self.climb(flat, self.hit(flat, pt), prop)
        if el is None:
            raise LookupError("no element with that pattern at the point")
        return el

    def pattern(self, el, pid, iface):
        return el.GetCurrentPattern(pid).QueryInterface(getattr(self.U, iface))

    def name(self, el) -> str:
        return f"{el.CachedControlType if el else '-'}:{el.CachedName if el else ''}"[:50]


class Msaa:
    def __init__(self):
        import comtypes.client
        self.M = comtypes.client.GetModule("oleacc.dll")
        self.dll = ctypes.oledll.oleacc

    def hit(self, hwnd, pt):
        """accHitTest from the window's own root, so a covering window is ignored."""
        from ctypes import POINTER, byref
        acc = POINTER(self.M.IAccessible)()
        self.dll.AccessibleObjectFromWindow(hwnd, 0xFFFFFFFC, byref(self.M.IAccessible._iid_),
                                            byref(acc))
        child = 0
        for _ in range(60):
            got = acc.accHitTest(pt[0], pt[1])
            if got is None:
                raise LookupError("accHitTest: nothing there")
            if isinstance(got, int):
                child = got
                break
            acc = got.QueryInterface(self.M.IAccessible)
        return acc, child


# --- posted input ---------------------------------------------------------------------

class activated:
    """Tell the window it is active without activating it."""

    def __init__(self, top, focus=None):
        self.top, self.focus = top, focus or top

    def __enter__(self):
        n.send(self.top, n.WM_ACTIVATE, 1, 0)
        n.send(self.focus, n.WM_SETFOCUS, 0, 0)

    def __exit__(self, *_):
        time.sleep(0.05)
        n.send(self.focus, n.WM_KILLFOCUS, 0, 0)
        n.send(self.top, n.WM_ACTIVATE, 0, 0)


def post_click(hwnd, pt, right=False, gap=0.0):
    lp = n.lparam(*n.to_client(hwnd, pt))
    down, up, mk = ((n.WM_RBUTTONDOWN, n.WM_RBUTTONUP, 2) if right
                    else (n.WM_LBUTTONDOWN, n.WM_LBUTTONUP, 1))
    n.post(hwnd, n.WM_MOUSEMOVE, 0, lp)
    n.post(hwnd, down, mk, lp)
    if gap:
        time.sleep(gap)
    n.post(hwnd, up, 0, lp)


def post_click_keystate(hwnd, pt, right=False):
    lp = n.lparam(*n.to_client(hwnd, pt))
    vk = n.VK_RBUTTON if right else n.VK_LBUTTON
    down, up, mk = ((n.WM_RBUTTONDOWN, n.WM_RBUTTONUP, 2) if right
                    else (n.WM_LBUTTONDOWN, n.WM_LBUTTONUP, 1))
    with n.attached(hwnd) as t:
        n.post(hwnd, n.WM_MOUSEMOVE, 0, lp)
        time.sleep(0.03)
        t.keys(vk)
        n.post(hwnd, down, mk, lp)
        time.sleep(0.06)
        t.keys()
        n.post(hwnd, up, 0, lp)
        time.sleep(0.06)


def post_drag(hwnd, a, b, keystate=False):
    pts = [(a[0] + (b[0] - a[0]) * i // 10, a[1] + (b[1] - a[1]) * i // 10) for i in range(11)]
    at = [n.lparam(*n.to_client(hwnd, p)) for p in pts]

    def go(keys=lambda *_: None):
        n.post(hwnd, n.WM_MOUSEMOVE, 0, at[0])
        keys(n.VK_LBUTTON)
        n.post(hwnd, n.WM_LBUTTONDOWN, 1, at[0])
        for lp in at[1:]:
            time.sleep(0.01)
            n.post(hwnd, n.WM_MOUSEMOVE, 1, lp)
        time.sleep(0.05)
        keys()
        n.post(hwnd, n.WM_LBUTTONUP, 0, at[-1])
        time.sleep(0.05)
    if keystate:
        with n.attached(hwnd) as t:
            go(t.keys)
    else:
        go()


def post_text(hwnd, s):
    for ch in s:
        n.post(hwnd, n.WM_CHAR, ord(ch), 1)


def key_lp(vk, up=False):
    lp = 1 | (n.user32.MapVirtualKeyW(vk, 0) << 16)
    return lp | (0xC0000000 if up else 0)


def post_chord(hwnd, vk, with_ctrl=True):
    if with_ctrl:
        n.post(hwnd, n.WM_KEYDOWN, 0x11, key_lp(0x11))
    n.post(hwnd, n.WM_KEYDOWN, vk, key_lp(vk))
    n.post(hwnd, n.WM_KEYUP, vk, key_lp(vk, True))
    if with_ctrl:
        n.post(hwnd, n.WM_KEYUP, 0x11, key_lp(0x11, True))


def attached_do(hwnd, focus, fn, *keys):
    """Give ``focus`` its own thread's keyboard focus and key state, then post."""
    with n.attached(hwnd) as t:
        if focus:
            n.user32.SetFocus(focus)
        t.keys(*keys)
        fn()
        time.sleep(0.08)
        t.keys()


def borrow(bench: Bench, fn, settle=0.03):
    """Take the real pointer and foreground, act, give both back."""
    fg0, p0 = n.fg(), n.cursor()
    t0 = time.perf_counter()
    if not n.force_foreground(bench.app.hwnd):
        raise RuntimeError("could not take the foreground")
    fn()
    time.sleep(settle)
    ok = n.force_foreground(fg0)
    n.user32.SetCursorPos(*p0)
    return f"disruption {(time.perf_counter() - t0) * 1000:.0f} ms, foreground restored {ok}"


# --- the matrix ---------------------------------------------------------------------------

def colour_at(img, origin, pt):
    x, y = pt[0] - origin[0], pt[1] - origin[1]
    return img.getpixel((x, y)) if 0 <= x < img.width and 0 <= y < img.height else None


def near(got, want: str, tol=14) -> bool:
    rgb = tuple(int(want[i:i + 2], 16) for i in (0, 2, 4))
    return got is not None and all(abs(a - b) <= tol for a, b in zip(got, rgb))


def capture_rows(bench: Bench, reference, ref_colour: str) -> None:
    """Capture the covered window after its content changed underneath."""
    from PIL import ImageChops, ImageStat
    from tests.mcp.background_control_probe import wgc
    app = bench.app
    rects = app.rects()
    canvas = mid(rects["canvas"])
    area = (rects["a"][0], rects["a"][1], rects["list"][2], rects["list"][3])

    def report(method, shoot, colour, note=""):
        times, img, origin, error = [], None, None, ""
        for _ in range(5):
            t0 = time.perf_counter()
            try:
                img, origin = shoot()
            except Exception as exc:  # noqa: BLE001 - the failure is the measurement
                error = f"{type(exc).__name__}: {str(exc)[:110]}"
                break
            times.append((time.perf_counter() - t0) * 1000)
        row = {"app": bench.kind, "action": "capture", "method": method, "call": error or "ok",
               "note": note}
        if img is not None:
            row["fresh"] = near(colour_at(img, origin, canvas), colour)
            row["got"] = colour_at(img, origin, canvas)
            row["ms"] = round(statistics.median(times), 1)
            row["size"] = img.size
            hist = img.convert("L").histogram()
            row["black_pct"] = round(100 * hist[0] / (img.width * img.height), 1)
            if reference is not None:
                box = tuple(v - origin[i % 2] for i, v in enumerate(area))
                diff = ImageChops.difference(img.crop(box), reference.crop(area))
                row["controls_diff"] = round(sum(ImageStat.Stat(diff).mean) / 3, 2)
        row["fg_changed"] = n.fg() != bench.cover.hwnd
        print("PROBE", json.dumps(row), flush=True)

    warm = None
    try:
        log("wgc supported", wgc.supported())
        wgc.Capture(app.hwnd).close()
        log("wgc border before asking:", wgc.Capture(app.hwnd).notes)
        log("wgc borderless access:", wgc.request_borderless())
        t0 = time.perf_counter()
        warm = wgc.Capture(app.hwnd)
        first = warm.grab()
        log("wgc session", warm.notes, "first frame",
            f"{(time.perf_counter() - t0) * 1000:.0f} ms", "got", bool(first))
    except Exception as exc:  # noqa: BLE001
        log("wgc failed", repr(exc))
    for colour in ("1e64c8", "c8a01e"):
        t0 = time.perf_counter()
        acked = app.cmd("color", colour)
        if warm:
            got = None
            while time.perf_counter() - t0 < 3 and got is None:
                frame = warm.grab(0.2)
                if frame and near(colour_at(frame[0], n.frame_rect(app.hwnd)[:2], canvas), colour):
                    got = (time.perf_counter() - t0) * 1000
            log(f"wgc warm: change to {colour} acked={acked} visible after",
                f"{got:.0f} ms" if got else "NEVER (3 s)")
        time.sleep(0.3)
        report("PrintWindow(0)", lambda: n.print_window(app.hwnd, 0), colour)
        report("PrintWindow(2)", lambda: n.print_window(app.hwnd, 2), colour)
        report("BitBlt(windowDC)", lambda: n.blt_window(app.hwnd), colour)

        def once():
            c = wgc.Capture(app.hwnd)
            try:
                got = c.grab()
                if got is None:
                    raise RuntimeError("no frame in 1 s")
                return got[0], n.frame_rect(app.hwnd)[:2]
            finally:
                c.close()
        report("WGC one-shot", once, colour)
    if warm:
        warm.close()


def hit_test_rows(bench: Bench, uia: Uia) -> None:
    app = bench.app
    rects = app.rects()
    t0 = time.perf_counter()

    def named():
        flat = uia.snapshot(app.hwnd)
        return any("Press" in (el.CachedName or "") for el, *_ in flat)
    ok, _ = wait(named, 8)
    log("uia: button first visible in tree", ok, f"after {(time.perf_counter() - t0) * 1000:.0f} ms")
    if not ok and isinstance(app, WebApp):
        for how, nudge in (
                ("WM_GETOBJECT client to the page window",
                 lambda: n.send(app.render(), 0x3D, 0, 0xFFFFFFFC)),
                ("WM_GETOBJECT id 1 to the page window",
                 lambda: n.send(app.render(), 0x3D, 0, 1)),
                ("MSAA name read",
                 lambda: Msaa().hit(app.render(), mid(rects["button"]))[0].accName(0)),
                ("bringing it to the front", lambda: n.force_foreground(app.hwnd))):
            t0 = time.perf_counter()
            try:
                nudge()
            except Exception as exc:  # noqa: BLE001
                log("uia nudge error", how, repr(exc)[:100])
            ok, _ = wait(named, 4)
            log(f"uia: after {how}: page in tree {ok}, {(time.perf_counter() - t0) * 1000:.0f} ms")
            if ok:
                break
        bench.cover_up()
    times = []
    for _ in range(5):
        t0 = time.perf_counter()
        flat = uia.snapshot(app.hwnd)
        times.append((time.perf_counter() - t0) * 1000)
    t0 = time.perf_counter()
    for _ in range(100):
        uia.hit(flat, mid(rects["button"]))
    search = (time.perf_counter() - t0) * 10
    log(f"uia: cached subtree {len(flat)} elements, median {statistics.median(times):.0f} ms, "
        f"bounds search {search:.2f} ms")
    t0 = time.perf_counter()
    listed, cut = uia.p.tree(app.hwnd, max_elements=200, max_depth=8, max_children=50,
                             interactive_only=False, deadline=time.monotonic() + 10)
    log(f"uia: product tree walk {len(listed)} elements cut={cut} "
        f"{(time.perf_counter() - t0) * 1000:.0f} ms")
    msaa = Msaa()
    from ctypes import wintypes as wt
    for key in ("button", "a", "check", "list", "canvas"):
        pt = mid(rects[key])
        i = uia.hit(flat, pt)
        el = flat[i][0] if i is not None else None
        try:
            top = uia.auto.ElementFromPoint(wt.POINT(*pt))
            over = f"pid match {top.CurrentProcessId == n.pid_of(app.hwnd)}"
        except Exception as exc:  # noqa: BLE001
            over = repr(exc)[:60]
        out = []
        for h in (app.hwnd, app.render() if isinstance(app, WebApp)
                  else n.child_at(app.hwnd, pt)):
            t0 = time.perf_counter()
            try:
                acc, child = msaa.hit(h, pt)
                out.append(f"{n.cls(h)[:30]}: role {acc.accRole(child)} name {acc.accName(child)!r} "
                           f"{(time.perf_counter() - t0) * 1000:.0f} ms")
            except Exception as exc:  # noqa: BLE001
                out.append(f"{n.cls(h)[:30]}: {type(exc).__name__} {str(exc)[:50]}")
        log(f"hit {key}: tree={uia.name(el)} offscreen={el.CachedIsOffscreen if el else None} | "
            f"ElementFromPoint {over} | accHitTest {out}")


def reveal_rows(bench: Bench) -> None:
    """What makes a covered browser page render again without activating it?"""
    app = bench.app
    canvas = mid(app.rects()["canvas"])
    x, y, *_ = n.rect(app.hwnd)

    def trial(name, do, undo, colour):
        mark = bench.obs.mark()
        t0 = time.perf_counter()
        do()
        vis, vis_s = wait(lambda: app.state().get("visibility") == "visible", 3)
        app.cmd("color", colour)
        dx, dy = n.rect(app.hwnd)[0] - x, n.rect(app.hwnd)[1] - y

        def fresh():
            img, o = n.print_window(app.hwnd, 2)
            return near(colour_at(img, o, (canvas[0] + dx, canvas[1] + dy)), colour)
        ok, _ = wait(fresh, 2)
        log(f"reveal by {name}: page visible {vis} after {vis_s * 1000:.0f} ms, fresh capture {ok} "
            f"after {(time.perf_counter() - t0) * 1000:.0f} ms, foreground kept "
            f"{n.fg() == bench.cover.hwnd}, windows seen in front {len(bench.obs.front) - mark[3]}")
        undo()
        gone, gone_s = wait(lambda: app.state().get("visibility") == "hidden", 5)
        log(f"  undone: hidden again {gone} after {gone_s * 1000:.0f} ms")
    flags = 0x1 | 0x10  # no size, no activate
    u = n.user32

    def lower():
        u.SetWindowPos(app.hwnd, bench.cover.hwnd, x, y, 0, 0, flags)
    trial("raising it without activating", lambda: u.SetWindowPos(app.hwnd, 0, x, y, 0, 0, flags),
          lower, "20a0a0")
    for px, colour in ((1, "a02020"), (8, "2020a0"), (40, "707010")):
        border = n.frame_rect(app.hwnd)[2] - n.rect(app.hwnd)[0]
        left = n.frame_rect(bench.cover.hwnd)[2] + px - border
        trial(f"letting {px} px stick out",
              lambda left=left: u.SetWindowPos(app.hwnd, 0, left, y, 0, 0, flags | 0x4), lower, colour)

    # Without moving it: on top of everything, but see-through and click-through.
    ghost = Ghost(app.hwnd, bench.cover.hwnd)
    bench.keep_awake = Peek(app.hwnd, bench.cover.hwnd)

    def screen():
        return screen_pixel(canvas)
    seen = screen()

    def on():
        ghost.on()
        time.sleep(0.1)
        log("  screen under the ghost", screen(), "before", seen, "| clicks there reach the cover",
            n.root_at(canvas) == bench.cover.hwnd)
    trial("ghosting it on top", on, ghost.off, "a0a020")

    def on_nudged():
        on()
        u.SetWindowPos(app.hwnd, 0, x + 1, y, 0, 0, flags | 0x4)  # a move makes Chromium look again
    trial("ghosting it on top and moving it 1 px", on_nudged, lambda: (ghost.off(), lower()), "a06020")
    w, h = n.rect(bench.cover.hwnd)[2:]
    u.SetWindowPos(bench.cover.hwnd, 0, 0, 0, u.GetSystemMetrics(0), u.GetSystemMetrics(1), 0x4 | 0x10)
    time.sleep(0.3)
    trial("ghosting it over a cover as large as the screen, moving it 1 px", on_nudged,
          lambda: (ghost.off(), lower()), "20a020")
    u.SetWindowPos(bench.cover.hwnd, 0, 0, 0, w, h, 0x4 | 0x10)


def screen_pixel(pt):
    import mss
    with mss.mss() as sct:
        return sct.grab({"left": pt[0], "top": pt[1], "width": 1, "height": 1}).pixel(0, 0)


class Ghost:
    """Topmost, 1/255 opaque and click-through, so a browser counts itself visible."""

    def __init__(self, hwnd, below):
        self.hwnd, self.below = hwnd, below

    def on(self):
        self.style = n.user32.GetWindowLongPtrW(self.hwnd, -20)
        n.user32.SetWindowLongPtrW(self.hwnd, -20, self.style | 0x80000 | 0x20)
        n.user32.SetLayeredWindowAttributes(self.hwnd, 0, 1, 2)
        n.user32.SetWindowPos(self.hwnd, -1, 0, 0, 0, 0, 0x1 | 0x2 | 0x10)

    def off(self):
        n.user32.SetWindowPos(self.hwnd, -2, 0, 0, 0, 0, 0x1 | 0x2 | 0x10)
        n.user32.SetWindowPos(self.hwnd, self.below, 0, 0, 0, 0, 0x1 | 0x2 | 0x10)
        n.user32.SetWindowLongPtrW(self.hwnd, -20, self.style)


class Peek:
    """Let 1 px of the window stick out from behind the cover."""

    def __init__(self, hwnd, below):
        self.hwnd, self.below = hwnd, below

    def on(self):
        self.at = n.rect(self.hwnd)[:2]
        border = n.frame_rect(self.hwnd)[2] - self.at[0]
        n.user32.SetWindowPos(self.hwnd, 0, n.frame_rect(self.below)[2] + 1 - border, self.at[1], 0, 0,
                              0x1 | 0x4 | 0x10)

    def off(self):
        n.user32.SetWindowPos(self.hwnd, self.below, *self.at, 0, 0, 0x1 | 0x10)


def after_effects(bench: Bench) -> None:
    """Does a page still wake up for the person after each way of waking it?"""
    app, top, u = bench.app, bench.app.hwnd, n.user32
    x, y, *_ = n.rect(top)
    p = mid(app.rects()["list"])
    peek, ghost = Peek(top, bench.cover.hwnd), Ghost(top, bench.cover.hwnd)
    stay = 0x1 | 0x4 | 0x10

    def visible():
        return app.state().get("visibility") == "visible"

    def hidden():
        return app.state().get("visibility") == "hidden"

    def ghost_on():
        ghost.on()
        u.SetWindowPos(top, 0, x + 1, y, 0, 0, stay)

    def back():
        u.SetWindowPos(top, 0, x, y, 0, 0, stay)

    def nudge():
        u.SetWindowPos(top, 0, x + 1, y, 0, 0, stay)
        time.sleep(0.1)
        back()

    def fake():
        with activated(top):
            time.sleep(0.05)

    def style_last():
        u.SetWindowPos(top, bench.cover.hwnd, x, y, 0, 0, 0x1 | 0x10)
        time.sleep(0.1)
        u.SetWindowLongPtrW(top, -20, ghost.style)
    nothing = (lambda: None)
    for name, on, during, off in (
            ("nothing", nothing, nothing, nothing),
            ("fake-activate while covered", nothing, fake, nothing),
            ("1 px peek", peek.on, nothing, peek.off),
            ("1 px peek + fake-activate", peek.on, fake, peek.off),
            ("1 px peek + fake-activate + nudge", peek.on, fake, lambda: (peek.off(), nudge())),
            ("ghost + 1 px move", ghost_on, nothing, lambda: (ghost.off(), back())),
            ("ghost, then a second nudge", ghost_on, nothing, lambda: (ghost.off(), back(), nudge())),
            ("ghost, style restored last", ghost_on, nothing, style_last),
            ("ghost, style restored last + nudge", ghost_on, nothing, lambda: (style_last(), nudge())),
            ("nothing again", nothing, nothing, nothing)):
        bench.cover_up()
        wait(hidden, 2)
        app.cmd("reset")
        on()
        woke, woke_s = wait(visible, 2) if on is not nothing else (None, 0)
        during()
        off()
        slept, slept_s = wait(hidden, 3)
        time.sleep(0.3)
        for turn in (1, 2):  # the person clicks the browser's window, twice
            before = app.state()["scroll"]
            n.force_foreground(top)
            seen, seen_s = wait(visible, 3)
            time.sleep(0.05)
            n.real_wheel(p, -3)
            scrolled, _ = wait(lambda b=before: app.state()["scroll"] > b, 1)
            log(f"after {name}: woke {woke} {woke_s * 1000:.0f} ms, slept again {slept} "
                f"{slept_s * 1000:.0f} ms | brought to front, turn {turn}: visible {seen} "
                f"{seen_s * 1000:.0f} ms, scrolls {scrolled}, at {n.rect(top)[:2] == (x, y)}, "
                f"style kept {hex(u.GetWindowLongPtrW(top, -20) & 0xFFFFFFFF)}")
            bench.cover_up()
            wait(hidden, 2)


def typing_effects(bench: Bench) -> None:
    """Typing into a rich text field: which messages are needed, and which of
    them leave the page frozen the next time the person brings it to the front?"""
    app, top = bench.app, bench.app.hwnd
    R = app.rects()
    field, p, x, y = mid(R["ce"]), mid(R["list"]), *n.rect(top)[:2]
    act, focus, kill = n.WM_ACTIVATE, n.WM_SETFOCUS, n.WM_KILLFOCUS
    click, text, chord = "click", "text", "chord"

    def play(steps):
        for step in steps:
            if step == click:
                post_click(top, field, gap=0.03)
                time.sleep(0.1)
            elif step == text:
                post_text(top, TYPED)
                time.sleep(0.05)
            elif step == chord:
                attached_do(top, None, lambda: post_chord(top, 0x41, False), 0x11)
            else:
                n.send(top, *step)
    for name, steps in (
            ("click only", (click,)),
            ("text only", (text,)),
            ("click, text", (click, text)),
            ("click, click, text", (click, click, text)),
            ("setfocus, click, text", ((focus,), click, text)),
            ("setfocus, click, text, killfocus", ((focus,), click, text, (kill,))),
            ("activate, click, text", ((act, 1), click, text)),
            ("activate, click, text, deactivate", ((act, 1), click, text, (act, 0))),
            ("activate, setfocus, click, text, killfocus", ((act, 1), (focus,), click, text, (kill,))),
            ("activate, setfocus, click, text, deactivate", ((act, 1), (focus,), click, text, (act, 0))),
            ("all, as in the matrix", ((act, 1), (focus,), click, text, (kill,), (act, 0))),
            ("Ctrl+A, click then keys", (click, chord)),
            ("nothing", ())):
        bench.cover_up()
        app.cmd("reset")
        time.sleep(0.05)
        bench.cover.cmd("lock")
        mark = bench.obs.mark()
        s0 = app.state()
        play(steps)
        typed, _ = wait(lambda: app.state().get("ce") == TYPED, 1 if text in steps else 0.1)
        s1 = app.state()
        kept = n.fg() == bench.cover.hwnd and len(bench.obs.front) == mark[3]
        n.force_foreground(top)
        seen, seen_s = wait(lambda: app.state().get("visibility") == "visible", 3)
        fixed = None
        if not seen:  # does a 1 px move make Chromium look again?
            for dx in (1, 0):
                n.user32.SetWindowPos(top, 0, x + dx, y, 0, 0, 0x1 | 0x4 | 0x10)
                time.sleep(0.1)
            fixed, _ = wait(lambda: app.state().get("visibility") == "visible", 2)
        before = app.state()["scroll"]
        n.real_wheel(p, -3)
        scrolled, _ = wait(lambda: app.state()["scroll"] > before, 1)
        log(f"rich text [{name}]: typed {typed} got {s1.get('ce', '')[:20]!r}, field focused "
            f"{s1.get('active') == 'ce'}, page thought it had focus {s1.get('focused')} (was {s0.get('focused')}), "
            f"foreground kept {kept} | then brought to front: page awake {seen} {seen_s * 1000:.0f} ms, "
            f"fixed by a 1 px move {fixed}, scrolls {scrolled}")


def freeze_rows(bench: Bench, uia: Uia) -> None:
    """Which routes leave a page frozen when the person next opens it, and how
    soon does a 1 px move repair it, also when the window is maximised?"""
    app, top, u = bench.app, bench.app.hwnd, n.user32
    R = app.rects()
    pt = {k: mid(v) for k, v in R.items()}
    lp = n.lparam(*n.to_client(top, pt["button"]))
    x, y = n.rect(top)[:2]
    screen, small = (u.GetSystemMetrics(0), u.GetSystemMetrics(1)), n.rect(bench.cover.hwnd)[2:]

    def pattern(key, prop, pid, iface, call):
        call(uia.pattern(uia.at(top, pt[key], prop), pid, iface))

    def post():
        n.post(top, n.WM_MOUSEMOVE, 0, lp)
        n.post(top, n.WM_LBUTTONDOWN, 1, lp)
        n.post(top, n.WM_LBUTTONUP, 0, lp)

    def nudge():
        a, b, *_ = n.rect(top)
        for dx in (1, 0):
            u.SetWindowPos(top, 0, a + dx, b, 0, 0, 0x1 | 0x4 | 0x10)
            time.sleep(0.02)

    def visible():
        return app.state().get("visibility") == "visible"
    for name, act, repair, big in (
            ("uia Invoke", lambda: pattern("button", 30031, 10000, "IUIAutomationInvokePattern",
                                           lambda q: q.Invoke()), None, False),
            ("uia SetValue", lambda: pattern("a", 30043, 10002, "IUIAutomationValuePattern",
                                             lambda q: q.SetValue("x")), None, False),
            ("uia Scroll", lambda: pattern("list", 30034, 10004, "IUIAutomationScrollPattern",
                                           lambda q: q.Scroll(2, 3)), None, False),
            ("posted click", post, None, False),
            ("posted click, repaired at once", post, 0.0, False),
            ("posted click, repaired after 50 ms", post, 0.05, False),
            ("posted click, repaired after 200 ms", post, 0.2, False),
            ("maximised: nothing", lambda: None, None, True),
            ("maximised: uia Invoke", lambda: pattern("button", 30031, 10000, "IUIAutomationInvokePattern",
                                                      lambda q: q.Invoke()), None, True),
            ("maximised: posted click", post, None, True),
            ("maximised: posted click, repaired after 50 ms", post, 0.05, True)):
        if big:
            n.force_foreground(top)
            u.ShowWindow(top, 3)
            time.sleep(0.5)
            u.SetWindowPos(bench.cover.hwnd, 0, 0, 0, *screen, 0x4 | 0x10)
            pt["button"] = tuple(n.rect(top)[i] + (pt0 - (x, y)[i]) for i, pt0 in enumerate(mid(R["button"])))
        bench.cover_up()
        app.cmd("reset")
        hid, _ = wait(lambda: app.state().get("visibility") == "hidden", 3)
        bench.cover.cmd("lock")
        s0 = app.state()
        try:
            act()
            err = ""
        except Exception as exc:  # noqa: BLE001
            err = f" ERROR {exc!r}"[:90]
        time.sleep(0.5)
        s1 = app.state()
        did = s1["presses"] > s0["presses"] or s1["a"] == "x" or s1["scroll"] > s0["scroll"]
        home, kept = n.rect(top), n.fg() == bench.cover.hwnd
        t0 = time.perf_counter()
        n.force_foreground(top)
        if repair is not None:
            time.sleep(repair)
            nudge()
        seen, _ = wait(visible, 3)
        ms = (time.perf_counter() - t0) * 1000
        log(f"freeze check [{name}]: slept before {hid}, acted {did}{err}, foreground kept {kept}, page thought "
            f"it had focus {s1.get('focused')} | brought to front: page awake {seen} after {ms:.0f} ms, "
            f"window unmoved {n.rect(top) == home}, still maximised {bool(u.IsZoomed(top)) if big else '-'}")
        if not seen:
            nudge()
            ok, _ = wait(visible, 2)
            log(f"  later 1 px move repaired it: {ok}")
        if big:
            u.ShowWindow(top, 9)
            time.sleep(0.4)
            u.SetWindowPos(bench.cover.hwnd, 0, 0, 0, *small, 0x4 | 0x10)
            pt["button"] = mid(R["button"])
    u.SetWindowPos(top, 0, x, y, 0, 0, 0x1 | 0x4 | 0x10)
    bench.cover_up()


def awake_rows(bench: Bench) -> None:
    """The browser cells that failed while the page was asleep, with it awake."""
    app, cell, top = bench.app, bench.cell, bench.app.hwnd
    R = app.rects()
    hold, home = bench.keep_awake, n.rect(top)[0]
    p, moved = mid(R["list"]), inc("scroll")
    r = R["canvas"]
    a, b = (r[0] + 40, r[1] + 40), (r[0] + 220, r[1] + 180)

    def awake():
        ok, _ = wait(lambda: app.state().get("visibility") == "visible", 3)
        time.sleep(0.05)
        return ok

    def dragged(s0, s1):
        end = s1.get("up_at") or [0, 0]
        return s1["ups"] > s0["ups"] and s1["moves"] - s0["moves"] >= 3 and abs(end[0] - 220) < 8

    def held(fn):
        def act():
            hold.on()
            try:
                if not awake():
                    raise RuntimeError("page stayed hidden")
                fn()
                time.sleep(0.15)
            finally:
                hold.off()
        return act

    def at(q):  # where a point is while the window is held elsewhere
        return q[0] + n.rect(top)[0] - home, q[1]

    def active(fn):
        def act():
            with activated(top):
                fn()
        return act

    def wheel():
        n.post(top, n.WM_MOUSEWHEEL, (-360 & 0xFFFF) << 16, n.lparam(*at(p)))

    def hover_wheel():
        n.post(top, n.WM_MOUSEMOVE, 0, n.lparam(*n.to_client(top, at(p))))
        time.sleep(0.05)
        wheel()

    def real(fn):
        return lambda: borrow(bench, lambda: (awake(), fn()), 0.15)
    for action, check, variants in (
            ("scroll", moved, (
                ("awake + posted wheel to top-level", held(wheel)),
                ("awake + posted hover + wheel to top-level", held(hover_wheel)),
                ("awake + fake-activate + hover + wheel", held(active(hover_wheel))),
                ("BORROWED, page awake first", real(lambda: n.real_wheel(p, -3))))),
            ("click canvas", inc("ups"), (
                ("awake + fake-activate + posted to top-level",
                 held(active(lambda: post_click(top, at(mid(r)), gap=0.03)))),)),
            ("drag in canvas", dragged, (
                ("awake + posted to top-level", held(lambda: post_drag(top, at(a), at(b)))),
                ("awake + fake-activate + posted to top-level",
                 held(active(lambda: post_drag(top, at(a), at(b))))),
                ("BORROWED, page awake first", real(lambda: n.real_drag(a, b))))),
            ("system drag and drop", inc("drops"), (
                ("awake + fake-activate + key state + posted", held(active(
                    lambda: post_drag(top, at(mid(R["src"])), at(mid(R["dst"])), True)))),
                ("BORROWED, page awake first",
                 real(lambda: n.real_drag(mid(R["src"]), mid(R["dst"]), 20, 0.02)))))):
        for method, act in variants:
            for lock in (False, True):
                if lock and method.startswith("BORROWED"):
                    continue
                cell(action, method + (", foreground locked" if lock else ""), act, check, lock=lock)
            if action.startswith("system"):
                n.key(0x1B)
                n.key(0x1B, up=True)
                time.sleep(0.3)


def matrix(bench: Bench, uia: Uia) -> None:
    app, cell = bench.app, bench.cell
    R = app.rects()
    web = isinstance(app, WebApp)
    top = app.hwnd
    pt = {k: mid(v) for k, v in R.items()}
    kid = {k: app.render() if web else n.child_at(top, p) for k, p in pt.items()}
    log("child windows", {k: n.cls(h) for k, h in kid.items()}, "top", n.cls(top))
    has_kids = any(h != top for h in kid.values())

    def web_act(hwnd, fn):
        with activated(top, hwnd):
            fn()

    # Clicks on a button, a checkbox and a custom-drawn area with no element.
    today = Uia(product=True)

    def uia_click(p, uia=uia):
        flat = uia.snapshot(top)
        i = uia.hit(flat, p)
        while i is not None:
            el = flat[i][0]
            for prop, pid, iface, verb in (
                    (30041, 10015, "IUIAutomationTogglePattern", "Toggle"),
                    (30036, 10010, "IUIAutomationSelectionItemPattern", "Select"),
                    (30031, 10000, "IUIAutomationInvokePattern", "Invoke")):
                if el.GetCachedPropertyValue(prop):
                    getattr(uia.pattern(el, pid, iface), verb)()
                    return f"{verb} on {uia.name(el)}"
            i = flat[i][3]
        raise LookupError("no element with a click pattern at the point")

    def msaa_click(p):
        acc, child = Msaa().hit(kid["button"] if has_kids else top, p)
        acc.accDoDefaultAction(child)
        return f"on {acc.accName(child)!r}"
    for what, key, check in (("click button", "button", inc("presses")),
                             ("click checkbox", "check", lambda a, b: a["tick"] != b["tick"]),
                             ("click canvas", "canvas", lambda a, b: b["ups"] > a["ups"]
                              and b["downs"] > a["downs"])):
        p, h = pt[key], kid[key]
        cell(what, "uia hit-test + pattern", lambda: uia_click(p), check)
        if what == "click button":
            cell(what, "uia pattern, product's client today", lambda: uia_click(p, today), check)
            cell(what, "same, foreground locked", lambda: uia_click(p, today), check, lock=True)
        cell(what, "posted to child", lambda: post_click(h, p), check)
        if h != top:
            cell(what, "posted to top-level", lambda: post_click(top, p), check)
        cell(what, "posted to child + key state", lambda: post_click_keystate(h, p), check)
        cell(what, "fake-activate + posted to child",
             lambda: web_act(h, lambda: post_click(h, p, gap=0.03)), check)
        if h != top:
            cell(what, "fake-activate + posted to top-level",
                 lambda: web_act(top, lambda: post_click(top, p, gap=0.03)), check)
            if web:
                cell(what, "posted to top-level, foreground locked", lambda: post_click(top, p),
                     check, lock=True)
                cell(what, "fake-activate + posted to top-level, foreground locked",
                     lambda: web_act(top, lambda: post_click(top, p, gap=0.03)), check, lock=True)
        cell(what, "fake-activate + key state + posted to child",
             lambda: web_act(h, lambda: post_click_keystate(h, p)), check)
        if what == "click button":
            cell(what, "BM_CLICK", lambda: n.post(h, n.BM_CLICK), check)
            cell(what, "accHitTest + accDoDefaultAction", lambda: msaa_click(p), check)
        cell(what, "BORROWED SendInput", lambda: borrow(bench, lambda: n.real_click(p)), check)

    # Typing. A was focused when the app was last active; B never was.
    keyboard = next((c for c in n.children(top) if n.cls(c) == "InputSiteWindowClass"), 0)
    for key, label in (("a", "type (field last focused)"), ("b", "type (other field)"),
                       ("ce", "type (contenteditable)")):
        if key not in R:
            continue
        p, h = pt[key], kid[key]
        check = eq(key, TYPED)

        def value_pattern():
            uia.pattern(uia.at(top, p, 30043), 10002, "IUIAutomationValuePattern").SetValue(TYPED)
        cell(label, "uia ValuePattern", value_pattern, check, show=key)

        def value_today():
            today.pattern(today.at(top, p, 30043), 10002, "IUIAutomationValuePattern").SetValue(TYPED)
        cell(label, "uia ValuePattern, product's client today", value_today, check, show=key)
        cell(label, "WM_CHAR to child", lambda: post_text(h, TYPED), check, show=key)
        if h != top:
            cell(label, "WM_CHAR to top-level", lambda: post_text(top, TYPED), check, show=key)
        cell(label, "attach + SetFocus(child) + WM_CHAR",
             lambda: attached_do(h, h, lambda: post_text(h, TYPED)), check, show=key)
        cell(label, "fake-activate + WM_CHAR to child",
             lambda: web_act(h, lambda: post_text(h, TYPED)), check, show=key)
        if h != top:
            cell(label, "fake-activate + WM_CHAR to top-level",
                 lambda: web_act(top, lambda: post_text(top, TYPED)), check, show=key)

        if keyboard:
            cell(label, "fake-activate + WM_CHAR to input-site child",
                 lambda: web_act(keyboard, lambda: post_text(keyboard, TYPED)), check, show=key)

        def click_top_then_type():
            with activated(top):
                post_click(top, p, gap=0.03)
                time.sleep(0.1)
                post_text(top, TYPED)
                time.sleep(0.05)
        if web:
            cell(label, "fake-activate + posted click + WM_CHAR, all to top-level",
                 click_top_then_type, check, show=key)
            cell(label, "same, foreground locked", click_top_then_type, check, show=key, lock=True)

        def click_keys_then_type():
            post_click_keystate(h, p)
            web_act(h, lambda: post_text(h, TYPED))
        cell(label, "posted click with key state, then fake-activate + WM_CHAR",
             click_keys_then_type, check, show=key)

        def click_then_type():
            post_click(h, p)
            time.sleep(0.1)
            post_text(h, TYPED)
        cell(label, "posted click + WM_CHAR to child", click_then_type, check, show=key)

        def focus_then_type(real=False):
            uia.at(top, p, 30009).SetFocus()
            time.sleep(0.1)
            seen = "stole the foreground" if n.fg() == top else "foreground kept"
            post_text(h, TYPED)
            return f"SetFocus {seen}"
        cell(label, "uia SetFocus + WM_CHAR to child", focus_then_type, check, show=key)

        def focus_fake():
            uia.at(top, p, 30009).SetFocus()
            time.sleep(0.1)
            web_act(h, lambda: post_text(h, TYPED))
        cell(label, "uia SetFocus + fake-activate + WM_CHAR", focus_fake, check, show=key)

        def real():
            n.real_click(p)
            time.sleep(0.03)
            n.real_type(TYPED)
        cell(label, "BORROWED SendInput", lambda: borrow(bench, real), check, show=key)

    # Chords. Field A holds text first, focused through a real activation.
    p, h = pt["a"], kid["a"]

    def fill():
        n.force_foreground(top)
        n.real_click(p)
        time.sleep(0.05)
        n.real_type("select me")
        wait(lambda: app.state().get("a") == "select me", 1)
        bench.cover_up()

    def text_select():
        el = uia.at(top, p, 30040)  # IsTextPatternAvailable
        uia.pattern(el, 10014, "IUIAutomationTextPattern").DocumentRange.Select()
    uia.cache.AddProperty(30040)
    selected = eq("sel", len("select me"))
    for method, act in (
            ("posted Ctrl+A to child", lambda: post_chord(h, 0x41)),
            ("WM_CHAR 0x01 to child", lambda: n.post(h, n.WM_CHAR, 1, 1)),
            ("attach + SetFocus + key state + posted A",
             lambda: attached_do(h, h, lambda: post_chord(h, 0x41, False), 0x11)),
            ("fake-activate + attach + key state + posted A",
             lambda: web_act(h, lambda: attached_do(h, None, lambda: post_chord(h, 0x41, False), 0x11))),
            ("fake-activate + attach + key state + posted A, to top-level", lambda: web_act(
                top, lambda: attached_do(top, None, lambda: post_chord(top, 0x41, False), 0x11))),
            ("uia TextPattern select", text_select),
            ("BORROWED SendInput", lambda: borrow(bench, lambda: (n.real_click(p), time.sleep(0.03),
                                                               n.real_chord(0x11, 0x41))))):
        app.cmd("reset")
        fill()
        cell("Ctrl+A", method, act, selected, reset=False)
    for method, act in (
            ("posted Ctrl+S to child", lambda: post_chord(h, 0x53)),
            ("attach + SetFocus + key state + posted S",
             lambda: attached_do(h, h, lambda: post_chord(h, 0x53, False), 0x11)),
            ("fake-activate + attach + key state + posted S",
             lambda: web_act(h, lambda: attached_do(h, None, lambda: post_chord(h, 0x53, False), 0x11))),
            ("fake-activate + attach + key state + posted S, to top-level", lambda: web_act(
                top, lambda: attached_do(top, None, lambda: post_chord(top, 0x53, False), 0x11))),
            ("BORROWED SendInput", lambda: borrow(bench, lambda: (n.real_click(p), time.sleep(0.03),
                                                               n.real_chord(0x11, 0x53))))):
        cell("Ctrl+S", method, act, inc("saves"))

    # Scrolling.
    p, h = pt["list"], kid["list"]
    moved = inc("scroll")

    def scroll_pattern():
        el = uia.at(top, p, 30034)
        uia.pattern(el, 10004, "IUIAutomationScrollPattern").Scroll(2, 3)  # no x, large y
        return f"on {uia.name(el)}"
    wheel_wp = (-360 & 0xFFFF) << 16
    cell("scroll", "uia ScrollPattern", scroll_pattern, moved)
    cell("scroll", "posted wheel to child",
         lambda: n.post(h, n.WM_MOUSEWHEEL, wheel_wp, n.lparam(*p)), moved)
    if h != top:
        cell("scroll", "posted wheel to top-level",
             lambda: n.post(top, n.WM_MOUSEWHEEL, wheel_wp, n.lparam(*p)), moved)
        cell("scroll", "fake-activate + posted wheel to top-level", lambda: web_act(
            top, lambda: n.post(top, n.WM_MOUSEWHEEL, wheel_wp, n.lparam(*p))), moved)
    cell("scroll", "fake-activate + posted wheel to child", lambda: web_act(
        h, lambda: n.post(h, n.WM_MOUSEWHEEL, wheel_wp, n.lparam(*p))), moved)
    cell("scroll", "posted WM_VSCROLL to child", lambda: n.post(h, n.WM_VSCROLL, 3, 0), moved)
    cell("scroll", "BORROWED SendInput",
         lambda: borrow(bench, lambda: n.real_wheel(p, -3), 0.06), moved)

    # Right-click menu: does it open, and can its item be picked by element.
    p, h = pt["canvas"], kid["canvas"]

    def close_menu():
        app.cmd("closemenu")
        for w in (top, h):
            n.post(w, n.WM_CANCELMODE)
        time.sleep(0.1)

    def show_context():
        flat = uia.snapshot(top)
        el = flat[uia.hit(flat, p)][0]
        el.QueryInterface(uia.U.IUIAutomationElement3).ShowContextMenu()

    def pick():
        pid = n.pid_of(top)
        roots = [top] + [w for w in n.top_windows()
                         if n.pid_of(w) == pid and n.user32.IsWindowVisible(w) and w != top]
        for w in roots:
            for el, *_ in uia.snapshot(w):
                if el.CachedName == "Ctx item" and el.GetCachedPropertyValue(30031):
                    uia.pattern(el, 10000, "IUIAutomationInvokePattern").Invoke()
                    return f"in {n.cls(w)}"
        raise LookupError("menu item not found")
    def pick_keys():
        for vk in (0x28, 0x0D):
            n.post(top, n.WM_KEYDOWN, vk, key_lp(vk))
            n.post(top, n.WM_KEYUP, vk, key_lp(vk, True))
            time.sleep(0.05)

    def pick_msaa():
        menu = next(w for w in n.top_windows() if n.cls(w) == "#32768" and n.user32.IsWindowVisible(w))
        acc, child = Msaa().hit(menu, mid(n.rect(menu)))
        acc.accDoDefaultAction(child)
        return f"on {acc.accName(child)!r}"
    for method, act in (
            ("posted to child", lambda: post_click(h, p, right=True)),
            ("posted to child + key state", lambda: post_click_keystate(h, p, right=True)),
            ("posted to top-level", lambda: post_click(top, p, right=True)),
            ("fake-activate + posted to child",
             lambda: web_act(h, lambda: post_click(h, p, right=True, gap=0.03))),
            ("fake-activate + posted to top-level",
             lambda: web_act(top, lambda: post_click(top, p, right=True, gap=0.03))),
            ("WM_CONTEXTMENU to child", lambda: n.post(h, n.WM_CONTEXTMENU, h, n.lparam(*p))),
            ("uia ShowContextMenu", show_context),
            ("BORROWED SendInput", lambda: borrow(bench, lambda: n.real_click(p, right=True), 0.15))):
        if cell("right-click", method, act, inc("rclicks")):
            cell("pick menu item", f"uia Invoke after {method}", pick, inc("picks"), reset=False)
            if method == "posted to child":
                for how, picker in (("posted Down+Enter", pick_keys), ("accDoDefaultAction", pick_msaa)):
                    close_menu()
                    act()
                    time.sleep(0.3)
                    cell("pick menu item", f"{how} after {method}", picker, inc("picks"), reset=False)
        close_menu()

    # Drags: inside the custom-drawn area, then system drag and drop.
    r = R["canvas"]
    a, b = (r[0] + 40, r[1] + 40), (r[0] + 220, r[1] + 180)

    def dragged(s0, s1):
        end = s1.get("up_at") or [0, 0]
        return s1["ups"] > s0["ups"] and s1["moves"] - s0["moves"] >= 3 and abs(end[0] - 220) < 8
    for method, act in (
            ("posted to child", lambda: post_drag(h, a, b)),
            ("posted to child + key state", lambda: post_drag(h, a, b, True)),
            ("fake-activate + posted to child", lambda: web_act(h, lambda: post_drag(h, a, b))),
            ("posted to top-level", lambda: post_drag(top, a, b)),
            ("fake-activate + posted to top-level",
             lambda: web_act(top, lambda: post_drag(top, a, b))),
            ("BORROWED SendInput", lambda: borrow(bench, lambda: n.real_drag(a, b)))):
        cell("drag in canvas", method, act, dragged)
    if "src" in R:
        h = kid["src"]
        for method, act in (
                ("posted to child", lambda: post_drag(h, pt["src"], pt["dst"])),
                ("posted to child + key state", lambda: post_drag(h, pt["src"], pt["dst"], True)),
                ("fake-activate + key state + posted to top-level", lambda: web_act(
                    top, lambda: post_drag(top, pt["src"], pt["dst"], True))),
                ("BORROWED SendInput", lambda: borrow(
                    bench, lambda: n.real_drag(pt["src"], pt["dst"], 20, 0.02), 0.15))):
            cell("system drag and drop", method, act, inc("drops"))
            s = app.state()
            log("ole", {k: s.get(k) for k in ("ole_starts", "ole_ends", "ole_result", "drops")})
            if s.get("ole_starts", 0) != s.get("ole_ends", 0):
                n.key(0x1B)
                n.key(0x1B, up=True)
                time.sleep(0.2)


def app_probe(kind: str, work: Path) -> None:
    import mss
    from PIL import Image
    bench = Bench(kind, work)
    try:
        app = bench.app = launch(kind, work)
    except BaseException:
        bench.cover.stop()
        raise
    try:
        time.sleep(1.5)
        log("foreground taken:", n.force_foreground(app.hwnd), "| in front:", n.fg() == app.hwnd)
        n.user32.SetCursorPos(*PARK)
        time.sleep(0.5)
        with mss.mss() as sct:
            shot = sct.grab({"left": 0, "top": 0, "width": n.user32.GetSystemMetrics(0),
                             "height": n.user32.GetSystemMetrics(1)})
        reference = Image.frombytes("RGB", shot.size, shot.rgb)
        rects = app.rects()
        log("page window", app.render() if isinstance(app, WebApp) else None)
        log("window", n.rect(app.hwnd), "frame", n.frame_rect(app.hwnd), "rects", rects)
        log("ground truth colour on screen:", reference.getpixel(mid(rects["canvas"])))
        log("cover in front:", bench.cover_up(), "| every target point covered:", bench.covered())
        time.sleep(1.0)
        s = app.state()
        log("app state once covered:", {k: s.get(k) for k in
                                        ("visibility", "focused", "active", "kbfocus", "color")})
        uia = Uia()
        parts = [lambda: capture_rows(bench, reference, "c81e64"),
                 lambda: hit_test_rows(bench, uia), lambda: matrix(bench, uia)]
        if kind == "chrome-noocclusion":
            parts = parts[:1]
        elif isinstance(app, WebApp):
            parts.insert(1, lambda: reveal_rows(bench))
            parts.insert(2, lambda: after_effects(bench))
            parts.insert(3, lambda: typing_effects(bench))
            parts.insert(4, lambda: freeze_rows(bench, uia))
            parts.append(lambda: awake_rows(bench))
        for part in parts:
            try:
                part()
            except Exception:  # noqa: BLE001 - keep the other parts' measurements
                import traceback
                log("PART FAILED", traceback.format_exc()[-1500:])
        if kind == "winforms":
            from tests.mcp.background_control_probe import system
            system.run(bench, uia)
    finally:
        app.stop()
        bench.cover.stop()
    log("rows", len(bench.rows))
    if len(bench.rows) < 30 and kind != "chrome-noocclusion":
        raise SystemExit("too few rows measured")


def main() -> None:
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise SystemExit("refused: this moves the pointer and takes the foreground; runners only")
    kind, work = sys.argv[1], Path(sys.argv[2])
    work.mkdir(parents=True, exist_ok=True)
    if kind == "uwp":
        from tests.mcp.background_control_probe import system
        system.uwp(work)
    else:
        app_probe(kind, work)


if __name__ == "__main__":
    main()
