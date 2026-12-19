"""Reclaim uses actual Git worktrees, never the live repository."""
import asyncio
import os
import subprocess
import time
from datetime import UTC, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.core import worktree_reclaim as rc
from tests.git_repo_helpers import hermetic_git_env, init_repo
from tests.shared_fixtures import foreign_keys_off  # noqa: F401


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def reclaim(**kwargs):
    return asyncio.run(rc.reclaim("p", **kwargs))


@pytest.fixture
def repository(tmp_path, monkeypatch):
    hermetic_git_env(monkeypatch, tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "commit", "-qm", "initial", "--allow-empty")
    source = {"project_id": "p", "project": "test", "path": str(repo),
              "aliases": ["p"], "registered": []}
    monkeypatch.setattr(rc, "_local_sources", lambda: [source])
    monkeypatch.setattr(rc, "_project_sessions", lambda source: [])
    monkeypatch.setattr(rc, "_archive", Mock())
    monkeypatch.setattr(rc, "_stamp_head", Mock())
    monkeypatch.setattr(rc, "_invalidate", Mock())
    from app.api import git_operations
    from app.core.github_service import github_service
    monkeypatch.setattr(git_operations, "_release_checkout_sessions", AsyncMock(return_value=True))
    # No network: GitHub knows no commit of these disposable repositories.
    monkeypatch.setattr(github_service, "list_commit_pulls", lambda *a, **k: [])
    return repo, source


def age_directory(path):
    old = time.time() - 2 * rc.GRACE_SECONDS
    os.utime(path, (old, old))


def checkout(repository, name="feature", detached=False):
    repo, source = repository
    path = repo / ".fluid" / "worktrees" / name
    args = ["--detach"] if detached else ["-b", name]
    git(repo, "worktree", "add", "-q", *args, str(path))
    # Default removal fixtures represent old, unused checkouts. Fresh-dispatch
    # regression tests create their real registry/worktree independently.
    age_directory(path)
    source["registered"].append({"path": str(path), "branch": None if detached else name,
                                 "registry_ids": ["ck-" + name]})
    return path


def commit(path, name="change", text="integrated"):
    (path / name).write_text(text)
    git(path, "add", name)
    git(path, "commit", "-qm", name)


def test_merged_dry_run_and_apply(repository):
    repo, _ = repository
    path = checkout(repository)
    commit(path)
    git(repo, "merge", "--ff-only", "feature")
    preview = reclaim()
    assert preview["items"][0]["decision"] == "remove"
    assert path.exists()
    result = reclaim(dry_run=False)
    assert result["reclaimed"] == 1
    assert not path.exists()
    assert not rc.wr._git(str(repo), "show-ref", "--verify", "refs/heads/feature")
    rc._archive.assert_called_once()


def test_squash_merge_is_contained(repository):
    repo, _ = repository
    path = checkout(repository)
    commit(path)
    git(repo, "merge", "--squash", "feature")
    git(repo, "commit", "-qm", "squashed")
    # No ancestry and different commit ids: exercise merge-tree containment.
    assert git(repo, "rev-list", "--count", "main..feature") == "1"
    assert reclaim(dry_run=False)["reclaimed"] == 1
    assert not path.exists()


@pytest.mark.parametrize("kind", ["unmerged", "dirty", "unpushed", "closed-pr", "detached-unmerged"])
def test_valuable_work_is_retained(repository, monkeypatch, kind):
    repo, _ = repository
    path = checkout(repository, detached=kind == "detached-unmerged")
    if kind == "dirty":
        (path / "untracked").write_text("valuable")
    else:
        if kind == "unpushed":
            git(repo, "update-ref", "refs/remotes/origin/feature", "HEAD")
            git(repo, "config", "branch.feature.remote", "origin")
            git(repo, "config", "branch.feature.merge", "refs/heads/feature")
        commit(path)
    if kind == "closed-pr":
        old = datetime.fromtimestamp(time.time() - 2 * rc.GRACE_SECONDS, timezone.utc).isoformat()
        monkeypatch.setattr(rc, "_project_sessions", lambda source: [{"id": "s", "branch": "feature", "pr_state": "closed",
                                                                    "updated_at": old, "finished_at": old}])
    result = reclaim(dry_run=False)
    assert result["reclaimed"] == 0 and result["items"][0]["decision"] == "keep"
    assert path.exists()
    if kind != "dirty":
        assert "unmerged or unpushed" in result["items"][0]["reason"]


