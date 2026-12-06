"""Tests for the Codex usage-header normalizer + capture entrypoint
(app/core/provider_usage.py, Chunk U2).

Covers ``normalize_codex_headers`` (window-minutes mapping, resets_at
precedence, allowlist enforcement — a stray Authorization header must NEVER
reach ``raw``) and ``capture_codex_headers``/``_persist_codex_capture`` (fires
a fire-and-forget upsert; a failing DB write never raises out of the task).
"""

from unittest.mock import patch

import pytest

from app.core import provider_usage


# ---------------------------------------------------------------------------
# normalize_codex_headers — window mapping
# ---------------------------------------------------------------------------

class TestWindowTypeMapping:


    def test_primary_and_secondary_windows_mapped(self):
        headers = {
            "x-codex-primary-used-percent": "12.5",
            "x-codex-primary-window-minutes": "10080",
            "x-codex-secondary-used-percent": "80",
            "x-codex-secondary-window-minutes": "300",
        }
        u = provider_usage.normalize_codex_headers(headers)
        types = {w["type"] for w in u.windows}
        assert types == {"seven_day", "five_hour"}
        seven_day = next(w for w in u.windows if w["type"] == "seven_day")
        assert seven_day["utilization"] == 12.5
        five_hour = next(w for w in u.windows if w["type"] == "five_hour")
        assert five_hour["utilization"] == 80.0

    def test_generic_fallback_window_included(self):
        headers = {
            "x-codex-primary-used-percent": "5",
            "x-codex-primary-window-minutes": "60",
        }
        u = provider_usage.normalize_codex_headers(headers)
        assert u.windows == [
            {"type": "window_60m", "utilization": 5.0, "resets_at": None}
        ]

    def test_zero_window_minutes_omits_degenerate_window(self):
        # A valid weekly window plus a secondary that reports window-minutes: 0
        # (ChatGPT plus-plan) -> only the seven_day window is emitted.
        headers = {
            "x-codex-primary-used-percent": "12.5",
            "x-codex-primary-window-minutes": "10080",
            "x-codex-secondary-used-percent": "40",
            "x-codex-secondary-window-minutes": "0",
        }
        u = provider_usage.normalize_codex_headers(headers)
        assert [w["type"] for w in u.windows] == ["seven_day"]

    def test_missing_percent_or_minutes_omits_window(self):
        # No minutes header at all -> window omitted entirely.
        headers = {"x-codex-primary-used-percent": "5"}
        u = provider_usage.normalize_codex_headers(headers)
        assert u.windows == []


# ---------------------------------------------------------------------------
# _resets_at — absolute vs derived
# ---------------------------------------------------------------------------

class TestResetsAt:


    def test_window_uses_resets_at_precedence(self):
        headers = {
            "x-codex-primary-used-percent": "10",
            "x-codex-primary-window-minutes": "10080",
            "x-codex-primary-reset-at": "2026-08-01T00:00:00Z",
            "x-codex-primary-reset-after-seconds": "3600",
        }
        u = provider_usage.normalize_codex_headers(headers)
        assert u.windows[0]["resets_at"] == "2026-08-01T00:00:00Z"


# ---------------------------------------------------------------------------
# Allowlist enforcement (security hard invariant)
# ---------------------------------------------------------------------------

class TestAllowlistEnforcement:
    def test_authorization_header_never_reaches_raw(self):
        headers = {
            "authorization": "Bearer super-secret-token",
            "Authorization": "Bearer super-secret-token",
            "chatgpt-account-id": "acct-123",
            "cookie": "session=abc",
            "x-codex-plan-type": "pro",
        }
        u = provider_usage.normalize_codex_headers(headers)
        assert "authorization" not in u.raw
        assert "Authorization" not in u.raw
        assert "chatgpt-account-id" not in u.raw
        assert "cookie" not in u.raw
        for value in u.raw.values():
            assert "secret-token" not in str(value)
        assert u.raw == {"x-codex-plan-type": "pro"}


    def test_credits_parsed_from_headers(self):
        headers = {
            "x-codex-credits-has-credits": "true",
            "x-codex-credits-balance": "3.5",
            "x-codex-credits-unlimited": "false",
        }
        u = provider_usage.normalize_codex_headers(headers)
        assert u.credits == {"has_credits": True, "balance": 3.5, "unlimited": False}


# ---------------------------------------------------------------------------
# capture_codex_headers — fire-and-forget entrypoint
# ---------------------------------------------------------------------------

class TestCaptureCodexHeaders:


    async def test_persist_failure_never_raises(self):
        """A failing DB write inside _persist_codex_capture must not propagate."""
        with patch(
            # run_sync is a module-top from-import in provider_usage — patch
            # the consumer binding, not app.db.async_database.
            "app.core.provider_usage.run_sync",
            side_effect=RuntimeError("db exploded"),
        ):
            # Should not raise.
            await provider_usage._persist_codex_capture(
                "prov-3", {"x-codex-plan-type": "pro"}
            )

    async def test_persist_writes_normalized_snapshot(self):
        captured = {}

        async def _fake_run_sync(fn, *args, **kwargs):
            captured["fn"] = fn
            captured["args"] = args
            return None

        with patch("app.core.provider_usage.run_sync", side_effect=_fake_run_sync):
            await provider_usage._persist_codex_capture(
                "prov-4",
                {
                    "x-codex-plan-type": "pro",
                    "x-codex-primary-used-percent": "50",
                    "x-codex-primary-window-minutes": "10080",
                },
            )
        assert captured["fn"].__name__ == "upsert_provider_usage_snapshot"
        provider_id, provider_type, plan_type, windows, credits, raw, fetched_at = (
            captured["args"]
        )
        assert provider_id == "prov-4"
        assert provider_type == "chatgpt"
        assert plan_type == "pro"
        assert windows == [
            {"type": "seven_day", "utilization": 50.0, "resets_at": None}
        ]
        assert isinstance(fetched_at, int)
