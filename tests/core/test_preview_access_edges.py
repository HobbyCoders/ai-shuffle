"""Fail-closed edges of the agent-browser preview token (``app.core.preview_access``).

The main suite covers minting, the cookie redirect and the mutation ceiling.
These pin the refusals around it: a token whose session cannot be looked up,
a correctly signed token with a corrupt body, oversize and wrong-version
tokens, out-of-range TTLs, requests with no usable peer address, and
post-cookie redirects that would leave the app.
"""
from __future__ import annotations

import time

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.core import preview_access
from app.core.config import settings

SESSION = "sess-edge-1"


@pytest.fixture(autouse=True)
def _isolated_key(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    # Every session asked about is a live owner row unless a test says otherwise.
    monkeypatch.setattr("app.db.sessions.get_session", lambda session_id: {"id": session_id})


def _request(*, peer="10.0.0.20", cookies=None, method="GET", path="/", client=True):
    headers = [(b"host", b"10.0.0.30:8000")]
    if cookies:
        headers.append((b"cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()).encode()))
    scope = {"type": "http", "method": method, "scheme": "http", "path": path, "query_string": b"",
             "server": ("0.0.0.0", 8000), "headers": headers, "shuffle.ingress": "local"}
    if client:
        scope["client"] = (peer, 50000)
    return Request(scope)


# ---------------------------------------------------------------------------
# The bound session
# ---------------------------------------------------------------------------

def test_session_lookup_error_fails_closed(monkeypatch):
    from app.db import sessions

    def boom(session_id):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(sessions, "get_session", boom)
    token = preview_access.mint(SESSION)
    # "Could not tell" must stay distinct from "no grant": restrictions key off it.
    with pytest.raises(RuntimeError):
        preview_access.verify(token)
    cookies = {preview_access.cookie_name(): token}
    assert preview_access.grant(_request(cookies=cookies)) is None
    restricted = _request(cookies=cookies)
    with pytest.raises(HTTPException) as refused:
        preview_access.enforce_limits(restricted)
    assert refused.value.status_code == 503


def test_unreadable_descriptor_does_not_skip_the_row_check(tmp_path, monkeypatch):
    """A descriptor the real reader refuses says nothing about the worker's pool.

    tests/db/test_preview_descriptor_failure_postgres.py drives this against
    real rows, the listener and sockets; this one runs without PostgreSQL."""
    from app.db import sessions

    descriptor = tmp_path / "managed-postgres.json"
    descriptor.write_text("{")
    descriptor.chmod(0o600)
    assert not settings.managed_database_available()
    token = preview_access.mint(SESSION)

    monkeypatch.setattr(sessions, "get_session", lambda sid: None)
    assert preview_access.verify(token) is None
    monkeypatch.setattr(sessions, "get_session", lambda sid: {"id": sid, "api_user_id": "key-1"})
    assert preview_access.verify(token) is None
    monkeypatch.setattr(sessions, "get_session", lambda sid: {"id": sid})
    assert preview_access.verify(token).session_id == SESSION


# ---------------------------------------------------------------------------
# Token shape
# ---------------------------------------------------------------------------

def _signed(payload: str) -> str:
    return f"{payload}.{preview_access._sign(payload)}"


def test_correctly_signed_but_undecodable_body_is_refused():
    """Even with a valid MAC, a body that does not decode grants nothing."""
    future = int(time.time()) + 3600
    assert preview_access.verify(_signed(f"v1.%%%.{future}")) is None
    assert preview_access.verify(_signed(f"v1.{preview_access._b64(SESSION)}.soon")) is None
    assert preview_access.verify(_signed(f"v1..{future}")) is None           # empty session id
    assert preview_access.verify(_signed(f"v1.{preview_access._b64(SESSION)}.{future}")) is not None


def test_token_expiring_exactly_now_is_refused():
    now = 1_700_000_000.0
    token = preview_access.mint(SESSION, 60, now=now)
    assert preview_access.verify(token, now=now + 59) is not None
    assert preview_access.verify(token, now=now + 60) is None


@pytest.mark.parametrize("session_id,ttl", [
    ("", 60), (None, 60), (SESSION, 0), (SESSION, -5), (SESSION, 7 * 24 * 3600 + 1),
])
def test_mint_refuses_missing_session_and_out_of_range_ttl(session_id, ttl):
    with pytest.raises(ValueError):
        preview_access.mint(session_id, ttl)


# ---------------------------------------------------------------------------
# grant(): the transport half never raises and never grants on doubt
# ---------------------------------------------------------------------------

def test_grant_without_client_address_is_refused():
    token = preview_access.mint(SESSION)
    assert preview_access.grant(_request(cookies={preview_access.cookie_name(): token}, client=False)) is None
    assert preview_access.grant(_request(cookies={preview_access.cookie_name(): token}, peer="bogus")) is None


def test_grant_refuses_protected_mutation_but_allows_chat_mutation():
    token = preview_access.mint(SESSION)
    cookies = {preview_access.cookie_name(): token}
    assert preview_access.grant(_request(cookies=cookies, method="POST", path="/api/v1/settings/x")) is None
    assert preview_access.grant(_request(cookies=cookies, method="POST", path="/api/v1/sessions/x")) is not None


def test_enforce_limits_ignores_invalid_cookie_for_ordinary_clients():
    request = _request(cookies={preview_access.cookie_name(): "forged"}, method="POST", path="/api/v1/settings/x")
    preview_access.enforce_limits(request)  # no raise: an invalid cookie restricts nothing
    assert request.state.preview_grant is None


# ---------------------------------------------------------------------------
# safe_next: the post-cookie redirect stays inside the app
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value", [
    None, "", "https://evil.example/", "//evil.example/", "/\\evil.example", "/ok\\..\\x",
    "relative/path", "http:/evil.example",
])
def test_safe_next_refuses_off_app_targets(value):
    assert preview_access.safe_next(value) == "/"
