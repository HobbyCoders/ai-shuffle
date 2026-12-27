"""
Git management API routes

Provides endpoints for git repository operations including:
- Repository status and diff stats
- Branch management (list, create, delete, checkout)
- Worktree management (list, delete, file browsing)
- Commit, push, and commit graph visualization
- AI-powered commit message and PR description generation
- Fetch from remote

Sub-modules:
- git_helpers: Thread pool, request coalescing, path utilities
- git_worktrees: Worktree list/get/delete/reopen and file browsing endpoints
- git_ai: AI-powered commit message, PR description, and branch name generation
"""

import asyncio
import logging
import subprocess
import time
from pathlib import Path
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Depends, Request, status

from app.core.config import settings
from app.core.detached_tasks import spawn_detached
from app.core.git_commit_ops import StashRefused
from app.core.git_service import classify_clone_url, git_service
from app.core.git_base_diff import BaseReviewUnavailable
from app.core.git_diff_ops import diff_totals
from app.core.scrub import redact_url_credentials, strip_url_userinfo
from app.db import database
from app.db.async_database import run_sync
from app.api.git_owner import checkout_probe_error, session_git_action
from app.api.auth import require_auth, get_api_user_from_request
from app.api.common import check_project_access, is_path_served

# Import from sub-modules
from app.api.git_helpers import (
    run_git,
    shared_git_read,
    get_project_path,
    get_working_dir_async,
    get_session_review_working_dir_async,
    stage_and_commit,
    ensure_git_repository_record,
    peek_repo_record_cache,
    _CACHE_MISS,
)

# Re-exported: tests/api/test_git.py imports it from here.
from app.api.git_worktrees import _convert_worktree_to_info  # noqa: F401

# Import sub-routers
from app.api import git_worktrees as _git_worktrees_mod
from app.api import git_ai as _git_ai_mod

logger = logging.getLogger(__name__)

_GIT_INIT_CANCEL_WAIT_SECONDS = 5.0

router = APIRouter(prefix="/api/v1/projects/{project_id}/git", tags=["Git"])

# Include sub-routers (no extra prefix — they share the same base path)
router.include_router(_git_worktrees_mod.router)
router.include_router(_git_ai_mod.router)


# =============================================================================
# Request/Response Models (extracted to app.api.schemas.git)
# =============================================================================

from app.api.schemas.git import (  # noqa: E402
    BranchInfo,
    BranchListResponse,
    CreateBranchRequest,
    CheckoutRequest,
    CommitInfo,
    CommitGraphResponse,
    StagedFile,
    GitStatusResponse,
    FetchResponse,
    OperationResponse,
    DiffStatsResponse,
    CommitRequest,
    CommitResponse,
    PushRequest,
    PullRequest,
    PullResponse,
    InitRepoRequest,
    InitRepoResponse,
    CloneRepoRequest,
    CloneRepoResponse,
    FileChangeInfo,
    ChangedFilesResponse,
    FileDiffRequest,
    FileDiffResponse,
    StageRequest,
    UnstageRequest,
    DiscardRequest,
)


# =============================================================================
# Endpoints
# =============================================================================

def _repo_record(working_dir: str, project_id: str):
    return ensure_git_repository_record(project_id, working_dir)


def _status_scope(working_dir: str):
    from app.api.git_owner import _enclosing_repository, _is_plain_project_folder

    plain = _is_plain_project_folder(working_dir)
    return plain, None if plain else _enclosing_repository(working_dir)


