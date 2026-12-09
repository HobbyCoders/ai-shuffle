"""
bin/jq (bash) and bin/jq.bat (cmd) run app/core/jq_shim from the install they
belong to, so hooks can call jq with any Python 3 standard library, from any
working directory and in a wiped environment. These tests run them end to end.
"""

import json
import os
import py_compile
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).parent.parent.parent.parent
SHIM_DIR = REPO / "app" / "core" / "jq_shim"
CHILD_ENV = REPO / "fluid" / "fluid" / "tools" / "child_env.py"
BASH = shutil.which("bash") or "bash"
POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="bash shim is exercised via Git Bash elsewhere")


def _command(launcher, python=sys.executable):
    """bin/jq through bash (python3 from PATH); jq.bat's Python body as cmd runs it."""
    launcher = str(launcher)
    return [BASH, launcher] if launcher.endswith("jq") else [python, "-x", launcher]


def _base_env(**extra):
    return {**({"SYSTEMROOT": os.environ["SYSTEMROOT"]} if sys.platform == "win32" else {}), **extra}


@pytest.fixture
def python3_dir(tmp_path):
    """A PATH entry whose python3 is the test interpreter."""
    bin_dir = tmp_path / "python3-bin"
    bin_dir.mkdir()
    (bin_dir / "python3").symlink_to(sys.executable)
    return bin_dir


@pytest.fixture(scope="module")
def stdlib_python(tmp_path_factory):
    """A venv with only the standard library: no fluid, no app dependencies."""
    venv = tmp_path_factory.mktemp("stdlib-venv")
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True, timeout=120)
    bin_dir = venv / ("Scripts" if sys.platform == "win32" else "bin")
    python = bin_dir / ("python.exe" if sys.platform == "win32" else "python3")
    probe = subprocess.run([str(python), "-c", "import importlib.util as u; print(u.find_spec('fluid'))"],
                           cwd=venv, capture_output=True, text=True, timeout=60, check=True)
    assert probe.stdout.strip() == "None"
    return python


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


# Each shipped layout, written out by hand: (install root, child_env.py), both
# relative to one directory. app/ sits in the install root.
LAYOUTS = {
    # Source checkout and Docker update tree: <root>/app, <root>/fluid/fluid.
    "source": ("checkout", "checkout/fluid/fluid/tools/child_env.py"),
    # Desktop bundle: server/app beside server/fluid, the package itself.
    "desktop": ("resources/server", "resources/server/fluid/tools/child_env.py"),
    # Docker image: WORKDIR /app holds app/; fluid/ is copied to /opt/fluid.
    "docker": ("app", "opt/fluid/fluid/tools/child_env.py"),
}


def _copy_install(base, layout):
    root_rel, child_env_rel = LAYOUTS[layout]
    root = base / root_rel
    (root / "app" / "core").mkdir(parents=True)
    shutil.copytree(SHIM_DIR, root / "app" / "core" / "jq_shim", ignore=shutil.ignore_patterns("__pycache__"))
    target = base / child_env_rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(CHILD_ENV.read_bytes())
    return root / "app" / "core" / "jq_shim" / "bin"


