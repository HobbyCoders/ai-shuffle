"""
Settings API routes - integration settings, API keys, and configuration.

Includes the sub-routers from settings_audio, stt_realtime, settings_media,
settings_credentials and settings_updates.
"""

import logging
from typing import Any, Dict, List, Literal, Optional

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, Field, StrictBool, ValidationError

from app.db import database
from app.db.async_database import run_sync
from app.api.auth import require_admin, require_auth
from app.api.settings_updates import updates_router
from app.api.settings_worker_availability import router as worker_availability_router
from app.api.settings_claude_accounts import router as claude_accounts_router
from app.api.settings_workers import router as worker_settings_router
from app.api.settings_native_generation import router as native_generation_router
from app.core import encryption
from app.core.query_engine import DEFAULT_SECURITY_INSTRUCTIONS
from app.services.fal_catalog import catalog_service

# Import from sub-modules
from app.api.settings_crypto import (  # noqa: F401
    get_decrypted_api_key,
    set_encrypted_api_key,
    mask_api_key,
)
from app.api.settings_audio import (  # noqa: F401
    audio_router,
    TTS_MODELS,
    STT_MODELS,
)
from app.api.stt_realtime import stt_stream_router  # noqa: F401
from app.api.settings_media import (  # noqa: F401
    media_router,
)
from app.api.settings_credentials import credentials_router  # noqa: F401

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/settings", tags=["Settings"])

# Include sub-routers (they share the same prefix via this parent router)
router.include_router(audio_router)
router.include_router(stt_stream_router)
router.include_router(media_router)
router.include_router(credentials_router)
router.include_router(updates_router)
router.include_router(native_generation_router)
router.include_router(worker_availability_router)
router.include_router(claude_accounts_router)
router.include_router(worker_settings_router)


# ============================================================================
# Integration Settings
# ============================================================================

class IntegrationSettingsResponse(BaseModel):
    """Response containing integration configuration status"""
    fal_api_key_set: bool
    fal_api_key_masked: str
    # fal.ai on/off (Settings > Providers > fal.ai). Off keeps the key stored
    # but no fal.ai call spends it. Unset reads as on.
    fal_enabled: bool = True
    # Anthropic API key — a Claude Code AUTHENTICATION credential. When set, it
    # is injected as ANTHROPIC_API_KEY into every Claude Code subprocess and
    # overrides the connected Claude account (API-key login). When unset, Claude
    # Code uses the connected account / OAuth credentials.
    anthropic_api_key_set: bool = False
    anthropic_api_key_masked: str = ""
    # Which credential Claude Code runs on, from the explicit auth mode
    # (``claude_auth_mode``; see GET /settings/claude-auth):
    #   "account"  — subscription mode: the CLI's own sign-in is used
    #   "cloud"    — a cloud provider or gateway
    #   "off"      — Claude is turned off on this worker
    # Kept for older clients; ``claude_auth_mode`` carries the mode itself
    # ("subscription", "api_key" or "off").
    claude_code_auth_method: str = "account"
    claude_auth_mode: str = "subscription"
    # Model selections (all fal.ai model IDs)
    image_model: Optional[str] = None
    image_edit_model: Optional[str] = None
    video_model: Optional[str] = None
    i2v_model: Optional[str] = None
    model3d_model: Optional[str] = None
    image_to_3d_model: Optional[str] = None
    tts_model: Optional[str] = None
    tts_voice: Optional[str] = None
    tts_speed: Optional[float] = None
    tts_output_format: Optional[str] = None
    stt_model: Optional[str] = None
    audio_model: Optional[str] = None
    audio_to_audio_model: Optional[str] = None
    # Per-model generation settings
    image_aspect_ratio: Optional[str] = None
    image_resolution: Optional[str] = None
    video_aspect_ratio: Optional[str] = None
    video_duration: Optional[int] = None
    video_resolution: Optional[str] = None
    stt_language: Optional[str] = None


class FalAIKeyRequest(BaseModel):
    """Request to set fal.ai API key"""
    api_key: str


class FalAIKeyResponse(BaseModel):
    """Response after setting fal.ai API key.

    ``valid`` is ``True`` when fal.ai accepted the key and ``None`` when it
    could not be checked (network error, timeout, rate limit or a fal.ai
    fault); the key is saved either way. A key fal.ai rejects is not saved
    (400). ``reason`` explains an unverified key.
    """
    success: bool
    masked_key: str
    valid: Optional[bool] = None
    reason: Optional[str] = None


# fal.ai's queue gateway checks the key before anything else, and a GET on a
# model's queue URL submits nothing, so it costs nothing to ask.
FAL_KEY_CHECK_URL = "https://queue.fal.run/fal-ai/fast-sdxl"
# Answers that mean the gateway accepted the key: the probe itself asks for
# nothing, so "not found" or "method not allowed" still prove authentication.
_FAL_KEY_ACCEPTED = {200, 201, 202, 204, 404, 405, 422}


def _require_credential_storage() -> None:
    """409 with the recovery guidance when credential storage is locked.

    Keys are only ever stored encrypted; a locked store used to surface as an
    unhandled 500 from ``encrypt_value``.
    """
    if not encryption.is_encryption_ready():
        raise HTTPException(status_code=409, detail=encryption.credential_storage_error())


def _store_api_key(setting_name: str, api_key: str) -> None:
    """Encrypt and store a key, or 409 when storage is (or becomes) locked.

    Synchronous: call via ``run_sync``.
    """
    _require_credential_storage()
    try:
        set_encrypted_api_key(setting_name, api_key)
    except RuntimeError:
        # Locked between the check and the write.
        if encryption.is_encryption_ready():
            raise
        raise HTTPException(status_code=409, detail=encryption.credential_storage_error()) from None


async def _check_fal_key(api_key: str) -> tuple[Optional[bool], Optional[str]]:
    """Ask fal.ai whether it accepts ``api_key``: ``(valid, reason)``.

    ``False`` only for an explicit rejection (401/403); anything that does not
    answer the question is ``None`` with a reason.
    """
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                FAL_KEY_CHECK_URL,
                headers={"Authorization": f"Key {api_key}"}
            )
    except httpx.TimeoutException:
        logger.warning("fal.ai API validation timed out, saving key anyway")
        return None, "fal.ai did not answer in time; the key was saved without verification."
    except Exception as e:
        logger.warning(f"Error validating fal.ai key: {type(e).__name__}")
        return None, "fal.ai could not be reached; the key was saved without verification."

    if response.status_code in (401, 403):
        return False, "fal.ai rejected the key."
    if response.status_code in _FAL_KEY_ACCEPTED:
        return True, None
    if response.status_code == 429:
        return None, "fal.ai rate-limited the check; the key was saved without verification."
    return None, f"fal.ai answered the check with HTTP {response.status_code}; the key was saved without verification."


