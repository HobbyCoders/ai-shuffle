"""Each worker's own provider sign-ins, seen and repaired from any worker.

Two sign-ins live only on the machine where they were made: Claude Code's
subscription sign-in (the CLI's config folder) and Antigravity's stored Google
sign-in (the row's home on that worker). API keys and the ChatGPT and xAI
subscription tokens are shared settings and need nothing here.

This is the typed contract :mod:`app.core.worker_settings` left room for. A
worker of the account may ask another one, over the control action
``worker-sign-ins``, for exactly these operations:

- ``status``: both sign-ins as that worker sees them (cheap: no agent runs).
- ``claude-login``: start, read, type one line into, or stop that worker's own
  ``claude auth login`` (:mod:`app.core.claude_cli_login`). Never a shell:
  the only thing input reaches is the CLI's code prompt.
- ``agy-login``: start, read, complete or cancel that worker's Antigravity
  sign-in for one stored sign-in row, and ``agy-check`` to ask the binary.

Replies pass through explicit models, so a path, an environment value or a
CLI object never leaves the worker. Nothing is queued: an offline worker is
reported offline and nothing is sent later.
"""
from __future__ import annotations

import asyncio
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, StrictBool, StrictInt, TypeAdapter, ValidationError

from app.core import claude_cli_status, worker_settings
from app.db import database
from app.db.async_database import run_sync
from app.network import control, engine, membership

ACTION = "worker-sign-ins"
MAX_INPUT_CHARS = 4096
FANOUT = 8
STATUS_TIMEOUT = 3.0
# A fresh read (Refresh) waits out one CLI probe there: `--version`,
# `auth status --json` and `auth status --text`, each with its own limit,
# plus the hop. A slower one (several saved sign-ins) keeps running: the next
# Refresh joins it, or takes its result for FRESH_KEEP seconds after it ends.
FRESH_LOCAL_TIMEOUT = 3 * claude_cli_status._COMMAND_TIMEOUT_SECONDS + 2
FRESH_TIMEOUT = FRESH_LOCAL_TIMEOUT + 3
FRESH_KEEP = 15.0
# A start runs `claude auth status` first; Antigravity waits up to 30 s for
# its link, and a completion up to 90 s for the verdict plus a check.
_TIMEOUTS = {"status": STATUS_TIMEOUT, "status-fresh": FRESH_TIMEOUT, "claude-start": 20.0,
             "claude": 10.0, "agy-start": 45.0, "agy-complete": 125.0, "agy-check": 30.0, "agy": 10.0}


class Input(BaseModel):
    model_config = {"extra": "forbid"}


class StatusRequest(Input):
    operation: Literal["status"]
    # Skip the caches: ask the CLI again (the Refresh button).
    fresh: StrictBool = False


class ClaudeLoginRequest(Input):
    operation: Literal["claude-login"]
    step: Literal["start", "read", "send", "cancel"]
    offset: StrictInt = Field(default=0, ge=0)
    text: str | None = Field(default=None, max_length=MAX_INPUT_CHARS)


class AgyLoginRequest(Input):
    operation: Literal["agy-login"]
    step: Literal["start", "state", "complete", "cancel"]
    provider_id: str = Field(min_length=1, max_length=200)
    login_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    code: str | None = Field(default=None, max_length=MAX_INPUT_CHARS)


class AgyCheckRequest(Input):
    operation: Literal["agy-check"]
    provider_id: str = Field(min_length=1, max_length=200)


Request = Annotated[StatusRequest | ClaudeLoginRequest | AgyLoginRequest | AgyCheckRequest,
                    Field(discriminator="operation")]
PEER_REQUEST = TypeAdapter(Request)


def parse_request(body: object) -> StatusRequest | ClaudeLoginRequest | AgyLoginRequest | AgyCheckRequest:
    try:
        return PEER_REQUEST.validate_python(body)
    except ValidationError:
        # ValidationError carries input values: never reflect a pasted code.
        raise ValueError("Invalid sign-in operation or arguments") from None


