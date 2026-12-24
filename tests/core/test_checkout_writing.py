"""New checkouts are written side by side, outside the repository lock."""
import asyncio
import contextvars
import os
import signal
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app.core import checkout_manager, git_worktree_ops as ops, worktree_reclaim
from app.core.git_service import git_service
from app.db import async_database, checkouts as checkouts_db
from tests.core.test_checkout_materialization import (
    RUNNER,
    base_checkout as base_checkout,
    project as project,
    workspace_root as workspace_root,
)
from tests.shared_fixtures import foreign_keys_off as foreign_keys_off


def _git(cwd, *args, check=True):
    return subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True).stdout.strip()


def _create(project, branch):
    return checkout_manager.ensure_checkout(
        project, branch=branch, runner_id=RUNNER, create_new_branch=True, provision_runtime=False)


def _branches(repo):
    return set(_git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").split())


@pytest.fixture
def writing(monkeypatch):
    """Hold every writer just before its files; ``entered`` counts them."""
    entered, release = threading.Semaphore(0), threading.Event()
    real = ops.CheckoutWriter.write

    def held(self):
        entered.release()
        assert release.wait(20)
        return real(self)

    monkeypatch.setattr(ops.CheckoutWriter, "write", held)
    yield entered, release
    release.set()


def test_two_new_checkouts_are_written_at_the_same_time(project, base_checkout, writing):
    entered, release = writing
    with ThreadPoolExecutor(2) as pool:
        jobs = [pool.submit(_create, project, f"fix/side-{n}") for n in range(2)]
        # Both hold their files at once: neither waits for the other's.
        assert entered.acquire(timeout=20) and entered.acquire(timeout=20)
        assert ops.repo_worktree_lock(str(base_checkout)).acquire(blocking=False)
        ops.repo_worktree_lock(str(base_checkout)).release()
        release.set()
        paths = [job.result(30) for job in jobs]
    for number, path in enumerate(paths):
        assert _git(path, "branch", "--show-current") == f"fix/side-{number}"
        assert _git(path, "status", "--porcelain") == ""
        assert not ops.checkout_being_written(path)
        assert not list((base_checkout / ".git").rglob(ops.CHECKOUT_WRITING_SIDECAR))


def test_a_second_asker_waits_for_the_first_creation(project, base_checkout, writing):
    entered, release = writing
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(_create, project, "fix/shared")
        assert entered.acquire(timeout=20)
        second = pool.submit(checkout_manager.ensure_checkout, project, branch="fix/shared", runner_id=RUNNER)
        with pytest.raises(TimeoutError):
            second.result(.5)
        assert checkouts_db.get_checkout(project["id"], RUNNER, branch="fix/shared") is None
        release.set()
        assert first.result(30) == second.result(30)
    assert not entered.acquire(blocking=False)  # Written once.


def test_nobody_removes_or_adopts_a_checkout_being_written(project, base_checkout, writing):
    entered, release = writing
    path = checkout_manager._branch_checkout_path(str(base_checkout), "fix/busy")
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(_create, project, "fix/busy")
        assert entered.acquire(timeout=20)
        assert ops.checkout_being_written(str(path))
        assert not git_service.remove_worktree(str(base_checkout), str(path), force=True)
        checkout_manager.register_unregistered_worktrees(project["id"], RUNNER, str(base_checkout))
        assert checkouts_db.get_checkout(project["id"], RUNNER, branch="fix/busy") is None
        with ops.repo_worktree_lock(str(base_checkout)):
            with pytest.raises(ops.CheckoutBeingWrittenError):
                git_service.require_complete_worktree(str(path))
        release.set()
        assert job.result(30) == str(path)
    git_service.require_complete_worktree(str(path), force=True)


def test_reclaim_sweep_keeps_a_checkout_being_written(project, base_checkout, writing):
    entered, release = writing
    path = checkout_manager._branch_checkout_path(str(base_checkout), "fix/swept")
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(_create, project, "fix/swept")
        assert entered.acquire(timeout=20)
        os.utime(path, (1, 1))  # Old enough for the sweep's freshness guard.
        assert worktree_reclaim._checkout_grace_reason(path, {}) == "checkout is still being created"
        release.set()
        job.result(30)
    os.utime(path, (1, 1))
    assert worktree_reclaim._checkout_grace_reason(path, {}) is None


def test_cancel_before_the_files_are_written_leaves_nothing(project, base_checkout, monkeypatch):
    """Every writing slot is taken, and the asker gives up."""
    monkeypatch.setattr(ops, "_write_slots", threading.BoundedSemaphore(1))
    ops._write_slots.acquire()
    path = checkout_manager._branch_checkout_path(str(base_checkout), "fix/cancelled")
    stop, context = threading.Event(), contextvars.copy_context()
    context.run(async_database._sync_stops.set, (stop,))
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(context.run, _create, project, "fix/cancelled")
        while not path.exists() or not ops.checkout_being_written(str(path)):
            assert not job.done()
        stop.set()
        with pytest.raises(asyncio.CancelledError):
            job.result(30)
    assert not path.exists()
    assert "fix/cancelled" not in _branches(base_checkout)
    assert str(path) not in _git(base_checkout, "worktree", "list")
    ops._write_slots.release()
    # The same request works afterwards: the branch name is free again.
    assert _create(project, "fix/cancelled") == str(path)


def test_failed_write_is_retried_in_one_step(project, base_checkout, monkeypatch):
    real, failed = git_service._run_git, []

    def run(cwd, args, *rest, **kwargs):
        if args[:2] == ["reset", "--hard"] and not failed:
            failed.append(cwd)
            Path(cwd, "half-written.txt").write_text("partial")
            return subprocess.CompletedProcess(args, 128, "", "fatal: unable to write file")
        return real(cwd, args, *rest, **kwargs)

    monkeypatch.setattr(git_service, "_run_git", run)
    path = _create(project, "fix/retried")
    assert failed == [path]
    assert _git(path, "status", "--porcelain") == ""


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="needs SIGKILL")
def test_a_killed_writer_is_neither_waited_for_nor_trusted(project, base_checkout):
    """A crash between registering the worktree and writing its files."""
    path = checkout_manager._branch_checkout_path(str(base_checkout), "fix/killed")
    script = (
        "import os, signal, sys\n"
        "from app.core.git_service import git_service\n"
        "ok, error, writer = git_service.begin_worktree(sys.argv[1], sys.argv[2], 'fix/killed', new_branch=True)\n"
        "assert writer, error\n"
        "print('writing', flush=True)\n"
        "sys.stdin.read()\n"
    )
    child = subprocess.Popen([sys.executable, "-c", script, str(base_checkout), str(path)],
                             cwd=Path(__file__).parents[2], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "writing"
        assert ops.checkout_being_written(str(path))  # Seen from another process.
    finally:
        child.send_signal(signal.SIGKILL)
        child.wait()
        child.stdin.close()
        child.stdout.close()
    assert not ops.checkout_being_written(str(path))
    with pytest.raises(ops.WorktreeAddError):
        git_service.require_complete_worktree(str(path))
    assert checkout_manager.ensure_checkout(project, branch="fix/killed", runner_id=RUNNER) is None
    row = checkouts_db.get_checkout(project["id"], RUNNER, branch="fix/killed")
    assert row is None or row["status"] != "active"


def test_checkout_hook_runs_once_and_submodules_stay_as_git_leaves_them(project, base_checkout, tmp_path):
    library = tmp_path / "library"
    library.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "T"],
                 ["commit", "-q", "--allow-empty", "-m", "one"]):
        _git(library, *args)
    _git(base_checkout, "-c", "protocol.file.allow=always", "submodule", "--quiet", "add", str(library), "library")
    _git(base_checkout, "commit", "-qm", "Add library")
    _git(base_checkout, "config", "submodule.recurse", "true")
    hook = base_checkout / ".git" / "hooks" / "post-checkout"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text('#!/bin/sh\necho "$PWD $1 $2 $3" >> "$(git rev-parse --git-common-dir)/hook.log"\n')
    hook.chmod(0o755)
    path = _create(project, "fix/with-library")
    head = _git(path, "rev-parse", "HEAD")
    assert (base_checkout / ".git" / "hook.log").read_text().splitlines() == [
        f"{os.path.realpath(path)} {'0' * len(head)} {head} 1"]
    assert _git(path, "status", "--porcelain") == ""
    assert os.listdir(Path(path) / "library") == []  # As plain `git worktree add` leaves it.


async def test_run_on_uses_the_given_pool_and_passes_on_a_cancel():
    started, seen = threading.Event(), []

    def work():
        started.set()
        while not async_database.sync_cancelled():
            pass
        seen.append((threading.current_thread().name, async_database.finish_despite_cancel(
            async_database.sync_cancelled)))

    with ThreadPoolExecutor(1, thread_name_prefix="own-pool") as pool:
        task = asyncio.create_task(async_database.run_on(pool, work))
        await asyncio.to_thread(started.wait, 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert seen == [("own-pool_0", False)]


def test_using_an_existing_checkout_takes_few_git_calls(project, base_checkout, monkeypatch):
    """Each one costs about 25 ms on Windows, on every turn start."""
    path = _create(project, "fix/reused")
    real, calls = git_service._run_git, []

    def run(cwd, args, *rest, **kwargs):
        calls.append(args)
        return real(cwd, args, *rest, **kwargs)

    monkeypatch.setattr(git_service, "_run_git", run)
    assert checkout_manager.ensure_checkout(project, branch="fix/reused", runner_id=RUNNER) == path
    assert len(calls) <= 4, calls