async def _resume_fal_balance_polling(api_key: str) -> None:
    """Let the usage poller read the balance with a (re-)saved fal.ai key.

    Re-saving a key fal.ai had refused clears its paused polling state, the
    same as the other usage credentials. Best-effort: the key is already
    saved, so a deferral or error here never fails the request.
    """
    from app.core.provider_usage import FAL_BALANCE_URL, _fal_auth_header
    from app.core.usage_polling import UsageDeferred
    from app.network.usage_budget import resume_authentication

    try:
        await resume_authentication(FAL_BALANCE_URL, {"Authorization": _fal_auth_header(api_key)})
    except UsageDeferred:
        logger.info("fal.ai balance polling resumes after the network founder reconnects")
    except Exception:  # noqa: BLE001 — usage polling never blocks saving a key
        logger.warning("Could not resume fal.ai balance polling", exc_info=True)


class AnthropicKeyRequest(BaseModel):
    """Request to set Anthropic API key"""
    api_key: str
    # Accepted from older clients and ignored: API key mode was removed, and
    # saving a key never changes the Claude mode.
    use_for_claude_code: bool = False


class AnthropicKeyResponse(BaseModel):
    """Response after setting Anthropic API key"""
    success: bool
    masked_key: str


@router.get("/integrations", response_model=IntegrationSettingsResponse)
async def get_integration_settings(token: str = Depends(require_auth)):
    """
    Get current integration settings status.

    Returns whether API keys are configured (without exposing the actual keys).
    """
    def _load() -> IntegrationSettingsResponse:
        """Both key reads (+ decrypt) and every setting read in ONE hop.

        The whole body is straight-line synchronous work, so it runs as a
        single off-loop closure with the query order untouched.
        """
        fal_key = get_decrypted_api_key("fal_api_key")
        from app.core import fal_credential
        fal_enabled = fal_credential.is_enabled()
        from app.core import claude_auth_mode
        # The key the native Claude API provider uses: the owner's pinned key
        # (none while it has not synced here), never a stale scalar.
        anthropic_key = claude_auth_mode.selected_api_key(claude_auth_mode.key_pin())
        auth_mode = claude_auth_mode.selected_mode()
        image_model = database.get_system_setting("image_model")
        image_edit_model = database.get_system_setting("image_edit_model")
        video_model = database.get_system_setting("video_model")
        i2v_model = database.get_system_setting("i2v_model")
        model3d_model = database.get_system_setting("model3d_model")
        image_to_3d_model = database.get_system_setting("image_to_3d_model")
        tts_model = database.get_system_setting("tts_model") or "fal-ai/kokoro/american-english"
        tts_voice = database.get_system_setting("tts_voice") or "af_heart"
        tts_speed_str = database.get_system_setting("tts_speed")
        tts_speed = float(tts_speed_str) if tts_speed_str else 1.0
        tts_output_format = database.get_system_setting("tts_output_format") or "wav"
        stt_model = database.get_system_setting("stt_model") or "fal-ai/whisper"
        audio_model = database.get_system_setting("audio_model")
        audio_to_audio_model = database.get_system_setting("audio_to_audio_model")
        # Per-model generation settings
        image_aspect_ratio = database.get_system_setting("image_aspect_ratio")
        image_resolution = database.get_system_setting("image_resolution")
        video_aspect_ratio = database.get_system_setting("video_aspect_ratio")
        video_duration_str = database.get_system_setting("video_duration")
        video_duration = int(video_duration_str) if video_duration_str else None
        video_resolution = database.get_system_setting("video_resolution")
        stt_language = database.get_system_setting("stt_language")

        return IntegrationSettingsResponse(
            fal_api_key_set=bool(fal_key),
            fal_api_key_masked=mask_api_key(fal_key) if fal_key else "",
            fal_enabled=fal_enabled,
            anthropic_api_key_set=bool(anthropic_key),
            anthropic_api_key_masked=mask_api_key(anthropic_key) if anthropic_key else "",
            # The explicit mode decides, never the key's mere presence.
            claude_code_auth_method=(
                auth_mode if auth_mode in ("cloud", "off") else "account"
            ),
            claude_auth_mode=auth_mode,
            image_model=image_model,
            image_edit_model=image_edit_model,
            video_model=video_model,
            i2v_model=i2v_model,
            model3d_model=model3d_model,
            image_to_3d_model=image_to_3d_model,
            tts_model=tts_model,
            tts_voice=tts_voice,
            tts_speed=tts_speed,
            tts_output_format=tts_output_format,
            stt_model=stt_model,
            audio_model=audio_model,
            audio_to_audio_model=audio_to_audio_model,
            image_aspect_ratio=image_aspect_ratio,
            image_resolution=image_resolution,
            video_aspect_ratio=video_aspect_ratio,
            video_duration=video_duration,
            video_resolution=video_resolution,
            stt_language=stt_language,
        )

    return await run_sync(_load)


@router.post("/integrations/fal-ai", response_model=FalAIKeyResponse)
async def set_fal_api_key(
    request: FalAIKeyRequest,
    token: str = Depends(require_admin)
):
    """
    Set the fal.ai API key (admin only).

    The key is used for all AI tools: image, video, 3D, TTS, and STT, and to
    read the fal.ai credit balance shown with usage.
    Get your API key from: https://fal.ai/dashboard/keys
    """
    api_key = request.api_key.strip()

    if not api_key:
        raise HTTPException(status_code=400, detail="API key cannot be empty")
    # Before the network check: a locked store cannot save the key anyway.
    _require_credential_storage()

    valid, reason = await _check_fal_key(api_key)
    if valid is False:
        raise HTTPException(status_code=400, detail="Invalid API key. Authentication failed.")

    # Save to database, always encrypted. One hop: the fal.ai validation above
    # is a real network await, so this cannot share a closure with it.
    await run_sync(_store_api_key, "fal_api_key", api_key)
    await _resume_fal_balance_polling(api_key)
    await catalog_service.key_changed()

    return FalAIKeyResponse(
        success=True,
        masked_key=mask_api_key(api_key),
        valid=valid,
        reason=reason,
    )


@router.delete("/integrations/fal-ai")
async def remove_fal_api_key(token: str = Depends(require_admin)):
    """
    Remove the fal.ai API key (admin only).
    """
    await run_sync(database.delete_system_setting, "fal_api_key")
    await catalog_service.key_changed()
    return {"success": True}


class FalEnabledRequest(BaseModel):
    """Turn fal.ai on or off."""
    enabled: bool


class FalEnabledResponse(BaseModel):
    fal_enabled: bool
    fal_api_key_set: bool


@router.put("/integrations/fal-ai/enabled", response_model=FalEnabledResponse)
async def set_fal_enabled(request: FalEnabledRequest, token: str = Depends(require_admin)):
    """
    Turn fal.ai on or off (admin only).

    Off keeps the stored key but every fal.ai reader (AI tools, dictation and
    text-to-speech on fal models, fal voice calls, the model catalog) gets no
    key, including the FAL_KEY / FAL_API_KEY environment fallback. The write
    announces a settings change to open clients. Takes effect for the next
    fal.ai call; an open agent session drops its AI tools at its next turn.
    """
    from app.core import fal_credential

    def _apply() -> FalEnabledResponse:
        enabled = fal_credential.set_enabled(request.enabled)
        return FalEnabledResponse(fal_enabled=enabled, fal_api_key_set=fal_credential.key_stored())

    answer = await run_sync(_apply)
    await catalog_service.key_changed()
    return answer


