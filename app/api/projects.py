"""
Project management API routes
"""

import logging
import os
import shutil
import uuid
from datetime import datetime
from typing import List, Optional, Tuple
from pathlib import Path
from threading import Lock

from fastapi import APIRouter, BackgroundTasks, HTTPException, Depends, status, UploadFile, File, Request, Query, Form
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from app.core.claude_cli_home import is_link
from app.core.models import Project, ProjectCreate, ProjectUpdate
from app.core.config import settings
from app.core.project_utils import enclosing_repo_root, get_project_working_dir, get_project_working_dir_as_path, get_worktree_working_dir, is_absolute_project_path
from app.core.platform import is_local_mode
from app.core import project_removal
from app.db import database
from app.db.async_database import run_sync
from app.api.auth import require_auth, require_admin, get_api_user_from_request
from app.api.common import check_project_access, format_file_size, get_file_extension, api_error_handler, is_path_safe, refuse_indirect_name, require_origin_access
from app.api.sessions_helpers import check_session_access_for_api_user, refuse_owners_worker
from app.api import session_files
from app.network import control
from app.core.project_links import is_link_locked

logger = logging.getLogger(__name__)
_project_creation_lock = Lock()


# File operation request models
class CreateFolderRequest(BaseModel):
    name: str


class RenameRequest(BaseModel):
    new_name: str


class ProjectLinkRequest(BaseModel):
    target_project_id: str

router = APIRouter(prefix="/api/v1/projects", tags=["Projects"])


def _needs_link_backfill(projects: List[dict]) -> List[dict]:
    """The rows a link-group backfill could still fix — a pure, in-memory check.

    Deliberately cheap and query-free: it is what keeps the listing endpoint
    from touching the database at all once every project carries a group (the
    steady state), so the backfill's read + writes never run on the hot path.
    """
    return [
        p for p in projects
        if not p.get("link_group_id") and not is_link_locked(p)
    ]


def _backfill_link_groups(projects: List[dict]) -> None:
    """Best-effort: fill NULL link_group_id from each project's git remote.

    The workspace picker collapses same-repo clones by ``link_group_id``, but
    the auto path only runs when a git-repository record is touched — a fresh
    clone that was never git-polled stays NULL and shows as a duplicate entry.
    Deriving it here keeps the picker list identical to the sessions board.
    Locked rows keep their manual group; failures never break the listing.

    Self-limiting: a derived group is WRITTEN to the row, so that project is
    never pending again — after the one-time derivation the listing issues no
    query and no write at all (see ``_needs_link_backfill``). Synchronous; the
    listing runs it inside its single ``run_sync`` hop, never on the event loop.
    """
    pending = _needs_link_backfill(projects)
    if not pending:
        return
    try:
        from app.core.project_remote import identity_for_remote

        remotes = database.get_remote_urls_for_projects([p["id"] for p in pending])
        for project in pending:
            group_id = (identity_for_remote(remotes.get(project["id"])) or (None,))[0]
            if group_id:
                written = database.set_project_link_group(project["id"], group_id)
                project["link_group_id"] = group_id
                # The write touched updated_at: the listing's folder_revision
                # must come from the row as written, not the one read before.
                if written:
                    project.update(written)
    except Exception:  # noqa: BLE001 — listing must never fail on the backfill
        logger.debug("link_group_id backfill failed", exc_info=True)


def normalize_docker_path(path: str) -> str:
    """
    In Docker mode, convert absolute workspace paths to relative paths.

    The DirectoryBrowser returns absolute paths (e.g., /workspace/my-project)
    even in Docker mode. This helper strips the workspace prefix so downstream
    validation treats them as workspace-relative paths.

    Returns the original path unchanged in local mode or if the path is not
    within the workspace directory.
    """
    if not is_absolute_project_path(path) or is_local_mode():
        return path

    workspace = settings.effective_workspace_dir.resolve()
    try:
        resolved = Path(path).resolve()
        rel = resolved.relative_to(workspace)
        # POSIX separators: relative workspace paths are stored in the shared DB
        # and must resolve identically on every install, including non-Windows.
        return rel.as_posix() if str(rel) != "." else ""
    except ValueError:
        # Path is outside workspace — return as-is and let validation reject it
        return path


def validate_project_path(path: str, allow_create: bool = False) -> Path:
    """
    Validate a project path.

    In Docker mode: path must be within the workspace boundary. Absolute paths
                    that resolve inside the workspace are accepted and converted
                    to relative paths automatically.
    In local mode: absolute paths are allowed (pointing anywhere on disk),
                   relative paths are resolved within workspace.

    If allow_create=True, non-existent directories are permitted (caller will create them).
    """
    # In Docker mode, normalize absolute workspace paths to relative
    path = normalize_docker_path(path)

    if is_absolute_project_path(path):
        # Absolute paths only allowed in local mode
        if not is_local_mode():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Absolute paths are not allowed in Docker mode"
            )
        full_path = Path(path).resolve()
        if full_path.exists() and not full_path.is_dir():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Path is not a directory: {path}"
            )
        if not allow_create and not full_path.exists():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Directory does not exist: {path}"
            )
        return full_path

    # Relative path - resolve within workspace and enforce boundary
    # The effective workspace (the one chosen during setup), not the start-up
    # value: project_utils resolves stored relative paths against it too.
    workspace = settings.effective_workspace_dir.resolve()
    full_path = (workspace / path).resolve()

    try:
        full_path.relative_to(workspace)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Path escapes workspace boundary"
        )

    if full_path.exists() and not full_path.is_dir():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Path is not a directory: {path}"
        )
    return full_path


def refuse_nested_repository(full_path: Path) -> None:
    """A project is one Git repository operated from its root: refuse a folder
    inside a repository and name the root to add instead. A repository root
    and a folder in no repository are accepted.

    The workspace's no-project folder, where the owner's chats without a
    project run (#641), is never a project either: refused, as is anything
    inside it."""
    from app.core.session_modes import owner_chat_dir

    try:
        resolved = full_path.resolve()
        app_folder = owner_chat_dir()
    except (OSError, RuntimeError):
        resolved = app_folder = None
    if resolved is not None and (resolved == app_folder or app_folder in resolved.parents):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"{app_folder} is where chats without a project run, so it can't be a project. "
                "Pick or create another folder."
            ),
        )
    root = enclosing_repo_root(full_path)
    if root:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"This folder is inside the Git repository at {root}. "
                f"Add the repository root ({root}) as the project instead."
            ),
        )


