"""Host-owned Git isolation for Task and Swarm workers.

Use fresh origin/default when the caller is only behind; preserve the caller's
unique commits and explicit validated review commits, never the routing root.
No model-chosen paths, credential copies, shared runtime links or automatic
merges. A worker checkout that holds work (commits or file changes) is retained
for review; one that provably holds nothing — a provisioning failure, a launch
that never started, a worker that finished without touching it — is reclaimed
with compare-and-delete Git operations that cannot discard work.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
import re
import subprocess
import threading
from typing import Any, Dict, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

#: Builtins that can run arbitrary commands. A shell can mutate the checkout
#: (``git checkout``, ``sed -i``, ``npm install``) as surely as Edit can, so a
#: surface holding one is never shared — even though Task's background-mode
#: heuristic (``is_read_only_tool_surface``) counts it as research.
SHELL_TOOLS = frozenset({"bash", "monitor"})

#: Worker branches live under this prefix; reclaim refuses anything else.
#: It is a ``chore/`` name so a remote worker's branch can be pushed to an
#: origin whose rules accept only ``fix/``, ``feat/`` and ``chore/`` branches.
WORKER_BRANCH_PREFIX = "chore/task-"
#: Earlier releases named worker branches ``task/<id>``; those checkouts are
#: still recognized locally (reclaim and restore).
LEGACY_WORKER_BRANCH_PREFIX = "task/"
#: Branches of chats started with StartSession: ``chore/chat-<first 8 of id>``.
CHAT_BRANCH_PREFIX = "chore/chat-"


def worker_branch(worker_session_id: str) -> str:
    """The dedicated branch a worker with this session id gets."""
    return f"{WORKER_BRANCH_PREFIX}{worker_session_id}"


def is_worker_branch(branch: str, worker_session_id: str) -> bool:
    """Whether ``branch`` is this worker's own dedicated branch (either name)."""
    return bool(branch) and branch in (worker_branch(worker_session_id),
                                       legacy_worker_branch(worker_session_id))


def legacy_worker_branch(worker_session_id: str) -> str:
    """The ``task/<id>`` name a worker of an earlier release gets: sent to a
    remote target that predates ``chore/task-`` (remote_task version 5)."""
    return f"{LEGACY_WORKER_BRANCH_PREFIX}{worker_session_id}"


def chat_branch(session_id: str) -> str:
    """The branch a chat started with StartSession gets."""
    return f"{CHAT_BRANCH_PREFIX}{session_id[:8]}"

_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")

# Serialize branch creation per project: parallel Swarm launches otherwise race
# on the same repository's ref locks, and a lost race surfaces as a permanent
# "could not create" start failure. Never wait for a checkout's files, or for
# ensure_checkout's write slot, while holding it.
_project_locks: Dict[str, threading.Lock] = {}
_project_locks_guard = threading.Lock()


def _project_lock(project_id: str) -> threading.Lock:
    with _project_locks_guard:
        return _project_locks.setdefault(project_id, threading.Lock())


class WorkerCheckoutError(RuntimeError):
    """Fail closed rather than launch a coding worker in the caller's tree."""


@dataclass(frozen=True)
class WorkerCheckout:
    path: str
    branch: str
    base_commit: str
    project_v2_id: str
    parent_branch: str | None
    runtime: dict | None = None
    base_note: str | None = None

    def instructions(self) -> str:
        return (
            "# Host-provisioned worker checkout\n"
            + json.dumps({"path": self.path, "branch": self.branch,
                          "base_commit": self.base_commit,
                          "integration_target": self.parent_branch,
                          "runtime": self.runtime,
                          **({"base_note": self.base_note} if self.base_note else {})})
            # General checkout rules (no second worktree, the parent's checkout,
            # merging, what to return) ride the worker role prompt
            # (task_dispatch.subagent_system_prompt), sent with this receipt.
            + "\nThe app created this checkout for you and it is your working "
            "directory. Uncommitted parent changes and dependencies are not in it. "
            "When runtime is given, run tests with its Python interpreter and never "
            "install into that environment; prefer a venv in this checkout once "
            "setup completes. Its setup status and ready-to-run Monitor inputs are "
            "above; do not race a running setup task. Do not push or open a PR "
            "unless assigned. A checkout left with no commits and no changes is "
            "reclaimed when you finish."
        )


def _is_shared_surface(tools) -> bool:
    """True only for an explicit, fully known surface that cannot mutate files."""
    from app.core.builtin_subagents import WRITE_CAPABLE_TOOLS, is_read_only_tool_surface
    from fluid.cli.prompt import BUILTIN_TOOL_NAMES

    if not tools:
        return False
    known = {name.lower() for name in BUILTIN_TOOL_NAMES}
    # Normalize qualified builtin names without treating external MCP writers
    # as a known read-only surface. Wildcards and unknown tools isolate safely.
    normalized = [str(name).removeprefix("mcp__builtins__").strip().lower() for name in tools]
    if not all(name in known or name in WRITE_CAPABLE_TOOLS for name in normalized):
        return False
    if any(name in SHELL_TOOLS for name in normalized):
        return False
    return is_read_only_tool_surface(normalized)


def _current_branch(path: str) -> Optional[str]:
    from app.core.git_service import git_service

    head = git_service._run_git(path, ["symbolic-ref", "--quiet", "--short", "HEAD"], timeout=5)
    name = (head.stdout or "").strip()
    return name if head.returncode == 0 and name else None


def _caller_checkout(parent_row, expected: Optional[str]) -> Optional[str]:
    """The caller's materialized checkout, ``None`` to keep legacy behavior.

    Raises when the caller is (or must be) a Git checkout that cannot be used:
    a bound branch with no checkout here, or a checkout on the wrong branch.
    A non-Git folder, or an unbound project with nothing materialized on this
    runner, keeps the worker's normal cwd resolution — exactly as before.
    """
    from app.core import checkout_manager, project_resolver
    from app.core.git_service import git_service

    row = dict(parent_row)
    path = project_resolver.resolve_existing_cwd(row)
    if path:
        return path if git_service.is_git_repo(path) else None
    local = project_resolver.resolve_local_checkout(row)
    candidate = None
    if local and local.get("path"):
        candidate = checkout_manager._resolve_checkout_path(local["path"])
        if not os.path.isdir(candidate):
            candidate = None
    if candidate and not git_service.is_git_repo(candidate):
        return None
    mismatch = project_resolver.describe_checkout_mismatch(row) if candidate else None
    if mismatch:
        # Name the real cause: the folder is there, on another branch.
        raise WorkerCheckoutError(
            f"The calling session's checkout is on the wrong branch: {mismatch}. "
            "Switch that folder back to its branch (keep the other work on its "
            "own branch or checkout), then retry. No workers were launched."
        )
    if candidate or expected:
        branch = f" for branch '{expected}'" if expected else ""
        raise WorkerCheckoutError(
            f"The calling session's checkout{branch} is unavailable on this "
            "device; refusing to launch workers in another checkout."
        )
    return None


def _tool_surface(profile_id, tool_allowlist):
    """The explicit tool surface: the allowlist, else the agent's allow-mode list."""
    from app.db import database

    if tool_allowlist:
        return tool_allowlist
    profile = database.get_profile(profile_id) or {}
    config = profile.get("config") or {}
    if config.get("tool_selection_mode", "allow") == "allow":
        return config.get("allowed_tools")
    return None


