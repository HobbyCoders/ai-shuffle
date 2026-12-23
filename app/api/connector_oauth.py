"""Gmail account authorization: admin-initiated OAuth with PKCE and browser binding.

The Google client is one setting shared by paired workers and by every address
they are opened at, so a sign-in returns to the address it was started from,
never to the one the client happened to be saved at.

Google refuses its sign-in in embedded browsers. In the desktop app the
sign-in window therefore shows a one-time link (:data:`HANDOFF`) that opens in
the system browser, as ``app.api.google_signin`` does, and waits for the
outcome at ``/result`` to hand it to the page that opened it.
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import secrets
import time
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from app.api.auth import require_admin
from app.api.google_signin import IN_APP, TICKET_TTL, _desktop_app, _page
from app.api.return_origin import request_origin
from app.core import encryption
from app.db import database
from app.db.async_database import run_sync

router = APIRouter(prefix="/oauth/google", tags=["Connectors"])
CALLBACK = "/api/v1/connectors/oauth/google/callback"
DESKTOP = "/api/v1/connectors/oauth/google/desktop"
HANDOFF = "/api/v1/connectors/oauth/google/handoff"
RESULT = "/api/v1/connectors/oauth/google/result"
SCOPE = "https://www.googleapis.com/auth/gmail.modify"
SETTING = "connector_google_oauth"
TTL = 600
EXPIRED = "This Google sign-in has expired or belongs to another browser. Start again from Plugins."
INSECURE = ("Google only accepts a sign-in from a secure address. Open AI Shuffle at its HTTPS address, or in the "
            "desktop app, and connect Gmail there.")
_pending: dict[str, dict] = {}
# Outcomes the desktop app's window has yet to read: state -> {"expires",
# "message"}; "message" is None while the callback is still saving.
_results: dict[str, dict] = {}


class GoogleApp(BaseModel):
    client_id: str = Field(min_length=1, max_length=512)
    client_secret: str = Field(min_length=1, max_length=1024)
    redirect_uri: str = Field(max_length=2048)


class GoogleOptions(BaseModel):
    labels: str = "INBOX"
    watch_inbox: bool = False
    enabled_action_categories: str | list[str] = ""
    poll_interval_seconds: int = Field(default=60, ge=15, le=86400)
    max_results: int = Field(default=20, ge=1, le=100)


class StartAccount(BaseModel):
    options: GoogleOptions = Field(default_factory=GoogleOptions)
    name: str = Field(default="", max_length=200)
    connector_id: str | None = None


def app_config() -> dict:
    raw = database.get_system_setting(SETTING)
    config = json.loads(raw) if raw else {}
    if config.get("client_secret"):
        config["client_secret"] = encryption.decrypt_value(config["client_secret"])
    return {
        "client_id": os.getenv("SHUFFLE_GOOGLE_CLIENT_ID") or config.get("client_id", ""),
        "client_secret": os.getenv("SHUFFLE_GOOGLE_CLIENT_SECRET") or config.get("client_secret", ""),
    }


def return_address(origin: str | None) -> str:
    """Where a sign-in started at ``origin`` returns: the host's fixed address
    if its environment sets one, else ``origin``'s own callback. ``""`` when
    Google would not accept it or it is not ``origin``'s."""
    uri = os.getenv("SHUFFLE_GOOGLE_REDIRECT_URI") or (origin + CALLBACK if origin else "")
    try:
        _validate_redirect(uri, origin)
    except ValueError:
        return ""
    return uri


def _origin(uri: str) -> str:
    parts = urlsplit(uri)
    return f"{parts.scheme}://{parts.netloc}"


def _validate_redirect(uri: str, origin: str | None) -> None:
    # origin: request_origin(), None when this request has no trusted origin.
    parsed = urlsplit(uri)
    if (_origin(uri) != origin or parsed.path != CALLBACK or parsed.query or parsed.fragment
            or parsed.username or parsed.password
            or (parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}))):
        raise ValueError("Use this app's HTTPS origin (or localhost) and the displayed callback path for the Google redirect URI")