def _load_projects_for_listing(api_user_project_id: Optional[str]) -> tuple:
    """Every DB read (and the one-time link-group derivation) for the listing.

    Runs in ONE worker thread: these are synchronous psycopg2 calls that used
    to execute directly on the event loop, stalling every concurrent request
    for the duration of a full ``projects`` scan plus a session-count GROUP BY.
    """
    session_counts = database.get_all_project_session_counts()

    if api_user_project_id:
        # API user with assigned project - only return that project
        project = database.get_project(api_user_project_id)
        projects = [project] if project else []
    else:
        # Admin or unrestricted API user - return all projects
        projects = database.get_all_projects()

    # No-op (not one query, not one write) once every row carries a group.
    _backfill_link_groups(projects)
    return projects, session_counts


@router.get("", response_model=List[Project])
async def list_projects(request: Request, token: str = Depends(require_auth)):
    """List all projects. API users only see their assigned project."""
    api_user = get_api_user_from_request(request)
    api_user_project_id = api_user.get("project_id") if api_user else None

    projects, session_counts = await run_sync(
        _load_projects_for_listing, api_user_project_id
    )

    for project in projects:
        project["session_count"] = session_counts.get(project["id"], 0)
        _with_folder_revision(project)
        # Resolve relative paths to absolute for display
        if not is_absolute_project_path(project["path"]):
            project["path"] = get_project_working_dir(project)
    return projects


def _load_project_detail(project_id: str) -> tuple:
    """Project row + its session count — one thread hop for the detail read."""
    project = database.get_project(project_id)
    if not project:
        return None, 0
    return project, database.get_project_session_count(project_id)


@router.get("/{project_id}", response_model=Project)
async def get_project(request: Request, project_id: str, token: str = Depends(require_auth)):
    """Get a specific project. API users can only access their assigned project."""
    check_project_access(request, project_id)

    # Both reads in ONE thread hop (they were sync calls on the event loop).
    project, session_count = await run_sync(_load_project_detail, project_id)
    if not project:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Project not found: {project_id}"
        )
    project["session_count"] = session_count
    _with_folder_revision(project)
    # Resolve relative paths to absolute for display
    if not is_absolute_project_path(project["path"]):
        project["path"] = get_project_working_dir(project)
    return project


@router.post("", response_model=Project, status_code=status.HTTP_201_CREATED)
async def create_project(request: ProjectCreate, token: str = Depends(require_admin)):
    """Create a new project - Admin only"""
    return await create_project_record(request)


async def create_project_record(request: ProjectCreate) -> dict:
    """Shared REST/app-config creation path; callers enforce owner permissions."""
    created = await run_sync(create_project_record_sync, request)
    _announce_catalog_change()
    return created


def remote_link_group(project_path: Path) -> Optional[str]:
    """The ``git:`` identity of a folder that is a Git repository with a remote.

    Read when the project is added, so the project is that logical project from
    its first moment: the overview and every "set it up on" request made right
    after creating it then send the clone, not an empty folder. None
    for a folder without a remote (it stays ``local:<id>``) or on any error.
    """
    from app.core.git_service import git_service
    from app.core.project_remote import identity_for_remote
    from app.core.scrub import strip_url_userinfo

    try:
        if not project_path.is_dir() or not git_service.is_git_repo(str(project_path)):
            return None
        found = identity_for_remote(strip_url_userinfo(git_service.get_remote_url(str(project_path)) or ""))
        return found[0] if found else None
    except Exception:  # noqa: BLE001 - adding the folder must not fail on this read
        logger.debug("remote read failed for %s", project_path, exc_info=True)
        return None


def check_new_project(request: ProjectCreate) -> Tuple[ProjectCreate, str, Path]:
    """The id, path and duplicate checks a new project must pass (409/400).

    Returns ``(payload, db_path, project_path)``; ``payload`` carries the id the
    project would get (suffixed on a cross-install collision). Creation runs it
    under the creation lock; cloning a new project (``POST /projects/clone``)
    runs it first too, so a duplicate is refused before anything is cloned.
    """
    payload = request

    # Keep cross-install ID suffixing: another worker may use the same ID.
    existing = database.get_project(payload.id)
    if existing:
        if existing.get("instance_id") and existing["instance_id"] != settings.effective_instance_id:
            import hashlib
            suffix = hashlib.sha256(settings.effective_instance_id.encode()).hexdigest()[:6]
            payload = payload.model_copy(update={"id": f"{payload.id}-{suffix}"})
            if database.get_project(payload.id):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Project already exists: {payload.id}"
                )
        else:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Project already exists: {payload.id}"
            )

    effective_path = normalize_docker_path(payload.path) if payload.path else None
    db_path = effective_path if effective_path else payload.id
    project_path = validate_project_path(db_path, allow_create=True)
    refuse_nested_repository(project_path)

    # Only this worker's projects (including legacy rows) are duplicates.
    # Resolve paths so relative, absolute and symlink spellings agree.
    for project in database.get_all_projects():
        if project["name"].strip().casefold() == payload.name.strip().casefold():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Project already exists with name '{payload.name}': {project['id']}"
            )
        if get_project_working_dir_as_path(project).resolve() == project_path:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Project already exists at path '{project_path}': {project['id']}"
            )
    return payload, db_path, project_path


def create_project_record_sync(request: ProjectCreate, *, link_group_id: Optional[str] = None,
                               link_locked: bool = False) -> dict:
    """The blocking body of :func:`create_project_record` (run it off the loop).

    Also used by cross-worker project setup (``app.core.project_setup``) so a
    project set up from another worker passes exactly the same id, path,
    nested-repository and duplicate checks as one added here. Setup passes the
    logical identity it registers (``link_group_id``, pinned with
    ``link_locked`` when it is not the remote's own ``git:`` id); a folder
    added here takes its Git remote's identity when it has one.
    """
    # Serialize local creates so concurrent REST/tool calls cannot both pass
    # the name/path checks. Filesystem and DB work stay off the event loop.
    with _project_creation_lock:
        payload, db_path, project_path = check_new_project(request)
        project_path.mkdir(parents=True, exist_ok=True)
        settings_dict = request.settings.model_dump(exclude_none=True) if request.settings else None
        if link_group_id and link_locked:
            from app.core.project_links import LINK_LOCKED_KEY

            settings_dict = {**(settings_dict or {}), LINK_LOCKED_KEY: True}
        elif not link_group_id and not is_link_locked({"settings": settings_dict}):
            link_group_id = remote_link_group(project_path)
        created = database.create_project(
            project_id=payload.id,
            name=payload.name,
            description=payload.description,
            path=db_path,
            settings_dict=settings_dict,
            link_group_id=link_group_id,
        )
    record_remote_repository(created, project_path)
    _mark_identity_registered(created)
    return created


