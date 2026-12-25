"""fal.ai rates and the prices built from them.

A run is priced by :func:`quote`: fal's own estimate of the exact request
where the model supports one, else its listed rate (``unit_price`` per
``unit``) times the quantity the options declare. The listed rate of a model
fal can estimate is only its base rate (resolution, sound and the like cost
more), so it never stands in for a missing estimate.

fal rate-limits callers hard, so rates are fetched in batches and cached; a
catalog page costs one request, not one per model. A price is either an
estimate with a conservative total or ``status: "unknown"`` with a
machine-readable ``reason`` (``REASONS``), a short ``detail`` and, when known,
the raw ``rate`` and the ``typical`` past cost of one run. Unknown is never zero.
"""
from __future__ import annotations

import asyncio
import hashlib
import re
import time
from decimal import Decimal, InvalidOperation

import httpx

from app.core.generation_resolver import UNKNOWN_PRICE
from app.services.fal_schema import (
    SAMPLE_MEDIA, FalRequestFailed, PricingUnknown, _TOKEN_MARGIN, file_kind, names_local_file, takes_file,
    retry_after as _retry_after,
)

PRICING_URL = "https://api.fal.ai/v1/models/pricing"
ESTIMATE_URL = "https://api.fal.ai/v1/models/pricing/estimate"
BATCH = 50
ESTIMATE_BATCH = 20
FOUND_TTL = 6 * 3600
MISSING_TTL = 3600
# A 429 is retried after each of these pauses (4 attempts in all).
RETRY_DELAYS = (0.5, 1.0, 2.0)
# The most one fresh (admission or save-time) read may take: every retry
# pause plus four replies. Past it the read fails; it never uses the cache.
FRESH_READ_SECONDS = 20

REASONS = {
    "no_pricing_row": "fal lists no price for this model.",
    "pricing_request_failed": "fal's price list could not be read right now.",
    "schema_unavailable": "The model's declared options are unavailable.",
    "unsupported_unit": "fal prices this model in a unit that is not supported yet.",
    "billed_by_usage": "fal bills this model by what each run uses, which is not known in advance.",
    "depends_on_input": "The cost depends on the input media.",
    "needs_option": "An option the price depends on is not declared.",
    "length_not_declared": "The model sets its own length without a declared limit.",
    "needs_prompt": "Priced by text length; the prompt is needed for a price.",
    "rate_not_listed": "fal lists no rate for the chosen options.",
    "invalid_options": "The options do not match the model.",
    "not_quoted": "Pick this model to price its options.",
}


class PricingRequestFailed(FalRequestFailed):
    pass


def unknown(reason: str, detail: str | None = None, row: dict | None = None) -> dict:
    price = {**UNKNOWN_PRICE, "reason": reason, "detail": detail or REASONS.get(reason, "")}
    rate = rate_of(row)
    if rate:
        price["rate"] = rate
    return price


def rate_of(row: dict | None) -> dict | None:
    """fal's usable rate. $0 is not one: it would admit a run that reserves nothing."""
    if not isinstance(row, dict) or row.get("currency") != "USD" or not isinstance(row.get("unit"), str):
        return None
    try:
        amount = Decimal(str(row["unit_price"]))
    except (KeyError, InvalidOperation, ValueError):
        return None
    if not amount.is_finite() or amount <= 0:
        return None
    return {"amount": str(amount), "unit": row["unit"].strip()}


def price_from_row(row: dict | None, schema, options: dict | None, prompt: str | None) -> dict:
    """The price for ``options`` (merged over the schema's declared defaults)."""
    if row is None:
        return unknown("no_pricing_row")
    rate = rate_of(row)
    if rate is None:
        return unknown("no_pricing_row", "fal lists no usable USD rate for this model.")
    if schema is None:
        return unknown("schema_unavailable", row=row)
    defaults = schema.defaults()
    try:
        # Discovery and execution resolve exactly the same defaults. Partial
        # validation permits models with required per-call media.
        values = schema.validate_options({**defaults, **(options or {})}, "", partial=True)
    except ValueError:
        return unknown("invalid_options", row=row)
    notes: list[str] = []
    try:
        quantity, count = schema.pricing_quantity(row["unit"], values, prompt, notes)
    except PricingUnknown as exc:
        return unknown(exc.reason, str(exc), row)
    except (ValueError, ArithmeticError, TypeError):
        return unknown("invalid_options", row=row)
    amount = Decimal(rate["amount"]) * quantity
    price = {"currency": "USD", "unit": "item", "amount": str(amount), "total": str(amount * count), "status": "estimated"}
    if notes:
        price["basis"] = "; ".join(dict.fromkeys(notes))
    return price


