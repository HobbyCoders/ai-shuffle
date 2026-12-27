"""Route session Git actions through the authenticated worker control channel.

Only explicitly decorated endpoints are callable by peers. Both devices check
the session/project binding; the owner supplies its own checkout identifiers.
The regular endpoint remains the implementation for local and remote actions.
"""
import asyncio
import inspect
import logging
import os
import stat
import subprocess
import time
from collections import OrderedDict
from functools import wraps
from typing import get_type_hints

from fastapi import HTTPException, Request
from fastapi.encoders import jsonable_encoder
from pydantic import TypeAdapter, ValidationError

from app.db import database
from app.db.async_database import run_sync
from app.network import control

_actions = {}
logger = logging.getLogger(__name__)
# Suppress repeated polling failures without silencing new causes at capacity.
_forward_failures = OrderedDict()
_FORWARD_FAILURE_LIMIT = 2048
# A forwarded Git call at least this slow (round trip or owner side) is logged
# at INFO with its inner action; the access log only names the control URL.
_SLOW_GIT_MS = float(os.environ.get("ACCESS_LOG_SLOW_MS", "1500"))
# A chat's forwarded status read, end to end. It sits under the Git store's
# 8 s poll abort so the retryable 503 reaches the chat instead of a silent abort.
STATUS_FORWARD_SECONDS = 5.0


def _warn_forward_failure(target, action, values, status, detail):
    """Warn once per (worker, action, status); repeats go to DEBUG.

    Keyed on the action and status, not the free-text reason: a reason that
    names a chat, path or timing would otherwise warn on every variation.
    """
    reason = str(detail)
    key = (target, action, status)
    repeat = key in _forward_failures
    _forward_failures[key] = None
    _forward_failures.move_to_end(key)
    if len(_forward_failures) > _FORWARD_FAILURE_LIMIT:
        _forward_failures.popitem(last=False)
    log = logger.debug if repeat else logger.warning
    log("Forwarded Git action %s to %s: inner status=%s reason=%s", action, target, status, reason)


def _worker_name(device_id):
    """The display name this worker knows for *device_id*, or ``None``."""
    try:
        from app.network import engine

        ctx = engine.context()
        member = ctx.member(device_id) if ctx else None
        return (member.name or None) if member else None
    except Exception:  # noqa: BLE001 - a name is cosmetic
        return None


def _checkout_state(status, detail, owner):
    """The typed checkout state of an owner's 409, or ``None`` for anything else.

    Owners from before typed states answer ``checkout_preparing`` without a
    worker name and an absent checkout as plain text; both still map here, with
    the name this worker knows for the owner.
    """
    from app.api.git_helpers import CHECKOUT_ABSENT, CHECKOUT_STATES, checkout_state_detail

    if status != 409:
        return None
    if isinstance(detail, dict) and detail.get("error_code") in CHECKOUT_STATES:
        code, name = detail["error_code"], detail.get("worker_name")
    elif isinstance(detail, str) and detail.startswith("This session's checkout is not available on this device."):
        code, name = CHECKOUT_ABSENT, None
    else:
        return None
    return checkout_state_detail(code, name or _worker_name(owner), fallback="the worker that runs this chat")


def _log_forward_timing(target, action, started, result):
    """Name the inner action of a forwarded Git call, and where its time went."""
    total_ms = (time.monotonic() - started) * 1000
    owner_ms = result.get("owner_ms") if isinstance(result, dict) else None
    slow = total_ms >= _SLOW_GIT_MS or (isinstance(owner_ms, (int, float)) and owner_ms >= _SLOW_GIT_MS)
    (logger.info if slow else logger.debug)(
        "Forwarded Git action %s to %s took %.0f ms (owner side %s ms, status %s)",
        action, target, total_ms,
        "unknown" if not isinstance(owner_ms, (int, float)) else f"{owner_ms:.0f}",
        result.get("status") if isinstance(result, dict) else None,
    )