def _mark_identity_registered(created: Optional[dict]) -> None:
    """A copy registered here makes its logical project listed again: clear a
    hidden or first-clone mark left by an earlier removal or failed clone."""
    if not created:
        return
    try:
        from app.core.project_resolver import origin_for_legacy_project
        from app.db import projects_v2

        projects_v2.mark_registered(origin_for_legacy_project(created))
    except Exception:  # noqa: BLE001 - the project exists; the mark only affects listing
        logger.warning("projects: could not clear the hidden mark of %s", created.get("id"), exc_info=True)


def record_remote_repository(created: Optional[dict], project_path: Path) -> None:
    """For a project created under its remote's ``git:`` identity, write the
    repository record (and the remote stored on the replicated identity) now,
    not on the Git panel's first poll: peers asked to set the project up read
    the clone URL from them."""
    if not created or not (created.get("link_group_id") or "").startswith("git:"):
        return
    from app.api.git_helpers import ensure_git_repository_record

    try:
        ensure_git_repository_record(created["id"], str(project_path))
    except Exception:  # noqa: BLE001 - the next poll records it
        logger.debug("repository record for %s failed", created["id"], exc_info=True)


@router.put("/{project_id}", response_model=Project)
async def update_project(
    project_id: str,
    request: ProjectUpdate,
    token: str = Depends(require_admin)
):
    """Update a project - Admin only"""
    from app.core.project_folders import STALE_FOLDER, retarget, revision
    from app.db import projects as projects_db

    def _update():
        existing = database.get_project(project_id)
        if not existing or existing.get("instance_id") not in (None, settings.effective_instance_id):
            raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
        # An editor that names the revision it opened on never overwrites a
        # change made since (another window's folder save). Without one, the
        # row just read is the expectation, as older clients always had.
        expected = request.expected_revision
        if expected is not None and expected != revision(existing):
            raise HTTPException(status_code=409, detail=STALE_FOLDER)
        metadata = {
            "name": request.name,
            "description": request.description,
            "settings_dict": request.settings.model_dump(exclude_none=True) if request.settings else None,
        }
        # Metadata-only clients can resend the stored path even if it no longer
        # exists. Actual moves share the Workers endpoint's safety checks.
        if request.path and request.path != existing.get("path"):
            return retarget(existing, request.path, expected or revision(existing), **metadata), True
        try:
            # The revision was checked before the write lock: recheck it there.
            return database.update_project(
                project_id=project_id, snapshot=existing if expected is not None else None, **metadata
            ), False
        except projects_db.FolderConflict as exc:
            raise HTTPException(status_code=409, detail=STALE_FOLDER) from exc

    updated, moved = await run_sync(_update)
    if moved:
        _announce_catalog_change()
    return _with_folder_revision(updated)


def _with_folder_revision(project: Optional[dict]) -> Optional[dict]:
    """Add this worker's folder edit token to its own row (``Project.folder_revision``).

    Call before a relative ``path`` is resolved for display: the token covers
    the stored row."""
    if project and _owned_here(project):
        from app.core.project_folders import revision

        project["folder_revision"] = revision(project)
    return project


def _owned_here(project: dict) -> bool:
    """Whether this worker may remove the row (as ``update_project`` checks)."""
    return project.get("instance_id") in (None, settings.effective_instance_id)


def _require_own_project(project_id: str) -> dict:
    existing = database.get_project(project_id)
    if not existing or not _owned_here(existing):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Project not found: {project_id}"
        )
    return existing


@router.get("/{project_id}/removal")
async def project_removal_preview(project_id: str, token: str = Depends(require_admin)):
    """What ``DELETE /projects/{id}`` removes on this worker - Admin only.

    ``chats``: how many chats are deleted. ``worktrees``: worktree folders whose
    records go with the project while the folders stay on disk.
    """
    def _preview():
        _require_own_project(project_id)
        return project_removal.preview([project_id])

    return {"project_id": project_id, **await run_sync(_preview)}


@router.delete("/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_project(project_id: str, background_tasks: BackgroundTasks,
                         token: str = Depends(require_admin)):
    """Delete a project and its chats on this worker (not files) - Admin only.

    Ownership is checked before any chat goes, and again on the locked row
    before it is deleted. A row another worker claimed in between stays, and
    the reply is a 409. The chats on this worker that were already removed
    still get their queued teardown.
    """
    await run_sync(_require_own_project, project_id)
    result = await project_removal.remove_projects([project_id], background_tasks, owned=_owned_here)
    _announce_catalog_change()
    if result.get("kept"):
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"detail": "This project now belongs to another worker; "
                               "its chats on this worker were removed."},
            background=background_tasks,
        )


def _announce_catalog_change() -> None:
    """Peers list this worker's projects too: tell their selectors (#434)."""
    try:
        from app.network.project_catalog import announce_soon
        announce_soon()
    except Exception:  # noqa: BLE001 - the change itself already committed
        logger.debug("Project catalog announcement failed", exc_info=True)


def _project_with_meta(project_id: str) -> dict:
    """Re-read a project and decorate it for a Project response."""
    project = database.get_project(project_id)
    project["session_count"] = database.get_project_session_count(project_id)
    if not is_absolute_project_path(project["path"]):
        project["path"] = get_project_working_dir(project)
    return project