def prepare_worker_checkout(parent_row, worker_session_id, profile_id, tool_allowlist=None, *,
                            base_commit=None, share_read_only=True, branch=None):
    """Provision write-capable project workers; explicit research may share.

    Shares only explicitly declared surfaces of known, non-mutating builtins
    (no Write/Edit, no shell). Unknown/unrestricted surfaces are isolated.
    ``share_read_only=False`` isolates every surface: a top-level chat started
    with StartSession keeps its checkout after its owner changes its tools.
    ``branch`` names the new branch (default: :func:`worker_branch`).
    A mismatched/unavailable bound Git checkout is a refusal, never a fallback.
    Non-project and non-Git tasks retain their normal working-directory behavior.
    """
    from app.core import checkout_manager, project_resolver
    from app.core.git_service import git_service

    if base_commit is not None and (not isinstance(base_commit, str) or not _SHA.fullmatch(base_commit)):
        raise WorkerCheckoutError("base_commit must be a full commit SHA already available locally.")
    if (share_read_only and base_commit is None
            and _is_shared_surface(_tool_surface(profile_id, tool_allowlist))):
        return None
    if parent_row is None:
        raise WorkerCheckoutError("The calling session is unavailable; refusing worker checkout inheritance.")
    if not (parent_row.get("project_v2_id") or parent_row.get("project_id")):
        if base_commit is not None:
            raise WorkerCheckoutError("base_commit requires a Git project checkout.")
        return None
    parent_row = dict(parent_row)
    project = project_resolver.resolve_project_v2(parent_row)
    if not project:
        raise WorkerCheckoutError("The caller's project is unavailable; refusing shared coding checkout.")
    # A caller that switched or renamed its own worktree's branch this turn
    # integrates into that branch, as its browser does (#2369).
    project_resolver.follow_own_branch_switch(parent_row)
    expected = parent_row.get("branch") or parent_row.get("worktree_branch")
    parent_path = _caller_checkout(parent_row, expected)
    if not parent_path:
        if base_commit is not None:
            raise WorkerCheckoutError("base_commit requires a Git project checkout.")
        return None
    # An unbound caller (the project's base checkout) still integrates into a
    # real branch: report it, and hold it steady through provisioning.
    target = expected or _current_branch(parent_path)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", worker_session_id):
        raise WorkerCheckoutError("Invalid worker identity for a dedicated branch.")
    branch = branch or worker_branch(worker_session_id)

    from app.core.git_fork_base import choose_worker_base, fetch_commit

    # Network freshness has its own repository lock/coalescing. Do not hold
    # the project admission lock while waiting on credentials or a fetch.
    if base_commit is not None:
        fetched = fetch_commit(parent_path, base_commit)
        if fetched == "unfetchable":
            raise WorkerCheckoutError(
                f"Base commit {base_commit} is not in this repository and could not be fetched from "
                "origin; nothing was started. Check that this repository has an origin remote you can "
                "reach and that its credentials work, or make the commit available locally.")
        if fetched == "missing":
            raise WorkerCheckoutError(
                f"Base commit {base_commit} is not in this repository and is not on origin either; "
                "nothing was started. Push it to origin, or pass a commit origin has.")
    ref, base_note = choose_worker_base(parent_path, base_commit=base_commit)
    tip = git_service._run_git(parent_path, ["rev-parse", "--verify", f"{ref}^{{commit}}"], timeout=5)
    sha = tip.stdout.strip()
    if tip.returncode or not _SHA.fullmatch(sha) or (base_commit and sha != base_commit):
        raise WorkerCheckoutError("The requested base commit is unavailable locally; fetch it before dispatch.")
    with _project_lock(project["id"]):
        # Pin the chosen SHA: add_worktree must not prefer another origin tip.
        if not git_service.create_branch(parent_path, branch, start_point=sha):
            raise WorkerCheckoutError(f"Could not create dedicated worker branch {branch}; refusing to reuse it.")
    # Outside the lock: the workers of one swarm write their files side by side.
    path = None
    try:
        path = checkout_manager.ensure_checkout(project, branch=branch, provision_runtime=False)
        if not path:
            raise WorkerCheckoutError(
                f"Could not provision dedicated checkout for {branch}; "
                "refusing shared-checkout fallback."
            )
        checkout_manager._require_branch_binding(path, branch)
        actual = git_service._run_git(path, ["rev-parse", "HEAD"], timeout=5)
        if actual.returncode or actual.stdout.strip() != sha:
            raise WorkerCheckoutError(f"Dedicated checkout {path} does not match its recorded base commit; refusing launch.")
        if expected:
            checkout_manager._require_branch_binding(parent_path, expected)
        elif _current_branch(parent_path) != target:
            raise WorkerCheckoutError("The caller's branch changed during worker provisioning; refusing launch.")
    except BaseException:
        _undo_failed_launch(parent_path, project["id"], branch, sha)
        raise
    from app.core.worker_runtime import runtime_receipt

    return WorkerCheckout(path, branch, sha, project["id"], target,
                          runtime_receipt(parent_path, path), base_note)


def _undo_failed_launch(main_dir: str, project_id: str, branch: str, base_commit: str) -> None:
    """Remove the branch and checkout of a launch that failed or was cancelled.

    No worker ran in it, but the folder was there for anyone to use: it stays,
    with its branch, unless it is complete, at the path the launch chose and
    holds nothing beyond ``base_commit``, ignored files included.
    """
    from app.core import checkout_manager
    from app.core.config import settings
    from app.core.git_service import git_service
    from app.db.async_database import finish_despite_cancel

    def undo() -> bool:
        found = git_service._run_git(
            main_dir, ["for-each-ref", "--format=%(worktreepath)", f"refs/heads/{branch}"], timeout=10)
        if found.returncode:
            return False
        path = found.stdout.strip() or None
        if path:
            path = os.path.normpath(path)
            home = checkout_manager._ensure_base_checkout(project_id, settings.effective_instance_id)
            if (not home or not _same_folder(path, str(checkout_manager._branch_checkout_path(home, branch)))
                    or not _clean_at(path, base_commit, nothing_else=True)):
                return False
        return _reclaim(main_dir, project_id, path, branch, base_commit)

    try:
        removed = finish_despite_cancel(undo)
    except Exception:  # noqa: BLE001 - never mask why the launch failed
        logger.debug("worker_checkout: cleanup of %s failed", branch, exc_info=True)
        removed = False
    if not removed:
        logger.warning("worker_checkout: kept branch %s and any checkout it has after a failed launch: "
                       "could not prove that nothing was added to it", branch)


def _reclaim(main_dir: str, project_id: str, path: Optional[str], branch: str, base_commit: str,
             head_commit: Optional[str] = None) -> bool:
    """Remove a worker checkout and branch only while they hold no work.

    Every step is conservative: ``git worktree remove`` without ``--force``
    refuses a dirty or untracked tree, and the ref delete is a compare-and-
    delete against ``base_commit``, so a commit made meanwhile survives.
    ``head_commit`` is the checkout's expected HEAD when a reviewer moved it
    onto a pushed commit (default: ``base_commit``).
    """
    from app.core.git_service import git_service

    try:
        if path and os.path.isdir(path):
            if not _clean_at(path, head_commit or base_commit):
                return False
            if not git_service.remove_worktree(main_dir, path, force=False):
                return False
        removed = git_service._run_git(
            main_dir, ["update-ref", "-d", f"refs/heads/{branch}", base_commit], timeout=10,
        )
        if path:
            try:
                from app.db.checkouts import archive_checkout_by_path, set_head_sha_for_path

                # Same handoff the Git panel's cleanup leaves: the recorded tip
                # lets a resumed worker re-materialize this branch and path.
                set_head_sha_for_path(path, base_commit, project_id=project_id)
                archive_checkout_by_path(project_id, path)
            except Exception:  # noqa: BLE001 — the row is metadata; Git is the truth
                logger.debug("worker_checkout: could not archive %s", path, exc_info=True)
        return removed.returncode == 0
    except Exception:  # noqa: BLE001 — reclaim is best-effort; never mask the caller
        logger.warning("worker_checkout: could not reclaim %s", branch, exc_info=True)
        return False


def _clean_at(path: str, expected_head: str, *, nothing_else: bool = False) -> bool:
    """The checkout is at ``expected_head`` with no changes or untracked files.

    ``nothing_else`` counts ignored files too, whatever the user's status settings.
    """
    from app.core.git_service import git_service

    head = git_service._run_git(path, ["rev-parse", "HEAD"], timeout=5)
    everything = ["--untracked-files=all", "--ignored"] if nothing_else else []
    status = git_service._run_git(path, ["status", "--porcelain", *everything], timeout=10)
    return not (head.returncode or head.stdout.strip() != expected_head
                or status.returncode or status.stdout.strip())


