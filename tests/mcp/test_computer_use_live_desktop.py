"""Synthetic Live window only: no real capture, COM, hook or input."""

import asyncio
import io
import json
import os
import threading
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.mcp.computer_use import abort, access, activity, safety, scaling, uia, windows
from app.mcp.computer_use import live_desktop as live

BOUNDS = (-200, 10, 100, 50)
OUTER = (-202, 8, -98, 62)
CLICK = {"action": "click", "element": 1, "box": [0, 0, 1000, 1000]}
EDIT = {"action": "set_value", "element": 2, "value": "approved"}


class _Provider(uia.ComProvider):
    """Keep the actual pattern dispatch path, replace only its COM objects."""

    def __init__(self, state):
        self.state = state
        self.UIA = SimpleNamespace(
            **{
                f"IUIAutomation{kind}Pattern": kind
                for kind in ("Invoke", "Toggle", "SelectionItem", "ExpandCollapse", "Value", "Scroll")
            }
        )

    def tree(self, hwnd, **kwargs):
        assert hwnd == 101 and kwargs["interactive_only"] and kwargs["max_elements"] <= 64
        self.state.walks += 1
        return self.state.nodes, None

    def find(self, hwnd, runtime_id):
        el = next(e for e in self.state.nodes if e.runtime_id == runtime_id)
        return el, self

    def GetCurrentPattern(self, pattern):
        return self

    def QueryInterface(self, iface):
        assert iface in ("Value", "Invoke")
        self.state.before_dispatch()
        return self

    def Invoke(self):
        self.state.events.append(("invoke",))

    def SetValue(self, value):
        self.state.events.append(("value", value))

    def read(self, handle):
        return self.state.nodes[1]

    def close(self):
        pass


@pytest.fixture
async def fake(monkeypatch):
    win = windows.WindowInfo(
        101,
        "Example",
        "Editor",
        "editor.exe",
        os.getpid() + 7,
        "normal",
        True,
        BOUNDS,
        1,
        ("Editor",),
    )
    button = uia.Element((1,), "Button", "Go", rect=(-190, 20, -170, 40), actions=("invoke",))
    field = uia.Element(
        (2,),
        "Edit",
        "sensitive",
        rect=(-160, 30, -105, 45),
        value="private",
        actions=("set_value",),
    )
    s = SimpleNamespace(
        win=win,
        sid=str(uuid4()),
        events=[],
        order=[101],
        walks=0,
        surfaces=0,
        grabs=0,
        hit=101,
        elevated=False,
        front=101,
        locked=False,
        before_dispatch=lambda: None,
        pixels=bytearray(b"\x10\x20\x30\x00" * (104 * 54)),
        nodes=[
            button,
            field,
            replace(field, password=True),
            replace(field, offscreen=True),
            replace(field, rect=(-240, 0, -180, 30)),
            replace(field, enabled=False),
        ],
    )
    user = SimpleNamespace(
        GetClassNameW=None,
        IsWindowVisible=lambda h: True,
        IsIconic=lambda h: False,
        GetAsyncKeyState=lambda k: 0x8000 if getattr(s, "held", False) else 0,
        EnumWindows=lambda callback, _: all(callback(h, 0) for h in s.order),
    )
    kernel = SimpleNamespace(OpenProcess=lambda *args: 1, CloseHandle=lambda h: None)
    monkeypatch.setattr(
        windows, "_api", lambda: (None, None, user, kernel, None, None, lambda f: f)
    )
    monkeypatch.setattr(windows, "_require_windows", lambda: None)
    monkeypatch.setattr(windows, "foreground_window", lambda: s.front)
    monkeypatch.setattr(windows, "input_desktop_locked", lambda: s.locked)
    monkeypatch.setattr(windows, "_text", lambda *args: "Example")
    monkeypatch.setattr(windows, "_describe", lambda *args: s.win)
    monkeypatch.setattr(windows, "_listable", lambda h: True)
    monkeypatch.setattr(windows, "_cloaked", lambda h: False)
    monkeypatch.setattr(windows, "_window_rect", lambda h: OUTER)
    monkeypatch.setattr(windows, "_frame_rect", lambda h: OUTER)
    monkeypatch.setattr(windows, "_pid", lambda h: os.getpid() if h == 900 else s.win.pid)
    monkeypatch.setattr(windows, "_elevated", lambda h: s.elevated)
    monkeypatch.setattr(windows, "window_at", lambda point: s.hit)
    monkeypatch.setattr(safety, "ensure_started", lambda: True)
    monkeypatch.setattr(safety, "escape_available", lambda: True)
    monkeypatch.setattr(scaling, "_ensure_dpi_awareness", lambda: None)
    monkeypatch.setattr(
        scaling, "computer_use_quick_check", lambda: scaling.Availability(True, "ok")
    )
    display = scaling.DisplayInfo(1, -250, 0, 250, 100, False)
    monkeypatch.setattr(scaling, "enumerate_displays", lambda: [display])
    mouse = SimpleNamespace(
        position=None,
        click=lambda *args: s.events.append(("click", mouse.position)),
        scroll=lambda _, n: s.events.append(("scroll", n, mouse.position)),
    )
    monkeypatch.setattr(live, "_mouse", lambda sid: (safety.SafeInput(sid, mouse, None), "left"))
    backend = uia.Backend(lambda: _Provider(s))
    monkeypatch.setattr(live.sdk, "_uia_backend", lambda: backend)

    @contextmanager
    def surface(hwnd, outer):
        assert hwnd == 101 and outer == OUTER
        s.surfaces += 1

        def paint():
            s.grabs += 1
            return bytes(s.pixels)

        yield paint

    monkeypatch.setattr(live, "_surface", surface)
    monkeypatch.setattr(live, "_encode", lambda pixels, *_: b"synthetic" + pixels[:10])
    s.desktop = live.Desktop(s.sid, live.foreground())
    try:
        yield s
    finally:
        await s.desktop.close()
        backend.shutdown()


