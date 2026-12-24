"""
Worktree session creation endpoint.

Extracted from sessions.py for maintainability. The sub-router is
included in the main sessions router for backward compatibility.
"""

import asyncio
import contextlib
import functools
import shutil
import uuid
import weakref
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Depends, status, Request

import hashlib
from pydantic import BaseModel, Field
from app.core.ttl_cache import TTLCache

from app.db import database, mobile_tool_identity
from app.core.session_title import derive_session_title
from app.db.async_database import run_sync
from app.api.auth import require_auth, get_api_user_from_request
from app.api.common import ATTACHMENTS_NEED_LOCAL_CHECKOUT, require_origin_access
from app.api.sessions_helpers import (
    CreateWorktreeSessionRequest,
    WorktreeSessionResponse,
    resolve_api_user_profile,
)

import logging
logger = logging.getLogger(__name__)

# Sub-router — included by the main sessions router (no prefix needed)
worktree_router = APIRouter(tags=["Sessions"])


_SESSION_CREATE_OVERRIDE_KEYS = {
    "title",
    "is_active",
    "provider_id",
    "derive_provider_from_profile",
    "model",
    "effort",
    "permission_mode",
    "context_window",
    "voice_config",
    "fast",
    "speed",
    "mode",
    "hidden",
}

# What a worker's ``git-op`` handler answers for a param it does not know
# (app/network/git.py ``handle_op``). Older workers send it for ``session_id``.
_UNSUPPORTED_GIT_OP_PARAMS = "Unsupported Git operation parameters"


# One lock per (project_v2, branch) being minted by new-session intake. Weak
# values: an entry lives only while a request holds or awaits it.
_NEW_BRANCH_INTAKE_LOCKS: "weakref.WeakValueDictionary[tuple[str, str], asyncio.Lock]" = (
    weakref.WeakValueDictionary()
)


def _new_branch_intake_lock(project_v2_id: str, branch: str) -> asyncio.Lock:
    key = (project_v2_id, branch)
    lock = _NEW_BRANCH_INTAKE_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _NEW_BRANCH_INTAKE_LOCKS[key] = lock
    return lock


def new_branch_exists_detail(branch: str) -> str:
    """409 detail for a "create new branch" request naming an existing branch."""
    from app.core.checkout_manager import new_branch_exists_detail as detail

    return detail(branch)


def _merge_session_create_overrides(
    base: Dict[str, Any], overrides: Optional[dict]
) -> Dict[str, Any]:
    """Apply presentation/run-binding overrides without allowing identity changes."""
    unknown = set(overrides or {}) - _SESSION_CREATE_OVERRIDE_KEYS
    if unknown:
        raise ValueError(f"Unsupported session create overrides: {sorted(unknown)}")
    merged = {**base, **(overrides or {})}
    if merged.get("context_window"):
        # A window the model does not offer is ignored, never stamped as the
        # new chat's pin (the picker's check). Blocking: callers run in a thread.
        from app.core.model_registry import offered_context_window

        merged["context_window"] = offered_context_window(merged, merged["context_window"])
    return merged


_RUN_BINDING_KEYS = (
    "model", "effort", "permission_mode", "context_window", "fast", "speed",
    "workspace_project_ids",
)


def persist_promptless_run_binding(session_id: str, overrides: Optional[dict]) -> None:
    """Store the composer's picks on a session created without a first turn.

    A first turn persists its overrides as the session's run binding
    (``turn_manager``). A promptless create has no turn yet, so it writes the
    same binding here; otherwise a call or a later server-initiated turn would
    run on defaults instead of the composer's model and permission mode.
    """
    binding = {k: (overrides or {}).get(k) for k in _RUN_BINDING_KEYS}
    window = binding.pop("context_window")
    if any(value is not None for value in binding.values()):
        database.set_session_run_binding(session_id, **binding)
    if window:
        # Checked against the model just saved, as the picker checks it: a
        # window the model does not offer is ignored, never saved as the pin.
        from app.core.model_registry import offered_context_window

        window = offered_context_window(database.get_session(session_id), window)
        if window is not None:
            database.set_session_run_binding(session_id, context_window=window)


