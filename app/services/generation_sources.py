"""On-demand source catalog and execution adapters for unified generation.

Native subscription capability tables are authoritative. An unknown price is
never converted to zero. API accounts without a declared media schema remain
visible but unavailable; discovering a text model is not media verification.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode

from app.core.generation_budget import NotSent, ensure_wanted
from app.core.generation_confirmations import Confirmations
from app.core.generation_resolver import Candidate, DO_NOT_RETRY, INCLUDED_PRICE, RunContext, UNKNOWN_PRICE, price_total
from app.db.async_database import run_sync

logger = logging.getLogger(__name__)

# Only these kinds have per-account stored Native generation settings.
NATIVE_GROUPS = ("image", "video")
# The longest a subscription or API-key provider may take over one item.
NATIVE_SECONDS = 600.0
# Larger files stay where they were saved: they are not copied into the chat.
ARTIFACT_BYTES = 100 * 1024 * 1024


async def _give_back(amount, since, reserving=None):
    """Return a reservation whose request was never sent, made at ``since``."""
    from app.network import generation
    try:
        if reserving is None or await reserving:
            await generation.release(amount, since)
    except Exception:  # noqa: BLE001 - it stays charged until the day ends, as before
        logger.warning("A generation that was not sent keeps its reservation of %s USD", amount, exc_info=True)


async def stored_native_group(account, kind):
    """The account's stored Native generation group for ``kind``, or None.

    ``native_generation_settings.load`` applies the #377 recovery rules (an
    unreadable row keeps the verified image default but disables video; a
    missing row keeps provider defaults). None means disabled: never run it.
    """
    from app.core import native_generation_settings as native
    try:
        settings = await run_sync(native.load, account)
    except ValueError:
        return None
    return getattr(settings, kind, None) if kind in NATIVE_GROUPS else None


class Sources:
    def __init__(self, worker, context: RunContext, *, local_only=False, serve_peer=False, peer_job=None):
        self.node = worker
        self.peer_job = peer_job  # generation_jobs.run options, when serving a peer
        self.context = context
        self.local_only = local_only
        # True while executing for another worker: its paths are not ours to share.
        self.serve_peer = serve_peer
        self.confirmations = Confirmations()

    def local_worker(self):
        from app.network import runners
        return runners.self_device_id() or "local"

    async def follow_account_choice(self, choice):
        """Saved media account pins follow the same shared slot as chat pins.

        Provider rows sync across holders; an unknown/deleted account stays
        unchanged, including accounts known only to a remote worker.
        """
        from app.core.generation_resolver import SOURCE_NAMES
        from app.db import database
        choice = dict(choice)
        if not self.context.owner:
            return choice
        for field in ("source", "account"):
            value = choice.get(field)
            if not isinstance(value, str) or not value or value in SOURCE_NAMES:
                continue
            row = await run_sync(database.resolve_model_provider, value)
            if row:
                choice[field] = row["id"]
        return choice

    async def source_for_account(self, account):
        """Resolve an account's public metadata without catalog or provider I/O."""
        if not self.context.owner:
            return None
        from app.core import native_generation_settings as native
        from app.core.generation_resolver import normalize_source
        from app.db import database
        row = await run_sync(database.resolve_model_provider, account, include_token=False)
        if row is None:
            return None
        try:
            return normalize_source(native.provider_kind(row))
        except ValueError:
            return None

    async def fal_key(self):
        if self.context.api_user_id:
            from app.core import fal_credential
            return await run_sync(fal_credential.api_key, self.context.api_user_id)
        if self.context.owner:
            from app.core import fal_credential
            return await run_sync(fal_credential.api_key)
        return None

    async def catalog(self, kind, *, source=None, model=None, query=None, limit=15, prompt=None, worker=None,
                      operation=None, listing_prices=True, fal=True):
        """``operation`` (``generation_operations``) picks the fal models that
        fit the call; None is the kind's text operation. A named model keeps
        any category. ``listing_prices=False`` resolves a candidate that is
        priced fresh next (prepare): no listing rate is read, so no cache or
        its lock. ``fal=False`` skips this worker's fal rows (the provider
        list counts fal itself)."""
        here = self.local_worker()
        entries = []
        if worker in (None, here):
            entries = await self.local_catalog(kind, source=source, model=model, query=query, limit=limit, prompt=prompt,
                                               operation=operation, listing_prices=listing_prices, fal=fal)
        # A request pinned to this worker never waits on peers.
        if self.context.owner and not self.local_only and worker != here:
            from app.network.generation import catalog
            entries.extend(await catalog(kind, source=source, model=model, query=query, limit=limit, prompt=prompt,
                                         worker=worker, operation=operation, listing_prices=listing_prices))
        # Workers are execution holders, not distinct owner choices. Keep
        # different accounts/options separate, and prefer a usable local holder.
        unique = {}
        for entry in sorted(entries, key=lambda c: (not c.available, c.worker != here, c.worker)):
            key = (entry.source, entry.account, entry.model, entry.kind,
                   json.dumps(entry.options, sort_keys=True, separators=(",", ":")))
            unique.setdefault(key, entry)
        return list(unique.values())

    async def fal_serves(self, kind) -> bool:
        """Whether this worker generates ``kind`` with fal: it holds a key and,
        for images, the ChatGPT-plan rule (#1796) does not take fal out."""
        if not await self.fal_key():
            return False
        if kind == "image":
            from app.core.provider import subscription_images as sub
            if await run_sync(sub.plan_images_configured):
                return False
        return True

    async def fal_models(self, kind, *, operation=None, query=None):
        """This worker's fal catalog rows that perform ``operation``."""
        from app.core import generation_operations
        from app.services.fal_catalog import catalog_service

        op = generation_operations.resolve(kind, operation)
        if catalog_service.is_stale:
            await catalog_service.refresh(await self.fal_key())
        return [m for m in catalog_service.search(output_type=kind, q=query)
                if generation_operations.fits(op, m.category, m.endpoint_id)]

    async def fal_page(self, kind, *, operation=None, query=None, offset=0, limit=20):
        """One page of fal models for the picker, fast: one batched rate read
        for the page and only already cached schemas. A row without a cached
        schema carries fal's raw rate; the card quotes the picked model.

        Returns ``(candidates, total, details)``; details hold display names.
        None means this worker does not serve fal for ``kind`` (an empty page
        is ``([], 0, {})``).
        """
        from app.services import fal_pricing
        from app.services.fal_schema import schema_service

        worker = self.local_worker()
        if not await self.fal_serves(kind):
            return None
        models = await self.fal_models(kind, operation=operation, query=query)
        page = models[offset:offset + limit]
        ids, key = [m.endpoint_id for m in page], await self.fal_key()
        try:
            rows = await fal_pricing.rates.rows(ids, key)
        except fal_pricing.PricingRequestFailed:
            rows = fal_pricing.rates.cached(ids, key)  # keep what is known
        entries, details = [], {}
        for m in page:
            schema = schema_service.peek(m.endpoint_id)
            options = {f.name: f.default for f in schema.fields if not f.is_primary_text and f.default is not None} if schema else {}
            if m.endpoint_id not in rows:
                price = fal_pricing.unknown("pricing_request_failed")
            elif schema is None:
                price = fal_pricing.price_from_row(rows.get(m.endpoint_id), None, {}, None)
                if price.get("reason") == "schema_unavailable":
                    price = fal_pricing.unknown("not_quoted", row=rows.get(m.endpoint_id))
            else:
                price = fal_pricing.price_from_row(rows.get(m.endpoint_id), schema, options, None)
            entries.append(Candidate("fal", "fal-ai", worker, m.endpoint_id, kind, False, options=options,
                                     price=price, schema=schema.to_dict() if schema else None))
            details[m.endpoint_id] = {"name": m.display_name, "category": m.category,
                                      "description": (m.description or "")[:240]}
        return entries, len(models), details

    async def local_catalog(self, kind, *, source=None, model=None, query=None, limit=15, prompt=None,
                            operation=None, listing_prices=True, fal=True):
        from app.core import generation_operations
        from app.core import native_generation_settings as native
        from app.db import model_providers
        from app.services.fal_catalog import catalog_service
        from app.services.fal_schema import schema_service

        entries = []
        worker = self.local_worker()
        op = generation_operations.resolve(kind, operation)
        if fal and source in (None, "fal", "fal.ai", "fal-ai") and await self.fal_key():
            if model:
                # An exactly named model (runFalModel, a picked card row) keeps any category.
                if catalog_service.is_stale:
                    await catalog_service.refresh(await self.fal_key())
                models = [m for m in catalog_service.search(output_type=kind) if m.endpoint_id == model]
            else:
                models = await self.fal_models(kind, operation=op.id, query=query)
            models = models[:max(1, min(limit, 50))]
            from app.services import fal_pricing
            rows = None
            if listing_prices:
                try:
                    # One pricing request for the page; fal rate-limits per-model reads.
                    rows = await fal_pricing.rates.rows([m.endpoint_id for m in models], await self.fal_key())
                except fal_pricing.PricingRequestFailed:
                    rows = None
            for m in models:
                schema = await schema_service.get_schema(m.endpoint_id, await self.fal_key())
                options = {f.name: f.default for f in schema.fields if not f.is_primary_text and f.default is not None} if schema else {}
                if listing_prices:
                    price = await self.fal_price(m.endpoint_id, options, prompt=prompt, rows=rows)
                else:
                    # Not quoted here: prepare prices it from fal's current rate.
                    price = dict(UNKNOWN_PRICE) if schema else fal_pricing.unknown("schema_unavailable")
                entries.append(Candidate("fal", "fal-ai", worker, m.endpoint_id, kind, False,
                                         options=options, price=price, schema=schema.to_dict() if schema else None,
                                         available=schema is not None, reason=None if schema else "Model schema is unavailable."))
        if not self.context.owner or not op.native:
            # Subscription accounts generate from a prompt only.
            return entries
        rows = await run_sync(model_providers.list_usable_model_providers)
        for row in rows:
            try:
                provider_kind = native.provider_kind(row)
            except ValueError:
                continue
            name = {"grok": "supergrok", "chatgpt": "chatgpt", "openai": "openai", "xai": "xai"}[provider_kind]
            account = str(row["id"])
            if source and source not in (name, account):
                continue
            capability = native.capabilities(provider_kind).get(kind) or {}
            combination = capability.get("verified_combination")
            if combination and capability.get("available"):
                # Disabled groups remain visible for the all-account catalog,
                # but cannot be selected or submitted.
                stored = await stored_native_group(account, kind)
                combination = stored.model_dump() if stored else combination
                if model and combination["model"] != model:
                    continue
                if (query and query.casefold()
                        not in f"{name} {account} {combination['model']}".casefold()):
                    continue
                # Plan images carry no per-item charge on the verified route.
                price = dict(INCLUDED_PRICE) if kind == "image" and name in ("chatgpt", "supergrok") else dict(UNKNOWN_PRICE)
                if kind == "image" and name in ("openai", "xai"):
                    from app.core.native_image_verification import verified
                    price = verified(name).price(prompt)
                if name == "supergrok" and kind == "video":
                    from app.core.provider.native_video import estimate_price
                    price = estimate_price(native.NativeVideoSettings(**combination))
                entries.append(Candidate(
                    name, account, worker, combination["model"], kind, True,
                    options={k: v for k, v in combination.items() if k != "model"},
                    schema=capability, price=price, available=stored is not None,
                    reason=None if stored else
                    "Disabled in this account's Native generation settings.",
                ))
            elif not model or source:
                # Unsupported accounts are visible in discovery, but must not
                # invent a match for a model explicitly named on another source.
                entries.append(Candidate(name, account, worker, model or "unavailable", kind, False,
                                         available=False, reason=capability.get("reason") or "No verified media schema is available for this account."))
        return entries

    async def fal_price(self, model, options, *, prompt=None, rows=None, fresh=False):
        """Read declared provider rates and resolve quantities with its schema.

        ``rows`` is an already fetched ``{endpoint: row}`` batch (a catalog
        page); otherwise this endpoint's row is read through the shared cache,
        or from fal itself when ``fresh`` (admission: a failed read is unknown).
        """
        from app.services import fal_pricing
        from app.services.fal_schema import schema_service
        try:
            if fresh or rows is None or model not in rows:
                rows = await fal_pricing.rates.rows([model], await self.fal_key(), fresh=fresh)
            schema = await schema_service.get_schema(model, await self.fal_key())
            return fal_pricing.price_from_row(rows.get(model), schema, options, prompt)
        except fal_pricing.PricingRequestFailed as exc:
            return fal_pricing.unknown("pricing_request_failed", str(exc))

    async def prepare(self, candidate, options, prompt):
        if candidate.worker != self.local_worker():
            from app.network.generation import prepare
            return await prepare(candidate, options, prompt, self.context)
        if candidate.source == "fal":
            from app.services.fal_schema import schema_service
            schema = await schema_service.get_schema(candidate.model, await self.fal_key())
            if schema is None:
                raise ValueError("The model's declared options are unavailable.")
            values = schema.validate_options(options, prompt)
            if self.context.chat_mode:
                from app.core.session_modes import chat_mode_read_permitted
                for key, value in values.items():
                    if (isinstance(value, str) and any(hint in key for hint in ("image", "file", "audio", "video"))
                            and value and not value.startswith(("https://", "http://", "data:"))
                            and not chat_mode_read_permitted("Read", {"file_path": value})):
                        raise ValueError("Chat generation may read local media only from chat uploads.")
            values.pop(schema.primary_text_field)
            # Prepared prices admit runs (cap, confirmation, the peer's
            # price-equality check), so they come from fal's current rate.
            return replace(candidate, options=values,
                           price=await self.fal_price(candidate.model, values, prompt=prompt, fresh=True))
        from app.core import native_generation_settings as native
        if "model" in options:
            raise ValueError("Pass the model separately, not in options.")
        values = {**options, "model": candidate.model}
        kind = "grok" if candidate.source == "supergrok" else candidate.source
        if await stored_native_group(candidate.account, candidate.kind) is None:
            raise ValueError("This kind is disabled in the account's Native generation settings.")
        try:
            if candidate.kind == "image":
                parsed = native.NativeImageSettings.model_validate(values)
                native.validate(kind, parsed)
            elif candidate.kind == "video":
                parsed = native.NativeVideoSettings.model_validate(values)
                native.validate_generation(kind, native.NativeGenerationSettings(image=None, video=parsed))
            else:
                raise ValueError("No verified subscription route for this kind.")
        except ValueError:
            raise ValueError("Unsupported or not yet verified subscription combination.") from None
        if candidate.source in ("openai", "xai"):
            from app.core.native_image_verification import verified
            return replace(
                candidate, options=options, price=verified(candidate.source).price(prompt),
            )
        return replace(candidate, options=options)

    async def reserve(self, candidate, context):
        if candidate.worker != self.local_worker():
            # The receiving worker must reserve the freshly checked quote;
            # reserving here too would count the same remote submission twice.
            return True
        total = price_total(candidate.price)
        return await self._reserve(total, estimate=total)

    async def reserve_amount(self, amount):
        """Reserve a stated amount on this worker (an owner-approved unpriced run)."""
        return await self._reserve(amount)

    @staticmethod
    async def _reserve(amount, *, estimate=None):
        from app.core import generation_jobs
        from app.core.generation_resolver import DailyCapReached
        from app.network import generation
        since = time.time()
        reserving = asyncio.ensure_future(generation.reserve(amount))
        try:
            reserved = await asyncio.shield(reserving)
        except asyncio.CancelledError:  # it may still go through
            generation_jobs._spawn(_give_back(amount, since, reserving), "generation-give-back")
            raise
        if not reserved:
            raise DailyCapReached(await generation.cap_refusal(estimate))
        return True

    async def execute(self, candidate, prompt, context):
        since = time.time()
        try:
            if candidate.worker != self.local_worker():
                from app.network import generation
                if candidate.source == "fal":
                    from app.core import generation_jobs
                    if await generation.keeps_jobs(candidate.worker):
                        return await generation_jobs.run_remote(candidate, prompt, context)
                    return generation_jobs.portable_answer(await generation.execute(candidate, prompt, context))
                return await generation.execute(candidate, prompt, context)
            if candidate.source == "fal":  # its own bounds: generation_jobs
                return await self.execute_local(candidate, prompt, context)
            return await asyncio.wait_for(self.execute_local(candidate, prompt, context), NATIVE_SECONDS)
        except NotSent:
            if candidate.worker == self.local_worker():  # as in ``reserve``
                total = price_total(candidate.price)
                await _give_back(candidate.price["rate"]["amount"] if total is None else total, since)
            raise
        except asyncio.CancelledError:
            raise
        except Exception:
            return {"success": False, "error": "Generation did not confirm an outcome. The budget remains reserved; no fallback or automatic retry was made. " + DO_NOT_RETRY}

    @staticmethod
    def _artifact_result(output, kind, session_id, with_paths=False):
        """A saved Node result as this chat's artifacts. ``with_paths`` is False
        for a chat-lane or another worker's chat: no path of ours leaves here."""
        from app.core.artifact_store import store_bytes

        links = output.get("source_urls") or []
        key = {"image": "image_url", "video": "video_url", "audio": "audio_url", "3d": "output_url"}[kind]
        urls, large = [], []
        for index, item in enumerate(output.get("outputs") or [output]):
            path = Path(item["file_path"])
            # Workspace paths let editImage/imageToVideo chain, as before.
            named = {"filename": path.name, **({"mime_type": item["mime_type"]} if item.get("mime_type") else {}),
                     **({"file_path": str(path)} if with_paths else {})}
            if path.stat().st_size > ARTIFACT_BYTES:
                large.append(f"{path.name} ({path.stat().st_size // (1024 * 1024)} MB)")
                url = (item.get("url") or item.get(key)) if with_paths else (links[index:index + 1] or [None])[0]
            else:
                artifact = store_bytes(path.read_bytes(), mime=item.get("mime_type"), filename=path.name, created_by_session=session_id)
                suffix = "/video.mp4" if item.get("mime_type") == "video/mp4" else ""
                url = f"/api/v1/artifacts/{artifact['hash']}{suffix}?" + urlencode({"session_id": session_id})
            urls.append({"url": url, **named})
        result = {"success": True, key: urls[0]["url"], "output_url": urls[0]["url"], "outputs": urls,
                  **{k: v for k, v in urls[0].items() if k != "url"},
                  **{k: output[k] for k in ("model_url", "model_urls", "thumbnail_url") if output.get(k)}}
        if large:
            result["note"] = (f"Saved, but larger than the {ARTIFACT_BYTES // (1024 * 1024)} MB a chat file may have: {', '.join(large)}. "
                              + ("It is at file_path." if with_paths else "Its link is fal's own and expires." if urls[0]["url"] else "It stays on the worker that made it."))
        return result

    async def run_fal(self, tool, args, candidate, prompt, context, *, raw=False):
        """Every fal job starts here: submitted, stored and collected by
        ``generation_jobs``. ``peer_job`` says how the worker it is for asked."""
        from app.core import generation_jobs

        if (self.serve_peer or context.chat_mode) and not context.session_id:
            # Only a session artifact may leave here; raw Node output holds
            # this worker's paths. Refused before anything is submitted.
            return {"success": False, "error": "A saved session is required for this generation; nothing was submitted."}
        job = {"wait": generation_jobs.WAIT_SECONDS if context.wait_for_result else 0, **(self.peer_job or {})}
        return await generation_jobs.run(self.node, tool, args, candidate=candidate, prompt=prompt, context=context, raw=raw, **job)

    async def execute_local(self, candidate, prompt, context):
        if candidate.source == "fal":
            from app.services.fal_schema import schema_service
            schema = await schema_service.get_schema(candidate.model, await self.fal_key())
            values = schema.validate_options(candidate.options, prompt)
            if not await self.fal_key():
                return {"success": False, "error": "fal.ai is disabled or its account is unavailable."}
            return await self.run_fal("runFalModel", {"endpoint_id": candidate.model, "input": values, "output_type": candidate.kind},
                                      candidate, prompt, context)
        # Save session-owned artifacts for native routes, including requests
        # executed on an account-holding peer. Never return a peer-local path.
        if not context.owner or not context.session_id:
            return {"success": False, "error": "A saved owner session is required for native generation."}
        stored = await stored_native_group(candidate.account, candidate.kind)
        if stored is None or stored.model_dump() != {"model": candidate.model, **candidate.options}:
            return {"success": False, "error": "Native generation settings changed or disable this kind; nothing was submitted."}
        from app.core.artifact_store import store_bytes
        from app.core.native_generation_settings import NativeImageSettings, NativeVideoSettings
        from app.core.provider import native_images, native_video, subscription_images, supergrok_images
        options = {"model": candidate.model, **candidate.options}
        warning = None
        if candidate.kind == "video":
            observed = {}
            try:
                output = await native_video.generate(candidate.account, prompt, NativeVideoSettings(**options), usage=observed)
            finally:
                # Preserve a provider-reported overrun even on cancellation or
                # failed downloads; do not authorize another generation call.
                if "reported_cost_usd" in observed:
                    cost = Decimal(observed["reported_cost_usd"])
                    estimate = price_total(candidate.price)
                    if cost.is_finite() and estimate is not None and cost > estimate:
                        from app.network.generation import record_overrun
                        await record_overrun(cost - estimate)
            if "reported_cost_usd" in observed:
                output["price"] = {"currency": "USD", "unit": "item", "amount": observed["reported_cost_usd"],
                                   "total": observed["reported_cost_usd"], "status": "reported"}
            if not output.get("success"):
                return output
            artifact = await run_sync(store_bytes, output.pop("data"), mime="video/mp4", filename="generated-video.mp4", created_by_session=context.session_id)
            return {**output, "video_url": f"/api/v1/artifacts/{artifact['hash']}/video.mp4?" + urlencode({"session_id": context.session_id})}
        if candidate.source == "supergrok":
            items, warning = await supergrok_images.generate(candidate.account, prompt, NativeImageSettings(**options))
        elif candidate.source in ("openai", "xai"):
            from app.core.provider import api_images
            items, warning = await api_images.generate(
                candidate.account, candidate.source, prompt, NativeImageSettings(**options),
            )
        else:
            from fluid.messages import Message, Text
            from fluid.providers.base import ProviderRequest
            from app.db import database
            row = await run_sync(database.resolve_model_provider, candidate.account, False)
            text_model = subscription_images._text_model(row)
            client, http = await subscription_images._open_client(candidate.account)
            tool = {"type": "image_generation", "output_format": options["format"], "partial_images": 0}
            if candidate.model != "default":
                tool["model"] = candidate.model
            for key in ("size", "quality"):
                if options.get(key) not in (None, "auto"):
                    tool[key] = options[key]
            items, usage = [], {}
            try:
                ensure_wanted()
                warning = await native_images.stream_images(client, ProviderRequest(model=text_model,
                    messages=[Message("user", [Text(prompt)])], tools=[tool], extra={"tool_choice": {"type": "image_generation"}}), items, usage)
            finally:
                if http is not None:
                    await http.aclose()
        if not items:
            return {"success": False, "error": warning or "The provider returned no image."}
        saved = await run_sync(native_images._save_artifacts, context.session_id, items)
        urls = [f"/api/v1/artifacts/{digest}?" + urlencode({"session_id": context.session_id}) for digest, _ in saved]
        return {"success": True, "image_url": urls[0], "images": [{"image_url": url} for url in urls], "warning": warning}


