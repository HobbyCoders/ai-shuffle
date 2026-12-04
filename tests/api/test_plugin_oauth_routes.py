"""Owner sign-in routes for plugin services (app/api/plugin_oauth.py).

The provider is a fake token endpoint behind ``httpx.MockTransport``; storage
is an in-memory ``system_settings`` behind the real encryption. Nothing here
reaches a network.
"""

import hashlib
import json
import logging
from types import SimpleNamespace
from typing import ClassVar
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api import plugin_oauth as api
from app.core import account_hub, encryption, owner_auth, plugin_oauth
from app.core.plugin_oauth import PluginOAuthError

PLUGIN = "dns-reader@mp"
SERVICE = "example"
CLIENT_SECRET = "client-secret-never-shown"
CODE = "auth-code-never-shown"
ACCESS = "access-token-never-shown"
REFRESH = "refresh-token-never-shown"
BASE = "https://shuffle.test"
CALLBACK = BASE + api.CALLBACK
REGISTER = "https://dash.example.com/oauth2/register"
REG_SECRET = "registered-secret-never-shown"
RELAY = "https://hobbycoders.com/browser/plugin-oauth/callback"
SERVER_ID = "11111111-2222-3333-4444-555555555555"
SERVER_SECRET = "5e" * 32
REAL_HUB_CALL = account_hub.call


def _manifest(**auth_changes) -> dict:
    auth = {
        "type": "oauth2",
        "authorize_url": "https://dash.example.com/oauth2/auth",
        "token_url": "https://dash.example.com/oauth2/token",
        "scopes": ["zone:read"],
        "pkce": True,
        "revoke_url": "https://dash.example.com/oauth2/revoke",
        **auth_changes,
    }
    return {"name": "dns-reader", "extensions": {"ai.shuffle": {"services": [
        {"name": SERVICE, "provider": "custom", "url": "https://api.example.com/v4",
         "access": "read", "purpose": "Read DNS", "auth": auth},
        {"name": "plain", "provider": "custom", "url": "https://api.example.com/v4",
         "access": "read", "purpose": "No sign-in"},
    ]}}}


class Provider:
    """A fake token/revocation endpoint that records each form it receives."""

    def __init__(self):
        self.responses: list = []
        self.calls: list[tuple[str, dict]] = []
        self.registered = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.headers.get("content-type", "").startswith("application/json"):
            form = json.loads(request.content.decode())
        else:
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.calls.append((str(request.url), form))
        if self.responses:
            return self.responses.pop(0)
        if str(request.url) == REGISTER:
            self.registered += 1
            return httpx.Response(201, json={"client_id": f"reg-{self.registered}",
                                             "client_secret": REG_SECRET})
        return httpx.Response(200, json={"access_token": ACCESS, "token_type": "Bearer",
                                         "expires_in": 3600, "refresh_token": REFRESH})


@pytest.fixture
def plugin(monkeypatch):
    """One installed plugin; ``on`` is "switched on and approved"."""
    state = SimpleNamespace(on=True, installed=True, manifest=_manifest())

    def installed_manifest(plugin_id, *, require_on):
        if plugin_id != PLUGIN or not state.installed:
            raise PluginOAuthError("not_installed")
        if require_on and not state.on:
            raise PluginOAuthError("plugin_off")
        return state.manifest

    monkeypatch.setattr(plugin_oauth, "_installed_manifest", installed_manifest)
    return state


@pytest.fixture
def store(monkeypatch):
    rows: dict[str, str] = {}
    monkeypatch.setattr(encryption, "_encryption_key", Fernet.generate_key())
    monkeypatch.setattr(plugin_oauth, "settings", SimpleNamespace(effective_instance_id="worker-one"))
    monkeypatch.setattr(plugin_oauth.database, "get_system_setting", lambda k: rows.get(k))
    monkeypatch.setattr(plugin_oauth.database, "set_system_setting", lambda k, v: rows.__setitem__(k, v))
    monkeypatch.setattr(plugin_oauth.database, "delete_system_setting", lambda k: rows.pop(k, None) is not None)
    plugin_oauth._locks.clear()
    return rows


@pytest.fixture
def provider(monkeypatch):
    fake = Provider()
    real_post, real_post_json = plugin_oauth._post, plugin_oauth._post_json

    async def post(url, data, http):
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
            return await real_post(url, data, client)

    async def post_json(url, body, http):
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
            return await real_post_json(url, body, client)

    monkeypatch.setattr(plugin_oauth, "_post", post)
    monkeypatch.setattr(plugin_oauth, "_post_json", post_json)
    return fake


class Hub:
    """A fake account hub behind ``account_hub.call`` and a linked worker
    behind ``owner_auth.linked_binding``. ``answer`` is ``None`` (register and
    return the relay address), a hub status code, an exception to raise or a
    dict to return."""

    def __init__(self):
        self.binding: dict | None = {"server_id": SERVER_ID, "active": True}
        self.calls: list[tuple] = []
        self.answer = None

    def linked_binding(self):
        return self.binding

    def call(self, binding, method, suffix, body=None, **kwargs):
        self.calls.append((binding, method, suffix, body))
        if isinstance(self.answer, int):
            raise account_hub.HubResponseError("Account hub authorization unavailable", self.answer)
        if isinstance(self.answer, BaseException):
            raise self.answer
        if isinstance(self.answer, dict):
            return self.answer
        return {"relay_uri": RELAY, "expires_at": "2026-10-04T00:10:00.000Z"}


@pytest.fixture(autouse=True)
def hub(monkeypatch):
    fake = Hub()
    monkeypatch.setattr(owner_auth.settings, "account_browser_origin", "https://hobbycoders.com")
    monkeypatch.setattr(owner_auth, "linked_binding", fake.linked_binding)
    monkeypatch.setattr(account_hub, "call", fake.call)
    return fake


