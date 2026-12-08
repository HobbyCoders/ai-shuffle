"""
Tests for rewind-related DB helpers on ``app.db.sessions``.

These cover the new JSONL-UUID plumbing that keeps the ``session_messages``
table in sync with the Claude SDK JSONL transcript when a user rewinds a
conversation:

- ``add_session_message(..., jsonl_uuid=...)`` persists the uuid.
- ``add_session_messages_batch([..., {"jsonl_uuid": "..."}])`` persists the uuid.
- ``set_message_jsonl_uuid(message_id, jsonl_uuid)`` backfills it after the
  SDK echoes a user message with its assigned uuid.

The helpers do not yet exist — these tests are intentionally failing to
drive the implementation.
"""

import sqlite3
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from app.db import base
from app.db import database as db
from app.db import sessions as sessions_mod
from tests.pg_shim import ShimConnection


# =============================================================================
# Fixtures
# =============================================================================

def _create_schema(cursor: sqlite3.Cursor) -> None:
    """Minimal schema needed for rewind DB tests."""
    cursor.execute(
        """
        CREATE TABLE agents (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            description TEXT,
            is_builtin BOOLEAN DEFAULT FALSE,
            config JSON NOT NULL DEFAULT '{}',
            mcp_tools JSON DEFAULT '[]',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            profile_id TEXT NOT NULL,
            last_user_message_at TIMESTAMP,
            last_user_message_seq BIGINT,
            last_user_message_epoch TEXT,
            last_assistant_question_seq BIGINT,
            last_assistant_question_epoch TEXT,
            api_user_id TEXT,
            title TEXT,
            status TEXT DEFAULT 'active',
            turn_count INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE session_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            tool_name TEXT,
            tool_input JSON,
            metadata JSON,
            profile_id TEXT,
            jsonl_uuid TEXT,
            version INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
        )
        """
    )
    cursor.execute(
        "CREATE INDEX idx_session_messages_session_uuid "
        "ON session_messages(session_id, jsonl_uuid)"
    )


@pytest.fixture
def test_db():
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    _create_schema(conn.cursor())
    conn.execute("CREATE TABLE composer_suggestion_revisions (session_id TEXT PRIMARY KEY, "
                 "activity_revision BIGINT NOT NULL DEFAULT 0, completed_revision BIGINT)")
    conn.execute(
        "CREATE TABLE composer_suggestions (session_id TEXT PRIMARY KEY, "
        "turn_id TEXT NOT NULL, suggestion TEXT NOT NULL, activity_revision BIGINT NOT NULL DEFAULT -1, "
        "FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE)"
    )
    conn.commit()
    yield conn
    conn.close()


@pytest.fixture
def mock_db(test_db):
    # Use the real commit boundary, including after-commit notifications.
    mock_get_db = base.get_db
    shim = ShimConnection(test_db)

    def mock_get_connection():
        return shim

    def mock_get_cursor(conn):
        # sqlite3.Row already supports dict-style access; the production
        # helper passes psycopg2's RealDictCursor which doesn't exist here.
        return conn.cursor()

    with patch.object(base, "get_connection", lambda: shim), \
         patch.object(base, "_close_connection", lambda conn: None), \
         patch.object(sessions_mod, "get_db", mock_get_db), \
         patch.object(sessions_mod, "get_cursor", mock_get_cursor), \
         patch.object(sessions_mod, "ph", lambda: "?"), \
         patch.object(db, "get_db", mock_get_db), \
         patch.object(db, "get_connection", mock_get_connection):
        # Seed profile + session
        now = datetime.now(timezone.utc).isoformat()
        test_db.execute(
            "INSERT INTO agents (id, name, config) VALUES (?, ?, ?)",
            ("p1", "Test", "{}"),
        )
        test_db.execute(
            "INSERT INTO sessions (id, profile_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?)",
            ("s1", "p1", now, now),
        )
        test_db.commit()
        yield test_db


def _row_uuid(row) -> str | None:
    """Read jsonl_uuid regardless of whether it's stored in a column or in metadata."""
    direct = row.get("jsonl_uuid") if isinstance(row, dict) else None
    if direct:
        return direct
    meta = row.get("metadata") if isinstance(row, dict) else None
    if isinstance(meta, dict):
        return meta.get("jsonl_uuid")
    return None


# =============================================================================
# add_session_message accepts jsonl_uuid
# =============================================================================

class TestAddSessionMessageUUID:
    def test_add_session_message_persists_jsonl_uuid(self, mock_db):
        """add_session_message should accept and persist a JSONL uuid."""
        msg = db.add_session_message(
            session_id="s1",
            role="user",
            content="hello",
            jsonl_uuid="uuid-user-1",
        )
        assert msg["id"] is not None

        rows = db.get_session_messages("s1")
        assert len(rows) == 1
        assert _row_uuid(rows[0]) == "uuid-user-1"


# =============================================================================
# add_session_messages_batch accepts jsonl_uuid per row
# =============================================================================


# =============================================================================
# set_message_jsonl_uuid (user-echo backfill)
# =============================================================================

class TestSetMessageJsonlUUID:
    def test_sets_uuid_on_existing_row(self, mock_db):
        msg = db.add_session_message(
            session_id="s1", role="user", content="hi"
        )
        assert _row_uuid(db.get_session_messages("s1")[0]) is None

        ok = db.set_message_jsonl_uuid(msg["id"], "uuid-backfilled")
        assert ok is True

        assert _row_uuid(db.get_session_messages("s1")[0]) == "uuid-backfilled"


    def test_does_not_overwrite_other_metadata(self, mock_db):
        """Backfill must preserve any existing metadata fields (e.g. command_name)."""
        msg = db.add_session_message(
            session_id="s1",
            role="user",
            content="/help",
            metadata={"command_name": "help", "command_args": ""},
        )
        db.set_message_jsonl_uuid(msg["id"], "uuid-cmd")

        row = db.get_session_messages("s1")[0]
        assert _row_uuid(row) == "uuid-cmd"
        meta = row.get("metadata") or {}
        assert meta.get("command_name") == "help"
        assert meta.get("command_args") == ""