async def test_correction_during_read_does_not_stop_session(fake, monkeypatch):
    d = fake.desktop
    await d.open()
    entered, release = threading.Event(), threading.Event()
    original = d._grab

    def hold():
        entered.set()
        assert release.wait(2)
        return original()

    monkeypatch.setattr(d, "_grab", hold)
    request = asyncio.create_task(d.inspect())
    assert await asyncio.to_thread(entered.wait, 2)
    request.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert not abort.is_stopped(fake.sid)
    assert (await d.inspect()).elements[0]["name"] == "Go"


async def test_exclusive_grant_stop_and_release(fake):
    d = fake.desktop
    with pytest.raises(ValueError):
        await d.observe()
    await d.open()
    assert safety.DESKTOP_LOCK.locked() and activity.active_sessions() == [fake.sid]
    assert access.info(fake.sid) == {
        "apps": ["Editor"],
        "clipboard_read": False,
        "clipboard_write": False,
        "system_keys": False,
    }
    other = live.Desktop(str(uuid4()), fake.win)
    with pytest.raises(ValueError, match="Another session"):
        await other.open()
    assert fake.grabs == 0
    assert abort.stop_active() == 1
    assert not access.is_granted(fake.sid)
    with pytest.raises(ValueError):
        await d.observe()
    await d.close()
    await d.close()
    assert not safety.DESKTOP_LOCK.locked() and not activity.active_sessions()
    await other.open()
    await other.close()


@pytest.mark.parametrize(
    "reason", ["owner", "elevation", "unknown", "locked", "minimized", "covered"]
)
async def test_unsafe_never_granted(fake, reason):
    if reason == "owner":
        fake.win.pid = os.getpid()
    elif reason == "elevation":
        fake.elevated = True
    elif reason == "unknown":
        fake.elevated = None
    elif reason == "locked":
        fake.locked = True
    elif reason == "minimized":
        fake.win.state = "minimized"
    else:
        fake.order.insert(0, 888)
    with pytest.raises(ValueError):
        live.foreground()
    with pytest.raises(ValueError):
        await fake.desktop.open()
    assert fake.grabs == 0 and not access.is_granted(fake.sid)
    assert not safety.DESKTOP_LOCK.locked() and not activity.active_sessions()