@pytest.fixture
def owner():
    return SimpleNamespace(token="owner-session")


@pytest.fixture
def app(owner):
    api._pending.clear()
    application = FastAPI()
    application.include_router(api.router)
    application.dependency_overrides[api.require_admin] = lambda: owner.token
    application.dependency_overrides[api.optional_owner] = lambda: owner.token
    yield application
    api._pending.clear()


def _client(app, base=BASE) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app), base_url=base)


async def _configure(client):
    response = await client.put("/api/v1/plugins/oauth/client", json={
        "plugin": PLUGIN, "service": SERVICE, "client_id": "client-1", "client_secret": CLIENT_SECRET})
    assert response.status_code == 200, response.text
    return response


async def _start(client) -> tuple[dict, str]:
    response = await client.post("/api/v1/plugins/oauth/start", json={"plugin": PLUGIN, "service": SERVICE})
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    started = response.json()
    query = {k: v[0] for k, v in parse_qs(urlsplit(started["authorization_url"]).query).items()}
    return started, query["state"]


async def test_sign_in_happy_path_saves_tokens_and_shows_none(app, store, plugin, provider, caplog):
    caplog.set_level(logging.DEBUG)
    # httpx request lines are WARNING-only unless LOG_LEVEL=DEBUG (app.main
    # sets that on import). Capture them anyway: with LOG_LEVEL=DEBUG they log
    # the token request URL, and that line must hold no secrets either.
    caplog.set_level(logging.DEBUG, logger="httpx")
    async with _client(app) as client:
        saved = await _configure(client)
        assert CLIENT_SECRET not in saved.text
        status = (await client.get("/api/v1/plugins/oauth/status", params={"plugin": PLUGIN})).json()
        assert status["redirect_uri"] == CALLBACK and status["enabled"] is True
        # Only the service that declares a sign-in is listed.
        assert [s["service"] for s in status["services"]] == [SERVICE]
        entry = status["services"][0]
        assert entry["state"] == "signed_out" and entry["client_id"] == "client-1"
        assert entry["authorize_host"] == "dash.example.com" and entry["access"] == "read"

        started, state = await _start(client)
        assert started["redirect_uri"] == CALLBACK and started["expires_in"] == api.TTL
        query = {k: v[0] for k, v in parse_qs(urlsplit(started["authorization_url"]).query).items()}
        assert query["redirect_uri"] == CALLBACK and query["client_id"] == "client-1"
        assert query["code_challenge_method"] == "S256" and query["scope"] == "zone:read"
        assert CLIENT_SECRET not in json.dumps(started)

        page = await client.get("/api/v1/plugins/oauth/callback", params={"state": state, "code": CODE})
        assert page.status_code == 200 and "Signed in to example" in page.text
        assert page.headers["cache-control"] == "no-store"
        assert page.headers["referrer-policy"] == "no-referrer"
        assert started["flow_id"] in page.text and '"state": "signed_in"' in page.text
        for secret in (CODE, ACCESS, REFRESH, CLIENT_SECRET, state):
            assert secret not in page.text
        url, form = provider.calls[0]
        assert url == "https://dash.example.com/oauth2/token"
        assert form["code"] == CODE and form["redirect_uri"] == CALLBACK and form["code_verifier"]

        status = (await client.get("/api/v1/plugins/oauth/status",
                                   params={"plugin": PLUGIN, "service": SERVICE})).json()
        assert status["services"][0]["state"] == "signed_in"
        assert all(secret not in json.dumps(status) for secret in (ACCESS, REFRESH, CLIENT_SECRET))

        # A replayed callback finds nothing: the state was single-use.
        replay = await client.get("/api/v1/plugins/oauth/callback", params={"state": state, "code": CODE})
        assert replay.status_code == 400 and len(provider.calls) == 1
    # The test client logs the URLs it (as the browser) requests; everything
    # the worker logs must be free of the code, tokens and client secret.
    worker_logs = "\n".join(r.getMessage() for r in caplog.records if BASE not in r.getMessage())
    assert "dash.example.com/oauth2/token" in worker_logs
    for secret in (CODE, ACCESS, REFRESH, CLIENT_SECRET):
        assert secret not in worker_logs


async def test_unknown_state_and_another_browser_are_refused(app, store, plugin, provider):
    async with _client(app) as client:
        await _configure(client)
        _, state = await _start(client)
        unknown = await client.get("/api/v1/plugins/oauth/callback", params={"state": "made-up", "code": CODE})
        assert unknown.status_code == 400
        missing = await client.get("/api/v1/plugins/oauth/callback", params={"code": CODE})
        assert missing.status_code == 400
    # Another browser has the state but not the HttpOnly cookie. Its attempt
    # does not consume the sign-in of the browser that started it.
    async with _client(app) as other:
        stolen = await other.get("/api/v1/plugins/oauth/callback", params={"state": state, "code": CODE})
        assert stolen.status_code == 400
    assert state in api._pending and provider.calls == []


async def test_another_owner_session_is_refused(app, store, plugin, provider, owner):
    async with _client(app) as client:
        await _configure(client)
        _, state = await _start(client)
        owner.token = "a-different-session"
        response = await client.get("/api/v1/plugins/oauth/callback", params={"state": state, "code": CODE})
        assert response.status_code == 400 and provider.calls == []
        owner.token = None
        response = await client.get("/api/v1/plugins/oauth/callback", params={"state": state, "code": CODE})
        assert response.status_code == 400 and provider.calls == []


async def test_expired_state_is_refused_and_dropped(app, store, plugin, provider):
    async with _client(app) as client:
        await _configure(client)
        _, state = await _start(client)
        api._pending[state].expires = 0
        response = await client.get("/api/v1/plugins/oauth/callback", params={"state": state, "code": CODE})
        assert response.status_code == 400 and "expired" in response.json()["detail"]
        assert state not in api._pending and provider.calls == []