async def validate_anthropic_key(api_key: str) -> None:
    from app.core.anthropic_generation import (
        validate_api_key,
        AnthropicAuthError,
        AnthropicRateLimitError,
        AnthropicNetworkError,
        AnthropicApiError,
    )

    if not api_key:
        raise HTTPException(status_code=400, detail="API key cannot be empty")
    # Before the paid validation call: a locked store cannot save the key.
    _require_credential_storage()

    # Validate the key by making a 1-token messages.create call. Cheapest
    # possible request to confirm auth works before committing the key to
    # storage. Auth errors are rejected; network or server errors save the
    # key anyway (transient issues shouldn't block setup).
    try:
        await validate_api_key(api_key)
    except AnthropicAuthError:
        raise HTTPException(
            status_code=400,
            detail="Invalid API key. Anthropic rejected authentication."
        )
    except AnthropicRateLimitError:
        raise HTTPException(
            status_code=429,
            detail="Anthropic rate-limited the validation call. Try again in a moment."
        )
    except AnthropicNetworkError:
        logger.warning("Anthropic validation network error; saving key anyway")
    except AnthropicApiError:
        raise HTTPException(status_code=400, detail="Anthropic could not validate the API key.")


@router.post("/integrations/anthropic", response_model=AnthropicKeyResponse)
async def set_anthropic_api_key(
    request: AnthropicKeyRequest,
    token: str = Depends(require_admin)
):
    """
    Set the Anthropic API key (admin only).

    The active key is the Claude API provider (``claude-api``), run on the
    native Anthropic client beside the Claude subscription; the Claude Code CLI
    never receives it, and it runs only when a "Claude · API" model is picked.
    Saving it never changes the Claude mode (``use_for_claude_code`` is ignored).
    It is stored encrypted on this worker and synced encrypted with saved
    API-key accounts. Validated here before storage.

    Get your API key from: https://console.anthropic.com/settings/keys
    """
    api_key = request.api_key.strip()
    await validate_anthropic_key(api_key)

    # Save to database, always encrypted. One hop: the Anthropic validation
    # above is a real network await.
    from app.core import claude_accounts
    try:
        await run_sync(claude_accounts.add_api_key, api_key)
    except claude_accounts.AccountError as exc:
        raise HTTPException(status_code=409 if exc.code == "storage_locked" else exc.status,
                            detail=encryption.credential_storage_error() if exc.code == "storage_locked" else str(exc)) from None
    except RuntimeError:
        if encryption.is_encryption_ready():
            raise
        raise HTTPException(status_code=409, detail=encryption.credential_storage_error()) from None
    return AnthropicKeyResponse(
        success=True,
        masked_key=mask_api_key(api_key)
    )


@router.delete("/integrations/anthropic")
async def remove_anthropic_api_key(token: str = Depends(require_admin)):
    """
    Deactivate the Anthropic API key (admin only); saved keys remain available.

    The auth mode is left as it is. Chats bound to the Claude API provider
    then fail plainly until a key is active again; nothing moves them to the
    CLI's sign-in.
    """
    from app.core import claude_accounts
    await run_sync(claude_accounts.deactivate_api_key)
    return {"success": True}


# ============================================================================
# Claude Code auth mode (subscription, cloud provider or gateway, off)
# ============================================================================

class ClaudeAuthModeRequest(BaseModel):
    mode: str = Field(..., description="'subscription', 'cloud' or 'off'")
    # Required for 'cloud': the owner saw the warning (see claude_cloud_auth).
    acknowledge_warning: StrictBool = False


class ClaudeCloudRequest(BaseModel):
    method: str = Field(..., description="'bedrock', 'vertex', 'foundry' or 'gateway'")
    # Field name -> value. Secrets left empty keep their stored value. Typed
    # loosely on purpose: a 422 would echo the submitted value; save() checks
    # the types and names only the field.
    values: Any = Field(default_factory=dict)
    acknowledge_warning: StrictBool = False
    # Also switch Claude to cloud mode after saving.
    activate: StrictBool = False

    def __repr__(self) -> str:  # never print the values
        return f"ClaudeCloudRequest(method={self.method!r}, fields={sorted(self.values)!r})"

    __str__ = __repr__


_CLOUD_ACK_DETAIL = (
    "Confirm the warning first: agents on this worker can run shell commands and "
    "can read these credentials."
)


async def claude_auth_payload(refresh: bool = False) -> dict:
    """The mode, the CLI account from the probe, the key's last four, and the
    credential gate (whether new agent runs can start on any provider, and
    ``claude_credential_ready`` for Claude itself)."""
    from app.core import claude_accounts, claude_auth_mode, claude_cli_status, credential_gate

    accounts = await run_sync(claude_accounts.accounts_payload)
    cli = (await claude_cli_status.get_status_async(refresh)).to_dict()

    def _load() -> dict:
        try:
            claude_reason = credential_gate.claude_credential_ready(cli)[1]
        except Exception:  # noqa: BLE001 — display text only
            claude_reason = credential_gate.CHECK_FAILED_MESSAGE
        return {**claude_auth_mode.summary(cli), "accounts": accounts,
                "gate": credential_gate.status_payload(cli),
                # Why Claude itself cannot run (None when it can). ``gate.reason``
                # is about the worker as a whole.
                "claude_reason": claude_reason}

    payload = await run_sync(_load)
    from app.core import claude_subscriptions
    await claude_subscriptions.reap_idle_pooled_clis()
    return payload


class ClaudeCliUpdate(BaseModel):
    #: Whether this worker asks at start if a newer Claude Code exists.
    check_updates: StrictBool


def _claude_cli_payload(payload=None):
    """The install state, plus whether "Check for update" reaches every worker."""
    from app.core import application_updates, claude_cli_install
    return {**(payload or claude_cli_install.payload()),
            "update_all_workers": application_updates.all_workers()}


@router.get("/claude-cli")
async def get_claude_cli(token: str = Depends(require_admin)):
    return await run_sync(_claude_cli_payload)


@router.put("/claude-cli")
async def put_claude_cli(request: ClaudeCliUpdate, token: str = Depends(require_admin)):
    from app.core import cli_update_check
    await run_sync(cli_update_check.set_enabled, cli_update_check.CLAUDE, request.check_updates)
    return await run_sync(_claude_cli_payload)


@router.get("/cli-updates")
async def get_cli_updates(token: str = Depends(require_admin)):
    """Newer Claude Code and Antigravity versions this worker found when it
    started, for the notice the app shows. Nothing is installed by asking."""
    from app.core import antigravity, cli_update_check
    updates = await run_sync(cli_update_check.available)
    if any(update["provider"] == cli_update_check.ANTIGRAVITY for update in updates):
        # agy may have been updated or removed outside the app since the check.
        binary, _ = await run_sync(antigravity.locate_binary)
        installed = await antigravity.binary_version(binary) if binary else None
        if installed:
            await run_sync(cli_update_check.latest_version, cli_update_check.ANTIGRAVITY, installed)
        elif not binary:
            await run_sync(cli_update_check.forget, cli_update_check.ANTIGRAVITY)
        updates = await run_sync(cli_update_check.available)
    return {"updates": updates}


