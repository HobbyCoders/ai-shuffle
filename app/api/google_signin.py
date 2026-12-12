"""The owner's Google Workspace sign-in (Gmail, Calendar, Drive), server-rendered.

``GET /api/v1/google/sign-in`` is the page the agent links to. Google accepts
only https or loopback return addresses, so every step works from one
trusted return origin (:func:`_origin`) and refuses without one:

* direct TLS: the request's own ``https`` origin;
* the managed HTTPS connection: the hub-verified address
  (``managed_connection.public_origin``), and only when the request arrived
  through the tunnel listener (``shuffle.forwarded_https``) with that exact
  Host. A forwarded host header is never taken as the origin;
* the desktop app's own worker: its loopback origin (the request carries the
  desktop listener token).

On a plain-http LAN page the owner is told, in one sentence, to use the
desktop app instead.

The browser path has the same shape as the plugin and Gmail connector flows:
an owner-only POST start, a single-use ``state`` that expires, an HttpOnly
cookie binding the flow to the browser that started it, the owner credential
that started it, the return origin checked, the callback's query cleared from
the request scope and the state consumed before any await.

The desktop path keeps Google's consent out of the app's embedded windows
(Google refuses embedded browsers): the owner's start inside the app mints a
single-use ticket for a flow created here (state and PKCE verifier stay on
this worker) and shows a link that the app opens in the system browser. That
browser redeems the ticket once, on loopback only (:data:`HANDOFF`), which
binds the flow to it with a cookie and sends it to Google. Its callback is
accepted by state + cookie + PKCE without the app's credential: only the
owner could have minted the ticket. A callback whose state never came from a
redeemed ticket is refused as before.

No page or route carries a code, a token or a client secret. The grant
(``app.core.google_workspace.grant``) is one synced settings row; sign-out
deletes it and revokes it at Google unless a Gmail connector shares the
client.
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
HANDOFF = "/api/v1/google/handoff"
COOKIE_PREFIX = "google_ws_"
TTL = 600
#: How long the desktop app's handoff link works, once.
TICKET_TTL = 180
MAX_PENDING = 16

INSECURE = ("Google only accepts a sign-in from a secure address, so open your agent conversation in the "
            "AI Shuffle desktop app and use this link there.")
SIGNED_IN = "Signed in to Google"
EXPIRED = ("This Google sign-in has expired, was already used, or belongs to another browser. Start it again "
           "from your agent conversation.")
IN_APP = ("Google does not allow its sign-in inside apps, so open this link in your web browser instead: "
          "use the button in the sign-in window.")


@dataclass(repr=False)
class _Pending:
    expires: float  # time.monotonic()
    browser: str | None  # sha256 of the HttpOnly cookie value; None until a desktop ticket is redeemed
    owner: str | None  # sha256 of the owner credential that started it; None on the desktop path
    request: Any  # plugin_oauth.AuthorizationRequest (state and verifier stay here)
    return_origin: str
    desktop: bool = False
    # grant.sign_out_epoch() when it started: a sign-out since then cancels it.
    epoch: int = 0


_pending: dict[str, _Pending] = {}
# sha256(ticket) -> (state, expires at, time.monotonic())
_tickets: dict[str, tuple[str, float]] = {}
_background: set[asyncio.Task] = set()


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _tunnel_origin(request: Request) -> str | None:
    from urllib.parse import urlsplit

    from app.core import managed_connection

    origin = managed_connection.public_origin()
    if origin is None:
        return None
    host = request.headers.get("host", "").lower()
    expected = urlsplit(origin).hostname or ""
    return origin if host in (expected, expected + ":443") else None


def _origin(request: Request) -> str | None:
    """This request's trusted return origin, or ``None`` (refuse)."""
    from app.core.owner_auth import loopback_request

    if request.scope.get("shuffle.forwarded_https") is True:
        return _tunnel_origin(request)
    if request.url.scheme == "https" or loopback_request(request):
        return _web_origin(str(request.base_url))
    return None


def _desktop_app(request: Request) -> bool:
    """The desktop app's own window: loopback carrying its listener token."""
    from app.core import desktop_listener
    from app.core.owner_auth import loopback_request

    return desktop_listener.configured() and loopback_request(request)


def _no_preview(request: Request) -> None:
    if getattr(request.state, "preview_grant", None) is not None:
        raise HTTPException(403, "Preview access cannot manage sign-ins.")


def _page(title: str, body: str, status: int = 200, *, forms: bool = False) -> HTMLResponse:
    # no-referrer makes browsers send Origin: null even on same-origin form POSTs.
    policy = "same-origin" if forms else "no-referrer"
    response = HTMLResponse(
        f'<!doctype html><meta charset="utf-8"><meta name="referrer" content="{policy}">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{html.escape(title)}</title>'
        '<style>body{font:16px/1.5 system-ui,sans-serif;max-width:40rem;margin:3rem auto;padding:0 1rem}'
        'button,.button{font:inherit;padding:.5rem 1rem}code{word-break:break-all}</style>'
        f'<h1>{html.escape(title)}</h1>{body}', status_code=status)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = policy
    response.headers["X-Frame-Options"] = "DENY"
    return response