@pytest.mark.parametrize("session", [
    {"id": "s", "branch": "feature", "is_active": True},
    {"id": "s", "worktree_branch": "feature", "running": True},
    {"id": "s", "branch": "feature", "pr_state": "open"},
    {"id": "s", "worktree_id": "ck-feature", "is_active": True},
])
def test_active_sidebar_running_and_open_pr_protected(repository, monkeypatch, session):
    path = checkout(repository)
    monkeypatch.setattr(rc, "_project_sessions", lambda source: [session])
    assert reclaim(dry_run=False)["reclaimed"] == 0
    assert path.exists()


def _merged_checkout(repository):
    repo, _ = repository
    path = checkout(repository)
    commit(path)
    git(repo, "merge", "--ff-only", "feature")
    return repo, path


@pytest.mark.parametrize("session", [{"id": "chat", "is_active": True}, {"id": "chat", "running": True}])
def test_open_chat_in_the_main_folder_does_not_keep_every_checkout(repository, monkeypatch, session):
    """One open chat that records no branch and no folder (it runs in the
    project's main folder) used to stop all cleanup in the project."""
    repo, path = _merged_checkout(repository)
    monkeypatch.setattr(rc, "_project_sessions", lambda source: [dict(session)])
    monkeypatch.setattr(rc, "_base_folder", lambda row: str(repo))
    result = reclaim(dry_run=False)
    assert result["reclaimed"] == 1 and not path.exists()


@pytest.mark.parametrize("where", ["unknown", "missing", "raises", "checkout", "inside", "no-id"])
def test_open_session_with_no_established_folder_still_keeps_the_checkout(repository, monkeypatch, where):
    repo, path = _merged_checkout(repository)
    (path / "sub").mkdir()
    age_directory(path)

    def resolve(row):
        if where == "raises":
            raise RuntimeError("database unavailable")
        return {"unknown": None, "missing": str(repo / "gone"), "checkout": str(path),
                "inside": str(path / "sub"), "no-id": str(repo)}[where]

    session = {"is_active": True} if where == "no-id" else {"id": "chat", "is_active": True}
    monkeypatch.setattr(rc, "_project_sessions", lambda source: [session])
    monkeypatch.setattr(rc, "_base_folder", resolve)
    result = reclaim(dry_run=False)
    assert result["reclaimed"] == 0 and path.exists()
    assert result["items"][0]["reason"] == "bound to an active or running session"


def test_settled_session_with_no_folder_never_bound_a_checkout(repository, monkeypatch):
    _, path = _merged_checkout(repository)
    old = datetime.fromtimestamp(time.time() - 2 * rc.GRACE_SECONDS, timezone.utc).isoformat()
    monkeypatch.setattr(rc, "_project_sessions", lambda source: [
        {"id": "done", "is_active": False, "updated_at": old, "finished_at": old}])
    monkeypatch.setattr(rc, "_base_folder", lambda row: pytest.fail("a settled session's folder is not looked up"))
    assert reclaim(dry_run=False)["reclaimed"] == 1 and not path.exists()


def test_unrecorded_session_binds_the_branch_its_folder_is_on(repository, monkeypatch):
    """The branch-only sweep: the session's folder is on that very branch."""
    repo, _ = repository
    folder = repo.parent / "elsewhere"
    git(repo, "worktree", "add", "-q", "-b", "fluid/topic", str(folder))
    context = {"sessions": [{"id": "chat", "is_active": True}]}
    monkeypatch.setattr(rc, "_base_folder", lambda row: str(folder))
    assert [s["id"] for s in rc._bound_sessions(context, None, "fluid/topic")] == ["chat"]
    assert rc._bound_sessions(context, None, "fluid/other") == []
    # Resolved once per pass, however many checkouts and branches are planned.
    monkeypatch.setattr(rc, "_base_folder", lambda row: pytest.fail("cached"))
    assert rc._bound_sessions(context, None, "fluid/third") == []
    monkeypatch.setattr(rc, "_base_folder", lambda row: None)
    assert [s["id"] for s in rc._bound_sessions({"sessions": context["sessions"]}, None, "fluid/other")] == ["chat"]