@router.post("/claude-cli/{kind}")
async def manage_claude_cli(kind: Literal["install", "update", "remove"], local: bool = False,
                            token: str = Depends(require_admin)):
    """Start a job on this worker. With "Update all workers" on, an update is
    also sent to every other worker; ``workers`` then holds one result per
    worker (null when they could not be asked). ``local`` keeps an update on
    this worker: the update notice names this worker only."""
    from app.core import claude_cli_install
    try:
        result = await run_sync(_claude_cli_payload, await run_sync(claude_cli_install.start, kind))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if kind == "update" and result["update_all_workers"] and not local:
        from app.core import worker_settings
        try:
            result["workers"] = await worker_settings.update_claude_on_peers()
        except Exception:  # noqa: BLE001 - this worker's own update already started
            logger.warning("Could not send the Claude Code update to the other workers", exc_info=True)
            result["workers"] = None
    return result


@router.get("/claude-auth")
async def get_claude_auth(refresh: bool = False, token: str = Depends(require_auth)):
    """Which credential Claude Code runs on.

    ``mode`` is ``subscription``, ``api_key``, ``cloud`` (cloud provider or
    gateway) or ``off`` (Claude turned off on this worker); ``explicit`` is false only before startup has recorded the
    default. ``cli`` is what `claude auth status` reports (account shown only
    when signed in); ``api_key`` says
    whether a key is stored and its last four characters; ``cloud`` names the
    saved cloud method and whether its required values are present (no
    values); ``gate`` is the
    credential gate (``ready``, ``reason``, ``license_allows_runs``...).
    """
    return await claude_auth_payload(refresh)


@router.put("/claude-auth")
async def set_claude_auth(request: ClaudeAuthModeRequest, token: str = Depends(require_admin)):
    """Choose the mode (admin only). Takes effect for the next agent run.

    ``off`` turns Claude off on this worker: Claude models leave the pickers
    and Claude runs are refused with the gate's off message (``gate.reason``).
    """
    from app.core import claude_accounts, claude_auth_mode, claude_cloud_auth

    if request.mode == claude_auth_mode.MODE_CLOUD:
        if not request.acknowledge_warning:
            raise HTTPException(status_code=400, detail=_CLOUD_ACK_DETAIL)
        cloud = await run_sync(claude_cloud_auth.status)
        if not cloud["configured"]:
            raise HTTPException(status_code=400,
                                detail="Save a cloud provider or gateway first.")
    try:
        await run_sync(claude_auth_mode.set_mode, request.mode)
    except claude_accounts.AccountError as exc:
        raise HTTPException(status_code=409 if exc.code == "storage_locked" else exc.status,
                            detail=encryption.credential_storage_error() if exc.code == "storage_locked" else str(exc)) from None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await claude_auth_payload()


@router.get("/claude-auth/cloud")
async def get_claude_cloud(token: str = Depends(require_admin)):
    """The saved cloud provider or gateway (owner only).

    Non-secret values (region, project, resource, base URL) are returned;
    secrets only as ``{"set": true|false}``. Also lists the methods with the
    exact variables each passes to the Claude Code CLI, and the warning text.
    """
    from app.core import claude_cloud_auth

    return await run_sync(claude_cloud_auth.public_config)


def _parse_cloud_request(payload: Any) -> ClaudeCloudRequest:
    """The PUT body as :class:`ClaudeCloudRequest`, or a 422 that never holds a value.

    FastAPI's own validation error echoes the submitted body (``input``),
    secrets included, so this route reads the raw body and reports only the
    field names and what is wrong with them.
    """
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail=[
            {"loc": ["body"], "msg": "Send a JSON object.", "type": "model_attributes_type"}])
    try:
        return ClaudeCloudRequest.model_validate(payload)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=[
            {"loc": ["body", *[str(part) for part in err["loc"]]], "msg": err["msg"], "type": err["type"]}
            for err in exc.errors(include_url=False, include_context=False, include_input=False)
        ]) from None


@router.put("/claude-auth/cloud", openapi_extra={"requestBody": {"content": {"application/json": {
    "schema": ClaudeCloudRequest.model_json_schema()}}, "required": True}})
async def put_claude_cloud(payload: Any = Body(None), token: str = Depends(require_admin)):
    """Save the cloud provider or gateway (owner only). Write-only secrets.

    Needs ``acknowledge_warning``. Secrets are stored encrypted like the
    Anthropic API key (409 when credential storage is locked). With
    ``activate`` Claude is switched to cloud mode in the same call. A body
    that does not validate gets a 422 naming the fields, never their values.
    """
    from app.core import claude_auth_mode, claude_cloud_auth

    request = _parse_cloud_request(payload)

    if not request.acknowledge_warning:
        raise HTTPException(status_code=400, detail=_CLOUD_ACK_DETAIL)

    if not isinstance(request.values, dict):
        raise HTTPException(status_code=400, detail="values must be an object of field names to text.")

    def _apply() -> dict:
        try:
            config = claude_cloud_auth.save(request.method, request.values)
        except claude_cloud_auth.CloudStorageLocked:
            raise HTTPException(status_code=409, detail=encryption.credential_storage_error()) from None
        except claude_cloud_auth.CloudConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        if request.activate:
            claude_auth_mode.set_mode(claude_auth_mode.MODE_CLOUD)
        return config

    config = await run_sync(_apply)
    return {**config, "auth": await claude_auth_payload()}


@router.delete("/claude-auth/cloud")
async def delete_claude_cloud(token: str = Depends(require_admin)):
    """Delete the saved cloud provider or gateway and its secrets (owner only).

    The auth mode is left as it is, like removing the Anthropic API key: in
    cloud mode new Claude runs are then refused until the owner sets one up
    again or picks another mode. Nothing falls back to another credential.
    """
    from app.core import claude_cloud_auth

    await run_sync(claude_cloud_auth.clear)
    return {"success": True, "auth": await claude_auth_payload()}


# ============================================================================
# Core owner policy (UI is added in the area follow-ups)
# ============================================================================

class OwnerPolicyUpdate(BaseModel):
    model_config = {"extra": "forbid"}

    network_require_token_binding: Optional[bool] = None
    network_peer_terminals: Optional[bool] = None
    session_expire_days: Optional[int] = None
    learner_daily_calls: Optional[int] = None
    learner_enabled: Optional[bool] = None


@router.get("/owner-policy")
async def get_owner_policy(token: str = Depends(require_auth)):
    from app.core import owner_settings

    return await run_sync(owner_settings.read)


@router.put("/owner-policy")
async def put_owner_policy(request: OwnerPolicyUpdate, token: str = Depends(require_admin)):
    from app.core import owner_settings

    try:
        return await run_sync(lambda: owner_settings.write(request.model_dump(exclude_unset=True)))
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid owner policy setting")


# ============================================================================
# Subscription loop guard
# ============================================================================

class LoopGuardUpdate(BaseModel):
    enabled: Optional[bool] = None
    session_turns_per_hour: Optional[int] = None
    install_turns_per_hour: Optional[int] = None
    worker_max_minutes: Optional[int] = None


