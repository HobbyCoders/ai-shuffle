"""Pins the pricing rows the fluid v2 review found wrong (caching-cost L9).

* gpt-6-luna fell through to the unpriced ``gpt-6`` row, so its calls
  recorded no cost and the host stored $0. gpt-6.1-sol did the same (#106),
  and so did gpt-6.2-astra and gpt-6.2-sol until Nov 2026.
* Claude Opus 5.5 matched the family-wide ``claude-opus`` row and priced at
  Opus 5's $5/$25 instead of its own $4/$20, with cache reads at $0.20.
* Every Anthropic cache write billed at the 5-minute 1.25x rate, including
  1-hour writes, which bill at 2x.
"""

import logging

import pytest

from fluid.providers import pricing as pricing_mod
from fluid.providers.anthropic import pricing as anthropic_pricing
from fluid.providers.anthropic.serialize import CACHE_WRITE_1H_KEY, sse_to_chunk
from fluid.providers.pricing import estimate_cost, resolve_price

_MTOK = 1_000_000


def _only(key: str) -> dict:
    return {key: _MTOK}


# ─── gpt-6-luna ──────────────────────────────────────────────────────────────


def test_gpt_6_luna_row_is_priced() -> None:
    price = resolve_price("gpt-6-luna")
    assert price is not None and price.priced
    assert (price.input, price.cached_input, price.cache_write, price.output) == (
        0.10, 0.01, 0.125, 0.50,
    )
    assert estimate_cost("gpt-6-luna", _only("input_tokens")) == pytest.approx(0.10)
    assert estimate_cost("gpt-6-luna", _only("cache_read_input_tokens")) == pytest.approx(0.01)
    assert estimate_cost("gpt-6-luna", _only("cache_creation_input_tokens")) == pytest.approx(0.125)
    assert estimate_cost("gpt-6-luna", _only("output_tokens")) == pytest.approx(0.50)


def test_the_luna_row_does_not_disturb_its_neighbours() -> None:
    assert estimate_cost("gpt-6-astra", _only("output_tokens")) == pytest.approx(50.00)
    # An unsourced gpt-6 id still reports no cost rather than luna's rate.
    assert estimate_cost("gpt-6-nova", _only("output_tokens")) is None


# ─── gpt-6.1-sol (#106) ──────────────────────────────────────────────────────


def test_gpt_6_1_sol_row_is_priced() -> None:
    price = resolve_price("gpt-6.1-sol")
    assert price is not None and price.priced
    assert (price.input, price.cached_input, price.cache_write, price.output) == (
        2.00, 0.10, 2.50, 10.00,
    )
    assert "2026-10-16" in price.source
    assert estimate_cost("gpt-6.1-sol", _only("input_tokens")) == pytest.approx(2.00)
    assert estimate_cost("gpt-6.1-sol", _only("cache_read_input_tokens")) == pytest.approx(0.10)
    assert estimate_cost("gpt-6.1-sol", _only("cache_creation_input_tokens")) == pytest.approx(2.50)
    assert estimate_cost("gpt-6.1-sol", _only("output_tokens")) == pytest.approx(10.00)
    assert estimate_cost("openai/gpt-6.1-sol", _only("output_tokens")) == pytest.approx(10.00)
    # Its own row, not gpt-6-sol's (whose cached input is $0.20).
    assert resolve_price("gpt-6.1-sol") is not resolve_price("gpt-6-sol")


def test_a_host_rate_silences_the_unpriced_family_warning(caplog, monkeypatch) -> None:
    monkeypatch.setattr(pricing_mod, "_WARNED_UNPRICED", set())
    with caplog.at_level(logging.WARNING, logger="fluid.providers.pricing"):
        cost = estimate_cost("gpt-6.2-luna", _only("output_tokens"), resolver=lambda m: {"output": 7.0})
    assert cost == pytest.approx(7.00)
    assert not [r for r in caplog.records if r.levelno == logging.WARNING]


@pytest.mark.parametrize(("model", "rates"), [
    # (input, cache read, 5-minute cache write, output), from the vendors'
    # pricing pages on 2026-12-26.
    ("gpt-6.3-astra", (8.00, 0.40, 10.00, 40.00)),
    ("gpt-6.1-terra", (1.00, 0.05, 1.25, 5.00)),
    ("claude-opus-5-6", (4.00, 0.20, 5.00, 20.00)),
    ("claude-sonnet-5-6", (2.00, 0.10, 2.50, 10.00)),
    ("claude-sonnet-5-5", (2.00, 0.10, 2.50, 10.00)),
    ("claude-sonnet-5", (2.00, 0.20, 2.50, 10.00)),
    ("claude-mythos-5-1", (10.00, 0.25, 12.50, 50.00)),
    ("glm-5.3-flash", (0.15, 0.03, 0.15, 0.50)),
    ("glm-5.3-flashx", (0.37, 0.075, 0.37, 1.25)),
])
def test_december_2026_list_prices(model: str, rates: tuple[float, ...]) -> None:
    keys = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
    assert [estimate_cost(model, _only(key)) for key in keys] == pytest.approx(list(rates))


