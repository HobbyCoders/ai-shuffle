"""The per-session metadata caches read a narrow projection, not ``SELECT *``.

Finding B2: every cache miss on a session open ran
``get_session_messages`` — a full ``SELECT * FROM session_messages`` for the
session (all assistant rows, all tool payloads) — and did it TWICE, once for
the profile map and once for the user-metadata map.
"""

from unittest.mock import patch

import pytest

import app.core.cost_utils as cost_utils
from app.db import database


@pytest.fixture
def seeded_session(mock_db):
    """A session with two user rows (one carrying metadata) and one assistant row."""
    cost_utils.invalidate_profile_cache()
    database.create_session(session_id="narrow-1", profile_id="default", title="t")
    database.add_session_message(
        "narrow-1", "user", "first", profile_id="p-a",
        metadata={"automation_id": "auto-1"},
    )
    database.add_session_message("narrow-1", "assistant", "answer" * 5000)
    database.add_session_message("narrow-1", "user", "second", profile_id="p-b")
    yield mock_db
    cost_utils.invalidate_profile_cache()


def test_metadata_map_matches_the_rows(seeded_session):
    assert cost_utils.get_cached_user_metadata_map("narrow-1") == {
        "first": [{"automation_id": "auto-1"}],
        "second": [None],
    }


def test_wide_read_is_still_the_fallback(mock_db):
    """A failed narrow read degrades to the old path rather than losing data."""
    cost_utils.invalidate_profile_cache()
    rows = [{"role": "user", "content": "hi", "profile_id": "p1", "metadata": None}]
    with patch("app.db.base.get_db", side_effect=RuntimeError("no pool")), \
            patch("app.db.database.get_session_messages", return_value=rows):
        assert cost_utils.get_cached_profile_map("fallback-1") == {"hi": ["p1"]}
    cost_utils.invalidate_profile_cache()