@router.get("/status", response_model=GitStatusResponse)
@session_git_action
async def get_git_status(
    request: Request,
    project_id: str,
    worktree_id: Optional[str] = None,
    session_id: Optional[str] = None,
    token: str = Depends(require_auth)
):
    """
    Get git repository status for a project or worktree.

    Returns current branch, uncommitted changes, and sync status with remote.
    worktree_id or session_id selects the session's own checkout directory.
    """
    check_project_access(request, project_id)

    # A v2 branch session has session_id but no legacy worktree_id. Resolve
    # its own checkout, just like diff-stats and the other git endpoints.
    # An unavailable checkout is an error, never a confirmed plain folder.
    # Never fall back to another checkout or recreate it from this read.
    if worktree_id or session_id:
        # Preserve the resolver's missing-checkout reason and 409.
        working_dir = await get_working_dir_async(project_id, worktree_id, session_id)
    else:
        working_dir = get_project_path(project_id, allow_missing=True)
        if working_dir is None:
            raise HTTPException(409, "This project has no local checkout. Restore it or select a worker with a checkout.")

    # Check permissions and nesting on each poll, even before serving a cached status.
    try:
        plain_folder, enclosing = await shared_git_read(_status_scope, working_dir)
    except (OSError, subprocess.SubprocessError) as exc:
        raise checkout_probe_error(exc) from exc
    if plain_folder:
        return GitStatusResponse(is_git_repo=False)
    if enclosing:
        # A warm cwd cache must not turn a damaged session worktree into an
        # enclosing-project notice after its own .git marker disappears.
        session = await run_sync(database.get_session, session_id) if session_id else None
        if worktree_id or (session and (session.get("branch") or session.get("worktree_branch"))):
            raise HTTPException(503, "The bound checkout no longer has its own Git repository. Restore it before using Git actions.")
        return GitStatusResponse(is_git_repo=True, enclosing_repository_root=enclosing,
                                 mutations_blocked=True)

    status_data = await shared_git_read(git_service.get_status, working_dir)
    if not status_data.get("is_git_repo", False):
        raise HTTPException(503, "Git could not read the checkout's repository status. Check its Git metadata and access permissions.")

    # Convert staged files to proper format
    staged_files = [
        StagedFile(file=s["file"], status=s["status"])
        for s in status_data.get("staged", [])
    ]

    # A cached repository record needs no GitPool slot.
    repo = peek_repo_record_cache(project_id)
    if repo is _CACHE_MISS:
        repo = await shared_git_read(_repo_record, working_dir, project_id)

    from app.core.git_activity import git_target_mutations_blocked
    blocked = await run_sync(git_target_mutations_blocked, project_id, working_dir)
    return GitStatusResponse(
        mutations_blocked=blocked,
        is_git_repo=status_data.get("is_git_repo", False),
        current_branch=status_data.get("current_branch"),
        is_detached=status_data.get("is_detached", False),
        head_commit=status_data.get("head_commit"),
        remote_url=strip_url_userinfo(status_data.get("remote_url")),
        is_clean=status_data.get("is_clean", True),
        staged=staged_files,
        modified=status_data.get("modified", []),
        untracked=status_data.get("untracked", []),
        ahead=status_data.get("ahead", 0),
        behind=status_data.get("behind", 0),
        differs_from_base=status_data.get("differs_from_base", False),
        matches_base_tree=status_data.get("matches_base_tree"),
        unpushed=status_data.get("unpushed"),
        conflicts=status_data.get("conflicts", []),
        repository_id=repo["id"] if repo else None,
        default_branch=repo["default_branch"] if repo else None,
        github_repo_name=repo["github_repo_name"] if repo else None,
        last_synced_at=str(repo["last_synced_at"]) if repo and repo["last_synced_at"] else None
    )


def _initial_commit_name() -> str:
    from app.core.owner_introduction import effective
    from app.db import owner_state as assistant

    account = assistant.get_account() or {}
    name = effective(account.get("introduction")).get("preferred_name")
    return name.strip() if isinstance(name, str) and name.strip() else "AI Shuffle"


@router.post("/init", response_model=InitRepoResponse)
@session_git_action
async def init_repository(
    request: Request,
    project_id: str,
    body: InitRepoRequest,
    session_id: str | None = None,
    token: str = Depends(require_auth)
):
    """
    Initialize a new git repository for a project.

    Optionally creates an initial commit and/or a GitHub repository with remote.
    """
    check_project_access(request, project_id)
    working_dir = await get_working_dir_async(project_id, session_id=session_id)

    # Fail before creating local metadata when a requested GitHub action cannot run.
    if body.create_github_repo and body.github_repo_name:
        from app.core.github_service import github_service

        if not await asyncio.to_thread(github_service.is_authenticated):
            raise HTTPException(
                status_code=400,
                detail="GitHub CLI is not authenticated. Run 'gh auth login' in your terminal first."
            )

    # Guard: don't re-init an existing repo
    if await run_git(git_service.is_git_repo, working_dir):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Project is already a git repository"
        )

    # Claim metadata atomically: concurrent requests and pre-existing (even
    # invalid) .git entries must never be reinitialized or removed by rollback.
    git_dir = Path(working_dir) / ".git"
    try:
        git_dir.mkdir()
    except FileExistsError:
        raise HTTPException(status_code=400, detail="Project already contains Git metadata")
    metadata = git_dir.lstat()
    metadata_identity = (metadata.st_dev, metadata.st_ino)
    pending_step = None
    keep_local = False

    async def init_step(runner, fn, *args, keep_on_success=False, **kwargs):
        # Shield the executor's asyncio wrapper, not just the request. The thread
        # itself cannot be cancelled, and must settle before metadata is removed.
        nonlocal pending_step

        async def execute():
            nonlocal keep_local
            result = await runner(fn, *args, **kwargs)
            if keep_on_success and result:
                keep_local = True
            return result

        pending_step = spawn_detached(execute(), name=f"git-init:{project_id}")
        return await asyncio.shield(pending_step)

    try:
        # Step 1: git init
        success = await init_step(run_git,
            git_service.init_repo, working_dir, default_branch=body.default_branch
        )
        if not success:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to initialize git repository"
            )

        github_repo_url = None
        github_full_name = None

        # Step 2: Optional initial commit
        if body.create_initial_commit:
            staged = await init_step(run_git, git_service.stage_files, working_dir, ["."])
            if not staged:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Failed to stage files for initial commit"
                )
            fallback_name = await init_step(run_sync, _initial_commit_name)
            committed, commit_err = await init_step(run_git,
                git_service.commit, working_dir, "Initial commit",
                allow_empty=True,
                fallback_identity=(fallback_name, "noreply@ai-shuffle.invalid"),
            )
            if not committed:
                detail = f"Failed to create initial commit: {commit_err or 'git commit failed'}"
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail=detail
                )

        # Step 3: Optional GitHub repo creation
        if body.create_github_repo and body.github_repo_name:
            repo_info = await init_step(run_git,
                github_service.create_repo,
                name=body.github_repo_name,
                private=body.github_private,
                keep_on_success=True,
            )
            if not repo_info:
                raise HTTPException(
                    status_code=500,
                    detail=f"Failed to create GitHub repository '{body.github_repo_name}'. Check logs for details."
                )

            github_repo_url = repo_info['url']
            github_full_name = repo_info['full_name']
            clone_url = repo_info['clone_url']

            # Add remote origin
            result = await init_step(run_git,
                git_service._run_git,
                working_dir,
                ["remote", "add", "origin", clone_url],
                timeout=10
            )
            if result.returncode != 0:
                raise HTTPException(
                    status_code=500,
                    detail=(f"Created {github_full_name} on GitHub, but linking origin failed: "
                            f"{redact_url_credentials(result.stderr)}. The local repository was kept.")
                )

            # Push initial commit if we made one
            if body.create_initial_commit:
                push_success, push_error = await init_step(run_git,
                    git_service.push,
                    working_dir,
                    remote="origin",
                    branch=body.default_branch,
                    set_upstream=True
                )
                if not push_success:
                    raise HTTPException(
                        status_code=500,
                        detail=(f"Created and linked {github_full_name} on GitHub, but the push failed: "
                                f"{redact_url_credentials(push_error or 'Unknown error')}. "
                                "Push again from the Git panel.")
                    )

        # Step 4: Create database record
        repo = await init_step(run_git, ensure_git_repository_record, project_id, working_dir)

        # Update record with GitHub info if we created a repo
        if github_full_name and repo and repo.get("id"):
            remote_url = await init_step(run_git, git_service.get_remote_url, working_dir)
            await init_step(run_sync,
                database.update_git_repository,
                repo["id"],
                remote_url=strip_url_userinfo(remote_url),
                github_repo_name=github_full_name,
            )

        message = "Git repository initialized"
        if body.create_initial_commit:
            message += " with initial commit"
        if github_repo_url:
            message += f" and linked to {github_full_name}"

        return InitRepoResponse(
            success=True,
            message=message,
            repository_id=repo["id"] if repo else None,
            github_repo_url=github_repo_url,
            github_repo_name=github_full_name,
        )
    except BaseException as exc:
        settled = pending_step is None or not pending_step.cancelled()
        if pending_step is not None and not pending_step.done():
            try:
                await asyncio.wait_for(asyncio.shield(pending_step), _GIT_INIT_CANCEL_WAIT_SECONDS)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                settled = False
            except BaseException:
                # The operation finished with an error; preserve the request's
                # original error/cancellation, but it is now safe to clean up.
                pass
        if settled and not keep_local:
            try:
                await init_step(run_git, git_service.rollback_init, working_dir, metadata_identity)
            except Exception as rollback_error:
                logger.exception("Failed to roll back Git initialization at %s", working_dir)
                if isinstance(exc, HTTPException):
                    exc.detail = f"{exc.detail}. Git metadata rollback failed: {rollback_error}"
        elif not settled:
            logger.warning("Keeping Git metadata at %s: initialization operation is still running", working_dir)
        raise


