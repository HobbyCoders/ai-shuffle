"""The app's theme, for the computer-use layers drawn on the Windows desktop.

They sit on this machine's screen, so they follow the owner's theme, whoever's
chat is working. theme_colors.json comes from scripts/generate_overlay_theme.py.
"""
from __future__ import annotations

import json
import logging
import sys
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

_THEMES = json.loads(Path(__file__).with_name("theme_colors.json").read_text(encoding="utf-8"))
_RETRY_SECONDS = 30
_lock = threading.Lock()
_saved: dict = {}
_stale = True
_loading = False
_retry_at = 0.0


def changed() -> None:
    """The saved theme may be different now. Read it before the next paint."""
    global _stale, _retry_at
    with _lock:
        _stale, _retry_at = True, 0.0


def colors() -> dict[str, str]:
    """The current colours. Never waits: a saved change shows once it is read."""
    global _loading
    with _lock:
        saved = _saved
        load = _stale and not _loading and time.monotonic() >= _retry_at
        _loading = _loading or load
    if load:
        threading.Thread(target=_load, name="cu-theme", daemon=True).start()
    mode = saved.get("preference")
    if mode not in ("light", "dark"):
        mode = _system_mode()
    preset = saved.get("presetId")
    return _THEMES[preset if isinstance(preset, str) and preset in _THEMES else "default"][mode]


def _load() -> None:
    """Off the overlay's thread: finding the owner can ask the account service."""
    global _saved, _stale, _loading, _retry_at
    with _lock:
        _stale = False  # A change during the read below asks for another one.
    try:
        from app.core.preference_identity import principal_preference_identity
        from app.db.settings import get_user_preference

        row = get_user_preference(*principal_preference_identity({"kind": "admin"}), "theme")
        value = row.get("value") if row else None
        with _lock:
            _saved = value if isinstance(value, dict) else {}
    except Exception:  # Keep the last colours; the indicator must stay up.
        logger.debug("Computer-use theme unreadable", exc_info=True)
        with _lock:
            _stale, _retry_at = True, time.monotonic() + _RETRY_SECONDS
    finally:
        with _lock:
            _loading = False


def _system_mode() -> str:
    """Windows' app mode, which the app's own "System" setting follows too."""
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
                return "light" if winreg.QueryValueEx(key, "AppsUseLightTheme")[0] else "dark"
        except OSError:
            pass
    return "light"
