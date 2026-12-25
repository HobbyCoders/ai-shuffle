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
from dataclasses import replace
from decimal import Decimal
from functools import partial
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import url2pathname

from app.core.generation_confirmations import Confirmations
from app.core.generation_resolver import Candidate, DO_NOT_RETRY, INCLUDED_PRICE, RunContext, UNKNOWN_PRICE, price_total
from app.db.async_database import run_sync

logger = logging.getLogger(__name__)

# Larger files stay where they were saved, and longer reply data is cut: not copied into the chat.
ARTIFACT_BYTES = 100 * 1024 * 1024
FAL_LINK_NOTE = "This is fal.ai's own link, which stops working after a while: download the file soon."
NO_LINK_NOTE = "fal.ai gave no link to it; the run is in the request history at fal.ai."
FAL_UNAVAILABLE = "fal.ai is turned off or has no key on this worker."
DATA_CHARS = 60_000

# Only these kinds have per-account stored Native generation settings.
NATIVE_GROUPS = ("image", "video")
# The longest a subscription or API-key provider may take over one item.
NATIVE_SECONDS = 600.0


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


def _chat_media(value, key="", files=None):
    """Chat options with each local file checked against chat uploads and made
    absolute: the Node worker runs elsewhere, and must read the file checked here.
    ``files``: the model's inputs that take one (``ModelSchema.files``)."""
    if isinstance(value, dict):
        return {name: _chat_media(item, name, None if key else files) for name, item in value.items()}
    if isinstance(value, list):
        return [_chat_media(item, key, files) for item in value]
    from app.services.fal_schema import names_local_file
    if not isinstance(value, str) or not names_local_file(key, value, None if files is None else key in files):
        return value
    from app.core.config import settings
    from app.core.session_modes import chat_mode_read_permitted
    # A file: URL decodes to another path than the one the fence would see.
    if value.lower().startswith("file:") or not chat_mode_read_permitted("Read", {"file_path": value}):
        raise ValueError("Chat generation may read local media only from chat uploads.")
    return str((settings.effective_workspace_dir / value.strip()).resolve())


_BASE64 = re.compile(r"[A-Za-z0-9+/\s]{200,}={0,2}\s*")


