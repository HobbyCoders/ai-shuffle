"""
Model Catalog API — Dynamic fal.ai model discovery

Provides endpoints to browse, search, and filter the full fal.ai model library.
The catalog is fetched from fal.ai's platform API and kept in a local file.
"""

import logging
from typing import Optional

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.api.auth import require_auth
from app.services.fal_catalog import catalog_service
from app.services.fal_schema import schema_service
from app.core import fal_credential
from app.db.async_database import run_sync

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/catalog", tags=["Model Catalog"], dependencies=[Depends(require_auth)])


def _callers_key(request: Request) -> Optional[str]:
    """The key this caller may use. Without one fal still answers both reads below."""
    api_user = getattr(request.state, "api_user", None)
    return fal_credential.api_key(api_user["id"] if api_user else None)


@router.get("/models")
async def list_models(
    request: Request,
    q: Optional[str] = Query(None, description="Search by name, description, or endpoint ID"),
    category: Optional[str] = Query(None, description="Filter by fal.ai category (e.g., text-to-image)"),
    tool_type: Optional[str] = Query(None, description="Filter by tool type (e.g., image_generation)"),
    output_type: Optional[str] = Query(None, description="Filter by output type (image, video, 3d, audio, text)"),
):
    """
    List all available fal.ai models with optional search and filtering.

    Answers from the saved catalog at once; a stale one (>1 hour old) is
    refreshed behind the reply. ``price`` is the price of a run with default
    options as last read with the owner's key, so only the owner gets it.
    """
    try:
        await catalog_service.ensure()
    except Exception as e:
        logger.warning(f"Background catalog refresh failed: {e}")
    prices = (getattr(request.state, "api_user", None) is None
              and catalog_service.knows(await run_sync(fal_credential.api_key)))

    models = catalog_service.search(
        q=q,
        category=category,
        tool_type=tool_type,
        output_type=output_type,
    )

    return {
        "models": [m.to_dict(prices) for m in models],
        "total": len(models),
        "catalog_size": catalog_service.model_count,
    }


class ShownModels(BaseModel):
    endpoint_ids: list[str] = Field(max_length=500)


@router.post("/prices")
async def shown_prices(body: ShownModels, request: Request):
    """The stored prices of the models on screen. Those not read yet are read
    first, behind this answer: ask again while ``reading`` is true. ``missing``
    counts the models of the whole catalog that have no price yet. Only the
    owner gets prices."""
    await catalog_service.ensure()
    key = await run_sync(fal_credential.api_key)
    if getattr(request.state, "api_user", None) is not None or not catalog_service.knows(key):
        return {"models": {}, "reading": False, "missing": 0}
    catalog_service.price_soon(body.endpoint_ids, key)
    asked = set(body.endpoint_ids)
    return {"models": {m.endpoint_id: {"price": m.price_view(), "unavailable": m.unavailable}
                       for m in catalog_service.search() if m.endpoint_id in asked},
            **catalog_service.progress(key)}


@router.get("/schema")
async def get_model_schema(
    request: Request,
    endpoint_id: str = Query(..., description="fal.ai endpoint ID to fetch the input schema for"),
    refresh: bool = Query(False, description="Bypass the schema cache and re-fetch"),
):
    """Return the normalized OpenAPI input schema for a model.

    Drives the dynamic, model-specific parameter form in the UI. Returns
    ``found: False`` (not an error) when the model has no discoverable schema,
    so callers can fall back to a plain prompt input.
    """
    api_key = await run_sync(_callers_key, request)
    schema = await schema_service.get_schema(endpoint_id, api_key, force=refresh)
    if not schema:
        return {"found": False, "endpoint_id": endpoint_id}
    return {"found": True, "schema": schema.to_dict()}


@router.get("/categories")
async def list_categories(
):
    """List all available model categories with counts."""
    return {
        "categories": catalog_service.get_categories(),
        "total_models": catalog_service.model_count,
    }


@router.post("/refresh")
async def refresh_catalog(
    request: Request,
):
    """Force refresh the model catalog from fal.ai.

    When fal.ai cannot be read the cached catalog is kept and the answer is a
    502 with ``success: false``, the ``error`` and the ``cached_models`` count,
    rather than a success that reports the stale cache as fetched. A refresh
    already running (the agent's catalog search starts one too) is waited for,
    and its outcome is the answer.
    """
    api_key = await run_sync(_callers_key, request)
    count, error = await catalog_service.refresh_with_status(api_key)
    if error:
        return JSONResponse(status_code=502, content={
            "detail": f"Could not refresh the model catalog: {error}. Still using the {count} cached models.",
            "success": False,
            "error": error,
            "cached_models": count,
            "categories": catalog_service.get_categories(),
        })
    return {
        "success": True,
        "models_fetched": count,
        # What this refresh found: {"new", "changed", "removed"}.
        "changes": catalog_service.last_changes,
        "categories": catalog_service.get_categories(),
    }