# -- reply models (also the filter on what a peer may send back) ------------

class ClaudeSignIn(BaseModel):
    installed: StrictBool
    signed_in: StrictBool | None = None
    email: str | None = Field(default=None, max_length=320)
    plan: str | None = Field(default=None, max_length=80)
    status_available: StrictBool = True
    # This worker can run `claude auth login` in its own terminal.
    terminal: StrictBool = False
    login_running: StrictBool = False


class AgySignIn(BaseModel):
    provider_id: str = Field(max_length=200)
    # What the binary last answered here (a check or a completed sign-in).
    signed_in: StrictBool
    pending_login: StrictBool = False


class SignInStatus(BaseModel):
    claude: ClaudeSignIn | None = None
    antigravity_installed: StrictBool | None = None
    antigravity: list[AgySignIn] = Field(default_factory=list, max_length=200)


class Terminal(BaseModel):
    supported: StrictBool
    active: StrictBool
    running: StrictBool
    exit_code: StrictInt | None = None
    succeeded: StrictBool | None = None
    output: str = Field(default="", max_length=128 * 1024)
    offset: StrictInt = 0
    reset: StrictBool = False
    url: str | None = Field(default=None, max_length=4096)
    error: str | None = Field(default=None, max_length=1000)


class AgyLogin(BaseModel):
    login_id: str | None = None
    provider_id: str | None = None
    state: str = Field(max_length=40)
    url: str | None = Field(default=None, max_length=4096)
    message: str | None = Field(default=None, max_length=1000)


Outcome = Literal["ok", "offline", "unsupported", "refused", "uncertain"]


class Result(BaseModel):
    outcome: Outcome
    message: str | None = Field(default=None, max_length=1000)
    status: SignInStatus | None = None
    terminal: Terminal | None = None
    agy: AgyLogin | None = None


def _result(outcome: Outcome, **fields: Any) -> dict[str, Any]:
    return Result(outcome=outcome, **fields).model_dump()


# -- this worker ---------------------------------------------------------------

def _claude_status(fresh: bool = False) -> dict[str, Any]:
    from app.core import claude_cli_install, claude_cli_login

    cli = claude_cli_status.get_status(force=fresh)
    run = claude_cli_login.login_terminal.read(0)
    return ClaudeSignIn(
        installed=bool(claude_cli_install.payload()["installed"]), signed_in=cli.signed_in,
        email=cli.email, plan=cli.plan, status_available=cli.error is None,
        terminal=claude_cli_login.terminal_supported(), login_running=bool(run["running"]),
    ).model_dump()


def _agy_rows() -> list[dict[str, Any]]:
    from app.core import antigravity

    return [row for row in database.get_all_model_providers()
            if row.get("provider_type") == antigravity.PROVIDER_TYPE
            and row.get("auth_mode") in antigravity.STORED_SIGN_IN]


def _agy_status() -> tuple[bool, list[dict[str, Any]]]:
    from app.core import antigravity

    rows = [AgySignIn(provider_id=str(row["id"]),
                      signed_in=antigravity.signed_in_here(str(row["id"])),
                      pending_login=antigravity.pending_login(str(row["id"])) is not None).model_dump()
            for row in _agy_rows()]
    return antigravity.find_binary() is not None, rows


_FRESH = "!fresh"


async def local_status(fresh: bool = False) -> dict[str, Any]:
    if fresh:
        # Later page loads show what this read finds, not an older reading.
        _invalidate(fresh=False)
        claude, agy = await asyncio.gather(*(
            worker_settings._cached(key + _FRESH, read, FRESH_LOCAL_TIMEOUT, FRESH_KEEP)
            for key, read in (("sign-in:claude", lambda: run_sync(_claude_status, True)),
                              ("sign-in:agy", lambda: run_sync(_agy_status)))))
    else:
        claude, agy = await asyncio.gather(
            worker_settings._cached("sign-in:claude", lambda: run_sync(_claude_status, False)),
            worker_settings._cached("sign-in:agy", lambda: run_sync(_agy_status)),
        )
    installed, rows = agy if agy is not None else (None, [])
    return SignInStatus(claude=claude, antigravity_installed=installed, antigravity=rows).model_dump()


