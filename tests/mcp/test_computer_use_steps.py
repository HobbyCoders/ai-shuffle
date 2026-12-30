"""Desktop step results, synthetic input and capture only."""
import json
from dataclasses import replace

import pytest

from app.core.provider import delegated_saved_rules as rules
from app.mcp import computer_use_sdk as sdk
from app.mcp.computer_use import abort, scaling, windows
from app.mcp.sdk_compat import patch_sdk_server
from tests.mcp import test_computer_use_tools as base

pytest.importorskip("PIL.Image")
desktop = base.desktop
payload = base.payload


_real_reference = scaling.DisplayManager.reference
_real_settle = scaling.settle


@pytest.mark.parametrize("effect", ["x", "hello", "sixty", "checkbox", "highlight", "blink", "late", "none",
                                    "mouse_up", "left_mouse_up", "key_up", "no_reference"])
async def test_rendered_reaction(desktop, monkeypatch, effect):
    import time
    from types import SimpleNamespace
    from PIL import Image, ImageDraw
    import mss

    monkeypatch.setattr(scaling.DisplayManager, "reference", _real_reference)
    monkeypatch.setattr(scaling, "settle", _real_settle)
    monitor = desktop.monitors[1]
    monitor.update(width=1920, height=1080)
    blank = Image.new("RGB", (1920, 1080), "white")
    frame = blank.copy()
    draw = ImageDraw.Draw(frame)
    if effect == "blink":
        draw.rectangle((502, 230, 503, 249), fill="black")
    elif effect == "checkbox":
        draw.rectangle((503, 230, 518, 245), outline="black")
        draw.line([(505, 237), (509, 241), (516, 233)], fill="blue", width=2)
    elif effect == "highlight":
        draw.rectangle((505, 208, 594, 237), fill="blue")
    elif effect != "none":
        draw.text((505, 208), "a" * 60 if effect == "sixty" else effect, fill="black")
    def render(img):
        return SimpleNamespace(width=img.width, height=img.height, rgb=img.tobytes(),
                               raw=bytearray(img.tobytes("raw", "BGRX")))
    old, new = render(blank), render(frame)
    acted = []
    def record(*args):
        acted.append(time.monotonic())
    samples = []
    def grab(self, region):
        samples.append(bool(acted))
        if not acted and effect == "no_reference":
            raise OSError("no reference")
        return new if acted and (effect != "late" or time.monotonic() - acted[0] >= .3) else old
    monkeypatch.setattr(mss.mss, "grab", grab)
    tools = desktop.tools
    if effect.endswith("_up"):
        args = {"text": "shift"} if effect == "key_up" else {}
        device = desktop.keyboard if args else desktop.mouse
        assert payload(await tools[effect.replace("_up", "_down")](args))["success"]
        assert not device.release.called
        samples.clear()
        device.release.side_effect = record
        result = await tools[effect](args)
        device.release.assert_called_once()
    else:
        desktop.keyboard.type.side_effect = record
        result = await tools["type"]({"text": "hello" if effect == "hello" else "x"})
    info = notes(result)[-1]
    assert samples[0] is False and samples[-1] is True
    if effect == "no_reference":
        assert "changed" not in info
    else:
        reacted = effect not in ("blink", "none")
        assert info["changed"] is info["settled"] is reacted, info
        if effect == "late":
            assert time.monotonic() - acted[0] >= .6


