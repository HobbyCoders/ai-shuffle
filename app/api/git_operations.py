"""
Composite git-operation orchestrator.

Runs the multi-step "Finish" and "Ship It" git flows server-side so the
frontend fires a single request and polls one operation for step-by-step
progress instead of chaining half a dozen individual git/gh calls (which
strands the flow if the tab closes mid-way and races the git index).

Two flows:

* **Finish** — merge the reviewed PR for the current branch *as-is*. Aborts
  (400) on a dirty tree: the user must commit or discard first (the UI should
  prevent this; the server is the backstop). Steps: guard -> push -> merge ->
  optional cleanup.
* **Ship It** — take everything and ship it. Commits the current changes with
  an AI-generated message (when the tree is dirty), then push -> create PR
  (AI title/description) -> merge -> optional cleanup.

Operations run as in-memory asyncio background tasks tracked in a per-process
registry (one active op per project). No HTTP self-calls: the flows drive
``git_service`` / ``github_service`` / ``worktree_manager`` and the shared
generator helpers in ``git_ai`` directly.
"""

import asyncio
import hashlib
import logging
import os
import stat
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Depends, Request, status
from pydantic import BaseModel, Field

from app.core.git_branch_ops import _UNKNOWN as _HEAD_UNKNOWN, _head_branch_from_files, git_dirs
from app.core.git_service import git_service
from app.core.github_service import (
    GitHubCliError,
    TTLCache,
    github_service,
)
from app.core.worktree_manager import worktree_manager
from app.api.git_owner import session_git_action
from app.api.auth import require_auth
from app.api.common import check_project_access
from app.api.git_helpers import (
    run_git,
    shared_git_read,
    get_working_dir_async,
    stage_and_commit,
)
from app.api.schemas.git import PrStateResponse
from app.api.git_ai import (
    generate_commit_message_for_dir,
    generate_pr_description_for_dir,
)
from app.core.session_pr_state import (
    find_pull_for_checkout_fallback,
    invalidate_checkout_pr_fallback_cache,
    persist_pr_state,
    schedule_session_pr_reconcile,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/projects/{project_id}/git", tags=["Git Operations"])


# =============================================================================
# Request / Response schemas
# =============================================================================

class FinishRequest(BaseModel):
    """Body for the Finish flow (merge the reviewed PR as-is)."""
    merge_method: str = Field(default="squash", pattern="^(merge|squash|rebase)$")
    cleanup: bool = Field(default=False, description="Remove the worktree / delete the local branch after merge")
    worktree_id: Optional[str] = Field(
        default=None, description="Worktree to operate in (defaults to the main project checkout)"
    )
    session_id: Optional[str] = Field(
        default=None, description="Requesting session, excluded from the project-mode cleanup guard"
    )


class ShipRequest(BaseModel):
    """Body for the Ship It flow (commit everything, open + merge a PR)."""
    generation_model: Optional[str] = Field(default=None, description="Per-request model for commit and PR generation; omitted uses Settings")
    include_unstaged: bool = Field(default=True, description="Stage all changes before committing")
    merge_method: str = Field(default="squash", pattern="^(merge|squash|rebase)$")
    base_branch: Optional[str] = Field(default=None, description="PR base (defaults to the repo default branch)")
    draft: bool = Field(default=False, description="Open the pull request as a draft")
    cleanup: bool = Field(default=False, description="Remove the worktree / delete the local branch after merge")
    worktree_id: Optional[str] = Field(
        default=None, description="Worktree to operate in (defaults to the main project checkout)"
    )
    session_id: Optional[str] = Field(
        default=None, description="Requesting session, excluded from the project-mode cleanup guard"
    )


# =============================================================================
# In-memory operation registry
# =============================================================================

_OP_TTL_SECONDS = 600.0  # 10 minutes

# How long worktree cleanup waits for the sessions it stopped to go idle before
# it gives up and keeps the checkout.
_CLEANUP_STOP_TIMEOUT_SECONDS = 10.0
_CLEANUP_STOP_POLL_SECONDS = 0.25

STEP_PENDING = "pending"
STEP_RUNNING = "running"
STEP_DONE = "done"
STEP_ERROR = "error"
STEP_WARNING = "warning"
STEP_SKIPPED = "skipped"


@dataclass
class Operation:
    """A running composite git operation tracked in the registry."""
    project_id: str
    kind: str  # "finish" | "ship"
    steps: List[Dict[str, Any]]
    session_id: Optional[str] = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    status: str = "running"  # running | done | error
    result: Dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.monotonic)
    # The background asyncio.Task driving this operation. Stored so a reference
    # is retained for the task's lifetime (asyncio only holds a weak reference,
    # so an un-referenced task can be garbage-collected mid-flight).
    task: Optional["asyncio.Task"] = field(default=None, repr=False)
    # The forge service for this checkout's origin (GitLab when its connected
    # server owns the remote); None means GitHub.
    forge: Any = field(default=None, repr=False)

    @property
    def forge_service(self) -> Any:
        return self.forge if self.forge is not None else github_service

    def set_step(
        self,
        step_id: str,
        step_status: str,
        error: Optional[str] = None,
        detail: Optional[str] = None,
    ) -> None:
        for s in self.steps:
            if s["id"] == step_id:
                s["status"] = step_status
                if error is not None:
                    s["error"] = error
                if detail is not None:
                    s["detail"] = detail
                return

    def snapshot(self) -> Dict[str, Any]:
        steps = []
        for s in self.steps:
            entry = {"id": s["id"], "label": s["label"], "status": s["status"]}
            if s.get("error"):
                entry["error"] = s["error"]
            if s.get("detail"):
                entry["detail"] = s["detail"]
            steps.append(entry)
        return {
            "operation_id": self.id,
            "status": self.status,
            "steps": steps,
            "result": self.result or None,
        }


_operations: Dict[str, Operation] = {}


def _sweep_expired(now: Optional[float] = None) -> None:
    """Drop finished operations older than the TTL. Running ops are kept."""
    now = time.monotonic() if now is None else now
    stale = [
        op_id
        for op_id, op in _operations.items()
        if op.status in ("done", "error") and (now - op.created_at) > _OP_TTL_SECONDS
    ]
    for op_id in stale:
        op = _operations.pop(op_id, None)
        # Terminal ops only: their driving task should already be finished, but
        # cancel defensively to release any lingering reference. A *running*
        # op is never swept, so its task is never cancelled here.
        if op is not None and op.task is not None and not op.task.done():
            op.task.cancel()


def _has_active_op(project_id: str) -> bool:
    return any(
        op.project_id == project_id and op.status == "running"
        for op in _operations.values()
    )


def _register(op: Operation) -> None:
    _operations[op.id] = op


def _step(step_id: str, label: str) -> Dict[str, Any]:
    return {"id": step_id, "label": label, "status": STEP_PENDING}


# =============================================================================
# Shared helpers
# =============================================================================

def _is_already_merged(error: Optional[str]) -> bool:
    """gh reports an already-merged PR as an error — treat it as success."""
    if not error:
        return False
    low = error.lower()
    return "already merged" in low or "already been merged" in low


def _find_open_pr_for_branch(repo: str, branch: str, service: Any = None):
    """Return the open PullRequest whose head is *branch*, else None.

    Blocking (spawns ``gh pr list``) — always call through ``asyncio.to_thread``.

    ``None`` means "GitHub answered, and no open PR has this head". A failure to
    ask GitHub at all raises :class:`GitHubCliError` instead of degrading to
    ``None``: the two are different facts and the caller must not cache the
    second as the first.
    """
    pulls = (service or github_service).list_pulls(repo, state="open", head=branch, limit=1)
    for pr in pulls:
        if pr.head_branch == branch:
            return pr
    return None


