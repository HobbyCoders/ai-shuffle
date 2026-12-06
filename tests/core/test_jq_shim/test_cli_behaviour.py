"""CLI regressions: JSON-stream input, output flags, exit codes and the
delegation of unsupported programs/options to a real jq."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.core.jq_shim.__main__ import find_real_jq

PROJECT_ROOT = Path(__file__).parent.parent.parent.parent
SHIM_BIN = PROJECT_ROOT / "app" / "core" / "jq_shim" / "bin"


def run(*args, input_data="", path=None, fallback=False):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(PROJECT_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env.pop("JQ_SHIM_NO_FALLBACK", None)
    if not fallback:
        env["JQ_SHIM_NO_FALLBACK"] = "1"
    if path is not None:
        env["PATH"] = path
    return subprocess.run(
        [sys.executable, "-m", "app.core.jq_shim", *args],
        input=input_data, capture_output=True, text=True,
        cwd=str(PROJECT_ROOT), env=env, timeout=60,
    )


class TestInputAndOutput:
    def test_multiple_json_values_on_stdin(self):
        # jq runs the filter once per input value (JSON Lines); this used to fail
        result = run("-c", ".a", input_data='{"a":1}\n{"a":2} {"a":3}')
        assert result.returncode == 0, result.stderr
        assert result.stdout.split() == ["1", "2", "3"]

    def test_slurp_multiple_values(self):
        result = run("-c", "-s", "map(.a)", input_data='{"a":1}\n{"a":2}')
        assert result.stdout.strip() == "[1,2]"


    def test_invalid_json_input(self):
        result = run(".", input_data="{nope")
        assert result.returncode == 2
        assert "error" in result.stderr

    def test_join_output_implies_raw(self):
        result = run("-j", ".[]", input_data='["a","b",1]')
        assert result.stdout == "ab1"


    def test_error_after_outputs_exits_5(self):
        result = run(".[] | .a", input_data='[{"a":1}, "s"]')
        assert result.returncode == 5
        assert "Cannot index string" in result.stderr


class TestExitStatus:
    def test_exit_status_false(self):
        assert run("-e", ".a", input_data='{"a":false}').returncode == 1


    def test_exit_status_truthy(self):
        assert run("-e", ".a", input_data='{"a":0}').returncode == 0

    def test_exit_status_no_output(self):
        assert run("-e", "empty", input_data="{}").returncode == 4


class TestUnsupportedWithoutFallback:
    @pytest.mark.parametrize(
        "program,message",
        [
            ("if . then 1 else 2 end", "unsupported jq syntax: 'if'"),
            (".a + 1", "arithmetic operator"),
            ("@base64", "@format"),
            ("[range(3)]", "range/1 is not defined"),
            ("{x: .[]}", "generators"),
        ],
    )
    def test_compile_errors_exit_3(self, program, message):
        result = run(program, input_data="[1]")
        assert result.returncode == 3
        assert message in result.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="uses a POSIX shell script as the fake jq")
class TestFallbackToRealJq:
    @pytest.fixture
    def fake_jq_dir(self, tmp_path):
        fake = tmp_path / "jq"
        fake.write_text('#!/bin/sh\necho "REAL-JQ $*"\ncat\n')
        fake.chmod(0o755)
        return tmp_path

    def _path(self, *dirs):
        return os.pathsep.join([str(d) for d in dirs] + [os.environ.get("PATH", "")])

    def test_unsupported_program_is_delegated_with_stdin_intact(self, fake_jq_dir):
        result = run(".a + 1", input_data='{"a":1}', path=self._path(SHIM_BIN, fake_jq_dir), fallback=True)
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == ["REAL-JQ .a + 1", '{"a":1}']


    def test_supported_program_is_not_delegated(self, fake_jq_dir):
        result = run("-c", "[.[] | .a]", input_data='[{"a":1}]', path=self._path(fake_jq_dir), fallback=True)
        assert result.stdout.strip() == "[1]"

    def test_no_fallback_env_disables_delegation(self, fake_jq_dir):
        env_path = self._path(fake_jq_dir)
        result = run(".a + 1", input_data="{}", path=env_path)  # JQ_SHIM_NO_FALLBACK=1
        assert result.returncode == 3
        assert "REAL-JQ" not in result.stdout

    def test_find_real_jq_skips_shim_copies(self, fake_jq_dir, monkeypatch):
        monkeypatch.delenv("JQ_SHIM_NO_FALLBACK", raising=False)
        monkeypatch.setenv("PATH", os.pathsep.join([str(SHIM_BIN), str(fake_jq_dir)]))
        assert find_real_jq() == str(fake_jq_dir / "jq")
        monkeypatch.setenv("PATH", str(SHIM_BIN))
        assert find_real_jq() is None


class TestMainInProcess:
    """The same entry point, called in-process (fast, and covers __main__)."""

    @pytest.fixture
    def cli(self, monkeypatch, capsys):
        import io

        from app.core.jq_shim import __main__ as cli_module

        monkeypatch.setenv("JQ_SHIM_NO_FALLBACK", "1")

        def invoke(*args, stdin=""):
            monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
            code = cli_module.main(list(args))
            out, err = capsys.readouterr()
            return code, out, err

        invoke.module = cli_module
        return invoke

    def test_variables(self, cli, tmp_path):
        (tmp_path / "s.json").write_text("1 [2]")
        (tmp_path / "r.txt").write_text("raw\n")
        code, out, _ = cli(
            "-c", "-n", "{a: $a, b: $b, s: $s, r: $r}",
            "--arg", "a", "x", "--argjson", "b", '{"k":1}',
            "--slurpfile", "s", str(tmp_path / "s.json"),
            "--rawfile", "r", str(tmp_path / "r.txt"),
        )
        assert code == 0
        assert json.loads(out) == {"a": "x", "b": {"k": 1}, "s": [1, [2]], "r": "raw\n"}

    @pytest.mark.parametrize(
        "args",
        [
            ("--argjson", "b", "{bad", "."),
            ("--slurpfile", "s", "/nonexistent/file.json", "."),
            ("--rawfile", "r", "/nonexistent/file.txt", "."),
            (".", "/nonexistent/input.json"),
        ],
    )
    def test_bad_variable_or_file_sources_exit_2(self, cli, args):
        code, _, err = cli(*args)
        assert code == 2
        assert "jq: error" in err


    def test_empty_stdin_is_null_input(self, cli):
        assert cli(".", stdin="")[1].strip() == "null"


    def test_unknown_option_exits_2(self, cli):
        code, _, err = cli("--indent", "4", ".")
        assert code == 2 and "jq: error" in err


class TestConsoleEncoding:
    """The UTF-8 stream setup runs only when the shim is the program.

    It used to run at import time and replace sys.stdout/sys.stderr; under
    pytest on Windows that dropped a wrapper over the capture file and closed
    it when the wrapper was collected, so collecting this directory died with
    "I/O operation on closed file".
    """

    def test_import_leaves_streams_alone(self):
        import importlib

        from app.core.jq_shim import __main__ as cli_module

        streams = (sys.stdin, sys.stdout, sys.stderr)
        importlib.reload(cli_module)
        assert (sys.stdin, sys.stdout, sys.stderr) == streams

    @pytest.mark.skipif(sys.platform != "win32", reason="pipes default to cp1252 only on Windows")
    def test_non_ascii_json_round_trips_through_pipes(self):
        env = os.environ.copy()
        env["PYTHONPATH"] = str(PROJECT_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        env["JQ_SHIM_NO_FALLBACK"] = "1"
        env.pop("PYTHONUTF8", None)
        env.pop("PYTHONIOENCODING", None)
        text = "héllo 🙂 ü"
        for cmd in (
            [sys.executable, "-m", "app.core.jq_shim", "-r", ".a"],
            [sys.executable, "-x", str(SHIM_BIN / "jq.bat"), "-r", ".a"],
        ):
            result = subprocess.run(
                cmd, input=json.dumps({"a": text}).encode("utf-8"), capture_output=True,
                cwd=str(PROJECT_ROOT), env=env, timeout=60,
            )
            assert result.returncode == 0, result.stderr
            assert result.stdout.strip() == text.encode("utf-8")