def test_folder_lookup_reads_the_bound_base_folder_and_heals_no_legacy_binding(mock_db, tmp_path):
    """The session resolver binds a legacy session to its project as it reads;
    a cleanup pass or a report that looks a folder up must leave every row alone."""
    from app.core.config import settings
    from app.db import checkouts, database, projects_v2
    from app.db.base import get_db

    def rows():
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) AS n FROM projects_v2")
            projects = cursor.fetchone()["n"]
            cursor.execute("SELECT COUNT(*) AS n FROM checkouts")
            return projects, cursor.fetchone()["n"]

    base = tmp_path / "base"
    base.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(base)], check=True)
    project = projects_v2.upsert_project("local:lookup", name="Lookup")
    checkouts.upsert_checkout(project["id"], settings.effective_instance_id, str(base))
    database.create_project("legacy", "Legacy", None, str(tmp_path / "legacy"))
    database.create_session("bound", None, project_v2_id=project["id"], derive_provider_from_profile=False)
    database.create_session("legacy-chat", None, project_id="legacy", derive_provider_from_profile=False)
    with get_db() as conn:  # a session from before projects had a bound id
        conn.cursor().execute("UPDATE sessions SET project_v2_id = NULL WHERE id = 'legacy-chat'")
    before = rows()

    assert rc._unrecorded_folder({}, database.get_session("bound")) == (os.path.normcase(str(base.resolve())), "main")
    assert rc._unrecorded_folder({}, database.get_session("legacy-chat")) is None  # unknown: keeps everything
    assert database.get_session("legacy-chat")["project_v2_id"] is None
    assert rows() == before


@pytest.mark.parametrize("state,exact,expected", [("OPEN", True, 0), ("CLOSED", True, 0),
                                                ("MERGED", False, 0), ("MERGED", True, 1)])
def test_pr_head_must_match_and_open_always_wins(repository, monkeypatch, state, exact, expected):
    from app.core.github_service import github_service

    repo, _ = repository
    path = checkout(repository)
    commit(path)
    git(repo, "remote", "add", "origin", "https://github.com/example/disposable.git")
    pr = SimpleNamespace(state=state, head_sha=git(path, "rev-parse", "HEAD") if exact else "0" * 40,
                         base_branch="main")
    if state == "OPEN":
        git(repo, "merge", "--ff-only", "feature")  # integrated but still protected by the open PR
    monkeypatch.setattr(github_service, "list_pulls", lambda *a, **k: [pr])
    assert reclaim(dry_run=False)["reclaimed"] == expected
    assert path.exists() is (not expected)


def test_stale_open_claims_share_one_lookup_and_still_require_integration_and_grace(repository, tmp_path, monkeypatch):
    from app.core.github_service import github_service

    repo, _ = repository
    git(repo, "remote", "add", "origin", "https://github.com/example/current.git")
    sessions = []
    for name in ("merged", "open", "unique", "chore/task-unique"):
        path = checkout(repository, name)
        sessions.append({"id": name, "branch": name, "is_active": False, "updated_at": "2020-01-01",
                         "pr_state": "open", "pr_number": 42})
        if name == "merged":
            commit(path)
            git(repo, "merge", "--ff-only", name)
            path.rename(tmp_path / "missing")
        elif name.endswith("unique"):
            commit(path, text="local changes")
    monkeypatch.setattr(rc, "_project_sessions", lambda source: sessions)
    # Same PR number, unrelated head in the current repository.
    pr = SimpleNamespace(number=42, head_branch="open", state="OPEN")
    pulls = Mock(side_effect=lambda repo, **kw: [pr] if kw.get("head") in (None, "open") else [])
    monkeypatch.setattr(github_service, "list_pulls", pulls)
    observations = {}
    first = reclaim(dry_run=False, observations=observations)
    assert first["reclaimed"] == 0
    assert len(observations) == 1
    assert sum(call.kwargs.get("state") == "open" for call in pulls.call_args_list) == 1
    assert all(call.kwargs.get("head") not in ("merged", "open") for call in pulls.call_args_list)
    next(iter(observations.values()))["since"] -= rc.GRACE_SECONDS + 1
    result = reclaim(dry_run=False, observations=observations)
    assert result["reclaimed"] == 1
    assert {row["branch"]: row["decision"] for row in result["items"]} == {
        "merged": "forget", "open": "keep", "unique": "keep", "chore/task-unique": "keep"}
    rc._archive.assert_called_once()