async def test_a_plugin_that_is_off_or_unapproved_cannot_start(app, store, plugin, provider):
    async with _client(app) as client:
        await _configure(client)
        plugin.on = False
        response = await client.post("/api/v1/plugins/oauth/start", json={"plugin": PLUGIN, "service": SERVICE})
        assert response.status_code == 409
        assert response.json()["detail"] == plugin_oauth._MESSAGES["plugin_off"]
        status = (await client.get("/api/v1/plugins/oauth/status", params={"plugin": PLUGIN})).json()
        assert status["enabled"] is False
        # Turned off between start and callback: nothing is saved.
        plugin.on = True
        _, state = await _start(client)
        plugin.on = False
        page = await client.get("/api/v1/plugins/oauth/callback", params={"state": state, "code": CODE})
        assert page.status_code == 200 and "did not complete" in page.text
        assert provider.calls == [] and not any(k.endswith(":tokens") for k in store)


async def test_a_changed_declaration_between_start_and_callback_saves_nothing(app, store, plugin, provider):
    async with _client(app) as client:
        await _configure(client)
        _, state = await _start(client)
        plugin.manifest = _manifest(scopes=["zone:read", "zone:edit"])
        page = await client.get("/api/v1/plugins/oauth/callback", params={"state": state, "code": CODE})
        assert "did not complete" in page.text and provider.calls == []


async def test_start_needs_a_client_and_an_https_or_local_address(app, store, plugin, provider):
    async with _client(app) as client:
        response = await client.post("/api/v1/plugins/oauth/start", json={"plugin": PLUGIN, "service": SERVICE})
        assert response.status_code == 409
        assert response.json()["detail"] == plugin_oauth._MESSAGES["not_configured"]
        await _configure(client)
        response = await client.post("/api/v1/plugins/oauth/start", json={"plugin": PLUGIN, "service": "plain"})
        assert response.status_code == 404
    # A plain-HTTP LAN address cannot be a return address, and is not a
    # transport the client secret may travel over.
    async with _client(app, "http://192.168.1.20:8000") as lan:
        response = await lan.post("/api/v1/plugins/oauth/start", json={"plugin": PLUGIN, "service": SERVICE})
        assert response.status_code == 400
        assert response.json()["detail"] == plugin_oauth._MESSAGES["invalid_redirect"]
        response = await lan.put("/api/v1/plugins/oauth/client", json={
            "plugin": PLUGIN, "service": SERVICE, "client_id": "client-2", "client_secret": CLIENT_SECRET})
        assert response.status_code == 403 and CLIENT_SECRET not in response.text
    async with _client(app, "http://localhost:8000") as local:
        _, state = await _start(local)
        assert api._pending[state].request.redirect_uri == "http://localhost:8000" + api.CALLBACK


async def test_cancelled_at_the_provider_changes_nothing(app, store, plugin, provider):
    async with _client(app) as client:
        await _configure(client)
        _, state = await _start(client)
        page = await client.get("/api/v1/plugins/oauth/callback", params={"state": state, "error": "access_denied"})
        assert "cancelled" in page.text and provider.calls == []
        assert state not in api._pending


async def test_a_refused_code_reports_fixed_wording(app, store, plugin, provider):
    provider.responses.append(httpx.Response(400, json={"error": "invalid_grant", "detail": ACCESS}))
    async with _client(app) as client:
        await _configure(client)
        _, state = await _start(client)
        page = await client.get("/api/v1/plugins/oauth/callback", params={"state": state, "code": CODE})
        assert plugin_oauth._MESSAGES["refused"] in page.text and ACCESS not in page.text


async def test_client_validation_never_echoes_the_secret(app, store, plugin):
    async with _client(app) as client:
        response = await client.put("/api/v1/plugins/oauth/client", json={
            "plugin": PLUGIN, "service": SERVICE, "client_id": "client-1",
            "client_secret": CLIENT_SECRET, "extra": CLIENT_SECRET})
        assert response.status_code == 422 and CLIENT_SECRET not in response.text
        response = await client.put("/api/v1/plugins/oauth/client", json={
            "plugin": PLUGIN, "service": SERVICE, "client_id": "has space", "client_secret": CLIENT_SECRET})
        assert response.status_code == 400 and CLIENT_SECRET not in response.text


async def test_sign_out_revokes_and_cleans_up_after_uninstall(app, store, plugin, provider):
    async with _client(app) as client:
        await _configure(client)
        _, state = await _start(client)
        await client.get("/api/v1/plugins/oauth/callback", params={"state": state, "code": CODE})
        result = (await client.post("/api/v1/plugins/oauth/sign-out",
                                    json={"plugin": PLUGIN, "service": SERVICE})).json()
        assert result == {"signed_out": True, "revoked": True}
        url, form = provider.calls[-1]
        assert url == "https://dash.example.com/oauth2/revoke" and form["token"] == REFRESH
        # Uninstalled: the local sign-in and client are still removable.
        _, state = await _start(client)
        await client.get("/api/v1/plugins/oauth/callback", params={"state": state, "code": CODE})
        plugin.installed = False
        result = (await client.post("/api/v1/plugins/oauth/sign-out",
                                    json={"plugin": PLUGIN, "service": SERVICE})).json()
        assert result == {"signed_out": True, "revoked": False}
        deleted = await client.delete("/api/v1/plugins/oauth/client", params={"plugin": PLUGIN, "service": SERVICE})
        assert deleted.json() == {"deleted": True} and store == {}


async def test_pending_sign_ins_are_bounded(app, store, plugin, provider, monkeypatch):
    monkeypatch.setattr(api, "MAX_PENDING", 2)
    async with _client(app) as client:
        await _configure(client)
        await _start(client)
        await _start(client)
        response = await client.post("/api/v1/plugins/oauth/start", json={"plugin": PLUGIN, "service": SERVICE})
        assert response.status_code == 429