def _invalidate(fresh: bool = True) -> None:
    """Forget cached readings; ``fresh`` also Refresh's own (after a sign-in step)."""
    for key in ("sign-in:claude", "sign-in:agy"):
        worker_settings._readings.pop(key, None)
        if fresh:
            worker_settings._readings.pop(key + _FRESH, None)


def _claude_login(request: ClaudeLoginRequest) -> dict[str, Any]:
    from app.core import claude_cli_login

    terminal = claude_cli_login.login_terminal
    try:
        if request.step == "start":
            state = terminal.start()
        elif request.step == "read":
            # Untagged: an Add Another Subscription run stays its owner's.
            state = terminal.read(request.offset, untagged=True)
        elif request.step == "send":
            if request.text is None:
                return _result("refused", message="Nothing to send.")
            state = terminal.send(request.text, request.offset, untagged=True)
        else:
            state = terminal.cancel()
    except (RuntimeError, ValueError) as exc:
        # The login terminal's own refusals (and ClaudeCliMissingError) are
        # app-written sentences, never CLI output.
        return _result("refused", message=str(exc)[:1000])
    return _result("ok", terminal=state)


async def _agy_row(provider_id: str) -> dict[str, Any] | None:
    from app.core import antigravity

    row = await run_sync(database.get_model_provider, provider_id, include_token=True)
    if row is None or row.get("provider_type") != antigravity.PROVIDER_TYPE:
        return None
    return row


async def _agy_login(request: AgyLoginRequest) -> dict[str, Any]:
    from app.core import antigravity

    row = await _agy_row(request.provider_id)
    if row is None:
        return _result("refused", message="This Antigravity provider is not on that worker yet.")
    if request.step == "start":
        return _result("ok", agy=await antigravity.start_login(row))
    login = antigravity.get_login(request.login_id) if request.login_id else None
    if login is not None and login.row_id != request.provider_id:
        login = None
    if request.step == "state":
        # Without an id: the row's pending sign-in. With one: that sign-in
        # only, so a newer one started there is not shown as this one.
        pending = antigravity.pending_login(request.provider_id) if not request.login_id else None
        if login is None:
            return _result("ok", agy=pending or {"login_id": request.login_id, "provider_id": request.provider_id,
                                                  "state": "ended"})
        state = login.state if login.state in ("awaiting_code", "completing") else "ended"
        return _result("ok", agy={**login.public(), "state": state, "message": None})
    if request.step == "cancel":
        if login is not None:
            await antigravity.cancel_login(login.id)
        return _result("ok", agy={"login_id": request.login_id, "provider_id": request.provider_id,
                                  "state": "ended"})
    if login is None:
        return _result("refused", message="This sign-in expired. Start it again.")
    if not request.code:
        return _result("refused", message="Paste the code or the full URL.")
    return _result("ok", agy=await antigravity.complete_login(login, request.code, row))


async def _agy_check(request: AgyCheckRequest) -> dict[str, Any]:
    from app.core import antigravity

    row = await _agy_row(request.provider_id)
    if row is None:
        return _result("refused", message="This Antigravity provider is not on that worker yet.")
    result = await antigravity.probe(row)
    # Only the state: the binary's own message can name local paths.
    return _result("ok", agy={"provider_id": request.provider_id, "state": str(result.get("state") or "error")})


async def handle_local(request: StatusRequest | ClaudeLoginRequest | AgyLoginRequest | AgyCheckRequest) -> dict[str, Any]:
    if isinstance(request, StatusRequest):
        return _result("ok", status=await local_status(request.fresh))
    try:
        if isinstance(request, ClaudeLoginRequest):
            return await run_sync(_claude_login, request)
        if isinstance(request, AgyLoginRequest):
            return await _agy_login(request)
        return await _agy_check(request)
    finally:
        _invalidate()