@pytest.mark.parametrize("failure", ["offline", "truncated", "missing head"])
def test_open_claims_keep_on_incomplete_answer(repository, monkeypatch, failure):
    from app.core.github_service import github_service

    repo, source = repository
    git(repo, "remote", "add", "origin", "https://github.com/example/current.git")
    for name in ("one", "two"):
        checkout(repository, name)
    sessions = [{"id": item["branch"], "branch": item["branch"], "pr_state": "open",
                 "is_active": False, "updated_at": "2020-01-01"} for item in source["registered"]]
    monkeypatch.setattr(rc, "_project_sessions", lambda source: sessions)
    pr = SimpleNamespace(number=1, state="OPEN", head_branch="" if failure == "missing head" else "other")
    pulls = Mock(side_effect=RuntimeError("offline") if failure == "offline" else None,
                 return_value=[pr] * (100 if failure == "truncated" else 1))
    monkeypatch.setattr(github_service, "list_pulls", pulls)
    observations = {}
    assert reclaim(dry_run=False, observations=observations)["reclaimed"] == 0
    assert not observations
    pulls.assert_called_once()


def test_missing_stale_claims_recheck_branch_before_release(repository, monkeypatch):
    from app.api import git_operations
    from app.core.github_service import github_service

    repo, source = repository
    git(repo, "remote", "add", "origin", "https://github.com/example/current.git")
    sessions = []
    for i in range(12):
        name = f"gone-{i}"
        source["registered"].append({"path": str(repo / ".fluid" / "worktrees" / name),
                                     "branch": name, "registry_ids": [name]})
        sessions.append({"id": name, "branch": name, "is_active": False, "updated_at": "2020-01-01",
                         "pr_state": "open", "pr_number": i + 1})
    monkeypatch.setattr(rc, "_project_sessions", lambda source: sessions)
    pulls = Mock(return_value=[])
    monkeypatch.setattr(github_service, "list_pulls", pulls)
    observations = {}
    reclaim(dry_run=False, observations=observations)
    assert len(observations) == len(sessions)
    pulls.assert_called_once_with("example/current", state="open", limit=100)
    # One branch reopens between the next planning lookup and release.
    next(iter(observations.values()))["since"] -= rc.GRACE_SECONDS + 1
    pulls.side_effect = [[], [SimpleNamespace(state="OPEN", number=99)]]
    assert reclaim(dry_run=False, observations=observations)["reclaimed"] == 0
    assert pulls.call_args.kwargs["head"] == "gone-0"
    git_operations._release_checkout_sessions.assert_not_awaited()


def test_pr_lookup_failure_retains_work(repository, monkeypatch):
    from app.core.github_service import github_service

    repo, _ = repository
    path = checkout(repository)
    git(repo, "remote", "add", "origin", "https://github.com/example/disposable.git")
    monkeypatch.setattr(github_service, "list_pulls", Mock(side_effect=RuntimeError("offline")))
    assert reclaim(dry_run=False)["reclaimed"] == 0
    assert path.exists()


@pytest.mark.parametrize("merged,gone", [(True, False), (False, True), (False, False)])
def test_missing_directory_reconciles_only_safe_history(repository, merged, gone):
    import shutil

    repo, _ = repository
    path = checkout(repository)
    if not merged:
        commit(path)
    shutil.rmtree(path)  # disposable fixture only; never the application removal path
    if gone:
        git(repo, "worktree", "prune")
        git(repo, "branch", "-D", "feature")
    result = reclaim(dry_run=False)
    assert result["reclaimed"] == int(merged or gone)
    if merged or gone:
        assert result["items"][0]["decision"] == "forget"
        assert len(rc.wr.parse_worktree_list(git(repo, "worktree", "list", "--porcelain"))) == 1
        rc._archive.assert_called_once()
    else:
        assert git(repo, "rev-parse", "feature")


def test_link_targets_untouched_and_severed_before_git(repository, tmp_path, monkeypatch):
    repo, _ = repository
    path = checkout(repository)
    target = tmp_path / "runtime"
    target.mkdir()
    (target / "valuable").write_text("keep")
    link = path / "node_modules"
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)
    excludes = repo / ".git" / "info" / "exclude"
    excludes.write_text(excludes.read_text() + "\nnode_modules\n")
    original = rc.git_service._run_git
    observed = []

    def tracked(cwd, args, **kwargs):
        if args[:2] == ["worktree", "remove"]:
            observed.append(not link.exists() and not link.is_symlink())
        return original(cwd, args, **kwargs)

    monkeypatch.setattr(rc.git_service, "_run_git", tracked)
    age_directory(path)  # creating the runtime link changed the directory mtime
    assert reclaim(dry_run=False)["reclaimed"] == 1
    assert observed == [True]
    assert (target / "valuable").read_text() == "keep"


