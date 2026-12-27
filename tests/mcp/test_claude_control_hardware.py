"""A Claude chat's direct control against a real full-screen window.

Real keyboard and mouse: only when this file is explicitly selected in a manual
windows-suite dispatch on a GitHub-hosted runner. Never on a PC.
"""
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest


def _selected():
    if not (sys.platform == "win32" and os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and os.getenv("RUNNER_ENVIRONMENT") == "github-hosted" and os.getenv("GITHUB_ACTIONS") == "true"):
        return False
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    return "tests/mcp/test_claude_control_hardware.py" in event["inputs"].get("tests", "").split()


pytestmark = pytest.mark.skipif(not _selected(), reason="requires explicit disposable Windows dispatch")

SID = "full-screen"
GAME = """
import sys, tkinter
root = tkinter.Tk()
root.title("FullScreenProbe")
root.attributes("-fullscreen", True)
root.configure(bg="#203040")
def note(kind, value):
    with open(sys.argv[1], "a") as log:
        log.write(f"{kind}:{value}\\n")
    root.configure(bg="#40a040" if root["bg"] == "#203040" else "#203040")
root.bind("<KeyPress>", lambda e: note("key", e.keysym))
root.bind("<Button-1>", lambda e: note("click", f"{e.x_root},{e.y_root}"))
root.after(200, root.focus_force)
root.mainloop()
"""


def _notification_state():
    import ctypes
    state = ctypes.c_int()
    return ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state)), state.value


async def _until(check, message):
    for _ in range(200):
        if value := check():
            return value
        await asyncio.sleep(.05)
    raise AssertionError(message)


