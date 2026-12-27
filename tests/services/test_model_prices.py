"""The live model price list: what is taken from models.dev, and what survives a bad answer."""

import asyncio
import inspect
import json

import httpx
import pytest

from app.services import model_prices as mod
from fluid.providers import pricing
from fluid.providers.pricing import estimate_cost

USAGE = {"input_tokens": 1_000_000}


def _feed(**openai):
    """The shape models.dev answers with."""
    return {
        "openai": {"id": "openai", "models": {
            "gpt-7-astra": {"id": "gpt-7-astra", "cost": {
                "input": 8, "output": 40, "cache_read": 0.4, "cache_write": 10, "input_audio": 8,
                "tiers": [{"input": 16, "output": 60, "cache_read": 0.8, "cache_write": 20,
                           "tier": {"type": "context", "size": 272000}}],
                "context_over_200k": {"input": 16, "output": 60, "cache_read": 0.8, "cache_write": 20}}},
            **openai}},
        "anthropic": {"models": {"claude-opus-6": {"cost": {"input": 4, "output": 20}}}},
        "some-reseller": {"models": {"gpt-7-astra": {"cost": {"input": 1, "output": 1}}}},
    }


@pytest.fixture(autouse=True)
def _restore(monkeypatch):
    monkeypatch.setattr(pricing, "_live", {})


@pytest.fixture
def upstream(monkeypatch):
    """models.dev, answering from ``upstream.answers``; ``upstream.seen`` holds the requests."""
    class Upstream:
        answers, seen = [], []

    state = Upstream()
    state.answers, state.seen = [], []

    def handle(request):
        state.seen.append(request)
        answer = state.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    real = httpx.AsyncClient
    monkeypatch.setattr(mod.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handle), **kw))
    return state


def test_parse_keeps_the_vendors_own_rates_and_long_context_tier():
    prices = mod.parse(_feed())
    assert set(prices) == {"openai", "anthropic"}  # never a reseller's price
    assert prices["openai"]["gpt-7-astra"] == {
        "input": 8.0, "output": 40.0, "cached_input": 0.4, "cache_write": 10.0, "long_over": 272000,
        "long": {"input": 16.0, "output": 60.0, "cached_input": 0.8, "cache_write": 20.0}}


@pytest.mark.parametrize("cost", [
    None, {}, "free", {"input": 1}, {"input": 0, "output": 0}, {"input": 0, "output": 5},
    {"input": -1, "output": 5}, {"input": float("nan"), "output": 5}, {"input": True, "output": 5},
    {"input": "1", "output": 5}, {"input": 1e9, "output": 5},
])
def test_an_unusable_price_is_left_out_not_taken_as_free(cost):
    prices = mod.parse(_feed(odd={"cost": cost}, broken=None))
    assert set(prices["openai"]) == {"gpt-7-astra"}


@pytest.mark.parametrize("feed", [None, [], {}, {"openai": {"models": {}}}, {"error": "maintenance"}])
def test_an_answer_without_the_main_vendors_is_refused(feed):
    with pytest.raises(ValueError):
        mod.parse(feed)


async def test_prices_survive_a_restart_and_an_unchanged_list_is_not_read_again(tmp_path, upstream):
    path = tmp_path / mod.FILE_NAME
    service = mod.ModelPrices()
    service.load(path)  # no file yet
    upstream.answers = [httpx.Response(200, json=_feed(), headers={"etag": 'W/"one"'})]
    assert estimate_cost("gpt-7-astra", USAGE) is None
    assert await service.refresh()
    assert estimate_cost("gpt-7-astra", USAGE) == pytest.approx(16.0)
    assert "if-none-match" not in upstream.seen[0].headers

    pricing._live = {}
    restarted = mod.ModelPrices()
    restarted.load(path)
    assert estimate_cost("gpt-7-astra", USAGE) == pytest.approx(16.0)
    upstream.answers = [httpx.Response(304)]
    assert await restarted.refresh()
    assert upstream.seen[1].headers["if-none-match"] == 'W/"one"'
    assert estimate_cost("gpt-7-astra", USAGE) == pytest.approx(16.0)
    assert [p.name for p in tmp_path.iterdir()] == [mod.FILE_NAME]


