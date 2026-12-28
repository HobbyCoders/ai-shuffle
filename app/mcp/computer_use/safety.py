"""Interruptible input and a host-wide physical Escape listener."""

from __future__ import annotations

import logging
import sys
import threading
import time
from collections import deque
from contextlib import contextmanager
from itertools import accumulate

from app.mcp.computer_use import abort

logger = logging.getLogger(__name__)
DESKTOP_LOCK = threading.Lock()
_listener = None
_listener_lock = threading.Lock()

# LLKHF_INJECTED: Windows sets it on every SendInput key, including pynput's.
# (LLKHF_LOWER_IL_INJECTED, 0x02, is only ever set together with it.)
_LLKHF_INJECTED = 0x10
# On macOS with pynput before 1.8 the listener cannot say whether a key was
# injected, so an Escape that arrives this soon after the agent pressed Escape
# is the agent's own. Windows (LLKHF_INJECTED) and macOS with pynput 1.8+
# (source process id) say reliably, so there a real Esc right after the
# agent's own is never ignored. Linux does not use this window: XTest input
# looks like hardware there, so linux.py excuses exactly one Escape press per
# Escape the agent sends instead (see _on_press).
_AGENT_ESCAPE_WINDOW_S = 0.5
_agent_escape_at = 0.0


def note_agent_escape() -> None:
    """Record that the agent itself just sent Escape (see on_press below)."""
    global _agent_escape_at
    _agent_escape_at = time.monotonic()


def _recent_agent_escape() -> bool:
    return time.monotonic() - _agent_escape_at <= _AGENT_ESCAPE_WINDOW_S


def _injected_flag_reliable() -> bool:
    """Whether the non-Windows listener's ``injected`` flag can be trusted."""
    if sys.platform != "darwin":
        return False
    try:
        from pynput._info import __version__
        return tuple(__version__[:2]) >= (1, 8)
    except (ImportError, AttributeError, TypeError):
        return False


def _x11() -> bool:
    return sys.platform.startswith("linux")


# At most one direct call per host. Hooks only signal the call loop: waiting
# on an input lock here could deadlock with SendInput on the executor thread.
_watch = None


class Takeover:
    def __init__(self, call, loop):
        self.call = call
        self.loop = loop
        self.pending = None
        self.mouse = None
        self.placed = None

    def start(self):
        global _watch
        if sys.platform != "win32":
            return
        from pynput.mouse import Listener

        self.mouse = Listener(win32_event_filter=self.pointer)
        self.mouse.start()
        _watch = self

    def close(self):
        global _watch
        if _watch is self:
            _watch = None
        if self.mouse:
            self.mouse.stop()

    def pointer(self, msg, data):
        # Ignore injected buttons/wheels and a SetCursorPos echo, not a
        # nearby physical move. No input contents leave the hook.
        if not data.flags & 1 and _watch is self:
            if msg == 0x200 and self.placed:
                point, when = self.placed
                if time.monotonic() - when < .1 and point == (data.pt.x, data.pt.y):
                    return True
            self.signal()
        return True

    def signal(self):
        rev = self.call.revision
        if (self.pending == rev or self.call.hold_revision == rev or
                not (self.call.running or self.call.pending)):
            return
        self.pending = rev
        try:
            self.loop.call_soon_threadsafe(self._deliver, rev)
        except RuntimeError:  # loop closed during call teardown
            self.pending = None

    def _deliver(self, rev):
        if self is _watch:
            self.call.takeover(rev)
        if self.pending == rev:
            self.pending = None

    def placed_at(self, point):
        """The agent is about to put the pointer here."""
        self.placed = (tuple(point), time.monotonic())

    def hand_back(self):
        """The owner's next instruction arrived."""

    def settle(self, sleep):
        """Wait, before an action, until the owner's hands are off."""


# A mouse with nobody pushing it still reports: sensor noise, a resting hand and
# moves of zero pixels arrive many times a second. Only a push takes control.
_PUSH_PX = 12
_PUSH_WINDOW_S = .5
# After an approval the owner's hand is still on the mouse or keyboard they
# answered with. The task starts once it has been off them this long.
_HANDOFF_QUIET_S = .6
_HANDOFF_WAIT_S = 15.0


