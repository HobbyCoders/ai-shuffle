"""
Unit tests for configuration module.

Tests cover:
- Settings class initialization and defaults
- Dynamic path resolution (data_dir, workspace_dir)
- Deployment mode detection (local vs Docker)
- Database URL construction
- Directory creation (ensure_directories)
- Workspace loading from database
- All property methods and getters
"""

import os
import pytest
from pathlib import Path
from unittest.mock import patch
import tempfile


@pytest.fixture(autouse=True)
def isolate_directory_defaults(monkeypatch):
    # Tests of Settings defaults must not inherit the test runner's explicit
    # disposable paths. The already-created app singleton stays isolated.
    monkeypatch.delenv("DATA_DIR", raising=False)
    monkeypatch.delenv("WORKSPACE_DIR", raising=False)


def test_removed_emulator_settings_are_ignored(tmp_path, monkeypatch):
    from app.core.config import Settings

    # Old env files and saved settings may outlive the removed feature. Even
    # invalid values must be ignored rather than validated during startup.
    legacy = {
        "android_sdk_dir": "old-sdk",
        "emulator_max_devices": "not-an-integer",
        "emulator_idle_timeout_seconds": "not-an-integer",
        "emulator_system_image": "old-image",
    }
    env_file = tmp_path / "legacy.env"
    env_file.write_text("\n".join(f"{key.upper()}={value}" for key, value in legacy.items()))
    for key, value in legacy.items():
        monkeypatch.setenv(key.upper(), value)
    settings = Settings(
        _env_file=env_file, data_dir=tmp_path, workspace_dir=tmp_path, **legacy,
    )
    assert legacy.keys().isdisjoint(Settings.model_fields)
    assert legacy.keys().isdisjoint(settings.model_dump())


class TestSettingsModelPostInit:
    """Test model_post_init behavior."""


    def test_model_post_init_preserves_provided_paths(self):
        """model_post_init should not override provided paths."""
        custom_data = Path("/custom/data")
        custom_workspace = Path("/custom/workspace")

        with patch.dict(os.environ, {
            "DATA_DIR": str(custom_data),
            "WORKSPACE_DIR": str(custom_workspace)
        }, clear=False):
            # These mocks should not be called since paths are provided
            with patch("app.core.config._get_default_data_dir"):
                with patch("app.core.config._get_default_workspace_dir"):
                    from app.core.config import Settings
                    settings = Settings()

                    assert settings.data_dir == custom_data
                    assert settings.workspace_dir == custom_workspace


