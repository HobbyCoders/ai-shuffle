"""Call-local desktop authority, using only synthetic displays and fake input."""

from types import SimpleNamespace

import pytest

import app.core
from app.core.provider import delegated_saved_rules
from app.mcp import computer_use_sdk as sdk
from app.mcp.computer_use import abort, access, windows
from tests.mcp import test_computer_use_tools as fixtures

desktop_fixture = fixtures.desktop
payload = fixtures.payload
REQUEST = {"apps": ["Notepad"], "reason": "Write a note"}


class Lease:
    paused = False

    def __init__(self):
        self.apps = set()

    def grant(self, apps):
        if self.paused or "*" in apps:
            raise ValueError("invalid grant")
        self.apps.update(apps)
        return self.info()

    def info(self):
        if self.apps:
            return {"apps": sorted(self.apps), "clipboard_read": False,
                    "clipboard_write": False, "system_keys": False}
        return None


@pytest.fixture(autouse=True)
def call(monkeypatch):
    state = SimpleNamespace(lease=Lease(), denied=None)
    state.current = lambda sid: state.lease if sid == "test" else None
    monkeypatch.setattr(app.core, "talk_control", state, raising=False)
    monkeypatch.setattr(delegated_saved_rules, "saved_rule_decision",
                        lambda sid, profile, name, data: "deny" if name == state.denied else None)
    return state


@pytest.fixture
def pc(desktop_fixture):
    access.grant("test", ["Microsoft Edge"], clipboard_read=True, clipboard_write=True,
                 system_keys=True)
    return desktop_fixture


async def test_grants_never_cross_between_talk_and_normal_calls(pc, call):
    tools = pc.tools
    before = access.info("test")
    assert not payload(await tools["list_granted_applications"]({}))["apps"]
    assert (await tools["screenshot"]({}))["isError"]
    assert not pc.captures
    assert payload(await tools["request_access"](REQUEST))["granted_apps"] == ["Notepad"]
    listed = payload(await tools["list_windows"]({}))["windows"]
    assert [w["id"] for w in listed if w["granted"]] == [101]
    for action in ("focus_window", "screenshot", "zoom"):
        assert (await tools[action]({"window_id": 202}))["isError"]
    more = await tools["request_access"](REQUEST | {"apps": ["Calculator"]})
    assert payload(more)["granted_apps"] == ["Calculator", "Notepad"]
    assert access.info("test") == before
    call.lease = None
    assert payload(await tools["list_granted_applications"]({}))["apps"] == ["Microsoft Edge"]
    assert (await tools["focus_window"]({"window_id": 101}))["isError"]
    assert payload(await tools["focus_window"]({"window_id": 202}))["success"]


async def test_first_use_does_not_touch_receipts(pc):
    access.revoke("test")
    access.approve_request("test")
    access.confirm_first_use("test")
    for extra in ({"apps": []}, {"apps": ["*"]}, {"clipboardWrite": True},
                  {"clipboardRead": True}, {"systemKeyCombos": True}):
        assert (await pc.tools["request_access"](REQUEST | extra))["isError"]
    assert payload(await pc.tools["request_access"](REQUEST))["success"]
    assert not access.is_granted("test")
    assert access.consume_request_approval("test")
    assert access.consume_first_use_confirmation("test")


async def test_only_named_target_takes_input_even_after_full_screen_shot(pc, monkeypatch):
    tools = pc.tools
    await tools["request_access"](REQUEST)
    await tools["screenshot"]({})
    monkeypatch.setattr(windows, "foreground_window", lambda: 202)
    pc.uia.window_hit = 202
    for action, args in [("type", {"text": "note"}), ("key", {"text": "a"}),
                         ("mouse_move", {"coordinate": [20, 20]}), ("left_click", {})]:
        assert (await tools[action](args))["isError"]
    pc.keyboard.type.assert_not_called()
    pc.mouse.press.assert_not_called()
    assert not pc.native.focused
    monkeypatch.setattr(windows, "foreground_window", lambda: 101)
    monkeypatch.setattr(sdk, "sys", SimpleNamespace(platform="win32"))
    assert (await tools["open_application"]({"app": "Notepad!"}))["isError"]
    assert payload(await tools["open_application"]({"app": "Notepad"}))["success"]
    assert pc.native.focused == [101]
    assert payload(await tools["type"]({"text": "ok"}))["method"] == "paced"
    assert pc.keyboard.type.call_count == 2


