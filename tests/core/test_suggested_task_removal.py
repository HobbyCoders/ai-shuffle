"""Suggested-task chips are gone (owner decision, Nov 2026) and nothing brings them back.

Work is done or delegated by the chat that owns it. Old ``session_task_chips``
rows may remain so a rollback keeps working, but nothing reads or acts on them.
These read what the producers send, on every surface a chip's tool or rule used
to reach, and try each way an old client or peer could still start one.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.network import control
from tests.core.test_delegated_bridge_tiers import _isolated as _bridge_isolated  # noqa: F401

ROOT = Path(__file__).parents[2]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["task-chip", "task-chip-suggest"])
async def test_an_old_peers_action_is_refused_without_a_side_effect(mock_db, action):
    from app.db import database

    with pytest.raises(control.UnknownControlAction):
        await control.handle(action, {"session_id": "chat", "chip_id": "chip", "action": "start"}, from_device="old")
    with database.get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) AS n FROM sessions")
        assert cursor.fetchone()["n"] == 0


def _legacy_chip(session_id: str, chip_id: str = "chip-1") -> None:
    from app.db import database

    with database.get_db() as conn:
        conn.cursor().execute(
            "INSERT INTO session_task_chips (id, session_id, origin_session_id, request_id, title, summary, prompt, "
            "model, state) VALUES (%s, %s, %s, 'r', 'Old', 'Old', 'Old', 'opus', 'pending')",
            (chip_id, session_id, session_id))
        conn.commit()


def _legacy_states(session_id: str) -> list:
    from app.db import database

    with database.get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT state FROM session_task_chips WHERE session_id=%s", (session_id,))
        return [row["state"] for row in cursor.fetchall()]


def test_old_rows_stay_inert_until_their_chat_is_deleted(mock_db):
    """Clearing no longer touches them, and they raise no attention on the row."""
    from app.api.sessions_helpers import enrich_sessions_with_tags
    from app.db import database, sessions

    database.create_session(session_id="chat", profile_id="default", title="Chat")
    _legacy_chip("chat")

    row = enrich_sessions_with_tags([dict(database.get_session("chat"))])[0]
    assert "pending_task_chips" not in row
    sessions.clear_session_conversation("chat")
    assert _legacy_states("chat") == ["pending"]
    assert sessions.delete_session("chat")
    assert _legacy_states("chat") == []