class TestDatabasePaths:
    """Test database path properties and methods."""


    def test_unsupervised_start_fails_despite_inherited_database_env(self, tmp_path, monkeypatch):
        from app.core.config import Settings
        monkeypatch.setenv("DATABASE_URL", "postgresql://never:synthetic@external.invalid/production")
        monkeypatch.setenv("DATABASE_MODE", "external")
        monkeypatch.setenv("DB_POOL_MIN", "999")
        monkeypatch.setenv("DB_POOL_MAX", "not-a-number")
        monkeypatch.setenv("POSTGRES_HOST", "external.invalid")
        monkeypatch.setenv("POSTGRES_PASSWORD", "never-use-this")
        settings = Settings(_env_file=None, data_dir=tmp_path)
        assert not settings.managed_database_available()
        assert settings.db_pool_min == 2 and settings.db_pool_max == 32
        assert "db_pool_min" not in Settings.model_fields and "db_pool_max" not in Settings.model_fields
        assert not any(k.startswith(("postgres_", "database_")) for k in Settings.model_fields)
        with pytest.raises(RuntimeError, match="desktop launcher"):
            settings.get_database_url()

    def test_supervisor_descriptor_wins_over_inherited_env_and_env_file(self, tmp_path, monkeypatch):
        from app.core.config import Settings
        import json
        envfile = tmp_path / "synthetic.env"
        envfile.write_text("DATABASE_URL=postgresql://bad:bad@external.invalid/prod\nPOSTGRES_PORT=garbage\nPOSTGRES_HOST=external.invalid\n")
        monkeypatch.setenv("DATABASE_URL", "postgresql://bad:bad@external.invalid/prod")
        monkeypatch.setenv("POSTGRES_PASSWORD", "external-password")
        monkeypatch.setenv("PGHOSTADDR", "203.0.113.8")
        settings = Settings(_env_file=envfile, data_dir=tmp_path)
        password = "synthetic@pass/word%"
        descriptor = tmp_path / "managed-postgres.json"
        descriptor.write_text(json.dumps(dict(version=1, host="127.0.0.1", port=6543,
            user="ai_shuffle", password=password, database="ai_shuffle")))
        descriptor.chmod(0o600)
        connection = settings.get_database_connection()
        assert connection["host"] == connection["hostaddr"] == "127.0.0.1"
        assert connection["port"] == 6543
        assert connection["password"] == password
        assert connection["options"] == "-c backend_flush_after=0"
        assert settings.managed_database_available()
        from app.db.base import parse_database_url
        assert parse_database_url(settings.get_database_url())["password"] == password

    @pytest.mark.parametrize("change", [
        {"version": True}, {"version": 2}, {"host": "localhost"}, {"host": "203.0.113.1"},
        {"host": "/tmp"}, {"port": True}, {"port": "5432"}, {"port": 0}, {"port": 65536},
        {"password": ""}, {"password": "bad\x00password"}, {"user": ""},
        {"database": "host=external.invalid"}, {"extra": "no"},
    ])
    def test_malformed_descriptor_is_rejected_without_credentials(self, tmp_path, change):
        import json
        from app.core.config import Settings
        record = dict(version=1, host="127.0.0.1", port=5432, user="test_user", password="private-synthetic-value", database="test_db")
        record.update(change)
        descriptor = tmp_path / "managed-postgres.json"
        descriptor.write_text(json.dumps(record))
        descriptor.chmod(0o600)
        with pytest.raises(RuntimeError, match="private managed-postgres.json") as exc:
            Settings(_env_file=None, data_dir=tmp_path).get_database_connection()
        assert "private-synthetic-value" not in str(exc.value)

    @pytest.mark.parametrize("kind", ["symlink", "public", "hardlink", "invalid-json", "duplicate-key"])
    def test_unsafe_descriptor_is_rejected(self, tmp_path, kind):
        from app.core.config import Settings
        import json
        settings = Settings(_env_file=None, data_dir=tmp_path)
        path = tmp_path / "managed-postgres.json"
        path.write_text(json.dumps(dict(version=1, host="127.0.0.1", port=5432,
            user="test_user", password="synthetic", database="test_db")))
        path.chmod(0o600)
        if kind == "symlink":
            target = tmp_path / "target"
            path.rename(target)
            try:
                path.symlink_to(target)
            except OSError as exc:
                if getattr(exc, "winerror", None) == 1314:
                    pytest.skip("Windows account lacks permission to create symlinks")
                raise
        elif kind == "public":
            if os.name == "nt":
                pytest.skip("Windows privacy is enforced by supervisor ACLs")
            path.chmod(0o644)
        elif kind == "hardlink":
            os.link(path, tmp_path / "other-link")
        elif kind == "invalid-json":
            path.write_text("not-json synthetic-secret")
        else:
            path.write_text(path.read_text().replace('"version": 1', '"version": 1, "version": 1'))
        with pytest.raises(RuntimeError):
            settings.get_database_connection()


