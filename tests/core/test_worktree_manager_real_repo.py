"""WorktreeManager lifecycle on real repositories and the test database.

Covers path placement and confinement (``.fluid/worktrees/<sanitized>`` inside
the project checkout, never followed out through a symlink), the
``.git/info/exclude`` entry, recreate/adopt, cleanup with and without the
branch, disk/DB sync (stale rows, external and detached worktrees) and
repository-record discovery — all with the real git CLI in ``tmp_path``.
"""

import os
import shutil
from pathlib import Path

import pytest

from app.core import checkout_manager, config
from app.core.checkout_manager import _link_directory
from app.core.worktree_manager import WorktreeError, WorktreeManager, worktree_manager
from app.db import database
from app.db.base import WorktreeStatus
from tests.git_repo_helpers import (
    commit_file,
    git,
    hermetic_git_env,
    init_repo,
    write,
)


@pytest.fixture
def project(mock_db, tmp_path, monkeypatch):
    hermetic_git_env(monkeypatch, tmp_path)
    monkeypatch.setitem(config._runtime_overrides, "workspace_dir", tmp_path / "workspace")
    repo = init_repo(tmp_path / "proj", {"a.txt": "a\n"})
    database.create_project("p1", "Proj", None, str(repo))
    record = worktree_manager._ensure_repository_record("p1", str(repo))
    assert record is not None
    return repo, record


def _worktree_row(record, branch, path, status=WorktreeStatus.COMPLETED, wt_id="wt-1"):
    return database.create_worktree(
        worktree_id=wt_id, repository_id=record["id"], branch_name=branch,
        worktree_path=str(path), status=status,
    )


def _branch_of(path):
    return git(path, "rev-parse", "--abbrev-ref", "HEAD")


# =============================================================================
# Placement, sanitizing and confinement
# =============================================================================


def test_worktrees_dir_is_git_ignored_once(project):
    repo, _ = project
    worktree_manager._get_worktree_path(str(repo), "one")
    worktree_manager._get_worktree_path(str(repo), "two")
    git(repo, "worktree", "add", "-q", "-b", "one", str(repo / ".fluid/worktrees/one"))

    exclude = (repo / ".git" / "info" / "exclude").read_text().splitlines()
    assert exclude.count(".fluid/worktrees/") == 1
    assert git(repo, "status", "--porcelain") == ""


def _assert_path_confined(repo, outside, link_at):
    """A symlinked ``.fluid`` (or ``.fluid/worktrees``) cannot move worktrees out."""
    link_at.parent.mkdir(parents=True, exist_ok=True)
    _link_directory(outside, link_at)
    with pytest.raises(WorktreeError, match="outside the project checkout"):
        worktree_manager._get_worktree_path(str(repo), "feature")
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("link", [".fluid", ".fluid/worktrees"])
def test_symlinked_fluid_dir_outside_checkout_is_refused(project, tmp_path, link):
    repo, _ = project
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    _assert_path_confined(repo, outside, repo / link)


@pytest.mark.parametrize("branch", ["", ".", ".."])
def test_branch_names_that_resolve_to_the_worktrees_dir_are_refused(project, branch):
    repo, _ = project
    with pytest.raises(WorktreeError, match="Invalid branch name"):
        worktree_manager._get_worktree_path(str(repo), branch)


def test_symlinked_worktree_leaf_outside_checkout_is_refused(project, tmp_path):
    repo, _ = project
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    worktrees = repo / ".fluid" / "worktrees"
    worktrees.mkdir(parents=True)
    _link_directory(outside, worktrees / "feature")
    with pytest.raises(WorktreeError):
        worktree_manager._get_worktree_path(str(repo), "feature")