def _migrate_uploads_to_dir(
    project_id: str,
    target_dir: Path,
    file_paths: List[str],
    migrated_paths: Optional[dict] = None,
    composer: bool = False,
) -> List[str]:
    """Copy uploaded files from the project dir into ``target_dir``.

    Shared core of the upload-migration flow: ``target_dir`` is a worktree dir
    for the worktree flow, or the project's own main checkout for the
    non-worktree (cloud "run in main checkout") flow. Returns a list of
    human-readable error messages; a missing or mis-rooted file does not abort
    the whole migration.

    ``composer`` (install-owner requests only, ``session_modes.composer_owner``)
    also admits the areas the owner's
    composer stages into before a project is picked
    (``upload_transfer.composer_staging_roots``); such a file lands in
    ``target_dir/uploads`` under a free name.
    """
    from app.core.project_utils import get_project_working_dir

    errors: List[str] = []
    if not target_dir.exists():
        return [f"Target directory does not exist: {target_dir}"]

    project = database.get_project(project_id) if project_id else None
    project_dir = Path(get_project_working_dir(project or project_id)).resolve() if project_id else None
    from app.core import upload_transfer
    # Validate before copying too: a symlink in uploads must not escape the
    # staging root, nor may the destination uploads directory point elsewhere.
    base_session = {"id": "branch-compose", "project_id": project_id}
    own_roots = upload_transfer.admitted_upload_roots(base_session)
    composer_roots = upload_transfer.composer_staging_roots() if composer else []
    for file_path in file_paths:
        try:
            # Pick the admitted area first: a file in another project's uploads
            # folder is foreign even when that project sits inside this one.
            try:
                upload_transfer.upload_root_of(file_path, own_roots)
                foreign = False
            except upload_transfer.UploadLiftError:
                upload_transfer.upload_root_of(file_path, composer_roots)
                foreign = True
            src = Path(file_path).resolve()
            if not src.exists():
                errors.append(f"File not found: {file_path}")
                continue
            try:
                if foreign or project_dir is None:
                    raise ValueError(file_path)
                rel = src.relative_to(project_dir)
            except ValueError:
                if not foreign:
                    errors.append(f"File not in project directory: {file_path}")
                    continue
                from app.core.confined_files import upload
                dest = upload(target_dir, upload_transfer.UPLOADS_SUBDIR, src.name, src.read_bytes())
                if migrated_paths is not None:
                    migrated_paths[file_path] = str(dest)
                continue
            dest = target_dir / rel
            if not upload_transfer._is_under(dest.resolve(), target_dir.resolve()):
                raise upload_transfer.UploadLiftError("Upload destination escapes the checkout")
            if dest.resolve() != src:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(str(src), str(dest))
            if migrated_paths is not None:
                migrated_paths[file_path] = str(dest)
        except Exception as e:  # noqa: BLE001
            errors.append(f"Failed to copy {file_path}: {e}")
    return errors


def _detect_command_meta(prompt: str) -> Tuple[str, Optional[dict]]:
    """Classify a user prompt as a regular message or a slash command.

    Matches the behaviour of ``ChatWebSocketHandler.handle_query`` so the
    message row stored here is identical to one stored via WebSocket.
    """
    stripped = prompt.strip()
    if stripped.startswith("/"):
        parts = stripped.split(None, 1)
        return "command", {
            "command_name": parts[0],
            "command_args": parts[1] if len(parts) > 1 else "",
        }
    return "user", None


def _resolve_default_profile_id(project: Optional[dict], body_profile_id: Optional[str]) -> str:
    """The profile a new session uses: explicit → project default → first profile.

    No legacy project dict (remote-only compose by ``project_v2_id``) skips
    project settings and uses the first profile.

    An install with no agents refuses here rather than handing a literal id
    downstream: ``sessions.profile_id`` has a FK to ``agents``, so a made-up
    fallback would surface as a 500 from the INSERT instead of telling the
    user the one thing they need to do.
    """
    if body_profile_id:
        return body_profile_id
    if project:
        project_settings = project.get("settings") or {}
        profile_id = project_settings.get("default_profile_id")
        if profile_id:
            return profile_id
    profiles = database.get_all_profiles()
    if not profiles:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No agents are configured; create an agent before starting a session.",
        )
    return profiles[0]["id"]