def _local_clone_source_served(source: str, working_dir: str) -> bool:
    """True when a local clone source resolves inside a served project root."""
    path = Path(source)
    if not path.is_absolute():
        # git resolves a relative source against its cwd, the clone target.
        path = Path(working_dir) / path
    return is_path_served(path, settings.effective_workspace_dir)


async def _authorize_clone_source(request: Request, working_dir: str, clone_url: str) -> None:
    """Refuse a clone source the caller may not read (400).

    Remote HTTPS/SSH URLs are open to everyone. A local path or ``file://`` URL
    would copy a repository from this server's disk: API keys never get one
    (a project-scoped key could otherwise take another project's history), and
    the owner only from inside the workspace or a registered project folder,
    the same roots the file routes serve.
    """
    kind, detail = classify_clone_url(clone_url)
    if kind == "remote":
        return
    if kind == "invalid":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)
    if get_api_user_from_request(request):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="API keys can clone only HTTPS or SSH remotes",
        )
    if not await run_sync(_local_clone_source_served, detail, working_dir):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A local clone source must be inside the workspace or a project folder",
        )


@router.post("/clone", response_model=CloneRepoResponse)
@session_git_action
async def clone_repository(
    request: Request,
    project_id: str,
    body: CloneRepoRequest,
    session_id: str | None = None,
    token: str = Depends(require_auth)
):
    """
    Clone a remote repository into a project's working directory.

    The project directory must not already be a git repository.
    """
    check_project_access(request, project_id)
    working_dir = await get_working_dir_async(project_id, session_id=session_id)
    await _authorize_clone_source(request, working_dir, body.clone_url)

    # Guard: don't clone into an existing repo
    if await run_git(git_service.is_git_repo, working_dir):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Project is already a git repository"
        )

    # Ensure directory exists
    working_path = Path(working_dir)
    working_path.mkdir(parents=True, exist_ok=True)

    # Clone
    success, error = await run_git(
        git_service.clone_repo, working_dir, body.clone_url
    )
    if not success:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to clone repository: {redact_url_credentials(error or '')}"
        )

    # Create database record
    repo = await run_git(ensure_git_repository_record, project_id, working_dir)

    # Update record with remote info from cloned repo
    if repo and repo.get("id"):
        remote_url = await run_git(git_service.get_remote_url, working_dir)
        current_branch = await run_git(git_service.get_current_branch, working_dir)
        await run_sync(
            database.update_git_repository,
            repo["id"],
            remote_url=strip_url_userinfo(remote_url),
            default_branch=current_branch or "main",
        )

    return CloneRepoResponse(
        success=True,
        message=f"Repository cloned from {redact_url_credentials(body.clone_url)}",
        repository_id=repo["id"] if repo else None,
    )


