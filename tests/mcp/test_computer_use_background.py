"""Background policy and hook tests. Never touch a real desktop."""
from types import SimpleNamespace

import pytest

from app.mcp.computer_use import background as bg, safety, uia
from app.mcp.computer_use.errors import ActionError
from app.mcp.sdk_compat import patch_sdk_server


def test_routes():
    button = uia.Element((1,), 'Button', 'OK', actions=('invoke',))
    assert bg.pattern('Chrome_WidgetWin_1', button) == 'invoke'
    assert bg.pattern('TkTopLevel', button) is None
    assert bg.pattern('Frame', uia.Element((2,), 'MenuItem', 'Open', actions=('invoke',))) is None
    assert not bg.message_allowed('WindowsForms10.Window', 'WindowsForms10.Window.app', 'right_click')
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
    safety._win32_event_filter(256, SimpleNamespace(time=1, flags=16, vkCode=1))
    safety._mouse_filter(512, SimpleNamespace(time=1, flags=1))
    assert safety._physical == 0
    safety._win32_event_filter(256, SimpleNamespace(time=1, flags=0, vkCode=1))
    assert safety._physical > 0

@pytest.fixture
def desktop(monkeypatch):
    from tests.mcp import test_computer_use_tools as base
    from app.mcp.computer_use import access
    for d in base.desktop.__wrapped__(monkeypatch, SimpleNamespace(param="background")):
        access.grant("test", ["Notepad"])
        yield d


async def call(d, name, **args):
    import json
    return json.loads((await d.tools[name](args))["content"][0]["text"])


async def test_covered_browser_never_replays_even_if_the_property_changes(desktop):
    import json

    desktop.uia.window_hit = 202
    result = await desktop.tools["screenshot"]({"window_id": 101, "include_elements": True})
    shot, tree = [json.loads(item["text"]) for item in result["content"] if item["type"] == "text"]
    assert shot["possibly_stale"] and tree["possibly_stale"]
    element = tree["elements"][2].split()[0]
    click = await call(desktop, "click_element", element_id=element, view=False)
    assert click["code"] == "NOT_CONFIRMED" and click["possibly_stale"] and click["route"] == "uia"
    assert not desktop.native.focused and len(desktop.uia.performed) == 1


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


@pytest.mark.parametrize("mode", ["working", "waiting", "paused", "borrowing", "foreground"])
async def test_escape_follows_real_input_only(desktop, monkeypatch, mode):
    from app.api import computer_use as api
    from app.mcp.computer_use import abort, access, activity

    monkeypatch.setattr(api, "computer_use_available", lambda: (True, "ok"))
    monkeypatch.setattr(api, "get_computer_use_input_mode", lambda: "shared_desktop")
    activity.record(None, session_id="test", mode=mode)
    armed = mode in ("foreground", "borrowing")
    event = SimpleNamespace(time=1, flags=16, vkCode=27)
    assert safety._win32_event_filter(0x100, event)  # injected, never a stop
    assert not abort.is_stopped("test")
    query = api.PanelQuery(session_id="test")
    assert (await api._status(query)).escape_available is armed
    with monkeypatch.context() as hooks:
        hooks.setattr(safety, "escape_available", lambda: False)
        assert not (await api._status(query)).escape_available
    event.flags = 0
    assert safety._win32_event_filter(0x100, event)  # the app receives it too
    assert abort.is_stopped("test") is armed
    assert access.is_granted("test") is not armed
    if not armed:
        assert activity.snapshot()["mode"] == mode
        assert abort.stop_active("user") == 1
        assert abort.is_stopped("test")


def test_cancelled_borrow_does_not_leave_escape_armed(desktop):
    from app.mcp.computer_use import abort, activity

    activity.record(1, session_id="test", mode="borrowing")
    activity.idle("test")  # cleanup after cancellation can no longer record an action
    assert not safety.escape_armed(activity.snapshot())
    assert safety._win32_event_filter(0x100, SimpleNamespace(time=1, flags=0, vkCode=27))
    assert not abort.is_stopped("test")


def test_escape_stops_only_the_borrower(desktop, monkeypatch):
    from app.mcp.computer_use import abort, activity

    monkeypatch.setattr(activity, "_sessions", {})
    activity.record(1, session_id="test", mode="borrowing")
    activity.record(1, session_id="other", mode="working")
    assert safety._win32_event_filter(0x100, SimpleNamespace(time=1, flags=0, vkCode=27))
    assert abort.stop_reason("test") == "escape"
    assert activity.active_sessions() == ["other"]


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
            safety._win32_event_filter(256, SimpleNamespace(time=1, flags=0, vkCode=27))
        elif stop == "physical":
            safety._mouse_filter(512, SimpleNamespace(time=1, flags=0, pt=SimpleNamespace(x=7, y=9)))
        elif stop == "missing":
            monkeypatch.setattr(safety, "hooks_ready", lambda: False)
    if during == "wait" and stop in ("user", "escape", "busy", "missing"):
        original = inputs.sleep
        monkeypatch.setattr(inputs, "sleep", lambda seconds: (disturb(), original(seconds)))
        with pytest.raises(abort.Aborted if stop == "user" else ActionError) as exc:
            loan.begin()
        if stop == "escape":
            assert exc.value.code == "USER_BUSY" and not abort.is_stopped("test")
        assert not inputs.sent
        return
    loan.begin()
    from app.mcp.computer_use import windows
    loan.target = 101, 1
    assert windows.foreground(101)
    inputs.press(d.keyboard, "a")
    d.mouse.position = (30, 30)
    disturb()
    if stop == "escape":
        with pytest.raises(abort.Aborted):
            inputs.press(d.keyboard, "b")
        d.keyboard.press.assert_called_once_with("a")
        d.keyboard.release.assert_called_once_with("a")
    if stop in ("user", "escape", "physical", "missing"):
        with pytest.raises(abort.Aborted if stop in ("user", "escape") else ActionError):
            loan.finish()
        assert d.mouse.position == ((30, 30) if stop in ("physical", "missing") else (20, 20))
    else:
        loan.finish()
        assert d.mouse.position == (20, 20)
    assert not inputs.held
    assert windows.foreground_window() == 202