async def reclaim_finished_worker_checkout(worker_session_id: str, checkout: Optional[WorkerCheckout] = None) -> bool:
    """Serialize finisher reclamation with message admission, then recheck busy.

    A report can wake the parent before cleanup. Never remove a checkout a
    continuation admitted since settlement now needs.
    """
    import asyncio
    from app.core import turn_scheduler
    from app.db import database, turns

    async with turn_scheduler.message_resume_lock(worker_session_id):
        if (await asyncio.to_thread(turns.session_has_unsettled_turns, worker_session_id)
                or await asyncio.to_thread(turn_scheduler._session_has_parked_turn, worker_session_id)):
            return False
        if checkout is not None:
            path = checkout.path
        else:
            try:
                row = await asyncio.to_thread(database.get_session, worker_session_id)
            except Exception:  # noqa: BLE001 — the cleanup helper also fails closed on binding errors
                return False
            path = (row or {}).get("worktree_path")
        from app.core.session_pool import get_session_pool

        had_directory = bool(path and await asyncio.to_thread(os.path.isdir, path))
        retired = False
        if (os.name == "nt" and had_directory
                and await asyncio.to_thread(_would_reclaim_untouched, worker_session_id, checkout)):
            # Windows will not delete a live process's cwd: Git would remove the
            # files and leave the empty folder and the branch (#1481). Retire
            # the pooled client first; a kept (dirty) checkout keeps its client.
            await get_session_pool().remove(worker_session_id, preserve_session=True)
            retired = True
        reclaimed = await asyncio.to_thread(reclaim_untouched_worker_checkout, worker_session_id, checkout)
        # Ref deletion can fail after Git removed the cwd (for example a ref lock).
        # Overall cleanup success is not the lifetime of that directory inode.
        cwd_removed = had_directory and not await asyncio.to_thread(os.path.isdir, path)
        if (reclaimed or cwd_removed) and not retired:
            # A retained subprocess still points at the removed directory inode,
            # even after the same path is restored. Retire it before admission
            # unlocks; the next request resumes a fresh client in the new cwd.
            await get_session_pool().remove(worker_session_id, preserve_session=True)
        return reclaimed


def reclaim_untouched_worker_checkout(
    worker_session_id: str, checkout: Optional[WorkerCheckout] = None,
) -> bool:
    """Reclaim a finished/unstarted worker's checkout if it holds no work.

    Uses ``checkout`` when the caller provisioned it, else the worker's own
    session binding. Only a ``chore/task-<worker id>`` branch is eligible; anything
    with commits past its recorded base or uncommitted changes is retained for
    review. Returns True when it was removed.
    """
    plan = _untouched_reclaim_plan(worker_session_id, checkout)
    return plan is not None and _reclaim(*plan)


def _untouched_reclaim_plan(
    worker_session_id: str, checkout: Optional[WorkerCheckout] = None,
) -> Optional[Tuple[str, str, str, str, str, Optional[str]]]:
    """The :func:`_reclaim` arguments when the checkout may be reclaimed, else None.

    Read-only: every Git check except the final clean-tree one, which
    :func:`_reclaim` repeats immediately before removal.
    """
    from app.core import worktree_reclaim
    from app.core.git_service import git_service
    from app.db import database

    if checkout is not None:
        branch, path, project_id = checkout.branch, checkout.path, checkout.project_v2_id
    else:
        try:
            row: Optional[Dict[str, Any]] = database.get_session(worker_session_id)
        except Exception:  # noqa: BLE001
            return None
        branch = (row or {}).get("branch") or ""
        path = (row or {}).get("worktree_path")
        project_id = (row or {}).get("project_v2_id")
    if not is_worker_branch(branch, worker_session_id) or not path or not project_id:
        return None
    if not os.path.isdir(path):
        return None
    # The branch's oldest reflog entry is the caller HEAD it was forked from.
    # Any later entry (a commit, reset or rebase) means the worker touched it;
    # no reflog at all means we cannot prove that, so keep it.
    log = git_service._run_git(
        path, ["reflog", "show", "--format=%H", f"refs/heads/{branch}"], timeout=5,
    )
    entries = [e for e in (log.stdout or "").split() if e]
    if log.returncode or len(entries) != 1 or not _SHA.fullmatch(entries[0]):
        return None
    base_commit = entries[0]
    main_dir = _main_dir_for(path)
    if not main_dir:
        return None
    # Untouched does not mean disposable: the parent may have dropped its
    # unpublished tip while the worker ran, leaving this branch its only ref.
    if not worktree_reclaim._held_elsewhere(main_dir, base_commit, branch, None):
        logger.info("worker_checkout: kept %s: its starting commit %s is held only by its own branch",
                    branch, base_commit[:12])
        return None
    head = git_service._run_git(path, ["rev-parse", "--verify", "HEAD^{commit}"], timeout=5)
    head_commit = head.stdout.strip() if head.returncode == 0 else ""
    if head_commit != base_commit:
        # A reviewer moved HEAD (``git checkout --detach``, ``gh pr checkout``).
        # Released only when that HEAD is pushed and nothing local is at stake.
        if not _stranded_review_head(main_dir, path, branch, base_commit, head_commit):
            return None
        return main_dir, project_id, path, branch, base_commit, head_commit
    return main_dir, project_id, path, branch, base_commit, None


def _would_reclaim_untouched(worker_session_id: str, checkout: Optional[WorkerCheckout] = None) -> bool:
    """Whether :func:`reclaim_untouched_worker_checkout` would remove the
    checkout right now. Changes nothing. Fails closed, like :func:`_reclaim`:
    an unreadable checkout keeps its client."""
    try:
        plan = _untouched_reclaim_plan(worker_session_id, checkout)
        return plan is not None and _clean_at(plan[2], plan[5] or plan[4])
    except Exception:  # noqa: BLE001 — a probe failure means "keep"; never mask the caller
        logger.warning("worker_checkout: could not check %s for reclaim", worker_session_id, exc_info=True)
        return False


def _stranded_review_head(main_dir: str, path: str, branch: str, base_commit: str, head_commit: str) -> bool:
    """A worker checkout moved off its own untouched branch onto a pushed commit.

    The own branch must still point at ``base_commit`` (the caller proved its
    reflog has only its creation), the checkout must not be on that branch,
    the tree must be clean with only disposable ignored files, HEAD must be
    reachable from a remote-tracking ref, and so must every other commit the
    checkout's HEAD visited (a commit made detached before checking out the
    PR commit survives only in that reflog).
    """
    from app.core import worktree_reclaim
    from app.core.git_service import git_service

    if not _SHA.fullmatch(head_commit or "") or _current_branch(path) == branch:
        return False
    tip = git_service._run_git(main_dir, ["rev-parse", "--verify", f"refs/heads/{branch}"], timeout=5)
    if tip.returncode or tip.stdout.strip() != base_commit:
        return False
    status = git_service._run_git(path, ["status", "--porcelain", "--untracked-files=all"], timeout=10)
    if status.returncode or status.stdout.strip():
        return False
    if worktree_reclaim._ignored_reason(path) is not None:
        return False
    if not worktree_reclaim._on_remote(main_dir, head_commit):
        return False
    # Deleting the branch must not drop the only ref holding its starting
    # commit (a parent's unpublished commit whose branch was deleted or reset,
    # or an explicit base commit). Remote-tracking refs cover the default branch.
    if not worktree_reclaim._held_elsewhere(main_dir, base_commit, branch, None):
        logger.info("worker_checkout: kept %s: its starting commit %s is held only by its own branch",
                    branch, base_commit[:12])
        return False
    # The starting commit, now known to be held elsewhere, is exempt.
    return worktree_reclaim._unpublished_history(main_dir, path, None, exempt=(head_commit, base_commit)) == []


def discard_unused_worker_checkout(checkout: WorkerCheckout) -> bool:
    """Reclaim a checkout provisioned for a worker that never launched."""
    main_dir = _main_dir_for(checkout.path)
    if not main_dir:
        return False
    return _reclaim(main_dir, checkout.project_v2_id, checkout.path,
                    checkout.branch, checkout.base_commit)


def _main_dir_for(path: str) -> Optional[str]:
    """The repository's main working tree, to run worktree admin from."""
    from app.core.git_service import git_service

    common = git_service._run_git(
        path, ["rev-parse", "--path-format=absolute", "--git-common-dir"], timeout=5,
    )
    main_dir = os.path.dirname((common.stdout or "").strip()) if common.returncode == 0 else None
    return main_dir if main_dir and os.path.isdir(main_dir) else None


def restore_reclaimed_worker_checkout(worker_session_id: str) -> bool:
    """Re-materialize a reclaimed worker checkout before the worker resumes.

    A resumed turn reuses its saved cwd, so the directory must exist again.
    Restores the ``chore/task-<worker id>`` branch from the tip stamped at reclaim,
    at the same deterministic path, without shared runtime links. Returns True
    when nothing needed restoring or the checkout is back at its saved path.
    """
    return restore_worker_checkout(worker_session_id)[0]