# Inline data, whatever its header holds; not text that starts with "Data: ".
_INLINE = re.compile(r"\s*data:(?!\s)[^,]*,", re.I)


def _public(value, name: str, is_file: bool | None = None):
    """``value`` with every file that is not on the web (the executor's own
    rule) replaced by a sample address: fal needs the shape of the request,
    never our paths or bytes."""
    if isinstance(value, dict):
        return {key: _public(item, str(key)) for key, item in value.items()}
    if isinstance(value, list):
        return [_public(item, name, is_file) for item in value]
    if not isinstance(value, str) or not value or value.lower().startswith(("https://", "http://")):
        return value
    if is_file or names_local_file(name, value, is_file) or _INLINE.match(value) and names_local_file(name, "/file", is_file):
        return SAMPLE_MEDIA
    # In any other field it may be text billed by its length, so its stand-in is as long.
    return SAMPLE_MEDIA.ljust(len(value), "x") if _INLINE.match(value) else value


def estimate_input(schema, options: dict, prompt: str | None) -> tuple[dict, set]:
    """The request as fal prices it, and the fields holding a sample file."""
    files = schema.files()
    body = {name: _public(value, name, None if files is None else name in files) for name, value in options.items()}
    sampled = {name for name, value in body.items() if value != options[name] or SAMPLE_MEDIA in str(value)}
    if prompt and (primary := schema.primary_text_field):
        # Text can be billed by its length, so a stand-in for inline data keeps it.
        body[primary] = "x" * len(prompt) if _INLINE.match(prompt) else _public(prompt, primary)
        if body[primary] != prompt:
            sampled.add(primary)
    return body, sampled


async def _post(body: dict, api_key: str | None, *, retry: bool) -> dict:
    # Prices after the account's discount; fal refuses this for past costs.
    params = {"expand": "account_pricing"} if "items" in body else {}
    async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
        for delay in (*RETRY_DELAYS, None) if retry else (None,):
            try:
                response = await client.post(ESTIMATE_URL, params=params, json=body,
                                             headers={"Authorization": "Key " + (api_key or "")})
            except httpx.HTTPError:
                raise PricingRequestFailed("fal pricing could not be reached.") from None
            if response.status_code != 429 or delay is None:
                break
            await asyncio.sleep(delay)
    if response.status_code == 429:
        raise PricingRequestFailed("fal pricing is rate limited for now.", _retry_after(response) or 30)
    if response.status_code != 200:
        raise PricingRequestFailed(f"fal pricing returned HTTP {response.status_code}.")
    try:
        reply = response.json()
    except ValueError:
        reply = None
    if not isinstance(reply, dict):
        raise PricingRequestFailed("fal pricing returned an unreadable reply.")
    return reply


async def estimate(items: list[tuple[str, dict]], api_key: str | None, *, retry: bool = False) -> list[dict]:
    """fal's price of each ``(endpoint, request)``, in order (at most 20).
    Free: nothing is run. Raises :class:`PricingRequestFailed`."""
    reply = await _post({"items": [{"endpoint_id": e, "input": body} for e, body in items]}, api_key, retry=retry)
    priced = reply.get("items")
    if not isinstance(priced, list) or len(priced) != len(items) or not all(isinstance(i, dict) for i in priced):
        raise PricingRequestFailed("fal pricing returned an unreadable reply.")
    return priced


async def typical_cost(endpoint_id: str, api_key: str | None) -> str | None:
    """What one run cost on average, or None where fal has no figure (it
    answers 0 then). The reply is rounded to cents, so ask for many runs."""
    calls = 10_000
    reply = await _post({"estimate_type": "historical_api_price",
                         "endpoints": {endpoint_id: {"call_quantity": calls}}}, api_key, retry=False)
    try:
        cost = Decimal(str(reply["total_cost"])) / calls
    except (KeyError, InvalidOperation):
        raise PricingRequestFailed("fal pricing returned an unreadable reply.") from None
    return f"{cost.normalize():f}" if reply.get("currency", "USD") == "USD" and cost.is_finite() and cost > 0 else None


