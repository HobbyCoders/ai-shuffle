"""An HTTP 5xx on ``task-start`` for a Task that published a branch.

Two in-process workers over the real signed control endpoint; Git moves
through a local bare origin. The parent worker publishes the child's
``chore/task-<id>`` branch, then the target's answer is lost behind a 502
(a proxy in front of it). The record and report side of this is covered in
``test_remote_task_tracking.py``; here the published branch is real:

* the child started: the branch stays on origin while the child runs in it,
  and its commits still come back with the report;
* the child never started: the poll closes it and the untouched branch is
  removed from origin, with nothing left on the target.
"""
import asyncio

from app.core import remote_task
from app.core.task_registry import task_registry
from app.db import database, remote_tasks
from tests.core.network.test_remote_task_commits import (  # noqa: F401
    commit,
    git,
    local_tip,
    no_credential_prompts,
    remote_tip,
    world,
)
from tests.core.network.test_remote_task_control import dispatch, kicks, wakes  # noqa: F401
from tests.core.network.test_remote_task_tracking import (
    answer_start_with_502,
    assert_unconfirmed_receipt,
)


def start_behind_502(world, *, after_start):
    sent = answer_start_with_502(world.router, world.monkeypatch, after_start=after_start)
    with world.b.active():
        result = dispatch(world.a, world.b, caller_row=database.get_session("caller"))
    assert_unconfirmed_receipt(result)
    assert len(sent) == 1
    child = result["worker_session_id"]
    return child, f"chore/task-{child}"


def test_a_5xx_after_the_child_started_keeps_its_branch_and_brings_its_commits_back(world, monkeypatch):
    world.monkeypatch = monkeypatch
    base = git(world.parent, "rev-parse", "HEAD")
    child, branch = start_behind_502(world, after_start=True)
    # The start is unconfirmed, so nothing was released: the branch the child
    # runs in is still on origin, and the child's checkout is on it.
    assert remote_tip(world.parent, branch) == base
    path = world.child_path(child)
    assert git(path, "branch", "--show-current") == branch
    assert git(path, "rev-parse", "HEAD") == base
    with world.b.active():
        assert remote_tasks.get_dispatch(child)["unconfirmed_start_at"]
        # The poll asks by id and confirms it; the branch stays.
        assert asyncio.run(remote_task.check_targets()) == 0
        assert remote_tasks.get_dispatch(child)["unconfirmed_start_at"] is None
        assert wakes() == []
    assert remote_tip(world.parent, branch) == base

    head = commit(path, "fix.txt", "the fix\n")
    world.deliver(child, text="Fixed it.")
    assert remote_tip(world.parent, branch) == head
    assert local_tip(world.parent, branch) == head
    prompt = world.wake()
    assert "Fixed it." in prompt
    assert f"Git: 1 commit on {branch} (head {head[:12]})" in prompt
    with world.b.active():
        assert task_registry.get_task("caller", child)["status"] == "completed"
        assert asyncio.run(remote_task.check_targets()) == 0
        assert len(wakes()) == 1


def test_a_5xx_where_the_child_never_started_removes_its_untouched_branch(world, monkeypatch):
    world.monkeypatch = monkeypatch
    base = git(world.parent, "rev-parse", "HEAD")
    child, branch = start_behind_502(world, after_start=False)
    # Kept while the start is unconfirmed: the child might be running in it.
    assert remote_tip(world.parent, branch) == base
    with world.b.active():
        assert asyncio.run(remote_task.check_targets()) == 0
        assert remote_tasks.get_dispatch(child)["completion_id"] == remote_tasks.NEVER_STARTED_COMPLETION
        [wake] = wakes()
        assert "never started this subagent" in wake["prompt"]
        assert task_registry.get_task("caller", child)["status"] == "error"
    # Never started: the untouched branch is gone from origin, nothing was
    # fetched here, and the target has no child, checkout or branch.
    assert remote_tip(world.parent, branch) is None
    assert local_tip(world.parent, branch) is None
    assert local_tip(world.target, branch) is None
    with world.a.active():
        assert remote_tasks.get_child(child) is None
        assert database.get_session(child) is None
    with world.b.active():
        assert asyncio.run(remote_task.check_targets()) == 0
        assert len(wakes()) == 1