def _branch_inventory(working_dir: str, include_remote: bool):
    if not git_service.is_git_repo(working_dir):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Project is not a git repository")
    branches = git_service.list_branches(working_dir, include_remote=include_remote)
    return branches, git_service.get_current_branch(working_dir)


@router.get("/branches", response_model=BranchListResponse)
@session_git_action
async def list_branches(
    request: Request,
    project_id: str,
    include_remote: bool = True,
    worktree_id: Optional[str] = None,
    session_id: Optional[str] = None,
    token: str = Depends(require_auth)
):
    """
    List all branches in the repository.

    Args:
        project_id: Project ID
        include_remote: Include remote tracking branches (default: true)
        worktree_id: Optional worktree ID - marks the worktree's branch as current
    """
    check_project_access(request, project_id)
    working_dir = await get_working_dir_async(project_id, worktree_id, session_id)

    branches, current_branch = await shared_git_read(_branch_inventory, working_dir, include_remote)

    # Enrich with worktree associations from database. The repo lookup and its
    # worktree fan-out are a contiguous read pair — one hop, not two.
    def _worktree_branch_map() -> dict[str, str]:
        """branch_name -> worktree_id for this project's repository."""
        mapping: dict[str, str] = {}
        repo = database.get_git_repository_by_project(project_id)
        if repo:
            for wt in database.get_worktrees_for_repository(repo["id"]):
                if wt.get("branch_name"):
                    mapping[wt["branch_name"]] = wt["id"]
        return mapping

    worktree_branch_map = await run_sync(_worktree_branch_map)

    branch_infos = [
        BranchInfo(
            name=b["name"],
            is_current=b["is_current"],
            is_remote=b["is_remote"],
            remote=b.get("remote"),
            remote_branch=b.get("remote_branch"),
            commit=b.get("commit"),
            commit_message=b.get("commit_message"),
            upstream=b.get("upstream"),
            ahead=b.get("ahead", 0),
            behind=b.get("behind", 0),
            has_worktree=b["name"] in worktree_branch_map,
            worktree_id=worktree_branch_map.get(b["name"])
        )
        for b in branches
    ]

    return BranchListResponse(
        branches=branch_infos,
        current_branch=current_branch
    )


@router.post("/branches", response_model=OperationResponse)
@session_git_action
async def create_branch(
    request: Request,
    project_id: str,
    body: CreateBranchRequest,
    session_id: str | None = None,
    token: str = Depends(require_auth)
):
    """
    Create a new branch.

    Args:
        project_id: Project ID
        body: Branch creation request with name and optional start point
    """
    check_project_access(request, project_id)
    working_dir = await get_working_dir_async(project_id, session_id=session_id)

    if not await run_git(git_service.is_git_repo, working_dir):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Project is not a git repository"
        )

    # Validate branch name doesn't have invalid characters
    invalid_chars = [" ", "~", "^", ":", "\\", "?", "*", "[", "..", "@{"]
    for char in invalid_chars:
        if char in body.name:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid branch name: contains '{char}'"
            )

    success = await run_git(
        git_service.create_branch, working_dir, body.name, start_point=body.start_point
    )

    if not success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Failed to create branch '{body.name}'. Branch may already exist or start point is invalid."
        )

    return OperationResponse(
        success=True,
        message=f"Created branch '{body.name}'"
    )


@router.delete("/branches/{branch_name:path}", response_model=OperationResponse)
@session_git_action
async def delete_branch(
    request: Request,
    project_id: str,
    branch_name: str,
    force: bool = False,
    session_id: str | None = None,
    token: str = Depends(require_auth)
):
    """
    Delete a branch.

    Args:
        project_id: Project ID
        branch_name: Name of the branch to delete
        force: Force delete even if not fully merged
    """
    check_project_access(request, project_id)
    working_dir = await get_working_dir_async(project_id, session_id=session_id)

    if not await run_git(git_service.is_git_repo, working_dir):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Project is not a git repository"
        )

    # Don't allow deleting current branch
    current = await run_git(git_service.get_current_branch, working_dir)
    if current == branch_name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot delete the currently checked out branch"
        )

    success = await run_git(
        git_service.delete_branch, working_dir, branch_name, force=force
    )

    if not success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Failed to delete branch '{branch_name}'. It may not exist or is not fully merged (use force=true)."
        )

    return OperationResponse(
        success=True,
        message=f"Deleted branch '{branch_name}'"
    )


