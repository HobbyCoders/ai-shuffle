"""Regression timelines for desktop gestures and guardrails; no real desktop I/O."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.mcp import computer_use_sdk as sdk
from app.mcp.computer_use import abort, safety, scaling, uia, windows
from tests.mcp import test_computer_use_tools as _base

desktop = _base.desktop
payload = _base.payload


@pytest.fixture
def gesture(desktop, monkeypatch):
    events = []
    original_move = safety.SafeInput.move

    def move(self, point):
        events.append(("move", tuple(point)))
        original_move(self, point)

    def sleep(self, seconds):
        self.check()
        events.append(("sleep", seconds))

    monkeypatch.setattr(safety.SafeInput, "move", move)
    monkeypatch.setattr(safety.SafeInput, "sleep", sleep)
    for name, device in (("mouse", desktop.mouse), ("key", desktop.keyboard)):
        device.press.side_effect = lambda value, name=name: events.append((name + "_down", value))
        device.release.side_effect = lambda value, name=name: events.append((name + "_up", value))
    desktop.keyboard.type.side_effect = lambda text: events.append(("type", text))
    desktop.mouse.scroll.side_effect = lambda x, y: events.append(("scroll", x, y))
    desktop.events = events
    return desktop


@pytest.mark.parametrize("action,args", [
    ("focus_window", {"window_id": 101}),
    ("window_control", {"window_id": 101, "operation": "maximize"}),
    ("open_application", {"app": "Notepad"}),
])
@pytest.mark.parametrize("desktop", ["foreground", "background"], indirect=True)
async def test_window_changes_invalidate_coordinates(gesture, monkeypatch, action, args):
    t = gesture.tools
    await t["request_access"]({"apps": ["Notepad"], "reason": "test"})
    shot = payload(await t["screenshot"]({"window_id": 101}))["screenshot_id"]
    monkeypatch.setattr(sdk.sys, "platform", "win32")
    assert payload(await t[action](args))["success"]
    result = payload(await t["left_click"]({"coordinate": [20, 20], "screenshot_id": shot}))
    assert result["code"] == "STALE_OBSERVATION"
    gesture.mouse.press.assert_not_called()


@pytest.mark.parametrize("change", ["move", "resize", "gone"])
@pytest.mark.parametrize("desktop", ["foreground", "background"], indirect=True)
async def test_external_window_change_invalidates_mapping(gesture, change):
    t = gesture.tools
    await t["request_access"]({"apps": ["Notepad"], "reason": "test"})
    shot = payload(await t["screenshot"]({"window_id": 101}))["screenshot_id"]
    if change == "gone":
        gesture.windows.pop(0)
    else:
        bounds = (20, 10, 100, 50) if change == "move" else (10, 10, 110, 50)
        gesture.windows[0] = replace(gesture.windows[0], bounds=bounds)
    result = payload(await t["left_click"]({"coordinate": [20, 20], "screenshot_id": shot}))
    assert result["code"] == "STALE_OBSERVATION"
    gesture.mouse.press.assert_not_called()


@pytest.mark.parametrize("action,args", [("type", {"text": "no"}), ("key", {"text": "a"}),
                                        ("key_down", {"text": "shift"})])
async def test_keyboard_refuses_unrelated_focus(gesture, action, args):
    t = gesture.tools
    await t["request_access"]({"apps": ["Notepad"], "reason": "test"})
    await t["screenshot"]({"window_id": 101})  # Edge still has focus.
    assert payload(await t[action](args))["code"] == "TARGET_CHANGED"
    assert not any(e[0] in ("type", "key_down") for e in gesture.events)


async def test_keyboard_and_pointer_allow_same_process(gesture):
    t = gesture.tools
    await t["request_access"]({"apps": ["Notepad"], "reason": "test"})
    gesture.windows[1] = replace(gesture.windows[1], pid=1)
    await t["screenshot"]({"window_id": 101})
    gesture.uia.window_hit = 202
    assert payload(await t["type"]({"text": "ok"}))["success"]
    assert payload(await t["left_click"]({"coordinate": [20, 20]}))["success"]
    assert ("mouse_down", "left") in gesture.events


async def test_click_refuses_covering_unrelated_window(gesture):
    t = gesture.tools
    await t["request_access"]({"apps": ["Notepad"], "reason": "test"})
    await t["screenshot"]({"window_id": 101})
    gesture.uia.window_hit = 202
    assert payload(await t["left_click"]({"coordinate": [20, 20]}))["code"] == "TARGET_CHANGED"
    gesture.mouse.press.assert_not_called()


async def test_start_failure_never_types_name_or_enter(gesture, monkeypatch):
    t = gesture.tools
    await t["request_access"]({"apps": ["Paint"], "reason": "test"})
    monkeypatch.setattr(sdk.sys, "platform", "win32")
    monkeypatch.setattr(windows, "start_search_focused", lambda: False)
    assert payload(await t["open_application"]({"app": "Paint"}))["code"] == "FOCUS_BLOCKED"
    assert [e for e in gesture.events if e[0].startswith("key_")] == [
        ("key_down", "cmd"), ("key_up", "cmd")]
    gesture.keyboard.type.assert_not_called()


async def test_long_multiline_uses_enter_not_clipboard(gesture):
    t = gesture.tools
    await t["request_access"]({"apps": [], "reason": "test", "clipboardWrite": True})
    text = "a" * 45 + "\nb"
    assert payload(await t["type"]({"text": text}))["method"] == "paced"
    gesture.write.assert_not_called()
    events = [e for e in gesture.events if e[0] != "sleep"]
    assert events == [("type", "a")] * 45 + [("key_down", "enter"), ("key_up", "enter"), ("type", "b")]


@pytest.mark.parametrize("paced", [True, False])
async def test_long_single_line_never_overwrites_clipboard(gesture, monkeypatch, paced):
    t = gesture.tools
    await t["request_access"]({"apps": [], "reason": "test", "clipboardWrite": True})
    text = "x" * 45
    sent = []
    monkeypatch.setattr(sdk.sys, "platform", "win32")
    monkeypatch.setattr(windows, "unicode_available", lambda: True)
    monkeypatch.setattr(windows, "send_text", lambda chunk: sent.append(chunk) or 2 * len(chunk))
    result = payload(await t["type"]({"text": text, "paced": paced}))
    assert result["method"] == ("paced" if paced else "unicode")
    assert sent == ([] if paced else [text])
    assert gesture.keyboard.type.call_count == (len(text) if paced else 0)
    gesture.write.assert_not_called()


@pytest.mark.parametrize("platform, modifier", [("linux", "ctrl"), ("darwin", "cmd")])
@pytest.mark.parametrize("landed", [True, False])
async def test_paste_without_duplicate_fallback(gesture, monkeypatch, platform, modifier, landed):
    t = gesture.tools
    await t["request_access"]({"apps": [], "reason": "test", "clipboardWrite": True})
    monkeypatch.setattr(sdk.sys, "platform", platform)
    # Without Windows UIA the automatic view is the only feedback on a paste.
    monkeypatch.setattr(scaling, "settle", lambda *args, **kwargs: (landed, landed))
    text = "x" * 45
    result = await t["type"]({"text": text})
    assert payload(result)["method"] == "clipboard"
    view = json.loads(result["content"][1]["text"])
    assert view["changed"] is view["settled"] is landed
    gesture.write.assert_called_once_with(text)
    assert [e for e in gesture.events if e[0].startswith("key_")] == [
        ("key_down", modifier), ("key_down", "v"), ("key_up", "v"), ("key_up", modifier)]
    gesture.keyboard.type.assert_not_called()


async def test_window_screenshot_reports_z_order_occlusion(gesture):
    t = gesture.tools
    await t["request_access"]({"apps": ["Notepad"], "reason": "test"})
    target, cover, behind = gesture.windows
    gesture.windows[:] = [replace(cover, bounds=(20, 20, 50, 50)), target,
                          replace(behind, bounds=(20, 20, 20, 20))]
    shot = payload(await t["screenshot"]({"window_id": 101}))
    assert shot["occluded_by"] == [202]
    assert "covering windows are included" in shot["note"]
    assert "Only this window's visible part" not in shot["note"]


@pytest.mark.parametrize("action,args", [
    ("left_click", {"coordinate": [20, 20]}),
    ("scroll", {"coordinate": [20, 20], "scroll_amount": 2, "scroll_direction": "down"}),
    ("left_click_drag", {"start_coordinate": [20, 20], "coordinate": [30, 30]}),
    ("mouse_down", {"coordinate": [20, 20]}),
])
async def test_elevated_pointer_target_refused_before_press(gesture, monkeypatch, action, args):
    await gesture.tools["screenshot"]({})
    monkeypatch.setattr(windows, "window_blocks_input", lambda hwnd: True)
    assert payload(await gesture.tools[action](args))["code"] == "PERMISSION_REQUIRED"
    gesture.mouse.press.assert_not_called()
    gesture.mouse.scroll.assert_not_called()


@pytest.mark.parametrize("text,keys", [
    ("ctrl++", ["ctrl", "+"]), ("plus", ["+"]), ("minus", ["-"]),
    ("Super_L+a", ["cmd", "a"]),
])
async def test_key_spellings_send_expected_chord(gesture, text, keys):
    await gesture.tools["request_access"]({"apps": [], "reason": "test", "systemKeyCombos": True})
    assert payload(await gesture.tools["key"]({"text": text}))["success"]
    assert [e for e in gesture.events if e[0].startswith("key_")] == [
        *[("key_down", k) for k in keys], *[("key_up", k) for k in reversed(keys)]]


@pytest.mark.parametrize("args", [{"path": [[999, 20]]}, {"duration": -1}, {"hold": float("nan")},
                                   {"button": "bad"}, {"path": "bad"}])
async def test_drag_validates_all_arguments_before_press(gesture, args):
    await gesture.tools["screenshot"]({})
    result = await gesture.tools["left_click_drag"]({"coordinate": [30, 30], **args})
    assert result["isError"]
    gesture.mouse.press.assert_not_called()


async def test_drag_checks_endpoint_before_releasing(gesture):
    await gesture.tools["screenshot"]({})
    # An external move after the last model move must not be silently accepted.
    original_release = gesture.mouse.release.side_effect
    def release(button):
        assert gesture.mouse.position == (150, 80)
        original_release(button)
    gesture.mouse.release.side_effect = release
    original_move = safety.SafeInput.move
    def move(self, point):
        original_move(self, point)
        if point == (80, 40):
            gesture.mouse.position = (150, 80)
    # monkeypatch fixture is not needed outside this test's bounded context.
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(safety.SafeInput, "move", move)
        result = payload(await gesture.tools["left_click_drag"]({"coordinate": [60, 30]}))
    assert result["code"] == "POINTER_MISMATCH" and result["outcome"] == "partial"
    gesture.mouse.release.assert_called_once_with("left")


async def test_held_key_survives_other_actions_and_is_released(gesture):
    t = gesture.tools
    await t["screenshot"]({})
    assert payload(await t["key_down"]({"text": "shift"}))["success"]
    assert payload(await t["left_click"]({"text": "shift"}))["success"]
    gesture.keyboard.release.assert_not_called()
    assert payload(await t["key_up"]({"text": "shift"}))["success"]
    gesture.keyboard.release.assert_called_once_with("shift")


@pytest.mark.parametrize("text", ["ctrl", "alt", "ctrl+shift"])
@pytest.mark.parametrize("cross_call", [False, True])
async def test_stop_drag_releases_modifiers_before_escape(gesture, monkeypatch, text, cross_call):
    held_keys = set()
    escape_modifiers = []
    original_press = gesture.keyboard.press.side_effect
    original_release = gesture.keyboard.release.side_effect

    def press(key):
        if key == "esc":
            escape_modifiers.append(set(held_keys))
        held_keys.add(key)
        original_press(key)

    def release(key):
        held_keys.discard(key)
        original_release(key)

    gesture.keyboard.press.side_effect = press
    gesture.keyboard.release.side_effect = release
    await gesture.tools["screenshot"]({})
    if cross_call:
        assert payload(await gesture.tools["mouse_down"]({"text": text}))["success"]
        assert payload(await gesture.tools["mouse_move"]({"coordinate": [30, 30]}))["success"]
        abort.request_stop("test", reason="user")
    else:
        original_sleep = safety.SafeInput.sleep

        def sleep(self, seconds):
            if (self.mouse, "left") in self.held:
                abort.request_stop("test", reason="user")
            original_sleep(self, seconds)

        monkeypatch.setattr(safety.SafeInput, "sleep", sleep)
        assert (await gesture.tools["left_click_drag"]({
            "text": text, "coordinate": [30, 30]}))["isError"]
    assert escape_modifiers == [set()], "Escape must not form a held-key shortcut"
    mods = text.split("+")
    assert [e for e in gesture.events if e[0] in
            ("mouse_down", "mouse_up", "key_down", "key_up")] == [
        *[("key_down", key) for key in mods], ("mouse_down", "left"),
        *[("key_up", key) for key in reversed(mods)],
        ("key_down", "esc"), ("key_up", "esc"), ("mouse_up", "left")]


async def test_stop_drag_skips_escape_when_keyboard_release_fails(gesture, caplog):
    assert payload(await gesture.tools["mouse_down"]({"text": "ctrl"}))["success"]
    original_release = gesture.keyboard.release.side_effect

    def fail_once(key):
        original_release(key)
        gesture.keyboard.release.side_effect = original_release
        raise RuntimeError("Keyboard release failed")

    gesture.keyboard.release.side_effect = fail_once
    abort.request_stop("test", reason="user")
    assert [e for e in gesture.events if e[0] in
            ("mouse_down", "mouse_up", "key_down", "key_up")] == [
        ("key_down", "ctrl"), ("mouse_down", "left"),
        ("key_up", "ctrl"), ("mouse_up", "left"), ("key_up", "ctrl")]
    assert "Skipping Escape drag cancellation" in caplog.text
    gesture.mouse.release.assert_called_once_with("left")


@pytest.mark.parametrize("reason", ["escape", "completed"])
async def test_physical_escape_and_turn_end_do_not_inject_escape(gesture, reason):
    await gesture.tools["screenshot"]({})
    assert payload(await gesture.tools["mouse_down"]({}))["success"]
    assert payload(await gesture.tools["mouse_move"]({"coordinate": [30, 30]}))["success"]
    if reason == "escape":
        assert abort.stop_active("escape") == 1
    else:
        abort.request_stop("test", reason=reason)
    assert [e for e in gesture.events if e[0] in
            ("mouse_down", "mouse_up", "key_down", "key_up")] == [
        ("mouse_down", "left"), ("mouse_up", "left")]


@pytest.mark.parametrize("failure", ["press", "release"])
async def test_stop_drag_escape_failure_still_releases_button(gesture, caplog, failure):
    await gesture.tools["mouse_down"]({})
    original = getattr(gesture.keyboard, failure).side_effect

    def fail(key):
        original(key)
        getattr(gesture.keyboard, failure).side_effect = original
        raise RuntimeError("Escape injection failed")

    getattr(gesture.keyboard, failure).side_effect = fail
    abort.request_stop("test", reason="user")
    expected = [("mouse_down", "left"), ("key_down", "esc"), ("key_up", "esc")]
    if failure == "release":
        expected += [("key_up", "esc")]  # emergency cleanup retries the failed release
    expected += [("mouse_up", "left")]
    assert [e for e in gesture.events if e[0] in
            ("mouse_down", "mouse_up", "key_down", "key_up")] == expected
    assert "Escape" in caplog.text
    gesture.mouse.release.assert_called_once_with("left")


@pytest.mark.parametrize("end", ["error", "stop", "completed", "release_control"])
async def test_cross_call_keys_and_buttons_cleanup(gesture, end):
    t = gesture.tools
    await t["key_down"]({"text": "ctrl"})
    await t["mouse_down"]({"button": "right"})
    if end == "error":
        assert (await t["key"]({"text": "not_a_key"}))["isError"]
    elif end == "release_control":
        await t[end]({})
    else:
        abort.request_stop("test", reason=end)
    assert [e for e in gesture.events if e[0] in
            ("mouse_down", "mouse_up", "key_down", "key_up")] == [
        ("key_down", "ctrl"), ("mouse_down", "right"),
        *([("key_up", "ctrl"), ("key_down", "esc"), ("key_up", "esc"),
           ("mouse_up", "right")] if end == "stop" else
          [("mouse_up", "right"), ("key_up", "ctrl")])]


async def test_cross_call_system_key_grant_and_escape_refusals(gesture, monkeypatch):
    t = gesture.tools
    assert payload(await t["key_down"]({"text": "Super_L"}))["code"] == "PERMISSION_REQUIRED"
    await t["key_down"]({"text": "alt"})
    assert payload(await t["key_down"]({"text": "Tab"}))["code"] == "PERMISSION_REQUIRED"
    assert ("key_down", "tab") not in gesture.events
    await t["key_down"]({"text": "ctrl"})
    assert payload(await t["key_down"]({"text": "alt"}))["code"] == "PERMISSION_REQUIRED"
    monkeypatch.setattr(safety, "_x11", lambda: True)
    assert payload(await t["key_down"]({"text": "Escape"}))["code"] == "UNSUPPORTED_CAPABILITY"
    assert ("key_down", "esc") not in gesture.events


def test_related_windows_allow_owned_popup_not_unrelated_process(monkeypatch):
    # Native relationship helper, with all Win32 calls replaced by plain fakes.
    api = SimpleNamespace(GetWindow=lambda hwnd, flag: {303: 101}.get(hwnd, 0))
    monkeypatch.setattr(windows.sys, "platform", "win32")
    monkeypatch.setattr(windows, "_api", lambda: (None, None, api))
    monkeypatch.setattr(windows, "_pid", lambda hwnd: {101: 1, 202: 2, 303: 3}[hwnd])
    monkeypatch.setattr(windows, "find_window", lambda hwnd, displays: SimpleNamespace(pid={101: 1, 202: 2, 303: 3}[hwnd]))
    assert windows.related_window(101, 303, [])
    assert not windows.related_window(101, 202, [])
    assert not windows.related_window(303, 101, [])


@pytest.mark.parametrize("process,expected", [("StartMenuExperienceHost.exe", True),
    ("SearchHost.exe", True), ("notepad.exe", False), ("explorer.exe", False)])
def test_start_search_detection_uses_foreground_process_not_title(monkeypatch, process, expected):
    monkeypatch.setattr(windows, "foreground_window", lambda: 99)
    monkeypatch.setattr(windows, "_pid", lambda hwnd: 1)
    monkeypatch.setattr(windows, "_exe_path", lambda pid: process)
    monkeypatch.setattr(windows, "_api", lambda: (None, None, SimpleNamespace(GetClassNameW=None)))
    monkeypatch.setattr(windows, "_text", lambda fn, hwnd, size: "CabinetWClass")
    assert windows.start_search_focused() is expected


@pytest.mark.parametrize("password,readable", [(False, True), (True, True), (False, False)])
def test_focused_value_producer_uses_unclipped_value_and_never_reads_password(password, readable):
    reads = []
    text = "x" * 5000
    def get(prop):
        reads.append(prop)
        return {uia._P_PASSWORD: password, uia._P_HAS_VALUE: readable,
                uia._P_RUNTIME_ID: [1, 2], uia._P_VALUE: text}[prop]
    provider = uia.ComProvider.__new__(uia.ComProvider)
    provider.auto = SimpleNamespace(GetFocusedElement=lambda: SimpleNamespace(GetCurrentPropertyValue=get))
    if not password and readable:
        assert provider.focused_value() == ((1, 2), text)
    else:
        assert provider.focused_value() is None
        assert uia._P_VALUE not in reads


async def test_native_click_failure_releases_button_and_modifiers(gesture, monkeypatch):
    await gesture.tools["screenshot"]({})
    monkeypatch.setattr(sdk.sys, "platform", "darwin")
    gesture.mouse.click.side_effect = RuntimeError("native click failed after press")
    assert (await gesture.tools["double_click"]({"coordinate": [20, 20], "text": "shift"}))["isError"]
    gesture.mouse.release.assert_called_once_with("left")
    gesture.keyboard.release.assert_called_once_with("shift")


@pytest.mark.parametrize("action,args", [("left_click", {}),
    ("left_click_drag", {"coordinate": [20, 20]})])
async def test_current_pointer_outside_screenshot_is_refused(gesture, action, args):
    await gesture.tools["screenshot"]({})
    gesture.mouse.position = (-200, 0)
    assert payload(await gesture.tools[action](args))["code"] == "INVALID_ARGUMENT"
    gesture.mouse.press.assert_not_called()


@pytest.mark.parametrize("modifier,text", [("alt", "\t"), ("ctrl", "a"), ("cmd", "r")])
async def test_type_with_held_system_modifier_requires_grant(gesture, modifier, text):
    t = gesture.tools
    if modifier == "cmd":
        await t["request_access"]({"apps": [], "reason": "test", "systemKeyCombos": True})
    await t["key_down"]({"text": modifier})
    if modifier == "cmd":
        # Simulate an earlier grant no longer being available to this held input.
        from app.mcp.computer_use import access
        access.revoke("test")
        access.grant("test")
    result = payload(await t["type"]({"text": text}))
    assert result["code"] == "PERMISSION_REQUIRED" and result["outcome"] == "partial"
    assert not any(e[0] == "type" or e == ("key_down", "tab") for e in gesture.events)
    gesture.keyboard.release.assert_called_with(modifier)


@pytest.mark.parametrize("action,args", [
    ("left_mouse_down", {}), ("left_click", {"coordinate": [20, 20]}),
    ("right_click", {"coordinate": [20, 20]}), ("double_click", {"coordinate": [20, 20]}),
    ("left_click_drag", {"coordinate": [20, 20]}),
    ("scroll", {"coordinate": [20, 20], "scroll_direction": "down", "scroll_amount": 1})])
async def test_pointer_modifiers_enforce_system_grant(gesture, action, args):
    await gesture.tools["screenshot"]({})
    result = payload(await gesture.tools[action]({**args, "text": "Super_L"}))
    assert result["code"] == "PERMISSION_REQUIRED"
    gesture.mouse.press.assert_not_called()
    gesture.keyboard.press.assert_not_called()
    gesture.mouse.scroll.assert_not_called()


async def test_window_moving_drag_succeeds_then_next_action_is_stale(gesture, monkeypatch):
    t = gesture.tools
    await t["request_access"]({"apps": ["Notepad"], "reason": "test"})
    shot = payload(await t["screenshot"]({"window_id": 101}))["screenshot_id"]
    original = safety.SafeInput.press
    def press(self, device, key):
        original(self, device, key)
        if device is self.mouse:
            gesture.windows[0] = replace(gesture.windows[0], bounds=(30, 10, 100, 50))
    monkeypatch.setattr(safety.SafeInput, "press", press)
    result = payload(await t["left_click_drag"]({"start_coordinate": [5, 2],
                                               "coordinate": [20, 2], "screenshot_id": shot}))
    assert result["success"]
    next_action = payload(await t["left_click"]({"coordinate": [20, 2], "screenshot_id": shot}))
    assert next_action["code"] == "STALE_OBSERVATION" and next_action["outcome"] == "rejected"
    gesture.mouse.press.assert_called_once_with("left")


@pytest.mark.parametrize("action,args", [
    ("left_click_drag", {"coordinate": [30, 20]}),
    ("scroll", {"coordinate": [20, 20], "scroll_amount": 2, "scroll_direction": "down"})])
async def test_mid_gesture_target_change_reports_partial(gesture, monkeypatch, action, args):
    t = gesture.tools
    await t["screenshot"]({})
    if action == "left_click_drag":
        original = gesture.mouse.press.side_effect
        def press(button):
            original(button)
            monkeypatch.setattr(windows, "window_blocks_input", lambda hwnd: True)
        gesture.mouse.press.side_effect = press
    else:
        original = gesture.mouse.scroll.side_effect
        def scroll(x, y):
            original(x, y)
            monkeypatch.setattr(windows, "window_blocks_input", lambda hwnd: True)
        gesture.mouse.scroll.side_effect = scroll
    result = payload(await t[action](args))
    assert result["code"] == "PERMISSION_REQUIRED" and result["outcome"] == "partial"


@pytest.mark.parametrize("pin", ["ui_tree", "zoom", "click_element"])
async def test_full_display_mapping_allows_shell_click_after_pin(gesture, pin):
    t = gesture.tools
    await t["request_access"]({"apps": ["Notepad"], "reason": "test"})
    await t["screenshot"]({})
    if pin == "click_element":
        tree = payload(await t["ui_tree"]({"window_id": 101}))
        assert payload(await t[pin]({"element_id": tree["elements"][0].split()[0], "view": False}))["success"]
    else:
        assert payload(await t[pin]({"window_id": 101}))["success"]
    gesture.uia.window_hit = 999
    assert payload(await t["left_click"]({"coordinate": [140, 70]}))["success"]
    # A full-display observation is also the documented way to clear keyboard pinning.
    assert payload(await t["type"]({"text": "no"}))["code"] == "TARGET_CHANGED"
    await t["screenshot"]({})
    assert payload(await t["type"]({"text": "ok"}))["success"]


async def test_system_grant_allows_authorized_pointer_and_typed_chords(gesture):
    t = gesture.tools
    await t["request_access"]({"apps": [], "reason": "test", "systemKeyCombos": True})
    await t["screenshot"]({})
    assert payload(await t["mouse_down"]({"text": "cmd"}))["success"]
    assert payload(await t["type"]({"text": "r"}))["success"]
    assert ("key_down", "cmd") in gesture.events and ("type", "r") in gesture.events
    await t["mouse_up"]({})


@pytest.mark.parametrize("action", ["open_application", "focus_window", "click_element", "set_value"])
@pytest.mark.parametrize("held", ["alt", "ctrl+shift", "shift", "a", "cmd"])
@pytest.mark.parametrize("system_grant", [False, True])
async def test_implicit_input_actions_refuse_held_keys(gesture, monkeypatch, action, held, system_grant):
    from app.mcp.computer_use import access
    t = gesture.tools
    await t["request_access"]({"apps": ["Notepad", "Paint"], "reason": "test", "systemKeyCombos": True})
    await t["screenshot"]({})
    tree = payload(await t["ui_tree"]({"window_id": 101}))
    element = tree["elements"][0].split()[0]  # Edit: click_element uses its mouse fallback
    monkeypatch.setattr(windows, "foreground_window", lambda: 101)
    assert payload(await t["key_down"]({"text": held}))["success"]
    if not system_grant:
        access.revoke("test")
        access.grant("test", apps=["Notepad", "Paint"])
    gesture.events.clear()
    gesture.native.nudge = True
    args = {"open_application": {"app": "Paint\t" if held == "alt" else "Paint"},
            "focus_window": {"window_id": 101}, "click_element": {"element_id": element},
            "set_value": {"element_id": element, "value": "no"}}[action]
    result = payload(await t[action](args))
    assert result["code"] == "PERMISSION_REQUIRED" and result["outcome"] == "partial"
    assert "release held keys or buttons first" in result["error"].lower()
    assert gesture.native.focused == [] and gesture.uia.performed == []
    gesture.mouse.press.assert_not_called()
    assert gesture.events == [("key_up", key) for key in reversed(held.split("+"))]


@pytest.mark.parametrize("control", ["\t", "\n", "\r", "\x00", "\x7f", "\x85"])
async def test_open_application_rejects_control_characters(gesture, control):
    t = gesture.tools
    await t["request_access"]({"apps": ["Paint"], "reason": "test"})
    result = payload(await t["open_application"]({"app": "Paint" + control}))
    assert result["code"] == "INVALID_ARGUMENT" and result["outcome"] == "rejected"
    assert "control characters" in result["error"]
    assert gesture.native.focused == [] and gesture.events == []


@pytest.mark.parametrize("action", ["mouse_move", "mouse_up"])
async def test_paired_drag_keeps_screenshot_id_checks_and_reports_cleanup(gesture, action):
    t = gesture.tools
    await t["request_access"]({"apps": ["Notepad"], "reason": "test"})
    await t["screenshot"]({"window_id": 101})
    await t["mouse_down"]({"coordinate": [5, 2]})
    gesture.windows[0] = replace(gesture.windows[0], bounds=(30, 10, 100, 50))
    gesture.events.clear()
    result = payload(await t[action]({"coordinate": [20, 2], "screenshot_id": "obsolete"}))
    assert result["code"] == "STALE_OBSERVATION" and result["outcome"] == "partial"
    assert gesture.events == [("mouse_up", "left")]