async def _persist_and_broadcast_first_message(
    session_id: str, prompt: str, profile_id: str,
    upload_paths: Optional[List[str]] = None,
) -> None:
    """Store the compose-time first message + backfill the title, then broadcast.

    Shared verbatim by the local and remote branch-session paths so the two can
    never drift on what a new worktree session's history looks like.
    ``upload_paths`` are the attachments the prompt names, left out of the
    title (#1654).
    """
    title = derive_session_title(prompt, list(upload_paths or []))
    msg_role, msg_meta = _detect_command_meta(prompt)

    def _persist_first_message():
        existing = database.get_session(session_id) or {}
        if not (existing.get("title") or "").strip() and title:
            database.update_session(session_id=session_id, title=title)
        database.add_session_message(
            session_id=session_id,
            role=msg_role,
            content=prompt,
            metadata=msg_meta,
            profile_id=profile_id,
        )

    await run_sync(_persist_first_message)

    try:
        from app.core.sync_engine import sync_engine
        await sync_engine.broadcast_message_added(
            session_id=session_id,
            message={"role": "user", "content": prompt, "profile_id": profile_id},
            source_device_id=None,
        )
        if title:
            await sync_engine.broadcast_session_updated(
                session_id=session_id,
                updates={"title": title},
                source_device_id=None,
            )
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Failed to broadcast first message: {e}")


def _broadcast_session_created(session_id: str) -> None:
    """Fire-and-forget sidebar refresh for a freshly created session."""
    try:
        from app.core.detached_tasks import spawn_detached
        from app.core.sync_engine import sync_engine
        spawn_detached(sync_engine.broadcast_user_session_created(
            user_id="admin",
            session_id=session_id,
            source_device_id=None,
        ))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Failed to broadcast session creation: {e}")


async def _preflight_remote_target(
    target_instance_id: str, pv2: dict
) -> None:
    """Refuse a device pick that cannot possibly run this branch session.

    DB-ONLY and BEFORE anything is created — a session pinned to a device that
    can't materialize its checkout is stranded, not merely slow. Two gates:

      * the target is a registered install that is currently online;
      * the target has an ACTIVE **BASE** checkout of this project, asked via
        the shared ``checkouts.has_active_base_checkout`` predicate — the SAME
        function the cluster git-state API uses for its per-device ``eligible``
        flag, so the composer badge and this gate can never disagree.
        Deliberately NOT ``capable_runners``: that helper matches ANY active
        checkout row for the project, including a branch-only worktree row, and
        creating a branch needs a base checkout to fork from, so a branch-only
        match would queue an op that can only fail.

    Raises HTTPException(409) with wording matching the local 409 family.
    """

    install = await run_sync(database.get_install, target_instance_id)
    if not install:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Unknown device — pick another device.",
        )
    device = install.get("device_name") or target_instance_id
    if not install.get("approved", True):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{device} is waiting for admin approval. Approve and restart it first.",
        )
    if not install.get("online"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{device} is offline. Bring it online or pick another device.",
        )

    from app.network import git as network_git
    try:
        eligible = await network_git.eligible(target_instance_id, pv2["id"])
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail="Selected worker Git state is unavailable") from exc
    if not eligible:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"This project isn't checked out on {device} yet. Clone the "
                f"repository there and open the project, then create the branch "
                f"session."
            ),
        )


def _remote_branch_claimed(project_v2_id: str, branch: str, target: str) -> bool:
    """Whether a session here is already bound to ``branch`` on ``target``."""
    return any(
        target in (row.get("instance_id"), row.get("owner_device_id"))
        for row in database.list_sessions_for_v2_branch(project_v2_id, branch)
    )


def _insert_branch_session(
    body: CreateWorktreeSessionRequest, session_id: str, profile_id: str, project_v2_id: str,
    api_user_id: Optional[str], creator: Optional[dict], overrides: Optional[dict],
    target_instance_id: Optional[str] = None,
) -> None:
    """Commit the branch with the session, before either worker publishes it."""
    prompt = (body.prompt or "").strip()
    # Local uploads can change the prompt; derive their title after migration.
    # A remote owner must get the title with the row, not from a later copy.
    title = ""
    if target_instance_id or (prompt and not body.pending_upload_paths):
        title = derive_session_title(prompt, list(body.pending_upload_paths or []))
    fields = _merge_session_create_overrides({
        "session_id": session_id, "profile_id": profile_id, "project_id": body.project_id or None,
        "project_v2_id": project_v2_id, "branch": body.branch_name, "title": title,
        "api_user_id": api_user_id, "is_active": True, "target_instance_id": target_instance_id,
    }, overrides)
    database.create_session(**fields)
    if creator:
        # A paired device keeps the chat it created (#1877).
        mobile_tool_identity.bind(session_id, creator, new=True)
    if not prompt:
        persist_promptless_run_binding(session_id, body.overrides)