def _cursor():
    import ctypes
    from ctypes import wintypes
    point = wintypes.POINT()
    return (point.x, point.y) if ctypes.windll.user32.GetCursorPos(ctypes.byref(point)) else None


class TypedTakeover(Takeover):
    """For a task in a typed chat, whose owner answers with the same mouse and keyboard.

    Until the first action after an answer, nothing they do is a takeover: they
    may let go of the mouse or switch to the app. The action waits for them, and
    Stop and Esc work. After that, only a message sent later than their takeover
    hands control back (`talk_control.Lease.take`).
    """

    def __init__(self, call, loop):
        super().__init__(call, loop)
        self.left = None  # where the pointer was before the agent moved it, and when
        self.steps = deque()  # (when, dx, dy) of the last half second
        self.handoff = True
        self.since = 0.0  # when the last handoff ended; earlier travel no longer counts
        self.touched = time.monotonic()
        self._dpi = False

    def pointer(self, msg, data):
        if not data.flags & 1 and _watch is self:
            if msg in (0x202, 0x205, 0x208, 0x20C):
                return True  # Button up: its press already counted.
            handoff = self.handoff  # An event that began in the handoff belongs to it.
            if msg != 0x200 or self._pushed((data.pt.x, data.pt.y)):
                self.signal(handoff)
        return True

    def _pushed(self, point):
        """Whether a person is moving the mouse, from how far each event carries it.

        The hook sees where the pointer will go while it is still where it was.
        So a pointer placed by the agent or by the app itself adds nothing here.
        """
        if not self._dpi:
            from app.mcp.computer_use.scaling import _ensure_dpi_awareness
            _ensure_dpi_awareness()  # this hook's thread, to compare physical pixels
            self._dpi = True
        now = time.monotonic()
        spots = [_cursor()]
        if self.left and now - self.left[1] < .1:
            spots.append(self.left[0])  # The event may predate the agent's move.
        steps = [(point[0] - spot[0], point[1] - spot[1]) for spot in spots if spot]
        if not steps:
            return True  # Unreadable pointer: never assume that nobody is there.
        x, y = min(steps, key=lambda step: max(abs(step[0]), abs(step[1])))
        if x or y:
            self.steps.append((now, x, y))
        while self.steps and (now - self.steps[0][0] > _PUSH_WINDOW_S or self.steps[0][0] < self.since):
            self.steps.popleft()
        # The widest reach, not the sum: a push right after one to the other side counts.
        paths = [list(accumulate((step[i] for step in self.steps), initial=0)) for i in (1, 2)]
        pushed = max(max(path) - min(path) for path in paths) >= _PUSH_PX
        if pushed:
            self.steps.clear()  # Spent: noise right after a push is not another one.
        return pushed

    def signal(self, handoff=False):
        call, rev, at = self.call, self.call.revision, time.time()
        if handoff or self.handoff:
            self.touched = time.monotonic()
        elif not call.taken and self.pending != rev:
            self.pending = rev
            try:
                self.loop.call_soon_threadsafe(self._deliver, rev, at)
            except RuntimeError:  # loop closed during call teardown
                self.pending = None

    def _deliver(self, rev, at):
        if self is _watch:
            self.call.take(at)
        if self.pending == rev:
            self.pending = None

    def placed_at(self, point):
        self.left = (_cursor(), time.monotonic())

    def hand_back(self):
        self.touched = time.monotonic()
        self.handoff = True

    def settle(self, sleep):
        deadline = time.monotonic() + _HANDOFF_WAIT_S
        while self.handoff:
            now = time.monotonic()
            if physical_held():  # A drag or a held key makes no events while it rests.
                self.touched = now
            if now - self.touched >= _HANDOFF_QUIET_S:
                self.since = now
                self.handoff = False
            elif now >= deadline:
                from app.mcp.computer_use.errors import ActionError
                raise ActionError("USER_BUSY", "The user is still using the mouse or keyboard, so control has "
                                  "not started. Nothing was sent. The approval still holds: repeat this call.")
            else:
                sleep(.05)


