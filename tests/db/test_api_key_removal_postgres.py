"""Deleting an API key keeps its row, and its chats, under PostgreSQL's foreign keys."""
from uuid import uuid4

import pytest

from tests.db.postgres_harness import pg_schema, requires_real_pg  # noqa: F401

pytestmark = requires_real_pg


def test_a_deleted_keys_chats_keep_naming_it() -> None:
    from app.core import api_user_scope
    from app.db import base, database

    key, sid = "k-" + uuid4().hex[:8], "pg-key-" + uuid4().hex
    database.create_api_user(key, "Key", "hash-" + key)
    database.set_user_credential_policy(key, "fal_api_key", "optional")
    database.create_session(sid, None, api_user_id=key)
    assert database.delete_api_user(key)
    assert not database.delete_api_user(key)
    assert database.get_api_user(key) is None
    assert api_user_scope.turn_api_user_id({}, "user", database.get_session(sid)) == key
    with base.get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) AS n FROM user_credential_policies WHERE api_user_id = %s", (key,))
        assert cursor.fetchone()["n"] == 0


def test_of_two_next_agents_at_once_one_is_kept(monkeypatch) -> None:
    """Two requests, each checked before either is queued."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from app.core import api_user_scope, turn_manager
    from app.db import database, turns

    key, sid = "k-" + uuid4().hex[:8], "pg-pick-" + uuid4().hex
    first, second, gone = (f"{name}-{uuid4().hex[:8]}" for name in ("first", "second", "gone"))
    for agent in (first, second, gone):
        database.create_profile(agent, agent, None, {"model": "opus"})
    database.create_api_user(key, "Key", "hash-" + key)
    database.create_session(sid, gone, api_user_id=key, is_worker=True)
    turns.enqueue_turn(sid, "user", prompt="waits", profile_id=gone, payload={"api_user_id": key})
    database.delete_profile(gone)
    checked, check = Barrier(2, timeout=20), api_user_scope.worker_agent_refusal

    def both_checked(row, named):
        refusal = check(row, named)
        checked.wait()
        return refusal

    monkeypatch.setattr(api_user_scope, "worker_agent_refusal", both_checked)

    def send(agent):
        try:
            return bool(turn_manager.submit(sid, "user", prompt=agent, profile_id=agent, no_kick=True,
                                            payload={"api_user_id": key}))
        except api_user_scope.WorkerRefused:
            return False

    with ThreadPoolExecutor(2) as pool:
        taken = dict(zip((first, second), pool.map(send, (first, second))))
    (kept,) = [agent for agent, sent in taken.items() if sent]
    assert database.get_session(sid)["profile_id"] == kept
    assert [(turn["prompt"], turn["profile_id"]) for turn in turns.get_queued_turns(sid)] == [("waits", kept), (kept, kept)]


def test_an_existing_database_gets_the_columns_and_keeps_its_keys() -> None:
    from app.db import base, database

    key = "k-" + uuid4().hex[:8]
    database.create_api_user(key, "Key", "hash-" + key)
    with base.get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("ALTER TABLE api_users DROP COLUMN removed_at")
        with pytest.raises(Exception, match="removed_at"):
            cursor.execute("SELECT removed_at FROM api_users")
        conn.rollback()
    with base.get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("ALTER TABLE api_users DROP COLUMN removed_at")
        cursor.execute("ALTER TABLE pending_wakeups DROP COLUMN overrides")
        cursor.execute("ALTER TABLE session_moves DROP COLUMN superseded_by")
    database.init_database()
    with base.get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT overrides FROM pending_wakeups")
        cursor.execute("SELECT superseded_by FROM session_moves")
    assert database.get_api_user(key)["is_active"]


@pytest.mark.parametrize("asked", [True, False], ids=["owner", "key"])
def test_a_message_supersedes_only_its_own_requesters_timers(asked) -> None:
    """Set here and moved here, each with all the settings it was set with."""
    import json

    from app.db import base, database, turns, wakeups
    from app.network import handoff

    key, sid = "k-" + uuid4().hex[:8], "pg-key-" + uuid4().hex
    database.create_api_user(key, "Key", "hash-" + key)
    database.create_session(sid, None, api_user_id=key)
    settings = {"model": "sonnet", "system_prompt_append": "MINE"}
    owner = {"user_id": "admin"}
    timers = {who: wakeups.create_wakeup(id=f"{sid}-{who}", session_id=sid, prompt="later", fire_at=9e9, owner_asked=who,
                                         overrides=settings) for who in (True, False)}
    turns.enqueue_turn(sid, "user", prompt="newer", payload={**(owner if asked else {}), "api_user_id": key,
                                                             "person_input": True})
    assert {who: wakeups.superseded_by_person(row["id"]) for who, row in timers.items()} == {asked: True, not asked: False}
    moved = handoff._session_wakes(sid)
    wakeups.delete_session_wakeups(sid)
    handoff._stage_wakes(sid, "source", {"token": sid, "wakes": moved}, None)
    wakeups.pop_session_wakeups(sid, asked=asked)
    with base.get_db() as conn:
        cursor = base.get_cursor(conn)
        cursor.execute("SELECT wakes, superseded FROM handoff_wakes WHERE token = %s", (sid,))
        staged = cursor.fetchone()
        (left,) = base.parse_jsonb(staged["wakes"])
        assert (left["owner_asked"], staged["superseded"]) == (not asked, False)
        handoff._publish_wake(cursor, sid, json.loads(json.dumps(left)))
    (row,) = wakeups.get_session_wakeups(sid)
    assert (row["owner_asked"], wakeups.run_settings(row)) == (not asked, settings)