@pytest.mark.parametrize("value", ["x" * 250, "line one\nline two"])
def test_value_matches_full_text_on_provider_thread(value):
    el = uia.Element((1,), "Edit", "Title", value=uia.clip(value))
    for ending in ("\r", "\r\n"):
        assert uia.value_matches(None, None, uia.Element((1,), "Edit", "Title", value=value.replace("\n", ending)), value)
    for actual, expected in [(value, True), (value.replace("\n", " ") if "\n" in value else value + "x", False)]:
        assert uia.value_matches(SimpleNamespace(), None, uia.Element((1,), "Edit", "Title", value=actual), value) is expected
        assert bg.confirm(uia.ActResult("set_value", el, el, expected), value) is expected


@pytest.mark.parametrize("case", ["refused", "held", "failed_restore", "switched"])
async def test_real_focus_boundaries(monkeypatch, desktop, case):
    from app.mcp.computer_use import windows
    d = desktop
    await call(d, "focus_window", window_id=101, view=False)
    if case == "held":
        d.native.held = True
        monkeypatch.setattr(bg, "WAIT", .01)
    elif case == "switched":
        d.keyboard.press.side_effect = lambda key: windows.foreground(303)
    else:
        d.native.refuse.add(101 if case == "refused" else d.native.last_input)
    result = await call(d, "key", text="a", view=False)
    if case == "switched":
        assert windows.foreground_window() == 303
    else:
        assert result["code"] == ("USER_BUSY" if case == "held" else "FOCUS_BLOCKED"), result
        assert d.keyboard.press.called == (case == "failed_restore")


async def test_refuse_typing_into_an_unknown_menu(desktop):
    import json
    await call(desktop, "screenshot", window_id=101)
    response = await desktop.tools["computer_batch"]({"actions":[
        {"action":"right_click", "coordinate":[15,10]}, {"action":"type", "text":"x"}], "view":False})
    error = json.loads(response["content"][-1]["text"])
    assert error["code"] == "INVALID_ARGUMENT" and not error["completed_actions"]
    desktop.mouse.press.assert_not_called()
    desktop.keyboard.type.assert_not_called()


def test_menu_navigation_waits_for_popup_and_dismissal(desktop, monkeypatch):
    loan = bg.Borrow(SimpleNamespace(check=lambda: None, sleep=lambda seconds: None), lambda state: None)
    loan.target = 101, desktop.windows[0].pid
    loan.deadline = bg.time.perf_counter() + .2
    loan.popups = {202}
    loan.read_back = False
    frames = iter([{202}, {202, 303}, {202, 303}, {202}])
    monkeypatch.setattr(bg, "popup_handles", lambda hwnd: next(frames))
    monkeypatch.setattr(bg.windows, "foreground_window", lambda: 101)
    monkeypatch.setattr(bg.windows, "owner_pid", lambda hwnd: loan.target[1])
    loan.popup = loan.page_menu = None
    loan.menu_ready()
    loan.wait_for_dismissal()
    assert loan.read_back and not list(frames)
    loan.deadline = bg.time.perf_counter() - .01
    with pytest.raises(ActionError) as exc:
        loan.menu_ready()
    assert exc.value.payload()["navigation_sent"] is False
    assert "remain open" in str(exc.value)
    # A menu can also appear just as the budget runs out, before the next key.
    with pytest.raises(ActionError, match="remain open"):
        loan.check_deadline()
    monkeypatch.setattr(bg, "popup_handles", lambda hwnd: {202, 303})
    monkeypatch.setattr(bg.windows, "owner_pid", lambda hwnd: 88 if hwnd == 303 else loan.target[1])
    with pytest.raises(ActionError, match="target changed"):
        loan.cancel_popup()