async def test_guidance_and_search(desktop):
    from fluid.codemode.projection import Projection
    from fluid.tools.mcp.bridge_child import tool_entry
    from fluid.tools.mcp.bundled_server import _answer
    from fluid.tools.registry import ToolCtx, ToolRegistry, ToolSpec

    text = sdk.system_guidance()
    specs = [ToolSpec(name="mcp__computer-use__" + name, description=t.description, input_schema=t.input_schema)
             for name, t in desktop.catalog.items()]
    registry = ToolRegistry()
    for spec in specs:
        registry.register_builtin(spec, None)
    projection = Projection(specs, deferred={s.name for s in specs})
    descriptions = [s.description for s in specs]
    print("guidance", len(text), "descriptions", sum(map(len, descriptions)))
    import os
    if os.environ.get("MEASURE_DESKTOP_TOKENS"):
        import tiktoken
        enc = tiktoken.get_encoding("o200k_base")
        print("guidance tokens", len(enc.encode(text)), "description tokens", sum(map(len, enc.encode_batch(descriptions))))
    assert sum(map(len, descriptions)) <= 5100
    # Claude Code owns its private ToolSearch ranking. Exercise the actual
    # deferred MCP list it searches, including the bridge's wire conversion.
    listing = await _answer(registry, ToolCtx(), {"op": "list"}, deferred=lambda name: True)
    claude = [tool_entry(row) for row in listing["tools"]]
    for term in ("window_id", "element_id", "coordinate", "screenshot_id", "clipboard", "drag", "launch"):
        names = [s.name.split("__")[-1] for s in registry.search_tools(term)]
        cli = sorted(row["name"].split("__")[-1] for row in claude
                     if term in f'{row["name"]} {row["description"].splitlines()[0]}'.lower())
        print(term, names)
        assert cli == names
        assert names == [leaf for leaf, _ in projection.search(term)]
    assert len(text) <= 1990 and "settled" in text
    assert len(text.split("\n- ")) == len(set(text.split("\n- ")))
    for name in ("left_click", "right_click", "scroll", "left_click_drag"):
        assert name in dict(projection.search("screenshot_id"))


def notes(result):
    return [json.loads(item["text"]) for item in result["content"] if item["type"] == "text"]


async def test_overlay_is_not_evidence_of_a_reaction(desktop, monkeypatch):
    monkeypatch.setattr("app.mcp.computer_use.overlay.capture_unreliable", True)
    info = notes(await desktop.tools["key"]({"text": "a"}))[-1]
    assert info["changed"] is info["settled"] is False


async def test_window_closed_by_action_does_not_capture_full_display(desktop):
    tools = desktop.tools
    await tools["request_access"]({"apps": ["Notepad"], "reason": "test"})
    await tools["focus_window"]({"window_id": 101, "view": False})
    desktop.keyboard.press.side_effect = lambda key: desktop.windows.clear()
    result = await tools["key"]({"text": "a"})
    assert payload(result)["success"] and notes(result)[-1]["view_missing"]
    assert not desktop.captures


async def test_stop_during_first_reaction_wait_and_contention(desktop, monkeypatch):
    import asyncio
    import threading
    from app.mcp.computer_use import access, safety
    from fluid.tools.registry import StepView, current_step_view

    entered, stop = threading.Event(), threading.Event()
    step = StepView(interrupted=stop.is_set)
    token = current_step_view.set(step)
    try:
        assert payload(await desktop.tools["key"]({"text": "a"}))["success"]
    finally:
        current_step_view.reset(token)

    def wait(self, window, check, sleep, before):
        entered.set()
        for _ in range(40):
            check()
            sleep(.025)
        pytest.fail("stop was ignored")

    monkeypatch.setattr(scaling.DisplayManager, "wait_for_view", wait)
    other = sdk.create_computer_use_server(enabled=True, session_id="other")
    access.grant("other")
    task = asyncio.create_task(step.capture())
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        result = await other["key"]({"text": "z"})
        assert payload(result)["code"] == "DESKTOP_BUSY"
    finally:
        stop.set()
        access.revoke("other")
        view = await asyncio.wait_for(task, 2)
    assert json.loads(view.text)["view_missing"] and not view.images
    assert not safety.DESKTOP_LOCK.locked() and not desktop.captures
    assert desktop.keyboard.press.call_count == 1


async def test_action_view_stable_and_explicit_invalidation(desktop):
    t = desktop.tools
    await t["request_access"]({"apps": ["Notepad"], "reason": "test"})
    result = await t["focus_window"]({"window_id": 101})
    assert [item["type"] for item in result["content"]].count("image") == 1
    info = notes(result)[-1]
    assert info["settled"] and info["window_id"] == 101
    shot = info["screenshot_id"]
    await t["ui_tree"]({"window_id": 101})
    desktop.uia.window_hit = 101
    click = {"coordinate": [20, 20], "screenshot_id": shot}
    for name, args in [("left_click", click), ("type", {"text": "X"}), ("left_click", click),
                       ("click_element", {"element_id": shot + "/2"})]:
        result = await t[name](args)
        assert notes(result)[-1]["unchanged"] and notes(result)[-1]["screenshot_id"] == shot
        assert all(i["type"] == "text" for i in result["content"])
    assert (await t["screenshot"]({"window_id": 101}))["content"][1]["type"] == "image"
    assert payload(await t["left_click"](click))["code"] == "STALE_OBSERVATION"