async def _timed_owner_call(kind, body, call):
    """Run an owner-side Git action, report its duration as ``owner_ms``, and
    log a slow one with its action so the slow request can be named here too."""
    started = time.monotonic()
    result = None
    try:
        result = await call
        return result
    finally:
        owner_ms = round((time.monotonic() - started) * 1000, 1)
        if isinstance(result, dict):
            result["owner_ms"] = owner_ms
        (logger.info if owner_ms >= _SLOW_GIT_MS else logger.debug)(
            "%s Git action %s ran here in %.0f ms (status %s)", kind, body.get("action"), owner_ms,
            result.get("status") if isinstance(result, dict) else "refused",
        )


def checkout_probe_error(exc):
    """Keep filesystem and Git probe failures distinct from an absent checkout."""
    if isinstance(exc, subprocess.TimeoutExpired):
        reason = f"Git checkout probe timed out after {exc.timeout:g} seconds."
    elif isinstance(exc, PermissionError):
        reason = "Permission denied while probing the Git checkout."
    elif isinstance(exc, FileNotFoundError):
        if exc.filename and os.path.basename(exc.filename).lower() not in {"git", "git.exe"}:
            return HTTPException(409, "Git checkout path no longer exists. Restore the checkout before using Git actions.")
        reason = "Git executable was not found while probing the checkout."
    elif isinstance(exc, subprocess.CalledProcessError):
        reason = f"Git checkout probe failed (exit code {exc.returncode})."
        # Raw Git diagnostics can contain private paths and safe.directory
        # hints. Retain them only on the worker that actually ran the probe.
        logger.debug("Git checkout probe failed (exit code %s), stderr: %s", exc.returncode, exc.stderr)
        diagnostic = str(exc.stderr or "").strip().lower()
        if diagnostic.startswith("fatal: detected dubious ownership"):
            reason += " Dubious ownership."
        elif diagnostic.startswith(("fatal:", "error:", "permission denied")) and "permission denied" in diagnostic:
            reason += " Permission denied."
        elif diagnostic.startswith("fatal: not a git repository"):
            reason += " Not a Git repository."
    elif isinstance(exc, OSError):
        reason = f"Git checkout probe failed: {exc.strerror or type(exc).__name__}."
    else:
        reason = "Git checkout subprocess failed."
    return HTTPException(503, reason)


#: Refusal for any owner-driven Git action addressed to a subagent's chat. A
#: Task/Swarm child's chat is for reading its transcript and messaging it; its
#: checkout belongs to the agent's own work (its shell Git is unaffected).
SUBAGENT_GIT_REFUSED = ("Git actions are not available in a subagent's chat. Use the main chat "
                        "that started it; the subagent manages its own checkout.")


def refuse_subagent_git(session) -> None:
    """403 for an owner-driven Git action on a subagent's chat."""
    from app.core.provider_agent import is_subagent_row
    if is_subagent_row(session):
        raise HTTPException(403, SUBAGENT_GIT_REFUSED)


_MUTATING_ACTIONS = {
    'init_repository', 'clone_repository', 'create_branch', 'delete_branch',
    'checkout_branch', 'fetch_from_remote', 'stage_files', 'unstage_files',
    'discard_changes', 'create_commit', 'push_commits', 'pull_from_remote',
    'create_pull_request', 'finish', 'ship',
}

# Body fields that name a branch the action moves, deletes or checks out.
_BRANCH_FIELDS = ('branch_name', 'branch', 'new_branch', 'ref', 'head', 'name', 'base_branch')

def _read_root(path):
    return _enclosing_repository(path, allow_fast_path=False)


