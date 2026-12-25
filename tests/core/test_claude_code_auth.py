"""
Tests for the Claude Code credential injection under the explicit auth mode.

The user chooses ``subscription`` or ``api_key`` (``app.core.claude_auth_mode``).
The stored ``anthropic_api_key`` runs only on the native Claude API provider,
never on the CLI. In ``api_key`` mode the CLI still runs on the subscription
sign-in, exactly as in ``subscription`` mode: nothing is injected and any
Anthropic key from the profile env or the host environment is kept from the
CLI. The key's mere presence never picks the mode.

These tests exercise the injection helper in isolation by patching the mode and
the key lookup.
"""

import pytest
from unittest.mock import patch

import app.core.environment as env_mod
from app.core import claude_auth_mode
from app.core.environment import inject_claude_code_auth, _build_env_with_ai_tools
from app.core.query_options import _ai_tools_credential_fingerprint
from fluid.tools.child_env import UNSET_ENV, child_env_with_overlay


def _mode(value):
    return patch.object(claude_auth_mode, "_stored_choice", return_value=(value, None))


@pytest.fixture(autouse=True)
def _legacy_worker_environment(monkeypatch):
    from app.core import claude_cloud_auth

    monkeypatch.setattr(claude_cloud_auth, "has_environment_auth", lambda: False)


def _unset(env):
    return set(filter(None, env.get(UNSET_ENV, "").split(",")))