NOT_SUPPORTED = "not_supported"
QUANTITY_UNAVAILABLE = "quantity_unavailable"


def shows_support(item: dict) -> bool | None:
    """Whether fal estimates requests to the model this reply is about. None
    when the reply does not say, like an outage. fal says "not supported"
    before it looks at the input, so a complaint about the input is a yes."""
    error = item.get("error") if isinstance(item.get("error"), dict) else {}
    if error.get("type") == "not_supported":
        return False
    if item.get("status") in ("complete", "partial") or error.get("type") in ("quantity_unavailable", "invalid_input"):
        return True
    return None


def read_estimate(item: dict, sampled: set, notes: list | None = None, *, strict: bool = True):
    """One estimate reply as a price, or NOT_SUPPORTED / QUANTITY_UNAVAILABLE.

    An input fal refuses raises ValueError naming the field and fal's reason,
    before anything is paid for (``strict`` off: an unknown price instead).
    A refusal that only concerns a sample file says nothing about the call.
    """
    error = item.get("error") if isinstance(item.get("error"), dict) else {}
    kind, notes = error.get("type"), list(notes or [])
    if item.get("status") == "complete":
        try:
            total = Decimal(str(item["cost_total"]))
        except (KeyError, InvalidOperation):
            total = Decimal(0)
        if not total.is_finite() or total <= 0:
            return unknown("pricing_request_failed", "fal returned no usable cost for this request.")
        if (item.get("per_request") or {}).get("confidence") != "exact":
            total *= _TOKEN_MARGIN
            notes.append("fal's own estimate, with a 15% margin")
        else:
            notes.append("fal's own estimate")
        text = f"{total.normalize():f}"
        # One figure for the whole request, however many items it makes.
        return {"currency": "USD", "unit": "run", "amount": text, "total": text, "status": "estimated",
                "basis": "; ".join(dict.fromkeys(notes))}
    if kind == "not_supported":
        return NOT_SUPPORTED
    if kind == "quantity_unavailable" or item.get("status") == "partial":
        return QUANTITY_UNAVAILABLE
    if kind == "invalid_input":
        for problem in error.get("errors") or []:
            loc = [str(part) for part in (problem.get("loc") or []) if part != "body"]
            if loc and loc[0] in sampled:
                continue
            text = f"fal.ai refuses {'.'.join(loc) or 'this request'}: {str(problem.get('msg') or 'invalid value')[:200].rstrip('.')}."
            if strict:
                raise ValueError(text)
            return unknown("invalid_options", text)
        return unknown("depends_on_input", "fal can price this only once it has the input file.")
    if kind == "endpoint_not_found":
        return unknown("no_pricing_row", "fal no longer offers this model.")
    return unknown("pricing_request_failed", "fal could not estimate this request right now.")


def _part_cost(item: dict) -> Decimal:
    """What fal could price of a request it could not price in full."""
    try:
        cost = Decimal(str(item.get("cost_total")))
    except InvalidOperation:
        return Decimal(0)
    return cost if item.get("status") != "complete" and cost.is_finite() and cost > 0 else Decimal(0)


def settle(price: dict | str, body: dict, *replies: dict) -> dict:
    """The price of a request to a model fal estimates, from every reply about
    it. ``price``: the last one as read. NOT_SUPPORTED or QUANTITY_UNAVAILABLE
    mean fal does not know how much the run will use, never the base rate. The
    most any reply could price is the least the run costs (``at_least``)."""
    if isinstance(price, str):
        by_media = any(value and isinstance(value, (str, list)) and takes_file(name) and file_kind(name) in ("video", "audio")
                       for name, value in body.items())
        price = unknown("depends_on_input" if by_media else "billed_by_usage")
    least = max(map(_part_cost, replies), default=Decimal(0))
    if not least or price["status"] != "unknown" and Decimal(price["total"]) >= least:
        return price
    text = f"{least.normalize():f}"
    if price.get("reason") != "pricing_request_failed":
        price = unknown("depends_on_input", f"fal can price only part of this run in advance: at least ${text}.")
    return {**price, "at_least": text}


