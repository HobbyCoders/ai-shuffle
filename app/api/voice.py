"""Voice-mode API routes.

Deliberately small surface:

* ``GET  /api/v1/voice/providers`` — which ``model_providers`` rows can fund a
  realtime call. Supported engines require API keys. ChatGPT subscriptions
  are eligible only for the explicitly selected ChatGPT subscription engine;
  they are never used for API-key engines.
* ``POST /api/v1/voice/sessions`` — create the session row (a voice
  session is a REAL ``sessions`` row, created eagerly, ``mode='voice'``) and
  mint a short-lived OpenAI client secret for the browser's WebRTC leg, so the
  provider's API key never leaves this process.
* ``POST /api/v1/voice/sessions/{id}/secret`` — re-mint that secret for an
  EXISTING voice session (rejoin, or the FE's reconnect near OpenAI's session
  wall). Same flag / eligibility / decrypt path as creation.
* ``POST /api/v1/voice/sessions/{id}/call`` — the browser has finished its
  WebRTC handshake and hands us the ``call_id``; the backend joins the same
  call over its sideband WebSocket (:mod:`app.core.voice_bridge`). Posting a
  new ``call_id`` REPLACES any existing attachment.
* ``GET /api/v1/voice/sessions/{id}/config`` — the pinned voice engine and funding provider.
* ``WS /api/v1/voice/sessions/{id}/audio`` — server-owned PCM streaming for
  GPT Live client delegation and fal.ai PersonaPlex; no provider key reaches the browser.
* ``POST /api/v1/voice/sessions/{id}/hangup`` — stop either voice transport.
  Idempotent.
* ``GET  /api/v1/voice/sessions/{id}/state`` — is a bridge attached, and is its
  sideband still connected.
* ``GET  /api/v1/voice/agents`` — the agents a voice call can dispatch
  (those with a usable model that are not kept out of calls).
"""

import asyncio
import json
import logging
import re
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app.api.auth import get_api_user_from_request, require_auth
from app.api.sessions_helpers import api_user_may_use_profile, check_session_access_for_api_user
from app.db import database
from app.db.async_database import run_sync
from app.core.voice_models import (
    CODEX_MODELS, DIRECT_MODEL, FAL_PROVIDER_ID, GATED_LIVE_MODELS, GROK_MODEL, LIVE_12_MODEL, LIVE_MODEL, LIVE_MODELS,
    PERSONAPLEX_MODEL,
    SUPERGROK_MODEL, call_voice, engine_label, session_config, transport_for,
)

# Engines that converse on the server audio stream and hand work to the chat.
_DELEGATING_STREAM_MODELS = (*LIVE_MODELS, GROK_MODEL, SUPERGROK_MODEL, *CODEX_MODELS)
SUPERGROK_LOGIN_REQUIRED = (
    "Connect your SuperGrok login in Settings > Providers to use this voice engine. "
    "It does not use an xAI API key."
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/voice", tags=["Voice"])

# OpenAI's ephemeral-credential endpoint. The returned secret is what the
# browser uses to open its WebRTC connection; the real API key stays here.
OPENAI_CLIENT_SECRETS_URL = "https://api.openai.com/v1/realtime/client_secrets"

# How long a minted secret stays usable (OpenAI default 600s, max 7200s). The
# secret is ALSO the sideband's primary credential (an API-key sideband
# handshake can 404 on browser-created calls; the call's own secret connects),
# so it must outlive the whole realtime session (OpenAI caps one at 60 minutes;
# the FE reconnects with a fresh secret near that wall), hence the maximum.
CLIENT_SECRET_TTL_SECONDS = 7200

# Upstream mint is a single small request; fail fast rather than hanging the
# user's "start call" click.
MINT_TIMEOUT_SECONDS = 15.0

# Most sessions that can have a live secret at once. A hard bound purely so a
# long-lived process can never accumulate credentials for sessions that were
# started and abandoned; expired entries are dropped first, then the oldest.
MAX_REMEMBERED_SECRETS = 64


# ============================================================================
# Provider eligibility
# ============================================================================

def _is_eligible_voice_provider(row: Dict[str, Any]) -> bool:
    """Whether a provider row can fund an OpenAI or xAI voice call.

    API-key engines require enabled ``openai`` / ``xai`` rows. The ChatGPT and
    SuperGrok subscription engines require an enabled login bundle without a
    reauth flag. ``provider_matches_model`` keeps these funding paths strictly
    separate.
    """
    from app.core.provider.fluid_credentials import _is_codex_subscription, _is_grok_subscription

    if not row.get("enabled"):
        return False
    if _is_codex_subscription(row) or _is_grok_subscription(row):
        return bool(row.get("codex_access_token")) and not row.get("needs_reauth")
    if row.get("provider_type") not in ("openai", "xai"):
        return False
    return bool(row.get("auth_token"))


def provider_matches_model(row: dict, model: str) -> bool:
    from app.core.provider.fluid_credentials import _is_codex_subscription, _is_grok_subscription
    if model == PERSONAPLEX_MODEL:
        return row.get("id") == FAL_PROVIDER_ID
    if model in CODEX_MODELS:
        return _is_codex_subscription(row)
    if model == SUPERGROK_MODEL:
        return _is_grok_subscription(row) and not _is_codex_subscription(row)
    if _is_codex_subscription(row) or _is_grok_subscription(row):
        return False  # Never fund an API-key engine with a subscription.
    return row.get("provider_type") == ("xai" if model == GROK_MODEL else "openai")


def _fal_key_for(api_user: Optional[Dict[str, Any]]) -> Tuple[Optional[str], Optional[str]]:
    """The fal.ai key ``api_user`` may spend, and the policy that chose it.

    Same resolution as ``/transcribe`` and ``/tts/stream``
    (:func:`app.api.settings_audio._resolve_fal_key`): the owner and the
    owner's paired devices (``api_user is None``) spend the owner's key; an API
    user gets only what its fal.ai credential policy allows. Synchronous.
    """
    from app.api.settings_audio import _resolve_fal_key

    return _resolve_fal_key(api_user)


def list_eligible_voice_providers(
    api_user: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, str]]:
    """``[{id, name}]`` for every provider row eligible to fund voice calls.

    Synchronous (call via ``run_sync`` from async code). Deliberately returns
    only id + name: the rows are read with ``include_token=True`` so eligibility
    can test for a stored key, and that blob must never travel outward.

    The OpenAI rows are the owner's providers for every caller (as for the
    OpenAI audio models in :mod:`app.api.settings_audio`; there is no per-user
    OpenAI policy). fal.ai is listed when the caller's fal key resolves.
    """
    rows = database.get_enabled_model_providers(include_token=True)
    providers = [
        {"id": row["id"], "name": row.get("name") or row["id"], "provider_type": _voice_provider_type(row)}
        for row in rows
        if _is_eligible_voice_provider(row) and (api_user is None or not _is_personal_subscription(row))
    ]
    if api_user is None:
        from app.core import fal_credential

        fal_available = fal_credential.is_enabled() and fal_credential.key_stored()
    else:
        fal_available = bool(_fal_key_for(api_user)[0])
    if fal_available:
        providers.append({"id": FAL_PROVIDER_ID, "name": "fal.ai"})
    return providers


def _is_personal_subscription(row: Dict[str, Any]) -> bool:
    """A ChatGPT or SuperGrok login: owner and paired devices only."""
    from app.core.provider.fluid_credentials import _is_codex_subscription, _is_grok_subscription
    return _is_codex_subscription(row) or _is_grok_subscription(row)


def _voice_provider_type(row: Dict[str, Any]) -> str:
    """The funding kind the client filters on; logins never read as API keys."""
    from app.core.provider.fluid_credentials import _is_codex_subscription, _is_grok_subscription
    if _is_codex_subscription(row):
        return "chatgpt"
    if _is_grok_subscription(row):
        return "grok"
    return row["provider_type"]