@pytest.mark.parametrize("reason", ["deny", "ancestor", "capture", "opt_out", "hold"])
async def test_missing_view_never_fails_or_bypasses(desktop, monkeypatch, reason):
    t = desktop.tools
    monkeypatch.setattr(rules, "saved_rule_decision", lambda *args:
                        "deny" if reason == "deny" and args[2].endswith("__screenshot") else None)
    if reason == "ancestor":
        from app.core.permission_handler import permission_handler
        monkeypatch.setattr(permission_handler, "sessions_denying", lambda *args: {"parent"})
        monkeypatch.setattr("app.core.provider_agent_approvals.lineage", lambda sid: [sid, "parent"])
    if reason == "capture":
        monkeypatch.setattr(scaling.DisplayManager, "capture", lambda *a, **kw: 1 / 0)
    result = await t["key_down" if reason == "hold" else "key"]({"text": "a", "view": reason != "opt_out"})
    assert payload(result)["success"] and not desktop.captures
    if reason in ("deny", "ancestor", "capture"):
        assert notes(result)[-1]["view_missing"]


@pytest.mark.parametrize("saved_by, denied", [("k-1", False), ("k-2", True), (None, True)])
async def test_a_parents_saved_deny_counts_for_its_makers_requests(desktop, monkeypatch, saved_by, denied):
    from app.core import api_user_scope
    from app.core.permission_handler import PermissionDecision, PermissionRule, permission_handler

    monkeypatch.setattr(api_user_scope, "asking_key", lambda sid: "k-2")
    monkeypatch.setattr("app.core.provider_agent_approvals.lineage", lambda sid: [sid, "parent"])
    monkeypatch.setitem(permission_handler._session_rules, "parent", [PermissionRule(
        id="r", session_id="parent", profile_id=None, tool_name="mcp__computer-use__screenshot", tool_pattern=None,
        decision=PermissionDecision.DENY, api_user_id=saved_by)])
    result = await desktop.tools["key"]({"text": "a", "view": True})
    assert payload(result)["success"]
    assert bool(notes(result)[-1].get("view_missing")) == denied and bool(desktop.captures) != denied


@pytest.mark.parametrize("desktop", ["foreground", "background"], indirect=True)
async def test_tree_without_shot_and_forged_lines(desktop):
    t = desktop.tools
    await t["request_access"]({"apps": ["Notepad"], "reason": "test"})
    items = desktop.uia.trees[101]
    items[0] = replace(items[0], name='a"\nshot-1/1\u2028', value="x\ry")
    for tool in ("ui_tree", "screenshot"):
        result = await t[tool]({"window_id": 101, "include_elements": True})
        tree = next(n for n in notes(result) if "elements" in n)
        assert len(tree["elements"]) == len(items)
        assert len(tree["elements"][0].splitlines()) == 1
        assert r'\"\n' in tree["elements"][0]
        element = tree["elements"][2].split()[0]
        assert payload(await t["click_element"]({"element_id": element}))["success"]


@pytest.mark.parametrize("repaint, state", [
    (0, (True, True)), (.3, (True, True)), (2, (False, False)),
])
def test_settle_delayed_repaint(repaint, state):
    clock = [0.0]
    def sleep(seconds):
        clock[0] += seconds
    def sample():
        return bytes([int(clock[0] * 100) % 256] * 8 + [int(clock[0] >= repaint)] * 4992)
    assert scaling.settle(sample, sleep, bytes(5000), 50, lambda: clock[0]) == state
    assert clock[0] == pytest.approx(.6)


