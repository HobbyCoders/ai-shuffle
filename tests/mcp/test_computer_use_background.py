"""Background policy and hook tests. Never touch a real desktop."""
from types import SimpleNamespace

import pytest

from app.mcp.computer_use import background as bg, safety, uia
from app.mcp.computer_use.errors import ActionError


def test_routes():
    button = uia.Element((1,), 'Button', 'OK', actions=('invoke',))
    assert bg.pattern('Chrome_WidgetWin_1', button) == 'invoke'
    assert bg.pattern('TkTopLevel', button) is None
    assert bg.pattern('Frame', uia.Element((2,), 'MenuItem', 'Open', actions=('invoke',))) is None
    assert bg.message_allowed('Frame', 'Edit', 'type')
    assert bg.message_allowed('WindowsForms10.Window', 'WindowsForms10.EDIT.app', 'type')
    for cls in ('Chrome_WidgetWin_1', 'HwndWrapper[app]', 'TkTopLevel'):
        assert not bg.message_allowed(cls, 'Button', 'left_click')
    assert not bg.message_allowed('Frame', 'Chrome_RenderWidgetHostHWND', 'left_click')


def test_noop():
    same = uia.Element((1,), 'CheckBox', 'Yes', toggle_state='off')
    assert bg.confirm(uia.ActResult('toggle', same, same), None) is False
    assert bg.confirm(uia.ActResult('invoke', same, same), None) is None


def test_hook_ignores_injected(monkeypatch):
    monkeypatch.setattr(safety, '_physical', 0)
    safety._win32_event_filter(256, SimpleNamespace(flags=16, vkCode=1))
    safety._mouse_filter(512, SimpleNamespace(flags=1))
    assert safety._physical == 0
    safety._win32_event_filter(256, SimpleNamespace(flags=0, vkCode=1))
    assert safety._physical > 0

@pytest.fixture
def desktop(monkeypatch):
    from tests.mcp import test_computer_use_tools as base
    from app.mcp.computer_use import access, windows, window_capture
    from PIL import Image

    from app.mcp.computer_use import window_wake
    monkeypatch.setattr(window_wake, "refresh", lambda *args, **kwargs: False)
    monkeypatch.setattr(safety, "start_idle_watch", lambda: True)
    monkeypatch.setattr(safety, "hooks_ready", lambda: True)
    monkeypatch.setattr(safety, "_physical", 0)
    monkeypatch.setattr(windows, "class_name", lambda hwnd: "Chrome_WidgetWin_1")
    monkeypatch.setattr(windows, "owner_pid", lambda hwnd: 1 if hwnd == 101 else 2)
    monkeypatch.setattr(windows, "_app_pid", lambda h, cls: windows.owner_pid(h))
    monkeypatch.setattr(windows, "_frame_rect", lambda hwnd: (10, 10, 110, 60))
    monkeypatch.setattr(windows, "_api", lambda: pytest.fail("native API in unit test"))
    monkeypatch.setattr(window_capture, "capture", lambda *args: Image.new("RGB", (100, 50), "blue"))
    for d in base.desktop.__wrapped__(monkeypatch):
        access.grant("test", ["Notepad"])
        monkeypatch.setattr(windows, "start_search_focused", lambda: False)
        monkeypatch.setattr(windows, "foreground", lambda h: d.native.focused.append(h) or True)
        yield d


async def call(d, name, **args):
    import json
    return json.loads((await d.tools[name](args))["content"][0]["text"])