def _missing_files(value, folder, key="", files=None):
    """``(field, value)`` of each local file of a request that cannot be read:
    the check sendLocalFiles in tools/providers/fal-generic.ts makes when the
    run starts, made here before anything is priced or approved."""
    if isinstance(value, dict):
        return [m for name, item in value.items() for m in _missing_files(item, folder, name, None if key else files)]
    if isinstance(value, list):
        return [m for item in value for m in _missing_files(item, folder, key, files)]
    from app.services.fal_schema import names_local_file
    if not isinstance(value, str) or not names_local_file(key, value, None if files is None else key in files):
        return []
    try:
        path = value
        if value.lower().startswith("file:"):
            url = urlsplit(value)
            if url.netloc not in ("", "localhost"):
                raise ValueError("a file on another host")
            path = url2pathname(url.path)
        if not (path := Path(folder or "", path)).is_absolute():
            return []  # a price asked outside a chat: the folder is not known yet
        if not path.is_file():
            raise FileNotFoundError(path)
        with path.open("rb"):
            return []
    except (OSError, ValueError):
        # Some fields also take raw base64, which is not a path.
        return [] if _BASE64.fullmatch(value) else [(key, value)]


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

    async def submission_key(self, candidate):
        """The key that submits a fal run priced by ``prepare``: the current
        one, and only while it is the one that priced it. Raises when the key
        was changed or fal turned off since. None: this worker's key does not
        pay for ``candidate``."""
        if candidate.source != "fal" or candidate.worker != self.local_worker():
            return None
        from app.services.fal_pricing import FalRates

        key = await self.fal_key()
        if not key:
            raise ValueError(f"{FAL_UNAVAILABLE} Nothing was submitted.")
        if FalRates._scope(key) != candidate.priced_by:
            raise ValueError("The fal.ai key was changed after this run was priced, so another account would pay for it. "
                             "Nothing was submitted. Make the call again to get its price on the account in use now.")
        return key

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
        await catalog_service.ensure()
        return [m for m in catalog_service.search(output_type=kind, q=query)
                if not m.unavailable and generation_operations.fits(op, m.category, m.endpoint_id)]

    async def fal_page(self, kind, *, operation=None, query=None, offset=0, limit=20):
        """One page of fal models for the picker, from the catalog file, with
        the reason beside each one the operation's tool cannot run. No read
        delays it, and missing or day-old prices are read behind it. A key
        the file's prices were not read with gets one batched rate read.
        A row without a price carries fal's raw rate; the card quotes the
        picked model.

        Returns ``(candidates, total, details)``; details hold display names.
        None means this worker does not serve fal for ``kind`` (an empty page
        is ``([], 0, {})``).
        """
        from app.core import generation_operations
        from app.services import fal_pricing
        from app.services.fal_catalog import catalog_service
        from app.services.fal_schema import schema_service

        op = generation_operations.resolve(kind, operation)
        worker = self.local_worker()
        if not await self.fal_serves(kind):
            return None
        models = await self.fal_models(kind, operation=operation, query=query)
        page = models[offset:offset + limit]
        ids, key = [m.endpoint_id for m in page], await self.fal_key()
        if stored := catalog_service.knows(key):
            rows = {m.endpoint_id: m.rate for m in page}
            catalog_service.price_soon(ids, key)
        else:
            try:
                rows = await fal_pricing.rates.rows(ids, key)
            except fal_pricing.PricingRequestFailed:
                rows = fal_pricing.rates.cached(ids, key)  # keep what is known
        entries, details = [], {}
        for m in page:
            schema = schema_service.peek(m.endpoint_id)
            options = schema.defaults() if schema else {}
            if stored:
                price = m.price_view() or fal_pricing.unknown("not_quoted", row=m.rate)
            elif m.endpoint_id not in rows:
                price = fal_pricing.unknown("pricing_request_failed")
            else:
                price = self._rate_price(m.endpoint_id, rows[m.endpoint_id], schema, options)
            problem = generation_operations.input_problem(op, schema, on_card=True) if schema else None
            entries.append(Candidate("fal", "fal-ai", worker, m.endpoint_id, kind, False, options=options,
                                     price=price, schema=schema.to_dict() if schema else None,
                                     available=problem is None, reason=problem))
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
        # "text" (runFalModel only) names its model; no account or card has it.
        op = None if kind == "text" else generation_operations.resolve(kind, operation)
        if fal and source in (None, "fal", "fal.ai", "fal-ai") and await self.fal_key():
            key = await self.fal_key()
            if model:
                # An exactly named model (runFalModel, a picked card row) keeps
                # any category; one the listing lacks is looked up at fal.
                found = await catalog_service.find(model, key)
                models = [found] if found and found.output_type in (kind, None) else []
            else:
                models = await self.fal_models(kind, operation=op.id, query=query) if op else []
            limit = max(1, min(limit, 50))
            models = models[:limit] if model or query else await self._suggestions(op, models, limit, key)
            from app.services import fal_pricing
            rows = None
            stored = listing_prices and catalog_service.knows(key)
            if stored:
                catalog_service.price_soon([m.endpoint_id for m in models], key)
                await catalog_service.price_now(models, key)
            unpriced = [] if stored else [m.endpoint_id for m in models]
            if listing_prices and unpriced:
                try:
                    # One pricing request for the page; fal rate-limits per-model reads.
                    rows = await fal_pricing.rates.rows(unpriced, key)
                except fal_pricing.PricingRequestFailed:
                    rows = None
            to_quote = []
            for m in models:
                schema = await schema_service.get_schema(m.endpoint_id, key)
                options = schema.defaults() if schema else {}
                # As it is now: a refresh or another key may have replaced it.
                m = catalog_service.get(m.endpoint_id) or m
                if schema and stored and catalog_service.knows(key):
                    # Never the bare base rate: it is too low for many models.
                    price = m.price_view() or fal_pricing.unknown("pricing_request_failed", row=m.rate)
                    if prompt and price.get("reason") == "needs_prompt" and catalog_service.supports_estimate(m.endpoint_id) is False:
                        price = fal_pricing.price_from_row(m.rate, schema, options, prompt)
                elif listing_prices:
                    price = await self.fal_price(m.endpoint_id, options, prompt=prompt, rows=rows)
                else:
                    # Not quoted here: prepare prices it from fal's current rate.
                    price = dict(UNKNOWN_PRICE) if schema else fal_pricing.unknown("schema_unavailable")
                entries.append(Candidate("fal", "fal-ai", worker, m.endpoint_id, kind, False,
                                         options=options, price=price, schema=schema.to_dict() if schema else None,
                                         available=schema is not None,
                                         reason=None if schema else m.unavailable or "Model schema is unavailable."))
                if prompt and listing_prices and price.get("reason") in ("needs_prompt", "not_quoted"):
                    to_quote.append(entries[-1])
            # A card shows these rows as quoted, so price them as they would run.
            await asyncio.gather(*(self._quote_row(entry, prompt) for entry in to_quote))
        if not self.context.owner or op is None or not op.native:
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

    async def _suggestions(self, op, models, limit, key):
        """The first ``limit`` models, in fal's order, that ``op``'s tool can run as they are."""
        from app.core.generation_resolver import runs_as_offered
        from app.services.fal_catalog import catalog_service
        from app.services.fal_schema import schema_service

        found, worker = [], self.local_worker()
        for m in models:
            schema = await schema_service.get_schema(m.endpoint_id, key)
            price = (m.price_view() if catalog_service.knows(key) else None) or {}
            # A schema that cannot be read now is shown as such, not searched past.
            if schema is None or runs_as_offered(Candidate("fal", "fal-ai", worker, m.endpoint_id, op.kind, False, options=schema.defaults(),
                                                           price=price, schema=schema.to_dict()), op.id):
                found.append(m)
            if len(found) == limit:
                break
        return found

    async def _quote_row(self, entry, prompt):
        from app.services import fal_pricing

        try:
            entry.price = await self.fal_price(entry.model, entry.options, prompt=prompt, fresh=True)
        except ValueError as exc:  # fal wants an option the defaults lack
            entry.price = fal_pricing.unknown("invalid_options", str(exc))

    @staticmethod
    def _rate_price(model, row, schema, options, prompt=None):
        """A listing price from a key's own rate: only where fal says it cannot
        estimate the model. Any other's base rate can be far too low, so it is
        shown as a rate until the model is quoted."""
        from app.services import fal_pricing
        from app.services.fal_catalog import catalog_service
        if row is not None and (schema is None or catalog_service.supports_estimate(model) is not False):
            return fal_pricing.unknown("not_quoted", row=row)
        return fal_pricing.price_from_row(row, schema, options, prompt)

    async def fal_price(self, model, options, *, prompt=None, rows=None, fresh=False, key=None):
        """The price of ``options``. ``fresh`` (admission) asks fal to price
        this exact request (``fal_pricing.quote``); a listing price comes from
        ``rows``, an already fetched ``{endpoint: row}`` batch, or the shared
        rate cache. ``key``: the one the run is submitted with, when it is known.
        """
        from app.services import fal_pricing
        from app.services.fal_schema import schema_service
        key = key or await self.fal_key()
        try:
            schema = await schema_service.get_schema(model, key)
            if fresh:
                return await self._fresh_price(model, schema, options, prompt, key)
            if rows is None or model not in rows:
                rows = await fal_pricing.rates.rows([model], key)
            if schema is None:
                return fal_pricing.unknown("schema_unavailable", row=rows.get(model))
            return self._rate_price(model, rows.get(model), schema, options, prompt)
        except fal_pricing.PricingRequestFailed as exc:
            return fal_pricing.unknown("pricing_request_failed", str(exc))

    @staticmethod
    async def _fresh_price(model, schema, options, prompt, key):
        from app.services import fal_pricing
        from app.services.fal_catalog import catalog_service

        if schema is None:
            return fal_pricing.unknown("schema_unavailable")

        async def read_row():
            return (await fal_pricing.rates.rows([model], key, fresh=True)).get(model)

        known = catalog_service.get(model)
        price = await fal_pricing.quote(
            schema, options, prompt, key, read_row, support=partial(catalog_service.supports_estimate, model),
            learn=partial(catalog_service.learn, model, known.updated_at if known else None))
        if price["status"] == "unknown" and price.get("rate"):
            # What a run usually costs, for the owner deciding on one unpriced run.
            if usual := await catalog_service.typical(model, key):
                price["typical"] = usual
        return price

    @staticmethod
    def _priced(candidate, price, key):
        """``candidate`` at ``price``, bound to the account that gave it (``submission_key``)."""
        from app.services.fal_pricing import FalRates

        priced = replace(candidate, price=price)
        priced.priced_by = FalRates._scope(key)
        return priced

    async def prepare(self, candidate, options, prompt):
        if candidate.worker != self.local_worker():
            from app.network.generation import prepare
            return await prepare(candidate, options, prompt, self.context)
        if candidate.source == "fal":
            from app.services.fal_schema import schema_service
            if not (key := await self.fal_key()):
                raise ValueError(f"{FAL_UNAVAILABLE} Nothing was submitted.")
            schema = await schema_service.get_schema(candidate.model, key)
            if schema is None:
                raise ValueError("The model's declared options are unavailable.")
            given = values = schema.validate_options(options, prompt)
            files = schema.files()
            if self.context.chat_mode:
                values = _chat_media(values, files=files)
            asked, before = (replace(candidate, price=dict(UNKNOWN_PRICE),
                                     options={k: v for k, v in request.items() if k != schema.primary_text_field})
                             for request in (values, given))
            if values != given:  # recorded with the paths as given before they were resolved here
                asked.before = before
            try:
                if missing := await run_sync(_missing_files, values, getattr(self.node, "cwd", None), files=files):
                    # A chat gets the field only: the value is this worker's own path by now.
                    named = "; ".join(field if self.context.chat_mode else f"{field}: {value[:300]}" for field, value in missing)
                    raise ValueError(f"Local file not found ({named}). Nothing was submitted.")
                # Prepared prices admit runs (cap, confirmation, the peer's
                # price-equality check), so they come from fal's current rate.
                priced = self._priced(asked, await self.fal_price(candidate.model, asked.options, prompt=prompt, fresh=True, key=key), key)
                priced.before = asked.before
                return priced
            except ValueError as exc:
                exc.candidate = asked  # what was asked: this request may have been paid for already (Resolver._cut_off)
                raise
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
        from app.core.generation_resolver import DailyCapReached
        from app.network import generation
        if not await generation.reserve(amount):
            raise DailyCapReached(await generation.cap_refusal(estimate))
        return True

    async def execute(self, candidate, prompt, context):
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
        except asyncio.CancelledError:
            raise
        except Exception:
            return {"success": False, "error": "Generation did not confirm an outcome. The provider may still finish and bill it. "
                    "The budget remains reserved; no fallback or automatic retry was made. " + DO_NOT_RETRY}

    @staticmethod
    def _artifact_result(output, kind, session_id, with_paths=False):
        """A paid run's result with its files as session artifacts. A file
        that cannot be one is served from where it is saved (where paths may be
        shown) or by fal's own link, and a reply without files is the result
        itself: a run that was paid for is never reported as failed here."""
        from app.core.artifact_store import store_bytes
        from app.core.query_streaming import MAX_DISPLAY_OUTPUT_SIZE

        def stored(data, mime, filename):
            """The hash of the stored copy; None when it cannot be stored."""
            try:
                return store_bytes(data() if callable(data) else data, mime=mime, filename=filename,
                                   created_by_session=session_id)["hash"]
            except Exception:  # noqa: BLE001 - disk or database: the paid result is still returned
                logger.warning("Could not keep a generated file with its chat", exc_info=True)
                return None

        key = {"image": "image_url", "video": "video_url", "audio": "audio_url"}.get(kind, "output_url")
        extra = {name: output[name] for name in ("files", "model_used", "model_url", "model_urls", "thumbnail_url") if output.get(name)}
        if output.get("data") is not None:
            # Postgres stores no NUL, and the result is a stored row.
            text = re.sub(r"(?<!\\)((?:\\\\)*)\\u0000", r"\1", json.dumps(output["data"], ensure_ascii=False))
            extra |= {"data": json.loads(text)} if len(text) <= DATA_CHARS else {"data": text[:DATA_CHARS], "data_truncated": True}
            # The chat may show only the start of it (bound_card_result). Files are kept
            # by content for the chat that made them first, so the copy names its chat.
            whole = json.dumps({"chat": session_id, "reply": json.loads(text)}, ensure_ascii=False).encode()
            if len(text) > MAX_DISPLAY_OUTPUT_SIZE and (whole := stored(whole, "application/json", "reply.json")):
                extra["data_url"] = f"/api/v1/artifacts/{whole}?" + urlencode({"session_id": session_id})
        if not any(output.get(name) for name in ("outputs", "file_path", "provider_url")):
            return {"success": True, **extra}
        urls = []
        for item in output.get("outputs") or [output]:
            # ``url`` is this worker's own by-path route where the file was saved.
            shown = {name: item[name] for name in ("key", "note", "mime_type", "filename") if item.get(name)}
            path, url = Path(item["file_path"]) if item.get("file_path") else None, None
            if path is not None:
                try:
                    size = path.stat().st_size if path.is_file() else None
                except OSError:
                    size = None
                if size is None:
                    shown["note"] = "The saved copy is missing."
                elif size > ARTIFACT_BYTES:
                    shown["note"] = "Too large to keep with this chat."
                elif digest := stored(path.read_bytes, item.get("mime_type"), path.name):
                    suffix = "/video.mp4" if item.get("mime_type") == "video/mp4" else ""
                    url = f"/api/v1/artifacts/{digest}{suffix}?" + urlencode({"session_id": session_id})
                else:
                    shown["note"] = "It could not be kept with this chat."
                if with_paths and size is not None:
                    # Workspace paths let editImage/imageToVideo chain, as before.
                    shown["file_path"] = str(path)
                    url = url or item.get("url") or output.get(key) or output.get("output_url")
            if url is None:
                url = item.get("provider_url")
                if path is not None or not url:  # else the executor's note says it
                    shown["note"] = f"{shown.get('note', '')} {FAL_LINK_NOTE if url else NO_LINK_NOTE}".strip()
            urls.append({"url": url, **shown})
        # The first file's name, path and note stand beside its link too.
        first = {name: value for name, value in urls[0].items() if name not in ("url", "key")}
        result = {"success": True, key: urls[0]["url"], "output_url": urls[0]["url"], **first, "outputs": urls, **extra}
        return result

    async def run_fal(self, tool, args, candidate, prompt, context, *, raw=False):
        """Every fal job starts here: submitted, stored and collected by
        ``generation_jobs``. ``peer_job`` says how the worker it is for asked."""
        from app.core import generation_jobs

        if (self.serve_peer or context.chat_mode) and not context.session_id:
            # Only a session artifact may leave here; raw Node output holds
            # this worker's paths. Refused before anything is submitted.
            return {"success": False, "error": "A saved session is required for this generation; nothing was submitted."}
        try:
            key = await self.submission_key(candidate)
        except ValueError as exc:
            return {"success": False, "error": str(exc)}
        job = {"wait": generation_jobs.WAIT_SECONDS if context.wait_for_result else 0, **(self.peer_job or {})}
        return await generation_jobs.run(self.node, tool, args, credential=key, candidate=candidate, prompt=prompt, context=context, raw=raw, **job)

    async def execute_local(self, candidate, prompt, context):
        if candidate.source == "fal":
            from app.services.fal_schema import schema_service
            schema = await schema_service.get_schema(candidate.model, await self.fal_key())
            values = schema.validate_options(candidate.options, prompt)
            files = schema.files()
            request = {"endpoint_id": candidate.model, "input": values, "output_type": candidate.kind,
                       **({} if files is None else {"file_inputs": sorted(files)})}
            return await self.run_fal("runFalModel", request, candidate, prompt, context)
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
    "extendVideo": ("video_path", ("VIDEO_MODEL",), "fal-ai/veo3.1/fast/extend-video", None,
                    ("negative_prompt",), None),
    "audioToAudio": ("audio_path", ("AUDIO_TO_AUDIO_MODEL",), None, "AUDIO_TO_AUDIO_MODEL_PARAMS", (), "audio to audio"),
    "imageTo3D": ("image_path", ("IMAGE_TO_3D_MODEL", "MODEL3D_MODEL"), "fal-ai/hunyuan3d/v2/turbo", "IMAGE_TO_3D_MODEL_PARAMS",
                  ("topology", "enable_pbr", "target_polycount"), "image to 3D"),
}
# Settings an edit reads from its worker's environment, fixed when the session
# connected (query_options reconnects when one changes).
EDIT_SETTINGS = frozenset({"VIDEO_DURATION", "VIDEO_ASPECT_RATIO"} | {
    name for _, models, _, params, *_ in EDIT_TOOLS.values() for name in (*models, params) if name})