@router.get("/loop-guard")
async def get_loop_guard(token: str = Depends(require_auth)):
    """The subscription loop guard: settings, defaults, whether it applies
    (enabled and Claude Code in subscription mode), this hour's unattended
    turn count, and the turns it holds for confirmation."""
    from app.core import loop_guard

    return await run_sync(loop_guard.status_payload)


@router.put("/loop-guard")
async def set_loop_guard(request: LoopGuardUpdate, token: str = Depends(require_admin)):
    """Change the loop guard settings (admin only)."""
    from app.core import loop_guard

    try:
        await run_sync(lambda: loop_guard.update_config(**request.model_dump()))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await run_sync(loop_guard.status_payload)


@router.post("/loop-guard/held/{held_id}/confirm")
async def confirm_loop_guard_turn(held_id: str, token: str = Depends(require_admin)):
    """Run a held turn now, past the budget (admin only)."""
    from app.core import loop_guard

    turn_id = await loop_guard.confirm_held(held_id)
    if turn_id is None:
        raise HTTPException(status_code=404, detail="That held turn is gone")
    return {"success": True, "turn_id": turn_id}


@router.post("/loop-guard/held/{held_id}/dismiss")
async def dismiss_loop_guard_turn(held_id: str, token: str = Depends(require_admin)):
    """Drop a held turn without running it (admin only)."""
    from app.core import loop_guard

    if await run_sync(loop_guard.take_held, held_id) is None:
        raise HTTPException(status_code=404, detail="That held turn is gone")
    return {"success": True}


# ============================================================================
# Resume when a usage limit resets (every provider)
# ============================================================================

class LimitResumeUpdate(BaseModel):
    resume_on_reset: Optional[StrictBool] = None
    compact_before_resume: Optional[StrictBool] = None


@router.get("/limit-resume")
async def get_limit_resume(token: str = Depends(require_auth)):
    """The "Resume when the limit resets" and "Compact before resuming"
    switches, which apply to every provider, plus their defaults."""
    from app.core import limit_resume

    return await run_sync(limit_resume.all_settings)


async def _update_limit_resume(request: LimitResumeUpdate):
    from app.core import limit_resume

    try:
        await run_sync(lambda: limit_resume.update_settings(
            resume_on_reset=request.resume_on_reset,
            compact_before_resume=request.compact_before_resume,
        ))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await run_sync(limit_resume.all_settings)


@router.put("/limit-resume")
async def set_limit_resume(request: LimitResumeUpdate, token: str = Depends(require_admin)):
    """Change the switches (admin only). Omitted fields keep their value; an
    empty body is a 400."""
    return await _update_limit_resume(request)


class PrWatchSettingsUpdate(BaseModel):
    mode: Optional[str] = None
    max_wakes_per_day: Optional[float] = None
    max_usd_per_day: Optional[float] = None
    idle_days: Optional[float] = None
    max_repeat_failures: Optional[float] = None
    trusted_bots: Optional[List[str]] = None


@router.get("/pr-watch")
async def get_pr_watch_settings(token: str = Depends(require_auth)):
    """PR watch limits (Settings > Usage): mode, wakes and dollars per PR per
    day, quiet days before a watch ends, repeated failures, allowed bots."""
    from app.core import pr_watch

    return await run_sync(pr_watch.all_settings)


@router.put("/pr-watch")
async def set_pr_watch_settings(request: PrWatchSettingsUpdate, token: str = Depends(require_admin)):
    """Change PR watch limits (admin only). Omitted fields keep their value."""
    from app.core import pr_watch

    changes = request.model_dump(exclude_none=True)
    try:
        await run_sync(lambda: pr_watch.update_settings(**changes))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await run_sync(pr_watch.all_settings)


@router.put("/limit-resume/{provider_key}", include_in_schema=False)
async def set_limit_resume_for_provider(
    provider_key: str, request: LimitResumeUpdate, token: str = Depends(require_admin),
):
    """Older clients set the switches per provider; they are global now, so
    the provider in the path is ignored."""
    return await _update_limit_resume(request)


# ============================================================================
# Chat instructions (system prompt)
# ============================================================================
#
# Shown in Settings as "Chat instructions". The setting was called "security
# instructions" before; the stored key ``security_instructions`` and the
# ``/security-instructions`` routes stay so saved customisations, network sync
# and older clients keep working. ``/chat-instructions`` is the current name.

class SecurityInstructionsResponse(BaseModel):
    """Response model for the chat instructions."""
    current: str
    default: str
    is_customized: bool


class SecurityInstructionsUpdateRequest(BaseModel):
    """Request model for updating the chat instructions."""
    instructions: str


@router.get("/chat-instructions", response_model=SecurityInstructionsResponse)
@router.get("/security-instructions", response_model=SecurityInstructionsResponse)
async def get_security_instructions(token: str = Depends(require_admin)):
    """
    Get the chat instructions that are added to all system prompts.

    Returns both the current active instructions (custom or default) and the
    original default instructions for comparison/revert purposes.

    Admin only.
    """
    custom_instructions = await run_sync(database.get_system_setting, "security_instructions")

    return SecurityInstructionsResponse(
        current=custom_instructions if custom_instructions else DEFAULT_SECURITY_INSTRUCTIONS,
        default=DEFAULT_SECURITY_INSTRUCTIONS,
        is_customized=custom_instructions is not None
    )


@router.put("/chat-instructions")
@router.put("/security-instructions")
async def update_security_instructions(
    request: SecurityInstructionsUpdateRequest,
    token: str = Depends(require_admin)
):
    """
    Update the chat instructions that are added to all system prompts.

    The instructions are prepended to all system prompts sent to Claude.
    This allows customizing the base behavior across all profiles.

    Admin only.
    """
    instructions = request.instructions.strip()

    if not instructions:
        raise HTTPException(
            status_code=400,
            detail="Instructions cannot be empty. Use DELETE to revert to default."
        )

    await run_sync(database.set_system_setting, "security_instructions", instructions)

    return {
        "success": True,
        "message": "Chat instructions updated successfully"
    }


@router.delete("/chat-instructions")
@router.delete("/security-instructions")
async def revert_security_instructions(token: str = Depends(require_admin)):
    """
    Revert the chat instructions to the default.

    This removes any custom instructions and returns to using the built-in default.

    Admin only.
    """
    # Use the registered helper so a committed reset also publishes to peers.
    await run_sync(database.delete_system_setting, "security_instructions")

    return {
        "success": True,
        "message": "Chat instructions reverted to default"
    }


# ============================================================================
# Voice mode
# ============================================================================
#
# Runtime-editable knobs stored as plain ``system_settings`` values (they
# are NOT secrets — the OpenAI key itself lives encrypted on the model_providers
# row the voice session is funded by, never here). Stored/read through the same
# get_system_setting/set_system_setting helpers the chat-instructions
# section above uses, so a change takes effect without a restart.

