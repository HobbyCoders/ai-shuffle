"""Startup repair uses real config/worktree state; only daemon stops are faked."""
import json
import logging
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core import fsmonitor_cleanup as cleanup
from app.db import checkouts, database, projects_v2
from tests.git_repo_helpers import git, hermetic_git_env, init_repo
from tests.shared_fixtures import foreign_keys_off  # noqa: F401


@pytest.fixture
def install(mock_db, monkeypatch, tmp_path):
    hermetic_git_env(monkeypatch, tmp_path)
    monkeypatch.setattr(cleanup, "sys", SimpleNamespace(platform="darwin"))
    return f"{cleanup.MARKER}:{cleanup.settings.effective_instance_id}"


def register(repo, name="repair"):
    database.create_project(name, name, None, str(repo))


@pytest.fixture
def stops(monkeypatch):
    calls = []
    real_git = cleanup._git

    def run(path, *args, **kwargs):
        if args == ("fsmonitor--daemon", "stop"):
            # The real config mutation must precede each daemon stop.
            assert git(path, "config", "--local", "--get", "core.fsmonitor", check=False) == ""
            calls.append(Path(path))
            return 0, ""
        return real_git(path, *args, **kwargs)

    monkeypatch.setattr(cleanup, "_git", run)
    return calls


@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_registered_projects_and_worktrees_are_repaired_once(install, stops, tmp_path, monkeypatch, caplog, platform):
    monkeypatch.setattr(cleanup, "sys", SimpleNamespace(platform=platform))
    repo = init_repo(tmp_path / "repo")
    register(repo)
    worktree = tmp_path / "worktree with spaces-é"
    git(repo, "worktree", "add", "-q", "-b", "repair", str(worktree))
    git(repo, "config", "--local", "core.fsmonitor", "true")
    with caplog.at_level(logging.INFO, logger=cleanup.__name__):
        cleanup._cleanup(threading.Event())
    assert set(stops) == {repo, worktree}
    assert len(stops) == 2
    assert git(repo, "config", "--local", "--get", "core.fsmonitor", check=False) == ""
    assert database.get_system_setting(install) == "1"
    lines = [r.message for r in caplog.records if r.name == cleanup.__name__]
    assert len(lines) == 1
    assert "repos fixed=1, daemons stopped=2" in lines[0]
    # User explicitly re-enables it after migration: a later boot must respect it.
    git(repo, "config", "--local", "core.fsmonitor", "true")
    cleanup._cleanup(threading.Event())
    assert git(repo, "-c", "core.fsmonitor=false", "config", "--local", "--get", "core.fsmonitor") == "true"
    assert len(stops) == 2


def test_multiple_local_values_are_left_alone(install, stops, tmp_path):
    repo = init_repo(tmp_path / "repo")
    register(repo)
    git(repo, "config", "--add", "core.fsmonitor", "true")
    git(repo, "config", "--add", "core.fsmonitor", "custom-hook")
    before = (repo / ".git" / "config").read_bytes()
    cleanup._cleanup(threading.Event())
    assert (repo / ".git" / "config").read_bytes() == before
    assert not stops


def test_local_true_removed_without_touching_global(install, stops, tmp_path):
    repo = init_repo(tmp_path / "repo")
    register(repo)
    git(repo, "config", "--global", "core.fsmonitor", "true")
    git(repo, "config", "--local", "core.fsmonitor", "true")
    before = Path(os.environ["GIT_CONFIG_GLOBAL"]).read_bytes()
    cleanup._cleanup(threading.Event())
    assert Path(os.environ["GIT_CONFIG_GLOBAL"]).read_bytes() == before
    assert git(repo, "-c", "core.fsmonitor=false", "config", "--local", "--get", "core.fsmonitor", check=False) == ""
    assert stops == [repo]


def test_canonical_local_checkouts_not_remote_ones(install, stops, tmp_path):
    repo = init_repo(tmp_path / "repo")
    remote = init_repo(tmp_path / "remote")
    project = projects_v2.upsert_project("local:cleanup", name="Cleanup")
    checkouts.upsert_checkout(project["id"], cleanup.settings.effective_instance_id,
                             str(repo), branch="main")
    checkouts.upsert_checkout(project["id"], "another-install", str(remote), branch="main")
    for path in (repo, remote):
        git(path, "config", "--local", "core.fsmonitor", "true")
    cleanup._cleanup(threading.Event())
    assert stops == [repo]
    assert git(remote, "-c", "core.fsmonitor=false", "config", "--local", "--get", "core.fsmonitor") == "true"


