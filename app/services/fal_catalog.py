"""
fal.ai Model Catalog Service

Every fal.ai model with what it takes to run and price it, kept in one file
(``fal-catalog.json`` in the data folder). The file is served at once; a
stale one is refreshed behind the caller. A refresh lists all models (cheap)
and reads the inputs, rate and default price only of new or changed ones,
saving as it goes, so it resumes where it stopped after a restart.
"""

import asyncio
import json
import logging
import os
import tempfile
import time
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Optional

import httpx
# Bound at import: tests swap the module's ``httpx`` for a stub client factory.
from httpx import HTTPStatusError, TimeoutException

from app.db.async_database import run_sync
from app.services import fal_pricing, fal_schema
from app.services.fal_schema import FalRequestFailed

logger = logging.getLogger(__name__)

# Map fal.ai categories to our internal tool types
CATEGORY_TO_TOOL_TYPE = {
    "text-to-image": "image_generation",
    "image-to-image": "image_editing",
    "text-to-video": "video_generation",
    "image-to-video": "image_to_video",
    "video-to-video": "video_generation",
    "text-to-3d": "text_to_3d",
    "image-to-3d": "image_to_3d",
    "3d-to-3d": "text_to_3d",
    "text-to-speech": "tts",
    "speech-to-text": "stt",
    "text-to-audio": "audio_generation",  # music / sound generation (Lyria, Stable Audio, ACE-Step, ...)
    "text-to-music": "audio_generation",
    "audio-to-audio": "audio_to_audio",  # remix / style transfer / restoration
    "audio-to-video": "video_generation",
}

# Categories that are deliberately excluded from the catalog (non-inference or
# unusable by the generic executor). Everything NOT listed here is kept — even
# if its category is unmapped — so new fal.ai categories never silently vanish.
SKIP_CATEGORIES = {
    "training",     # training-only models, not runnable for inference
    "unknown",      # no category metadata from fal.ai
    "",
}

# Fallback tool type for inference models whose category we don't explicitly map.
# Keeps them discoverable via searchModels / runnable via runFalModel.
GENERIC_TOOL_TYPE = "generic"

# Categories that produce specific output types (for generic executor).
# "text" is a reply to read (a caption, a transcript, JSON), not a media kind.
CATEGORY_TO_OUTPUT_TYPE = {
    "text-to-image": "image",
    "image-to-image": "image",
    "text-to-video": "video",
    "image-to-video": "video",
    "video-to-video": "video",
    "audio-to-video": "video",
    "text-to-3d": "3d",
    "image-to-3d": "3d",
    "3d-to-3d": "3d",
    "text-to-speech": "audio",
    "text-to-audio": "audio",
    "text-to-music": "audio",
    "audio-to-audio": "audio",
    "vision": "text",
    "llm": "text",
    "json": "text",
}

# Map the "...-to-X" suffix of a category to an output type, so we can infer the
# output of unmapped categories (used as a fallback for generic models).
_OUTPUT_SUFFIX_TO_TYPE = {
    "image": "image",
    "video": "video",
    "audio": "audio",
    "speech": "audio",
    "music": "audio",
    "sound": "audio",
    "3d": "3d",
    "mesh": "3d",
    "text": "text",
    "json": "text",
}


def resolve_tool_type(category: str) -> Optional[str]:
    """Resolve a fal.ai category to an internal tool type.

    Returns None only for categories we deliberately skip; any other (unmapped)
    inference category falls back to a generic tool type so it stays usable.
    """
    if category in SKIP_CATEGORIES:
        return None
    return CATEGORY_TO_TOOL_TYPE.get(category, GENERIC_TOOL_TYPE)


def resolve_output_type(category: str) -> Optional[str]:
    """Resolve a fal.ai category to an output type, inferring from the category
    name (e.g. "text-to-audio" -> "audio") when not explicitly mapped."""
    explicit = CATEGORY_TO_OUTPUT_TYPE.get(category)
    if explicit:
        return explicit
    suffix = category.rsplit("-to-", 1)[-1] if category else ""
    return _OUTPUT_SUFFIX_TO_TYPE.get(suffix)

FAL_CATALOG_API = "https://api.fal.ai/v1/models"
DEFAULT_CACHE_TTL = 3600  # 1 hour
# httpx's 30 s timeout is per operation, so a slow-dripping upstream could keep
# a paged fetch going far longer. The whole fetch gets this deadline, and a
# caller waiting on a refresh (its own or one already running) gives up after
# the fetch deadline plus a margin for the save, answering with the cache.
REFRESH_FETCH_TIMEOUT_SECONDS = 120.0
REFRESH_WAIT_TIMEOUT_SECONDS = REFRESH_FETCH_TIMEOUT_SECONDS + 30.0
# Well after boot: bring the catalog up to date before anyone asks for it.
WARM_SECONDS = 60.0
# A background refresh that failed is not tried again on every request.
RETRY_SECONDS = 60.0