async def test_crop_immutable_targets_and_fast_static_check(fake, monkeypatch):
    d = fake.desktop
    fake.order.insert(0, 900)  # our excluded bar
    fake.nodes[0] = replace(fake.nodes[0], actions=(), focusable=True)  # center fallback
    await d.open()
    obs = await d.observe()
    assert obs.bounds == BOUNDS
    assert obs.elements == [
        {
            "element": 1,
            "type": "Button",
            "name": "Go",
            "box": [100, 200, 300, 600],
            "set_value": False,
        },
        {"element": 2, "type": "Edit", "name": "", "box": [400, 400, 950, 700], "set_value": True},
    ]
    assert "private" not in json.dumps(obs.elements) and "sensitive" not in repr(obs)
    assert obs.rect(CLICK) == (-190, 20, 20, 20)
    assert obs.rect({"box": [999, 999, 1000, 1000]}) == (-101, 59, 1, 1)
    for plan in (
        dict(CLICK, element=99),
        dict(CLICK, element=True),
        {"box": [0, 0, 0, 1]},
        {"box": [-1, 0, 1, 1]},
        {"box": []},
    ):
        with pytest.raises(ValueError):
            obs.rect(plan)
    monkeypatch.setattr(live, "_encode", lambda *args: pytest.fail("duplicate encode"))
    assert not await d.changed(obs)
    fake.pixels[3000] ^= 1
    assert await d.changed(obs)
    fake.pixels[3000] ^= 1
    assert fake.walks == 1 and fake.grabs == 3 and fake.surfaces == 1
    newer = await d.observe()
    assert newer.png is obs.png
    with pytest.raises(ValueError):
        await d.execute(CLICK, obs)
    newer.elements[0]["box"] = []
    await d.execute(CLICK, newer)
    assert fake.events == [("click", (-180, 30))]
    with pytest.raises(ValueError):
        await d.execute(CLICK, newer)


def test_visible_pixels_only():
    image = pytest.importorskip("PIL.Image")  # native dependency
    pixels = bytearray(104 * 54 * 4)
    pixels[(104 * 2 + 2) * 4 + 2] = 255
    crop = image.open(io.BytesIO(live._encode(bytes(pixels), OUTER, BOUNDS)))
    assert crop.size == (100, 50) and crop.getpixel((0, 0)) == (255, 0, 0)
    with pytest.raises(ValueError):
        live._encode(bytes(len(pixels)), OUTER, BOUNDS)


@pytest.mark.parametrize(
    "reason",
    [
        "stop",
        "resume",
        "revoke",
        "pid",
        "moved",
        "focus",
        "cover",
        "hit",
        "pixels",
        "control",
        "protected",
        "late_stop",
        "late_change",
    ],
)
async def test_revalidate_at_input(fake, reason):
    d = fake.desktop
    await d.open()
    obs = await d.observe()
    if reason == "stop":
        abort.request_stop(fake.sid)
    elif reason == "resume":
        abort.resume(fake.sid)
    elif reason == "revoke":
        access.revoke(fake.sid)
    elif reason == "pid":
        fake.win.pid += 1
    elif reason == "moved":
        fake.win.bounds = (-180, 10, 100, 50)
    elif reason == "focus":
        fake.front = 102
    elif reason == "cover":
        fake.order.insert(0, 888)
    elif reason == "hit":
        fake.hit = 900
    elif reason == "pixels":
        fake.pixels.reverse()  # a different view, not incidental caret noise
    elif reason == "control":
        fake.nodes[1] = replace(fake.nodes[1], rect=(-150, 30, -105, 45))
    elif reason == "protected":
        fake.nodes[1] = replace(fake.nodes[1], password=True)
    elif reason == "late_stop":
        fake.before_dispatch = lambda: abort.request_stop(fake.sid)
    else:
        fake.before_dispatch = lambda: fake.pixels.reverse()
    with pytest.raises(ValueError) as error:
        await d.execute(
            EDIT if reason in ("control", "protected", "late_stop", "late_change") else CLICK, obs
        )
    assert "sensitive" not in str(error.value)
    assert not fake.events


async def test_scroll_ui_only_edit_and_invalid_plans(fake):
    d = fake.desktop
    await d.open()
    await d.execute({"action": "scroll", "box": [0, 0, 1000, 1000], "delta": -5}, await d.observe())
    await d.execute(EDIT, await d.observe())
    await d.execute(CLICK, await d.observe())
    for plan in (
        dict(EDIT, element=1),
        dict(EDIT, element=0, box=CLICK["box"]),
        dict(CLICK, action="scroll", delta=6),
        dict(CLICK, action="highlight"),
    ):
        with pytest.raises(ValueError):
            await d.execute(plan, await d.observe())
    assert fake.events == [("scroll", -5, (-150, 35)), ("value", "approved"), ("invoke",)]