@pytest.mark.parametrize("stall", ["before", "after", "no baseline", "no receipt"])
async def test_native_edit_selection_timeout(desktop, monkeypatch, stall):
    import ctypes
    import json

    tree = await call(desktop, "ui_tree", window_id=101)
    eid = tree["elements"][0].split()[0]
    sent, reads = [], []

    def selection(child, msg, wp, lp, flags, timeout, result):
        assert (child, msg) == (55, 0xB0)
        phase = "after" if sent else "before"
        reads.append(phase)
        unavailable = stall == ("no receipt" if sent else "no baseline")
        if unavailable or (stall == phase and reads.count(phase) == 1):
            return 0
        result._obj.value = bg.packed(5, 5) if sent else bg.packed(0, 7)
        return 1

    api = ctypes, SimpleNamespace(HWND=int), SimpleNamespace(SendMessageTimeoutW=selection)
    owner = bg.windows.owner_pid
    monkeypatch.setattr(bg.windows, "_api", lambda: api)
    monkeypatch.setattr(bg.windows, "owner_pid", lambda h: owner(101 if h == 55 else h))
    monkeypatch.setattr(bg.windows, "class_name", lambda h: "Edit" if h == 55 else "Frame")
    monkeypatch.setattr(bg, "child_at", lambda hwnd, point: 55)
    monkeypatch.setattr(bg, "focused_child", lambda hwnd: 55)
    monkeypatch.setattr(bg.windows, "unicode_available", lambda: True)
    monkeypatch.setattr(bg.windows, "send_text", lambda text: sent.append(text) or 2 * len(text))
    result = await desktop.tools["computer_batch"]({"actions": [
        {"action": "click_element", "element_id": eid, "route": "mouse"},
        {"action": "type", "text": "typed"}], "view": False})
    assert not result.get("isError"), result
    assert sent == ["typed"]
    assert json.loads(result["content"][-1]["text"])["confirmed"] is (stall in ("before", "after"))


@pytest.mark.parametrize("state", ["late", "lost", "unchanged"])
async def test_clicked_edit_waits_for_focus_and_consumption(desktop, monkeypatch, state):
    import json
    from app.mcp.computer_use import windows
    d = desktop
    tree = await call(d, "ui_tree", window_id=101)
    eid = tree["elements"][0].split()[0]
    sent, seen = [], []
    def focused(expected):
        assert windows.foreground_window() == 101
        seen.append(len(sent))
        if len(seen) < 3 or state == "lost":
            return None
        return expected, "inserted" if state == "late" and seen.count(1) > 1 else ""
    def send(text):
        assert len(seen) >= 3 and windows.foreground_window() == 101
        sent.append(text)
        return len(text)*2
    d.uia.focused_value = focused
    monkeypatch.setattr(windows, "unicode_available", lambda: True)
    monkeypatch.setattr(windows, "send_text", send)
    result = await d.tools["computer_batch"]({"actions":[
        {"action":"click_element", "element_id":eid, "route":"mouse"},
        {"action":"type", "text":"inserted"}], "view":False})
    last = json.loads(result["content"][-1]["text"])
    assert windows.foreground_window() == 202 and d.mouse.position == (20,20)
    if state == "lost":
        assert not sent and last["code"] == "TARGET_CHANGED" and last["completed_actions"] == [0]
    else:
        assert sent == ["inserted"] and not result.get("isError"), result
        assert last["confirmed"] is (state == "late")


@pytest.mark.parametrize("text, keys, paced", [
    ("x" * 257, [], False), ("line\n" * 5, [{"action":"key", "text":"Home"}], False),
    ("tab\t" * 5, [], False), ("x" * 9, [], True)])
async def test_long_handoff_refused_before_click(desktop, monkeypatch, text, keys, paced):
    import json
    monkeypatch.setattr(bg.windows, "unicode_available", lambda: True)
    await call(desktop, "screenshot", window_id=101)
    result = await desktop.tools["computer_batch"]({"actions":[
        {"action":"left_click", "coordinate":[30,20]}, *keys,
        {"action":"type", "text":text, "paced":paced}], "view":False})
    error = json.loads(result["content"][-1]["text"])
    assert error["characters_sent"] == 0 and "set_value" in error["error"] and not error["completed_actions"]
    assert not desktop.native.focused and not desktop.mouse.press.called


@pytest.mark.parametrize("mode,interrupt", [
    ("background", "key"), ("background", "stop"), ("background", "short"),
    ("foreground", "esc"), ("foreground", "short"), ("foreground_batch", "esc"),
    ("foreground_batch", "short"),
])
async def test_typing_partial_count(desktop, monkeypatch, mode, interrupt):
    import json

    if mode != "background":
        monkeypatch.setattr(safety, "start_idle_watch", lambda sid: False)
    await call(desktop, "focus_window", window_id=101, view=False)
    monkeypatch.setattr(bg.windows, "unicode_available", lambda: True)
    earlier = "a" * 40

    def send(text):
        if text == earlier:
            return len(text) * 2
        if interrupt == "short":
            return 5
        if interrupt == "stop":
            safety.abort.request_stop("test", reason="user")
        else:
            key = 0x1B if interrupt == "esc" else 1
            safety._win32_event_filter(256, SimpleNamespace(time=1, flags=0, vkCode=key))
        return len(text) * 2

    monkeypatch.setattr(bg.windows, "send_text", send)
    if mode == "foreground_batch":
        result = await desktop.tools["computer_batch"]({"actions": [
            {"action": "type", "text": earlier}, {"action": "type", "text": "x" * 300}], "view": False})
        error = json.loads(result["content"][-1]["text"])
        assert error["action_index"] == 1 and len(error["completed_actions"]) == 1
    else:
        if mode == "foreground":
            assert (await call(desktop, "type", text=earlier, view=False))["success"]
        error = await call(desktop, "type", text="x" * 300, view=False)
    assert error["outcome"] == "partial" and error["characters_sent"] == (2 if interrupt == "short" else 64)
    assert desktop.windows[1].foreground == (mode == "background")


