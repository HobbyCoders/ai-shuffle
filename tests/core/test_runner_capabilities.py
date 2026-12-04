"""Unit tests for app/core/runner_capabilities.py and its wiring into the
cluster registry (V2 Phase 4).

detect_capabilities() is a best-effort, never-raising snapshot of what this
runner can do; cluster.register_self / cluster.heartbeat_self merge it into the
`installs.capabilities` blob (keeping the existing advertise_url_source key).
"""

from unittest.mock import patch

import pytest
from pytest import MonkeyPatch

from app.core import cluster
from app.core import runner_capabilities as rc


# ---------------------------------------------------------------------------
# detect_capabilities — shape + value domains.
# ---------------------------------------------------------------------------

def test_shape_has_all_keys_and_types() -> None:
    caps = rc.detect_capabilities()
    assert set(caps.keys()) == {
        "desktop", "always_on", "os", "has_display", "computer_use", "has_chrome", "docker",
        "claude_cli_signed_in", "provider_kinds", "remote_task", "move_wakes",
        "start_session_permissions", "terminal", "handoff_poll", "move_questions",
        "handoff_target_resume", "handoff_receipt", "handoff_plain_folder", "handoff_named_refusal", "generation", "scoped_task_stop", "session_plan",
    }
    assert isinstance(caps["desktop"], bool)
    assert isinstance(caps["always_on"], bool)
    assert caps["os"] in ("windows", "linux", "darwin")
    assert isinstance(caps["has_display"], bool)
    assert isinstance(caps["computer_use"], bool)
    assert isinstance(caps["has_chrome"], bool)
    assert isinstance(caps["docker"], bool)
    assert isinstance(caps["claude_cli_signed_in"], bool)
    assert isinstance(caps["provider_kinds"], list)
    assert type(caps["scoped_task_stop"]) is int and caps["scoped_task_stop"] == 1
    assert type(caps["session_plan"]) is int and caps["session_plan"] == 1
    assert caps["remote_task"] == rc.REMOTE_TASK_VERSION == 8
    assert caps["start_session_permissions"] == rc.START_SESSION_PERMISSIONS_VERSION == 1
    assert caps["move_wakes"] == rc.MOVE_WAKES_VERSION == 3
    assert caps["handoff_poll"] == 1
    assert caps["move_questions"] == 1
    assert caps["handoff_target_resume"] == 1
    assert caps["handoff_receipt"] == 1
    assert caps["handoff_plain_folder"] == 1
    assert caps["handoff_named_refusal"] == 1
    from app.network.generation import WIRE_VERSION
    assert type(caps["generation"]) is int and caps["generation"] == WIRE_VERSION == 2
    assert caps["terminal"] in (0, 1)


def test_terminal_capability_off_without_pty():
    from app.core import terminals

    with patch.object(terminals, "pty_supported", return_value=False):
        assert rc.detect_capabilities()["terminal"] == 0
    with patch.object(terminals, "pty_supported", return_value=True), \
            patch.object(terminals, "available_shells", return_value=[{"name": "sh", "path": "/bin/sh", "default": True}]):
        assert rc.detect_capabilities()["terminal"] == 1


def test_os_matches_platform():
    with patch.object(rc.sys, "platform", "win32"):
        assert rc._detect_os() == "windows"
    with patch.object(rc.sys, "platform", "darwin"):
        assert rc._detect_os() == "darwin"
    with patch.object(rc.sys, "platform", "linux"):
        assert rc._detect_os() == "linux"


# ---------------------------------------------------------------------------
# Safe defaults on detection failure — every probe swallows and defaults.
# ---------------------------------------------------------------------------

def test_chrome_and_docker_default_false_when_probe_raises():
    def _boom(*a, **k):
        raise RuntimeError("PATH lookup exploded")

    with patch.object(rc.shutil, "which", side_effect=_boom), \
            patch.object(rc.os.path, "exists", side_effect=_boom):
        assert rc._detect_has_chrome() is False
        assert rc._detect_docker() is False


def test_has_display_defaults_false_when_env_read_raises():
    class _BoomEnv:
        def get(self, *a, **k):
            raise RuntimeError("env exploded")

    with patch.object(rc.sys, "platform", "linux"), \
            patch.object(rc.os, "environ", _BoomEnv()):
        assert rc._detect_has_display() is False


def test_claude_cli_signed_in_comes_from_the_cached_probe(monkeypatch):
    from app.core import claude_cli_status as cs

    def _no_probe(*a, **k):
        raise AssertionError("capability detection must not run the CLI")
    monkeypatch.setattr(cs, "probe", _no_probe)
    assert rc._detect_claude_cli_signed_in() is False  # nothing probed yet
    monkeypatch.setattr(cs, "_cached", cs.ClaudeCliStatus(installed=True, signed_in=True))
    assert rc._detect_claude_cli_signed_in() is True
    monkeypatch.setattr(cs, "_cached", cs.ClaudeCliStatus(installed=True, signed_in=False))
    assert rc._detect_claude_cli_signed_in() is False


def test_detect_capabilities_never_raises_on_total_failure():
    def _boom(*a, **k):
        raise RuntimeError("everything is broken")

    with patch.object(rc.shutil, "which", side_effect=_boom), \
            patch.object(rc.os.path, "exists", side_effect=_boom), \
            patch("app.core.claude_cli_status.peek", side_effect=_boom):
        caps = rc.detect_capabilities()  # must not raise
        assert caps["has_chrome"] is False
        assert caps["docker"] is False
        assert caps["claude_cli_signed_in"] is False