# =============================================================================
# Recreate / adopt
# =============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [True, False])
async def test_keep_without_retarget_reopens_an_advanced_branch(project, explicit):
    from app.core import project_resolver
    from app.db import projects_v2

    repo, record = project
    branch = "kept-topic"
    row = _worktree_row(record, branch, repo / ".fluid" / "worktrees" / branch)
    worktree_manager.recreate_worktree(row["id"])
    identity = projects_v2.get_project_v2_by_origin("local:p1")["id"]
    database.create_session("kept-session", "default", project_id="p1", project_v2_id=identity,
                            worktree_id=row["id"], worktree_branch=branch)
    assert await worktree_manager.cleanup_worktree(row["id"], keep_branch=True)
    commit_file(repo, "a.txt", "advanced\n", "Advance kept branch")
    git(repo, "branch", "-f", branch, "HEAD")
    expected_tip = git(repo, "rev-parse", branch)
    chat = database.get_session("kept-session")
    if explicit:
        updated = worktree_manager.recreate_worktree(row["id"])
        path = updated["worktree_path"]
        assert updated["status"] == WorktreeStatus.ACTIVE
    else:
        path = project_resolver.resolve_cwd(chat, raise_add_errors=True)
    assert path
    assert git(path, "rev-parse", "HEAD") == expected_tip
    assert _branch_of(path) == branch
    assert (Path(path) / "a.txt").read_text() == "advanced\n"
    assert database.get_session("kept-session") == chat


def test_recreate_reuses_existing_branch(project, tmp_path):
    repo, record = project
    git(repo, "branch", "feature/x")
    _worktree_row(record, "feature/x", tmp_path / "gone")

    updated = worktree_manager.recreate_worktree("wt-1")

    expected = repo / ".fluid" / "worktrees" / "feature-x"
    assert updated["status"] == WorktreeStatus.ACTIVE
    assert Path(updated["worktree_path"]) == expected
    assert _branch_of(expected) == "feature/x"
    assert worktree_manager.is_worktree_valid(updated) is True

    details = worktree_manager.get_worktree_details("wt-1")
    assert details["exists"] is True
    assert details["git_status"]["current_branch"] == "feature/x"
    assert details["session_count"] == 0 and details["active_session"] is None

    # ACTIVE and valid on disk: returned untouched, nothing re-added.
    assert worktree_manager.recreate_worktree("wt-1")["worktree_path"] == str(expected)


def test_recreate_creates_missing_branch_from_default(project, tmp_path):
    repo, record = project
    tip = commit_file(repo, "b.txt", "b\n", "main tip")
    _worktree_row(record, "deleted-branch", tmp_path / "gone")

    updated = worktree_manager.recreate_worktree("wt-1")

    path = Path(updated["worktree_path"])
    assert _branch_of(path) == "deleted-branch"
    assert git(path, "rev-parse", "HEAD") == tip


def test_recreate_adopts_branch_already_checked_out(project, tmp_path):
    repo, record = project
    elsewhere = tmp_path / "already"
    git(repo, "worktree", "add", "-q", "-b", "busy", str(elsewhere))
    _worktree_row(record, "busy", tmp_path / "gone", status=WorktreeStatus.ORPHANED)

    updated = worktree_manager.recreate_worktree("wt-1")

    assert updated["status"] == WorktreeStatus.ACTIVE
    assert os.path.realpath(updated["worktree_path"]) == os.path.realpath(elsewhere)
    assert not (repo / ".fluid" / "worktrees" / "busy").exists()


def test_recreate_errors(project, tmp_path):
    repo, record = project
    with pytest.raises(WorktreeError, match="Worktree not found"):
        worktree_manager.recreate_worktree("missing")

    _worktree_row(record, "bad..name", tmp_path / "gone", wt_id="wt-bad")
    with pytest.raises(WorktreeError, match="Git failed to recreate worktree"):
        worktree_manager.recreate_worktree("wt-bad")

    shutil.rmtree(repo / ".fluid")  # left behind by the attempt above
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    _link_directory(outside, repo / ".fluid")
    _worktree_row(record, "escape", tmp_path / "gone-too", wt_id="wt-escape")
    with pytest.raises(WorktreeError, match="outside the project checkout"):
        worktree_manager.recreate_worktree("wt-escape")
    assert list(outside.iterdir()) == []


