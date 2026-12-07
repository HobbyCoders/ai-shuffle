"""``GET /auth/status`` keeps its database and settings reads off the event loop.

The UI polls this route; a slow PostgreSQL read run inline would stall every
other request and stream on the worker for as long as it waits.
"""
import asyncio
import threading

import httpx
import pytest

from app.api import auth
from app.core import cluster, owner_auth
from app.db import database, mobile_hub
from tests.api.test_managed_owner_admin import owner_app  # noqa: F401 (fixture)

CLI = {"installed": True, "signed_in": False}
GATE = {"ready": False, "reason": None, "mode": None, "claude_credential_ready": False,
        "license_allows_runs": True, "startup_state": None, "any_provider_ready": False,
        "ready_providers": []}


@pytest.fixture
def reads(monkeypatch, owner_app):  # noqa: F811
    """Each stubbed read records the thread it ran on; every hub binding read
    blocks until a coroutine on the loop has run while it waits. Other reads
    (the preference identity) may read the binding too, so the thread map
    keeps the last caller."""
    loop_thread = threading.get_ident()
    threads = {}
    started, progressed = threading.Event(), threading.Event()

    def record(name, value):
        def read(*args, **kwargs):
            threads[name] = threading.get_ident()
            return value
        return read

    def binding():
        threads["binding"] = threading.get_ident()
        progressed.clear()
        started.set()
        # Inline on the loop, the coroutine that sets this can never run.
        assert progressed.wait(5), "the hub binding read blocked the event loop"

    async def summary(force=False):
        return dict(CLI)

    monkeypatch.setattr(auth, "claude_cli_summary", summary)
    monkeypatch.setattr(auth, "_agent_gate_safe", lambda cli: dict(GATE))
    monkeypatch.setattr(mobile_hub, "get_binding", binding)
    monkeypatch.setattr(auth.auth_service, "is_setup_required", record("setup", False))
    monkeypatch.setattr(auth.auth_service, "is_onboarding_complete", record("onboarding", True))
    monkeypatch.setattr(auth.auth_service, "get_admin_username", record("username", "owner"))
    monkeypatch.setattr(database, "count_configured_model_providers", record("providers", 0))
    monkeypatch.setattr(owner_auth, "owner_session", record("owner_session", True))
    monkeypatch.setattr(owner_auth, "local_session", record("local_session", None))
    monkeypatch.setattr(cluster, "observe_local_advertise_url", lambda request: None)
    return loop_thread, threads, (started, progressed)


async def _status(app, events, **kwargs):
    """The status response, with another coroutine on the loop that must get
    to run while the hub binding read is waiting."""
    started, progressed = events
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        request = asyncio.ensure_future(client.get("/api/v1/auth/status", **kwargs))
        while not request.done():
            if started.is_set():
                started.clear()
                progressed.set()
            await asyncio.sleep(0.005)
        return request.result()


async def test_cookie_owner_status_reads_run_off_the_loop(owner_app, reads):  # noqa: F811
    loop_thread, threads, progressed = reads

    response = await _status(owner_app, progressed, cookies={"session": "shr_owner"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["authenticated"] is True and body["is_admin"] is True
    assert body["username"] == "owner"
    assert body["owner_linked"] is False
    assert body["setup_required"] is False and body["onboarding_complete"] is True
    assert body["has_any_credential"] is False
    assert set(threads) == {"owner_session", "username", "binding", "setup", "onboarding", "providers"}
    assert loop_thread not in threads.values()


async def test_bearer_owner_username_read_runs_off_the_loop(owner_app, reads):  # noqa: F811
    loop_thread, threads, progressed = reads

    response = await _status(owner_app, progressed, headers={"Authorization": "Bearer shr_owner"})

    assert response.status_code == 200, response.text
    assert response.json()["username"] == "owner"
    assert {"owner_session", "username"} <= set(threads)
    assert loop_thread not in threads.values()


async def test_local_owner_retired_cookie_lookup_runs_off_the_loop(owner_app, reads, monkeypatch):  # noqa: F811
    loop_thread, threads, progressed = reads
    monkeypatch.setattr(owner_auth, "owner_session", lambda request, token: False)
    monkeypatch.setattr(owner_auth, "local_access", lambda request: True)

    response = await _status(owner_app, progressed, cookies={"session": "shr_retired"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["local_access"] is True and body["username"] == "Local owner"
    # The retired cookie is still cleared, from a lookup made off the loop.
    assert 'session=""' in response.headers.get("set-cookie", "")
    assert "local_session" in threads
    assert loop_thread not in threads.values()


async def test_provider_count_is_skipped_when_the_gate_already_has_a_credential(
        owner_app, reads, monkeypatch):  # noqa: F811
    _, threads, progressed = reads
    monkeypatch.setattr(auth, "_agent_gate_safe", lambda cli: {**GATE, "any_provider_ready": True})

    response = await _status(owner_app, progressed)

    assert response.status_code == 200, response.text
    assert response.json()["has_any_credential"] is True
    assert "providers" not in threads
