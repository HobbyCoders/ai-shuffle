"""Real keyboard and Start menu: only when this file is explicitly selected
in a manual windows-suite dispatch on a GitHub-hosted runner. Never on a PC.
"""
import base64
import io
import subprocess
import threading
import json
import os
import sys
import time
from pathlib import Path

import pytest


def _selected():
    if not (sys.platform == "win32" and os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and os.getenv("RUNNER_ENVIRONMENT") == "github-hosted" and os.getenv("GITHUB_ACTIONS") == "true"):
        return False
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    return "tests/mcp/test_computer_use_background_hardware.py" in event["inputs"].get("tests", "").split()


pytestmark = pytest.mark.skipif(not _selected(), reason="requires explicit disposable Windows dispatch")


@pytest.fixture(scope="module")
def fixture(tmp_path_factory):
    exe = tmp_path_factory.mktemp("background") / "QuietTarget.exe"
    framework = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319"
    refs = "System.Drawing System.Windows.Forms WindowsBase System.Xaml PresentationCore PresentationFramework"
    subprocess.run([framework/"csc.exe", "/nologo", "/target:winexe", f"/out:{exe}", f"/lib:{framework}/WPF",
                    *(f"/r:{ref}.dll" for ref in refs.split()), Path(__file__).parent/"fixtures/BackgroundWindow.cs"],
                   check=True)
    return exe