# =============================================================================
# Cleanup
# =============================================================================


@pytest.fixture
def live_worktree(project):
    repo, record = project
    path = worktree_manager._get_worktree_path(str(repo), "feature/live")
    git(repo, "worktree", "add", "-q", "-b", "feature/live", str(path))
    write(path / "dirty.txt", "uncommitted\n")
    _worktree_row(record, "feature/live", path, status=WorktreeStatus.ACTIVE)
    return repo, path


async def test_cleanup_removes_worktree_and_branch(live_worktree):
    repo, path = live_worktree

    assert await worktree_manager.cleanup_worktree("wt-1", keep_branch=False) is True

    assert not path.exists()
    assert git(repo, "branch", "--list", "feature/live") == ""
    assert database.get_worktree("wt-1")["status"] == WorktreeStatus.COMPLETED
    listed = {os.path.realpath(w["path"]) for w in worktree_manager.git_service.list_worktrees(str(repo))}
    assert listed == {os.path.realpath(repo)}


def _merged_and_legacy(project, tmp_path):
    """A canonical session's checkout A, and a legacy row's checkout B whose
    nested worktree holds an unsaved file."""
    from app.core.config import settings
    from app.db import checkouts, projects_v2

    repo, record = project
    v2 = projects_v2.upsert_project("git:two-checkouts", name="Two")["id"]
    checkouts.upsert_checkout(v2, settings.effective_instance_id, str(repo))
    merged, legacy = tmp_path / "merged", tmp_path / "legacy"
    git(repo, "worktree", "add", "-q", "-b", "feature/a", str(merged))
    git(repo, "worktree", "add", "-q", "-b", "feature/b", str(legacy))
    checkouts.upsert_checkout(v2, settings.effective_instance_id, str(merged), branch="feature/a")
    _worktree_row(record, "feature/b", legacy, status=WorktreeStatus.ACTIVE)
    unsaved = legacy / ".fluid" / "worktrees" / "child" / "unsaved"
    git(legacy, "worktree", "add", "-q", "--detach", str(unsaved.parent))
    unsaved.write_text("work")
    # Adoption kept the legacy ID on a session that now runs in A.
    database.create_session("canonical", "default", project_id="p1", project_v2_id=v2, worktree_id="wt-1")
    database.set_session_branch("canonical", "feature/a", v2)
    return v2, merged, legacy, unsaved


@pytest.fixture
def stopped(monkeypatch):
    """Every bound session is busy; stopping one only records it."""
    import app.api.git_operations as gitops

    stopped = []

    async def stop(sid):
        stopped.append(sid)

    monkeypatch.setattr(gitops, "_session_is_busy", lambda sid: sid not in stopped)
    monkeypatch.setattr(gitops, "_stop_session_for_cleanup", stop)
    return stopped


def _cleanup_op():
    import app.api.git_operations as gitops

    return gitops.Operation(project_id="p1", kind="ship", steps=[gitops._step("cleanup", "Clean up branch")])


async def test_ship_cleanup_never_removes_a_checkout_other_than_the_merged_one(project, tmp_path, stopped):
    import app.api.git_operations as gitops
    from app.api.git_helpers import get_working_dir_async

    _, merged, legacy, unsaved = _merged_and_legacy(project, tmp_path)
    working_dir = await get_working_dir_async("p1", "wt-1", "canonical")
    assert working_dir == str(merged)  # Ship merges A although the request names B's row
    op = _cleanup_op()
    await gitops._do_cleanup(op, working_dir, "wt-1", "feature/a", "main", "canonical")

    assert unsaved.read_text() == "work"
    assert merged.is_dir() and _branch_of(legacy) == "feature/b"
    assert op.steps[0]["status"] == "warning"
    assert op.steps[0]["detail"] == "Skipped: this worktree is not the checkout that was merged"
    assert stopped == []


