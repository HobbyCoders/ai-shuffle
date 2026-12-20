"""GPT-Live-1.2 on an OpenAI API key and on a ChatGPT subscription login.

Each gated API version is checked on its own, per key; the subscription
version is never funded by a key, never switched to 1.1, and sent upstream by
its own id.
"""
import json
from unittest.mock import AsyncMock

import pytest

from app.core import encryption, voice_availability
from app.core.voice_models import (
    CODEX_12_MODEL, CODEX_MODEL, CODEX_VOICES, LIVE_11_MODEL, LIVE_12_MODEL, LIVE_12_VOICES, LIVE_MODEL,
    LIVE_VOICES, voices_for,
)
from tests.api.test_voice_api import RAW_KEY, VOICE_ROOT, VOICE_SETTINGS, _enable_voice, _make_provider
from tests.helpers import unlock_encryption

NEW_VOICES = ("tanyang", "bailin", "senda", "lino", "yaz", "orkun", "sandeul", "aabha", "yomna", "nader")
OTHER_KEY = "other-test-key"
REAL_FETCH_STATUS = voice_availability._fetch_status  # Before conftest replaces it.


def _api_key_provider(mock_db, provider_id="prov-openai", name="OpenAI", key=RAW_KEY, enabled=True):
    unlock_encryption(mock_db)
    return _make_provider(provider_id, name=name, auth_token=encryption.encrypt_value(key), enabled=enabled)


def _two_api_keys(mock_db, monkeypatch):
    """Two OpenAI keys that can each fund a call: A sorts first, B does not.

    Built-in keys normally keep one active account per slot (a pin on the other
    row follows the active one). With that rule lifted here, both rows stay
    eligible, so the tests pin the explicit-key and saved-pin rules themselves.
    """
    from app.db import model_provider_slots, model_providers
    real_slot = model_provider_slots.model_provider_slot

    def slot(row):
        return None if row.get("provider_type") == "openai" and not row.get("auth_mode") else real_slot(row)

    monkeypatch.setattr(model_provider_slots, "model_provider_slot", slot)
    monkeypatch.setattr(model_providers, "model_provider_slot", slot)
    a = _api_key_provider(mock_db, "key-a", name="A key")
    b = _make_provider("key-b", name="B key", auth_token=encryption.encrypt_value(OTHER_KEY))
    return a, b


def _subscription_provider(provider_id="prov-sub"):
    from app.db import database
    _make_provider(provider_id, provider_type="chatgpt", auth_token=None, auth_mode="chatgpt")
    database.update_model_provider(provider_id, codex_access_token="fake-stored-token")
    return provider_id


def _access(monkeypatch, grants):
    """``grants``: {(key, model): status}; anything else answers 404. Records lookups."""
    calls = []

    async def fetch(api_key, model=LIVE_11_MODEL):
        calls.append((api_key, model))
        return grants.get((api_key, model), 404)

    voice_availability.clear_cache()
    monkeypatch.setattr(voice_availability, "_fetch_status", fetch)
    return calls


def _engine_ids(body):
    return [engine["id"] for engine in body["voice_engines"]]


class TestRegistry:
    def test_voices_per_engine(self):
        assert LIVE_12_VOICES == LIVE_VOICES + NEW_VOICES
        assert voices_for(LIVE_12_MODEL) == LIVE_12_VOICES
        for model in (LIVE_MODEL, LIVE_11_MODEL):
            assert not set(NEW_VOICES) & set(voices_for(model))
        # The new API voices are not subscription voices.
        assert voices_for(CODEX_12_MODEL) == voices_for(CODEX_MODEL) == CODEX_VOICES

    def test_api_and_subscription_funding_never_cross(self):
        from app.api.voice import provider_matches_model
        key = {"id": "k", "provider_type": "openai", "auth_token": "x"}
        login = {"id": "s", "provider_type": "chatgpt", "auth_mode": "chatgpt"}
        assert provider_matches_model(key, LIVE_12_MODEL) and not provider_matches_model(login, LIVE_12_MODEL)
        assert provider_matches_model(login, CODEX_12_MODEL) and not provider_matches_model(key, CODEX_12_MODEL)


