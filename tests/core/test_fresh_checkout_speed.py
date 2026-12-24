"""What a new checkout costs after its files are on disk."""
import os
import subprocess
import threading
import time

import pytest

from app.core import checkout_manager, git_worktree_ops as ops
from app.core.git_service import git_service
from tests.core.test_checkout_materialization import (
    RUNNER,
    base_checkout as base_checkout,
    project as project,
    workspace_root as workspace_root,
)
from tests.shared_fixtures import foreign_keys_off as foreign_keys_off


def _git(cwd, *args, **kwargs):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, **kwargs).stdout


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    for number in range(20):
        (root / f"file-{number}.txt").write_text(f"content {number}\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "initial")
    return root


posix_only = pytest.mark.skipif(os.utime not in os.supports_fd, reason="needs futimens")


@pytest.fixture
def fresh(repo, tmp_path, monkeypatch):
    """A new checkout whose files and index were written in the same second."""
    monkeypatch.setattr(ops, "SETTLE_INDEX_MIN_FILES", 1)
    path = tmp_path / "fresh"
    time.sleep(1.02 - time.time() % 1)  # Start of a second, so all of it lands in this one.
    assert git_service.add_worktree(str(repo), str(path), "fix/fresh", new_branch=True)[0]
    return path, ops.FreshIndex(git_service._run_git, str(path))


def _racy_entries(path):
    """Entries Git cannot trust: not older than the index, by whole seconds."""
    index = os.stat(os.path.join(path, _git(path, "rev-parse", "--git-path", "index").strip()))
    names = [n for n in _git(path, "ls-files", "-z").split("\0") if n]
    return sum(int(os.lstat(path / n).st_mtime) >= int(index.st_mtime) for n in names)


@posix_only
def test_settled_index_leaves_nothing_to_reread(fresh):
    path, index = fresh
    assert _racy_entries(path) == 20
    assert index.settle() is True
    assert _racy_entries(path) == 0
    assert _git(path, "status", "--porcelain") == ""
    # Same length, so only the timestamp can give it away.
    (path / "file-3.txt").write_text("CONTENT 3\n")
    assert _git(path, "status", "--porcelain").strip() == "M file-3.txt"


@posix_only
def test_change_in_the_same_second_is_never_hidden(fresh):
    path, index = fresh
    (path / "file-3.txt").write_text("CONTENT 3\n")
    assert index.settle() is False
    assert _git(path, "status", "--porcelain").strip() == "M file-3.txt"


@posix_only
def test_index_the_agent_wrote_meanwhile_is_not_touched(fresh):
    path, index = fresh
    (path / "file-3.txt").write_text("CONTENT 3\n")
    _git(path, "add", "file-3.txt")
    (path / "file-3.txt").write_text("CoNtEnT 3\n")
    written = os.stat(path / _git(path, "rev-parse", "--git-path", "index").strip()).st_mtime_ns
    index.settle()
    assert os.stat(path / _git(path, "rev-parse", "--git-path", "index").strip()).st_mtime_ns == written
    assert _git(path, "status", "--porcelain").strip() == "MM file-3.txt"


@posix_only
def test_settling_never_takes_the_index_lock(fresh, monkeypatch):
    path, index = fresh
    commands = []
    run = index.run_git
    index.run_git = lambda cwd, args, **kw: commands.append(args[0]) or run(cwd, args, **kw)
    lock = path / (_git(path, "rev-parse", "--git-path", "index").strip() + ".lock")
    lock.touch()  # The agent's own `git add` holds it.
    assert index.settle() is True
    assert commands == ["ls-files"] and lock.exists()


def test_removed_checkout_is_left_alone(fresh, repo):
    path, index = fresh
    _git(repo, "worktree", "remove", "--force", str(path))
    assert index.settle() is False
    assert index.fd is None


def test_without_touchable_files_the_refresh_runs_before_anyone_uses_it(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "SETTLE_INDEX_MIN_FILES", 1)
    monkeypatch.setattr(ops.os, "supports_fd", set())
    path = tmp_path / "fresh"
    assert git_service.add_worktree(str(repo), str(path), "fix/fresh", new_branch=True)[0]
    commands = []

    def run(cwd, args, **kwargs):
        commands.append(args)
        return git_service._run_git(cwd, args, **kwargs)

    index = ops.FreshIndex(run, str(path))
    assert ["update-index", "-q", "--refresh"] in commands
    assert index.fd is None and index.settle() is False


def _finish_background_work():
    for thread in threading.enumerate():
        if thread.name == "checkout-after":
            thread.join(30)
            assert not thread.is_alive()


@posix_only
def test_every_new_branch_checkout_is_settled(project, base_checkout, workspace_root, monkeypatch):
    monkeypatch.setattr(ops, "SETTLE_INDEX_MIN_FILES", 1)
    path = checkout_manager.ensure_checkout(
        project, branch="feat/settled", runner_id=RUNNER, create_new_branch=True)
    _finish_background_work()
    assert _racy_entries(type(base_checkout)(path)) == 0


@pytest.mark.parametrize("hook, statuses", [(None, 0), ("echo changed >> README.md", 1)])
def test_op_records_a_checkout_it_created_without_a_status(
    project, base_checkout, workspace_root, monkeypatch, hook, statuses,
):
    from app.core import git_ops_runner
    from app.db import checkouts as checkouts_db, git_ops as git_ops_db

    if hook:
        script = base_checkout / ".git" / "hooks" / "post-checkout"
        script.write_text(f"#!/bin/sh\n{hook}\n")
        script.chmod(0o755)
    monkeypatch.setattr(type(checkout_manager.settings), "effective_instance_id", property(lambda _: RUNNER))
    op = git_ops_db.insert_op(RUNNER, "ensure_worktree", project_v2_id=project["id"], params={
        "branch": "feat/recorded", "create_new_branch": True, "session_id": "s1"})
    commands, run = [], git_service._run_git
    monkeypatch.setattr(git_service, "_run_git",
                        lambda cwd, args, **kw: commands.append(args) or run(cwd, args, **kw))

    result = git_ops_runner.execute_ensure_worktree(git_ops_db.claim_op(op["id"], RUNNER))

    assert sum(args[0] == "status" for args in commands) == statuses
    row = checkouts_db.get_checkout(project["id"], RUNNER, branch="feat/recorded")
    assert row["head_sha"] == _git(result["path"], "rev-parse", "HEAD").strip()
    assert row["dirty"] is bool(hook)

    # Resolved again, it is an ordinary checkout that may hold work.
    (type(base_checkout)(result["path"]) / "README.md").write_text("edited\n")
    git_ops_runner.execute_ensure_worktree(op | {"params": op["params"] | {"create_new_branch": False}})
    assert checkouts_db.get_checkout(project["id"], RUNNER, branch="feat/recorded")["dirty"] is True


def test_checkout_does_not_wait_for_the_svelte_sync(project, base_checkout, workspace_root, monkeypatch):
    package = base_checkout / "web"
    (package / "node_modules" / "vite").mkdir(parents=True)
    (package / "package.json").write_text("{}")
    (package / "svelte.config.js").write_text("export default {};")
    (base_checkout / ".gitignore").write_text("node_modules\n")
    _git(base_checkout, "add", ".")
    _git(base_checkout, "commit", "-qm", "web app")
    release, synced = threading.Event(), []

    def slow_sync(package_dir):
        assert release.wait(30)
        synced.append(str(package_dir))
        return True

    monkeypatch.setattr(checkout_manager, "_run_svelte_kit_sync", slow_sync)
    path = checkout_manager.ensure_checkout(
        project, branch="feat/svelte", runner_id=RUNNER, create_new_branch=True)
    assert synced == []  # Back already, linked, while the sync still runs.
    assert os.path.isdir(os.path.join(path, "web", "node_modules", "vite"))
    release.set()
    _finish_background_work()
    assert synced == [os.path.join(path, "web")]