def test_hook_cost_and_escape(monkeypatch, capsys):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from app.mcp.computer_use import safety

    event = SimpleNamespace(time=1, flags=0, pt=SimpleNamespace(x=42, y=43))
    count = 100000
    start = time.perf_counter_ns()
    for _ in range(count):
        safety._mouse_filter(0x200, event)
    with capsys.disabled():
        print("BACKGROUND evidence mouse callback ns/event", (time.perf_counter_ns()-start)//count)
    # No physical input on hosted runners. Simulate delivery at the hook
    # callback, not by manufacturing key state in another application.
    assert safety.ensure_started()
    stop = Mock()
    monkeypatch.setattr(safety.abort, "stop_active", stop)
    for sid in ("one", "two"):
        assert safety.start_idle_watch(sid)
    safety.stop_idle_watch("one")
    try:
        assert safety.hooks_ready()
        safety._win32_event_filter(0x100, SimpleNamespace(time=1, flags=0, vkCode=27))
        stop.assert_called_once()
    finally:
        safety.stop_idle_watch("two")
    assert not safety.hooks_ready() and safety.escape_available()
    safety._win32_event_filter(0x100, SimpleNamespace(time=1, flags=0, vkCode=27))
    assert stop.call_count == 2


def test_layers(capsys):
    # windows-suite uploads only its log. Encode our synthetic layer pixels,
    # never a screenshot of other windows, in that private test artifact.
    from app.mcp.computer_use import call_paint, overlay
    for scale in (1, 1.5):
        for mode in ("working", "waiting", "borrowing", "pointer"):
            img = (overlay.agent_pointer(scale) if mode == "pointer" else
                   call_paint.render(round(480*scale), round(46*scale), scale,
                                     overlay.chat_label(mode, "Invoices"), "Esc to stop", ""))
            assert img.getchannel("A").getextrema() == (0, 255)
            data = io.BytesIO()
            img.save(data, "PNG")
            with capsys.disabled():
                print(f"LAYER {mode}-{round(100*scale)} {base64.b64encode(data.getvalue()).decode()}", flush=True)


def wait(fn):
    for _ in range(300):
        if value := fn():
            return value
        time.sleep(.05)
    raise AssertionError("Expected window or state did not appear")


def browser(tmp, kind):
    page = tmp / "app.html"
    page.write_text("""<!doctype html><body style='height:2000px'>
        <input id='a' type='checkbox' aria-label='Check'><input id='b' aria-label='Editor'>
        <button onclick="b.value='probe'">Probe</button>
        <section id="list" style="height:200px;overflow:auto"><p style="height:1800px">Scroll here</p></section><script>
        </script><canvas id="pad" style="position:fixed;left:310px;top:75px;background:blue" width=100 height=125></canvas>
        <dialog id="box"><form method="dialog"><button>Answer</button></form></dialog>
        <button role="menuitem" hidden id="pick" style="position:fixed;top:150px">Pick</button><script>
        let outcome='',start=-1;
        pad.onmousedown=e=>start=e.clientX;
        pad.onmouseup=e=>{if (start>=0 && e.clientX-start>25) outcome=':dragged'};
        pad.oncontextmenu=e=>{e.preventDefault();pick.hidden=false;pick.focus()};
        pick.onclick=()=>{outcome=':picked';pick.hidden=true};
        onkeydown=e=>{if(e.key==='F8'){e.preventDefault();box.showModal()}};
        box.onclose=()=>outcome=':answered';
        function report(){document.body.style.background=a.checked?'#00bb00':'#ff4444';document.title='QuietTest:'+(a.checked?'Y':'N')+':'+b.value+':'+((list.scrollTop || scrollY)?'Y':'N')+outcome}
        list.onscroll=onscroll=oninput=onchange=report; setInterval(report,100); report();</script>""")
    if kind == "electron":
        import shutil
        version = json.loads(Path("desktop/package.json").read_text())["devDependencies"]["electron"]
        (tmp/"package.json").write_text('{"name":"quiet-test","main":"main.js"}')
        subprocess.run([shutil.which("npm.cmd"), "install", "--no-audit", "--no-fund", f"electron@{version}"],
                       cwd=tmp, check=True, timeout=70)
        exe = tmp/"node_modules/electron/dist/electron.exe"
        if not exe.exists():
            subprocess.run([shutil.which("node"), "node_modules/electron/install.js"], cwd=tmp, check=True)
        main = tmp / "main.js"
        main.write_text("const {app,BrowserWindow}=require('electron');let w;app.whenReady().then(()=>{"
                        "w=new BrowserWindow({x:100,y:100,width:480,height:400});w.loadFile('app.html');});")
        return [exe, tmp, "--force-renderer-accessibility"]
    exe = Path(os.environ["ProgramFiles"]) / "Google/Chrome/Application/chrome.exe"
    return [exe, "--user-data-dir="+str(tmp/"profile"), "--no-first-run", "--no-default-browser-check",
            "--force-renderer-accessibility", "--app="+page.as_uri(), "--window-size=480,400", "--window-position=100,100"]


@pytest.mark.parametrize("kind,full", [("win32", True), ("forms", True), ("wpf", True),
                                       ("chrome", True), ("electron", True),
                                       ("chrome", False), ("electron", False)])
async def test_covered(monkeypatch, tmp_path, capsys, fixture, kind, full):
    await _covered(monkeypatch, tmp_path, capsys, fixture, kind, full)


async def test_wpf_pressure(monkeypatch, tmp_path, capsys, fixture):
    await _covered(monkeypatch, tmp_path, capsys, fixture, "wpf", True, pressure=True)


@pytest.mark.parametrize("kind,delay", [("forms", 0)] * 12 +
                         [("win32", d) for d in (0, 80, 0, 170, 0, 300, 0, 350, 0, 440)] * 12 +
                         [("wpf", 0)] * 12)
async def test_probe(monkeypatch, tmp_path, capsys, fixture, kind, delay):
    await _covered(monkeypatch, tmp_path, capsys, fixture, kind, True, delay=delay)


async def _covered(monkeypatch, tmp_path, capsys, fixture, kind, full, *, pressure=False, delay=None):

    import win32gui
    from app.mcp import computer_use_sdk as sdk
    from app.mcp.computer_use import access, overlay, scaling, windows
    from pynput.mouse import Controller

    displays = scaling.enumerate_displays()
    sid = "quiet-" + kind
    monkeypatch.setattr("app.api.computer_use.get_computer_use_enabled", lambda: True)
    monkeypatch.setattr("app.mcp.sdk_compat.patch_sdk_server", lambda cfg, tools: {t.name: t.handler for t in tools})
    tools = sdk.create_computer_use_server(enabled=True, session_id=sid)
    assert tools
    mouse = Controller()
    # A previous interrupted drag intentionally left the pointer on this
    # same pad. Reset the runner before the cover claims the last input.
    mouse.position = (32, 32)
    web = kind in ("chrome", "electron")
    cmd = browser(tmp_path, kind) if web else [fixture, kind]
    if delay is not None:
        cmd.append(str(delay))
    target = subprocess.Popen(cmd)
    cover = None
    done = threading.Event()
    changes = []

    def named(prefix):
        return next((w for w in windows.list_windows(displays) if w.title.startswith(prefix)), None)

    async def run(tool, *, cold_menu=False, dialog_key=False, **params):
        start = time.perf_counter()
        baseline = windows.foreground_window(), mouse.position
        first = len(samples)
        response = await tools[tool](params)
        samples.append((time.perf_counter(), (windows.foreground_window(), mouse.position)))
        intervals = []
        began = None
        for stamp, state in samples[first:]:
            if state != baseline:
                if began is None:
                    began = stamp
            elif began is not None:
                intervals.append(round((stamp-began)*1000, 1))
                began = None
        if began is not None:
            intervals.append(round((time.perf_counter()-began)*1000, 1))
        elapsed = max(intervals, default=0)
        info = json.loads(response["content"][0]["text"])
        # Reopening the same dialog can produce identical pixels. The host
        # then returns the new window metadata without a duplicate PNG.
        if tool == "key" and len(response["content"]) == 2 and response["content"][-1]["type"] == "text":
            info["view"] = json.loads(response["content"][-1]["text"])
            assert info["view"]["unchanged"], info
        if len(response["content"]) > 1 and response["content"][-1]["type"] == "image":
            from PIL import Image
            if len(response["content"]) > 2:
                info["view"] = json.loads(response["content"][-2]["text"])
            image = Image.open(io.BytesIO(base64.b64decode(response["content"][-1]["data"])))
            info["green"] = sum(n for n, (r,g,b) in image.getcolors(image.width*image.height)
                                if g > 130 and r < 30 and b < 30)
        with capsys.disabled():
            print("BACKGROUND", kind, tool, info.get("route"), info.get("code"),
                  round((time.perf_counter()-start)*1000), "ms away", intervals,
                  "fixture state", win32gui.GetWindowText(win.id), flush=True)
        if info.get("route") == "borrowed" and baseline[0] == front.id:
            limit = 150
            if tool == "left_click_drag":
                limit += 1000*params["duration"]
            elif tool == "computer_batch":
                limit = 500 if any(a["action"] in ("type", "right_click") for a in params["actions"]) else 250
            assert 0 < elapsed <= limit, (kind, tool, elapsed, limit)
        if response.get("isError") and web:
            time.sleep(.6)
            retry = await tools["ui_tree"]({"window_id": win.id})
            state = json.loads(retry["content"][0]["text"])
            with capsys.disabled():
                print("BACKGROUND observed", kind, tool, win32gui.GetWindowText(win.id),
                      "visible ms", round(1000*(visible[-1]-visible[0])) if visible else 0,
                      [s for s in state.get("elements", []) if "CheckBox" in s or " Edit " in s][:5])
        if dialog_key and response.get("isError"):
            assert info["code"] == "TARGET_CHANGED" and info["outcome"] == "rejected", info
            assert "Question" in info["error"] and "click_element" in info["error"], info
            assert "No key sent" in info["error"] and info["route"] == "borrowed", info
            return info
        if cold_menu and response.get("isError"):
            error = json.loads(response["content"][-1]["text"])
            assert error["code"] == "NOT_CONFIRMED" and error["confirmed"] is False, error
            assert error["navigation_sent"] is False and error["completed_actions"] == [0], error
            return error
        assert not response.get("isError"), response["content"][-1]["text"]
        if tool == "computer_batch":
            info["steps"] = [json.loads(i["text"]) for i in response["content"] if i["type"] == "text"]
        return info

    try:
        try:
            win = wait(lambda: named("QuietTest:N::N"))
        except AssertionError:
            with capsys.disabled():
                print("BACKGROUND missing", kind, target.poll(),
                      [(w.process, w.title[:50]) for w in windows.list_windows(displays) if
                       w.process.lower() in ("chrome.exe", "electron.exe")])
            raise
        access.grant(sid, [win.process])
        windows.foreground(win.id)
        time.sleep(.5)
        cover = subprocess.Popen([fixture, "cover", "busy" if pressure else ""])
        front = wait(lambda: named("QuietCover"))
        if not full:
            win32gui.ShowWindow(front.id, 9)
            x, y, w, h = win.bounds
            win32gui.MoveWindow(front.id, x, y, w - 20, h, True)
        wait(lambda: windows.foreground(front.id))
        # The separate cover process gives itself the last input. Keep the
        # system foreground lock at its original nonzero value throughout.
        import ctypes
        lock_ms = ctypes.c_uint()
        assert ctypes.windll.user32.SystemParametersInfoW(0x2000, 0, ctypes.byref(lock_ms), 0)
        assert lock_ms.value > 1000
        wait(lambda: named("QuietCover:input"))
        with capsys.disabled():
            print("BACKGROUND foreground lock ms", lock_ms.value)
        time.sleep(1.1)
        pointer = mouse.position
        assert pointer == (32, 32)
        from app.mcp.computer_use import safety
        def order():
            # Ignore the host's indicator, which sits immediately above the target.
            return [(w.id, w.pid) for w in windows.list_windows(displays) if w.pid != os.getpid()]

        original = order()
        visible = []
        samples = []
        def watch():
            while not done.wait(.002):
                samples.append((time.perf_counter(), (windows.foreground_window(), mouse.position)))
                if web and full and windows.window_at((win.bounds[0]+80, win.bounds[1]+130)) == win.id:
                    visible.append(time.monotonic())
                foreground = windows.foreground_window()
                if foreground != front.id or mouse.position != pointer:
                    changes.append(time.monotonic())

        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        if web and full:
            monkeypatch.setattr(safety, "_physical", time.monotonic()+5)  # simulate continuing activity
        shot = await run("screenshot", window_id=win.id)
        assert shot.get("source") == "window"
        if delay is not None:
            from app.mcp.computer_use import background as bg
            user = ctypes.WinDLL("user32")
            user.GetPropW.restype = ctypes.c_void_p

            def prop(key):
                return user.GetPropW(win.id, key) or 0

            def emit(*data):
                with capsys.disabled():
                    print("MEASURE", *data, flush=True)

            def state():
                return win32gui.GetWindowText(win.id)

            def client(x, y):
                px, py = win32gui.ClientToScreen(win.id, (x, y))
                return [round((px-win.bounds[0])*shot["virtual_width"]/shot["physical_width"]),
                        round((py-win.bounds[1])*shot["virtual_height"]/shot["physical_height"])]

            access.grant(sid, [win.process], system_keys=True)
            if kind == "wpf":
                await run("ui_tree", window_id=win.id)
                emit("WPF", "ok")
                return
            if kind == "forms":
                observe = bg.EditDelivery.observe
                sample = bg.EditDelivery._sample

                def observed(self, loan, *args, **kwargs):
                    nonlocal n
                    n += 1
                    if delay and n == stall:
                        old = prop("Stall")
                        win32gui.PostMessage(win.id, 0x8123, delay, 0)
                        until = time.perf_counter() + .04
                        while time.perf_counter() < until and prop("Stall") == old:
                            time.sleep(.0005)
                        assert prop("Stall") != old
                    return observe(self, loan, *args, **kwargs)

                def sampled(self, *args):
                    start = time.perf_counter()
                    value = sample(self, *args)
                    trace.append((n, value, round(1000*(time.perf_counter()-start), 1)))
                    return value

                monkeypatch.setattr(bg.EditDelivery, "observe", observed)
                monkeypatch.setattr(bg.EditDelivery, "_sample", sampled)
                for i in range(15):
                    tree = await run("ui_tree", window_id=win.id)
                    edit = next(s.split()[0] for s in tree["elements"] if s.split()[1] == "Edit" and "set_value" in s)
                    await run("set_value", element_id=edit, value="changed", view=False)
                    wait(lambda: ":changed:" in state())
                    time.sleep(.55)
                    delay = (20, 30, 40)[i // 3 % 3] if i % 3 else 0
                    stall = 3 if i % 3 == 1 else 4
                    trace, n = [], 0
                    actions = [{"action":"click_element", "element_id":edit, "route":"mouse"},
                               {"action":"key", "text":"Home"}, {"action":"key", "text":"shift+End"},
                               {"action":"type", "text":"typed"}]
                    response = await tools["computer_batch"]({"actions":actions, "view":False})
                    info = json.loads(response["content"][-1]["text"])
                    time.sleep(.12)
                    emit("A", delay, stall, info.get("confirmed"), info.get("code"), state(), trace)
                    assert windows.foreground_window() == front.id and mouse.position == pointer
                return

            await run("left_click_drag", start_coordinate=client(327, 135), coordinate=client(385, 135),
                      screenshot_id=shot["screenshot_id"], duration=.25, view=False)
            wait(lambda: ":dragged" in state())
            actions = [{"action":"right_click", "coordinate":client(327,135), "screenshot_id":shot["screenshot_id"]},
                       {"action":"key", "text":"Down"}, {"action":"key", "text":"Return"}]
            import win32process
            qpc = ctypes.c_longlong()
            ctypes.windll.kernel32.QueryPerformanceFrequency(ctypes.byref(qpc))
            freq = qpc.value
            ctypes.windll.kernel32.QueryPerformanceCounter(ctypes.byref(qpc))
            t0 = time.perf_counter()
            sightings = []

            def describe(hwnd):
                if not hwnd or not win32gui.IsWindow(hwnd):
                    return hwnd
                return (hwnd, windows.class_name(hwnd), win32process.GetWindowThreadProcessId(hwnd),
                        user.GetWindow(hwnd, 4), user.IsWindowVisible(hwnd))

            def sight():
                h = prop("Popup")
                if h and (not sightings or sightings[-1][1] != user.IsWindowVisible(h)):
                    sightings.append((round(1000*(time.perf_counter()-t0)), user.IsWindowVisible(h),
                                      describe(h), windows.foreground_window(), sorted(bg.popup_handles(win.id))))

            def monitor():
                while not done.wait(.004):
                    sight()

            threading.Thread(target=monitor, daemon=True).start()
            first = len(samples)
            response = await tools["computer_batch"]({"actions":actions, "view":False})
            finish = round(1000*(time.perf_counter()-t0))
            info = json.loads(response["content"][-1]["text"])
            if response.get("isError") or not prop("Opened"):
                time.sleep(1.02)
            else:
                time.sleep(.09)
            sight()
            times = {k:round((prop(k)-qpc.value)*1000/freq) for k in
                     ("Down", "Up", "Opening", "Opened", "Closed") if prop(k)}
            fronts = []
            for t, (f, _) in samples[first:]:
                if not fronts or fronts[-1][1] != f:
                    fronts.append((round(1000*(t-t0)), f))
            emit("B", delay, info.get("code"), info.get("navigation_sent"), state(), times,
                 "finish", finish, "target", describe(win.id), "cover", front.id,
                 "foreground", fronts, "openedFront", prop("PopupFront"), "popup", sightings,
                 "end", describe(prop("Popup")), "error", info.get("error"))
            return
        if web and full:
            assert shot["possibly_stale"] and not shot["settled"]
        if pressure:
            # The cover is busy each time Return destroys the WPF dialog.
            # Check actual delivery and actual foreground, not just Win32's
            # acceptance of the activation request. run() enforces 150 ms.
            access.grant(sid, [win.process], system_keys=True)
            for _ in range(3):
                await run("screenshot", window_id=win.id)
                opened = await run("key", text="F8")
                assert windows.foreground_window() == front.id and mouse.position == pointer
                assert opened["view"]["dialog"]
                dialog = opened["view"]["window_id"]
                assert windows.owner_pid(dialog) == win.pid
                answer = await run("key", text="Return", view=False)
                assert answer["route"] == "borrowed"
                assert windows.foreground_window() == front.id and mouse.position == pointer
                assert win32gui.GetWindowText(front.id) == "QuietCover:input"
                wait(lambda: not win32gui.IsWindow(dialog) and win32gui.IsWindowEnabled(win.id))
                wait(lambda: ":answered" in win32gui.GetWindowText(win.id))
            return
        tree = await run("ui_tree", window_id=win.id)
        def control(role):
            line = next((s for s in tree["elements"] if s.split()[1] == role
                         and (role != "Edit" or "set_value" in s)), None)
            assert line, tree["elements"][:15]
            return line.split()[0]

        if web and full:
            # Fully covered Chromium stops publishing even though the page
            # handled the click. Neither idle nor active should flash the app.
            assert tree["possibly_stale"] and not visible
            for active, state in ((True, "Y"), (False, "N")):
                if not active:
                    monkeypatch.setattr(safety, "_physical", 0.)
                response = await tools["click_element"]({"element_id": control("CheckBox"), "view": False})
                info = json.loads(response["content"][0]["text"])
                assert response.get("isError") and info["code"] == "NOT_CONFIRMED", info
                assert info["possibly_stale"] and info["route"] == "uia"
                wait(lambda: named(f"QuietTest:{state}::N"))
                shot = await run("screenshot", window_id=win.id)
                assert shot["possibly_stale"] and not shot["settled"]
                tree = await run("ui_tree", window_id=win.id)
                assert tree["possibly_stale"] and not visible and not changes
                assert windows.find_window(win.id, displays).bounds == win.bounds
                assert order() == original
                assert windows.foreground_window() == front.id and mouse.position == pointer
            # A user can still reopen the browser and interact with the page.
            wait(lambda: windows.foreground(win.id))
            time.sleep(.35)
            shot = await run("screenshot", window_id=win.id)
            assert not shot.get("possibly_stale") and shot["green"] == 0
            tree = await run("ui_tree", window_id=win.id)
            result = await run("click_element", element_id=control("CheckBox"), view=True)
            assert result["toggle_state"] == "on" and result["green"] > 10000
            await run("click_element", element_id=control("CheckBox"), view=False)
            await run("set_value", element_id=control("Edit"), value="again", view=False)
            wait(lambda: named("QuietTest:N:again:N"))
            return
        result = await run("click_element", element_id=control("CheckBox"), view=False)
        assert result["route"] == "uia"
        wait(lambda: named("QuietTest:Y::N"))
        probe = next(line.split()[0] for line in tree["elements"] if ' Button "Probe"' in line)
        invoked = await run("click_element", element_id=probe, view=False)
        assert invoked["route"] == "uia" and invoked["pattern"] == "invoke", invoked
        wait(lambda: named("QuietTest:Y:probe:N"))
        assert not changes and mouse.position == pointer and windows.foreground_window() == front.id
        result = await run("set_value", element_id=control("Edit"), value="hello", view=False)
        assert result["route"] == "uia"
        wait(lambda: named("QuietTest:Y:hello:N"))
        assert not changes
        sx, sy = win32gui.ClientToScreen(win.id, (120, 160))
        xy = [round((sx-win.bounds[0])*shot["virtual_width"]/shot["physical_width"]),
              round((sy-win.bounds[1])*shot["virtual_height"]/shot["physical_height"])]
        result = await run("scroll", coordinate=xy, screenshot_id=shot["screenshot_id"], view=False)
        wait(lambda: named("QuietTest:Y:hello:Y"))
        assert result["route"] == "uia" and not changes, result
        assert windows.foreground_window() == front.id and mouse.position == pointer
        assert overlay.status()["available"], overlay.status()
        if kind == "win32":
            # Force a real, checked click while covered. The state is polled
            # independently of the route and returned image.
            result = await run("click_element", element_id=control("CheckBox"), route="mouse", view=False)
            assert result["route"] == "borrowed"
            wait(lambda: named("QuietTest:N:hello:Y"))
            assert changes and windows.foreground_window() == front.id and mouse.position == pointer
            assert win32gui.GetWindowText(front.id) == "QuietCover:input"
            changes.clear()
            access.grant(sid, ["Notepad"])
            sequence = await run("computer_batch", actions=[
                {"action":"click_element", "element_id":control("Edit"), "route":"mouse"},
                {"action":"open_application", "app":"Notepad"}], view=False)
            assert sequence["route"] == "borrowed"
            launched = sequence["steps"][1]
            assert launched["window"]["process"].lower() == "notepad.exe"
            assert windows.foreground_window() == front.id and mouse.position == pointer
            with capsys.disabled():
                print("BACKGROUND launch including preceding click ms", round((changes[-1]-changes[0])*1000) if changes else 0)
            win32gui.PostMessage(launched["window"]["id"], 0x10, 0, 0)
        if kind == "forms":
            assert windows.foreground(win.id)
            # Probe's Invoke did not give it keyboard focus. Observe what
            # has focus now before the independent shortcut/dialog test.
            assert (await run("ui_tree", window_id=win.id))["window_id"] == win.id
            before = await run("key", text="F8", view=False)
            assert before["dialog"] and windows.foreground_window() not in (win.id, front.id)
            await run("key", text="Return", view=False)
            wait(lambda: windows.foreground_window() == win.id)
            await run("key", text="F7", view=False)
            palette = await run("screenshot", window_id=win.id)
            assert palette["window_id"] == win.id and not palette.get("dialog")
            assert any(w["title"] == "Find" for w in palette["owned_windows"])
            await run("key", text="F6", view=False)
            wait(lambda: ":closed" in win32gui.GetWindowText(win.id))
            assert windows.foreground(front.id)
            assert mouse.position == pointer
        # Exercise a native click, selection shortcut and typing in one
        # borrow. Check real application state, not the route's return code.
        access.grant(sid, [win.process], system_keys=True)
        shot = await run("screenshot", window_id=win.id)
        tree = await run("ui_tree", window_id=win.id)

        def restored():
            assert windows.foreground_window() == front.id and mouse.position == pointer
            assert win32gui.GetWindowText(front.id) == "QuietCover:input"

        def client(x, y):
            px, py = win32gui.ClientToScreen(win.id, (x, y))
            return [round((px-win.bounds[0])*shot["virtual_width"]/shot["physical_width"]),
                    round((py-win.bounds[1])*shot["virtual_height"]/shot["physical_height"])]

        updated = await run("computer_batch", actions=[
            {"action":"key", "text":"F2"},
            {"action":"set_value", "element_id":control("Edit"), "value":"changed"}], view=False)
        assert [step["route"] for step in updated["steps"]] == ["borrowed", "uia"]
        wait(lambda: ":changed:Y" in win32gui.GetWindowText(win.id))
        restored()
        changes.clear()
        rejected = await tools["computer_batch"]({"actions":[
            {"action":"click_element", "element_id":control("Edit"), "route":"mouse"},
            {"action":"type", "text":"x" * 257}], "view":False})
        error = json.loads(rejected["content"][-1]["text"])
        assert rejected.get("isError") and error["code"] == "INVALID_ARGUMENT", error
        assert not error["completed_actions"] and error["characters_sent"] == 0
        assert "set_value" in error["error"] and not changes and ":changed:Y" in win32gui.GetWindowText(win.id)
        restored()
        actions = [
            {"action":"click_element", "element_id":control("Edit"), "route":"mouse"},
            {"action":"key", "text":"Home"}, {"action":"key", "text":"shift+End"},
            {"action":"type", "text":"typed"}]
        if kind == "wpf":
            changes.clear()
            refused = await tools["computer_batch"]({"actions":actions, "view":False})
            error = json.loads(refused["content"][-1]["text"])
            assert refused.get("isError") and error["code"] == "UNSUPPORTED_CAPABILITY", error
            assert error["completed_actions"] == [] and "set_value" in error["error"]
            assert not changes and ":changed:Y" in win32gui.GetWindowText(win.id)
            set_field = await run("set_value", element_id=control("Edit"), value="typed", view=False)
            assert set_field["route"] == "uia" and set_field["confirmed"] and not changes
            wait(lambda: ":typed:Y" in win32gui.GetWindowText(win.id))
        else:
            typed = await run("computer_batch", actions=actions, view=False)
            try:
                wait(lambda: ":typed:Y" in win32gui.GetWindowText(win.id))
            except AssertionError as exc:
                raise AssertionError((kind, "typing", win32gui.GetWindowText(win.id),
                                      win32gui.GetWindowText(front.id))) from exc
            assert typed["steps"][-1]["route"] == "borrowed" and typed["steps"][-1]["confirmed"], typed
        restored()
        if kind in ("win32", "forms"):
            # The inactive thread can report no keyboard focus. Never guess
            # which edit to send a WM_CHAR to; require covered typing to work.
            if kind == "win32":
                # This fixture does not restore focus to its unmanaged Edit
                # on activation. Refuse rather than typing into its parent.
                lost = await tools["type"]({"text":"Z", "view":False})
                error = json.loads(lost["content"][0]["text"])
                assert error["code"] == "TARGET_CHANGED" and error["outcome"] == "rejected", error
                assert ":typed:Y" in win32gui.GetWindowText(win.id)
                restored()
                # These are two independent single clicks on the same pixel.
                # Keep them outside the OS double-click window, not inside
                # either loan. Observe the target again after TARGET_CHANGED.
                time.sleep(ctypes.windll.user32.GetDoubleClickTime()/1000)
                tree = await run("ui_tree", window_id=win.id)
                await run("computer_batch", actions=[
                    {"action":"click_element", "element_id":control("Edit"), "route":"mouse"},
                    {"action":"key", "text":"End"}, {"action":"type", "text":"Z"}], view=False)
            else:
                await run("type", text="Z", view=False)
            wait(lambda: ":typedZ:Y" in win32gui.GetWindowText(win.id))
            restored()
            # With an actual focused Edit, prove WM_CHAR delivery and verify
            # it does not move focus. Bare native children lose focus on
            # deactivation, so reacquire it explicitly for this case.
            if kind == "win32":
                time.sleep(ctypes.windll.user32.GetDoubleClickTime()/1000)
            assert windows.foreground(win.id)
            await run("click_element", element_id=control("Edit"), route="mouse", view=False)
            await run("key", text="End", view=False)
            posted = await run("type", text="Q", view=False)
            assert posted["route"] == "message", posted
            wait(lambda: ":typedZQ:Y" in win32gui.GetWindowText(win.id))
            assert windows.foreground_window() == win.id and mouse.position == pointer
            assert windows.foreground(front.id)
            changes.clear()
            # The bare panel has no UIA ScrollPattern. The wheel must reach
            # the panel behind the cover, with zero intervening foreground.
            wheel = await run("scroll", coordinate=client(352,236), view=False)
            assert wheel["route"] == "message", wheel
            wait(lambda: ":wheeled" in win32gui.GetWindowText(win.id))
            restored()
            assert not changes
        with capsys.disabled():
            print("BACKGROUND evidence", kind, "WPF refusal and set_value" if kind == "wpf" else "shortcut and typing")
        # F8 opens a modal native dialog in desktop apps and a page dialog
        # in browser apps. A separate tool call answers it after hand-back.
        opened = await run("key", text="F8")
        restored()
        if not web:
            assert opened["view"]["dialog"] and opened["view"]["window_id"] != win.id, opened
        if kind == "win32":
            # Windows may reactivate the MessageBox without any focused
            # control. A lost Return is always a failure; the only other
            # truthful outcome is refusal before the key goes out. The dialog
            # button must work every time, regardless of keyboard focus.
            dialog = opened["view"]["window_id"]
            presses = []
            press = safety.SafeInput.press
            def count_press(inputs, device, key):
                presses.append(str(key))
                return press(inputs, device, key)
            with monkeypatch.context() as patch:
                patch.setattr(safety.SafeInput, "press", count_press)
                answer = await run("key", text="Return", view=False, dialog_key=True)
            restored()
            if answer.get("code"):
                assert answer["dialog"] == dialog and not presses
                assert win32gui.IsWindowVisible(dialog) and not win32gui.IsWindowEnabled(win.id)
            else:
                assert presses == ["Key.enter"]
                wait(lambda: not win32gui.IsWindow(dialog) and ":answered" in win32gui.GetWindowText(win.id))
                opened = await run("key", text="F8")
                assert opened["view"]["dialog"], opened
                dialog = opened["view"]["window_id"]
                restored()
            async def command(dialog, name, *, close=True):
                changes.clear()
                buttons = await run("ui_tree", window_id=win.id)
                assert buttons["window_id"] == dialog, buttons
                item = next(line.split()[0] for line in buttons["elements"]
                            if f' Button "{name}"' in line.replace("&", ""))
                clicked = await run("click_element", element_id=item, view=False)
                with capsys.disabled():
                    print("BACKGROUND evidence", kind, name, clicked, "front", windows.foreground_window())
                assert clicked["route"] == "message" and clicked["confirmed"], clicked
                if close:
                    assert clicked["dialog_closed"] and not win32gui.IsWindow(dialog), clicked
                else:
                    assert win32gui.IsWindowVisible(dialog) and not clicked.get("dialog_closed")
                restored()
                assert not changes

            await command(dialog, "OK")
            wait(lambda: ":answered" in win32gui.GetWindowText(win.id))
            with capsys.disabled():
                print("BACKGROUND evidence", kind, "Return", "closed" if presses else "refused", "message OK closed")

            # view=False preserved the now-closed dialog's screenshot ID.
            fresh = await run("screenshot", window_id=win.id)
            assert fresh["window_id"] == win.id
            tree = await run("ui_tree", window_id=win.id)
            block = next(line.split()[0] for line in tree["elements"] if ' Button "Block"' in line)
            blocked = await run("click_element", element_id=block, route="mouse", view=False)
            assert blocked["route"] == "borrowed", blocked  # run enforces the 150 ms handback
            wait(lambda: ":unblocked" in win32gui.GetWindowText(win.id))
            restored()
            ask = next(line.split()[0] for line in tree["elements"] if ' Button "Ask"' in line)
            choice = await run("click_element", element_id=ask, route="mouse")
            assert choice["route"] == "borrowed" and choice["view"]["dialog"], choice
            restored()
            await command(choice["view"]["window_id"], "No")
            wait(lambda: ":choice:No" in win32gui.GetWindowText(win.id))

            fresh = await run("screenshot", window_id=win.id)
            assert fresh["window_id"] == win.id
            validation = await run("key", text="F9")
            assert validation["view"]["dialog"], validation
            restored()
            dialog = validation["view"]["window_id"]
            for name in ("Nested", "Custom"):
                buttons = await run("ui_tree", window_id=win.id)
                button = next(line.split()[0] for line in buttons["elements"] if f' Button "{name}"' in line)
                clicked = await run("click_element", element_id=button, view=False)
                assert clicked["route"] == "borrowed", clicked
                wait(lambda: win32gui.GetWindowText(win.id).endswith(":" + name))
                restored()
            await command(dialog, "Apply", close=False)
            wait(lambda: ":validation:1" in win32gui.GetWindowText(win.id))
            await command(dialog, "Cancel")
            assert win32gui.GetWindowText(win.id).endswith(":validation:1")

            # Without Apply, the fixture hides immediately but keeps the
            # dialog HWND alive for 150 ms. Require actual destruction too.
            await run("screenshot", window_id=win.id)
            delayed = await run("key", text="F9")
            assert delayed["view"]["dialog"], delayed
            restored()
            await command(delayed["view"]["window_id"], "Cancel")
        else:
            await run("key", text="Return", view=False)
            wait(lambda: ":answered" in win32gui.GetWindowText(win.id))
        restored()
        shot = await run("screenshot", window_id=win.id)
        with capsys.disabled():
            print("BACKGROUND evidence", kind, "dialog answered")
        await run("left_click_drag", start_coordinate=client(327, 135), coordinate=client(385, 135),
                  screenshot_id=shot["screenshot_id"], duration=.25, view=False)
        wait(lambda: ":dragged" in win32gui.GetWindowText(win.id))
        restored()
        with capsys.disabled():
            print("BACKGROUND evidence", kind, "drag")
        actions = [{"action":"right_click", "coordinate":client(327,135), "screenshot_id":shot["screenshot_id"]}]
        if not web:
            actions.append({"action":"key", "text":"Down"})
        actions.append({"action":"key", "text":"Return"})
        count = 0
        for attempt in (("cold", "warm") if kind == "wpf" else ("cold",)):
            from app.mcp.computer_use import background as bg
            existing = bg.popup_handles(win.id)
            pick = await run("computer_batch", actions=actions, view=False,
                             cold_menu=kind == "wpf" and attempt == "cold")
            picked = pick.get("navigation_sent") is not False
            if picked:
                count += 1
                label = ":picked" + (str(count) if kind == "wpf" else "")
                wait(lambda: label in win32gui.GetWindowText(win.id))
            else:
                time.sleep(.5)  # include any late popup, outside the borrow
                assert ":picked" not in win32gui.GetWindowText(win.id)
            assert not bg.popup_handles(win.id) - existing
            restored()
            with capsys.disabled():
                print("BACKGROUND evidence", kind, attempt, "picked" if picked else "no navigation, no popup")
        # Injected input from a second process is ignored by design. Simulate
        # physical movement in the hook while the real runner button is held.
        from types import SimpleNamespace
        def takeover():
            wait(lambda: ctypes.windll.user32.GetAsyncKeyState(1) & 0x8000)
            safety._mouse_filter(0x200, SimpleNamespace(time=1, flags=0, pt=SimpleNamespace(x=7, y=9)))
        interrupter = threading.Thread(target=takeover)
        interrupter.start()
        response = await tools["left_click_drag"]({"start_coordinate":client(327,135),
            "coordinate":client(384,135), "duration":1., "view":False})
        interrupter.join(5)
        assert json.loads(response["content"][0]["text"])["code"] == "USER_INTERRUPTED", response
        assert not (ctypes.windll.user32.GetAsyncKeyState(1) & 0x8000)
        assert mouse.position != pointer and windows.foreground_window() == front.id
        assert win32gui.GetWindowText(front.id) == "QuietCover:input"
    finally:
        done.set()
        await tools["release_control"]({})
        for process in (cover, target):
            if process:
                process.terminate()
                process.wait(5)