class TestSettingsAccess:
    @pytest.mark.parametrize("grant_11,grant_12", [(False, False), (True, False), (False, True), (True, True)])
    def test_each_version_is_offered_on_its_own_answer(self, authenticated_client, mock_db, monkeypatch, grant_11, grant_12):
        _api_key_provider(mock_db)
        grants = {(RAW_KEY, LIVE_11_MODEL): 200 if grant_11 else 404, (RAW_KEY, LIVE_12_MODEL): 200 if grant_12 else 404}
        calls = _access(monkeypatch, grants)
        body = authenticated_client.get(VOICE_SETTINGS).json()
        expected = ["gpt-live-1", *([LIVE_11_MODEL] if grant_11 else []), *([LIVE_12_MODEL] if grant_12 else []),
                    "grok-voice-latest", "grok-voice-supergrok", CODEX_MODEL, CODEX_12_MODEL]
        assert _engine_ids(body) == expected
        labels = {engine["id"]: (engine["label"], engine["funding"]) for engine in body["voice_engines"]}
        assert labels[CODEX_12_MODEL] == ("GPT-Live-1.2 · ChatGPT subscription", "chatgpt")
        if grant_12:
            assert labels[LIVE_12_MODEL] == ("GPT-Live-1.2", "openai")
        assert sorted(calls) == sorted([(RAW_KEY, LIVE_11_MODEL), (RAW_KEY, LIVE_12_MODEL)])

        save = authenticated_client.put(VOICE_SETTINGS, json={"voice_model": LIVE_12_MODEL, "voice_voice": "tanyang"})
        if grant_12:
            assert save.status_code == 200, save.text
            assert (save.json()["voice_model"], save.json()["voice_voice"]) == (LIVE_12_MODEL, "tanyang")
            assert [v["id"] for v in save.json()["model_details"]["voices"]] == list(LIVE_12_VOICES)
        else:
            assert save.status_code == 400
            assert save.json()["detail"] == "GPT-Live-1.2 isn't available for this OpenAI API key yet."

    def test_access_follows_the_key_on_the_pinned_row(self, authenticated_client, mock_db, monkeypatch):
        from app.db import database
        pid = _api_key_provider(mock_db)
        calls = _access(monkeypatch, {(RAW_KEY, LIVE_12_MODEL): 200, (OTHER_KEY, LIVE_11_MODEL): 200})
        c = authenticated_client
        assert c.put(VOICE_SETTINGS, json={"voice_provider_id": pid}).status_code == 200
        body = c.get(VOICE_SETTINGS).json()
        assert LIVE_12_MODEL in _engine_ids(body) and LIVE_11_MODEL not in _engine_ids(body)
        assert c.put(VOICE_SETTINGS, json={"voice_model": LIVE_12_MODEL}).status_code == 200
        # A re-entered key is looked up again for each version, despite the cache.
        database.update_model_provider(pid, auth_token=encryption.encrypt_value(OTHER_KEY))
        body = c.get(VOICE_SETTINGS).json()
        assert LIVE_11_MODEL in _engine_ids(body) and LIVE_12_MODEL not in _engine_ids(body)
        assert body["voice_model"] == LIVE_MODEL  # The saved 1.2 choice falls back on this key.
        assert {(OTHER_KEY, LIVE_11_MODEL), (OTHER_KEY, LIVE_12_MODEL)} <= set(calls)
        assert database.get_system_setting("voice_model") == LIVE_12_MODEL
        refused = c.put(VOICE_SETTINGS, json={"voice_model": LIVE_12_MODEL})
        assert refused.status_code == 400

    def test_new_voices_are_refused_on_other_engines(self, authenticated_client, mock_db, monkeypatch):
        _api_key_provider(mock_db)
        _access(monkeypatch, {(RAW_KEY, LIVE_11_MODEL): 200, (RAW_KEY, LIVE_12_MODEL): 200})
        c = authenticated_client
        for model in (LIVE_MODEL, LIVE_11_MODEL, CODEX_MODEL, CODEX_12_MODEL):
            assert c.put(VOICE_SETTINGS, json={"voice_model": model, "voice_voice": "tanyang"}).status_code == 400

    def test_saved_12_choice_falls_back_and_keeps_its_voice(self, authenticated_client, mock_db, monkeypatch):
        from app.db import database
        _api_key_provider(mock_db)
        _access(monkeypatch, {(RAW_KEY, LIVE_12_MODEL): 200})
        c = authenticated_client
        assert c.put(VOICE_SETTINGS, json={"voice_model": LIVE_12_MODEL, "voice_voice": "nader"}).status_code == 200
        c.put(VOICE_SETTINGS, json={"voice_options": {"instructions": "Hello"}, "voice_options_model": LIVE_12_MODEL})

        _access(monkeypatch, {})
        body = c.get(VOICE_SETTINGS).json()
        # Not available now: GPT Live 1 with its default voice, shared options.
        assert (body["voice_model"], body["voice_voice"]) == (LIVE_MODEL, "marin")
        assert body["voice_options"]["instructions"] == "Hello"
        # A provider-only save while falling back keeps the stored 1.2 choice and voice.
        assert c.put(VOICE_SETTINGS, json={"voice_provider_id": None}).status_code == 200
        assert database.get_system_setting("voice_model") == LIVE_12_MODEL
        assert database.get_system_setting("voice_voice") == "nader"

        _access(monkeypatch, {(RAW_KEY, LIVE_12_MODEL): 200})
        body = c.get(VOICE_SETTINGS).json()
        assert (body["voice_model"], body["voice_voice"]) == (LIVE_12_MODEL, "nader")

    @pytest.mark.parametrize("b_status", [200, 404])
    def test_model_and_provider_save_keeps_the_saved_12_voice(self, authenticated_client, mock_db, monkeypatch, b_status):
        """Saved 1.2/senda on A, A loses access: re-saving 1.2 on B keeps senda."""
        from app.db import database
        a, b = _two_api_keys(mock_db, monkeypatch)
        _access(monkeypatch, {(RAW_KEY, LIVE_12_MODEL): 200, (OTHER_KEY, LIVE_12_MODEL): 200})
        c = authenticated_client
        assert c.put(VOICE_SETTINGS, json={"voice_model": LIVE_12_MODEL, "voice_provider_id": a,
                                           "voice_voice": "senda"}).status_code == 200
        _access(monkeypatch, {(OTHER_KEY, LIVE_12_MODEL): b_status})
        assert c.get(VOICE_SETTINGS).json()["voice_voice"] == "marin"  # Falling back on A for now.
        saved = c.put(VOICE_SETTINGS, json={"voice_model": LIVE_12_MODEL, "voice_provider_id": b})
        if b_status == 404:
            assert saved.status_code == 400  # B cannot use 1.2 either: nothing is written.
            assert database.get_system_setting("voice_provider_id") == a
        else:
            assert saved.status_code == 200, saved.text
            body = saved.json()
            assert (body["voice_model"], body["voice_voice"], body["voice_provider_id"]) == (LIVE_12_MODEL, "senda", b)
        assert database.get_system_setting("voice_model") == LIVE_12_MODEL
        assert database.get_system_setting("voice_voice") == "senda"

    @pytest.mark.parametrize("stored,voice", [(CODEX_MODEL, "juniper"), (LIVE_MODEL, "quartz")])
    def test_existing_saved_settings_are_unchanged(self, authenticated_client, mock_db, stored, voice):
        from app.db import database
        if stored == CODEX_MODEL:
            _subscription_provider()
        database.set_system_setting("voice_model", stored)
        database.set_system_setting("voice_voice", voice)
        body = authenticated_client.get(VOICE_SETTINGS).json()
        assert (body["voice_model"], body["voice_voice"]) == (stored, voice)

    def test_subscription_12_is_its_own_choice_with_shared_options(self, authenticated_client, mock_db):
        from app.db import database
        sub = _subscription_provider()
        c = authenticated_client
        c.put(VOICE_SETTINGS, json={"voice_model": CODEX_MODEL})
        c.put(VOICE_SETTINGS, json={"voice_options": {"instructions": "Be brief."}, "voice_options_model": CODEX_MODEL})
        saved = c.put(VOICE_SETTINGS, json={"voice_model": CODEX_12_MODEL, "voice_provider_id": sub, "voice_voice": "sol"})
        assert saved.status_code == 200, saved.text
        body = saved.json()
        assert (body["voice_model"], body["voice_voice"], body["voice_provider_id"]) == (CODEX_12_MODEL, "sol", sub)
        assert body["voice_options"]["instructions"] == "Be brief."
        assert body["model_details"]["label"] == "GPT-Live-1.2 · ChatGPT subscription"
        assert body["model_details"]["preview_note"].startswith("Uses your ChatGPT subscription login.")
        assert database.get_system_setting("voice_model") == CODEX_12_MODEL
        # An API key cannot fund it.
        _api_key_provider(mock_db)
        assert c.put(VOICE_SETTINGS, json={"voice_provider_id": "prov-openai"}).status_code == 400


