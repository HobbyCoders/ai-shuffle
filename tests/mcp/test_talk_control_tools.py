"""Call-local desktop authority, using only synthetic displays and fake input."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

import app.core
from app.core import talk_control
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
                        lambda sid, profile, name, data, *_asked: "deny" if name == state.denied else None)
    return state


@pytest.fixture
def pc(desktop_fixture):
    access.grant("test", ["Microsoft Edge"], clipboard_read=True, clipboard_write=True,
                 system_keys=True)
    return desktop_fixture


@pytest.fixture
def direct(pc, call, monkeypatch):
    # Use the real grant validation and revision checks with synthetic WinAPI.
    lease = talk_control.Lease("test")
    lease.direct = True
    monkeypatch.setattr(talk_control, "_call", lease)
    call.lease = lease.running = talk_control.Permit(lease, lease.revision)
    lease.running.heard(lease.revision)
    monkeypatch.setattr(sdk, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(sdk.safety.SafeInput, "sleep", lambda self, duration: self.check())
    return pc.tools["computer_batch"]


def last_result(result):
    return json.loads([item["text"] for item in result["content"] if item["type"] == "text"][-1])


async def test_direct_rejects_millisecond_sized_seconds_before_any_input(pc, direct, call, monkeypatch):
    sleeps = []
    monkeypatch.setattr(sdk.safety.SafeInput, "sleep", lambda self, duration: sleeps.append(duration))
    steps = [{"action": "key", "text": "c"} for _ in range(19)]
    for index, duration in ((5, 250), (16, 200), (21, 300)):
        steps.insert(index, {"action": "wait", "duration": duration})
    result = await direct({"app": "Notepad", "actions": steps})
    assert not sleeps, sleeps
    assert result["isError"] and payload(result)["outcome"] == "rejected"
    assert "duration_ms" in payload(result)["error"]
    assert not call.lease.info() and not pc.native.focused and not pc.captures
    pc.keyboard.press.assert_not_called()


@pytest.mark.parametrize("step", [
    {"action": "wait", "duration": 2.1},
    {"action": "wait", "duration_ms": 2100},
    {"action": "wait", "duration_ms": 200, "duration": 0.2},
    {"action": "wait", "duration_ms": -1},
    {"action": "wait", "duration": float("nan")},
    {"action": "wait", "duration_ms": True},
    {"action": "hold_key", "text": "a", "duration": 20},
    {"action": "left_click_drag", "duration": 1, "hold": 1, "drop_delay": 1},
])
async def test_direct_preflights_all_delays(pc, direct, call, step):
    call.lease.grant(["Edge"])
    result = await direct({"actions": [{"action": "wait", "duration": 3}, step]})
    assert result["isError"] and payload(result)["code"] == "INVALID_ARGUMENT"
    assert payload(result)["outcome"] == "rejected" and "duration" in payload(result)["error"]
    assert not pc.captures
    pc.keyboard.press.assert_not_called()


async def test_direct_explicit_milliseconds_and_legacy_seconds(pc, direct, call, monkeypatch):
    sleeps = []
    monkeypatch.setattr(sdk.safety.SafeInput, "sleep", lambda self, duration: sleeps.append(duration))
    call.lease.grant(["Edge"])
    actions = [{"action": "wait", "duration_ms": n} for n in (250, 200, 300)]
    actions.append({"action": "wait", "duration": 0.1})
    result = await direct({"actions": actions})
    assert not result.get("isError") and sleeps == [0.25, 0.2, 0.3, 0.1]
    assert "duration" not in actions[0]
    info = last_result(result)
    assert info["after_actions"] == 4 and info["captured_at_ms"] > 0
    assert 0 <= info["dispatched_ms"] <= info["batch_elapsed_ms"]


async def test_regular_call_still_allows_long_wait(pc, call, monkeypatch):
    sleeps = []
    monkeypatch.setattr(sdk.safety.SafeInput, "sleep", lambda self, duration: sleeps.append(duration))
    call.lease.grant(["Edge"])
    result = await pc.tools["computer_batch"]({"actions": [{"action": "wait", "duration": 30}]})
    assert not result.get("isError") and sleeps == [30]


async def test_direct_step_limit_rejects_before_grant_or_progress(pc, direct, call):
    result = await direct({"app": "Notepad", "progress": "Editing", "actions": [
        {"action": "key", "text": "a"} for _ in range(13)
    ]})
    assert result["isError"] and "12 actions" in payload(result)["error"]
    assert not call.lease.info() and not call.lease.call.response
    assert not pc.native.focused and not pc.captures
    pc.keyboard.press.assert_not_called()


async def test_correction_during_live_wait_releases_key_and_drops_input(pc, direct, call, monkeypatch):
    call.lease.grant(["Edge"])
    seen = []

    def interrupt(inputs, seconds):
        if seconds:
            seen.append((seconds, call.lease.call.response))
            call.lease.call.pause()
        inputs.check()

    monkeypatch.setattr(sdk.safety.SafeInput, "sleep", interrupt)
    result = await direct({"progress": "Checking focus", "actions": [
        {"action": "key_down", "text": "shift"},
        {"action": "wait", "duration_ms": 250},
        {"action": "type", "text": "discard"},
    ]})
    assert seen == [(0.25, "Checking focus")]
    assert result["isError"] and call.lease.paused and not call.lease.call.response
    pc.keyboard.release.assert_called_once_with("shift")
    pc.keyboard.type.assert_not_called()
    assert not pc.captures


async def test_pill_question_before_target_pauses_until_answer(pc, direct, call):
    permit = call.lease
    question = "Which document?"
    result = await direct({"actions": [], "question": question})
    assert not result.get("isError") and not pc.native.focused and not permit.info()
    assert talk_control.overlay_state()["response"] == question
    assert talk_control.overlay_state()["sticky"]
    assert (await direct({"app": "Notepad", "actions": []}))["isError"]
    assert not pc.native.focused
    permit.call.pause()
    assert talk_control.overlay_state()["response"] == question
    assert talk_control.overlay_state()["sticky"]
    permit.call.continue_work(permit.call.revision)
    permit.heard(permit.call.revision)
    assert not (await direct({"app": "Notepad", "actions": []})).get("isError")
    assert not talk_control.overlay_state()["sticky"]


async def test_answered_pill_question_cannot_reappear_on_later_speech(pc, direct, call):
    permit = call.lease
    assert not (await direct({"question": "Which heading?", "actions": []})).get("isError")
    permit.call.pause()
    permit.call.continue_work(1)
    permit.heard(1)
    permit.caption(1, "It's noon.")
    assert talk_control.overlay_state()["response"] == "It's noon."
    permit.call.pause()
    assert not talk_control.overlay_state()["sticky"]
    assert not talk_control.overlay_state()["response"]


async def test_guidance_never_bundles_input_or_invents_permission(pc, direct, call):
    for special in [{"question": "Where?"}, {"state": "paused"}, {"mark": {"kind": "clear"}},
                    {"queued": "not a list"}]:
        result = await direct({"app": "Notepad", "actions": [{"action": "key", "text": "a"}], **special})
        assert result["isError"] and not pc.native.focused
        assert not call.lease.info()
    pc.keyboard.press.assert_not_called()


async def test_annotation_is_public_ink_not_keystrokes(pc, direct, call):
    shot = last_result(await direct({"app": "Notepad", "actions": []}))
    note = {"screenshot_id": shot["screenshot_id"], "kind": "text", "text": "Start here", "points": [[5, 6]]}
    for bad in ["  ", "x" * 81, "line\nfeed", None]:
        assert (await direct({"actions": [], "mark": note | {"text": bad}}))["isError"]
    assert not (await direct({"actions": [], "mark": note})).get("isError")
    mark = talk_control.overlay_state()["mark"]
    assert mark.text == "Start here" and mark.points == ((15, 16),)
    oval = {"screenshot_id": note["screenshot_id"], "kind": "oval", "points": [[40, 29], [5, 6]]}
    assert not (await direct({"actions": [], "mark": oval})).get("isError")
    assert talk_control.overlay_state()["mark"].points == ((50, 39), (15, 16))
    pc.mouse.press.assert_not_called()
    pc.keyboard.type.assert_not_called()
    call.lease.call.pause()
    assert talk_control.overlay_state()["mark"] is None


@pytest.mark.parametrize("interrupt", [None, "speech", "moved"])
async def test_glide_precedes_one_guarded_click_and_pulse(pc, direct, call, monkeypatch, interrupt):
    from app.mcp.computer_use import overlay

    shot = last_result(await direct({"app": "Notepad", "actions": []}))
    monkeypatch.setattr(overlay, "status", lambda: {"available": True})
    frames = []

    def observe(inputs, duration):
        if not frames:
            frames.append((talk_control.overlay_state()["pointer"], pc.mouse.position, pc.mouse.press.called))
            if interrupt == "speech":
                call.lease.call.pause()
            elif interrupt == "moved":
                pc.windows[0] = replace(pc.windows[0], bounds=(15, 10, 100, 50))
        inputs.check()

    monkeypatch.setattr(sdk.safety.SafeInput, "sleep", observe)
    click = {"action": "left_click", "coordinate": [80, 30], "screenshot_id": shot["screenshot_id"]}
    result = await direct({"actions": [click]})
    (motion, start, pressed), = frames
    assert motion.start == start == (20, 20) and motion.target == (90, 40)
    assert 0 < motion.duration <= .21 and not motion.clicked and not pressed
    pulse = talk_control.overlay_state()["pointer"]
    if interrupt:
        assert result["isError"] and pc.mouse.position == start
        pc.mouse.press.assert_not_called()
        assert not pulse or not pulse.clicked
    else:
        assert not result.get("isError") and pulse.clicked and pulse.target == pc.mouse.position == motion.target
        pc.mouse.press.assert_called_once_with("left")
        pc.mouse.release.assert_called_once_with("left")
        call.lease.call.takeover(call.lease.revision)
        assert talk_control.overlay_state()["pointer"] is None


async def test_guidance_follows_crop_and_clears_on_action_or_stop(pc, direct, call):
    shot = last_result(await direct({"app": "Notepad", "actions": []}))
    mark = {"kind": "arrow", "points": [[5, 5], [35, 20]], "screenshot_id": shot["screenshot_id"]}
    for invalid in [mark | {"screenshot_id": "stale"}, mark | {"points": [[9000, 5], [6, 6]]},
                    mark | {"kind": "line"}, mark | {"points": [[5, 6]] * 65}]:
        assert (await direct({"actions": [], "mark": invalid}))["isError"]
    for kind, points in [("ring", [[5, 5]]), ("arrow", mark["points"]), ("stroke", mark["points"])]:
        outcome = await direct({"actions": [], "mark": mark | {"kind": kind, "points": points}})
        assert not outcome.get("isError")
        guide = talk_control.overlay_state()["mark"]
        assert guide.kind == kind and guide.points[0] == (15, 15) and guide.window == 101
    assert not (await direct({"actions": [], "mark": {"kind": "clear"}})).get("isError")
    assert talk_control.overlay_state()["mark"] is None
    await direct({"actions": [], "mark": mark})
    assert not (await direct({"actions": [{"action": "key", "text": "a"}]})).get("isError")
    assert talk_control.overlay_state()["mark"] is None
    assert not pc.mouse.press.called


async def test_direct_automatic_view_uses_next_recorded_frame(pc, direct, call, monkeypatch):
    import asyncio
    import base64
    import io
    import sys
    import time

    from PIL import Image
    from app.core import desktop_feed as video

    stream = SimpleNamespace(lease=call.lease.call, session_id="test", connected=True,
                             started=time.monotonic(), buffer=b"")
    source = stream.lease.feed = video.DesktopFeed(stream, None)
    monkeypatch.setattr(video, "_allowed", lambda *args: True)
    device = sys.modules["mss"].mss
    original = device.grab

    def grab(self, region):
        raw = original(self, region)
        raw.raw = bytes([0, 0, len(pc.captures) % 256, 255]) * raw.width * raw.height
        return raw

    monkeypatch.setattr(device, "grab", grab)
    await source.sample()
    sampler = asyncio.create_task(source.run())
    try:
        response = await direct({"app": "Notepad", "actions": []})
        shot = last_result(response)
        assert shot["source"] == "desktop_feed" and shot["window_id"] == 101
        image = next(item for item in response["content"] if item["type"] == "image")
        with Image.open(io.BytesIO(base64.b64decode(image["data"]))) as pixels:
            assert pixels.getpixel((2, 2))[0] > 1  # not the pre-action sample
            assert pixels.width == shot["virtual_width"]
        click = {"action": "left_click", "coordinate": [20, 20], "screenshot_id": shot["screenshot_id"]}
        assert last_result(await direct({"actions": [click]}))["source"] == "desktop_feed"
        assert all(c["width"] == 200 for c in pc.captures)  # no extra window grabs
        secondary = last_result(await direct({"app": "Microsoft Edge", "actions": []}))
        assert secondary["display"] == 2 and "source" not in secondary
    finally:
        source.close()
        await asyncio.wait_for(sampler, 2)


async def test_slow_recording_falls_back_to_one_checked_window_grab(pc, direct, call, monkeypatch):
    from app.core import desktop_feed as video

    # The recorder is open but busy: no producer can answer this ticket.
    stream = SimpleNamespace(lease=call.lease.call, session_id="test", connected=True)
    source = stream.lease.feed = video.DesktopFeed(stream, None)
    monkeypatch.setattr(video, "PERIOD", 0.01)
    monkeypatch.setattr(video, "_allowed", lambda *args: True)
    step = {"action": "type", "text": "x"}
    result = await direct({"app": "Notepad", "actions": [step]})
    assert not result.get("isError")
    shot = last_result(result)
    assert shot["window_id"] == 101 and "source" not in shot
    assert len(pc.captures) == 1 and pc.captures[0]["width"] == 100
    assert source._pending is None
    pc.keyboard.type.assert_called_once_with("x")

    monkeypatch.setattr(video, "_allowed", lambda *args: False)
    assert (await direct({"actions": []}))["isError"]

    def ended(*args):
        source.close()
        return True

    monkeypatch.setattr(video, "_allowed", ended)
    assert (await direct({"actions": []}))["isError"]
    assert len(pc.captures) == 1


async def test_direct_does_not_reuse_a_stopped_recording(pc, direct, call):
    from app.core.desktop_feed import DesktopFeed

    source = call.lease.call.feed = DesktopFeed(SimpleNamespace(), None)
    source.close()
    result = await direct({"app": "Notepad", "actions": []})
    assert result["isError"] and "STALE_OBSERVATION" in str(result)
    assert not pc.captures


async def test_direct_zoom_redundant_window_must_match_shot(pc, direct, call):
    shot = last_result(await direct({"app": "Notepad", "actions": []}))
    args = {"region": [10, 8, 25, 20], "screenshot_id": shot["screenshot_id"]}
    zoom = pc.tools["zoom"]
    for window in (101, 0):
        assert not (await zoom(args | {"window_id": window})).get("isError")
    assert (await zoom(args | {"window_id": 202}))["isError"]
    assert (await zoom(args | {"window_id": 101, "screenshot_id": "expired"}))["isError"]


async def test_stop_before_enter_or_click_then_type(pc, direct, call):
    shot = last_result(await direct({"app": "Notepad", "actions": []}))
    write = {"action": "type", "text": "hello"}
    click = {"action": "left_click", "coordinate": [20, 20], "screenshot_id": shot["screenshot_id"]}
    for steps in [[write, {"action": "key", "text": "ctrl+enter"}], [click, write]]:
        assert (await direct({"actions": steps}))["isError"]
    pc.keyboard.type.assert_not_called()
    pc.mouse.press.assert_not_called()
    assert not (await direct({"actions": [write]})).get("isError")
    assert not (await direct({"actions": [{"action": "key", "text": "enter"}]})).get("isError")


@pytest.mark.parametrize("event", ["key", "wheel", "move", "button"])
async def test_human_input_preempts_and_requires_a_new_view(pc, direct, call, monkeypatch, event):
    import asyncio

    permit = call.lease
    initial = await direct({"app": "Notepad", "actions": []})
    assert not initial.get("isError")
    before = last_result(initial)
    held = await direct({"actions": [{"action": "key_down", "text": "shift"}]})
    assert not held.get("isError")
    assert "screenshot_id" not in last_result(held)
    pc.keyboard.press.assert_called_once_with("shift")
    watcher = sdk.safety.Takeover(permit.call, asyncio.get_running_loop())
    monkeypatch.setattr(sdk.safety, "_watch", watcher)
    keyboard = sdk.safety._win32_event_filter
    keyboard(0x100, SimpleNamespace(time=1, flags=16, vkCode=65))
    watcher.pointer(0x201, SimpleNamespace(flags=1))
    await asyncio.sleep(0)
    assert not permit.paused
    if event == "key":
        keyboard(0x100, SimpleNamespace(time=1, flags=0, vkCode=65))
    else:
        watcher.pointer({"move": 0x200, "button": 0x201, "wheel": 0x20A}[event], SimpleNamespace(flags=0))
    assert watcher.pending == 0
    await asyncio.sleep(0)
    assert permit.paused and talk_control.overlay_state()["status"] == "Paused"
    pc.keyboard.release.assert_called_once_with("shift")
    args = {"actions": [{"action": "type", "text": "a"}]}
    assert (await direct(args))["isError"]
    permit.call.pause()
    permit.call.continue_work(1)
    permit.heard(1)
    permit.call.takeover(0)  # delayed callback cannot interrupt the next instruction
    assert payload(await direct(args))["code"] == "STALE_OBSERVATION"
    pc.keyboard.type.assert_not_called()
    after = last_result(await direct({"actions": []}))
    assert after["screenshot_id"] != before["screenshot_id"]
    assert not (await direct(args)).get("isError")
    pc.keyboard.type.assert_called_once_with("a")


async def test_only_a_push_of_the_mouse_takes_control(direct, call, monkeypatch):
    """Noise, a resting hand and a pointer moved by software are not a person."""
    import asyncio

    safety = sdk.safety
    at = [500, 500]
    clock = [100.0]
    monkeypatch.setattr(safety, "_cursor", lambda: tuple(at))
    monkeypatch.setattr(safety, "time", SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[0]))
    watcher = safety.TypedTakeover(call.lease.call, asyncio.get_running_loop())
    watcher.handoff = False
    monkeypatch.setattr(safety, "_watch", watcher)

    def move(dx, dy=0, *, came_from=None):
        x, y = came_from or at
        clock[0] += .008
        watcher.pointer(0x200, SimpleNamespace(flags=0, pt=SimpleNamespace(x=x + dx, y=y + dy)))
        at[:] = x + dx, y + dy

    for _ in range(400):
        move(0)
        move(2)
        move(-2, 1)
        move(0, -1)
    at[:] = 1500, 900  # an app, or the agent, placed the pointer elsewhere
    move(0)
    watcher.left = ((500, 500), clock[0])  # an event from just before the agent's own move
    move(1, came_from=(500, 500))
    watcher.pointer(0x202, SimpleNamespace(flags=0))
    clock[0] += 1
    move(0)  # a push counts from its own start, not from the last noise
    clock[0] += .48
    move(6)
    clock[0] += .02
    assert watcher.pending is None and not call.lease.paused
    move(6)
    assert watcher.pending == call.lease.revision
    await asyncio.sleep(0)
    assert call.lease.paused

    watcher.pending = None
    call.lease.call.taken = 0.0
    clock[0] += 1
    move(-10)
    assert watcher.pending is None
    move(20)  # back past its start, so the sum alone is only 10
    assert watcher.pending == call.lease.revision


async def test_travel_during_the_handoff_does_not_count_afterwards(direct, call, monkeypatch):
    import asyncio

    safety = sdk.safety
    clock = [100.0]
    monkeypatch.setattr(safety, "_cursor", lambda: (100, 100))
    monkeypatch.setattr(safety, "physical_held", lambda: False)
    monkeypatch.setattr(safety, "time", SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[0]))
    watcher = safety.TypedTakeover(call.lease.call, asyncio.get_running_loop())
    monkeypatch.setattr(safety, "_watch", watcher)

    def move(at, dx):
        clock[0] = 100 + at
        watcher.pointer(0x200, SimpleNamespace(flags=0, pt=SimpleNamespace(x=100 + dx, y=100)))

    move(.5, 10)  # below a push, so the quiet time goes on
    clock[0] = 100.61
    watcher.settle(None)
    assert not watcher.handoff
    move(.7, 2)
    assert watcher.pending is None
    move(.8, 10)
    assert watcher.pending == call.lease.revision


async def test_wrong_search_text_never_presses_enter(pc, direct, monkeypatch):
    monkeypatch.setattr(pc.uia, "focused_value", lambda: ((3,), "Unrelated"), raising=False)
    outcome = await direct({"app": "Paint", "actions": []})
    assert outcome["isError"] and "Search text differs" in payload(outcome)["error"]
    assert not any(c.args == ("enter",) for c in pc.keyboard.press.call_args_list)


async def test_negative_monitor_map_reaches_native_mark(pc, direct, call, monkeypatch):
    import sys

    shot = last_result(await direct({"app": "Edge", "actions": []}))
    mark = {"kind": "arrow", "points": [[12, 10], [49, 20]], "screenshot_id": shot["screenshot_id"]}
    assert not (await direct({"mark": mark, "actions": []})).get("isError")
    rendered = talk_control.overlay_state()["mark"]
    assert rendered.display_rect == (-300, -100, 300, 200)
    assert rendered.points[0][0] < 0
    rect = {"Monitor": (-300, -100, 0, 100)}
    monkeypatch.setitem(sys.modules, "win32api", SimpleNamespace(
        MonitorFromPoint=lambda point, flags: 7, GetMonitorInfo=lambda monitor: rect))
    monkeypatch.setattr(windows, "_frame_rect", lambda wid: (-290, -90, -90, 60))
    assert rendered.visible()
    rect["Monitor"] = (-300, -100, 1, 100)
    assert not rendered.visible()


async def test_reaching_for_idle_arrow_does_not_clear_it(pc, direct, call, monkeypatch):
    import asyncio

    lease = call.lease.call
    shot = last_result(await direct({"app": "Notepad", "actions": []}))
    mark = {"kind": "arrow", "points": [[5, 5], [35, 20]], "screenshot_id": shot["screenshot_id"]}
    assert not (await direct({"mark": mark, "actions": []})).get("isError")
    arrow = lease.mark
    assert arrow is not None
    watcher = sdk.safety.Takeover(lease, asyncio.get_running_loop())
    monkeypatch.setattr(sdk.safety, "_watch", watcher)
    lease.running = None
    watcher.pointer(0x200, SimpleNamespace(flags=0))
    await asyncio.sleep(0)
    assert talk_control.overlay_state()["mark"] is arrow
    lease.pending["old"] = 0
    lease.pause()
    watcher.pointer(0x200, SimpleNamespace(flags=0))
    await asyncio.sleep(0)
    assert lease.hold_revision != lease.revision


async def test_empty_queue_padding_keeps_unfinished_work_until_done(pc, direct, call):
    permit = call.lease
    empty = {"actions": [], "queued": []}
    assert not (await direct({"app": "Notepad", "actions": [], "queued": ["Check layout"]})).get("isError")
    assert not (await direct(empty)).get("isError")
    assert not (await direct(empty | {"question": "Which heading?"})).get("isError")
    permit.call.pause()
    permit.call.continue_work(1)
    permit.heard(1)
    assert permit.context_note()["queued"] == ["Check layout"]
    assert not (await direct(empty | {"state": "done"})).get("isError")
    assert not permit.context_note().get("queued")
    assert not (await direct(empty | {"progress": "Continuing with the first page"})).get("isError")
    assert permit.context_note() == {"state": "active", "progress": "Continuing with the first page"}


async def test_filled_optional_fields_from_direct_provider(pc, direct, call):
    empty = {"mark": {"kind": "none", "points": [], "screenshot_id": ""}, "app": "",
             "state": "active", "queued": [], "question": "", "actions": []}
    shot = last_result(await direct(empty | {"app": "Notepad"}))
    pc.uia.window_hit = 101
    click = {"action": "left_click", "coordinate": [20, 20], "duration_ms": 0, "text": "",
             "start_coordinate": [0, 0], "screenshot_id": shot["screenshot_id"]}
    result = await direct(empty | {"actions": [click]})
    assert not result.get("isError") and len(pc.mouse.press.call_args_list) == 1
    note = empty | {"question": "Which person?", "state": "paused"}
    assert (await direct(note | {"actions": [click]}))["isError"]
    assert not (await direct(note)).get("isError")
    assert call.lease.paused and len(pc.mouse.press.call_args_list) == 1


async def test_direct_batch_switches_apps_and_refreshes_observation(pc, direct, call):
    access.revoke("test")
    assert "computer_batch" in payload(await direct({"actions": []}))["error"]
    args = {"app": "Notepad", "actions": []}
    assert await sdk.talk_denial(call.lease, "test", None, "computer_batch", args) is None
    assert not call.lease.info()  # The permission callback never extends the grant.
    result = await direct(args)
    assert not result.get("isError")
    shot = last_result(result)
    assert shot["window_id"] == 101 and result["content"][-1]["type"] == "image"
    result = await direct({"app": "Edge", "actions": [
        {"action": "key", "text": "ctrl+l"}, {"action": "type", "text": "abc"},
    ]})
    assert not result.get("isError")
    assert pc.native.focused == [101, 202]
    assert "".join(c.args[0] for c in pc.keyboard.type.call_args_list) == "abc"
    after = last_result(result)
    assert after["window_id"] == 202 and after["screenshot_id"] != shot["screenshot_id"]
    assert call.lease.info()["apps"] == ["Edge", "Notepad"]
    assert not access.is_granted("test")


async def test_direct_launch_waits_for_matching_foreground(pc, direct):
    def launch(key):
        if key == "enter":
            pc.windows[:] = [replace(pc.windows[0], id=404, app="Paint", names=("Paint",),
                                     foreground=True)]

    pc.keyboard.press.side_effect = launch
    result = await direct({"app": "Paint", "actions": [{"action": "type", "text": "ok"}]})
    assert not result.get("isError") and last_result(result)["window_id"] == 404
    assert "".join(c.args[0] for c in pc.keyboard.type.call_args_list) == "Paintok"
    assert not pc.native.focused


@pytest.mark.parametrize("interrupt", [False, True])
async def test_direct_slow_launch_waits_once_and_respects_correction(pc, direct, call, monkeypatch, interrupt):
    elapsed = 0.0

    def sleep(inputs, duration):
        nonlocal elapsed
        if ("enter",) in [c.args for c in pc.keyboard.press.call_args_list]:
            elapsed += duration
            if elapsed >= 1.5:
                pc.windows[:] = [replace(pc.windows[0], id=404, app="Blender", names=("Blender",),
                                         foreground=True)]
                if interrupt:
                    call.lease.call.pause()
        inputs.check()

    monkeypatch.setattr(sdk.safety.SafeInput, "sleep", sleep)
    result = await direct({"app": "Blender", "actions": [{"action": "type", "text": "ok"}]})
    assert elapsed >= 1.5
    assert [c.args for c in pc.keyboard.press.call_args_list].count(("enter",)) == 1
    typed = "".join(c.args[0] for c in pc.keyboard.type.call_args_list)
    if interrupt:
        assert result["isError"] and payload(result)["code"] == "EXECUTION_OUTCOME_UNKNOWN"
        assert typed == "Blender" and not pc.captures
    else:
        assert not result.get("isError") and last_result(result)["window_id"] == 404
        assert typed == "Blenderok"
    assert not pc.native.focused


@pytest.mark.parametrize("step", [
    {"action": "open_application", "app": "Paint"},
    {"action": "focus_window", "window_id": 101},
])
async def test_direct_app_changes_must_use_batch_target(pc, direct, call, step):
    # Edge is foreground and Paint is closed. A stale step must not send text to Edge.
    call.lease.grant(["Edge", "Paint", "Notepad"])
    args = {"actions": [step, {"action": "type", "text": "hi"}]}
    result = await direct(args)
    pc.keyboard.type.assert_not_called()
    pc.keyboard.press.assert_not_called()
    assert not pc.native.focused and not pc.captures
    assert result["isError"] and "set app" in payload(result)["error"]
    assert "set app" in await sdk.talk_denial(call.lease, "test", None, "computer_batch", args)
    assert (await pc.tools[step["action"]](step))["isError"]
    assert not pc.native.focused and not pc.captures
    pc.keyboard.press.assert_not_called()


@pytest.mark.parametrize("delay, type_next", [(0, True), (4, True), (None, True), (None, False)])
async def test_direct_app_launch_focus_and_type(pc, direct, monkeypatch, delay, type_next):
    notepad = pc.windows.pop(0)

    elapsed = 0
    def launch(name, dispatch):
        dispatch(lambda: pc.windows.append(notepad) if delay == 0 else None)
        return True

    def sleep(inputs, seconds):
        nonlocal elapsed
        elapsed += seconds
        if delay and elapsed >= delay and not pc.native.focused:
            pc.windows.append(notepad)
        inputs.check()

    monkeypatch.setattr(sdk, "monotonic", lambda: elapsed)
    monkeypatch.setattr(sdk.safety.SafeInput, "sleep", sleep)
    monkeypatch.setattr(windows, "launch_app", launch)
    actions = [{"action": "type", "text": "hi"}] if type_next else []
    result = await direct({"app": "Notepad", "actions": actions})
    if delay is None:
        if type_next:
            assert result["isError"] and last_result(result)["code"] == "TARGET_CHANGED"
            assert last_result(result)["not_run"] == [0]
        else:
            assert not result.get("isError") and payload(result)["still_opening"]
        assert 7.99 <= elapsed <= 8.01 and not pc.keyboard.type.called
        return
    assert not result.get("isError"), result
    assert pc.native.focused == [101] and windows.foreground_window() == 101
    assert last_result(result)["window_id"] == 101
    assert "".join(c.args[0] for c in pc.keyboard.type.call_args_list) == "hi"


async def test_direct_never_types_into_another_granted_app_after_launch(pc, direct, call):
    call.lease.grant(["Edge"])
    result = await direct({"app": "Paint", "actions": [{"action": "type", "text": "no"}]})
    assert result["isError"] and payload(result)["code"] == "TARGET_CHANGED"
    assert payload(result)["outcome"] == "partial" and payload(result)["not_run"] == [0]
    assert "".join(c.args[0] for c in pc.keyboard.type.call_args_list) == "Paint"
    assert not pc.native.focused


async def test_direct_does_not_refocus_after_takeover(pc, direct, call):
    call.lease.grant(["Edge"])

    def takeover(key):
        pc.windows[:] = [replace(w, foreground=w.id == 202) for w in pc.windows]

    pc.keyboard.press.side_effect = takeover
    result = await direct({"app": "Notepad", "actions": [
        {"action": "key", "text": "a"}, {"action": "type", "text": "no"},
    ]})
    failure = last_result(result)
    assert result["isError"] and failure["code"] == "TARGET_CHANGED"
    assert failure["outcome"] == "partial" and failure["completed_actions"] == [0]
    assert pc.native.focused == [101]
    pc.keyboard.type.assert_not_called()


async def test_direct_never_launches_on_blocked_focus(pc, direct):
    pc.native.focus_result = False
    result = await direct({"app": "Notepad", "actions": []})
    assert result["isError"] and payload(result)["code"] == "FOCUS_BLOCKED"
    assert pc.native.focused == [101]
    pc.keyboard.press.assert_not_called()


async def test_direct_requires_observed_pointer_target(pc, direct):
    args = {"app": "Notepad", "actions": []}
    shot = payload(await direct(args))
    click = {"action": "left_click", "coordinate": [20, 20], "screenshot_id": shot["screenshot_id"]}
    for batch in [args | {"actions": [click]}, {"actions": [{"action": "left_click"}]},
                  {"actions": [click | {"screenshot_id": None}]}]:
        assert (await direct(batch))["isError"]
    assert pc.native.focused == [101]
    pc.mouse.press.assert_not_called()
    pc.uia.window_hit = 101
    result = await direct({"actions": [click]})
    assert not result.get("isError") and last_result(result)["window_id"] == 101
    assert last_result(result)["screenshot_id"] == shot["screenshot_id"]
    assert last_result(result)["unchanged"] and not any(i["type"] == "image" for i in result["content"])
    assert not (await direct({"actions": [click]})).get("isError")
    await direct({"actions": [{"action": "screenshot", "window_id": 101}]})
    stale = await direct({"actions": [click]})
    assert stale["isError"] and payload(stale)["code"] == "STALE_OBSERVATION"


@pytest.mark.parametrize("name", ["computer_batch", "request_access", "list_windows", "focus_window",
                                  "open_application", "type", "screenshot"])
async def test_direct_checks_every_rule_before_grant(pc, direct, call, name):
    call.denied = f"mcp__computer-use__{name}"
    args = {"app": "Notepad", "actions": [{"action": "type", "text": "no"}]}
    assert "saved rule" in await sdk.talk_denial(call.lease, "test", None, "computer_batch", args)
    assert "saved rule" in payload(await direct(args))["error"]
    assert not call.lease.info() and not pc.native.focused and not pc.captures
    pc.keyboard.type.assert_not_called()


async def test_direct_requires_valid_grant_enabled_control_and_current_speech(pc, direct, call,
                                                                            monkeypatch):
    args = {"app": "Notepad", "actions": []}
    for extra in [{"app": "Notepad -x"}, {"app": "a/b"}, {"clipboardRead": True},
                  {"app": None}, {"systemKeyCombos": True}, {"actions": None}]:
        assert (await direct(args | extra))["isError"]
    with monkeypatch.context() as patch:
        patch.setattr("app.api.computer_use.get_computer_use_enabled", lambda: False)
        assert "disabled" in payload(await direct(args))["error"]
    call.lease.call.revision += 1
    assert (await direct(args))["isError"]
    assert not call.lease.call.apps and not pc.native.focused and not pc.captures


async def test_non_direct_batch_cannot_select_an_app(pc, call):
    for lease in (call.lease, None):
        call.lease = lease
        if lease:
            lease.grant(["Notepad"])
        result = await pc.tools["computer_batch"]({"app": "Edge", "actions": []})
        assert result["isError"] and payload(result)["code"] == "PERMISSION_REQUIRED"
        assert not pc.native.focused and not pc.captures


@pytest.mark.parametrize("interrupt", ["revision", "stop"])
async def test_direct_interruption_during_lookup_stops_before_focus(pc, direct, call, monkeypatch,
                                                                   interrupt):
    def interrupt_lookup(displays):
        if interrupt == "revision":
            call.lease.call.revision += 1
        else:
            abort.request_stop("test")
        return pc.windows

    monkeypatch.setattr(windows, "list_windows", interrupt_lookup)
    result = await direct({"app": "Notepad", "actions": [{"action": "type", "text": "no"}]})
    assert result["isError"] and not pc.native.focused and not pc.captures
    pc.keyboard.type.assert_not_called()


async def test_direct_keeps_input_guards(pc, direct, monkeypatch):
    args = {"app": "Notepad", "actions": [{"action": "key", "text": "ctrl+v"}]}
    with monkeypatch.context() as patch:
        patch.setattr(windows, "input_desktop_locked", lambda: True)
        assert payload(await direct(args))["code"] == "DESKTOP_LOCKED"
        assert not pc.native.focused
    assert payload(await direct(args))["code"] == "PERMISSION_REQUIRED"
    pc.keyboard.press.assert_not_called()
    pc.read.assert_not_called()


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