@router.post("/{project_id}/link", response_model=Project)
async def link_project(
    project_id: str,
    request: ProjectLinkRequest,
    token: str = Depends(require_admin),
):
    """Manually link two project rows into one logical project - Admin only.

    Both rows join the same ``link_group_id`` and are marked locked so the
    auto-by-git-remote path stops overwriting the manual choice. The sessions
    board then folds their sessions into a single group. Useful for clones whose
    remotes differ (forks, mirrors) that the user nonetheless treats as one
    project.
    """
    from app.core.project_links import LINK_LOCKED_KEY

    def _link():
        # Read-decide-write kept atomic in ONE hop: both rows are read, their
        # existing settings/link groups decide the group id, and four writes
        # follow. Splitting the reads from the writes would let a concurrent
        # link (or an unlink) land in between and clobber the merged settings.
        source = database.get_project(project_id)
        if not source:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Project not found: {project_id}",
            )
        target = database.get_project(request.target_project_id)
        if not target:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Project not found: {request.target_project_id}",
            )
        if source["id"] == target["id"]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot link a project to itself",
            )

        # Prefer an existing group so linking into a group of 3+ keeps everyone
        # together; otherwise mint a fresh manual group id.
        group_id = target.get("link_group_id") or source.get("link_group_id") or f"manual:{uuid.uuid4().hex[:16]}"

        for proj in (source, target):
            merged = dict(proj.get("settings") or {})
            merged[LINK_LOCKED_KEY] = True
            database.update_project(proj["id"], settings_dict=merged)
            database.set_project_link_group(proj["id"], group_id)

        return _project_with_meta(project_id)

    return await run_sync(_link)


@router.delete("/{project_id}/link", response_model=Project)
async def unlink_project(project_id: str, token: str = Depends(require_admin)):
    """Remove a project's manual link, then re-derive its auto group - Admin only.

    Clears the lock and link group, then recomputes the deterministic
    auto-group from the project's git remote (so a still-shared repo regroups
    with its peers).
    """
    from app.core.project_links import LINK_LOCKED_KEY, maybe_auto_link_project

    def _unlink():
        # Read-decide-write kept atomic: the row read supplies the settings dict
        # that is written back, so the clear and the re-derivation must not be
        # split across hops.
        project = database.get_project(project_id)
        if not project:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Project not found: {project_id}",
            )

        merged = dict(project.get("settings") or {})
        merged.pop(LINK_LOCKED_KEY, None)
        database.update_project(project_id, settings_dict=merged)
        database.set_project_link_group(project_id, None)

        # Re-derive the deterministic auto group from the git remote, if any.
        try:
            repo = database.get_git_repository_by_project(project_id)
            maybe_auto_link_project(project_id, (repo or {}).get("remote_url"))
        except Exception:  # noqa: BLE001
            logger.debug("re-auto-link after unlink failed for %s", project_id, exc_info=True)

        return _project_with_meta(project_id)

    return await run_sync(_unlink)


def _is_shared_copy_of_project(session: dict, project_id: str) -> bool:
    """Whether a session with no local project id belongs to this project.

    A chat that runs on another worker is keyed by the shared project id only,
    while this worker's composer still names its own copy of the same project.
    """
    if session.get("project_id") or not session.get("project_v2_id"):
        return False
    from app.core.project_resolver import origin_for_legacy_project
    from app.db import projects_v2

    project = database.get_project(project_id)
    shared = projects_v2.get_project_v2(session["project_v2_id"])
    return bool(project and shared) and origin_for_legacy_project(project) == shared["origin"]


def _get_project_session(session_id: str, project_id: str, api_user: Optional[dict]) -> Optional[dict]:
    """Load a session for a project-scoped route; 404 if it is another project's, 403 if denied."""
    session = database.get_session(session_id)
    if session:
        if session.get("project_id") != project_id and not _is_shared_copy_of_project(session, project_id):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}"
            )
        check_session_access_for_api_user(api_user, session)
    return session


def _get_listing_session(session_id: str, project_id: str, api_user: Optional[dict]) -> Optional[dict]:
    """``_get_project_session`` for read-only lists, also taking the shared id.

    A chat that runs on another worker is often known here by the shared
    project id alone, so the shared id names its project as well.
    """
    session = database.get_session(session_id)
    if session and session.get("project_v2_id") == project_id:
        check_session_access_for_api_user(api_user, session)
        return session
    return _get_project_session(session_id, project_id, api_user)


def _check_listing_project_access(request: Request, project_id: str) -> None:
    """``check_project_access``, or its shared-id equivalent for a shared id."""
    from app.db.projects_v2 import get_project_v2

    if get_project_v2(project_id):
        require_origin_access(request=request, project_v2_id=project_id)
    else:
        check_project_access(request, project_id)


class _RunsElsewhere:
    """A session-scoped list that the worker running the session must answer."""

    def __init__(self, owner: str):
        self.owner = owner


def _get_project_worktree(worktree_id: str, project_id: str) -> Optional[dict]:
    """Load a worktree for a project-scoped route; 404 if it belongs to another project's repository."""
    worktree = database.get_worktree(worktree_id)
    if worktree:
        repo = database.get_git_repository_by_project(project_id)
        if not repo or worktree.get("repository_id") != repo["id"]:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Worktree not found in this project: {worktree_id}"
            )
    return worktree


def _resolve_in_project(project: dict, rel: str) -> tuple[Path, Path]:
    """Resolve ``rel`` inside the project's working dir; 400 if it escapes it.

    Returns ``(full_path, base_path)``, both resolved. The workspace boundary
    alone is not enough: ``../other-project`` stays inside the workspace. A
    leading slash is project-relative, as it was when paths were string-joined.
    """
    base_path = get_project_working_dir_as_path(project).resolve()
    rel = rel.lstrip("/\\")
    full_path = (base_path / rel).resolve() if rel else base_path
    if not is_path_safe(full_path, base_path):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Path escapes project directory"
        )
    return full_path, base_path


def _resolve_leaf_in_project(project: dict, rel: str) -> tuple[Path, Path]:
    """``_resolve_in_project`` for delete and rename: the last name is never followed.

    Returns the entry itself in its resolved parent directory, so deleting or
    renaming ``alias -> real`` (a symlink or a Windows junction) acts on
    ``alias``. Both that directory and what the entry resolves to must be
    inside the project.
    """
    base_path = get_project_working_dir_as_path(project).resolve()
    lexical = base_path / rel.lstrip("/\\")
    if lexical == base_path:
        return base_path, base_path
    refuse_indirect_name(lexical.name)
    entry = lexical.parent.resolve() / lexical.name
    if not is_path_safe(entry.parent, base_path) or not is_path_safe(entry, base_path):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Path escapes project directory"
        )
    if not is_link(entry):
        # A Windows 8.3 short name can still spell .git.
        _refuse_git_metadata(entry.resolve().relative_to(base_path).as_posix())
    return entry, base_path


