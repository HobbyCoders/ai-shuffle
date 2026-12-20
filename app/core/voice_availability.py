"""Whether the selected OpenAI API key can use a gated GPT Live engine.

GPT-Live-1.1 and GPT-Live-1.2 are each checked on their own: an engine
appears in Settings only after ``GET /v1/models/<id>`` answers 200 for the
provider a call would run on. Results are cached per engine and provider (6 h
when found, 1 h on 404, 10 min on any other answer) and tied to a fingerprint
of the key, so a re-entered key is checked again. The key itself is never
logged or stored here.

Synchronous readers (settings, call creation) only read the cache; the async
``refresh_*`` helpers fill it before those reads.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from typing import Optional

from app.core.voice_models import GATED_LIVE_MODELS, LIVE_11_MODEL, LIVE_MODEL, engine_label

logger = logging.getLogger(__name__)

MODEL_URL = f"https://api.openai.com/v1/models/{LIVE_11_MODEL}"
FOUND_TTL_S = 6 * 3600
MISSING_TTL_S = 3600
ERROR_TTL_S = 600
PROBE_TIMEOUT_S = 8.0

_now = time.monotonic  # Patched by tests.

# (model, provider_id) -> (available, key fingerprint, monotonic expiry)
_cache: dict[tuple[str, str], tuple[bool, str, float]] = {}


def _fingerprint(api_key: str) -> str:
    return hashlib.sha256(api_key.encode()).hexdigest()[:16]


async def _fetch_status(api_key: str, model: str = LIVE_11_MODEL) -> int:
    """HTTP status of the model lookup. Raises on network failure."""
    from app.core.http_client import get_http_client
    from app.core.voice_endpoints import live_model_probe_url
    response = await get_http_client().get(
        live_model_probe_url(model), headers={"Authorization": f"Bearer {api_key}"},
        timeout=PROBE_TIMEOUT_S, follow_redirects=False,
    )
    return response.status_code


async def probe(provider_id: str, api_key: str, model: str = LIVE_11_MODEL) -> bool:
    """Whether ``api_key`` sees gated ``model``, from the cache when still fresh."""
    if model not in GATED_LIVE_MODELS:
        return False
    label = engine_label(model)
    fingerprint = _fingerprint(api_key)
    entry = _cache.get((model, provider_id))
    if entry and entry[1] == fingerprint and entry[2] > _now():
        return entry[0]
    try:
        status = await _fetch_status(api_key, model)
    except Exception as exc:  # Network errors can carry request headers; log the type only.
        logger.info("Voice: %s lookup failed (%s); hidden for now", label, type(exc).__name__)
        status = None
    available = status == 200
    ttl = FOUND_TTL_S if available else MISSING_TTL_S if status == 404 else ERROR_TTL_S
    if status not in (200, 404):
        logger.info("Voice: %s lookup answered %s; hidden for now", label, status)
    _cache[(model, provider_id)] = (available, fingerprint, _now() + ttl)
    return available


def cached(provider_id: Optional[str], model: str = LIVE_11_MODEL) -> bool:
    entry = _cache.get((model, provider_id or ""))
    return bool(entry and entry[0] and entry[2] > _now())


def selected_provider_row(pinned_provider_id: Optional[str]) -> Optional[dict]:
    """The OpenAI API-key row a GPT Live call would run on, or None. Sync."""
    from fastapi import HTTPException
    from app.api.voice import _resolve_provider_row
    try:
        return _resolve_provider_row(None, pinned_provider_id, None, LIVE_MODEL)
    except HTTPException:
        return None


def selected_available(pinned_provider_id: Optional[str], model: str = LIVE_11_MODEL) -> bool:
    """Cached answer for the row a GPT Live call would run on. Sync."""
    row = selected_provider_row(pinned_provider_id)
    return bool(row) and cached(row["id"], model)


async def refresh(pinned_provider_id: Optional[str], models: tuple[str, ...] = GATED_LIVE_MODELS) -> bool:
    """Look up (or reuse) each gated engine for the row a GPT Live call would run on.

    True when any of ``models`` is available.
    """
    from app.db.async_database import run_sync
    from app.core.provider.fluid_credentials import _decrypt_auth_token
    row = await run_sync(selected_provider_row, pinned_provider_id)
    if not row:
        return False
    try:
        api_key = await run_sync(_decrypt_auth_token, row)
    except Exception:
        api_key = None
    if not api_key:
        return False
    # Concurrent, so checking two versions takes no longer than checking one.
    return any(await asyncio.gather(*(probe(row["id"], api_key, model) for model in models)))


async def refresh_from_settings(pinned_provider_id: Optional[str] = None, *, only_if_stored: bool = False) -> None:
    """Warm the cache for the stored voice provider pin.

    ``only_if_stored`` limits the lookup to the saved engine when it is a gated
    one, so call start never adds a request for other engines.
    """
    from app.db import database
    from app.db.async_database import run_sync
    models = GATED_LIVE_MODELS
    if only_if_stored:
        stored = await run_sync(database.get_system_setting, "voice_model")
        if stored not in GATED_LIVE_MODELS:
            return
        models = (stored,)
    if pinned_provider_id is None:
        pinned_provider_id = (await run_sync(database.get_system_setting, "voice_provider_id") or "").strip() or None
    await refresh(pinned_provider_id, models)


def clear_cache() -> None:
    _cache.clear()
