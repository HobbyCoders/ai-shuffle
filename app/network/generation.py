"""Versioned unified-generation actions over authenticated worker controls.

Version 2 adds reported-cost overrun accounting to catalog/prepare/reserve/execute.
Older peers must be updated; requests never fall back to an old lane. A peer
that prices fal from its base rate alone (no ``fal_estimates`` capability) runs
no fal model for this worker, and its fal prices are never shown.
Credentials remain on the holding worker. Paid submissions are never replayed.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import asdict, replace
from uuid import UUID, uuid4

from app.core.generation_budget import ensure_wanted
from app.core.generation_resolver import (
    DAILY_CAP_MESSAGE, OTHER_ACCOUNT_MESSAGE, UNKNOWN_PRICE, Candidate, RunContext, price_total, same_price,
)
from app.db.async_database import run_sync
from app.network import control, engine, runners

from app.core.runner_capabilities import FAL_ESTIMATES_VERSION, GENERATION_VERSION

WIRE_VERSION = GENERATION_VERSION
ACTION = "generation"
# Discovery must not hold a tool call on a slow peer; submissions keep theirs.
CATALOG_TIMEOUT = 15


# A fal job answered to this worker's older version, which cannot collect it,
# must come back before that version's 300 s wait for "execute" ends.
EXECUTE_ANSWER_SECONDS = 240


class Unconfirmed(ValueError):
    """The request may have reached that worker; no answer came back."""


async def keeps_jobs(worker) -> bool:
    """Whether that worker stores its fal jobs and answers "collect"
    (capability ``generation_jobs``); an older one only waits."""
    peer = await run_sync(runners.find, worker)
    return bool(((peer or {}).get("capabilities") or {}).get("generation_jobs"))


def require_version(peer):
    version = (peer.get("capabilities") or {}).get("generation", 0)
    if type(version) is not int or version < WIRE_VERSION:
        raise ValueError("Update that worker before using unified generation; it uses an older generation protocol.")


def _estimates_fal(peer) -> bool:
    version = ((peer or {}).get("capabilities") or {}).get("fal_estimates", 0)
    return type(version) is int and version >= FAL_ESTIMATES_VERSION


def update_notice(name: str) -> str:
    return f"Update {name} to run fal.ai models there."


async def _require_fal_estimates(candidate) -> None:
    if candidate.source == "fal":
        peer = await run_sync(runners.find, candidate.worker)
        if peer and peer.get("online") and not _estimates_fal(peer):
            raise ValueError(update_notice(peer.get("device_name") or candidate.worker))


async def request(worker, operation, *, on_dispatch=None, **body):
    peer = await run_sync(runners.find, worker)
    if not peer or not peer.get("online"):
        raise ValueError("The account-holding worker is unavailable. No other worker was used.")
    require_version(peer)
    try:
        timeout = {"execute": 300, "catalog": CATALOG_TIMEOUT}.get(operation, 60)
        response = await control.call(worker, ACTION, {"version": WIRE_VERSION, "operation": operation, **body}, timeout=timeout,
                                      on_dispatch=on_dispatch)
    except control.RunnerUnreachable:  # maybe-applied: "did not confirm"; never retried
        raise Unconfirmed("The account-holding worker did not confirm the outcome. Do not automatically retry a generation submission.") from None
    except control.ControlRefused:
        raise ValueError("The account-holding worker refused unified generation. Check its account or update that worker; no fallback was used.") from None
    if type(response.get("version")) is not int or response["version"] != WIRE_VERSION:
        raise ValueError("Update that worker before using unified generation; its reply uses an older generation protocol.")
    return response


async def catalog(kind, *, source=None, model=None, query=None, limit=15, prompt=None, worker=None, operation=None,
                  listing_prices=True):
    """Ask online peers (or only ``worker``) in parallel, each with a short timeout.

    ``operation`` travels as ``media_operation``; an older peer ignores it and
    lists rows for a text call, so its reply is dropped for any other
    operation unless a model was named (any category matches a named model).
    """
    from app.core import generation_operations
    text_only = generation_operations.resolve(kind, operation).native
    # Sent only when off; a peer that ignores it just lists cached prices.
    extra = {} if listing_prices else {"listing_prices": False}

    async def one(peer):
        try:
            response = await request(peer["device_id"], "catalog", kind=kind, source=source, model=model, query=query,
                                     limit=limit, prompt=prompt, media_operation=operation, **extra)
        except ValueError as exc:
            # Surface old/unreachable workers rather than silently treating their
            # accounts as absent. No account identities are advertised in presence.
            return [Candidate(source or "unavailable", source or peer["device_id"], peer["device_id"],
                              model or "unavailable", kind, False, available=False, reason=str(exc))]
        found = []
        try:
            for item in response.get("candidates", []):
                candidate = Candidate.from_wire(item)
                if candidate.worker != peer["device_id"] or candidate.kind != kind:
                    raise ValueError("Invalid generation catalog from the account-holding worker.")
                if candidate.source == "fal" and not _estimates_fal(peer):
                    candidate = replace(candidate, available=False, price=dict(UNKNOWN_PRICE),
                                        reason=update_notice(peer.get("device_name") or peer["device_id"]))
                found.append(candidate)
        except (ValueError, TypeError, AttributeError):
            # One malformed reply makes that worker unavailable, not the search.
            return [Candidate(source or "unavailable", source or peer["device_id"], peer["device_id"],
                              model or "unavailable", kind, False, available=False,
                              reason="Invalid generation catalog from that worker; nothing from it was used.")]
        if not text_only and not model and response.get("media_operation") != operation:
            # An older peer ignored the operation: its rows are for a text call.
            return []
        return found

    peers = [p for p in await run_sync(runners.other_workers)
             if p.get("online") and (worker is None or p.get("device_id") == worker)]
    return [c for found in await asyncio.gather(*(one(p) for p in peers)) for c in found]


async def fal_pages(kind, *, operation, query=None, offset=0, limit=20, worker=None):
    """Ask online peers (or only ``worker``) in parallel for one page of fal models.

    Returns ``(served, stale)``. ``served`` holds ``(candidates, total,
    details, worker, name)`` from each peer that serves fal for ``kind``; its
    total may be 0 (nothing matches there). A peer without fal is left out.
    ``stale`` holds ``(worker, name)`` for peers whose older code lists fal but
    cannot page or filter by operation (or echoes another operation), or
    prices it from the base rate alone: they need an update first.
    """
    peers = [p for p in await run_sync(runners.other_workers)
             if p.get("online") and (worker is None or p.get("device_id") == worker)]

    async def one(peer):
        device = peer["device_id"]
        try:
            response = await request(device, "catalog", kind=kind, source="fal", query=query,
                                     limit=max(1, min(limit, 50)), media_operation=operation,
                                     page={"offset": offset, "limit": limit})
            found = [Candidate.from_wire(item) for item in response.get("candidates", [])]
        except (ValueError, TypeError, AttributeError):
            return None
        page = response.get("page")
        if not isinstance(page, dict):
            # Older code answered with its plain catalog: one unfiltered first page.
            return "stale" if any(c.source == "fal" for c in found) else None
        if response.get("media_operation") != operation or type(page.get("total")) is not int:
            return "stale"
        # A peer before ``serves`` sent total 0 when it had no fal.
        if page.get("serves") is False or (page.get("serves") is not True and page["total"] == 0):
            return None
        if any(c.source != "fal" or c.kind != kind or c.worker != device for c in found):
            return None
        if not _estimates_fal(peer):
            return "stale"
        details = page.get("details") if isinstance(page.get("details"), dict) else {}
        return found, page["total"], details, device, peer.get("device_name") or device

    served, stale = [], []
    for peer, answer in zip(peers, await asyncio.gather(*(one(p) for p in peers))):
        if answer == "stale":
            stale.append((peer["device_id"], peer.get("device_name") or peer["device_id"]))
        elif answer is not None:
            served.append(answer)
    return served, stale


async def catalog_page(kind, *, operation, worker, query=None, offset=0, limit=20):
    """One page of fal models from peer ``worker``, the one the user picked.

    There is no implicit winner between workers: the caller names the worker
    (the provider list has one fal row per serving worker). Returns
    ``(candidates, total, details, notice)``; ``total`` None means that worker
    cannot answer now (offline, no fal, or older code) and ``notice`` says so.
    """
    served, stale = await fal_pages(kind, operation=operation, query=query, offset=offset, limit=limit, worker=worker)
    if served:
        found, total, details, _, _ = served[0]
        return found, total, details, None
    if stale:
        return [], None, {}, update_notice(stale[0][1])
    peer = await run_sync(runners.find, worker)
    name = (peer or {}).get("device_name") or "That worker"
    return [], None, {}, f"{name} is not serving fal.ai models right now. Reload to try again."


async def prepare(candidate, options, prompt, context):
    await _require_fal_estimates(candidate)
    if candidate.source == "fal" and candidate.kind in ("video", "3d"):
        # Refused before a price, an approval or a reservation: a worker that
        # does not store its jobs loses one that outlasts its 5 minute wait.
        peer = await run_sync(runners.find, candidate.worker) or {}
        if peer.get("online") and not await keeps_jobs(candidate.worker):
            raise ValueError(f"Not started: update AI Shuffle on {peer.get('device_name') or candidate.worker} first. It holds the "
                             "fal.ai account, and its version can lose a video or 3D job that takes more than 5 minutes. "
                             "Nothing was submitted.")
    response = await request(candidate.worker, "prepare", kind=candidate.kind, source=candidate.account,
                             model=candidate.model, options=options, prompt=prompt, session_id=context.session_id, chat_mode=context.chat_mode)
    prepared = Candidate.from_wire(response["candidate"]) if response.get("candidate") is not None else None
    if prepared:
        prepared.request_version = response.get("request_version")
    if prepared and any(getattr(prepared, key) != getattr(candidate, key) for key in ("worker", "account", "source", "kind", "model")):
        raise ValueError("The account-holding worker changed the selected source.")
    if isinstance(response.get("invalid"), str):
        refusal = ValueError(response["invalid"][:1000])
        refusal.candidate = prepared
        raise refusal
    if prepared is None:
        raise ValueError("The account-holding worker sent no prepared generation.")
    if prepared.source == "fal":
        if not isinstance(response.get("priced_by"), str) or not response["priced_by"]:
            raise ValueError(update_notice(candidate.worker))
        prepared.priced_by = response["priced_by"][:64]
    return prepared


async def reserve(amount):
    ctx = await run_sync(engine.load_context)
    if ctx is not None and ctx.founder_device_id != ctx.device_id:
        response = await request(ctx.founder_device_id, "reserve", amount=str(amount))
        return response.get("reserved") is True
    from app.core import generation_budget
    return await run_sync(generation_budget.reserve, amount)


async def cap_refusal(estimate=None):
    """Why ``reserve`` refused, from the worker whose limit it checked."""
    ctx = await run_sync(engine.load_context)
    if ctx is None or ctx.founder_device_id == ctx.device_id:
        from app.core import generation_budget
        return await run_sync(generation_budget.refusal, estimate)
    peer = await run_sync(runners.find, ctx.founder_device_id) or {}
    kept = f" That limit is kept on the worker {peer.get('device_name') or ctx.founder_device_id}; change it there."
    try:
        response = await request(ctx.founder_device_id, "cap-refusal", estimate=None if estimate is None else str(estimate))
        if isinstance(response.get("text"), str):
            return response["text"][:1000] + kept
    except ValueError:
        pass  # an older or unreachable founder: no figures
    return DAILY_CAP_MESSAGE + kept


async def record_overrun(amount):
    ctx = await run_sync(engine.load_context)
    if ctx is not None and ctx.founder_device_id != ctx.device_id:
        response = await request(ctx.founder_device_id, "record-overrun", amount=str(amount))
        if response.get("recorded") is not True:
            raise ValueError("The network founder did not confirm reported generation cost accounting.")
        return
    from app.core import generation_budget
    await run_sync(generation_budget.record_overrun, amount)


async def execute(candidate, prompt, context, *, job_id=None, leaving=None):
    """``job_id``: that worker answers once fal has the job, stored under this
    ID; ``generation_jobs`` here then follows it with :func:`collect`.
    ``leaving`` is called before each attempt; if it raises, nothing is sent."""
    await _require_fal_estimates(candidate)
    job = {"detach": True} if job_id else {}
    response = await request(candidate.worker, "execute", kind=candidate.kind, source=candidate.account,
                             model=candidate.model, options=candidate.options, prompt=prompt,
                             price=candidate.price, priced_by=candidate.priced_by, session_id=context.session_id, chat_mode=context.chat_mode,
                             command_id=job_id or str(uuid4()),
                             on_dispatch=lambda sent: (leaving or ensure_wanted)() if sent else None, **job)
    return response["result"]


async def collect(worker, job_id, session_id):
    """How the job ``worker`` runs for this one stands (``generation_jobs.collected``)."""
    response = await request(worker, "collect", job_id=job_id, session_id=session_id)
    if not isinstance(response.get("job"), dict):
        raise ValueError("That worker gave no answer about the job.")
    return response["job"]


def claim(command_id):
    # Durable at-most-once claim before provider submission. A crash or dropped
    # response leaves it claimed, not eligible to submit the paid request again.
    from app.db.base import get_db
    try:
        command_id = str(UUID(command_id))
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Invalid generation command id.") from None
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("INSERT INTO system_settings (key,value) VALUES (%s,%s) ON CONFLICT DO NOTHING RETURNING key",
                       ("network_generation_request:" + command_id, "submitted"))
        return cursor.fetchone() is not None


async def handle(body, from_device):
    from app.core import fal_credential, generation_jobs
    from app.core.config import settings
    from app.mcp.node_worker import NodeWorker
    from app.services.generation_sources import Sources
    from app.core.generation_resolver import KINDS

    started = time.monotonic()
    if type(body.get("version")) is not int or body["version"] != WIRE_VERSION:
        raise ValueError("Update that worker before using unified generation; generation protocol version 2 is required.")
    operation = body.get("operation")
    if operation in ("reserve", "record-overrun", "cap-refusal"):
        ctx = await run_sync(engine.load_context)
        if ctx and ctx.founder_device_id != ctx.device_id:
            raise ValueError("Generation budget requests must go to the network founder.")
        if operation == "record-overrun":
            await record_overrun(body.get("amount"))
            return {"version": WIRE_VERSION, "recorded": True}
        if operation == "cap-refusal":
            return {"version": WIRE_VERSION, "text": await cap_refusal(body.get("estimate"))}
        return {"version": WIRE_VERSION, "reserved": await reserve(body.get("amount"))}
    if operation == "collect":
        return {"version": WIRE_VERSION,
                "job": await generation_jobs.collected(str(body.get("job_id")), body.get("session_id"), from_device)}
    kind = body.get("kind")
    if kind not in KINDS:
        raise ValueError("Unknown generation kind.")
    context = RunContext(session_id=body.get("session_id"), owner=True, chat_mode=body.get("chat_mode") is True)
    worker = NodeWorker(str(settings.effective_tools_dir / "dist" / "worker.js"), env=dict.fromkeys(fal_credential.ENV_KEYS, ""),
                        cwd=str(settings.effective_workspace_dir))
    backend = Sources(worker, context, local_only=True, serve_peer=True)
    limit = body.get("limit", 15)
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError("Generation catalog limit must be between 1 and 50.")
    media_operation = body.get("media_operation")
    from app.core import generation_operations
    if media_operation is not None and (not isinstance(media_operation, str)
                                        or media_operation not in generation_operations.OPERATIONS):
        raise ValueError("Unknown generation operation.")
    page = body.get("page")
    if operation == "catalog" and isinstance(page, dict):
        offset, size = page.get("offset", 0), page.get("limit", 20)
        if type(offset) is not int or type(size) is not int or offset < 0 or not 1 <= size <= 50:
            raise ValueError("Invalid generation catalog page.")
        served = await backend.fal_page(kind, operation=media_operation, query=body.get("query"),
                                        offset=offset, limit=size)
        found, total, details = served or ([], 0, {})
        # ``serves`` tells a worker without fal for this kind from an empty page.
        return {"version": WIRE_VERSION, "candidates": [asdict(c) for c in found], "media_operation": media_operation,
                "page": {"total": total, "offset": offset, "details": details, "serves": served is not None}}
    # prepare/execute price the one candidate fresh, so they skip listing rates.
    listing_prices = operation == "catalog" and body.get("listing_prices") is not False
    candidates = await backend.local_catalog(kind, source=body.get("source"), model=body.get("model"), query=body.get("query"),
                                             limit=limit, prompt=body.get("prompt"), operation=media_operation,
                                             listing_prices=listing_prices)
    if kind == "image":
        # The holding worker applies its own ChatGPT-plan image rule (#1796):
        # it never spends on a fal image its own generateImage would refuse.
        from app.core.provider import subscription_images as sub
        from app.core.generation_resolver import normalize_source
        if await run_sync(sub.plan_images_configured):
            if operation != "catalog" and normalize_source(body.get("source")) == "fal":
                raise ValueError(sub.fal_image_refusal())
            candidates = [c for c in candidates if c.source != "fal"]
    if operation == "catalog":
        return {"version": WIRE_VERSION, "candidates": [asdict(c) for c in candidates], "media_operation": media_operation}
    if operation not in ("prepare", "execute") or len(candidates) != 1:
        raise ValueError("No unique matching generation source/account and model on this worker.")
    candidate = candidates[0]
    if not candidate.available or candidate.source in ("chatgpt", "supergrok") and not candidate.verified:
        raise ValueError(candidate.reason or "Subscription combination is not verified.")
    options, prompt = body.get("options"), body.get("prompt")
    # Only a fal model may need no prompt; its schema decides in ``prepare``.
    if (not isinstance(options, dict) or not isinstance(prompt, str) or len(prompt) > 32000
            or not prompt.strip() and candidate.source != "fal"):
        raise ValueError("Invalid generation prompt or options.")
    try:
        candidate = await backend.prepare(candidate, options, prompt)
    except ValueError as exc:
        if operation != "prepare":
            raise
        # What is wrong with the request (a missing file, an option), for its caller.
        asked = getattr(exc, "candidate", None)
        return {"version": WIRE_VERSION, "invalid": str(exc),
                **({"candidate": asdict(asked), "request_version": generation_jobs.REQUEST_VERSION} if asked else {})}
    if operation == "prepare":
        return {"version": WIRE_VERSION, "candidate": asdict(candidate), "priced_by": candidate.priced_by,
                "request_version": generation_jobs.REQUEST_VERSION}
    if candidate.source == "fal":
        # Before anything is claimed or reserved, in words that reach the chat.
        refusal = None
        if not body.get("priced_by"):
            refusal = "Update AI Shuffle on the worker this chat runs on to run fal.ai models here. Nothing was submitted."
        elif body["priced_by"] != candidate.priced_by:
            refusal = OTHER_ACCOUNT_MESSAGE
        else:
            try:
                await backend.submission_key(candidate)  # the account that just priced it, still in use
            except ValueError as exc:
                refusal = str(exc)
        if refusal:
            return {"version": WIRE_VERSION, "result": {"success": False, "error": refusal}}
    if price_total(candidate.price) is None or not same_price(candidate.price, body.get("price")):
        raise ValueError("The generation price changed or is unavailable. Request a new quote before submitting.")
    if not await run_sync(claim, body.get("command_id")):
        raise ValueError("This generation command was already submitted; its outcome may be unknown. No retry was made.")
    if not await reserve(price_total(candidate.price)):
        return {"version": WIRE_VERSION, "result": {"success": False, "error": await cap_refusal(price_total(candidate.price))}}
    if candidate.source == "fal":
        # The job outlives this request, so it closes the Node process itself.
        backend.peer_job = {"job_id": str(UUID(body["command_id"])), "requested_by": from_device, "close_node": True,
                            "until": started + (0 if body.get("detach") is True else EXECUTE_ANSWER_SECONDS)}
        output = await backend.execute_local(candidate, prompt, context)
        if output.get("status") == "submitted" and body.get("detach") is not True:
            output["error"] = generation_jobs.message_without_collect(output["job"])
        elif output.get("success"):  # stored here under that ID: collected by it, however fast it was
            output["job"] = {"job_id": backend.peer_job["job_id"]}
        return {"version": WIRE_VERSION, "result": output}
    try:
        output = await backend.execute_local(candidate, prompt, context)
    finally:
        await worker.shutdown()
    return {"version": WIRE_VERSION, "result": output}