async def _guard_mutation(action_name, values, endpoint=None):
    if action_name == "get_git_status":
        return
    from app.api.common import check_project_access
    from app.api.git_helpers import get_working_dir_async, shared_git_read
    from app.core.git_activity import require_idle_git_target
    project_id = values['project_id']
    # Use the endpoint's existing ACL/cwd implementation (the registered
    # server function, never a peer-selected module or caller-supplied path).
    namespace = getattr(endpoint, '__globals__', {})
    access = namespace.get('check_project_access', check_project_access)
    resolve = namespace.get('get_working_dir_async', get_working_dir_async)
    access(values['request'], project_id)
    body = values.get('body')
    sid = values.get('session_id') or getattr(body, 'session_id', None)
    wid = values.get('worktree_id') or getattr(body, 'worktree_id', None)
    base_review = values.get('scope') == 'base' or getattr(body, 'scope', None) == 'base'
    if base_review:
        from app.api.git_helpers import get_session_review_working_dir_async
        resolve = get_session_review_working_dir_async
    if action_name == 'checkout_branch' and wid:
        raise HTTPException(400, 'Cannot checkout branches in a worktree. Worktrees are bound to their branch.')
    try:
        cwd = await resolve(project_id, wid, sid)
    except (OSError, subprocess.SubprocessError) as exc:
        raise checkout_probe_error(exc) from exc
    except HTTPException as exc:
        # GitHub-only projects need not have a local clone. Branch activity is
        # still checked against the authenticated project's canonical aliases.
        if base_review:
            raise
        if action_name in _MUTATING_ACTIONS and (action_name != 'create_pull_request' or exc.status_code not in {404, 409}):
            raise
        cwd = None
    # An unbound project subfolder is usable for chat, but never silently grants
    # Git controls over its enclosing repository (including parent-wide reads).
    try:
        # Only status polling may trust the structural fast path. All actions
        # must use Git's actual discovery, including reads of parent-wide data.
        # Share one actual discovery during the header fan-out, never a cached
        # verdict. Mutations always run their own probe, as before.
        if cwd and action_name in {"list_branches", "get_diff_stats", "get_changed_files", "get_pr_state"}:
            root = await shared_git_read(_read_root, cwd, runner=run_sync)
        else:
            root = await run_sync(_read_root, cwd) if cwd else None
    except (OSError, subprocess.SubprocessError) as exc:
        raise checkout_probe_error(exc) from exc
    if root:
        session = await run_sync(database.get_session, sid) if sid else None
        if wid or (session and (session.get("branch") or session.get("worktree_branch"))):
            raise HTTPException(503, "The bound checkout no longer has its own Git repository. Restore it before using Git actions.")
        raise HTTPException(409, f"Inside repository {root}. Open that repository root as a project to use Git controls.")
    if action_name not in _MUTATING_ACTIONS:
        return
    branches = [values.get('branch_name')]
    branches.extend(getattr(body, key, None) for key in _BRANCH_FIELDS)
    # Git expands "@{-1}" and "x@{u}" to a branch this check would not see.
    if any(b and '@{' in b for b in branches):
        raise HTTPException(400, "Name the branch itself. Git shorthand such as '@{-1}' is not accepted here.")
    await run_sync(require_idle_git_target, project_id, cwd, branches)



def _check_project(session, project_id):
    from app.core.project_resolver import resolve_project_v2
    if project_id in (session.get("project_id"), session.get("project_v2_id")):
        return
    project = resolve_project_v2({"project_id": project_id})
    if project and project["id"] == session.get("project_v2_id"):
        return
    raise HTTPException(403, "Project does not belong to this session")


def _unanswered_read(who):
    """The retryable answer for a forwarded Git read that got no reply."""
    return f"The {who} did not answer this Git read. Try again in a moment."


def _unconfirmed_detail(who, method, exc):
    """The text for a forwarded Git call whose answer never came back, or
    ``None`` when it never reached the worker. Such a write may have run there
    (``control.MaybeApplied``), so it must not read as unreachable."""
    if not control.may_have_applied(exc):
        return None
    if method == "GET":
        return _unanswered_read(who)
    return f"The {who} did not confirm this Git action, so it may have run there. Refresh before trying again."