@router.get("/status")
async def status(request: Request, token: str = Depends(require_admin)):
    config = await run_sync(app_config)
    origin = request_origin(request)
    return {"configured": all(config.values()), "client_id": config["client_id"],
            "redirect_uri": return_address(origin), "suggested_redirect_uri": origin + CALLBACK if origin else "",
            "environment_managed": any(os.getenv(k) for k in ("SHUFFLE_GOOGLE_CLIENT_ID", "SHUFFLE_GOOGLE_CLIENT_SECRET", "SHUFFLE_GOOGLE_REDIRECT_URI"))}


@router.put("/app")
async def configure(data: GoogleApp, request: Request, token: str = Depends(require_admin)):
    try:
        _validate_redirect(data.redirect_uri, request_origin(request))
        if any(os.getenv(k) for k in ("SHUFFLE_GOOGLE_CLIENT_ID", "SHUFFLE_GOOGLE_CLIENT_SECRET", "SHUFFLE_GOOGLE_REDIRECT_URI")):
            raise ValueError("Google app settings are managed by this host's environment")
        def persist():
            # redirect_uri is stored for paired workers on older versions,
            # which still read it; this version never does.
            config = data.model_dump()
            config["client_secret"] = encryption.encrypt_value(config["client_secret"])
            database.set_system_setting(SETTING, json.dumps(config))
        await run_sync(persist)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except RuntimeError:
        raise HTTPException(409, "Credential storage is locked. Complete local credential recovery before saving Google app settings.")
    return {"configured": True}


@router.post("/start")
async def start(data: StartAccount, request: Request, token: str = Depends(require_admin)):
    from app.core.connector_packages import require_installed
    try:
        config = await run_sync(app_config)
        if not all(config.values()):
            raise ValueError("An administrator must configure a Google OAuth app for this installation first")
        redirect_uri = return_address(request_origin(request))
        if not redirect_uri:
            raise ValueError(INSECURE)
        await run_sync(require_installed, "gmail")
        if data.connector_id:
            row = await run_sync(database.get_connector, data.connector_id)
            if not row or row["type"] != "gmail":
                raise ValueError("Gmail connection not found")
            from app.core.config import settings
            if row.get("runner_id") not in (None, settings.effective_instance_id):
                raise ValueError("Reconnect this account on the host that runs it")
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    now = time.monotonic()
    for waiting in (_pending, _results):
        for key in list(waiting):
            if waiting[key]["expires"] <= now:
                del waiting[key]
    if len(_pending) >= 128:
        raise HTTPException(429, "Too many pending sign-ins. Try again in a few minutes.")
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    pending = _pending[state] = {
        "expires": now + TTL, "browser": None, "desktop": _desktop_app(request), "verifier": verifier,
        "app": {**config, "redirect_uri": redirect_uri}, "name": data.name, "connector_id": data.connector_id,
        "options": data.options.model_dump()}
    pending["url"] = "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
        "client_id": config["client_id"], "redirect_uri": redirect_uri, "response_type": "code",
        "scope": SCOPE, "access_type": "offline", "prompt": "consent", "include_granted_scopes": "true",
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256"})
    if pending["desktop"]:
        response = JSONResponse({"authorization_url": f"{DESKTOP}?state={state}", "flow_id": state})
    else:
        response = JSONResponse({"authorization_url": pending["url"], "flow_id": state})
        _bind_browser(response, state, pending)
    response.headers["Cache-Control"] = "no-store"
    return response


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _bind_browser(response, state: str, pending: dict) -> None:
    """Tie the flow to the browser that receives ``response``."""
    browser = secrets.token_urlsafe(32)
    pending["browser"] = _digest(browser)
    response.set_cookie("gmail_oauth_" + state[:16], browser, httponly=True,
                        secure=pending["app"]["redirect_uri"].startswith("https:"), samesite="lax", max_age=TTL,
                        path=CALLBACK)


