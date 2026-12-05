"""Codex / ChatGPT-subscription OAuth — standalone port for fluid.

Ported from a production ``codex_oauth.py`` + ``codex_token_refresh.py`` with the
app/DB dependencies removed: the token bundle persists to a JSON file (default
``~/.config/fluid/codex_auth.json``, ``0600``) instead of an encrypted Postgres
row. Pure logic + outbound HTTP only; every call takes an optional ``client`` so
tests drive it with an ``httpx.MockTransport`` and never touch the network.

Mechanics (verified against openai/codex ``main``):

  * OAuth 2.0 authorization-code + PKCE (S256), with a browser-redirect variant
    and a device-code variant, both against ``https://auth.openai.com`` using the
    official Codex CLI ``client_id`` (env-overridable). Reusing that id is what
    makes this a ChatGPT *subscription* login rather than a paid API key.
  * The refresh token ROTATES on every refresh — the whole rotated bundle is
    persisted atomically; two concurrent refreshes of the same credential race to
    ``refresh_token_reused`` death, so :class:`CodexAuth` serializes with an
    ``asyncio.Lock``.
  * :class:`CodexAuth` implements the client's auth protocol: ``get_access_token``
    (proactive refresh when the 8-day interval elapsed or the JWT ``exp`` is
    within 5 min), ``on_401`` (refresh-once, skipping the POST if a peer already
    rotated), and an ``account_id`` property.
  * A bundle with an empty ``refresh_token`` is an access-only copy (what the
    benchmark adapter hands each task container): it is used until its access
    token expires and is never refreshed, so a copy can never rotate, and so
    never kill, the login it was cut from.

Reference implementations studied (NOT vendored): openai/codex ``login``,
``numman-ali/opencode-openai-codex-auth``.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import secrets
import subprocess
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode

import httpx

from fluid._filelock import file_lock
from fluid.context.screening import redact_text
from fluid.tools.child_env import scrub_child_env

logger = logging.getLogger(__name__)

# How long a refresh waits for another process's refresh of the same
# credential to finish. A refresh is one HTTP round trip.
REFRESH_LOCK_WAIT = 30.0

# Issuer / endpoints. One editable place if the undocumented backend shifts.
ISSUER = "https://auth.openai.com"
AUTHORIZE_URL = f"{ISSUER}/oauth/authorize"
TOKEN_URL = f"{ISSUER}/oauth/token"
DEVICE_USERCODE_URL = f"{ISSUER}/api/accounts/deviceauth/usercode"
DEVICE_TOKEN_URL = f"{ISSUER}/api/accounts/deviceauth/token"
DEVICE_VERIFICATION_URL = f"{ISSUER}/codex/device"
DEVICE_CALLBACK_URL = f"{ISSUER}/deviceauth/callback"

# The official Codex CLI client id, deliberately reused so the flow authenticates
# a ChatGPT subscription. Env-overridable.
_DEFAULT_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"

SCOPE = "openid profile email offline_access"

# Refresh policy thresholds.
PROACTIVE_REFRESH_AFTER_SECONDS = 8 * 24 * 3600  # 8 days since last refresh
EXP_SKEW_SECONDS = 5 * 60  # refresh when the access-token exp is within 5 min

# Refresh failure codes that are PERMANENT — the credential is dead and requires a
# fresh enrollment.
PERMANENT_FAILURE_CODES = frozenset(
    {"refresh_token_expired", "refresh_token_reused", "refresh_token_invalidated"}
)

_HTTP_TIMEOUT = 30.0

DEFAULT_TOKEN_PATH = Path.home() / ".config" / "fluid" / "codex_auth.json"


def client_id() -> str:
    """Resolve the OAuth client id (env override wins)."""
    return os.environ.get("CODEX_APP_SERVER_LOGIN_CLIENT_ID") or _DEFAULT_CLIENT_ID


# ─── result / error types ────────────────────────────────────────────────────


@dataclass
class DeviceCodeStart:
    device_code: str
    user_code: str
    verification_uri: str
    code_verifier: str
    interval: int = 5
    expires_in: int = 900


@dataclass
class AuthorizationStart:
    """A browser-redirect authorization-code start. Carry ``code_verifier`` and
    ``state`` server-side (not to the browser) until the callback exchange."""

    url: str
    code_verifier: str
    state: str
    redirect_uri: str


@dataclass
class TokenBundle:
    access_token: str
    refresh_token: str
    id_token: str | None = None
    account_id: str | None = None


class CodexAuthPending(Exception):
    """Device authorization not complete yet (poll again)."""

    def __init__(self, slow_down: bool = False):
        super().__init__("slow_down" if slow_down else "authorization_pending")
        self.slow_down = slow_down


class CodexAuthError(Exception):
    """A terminal auth error. ``is_permanent`` marks the rotating-refresh death."""

    def __init__(self, code: str, message: str | None = None):
        super().__init__(message or code)
        self.code = code

    @property
    def is_permanent(self) -> bool:
        return isinstance(self.code, str) and self.code in PERMANENT_FAILURE_CODES


# ─── PKCE ─────────────────────────────────────────────────────────────────────


def generate_pkce() -> tuple[str, str]:
    """Return ``(verifier, challenge)`` for PKCE S256."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