FILE_NAME = "fal-catalog.json"
FILE_VERSION = 1
# A rate or default price older than this is read again behind the page showing it.
PRICE_TTL = 24 * 3600
# A price fal could not give is asked for again this soon.
FAILED_PRICE_TTL = 300
# fal keeps adding models to its estimates without marking them changed.
ESTIMATOR_TTL = 7 * 24 * 3600
# A model fal could not describe is asked about again this often.
UNAVAILABLE_TTL = 24 * 3600
# An unknown endpoint is not looked up again for this long.
UNKNOWN_TTL = 300
# Background reads, gently: fal shares these limits with real runs (about 10
# rate, 50 estimate and 5 past-cost reads a minute). Seconds between calls.
DETAIL_BATCH = 10
DETAIL_PAUSE = 0.5
RATE_PAUSE = 10.0
ESTIMATE_PAUSE = 2.0
TYPICAL_PAUSE = 30.0
SAVE_EVERY = 20.0
MAX_FAILURES = 6

NO_INPUTS = "fal.ai publishes no inputs for this model, so it cannot be run."
LIVE_ONLY = "This is a live streaming endpoint, which fal's job queue cannot run."


@dataclass
class CatalogModel:
    """A single model from the fal.ai catalog."""
    endpoint_id: str
    display_name: str
    category: str
    description: str
    status: str = "active"
    thumbnail_url: Optional[str] = None
    tags: list[str] = field(default_factory=list)
    group_key: Optional[str] = None
    group_label: Optional[str] = None
    updated_at: Optional[str] = None
    tool_type: Optional[str] = None
    output_type: Optional[str] = None
    # What running it takes, read once per ``updated_at``. Schemas are compact
    # JSON text: they are parsed only for the model at hand.
    schema: Optional[str] = None
    output_schema: Optional[str] = None
    details_for: Optional[str] = None  # the ``updated_at`` they were read for
    read_at: float = 0
    unavailable: Optional[str] = None  # why it cannot be run
    no_estimate_at: float = 0  # when fal said it does not estimate this model
    # Read with the owner's key, and dropped with it (``ACCOUNT_FIELDS``).
    rate: Optional[dict] = None
    rate_at: float = 0
    price: Optional[dict] = None  # of a run with default options
    price_at: float = 0
    typical: Optional[str] = None  # past cost of a run; "" when fal has none

    def to_dict(self, prices: bool = False) -> dict:
        """What the API lists; ``prices`` only for the key they were read with."""
        view = {f: getattr(self, f) for f in _PUBLIC}
        return {**view, **({"price": self.price_view()} if prices else {})}

    @property
    def has_details(self) -> bool:
        return self.details_for == (self.updated_at or "")

    def price_view(self) -> Optional[dict]:
        """The default-options price as shown, with the usual cost if there is no price."""
        if self.price and self.price.get("status") == "unknown" and self.typical:
            return {**self.price, "typical": self.typical}
        return self.price

    @classmethod
    def from_api_response(cls, data: dict) -> "CatalogModel":
        """Parse a single model from the fal.ai API response."""
        metadata = data.get("metadata", {})
        category = metadata.get("category", "unknown")
        group = metadata.get("group", {})

        return cls(
            endpoint_id=data.get("endpoint_id", ""),
            display_name=metadata.get("display_name", data.get("endpoint_id", "")),
            category=category,
            description=metadata.get("description", ""),
            status=metadata.get("status", "active"),
            thumbnail_url=metadata.get("thumbnail_url"),
            tags=metadata.get("tags", []),
            group_key=group.get("key") if group else None,
            group_label=group.get("label") if group else None,
            updated_at=metadata.get("updated_at"),
            tool_type=resolve_tool_type(category),
            output_type=resolve_output_type(category),
        )

    @classmethod
    def from_file(cls, row: dict) -> "CatalogModel":
        """Empty values are not in the file. Tool and output type follow this
        version's category map, not the file's."""
        model = cls(**{"display_name": "", "category": "", "description": "",
                       **{f.name: row[f.name] for f in fields(cls) if f.name in row}})
        model.tool_type, model.output_type = resolve_tool_type(model.category), resolve_output_type(model.category)
        return model


ACCOUNT_FIELDS = ("rate", "rate_at", "price", "price_at", "typical")
_DETAIL_FIELDS = ("schema", "output_schema", "details_for", "read_at", "unavailable", "no_estimate_at",
                  *ACCOUNT_FIELDS)
_PUBLIC = tuple(f.name for f in fields(CatalogModel) if f.name not in _DETAIL_FIELDS) + ("unavailable",)
_EMPTY = {f.name: f.default for f in fields(CatalogModel) if f.name in _DETAIL_FIELDS}


SAMPLE_PROMPT = "A preview of this model."


def _media_of(category: str) -> str:
    """The media a category's models start from ("" for text)."""
    source = category.split("-to-", 1)[0]
    return source if source in ("image", "video", "audio") else ""


def _by_text(item: dict) -> bool:
    """fal bills this request by the length of its text."""
    return any(c.get("metric") == "characters" for c in (item.get("per_request") or {}).get("components") or []
               if isinstance(c, dict))


