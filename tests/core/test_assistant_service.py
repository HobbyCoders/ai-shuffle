"""Retained owner identity and ordinary chat behavior after research retirement."""

from typing import Any

from app.core import owner_services as service, task_registry
from app.db import database, turns
from tests.db.test_assistant_store import assistant_fixture

# ---------------------------------------------------------------------------
# Prompt assembly: every chat gets the same delegation text
# ---------------------------------------------------------------------------


def test_stop_latch_and_durable_stop_are_honored(assistant_fixture):
    sid = assistant_fixture["id"]
    task_registry.task_registry.mark_user_stopped(sid)
    assert service.session_stopped(sid)
    task_registry.task_registry.clear_user_stop(sid)
    turn = turns.enqueue_turn(sid, "user", prompt="run")
    turns.settle_turn(turn["id"], "aborted", stop_reason="user_stopped")
    assert service.session_stopped(sid)
    # A held progress note after the Stop never ran and does not mask it.
    note = turns.enqueue_turn(sid, "agent_message", prompt="tests 40/80")
    turns.remove_queued_turn(note["id"], stop_reason="held_progress")
    assert service.session_stopped(sid)
    turns.enqueue_turn(sid, "user", prompt="user continued")
    assert not service.session_stopped(sid)


def test_legacy_dedicated_metadata_is_not_live_identity_policy(assistant_fixture: Any) -> None:
    before = database.get_profile("assistant-agent")
    config = {**before["config"], "assistant_dedicated": True, "avatar_id": "spark"}
    database.update_profile("assistant-agent", config=config)
    identity = next(a for a in service.agent_identities() if a["id"] == "assistant-agent")
    assert identity["dedicated"] is False
    # A stored retired avatar stays in config, unread.
    assert "avatar_id" not in identity
    service.update_agent_identity("assistant-agent", name="Ordinary agent")
    assert database.get_profile("assistant-agent")["config"] == config