async def restore_worker_checkout_async(worker_session_id: str, *, follow_live_switch: bool = True) -> Tuple[bool, Optional[str]]:
    """Git/project-lock waits use the provisioning pool, not short DB workers."""
    import asyncio
    import contextvars
    import functools
    from app.db import database

    # Ordinary peer messages must not queue behind Git provisioning. The
    # synchronous helper rechecks the binding after this cheap eligibility read.
    row = await asyncio.to_thread(database.get_session, worker_session_id) or {}
    path = row.get("worktree_path")
    if not path:
        return True, None
    if (not is_worker_branch(row.get("branch") or "", worker_session_id)
            and not await asyncio.to_thread(_is_own_checkout_path, row, worker_session_id)):
        return True, None
    from app.core.remote_task import _start_executor

    kwargs = {} if follow_live_switch else {"follow_live_switch": False}
    restore = functools.partial(contextvars.copy_context().run, restore_worker_checkout,
                                worker_session_id, **kwargs)
    return await asyncio.get_running_loop().run_in_executor(_start_executor, restore)


def restore_worker_checkout(worker_session_id: str, *, follow_live_switch: bool = True) -> Tuple[bool, Optional[str]]:
    """:func:`restore_reclaimed_worker_checkout` with a note for the caller
    when it cannot restore (for example an archive that stopped part-way)."""
    from app.core import checkout_manager, project_resolver
    from app.core import worktree_reclaim
    from app.core.git_service import git_service
    from app.db import database

    try:
        row = database.get_session(worker_session_id) or {}
        branch = row.get("branch") or ""
        path = row.get("worktree_path")
        if not path:
            return True, None
        if not is_worker_branch(branch, worker_session_id):
            # The worker switched its own checkout to another branch and turn
            # end moved the binding with it (#944). Finisher cleanup may have
            # removed that checkout once its work was pushed.
            if not _is_own_checkout_path(row, worker_session_id):
                return True, None
            if follow_live_switch:
                from app.db import turns

                if turns.get_live_turn(worker_session_id) is not None:
                    return True, None
            return _restore_switched_checkout(row, branch, path)
        if follow_live_switch:
            from app.db import turns

            if turns.get_live_turn(worker_session_id) is not None:
                # A CLI turn may legitimately be detached mid-rebase. Delivery
                # must still reach it; only an idle worker needs restoration.
                project_resolver.follow_own_branch_switch(row)
                return True, None
        project = project_resolver.resolve_project_v2(dict(row))
        base_path = _base_checkout_path(project["id"]) if project else None
        if os.path.isdir(path):
            ref = worktree_reclaim.ARCHIVE_REF_PREFIX + branch
            archived = base_path and git_service._run_git(
                base_path, ["rev-parse", "--verify", "--quiet", ref], timeout=5).returncode == 0
            if archived:
                # A stopped removal OR a restore onto an existing branch can
                # leave both. Keep the snapshot and don't assume this folder
                # contains all of it or is complete enough to resume inside.
                return False, ("its checkout folder coexists with an archived snapshot: cleanup may have stopped "
                               "part-way, or a restore retained the snapshot. The folder may not contain all "
                               f"the saved work; {worktree_reclaim.archive_note(base_path, branch)}. "
                               "Dispatch a new Task instead")
        # A Windows cwd lock can leave an empty folder after cleanup (#1481);
        # restore into it below, as the switched-branch path does (#1440).
        if os.path.isdir(path) and not checkout_manager._is_empty_cleanup_remnant(path, {"path": path}):
            # An idle worker left its clean checkout detached: put it back on
            # its branch under the same rules as a turn start (#1437). A live
            # turn returned above; a checkout already on a branch is untouched.
            project_resolver.reattach_own_detached_checkout(dict(row))
            try:
                from app.core.git_worktree_ops import repo_worktree_lock

                with repo_worktree_lock(path):
                    git_service.require_complete_worktree(path)
                    checkout_manager._require_branch_binding(path, branch)
            except checkout_manager.WorktreeError:
                return False, ("its dedicated checkout is no longer on its assigned branch. "
                               f"Switch that checkout back to '{branch}' without discarding work, "
                               "or dispatch a new Task instead")
            return True, None
        if not project:
            return False, None
        with _project_lock(project["id"]):
            _recreate_branch_from_recorded_tip(project["id"], branch)
        restored = checkout_manager.ensure_checkout(
            project, branch=branch, provision_runtime=False,
        )
        return bool(restored) and os.path.realpath(restored) == os.path.realpath(path), None
    except Exception:  # noqa: BLE001 — a refusal, reported by the caller
        logger.warning("worker_checkout: could not restore %s", worker_session_id, exc_info=True)
        return False, None


def _same_folder(a: str, b: str) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def _own_checkout_base(path: str, worker_session_id: str) -> Optional[str]:
    """The base checkout ``path`` hangs off when it is this worker's own
    deterministic checkout path (current or legacy task branch name), else None.

    Derived from the saved path alone, so it still answers after the worker
    switched branches and cleanup removed the folder.
    """
    from pathlib import Path

    from app.core import checkout_manager

    try:
        saved = Path(checkout_manager._resolve_checkout_path(path))
        base = str(saved.parents[2])
        for branch in (worker_branch(worker_session_id), legacy_worker_branch(worker_session_id)):
            try:
                own = checkout_manager._branch_checkout_path(base, branch)
            except checkout_manager.WorktreeError:
                continue
            if _same_folder(str(own), str(saved)):
                return base
    except (IndexError, ValueError, OSError):
        return None
    return None


def _is_own_checkout_path(row: Mapping[str, Any], worker_session_id: str) -> bool:
    path = row.get("worktree_path")
    return bool(path and worker_session_id and _own_checkout_base(path, worker_session_id))


# A follow-up waits on this under its message lock; keep an unreachable
# origin from holding that lock for the generic 60 s fetch budget.
_ORIGIN_BRANCH_FETCH_TIMEOUT_S = 30


def switched_checkout_note(branch: str, why: str) -> str:
    """The path-free refusal for a worker whose switched checkout is gone (#944)."""
    return (f"its dedicated checkout was cleaned up after its work on branch '{branch}' "
            f"was pushed, and {why}. Dispatch a new Task that checks out branch "
            f"'{branch}' instead")


_UNCHECKED = "a Git or disk check failed or timed out"


def _switched_checkout_retry_note(branch: str, why: str = _UNCHECKED) -> str:
    """The path-free refusal for a transient failure: sending again may work."""
    return (f"its dedicated checkout on branch '{branch}' could not be used just now ({why}). "
            f"Send the message again; if this keeps happening, dispatch a new Task that checks "
            f"out branch '{branch}' instead")


def _unpublished_restore_rows(path: str, branch: str) -> list:
    """This branch's checkout rows at ``path`` left ``incomplete`` by a restore
    whose Git add finished but whose publication did not."""
    from app.core.config import settings
    from app.db import checkouts

    return [row for row in checkouts.get_checkouts_by_path(path, runner_id=settings.effective_instance_id)
            if row.get("branch") == branch and row.get("status") == "incomplete"]


def _switched_completeness_refusal(path: str, branch: str) -> Optional[str]:
    """None when ``path`` passes the completeness check, else a path-free refusal.

    A lock wait, disk or Git timeout is reported as "try again", not as a
    lost checkout. Cancellation is not caught.
    """
    from app.core.git_service import git_service
    from app.core.git_worktree_ops import WorktreeAddError, WorktreeError, WorktreeLockError

    try:
        git_service.require_complete_worktree(path)
    except (WorktreeLockError, OSError, subprocess.TimeoutExpired):
        logger.info("worker_checkout: could not check the checkout of branch %r", branch, exc_info=True)
        return _switched_checkout_retry_note(branch)
    except (WorktreeError, WorktreeAddError):
        return switched_checkout_note(branch, "restoring it stopped part-way, so the folder may be incomplete")
    return None


def owns_switched_checkout(row: Mapping[str, Any]) -> bool:
    """True when ``row`` is a Task worker bound away from its task branch while
    its saved cwd is still its own deterministic checkout path (#944).

    Reads the saved path only, never Git or the folder, so callers can decide
    to take ``message_resume_lock`` before looking at the folder.
    """
    worker_session_id = str(row.get("id") or "")
    path = row.get("worktree_path")
    branch = row.get("branch") or ""
    return bool(worker_session_id and isinstance(path, str) and path and branch
                and not is_worker_branch(branch, worker_session_id)
                and _is_own_checkout_path(row, worker_session_id))


