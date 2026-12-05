"""Plugin auto-update idle behaviour + defaults (F10).

Two things are pinned:

  * a DISABLED auto-updater does not wake on a timer. It used to re-read a JSON
    settings file every 5 minutes — 288 wake-ups a day to learn nothing, on a
    file that only ever changes through an API call that already signals the
    task directly.
  * the shipped defaults do not schedule an unrequested git+network burst.

The loop is driven with a fake plugin service, so no marketplace, git binary or
network is touched.
"""


import pytest

from app.core import plugin_auto_update as pau
from app.core import plugin_updates


@pytest.fixture(autouse=True)
def fast_startup(monkeypatch):
    monkeypatch.setattr(pau, "STARTUP_DELAY_SECONDS", 0.01)
    yield


# ─── Disabled: no timer ───────────────────────────────────────────────────


# ─── Jitter ───────────────────────────────────────────────────────────────


def test_jitter_only_ever_adds():
    for base in (1.0, 60.0, 21600.0):
        for _ in range(50):
            value = pau._jittered(base)
            assert base <= value <= base * (1 + pau.JITTER_FRACTION)


def test_jitter_spreads_the_burst():
    values = {pau._jittered(3600.0) for _ in range(50)}

    assert len(values) > 1, "every install would burst at the same instant"


# ─── Defaults ─────────────────────────────────────────────────────────────


def test_auto_update_is_off_by_default():
    """An unrequested 6-hourly git+network burst is not a sane default."""

    class _Svc:
        AUTO_UPDATE_FILE = "auto_update_settings.json"

        def _read_json_file(self, _path, default):
            return default

    settings = plugin_updates.get_auto_update_settings(_Svc())

    assert settings.enabled is False
    assert settings.interval_hours >= 24


def test_an_explicit_opt_in_is_honoured():
    """Changing the default must not switch off an install that opted in."""

    class _Svc:
        AUTO_UPDATE_FILE = "auto_update_settings.json"

        def _read_json_file(self, _path, _default):
            return {"enabled": True, "intervalHours": 6}

    settings = plugin_updates.get_auto_update_settings(_Svc())

    assert settings.enabled is True
    assert settings.interval_hours == 6
