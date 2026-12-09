"""``GET/POST /api/v1/owner/agent``: owner-only, explicit creation, no legacy alias."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from pytest import MonkeyPatch

from app.api import auth, owner_services
from app.core import watch_placement
from app.core.config import settings
from app.db import database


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


def test_no_always_on_worker_is_a_conflict(client: Any, monkeypatch: MonkeyPatch) -> None:
    def unavailable(requested: str | None = None) -> str:
        raise ValueError("No always-on worker is available; explicitly choose worker_id")

    monkeypatch.setattr(watch_placement, "resolve", unavailable)
    response = client.post("/api/v1/owner/agent", json={})
    assert response.status_code == 409 and "always-on" in response.json()["detail"]
    assert client.post("/api/v1/owner/agent", json={"unknown": 1}).status_code == 422
