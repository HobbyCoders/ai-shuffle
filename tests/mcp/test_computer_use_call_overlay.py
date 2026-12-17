"""Call indicator tests without opening a desktop or installing an input hook."""

import sys
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from app.core import talk_control
from app.mcp.computer_use import activity, overlay, safety


@pytest.fixture
def desktop(monkeypatch):
    state = dict(session_id="call", status="Listening", response="", pc_audio=True)
    snap = dict(active=False, session_id=None, geometry=None)
    monkeypatch.setattr(talk_control, "overlay_state", lambda: state, raising=False)
    monkeypatch.setattr(activity, "snapshot", lambda: snap)
    monkeypatch.setattr(safety, "escape_available", lambda: True)
    monkeypatch.setattr(
        overlay, "time", SimpleNamespace(monotonic=Mock(return_value=10))
    )
    monkeypatch.setattr(overlay, "_primary_work_area", lambda: (40, 70, 1440, 940, 1.5))
    monkeypatch.setattr(overlay, "_protect", Mock(return_value=123))
    monkeypatch.setattr(overlay, "_position", Mock())
    monkeypatch.setattr(overlay, "_paint_call", Mock())
    tk = Mock()
    monkeypatch.setitem(sys.modules, "tkinter", tk)
    manager = overlay._OverlayManager()
    manager._root = Mock()
    manager._draw = Mock()
    return manager, state, snap, tk.Toplevel.return_value


def test_call_survives_idle_and_app_switches_without_legacy_actions(desktop):
    manager, state, snap, window = desktop
    manager._update()
    overlay._protect.assert_has_calls([call(window, require_exclusion=True)] * 2)
    overlay._position.assert_called_once_with(123, 415, 85, 690, 225)
    assert overlay._paint_call.call_args.args[-3:] == (
        "Listening · PC audio",
        "Esc to stop",
        "",
    )

    snap.update(
        active=True,
        session_id="call",
        action="type",
        geometry=dict(left=-920, top=0, width=920, height=800),
    )
    manager._update()
    snap.update(active=False, session_id=None, geometry=None)
    manager._update()
    window.deiconify.assert_called_once()
    assert overlay._paint_call.call_count == 1
    manager._draw.assert_not_called()
    state.clear()
    manager._update()
    window.destroy.assert_called_once()
    assert manager._call is None


def test_caption_follows_stream_expires_and_fits_new_primary(desktop, monkeypatch):
    manager, state, _, _window = desktop
    state.update(response="One")
    manager._update()
    overlay.time.monotonic.return_value = 17
    state.update(response="One more word")
    manager._update()
    assert overlay._paint_call.call_args.args[-1] == "One more word"
    overlay.time.monotonic.return_value = 21
    monkeypatch.setattr(overlay, "_primary_work_area", lambda: (0, 50, 500, 420, 2))
    manager._update()
    _, left, top, width, height = overlay._position.call_args.args
    assert 0 <= left and left * 2 + width == 500
    assert 50 <= top <= 470 - height
    assert overlay._paint_call.call_args.args[-1] == "One more word"
    overlay.time.monotonic.return_value = 26
    state.update(status="Working")
    manager._update()
    assert overlay._paint_call.call_args.args[-1] == ""


def test_another_chats_safety_frame_is_not_suppressed(desktop):
    manager, state, snap, window = desktop
    snap.update(
        active=True,
        session_id="other",
        display=2,
        geometry=dict(left=-920, top=0, width=920, height=800),
    )
    manager._update()
    manager._draw.assert_called_once_with((-920, 0, 920, 800), "Display 2", snap)
    state.clear()
    manager._update()
    window.destroy.assert_called_once()
    assert manager._draw.call_count == 2


def test_unprotected_window_never_displays_or_logs_reply(desktop, caplog):
    manager, state, snap, window = desktop
    state.update(response="private reply")
    snap.update(
        active=True,
        session_id="call",
        display=1,
        geometry=dict(left=0, top=0, width=920, height=800),
    )
    overlay._protect.side_effect = RuntimeError(state["response"])
    manager._visible = True
    manager._update()
    window.deiconify.assert_not_called()
    window.destroy.assert_called_once()
    overlay._paint_call.assert_not_called()
    manager._draw.assert_called_once()
    assert state["response"] not in caplog.text


def test_windows_requires_both_input_transparency_and_capture_exclusion(monkeypatch):
    import ctypes

    user = Mock()
    user.GetParent.return_value = 25
    monkeypatch.setattr(ctypes, "WinDLL", lambda name: user, raising=False)
    version = SimpleNamespace(build=19041)
    monkeypatch.setattr(overlay, "sys", SimpleNamespace(getwindowsversion=lambda: version))
    user.GetWindowLongW.return_value = 0
    with pytest.raises(RuntimeError, match="click-through"):
        overlay._protect(Mock(), require_exclusion=True)
    user.SetWindowLongW.assert_called_once_with(25, -20, 0x080800A0)
    user.GetWindowLongW.return_value = 0x080800A0
    user.SetWindowDisplayAffinity.return_value = 0
    with pytest.raises(RuntimeError, match="capture"):
        overlay._protect(Mock(), require_exclusion=True)
    user.SetWindowDisplayAffinity.assert_called_once_with(25, 0x11)
