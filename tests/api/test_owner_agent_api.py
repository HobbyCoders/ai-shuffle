"""``GET/POST /api/v1/owner/agent``: owner-only, explicit creation, no legacy alias."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from pytest import MonkeyPatch

from app.api import auth, owner_services
from app.core import owner_agent, watch_placement
from app.core.config import settings
from app.db import database, owner_agents


class LocalListener:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        scope["shuffle.ingress"] = "local"
        await self.app(scope, receive, send)


@pytest.fixture
def client(monkeypatch: MonkeyPatch) -> Any:
    monkeypatch.setattr(settings, "instance_id", "agent-api-test")
    monkeypatch.setattr(settings, "shuffle_local_access", True)
    database.create_profile("owner-agent-profile", "Owner agent", "custom", {})
    database.set_system_setting(watch_placement.PREFERENCE, settings.effective_instance_id)
    app = FastAPI()
    app.include_router(owner_services.router)
    with TestClient(
        LocalListener(app), base_url="http://127.0.0.1:8000", client=("127.0.0.1", 43210),
        headers={"Origin": "http://127.0.0.1:8000"},
    ) as value:
        yield value


def test_get_is_null_until_post_creates_the_agent(client: Any) -> None:
    assert client.get("/api/v1/owner/agent").json() is None
    created = client.post("/api/v1/owner/agent")
    assert created.status_code == 200
    agent = created.json()
    assert agent["name"] == "Agent" and agent["conversation_session_id"]
    assert database.get_session(agent["conversation_session_id"])
    assert client.get("/api/v1/owner/agent").json()["id"] == agent["id"]
    assert client.post("/api/v1/owner/agent", json={}).json()["id"] == agent["id"]


def test_owner_only_csrf_and_no_assistant_alias(client: Any) -> None:
    database.create_api_user("foreign", "Limited user", auth.hash_api_key("limited-key"))
    key = {"Authorization": "Bearer limited-key"}
    assert client.get("/api/v1/owner/agent", headers=key).status_code == 403
    assert client.post("/api/v1/owner/agent", headers=key).status_code == 403
    refused = client.post("/api/v1/owner/agent", headers={"Origin": "https://example.com"})
    assert refused.status_code == 403
    assert client.get("/api/v1/owner/agent").json() is None
    assert client.get("/api/v1/assistant/agent").status_code == 404


def test_a_preview_cookie_may_create_the_agent_only_on_a_disposable_instance() -> None:
    from unittest.mock import patch

    from starlette.requests import Request

    from app.api.auth import _preview_may_change_dev_data
    from app.core.preview_access import mutation_allowed

    path = "/api/v1/owner/agent"
    request = Request({"type": "http", "method": "POST", "path": path, "headers": []})
    assert mutation_allowed(path, "POST")
    for disposable in (True, False):
        with patch("app.preview_run.disposable_preview_data", return_value=disposable):
            assert _preview_may_change_dev_data(request) == disposable


def test_the_agent_conversation_cannot_be_unpinned_moved_or_queued_to_move(
    client: Any,
) -> None:
    from app.api import sessions

    sid = client.post("/api/v1/owner/agent").json()["conversation_session_id"]
    app = FastAPI()
    app.include_router(sessions.router)
    with TestClient(
        LocalListener(app), base_url="http://127.0.0.1:8000", client=("127.0.0.1", 43210),
        headers={"Origin": "http://127.0.0.1:8000"},
    ) as chats:
        for path, body in (("adopt", {"follow": True}), ("adopt", {}),
                           ("move", {"target_instance_id": "dev_elsewhere"}),
                           ("handoff", {"target_instance_id": "dev_elsewhere"})):
            response = chats.post(f"/api/v1/sessions/{sid}/{path}", json=body)
            assert response.status_code == 409, (path, body, response.text)
            assert "agent's conversation" in response.json()["detail"]
    session = database.get_session(sid)
    assert session["instance_id"] == settings.effective_instance_id
    assert session["placement"]  # Still pinned.


@contextmanager
def chats_client() -> Iterator[TestClient]:
    from app.api import sessions

    app = FastAPI()
    app.include_router(sessions.router)
    with TestClient(
        LocalListener(app), base_url="http://127.0.0.1:8000", client=("127.0.0.1", 43210),
        headers={"Origin": "http://127.0.0.1:8000"},
    ) as chats:
        yield chats


def _agent_and_ordinary_chat(client: Any) -> tuple[str, str]:
    sid = client.post("/api/v1/owner/agent").json()["conversation_session_id"]
    other = f"ordinary-chat-{uuid.uuid4().hex[:8]}"
    database.create_session(other, database.get_session(sid)["profile_id"], title="Ordinary",
                            mode="chat", is_active=True)
    return sid, other


def test_the_agent_conversation_cannot_be_deleted_but_other_chats_can(client: Any) -> None:
    sid, other = _agent_and_ordinary_chat(client)
    with chats_client() as chats:
        refused = chats.delete(f"/api/v1/sessions/{sid}")
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"] == owner_agent.DELETE_REFUSAL
        assert database.get_session(sid)
        assert chats.delete(f"/api/v1/sessions/{other}").status_code == 204
    assert database.get_session(other) is None


def test_a_batch_delete_refuses_only_the_agent_conversation(client: Any) -> None:
    sid, other = _agent_and_ordinary_chat(client)
    with chats_client() as chats:
        result = chats.post("/api/v1/sessions/batch-delete", json={"session_ids": [sid, other]})
    assert result.status_code == 200, result.text
    body = result.json()
    assert (body["deleted_count"], body["total_requested"]) == (1, 2)
    assert body["errors"] == [f"Deletion failed for session {sid}: {owner_agent.DELETE_REFUSAL}"]
    assert database.get_session(sid) and database.get_session(other) is None


@pytest.mark.asyncio
async def test_a_peer_forwarded_delete_of_the_agent_conversation_is_refused(client: Any) -> None:
    """An older worker (or one whose directory copy has not synced) forwards the delete here."""
    from fastapi import HTTPException

    from app.api import sessions

    sid, other = _agent_and_ordinary_chat(client)
    with pytest.raises(HTTPException) as refused:
        await sessions.handle_delete({"session_id": sid}, "dev_older_peer")
    assert (refused.value.status_code, refused.value.detail) == (409, owner_agent.DELETE_REFUSAL)
    assert database.get_session(sid)
    response = await sessions.handle_delete({"session_id": other}, "dev_older_peer")
    assert response.status_code == 200
    assert database.get_session(other) is None


@pytest.mark.asyncio
async def test_a_peer_forwarded_settle_of_the_agent_conversation_is_refused(client: Any) -> None:
    """An older peer asks the execution owner ("session-active"), which writes through ``_write``."""
    from app.db import sessions as db_sessions
    from app.network import session_active

    sid, other = _agent_and_ordinary_chat(client)
    for body in ({"is_active": False}, {"is_active": True, "archived": True}):
        with pytest.raises(PermissionError, match="agent's conversation"):
            await session_active.handle({"session_id": sid, **body}, "dev_older_peer")
        row = database.get_session(sid)
        assert row["is_active"] and row["status"] != "archived", body
    # Activating it is never refused.
    with patch.object(session_active, "_write", wraps=session_active._write) as write:
        try:
            await session_active.handle({"session_id": sid, "is_active": True}, "dev_older_peer")
        except PermissionError as exc:  # Not networked here: no envelope to return.
            assert "not ready" in str(exc)
        write.assert_called_once()
    # The other writers refuse too, whichever entry reaches them.
    for write_one in (lambda: session_active.write_shared(sid, False),
                      lambda: session_active.write_shared_many([other, sid], False),
                      lambda: database.set_session_active(sid, False),
                      lambda: db_sessions.set_sessions_active([other, sid], False),
                      lambda: database.set_session_active(sid, True, archived=True)):
        with pytest.raises(PermissionError, match="agent's conversation"):
            write_one()
    assert database.get_session(sid)["is_active"] and database.get_session(other)["is_active"]


def test_a_set_aside_agent_conversation_is_an_ordinary_deletable_chat(client: Any) -> None:
    agent = client.post("/api/v1/owner/agent").json()
    sid = agent["conversation_session_id"]
    assert owner_agents.set_aside(agent["id"])
    with chats_client() as chats:
        assert chats.patch(f"/api/v1/sessions/{sid}/active",
                           json={"is_active": False}).status_code == 200
        assert chats.delete(f"/api/v1/sessions/{sid}").status_code == 204
    assert database.get_session(sid) is None


def test_the_agent_conversation_cannot_be_settled_snoozed_or_archived(client: Any) -> None:
    sid, other = _agent_and_ordinary_chat(client)
    later = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    with chats_client() as chats:
        for method, path, kwargs in (
            ("patch", "active", {"json": {"is_active": False}}),
            ("patch", "active", {"json": {"is_active": False, "snoozed_until": later}}),
            ("patch", "active", {"json": {"is_active": False, "archived": True}}),
            ("post", "archive", {}),
            ("patch", "", {"params": {"status": "archived"}}),
        ):
            url = f"/api/v1/sessions/{sid}/{path}".rstrip("/")
            refused = getattr(chats, method)(url, **kwargs)
            assert refused.status_code == 409, (path, kwargs, refused.text)
            assert refused.json()["detail"] == owner_agent.SETTLE_REFUSAL
            row = database.get_session(sid)
            assert row["is_active"] and not row.get("snoozed_until"), (path, kwargs)
        # Activating it is harmless and stays allowed; ordinary chats still settle.
        assert chats.patch(f"/api/v1/sessions/{sid}/active", json={"is_active": True}).status_code == 200
        assert chats.patch(f"/api/v1/sessions/{other}/active",
                           json={"is_active": False}).status_code == 200
    assert not database.get_session(other)["is_active"]


def test_the_legacy_archive_write_refuses_the_agent_conversation(client: Any) -> None:
    # S20: a direct caller of the legacy archive form meets the same rule.
    sid, other = _agent_and_ordinary_chat(client)
    with pytest.raises(PermissionError, match=owner_agent.SETTLE_REFUSAL):
        database.update_session(sid, status="archived")
    assert database.get_session(sid)["is_active"]
    database.update_session(sid, title="Still the agent's", status="active")  # Other writes pass.
    assert database.get_session(sid)["title"] == "Still the agent's"
    database.update_session(other, status="archived")
    assert not database.get_session(other)["is_active"]


@pytest.mark.asyncio
async def test_the_settle_tools_refuse_the_agent_conversation(client: Any) -> None:
    """Bypass peer eligibility to exercise the independent settle guard before a batched write."""
    from app.core import session_management

    sid, other = _agent_and_ordinary_chat(client)
    for action in ("settle", "archive"):
        with patch.object(session_management, "check", lambda *args, private: args[-1]), \
                patch.object(session_management.orchestration, "_caller", return_value={}), \
                patch.object(session_management.orchestration, "_owner", return_value="owner"):
            planned = session_management.plan("caller", action, "session_ids", [sid, other])
        assert [row["id"] for row in planned["targets"]] == [other], action
        assert planned["issues"] == [{"session_id": sid, "outcome": "refused",
                                      "reason": owner_agent.SETTLE_REFUSAL}], action
    with patch.object(session_management, "check", lambda *args, private: args[-1]), \
            patch.object(session_management.orchestration, "_caller", return_value={}), \
            patch.object(session_management.orchestration, "_owner", return_value="owner"):
        planned = session_management.plan("caller", "unsettle", "session_ids", [sid])
    assert not planned["issues"]


def test_no_always_on_worker_is_a_conflict(client: Any, monkeypatch: MonkeyPatch) -> None:
    def unavailable(requested: str | None = None) -> str:
        raise ValueError("No always-on worker is available; explicitly choose worker_id")

    monkeypatch.setattr(watch_placement, "resolve", unavailable)
    response = client.post("/api/v1/owner/agent", json={})
    assert response.status_code == 409 and "always-on" in response.json()["detail"]
    assert client.post("/api/v1/owner/agent", json={"unknown": 1}).status_code == 422


def test_delete_retires_the_agent_owner_only_and_the_start_entry_returns(client: Any) -> None:
    database.create_api_user("foreign", "Limited user", auth.hash_api_key("limited-key"))
    agent = client.post("/api/v1/owner/agent").json()
    key = {"Authorization": "Bearer limited-key"}
    assert client.delete("/api/v1/owner/agent", headers=key).status_code == 403
    assert client.delete("/api/v1/owner/agent", headers={"Origin": "https://example.com"}).status_code == 403
    assert client.get("/api/v1/owner/agent").json()["id"] == agent["id"]
    retired = client.delete("/api/v1/owner/agent")
    assert retired.status_code == 200 and retired.json() == {"retired": True}
    assert client.delete("/api/v1/owner/agent").json() == {"retired": False}
    assert client.get("/api/v1/owner/agent").json() is None
    with chats_client() as chats:
        sid = agent["conversation_session_id"]
        assert chats.patch(f"/api/v1/sessions/{sid}/active", json={"is_active": False}).status_code == 200
        assert chats.delete(f"/api/v1/sessions/{sid}").status_code == 204
    again = client.post("/api/v1/owner/agent").json()
    assert again["id"] != agent["id"] and again["conversation_session_id"] != agent["conversation_session_id"]


def test_a_preview_cookie_may_retire_the_agent_only_on_a_disposable_instance() -> None:
    from starlette.requests import Request

    from app.api.auth import _preview_may_change_dev_data
    from app.core.preview_access import mutation_allowed

    path = "/api/v1/owner/agent"
    request = Request({"type": "http", "method": "DELETE", "path": path, "headers": []})
    assert mutation_allowed(path, "DELETE")
    for disposable in (True, False):
        with patch("app.preview_run.disposable_preview_data", return_value=disposable):
            assert _preview_may_change_dev_data(request) == disposable


def test_patch_renames_the_agent_owner_only(client: Any) -> None:
    database.create_api_user("foreign", "Limited user", auth.hash_api_key("limited-key"))
    path = "/api/v1/owner/agent"
    missing = client.patch(path, json={"name": "Juno"})
    assert missing.status_code == 409 and "no agent to rename" in missing.json()["detail"]
    agent = client.post(path).json()
    key = {"Authorization": "Bearer limited-key"}
    assert client.patch(path, json={"name": "Juno"}, headers=key).status_code == 403
    assert client.patch(path, json={"name": "Juno"}, headers={"Origin": "https://example.com"}).status_code == 403
    for bad in ({"name": "  "}, {"name": "x" * 81}, {"name": "a\nb"}, {"name": None}, {}, {"name": "Juno", "id": "x"}):
        assert client.patch(path, json=bad).status_code == 422
    assert client.get(path).json()["name"] == "Agent"
    renamed = client.patch(path, json={"name": "  Juno "})
    assert renamed.status_code == 200 and renamed.json()["name"] == "Juno"
    assert client.get(path).json()["name"] == "Juno"
    assert database.get_session(agent["conversation_session_id"])["title"] == "Juno"


def test_a_preview_cookie_may_rename_the_agent_only_on_a_disposable_instance() -> None:
    from starlette.requests import Request

    from app.api.auth import _preview_may_change_dev_data
    from app.core.preview_access import mutation_allowed

    path = "/api/v1/owner/agent"
    request = Request({"type": "http", "method": "PATCH", "path": path, "headers": []})
    assert mutation_allowed(path, "PATCH")
    for disposable in (True, False):
        with patch("app.preview_run.disposable_preview_data", return_value=disposable):
            assert _preview_may_change_dev_data(request) == disposable