async def _create_remote_branch_session(
    body: CreateWorktreeSessionRequest,
    project: Optional[dict],
    api_user_id: Optional[str],
    pv2: dict,
    target_instance_id: str,
    session_create_overrides: Optional[dict] = None,
    creator: Optional[dict] = None,
    entry: Any = False,
    composer: bool = False,
) -> WorktreeSessionResponse:
    """Create a branch session that will materialize on ANOTHER install.

    ``entry`` is ``session_modes.person_entry`` of the request's principal:
    whether the owner entered the opening prompt.

    Nothing is written to this machine's disk: no ``ensure_checkout``, no upload
    migration. Instead the session is created PINNED to the target, a
    durable ``ensure_worktree`` git op is queued for it (that row is the
    carrier of the ``create_new_branch`` intent), and any pending uploads are
    lifted into upload blobs attached to the first turn. The first turn is submitted
    ``no_kick`` + a claim-loop wake, exactly like the WS remote path.

    ``worktree_path`` comes back None — the path will exist on the target, not
    here, and inventing one would be a lie.
    """
    from app.core import turn_claim, turn_manager, upload_transfer

    branch_name = body.branch_name

    # 1. Preflight BEFORE creating anything.
    await _preflight_remote_target(target_instance_id, pv2)

    # 2. Mint the session id up front so the upload lift (which can fail the
    #    whole request) happens before a session row exists — a refused create
    #    must leave nothing behind.
    session_id = str(uuid.uuid4())
    profile_id = _resolve_default_profile_id(project, body.profile_id)
    prompt = (body.prompt or "").strip()

    # A "new" branch must really be new (#1528), as on local intake. This
    # install cannot see the target's refs (the target's ensure_worktree op is
    # the authority and refuses there), but a session it already created on
    # the same target for this branch proves the name is taken: refuse now,
    # with the composer's stable 409, before anything is written. The lock
    # makes two concurrent creations of one name resolve to one owner.
    intake_lock = (
        _new_branch_intake_lock(pv2["id"], branch_name)
        if body.create_new_branch
        else contextlib.nullcontext()
    )
    async with intake_lock:
        if body.create_new_branch and await run_sync(
            _remote_branch_claimed, pv2["id"], branch_name, target_instance_id
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=new_branch_exists_detail(branch_name),
            )

        # Blobs are carried BY A TURN, so they are only lifted when this
        # request also supplies the first prompt. The promptless compose flow
        # (createWorktree, which POSTs first and sends the message over the WS
        # afterwards) carries its paths on that follow-up query instead — lifting
        # them here would orphan them with no turn to attach them to.
        upload_blob_ids: List[str] = []
        if body.pending_upload_paths and prompt:
            try:
                # Each file lifts from the admitted area that holds it. The
                # owner's chip may have been staged before the project,
                # worktree or worker was picked (chat-uploads, another project).
                upload_blob_ids = await run_sync(functools.partial(
                    upload_transfer.lift_session_paths_to_blobs,
                    body.pending_upload_paths,
                    {"id": session_id, "project_id": body.project_id, "project_v2_id": pv2["id"]},
                    composer=composer,
                    project_v2_id=pv2["id"],
                ))
            except Exception as e:  # noqa: BLE001 — refuse, never half-create
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"Couldn't send your attachments to the other device: {e}"
                    ),
                ) from e

        await run_sync(
            _insert_branch_session, body, session_id, profile_id, pv2["id"],
            api_user_id, creator, session_create_overrides, target_instance_id,
        )
    # Keep the submitted text even if the owner takes longer than the request
    # timeout. A timeout does not mean the remote session was never created.
    _broadcast_session_created(session_id)
    if prompt:
        await _persist_and_broadcast_first_message(
            session_id, prompt, profile_id, list(body.pending_upload_paths or []))
    from app.network import control, engine, git as network_git
    ctx = engine.context()
    remote_device = network_git.device_id(target_instance_id) if ctx else None
    if ctx and remote_device != ctx.device_id:
        row = await run_sync(database.get_session, session_id)
        try:
            # The label travels in the request, not the copy: the worker that
            # runs a chat never takes its label from a copy (#1873, #1877).
            label = (creator or {}).get("owner") or row.get("provenance_owner")
            await control.call(remote_device, "sessions", {
                "session": {**row, "branch": branch_name, "provenance_owner": label},
                "uploads": await network_git.export_uploads(upload_blob_ids),
            })
        except (control.RunnerUnreachable, control.ControlRefused) as exc:  # maybe-applied: "did not confirm"
            raise HTTPException(
                status_code=503 if isinstance(exc, control.RunnerUnreachable) else 409,
                detail=(f"The other worker did not confirm session creation. Session {session_id} "
                        + ("keeps your submitted message. " if prompt else "is still listed here. ")
                        + "No turn was sent. Check that session before retrying; the remote request may still finish."),
            ) from exc
    else:
        remote_device = None

    # 4. Queue the checkout work for the target. This row carries
    #    ``create_new_branch`` — a brand-new branch exists on no disk anywhere,
    #    so the intent has to travel durably or the session can never spawn.
    op_params = {
        "branch": branch_name,
        "base_branch": body.base_branch,
        "create_new_branch": bool(body.create_new_branch),
    }
    if body.create_new_branch:
        # Request identity for the target's new-branch refusal (#1528): a
        # retried op for THIS session may find the branch it already
        # minted; any other session asking to "create" it is refused. Only
        # sent for a new branch: an existing-branch op never reads it.
        op_params["session_id"] = session_id
    try:
        await network_git.enqueue(
            target_instance_id,
            "ensure_worktree",
            project_v2_id=pv2["id"],
            params=op_params,
        )
    except control.ControlRefused as exc:
        # A worker from before #1528's remote refusal rejects the unknown
        # ``session_id`` param before inserting anything, and it has no
        # new-branch refusal to feed. Re-send the params it understands so a
        # mixed-version cluster keeps creating sessions.
        if "session_id" not in op_params or (
            _UNSUPPORTED_GIT_OP_PARAMS not in str(exc)
        ):
            raise
        logger.warning(
            "Worker %s does not accept ensure_worktree session_id; re-sending "
            "without it (update the worker for its new-branch refusal)",
            target_instance_id,
        )
        op_params.pop("session_id")
        await network_git.enqueue(
            target_instance_id,
            "ensure_worktree",
            project_v2_id=pv2["id"],
            params=op_params,
        )

    query_started = False
    if prompt:
        try:
            payload: dict = {}
            if api_user_id:
                payload["api_user_id"] = api_user_id
            if upload_blob_ids:
                payload["upload_blob_ids"] = upload_blob_ids
                payload["upload_paths"] = list(body.pending_upload_paths or [])
            portable_profile = None if profile_id == "claude-code" else profile_id
            if remote_device:
                await turn_manager.reactivate_for_send(session_id, "worktree", payload)
                await control.submit_turn(
                    remote_device, session_id=session_id, source="worktree", prompt=prompt,
                    profile_id=portable_profile, project_id=None,
                    overrides=body.overrides, payload=payload or None, owner_send=True,
                    command_id=body.client_message_id,
                    person_entered=entry,  # the opening prompt, if the owner's
                )
            else:
                await turn_manager.submit_async(
                    session_id, "worktree", prompt=prompt, profile_id=portable_profile,
                    project_id=body.project_id or None, overrides=body.overrides,
                    explicit_permission=True,
                    payload=payload or None, no_kick=True,
                    command_id=body.client_message_id,
                    person_entered=entry,  # the opening prompt, if the owner's
                )
                await run_sync(turn_claim.notify_turns_changed, session_id)
            query_started = True
        except Exception as e:  # noqa: BLE001
            logger.exception(f"Failed to submit remote branch-session turn: {e}")
            query_started = False

    actual_base = body.base_branch if body.create_new_branch else branch_name
    return WorktreeSessionResponse(
        session_id=session_id,
        worktree_id=None,
        branch_name=branch_name,
        base_branch=actual_base,
        # The checkout lives on the target's disk; there is no local path.
        worktree_path=None,
        status="active",
        query_started=query_started,
        upload_migration_errors=None,
    )