# How each edit tool's Node handler (tools/) reads a call: the argument with its
# source media, the settings naming its model, that handler's built-in default,
# the setting with the model's saved options, what else it accepts and the name
# its model is pinned under in the Generation catalog (None: no setting).
EDIT_TOOLS = {
    "editImage": ("image_path", ("IMAGE_EDIT_MODEL", "IMAGE_MODEL"), "fal-ai/flux-pro/kontext", "IMAGE_EDIT_MODEL_PARAMS",
                  (), "image editing"),
    "generateWithReference": ("reference_images", ("IMAGE_EDIT_MODEL", "IMAGE_MODEL"), "fal-ai/flux-pro/kontext",
                              "IMAGE_EDIT_MODEL_PARAMS", (), "image editing"),
    "imageToVideo": ("image_path", ("I2V_MODEL", "VIDEO_MODEL"), "fal-ai/kling-video/o3/pro/image-to-video", "I2V_MODEL_PARAMS",
                     ("duration", "aspect_ratio", "negative_prompt"), "image to video"),
    "extendVideo": ("video_path", ("VIDEO_MODEL",), "fal-ai/kling-video/o3/standard/extend", None,
                    ("negative_prompt",), None),
    "audioToAudio": ("audio_path", ("AUDIO_TO_AUDIO_MODEL",), None, "AUDIO_TO_AUDIO_MODEL_PARAMS", (), "audio to audio"),
    "imageTo3D": ("image_path", ("IMAGE_TO_3D_MODEL", "MODEL3D_MODEL"), "fal-ai/hunyuan-3d/v2/turbo", "IMAGE_TO_3D_MODEL_PARAMS",
                  ("topology", "enable_pbr", "target_polycount"), "image to 3D"),
}
# Settings an edit reads from its worker's environment, fixed when the session
# connected (query_options reconnects when one changes).
EDIT_SETTINGS = frozenset({"VIDEO_DURATION", "VIDEO_ASPECT_RATIO"} | {
    name for _, models, _, params, *_ in EDIT_TOOLS.values() for name in (*models, params) if name})


