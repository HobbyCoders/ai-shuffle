"""A refused remote "new branch" chat never runs in another chat's checkout.

Two in-process workers: A creates a chat on B asking for a NEW branch whose
name B already has, bound to another chat with uncommitted work. B refuses the
``ensure_worktree`` op, and the turn must be refused with that error instead of
resolving to the other chat's tree.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from app.api import git_helpers, sessions_worktree
from app.api.sessions_helpers import CreateWorktreeSessionRequest
from app.core import checkout_manager, project_resolver, query_options
from app.db import database, git_ops as git_ops_db
from app.db import network as store
from app.db.base import get_db
from app.network import transport
from tests.core.helpers import git
from tests.core.network.test_runner_git_operations import (
    LEGACY_B, PROJECT_ID, _join_with_distinct_legacy_ids, _seed_project, _serve_peer,
)

BRANCH = "feat/shared-name"


@pytest.fixture
def pair(workers, monkeypatch, tmp_path):
    """A and B joined; B has a real repository where chat-1 owns ``BRANCH``."""
    a, b = _join_with_distinct_legacy_ids(workers, monkeypatch)
    a_project = _seed_project(a, tmp_path)
    b_project = _seed_project(b, tmp_path)
    repo = b_project["path"]
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Checkout Test")
    git(repo, "config", "user.email", "checkout@example.test")
    (repo / ".gitignore").write_text(".fluid/\n")
    (repo / "code.txt").write_text("main\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "main")
    git(repo, "branch", BRANCH)
    with b.active():
        database.create_profile("coder", "Coder", None, {"model": "sonnet"})
        database.create_session("chat-1", "coder", project_id=PROJECT_ID, project_v2_id=b_project["pv2"]["id"])
        database.set_session_branch("chat-1", BRANCH, b_project["pv2"]["id"])
        chat1_cwd = project_resolver.resolve_cwd(database.get_session("chat-1"))
    assert chat1_cwd and git(chat1_cwd, "branch", "--show-current") == BRANCH
    (Path(chat1_cwd) / "chat-1-draft.txt").write_text("uncommitted work of chat-1\n")
    _serve_peer(monkeypatch, b)

    # The SQLite shim returns strings; production PostgreSQL returns datetimes.
    get_session = database.get_session

    def get_session_with_dates(*args, **kwargs):
        row = get_session(*args, **kwargs)
        if row is not None:
            row = dict(row)
            for key in ("created_at", "updated_at"):
                if isinstance(row.get(key), str):
                    row[key] = datetime.fromisoformat(row[key])
        return row

    monkeypatch.setattr(database, "get_session", get_session_with_dates)
    return a, b, a_project, b_project, chat1_cwd


def create_remote_chat(a, b, a_project, *, create_new_branch, branch=BRANCH, base="main"):
    body = CreateWorktreeSessionRequest(
        project_id=PROJECT_ID, branch_name=branch, base_branch=base,
        create_new_branch=create_new_branch, target_instance_id=b.device_id,
    )
    with patch.object(sessions_worktree, "_broadcast_session_created"), a.active():
        store.touch_member(b.device_id, endpoints=["http://peer.local:8000"])
        transport.note_contact(b.device_id)
        response = asyncio.run(sessions_worktree._create_remote_branch_session(
            body, a_project["legacy"], None, a_project["pv2"], b.device_id,
        ))
    return response.session_id


def build_options(session_id):
    return query_options.build_options_from_profile(
        database.get_profile("coder"), session_id=session_id, overrides={},
    )[0]


def test_refused_new_branch_turn_is_refused_not_run_in_the_other_chats_checkout(pair):
    a, b, a_project, _, chat1_cwd = pair
    sid = create_remote_chat(a, b, a_project, create_new_branch=True)
    with b.active():
        assert asyncio.run(query_options.ensure_pending_checkout(database.get_session(sid))) is False
        op = git_ops_db.latest_session_op(LEGACY_B, "ensure_worktree", sid)
        assert op["status"] == "error"
        assert op["result"]["error"].startswith(f"Branch '{BRANCH}' already exists")
        with pytest.raises(query_options.WorktreeUnavailableError) as refused:
            options = build_options(sid)
            pytest.fail(f"turn resolved to {options.cwd} (chat-1's checkout: {chat1_cwd})")
    message = str(refused.value)
    assert f"Branch '{BRANCH}' already exists" in message
    assert "will not use another chat's checkout" in message
    assert "Start a new chat" in message
    # Every later turn is refused the same way; chat-1 itself is unaffected.
    with b.active():
        with pytest.raises(query_options.WorktreeUnavailableError):
            build_options(sid)
        assert build_options("chat-1").cwd == chat1_cwd
        # The Git panel (and its Discard) never reaches chat-1's checkout
        # either: it gets the same refusal, typed as final, not a state to wait on.
        with pytest.raises(git_helpers.SessionCheckoutUnavailable) as panel:
            git_helpers._resolve_working_dir(PROJECT_ID, session_id=sid)
        assert panel.value.status_code == 409
        assert panel.value.detail["error_code"] == git_helpers.CHECKOUT_REFUSED
        assert "Start a new chat" in panel.value.detail["error"]
        assert git_helpers._resolve_working_dir(PROJECT_ID, session_id="chat-1") == (chat1_cwd, True)
        # Changes vs base resolves only the session checkout: same refusal.
        with pytest.raises(git_helpers.SessionCheckoutUnavailable) as base:
            asyncio.run(git_helpers.get_session_review_working_dir_async(PROJECT_ID, session_id=sid))
        assert base.value.detail["error_code"] == git_helpers.CHECKOUT_REFUSED
        assert asyncio.run(git_helpers.get_session_review_working_dir_async(
            PROJECT_ID, session_id="chat-1")) == chat1_cwd


def test_choosing_the_existing_branch_still_shares_its_checkout(pair):
    a, b, a_project, _, chat1_cwd = pair
    sid = create_remote_chat(a, b, a_project, create_new_branch=False)
    with b.active():
        assert asyncio.run(query_options.ensure_pending_checkout(database.get_session(sid))) is True
        assert build_options(sid).cwd == chat1_cwd


def test_new_branch_still_being_prepared_is_refused_with_its_own_message(pair):
    a, b, a_project, _, _ = pair
    sid = create_remote_chat(a, b, a_project, create_new_branch=True)
    with b.active():
        queued = git_ops_db.latest_session_op(LEGACY_B, "ensure_worktree", sid)
        # Another executor (the git-ops loop) holds it: fresh ``running``.
        assert git_ops_db.claim_op(queued["id"], LEGACY_B) is not None
        with pytest.raises(query_options.WorktreeUnavailableError) as refused:
            build_options(sid)
        # Its Git panel waits for its own checkout, never chat-1's.
        with pytest.raises(git_helpers.SessionCheckoutUnavailable) as panel:
            git_helpers._resolve_working_dir(PROJECT_ID, session_id=sid)
        # The claim crashed (no heartbeat past the cutoff): nothing is preparing
        # it, so the panel stops saying so, and still never shows chat-1's tree.
        old = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
            seconds=git_ops_db.STALE_RUNNING_SECONDS + 60)
        with get_db() as conn:
            conn.cursor().execute("UPDATE git_ops SET updated_at = %s WHERE id = %s", (old, queued["id"]))
        with pytest.raises(git_helpers.SessionCheckoutUnavailable) as stale:
            git_helpers._resolve_working_dir(PROJECT_ID, session_id=sid)
    message = str(refused.value)
    assert "still being prepared" in message
    assert "already exists" not in message
    assert panel.value.detail["error_code"] == git_helpers.CHECKOUT_PREPARING
    assert stale.value.detail["error_code"] == git_helpers.CHECKOUT_ABSENT


def test_failed_refusal_record_outlives_op_retention_while_the_chat_exists(pair):
    a, b, a_project, _, _ = pair
    sid = create_remote_chat(a, b, a_project, create_new_branch=True)
    with b.active():
        asyncio.run(query_options.ensure_pending_checkout(database.get_session(sid)))
        op = git_ops_db.latest_session_op(LEGACY_B, "ensure_worktree", sid)
        old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        with get_db() as conn:
            conn.cursor().execute("UPDATE git_ops SET updated_at = %s WHERE id = %s", (old, op["id"]))
        git_ops_db.purge_terminal(7)
        assert git_ops_db.get_op(op["id"]) is not None
        # Periodic maintenance is the other retention entry point; same rule.
        maintenance = database.run_database_maintenance(skip_vacuum=True)
        assert maintenance["cleaned_git_ops"] == 0
        assert git_ops_db.get_op(op["id"]) is not None
        with pytest.raises(query_options.WorktreeUnavailableError):
            build_options(sid)
        # Deleting the chat releases its record to normal retention.
        database.delete_session(sid)
        git_ops_db.purge_terminal(7)
        assert git_ops_db.get_op(op["id"]) is None


def test_owner_marker_from_a_failed_attempt_does_not_admit_another_chats_checkout(pair):
    """The owner marker is written before ``git worktree add``: it proves an
    attempt, not a checkout. Only a ``done`` op admits the turn."""
    a, b, a_project, b_project, _ = pair
    branch = "feat/fresh-name"
    sid = create_remote_chat(a, b, a_project, create_new_branch=True, branch=branch, base="no-such-base")
    with b.active():
        assert asyncio.run(query_options.ensure_pending_checkout(database.get_session(sid))) is False
        assert git_ops_db.latest_session_op(LEGACY_B, "ensure_worktree", sid)["status"] == "error"
        # Another chat then takes the still-unused name locally; the marker stays.
        git(b_project["path"], "branch", branch)
        database.create_session("chat-2", "coder", project_id=PROJECT_ID, project_v2_id=b_project["pv2"]["id"])
        database.set_session_branch("chat-2", branch, b_project["pv2"]["id"])
        chat2_cwd = project_resolver.resolve_cwd(database.get_session("chat-2"))
        assert chat2_cwd
        project = project_resolver.resolve_project_v2(database.get_session(sid))
        assert checkout_manager.new_branch_owner(project, branch) == sid
        with pytest.raises(query_options.WorktreeUnavailableError) as refused:
            options = build_options(sid)
            pytest.fail(f"turn resolved to {options.cwd} (chat-2's checkout: {chat2_cwd})")
    assert "will not use another chat's checkout" in str(refused.value)


def test_early_base_fetch_runs_on_the_worker_that_will_create_the_branch(pair, tmp_path):
    from app.network import git as network_git

    a, b, a_project, b_project, _ = pair
    repo, origin = b_project["path"], tmp_path / "origin.git"
    git(tmp_path, "clone", "-q", "--bare", str(repo), str(origin))
    git(repo, "remote", "add", "origin", str(origin))

    def ask(base):
        with a.active():
            store.touch_member(b.device_id, endpoints=["http://peer.local:8000"])
            transport.note_contact(b.device_id)
            return asyncio.run(network_git.refresh_base(b.device_id, a_project["pv2"]["id"], base))

    assert ask("main") is True
    assert git(repo, "rev-parse", "origin/main") == git(origin, "rev-parse", "main")
    with b.active():
        assert git_ops_db.list_ops_for_runner(LEGACY_B, "refresh_base") == []
    # A base origin lacks, and a worker too old to know the operation: no error.
    assert ask("no-such-branch") is False
    with patch.object(network_git, "handle_op", side_effect=ValueError("Unsupported remote Git operation")):
        assert ask("main") is False
