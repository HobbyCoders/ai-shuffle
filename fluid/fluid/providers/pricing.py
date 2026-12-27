"""Cross-provider model pricing — the last fallback under every cost estimate.

Each provider client may expose its own ``estimate_cost`` (see
``fluid/providers/base.py``); Anthropic and the OpenAI Responses dialect ship
sourced tables, and OpenRouter prices from rates the embedder injects. That
left every other lane at ``cost_usd = None``: a Grok id on the
``openai_responses`` dialect matches no ``gpt-``/``o``-prefix row, a GLM id on
OpenRouter has no injected rate, and the host stores 0.0 for a missing cost —
so a whole session's spend reads as free.

This module is the seam under all of them:

* **A table you can edit.** ``PRICES`` maps a lowercased model-id prefix to a
  :class:`ModelPrice` of per-MTok USD rates. Rows whose price is not sourced
  carry ``None`` rates and a ``source`` note saying so — a known model with an
  unknown price yields no cost rather than a fabricated one. **Never guess a
  rate.** A wrong number is worse than no number: no number is visibly missing,
  a wrong one is silently believed.
* **Provider-prefixed ids resolve.** ``z-ai/glm-5.3-flash``,
  ``anthropic/claude-opus-5`` and ``openai/gpt-5.6-sol`` normalize to their
  bare ids before lookup, so an OpenRouter slug prices like the direct one.
* **Live prices come before the tables.** The host can hand over the vendors'
  current list prices (:func:`set_live_prices`), so a model released after
  this build has a price, and a changed price is used, without a code change.
  They match a model id exactly; the tables below are the fallback.
* **The host wins.** An app with its own model catalog passes a
  :data:`PricingResolver` (``NativeLoop(pricing=...)``); it is consulted first
  and its rates are used verbatim.
* **Nothing here raises.** Every entry point swallows its own errors and
  returns ``None``. A missing price is an accounting gap, never a failed turn.
* **An unpriced family match is logged.** An id that only matches a
  family-wide unpriced row (``gpt-6.2-luna`` under ``gpt-6``) logs one warning
  per id, so a new model in a known family is not silently recorded as free.
* **Subscriptions are priced too.** A call on a ChatGPT/Codex (or other
  subscription) login gets the same API-price estimate as an API-key call;
  the host marks the row ``billing = "subscription"`` and shows the figure as
  what the usage would cost at API prices, not as money spent (see the app's
  ``usage_attribution``). A subscription call is never priced at 0 here.

Rates are USD per 1,000,000 tokens.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

__all__ = [
    "ModelPrice",
    "PricingResolver",
    "PRICES",
    "LIVE_VENDORS",
    "set_live_prices",
    "live_price",
    "normalize_model_id",
    "resolve_price",
    "estimate_cost",
]


@dataclass(frozen=True, kw_only=True)
class ModelPrice:
    """Per-MTok USD rates for one model. ``None`` means "not sourced".

    ``cached_input`` falls back to ``input`` when unset (the conservative
    reading: an unpriced cache read bills at the full input rate, because
    unpriced does not mean free). ``cache_write`` does the same.

    ``reasoning`` is for providers that bill reasoning tokens on their own
    line. It is left ``None`` on every row here on purpose: fluid's normalized
    usage folds ``reasoning_tokens`` into ``output_tokens`` (see
    ``openai_responses/serialize.py``), so pricing them again would
    double-count. Set it only alongside a usage shape that reports reasoning
    separately.
    """

    input: float | None = None
    cached_input: float | None = None
    cache_write: float | None = None
    output: float | None = None
    reasoning: float | None = None
    # Where the numbers came from, or why there are none. Kept on the row so
    # the table stays auditable when someone refreshes it.
    source: str = ""
    # Some models bill the whole call at higher rates once its prompt (input
    # plus cache reads and writes) is over this many tokens.
    long_over: int | None = None
    long: ModelPrice | None = None

    def for_prompt(self, tokens: float) -> ModelPrice:
        """The rates a call with this many prompt tokens bills at."""
        if self.long is not None and self.long_over is not None and tokens > self.long_over:
            return self.long
        return self

    @property
    def priced(self) -> bool:
        """True when this row can produce a cost at all."""
        return self.input is not None or self.output is not None

    @classmethod
    def coerce(cls, value: Any) -> ModelPrice | None:
        """Accept a ``ModelPrice`` or a plain mapping of the same field names.

        Hosts keep prices in their own catalog shape; taking a mapping means
        they need not import this dataclass to answer.
        """
        if isinstance(value, ModelPrice):
            return value
        if not isinstance(value, Mapping):
            return None
        fields = {
            "input": None, "cached_input": None, "cache_write": None,
            "output": None, "reasoning": None,
        }
        for key in fields:
            raw = value.get(key)
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                fields[key] = float(raw)
        source = value.get("source")
        return cls(**fields, source=source if isinstance(source, str) else "host")


# A host hook: given a model id (as the engine knows it), return rates for it
# or None to defer to fluid's own table.
PricingResolver = Callable[[str], "ModelPrice | Mapping[str, Any] | None"]


# Vendor prefixes an aggregator prepends to an otherwise-standard model id.
# Stripped before lookup so one row prices both the direct and the routed id.
_VENDOR_PREFIXES = (
    "anthropic/",
    "openai/",
    "x-ai/",
    "xai/",
    "z-ai/",
    "zai/",
    "google/",
    "meta-llama/",
    "mistralai/",
    "deepseek/",
    "qwen/",
    "moonshotai/",
    "groq/",
    "openrouter/",
)


def normalize_model_id(model: str | None) -> str:
    """Lowercase the id and drop an aggregator's vendor prefix and variant tag.

    ``"Z-AI/glm-5.3-flash:nitro"`` → ``"glm-5.3-flash"``. The rest of the id is
    left alone: Anthropic's ``[1m]`` long-context suffix and OpenAI's dated
    ids are load-bearing in their own tables.
    """
    lowered = (model or "").strip().lower()
    for prefix in _VENDOR_PREFIXES:
        if lowered.startswith(prefix):
            lowered = lowered[len(prefix) :]
            break
    # OpenRouter routing variants (":free", ":nitro", ":floor") price the same
    # model; the tag is a routing preference, not a different model.
    head, _, _ = lowered.partition(":")
    return head


# Longest-prefix-first, matched against the normalized id with ``startswith``.
# Order matters: specific families must precede family-wide fallbacks.
#
# Rows exist here only for models NO provider table already covers — Claude ids
# resolve through ``fluid.providers.anthropic.pricing`` and GPT/o-series ids
# through ``fluid.providers.openai_responses.pricing``, both of which carry
# dated, sourced numbers. Adding a duplicate row here would fork them.
# Sourced 2026-09-04 from the vendors' own pricing pages. Every rate is the
# SHORT-CONTEXT tier: xAI and OpenAI bill the whole request at roughly double
# once the prompt reaches their long-context threshold (200k tokens at xAI,
# the "long context" band at OpenAI), and ``ModelPrice`` carries one tier —
# so a very long prompt is under-estimated here, never over-estimated. The
# ``source`` note says so on each row.
_XAI = "docs.x.ai/docs/models, 2026-09-04; short-context tier (<200k prompt)"
_ZAI = "docs.z.ai/guides/overview/pricing, 2026-09-04"
_ZAI_5_3 = "docs.z.ai/guides/overview/pricing, 2026-12-26"
# The gpt-6 rows (astra, sol, luna) as the pricing page read on this date.
_OPENAI_6_LUNA = "developers.openai.com/api/docs/pricing, 2026-09-23; short-context tier"
# gpt-6.1-sol (Standard table, short context, <=272K input).
_OPENAI_6_1 = "developers.openai.com/api/docs/pricing, 2026-10-16; Standard, short-context tier"
# gpt-6.2-astra and gpt-6.2-sol (Standard table, short context, <=272K input,
# 30-minute cache write). The page lists no gpt-6.2-luna or gpt-6.2-terra, so
# those stay on the unpriced "gpt-6" row and keep warning.
_OPENAI_6_2 = "developers.openai.com/api/docs/pricing, 2026-11-23; Standard, short-context tier"
# gpt-6.3-astra and gpt-6.1-terra (same table and columns).
_OPENAI_6_3 = "developers.openai.com/api/docs/pricing, 2026-12-26; Standard, short-context tier"

PRICES: list[tuple[str, ModelPrice]] = [
    # ── xAI, reached through the openai_responses dialect ────────────────
    # Grok ids match no row in the OpenAI table, so they are priced here.
    # Families the page does not list (grok-4, grok-3) stay
    # recognized-but-unpriced.
    ("grok-4.6", ModelPrice(input=2.00, cached_input=0.50, output=6.00, source=_XAI)),
    ("grok-4.5", ModelPrice(input=2.00, cached_input=0.30, output=6.00, source=_XAI)),
    ("grok-4.3", ModelPrice(input=1.25, cached_input=0.20, output=2.50, source=_XAI)),
    ("grok-4.20", ModelPrice(input=1.25, cached_input=0.20, output=2.50, source=_XAI)),
    ("grok-build", ModelPrice(input=1.00, cached_input=0.20, output=2.00, source=_XAI)),
    ("grok-4", ModelPrice(source="xAI — rate not sourced; host must supply")),
    ("grok-3", ModelPrice(source="xAI — rate not sourced; host must supply")),
    ("grok", ModelPrice(source="xAI — rate not sourced; host must supply")),
    # ── Z.AI / GLM (direct or through OpenRouter) ─────────────────────────
    # Longest prefix first: "glm-5.3-flash" must precede "glm-5.3", and the
    # "-flashx"/"-airx" variants their plain siblings.
    ("glm-5.3-flashx", ModelPrice(input=0.37, cached_input=0.075, output=1.25, source=_ZAI_5_3)),
    ("glm-5.3-flash", ModelPrice(input=0.15, cached_input=0.03, output=0.50, source=_ZAI_5_3)),
    ("glm-5.3", ModelPrice(input=1.40, cached_input=0.26, output=4.40, source=_ZAI)),
    ("glm-5.2", ModelPrice(input=1.40, cached_input=0.26, output=4.40, source=_ZAI)),
    ("glm-5.1", ModelPrice(input=1.40, cached_input=0.26, output=4.40, source=_ZAI)),
    ("glm-5", ModelPrice(input=1.00, cached_input=0.20, output=3.20, source=_ZAI)),
    ("glm-4.7-flashx", ModelPrice(input=0.07, cached_input=0.01, output=0.40, source=_ZAI)),
    ("glm-4.7-flash", ModelPrice(input=0.0, cached_input=0.0, output=0.0, source=_ZAI + "; free")),
    ("glm-4.7", ModelPrice(input=0.60, cached_input=0.11, output=2.20, source=_ZAI)),
    ("glm-4.6", ModelPrice(input=0.60, cached_input=0.11, output=2.20, source=_ZAI)),
    ("glm-4.5-airx", ModelPrice(input=1.10, cached_input=0.22, output=4.50, source=_ZAI)),
    ("glm-4.5-air", ModelPrice(input=0.20, cached_input=0.03, output=1.10, source=_ZAI)),
    ("glm-4.5-flash", ModelPrice(input=0.0, cached_input=0.0, output=0.0, source=_ZAI + "; free")),
    ("glm-4.5-x", ModelPrice(input=2.20, cached_input=0.45, output=8.90, source=_ZAI)),
    ("glm-4.5", ModelPrice(input=0.60, cached_input=0.11, output=2.20, source=_ZAI)),
    ("glm", ModelPrice(source="Z.AI — rate not sourced; host must supply")),
    # ── OpenAI ids newer than the openai_responses table ─────────────────
    # cache_write is listed explicitly: without it, writes would bill at the
    # input rate instead of the listed cache-write rate.
    (
        "gpt-6-astra",
        ModelPrice(
            input=10.00, cached_input=1.00, cache_write=12.50, output=50.00,
            source=_OPENAI_6_LUNA,
        ),
    ),
    (
        "gpt-6-sol",
        ModelPrice(
            input=2.00, cached_input=0.20, cache_write=2.50, output=10.00,
            source=_OPENAI_6_LUNA,
        ),
    ),
    # Without this row gpt-6.1-sol fell through to the unpriced "gpt-6" row
    # below and every call recorded no cost (#106). Its cached-input rate is
    # half of gpt-6-sol's.
    (
        "gpt-6.1-sol",
        ModelPrice(
            input=2.00, cached_input=0.10, cache_write=2.50, output=10.00,
            source=_OPENAI_6_1,
        ),
    ),
    (
        "gpt-6.1-terra",
        ModelPrice(
            input=1.00, cached_input=0.05, cache_write=1.25, output=5.00,
            source=_OPENAI_6_3,
        ),
    ),
    (
        "gpt-6.3-astra",
        ModelPrice(
            input=8.00, cached_input=0.40, cache_write=10.00, output=40.00,
            source=_OPENAI_6_3,
        ),
    ),
    # Without these rows every gpt-6.2-astra and gpt-6.2-sol call fell through
    # to the unpriced "gpt-6" row and recorded no cost. The astra prefix also
    # covers gpt-6.2-astra-law, which the page lists at the same rates.
    (
        "gpt-6.2-astra",
        ModelPrice(
            input=8.00, cached_input=0.40, cache_write=10.00, output=40.00,
            source=_OPENAI_6_2,
        ),
    ),
    (
        "gpt-6.2-sol",
        ModelPrice(
            input=2.00, cached_input=0.10, cache_write=2.50, output=10.00,
            source=_OPENAI_6_2,
        ),
    ),
    # Without this row luna would fall through to the unpriced "gpt-6" row
    # below and record no cost.
    (
        "gpt-6-luna",
        ModelPrice(
            input=0.10, cached_input=0.01, cache_write=0.125, output=0.50,
            source=_OPENAI_6_LUNA,
        ),
    ),
    (
        "gpt-6",
        ModelPrice(source="OpenAI — rate not sourced; host must supply"),
    ),
]


# Vendor ids of the live price list (models.dev's own names).
LIVE_VENDORS = ("openai", "anthropic", "xai", "zai", "google", "minimax", "moonshotai", "opencode")
# Vendor → lowercased model id → price. Replaced whole, never edited.
_live: dict[str, dict[str, ModelPrice]] = {}
_DATED = re.compile(r"-(\d{4}-\d{2}-\d{2}|\d{8})$")
# The id prefix of each vendor whose list price an id can have here. The other
# live vendors are gateways and plans, priced only by ``compatible_cost``.
_DIRECT_VENDORS = {
    "openai": "openai", "anthropic": "anthropic", "x-ai": "xai", "xai": "xai",
    "z-ai": "zai", "zai": "zai", "google": "google",
}


def set_live_prices(prices: Mapping[str, Mapping[str, Mapping[str, Any]]], *, source: str) -> None:
    """Use these list prices before the built-in tables, replacing earlier ones.

    ``{vendor: {model id: rates}}`` with the rate fields of :class:`ModelPrice`
    and optionally ``long_over`` and ``long`` (the rates above that prompt
    size). Raises when the shape is wrong, leaving the earlier prices in use.
    """
    global _live
    fields = ("input", "cached_input", "cache_write", "output")
    live: dict[str, dict[str, ModelPrice]] = {}
    for vendor, models in prices.items():
        rows = live[vendor] = {}
        for model, raw in models.items():
            rates = {f: float(raw[f]) for f in fields if f in raw}
            if "long" in raw:
                tier = {f: float(raw["long"][f]) for f in fields if f in raw["long"]}
                rows[model.lower()] = ModelPrice(
                    **rates, source=source, long_over=int(raw["long_over"]),
                    long=ModelPrice(**tier, source=source),
                )
            else:
                rows[model.lower()] = ModelPrice(**rates, source=source)
    _live = live


def live_price(vendor: str, model: str | None) -> ModelPrice | None:
    """The vendor's current list price for exactly this model, or None.

    A dated snapshot (``gpt-6-sol-2026-09-22``) has its model's price unless
    it is listed itself, and Claude's ``[1m]`` window tag is not part of the
    id. No family matching: a guess belongs in no list.
    """
    rows = _live.get(vendor)
    if not rows:
        return None
    normalized = normalize_model_id(model).removesuffix("[1m]")
    return rows.get(normalized) or rows.get(_DATED.sub("", normalized))


def _possible_vendors(model: str | None) -> set[str]:
    """The direct vendor this id names, or all of them for a bare id."""
    head, slash, _ = (model or "").strip().lower().partition("/")
    return {_DIRECT_VENDORS.get(head, "")} if slash else set(_DIRECT_VENDORS.values())


def _live_vendor(model: str | None) -> str | None:
    """The vendor whose live list has this id: the one it names, or for a bare
    id the only one listing it. Needs no family, so a new one has a price."""
    found = [vendor for vendor in _possible_vendors(model) if live_price(vendor, model) is not None]
    return found[0] if len(found) == 1 else None


def _table_row(normalized: str) -> tuple[str, ModelPrice] | None:
    for prefix, price in PRICES:
        if normalized.startswith(prefix):
            return prefix, price
    return None


def _table_price(model: str) -> ModelPrice | None:
    vendor = _live_vendor(model)
    # Claude and Gemini ids are priced in their own modules, which know
    # cache-write lifetimes and scheduled price changes (``_delegated_cost``).
    if vendor is not None and vendor not in ("anthropic", "google"):
        return live_price(vendor, model)
    row = _table_row(normalize_model_id(model))
    return row[1] if row else None


# Ids already warned about, so a busy session logs one line per model, not one
# per call. Bounded: past the cap nothing more is recorded or warned.
_WARNED_UNPRICED: set[str] = set()
_WARNED_UNPRICED_MAX = 256


def _warn_unpriced_family(normalized: str) -> None:
    row = _table_row(normalized)
    if row is None or row[1].priced or normalized in _WARNED_UNPRICED:
        return
    if len(_WARNED_UNPRICED) >= _WARNED_UNPRICED_MAX:
        return
    _WARNED_UNPRICED.add(normalized)
    log.warning(
        "No sourced price for model %r: it only matches the unpriced %r family row "
        "(%s), so its calls record no cost until the live price list has it. Or add a "
        "row to fluid/providers/pricing.py.",
        normalized, row[0], row[1].source,
    )


def resolve_price(
    model: str, *, resolver: PricingResolver | None = None
) -> ModelPrice | None:
    """Rates for ``model``: the host resolver, live prices, then fluid's own table.

    Returns ``None`` when neither knows the id, and an *unpriced* row (all
    rates ``None``) when the model is recognized but its price is not sourced
    — the caller can tell "unknown model" from "known, unpriced".
    """
    if resolver is not None:
        try:
            price = ModelPrice.coerce(resolver(model))
        except Exception:  # noqa: BLE001 — a host hook never fails a turn
            log.debug("host pricing resolver failed for %s", model, exc_info=True)
            price = None
        if price is not None and price.priced:
            return price
    return _table_price(model)


# Vendor-scoped prices: never price an OpenCode Claude id as direct Anthropic.
# All sources read 2026-11-05. Plan clients never call this table: an allowance
# is not cash spend. The app also attributes their usage as subscription.
_MINIMAX = "https://platform.minimax.io/docs/pricing/overview; 2026-11-05; standard tier"
_KIMI = "https://platform.kimi.ai/docs/pricing/chat; 2026-11-12; 5-minute cache writes"
# Kimi K3 1-hour cache writes bill twice the input rate (same source).
_KIMI_1H_WRITE = 2.0
_COMPATIBLE_VENDORS = {"minimax": "minimax", "kimi": "moonshotai", "opencode": "opencode"}
COMPATIBLE_PRICES = {
    "minimax": {
        "minimax-m3.1-flash": ModelPrice(input=0.15, cached_input=0.015, output=0.60, source=_MINIMAX),
        "minimax-m3": ModelPrice(input=0.30, cached_input=0.06, output=1.20, source=_MINIMAX + "; <=512K"),
    },
    # Moonshot's pay-as-you-go API only: Kimi Code plan models have no list
    # price. ``cache_write`` is the default 5-minute TTL; a 1-hour write
    # bills twice the input rate (see ``_KIMI_1H_WRITE``).
    "kimi": {
        "kimi-k3.1-pro": ModelPrice(input=2.00, cached_input=0.20, cache_write=2.00, output=10.00, source=_KIMI),
        "kimi-k3.1-pro-highspeed": ModelPrice(input=4.00, cached_input=0.20, cache_write=4.00, output=20.00,
                                              source=_KIMI),
        "kimi-k3": ModelPrice(input=3.00, cached_input=0.30, cache_write=3.00, output=15.00, source=_KIMI),
    },
    # Console's cash price table, NOT Go's similarly dollar-denominated allowance.
    "opencode": {
        "minimax-m3": ModelPrice(input=0.30, cached_input=0.06, output=1.20,
                                 source="https://opencode.ai/docs/zen/; 2026-11-05; Console cash"),
        "glm-5.3-flash": ModelPrice(input=0.15, cached_input=0.03, output=0.50,
                                    source="https://opencode.ai/docs/zen/; 2026-11-05; Console cash"),
        "glm-5.3": ModelPrice(input=1.40, cached_input=0.26, output=4.40,
                              source="https://opencode.ai/docs/zen/; 2026-11-05; Console cash"),
        "kimi-k3": ModelPrice(input=3.00, cached_input=0.30, cache_write=3.00, output=15.00,
                              source="https://opencode.ai/docs/zen/; 2026-11-05; Console cash"),
        "claude-sonnet-5-5": ModelPrice(input=2.00, cached_input=0.20, cache_write=2.50, output=10.00,
                                        source="https://opencode.ai/docs/zen/; 2026-11-05; Console cash"),
        "claude-opus-5-5": ModelPrice(input=4.00, cached_input=0.20, cache_write=5.00, output=20.00,
                                      source="https://opencode.ai/docs/zen/; 2026-11-05; Console cash"),
    },
}


def compatible_cost(provider: str, model: str, usage: Mapping[str, Any]) -> float | None:
    live = live_price(_COMPATIBLE_VENDORS.get(provider, ""), model)
    price = live or COMPATIBLE_PRICES.get(provider, {}).get(model.lower())
    if live is not None:
        pass  # carries its own long-context rates
    elif provider == "minimax" and model.lower() == "minimax-m3":
        prompt = sum(usage.get(k, 0) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        if prompt > 512_000:
            price = ModelPrice(input=0.60, cached_input=0.12, output=2.40, source=_MINIMAX + "; >512K")
    elif provider == "opencode" and model.lower() in ("gpt-6.1-sol", "gpt-6-luna", "grok-4.7"):
        prompt = sum(usage.get(k, 0) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        if model.lower() == "grok-4.7":
            rates = (4.00, 1.00, None, 12.00) if prompt > 200_000 else (2.00, 0.50, None, 6.00)
        elif model.lower() == "gpt-6.1-sol":
            rates = (4.00, 0.20, 5.00, 15.00) if prompt > 272_000 else (2.00, 0.10, 2.50, 10.00)
        else:
            rates = (0.20, 0.02, 0.25, 0.75) if prompt > 272_000 else (0.10, 0.01, 0.125, 0.50)
        price = ModelPrice(input=rates[0], cached_input=rates[1], cache_write=rates[2], output=rates[3],
                           source="https://opencode.ai/docs/zen/; 2026-11-05; Console cash; context tier")
    if price is not None:
        # One tier for the charge and the 1-hour difference below.
        price = price.for_prompt(sum(
            usage.get(k, 0) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")))
    cost = _cost_from_price(price, usage) if price is not None else None
    if cost is not None and provider == "kimi" and price is not None and price.input is not None:
        # The 1-hour share of the writes, already billed once at the 5-minute
        # rate above, adds the difference.
        from fluid.providers.anthropic.serialize import CACHE_WRITE_1H_KEY

        tokens_1h = usage.get(CACHE_WRITE_1H_KEY, 0) or 0
        if isinstance(tokens_1h, int) and not isinstance(tokens_1h, bool) and tokens_1h > 0:
            # A share kept from message_start never exceeds the final total.
            tokens_1h = min(tokens_1h, usage.get("cache_creation_input_tokens", 0) or 0)
            write_rate = price.cache_write if price.cache_write is not None else price.input
            cost += tokens_1h * (price.input * _KIMI_1H_WRITE - write_rate) / 1_000_000
    return cost


def _cost_from_price(price: ModelPrice, usage: Mapping[str, Any]) -> float | None:
    def count(key: str) -> float:
        value = usage.get(key, 0) or 0
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 0.0
        return float(value)

    price = price.for_prompt(
        count("input_tokens") + count("cache_read_input_tokens") + count("cache_creation_input_tokens")
    )
    if not price.priced:
        return None
    input_rate = price.input or 0.0
    # Unpriced cache tiers bill at the plain input rate, not free.
    cached_rate = price.cached_input if price.cached_input is not None else input_rate
    write_rate = price.cache_write if price.cache_write is not None else input_rate
    output_rate = price.output or 0.0
    total = (
        count("input_tokens") * input_rate
        + count("cache_read_input_tokens") * cached_rate
        + count("cache_creation_input_tokens") * write_rate
        + count("output_tokens") * output_rate
    )
    if price.reasoning is not None:
        # Opt-in only — see ModelPrice.reasoning. Normalized usage folds
        # reasoning into output, so a row that sets this must know better.
        total += count("reasoning_tokens") * price.reasoning
    return total / 1_000_000


def _delegated_cost(model: str, usage: Mapping[str, Any]) -> float | None:
    """Price Claude, Gemini and GPT/o-series ids by their own modules' rules.

    An id whose live vendor is not certain has only its built-in price."""
    normalized = normalize_model_id(model)
    vendor = _live_vendor(model)
    if normalized.startswith("claude") or vendor == "anthropic":
        from fluid.providers.anthropic.pricing import list_cost

        return list_cost(normalized, dict(usage), live=vendor == "anthropic")
    if "google" in _possible_vendors(model):
        from fluid.providers.gemini import pricing as gemini

        if vendor == "google" or normalized in gemini.PRICES:
            return gemini.estimate_cost(normalized, usage)
    if normalized.startswith(("gpt-", "o1", "o3", "o4", "codex-")):
        from fluid.providers.openai_responses.pricing import (
            estimate_cost as openai_cost,
        )

        return openai_cost(normalized, dict(usage), live=vendor == "openai")
    return None


def estimate_cost(
    model: str,
    usage: Mapping[str, Any],
    *,
    resolver: PricingResolver | None = None,
) -> float | None:
    """Estimated USD cost of one model call, or ``None`` when unpriceable.

    Order: the host resolver, then this module's table, then the sourced
    per-provider tables (Claude and GPT/o-series ids price there even when
    they arrive vendor-prefixed from an aggregator). Never raises.
    """
    try:
        price = resolve_price(model, resolver=resolver)
        if price is not None:
            cost = _cost_from_price(price, usage)
            if cost is not None:
                return cost
        normalized = normalize_model_id(model)
        cost = _delegated_cost(model, usage)
        if cost is None:
            _warn_unpriced_family(normalized)
        return cost
    except Exception:  # noqa: BLE001 — accounting never fails a turn
        log.debug("cost estimate failed for %s", model, exc_info=True)
        return None
