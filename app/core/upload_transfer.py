"""Cross-install upload delivery — lift at send, materialize at spawn.

An upload is staged on the disk of whichever install served the upload endpoint.
When the turn that references it runs on ANOTHER install, that path means
nothing there. This module is the whole transport, and it is DB-mediated by
design: there is no device-to-device HTTP in this cluster (``base_url`` is
optional and guessed; the legacy relay was deleted and is not to be rebuilt).

Two halves:

* :func:`lift_paths_to_blobs` runs on the SENDING install, at send time. It
  validates each path resolves under the project's own directory (so a prompt
  can never make us read arbitrary files off disk), enforces the existing 50 MB
  upload cap, and writes the bytes into ``upload_blobs`` rows. Any failure
  raises :class:`UploadLiftError` — the caller FAILS THE SEND rather than
  letting an attachment silently vanish.

* :func:`materialize_blobs_for_turn` runs on the EXECUTING install, at spawn
  time. It writes each blob into ``<working_dir>/uploads/<filename>`` (with the
  same ``_1``/``_2`` collision suffixes ``_perform_project_upload`` uses), NULLs
  the bytes, and returns a ``{source_path: local_path}`` mapping that
  :func:`rewrite_prompt` applies to the prompt as exact-string replacement.
  A blob whose bytes are already gone AND whose file is missing raises rather
  than letting the turn run with a dead path.
"""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

# The uploads sub-directory materialized blobs land in, matching where
# ``_perform_project_upload`` stages them on the serving install.
UPLOADS_SUBDIR = "uploads"


class UploadLiftError(Exception):
    """A staged upload could not be carried to the executing install.

    Raised by :func:`lift_paths_to_blobs` (send side) and
    :func:`materialize_blobs_for_turn` (spawn side). Both callers surface it —
    the send is refused, or the turn fails — because the alternative is a
    prompt referencing a file that does not exist where the agent will look.
    """


def _max_upload_size() -> int:
    """The existing 50 MB project-upload cap, imported rather than duplicated."""
    from app.api.projects import MAX_UPLOAD_SIZE

    return MAX_UPLOAD_SIZE


def _project_dir(project_row: Dict[str, Any]) -> Path:
    """The legacy project's working directory, resolved."""
    from app.core.project_utils import get_project_working_dir

    return Path(get_project_working_dir(project_row)).resolve()