@router.post("/checkout", response_model=OperationResponse)
@session_git_action
async def checkout_branch(
    request: Request,
    project_id: str,
    body: CheckoutRequest,
    worktree_id: Optional[str] = None,
    session_id: Optional[str] = None,
    token: str = Depends(require_auth)
):
    """
    Checkout a branch or commit.

    Args:
        project_id: Project ID
        body: Checkout request with ref (branch name or commit SHA)
        worktree_id: If provided, returns error (checkout not allowed in worktrees)
    """
    check_project_access(request, project_id)

    # Checkout is not allowed in worktrees - they are bound to their branch
    if worktree_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot checkout branches in a worktree. Worktrees are bound to their branch."
        )

    working_dir = get_project_path(project_id)

    if not await run_git(git_service.is_git_repo, working_dir):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Project is not a git repository"
        )

    # Check for uncommitted changes (untracked files don't block checkout).
    # When auto_stash is requested, stash them before checking out instead of
    # raising a 409 (mirrors the pull endpoint's auto_stash behavior).
    status_data = await run_git(git_service.get_status, working_dir)
    has_uncommitted = (
        status_data.get("staged") or
        status_data.get("modified") or
        status_data.get("conflicts")
    )
    if has_uncommitted:
        if not body.auto_stash:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot checkout: you have uncommitted changes. Commit or stash them first."
            )
        try:
            stashed = await run_git(
                git_service.stash_push, working_dir, f"auto-stash before checkout {body.ref}"
            )
        except StashRefused as e:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=f"Cannot checkout: {e}"
            ) from e
        if not stashed:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot checkout: failed to stash your uncommitted changes."
            )

    success = await run_git(git_service.checkout, working_dir, body.ref)

    if not success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Failed to checkout '{body.ref}'. It may not exist."
        )

    # Broadcast branch_changed for cross-device sync
    api_user = get_api_user_from_request(request)
    user_id = api_user["id"] if api_user else "admin"
    try:
        from app.core.sync_engine import sync_engine
        await sync_engine.broadcast_branch_changed(
            user_id=user_id,
            project_id=project_id,
            branch_name=body.ref
        )
    except Exception as e:
        logger.warning(f"Failed to broadcast branch change: {e}")

    message = (
        f"Stashed changes and checked out '{body.ref}'"
        if (has_uncommitted and body.auto_stash)
        else f"Checked out '{body.ref}'"
    )
    return OperationResponse(
        success=True,
        message=message
    )


@router.get("/graph", response_model=CommitGraphResponse)
@session_git_action
async def get_commit_graph(
    request: Request,
    project_id: str,
    limit: int = 100,
    branch: Optional[str] = None,
    session_id: str | None = None,
    token: str = Depends(require_auth)
):
    """
    Get commit graph data for visualization.

    Args:
        project_id: Project ID
        limit: Maximum number of commits to return (default: 100)
        branch: Filter to specific branch (default: all branches)
    """
    check_project_access(request, project_id)
    working_dir = await get_working_dir_async(project_id, session_id=session_id)

    if not await run_git(git_service.is_git_repo, working_dir):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Project is not a git repository"
        )

    # Cap limit to prevent excessive data
    limit = min(limit, 500)

    commits = await run_git(
        git_service.get_commit_graph, working_dir, limit=limit, branch=branch
    )

    commit_infos = [
        CommitInfo(
            sha=c["sha"],
            short_sha=c["short_sha"],
            message=c["message"],
            author=c["author"],
            author_email=c["author_email"],
            timestamp=c["timestamp"],
            parents=c["parents"],
            refs=c["refs"]
        )
        for c in commits
    ]

    return CommitGraphResponse(
        commits=commit_infos,
        total=len(commit_infos)
    )


@router.post("/fetch", response_model=FetchResponse)
@session_git_action
async def fetch_from_remote(
    request: Request,
    project_id: str,
    remote: str = "origin",
    worktree_id: Optional[str] = None,
    session_id: Optional[str] = None,
    token: str = Depends(require_auth)
):
    """
    Fetch from remote repository.

    Args:
        project_id: Project ID
        remote: Remote name (default: origin)
        worktree_id: Optional worktree ID (fetch works from any worktree)
    """
    check_project_access(request, project_id)
    working_dir = await get_working_dir_async(project_id, worktree_id, session_id)

    if not await run_git(git_service.is_git_repo, working_dir):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Project is not a git repository"
        )

    # Validate remote name to prevent argument injection
    import re
    if not re.match(r'^[a-zA-Z0-9._-]+$', remote):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid remote name"
        )

    success = await run_git(git_service.fetch, working_dir, remote=remote)

    # Update last_synced_at if we have a repository record.
    # Read-decide-write kept atomic in ONE hop: the lookup and the stamp must
    # not be split, or a repo record deleted between them would be re-stamped
    # (or the write aimed at a row that no longer exists).
    if success:
        def _stamp_synced():
            repo = database.get_git_repository_by_project(project_id)
            if repo:
                database.update_git_repository_synced(repo["id"])

        await run_sync(_stamp_synced)

    if not success:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed to fetch from remote '{remote}'. Check network connection and authentication."
        )

    # Fetch inline git state for instant frontend update
    inline_status = await run_git(git_service.get_status, working_dir)

    return FetchResponse(
        success=True,
        message=f"Fetched from '{remote}'",
        status=inline_status,
    )


# =============================================================================
# Diff Stats, Commit, Push Endpoints
# =============================================================================

