"""
Tests for persisting the effective launched model on ``sessions.launched_model``
via ``app.db.sessions.update_session``.

The effective model a CLI/SDK session was launched (or switched) with is written
to the durable ``sessions.launched_model`` column at spawn/link time so an
out-of-process reader (the ServerWorker host-op guard) can authoritatively read the
model WITHOUT waiting for turn-end ``session_messages.metadata['model']``
commits. This proves the write path lands the value on the row.

"""

import pytest

from app.db import sessions as sessions_mod


@pytest.fixture
def mock_db(mock_db, session_factory):
    """The suite's canonical-schema database with session ``s1`` seeded on the default profile."""
    session_factory("s1", profile_id="default")
    return mock_db


class TestUpdateSessionLaunchedModel:

    def test_none_leaves_column_unchanged(self, mock_db):
        """Passing launched_model=None must not clobber a previously set value."""
        sessions_mod.update_session("s1", launched_model="claude-fable-5")
        # A later unrelated update (launched_model omitted / None) keeps it.
        sessions_mod.update_session("s1", title="renamed")

        row = sessions_mod.get_session("s1")
        assert row["launched_model"] == "claude-fable-5"
        assert row["profile_id"] == "default"