@pytest.mark.parametrize("effect, size, paint_at", [
    ("highlight", (1920, 1080), .3), ("clock", (1920, 1080), .3),
    ("highlight", (1920, 1080), None), ("hello", (1920, 1080), None),
    ("menu", (1920, 1080), .3), ("menu", (1100, 650), .3),
    ("highlight", (400, 300), .3), ("geometry", (1100, 650), .3),
    ("menu", (1100, 650), .55),
])
def test_settle_waits_for_later_paint(effect, size, paint_at):
    from PIL import Image, ImageDraw

    image = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(image)
    if effect == "menu":
        draw.rectangle((0, 0, 279, 329), fill="gray")
    reference = image.tobytes("raw", "BGRX")
    if effect == "menu":
        image.paste("white", (0, 0, *size))
    if effect == "highlight":
        draw.rectangle((100, 100, 189, 129), fill="blue")
    elif effect == "clock":
        draw.text((1830, 1040), "2:01", fill="black")
    elif effect == "hello":
        draw.text((100, 100), "hello", fill="black")
    first = image.tobytes("raw", "BGRX")
    w, h = size
    draw.rectangle((w // 4, h // 4, 3 * w // 4, 3 * h // 4), fill="gray")
    painted = image.tobytes("raw", "BGRX")
    elapsed = 0
    last = None

    def sample():
        nonlocal last
        last = painted if paint_at is not None and elapsed >= paint_at else first
        return last

    def sleep(duration):
        nonlocal elapsed
        elapsed = round(elapsed + duration, 3)

    assert scaling.settle(sample, sleep, reference, w, lambda: elapsed,
                          geometry_changed=effect == "geometry") == (True, True)
    assert last is (painted if paint_at is not None else first)
    assert elapsed == pytest.approx(.65 if paint_at == .55 else .6)


@pytest.mark.parametrize("dpi_scale, caret", [
    (1, (1, 20)), (2, (2, 40)), (1.5, (3, 31)), (1, (8, 16)), (1, (12, 2)),
    (1.25, (4, 40)), (1.75, (18, 35)), (1, None), (2, None),
])
def test_settle_caret_or_character(dpi_scale, caret):
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (400, 200), "white")
    reference = image.tobytes("raw", "BGRX")
    draw = ImageDraw.Draw(image)
    if caret:
        w, h = caret
        draw.rectangle((100, 50, 99 + w, 49 + h), fill="black")
    else:
        glyph = Image.new("RGB", (16, 16), "white")
        ImageDraw.Draw(glyph).text((0, 0), "x", fill="black")
        size = int(16 * dpi_scale)
        image.paste(glyph.resize((size, size), Image.Resampling.NEAREST), (100, 50))
    frame = image.tobytes("raw", "BGRX")
    elapsed = 0

    def sleep(duration):
        nonlocal elapsed
        elapsed += duration

    assert scaling.settle(lambda: frame, sleep, reference, image.width, lambda: elapsed,
                          dpi_scale=dpi_scale) == (not caret, not caret)
    assert elapsed == pytest.approx(.6)


def test_small_edit_with_delayed_last_sample():
    # If the host resumes after the cap, a small static edit has still had
    # the full observation window. Don't report continuing motion.
    elapsed = 0
    def sleep(duration):
        nonlocal elapsed
        elapsed += duration if elapsed < .5 else .6

    frame = bytes([255]) * 100 + bytes(40000 - 100)
    assert scaling.settle(lambda: frame, sleep, bytes(40000), 100, lambda: elapsed) == (True, True)
    assert elapsed > 1


def test_settle_cap_and_stop():
    clock = [0.0]
    def sleep(seconds):
        clock[0] += seconds
    def sample():
        return bytes([int(clock[0] * 100) % 256] * 5000)
    assert scaling.settle(sample, sleep, bytes(5000), 50, lambda: clock[0]) == (True, False)
    assert .9 <= clock[0] <= 1.01
    clock[0] = 0
    def stop(seconds):
        sleep(seconds)
        if clock[0] >= .3:
            raise abort.Aborted()
    with pytest.raises(abort.Aborted):
        scaling.settle(lambda: bytes(5000), stop, bytes(5000), 50, lambda: clock[0])


@pytest.mark.parametrize("state", ["slow", "missing", "hosted", "stop", "batch"])
async def test_cold_apps_folder(desktop, monkeypatch, state):
    clock = [0.0]
    def sleep(inputs, duration):
        clock[0] += duration
        if state == "stop" and clock[0] >= 3:
            abort.request_stop("test")
        if state == "slow" and clock[0] >= 4 and not desktop.native.focused:
            desktop.windows.append(notepad)
        inputs.check()

    monkeypatch.setattr(sdk.sys, "platform", "win32")
    monkeypatch.setattr(sdk, "monotonic", lambda: clock[0])
    monkeypatch.setattr(sdk.safety.SafeInput, "sleep", sleep)
    monkeypatch.setattr(windows, "launch_app", lambda name, dispatch: dispatch(lambda: None) or True)
    t = desktop.tools
    notepad = desktop.windows.pop(0)
    app = "Windows PowerShell" if state == "hosted" else "Notepad"
    if state == "hosted":
        desktop.windows[0] = replace(desktop.windows[0], app="Terminal", names=("Windows Terminal",))
    await t["request_access"]({"apps": [app], "reason": "test"})
    if state == "batch":
        result = await t["computer_batch"]({"actions": [
            {"action": "open_application", "app": app}, {"action": "type", "text": "private"}]})
        assert result["isError"] and notes(result)[-1]["code"] == "TARGET_CHANGED"
        assert notes(result)[-1]["completed_actions"] == [0]
    else:
        result = await t["open_application"]({"app": app, "view": False})
        if state == "slow":
            assert 4 <= clock[0] < 4.2 and desktop.native.focused == [101]
            assert payload(result)["success"]
        elif state == "stop":
            assert result["isError"] and 3 <= clock[0] < 3.2
        else:
            assert 7.99 <= clock[0] <= 8.01
            assert payload(result)["success"] and payload(result)["still_opening"]
            assert "still be opening" in payload(result)["note"]
            assert not desktop.native.focused
            assert payload(await t["list_granted_applications"]({}))["apps"] == [app]
    desktop.keyboard.type.assert_not_called()


def test_launch_exact_only():
    assert windows.unique_app("Paint", [("MS Paint", 1), ("Paint.exe", 2)]) is None
    assert windows.unique_app("Paint", [("paint", 1), ("Paint.exe", 2)]) == 1
    assert windows.unique_app("Paint", [(" paint ", 1), ("PAINT", 2)]) is None
    assert windows.unique_app("Paint", [("MS Paint", 1)]) is None
    assert windows.unique_app(" Notepad ", [("Notepad++", 1), ("NOTEPAD", 2)]) == 2
    assert windows.unique_app("QQ", [("QQ音乐", 1)]) is None
    assert windows.unique_app("Éditeur", [("E\u0301diteur", 1)]) == 1
    assert not windows.app_granted("Notepad++", ["Notepad"])


@pytest.mark.parametrize("focus", [True, False])
async def test_launch_then_type_in_batch(desktop, monkeypatch, focus):
    import threading

    await desktop.tools["request_access"]({"apps": ["Notepad"], "reason": "test"})
    monkeypatch.setattr(sdk.sys, "platform", "win32")
    notepad = desktop.windows.pop(0)
    desktop.native.focus_result = focus
    responsive = threading.Event()

    def launch():
        def check_stop_lock():
            with abort._LOCK:
                responsive.set()
        threading.Thread(target=check_stop_lock).start()
        assert responsive.wait(1)
        desktop.windows.append(notepad)

    def dispatch(name, send):
        send(launch)
        return True

    monkeypatch.setattr(windows, "launch_app", dispatch)
    result = await desktop.tools["computer_batch"]({"actions": [
        {"action": "open_application", "app": "Notepad"}, {"action": "type", "text": "x"}]})
    assert desktop.native.focused == [101]
    if focus:
        assert not result.get("isError"), result
        desktop.keyboard.type.assert_called_once_with("x")
    else:
        assert notes(result)[-1]["code"] == "FOCUS_BLOCKED"
        desktop.keyboard.type.assert_not_called()


@pytest.mark.parametrize("end", ["\n", "\t"])
async def test_type_checks_focus_after_navigation(desktop, monkeypatch, end):
    sent = []
    def send(chunk):
        sent.append(chunk)
        monkeypatch.setattr(windows, "foreground_window", lambda: 101)
        return len(chunk.encode("utf-16-le"))
    monkeypatch.setattr(windows, "unicode_available", lambda: True)
    monkeypatch.setattr(windows, "send_text", send)
    response = await desktop.tools["type"]({"text": "abc" + end + "private"})
    assert sent == ["abc" + end]
    assert payload(response)["outcome"] == "partial"


@pytest.mark.parametrize("platform", ["darwin", "linux"])
async def test_long_paste_on_other_platforms(desktop, monkeypatch, platform):
    await desktop.tools["request_access"]({"apps": ["Notepad"], "reason": "test", "clipboardWrite": True})
    monkeypatch.setattr(sdk.sys, "platform", platform)
    result = await desktop.tools["type"]({"text": "hello" * 12})
    assert payload(result)["method"] == "clipboard"
    desktop.write.assert_called_once_with("hello" * 12)
    desktop.keyboard.press.assert_any_call("cmd" if platform == "darwin" else "ctrl")


async def test_unicode_and_partial_interruption(desktop, monkeypatch):
    events = []
    monkeypatch.setattr(windows, "unicode_available", lambda: True)
    def send(chunk):
        events.extend(windows.key_events(chunk))
        return len(windows.key_events(chunk))
    monkeypatch.setattr(windows, "send_text", send)
    result = await desktop.tools["type"]({"text": "A!😀\r\n\t"})
    assert payload(result)["method"] == "unicode"
    assert events == [(vk, unit, flags | up) for vk, unit, flags in [
        (0, 65, 4), (0, 33, 4), (0, 0xD83D, 4), (0, 0xDE00, 4), (13, 0, 0), (9, 0, 0)] for up in (0, 2)]
    def interrupt(chunk):
        abort.request_stop("test")
        return send(chunk)
    monkeypatch.setattr(windows, "send_text", interrupt)
    events.clear()
    result = await desktop.tools["type"]({"text": "x" * 2000})
    assert payload(result)["outcome"] == "partial" and 0 < len(events) < 4000


async def test_reload_two_native_cells(desktop, monkeypatch):
    from fluid.codemode.session import CodeModeSession
    from fluid.engine.native import NativeLoop
    from fluid.events import ToolResult, UserTurn
    from fluid.events.model import event_to_dict
    from fluid.permissions.engine import PermissionEngine
    from fluid.providers.base import ProviderCaps, StreamChunk
    from fluid.store.base import MemoryStore
    from fluid.tools.registry import ToolRegistry

    from app.core.provider.fluid_tool_bridge import register_recorded_sdk_servers
    from app.core.provider.fluid_transcript import _inner_calls_by_block

    class Provider:
        name = "anthropic"
        caps = ProviderCaps()
        acted = False

        async def stream(self, request):
            yield StreamChunk("message_start", {"usage": {"input_tokens": 1}})
            if not self.acted:
                self.acted = True
                for index, key in enumerate("ab"):
                    yield StreamChunk("block_start", {"index": index, "block_type": "tool_use",
                                                      "tool_name": "run_python", "tool_use_id": key})
                    code = f"from tools.key import key\nkey(text='{key}')"
                    yield StreamChunk("tool_args_delta", {"index": index, "partial_json": json.dumps({"code": code})})
                    yield StreamChunk("block_stop", {"index": index})
                stop = "tool_use"
            else:
                yield StreamChunk("block_start", {"index": 0, "block_type": "text"})
                yield StreamChunk("text_delta", {"index": 0, "text": "done"})
                yield StreamChunk("block_stop", {"index": 0})
                stop = "end_turn"
            yield StreamChunk("usage", {"usage": {"output_tokens": 1}, "stop_reason": stop})
            yield StreamChunk("message_stop", {})

    monkeypatch.setattr("app.mcp.sdk_compat.patch_sdk_server", patch_sdk_server)
    cfg = sdk.create_computer_use_server(enabled=True, session_id="test")
    registry = ToolRegistry()
    register_recorded_sdk_servers(registry, {"computer-use": cfg})
    store = MemoryStore()
    loop = NativeLoop(provider=Provider(), store=store, model="claude-sonnet-5", registry=registry,
                      codemode=CodeModeSession(registry), permissions=PermissionEngine("never_ask"))
    try:
        await loop.submit(UserTurn(content="act"))
        await loop.wait_turn()
        sid = loop.session_id
    finally:
        await loop.aclose()
    events = await store.events_since(sid, 0)
    results = [e for e in events if isinstance(e, ToolResult)]
    assert [e.tool_use_id for e in results if e.name == "run_python"] == ["a", "b"]
    assert [e.tool_use_id for e in results if e.images] == ["b"]
    calls = _inner_calls_by_block([{"event": event_to_dict(e)} for e in events], {"a", "b"})
    assert {key: [r["input"]["text"] for r in rows] for key, rows in calls.items()} == {"a": ["a"], "b": ["b"]}


async def test_actions_through_kernel_and_sdk_bridge(desktop, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from fluid.codemode.session import CodeModeSession
    from fluid.permissions.engine import PermissionEngine
    from fluid.tools.registry import StepView, ToolCtx, ToolRegistry, current_step_view

    from app.core.provider.fluid_tool_bridge import register_recorded_sdk_servers

    monkeypatch.setattr("app.mcp.sdk_compat.patch_sdk_server", patch_sdk_server)
    cfg = sdk.create_computer_use_server(enabled=True, session_id="test")
    registry = ToolRegistry()
    assert register_recorded_sdk_servers(registry, {"computer-use": cfg}) == ["computer-use"]
    loop = SimpleNamespace(registry=registry, ctx=ToolCtx(extra={}), hooks=None, _emit=AsyncMock(),
                           permissions=PermissionEngine("never_ask"),
                           _await_permission=AsyncMock(return_value=("allow", None, None)))
    session = CodeModeSession(registry)
    step = StepView()
    token = current_step_view.set(step)
    try:
        result = await session.run_python(sid="test", turn_id="t", loop=loop, input={
            "code": "from tools.key import key\nfor char in 'abcde': key(text=char)", "timeout": 10})
        assert not result.is_error, result.text
        assert desktop.keyboard.press.call_count == 5
        assert not result.images and not desktop.captures
        view = await step.capture()
        assert len(desktop.captures) == len(view.images) == 1
        assert "screenshot_id" in view.text and "settled" in view.text
    finally:
        current_step_view.reset(token)
        await session.aclose()


@pytest.mark.parametrize("invalidate", ["move", "display", "layout", "release", "cancel", "turn"])
async def test_auto_does_not_resurrect_stale_ids(desktop, invalidate):
    t = desktop.tools
    await t["request_access"]({"apps": ["Notepad"], "reason": "test"})
    result = await t["focus_window"]({"window_id": 101})
    shot = notes(result)[-1]["screenshot_id"]
    await t["ui_tree"]({"window_id": 101})
    if invalidate == "move":
        desktop.windows[0] = replace(desktop.windows[0], bounds=(11, 10, 100, 50))
    elif invalidate == "display":
        await t["switch_display"]({"display": "Display 2"})
    elif invalidate == "layout":
        desktop.monitors[1]["width"] += 1
    elif invalidate == "release":
        await t["release_control"]({})
    elif invalidate == "cancel":
        abort.cancel_inflight("test")
    elif invalidate == "turn":
        abort.request_stop("test")
        abort.resume("test")
    assert payload(await t["key"]({"text": "a"}))["success"]
    for name, args in [("left_click", {"coordinate": [15, 15], "screenshot_id": shot}),
                       ("click_element", {"element_id": shot + "/2"})]:
        assert payload(await t[name](args))["code"] == "STALE_OBSERVATION"
    desktop.mouse.press.assert_not_called()


@pytest.mark.parametrize("cause", ["short", "focus", "grant"])
async def test_unicode_chunk_checks(desktop, monkeypatch, cause):
    from app.mcp.computer_use import access

    sent = []
    def send(chunk):
        sent.append(chunk)
        if cause == "short":
            return 3
        if cause == "focus":
            monkeypatch.setattr(windows, "foreground_window", lambda: 101)
        else:
            access.revoke("test")
        return len(chunk.encode("utf-16-le"))

    monkeypatch.setattr(windows, "unicode_available", lambda: True)
    monkeypatch.setattr(windows, "send_text", send)
    response = await desktop.tools["type"]({"text": "x" * 63 + "😀more"})
    assert payload(response)["outcome"] == "partial"
    assert sent == ["x" * 63 + "😀"]
    desktop.write.assert_not_called()
