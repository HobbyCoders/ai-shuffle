"""
Unit tests for platform detection and OS-specific path handling module.

Tests cover:
- DeploymentMode enum
- Deployment mode detection (LOCAL_MODE env, Docker indicators)
- App data directory paths for all platforms
- Default workspace directory paths for all platforms
- Claude credentials directory
- Claude CLI executable detection
- GitHub CLI executable detection
- Helper functions (is_local_mode, is_docker_mode)
- Platform info gathering
"""

import os
import sys
import pytest
from pathlib import Path
from unittest.mock import patch

from app.core.platform import DeploymentMode, detect_deployment_mode, get_app_data_dir, get_default_workspace_dir, get_claude_credentials_dir, get_claude_executable, get_gh_executable, get_platform_info


class TestDetectDeploymentModeEnvOverride:
    """Test deployment mode detection via LOCAL_MODE environment variable."""

    def test_local_mode_true(self):
        """LOCAL_MODE=true should return LOCAL."""
        with patch.dict(os.environ, {"LOCAL_MODE": "true"}, clear=False):
            assert detect_deployment_mode() == DeploymentMode.LOCAL


    def test_local_mode_false(self):
        """LOCAL_MODE=false should return DOCKER."""
        with patch.dict(os.environ, {"LOCAL_MODE": "false"}, clear=False):
            assert detect_deployment_mode() == DeploymentMode.DOCKER


class TestDetectDeploymentModeDockerIndicators:
    """Test deployment mode detection via Docker indicators."""

    @pytest.fixture(autouse=True)
    def clear_local_mode_env(self):
        """Ensure LOCAL_MODE is not set for these tests."""
        env_copy = os.environ.copy()
        if "LOCAL_MODE" in os.environ:
            del os.environ["LOCAL_MODE"]
        yield
        os.environ.clear()
        os.environ.update(env_copy)

    def test_dockerenv_file_exists(self):
        """/.dockerenv file should indicate DOCKER mode."""
        with patch.object(Path, "exists") as mock_exists:
            mock_exists.return_value = True
            assert detect_deployment_mode() == DeploymentMode.DOCKER


    def test_default_to_local_no_docker_indicators(self):
        """Should default to LOCAL when no Docker indicators found."""
        with patch.dict(os.environ, {"USER": "testuser", "HOME": "/home/testuser"}, clear=False):
            with patch.object(Path, "exists", return_value=False):
                assert detect_deployment_mode() == DeploymentMode.LOCAL


class TestGetAppDataDir:
    """Test app data directory path generation."""

    @pytest.fixture(autouse=True)
    def mock_local_mode(self):
        """Set LOCAL_MODE=true to avoid Docker detection complexity."""
        with patch.dict(os.environ, {"LOCAL_MODE": "true"}, clear=False):
            yield


    def test_windows_with_userprofile(self):
        """Windows with USERPROFILE should use %USERPROFILE%/.ai-shuffle."""
        with patch("app.core.platform.sys") as mock_sys:
            mock_sys.platform = "win32"
            with patch.dict(os.environ, {"USERPROFILE": "C:\\Users\\TestUser"}, clear=False):
                result = get_app_data_dir()
                assert result == Path("C:\\Users\\TestUser/.ai-shuffle")


    def test_macos_uses_application_support(self):
        """macOS should use ~/Library/Application Support/ai-shuffle."""
        with patch("app.core.platform.sys") as mock_sys:
            mock_sys.platform = "darwin"
            with patch.object(Path, "home", return_value=Path("/Users/testuser")):
                result = get_app_data_dir()
                assert result == Path("/Users/testuser/Library/Application Support/ai-shuffle")


    def test_linux_without_xdg_data_home(self):
        """Linux without XDG_DATA_HOME should use ~/.local/share/ai-shuffle."""
        with patch("app.core.platform.sys") as mock_sys:
            mock_sys.platform = "linux"
            with patch.dict(os.environ, {}, clear=False):
                if "XDG_DATA_HOME" in os.environ:
                    del os.environ["XDG_DATA_HOME"]
                with patch.object(Path, "home", return_value=Path("/home/testuser")):
                    result = get_app_data_dir()
                    assert result == Path("/home/testuser/.local/share/ai-shuffle")


class TestGetDefaultWorkspaceDir:
    """Test default workspace directory path generation."""

    @pytest.fixture(autouse=True)
    def mock_local_mode(self):
        """Set LOCAL_MODE=true to avoid Docker detection complexity."""
        with patch.dict(os.environ, {"LOCAL_MODE": "true"}, clear=False):
            yield


    def test_windows_with_userprofile(self):
        """Windows with USERPROFILE should use Documents folder."""
        with patch("app.core.platform.sys") as mock_sys:
            mock_sys.platform = "win32"
            with patch.dict(os.environ, {"USERPROFILE": "C:\\Users\\TestUser"}, clear=False):
                result = get_default_workspace_dir()
                assert result == Path("C:\\Users\\TestUser/Documents/ai-shuffle-workspace")


    def test_linux_uses_home_directory(self):
        """Linux should use ~/ai-shuffle-workspace."""
        with patch("app.core.platform.sys") as mock_sys:
            mock_sys.platform = "linux"
            with patch.object(Path, "home", return_value=Path("/home/testuser")):
                result = get_default_workspace_dir()
                assert result == Path("/home/testuser/ai-shuffle-workspace")


