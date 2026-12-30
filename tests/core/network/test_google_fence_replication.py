"""The Google fence's fact rides the owner's session row to paired workers.

A copy made there ("Fork here") carries the conversation's text, so it is
fenced too; and no record without the fact clears a stored one.
"""
import asyncio
import dataclasses

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import network as network_api
from app.api.auth import require_admin, require_auth
from app.core import background_permissions as ap
from app.core.google_workspace import fence
from app.db import database
from app.network import engine, policy
from tests.core.network.harness import converge, exchange, join
from tests.core.network.test_control import _new_session

# The sessions collection exactly as a build from before the fact travelled.
_CURRENT = policy.collection("sessions")
OLD = dataclasses.replace(
    _CURRENT, fields=tuple(f for f in _CURRENT.fields if f != "google_data_at"),
    late_fields=tuple(f for f in _CURRENT.late_fields if f != "google_data_at"), local_fields=(*_CURRENT.local_fields, "google_data_at"))


def _pair(workers):
    a, b = workers("owner"), workers("mirror")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    _new_session(a, "s1", "Mail chat")
    converge([a, b])
    return a, b


def _fact(worker, sid):
    with worker.active():
        return database.get_session(sid)["google_data_at"]


def test_the_owners_fact_reaches_the_mirror_and_an_older_row_leaves_it(workers, monkeypatch):
    from app.network import transport

    a, b = _pair(workers)
    assert _fact(b, "s1") is None
    wakes = []
    monkeypatch.setattr(transport, "request_scan", lambda *args, **kw: wakes.append((args, kw)))
    with a.active():
        fence.mark("s1")
        assert wakes == [((["sessions"],), {"session_ids": ["s1"], "owned_only": True})]
        engine.scan_all()  # the publish pass that wake starts
    converge([a, b])
    assert _fact(b, "s1") is not None
    # An owner on an older build publishes the row without the field.
    monkeypatch.setitem(policy.COLLECTIONS, "sessions", OLD)
    with a.active():
        database.update_session("s1", title="Renamed by an older owner")
        engine.scan_all()
    monkeypatch.setitem(policy.COLLECTIONS, "sessions", _CURRENT)
    result = exchange(a, b)
    assert not result.rejected and not result.retry
    with b.active():
        row = database.get_session("s1")
    assert row["title"] == "Renamed by an older owner" and row["google_data_at"] is not None


def test_an_older_peer_accepts_a_row_that_carries_the_fact(workers, monkeypatch):
    a, b = _pair(workers)
    with a.active():
        fence.mark("s1")
        database.update_session("s1", title="Read the mail")
        engine.scan_all()
    monkeypatch.setitem(policy.COLLECTIONS, "sessions", OLD)
    result = exchange(a, b)
    assert not result.rejected and not result.retry
    with b.active():
        assert database.get_session("s1")["title"] == "Read the mail"


def test_a_row_without_the_fact_keeps_the_hash_an_older_build_stored():
    row = {name: None for name in _CURRENT.fields}
    row.update(id="s1", title="t", created_at="2026-01-01T00:00:00+00:00")
    plain = engine.serialize_row(_CURRENT, dict(row))
    assert engine.content_hash(_CURRENT, plain) == engine.content_hash(OLD, engine.serialize_row(OLD, dict(row)))


def test_fork_to_this_worker_on_a_fenced_mirror_is_refused_before_the_owner_forks(workers, monkeypatch):
    from app.api.sessions_fork import fork_router
    from app.network import control

    a, b = _pair(workers)
    with a.active():
        fence.mark("s1")
        engine.scan_all()
    converge([a, b])
    asked = []

    async def owner_call(*args, **kwargs):
        asked.append(args)
        raise AssertionError("the owner was asked to fork")

    monkeypatch.setattr(control, "call", owner_call)
    with b.active():
        app = FastAPI()
        app.include_router(fork_router)
        app.dependency_overrides[require_auth] = lambda: "admin"
        before = len(database.get_sessions())
        resp = TestClient(app).post("/s1/fork", json={"target_instance_id": b.device_id})
        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"] == f"{fence.MOVE_REFUSAL} Nothing was forked."
        assert len(database.get_sessions()) == before and asked == []


def test_fork_here_on_the_mirror_is_fenced(workers):
    a, b = _pair(workers)
    with a.active():
        fence.mark("s1")
        engine.scan_all()  # the publish pass mark() wakes
    converge([a, b])
    _new_session(b, "s2", "Plain chat")
    with b.active():
        app = FastAPI()
        app.include_router(network_api.router)
        app.dependency_overrides[require_admin] = lambda: "admin"
        app.dependency_overrides[require_auth] = lambda: "admin"
        forked = TestClient(app).post("/api/v1/network/sessions/s1/fork-here")
        assert forked.status_code == 201, forked.text
        new_id = forked.json()["session_id"]
        assert fence.held(new_id)
        assert asyncio.run(ap.google_fence_asks("WebSearch", {"query": "the thread"}, new_id))
        # Unfenced chats fork as before.
        plain = TestClient(app).post("/api/v1/network/sessions/s2/fork-here").json()["session_id"]
        assert not fence.held(plain)
