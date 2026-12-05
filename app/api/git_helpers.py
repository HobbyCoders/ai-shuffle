"""
Git helper utilities shared across git sub-modules.

Provides the dedicated git thread pool, request coalescing, path resolution,
and repository record management used by git.py, git_worktrees.py, and git_ai.py.
"""

import asyncio
import concurrent.futures
from contextvars import ContextVar
import time
import uuid
import logging
from typing import Any, Callable, Dict, Optional, Tuple

from fastapi import HTTPException, status

from app.core.git_service import git_service
from app.core.github_service import CACHE_MISS, TTLCache
from app.core.project_utils import get_worktree_working_dir
from app.core.scrub import strip_url_userinfo
from app.db import database
from app.api.common import resolve_project_path

logger = logging.getLogger(__name__)

# Set only by authenticated, allowlisted project Git dispatch after resolving
# a runner-local checkout. Never populated from a caller-supplied path.
_worker_checkout_scope: ContextVar[Optional[Tuple[str, str]]] = ContextVar("worker_git_checkout", default=None)


# =============================================================================
# Dedicated Git Thread Pool & Request Coalescing
# =============================================================================
# Git subprocess calls (git status, git diff, etc.) are I/O-heavy and can take
# 5-10+ seconds on large repos.  Running them in the default asyncio executor
# starves other async work.  A dedicated pool with a small worker count also
# prevents concurrent git calls from competing for the same index.lock.

_git_executor = concurrent.futures.ThreadPoolExecutor(
    max_workers=4,
    thread_name_prefix="git-worker",
)


