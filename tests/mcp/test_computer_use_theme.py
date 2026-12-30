"""The desktop layers use the theme the owner saved in the app."""
import contextlib
import sys
import threading
from types import SimpleNamespace

import pytest

from app.core import preference_identity
from app.core.global_events import global_events
from app.db import settings
from app.mcp.computer_use import theme
from scripts import generate_overlay_theme


@pytest.fixture
def saved(monkeypatch):
    """The stored preference, with each background read done before colors() returns."""
    state = SimpleNamespace(value=None, reads=0, error=None, during=None)

    def read(user_type, user_id, key):
        assert (user_type, user_id, key) == ("account", "owner", "theme")
        state.reads += 1
        if state.error:
            raise state.error
        row = {"value": state.value} if state.value is not None else None
        if state.during:
            during, state.during = state.during, None
            during()
        return row

    monkeypatch.setattr(preference_identity, "principal_preference_identity", lambda who: ("account", "owner"))
    monkeypatch.setattr(settings, "get_user_preference", read)
    monkeypatch.setattr(theme, "_system_mode", lambda: "dark")
    monkeypatch.setattr(theme.threading, "Thread", lambda target, **_: SimpleNamespace(start=target))
    for name, value in dict(_saved={}, _stale=True, _loading=False, _retry_at=0.0).items():
        monkeypatch.setattr(theme, name, value)
    return state


def settled():
    theme.colors()
    return theme.colors()


def test_colors_match_the_app():
    """Failing after a theme change? Run: python scripts/generate_overlay_theme.py"""
    source = theme.Path(theme.__file__).with_name("theme_colors.json").read_text(encoding="utf-8")
    assert source == generate_overlay_theme.build()


def test_the_stop_mark_is_visible_in_every_theme():
    for name, modes in theme._THEMES.items():
        for mode, colors in modes.items():
            assert generate_overlay_theme.contrast(colors["stop"], colors["surface"]) >= 3, (name, mode)


@pytest.mark.parametrize("value, name, mode", [
    (None, "default", "dark"),
    ({"preference": "system", "presetId": None}, "default", "dark"),
    ({"preference": "light", "presetId": None}, "default", "light"),
    ({"preference": "dark", "presetId": "catppuccin"}, "catppuccin", "dark"),
    ({"preference": "light", "presetId": "removed"}, "default", "light"),
    ("unreadable", "default", "dark"),
])
def test_saved_theme_picks_the_colors(saved, value, name, mode):
    saved.value = value
    assert settled() == theme._THEMES[name][mode]


def test_a_theme_change_is_read_once_and_other_preferences_are_not(saved, monkeypatch):
    monkeypatch.setattr(global_events, "publish", lambda *a, **k: None)
    saved.value = {"preference": "light"}
    settled(), settled()
    assert saved.reads == 1
    saved.value = {"preference": "dark"}
    global_events.preference_changed("account", "owner", "layout")
    assert settled() == theme._THEMES["default"]["light"] and saved.reads == 1
    global_events.preference_changed("account", "owner", "theme")
    assert settled() == theme._THEMES["default"]["dark"] and saved.reads == 2


def test_a_change_during_a_read_is_not_lost(saved):
    saved.value = {"preference": "light"}

    def change():
        saved.value = {"preference": "dark"}
        theme.changed()

    saved.during = change
    theme.colors()
    assert settled() == theme._THEMES["default"]["dark"] and saved.reads == 2


def test_a_failed_read_keeps_the_colors_and_waits_to_retry(saved, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(theme.time, "monotonic", lambda: now[0])
    saved.value = {"preference": "light"}
    settled()
    saved.error = RuntimeError("database is away")
    theme.changed()
    assert settled() == theme._THEMES["default"]["light"] and saved.reads == 2
    saved.error, saved.value = None, {"preference": "dark"}
    now[0] += 31
    assert settled() == theme._THEMES["default"]["dark"] and saved.reads == 3


def test_painting_never_waits_for_the_read(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(preference_identity, "principal_preference_identity", lambda who: release.wait(10) and 1 / 0)
    for name, value in dict(_saved={"preference": "dark"}, _stale=True, _loading=False, _retry_at=0.0).items():
        monkeypatch.setattr(theme, name, value)
    try:
        assert theme.colors() == theme._THEMES["default"]["dark"] and theme._loading
    finally:
        release.set()
        for thread in threading.enumerate():
            if thread.name == "cu-theme":
                thread.join(10)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows app mode")
def test_system_follows_the_windows_app_mode(monkeypatch):
    import winreg

    monkeypatch.setattr(winreg, "OpenKey", lambda *a: contextlib.nullcontext("key"))
    for stored, mode in ((0, "dark"), (1, "light")):
        monkeypatch.setattr(winreg, "QueryValueEx", lambda key, name, stored=stored: (stored, 4))
        assert theme._system_mode() == mode