def _insecure() -> HTMLResponse:
    return _page("Sign in to Google", f"<p>{html.escape(INSECURE)}</p>", status=403)


def _status_html(state: dict[str, Any]) -> str:
    """What works, from :func:`grant.status`: a stored grant this worker
    cannot use says to sign in again and lists nothing the agent "can" do."""
    parts = [f"<p>{html.escape(state.get('message') or '')}</p>"]
    if state.get("signed_in") and state.get("capabilities"):
        parts.append("<p>Your agent can: " + html.escape(", ".join(state["capabilities"])) + ".</p>")
    if state.get("signed_in") and state.get("missing_capabilities"):
        parts.append("<p>Not granted: " + html.escape(", ".join(state["missing_capabilities"]))
                     + ". Sign in again and tick every permission to add them.</p>")
    return "".join(parts)


@router.get("/sign-in")
async def sign_in_page(request: Request, token: str = Depends(require_admin)):
    """The page the agent links to: status, the address to register, and
    the sign-in and sign-out buttons. Refused without a trusted origin."""
    # The transport sentence first: it is the one the owner can act on.
    origin = _origin(request)
    if origin is None:
        return _insecure()
    _no_preview(request)
    state = await run_sync(grant.status)
    body = [_status_html(state)]
    if state.get("client_configured"):
        body.append("<p>Your Google sign-in client must list this return address: <code>"
                    + html.escape(origin + CALLBACK) + "</code></p>")
        label = "Sign in to Google again" if state.get("stored") else "Sign in to Google"
        if _desktop_app(request):
            label += " in your browser"
        body.append(f'<form method="post" action="/api/v1/google/sign-in"><button>{label}</button></form>')
    if state.get("stored"):
        body.append('<form method="post" action="/api/v1/google/sign-out?page=1"><button>Sign out of Google'
                    '</button></form>')
    return _page("Google for your agent", "".join(body), forms=True)


def _room(now: float) -> None:
    for key in [k for k, v in _pending.items() if v.expires <= now]:
        del _pending[key]
    for key in [k for k, v in _tickets.items() if v[1] <= now]:
        del _tickets[key]
    if len(_pending) >= MAX_PENDING:
        raise HTTPException(429, "Too many Google sign-ins are waiting. Try again in a few minutes.")


def _redirect(url: str) -> RedirectResponse:
    response = RedirectResponse(url, status_code=303)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _bind_browser(response, state: str, origin: str) -> str:
    browser = secrets.token_urlsafe(32)
    response.set_cookie(COOKIE_PREFIX + state[:16], browser, httponly=True, secure=origin.startswith("https:"),
                        samesite="lax", max_age=TTL, path=CALLBACK)
    return _digest(browser)


@router.post("/sign-in")
async def start(request: Request, token: str = Depends(require_admin)):
    """Begin the sign-in: a 303 to Google with a fresh state and PKCE verifier,
    or, in the desktop app, a page with a one-time link for the system browser."""
    origin = _origin(request)
    if origin is None:
        return _insecure()
    _no_preview(request)
    from app.core.plugin_oauth import PluginOAuthError

    try:
        auth = await run_sync(grant.start, origin + CALLBACK)
    except GoogleError as exc:
        return _page("Sign in to Google", f"<p>{html.escape(str(exc))}</p>", status=409)
    except PluginOAuthError as exc:
        return _page("Sign in to Google", f"<p>{html.escape(str(exc))}</p>", status=400)
    now = time.monotonic()
    _room(now)
    if _desktop_app(request):
        ticket = secrets.token_urlsafe(32)
        _pending[auth.state] = _Pending(now + TTL, None, None, auth, origin, desktop=True,
                                        epoch=grant.sign_out_epoch())
        _tickets[_digest(ticket)] = (auth.state, now + TICKET_TTL)
        link = html.escape(f"{HANDOFF}?ticket={ticket}")
        return _page("Continue in your browser",
                     "<p>Google does not allow its sign-in inside apps, so it continues in your web browser.</p>"
                     f'<p><a class="button" href="{link}" target="_blank" rel="noopener noreferrer">'
                     "Open Google sign-in in your browser</a></p>"
                     "<p>This link works once, for a few minutes. When your browser says you are signed in, "
                     "close this window and return to your agent conversation.</p>")
    response = _redirect(auth.url)
    browser = _bind_browser(response, auth.state, origin)
    _pending[auth.state] = _Pending(now + TTL, browser, _digest(token), auth, origin, epoch=grant.sign_out_epoch())
    return response


