"""
Tests for persisting/reading the SDK context-usage snapshot on
``sessions.context_usage_json`` via ``app.db.sessions``.

``set_session_context_usage`` wraps the raw SDK payload as
``{"captured_at": <iso>, "data": {...}}`` and writes it to the nullable
``context_usage_json`` JSONB column; ``get_session_context_usage_snapshot``
reads it back (decoding the TEXT the SQLite test shim stores for JSONB). This
lets the context-usage endpoint serve the last breakdown after the SDK process
is evicted from the local pool.

"""

import pytest

from app.db import sessions as sessions_mod


@pytest.fixture
def mock_db(mock_db, session_factory):
    """The suite's canonical-schema database with session ``s1`` seeded on the default profile."""
    session_factory("s1", profile_id="default")
    return mock_db


class TestSessionContextUsageSnapshot:

    def test_roundtrip_wraps_with_captured_at(self, mock_db):
        """set_ wraps the raw payload; get_ returns {captured_at, data}."""
        usage = {"totalTokens": 1200, "maxTokens": 200000}

        sessions_mod.set_session_context_usage("s1", usage)
        snap = sessions_mod.get_session_context_usage_snapshot("s1")

        assert snap is not None
        assert snap["data"] == usage
        assert isinstance(snap["captured_at"], str) and snap["captured_at"]
        assert sessions_mod.get_session("s1")["profile_id"] == "default"
