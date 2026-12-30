"""The upgrade that gives the owner their own permission mode in an API key's chat."""
import pytest

from app.db import database, turns
from tests.db.migration_helpers import column_names


@pytest.mark.parametrize("key, stored, agent, kept", [
    ("k", "default", "bypassPermissions", "default"),
    ("k", "acceptEdits", "bypassPermissions", "acceptEdits"),
    ("k", "default", "auto", "default"),
    ("k", "bypassPermissions", "acceptEdits", None),
    ("k", "bypassPermissions", None, None),
    ("k", "acceptEdits", "acceptEdits", None),
    ("k", "default", "default", "default"),
    ("k", "default", None, "default"),
    ("k", "plan", None, "plan"),
    ("k", None, "bypassPermissions", None),
    (None, "default", "bypassPermissions", None),
])
def test_the_owner_keeps_a_stored_mode_that_asks_or_is_stricter_than_the_agents(mock_db, key, stored, agent, kept):
    database.create_profile("a", "A", None, {"model": "opus", **({"permission_mode": agent} if agent else {})})
    database.create_api_user("k", "Key", "hash", profile_ids=["a"])
    database.create_session("s", profile_id="a", api_user_id=key, permission_mode=stored)
    database.set_session_run_binding("s", away_mode=True)
    for column in ("owner_permission_mode", "owner_away_mode"):
        mock_db.execute(f"ALTER TABLE sessions DROP COLUMN {column}")
    mock_db.commit()
    database.init_database()
    assert {"owner_permission_mode", "owner_away_mode"} <= column_names(mock_db, "sessions")
    row = database.get_session("s")
    assert (row["permission_mode"], row["owner_permission_mode"]) == (stored, kept)
    assert (bool(row["away_mode"]), row["owner_away_mode"]) == (True, None)

    # Only the upgrade itself reads it: what a key stores later stays the key's.
    mock_db.execute("UPDATE sessions SET owner_permission_mode = NULL")
    mock_db.commit()
    database.init_database()
    assert database.get_session("s")["owner_permission_mode"] is None


def test_what_waits_in_a_worker_of_a_keys_runs_on_the_workers_agent_after_the_upgrade(mock_db):
    for agent in ("saved", "other"):
        database.create_profile(agent, agent, None, {"model": "opus"})
    database.create_api_user("k", "Key", "hash", profile_ids=[])
    for sid, key, worker in (("worker", "k", True), ("chat", "k", False), ("own-worker", None, True)):
        database.create_session(sid, profile_id="saved", api_user_id=key, is_worker=worker)
        turns.enqueue_turn(sid, "api", prompt="waits", payload={"api_user_id": key})
    # From before workers stored their key: a worker of the key's worker, and one of the owner's.
    for sid, parent in (("older", "worker"), ("own-older", "own-worker")):
        database.create_session(sid, profile_id="saved", parent_session_id=parent, is_worker=True)
        turns.enqueue_turn(sid, "api", prompt="waits")
    mock_db.execute("UPDATE turns SET profile_id = 'other'")
    mock_db.execute("ALTER TABLE sessions DROP COLUMN worker_launch")
    mock_db.commit()
    database.init_database()
    assert {sid: turns.get_queued_turns(sid)[0]["profile_id"] for sid in ("worker", "older", "chat", "own-worker", "own-older")} == {
        "worker": "saved", "older": "saved", "chat": "other", "own-worker": "other", "own-older": "other"}