# ─── gpt-6-astra cache writes and gpt-6-sol ─────────────────────────────────


def test_gpt_6_astra_cache_writes_bill_at_the_listed_write_rate() -> None:
    # The row had no cache_write, so writes billed at the $10 input rate.
    assert estimate_cost("gpt-6-astra", _only("cache_creation_input_tokens")) == pytest.approx(12.50)
    assert estimate_cost("gpt-6-astra", _only("cache_read_input_tokens")) == pytest.approx(1.00)
    assert estimate_cost("gpt-6-astra", _only("input_tokens")) == pytest.approx(10.00)


# ─── Claude Opus 5.5 ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("model", ["claude-opus-5-5", "claude-opus-5-5[1m]", "anthropic/claude-opus-5-5"])
def test_opus_5_5_list_prices(model: str) -> None:
    assert estimate_cost(model, _only("input_tokens")) == pytest.approx(4.00)
    assert estimate_cost(model, _only("output_tokens")) == pytest.approx(20.00)
    assert estimate_cost(model, _only("cache_read_input_tokens")) == pytest.approx(0.20)
    assert estimate_cost(model, _only("cache_creation_input_tokens")) == pytest.approx(5.00)


# ─── Anthropic cache-write TTL multipliers ───────────────────────────────────


def test_a_write_with_no_ttl_breakdown_bills_at_the_5_minute_rate() -> None:
    usage = {"cache_creation_input_tokens": _MTOK}
    assert anthropic_pricing.estimate_cost("claude-opus-5", usage) == pytest.approx(6.25)


def test_the_api_breakdown_bills_each_ttl_at_its_own_rate() -> None:
    usage = {
        "cache_creation_input_tokens": 2 * _MTOK,
        "cache_creation": {
            "ephemeral_5m_input_tokens": _MTOK,
            "ephemeral_1h_input_tokens": _MTOK,
        },
    }
    # Opus 5 at $5 input: 1M x 1.25 x 5 + 1M x 2 x 5.
    assert anthropic_pricing.estimate_cost("claude-opus-5", usage) == pytest.approx(16.25)


def test_an_oversized_1h_count_never_bills_more_than_the_reported_writes() -> None:
    usage = {
        "cache_creation_input_tokens": _MTOK,
        "cache_creation": {"ephemeral_1h_input_tokens": 3 * _MTOK},
    }
    assert anthropic_pricing.estimate_cost("claude-opus-5", usage) == pytest.approx(10.00)


def test_a_streamed_1h_write_reaches_the_cost_estimate_through_the_engine_merge() -> None:
    """Parser, engine merge and provider estimate together.

    Each piece is pinned above on its own. This checks the chain the fix
    relies on: ``_merge_usage`` drops the nested split and keeps only the flat
    key, so a merge that stopped keeping that key would bill every 1-hour
    write at the 5-minute rate again.
    """
    from fluid.engine.native import NativeLoop
    from fluid.providers.anthropic.client import AnthropicClient

    start = sse_to_chunk("message_start", {
        "type": "message_start",
        "message": {"usage": {
            "input_tokens": 0,
            "cache_creation_input_tokens": 2 * _MTOK,
            "cache_read_input_tokens": 0,
            "cache_creation": {
                "ephemeral_5m_input_tokens": _MTOK,
                "ephemeral_1h_input_tokens": _MTOK,
            },
        }},
    })
    delta = sse_to_chunk("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": "end_turn"},
        "usage": {"output_tokens": 0},
    })
    assert start is not None and delta is not None

    totals: dict = {}
    NativeLoop._merge_usage(totals, start.payload["usage"])
    NativeLoop._merge_usage(totals, delta.payload["usage"])
    assert "cache_creation" not in totals
    assert totals[CACHE_WRITE_1H_KEY] == _MTOK

    # Opus 5.5 at $4 input: 1M x 1.25 x 4 + 1M x 2 x 4.
    cost = AnthropicClient(api_key="unused").estimate_cost("claude-opus-5-5", totals)
    assert cost == pytest.approx(13.00)