def _refuse_git_metadata(*paths: str) -> None:
    """400 when any path names the repository metadata directory.

    Every component is checked, in every spelling git itself refuses (case,
    trailing dots and spaces, ``.git::$INDEX_ALLOCATION``, the 8.3 name
    ``GIT~1``, HFS+ ignorable code points such as ``.g\\u200cit``): ``.git``
    controls what the app's own git runs execute (hooks, config), so file
    routes must never write into it or move it.
    """
    from app.core.git_commit_ops import _is_dotgit_alias

    for path in paths:
        for name in str(path).replace("\\", "/").split("/"):
            if name and _is_dotgit_alias(name):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Path is inside the repository metadata directory (.git)",
                )


@router.get("/{project_id}/files")
async def list_project_files(
    request: Request,
    project_id: str,
    path: str = "",
    show_hidden: bool = False,
    session_id: Optional[str] = Query(None, description="Session ID — resolves a v2 branch session's own checkout"),
    token: str = Depends(require_auth)
):
    """List files in a project directory. API users can only access their assigned project."""
    if session_id:
        await run_sync(_check_listing_project_access, request, project_id)
    else:
        check_project_access(request, project_id)
    api_user = get_api_user_from_request(request)

    def _list():
        # ONE hop for the whole listing. Everything here is blocking: the
        # session/project reads, the checkout resolution (an isdir probe) and,
        # dominating them all, an ``iterdir`` with a ``stat`` per entry. The
        # directory walk used to run straight on the event loop.
        # A v2 branch session's own checkout takes priority over the base project dir
        # (pure-read resolution — an unmaterialized checkout falls back to the project).
        session_cwd: Optional[Path] = None
        if session_id:
            from app.core.project_resolver import resolve_existing_cwd

            session = _get_listing_session(session_id, project_id, api_user)
            if session:
                owner = control.owner_of(session)
                if owner:
                    return _RunsElsewhere(owner)
                cwd = resolve_existing_cwd(session)
                if cwd:
                    session_cwd = Path(cwd)

        if session_cwd is not None:
            files = session_files.list_session_directory(session_cwd, path, show_hidden)
            return {"files": files, "path": path, "projectId": project_id}

        project = database.get_project(project_id)
        if not project:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Project not found: {project_id}"
            )

        full_path, base_path = _resolve_in_project(project, path)

        if not full_path.exists():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Directory not found"
            )

        if not full_path.is_dir():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Path is not a directory"
            )

        # List directory contents
        files = []
        for item in full_path.iterdir():
            # Skip hidden files unless requested
            if item.name.startswith('.') and not show_hidden:
                continue

            try:
                stat_info = item.stat()
                is_dir = item.is_dir()

                file_info = {
                    "name": item.name,
                    "type": "directory" if is_dir else "file",
                    "size": stat_info.st_size if not is_dir else None,
                    "sizeFormatted": format_file_size(stat_info.st_size) if not is_dir else None,
                    "path": str(item.relative_to(base_path)),
                    "extension": get_file_extension(item.name) if not is_dir else None,
                    "modifiedAt": datetime.fromtimestamp(stat_info.st_mtime).isoformat(),
                    "createdAt": datetime.fromtimestamp(stat_info.st_ctime).isoformat(),
                }
                files.append(file_info)
            except (OSError, PermissionError):
                # Skip files we can't access
                continue

        # Sort: directories first, then files
        files.sort(key=lambda x: (x["type"] != "directory", x["name"].lower()))

        return {"files": files, "path": path, "projectId": project_id}

    listing = await run_sync(_list)
    if isinstance(listing, _RunsElsewhere):
        result = await session_files.forward(listing.owner, session_id, "list", {"path": path, "show_hidden": show_hidden})
        return {**result, "projectId": project_id}
    return listing


MAX_UPLOAD_SIZE = 50 * 1024 * 1024  # 50 MB


async def _read_upload_within_limit(file: UploadFile) -> bytes:
    """Read an UploadFile fully, rejecting anything over MAX_UPLOAD_SIZE.

    Reads in 64KB chunks so the limit is enforced without trusting the
    (spoofable) Content-Length header.
    """
    chunks = []
    total_size = 0
    while True:
        chunk = await file.read(64 * 1024)
        if not chunk:
            break
        total_size += len(chunk)
        if total_size > MAX_UPLOAD_SIZE:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=f"File too large. Maximum upload size is {MAX_UPLOAD_SIZE // (1024 * 1024)}MB"
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _perform_project_upload(
    project: dict,
    *,
    content: bytes,
    filename: str,
    path: str = "",
    session_id: str = "",
    worktree_id: str = "",
) -> dict:
    """Write already-read upload bytes to the project/worktree uploads dir.

    Resolves the destination the same way whether the upload arrives directly or
    is relayed from another install: worktree working dir when the session (or
    ``worktree_id``) resolves one and it exists on disk, else the project path.
    Runs on the install that OWNS the session, so the returned ``full_path`` is
    always rooted on a disk the session's agent can read. Synchronous (filesystem
    + DB) — call via ``run_sync`` from async contexts.
    """
    # Branch-bound v2 chats have no legacy worktree_id. Use the same pure-read,
    # branch-validating resolver as the file browser before legacy fallbacks.
    base_project_path = project["path"]
    session_cwd = None
    worktree = None
    if session_id:
        from app.core import upload_transfer
        from app.core.query_options import WorktreeUnavailableError

        session = database.get_session(session_id)
        if session:
            try:
                session_cwd, staging = upload_transfer.resolve_upload_target(session)
            except WorktreeUnavailableError as exc:
                raise HTTPException(status_code=409, detail={"message": str(exc), "reason": "worktree_unavailable"}) from exc
            if staging:
                if path:
                    raise HTTPException(status_code=409, detail="This session's checkout is not available here for a path upload.")
                _refuse_git_metadata(path, filename)
                safe = Path(filename).name
                if not safe or safe.startswith("."):
                    raise HTTPException(status_code=400, detail="Invalid filename")
                result = upload_transfer.stage_session_upload(session_id, safe, content)
                return {**result, "sizeFormatted": format_file_size(len(content))}
        if session_cwd:
            base_project_path = session_cwd
        else:
            worktree = database.get_worktree_by_session(session_id)
    if not session_cwd and not worktree and worktree_id:
        worktree = database.get_worktree(worktree_id)
    if worktree and worktree.get("worktree_path"):
        # Verify the worktree directory actually exists on disk
        worktree_full = Path(get_worktree_working_dir(worktree))
        if worktree_full.exists():
            base_project_path = worktree["worktree_path"]

    # Uploads are confined without following links, so the spelling is the target.
    _refuse_git_metadata(path, filename)

    # Build target directory path using Path joining (avoid mixed slashes on Windows)
    base = Path(base_project_path)
    if path:
        validate_project_path(str(base / path), allow_create=True)
    else:
        # Default to uploads subdirectory to keep project root clean
        validate_project_path(str(base / "uploads"), allow_create=True)

    from app.core.confined_files import upload
    safe_filename = Path(filename).name
    if not safe_filename or safe_filename.startswith('.'):
        raise HTTPException(status_code=400, detail="Invalid filename")
    file_path = upload(get_project_working_dir_as_path(base_project_path),
                       path or "uploads", safe_filename, content)

    # Return relative path for reference (relative to the effective base path)
    base_path = get_project_working_dir_as_path(base_project_path)
    relative_path = file_path.relative_to(base_path)

    # Use forward slashes for consistent cross-platform path references
    relative_path_str = relative_path.as_posix()

    logger.debug(f"Upload complete: original='{filename}' -> saved='{file_path.name}', path='{relative_path_str}'")

    return {
        "filename": file_path.name,
        "path": relative_path_str,
        "full_path": str(file_path),
        "size": len(content),
        "sizeFormatted": format_file_size(len(content))
    }


