"""Integration tests for jq shim with hook service."""

import pytest
import json
import os
import sys
import subprocess
from pathlib import Path

# Add parent directories to path
sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent))

from app.core.hook_service import execute_plugin_hook, _get_jq_shim_env


class TestJQShimEnv:
    """Tests for jq shim environment setup."""


        # PYTHONPATH is not needed since the launchers find the package from their own path
        # This is intentionally not set to keep the shim portable

    def test_shim_prepends_to_path(self):
        """Shim should be first in PATH (takes precedence)."""
        env = {"PATH": "/usr/bin:/usr/local/bin"}
        result = _get_jq_shim_env(env)

        # Shim path should be at the start
        path_parts = result["PATH"].split(os.pathsep)
        assert "jq_shim" in path_parts[0]


class TestJQShimExecution:
    """Test jq shim can be executed via the bin scripts."""

    @pytest.fixture
    def shim_env(self):
        """Get environment with jq shim in PATH."""
        env = os.environ.copy()
        return _get_jq_shim_env(env)


    def test_shim_via_subprocess(self, shim_env):
        """Should be able to run jq via subprocess with shim in PATH."""
        # Use bash to run jq (simulating how hooks work — on Windows, hook
        # commands route through Git Bash since issue #572)
        if sys.platform == "win32":
            from app.core.hook_executor import _resolve_windows_bash

            bash = _resolve_windows_bash()
            if bash is None:
                pytest.skip("No Git Bash installed on this machine")
        else:
            bash = "bash"
        cmd = [bash, "-c", 'echo \'{"a": 1}\' | jq .a']

        result = subprocess.run(
            cmd,
            env=shim_env,
            capture_output=True,
            text=True,
            cwd=str(Path(__file__).parent.parent.parent.parent),
        )

        assert result.returncode == 0, f"Failed: {result.stderr}"
        assert json.loads(result.stdout.strip()) == 1


class TestHookServiceIntegration:
    """Integration tests with hook service."""


    @pytest.mark.asyncio
    async def test_hook_with_jq_object_construction(self, tmp_path):
        """Should execute hook with jq object construction."""
        script = tmp_path / "hook.sh"
        script.write_text('''#!/bin/bash
cat | jq '{tool: .tool_name, path: .tool_input.file_path}'
''')
        script.chmod(0o755)

        hook_def = {
            "command": f"bash '{script}'",
            "timeout": 5,
            "plugin_path": str(tmp_path)
        }
        hook_input = {"tool_name": "Edit", "tool_input": {"file_path": "/test.py"}}

        result = await execute_plugin_hook(hook_def, hook_input, str(tmp_path))

        assert result is not None
        assert result.get("tool") == "Edit"
        assert result.get("path") == "/test.py"


    @pytest.mark.asyncio
    async def test_hook_with_jq_variables(self, tmp_path):
        """Should execute hook with jq --arg variables."""
        script = tmp_path / "hook.sh"
        script.write_text('''#!/bin/bash
ts=$(date -u +%Y-%m-%dT%H:%M:%SZ)
cat | jq --arg timestamp "$ts" '{ts: $timestamp, tool: .tool_name}'
''')
        script.chmod(0o755)

        hook_def = {
            "command": f"bash '{script}'",
            "timeout": 5,
            "plugin_path": str(tmp_path)
        }
        hook_input = {"tool_name": "Bash"}

        result = await execute_plugin_hook(hook_def, hook_input, str(tmp_path))

        assert result is not None
        assert "ts" in result
        assert result.get("tool") == "Bash"

    @pytest.mark.asyncio
    async def test_hook_block_decision(self, tmp_path):
        """Should handle hook returning block decision."""
        script = tmp_path / "hook.sh"
        script.write_text('''#!/bin/bash
cat | jq '{decision: "block", reason: "testing"}'
''')
        script.chmod(0o755)

        hook_def = {
            "command": f"bash '{script}'",
            "timeout": 5,
            "plugin_path": str(tmp_path)
        }
        hook_input = {"tool_name": "Bash"}

        result = await execute_plugin_hook(hook_def, hook_input, str(tmp_path))

        assert result is not None
        assert result.get("decision") == "block"
        assert result.get("reason") == "testing"
