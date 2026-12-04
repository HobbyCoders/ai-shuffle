"""Git-ops claim loop — this install's executor for the ``git_ops`` queue.

The mirror image of :mod:`app.core.turn_claim`, one layer down: where that loop
claims *turns* placed on this runner, this one claims *git operations* targeted
at this runner. When install A's UI creates a worktree session for install B, A
cannot touch B's disk (there is no device-to-device HTTP in this cluster), so it
writes a ``queued`` ``ensure_worktree`` row into the shared database. B's copy of
this loop notices it, claims it with a single conditional UPDATE, runs
``checkout_manager.ensure_checkout`` locally, and records the resulting path (or
the failure) back on the row.

**Poll-only by design.** Unlike ``turn_claim`` there is no
NOTIFY wake here: git ops are rare, not latency-critical, and the one place
where latency WOULD matter — the first turn of a freshly created remote worktree
session racing this loop — is covered by the spawn path's INLINE claim in
:mod:`app.core.query_options`, which claims and executes a matching queued op
itself rather than waiting for a tick. That inline claim and this loop compete
for the same row through ``git_ops.claim_op``; the database picks one winner.

Started from ``startup.install_v2_turns_wiring``, stopped from
``startup.shutdown_services`` — the same lifecycle as the turn-claim loop.

**No private timer.** ``start()`` registers two passes — the claim poll and
the daily retention purge — on the shared background sweep driver in
:mod:`app.core.turn_claim`, instead of spawning two asyncio tasks of its own.
The claim cadence is unchanged (5s) whenever the install registry shows a peer,
and stretches to the single-install cadence when it does not; :func:`kick` runs
the pass immediately for a seam that just enqueued a local op.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
import weakref
from typing import Any, Dict, Optional

from app.core.config import settings

logger = logging.getLogger(__name__)

# Correctness cadence — mirrors turn_claim's ≥5s slow poll (OD-1).
CLAIM_POLL_SECONDS = 5.0

# refresh_status is serial with ensure_worktree on claim_once. Cap so a
# Devices refresh cannot starve first-turn checkout materialization.
REFRESH_STATUS_MAX_CHECKOUTS = 3
REFRESH_STATUS_DEADLINE_SECONDS = 20.0

# Daily sweep of the durable carrier tables. Kept on
# this loop because it is the only always-on background loop this feature owns.
SWEEP_INTERVAL_SECONDS = 24 * 60 * 60
RETENTION_DAYS = 7



# ---------------------------------------------------------------------------
# Executors
# ---------------------------------------------------------------------------

class NewBranchExistsError(RuntimeError):
    """A "create new branch" op named a branch another request already owns."""


# Serializes the exists-check + mint for one (project, branch) on this install:
# the claim loop and spawn-path inline claims run ops on different threads.
# Weak values: an entry lives only while an op holds or awaits it.
_NEW_BRANCH_LOCKS: weakref.WeakValueDictionary[tuple, threading.Lock] = (
    weakref.WeakValueDictionary()
)
_NEW_BRANCH_LOCKS_GUARD = threading.Lock()


def _new_branch_lock(project_v2_id: str | None, branch: str | None) -> threading.Lock:
    key = (project_v2_id or "", branch or "")
    with _NEW_BRANCH_LOCKS_GUARD:
        lock = _NEW_BRANCH_LOCKS.get(key)
        if lock is None:
            lock = _NEW_BRANCH_LOCKS[key] = threading.Lock()
        return lock


def _record_checkout_state(
    project_v2_id: str, path: str, branch: Optional[str]
) -> None:
    """Stamp ``head_sha``/``dirty`` onto a checkout row.

    The ONLY git subprocesses added for git-state live here, called from
    ``ensure_worktree`` and ``refresh_status``. Spawn, heartbeat, and git-state
    GET stay subprocess-free.

    Best-effort by construction: ANY failure (git missing, repo in a weird
    state, DB hiccup) is swallowed with a debug log. Populating a display field
    must never turn a successful checkout into a failed op.
    """
    from app.core.config import settings
    from app.core.git_service import git_service
    from app.core.git_worktree_ops import repo_worktree_lock
    from app.db import checkouts as checkouts_db

    try:
        rev = git_service._run_git(path, ["rev-parse", "HEAD"], timeout=10)
        head_sha = rev.stdout.strip() if rev.returncode == 0 else None

        st = git_service._run_git(path, ["status", "--porcelain"], timeout=15)
        dirty = bool(st.stdout.strip()) if st.returncode == 0 else None

        if head_sha is None and dirty is None:
            return
        with repo_worktree_lock(path):
            git_service.require_complete_worktree(path)
            checkouts_db.upsert_checkout(
                project_v2_id,
                settings.effective_instance_id,
                path,
                branch=branch or None,
                head_sha=head_sha,
                dirty=dirty,
            )
    except Exception:  # noqa: BLE001 — display metadata, never the op's problem.
        logger.debug(
            "git_ops: head_sha/dirty capture skipped for %s", path, exc_info=True
        )


def execute_ensure_worktree(op_row: Dict[str, Any]) -> Dict[str, Any]:
    """Run one claimed ``ensure_worktree`` op on THIS install (sync).

    Returns the result payload to record on the row. Raises on a hard failure so
    the caller can settle the op as ``error`` with the message — a swallowed
    exception here would leave the op looking successful with no checkout.

    Shared verbatim by the claim loop and the spawn-path inline claim, so both
    routes produce identical side effects and identical ``result`` shapes.
    """
    from app.core import checkout_manager
    from app.db import git_ops as git_ops_db
    from app.db import projects_v2

    # Heartbeat before git so a live add past a few minutes is not stale.
    git_ops_db.touch_op(op_row["id"])

    params = op_row.get("params") or {}
    branch = params.get("branch")
    project_v2_id = op_row.get("project_v2_id")

    project = projects_v2.get_project_v2(project_v2_id) if project_v2_id else None
    if not project:
        raise RuntimeError(
            f"ensure_worktree: unknown project_v2 {project_v2_id!r}"
        )

    checkout_manager.require_worktree_project(project)
    if params.get("create_new_branch"):
        # A "new" branch must really be new (#1528), exactly like local intake:
        # minting a name that already exists here would bind this session to
        # whatever checkout that branch already has — another session's tree.
        # The one exception is the SAME request retried (this session, or this
        # op when no session id was sent): it minted the branch already and
        # must still succeed, as ``ensure_checkout`` alone always did.
        owner = str(params.get("session_id") or op_row["id"])
        with _new_branch_lock(project_v2_id, branch):
            if checkout_manager.local_branch_exists(
                project, branch
            ) and checkout_manager.new_branch_owner(project, branch) != owner:
                raise NewBranchExistsError(
                    checkout_manager.new_branch_exists_detail(branch)
                )
            checkout_manager.record_new_branch_owner(project, branch, owner)
            path = checkout_manager.ensure_checkout(
                project,
                branch,
                base_branch=params.get("base_branch"),
                create_new_branch=True,
                raise_add_errors=True,
            )
    else:
        path = checkout_manager.ensure_checkout(
            project,
            branch,
            base_branch=params.get("base_branch"),
            create_new_branch=False,
            raise_add_errors=True,
        )
    if not path:
        # Actual worktree-add failures raise WorktreeAddError from ensure_checkout;
        # only an unavailable base/branch reaches this generic diagnosis.
        raise RuntimeError(
            f"Branch '{branch}' could not be materialized on this device "
            f"(no base checkout here, or the branch exists neither locally nor "
            f"on origin)."
        )
    _record_checkout_state(project_v2_id, path, branch)
    return {"path": path, "branch": branch}


def execute_refresh_status(op_row: Dict[str, Any]) -> Dict[str, Any]:
    """Stamp head_sha/dirty on this runner's active checkouts (sync, partial ok).

    Caps at ``REFRESH_STATUS_MAX_CHECKOUTS`` and
    ``REFRESH_STATUS_DEADLINE_SECONDS`` wall clock, then returns ``done`` with
    whatever finished. Missing directories are skipped without counting against
    the cap. One op = one runner — never fan-out.
    """
    from app.db import checkouts as checkouts_db

    params = op_row.get("params") or {}
    project_v2_id = op_row.get("project_v2_id")
    want_branch = params.get("branch") or None
    me = settings.effective_instance_id

    if not project_v2_id:
        return {"refreshed": 0, "skipped": 0}

    matching = []
    for row in checkouts_db.list_checkouts(project_v2_id):
        if row.get("runner_id") != me:
            continue
        if (row.get("status") or "active") != "active":
            continue
        if want_branch is not None and (row.get("branch") or None) != want_branch:
            continue
        matching.append(row)

    # Cap would otherwise always stamp the same oldest-created rows.
    matching.sort(key=lambda r: str(r.get("updated_at") or ""))

    deadline = time.monotonic() + REFRESH_STATUS_DEADLINE_SECONDS
    n = 0
    skipped = 0
    for row in matching:
        if n >= REFRESH_STATUS_MAX_CHECKOUTS:
            skipped += 1
            continue
        if time.monotonic() > deadline:
            skipped += 1
            continue
        path = row.get("path") or ""
        if not os.path.isdir(path):
            continue
        _record_checkout_state(project_v2_id, path, row.get("branch"))
        n += 1
    return {"refreshed": n, "skipped": skipped}


def execute_setup_project(op_row: Dict[str, Any]) -> Dict[str, Any]:
    """Clone (or adopt, or create) a project folder and register it here.

    See :mod:`app.core.project_setup`. Claimed ops of this kind run in their
    own background task (``claim_once`` hands them to ``project_setup.spawn``)
    so a long clone never delays ``ensure_worktree``.
    """
    from app.core import project_setup

    return project_setup.execute_setup(op_row)


_EXECUTORS = {
    "ensure_worktree": execute_ensure_worktree,
    "refresh_status": execute_refresh_status,
    "setup_project": execute_setup_project,
}

# Ops that run detached from the claim pass (long, cancellable work).
_BACKGROUND_OPS = frozenset({"setup_project"})


async def run_op(op_row: Dict[str, Any]) -> None:
    """Execute an ALREADY-CLAIMED op and settle it (``done`` or ``error``).

    Never raises: the op row is the record, and a settle failure must not take
    the loop down with it.
    """
    from app.db import git_ops as git_ops_db

    op_id = op_row["id"]
    executor = _EXECUTORS.get(op_row.get("op") or "")
    if executor is None:
        await asyncio.to_thread(
            git_ops_db.fail_op, op_id, f"unknown git op {op_row.get('op')!r}"
        )
        return
    try:
        result = await asyncio.to_thread(executor, op_row)
    except Exception as exc:  # noqa: BLE001 — the failure belongs on the row.
        logger.warning("git_ops: op %s failed: %s", op_id, exc, exc_info=True)
        try:
            await asyncio.to_thread(
                git_ops_db.fail_op, op_id, str(exc), code=getattr(exc, "error_code", None)
            )
        except Exception:  # noqa: BLE001
            logger.warning("git_ops: could not record failure for %s", op_id, exc_info=True)
        return
    try:
        await asyncio.to_thread(git_ops_db.complete_op, op_id, result)
    except Exception:  # noqa: BLE001
        logger.warning("git_ops: could not record result for %s", op_id, exc_info=True)


# ---------------------------------------------------------------------------
# The loop
# ---------------------------------------------------------------------------

def _expire_stale_queued(me: str) -> bool:
    """Settle stale queued ops (sync). An expired first clone hides its
    provisional project like any other failed one. Returns whether a project
    setup expired, so the caller announces the change."""
    from app.db import git_ops as git_ops_db

    expired = [r for r in git_ops_db.expire_stale_queued(me) if r.get("op") in _BACKGROUND_OPS]
    if expired:
        from app.core import project_setup

        for row in expired:
            project_setup.hide_failed_first_clone(row)
    return bool(expired)


async def claim_once() -> int:
    """One claim pass. Returns the number of ops actually executed.

    Never raises: every op is handled independently so one bad row (a deleted
    project, a broken repo) cannot starve the rest.
    """
    me = settings.effective_instance_id
    try:
        from app.db import git_ops as git_ops_db

        try:
            # A queued op never claimed within its age limit is stuck: settle it.
            if await asyncio.to_thread(_expire_stale_queued, me):
                from app.core import project_setup

                project_setup.emit_changed()
        except Exception:  # noqa: BLE001 - never let expiry stop the claims
            logger.warning("git_ops: expiring stale queued ops failed", exc_info=True)
        queued = await asyncio.to_thread(git_ops_db.list_queued_for_runner, me)
    except Exception:  # noqa: BLE001
        logger.warning("git_ops: queued read failed", exc_info=True)
        return 0

    executed = 0
    for row in queued:
        try:
            claimed = await asyncio.to_thread(git_ops_db.claim_op, row["id"], me)
        except Exception:  # noqa: BLE001
            logger.debug("git_ops: claim failed for %s", row["id"], exc_info=True)
            continue
        if claimed is None:
            # Lost the race (the spawn-path inline claim, or a duplicate loop).
            continue
        logger.info(
            "git_ops: claimed %s (%s) on %s", claimed["id"], claimed.get("op"), me
        )
        if claimed.get("op") in _BACKGROUND_OPS:
            from app.core import project_setup

            project_setup.spawn(claimed)
            executed += 1
            continue
        await run_op(claimed)
        executed += 1
    return executed


def sweep_once(*, stop=None) -> Dict[str, int]:
    """Purge terminal git_ops rows and stale upload blobs (sync)."""
    from app.db import git_ops as git_ops_db
    from app.db import upload_blobs as upload_blobs_db

    from app.db import project_setup as project_setup_db

    return {
        "git_ops": git_ops_db.purge_terminal(RETENTION_DAYS, stop=stop),
        "upload_blobs": upload_blobs_db.purge_old(RETENTION_DAYS, stop=stop),
        "project_setup_requests": project_setup_db.purge_settled(RETENTION_DAYS),
    }


def start() -> None:
    """Register this install's git-ops passes on the shared sweep driver.

    The claim poll and the daily retention purge are
    :class:`app.core.turn_claim.SweepPass` entries on the one background driver
    (no private asyncio tasks), which keeps their cadences (5s claim / 24h purge)
    when peer installs exist and stretches the claim poll to the single-install
    cadence when the registry shows none.

    Neither pass is NOTIFY-driven: git ops are rare and not latency-critical,
    and the one case where latency WOULD matter — the first turn of a freshly
    created remote worktree session — is claimed inline by the spawn path in
    ``app.core.query_options``. An enqueue seam that wants immediate execution
    can call :func:`kick`.
    """
    from app.core import turn_claim

    turn_claim.register_pass("git_ops", claim_once, CLAIM_POLL_SECONDS)
    turn_claim.register_pass(
        "git_ops_retention", _sweep_pass, SWEEP_INTERVAL_SECONDS
    )
    # Cross-worker project setup: sends requests that waited for an offline
    # worker, and settles setups a restart interrupted.
    from app.core import project_setup

    project_setup.start_dispatch_pass()
    logger.info(
        "git_ops: registered (poll every %ss, runner=%s)",
        int(CLAIM_POLL_SECONDS), settings.effective_instance_id,
    )


def kick() -> None:
    """Run the git-ops claim pass on the next event-loop tick.

    Latency escape hatch for an enqueue seam that has just written a ``queued``
    row targeted at THIS install (``app/api/cluster.py`` refresh-status,
    ``app/api/sessions_worktree.py`` ensure-worktree). Purely optional: without
    it the row is picked up on the next scheduled pass.
    """
    from app.core import turn_claim

    turn_claim.kick("git_ops")


async def _sweep_pass() -> None:
    """Daily purge of the durable carrier tables, as a sweep pass.

    Belt to the DB-maintenance task's own 7-day cleanup
    (``run_database_maintenance``) — either one alone is sufficient, and both
    are idempotent deletes.

    Returns None deliberately: the driver reads a truthy pass result as "peer
    work exists, re-check the install registry", and deleting our own expired
    rows is not evidence of a peer.
    """
    from app.db.async_database import run_maintenance
    purged = await run_maintenance(sweep_once)
    if any(purged.values()):
        logger.info("git_ops: swept %s", purged)


async def stop() -> None:
    """Unregister the git-ops passes (idempotent).

    The driver itself is owned by ``turn_claim`` and stopped there; removing the
    passes here means a restart inside the same process re-registers cleanly.
    """
    try:
        from app.core import turn_claim

        turn_claim.unregister_pass("git_ops")
        turn_claim.unregister_pass("git_ops_retention")
        from app.core import project_setup

        project_setup.stop_dispatch_pass()
        await project_setup.cancel_all()
    except Exception:  # noqa: BLE001 — teardown must never raise.
        logger.debug("git_ops: unregister failed during shutdown", exc_info=True)
