"""The owner's Google Workspace grant: sign-in, storage, access tokens, sign-out.

One synced settings row, :data:`SETTING`, holds ``{client_id, refresh_token,
email, scopes, granted_at, granted_on_device}``. ``refresh_token`` is only
ever stored as an ``enc:`` envelope under this worker's data key, and sync
re-encrypts it for each worker (``app.network.policy._setting_secrets``).
The row is written at sign-in and deleted at sign-out, never on a refresh, so
workers never race to rewrite it.

The client secret is not copied here. It stays in the connector's Google app
setting (``connector_google_oauth``, entered under Settings > Plugins), and
is read from there, in memory, for each token request. A grant whose client id
no longer matches that setting needs a new sign-in.

Access tokens live only in this process's memory, keyed by a digest of the
refresh token, on the worker that uses them. Nothing here logs, returns or
raises a token, a code, a client secret or a provider response body.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
import time
import weakref
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.core.google_workspace import GoogleError, GoogleNeedsSignIn

logger = logging.getLogger(__name__)

SETTING = "google_workspace_grant"
CALLBACK = "/api/v1/google/callback"

AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"

HTTP_TIMEOUT = 30
# Refresh an access token this many seconds before Google says it expires.
REFRESH_MARGIN = 120

_G = "https://www.googleapis.com/auth/"

#: The scopes each capability needs, from Google's per-tool reference
#: (developers.google.com/workspace/*/reference/mcp, read 2026-12-11).
CAPABILITY_SCOPES: dict[str, tuple[str, ...]] = {
    "mail.read": (_G + "gmail.readonly",),
    "mail.draft": (_G + "gmail.compose",),
    # Every pinned Calendar read tool accepts calendar.readonly.
    "calendar.read": (_G + "calendar.readonly",),
    "drive.read": (_G + "drive.readonly",),
}

#: What the sign-in asks for: the least that covers the allowed tools.
#: Google's Gmail MCP guide also lists gmail.modify (labels, trash, spam) and
#: gmail.settings.basic (filters); no allowed tool needs either, so neither
#: is requested. gmail.compose covers drafts and sending a draft (the app's own
#: send, a later slice). ``openid email`` names the account.
REQUESTED_SCOPES: tuple[str, ...] = (
    "openid", "email", *(scope for needed in CAPABILITY_SCOPES.values() for scope in needed),
)

# Status sentences the agent can repeat when this worker cannot use the grant.
_PROBLEMS = {
    "no_client": ("You are signed in to Google, but this worker has no Google sign-in client to renew it "
                  "with: enter the client in Settings > Plugins > Google app on this worker."),
    "client_changed": ("You are signed in to Google with a sign-in client that is no longer the one saved "
                       "in Settings > Plugins > Google app, so sign in to Google again."),
    "unreadable": ("The saved Google sign-in cannot be read on this worker, so sign in to Google again."),
    "revoked": ("Google no longer accepts your sign-in (access was removed in your Google account, or it "
                "expired), so sign in to Google again."),
}


@dataclass(frozen=True)
class Grant:
    """A stored grant, decrypted in memory. Internal only."""

    client_id: str
    refresh_token: str = field(repr=False)
    email: str = ""
    scopes: tuple[str, ...] = ()
    granted_at: str = ""
    granted_on_device: str = ""


# ─── fake endpoints for the dev loop ──────────────────────────────────────────


def dev_base() -> str | None:
    """A fake Google origin for a disposable dev instance, or ``None``.

    Only on the dev loop's own throwaway data (``disposable_preview_data``),
    and only ``http://127.0.0.1:<port>`` written to ``fake-google-url`` next to
    the launcher's marker: a real install never reads it, and a real grant is
    never sent anywhere but Google.
    """
    try:
        from app.preview_run import disposable_preview_data

        if not disposable_preview_data():
            return None
        from app.core.config import settings

        raw = (settings.effective_data_dir.resolve().parent / "fake-google-url").read_text().strip()
    except (OSError, ValueError, ImportError):
        return None
    parts = urlsplit(raw)
    try:
        port = parts.port
    except ValueError:
        return None
    if (parts.scheme == "http" and parts.hostname == "127.0.0.1" and port
            and not parts.username and not parts.password and parts.path in ("", "/")
            and not parts.query and not parts.fragment):
        return f"http://127.0.0.1:{port}"
    return None


def endpoints() -> dict[str, str]:
    base = dev_base()
    if base:
        return {"authorize": base + "/o/oauth2/v2/auth", "token": base + "/token",
                "revoke": base + "/revoke", "userinfo": base + "/v1/userinfo"}
    return {"authorize": AUTHORIZE_URL, "token": TOKEN_URL, "revoke": REVOKE_URL, "userinfo": USERINFO_URL}


def http_client() -> httpx.AsyncClient:
    """The one HTTP client factory for Google (tests replace it)."""
    return httpx.AsyncClient(timeout=HTTP_TIMEOUT, follow_redirects=False)


def _oauth_config():
    from app.core.plugin_oauth import OAuthConfig

    ends = endpoints()
    return OAuthConfig(plugin_id="", service="google-workspace", service_url="",
                       authorize_url=ends["authorize"], token_url=ends["token"],
                       scopes=REQUESTED_SCOPES, revoke_url=ends["revoke"])


# ─── storage ──────────────────────────────────────────────────────────────────


def _row() -> tuple[dict[str, Any] | None, bool]:
    """The stored row and whether the WHOLE value was sealed.

    Two shapes are read: this build's (JSON with a sealed ``refresh_token``
    leaf) and the one a peer that predates this setting's nested secrets
    stores (the whole value sealed as one ``enc:`` envelope around plain
    JSON). Raises :class:`GoogleNeedsSignIn` (``unreadable``) for a whole
    value this worker cannot decrypt."""
    from app.core import encryption
    from app.db import database

    value = database.get_system_setting(SETTING)
    if not value:
        return None, False
    whole = encryption.is_encrypted(value)
    if whole:
        try:
            value = encryption.decrypt_value(value)
        except (RuntimeError, ValueError, TypeError):
            raise GoogleNeedsSignIn("unreadable") from None
    try:
        data = json.loads(value)
    except ValueError:
        return None, False
    return (data, whole) if isinstance(data, dict) else (None, False)


def _raw() -> dict[str, Any] | None:
    try:
        return _row()[0]
    except GoogleNeedsSignIn:
        return None


def load() -> Grant | None:
    """The stored grant, or ``None`` when signed out. Raises
    :class:`GoogleNeedsSignIn` (``unreadable``) for a row this worker cannot
    decrypt or parse."""
    from app.core import encryption

    data, whole = _row()
    if data is None:
        return None
    sealed = data.get("refresh_token")
    try:
        if whole and isinstance(sealed, str) and sealed and not encryption.is_encrypted(sealed):
            token = sealed  # inside a whole-value envelope: sealed at rest already
        elif not isinstance(sealed, str) or not encryption.is_encrypted(sealed):
            raise ValueError("refresh token is not sealed")
        else:
            token = encryption.decrypt_value(sealed)
    except (RuntimeError, ValueError, TypeError):
        raise GoogleNeedsSignIn("unreadable") from None
    scopes = data.get("scopes")
    return Grant(
        client_id=str(data.get("client_id") or ""), refresh_token=token,
        email=str(data.get("email") or ""),
        scopes=tuple(s for s in scopes if isinstance(s, str)) if isinstance(scopes, list) else (),
        granted_at=str(data.get("granted_at") or ""),
        granted_on_device=str(data.get("granted_on_device") or ""))


def save(grant: Grant) -> None:
    """Write the row (sign-in only). The refresh token is sealed first."""
    from app.core import encryption
    from app.db import database

    value = {"client_id": grant.client_id, "refresh_token": encryption.encrypt_value(grant.refresh_token),
             "email": grant.email, "scopes": list(grant.scopes), "granted_at": grant.granted_at,
             "granted_on_device": grant.granted_on_device}
    database.set_system_setting(SETTING, json.dumps(value, separators=(",", ":")))


def delete() -> bool:
    from app.db import database

    return database.delete_system_setting(SETTING)


def _client_config() -> dict[str, str]:
    """The connector's Google client, decrypted in memory. ``{}`` when the
    credential store is locked."""
    from app.api.connector_oauth import app_config

    try:
        return app_config()
    except (RuntimeError, ValueError):
        return {}


def _client(grant: Grant):
    """The OAuth client this grant was issued to, with its secret from the
    connector's Google app setting. Raises :class:`GoogleNeedsSignIn`."""
    from app.core.plugin_oauth import OAuthClient

    config = _client_config()
    if not config.get("client_id") or not config.get("client_secret"):
        raise GoogleNeedsSignIn("no_client")
    if config["client_id"] != grant.client_id:
        raise GoogleNeedsSignIn("client_changed")
    return OAuthClient(config["client_id"], config["client_secret"])