def test_the_callback_is_routed_before_the_plugin_catch_all():
    from app.api import plugins
    from app.main import app as main_app

    # This FastAPI keeps each included router as one entry ("original_router").
    routers = [getattr(route, "original_router", route) for route in main_app.routes]
    assert routers.index(api.router) < routers.index(plugins.router)


# ─── which plugins count as installed, on and approved ──────────────────────


def _installed(monkeypatch, tmp_path, **details):
    root = tmp_path / "dns-reader"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps(_manifest()), encoding="utf-8")
    record = SimpleNamespace(install_path=str(root), version="1.0.0", enabled=True, approval=None)
    record.__dict__.update(details)
    service = SimpleNamespace(get_plugin_details=lambda plugin_id: record if plugin_id == PLUGIN else None)
    from app.core import plugin_service
    monkeypatch.setattr(plugin_service, "get_plugin_service", lambda: service)


@pytest.mark.parametrize("details, reason", [
    ({"enabled": False}, "plugin_off"),
    ({"approval": "pending"}, "plugin_off"),
    ({"enabled": True, "approval": "pending"}, "plugin_off"),
])
def test_only_switched_on_approved_plugins_are_usable(monkeypatch, tmp_path, details, reason):
    _installed(monkeypatch, tmp_path, **details)
    with pytest.raises(PluginOAuthError) as caught:
        plugin_oauth.installed_config(PLUGIN, SERVICE)
    assert caught.value.reason == reason
    assert plugin_oauth.plugin_ready(PLUGIN) is False
    # Reading the declaration (status, sign-out) does not need the plugin on.
    assert plugin_oauth.installed_config(PLUGIN, SERVICE, require_on=False).service == SERVICE


def test_an_installed_plugin_declaration_is_read_from_disk(monkeypatch, tmp_path):
    _installed(monkeypatch, tmp_path)
    config = plugin_oauth.installed_config(PLUGIN, SERVICE)
    assert config.service_url == "https://api.example.com/v4" and config.access == "read"
    assert plugin_oauth.plugin_ready(PLUGIN) is True
    assert plugin_oauth.installed_services(PLUGIN) == [SERVICE]
    with pytest.raises(PluginOAuthError) as caught:
        plugin_oauth.installed_config("other@mp", SERVICE)
    assert caught.value.reason == "not_installed"


# ─── sign-in with no setup: a shipped client or automatic registration ──────


async def _status(client) -> dict:
    response = await client.get("/api/v1/plugins/oauth/status", params={"plugin": PLUGIN, "service": SERVICE})
    assert response.status_code == 200, response.text
    return response.json()["services"][0]


async def _sign_in(client) -> dict:
    started, state = await _start(client)
    page = await client.get("/api/v1/plugins/oauth/callback", params={"state": state, "code": CODE})
    assert page.status_code == 200 and "Signed in to example" in page.text, page.text
    return started


async def test_a_shipped_client_signs_in_without_entering_a_client(app, store, plugin, provider, caplog):
    caplog.set_level(logging.DEBUG)
    plugin.manifest = _manifest(client_id="shipped-1")
    async with _client(app) as client:
        entry = await _status(client)
        assert (entry["state"], entry["client_source"], entry["client_configured"], entry["client_id"]) == (
            "signed_out", "plugin", False, "")
        assert (entry["plugin_client_id"], entry["registration_url"]) == ("shipped-1", "")
        started = await _sign_in(client)
        query = {k: v[0] for k, v in parse_qs(urlsplit(started["authorization_url"]).query).items()}
        assert query["client_id"] == "shipped-1" and query["code_challenge_method"] == "S256"
        _, form = provider.calls[0]
        assert form["client_id"] == "shipped-1" and "client_secret" not in form
        entry = await _status(client)
        assert (entry["state"], entry["client_source"]) == ("signed_in", "plugin")
        assert all(secret not in json.dumps(entry) for secret in (ACCESS, REFRESH, CODE))
    assert not any(k.endswith(":client") for k in store)
    worker_logs = "\n".join(r.getMessage() for r in caplog.records if BASE not in r.getMessage())
    for secret in (CODE, ACCESS, REFRESH):
        assert secret not in worker_logs


async def test_an_owner_client_overrides_the_shipped_one(app, store, plugin, provider):
    plugin.manifest = _manifest(client_id="shipped-1")
    async with _client(app) as client:
        await _sign_in(client)
        saved = (await _configure(client)).json()
        # The sign-in was issued to the shipped client; the owner's now wins.
        assert (saved["state"], saved["client_source"], saved["client_id"]) == ("signed_out", "owner", "client-1")
        started = await _sign_in(client)
        assert "client_id=client-1" in started["authorization_url"]
        assert provider.calls[-1][1]["client_id"] == "client-1"
        assert provider.calls[-1][1]["client_secret"] == CLIENT_SECRET
        assert (await _status(client))["client_source"] == "owner"
        await client.delete("/api/v1/plugins/oauth/client", params={"plugin": PLUGIN, "service": SERVICE})
        entry = await _status(client)
        assert (entry["state"], entry["client_source"]) == ("signed_out", "plugin")