async def run_git(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run a blocking git function in the dedicated git thread pool.

    Supports keyword arguments via functools.partial (run_in_executor only
    accepts positional args natively).
    """
    import functools

    loop = asyncio.get_running_loop()

    # Track queue depth and timing for slowdown diagnostics
    pending = _git_executor._work_queue.qsize()
    fn_name = getattr(fn, '__name__', str(fn))
    if pending > 2:
        logger.warning(f"[GitPool] queue depth={pending} before running {fn_name}")

    start = time.monotonic()
    try:
        if kwargs:
            fn = functools.partial(fn, *args, **kwargs)
            result = await loop.run_in_executor(_git_executor, fn)
        else:
            result = await loop.run_in_executor(_git_executor, fn, *args)
        elapsed = time.monotonic() - start
        if elapsed > 5.0:
            logger.warning(f"[GitPool] {fn_name} took {elapsed:.1f}s (queue_depth_at_submit={pending})")
        return result
    except Exception:
        elapsed = time.monotonic() - start
        logger.warning(f"[GitPool] {fn_name} FAILED after {elapsed:.1f}s")
        raise


class _RequestCoalescer:
    """Coalesce concurrent requests for the same key into a single execution.

    When multiple polls arrive while a git operation is already in-flight,
    they all await the SAME future instead of queuing more thread-pool work.
    This is the primary mechanism that prevents thread-pool saturation.
    """

    def __init__(self) -> None:
        self._in_flight: Dict[str, asyncio.Future] = {}

    async def get_or_run(
        self, key: str, fn: Callable[..., Any], *args: Any
    ) -> Any:
        """Return an in-flight result if one exists, otherwise execute *fn*."""
        if key in self._in_flight:
            return await self._in_flight[key]

        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        self._in_flight[key] = future

        try:
            result = await run_git(fn, *args)
            future.set_result(result)
            return result
        except Exception as exc:
            future.set_exception(exc)
            raise
        finally:
            self._in_flight.pop(key, None)


_coalescer = _RequestCoalescer()


# =============================================================================
# Helper Functions
# =============================================================================

async def stage_and_commit(
    working_dir: str, message: str, include_unstaged: bool
) -> Tuple[bool, Optional[str], Optional[str]]:
    """Stage (optionally everything) and commit — shared by the ``/commit``
    endpoint and the Ship-It flow so both enforce the same rules.

    When *include_unstaged* is True, stages all changes first. When False,
    requires pre-staged changes (mirrors ``create_commit``'s "no staged changes"
    validation) instead of silently producing an empty commit.

    Returns ``(ok, sha_or_error, reason)``:
    * success -> ``(True, <commit sha>, None)``
    * failure -> ``(False, <error or None>, reason)`` where reason is one of
      ``"stage_failed"``, ``"no_staged"``, ``"commit_failed"`` so each caller can
      map it to its own error surface (HTTP 400 vs. an op step error).
    """
    if include_unstaged:
        if not await run_git(git_service.stage_files, working_dir, ["."]):
            return False, None, "stage_failed"
    else:
        status_data = await run_git(git_service.get_status, working_dir)
        if not status_data.get("staged"):
            return False, None, "no_staged"

    ok, sha_or_error = await run_git(git_service.commit, working_dir, message)
    if not ok:
        return False, sha_or_error, "commit_failed"
    return True, sha_or_error, None


def get_project_path(project_id: str, allow_missing: bool = False) -> Optional[str]:
    """Get the filesystem path for a project, honouring the worker checkout scope."""
    scoped = _worker_checkout_scope.get()
    if scoped is not None:
        if scoped[0] != project_id:
            raise HTTPException(403, "Project does not match selected worker checkout")
        return scoped[1]
    result = resolve_project_path(
        project_id, check_access=False, allow_missing=allow_missing
    )
    return str(result) if result is not None else None


# ---------------------------------------------------------------------------
# Working-directory resolution (cached)
# ---------------------------------------------------------------------------
# Resolving (project_id, worktree_id, session_id) -> checkout path costs 1-2
# synchronous DB round trips plus a filesystem stat, and every hot git endpoint
# does it on every poll (~2s cadence per open tab). The mapping is
# stable for the lifetime of a session, so it is cached with a short TTL and an
# explicit invalidation hook for the flows that change it.
_WORKING_DIR_TTL = 30.0
# A resolution that FELL BACK to the project path because the session's checkout
# does not exist yet is provisional — the checkout may be materialized moments
# later — so it is held only briefly.
_WORKING_DIR_FALLBACK_TTL = 5.0

_working_dir_cache = TTLCache(
    ttl=_WORKING_DIR_TTL, max_entries=512, name="working-dir"
)


class SessionCheckoutUnavailable(HTTPException):
    """The session has no existing local checkout; writes must remain blocked."""


#: ``error_code`` of the 409 for a session checkout this worker is still
#: creating (#1342).
CHECKOUT_PREPARING = "checkout_preparing"
#: ``error_code`` of the 409 for a session checkout that does not exist on
#: this worker right now (often a settled chat whose checkout was reclaimed).
#: An expected state, not a failure: the chat's next turn prepares it.
CHECKOUT_ABSENT = "checkout_absent"
CHECKOUT_STATES = frozenset({CHECKOUT_PREPARING, CHECKOUT_ABSENT})
#: ``error_code`` of the 409 for a chat whose own new-branch checkout failed
#: (#2045): a real failure that will not change by asking again, not a state.
CHECKOUT_REFUSED = "checkout_refused"


def own_worker_name() -> Optional[str]:
    """This worker's display name in the network, or ``None`` without one."""
    try:
        from app.network import engine

        ctx = engine.context()
        member = ctx.member(ctx.device_id) if ctx else None
        return (member.name or None) if member else None
    except Exception:  # noqa: BLE001 - a name is cosmetic; never fail a read for it
        logger.debug("Could not read this worker's display name", exc_info=True)
        return None


def checkout_state_detail(code: str, worker_name: Optional[str], *, fallback: str = "this device") -> dict:
    """The structured 409 detail for an expected checkout state.

    ``worker_name`` is the worker that owns the chat's checkout; ``error`` stays
    a readable string for clients that only show text.
    """
    where = worker_name or fallback
    if code == CHECKOUT_PREPARING:
        text = f"This chat's checkout on {where} is still being set up."
    else:
        text = (f"This chat's checkout lives on {where}. It isn't set up there right now; "
                "the next time the chat runs, it will try to set it up.")
    return {"error_code": code, "error": text, "worker_name": worker_name}


def _checkout_being_prepared(session: dict) -> bool:
    """Whether a live ``ensure_worktree`` op on this worker targets the
    session's project and branch: its checkout is coming, not missing.

    Never raises: a failed lookup answers "no", the plain unavailable 409.
    """
    try:
        from app.core.config import settings
        from app.core.project_resolver import _effective_branch
        from app.db import git_ops as git_ops_db

        branch = _effective_branch(session)
        if not branch:
            return False
        # A queued op past its age limit is stuck, not coming: answer absent
        # (the chat's next turn claims it inline) instead of a wait without end.
        return git_ops_db.find_matching(
            settings.effective_instance_id, session.get("project_v2_id"), "ensure_worktree", branch,
            skip_stale_queued=True,
        ) is not None
    except Exception:  # noqa: BLE001
        logger.debug("ensure_worktree lookup failed for session %s", session.get("id"), exc_info=True)
        return False


_OWN_FAILED_FALLBACK = (
    "This chat's new branch could not be created on this device. Nothing ran, and this chat "
    "will not use another chat's checkout. Start a new chat with a different branch name."
)


def _own_new_branch_state(session: dict) -> Optional[Tuple[str, str]]:
    """Whether this chat's own new-branch checkout is not done, read the way
    its turns read it (``query_options.own_new_branch_refusal``, #2045).

    ``("failed", refusal text)``, ``("preparing", "")`` while a fresh op is
    queued or running, or ``("absent", "")`` when the op is stale (a crashed
    claim past its heartbeat cutoff, or queued past its age limit): nothing is
    preparing it now, and the chat's next turn deals with it. None when the
    chat has no such op, it is done, or the lookup failed. Until it is done, a
    checkout already on that branch is ANOTHER chat's.
    """
    try:
        from app.core.config import settings
        from app.core.query_options import own_new_branch_refusal
        from app.db import git_ops as git_ops_db

        branch = session.get("branch") or session.get("worktree_branch")
        if not session.get("id") or not branch:
            return None
        own = git_ops_db.latest_session_op(settings.effective_instance_id, "ensure_worktree", session.get("id"))
        if own is None or (own.get("params") or {}).get("branch") != branch or own.get("status") == "done":
            return None
        if own.get("status") in ("queued", "running"):
            return ("absent", "") if git_ops_db.is_stale_inflight(own) else ("preparing", "")
        # Failed: the turn's own words (a second read, only on this rare path).
        refusal = own_new_branch_refusal(session)
        return "failed", str(refusal) if refusal is not None else _OWN_FAILED_FALLBACK
    except Exception:  # noqa: BLE001
        logger.debug("new-branch op lookup failed for session %s", session.get("id"), exc_info=True)
        return None


def _refuse_for_own_new_branch(session: dict) -> None:
    """Raise the typed 409 while this chat's own new-branch op is not done.

    Until it is done, a checkout already on that branch is ANOTHER chat's, so
    no Git read or action of this chat may resolve to it. A failed op is final
    (``checkout_refused``, the turn's own words, #2045): a viewer stops polling.
    A queued or running one is ``checkout_preparing``; a stale one is
    ``checkout_absent`` (the chat's next turn deals with it).
    """
    own = _own_new_branch_state(session) if session.get("project_v2_id") else None
    if own is None:
        return
    name = own_worker_name()
    if own[0] == "failed":
        text = own[1].replace(" on this device", f" on {name}") if name else own[1]
        raise SessionCheckoutUnavailable(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error_code": CHECKOUT_REFUSED, "error": text, "worker_name": name},
        )
    code = CHECKOUT_PREPARING if own[0] == "preparing" else CHECKOUT_ABSENT
    raise SessionCheckoutUnavailable(
        status_code=status.HTTP_409_CONFLICT, detail=checkout_state_detail(code, name),
    )


def _resolve_working_dir(
    project_id: str,
    worktree_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> Tuple[str, bool]:
    """Uncached resolution. Returns ``(path, resolved_from_checkout)``.

    Blocking: reads the database and stats the filesystem.
    """
    session = database.get_session(session_id) if session_id else None
    # Adoption preserves legacy IDs from the original worker. A canonical
    # session must resolve on this runner even if that legacy ID also exists here.
    if worktree_id and not (session and session.get("project_v2_id")):
        worktree = database.get_worktree(worktree_id)
        if not worktree:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Worktree not found: {worktree_id}"
            )
        # The access check covers project_id only; a worktree of another
        # project must not be reachable through it. Same check and error as
        # the worktree routes (git_worktrees._require_worktree_for_project).
        repo = database.get_git_repository_by_project(project_id)
        if not repo or worktree.get("repository_id") != repo["id"]:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Worktree not found in this project: {worktree_id}",
            )
        return get_worktree_working_dir(worktree), True

    if session_id:
        from app.core.project_resolver import resolve_existing_cwd

        if session:
            # Never show (or let Git actions touch) another chat's checkout
            # that holds this chat's not-yet-created new branch.
            _refuse_for_own_new_branch(session)
            cwd = resolve_existing_cwd(session)
            if cwd:
                return cwd, True
            if session.get("project_v2_id"):
                # Both are expected states, typed so a viewer can say where the
                # checkout lives instead of showing an error: a live
                # ensure_worktree op will create it (#1342), or it is absent
                # until the chat's next turn prepares it.
                code = CHECKOUT_PREPARING if _checkout_being_prepared(session) else CHECKOUT_ABSENT
                raise SessionCheckoutUnavailable(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=checkout_state_detail(code, own_worker_name()),
                )

    return get_project_path(project_id), not session_id