@pytest.mark.parametrize("direct,busy", [(True, True), (False, True), (False, False)])
def test_return_probes_only_after_refusal(monkeypatch, direct, busy):
    from unittest.mock import Mock
    api = Mock()
    current = [101]
    def request(hwnd):
        if direct or api.AttachThreadInput.called:
            current[0] = hwnd
            return True
        return False
    api.GetForegroundWindow.side_effect = lambda: current[0]
    api.SetForegroundWindow.side_effect = request
    api.IsHungAppWindow.return_value = False
    api.SendMessageTimeoutW.return_value = not busy
    monkeypatch.setattr(bg.windows, "foreground_window", lambda: current[0])
    monkeypatch.setattr(bg.windows, "_api", lambda: (None, None, api, Mock()))
    assert bg.windows.foreground(202, return_by=bg.time.perf_counter() + .05, expected=101) == (direct or not busy)
    assert api.SendMessageTimeoutW.called == (not direct)
    assert api.AttachThreadInput.called == (not direct and not busy)


@pytest.mark.parametrize("destination,sequence,takeover", [
    (202, False, False), (202, True, False), (303, False, False),
    (None, False, False), (101, False, False), (101, False, True), (101, True, False),
    (101, False, "panel"),
])
def test_retry_only_after_owner_reactivation(monkeypatch, destination, sequence, takeover):
    from unittest.mock import Mock
    windows = bg.windows
    current = [101]  # Owner reactivated when the dialog was destroyed.
    elapsed = [.04 if not sequence else .39]
    limit = .5 if sequence else .15
    def request(hwnd):
        if takeover == "panel" and api.SetForegroundWindow.call_count == 1:
            # Take over arrives after the initial return, before the dialog owner reactivates.
            monkeypatch.setattr(bg.activity, "_sessions", {session_id: {"action": "key"}})
            monkeypatch.setattr(safety.abort, "_GENERATIONS", {})
            assert safety.abort.handover(session_id, None, pause=True)
        immediate = sequence and destination == 101
        current[0] = (101 if immediate else None) if api.SetForegroundWindow.call_count == 1 else hwnd
        return True
    def sleep(seconds):
        elapsed[0] += seconds
        if elapsed[0] >= limit - .02 and current[0] is None:
            current[0] = destination
    api = Mock()
    api.SetForegroundWindow.side_effect = request
    clock = SimpleNamespace(perf_counter=lambda: elapsed[0], sleep=sleep)
    monkeypatch.setattr(bg, "time", clock)
    monkeypatch.setattr(windows, "time", clock)
    monkeypatch.setattr(windows, "foreground_window", lambda: current[0])
    monkeypatch.setattr(windows, "owner_pid", {101: 1, 202: 2, 303: 3}.get)
    monkeypatch.setattr(windows, "_api", lambda: (None, None, api, Mock()))
    session_id = "dialog-return"
    inputs = safety.SafeInput(session_id, None, None)
    inputs.borrow_stamp = None if takeover is True else safety._physical
    loan = bg.Borrow(inputs, None)
    loan.active, loan.started, loan.sequence, loan.deadline = True, 0, sequence, limit - .05
    loan.front, loan.pid, loan.target, loan.owner = 202, 2, (404, 1), 101
    retry = destination == 101 and not takeover
    if destination == 202 or retry:
        loan.restore_focus()
    else:
        with pytest.raises(ActionError, match="could not return focus"):
            loan.restore_focus()
    assert elapsed[0] <= limit and current[0] == (202 if retry else destination)
    assert [c.args for c in api.SetForegroundWindow.call_args_list] == [(202,)] * (2 if retry else 1)
    api.AttachThreadInput.assert_not_called()


async def test_delivered_click_before_takeover_keeps_completion(desktop, monkeypatch):
    import json
    d = desktop
    await call(d, "screenshot", window_id=101)
    sleep = safety.SafeInput.sleep
    def interrupt(self, seconds):
        if d.mouse.release.called and self.borrow_stamp is not None:
            safety._mouse_filter(512, SimpleNamespace(time=1, flags=0, pt=SimpleNamespace(x=7, y=9)))
        return sleep(self, seconds)
    monkeypatch.setattr(safety.SafeInput, "sleep", interrupt)
    response = await d.tools["computer_batch"]({"actions":[{"action":"left_click", "coordinate":[30,20]},
        {"action":"key", "text":"a"}], "view":False})
    failure = json.loads(response["content"][-1]["text"])
    assert failure["code"] == "USER_INTERRUPTED" and failure["completed_actions"] == [0]
    assert not d.keyboard.press.called and d.windows[1].foreground and d.mouse.position != (20,20)