def session_git_action(endpoint):
    """Runs after FastAPI authentication and input validation, before any Git IO."""
    signature = inspect.signature(endpoint)
    hints = get_type_hints(endpoint)
    _actions[endpoint.__name__] = (endpoint, signature, hints)

    @wraps(endpoint)
    async def routed(*args, **kwargs):
        bound = signature.bind(*args, **kwargs)
        values = bound.arguments
        request = values.get("request")
        body = values.get("body")
        session_id = values.get("session_id") or getattr(body, "session_id", None)
        worker_id = request.query_params.get("worker_id") if request else None
        if worker_id:
            if session_id or values.get("worktree_id"):
                raise HTTPException(400, "Worker Git scope cannot include a session or legacy worktree")
            return await _route_project_git(endpoint, values, worker_id, request.query_params.get("checkout_branch"))
        if not session_id:
            await _guard_mutation(endpoint.__name__, values, endpoint)
            return await endpoint(*args, **kwargs)
        session = await run_sync(database.get_session, session_id)
        if not session:
            raise HTTPException(404, "Session not found")
        from app.api.common import check_project_access
        from app.api.sessions_helpers import check_session_access
        check_session_access(request, session)
        refuse_subagent_git(session)
        check_project_access(request, values["project_id"])
        await run_sync(_check_project, session, values["project_id"])
        owner = control.owner_of(session)
        if owner is None:
            bound.arguments["project_id"] = await run_sync(_owner_project_id, session, values["project_id"])
            await _guard_mutation(endpoint.__name__, bound.arguments, endpoint)
            return await endpoint(*bound.args, **bound.kwargs)
        params = jsonable_encoder({k: v for k, v in values.items() if k not in {"request", "token"}})
        # Legacy project ids are per-worker slugs: name the project to the owner
        # by its shared id, which the owner maps to its own checkout.
        if session.get("project_v2_id"):
            params["project_id"] = session["project_v2_id"]
        started = time.monotonic()
        # The chat polls status: an owner that stopped answering but still
        # reads as online releases it on this bound, end to end (authentication
        # and connection included), not on the 20 s transport timeout.
        status_read = endpoint.__name__ == "get_git_status" and request.method == "GET"
        timeout = STATUS_FORWARD_SECONDS if status_read else 20.0 if request.method == "GET" else 300.0
        deadline = asyncio.timeout(timeout if status_read else None)
        try:
            async with deadline:
                result = await control.call(owner, "session-git", {
                    "action": endpoint.__name__, "session_id": session_id, "params": params,
                }, timeout=timeout)
        except TimeoutError as exc:
            if not deadline.expired():  # only this read's own deadline becomes the 503
                raise
            detail = _unanswered_read("owning worker")
            _warn_forward_failure(owner, endpoint.__name__, values, 503, detail)
            raise HTTPException(503, detail) from exc
        except control.RunnerUnreachable as exc:  # maybe-applied: _unconfirmed_detail words it
            detail = _unconfirmed_detail("owning worker", request.method, exc) or (
                "Owning worker is unreachable. Reconnect it to use Git actions.")
            _warn_forward_failure(owner, endpoint.__name__, values, 503, detail)
            raise HTTPException(503, detail) from exc
        except control.ControlRefused as exc:
            _warn_forward_failure(owner, endpoint.__name__, values, 409, str(exc))
            raise HTTPException(409, str(exc)) from exc
        _log_forward_timing(owner, endpoint.__name__, started, result)
        if result["status"] >= 400:
            state = _checkout_state(result["status"], result["detail"], owner)
            if state is not None:
                # Expected: the checkout lives on the owner and is absent or
                # still being prepared there. Not a failure worth a warning.
                logger.debug("Forwarded Git action %s to %s: %s", endpoint.__name__, owner, state["error_code"])
                raise HTTPException(409, state)
            _warn_forward_failure(owner, endpoint.__name__, values, result["status"], result["detail"])
            detail = result["detail"]
            if isinstance(detail, dict) and detail.get("error_code") == "checkout_refused" \
                    and not detail.get("worker_name"):
                # Name the worker that refused (an older owner does not), in
                # the badge and in the reason it shows on tap.
                name = _worker_name(owner)
                detail = {**detail, "worker_name": name}
                if name and isinstance(detail.get("error"), str):
                    detail["error"] = detail["error"].replace(" on this device", f" on {name}", 1)
            raise HTTPException(result["status"], detail)
        return result["result"]

    return routed


