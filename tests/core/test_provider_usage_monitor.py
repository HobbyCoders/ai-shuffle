"""OpenRouter model-key snapshots and provider refresh scheduling.

The inference key only reads /key. Account ledgers use the independent
management-key reader covered in test_openrouter_account_usage.py.
"""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.provider_usage import (
    ProviderUsageMonitor,
    _openrouter_limit_resets_at,
    _openrouter_windows_and_credits,
)


# ---------------------------------------------------------------------------
# _openrouter_windows_and_credits
# ---------------------------------------------------------------------------

class TestRefreshScheduling:

    @pytest.mark.asyncio
    async def test_failure_finishes_and_is_throttled(self):
        monitor = ProviderUsageMonitor()
        with patch.object(monitor, "_poll_providers", new=AsyncMock(side_effect=RuntimeError)):
            await monitor.poll_once()
        assert not monitor.refreshing
        assert monitor.request_refresh() is None

    @pytest.mark.asyncio
    async def test_provider_jobs_are_concurrent_and_bounded(self):
        monitor = ProviderUsageMonitor()
        entered, release = asyncio.Event(), asyncio.Event()
        active = 0
        peak = 0

        async def poll(row):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if active == 4:
                entered.set()
            await release.wait()
            active -= 1

        rows = [{"id": str(i), "provider_type": "grok"} for i in range(8)]
        with patch("app.db.database.get_enabled_model_providers", return_value=rows), patch.object(
            monitor, "_poll_grok_provider", new=AsyncMock(side_effect=poll)
        ), patch.object(monitor, "_poll_fal", new=AsyncMock()):
            task = monitor.request_refresh()
            try:
                await asyncio.wait_for(entered.wait(), 1)
            finally:
                release.set()
                await task
        assert peak == 4


class TestOpenrouterWindowsAndCredits:
    def test_non_null_limit_produces_one_credit_limit_window(self):
        data = {
            "limit": 10.0,
            "limit_remaining": 5.0,
            "usage": 5.0,
            "usage_daily": 0.10,
            "usage_weekly": 1.5,
            "usage_monthly": 5.0,
            "is_free_tier": False,
            "label": "my-key",
        }
        windows, credits = _openrouter_windows_and_credits(data)

        assert windows == [
            {"type": "credit_limit", "utilization": 50.0, "resets_at": None}
        ]
        assert credits == {
            "usage": 5.0,
            "usage_daily": 0.10,
            "usage_weekly": 1.5,
            "usage_monthly": 5.0,
            "limit": 10.0,
            "limit_remaining": 5.0,
            "is_free_tier": False,
        }

    def test_utilization_is_clamped_to_100(self):
        data = {"limit": 10.0, "usage": 25.0}
        windows, _ = _openrouter_windows_and_credits(data)
        assert windows[0]["utilization"] == 100.0

    def test_null_limit_produces_empty_windows_but_credits_populated(self):
        data = {
            "limit": None,
            "usage": 3.10,
            "usage_daily": 0.05,
            "usage_weekly": 0.80,
            "usage_monthly": 3.10,
            "is_free_tier": True,
        }
        windows, credits = _openrouter_windows_and_credits(data)

        assert windows == []
        assert credits["usage"] == 3.10
        assert credits["usage_daily"] == 0.05
        assert credits["usage_weekly"] == 0.80
        assert credits["usage_monthly"] == 3.10
        assert credits["limit"] is None
        assert credits["is_free_tier"] is True

    def test_zero_or_negative_limit_is_treated_as_unlimited(self):
        windows, credits = _openrouter_windows_and_credits({"limit": 0, "usage": 1.0})
        assert windows == []
        assert credits["limit"] == 0.0


# ---------------------------------------------------------------------------
# ProviderUsageMonitor.poll_once
# ---------------------------------------------------------------------------

@pytest.fixture
def monitor():
    return ProviderUsageMonitor()