@router.get("/diff-stats", response_model=DiffStatsResponse)
@session_git_action
async def get_diff_stats(
    request: Request,
    project_id: str,
    include_unstaged: bool = True,
    worktree_id: Optional[str] = None,
    session_id: Optional[str] = None,
    token: str = Depends(require_auth)
):
    """
    Get diff statistics (lines added/removed).

    Args:
        project_id: Project ID
        include_unstaged: Include unstaged changes (default: true)
        worktree_id: Optional worktree ID to get diff stats for worktree
    """
    check_project_access(request, project_id)

    # Gracefully handle missing project during startup race
    if worktree_id or session_id:
        working_dir = await get_working_dir_async(project_id, worktree_id, session_id)
    else:
        working_dir = get_project_path(project_id, allow_missing=True)
        if working_dir is None:
            return DiffStatsResponse(additions=0, deletions=0, files_changed=0)

    rows = await shared_git_read(git_service.get_per_file_diff_stats, working_dir, include_unstaged)
    return DiffStatsResponse(**diff_totals(rows))


# =============================================================================
# Changed Files & File-Level Operations
# =============================================================================

@router.get("/changed-files", response_model=ChangedFilesResponse, response_model_exclude_none=True)
@session_git_action
async def get_changed_files(
    request: Request,
    project_id: str,
    worktree_id: Optional[str] = None,
    session_id: Optional[str] = None,
    scope: Literal["working", "base"] = "working",
    token: str = Depends(require_auth),
):
    """
    Get all changed files with per-file diff stats.

    Returns files grouped by category (staged, modified, untracked, conflict)
    with per-file addition/deletion counts for display in the changed files panel.
    Scope base includes committed task work and requires a session checkout.
    """
    check_project_access(request, project_id)
    if scope == "base":
        working_dir = await get_session_review_working_dir_async(
            project_id, worktree_id, session_id,
        )
        try:
            return ChangedFilesResponse(**await run_git(
                git_service.get_base_changed_files, working_dir,
            ))
        except BaseReviewUnavailable as exc:
            raise HTTPException(409, str(exc)) from exc
    working_dir = await get_working_dir_async(project_id, worktree_id, session_id)

    git_status, per_file_stats = await asyncio.gather(
        shared_git_read(git_service.get_status, working_dir),
        shared_git_read(git_service.get_per_file_diff_stats, working_dir, True),
    )

    if not git_status.get("is_git_repo"):
        return ChangedFilesResponse(files=[])

    # Preserve one row per status category, with both sides of the index
    # merged for each path. The numstat snapshot is shared; never mutate it.
    stats_by_file: dict[str, dict] = {}
    for row in per_file_stats:
        stats = stats_by_file.setdefault(row["file"], {"additions": 0, "deletions": 0, "is_binary": False})
        stats["additions"] += row["additions"]
        stats["deletions"] += row["deletions"]
        stats["is_binary"] |= row["is_binary"]

    def tracked(path, code, category):
        return FileChangeInfo(file=path, status=code, category=category, **stats_by_file.get(path, {}))

    files = [tracked(path, "U", "conflict") for path in git_status.get("conflicts", [])]
    for entry in git_status.get("staged", []):
        if isinstance(entry, dict):
            files.append(tracked(entry["file"], entry.get("status", "M"), "staged"))
        else:
            files.append(tracked(entry, "M", "staged"))
    files.extend(tracked(path, "M", "modified") for path in git_status.get("modified", []))

    # Only the panel needs the contents of untracked directories.
    untracked = git_status.get("untracked", [])
    if any(entry.endswith("/") for entry in untracked):
        untracked = await shared_git_read(git_service.expand_untracked_dirs, working_dir, tuple(untracked))
    files.extend(FileChangeInfo(file=path, status="?", category="untracked") for path in untracked)

    return ChangedFilesResponse(
        files=files,
        total_additions=sum(f.additions for f in files),
        total_deletions=sum(f.deletions for f in files),
    )


@router.post("/file-diff", response_model=FileDiffResponse, response_model_exclude_none=True)
@session_git_action
async def get_file_diff(
    request: Request,
    project_id: str,
    body: FileDiffRequest,
    worktree_id: Optional[str] = None,
    session_id: Optional[str] = None,
    token: str = Depends(require_auth),
):
    """
    Get unified diff for a single file.

    Uses POST to avoid URL-encoding issues with file paths.
    Fetches lazily (on user click), not pre-loaded.
    """
    check_project_access(request, project_id)
    if body.scope == "base":
        working_dir = await get_session_review_working_dir_async(
            project_id, worktree_id, session_id,
        )
        try:
            return FileDiffResponse(**await run_git(
                git_service.get_base_file_diff, working_dir, body.file_path,
            ))
        except BaseReviewUnavailable as exc:
            raise HTTPException(409, str(exc)) from exc
    working_dir = await get_working_dir_async(project_id, worktree_id, session_id)

    result = await run_git(
        git_service.get_file_diff,
        working_dir, body.file_path, body.staged,
    )

    return FileDiffResponse(
        file=result["file"],
        diff=result["diff"],
        is_binary=result.get("is_binary", False),
        truncated=result.get("truncated", False),
    )