def test_newly_disabled_owner_waits_only_until_dialog_focused(monkeypatch):
    seen = []
    loan = bg.Borrow(SimpleNamespace(sleep=seen.append), lambda state: None)
    loan.started = bg.time.perf_counter()
    loan.target = 101, 1
    front = iter([101, 404, 404])
    monkeypatch.setattr(bg.windows, "disabled", lambda hwnd: True)
    monkeypatch.setattr(bg.windows, "foreground_window", lambda: next(front))
    monkeypatch.setattr(bg.windows, "owner_pid", lambda hwnd: 1)
    monkeypatch.setattr(bg.windows, "owned_by", lambda parent, hwnd: hwnd == 404)
    monkeypatch.setattr(bg, "focused_child", lambda hwnd: 404 if len(seen) == 2 else None)
    loan.wait_for_dialog_focus()
    assert len(seen) == 2


@pytest.mark.parametrize("focus", ["late", "wrong"])
async def test_owned_dialog_view_and_keys(desktop, monkeypatch, focus):
    from dataclasses import replace
    d = desktop
    await call(d, "focus_window", window_id=101, view=False)
    old = await call(d, "screenshot", window_id=101)
    d.native.popup = replace(d.windows[0], id=404, owner=101, modal=True, bounds=(12, 12, 80, 40))
    click = await call(d, "left_click", coordinate=[20, 20], screenshot_id=old["screenshot_id"])
    assert click["code"] == "STALE_OBSERVATION" and not d.mouse.press.called
    shot = await call(d, "screenshot", window_id=101)
    assert shot["dialog"] and shot["window_id"] == 404 and shot["physical_width"] == 80
    d.uia.window_hit = 404
    d.windows[1].foreground = False
    d.windows[0].foreground = True
    monkeypatch.setattr(bg.windows, "class_name", lambda hwnd: "#32770" if hwnd == 404 else "Frame")
    monkeypatch.setattr(bg.windows, "_api", lambda: (None, None, SimpleNamespace(GetAncestor=lambda hwnd, _: hwnd)))
    samples = iter([None, 202])  # first no keyboard focus, then a foreign control
    monkeypatch.setattr(bg, "focused_child", lambda hwnd: next(samples, 404 if focus == "late" else 202))
    result = await call(d, "key", text="Return", view=False)
    if focus == "wrong":
        assert result["code"] == "TARGET_CHANGED" and not d.keyboard.press.called
        assert result["dialog"] == 404 and "click_element" in result["error"]
        assert result["outcome"] == "rejected" and d.native.popup.title in result["error"]
    else:
        assert result["success"] and not result["confirmed"], result
        d.keyboard.press.assert_called_once()


async def test_owned_palette_preserves_main_and_its_own_keyboard_target(desktop):
    from dataclasses import replace
    d = desktop
    d.native.popup = replace(d.windows[0], id=404, owner=101, bounds=(55, 25, 45, 25))
    shot = await call(d, "screenshot", window_id=101)
    assert shot["window_id"] == 101 and shot["owned_windows"][0]["window_id"] == 404
    assert (await call(d, "left_click", coordinate=[15,10], view=False))["route"] == "borrowed"
    assert d.native.focused == [101,202]
    d.uia.window_hit = 404
    shot = await call(d, "screenshot", window_id=404)
    assert not shot["dialog"]
    assert (await call(d, "key", text="b", view=False))["route"] == "borrowed"
    assert d.native.focused[-2:] == [404,202]


@pytest.mark.parametrize("reason", ["lost_hook", "presentation"])
async def test_not_quiet(desktop, monkeypatch, reason):
    monkeypatch.setattr(bg, "WAIT", 0)
    if reason == "lost_hook":
        monkeypatch.setattr(safety, "_last_tick", lambda: 2)
    else:
        monkeypatch.setattr(safety, "presentation_busy", lambda: True)
    await call(desktop, "focus_window", window_id=101, view=False)
    result = await call(desktop, "key", text="a", view=False)
    assert not desktop.native.focused
    if reason == "lost_hook":
        assert result["code"] == "USER_BUSY"
    else:
        # The person's input isn't the cause. Never tell the agent it is.
        assert result["code"] == "FULL_SCREEN_APP" and result["outcome"] == "rejected"
        assert "full-screen" in result["error"] and "still active" not in result["error"]


@pytest.mark.parametrize("user", ["active", "elevated", "injected"])
async def test_real_idle_watch_gap_stays_in_background(desktop, monkeypatch, user):
    monkeypatch.setattr(bg, "WAIT", 0)
    monkeypatch.setattr(safety, "_last_tick", lambda: 2)
    if user != "elevated":
        safety._win32_event_filter(256, SimpleNamespace(time=2, flags=16 if user == "injected" else 0, vkCode=1))
    await call(desktop, "focus_window", window_id=101, view=False)
    assert "test" in safety._watchers and not desktop.native.focused
    reply = await call(desktop, "key", text="a", view=False)
    if user != "injected":
        assert reply["code"] == "USER_BUSY" and not desktop.native.focused
        monkeypatch.setattr(safety, "_physical", 0.)
        monkeypatch.setattr(safety, "_uptime_ms", lambda: 2 + int(bg.QUIET * 1000))
        reply = await call(desktop, "key", text="a", view=False)
    assert reply["route"] == "borrowed"