def _eligible_provider_row(
    provider_id: str, api_user: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """The full (token-carrying) provider row for ``provider_id``, if eligible.

    The fal.ai row carries no key. For an API user it is always returned, so
    :func:`_provider_api_key` explains a missing key in the caller's policy
    terms (403 "store your own key" / 400 "not configured") instead of a
    generic "cannot fund voice calls".
    """
    if provider_id == FAL_PROVIDER_ID:
        from app.core import fal_credential

        # A stored key keeps the row eligible while fal.ai is off, so
        # :func:`_provider_api_key` answers with the "fal.ai is off" message.
        if api_user is not None or fal_credential.key_stored():
            return {"id": FAL_PROVIDER_ID, "name": "fal.ai", "provider_type": "fal"}
        return None
    row = database.resolve_model_provider(provider_id, include_token=True)
    if row and _is_eligible_voice_provider(row):
        if api_user is not None and _is_personal_subscription(row):
            return None  # Personal subscription voice is owner/paired-device only.
        return row
    return None


# ============================================================================
# Models
# ============================================================================

class VoiceProvider(BaseModel):
    """A provider row that can fund voice calls."""
    id: str
    name: str
    provider_type: str = "openai"


class VoiceAgent(BaseModel):
    """An agent the voice agent may dispatch, and the leg its worker runs on."""
    id: str
    name: str
    description: str = ""
    model: str
    provider_id: Optional[str] = None
    provider_name: str


class VoiceSessionCreateRequest(BaseModel):
    """Start a voice session. Every field is optional.

    ``session_mode`` ("chat") marks a native phone call: it is validated here
    and the call attach composes its instructions appendix. Browser sessions
    send no mode and are greeted when the call opens.
    """
    profile_id: Optional[str] = None
    project_id: Optional[str] = None
    project_v2_id: Optional[str] = None
    provider_id: Optional[str] = None
    # Voice is a lane, not a reduced session shape.  These are the same durable
    # bindings a normal code session carries; the bridge uses the owning session
    # when it dispatches a worker.
    worktree_id: Optional[str] = None
    worktree_branch: Optional[str] = None
    base_branch: Optional[str] = None
    execution_mode: Optional[str] = None
    target_instance_id: Optional[str] = None
    model: Optional[str] = None
    effort: Optional[str] = None
    permission_mode: Optional[str] = None
    context_window: Optional[int] = None
    fast: Optional[bool] = None
    session_mode: Optional[str] = None


class VoiceSessionResponse(BaseModel):
    """The new session plus the browser's short-lived realtime credential."""
    session_id: str
    client_secret: str
    expires_at: Optional[int] = None
    model: str
    options: dict = Field(default_factory=dict)


class VoiceSecretResponse(BaseModel):
    """A freshly minted realtime credential for an existing voice session."""
    client_secret: str
    expires_at: Optional[int] = None
    model: str
    options: dict = Field(default_factory=dict)


class VoiceSecretRequest(BaseModel):
    # True when the user starts a call; reconnects of a running call omit it.
    new_call: bool = False


class VoiceCallRequest(BaseModel):
    """The ``call_id`` the client got back from OpenAI's WebRTC handshake.

    ``client_tools`` lets a native client (the Android app) declare extra
    realtime function tools it will service ITSELF over its own data channel —
    device-local actions like placing a call or sending a text. The sideband
    merges them into its ``session.update`` (so the model can see them) and
    skips servicing those names (so the client's answer is the only one).
    ``client_instructions`` is appended to the coordinator instructions to
    teach the model when/how to use those tools.

    ``session_mode`` ("chat") is how a native client reports what kind of
    session this is; the route composes the matching instructions appendix
    into the sideband's system prompt. Browser calls omit it and get the base
    prompt only.
    """
    call_id: str
    computer_control: bool = Field(default=False, strict=True)
    client_tools: Optional[List[Dict[str, Any]]] = None
    client_instructions: Optional[str] = None
    session_mode: Optional[str] = None


class VoicePreviewRequest(BaseModel):
    """Which voice to synthesise a short sample for."""
    voice: str
    provider_id: Optional[str] = None
    model: str = LIVE_MODEL


class VoiceHangupRequest(BaseModel):
    """Why the client ended the call, for the hangup log line only (#1671), and
    the ``call_id`` of each connection it attached during the call."""
    reason: Optional[str] = None
    call_ids: List[str] = Field(default_factory=list, max_length=64)


# Short kebab-case labels only: the reason reaches the log, never free text.
_HANGUP_REASON = re.compile(r"[a-z][a-z-]{0,39}")


class VoiceOkResponse(BaseModel):
    """Acknowledgement for the call/hangup control endpoints."""
    ok: bool = True


class VoiceStateResponse(BaseModel):
    """Whether a sideband bridge is attached to this session, and its health.

    ``usage`` accumulates realtime token counters across the whole call (it
    survives the FE's reconnect), and ``estimated_cost_usd`` prices them from a
    static per-model table — an ESTIMATE, not billing: cached-input discounts
    are ignored and an unpriced model yields ``null``.

    ``max_call_minutes`` is the live call's length limit (0 = no limit) and
    ``remaining_seconds`` the time left on it, ``null`` when the call has no
    limit; both are ``null`` with no live call.
    """
    active: bool
    connected: bool
    started_at: Optional[float] = None
    model: Optional[str] = None
    usage: Dict[str, int] = Field(default_factory=dict)
    estimated_cost_usd: Optional[float] = None
    active_tasks: int = 0
    max_call_minutes: Optional[int] = None
    remaining_seconds: Optional[float] = None


# ============================================================================
# Endpoints
# ============================================================================

@router.get("/computer-control")
async def computer_control_capability(request: Request, token: str = Depends(require_auth)) -> dict:
    """Check this caller's eligibility without starting a call or granting access."""
    from app.core import talk_control
    return await talk_control.capability(request)


@router.get("/providers", response_model=List[VoiceProvider])
async def get_voice_providers(http_request: Request, token: str = Depends(require_auth)):
    """List configured OpenAI and fal.ai voice providers, without credentials."""
    return await run_sync(
        list_eligible_voice_providers, get_api_user_from_request(http_request)
    )


def list_voice_agents(api_user: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """The voice-dispatchable roster with a display name for each leg.

    A key with assigned agents sees only those, as in ``GET /agents``.

    Synchronous (call via ``run_sync``). Read from the same resolver the bridge
    dispatches through, so what Settings shows is exactly what a call can use.
    """
    from app.core.agent_provider_models import available_voice_subagents

    names: Dict[str, str] = {}
    out: List[Dict[str, Any]] = []
    for target in available_voice_subagents(api_user_id=(api_user or {}).get("id")):
        if not api_user_may_use_profile(api_user, target.id):
            continue
        provider_id = target.provider_id
        if provider_id and provider_id not in names:
            try:
                row = database.resolve_model_provider(provider_id, include_token=False)
            except TypeError:
                row = database.resolve_model_provider(provider_id)
            except Exception:
                row = None
            names[provider_id] = (row or {}).get("name") or provider_id
        out.append({
            "id": target.id,
            "name": target.name,
            "description": target.description,
            "model": target.model,
            "provider_id": provider_id,
            "provider_name": names[provider_id] if provider_id else "Claude",
        })
    return out


@router.get("/agents", response_model=List[VoiceAgent])
async def get_voice_agents(http_request: Request, token: str = Depends(require_auth)):
    """List the agents a voice call can dispatch work to.

    Empty is the Settings surface's cue to point at the Agents editor: an
    agent is in this list when its own model (or the subagent default) can run,
    unless its Voice calls choice on the Models tab is off or names another model.
    """
    return await run_sync(list_voice_agents, get_api_user_from_request(http_request))


@router.post("/preview")
async def preview_voice(
    request: VoicePreviewRequest,
    http_request: Request,
    token: str = Depends(require_auth),
):
    """Generate a short sample on the same model used by calls."""
    from app.api.settings import get_voice_settings
    from app.core.voice_models import voices_for
    from app.core.voice_preview import generate_live_preview, generate_subscription_preview

    voice = (request.voice or "").strip()
    if request.model not in (*LIVE_MODELS, GROK_MODEL, *CODEX_MODELS, SUPERGROK_MODEL) or voice not in voices_for(request.model):
        raise HTTPException(400, "Choose a supported voice and engine.")
    voice_settings = await run_sync(get_voice_settings, gate_saved_pin=False)
    api_user = get_api_user_from_request(http_request)
    provider_row = await run_sync(
        _resolve_provider_row, request.provider_id, voice_settings["voice_provider_id"], api_user, request.model
    )

    async def generate():
        if request.model in CODEX_MODELS or request.model == SUPERGROK_MODEL:
            # A disabled pin can resolve to another active account for calls.
            # Never cache that account's sample under the selected login.
            if request.provider_id and request.provider_id.strip() != provider_row["id"]:
                raise HTTPException(400, "Select an active subscription login for the sample.")
            return await generate_subscription_preview(provider_row["id"], voice, request.model)
        api_key = await _provider_api_key(provider_row, api_user=api_user)
        if request.model in GATED_LIVE_MODELS:
            from app.core import voice_availability
            if not await voice_availability.probe(provider_row["id"], api_key, request.model):
                raise HTTPException(400, f"{engine_label(request.model)} isn't available for this OpenAI API key yet.")
        return await generate_live_preview(api_key, voice, request.model)

    finished = asyncio.Event()

    async def disconnected():
        # Starlette's is_disconnected uses an AnyIO cancel scope. A task cancel
        # racing that scope can be consumed; also use a completion flag so
        # joining this watcher can never keep a finished preview open.
        while not finished.is_set():
            if await http_request.is_disconnected():
                return
            await asyncio.sleep(.2)

    generation = asyncio.create_task(generate())
    disconnect = asyncio.create_task(disconnected())
    try:
        done, _ = await asyncio.wait({generation, disconnect}, return_when=asyncio.FIRST_COMPLETED)
        if generation not in done:
            raise HTTPException(499, "Voice preview cancelled.")
        audio = await generation
        return Response(content=audio, media_type="audio/wav", headers={"Cache-Control": "no-store"})
    except HTTPException:
        raise
    except (ValueError, TimeoutError) as exc:
        raise HTTPException(502, str(exc) or "Voice preview timed out. Try again.") from exc
    except Exception as exc:
        logger.warning("GPT Live preview connection failed: %s", type(exc).__name__)
        raise HTTPException(502, "Could not connect for a voice preview. Check the selected provider.") from exc
    finally:
        finished.set()
        generation.cancel()
        disconnect.cancel()
        await asyncio.gather(generation, disconnect, return_exceptions=True)


def _resolve_provider_row(
    requested_id: Optional[str],
    settings_provider_id: Optional[str],
    api_user: Optional[Dict[str, Any]] = None,
    model: str = LIVE_MODEL,
) -> Dict[str, Any]:
    """Pick the provider row that funds this call, or raise a helpful 400.

    Precedence: explicit request value > the pinned ``voice_provider_id``
    setting > the single eligible row when exactly one exists. ``api_user`` is
    the caller (``None`` for the owner and paired devices); it controls fal.ai
    credentials and excludes personal ChatGPT subscriptions for API users.
    """
    chatgpt_login_required = (
        "A connected ChatGPT subscription login is required for this voice engine. "
        "Connect one in Settings > Providers. There is no API-key fallback."
    )
    requested = (requested_id or "").strip()
    if requested:
        row = _eligible_provider_row(requested, api_user)
        if row is None or not provider_matches_model(row, model):
            if model in CODEX_MODELS:
                raise HTTPException(400, chatgpt_login_required)
            if model == SUPERGROK_MODEL:
                raise HTTPException(400, SUPERGROK_LOGIN_REQUIRED)
            raise HTTPException(400, "Choose an enabled API-key provider for this voice engine.")
        return row

    pinned = (settings_provider_id or "").strip()
    if pinned:
        row = _eligible_provider_row(pinned, api_user)
        if row is not None and provider_matches_model(row, model):
            return row
        # A stale/retired preference must not require a hidden selector to repair.


    eligible = [p for p in list_eligible_voice_providers(api_user) if provider_matches_model(p, model)]
    if not eligible:
        if model in CODEX_MODELS:
            raise HTTPException(400, chatgpt_login_required)
        if model == SUPERGROK_MODEL:
            raise HTTPException(400, SUPERGROK_LOGIN_REQUIRED)
        raise HTTPException(
            status_code=400,
            detail=(
                f"No {'xAI' if model == GROK_MODEL else 'OpenAI'} provider with a stored API key is configured. "
                "Add one in Settings > Providers."
            ),
        )
    eligible.sort(key=lambda p: (p["name"].casefold(), p["id"]))
    row = _eligible_provider_row(eligible[0]["id"], api_user)
    if row is None:  # pragma: no cover — the row was eligible one statement ago
        raise HTTPException(
            status_code=400,
            detail="The OpenAI provider for voice is no longer available.",
        )
    return row


async def _mint_client_secret(
    api_key: str, model: str, voice: Optional[str] = None, options: Optional[dict] = None
) -> Dict[str, Any]:
    """POST OpenAI's client-secrets endpoint and return the parsed body.

    Audio, transcription, VAD and token settings travel with the mint, before
    any user audio arrives. The sideband uses the same pinned options and adds
    instructions/tools via ``session.update``. The VOICE must ride here: it can only
    be set before the model first speaks, and by the time the sideband attaches
    the model may already be talking.

    Checked again on 2026-08-14 against the ``POST /v1/realtime/client_secrets``
    reference while chasing the sideband's ``call_id_not_found``: the request
    body has NO sideband/observer/attach flag to set — the only session knobs
    are audio/tools/instructions/tracing and none of them gate server-side
    attachment. So the mint stays as-is; what the sideband needed was the minted
    secret itself, kept by :func:`_remember_client_secret` as its fallback
    bearer.
    """
    from app.core.http_client import get_http_client

    from app.core.voice_options import realtime_session_options
    configured = realtime_session_options(options)
    audio = configured["audio"]
    if voice:
        audio["output"] = {"voice": voice}
    payload = {
        "expires_after": {"anchor": "created_at", "seconds": CLIENT_SECRET_TTL_SECONDS},
        "session": {
            "type": "realtime",
            "model": model,
            **configured,
            "audio": audio,
        },
    }
    try:
        response = await get_http_client().post(
            OPENAI_CLIENT_SECRETS_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            json=payload,
            timeout=MINT_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        logger.warning("Voice: realtime client-secret mint failed: %s", exc)
        raise HTTPException(
            status_code=502,
            detail=f"Could not reach OpenAI to start the voice session: {exc}",
        ) from exc

    if response.status_code >= 400:
        body = (response.text or "").strip()
        logger.warning(
            "Voice: OpenAI rejected the client-secret mint (%s): %s",
            response.status_code, body[:500],
        )
        raise HTTPException(
            status_code=502,
            detail=(
                f"OpenAI rejected the voice session request "
                f"(HTTP {response.status_code}): {body[:500]}"
            ),
        )

    try:
        return response.json()
    except ValueError as exc:
        raise HTTPException(
            status_code=502,
            detail="OpenAI returned an unreadable response to the voice session request.",
        ) from exc


def _extract_client_secret(body: Dict[str, Any]) -> tuple[str, Optional[int]]:
    """Pull ``(value, expires_at)`` out of a client-secrets response body.

    Accepts both the flat shape (``{"value": ..., "expires_at": ...}``) and the
    nested ``client_secret`` object older/other responses use.
    """
    value = body.get("value")
    expires_at = body.get("expires_at")
    nested = body.get("client_secret")
    if not value and isinstance(nested, dict):
        value = nested.get("value")
        expires_at = nested.get("expires_at", expires_at)
    if not value:
        raise HTTPException(
            status_code=502,
            detail="OpenAI returned no client secret for the voice session.",
        )
    try:
        expires_at = int(expires_at) if expires_at is not None else None
    except (TypeError, ValueError):
        expires_at = None
    return str(value), expires_at


# ----------------------------------------------------------------------------
# Minted-secret memory (sideband fallback credential)
# ----------------------------------------------------------------------------
#
# ``session_id -> (client secret, unix expiry)``. The browser creates the WebRTC
# call with this ``ek_`` credential, and when OpenAI answers an API-key sideband
# handshake with ``call_id_not_found`` the bridge retries with it (see
# ``voice_bridge._sideband_credentials``). In-process and short-lived on
# purpose: it is the same short-lived token the browser already holds, it is
# never returned by any route that did not mint it, and it is dropped on hangup.
_SESSION_CLIENT_SECRETS: Dict[str, Tuple[str, float]] = {}


def _remember_client_secret(
    session_id: str, secret: str, expires_at: Optional[int]
) -> None:
    """Keep the secret just minted for ``session_id`` until it expires."""
    if not session_id or not secret:
        return
    now = time.time()
    expiry = float(expires_at) if expires_at else now + CLIENT_SECRET_TTL_SECONDS
    for stale in [sid for sid, (_, exp) in _SESSION_CLIENT_SECRETS.items() if exp <= now]:
        _SESSION_CLIENT_SECRETS.pop(stale, None)
    _SESSION_CLIENT_SECRETS[session_id] = (secret, expiry)
    while len(_SESSION_CLIENT_SECRETS) > MAX_REMEMBERED_SECRETS:
        oldest = min(_SESSION_CLIENT_SECRETS, key=lambda sid: _SESSION_CLIENT_SECRETS[sid][1])
        _SESSION_CLIENT_SECRETS.pop(oldest, None)


def _recall_client_secret(session_id: str) -> Optional[str]:
    """The session's last minted secret while it is still valid, else ``None``."""
    entry = _SESSION_CLIENT_SECRETS.get(session_id)
    if entry is None:
        return None
    secret, expiry = entry
    if expiry <= time.time():
        _SESSION_CLIENT_SECRETS.pop(session_id, None)
        return None
    return secret


def _forget_client_secret(session_id: str) -> None:
    """Drop the session's remembered secret (hangup)."""
    _SESSION_CLIENT_SECRETS.pop(session_id, None)


async def _provider_api_key(
    provider_row: Dict[str, Any], *, api_user: Optional[Dict[str, Any]]
) -> str:
    """Decrypt the row's stored API key, or raise a 400 explaining the fix.

    Reuses the fluid credential layer's decryption so crypto lives in exactly one
    place; an eligible row always HAS a token, but a locked encryption service
    can still yield nothing.

    ``api_user`` is the caller (``None`` for the owner and paired devices), a
    required keyword so no route can forget it. The fal.ai key follows the
    caller's credential policy exactly as ``/transcribe`` and ``/tts/stream``
    do: an API user never spends the owner's fal key unless its policy allows
    it, and gets the same 403/400 refusal those routes give. OpenAI rows are
    the owner's providers for every caller (no per-user OpenAI policy exists).
    """
    from app.core.provider.fluid_credentials import _decrypt_auth_token

    if provider_row["id"] == FAL_PROVIDER_ID:
        if api_user is not None:
            from app.api.settings_audio import _require_fal_key

            fal_key, policy = await run_sync(_fal_key_for, api_user)
            return _require_fal_key(fal_key, policy)
        from app.core import fal_credential

        if not await run_sync(fal_credential.is_enabled):
            raise HTTPException(status_code=400, detail=fal_credential.OFF_MESSAGE)
        api_key = await run_sync(fal_credential.api_key)
    else:
        from app.core.provider.fluid_credentials import (
            ProviderCredentialError, _is_codex_subscription, _is_grok_subscription,
            _load_codex_access_token, _load_grok_access_token,
        )
        if _is_codex_subscription(provider_row):
            try:
                api_key, _ = await _load_codex_access_token(provider_row["id"])
            except ProviderCredentialError:
                raise HTTPException(400, "ChatGPT login is unavailable. Reconnect it in Settings > Providers; no API-key fallback is available.") from None
        elif _is_grok_subscription(provider_row):
            # The login's OAuth access token, read fresh so a rotation by the
            # refresh worker applies; never the row's API-key column.
            try:
                api_key = await _load_grok_access_token(provider_row["id"])
            except ProviderCredentialError:
                raise HTTPException(400, "SuperGrok login is unavailable. Reconnect it in Settings > Providers.") from None
        else:
            api_key = await run_sync(_decrypt_auth_token, provider_row)
    if not api_key:
        raise HTTPException(
            status_code=400,
            detail=(
                f"The API key for provider {provider_row.get('name') or provider_row['id']!r} "
                "could not be read. Re-enter it in Settings > Providers."
            ),
        )
    return api_key


async def _require_voice_enabled(*, gate_saved_pin: bool = True) -> Dict[str, Any]:
    """The voice settings, or a 403 when the mode is switched off.

    A new call passes ``gate_saved_pin=False``: it keeps the saved gated GPT
    Live engine and voice until ``_available_call_model`` checks the key that
    funds the call, which may be an explicitly requested one, not the pin.
    """
    from app.api.settings import get_voice_settings
    from app.core import voice_availability

    if gate_saved_pin:
        # A saved gated GPT Live choice needs its (cached) access check first.
        await voice_availability.refresh_from_settings(only_if_stored=True)
    voice_settings = await run_sync(get_voice_settings, gate_saved_pin=gate_saved_pin)
    if not voice_settings["voice_mode_enabled"]:
        raise HTTPException(
            status_code=403,
            detail="Voice mode is disabled. Enable it in Settings > Voice.",
        )
    return voice_settings


def _reject_when_capped(session_id: str) -> None:
    """409 while the session sits inside the post-cap grace window.

    The call-length cap is measured from the call's epoch, so the FE's silent
    re-handshake would otherwise just re-attach and keep going. Answering 409
    here — on BOTH the re-mint and the attach — is what forces a deliberate
    hangup instead of an accidentally endless call.
    """
    from app.core import voice_bridge

    minutes = voice_bridge.registry.capped_minutes(session_id)
    if minutes is None:
        return
    raise HTTPException(
        status_code=409,
        detail=(
            f"Call length cap reached ({minutes} minutes). Hang up and start a "
            "new call."
        ),
    )


async def _load_voice_session(
    session_id: str, *, check_eligible: bool = False,
) -> Dict[str, Any]:
    """A legacy voice row or an explicitly attached normal conversation.

    Ordinary sessions remain 404 until /attach pins their separate call binding.
    Attachment never changes their mode, agent, model or permission ceiling.

    Existence only. Every HTTP route goes through :func:`_require_voice_session`
    so the caller's access is checked as well; the audio WebSocket, which has
    no ``Request``, applies :func:`_check_voice_session_access` itself.

    ``check_eligible`` re-runs the attachability check, and only call starts
    pass it: hangup and state must keep working after the user archives or
    hides the chat mid-call, or the sideband keeps billing.
    """
    row = await run_sync(database.get_session, session_id)
    config = (row or {}).get("voice_config") or {}
    if isinstance(config, str):
        config = json.loads(config)
    if not row or (row.get("mode") != "voice" and not config.get("conversation_surface")):
        raise HTTPException(status_code=404, detail="Voice session not found.")
    if row.get("mode") == "voice":
        await run_sync(_refuse_remote_voice_lane, row)
    if check_eligible and row.get("mode") != "voice":
        await run_sync(_check_attachable_conversation, row)
    return row


def _check_voice_session_access(
    api_user: Optional[Dict[str, Any]], row: Dict[str, Any],
) -> None:
    """403 unless the caller may operate this voice session.

    The install owner/admin and paired devices carry no API-user identity and
    keep full access. An API key must OWN the session (``api_user_id``), not
    merely be allowed into its project: the call surface mints realtime
    credentials, attaches and hangs up the live call, and for an admin-owned
    row hands the voice agent app-configuration tools, so project-level access
    is not enough. :func:`check_session_access_for_api_user` is that rule: it
    refuses a key that does not own the row (a worker row belongs to whoever
    owns the session that spawned it) and one whose project or agent scope
    excludes it — the same 403 as ``/api/v1/sessions/{id}``.
    """
    check_session_access_for_api_user(api_user, row)


async def _require_voice_session(
    request: Request, session_id: str, *, check_eligible: bool = False,
) -> Dict[str, Any]:
    """The voice session row the caller may operate.

    404 when the session is missing or is not a voice session — checked first,
    so a chat session never turns into a 403 — then 403 when it belongs to
    someone else (see :func:`_check_voice_session_access`).
    """
    row = await _load_voice_session(session_id, check_eligible=check_eligible)
    _check_voice_session_access(get_api_user_from_request(request), row)
    return row


@router.post("/sessions", response_model=VoiceSessionResponse)
async def create_voice_session(
    http_request: Request,
    request: VoiceSessionCreateRequest,
    token: str = Depends(require_auth),
):
    """Create a voice session row and mint its realtime client secret.

    Order matters: project authorization happens before the upstream mint, and
    the mint happens before the row is written, so neither a denied request nor
    a rejected mint leaves an orphaned session on the board.
    """
    from app.core import voice_bridge

    session_mode = (request.session_mode or "").strip().lower() or None
    if session_mode is not None and session_mode not in voice_bridge.DEFAULT_MODE_INSTRUCTIONS:
        raise HTTPException(
            status_code=400,
            detail="session_mode must be 'chat'.",
        )

    # Voice uses the same origin authorization as normal branch sessions.
    # Prefer the legacy id when both forms are supplied by the compose store,
    # then verify that it resolves to the supplied V2 project.
    from app.api.common import require_origin_access
    from app.api.sessions_helpers import resolve_api_user_profile

    api_user = get_api_user_from_request(http_request)
    # The key that starts the call owns the session (``sessions.api_user_id``),
    # like every other session creator, so it can drive it afterwards.
    api_user_id = (api_user or {}).get("id")
    # An API user's assigned agents bound the profile (omitted → its only one).
    requested_profile_id = resolve_api_user_profile(api_user, request.profile_id)

    # The creating API key owns the row on EVERY path. The call surface,
    # ``/context`` and the audio socket all check ``api_user_id``, so a voice
    # session created without it would lock its own creator out.
    api_user_id = (get_api_user_from_request(http_request) or {}).get("id")

    execution_mode = (request.execution_mode or "").strip().lower() or None
    if execution_mode not in (None, "local", "worktree"):
        raise HTTPException(400, "execution_mode must be 'local' or 'worktree'.")
    if request.worktree_branch and not request.worktree_id:
        if execution_mode == "local":
            raise HTTPException(400, "A branch cannot be used with local execution.")
        execution_mode = "worktree"

    access = None
    if request.project_id or request.project_v2_id:
        access = await run_sync(
            require_origin_access,
            request=http_request,
            project_id=request.project_id or None,
            project_v2_id=None if request.project_id else request.project_v2_id,
        )
        resolved_pv2_id = (access.get("project_v2") or {}).get("id")
        if request.project_v2_id and resolved_pv2_id != request.project_v2_id:
            raise HTTPException(
                400, "project_id and project_v2_id refer to different projects."
            )
    else:
        resolved_pv2_id = None

    from app.core.config import settings

    target_instance_id = (request.target_instance_id or "").strip() or None
    if target_instance_id and target_instance_id != settings.effective_instance_id:
        # This route used to write a row owned by the target here and never
        # create the session on the target, leaving a mirror nobody ran
        # (#700). A voice-lane session is the call's own record, so it is
        # born where the call runs. To talk to a chat another worker runs,
        # create the conversation there (POST /sessions with
        # target_instance_id) and attach a call to it.
        raise HTTPException(
            400,
            "A voice session starts on the worker that hosts the call. To call a chat "
            "another worker runs, start the call from that conversation.",
        )

    voice_settings = await _require_voice_enabled(gate_saved_pin=False)

    provider_row = await run_sync(
        _resolve_provider_row, request.provider_id, voice_settings["voice_provider_id"],
        api_user, voice_settings["voice_model"],
    )

    model = voice_settings["voice_model"]
    if model in CODEX_MODELS:
        from app.core.voice_dependencies import ensure_available
        available, reason = await ensure_available()
        if not available:
            raise HTTPException(400, reason)
    api_key = await _provider_api_key(provider_row, api_user=api_user)
    if (model == PERSONAPLEX_MODEL) != (provider_row["id"] == FAL_PROVIDER_ID):
        raise HTTPException(400, "The voice model does not belong to the selected provider.")
    model = await _available_call_model(model, provider_row, api_key)
    options = voice_settings.get("voice_options", {})
    selected_model, selected_effort = request.model, request.effort
    if model in _DELEGATING_STREAM_MODELS and not (selected_model or "").strip():
        raise HTTPException(400, "Choose a chat model in the composer before starting a voice call.")
    client_secret, expires_at = "", None
    if transport_for(model) == "webrtc":
        body = await _mint_client_secret(api_key, model, voice_settings["voice_voice"], options)
        client_secret, expires_at = _extract_client_secret(body)

    # Resolve the profile the same way normal session creation does (explicit →
    # project default → first configured agent). A literal fallback id here hits
    # the sessions.profile_id FK the moment no such agent row exists.
    profile_id = requested_profile_id
    if not profile_id and request.project_id:
        project = await run_sync(database.get_project, request.project_id)
        profile_id = ((project or {}).get("settings") or {}).get("default_profile_id")
    if not profile_id:
        profiles = await run_sync(database.get_all_profiles)
        if not profiles:
            raise HTTPException(
                status_code=409,
                detail="No agents are configured; create an agent before starting a voice session.",
            )
        profile_id = profiles[0]["id"]

    session_create_overrides = {
        "title": "Voice session",
        "is_active": True,
        "provider_id": None if model in _DELEGATING_STREAM_MODELS else provider_row["id"],
        "derive_provider_from_profile": model not in _DELEGATING_STREAM_MODELS,
        "model": selected_model,
        "effort": selected_effort,
        "permission_mode": request.permission_mode,
        "context_window": request.context_window,
        "fast": request.fast,
        "mode": "voice",
        "voice_config": {
            "model": model, "voice": call_voice(model, voice_settings["voice_voice"]),
            "provider_id": provider_row["id"], "options": options,
            "greet": session_mode is None,
        },
    }
    if request.context_window:
        # A window the model does not offer is ignored, never stamped as the
        # new chat's pin (the picker's check).
        from app.core.model_registry import offered_context_window

        session_create_overrides["context_window"] = await run_sync(
            offered_context_window,
            {**session_create_overrides, "profile_id": profile_id},
            request.context_window,
        )

    # Current branch sessions have no legacy worktree row. Reuse the normal V2
    # path so existing branches are recovered and Auto creates a real branch;
    # remote runner picks also go through its eligibility check and durable op.
    if execution_mode == "worktree" and not request.worktree_id:
        if not access or not resolved_pv2_id:
            raise HTTPException(400, "A project is required for worktree execution.")
        from app.api.sessions_helpers import CreateWorktreeSessionRequest
        from app.api.sessions_worktree import _create_v2_branch_session

        selected_branch = (request.worktree_branch or "").strip()
        branch_name = selected_branch or f"voice/{uuid.uuid4().hex[:12]}"
        branch_request = CreateWorktreeSessionRequest(
            project_id=request.project_id or None,
            project_v2_id=None if request.project_id else resolved_pv2_id,
            branch_name=branch_name,
            base_branch=(request.base_branch or "").strip() or None,
            profile_id=profile_id,
            create_new_branch=not bool(selected_branch),
        )
        from app.core.mobile_tool_identity import request_principal
        created = await _create_v2_branch_session(
            branch_request,
            access.get("legacy"),
            api_user_id,
            access.get("project_v2"),
            session_create_overrides=session_create_overrides,
            creator=await run_sync(request_principal, http_request),
        )
        session_id = created.session_id
    else:
        # Legacy worktree rows remain supported, but branch-only identifiers are
        # never interpreted as legacy ids and never discarded.
        if request.worktree_id:
            if not request.project_id:
                raise HTTPException(400, "project_id is required with worktree_id.")
            worktree = await run_sync(database.get_worktree, request.worktree_id)
            repository = await run_sync(
                database.get_git_repository_by_project, request.project_id
            )
            if (
                not worktree
                or not repository
                or worktree.get("repository_id") != repository.get("id")
            ):
                raise HTTPException(404, "Worktree not found in this project.")
            worktree_branch = worktree.get("branch") or request.worktree_branch
            worktree_path = worktree.get("path") or worktree.get("worktree_path")
        else:
            worktree_branch = None
            worktree_path = None

        session_id = str(uuid.uuid4())
        await run_sync(
            database.create_session,
            session_id=session_id,
            profile_id=profile_id,
            project_id=request.project_id,
            api_user_id=api_user_id,
            project_v2_id=resolved_pv2_id,
            worktree_id=request.worktree_id,
            worktree_branch=worktree_branch,
            worktree_path=worktree_path,
            **session_create_overrides,
        )
        # A paired device keeps the call it started (#1877).
        from app.core.mobile_tool_identity import record_creator
        await run_sync(record_creator, session_id, http_request)
    logger.info(
        "Voice: created session %s on provider %s (model %s)",
        session_id, provider_row["id"], model,
    )
    _remember_client_secret(session_id, client_secret, expires_at)

    return VoiceSessionResponse(
        session_id=session_id,
        client_secret=client_secret,
        expires_at=expires_at,
        model=model, options=options,
    )


# ============================================================================
# Call surface — re-mint, attach, hangup, state
# ============================================================================

def _check_attachable_conversation(row):
    """Refuse a call on a conversation that cannot take one (synchronous).

    A conversation another network worker runs takes a call here too (#700):
    the call runs on this worker with its voice login and forwards what the
    caller asks for to the owner (``app.core.voice_remote``). The owner must
    be an online member; a call it cannot hear from would only talk to itself.
    """
    from app.core.config import settings
    from app.core import voice_remote
    owner = voice_remote.owner_of(row)
    if ((not owner and row.get("instance_id") != settings.effective_instance_id)
            or row.get("is_worker") or row.get("parent_session_id")
            or row.get("hidden")):
        raise HTTPException(404, "Conversation is not eligible for call attachment.")
    if owner:
        _check_reachable_owner(owner)
        return  # The owner's turns are not mirrored here; it applies its own rules.
    from app.db import turns
    turn = turns.get_live_turn(row["id"]) or turns.get_latest_turn(row["id"]) or {}
    if ((turn.get("payload") or {}).get("_assistant_proactive") is not None
            or (turn.get("overrides") or {}).get("_assistant_proactive") is not None):
        raise HTTPException(403, "Background observation cannot acquire a voice surface.")


def _refuse_preview_elsewhere(request, row) -> None:
    """A preview cookie never drives a chat another worker runs: that worker
    cannot see its principal (#641), as a typed send from it is refused."""
    from app.core import preview_access, voice_remote
    if voice_remote.owner_of(row) and preview_access.grant(request) is not None:
        raise HTTPException(403, "The preview link can't call a chat another worker runs.")


def _request_caller(request) -> str:
    """Who a call-opening request comes from (``session_modes.caller_of``).

    The identity the route already authenticated, named as a typed REST send
    names it (``chat_query``): the preview cookie is ``preview``, the owner,
    a paired device or an API key ``authenticated``. Every turn the call
    submits is stamped with it (#654), and the owner checks that follow
    still decide whose chat it is. Never read from the request body.
    Blocking (a paired device's account lookup).
    """
    from app.api.chat_query import _request_query_principal
    from app.core.session_modes import caller_of
    return caller_of(_request_query_principal(request))


def _refuse_remote_voice_lane(row) -> None:
    """A legacy voice-lane session is its own call record, written by the
    worker that hosts the call; one another worker owns is never driven from
    here (#700). Conversations take remote calls; this lane does not."""
    from app.core import voice_remote
    if voice_remote.owner_of(row):
        raise HTTPException(404, "This voice session runs on another worker.")


def _check_reachable_owner(owner: str) -> None:
    """409 unless ``owner`` is an active, online member of this network."""
    from app.network import engine, membership
    ctx = engine.context()
    member = ctx.member(owner) if ctx is not None else None
    if member is None or member.status != membership.STATUS_ACTIVE:
        raise HTTPException(409, "The worker that runs this conversation left this network. "
                                 "Fork the conversation to call it here.")
    install = database.get_install(owner) or {}
    name = install.get("device_name") or "The worker that runs this conversation"
    if not install.get("online") or not install.get("approved", True):
        raise HTTPException(409, f"{name} is offline, so a call could not reach its chat. "
                                 "Bring it online and call again.")


def _call_in_progress(session_id: str) -> bool:
    """Whether this session has a call running now (stream or WebRTC sideband).

    Its reconnects (the secret refresh near the 60-minute wall, audio socket
    restores) keep the binding the call started with.
    """
    from app.core import voice_bridge, voice_stream
    stream = voice_stream.calls.get(session_id)
    if stream is not None and not stream.closed:
        return True
    bridge = voice_bridge.registry.get(session_id)
    return bool(bridge is not None and bridge.active)


def _stored_binding(row: Dict[str, Any]) -> Dict[str, Any]:
    config = row.get("voice_config") or {}
    return json.loads(config) if isinstance(config, str) else dict(config)


async def _available_call_model(model: str, provider_row: Dict[str, Any], api_key: str) -> str:
    """Apply a gated GPT Live engine's check to the key actually funding a new call.

    API-key engines only: a subscription engine is never swapped for another.
    """
    if model in GATED_LIVE_MODELS:
        from app.core import voice_availability
        if not await voice_availability.probe(provider_row["id"], api_key, model):
            return LIVE_MODEL  # Shared options; the caller re-checks the voice.
    return model


async def _bind_new_call(
    row: Dict[str, Any], voice_settings: Dict[str, Any],
    api_user: Optional[Dict[str, Any]], requested_provider_id: Optional[str] = None,
) -> tuple[Dict[str, Any], Dict[str, Any], str]:
    """Bind a call that is starting now to the current Settings → Voice choices.

    ``voice_settings`` already carries the validated engine and the engine's
    default voice when the saved one does not fit. A gated GPT Live engine is
    checked here, on the key that funds this call (whatever the saved pin's
    answer was). Returns ``(binding, provider_row, api_key)``; the caller stores
    the binding so the rest of this call (reconnects included) reads it.
    """
    previous = _stored_binding(row)
    model = voice_settings["voice_model"]
    provider_row = await run_sync(
        _resolve_provider_row, requested_provider_id, voice_settings.get("voice_provider_id"), api_user, model,
    )
    if model in CODEX_MODELS:
        from app.core.voice_dependencies import ensure_available
        available, reason = await ensure_available()
        if not available:
            raise HTTPException(400, reason)
    api_key = await _provider_api_key(provider_row, api_user=api_user)
    if (model == PERSONAPLEX_MODEL) != (provider_row["id"] == FAL_PROVIDER_ID):
        raise HTTPException(400, "The voice model does not belong to the selected provider.")
    model = await _available_call_model(model, provider_row, api_key)
    binding = {
        **previous,
        "model": model,
        "voice": call_voice(model, voice_settings["voice_voice"]),
        "provider_id": provider_row["id"],
        "options": voice_settings.get("voice_options", {}),
        # A call on a chat is started from the app's call button and picks up
        # with a greeting; a voice session keeps what its creator chose (a
        # native phone session waits for the caller).
        "greet": True if row.get("mode") != "voice" else bool(previous.get("greet", False)),
        "conversation_surface": row.get("mode") != "voice",
    }
    return binding, provider_row, api_key


class VoiceAttachRequest(BaseModel):
    computer_control: bool = False
    # Call funding only; never rebinds the conversation agent/text provider.
    provider_id: Optional[str] = None


@router.post("/sessions/{session_id}/attach", response_model=VoiceSessionResponse)
async def prepare_voice_attachment(
    http_request: Request, session_id: str, request: VoiceAttachRequest,
    token: str = Depends(require_auth),
):
    """Attach audio to an existing conversation without creating another history.

    Same response/handshake as POST /sessions. Each new call binds the current
    Settings → Voice engine, voice, provider and options (independently of the
    chat's text bindings); a call already running keeps the binding it has.
    """
    # Only a new call reads these, and it checks a gated engine on its own key.
    voice_settings = await _require_voice_enabled(gate_saved_pin=False)
    row = await run_sync(database.get_session, session_id)
    if not row:
        raise HTTPException(404, "Session not found.")
    api_user = get_api_user_from_request(http_request)
    _check_voice_session_access(api_user, row)
    if row.get("mode") != "voice":
        await run_sync(_check_attachable_conversation, row)
        await run_sync(_refuse_preview_elsewhere, http_request, row)
    else:
        await run_sync(_refuse_remote_voice_lane, row)
    _reject_when_capped(session_id)
    if request.computer_control and row.get("mode") != "voice":
        from app.core import astra_control
        direct = await astra_control.binding(row)
        if direct:
            from app.core import owner_auth, talk_control
            owner_auth.same_origin(http_request)
            reason = await run_sync(talk_control._availability, http_request, row)
            if reason:
                raise HTTPException(403, reason)
            if _call_in_progress(session_id):
                raise HTTPException(409, "End the current call first.")
            # No realtime credential. The socket still checks the owner, the
            # model binding and the explicit control flag before listening.
            from app.db.sessions import set_session_voice_binding
            await run_sync(set_session_voice_binding, session_id, direct)
            return VoiceSessionResponse(session_id=session_id, client_secret="", model=DIRECT_MODEL)
    if _call_in_progress(session_id) and _stored_binding(row):
        config = _stored_binding(row)
        if config.get("model") == DIRECT_MODEL:
            raise HTTPException(409, "End the computer call first.")
        if request.provider_id and request.provider_id != config.get("provider_id"):
            raise HTTPException(409, "A call is already running in this conversation. Hang up to change its provider.")
        provider_row = await run_sync(_resolve_provider_row, config.get("provider_id"), None, api_user, config["model"])
        api_key = await _provider_api_key(provider_row, api_user=api_user)
        config = {**config, "provider_id": provider_row["id"],
                  "conversation_surface": row.get("mode") != "voice"}
    else:
        config, provider_row, api_key = await _bind_new_call(row, voice_settings, api_user, request.provider_id)
    secret, expires_at = "", None
    if transport_for(config["model"]) == "webrtc":
        body = await _mint_client_secret(api_key, config["model"], config["voice"], config.get("options"))
        secret, expires_at = _extract_client_secret(body)
    from app.db.sessions import set_session_voice_binding
    await run_sync(set_session_voice_binding, session_id, config)
    _remember_client_secret(session_id, secret, expires_at)
    return VoiceSessionResponse(session_id=session_id, client_secret=secret,
                                expires_at=expires_at, model=config["model"],
                                options=config.get("options", {}))


@router.post("/sessions/{session_id}/secret", response_model=VoiceSecretResponse)
async def mint_voice_session_secret(
    http_request: Request,
    session_id: str,
    request: Optional[VoiceSecretRequest] = None,
    token: str = Depends(require_auth),
):
    """Re-mint the browser's realtime credential for an EXISTING voice session.

    Two callers: reopening a voice session later, and the FE's reconnect as the
    call approaches OpenAI's session wall — it re-handshakes with
    a fresh secret, gets a new ``call_id``, and posts it to ``/call``, which
    replaces the sideband and reseeds context.

    Reconnects keep the stored binding, so a running call keeps its engine,
    voice and funding row. ``new_call`` (the Start call button) with no call
    running binds the current Settings → Voice choices, like POST /attach.
    """
    voice_settings = await _require_voice_enabled()
    api_user = get_api_user_from_request(http_request)
    session_row = await _require_voice_session(http_request, session_id)
    _reject_when_capped(session_id)

    if not (request and request.new_call) or _call_in_progress(session_id):
        config = session_config(session_row, voice_settings)
        if config.get("model") == DIRECT_MODEL:
            raise HTTPException(409, "Start a new call from the conversation.")
        provider_row = await run_sync(_resolve_provider_row, config["provider_id"], None, api_user, config["model"])
        api_key = await _provider_api_key(provider_row, api_user=api_user)
    else:
        config, provider_row, api_key = await _bind_new_call(session_row, voice_settings, api_user)
        from app.db.sessions import set_session_voice_binding
        await run_sync(set_session_voice_binding, session_id, config)

    model = config["model"]
    client_secret, expires_at = "", None
    if transport_for(model) == "webrtc":
        body = await _mint_client_secret(api_key, model, config["voice"], config.get("options"))
        client_secret, expires_at = _extract_client_secret(body)
    _remember_client_secret(session_id, client_secret, expires_at)
    logger.info("Voice: re-minted client secret for session %s", session_id)

    return VoiceSecretResponse(
        client_secret=client_secret, expires_at=expires_at, model=model, options=config.get("options", {}),
    )


# Client-declared tools are serviced by the app, but their schemas travel
# through us into the realtime session — so bound them defensively.
MAX_CLIENT_TOOLS = 32
MAX_CLIENT_INSTRUCTIONS_CHARS = 6000
_TOOL_NAME_MAX = 64


def _sanitize_client_tools(
    raw_tools: Optional[List[Dict[str, Any]]],
    reserved_names: set,
) -> List[Dict[str, Any]]:
    """Validate and normalize client-declared realtime tools.

    Raises a 400 on anything malformed rather than silently dropping it: a
    tool the client thinks it declared but the model can't see is a confusing
    half-working assistant, and the client is ours — it should be fixed.
    """
    if not raw_tools:
        return []
    if len(raw_tools) > MAX_CLIENT_TOOLS:
        raise HTTPException(
            status_code=400,
            detail=f"At most {MAX_CLIENT_TOOLS} client tools are allowed.",
        )
    sanitized: List[Dict[str, Any]] = []
    seen: set = set()
    for tool in raw_tools:
        if not isinstance(tool, dict):
            raise HTTPException(status_code=400, detail="Each client tool must be an object.")
        name = tool.get("name")
        if not isinstance(name, str) or not name.strip():
            raise HTTPException(status_code=400, detail="Every client tool needs a name.")
        name = name.strip()
        if len(name) > _TOOL_NAME_MAX or not name.replace("_", "").replace("-", "").isalnum():
            raise HTTPException(
                status_code=400,
                detail=f"Invalid client tool name {name!r}.",
            )
        if name in reserved_names:
            raise HTTPException(
                status_code=400,
                detail=f"Client tool name {name!r} collides with a server tool.",
            )
        if name in seen:
            raise HTTPException(
                status_code=400, detail=f"Duplicate client tool name {name!r}.",
            )
        seen.add(name)
        description = tool.get("description")
        parameters = tool.get("parameters")
        sanitized.append({
            "type": "function",
            "name": name,
            "description": description if isinstance(description, str) else "",
            "parameters": parameters if isinstance(parameters, dict)
            else {"type": "object", "properties": {}},
        })
    return sanitized


@router.post("/sessions/{session_id}/call", response_model=VoiceOkResponse)
async def attach_voice_call(
    http_request: Request,
    session_id: str,
    request: VoiceCallRequest,
    token: str = Depends(require_auth),
):
    """Join the browser's realtime call from the backend.

    Idempotent in the useful sense: posting a NEW ``call_id`` for a session that
    already has a bridge replaces it (the old attachment is closed first), which
    is exactly what the reconnect path needs — and the replacement keeps the
    call's epoch, so the length cap is not restarted by reconnecting.

    Answers 409 inside the post-cap grace window (see :func:`_reject_when_capped`).
    """
    from app.core import voice_bridge

    voice_settings = await _require_voice_enabled()
    api_user = get_api_user_from_request(http_request)
    session_row = await _require_voice_session(
        http_request, session_id, check_eligible=True,
    )
    _reject_when_capped(session_id)

    if request.computer_control and session_row.get("mode") == "voice":
        raise HTTPException(400, "Computer control requires a conversation call.")
    call_id = (request.call_id or "").strip()
    if not call_id:
        raise HTTPException(status_code=400, detail="call_id is required.")

    client_tools = _sanitize_client_tools(
        request.client_tools,
        reserved_names={t["name"] for t in voice_bridge.VOICE_TOOLS}
        | {t["name"] for t in voice_bridge.VOICE_WEB_TOOLS}
        | {"submit_to_chat", "check_work"},
    )
    client_instructions = (request.client_instructions or "").strip() or None
    if client_instructions and len(client_instructions) > MAX_CLIENT_INSTRUCTIONS_CHARS:
        raise HTTPException(
            status_code=400,
            detail=(
                "client_instructions is limited to "
                f"{MAX_CLIENT_INSTRUCTIONS_CHARS} characters."
            ),
        )

    session_mode = (request.session_mode or "").strip().lower() or None
    if session_mode is not None and session_mode not in voice_bridge.DEFAULT_MODE_INSTRUCTIONS:
        raise HTTPException(
            status_code=400,
            detail="session_mode must be 'chat'.",
        )

    # Compose the agent's system prompt: the base contract, plus the appendix
    # for the client's session mode (browser calls have none), plus, for a
    # call on a chat, the conversation overlay and the agent's capped prompt.
    config = session_config(session_row, voice_settings)
    if config.get("model") == DIRECT_MODEL:
        raise HTTPException(400, "Use the local computer audio connection.")
    from app.core.voice_options import effective_options
    options = effective_options(config)
    instructions_override = options["instructions"] or voice_bridge.VOICE_INSTRUCTIONS
    conversation = None
    if session_row.get("mode") != "voice":
        # Audio is an overlay, not a new agent. Substantive work runs through
        # the same conversation queue, profile, model and permission ceiling.
        # The call speaks under the same voice contract as every other call on
        # a chat. The Realtime engine's own prompt option is the standalone
        # voice agent's (VOICE_INSTRUCTIONS, with dispatch tools), which does
        # not apply here.
        from app.core.voice_prompts import LIVE_INSTRUCTIONS
        instructions_override = LIVE_INSTRUCTIONS
        conversation = await run_sync(voice_bridge.conversation_instructions, session_row, request.computer_control)
        if client_tools:
            raise HTTPException(400, "Conversation calls do not expose client-side action tools.")
        if client_instructions:
            raise HTTPException(400, "Conversation call instructions come from the session agent.")
    if session_mode is not None:
        appendix = voice_bridge.DEFAULT_MODE_INSTRUCTIONS[session_mode]
        instructions_override = f"{instructions_override}\n\n{appendix}"
    if conversation:
        # Contract first, then the overlay, work rules and the agent's prompt.
        instructions_override = f"{instructions_override}\n\n{conversation}"

    # The app-configuration tools the voice agent may use directly. Same
    # admission rule as a chat session's app-config server: never for an
    # API-key user. Always available to the owner, independent of legacy
    # settings. Admin is asserted for write tools as chat does (``is_admin=True``)
    # because the caller has already passed the same cookie/pairing gate.
    # Both the caller and the row must be the owner's: a worker row carries no
    # ``api_user_id`` yet belongs to its parent's key, which may attach to it.
    app_tools: List[Any] = []
    if api_user is None and not session_row.get("api_user_id") and session_row.get("mode") == "voice":
        app_tools = await run_sync(
            _voice_app_tools, session_row.get("project_id"),
        )
        from app.mcp.vault_sdk import create_vault_server, GUIDANCE
        from app.core.provider.sdk_tool_records import recorded_sdk_server_tools
        app_tools.extend(recorded_sdk_server_tools(create_vault_server(session_id)))
        instructions_override = f"{instructions_override}\n\n{GUIDANCE}"

    # A browser call opens with a greeting; a native session must stay silent
    # until the user speaks (its mode appendix says so), so it never greets.
    greet = session_mode is None

    config = session_config(session_row, voice_settings)
    if transport_for(config["model"]) != "webrtc":
        raise HTTPException(400, "This voice model uses the audio stream, not the Realtime sideband.")
    provider_row = await run_sync(_resolve_provider_row, config["provider_id"], None, api_user, config["model"])
    api_key = await _provider_api_key(provider_row, api_user=api_user)
    caller = await run_sync(_request_caller, http_request)
    principal = None
    if api_user is not None:
        # The key itself, not only whose it is: a rotated key ends its call.
        from app.api.chat_query import _request_query_principal
        principal = await run_sync(_request_query_principal, http_request)

    from app.core import talk_control

    lease = None
    if request.computer_control:
        lease = await talk_control.start(http_request, session_row)
    try:
        bridge = await voice_bridge.registry.attach(
            session_id,
            call_id,
            api_key=api_key,
            model=config["model"],
            max_call_minutes=voice_settings["voice_max_call_minutes"],
            # Fallback bearer for the handshake — see _remember_client_secret.
            client_secret=_recall_client_secret(session_id),
            client_tools=client_tools,
            client_instructions=client_instructions,
            instructions_override=instructions_override,
            voice_options=options,
            app_tools=app_tools,
            conversation_surface=session_row.get("mode") != "voice",
            greet=greet,
            api_user_id=(api_user or {}).get("id"),
            principal=principal,
            caller=caller,
            lease=lease,
        )
        lease = None  # The attached bridge owns cleanup now.
        if bridge is not None and talk_control.local_owner(http_request):
            bridge.local_desktop_owner = True
    except HTTPException:
        raise
    except voice_bridge.OwnerOnCall as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning(
            "Voice: sideband attach failed for session %s: %s", session_id, exc,
            exc_info=True,
        )
        raise HTTPException(
            status_code=502,
            detail=f"Could not open the voice sideband connection: {exc}",
        ) from exc
    finally:
        if lease is not None:  # Including cancellation during setup.
            lease.close()

    return VoiceOkResponse()


def _voice_app_tools(project_id: Optional[str]) -> List[Any]:
    """The app-config ``@tool`` objects for a voice call (sync — ``run_sync``).

    Scoped to the session's project like a chat session's server: project
    hooks/automations resolve against it, and the MCP-server tools' local and
    project scopes write under its directory. Never raises — a missing SDK or a
    failing factory leaves the voice agent with dispatch only.
    """
    try:
        from app.mcp.app_config_sdk import collect_app_config_tools

        project_dir: Optional[str] = None
        if project_id:
            try:
                from app.core.project_utils import get_project_working_dir

                project = database.get_project(project_id)
                if project:
                    project_dir = get_project_working_dir(project)
            except Exception:  # noqa: BLE001 — scope is a nicety
                logger.debug("Voice: project dir lookup failed", exc_info=True)
        return collect_app_config_tools(
            is_admin=True, project_id=project_id, project_dir=project_dir,
        )
    except Exception:  # noqa: BLE001
        logger.warning("Voice: app-config tools unavailable", exc_info=True)
        return []


@router.post("/sessions/{session_id}/hangup", response_model=VoiceOkResponse)
async def hangup_voice_call(
    http_request: Request,
    session_id: str,
    body: Optional[VoiceHangupRequest] = None,
    token: str = Depends(require_auth),
):
    """Detach and stop the session's bridge. ``ok`` even when there was none.

    The optional ``reason`` names what ended the call on the client (the End
    button, a dropped connection, a playback backlog...). It is only logged,
    and an unexpected value never fails the hangup. ``call_ids`` limits the
    hangup to the calls it names, so a page whose call was replaced leaves the
    new one alone; without it, whatever call the session has ends.

    Tears down ONLY the bridge and the realtime session — dispatched workers
    deliberately survive the call ending. No flag gate: ending a
    call must keep working even if voice mode was switched off mid-call.
    """
    from app.core import voice_bridge

    row = await _require_voice_session(http_request, session_id)
    from app.core import voice_stream
    by_key = get_api_user_from_request(http_request) is not None
    call_ids = body.call_ids if body else []
    secret = _SESSION_CLIENT_SECRETS.get(session_id)
    # Only a connection without a sideband has no call id, so a page naming
    # calls never ends a streamed one.
    stopped = None if call_ids and session_id in voice_stream.calls else (
        await voice_bridge.registry.detach(session_id, call_ids, by_key=by_key))
    if stopped is None:
        logger.info("Voice: hangup for session %s ignored, its call is another page's or the owner's", session_id)
        return VoiceOkResponse()
    if _SESSION_CLIENT_SECRETS.get(session_id) is secret:
        _forget_client_secret(session_id)
    if not (by_key and voice_bridge.owner_on_call(session_id)):  # Nothing awaited since: still true in stop.
        stopped = await voice_stream.stop(session_id) or stopped

    # Creation stamps ``is_active`` True and, until this, nothing in the voice
    # lane ever wrote it back — so every finished call left a session card that
    # looked live forever. The bridge clears it when there IS one to stop, and
    # a hangup after the sideband already dropped is exactly the case that
    # needs the write here. An attached text conversation keeps its own Active
    # state: hanging up a call must not move the chat out of the Active group.
    try:
        if row.get("mode") == "voice":
            await run_sync(database.set_session_active, session_id, False)
    except Exception:  # noqa: BLE001 — ending a call must always succeed
        logger.warning(
            "Voice: could not clear is_active for session %s", session_id,
            exc_info=True,
        )

    raw_reason = body.reason if body else None
    if raw_reason is None:
        reason = "unspecified"
    elif _HANGUP_REASON.fullmatch(raw_reason):
        reason = raw_reason
    else:
        reason = "unrecognized"
    logger.info(
        "Voice: hangup for session %s (%s, reason=%s)",
        session_id, "bridge stopped" if stopped else "no live bridge", reason,
    )
    return VoiceOkResponse()


@router.get("/sessions/{session_id}/state", response_model=VoiceStateResponse)
async def get_voice_call_state(
    http_request: Request,
    session_id: str,
    token: str = Depends(require_auth),
):
    """Whether this session has a live sideband, and whether it is connected.

    ``active`` without ``connected`` is the FE's cue that the sideband dropped:
    the server never reconnects on its own; reconnect is the FE's job, with a
    fresh ``call_id``.
    """
    from app.core import voice_bridge

    await _require_voice_session(http_request, session_id)
    from app.core import voice_stream
    return VoiceStateResponse(**(voice_stream.state(session_id) or voice_bridge.registry.state(session_id)))

@router.get("/sessions/{session_id}/config")
async def get_voice_session_config(
    http_request: Request,
    session_id: str,
    token: str = Depends(require_auth),
):
    from app.api.settings import get_voice_settings
    row = await _require_voice_session(http_request, session_id)
    return session_config(row, await run_sync(get_voice_settings))


@router.websocket("/sessions/{session_id}/audio")
async def voice_audio_socket(websocket: WebSocket, session_id: str, token: Optional[str] = Query(None),
                             resume: Optional[str] = Query(None),
                             computer_control: str | None = Query(None)):
    """Stream a call's audio. ``resume=1`` reopens a dropped call: it replaces
    the session's leftover audio connection instead of being refused."""
    from app.api.ws_auth import authenticate_websocket
    from app.api.ws_key_watch import watch_api_key
    from app.core import preview_access, voice_stream
    from app.core.voice_bridge import OwnerOnCall, owner_on_call, registry

    try:
        # Apply the cookie ceiling before even an independent owner can join,
        # resume/take over a call, or resolve any provider credentials.
        preview_access.enforce_limits(websocket)
        authenticated, api_user = await authenticate_websocket(websocket, token)
        if not authenticated:
            await websocket.close(code=4001, reason="Unauthorized")
            return
        settings = await _require_voice_enabled()
        row = await _load_voice_session(session_id, check_eligible=True)
        _check_voice_session_access(api_user, row)
        _reject_when_capped(session_id)
        config = session_config(row, settings)
        direct = config["model"] == DIRECT_MODEL
        if direct and computer_control != "1":
            raise HTTPException(400, "Start a new computer call.")
        if computer_control == "1":
            if resume == "1":
                raise HTTPException(400, "Computer control cannot resume. Start a new call.")
            if row.get("mode") == "voice" or (not direct and config["model"] not in _DELEGATING_STREAM_MODELS):
                raise HTTPException(400, "Computer control requires a conversation call.")
        if transport_for(config["model"]) != "stream":
            raise HTTPException(400, "This voice model uses WebRTC.")
        if direct:
            from app.core import astra_control
            if api_user or await astra_control.binding(row) != config:
                raise HTTPException(409, "The chat model changed. Start a new computer call.")
        else:
            provider = await run_sync(_resolve_provider_row, config["provider_id"], None, api_user, config["model"])
        if config["model"] in CODEX_MODELS:
            from app.core.voice_dependencies import ensure_available
            available, reason = await ensure_available()
            if not available:
                raise HTTPException(400, reason)
        key = "" if direct else await _provider_api_key(provider, api_user=api_user)
        live_12 = None
        if config["model"] == LIVE_12_MODEL and computer_control != "1":
            # WebRTC with live video where its optional runtime is present,
            # else the same plain Live socket as before (voice only). Decided
            # here: no await may sit between the capacity check and reservation.
            # A PC-control call keeps the plain socket, without video.
            from app.core.voice_live_rtc import stream_class
            live_12 = await stream_class(config)
        if resume == "1" and not (api_user and owner_on_call(session_id)):
            # The caller may hang this call up, so it may replace it too.
            await voice_stream.take_over(session_id)
        if api_user:
            await registry.settled()
            if owner_on_call(session_id):
                raise HTTPException(409, str(OwnerOnCall()))
        # No await from here to the reservation.
        if session_id in voice_stream.calls:
            raise HTTPException(409, "This voice session already has an audio connection.")
        if len(voice_stream.calls) >= voice_stream.MAX_CONNECTIONS:
            raise HTTPException(429, "Too many voice calls are connected.")
        from app.core.voice_grok import GrokVoiceStream, SuperGrokVoiceStream
        stream_options = {}
        if direct:
            stream_cls = astra_control.ComputerStream
        elif config["model"] in CODEX_MODELS:
            from app.core.voice_codex import CodexVoiceStream  # Only when this engine is used.
            stream_cls = CodexVoiceStream
        elif config["model"] == SUPERGROK_MODEL:
            stream_cls = SuperGrokVoiceStream
        elif live_12 is not None:
            stream_cls, stream_options = live_12
        else:
            stream_cls = GrokVoiceStream if config["model"] == GROK_MODEL else voice_stream.VoiceStream
        from app.core.session_modes import caller_of
        call = stream_cls(websocket, row, config, key, settings["voice_max_call_minutes"],
                          api_user_id=(api_user or {}).get("id"),
                          # Who this socket authenticated (ws_auth), stamped on
                          # every request the call submits (#654).
                          caller=caller_of(getattr(websocket.state, "mobile_tool_principal", None)),
                          **stream_options)
        if computer_control == "1":
            # PC control has no video: no status, no share, and video
            # messages are ignored as on an engine without video.
            call.video = None
        # A reopened socket is the same call carrying on: it never greets again.
        call.resumed = resume == "1"
        from app.core import talk_control
        call.local_desktop_owner = talk_control.local_owner(websocket)
        # A conversation another worker runs: the call forwards, never writes (#700).
        from app.core import voice_remote
        call.remote_owner = voice_remote.owner_of(row)
        # Reserve before accepting: there is no await between capacity check
        # and reservation, so concurrent handshakes cannot exceed the bound.
        voice_stream.calls[session_id] = call
    except HTTPException as exc:
        await websocket.close(code=4400 + (exc.status_code % 100), reason=str(exc.detail)[:120])
        return
    lease = None
    try:
        if computer_control == "1":
            try:
                lease = await talk_control.start(websocket, row)
            except HTTPException as exc:
                await websocket.close(code=4400 + (exc.status_code % 100), reason=str(exc.detail)[:120])
                return
            if call.closed:  # A hangup during admission must win.
                return
            lease.direct = direct
            call.lease = lease
        await websocket.accept()
        # A revoked API key, or one that lost this conversation, loses the call
        # and the provider connection it pays for (app.api.ws_key_watch).
        from app.core import api_user_scope

        def lost_conversation():
            return api_user_scope.attached_refusal(
                (api_user or {}).get("id"), database.get_session(session_id))

        async with watch_api_key(websocket, on_revoke=lambda: call.close(), refusal=lost_conversation):
            await call.run()
    finally:
        if lease is not None:
            lease.close()
        if voice_stream.calls.get(session_id) is call:
            voice_stream.calls.pop(session_id, None)