@router.post("/stage", response_model=OperationResponse)
@session_git_action
async def stage_files(
    request: Request,
    project_id: str,
    body: StageRequest,
    worktree_id: Optional[str] = None,
    session_id: Optional[str] = None,
    token: str = Depends(require_auth),
):
    """Stage specific files for commit."""
    check_project_access(request, project_id)
    working_dir = await get_working_dir_async(project_id, worktree_id, session_id)

    success = await run_git(git_service.stage_files, working_dir, body.files)

    if not success:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to stage files",
        )

    # Return fresh status + diff stats for instant UI update
    new_status = await run_git(git_service.get_status, working_dir)
    new_diff_stats = await run_git(git_service.get_diff_stats, working_dir)

    return OperationResponse(
        success=True,
        message=f"Staged {len(body.files)} file(s)",
        status=new_status,
        diff_stats=new_diff_stats,
    )


@router.post("/unstage", response_model=OperationResponse)
@session_git_action
async def unstage_files(
    request: Request,
    project_id: str,
    body: UnstageRequest,
    worktree_id: Optional[str] = None,
    session_id: Optional[str] = None,
    token: str = Depends(require_auth),
):
    """Unstage specific files (remove from index, keep working tree changes)."""
    check_project_access(request, project_id)
    working_dir = await get_working_dir_async(project_id, worktree_id, session_id)

    success = await run_git(git_service.unstage_files, working_dir, body.files)

    if not success:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to unstage files",
        )

    new_status = await run_git(git_service.get_status, working_dir)
    new_diff_stats = await run_git(git_service.get_diff_stats, working_dir)

    return OperationResponse(
        success=True,
        message=f"Unstaged {len(body.files)} file(s)",
        status=new_status,
        diff_stats=new_diff_stats,
    )


@router.post("/discard", response_model=OperationResponse)
@session_git_action
async def discard_changes(
    request: Request,
    project_id: str,
    body: DiscardRequest,
    worktree_id: Optional[str] = None,
    session_id: Optional[str] = None,
    token: str = Depends(require_auth),
):
    """
    Discard changes for specific files.

    Routes to appropriate git command based on file status:
    - modified: git checkout -- <file>
    - staged: git reset + git checkout
    - untracked: delete from disk (ignored files and other checkouts stay)
    """
    check_project_access(request, project_id)
    working_dir = await get_working_dir_async(project_id, worktree_id, session_id)

    success, failed, reasons = await run_git(
        git_service.discard_changes,
        working_dir, body.files, body.file_statuses,
    )

    if not success:
        told = list(dict.fromkeys(reasons.values()))
        if len(told) > 3:
            told = told[:3] + [f"{len(told) - 3} more entries were kept too."]
        unexplained = [f for f in failed if f not in reasons]
        if unexplained:
            told.insert(0, f"Failed to discard some files: {', '.join(unexplained)}" + ("." if told else ""))
        msg = " ".join(told)
    else:
        msg = f"Discarded changes in {len(body.files)} file(s)"

    new_status = await run_git(git_service.get_status, working_dir)
    new_diff_stats = await run_git(git_service.get_diff_stats, working_dir)

    return OperationResponse(
        success=success,
        message=msg,
        status=new_status,
        diff_stats=new_diff_stats,
    )


async def _switch_to_new_branch_for_commit(
    request: Request,
    project_id: str,
    working_dir: str,
    name: str,
    worktree_id: Optional[str],
    session_id: Optional[str],
) -> None:
    """Move a base checkout onto a fresh branch before "Commit on new branch".

    Only the project's base checkout may switch: a worktree, or a session bound
    to a recorded branch, stays on that branch (switching it would orphan the
    binding), so those are refused rather than silently committing elsewhere.
    """
    if worktree_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This worktree is bound to its branch. Start a new session on a new branch instead.",
        )
    if session_id:
        session = await run_sync(database.get_session, session_id)
        bound = (session or {}).get("branch") or (session or {}).get("worktree_branch")
        if bound:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"This session is bound to '{bound}'. Start a new session on a new branch instead.",
            )
    ok, error = await run_git(git_service.switch_to_new_branch, working_dir, name)
    if not ok:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error)
    api_user = get_api_user_from_request(request)
    try:
        from app.core.sync_engine import sync_engine
        await sync_engine.broadcast_branch_changed(
            user_id=api_user["id"] if api_user else "admin",
            project_id=project_id,
            branch_name=name,
        )
    except Exception as e:  # noqa: BLE001 — the switch already happened
        logger.warning(f"Failed to broadcast branch change: {e}")


