"""Live list prices: they win over the tables, and never guess."""

import datetime as dt

import pytest

from fluid.providers import pricing
from fluid.providers.anthropic import pricing as anthropic_pricing
from fluid.providers.anthropic.client import AnthropicClient
from fluid.providers.gemini import pricing as gemini_pricing
from fluid.providers.openai_responses import pricing as openai_pricing
from fluid.providers.pricing import compatible_cost, estimate_cost, resolve_price, set_live_prices

_M = 1_000_000


@pytest.fixture(autouse=True)
def _restore(monkeypatch):
    monkeypatch.setattr(pricing, "_live", {})


def _row(input_, cached, write, output, **more):
    return {"input": input_, "cached_input": cached, "cache_write": write, "output": output, **more}


def _set(vendor, model, row):
    set_live_prices({vendor: {model: row}}, source="test")


def test_a_model_newer_than_the_build_has_a_price() -> None:
    usage = {"input_tokens": _M, "output_tokens": _M}
    assert estimate_cost("gpt-7-astra", usage) is None
    _set("openai", "gpt-7-astra", _row(3.0, 0.3, 4.0, 20.0))
    assert estimate_cost("gpt-7-astra", usage) == pytest.approx(23.0)
    assert estimate_cost("openai/gpt-7-astra-2027-01-15", usage) == pytest.approx(23.0)
    # Another model of the family is not guessed from it.
    assert estimate_cost("gpt-7-astra-pro", usage) is None


@pytest.mark.parametrize("vendor,model,prefix", [
    ("openai", "o5", "openai/"), ("anthropic", "nova-1", "anthropic/"), ("xai", "aurora-1", "x-ai/"),
    ("google", "gemma-9", "google/"),
])
def test_a_model_of_a_new_family_has_a_price(vendor, model, prefix) -> None:
    usage = {"input_tokens": _M, "output_tokens": _M}
    _set(vendor, model, _row(3.0, 0.3, 3.0, 15.0))
    assert estimate_cost(model, usage) == pytest.approx(18.0)
    assert estimate_cost(prefix + model, usage) == pytest.approx(18.0)
    # Another vendor's id, or a gateway's, is not that model.
    assert estimate_cost("groq/" + model, usage) is None


def test_an_id_two_vendors_list_is_not_guessed() -> None:
    set_live_prices({"openai": {"nova-1": _row(1.0, 0.1, 1.0, 2.0)}, "xai": {"nova-1": _row(3.0, 0.3, 3.0, 4.0)}},
                    source="test")
    assert estimate_cost("nova-1", {"input_tokens": _M}) is None
    assert estimate_cost("x-ai/nova-1", {"input_tokens": _M}) == pytest.approx(3.0)


@pytest.mark.parametrize("vendor,known,new", [
    ("anthropic", "claude-opus-5-6", "claude-nova-1"), ("openai", "gpt-5.4", "gpt-nova-1"),
])
def test_an_id_that_may_be_anothers_keeps_the_built_in_price(vendor, known, new) -> None:
    usage = {"input_tokens": 100_000}
    built_in = estimate_cost(known, usage)
    row = _row(9.0, 0.9, 9.0, 9.0)
    set_live_prices({vendor: {known: row, new: row}}, source="test")
    assert estimate_cost(new, usage) == pytest.approx(0.9)
    assert estimate_cost("groq/" + known, usage) == built_in
    assert estimate_cost("groq/" + new, usage) is None
    set_live_prices({vendor: {known: row, new: row}, "xai": {known: row, new: row}}, source="test")
    assert estimate_cost(known, usage) == built_in
    assert estimate_cost(new, usage) is None


def test_a_gateways_id_has_no_price_outside_the_gateway() -> None:
    _set("opencode", "zen-1", _row(1.0, 0.1, 1.0, 2.0))
    assert estimate_cost("zen-1", {"input_tokens": _M}) is None


def test_a_routed_gemini_id_keeps_the_scheduled_price() -> None:
    # With no live list yet too.
    assert estimate_cost("google/gemini-3.5-flash-lite", {"input_tokens": _M}) == pytest.approx(0.30)
    _set("google", "gemini-3.5-flash-lite", _row(9.0, 0.9, 9.0, 9.0))
    assert estimate_cost("google/gemini-3.5-flash-lite", {"input_tokens": _M}) == pytest.approx(0.30)
    assert estimate_cost("groq/gemini-3.5-flash-lite", {"input_tokens": _M}) is None


def test_a_new_claude_version_is_not_billed_as_its_older_sibling() -> None:
    usage = {"input_tokens": _M, "cache_read_input_tokens": _M, "output_tokens": _M,
             "cache_creation_input_tokens": 2 * _M, "cache_creation_1h_input_tokens": _M}
    _set("anthropic", "claude-opus-5-9", _row(3.0, 0.15, 3.75, 15.0))
    expected = 3.0 + 0.15 + 15.0 + 3.75 + 6.0  # the 1-hour write bills at twice the input rate
    for price in (estimate_cost, anthropic_pricing.estimate_cost, AnthropicClient(api_key="unused").estimate_cost):
        assert price("claude-opus-5-9[1m]", usage) == pytest.approx(expected)