def test_sever_failure_blocks_git_removal(repository, monkeypatch):
    from app.core import checkout_manager

    path = checkout(repository)
    monkeypatch.setattr(checkout_manager, "sever_runtime_links", lambda path: {"severed": [], "errors": ["blocked"]})
    assert reclaim(dry_run=False)["reclaimed"] == 0
    assert path.exists()


def test_base_default_locked_and_unregistered_protected(repository):
    repo, source = repository
    path = checkout(repository)
    git(repo, "worktree", "lock", str(path))
    source["registered"].append({"path": str(repo), "branch": "main", "registry_ids": ["base"]})
    external = repo / ".fluid" / "worktrees" / "external"
    git(repo, "worktree", "add", "-q", "-b", "external", str(external))
    result = reclaim(dry_run=False)
    assert result["total"] == 2 and result["reclaimed"] == 0
    assert path.exists() and repo.exists() and external.exists()


def test_apply_rechecks_changed_head_and_activity(repository, monkeypatch):
    path = checkout(repository)
    original = rc._apply

    def moved(source, registered, row, **kwargs):
        commit(path, "late", "new unmerged work")
        return original(source, registered, row, **kwargs)

    monkeypatch.setattr(rc, "_apply", moved)
    assert reclaim(dry_run=False)["reclaimed"] == 0
    assert (path / "late").exists()


def test_idle_pass_only_lists_unattached_branches(repository, tmp_path, monkeypatch):
    _, source = repository
    sessions = []
    for i in range(12):
        name = f"chore/chat-{i}"
        checkout(repository, name)
        sessions.append({"id": str(i), "branch": name, "is_active": True})
    monkeypatch.setattr(rc, "_project_sessions", lambda source: sessions)
    monkeypatch.setattr(rc.settings, "data_dir", tmp_path / "state")
    monkeypatch.setattr(rc.settings, "worktree_auto_reclaim_enabled", True)
    asyncio.run(rc.automatic_pass())

    # Foreign app registrations must not cost Git or GitHub probes either.
    for i in range(30):
        source["registered"].insert(0, {"path": str(tmp_path / f"other-{i}"), "branch": "foreign",
                                        "registry_ids": [f"foreign-{i}"]})
    spawn = Mock(wraps=subprocess.Popen)
    monkeypatch.setattr(subprocess, "Popen", spawn)
    asyncio.run(rc.automatic_pass())
    assert spawn.call_count <= 1
    assert rc._load_state()["observations"] == {}

    # A settled user changes eligibility even with unchanged refs and files.
    sessions.pop()
    asyncio.run(rc.automatic_pass())
    key = rc.wr._path_key(source["registered"][-1]["path"])
    assert set(rc._load_state()["observations"]) == {key}


def test_failed_git_context_skips_project_once_without_advancing(repository, tmp_path, monkeypatch):
    for name in ("one", "two", "three"):
        checkout(repository, name)
    monkeypatch.setattr(rc.settings, "data_dir", tmp_path / "state")
    monkeypatch.setattr(rc.settings, "worktree_auto_reclaim_enabled", True)
    rc._save_state({"offsets": {"p": 1}})
    probe = Mock(side_effect=ValueError("base checkout unavailable"))
    monkeypatch.setattr(rc, "_git_context", probe)
    asyncio.run(rc.automatic_pass())
    probe.assert_called_once()
    assert rc._load_state()["offsets"] == {"p": 1}


def test_automatic_query_protects_worktree_id_outside_project_aliases(mock_db, tmp_path, monkeypatch):
    from app.db import database, projects_v2

    project = projects_v2.upsert_project("local:other", name="Other")
    database.create_session("elsewhere", None, project_v2_id=project["id"], worktree_id="ck",
                            is_active=True, derive_provider_from_profile=False)
    path = tmp_path / ".fluid" / "worktrees" / "task"
    source = {"aliases": ["p"], "path": str(tmp_path), "registered": [
        {"path": str(path), "branch": "task", "registry_ids": ["ck"]}]}
    monkeypatch.setattr(rc, "_local_sources", lambda: [source])
    item = reclaim(observations={})["items"][0]
    assert item["decision"] == "keep" and item["reason"] == "bound to an active or running session"