async def test_covered_window_and_old_ids(desktop):
    from app.mcp.computer_use import access, activity
    d = desktop
    d.uia.window_hit = 202
    assert (await call(d, "focus_window", window_id=101, view=False))["pinned"]
    shot = await call(d, "screenshot", window_id=101)
    assert shot["possibly_stale"] and not shot["settled"] and "occluded_by" not in shot
    assert (await call(d, "screenshot", window_id=101))["screenshot_id"] != shot["screenshot_id"]
    bad = await call(d, "left_click", coordinate=[12,12], screenshot_id=shot["screenshot_id"])
    assert bad["code"] == "STALE_OBSERVATION"
    assert not d.native.focused
    activity.record(1, session_id="second")
    assert (await call(d, "screenshot"))["code"] == "DESKTOP_BUSY"
    activity.finish("second")
    access.revoke("test")
    access.grant("test")
    assert (await call(d, "screenshot", window_id=101))["code"] == "PERMISSION_REQUIRED"


@pytest.mark.parametrize("change", ["pid", "grant", "noop", "ok"])
async def test_late_change_never_replays(desktop, monkeypatch, change):
    from app.mcp.computer_use import access, windows
    d = desktop
    tree = await call(d, "ui_tree", window_id=101)
    element = tree["elements"][2].split()[0]
    if change == "pid":
        d.uia.on_find = lambda: monkeypatch.setattr(windows, "owner_pid", lambda h: 2)
    if change == "grant":
        d.uia.on_find = lambda: access.revoke("test")
    if change == "noop":
        monkeypatch.setattr(d.uia, "perform", lambda *a: d.uia.performed.append(a))
    result = await call(d, "click_element", element_id=element, view=False)
    if change in ("pid", "grant"):
        assert not result["success"] and not d.uia.performed
    else:
        assert result["route"] == "uia" and len(d.uia.performed) == 1
        if change == "noop":
            assert result["code"] == "NOT_CONFIRMED" and result["outcome"] == "unknown"
        else:
            assert result["toggle_state"] == "on"
    assert not d.native.focused
    d.mouse.press.assert_not_called()


@pytest.mark.parametrize("stop", ["user", "escape", "physical", "idle", "busy", "missing"])
@pytest.mark.parametrize("during", ["wait", "borrow"])
def test_loan(monkeypatch, desktop, stop, during):
    from app.mcp.computer_use import abort, activity
    d = desktop
    inputs = safety.SafeInput("test", d.mouse, d.keyboard)
    loan = bg.Borrow(inputs, lambda mode: activity.record(1, session_id="test", mode=mode))
    activity.record(1, session_id="test")
    monkeypatch.setattr(bg, "WAIT", .01)
    if during == "wait" and stop not in ("idle", "physical"):
        monkeypatch.setattr(safety, "_physical", safety.time.monotonic())
    def disturb():
        if stop == "user":
            abort.request_stop("test", reason="user")
        elif stop == "escape":
            safety._win32_event_filter(256, SimpleNamespace(flags=0, vkCode=27))
        elif stop == "physical":
            safety._mouse_filter(513, SimpleNamespace(flags=0))
        elif stop == "missing":
            monkeypatch.setattr(safety, "hooks_ready", lambda: False)
    if during == "wait" and stop in ("user", "escape", "busy", "missing"):
        original = inputs.sleep
        monkeypatch.setattr(inputs, "sleep", lambda seconds: (disturb(), original(seconds)))
        with pytest.raises(abort.Aborted if stop in ("user", "escape") else ActionError):
            loan.begin()
        assert not inputs.sent
        return
    loan.begin()
    inputs.press(d.keyboard, "a")
    d.mouse.position = (30, 30)
    disturb()
    if stop in ("user", "escape", "physical", "missing"):
        with pytest.raises(abort.Aborted if stop in ("user", "escape") else ActionError):
            loan.finish()
        assert d.mouse.position == (30, 30)
    else:
        loan.finish()
        assert d.mouse.position == (20, 20)
    assert not inputs.held


