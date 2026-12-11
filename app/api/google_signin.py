"""The owner's Google Workspace sign-in (Gmail, Calendar, Drive), server-rendered.

``GET /api/v1/google/sign-in`` is the page the agent links to. Google accepts
only https or loopback return addresses, so the page and the start refuse any
other transport (the same rule as entering an OAuth client:
``plugin_oauth._private_transport``). On a plain-http LAN page the owner is
told, in one sentence, to open the agent conversation in the desktop app,
where the page's own origin is ``localhost``.

The same shape as the plugin and Gmail connector flows: an owner-only POST
start, a single-use ``state`` that expires, an HttpOnly cookie binding the
flow to the browser that started it, the owner credential that started it,
the return origin checked, the callback's query cleared from the request
scope and the state consumed before any await. The return address is derived
per request (``request.base_url`` + :data:`CALLBACK`). No page or route
carries a code, a token or a client secret.

The grant (``app.core.google_workspace.grant``) is one synced settings row;
sign-out revokes it at Google and deletes the row.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app.api.auth import require_admin
from app.api.plugin_oauth import _web_origin, optional_owner
from app.core.google_workspace import GoogleError, grant
from app.db.async_database import run_sync

router = APIRouter(prefix="/api/v1/google", tags=["Google Workspace"])
logger = logging.getLogger(__name__)

CALLBACK = grant.CALLBACK
COOKIE_PREFIX = "google_ws_"
TTL = 600
MAX_PENDING = 16

INSECURE = ("Google only accepts a sign-in from a secure address, so open your agent conversation in the "
            "AI Shuffle desktop app and use this link there.")
SIGNED_IN = "Signed in to Google"


@dataclass(repr=False)
class _Pending:
    expires: float  # time.monotonic()
    browser: str  # sha256 of the HttpOnly cookie value
    owner: str  # sha256 of the owner credential that started it
    request: Any  # plugin_oauth.AuthorizationRequest (state and verifier stay here)
    return_origin: str


_pending: dict[str, _Pending] = {}
_background: set[asyncio.Task] = set()


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _secure(request: Request) -> bool:
    from app.core.owner_auth import loopback_request

    return (request.url.scheme == "https"
            or request.scope.get("shuffle.forwarded_https") is True
            or loopback_request(request))


def _no_preview(request: Request) -> None:
    if getattr(request.state, "preview_grant", None) is not None:
        raise HTTPException(403, "Preview access cannot manage sign-ins.")


def redirect_uri(request: Request) -> str:
    return str(request.base_url).rstrip("/") + CALLBACK


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    response = HTMLResponse(
        '<!doctype html><meta charset="utf-8"><meta name="referrer" content="no-referrer">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{html.escape(title)}</title>'
        '<style>body{font:16px/1.5 system-ui,sans-serif;max-width:40rem;margin:3rem auto;padding:0 1rem}'
        'button{font:inherit;padding:.5rem 1rem}code{word-break:break-all}</style>'
        f'<h1>{html.escape(title)}</h1>{body}', status_code=status)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    return response


def _status_html(state: dict[str, Any]) -> str:
    parts = [f"<p>{html.escape(state.get('message') or '')}</p>"]
    if state.get("signed_in") and state.get("capabilities"):
        parts.append("<p>Your agent can: " + html.escape(", ".join(state["capabilities"])) + ".</p>")
    if state.get("missing_capabilities"):
        parts.append("<p>Not granted: " + html.escape(", ".join(state["missing_capabilities"]))
                     + ". Sign in again and tick every permission to add them.</p>")
    return "".join(parts)


@router.get("/sign-in")
async def sign_in_page(request: Request, token: str = Depends(require_admin)):
    """The page the agent links to: status, the address to register, and
    the sign-in and sign-out buttons. Refused off https/loopback."""
    # The transport sentence first: it is the one the owner can act on.
    if not _secure(request):
        return _page("Sign in to Google", f"<p>{html.escape(INSECURE)}</p>", status=403)
    _no_preview(request)
    state = await run_sync(grant.status)
    body = [_status_html(state)]
    if state.get("client_configured"):
        body.append("<p>Your Google sign-in client must list this return address: <code>"
                    + html.escape(redirect_uri(request)) + "</code></p>")
        label = "Sign in to Google again" if state.get("signed_in") else "Sign in to Google"
        body.append(f'<form method="post" action="/api/v1/google/sign-in"><button>{label}</button></form>')
    if state.get("signed_in"):
        body.append('<form method="post" action="/api/v1/google/sign-out?page=1"><button>Sign out of Google'
                    '</button></form>')
    return _page("Google for your agent", "".join(body))


def _room(now: float) -> None:
    for key in [k for k, v in _pending.items() if v.expires <= now]:
        del _pending[key]
    if len(_pending) >= MAX_PENDING:
        raise HTTPException(429, "Too many Google sign-ins are waiting. Try again in a few minutes.")


@router.post("/sign-in")
async def start(request: Request, token: str = Depends(require_admin)):
    """Begin the sign-in: a 303 to Google with a fresh state and PKCE verifier."""
    if not _secure(request):
        return _page("Sign in to Google", f"<p>{html.escape(INSECURE)}</p>", status=403)
    _no_preview(request)
    from app.core.plugin_oauth import PluginOAuthError

    own = redirect_uri(request)
    try:
        auth = await run_sync(grant.start, own)
    except GoogleError as exc:
        return _page("Sign in to Google", f"<p>{html.escape(str(exc))}</p>", status=409)
    except PluginOAuthError as exc:
        return _page("Sign in to Google", f"<p>{html.escape(str(exc))}</p>", status=400)
    now = time.monotonic()
    _room(now)
    browser = secrets.token_urlsafe(32)
    _pending[auth.state] = _Pending(now + TTL, _digest(browser), _digest(token), auth, _web_origin(own))
    response = RedirectResponse(auth.url, status_code=303)
    response.set_cookie(COOKIE_PREFIX + auth.state[:16], browser, httponly=True,
                        secure=own.startswith("https:"), samesite="lax", max_age=TTL, path=CALLBACK)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _done(state: str, title: str, message: str, status: int = 200) -> HTMLResponse:
    again = "" if status == 200 and title == SIGNED_IN else '<p><a href="/api/v1/google/sign-in">Try again</a></p>'
    response = _page(title, f"<p>{html.escape(message)}</p><p>You can close this window and return to your "
                            f"agent conversation.</p>{again}", status=status)
    response.delete_cookie(COOKIE_PREFIX + state[:16], path=CALLBACK)
    return response


def _probe_soon() -> None:
    from app.core.google_workspace import backend

    backend.reset()
    task = asyncio.get_running_loop().create_task(backend.probe())
    _background.add(task)
    task.add_done_callback(_background.discard)


@router.get("/callback")
async def callback(request: Request, state: str = "", code: str = "", error: str = "",
                   owner: str | None = Depends(optional_owner)):
    # A public return address, not an authorization bypass: the single-use
    # state, its HttpOnly browser binding, the owner credential that started
    # it and the return origin are all required.
    request.scope["query_string"] = b""
    pending = _pending.get(state) if state else None
    if pending is not None and pending.expires <= time.monotonic():
        del _pending[state]
        pending = None
    browser = request.cookies.get(COOKIE_PREFIX + state[:16], "") if state else ""
    if (pending is None or not browser or owner is None
            or not secrets.compare_digest(_digest(browser), pending.browser)
            or not secrets.compare_digest(_digest(owner), pending.owner)
            or _web_origin(str(request.url)) != pending.return_origin):
        raise HTTPException(400, "This Google sign-in has expired, was already used, or belongs to another "
                                 "browser. Start it again from your agent conversation.")
    # Consume before any await: a replayed callback finds nothing.
    del _pending[state]
    if error or not code:
        return _done(state, "Google sign-in did not complete", "The sign-in was cancelled at Google. "
                     "Nothing was changed.")
    try:
        from app.core.config import settings

        result = await grant.complete(pending.request, code, device_id=settings.effective_instance_id or "")
    except GoogleError as exc:
        return _done(state, "Google sign-in did not complete", str(exc), status=400)
    except Exception as exc:  # noqa: BLE001 - never log codes or provider bodies
        logger.warning("Google sign-in could not be completed: %s", type(exc).__name__)
        return _done(state, "Google sign-in did not complete", "The sign-in could not be saved. Try again.",
                     status=500)
    _probe_soon()
    return _done(state, SIGNED_IN, result.get("message") or "Signed in to Google.")


@router.get("/status")
async def status(request: Request, token: str = Depends(require_admin)):
    """Signed in or not, as whom, with which scopes. Never a secret."""
    from app.core.google_workspace import backend

    result = await run_sync(grant.status)
    result["mail_backend"] = await run_sync(backend.mail_backend)
    result["mail_probe"] = backend.last_probe()
    result["sign_in_secure_here"] = _secure(request)
    return result


@router.post("/sign-out")
async def sign_out(request: Request, page: int = 0, token: str = Depends(require_admin)):
    """Revoke the grant at Google and delete it on every worker."""
    _no_preview(request)
    from app.core.google_workspace import backend

    result = await grant.sign_out()
    backend.reset()
    if page:
        return _page("Signed out of Google", "<p>Your agent no longer has access to Gmail, Calendar or "
                     "Drive." + ("" if result["revoked"] else " Google did not confirm the revoke; you can "
                     "also remove AI Shuffle's access in your Google account settings.") + "</p>")
    return JSONResponse(result)
