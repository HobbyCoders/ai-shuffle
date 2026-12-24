"""Real keyboard and Start menu: only when this file is explicitly selected
in a manual windows-suite dispatch on a GitHub-hosted runner. Never on a PC.
"""
import ctypes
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
    return "tests/mcp/test_computer_use_speed_hardware.py" in event["inputs"].get("tests", "").split()


@pytest.mark.skipif(not _selected(), reason="requires explicit selection on a disposable Windows runner")
@pytest.mark.parametrize("method", ["start_menu", "apps_folder", "batch"])
async def test_notepad_speed_and_delivery(monkeypatch, capsys, method, caplog):
    import logging
    from app.mcp import computer_use_sdk as sdk
    from app.mcp.computer_use import access, scaling, windows

    caplog.set_level(logging.DEBUG, logger=windows.__name__)
    sid = "desktop-speed"
    monkeypatch.setattr("app.api.computer_use.get_computer_use_enabled", lambda: True)
    monkeypatch.setattr("app.mcp.computer_use.overlay.ensure_started", lambda: None)
    monkeypatch.setattr("app.mcp.sdk_compat.patch_sdk_server", lambda cfg, tools: {t.name: t.handler for t in tools})
    tools = sdk.create_computer_use_server(enabled=True, session_id=sid)
    assert tools
    access.grant(sid, ["Notepad"])
    user = ctypes.windll.user32

    def notepad():
        return next((w for w in windows.list_windows(scaling.enumerate_displays())
                     if w.process.lower() == "notepad.exe"), None)

    def report(label, start):
        with capsys.disabled():
            print(f"Desktop benchmark {label}: {time.perf_counter() - start:.3f}s", flush=True)

    async def run(name, **args):
        result = await tools[name](args)
        notes = [json.loads(i["text"]) for i in result["content"] if i["type"] == "text"]
        assert not result.get("isError"), notes
        return notes

    assert not notepad()
    win = None
    try:
        # Start from the desktop on the disposable runner. Its setup terminal
        # can otherwise keep foreground ownership between measurements.
        from pynput.keyboard import Controller, Key
        keys = Controller()
        with keys.pressed(Key.cmd):
            keys.tap("m")
        time.sleep(1)
        if method == "start_menu":
            # Let the disposable VM initialize its Start menu before timing.
            keys.tap(Key.cmd)
            time.sleep(1)
            assert windows.start_search_focused()
            for letter in "notepad":  # initialize Search too, without launching
                keys.tap(letter)
                time.sleep(.1)
            time.sleep(3)
            assert windows.start_search_focused()
            keys.tap(Key.esc)
            time.sleep(1)
            assert not windows.start_search_focused()
            monkeypatch.setattr(windows, "launch_app", lambda *args: False)
        start = time.perf_counter()
        if method == "batch":
            first, typed, view = await run("computer_batch", actions=[
                {"action": "open_application", "app": "Notepad"},
                {"action": "type", "text": "hello"}])
            assert first["method"] == "apps_folder" and typed["method"] == "unicode"
        else:
            first, = await run("open_application", app="Notepad", view=False)
            assert first["method"] == method, first
        report(method + " returned via " + first["method"], start)
        for _ in range(100):
            win = notepad()
            if win and win.bounds and win.foreground:
                break
            time.sleep(.05)
        assert win and win.bounds and win.foreground, win
        assert windows.foreground_window() == win.id
        report(method + " visible and focused", start)
        if method == "start_menu":
            return
        edit = user.FindWindowExW(win.id, 0, "Edit", None)
        assert edit, "Expected classic Notepad on Windows Server"
        if method == "batch":
            buf = ctypes.create_unicode_buffer(100)
            user.SendMessageW(edit, 13, len(buf), buf)
            assert buf.value == "hello"
            assert view["window_id"] == win.id
            assert view["changed"] and view["settled"], view
            return
        start = time.perf_counter()
        _, view = await run("focus_window", window_id=win.id)
        assert view["changed"] is view["settled"] is False, view
        report("no visible reaction", start)
        start = time.perf_counter()
        op = "restore" if win.state == "maximized" else "maximize"
        _, view = await run("window_control", window_id=win.id, operation=op)
        assert view["changed"] and view["settled"] and view["window_id"] == win.id, view
        report("window change and quiet view", start)
        for paced in (True, False):
            text = "Az9!+x:B_%" * 200
            start = time.perf_counter()
            result, = await run("type", text=text, paced=paced, view=False)
            assert result["method"] == ("paced" if paced else "unicode")
            buf = ctypes.create_unicode_buffer(5000)
            report(result["method"] + " enqueued", start)
            # WM_GETTEXT is synchronous and takes priority over the app's
            # queued keyboard messages. Time actual delivery, not SendInput.
            deadline = time.perf_counter() + 12
            while time.perf_counter() < deadline:
                time.sleep(.05)
                user.SendMessageW(edit, 13, len(buf), buf)  # WM_GETTEXT
                if buf.value == text:
                    break
            assert buf.value == text, len(buf.value)
            report(result["method"] + " 2000 characters", start)
            user.SendMessageW(edit, 12, 0, "")  # WM_SETTEXT
        await run("type", text="A😀!\n\tZ", view=False)
        time.sleep(.1)
        user.SendMessageW(edit, 13, len(buf), buf)
        assert buf.value == "A😀!\r\n\tZ"
        assert first["method"] == method, first
    finally:
        access.revoke(sid)
        await tools["release_control"]({})
        if win and notepad() and win.id == notepad().id:
            edit = user.FindWindowExW(win.id, 0, "Edit", None)
            if edit:
                user.SendMessageW(edit, 12, 0, "")
                user.SendMessageW(edit, 0xB9, 0, 0)  # EM_SETMODIFY
            user.PostMessageW(win.id, 0x10, 0, 0)
            for _ in range(100):
                # If Notepad still has queued input it may prompt on close.
                # Only dismiss a modal owned by the disposable test window.
                dialog = user.GetLastActivePopup(win.id)
                if dialog and dialog != win.id and user.GetWindow(dialog, 4) == win.id:
                    discard = user.GetDlgItem(dialog, 7)  # IDNO (Don't Save)
                    if discard:
                        user.PostMessageW(discard, 0xF5, 0, 0)  # BM_CLICK
                if not notepad():
                    break
                time.sleep(.05)
            assert not notepad()
