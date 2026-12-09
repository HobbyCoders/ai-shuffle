"""
bin/jq (bash) and bin/jq.bat (cmd) run app/core/jq_shim from the install they
belong to, so hooks can call jq with any Python 3 standard library, from any
working directory and in a wiped environment. These tests run them end to end.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SHIM_DIR = Path(__file__).parent.parent.parent.parent / "app" / "core" / "jq_shim"


@pytest.mark.parametrize("name", ["jq", "jq.bat"])
def test_launcher_runs_in_wiped_environment_from_foreign_directory(tmp_path, name):
    # Modules in the working directory must not shadow the shim's or the stdlib's.
    (tmp_path / "json.py").write_text("raise SystemExit('json.py from the working directory')\n")
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "__init__.py").write_text("raise SystemExit('app from the working directory')\n")
    launcher = str(SHIM_DIR / "bin" / name)
    args = ["-c", "[.[] | .a]"]
    if name == "jq" and sys.platform == "win32":
        pytest.skip("Git Bash runs bin/jq on Windows; test_integration covers it")
    if name == "jq":
        command, env = ["bash", launcher, *args], {}  # env -i: bare python3, no PATH
    elif sys.platform == "win32":
        # The cmd.exe fallback for hooks when no Git Bash exists: jq found on PATH.
        command = 'jq -c "[.[] | .a]"'
        env = {"SYSTEMROOT": os.environ["SYSTEMROOT"], "PATH": str(SHIM_DIR / "bin"),
               "JQ_SHIM_PYTHON": sys.executable}
    else:
        command, env = [sys.executable, "-x", launcher, *args], {}
    result = subprocess.run(command, input='[{"a":1},{"a":"é"}]'.encode(), cwd=tmp_path, env=env,
                            shell=isinstance(command, str), capture_output=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == '[1,"é"]'.encode()


@pytest.mark.skipif(sys.platform == "win32", reason="fake python3 uses a POSIX shebang")
def test_bash_launcher_prefers_jq_shim_python(tmp_path):
    # A hook may put another python3 first on PATH (a project venv); in the Docker
    # image only the backend's interpreter, which hook_service exports, has fluid.
    fake = tmp_path / "python3"
    fake.write_text("#!/bin/sh\nexit 97\n")
    fake.chmod(0o755)
    env = {"PATH": str(tmp_path) + os.pathsep + os.environ["PATH"], "JQ_SHIM_PYTHON": sys.executable}
    result = subprocess.run(["bash", str(SHIM_DIR / "bin" / "jq"), "-c", ".a"], input='{"a":1}', cwd=tmp_path,
                            env=env, capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "1"


def _run_bat_copy(*args, input_data):
    env = os.environ.copy()
    env["JQ_SHIM_NO_FALLBACK"] = "1"
    return subprocess.run(
        [sys.executable, "-x", str(SHIM_DIR / "bin" / "jq.bat"), *args],
        input=input_data, capture_output=True, text=True, env=env, timeout=60, check=False,
    )


@pytest.mark.skipif(sys.platform == "win32", reason="fake executable uses a POSIX shebang")
@pytest.mark.parametrize("name", ["jq", "jq.bat"])
def test_standalone_fallback_scrubs_cloud_credentials(tmp_path, name):
    cloud = {
        "CLAUDE_CODE_USE_BEDROCK": "1", "AWS_SECRET_ACCESS_KEY": "fake-aws-secret",
        "GOOGLE_APPLICATION_CREDENTIALS": "/fake/service-account.json",
        "AZURE_CLIENT_SECRET": "fake-azure-secret", "ANTHROPIC_AUTH_TOKEN": "fake-gateway-token",
        "ANTHROPIC_BASE_URL": "https://fake.invalid", "ANTHROPIC_API_KEY": "fake-gateway-key",
    }
    real_jq = tmp_path / "jq"
    real_jq.write_text(
        f"#!{sys.executable}\nimport os\n"
        + "assert not set(" + repr(tuple(cloud)) + ") & os.environ.keys()\n"
        + "assert os.environ['JQ_SHIM_NO_FALLBACK'] == '1'\nprint('fallback-clean')\n"
    )
    real_jq.chmod(0o755)
    env = {**os.environ, **cloud, "PYTHONPATH": "", "JQ_SHIM_PYTHON": sys.executable,
           "FLUID_CHILD_ENV_PASSTHROUGH": ",".join(cloud),
           "PATH": str(tmp_path) + os.pathsep + os.environ.get("PATH", "")}
    env.pop("JQ_SHIM_NO_FALLBACK", None)
    command = (["bash", str(SHIM_DIR / "bin" / name)] if name == "jq" else
               [sys.executable, "-x", str(SHIM_DIR / "bin" / name)])
    result = subprocess.run(command + ["--fake-unrecognized-option"], cwd=tmp_path, env=env,
                            input="{}", capture_output=True, text=True, timeout=10, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "fallback-clean"


def test_bat_copy_runs_under_python_x():
    result = _run_bat_copy("-c", "[.[] | .a]", input_data='[{"a":1},{"a":2}]')
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [1, 2]


@pytest.mark.skipif(sys.platform == "win32", reason="bash shim is exercised via Git Bash elsewhere")
def test_bash_copy_regressions():
    env = os.environ.copy()
    env["JQ_SHIM_NO_FALLBACK"] = "1"
    cases = [
        ("[.[] | .a]", '[{"a":1},{"a":2}]', "[1,2]"),
        (".[] | select(.a > 1) | .a", '[{"a":1},{"a":2}]', "2"),
        (".[] | .a | tostring", '[{"a":1}]', '"1"'),
        (".d | not", '{"d":false}', "true"),
    ]
    for program, data, expected in cases:
        result = subprocess.run(
            ["bash", str(SHIM_DIR / "bin" / "jq"), "-c", program],
            input=data, capture_output=True, text=True, env=env, timeout=60, check=False,
        )
        assert result.returncode == 0, (program, result.stderr)
        assert result.stdout.strip() == expected, program