def _gh_unavailable_error(branch: str, exc: Exception) -> HTTPException:
    """502 for "we could not ask GitHub" — distinct from "there is no PR"."""
    stderr = getattr(exc, "stderr", "") or str(exc)
    logger.warning("PR lookup for branch %s failed: %s", branch, exc)
    return HTTPException(
        status.HTTP_502_BAD_GATEWAY,
        detail=(
            f"Could not determine the pull-request state for branch '{branch}' — "
            f"GitHub is unreachable: {stderr}"
        ),
    )


def _session_is_busy(session_id: Optional[str]) -> bool:
    """True if *session_id* is mid-turn OR has live background work.

    A parked session with a running sub-agent, backgrounded shell or Monitor counts
    as busy — the cleanup step must not yank its worktree/branch out from under
    that work, even though the session itself is not actively streaming.

    Streaming is checked against the durable ``runs`` table (v2 core): a
    lease-valid active run means a turn is in flight — durable across restarts
    and shared across installs, unlike the retired in-memory maps.
    """
    if not session_id:
        return False
    from app.core import streaming_status
    from app.core.task_registry import task_registry

    try:
        if streaming_status.has_active_run(session_id):
            return True
    except Exception:
        logger.exception("liveness: has_active_run failed for %s", session_id)
    try:
        if (task_registry.has_active_background_work(session_id)
                or task_registry.has_running_monitor_shell(session_id)):
            return True
    except Exception:
        logger.exception("liveness: has_active_background_work failed for %s", session_id)
    return False


def _worktree_busy_session_ids(worktree_id: str) -> Optional[List[str]]:
    """Busy sessions bound to the worktree, the requesting one included.

    ``None`` when the lookup failed: an unknown session set is not evidence
    that removal is safe.
    """
    from app.db import database

    try:
        sessions = database.get_sessions_for_worktree(worktree_id)
    except Exception:
        logger.exception("Failed to look up sessions for worktree %s", worktree_id)
        return None

    return [s["id"] for s in sessions if s.get("id") and _session_is_busy(s["id"])]


def _project_has_other_active_session(project_id: str, exclude_session_id: Optional[str]) -> bool:
    """True if a session other than *exclude_session_id* in this project is busy.

    Project-mode cleanup checks out the default branch and deletes the feature
    branch in the shared main checkout, so it must not run while another of the
    project's sessions is mid-turn or holds live background work.
    """
    from app.db import database

    try:
        # Safety sweep, not a UI list — a list-hidden (voice command) session
        # can be busy too, so it must be seen here.
        sessions = database.get_sessions(project_id=project_id, limit=500, include_hidden=True)
    except Exception:
        logger.exception("Failed to look up sessions for project %s", project_id)
        return False

    for s in sessions:
        sid = s.get("id") if isinstance(s, dict) else getattr(s, "id", None)
        if sid and sid != exclude_session_id and _session_is_busy(sid):
            return True
    return False


def _checkout_busy_session_ids(project_id: str, working_dir: str) -> Optional[List[str]]:
    """Busy sessions working in the linked checkout, the requesting one included.

    Resolve each busy session using the same cwd authority as git actions, so
    unrelated branches of the project are left alone. ``None`` when the lookup
    fails, a busy session's cwd is unknown, or it works in another checkout
    inside this one: that is not evidence that deletion is safe, and the
    session may be unrelated work that must not be stopped.
    """
    from app.core.project_resolver import CWD_COLUMNS, refused_checkout_path, resolve_existing_cwd
    from app.db.checkouts import get_checkouts_by_path
    from app.db.sessions import list_sessions_for_cleanup
    from app.db import database

    busy: List[str] = []
    try:
        # Every identity of the folder: a late-linked project's chats may be
        # on its placeholder or its remote identity (#802).
        sessions = list_sessions_for_cleanup(
            project_id, [row["project_id"] for row in get_checkouts_by_path(working_dir)],
            columns=("id", *CWD_COLUMNS),
        )
        target = Path(working_dir).resolve()
        for session in sessions:
            sid = session.get("id")
            if not sid or not _session_is_busy(sid):
                continue
            if session.get("worktree_id"):
                from app.core.project_utils import get_worktree_working_dir

                worktree = database.get_worktree(session["worktree_id"])
                cwd = get_worktree_working_dir(worktree) if worktree else None
            else:
                cwd = resolve_existing_cwd(session)
                if not cwd:
                    # Off its branch in a known folder outside this one:
                    # unrelated (#2409). Otherwise keep the checkout rather
                    # than stop its work.
                    refused = refused_checkout_path(session)
                    if refused and not Path(refused).resolve().is_relative_to(target):
                        continue
            if not cwd:
                return None
            folder = Path(cwd).resolve()
            if folder == target:
                busy.append(sid)
            elif folder.is_relative_to(target):
                return None
    except Exception:
        logger.exception("Failed to check active sessions for checkout %s", working_dir)
        return None
    return busy


def _cleanup_target(working_dir: str, worktree_id: Optional[str]) -> Optional[str]:
    """The one directory a worktree cleanup checks and removes, else ``None``.

    A request can carry a legacy ID its session kept from another worker, and
    Git actions then ignore that row (``git_helpers._resolve_working_dir``). It
    must never decide which folder goes: only the merged checkout may.
    """
    if not worktree_id:
        return working_dir
    from app.core.project_utils import get_worktree_working_dir
    from app.db import database

    worktree = database.get_worktree(worktree_id)
    target = get_worktree_working_dir(worktree) if worktree else None
    return target if target and Path(target).resolve() == Path(working_dir).resolve() else None


def _cleanup_busy_session_ids(
    project_id: str, target: str, worktree_id: Optional[str],
) -> Optional[List[str]]:
    """Busy sessions using *target*, plus those bound to its legacy row."""
    busy = _checkout_busy_session_ids(project_id, target)
    if busy is None or not worktree_id:
        return busy
    bound = _worktree_busy_session_ids(worktree_id)
    return None if bound is None else list(dict.fromkeys([*bound, *busy]))


async def _stop_session_for_cleanup(session_id: str) -> None:
    """Stop *session_id* the way the Stop button does.

    The same two calls as ``ChatWebSocketHandler.handle_stop``: the durable
    running -> interrupting flip (which signals the live runtime), then the
    user-stop sweep that latches the session, aborts queued turns and kills its
    sub-agents, workers and Monitor shells. It runs even with no live turn, so a
    parked session's background work stops too. Shells ignore
    STOP_KEEPS_MONITOR_SHELLS here: their cwd is the checkout being removed.
    """
    from app.core import turn_manager
    from app.core.query_session_lifecycle import stop_all_background_tasks

    await turn_manager.interrupt_async(session_id, "stop", stop_background=True)
    await stop_all_background_tasks(
        session_id, user_stop=True, respect_shell_preference=False,
    )