class TestCheckoutRefusesTheAssumedDatabase:
    """#2439: code run from a git checkout must not fall back to the data
    folder of the AI Shuffle installed on the same machine.

    Each case is a fresh process, because the folder is settled at import. It
    only asks which connection the app code would use; nothing connects. The
    "live" folder is a synthetic one at the platform's default place under a
    private home.
    """

    PROBE = (
        "import sys; from app.core import config; config._SOURCE_CHECKOUT = sys.argv[1] == 'checkout'\n"
        "try: print('port', config.settings.get_database_connection()['port'])\n"
        "except RuntimeError as exc: print('refused', exc)\n"
    )

    @staticmethod
    def _data_folder(path, port):
        import json
        path.mkdir(parents=True)
        descriptor = path / "managed-postgres.json"
        descriptor.write_text(json.dumps(dict(version=1, host="127.0.0.1", port=port, user="ai_shuffle",
                                              password="synthetic", database="ai_shuffle")))
        descriptor.chmod(0o600)
        return path

    def _ask(self, home, source="checkout", code=PROBE, **env):
        import subprocess
        import sys
        kept = {k: v for k, v in os.environ.items()
                if k.upper() in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG")}
        root = Path(__file__).resolve().parents[2]
        result = subprocess.run(
            [sys.executable, "-c", code, source], cwd=home, capture_output=True, text=True, timeout=60,
            env={**kept, "HOME": str(home), "USERPROFILE": str(home), "LOCAL_MODE": "true",
                 "PYTHONPATH": os.pathsep.join([str(root), str(root / "fluid")]), **env})
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    @pytest.fixture
    def home(self, tmp_path):
        import sys
        home = tmp_path.resolve() / "home"
        default = {"win32": home / ".ai-shuffle",
                   "darwin": home / "Library/Application Support/ai-shuffle"}.get(
                       sys.platform, home / ".local/share/ai-shuffle")
        self._data_folder(default, 6001)
        return home

    def test_the_platform_default_folder_is_refused(self, home):
        answer = self._ask(home)
        assert answer.startswith("refused") and "DATA_DIR" in answer
        assert "synthetic" not in answer
        # A blank value names nothing.
        assert self._ask(home, DATA_DIR=" ").startswith("refused")

    @pytest.mark.parametrize("command", [
        ("history_indexing", "--apply"), ("session_recall_cache", "--apply"), ("session_recall_projection", "--remove"),
        ("fluid_event_blocks", "--unpack"),
    ], ids=lambda command: command[0])
    def test_a_maintenance_command_says_what_to_set(self, home, command):
        """It printed only the exception's type, and one advised a retry."""
        module, flag = command
        answer = self._ask(home, code=(
            "from app.core import config; config._SOURCE_CHECKOUT = True\n"
            f"from app.maintenance.{module} import main; print('exit', main(['{flag}']))\n"))
        message, code = answer.splitlines()
        assert message.startswith("Refusing the database in ") and "Set DATA_DIR" in message
        assert code == "exit 1" and "synthetic" not in answer

    def test_a_folder_named_only_by_the_apps_env_file_is_refused(self, home, tmp_path):
        live = self._data_folder(tmp_path.resolve() / "live", 6002)
        env_file = tmp_path / "worker.env"
        env_file.write_text(f"DATA_DIR={live.as_posix()}\n")
        assert self._ask(home, AI_SHUFFLE_ENV_FILE=str(env_file)).startswith("refused")
        assert self._ask(home, "installed", AI_SHUFFLE_ENV_FILE=str(env_file)) == "port 6002"

    def test_a_folder_named_in_the_environment_is_used(self, home, tmp_path):
        private = self._data_folder(tmp_path.resolve() / "private", 6003)
        assert self._ask(home, DATA_DIR=str(private)) == "port 6003"

    def test_an_installed_copy_still_finds_its_default_folder(self, home):
        assert self._ask(home, "installed") == "port 6001"

    def test_a_linked_worktree_counts_as_a_checkout(self):
        from app.core import config
        root = Path(config.__file__).resolve().parents[2]
        assert config._SOURCE_CHECKOUT is (root / ".git").exists()


class TestGetDeploymentInfo:
    """Test get_deployment_info method."""

    def test_get_deployment_info_returns_dict(self):
        """get_deployment_info should return a dictionary with deployment details."""
        mock_platform_info = {
            "platform": "test",
            "deployment_mode": "local",
        }

        with patch("app.core.config._get_default_data_dir", return_value=Path("/mock/data")):
            with patch("app.core.config._get_default_workspace_dir", return_value=Path("/mock/workspace")):
                from app.core.config import Settings
                settings = Settings()

                with patch("app.core.platform.get_platform_info", return_value=mock_platform_info):
                    info = settings.get_deployment_info()

                    assert isinstance(info, dict)
                    assert "platform" in info
                    assert "deployment_mode" in info
                    assert "data_dir" in info
                    assert "workspace_dir" in info
                    assert "db_path" in info


class TestEnsureDirectories:
    """Test ensure_directories function."""

    def test_ensure_directories_creates_all_dirs(self):
        """ensure_directories should create all required directories."""
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "data"
            workspace_dir = Path(tmpdir) / "workspace"

            with patch("app.core.config._get_default_data_dir", return_value=data_dir):
                with patch("app.core.config._get_default_workspace_dir", return_value=workspace_dir):
                    # Swap in a fresh Settings built under the patches. Never
                    # importlib.reload() here: reload replaces the module-level
                    # `settings` singleton for the rest of the pytest process,
                    # so any later test that patch.object()s the old singleton
                    # is silently patching a dead object (order-dependent
                    # failures). patch.object restores the original identity.
                    import app.core.config as config_module
                    with patch.object(config_module, "settings", config_module.Settings()):
                        # Now call ensure_directories
                        config_module.ensure_directories()

                        # Check directories were created
                        assert config_module.settings.effective_data_dir.exists()
                        assert config_module.settings.effective_workspace_dir.exists()


class TestLoadWorkspaceFromDatabase:
    """Test load_workspace_from_database function.

    No importlib.reload (see TestEnsureDirectories): the function writes the
    module-level ``_runtime_overrides`` dict, which is swapped for a fresh one
    per test, and reads ``database.get_system_setting``, which is stubbed.
    """

    @pytest.fixture
    def loader(self, monkeypatch):
        import app.core.config as config_module
        from app.db import database

        overrides: dict = {}
        stored: dict = {}
        monkeypatch.setattr(config_module, "_runtime_overrides", overrides)
        monkeypatch.setattr(database, "get_system_setting", lambda key: stored.get(key))
        instance_key = f"workspace_path:{config_module.settings.effective_instance_id}"
        return config_module, overrides, stored, instance_key

    def test_instance_scoped_path_wins(self, loader, tmp_path):
        config_module, overrides, stored, instance_key = loader
        stored[instance_key] = str(tmp_path / "mine")
        stored["workspace_path"] = str(tmp_path / "global")
        (tmp_path / "mine").mkdir()

        config_module.load_workspace_from_database()

        assert overrides["workspace_dir"] == tmp_path / "mine"
        assert config_module.settings.effective_workspace_dir == tmp_path / "mine"

    def test_falls_back_to_global_key_and_accepts_missing_leaf(self, loader, tmp_path):
        config_module, overrides, stored, _ = loader
        stored["workspace_path"] = str(tmp_path / "not-yet-created")

        config_module.load_workspace_from_database()

        assert overrides["workspace_dir"] == tmp_path / "not-yet-created"


    def test_invalid_path_is_ignored_with_warning(self, loader, tmp_path, caplog):
        config_module, overrides, stored, _ = loader
        stored["workspace_path"] = str(tmp_path / "missing-parent" / "workspace")

        with caplog.at_level("WARNING", logger="app.core.config"):
            config_module.load_workspace_from_database()

        assert "workspace_dir" not in overrides
        assert "does not exist" in caplog.text

    def test_database_error_is_swallowed(self, loader, monkeypatch):
        config_module, overrides, _, _ = loader
        from app.db import database

        def _boom(key):
            raise RuntimeError("Database error")

        monkeypatch.setattr(database, "get_system_setting", _boom)

        config_module.load_workspace_from_database()

        assert "workspace_dir" not in overrides


class TestBlankEnvironmentValues:
    """ServerWorker passes blank template fields to the container as empty variables."""

    def _settings(self):
        from app.core.config import Settings
        return Settings(_env_file=None)

    def test_blank_bool_int_and_path_settings_keep_their_defaults(self, monkeypatch):
        for name in ("BROWSER_SSRF_ALLOW_LOOPBACK", "COOKIE_SECURE", "AI_SHUFFLE_DURABLE_TASKS"):
            monkeypatch.setenv(name, "")
        monkeypatch.setenv("PORT", "")
        monkeypatch.setenv("SESSION_EXPIRE_DAYS", "  ")
        monkeypatch.setenv("WS_RATE_LIMIT_WINDOW_SECONDS", "")
        monkeypatch.setenv("TOOLS_DIR", "")
        settings = self._settings()
        assert settings.browser_ssrf_allow_loopback is None
        assert settings.cookie_secure is True and settings.durable_task_state is True
        assert settings.port == 8000 and settings.session_expire_days == 30
        assert settings.ws_rate_limit_window_seconds == 10.0
        assert settings.tools_dir is None


    def test_no_setting_is_json_decoded_from_the_environment(self):
        # pydantic-settings JSON-decodes list/dict/set/tuple fields before any
        # validator runs, so a blank value for one would still fail start-up.
        from typing import get_args, get_origin
        from app.core.config import Settings
        complex_types = (list, dict, set, tuple, frozenset)
        for name, field in Settings.model_fields.items():
            kinds = [field.annotation, get_origin(field.annotation), *get_args(field.annotation),
                     *(get_origin(arg) for arg in get_args(field.annotation))]
            assert not any(kind in complex_types for kind in kinds), name


class TestProviderTimeoutSettings:
    """PROVIDER_READ_TIMEOUT / PROVIDER_STREAM_DEADLINE / PROVIDER_FIRST_BYTE_TIMEOUT."""

    _NAMES = ("PROVIDER_READ_TIMEOUT", "PROVIDER_STREAM_DEADLINE", "PROVIDER_FIRST_BYTE_TIMEOUT")

    def _settings(self):
        from app.core.config import Settings
        return Settings(_env_file=None)

    def test_defaults_match_fluid(self, monkeypatch):
        from fluid.providers._transport import DEFAULT_FIRST_BYTE_TIMEOUT_S, DEFAULT_STREAM_DEADLINE_S
        for name in self._NAMES:
            monkeypatch.delenv(name, raising=False)
        settings = self._settings()
        assert settings.provider_read_timeout == 600.0
        assert settings.provider_stream_deadline == DEFAULT_STREAM_DEADLINE_S
        assert settings.provider_first_byte_timeout == DEFAULT_FIRST_BYTE_TIMEOUT_S


    def test_values_parse_and_zero_is_kept(self, monkeypatch):
        monkeypatch.setenv("PROVIDER_READ_TIMEOUT", "120")
        monkeypatch.setenv("PROVIDER_STREAM_DEADLINE", "0")
        monkeypatch.setenv("PROVIDER_FIRST_BYTE_TIMEOUT", "12.5")
        settings = self._settings()
        assert settings.provider_read_timeout == 120.0
        assert settings.provider_stream_deadline == 0.0
        assert settings.provider_first_byte_timeout == 12.5