@router.post("/{project_id}/upload")
async def upload_file(
    request: Request,
    project_id: str,
    file: UploadFile = File(...),
    path: str = Form(default=""),
    session_id: str = Form(default=""),
    worktree_id: str = Form(default=""),
    token: str = Depends(require_auth)
):
    """Upload a file to a specific path within the project. API users can only access their assigned project.

    If session_id is provided and the session is linked to a worktree, the file
    is uploaded to the worktree's working directory instead of the main project path.
    If worktree_id is provided directly (e.g. before a session exists), it is used
    as a fallback to resolve the worktree.
    """
    # Check Content-Length header for early rejection
    content_length = request.headers.get("content-length")
    if content_length and int(content_length) > MAX_UPLOAD_SIZE:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File too large. Maximum upload size is {MAX_UPLOAD_SIZE // (1024 * 1024)}MB"
        )

    check_project_access(request, project_id)
    api_user = get_api_user_from_request(request)
    _refuse_git_metadata(path, file.filename or "")

    def _load_project():
        project = database.get_project(project_id)
        if not project:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Project not found: {project_id}"
            )
        # The destination may come from session_id / worktree_id; both must
        # belong to this project, or the file lands in another project's checkout.
        session = _get_project_session(session_id, project_id, api_user) if session_id else None
        if session:
            refuse_owners_worker(api_user, session)
        # Same refusal as the session upload route: a Chat session cannot read staged files.
        if session and not session.get("project_id") and session.get("mode") == "chat":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Attachments need a code or voice project session.",
            )
        if worktree_id:
            _get_project_worktree(worktree_id, project_id)
        return project, session

    # TWO hops here, deliberately: the 404 is decided before the body is read
    # (unchanged ordering) and the body read is a real await that cannot happen
    # inside a worker thread. The second hop is the write, and it must stay
    # inside ``api_error_handler`` so a filesystem failure keeps mapping to the
    # same 500 — the project read must NOT be inside that handler.
    project, session = await run_sync(_load_project)

    from app.core.upload_transfer import resolve_upload_target, stage_admitted_session_upload
    from app.core.query_options import WorktreeUnavailableError

    if session:
        try:
            await run_sync(resolve_upload_target, session)
        except WorktreeUnavailableError as exc:
            raise HTTPException(status_code=409, detail={"message": str(exc), "reason": "worktree_unavailable"}) from exc
    # Read the bytes (enforcing the size limit) before deciding local vs relay so
    # oversized files are rejected here and never carried over the peer channel.
    content = await _read_upload_within_limit(file)

    # A chat with no local project id runs from the shared project: this
    # worker's checkout is not an attachment area for it (validate_upload_paths),
    # so its attachment goes where the send can carry it to the owning worker.
    if session and not session.get("project_id") and not path:
        safe_filename = Path(file.filename or "upload").name
        if not safe_filename or safe_filename.startswith("."):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid filename")
        async with api_error_handler("save uploaded file"):
            try:
                staged = await run_sync(stage_admitted_session_upload, session, safe_filename, content)
            except WorktreeUnavailableError as exc:
                raise HTTPException(status_code=409, detail={"message": str(exc), "reason": "worktree_unavailable"}) from exc
        return {**staged, "sizeFormatted": format_file_size(len(content))}

    async with api_error_handler("save uploaded file"):
        return await run_sync(
            _perform_project_upload,
            project,
            content=content,
            filename=file.filename or "upload",
            path=path,
            session_id=session_id,
            worktree_id=worktree_id,
        )


@router.get("/{project_id}/files/download")
async def download_file(
    request: Request,
    project_id: str,
    path: str = Query(..., description="Path to file relative to project root"),
    token: str = Depends(require_auth)
):
    """Download a file from the project."""
    check_project_access(request, project_id)

    def _resolve():
        # ONE hop: the project read plus the exists/is_file stats. Only the
        # FileResponse object is built back on the loop (Starlette streams the
        # file off-loop itself).
        project = database.get_project(project_id)
        if not project:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Project not found: {project_id}"
            )

        full_path, _ = _resolve_in_project(project, path)

        if not full_path.exists():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="File not found"
            )

        if not full_path.is_file():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Path is not a file"
            )

        return full_path

    full_path = await run_sync(_resolve)

    return FileResponse(
        path=full_path,
        filename=full_path.name,
        media_type="application/octet-stream"
    )