async def _stop_sessions_for_cleanup(session_ids: List[str]) -> List[str]:
    """Stop each session, then wait (bounded) for all of them to go idle.

    Returns the sessions still busy at the deadline. Cleanup must not remove a
    checkout while any of them is left, whether its stop raised or timed out.
    """
    if not session_ids:
        return []
    from app.core import session_runtime

    for sid in session_ids:
        try:
            await _stop_session_for_cleanup(sid)
        except Exception:
            # The busy re-check below decides whether removal is still safe.
            logger.warning("cleanup: stopping session %s failed", sid, exc_info=True)

    loop = asyncio.get_running_loop()
    deadline = loop.time() + _CLEANUP_STOP_TIMEOUT_SECONDS
    # A local execution releases its run lease in its finally block, so wait on
    # the task itself. asyncio.wait never cancels it on timeout.
    targets = set(session_ids)
    executions = [
        task for task, sid in session_runtime.active_executions().items()
        if sid in targets and task is not asyncio.current_task()
    ]
    if executions:
        await asyncio.wait(executions, timeout=_CLEANUP_STOP_TIMEOUT_SECONDS)
    pending = list(session_ids)
    while True:
        pending = [sid for sid in pending if await asyncio.to_thread(_session_is_busy, sid)]
        if not pending or loop.time() >= deadline:
            return pending
        await asyncio.sleep(_CLEANUP_STOP_POLL_SECONDS)


def _count_sessions(n: int) -> str:
    return f"{n} session" if n == 1 else f"{n} sessions"


def _is_linked_worktree(path: str) -> bool:
    """True when ``path`` is a git-linked worktree (``.git`` is a file)."""
    try:
        return Path(path).joinpath(".git").is_file()
    except OSError:
        return False


def _main_dir_for_linked_worktree(working_dir: str) -> Optional[str]:
    """Resolve the main repository directory from a linked worktree's ``.git`` file.

    The file is ``gitdir: <main>/.git/worktrees/<name>``. Walking three parents
    off that gitdir yields ``<main>``. Returns None when the file is missing or
    not in that shape — callers must not guess.
    """
    git_file = Path(working_dir) / ".git"
    try:
        if not git_file.is_file():
            return None
        text = git_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text:
        return None
    first = text.splitlines()[0].strip()
    if not first.lower().startswith("gitdir:"):
        return None
    gitdir = first.split(":", 1)[1].strip()
    if not gitdir:
        return None
    gitdir_path = Path(gitdir)
    if not gitdir_path.is_absolute():
        gitdir_path = Path(working_dir) / gitdir_path
    if gitdir_path.parent.name != "worktrees":
        return None
    return str(gitdir_path.parent.parent.parent)


async def _release_session_cwd(session_id: Optional[str]) -> bool:
    """Settle the requesting turn before releasing its engine and checkout."""
    if not session_id:
        return True
    try:
        from app.core import session_runtime
        from app.core.session_pool import get_session_pool
        from app.db import turns

        runtime = session_runtime.get_live_runtime(session_id)
        executions = [
            task for task, sid in session_runtime.active_executions().items()
            if sid == session_id
        ]
        if runtime is not None:
            # Fail closed if cleanup was called by the execution it would wait on.
            if asyncio.current_task() in executions:
                return False
            await asyncio.to_thread(
                turns.interrupt_turn, session_id, "stop", turn_id=runtime.turn_id,
            )
            await asyncio.wait_for(
                runtime.interrupt("stop", escalation_timeout=1.0, source="checkout_cleanup"), 10)
        if executions:
            await asyncio.wait_for(
                asyncio.shield(asyncio.gather(*executions, return_exceptions=True)), 10,
            )
        logger.info("cleanup: releasing settled session %s", session_id)
        await get_session_pool().remove(session_id)
    except Exception:
        logger.warning("cleanup: session %s did not release; retaining checkout", session_id, exc_info=True)
        return False
    try:
        from app.core import browser_runtime
        from app.mcp.builtin_tools import stop_session_background_shells

        # The browser actor belongs to the app, not the engine pool. Its MCP
        # subprocess retains the session cwd even after the engine disconnects.
        await browser_runtime.close_session(session_id)
        await stop_session_background_shells(session_id, require_stopped=True)
    except Exception:
        logger.warning("cleanup: browser or shell did not stop for %s", session_id, exc_info=True)
        return False
    return True


async def _release_idle_session_cwd(session_id: str) -> bool:
    """Reclaim must never interrupt a turn or force-stop background work."""
    from app.core import browser_runtime, session_runtime
    from app.core.git_activity import active_git_sessions
    from app.core.session_pool import get_session_pool

    def busy():
        return bool(active_git_sessions([{"id": session_id}]))

    def executing():
        return (session_runtime.get_live_runtime(session_id) is not None
                or session_id in session_runtime.active_executions().values())

    if await asyncio.to_thread(busy) or executing():
        return False
    await get_session_pool().remove(session_id, preserve_session=True)
    if await asyncio.to_thread(busy) or executing():
        return False
    await browser_runtime.close_session(session_id)
    # In particular, do NOT call stop_session_background_shells here: a Monitor
    # can begin after a liveness check, and it must survive even if cleanup keeps.
    return True


async def _release_checkout_sessions(
    project_id: str, working_dir: str, session_id: Optional[str], *, idle_only: bool = False,
) -> bool:
    """Release every local engine using this directory, including idle siblings."""
    from app.core.project_resolver import CWD_COLUMNS, resolve_existing_cwd
    from app.core.session_pool import get_session_pool
    from app.db import database
    from app.db.checkouts import get_checkouts_by_path
    from app.db.sessions import list_sessions_for_cleanup

    target = Path(working_dir).resolve()

    def inside(cwd):
        return bool(cwd) and Path(cwd).resolve().is_relative_to(target)

    def persisted_users():
        result = set()
        for session in list_sessions_for_cleanup(
            project_id, [row["project_id"] for row in get_checkouts_by_path(working_dir)],
            columns=("id", *CWD_COLUMNS),
        ):
            if session.get("worktree_id"):
                from app.core.project_utils import get_worktree_working_dir

                worktree = database.get_worktree(session["worktree_id"])
                cwd = get_worktree_working_dir(worktree) if worktree else None
            else:
                cwd = resolve_existing_cwd(session)
            if inside(cwd):
                result.add(session["id"])
        return result

    try:
        session_ids = await asyncio.to_thread(persisted_users)
        # Runtime cwd wins over a moved/deleted session row. Include nested cwd
        # paths: a shell or engine need not sit at the checkout root to lock it.
        for sid, state in get_session_pool().items():
            if inside(getattr(state.connect_options, "cwd", None)):
                session_ids.add(sid)
        if session_id:
            session_ids.add(session_id)
        # Recheck before closing anything. The stop pass already ran, so a busy
        # sibling here started new work since; do not pull the checkout from it.
        if any(sid != session_id and _session_is_busy(sid) for sid in session_ids):
            return False
        if idle_only:
            from app.core.git_activity import active_git_sessions

            if await asyncio.to_thread(active_git_sessions, [{"id": sid} for sid in session_ids]):
                return False
        for sid in sorted(session_ids):
            release = _release_idle_session_cwd if idle_only else _release_session_cwd
            if not await release(sid):
                return False
        return True
    except Exception:
        logger.warning("cleanup: could not release checkout users at %s", working_dir, exc_info=True)
        return False