async def test_ship_cleanup_checks_the_legacy_folder_it_removes(project, tmp_path, stopped):
    """Same folder: its nested checkout keeps it, and its users are found by path."""
    import app.api.git_operations as gitops
    from app.core.config import settings
    from app.db import checkouts

    v2, _, legacy, unsaved = _merged_and_legacy(project, tmp_path)
    op = _cleanup_op()
    await gitops._do_cleanup(op, str(legacy), "wt-1", "feature/b", "main", None)
    assert unsaved.read_text() == "work" and stopped == []
    assert op.steps[0]["detail"] == "Skipped: another checkout is inside this worktree"

    git(legacy, "worktree", "remove", "--force", str(unsaved.parent))
    # A canonical session at the same folder has no legacy ID to be found by.
    checkouts.upsert_checkout(v2, settings.effective_instance_id, str(legacy), branch="feature/b")
    database.create_session("by-path", "default", project_v2_id=v2)
    database.set_session_branch("by-path", "feature/b", v2)
    await gitops._do_cleanup(op, str(legacy), "wt-1", "feature/b", "main", None)
    assert sorted(stopped) == ["by-path", "canonical"]
    assert op.steps[0]["status"] == "done" and not legacy.exists()


async def test_cleanup_refuses_a_row_that_moved_after_it_was_checked(project, tmp_path):
    repo, record = project
    path = tmp_path / "moved"
    git(repo, "worktree", "add", "-q", "-b", "feature/live", str(path))
    _worktree_row(record, "feature/live", path)
    with pytest.raises(WorktreeError, match="no longer points at"):
        await worktree_manager.cleanup_worktree("wt-1", expected_path=str(tmp_path / "checked"))
    assert path.is_dir()


async def test_ship_cleanup_stops_sessions_and_removes_provisioned_worktree(
    project, tmp_path, monkeypatch
):
    """Ship It cleanup, end to end on a real repo: the busy session in the
    worktree is stopped, the folder, branch and git admin entry go, the linked
    node_modules source survives, and the session stays reopenable."""
    from unittest.mock import patch

    import app.api.git_operations as gitops
    from app.api.worktree_session_meta import enrich_session_worktree_meta

    repo, record = project
    write(repo / ".gitignore", "node_modules/\n")
    commit_file(repo, "frontend/package.json", "{}", "frontend")
    write(repo / "frontend" / "node_modules" / "pkg" / "index.js", "hello")
    path = worktree_manager._get_worktree_path(str(repo), "feature/live")
    git(repo, "worktree", "add", "-q", "-b", "feature/live", str(path))
    assert "frontend" in checkout_manager.provision_node_modules(str(repo), str(path))["linked"]
    _worktree_row(record, "feature/live", path, status=WorktreeStatus.ACTIVE)
    database.create_session(
        session_id="sib", profile_id="default", project_id="p1", worktree_id="wt-1",
    )

    busy = {"sib"}

    async def stop(sid):
        busy.discard(sid)

    op = gitops.Operation(
        project_id="p1", kind="ship", steps=[gitops._step("cleanup", "Clean up branch")],
    )
    with patch.object(gitops, "_session_is_busy", side_effect=lambda sid: sid in busy), \
            patch.object(gitops, "_stop_session_for_cleanup", side_effect=stop):
        await gitops._do_cleanup(op, str(path), "wt-1", "feature/live", "main", "me")

    assert op.steps[0]["status"] == "done"
    assert op.steps[0]["detail"] == "Stopped 1 session, removed worktree"
    assert not path.exists()
    assert (repo / "frontend" / "node_modules" / "pkg" / "index.js").read_text() == "hello"
    assert git(repo, "branch", "--list", "feature/live") == ""
    listed = {os.path.realpath(w["path"]) for w in worktree_manager.git_service.list_worktrees(str(repo))}
    assert listed == {os.path.realpath(repo)}
    assert database.get_worktree("wt-1")["status"] == WorktreeStatus.COMPLETED
    session = database.get_session("sib")
    assert session["worktree_id"] == "wt-1"
    meta = enrich_session_worktree_meta(session, database.get_worktree("wt-1"))
    assert meta["worktree_deleted"] is True