def capabilities_for(scopes: tuple[str, ...] | list[str]) -> list[str]:
    granted = set(scopes)
    return [name for name, needed in CAPABILITY_SCOPES.items() if granted.issuperset(needed)]


def status() -> dict[str, Any]:
    """The owner's Google sign-in on this worker. Never a secret.

    ``stored``: a grant row exists here (whatever its state).
    ``signed_in`` (and its older name ``usable``): the access works on this
    worker; only then are ``scopes``, ``capabilities`` and
    ``missing_capabilities`` listed. A stored grant this worker cannot use
    (no client to renew with, a changed client, unreadable, or one Google
    confirmed it no longer accepts) carries ``problem`` and a ``message``
    saying to sign in again, and lists no capability."""
    config = _client_config()
    configured = bool(config.get("client_id") and config.get("client_secret"))
    try:
        grant = load()
    except GoogleNeedsSignIn:
        data = _raw() or {}
        return {"stored": True, "signed_in": False, "usable": False, "problem": "unreadable",
                "message": _PROBLEMS["unreadable"], "email": str(data.get("email") or ""), "scopes": [],
                "capabilities": [], "missing_capabilities": [], "client_configured": configured}
    if grant is None:
        return {"stored": False, "signed_in": False, "usable": False, "email": "", "scopes": [], "capabilities": [],
                "missing_capabilities": [], "client_configured": configured,
                "message": "You are not signed in to Google." if configured else
                ("You are not signed in to Google, and no Google sign-in client is entered yet "
                 "(Settings > Plugins > Google app).")}
    problem = None
    if not configured:
        problem = "no_client"
    elif config["client_id"] != grant.client_id:
        problem = "client_changed"
    elif _digest(grant.refresh_token) in _refused:
        problem = "revoked"
    # A stored grant is not working access: when this worker cannot use it,
    # no capability is listed, so nothing says what the agent "can" do.
    works = problem is None
    capabilities = capabilities_for(grant.scopes) if works else []
    missing = [name for name in CAPABILITY_SCOPES if name not in capabilities] if works else []
    result: dict[str, Any] = {
        "stored": True, "signed_in": works, "usable": works, "email": grant.email,
        "scopes": list(grant.scopes) if works else [], "capabilities": capabilities,
        "missing_capabilities": missing, "granted_at": grant.granted_at,
        "granted_on_device": grant.granted_on_device, "client_configured": configured,
    }
    if problem:
        result["problem"], result["message"] = problem, _PROBLEMS[problem]
    else:
        result["message"] = f"Signed in to Google as {grant.email or 'an unnamed account'}."
    return result


