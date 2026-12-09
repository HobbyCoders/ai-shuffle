"""
bin/jq (bash) and bin/jq.bat (cmd) run app/core/jq_shim from the install they
belong to, so hooks can call jq with any Python 3 standard library, from any
working directory and in a wiped environment. These tests run them end to end.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from app.core.jq_shim.launch import CHILD_ENV_PATHS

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


def _copy_install(root, fluid_parts):
    """An install with app/ at ``root`` and only child_env.py of fluid, at ``fluid_parts``."""
    for rel in ("app/__init__.py", "app/core/__init__.py"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes((SHIM_DIR.parents[2] / rel).read_bytes())
    shutil.copytree(SHIM_DIR, root / "app" / "core" / "jq_shim", ignore=shutil.ignore_patterns("__pycache__"))
    target = root.joinpath(*fluid_parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes((SHIM_DIR.parents[2] / "fluid" / "fluid" / "tools" / "child_env.py").read_bytes())
    return root / "app" / "core" / "jq_shim" / "bin"


@pytest.mark.parametrize("parts", CHILD_ENV_PATHS, ids=["source", "desktop", "docker"])
@pytest.mark.parametrize("name", ["jq", "jq.bat"])
def test_launcher_needs_no_installed_fluid(tmp_path, parts, name):
    # Hooks may run any python3 (a project venv) or a JQ_SHIM_PYTHON without fluid:
    # each layout's shipped child_env.py must be found. A poisoned fluid on
    # PYTHONPATH stands in for an interpreter that cannot import fluid.
    if name == "jq" and sys.platform == "win32":
        pytest.skip("Git Bash runs bin/jq on Windows; test_integration covers it")
    root = tmp_path / "install"
    bin_dir = _copy_install(root, parts)
    poison = tmp_path / "poison" / "fluid"
    poison.mkdir(parents=True)
    (poison / "__init__.py").write_text("raise SystemExit('imported an installed fluid')\n")
    env = {"PYTHONPATH": str(poison.parent), "JQ_SHIM_NO_FALLBACK": "1",
           **({"SYSTEMROOT": os.environ["SYSTEMROOT"]} if sys.platform == "win32" else {})}
    if name == "jq":
        env["JQ_SHIM_PYTHON"] = sys.executable
    launcher = bin_dir / name
    command = ["bash", str(launcher)] if name == "jq" else [sys.executable, "-x", str(launcher)]
    result = subprocess.run(command + ["-c", ".a"], input=b'{"a":1}', cwd=tmp_path, env=env,
                            capture_output=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == b"1"


def test_docker_child_env_path_matches_dockerfile():
    # CHILD_ENV_PATHS' last entry is the image layout: app/ in /app, fluid/ in /opt/fluid.
    dockerfile = (SHIM_DIR.parents[2] / "Dockerfile").read_text()
    assert "WORKDIR /app\n" in dockerfile and "COPY fluid/ /opt/fluid/\n" in dockerfile
    assert "COPY --chown=root:root app/ ./app/\n" in dockerfile


@pytest.mark.skipif(sys.platform == "win32", reason="bash shim is exercised via Git Bash elsewhere")
def test_bash_launcher_keeps_pythonioencoding(tmp_path):
    # Like the old embedded copy, the launcher honours PYTHONIOENCODING (and the
    # other PYTHON* settings) of the hook's environment.
    env = {"PYTHONIOENCODING": "latin-1", "JQ_SHIM_PYTHON": sys.executable, "JQ_SHIM_NO_FALLBACK": "1"}
    result = subprocess.run(["bash", str(SHIM_DIR / "bin" / "jq"), "-ce", '. == "caf\\u00e9"'],
                            input='"café"'.encode("latin-1"), cwd=tmp_path, env=env,
                            capture_output=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == b"true"


@pytest.mark.skipif(sys.platform == "win32", reason="fake python3 uses a POSIX shebang")
def test_bash_launcher_prefers_jq_shim_python(tmp_path):
    # A hook may put another python3 first on PATH (a project venv): the shim
    # runs the interpreter hook_service exports instead.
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
