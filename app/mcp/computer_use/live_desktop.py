"""One locally approved Live window. No tool server, focus changes or desktop fallback."""

from __future__ import annotations

import asyncio
import io
import os
import queue
import re
import struct
import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass, field, replace

from app.mcp import computer_use_sdk as sdk
from app.mcp.computer_use import abort, access, activity, safety, scaling, uia, windows
from app.mcp.computer_use.errors import ActionError

Rect = tuple[int, int, int, int]
_STALE = "The window changed. Ask again with the current window visible."
_UNSAFE = "Choose a visible, non-administrator app window on an unlocked desktop."
_STOP = "Live no longer has control. Choose the window again."


class _Refused(ValueError):
    """Only messages composed here are safe to display (never a COM exception)."""


@contextmanager
def _errors():
    try:
        yield
    except _Refused:
        raise
    except abort.Aborted:
        raise _Refused(_STOP) from None
    except Exception:  # noqa: BLE001 - redact arbitrary native error text at the API boundary
        raise _Refused("Live could not verify this window. Check it before retrying.") from None


def _ordinary(pid: int) -> bool:
    # Unlike UIPI's relative check, refuse elevated apps even on an elevated host.
    if not pid or pid == os.getpid():
        return False
    kernel = windows._api()[3]
    handle = kernel.OpenProcess(windows._PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        return windows._elevated(handle) is False
    finally:
        kernel.CloseHandle(handle)


def _uncovered(hwnd: int, bounds: Rect) -> None:
    # The Alt+Tab list omits tooltips, popups and other untitled windows. Check
    # the complete Z order. Our bar is capture-excluded; never click through it.
    _, _, user, _, _, _, callback = windows._api()
    order = []

    def collect(handle, _):
        order.append(handle)
        return True

    if not user.EnumWindows(callback(collect), 0):
        raise _Refused(_UNSAFE)
    x, y, w, h = bounds
    for other in order:
        if other == hwnd:
            return
        if (
            not user.IsWindowVisible(other)
            or user.IsIconic(other)
            or windows._cloaked(other)
            or windows._pid(other) == os.getpid()
        ):
            continue
        rect = windows._frame_rect(other)
        if not rect or (
            max(x, rect[0]) < min(x + w, rect[2]) and max(y, rect[1]) < min(y + h, rect[3])
        ):
            raise _Refused("Another window covers this one. Uncover it and try again.")
    raise _Refused(_UNSAFE)


def _front(displays: list[scaling.DisplayInfo]) -> windows.WindowInfo:
    windows._require_windows()
    hwnd = windows.foreground_window()
    user = windows._api()[2]
    if (
        not hwnd
        or windows.input_desktop_locked() is not False
        or not windows._listable(hwnd)
        or windows._text(user.GetClassNameW, hwnd, 256) in windows._SKIP_CLASSES
    ):
        raise _Refused(_UNSAFE)
    win = windows._describe(hwnd, displays, hwnd)
    if (
        not win.bounds
        or win.state == "minimized"
        or win.display is None
        or not win.process
        or not all(_ordinary(pid) for pid in {win.pid, windows._pid(hwnd)})
        or not windows.is_granted(win, [win.app])
    ):
        raise _Refused(_UNSAFE)
    display = next(d for d in displays if d.index == win.display)
    if scaling.window_crop(display, win.bounds) != win.bounds:
        raise _Refused("Move the entire window onto one display and try again.")
    _uncovered(hwnd, win.bounds)
    if windows.foreground_window() != hwnd:
        raise _Refused(_STALE)
    return win


def foreground() -> windows.WindowInfo:
    """Resolve the physical shortcut's foreground HWND without reading its pixels."""
    with _errors():
        if not scaling.computer_use_quick_check().available:
            raise _Refused("Computer use is unavailable on this device.")
        return _front(scaling.enumerate_displays())


@dataclass(frozen=True)
class Observation:
    """Model-facing crop and controls, with private immutable physical action targets."""

    png: bytes = field(repr=False)
    elements: list[dict]
    bounds: Rect
    _controls: tuple[uia.Element, ...] = field(repr=False, default=())
    _pixels: bytes = field(repr=False, default=b"")

    def _control(self, plan: dict) -> uia.Element | None:
        number = plan.get("element", 0)
        if type(number) is not int or not 0 <= number <= len(self._controls):
            raise _Refused("That control is not in this view.")
        return self._controls[number - 1] if number else None

    def rect(self, plan: dict) -> Rect:
        """Physical screen (x, y, width, height); never fall back from a bad ID."""
        control = self._control(plan)
        if control:
            lft, top, right, bottom = control.rect
            return lft, top, right - lft, bottom - top
        box = plan.get("box")
        if (
            not isinstance(box, list)
            or len(box) != 4
            or not all(type(v) is int and 0 <= v <= 1000 for v in box)
            or box[0] >= box[2]
            or box[1] >= box[3]
        ):
            raise _Refused("Choose a visible control or area in this window.")
        x, y, w, h = self.bounds
        left, top = box[0] * w // 1000, box[1] * h // 1000
        right, bottom = (box[2] * w + 999) // 1000, (box[3] * h + 999) // 1000
        return x + left, y + top, right - left, bottom - top


def _controls(hwnd: int, bounds: Rect, check) -> tuple[list[dict], tuple[uia.Element, ...]]:
    def tree(provider):
        return provider.tree(
            hwnd,
            max_elements=64,
            max_children=uia.MAX_CHILDREN,
            max_depth=uia.MAX_DEPTH,
            interactive_only=True,
            deadline=time.monotonic() + 0.25,
        )

    try:
        nodes, _ = sdk._uia_backend().call(tree, check, budget=0.5)
    except ActionError:
        return [], ()  # optional; never substitute keystrokes for set_value
    x, y, w, h = bounds
    items, controls = [], []
    for el in nodes:
        if not el.runtime_id or not el.enabled or el.password or el.offscreen or not el.rect:
            continue
        lft, top, right, bottom = el.rect
        if not (x <= lft < right <= x + w and y <= top < bottom <= y + h):
            continue
        editable = "set_value" in el.actions
        # Some providers mirror field contents into Name, even for read-only edits.
        sensitive = editable or el.value is not None or el.control_type in ("Edit", "Document")
        controls.append(replace(el, value=None))
        items.append(
            {
                "element": len(controls),
                "type": el.control_type,
                "name": "" if sensitive else uia.clip(el.name, 64),
                "set_value": editable,
                "box": [
                    (lft - x) * 1000 // w,
                    (top - y) * 1000 // h,
                    ((right - x) * 1000 + w - 1) // w,
                    ((bottom - y) * 1000 + h - 1) // h,
                ],
            }
        )
    return items, tuple(controls)


@contextmanager
def _surface(hwnd: int, outer: Rect):
    """Reuse a cleared, top-down DIB. Print only this HWND into it, never BitBlt
    the desktop: even two Z-order checks cannot rule out transient overdraw."""
    c, wt, user = windows._api()[:3]
    gdi = c.WinDLL("gdi32")
    handle, ptr = wt.HANDLE, c.c_void_p
    for fn, args, result in (
        (gdi.CreateCompatibleDC, [handle], handle),
        (gdi.CreateDIBSection, [handle, ptr, wt.UINT, c.POINTER(ptr), handle, wt.DWORD], handle),
        (gdi.SelectObject, [handle, handle], handle),
        (gdi.DeleteObject, [handle], wt.BOOL),
        (gdi.DeleteDC, [handle], wt.BOOL),
        (user.PrintWindow, [wt.HWND, handle, wt.UINT], wt.BOOL),
        (user.GetWindowDisplayAffinity, [wt.HWND, c.POINTER(wt.DWORD)], wt.BOOL),
    ):
        fn.argtypes, fn.restype = args, result
    lft, top, right, bottom = outer
    w, h = right - lft, bottom - top
    if min(w, h) <= 0 or w * h > 40_000_000:
        raise _Refused(_UNSAFE)
    header = struct.pack("<IiiHH6I", 40, w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
    pixels = ptr()
    dc = gdi.CreateCompatibleDC(None)
    bitmap = None
    try:
        if not dc:
            raise _Refused(_UNSAFE)
        bitmap = gdi.CreateDIBSection(dc, header, 0, c.byref(pixels), None, 0)
        if not bitmap or not pixels.value or not gdi.SelectObject(dc, bitmap):
            raise _Refused(_UNSAFE)

        def paint() -> bytes:
            flags = wt.DWORD()
            if user.GetWindowDisplayAffinity(hwnd, c.byref(flags)) and flags.value:
                raise _Refused("This window does not allow capture.")
            c.memset(pixels, 0, w * h * 4)
            if not user.PrintWindow(hwnd, dc, 2) or not gdi.GdiFlush():  # PW_RENDERFULLCONTENT
                raise _Refused("This window could not be captured.")
            data = c.string_at(pixels, w * h * 4)
            if not re.search(rb"[^\x00]", data):  # PrintWindow succeeded but painted nothing
                raise _Refused("This window returned an empty image. Try another window.")
            return data

        yield paint
    finally:
        if dc:
            gdi.DeleteDC(dc)
        if bitmap:
            gdi.DeleteObject(bitmap)


class _Capture:
    """PrintWindow can hang in another app. Keep its DC on one disposable daemon."""

    def __init__(self, hwnd: int, bounds: Rect, outer: Rect, check):
        self.outer = outer
        self._check = check
        lft, top, right, bottom = self.outer
        x, y, w, h = bounds
        if not (lft <= x < x + w <= right and top <= y < y + h <= bottom):
            raise _Refused(_STALE)
        self._jobs = queue.SimpleQueue()
        threading.Thread(target=self._run, args=(hwnd,), daemon=True, name="live-crop").start()

    def _run(self, hwnd: int) -> None:
        scaling._ensure_dpi_awareness()
        job = self._jobs.get()
        if job is None:
            return
        try:
            with _surface(hwnd, self.outer) as paint:
                while job is not None:
                    try:
                        if windows._window_rect(hwnd) != self.outer:
                            raise _Refused(_STALE)
                        self._check()
                        job.set_result(paint())
                    except (_Refused, abort.Aborted) as exc:
                        job.set_exception(exc)
                    job = self._jobs.get()
        except Exception as exc:  # noqa: BLE001 - forward worker failures through the future
            if job is not None:
                job.set_exception(exc)

    def grab(self) -> bytes:
        job = Future()
        self._jobs.put(job)
        return job.result(timeout=1.5)

    def close(self) -> None:
        self._jobs.put(None)


def _encode(pixels: bytes, outer: Rect, bounds: Rect) -> bytes:
    from PIL import Image

    x, y, w, h = bounds
    stride = 4 * (outer[2] - outer[0])
    offset = (y - outer[1]) * stride + (x - outer[0]) * 4
    image = Image.frombytes("RGB", (w, h), memoryview(pixels)[offset:], "raw", "BGRX", stride, 1)
    if not image.getbbox():
        raise _Refused("This window returned an empty image. Try another window.")
    scale = scaling._model_fit(w, h)
    if scale < 1:
        image = image.resize(
            (max(1, round(w * scale)), max(1, round(h * scale))), Image.Resampling.BILINEAR
        )
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", compress_level=1)
    return buffer.getvalue()


def _mouse(session_id: str):
    from pynput.mouse import Button, Controller

    return safety.SafeInput(session_id, Controller(), None), Button.left


class Desktop:
    """Exclusive session for a single locally confirmed HWND; never reacquires on Stop."""

    def __init__(self, session_id: str, target: windows.WindowInfo):
        if not session_id:
            raise _Refused(_STOP)
        self._sid = session_id
        self._target = replace(target)
        self._token = abort.generation(session_id)
        self._lock = asyncio.Lock()
        self._owned = self._closed = False
        self._capture: _Capture | None = None
        self._displays: list[scaling.DisplayInfo] = []
        self._last: Observation | None = None
        self._png = b""
        self._used = False

    def _check(self) -> None:
        with abort.input_guard(self._sid, self._token):
            if (
                self._closed
                or not self._owned
                or not safety.escape_available()
                or not windows.is_granted(self._target, access.info(self._sid)["apps"])
            ):
                raise _Refused(_STOP)

    def _validate(self, displays) -> None:
        self._check()
        win = _front(displays)
        pinned = self._target
        if (win.id, win.pid, win.process, win.bounds, win.display) != (
            pinned.id,
            pinned.pid,
            pinned.process,
            pinned.bounds,
            pinned.display,
        ):
            raise _Refused("Bring the chosen window back to its original position and focus.")
        self._check()

    def _setup(self):
        if not scaling.computer_use_quick_check().available or not safety.ensure_started():
            raise _Refused("Computer use and the Escape stop key must be available.")
        displays = scaling.enumerate_displays()
        self._validate(displays)
        # Start COM while the user is composing. No tree or pixels before a request.
        try:
            sdk._uia_backend()._current()
        except ActionError:
            pass  # Vision still works without UI Automation.
        return displays, windows._window_rect(self._target.id)

    async def open(self) -> None:
        """Reserve the desktop and grant just the pinned app, after local acceptance."""
        async with self._lock:
            with _errors():
                if self._closed or self._owned:
                    raise _Refused(_STOP)
                if not safety.DESKTOP_LOCK.acquire(blocking=False):
                    raise _Refused("Another session is using the desktop.")
                try:
                    with abort.input_guard(self._sid, self._token):
                        if activity.active_sessions() or access.is_granted(self._sid):
                            raise _Refused("Another session is using the desktop.")
                        self._owned = True
                        access.grant(self._sid, [self._target.app])
                        activity.record(
                            self._target.display,
                            session_id=self._sid,
                            action="live",
                            window=windows.frame(self._target),
                        )
                    self._displays, outer = await asyncio.to_thread(self._setup)
                    self._check()
                    self._capture = _Capture(
                        self._target.id,
                        self._target.bounds,
                        outer,
                        lambda: self._validate(self._displays),
                    )
                except BaseException:
                    self._release()
                    raise

    def _release(self):
        self._closed = True
        self._last = None
        self._png = b""
        if self._capture:
            self._capture.close()
        if self._owned:
            self._owned = False
            access.revoke(self._sid)
            activity.finish(self._sid)
        safety.DESKTOP_LOCK.release()

    async def close(self) -> None:
        """Invalidate pending work and release exactly this session's resources."""
        self._closed = True
        async with self._lock:
            if self._owned:
                self._release()

    async def _run(self, fn, *args):
        async with self._lock:
            with _errors():
                self._check()
                operation = asyncio.create_task(asyncio.to_thread(fn, *args))
                try:
                    result = await asyncio.shield(operation)
                except asyncio.CancelledError:
                    # Corrections often arrive mid-capture. Keep this session and
                    # serialize the replacement behind a bounded, read-only call.
                    # Only an input in flight needs its authority revoked.
                    if fn == self._execute:
                        abort.request_stop(self._sid, reason="cancelled")
                    await asyncio.gather(operation, return_exceptions=True)
                    raise
                self._check()
                return result

    def _grab(self) -> bytes:
        # The capture worker validates immediately before paint. Check again
        # on this thread before accepting any pixels from it.
        pixels = self._capture.grab()
        self._validate(self._displays)
        return pixels

    def _encoded(self, pixels: bytes) -> bytes:
        if not self._png:
            self._png = _encode(pixels, self._capture.outer, self._target.bounds)
            self._validate(self._displays)
        return self._png

    def _observe(self, include_png: bool) -> Observation:
        previous = self._last
        self._last = None
        target = self._target
        self._validate(self._displays)
        items, controls = _controls(target.id, target.bounds, self._check)
        pixels = self._grab()
        if previous is None or previous._pixels != pixels:
            self._png = b""
        png = self._encoded(pixels) if include_png else b""
        self._last = Observation(png, items, target.bounds, controls, pixels)
        self._used = False
        return self._last

    async def observe(self) -> Observation:
        """Take a new action snapshot with its model-sized window PNG."""
        return await self._run(self._observe, True)

    def focused(self) -> bool:
        """Cheap hint for companion handoff, never authority to observe or act."""
        return windows.foreground_window() == self._target.id

    async def inspect(self) -> Observation:
        """Take a new snapshot for local resolution; defer PNG encoding until needed."""
        return await self._run(self._observe, False)

    def _encode_current(self, observation: Observation) -> bytes:
        if observation is not self._last or observation is None:
            raise _Refused(_STALE)
        self._validate(self._displays)
        return self._encoded(observation._pixels)

    async def encode(self, observation: Observation) -> bytes:
        """Encode the current snapshot once, without another capture or new IDs."""
        return await self._run(self._encode_current, observation)

    def _changed(self, observation: Observation, plan: dict | None = None) -> bool:
        if observation is not self._last or observation is None:
            raise _Refused(_STALE)
        before, now = observation._pixels, self._grab()
        if before == now:
            return False
        if plan is None:
            return True  # post-action verification: never ignore a small result

        # PrintWindow paints transient carets and hover states. Count changed
        # pixels, not the bounding rectangle spanning two unrelated changes.
        from PIL import Image, ImageChops

        left, top, right, bottom = self._capture.outer
        size = right - left, bottom - top
        diff = ImageChops.difference(
            Image.frombuffer("RGBA", size, before, "raw", "RGBA", 0, 1),
            Image.frombuffer("RGBA", size, now, "raw", "RGBA", 0, 1),
        )
        element = observation._control(plan)
        pointer = plan["action"] == "scroll" or (
            plan["action"] == "click" and (not element or uia.choose_route(element) == "mouse")
        )
        if pointer:
            # Coordinates have no stable identity. Require every target pixel
            # (and at least the area around the pointer) to remain unchanged.
            x, y, w, h = observation.rect(plan)
            x, y = x - left, y - top
            cx, cy = x + w // 2, y + h // 2
            area = (min(x, cx - 12), min(y, cy - 12), max(x + w, cx + 12), max(y + h, cy + 12))
            if diff.crop(area).getbbox(alpha_only=False):
                return True
        # Named targets are also re-resolved via UIA at dispatch (same runtime
        # ID, label, type, actions and bounds). Allow a modest hover highlight.
        budget = 0.03 if element and not pointer else 0.005
        r, g, b, a = diff.split()
        changed = ImageChops.lighter(ImageChops.lighter(r, g), ImageChops.lighter(b, a))
        return sum(changed.histogram()[1:]) > observation.bounds[2] * observation.bounds[3] * budget

    async def changed(self, observation: Observation, plan: dict | None = None) -> bool:
        """Test plan freshness, or exact change after dispatch. No new IDs or PNG."""
        return await self._run(self._changed, observation, plan)

    async def execute(self, plan: dict, observation: Observation) -> None:
        """Consume one locally approved input against this exact observation."""
        # Freeze the approval coordinates before any await, not just the dict.
        frozen = dict(plan)
        if isinstance(frozen.get("box"), list):
            frozen["box"] = list(frozen["box"])
        await self._run(self._execute, frozen, observation)

    def _execute(self, plan: dict, obs: Observation) -> None:
        if self._used or obs is not self._last or obs is None:
            raise _Refused(_STALE)
        self._used = True
        action, delta, value = plan.get("action"), plan.get("delta"), plan.get("value")
        control = obs._control(plan)
        if action == "set_value":
            if (
                not control
                or "set_value" not in control.actions
                or not isinstance(value, str)
                or "\x00" in value
            ):
                raise _Refused("Choose an editable, non-password control.")
        elif action == "scroll":
            if type(delta) is not int or not 1 <= abs(delta) <= 5:
                raise _Refused("Choose a scroll amount between one and five steps.")
        elif action != "click":
            raise _Refused("Live cannot perform that action.")
        x, y, w, h = obs.rect(plan)
        point = x + w // 2, y + h // 2
        hwnd = self._target.id

        def check_hit():
            if windows.window_at(point) != hwnd:
                raise _Refused("The control is covered. Move the Live bar or other window off it and ask again.")

        def verify():
            if self._displays != scaling.enumerate_displays() or self._changed(obs, plan):
                raise _Refused(_STALE)
            check_hit()
            # A held button turns a move into a drag; modifiers change the action.
            user = windows._api()[2]
            if any(user.GetAsyncKeyState(k) & 0x8000 for k in (1, 2, 4, 5, 6, 16, 17, 18, 91, 92)):
                raise _Refused("Release mouse buttons and modifier keys before trying again.")
            self._check()

        if control:
            self._validate(self._displays)
            # COM translates arbitrary exceptions, so report an already-covered
            # control here as well as enforcing the hit test at actual dispatch.
            check_hit()

            def route(current):
                if (
                    current.password
                    or not current.enabled
                    or current.offscreen
                    or current.rect != control.rect
                    or current.runtime_id != control.runtime_id
                    or current.automation_id != control.automation_id
                    or current.actions != control.actions
                ):
                    raise _Refused(_STALE)
                if action == "click":
                    return uia.choose_route(current)
                return "set_value" if action == "set_value" else "mouse"

            result = uia.act(
                sdk._uia_backend(),
                hwnd,
                control,
                route_for=route,
                value=value,
                check=self._check,
                on_dispatch=verify,
            )
            if result.route != "mouse":
                return
            if action == "set_value":
                raise _Refused(_STALE)

        inputs, button = _mouse(self._sid)
        inputs.token = self._token
        verify()
        inputs.move(point)
        inputs.sleep(sdk._MOVE_SETTLE)
        verify()
        if inputs.mouse.position != point:
            raise _Refused("The pointer moved or is over another window. Try again.")
        if action == "click":
            inputs.click(button)
        else:
            inputs.call(inputs.mouse.scroll, 0, delta)