async def peer_action(body: object, from_device: str) -> dict[str, Any]:
    ctx = engine.context()
    member = ctx.member(from_device) if ctx else None
    if (not member or from_device == ctx.device_id or member.kind != membership.KIND_WORKER
            or member.status != membership.STATUS_ACTIVE):
        raise PermissionError("Only another active account worker may manage sign-ins")
    return await handle_local(parse_request(body))


# -- any worker ----------------------------------------------------------------

def _timeout(request: Any) -> float:
    if isinstance(request, StatusRequest):
        return _TIMEOUTS["status-fresh" if request.fresh else "status"]
    if isinstance(request, AgyCheckRequest):
        return _TIMEOUTS["agy-check"]
    if isinstance(request, ClaudeLoginRequest):
        return _TIMEOUTS["claude-start" if request.step == "start" else "claude"]
    return _TIMEOUTS.get(f"agy-{request.step}", _TIMEOUTS["agy"])


async def _remote(device_id: str, request: Any) -> dict[str, Any]:
    timeout = _timeout(request)
    try:
        raw = await asyncio.wait_for(
            control.call(device_id, ACTION, request.model_dump(exclude_none=True), timeout=timeout),
            timeout=timeout + 1)
        return Result.model_validate(raw).model_dump()
    except control.ControlRefused as exc:
        cause = str(exc.__cause__ or "")
        unsupported = cause.startswith("HTTP 404") or str(exc) == "Unknown control action"
        return _result("unsupported" if unsupported else "refused")
    except control.MaybeApplied:
        return _result("uncertain")
    except control.RunnerUnreachable:
        return _result("offline")
    except Exception:
        return _result("uncertain")


async def _row(target: str) -> dict[str, Any]:
    rows = await run_sync(worker_settings._directory)
    row = next((r for r in rows if r["device_id"] == target), None)
    if row is None:
        raise LookupError("Unknown worker")
    return row


async def call(target: str, body: object) -> dict[str, Any]:
    """Run one operation on ``target`` (this worker or another one)."""
    request = parse_request(body)
    row = await _row(target)
    if row["is_self"]:
        return await handle_local(request)
    if not row["online"]:
        return _result("offline")
    result = await _remote(row["device_id"], request)
    if not isinstance(request, StatusRequest):
        key = "sign-in-peer:" + row["device_id"]
        worker_settings._readings.pop(key, None)
        worker_settings._readings.pop(key + _FRESH, None)
    return result


async def snapshot(fresh: bool = False) -> dict[str, list[dict[str, Any]]]:
    """Every worker of the account with its sign-ins, read in parallel;
    ``fresh`` asks every worker's CLI again instead of a cached reading."""
    rows = await run_sync(worker_settings._directory)
    semaphore = asyncio.Semaphore(FANOUT)
    status = StatusRequest(operation="status", fresh=fresh)

    async def read(row: dict[str, Any]) -> dict[str, Any]:
        if row["is_self"]:
            result = await handle_local(status)
        elif not row["online"]:
            result = _result("offline")
        else:
            async def read_peer() -> dict[str, Any]:
                async with semaphore:
                    return await _remote(row["device_id"], status)
            key = "sign-in-peer:" + row["device_id"]
            if fresh:
                worker_settings._readings.pop(key, None)
                # Outlasts _remote's own budget, so a slow but valid answer
                # lands; a page load keeps the short one. Shared while in
                # flight, never kept: the peer keeps its own probe's result.
                result = await worker_settings._cached(key + _FRESH, read_peer, FRESH_TIMEOUT + 2, 0)
            else:
                result = await worker_settings._cached(key, read_peer, worker_settings.READ_TIMEOUT)
            result = result or _result("uncertain")
        return {**{key: row[key] for key in ("device_id", "device_name", "is_self", "online")}, **result}

    return {"workers": await asyncio.gather(*(read(row) for row in rows))}