def test_guidance(monkeypatch, desktop):
    from app.mcp import computer_use_sdk as sdk
    monkeypatch.setattr(sdk, "_windows_tools_supported", lambda: True)
    guidance = sdk.system_guidance()
    descriptions = [t.description for t in desktop.catalog.values()]
    print("guidance", len(guidance), "descriptions", sum(map(len, descriptions)))
    assert sum(map(len, descriptions)) <= 5100
    assert len(guidance.split("\n- ")) == len(set(guidance.split("\n- ")))
    assert len(guidance) <= 1990
    assert "USER_BUSY" in guidance and "Not confirmed" in guidance

async def test_system_keys_and_old_grants_still_apply(desktop):
    d = desktop
    await call(d, "focus_window", window_id=101, view=False)
    assert (await call(d, "key", text="alt+tab"))["code"] == "PERMISSION_REQUIRED"
    assert (await call(d, "computer_batch", app="Notepad", actions=[]))["code"] == "PERMISSION_REQUIRED"
    assert not d.native.focused


async def test_no_hooks_falls_back_explicitly(monkeypatch):
    from tests.mcp import test_computer_use_tools as base
    from app.mcp.computer_use import access
    from app.mcp import computer_use_sdk as sdk

    monkeypatch.setattr(safety, "start_idle_watch", lambda: False)
    for d in base.desktop.__wrapped__(monkeypatch):
        monkeypatch.setattr(sdk, "sys", SimpleNamespace(platform="win32"))
        access.grant("test", ["Notepad"])
        result = await call(d, "focus_window", window_id=101, view=False)
        assert result["mode"] == "foreground" and d.native.focused == [101]


def test_message_checks_again_before_every_character(desktop, monkeypatch):
    from app.mcp.computer_use import windows
    from unittest.mock import Mock
    win = desktop.windows[0]
    user32 = SimpleNamespace(PostMessageW=Mock(return_value=True), GetAncestor=lambda child, mode: win.id)
    monkeypatch.setattr(windows, "_api", lambda: (None,None,user32))
    monkeypatch.setattr(windows, "owner_pid", lambda h: 1)
    monkeypatch.setattr(bg, "focused_child", lambda hwnd: 55)
    monkeypatch.setattr(windows, "class_name", lambda hwnd: "Edit")
    inputs = safety.SafeInput("test", desktop.mouse, desktop.keyboard)
    def validate():
        if inputs.sent:
            raise bg.changed()
    with pytest.raises(ActionError, match="target changed"):
        bg.message(win, "Frame", "type", {"text": "ab"}, None, None, inputs, validate)
    user32.PostMessageW.assert_called_once_with(55, 0x102, ord("a"), 1)


async def test_borrow_is_shared_for_gesture(desktop, monkeypatch):
    from app.mcp.computer_use import windows
    d = desktop
    def activate(wid):
        d.native.focused.append(wid)
        for window in d.windows:
            window.foreground = window.id == wid
        return True
    monkeypatch.setattr(windows, "foreground", activate)
    await call(d, "screenshot", window_id=101)
    result = await d.tools["computer_batch"]({"actions": [
        {"action":"mouse_down", "coordinate":[30,20]},
        {"action":"mouse_move", "coordinate":[35,20]},
        {"action":"mouse_up", "coordinate":[35,20]}], "view":False})
    assert not result.get("isError"), result
    assert d.native.focused == [101,202] and d.mouse.position == (20,20)
    d.mouse.press.assert_called_once()
    d.mouse.release.assert_called_once()

