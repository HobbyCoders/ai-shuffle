"""Regression coverage for the Fluid test suite's filesystem isolation."""

import os
import subprocess
import sys

import pytest

# Import during collection, before isolate_home runs: HOME alone cannot fix
# this cached path.

from tests.conftest import guard_skills_writes


@pytest.mark.parametrize("operation", [
    "write", "append", "os_open", "mkdir", "replace_source", "replace_target",
    "unlink", "rmdir", "touch",
])
def test_write_guard_blocks_mutations_before_they_happen(tmp_path, operation):
    # A synthetic developer store proves the guard without risking the real
    # one, even if the guard itself regresses.
    root = tmp_path / "developer-home" / ".fluid" / "skills"
    root.mkdir(parents=True)
    memory = root / "memories.json"
    memory.write_text("original", encoding="utf-8")
    stamp = memory.stat().st_mtime_ns
    source = tmp_path / "replacement"
    source.write_text("replacement", encoding="utf-8")

    with guard_skills_writes(root):
        with pytest.raises(pytest.fail.Exception, match="real Fluid skills store"):
            if operation == "write":
                memory.write_text("junk", encoding="utf-8")
            elif operation == "append":
                with memory.open("a", encoding="utf-8") as stream:
                    stream.write("junk")
            elif operation == "os_open":
                fd = os.open(memory, os.O_WRONLY | os.O_TRUNC)
                os.close(fd)
            elif operation == "mkdir":
                (root / "new-skill").mkdir()
            elif operation == "replace_source":
                memory.replace(tmp_path / "moved")
            elif operation == "replace_target":
                source.replace(memory)
            elif operation == "unlink":
                memory.unlink()
            elif operation == "rmdir":
                root.rmdir()
            elif operation == "touch":
                memory.touch()
        assert memory.read_text(encoding="utf-8") == "original"  # reads allowed
        assert memory.stat().st_mtime_ns == stamp
        # A path sharing only the prefix is not inside the protected store.
        sibling = root.with_name("skills-backup")
        sibling.mkdir()
        (sibling / "allowed").write_text("allowed", encoding="utf-8")

    # The hook is inert once its context ends.
    memory.write_text("allowed after guard", encoding="utf-8")


def test_fact_stores_skip_disk_flushes_in_tests(tmp_path):
    from fluid.codemode.fact_db import FactDB

    for usage in (False, True):
        with FactDB(tmp_path).connection(create=True, usage=usage) as con:
            assert con.execute("PRAGMA synchronous").fetchone()[0] == 0


def test_write_guard_is_not_swallowed_by_best_effort_saves(tmp_path):
    root = tmp_path / "protected-skills"
    root.mkdir()
    with guard_skills_writes(root):
        with pytest.raises(pytest.fail.Exception, match="real Fluid skills store"):
            try:
                (root / "memories.json").write_text("junk", encoding="utf-8")
            except Exception:
                pass
    assert not (root / "memories.json").exists()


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