# The realtime models a voice session may run on. Anything outside this
# allowlist is rejected on write, so a typo can never reach OpenAI.
from app.core.voice_models import (
    CODEX_MODEL, CODEX_MODELS, ENGINE_IDS, ENGINES, FAL_PROVIDER_ID, GATED_LIVE_MODELS, LIVE_MODEL, LIVE_MODELS,
    default_voice_for, engine_label, voices_for,
)
DEFAULT_VOICE_MODEL = LIVE_MODEL
# New calls may choose only these engines; legacy bindings stay readable.
VOICE_ENGINES = ENGINE_IDS


def _default_voice_for(model: str) -> str:
    return default_voice_for(model)


def _options_key(model: str) -> str:
    # GPT-Live-1.1 and 1.2 share GPT Live 1's saved prompts and controls (and
    # the subscription versions share theirs), so moving between versions (or
    # falling back) keeps what the owner wrote.
    if model in LIVE_MODELS:
        return f"voice_options:{LIVE_MODEL}"
    return f"voice_options:{CODEX_MODEL if model in CODEX_MODELS else model}"


def _gated_available(model: str, pinned_provider_id: Optional[str]) -> bool:
    from app.core import voice_availability
    return voice_availability.selected_available(pinned_provider_id, model)


def offered_voice_engines(pinned_provider_id: Optional[str]) -> list[dict]:
    """Engines Settings offers now; gated ones only once their check passed."""
    return [
        {"id": engine["id"], "label": engine["label"], "funding": engine["funding"]}
        for engine in ENGINES
        if not engine.get("gated") or (engine["id"] in GATED_LIVE_MODELS and _gated_available(engine["id"], pinned_provider_id))
    ]
# Total wall-clock budget for one call. Provider session limits (OpenAI's
# 60-minute session, GPT Live and Grok expiry) are bridged by renewing the
# provider session; this is the separate "don't leave a call running all week"
# ceiling. 0 means no limit: the call lasts while the caller stays connected.
DEFAULT_VOICE_MAX_CALL_MINUTES = 240

VOICE_MODE_ENABLED_KEY = "voice_mode_enabled"
VOICE_MODEL_KEY = "voice_model"
VOICE_VOICE_KEY = "voice_voice"
VOICE_PROVIDER_ID_KEY = "voice_provider_id"
VOICE_MAX_CALL_MINUTES_KEY = "voice_max_call_minutes"


class VoiceSettingsResponse(BaseModel):
    """Current voice-mode configuration."""
    voice_mode_enabled: bool
    voice_model: str
    voice_voice: str
    voice_provider_id: Optional[str] = None
    voice_max_call_minutes: int
    voice_input_model: str = "fal-ai/whisper"
    voice_input_models: list[dict] = Field(default_factory=list)
    voice_input_mode: str = "auto"
    voice_input_silence_seconds: int = 5
    # Compatibility field for older clients; app tools are no longer a preference.
    voice_app_tools_enabled: bool = True
    model_details: dict = Field(default_factory=dict)
    voice_options: dict = Field(default_factory=dict)
    # Engines Settings may offer now: ``[{id, label, funding}]``.
    voice_engines: list[dict] = Field(default_factory=list)


class VoiceSettingsUpdateRequest(BaseModel):
    """Partial update — only the keys present in the body are written.

    ``voice_provider_id: null`` explicitly CLEARS the pinned provider (the
    resolver then falls back to "the single eligible row"), which is why the
    handler keys off ``model_fields_set`` rather than treating None as absent.
    """
    voice_mode_enabled: Optional[bool] = None
    voice_model: Optional[str] = None
    voice_voice: Optional[str] = None
    voice_provider_id: Optional[str] = None
    voice_max_call_minutes: Optional[int] = None
    voice_input_model: Optional[str] = None
    voice_input_mode: Optional[str] = None
    voice_input_silence_seconds: Optional[int] = Field(default=None, strict=True, ge=1, le=60)
    voice_options: Optional[dict] = None
    voice_options_model: Optional[str] = None
    # Deprecated compatibility input: accepted but ignored, including False/null.
    voice_app_tools_enabled: Optional[bool] = None


def _truthy_setting(raw: Optional[str]) -> bool:
    return (raw or "").strip().lower() in ("1", "true", "on", "yes")


def get_voice_options(model: str) -> dict:
    import json
    from app.core.voice_options import validate_options
    retired = ("delegation_type", "delegation_model", "delegation_effort")
    try:
        value = json.loads(database.get_system_setting(_options_key(model)) or "{}")
        if not isinstance(value, dict):
            raise ValueError("Voice options must be an object")
        if model in (*LIVE_MODELS, *CODEX_MODELS):
            # Retire settings-level overrides without discarding saved prompts.
            for key in retired:
                value.pop(key, None)
        options = validate_options(model, value)
    except (ValueError, TypeError):
        logger.warning("Invalid saved options for voice model %s; using defaults", model)
        options = validate_options(model, {})
    if model in LIVE_MODELS:
        for key in retired:
            options.pop(key, None)
    return options


def get_voice_settings(*, gate_saved_pin: bool = True) -> dict:
    """Read the voice knobs, applying defaults for unset/invalid values.

    Plain function (no auth, no request) so the voice router can call it
    directly; the endpoint below is a thin wrapper over it.

    ``gate_saved_pin=False`` keeps a saved gated GPT Live engine and its voice
    instead of checking them against the saved pin: a new call checks the key
    that actually funds it (``app.api.voice._available_call_model``).
    """
    raw_minutes = database.get_system_setting(VOICE_MAX_CALL_MINUTES_KEY)
    try:
        max_minutes = int(raw_minutes) if raw_minutes else DEFAULT_VOICE_MAX_CALL_MINUTES
    except (TypeError, ValueError):
        max_minutes = DEFAULT_VOICE_MAX_CALL_MINUTES
    if max_minutes < 0:
        max_minutes = DEFAULT_VOICE_MAX_CALL_MINUTES

    from app.core.voice_input_settings import get_voice_input_model

    input_mode = database.get_system_setting("voice_input_mode")
    if input_mode not in ("auto", "toggle"):
        input_mode = "auto"
    try:
        silence_seconds = int(database.get_system_setting("voice_input_silence_seconds") or "5")
    except (TypeError, ValueError):
        silence_seconds = 5
    if not 1 <= silence_seconds <= 60:
        silence_seconds = 5

    # Legacy bindings remain readable; new calls choose a supported engine.
    model = database.get_system_setting(VOICE_MODEL_KEY)
    if model not in VOICE_ENGINES:
        model = DEFAULT_VOICE_MODEL

    provider_id = (database.get_system_setting(VOICE_PROVIDER_ID_KEY) or "").strip() or None
    if provider_id == FAL_PROVIDER_ID:
        provider_id = None
    if gate_saved_pin and model in GATED_LIVE_MODELS and not _gated_available(model, provider_id):
        # Not (or no longer) visible to this key: calls quietly use GPT Live 1,
        # which shares its saved options (a 1.2-only voice uses the default).
        model = LIVE_MODEL

    voice = (database.get_system_setting(VOICE_VOICE_KEY) or "").strip()
    if voice not in voices_for(model):
        voice = _default_voice_for(model)

    return {
        "voice_mode_enabled": _truthy_setting(database.get_system_setting(VOICE_MODE_ENABLED_KEY)),
        "voice_model": model,
        "voice_voice": voice,
        "voice_provider_id": provider_id,
        "voice_max_call_minutes": max_minutes,
        "voice_input_model": get_voice_input_model(),
        "voice_input_mode": input_mode,
        "voice_input_silence_seconds": silence_seconds,
        "voice_app_tools_enabled": True,
        "voice_options": get_voice_options(model),
    }