async def test_registration_happens_on_the_first_sign_in_from_each_address(app, store, plugin, provider,
                                                                           caplog):
    caplog.set_level(logging.DEBUG)
    plugin.manifest = _manifest(registration_url=REGISTER)
    async with _client(app) as client:
        entry = await _status(client)
        assert (entry["state"], entry["client_source"]) == ("signed_out", "registered")
        assert (entry["plugin_client_id"], entry["registration_url"]) == ("", REGISTER)
        started = await _sign_in(client)
        assert "client_id=reg-1" in started["authorization_url"]
        assert provider.calls[0] == (REGISTER, {
            "client_name": "AI Shuffle", "redirect_uris": [CALLBACK], "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
            "scope": "zone:read"})
        # The provider issued a secret anyway: it is used, never shown.
        assert provider.calls[1][1]["client_id"] == "reg-1"
        assert provider.calls[1][1]["client_secret"] == REG_SECRET
        entry = await _status(client)
        assert (entry["state"], entry["client_source"]) == ("signed_in", "registered")
        # The same address reuses its registration.
        await _start(client)
        assert provider.registered == 1
    async with _client(app, "http://localhost:8000") as local:
        started, _ = await _start(local)
        assert "client_id=reg-2" in started["authorization_url"] and provider.registered == 2
        assert provider.calls[-1][1]["redirect_uris"] == ["http://localhost:8000" + api.CALLBACK]
        status = await local.get("/api/v1/plugins/oauth/status", params={"plugin": PLUGIN})
        assert status.json()["services"][0]["state"] == "signed_in"
        for secret in (REG_SECRET, ACCESS, REFRESH):
            assert secret not in status.text and secret not in json.dumps(started)
    worker_logs = "\n".join(r.getMessage() for r in caplog.records if BASE not in r.getMessage())
    for secret in (REG_SECRET, CODE, ACCESS, REFRESH):
        assert secret not in worker_logs


async def test_a_refused_registration_asks_for_an_owner_client(app, store, plugin, provider):
    plugin.manifest = _manifest(registration_url=REGISTER)
    provider.responses.append(httpx.Response(400, json={"error": "invalid_redirect_uri",
                                                        "error_description": REG_SECRET}))
    async with _client(app) as client:
        response = await client.post("/api/v1/plugins/oauth/start", json={"plugin": PLUGIN, "service": SERVICE})
        assert response.status_code == 409
        assert response.json()["detail"] == plugin_oauth._MESSAGES["registration_failed"]
        assert REG_SECRET not in response.text
        entry = await _status(client)
        assert (entry["state"], entry["reason"], entry["client_source"]) == (
            "not_configured", "registration_failed", "none")
        # Entering a client works at once.
        await _configure(client)
        await _sign_in(client)
        assert (await _status(client))["client_source"] == "owner"


async def test_status_tells_each_state_apart(app, store, plugin, provider):
    async with _client(app) as client:
        plugin.manifest = _manifest()
        entry = await _status(client)
        assert (entry["state"], entry["client_source"]) == ("not_configured", "none")
        plugin.manifest = _manifest(client_id="shipped-1")
        assert ((await _status(client))["state"], (await _status(client))["client_source"]) == (
            "signed_out", "plugin")
        await _sign_in(client)
        assert (await _status(client))["state"] == "signed_in"
        # A plugin update that ships another client needs a new sign-in.
        plugin.manifest = _manifest(client_id="shipped-2")
        entry = await _status(client)
        assert (entry["state"], entry["reason"], entry["client_source"]) == (
            "needs_sign_in", "client_changed", "plugin")
        # So does one that adds a registration address.
        plugin.manifest = _manifest(client_id="shipped-1", registration_url=REGISTER)
        entry = await _status(client)
        assert (entry["state"], entry["reason"]) == ("needs_sign_in", "endpoint_changed")
        plugin.manifest = _manifest(client_id="shipped-1", client_secret="x")
        entry = await _status(client)
        assert (entry["state"], entry["client_source"]) == ("invalid", "none")


async def test_a_changed_shipped_client_between_start_and_callback_saves_nothing(app, store, plugin, provider):
    plugin.manifest = _manifest(client_id="shipped-1")
    async with _client(app) as client:
        _, state = await _start(client)
        plugin.manifest = _manifest(client_id="shipped-2")
        page = await client.get("/api/v1/plugins/oauth/callback", params={"state": state, "code": CODE})
        assert "did not complete" in page.text and provider.calls == []


# ─── a shipped client returns through the account hub's relay page ──────────


def _query(url: str) -> dict:
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


def _cookie(response) -> tuple[str, str, str]:
    """``name=value``, the raw Set-Cookie header and the name of the
    browser-binding cookie."""
    header = response.headers["set-cookie"]
    return header.split(";", 1)[0], header, header.split("=", 1)[0]


@pytest.fixture
def started_requests(monkeypatch):
    """Every AuthorizationRequest the routes build, so a test knows the state
    and verifier even when the start was refused."""
    made: list = []
    real = plugin_oauth.start_sign_in

    def record(*args, **kwargs):
        made.append(real(*args, **kwargs))
        return made[-1]

    monkeypatch.setattr(plugin_oauth, "start_sign_in", record)
    return made


def _secrets_of(made) -> list[str]:
    return [value for auth in made for value in (auth.state, auth.code_verifier)]


async def _start_raw(client, **kwargs):
    return await client.post("/api/v1/plugins/oauth/start", json={"plugin": PLUGIN, "service": SERVICE}, **kwargs)


async def test_a_shipped_client_registers_the_sign_in_with_the_hub(app, store, plugin, provider, hub):
    plugin.manifest = _manifest(client_id="shipped-1")
    async with _client(app) as client:
        response = await _start_raw(client)
        assert response.status_code == 200, response.text
        started = response.json()
        query = _query(started["authorization_url"])
        state = query["state"]
        assert query["redirect_uri"] == RELAY and query["client_id"] == "shipped-1"
        assert started["redirect_uri"] == RELAY
        assert started["relayed"] is True and started["return_origin"] == BASE
        _, header, _ = _cookie(response)
        assert "secure" in header.lower() and f"path={api.CALLBACK}" in header.lower()
        assert "httponly" in header.lower() and "samesite=lax" in header.lower()
        # One registration: the hash of the state and the browser's origin,
        # nothing else (no state, verifier, client id or plugin id).
        assert len(hub.calls) == 1
        binding, method, suffix, body = hub.calls[0]
        assert (binding, method, suffix) == (hub.binding, "POST", "plugin-oauth/relays")
        assert body == {"state_hash": hashlib.sha256(state.encode()).hexdigest(), "return_origin": BASE,
                        "service": SERVICE, "provider_host": "dash.example.com"}
        pending = api._pending[state]
        assert pending.return_origin == BASE and pending.request.redirect_uri == RELAY
        assert state not in json.dumps(body) and pending.request.code_verifier not in json.dumps(body)