class TestGetClaudeCredentialsDir:
    """Test Claude credentials directory."""

    def test_returns_home_claude(self):
        """Should return ~/.claude."""
        with patch.object(Path, "home", return_value=Path("/home/testuser")):
            result = get_claude_credentials_dir()
            assert result == Path("/home/testuser/.claude")


class TestGetClaudeExecutable:
    """Test Claude CLI executable detection."""

    def test_found_via_shutil_which_claude(self):
        """Should find 'claude' via shutil.which."""
        with patch("shutil.which") as mock_which:
            mock_which.return_value = "/usr/local/bin/claude"
            result = get_claude_executable()
            assert result == "/usr/local/bin/claude"


    @pytest.mark.skipif(sys.platform == "win32", reason="Unix path tests require non-Windows platform")
    def test_unix_usr_local_bin(self):
        """Unix should check /usr/local/bin."""
        def mock_exists(path_self):
            return str(path_self) == "/usr/local/bin/claude"

        with patch("shutil.which", return_value=None):
            with patch.object(Path, "home", return_value=Path("/home/testuser")):
                with patch.object(Path, "exists", mock_exists):
                    result = get_claude_executable()
                    assert result == "/usr/local/bin/claude"


    def test_not_found_returns_none(self):
        """Should return None if claude is not found anywhere."""
        with patch("shutil.which", return_value=None):
            with patch("app.core.platform.sys") as mock_sys:
                mock_sys.platform = "linux"
                with patch.object(Path, "home", return_value=Path("/home/testuser")):
                    with patch.object(Path, "exists", return_value=False):
                        result = get_claude_executable()
                        assert result is None


class TestGetGhExecutable:
    """Test GitHub CLI executable detection."""

    def test_found_via_shutil_which(self):
        """Should find 'gh' via shutil.which."""
        with patch("shutil.which", return_value="/usr/local/bin/gh"):
            result = get_gh_executable()
            assert result == "/usr/local/bin/gh"


    @pytest.mark.skipif(sys.platform == "win32", reason="Unix path tests require non-Windows platform")
    def test_unix_usr_local_bin(self):
        """Unix should check /usr/local/bin."""
        def mock_exists(path_self):
            return str(path_self) == "/usr/local/bin/gh"

        with patch("shutil.which", return_value=None):
            with patch.object(Path, "home", return_value=Path("/home/testuser")):
                with patch.object(Path, "exists", mock_exists):
                    result = get_gh_executable()
                    assert result == "/usr/local/bin/gh"


class TestGetPlatformInfo:
    """Test get_platform_info diagnostic function."""

    def test_returns_dict_with_all_keys(self):
        """Should return dictionary with all expected keys."""
        with patch.dict(os.environ, {"LOCAL_MODE": "true"}, clear=False):
            with patch.object(Path, "home", return_value=Path("/home/testuser")):
                with patch.object(Path, "cwd", return_value=Path("/current/dir")):
                    with patch("shutil.which", return_value=None):
                        with patch.object(Path, "exists", return_value=False):
                            result = get_platform_info()

                            expected_keys = {
                                "platform",
                                "python_version",
                                "deployment_mode",
                                "app_data_dir",
                                "workspace_dir",
                                "claude_credentials_dir",
                                "claude_executable",
                                "gh_executable",
                                "home_dir",
                                "cwd",
                            }
                            assert set(result.keys()) == expected_keys


    def test_executables_with_found_paths(self):
        """Executables should have paths when found."""
        with patch.dict(os.environ, {"LOCAL_MODE": "true"}, clear=False):
            with patch("shutil.which") as mock_which:
                def which_side_effect(name):
                    if name == "claude":
                        return "/usr/bin/claude"
                    if name == "gh":
                        return "/usr/bin/gh"
                    return None
                mock_which.side_effect = which_side_effect
                with patch.object(Path, "exists", return_value=False):
                    result = get_platform_info()
                    assert result["claude_executable"] == "/usr/bin/claude"
                    assert result["gh_executable"] == "/usr/bin/gh"


class TestDetectDeploymentModePartialMounts:
    """Test deployment mode when only some Docker volume mounts exist."""

    @pytest.fixture(autouse=True)
    def clear_docker_env(self):
        """Ensure no Docker indicators in environment."""
        env_copy = os.environ.copy()
        for key in ["LOCAL_MODE", "USER", "HOME"]:
            if key in os.environ:
                del os.environ[key]
        os.environ["USER"] = "testuser"
        os.environ["HOME"] = "/home/testuser"
        yield
        os.environ.clear()
        os.environ.update(env_copy)

    def test_only_data_exists(self):
        """Only /data existing should NOT trigger Docker mode."""
        def mock_exists(path_self):
            path_str = str(path_self)
            if path_str == "/.dockerenv":
                return False
            if path_str == "/data":
                return True
            return False

        with patch.object(Path, "exists", mock_exists):
            assert detect_deployment_mode() == DeploymentMode.LOCAL