class TestPollOnce:

    @pytest.mark.asyncio
    async def test_polls_openrouter_grok_and_chatgpt_but_not_openai_api_rows(self, monitor):
        rows = [
            {"id": "p-chatgpt", "provider_type": "chatgpt", "base_url": "https://x"},
            {"id": "p-or", "provider_type": "openrouter", "base_url": "https://openrouter.ai/api/v1"},
            {"id": "p-grok", "provider_type": "grok", "auth_mode": "grok"},
            {"id": "p-openai", "provider_type": "openai", "base_url": "https://api.openai.com/v1"},
            {"id": "p-xai", "provider_type": "xai", "auth_mode": "api"},
        ]
        with patch("app.db.database.get_enabled_model_providers", return_value=rows), \
             patch.object(monitor, "_poll_provider", new=AsyncMock()) as poll_provider, \
             patch.object(monitor, "_poll_grok_provider", new=AsyncMock()) as poll_grok, \
             patch.object(monitor, "_poll_codex_provider", new=AsyncMock()) as poll_codex, \
             patch.object(monitor, "_poll_fal", new=AsyncMock()) as poll_fal:
            await monitor.poll_once()

        poll_provider.assert_called_once_with(rows[1])
        poll_grok.assert_called_once_with(rows[2])
        poll_codex.assert_called_once_with(rows[0])
        poll_fal.assert_called_once()

    @pytest.mark.asyncio
    async def test_provider_read_failure_does_not_raise(self, monitor):
        with patch(
            "app.db.database.get_enabled_model_providers",
            side_effect=RuntimeError("db down"),
        ), patch.object(monitor, "_poll_fal", new=AsyncMock()) as poll_fal:
            await monitor.poll_once()  # must not raise
        # fal is independent of the model-provider list.
        poll_fal.assert_called_once()


# ---------------------------------------------------------------------------
# ProviderUsageMonitor._poll_provider
# ---------------------------------------------------------------------------

def _fake_httpx(status_code=200, json_body=None, raise_exc=None):
    """Build a patch target for httpx.AsyncClient used as an async ctx manager."""
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_body if json_body is not None else {}

    client = MagicMock()
    if raise_exc is not None:
        client.get = AsyncMock(side_effect=raise_exc)
    else:
        client.get = AsyncMock(return_value=resp)

    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=client)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=ctx)


_KEY_RESPONSE = {
    "data": {
        "label": "my-key",
        "limit": 10.0,
        "limit_remaining": 7.0,
        "limit_reset": "monthly",
        "usage": 3.0,
        "usage_daily": 0.10,
        "usage_weekly": 1.0,
        "usage_monthly": 3.0,
        "is_free_tier": False,
        # Not in the allowlist — must never reach `raw`.
        "key": "sk-or-super-secret",
    }
}

_CREDITS_RESPONSE = {
    "data": {
        "total_credits": 25.0,
        "total_usage": 4.25,
    }
}

_PROVIDER_ROW = {
    "id": "prov-or-1",
    "provider_type": "openrouter",
    "base_url": "https://openrouter.ai/api/v1",
    "auth_token": "enc:whatever",
}