async def test_direct_control_reaches_a_full_screen_app(monkeypatch, tmp_path, capsys):
    import win32api
    import win32gui
    from fluid.engine.delegated import DelegatedLoop
    from fluid.hooks.bus import HookBus
    from fluid.store.base import MemoryStore
    from fluid.tools.mcp import bridge_child
    from fluid.tools.registry import ToolCtx, ToolRegistry

    from app.core import chat_control, pc_surface, session_runtime, talk_control
    from app.core.provider.fluid_tool_bridge import register_sdk_tools
    from app.mcp import computer_use_sdk as sdk
    from app.mcp.computer_use import abort, access, safety, scaling, windows

    monkeypatch.setattr("app.api.computer_use.get_computer_use_enabled", lambda: True)
    monkeypatch.setattr("app.api.computer_use.is_dedicated_desktop", lambda: False)
    monkeypatch.setattr("app.network.control.owner_of", lambda row: None)
    monkeypatch.setattr("app.core.provider.delegated_saved_rules.saved_rule_decision", lambda *args: None)
    monkeypatch.setattr(chat_control.database, "get_session", lambda sid: {"id": sid, "mode": "code"})
    built = []
    monkeypatch.setattr("app.mcp.sdk_compat.patch_sdk_server",
                        lambda cfg, tools: built.append(tools) or {t.name: t.handler for t in tools})
    ordinary = sdk.create_computer_use_server(enabled=True, session_id="background")
    assert sdk.create_computer_use_server(enabled=True, session_id=SID)

    registry = ToolRegistry()
    register_sdk_tools(registry, "computer-use", built[-1], default_risk="write")
    loop = DelegatedLoop(store=MemoryStore(), model="example", registry=registry, ctx=ToolCtx(), hooks=HookBus())
    loop.cli_hooks_registered = True
    surface = loop.ctx.extra["primary_turn_surface"] = pc_surface.ClaudeSurface(SID, loop)
    runtime = session_runtime.SessionRuntime({"session_id": SID, "id": "turn"})
    monkeypatch.setattr(runtime, "_live_adapter", lambda: SimpleNamespace(_engine=loop))
    monkeypatch.setitem(session_runtime._live_runtimes, SID, runtime)
    await loop._start_bundled_server()  # before the turn: its tasks must not carry this turn's slot

    async def call(name, args, tid):
        loop._remember_bridge_agent(tid, None)

        def ask():
            with bridge_child.dial(loop._socket_path) as sock:
                return bridge_child.exchange(sock, {
                    "op": "call", "name": "mcp__computer-use__" + name, "arguments": args, "tool_use_id": tid,
                }, loop._bridge_token)
        return await asyncio.to_thread(ask)

    log = tmp_path / "input.log"
    log.touch()
    script = tmp_path / "game.py"
    script.write_text(GAME)
    displays = scaling.enumerate_displays()
    game = subprocess.Popen([sys.executable, script, log])
    token = talk_control.bind(runtime)
    try:
        window = await _until(lambda: next((w for w in windows.list_windows(displays)
                                            if w.title == "FullScreenProbe" and w.foreground), None),
                              "the full-screen window did not open in front")
        left, top, right, bottom = win32gui.GetWindowRect(window.id)
        monitor = win32api.GetMonitorInfo(win32api.MonitorFromWindow(window.id))["Monitor"]
        assert (left, top, right, bottom) == tuple(monitor)
        try:
            await _until(safety.presentation_busy, "not reported")
            source = "Windows"
        except AssertionError:
            # Windows Server's shell may not report full-screen apps. Stand in
            # for that one answer; the window and the input stay real.
            source = "stand-in"
            monkeypatch.setattr(safety, "presentation_busy",
                                lambda: win32gui.GetForegroundWindow() == window.id)
        with capsys.disabled():
            print("\nFULLSCREEN state", _notification_state(), "from", source, "monitor", monitor)

        # Background control: refused, and the reason is the full-screen app.
        access.grant("background", [window.app])
        await ordinary["focus_window"]({"window_id": window.id, "view": False})
        refused = json.loads((await ordinary["key"]({"text": "b", "view": False}))["content"][0]["text"])
        with capsys.disabled():
            print("\nFULLSCREEN background:", refused)
        assert refused["code"] == "FULL_SCREEN_APP" and refused["outcome"] == "rejected"
        await ordinary["release_control"]({})
        assert not log.read_text()

        # Direct control, as after the owner's own yes on the card.
        args = {"apps": [window.app], "reason": "Press a key"}
        runtime.desktop_approval = (
            chat_control.Offer("card", abort.generation(SID), surface, approved=True, call="grant"), dict(args))
        access.approve_request(SID)
        access.confirm_first_use(SID)
        granted = await call("request_access", args, "grant")
        assert not granted["is_error"], granted

        started = time.perf_counter()
        pressed = await call("computer_batch", {
            "app": window.app, "actions": [{"action": "key", "text": "i"}]}, "press")
        assert not pressed["is_error"], pressed
        await _until(lambda: "key:i" in log.read_text(), "the key did not arrive")
        assert pressed["images"]

        shot = next(json.loads(part) for part in pressed["text"].replace("}{", "}\n{").splitlines()
                    if "screenshot_id" in part)
        center = [shot["virtual_width"] // 2, shot["virtual_height"] // 2]
        clicked = await call("computer_batch", {"actions": [
            {"action": "left_click", "coordinate": center, "screenshot_id": shot["screenshot_id"]}]}, "click")
        assert not clicked["is_error"], clicked
        await _until(lambda: "click:" in log.read_text(), "the click did not arrive")
        with capsys.disabled():
            print("FULLSCREEN direct:", log.read_text().split(), "busy:", safety.presentation_busy(),
                  "seconds:", round(time.perf_counter() - started, 2))
        assert safety.presentation_busy()  # it was full screen the whole time

        # A physical Esc, as the hook delivers it, ends control for the turn.
        safety._win32_event_filter(0x100, SimpleNamespace(time=1, flags=0, vkCode=27))
        before = log.read_text()
        stopped = await call("computer_batch", {
            "app": window.app, "actions": [{"action": "key", "text": "x"}]}, "after")
        assert stopped["is_error"] and log.read_text() == before
        assert surface.cli_refusal("Bash", bridged=False, agent_id=None)
        assert not access.is_granted(SID)
    finally:
        talk_control.unbind(token)
        game.kill()
        access.revoke("background")
        access.revoke(SID)
        loop._socket_server.close()
        await loop._socket_server.wait_closed()