def _voice_settings_response(value: dict) -> VoiceSettingsResponse:
    from app.core.voice_models import model_details
    from app.api.settings_audio import _model_provider
    return VoiceSettingsResponse(
        **value,
        voice_input_models=[
            {"id": model_id, "name": info["name"], "provider": _model_provider(model_id, info)}
            for model_id, info in STT_MODELS.items()
        ],
        model_details=model_details(value["voice_model"], value.get("voice_options")),
        voice_engines=offered_voice_engines(value.get("voice_provider_id")),
    )


def _read_voice_settings_response() -> VoiceSettingsResponse:
    return _voice_settings_response(get_voice_settings())


@router.get("/voice", response_model=VoiceSettingsResponse)
async def get_voice_settings_endpoint(token: str = Depends(require_auth)):
    """Get the current voice-mode settings (defaults applied)."""
    from app.core import voice_availability
    # Whether GPT-Live-1.1 and 1.2 are offered depends on the selected OpenAI key (cached).
    await voice_availability.refresh_from_settings()
    # Keep all synchronous settings reads in one worker hop.
    return await run_sync(_read_voice_settings_response)


@router.put("/voice", response_model=VoiceSettingsResponse)
async def update_voice_settings(
    request: VoiceSettingsUpdateRequest,
    token: str = Depends(require_admin)
):
    """Update voice-mode settings. Only the supplied keys are written.

    Validation: ``voice_model`` must be in the allowlist, ``voice_max_call_minutes``
    must be 0 (no limit) or positive, and a non-empty ``voice_provider_id`` must name a provider
    row that is eligible to fund voice calls, or the configured fal.ai voice
    provider. Provider, model, and voice must form a valid combination.

    Admin only.
    """
    def _apply() -> dict:
        """Validate the complete provider/model/voice combination before writing."""

        supplied = request.model_fields_set
        if "voice_input_model" in supplied:
            from app.api.settings_audio import STT_MODELS
            if request.voice_input_model not in STT_MODELS:
                raise HTTPException(400, "Choose a supported voice transcription model.")
        current = get_voice_settings()
        if "voice_input_mode" in supplied and request.voice_input_mode not in ("auto", "toggle"):
            raise HTTPException(400, "voice_input_mode must be auto or toggle")
        if "voice_input_silence_seconds" in supplied and request.voice_input_silence_seconds is None:
            raise HTTPException(400, "voice_input_silence_seconds must be an integer from 1 to 60")
        model = request.voice_model if "voice_model" in supplied else current["voice_model"]
        provider = request.voice_provider_id if "voice_provider_id" in supplied else current["voice_provider_id"]
        provider = (provider or "").strip() or None
        if model not in VOICE_ENGINES:
            raise HTTPException(400, "Choose one of the listed voice engines.")
        if provider:
            from app.api.voice import _eligible_provider_row, provider_matches_model
            row = _eligible_provider_row(provider)
            if not row or not provider_matches_model(row, model):
                if "voice_provider_id" in supplied:
                    raise HTTPException(400, "Choose a provider for the selected voice engine; ChatGPT and SuperGrok voice need their connected subscription login.")
                # Eligibility can recover (disabled or needs reauth). Keep the
                # preference unless its row is gone or cannot fund this engine.
                row = database.get_model_provider(provider)
                if not row or not provider_matches_model(row, model):
                    provider = None
        if model in GATED_LIVE_MODELS and "voice_model" in supplied and not _gated_available(model, provider):
            raise HTTPException(400, f"{engine_label(model)} isn't available for this OpenAI API key yet.")
        voice = request.voice_voice if "voice_voice" in supplied else current["voice_voice"]
        if voice not in voices_for(model):
            if "voice_voice" in supplied:
                raise HTTPException(400, f"voice_voice must be one of {list(voices_for(model))}")
            voice = _default_voice_for(model)
        minutes = request.voice_max_call_minutes if "voice_max_call_minutes" in supplied else current["voice_max_call_minutes"]
        if minutes is None or minutes < 0:
            raise HTTPException(
                400, "voice_max_call_minutes must be 0 (no limit) or a positive integer")

        options = get_voice_options(model)
        if "voice_options" in supplied:
            if request.voice_options_model is not None and request.voice_options_model != model:
                raise HTTPException(409, "The selected voice model changed. Reload settings before saving.")
            if request.voice_options is None:
                raise HTTPException(400, "voice_options must be an object; use an empty string to reset a prompt.")
            from app.core.voice_options import validate_options
            if request.voice_options.keys() & {"delegation_type", "delegation_model", "delegation_effort"}:
                raise HTTPException(400, "Choose the model and effort in the chat composer, not voice settings.")
            try:
                options = validate_options(model, {**options, **request.voice_options})
            except (ValueError, TypeError) as exc:
                raise HTTPException(400, f"Invalid voice options: {exc}") from exc

        if supplied & {"voice_model", "voice_provider_id", "voice_voice"}:
            stored_model = database.get_system_setting(VOICE_MODEL_KEY)
            if "voice_model" not in supplied and stored_model in GATED_LIVE_MODELS and model == LIVE_MODEL:
                # Keep a gated choice that is only falling back for now.
                model = stored_model
            if "voice_voice" not in supplied and model == stored_model:
                # The saved engine stays: keep its saved voice, not the voice
                # of a temporary fallback (a 1.2-only voice, for example).
                stored_voice = (database.get_system_setting(VOICE_VOICE_KEY) or "").strip()
                if stored_voice in voices_for(model):
                    voice = stored_voice
            database.set_system_setting(VOICE_MODEL_KEY, model)
            database.set_system_setting(VOICE_VOICE_KEY, voice)
            if provider:
                database.set_system_setting(VOICE_PROVIDER_ID_KEY, provider)
            else:
                database.delete_system_setting(VOICE_PROVIDER_ID_KEY)
        if "voice_options" in supplied:
            import json
            for key in ("delegation_type", "delegation_model", "delegation_effort"):
                options.pop(key, None)
            database.set_system_setting(_options_key(model), json.dumps(options))
        if "voice_max_call_minutes" in supplied:
            database.set_system_setting(VOICE_MAX_CALL_MINUTES_KEY, str(minutes))
        if "voice_mode_enabled" in supplied:
            database.set_system_setting(VOICE_MODE_ENABLED_KEY, "true" if request.voice_mode_enabled else "false")
        for key in ("voice_input_model", "voice_input_mode", "voice_input_silence_seconds"):
            if key in supplied:
                database.set_system_setting(key, str(getattr(request, key)))
        return _voice_settings_response(get_voice_settings())

    from app.core import voice_availability
    # Check gated GPT Live engines against the provider this save would leave pinned.
    if "voice_provider_id" in request.model_fields_set:
        await voice_availability.refresh((request.voice_provider_id or "").strip() or None)
    else:
        await voice_availability.refresh_from_settings()
    return await run_sync(_apply)


