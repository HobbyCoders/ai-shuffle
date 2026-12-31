"""The checkout scans read a few columns of every chat, and decide as they would from whole rows.

The code that uses the rows reads most columns with ``row.get``, so a missing one
raises nothing: a chat silently counts as being in another folder, or as this
worker's, and a checkout in use can be deleted. Each scan is compared with
itself on whole rows, and must notice the loss of any column it names.
"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api import git_operations, git_worktrees
from app.core import git_activity, session_pool, worktree_manager
from app.core.config import settings
from app.db import base, sessions
from app.network import engine, runners
from tests.git_repo_helpers import git, hermetic_git_env, init_repo
from tests.shared_fixtures import foreign_keys_off as foreign_keys_off  # autouse fixture

# Git operations pass a project's legacy id, the worktree list its canonical one.
LEGACY, PROJECT = "alias", "pv2-project"
V2 = {"project_v2_id": PROJECT}
# One chat per way of being bound to a folder or an owner.
CHATS = {
    "legacy": {"project_id": LEGACY, "branch": "task"},
    "legacy-base": {"project_id": LEGACY},
    "canonical-as-legacy": {"project_id": PROJECT, "branch": "task"},
    "v2": {**V2, "branch": "task"},
    "v2-base": V2,
    "worktree": {**V2, "worktree_id": "legacy-worktree"},
    "branch-only": {**V2, "worktree_branch": "task"},
    "detached": {**V2, "branch": "away"},
    "peer": {**V2, "branch": "task", "owner_device_id": "dev-peer"},
    "peer-install": {**V2, "branch": "task", "instance_id": "peer"},
}


@pytest.fixture
def root(mock_db, tmp_path, monkeypatch):
    """A repository with a checkout on ``task`` and one that left its branch ``away``."""
    hermetic_git_env(monkeypatch, tmp_path)
    repo = init_repo(tmp_path / "repo", branch="main")
    for branch in ("task", "away"):
        git(repo, "worktree", "add", "-b", branch, str(tmp_path / branch))
    git(tmp_path / "away", "checkout", "--detach")
    monkeypatch.setattr(type(settings), "effective_instance_id", property(lambda self: "me"))
    monkeypatch.setattr(engine, "context", lambda **_: SimpleNamespace(device_id="dev-me"))
    monkeypatch.setattr(runners, "device_for_instance", {"me": "dev-me", "peer": "dev-peer"}.get)
    monkeypatch.setattr(session_pool, "get_session_pool", lambda: SimpleNamespace(items=lambda: []))
    monkeypatch.setattr("app.api.common.require_origin_access",
                        lambda **_: {"project_v2": {"id": PROJECT}})
    return tmp_path


def store(root):
    """Start over: a lookup saves the project and branch it found on the chat."""
    project = {"id": LEGACY, "name": "repo", "path": str(root / "repo"),
               "link_group_id": "git:example/repo", "instance_id": "me"}
    worktree = {"id": "legacy-worktree", "repository_id": "repository", "branch_name": "task",
                "worktree_path": str(root / "task"), "status": "active"}
    # The proof that pins it, as written when the project changes folders.
    proof = worktree_manager._worktree_owner_proof(project, project["path"], worktree)
    checkout = {"project_id": PROJECT, "runner_id": "me", "status": "active", "created_at": "2026-01-01"}
    rows = {
        "sessions": [{"id": sid, "title": f"Chat {sid}", "status": "active", "updated_at": "2026-01-02T00:00:00",
                      "context_usage_json": '{"large": true}', **chat} for sid, chat in CHATS.items()],
        "worktrees": [{**worktree, "cleanup_owner": json.dumps(proof)}],
        "git_repositories": [{"id": "repository", "project_id": LEGACY}],
        "checkouts": [{**checkout, "id": "base", "path": str(root / "repo"), "branch": None},
                      *({**checkout, "id": name, "path": str(root / name), "branch": name}
                        for name in ("task", "away"))],
        "projects": [project, {**project, "id": PROJECT}],
        "projects_v2": [{"id": PROJECT, "origin": "git:example/repo", "name": "repo"}],
    }
    with base.get_db() as conn:
        cursor = conn.cursor()
        for table, added in rows.items():
            cursor.execute(f"DELETE FROM {table}")
            for row in added:
                cursor.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join(['%s'] * len(row))})",
                               tuple(row.values()))


def outcome(call):
    """What the caller learns, a refusal included."""
    try:
        return call()
    except Exception as exc:  # noqa: BLE001  (a dropped column can fail in any way)
        return f"{type(exc).__name__}: {exc}"


def removal(root, running, monkeypatch):
    """The chats released before each checkout is removed, or a refusal."""
    monkeypatch.setattr(git_operations, "_session_is_busy", running.__contains__)
    released = {}
    for name in ("repo", "task", "away"):
        release = AsyncMock(return_value=True)
        monkeypatch.setattr(git_operations, "_release_session_cwd", release)
        ok = asyncio.run(git_operations._release_checkout_sessions(LEGACY, str(root / name), None))
        released[name] = ok, sorted(call.args[0] for call in release.await_args_list)
    return released


def busy_check(root, running, monkeypatch):
    """The running chats a manual delete of each checkout has to stop, or a refusal (None)."""
    monkeypatch.setattr(git_operations, "_session_is_busy", running.__contains__)
    found = {name: git_operations._checkout_busy_session_ids(LEGACY, str(root / name))
             for name in ("repo", "task", "away")}
    return {name: ids and sorted(ids) for name, ids in found.items()}


def git_guard(root, running, monkeypatch):
    """The running chats that block a Git change in each checkout."""
    monkeypatch.setattr(git_activity, "_live_session_ids", lambda: running)
    return {(name, shared): outcome(lambda: sorted(git_activity.busy_git_target_sessions(
                LEGACY, str(root / name), include_remote=shared)))
            for name in ("repo", "task", "away") for shared in (False, True)}


def worktree_list(root, running, monkeypatch):
    """The API response, and the chats the compact list keeps because they can be hot."""
    monkeypatch.setattr(git_worktrees, "_streaming_session_ids", lambda: running)
    response = asyncio.run(git_worktrees.list_worktrees(None, PROJECT, include_status=False, token="t"))
    hot = worktree_manager.worktree_manager.get_worktrees_for_project(
        PROJECT, git_worktrees._session_may_be_hot(running, float("inf")))
    rows = sorted(response.model_dump(mode="json")["worktrees"], key=lambda row: row["id"])
    for row in rows:
        row["sessions"].sort(key=lambda session: session["id"])
        row["active_session"] = bool(row["active_session"])  # which one is first is the database's choice
    return rows, {row["id"]: sorted(session["id"] for session in row["sessions"]) for row in hot}


SCANS = [removal, busy_check, git_guard, worktree_list]
EVERYONE = frozenset(CHATS)


@pytest.fixture
def scan_with(root, monkeypatch):
    """Run a scan, with the columns it names changed; returns its outcome and those columns."""
    read = sessions.list_sessions_for_cleanup

    def run(scan, running, change=lambda columns: columns):
        named = set()

        def listed(*args, columns):
            named.update(columns)
            return read(*args, columns=change(columns))

        store(root)
        with monkeypatch.context() as patched:
            for module in (sessions, git_activity):
                patched.setattr(module, "list_sessions_for_cleanup", listed)
            return outcome(lambda: scan(root, running, patched)), named

    return run


def whole_row(_columns):
    return ("*",)


@pytest.mark.parametrize("running", [frozenset(), *(frozenset({sid}) for sid in CHATS), EVERYONE],
                         ids=lambda running: "+".join(sorted(running)) if len(running) < 2 else "everyone")
@pytest.mark.parametrize("scan", SCANS)
def test_named_columns_decide_like_whole_rows(scan_with, scan, running):
    found, named = scan_with(scan, running)
    assert found == scan_with(scan, running, whole_row)[0]
    assert not named & {"*", "context_usage_json", "workspace_facts"}


@pytest.mark.parametrize("scan", SCANS)
def test_a_scan_notices_every_column_it_names(scan_with, scan):
    """No column can be dropped later without a failure above, and none is read for nothing."""
    def all_running(change):
        # Everyone running at once hides one chat behind another's refusal.
        return [scan_with(scan, running, change)[0]
                for running in (EVERYONE, *(frozenset({sid}) for sid in CHATS))]

    whole, named = all_running(whole_row), scan_with(scan, EVERYONE)[1]
    unnoticed = {dropped for dropped in named
                 if all_running(lambda columns: tuple(c for c in columns if c != dropped)) == whole}
    assert named and not unnoticed


def test_the_scans_place_each_chat(scan_with):
    """The comparison above means something only if the chats are where they should be."""
    task = ["branch-only", "v2", "worktree"]
    peers = ["peer", "peer-install"]
    placed, _ = scan_with(removal, frozenset())
    # A removal looks at every chat, so it also releases a peer's by its branch.
    assert placed == {"repo": (True, ["legacy-base", "v2-base"]), "task": (True, sorted([*task, "legacy", *peers])),
                      "away": (True, [])}
    (rows, hot), _ = scan_with(worktree_list, frozenset({"v2", "peer"}))
    assert {row["id"]: [session["id"] for session in row["sessions"]] for row in rows} == {
        "away": [], "task": sorted([*task, "canonical-as-legacy"])}
    assert rows[1]["sessions"][0] == {"id": "branch-only", "title": "Chat branch-only", "status": "active",
                                      "updated_at": "2026-01-02T00:00:00"}
    assert hot == {"away": [], "task": ["v2"]}
    guarded, _ = scan_with(git_guard, frozenset({"peer"}))
    assert (guarded["task", False], guarded["task", True]) == ([], ["peer"])
    busy, _ = scan_with(busy_check, frozenset({"worktree"}))
    assert busy == {"repo": [], "task": ["worktree"], "away": []}


def test_the_columns_must_be_named(mock_db):
    with pytest.raises(TypeError, match="columns"):
        sessions.list_sessions_for_cleanup(PROJECT, PROJECT)
