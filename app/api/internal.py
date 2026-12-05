"""
Internal API endpoints

Endpoints used internally by the application.
These are not intended for external consumption.
"""

import logging

from fastapi import APIRouter, Request
from app.core.application_updates import ResidentUpdater, UpdateDiagnostics

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/internal", tags=["Internal"])

# The desktop passes a fresh secret only to the worker process it launches.
# Attached workers and remote ingress must never accept lifecycle commands.
def require_desktop(request):
    import os
    import secrets
    from fastapi import HTTPException

    token = os.environ.get("SHUFFLE_DESKTOP_LIFECYCLE_TOKEN", "")
    authorization = request.headers.get("authorization", "")
    if (
        not token
        or request.scope.get("shuffle.ingress") != "local"
        or not secrets.compare_digest(authorization, f"Bearer {token}")
    ):
        raise HTTPException(status_code=403, detail="Desktop lifecycle access denied")


@router.get("/desktop/update-policy")
async def desktop_update_policy(request: Request):
    require_desktop(request)
    from app.core.application_updates import mirror_policy
    from app.db.async_database import run_sync
    return {"allow_updates": await run_sync(mirror_policy)}


from typing import Literal
from pydantic import BaseModel, Field


class DesktopChannelConfig(BaseModel):
    channel: Literal["stable", "nightly"]
    source: Literal["file", "default"]
    editable: bool


class DesktopInstalledRelease(BaseModel):
    """The signed release the shell runs, for the return-to-stable check
    (app/core/stable_return.py). container_sequence is its main-history
    ordinal; None for an installer's bundled build, which has no signed release."""
    revision: str = Field(pattern=r"^[a-f0-9]{40}$")
    container_sequence: int | None = Field(default=None, ge=1, lt=2**53)
    version: str | None = Field(default=None, max_length=80)


class DesktopUpdateState(BaseModel):
    # Optional so older shells/workers continue exchanging their original state.
    updater: ResidentUpdater | None = None
    diagnostics: UpdateDiagnostics | None = None
    channel_config: DesktopChannelConfig | None = None
    # Shells that report it can verify a return from nightly to stable.
    installed_release: DesktopInstalledRelease | None = None
    # Why the shell refused the last return to stable it was sent; reported once.
    channel_error: str | None = Field(default=None, max_length=1000)
    # The attempt the refusal answers (the set_channel request's ``attempt``).
    channel_attempt: int | None = Field(default=None, ge=0, lt=2**53)
    phase: Literal["idle", "checking", "available", "downloading", "ready", "error", "unsupported"]
    version: str | None = Field(default=None, max_length=64)
    running_version: str | None = Field(default=None, max_length=64)
    staged_version: str | None = Field(default=None, pattern=r"^[a-f0-9]{7,64}$")
    percent: float | None = Field(default=None, ge=0, le=100)
    error: str | None = Field(default=None, max_length=4096)
    message: str | None = Field(default=None, max_length=4096)
    # The signed manifest's version and release notes of the offered update, for
    # the sidebar update button (the desktop checks both against the signed
    # manifest; the limits match docker/application_updates.py).
    release: str | None = Field(default=None, max_length=80)
    notes: str | None = Field(default=None, max_length=4000)
    # When the shell last checked its feed (an ISO time; the shell's own field name).
    checkedAt: str | None = Field(default=None, max_length=64)
    # The hub's installer is a newer release than this one, after a first start
    # failed (desktop/src/main/failed-start.ts); remedy() offers the installer.
    installer_newer: bool | None = None
    # The offered update is a first start the launcher put back.
    retry_start: bool | None = None
    # In-app updates work, but the installed launcher stays older than this
    # version's and the latest installer replaces it (installer-advice.ts).
    installer_recommended: bool | None = None
    # No policy fields: the native heartbeat cannot overwrite account preferences.


@router.post("/desktop/update-bridge")
async def desktop_update_bridge(body: DesktopUpdateState, request: Request):
    require_desktop(request)
    from app.core.application_updates import desktop_exchange
    from app.db.async_database import run_sync
    return await run_sync(desktop_exchange, body.model_dump())


class DesktopUpdateWake(BaseModel):
    generation: int = Field(ge=0, lt=2**53)


@router.post("/desktop/update-wake")
async def desktop_update_wake(body: DesktopUpdateWake, request: Request):
    """A read-only hint on the existing authenticated local control path."""
    require_desktop(request)
    import asyncio
    from fastapi import HTTPException, Response
    from app.core.application_updates import desktop_update_wake as wait

    async def disconnected():
        while (await request.receive())["type"] != "http.disconnect":
            pass

    waiter = asyncio.create_task(wait(body.generation))
    disconnect = asyncio.create_task(disconnected())
    try:
        done, _ = await asyncio.wait({waiter, disconnect}, return_when=asyncio.FIRST_COMPLETED)
        if disconnect in done:
            return Response(status_code=204)
        try:
            return await waiter
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
    finally:
        # ASGI cancellation, client disconnect and worker shutdown release the
        # single slot immediately; no blocked thread survives for the hold time.
        waiter.cancel()
        disconnect.cancel()
        await asyncio.gather(waiter, disconnect, return_exceptions=True)