class TestPollProvider:
    @pytest.mark.asyncio
    async def test_upserts_normalized_snapshot_on_200(self, monitor):
        upsert = MagicMock()
        with patch(
            "app.core.provider_usage._decrypt_provider_auth_token",
            return_value="sk-or-super-secret",
        ), patch(
            "app.core.provider_usage.httpx.AsyncClient", _fake_httpx(200, _KEY_RESPONSE)
        ), patch("app.db.database.upsert_provider_usage_snapshot", upsert):
            await monitor._poll_provider(_PROVIDER_ROW)

        upsert.assert_called_once()
        args, kwargs = upsert.call_args
        provider_id, provider_type, plan_type, windows, credits, raw, fetched_at = args
        assert provider_id == "prov-or-1"
        assert provider_type == "openrouter"
        assert plan_type is None
        # The key's monthly limit resets at the start of next month (UTC).
        assert windows == [{"type": "credit_limit", "utilization": 30.0,
                            "resets_at": _openrouter_limit_resets_at("monthly")}]
        assert credits["usage"] == 3.0
        assert credits["usage_monthly"] == 3.0
        assert fetched_at is not None

        # Raw whitelist enforcement: the key must never appear anywhere in `raw`.
        assert "key" not in raw
        assert "sk-or-super-secret" not in raw.values()
        assert raw["label"] == "my-key"
        assert raw["limit"] == 10.0

    @pytest.mark.asyncio
    async def test_model_key_is_only_sent_to_key_endpoint(self, monitor):
        calls = []

        def _client_factory(*args, **kwargs):
            async def _get(url, headers=None):
                calls.append((url, headers))
                resp = MagicMock()
                resp.status_code = 200
                resp.json.return_value = (
                    _CREDITS_RESPONSE if url.endswith("/credits") else _KEY_RESPONSE
                )
                return resp

            fake_ctx = MagicMock()
            client = MagicMock()
            client.get = AsyncMock(side_effect=_get)
            fake_ctx.__aenter__ = AsyncMock(return_value=client)
            fake_ctx.__aexit__ = AsyncMock(return_value=False)
            return fake_ctx

        with patch(
            "app.core.provider_usage._decrypt_provider_auth_token",
            return_value="sk-or-super-secret",
        ), patch(
            "app.core.provider_usage.httpx.AsyncClient", side_effect=_client_factory
        ), patch("app.db.database.upsert_provider_usage_snapshot", MagicMock()):
            await monitor._poll_provider(_PROVIDER_ROW)

        auth = {"Authorization": "Bearer sk-or-super-secret"}
        assert calls == [
            ("https://openrouter.ai/api/v1/key", auth),
        ]

    @pytest.mark.asyncio
    async def test_non_200_does_not_raise_and_does_not_upsert(self, monitor):
        upsert = MagicMock()
        with patch(
            "app.core.provider_usage._decrypt_provider_auth_token",
            return_value="sk-or-super-secret",
        ), patch(
            "app.core.provider_usage.httpx.AsyncClient", _fake_httpx(401, {})
        ), patch("app.db.database.upsert_provider_usage_snapshot", upsert):
            await monitor._poll_provider(_PROVIDER_ROW)

        upsert.assert_not_called()

    @pytest.mark.asyncio
    async def test_network_exception_does_not_raise_and_does_not_upsert(self, monitor):
        upsert = MagicMock()
        with patch(
            "app.core.provider_usage._decrypt_provider_auth_token",
            return_value="sk-or-super-secret",
        ), patch(
            "app.core.provider_usage.httpx.AsyncClient",
            _fake_httpx(raise_exc=ConnectionError("boom")),
        ), patch("app.db.database.upsert_provider_usage_snapshot", upsert):
            await monitor._poll_provider(_PROVIDER_ROW)  # must not raise

        upsert.assert_not_called()

    @pytest.mark.asyncio
    async def test_decrypt_failure_does_not_raise_and_does_not_upsert(self, monitor):
        upsert = MagicMock()
        with patch(
            "app.core.provider_usage._decrypt_provider_auth_token",
            side_effect=ValueError("decryption failed"),
        ), patch("app.db.database.upsert_provider_usage_snapshot", upsert):
            await monitor._poll_provider(_PROVIDER_ROW)  # must not raise

        upsert.assert_not_called()


    @pytest.mark.asyncio
    async def test_key_never_appears_in_any_log_record(self, monitor, caplog):
        secret = "sk-or-super-secret-value"
        with patch(
            "app.core.provider_usage._decrypt_provider_auth_token", return_value=secret
        ), patch(
            "app.core.provider_usage.httpx.AsyncClient", _fake_httpx(401, {})
        ), patch("app.db.database.upsert_provider_usage_snapshot", MagicMock()):
            with caplog.at_level(logging.DEBUG):
                await monitor._poll_provider(_PROVIDER_ROW)

        assert secret not in caplog.text