@router.post("/{project_id}/files/folder")
async def create_folder(
    request: Request,
    project_id: str,
    body: CreateFolderRequest,
    path: str = Query(default="", description="Parent directory path"),
    token: str = Depends(require_auth)
):
    """Create a new folder within the project."""
    check_project_access(request, project_id)

    # Validate folder name
    folder_name = body.name.strip()
    if not folder_name or "/" in folder_name or "\\" in folder_name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid folder name"
        )
    _refuse_git_metadata(path, folder_name)

    def _resolve():
        project = database.get_project(project_id)
        if not project:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Project not found: {project_id}"
            )

        folder_path, base_path = _resolve_in_project(
            project, f"{path}/{folder_name}" if path else folder_name
        )
        # The resolved identity too: a link to .git is followed in the parent.
        _refuse_git_metadata(folder_path.relative_to(base_path).as_posix())

        if folder_path.exists():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Folder already exists"
            )

        return folder_path, base_path

    # TWO hops on purpose: ``api_error_handler`` today wraps ONLY the mkdir, so
    # a DB failure keeps surfacing as itself rather than as "Failed to create
    # folder". Folding the read into that block would change the status a
    # database error produces.
    folder_path, base_path = await run_sync(_resolve)

    async with api_error_handler("create folder"):
        await run_sync(folder_path.mkdir, parents=True, exist_ok=False)

    return {
        "name": folder_name,
        "path": str(folder_path.relative_to(base_path)),
        "type": "directory"
    }


@router.put("/{project_id}/files/rename")
async def rename_file_or_folder(
    request: Request,
    project_id: str,
    body: RenameRequest,
    path: str = Query(..., description="Path to file or folder to rename"),
    token: str = Depends(require_auth)
):
    """Rename a file or folder within the project."""
    check_project_access(request, project_id)

    # Validate new name
    new_name = body.new_name.strip()
    if not new_name or "/" in new_name or "\\" in new_name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid name"
        )
    _refuse_git_metadata(path, new_name)

    def _resolve():
        project = database.get_project(project_id)
        if not project:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Project not found: {project_id}"
            )

        current_path, base_path = _resolve_leaf_in_project(project, path)
        if not os.path.lexists(current_path):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="File or folder not found"
            )
        if current_path == base_path:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot rename project root directory"
            )

        # Build new path
        new_path = current_path.parent / new_name
        if not is_path_safe(new_path, base_path):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid name"
            )
        # The resolved identities too: a link to .git is followed in the parent.
        _refuse_git_metadata(
            current_path.relative_to(base_path).as_posix(),
            new_path.relative_to(base_path).as_posix(),
        )
        if os.path.lexists(new_path):  # a dangling link holds its name too
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A file or folder with that name already exists"
            )

        return current_path, new_path, base_path

    # TWO hops: ``api_error_handler`` must keep wrapping only the rename, as it
    # does today, so a DB error is not relabelled as a rename failure.
    current_path, new_path, base_path = await run_sync(_resolve)

    def _rename():
        current_path.rename(new_path)
        # The is_dir() stat is part of the same filesystem step, not a second one.
        return new_path.is_dir()

    async with api_error_handler("rename file or folder"):
        is_dir = await run_sync(_rename)

    return {
        "name": new_name,
        "path": str(new_path.relative_to(base_path)),
        "type": "directory" if is_dir else "file"
    }


@router.delete("/{project_id}/files")
async def delete_file_or_folder(
    request: Request,
    project_id: str,
    path: str = Query(..., description="Path to file or folder to delete"),
    token: str = Depends(require_auth)
):
    """Delete a file or folder within the project."""
    check_project_access(request, project_id)
    _refuse_git_metadata(path)

    def _resolve():
        project = database.get_project(project_id)
        if not project:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Project not found: {project_id}"
            )

        target_path, base_path = _resolve_leaf_in_project(project, path)
        if not os.path.lexists(target_path):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="File or folder not found"
            )

        # Don't allow deleting the project root
        if target_path == base_path:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot delete project root directory"
            )
        # The resolved identity too: a link to .git is followed in the parent
        # (a link that IS the leaf is removed itself, which is harmless).
        _refuse_git_metadata(target_path.relative_to(base_path).as_posix())

        return target_path

    # TWO hops: ``api_error_handler`` must keep wrapping only the removal, so a
    # DB error is not relabelled as a delete failure.
    target_path = await run_sync(_resolve)

    def _remove():
        if is_link(target_path):  # the link itself, never its target
            target_path.unlink()
        elif target_path.is_dir():
            shutil.rmtree(target_path)
        else:
            target_path.unlink()

    async with api_error_handler("delete file or folder"):
        await run_sync(_remove)

    return {"deleted": path}


# ============================================================================
# Chat History References
# ============================================================================

class ChatHistoryItem(BaseModel):
    """A chat history session available for reference"""
    name: str
    type: str  # Always "chat_history"
    path: str
    sdk_session_id: str
    title: str | None
    preview: str | None
    message_count: int
    modified_at: str
    size_bytes: int


class ChatHistoryResponse(BaseModel):
    """Response containing list of chat history sessions"""
    sessions: List[ChatHistoryItem]