async def test_local_inspection_then_encode_same_snapshot_once(fake, monkeypatch):
    encodes = []

    def encode(pixels, *_):
        encodes.append(pixels)
        return b"encoded"

    monkeypatch.setattr(live, "_encode", encode)
    d = fake.desktop
    await d.open()
    obs = await d.inspect()
    assert obs.png == b"" and obs.elements[0]["name"] == "Go"
    assert obs.rect(CLICK) == (-190, 20, 20, 20)
    assert not await d.changed(obs)
    assert encodes == []
    assert await d.encode(obs) == await d.encode(obs) == b"encoded"
    assert encodes == [bytes(fake.pixels)] and fake.grabs == 2 and fake.walks == 1
    await d.execute(CLICK, obs)
    assert fake.events == [("invoke",)]
    assert (await d.observe()).png == b"encoded" and len(encodes) == 1
    with pytest.raises(ValueError):
        await d.encode(obs)
    fake.pixels[1000] ^= 1
    current = await d.inspect()
    assert await d.encode(current) == b"encoded" and len(encodes) == 2
    fake.front = 0
    with pytest.raises(ValueError):
        await d.encode(current)


async def test_caret_outside_control_and_hover_do_not_cancel_an_invoke(fake):
    desktop = fake.desktop
    await desktop.open()
    obs = await desktop.inspect()
    fake.pixels[2000] ^= 1  # unrelated change: one pixel, outside the button
    assert not await desktop.changed(obs, CLICK)
    assert await desktop.changed(obs)  # post-action change detection remains exact
    await desktop.execute(CLICK, obs)
    assert fake.events == [("invoke",)]


async def test_tiny_change_under_a_pixel_target_remains_unsafe(fake):
    desktop = fake.desktop
    await desktop.open()
    obs = await desktop.inspect()
    fake.pixels[4 * (104 * 27 + 52)] ^= 1
    with pytest.raises(ValueError, match="changed"):
        await desktop.execute({"action": "click", "box": [450, 450, 550, 550]}, obs)
    assert not fake.events


async def test_named_pointer_fallback_keeps_target_pixels_strict(fake):
    fake.nodes[0] = replace(fake.nodes[0], actions=())
    await fake.desktop.open()
    obs = await fake.desktop.inspect()
    fake.pixels[4 * (104 * 22 + 22)] ^= 1
    assert await fake.desktop.changed(obs, CLICK)
    with pytest.raises(ValueError, match="changed"):
        await fake.desktop.execute(CLICK, obs)
    assert not fake.events


async def test_covered_target_explains_how_to_recover(fake):
    await fake.desktop.open()
    obs = await fake.desktop.observe()
    fake.hit = 900  # host window, e.g. expanded approval panel
    with pytest.raises(ValueError, match="Move the Live bar"):
        await fake.desktop.execute(CLICK, obs)
    assert not fake.events


async def test_pointer_guard_on_both_sides_of_move(fake, monkeypatch):
    await fake.desktop.open()
    click = dict(CLICK, element=0)
    fake.held = True
    with pytest.raises(ValueError, match="Release"):
        await fake.desktop.execute(click, await fake.desktop.observe())
    fake.held = False
    monkeypatch.setattr(safety.SafeInput, "sleep", lambda *_: fake.pixels.reverse())
    with pytest.raises(ValueError, match="changed"):
        await fake.desktop.execute(click, await fake.desktop.observe())
    assert fake.events == []


async def test_expired_pattern_lookup_cannot_dispatch(fake, monkeypatch):
    class TimedOut:
        def call(self, fn, check, on_timeout):
            fake.before_dispatch = on_timeout
            return fn(_Provider(fake))

    d = fake.desktop
    await d.open()
    obs = await d.observe()
    monkeypatch.setattr(live.sdk, "_uia_backend", TimedOut)
    with pytest.raises(ValueError):
        await d.execute(EDIT, obs)
    assert not fake.events