def switched_checkout_refusal(row: Optional[Mapping[str, Any]]) -> Optional[str]:
    """Execution-time refusal for a switched worker whose own checkout is
    missing or half-restored (#944), else None.

    The restore already ran before the turn, under its message lock; this only
    makes its refusal terminal where options resolve, so no other resolver
    (``_branch_plan``'s recorded-tip recovery, a saved cwd override) runs.
    """
    if not row or not owns_switched_checkout(row):
        return None
    from app.core import checkout_manager

    path = row["worktree_path"]
    branch = row["branch"]
    if not os.path.isdir(path) or checkout_manager._is_empty_cleanup_remnant(path, {"path": path}):
        return switched_checkout_note(branch, "it could not be restored on this device")
    refusal = _switched_completeness_refusal(path, branch)
    if not refusal and _unpublished_restore_rows(path, branch):
        # The restore before this turn could not record the checkout; the
        # next attempt publishes it before any turn edits the folder.
        refusal = _switched_checkout_retry_note(branch, "its restore was not recorded yet")
    return refusal


def _refresh_origin_branch(base_path: str, branch: str) -> Optional[str]:
    """Fetch ``branch``'s current tip from origin into its tracking ref.

    Returns None on success, else why it cannot be restored from origin.
    """
    from app.core.git_service import git_service

    refspec = f"+refs/heads/{branch}:refs/remotes/origin/{branch}"
    try:
        result = git_service._run_git(base_path, ["fetch", "--no-tags", "origin", refspec],
                                      timeout=_ORIGIN_BRANCH_FETCH_TIMEOUT_S)
    except Exception:  # noqa: BLE001 — a timeout or spawn failure is "unreachable"
        logger.info("worker_checkout: fetching %r from origin failed", branch, exc_info=True)
        return "origin could not be reached to confirm that branch's pushed work"
    if result.returncode == 0:
        return None
    if "couldn't find remote ref" in (result.stderr or "").lower():
        return "that branch no longer exists here or on origin"
    logger.info("worker_checkout: fetching %r from origin failed: %s", branch, (result.stderr or "").strip()[:300])
    return "origin could not be reached to confirm that branch's pushed work"


def _restore_switched_checkout(row: Mapping[str, Any], branch: str, path: str) -> Tuple[bool, Optional[str]]:
    """Restore a worker's own checkout, bound to the branch it switched to (#944).

    Re-adds the bound branch at exactly the saved path, from the local branch
    or its pushed copy on origin, never from a recorded tip (that is the
    worker's starting commit, not this branch's work). Anything else is a
    refusal naming the branch, so no turn is admitted into a missing folder.
    """
    from app.core import checkout_manager, project_resolver
    from app.core.config import settings
    from app.core.git_service import git_service
    from app.core.git_worktree_ops import WorktreeAddError, WorktreeError, repo_worktree_lock
    from app.db import checkouts

    worker_session_id = str(row.get("id") or "")

    def refuse(why: str) -> Tuple[bool, str]:
        return False, switched_checkout_note(branch, why)

    # A Windows cwd lock can leave an empty folder after cleanup; Git reuses it.
    remnant = checkout_manager._is_empty_cleanup_remnant(path, {"path": path})
    if os.path.isdir(path) and not remnant:
        # Usable folders behave as before. Only a restore that stopped
        # part-way (its write-ahead marker is still there) is refused.
        refusal = _switched_completeness_refusal(path, branch)
        if refusal:
            return False, refusal
        return _publish_restored_checkout(path, branch, refuse)
    if not branch or branch.startswith("-"):
        return refuse("it is not bound to a branch that can be checked out again")
    project = project_resolver.resolve_project_v2(dict(row))
    base_path = _base_checkout_path(project["id"]) if project else None
    own_base = _own_checkout_base(path, worker_session_id)
    if not base_path or not own_base or not _same_folder(base_path, own_base):
        return refuse("the project's checkout is not available on this device")
    runner = settings.effective_instance_id
    valid = git_service._run_git(base_path, ["check-ref-format", "--branch", branch], timeout=5)
    if valid.returncode:
        return refuse("that branch name cannot be checked out again")

    def has_ref(ref: str) -> bool:
        return git_service._run_git(
            base_path, ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], timeout=5).returncode == 0

    # The local branch is the worker's own work. Without it, restore only from
    # origin's current tip: refresh that one ref first, since a cached
    # remote-tracking ref can be behind a later push. Fetch before the project
    # lock, so a slow origin holds only this session's message lock.
    from_origin = not has_ref(f"refs/heads/{branch}")
    if from_origin:
        why = _refresh_origin_branch(base_path, branch)
        if why:
            return refuse(why)
    with _project_lock(project["id"]):
        if has_ref(f"refs/heads/{branch}"):
            new_branch, start = False, None
        elif from_origin and has_ref(f"refs/remotes/origin/{branch}"):
            # add_worktree creates the branch from origin/<branch>, just fetched.
            new_branch, start = True, branch
        else:
            return refuse("that branch no longer exists here or on origin")
        with repo_worktree_lock(base_path):
            if os.path.lexists(path) and not checkout_manager._is_empty_cleanup_remnant(path, {"path": path}):
                # An earlier restore (its caller cancelled, its thread not) got
                # here first. The next message takes the existing-folder path,
                # which validates and publishes it.
                return refuse("another restore of the same folder is in progress")
            # Write ahead, as checkout_manager does: an interrupted add is
            # never published as an active checkout.
            recorded = checkouts.get_checkout(project["id"], runner, branch=branch)
            if recorded:
                checkouts.set_checkout_status(recorded["id"], "incomplete")
            added, _err = git_service.add_worktree(base_path, path, branch, new_branch=new_branch,
                                                   base_branch=start, fetch_base=False)
            if not added:
                return refuse("Git refused to check that branch out again (it may be checked out in "
                              "another folder)")
            try:
                checkout_manager._require_branch_binding(path, branch)
                git_service.require_complete_worktree(path, force=True)
            except (WorktreeError, WorktreeAddError):
                return refuse("the restored folder did not pass validation")
        try:
            checkout_manager._accept_branch_checkout(path, project["id"], runner, branch)
        except (WorktreeError, WorktreeAddError):
            return refuse("the restored folder did not pass validation")
    logger.info("worker_checkout: restored %s's checkout on its bound branch %r", worker_session_id, branch)
    return True, None


def _publish_restored_checkout(path: str, branch: str, refuse) -> Tuple[bool, Optional[str]]:
    """Finish a restore whose Git add succeeded but whose publication did not.

    Only this branch's row, recorded at this path and left ``incomplete``, is
    validated and published. Any other row state is left exactly as it is.
    """
    from app.core import checkout_manager
    from app.core.config import settings
    from app.core.git_worktree_ops import WorktreeAddError, WorktreeError, WorktreeLockError

    runner = settings.effective_instance_id
    for recorded in _unpublished_restore_rows(path, branch):
        try:
            checkout_manager._accept_branch_checkout(path, recorded["project_id"], runner, branch)
        except (WorktreeLockError, OSError, subprocess.TimeoutExpired):
            logger.info("worker_checkout: could not publish the checkout of branch %r", branch, exc_info=True)
            return False, _switched_checkout_retry_note(branch)
        except (WorktreeError, WorktreeAddError):
            return refuse("the restored folder did not pass validation")
        logger.info("worker_checkout: published the restored checkout of branch %r", branch)
    return True, None


def _recreate_branch_from_recorded_tip(project_id: str, branch: str) -> None:
    """Recreate a reclaimed worker branch locally, so materializing it needs
    no origin fetch (an untouched worker branch was never pushed)."""
    from app.core import checkout_manager
    from app.core.config import settings
    from app.core.git_service import git_service
    from app.db import checkouts

    from app.core.worktree_reclaim import ARCHIVE_REF_PREFIX

    runner = settings.effective_instance_id
    row = checkouts.get_checkout(project_id, runner, branch=branch) or {}
    sha = str(row.get("head_sha") or "").strip()
    # The base row whose folder exists (a moved project leaves stale rows).
    base_path = _base_checkout_path(project_id)
    if not base_path:
        base = checkouts.get_checkout(project_id, runner) or {}
        base_path = checkout_manager._resolve_checkout_path(base["path"]) if base.get("path") else None
    if not base_path or not os.path.isdir(base_path):
        return
    archive_ref = ARCHIVE_REF_PREFIX + branch
    archived = git_service._run_git(base_path, ["rev-parse", "--verify", "--quiet", archive_ref + "^{commit}"],
                                    timeout=5)
    archived_sha = archived.stdout.strip() if archived.returncode == 0 else ""
    if _SHA.fullmatch(archived_sha):
        # Automatic cleanup archived this abandoned checkout: its snapshot
        # (committed uncommitted work included) is the tip to restore.
        sha = archived_sha
    if not _SHA.fullmatch(sha):
        return
    exists = git_service._run_git(base_path, ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], timeout=5)
    if exists.returncode != 0:
        if not git_service.create_branch(base_path, branch, start_point=sha):
            # The checkout step may still find it (a pushed branch on origin).
            logger.warning("worker_checkout: could not recreate %s at its recorded tip %s", branch, sha[:12])
    if archived_sha:
        tip = git_service._run_git(base_path, ["rev-parse", "--verify", f"refs/heads/{branch}"], timeout=5)
        if tip.returncode == 0 and tip.stdout.strip() == archived_sha:
            # The branch holds the snapshot again; drop the archive (compare-and-delete).
            git_service._run_git(base_path, ["update-ref", "-d", archive_ref, archived_sha], timeout=5)