def _is_under(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def session_upload_dir(session_id: str) -> Path:
    """Stable, path-safe staging root, isolated from every other session."""
    from app.core.config import settings
    key = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    return settings.effective_workspace_dir / "session-uploads" / key


def stage_session_upload(session_id: str, filename: str, content: bytes) -> Dict[str, Any]:
    """Write bytes into the session's staging area; the send lifts them from there."""
    from app.core.config import settings
    from app.core.confined_files import upload

    workspace = settings.effective_workspace_dir
    stage = session_upload_dir(session_id).relative_to(workspace).as_posix()
    destination = upload(workspace, stage, filename, content)
    return {
        "filename": destination.name,
        "path": destination.relative_to(workspace).as_posix(),
        "full_path": destination.as_posix(),
        "size": len(content),
    }


def staged_read_dir(session_id: str) -> Optional[str]:
    """This session's staging folder, once it holds an upload, else ``None``.

    A message names a staged file by its absolute path, outside the checkout
    the turn runs in, so the turn needs this folder as a readable one.
    """
    from app.core.config import settings

    folder = session_upload_dir(session_id)
    if not folder.is_dir() or _staging_root(folder, settings.effective_workspace_dir) is None:
        return None
    return str(folder)


def _checkout_folder_gone(row: Dict[str, Any]) -> bool:
    """Whether a registered checkout has no folder, or only the empty one a
    Windows lock leaves behind: the two states a turn start restores."""
    from app.core import checkout_manager

    if not row.get("path"):
        return True
    path = checkout_manager._resolve_checkout_path(row["path"])
    return not os.path.lexists(path) or checkout_manager._is_empty_cleanup_remnant(path, row)


def resolve_upload_target(session: Dict[str, Any]) -> tuple[Optional[str], bool]:
    """Read-only admission shared by both upload routes and direct writers.

    Return (existing local cwd, needs per-session staging). A remote or new
    checkout may stage, and so may one whose folder is gone, as settling a chat
    leaves it: Send restores that one. A folder Send would refuse (on another
    branch, or files that are not a checkout) is refused here with the same
    diagnostic. Never create a checkout while uploading.
    """
    from app.core import project_resolver
    from app.core.config import settings
    from app.core.placement import resolve_placement
    from app.core.query_options import worktree_unavailable_error
    from app.network.control import owner_of

    decision = resolve_placement(session)
    remote = owner_of(session) or (
        decision.kind == "runner" and decision.runner_id != settings.effective_instance_id
    )
    cwd = project_resolver.resolve_existing_cwd(session) if not remote else None
    bound = bool(session.get("branch") or session.get("worktree_branch")
                 or session.get("worktree_id") or session.get("worktree_path"))
    staging = bound and bool(remote or decision.kind == "none")
    if not remote and not cwd:
        error = worktree_unavailable_error(session)
        row = project_resolver.resolve_local_checkout(session) if error else None
        if row and not _checkout_folder_gone(row):
            from app.db import git_ops

            project = project_resolver.resolve_project_v2(session)
            branch = session.get("branch") or session.get("worktree_branch")
            # Send can still claim/wait for this durable checkout intent. Keep
            # staging until then, without running or changing the operation.
            if not branch or not git_ops.find_matching(
                settings.effective_instance_id, project["id"], "ensure_worktree", branch
            ):
                raise error
        staging = staging or bool(error)
    return cwd, staging


def stage_admitted_session_upload(session: Dict[str, Any], filename: str, data: bytes) -> Dict[str, Any]:
    """Recheck the read-only admission immediately before a staging write."""
    resolve_upload_target(session)
    return stage_session_upload(session["id"], filename, data)


def split_session_staged_paths(paths: List[str], session_id: str) -> tuple[List[str], List[str]]:
    """Separate this session's staged files from files in a project checkout."""
    root = session_upload_dir(session_id).resolve()
    staged: List[str] = []
    others: List[str] = []
    for raw in paths:
        (staged if _is_under(Path(raw).resolve(), root) else others).append(raw)
    return staged, others


def _staging_root(root: Path, base: Path) -> Optional[Path]:
    """``root`` resolved, when it is a real folder strictly inside ``base``.

    A link (symlink or junction) as the staging folder itself would widen the
    root to wherever it points, ``.`` included, so the folder must resolve to
    its own name under its resolved parent, as ``confined_files.upload``
    writes it; None otherwise.
    """
    resolved = root.resolve()
    base = base.resolve()
    if resolved == base or not _is_under(resolved, base):
        return None
    if root.is_symlink() or resolved != root.parent.resolve() / root.name:
        return None
    return resolved


def composer_staging_roots() -> List[Path]:
    """Where the owner's composer stages a file before it knows the session.

    The composer picks the upload area from its state at attach time: the chat
    lane's ``chat-uploads`` with no project, or a project's ``uploads`` folder
    once one is picked. The owner can change the project, worktree choice or
    worker before sending, so a send from the owner also admits these areas.
    Each root is checked against its own base, never a wider folder.
    """
    from app.core.config import settings
    from app.core.session_modes import chat_uploads_dir
    from app.db import database

    workspace = settings.effective_workspace_dir.resolve()
    pairs = [(chat_uploads_dir(), workspace)]
    for project in database.get_all_projects() or []:
        try:
            base = _project_dir(project)
        except Exception:  # noqa: BLE001 — an unreadable project admits nothing
            continue
        pairs.append((base / UPLOADS_SUBDIR, base))
    roots: List[Path] = []
    for root, base in pairs:
        real = _staging_root(root, base)
        if real is not None and real not in roots:
            roots.append(real)
    return roots


def composer_staged(paths: List[str]) -> bool:
    """Whether every path is in an area the owner's composer stages into.

    For a refusal that runs before any session exists (no project here, or
    the project was cleared): the caller must already know the sender is the
    install owner (``session_modes.composer_owner``).
    """
    roots = composer_staging_roots()
    try:
        for raw in paths:
            upload_root_of(raw, roots)
    except UploadLiftError:
        return False
    return bool(paths)


def admitted_upload_roots(session: Dict[str, Any], *, composer: bool = False) -> List[Path]:
    """Resolved folders this session may take attachments from.

    ``composer`` adds :func:`composer_staging_roots`; only a send from the
    install owner (``session_modes.composer_owner``, decided on the worker that
    received it) may pass it: those areas span every project, so a paired
    device without owner authority, an API key or a preview keeps the
    session's own roots.
    """
    from app.core.config import settings
    from app.core import project_resolver
    from app.core.session_modes import chat_uploads_dir, owner_chat_dir, runs_in_owner_chat_folder

    if not session or not session.get("id"):
        raise UploadLiftError("Attachment session is unavailable.")
    workspace = settings.effective_workspace_dir.resolve()
    roots = [(session_upload_dir(session["id"]), workspace)]
    if runs_in_owner_chat_folder(session):
        roots.append((owner_chat_dir() / UPLOADS_SUBDIR, workspace))
    if session.get("mode") == "chat":
        roots.append((chat_uploads_dir(), workspace))
    elif session.get("project_id") or session.get("project_v2_id"):
        cwd = project_resolver.resolve_existing_cwd(session)
        if cwd:
            base = Path(cwd).resolve()
            roots.append((base / UPLOADS_SUBDIR, base))
        # New Chat stages uploads in this project's base checkout before the
        # explicit branch exists. The subsequent WS send still names that copy.
        if session.get("project_id"):
            from app.db import database
            project = database.get_project(session["project_id"])
            if project:
                base = _project_dir(project)
                roots.append((base / UPLOADS_SUBDIR, base))
    allowed = []
    for root, base in roots:
        real = _staging_root(root, base)
        if real is not None and real not in allowed:
            allowed.append(real)
    if composer:
        allowed += [root for root in composer_staging_roots() if root not in allowed]
    return allowed


def recorded_upload_roots(session: Dict[str, Any]) -> List[Path]:
    """Folders a recorded attachment of this session may still be in.

    A sent message keeps its files where they were staged, but the session can
    change after: attaching a project takes a chat out of the chat lane, so its
    own roots no longer cover a file staged before (#1653). Only for a path
    already proved to be this session's recorded upload by its event/index
    identity: the session's roots plus every area this worker stages uploads
    in, each checked against its own base.
    """
    from app.core.config import settings
    from app.core.session_modes import owner_chat_dir

    roots = admitted_upload_roots(session, composer=True)
    owner_chat = _staging_root(owner_chat_dir() / UPLOADS_SUBDIR, settings.effective_workspace_dir.resolve())
    if owner_chat is not None and owner_chat not in roots:
        roots.append(owner_chat)
    return roots


def upload_root_of(raw: str, roots: List[Path]) -> Path:
    """The admitted root that contains ``raw`` after resolving links."""
    path = Path(raw)
    if path.is_absolute():
        resolved = path.resolve()
        for root in roots:
            if _is_under(resolved, root):
                return root
    raise UploadLiftError("Attachment path is outside this session's upload area.")


def validate_upload_paths(paths: List[str], session: Dict[str, Any], *, composer: bool = False) -> None:
    """Admit provenance only from this session's attachment staging areas.

    Reuse the lift path's resolved containment check, even for local sends that
    never lift bytes. A symlink or traversal must not turn arbitrary client text
    into a trusted attachment when the message is later restored.
    """
    if not paths:
        return
    roots = admitted_upload_roots(session, composer=composer)
    for raw in paths:
        upload_root_of(raw, roots)


def adopt_composer_uploads(paths: List[str], session: Dict[str, Any]) -> Dict[str, str]:
    """Copy owner-composer files the session does not admit into its own area.

    For a send that runs on THIS worker: the turn re-checks its paths against
    the session's own areas when it starts, and a confined agent reads only
    those. Returns ``{staged path: copy}`` for the prompt rewrite; a path the
    session already admits is left alone. Raises for a path neither admits.
    """
    from app.core import project_resolver
    from app.core.config import settings
    from app.core.confined_files import upload
    from app.core.session_modes import chat_uploads_dir, owner_chat_dir, runs_in_owner_chat_folder

    if not paths:
        return {}
    own = admitted_upload_roots(session)
    foreign = []
    for raw in paths:
        try:
            upload_root_of(raw, own)
        except UploadLiftError:
            upload_root_of(raw, composer_staging_roots())
            foreign.append(raw)
    if not foreign:
        return {}
    # The folder this session's agent reads its own uploads from.
    cwd = project_resolver.resolve_existing_cwd(session) if (
        session.get("project_id") or session.get("project_v2_id")) and session.get("mode") != "chat" else None
    # Folders under the workspace are written from it, so one the session has
    # not used yet is created on the way. Written from the RESOLVED workspace,
    # the form chat_uploads_dir() and owner_chat_dir() return, so a workspace
    # reached through a link (or a Windows junction) still yields a relative
    # destination; session_upload_dir() is joined unresolved, so it is made
    # relative to the form it was built from.
    workspace = settings.effective_workspace_dir
    real_workspace = workspace.resolve()
    if cwd:
        base, stage = Path(cwd), UPLOADS_SUBDIR
    elif session.get("mode") == "chat":
        base, stage = real_workspace, chat_uploads_dir().relative_to(real_workspace).as_posix()
    elif runs_in_owner_chat_folder(session):
        base, stage = real_workspace, (owner_chat_dir() / UPLOADS_SUBDIR).relative_to(real_workspace).as_posix()
    else:
        base, stage = real_workspace, session_upload_dir(session["id"]).relative_to(workspace).as_posix()
    limit = _max_upload_size()
    mapping: Dict[str, str] = {}
    for raw in foreign:
        src = Path(raw).resolve()
        if not src.is_file():
            raise UploadLiftError(f"Attachment not found: {raw}")
        if src.stat().st_size > limit:
            raise UploadLiftError(f"Attachment {src.name} is too large (limit {limit // (1024 * 1024)}MB).")
        try:
            dest = upload(base, stage, src.name, src.read_bytes())
        except Exception as exc:  # noqa: BLE001
            raise UploadLiftError(f"Could not move attachment {src.name} to this chat: {exc}") from exc
        mapping[raw] = str(dest)
    return mapping


def upload_owner_id(owner: Optional[str] = None) -> str:
    """Canonical worker identity across legacy instance ids and network aliases."""
    from app.core.config import settings
    from app.network import runners
    owner = owner or settings.effective_instance_id
    return runners.resolve_runner_id(owner) or owner


def _recorded_upload_events(session_id: str, event_id: Optional[str] = None) -> List[Dict[str, Any]]:
    from app.db import session_event_store
    from app.db.base import get_db
    from app.db.session_events import _parse_payload
    with get_db() as conn:
        if event_id is None:
            rows = session_event_store.read(conn.cursor(), session_id, ("id", "payload"), types=("message.user",),
                                            newest_first=True)
        else:
            rows = [{"id": row["id"], "payload": row["payload"]} for row in session_event_store.by_id(
                conn.cursor(), session_id, [event_id], ("id", "payload", "event_type"))
                if row["event_type"] == "message.user"]
    for row in rows:
        row["payload"] = _parse_payload(row.get("payload"))
    return rows


def recorded_upload_references(session_id: str, event: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Mint explicit restore identities from a recorded user event, not a path guess."""
    from app.db import database
    metadata = event.get("payload") or {}
    owner = upload_owner_id(metadata.get("upload_owner_id") or (database.get_session(session_id) or {}).get("instance_id"))
    paths = metadata.get("upload_paths") or []
    if not isinstance(paths, list):
        return []
    return [{"owner_id": owner, "event_id": event["id"], "index": index, "path": path}
            for index, path in enumerate(paths) if isinstance(path, str) and path]


def partition_upload_paths(paths: List[str], session: Dict[str, Any], *,
                           references: Optional[List[Dict[str, Any]]] = None,
                           composer: bool = False) -> tuple[List[str], List[Dict[str, Any]]]:
    """Fresh paths stay fresh; only explicit owner/event/index chips are restores."""
    if not session or not session.get("id"):
        raise UploadLiftError("Attachment session is unavailable.")
    validate_upload_paths(paths, session, composer=composer)
    owner = upload_owner_id(session.get("instance_id"))
    checked = []
    if not isinstance(references or [], list):
        raise UploadLiftError("Invalid attachment references.")
    for ref in references or []:
        if not isinstance(ref, dict) or not isinstance(ref.get("owner_id"), str) or upload_owner_id(ref["owner_id"]) != owner:
            raise UploadLiftError("Attachment reference belongs to another owner.")
        events = _recorded_upload_events(session["id"], str(ref.get("event_id") or ""))
        allowed = recorded_upload_references(session["id"], events[0]) if events else []
        if type(ref.get("index")) is not int or ref not in allowed:
            raise UploadLiftError("Attachment reference is not recorded in this session.")
        if ref["path"] in paths:
            raise UploadLiftError("Fresh and restored attachments share a path; reattach them separately.")
        checked.append(ref)
    return list(paths), checked


def resolve_upload_references(payload: Dict[str, Any], session: Dict[str, Any]) -> Dict[str, Any]:
    """Resolve an event/index identity on its owner, never trust a remote path."""
    from app.db import upload_blobs
    resolved = dict(payload)
    blob_ids = list(payload.get("upload_blob_ids") or [])
    paths = list(payload.get("upload_paths") or [])
    for ref in payload.get("upload_references") or []:
        if (not isinstance(ref, dict) or not isinstance(ref.get("owner_id"), str)
                or not ref["owner_id"] or upload_owner_id(ref["owner_id"]) != upload_owner_id()):
            raise UploadLiftError("Attachment reference belongs to another owner.")
        events = _recorded_upload_events(session["id"], ref.get("event_id") or "")
        metadata = events[0]["payload"] if events else {}
        index = ref.get("index")
        attachments = metadata.get("upload_paths") or []
        if (upload_owner_id(metadata.get("upload_owner_id", ref["owner_id"])) != upload_owner_id(ref["owner_id"])
                or type(index) is not int or index < 0 or index >= len(attachments)):
            raise UploadLiftError("Attachment reference is not recorded in this session.")
        path = attachments[index]
        if path not in paths or ref.get("path") != path:
            raise UploadLiftError("Attachment reference does not match this message.")
        # A failed, not-yet-materialized send keeps its durable blob identity.
        pending = [blob for blob in upload_blobs.get_blobs(metadata.get("upload_blob_ids") or [])
                   if blob["session_id"] == session["id"] and blob["source_path"] == path]
        if metadata.get("not_sent") and pending:
            blob_ids.extend(blob["id"] for blob in pending)
        else:
            # Admitted because the event records it, in the area it was staged
            # in then, never by the client's spelling of it.
            upload_root_of(path, recorded_upload_roots(session))
            if not Path(path).is_file():
                raise UploadLiftError("Recorded attachment is no longer on this owner; reattach it.")
    resolved.pop("upload_references", None)
    if blob_ids:
        resolved["upload_blob_ids"] = list(dict.fromkeys(blob_ids))
    return resolved


def validate_turn_uploads(payload: Dict[str, Any], session: Dict[str, Any], *,
                          recorded: Iterable[str] = ()) -> None:
    """Every queued path is either an owned file or the source of a session blob.

    ``recorded`` names paths :func:`resolve_upload_references` has already
    admitted as this session's recorded uploads; only :func:`admit_turn_uploads`
    passes it.
    """
    from app.db import upload_blobs
    ids = payload.get("upload_blob_ids") or []
    blobs = upload_blobs.get_blobs(ids)
    if len(blobs) != len(ids) or any(blob["session_id"] != session["id"] for blob in blobs):
        raise UploadLiftError("Attachment blob does not belong to this session.")
    sources = {blob["source_path"] for blob in blobs} | set(recorded)
    for path in payload.get("upload_paths") or []:
        if path not in sources:
            validate_upload_paths([path], session)
            if not Path(path).is_file():
                raise UploadLiftError("Attachment is no longer on this owner; reattach it.")


def admit_turn_uploads(payload: Dict[str, Any], session: Dict[str, Any]) -> Dict[str, Any]:
    """Resolve a turn's restored references, then check every path it carries.

    The one admission a turn's attachments pass before it runs, on the worker
    that runs it. A restored reference is admitted by its recorded identity
    (:func:`resolve_upload_references`), so a file staged while the chat had no
    project still goes with the message after one was attached (#1653); fresh
    paths keep the session's current areas.
    """
    recorded = [ref["path"] for ref in payload.get("upload_references") or []
                if isinstance(ref, dict) and isinstance(ref.get("path"), str)]
    resolved = resolve_upload_references(payload, session)
    validate_turn_uploads(resolved, session, recorded=recorded)
    return resolved


def lift_send_uploads(paths: List[str], project_id: Optional[str], session_id: str, *,
                      composer: bool = False) -> List[str]:
    """Lift one send's staged uploads so another worker can receive them.

    ``composer`` (owner sends only) also admits :func:`composer_staging_roots`.
    Raises rather than returning part of them: the caller refuses the send.
    Synchronous (filesystem + DB) — call via ``run_sync`` from async contexts.
    """
    from app.core import project_resolver
    from app.db import database

    # Where each file was staged decides how it lifts. The composer can still
    # name its local project for a chat whose files are session-staged.
    staged, paths = split_session_staged_paths(paths, session_id)
    if not project_id:
        staged, paths = staged + paths, []
    blob_ids: List[str] = []
    if staged:
        session = database.get_session(session_id)
        if not session:
            raise UploadLiftError("Attachment session is unavailable.")
        # A chat with no project lifts from the areas it admits (its staging,
        # chat-uploads, the owner chat folder), each against its own root.
        blob_ids = lift_session_paths_to_blobs(staged, session, composer=composer)
    if not paths:
        return blob_ids
    project = database.get_project(project_id)
    if not project:
        raise UploadLiftError(f"Project not found: {project_id}")
    project_v2_id = None
    try:
        resolved = project_resolver.resolve_project_v2({"project_id": project_id, "id": session_id})
        project_v2_id = (resolved or {}).get("id")
    except Exception:  # noqa: BLE001 — the v2 id is bookkeeping, not a gate
        logger.debug("Upload lift: project_v2 resolve failed for %s", project_id, exc_info=True)
    # A send can mix session staging, a first-message source in main, and an
    # established checkout outside the base project. Select each file's root,
    # rather than losing another attachment by replacing the batch's root.
    session = database.get_session(session_id)
    cwd = project_resolver.resolve_existing_cwd(session) if session else None
    checkout = Path(cwd).resolve() if cwd else None
    project_dir = _project_dir(project)
    for source in paths:
        resolved = Path(source).resolve()
        if checkout and _is_under(resolved, checkout):
            source_project = {**project, "path": str(checkout)}
        elif _is_under(resolved, project_dir) or not composer:
            source_project = project
        else:
            # Staged by the owner's composer under an earlier project or the
            # chat lane: lift it from that area's own root.
            source_project = {"path": str(upload_root_of(source, composer_staging_roots()))}
        blob_ids += lift_paths_to_blobs([source], source_project, session_id, project_v2_id)
    return blob_ids


def lift_session_paths_to_blobs(paths: List[str], session: Dict[str, Any], *,
                                composer: bool = False, project_v2_id: Optional[str] = None) -> List[str]:
    """Lift files from the areas this session admits, never arbitrary paths.

    Each file is lifted against the one admitted root that contains it, so a
    link or ``..`` cannot reach past that root.
    """
    session_id = session["id"]
    roots = admitted_upload_roots(session, composer=composer)
    blob_ids: List[str] = []
    for source in paths:
        root = upload_root_of(source, roots)
        blob_ids += lift_paths_to_blobs(
            [source], {"path": str(root)}, session_id,
            project_v2_id or session.get("project_v2_id"),
        )
    return blob_ids


def lift_paths_to_blobs(
    paths: List[str],
    project_row: Dict[str, Any],
    session_id: Optional[str],
    project_v2_id: Optional[str] = None,
) -> List[str]:
    """Read each staged upload under the project dir into an ``upload_blobs``
    row and return the new blob ids, in the order given.

    Raises :class:`UploadLiftError` on ANY problem — a path outside the project
    directory, a missing file, an oversized file, or a read error. Partial
    delivery is worse than a refused send: the user would get a prompt half of
    whose attachments exist.

    Synchronous (filesystem + DB) — call via ``run_sync`` from async contexts.
    """
    from app.db import upload_blobs as upload_blobs_db

    if not paths:
        return []

    try:
        project_dir = _project_dir(project_row)
    except Exception as exc:  # noqa: BLE001
        raise UploadLiftError(
            f"Could not resolve the project directory for this upload: {exc}"
        ) from exc

    limit = _max_upload_size()
    blob_ids: List[str] = []
    for raw_path in paths:
        src = Path(raw_path)
        try:
            resolved = src.resolve()
        except Exception as exc:  # noqa: BLE001
            raise UploadLiftError(f"Invalid upload path {raw_path!r}: {exc}") from exc
        # Containment check FIRST — before any stat/read — so a prompt can never
        # coax us into touching a file outside the project.
        if not _is_under(resolved, project_dir):
            raise UploadLiftError(
                f"Attachment {os.path.basename(raw_path)} is outside the project "
                f"directory and cannot be sent to another device."
            )
        if not resolved.is_file():
            raise UploadLiftError(f"Attachment not found: {raw_path}")
        size = resolved.stat().st_size
        if size > limit:
            raise UploadLiftError(
                f"Attachment {resolved.name} is too large to send to another "
                f"device (limit {limit // (1024 * 1024)}MB)."
            )
        try:
            data = resolved.read_bytes()
        except Exception as exc:  # noqa: BLE001
            raise UploadLiftError(f"Could not read {resolved.name}: {exc}") from exc
        blob_ids.append(
            upload_blobs_db.create_blob(
                project_v2_id=project_v2_id,
                session_id=session_id,
                # The UPLOADER-absolute path exactly as embedded in the prompt —
                # the raw string, not the resolved one, so the spawn-side rewrite
                # is an exact match.
                source_path=raw_path,
                filename=resolved.name,
                size=size,
                data=data,
            )
        )
    logger.info(
        "Lifted %d upload(s) to blobs for session %s", len(blob_ids), session_id
    )
    return blob_ids



def materialize_blobs_for_turn(
    blob_ids: List[str], working_dir: str, *, keep_bytes: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """Write each blob into ``<working_dir>/uploads/`` and return
    ``{source_path: local_path}`` for the prompt rewrite.

    ``keep_bytes``, when given, leaves each blob's bytes in place and fills it
    with ``{blob_id: local_path}`` instead: a steer is not delivered yet, and a
    steer that never lands must leave the message's own turn able to write the
    file again. The caller passes those pairs to :func:`clear_materialized`
    once the model has the message.

    Already-materialized rows (``data`` NULL) are skipped IF their recorded
    local file is still present — the turn is a retry and the file is already on
    disk. When the bytes are gone AND the file is missing, this raises
    :class:`UploadLiftError`: running with a dead path would send the agent
    looking for a file that does not exist, which is exactly the silent loss
    this module exists to prevent.

    Synchronous (filesystem + DB) — call via ``run_sync``/``to_thread``.
    """
    from app.db import upload_blobs as upload_blobs_db

    if not blob_ids:
        return {}

    target_dir = Path(working_dir) / UPLOADS_SUBDIR

    mapping: Dict[str, str] = {}
    for blob_id in blob_ids:
        meta = upload_blobs_db.get_blob(blob_id)
        if meta is None:
            raise UploadLiftError(
                f"An attachment for this message is no longer available "
                f"(blob {blob_id} was purged)."
            )
        source_path = meta["source_path"]
        filename = meta["filename"]
        data = upload_blobs_db.get_blob_data(blob_id)
        if data is None:
            # Never reconstruct a consumed destination from the original name:
            # upload() may have collision-renamed it before a later item failed.
            recorded = meta.get("materialized_path")
            existing = Path(recorded) if recorded else None
            if existing is not None and existing.resolve().parent == target_dir.resolve() and existing.is_file():
                mapping[source_path] = str(existing)
                continue
            raise UploadLiftError(
                f"Attachment '{filename}' was already consumed and is no longer "
                f"on disk at {existing} — resend the file."
            )
        try:
            from app.core.confined_files import upload
            dest = upload(Path(working_dir), UPLOADS_SUBDIR, Path(filename).name or "upload", data)
        except Exception as exc:  # noqa: BLE001
            raise UploadLiftError(
                f"Could not write attachment '{filename}' to {target_dir}: {exc}"
            ) from exc
        if keep_bytes is None:
            upload_blobs_db.clear_data(blob_id, str(dest))
        else:
            keep_bytes[blob_id] = str(dest)
        mapping[source_path] = str(dest)
    logger.info(
        "Materialized %d upload blob(s) into %s", len(mapping), target_dir
    )
    return mapping


def clear_materialized(written: Dict[str, str]) -> None:
    """Drop the bytes of blobs written with ``keep_bytes``, now delivered."""
    from app.db import upload_blobs as upload_blobs_db

    for blob_id, local_path in written.items():
        upload_blobs_db.clear_data(blob_id, local_path)


def rewrite_prompt(prompt: str, mapping: Dict[str, str]) -> str:
    """Replace every ``source_path`` in ``prompt`` with its local path.

    Exact-string replacement, longest source first so a path that is a prefix of
    another (``/p/a.txt`` vs ``/p/a.txt.bak``) can never be partially rewritten.
    """
    if not prompt or not mapping:
        return prompt
    out = prompt
    for source_path in sorted(mapping, key=len, reverse=True):
        out = out.replace(source_path, mapping[source_path])
    return out