class TestCallBinding:
    @pytest.mark.parametrize("status,model,voice", [(404, LIVE_MODEL, "marin"), (200, LIVE_12_MODEL, "tanyang")])
    def test_new_session_checks_the_funding_key_for_12(self, authenticated_client, mock_db, monkeypatch, status, model, voice):
        from app.api import voice as voice_api
        from app.db import database
        pinned = _api_key_provider(mock_db)
        other = _api_key_provider(mock_db, "other-key", name="Other", key=OTHER_KEY, enabled=False)
        _access(monkeypatch, {(RAW_KEY, LIVE_12_MODEL): 200})
        c = authenticated_client
        assert c.put(VOICE_SETTINGS, json={"voice_model": LIVE_12_MODEL, "voice_provider_id": pinned,
                                           "voice_voice": "tanyang"}).status_code == 200
        database.set_model_provider_enabled(other, True)
        _enable_voice()
        calls = _access(monkeypatch, {(RAW_KEY, LIVE_12_MODEL): 200, (OTHER_KEY, LIVE_12_MODEL): status})
        monkeypatch.setattr(voice_api, "_mint_client_secret", AsyncMock(side_effect=AssertionError("no WebRTC mint")))
        response = c.post(f"{VOICE_ROOT}/sessions", json={"provider_id": other, "model": "sonnet"})
        assert response.status_code == 200, response.text
        assert response.json()["model"] == model
        binding = json.loads(database.get_session(response.json()["session_id"])["voice_config"])
        # Without access the call runs GPT Live 1, on a voice that engine has.
        assert (binding["model"], binding["voice"], binding["provider_id"]) == (model, voice, other)
        assert (OTHER_KEY, LIVE_12_MODEL) in calls and (OTHER_KEY, LIVE_11_MODEL) not in calls
        assert database.get_system_setting("voice_model") == LIVE_12_MODEL

    @pytest.mark.parametrize("route", ["create", "attach"])
    @pytest.mark.parametrize("a_status,b_status,requested,expected", [
        # The explicit key decides, whichever way the saved pin's access went.
        (404, 200, "key-b", (LIVE_12_MODEL, "senda", "key-b")),
        (200, 404, "key-b", (LIVE_MODEL, "marin", "key-b")),
        # Without one, the saved pin funds the call and its answer applies.
        (404, 200, None, (LIVE_MODEL, "marin", "key-a")),
        (200, 404, None, (LIVE_12_MODEL, "senda", "key-a")),
    ])
    def test_new_call_checks_12_on_the_key_that_funds_it(
        self, authenticated_client, mock_db, monkeypatch, route, a_status, b_status, requested, expected,
    ):
        from app.api import voice as voice_api
        from app.db import database
        a, _ = _two_api_keys(mock_db, monkeypatch)
        _access(monkeypatch, {(RAW_KEY, LIVE_12_MODEL): 200})
        c = authenticated_client
        assert c.put(VOICE_SETTINGS, json={"voice_model": LIVE_12_MODEL, "voice_provider_id": a,
                                           "voice_voice": "senda"}).status_code == 200
        _enable_voice()
        calls = _access(monkeypatch, {(RAW_KEY, LIVE_12_MODEL): a_status, (OTHER_KEY, LIVE_12_MODEL): b_status})
        monkeypatch.setattr(voice_api, "_mint_client_secret", AsyncMock(side_effect=AssertionError("no WebRTC mint")))
        body = {"provider_id": requested} if requested else {}
        if route == "create":
            response = c.post(f"{VOICE_ROOT}/sessions", json={**body, "model": "sonnet"})
            session_id = response.json().get("session_id")
        else:
            session_id = "chat"
            database.create_session(session_id, "default", mode="chat")
            response = c.post(f"{VOICE_ROOT}/sessions/{session_id}/attach", json=body)
        assert response.status_code == 200, response.text
        assert response.json()["model"] == expected[0]
        binding = json.loads(database.get_session(session_id)["voice_config"])
        assert (binding["model"], binding["voice"], binding["provider_id"]) == expected
        funding_key = OTHER_KEY if requested else RAW_KEY
        assert (funding_key, LIVE_12_MODEL) in calls and (funding_key, LIVE_11_MODEL) not in calls
        # Settings are untouched: the saved choice and pin stay for the next call.
        assert [database.get_system_setting(k) for k in ("voice_model", "voice_voice", "voice_provider_id")] == [
            LIVE_12_MODEL, "senda", a]

    @pytest.mark.asyncio
    async def test_attach_binding_rechecks_the_voice_on_fallback(self, mock_db, monkeypatch):
        from app.api import voice as voice_api
        pid = _api_key_provider(mock_db)
        _access(monkeypatch, {})
        settings = {"voice_model": LIVE_12_MODEL, "voice_voice": "yomna", "voice_provider_id": pid, "voice_options": {}}
        binding, row, _ = await voice_api._bind_new_call({"id": "s", "mode": "chat"}, settings, None)
        assert (binding["model"], binding["voice"], row["id"]) == (LIVE_MODEL, "marin", pid)
        _access(monkeypatch, {(RAW_KEY, LIVE_12_MODEL): 200})
        binding, _, _ = await voice_api._bind_new_call({"id": "s", "mode": "chat"}, settings, None)
        assert (binding["model"], binding["voice"]) == (LIVE_12_MODEL, "yomna")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("model", [CODEX_MODEL, CODEX_12_MODEL])
    async def test_subscription_versions_are_never_swapped(self, monkeypatch, model):
        from app.api import voice as voice_api
        calls = _access(monkeypatch, {})
        assert await voice_api._available_call_model(model, {"id": "sub"}, "") == model
        assert calls == []

    def test_subscription_12_session_needs_the_login(self, authenticated_client, mock_db, monkeypatch):
        from app.api import voice as voice_api
        _enable_voice(voice_model=CODEX_12_MODEL, voice_voice="cove")
        _api_key_provider(mock_db)
        monkeypatch.setattr(voice_api, "_provider_api_key", AsyncMock(side_effect=AssertionError("no API-key fallback")))
        response = authenticated_client.post(f"{VOICE_ROOT}/sessions", json={"provider_id": "prov-openai", "model": "sonnet"})
        assert response.status_code == 400
        assert "There is no API-key fallback." in response.json()["detail"]

    def test_subscription_12_session_binds_its_own_engine(self, authenticated_client, mock_db, monkeypatch):
        from app.core.provider import fluid_credentials
        from app.db import database
        sub = _subscription_provider()
        _enable_voice(voice_model=CODEX_12_MODEL, voice_voice="viola", voice_provider_id=sub)
        monkeypatch.setattr("app.core.voice_dependencies.availability", lambda: (True, None))
        monkeypatch.setattr(fluid_credentials, "_load_codex_access_token", AsyncMock(return_value=("fake-token", None)))
        response = authenticated_client.post(f"{VOICE_ROOT}/sessions", json={"model": "sonnet", "profile_id": "default"})
        assert response.status_code == 200, response.text
        binding = json.loads(database.get_session(response.json()["session_id"])["voice_config"])
        assert (binding["model"], binding["voice"], binding["provider_id"]) == (CODEX_12_MODEL, "viola", sub)