# --- Workers that run on another worker -------------------------------------
#
# Git moves between workers only through origin (``checkout_transfer``). The
# parent publishes ``chore/task-<worker id>`` at its committed HEAD; the target
# fetches it and provisions the same isolated checkout a local worker gets.
# Only identifiers travel: branch, base SHA, project id and an origin identity
# hash. Paths, URLs and credentials never do.

#: The worker runs in its own ``chore/task-<id>`` checkout fetched from origin.
REMOTE_BRANCH = "branch"
#: A research-only surface: no push, the target's base checkout, read-only.
REMOTE_SHARED = "shared"
#: No project or not Git: nothing to transfer; run in the target's workspace.
REMOTE_NONE = "none"
#: Protocol v7: fork a target-only project's own upstream/default branch.
REMOTE_DEFAULT = "default"

_INVALID_STATE = "The worker checkout description is invalid; nothing was started."


@dataclass(frozen=True)
class RemoteWorkerBranch:
    """What the parent sends the target about the worker's checkout."""

    mode: str
    project_v2_id: Optional[str] = None
    branch: Optional[str] = None
    base_commit: Optional[str] = None
    parent_branch: Optional[str] = None
    remote: Optional[str] = None
    pushed: bool = False
    reason: Optional[str] = None
    base_policy: Optional[str] = None

    def to_wire(self) -> Dict[str, Any]:
        return {key: getattr(self, key) for key in self.__dataclass_fields__
                if key != "base_policy" or self.base_policy is not None}

    @classmethod
    def from_wire(cls, body: Any) -> "RemoteWorkerBranch":
        if not isinstance(body, dict) or body.get("mode") not in (REMOTE_BRANCH, REMOTE_SHARED, REMOTE_NONE, REMOTE_DEFAULT):
            raise WorkerCheckoutError(_INVALID_STATE)
        text = {key: body.get(key) for key in cls.__dataclass_fields__ if key not in ("mode", "pushed")}
        if any(value is not None and not isinstance(value, str) for value in text.values()):
            raise WorkerCheckoutError(_INVALID_STATE)
        if text["base_policy"] not in (None, "fresh-default-v1"):
            raise WorkerCheckoutError(_INVALID_STATE)
        return cls(str(body["mode"]), pushed=body.get("pushed") is True, **text)


@dataclass(frozen=True)
class ReceivedWorkerCheckout:
    """Where a remote worker runs on the target.

    ``checkout`` is set only for an isolated ``chore/task-<id>`` checkout. ``cwd`` is
    that checkout, the base checkout for a shared surface, or None when the
    worker should run in this worker's workspace directory.
    """

    mode: str
    cwd: Optional[str]
    checkout: Optional[WorkerCheckout] = None
    note: Optional[str] = None


def _state(state) -> RemoteWorkerBranch:
    return state if isinstance(state, RemoteWorkerBranch) else RemoteWorkerBranch.from_wire(state)


def publish_worker_branch(parent_row, worker_session_id, profile_id, tool_allowlist=None, *,
                          legacy_branch=False, fresh_base=False) -> RemoteWorkerBranch:
    """Parent side: push ``chore/task-<worker id>`` at the caller's committed HEAD.

    Same decisions as :func:`prepare_worker_checkout`: research-only surfaces
    share (no push), no project or no Git checkout means nothing to transfer,
    and a mismatched or missing bound checkout raises. Uncommitted parent
    changes are not copied, as locally. The push is never forced; a failed push
    returns ``pushed=False`` with a plain ``reason`` and the caller refuses.
    No local branch is created on the parent. ``legacy_branch`` publishes the
    ``task/<id>`` name a target of an earlier release expects.
    """
    from app.core import checkout_transfer, project_resolver
    from app.core.git_service import git_service

    row = dict(parent_row or {})
    has_project = bool(row.get("project_v2_id") or row.get("project_id"))
    if _is_shared_surface(_tool_surface(profile_id, tool_allowlist)):
        project = project_resolver.resolve_project_v2(row) if has_project else None
        if not project:
            return RemoteWorkerBranch(REMOTE_NONE)
        cwd = project_resolver.resolve_existing_cwd(row)
        remote = checkout_transfer.origin_identity(cwd) if cwd and git_service.is_git_repo(cwd) else None
        return RemoteWorkerBranch(REMOTE_SHARED, project_v2_id=project["id"], remote=remote)
    if parent_row is None:
        raise WorkerCheckoutError("The calling session is unavailable; refusing worker checkout inheritance.")
    if not has_project:
        return RemoteWorkerBranch(REMOTE_NONE)
    project = project_resolver.resolve_project_v2(row)
    if not project:
        raise WorkerCheckoutError("The caller's project is unavailable; refusing shared coding checkout.")
    project_resolver.follow_own_branch_switch(row)
    expected = row.get("branch") or row.get("worktree_branch")
    parent_path = _caller_checkout(row, expected)
    if not parent_path:
        return RemoteWorkerBranch(REMOTE_NONE)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", worker_session_id):
        raise WorkerCheckoutError("Invalid worker identity for a dedicated branch.")
    branch = (legacy_worker_branch if legacy_branch else worker_branch)(worker_session_id)
    target = expected or _current_branch(parent_path)
    tip = git_service._run_git(parent_path, ["rev-parse", "--verify", "HEAD^{commit}"], timeout=5)
    sha = tip.stdout.strip()
    if tip.returncode or not _SHA.fullmatch(sha):
        raise WorkerCheckoutError("The caller has no valid committed HEAD to fork a worker from.")
    from app.core.git_fork_base import caller_uses_default

    fresh_base = fresh_base and caller_uses_default(parent_path)
    published = checkout_transfer.publish_task_branch(parent_path, branch, sha)
    return RemoteWorkerBranch(
        REMOTE_BRANCH, project_v2_id=project["id"], branch=branch, base_commit=sha,
        parent_branch=target, remote=published["remote"], pushed=published["pushed"],
        reason=published["reason"],
        base_policy="fresh-default-v1" if fresh_base else None,
    )


def _base_checkout_path(project_id: str) -> Optional[str]:
    """This worker's base checkout of the project, when it exists on disk."""
    from app.core import checkout_manager, project_resolver
    from app.core.config import settings
    from app.db import checkouts

    runner = settings.effective_instance_id
    if not checkouts.has_active_base_checkout(project_id, runner):
        return None
    row = project_resolver._local_checkout(project_id, runner)
    path = checkout_manager._resolve_checkout_path(row["path"]) if row and row.get("path") else None
    return path if path and os.path.isdir(path) else None