@router.get("/{project_id}/chat-history", response_model=ChatHistoryResponse)
async def list_chat_history(
    request: Request,
    project_id: str,
    search: str = Query("", description="Search query for filtering sessions"),
    limit: int = Query(50, ge=1, le=100, description="Maximum sessions to return"),
    worktree_id: Optional[str] = Query(None, description="Worktree ID (overrides project path when in worktree mode)"),
    session_id: Optional[str] = Query(None, description="Session ID — resolves a v2 branch session's own checkout"),
    token: str = Depends(require_auth)
):
    """
    List chat history sessions available for referencing in the @ mention UI.

    Returns sessions from the Claude SDK's JSONL history files for this project
    or worktree. When worktree_id is provided, shows history from the worktree directory.
    """
    from app.core.jsonl_parser import list_chat_history_sessions

    if session_id and not worktree_id:
        await run_sync(_check_listing_project_access, request, project_id)
    else:
        check_project_access(request, project_id)
    api_user = get_api_user_from_request(request)

    def _load():
        # ONE hop for the working-dir resolution AND the history scan. The scan
        # walks the SDK's JSONL history directory and parses every file it
        # finds — by far the most expensive thing this endpoint does, and it
        # used to run on the event loop together with up to two DB reads.
        # Resolve working directory: session checkout > worktree > project.
        # A v2 branch session's JSONL history lives under ITS checkout dir.
        if not worktree_id and session_id:
            from app.core.project_resolver import resolve_existing_cwd

            session = _get_listing_session(session_id, project_id, api_user)
            if session:
                owner = control.owner_of(session)
                if owner:
                    return _RunsElsewhere(owner)
                cwd = resolve_existing_cwd(session)
                if cwd:
                    return list_chat_history_sessions(
                        working_dir=cwd, search=search, limit=limit
                    )

        # Resolve working directory: worktree takes priority over project
        working_dir: str
        if worktree_id:
            worktree = _get_project_worktree(worktree_id, project_id)
            if worktree:
                working_dir = get_worktree_working_dir(worktree)
            else:
                project = database.get_project(project_id)
                if not project:
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Project not found: {project_id}")
                working_dir = get_project_working_dir(project)
        else:
            project = database.get_project(project_id)
            if not project:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Project not found: {project_id}")
            working_dir = get_project_working_dir(project)

        # List chat history sessions
        return list_chat_history_sessions(
            working_dir=working_dir,
            search=search,
            limit=limit
        )

    sessions = await run_sync(_load)
    if isinstance(sessions, _RunsElsewhere):
        result = await session_files.forward(sessions.owner, session_id, "chat-history", {"search": search, "limit": limit})
        sessions = result["sessions"]

    return ChatHistoryResponse(sessions=[ChatHistoryItem(**s) for s in sessions])


# ============================================================================
# Git/Worktree Sync
# ============================================================================

class WorktreeSyncResponse(BaseModel):
    """Response from worktree sync operation"""
    is_git_repo: bool
    active_worktrees: int
    cleaned_up: List[dict]
    imported: int = 0


@router.post("/{project_id}/sync-worktrees", response_model=WorktreeSyncResponse)
async def sync_project_worktrees(
    request: Request,
    project_id: str,
    token: str = Depends(require_auth)
):
    """
    Sync worktree database records with actual state on disk.

    Discovers external worktrees. Missing registry rows remain visible for
    explicit guarded cleanup; syncing never force-deletes branch history.

    Returns:
        is_git_repo: Whether this project is a git repository
        active_worktrees: Count of valid active worktrees
        cleaned_up: List of stale worktree records that were cleaned up
    """
    from app.core.worktree_manager import worktree_manager

    # Check project access
    check_project_access(request, project_id)

    def _sync():
        # ONE hop: the existence probe and the sync itself, which shells out to
        # git and writes worktree rows — blocking work that dwarfs the read.
        # During startup, the frontend may poll before the project record
        # exists. Return a safe default instead of 404 to avoid noisy logs.
        project = database.get_project(project_id)
        if not project:
            return None

        # Run sync
        return worktree_manager.sync_worktrees_for_project(project_id)

    result = await run_sync(_sync)
    if result is None:
        return WorktreeSyncResponse(
            is_git_repo=False,
            active_worktrees=0,
            cleaned_up=[],
            imported=0
        )

    return WorktreeSyncResponse(
        is_git_repo=result.get("is_git_repo", False),
        active_worktrees=result.get("active", 0),
        cleaned_up=result.get("cleaned_up", []),
        imported=result.get("imported", 0)
    )


# ============================================================================
# Session Sync - Import Claude Code sessions
# ============================================================================

class SessionSyncResponse(BaseModel):
    """Response from session sync operation"""
    imported_count: int
    skipped_count: int
    errors: List[str]
    sessions: List[dict]


def _resolve_sync_profile_id(requested: Optional[str], project: dict) -> str:
    """The agent imported sessions are filed under.

    The app seeds no agents, so there is no "default" to fall back on.
    """
    if requested:
        if not database.get_profile(requested):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Agent not found: {requested}")
        return requested
    default_id = (project.get("settings") or {}).get("default_profile_id")
    if default_id and database.get_profile(default_id):
        return default_id
    profiles = database.get_all_profiles()
    if not profiles:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No agents are configured; create an agent before importing sessions.",
        )
    return profiles[0]["id"]


@router.post("/{project_id}/sync-sessions", response_model=SessionSyncResponse)
async def sync_project_sessions(
    request: Request,
    project_id: str,
    profile_id: Optional[str] = Query(None, description="Agent for imported sessions; defaults to the project's default agent, else the first agent"),
    token: str = Depends(require_auth)
):
    """
    Sync Claude Code sessions for a project.

    Discovers and imports sessions from ~/.claude/projects/ that were created
    directly in Claude Code but are not yet tracked in the AI Shuffle database.

    This endpoint:
    1. Finds the Claude projects directory matching this project's working dir
    2. Discovers all JSONL session files not already in the database
    3. Imports each session with metadata (title, message count, token usage)

    Should be called when viewing a project's session list to ensure all
    sessions are visible, regardless of whether they were created in
    Claude Code or AI Shuffle.

    Args:
        project_id: The project to sync sessions for
        profile_id: The agent for imported sessions. Defaults to the project's
            default agent, else the first agent; 409 when there are no agents.

    Returns:
        imported_count: Number of sessions successfully imported
        skipped_count: Number of sessions skipped (already imported or errors)
        errors: List of error messages for failed imports
        sessions: List of newly imported session objects
    """
    from app.core.session_sync import session_sync_service

    # Check project access
    check_project_access(request, project_id)

    def _sync():
        # ONE hop: the existence probe plus the import, which scans and parses
        # every JSONL session file under the Claude projects dir and inserts
        # rows for the new ones — all of it blocking.
        # Verify project exists
        project = database.get_project(project_id)
        if not project:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Project not found: {project_id}"
            )

        # Run session sync
        return session_sync_service.sync_project_sessions(
            project_id=project_id,
            profile_id=_resolve_sync_profile_id(profile_id, project),
        )

    result = await run_sync(_sync)

    return SessionSyncResponse(
        imported_count=result["imported_count"],
        skipped_count=result["skipped_count"],
        errors=result["errors"],
        sessions=result["sessions"]
    )