def _describe_refresh_error(error: Exception) -> str:
    """A short, key-free reason a catalog fetch failed."""
    if isinstance(error, HTTPStatusError):
        return f"fal.ai answered HTTP {error.response.status_code}"
    if isinstance(error, (TimeoutException, asyncio.TimeoutError)):
        return "fal.ai did not answer in time"
    return f"could not reach fal.ai ({type(error).__name__})"


class FalCatalogService:
    """The fal.ai model catalog: memory in front of the catalog file.

    Without a ``path`` it only lists models, in memory: no file and no
    background reads. The app gives the shared instance its file at startup
    (``start``).
    """

    def __init__(self, cache_ttl: int = DEFAULT_CACHE_TTL, path: Optional[Path] = None):
        self._cache: list[CatalogModel] = []
        self._cache_ttl = cache_ttl
        self._path = path
        self._last_refresh: float = 0
        self._retry_at: float = 0
        self._refreshing = False
        self._refresh_task: Optional[asyncio.Task] = None
        self._fill_task: Optional[asyncio.Task] = None
        self._save_task: Optional[asyncio.Task] = None
        self._warm_task: Optional[asyncio.Task] = None
        self._save_lock = asyncio.Lock()
        self._saved_at: float = 0
        self._dirty = False
        self._scope: Optional[str] = None  # whose rates and prices these are
        # Models fal has estimated, for good: what a listing or a new schema
        # does to a model's row must not bring its base rate back as a price.
        self._estimated: set[str] = set()
        self._urgent: dict[str, None] = {}  # models shown now, read first
        self._wake: Optional[asyncio.Event] = None  # ends the background's pause early
        self._unknown: dict[str, float] = {}
        # What the last successful refresh found.
        self.last_changes: dict[str, int] = {"new": 0, "changed": 0, "removed": 0}

    @property
    def is_stale(self) -> bool:
        return time.time() - self._last_refresh > self._cache_ttl

    @property
    def model_count(self) -> int:
        return len(self._cache)

    # =========================================================================
    # The file
    # =========================================================================

    def start(self, path: Path) -> int:
        """Use ``path`` as the catalog file and load it. Call off the event loop."""
        self._path = path
        return self.load()

    def load(self) -> int:
        """Read the catalog file. A missing, damaged or other-version file is
        an empty catalog, which the next refresh rebuilds."""
        try:
            data = json.loads(self._path.read_bytes())
            if data["version"] != FILE_VERSION:
                raise ValueError(f"version {data['version']}")
            models = [CatalogModel.from_file(row) for row in data["models"]]
            self._last_refresh, self._scope, self._estimated = float(data["listed_at"]), data["scope"], set(data["estimated"])
        except FileNotFoundError:
            return 0
        except Exception as e:  # noqa: BLE001 - any damage means starting over, never a failed boot
            logger.warning(f"fal.ai catalog file not used, it will be rebuilt: {type(e).__name__}: {str(e)[:200]}")
            return 0
        self._cache = [m for m in models if m.tool_type is not None]
        logger.info(f"Loaded {len(self._cache)} fal.ai models (listed {(time.time() - self._last_refresh) / 60:.0f} min ago)")
        return len(self._cache)

    def _write(self, head: dict, rows: list[dict]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(dir=self._path.parent, prefix=f".{FILE_NAME}.")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as out:
                # One model a line and one dump each, so other threads get turns.
                out.write(json.dumps(head)[:-1] + ', "models": [\n')
                for index, row in enumerate(rows):
                    out.write((",\n" if index else "") + json.dumps(row, ensure_ascii=False, separators=(",", ":")))
                out.write("\n]}\n")
            os.replace(temporary, self._path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise

    async def _save(self) -> None:
        if self._path is None:
            return
        async with self._save_lock:
            self._dirty, self._saved_at = False, time.monotonic()
            head = {"version": FILE_VERSION, "listed_at": self._last_refresh, "scope": self._scope,
                    "estimated": sorted(self._estimated)}
            rows = [{k: v for k, v in vars(m).items() if k not in ("tool_type", "output_type") and v not in (None, "", 0, [])
                     or k in ("typical", "details_for") and v is not None} for m in self._cache]
            try:
                await run_sync(self._write, head, rows)
            except OSError as e:
                logger.error(f"Could not save the fal.ai catalog file: {e}")

    def _changed(self) -> None:
        """Save soon; several changes close together are one write."""
        self._dirty = True
        if self._path is None or (self._save_task and not self._save_task.done()):
            return

        async def later():
            await asyncio.sleep(max(2.0, self._saved_at + SAVE_EVERY - time.monotonic()))
            await self._save()
            if self._dirty:
                self._save_task = None
                self._changed()

        self._save_task = asyncio.ensure_future(later())

    async def stop(self) -> None:
        """Stop background reads and keep what they found."""
        for task in (self._warm_task, self._refresh_task, self._fill_task, self._save_task):
            if task and not task.done():
                task.cancel()
        if self._dirty:
            await self._save()

    # =========================================================================
    # Listing
    # =========================================================================

    async def ensure(self) -> None:
        """Make sure there is a catalog to serve. Waits for fal only when
        there is none (and then only for the listing); a stale one is served
        now and refreshed behind the caller. What was read with another key is
        dropped first, whatever becomes of a refresh."""
        from app.core import fal_credential

        if self._cache and not self.is_stale and not self._path:
            return
        key = await run_sync(fal_credential.api_key)
        self._use_key(key)
        if not self._cache:
            await self.refresh(key)
        elif self.is_stale and time.monotonic() >= self._retry_at:
            self._start_refresh(key)
        else:
            self._fill(key)

    def warm(self) -> None:
        """Bring the catalog up to date once the app has settled, where the
        owner has a fal key."""
        async def later():
            from app.core import fal_credential

            await asyncio.sleep(WARM_SECONDS)
            if await run_sync(fal_credential.api_key):
                await self.ensure()

        self._warm_task = asyncio.ensure_future(later())

    def _start_refresh(self, api_key: Optional[str]) -> asyncio.Task:
        task = self._refresh_task
        if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
            task = self._refresh_task = asyncio.ensure_future(self._refresh_once(api_key))
        else:
            logger.debug("Catalog refresh already in progress")
        return task

    async def refresh(self, api_key: Optional[str] = None) -> int:
        """
        List fal.ai's models and take in what changed.

        Returns the number of models in the catalog afterwards (the cached
        count when the fetch fails; see ``refresh_with_status``). A call made
        while another refresh runs over a filled catalog returns at once.
        """
        if self._refreshing and self._cache:
            logger.debug("Catalog refresh already in progress, skipping")
            return len(self._cache)
        count, _error = await self.refresh_with_status(api_key)
        return count

    async def refresh_with_status(self, api_key: Optional[str] = None) -> tuple[int, Optional[str]]:
        """``refresh`` that also says why it kept the cache.

        Returns ``(model count, error)``: ``error`` is ``None`` when fal.ai
        answered with models, else a short reason with no key material, and
        the count is the cached one. A call made while another refresh runs
        waits for that refresh and reports its outcome, so a caller is never
        told the cache it already had was just fetched.
        """
        task = self._start_refresh(api_key)
        # Shielded: a caller that goes away (or stops waiting) does not cancel
        # the refresh the other callers are waiting on. Bounded: a refresh
        # that outlives the deadline leaves the cache as it was for this caller.
        try:
            return await asyncio.wait_for(asyncio.shield(task), REFRESH_WAIT_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            logger.warning(
                "fal.ai catalog refresh still running after %.0f s; answering with the cache",
                REFRESH_WAIT_TIMEOUT_SECONDS,
            )
            return len(self._cache), (
                f"the refresh did not finish within {REFRESH_WAIT_TIMEOUT_SECONDS:.0f} s"
            )

    async def _refresh_once(self, api_key: Optional[str]) -> tuple[int, Optional[str]]:
        self._refreshing = True
        # A fetch that fails keeps the catalog, and is not repeated at once.
        self._retry_at = time.monotonic() + RETRY_SECONDS
        try:
            models, complete = await asyncio.wait_for(
                self._fetch_all_models(api_key), REFRESH_FETCH_TIMEOUT_SECONDS
            )
            if not models:
                logger.warning("fal.ai catalog API returned no models, keeping existing cache")
                return len(self._cache), "fal.ai returned no models"
            self._take_listing(models, complete)
            if complete:
                self._last_refresh, self._retry_at = time.time(), 0
            await self._save()
            logger.info(f"Refreshed fal.ai catalog: {len(self._cache)} models ({self.last_changes})")
            # The owner's key as it is now: it may have been changed or turned off meanwhile.
            await self.key_changed()
            return len(self._cache), None if complete else "fal.ai's list was incomplete; no model was removed"
        except Exception as e:
            logger.error(f"Failed to refresh fal.ai catalog: {e}")
            # Keep existing cache on failure
            return len(self._cache), _describe_refresh_error(e)
        finally:
            self._refreshing = False

    def _take_listing(self, listed: list[CatalogModel], complete: bool) -> None:
        """Merge a listing: known models keep their details, which are read
        again when ``updated_at`` moved. Only a complete listing drops the
        models it no longer has. fal's own order is kept, here and in the
        file: the models people use most come first."""
        known = {m.endpoint_id: m for m in self._cache}
        new = changed = 0
        merged = {}
        for model in listed:
            old = known.pop(model.endpoint_id, None)
            if old is None:
                new += 1
            else:
                for name in _DETAIL_FIELDS:
                    setattr(model, name, getattr(old, name))
                if model.updated_at != old.updated_at:
                    changed += 1
                    model.rate_at = model.price_at = 0
                    model.typical = None
            merged[model.endpoint_id] = model
        if not complete:
            merged.update(known)
        self.last_changes = {"new": new, "changed": changed, "removed": len(known) if complete else 0}
        self._cache = list(merged.values())
        self._unknown.clear()

    async def _fetch_all_models(self, api_key: Optional[str] = None) -> tuple[list[CatalogModel], bool]:
        """All runnable models fal lists, and whether that is the whole list."""
        all_models: list[CatalogModel] = []
        cursor: Optional[str] = None
        seen_cursors: set[str] = set()

        from app.core import fal_credential

        headers = {"Authorization": f"Key {api_key}"} if api_key else {}
        async with httpx.AsyncClient(timeout=30.0) as client:
            while True:
                params: dict = {
                    "status": "active",
                    "limit": "100",
                }
                if cursor:
                    params["cursor"] = cursor

                response = await client.get(
                    FAL_CATALOG_API,
                    params=params,
                    headers=headers,
                )
                response.raise_for_status()
                data = response.json()

                for model_data in data.get("models", []):
                    model = CatalogModel.from_api_response(model_data)

                    # Skip only deliberately-excluded categories (training,
                    # unknown); unmapped inference categories are kept with a
                    # generic tool type so new fal.ai categories (e.g. a new
                    # music model) don't silently disappear.
                    if model.tool_type is None or not model.endpoint_id:
                        continue

                    # Skip deprecated models
                    if model.status != "active":
                        continue

                    all_models.append(model)

                if not data.get("has_more", False):
                    return all_models, True
                cursor = data.get("next_cursor")
                # Safety: a list that never ends is not the whole list.
                if not cursor or cursor in seen_cursors or len(seen_cursors) >= 100:
                    logger.warning("fal.ai's model list did not end properly; keeping models it did not name")
                    return all_models, False
                seen_cursors.add(cursor)
                if headers and await run_sync(fal_credential.api_key) != api_key:
                    headers = {}  # turned off or changed meanwhile; the list needs no key

    # =========================================================================
    # Details and prices
    # =========================================================================

    def get(self, endpoint_id: str) -> Optional[CatalogModel]:
        return next((m for m in self._cache if m.endpoint_id == endpoint_id), None)

    async def find(self, endpoint_id: str, api_key: Optional[str] = None) -> Optional[CatalogModel]:
        """The exactly named model, asking fal when the listing lacks it."""
        await self.ensure()
        model = self.get(endpoint_id)
        if model or not endpoint_id or self._unknown.get(endpoint_id, 0) > time.monotonic():
            return model
        try:
            entry = next((e for e in await fal_schema.fetch_entries([endpoint_id], api_key)
                          if e["endpoint_id"] == endpoint_id), None)
        except FalRequestFailed as e:
            logger.warning(f"Could not look up {endpoint_id}: {e}")
            return None
        model = self.get(endpoint_id) or (CatalogModel.from_api_response(entry) if entry else None)
        if model is None or model.tool_type is None or model.status != "active":
            if len(self._unknown) >= 256:
                self._unknown.clear()
            self._unknown[endpoint_id] = time.monotonic() + UNKNOWN_TTL
            return None
        if self.get(endpoint_id) is None:
            self._cache.append(model)
        self.store_details(endpoint_id, entry)
        return model

    def store_details(self, endpoint_id: str, entry: Optional[dict]) -> None:
        """Take in a model's OpenAPI document (``None``: fal has no such entry)."""
        model = self.get(endpoint_id)
        if model is None:
            return
        openapi = fal_schema._extract_openapi(entry) if entry else None
        inputs = outputs = None
        if openapi and openapi.get("paths") != {}:  # a live endpoint declares no queue path
            try:
                inputs, outputs = fal_schema.input_schema_of(openapi), fal_schema.output_schema_of(openapi)
            except Exception as e:  # noqa: BLE001 - one unreadable document is one unusable model
                logger.warning(f"Failed to read the schema of {endpoint_id}: {type(e).__name__}")
        live = bool(openapi and openapi.get("paths") == {} or inputs and "sdp" in inputs.get("properties", {}))
        if inputs and not live:
            model.schema = json.dumps(inputs, separators=(",", ":"))
            model.output_schema = json.dumps(outputs, separators=(",", ":")) if outputs else None
            model.unavailable = None
        else:
            model.schema = model.output_schema = None
            model.unavailable = LIVE_ONLY if live else NO_INPUTS
        model.updated_at = ((entry or {}).get("metadata") or {}).get("updated_at") or model.updated_at
        model.details_for, model.read_at, model.no_estimate_at = model.updated_at or "", time.time(), 0
        fal_schema.schema_service.forget(endpoint_id)
        self._changed()

    def knows(self, api_key: Optional[str]) -> bool:
        """Whether the stored rates and prices were read with this key."""
        return bool(api_key) and self._scope == fal_pricing.FalRates._scope(api_key)

    async def key_changed(self) -> None:
        """Go on with the owner's key as it is now. Settings calls this when it
        saves, removes or turns off the key; the background asks for itself."""
        from app.core import fal_credential

        key = await run_sync(fal_credential.api_key)
        self._use_key(key)
        self._fill(key)

    def _use_key(self, api_key: Optional[str]) -> None:
        """Drop what was read with another key once the owner's key changed. No
        key, or fal.ai turned off, is such a change too: nothing more is sent
        with the old one, and nothing is read before there is a key again."""
        scope = fal_pricing.FalRates._scope(api_key) if api_key else None
        if scope == self._scope:
            return
        self._scope = scope
        if self._fill_task:  # what it reads is no longer shown; the new key starts at once
            self._fill_task.cancel()
            self._fill_task, self._retry_at = None, 0
        for model in self._cache:
            for name in ACCOUNT_FIELDS:
                setattr(model, name, _EMPTY[name])
        if self._cache:
            self._changed()

    @staticmethod
    def asked_of(model: CatalogModel) -> tuple:
        """What a question about ``model`` was based on, for :meth:`_answered`."""
        return model.endpoint_id, model.updated_at, model.read_at, model.rate_at

    def _answered(self, asked: tuple, api_key: Optional[str]) -> Optional[CatalogModel]:
        """The model an answer read with ``api_key`` belongs to. None when the
        key or the model changed while fal was asked: the answer is dropped."""
        model = self.get(asked[0]) if self.knows(api_key) else None
        return model if model is not None and self.asked_of(model) == asked else None

    def supports_estimate(self, endpoint_id: str) -> Optional[bool]:
        """Whether fal estimates this model; None when that is not known (any
        more). Only a "no" is ever forgotten: with a new schema, and with age."""
        model = self.get(endpoint_id)
        return self._estimable(model) if model else True if endpoint_id in self._estimated else None

    def _estimable(self, model: CatalogModel) -> Optional[bool]:
        if model.endpoint_id in self._estimated:
            return True
        known = model.has_details and time.time() - model.no_estimate_at <= ESTIMATOR_TTL
        return False if known else None

    def learn(self, endpoint_id: str, updated_at: Optional[str], supported: bool) -> None:
        """Keep what fal itself just said about estimating a model, whichever
        key asked. A "no" is about the revision (``updated_at``) asked about."""
        model = self.get(endpoint_id)
        if supported:
            if endpoint_id in self._estimated:
                return
            self._estimated.add(endpoint_id)
            if model:  # its price so far came from the base rate
                model.price, model.price_at = None, 0
        elif model and model.updated_at == updated_at:
            model.no_estimate_at = time.time()
        self._changed()

    async def typical(self, endpoint_id: str, api_key: Optional[str]) -> Optional[str]:
        """What a run usually costs, read once and kept. None when not known."""
        model = self.get(endpoint_id) if self.knows(api_key) else None
        if model is not None and model.typical is not None:
            return model.typical or None
        asked = self.asked_of(model) if model else None
        try:
            cost = await fal_pricing.typical_cost(endpoint_id, api_key)
        except FalRequestFailed:
            return None
        if asked and (model := self._answered(asked, api_key)):
            model.typical = cost or ""
            self._changed()
        return cost

    def price_soon(self, endpoint_ids: list[str], api_key: Optional[str]) -> None:
        """Models on screen: read missing or day-old prices next, behind the page."""
        if not self.knows(api_key):
            return
        old = time.time() - PRICE_TTL
        for endpoint_id in endpoint_ids:
            model = self.get(endpoint_id)
            if model and not model.unavailable and (
                    model.price_at < old or self._price_failed(model) or self._needs_typical(model)):
                self._urgent[endpoint_id] = None
                if model.price_at and model.price_at < old:
                    model.rate_at = model.price_at = 0
        if self._urgent and self._wake:
            self._wake.set()
        self._fill(api_key)

    def progress(self, api_key: Optional[str]) -> dict:
        """How far reading this key's prices is: whether it is going on now,
        and how many models have none yet."""
        missing = sum(not m.price and not m.unavailable for m in self._cache) if self.knows(api_key) else 0
        return {"reading": bool(missing and (self._refreshing or self._fill_task and not self._fill_task.done())),
                "missing": missing}

    async def price_now(self, models: list[CatalogModel], api_key: Optional[str]) -> None:
        """Price models the background has not reached yet, or could not
        price. A failed read leaves them unpriced."""
        new = [m.endpoint_id for m in models if not m.price or self._price_failed(m)]
        if not new or not self.knows(api_key):
            return
        for endpoint_id in new:
            if model := self.get(endpoint_id):
                model.price_at = 0
        try:
            for need, read, most in ((self._needs_details, self._read_details, DETAIL_BATCH),
                                     (self._needs_price, self._read_prices, fal_pricing.ESTIMATE_BATCH),
                                     (self._needs_rate, self._read_rates, fal_pricing.BATCH)):
                for start in range(0, len(new), most):
                    # Looked up each time: a refresh can replace the rows meanwhile.
                    rows = [m for e in new[start:start + most] if (m := self.get(e)) and need(m)]
                    if rows and self.knows(api_key):
                        await read(rows, api_key)
        except FalRequestFailed as e:
            logger.info(f"fal.ai prices for a list are not in yet: {e}")
        self._changed()

    # What each background step still has to read. Its results are on the
    # model, so a restart carries on where the last run stopped.

    @staticmethod
    def _needs_details(m: CatalogModel) -> bool:
        return not m.has_details or bool(m.unavailable) and m.read_at < time.time() - UNAVAILABLE_TTL

    def _needs_rate(self, m: CatalogModel) -> bool:
        """fal answers few rate questions a minute: only where the rate is the
        price, or is what the owner approves a run at."""
        if m.unavailable:
            return False
        if self._estimable(m) is False:
            return not m.price_at or not m.rate_at
        return not m.rate_at and bool(m.price) and m.price["status"] == "unknown" and not self._price_failed(m)

    @staticmethod
    def _price_failed(m: CatalogModel) -> bool:
        return bool(m.price) and m.price.get("reason") == "pricing_request_failed"

    def _needs_price(self, m: CatalogModel) -> bool:
        """fal has to be asked for an estimate; one it cannot give comes from the rate."""
        return not m.unavailable and bool(m.schema) and self._estimable(m) is not False and (
            not m.price_at or self._price_failed(m) and m.price_at < time.time() - FAILED_PRICE_TTL)

    @staticmethod
    def _needs_typical(m: CatalogModel) -> bool:
        return not m.unavailable and m.typical is None and bool(m.price) and m.price["status"] == "unknown"

    def _fill(self, api_key: Optional[str]) -> None:
        """Read what is missing, behind the caller. One run at a time."""
        if (self._path is None or not api_key or self._fill_task and not self._fill_task.done()
                or time.monotonic() < self._retry_at
                or not any(self._needs_details(m) or self._needs_rate(m) or self._needs_price(m) or self._needs_typical(m)
                           for m in self._cache)):
            return
        self._fill_task = asyncio.ensure_future(self._fill_all(api_key))

    async def _fill_all(self, api_key: str) -> None:
        from app.core import fal_credential

        steps = ((self._needs_details, self._read_details, DETAIL_BATCH, DETAIL_PAUSE),
                 (self._needs_price, self._read_prices, fal_pricing.ESTIMATE_BATCH, ESTIMATE_PAUSE),
                 (self._needs_rate, self._read_rates, fal_pricing.BATCH, RATE_PAUSE),
                 (self._needs_typical, self._read_typical, 1, TYPICAL_PAUSE))
        failures, sizes, skipped = 0, {}, set()
        # fal limits each kind of question on its own, so one waits while others go on.
        ready = dict.fromkeys((step[0] for step in steps), 0.0)
        wake = self._wake = asyncio.Event()

        def left(step) -> list[CatalogModel]:
            """Models this step still has to read, the ones on screen first."""
            return sorted((m for m in self._cache if step[0](m) and (step[0], m.endpoint_id) not in skipped),
                          key=lambda m: m.endpoint_id not in self._urgent)

        try:
            while self.knows(api_key):
                if await run_sync(fal_credential.api_key) != api_key:  # changed where Settings did not see it
                    return await self.key_changed()
                # Models on screen get their price first. Usual costs come last:
                # fal answers only a few of those a minute.
                todo = [(step, waiting) for step in steps if (waiting := left(step))]
                if not todo:
                    logger.info("fal.ai catalog details and prices are up to date")
                    return
                todo = [t for t in todo if t[0] is not steps[-1]] or todo
                now = time.monotonic()
                going = [t for t in todo if ready[t[0][0]] <= now]
                if not going:
                    wake.clear()
                    try:
                        await asyncio.wait_for(wake.wait(), min(ready[t[0][0]] for t in todo) - now)
                    except asyncio.TimeoutError:
                        pass
                    continue
                (need, read, most, pause), waiting = next(
                    (t for t in going if t[1][0].endpoint_id in self._urgent), going[0])
                batch = waiting[:sizes.get(need, most)]
                try:
                    await read(batch, api_key)
                    failures, sizes[need] = 0, most
                except FalRequestFailed as e:
                    failures += 1
                    if failures >= MAX_FAILURES:
                        logger.warning(f"fal.ai catalog details paused, to be continued: {e}")
                        self._retry_at = time.monotonic() + RETRY_SECONDS
                        return
                    if e.retry_after:
                        ready = dict.fromkeys(ready, time.monotonic() + e.retry_after)
                    elif len(batch) > 1:
                        sizes[need] = len(batch) // 2  # one model may be failing the batch
                    else:
                        skipped.add((need, batch[0].endpoint_id))
                self._changed()
                ready[need] = max(ready[need], time.monotonic() + pause)
                await asyncio.sleep(0)
        except Exception:  # noqa: BLE001 - a background read; what is known stays served
            logger.exception("fal.ai catalog details stopped")
            self._retry_at = time.monotonic() + RETRY_SECONDS
        finally:
            if self._fill_task is asyncio.current_task():  # else another key's run took over
                self._urgent.clear()
                self._wake = None

    async def _read_details(self, batch: list[CatalogModel], api_key: str) -> None:
        entries = {e["endpoint_id"]: e for e in await fal_schema.fetch_entries([m.endpoint_id for m in batch], api_key)}
        for model in batch:
            self.store_details(model.endpoint_id, entries.get(model.endpoint_id))

    async def _read_rates(self, batch: list[CatalogModel], api_key: str) -> None:
        asked = [self.asked_of(m) for m in batch]
        ids = [a[0] for a in asked]
        fal_pricing.rates.forget(ids)
        rows = await fal_pricing.rates.rows(ids, api_key)
        for question in asked:
            if model := self._answered(question, api_key):
                model.rate, model.rate_at = rows.get(model.endpoint_id), time.time()
                if self._estimable(model) is False:
                    self._price_by_rate(model)
                elif model.price and model.price["status"] == "unknown" and (rate := fal_pricing.rate_of(model.rate)):
                    model.price = {**model.price, "rate": rate}

    @staticmethod
    def _price_by_rate(model: CatalogModel) -> None:
        """The default-options price of a model fal cannot estimate, once its rate is known."""
        schema = fal_schema.schema_service.peek(model.endpoint_id)
        model.price = fal_pricing.price_from_row(model.rate, schema, {}, None) if model.rate_at else None
        model.price_at = time.time() if model.rate_at else 0

    async def _read_prices(self, batch: list[CatalogModel], api_key: str) -> None:
        """fal's estimate for each model at its default options. One it cannot
        estimate is left to :meth:`_read_rates`."""
        asked = [self.asked_of(m) for m in batch]
        revisions = {a[0]: a[1] for a in asked}
        asks, prices = {}, {}
        for model in batch:
            schema = fal_schema.schema_service.peek(model.endpoint_id)
            body, sampled = fal_pricing.estimate_input(schema, schema.sample_options(_media_of(model.category)),
                                                       SAMPLE_PROMPT)
            asks[model.endpoint_id] = (model, schema, body, sampled, [], [])
        for final in (False, True):
            if not asks or not self.knows(api_key):
                break
            items = await fal_pricing.estimate([(e, ask[2]) for e, ask in asks.items()], api_key)
            again = {}
            for (endpoint_id, (model, schema, body, sampled, notes, replies)), item in zip(asks.items(), items):
                price = fal_pricing.read_estimate(item, sampled, notes, strict=False)
                if not replies and (said := fal_pricing.shows_support(item)) is not None:
                    self.learn(endpoint_id, revisions[endpoint_id], said)
                replies.append(item)
                if price == fal_pricing.QUANTITY_UNAVAILABLE and not final and (
                        largest := schema.largest_options(body, notes)):
                    again[endpoint_id] = (model, schema, largest, sampled, notes, replies)
                    continue
                if price == fal_pricing.NOT_SUPPORTED and endpoint_id not in self._estimated:
                    continue
                price = fal_pricing.settle(price, body, *replies)
                if price["status"] == "estimated" and _by_text(item):
                    price = fal_pricing.unknown("needs_prompt")
                if price["status"] == "unknown" and (rate := fal_pricing.rate_of(model.rate)):
                    price["rate"] = rate
                prices[endpoint_id] = price
            asks = again
        for question in asked:
            if model := self._answered(question, api_key):
                if price := prices.get(model.endpoint_id):
                    model.price, model.price_at = price, time.time()
                elif self._estimable(model) is False:
                    self._price_by_rate(model)
                # Else estimated for someone else meanwhile: asked again next time round.

    async def _read_typical(self, batch: list[CatalogModel], api_key: str) -> None:
        for question in [self.asked_of(m) for m in batch]:
            cost = await fal_pricing.typical_cost(question[0], api_key) or ""
            if model := self._answered(question, api_key):
                model.typical = cost

    # =========================================================================
    # Query Methods
    # =========================================================================

    def search(
        self,
        q: Optional[str] = None,
        category: Optional[str] = None,
        tool_type: Optional[str] = None,
        output_type: Optional[str] = None,
    ) -> list[CatalogModel]:
        """Search and filter models."""
        results = self._cache

        if category:
            results = [m for m in results if m.category == category]

        if tool_type:
            results = [m for m in results if m.tool_type == tool_type]

        if output_type:
            results = [m for m in results if m.output_type == output_type]

        if q:
            q_lower = q.lower()
            results = [
                m for m in results
                if q_lower in m.display_name.lower()
                or q_lower in m.description.lower()
                or q_lower in m.endpoint_id.lower()
                or any(q_lower in tag.lower() for tag in m.tags)
            ]

        return results

    def get_categories(self) -> list[dict]:
        """Get all categories with model counts."""
        category_counts: dict[str, int] = {}
        for model in self._cache:
            category_counts[model.category] = category_counts.get(model.category, 0) + 1

        return [
            {"category": cat, "count": count, "tool_type": resolve_tool_type(cat)}
            for cat, count in sorted(category_counts.items(), key=lambda x: -x[1])
        ]


# Singleton instance
catalog_service = FalCatalogService()