def _receive_default_checkout(sent, project, base, worker_session_id):
    """Use only this worker's tracking configuration; never switch its checkout."""
    from app.core.git_service import git_service

    if sent.remote is not None or sent.branch is not None or sent.base_commit is not None or sent.pushed:
        raise WorkerCheckoutError(_INVALID_STATE)
    default = git_service.get_default_branch(base)
    source = sent.parent_branch or default
    valid = git_service._run_git(base, ["check-ref-format", "refs/heads/" + source], timeout=5)
    if valid.returncode:
        raise WorkerCheckoutError("The requested source branch is invalid; nothing was started.")
    remote = git_service._run_git(base, ["config", "--get", f"branch.{default}.remote"], timeout=5)
    merge = git_service._run_git(base, ["config", "--get", f"branch.{default}.merge"], timeout=5)
    names = git_service._run_git(base, ["remote"], timeout=5)
    remote_name = remote.stdout.strip()
    source_ref = "refs/heads/" + source if sent.parent_branch else merge.stdout.strip()
    if (remote.returncode or merge.returncode or remote_name not in names.stdout.splitlines()
            or not source_ref.startswith("refs/heads/")
            or git_service._run_git(base, ["check-ref-format", source_ref], timeout=5).returncode):
        raise WorkerCheckoutError("The project's default branch has no configured upstream; nothing was started.")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", worker_session_id or ""):
        raise WorkerCheckoutError("Invalid worker identity for a dedicated branch.")
    # A private destination avoids racing other fetches' FETCH_HEAD. The source
    # and remote still come only from this worker's configured upstream.
    private_ref = "refs/fluid/task-base/" + worker_session_id
    if not git_service._run_git(base, ["show-ref", "--verify", "--quiet", private_ref], timeout=5).returncode:
        raise WorkerCheckoutError("The worker's source ref already exists; refusing to reuse it.")
    fetched = False
    try:
        try:
            fetched = git_service._run_git(base, ["fetch", "--no-tags", "--no-write-fetch-head", remote_name,
                                                source_ref + ":" + private_ref], timeout=60).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            fetched = False
        ref = private_ref if fetched else "refs/heads/" + source
        tip = git_service._run_git(base, ["rev-parse", "--verify", ref + "^{commit}"], timeout=5)
        sha = tip.stdout.strip()
        if tip.returncode or not _SHA.fullmatch(sha):
            raise WorkerCheckoutError("The source branch has no local commit after fetch failure; nothing was started.")
        checkout = prepare_worker_checkout({"project_v2_id": project["id"]}, worker_session_id,
                                           None, base_commit=sha, share_read_only=False)
        if checkout is None:
            raise WorkerCheckoutError("Could not provision the target project's isolated checkout; nothing was started.")
    finally:
        if fetched:
            git_service._run_git(base, ["update-ref", "-d", private_ref], timeout=5)
    note = ("Upstream fetch failed; started from this worker's local source-branch tip."
            if not fetched else None)
    return ReceivedWorkerCheckout(REMOTE_BRANCH, checkout.path, checkout, note)


def receive_worker_branch(state, worker_session_id) -> ReceivedWorkerCheckout:
    """Target side: fetch the parent's ``chore/task-<id>`` and provision its checkout.

    Refuses by name when the project is not checked out here or this origin is
    a different repository. Legacy peers use the exact published SHA; negotiated
    peers fetch and select a fresh default tip only when it contains that SHA.
    Any failure reclaims what this call created.
    """
    from app.core import checkout_manager, checkout_transfer
    from app.core.git_service import git_service
    from app.db import projects_v2

    sent = _state(state)
    if sent.mode == REMOTE_NONE:
        return ReceivedWorkerCheckout(REMOTE_NONE, None)
    project = projects_v2.get_project_v2(sent.project_v2_id) if sent.project_v2_id else None
    base = _base_checkout_path(project["id"]) if project else None
    if not project or not base:
        raise WorkerCheckoutError("This project is not checked out on this worker; open or clone it here "
                                  "first. Nothing was started.")
    if not git_service.is_git_repo(base):
        raise WorkerCheckoutError("This worker's checkout of the project is not a Git repository; nothing was started.")
    if sent.mode == REMOTE_DEFAULT:
        return _receive_default_checkout(sent, project, base, worker_session_id)
    if sent.remote is not None and checkout_transfer.origin_identity(base) != sent.remote:
        raise WorkerCheckoutError("This worker's origin is a different repository from the calling worker's "
                                  "origin; clone the project from the same origin to run tasks here. "
                                  "Nothing was started.")
    if sent.mode == REMOTE_SHARED:
        return ReceivedWorkerCheckout(REMOTE_SHARED, base)

    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", worker_session_id or ""):
        raise WorkerCheckoutError("Invalid worker identity for a dedicated branch.")
    # Either name: a calling worker of an earlier release sends ``task/<id>``.
    branch = sent.branch or ""
    sha = sent.base_commit or ""
    if not is_worker_branch(branch, worker_session_id) or not _SHA.fullmatch(sha):
        raise WorkerCheckoutError("The worker checkout description does not match this worker (the "
                                  "calling worker may run a different app version: a version "
                                  "mismatch); nothing was started.")
    if not sent.pushed or sent.remote is None:
        raise WorkerCheckoutError(f"The calling worker did not publish {branch} to origin; nothing was started.")
    # Each fetch owns a distinct remote-tracking ref and does not write
    # FETCH_HEAD. Pin its validated commit before entering the mutation lock.
    try:
        checkout_transfer.fetch_task_branch(base, branch, sha, sent.remote)
    except ValueError as exc:
        raise WorkerCheckoutError(f"{exc} Nothing was started.") from None
    base_note = "Caller HEAD (legacy peer)."
    if sent.base_policy == "fresh-default-v1":
        from app.core.git_fork_base import choose_worker_base

        # The source checks its branch/upstream before offering this policy;
        # the receiver cannot infer that from its unrelated local HEAD.
        ref, base_note = choose_worker_base(base, sha, default_branch_caller=True)
        chosen = git_service._run_git(base, ["rev-parse", "--verify", f"{ref}^{{commit}}"], timeout=5)
        if chosen.returncode or not _SHA.fullmatch(chosen.stdout.strip()):
            raise WorkerCheckoutError("The chosen worker base is unavailable; nothing was started.")
        sha = chosen.stdout.strip()
    with _project_lock(project["id"]):
        # Pin the receiving worker's chosen base, not its own checkout HEAD.
        if not git_service.create_branch(base, branch, start_point=sha):
            raise WorkerCheckoutError(f"Could not create dedicated worker branch {branch}; refusing to reuse it.")
    path = None
    try:
        path = checkout_manager.ensure_checkout(project, branch=branch, provision_runtime=False)
        if not path:
            raise WorkerCheckoutError(f"Could not provision dedicated checkout for {branch}; nothing was started.")
        checkout_manager._require_branch_binding(path, branch)
        actual = git_service._run_git(path, ["rev-parse", "HEAD"], timeout=5)
        if actual.returncode or actual.stdout.strip() != sha:
            raise WorkerCheckoutError(f"Dedicated checkout {path} does not match its chosen base; refusing launch.")
    except BaseException:
        _undo_failed_launch(base, project["id"], branch, sha)
        raise
    checkout = WorkerCheckout(path, branch, sha, project["id"], sent.parent_branch,
                              base_note=base_note)
    return ReceivedWorkerCheckout(REMOTE_BRANCH, path, checkout)


def release_worker_branch(state) -> Dict[str, Any]:
    """Parent side: delete the published ``chore/task-<id>`` on origin if untouched.

    Compare-and-delete against the base SHA, so a branch carrying anyone's new
    commits stays. Returns ``deleted`` and a plain ``reason``; never raises for
    Git failures.
    """
    from app.core import checkout_transfer

    sent = _state(state)
    if sent.mode != REMOTE_BRANCH or not sent.pushed or not sent.branch or not sent.base_commit:
        return {"deleted": False, "reason": "Nothing was published to origin for this worker."}
    base = _base_checkout_path(sent.project_v2_id) if sent.project_v2_id else None
    if not base:
        return {"deleted": False,
                "reason": "This project is not checked out on this worker; the branch was left in place."}
    try:
        return checkout_transfer.delete_untouched_task_branch(base, sent.branch, sent.base_commit)
    except ValueError as exc:
        return {"deleted": False, "reason": str(exc)}


# --- Commits back -------------------------------------------------------------
#
# When a remote worker finishes, the worker that ran it pushes its
# ``chore/task-<id>`` to origin if it holds commits, and reports what it did as a
# git block of identifiers and fixed-text reasons. The calling worker fetches
# the branch into a local ref of the same name. Uncommitted changes are
# reported, never committed for the worker.

#: Longest reason kept in a git block.
MAX_GIT_REASON_CHARS = 300


def empty_git_block(mode: str, reason: Optional[str] = None) -> Dict[str, Any]:
    """A git block with nothing in it: ``mode`` and an optional plain reason."""
    return {"mode": mode, "branch": None, "base": None, "head": None, "commits": 0,
            "pushed": False, "uncommitted_files": 0, "remote": None, "reason": reason}