async def _create_v2_branch_session(
    body: CreateWorktreeSessionRequest,
    project: Optional[dict],
    api_user_id: Optional[str],
    pv2: Optional[dict] = None,
    *,
    session_create_overrides: Optional[dict] = None,
    creator: Optional[dict] = None,
    entry: Any = False,
    composer: bool = False,
) -> WorktreeSessionResponse:
    """V2 branch-intake: create a branch session WITHOUT a legacy worktree row.

    ``creator`` (``mobile_tool_identity.request_principal``) is the paired
    device that asked, recorded on the new chat as the chat socket records
    the chats it creates (#1877); None for the owner login or an API key.
    ``entry`` is ``session_modes.person_entry`` of the request's principal
    (whether the owner entered the opening prompt); a caller that states
    none, such as the voice assistant's prompt-less branch chat, is not one.

    The session records only its logical ``sessions.branch`` + origin-keyed
    ``project_v2_id``; the deterministic per-runner checkout
    (``{base_checkout_dir}/.fluid/worktrees/{sanitized_branch}``) is materialized here via
    ``checkout_manager.ensure_checkout`` (so uploads can be migrated into it and
    the response can report the path), and re-materialized idempotently by the
    resolver at spawn. ``worktree_id``/``worktree_branch``/``worktree_path`` stay
    NULL — no md5-hash worktree dir, no ``worktrees`` row. Legacy worktree
    sessions (existing rows) keep working through the unchanged legacy path.
    """
    from app.core import project_resolver, checkout_manager, upload_transfer
    from app.core.config import settings

    branch_name = body.branch_name

    # 0. Composer device pick. A target that is not us takes the remote
    #    path: nothing is materialized here, a durable git op carries the
    #    checkout work to the target, and uploads travel as upload blobs.
    target_instance_id = (body.target_instance_id or "").strip() or None
    if target_instance_id == settings.effective_instance_id:
        target_instance_id = None

    # Without a project dir here, only the install owner's composer chips have
    # a source: lifted to another worker, or copied into this worker's checkout
    # below (a request naming the project by its shared id alone). The route's
    # own check states the same rule.
    if body.pending_upload_paths and not (body.project_id and project) and not (
        composer and await run_sync(upload_transfer.composer_staged, body.pending_upload_paths)
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ATTACHMENTS_NEED_LOCAL_CHECKOUT,
        )

    # 1. Origin-keyed project_v2. The HTTP path passes the row already
    #    resolved by ``require_origin_access``; direct callers still look it
    #    up. ``project_v2_id`` is a direct get (no local ``projects`` row).
    #    ``project_id`` self-heals / self-seeds a post-v60 project.
    if pv2 is None:
        if body.project_v2_id:
            from app.db import projects_v2 as projects_v2_db

            pv2 = await run_sync(projects_v2_db.get_project_v2, body.project_v2_id)
            if not pv2:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Project not found: {body.project_v2_id}",
                )
        else:
            session_stub = {"project_id": body.project_id}
            pv2 = await run_sync(project_resolver.resolve_project_v2, session_stub)
            if not pv2:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail=(
                        f"Could not resolve an origin-keyed project for '{body.project_id}'. "
                        f"The project may not be fully initialized on this device."
                    ),
                )

    if target_instance_id:
        return await _create_remote_branch_session(
            body,
            project,
            api_user_id,
            pv2,
            target_instance_id,
            session_create_overrides,
            creator,
            entry,
            composer,
        )

    # 2. Materialize the deterministic (project, branch) checkout. Idempotent with
    #    the spawn path. Threads the caller's fork intent: ``create_new_branch``
    #    mints ``branch_name`` from ``base_branch``; otherwise an existing branch is
    #    checked out (local) or recovered from origin, and a branch that exists
    #    nowhere yields None (never a silently-fabricated empty branch). None → the
    #    branch isn't materializable on this runner (no base checkout, or a
    #    non-new branch absent locally and on origin).
    #    A "new" branch must really be new (#1528). If it already exists, the
    #    deterministic checkout lookup would silently bind this session to the
    #    checkout another session already works in (e.g. a back-to-back compose
    #    that still carried the previous task's branch). Refuse instead; the
    #    per-(project, branch) lock makes two concurrent mints of one name
    #    resolve to exactly one owner.
    try:
        await run_sync(checkout_manager.require_worktree_project, pv2)
    except checkout_manager.WorktreeError as exc:
        raise HTTPException(409, str(exc)) from exc

    if body.create_new_branch:
        async with _new_branch_intake_lock(pv2["id"], branch_name):
            if await run_sync(checkout_manager.local_branch_exists, pv2, branch_name):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=new_branch_exists_detail(branch_name),
                )
            try:
                checkout_path = await run_sync(
                    checkout_manager.ensure_checkout,
                    pv2,
                    branch_name,
                    base_branch=body.base_branch,
                    create_new_branch=True,
                    raise_add_errors=True,
                )
            except checkout_manager.BaseBranchUnavailableError as exc:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
            except checkout_manager.WorktreeAddError:
                # Any other add failure keeps the generic answer below.
                checkout_path = None
    else:
        checkout_path = await run_sync(
            checkout_manager.ensure_checkout,
            pv2,
            branch_name,
            base_branch=body.base_branch,
            create_new_branch=False,
        )
    if not checkout_path:
        if not body.create_new_branch:
            detail = (
                f"Branch '{branch_name}' couldn't be prepared on this device — it "
                f"isn't checked out here and wasn't found locally or on origin. "
                f"Push it from the device that has it, or create it as a new branch."
            )
        else:
            detail = (
                "This project isn't checked out on this device yet. Clone the "
                "repository here and open the project, then create the branch session."
            )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=detail,
        )

    # 3. Create the session bound to branch + project_v2 (NO legacy worktree row).
    session_id = str(uuid.uuid4())
    profile_id = _resolve_default_profile_id(project, body.profile_id)

    await run_sync(
        _insert_branch_session, body, session_id, profile_id, pv2["id"],
        api_user_id, creator, session_create_overrides,
    )

    # Broadcast so sidebars update immediately (mirrors the legacy path).
    _broadcast_session_created(session_id)

    query_started = False
    upload_migration_errors: Optional[List[str]] = None

    # Migrate pending uploads into the materialized checkout — BEFORE any turn
    # submit and regardless of whether a prompt was supplied (a promptless
    # compose still needs its attachments to land, else real data loss).
    migrated_paths: dict = {}
    if body.pending_upload_paths:
        try:
            upload_migration_errors = await run_sync(
                _migrate_uploads_to_dir,
                body.project_id,
                Path(checkout_path),
                body.pending_upload_paths,
                migrated_paths,
                composer,
            ) or None
            if upload_migration_errors:
                logger.warning(
                    f"Upload migration partial for checkout {checkout_path}: "
                    f"{upload_migration_errors}"
                )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Upload migration failed: {e}")
            upload_migration_errors = [str(e)]

    from app.core import upload_transfer
    prompt = upload_transfer.rewrite_prompt((body.prompt or "").strip(), migrated_paths)
    if prompt:
        # The prompt names the migrated copies now.
        await _persist_and_broadcast_first_message(
            session_id, prompt, profile_id,
            list(migrated_paths.values()) + list(body.pending_upload_paths or []))

        # Submit a durable ``source=worktree`` turn. NO worktree_id — the spawn
        # path resolves cwd via the origin resolver off sessions.branch +
        # project_v2_id (materializing the same checkout idempotently).
        try:
            from app.core import turn_manager
            if upload_migration_errors:
                raise upload_transfer.UploadLiftError("Attachments could not be migrated; reattach before sending")
            await turn_manager.submit_async(
                session_id,
                "worktree",
                prompt=prompt,
                profile_id=profile_id,
                project_id=body.project_id or None,
                overrides=body.overrides,
                explicit_permission=True,
                command_id=body.client_message_id,
                # The opening prompt, person-entered when the owner sent it.
                person_entered=entry,
                payload={
                    **({"api_user_id": api_user_id} if api_user_id else {}),
                    **({"upload_paths": list(migrated_paths.values())} if migrated_paths else {}),
                } or None,
            )
            query_started = True
        except Exception as e:  # noqa: BLE001
            logger.exception(f"Failed to submit v2 branch-session turn: {e}")
            query_started = False

    # Report the ACTUAL base honestly: a newly-minted branch was forked from
    # ``body.base_branch``; an existing/origin-recovered branch was materialized
    # from itself (NOT forked from ``base_branch``), so echo its own name rather
    # than falsely claiming a fork point.
    actual_base = body.base_branch if body.create_new_branch else branch_name

    return WorktreeSessionResponse(
        session_id=session_id,
        worktree_id=None,
        branch_name=branch_name,
        base_branch=actual_base,
        worktree_path=checkout_path,
        status="active",
        query_started=query_started,
        upload_migration_errors=upload_migration_errors,
    )