class DesktopUpdateAction(BaseModel):
    action: Literal["check", "download", "install"]


@router.get("/desktop/update-workers")
async def desktop_update_workers(request: Request):
    """The same update snapshot and plan the sidebar button reads. Only older
    desktop shells call it, from their native Check for Updates dialog."""
    require_desktop(request)
    from app.core.update_workers import snapshot
    return await snapshot()


@router.post("/desktop/update-action")
async def desktop_update_action(body: DesktopUpdateAction, request: Request):
    """The same dispatch as the web button: the account's all-workers scope,
    readiness rule and refusals apply to older desktop shells' native menu too."""
    require_desktop(request)
    from fastapi import HTTPException
    from app.core.update_workers import dispatch
    try:
        return await dispatch(body.action)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/desktop/restart-reserve")
async def desktop_restart_reserve(request: Request, token: str):
    """Close admission for an idle update restart, or refuse without stopping
    anything (#1121). The caller picks ``token`` so it can release a
    reservation whose answer it never received. Older supervisors keep using
    active-sessions; this route is only additive."""
    require_desktop(request)
    from fastapi import HTTPException
    from app.core import restart_fence
    try:
        return await restart_fence.reserve(token)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/desktop/restart-release")
async def desktop_restart_release(request: Request, token: str):
    require_desktop(request)
    from app.core import restart_fence
    return {"released": restart_fence.release(token)}


_shutdown_task = None


@router.get("/desktop/active-sessions")
async def desktop_active_sessions(request: Request):
    require_desktop(request)
    from app.core.desktop_lifecycle import reconciled_active_session_ids, remote_workers

    # The updater asks this right before a restart: a turn that already ended
    # must not refuse it (desktop_lifecycle.reconciled_active_session_ids).
    return {"active_sessions": len(await reconciled_active_session_ids()), "remote_workers": remote_workers()}


@router.post("/desktop/stop-sessions")
async def desktop_stop_sessions(request: Request, token: str | None = None):
    import asyncio
    from app.core.desktop_lifecycle import stop_running_sessions

    require_desktop(request)
    if token is not None:
        # An idle restart's quiesce (#1121). Whether its reservation still
        # holds is decided here, in the same step that latches admission for
        # good, so no caller-side gap can let work start and then be stopped.
        # Refused: nothing is stopped. Without a token this route stops work,
        # as the explicit stop-then-restart path and the desktop app expect.
        from fastapi import HTTPException
        from app.core import restart_fence
        try:
            answer = await restart_fence.reserve(token, final=True)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if answer["reserved"] is not True:
            raise HTTPException(409, str(answer.get("reason") or "Finish active sessions before restarting"))
    global _shutdown_task
    if _shutdown_task is None or _shutdown_task.cancelled() or (
        _shutdown_task.done() and _shutdown_task.exception() is not None
    ):
        from app.core import query_shutdown
        from app.core.desktop_lifecycle import unfinished_saving

        async def stop_all():
            # Windows terminates the process without SIGTERM after this route.
            # Headless queries are not in the session pool/runtime registry.
            # Sessions keep this route's own allowance (25 s, inside every
            # caller's request timeout): no kill timer runs yet, so the shorter
            # SIGTERM budget does not apply here. Neither result is a clean stop
            # while saving is unfinished (#1305).
            sessions_settled, queries_settled = await asyncio.gather(
                stop_running_sessions(), query_shutdown.settle(grace=0),
            )
            unfinished = unfinished_saving(sessions=bool(sessions_settled), queries=queries_settled)
            if unfinished:
                raise RuntimeError("Stop deadline reached; not finished saving: " + ", ".join(unfinished))

        _shutdown_task = asyncio.create_task(stop_all())
    await asyncio.shield(_shutdown_task)
    # The caller ends this process next; on Windows with taskkill /F, which
    # skips the watchdog's clean-exit write. Record the end now so the next
    # boot does not report an ordinary quit as an unclean exit. Only after a
    # clean stop: a refused or failed stop stays reported as unclean.
    from app.core import loop_watchdog
    try:
        await asyncio.wait_for(asyncio.to_thread(loop_watchdog.note_exit_expected), 2.0)
    except Exception:  # noqa: BLE001 - never fail a finished stop over a diagnostic file
        logger.info("Could not record the expected exit in the loop heartbeat", exc_info=True)
    return {"stopped": True}