async def test_launch_a_new_app_without_any_session_permission(pc, monkeypatch):
    access.revoke("test")
    monkeypatch.setattr(sdk, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(sdk.safety.SafeInput, "sleep", lambda self, duration: self.check())
    tools = pc.tools
    result = await tools["request_access"](REQUEST | {"apps": ["Paint"]})
    assert payload(result)["granted_apps"] == ["Paint"]
    assert not access.is_granted("test")
    result = await tools["open_application"]({"app": "Paint"})
    assert payload(result)["method"] == "start_menu"
    assert "".join(c.args[0] for c in pc.keyboard.type.call_args_list) == "Paint"
    assert pc.keyboard.press.call_args.args == ("enter",)
    pc.write.assert_not_called()


async def test_bypass_and_batches_cannot_extend_the_call(pc, call):
    tools = pc.tools
    await tools["request_access"](REQUEST)
    await tools["focus_window"]({"window_id": 101})
    for step in [{"action": "read_clipboard"}, {"action": "write_clipboard", "text": "x"},
                 {"action": "key", "text": "ctrl+v"}, {"action": "key", "text": "alt+tab"},
                 {"action": "focus_window", "window_id": 202}]:
        result = await tools["computer_batch"]({"actions": [step]})
        assert result["isError"] and payload(result)["code"] == "PERMISSION_REQUIRED"
    pc.read.assert_not_called()
    pc.write.assert_not_called()
    pc.keyboard.press.assert_not_called()
    call.denied = "mcp__computer-use__type"
    result = await tools["computer_batch"]({"actions": [{"action": "type", "text": "x"}]})
    assert "saved rule" in payload(result)["error"]
    pc.keyboard.type.assert_not_called()


async def test_pause_blocks_reads_and_input_but_never_cleanup(pc, call):
    await pc.tools["request_access"](REQUEST)
    call.lease.paused = True
    for action in ("request_access", "list_granted_applications", "screenshot", "list_displays",
                   "switch_display", "list_windows", "wait", "computer_batch", "type"):
        result = await pc.tools[action](REQUEST)
        assert result["isError"] and "paused" in payload(result)["error"]
    assert not pc.captures
    assert payload(await pc.tools["release_control"]({}))["success"]


async def test_correction_during_batch_invalidates_worker(pc, call, monkeypatch):
    await pc.tools["request_access"](REQUEST)

    def pause(*args):
        call.lease.paused = True
        abort.cancel_inflight("test")
        return []

    monkeypatch.setattr(windows, "list_windows", pause)
    result = await pc.tools["computer_batch"]({"actions": [
        {"action": "list_windows"}, {"action": "screenshot"},
    ]})
    assert result["isError"]
    assert not pc.captures


async def test_observations_do_not_cross_authorities(pc, call):
    tools = pc.tools
    await tools["request_access"](REQUEST)
    screenshot = payload(await tools["screenshot"]({}))
    call.lease = None
    result = await tools["left_click"]({"coordinate": [20, 20],
                                        "screenshot_id": screenshot["screenshot_id"]})
    assert result["isError"]
    pc.mouse.press.assert_not_called()


async def test_revoked_during_rule_lookup_never_uses_session_grant(pc, call, monkeypatch):
    await pc.tools["request_access"](REQUEST)

    def revoke(*args):
        call.lease = None

    monkeypatch.setattr(delegated_saved_rules, "saved_rule_decision", revoke)
    assert (await pc.tools["screenshot"]({}))["isError"]
    assert not pc.captures