def _working_dir_cache_key(
    project_id: str, worktree_id: Optional[str], session_id: Optional[str]
) -> Tuple[str, Optional[str], Optional[str]]:
    return (project_id, worktree_id, session_id)


def _store_working_dir(key, value: str, resolved_from_checkout: bool) -> None:
    _working_dir_cache.set(
        key,
        value,
        ttl=None if resolved_from_checkout else _WORKING_DIR_FALLBACK_TTL,
    )


async def get_session_review_working_dir_async(
    project_id: str,
    worktree_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> str:
    """Resolve only the session checkout; never use legacy/project fallbacks."""
    if not session_id:
        raise HTTPException(400, "Base review requires session_id")

    def resolve():
        from app.core.project_resolver import describe_checkout_mismatch, resolve_existing_cwd

        session = database.get_session(session_id)
        if not session:
            raise HTTPException(404, "Session not found")
        _refuse_for_own_new_branch(session)  # Same guard as every other Git read.
        cwd = resolve_existing_cwd(session)
        if not cwd:
            mismatch = describe_checkout_mismatch(session)
            if mismatch:
                raise SessionCheckoutUnavailable(409, "Base review is unavailable: " + mismatch)
            raise SessionCheckoutUnavailable(
                409, "This session's checkout is not available on this worker.",
            )
        return cwd

    return await asyncio.to_thread(resolve)


async def get_working_dir_async(
    project_id: str,
    worktree_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> str:
    """
    Get the working directory for git operations.

    Resolution order:
    1. A canonical ``session_id`` — this runner's checkout for its project/branch,
       ignoring legacy worktree IDs retained from a previous owner.
    2. ``worktree_id`` — a legacy worktrees row for drafts/pre-v2 sessions.
    3. ``session_id`` — the session resolver's existing checkout.
    Otherwise returns the main project path.

    Results are memoized (see :data:`_WORKING_DIR_TTL`). A cache hit never
    touches a thread; a miss resolves in a worker so the DB round trip and the
    filesystem stat stay off the event loop.
    """
    if _worker_checkout_scope.get() is not None:
        if worktree_id or session_id:
            raise HTTPException(400, "Mixed worker and session checkout scope")
        return get_project_path(project_id)
    key = _working_dir_cache_key(project_id, worktree_id, session_id)
    cached = _working_dir_cache.get_or_miss(key)
    if cached is not CACHE_MISS:
        return cached

    value, from_checkout = await asyncio.to_thread(
        _resolve_working_dir, project_id, worktree_id, session_id
    )
    _store_working_dir(key, value, from_checkout)
    return value


def invalidate_working_dir_cache(
    project_id: Optional[str] = None,
    worktree_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> None:
    """Drop memoized checkout paths.

    Call after anything that moves a session's checkout (worktree create/delete,
    session rebind). With no arguments the whole cache is dropped; otherwise
    only entries matching every supplied component are.
    """
    if project_id is None and worktree_id is None and session_id is None:
        _working_dir_cache.invalidate()
        return

    def matches(key) -> bool:
        p_id, wt_id, s_id = key
        if project_id is not None and p_id != project_id:
            return False
        if worktree_id is not None and wt_id != worktree_id:
            return False
        if session_id is not None and s_id != session_id:
            return False
        return True

    _working_dir_cache.invalidate_where(matches)


# In-memory cache for git repository records to avoid DB+git calls on every poll.
# Maps project_id -> (record, timestamp). TTL = 60s.
_repo_record_cache: Dict[str, Tuple[Optional[dict], float]] = {}
_REPO_RECORD_TTL = 60.0  # seconds

# Sentinel returned by peek_repo_record_cache on a miss. A fresh cache entry may
# legitimately be None (project is not a git repo), so None cannot signal "miss".
_CACHE_MISS = object()


def peek_repo_record_cache(project_id: str) -> Any:
    """Return the cached git_repositories record for *project_id* if still fresh.

    Returns the cached value (which may be ``None`` for a known non-repo) on a
    hit, or the module-level ``_CACHE_MISS`` sentinel when there is no fresh
    entry. This lets hot pollers short-circuit BEFORE submitting a ``run_git``
    job: ``ensure_git_repository_record`` performs the same TTL check, but only
    AFTER the executor has already accepted the job, so a cache hit still burned
    a GitPool queue/worker slot on every /git/status poll (2s cadence).
    """
    cached = _repo_record_cache.get(project_id)
    if cached and (time.monotonic() - cached[1]) < _REPO_RECORD_TTL:
        return cached[0]
    return _CACHE_MISS


def _auto_link_from_repo(project_id: str, repo: Optional[dict]) -> None:
    """Best-effort: keep the project's link_group_id derived from its git remote.

    Called whenever the git_repositories record is touched so same-repo clones on
    other installs group together on the board. Never raises into the caller.
    """
    try:
        from app.core.project_links import maybe_auto_link_project, record_project_remote
        maybe_auto_link_project(project_id, (repo or {}).get("remote_url"))
        # After the link, so the remote lands on the project's current identity.
        record_project_remote(project_id, (repo or {}).get("remote_url"), (repo or {}).get("default_branch"))
    except Exception:  # noqa: BLE001
        logger.debug("auto-link from repo failed for %s", project_id, exc_info=True)


def ensure_git_repository_record(project_id: str, working_dir: str) -> Optional[dict]:
    """
    Ensure a git_repositories record exists for this project if it's a git repo.
    Creates one if needed, returns the record or None if not a git repo.
    Uses an in-memory cache to avoid repeated DB/git calls during polling.
    """
    now = time.monotonic()
    cached = _repo_record_cache.get(project_id)
    if cached and (now - cached[1]) < _REPO_RECORD_TTL:
        return cached[0]

    if not git_service.is_git_repo(working_dir):
        _repo_record_cache[project_id] = (None, now)
        return None

    repo = database.get_git_repository_by_project(project_id)
    # Refresh from Git after the cache expires, even for an existing row. A
    # repository commonly gains its origin only after its first status load.
    # The row (and the 60 s cache the UI reads) never holds a clone token.
    remote_url = strip_url_userinfo(git_service.get_remote_url(working_dir))
    previous_url = (repo or {}).get("remote_url") or ""
    if previous_url and remote_url and previous_url != remote_url:
        # origin/HEAD may still name the previous repository's default.
        from app.core.checkout_manager import revalidate_origin_head
        revalidate_origin_head(working_dir)
    # Only origin's own HEAD may overwrite a stored default; a local
    # main/master guess may label a new record but never replace a stored one.
    # Unknown stays None so the composer says "the default branch", not a
    # made-up "main"; the first new chat asks origin and records its HEAD.
    confirmed_default = git_service.known_default_branch(working_dir, confirmed=True)
    default_branch = confirmed_default or git_service.known_default_branch(working_dir)

    # Try to extract GitHub repo name from URL
    github_repo_name = None
    if remote_url:
        # Handle both HTTPS and SSH URLs
        # https://github.com/owner/repo.git or git@github.com:owner/repo.git
        if "github.com" in remote_url:
            try:
                if remote_url.startswith("git@"):
                    # git@github.com:owner/repo.git
                    github_repo_name = remote_url.split(":")[1].replace(".git", "")
                else:
                    # https://github.com/owner/repo.git
                    parts = remote_url.replace(".git", "").split("github.com/")
                    if len(parts) > 1:
                        github_repo_name = parts[1]
            except (IndexError, ValueError) as e:
                logger.warning(f"Failed to parse GitHub repo name from URL '{remote_url}': {e}")

    if repo:
        # The default branch is refreshed too: a record made with the "main"
        # guess (or before a repository switch) must not keep labelling new
        # chats with a branch the repository doesn't have.
        url_changed = (repo.get("remote_url") or "") != (remote_url or "")
        if url_changed or (confirmed_default and repo.get("default_branch") != confirmed_default):
            repo = database.update_git_repository(
                repo["id"], remote_url=remote_url or "",
                # A new URL never inherits the old repository's default:
                # unknown clears it ("" -> NULL). A same-URL refresh writes
                # only origin's confirmed HEAD.
                default_branch=(default_branch or "") if url_changed else confirmed_default,
                github_repo_name=github_repo_name or "",
            )
        _auto_link_from_repo(project_id, repo)
        _repo_record_cache[project_id] = (repo, now)
        return repo

    repo_id = f"repo-{uuid.uuid4().hex[:12]}"
    # A v2-only session can have a checkout without a legacy projects row.
    # Its Git metadata is still usable; do not insert a dangling foreign key.
    if not database.get_project(project_id):
        return {"id": None, "remote_url": remote_url, "default_branch": default_branch,
                "github_repo_name": github_repo_name, "last_synced_at": None}

    repo = database.create_git_repository(
        repository_id=repo_id,
        project_id=project_id,
        remote_url=remote_url,
        default_branch=default_branch,
        github_repo_name=github_repo_name
    )
    # A concurrent first load may have won the insert; repo is then its row.
    logger.debug(f"Git repository record for project {project_id}: {(repo or {}).get('id')}")
    _auto_link_from_repo(project_id, repo)
    _repo_record_cache[project_id] = (repo, time.monotonic())
    return repo
