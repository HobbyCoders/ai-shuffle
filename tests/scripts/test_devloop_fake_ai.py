"""The dev loop's fake AI: stateless scenario selection over real HTTP."""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from scripts.devloop.fake_ai import FakeAI


@pytest.fixture
def fake(tmp_path: Path):
    with FakeAI(log_path=tmp_path / "requests.jsonl") as server:
        yield server


def _log(fake: FakeAI) -> list[dict]:
    return [json.loads(line) for line in fake.log_path.read_text().splitlines()]


def test_models_lists_the_fake_model_and_is_logged(fake: FakeAI) -> None:
    response = httpx.get(fake.url + "/v1/models", headers={"Authorization": "Bearer secret"})
    assert response.status_code == 200
    assert [model["id"] for model in response.json()["data"]] == ["fake-ai"]
    entry = _log(fake)[0]
    assert (entry["method"], entry["path"], entry["reply"]) == ("GET", "/v1/models", "models")
    headers = {key.lower(): value for key, value in entry["headers"].items()}
    assert headers["authorization"] == "<redacted>"
    assert "secret" not in fake.log_path.read_text()


# ─── provider safety checks (docs/internal/guardrail-contract.md) ──────────


@pytest.mark.parametrize("dialect", ["anthropic", "openrouter", "responses"])
async def test_fluid_pauses_on_the_fake_refusal_and_continues_on_the_approved_model(
    fake: FakeAI, dialect: str,
) -> None:
    """The whole native path against the fake: block → prompt → Continue →
    the retry on fake-ai-safe answers → the next turn is back on fake-ai."""
    import asyncio

    from fluid.engine.guardrail import GUARDRAIL_TOOL
    from fluid.engine.native import NativeLoop
    from fluid.events.model import GuardrailBlocked, PermissionRequest, TurnComplete
    from fluid.events.ops import RespondPermission, UserTurn
    from fluid.providers.anthropic.client import AnthropicClient
    from fluid.providers.openai_responses.client import OpenAIResponsesClient
    from fluid.providers.openrouter.client import OpenRouterClient
    from fluid.store.base import MemoryStore

    provider = {
        "anthropic": lambda: AnthropicClient(api_key="k", base_url=fake.url + "/v1/messages"),
        "openrouter": lambda: OpenRouterClient(api_key="k",
                                               base_url=fake.url + "/v1/chat/completions"),
        "responses": lambda: OpenAIResponsesClient(api_key="k",
                                                   base_url=fake.url + "/v1/responses"),
    }[dialect]()
    loop = NativeLoop(provider=provider, store=MemoryStore(), model="fake-ai")

    async def answer() -> PermissionRequest:
        while True:
            log = loop.bus.log(loop.session_id) if loop._session is not None else []
            prompt = next((e for e in log if isinstance(e, PermissionRequest)), None)
            if prompt is not None:
                await loop.submit(RespondPermission(
                    request_id=prompt.request_id, decision="allow",
                    updated_input={**prompt.input, "model": "fake-ai-safe"}))
                return prompt
            await asyncio.sleep(0.01)

    watcher = asyncio.create_task(answer())
    try:
        await loop.submit(UserTurn(content="[script:guardrail-refusal] audit this"))
        prompt = await asyncio.wait_for(watcher, 20)
        await asyncio.wait_for(loop.wait_turn(), 20)
        events = loop.bus.log(loop.session_id)
        assert prompt.name == GUARDRAIL_TOOL
        expected = "cyber" if dialect == "anthropic" else "content_filter"
        assert prompt.input["category"] == expected
        [blocked] = [e for e in events if isinstance(e, GuardrailBlocked)]
        assert blocked.outcome == "continued" and blocked.retry_model == "fake-ai-safe"
        [done] = [e for e in events if isinstance(e, TurnComplete)]
        assert done.stop_reason == "end_turn"
        assert loop.model == "fake-ai"  # this turn only
        models = [r["model"] for r in _log(fake) if r.get("method") == "POST"]
        assert models[-2:] == ["fake-ai", "fake-ai-safe"]
    finally:
        watcher.cancel()
        await loop.aclose()


def test_a_step_cost_is_reported_as_chat_completions_usage_cost(tmp_path: Path) -> None:
    """``cost_usd`` reaches the stream as ``usage.cost``, the provider-reported
    cost the app books (so a dev run can reach a spending cap)."""
    scenarios = tmp_path / "scenarios"
    scenarios.mkdir()
    (scenarios / "default.json").write_text(json.dumps({"steps": [{"text": "hi"}]}))
    (scenarios / "priced.json").write_text(json.dumps({"steps": [{"text": "hi",
                                                                  "cost_usd": 0.25}]}))
    with FakeAI(scenarios, log_path=tmp_path / "requests.jsonl") as server:
        def usage(prompt: str) -> dict:
            response = httpx.post(server.url + "/v1/chat/completions", json={
                "model": "fake-ai", "stream": True,
                "messages": [{"role": "user", "content": prompt}]})
            chunks = [json.loads(line[6:]) for line in response.text.splitlines()
                      if line.startswith("data: {")]
            return next(c["usage"] for c in chunks if c.get("usage"))

        assert usage("[script:priced] go")["cost"] == 0.25
        assert "cost" not in usage("plain")


def test_a_variant_plays_when_its_text_is_in_the_prompt_and_captures_fill_inputs(
    tmp_path: Path,
) -> None:
    """One scenario plays differently on repeated runs whose prompt carries
    state, and ``{name}`` captures from the prompt reach tool-call inputs."""
    scenarios = tmp_path / "scenarios"
    scenarios.mkdir()
    (scenarios / "default.json").write_text(json.dumps({"steps": [{"text": "hi"}]}))
    (scenarios / "runs.json").write_text(json.dumps({
        "captures": {"dir": r"inside (\S+), always"},
        "steps": [{"text": "first run"}],
        "variants": [{"when": '"step_reached": 1', "steps": [{"text": "", "tool_calls": [
            {"name": "Write", "input": {"file_path": "{dir}/notes.md", "content": "x"}}]}]}],
    }))
    with FakeAI(scenarios, log_path=tmp_path / "requests.jsonl") as server:
        def reply(prompt: str) -> list[dict]:
            response = httpx.post(server.url + "/v1/chat/completions", json={
                "model": "fake-ai", "stream": True,
                "tools": [{"type": "function", "function": {"name": "Write", "parameters": {}}}],
                "messages": [{"role": "user", "content": prompt}]})
            return [json.loads(line[6:]) for line in response.text.splitlines()
                    if line.startswith("data: {")]

        def text(chunks: list[dict]) -> str:
            return "".join(c["choices"][0]["delta"].get("content") or ""
                           for c in chunks if c.get("choices"))

        assert text(reply('[script:runs] Files only inside /s/w1, always. {"step_reached": 0}')) \
            == "first run"
        chunks = reply('[script:runs] Files only inside /s/w1, always. {"step_reached": 1}')
        deltas = [tc for c in chunks if c.get("choices")
                  for tc in c["choices"][0]["delta"].get("tool_calls") or []]
        assert {tc["function"]["name"] for tc in deltas if tc["function"].get("name")} == {"Write"}
        arguments = "".join(tc["function"].get("arguments") or "" for tc in deltas)
        assert json.loads(arguments) == {"file_path": "/s/w1/notes.md", "content": "x"}
        assert _log(server)[-1]["variant"] == '"step_reached": 1'
