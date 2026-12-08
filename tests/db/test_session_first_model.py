"""``sessions.first_model`` records what a session STARTED on.

``launched_model`` is rewritten on every mid-session model switch, so it
answers "what is this on now" and nothing answers "what did it start on". An
audited session ran turns 1-6 on grok-4.5 and 7-16 on grok-4.6 and was recorded
as grok-4.6 only — its first six turns could not be attributed to the model
that actually served them.

``first_model`` is written by the same statement that writes
``launched_model``, under a COALESCE, so it is set once by whichever spawn path
happens to be first and no later write can move it.
"""

from __future__ import annotations

import pytest

import app.db.sessions as sessions_mod


@pytest.fixture
def db(mock_db, session_factory):
    """The suite's canonical-schema database with session ``s1`` seeded."""
    session_factory("s1")
    return mock_db


def _row(db):
    return db.execute("SELECT * FROM sessions WHERE id = 's1'").fetchone()


def test_first_launch_sets_both_columns(db):
    sessions_mod.update_session("s1", launched_model="grok-4.5")

    row = _row(db)
    assert row["launched_model"] == "grok-4.5"
    assert row["first_model"] == "grok-4.5"


def test_a_mid_session_switch_moves_only_launched_model(db):
    sessions_mod.update_session("s1", launched_model="grok-4.5")
    sessions_mod.update_session("s1", launched_model="grok-4.6")

    row = _row(db)
    assert row["launched_model"] == "grok-4.6"
    assert row["first_model"] == "grok-4.5"


def test_an_update_without_a_model_touches_neither(db):
    sessions_mod.update_session("s1", launched_model="grok-4.5")
    sessions_mod.update_session("s1", turn_increment=1, model_calls_increment=3)

    row = _row(db)
    assert row["first_model"] == "grok-4.5"
    assert row["launched_model"] == "grok-4.5"


def test_it_is_in_the_schema_and_the_migration():
    from pathlib import Path

    schema = Path("app/db/schema_postgres.py").read_text(encoding="utf-8")
    assert "first_model TEXT," in schema

    migrations = Path("app/db/database.py").read_text(encoding="utf-8")
    assert 'column_exists(cursor, "sessions", "first_model")' in migrations
    assert "ALTER TABLE sessions ADD COLUMN first_model TEXT" in migrations
