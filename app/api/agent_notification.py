"""``GET /api/v1/owner/agent/notification``: the text a phone shows for an agent alert.

Authenticated like ``/api/v1/mobile/push-state``: a paired Android phone's
own mobile key with the ``mobile:notifications`` capability, the credential
the needs-you push is sent for. The phone's native side holds no other
credential, and ``require_admin`` refuses mobile keys, so this route is not
behind it. It takes only the ids the push carried and reads only what
``agent_notification.notice`` allows; every refusal is the same 404.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from app.api.push import _device, _PushRoute
from app.db.async_database import run_sync

router = APIRouter(tags=["Notifications"], route_class=_PushRoute)

NOTHING = "No notification text"


@router.get("/api/v1/owner/agent/notification")
async def agent_notification(
    request: Request,
    session_id: str = Query(..., min_length=1, max_length=128),
    version: int = Query(..., ge=1),
) -> Any:
    from app.core import agent_notification as notification

    await run_sync(_device, request)
    result = await run_sync(notification.notice, session_id, version)
    if result is None:
        raise HTTPException(404, NOTHING)
    return result
