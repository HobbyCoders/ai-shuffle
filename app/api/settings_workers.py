"""Owner-authorized worker machine settings, not a generic settings proxy."""
from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.auth import require_admin
from app.core import preview_access, worker_settings, worker_sign_ins

router = APIRouter()


@router.get("/worker-sign-ins")
async def get_worker_sign_ins(fresh: bool = False, _=Depends(require_admin)):
    """Each worker's Claude subscription and Antigravity sign-ins; ``fresh``
    asks each worker's CLI again instead of a reading up to a minute old."""
    return await worker_sign_ins.snapshot(fresh)


@router.post("/worker-sign-ins/{device_id}")
async def worker_sign_in(device_id: str, request: Request, _=Depends(require_admin)):
    """One sign-in step on that worker (this one or another): its own
    `claude auth login` terminal or Antigravity sign-in, or a status read."""
    if preview_access.grant(request) is not None:
        raise HTTPException(403, "Agent previews cannot sign workers in")
    try:
        body = await request.json()
    except Exception:
        body = None
    try:
        return await worker_sign_ins.call(device_id, body)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except LookupError:
        raise HTTPException(404, "Unknown worker; nothing was sent") from None


@router.get("/worker-settings")
async def get_worker_settings(_=Depends(require_admin)):
    return await worker_settings.snapshot()


@router.post("/worker-settings/action")
async def act_on_worker(body: worker_settings.Dispatch, request: Request, _=Depends(require_admin)):
    if preview_access.grant(request) is not None:
        raise HTTPException(403, "Agent previews cannot change machine settings")
    try:
        return await worker_settings.dispatch(body)
    except LookupError as exc:
        raise HTTPException(404, "Unknown worker; no action was sent") from exc