# As the tool says (``generateWithReference``), whatever the model would take.
MAX_REFERENCES = 14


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
    threshold, cap. ``env`` (the saved models and options) and ``cwd`` are the
    Node worker's own; the fal key is read for each call, as everywhere.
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
        if tool == "generateWithReference" and len(self.args.get(self.media_arg) or ()) > 1:
            self.default = "fal-ai/flux-pro/kontext/multi"  # the one of that family that takes several
        self.model_setting = (f"Settings > Default models > Generation catalog > fal.ai models (pin one for {pinned})"
                              if pinned else "")
        self.run: dict = {}
        self.asked = None  # the request ``prepare`` built, which ``quoted`` prices
        # What differs from what was asked for: a text left out, another length.
        self.notice = self.length = None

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
        if len(paths) > MAX_REFERENCES:
            raise ValueError(f"{self.tool} takes at most {MAX_REFERENCES} images; {len(paths)} were given. Nothing was submitted.")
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

    async def _route(self, model, key, count):
        """The declared inputs of the model that runs, and where the files go.
        The model picked is the model run. Only a text model, which takes no
        file, gives way to its own version for files, where fal has one."""
        from app.core import generation_operations as operations
        from app.services.fal_schema import schema_service

        schema = await schema_service.get_schema(model, key)
        if schema is None:
            raise ValueError(f"The declared options of {model} are unavailable.")
        if operations.takes_no_source(self.op, schema) and (other := operations.twin(self.op, model)):
            known = await schema_service.get_schema(other, key)
            if known is not None and not operations.takes_no_source(self.op, known):
                schema = known
        return schema, operations.tool_request(self.op, schema, count)

    def _options(self, schema, route, model):
        """``(options, prompt)`` of the request, as the model declares them: the
        call's own arguments, then this tool's defaults and saved options."""
        from app.core.generation_operations import fits_input, fitted_seconds

        fields, name = {f.name: f for f in schema.fields}, schema.endpoint_id
        declared = fields.keys() - {schema.primary_text_field, route.media}
        call = {k: self.args[k] for k in self.extra if k in self.args}
        if undeclared := call.keys() - declared:
            raise ValueError(f"{name} does not declare {', '.join(sorted(undeclared))}. Nothing was submitted.")
        prompt = self.args.get("prompt")
        if prompt and not schema.primary_text_field:
            if "texture_prompt" in declared:  # Meshy's image-to-3D has only this one
                call["texture_prompt"] = prompt
            elif self.optional_prompt:
                raise ValueError(f"{name} does not take a prompt. Call again without one; nothing was submitted.")
            else:
                self.notice = f"{name} takes no text, so the prompt is not used."
            prompt = None
        if self.tool == "imageToVideo":
            if "duration" in declared:
                seconds = _whole_seconds(self.args.get("duration", self.env.get("VIDEO_DURATION") or 5))
                if fitted := fitted_seconds(schema, "duration", seconds):
                    call["duration"], made = fitted
                    if made != seconds and ("duration" in self.args or self.env.get("VIDEO_DURATION")):
                        self.length = f"{name} does not make a video of {seconds} seconds, so this one is {made:g} seconds."
                elif "duration" in call:
                    raise ValueError(f"{name} makes no video of {seconds} seconds. Nothing was submitted.")
            ratio = str(self.env.get("VIDEO_ASPECT_RATIO") or "16:9")
            if "aspect_ratio" in declared and "aspect_ratio" not in call and fits_input(schema, "aspect_ratio", ratio):
                call["aspect_ratio"] = ratio
        # Saved for the model chosen in Settings: another one takes what fits it.
        # A file only ever comes from the call.
        files = schema.files() or {}
        saved = {k: v for k, v in self._saved_options().items() if k in declared and k not in call
                 and k not in files and (model == self.chosen or fits_input(schema, k, v))}
        return {**saved, **call}, prompt

    async def _request(self, candidate, shown, key):
        """The whole request as fal gets it, the files aside: checked, priced,
        approved, recorded and sent as this. The Node tool only puts the files in."""
        from app.core.generation_operations import input_problem
        from app.services.fal_schema import SAMPLE_MEDIA

        self.notice = self.length = None
        count = len(shown) if isinstance(shown, list) else 1
        schema, route = await self._route(candidate.model, key, count)
        if isinstance(route, str):
            raise ValueError(f"{input_problem(self.op, schema, sources=count) or route} Nothing was submitted.")
        chosen, text = self._options(schema, route, candidate.model)
        if problem := input_problem(self.op, schema, chosen, sources=count):
            raise ValueError(f"{problem} Nothing was submitted.")
        values = schema.validate_options({**chosen, route.media: route.files([SAMPLE_MEDIA] * count)}, text)
        self.run = {self.media_arg: self.args[self.media_arg], "model": schema.endpoint_id,
                    "source_field": route.media, "source_list": route.many,
                    "input": {k: v for k, v in values.items() if k != route.media}}
        self.identity = (_digest(json.dumps([self.tool, self.run], sort_keys=True).encode()), _digest(json.dumps(shown).encode()))
        self.quoted = {k: v for k, v in values.items() if k != schema.primary_text_field}, text
        # The approval, the receipt and the job record show every value that is sent.
        options = {k: v for k, v in self.quoted[0].items() if k != route.media}
        return replace(candidate, model=schema.endpoint_id, price=dict(UNKNOWN_PRICE), options={**options, self.media_arg: shown})

    async def _as_recorded_before(self, candidate, shown, key):
        """This call as the version before the declared inputs decided it wrote
        it down: a job bought then and cut off is still this call's job
        (``generation_jobs.cut_off``). Only ever looked up, never submitted."""
        from app.services.fal_schema import schema_service

        model, media = candidate.model, {"extendVideo": "video_url", "audioToAudio": "audio_url"}.get(self.tool, "image_url")
        if self.op.kind == "image":
            several = isinstance(shown, list) and len(shown) > 1
            if "kontext" in model:
                model, media = ("fal-ai/flux-pro/kontext/multi", "image_urls") if several else (model, media)
            elif "nano-banana" in model:
                known = model in ("fal-ai/nano-banana-2", "fal-ai/nano-banana-2/edit")
                model, media = f"fal-ai/nano-banana-{'2' if known else 'pro'}/edit", "image_urls"
        elif self.op.id in ("image-to-video", "image-to-3d"):
            model = model.replace(self.op.id.replace("image", "text", 1), self.op.id)
        schema = await schema_service.get_schema(model, key) or await schema_service.get_schema(candidate.model, key)
        if schema is None:
            return None
        names = {f.name for f in schema.fields}
        declared = names - {schema.primary_text_field}
        if self.op.kind == "image" and "image_urls" in declared:
            media = "image_urls"
        call = {k: self.args[k] for k in self.extra if k in self.args}
        if self.tool == "imageToVideo":
            seconds = _whole_seconds(self.args.get("duration", self.env.get("VIDEO_DURATION") or 5))
            call |= {"duration": (5 if seconds <= 5 else 10) if "kling-video" in model else seconds,
                     "aspect_ratio": str(self.args.get("aspect_ratio") or self.env.get("VIDEO_ASPECT_RATIO") or "16:9")}
        options = {k: v for k, v in self._saved_options().items() if k in declared and k != media and k not in call}
        if self.optional_prompt and self.args.get("prompt") and "prompt" not in names:
            options["texture_prompt"] = self.args["prompt"]
        options |= {k: v for k, v in call.items() if k in declared}
        return replace(candidate, model=model, options={**options, self.media_arg: shown})

    async def prepare(self, candidate, options, prompt):
        if not (key := await self.fal_key()):
            raise ValueError(f"{FAL_UNAVAILABLE} Nothing was submitted.")
        shown = await self._sources()
        if options.get(self.media_arg, shown) != shown:  # approved for other contents
            raise ValueError(self.changed_text())
        before = None
        try:
            if self.asked is None or self.asked.choice() != candidate.choice():
                self.asked = None
                before = await self._as_recorded_before(candidate, shown, key)
                self.asked = await self._request(candidate, shown, key)
                self.asked.before, self.asked.notice = before, " ".join(filter(None, (self.length, self.notice))) or None
            # Else it was approved as it is: that very request is priced again.
            quoted, text = self.quoted
            price = await self.fal_price(self.asked.model, quoted, prompt=text, fresh=True, key=key)
        except ValueError as exc:
            exc.candidate = self.asked or before  # as in Sources.prepare: it may have been paid for already
            raise
        if self.length:
            price = {**price, "basis": "; ".join(filter(None, (self.length.rstrip("."), price.get("basis"))))}
        priced = self._priced(self.asked, price, key)
        priced.before, priced.notice = self.asked.before, self.asked.notice
        return priced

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