async def _cleanup_linked_worktree(
    op: Operation,
    working_dir: str,
    feature_branch: str,
    default_branch: str,
    session_id: Optional[str],
) -> bool:
    """Remove a v2/linked branch checkout after merge.

    These directories are git worktrees of the feature branch. Checking out
    ``default_branch`` inside them fails because that branch is already held
    by the main checkout — the right cleanup is ``git worktree remove``.
    """
    main_dir = _main_dir_for_linked_worktree(working_dir)
    if not main_dir:
        logger.warning("Could not resolve main repo for linked worktree %s", working_dir)
        return False

    # The operation's route may use a legacy project id, while checkouts are
    # keyed by project_v2_id. Resolve the folder's local rows before deletion:
    # one, or one per identity of a project linked late (#802).
    checkout_project_ids = [op.project_id]
    # Record the tip before the worktree (and then the branch) go away so the
    # next send can restore the branch and rematerialize the checkout.
    try:
        from app.db import checkouts as checkouts_db
        from app.db.async_database import run_sync

        rows = await run_sync(checkouts_db.get_checkouts_by_path, working_dir)
        if rows:
            checkout_project_ids = [row["project_id"] for row in rows]
        rev = git_service._run_git(working_dir, ["rev-parse", "HEAD"], timeout=10)
        if rev.returncode == 0 and (rev.stdout or "").strip():
            for checkout_project_id in checkout_project_ids:
                await run_sync(
                    checkouts_db.set_head_sha_for_path,
                    working_dir, rev.stdout.strip(), project_id=checkout_project_id,
                )
    except Exception:
        logger.debug("cleanup: could not stamp head_sha for %s", working_dir, exc_info=True)

    if not await _release_checkout_sessions(op.project_id, working_dir, session_id):
        return False

    ok = await run_git(git_service.remove_worktree, main_dir, working_dir, True)
    if not ok:
        return False

    if feature_branch != default_branch:
        await run_git(git_service.delete_branch, main_dir, feature_branch, True)

    try:
        from app.db.checkouts import archive_checkout_by_path
        from app.db.async_database import run_sync

        for checkout_project_id in checkout_project_ids:
            await run_sync(archive_checkout_by_path, checkout_project_id, working_dir)
    except Exception:
        logger.debug("Could not archive checkout at %s", working_dir, exc_info=True)

    try:
        from app.api.git_helpers import invalidate_working_dir_cache

        # Sibling sessions and legacy project aliases can cache the same cwd.
        invalidate_working_dir_cache()
    except Exception:
        logger.debug("Could not invalidate working-dir cache after cleanup", exc_info=True)

    return True


async def _do_cleanup(
    op: Operation,
    working_dir: str,
    worktree_id: Optional[str],
    feature_branch: str,
    default_branch: str,
    session_id: Optional[str],
) -> None:
    """Run the cleanup step. Failures degrade to a warning — the overall
    operation still succeeds because the merge already landed.

    A worktree or linked checkout is about to disappear, so every session
    running in it is stopped first, the requesting one included. The shared
    main checkout is different: other project sessions there are unrelated
    work, so project-mode cleanup is skipped while any of them is busy.
    """
    op.set_step("cleanup", STEP_RUNNING)

    # Linked v2 checkouts have no legacy worktree_id. Identify them before
    # choosing the guard, or unrelated project sessions block their cleanup.
    linked_worktree = not worktree_id and _is_linked_worktree(working_dir)
    # The guards query the DB off the event loop. A blocked cleanup does not
    # undo the successful merge.
    stopped = 0
    if worktree_id or linked_worktree:
        where = "worktree" if worktree_id else "checkout"
        # Every check below and the removal itself use this one path.
        try:
            target = await asyncio.to_thread(_cleanup_target, working_dir, worktree_id)
            nested = bool(target) and await run_git(git_service.nested_worktrees, target)
        except Exception:
            logger.exception("Failed to check what cleanup of %s would remove", working_dir)
            op.set_step(
                "cleanup", STEP_WARNING, detail=f"Skipped: could not tell what removing this {where} would delete",
            )
            return
        if not target or nested:
            op.set_step(
                "cleanup",
                STEP_WARNING,
                detail=(
                    f"Skipped: another checkout is inside this {where}" if target
                    else "Skipped: this worktree is not the checkout that was merged"
                ),
            )
            return
        busy = await asyncio.to_thread(_cleanup_busy_session_ids, op.project_id, target, worktree_id)
        if busy is None:
            op.set_step(
                "cleanup",
                STEP_WARNING,
                detail=f"Skipped: could not tell which sessions are using this {where}",
            )
            return
        still_busy = await _stop_sessions_for_cleanup(busy)
        if still_busy:
            op.set_step(
                "cleanup",
                STEP_WARNING,
                detail=(
                    f"Skipped: {_count_sessions(len(still_busy))} in this {where} "
                    "did not stop in time"
                ),
            )
            return
        stopped = len(busy)
    else:
        if await asyncio.to_thread(
            _project_has_other_active_session, op.project_id, session_id
        ):
            op.set_step(
                "cleanup",
                STEP_WARNING,
                detail="Skipped: another session is active in this project",
            )
            return

    try:
        if worktree_id or linked_worktree:
            if worktree_id:
                ok = await worktree_manager.cleanup_worktree(
                    worktree_id, keep_branch=False, expected_path=target,
                )
            else:
                ok = await _cleanup_linked_worktree(
                    op, target, feature_branch, default_branch, session_id
                )
            if ok:
                detail = "Removed worktree"
                if stopped:
                    detail = f"Stopped {_count_sessions(stopped)}, removed worktree"
                op.set_step("cleanup", STEP_DONE, detail=detail)
                op.result["worktree_deleted"] = True
            else:
                detail = "Worktree cleanup failed"
                if stopped:
                    detail += f" (stopped {_count_sessions(stopped)})"
                op.set_step("cleanup", STEP_WARNING, detail=detail)
        else:
            # Project mode: return to the default branch, drop the feature
            # branch, and fast-forward the default branch.
            if not await run_git(git_service.checkout, working_dir, default_branch):
                op.set_step("cleanup", STEP_WARNING, detail="Failed to checkout default branch")
                return
            await run_git(git_service.delete_branch, working_dir, feature_branch, True)
            await run_git(git_service.pull, working_dir)
            op.set_step("cleanup", STEP_DONE)
    except Exception as e:  # noqa: BLE001
        logger.exception("Cleanup step failed for op %s", op.id)
        op.set_step("cleanup", STEP_WARNING, detail=str(e))


def _fail_running_step(op: Operation, error: str) -> None:
    """Mark whichever step is mid-flight as errored (used on unexpected crash)."""
    for s in op.steps:
        if s["status"] == STEP_RUNNING:
            s["status"] = STEP_ERROR
            s["error"] = error
            break


# =============================================================================
# Flow executors (awaitable — driven as background tasks by the endpoints)
# =============================================================================

async def _execute_finish(
    op: Operation,
    *,
    working_dir: str,
    worktree_id: Optional[str],
    repo: str,
    pr_number: int,
    pr_url: str,
    feature_branch: str,
    default_branch: str,
    merge_method: str,
    cleanup: bool,
    session_id: Optional[str],
    status: Optional[Dict[str, Any]] = None,
) -> None:
    try:
        # --- push (only if the branch is ahead) ------------------------------
        # The endpoint already fetched status during its guard phase; reuse it
        # rather than issuing a second get_status.
        op.set_step("push", STEP_RUNNING)
        ahead = (status or {}).get("ahead", 0) or 0
        if ahead > 0:
            ok, err = await run_git(
                git_service.push, working_dir, branch=feature_branch, set_upstream=True
            )
            if not ok:
                op.set_step("push", STEP_ERROR, error=err or "Failed to push")
                op.status = "error"
                return
            op.set_step("push", STEP_DONE, detail=f"Pushed {ahead} commit(s)")
        else:
            op.set_step("push", STEP_SKIPPED, detail="Branch already up to date")

        # --- merge -----------------------------------------------------------
        if not await _merge_step(op, repo, pr_number, merge_method, working_dir):
            return
        # The PR just closed — drop the cached "open PR" answer for this
        # checkout so the header does not show a merged PR for another TTL.
        _invalidate_pr_state_cache(working_dir)
        op.result["pr_number"] = pr_number
        op.result["pr_url"] = pr_url
        await persist_pr_state(
            session_id=session_id,
            project_id=op.project_id,
            branch=feature_branch,
            pr_number=pr_number,
            pr_url=pr_url,
            pr_state="merged",
        )

        # --- cleanup ---------------------------------------------------------
        if cleanup:
            await _do_cleanup(op, working_dir, worktree_id, feature_branch, default_branch, session_id)
        else:
            op.set_step("cleanup", STEP_SKIPPED)

        op.status = "done"
    except Exception as e:  # noqa: BLE001
        logger.exception("Finish operation %s crashed", op.id)
        _fail_running_step(op, str(e))
        op.status = "error"