async def test_a_relayed_sign_in_completes_on_the_worker_callback(app, store, plugin, provider, caplog,
                                                                 started_requests):
    caplog.set_level(logging.DEBUG)
    plugin.manifest = _manifest(client_id="shipped-1")
    async with _client(app) as client:
        _, state = await _start(client)
        # The hub page links the browser to this worker's own callback.
        page = await client.get(api.CALLBACK, params={"state": state, "code": CODE})
        assert page.status_code == 200 and "Signed in to example" in page.text, page.text
        assert "window.opener.postMessage(" in page.text and f',"{BASE}");' in page.text
        url, form = provider.calls[0]
        assert url == "https://dash.example.com/oauth2/token"
        assert form["redirect_uri"] == RELAY and form["code"] == CODE and form["client_id"] == "shipped-1"
        assert (await _status(client))["state"] == "signed_in"
        assert any(k.endswith(":tokens") for k in store) and state not in api._pending
        for secret in (CODE, ACCESS, REFRESH, state):
            assert secret not in page.text
    worker_logs = "\n".join(r.getMessage() for r in caplog.records if BASE not in r.getMessage())
    for secret in [CODE, ACCESS, REFRESH] + _secrets_of(started_requests):
        assert secret not in worker_logs


async def test_a_relayed_callback_must_arrive_on_the_origin_that_started_it(app, store, plugin, provider):
    plugin.manifest = _manifest(client_id="shipped-1")
    async with _client(app, "https://a.example") as client:
        response = await _start_raw(client)
        state = _query(response.json()["authorization_url"])["state"]
        cookie, _, _ = _cookie(response)
    async with _client(app, "https://b.example") as other:
        refused = await other.get(api.CALLBACK, params={"state": state, "code": CODE}, headers={"Cookie": cookie})
        assert refused.status_code == 400
    assert state in api._pending and provider.calls == []
    assert not any(k.endswith(":tokens") for k in store)
    # Default port and case do not make a different origin.
    async with _client(app, "https://A.example:443") as same:
        page = await same.get(api.CALLBACK, params={"state": state, "code": CODE}, headers={"Cookie": cookie})
        assert page.status_code == 200 and "Signed in to example" in page.text


async def test_a_start_on_a_non_canonical_host_registers_the_whatwg_origin(app, store, plugin, provider, hub):
    plugin.manifest = _manifest(client_id="shipped-1")
    async with _client(app, "https://a.example") as client:
        response = await _start_raw(client, headers={"Host": "A.Example:443"})
        assert response.status_code == 200, response.text
        state = _query(response.json()["authorization_url"])["state"]
        assert response.json()["return_origin"] == "https://a.example"
        assert hub.calls[0][3]["return_origin"] == "https://a.example"
        cookie, _, _ = _cookie(response)
        page = await client.get(api.CALLBACK, params={"state": state, "code": CODE}, headers={"Cookie": cookie})
        assert page.status_code == 200 and "Signed in to example" in page.text


@pytest.mark.parametrize("uri, origin", [
    ("https://a.example/api/v1/plugins/oauth/callback", "https://a.example"),
    ("https://A.Example:443/x", "https://a.example"),
    ("HTTPS://a.example:8443/", "https://a.example:8443"),
    ("http://localhost:80/x", "http://localhost"),
    ("http://127.0.0.1:8000/x?y=1", "http://127.0.0.1:8000"),
    ("http://[::1]:8000/x", "http://[::1]:8000"),
    ("https://[2001:DB8::1]:443/", "https://[2001:db8::1]"),
])
def test_web_origin_is_the_whatwg_serialization(uri, origin):
    assert api._web_origin(uri) == origin


async def test_relayed_sign_ins_keep_every_existing_guard(app, store, plugin, provider, owner):
    plugin.manifest = _manifest(client_id="shipped-1")
    async with _client(app) as client:
        _, state = await _start(client)
        unknown = await client.get(api.CALLBACK, params={"state": "x" * 43, "code": CODE})
        assert unknown.status_code == 400
        async with _client(app) as other:  # another browser: no HttpOnly cookie
            assert (await other.get(api.CALLBACK, params={"state": state, "code": CODE})).status_code == 400
        owner.token = "a-different-session"
        assert (await client.get(api.CALLBACK, params={"state": state, "code": CODE})).status_code == 400
        owner.token = "owner-session"
        assert state in api._pending and provider.calls == []
        await client.get(api.CALLBACK, params={"state": state, "code": CODE})
        replay = await client.get(api.CALLBACK, params={"state": state, "code": CODE})
        assert replay.status_code == 400 and len(provider.calls) == 1
        _, state = await _start(client)
        api._pending[state].expires = 0
        expired = await client.get(api.CALLBACK, params={"state": state, "code": CODE})
        assert expired.status_code == 400 and state not in api._pending and len(provider.calls) == 1


async def test_an_unlinked_worker_cannot_use_a_shipped_client(app, store, plugin, provider, hub):
    plugin.manifest = _manifest(client_id="shipped-1")
    hub.binding = None
    async with _client(app) as client:
        response = await _start_raw(client)
        assert response.status_code == 409
        assert response.json()["detail"] == plugin_oauth._MESSAGES["relay_unavailable"]
        assert "set-cookie" not in response.headers
        assert hub.calls == [] and api._pending == {}
        status = (await client.get("/api/v1/plugins/oauth/status", params={"plugin": PLUGIN})).json()
        assert status["relay_uri"] == RELAY and status["relay_available"] is False
        entry = status["services"][0]
        assert (entry["relay"], entry["relay_reason"], entry["return_address"]) == (
            "unavailable", "not_linked", CALLBACK)
        # The owner's own client still works, straight back to the worker.
        await _configure(client)
        started = await _sign_in(client)
        assert started["redirect_uri"] == CALLBACK and started["relayed"] is False and hub.calls == []


