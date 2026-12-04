"""Streaming downloads from the worker that owns a chat session."""
from typing import Any, Dict, Optional
from urllib.parse import quote

import anyio
import httpx
from fastapi import HTTPException, Request
from starlette.responses import StreamingResponse

from app.network import transport
from app.network.browser_panel import UNAVAILABLE, peer_link

OUTSIDE_PROJECT = "Session is outside the requested project"


def _shared_project_id(project_id: str) -> Optional[str]:
    """This worker's shared (``projects_v2``) id for its legacy project ``project_id``."""
    try:
        from app.core import project_resolver
        return (project_resolver.resolve_project_v2({"project_id": project_id}) or {}).get("id")
    except Exception:  # noqa: BLE001 — no shared id: the owner checks the slug alone
        return None


async def project_scope_params(project_id: Optional[str]) -> Dict[str, str]:
    """Query params naming an API key's project scope for the owning worker.

    Legacy project ids are per-worker slugs, so the owner may know the same
    project under another one (#1702). The shared ``project_v2_id`` is what a
    current owner checks; the slug stays for owners on older builds.
    """
    if not project_id:
        return {}
    from app.db.async_database import run_sync
    params = {"project_id": project_id}
    shared = await run_sync(_shared_project_id, project_id)
    if shared:
        params["project_v2_id"] = shared
    return params


def owner_project_scope(session: Dict[str, Any], project_id: Optional[str],
                        project_v2_id: Optional[str]) -> Optional[str]:
    """The owner's own project id a forwarded request is scoped to, or None.

    Runs on the worker that owns ``session``. A request carrying a scope is
    served only for a chat in that project: the slug the viewer sent matches
    this chat's, or the shared id matches and this worker has the chat in a
    project of its own, whose id then scopes the file guard. That id must
    still BE the shared project here: a relinked checkout keeps its slug while
    the chat keeps its first shared id, and the guard reads the checkout.
    Anything else is refused (403), as before, so the guard never runs
    unscoped for a key.
    """
    if not project_id and not project_v2_id:
        return None
    local = session.get("project_id")
    if project_id and local == project_id:
        return local
    if project_v2_id and local:
        from app.core import project_resolver
        try:
            shared = (project_resolver.resolve_project_v2(session) or {}).get("id")
        except Exception:  # noqa: BLE001 — unresolved: refuse below
            shared = None
        if shared and shared == project_v2_id and _shared_project_id(local) == project_v2_id:
            return local
    raise HTTPException(403, OUTSIDE_PROJECT)


async def forward_file(request: Request, owner: str, session_id: str, path: str, project_id: str | None,
                       *, owner_viewer: bool = False):
    """``owner_viewer``: the viewer is the install owner, which the worker needs to
    serve owner-only files such as the CLI's cached browser screenshots."""
    params = {"path": path}
    if project_id:
        params.update(await project_scope_params(project_id))
    elif owner_viewer:
        params["owner_viewer"] = "1"
    return await forward_download(
        request, owner, "/api/files/peer/" + quote(session_id, safe=""), params,
    )


async def forward_download(request: Request, owner: str, endpoint: str, params: dict):
    """Proxy a server-selected download endpoint, preserving byte ranges."""
    ctx, link = await peer_link(owner)
    client = httpx.AsyncClient(follow_redirects=False)
    response = None
    try:
        for attempt in range(2):
            await link.authenticate(client, ctx)
            headers = {"Authorization": "Bearer " + link.token, "Accept-Encoding": "identity"}
            for name in ("range", "if-range"):
                if name in request.headers:
                    headers[name] = request.headers[name]
            upstream = client.build_request(
                "GET", link.base_url + endpoint,
                params=params, headers=headers, timeout=60,
            )
            response = await client.send(upstream, stream=True)
            if response.status_code == 401 and attempt == 0:
                await response.aclose()
                link.token = None
                continue
            break
        if 300 <= response.status_code < 400:
            raise HTTPException(502, "The session's worker redirected the file request")
        transport.note_contact(owner)
    except BaseException as exc:
        with anyio.CancelScope(shield=True):
            if response is not None:
                await response.aclose()
            await client.aclose()
        if isinstance(exc, (httpx.HTTPError, transport.PeerError)):
            raise HTTPException(503, UNAVAILABLE) from None
        raise

    async def chunks():
        try:
            async for chunk in response.aiter_raw():
                yield chunk
        finally:
            # StreamingResponse cancels its task group when the viewer disconnects.
            with anyio.CancelScope(shield=True):
                await response.aclose()
                await client.aclose()

    headers = {name: response.headers[name] for name in (
        "content-type", "content-disposition", "content-length", "content-range",
        "accept-ranges", "etag", "last-modified", "content-encoding",
    ) if name in response.headers}
    return StreamingResponse(chunks(), status_code=response.status_code, headers=headers)