# The create response can outlive the tab that submitted it. Keep only the
# admitted chat id, briefly; a missing receipt never means "send again".
_opening_receipts = TTLCache(ttl=300, max_entries=1024)


class OpeningReceipt(BaseModel):
    client_message_id: str = Field(max_length=128)
    project_id: Optional[str] = None
    project_v2_id: Optional[str] = None


def _receipt_key(token, body):
    return (hashlib.sha256(token.encode()).digest(), body.client_message_id,
            body.project_id or None, body.project_v2_id or None)


@worktree_router.post("/with-worktree/receipt")
async def opening_receipt(request: Request, body: OpeningReceipt, token: str = Depends(require_auth)):
    from app.api.sessions_helpers import require_session
    session_id = _opening_receipts.get(_receipt_key(token, body))
    if session_id:
        await require_session(request, session_id)
    return {"session_id": session_id}


class NewBranchBase(BaseModel):
    project_id: Optional[str] = None
    project_v2_id: Optional[str] = None
    base_branch: Optional[str] = Field(default=None, max_length=255)
    target_instance_id: Optional[str] = None


_base_refreshes: set[tuple[str, str, str]] = set()


@worktree_router.post("/with-worktree/base")
async def refresh_new_branch_base(
    request: Request, body: NewBranchBase, token: str = Depends(require_auth),
):
    """Fetch the base of the new branch a chat being written will get.

    The composer calls it when writing starts, so that sending need not wait
    for the network. Always answers 200: ``fresh`` is false when the worker or
    the repository's origin can't be reached, and creating the branch then
    does its own fetch.
    """
    from app.core.config import settings
    from app.network import git as network_git

    access = await run_sync(
        require_origin_access, api_user=get_api_user_from_request(request),
        project_id=body.project_id, project_v2_id=body.project_v2_id)
    project = access["project_v2"]
    if not project:
        return {"fresh": False}
    base = (body.base_branch or "").strip()
    key = (project["id"], (body.target_instance_id or "").strip() or settings.effective_instance_id, base)
    if key in _base_refreshes:
        return {"fresh": False}  # On its way already; the send joins it.
    _base_refreshes.add(key)
    try:
        return {"fresh": await network_git.refresh_base(key[1], project["id"], base or None)}
    finally:
        _base_refreshes.discard(key)


