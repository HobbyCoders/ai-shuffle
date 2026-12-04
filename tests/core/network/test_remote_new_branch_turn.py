"""A new-branch chat created on another worker, through its first turn.

Two in-process workers over the real signed control endpoint. A (the viewer)
creates a chat on B asking for a NEW branch. Before B's ``ensure_worktree``
op has run, A's Git panel asks B for that chat's status and is told the
checkout is being prepared (the UI waits instead of saying "Git unavailable").
B's turn preflight then creates the checkout, the turn resolves to it (not to
B's base checkout or another chat's), and A's next status read shows B's new
branch and the turn's edit.
"""
import asyncio
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import git as git_api
from app.api.auth import require_auth
from app.api.git_helpers import CHECKOUT_PREPARING
from app.core import query_options
from app.db import database
from app.db import git_ops as git_ops_db
from tests.core.network.test_remote_new_branch_refusal import (  # noqa: F401
    BRANCH,
    build_options,
    create_remote_chat,
    git,
    pair,
)
from tests.core.network.test_runner_git_operations import LEGACY_A, LEGACY_B

NEW_BRANCH = "feat/fresh-turn"


def _viewer_app():
    app = FastAPI()
    app.include_router(git_api.router)
    app.dependency_overrides[require_auth] = lambda: "test-token"
    return app


def viewer_git_status(a, project_v2_id, session_id):
    """A's Git panel status read for a chat B owns (forwarded over control)."""
    with a.active(), TestClient(_viewer_app()) as client:
        return client.get(f"/api/v1/projects/{project_v2_id}/git/status", params={"session_id": session_id})


def test_new_branch_checkout_is_prepared_then_the_turn_runs_in_it(pair):
    a, b, a_project, b_project, chat1_cwd = pair
    repo = b_project["path"]
    main_tip = git(repo, "rev-parse", "main")
    pv2 = a_project["pv2"]["id"]
    sid = create_remote_chat(a, b, a_project, create_new_branch=True, branch=NEW_BRANCH)
    with a.active():
        assert database.get_session(sid)["owner_device_id"] == b.device_id
    with b.active():
        op = git_ops_db.latest_session_op(LEGACY_B, "ensure_worktree", sid)
        assert op["status"] == "queued"

    # The first status read beats the checkout: B answers "being prepared".
    preparing = viewer_git_status(a, pv2, sid)
    assert preparing.status_code == 409, preparing.text
    detail = preparing.json()["detail"]
    assert detail["error_code"] == CHECKOUT_PREPARING
    assert isinstance(detail["error"], str)
    assert not git(repo, "branch", "--list", NEW_BRANCH), "a status read must not create the checkout"

    # The turn's preflight runs the queued op on B, and the turn resolves to it.
    with b.active():
        assert asyncio.run(query_options.ensure_pending_checkout(database.get_session(sid))) is True
        assert git_ops_db.latest_session_op(LEGACY_B, "ensure_worktree", sid)["status"] == "done"
        cwd = build_options(sid).cwd
    assert cwd and Path(cwd).is_dir()
    assert Path(cwd).resolve() not in {Path(repo).resolve(), Path(chat1_cwd).resolve()}
    assert git(cwd, "branch", "--show-current") == NEW_BRANCH
    assert git(cwd, "rev-parse", "HEAD") == main_tip
    # chat-1's checkout and its uncommitted work are untouched.
    assert git(chat1_cwd, "branch", "--show-current") == BRANCH
    assert (Path(chat1_cwd) / "chat-1-draft.txt").exists()
    assert not (Path(cwd) / "chat-1-draft.txt").exists()

    # The turn edits its checkout; A's next status read shows B's new branch.
    (Path(cwd) / "turn-edit.txt").write_text("written by the turn\n")
    status = viewer_git_status(a, pv2, sid)
    assert status.status_code == 200, status.text
    body = status.json()
    assert body["is_git_repo"] is True
    assert body["current_branch"] == NEW_BRANCH
    assert main_tip.startswith(body["head_commit"])
    assert body["untracked"] == ["turn-edit.txt"]
    assert body["is_clean"] is False
    # The viewer never queued or resolved a checkout of its own.
    with a.active():
        assert git_ops_db.list_queued_for_runner(LEGACY_A) == []
    assert not (Path(a_project["path"]) / ".fluid").exists()