# ─── JWT payload (no signature verification — our own TLS exchange) ───────────


def _decode_jwt_payload(token: str) -> dict:
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return {}
        payload_b64 = parts[1]
        padding = "=" * (-len(payload_b64) % 4)
        raw = base64.urlsafe_b64decode(payload_b64 + padding)
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        logger.debug("codex_oauth: id_token payload decode failed", exc_info=True)
        return {}


def extract_account_id(id_token: str | None) -> str | None:
    """Extract the ``chatgpt_account_id`` claim from an id_token."""
    if not id_token:
        return None
    claims = _decode_jwt_payload(id_token)
    top = claims.get("chatgpt_account_id")
    if isinstance(top, str) and top:
        return top
    ns = claims.get("https://api.openai.com/auth")
    if isinstance(ns, dict):
        val = ns.get("chatgpt_account_id")
        if isinstance(val, str) and val:
            return val
    return None


def _access_token_exp(token: str | None) -> datetime | None:
    """Read the ``exp`` claim (a UNIX timestamp) from a JWT, if present."""
    if not token:
        return None
    exp = _decode_jwt_payload(token).get("exp")
    if isinstance(exp, (int, float)):
        try:
            return datetime.fromtimestamp(exp, tz=UTC)
        except (ValueError, OverflowError, OSError):
            return None
    return None


# ─── HTTP helpers ─────────────────────────────────────────────────────────────


async def _post(
    client: httpx.AsyncClient | None,
    url: str,
    *,
    data: dict | None = None,
    json_body: dict | None = None,
) -> httpx.Response:
    if client is not None:
        return await client.post(url, data=data, json=json_body, timeout=_HTTP_TIMEOUT)
    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as c:
        return await c.post(url, data=data, json=json_body)


