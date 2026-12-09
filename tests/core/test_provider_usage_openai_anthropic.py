"""Tests for the OpenAI API-key passive header capture (#757).

Mirrors ``tests/core/test_provider_usage.py`` (the Codex U2 test module):
covers ``normalize_openai_headers`` (window
mapping, allowlist enforcement — no token ever reaches ``raw``) and the
``capture_openai_headers`` fire-and-forget
entrypoint (schedules a task, persists a normalized snapshot, never raises
on a DB failure). No live provider calls — every header dict here is
synthetic, built in-process.
"""

from unittest.mock import patch

from app.core import provider_usage


# ---------------------------------------------------------------------------
# _parse_openai_duration_seconds / _openai_reset_epoch
# ---------------------------------------------------------------------------

class TestOpenAiDurationParsing:


    def test_milliseconds(self):
        assert provider_usage._parse_openai_duration_seconds("200ms") == 0.2

    def test_hours_minutes_seconds(self):
        assert provider_usage._parse_openai_duration_seconds("1h4m0s") == 3840.0


    def test_garbage_is_none(self):
        assert provider_usage._parse_openai_duration_seconds("not-a-duration") is None


# ---------------------------------------------------------------------------
# normalize_openai_headers
# ---------------------------------------------------------------------------

class TestNormalizeOpenAiHeaders:
    def test_requests_and_tokens_windows_computed(self):
        headers = {
            "x-ratelimit-limit-requests": "60",
            "x-ratelimit-limit-tokens": "150000",
            "x-ratelimit-remaining-requests": "59",
            "x-ratelimit-remaining-tokens": "149984",
            "x-ratelimit-reset-requests": "1s",
            "x-ratelimit-reset-tokens": "6m0s",
        }
        u = provider_usage.normalize_openai_headers(headers)
        types = {w["type"] for w in u.windows}
        assert types == {"requests", "tokens"}
        requests_w = next(w for w in u.windows if w["type"] == "requests")
        assert requests_w["utilization"] == (60 - 59) / 60 * 100
        tokens_w = next(w for w in u.windows if w["type"] == "tokens")
        assert tokens_w["utilization"] == (150000 - 149984) / 150000 * 100
        assert requests_w["resets_at"] is not None
        assert tokens_w["resets_at"] is not None
        assert u.credits is None
        assert u.plan_type is None

    def test_missing_remaining_omits_window(self):
        headers = {"x-ratelimit-limit-requests": "60"}
        u = provider_usage.normalize_openai_headers(headers)
        assert u.windows == []

    def test_zero_limit_omits_window(self):
        headers = {
            "x-ratelimit-limit-requests": "0",
            "x-ratelimit-remaining-requests": "0",
        }
        u = provider_usage.normalize_openai_headers(headers)
        assert u.windows == []


    def test_authorization_header_never_reaches_raw(self):
        headers = {
            "authorization": "Bearer super-secret-key",
            "Authorization": "Bearer super-secret-key",
            "x-ratelimit-limit-requests": "60",
            "x-ratelimit-remaining-requests": "59",
        }
        u = provider_usage.normalize_openai_headers(headers)
        assert "authorization" not in u.raw
        assert "Authorization" not in u.raw
        for value in u.raw.values():
            assert "secret-key" not in str(value)


# ---------------------------------------------------------------------------
# capture_openai_headers — fire-and-forget entrypoint
# ---------------------------------------------------------------------------

class TestCaptureOpenAiHeaders:


    async def test_persist_failure_never_raises(self):
        with patch(
            "app.core.provider_usage.run_sync",
            side_effect=RuntimeError("db exploded"),
        ):
            await provider_usage._persist_openai_capture(
                "prov-openai-3", {"x-ratelimit-limit-requests": "60"}
            )

    async def test_persist_writes_normalized_snapshot(self):
        captured = {}

        async def _fake_run_sync(fn, *args, **kwargs):
            captured["fn"] = fn
            captured["args"] = args
            return None

        with patch("app.core.provider_usage.run_sync", side_effect=_fake_run_sync):
            await provider_usage._persist_openai_capture(
                "prov-openai-4",
                {
                    "x-ratelimit-limit-requests": "60",
                    "x-ratelimit-remaining-requests": "30",
                },
            )
        assert captured["fn"].__name__ == "upsert_provider_usage_snapshot"
        provider_id, provider_type, plan_type, windows, credits, raw, fetched_at = (
            captured["args"]
        )
        assert provider_id == "prov-openai-4"
        assert provider_type == "openai"
        assert plan_type is None
        assert credits is None
        assert windows == [{"type": "requests", "utilization": 50.0, "resets_at": None}]
        assert isinstance(fetched_at, int)