def _whole_seconds(value) -> int:
    text = str(value).strip()
    if isinstance(value, bool) or not re.fullmatch(r"[1-9]\d{0,4}(\.0+)?", text):
        raise ValueError("duration must be a whole number of seconds, 1 or more.")
    return int(float(text))


def _digest(data) -> str:
    return hashlib.sha256(data).hexdigest()[:32]


def _file_digest(path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()[:32]


class EditReceipts(Confirmations):
    """Receipts that also say when the approved source files changed."""

    def __init__(self, edit):
        self.edit = edit

    async def issue(self, fingerprint):
        return await super().issue(":".join((fingerprint, *self.edit.identity)))

    async def consume(self, token, fingerprint):
        request, sources = self.edit.identity
        stored = (await self.take(token) or "").split(":")
        if len(stored) == 3 and stored[1] == request and stored[2] != sources:
            raise ValueError(self.edit.changed_text())
        return stored == [fingerprint, request, sources]


class EditSource(Sources):
    """One edit, animate, extend or transform call, as the resolver's backend.

    ``prepare`` builds the one request (``run``) that is both quoted and sent
    to the tool's Node handler. The resolver keeps every rule: price, approval,
    threshold, cap. ``env`` and ``cwd`` are the Node worker's own.
    """

    def __init__(self, worker, context: RunContext, tool, args, *, env, cwd):
        from app.core import generation_operations

        super().__init__(worker, context, local_only=True)
        self.confirmations = EditReceipts(self)
        self.tool, self.env, self.cwd = tool, env, cwd
        self.args = {k: v for k, v in args.items() if v is not None and v != ""}
        self.op = generation_operations.for_tool(tool)
        self.optional_prompt = self.op.id in ("extend-video", "audio-to-audio", "image-to-3d")
        self.media_arg, settings, self.default, self.params, self.extra, pinned = EDIT_TOOLS[tool]
        self.chosen = next((env[name] for name in settings if env.get(name)), None)
        self.model_setting = (f"Settings > Default models > Generation catalog > fal.ai models (pin one for {pinned})"
                              if pinned else "")
        self.run: dict = {}

    def admission(self):
        """The resolver's arguments and context for this call. The model chosen
        in Settings is this tool's stored choice; the kind's remembered and job
        choices belong to its text operation."""
        named = self.args.get("model")
        request = {key: self.args.get(key) for key in ("prompt", "confirmed", "confirmation_token")}
        if not request["prompt"] and self.optional_prompt:
            request["prompt"] = self.op.label  # the approval still names the job
        if named or not self.context.unattended:
            request.update(source="fal", model=named or self.chosen or self.default)
        stored = {self.op.kind: {"source": "fal", "model": self.chosen}} if self.chosen else {}
        return request, replace(self.context, remembered_choice=None, remembered_choices=stored, choices_unreadable=False,
                                last_choice=None, last_choices=None, job_choice=None, job_choices=None)

    async def fal_key(self):
        return self.env.get("FAL_KEY")

    async def catalog(self, kind, *, model=None, **_):
        accepted = ("prompt", self.media_arg, "model", *self.extra)
        if unknown := sorted(self.args.keys() - {*accepted, "confirmed", "confirmation_token"}):
            # Never dropped quietly: it would not be in the price the owner sees.
            raise ValueError(f"{self.tool} does not take {', '.join(unknown)}. It takes {', '.join(accepted)}.")
        if not isinstance(model, str) or not model:
            raise ValueError(f"No model is chosen for {self.tool}. Name one in the request"
                             + (f", or choose one in {self.model_setting}." if self.model_setting else "."))
        return [Candidate("fal", "fal-ai", self.local_worker(), model, kind, False)]

    async def _sources(self):
        """Each source file as approvals and results show it: a local path with
        the hash of its contents, a web address as given, inline audio by hash
        alone. A missing file is refused before anyone approves the run."""
        given = self.args.get(self.media_arg)
        paths = [p.get("path") if isinstance(p, dict) else p for p in (given if isinstance(given, list) else [given])]
        if not paths or not all(isinstance(p, str) and p for p in paths):
            raise ValueError(f"{self.media_arg} is required.")
        found = []
        for path in paths:
            if self.tool == "audioToAudio" and path.startswith("data:"):
                found.append(f"inline audio sha256:{_digest(path.encode())}")
            elif self.tool == "audioToAudio" and path.startswith("http"):
                found.append(path)
            else:
                file = Path(self.cwd or ".", path)
                try:
                    if not file.is_file():
                        raise ValueError(f"Source file not found: {path}")
                    found.append(f"{path} sha256:{await asyncio.to_thread(_file_digest, file)}")
                except OSError:
                    raise ValueError(f"Source file cannot be read: {path}") from None
        return found if isinstance(given, list) else found[0]

    def changed_text(self):
        given = self.args[self.media_arg]
        names = [p.get("path") if isinstance(p, dict) else p for p in (given if isinstance(given, list) else [given])]
        return (f"Not started: a source file changed after this run was priced ({', '.join(names)}). Nothing was submitted. "
                "Call again to price and approve the file as it is now.")

    async def _schema(self, model):
        from app.services.fal_schema import schema_service

        schema = await schema_service.get_schema(model, await self.fal_key())
        if schema is None:
            raise ValueError(f"The declared options of {model} are unavailable.")
        return schema, {f.name for f in schema.fields} - {schema.primary_text_field}

    async def prepare(self, candidate, options, prompt):
        from app.core.generation_operations import tool_request

        if not await self.fal_key():
            raise ValueError("fal.ai is disabled or its account is unavailable.")
        shown = await self._sources()
        if options.get(self.media_arg, shown) != shown:  # approved for other contents
            raise ValueError(self.changed_text())
        count = len(shown) if isinstance(shown, list) else 1
        route = tool_request(self.op, candidate.model, None, count)
        if route is None:
            route = tool_request(self.op, candidate.model, (await self._schema(candidate.model))[1], count)
        if not hasattr(route, "endpoint"):
            raise ValueError(route)
        schema, declared = await self._schema(route.endpoint)
        if route.media not in declared:
            raise ValueError(f"{route.endpoint} does not take the {route.media} {self.tool} sends.")
        saved, kling = self._saved_options(), "kling-video" in route.endpoint
        call = {k: self.args[k] for k in self.extra if k in self.args}
        if undeclared := call.keys() - declared:
            raise ValueError(f"{route.endpoint} does not declare {', '.join(sorted(undeclared))}. Nothing was submitted.")
        for field in schema.fields if self.tool == "imageTo3D" else ():  # a video length is rounded below
            if field.name in call and field.enum and call[field.name] not in field.enum:
                raise ValueError(f"{field.name} must be one of {', '.join(map(str, field.enum))} for {route.endpoint}.")
        text = {}
        if self.optional_prompt and self.args.get("prompt") and "prompt" not in {f.name for f in schema.fields}:
            # Meshy's image-to-3D has no prompt, only a texture prompt.
            if "texture_prompt" not in {f.name for f in schema.fields}:
                raise ValueError(f"{route.endpoint} does not take a prompt. Call again without one; nothing was submitted.")
            text = {"texture_prompt": self.args["prompt"]}
        if self.tool == "imageToVideo":
            seconds = _whole_seconds(self.args.get("duration", self.env.get("VIDEO_DURATION") or 5))
            # Kling makes 5 or 10 seconds; the Node handler rounds the same way.
            call |= {"duration": (5 if seconds <= 5 else 10) if kling else seconds,
                     "aspect_ratio": str(self.args.get("aspect_ratio") or self.env.get("VIDEO_ASPECT_RATIO") or "16:9")}
        saved = {**{k: v for k, v in saved.items() if k in declared and k != route.media and k not in call}, **text}
        self.run = {**{k: v for k, v in self.args.items() if k not in ("confirmed", "confirmation_token", *(["prompt"] if text else []))}, **call,
                    "model": route.endpoint, **({"extra_params": saved} if self.params else {})}
        chosen = {**saved, **{k: v for k, v in call.items() if k in declared}}
        sample = "https://example.invalid/input"
        # fal fills an unset option with its declared default, so the quote does too.
        quoted = {**{f.name: f.default for f in schema.fields if f.name in declared and f.default is not None}, **chosen,
                  route.media: [sample] * count if route.media.endswith("s") else sample}
        if kling and "duration" in quoted:
            quoted["duration"] = str(quoted["duration"])  # as the Node handler sends it
        price = await self.fal_price(route.endpoint, quoted, prompt=self.args.get("prompt"), fresh=True)
        self.identity = (_digest(json.dumps([self.tool, self.run], sort_keys=True).encode()), _digest(json.dumps(shown).encode()))
        return replace(candidate, model=route.endpoint, price=price, options={**chosen, self.media_arg: shown})

    def _saved_options(self):
        try:
            values = json.loads(self.env.get(self.params) or "{}") if self.params else {}
        except ValueError:
            return {}
        return {k: v for k, v in values.items() if v not in (None, "")} if isinstance(values, dict) else {}

    async def execute(self, candidate, prompt, context):
        if await self._sources() != candidate.options[self.media_arg]:
            raise ValueError(self.changed_text())  # a refusal, not a failed run
        return await super().execute(candidate, prompt, context)

    async def execute_local(self, candidate, prompt, context):
        return await self.run_fal(self.tool, self.run, candidate, prompt, context, raw=True)
