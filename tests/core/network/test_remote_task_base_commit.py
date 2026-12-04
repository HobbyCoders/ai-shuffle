"""An explicit Task ``base_commit`` aimed at another worker.

``base_commit`` (typically a pull-request head pushed from a third machine) is
fetched and checked out only for a local Task checkout; that path is covered in
``tests/core/test_worker_base_fetch.py``. The remote start does not carry a
base, so a remote Task given one must be refused by name before anything is
published or started. Otherwise the child would silently run on the parent's
base instead of the commit that was asked for.

Two in-process workers over the real signed control endpoint; Git moves
through a local bare origin; no provider runs.
"""
import asyncio
import subprocess

from app.core import task_dispatch
from app.db import database, mobile_tool_identity, remote_tasks
from app.db.base import get_db
from app.network import runners
from tests.core.network.test_remote_task_commits import (  # noqa: F401
    clone,
    commit,
    git,
    no_credential_prompts,
    world,
)
from tests.core.network.test_remote_task_control import kicks  # noqa: F401


def has_object(path, sha):
    return subprocess.run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=path,
                          capture_output=True, check=False).returncode == 0


def test_a_remote_task_with_a_base_commit_is_refused_before_anything_starts(world, monkeypatch, tmp_path):
    # A pull-request head pushed from a third machine: on origin, fetched by neither worker.
    elsewhere = clone(world.origin, tmp_path / "elsewhere")
    pr_head = commit(elsewhere, "pr.txt", "the pull request\n")
    git(elsewhere, "push", "origin", "HEAD:refs/heads/pr-head")
    assert not has_object(world.parent, pr_head) and not has_object(world.target, pr_head)

    for worker in (world.a, world.b):
        with worker.active():
            mobile_tool_identity.init_schema()
            database.create_profile("code-helper", "Code helper", None,
                                    {"provider_models": {"__native__": "sonnet"}})
    monkeypatch.setattr(task_dispatch, "_credential_gap", lambda _: None)
    monkeypatch.setattr(runners, "resolve_worker", lambda *a, **kw: {
        "device_id": world.a.device_id, "device_name": "Target", "is_self": False,
        "online": True, "capabilities": {"remote_task": 7}})
    origin_heads = git(world.parent, "ls-remote", "--heads", "origin")

    with world.b.active():
        result = asyncio.run(task_dispatch.dispatch_task_tool({
            "agent": "code-helper", "prompt": "Review the pull request.", "project": world.project_id,
            "worker": "Target", "base_commit": pr_head, "mode": "background"}, caller_session_id="caller"))
        assert result == {"ok": False, "error": "base_commit is supported only for local Task checkouts."}
        assert remote_tasks.tracked_dispatches() == []

    # Nothing was published, fetched or started anywhere.
    assert git(world.parent, "ls-remote", "--heads", "origin") == origin_heads
    assert not has_object(world.parent, pr_head) and not has_object(world.target, pr_head)
    assert git(world.target, "worktree", "list", "--porcelain").count("worktree ") == 1
    with world.a.active(), get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM sessions WHERE is_worker=TRUE")
        assert cursor.fetchall() == []
        assert remote_tasks.running_children() == []