async def test_cleanup_keeps_branch_by_default(live_worktree):
    repo, path = live_worktree
    assert await worktree_manager.cleanup_worktree("wt-1") is True
    assert not path.exists()
    assert git(repo, "branch", "--list", "feature/live").strip() == "feature/live"


async def test_cleanup_never_deletes_the_default_branch(project, tmp_path):
    repo, record = project
    _worktree_row(record, "main", tmp_path / "gone", status=WorktreeStatus.ACTIVE)
    assert await worktree_manager.cleanup_worktree("wt-1", keep_branch=False) is True
    assert git(repo, "branch", "--list", "main").strip() == "* main"


# =============================================================================
# Sync DB <-> disk
# =============================================================================


def test_sync_preserves_stale_rows_and_imports_external_worktrees(project, tmp_path):
    repo, record = project
    # Stale: row ACTIVE, directory deleted outside the app.
    stale = tmp_path / "stale"
    git(repo, "worktree", "add", "-q", "-b", "stale-branch", str(stale))
    _worktree_row(record, "stale-branch", stale, status=WorktreeStatus.ACTIVE, wt_id="wt-stale")
    commit_file(stale, "valuable.txt", "unpushed history\n", "valuable history")
    shutil.rmtree(stale)
    # External worktrees created with the git CLI.
    external = tmp_path / "external"
    git(repo, "worktree", "add", "-q", "-b", "ext", str(external))
    detached = tmp_path / "detached"
    git(repo, "worktree", "add", "-q", "--detach", str(detached))
    # App-managed placement inside .fluid/worktrees is never imported.
    managed = worktree_manager._get_worktree_path(str(repo), "managed")
    git(repo, "worktree", "add", "-q", "-b", "managed", str(managed))

    result = worktree_manager.sync_worktrees_for_project("p1")

    assert result["is_git_repo"] is True
    assert result["cleaned_up"] == []
    assert database.get_worktree("wt-stale")["status"] == WorktreeStatus.ACTIVE
    assert git(repo, "branch", "--list", "stale-branch", "--format=%(refname:short)") == "stale-branch"
    assert git(repo, "show", "stale-branch:valuable.txt") == "unpushed history"
    assert result["imported"] == 2 and result["active"] == 2
    rows = database.get_active_worktrees_for_repository(record["id"])
    head = git(detached, "rev-parse", "HEAD")
    assert {r["branch_name"] for r in rows} == {"stale-branch", "ext", f"detached-{head[:12]}"}

    # Idempotent: nothing new on a second pass.
    again = worktree_manager.sync_worktrees_for_project("p1")
    assert again["imported"] == 0 and again["cleaned_up"] == []


# =============================================================================
# Repository record discovery
# =============================================================================


def test_repository_record_uses_origin_head_and_skips_non_repos(mock_db, tmp_path, monkeypatch):
    hermetic_git_env(monkeypatch, tmp_path)
    repo = init_repo(tmp_path / "r", branch="trunk")
    origin_trunk = tmp_path / "o.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "trunk", str(origin_trunk))
    git(repo, "remote", "add", "origin", str(origin_trunk))
    git(repo, "push", "-q", "-u", "origin", "trunk")
    git(repo, "remote", "set-head", "origin", "trunk")
    database.create_project("p4", "R", None, str(repo))
    plain = tmp_path / "plain"
    plain.mkdir()

    assert WorktreeManager()._ensure_repository_record("p4", str(repo))["default_branch"] == "trunk"
    assert WorktreeManager()._ensure_repository_record("p5", str(plain)) is None