@pytest.mark.parametrize("answer", [
    httpx.ConnectError("offline"), httpx.InvalidURL("redirect"), httpx.Response(503), httpx.Response(200, text="<html>"),
    httpx.Response(200, json={"openai": {"models": {}}}),
])
async def test_a_bad_answer_keeps_the_prices_in_use(tmp_path, upstream, answer):
    path = tmp_path / mod.FILE_NAME
    service = mod.ModelPrices()
    service.load(path)
    upstream.answers = [httpx.Response(200, json=_feed(), headers={"etag": '"one"'}), answer]
    assert await service.refresh()
    saved = path.read_bytes()
    assert not await service.refresh()
    assert estimate_cost("gpt-7-astra", USAGE) == pytest.approx(16.0)
    assert path.read_bytes() == saved


def _saved(row, **more):
    good = {"input": 1.0, "output": 2.0}
    return json.dumps({"version": 1, "read_on": "x", "etag": "e",
                       "prices": {"openai": {"gpt-6.3-astra": row}, "anthropic": {"m": good}}, **more})


@pytest.mark.parametrize("content", [
    "{", "[]", json.dumps({"version": 99}),
    _saved({"input": "x", "output": 1.0}), _saved({"input": 0, "output": 0}), _saved({"input": 1.0}), _saved({}),
    _saved({"input": 1.0, "output": 1.0, "cached_input": -1.0}), _saved({"input": 1.0, "output": 1.0, "long_over": 5}),
    _saved({"input": 1.0, "output": 1.0, "long_over": 5, "long": {"input": 0, "output": 1.0}}),
    _saved({"input": 1.0, "output": 1.0}, etag=7), _saved({"input": 1.0, "output": 1.0}, etag="\u00e9"),
    _saved(None, prices={"openai": {}, "anthropic": {"m": {"input": 1.0, "output": 2.0}}}),
    _saved({"input": 1.0, "output": 1.0}, prices={"openai": {"gpt-6.3-astra": {"input": 1.0, "output": 1.0}}}),
])
async def test_a_damaged_file_is_read_again_in_full(tmp_path, upstream, content):
    path = tmp_path / mod.FILE_NAME
    path.write_text(content)
    service = mod.ModelPrices()
    service.load(path)
    assert estimate_cost("gpt-6.3-astra", USAGE) == pytest.approx(8.0)  # the built-in price
    upstream.answers = [httpx.Response(200, json=_feed())]
    assert await service.refresh()
    assert "if-none-match" not in upstream.seen[0].headers
    assert estimate_cost("gpt-7-astra", USAGE) == pytest.approx(16.0)


def test_saved_prices_are_loaded_before_the_first_turn_can_run():
    """A call that finishes without them is recorded unpriced for good."""
    from app import main
    boot = inspect.getsource(main.lifespan)
    assert 0 < boot.index("model_prices.load") < boot.index("install_v2_turns_wiring()") < boot.index("if runner_approved:\n        await start_services()")


async def test_the_background_refresh_runs_until_stopped_and_not_in_a_preview(monkeypatch):
    monkeypatch.setattr(mod, "START_SECONDS", 0)
    monkeypatch.setattr(mod, "RETRY_SECONDS", 0)
    monkeypatch.setattr(mod, "REFRESH_SECONDS", 3600)
    calls, done = [], asyncio.Event()

    async def refresh():
        calls.append(1)
        if len(calls) == 2:  # the retry after a failure
            done.set()
        return len(calls) == 2

    service = mod.ModelPrices()
    monkeypatch.setattr(service, "refresh", refresh)
    monkeypatch.setenv("AI_SHUFFLE_PREVIEW", "1")
    service.start()
    assert service._task is None
    monkeypatch.delenv("AI_SHUFFLE_PREVIEW")
    service.start()
    await asyncio.wait_for(done.wait(), 5)
    task = service._task
    service.stop()
    await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled() and service._task is None and len(calls) == 2


def test_stopping_never_fails_the_shutdown_of_another_event_loop(monkeypatch):
    """Two app instances in one process share the service."""
    monkeypatch.delenv("AI_SHUFFLE_PREVIEW", raising=False)
    service = mod.ModelPrices()
    other = asyncio.new_event_loop()

    async def start():
        service.start()

    async def shutdown():
        service.stop()

    try:
        other.run_until_complete(start())
        task = service._task
        asyncio.run(shutdown())
        other.run_until_complete(asyncio.gather(task, return_exceptions=True))
        assert task.cancelled()
    finally:
        other.close()