def test_automatic_pass_discovers_unattached_branch(repository, tmp_path, monkeypatch):
    repo, source = repository
    monkeypatch.setattr(rc.settings, "data_dir", tmp_path / "state")
    monkeypatch.setattr(rc.settings, "worktree_auto_reclaim_enabled", True)
    git(repo, "branch", "pr123")
    asyncio.run(rc.automatic_pass())
    assert set(rc._load_state()["observations"]) == {rc._branch_key(source, "pr123")}


def test_automatic_pass_rechecks_discovered_registration_before_release(repository, monkeypatch):
    from app.api import git_operations

    repo, source = repository
    path = checkout(repository)
    observations = {rc.wr._path_key(str(path)): {"head": git(repo, "rev-parse", "HEAD"),
                                               "since": time.time() - 2 * rc.GRACE_SECONDS}}
    monkeypatch.setattr(rc, "_local_sources", lambda: [{**source, "registered": []}])
    item = reclaim(dry_run=False, observations=observations, source=source)["items"][0]
    assert item["decision"] == "keep" and path.exists()
    git_operations._release_checkout_sessions.assert_not_awaited()


def test_automatic_verdicts_match_full_preview(repository, tmp_path, monkeypatch):
    repo, source = repository
    expected = {"merged": "remove", "gone": "forget", "chore/task-worker": "archive",
                "active": "keep", "snoozed": "keep", "busy": "keep", "recent": "keep",
                "dirty": "keep", "unique": "keep", "locked": "keep", "ignored": "keep"}
    paths = {name: checkout(repository, name) for name in expected}
    paths["gone"].rename(tmp_path / "moved")
    for name in ("dirty", "chore/task-worker"):
        (paths[name] / "draft").write_text("local work")
    commit(paths["unique"])
    git(repo, "worktree", "lock", str(paths["locked"]))
    (repo / ".git" / "info" / "exclude").write_text("private-data\n")
    (paths["ignored"] / "private-data").write_text("keep")
    now = datetime.now(UTC)
    sessions = [
        {"id": "a", "branch": "active", "is_active": True},
        {"id": "s", "branch": "snoozed", "snoozed_until": now},
        {"id": "b", "worktree_path": str(paths["busy"] / "subdir"), "running": True},
        {"id": "r", "worktree_branch": "recent", "finished_at": now},
        {"id": "worker", "branch": "chore/task-worker", "is_active": False,
         "updated_at": datetime.fromtimestamp(now.timestamp() - 2 * rc.GRACE_SECONDS, UTC)},
    ]
    monkeypatch.setattr(rc, "_project_sessions", lambda source: sessions)
    monkeypatch.setattr(rc.settings, "data_dir", tmp_path / "state")
    preview = rc.plan_preview(source)
    assert {row["branch"]: row["decision"] for row in preview.values()} == expected
    observations = {}
    assert reclaim(observations=observations)["reclaimable"] == 0
    for observation in observations.values():
        observation["since"] -= rc.GRACE_SECONDS
    rows = reclaim(observations=observations)["items"]
    assert {row["branch"]: row["decision"] for row in rows} == expected


def test_automatic_grace_and_activity(repository, monkeypatch):
    path = checkout(repository)
    observations = {}
    now = time.time()
    monkeypatch.setattr(rc.time, "time", lambda: now)
    result = reclaim(dry_run=False, observations=observations)
    assert result["reclaimed"] == 0 and "grace" in result["items"][0]["reason"]
    now += rc.GRACE_SECONDS + 1
    monkeypatch.setattr(rc, "_project_sessions", lambda source: [{
        "id": "s", "branch": "feature", "updated_at": datetime.fromtimestamp(now, timezone.utc).isoformat()}])
    assert reclaim(dry_run=False, observations=observations)["reclaimed"] == 0
    now += rc.GRACE_SECONDS + 1
    monkeypatch.setattr(rc, "_project_sessions", lambda source: [])
    assert reclaim(dry_run=False, observations=observations)["reclaimed"] == 0  # eligibility restarts after activity
    now += rc.GRACE_SECONDS + 1
    assert reclaim(dry_run=False, observations=observations)["reclaimed"] == 1
    assert not path.exists()