async def test_launch_host_pid_and_pointer(desktop, monkeypatch):
    from dataclasses import replace
    from app.mcp.computer_use import access, windows
    from app.mcp import computer_use_sdk as sdk
    d = desktop
    access.grant("test", ["Calculator"])
    monkeypatch.setattr(sdk, "sys", SimpleNamespace(platform="win32"))
    calc = d.windows.pop()
    native_owner = windows.owner_pid
    monkeypatch.setattr(windows, "owner_pid", lambda hwnd: 456 if hwnd == calc.id else native_owner(hwnd))
    def launch(name, dispatch):
        assert d.mouse.position == (20,20)
        def open_window():
            d.windows.append(replace(calc, bounds=(0,0,100,40), state="normal", display=1))
            assert windows.foreground(calc.id)
            safety._mouse_filter(512, SimpleNamespace(time=1, flags=0, pt=SimpleNamespace(x=7, y=9)))
        dispatch(open_window)
        return True
    monkeypatch.setattr(windows, "launch_app", launch)
    await call(d, "screenshot", window_id=101)
    response = await d.tools["computer_batch"]({"actions":[{"action":"left_click", "coordinate":[30,20]},
        {"action":"open_application", "app":"Calculator"}], "view":False})
    assert not response.get("isError"), response
    assert windows.foreground_window() == 202 and d.native.focused == [101,202,303,202]


async def test_capture_and_wait_outside_borrow(desktop, monkeypatch):
    from app.mcp.computer_use import windows, window_capture
    import json
    d = desktop
    tree = await call(d, "ui_tree", window_id=101)
    positions = []
    capture, sleep = window_capture.capture, safety.SafeInput.sleep
    def record(*args):
        positions.append(windows.foreground_window())
        return capture(*args)
    def observe(self, seconds):
        if seconds == .125:
            positions.append(windows.foreground_window())
        return sleep(self, seconds)
    monkeypatch.setattr(window_capture, "capture", record)
    monkeypatch.setattr(safety.SafeInput, "sleep", observe)
    result = await d.tools["computer_batch"]({"actions": [
        {"action":"key", "text":"a"}, {"action":"wait", "duration":.125},
        {"action":"key", "text":"b"},
        {"action":"set_value", "element_id":tree["elements"][0].split()[0], "value":"value"}], "view":False})
    assert not result.get("isError"), result
    assert positions and set(positions) == {202}
    assert json.loads(result["content"][-1]["text"])["route"] == "uia"


async def test_unchanged_keys_continue_and_include_final_view(desktop):
    import json
    d = desktop
    await call(d, "focus_window", window_id=101, view=False)
    result = await d.tools["computer_batch"]({"actions": [
        {"action": "key", "text": "ctrl+c"}, {"action": "key", "text": "b"}]})
    assert not result.get("isError"), result
    notes = [json.loads(i["text"]) for i in result["content"] if i["type"] == "text"]
    assert not notes[0]["confirmed"] and not notes[1]["confirmed"]
    assert notes[-1]["window_id"] == 101 and not notes[-1]["changed"]


@pytest.mark.parametrize("deny", ["ui_tree", "click_element"])
async def test_optional_deny_uses_real_click(monkeypatch, desktop, deny):
    from app.core.provider import delegated_saved_rules as rules
    monkeypatch.setattr(rules, "saved_rule_decision", lambda sid, profile, name, args, *_asked:
                        "deny" if name.endswith("__" + deny) else None)
    await call(desktop, "screenshot", window_id=101)
    result = await call(desktop, "left_click", coordinate=[30, 15], view=False)
    assert result["route"] == "borrowed" and desktop.mouse.press.call_count == 1, result


async def test_delayed_repaint_not_a_40ms_snapshot(desktop):
    d = desktop
    await call(d, "screenshot", window_id=101)
    d.native.frames = [(0, 0, 0)] * 5
    result = await call(d, "left_click", coordinate=[25, 20], view=False)
    assert result["confirmed"] and result["settled"] and not d.native.frames, result
    d.mouse.press.assert_called_once()


async def test_no_keys_in_old_editor_after_pattern_click(desktop):
    d = desktop
    tree = await call(d, "ui_tree", window_id=101)
    result = await call(d, "click_element", element_id=tree["elements"][2].split()[0], view=False)
    assert result["route"] == "uia"
    from app.mcp.computer_use import windows
    assert windows.foreground(101)
    d.uia.focused_control = lambda: ((1, 1), "Edit Amount")
    result = await call(d, "key", text="a", view=False)
    assert result["code"] == "TARGET_CHANGED" and not d.keyboard.press.called
    assert "Edit Amount" in result["error"] and d.windows[0].foreground
    await call(d, "screenshot", window_id=101)
    assert (await call(d, "key", text="a", view=False))["route"] == "borrowed"


@pytest.mark.parametrize("visible,overlap", [(False,True), (False,False), (True,True)])
def test_match_hit_path(desktop, visible, overlap):
    d = desktop
    d.uia.window_hit = 101 if visible else 202
    def node(n):
        return SimpleNamespace(GetCachedPropertyValue=lambda _: (0,0,24,24),
                               GetCurrentPropertyValue=lambda _: (n,))
    prompt, delete = node(1), node(2)
    nodes = SimpleNamespace(Length=2, GetElement=lambda i: (prompt,delete)[i])
    root_node = SimpleNamespace(FindAllBuildCache=lambda *args: nodes)
    walker = SimpleNamespace(GetParentElement=lambda n: prompt if not overlap and n is delete else None)
    auto = SimpleNamespace(ElementFromHandle=lambda _: root_node, RawViewWalker=walker,
                           CreateTrueCondition=lambda: None, ElementFromPoint=lambda _: prompt)
    provider = SimpleNamespace(auto=auto, cache=None, UIA=SimpleNamespace(tagPOINT=lambda x,y: (x,y)),
        _element=lambda n, cached: uia.Element(n.GetCurrentPropertyValue(30000), "Button", "Control"))
    backend = SimpleNamespace(call=lambda fn, check: fn(provider))
    found = bg.hit(backend, 101, (3,3), lambda: None)
    if visible:
        assert found.runtime_id == (1,)
    elif overlap:
        assert found is None
    else:
        assert found.runtime_id == (2,)


