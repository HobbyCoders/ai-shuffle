"""Typed, one-shot machine settings; never a URL, shell proxy or offline queue.

Claude sign-in is deliberately status-only. A future sign-in operation belongs in
Action with its own consent/transport contract, not in a forwarded terminal API.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal, TypeVar

from pydantic import BaseModel, Field, StrictBool, StrictFloat, StrictInt, TypeAdapter, ValidationError

from app.core import application_updates, claude_cli_install, claude_cli_status, cli_update_check, worker_availability
from app.core.auth import auth_service
from app.core.config import settings
from app.db import database
from app.db.async_database import run_sync
from app.network import control, engine, membership, runners


class Input(BaseModel):
    model_config = {"extra": "forbid"}


class ClaudeInstall(Input):
    operation: Literal["claude-install", "claude-update"]


class ClaudeUpdateCheck(Input):
    operation: Literal["claude-update-check"]
    check_updates: StrictBool


class ReleaseChannel(Input):
    operation: Literal["release-channel"]
    channel: Literal["stable", "nightly"]


class AlwaysOn(Input):
    operation: Literal["always-on"]
    always_on: StrictBool | None = Field(...)


Action = Annotated[ClaudeInstall | ClaudeUpdateCheck | ReleaseChannel | AlwaysOn, Field(discriminator="operation")]


class Dispatch(Input):
    target: str = Field(min_length=1, max_length=200)
    action: Action


class StatusRequest(Input):
    operation: Literal["status"]


class ActionRequest(Input):
    operation: Literal["action"]
    request_id: str = Field(pattern=r"^[0-9a-f-]{36}$")
    expires_at: StrictInt | StrictFloat
    action: Action


PEER_REQUEST = TypeAdapter(Annotated[StatusRequest | ActionRequest, Field(discriminator="operation")])


def parse_request(body: object) -> StatusRequest | ActionRequest:
    """Validate the closed peer envelope without reflecting invalid input."""
    try:
        return PEER_REQUEST.validate_python(body)
    except ValidationError:
        # ValidationError includes input values. Do not reflect private inputs.
        raise ValueError("Invalid worker settings operation or arguments") from None


# Explicit output schemas are also the peer-response filter. Never send a CLI
# object, raw installer output, binary/config paths, credentials or env values.
class Job(BaseModel):
    kind: Literal["install", "update", "remove"]
    state: Literal["running", "succeeded", "failed"]


class ClaudeStatus(BaseModel):
    installed: StrictBool
    version: str | None = None
    # Whether the worker asks at start if a newer Claude Code exists. None from
    # a worker on a version without the setting.
    check_updates: StrictBool | None = None
    # The removed "Keep Claude Code installed": this worker always says off.
    # Workers on a version that still had it refuse a status without the
    # field, and may still send their own value.
    keep_installed: StrictBool = False
    installed_by_app: StrictBool
    can_install: StrictBool
    signed_in: StrictBool | None = None
    email: str | None = None
    plan: str | None = None
    status_available: StrictBool = True
    job: Job | None = None


class ChannelStatus(BaseModel):
    channel: Literal["stable", "nightly"]
    editable: StrictBool
    restart_required: StrictBool


class MachineStatus(BaseModel):
    claude: ClaudeStatus | None = None
    github_signed_in: StrictBool | None = None
    release_channel: ChannelStatus | None = None
    # No login action is implemented/accepted. Reserved UI extension point.
    claude_sign_in_supported: Literal[False] = False


Outcome = Literal["ok", "accepted", "offline", "unsupported", "refused", "uncertain"]
Reason = Literal["done", "saved", "offline", "unsupported", "refused", "uncertain", "busy",
                 "not-installed", "not-owned", "platform", "channel-refused", "unknown-instance"]


class Result(BaseModel):
    outcome: Outcome
    reason: Reason
    status: MachineStatus | None = None


FANOUT = 8
READ_TIMEOUT = 3.0
CACHE_SECONDS = 5.0
T = TypeVar("T")
_readings: dict[str, tuple[asyncio.Task[Any], float]] = {}
_receipts: OrderedDict[tuple[str, str], tuple[float, str, dict[str, Any]]] = OrderedDict()
_action_lock = asyncio.Lock()


def _result(outcome: Outcome, reason: Reason | None = None, **fields: Any) -> dict[str, Any]:
    return Result(outcome=outcome, reason=reason or outcome, **fields).model_dump()


async def _cached(key: str, read: Callable[[], Awaitable[T]], timeout: float = READ_TIMEOUT,
                  keep: float = CACHE_SECONDS) -> T | None:
    """Share in-flight reads; cache their results for ``keep`` seconds after completion."""
    entry = _readings.get(key)
    if entry is None or (entry[0].done() and time.monotonic() >= entry[1]):
        async def safe_read() -> T | None:
            try:
                return await read()
            except Exception:
                # Never echo exception/CLI output, which may contain private data.
                return None

        def completed(task: asyncio.Task[T | None]) -> None:
            current = _readings.get(key)
            if current is not None and current[0] is task:
                _readings[key] = (task, time.monotonic() + keep)

        task = asyncio.create_task(safe_read())
        entry = (task, float("inf"))
        _readings[key] = entry
        task.add_done_callback(completed)
    try:
        return await asyncio.wait_for(asyncio.shield(entry[0]), timeout=timeout)
    except TimeoutError:
        return None


def _claude() -> dict[str, Any]:
    install = claude_cli_install.payload()
    cli = claude_cli_status.get_status()
    return ClaudeStatus(**{key: install[key] for key in (
        "installed", "version", "check_updates", "installed_by_app", "can_install", "job")},
        signed_in=cli.signed_in, email=cli.email, plan=cli.plan,
        status_available=cli.error is None).model_dump()


async def local_status() -> dict[str, Any]:
    claude, github, channel = await asyncio.gather(
        _cached("claude", lambda: run_sync(_claude)),
        _cached("github", lambda: run_sync(auth_service.is_github_authenticated)),
        _cached("channel", lambda: run_sync(application_updates.channel_status)),
    )
    return MachineStatus(claude=claude, github_signed_in=github, release_channel=channel).model_dump()


def _invalidate() -> None:
    for key in ("claude", "channel"):
        _readings.pop(key, None)


def _local_action(action: Action) -> dict[str, Any]:
    if isinstance(action, ReleaseChannel):
        # The same platform, launcher acknowledgement and downgrade checks as
        # the local Updates picker. Never write update-channel.json ourselves.
        try:
            application_updates.set_channel(action.channel)
        except ValueError:
            return _result("refused", "channel-refused")
    elif isinstance(action, ClaudeUpdateCheck):
        cli_update_check.set_enabled(cli_update_check.CLAUDE, action.check_updates)
    elif isinstance(action, ClaudeInstall):
        state = claude_cli_install.payload()
        if not state["can_install"]:
            return _result("unsupported", "platform")
        # An update is the CLI's own `claude update`, which replaces a running
        # install the way its auto-updater does; only an install waits for the
        # CLI to be idle.
        if ((state.get("job") and state["job"]["state"] == "running")
                or (action.operation == "claude-install" and claude_cli_install._in_use())):
            return _result("refused", "busy")
        if action.operation == "claude-update" and not state["installed"]:
            return _result("refused", "not-installed")
        if state["installed"] and not state["installed_by_app"]:
            return _result("refused", "not-owned")
        try:
            claude_cli_install.start(action.operation.removeprefix("claude-"))
        except ValueError:
            return _result("refused", "busy")
    else:
        raise ValueError("Availability is shared data, not a peer operation")
    return _result("accepted", "saved" if isinstance(action, ClaudeUpdateCheck) else "done")


async def apply_once(body: ActionRequest, from_device: str) -> dict[str, Any]:
    """Remember a receipt before dispatch; even an uncertain retry cannot execute twice."""
    now = time.time()
    if not now <= body.expires_at <= now + 15:
        raise ValueError("Request expired; offline commands are not replayed")
    if isinstance(body.action, AlwaysOn):
        raise ValueError("Availability is shared data, not a peer operation")
    key = (from_device, body.request_id)
    async with _action_lock:
        now = time.time()
        if not now <= body.expires_at <= now + 15:
            raise ValueError("Request expired; offline commands are not replayed")
        for old, (expiry, _, _) in list(_receipts.items()):
            if expiry < now:
                del _receipts[old]
        fingerprint = body.action.model_dump_json()
        if key in _receipts:
            _, previous, result = _receipts[key]
            if previous != fingerprint:
                raise ValueError("Request id already used for a different action")
            return result
        if len(_receipts) >= 1024:
            return _result("refused")
        _receipts[key] = (body.expires_at, fingerprint, _result("uncertain"))
        try:
            result = await run_sync(_local_action, body.action)
        except Exception:
            result = _result("uncertain")
        _receipts[key] = (body.expires_at, fingerprint, result)
        _invalidate()
        return result


async def peer_action(body: object, from_device: str) -> dict[str, Any]:
    ctx = engine.context()
    member = ctx.member(from_device) if ctx else None
    if (not member or from_device == ctx.device_id or member.kind != membership.KIND_WORKER
            or member.status != membership.STATUS_ACTIVE):
        raise PermissionError("Only another active account worker may manage machine settings")
    request = parse_request(body)
    if isinstance(request, StatusRequest):
        return _result("ok", "done", status=await local_status())
    return await apply_once(request, from_device)


async def _remote(
    row: dict[str, Any], body: dict[str, Any], *, action: str = "worker-settings",
) -> dict[str, Any]:
    try:
        raw = await asyncio.wait_for(control.call(row["device_id"], action, body, timeout=3), timeout=4)
        return Result.model_validate(raw).model_dump()
    except control.ControlRefused as exc:
        # control preserves the original HTTP error as its cause. 404 is the
        # old-build allow-list refusal; 401/403 are NOT "unsupported".
        cause = str(exc.__cause__ or "")
        unsupported = cause.startswith("HTTP 404") or str(exc) == "Unknown control action"
        return _result("unsupported" if unsupported else "refused")
    except control.MaybeApplied:
        return _result("uncertain")
    except control.RunnerUnreachable:
        return _result("offline")
    except Exception:
        # A timeout, invalid reply or server failure after dispatch is not safe
        # to retry automatically, even if the peer looked online beforehand.
        return _result("uncertain")


def _directory() -> list[dict[str, Any]]:
    listing = runners.directory()
    rows = listing["runners"]
    if not any(row["is_self"] for row in rows):
        from app.core.cluster import default_device_name
        local = database.get_install(settings.effective_instance_id)
        rows = [{"device_id": listing.get("self_device_id") or "local",
                 "device_name": (local or {}).get("device_name") or default_device_name(), "is_self": True,
                 "online": True, "capabilities": {}}, *rows]
    return rows


def _instance(row: dict[str, Any]) -> str | None:
    if row["is_self"]:
        return settings.effective_instance_id
    device_id = row["device_id"]
    # This local-only table is written solely from verified signed presence.
    # A current claim supersedes the install ID embedded in an older certificate.
    with database.get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT instance_id FROM network_instance_aliases WHERE device_id = %s", (device_id,))
        current = cursor.fetchone()
    instance = current["instance_id"] if current is not None else row.get("legacy_instance_id")
    # The alias map also enforces active membership and collision refusal. Its
    # device-ID identity entries are routing aliases, never install claims.
    if instance and instance != device_id and engine.instance_aliases().get(instance) == device_id:
        return instance
    return None


def _availability(row: dict[str, Any]) -> dict[str, bool | None]:
    instance = _instance(row)
    override = None
    if instance:
        raw = database.get_system_setting_cached(worker_availability.SETTING_PREFIX + instance)
        override = {"true": True, "false": False}.get(raw)
    desktop = worker_availability.is_desktop() if row["is_self"] else row.get("capabilities", {}).get("desktop")
    effective = override if override is not None else (not desktop if type(desktop) is bool else None)
    return {"editable": instance is not None, "always_on": effective, "always_on_override": override}


async def snapshot() -> dict[str, list[dict[str, Any]]]:
    rows = await run_sync(_directory)
    semaphore = asyncio.Semaphore(FANOUT)

    async def read(row: dict[str, Any]) -> dict[str, Any]:
        availability = await run_sync(_availability, row)
        if row["is_self"]:
            result = _result("ok", "done", status=await local_status())
        elif not row["online"]:
            result = _result("offline")
        else:
            async def read_peer() -> dict[str, Any]:
                # Hold a slot until the underlying call ends, even if the UI's
                # short read budget has elapsed and the task is cached in flight.
                async with semaphore:
                    return await _remote(row, {"operation": "status"})
            result = await _cached("peer:" + row["device_id"], read_peer)
            result = result or _result("uncertain")
        return {**{key: row[key] for key in ("device_id", "device_name", "is_self", "online")},
                **result, "availability": availability}

    return {"workers": await asyncio.gather(*(read(row) for row in rows))}


async def dispatch(request: Dispatch, *, include_self: bool = True) -> dict[str, Any]:
    rows = await run_sync(_directory)
    if request.target == "all":
        selected = [r for r in rows if include_self or not r["is_self"]]
    else:
        selected = [r for r in rows if r["device_id"] == request.target]
        if not selected:
            raise LookupError("Unknown worker; no action was sent")
    request_id = str(uuid.uuid4())
    body = ActionRequest(operation="action", request_id=request_id, expires_at=time.time() + 15,
                         action=request.action)
    semaphore = asyncio.Semaphore(FANOUT)

    async def send(row: dict[str, Any]) -> dict[str, Any]:
        async with semaphore:
            if isinstance(request.action, AlwaysOn):
                try:
                    instance = await run_sync(_instance, row)
                    if instance is None:
                        result = _result("unsupported", "unknown-instance")
                    else:
                        await run_sync(worker_availability.save_for_instance, instance, request.action.always_on)
                        result = _result("accepted", "saved")
                except Exception:
                    # Resolution failures must not discard sibling workers' outcomes.
                    result = _result("uncertain")
            elif not row["online"]:
                result = _result("offline")
            elif row["is_self"]:
                try:
                    result = await apply_once(body, "local")
                except ValueError:
                    result = _result("refused")
            else:
                # Channel writes extend the existing typed update control. The
                # receiver shares the same receipt/validation path, no fanout.
                if isinstance(request.action, ReleaseChannel):
                    # Older update handlers predate this payload. Check the new
                    # family first, so an old build is unsupported, not an
                    # ambiguously delivered update command.
                    supported = await _cached("peer:" + row["device_id"],
                                              lambda: _remote(row, {"operation": "status"}))
                    if not supported or supported["outcome"] != "ok":
                        result = supported or _result("uncertain")
                    else:
                        result = await _remote(row, body.model_dump(), action="application-update")
                else:
                    result = await _remote(row, body.model_dump())
            _readings.pop("peer:" + row["device_id"], None)
            return {"device_id": row["device_id"], "device_name": row["device_name"], **result}

    return {"request_id": request_id, "workers": await asyncio.gather(*(send(row) for row in selected))}


async def update_claude_on_peers() -> list[dict[str, Any]]:
    """Ask every other worker to run its own `claude update`; one result per worker.

    The "Update all workers" part of "Check for update" in Settings > Providers
    > Claude. The connected worker starts its own job first and is not asked here.
    """
    request = Dispatch(target="all", action=ClaudeInstall(operation="claude-update"))
    return (await dispatch(request, include_self=False))["workers"]
