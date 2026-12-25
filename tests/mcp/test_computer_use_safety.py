"""Stop behavior and overlay geometry without sending any real host input."""

import time
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.mcp.computer_use import abort, activity, safety


@pytest.fixture(autouse=True)
def isolated_state(monkeypatch):
    monkeypatch.setattr(abort, "_HALTED", {})
    monkeypatch.setattr(abort, "_GENERATIONS", {})
    monkeypatch.setattr(activity, "_sessions", {})
    monkeypatch.setattr(activity, "_last_stop", None)


def test_activity_persists_through_thinking_and_only_owner_stop_hides_it(monkeypatch):
    activity.record(2, session_id="active", cursor=(-50, -20))
    now = time.monotonic()
    monkeypatch.setattr(activity.time, "monotonic", lambda: now + 90)
    abort.request_stop("other")
    assert activity.snapshot()["active"]
    assert activity.snapshot()["cursor"] == [-50, -20]
    abort.request_stop("active")
    assert not activity.snapshot()["active"]


@pytest.mark.parametrize("flags,msg,stopped", [(0, 0x100, True), (0, 0x104, True),
                                               (0x10, 0x100, False), (0, 0x101, False)])
def test_physical_escape_only(flags, msg, stopped):
    activity.record(1, session_id="s")
    assert safety._win32_event_filter(msg, SimpleNamespace(time=1, vkCode=0x1B, flags=flags))
    assert abort.is_stopped("s") is stopped


def test_escape_while_idle_does_not_halt_future_control():
    safety._win32_event_filter(0x100, SimpleNamespace(time=1, vkCode=0x1B, flags=0))
    assert not abort.is_stopped("s")


def test_escape_listener_is_started_once_and_restarts_after_exit(monkeypatch):
    listeners = []
    def create(**kwargs):
        listener = MagicMock()
        listener.is_alive.return_value = True
        listeners.append(listener)
        return listener
    monkeypatch.setattr(safety, "_listener", None)
    monkeypatch.setitem(sys.modules, "pynput.keyboard", SimpleNamespace(Listener=create, Key=SimpleNamespace(esc="esc")))
    assert safety.ensure_started()
    assert safety.ensure_started()
    assert len(listeners) == 1
    listeners[0].is_alive.return_value = False
    assert safety.ensure_started()
    assert len(listeners) == 2


def test_escape_listener_failure_is_reported_without_blocking_tools(monkeypatch):
    monkeypatch.setattr(safety, "_listener", None)
    monkeypatch.setitem(sys.modules, "pynput.keyboard", SimpleNamespace(
        Listener=MagicMock(side_effect=RuntimeError("unavailable")), Key=SimpleNamespace(esc="esc")))
    assert not safety.ensure_started()
    assert not safety.escape_available()


@pytest.mark.parametrize("platform", ["win32", "linux", "darwin"])
def test_stop_drag_announces_synthetic_escape(monkeypatch, platform):
    from app.mcp.computer_use import linux

    events = []
    monkeypatch.setattr(safety, "_x11", lambda: platform == "linux")
    monkeypatch.setattr(linux, "_pending_echoes", [])
    note_escape = MagicMock()
    monkeypatch.setattr(safety, "note_agent_escape", note_escape)
    mouse, keyboard = MagicMock(), MagicMock()
    inputs = safety.SafeInput("s", mouse, keyboard, escape_key="esc")

    def press(key):
        events.append(("key_down", key))
        if platform == "linux":
            assert linux.consume_agent_escape(), "X11 must excuse the injected Escape"
        else:
            note_escape.assert_called_once_with()

    keyboard.press.side_effect = press
    keyboard.release.side_effect = lambda key: events.append(("key_up", key))
    mouse.press.side_effect = lambda button: events.append(("mouse_down", button))
    mouse.release.side_effect = lambda button: events.append(("mouse_up", button))
    inputs.press(mouse, "left")
    abort.request_stop("s")
    abort.request_stop("s")  # cleanup is idempotent; never inject a second Escape
    assert inputs.held == []
    assert not linux.consume_agent_escape()
    assert events == [("mouse_down", "left"), ("key_down", "esc"),
                      ("key_up", "esc"), ("mouse_up", "left")]


def test_old_worker_stays_stopped_after_new_turn_resumes():
    inputs = safety.SafeInput("s", MagicMock(), MagicMock())
    abort.request_stop("s")
    abort.resume("s")
    with pytest.raises(abort.Aborted):
        inputs.press(inputs.keyboard, "x")
    inputs.keyboard.press.assert_not_called()