async def quote(schema, options: dict, prompt: str | None, api_key: str | None, read_row, *,
                support=lambda: None, learn=lambda supported: None) -> dict:
    """The price of running exactly these ``options``. ``support()`` is
    whether fal is known to estimate this model by now: someone else may learn
    it while this quote waits for fal, so it is asked again after every wait and
    no answer of it is kept here. ``learn`` hears fal's answer at once, so it is
    kept whatever becomes of this quote.

    ``read_row`` reads fal's current rate row. It prices a run only where fal
    says it cannot estimate the model; otherwise it is only shown.
    """
    price, by_rate = NOT_SUPPORTED, support() is False
    if not by_rate:
        try:
            async with asyncio.timeout(FRESH_READ_SECONDS):
                notes: list[str] = []
                body, sampled = estimate_input(schema, options, prompt)
                replies = await estimate([(schema.endpoint_id, body)], api_key, retry=True)
                if (said := shows_support(replies[0])) is not None:
                    learn(said)
                by_rate = said is False
                price = read_estimate(replies[0], sampled)
                if price == QUANTITY_UNAVAILABLE and (largest := schema.largest_options(body, notes)):
                    replies += await estimate([(schema.endpoint_id, largest)], api_key, retry=True)
                    price = read_estimate(replies[1], sampled, notes, strict=False)
        except (PricingRequestFailed, TimeoutError) as exc:
            return unknown("pricing_request_failed", str(exc) or f"fal pricing did not answer within {FRESH_READ_SECONDS} s.")
        if not by_rate:
            price = settle(price, body, *replies)
            if price["status"] != "unknown" or price["reason"] in ("pricing_request_failed", "no_pricing_row"):
                return price
    try:
        row = await read_row()
    except PricingRequestFailed as exc:
        # Without the rate the owner cannot be asked about an unpriced run.
        return unknown("pricing_request_failed", str(exc)) if by_rate else price
    if by_rate:
        # Once fal has estimated a model, its base rate is known to be too low.
        if support() is not True:
            return price_from_row(row, schema, options, prompt)
        price = settle(price, options)
    if rate := rate_of(row):
        price["rate"] = rate
    return price