async def handle_session_git(body, from_device):
    return await _timed_owner_call("Session", body, _handle_session_git(body, from_device))


async def _handle_session_git(body, from_device):
    # Import only the explicit action catalog, never a peer-selected module or URL.
    from app.api import git, git_ai, git_operations, github  # noqa: F401

    action = _actions.get(body.get("action"))
    if action is None:
        raise ValueError("Unsupported session Git action")
    session_id = str(body.get("session_id") or "")
    session = await run_sync(control._require_owned, session_id)
    endpoint, signature, hints = action
    params = body.get("params")
    if not isinstance(params, dict) or set(params) - (set(signature.parameters) - {"request", "token"}):
        raise ValueError("Invalid Git action parameters")
    try:
        # The owning worker decides on its own row, whatever the caller sent.
        refuse_subagent_git(session)
        await run_sync(_check_project, session, params.get("project_id"))
        values = {}
        for name, parameter in signature.parameters.items():
            if name in {"request", "token"}:
                continue
            if name in params:
                values[name] = TypeAdapter(hints[name]).validate_python(params[name])
            elif parameter.default is inspect.Parameter.empty:
                raise ValueError(f"Missing Git action parameter: {name}")
            else:
                values[name] = parameter.default
        payload = values.get("body")
        supplied_session = values.get("session_id") or getattr(payload, "session_id", None)
        if supplied_session != session_id:
            raise ValueError("Git action session does not match owner request")
        # Never trust another device's local worktree ID. The session is the
        # authority even when the same branch/project exists on both devices.
        if "worktree_id" in values:
            values["worktree_id"] = session.get("worktree_id")
        if payload is not None and "worktree_id" in type(payload).model_fields:
            payload.worktree_id = session.get("worktree_id")
        values["project_id"] = await run_sync(_owner_project_id, session, values["project_id"])
        request = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "state": {}})
        request.state.api_user = None  # Peer membership + owned-session check authorize this call.
        values.update(request=request, token="worker-control")
        await _guard_mutation(body["action"], values, endpoint)
        result = await endpoint(**values)
        return {"status": 200, "result": jsonable_encoder(result)}
    except ValidationError as exc:
        return {"status": 422, "detail": jsonable_encoder(exc.errors(), custom_encoder={ValueError: str})}
    except HTTPException as exc:
        return {"status": exc.status_code, "detail": exc.detail}


def _owner_project_id(session, fallback):
    """Translate a mirrored/v2 project to this worker's legacy Git API key."""
    if session.get("project_id"):
        return session["project_id"]
    from app.core.config import settings
    from app.core.project_resolver import origin_for_legacy_project
    from app.db import projects_v2
    project = projects_v2.get_project_v2(session.get("project_v2_id"))
    if project:
        for local in database.get_all_projects():
            if local.get("instance_id") not in (None, "", settings.effective_instance_id):
                continue
            if origin_for_legacy_project(local) == project["origin"]:
                return local["id"]
    return session.get("project_v2_id") or fallback

# Only checkout-scoped actions are supported without a persisted session.
# Session lifecycle, init/clone and GitHub orchestration must not run on a
# caller's local project merely because the composer selected another worker.
_PROJECT_ACTIONS = {
    "get_git_status", "list_branches", "get_commit_graph", "get_diff_stats",
    "get_changed_files", "get_file_diff", "get_pr_state", "fetch_from_remote",
    "pull_from_remote", "push_commits", "create_commit", "stage_files", "unstage_files",
    "discard_changes", "create_branch", "checkout_branch", "delete_branch",
    "generate_commit_message",
}