async def test_a_plain_http_lan_address_cannot_use_a_shipped_client(app, store, plugin, provider, hub):
    plugin.manifest = _manifest(client_id="shipped-1")
    async with _client(app, "http://192.168.1.20:8000") as lan:
        response = await _start_raw(lan)
        assert response.status_code == 400
        assert response.json()["detail"] == plugin_oauth._MESSAGES["invalid_redirect"]
        assert hub.calls == [] and api._pending == {}
        status = (await lan.get("/api/v1/plugins/oauth/status", params={"plugin": PLUGIN})).json()
        assert status["relay_available"] is False
        entry = status["services"][0]
        assert (entry["relay"], entry["relay_reason"]) == ("unavailable", "insecure_address")
        assert entry["return_address"] == "http://192.168.1.20:8000" + api.CALLBACK
    async with _client(app, "http://localhost:8000") as local:
        response = await _start_raw(local)
        assert response.status_code == 200, response.text
        started = response.json()
        assert started["relayed"] is True and started["return_origin"] == "http://localhost:8000"
        assert "secure" not in _cookie(response)[1].lower()
        assert hub.calls[0][3]["return_origin"] == "http://localhost:8000"
        page = await local.get(api.CALLBACK, params={"state": _query(started["authorization_url"])["state"],
                                                     "code": CODE})
        assert "Signed in to example" in page.text and ',"http://localhost:8000");' in page.text


async def test_a_misconfigured_account_origin_cannot_use_a_shipped_client(app, store, plugin, provider, hub,
                                                                          monkeypatch):
    plugin.manifest = _manifest(client_id="shipped-1")
    monkeypatch.setattr(owner_auth.settings, "account_browser_origin", "http://hobbycoders.com")
    async with _client(app) as client:
        response = await _start_raw(client)
        assert response.status_code == 409
        assert response.json()["detail"] == plugin_oauth._MESSAGES["relay_unavailable"]
        assert hub.calls == [] and api._pending == {}
        status = (await client.get("/api/v1/plugins/oauth/status", params={"plugin": PLUGIN})).json()
        assert status["relay_uri"] == "" and status["relay_available"] is False
        entry = status["services"][0]
        assert (entry["relay"], entry["relay_reason"], entry["return_address"]) == (
            "unavailable", "not_configured", CALLBACK)


@pytest.mark.parametrize("answer, status, detail", [
    (401, 409, plugin_oauth._MESSAGES["relay_unavailable"]),
    (403, 409, plugin_oauth._MESSAGES["relay_unavailable"]),
    (429, 429, api.TOO_MANY),
    (404, 502, api.HUB_FAILED),
    (409, 502, api.HUB_FAILED),
    (503, 502, api.HUB_FAILED),
    (None, 502, api.HUB_FAILED),  # not reached (timeout, TLS, DNS): no hub status
    (TimeoutError("timed out"), 502, api.HUB_FAILED),
    ({"relay_uri": "https://evil.example/browser/plugin-oauth/callback"}, 502, api.HUB_FAILED),
    ({"relay_uri": RELAY + "/"}, 502, api.HUB_FAILED),
    ({}, 502, api.HUB_FAILED),
])
async def test_a_failed_hub_registration_leaves_nothing_pending(app, store, plugin, provider, hub, caplog,
                                                                 started_requests, answer, status, detail):
    caplog.set_level(logging.DEBUG)
    plugin.manifest = _manifest(client_id="shipped-1")
    if answer is None:
        answer = account_hub.HubResponseError("Account hub authorization unavailable", None)
    hub.answer = answer
    async with _client(app) as client:
        response = await _start_raw(client)
    assert response.status_code == status and response.json() == {"detail": detail}
    assert "set-cookie" not in response.headers
    assert len(hub.calls) == 1 and api._pending == {} and provider.calls == []
    assert "evil.example" not in response.text
    worker_logs = "\n".join(r.getMessage() for r in caplog.records if BASE not in r.getMessage())
    assert "Plugin sign-in relay registration" in worker_logs
    assert len(started_requests) == 1
    for secret in _secrets_of(started_requests) + [hub.calls[0][3]["state_hash"]]:
        assert secret not in response.text and secret not in worker_logs


async def test_owner_and_registered_clients_never_use_the_relay(app, store, plugin, provider, hub):
    # The owner's client wins over a shipped one and returns to the worker.
    plugin.manifest = _manifest(client_id="shipped-1")
    async with _client(app) as client:
        await _configure(client)
        started = await _sign_in(client)
        assert started["redirect_uri"] == CALLBACK and started["relayed"] is False
        assert started["return_origin"] == BASE
        assert _query(started["authorization_url"])["redirect_uri"] == CALLBACK
        assert provider.calls[-1][1]["redirect_uri"] == CALLBACK
        entry = await _status(client)
        assert (entry["relay"], entry["relay_reason"], entry["return_address"]) == ("not_used", "", CALLBACK)
    plugin.manifest = _manifest(registration_url=REGISTER)
    store.clear()
    async with _client(app) as client:
        started = await _sign_in(client)
        assert started["redirect_uri"] == CALLBACK and started["relayed"] is False
        assert provider.calls[-2] == (REGISTER, {
            "client_name": "AI Shuffle", "redirect_uris": [CALLBACK], "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
            "scope": "zone:read"})
        entry = await _status(client)
        assert (entry["relay"], entry["return_address"]) == ("not_used", CALLBACK)
    # Unlinked does not matter to them either.
    hub.binding = None
    async with _client(app) as client:
        assert (await _start_raw(client)).status_code == 200
    assert hub.calls == []