async def test_typed_promotion_switches_pill_and_input_only_for_approved_turn(desktop, tmp_path, monkeypatch):
    from unittest.mock import Mock
    from app.core import talk_control
    from app.mcp.computer_use import abort, access, activity, overlay
    from tests.mcp import test_chat_control as control

    manager = overlay._OverlayManager()
    manager._draw = Mock()
    pill = Mock()
    monkeypatch.setattr(overlay, "_CallOverlay", lambda root: pill)
    d = desktop

    async def ordinary():
        access.grant("test", ["Notepad"])
        assert (await call(d, "focus_window", window_id=101, view=False))["pinned"]
        assert activity.snapshot()["mode"] == "working"
        manager._update()
        assert manager._call is None
        manager._draw.assert_called_once()
        manager._draw.reset_mock()
        await call(d, "release_control")

    await ordinary()
    for chat in control.chat.__wrapped__(d, monkeypatch):
        await control.approve(chat, tmp_path, monkeypatch, voice=False)
        assert (await call(d, "request_access", **control.ARGS))["granted_apps"] == ["Notepad"]
        promoted = await call(d, "computer_batch", app="Notepad", actions=[], progress="Checking the note")
        assert promoted["success"], promoted
        assert activity.snapshot()["mode"] == "foreground"
        manager._update()
        assert manager._call is pill
        pill.update.assert_called_once()
        manager._draw.assert_not_called()
        assert d.native.focused == [101]
    abort.resume("test")
    token = talk_control.bind(chat.runtime)
    try:
        await ordinary()
        assert d.native.focused == [101]
    finally:
        talk_control.unbind(token)

@pytest.mark.parametrize("event", ["idle", "busy", "stop", "physical", "closed", "reordered", "borrow"])
def test_browser_wake_guard(monkeypatch, event):
    import io
    from unittest.mock import Mock
    from app.mcp.computer_use import abort, windows, window_capture, window_wake as wake

    order = [[202, 2], [101, 1], [303, 3]]
    before = [*order]
    placements = []
    focus = [202]
    def activate(hwnd):
        focus.append(hwnd)
        if hwnd == 101:
            order.insert(0, order.pop(1))
        return True

    def position(hwnd, after, x, y, w, h, flags):
        assert hwnd == 101 and flags == 0x213 and (x, y, w, h) == (0, 0, 0, 0)
        placements.append(after)
        if event == "borrow" and not after:
            return True  # z-order request silently ignored
        order.remove([101,1])
        order.insert(0 if not after else 1, [101,1])
        return True

    def interrupt(seconds):
        if event == "stop":
            raise abort.Aborted()
        if event == "physical":
            safety._mouse_filter(513, SimpleNamespace(flags=0))
        if event == "closed" and [202,2] in order:
            order.remove([202,2])
        if event == "reordered":
            order[:] = [[101,1], [303,3], [202,2]]

    monkeypatch.setattr(safety, "_physical", safety.time.monotonic() if event == "busy" else 0)
    monkeypatch.setattr(safety, "hooks_ready", lambda: True)
    monkeypatch.setattr(windows, "foreground_window", lambda: focus[-1])
    monkeypatch.setattr(windows, "foreground", activate)
    monkeypatch.setattr(window_capture, "possibly_stale", lambda win: order[0][0] != win.id)
    monkeypatch.setattr(wake, "_order", lambda host: list(order))
    monkeypatch.setattr(wake, "_api", lambda: SimpleNamespace(
        SetWindowPos=position, GetWindowLongW=lambda *args: 0,
        GetForegroundWindow=lambda: focus[-1], SetForegroundWindow=activate))
    process = Mock(stdin=io.BytesIO(), poll=lambda: None)
    monkeypatch.setattr(wake, "subprocess", SimpleNamespace(PIPE=-1, DEVNULL=-3, CREATE_NO_WINDOW=0,
                                                        Popen=Mock(return_value=process)))
    def invoke():
        return wake.refresh(SimpleNamespace(id=101,pid=1), SimpleNamespace(check=Mock(),sleep=interrupt),
                            Mock(), duration=.002, borrow=Mock())
    if event == "stop":
        with pytest.raises(abort.Aborted):
            invoke()
    else:
        assert invoke() is (event in ("idle", "borrow"))
    assert focus == ([202, 101, 202] if event == "borrow" else [202])
    if event == "busy":
        assert placements == []
        wake.subprocess.Popen.assert_not_called()
    elif event in ("closed", "reordered"):
        assert placements == [0]
    else:
        assert placements == [0,202] and order == before