def settle(session_id, sleep):
    """Before a direct action, wait until the owner's hands are off."""
    watch = _watch
    if watch and watch.call.session_id == session_id:
        watch.settle(sleep)


# Only timing, never keys, characters or pointer history. Start with a full
# quiet interval: the user may already be typing as we install the hooks.
_physical = _mouse_moved = 0.0
_mouse_listener = None
_watchers: set[object] = set()
_seen_tick = None
_placement = None


def _mouse_filter(msg, data):
    global _physical, _seen_tick, _mouse_moved
    _seen_tick = data.time
    if not data.flags & 1:  # LLMHF_INJECTED
        placed = _placement
        if msg == 0x200 and placed and time.monotonic() - placed[1] < .1:
            if placed[0] == (data.pt.x, data.pt.y):
                return True  # SetCursorPos echo (as for call takeover)
        _physical = time.monotonic()
        if msg == 0x200:
            _mouse_moved = _physical
    return True


def hooks_ready():
    return bool(escape_available() and _mouse_listener and _mouse_listener.is_alive())


def presentation_busy():
    # QUNS_BUSY, QUNS_RUNNING_D3D_FULL_SCREEN, QUNS_PRESENTATION_MODE.
    import ctypes
    state = ctypes.c_int()
    return (ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state)) == 0
            and state.value in (2, 3, 4))


def _last_tick():
    import ctypes
    info = (ctypes.c_uint32 * 2)(8, 0)
    return info[1] if ctypes.windll.user32.GetLastInputInfo(info) else None


def hooks_current(quiet):
    # Compare GetLastInputInfo with all events, including our injected
    # timestamps, not the physical idle timer. If an elevated window hid
    # input from our hooks, wait a full quiet interval from that event.
    tick = _last_tick()
    seen = _seen_tick
    if tick is None or seen is None:
        return False
    if not 0 < (tick - seen) % (1 << 32) < (1 << 31):
        return True
    return (_uptime_ms() - tick) % (1 << 32) >= quiet * 1000


def _uptime_ms():
    import ctypes
    return ctypes.windll.kernel32.GetTickCount()


def physical_held():
    """High bit only. Includes mouse buttons and keys already down at hook install."""
    from app.mcp.computer_use import windows
    state = windows._api()[2].GetAsyncKeyState
    return any(state(vk) & 0x8000 for vk in range(1, 255))


def stop_idle_watch(session_id):
    global _mouse_listener
    with _listener_lock:
        _watchers.discard(session_id or "_global")
        if not _watchers and _mouse_listener:
            listener, _mouse_listener = _mouse_listener, None
            listener.stop()


def start_idle_watch(session_id):
    global _mouse_listener, _physical, _seen_tick
    if sys.platform != "win32" or not escape_available():
        return False
    with _listener_lock:
        if hooks_ready():
            _watchers.add(session_id or "_global")
            return True
        try:
            _seen_tick = _last_tick()
            from pynput.mouse import Listener
            listener = Listener(win32_event_filter=_mouse_filter)
            listener.start()
            ready = threading.Event()

            def wait():
                listener.wait()
                ready.set()

            threading.Thread(target=wait, name="cu-mouse-ready", daemon=True).start()
            if not ready.wait(2) or not listener.is_alive():
                listener.stop()
                return False
            _physical = time.monotonic()
            _mouse_listener = listener
            _watchers.add(session_id or "_global")
            return hooks_ready()
        except Exception:
            logger.warning("Mouse hook unavailable; using foreground input", exc_info=True)
            return False


def _win32_event_filter(msg, data):
    global _physical, _seen_tick
    _seen_tick = data.time
    if not data.flags & _LLKHF_INJECTED:
        _physical = time.monotonic()
    # Physical Escape only: the agent's key('Escape') must still close
    # menus/dialogs. The injected flag is authoritative on Windows.
    if msg in (0x100, 0x104) and data.vkCode == 0x1B and not (data.flags & _LLKHF_INJECTED):
        abort.stop_active("escape", detail=(
            f"physical Esc key-down (msg=0x{msg:x}, flags=0x{int(data.flags):x}, "
            f"scan={getattr(data, 'scanCode', '?')})"))
    elif msg in (0x100, 0x104) and not (data.flags & _LLKHF_INJECTED):
        watch = _watch
        if watch:
            watch.signal()
    return True  # Observe; never swallow the user's keys.