@pytest.mark.parametrize("case", ["send", "check", "radio", "hidden", "disabled", "missing_id",
                                  "nested", "duplicate", "owner_draw", "split", "command_link",
                                  "grant", "process", "owner", "elevated", "stop", "post_failed"])
def test_native_dialog_dispatch(monkeypatch, desktop, case):
    sent = []
    el = uia.Element((3, 55), "Button", "No", actions=("invoke",))
    handle = SimpleNamespace(GetCurrentPropertyValue=lambda prop: 55 if prop == 30020 else None)
    backend = SimpleNamespace(call=lambda fn, check: fn(SimpleNamespace(find=lambda h, rid: (el, handle))))
    window = SimpleNamespace(id=404, pid=5, owner=101)
    inputs = safety.SafeInput("test", desktop.mouse, desktop.keyboard)
    style = 0x50000000 | {"check": 3, "radio": 9, "owner_draw": 11, "split": 12, "command_link": 14}.get(case, 1)
    user = SimpleNamespace(
        GetWindowLongW=lambda child, i: style, GetAncestor=lambda child, mode: 22 if case == "nested" else 404,
        GetWindow=lambda h, rel: 55 if rel == 5 else (56 if h == 55 and case == "duplicate" else 0),
        GetDlgCtrlID=lambda child: 0 if case == "missing_id" else 7, GetDlgItem=lambda hwnd, ctrl: 55,
        IsWindowVisible=lambda child: case != "hidden", IsWindowEnabled=lambda child: case != "disabled",
        PostMessageW=lambda *args: sent.append(args) or case != "post_failed")
    monkeypatch.setattr(bg.windows, "_api", lambda: (None, None, user))
    monkeypatch.setattr(bg.windows, "class_name", lambda h: "Button" if h == 55 else "#32770")
    monkeypatch.setattr(bg.windows, "window_blocks_input", lambda h: case == "elevated")
    monkeypatch.setattr(bg.windows, "owned_by", lambda owner, hwnd: case != "owner")
    owners = {55:5, 101:5, 404:5}
    monkeypatch.setattr(bg.windows, "owner_pid", owners.get)
    checks = []
    def validate():
        checks.append(1)
        if len(checks) == 2:
            if case == "grant":
                raise bg.changed()
            if case == "process":
                owners[55] = 8
            if case == "stop":
                safety.abort.request_stop("test")
    def dispatch():
        return bg.dialog_button(backend, window, el, inputs, validate)
    if case in ("check", "radio", "nested", "duplicate", "missing_id", "owner_draw", "split", "command_link"):
        assert not dispatch()
    elif case == "send":
        assert dispatch()
    else:
        with pytest.raises(safety.abort.Aborted if case == "stop" else ActionError):
            dispatch()
    assert sent == ([(404, 0x111, 7, 55)] if case in ("send", "post_failed") else [])


@pytest.mark.parametrize("state", ["closing", "hidden", "visible", "stop", "takeover"])
async def test_button_waits_only_for_hidden_dialog(desktop, monkeypatch, state):
    from app.mcp import computer_use_sdk as sdk
    from app.mcp.computer_use import scaling
    tree = await call(desktop, "ui_tree", window_id=101)
    button = next(line.split()[0] for line in tree["elements"] if ' Button "Submit"' in line)
    sent, sleeps = [], []
    def command(backend, win, element, inputs, validate):
        validate()
        sent.append(win.id)
        if state != "visible":
            desktop.windows.remove(win)  # Hidden HWND drops out of the granted window list.
        return True
    def sleep(inputs, delay):
        sleeps.append(delay)
        if state == "stop":
            safety.abort.request_stop("test", reason="user")
        if state == "takeover":
            raise ActionError("USER_INTERRUPTED", "Take over")
        inputs.check()
    user = SimpleNamespace(IsWindow=lambda hwnd: state != "closing" or sum(sleeps) < .12,
                           IsWindowVisible=lambda hwnd: state == "visible")
    monkeypatch.setattr(bg.windows, "class_name", lambda hwnd: "#32770")
    monkeypatch.setattr(bg.windows, "_api", lambda: (None, None, user))
    monkeypatch.setattr(bg, "dialog_button", command)
    monkeypatch.setattr(scaling.DisplayManager, "wait_for_view", lambda *args: (False, True))
    monkeypatch.setattr(safety.SafeInput, "sleep", sleep)
    monkeypatch.setattr(sdk, "monotonic", lambda: 1 + sum(sleeps))
    result = await call(desktop, "click_element", element_id=button, view=False)
    assert sent == [101] and not desktop.native.focused and not desktop.uia.performed
    if state in ("stop", "takeover"):
        assert result["code"] == "USER_INTERRUPTED" and len(sleeps) == 1
        return
    assert result["route"] == "message"
    if state == "closing":
        assert result["confirmed"] and result["dialog_closed"] and .12 <= sum(sleeps) < .15
    else:
        assert not result["confirmed"] and not result.get("dialog_closed")
        if state == "hidden":
            assert "no longer visible" in result["note"] and sum(sleeps) == pytest.approx(.25)
        else:
            assert "still open" in result["note"] and not sleeps