@worktree_router.post("/with-worktree", response_model=WorktreeSessionResponse)
async def create_session_with_worktree(
    request: Request,
    body: CreateWorktreeSessionRequest,
    token: str = Depends(require_auth)
):
    """
    Create a new session with an associated git worktree.

    Optionally submits a durable first turn when ``prompt`` is provided, so
    the user can disconnect during creation without cancelling the work.

    This always takes the V2 branch-intake path: the new session records only
    ``sessions.branch`` + ``project_v2_id`` and materializes a deterministic
    per-runner checkout (``checkout_manager.ensure_checkout``) — no legacy
    ``worktrees`` row / md5-hash dir. EXISTING legacy worktree sessions keep
    resolving through the resolver's legacy ladder in ``query_options``.
    """
    # XOR + origin access. Does not 404 on get_project when only
    # ``project_v2_id`` is set (remote-only compose).
    api_user = get_api_user_from_request(request)
    api_user_id: Optional[str] = api_user["id"] if api_user else None
    access = await run_sync(
        require_origin_access,
        api_user=api_user,
        project_id=body.project_id,
        project_v2_id=body.project_v2_id,
    )
    project = access["legacy"]
    from app.api.chat_query import request_composer_owner
    from app.core import upload_transfer
    composer = bool(body.pending_upload_paths) and await run_sync(request_composer_owner, request)
    if body.pending_upload_paths and not project and not (
        composer and await run_sync(upload_transfer.composer_staged, body.pending_upload_paths)
    ):
        # Without a checkout here only the install owner's composer chips can
        # travel (lifted to the target below); anything else has no source.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ATTACHMENTS_NEED_LOCAL_CHECKOUT,
        )
    from app.api.chat_ws_handler import _valid_client_message_id
    if body.client_message_id is not None and not _valid_client_message_id(body.client_message_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="client_message_id must be a client- handle",
        )
    # Assigned agents bind the agent before the project-default fallback, so a
    # restricted key never lands on a default outside its set.
    if api_user and api_user.get("profile_ids"):
        body = body.model_copy(update={
            "profile_id": resolve_api_user_profile(api_user, body.profile_id),
        })

    from app.core.mobile_tool_identity import request_principal
    creator = await run_sync(request_principal, request)
    from app.api.chat_query import request_person_entry
    entry = await run_sync(request_person_entry, request)
    response = await _create_v2_branch_session(
        body, project, api_user_id, access["project_v2"], creator=creator, entry=entry,
        composer=composer,
    )
    if response.query_started and body.client_message_id:
        _opening_receipts.set(_receipt_key(token, body), response.session_id)
    return response
