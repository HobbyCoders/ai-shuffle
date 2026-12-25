"""New checkouts are written side by side, outside the repository lock.

The folder can be used by anyone from the moment Git registers it. Whatever
goes wrong after that, no file or commit put there may be lost, and nobody may
be handed a checkout that is incomplete or belongs to someone else.
"""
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

from app.core import checkout_manager, git_ops_runner, git_worktree_ops as ops, worker_checkout, worktree_reclaim
from app.core.config import settings
from app.core.git_service import git_service
from app.db import async_database, checkouts as checkouts_db, git_ops as git_ops_db
from tests.core.test_checkout_materialization import (
    RUNNER,
    base_checkout as base_checkout,
    project as project,
    workspace_root as workspace_root,
)
from tests.shared_fixtures import foreign_keys_off as foreign_keys_off, wait_for_checkout_state

ADDITIONS = ["nothing", "untracked", "tracked", "commit"]


def _git(cwd, *args, check=True):
    return subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True).stdout.strip()


def _create(project, branch, **kwargs):
    kwargs = {"create_new_branch": True, "provision_runtime": False, "raise_add_errors": True, **kwargs}
    return checkout_manager.ensure_checkout(project, branch=branch, runner_id=RUNNER, **kwargs)


def _path(base_checkout, branch):
    return checkout_manager._branch_checkout_path(str(base_checkout), branch)


