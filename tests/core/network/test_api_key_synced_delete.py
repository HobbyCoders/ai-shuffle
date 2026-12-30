"""A key deleted on one worker is a deleted key on the others, and keeps its chats.

Both workers run the real scan, exchange and apply. An older worker deletes the
row itself and knows no ``removed_at``.
"""
import dataclasses

import pytest

from app.core import api_user_scope
from app.db import database
from app.db.base import get_db
from app.network import engine, policy
from tests.core.network.harness import converge, join


@pytest.fixture
def pair(workers):
    a, b = workers("worker-a"), workers("worker-b")
    with a.active():
        engine.create_network("Home", device_name="Worker A")
    join(a, b)
    with a.active():
        database.create_api_user("key-1", "Key", "hash-1", profile_ids=["default"])
        engine.scan_all()
    converge([a, b])
    for worker in (a, b):
        with worker.active():
            assert database.get_api_user("key-1")["profile_ids"] == ["default"]
            database.create_session(f"chat-{worker.name}", "default", api_user_id="key-1")
    return a, b


def _assert_removed(worker):
    with worker.active():
        assert database.get_api_user("key-1") is None
        row = database.get_api_user("key-1", include_removed=True)
        assert row["removed_at"] and not row["is_active"] and row["api_key_hash"] == "removed:key-1"
        assert not row["profile_ids"]
        chat = database.get_session(f"chat-{worker.name}")
        assert api_user_scope.turn_api_user_id({}, "user", chat) == "key-1"


def test_a_deleted_key_reaches_the_other_worker(pair):
    a, b = pair
    with a.active():
        database.delete_api_user("key-1")
        engine.scan_all()
    converge([a, b])
    _assert_removed(a)
    _assert_removed(b)


def test_a_row_an_older_worker_deleted_stays_as_a_removed_key(pair):
    a, b = pair
    with a.active():
        a.sql("UPDATE sessions SET api_user_id = NULL")
        a.sql("DELETE FROM api_user_profiles")
        a.sql("DELETE FROM api_users")
        engine.scan_all()
    converge([a, b])
    _assert_removed(b)


def test_an_older_workers_record_does_not_bring_a_deleted_key_back(pair):
    a, b = pair
    with b.active():
        database.delete_api_user("key-1")
        coll = policy.COLLECTIONS["api_users"]
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM api_users WHERE id = %s", ("key-1",))
            record = engine.serialize_row(coll, dict(cursor.fetchone()), cursor=cursor)
            assert record.pop("removed_at")
            record["is_active"] = True
            engine.materialize(cursor, coll, "key-1", record)
        assert database.get_api_user("key-1") is None
        assert "key-1" not in [user["id"] for user in database.get_all_api_users()]


def test_an_edit_made_elsewhere_does_not_undo_a_deletion(pair):
    a, b = pair
    with a.active():
        database.delete_api_user("key-1")
        engine.scan_all()
    with b.active():  # Before the deletion arrives, and scanned after it.
        database.update_api_user("key-1", name="Renamed")
        database.set_user_credential_policy("key-1", "fal_api_key", "optional")
        engine.scan_all()
    converge([a, b])
    for _ in range(3):
        for worker in (a, b):
            with worker.active():
                engine.scan_all()
        converge([a, b])
    for worker in (a, b):
        _assert_removed(worker)
        assert worker.sql("SELECT * FROM user_credential_policies WHERE api_user_id = 'key-1'") == []


def _connector_pair(pair):
    a, b = pair
    with a.active():
        database.create_connector("bot", "telegram", "Bot", {}, [], api_user_id="key-1", is_active=False)
        engine.scan_all()
    converge([a, b])
    return a, b


def _settle(*workers):
    """Rounds until nobody has anything left to say; fails if that never happens."""
    for _ in range(6):
        converge(list(workers))
        signed = 0
        for worker in workers:
            with worker.active():
                signed += engine.scan_all()
        if not signed:
            return
    raise AssertionError("the workers keep signing")


def test_a_deleted_key_leaves_its_connector_without_one(pair):
    a, b = _connector_pair(pair)
    with a.active():
        database.delete_api_user("key-1")
        database.update_connector("bot", name="Renamed")
        engine.scan_all()
    _settle(a, b)
    for worker in (a, b):
        with worker.active():
            row = database.get_connector("bot")
            assert (row["name"], row["api_user_id"]) == ("Renamed", None)


def test_a_connector_of_a_key_an_older_worker_deleted_settles(pair):
    a, b = _connector_pair(pair)
    with a.active():
        a.sql("DELETE FROM api_users")
        engine.scan_all()
    _settle(a, b)
    _assert_removed(b)
    for worker in (a, b):
        with worker.active():
            assert database.get_connector("bot")["api_user_id"] is None


@pytest.mark.parametrize("agent, held, sent, kept", [
    ("bypassPermissions", None, "default", "default"),
    ("bypassPermissions", "acceptEdits", "default", "default"),
    ("default", None, "bypassPermissions", None),
    ("default", None, "default", "default"),
    ("default", "acceptEdits", "bypassPermissions", "acceptEdits"),
])
def test_a_mode_an_older_worker_sends_never_loosens_the_owners(pair, monkeypatch, agent, held, sent, kept):
    """An older worker keeps one permission mode per chat and sends no other."""
    a, b = pair
    coll = policy.collection("sessions")
    old = dataclasses.replace(coll, fields=tuple(
        name for name in coll.fields if name not in ("owner_permission_mode", "owner_away_mode")))
    for worker in (a, b):
        with worker.active():
            database.update_profile("default", config={"model": "opus", "permission_mode": agent})

    def publish(mode):
        with monkeypatch.context() as older:
            older.setitem(policy.COLLECTIONS, "sessions", old)
            with a.active():
                database.set_session_run_binding("chat-worker-a", permission_mode=mode)
                engine.scan_all()
        converge([a, b])

    publish("auto")
    b.sql(f"UPDATE sessions SET owner_permission_mode = {repr(held) if held else 'NULL'} WHERE id = 'chat-worker-a'")
    publish(sent)
    with b.active():
        row = database.get_session("chat-worker-a")
    assert (row["permission_mode"], row["owner_permission_mode"]) == (sent, kept)


def test_what_a_worker_of_the_key_is_started_with_reaches_the_other_worker(pair, monkeypatch):
    """So its picker names the agent that a message runs on, and the worker keeps it
    when it moves there. A worker too old to send it leaves the copy as it is."""
    a, b = pair
    launch = api_user_scope.launch_record("default", {"system_prompt_append": "ROLE", "tool_allowlist": ["Read"]})
    with a.active():
        database.create_session("helper-a", "default", api_user_id="key-1", parent_session_id="chat-worker-a",
                                is_worker=True, worker_launch=launch)
        engine.scan_all()
    converge([a, b])

    def held():
        with b.active():
            row = database.get_session("helper-a")
            return api_user_scope.worker_launch(row), api_user_scope.worker_run(row, {}, "other", {})
    assert held() == (launch, ("default", {"system_prompt_append": "ROLE", "tool_allowlist": ["Read"]}))

    coll = policy.collection("sessions")
    with monkeypatch.context() as older:
        older.setitem(policy.COLLECTIONS, "sessions", dataclasses.replace(
            coll, fields=tuple(name for name in coll.fields if name != "worker_launch")))
        with a.active():
            database.update_session("helper-a", title="renamed")
            engine.scan_all()
    converge([a, b])
    with b.active():
        assert database.get_session("helper-a")["title"] == "renamed"
    assert held()[0] == launch