def test_a_changed_price_wins_over_the_table() -> None:
    usage = {"input_tokens": _M}
    _set("openai", "gpt-5.6-sol", _row(4.0, 0.4, 5.0, 20.0))
    assert openai_pricing.estimate_cost("gpt-5.6-sol", usage) == pytest.approx(4.0)
    # Unlisted models keep their table price.
    assert openai_pricing.estimate_cost("gpt-5.4", {"input_tokens": 1000}) == pytest.approx(0.0025)


def test_the_hosts_own_catalog_still_wins() -> None:
    _set("openai", "gpt-6-sol", _row(4.0, 0.4, 5.0, 20.0))
    assert openai_pricing.estimate_cost("gpt-6-sol", {"input_tokens": _M}) is None  # left to the next step
    assert estimate_cost("gpt-6-sol", {"input_tokens": _M}, resolver=lambda _m: {"input": 9.0}) == pytest.approx(9.0)


def test_the_anthropic_client_leaves_a_custom_endpoints_id_to_the_host() -> None:
    model, usage = "anthropic/claude-opus-5-6", {"input_tokens": _M}
    _set("anthropic", "claude-opus-5-6", _row(4.0, 0.2, 5.0, 20.0))
    assert AnthropicClient(api_key="unused").estimate_cost(model, usage) is None
    assert estimate_cost(model, usage, resolver=lambda _m: {"input": 9.0}) == pytest.approx(9.0)
    assert estimate_cost(model, usage) == pytest.approx(4.0)


def test_a_claude_price_without_a_cache_read_rate_uses_the_familys_share() -> None:
    _set("anthropic", "claude-fable-5-2", {"input": 8.0, "output": 40.0})
    assert anthropic_pricing.estimate_cost("claude-fable-5-2", {"cache_read_input_tokens": _M}) == pytest.approx(0.20)


def test_a_long_prompt_bills_the_whole_call_at_the_long_rates() -> None:
    _set("openai", "gpt-6.3-astra", _row(8.0, 0.4, 10.0, 40.0, long_over=272_000, long=_row(16.0, 0.8, 20.0, 60.0)))
    at = {"input_tokens": 72_000, "cache_read_input_tokens": 200_000, "output_tokens": 1000}
    assert estimate_cost("gpt-6.3-astra", at) == pytest.approx((72_000 * 8 + 200_000 * 0.4 + 40_000) / _M)
    over = {**at, "input_tokens": 72_001}
    assert estimate_cost("gpt-6.3-astra", over) == pytest.approx((72_001 * 16 + 200_000 * 0.8 + 60_000) / _M)


def test_the_1m_beta_tier_stays_with_the_table() -> None:
    usage = {"input_tokens": 300_000}
    _set("anthropic", "claude-sonnet-4-5", _row(3.0, 0.3, 3.75, 15.0))
    assert anthropic_pricing.estimate_cost("claude-sonnet-4-5", usage) == pytest.approx(0.9)
    assert anthropic_pricing.estimate_cost("claude-sonnet-4-5[1m]", usage) == pytest.approx(1.8)


def test_gemini_scheduled_prices_win_and_new_models_are_filled_in() -> None:
    set_live_prices({"google": {
        "gemini-3.6-flash": _row(1.5, 0.15, 1.5, 7.5), "gemini-4-neon": _row(3.0, 0.15, 3.0, 15.0),
    }}, source="test")
    assert gemini_pricing.price_for("gemini-3.6-flash", dt.date(2026, 12, 26)).input == 0.75
    assert gemini_pricing.price_for("models/gemini-4-neon").output == 15.0


def test_a_gateway_has_its_own_price_never_the_vendors() -> None:
    usage = {"input_tokens": _M}
    _set("anthropic", "claude-opus-5-6", _row(4.0, 0.2, 5.0, 20.0))
    assert compatible_cost("opencode", "claude-opus-5-6", usage) is None
    _set("opencode", "claude-opus-5-6", _row(4.4, 0.2, 5.0, 20.0))
    assert compatible_cost("opencode", "claude-opus-5-6", usage) == pytest.approx(4.4)
    _set("moonshotai", "kimi-k3", _row(3.0, 0.3, 3.0, 15.0))
    one_hour = {"cache_creation_input_tokens": _M, "cache_creation_1h_input_tokens": _M}
    assert compatible_cost("kimi", "kimi-k3", one_hour) == pytest.approx(6.0)
    _set("moonshotai", "kimi-k3", _row(3.0, 0.3, 3.0, 15.0, long_over=200_000, long=_row(6.0, 0.6, 6.0, 30.0)))
    long_hour = {"cache_creation_input_tokens": 300_000, "cache_creation_1h_input_tokens": 300_000}
    assert compatible_cost("kimi", "kimi-k3", long_hour) == pytest.approx(3.6)


def test_a_malformed_list_leaves_the_earlier_prices_in_use() -> None:
    _set("openai", "gpt-7-astra", _row(3.0, 0.3, 4.0, 20.0))
    with pytest.raises(ValueError):
        set_live_prices({"openai": {"gpt-7-astra": {"input": "free"}}}, source="test")
    assert resolve_price("gpt-7-astra").input == 3.0