def fingerprint(state: dict[str, Any] | None = None) -> str:
    """A digest naming one sign-in (not a secret): changes with a new grant."""
    state = state if state is not None else status()
    material = json.dumps([state.get("email"), state.get("granted_at"), sorted(state.get("scopes") or [])])
    return hashlib.sha256(material.encode()).hexdigest()[:16]


# ─── access tokens (memory only) ──────────────────────────────────────────────

# digest(refresh token) -> (access token, expires at, epoch seconds)
_tokens: dict[str, tuple[str, float]] = {}
# Bumped by every sign-out on this worker; a sign-in started before it is
# cancelled (``app.api.google_signin``). A sign-in's save checks it and
# writes the row as ONE step under ``_store_lock``, and a sign-out raises it
# and deletes the row as one step under the same lock, so a save either
# lands before the delete (which removes it) or sees the new count and
# writes nothing.
_sign_out_epoch = 0
_store_lock = threading.Lock()
# Digests of refresh tokens Google CONFIRMED it no longer accepts
# (``invalid_grant``) on this worker. Timeouts and 5xx never land here; a new
# sign-in brings a new refresh token and so a new digest.
_refused: set[str] = set()
_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()


def _lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _locks.get(loop)
    if lock is None:
        lock = _locks[loop] = asyncio.Lock()
    return lock


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def sign_out_epoch() -> int:
    """How many sign-outs this process has seen."""
    return _sign_out_epoch