def test_provider_kinds_default_empty_when_the_database_fails():
    def _boom(*a, **k):
        raise RuntimeError("no database")

    with patch("app.db.base.get_db", side_effect=_boom):
        assert rc._detect_provider_kinds() == []


# ---------------------------------------------------------------------------
# Launch-kind and availability capabilities.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
@pytest.mark.parametrize("desktop", [True, False])
def test_launch_kind_capabilities(
    platform: str, desktop: bool, monkeypatch: MonkeyPatch
) -> None:
    from app.core import desktop_listener
    from app.core.config import settings

    monkeypatch.setattr(rc.sys, "platform", platform)
    monkeypatch.setattr(settings, "local_mode", True)
    monkeypatch.setenv("SHUFFLE_DESKTOP", "1" if desktop else "0")
    monkeypatch.delenv("SHUFFLE_LAUNCHER_VERSION", raising=False)
    monkeypatch.setattr(desktop_listener, "configured", lambda: False)
    monkeypatch.setattr("app.db.database.get_system_setting_cached", lambda key: None)
    caps = rc.detect_capabilities()
    assert caps["desktop"] is desktop
    assert caps["always_on"] is not desktop


@pytest.mark.parametrize("marker", ["listener", "launcher"])
def test_existing_desktop_markers(marker: str, monkeypatch: MonkeyPatch) -> None:
    from app.core import desktop_listener
    from app.core.config import settings

    monkeypatch.setattr(settings, "local_mode", True)
    monkeypatch.delenv("SHUFFLE_DESKTOP", raising=False)
    monkeypatch.setenv("SHUFFLE_LAUNCHER_VERSION", "5" if marker == "launcher" else "0")
    monkeypatch.setattr(desktop_listener, "configured", lambda: marker == "listener")
    monkeypatch.setattr("app.db.database.get_system_setting_cached", lambda key: None)
    assert rc.detect_capabilities()["desktop"] is True
    assert rc.detect_capabilities()["always_on"] is False


def test_watch_availability_fails_closed(monkeypatch: MonkeyPatch) -> None:
    def fail() -> None:
        raise RuntimeError("no database")

    monkeypatch.setattr("app.core.worker_availability.is_desktop", lambda: True)
    monkeypatch.setattr("app.core.worker_availability.snapshot", fail)
    caps = rc.detect_capabilities()
    assert caps["desktop"] is True
    assert caps["always_on"] is False


def test_container_is_not_desktop_even_with_display(monkeypatch: MonkeyPatch) -> None:
    from app.core.config import settings

    monkeypatch.setattr(settings, "local_mode", False)
    monkeypatch.setenv("SHUFFLE_DESKTOP", "1")
    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.setattr("app.db.database.get_system_setting_cached", lambda key: None)
    caps = rc.detect_capabilities()
    assert caps["desktop"] is False
    assert caps["always_on"] is True


# ---------------------------------------------------------------------------
# cluster wiring — register_self + heartbeat_self write the merged blob.
# ---------------------------------------------------------------------------

_SENTINEL_CAPS = {
    "os": "linux",
    "has_display": False,
    "has_chrome": True,
    "docker": True,
    "claude_cli_signed_in": True,
}


def test_build_capabilities_merges_source_and_detected():
    with patch("app.core.runner_capabilities.detect_capabilities", return_value=dict(_SENTINEL_CAPS)):
        caps = cluster._build_capabilities("config")
    assert caps["advertise_url_source"] == "config"
    assert caps["has_chrome"] is True and caps["docker"] is True
    assert caps["claude_cli_signed_in"] is True


def test_build_capabilities_degrades_to_base_on_detection_error():
    with patch("app.core.runner_capabilities.detect_capabilities", side_effect=RuntimeError("boom")):
        caps = cluster._build_capabilities("guess")
    # The existing key survives; detection failure never blocks registration.
    assert caps == {"advertise_url_source": "guess"}


def test_register_self_writes_detected_capabilities():
    captured = {}

    def _fake_register(**kwargs):
        captured.update(kwargs)
        return None

    with patch.object(cluster, "advertise_url", return_value=("http://box:8000", "config")), \
            patch("app.core.runner_capabilities.detect_capabilities", return_value=dict(_SENTINEL_CAPS)), \
            patch.object(cluster.database, "register_install", side_effect=_fake_register):
        cluster.register_self()

    caps = captured["capabilities"]
    assert caps["advertise_url_source"] == "config"
    assert caps["has_chrome"] is True
    assert caps["claude_cli_signed_in"] is True


def test_heartbeat_self_refreshes_capabilities():
    captured = {}

    def _fake_heartbeat(install_id, capabilities):
        captured["install_id"] = install_id
        captured["capabilities"] = capabilities

    with patch.object(cluster, "advertise_url", return_value=("http://box:8000", "config")), \
            patch("app.core.runner_capabilities.detect_capabilities", return_value=dict(_SENTINEL_CAPS)), \
            patch.object(cluster.database, "touch_install_heartbeat", side_effect=_fake_heartbeat):
        cluster.heartbeat_self()

    assert captured["install_id"] == cluster.settings.effective_instance_id
    caps = captured["capabilities"]
    assert caps["advertise_url_source"] == "config"
    assert caps["has_chrome"] is True and caps["docker"] is True
    assert caps["claude_cli_signed_in"] is True
