"""Breadcrumb identity is opt-in metadata, never a transcript projection."""

from unittest.mock import Mock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.api.auth import require_auth
from app.api.sessions import router
from app.db import database


@pytest.fixture
def metadata_client():
    app = FastAPI()
    app.include_router(router)

    async def auth(request: Request):
        # Exercise the real route's ownership/scope checks, without ingress auth.
        if caller := request.headers.get("test-api-user"):
            request.state.api_user = {"id": caller}
        if request.headers.get("test-paired-client"):
            request.state.paired_client = {"id": "other-controller"}
        return "test-token"

    app.dependency_overrides[require_auth] = auth
    with TestClient(app) as client:
        yield client


def _live(client, sid, *, owner_fields=True, **kwargs):
    return client.get(f"/api/v1/sessions/{sid}/live", params={
        "include_messages": "false", "owner_fields": str(owner_fields).lower(),
    }, **kwargs)


@pytest.mark.parametrize("title", [None, "", "A named chat"])
@pytest.mark.parametrize("relation", ["root", "fork", "hidden-child"])
def test_breadcrumb_identity_contract(metadata_client, title, relation):
    parent = None
    if relation != "root":
        parent = "parent"
        database.create_session(parent, "default", title="Parent")
    database.create_session(
        "identity", "default", title=title, parent_session_id=parent,
        hidden=relation == "hidden-child", is_worker=relation == "hidden-child",
        fork_point_message_index=2 if relation == "fork" else None,
    )

    response = _live(metadata_client, "identity")
    assert response.status_code == 200, response.text
    body = response.json()
    meta = body["session_meta"]
    assert {key: meta[key] for key in ("id", "title", "hidden", "parent_session_id")} == {
        "id": "identity", "title": title,
        "hidden": relation == "hidden-child", "parent_session_id": parent,
    }
    assert isinstance(meta["hidden"], bool)
    # Additive: existing lifecycle/transcript envelope and owner fields remain.
    assert body["session_id"] == "identity"
    assert body["messages"] == []
    assert body["message_pagination"]["total"] == 0
    assert isinstance(meta["is_remote"], bool)
    assert "device_name" in meta


def test_identity_opt_in_preserves_existing_title(metadata_client):
    database.create_session("plain", "default", title=None)
    meta = _live(metadata_client, "plain", owner_fields=False).json()["session_meta"]
    assert meta["title"] is None
    for key in ("id", "hidden", "parent_session_id", "is_remote", "device_name"):
        assert key not in meta


@pytest.mark.parametrize("include_messages", ["false", "true"])
def test_other_api_user_cannot_read_identity(metadata_client, include_messages):
    database.create_session("private", "default", title="Private", hidden=True)
    response = metadata_client.get(
        "/api/v1/sessions/private/live",
        params={"include_messages": include_messages, "owner_fields": "true"},
        headers={"test-api-user": "not-the-owner"},
    )
    assert response.status_code == 403
    assert "session_meta" not in response.json()
    assert "Private" not in response.text


@pytest.mark.parametrize("worker", [False, True])
def test_api_user_can_read_own_identity_but_not_anothers(metadata_client, worker):
    database.create_api_user("key-owner", "Test caller", "not-a-real-key-hash")
    database.create_session("owned", "default", api_user_id="key-owner")
    sid = "owned"
    if worker:
        sid = "owned-child"
        database.create_session(sid, "default", parent_session_id="owned", is_worker=True, hidden=True)
    response = _live(metadata_client, sid, headers={"test-api-user": "key-owner"})
    assert response.status_code == 200, response.text
    assert response.json()["session_meta"]["id"] == sid
    denied = _live(metadata_client, sid, headers={"test-api-user": "different-user"})
    assert denied.status_code == 403
    assert "session_meta" not in denied.json()


def test_paired_controller_cannot_bypass_transcript_gate(metadata_client, monkeypatch):
    database.create_session("private", "default", title="Private", hidden=True)
    denied = Mock(return_value=False)
    monkeypatch.setattr("app.core.artifact_access.paired_client_may_read", denied)
    response = _live(metadata_client, "private", headers={"test-paired-client": "1"})
    assert response.status_code == 403
    assert "session_meta" not in response.json()
    denied.assert_called_once()


@pytest.mark.parametrize("task_status,parked_kind", [
    (None, None), ("running", None), ("completed", None),
    (None, "monitor"), ("running", "monitor"),
])
def test_metadata_task_presence_matches_detail(metadata_client, task_status, parked_kind):
    from app.db.background_tasks import upsert_background_task

    database.create_session("tasks", "default")
    database.set_session_parked_task_kind("tasks", parked_kind)
    if task_status:
        # Real task persistence, also used for a task mirrored from a peer.
        upsert_background_task({
            "task_id": "work", "session_id": "tasks", "kind": "shell",
            "status": task_status, "title": "Background work",
        })
    body = _live(metadata_client, "tasks", owner_fields=False).json()
    detail = metadata_client.get("/api/v1/sessions/tasks?message_limit=1").json()
    assert body["has_running_tasks"] is (task_status == "running")
    assert body["has_running_tasks"] == detail["has_running_tasks"]
    assert body["parked_task_kind"] == detail["parked_task_kind"] == parked_kind