def _message(state: str, connector_id: str | None = None, error: str | None = None) -> dict:
    return {"type": "connector-oauth", "flow_id": state, "connector_id": connector_id, "error": error}


def _script_json(value) -> str:
    return json.dumps(value).replace("<", "\\u003c")


@router.get("/desktop")
async def desktop_page(request: Request, state: str = "", token: str = Depends(require_admin)):
    """The desktop app's sign-in window: a one-time link for the system
    browser. It polls for the outcome and passes it to the page that opened it."""
    now = time.monotonic()
    pending = _pending.get(state)
    if not pending or not pending["desktop"] or pending["browser"] is not None or pending["expires"] <= now:
        return _page("Google sign-in", f"<p>{html.escape(EXPIRED)}</p>", status=400)
    ticket = secrets.token_urlsafe(32)
    pending["ticket"], pending["ticket_expires"] = _digest(ticket), now + TICKET_TTL
    return _page("Continue in your browser",
                 "<p>Google does not allow its sign-in inside apps, so it continues in your web browser.</p>"
                 f'<p><a class="button" href="{html.escape(f"{HANDOFF}?ticket={ticket}")}" target="_blank" '
                 'rel="noopener noreferrer">Open Google sign-in in your browser</a></p>'
                 "<p>The link works once, for a few minutes. This window closes by itself when you have signed in.</p>"
                 "<script>(async()=>{for(;;){await new Promise(r=>setTimeout(r,1500));let result=null;"
                 f"try{{const r=await fetch({_script_json(f'{RESULT}?state={state}')},{{cache:'no-store'}});"
                 "if(r.ok)result=(await r.json()).result;}catch{}"
                 "if(result){if(window.opener)window.opener.postMessage(result,location.origin);"
                 # The opener closes this window; the timer covers one that is gone.
                 "setTimeout(()=>window.close(),1000);return;}}})();</script>")


@router.get("/handoff")
async def handoff(request: Request, ticket: str = ""):
    """The system browser redeems the desktop link once, on this computer only:
    the flow is bound to that browser, which goes on to Google."""
    from app.core import desktop_listener
    from app.core.owner_auth import loopback_address

    request.scope["query_string"] = b""
    if not loopback_address(request):
        raise HTTPException(403, "This sign-in link works only on the computer running the desktop app.")
    if desktop_listener.matches(request.headers.get(desktop_listener.HEADER)):
        return _page("Open this in your browser", f"<p>{html.escape(IN_APP)}</p>", status=409)
    now, key = time.monotonic(), _digest(ticket)
    state = next((s for s, p in _pending.items() if p.get("ticket") == key), None)
    pending = _pending.get(state) if state else None
    # The origin is checked before the ticket is spent, so a request under
    # another loopback name cannot use up the browser's link.
    if (not pending or min(pending["expires"], pending["ticket_expires"]) <= now
            or request_origin(request) != _origin(pending["app"]["redirect_uri"])):
        return _page("Google sign-in", f"<p>{html.escape(EXPIRED)}</p>", status=400)
    del pending["ticket"]
    response = RedirectResponse(pending["url"], status_code=303)
    _bind_browser(response, state, pending)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@router.get("/result")
async def result(state: str = "", token: str = Depends(require_admin)):
    """The outcome of a desktop sign-in for the app's window, ``null`` until
    there is one. Never a secret."""
    now = time.monotonic()
    waiting = _results.get(state) or _pending.get(state)
    if not waiting or waiting["expires"] <= now:
        return {"result": _message(state, error=EXPIRED)}
    return {"result": waiting.get("message")}