class FalRates:
    """Batched, cached fal rate rows keyed by the calling key (rates can be
    account-specific). A failed or malformed reply is never cached. The cache
    serves discovery only: admitting a run reads ``fresh`` so a raised rate
    is never reserved or confirmed at its old figure. Fresh reads neither
    use nor fill the cache; it is written only under its lock."""

    def __init__(self):
        self._cache: dict[tuple[str, str], tuple[float, dict | None]] = {}
        # fal allows about ten price reads a minute, then answers 429 with a
        # Retry-After of tens of seconds: until then a LISTING read fails at
        # once (its page keeps cached rates); a fresh read still asks fal.
        self._blocked: dict[str, float] = {}
        self._lock = asyncio.Lock()

    def forget(self, endpoint_ids) -> None:
        """Ask fal again for these on the next listing read."""
        ids = set(endpoint_ids)
        self._cache = {key: hit for key, hit in self._cache.items() if key[1] not in ids}

    @staticmethod
    def _scope(api_key: str | None) -> str:
        return hashlib.sha256((api_key or "").encode()).hexdigest()[:16]

    def clear(self):
        self._cache.clear()
        self._blocked.clear()

    def cached(self, endpoint_ids, api_key: str | None) -> dict[str, dict | None]:
        """The rows already known, without asking fal."""
        scope, now = self._scope(api_key), time.time()
        hits = {e: self._cache.get((scope, e)) for e in endpoint_ids}
        return {e: hit[1] for e, hit in hits.items() if hit and hit[0] > now}

    async def rows(self, endpoint_ids, api_key: str | None, *, fresh: bool = False) -> dict[str, dict | None]:
        """``{endpoint: row or None}``; None means fal lists no price.
        Raises :class:`PricingRequestFailed` when fal could not be read;
        with ``fresh`` that is never answered from the cache."""
        scope = self._scope(api_key)
        now = time.time()
        found: dict[str, dict | None] = {}
        wanted = []
        for endpoint in dict.fromkeys(e for e in endpoint_ids if isinstance(e, str) and e):
            cached = None if fresh else self._cache.get((scope, endpoint))
            if cached and cached[0] > now:
                found[endpoint] = cached[1]
            else:
                wanted.append(endpoint)
        if not wanted:
            return found
        if fresh:
            # One endpoint, bounded, and not queued behind a catalog page's
            # batches on the lock. It always asks fal: the listing rate-limit
            # window below never answers or shortens an admission read.
            try:
                async with asyncio.timeout(FRESH_READ_SECONDS):
                    return await self._fetch(wanted, api_key, scope, cache=False)
            except TimeoutError:
                raise PricingRequestFailed(f"fal pricing did not answer within {FRESH_READ_SECONDS} s.") from None
        self._raise_if_blocked(scope)
        async with self._lock:
            # A page queued behind one that hit fal's limit, or filled the
            # cache, sees that now rather than asking fal again.
            self._raise_if_blocked(scope)
            now, missing = time.time(), []
            for endpoint in wanted:
                cached = self._cache.get((scope, endpoint))
                if cached and cached[0] > now:
                    found[endpoint] = cached[1]
                else:
                    missing.append(endpoint)
            if not missing:
                return found
            return {**found, **await self._fetch(missing, api_key, scope, cache=True)}

    def _raise_if_blocked(self, scope: str) -> None:
        if (left := self._blocked.get(scope, 0) - time.monotonic()) > 0:
            # Listing only: callers keep the rows they already know (cached()).
            raise PricingRequestFailed("fal pricing is rate limited for now.", left)

    async def _fetch(self, wanted, api_key, scope, *, cache: bool) -> dict[str, dict | None]:
        """Read ``wanted`` from fal. Only listing reads (under the lock) write
        the cache; a fresh read never does, so it cannot race a listing."""
        found: dict[str, dict | None] = {}
        async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
            queue = [wanted[i:i + BATCH] for i in range(0, len(wanted), BATCH)]
            while queue:
                chunk = queue.pop(0)
                response = await self._get(client, chunk, api_key, listing=cache)
                if response.status_code == 404 and len(chunk) > 1:
                    # fal answers 404 for a whole batch naming one retired
                    # endpoint; split it so the rest still price.
                    half = len(chunk) // 2
                    queue[:0] = [chunk[:half], chunk[half:]]
                    continue
                if response.status_code == 404:
                    rows = {}
                elif response.status_code == 429:
                    if cache:
                        self._blocked[scope] = time.monotonic() + _retry_after(response)
                    raise PricingRequestFailed("fal pricing is rate limited for now.", _retry_after(response))
                elif response.status_code != 200:
                    raise PricingRequestFailed(f"fal pricing returned HTTP {response.status_code}.")
                else:
                    rows = self._parse(response)
                stamp = time.time()
                for endpoint in chunk:
                    row = rows.get(endpoint)
                    found[endpoint] = row
                    if cache and (row is None or rate_of(row) is not None):
                        # A listed row fal answered with no usable rate is
                        # read again next time, not remembered.
                        self._cache[(scope, endpoint)] = (stamp + (FOUND_TTL if row else MISSING_TTL), row)
        return found

    @staticmethod
    def _parse(response) -> dict[str, dict]:
        """A 200 reply must be ``{"prices": [row, ...]}``; anything else is a
        failed read (uncached), never "fal lists no price"."""
        try:
            prices = response.json().get("prices")
        except (ValueError, AttributeError):
            prices = None
        if not isinstance(prices, list) or not all(
                isinstance(r, dict) and isinstance(r.get("endpoint_id"), str) for r in prices):
            raise PricingRequestFailed("fal pricing returned an unreadable reply.")
        return {r["endpoint_id"]: r for r in prices}

    @staticmethod
    async def _get(client, chunk, api_key, *, listing: bool = False):
        """A 429 is retried after each RETRY_DELAYS pause. A listing read
        gives up at once when fal asks for a longer wait than that."""
        for delay in (*RETRY_DELAYS, None):
            try:
                response = await client.get(PRICING_URL, params=[("endpoint_id", e) for e in chunk],
                                            headers={"Authorization": "Key " + (api_key or "")})
            except httpx.HTTPError:
                raise PricingRequestFailed("fal pricing could not be reached.") from None
            if (response.status_code != 429 or delay is None
                    or (listing and _retry_after(response) > max(RETRY_DELAYS))):
                return response
            await asyncio.sleep(delay)
        return response


rates = FalRates()
