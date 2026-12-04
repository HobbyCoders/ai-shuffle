"""A new-branch chat created on another worker, through its first turn.

Two in-process workers over the real signed control endpoint. A (the viewer)
creates a chat on B asking for a NEW branch. Before B's ``ensure_worktree``
op has run, A's Git panel asks B for that chat's status and is told the
checkout is being prepared (the UI waits instead of saying "Git unavailable").
B then runs the chat's first turn through the real pump: the turn prepares the
checkout (the async preflight claims and runs the queued op, or waits for
another claimer; the options build claims it as a fallback), starts its
provider in that checkout (not in B's base checkout or another chat's), and
the stubbed provider edits the cwd it was started with.
A's next status read shows B's new branch and the turn's edit.
"""
import asyncio
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import git as git_api
from app.api.auth import require_auth
from app.core.provider import session_admission
from app.db import database
from app.db import git_ops as git_ops_db
from tests.core.network.test_remote_new_branch_refusal import (  # noqa: F401
    BRANCH,
    create_remote_chat,
    git,
    pair,
)
from tests.core.network.test_runner_git_operations import LEGACY_A, LEGACY_B
from tests.core.query_engine_flow_harness import (
    RecordingPool,
    fake_sync_engine,
    fresh_adapter,
)
from tests.core.test_query_background_recording import _result_message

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


def run_first_turn(session_id):
    """B's first chat turn through the real pump (``_stream_to_websocket_impl``).

    The pool is empty, so the turn starts a new provider client the way a
    fresh chat does. Only the provider itself is stubbed: the adapter
    ``make_adapter()`` returns records the options it was started with, and
    its query writes ``turn-edit.txt`` into that cwd.
    """
    from app.core import query_engine as qe

    seen = {"cwd": None, "prompt": None}
    adapter = fresh_adapter([_result_message()])

    async def connect(options):
        seen["cwd"] = str(options.cwd)

    async def send_query(prompt, *args, **kwargs):
        seen["prompt"] = prompt
        (Path(seen["cwd"]) / "turn-edit.txt").write_text("written by the turn\n")

    adapter.connect_with_sdk_options = AsyncMock(side_effect=connect)
    adapter.send_query = AsyncMock(side_effect=send_query)
    pool = RecordingPool()

    async def drive():
        return [event async for event in qe._stream_to_websocket_impl(
            "Start on the new branch.", session_id, "coder")]

    with ExitStack() as stack:
        enter = stack.enter_context
        enter(patch("app.core.provider.factory.make_adapter", return_value=adapter))
        enter(patch.object(session_admission, "get_session_pool", return_value=pool))
        enter(patch.object(qe, "get_session_pool", return_value=pool))
        enter(patch.object(qe, "is_subprocess_alive", return_value=True))
        enter(patch.object(qe, "mark_subprocess_oom_killable", new=MagicMock()))
        enter(patch.object(qe, "_persist_turn_results", new=AsyncMock()))
        enter(patch.object(qe, "push_memory", new=AsyncMock()))
        enter(patch.object(qe, "reconcile_memory", new=AsyncMock()))
        enter(patch.object(qe, "schedule_context_usage_capture", new=MagicMock()))
        enter(patch.object(qe, "capture_usage_identity", new=AsyncMock(return_value="settle-key")))
        enter(patch.object(qe, "sync_engine", new=fake_sync_engine()))
        enter(patch("app.core.hook_service.attach_hooks_to_options", new=MagicMock()))
        enter(patch("app.core.turn_recorder._notify_run_change", new=MagicMock()))
        events = asyncio.run(drive())
    return {"events": events, **seen}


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
    assert detail["error_code"] == "checkout_preparing"
    assert isinstance(detail["error"], str)
    assert not git(repo, "branch", "--list", NEW_BRANCH), "a status read must not create the checkout"

    # B runs the chat's first turn through the real pump: the turn prepares
    # the checkout and starts its (stubbed) provider there, which writes into
    # the cwd it was started with.
    with b.active():
        turn = run_first_turn(sid)
        assert git_ops_db.latest_session_op(LEGACY_B, "ensure_worktree", sid)["status"] == "done"
    assert [e["type"] for e in turn["events"] if e["type"] in ("done", "error")] == ["done"], turn["events"]
    cwd = turn["cwd"]
    assert turn["prompt"] == "Start on the new branch."
    assert cwd and Path(cwd).is_dir()
    assert Path(cwd).resolve() not in {Path(repo).resolve(), Path(chat1_cwd).resolve()}
    assert git(cwd, "branch", "--show-current") == NEW_BRANCH
    assert git(cwd, "rev-parse", "HEAD") == main_tip
    assert (Path(cwd) / "turn-edit.txt").read_text() == "written by the turn\n"
    # chat-1's checkout and its uncommitted work are untouched.
    assert git(chat1_cwd, "branch", "--show-current") == BRANCH
    assert (Path(chat1_cwd) / "chat-1-draft.txt").exists()
    assert not (Path(cwd) / "chat-1-draft.txt").exists()

    # A's next status read shows B's new branch and the turn's edit.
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


def test_viewer_never_sees_another_chats_checkout_for_a_failed_new_branch(pair):
    """A new-branch chat on B whose name chat-1 already holds there: A's Git
    panel must never be answered with chat-1's checkout, neither while B's op
    is queued nor after B refuses it."""
    import asyncio

    from app.core import query_options

    a, b, a_project, _, chat1_cwd = pair
    pv2 = a_project["pv2"]["id"]
    sid = create_remote_chat(a, b, a_project, create_new_branch=True)

    def assert_not_chat1(response, code):
        body = response.json()
        assert response.status_code == 409, f"viewer got chat-1's checkout ({chat1_cwd}): {body}"
        assert body["detail"]["error_code"] == code, body

    assert_not_chat1(viewer_git_status(a, pv2, sid), "checkout_preparing")
    with b.active():
        assert asyncio.run(query_options.ensure_pending_checkout(database.get_session(sid))) is False
        assert git_ops_db.latest_session_op(LEGACY_B, "ensure_worktree", sid)["status"] == "error"
    refused = viewer_git_status(a, pv2, sid)
    assert_not_chat1(refused, "checkout_refused")
    detail = refused.json()["detail"]
    assert "will not use another chat's checkout" in detail["error"]
    # The refusal names the worker that refused, never "this device" for A's user.
    assert detail["worker_name"], detail
    assert "on this device" not in detail["error"]
    # Changes vs base (list and one file's diff) gets the same refusal, not chat-1's work.
    with a.active(), TestClient(_viewer_app()) as client:
        base_files = client.get(f"/api/v1/projects/{pv2}/git/changed-files",
                                params={"session_id": sid, "scope": "base"})
        base_diff = client.post(f"/api/v1/projects/{pv2}/git/file-diff", params={"session_id": sid},
                                json={"file_path": "code.txt", "scope": "base"},
                                headers={"Origin": "http://testserver"})
    assert_not_chat1(base_files, "checkout_refused")
    assert_not_chat1(base_diff, "checkout_refused")