def test_drag_never_posts_to_canvas():
    assert not bg.message_allowed("Frame", "Static", "left_click_drag")
    assert not bg.message_allowed("Frame", "Canvas", "left_click_drag")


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
    assert "Esc" in guidance and "borrow" in guidance
    assert "borrow" in sdk.capabilities(escape_available=True)["stop"]
    assert "Esc" not in sdk.capabilities(escape_available=False)["stop"]
    assert "`click_element` for dialogs" in guidance and "`set_value` fills fields" in guidance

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

    monkeypatch.setattr(safety, "start_idle_watch", lambda sid: False)
    for d in base.desktop.__wrapped__(monkeypatch, SimpleNamespace()):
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
        bg.message(win, "Frame", "type", {"text": "ab"}, None, inputs, validate)
    user32.PostMessageW.assert_called_once_with(55, 0x102, ord("a"), 1)


async def test_borrow_is_shared_for_gesture(desktop, monkeypatch):
    from app.mcp.computer_use import windows
    d = desktop
    def activate(wid, *, return_by=None, expected=None, can_retry=None):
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


@pytest.mark.parametrize("lane", ["native", "claude-code"])
async def test_a_call_cut_during_a_borrow_gives_the_mouse_back(desktop, monkeypatch, lane):
    """Stop and "Send now" cancel the running call: directly on the native
    engine, by closing its connection on Claude Code. Nothing after the click
    in progress is sent, and the mouse and the focus go back."""
    import asyncio
    import json
    import threading

    from app.core.provider.fluid_tool_bridge import register_recorded_sdk_servers
    from app.mcp import computer_use_sdk as sdk
    from app.mcp.computer_use import windows
    from fluid.tools.mcp.bundled_server import serve_registry_socket
    from fluid.tools.registry import ToolCtx, ToolRegistry

    d = desktop
    monkeypatch.setattr("app.mcp.sdk_compat.patch_sdk_server", patch_sdk_server)
    registry = ToolRegistry()
    register_recorded_sdk_servers(registry, {
        "computer-use": sdk.create_computer_use_server(enabled=True, session_id="test")})
    await registry.dispatch("mcp__computer-use__screenshot", {"window_id": 101})
    pressed, go_on, borrowed = threading.Event(), threading.Event(), []

    def press(*args):
        borrowed.append((windows.foreground_window(), d.mouse.position))
        pressed.set()
        go_on.wait(5)

    d.mouse.press.side_effect = press
    args = {"actions": [{"action": "left_click", "coordinate": [30, 15]},
                        {"action": "left_click", "coordinate": [30, 15]}], "view": False}
    cancelled = threading.Event()
    invalidate = sdk.abort.cancel_inflight

    def cancel(*a, **kw):
        # On the event loop while the worker is mid-click: let that click end.
        go_on.set()
        invalidate(*a, **kw)
        cancelled.set()

    monkeypatch.setattr(sdk.abort, "cancel_inflight", cancel)
    server = None
    if lane == "native":
        running = asyncio.create_task(registry.dispatch("mcp__computer-use__computer_batch", args))
        assert await asyncio.to_thread(pressed.wait, 5)
        running.cancel()
    else:
        server = await serve_registry_socket(registry, "tcp:127.0.0.1:0", ToolCtx(), token="tok")
        host, port = server.sockets[0].getsockname()[:2]
        _, writer = await asyncio.open_connection(host, port)
        writer.write(json.dumps({"op": "call", "name": "mcp__computer-use__computer_batch",
                                 "arguments": args, "token": "tok"}).encode() + b"\n")
        assert await asyncio.to_thread(pressed.wait, 5)
        writer.close()
    try:
        assert await asyncio.to_thread(cancelled.wait, 5)
        for _ in range(200):
            if safety.DESKTOP_LOCK.acquire(blocking=False):
                safety.DESKTOP_LOCK.release()
                break
            await asyncio.sleep(.01)
        else:
            raise AssertionError("the desktop stayed locked")
        assert borrowed and borrowed[0][0] == 101 and borrowed[0][1] != (20, 20)  # it really was borrowed
        assert d.mouse.press.call_count == 1  # the second click never went out
        assert d.mouse.position == (20, 20) and windows.foreground_window() == 202
        assert d.mouse.release.called
        # The chat is not halted: the model reads the message and can go on.
        d.mouse.press.side_effect = None
        await registry.dispatch("mcp__computer-use__screenshot", {"window_id": 101})
        again = await registry.dispatch("mcp__computer-use__left_click", {"coordinate": [30, 15], "view": False})
        assert not again.is_error and d.mouse.press.call_count == 2, again.text
    finally:
        if server is not None:
            server.close()