def test_automatic_setting_and_persisted_grace(repository, tmp_path, monkeypatch):
    path = checkout(repository)
    monkeypatch.setattr(rc.settings, "data_dir", tmp_path / "state")
    monkeypatch.setattr(rc.settings, "worktree_auto_reclaim_enabled", False)
    asyncio.run(rc.automatic_pass())
    state = Path(rc.settings.effective_data_dir) / "checkout-reclaim.json"
    assert not state.exists() and path.exists()
    monkeypatch.setattr(rc.settings, "worktree_auto_reclaim_enabled", True)
    asyncio.run(rc.automatic_pass())
    assert state.exists() and path.exists()
    now = time.time() + rc.GRACE_SECONDS + 1
    monkeypatch.setattr(rc.time, "time", lambda: now)
    asyncio.run(rc.automatic_pass())
    assert not path.exists()


def test_registry_producing_path_and_foreign_worker_exclusion(mock_db, tmp_path, monkeypatch):
    from app.core.config import settings
    from app.db import checkouts, database, projects_v2

    hermetic_git_env(monkeypatch, tmp_path)
    repo = init_repo(tmp_path / "real")
    project = projects_v2.upsert_project("local:reclaim-test", name="Reclaim test")
    checkouts.upsert_checkout(project["id"], settings.effective_instance_id, str(repo))
    path = repo / ".fluid" / "worktrees" / "task"
    git(repo, "worktree", "add", "-q", "-b", "task", str(path))
    tip = git(path, "rev-parse", "HEAD")
    row = checkouts.upsert_checkout(project["id"], settings.effective_instance_id, str(path), branch="task")
    foreign = checkouts.upsert_checkout(project["id"], "foreign-worker", str(tmp_path / "foreign"), branch="other")
    session = database.create_session("reclaim-session", None, project_v2_id=project["id"],
                                      worktree_branch="task", is_active=True, derive_provider_from_profile=False)
    result = asyncio.run(rc.reclaim(project["id"], dry_run=False))
    assert result["reclaimed"] == 0 and path.exists()  # sidebar-active producer state
    database.set_session_active(session["id"], False)
    from app.db import turns
    from app.db.base import get_db

    turns.record_adhoc_turn(session["id"], "test", outcome="completed")
    old = datetime.fromtimestamp(time.time() - 2 * rc.GRACE_SECONDS, timezone.utc).isoformat()
    with get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET updated_at = %s WHERE id = %s", (old, session["id"]))
        conn.cursor().execute("UPDATE turns SET ended_at = %s WHERE session_id = %s", (old, session["id"]))
        conn.cursor().execute("UPDATE checkouts SET created_at = %s WHERE id = %s", (old, row["id"]))
    age_directory(path)
    result = asyncio.run(rc.reclaim(project["id"], dry_run=False))
    assert result["reclaimed"] == 1 and not path.exists()
    updated = checkouts.get_checkout_by_path(str(path), project_id=project["id"])
    assert updated["status"] == "archived" and updated["head_sha"] == tip
    assert checkouts.get_checkout_by_path(foreign["path"], project_id=project["id"], runner_id="foreign-worker")["status"] == "active"
    assert row["id"] == updated["id"]

@pytest.mark.parametrize("kind", ["default", "mismatch", "link-root", "ambiguous"])
def test_special_placements_are_never_removed(repository, tmp_path, kind):
    repo, source = repository
    path = checkout(repository)
    if kind == "default":
        git(repo, "checkout", "--detach")
        git(path, "checkout", "main")
        source["registered"][0]["branch"] = "main"
    elif kind == "mismatch":
        git(path, "checkout", "-b", "switched")
    elif kind == "link-root":
        moved = tmp_path / "moved"
        git(repo, "worktree", "move", str(path), str(moved))
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "mklink", "/J", str(path), str(moved)], check=True, capture_output=True)
        else:
            path.symlink_to(moved, target_is_directory=True)
    else:
        source["registered"].append({**source["registered"][0], "branch": "different"})
    assert reclaim(dry_run=False)["reclaimed"] == 0
    assert path.exists()