class TestWire:
    @pytest.mark.parametrize("config,expected", [
        ({"voice": "cove"}, CODEX_MODEL),  # A binding from before 1.2.
        ({"model": CODEX_MODEL, "voice": "cove"}, CODEX_MODEL),
        ({"model": CODEX_12_MODEL, "voice": "cove"}, CODEX_12_MODEL),
    ])
    def test_subscription_session_sends_the_bound_id(self, config, expected):
        from app.core.voice_codex_transport import codex_session
        session = codex_session(config, {"instructions": ""}, [])
        assert session["model"] == expected and session["audio"]["output"]["voice"] == "cove"

    @pytest.mark.parametrize("model", [LIVE_12_MODEL, "gpt-live-1.3-codex", "arbitrary"])
    def test_subscription_session_refuses_other_ids(self, model):
        from app.core.voice_codex_transport import codex_session
        with pytest.raises(ValueError):
            codex_session({"model": model, "voice": "cove"}, {}, [])

    def test_api_live_session_sends_12_and_its_voice(self):
        from app.core.voice_stream import live_session_config
        session = live_session_config({"model": LIVE_12_MODEL, "voice": "aabha"}, [])
        assert session["model"] == LIVE_12_MODEL
        assert session["audio"]["output"]["voice"] == "aabha"
        assert live_session_config({"model": CODEX_12_MODEL, "voice": "cove"}, [])["model"] == LIVE_MODEL

    @pytest.mark.asyncio
    async def test_lookup_asks_for_12_and_caches_each_version_apart(self, monkeypatch):
        import httpx
        from app.core import http_client
        seen = []

        def handler(request):
            seen.append(str(request.url))
            return httpx.Response(200 if request.url.path.endswith(LIVE_12_MODEL) else 404, json={})

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        monkeypatch.setattr(http_client, "get_http_client", lambda: client)
        monkeypatch.setattr(voice_availability, "_fetch_status", REAL_FETCH_STATUS)
        voice_availability.clear_cache()
        assert await voice_availability.probe("p", "sk-test", LIVE_12_MODEL) is True
        assert await voice_availability.probe("p", "sk-test", LIVE_11_MODEL) is False
        assert await voice_availability.probe("p", "sk-test", LIVE_12_MODEL) is True  # Cached.
        assert await voice_availability.probe("p", "sk-test", CODEX_12_MODEL) is False  # Not an API gate.
        assert voice_availability.cached("p", LIVE_12_MODEL) and not voice_availability.cached("p", LIVE_11_MODEL)
        assert seen == ["https://api.openai.com/v1/models/gpt-live-1.2", "https://api.openai.com/v1/models/gpt-live-1.1"]
        await client.aclose()