@router.get("/handoff")
async def handoff(request: Request, ticket: str = ""):
    """The system browser's way in on the desktop path: redeem the one-time
    ticket (loopback only), bind the flow to this browser, go to Google."""
    from app.core import desktop_listener
    from app.core.owner_auth import loopback_address

    request.scope["query_string"] = b""
    if not loopback_address(request):
        raise HTTPException(403, "This sign-in link works only on the computer running the desktop app.")
    if desktop_listener.matches(request.headers.get(desktop_listener.HEADER)):
        # Opened inside the app: Google refuses embedded browsers. Keep the
        # ticket for the system browser.
        return _page("Open this in your browser", f"<p>{html.escape(IN_APP)}</p>", status=409)
    now = time.monotonic()
    key = _digest(ticket) if ticket else ""
    entry = _tickets.get(key) if key else None
    pending = _pending.get(entry[0]) if entry is not None and entry[1] > now else None
    if (pending is None or not pending.desktop or pending.browser is not None or pending.expires <= now
            or pending.epoch != grant.sign_out_epoch()):
        if entry is not None:
            del _tickets[key]  # spent, expired or signed out: it can never work
        return _page("Google sign-in", f"<p>{html.escape(EXPIRED)}</p>", status=400)
    if _web_origin(str(request.base_url)) != pending.return_origin:
        # Checked before the ticket is spent: a request from another loopback
        # origin cannot burn it for the browser the app opened.
        return _page("Google sign-in", f"<p>{html.escape(EXPIRED)}</p>", status=400)
    # Spent before any await: a second redemption finds nothing.
    del _tickets[key]
    response = _redirect(pending.request.url)
    pending.browser = _bind_browser(response, pending.request.state, pending.return_origin)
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


def _callback_allowed(request: Request, pending: _Pending, owner: str | None) -> bool:
    if pending.desktop:
        # The system browser: no app credential. The redeemed ticket stands in
        # for the owner; the origin must still be the loopback one it started on.
        from app.core.owner_auth import loopback_address

        return loopback_address(request) and _web_origin(str(request.base_url)) == pending.return_origin
    return (owner is not None and pending.owner is not None
            and secrets.compare_digest(_digest(owner), pending.owner)
            and _origin(request) == pending.return_origin)


@router.get("/callback")
async def callback(request: Request, state: str = "", code: str = "", error: str = "",
                   owner: str | None = Depends(optional_owner)):
    # A public return address, not an authorization bypass: the single-use
    # state, its HttpOnly browser binding, and either the owner credential
    # that started it or (desktop path) its redeemed ticket, plus the return
    # origin, are all required.
    request.scope["query_string"] = b""
    pending = _pending.get(state) if state else None
    if pending is not None and pending.expires <= time.monotonic():
        del _pending[state]
        pending = None
    browser = request.cookies.get(COOKIE_PREFIX + state[:16], "") if state else ""
    if (pending is None or not browser or pending.browser is None
            or not secrets.compare_digest(_digest(browser), pending.browser)
            or pending.epoch != grant.sign_out_epoch()
            or not _callback_allowed(request, pending, owner)):
        raise HTTPException(400, EXPIRED)
    # Consume before any await: a replayed callback finds nothing.
    del _pending[state]
    if error or not code:
        return _done(state, "Google sign-in did not complete", "The sign-in was cancelled at Google. "
                     "Nothing was changed.")
    try:
        from app.core.config import settings

        result = await grant.complete(pending.request, code, device_id=settings.effective_instance_id or "",
                                      epoch=pending.epoch)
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
    result["sign_in_secure_here"] = _origin(request) is not None
    return result


REMOVED_HERE = "Your agent's access to Gmail, Calendar and Drive was removed on this worker."
PAIRED_LATER = "Your other paired workers lose it when they next sync."
REVOKED_AT_GOOGLE = "Google confirmed that it removed the access too."
KEPT_AT_GOOGLE = ("Your Gmail connector uses the same Google sign-in client, so access was not removed at Google: "
                  "the connector stays connected, and Google still lists this app until you remove it under "
                  "Google Account > Security > Third-party apps and services.")
NOT_REVOKED = ("Google did not confirm removing the access; to be sure, remove it under Google Account > Security > "
               "Third-party apps and services.")
NOT_SIGNED_IN = "You were not signed in to Google on this worker."


def sign_out_message(result: dict[str, Any]) -> str:
    """Only what is true after :func:`grant.sign_out` returned ``result``."""
    if not result.get("signed_out"):
        return NOT_SIGNED_IN
    if result.get("kept_at_google"):
        return " ".join((REMOVED_HERE, PAIRED_LATER, KEPT_AT_GOOGLE))
    if result.get("revoked"):
        return " ".join((REMOVED_HERE, PAIRED_LATER, REVOKED_AT_GOOGLE))
    return " ".join((REMOVED_HERE, PAIRED_LATER, NOT_REVOKED))


@router.post("/sign-out")
async def sign_out(request: Request, page: int = 0, token: str = Depends(require_admin)):
    """Delete the grant on every worker, revoking it at Google unless a Gmail
    connector shares the client. Every sign-in still waiting on this worker
    is cancelled, so an older consent tab cannot save a new grant afterwards."""
    _no_preview(request)
    from app.core.google_workspace import backend

    result = await grant.sign_out()
    _pending.clear()
    _tickets.clear()
    backend.reset()
    result["message"] = sign_out_message(result)
    if page:
        return _page("Signed out of Google", f"<p>{html.escape(result['message'])}</p>")
    return JSONResponse(result)