class TestApiKeyMode:
    """The stored key runs on the native Claude API provider; the CLI never gets
    it and keeps the subscription sign-in (an unbound Claude model)."""

    def test_stored_key_is_never_injected(self):
        with _mode("api_key"), patch.object(env_mod, "_get_decrypted_api_key", return_value="sk-ant-decrypted") as m:
            env = inject_claude_code_auth({})
        assert "ANTHROPIC_API_KEY" not in env
        m.assert_not_called()
        assert _unset(env) == {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"}

    def test_api_credentials_in_profile_env_are_dropped(self):
        base = {"ANTHROPIC_API_KEY": "from-profile", "ANTHROPIC_AUTH_TOKEN": "tok",
                "CLAUDE_CODE_OAUTH_TOKEN": "oauth", "FOO": "bar"}
        with _mode("api_key"), patch.object(env_mod, "_get_decrypted_api_key", return_value="sk-ant-x"):
            env = inject_claude_code_auth(base)
        for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
            assert name not in env
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth"  # the subscription sign-in
        assert env["FOO"] == "bar"


class TestSubscriptionMode:


    def test_host_key_never_reaches_the_cli_child(self):
        with _mode("subscription"):
            env = inject_claude_code_auth({"FOO": "bar"})
        child = child_env_with_overlay(env, {"ANTHROPIC_API_KEY": "sk-host", "PATH": "/bin"})
        assert "ANTHROPIC_API_KEY" not in child
        assert UNSET_ENV not in child
        assert child["FOO"] == "bar" and child["PATH"] == "/bin"


class TestOffMode:
    def test_every_anthropic_credential_is_stripped(self):
        base = {
            "ANTHROPIC_API_KEY": "sk-profile",
            "ANTHROPIC_AUTH_TOKEN": "tok",
            "CLAUDE_CODE_OAUTH_TOKEN": "oauth",
            "FOO": "bar",
        }
        with _mode("off"), patch.object(env_mod, "_get_decrypted_api_key", return_value="sk-ant-x") as m:
            env = inject_claude_code_auth(base)
        m.assert_not_called()
        assert env["FOO"] == "bar"
        for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
            assert name not in env
        assert _unset(env) == {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"}

    def test_host_credentials_never_reach_the_cli_child(self):
        with _mode("off"):
            env = inject_claude_code_auth({})
        child = child_env_with_overlay(env, {
            "ANTHROPIC_API_KEY": "sk-host", "CLAUDE_CODE_OAUTH_TOKEN": "oauth-host", "PATH": "/bin",
        })
        assert "ANTHROPIC_API_KEY" not in child and "CLAUDE_CODE_OAUTH_TOKEN" not in child
        assert child["PATH"] == "/bin"


def test_provider_session_is_left_alone():
    with _mode("api_key"), patch.object(env_mod, "_get_decrypted_api_key", return_value="sk-ant-x"):
        env = inject_claude_code_auth({"ANTHROPIC_AUTH_TOKEN": "gw"}, provider_id="p1")
    assert env == {"ANTHROPIC_AUTH_TOKEN": "gw"}


class TestSharedToolEnv:
    """Claude auth is added at DelegatedLoop, never to the shared tools env."""

    def test_not_injected_when_ai_tools_config_is_none(self):
        with _mode("api_key"), patch.object(env_mod, "_get_decrypted_api_key", return_value="sk-ant-main"):
            env = _build_env_with_ai_tools(base_env=None, ai_tools_config=None)
        assert "ANTHROPIC_API_KEY" not in env
        assert env["CLAUDECODE"] == ""


class TestModeDefault:
    @pytest.mark.parametrize("key,signed_in,expected", [
        (False, False, "subscription"),
        (False, True, "subscription"),
        (True, True, "subscription"),
        # A saved key is not the owner choosing API key mode (S14).
        (True, False, "subscription"),
        (True, None, "subscription"),
    ])
    def test_default(self, key, signed_in, expected):
        assert claude_auth_mode.default_mode(key, signed_in) == expected

    def test_recorded_once_and_never_switched(self, mock_db):
        with patch.object(claude_auth_mode, "has_stored_api_key", return_value=False):
            assert claude_auth_mode.ensure_mode_recorded(False) == "subscription"
        # A key appears later and the CLI is still signed out: the recorded
        # mode stays; only the user changes it.
        with patch.object(claude_auth_mode, "has_stored_api_key", return_value=True):
            assert claude_auth_mode.ensure_mode_recorded(False) == "subscription"
            assert claude_auth_mode.current_mode() == "subscription"


    def test_a_legacy_api_key_choice_reads_as_subscription_at_startup(self, mock_db):
        from app.db import database

        database.set_system_setting(claude_auth_mode.setting_key(), claude_auth_mode.LEGACY_MODE_API_KEY)
        with patch.object(claude_auth_mode, "has_stored_api_key", return_value=True):
            assert claude_auth_mode.ensure_mode_recorded(False) == "subscription"
        assert claude_auth_mode.current_mode() == "subscription"


    def test_off_is_a_mode_the_user_can_choose(self, mock_db):
        assert claude_auth_mode.set_mode("off") == "off"
        assert claude_auth_mode.current_mode() == "off" and claude_auth_mode.is_off()
        out = claude_auth_mode.summary({})
        assert out["mode"] == "off" and out["mode_label"] == "Off"
        assert {"value": "off", "label": "Off"} in out["modes"]


    def test_summary_shows_last_four_only(self, mock_db, _api_unit_credentials):
        from app.core import claude_accounts

        claude_auth_mode.set_mode("subscription")
        claude_accounts.add_api_key("sk-ant-api03-secret-WXYZ")
        out = claude_auth_mode.summary({"installed": True, "signed_in": True, "email": "a@b.c"})
        assert out["mode"] == "subscription" and out["explicit"] is True
        assert out["api_key"] == {"set": True, "last4": "WXYZ"}
        assert "secret" not in repr(out)
        assert out["cli"]["email"] == "a@b.c"


def test_ai_tools_credential_fingerprint_is_non_secret_and_stable():
    first = _ai_tools_credential_fingerprint({"FAL_KEY": "fal-a"})
    assert first == _ai_tools_credential_fingerprint({"FAL_KEY": "fal-a"})
    assert first != "fal-a"
    assert _ai_tools_credential_fingerprint({}) is None


def test_ai_tools_server_gives_its_node_worker_no_fal_key():
    from app.mcp import ai_tools_sdk

    captured = {}

    class CapturingWorker:
        def __init__(self, worker_script, env=None, cwd=None):
            captured.update(worker_script=worker_script, env=env, cwd=cwd)

        async def call(self, *_args, **_kwargs):
            raise AssertionError("tool execution is outside this wiring test")

    with patch.object(ai_tools_sdk, "NodeWorker", CapturingWorker):
        server = ai_tools_sdk.create_ai_tools_server(
            {"image_generation": True},
            "C:/tools",
            tool_env={"FAL_KEY": "fal-current", "IMAGE_MODEL": "a/b"},
            tool_cwd="C:/workspace",
        )

    assert server is not None
    # It outlives a change of the key: each submission brings its own.
    assert captured["env"] == {"FAL_KEY": "", "FAL_API_KEY": "", "IMAGE_MODEL": "a/b"}
    assert captured["worker_script"].endswith("/dist/worker.js")
    assert captured["cwd"] == "C:/workspace"