def _safe_json(resp: httpx.Response) -> dict:
    try:
        obj = resp.json()
        return obj if isinstance(obj, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _error_code(body: dict) -> tuple[str | None, str | None]:
    err = body.get("error")
    if isinstance(err, dict):
        code = err.get("code") or err.get("type")
        return (code if isinstance(code, str) and code else None), err.get("message")
    if isinstance(err, str) and err:
        return err, body.get("error_description")
    return None, None


def _bundle_from_token_response(
    body: dict, *, prior_refresh_token: str | None = None
) -> TokenBundle:
    access_token = body.get("access_token")
    if not access_token:
        raise CodexAuthError("invalid_token_response", "token response missing access_token")
    refresh_token = body.get("refresh_token") or prior_refresh_token
    if not refresh_token:
        raise CodexAuthError("invalid_token_response", "token response missing refresh_token")
    id_token = body.get("id_token")
    return TokenBundle(
        access_token=access_token,
        refresh_token=refresh_token,
        id_token=id_token,
        account_id=extract_account_id(id_token),
    )


# ─── authorization-code (browser redirect) flow ──────────────────────────────


def build_authorize_url(
    redirect_uri: str, *, client_id_override: str | None = None
) -> AuthorizationStart:
    """Build the ``/oauth/authorize`` URL for the PKCE browser-redirect flow."""
    verifier, challenge = generate_pkce()
    state = secrets.token_urlsafe(24)
    params = {
        "response_type": "code",
        "client_id": client_id_override or client_id(),
        "redirect_uri": redirect_uri,
        "scope": SCOPE,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
        "prompt": "login",
    }
    return AuthorizationStart(
        url=f"{AUTHORIZE_URL}?{urlencode(params)}",
        code_verifier=verifier,
        state=state,
        redirect_uri=redirect_uri,
    )


async def exchange_authorization_code(
    code: str,
    code_verifier: str,
    redirect_uri: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> TokenBundle:
    """PKCE authorization-code exchange → the initial token bundle."""
    resp = await _post(
        client,
        TOKEN_URL,
        data={
            "client_id": client_id(),
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": code_verifier,
            "redirect_uri": redirect_uri,
        },
    )
    if resp.status_code >= 400:
        code_err, message = _error_code(_safe_json(resp))
        raise CodexAuthError(code_err or f"http_{resp.status_code}", message)
    return _bundle_from_token_response(_safe_json(resp))


# ─── device-code flow ─────────────────────────────────────────────────────────


async def start_device_code(*, client: httpx.AsyncClient | None = None) -> DeviceCodeStart:
    """Begin the device-code flow: request a user-code."""
    verifier, _challenge = generate_pkce()
    resp = await _post(client, DEVICE_USERCODE_URL, json_body={"client_id": client_id()})
    body = _safe_json(resp)
    if resp.status_code >= 400:
        code, message = _error_code(body)
        raise CodexAuthError(code or f"http_{resp.status_code}", message)
    device_code = body.get("device_auth_id") or body.get("device_code")
    user_code = body.get("user_code")
    if not device_code or not user_code:
        raise CodexAuthError(
            "invalid_usercode_response", "usercode response missing device_auth_id/user_code"
        )
    expires_in = 900
    if body.get("expires_in"):
        expires_in = int(body["expires_in"])
    elif body.get("expires_at"):
        try:
            exp = datetime.fromisoformat(str(body["expires_at"]).replace("Z", "+00:00"))
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=UTC)
            expires_in = max(0, int((exp - datetime.now(UTC)).total_seconds()))
        except ValueError:
            pass
    return DeviceCodeStart(
        device_code=device_code,
        user_code=user_code,
        verification_uri=body.get("verification_uri") or DEVICE_VERIFICATION_URL,
        code_verifier=verifier,
        interval=int(body.get("interval") or 5),
        expires_in=expires_in,
    )


# The poll answers 403/404 while the user has not approved the code yet.
DEVICE_PENDING_STATUSES = frozenset({403, 404})


def _is_final_device_error(code: str | None) -> bool:
    """A code that ends the device sign-in even on a pending status
    (RFC 8628 ``access_denied`` / ``expired_token`` and their variants)."""
    return bool(code) and ("denied" in code or "expired" in code)


async def poll_device_code(
    device_code: str,
    code_verifier: str,
    user_code: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> TokenBundle:
    """One poll step. Raises :class:`CodexAuthPending` until authorized."""
    resp = await _post(
        client,
        DEVICE_TOKEN_URL,
        json_body={
            "client_id": client_id(),
            "device_auth_id": device_code,
            "user_code": user_code,
        },
    )
    body = _safe_json(resp)
    err_code, err_message = _error_code(body)
    if err_code:
        if "pending" in err_code:
            raise CodexAuthPending(slow_down=False)
        if "slow_down" in err_code:
            raise CodexAuthPending(slow_down=True)
    if resp.status_code in DEVICE_PENDING_STATUSES and not _is_final_device_error(err_code):
        # codex-rs (device_code_auth.rs) keeps polling on 403/404 until its
        # deadline, whatever the body says; only a code that names a denied
        # or expired authorization ends the wait here.
        raise CodexAuthPending(slow_down=False)
    if err_code:
        raise CodexAuthError(err_code, err_message)
    if resp.status_code >= 400:
        raise CodexAuthError(f"http_{resp.status_code}")

    if body.get("access_token"):
        return _bundle_from_token_response(body)

    code = body.get("authorization_code") or body.get("code")
    if not code:
        raise CodexAuthError(
            "invalid_poll_response", "authorized poll returned neither tokens nor a code"
        )
    # The device flow's PKCE pair is SERVER-minted; the success poll returns the
    # verifier bound to the code. Ours is only a fallback.
    verifier = body.get("code_verifier") or code_verifier
    return await exchange_authorization_code(code, verifier, DEVICE_CALLBACK_URL, client=client)


# ─── refresh (rotating) / revoke ─────────────────────────────────────────────


async def refresh_tokens(
    refresh_token: str,
    *,
    client: httpx.AsyncClient | None = None,
    access_token: str | None = None,
) -> TokenBundle:
    """Refresh the access token; returns the ROTATED bundle.

    A refusal's code and description are redacted against the refresh token
    and the expiring ``access_token`` before they are raised: the server may
    echo the token it rejected, and the error is logged and becomes the
    turn's terminal error, outside any stream's error redaction."""
    resp = await _post(
        client,
        TOKEN_URL,
        json_body={
            "client_id": client_id(),
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        },
    )
    if resp.status_code >= 400:
        code, message = _error_code(_safe_json(resp))
        known = (refresh_token, access_token or "")
        if code:
            code = redact_text(code, known)
        if message is not None:
            message = redact_text(str(message), known)
        raise CodexAuthError(code or f"http_{resp.status_code}", message)
    return _bundle_from_token_response(_safe_json(resp), prior_refresh_token=refresh_token)


# ─── file-backed token store + auth hook ─────────────────────────────────────


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    except (ValueError, TypeError):
        return None


@dataclass
class StoredBundle:
    """The on-disk token bundle (superset of :class:`TokenBundle` with timing)."""

    access_token: str
    refresh_token: str
    id_token: str | None = None
    account_id: str | None = None
    last_refresh: str | None = None  # ISO-8601 of the last successful refresh

    @classmethod
    def from_bundle(cls, b: TokenBundle, *, last_refresh: str | None = None) -> StoredBundle:
        return cls(
            access_token=b.access_token,
            refresh_token=b.refresh_token,
            id_token=b.id_token,
            account_id=b.account_id,
            last_refresh=last_refresh or _now_iso(),
        )


def _restrict_to_owner_windows(path: Path) -> None:
    """Best effort: leave only the current user on the file's ACL.

    POSIX modes do nothing on Windows, so the equivalent of ``0600`` is an
    ACL with inheritance removed and one grant. A failure is logged, not
    raised: a token file the user can still read beats no token file.
    """
    user = os.environ.get("USERNAME")
    if not user:
        return
    try:
        subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
            check=False, capture_output=True, timeout=10,
            env=scrub_child_env(),
        )
    except (OSError, subprocess.SubprocessError):
        logger.debug("codex_oauth: could not restrict %s", path, exc_info=True)


def save_bundle(bundle: StoredBundle, path: Path | None = None) -> Path:
    """Persist a bundle as JSON readable by the owner only.

    The bytes go to a sibling temp file opened ``0600`` from the start, are
    flushed and fsynced, then renamed over the target; a reader sees the old
    bundle or the new one, never a torn one, and the secret is never briefly
    world-readable. On Windows the ACL is restricted after the rename.
    """
    target = Path(path or DEFAULT_TOKEN_PATH)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            if sys.platform != "win32":
                # The mode argument only applies when the file is created; a
                # stale temp file left with wider permissions would otherwise
                # hold the secret world-readable until the rename.
                os.fchmod(fh.fileno(), 0o600)
            fh.write(json.dumps(asdict(bundle), indent=2))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    if sys.platform == "win32":
        _restrict_to_owner_windows(target)
    else:
        os.chmod(target, 0o600)
    return target


def load_bundle(path: Path | None = None) -> StoredBundle | None:
    """Load a bundle from JSON, or ``None`` if the file is absent/unreadable."""
    target = Path(path or DEFAULT_TOKEN_PATH)
    if not target.exists():
        return None
    try:
        raw = json.loads(target.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or not raw.get("access_token"):
        return None
    known = {f for f in StoredBundle.__dataclass_fields__}  # type: ignore[attr-defined]
    try:
        return StoredBundle(**{k: v for k, v in raw.items() if k in known})
    except TypeError:  # a required field (refresh_token) is missing
        return None


def access_token_seconds_left(bundle: StoredBundle) -> float | None:
    """Seconds until the bundle's access token expires (negative once past),
    or ``None`` when the token carries no readable ``exp``."""
    exp = _access_token_exp(bundle.access_token)
    if exp is None:
        return None
    return (exp - datetime.now(UTC)).total_seconds()


def access_only_copy(bundle: StoredBundle) -> StoredBundle:
    """The bundle without its refresh token (and id token): usable until the
    access token expires, unable to rotate the login it came from."""
    return StoredBundle(
        access_token=bundle.access_token,
        refresh_token="",
        account_id=bundle.account_id,
        last_refresh=bundle.last_refresh,
    )


def _needs_refresh(bundle: StoredBundle) -> bool:
    """Proactive-refresh window: 8-day interval elapsed OR JWT exp within 5 min."""
    now = datetime.now(UTC)
    last_refresh = _parse_iso(bundle.last_refresh)
    if last_refresh is None:
        return True
    if (now - last_refresh).total_seconds() >= PROACTIVE_REFRESH_AFTER_SECONDS:
        return True
    exp = _access_token_exp(bundle.access_token)
    if exp is not None and (exp - now).total_seconds() <= EXP_SKEW_SECONDS:
        return True
    return False


class CodexAuth:
    """File-backed Codex auth implementing the Responses client's auth protocol.

    ``get_access_token`` refreshes proactively when due; ``on_401`` forces a
    single refresh (skipping the POST if a peer already rotated the token on
    disk). Refreshes are serialized by an ``asyncio.Lock`` because the refresh
    token rotates — a concurrent double-POST trips ``refresh_token_reused``.
    """

    def __init__(
        self,
        *,
        token_path: Path | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.token_path = Path(token_path or DEFAULT_TOKEN_PATH)
        self._client = client
        self._bundle: StoredBundle | None = None
        self._lock = asyncio.Lock()

    @property
    def account_id(self) -> str | None:
        # Load the stored bundle on first read, not only on the first token
        # fetch: the cache probe reads the routing headers before the first
        # request, and a missing account id there and a present one on the
        # next call would look like a routing change.
        if self._bundle is None:
            self._bundle = load_bundle(self.token_path)
        return self._bundle.account_id if self._bundle else None

    def _ensure_loaded(self) -> StoredBundle:
        if self._bundle is None:
            self._bundle = load_bundle(self.token_path)
        if self._bundle is None:
            raise CodexAuthError(
                "not_authenticated", f"no stored Codex token at {self.token_path}"
            )
        return self._bundle

    def _lock_path(self) -> Path:
        return self.token_path.with_name(self.token_path.name + ".lock")

    async def _refresh_locked(self) -> None:
        """Rotate the credential, once per rotation across processes.

        The asyncio lock the callers hold covers this process only. A second
        fluid process refreshing the same file would POST the same refresh
        token and the server would kill the credential as reused, so the
        rotation also takes the token file's lock, and re-reads the file
        under it: a peer that rotated first has already left the new bundle
        there, and adopting it is the whole refresh.
        """
        assert self._bundle is not None
        prior = self._bundle
        loop = asyncio.get_running_loop()
        lock = file_lock(self._lock_path(), wait=REFRESH_LOCK_WAIT)
        held = await loop.run_in_executor(None, lock.__enter__)
        try:
            if not held:
                raise CodexAuthError(
                    "refresh_lock_timeout",
                    f"another process has held {self._lock_path()} for "
                    f"{REFRESH_LOCK_WAIT:g}s; not refreshing",
                )
            disk = load_bundle(self.token_path)
            if disk is not None and disk.refresh_token != prior.refresh_token:
                self._bundle = disk
                return
            new = await refresh_tokens(
                prior.refresh_token, client=self._client, access_token=prior.access_token)
            bundle = StoredBundle(
                access_token=new.access_token,
                refresh_token=new.refresh_token,
                id_token=new.id_token or prior.id_token,
                # A refresh response may omit the id_token → keep the prior account id.
                account_id=new.account_id or prior.account_id,
                last_refresh=_now_iso(),
            )
            self._bundle = bundle
            save_bundle(bundle, self.token_path)
        finally:
            lock.__exit__(None, None, None)

    async def get_access_token(self) -> str:
        async with self._lock:
            bundle = self._ensure_loaded()
            if not bundle.refresh_token:
                # Access-only copy: never refreshed (see the module docstring).
                left = access_token_seconds_left(bundle)
                if left is not None and left <= 0:
                    raise CodexAuthError(
                        "access_token_expired",
                        f"the access token in {self.token_path} has expired and "
                        "this copy has no refresh token; start the run again "
                        "with a fresh copy",
                    )
                return bundle.access_token
            if _needs_refresh(bundle):
                await self._refresh_locked()
            assert self._bundle is not None
            return self._bundle.access_token

    async def fresh_bundle(self, min_seconds: float) -> StoredBundle:
        """The stored bundle, refreshed first when its access token has less
        than ``min_seconds`` left (or no readable expiry).

        Re-reads the file each call, and refreshes under the same file lock
        as every other holder of this path, so callers in one or several
        processes share one rotation. Raises when even a just-refreshed
        token has less than ``min_seconds`` left (the server's access-token
        lifetime is shorter than the caller needs).
        """
        async with self._lock:
            self._bundle = load_bundle(self.token_path)
            bundle = self._ensure_loaded()
            if not bundle.refresh_token:
                raise CodexAuthError(
                    "refresh_unavailable",
                    f"{self.token_path} has no refresh token; sign in again",
                )
            left = access_token_seconds_left(bundle)
            if left is None or left < min_seconds:
                await self._refresh_locked()
            assert self._bundle is not None
            left = access_token_seconds_left(self._bundle)
            if left is not None and left < min_seconds:
                raise CodexAuthError(
                    "access_token_expiring",
                    f"the access token in {self.token_path} expires in "
                    f"{max(left, 0):.0f}s even after a refresh; "
                    f"{min_seconds:.0f}s were required",
                )
            return self._bundle

    async def on_401(self, rejected_token: str | None = None) -> None:
        """Refresh once after an upstream 401.

        ``rejected_token`` is the access token the refused request carried
        (the in-memory one when the caller does not say). If this process
        already moved past it — a late 401 from a request sent before another
        call's refresh — the current token is kept. If a peer already rotated
        the token on disk while we waited on the lock (the stored access token
        differs from the rejected one), adopt it. Either way the redundant
        POST is skipped — a wasted refresh could trip reuse detection.
        """
        async with self._lock:
            current = self._bundle.access_token if self._bundle else None
            stale = rejected_token or current
            if current is not None and current != stale:
                return
            disk = load_bundle(self.token_path)
            if disk is not None and stale is not None and disk.access_token != stale:
                self._bundle = disk
                return
            if disk is not None:
                self._bundle = disk
            bundle = self._ensure_loaded()
            if not bundle.refresh_token:
                raise CodexAuthError(
                    "refresh_unavailable",
                    f"the server refused the access token in {self.token_path} "
                    "and this copy has no refresh token; start the run again "
                    "with a fresh copy",
                )
            await self._refresh_locked()