async def _credentials(pending: dict, code: str) -> dict:
    app = pending["app"]
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        response = await client.post("https://oauth2.googleapis.com/token", data={
            "client_id": app["client_id"], "client_secret": app["client_secret"], "code": code,
            "code_verifier": pending["verifier"], "redirect_uri": app["redirect_uri"], "grant_type": "authorization_code"})
        response.raise_for_status()
        tokens = response.json()
        if SCOPE not in tokens.get("scope", "").split():
            raise ValueError("Google did not grant the required Gmail permission")
        if not tokens.get("refresh_token"):
            raise ValueError("Google did not return offline access. Remove this app's access in your Google account and connect again.")
        profile = await client.get("https://gmail.googleapis.com/gmail/v1/users/me/profile",
                                   headers={"Authorization": "Bearer " + tokens["access_token"]})
        profile.raise_for_status()
        email = profile.json()["emailAddress"]
    return {"client_id": app["client_id"], "client_secret": app["client_secret"],
            "refresh_token": tokens["refresh_token"], "email_address": email, "oauth_managed": True}


def _callback_page(state: str, origin: str, *, connector_id: str | None = None, error: str | None = None):
    # No code, access token, refresh token, or client secret enters this page.
    message = _message(state, connector_id, error)
    back = '<a href="/">Return to AI Shuffle</a>'
    if state in _results:
        # Started in the desktop app: its window is waiting for the outcome,
        # and its worker does not serve the app to this browser.
        _results[state]["message"] = message
        back = ""
    payload = _script_json(message)
    target = _script_json(origin)
    title = "Google account connected" if connector_id else "Google sign-in did not complete"
    response = HTMLResponse(f'<!doctype html><meta charset="utf-8"><meta name="referrer" content="no-referrer"><title>{title}</title><h1>{title}</h1><p>You can close this window and return to Plugins.</p>{back}<script>if(window.opener){{window.opener.postMessage({payload},{target});window.close();}}</script>')
    response.delete_cookie("gmail_oauth_" + state[:16], path=CALLBACK)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@router.get("/callback")
async def callback(request: Request, state: str = "", code: str = "", error: str = ""):
    # This is a public OAuth callback, not a local-owner authorization bypass.
    # Both a single-use state and its HttpOnly browser binding are required.
    request.scope["query_string"] = b""
    pending = _pending.get(state)
    browser = request.cookies.get("gmail_oauth_" + state[:16], "")
    if (not pending or pending["expires"] <= time.monotonic() or not browser or not pending["browser"]
            or not secrets.compare_digest(_digest(browser), pending["browser"])
            or request_origin(request) != _origin(pending["app"]["redirect_uri"])):
        raise HTTPException(400, EXPIRED)
    # Consume before any network or database await. Replays cannot create accounts.
    del _pending[state]
    if pending["desktop"]:
        _results[state] = {"expires": time.monotonic() + TTL, "message": None}
    origin = _origin(pending["app"]["redirect_uri"])
    if error or not code:
        return _callback_page(state, origin, error="Google sign-in was cancelled. No connection was changed.")
    try:
        credentials = await _credentials(pending, code)
        from app.core.connector_service import create_connector, update_connector, decrypt_config
        from app.core.connector_packages import require_installed
        await run_sync(require_installed, "gmail")
        if pending["connector_id"]:
            row = await run_sync(database.get_connector, pending["connector_id"])
            if not row or row["type"] != "gmail":
                raise ValueError("The connection was removed while signing in")
            # Refuse a different account on reconnect: silent replacement could
            # cause existing automations to read or send another user's mail.
            saved = decrypt_config(row.get("config") or {}, "gmail")
            if saved.get("email_address") and saved["email_address"].lower() != credentials["email_address"].lower():
                raise ValueError("Choose the same Google account to reconnect, or add a separate connection")
            result = await update_connector(row["id"], config={**saved, **credentials})
            if not result:
                raise ValueError("The connection was removed while signing in")
        else:
            result = await create_connector(name=pending["name"].strip() or credentials["email_address"],
                                            connector_type="gmail", config={**pending["options"], **credentials}, events=[])
        return _callback_page(state, origin, connector_id=result["id"])
    except ValueError as exc:
        return _callback_page(state, origin, error=str(exc))
    except Exception:
        # Do not log token endpoint bodies or OAuth codes through exception reprs.
        return _callback_page(state, origin, error="Google sign-in could not be saved. Check the app configuration and try again.")