@router.post("/commit", response_model=CommitResponse)
@session_git_action
async def create_commit(
    request: Request,
    project_id: str,
    body: CommitRequest,
    worktree_id: Optional[str] = None,
    session_id: Optional[str] = None,
    token: str = Depends(require_auth)
):
    """
    Create a commit.

    Optionally stages all changes (including unstaged) before committing.
    When worktree_id is provided, commits in the worktree directory.
    """
    t_start = time.perf_counter()
    check_project_access(request, project_id)
    working_dir = await get_working_dir_async(project_id, worktree_id, session_id)

    if not await run_git(git_service.is_git_repo, working_dir):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Project is not a git repository"
        )

    if body.new_branch:
        await _switch_to_new_branch_for_commit(request, project_id, working_dir, body.new_branch, worktree_id, session_id)

    # Stage (optionally) and commit via the shared helper so this endpoint and
    # the Ship-It flow enforce identical staging / "no staged changes" rules.
    t_commit_start = time.perf_counter()
    success, sha_or_error, reason = await stage_and_commit(
        working_dir, body.message, body.include_unstaged
    )
    t_commit_ms = (time.perf_counter() - t_commit_start) * 1000

    if not success:
        if reason == "stage_failed":
            detail = "Failed to stage files"
        elif reason == "no_staged":
            detail = "No staged changes to commit"
        else:
            detail = f"Failed to create commit: {sha_or_error or 'unknown error'}"
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)

    commit_sha = sha_or_error
    from app.api.git_operations import _invalidate_pr_state_cache
    _invalidate_pr_state_cache(working_dir)

    # Fetch inline git state for instant frontend update
    t_refresh_start = time.perf_counter()
    inline_status = await run_git(git_service.get_status, working_dir)
    inline_diff = await run_git(git_service.get_diff_stats, working_dir)
    t_refresh_ms = (time.perf_counter() - t_refresh_start) * 1000

    t_total_ms = (time.perf_counter() - t_start) * 1000
    logger.info(
        f"[ship-it-timing] commit project={project_id} "
        f"total={t_total_ms:.0f}ms stage_commit={t_commit_ms:.0f}ms "
        f"refresh={t_refresh_ms:.0f}ms"
    )

    return CommitResponse(
        success=True,
        message=f"Created commit {commit_sha}" if commit_sha else "Created commit",
        commit_sha=commit_sha,
        status=inline_status,
        diff_stats=inline_diff,
    )


@router.post("/push", response_model=OperationResponse)
@session_git_action
async def push_commits(
    request: Request,
    project_id: str,
    body: PushRequest,
    worktree_id: Optional[str] = None,
    session_id: Optional[str] = None,
    token: str = Depends(require_auth)
):
    """
    Push commits to remote.

    When worktree_id is provided, pushes from the worktree directory.
    """
    t_start = time.perf_counter()
    check_project_access(request, project_id)
    working_dir = await get_working_dir_async(project_id, worktree_id, session_id)

    if not await run_git(git_service.is_git_repo, working_dir):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Project is not a git repository"
        )

    # Get current branch if not specified
    branch = body.branch
    if not branch:
        branch = await run_git(git_service.get_current_branch, working_dir)
        if not branch:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Could not determine current branch"
            )

    t_push_start = time.perf_counter()
    success, error_msg = await run_git(
        git_service.push,
        working_dir,
        remote=body.remote,
        branch=branch,
        set_upstream=body.set_upstream,
        force=body.force,
    )
    t_push_ms = (time.perf_counter() - t_push_start) * 1000

    if not success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=error_msg or "Failed to push commits"
        )

    from app.api.git_operations import _invalidate_pr_state_cache
    _invalidate_pr_state_cache(working_dir)

    # Fetch inline git state for instant frontend update
    t_refresh_start = time.perf_counter()
    inline_status = await run_git(git_service.get_status, working_dir)
    t_refresh_ms = (time.perf_counter() - t_refresh_start) * 1000

    t_total_ms = (time.perf_counter() - t_start) * 1000
    logger.info(
        f"[ship-it-timing] push project={project_id} branch={branch} "
        f"total={t_total_ms:.0f}ms git_push={t_push_ms:.0f}ms "
        f"refresh={t_refresh_ms:.0f}ms"
    )

    return OperationResponse(
        success=True,
        message=f"Pushed to {body.remote}/{branch}",
        status=inline_status,
    )


# =============================================================================
# Pull Endpoint
# =============================================================================

@router.post("/pull", response_model=PullResponse)
@session_git_action
async def pull_from_remote(
    request: Request,
    project_id: str,
    body: PullRequest,
    worktree_id: Optional[str] = None,
    session_id: Optional[str] = None,
    token: str = Depends(require_auth)
):
    """
    Pull from remote (fetch + merge/rebase).

    Fetches from the remote, then merges or rebases. If merge conflicts are
    detected, the operation is auto-aborted and conflicted files are returned.

    Args:
        project_id: Project ID
        body: Pull request with remote and strategy
        worktree_id: Optional worktree ID
    """
    check_project_access(request, project_id)
    working_dir = await get_working_dir_async(project_id, worktree_id, session_id)

    if not await run_git(git_service.is_git_repo, working_dir):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Project is not a git repository"
        )

    # Check for uncommitted changes (allow if auto_stash is enabled)
    status_data = await run_git(git_service.get_status, working_dir)
    if not status_data["is_clean"] and not body.auto_stash:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot pull: you have uncommitted changes. Commit or stash them first."
        )

    success, error_msg, conflicts, target = await run_git(
        git_service.pull,
        working_dir,
        remote=body.remote,
        strategy=body.strategy,
        auto_stash=body.auto_stash,
    )

    if not success:
        return PullResponse(
            success=False,
            message=error_msg or "Failed to pull",
            target=target,
            conflicts=conflicts,
            has_conflicts=len(conflicts) > 0
        )

    # Fetch inline git state for instant frontend update
    inline_status = await run_git(git_service.get_status, working_dir)
    inline_diff = await run_git(git_service.get_diff_stats, working_dir)

    return PullResponse(
        success=True,
        message=error_msg or f"Pulled from {target} using {body.strategy}",
        warning=bool(error_msg),
        target=target,
        status=inline_status,
        diff_stats=inline_diff,
    )