def test_missing_legacy_and_canonical_aliases_reconciled(mock_db, tmp_path, monkeypatch):
    from app.core.worktree_manager import worktree_manager
    from app.db import checkouts, database, projects_v2

    hermetic_git_env(monkeypatch, tmp_path)
    repo = init_repo(tmp_path / "legacy")
    database.create_project("legacy-project", "Legacy", None, str(repo))
    record = worktree_manager._ensure_repository_record("legacy-project", str(repo))
    project = projects_v2.upsert_project("local:legacy-reclaim", name="Canonical alias")
    checkouts.upsert_checkout(project["id"], rc.settings.effective_instance_id, str(repo))
    path = repo / ".fluid" / "worktrees" / "gone"
    git(repo, "worktree", "add", "-q", "-b", "gone", str(path))
    legacy = database.create_worktree("legacy-wt", record["id"], "gone", str(path))
    checkouts.upsert_checkout(project["id"], rc.settings.effective_instance_id, str(path), branch="gone")
    # Make the directory genuinely absent without deleting any outside fixture.
    moved = tmp_path / "only-fixture-files"
    path.rename(moved)
    result = asyncio.run(rc.reclaim(project["id"], dry_run=False))
    assert result["reclaimed"] == 1 and result["items"][0]["decision"] == "forget"
    assert database.get_worktree(legacy["id"])["status"] == "completed"
    assert checkouts.get_checkout_by_path(str(path), project_id=project["id"])["status"] == "archived"
    assert moved.exists()  # metadata cleanup never follows another directory
    assert asyncio.run(rc.reclaim(project["id"]))["total"] == 0


def test_real_run_lease_protects_inactive_session(mock_db, tmp_path, monkeypatch):
    from app.db import checkouts, database, projects_v2, runs

    hermetic_git_env(monkeypatch, tmp_path)
    repo = init_repo(tmp_path / "lease")
    project = projects_v2.upsert_project("local:lease-reclaim", name="Lease")
    checkouts.upsert_checkout(project["id"], rc.settings.effective_instance_id, str(repo))
    path = repo / ".fluid" / "worktrees" / "running"
    git(repo, "worktree", "add", "-q", "-b", "running", str(path))
    checkouts.upsert_checkout(project["id"], rc.settings.effective_instance_id, str(path), branch="running")
    database.create_session("running-session", None, project_v2_id=project["id"],
                            worktree_branch="running", is_active=False, derive_provider_from_profile=False)
    assert runs.claim_run("running-session", rc.settings.effective_instance_id, 300)
    result = asyncio.run(rc.reclaim(project["id"], dry_run=False))
    assert result["reclaimed"] == 0 and "active or running" in result["items"][0]["reason"]
    assert path.exists()


def test_remote_read_failure_is_not_treated_as_no_pr(repository, monkeypatch):
    path = checkout(repository)
    original = rc.wr._git

    def unreadable(repo, *args, **kwargs):
        return None if args == ("remote",) else original(repo, *args, **kwargs)

    monkeypatch.setattr(rc.wr, "_git", unreadable)
    with pytest.raises(ValueError, match="remote configuration unavailable"):
        reclaim(dry_run=False)
    assert path.exists()


def test_missing_directory_ref_read_error_does_not_forget_registry(repository, monkeypatch, tmp_path):
    path = checkout(repository)
    path.rename(tmp_path / "moved-fixture")
    original = rc.git_service._run_git

    def unreadable(repo, args, **kwargs):
        if args[:3] == ["show-ref", "--verify", "--quiet"]:
            return SimpleNamespace(returncode=128)
        return original(repo, args, **kwargs)

    monkeypatch.setattr(rc.git_service, "_run_git", unreadable)
    result = reclaim(dry_run=False)
    assert result["reclaimed"] == 0 and result["items"][0]["error"] is True
    rc._archive.assert_not_called()
    assert git(repository[0], "rev-parse", "feature")


def test_ref_moved_during_removal_is_not_deleted(repository, monkeypatch):
    repo, _ = repository
    checkout(repository)
    original = rc.git_service.remove_worktree
    late_head = git(repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "late work")

    def changed(main, path, force):
        result = original(main, path, force)
        git(repo, "update-ref", "refs/heads/feature", late_head)
        return result

    monkeypatch.setattr(rc.git_service, "remove_worktree", changed)
    result = reclaim(dry_run=False)
    assert result["reclaimed"] == 0 and result["items"][0]["error"] is True
    assert git(repo, "rev-parse", "feature") == late_head
    rc._archive.assert_not_called()