async def test_status_reports_the_relay_for_each_source(app, store, plugin, provider, hub):
    async with _client(app) as client:
        plugin.manifest = _manifest()
        status = (await client.get("/api/v1/plugins/oauth/status", params={"plugin": PLUGIN})).json()
        assert status["redirect_uri"] == CALLBACK and status["relay_uri"] == RELAY
        assert status["relay_available"] is True
        entry = status["services"][0]
        assert (entry["client_source"], entry["relay"], entry["relay_reason"], entry["return_address"]) == (
            "none", "not_used", "", CALLBACK)
        plugin.manifest = _manifest(client_id="shipped-1")
        entry = await _status(client)
        assert (entry["client_source"], entry["relay"], entry["relay_reason"], entry["return_address"]) == (
            "plugin", "used", "", RELAY)
        # Signed in through the relay: an unlinked worker keeps the sign-in
        # (refresh needs no redirect), only a new sign-in is unavailable.
        await _sign_in(client)
        hub.binding = None
        status = (await client.get("/api/v1/plugins/oauth/status", params={"plugin": PLUGIN})).json()
        entry = status["services"][0]
        assert (entry["state"], entry["reason"]) == ("signed_in", "")
        assert (entry["relay"], entry["relay_reason"]) == ("unavailable", "not_linked")
        assert status["relay_available"] is False
        plugin.manifest = _manifest(client_id="shipped-1", client_secret="x")
        entry = await _status(client)
        assert (entry["state"], entry["relay"], entry["return_address"]) == ("invalid", "not_used", CALLBACK)
    assert hub.calls and all(call[2] == "plugin-oauth/relays" for call in hub.calls)


@pytest.mark.parametrize("source, own, linked, relay, expected", [
    ("owner", "https://w.example/cb", True, RELAY, ("not_used", "")),
    ("registered", "https://w.example/cb", False, "", ("not_used", "")),
    ("none", "http://192.168.1.5/cb", False, "", ("not_used", "")),
    ("plugin", "https://w.example/cb", True, RELAY, ("used", "")),
    ("plugin", "http://127.0.0.1:8000/cb", True, RELAY, ("used", "")),
    ("plugin", "https://w.example/cb", False, RELAY, ("unavailable", "not_linked")),
    ("plugin", "http://192.168.1.5/cb", False, "", ("unavailable", "not_linked")),
    ("plugin", "http://192.168.1.5/cb", True, "", ("unavailable", "insecure_address")),
    ("plugin", "https://w.example/cb", True, "", ("unavailable", "not_configured")),
])
def test_relay_state(source, own, linked, relay, expected):
    assert plugin_oauth.relay_state(source, own, linked, relay) == expected


# ─── the real hub client, with a fake connection instead of the network ─────


class _Connection:
    """Stands in for ``account_hub._PinnedHTTPS``: records the request and
    answers ``status`` with ``body``, or raises ``error``."""

    sent: ClassVar[list] = []
    status: ClassVar[int] = 200
    body: ClassVar[dict] = {}
    error: ClassVar[BaseException | None] = None

    def __init__(self, host, timeout=None, context=None):
        self.host = host

    def request(self, method, path, body=None, headers=None):
        type(self).sent.append((self.host, method, path, json.loads(body), dict(headers)))
        if type(self).error is not None:
            raise type(self).error

    def getresponse(self):
        payload = json.dumps(type(self).body).encode()
        return SimpleNamespace(status=type(self).status, read=lambda n=-1: payload[:n],
                               getheader=lambda name: None)

    def close(self):
        pass


@pytest.mark.parametrize("status, error, expected", [
    (200, None, 200), (401, None, 409), (404, None, 502), (429, None, 429), (500, None, 502),
    (200, TimeoutError("timed out"), 502),
])
async def test_the_registration_rides_the_worker_hub_channel(app, store, plugin, provider, hub, monkeypatch,
                                                              caplog, started_requests, status, error, expected):
    """Through the real ``account_hub.call``: the worker's server secret as
    bearer, the documented path and body, and no secret in any log or answer."""
    caplog.set_level(logging.DEBUG)
    plugin.manifest = _manifest(client_id="shipped-1")
    _Connection.sent, _Connection.status, _Connection.error = [], status, error
    _Connection.body = {"relay_uri": RELAY, "expires_at": "2026-10-04T00:10:00.000Z"}
    hub.binding = {"server_id": SERVER_ID, "active": True, "hub_url": account_hub.configured_origin()}
    monkeypatch.setattr(account_hub, "call", REAL_HUB_CALL)
    monkeypatch.setattr(account_hub, "_PinnedHTTPS", _Connection)
    monkeypatch.setattr(account_hub, "secret_for", lambda binding: SERVER_SECRET)
    monkeypatch.setattr(account_hub, "_paused_until", {})
    async with _client(app) as client:
        response = await _start_raw(client)
    assert response.status_code == expected, response.text
    host, method, path, body, headers = _Connection.sent[0]
    assert (host, method, path) == ("hobbycoders.com", "POST", f"/v1/servers/{SERVER_ID}/plugin-oauth/relays")
    assert headers["Authorization"] == "Bearer " + SERVER_SECRET
    assert sorted(body) == ["provider_host", "return_origin", "service", "state_hash"]
    assert (expected == 200) == bool(api._pending)
    worker_logs = "\n".join(r.getMessage() for r in caplog.records if BASE not in r.getMessage())
    # A started sign-in hands the state to the browser only inside the
    # provider's authorize URL; nothing else carries it.
    answer = dict(response.json())
    answer.pop("authorization_url", None)
    for text in (json.dumps(answer), worker_logs, json.dumps(body)):
        assert SERVER_SECRET not in text
        for secret in _secrets_of(started_requests):
            assert secret not in text
