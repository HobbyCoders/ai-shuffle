import json
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import connector_oauth as oauth
from app.api.auth import require_admin
from app.core import connector_packages as packages
from app.core.connector_service import decrypt_config
from app.db import database


@pytest.fixture
def client(monkeypatch):
    for key in ("SHUFFLE_GOOGLE_CLIENT_ID", "SHUFFLE_GOOGLE_CLIENT_SECRET", "SHUFFLE_GOOGLE_REDIRECT_URI"):
        monkeypatch.delenv(key, raising=False)
    app = FastAPI()
    app.include_router(oauth.router, prefix="/api/v1/connectors")
    app.dependency_overrides[require_admin] = lambda: "test-admin"
    oauth._pending.clear()
    oauth._results.clear()
    from cryptography.fernet import Fernet
    monkeypatch.setattr(oauth.encryption, "_encryption_key", Fernet.generate_key())
    monkeypatch.setattr(packages, "require_installed", lambda kind: packages.package_id(kind))
    with TestClient(app, base_url="http://localhost") as client:
        yield client
    oauth._pending.clear()


def configure(client):
    result = client.put("/api/v1/connectors/oauth/google/app", json={
        "client_id": "test.apps.googleusercontent.com", "client_secret": "private-client-secret",
        "redirect_uri": "http://localhost" + oauth.CALLBACK})
    assert result.status_code == 200, result.text


def start(client, **data):
    configure(client)
    response = client.post("/api/v1/connectors/oauth/google/start", json=data)
    assert response.status_code == 200, response.text
    return response.json()


def test_admin_settings_encrypt_secret_and_status_never_returns_it(client):
    configure(client)
    raw = database.get_system_setting(oauth.SETTING)
    assert "private-client-secret" not in raw
    assert oauth.app_config()["client_secret"] == "private-client-secret"
    result = client.get("/api/v1/connectors/oauth/google/status").json()
    assert result["configured"]
    assert "client_secret" not in result


def test_redirect_cannot_be_changed_to_another_origin(client):
    result = client.put("/api/v1/connectors/oauth/google/app", json={
        "client_id": "client", "client_secret": "secret", "redirect_uri": "https://evil.invalid" + oauth.CALLBACK})
    assert result.status_code == 400


def test_start_requires_config_and_installed_package(client, monkeypatch):
    assert client.post("/api/v1/connectors/oauth/google/start", json={}).status_code == 400
    configure(client)
    def missing(_): raise ValueError("Install Gmail first")
    monkeypatch.setattr(packages, "require_installed", missing)
    assert client.post("/api/v1/connectors/oauth/google/start", json={}).status_code == 400


