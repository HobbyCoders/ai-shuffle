"""Admin companion for the worker's native Live bar. No remote grant or input endpoint."""
from __future__ import annotations

import asyncio
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.api.auth import require_admin
from app.core import live_desktop, preview_access
from app.db.async_database import run_sync
from app.network import control, engine, membership

router = APIRouter(dependencies=[Depends(require_admin)])
_current: live_desktop.Live | None = None
_opening = asyncio.Lock()


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["open", "ask", "clear", "stop", "close"]
    session: str = Field(default="", max_length=64)
    revision: int | None = Field(default=None, ge=0)
    mode: Literal["guide", "assist"] = "guide"
    prompt: str = Field(default="", max_length=1500)


class Status(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    available: bool
    reason: str = Field(max_length=500)
    active: bool = False
    phase: Literal["off", "pick", "ready", "thinking", "approval", "acting", "answer", "paused", "error"] = "off"
    target: str = Field(default="", max_length=512)
    mode: Literal["guide", "assist"] = "guide"
    message: str = Field(default="", max_length=1000)
    revision: int = 0
    session: str = Field(default="", max_length=64)
    model: str = Field(default="", max_length=200)
    shortcut: str = live_desktop.SHORTCUT
    latency_ms: int | None = None


async def _local(source: str, command: Command | None, *, preview=False) -> dict:
    global _current
    if command and command.action == "open":
        async with _opening:
            if not _current or _current.closed:
                model, reason = await live_desktop.capability()
                if reason:
                    raise ValueError(reason)
                live = live_desktop.Live(source, model)
                try:
                    await live.start()
                    if not await live_desktop._enabled():
                        raise ValueError("Computer use was turned off.")
                except BaseException:
                    await live.stop(close=True)
                    raise
                _current = live
    current = _current
    if current and not current.closed:
        if current.source != source or preview:
            if command:
                raise PermissionError("Another worker opened Live on this desktop.")
            return Status(available=False, reason="Live is already open on this desktop.").model_dump()
        if command and command.action != "open":
            await current.command(command)
        if not current.closed:
            return current.snapshot()
    elif command:
        raise ValueError("Live is not running. Open it again.")
    model, reason = await live_desktop.capability()
    return Status(available=not reason, model=model, reason=reason).model_dump()


async def shutdown():
    async with _opening:
        if _current and not _current.closed:
            await _current.stop(close=True)


def _active_worker(device_id: str) -> bool:
    ctx = engine.context()
    member = ctx.member(device_id) if ctx else None
    return bool(member and device_id != ctx.device_id and member.kind == membership.KIND_WORKER
                and member.status == membership.STATUS_ACTIVE)


async def peer_action(body: object, from_device: str) -> dict:
    if not control.inbound_https.get() or not await run_sync(_active_worker, from_device):
        raise PermissionError("Live requires an active account worker over HTTPS.")
    if body == {"action": "status"}:
        return await _local(from_device, None)
    try:
        command = Command.model_validate(body)
    except ValidationError:
        raise ValueError("Invalid Live request.") from None
    return await _local(from_device, command)


async def _dispatch(request: Request, device_id: str | None, command: Command | None = None):
    preview = preview_access.grant(request) is not None
    if preview and (command or device_id):
        raise HTTPException(403, "Agent previews cannot control Live.")
    if not device_id:
        try:
            return await _local("", command, preview=preview)
        except (ValueError, PermissionError) as exc:
            raise HTTPException(409, str(exc)) from None
    if not await run_sync(_active_worker, device_id):
        raise HTTPException(404, "Unknown worker. Nothing was sent.")
    body = command.model_dump() if command else {"action": "status"}
    try:
        async with asyncio.timeout(8):
            result = await control.call(device_id, "desktop-live", body, secure=True, timeout=6)
        return Status.model_validate(result)
    except control.InsecureRoute:
        raise HTTPException(409, "Live needs an HTTPS connection to that worker.") from None
    except control.ControlRefused as exc:
        reason = "That worker declined Live. Check its version and desktop status."
        if exc.status in (400, 409) and not exc.unknown_action and str(exc).strip():
            # These are explicit Live validation/consent responses, not general
            # transport failures. Never reflect a proxy page or raw server error.
            reason = " ".join(str(exc).split())[:400]
        raise HTTPException(409, reason) from None
    except (control.RunnerUnreachable, TimeoutError, ValidationError):
        # maybe-applied: both cases report an unconfirmed result; never resend a Live command.
        raise HTTPException(503, "Couldn't confirm Live status. Check the selected desktop.") from None


@router.get("/live", response_model=Status)
async def live_status(request: Request, response: Response, device_id: str | None = None):
    response.headers["Cache-Control"] = "no-store"
    return await _dispatch(request, device_id)


@router.post("/live", response_model=Status)
async def live_action(body: Command, request: Request, response: Response, device_id: str | None = None):
    response.headers["Cache-Control"] = "no-store"
    return await _dispatch(request, device_id, body)