async def _execute_ship(
    op: Operation,
    *,
    working_dir: str,
    worktree_id: Optional[str],
    repo: str,
    feature_branch: str,
    default_branch: str,
    base_branch: str,
    existing_pr: Any,
    dirty: bool,
    include_unstaged: bool,
    generation_model: Optional[str] = None,
    needs_push: bool = True,
    merge_method: str,
    draft: bool,
    cleanup: bool,
    session_id: Optional[str],
) -> None:
    try:
        # --- commit (only when the tree is dirty) ----------------------------
        if dirty:
            op.set_step("commit", STEP_RUNNING)
            try:
                message = await generate_commit_message_for_dir(
                    working_dir, include_unstaged, **({"model": generation_model} if generation_model else {})
                )
            except HTTPException as e:
                op.set_step("commit", STEP_ERROR, error=str(e.detail))
                op.status = "error"
                return
            ok, sha_or_err, reason = await stage_and_commit(working_dir, message, include_unstaged)
            if not ok:
                if reason == "stage_failed":
                    err = "Failed to stage changes"
                elif reason == "no_staged":
                    err = "No staged changes to commit"
                else:
                    err = sha_or_err or "Failed to commit"
                op.set_step("commit", STEP_ERROR, error=err)
                op.status = "error"
                return
            op.set_step("commit", STEP_DONE, detail=message.split("\n")[0])
        else:
            op.set_step("commit", STEP_SKIPPED, detail="Nothing to commit")

        # Unknown remote state still requires a push check. Dirty trees always
        # push the commit just created, even if preflight was up to date.
        if dirty or needs_push:
            op.set_step("push", STEP_RUNNING)
            ok, err = await run_git(
                git_service.push, working_dir, branch=feature_branch, set_upstream=True
            )
            if not ok:
                op.set_step("push", STEP_ERROR, error=err or "Failed to push")
                op.status = "error"
                return
            op.set_step("push", STEP_DONE)
        else:
            op.set_step("push", STEP_SKIPPED, detail="Branch already pushed")

        # --- create PR (skip when one is already open) -----------------------
        if existing_pr is not None:
            pr_number = existing_pr.number
            pr_url = existing_pr.url
            op.set_step("create_pr", STEP_SKIPPED, detail=f"PR #{pr_number} already exists")
        else:
            op.set_step("create_pr", STEP_RUNNING)
            try:
                title, body = await generate_pr_description_for_dir(
                    working_dir, base_branch, **({"model": generation_model} if generation_model else {})
                )
            except HTTPException as e:
                op.set_step("create_pr", STEP_ERROR, error=str(e.detail))
                op.status = "error"
                return
            pr, err = await asyncio.to_thread(
                op.forge_service.create_pull, repo, title, body, feature_branch, base_branch, draft
            )
            if not pr:
                op.set_step("create_pr", STEP_ERROR, error=err or "Failed to create pull request")
                op.status = "error"
                return
            pr_number = pr.number
            pr_url = pr.url
            # A brand-new PR exists — a cached "no open PR" would hide it for
            # the rest of the TTL.
            _invalidate_pr_state_cache(working_dir)
            op.set_step("create_pr", STEP_DONE, detail=pr.url)

        op.result["pr_number"] = pr_number
        op.result["pr_url"] = pr_url
        await persist_pr_state(
            session_id=session_id,
            project_id=op.project_id,
            branch=feature_branch,
            pr_number=pr_number,
            pr_url=pr_url,
            pr_state="open",
        )

        # --- merge -----------------------------------------------------------
        if not await _merge_step(op, repo, pr_number, merge_method, working_dir):
            return
        _invalidate_pr_state_cache(working_dir)
        await persist_pr_state(
            session_id=session_id,
            project_id=op.project_id,
            branch=feature_branch,
            pr_number=pr_number,
            pr_url=pr_url,
            pr_state="merged",
        )

        # --- cleanup ---------------------------------------------------------
        if cleanup:
            await _do_cleanup(op, working_dir, worktree_id, feature_branch, default_branch, session_id)
        else:
            op.set_step("cleanup", STEP_SKIPPED)

        op.status = "done"
    except Exception as e:  # noqa: BLE001
        logger.exception("Ship operation %s crashed", op.id)
        _fail_running_step(op, str(e))
        op.status = "error"


async def _merge_step(op: Operation, repo: str, pr_number: int, merge_method: str, working_dir=None) -> bool:
    """Run the merge step. Returns True to continue, False to stop (op errored).
    An already-merged PR counts as success.
    """
    op.set_step("merge", STEP_RUNNING)
    from app.api.github import require_idle_pull_branches
    try:
        await require_idle_pull_branches(op.project_id, repo, pr_number, working_dir=working_dir, service=op.forge_service)
    except HTTPException as exc:
        op.set_step("merge", STEP_ERROR, error=str(exc.detail))
        op.status = "error"
        return False
    ok, err = await asyncio.to_thread(op.forge_service.merge_pull, repo, pr_number, merge_method)
    if ok:
        op.set_step("merge", STEP_DONE)
        return True
    if _is_already_merged(err):
        op.set_step("merge", STEP_DONE, detail="Already merged")
        return True
    op.set_step("merge", STEP_ERROR, error=err or "Failed to merge pull request")
    op.status = "error"
    return False


# =============================================================================
# Endpoints
# =============================================================================

async def _prepare_operation(
    request: Request,
    project_id: str,
    worktree_id: Optional[str],
    session_id: Optional[str],
    kind: str,
    steps: List[Dict[str, Any]],
):
    """Shared guard + atomic registration for finish() and ship().

    Runs the common synchronous guards (access, repo check), then registers a
    placeholder Operation BEFORE the awaited GitHub lookups so a second
    concurrent request sees the active op and 409s — closing the race between
    the ``_has_active_op`` check and ``_register``. On ANY guard failure the placeholder is unregistered
    before the HTTPException propagates.

    Returns ``(working_dir, current_branch, repo, op)``.
    """
    check_project_access(request, project_id)
    working_dir = await get_working_dir_async(project_id, worktree_id, session_id)

    if not await run_git(git_service.is_git_repo, working_dir):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Project is not a git repository")

    # Atomic check + register: there is NO await between the active-op check and
    # _register, so two concurrent requests can never both pass this gate.
    if _has_active_op(project_id):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="Another git operation is already running for this project",
        )
    _sweep_expired()
    op = Operation(project_id=project_id, kind=kind, session_id=session_id, steps=steps)
    _register(op)

    try:
        current_branch = await run_git(git_service.get_current_branch, working_dir)
        if not current_branch:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Could not determine the current branch")

        # get_repo_from_remote shells out to git — keep it off the event loop.
        from app.api.github import gitlab_forge_for_path
        pinned, repo = await gitlab_forge_for_path(working_dir)
        if pinned and repo:
            op.forge = pinned
        else:
            repo = await asyncio.to_thread(github_service.get_repo_from_remote, working_dir)
        if not repo:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                detail="Could not determine the GitHub or GitLab repository. Ensure the project has a GitHub or GitLab remote.",
            )
    except BaseException:
        _operations.pop(op.id, None)
        raise

    return working_dir, current_branch, repo, op