# ============================================================================
# Text generation (internal one-shot AI calls)
# ============================================================================

class TextGenerationSettingsResponse(BaseModel):
    """The model + effort every internal generation call runs on.

    ``model`` is the raw picker value — a bare id/alias, or a
    ``prov:<providerId>:<modelId>`` composite. Empty means "not configured",
    which resolves to the registry default at call time. ``effort`` is empty
    for the provider's own default.
    """
    text_generation_model: str = ""
    text_generation_effort: str = ""


class TextGenerationSettingsUpdateRequest(BaseModel):
    """Partial update — only the keys present in the body are written."""
    text_generation_model: Optional[str] = None
    text_generation_effort: Optional[str] = None


def get_text_generation_settings() -> Dict[str, str]:
    """Read the stored text-generation binding (empty strings when unset)."""
    from app.core.generation_options import (
        TEXT_GENERATION_EFFORT_KEY,
        TEXT_GENERATION_MODEL_KEY,
    )

    return {
        "text_generation_model":
            (database.get_system_setting(TEXT_GENERATION_MODEL_KEY) or "").strip(),
        "text_generation_effort":
            (database.get_system_setting(TEXT_GENERATION_EFFORT_KEY) or "").strip(),
    }


@router.get("/text-generation", response_model=TextGenerationSettingsResponse)
async def get_text_generation_settings_endpoint(token: str = Depends(require_auth)):
    """Get the model and effort used for internal text generation."""
    return TextGenerationSettingsResponse(**await run_sync(get_text_generation_settings))


@router.put("/text-generation", response_model=TextGenerationSettingsResponse)
async def update_text_generation_settings(
    request: TextGenerationSettingsUpdateRequest,
    token: str = Depends(require_admin)
):
    """Update the text-generation model / effort. Admin only.

    A ``prov:<providerId>:<modelId>`` model is validated against the provider
    row so a model that the provider does not serve is refused here
    rather than failing every commit-message generation afterwards. An empty
    string on either key clears it back to the default.
    """
    def _apply() -> dict:
        """Validation, writes and the closing re-read in ONE hop.

        Read-decide-write: ``validate_provider_model`` reads the provider
        row and its verdict gates the write.
        """
        from app.core.generation_options import (
            TEXT_GENERATION_EFFORT_KEY,
            TEXT_GENERATION_MODEL_KEY,
            VALID_EFFORTS,
        )

        provided = request.model_fields_set

        if "text_generation_model" in provided:
            model = (request.text_generation_model or "").strip()
            if not model:
                database.delete_system_setting(TEXT_GENERATION_MODEL_KEY)
            else:
                from app.core.query_options import decode_provider_model

                decoded = decode_provider_model(model)
                if decoded:
                    from app.core.provider_agent import validate_provider_model

                    validation = validate_provider_model(
                        decoded[0], decoded[1], require_servable=False
                    )
                    if not validation.ok:
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                validation.reason
                                or f"Model {decoded[1]!r} is not available on that provider."
                            ),
                        )
                database.set_system_setting(TEXT_GENERATION_MODEL_KEY, model)

        if "text_generation_effort" in provided:
            effort = (request.text_generation_effort or "").strip()
            if not effort:
                database.delete_system_setting(TEXT_GENERATION_EFFORT_KEY)
            elif effort not in VALID_EFFORTS:
                raise HTTPException(
                    status_code=400,
                    detail=f"text_generation_effort must be one of {list(VALID_EFFORTS)}",
                )
            else:
                database.set_system_setting(TEXT_GENERATION_EFFORT_KEY, effort)

        return get_text_generation_settings()

    return TextGenerationSettingsResponse(**await run_sync(_apply))


# ============================================================================
# Commit and PR attribution
# ============================================================================

class CommitAttributionResponse(BaseModel):
    enabled: bool


class CommitAttributionUpdateRequest(BaseModel):
    enabled: StrictBool


@router.get("/commit-attribution", response_model=CommitAttributionResponse)
async def get_commit_attribution(token: str = Depends(require_auth)):
    """Owner-wide attribution policy (enabled by default)."""
    from app.core import commit_attribution

    return CommitAttributionResponse(enabled=await run_sync(commit_attribution.read))


@router.put("/commit-attribution", response_model=CommitAttributionResponse)
async def update_commit_attribution(
    request: CommitAttributionUpdateRequest,
    token: str = Depends(require_admin),
):
    """Save the network-shared policy. Applies at the next session connect."""
    from app.core import commit_attribution

    await run_sync(commit_attribution.write, request.enabled)
    return CommitAttributionResponse(enabled=request.enabled)


# ============================================================================
# Claude compaction
# ============================================================================

class ClaudeCompactionResponse(BaseModel):
    enabled: bool


class ClaudeCompactionUpdateRequest(BaseModel):
    enabled: StrictBool


@router.get("/claude-compaction", response_model=ClaudeCompactionResponse)
async def get_claude_compaction(token: str = Depends(require_auth)):
    """Whether Claude sessions compact through AI Shuffle (on by default)."""
    from app.core import claude_compaction

    return ClaudeCompactionResponse(enabled=await run_sync(claude_compaction.read))


@router.put("/claude-compaction", response_model=ClaudeCompactionResponse)
async def update_claude_compaction(
    request: ClaudeCompactionUpdateRequest,
    token: str = Depends(require_admin),
):
    """Save the network-shared setting. Applies at the next Claude session start."""
    from app.core import claude_compaction

    await run_sync(claude_compaction.write, request.enabled)
    return ClaudeCompactionResponse(enabled=request.enabled)


# ============================================================================
# Subagent default (#1827)
# ============================================================================

class SubagentDefaultResponse(BaseModel):
    """The model every unpinned agent runs on.

    The app's model id format: a Claude alias or a
    ``prov:<providerId>:<modelId>`` composite. ``model`` null means no default
    is set: an unpinned agent's start is refused until the owner picks one.
    """
    model: Optional[str] = None


class SubagentDefaultUpdateRequest(BaseModel):
    """Replace the setting. ``allowed`` (the retired "models agents may choose
    from" list, #1830) is accepted from older pages and ignored."""
    model: Optional[str] = None
    allowed: Optional[List[str]] = None


@router.get("/subagent-default", response_model=SubagentDefaultResponse)
async def get_subagent_default(token: str = Depends(require_auth)):
    """The subagent default."""
    from app.core import subagent_default

    return SubagentDefaultResponse(**await run_sync(subagent_default.payload))


@router.put("/subagent-default", response_model=SubagentDefaultResponse)
async def update_subagent_default(
    request: SubagentDefaultUpdateRequest,
    token: str = Depends(require_admin),
):
    """Save the subagent default. Owner only.

    The id must be a model this install can run: a Claude alias from the
    registry, or a model in an enabled provider's curated list. A bad id is a
    400 and nothing is saved. The setting is shared with the owner's other
    workers through the network's settings sync.
    """
    from app.core import subagent_default

    def _apply() -> dict:
        try:
            subagent_default.write(request.model)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return subagent_default.payload()

    return SubagentDefaultResponse(**await run_sync(_apply))
