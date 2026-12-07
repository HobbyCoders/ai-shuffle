"""Onboarding-gate contract under v2-projects (Phase 3 P5).

Pins what ``AuthService.is_onboarding_complete`` requires: an admin, the
``onboarding_complete`` flag, and — in local mode only — a per-instance
workspace-root pick. Under v2-projects the workspace root is where project
*checkouts* materialize; projects are origin-keyed (``projects_v2``) and need
NO per-install/per-project registration. This test locks in that there is no
project-level gate at all.
"""

from unittest.mock import patch

from app.core.auth import auth_service
from app.core.config import settings
from app.db import database


def _seed_admin_and_onboarding():
    database.create_admin("admin", "hash")
    database.set_system_setting("onboarding_complete", "true")
    database.set_system_setting("onboarding_started", "true")


def _workspace_key():
    return f"workspace_path:{settings.effective_instance_id}"


def test_local_mode_complete_when_admin_and_workspace_present(mock_db):
    """admin + onboarding_complete + per-instance workspace row → complete."""
    _seed_admin_and_onboarding()
    database.set_system_setting(_workspace_key(), "/some/workspace/root")

    with patch("app.core.platform.is_local_mode", return_value=True):
        assert auth_service.is_onboarding_complete() is True


def test_local_mode_incomplete_when_no_workspace_row(mock_db):
    """No per-instance workspace row (and no legacy global) → incomplete.

    This is the ONLY per-install requirement — the workspace-root pick.
    """
    _seed_admin_and_onboarding()

    with patch("app.core.platform.is_local_mode", return_value=True):
        assert auth_service.is_onboarding_complete() is False


def test_local_mode_migrates_a_legacy_global_workspace(mock_db, tmp_path):
    """A legacy global path that exists here becomes this instance's path,
    also over an empty instance row."""
    _seed_admin_and_onboarding()
    database.set_system_setting("workspace_path", str(tmp_path))
    database.set_system_setting(_workspace_key(), "")

    with patch("app.core.platform.is_local_mode", return_value=True):
        assert auth_service.is_onboarding_complete() is True
    assert database.get_system_setting(_workspace_key()) == str(tmp_path)


def test_legacy_migration_keeps_a_folder_saved_meanwhile(mock_db, tmp_path):
    """The status poll runs this off the event loop: a workspace folder the
    owner saves between its read and its seed is kept, not overwritten."""
    _seed_admin_and_onboarding()
    legacy, saved = tmp_path / "legacy", tmp_path / "saved"
    legacy.mkdir()
    database.set_system_setting("workspace_path", str(legacy))
    real_get = database.get_system_setting

    def get_with_concurrent_save(key):
        value = real_get(key)
        if key == "workspace_path":
            database.set_system_setting(_workspace_key(), str(saved))
        return value

    with patch("app.core.platform.is_local_mode", return_value=True), \
            patch.object(database, "get_system_setting", get_with_concurrent_save):
        assert auth_service.is_onboarding_complete() is True
    assert real_get(_workspace_key()) == str(saved)


def test_non_local_mode_complete_without_workspace_row(mock_db):
    """Docker/non-local uses a fixed default root → no per-instance pick needed."""
    _seed_admin_and_onboarding()

    with patch("app.core.platform.is_local_mode", return_value=False):
        assert auth_service.is_onboarding_complete() is True
