"""Guards in tests/conftest.py that keep a test run off the launching worker."""
import os
import subprocess
import sys
from pathlib import Path

from tests.conftest import _isolate_test_git_discovery

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_real_pg_run_refuses_app_modules_imported_before_conftest(tmp_path):
    """A ``-p`` plugin that imports an app module before tests/conftest.py rebuilt
    the settings left that module bound to the launching worker's settings, so a
    real-PostgreSQL run opened the worker's own database and ran the suite's
    schema set-up and index DDL there, holding locks that ended live agent turns.
    Collecting must fail before any test can connect.
    """
    (tmp_path / "preload_app_plugin.py").write_text("import app.db.base  # noqa: F401\n")
    # The plugin's import reads settings before conftest can isolate them: give
    # it an empty env file and a throwaway data dir, never the checkout's.
    empty_env = tmp_path / "empty.env"
    empty_env.write_text("")
    env = {
        key: value for key, value in os.environ.items()
        # The caller's own pytest plugins may not import from the child's path.
        if key not in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS")
    }
    env.update(
        ALLOW_REAL_PG="1",
        # Nothing listens here; the guard must refuse before anything connects.
        TEST_POSTGRES_DSN="postgresql://nobody@127.0.0.1:9/none",
        PYTHONPATH=os.pathsep.join([str(tmp_path), str(REPO_ROOT)]),
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        AI_SHUFFLE_ENV_FILE=str(empty_env),
        DATA_DIR=str(tmp_path / "data"),
    )
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "preload_app_plugin", "--collect-only", "-q",
         "-o", "addopts=", "-p", "no:cacheprovider",
         str(REPO_ROOT / "tests" / "test_conftest_guard.py")],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120,
    )
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "still point at the launching worker's database" in output, output
    assert "app.db.base" in output, output


def test_git_ceiling_stops_discovery_above_basetemp(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    subprocess.run(["git", "init", str(checkout)], check=True, capture_output=True)
    base = checkout / "caller-basetemp"
    folder = base / "test-folder"
    folder.mkdir(parents=True)
    inherited = str(tmp_path / "existing-ceiling")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", inherited)

    _isolate_test_git_discovery.__wrapped__(monkeypatch, folder)

    assert os.environ["GIT_CEILING_DIRECTORIES"].split(os.pathsep) == [inherited, str(base)]
    result = subprocess.run(["git", "-C", str(folder), "rev-parse", "--show-toplevel"],
                            capture_output=True, text=True)
    assert result.returncode != 0, result.stdout
