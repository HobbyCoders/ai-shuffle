"""``GET /api/v1/owner/agent/actions`` and ``POST .../actions/{id}/decide`` (#2261 A5)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pytest import MonkeyPatch

from app.api import auth, owner_services
from app.core import agent_actions
from app.db import agent_actions as store
from app.db import database
from tests.api.test_owner_agent_api import LocalListener, client as client
from tests.core.test_agent_actions import KIND, MAIL, PROVIDER, FakeMail

URL = "/api/v1/owner/agent/actions"


@pytest.fixture
def mail(monkeypatch: MonkeyPatch) -> Iterator[FakeMail]:
    fake = FakeMail()
    monkeypatch.setattr(agent_actions, "EXECUTORS", {(KIND, PROVIDER): fake})
    monkeypatch.setattr(agent_actions, "_RESOLVERS", {})
    yield fake


async def _prepared(client: TestClient, key: str = "turn-1:tool-1") -> dict[str, Any]:
    agent = client.post("/api/v1/owner/agent").json()
    return await agent_actions.prepare(agent["id"], KIND, dict(MAIL), summary="Reply to Dana",
                                       why=None, idem_key=key)


async def test_list_and_decide_from_the_app(client: TestClient, mail: FakeMail) -> None:
    assert client.get(URL).json() == {"agent_id": None, "actions": [], "remote": False}
    action = await _prepared(client)
    listed = client.get(URL).json()
    assert listed["remote"] is False and listed["agent_id"] == action["agent_id"]
    assert [row["id"] for row in listed["actions"]] == [action["id"]]
    row = listed["actions"][0]
    assert row["card"] == {"type": "mail", **MAIL} and row["payload_hash"] == action["payload_hash"]
    assert {"idem_key", "attempt_token", "decided_request_id"}.isdisjoint(row)
    assert client.get(URL, params={"ids": action["id"]}).json()["actions"][0]["id"] == action["id"]
    assert client.get(URL, params={"ids": "other"}).json()["actions"] == []

    stale = client.post(f"{URL}/{action['id']}/decide", json={"decision": "approve", "expected_hash": "0" * 64})
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "needs_card"
    assert stale.json()["detail"]["action"]["id"] == action["id"]

    body = {"decision": "approve", "expected_hash": action["payload_hash"], "request_id": "card-1"}
    decided = client.post(f"{URL}/{action['id']}/decide", json=body)
    assert decided.status_code == 200, decided.text
    assert decided.json()["already"] is False and decided.json()["action"]["status"] == "approved"
    again = client.post(f"{URL}/{action['id']}/decide", json=body)
    assert again.status_code == 200 and again.json()["already"] is True
    other = client.post(f"{URL}/{action['id']}/decide",
                        json={"decision": "skip", "expected_hash": action["payload_hash"]})
    assert other.status_code == 409 and other.json()["detail"]["code"] == "already_decided"
    assert other.json()["detail"]["message"].startswith("Already approved at ")
    assert store.get(action["id"])["decided_via"] == "app"
    assert client.get(URL, params={"state": "needs_owner"}).json()["actions"] == []


async def test_decide_requires_the_hash_and_refuses_unknown_ids(client: TestClient, mail: FakeMail) -> None:
    action = await _prepared(client)
    path = f"{URL}/{action['id']}/decide"
    assert client.post(path, json={"decision": "approve"}).status_code == 422
    assert client.post(path, json={"decision": "approve", "expected_hash": "short"}).status_code == 422
    assert client.post(path, json={"decision": "send", "expected_hash": action["payload_hash"]}).status_code == 422
    assert client.post(path, json={"decision": "approve", "expected_hash": action["payload_hash"],
                                   "via": "rule"}).status_code == 422  # The app decides as the app.
    missing = client.post(f"{URL}/missing/decide", json={"decision": "approve", "expected_hash": "a" * 64})
    assert missing.status_code == 404 and missing.json()["detail"]["code"] == "not_found"
    assert client.get(URL, params={"state": "everything"}).status_code == 422
    assert store.get(action["id"])["status"] == "waiting"


async def test_an_edit_over_the_size_limit_is_refused_not_a_server_error(
    client: TestClient, mail: FakeMail,
) -> None:
    action = await _prepared(client)
    big = {**MAIL, "body": "x" * (agent_actions.MAX_PAYLOAD_BYTES + 1)}
    refused = client.post(f"{URL}/{action['id']}/decide", json={
        "decision": "approve", "expected_hash": action["payload_hash"], "edited_payload": big})
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["code"] == "refused" and "too large" in refused.json()["detail"]["message"]
    assert store.get(action["id"])["status"] == "waiting"


async def test_the_unsure_card_settles_or_sends_again(client: TestClient, mail: FakeMail) -> None:
    from app.db.base import get_db

    first = await _prepared(client)
    second = await _prepared(client, key="turn-2:tool-1")
    with get_db() as conn:
        conn.cursor().execute(
            "UPDATE agent_actions SET status='unsure',decision='approve',decided_via='app',decided_at=NOW() "
            "WHERE id IN (%s,%s)", (first["id"], second["id"]))
    went = client.post(f"{URL}/{first['id']}/decide",
                       json={"decision": "done", "expected_hash": first["payload_hash"]})
    assert went.status_code == 200 and went.json()["action"]["status"] == "done"
    resend = {"decision": "send_again", "expected_hash": second["payload_hash"]}
    # The first value (#2277) is refused like any unknown decision, with or without a count.
    for extra in ({}, {"expected_attempts": 0}):
        first_value = client.post(f"{URL}/{second['id']}/decide",
                                  json={**resend, "decision": "resend", "request_id": "c-old", **extra})
        assert first_value.status_code == 422 and "send_again" in first_value.text, first_value.text
    for count in (None, "0", 0.5, -1, True):  # Required for a resend, and a whole number.
        body = {**resend, "request_id": "c-0"} | ({} if count is None else {"expected_attempts": count})
        odd = client.post(f"{URL}/{second['id']}/decide", json=body)
        assert odd.status_code == 422 and "expected_attempts" in odd.text, (count, odd.text)
    stale = client.post(f"{URL}/{second['id']}/decide", json={**resend, "request_id": "c-9", "expected_attempts": 1})
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "needs_card"
    assert stale.json()["detail"]["action"]["attempts"] == 0 and store.get(second["id"])["status"] == "unsure"
    await agent_actions.run_once()
    assert mail.sent == []  # The stale card sent nothing.
    again = client.post(f"{URL}/{second['id']}/decide", json={**resend, "request_id": "c-1", "expected_attempts": 0})
    assert again.status_code == 200 and again.json()["action"]["status"] == "approved"
    assert again.json()["already"] is False
    repeat = client.post(f"{URL}/{second['id']}/decide", json={**resend, "request_id": "c-1", "expected_attempts": 0})
    assert repeat.status_code == 200 and repeat.json()["already"] is True
    assert client.get(URL, params={"state": "needs_owner"}).json()["actions"] == []
    await agent_actions.run_once()
    assert [sent[0] for sent in mail.sent] == [second["id"]]  # Sent once.
    waiting = await _prepared(client, key="turn-3:tool-1")
    refused = client.post(f"{URL}/{waiting['id']}/decide", json={
        "decision": "send_again", "expected_hash": waiting["payload_hash"], "request_id": "c-2",
        "expected_attempts": 0})
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "refused"
    no_id = client.post(f"{URL}/{second['id']}/decide", json={**resend, "expected_attempts": 0})
    assert no_id.status_code == 422 and "request_id" in no_id.text


async def test_owner_only_and_same_origin(client: TestClient, mail: FakeMail) -> None:
    action = await _prepared(client)
    database.create_api_user("connector-user", "Telegram connector", auth.hash_api_key("connector-key"))
    key = {"Authorization": "Bearer connector-key"}
    body = {"decision": "approve", "expected_hash": action["payload_hash"]}
    assert client.get(URL, headers=key).status_code == 403
    assert client.post(f"{URL}/{action['id']}/decide", json=body, headers=key).status_code == 403
    cross = client.post(f"{URL}/{action['id']}/decide", json=body, headers={"Origin": "https://example.com"})
    assert cross.status_code == 403
    assert store.get(action["id"])["status"] == "waiting"


@pytest.mark.parametrize(("owner_admin", "status"), [(True, 200), (False, 403)])
async def test_the_owners_phone_passes_and_another_paired_device_does_not(
    client: TestClient, mail: FakeMail, monkeypatch: MonkeyPatch, owner_admin: bool, status: int,
) -> None:
    """The phone signs in as a paired client whose account owns this install."""
    action = await _prepared(client)
    phone = {"id": "paired-phone", "account_owner_admin": owner_admin}
    monkeypatch.setattr(auth, "get_paired_client_from_token",
                        lambda token, **_: phone if token == "phone-key" else None)
    monkeypatch.setattr(auth.owner_auth, "local_access", lambda *a: False)
    app = FastAPI()
    app.include_router(owner_services.router)
    with TestClient(LocalListener(app), base_url="https://worker.example.com",
                    client=("203.0.113.9", 50000)) as remote:
        headers = {"Authorization": "Bearer phone-key"}
        assert remote.get(URL, headers=headers).status_code == status
        decided = remote.post(f"{URL}/{action['id']}/decide", headers=headers,
                              json={"decision": "approve", "expected_hash": action["payload_hash"]})
        assert decided.status_code == status, decided.text
        assert remote.get(URL).status_code == 403  # No credential at all.
    assert store.get(action["id"])["status"] == ("approved" if owner_admin else "waiting")


def test_a_preview_cookie_may_decide_only_on_a_disposable_instance() -> None:
    """The dev loop's only way in is the preview cookie; an installed worker's stays read-only."""
    from unittest.mock import patch

    from starlette.requests import Request

    from app.core.preview_access import mutation_allowed

    path = "/api/v1/owner/agent/actions/a1/decide"
    request = Request({"type": "http", "method": "POST", "path": path, "headers": []})
    assert mutation_allowed(path, "POST")
    for disposable in (True, False):
        with patch("app.preview_run.disposable_preview_data", return_value=disposable):
            assert auth._preview_may_change_dev_data(request) == disposable
    other = Request({"type": "http", "method": "POST", "path": path + "/x", "headers": []})
    with patch("app.preview_run.disposable_preview_data", return_value=True):
        assert not auth._preview_may_change_dev_data(other)
