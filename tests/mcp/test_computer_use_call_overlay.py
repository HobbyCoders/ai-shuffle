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


def test_question_stays_visible_until_speech(desktop):
    manager, state, _, _window = desktop
    state.update(sticky=True, response="Which heading?")
    manager._update()
    overlay.time.monotonic.return_value = 100
    manager._update()
    assert overlay._paint_call.call_args.args[-1] == "Which heading?"
    state.update(sticky=False, response="")
    manager._update()
    assert not overlay._paint_call.call_args.args[-1]


@pytest.mark.parametrize("kind", ["ring", "stroke", "arrow"])
def test_mark_geometry_has_transparent_background_and_negative_origin(kind):
    from app.mcp.computer_use.call_guidance import Mark, render

    points = ((-250, -75),) if kind == "ring" else ((-250, -75), (-204, -41))
    mark = Mark(kind, points, (-1920, -1080, 1920, 1080), None, None, 12)
    left, top, image = render(mark, 1.5)
    assert left < -250 and top < -75
    assert image.getpixel((0, 0))[3] == 0
    assert image.getchannel("A").getextrema() == (0, 255)


def test_repeated_progress_can_renew_an_expired_caption(desktop):
    manager, state, _, _ = desktop
    state.update(response="Checking focus", response_at=10)
    manager._update()
    overlay.time.monotonic.return_value = 19
    manager._update()
    assert overlay._paint_call.call_args.args[-1] == ""
    state.update(response_at=19)
    manager._update()
    assert overlay._paint_call.call_args.args[-1] == "Checking focus"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows font rasterizer")
@pytest.mark.parametrize("scale", [1, 1.25, 1.5, 2])
@pytest.mark.parametrize("hint", ["Esc to stop", "Stop in AI Shuffle"])
def test_native_call_art_has_smooth_edges_and_separate_stop_label(scale, hint):
    from app.mcp.computer_use.call_paint import render

    w, h = round(460 * scale), round(150 * scale)
    frame = render(w, h, scale, "Working · PC audio", hint, "Editing the sketch. " * 15)
    assert frame.size == (w, h)
    # Check the actual pixels rather than trusting the layout constants.
    row = [frame.getpixel((x, round(22 * scale))) for x in range(w)]
    red = max(x for x, (r, g, b, a) in enumerate(row) if r > 170 and g < 100 and b < 130 and a > 200)
    ink = min(x for x, (_, g, _, a) in enumerate(row) if x > red + 1 and g < 120 and a > 200)
    assert ink - red >= round(7 * scale)
    assert any(0 < a < 255 for a in frame.getchannel("A").crop((0, 0, w, round(16 * scale))).tobytes())
    assert frame.getbbox()[3] < h
    assert frame.getbbox()[3] > round(70 * scale)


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
