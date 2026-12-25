"""Remembered generation choices and live quotes for the in-chat choice card.

The choices are account preferences (``app.core.generation_choices``). Quotes
run the same declared-option validation and pricing the generation tools use;
nothing is reserved or submitted here.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Callable, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.api.auth import require_admin, require_auth
from app.api.preferences import require_preference_write
from app.core import generation_choices
from app.core.preference_identity import request_preference_identity
from app.db.async_database import run_sync
from app.services import fal_pricing

router = APIRouter(prefix="/api/v1/generation", tags=["Generation choices"])

_QUOTE_PROMPT = "A preview of this choice."
# Remembering waits for a fresh quote: fal's bounded fresh read (its 429
# retries included) plus the model lookup and schema read around it. Past it
# the pick is kept for this time only and says so; no cached rate is used.
_SAVE_QUOTE_TIMEOUT_SECONDS = fal_pricing.FRESH_READ_SECONDS + 10


class ChoiceBody(BaseModel):
    source: Optional[str] = Field(None, max_length=512)
    account: Optional[str] = Field(None, max_length=512)
    worker: Optional[str] = Field(None, max_length=512)
    model: str = Field(..., min_length=1, max_length=512)
    options: dict[str, Any] = Field(default_factory=dict)


class SaveChoiceRequest(BaseModel):
    choice: ChoiceBody
    remember: bool = True
    origin: str = Field("card", pattern="^(card|settings)$")


class QuoteRequest(BaseModel):
    kind: str
    choice: ChoiceBody
    prompt: Optional[str] = Field(None, max_length=32000)
    # What the pick is for (``generation_operations``): its tool's file input
    # is priced with a sample, as the real file comes with the call.
    operation: Optional[str] = Field(None, max_length=64)


def _kind(kind: str) -> str:
    if kind not in generation_choices.KINDS:
        raise HTTPException(404, "Unknown generation kind.")
    return kind


def _identity(request: Request) -> tuple[str, str]:
    try:
        return request_preference_identity(request)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None


def _context(request: Request):
    from app.core.generation_resolver import RunContext

    api_user = getattr(request.state, "api_user", None)
    return RunContext(unattended=False, owner=api_user is None,
                      api_user_id=api_user["id"] if api_user else None)


def _here() -> str:
    from app.network import runners
    return runners.self_device_id() or "local"


@router.get("/choices")
async def list_choices(request: Request, token: str = Depends(require_auth)) -> dict:
    """Remembered and last picks per kind, after the one-time Settings migration.

    The migration writes and broadcasts preferences, so an agent-preview cookie
    only reads (the same rule as ``require_preference_write``).
    """
    from app.core import preview_access

    read_only = preview_access.grant(request) is not None

    def load():
        return {**generation_choices.load(_identity(request), run_migration=not read_only), "worker": _here(),
                "kinds": list(generation_choices.KINDS)}
    return await run_sync(load)


@router.put("/choices/{kind}")
async def save_choice(kind: str, body: SaveChoiceRequest, request: Request, operation: Optional[str] = None,
                      token: str = Depends(require_preference_write)) -> dict:
    """Record a pick as the last choice and, with ``remember``, reuse it next time.

    A pick is remembered only after a successful server-side quote priced it;
    otherwise it is kept as the last choice (this pick only) and says why.
    ``operation`` (default: the kind's text operation) is what the pick is
    for; a fal model whose inputs do not fit it is refused (422) with the
    reason, and a remembered pick must also fit the text operation that uses it.
    """
    _kind(kind)
    quoted = await _save_time_quote(kind, body.choice, request, token,
                                    _operations(kind, operation, stored=body.remember))
    if quoted.get("incompatible"):
        raise HTTPException(422, f"{quoted['incompatible']} It was not saved.")
    remember = body.remember and quoted["priced"]
    try:
        choice = await run_sync(lambda: generation_choices.save(
            _identity(request), kind, body.choice.model_dump(exclude_none=True),
            remember=remember, origin=body.origin))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    if body.remember and not remember:
        why = (quoted["quote_error"] or "This choice is unavailable right now.") \
            if quoted["unattended_skip_reason"] == "stored_choice_unavailable" else "This choice has no verified price."
        quoted["warning"] = f"{why} It was not remembered and is used for this pick only."
    return {"kind": kind, "choice": choice, "remembered": remember, **quoted}


def _operations(kind: str, operation: Optional[str], *, stored: bool) -> tuple:
    """The operations a written pick must fit: the one it was picked for and,
    when it is stored for reuse, the kind's text operation (the only one that
    reads remembered and pinned picks). Default: the text operation."""
    picked = _operation(kind, operation)
    text = _operation(kind, None)
    return (picked,) if not stored or picked == text else (picked, text)


async def _save_time_quote(kind: str, choice: ChoiceBody, request: Request, token: str, operations=None) -> dict:
    return await save_time_quote(kind, choice.model_dump(exclude_none=True), _context(request), operations)


async def save_time_quote(kind: str, choice: dict, context, operations=None) -> dict:
    """A fresh server-side quote for a pick that was just saved (also used by
    the agent's ``generationPreferences`` before it remembers a pick).

    Never a client-supplied price. Failure to quote does not lose the pick or
    imply it is free; it reports what unattended runs will do with it.
    ``operations`` (default: the kind's text operation) are what the pick
    must fit; ``incompatible`` names why it does not, and it is unpriced then.
    """
    from app.core.generation_resolver import UNKNOWN_PRICE
    if operations is None:
        from app.core import generation_operations
        operations = (generation_operations.resolve(kind),)
    try:
        quoted = await asyncio.wait_for(quote_choice(kind, choice, context, operations=operations),
                                        timeout=_SAVE_QUOTE_TIMEOUT_SECONDS)
    except TimeoutError:
        quoted = {"ok": False, "error": "The saved choice's quote timed out. Its worker or provider may be unavailable."}
    except Exception:  # noqa: BLE001 - optional provider quote must not lose a saved pick
        quoted = {"ok": False, "error": "A fresh quote for this saved choice is unavailable right now."}
    eligible = bool(quoted.get("ok") and quoted.get("priced"))
    quote_error = quoted.get("error")
    if not quoted.get("ok"):
        skip_reason = "stored_choice_unavailable"
        warning = (quote_error or "This saved choice is unavailable right now.") + " Unattended runs will skip it."
    else:
        skip_reason = "stored_choice_unpriced"
        warning = "This saved choice has no verified price. Unattended runs will skip it until a price is available."
    return {"price": quoted.get("price") or dict(UNKNOWN_PRICE), "priced": eligible, "quote_error": quote_error,
            "unattended_skip_reason": None if eligible else skip_reason,
            "warning": None if eligible else warning, "incompatible": quoted.get("incompatible"),
            **({"missing": quoted["missing"]} if quoted.get("missing") else {})}


@router.delete("/choices/{kind}")
async def forget_choice(kind: str, request: Request, token: str = Depends(require_preference_write)) -> dict:
    """Ask again next time for this kind."""
    _kind(kind)
    forgotten = await run_sync(lambda: generation_choices.forget(_identity(request), kind))
    return {"kind": kind, "forgotten": forgotten}


@router.get("/options/{kind}")
async def list_options(kind: str, request: Request, query: Optional[str] = None, limit: int = 6,
                       token: str = Depends(require_auth)) -> dict:
    """Priced options for a kind across accounts (the Settings picker)."""
    from app.core.generation_resolver import Resolver
    from app.services.generation_sources import Sources

    _kind(kind)
    limit = max(1, min(limit, 12))
    catalog = await Resolver(Sources(None, _context(request))).catalog(kind, query=query or None, limit=limit)
    return {"kind": kind, "options": catalog.get("options", [])[: limit * 2]}


def _operation(kind: str, operation: Optional[str]):
    from app.core import generation_operations
    try:
        return generation_operations.resolve(_kind(kind), operation)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


def _status(entry: dict) -> str:
    from app.core.generation_resolver import price_total
    return ("unavailable" if not entry["available"] else
            "unpriced" if price_total(entry["price"]) is None else "available")


async def _fal_providers(backend, kind: str, op) -> list[dict]:
    """fal's provider rows: one per worker that holds a fal key (each lists
    its own catalog, so the user picks the worker), plus one unavailable row
    per peer whose older code cannot be browsed. Availability comes from the
    credential, the operation and catalog presence, never from one model's
    schema or price. No keyed worker at all is one unavailable row."""
    from app.network.generation import fal_pages, update_notice

    rows: list[dict] = []

    def add(worker, name, count=None, reason=None):
        row = {"source": "fal", "account": "fal-ai", "worker": worker, "worker_name": name, "workers": [worker],
               "available": bool(count), "native": False, "reason": reason}
        if count:
            row["model_count"] = count
        elif reason is None:
            row["reason"] = f"fal.ai on {name} has no {op.label.lower()} models right now."
        rows.append(row)

    if await backend.fal_serves(kind):
        add(backend.local_worker(), "This device", len(await backend.fal_models(kind, operation=op.id)))
    if backend.context.owner and not backend.local_only:
        served, stale = await fal_pages(kind, operation=op.id, limit=1)
        for _, total, _, device, name in sorted(served, key=lambda s: (s[4].lower(), s[3])):
            add(device, name, total)
        for device, name in stale:
            add(device, name, reason=update_notice(name))
    if not rows:
        rows = [{"source": "fal", "account": "fal-ai", "worker": None, "worker_name": None, "workers": [],
                 "available": False, "native": False,
                 "reason": "No fal.ai API key on any worker. Add one in Settings, Providers."}]
    if kind == "image":
        from app.core.provider import subscription_images as sub
        if await run_sync(sub.plan_images_configured):
            # generateImage refuses fal while images use the ChatGPT plan (#1796).
            for row in rows:
                row.update(available=False, reason="Image generation is set to the ChatGPT plan, so fal.ai is not used for images.")
                row.pop("model_count", None)
    return rows


@router.get("/providers/{kind}")
async def list_providers(kind: str, request: Request, operation: Optional[str] = None,
                         token: str = Depends(require_auth)) -> dict:
    """The providers/accounts that can perform ``operation`` (default: the
    kind's text operation), unavailable ones with their reason. fal has one
    row per worker holding a key (``worker``, ``worker_name``). Pick one, then
    page its models with ``/models/{kind}`` (pass a fal row's ``worker``)."""
    import asyncio
    from app.services.generation_sources import Sources

    op = _operation(kind, operation)
    backend = Sources(None, _context(request))
    entries, fal = await asyncio.gather(backend.catalog(kind, operation=op.id, limit=1, fal=False),
                                        _fal_providers(backend, kind, op))
    providers: dict[tuple, dict] = {}
    for entry in entries:
        if entry.source == "fal":
            continue  # fal's rows come from _fal_providers
        key = (entry.source, entry.account)
        row = providers.setdefault(key, {
            "source": entry.source, "account": entry.account, "workers": [], "available": False, "reason": None,
            "native": True})
        if entry.worker not in row["workers"]:
            row["workers"].append(entry.worker)
        if entry.available:
            row["available"], row["reason"] = True, None
            row["model"] = entry.model
        elif not row["available"] and not row["reason"]:
            row["reason"] = entry.reason
    rows = fal + list(providers.values())
    return {"kind": kind, "operation": op.id, "operation_label": op.label,
            "providers": sorted(rows, key=lambda p: (not p["available"], p["source"] != "fal"))}


@router.get("/models/{kind}")
async def list_models(kind: str, request: Request, source: str = "fal", operation: Optional[str] = None,
                      query: Optional[str] = None, offset: int = 0, limit: int = 20, worker: Optional[str] = None,
                      token: str = Depends(require_auth)) -> dict:
    """One page of one provider's models for ``operation``, searched server-side.

    fal rows carry fal's rate and, once a model's schema is cached, a price;
    ``POST /quote`` prices the picked options. Nothing is submitted. fal pages
    come from the one worker named in ``worker`` (a fal provider row's
    ``worker``; omitted means this worker), never another. ``available`` false
    with a ``notice`` means that worker cannot answer now.
    """
    from app.core.generation_resolver import normalize_source
    from app.services.generation_sources import Sources

    op = _operation(kind, operation)
    offset, limit = max(0, offset), max(1, min(limit, 50))
    query = (query or "").strip()[:200] or None
    backend = Sources(None, _context(request))
    source = normalize_source(source) or "fal"
    details: dict = {}
    served_by, notice, available = None, None, True
    if source == "fal":
        here = backend.local_worker()
        served_by = worker or here
        if served_by == here:
            local = await backend.fal_page(kind, operation=op.id, query=query, offset=offset, limit=limit)
            if local is None:
                entries, total, available = [], 0, False
                notice = "This device has no fal.ai API key for this right now."
            else:
                entries, total, details = local
        elif backend.context.owner and not backend.local_only:
            from app.network.generation import catalog_page
            entries, total, details, notice = await catalog_page(
                kind, operation=op.id, worker=served_by, query=query, offset=offset, limit=limit)
            if total is None:
                entries, total, available = [], 0, False
        else:
            entries, total, available = [], 0, False
            notice = "Only the owner can browse another worker's fal.ai models."
    else:
        found = await backend.catalog(kind, source=source, operation=op.id, limit=1)
        entries = [e for e in found if e.source != "fal" and (source in (e.source, e.account))]
        if query:
            entries = [e for e in entries if query.casefold() in f"{e.source} {e.account} {e.model}".casefold()]
        total = len(entries)
        entries = entries[offset:offset + limit]
    models = []
    for entry in entries:
        view = entry.view()
        models.append({**view, **details.get(entry.model, {}), "status": _status(view)})
    return {"kind": kind, "operation": op.id, "source": source, "query": query, "models": models,
            "total": total, "offset": offset, "limit": limit, "has_more": offset + len(entries) < total,
            "worker": served_by, "notice": notice, "available": available}


@router.get("/catalog")
async def catalog(request: Request, kind: Optional[str] = None, source: Optional[str] = None,
                  model: Optional[str] = None, query: Optional[str] = None, limit: int = 15,
                  operation: Optional[str] = None, worker: Optional[str] = None,
                  token: str = Depends(require_auth)) -> dict:
    """All connected accounts/holding workers, including unavailable routes.

    Limit is per kind/source, capped at 50; use query/model to narrow the fal
    catalog, and ``worker`` to ask only the worker that holds a browsed row.
    Prices are live estimates for default options, not admission. A named
    ``model`` is a detail lookup the caller quotes next (``POST /quote``): it
    reads no listing price, so it never waits on a listing rate read, and with
    ``operation`` a fal model whose declared inputs do not fit that
    operation's tool comes back unavailable with the reason; ``needs`` names
    the inputs the person must fill in on the card first.
    No generation is submitted. Favourites never imply consent to generate.
    """
    import asyncio
    from app.core import generation_operations
    from app.core.generation_resolver import Resolver, price_total
    from app.services.generation_sources import Sources

    kinds = [_kind(kind)] if kind else list(generation_choices.KINDS)
    if operation is not None and not kind:
        raise HTTPException(422, "operation needs a kind.")
    op = _operation(kinds[0], operation) if operation else None
    limit = max(1, min(limit, 50))
    resolver = Resolver(Sources(None, _context(request)))
    catalogs = await asyncio.gather(*(
        resolver.catalog(k, source=source, model=model, query=query, limit=limit, operation=op and op.id,
                         worker=worker or None, listing_prices=not model)
        for k in kinds
    ))
    entries = []
    for result in catalogs:
        for entry in result.get("options", []):
            if model and op and entry.get("source") == "fal" and entry["available"]:
                if problem := generation_operations.schema_problem(op, entry.get("schema"), on_card=True):
                    entry = {**entry, "available": False, "reason": problem}
                elif needs := generation_operations.card_asks(op, entry.get("schema")):
                    entry = {**entry, "needs": needs}
            status = (
                "unavailable" if not entry["available"] else
                "unpriced" if price_total(entry["price"]) is None else "available"
            )
            entries.append({**entry, "status": status})
    saved = await run_sync(lambda: generation_choices.favourites(_identity(request)))
    return {"entries": entries, "favourites": saved, "kinds": kinds, "limit": limit}


@router.put("/favourites/{kind}")
async def save_favourite(kind: str, body: ChoiceBody, request: Request,
                         token: str = Depends(require_preference_write)) -> dict:
    _kind(kind)
    try:
        choice = await run_sync(lambda: generation_choices.set_favourite(
            _identity(request), kind, body.model_dump(exclude_none=True)))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return {"kind": kind, "favourite": choice}


@router.delete("/favourites/{kind}")
async def delete_favourite(kind: str, request: Request,
                           token: str = Depends(require_preference_write)) -> dict:
    _kind(kind)
    await run_sync(lambda: generation_choices.set_favourite(_identity(request), kind, None))
    return {"kind": kind, "favourite": None}


async def _job(job_id: str) -> str:
    # Automations are owner-only (the routes require admin); preference values
    # remain scoped to the authenticated caller's identity, never a supplied one.
    try:
        return await run_sync(generation_choices.validate_job_id, job_id)
    except ValueError:
        raise HTTPException(404, "Unknown job.") from None


@router.get("/jobs/{job_id}/choices")
async def job_choices(job_id: str, request: Request, token: str = Depends(require_admin)) -> dict:
    job_id = await _job(job_id)
    try:
        choices = await run_sync(lambda: generation_choices.load_job(_identity(request), job_id))
    except ValueError:
        raise HTTPException(503, "The job's generation choices could not be read.") from None
    return {"job_id": job_id, "choices": choices}


def _same_pin(a: dict, b: dict) -> bool:
    """The same account/worker/model/options pin (``origin`` is bookkeeping)."""
    def key(choice):
        return json.dumps({k: choice.get(k) for k in ("source", "account", "worker", "model", "options")},
                          sort_keys=True, separators=(",", ":"))
    return key(a) == key(b)


class PinRefused(Exception):
    """A job pin that was not written: ``status`` (422 unfit, 409 unpriced) and the reason."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


async def pin_job_choice(identity: Callable[[], tuple[str, str]], job_id: str, kind: str, value: Any,
                         context, operation: Optional[str] = None) -> dict:
    """Pin a pick for a job's unattended runs: the one writer of a job pin
    (the PUT route below and the agent's ``generationPreferences``).

    ``job_id`` is already validated; ``identity`` is called off the event
    loop. Like remembering, a pin is written only after a successful
    server-side quote priced it (nothing is submitted); a fal model whose
    inputs do not fit ``operation`` and the kind's text operation is refused
    (422), an unpriced one too (409), and the job keeps what it had. Saving
    the pin the job already has is never refused (``unchanged``).
    """
    pinned = generation_choices.clean(value)
    if pinned is None or not pinned.get("account") or not pinned.get("worker"):
        raise PinRefused(422, "A job choice must pin its account, worker and model.")
    quoted = await save_time_quote(kind, pinned, context, _operations(kind, operation, stored=True))
    if not quoted["priced"]:
        try:
            stored = (await run_sync(lambda: generation_choices.load_job(identity(), job_id))).get(kind)
        except ValueError:
            stored = None
        if stored is not None and _same_pin(stored, pinned):
            # Saving the job again with the pick it already has is not a new
            # pin: keep it and say what its next run will do.
            return {"job_id": job_id, "kind": kind, "choice": stored, "unchanged": True,
                    **await _kept_pin(kind, pinned, context, quoted)}
        if quoted.get("incompatible"):
            raise PinRefused(422, f"{quoted['incompatible']} It was not pinned.")
        why = (quoted["quote_error"] or "This choice is unavailable right now.") \
            if quoted["unattended_skip_reason"] == "stored_choice_unavailable" else "This choice has no verified price."
        raise PinRefused(409, f"{why} It was not pinned; unattended runs skip a step without a priced pick.")
    try:
        choice = await run_sync(lambda: generation_choices.save_job(identity(), job_id, kind, pinned))
    except ValueError as exc:
        raise PinRefused(422, str(exc)) from None
    return {"job_id": job_id, "kind": kind, "choice": choice, **quoted}


async def _kept_pin(kind: str, pinned: dict, context, quoted: dict) -> dict:
    """What an unchanged stored pin does on its next run. One stored before the
    operation check is not refused by the resolver (which merges its saved
    options and the call's), so a quote of the saved options alone says
    whether runs will skip it: only when no call could change that (no
    verified price, or unavailable), never for inputs a call may supply."""
    reason = quoted.get("incompatible")
    if not reason:
        return quoted
    runs = await save_time_quote(kind, pinned, context, operations=())
    kept = f"{reason} It would be refused as a new pin; this job keeps the one it already has."
    if runs.get("missing"):
        return {**runs, "incompatible": reason, "unattended_skip_reason": None,
                "warning": f"{kept} A run works only if the call supplies {', '.join(runs['missing'])}."}
    return {**runs, "incompatible": reason, "warning": kept if runs["priced"] else f"{kept} {runs['warning']}"}


@router.put("/jobs/{job_id}/choices/{kind}", dependencies=[Depends(require_admin)])
async def save_job_choice(job_id: str, kind: str, body: ChoiceBody, request: Request,
                          operation: Optional[str] = None,
                          token: str = Depends(require_preference_write)) -> dict:
    """Pin a pick for a job's unattended runs (``pin_job_choice``)."""
    _kind(kind)
    job_id = await _job(job_id)
    try:
        return await pin_job_choice(lambda: _identity(request), job_id, kind, body.model_dump(exclude_none=True),
                                    _context(request), operation)
    except PinRefused as exc:
        raise HTTPException(exc.status, exc.detail) from None


@router.delete("/jobs/{job_id}/choices/{kind}", dependencies=[Depends(require_admin)])
async def delete_job_choice(job_id: str, kind: str, request: Request,
                            token: str = Depends(require_preference_write)) -> dict:
    _kind(kind)
    job_id = await _job(job_id)
    await run_sync(lambda: generation_choices.save_job(_identity(request), job_id, kind, None))
    return {"job_id": job_id, "kind": kind, "choice": None}


@router.post("/quote")
async def quote(body: QuoteRequest, request: Request, token: str = Depends(require_auth)) -> dict:
    """Validate options against the model's declared schema and price them."""
    op = _operation(body.kind, body.operation) if body.operation else None
    return await quote_choice(_kind(body.kind), body.choice.model_dump(exclude_none=True), _context(request), body.prompt,
                              sample_for=op)


async def quote_choice(kind: str, choice: dict, context, prompt: str | None = None, operations=(),
                       sample_for=None) -> dict:
    """``operations``: a fal model must fit each one's tool (``input_problem``
    with the pick's options), else ``incompatible`` says why; nothing is priced.
    ``sample_for`` (default: the first of them) is the operation whose tool
    supplies its file input with the call: priced with a sample, never saved."""
    from app.core import generation_operations
    from app.core.generation_resolver import matches, normalize_source, price_total
    from app.services.generation_sources import Sources

    backend = Sources(None, context)
    prompt = (prompt or "").strip() or _QUOTE_PROMPT
    source = normalize_source(choice.get("account") or choice.get("source"))
    # Priced fresh by prepare below; no listing rate (cache or its lock) first.
    candidates = await backend.catalog(kind, source=source, model=choice["model"], limit=1, prompt=prompt,
                                       worker=choice.get("worker"), listing_prices=False)
    candidates = [c for c in candidates if c.available and matches(c, {k: v for k, v in choice.items() if k != "source"})]
    if len(candidates) != 1:
        return {"ok": False, "error": "This account or model is not available right now."}
    candidate = candidates[0]
    if candidate.source == "fal":
        for op in operations:
            problem = generation_operations.schema_problem(op, candidate.schema, choice.get("options"))
            if problem:
                return {"ok": False, "error": problem, "incompatible": problem, "price": candidate.price}
    options = {**candidate.options, **(choice.get("options") or {})}
    sample = {}
    if candidate.source == "fal" and candidate.schema and not candidate.schema.get("primary_text_field"):
        prompt = ""  # it takes none
    if candidate.source == "fal" and (sample_for or operations):
        sample = generation_operations.sample_input(sample_for or operations[0], candidate.model, candidate.schema)
    try:
        prepared = await backend.prepare(candidate, {**options, **sample}, prompt)
    except ValueError as exc:
        # ``missing``: required inputs these options leave to the call.
        missing = generation_operations.missing_inputs(candidate.schema, options) if candidate.source == "fal" else []
        return {"ok": False, "error": str(exc), "price": candidate.price, **({"missing": missing} if missing else {})}
    price = prepared.price
    if prepared.source == "supergrok" and kind == "video":
        from app.core import native_generation_settings as native
        from app.core.provider.native_video import estimate_price
        try:
            price = estimate_price(native.NativeVideoSettings(model=prepared.model, **prepared.options))
        except (TypeError, ValueError):
            price = candidate.price
    return {"ok": True, "price": price, "options": {k: v for k, v in prepared.options.items() if k not in sample},
            "priced": price_total(price) is not None}
