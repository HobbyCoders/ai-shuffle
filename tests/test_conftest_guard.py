"""Guards in tests/conftest.py that keep a test run off the launching worker."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _fact_write_flush_level(root: Path) -> int:
    """SQLite's flush level on a fact store's write connection (0 off, 2 full)."""
    from fluid.codemode.fact_db import FactDB

    with FactDB(root).connection(create=True) as con:
        return con.execute("PRAGMA synchronous").fetchone()[0]


def test_memory_stores_skip_disk_flushes_in_tests(tmp_path):
    assert _fact_write_flush_level(tmp_path) == 0


@pytest.mark.real_sqlite_flush
def test_a_marked_test_keeps_the_products_disk_flushes(tmp_path):
    assert _fact_write_flush_level(tmp_path) == 2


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


def test_no_inherited_git_settings():
    """Alone this says little; the next test runs it in a shell that has some."""
    assert not [name for name in os.environ if name.startswith(
        ("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))]


def test_git_settings_of_the_launching_shell_are_dropped():
    env = {key: value for key, value in os.environ.items() if key not in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS")}
    env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="safe.bareRepository", GIT_CONFIG_VALUE_0="explicit")
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         f"{__file__}::test_no_inherited_git_settings"],
        env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