@router.post("/finish")
@session_git_action
async def finish(
    request: Request,
    project_id: str,
    body: FinishRequest,
    token: str = Depends(require_auth),
):
    """Merge the reviewed PR for the current branch, then optionally clean up.

    Guard (synchronous, returns 400): must be a git repo, must have an open PR
    whose head is the current branch, and the tree must be clean.
    """
    working_dir, current_branch, repo, op = await _prepare_operation(
        request,
        project_id,
        body.worktree_id,
        body.session_id,
        "finish",
        [
            _step("guard", "Validate branch and pull request"),
            _step("push", "Push commits"),
            _step("merge", "Merge pull request"),
            _step("cleanup", "Clean up branch"),
        ],
    )

    try:
        # list_pulls shells out to gh — keep it off the event loop.
        try:
            pr = await asyncio.to_thread(_find_open_pr_for_branch, repo, current_branch, op.forge)
        except GitHubCliError as e:
            # Never downgrade "couldn't ask" to "no PR": that would tell the
            # user to create a duplicate PR while GitHub is merely unreachable.
            raise _gh_unavailable_error(current_branch, e)
        if pr is None:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                detail=f"No open pull request found for branch '{current_branch}'",
            )

        st = await run_git(git_service.get_status, working_dir)
        if not (st or {}).get("is_clean", False):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                detail="Working tree has uncommitted changes — commit or discard changes first",
            )

        default_branch = await run_git(git_service.get_default_branch, working_dir)
    except BaseException:
        _operations.pop(op.id, None)
        raise

    op.set_step("guard", STEP_DONE)  # validated above

    op.task = asyncio.create_task(
        _execute_finish(
            op,
            working_dir=working_dir,
            worktree_id=body.worktree_id,
            repo=repo,
            pr_number=pr.number,
            pr_url=pr.url,
            feature_branch=current_branch,
            default_branch=default_branch,
            merge_method=body.merge_method,
            cleanup=body.cleanup,
            session_id=body.session_id,
            status=st,
        )
    )
    return op.snapshot()


@router.post("/ship")
@session_git_action
async def ship(
    request: Request,
    project_id: str,
    body: ShipRequest,
    token: str = Depends(require_auth),
):
    """Commit everything, open a PR (if needed), merge it, then optionally clean up."""
    working_dir, current_branch, repo, op = await _prepare_operation(
        request,
        project_id,
        body.worktree_id,
        body.session_id,
        "ship",
        [
            _step("commit", "Commit changes"),
            _step("push", "Push commits"),
            _step("create_pr", "Create pull request"),
            _step("merge", "Merge pull request"),
            _step("cleanup", "Clean up branch"),
        ],
    )

    try:
        st = await run_git(git_service.get_status, working_dir)
        dirty = not (st or {}).get("is_clean", False)

        default_branch = await run_git(git_service.get_default_branch, working_dir)
        base_branch = body.base_branch or default_branch

        # Backstop (mirrors the dirty-tree guard): can't open a PR from the base
        # branch onto itself — head == base has nothing to ship.
        if current_branch == base_branch:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                detail=f"Current branch '{current_branch}' is the base branch — switch to a feature branch first",
            )

        # list_pulls shells out to gh — keep it off the event loop.
        try:
            existing_pr = await asyncio.to_thread(
                _find_open_pr_for_branch, repo, current_branch, op.forge
            )
        except GitHubCliError as e:
            # Unknown PR state: opening a second PR for this branch (or failing
            # mid-flow) is worse than refusing while GitHub is unreachable.
            raise _gh_unavailable_error(current_branch, e)
    except BaseException:
        _operations.pop(op.id, None)
        raise

    op.task = asyncio.create_task(
        _execute_ship(
            op,
            working_dir=working_dir,
            worktree_id=body.worktree_id,
            repo=repo,
            feature_branch=current_branch,
            default_branch=default_branch,
            base_branch=base_branch,
            existing_pr=existing_pr,
            dirty=dirty,
            needs_push=(st or {}).get("unpushed") != 0,
            include_unstaged=body.include_unstaged,
            generation_model=body.generation_model,
            merge_method=body.merge_method,
            draft=body.draft,
            cleanup=body.cleanup,
            session_id=body.session_id,
        )
    )
    return op.snapshot()