def test_pkce_cookie_binding_and_expiry(client):
    flow = start(client)
    query = parse_qs(urlsplit(flow["authorization_url"]).query)
    state = flow["flow_id"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["code_challenge"][0] != oauth._pending[state]["verifier"]
    assert query["scope"] == [oauth.SCOPE]
    cookies = client.cookies.get_dict() if hasattr(client.cookies, "get_dict") else dict(client.cookies)
    client.cookies.clear()
    assert client.get(oauth.CALLBACK, params={"state": state, "code": "code"}).status_code == 400
    assert state in oauth._pending
    client.cookies.update(cookies)
    oauth._pending[state]["expires"] = 0
    assert client.get(oauth.CALLBACK, params={"state": state, "code": "code"}).status_code == 400


def test_cancel_and_replay_do_not_create_connections(client):
    flow = start(client)
    response = client.get(oauth.CALLBACK, params={"state": flow["flow_id"], "error": "access_denied"})
    assert response.status_code == 200
    assert "cancelled" in response.text
    assert not database.get_all_connectors()
    assert client.get(oauth.CALLBACK, params={"state": flow["flow_id"], "code": "code"}).status_code == 400


def test_callback_produces_encrypted_account_and_reconnect_preserves_id(client, monkeypatch):
    credentials = {"client_id": "client", "client_secret": "secret", "refresh_token": "refresh-secret",
                   "email_address": "person@example.com", "oauth_managed": True}
    monkeypatch.setattr(oauth, "_credentials", AsyncMock(return_value=credentials))
    flow = start(client, name="My Gmail", options={"labels": "INBOX,STARRED", "max_results": 25})
    response = client.get(oauth.CALLBACK, params={"state": flow["flow_id"], "code": "one-time-code"})
    assert response.status_code == 200
    assert "refresh-secret" not in response.text
    rows = database.get_all_connectors()
    assert len(rows) == 1
    row = rows[0]
    assert row["name"] == "My Gmail"
    assert row["config"]["labels"] == "INBOX,STARRED"
    assert row["config"]["max_results"] == 25
    assert row["config"]["enabled_action_categories"] == ""
    assert "refresh-secret" not in json.dumps(row["config"])
    assert decrypt_config(row["config"], "gmail")["refresh_token"] == "refresh-secret"
    flow = start(client, connector_id=row["id"])
    client.get(oauth.CALLBACK, params={"state": flow["flow_id"], "code": "second-code"})
    assert [c["id"] for c in database.get_all_connectors()] == [row["id"]]
    credentials["email_address"] = "other@example.com"
    flow = start(client, connector_id=row["id"])
    response = client.get(oauth.CALLBACK, params={"state": flow["flow_id"], "code": "third-code"})
    assert "same Google account" in response.text
    assert decrypt_config(database.get_connector(row["id"])["config"], "gmail")["email_address"] == "person@example.com"

TUNNEL = "https://worker-1.example.test"
LOCAL_PORT, TUNNEL_PORT = 8000, 8001


@pytest.fixture
def listeners(client, monkeypatch):
    """The routes behind serve.IngressApplication, reached as a given listener
    and peer. ``tunnel``: the protected loopback listener the managed HTTPS
    connection forwards to; otherwise the local listener from ``peer``."""
    from app.core import managed_connection
    from app.serve import IngressApplication

    monkeypatch.setattr(managed_connection, "_url", TUNNEL)
    ingress = IngressApplication(client.app, LOCAL_PORT, TUNNEL_PORT)

    def open_as(base_url, *, tunnel=False, peer="127.0.0.1"):
        async def asgi(scope, receive, send):
            if scope["type"] == "http":
                scope = dict(scope, server=("127.0.0.1", TUNNEL_PORT if tunnel else LOCAL_PORT),
                             client=(peer, 50000))
            await ingress(scope, receive, send)
        return TestClient(asgi, base_url=base_url, headers={"x-forwarded-proto": "https"})

    open_as.app = client.app
    return open_as


def _save(client, redirect_uri):
    return client.put("/api/v1/connectors/oauth/google/app", json={
        "client_id": "test.apps.googleusercontent.com", "client_secret": "private-client-secret",
        "redirect_uri": redirect_uri})


def _binding_cookie(response):
    header = next(v for k, v in response.headers.multi_items()
                  if k == "set-cookie" and v.startswith("gmail_oauth_"))
    pair, _, attributes = header.partition(";")
    return pair, attributes.lower()


def test_managed_https_connection_uses_its_verified_origin(listeners, monkeypatch):
    """TLS ends at the managed tunnel, so the request's own scheme stays http.
    Status, save, start and the callback all use the hub-verified https origin."""
    credentials = {"client_id": "client", "client_secret": "secret", "refresh_token": "refresh-secret",
                   "email_address": "person@example.com", "oauth_managed": True}
    monkeypatch.setattr(oauth, "_credentials", AsyncMock(return_value=credentials))
    with listeners("http://worker-1.example.test", tunnel=True) as tunnel:
        status = tunnel.get("/api/v1/connectors/oauth/google/status").json()
        assert status["suggested_redirect_uri"] == TUNNEL + oauth.CALLBACK
        assert _save(tunnel, "http://worker-1.example.test" + oauth.CALLBACK).status_code == 400
        assert _save(tunnel, TUNNEL + oauth.CALLBACK).status_code == 200
        started = tunnel.post("/api/v1/connectors/oauth/google/start", json={})
        assert started.status_code == 200, started.text
        query = parse_qs(urlsplit(started.json()["authorization_url"]).query)
        assert query["redirect_uri"] == [TUNNEL + oauth.CALLBACK]
        cookie, attributes = _binding_cookie(started)
        assert "secure" in attributes and "httponly" in attributes
        state = started.json()["flow_id"]

    # The same host on the plain-http listener is another origin: refused,
    # and the flow is kept for the browser that started it.
    with listeners("http://worker-1.example.test", peer="192.0.2.10") as lan:
        refused = lan.get(oauth.CALLBACK, params={"state": state, "code": "code"}, headers={"cookie": cookie})
        assert refused.status_code == 400 and state in oauth._pending

    with listeners("http://worker-1.example.test", tunnel=True) as tunnel:
        done = tunnel.get(oauth.CALLBACK, params={"state": state, "code": "one-time-code"},
                          headers={"cookie": cookie})
        assert done.status_code == 200 and "Google account connected" in done.text
        assert json.dumps(TUNNEL) in done.text
    assert [row["name"] for row in database.get_all_connectors()] == ["person@example.com"]


def test_tunnel_requests_without_the_verified_host_are_refused(listeners, monkeypatch):
    from app.core import managed_connection

    # Another Host through the tunnel listener, even naming the right one in
    # a forwarded host header, gets no origin.
    with listeners("http://attacker.example", tunnel=True) as tunnel:
        tunnel.headers["x-forwarded-host"] = "worker-1.example.test"
        assert tunnel.get("/api/v1/connectors/oauth/google/status").json()["suggested_redirect_uri"] == ""
        for uri in (TUNNEL + oauth.CALLBACK, "http://attacker.example" + oauth.CALLBACK):
            assert _save(tunnel, uri).status_code == 400
    # No verified address yet (the connection is not up): refused too.
    monkeypatch.setattr(managed_connection, "_url", None)
    with listeners("http://worker-1.example.test", tunnel=True) as tunnel:
        assert _save(tunnel, TUNNEL + oauth.CALLBACK).status_code == 400
    assert database.get_system_setting(oauth.SETTING) is None


def test_forwarded_proto_on_a_plain_http_listener_is_not_trusted(listeners):
    """The LAN refusal stays: an X-Forwarded-Proto header off the tunnel
    listener does not make the address https."""
    with listeners("http://worker-1.example.test", peer="192.0.2.10") as lan:
        status = lan.get("/api/v1/connectors/oauth/google/status").json()
        assert status["suggested_redirect_uri"] == "http://worker-1.example.test" + oauth.CALLBACK
        for uri in (TUNNEL + oauth.CALLBACK, "http://worker-1.example.test" + oauth.CALLBACK):
            response = _save(lan, uri)
            assert response.status_code == 400 and "HTTPS origin" in response.json()["detail"]
    assert database.get_system_setting(oauth.SETTING) is None


def test_loopback_http_still_works(listeners):
    with listeners("http://localhost:8000") as local:
        status = local.get("/api/v1/connectors/oauth/google/status").json()
        assert status["suggested_redirect_uri"] == "http://localhost:8000" + oauth.CALLBACK
        assert _save(local, "http://localhost:8000" + oauth.CALLBACK).status_code == 200
        started = local.post("/api/v1/connectors/oauth/google/start", json={})
        assert started.status_code == 200, started.text
        assert "secure" not in _binding_cookie(started)[1]


def test_one_client_signs_in_from_every_address_this_worker_is_opened_at(listeners):
    """The saved client is shared by paired workers and by every address they
    are opened at. Saving it at one address must not break the others: each
    sign-in returns to the address it was started from."""
    with listeners("http://127.0.0.1:8000") as local:
        assert _save(local, "http://127.0.0.1:8000" + oauth.CALLBACK).status_code == 200
    with listeners("http://worker-1.example.test", tunnel=True) as tunnel:
        status = tunnel.get("/api/v1/connectors/oauth/google/status").json()
        assert status["configured"] and status["redirect_uri"] == TUNNEL + oauth.CALLBACK
        started = tunnel.post("/api/v1/connectors/oauth/google/start", json={})
        assert started.status_code == 200, started.text
        query = parse_qs(urlsplit(started.json()["authorization_url"]).query)
        assert query["redirect_uri"] == [TUNNEL + oauth.CALLBACK]
    # Plain http off this computer: Google would refuse it, so no address is
    # offered to register and the sign-in says where to open the app instead.
    with listeners("http://worker-1.example.test", peer="192.0.2.10") as lan:
        assert lan.get("/api/v1/connectors/oauth/google/status").json()["redirect_uri"] == ""
        refused = lan.post("/api/v1/connectors/oauth/google/start", json={})
        assert refused.status_code == 400 and "HTTPS address" in refused.json()["detail"]


def test_a_redirect_address_fixed_by_the_environment_still_wins(listeners, monkeypatch):
    monkeypatch.setenv("SHUFFLE_GOOGLE_CLIENT_ID", "env-client")
    monkeypatch.setenv("SHUFFLE_GOOGLE_CLIENT_SECRET", "env-secret")
    monkeypatch.setenv("SHUFFLE_GOOGLE_REDIRECT_URI", TUNNEL + oauth.CALLBACK)
    with listeners("http://localhost:8000") as local:
        assert local.post("/api/v1/connectors/oauth/google/start", json={}).status_code == 400
    with listeners("http://worker-1.example.test", tunnel=True) as tunnel:
        assert tunnel.post("/api/v1/connectors/oauth/google/start", json={}).status_code == 200


LISTENER = "a" * 64
RESULT = "/api/v1/connectors/oauth/google/result"


@pytest.fixture
def desktop(listeners, monkeypatch):
    """The desktop app's worker behind its listener gate: ``window()`` sends
    the app's per-launch token, ``browser()`` is the system browser (none)."""
    from app.core import desktop_listener
    from app.middleware.desktop_listener import DesktopListenerGate

    credentials = {"client_id": "client", "client_secret": "secret", "refresh_token": "refresh-secret",
                   "email_address": "person@example.com", "oauth_managed": True}
    monkeypatch.setattr(oauth, "_credentials", AsyncMock(return_value=credentials))
    desktop_listener.configure(LISTENER)
    gate = DesktopListenerGate(listeners.app)

    class Desktop:
        def _open(self, headers, base_url="http://127.0.0.1:8000"):
            async def asgi(scope, receive, send):
                if scope["type"] == "http":
                    scope = {**scope, "client": ("127.0.0.1", 50000), "shuffle.ingress": "local",
                             "shuffle.forwarded_https": False}
                await gate(scope, receive, send)
            return TestClient(asgi, base_url=base_url, headers=headers, follow_redirects=False)

        def window(self):
            return self._open({desktop_listener.HEADER: LISTENER})

        def browser(self, base_url="http://127.0.0.1:8000"):
            return self._open({}, base_url)

        def begin(self):
            """(flow id, the one-time link shown in the app's sign-in window)"""
            window = self.window()
            assert _save(window, "http://127.0.0.1:8000" + oauth.CALLBACK).status_code == 200
            started = window.post("/api/v1/connectors/oauth/google/start", json={"name": "Mail"})
            assert started.status_code == 200, started.text
            # Google refuses embedded browsers: the app's own window never goes there.
            page_url = started.json()["authorization_url"]
            assert page_url.startswith("/api/") and "set-cookie" not in started.headers
            page = window.get(page_url)
            assert page.status_code == 200 and "accounts.google.com" not in page.text
            link = page.text.split('href="', 1)[1].split('"', 1)[0].replace("&amp;", "&")
            assert link.startswith(oauth.HANDOFF + "?ticket=") and 'target="_blank"' in page.text
            return started.json()["flow_id"], link

    yield Desktop()
    desktop_listener.configure(None)


def test_desktop_app_signs_in_through_the_system_browser(desktop):
    flow, link = desktop.begin()
    window, browser = desktop.window(), desktop.browser()
    assert window.get(RESULT, params={"state": flow}).json() == {"result": None}
    # A read-only preview passes the owner check and the listener gate on GETs.
    # It must not mint a link, which would also kill the owner's.
    with pytest.MonkeyPatch.context() as preview:
        from app.core import preview_access
        preview.setattr(preview_access, "grant", lambda conn: object())
        page = desktop.browser().get(oauth.DESKTOP, params={"state": flow})
        assert page.status_code == 403 and "ticket=" not in page.text
    # Inside the app the link is refused, and keeps working for the browser.
    assert window.get(link).status_code == 409
    # Another loopback name is another origin: refused without spending it.
    assert desktop.browser("http://localhost:8000").get(link).status_code == 400

    redeemed = browser.get(link)
    assert redeemed.status_code == 303
    target = urlsplit(redeemed.headers["location"])
    assert target.netloc == "accounts.google.com"
    query = parse_qs(target.query)
    assert query["redirect_uri"] == ["http://127.0.0.1:8000" + oauth.CALLBACK] and query["state"] == [flow]
    assert browser.get(link).status_code == 400  # once

    # Another browser on this computer cannot finish it, and does not burn it.
    assert desktop.browser().get(oauth.CALLBACK, params={"state": flow, "code": "x"}).status_code == 400
    done = browser.get(oauth.CALLBACK, params={"state": flow, "code": "one-time-code"})
    assert done.status_code == 200 and "Google account connected" in done.text
    assert 'href="/"' not in done.text  # the desktop worker would refuse this browser
    (row,) = database.get_all_connectors()
    assert row["name"] == "Mail"
    # The app's window learns the outcome; the browser cannot read it.
    message = window.get(RESULT, params={"state": flow}).json()["result"]
    assert message == {"type": "connector-oauth", "flow_id": flow, "connector_id": row["id"], "error": None}
    assert browser.get(RESULT, params={"state": flow}).status_code == 403


def test_desktop_app_hears_about_a_cancelled_and_an_expired_sign_in(desktop):
    flow, link = desktop.begin()
    browser = desktop.browser()
    browser.get(link)
    browser.get(oauth.CALLBACK, params={"state": flow, "error": "access_denied"})
    assert "cancelled" in desktop.window().get(RESULT, params={"state": flow}).json()["result"]["error"]
    assert not database.get_all_connectors()

    flow, link = desktop.begin()
    oauth._pending[flow]["expires"] = 0
    assert desktop.browser().get(link).status_code == 400
    assert "expired" in desktop.window().get(RESULT, params={"state": flow}).json()["result"]["error"]


def test_a_desktop_flow_nobody_opened_in_a_browser_cannot_finish(desktop):
    flow, _ = desktop.begin()
    window = desktop.window()
    window.cookies.set("gmail_oauth_" + flow[:16], "guessed", path=oauth.CALLBACK)
    assert window.get(oauth.CALLBACK, params={"state": flow, "code": "x"}).status_code == 400
    assert not database.get_all_connectors()


@pytest.mark.asyncio
async def test_token_exchange_sends_pkce_and_requires_offline_scope(monkeypatch):
    import httpx
    real_client = httpx.AsyncClient
    requests = []
    def handler(request):
        requests.append(request)
        if request.url.path == "/token":
            return httpx.Response(200, json={"access_token": "temporary", "refresh_token": "offline", "scope": oauth.SCOPE})
        assert request.headers["Authorization"] == "Bearer temporary"
        return httpx.Response(200, json={"emailAddress": "person@example.com"})
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(oauth.httpx, "AsyncClient", lambda **kw: real_client(transport=transport, **kw))
    pending = {"app": {"client_id": "client", "client_secret": "secret", "redirect_uri": "http://localhost" + oauth.CALLBACK}, "verifier": "pkce-verifier"}
    result = await oauth._credentials(pending, "authorization-code")
    body = parse_qs(requests[0].content.decode())
    assert body["code_verifier"] == ["pkce-verifier"]
    assert body["code"] == ["authorization-code"]
    assert result["refresh_token"] == "offline"
    assert result["email_address"] == "person@example.com"
    transport.handler = lambda _: httpx.Response(200, json={"access_token": "temporary", "scope": "openid"})
    with pytest.raises(ValueError, match="permission"):
        await oauth._credentials(pending, "code")
    transport.handler = lambda _: httpx.Response(200, json={"access_token": "temporary", "scope": oauth.SCOPE})
    with pytest.raises(ValueError, match="offline"):
        await oauth._credentials(pending, "code")