def forget_tokens() -> None:
    _tokens.clear()


def _map_oauth_error(exc: Exception) -> GoogleError:
    reason = getattr(exc, "reason", "")
    if reason in ("refused", "needs_sign_in"):
        return GoogleNeedsSignIn("refused")
    return GoogleError("unavailable" if reason == "unavailable" else "bad_response")


async def access_token(*, stale: str | None = None) -> str:
    """A current access token for the stored grant.

    ``stale``: a token Google just refused (401). A new one is fetched unless
    another caller already replaced it, so concurrent 401s refresh once.
    Raises :class:`GoogleNeedsSignIn` or :class:`GoogleError`.
    """
    from app.core import plugin_oauth
    from app.db.async_database import run_sync

    grant = await run_sync(load)
    if grant is None:
        raise GoogleNeedsSignIn()
    key = _digest(grant.refresh_token)
    if key in _refused:
        raise GoogleNeedsSignIn("revoked")
    async with _lock():
        cached = _tokens.get(key)
        if cached and (stale is None or cached[0] != stale) and cached[1] - REFRESH_MARGIN > time.time():
            return cached[0]
        client = await run_sync(_client, grant)
        previous = plugin_oauth.TokenSet(access_token="-", refresh_token=grant.refresh_token,
                                         scopes=grant.scopes)
        try:
            async with http_client() as http:
                tokens = await plugin_oauth.refresh_tokens(_oauth_config(), client, previous, http=http)
        except plugin_oauth.PluginOAuthError as exc:
            if exc.reason in ("refused", "needs_sign_in"):
                _tokens.pop(key, None)
            if exc.invalid_grant:
                # Confirmed: the owner removed access, or the grant expired.
                _refused.add(key)
                logger.info("Google no longer accepts the Workspace sign-in on this worker")
                raise GoogleNeedsSignIn("revoked") from None
            raise _map_oauth_error(exc) from None
        expires = tokens.expires_at if tokens.expires_at is not None else time.time() + 3000
        # One grant per install: drop tokens of an older sign-in.
        _tokens.clear()
        _tokens[key] = (tokens.access_token, expires)
        return tokens.access_token


# ─── sign-in and sign-out ─────────────────────────────────────────────────────


def start(redirect_uri: str):
    """Build Google's authorize request for the connector's client. Returns a
    ``plugin_oauth.AuthorizationRequest`` (state and PKCE verifier stay on
    this worker). Raises :class:`GoogleNeedsSignIn` (``no_client``) or
    ``plugin_oauth.PluginOAuthError`` (``invalid_redirect``/``invalid_client``)."""
    from app.core import plugin_oauth

    config = _client_config()
    if not config.get("client_id") or not config.get("client_secret"):
        raise GoogleNeedsSignIn("no_client")
    client = plugin_oauth.OAuthClient(config["client_id"], config["client_secret"])
    return plugin_oauth.start_sign_in(_oauth_config(), client, redirect_uri)


async def _email(http: httpx.AsyncClient, token: str) -> str:
    try:
        response = await http.get(endpoints()["userinfo"], headers={"Authorization": "Bearer " + token})
    except httpx.HTTPError:
        raise GoogleError("unavailable") from None
    if response.status_code != 200 or len(response.content) > 64 * 1024:
        raise GoogleError("bad_response")
    try:
        email = response.json().get("email")
    except (ValueError, AttributeError):
        raise GoogleError("bad_response") from None
    if not isinstance(email, str) or "@" not in email or len(email) > 320:
        raise GoogleError("bad_response")
    return email