@router.get("/operations/{operation_id}")
@session_git_action
async def get_operation(
    request: Request,
    project_id: str,
    operation_id: str,
    session_id: str | None = None,
    token: str = Depends(require_auth),
):
    """Poll the status and per-step progress of a running/finished operation."""
    check_project_access(request, project_id)
    op = _operations.get(operation_id)
    if not op or op.project_id != project_id or (session_id and op.session_id != session_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Operation not found")
    return op.snapshot()


# =============================================================================
# PR state (lifecycle for the current branch)
# =============================================================================

_pr_state_refreshes: dict[tuple, asyncio.Task] = {}
_pr_state_generation = 0
# Longer than the Git panel's 30 s poll, so at most every other poll starts a
# refresh (a 15 s TTL made every poll miss and wait on gh).
_PR_STATE_TTL_SECONDS = 45.0
# How long a *known-good* answer may still be served after it expired: it is
# answered at once while one background refresh per branch replaces it
# (stale-while-revalidate). Beyond this the poll waits for gh, and on failure
# the client is told the state is unknown rather than something arbitrarily old.
_PR_STATE_STALE_MAX_SECONDS = 300.0
# The same lookup failure is logged at WARNING once per this long per branch.
_PR_STATE_FAILURE_LOG_SECONDS = 3600.0

# key ("<working_dir>:<branch>:<checkout identity>", see _pr_state_cache_key)
# -> response dict. Bounded + thread-safe; the entries survive expiry so they
# can be served while (or after) a refresh fails.
_pr_state_cache = TTLCache(
    ttl=_PR_STATE_TTL_SECONDS, max_entries=128, name="pr-state"
)
# key -> text of the last failed lookup. Present means the newest refresh for
# that key failed (cleared by a success); it flags served answers stale and
# keeps one WARNING per distinct failure instead of one per poll.
_pr_state_failures = TTLCache(
    ttl=_PR_STATE_FAILURE_LOG_SECONDS, max_entries=256, name="pr-state-failures"
)
# working_dir -> checkout identity (see _checkout_identity) when git last
# confirmed that path is a repository root. While the identity is unchanged,
# polls read the branch from HEAD's files instead of queueing two git jobs
# behind status/branch scans on the shared GitPool. Expiry re-asks git now and
# then, which also catches what an identity cannot see (a config include).
_pr_state_root_proofs = TTLCache(
    ttl=_PR_STATE_STALE_MAX_SECONDS, max_entries=256, name="pr-state-root-proofs"
)
_UNPROVEN = object()


def _file_fingerprint(path: str) -> Optional[tuple]:
    """Device, inode, size and mtime of *path*; None when it is missing."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _checkout_identity(working_dir: str) -> Optional[tuple]:
    """What a replaced, moved or deleted checkout cannot keep.

    Its path; the device/inode of the directory, of its ``.git`` entry and of
    the gitdir and common dir that entry resolves to (:func:`git_dirs`, the
    resolver HEAD is read through); a ``.git`` pointer file's size and mtime;
    and the fingerprint of the config files that decide whether it is a
    repository root (core.bare, core.worktree). None when any of that cannot
    be read (a layout git_dirs leaves to git, a missing config, no stable
    inode): such a checkout has nothing to bind a cached answer to.
    """
    dirs = git_dirs(working_dir)
    if dirs is None:
        return None
    gitdir, commondir = dirs
    try:
        root = os.stat(working_dir)
        dotgit = os.lstat(os.path.join(working_dir, ".git"))
        metadata = (os.stat(gitdir), os.stat(commondir))
        config = _file_fingerprint(os.path.join(commondir, "config"))
        worktree_config = _file_fingerprint(os.path.join(gitdir, "config.worktree"))
    except OSError:
        return None
    inodes = (root, dotgit, *metadata)
    if config is None or not all(st.st_ino for st in inodes):
        return None
    # A .git directory's own mtime moves with every lock file; a pointer's does not.
    pointer = (dotgit.st_size, dotgit.st_mtime_ns) if stat.S_ISREG(dotgit.st_mode) else None
    return (os.path.realpath(working_dir), dotgit.st_mode, pointer,
            *((st.st_dev, st.st_ino) for st in inodes), config, worktree_config)


def _pr_state_cache_key(working_dir: str, branch: str, identity: Optional[tuple],
                        session_id: Optional[str] = None) -> str:
    """Key for what is known about *branch* of the checkout with *identity*.

    Binding answers to the identity that produced them means no checkout that
    later appears at the same path, on the same branch name, can be served
    them, whether or not a proof saw the change. Without an identity no answer
    is cached at all: the ``"-"`` key only de-duplicates failure logs. A branch
    name cannot contain ``:``, and ``"<working_dir>:"`` stays the per-checkout
    prefix.
    """
    token = (
        hashlib.blake2b(repr(identity).encode(), digest_size=8).hexdigest()
        if identity is not None else "-"
    )
    return f"{working_dir}:{branch}:{token}" + (f":session:{session_id}" if session_id else "")


def _proven_checkout_branch(working_dir: str) -> Any:
    """``(branch, identity)`` (branch None when detached) for a checkout
    whose repository root git confirmed and whose identity is unchanged since;
    ``_UNPROVEN`` when there is no such proof (or HEAD needs git to read).

    Blocking file reads only, no subprocess and no GitPool slot.
    """
    proof = _pr_state_root_proofs.get(working_dir)
    if proof is None:
        return _UNPROVEN
    identity = _checkout_identity(working_dir)
    if identity != proof:
        return _UNPROVEN
    branch = _head_branch_from_files(working_dir)
    return _UNPROVEN if branch is _HEAD_UNKNOWN else (branch, identity)


def _prove_checkout_branch(working_dir: str) -> tuple:
    """``(branch, identity)``, branch None unless *working_dir* is a
    repository root, in one GitPool job; a confirmed root is remembered for
    :func:`_proven_checkout_branch`.

    The identity is taken before git runs, so a checkout replaced meanwhile
    leaves a proof and answers bound to an identity it no longer has, rather
    than the newcomer's.
    """
    identity = _checkout_identity(working_dir)
    branch = git_service.get_current_branch(working_dir)
    if not branch or not git_service.is_git_repo(working_dir):
        _pr_state_root_proofs.invalidate(working_dir)
        return None, None
    if identity is None:
        _pr_state_root_proofs.invalidate(working_dir)
    else:
        _pr_state_root_proofs.set(working_dir, identity)
    return branch, identity


def _invalidate_pr_state_cache(working_dir: Optional[str] = None) -> None:
    """Drop header state and fallback misses after Git/PR mutations, or for tests.

    With *working_dir*, only that checkout's entries are dropped (keys are
    ``"<working_dir>:<branch>"``, so this matches on the prefix); without it,
    everything. The checkout's repository-root proof goes too.
    """
    global _pr_state_generation
    _pr_state_generation += 1
    invalidate_checkout_pr_fallback_cache(working_dir)
    if working_dir is None:
        _pr_state_cache.invalidate()
        _pr_state_failures.invalidate()
        _pr_state_root_proofs.invalidate()
    else:
        prefix = f"{working_dir}:"
        _pr_state_cache.invalidate_where(lambda k: str(k).startswith(prefix))
        _pr_state_failures.invalidate_where(lambda k: str(k).startswith(prefix))
        _pr_state_root_proofs.invalidate(working_dir)


def _stale_pr_state(cache_key: str) -> Optional[Dict[str, Any]]:
    """Last known-good PR state for *cache_key*, if recent enough to serve.

    Used only when a refresh failed: serving a flagged stale value keeps the
    header stable, where returning ``open_pr: None`` would claim the PR
    vanished and flip the button to "Create PR".
    """
    entry = _pr_state_cache.peek(cache_key)
    if entry is None or entry.age() > _PR_STATE_STALE_MAX_SECONDS:
        return None
    return entry.value


def _note_pr_state_failure(cache_key: str, message: str) -> None:
    """Record a failed lookup; WARNING only when it is new for this key."""
    prior = _pr_state_failures.peek(cache_key)
    if prior is not None and prior.value == message and prior.is_fresh():
        logger.debug(message)
        return
    logger.warning(message)
    _pr_state_failures.set(cache_key, message)


def _start_pr_state_refresh(working_dir: str, branch: str, cache_key: str, project_id: str,
                            session_id: Optional[str]) -> asyncio.Task:
    """The running refresh for *cache_key*, or a new one: one at a time per key.

    Shared, not a failure cache. The task is shielded by waiters, so one
    disconnected poll cannot cancel the lookup for every other waiter, and it
    keeps running after a poll that did not wait for it has been answered.
    """
    generation = _pr_state_generation
    flight_key = (asyncio.get_running_loop(), cache_key, generation)
    flight = _pr_state_refreshes.get(flight_key)
    if flight is None:
        flight = asyncio.create_task(
            _read_pr_state(working_dir, branch, cache_key, project_id, generation, session_id)
        )
        _pr_state_refreshes[flight_key] = flight

        def _done(done: asyncio.Task) -> None:
            _pr_state_refreshes.pop(flight_key, None)
            if not done.cancelled() and done.exception() is not None:
                logger.debug("pr-state refresh for %s failed", cache_key, exc_info=done.exception())

        flight.add_done_callback(_done)
    return flight


@router.get("/pr-state", response_model=PrStateResponse)
@session_git_action
async def get_pr_state(
    request: Request,
    project_id: str,
    worktree_id: Optional[str] = None,
    session_id: Optional[str] = None,
    token: str = Depends(require_auth),
):
    """Pull-request lifecycle for the session's current branch.

    Scoped exactly like every other git route: *worktree_id* wins over
    *session_id*; with neither, the main project checkout is used. Returns the
    open PR whose head is the current branch (with GitHub's lazy ``mergeable``
    verdict — None means still computing) so the UI can decide between
    Create-PR / Finish("Merge PR #N") / clean states. When no open PR exists,
    includes the latest merged PR's original head so squash-merged work is not
    offered for shipping again. A local-name miss also tries the checkout's
    upstream and a PR containing its own commits, as sidebar reconciliation
    does. Degrades gracefully: no git repo or remote yields ``has_github=False``.

    Answers never wait on gh while a known-good answer is at most
    ``_PR_STATE_STALE_MAX_SECONDS`` old: an expired one is served at once and
    one background refresh per branch replaces it for the next poll. Commit,
    push, PR creation and merge through the app drop the checkout's entries,
    so the poll after a person's own action waits for a fresh lookup.

    Failure is reported, never invented. If GitHub cannot be
    reached the response carries ``pr_lookup_failed=True`` and — when a recent
    known-good answer exists — that answer with ``stale=True``. A failed lookup
    is never written to the cache, so the next poll retries.
    """
    check_project_access(request, project_id)

    working_dir = await get_working_dir_async(project_id, worktree_id, session_id)

    # Branch identity does not require status/diff/index traversal. In
    # particular, a cache hit must not queue behind full repository scans: a
    # checkout already proven to be a repository root is read from its files
    # off the GitPool; anything else is one GitPool job (branch + root check).
    proven = await asyncio.to_thread(_proven_checkout_branch, working_dir)
    if proven is _UNPROVEN:
        proven = await shared_git_read(_prove_checkout_branch, working_dir, runner=run_git)
    branch, identity = proven
    if not branch:
        return PrStateResponse(current_branch=None, has_github=False, open_pr=None)

    cache_key = _pr_state_cache_key(working_dir, branch, identity, session_id)
    if identity is None:
        # Nothing to bind an answer to (a layout git judges every time): no
        # cached answer is read, stored or shared; every poll looks up afresh.
        answer = await _read_pr_state(working_dir, branch, cache_key, project_id,
                                      _pr_state_generation, session_id, cacheable=False)
        if session_id and answer.has_github:
            schedule_session_pr_reconcile(session_id)
        return answer

    entry = _pr_state_cache.peek(cache_key)
    if entry is not None and entry.age() <= _PR_STATE_STALE_MAX_SECONDS:
        cached = dict(entry.value)
        if not entry.is_fresh():
            _start_pr_state_refresh(working_dir, branch, cache_key, project_id, session_id)
        if _pr_state_failures.peek(cache_key) is not None:
            # The newest refresh failed: say so, as the waiting path does.
            cached.update(pr_lookup_failed=True, stale=True)
        # Repair the sidebar on the owning worker, even on header-cache hits.
        if session_id and cached.get("has_github"):
            schedule_session_pr_reconcile(session_id)
        return PrStateResponse(**cached)

    flight = _start_pr_state_refresh(working_dir, branch, cache_key, project_id, session_id)
    answer = await asyncio.shield(flight)
    if session_id and answer.has_github:
        schedule_session_pr_reconcile(session_id)
    return answer


async def _read_pr_state(working_dir: str, branch: str, cache_key: str, project_id: str, generation: int,
                         session_id: Optional[str] = None, cacheable: bool = True):
    # cacheable=False: answers are neither read from nor written to the cache;
    # *cache_key* then only de-duplicates failure logs.
    # Base shape when there's nothing to say about GitHub.
    result: Dict[str, Any] = {
        "current_branch": branch,
        "has_github": False,
        "open_pr": None,
        "merged_head_sha": None,
        "pr_lookup_failed": False,
        "stale": False,
    }

    lookup_ok = True
    failure = ""
    signed_out = False
    try:
        # Both of these shell out (git remote / gh auth status) — keep them off
        # the event loop. is_authenticated is cached inside github_service, so
        # this is normally a dict lookup rather than a process spawn.
        from app.api.github import gitlab_forge_for_path
        from app.core.gitlab_service import GitLabService

        gitlab_view, repo = await gitlab_forge_for_path(working_dir)
        forge: Any = gitlab_view
        authenticated = bool(repo)  # a GitLab match implies GitLab is connected
        if not repo:
            forge = github_service
            repo = await asyncio.to_thread(github_service.get_repo_from_remote, working_dir)
            authenticated = (
                await asyncio.to_thread(github_service.is_authenticated) if repo else False
            )
        # Name the forge even when its account is signed out, so the header
        # asks for THAT account and a GitLab sign-in cannot enable Create PR
        # on a GitHub checkout.
        result["provider"] = "gitlab" if isinstance(forge, GitLabService) else "github"
        signed_out = bool(repo) and not authenticated
        if repo and authenticated:
            result["has_github"] = True
            try:
                pr = await asyncio.to_thread(_find_open_pr_for_branch, repo, branch, forge)
                if pr is None:
                    merged = await asyncio.to_thread(
                        forge.list_pulls, repo, state="merged", head=branch, limit=1
                    )
                    if (
                        merged
                        and merged[0].head_branch == branch
                        and merged[0].state.lower() == "merged"
                    ):
                        pr = merged[0]
                    else:
                        pr = await asyncio.to_thread(
                            find_pull_for_checkout_fallback, forge, repo, branch, working_dir,
                            session_id=session_id, project_id=project_id,
                        )
            except Exception as e:  # noqa: BLE001 — GitHubCliError, or anything else
                # Couldn't ask gh — PR state is unknown for this cycle. has_github
                # stays True because the repo IS known: a PR hiccup must not take
                # the whole git UI down with it.
                failure = f"pr-state: gh lookup failed for {project_id} ({branch}): {e}"
                lookup_ok = False
            else:
                if pr is not None and pr.state.lower() == "merged":
                    result["merged_head_sha"] = pr.head_sha
                elif pr is not None and pr.state.lower() == "open":
                    result["open_pr"] = {
                        "number": pr.number,
                        "title": pr.title,
                        "url": pr.url,
                        "draft": bool(getattr(pr, "draft", False)),
                        "state": getattr(pr, "state", None),
                        "mergeable": getattr(pr, "mergeable", None),
                    }
    except Exception as e:  # noqa: BLE001
        failure = f"pr-state lookup failed for {project_id} ({branch}): {e}"
        result["has_github"] = False
        lookup_ok = False

    if lookup_ok and signed_out and cacheable and _stale_pr_state(cache_key) is not None:
        # "Not signed in" is also what a timed-out ``gh auth status`` reports,
        # so a known answer is kept, flagged stale, rather than dropped. A
        # sign-in or sign-out through the app clears it at once.
        lookup_ok = False
        failure = f"pr-state: GitHub CLI not signed in or not answering for {project_id} ({branch})"

    current = generation == _pr_state_generation
    if lookup_ok:
        _pr_state_failures.invalidate(cache_key)
        # Only a complete, authoritative answer is cached. "No remote" / "not
        # signed in" stay uncached so they cost nothing to correct, and "no
        # remote" evicts an older answer, which polls would otherwise serve.
        # A create/merge may invalidate while gh is running. An older flight
        # may answer its waiters, but must not repopulate the cache.
        if cacheable and current:
            if result["has_github"]:
                _pr_state_cache.set(cache_key, dict(result))
            else:
                _pr_state_cache.invalidate(cache_key)
        return PrStateResponse(**result)

    # --- failed refresh: never cache, serve the last good value if we have one
    if current:
        _note_pr_state_failure(cache_key, failure)
    else:
        # Superseded by a push/merge/PR creation: a newer lookup decides.
        logger.debug(failure)
    result["pr_lookup_failed"] = True
    stale = _stale_pr_state(cache_key) if cacheable else None
    if stale is not None:
        result["open_pr"] = stale.get("open_pr")
        result["merged_head_sha"] = stale.get("merged_head_sha")
        result["has_github"] = result["has_github"] or bool(stale.get("has_github"))
        result["stale"] = True
    return PrStateResponse(**result)