def _on_press(key, injected=False):
    """Non-Windows listener. ``injected`` is only passed by pynput >= 1.8."""
    from pynput.keyboard import Key
    if key != Key.esc or injected:
        return
    if _x11():
        # X11 cannot mark XTEST input as injected; skip only the agent's own
        # announced Escape press (see linux.py). A person's is never announced.
        from app.mcp.computer_use import linux
        if linux.consume_agent_escape():
            logger.info("computer-use: ignoring the agent's own Escape press")
            return
    elif not _injected_flag_reliable() and _recent_agent_escape():
        logger.info("computer-use: ignoring Escape right after the agent's own Escape")
        return
    abort.stop_active("escape", detail="physical Esc key-down (non-Windows listener)")


def ensure_started() -> bool:
    global _listener
    with _listener_lock:
        if _listener is not None and _listener.is_alive():
            return True
        try:
            from pynput.keyboard import Listener

            if sys.platform == "win32":
                _listener = Listener(win32_event_filter=_win32_event_filter)
            else:
                _listener = Listener(on_press=_on_press)
            _listener.start()
            listener = _listener
            ready = threading.Event()
            def wait_ready():
                listener.wait()
                ready.set()
            threading.Thread(target=wait_ready, name="cu-escape-ready", daemon=True).start()
            if not ready.wait(2) or not listener.is_alive():
                listener.stop()
                raise RuntimeError("Escape listener did not become ready")
            return _listener.is_alive()
        except Exception:
            logger.exception("Computer-use Escape listener could not start")
            _listener = None
            return False


def escape_available() -> bool:
    return _listener is not None and _listener.is_alive()


def escape_armed(snap: dict) -> bool:
    """Whether physical Esc can stop this activity now, not just listener health."""
    from app.mcp.computer_use import activity

    if not snap["active"] or not activity.uses_real_input(snap):
        return False
    return hooks_ready() if snap.get("mode") == "borrowing" else escape_available()