async def _route_project_git(endpoint, values, worker_id, branch):
    from app.api.common import require_origin_access
    from app.db.projects_v2 import get_project_v2
    from app.network import engine, git as network_git

    project_id = values["project_id"]
    identity = await run_sync(require_origin_access, request=values["request"], **(
        {"project_v2_id": project_id} if await run_sync(get_project_v2, project_id)
        else {"project_id": project_id}
    ))
    if endpoint.__name__ not in _PROJECT_ACTIONS:
        raise HTTPException(409, "This Git action requires a session on the selected worker")
    ctx = engine.context()
    from app.core.config import settings
    local = ctx.device_id if ctx else settings.effective_instance_id
    try:
        target = local if worker_id == "local" else await run_sync(network_git.device_id, worker_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    params = jsonable_encoder({k: v for k, v in values.items() if k not in {"request", "token"}})
    params["project_id"] = identity["project_v2"]["id"]
    payload = {"action": endpoint.__name__, "project_id": params["project_id"], "branch": branch, "params": params}
    started = time.monotonic()
    try:
        result = (await _handle_project_git(payload, local) if target == local else
                  await control.call(target, "project-git", payload,
                                     timeout=20.0 if values["request"].method == "GET" else 300.0))
    except control.RunnerUnreachable as exc:  # maybe-applied: _unconfirmed_detail words it
        unconfirmed = _unconfirmed_detail("selected worker", values["request"].method, exc)
        detail = (f"{unconfirmed} No local Git action was run." if unconfirmed
                  else "Selected worker is unreachable. No local Git action was run.")
        _warn_forward_failure(target, endpoint.__name__, values, 503, detail)
        raise HTTPException(503, detail) from exc
    except control.ControlRefused as exc:
        _warn_forward_failure(target, endpoint.__name__, values, 409, str(exc))
        raise HTTPException(409, str(exc)) from exc
    if target != local:
        _log_forward_timing(target, endpoint.__name__, started, result)
    if result["status"] >= 400:
        _warn_forward_failure(target, endpoint.__name__, values, result["status"], result["detail"])
        raise HTTPException(result["status"], result["detail"])
    return result["result"]


def _has_git_marker(path):
    """Walk Git's discovery boundary without mistaking unreadable paths for absent ones."""
    current = os.path.realpath(path)
    ceilings = {os.path.normcase(os.path.realpath(value)) for value in os.environ.get("GIT_CEILING_DIRECTORIES", "").split(os.pathsep)
                if value and os.path.isabs(value)}
    across_filesystems = os.environ.get("GIT_DISCOVERY_ACROSS_FILESYSTEM", "").lower() in {"1", "true", "yes", "on"}
    while True:
        # Ancestors need search permission, not permission to list their contents.
        # lstat also sees broken .git links, which must never count as plain.
        os.lstat(current)
        if not os.access(current, os.X_OK):
            raise PermissionError(f"Cannot search Git ancestor: {current}")
        try:
            marker = os.path.join(current, ".git")
            marker_stat = os.lstat(marker)
            required = os.R_OK | (os.X_OK if stat.S_ISDIR(marker_stat.st_mode) else 0)
            if not os.access(marker, required):
                raise PermissionError(f"Cannot read Git metadata: {marker}")
            if stat.S_ISREG(marker_stat.st_mode):
                # Linked worktrees/submodules point outside the working folder.
                # Validate the target cheaply even if native handles are warm.
                with open(marker, encoding="utf-8") as stream:
                    gitdir = stream.readline().strip()
                if gitdir.startswith("gitdir: "):
                    target = os.path.join(current, gitdir[len("gitdir: "):])
                    if not os.access(target, os.R_OK | os.X_OK):
                        raise PermissionError(f"Cannot read Git metadata: {target}")
            return True
        except FileNotFoundError:
            pass
        parent = os.path.dirname(current)
        if parent == current or os.path.normcase(parent) in ceilings:
            return False
        if not across_filesystems and os.stat(parent).st_dev != os.stat(current).st_dev:
            return False
        current = parent


def _enclosing_repository(path, *, allow_fast_path=True):
    """Return a proven enclosing root, never a failed probe or the folder itself.

    Keep checkout_manager's strict root/branch checks intact: a missing marker
    on a bound session must not fall through to its parent's repository.
    """
    from app.core.git_service import git_service

    # A not-yet-created clone target has no repository to discover. Its normal
    # materializer/endpoint remains responsible for missing-path handling.
    if not os.path.isdir(path):
        return None
    # Keep ordinary status polls subprocess-free, not authorization decisions.
    # Broken links and incomplete directories can fall through to a parent;
    # even a structurally complete marker can contain an invalid HEAD.
    if allow_fast_path:
        marker = os.path.join(path, ".git")
        if (os.path.isfile(marker)
                or (os.path.isdir(marker) and os.path.isfile(os.path.join(marker, "HEAD"))
                    and os.path.isdir(os.path.join(marker, "objects"))
                    and os.path.isdir(os.path.join(marker, "refs")))):
            return None
        if not _has_git_marker(path):
            return None
    result = git_service._run_git(path, ["rev-parse", "--show-toplevel"], timeout=5)
    if result.returncode != 0 or not result.stdout.strip():
        return None
    root = os.path.realpath(result.stdout.strip())
    folder = os.path.realpath(path)
    if os.path.normcase(root) != os.path.normcase(folder) and os.path.commonpath([root, folder]) == root:
        return root
    return None


def _is_plain_project_folder(path):
    """Only a real non-repository is an empty Git status, never a failed probe.

    Do not use is_git_repo here: its boolean fallback also covers permission,
    missing Git and timeout failures. Missing paths retain the checkout 409.
    This is deliberately uncached so an external git init is seen next poll.
    """
    from app.core.git_service import git_service

    try:
        if not stat.S_ISDIR(os.stat(path).st_mode):
            return False
        with os.scandir(path):
            pass  # The project itself must be readable, unlike its ancestors.
        if _has_git_marker(path):
            return False
    except FileNotFoundError:
        return False
    result = git_service._run_git(path, ["rev-parse", "--show-toplevel"], timeout=5,
                                  env={**os.environ, "LC_ALL": "C"})
    if result.returncode == 0:
        return False  # An enclosing repository is not a plain project folder.
    if (result.stderr.startswith("fatal: not a git repository (or any of the parent directories): .git")
            or (result.stderr.startswith("fatal: not a git repository (or any parent up to mount point ")
                and "Stopping at filesystem boundary (GIT_DISCOVERY_ACROSS_FILESYSTEM not set)." in result.stderr)):
        return True
    raise subprocess.CalledProcessError(result.returncode, result.args,
                                        output=result.stdout, stderr=result.stderr)


async def handle_project_git(body, from_device):
    return await _timed_owner_call("Project", body, _handle_project_git(body, from_device))


async def _handle_project_git(body, from_device):
    from app.api import git  # noqa: F401
    from app.api.git_helpers import _worker_checkout_scope
    from app.core.checkout_manager import _dir_is_worktree, _resolve_checkout_path
    from app.core.config import settings
    from app.core.git_service import git_service
    from app.db import checkouts

    name = body.get("action")
    if name not in _PROJECT_ACTIONS or name not in _actions:
        raise ValueError("Unsupported project Git action")
    from app.core.project_resolver import catalog_project_read_ids, resolve_catalog_project

    project_id = body.get("project_id")
    project = await run_sync(resolve_catalog_project, project_id)
    if not project:
        return {"status": 404, "detail": "Project not found on selected worker"}
    endpoint, signature, hints = _actions[name]
    params = body.get("params")
    if not isinstance(params, dict) or params.get("project_id") != project_id or set(params) - (set(signature.parameters) - {"request", "token"}):
        raise ValueError("Invalid project Git parameters")
    if params.get("session_id") or params.get("worktree_id"):
        raise ValueError("Mixed project and session Git scope")
    branch = body.get("branch") or None
    if branch is not None and (not isinstance(branch, str) or not control._BRANCH_RE.fullmatch(branch)):
        raise ValueError("Invalid checkout branch")
    rows = []
    for read_id in await run_sync(catalog_project_read_ids, project):
        registered = await run_sync(checkouts.list_checkouts, read_id)
        # Linking retains branch rows for bound sessions, but an old base must
        # never become eligible merely because the current identity is live.
        rows.extend(r for r in registered if read_id == project["id"] or r.get("branch"))
    candidates = [r for r in rows if r["runner_id"] == settings.effective_instance_id
                  and (r.get("status") or "active") == "active"
                  and (not r.get("branch") or r.get("branch") == branch)]
    # A named branch must match the repository too, not only stale DB metadata.
    # Several rows can name one folder (a legacy workspace-relative row seeded
    # by the v60 migration beside its absolute V2 row): that is one checkout,
    # not an ambiguity. A branch-bound row wins, then the absolute one.
    found: dict = {}
    for row in sorted(candidates, key=lambda r: (not r.get("branch"), _resolve_checkout_path(r["path"]) != r["path"])):
        path = _resolve_checkout_path(row["path"])
        plain_folder = False
        if not await run_sync(_dir_is_worktree, path):
            if name != "get_git_status" or branch is not None or row.get("branch"):
                continue
            try:
                plain_folder = await run_sync(_is_plain_project_folder, path)
                if not plain_folder and not await run_sync(_enclosing_repository, path):
                    continue
            except (OSError, subprocess.SubprocessError) as exc:
                error = checkout_probe_error(exc)
                return {"status": error.status_code, "detail": error.detail}
        if branch is not None and await run_sync(git_service.get_current_branch, path) != branch:
            continue
        found.setdefault(os.path.normcase(os.path.realpath(path)), (path, row, plain_folder))
    if not found:
        # Linking can commit after the identity lookup but before the checkout
        # read. Retry only an exact, proven replacement, never another folder.
        current = await run_sync(resolve_catalog_project, project_id)
        if current and current["id"] != project["id"]:
            return await _handle_project_git({
                **body, "project_id": current["id"],
                "params": {**params, "project_id": current["id"]},
            }, from_device)
        return {"status": 409, "detail": "No matching Git checkout exists on the selected worker. Restore the checkout or select another worker or branch."}
    if len(found) > 1:
        return {"status": 409, "detail": "Multiple Git checkouts match on the selected worker. Select a specific checkout branch."}
    path, checkout, plain_folder = next(iter(found.values()))
    if name == "checkout_branch" and checkout.get("branch"):
        return {"status": 400, "detail": "Cannot checkout branches in a worktree. Worktrees are bound to their branch."}
    if name == "create_commit" and checkout.get("branch") and isinstance(params.get("body"), dict) \
            and params["body"].get("new_branch"):
        return {"status": 400, "detail": "This worktree is bound to its branch. Start a new session on a new branch instead."}
    try:
        values = {}
        for name, parameter in signature.parameters.items():
            if name in {"request", "token"}:
                continue
            if name in params:
                values[name] = TypeAdapter(hints[name]).validate_python(params[name])
            elif parameter.default is inspect.Parameter.empty:
                raise ValueError(f"Missing Git parameter: {name}")
            else:
                values[name] = parameter.default
        payload = values.get("body")
        if getattr(payload, "session_id", None) or getattr(payload, "worktree_id", None):
            raise ValueError("Mixed project and session Git scope")
        request = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "state": {}})
        request.state.api_user = None  # Authenticated peer membership authorizes this catalog.
        values.update(request=request, token="worker-control")
        scope = _worker_checkout_scope.set((project_id, path))
        try:
            await _guard_mutation(body["action"], values, endpoint)
            if plain_folder:
                from app.api.schemas.git import GitStatusResponse
                result = GitStatusResponse(is_git_repo=False)
            else:
                result = await endpoint(**values)
        finally:
            _worker_checkout_scope.reset(scope)
        return {"status": 200, "result": jsonable_encoder(result)}
    except ValidationError as exc:
        return {"status": 422, "detail": jsonable_encoder(exc.errors(), custom_encoder={ValueError: str})}
    except HTTPException as exc:
        return {"status": exc.status_code, "detail": exc.detail}