@pytest.mark.parametrize("missing", [True, False])
def test_stale_worktree_does_not_block_completion(install, stops, tmp_path, missing):
    import shutil

    repo = init_repo(tmp_path / "repo")
    register(repo)
    stale = tmp_path / "stale"
    git(repo, "worktree", "add", "-q", "-b", "stale", str(stale))
    if missing:
        shutil.rmtree(stale)  # Only the disposable checkout created by this test.
    else:
        (stale / ".git").unlink()  # Existing directory, now listed as prunable.
    listing = git(repo, "worktree", "list", "--porcelain")
    assert "prunable" in listing
    git(repo, "config", "--local", "core.fsmonitor", "true")
    cleanup._cleanup(threading.Event())
    assert stops == [repo]
    assert database.get_system_setting(install) == "1"


def test_missing_persisted_pending_path_does_not_block_other_repos(install, stops, tmp_path):
    database.set_system_setting(install, json.dumps([str(tmp_path / "gone")]))
    repo = init_repo(tmp_path / "repo")
    register(repo)
    git(repo, "config", "--local", "core.fsmonitor", "true")
    cleanup._cleanup(threading.Event())
    assert stops == [repo]
    assert database.get_system_setting(install) == "1"


def test_stop_progress_is_persisted_before_next_path(install, tmp_path, monkeypatch):
    repo = init_repo(tmp_path / "repo")
    register(repo)
    worktree = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "wt", str(worktree))
    git(repo, "config", "--local", "core.fsmonitor", "true")
    real_git = cleanup._git
    cancelled = threading.Event()
    calls = []

    def run(path, *args, **kwargs):
        if args == ("fsmonitor--daemon", "stop"):
            calls.append(Path(path))
            if len(calls) == 1:
                cancelled.set()  # Simulate shutdown just after the first stop.
            return 0, ""
        return real_git(path, *args, **kwargs)

    monkeypatch.setattr(cleanup, "_git", run)
    cleanup._cleanup(cancelled)
    assert calls == [repo]
    assert json.loads(database.get_system_setting(install)) == [os.path.normcase(os.path.abspath(worktree))]
    cleanup._cleanup(threading.Event())
    assert calls == [repo, worktree]
    assert database.get_system_setting(install) == "1"


def test_failed_path_does_not_block_other_worktrees(install, tmp_path, monkeypatch):
    repo = init_repo(tmp_path / "repo")
    register(repo)
    worktree = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "wt", str(worktree))
    git(repo, "config", "--local", "core.fsmonitor", "true")
    real_git = cleanup._git
    calls = []

    def run(path, *args, **kwargs):
        if args == ("fsmonitor--daemon", "stop"):
            calls.append(Path(path))
            return (1, "unavailable") if Path(path) == repo else (0, "")
        return real_git(path, *args, **kwargs)

    monkeypatch.setattr(cleanup, "_git", run)
    cleanup._cleanup(threading.Event())
    assert calls == [repo, worktree]
    assert database.get_system_setting(install) == "1"


@pytest.mark.parametrize("where", ["enumerate", "read-marker", "write-marker", "git"])
def test_failures_never_escape(install, tmp_path, monkeypatch, where):
    repo = init_repo(tmp_path / "repo")
    register(repo)
    git(repo, "config", "--local", "core.fsmonitor", "true")

    def fail(*args, **kwargs):
        raise OSError("unavailable")

    target, name = {
        "enumerate": (cleanup, "_project_repos"),
        "read-marker": (database, "get_system_setting"),
        "write-marker": (database, "set_system_setting"),
        "git": (cleanup, "_git"),
    }[where]
    monkeypatch.setattr(target, name, fail)
    cleanup._cleanup(threading.Event())


def test_total_budget_and_cancellation_keep_marker_unfinished(install, stops, tmp_path, monkeypatch):
    repo = init_repo(tmp_path / "repo")
    register(repo)
    git(repo, "config", "--local", "core.fsmonitor", "true")
    monkeypatch.setattr(cleanup, "TOTAL_TIMEOUT", 0)
    cleanup._cleanup(threading.Event())
    assert database.get_system_setting(install) is None
    assert not stops
    monkeypatch.setattr(cleanup, "TOTAL_TIMEOUT", 60)
    cancelled = threading.Event()
    cancelled.set()
    cleanup._cleanup(cancelled)
    assert database.get_system_setting(install) is None