class SafeInput:
    """Track only agent-held inputs; release them even between tool calls."""

    def __init__(self, session_id, mouse, keyboard, escape_key=None):
        self.session_id = session_id
        self.mouse = mouse
        self.keyboard = keyboard
        self.escape_key = escape_key
        # Count of input events sent; tells "nothing happened" from "partial".
        self.sent = self.typed = 0
        self.borrow_stamp = None
        self.before_send = None
        # Whether the client this call answers has left (set for each call).
        self.client_gone = lambda: False
        self.token = abort.generation(session_id)
        self.held: list[tuple[object, object]] = []
        self._hold_timer = None
        abort.register_controller(self)

    @contextmanager
    def _guard(self):
        with abort.input_guard(self.session_id, self.token):
            if self.client_gone():
                # The call is over ("Send now", Stop). Its loop cancels it too, but
                # looks only now and then: end it the same way before more input.
                abort.cancel_inflight(self.session_id, detail="the call's client left")
                raise abort.Aborted()
            if self.borrow_stamp is not None and (self.borrow_stamp != _physical or not hooks_ready()):
                from app.mcp.computer_use.errors import ActionError
                raise ActionError("USER_INTERRUPTED", "Real input resumed or its monitor stopped; "
                                  "control returned to the user.", outcome="partial")
            # Close the short gap between the OS notification and the call
            # loop invalidating the batch. Releases never take this guard.
            watch = _watch
            if (watch and watch.pending is not None and watch.pending == watch.call.revision
                    and self.session_id == watch.call.session_id):
                raise abort.Aborted()
            yield

    def check(self):
        with self._guard():
            pass

    def call(self, fn, *args):
        if self.before_send:
            self.before_send()
        with self._guard():
            self.sent += 1
            return fn(*args)

    def begin_launch(self):
        """Count dispatch under the stop guard, never block it on the shell."""
        with self._guard():
            self.sent += 1

    def click(self, button, count=1):
        """Native click-count path, with emergency release if the controller fails."""
        if self.before_send:
            self.before_send()
        with self._guard():
            pair = (self.mouse, button)
            if pair not in self.held:
                self.held.append(pair)
            self.sent += 1
            try:
                self.mouse.click(button, count)
            except BaseException:
                self.release(self.mouse, button)
                raise
            else:
                # The native click already released it; do not send another mouse-up.
                self.held.remove(pair)

    def move(self, point):
        """Place the pointer. Not counted as a side effect: nothing is clicked."""
        if self.before_send:
            self.before_send()
        with self._guard():
            watch = _watch
            if watch and watch.call.session_id == self.session_id:
                watch.placed_at(point)
            global _placement
            if self.borrow_stamp is not None:
                _placement = (tuple(point), time.monotonic())
            self.mouse.position = point

    def return_pointer(self, point):
        # Like releasing held keys, cleanup is allowed after a keyboard
        # interruption. A moved mouse or stopped hook cancels the return.
        global _placement
        if self.mouse.position != point and hooks_ready() and _mouse_moved == self.mouse_stamp:
            _placement = (tuple(point), time.monotonic())
            self.mouse.position = point

    def press(self, device, key):
        if self.before_send:
            self.before_send()
        with self._guard():
            self._press(device, key)

    def _press(self, device, key):
        # Caller holds the input lock. Emergency Escape is allowed after Stop.
        if (device, key) not in self.held:
            self.held.append((device, key))
        announced = None
        if self.escape_key is not None and key == self.escape_key:
            if _x11():
                # One excuse per press, withdrawn if the press fails.
                from app.mcp.computer_use import linux
                announced = linux.expect_agent_escape()
            else:
                note_agent_escape()
        self.sent += 1
        try:
            device.press(key)
        except BaseException:
            if announced is not None:
                linux.withdraw_agent_escape(announced)
            raise

    def release(self, device, key):
        # Releases are allowed after abort and serialize with emergency cleanup.
        with abort._LOCK:
            if (device, key) in self.held:
                device.release(key)
                # Cleanup can drop a cross-call drag or end a held shortcut.
                # That is input too, even if this action failed before pressing.
                self.sent += 1
                self.held.remove((device, key))
            if not self.held and self._hold_timer is not None:
                self._hold_timer.cancel()
                self._hold_timer = None

    def expire_held_after(self, seconds=15.0):
        """Bound cross-call holds even while the model is thinking. No Escape is sent."""
        with abort._LOCK:
            if self.held and self._hold_timer is None:
                def expire():
                    with abort._LOCK:
                        if self._hold_timer is timer:
                            self.release_all()
                timer = threading.Timer(seconds, expire)
                timer.daemon = True
                self._hold_timer = timer
                timer.start()

    def release_all(self, *, cancel_drag=False):
        with abort._LOCK:
            # A held mouse button is a single-call or cross-call drag. Cancel it
            # in the target app before mouse-up, rather than dropping at Stop.
            if cancel_drag and self.escape_key is not None and any(
                    device is self.mouse for device, _ in self.held):
                # Escape with Ctrl/Alt/Shift held can invoke a system shortcut.
                # Release every agent-held key before injecting plain Escape.
                for device, key in list(reversed(self.held)):
                    if device is self.keyboard:
                        try:
                            self.release(device, key)
                        except Exception:
                            logger.exception("Could not release keyboard input before cancelling drag")
                if any(device is self.keyboard for device, _ in self.held):
                    logger.warning("Skipping Escape drag cancellation: keyboard input is still held")
                else:
                    try:
                        self._press(self.keyboard, self.escape_key)
                    except Exception:
                        logger.exception("Could not press Escape to cancel computer-use drag")
                    finally:
                        try:
                            self.release(self.keyboard, self.escape_key)
                        except Exception:
                            logger.exception("Could not release Escape while cancelling computer-use drag")
            if self._hold_timer is not None:
                self._hold_timer.cancel()
                self._hold_timer = None
            for device, key in list(reversed(self.held)):
                try:
                    self.release(device, key)
                except Exception:
                    logger.exception("Could not release computer-use input")

    def sleep(self, seconds):
        end = time.monotonic() + max(0, seconds)
        while True:
            self.check()
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.02, remaining))