def _branches(repo):
    return set(_git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").split())


def _add(path, addition):
    """What a person or another tool may do in the folder at any time."""
    if addition == "untracked":
        Path(path, "notes.txt").write_text("mine")
    elif addition == "tracked":
        Path(path, "README.md").write_text("mine")
    elif addition == "commit":
        _git(path, "commit", "-q", "--allow-empty", "-m", "mine")


def _assert_kept(repo, path, branch, addition):
    assert Path(path, ".git").is_file()
    if addition == "commit":
        assert _git(repo, "log", "-1", "--format=%s", branch) == "mine"
    else:
        assert Path(path, "notes.txt" if addition == "untracked" else "README.md").read_text() == "mine"


def _assert_not_handed_out(project, branch):
    assert checkout_manager.ensure_checkout(project, branch=branch, runner_id=RUNNER) is None
    row = checkouts_db.get_checkout(project["id"], RUNNER, branch=branch)
    assert row is None or row["status"] != "active"


def _fail_read_tree(monkeypatch, only=None, before=lambda path: None):
    real = git_service._run_git

    def run(cwd, args, *rest, **kwargs):
        if args[0] == "read-tree" and (only is None or str(cwd).endswith(only)):
            before(cwd)
            return subprocess.CompletedProcess(args, 128, "", "fatal: unable to write file")
        return real(cwd, args, *rest, **kwargs)

    monkeypatch.setattr(git_service, "_run_git", run)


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


# --- Side by side ----------------------------------------------------------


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


def test_a_checkout_waiting_for_a_slot_is_not_registered_yet(project, base_checkout, monkeypatch):
    """Nobody may find an empty folder that is still queued (and a cancel there has nothing to undo)."""
    monkeypatch.setattr(ops, "_write_slots", threading.BoundedSemaphore(1))
    stop, context = threading.Event(), contextvars.copy_context()
    context.run(async_database._sync_stops.set, (stop,))
    planned = threading.Event()
    real = checkout_manager._branch_plan
    monkeypatch.setattr(checkout_manager, "_branch_plan", lambda *a, **k: (real(*a, **k), planned.set())[0])
    with ops.checkout_write_slot(), ThreadPoolExecutor(1) as pool:
        job = pool.submit(context.run, _create, project, "fix/queued")
        assert planned.wait(20)
        with pytest.raises(TimeoutError):
            job.result(.5)
        assert not _path(base_checkout, "fix/queued").exists()
        assert "fix/queued" not in _branches(base_checkout)
        stop.set()
        with pytest.raises(asyncio.CancelledError):
            job.result(20)
    assert _create(project, "fix/queued") == str(_path(base_checkout, "fix/queued"))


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


def test_nobody_removes_adopts_or_sweeps_a_checkout_being_written(project, base_checkout, writing):
    entered, release = writing
    path = _path(base_checkout, "fix/busy")
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(_create, project, "fix/busy")
        assert entered.acquire(timeout=20)
        assert not git_service.remove_worktree(str(base_checkout), str(path), force=True)
        checkout_manager.register_unregistered_worktrees(project["id"], RUNNER, str(base_checkout))
        assert checkouts_db.get_checkout(project["id"], RUNNER, branch="fix/busy") is None
        with ops.repo_worktree_lock(str(base_checkout)), pytest.raises(ops.CheckoutBeingWrittenError):
            git_service.require_complete_worktree(str(path))
        os.utime(path, (1, 1))  # Old enough for the sweep's freshness guard.
        assert worktree_reclaim._checkout_grace_reason(path, {}) == "checkout is still being created"
        release.set()
        assert job.result(30) == str(path)
    os.utime(path, (1, 1))
    assert worktree_reclaim._checkout_grace_reason(path, {}) is None


@pytest.mark.parametrize("special", ["plain", "submodule", "hook", "filter"])
def test_result_matches_git_worktree_add(project, base_checkout, tmp_path, monkeypatch, special):
    """Hooks and filters stay with Git's own one-step add."""
    hook_log = base_checkout / ".git" / "hook.log"
    if special == "submodule":
        library = tmp_path / "library"
        library.mkdir()
        for args in (["init", "-q"], ["-c", "user.email=t@example.com", "-c", "user.name=T",
                                      "commit", "-q", "--allow-empty", "-m", "one"]):
            _git(library, *args)
        _git(base_checkout, "-c", "protocol.file.allow=always", "submodule", "--quiet", "add", str(library), "library")
        _git(base_checkout, "config", "submodule.recurse", "true")
    elif special == "hook":
        hook = base_checkout / ".git" / "hooks" / "post-checkout"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text('#!/bin/sh\necho "$1 $3" >> "$(git rev-parse --git-common-dir)/hook.log"\n')
        hook.chmod(0o755)
    elif special == "filter":
        _git(base_checkout, "config", "filter.shout.smudge", "tr a-z A-Z")
        _git(base_checkout, "config", "filter.shout.clean", "tr A-Z a-z")
        (base_checkout / "sub").mkdir()
        (base_checkout / "sub" / ".gitattributes").write_text("*.txt filter=shout\n")
        (base_checkout / "sub" / "a.txt").write_text("word\n")
    _git(base_checkout, "add", "-A")
    _git(base_checkout, "commit", "-q", "--allow-empty", "-m", special)
    writers = []
    real = ops.CheckoutWriter.write
    monkeypatch.setattr(ops.CheckoutWriter, "write", lambda self: (writers.append(self), real(self))[1])

    path = Path(_create(project, "fix/special"))

    assert len(writers) == (special in ("plain", "submodule"))
    assert _git(path, "status", "--porcelain") == ""
    plain = tmp_path / "by-git"
    hook_runs = hook_log.read_text().splitlines() if hook_log.exists() else []
    _git(base_checkout, "worktree", "add", "-q", "--detach", str(plain))
    assert _git(path, "ls-files", "-s") == _git(plain, "ls-files", "-s")
    files = {p.relative_to(plain): p.read_bytes() for p in plain.rglob("*") if p.is_file() and p.name != ".git"}
    assert files == {p.relative_to(path): p.read_bytes() for p in path.rglob("*") if p.is_file() and p.name != ".git"}
    if special == "hook":
        assert hook_runs == ["0" * 40 + " 1"]
    if special == "submodule":
        assert os.listdir(path / "library") == []


# --- Cancel, failure and crash, with somebody's work in the folder -----------


@pytest.mark.parametrize("addition", ADDITIONS)
def test_cancel_before_the_files_are_written(project, base_checkout, monkeypatch, addition):
    path, stop = _path(base_checkout, "fix/cancelled"), threading.Event()
    real = ops.CheckoutWriter.write

    def cancelled(self):
        _add(path, addition)
        stop.set()
        return real(self)

    monkeypatch.setattr(ops.CheckoutWriter, "write", cancelled)
    context = contextvars.copy_context()
    context.run(async_database._sync_stops.set, (stop,))
    with pytest.raises(asyncio.CancelledError):
        context.run(_create, project, "fix/cancelled")
    monkeypatch.setattr(ops.CheckoutWriter, "write", real)

    if addition == "nothing":
        assert not path.exists()
        assert "fix/cancelled" not in _branches(base_checkout)
        assert str(path) not in _git(base_checkout, "worktree", "list")
        # The same request works afterwards: the name is free again.
        assert _create(project, "fix/cancelled") == str(path)
    else:
        _assert_kept(base_checkout, path, "fix/cancelled", addition)
        _assert_not_handed_out(project, "fix/cancelled")
        _assert_kept(base_checkout, path, "fix/cancelled", addition)


def test_a_file_that_appears_during_the_cleanup_keeps_the_folder(project, base_checkout, monkeypatch):
    path = _path(base_checkout, "fix/late")
    ok, error, writer = git_service.begin_worktree(str(base_checkout), str(path), "fix/late", new_branch=True)
    assert ok and writer, error
    real = ops.CheckoutWriter._untouched
    monkeypatch.setattr(ops.CheckoutWriter, "_untouched", lambda self: (real(self), _add(path, "untracked"))[0])
    assert writer.discard("no longer wanted") is False
    _assert_kept(base_checkout, path, "fix/late", "untracked")
    assert "fix/late" in _branches(base_checkout)
    assert _git(path, "branch", "--show-current") == "fix/late"


@pytest.mark.parametrize("step", ["write", "timeout", "validate"])
@pytest.mark.parametrize("addition", ADDITIONS)
def test_failure_while_writing_keeps_everything(project, base_checkout, monkeypatch, step, addition):
    path = _path(base_checkout, "fix/failed")
    real = git_service._run_git

    def run(cwd, args, *rest, **kwargs):
        if args[0] != "read-tree":
            return real(cwd, args, *rest, **kwargs)
        if step == "validate":
            result = real(cwd, args, *rest, **kwargs)
            _add(path, addition)
            Path(path, "README.md" if addition != "tracked" else "gone.txt").unlink()
            return result
        _add(path, addition)
        if step == "timeout":
            raise subprocess.TimeoutExpired(args, 30)
        return subprocess.CompletedProcess(args, 128, "", "fatal: unable to write file")

    if step == "validate":
        Path(base_checkout, "gone.txt").write_text("x")
        _git(base_checkout, "add", "-A")
        _git(base_checkout, "commit", "-qm", "two files")
    monkeypatch.setattr(git_service, "_run_git", run)
    with pytest.raises(ops.WorktreeAddError):
        _create(project, "fix/failed")
    monkeypatch.setattr(git_service, "_run_git", real)
    if addition == "nothing" and step != "validate":
        # Nothing was written: the name is free again, and a retry works.
        assert not path.exists() and "fix/failed" not in _branches(base_checkout)
        assert _create(project, "fix/failed") == str(path)
        return
    assert "fix/failed" in _branches(base_checkout)
    if addition != "nothing":
        _assert_kept(base_checkout, path, "fix/failed", addition)
    _assert_not_handed_out(project, "fix/failed")
    if addition != "nothing":
        _assert_kept(base_checkout, path, "fix/failed", addition)


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_branch_another_git_process_is_moving_is_refused(project, base_checkout, monkeypatch, when):
    """As plain ``git worktree add`` refuses it: the files would be from the wrong commit."""
    path, real = _path(base_checkout, "fix/moving"), git_service._run_git
    ref_lock = base_checkout / ".git" / "refs" / "heads" / "fix" / "moving.lock"

    def run(cwd, args, *rest, **kwargs):
        if args[0] == ("update-ref" if when == "before" else "read-tree"):
            ref_lock.write_text("")
        return real(cwd, args, *rest, **kwargs)

    monkeypatch.setattr(git_service, "_run_git", run)
    with pytest.raises(ops.WorktreeAddError, match="lock"):
        _create(project, "fix/moving")
    monkeypatch.setattr(git_service, "_run_git", real)
    ref_lock.unlink()
    assert path.exists() == (when == "after")


def test_a_file_already_at_a_tracked_path_is_never_replaced(project, base_checkout, monkeypatch):
    real = ops.CheckoutWriter.write
    monkeypatch.setattr(ops.CheckoutWriter, "write", lambda self: (_add(self.path, "tracked"), real(self))[1])
    with pytest.raises(ops.WorktreeAddError, match="would be overwritten"):
        _create(project, "fix/occupied")
    assert (_path(base_checkout, "fix/occupied") / "README.md").read_text() == "mine"
    _assert_not_handed_out(project, "fix/occupied")


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="needs SIGKILL")
@pytest.mark.parametrize("addition", ADDITIONS)
def test_a_killed_writer_is_neither_waited_for_nor_trusted(project, base_checkout, addition):
    """A crash between registering the worktree and writing its files."""
    path = _path(base_checkout, "fix/killed")
    script = (
        "import sys\n"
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
    _add(path, addition)
    _assert_not_handed_out(project, "fix/killed")
    if addition != "nothing":
        _assert_kept(base_checkout, path, "fix/killed", addition)


# --- Subagents -------------------------------------------------------------


@pytest.fixture
def launch(project, base_checkout, monkeypatch):
    monkeypatch.setattr(type(settings), "effective_instance_id", property(lambda self: RUNNER))
    monkeypatch.setattr(worker_checkout, "_caller_checkout", lambda row, expected: str(base_checkout))
    monkeypatch.setattr("app.core.project_resolver.resolve_project_v2", lambda row: project)
    monkeypatch.setattr("app.core.project_resolver.follow_own_branch_switch", lambda row: None)
    parent = {"id": "parent", "project_v2_id": project["id"]}
    return lambda name: worker_checkout.prepare_worker_checkout(parent, name, None, ["Write"])


def test_ten_workers_at_once_with_one_failing(project, base_checkout, launch, monkeypatch):
    sha = _git(base_checkout, "rev-parse", "HEAD")
    _fail_read_tree(monkeypatch, only="broken", before=lambda path: _add(path, "untracked"))
    names = [f"worker-{n}" for n in range(9)] + ["broken"]
    with ThreadPoolExecutor(10) as pool:
        jobs = {name: pool.submit(launch, name) for name in names}
    with pytest.raises(worker_checkout.WorkerCheckoutError):
        jobs.pop("broken").result()
    made = [job.result() for job in jobs.values()]
    assert len({checkout.path for checkout in made}) == 9
    for name, checkout in zip(jobs, made):
        assert checkout.branch == worker_checkout.worker_branch(name)
        assert _git(checkout.path, "branch", "--show-current") == checkout.branch
        assert _git(checkout.path, "rev-parse", "HEAD") == sha == checkout.base_commit
        assert _git(checkout.path, "status", "--porcelain") == ""
    broken = worker_checkout.worker_branch("broken")
    _assert_kept(base_checkout, _path(base_checkout, broken), broken, "untracked")
    _assert_not_handed_out(project, broken)


@pytest.mark.parametrize("addition", [*ADDITIONS, "ignored"])
@pytest.mark.parametrize("cancelled", [False, True])
def test_undoing_a_failed_launch_keeps_whatever_was_added(
    project, base_checkout, launch, monkeypatch, addition, cancelled,
):
    (base_checkout / ".gitignore").write_text(".env\n")
    _git(base_checkout, "add", "-A")
    _git(base_checkout, "commit", "-qm", "ignore")
    branch = worker_checkout.worker_branch("late")
    path, stop = _path(base_checkout, branch), threading.Event()

    def refuse(where, expected):
        assert Path(where) == path
        _add(path, addition)
        if addition == "ignored":
            (path / ".env").write_text("mine")
        if cancelled:
            stop.set()
            raise asyncio.CancelledError
        raise checkout_manager.WorktreeError("late refusal")

    real = checkout_manager._require_branch_binding
    calls = []

    def binding(where, expected):
        calls.append(where)
        # First by ensure_checkout itself, then by the launch.
        return refuse(where, expected) if len(calls) == 2 else real(where, expected)

    monkeypatch.setattr(checkout_manager, "_require_branch_binding", binding)
    context = contextvars.copy_context()
    context.run(async_database._sync_stops.set, (stop,))
    with pytest.raises(asyncio.CancelledError if cancelled else checkout_manager.WorktreeError):
        context.run(launch, "late")
    if addition == "nothing":
        assert not path.exists() and branch not in _branches(base_checkout)
    elif addition == "ignored":
        assert (path / ".env").read_text() == "mine" and branch in _branches(base_checkout)
    else:
        _assert_kept(base_checkout, path, branch, addition)


def test_undoing_a_failed_launch_never_removes_somebody_elses_folder(project, base_checkout, launch, tmp_path):
    branch = worker_checkout.worker_branch("elsewhere")
    sha = _git(base_checkout, "rev-parse", "HEAD")
    own = tmp_path / "own"
    _git(base_checkout, "worktree", "add", "-q", "-b", branch, str(own), sha)
    worker_checkout._undo_failed_launch(str(base_checkout), project["id"], branch, sha)
    assert (own / "README.md").exists() and branch in _branches(base_checkout)


# --- One owner for a new name ------------------------------------------------


def _op(project, branch, session_id):
    op = git_ops_db.insert_op(RUNNER, "ensure_worktree", project_v2_id=project["id"], params={
        "branch": branch, "base_branch": None, "create_new_branch": True, "session_id": session_id})
    return git_ops_db.claim_op(op["id"], RUNNER)


@pytest.mark.parametrize("first", ["local", "remote"])
def test_a_local_and_a_remote_request_for_one_new_name_get_one_owner(
    project, base_checkout, monkeypatch, first,
):
    """#1528: both find the name free, and then one of them creates it."""
    monkeypatch.setattr(type(settings), "effective_instance_id", property(lambda self: RUNNER))
    asked = {
        "local": lambda: _create(project, "feat/same", new_branch_owner="chat-local"),
        "remote": lambda: git_ops_runner.execute_ensure_worktree(_op(project, "feat/same", "chat-remote"))["path"],
    }
    second = "remote" if first == "local" else "local"
    both, created = threading.Barrier(2), threading.Event()
    who = threading.local()
    real_slot = checkout_manager.checkout_write_slot

    def slot():
        # Past the first look at the name, before the decision that counts.
        both.wait(20)
        if who.name == second:
            assert created.wait(20)
        return real_slot()

    monkeypatch.setattr(checkout_manager, "checkout_write_slot", slot)

    def ask(name):
        who.name = name
        try:
            return asked[name]()
        finally:
            if name == first:
                created.set()

    with ThreadPoolExecutor(2) as pool:
        winner, loser = pool.submit(ask, first), pool.submit(ask, second)
        path = winner.result(30)
        with pytest.raises(checkout_manager.NewBranchExistsError, match="^Branch 'feat/same' already exists"):
            loser.result(30)
    wait_for_checkout_state()
    assert checkout_manager._new_branch_owner(str(base_checkout), "feat/same") == f"chat-{first}"
    assert path == str(_path(base_checkout, "feat/same"))
    # The owner's own retry still gets it, and nobody else does.
    assert _create(project, "feat/same", new_branch_owner=f"chat-{first}") == path
    with pytest.raises(checkout_manager.NewBranchExistsError):
        _create(project, "feat/same", new_branch_owner=f"chat-{second}")


# --- Git state and Git calls -------------------------------------------------


def test_a_dependency_link_git_does_not_ignore_is_reported_as_a_change(project, base_checkout, monkeypatch):
    """``node_modules/`` ignores a folder, not the link a new checkout gets."""
    monkeypatch.setattr(type(settings), "effective_instance_id", property(lambda self: RUNNER))
    (base_checkout / ".gitignore").write_text("node_modules/\n")
    (base_checkout / "package.json").write_text("{}")
    _git(base_checkout, "add", "-A")
    _git(base_checkout, "commit", "-qm", "package")
    (base_checkout / "node_modules" / "left-pad").mkdir(parents=True)
    path = git_ops_runner.execute_ensure_worktree(_op(project, "feat/linked", "chat"))["path"]
    wait_for_checkout_state()
    assert (Path(path) / "node_modules").exists()
    row = checkouts_db.get_checkout(project["id"], RUNNER, branch="feat/linked")
    assert row["dirty"] is bool(_git(path, "status", "--porcelain"))
    if os.name != "nt":
        assert row["dirty"] is True
    assert row["head_sha"] == _git(path, "rev-parse", "HEAD")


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