def bound_git_block(raw: Any, worker_session_id: str) -> Optional[Dict[str, Any]]:
    """A git block reduced to known, bounded fields, or None when there is none.

    Used on both sides: before the report is stored and when it arrives. The
    branch must be this worker's own ``chore/task-<id>``; SHAs, counts and the
    origin hash must have their shapes; the reason is cut, stripped of URL
    credentials and of harness markers.
    """
    from fluid.tools.hardening import defang_harness_markers

    from app.core.scrub import redact_url_credentials

    if not isinstance(raw, Mapping) or raw.get("mode") not in (REMOTE_BRANCH, REMOTE_SHARED, REMOTE_NONE):
        return None

    def sha(value: Any) -> Optional[str]:
        return value if isinstance(value, str) and _SHA.fullmatch(value) else None

    def count(value: Any) -> int:
        return min(value, 1_000_000) if type(value) is int and value > 0 else 0

    sent = raw.get("branch")
    # Either name: a worker of an earlier release reports ``task/<id>``.
    branch = (sent if raw.get("mode") == REMOTE_BRANCH and isinstance(sent, str)
              and is_worker_branch(sent, worker_session_id) else None)
    head = sha(raw.get("head")) if branch else None
    reason = raw.get("reason")
    if isinstance(reason, str) and reason.strip():
        reason = defang_harness_markers(redact_url_credentials(reason.strip()))[:MAX_GIT_REASON_CHARS]
    else:
        reason = None
    remote = raw.get("remote")
    return {
        "mode": raw["mode"],
        "branch": branch,
        "base": sha(raw.get("base")) if branch else None,
        "head": head,
        "commits": count(raw.get("commits")) if branch else 0,
        "pushed": bool(branch and head and raw.get("pushed") is True),
        "uncommitted_files": count(raw.get("uncommitted_files")) if branch else 0,
        "remote": remote if isinstance(remote, str) and re.fullmatch(r"[0-9a-f]{64}", remote) else None,
        "reason": reason,
    }


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" + ("" if count == 1 else "s")


def git_note(block: Mapping[str, Any], outcome: Mapping[str, Any], worker_name: str) -> str:
    """One plain paragraph for the parent: where the remote worker's work is."""
    worker = worker_name or "the other worker"
    reason = block.get("reason")
    if block.get("mode") == REMOTE_SHARED:
        return (f"Git: it ran read-only in {worker}'s checkout of this project, so there are no "
                "commits to bring back.")
    if block.get("mode") != REMOTE_BRANCH:
        return ("Git: it did not run in a Git checkout (no project, or the project is not a Git "
                "repository), so there are no commits to bring back.")
    branch = block.get("branch") or "its task branch"
    commits = int(block.get("commits") or 0)
    head = str(block.get("head") or "")[:12]
    if not commits:
        text = f"Git: it made no commits on {branch}."
        if reason:
            text += f" {reason}"
    elif block.get("pushed"):
        text = f"Git: {_plural(commits, 'commit')} on {branch} (head {head}), pushed to origin from {worker}."
        if outcome.get("fetched"):
            text += (f" Fetched into this project, so `git log {branch}` shows them; this checkout's "
                     "files and branch were not changed.")
        else:
            text += (f" It was not fetched here: {outcome.get('reason') or 'unknown reason.'} Run "
                     f"`git fetch origin {branch}` in this project to get it.")
    else:
        text = (f"Git: {_plural(commits, 'commit')} on {branch} (head {head}) were not pushed and stay in "
                f"its checkout on {worker}: {reason or 'unknown reason.'}")
    files = int(block.get("uncommitted_files") or 0)
    if files:
        text += (f" It also left uncommitted changes in {_plural(files, 'file')} in its checkout on "
                 f"{worker}; they were not committed or copied.")
    return text


def _branch_base(repo: str, branch: str) -> Optional[str]:
    """The commit ``branch`` was created at: its oldest reflog entry."""
    from app.core.git_service import git_service

    log = git_service._run_git(repo, ["reflog", "show", "--format=%H", f"refs/heads/{branch}"], timeout=5)
    entries = [e for e in (log.stdout or "").split() if e]
    return entries[-1] if not log.returncode and entries and _SHA.fullmatch(entries[-1]) else None


def push_worker_commits(worker_session_id: str, *, mode: Optional[str],
                        base_commit: Optional[str] = None) -> Dict[str, Any]:
    """Target side: push a finished remote worker's commits; return its git block.

    Only a ``chore/task-<worker id>`` checkout (mode ``branch``) has anything to
    push, and only commits past ``base_commit`` (the parent's HEAD it started
    from) are pushed, without force, to that same branch name on origin.
    Uncommitted changes are counted, not committed. Settlement reclaims an
    untouched checkout under the message-admission lock, never this synchronous
    snapshot helper. Never raises for Git failures; the reason says what happened.
    """
    from app.core import checkout_transfer
    from app.db import database

    if mode == REMOTE_SHARED:
        return empty_git_block(REMOTE_SHARED)
    if mode != REMOTE_BRANCH:
        return empty_git_block(REMOTE_NONE)
    row: Dict[str, Any] = dict(database.get_session(worker_session_id) or {})
    # The worker's own branch: a checkout made before an update keeps ``task/<id>``.
    recorded = str(row.get("branch") or "")
    branch = recorded if is_worker_branch(recorded, worker_session_id) else worker_branch(worker_session_id)
    block = empty_git_block(REMOTE_BRANCH)
    block["branch"] = branch
    project_id = row.get("project_v2_id")
    repo = _base_checkout_path(project_id) if project_id else None
    if not repo:
        block["reason"] = "The project's checkout is gone from this worker, so nothing was pushed."
        return block
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", worker_session_id):
        block["reason"] = "Invalid worker identity for a dedicated branch; nothing was pushed."
        return block
    base = base_commit if isinstance(base_commit, str) and _SHA.fullmatch(base_commit) else _branch_base(repo, branch)
    if not base:
        block["reason"] = f"Could not tell which commit {branch} started from, so nothing was pushed."
        return block
    pushed = checkout_transfer.push_task_result(repo, branch, base)
    block.update({key: pushed[key] for key in ("base", "head", "commits", "pushed", "remote", "reason")})
    path = row.get("worktree_path")
    if path and os.path.isdir(path):
        block["uncommitted_files"] = checkout_transfer.uncommitted_files(path) or 0
    return block


def fetch_worker_commits(parent_row, worker_session_id: str, block: Mapping[str, Any]) -> Dict[str, Any]:
    """Parent side: bring a remote worker's pushed branch into this project.

    ``block`` is the validated git block from its report. With commits on
    origin, the branch is fetched into a local ``chore/task-<id>`` so ``git log``
    works here; only refs change. With no commits, the branch the parent
    published at dispatch is removed from origin while it still points at its
    base. Returns ``fetched``, ``released`` and a plain ``reason`` when it was
    not fetched. Never raises for Git failures.
    """
    from app.core import checkout_transfer, project_resolver

    outcome: Dict[str, Any] = {"fetched": False, "released": False, "reason": None}
    branch = block.get("branch")
    if (block.get("mode") != REMOTE_BRANCH or not isinstance(branch, str)
            or not is_worker_branch(branch, worker_session_id)):
        return outcome
    row = dict(parent_row or {})
    project = project_resolver.resolve_project_v2(row) if (row.get("project_v2_id") or row.get("project_id")) else None
    repo = _base_checkout_path(project["id"]) if project else None
    if not repo:
        outcome["reason"] = "This project is not checked out on this worker, so the branch was not fetched here."
        return outcome
    base, head = block.get("base"), block.get("head")
    try:
        if not block.get("commits") and base and head == base:
            from app.db import remote_tasks

            dispatch = remote_tasks.get_dispatch(worker_session_id) or {}
            published = dispatch.get("published_base")
            # The receiver may fork from a newer default tip. Without the
            # dispatch receipt we cannot know which SHA we published.
            if not isinstance(published, str) or not _SHA.fullmatch(published):
                outcome["reason"] = "The dispatch published base is unavailable; the remote branch was left alone."
                return outcome
            expected = published
            released = checkout_transfer.delete_untouched_task_branch(repo, branch, expected)
            outcome["released"] = bool(released.get("deleted"))
            outcome["reason"] = released.get("reason")
            return outcome
        if not block.get("pushed") or not head:
            return outcome
        checkout_transfer.fetch_task_result(repo, branch, head, block.get("remote"))
    except ValueError as exc:
        outcome["reason"] = str(exc)
        return outcome
    outcome["fetched"] = True
    return outcome
