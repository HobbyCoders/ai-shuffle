"""Tests for the jq shim CLI interface."""

import json
import subprocess
import sys
import os
from pathlib import Path


# Get the project root directory
# test_cli.py -> test_jq_shim -> core -> tests -> feature-jq-shim-bb7d (project root)
PROJECT_ROOT = Path(__file__).parent.parent.parent.parent


def _run_jq_helper(*args, input_data=None):
    """Helper to run jq shim via subprocess with proper environment."""
    cmd = [sys.executable, "-m", "app.core.jq_shim"] + list(args)
    # Set PYTHONPATH to include project root
    env = os.environ.copy()
    env["PYTHONPATH"] = str(PROJECT_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    result = subprocess.run(
        cmd,
        input=input_data,
        capture_output=True,
        text=True,
        cwd=str(PROJECT_ROOT),
        env=env,
    )
    return result


class TestCLI:
    """CLI interface tests."""

    def _run_jq(self, *args, input_data=None):
        """Helper to run jq shim via subprocess."""
        return _run_jq_helper(*args, input_data=input_data)

    def test_basic_filter(self):
        """Should filter JSON from stdin."""
        result = self._run_jq(".field", input_data='{"field": "value"}')
        assert result.returncode == 0
        assert json.loads(result.stdout.strip()) == "value"


    def test_raw_output(self):
        """Should output raw strings with -r flag."""
        result = self._run_jq("-r", ".field", input_data='{"field": "value"}')
        assert result.returncode == 0
        assert result.stdout.strip() == "value"  # No quotes


    def test_arg_variable(self):
        """Should support --arg for variables."""
        result = self._run_jq("--arg", "name", "test", "$name", input_data="{}")
        assert result.returncode == 0
        assert json.loads(result.stdout.strip()) == "test"


    def test_file_input(self, tmp_path):
        """Should read from file."""
        json_file = tmp_path / "test.json"
        json_file.write_text('{"key": "value"}')

        result = self._run_jq(".key", str(json_file))
        assert result.returncode == 0
        assert json.loads(result.stdout.strip()) == "value"

    def test_error_invalid_json(self):
        """Should error on invalid JSON input."""
        result = self._run_jq(".field", input_data="not json")
        assert result.returncode != 0
        assert "error" in result.stderr.lower()

    def test_error_invalid_filter(self):
        """Should error on invalid filter."""
        result = self._run_jq("@invalid", input_data="{}")
        assert result.returncode != 0
        assert "error" in result.stderr.lower()


    def test_select_function(self):
        """Should handle select function."""
        result = self._run_jq(
            ".[] | select(.x > 0)",
            input_data='[{"x": -1}, {"x": 5}, {"x": 0}]',
        )
        assert result.returncode == 0
        # Should only output the matching item
        assert json.loads(result.stdout.strip()) == {"x": 5}


class TestCLIRealWorldPatterns:
    """Test real-world patterns via CLI."""

    def _run_jq(self, *args, input_data=None):
        """Helper to run jq shim via subprocess."""
        return _run_jq_helper(*args, input_data=input_data)

    def test_tool_input_command_pattern(self):
        """Common hook pattern for extracting command."""
        input_data = json.dumps({
            "tool_name": "Bash",
            "tool_input": {"command": "npm install"}
        })
        result = self._run_jq("-r", '.tool_input.command // ""', input_data=input_data)
        assert result.returncode == 0
        assert result.stdout.strip() == "npm install"

    def test_hook_decision_response(self):
        """Pattern for hook decision response construction."""
        input_data = json.dumps({
            "tool_name": "Edit",
            "message": "blocked"
        })
        result = self._run_jq(
            '{decision: "block", reason: .message}',
            input_data=input_data,
        )
        assert result.returncode == 0
        output = json.loads(result.stdout.strip())
        assert output == {"decision": "block", "reason": "blocked"}
