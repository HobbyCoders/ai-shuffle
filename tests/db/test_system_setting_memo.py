"""Short-TTL memo for hot-path system settings (finding B8).

``_share_sessions_across_installs`` reads ``cluster_share_sessions`` on EVERY
``get_sessions*`` / ``search_sessions*`` call — i.e. on every sidebar refresh —
and each read was a dedicated pool checkout + SELECT + commit. The memo removes
that per-request cost without making a toggle take effect late: every write
through ``app.db.settings`` invalidates the key immediately, and the TTL bounds
how long ANOTHER install's write to the shared database can go unnoticed.
"""

from __future__ import annotations

import pytest

from app.db import settings as settings_db
from app.db import database


def setup_function(_func):
    settings_db.invalidate_system_setting_memo()


def teardown_function(_func):
    settings_db.invalidate_system_setting_memo()


def test_write_invalidates_immediately(mock_db):
    settings_db.set_system_setting("cluster_share_sessions", "off")
    assert settings_db.get_system_setting_cached("cluster_share_sessions") == "off"

    settings_db.set_system_setting("cluster_share_sessions", "on")
    assert settings_db.get_system_setting_cached("cluster_share_sessions") == "on"


def test_get_or_create_invalidates(mock_db):
    assert settings_db.get_system_setting_cached("seeded-key") is None
    settings_db.get_or_create_system_setting("seeded-key", lambda: "seed")
    assert settings_db.get_system_setting_cached("seeded-key") == "seed"


@pytest.mark.parametrize("invalidate_key", ["global_away_mode", None])
@pytest.mark.parametrize("newer_read", [False, True])
def test_invalidation_fences_an_in_flight_read(monkeypatch, invalidate_key, newer_read):
    """The old caller can see its snapshot, but must never republish it."""
    calls = []

    def read(key):
        calls.append(key)
        if len(calls) == 1:
            settings_db.invalidate_system_setting_memo(invalidate_key)
            if newer_read:
                assert settings_db.get_system_setting_cached(key) == "1"
            return "0"
        return "1"

    monkeypatch.setattr(settings_db, "get_system_setting", read)
    assert settings_db.get_system_setting_cached("global_away_mode") == "0"
    assert settings_db.get_system_setting_cached("global_away_mode") == "1"
    assert settings_db.get_system_setting_cached("global_away_mode") == "1"
    assert calls == ["global_away_mode", "global_away_mode"]


# ---------------------------------------------------------------------------
# The behaviour the memo exists for: the sessions-list instance filter
# ---------------------------------------------------------------------------


def test_isolation_mode_still_filters_by_instance(mock_db):
    """Correctness guard: the memo must not change WHAT the filter does."""
    from app.core.config import settings as app_settings

    mine = database.create_session(session_id="s-mine", profile_id="default")
    assert mine["instance_id"] == app_settings.effective_instance_id

    mock_db.execute(
        "INSERT INTO sessions (id, profile_id, instance_id) VALUES (?, ?, ?)",
        ("s-other-install", "default", "some-other-install"),
    )
    mock_db.commit()

    settings_db.set_system_setting("cluster_share_sessions", "on")
    assert {s["id"] for s in database.get_sessions()} == {"s-mine", "s-other-install"}

    settings_db.set_system_setting("cluster_share_sessions", "off")
    assert {s["id"] for s in database.get_sessions()} == {"s-mine"}