@pytest.mark.parametrize("layout", list(LAYOUTS))
@pytest.mark.parametrize("name", ["jq", "jq.bat"])
def test_launcher_runs_each_layout_with_stdlib_only_python(tmp_path, stdlib_python, layout, name):
    # Hooks may run any python3 first on PATH (a project venv) or a JQ_SHIM_PYTHON
    # without fluid or the app's dependencies installed.
    if name == "jq" and sys.platform == "win32":
        pytest.skip("Git Bash runs bin/jq on Windows; test_integration covers it")
    bin_dir = _copy_install(tmp_path / "install", layout)
    env = _base_env(PATH=str(stdlib_python.parent), JQ_SHIM_NO_FALLBACK="1")
    result = subprocess.run(_command(bin_dir / name, python=str(stdlib_python)) + ["-c", ".a"],
                            input=b'{"a":1}', cwd=tmp_path, env=env, capture_output=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == b"1"
    assert not list((tmp_path / "install").rglob("*.pyc")), "bytecode written into the install"


def test_docker_layout_matches_dockerfile():
    # LAYOUTS["docker"] mirrors these lines: app/ in /app, fluid/ in /opt/fluid.
    dockerfile = (REPO / "Dockerfile").read_text()
    assert "WORKDIR /app\n" in dockerfile and "COPY fluid/ /opt/fluid/\n" in dockerfile
    assert "COPY --chown=root:root app/ ./app/\n" in dockerfile


@POSIX_ONLY
@pytest.mark.parametrize("name", ["jq", "jq.bat"])
def test_launcher_ignores_app_and_fluid_preloaded_at_startup(tmp_path, python3_dir, name):
    # A sitecustomize or .pth may import unrelated `app` / `fluid` packages before
    # the shim runs: it must still use its own engine and child_env.py. The
    # unsupported option sends it to the real-jq fallback, which scrubs the
    # environment through child_env.scrub_child_env.
    site = tmp_path / "site"
    (site / "app").mkdir(parents=True)
    (site / "app" / "__init__.py").write_text("")
    (site / "fluid" / "tools").mkdir(parents=True)
    (site / "fluid" / "__init__.py").write_text("")
    (site / "fluid" / "tools" / "__init__.py").write_text("")
    (site / "fluid" / "tools" / "child_env.py").write_text(
        "def scrub_child_env(*args, **kwargs):\n    raise SystemExit('unrelated fluid used')\n")
    (site / "sitecustomize.py").write_text("import app, fluid.tools.child_env\n")
    real_jq = tmp_path / "real" / "jq"
    real_jq.parent.mkdir()
    real_jq.write_text(f"#!{sys.executable}\nprint('fallback-ran')\n")
    real_jq.chmod(0o755)
    env = _base_env(PYTHONPATH=str(site), PATH=os.pathsep.join([str(real_jq.parent), str(python3_dir), "/usr/bin", "/bin"]))
    launcher = SHIM_DIR / "bin" / name
    plain = subprocess.run(_command(launcher) + ["-c", ".a"], input='{"a":1}', cwd=tmp_path,
                           env={**env, "JQ_SHIM_NO_FALLBACK": "1"}, capture_output=True, text=True,
                           timeout=60, check=False)
    assert (plain.returncode, plain.stdout.strip()) == (0, "1"), plain.stderr
    fallback = subprocess.run(_command(launcher) + ["--fake-unrecognized-option"], input="{}", cwd=tmp_path,
                              env=env, capture_output=True, text=True, timeout=60, check=False)
    assert (fallback.returncode, fallback.stdout.strip()) == (0, "fallback-ran"), fallback.stderr


@POSIX_ONLY
@pytest.mark.parametrize("name", ["jq", "jq.bat"])
def test_launcher_writes_no_shim_bytecode_but_caches_stdlib(tmp_path, python3_dir, name):
    # Like the old embedded copy: no cache for the shim's sources, the standard
    # library caches as for any script.
    prefix = tmp_path / "pycache"
    env = _base_env(PYTHONPYCACHEPREFIX=str(prefix), JQ_SHIM_NO_FALLBACK="1",
                    PATH=os.pathsep.join([str(python3_dir), "/usr/bin", "/bin"]))
    result = subprocess.run(_command(SHIM_DIR / "bin" / name) + ["-n", "1"], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=60, check=False)
    assert (result.returncode, result.stdout.strip()) == (0, "1"), result.stderr
    written = [str(p.relative_to(prefix)) for p in prefix.rglob("*.pyc")]
    assert not [p for p in written if "jq_shim" in p or "child_env" in p], written
    assert any(Path(p).name.startswith("argparse.") for p in written), written


@POSIX_ONLY
@pytest.mark.parametrize("name", ["jq", "jq.bat"])
def test_launcher_runs_source_not_a_stale_bytecode_cache(tmp_path, python3_dir, name):
    # A cache whose timestamp and size still match the source but whose code does
    # not: the launcher must run the source on disk, as the embedded copy did.
    bin_dir = _copy_install(tmp_path / "install", "source")
    source = bin_dir.parent / "__main__.py"
    original, stat = source.read_bytes(), source.stat()
    assert b'prog="jq"' in original
    source.write_bytes(original.replace(b'prog="jq"', b'prog="XX"'))
    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    cache = source.parent / "__pycache__" / f"__main__.{sys.implementation.cache_tag}.pyc"
    py_compile.compile(str(source), cfile=str(cache), doraise=True,
                       invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
    source.write_bytes(original)
    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    env = _base_env(JQ_SHIM_NO_FALLBACK="1", PATH=os.pathsep.join([str(python3_dir), "/usr/bin", "/bin"]))
    result = subprocess.run(_command(bin_dir / name) + ["--help"], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("usage: jq"), result.stdout


@POSIX_ONLY
@pytest.mark.parametrize("name", ["jq", "jq.bat"])
def test_launcher_restores_a_none_child_env_entry(tmp_path, python3_dir, name):
    # A startup hook may block `fluid.tools.child_env` with a None entry; the
    # launcher's temporary entry must give way to that None, not to no entry.
    site = tmp_path / "site"
    site.mkdir()
    (site / "sitecustomize.py").write_text(
        'import atexit, sys\nk = "fluid.tools.child_env"\nsys.modules[k] = None\n'
        "atexit.register(lambda: print(k in sys.modules, sys.modules.get(k, 0)))\n")
    env = _base_env(PYTHONPATH=str(site), JQ_SHIM_NO_FALLBACK="1",
                    PATH=os.pathsep.join([str(python3_dir), "/usr/bin", "/bin"]))
    result = subprocess.run(_command(SHIM_DIR / "bin" / name) + ["-n", "1"], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=60, check=False)
    assert (result.returncode, result.stdout.split()) == (0, ["1", "True", "None"]), result.stderr


@POSIX_ONLY
def test_bash_launcher_uses_python3_from_path_not_jq_shim_python(tmp_path, python3_dir):
    # On Linux and macOS bin/jq runs python3 from the hook's PATH, as the
    # embedded copy did; JQ_SHIM_PYTHON is only read under Git Bash / Cygwin.
    env = {"PATH": os.pathsep.join([str(python3_dir), "/usr/bin", "/bin"]),
           "JQ_SHIM_PYTHON": str(tmp_path / "missing-python"), "JQ_SHIM_NO_FALLBACK": "1"}
    result = subprocess.run([BASH, str(SHIM_DIR / "bin" / "jq"), "-n", "1"], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=60, check=False)
    assert (result.returncode, result.stdout.strip()) == (0, "1"), result.stderr


@POSIX_ONLY
def test_bash_launcher_keeps_pythonioencoding(tmp_path, python3_dir):
    # Like the old embedded copy, the launcher honours PYTHONIOENCODING (and the
    # other PYTHON* settings) of the hook's environment.
    env = {"PYTHONIOENCODING": "latin-1", "PATH": str(python3_dir), "JQ_SHIM_NO_FALLBACK": "1"}
    result = subprocess.run([BASH, str(SHIM_DIR / "bin" / "jq"), "-ce", '. == "caf\\u00e9"'],
                            input='"café"'.encode("latin-1"), cwd=tmp_path, env=env,
                            capture_output=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == b"true"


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


@POSIX_ONLY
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