async def complete(auth, code: str, *, device_id: str = "", epoch: int | None = None) -> dict[str, Any]:
    """Exchange ``code`` for the started request ``auth``, name the account,
    store the grant and seed the in-memory access token. Returns
    :func:`status`. Raises :class:`GoogleError` (fixed wording).

    ``epoch``: :func:`sign_out_epoch` when the sign-in started; a sign-out
    since then (even during the exchange) means nothing is saved."""
    from app.core import plugin_oauth
    from app.db.async_database import run_sync

    config = await run_sync(_client_config)
    if config.get("client_id") != auth.client_id or not config.get("client_secret"):
        raise GoogleNeedsSignIn("client_changed")
    client = plugin_oauth.OAuthClient(config["client_id"], config["client_secret"])
    try:
        async with http_client() as http:
            tokens = await plugin_oauth.exchange_code(
                _oauth_config(), client, code=code, code_verifier=auth.code_verifier,
                redirect_uri=auth.redirect_uri, http=http)
            if not tokens.refresh_token:
                # Google sends one only with access_type=offline on a consent screen.
                raise GoogleError("bad_response")
            email = await _email(http, tokens.access_token)
    except plugin_oauth.PluginOAuthError as exc:
        raise _map_oauth_error(exc) from None
    grant = Grant(client_id=client.client_id, refresh_token=tokens.refresh_token, email=email,
                  scopes=tuple(tokens.scopes), granted_at=datetime.now(timezone.utc).isoformat(),
                  granted_on_device=device_id)
    if not await run_sync(_save_unless_signed_out, grant, epoch):
        raise GoogleError("signed_out_meanwhile")
    _tokens.clear()
    _refused.clear()
    _tokens[_digest(grant.refresh_token)] = (
        tokens.access_token, tokens.expires_at if tokens.expires_at is not None else time.time() + 3000)
    return await run_sync(status)


def _save_unless_signed_out(grant: Grant, epoch: int | None) -> bool:
    """Write ``grant`` only if no sign-out happened since ``epoch`` (blocking).
    The check and the write are one step against :func:`_sign_out_and_take`."""
    with _store_lock:
        if epoch is not None and epoch != _sign_out_epoch:
            return False
        save(grant)
        return True


def _sign_out_and_take() -> tuple[bool, Grant | None]:
    """Raise the sign-out count, read the grant and delete its row as one
    step (blocking): a save that was under way has either landed (and is
    returned here to be revoked) or will see the new count and write
    nothing. Returns (row removed, the grant it held or None)."""
    global _sign_out_epoch
    with _store_lock:
        _sign_out_epoch += 1
        try:
            taken = load()
        except GoogleNeedsSignIn:
            taken = None  # unreadable here: nothing to revoke, still remove it
        return delete(), taken


def connector_shares_client(client_id: str) -> bool:
    """Whether a Gmail connector holds a sign-in from the same Google client.

    Google revokes every token of a Cloud project together, so revoking the
    Workspace grant would also cut off that connector while its row still
    says connected."""
    from app.db import database

    if not client_id:
        return False
    for row in database.get_all_connectors():
        config = row.get("config") if isinstance(row, dict) else None
        if (row.get("type") == "gmail" and isinstance(config, dict)
                and config.get("client_id") == client_id and config.get("refresh_token")):
            return True
    return False


async def sign_out() -> dict[str, Any]:
    """Delete the row (the deletion syncs) and cancel every sign-in under
    way, as one step (:func:`_sign_out_and_take`), then revoke the refresh
    token the row held at Google and forget the access tokens. A failed
    delete raises before anything is revoked, so it can be retried; a revoke
    Google does not accept still leaves the grant removed.

    When a Gmail connector is signed in with the same Google client, the
    grant is removed here WITHOUT revoking it at Google (``kept_at_google``):
    Google's revoke would also end the connector's sign-in."""
    from app.core import plugin_oauth
    from app.db.async_database import run_sync

    removed, grant = await run_sync(_sign_out_and_take)
    _tokens.clear()
    revoked = kept = False
    if grant is not None:
        kept = await run_sync(connector_shares_client, grant.client_id)
        if not kept:
            async with http_client() as http:
                revoked = await plugin_oauth.revoke_token(
                    _oauth_config(), plugin_oauth.OAuthClient(grant.client_id), grant.refresh_token, http=http)
            if not revoked:
                logger.warning("Google did not confirm revoking the Workspace sign-in; it is removed here anyway")
    return {"signed_out": removed, "revoked": revoked, "kept_at_google": kept}