class TestPreview:
    @pytest.mark.parametrize("status", [200, 404])
    def test_preview_checks_12_for_the_key(self, authenticated_client, mock_db, monkeypatch, status):
        from app.core import voice_preview
        _api_key_provider(mock_db)
        _access(monkeypatch, {(RAW_KEY, LIVE_12_MODEL): status})
        generate = AsyncMock(return_value=b"RIFF")
        monkeypatch.setattr(voice_preview, "generate_live_preview", generate)
        response = authenticated_client.post(f"{VOICE_ROOT}/preview", json={"voice": "lino", "model": LIVE_12_MODEL})
        if status == 200:
            assert response.status_code == 200, response.text
            generate.assert_awaited_once_with(RAW_KEY, "lino", LIVE_12_MODEL)
        else:
            assert response.status_code == 400
            assert response.json()["detail"] == "GPT-Live-1.2 isn't available for this OpenAI API key yet."
            generate.assert_not_called()

    @pytest.mark.parametrize("model", [CODEX_MODEL, CODEX_12_MODEL])
    def test_preview_uses_exact_login_and_model(self, authenticated_client, mock_db, monkeypatch, model):
        from app.core import voice_dependencies, voice_preview
        from app.core.provider import fluid_credentials
        _api_key_provider(mock_db)
        login = _subscription_provider()
        load = AsyncMock(return_value=("login-token", "account"))
        generate = AsyncMock(return_value=b"RIFF")
        monkeypatch.setattr(fluid_credentials, "_load_codex_access_token", load)
        monkeypatch.setattr(voice_preview, "_generate_codex", generate)
        body = {"model": model, "voice": "juniper", "provider_id": login}
        monkeypatch.setattr(voice_dependencies, "availability", lambda: (False, "Not ready"))
        assert authenticated_client.post(f"{VOICE_ROOT}/preview", json=body).status_code == 400
        monkeypatch.setattr(voice_dependencies, "availability", lambda: (True, None))
        for invalid in [dict(body, voice="marin"), dict(body, provider_id="prov-openai")]:
            assert authenticated_client.post(f"{VOICE_ROOT}/preview", json=invalid).status_code == 400
        load.assert_not_called()
        response = authenticated_client.post(f"{VOICE_ROOT}/preview", json=body)
        assert response.status_code == 200 and response.content == b"RIFF"
        assert "no-store" in response.headers["cache-control"]
        load.assert_awaited_once_with(login)
        generate.assert_awaited_once_with("login-token", "account", "juniper", model)

    def test_preview_never_swaps_a_disabled_login_for_the_active_one(self, authenticated_client, mock_db, monkeypatch):
        """A disabled login's id resolves to its active sibling for calls; a sample must not."""
        from app.core import voice_dependencies
        from app.core.provider import fluid_credentials
        _make_provider("prov-old", provider_type="chatgpt", auth_token=None, auth_mode="chatgpt", enabled=False)
        _subscription_provider()
        load = AsyncMock(side_effect=AssertionError("must not load another login"))
        monkeypatch.setattr(fluid_credentials, "_load_codex_access_token", load)
        monkeypatch.setattr(voice_dependencies, "availability", lambda: (True, None))
        response = authenticated_client.post(
            f"{VOICE_ROOT}/preview", json={"model": CODEX_12_MODEL, "voice": "cove", "provider_id": "prov-old"})
        assert response.status_code == 400
        assert response.json()["detail"] == "Select an active subscription login for the sample."
        load.assert_not_called()

    @pytest.mark.parametrize("model,voice", [(LIVE_MODEL, "lino"), (LIVE_11_MODEL, "lino"), (CODEX_12_MODEL, "cove")])
    def test_preview_refuses_other_engines_for_new_voices_and_subscriptions(self, authenticated_client, mock_db, monkeypatch, model, voice):
        _api_key_provider(mock_db)
        _access(monkeypatch, {(RAW_KEY, LIVE_11_MODEL): 200, (RAW_KEY, LIVE_12_MODEL): 200})
        response = authenticated_client.post(f"{VOICE_ROOT}/preview", json={"voice": voice, "model": model})
        assert response.status_code == 400
