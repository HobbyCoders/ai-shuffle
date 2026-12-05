"""`fluid run --effort`: the engine's effort knob reaches both request shapes."""
import io
import sys

import pytest

from fluid.cli.__main__ import build_parser, run_once
from fluid.config.loader import BUILTIN_DEFAULTS
from fluid.config.model import HarnessConfig
from fluid.providers.anthropic.serialize import build_request_body as anthropic_body
from fluid.providers.openai_responses.serialize import build_request_body as openai_body
from fluid.store.base import MemoryStore
from tests.unit.test_tool_loop import ScriptedProvider, _text


async def _first_request(monkeypatch, model: str, effort: str | None):
    monkeypatch.setattr(sys, "stdin", io.StringIO())  # not a terminal
    config = HarnessConfig.from_dict({**BUILTIN_DEFAULTS, "default_model": model})
    provider = ScriptedProvider([_text("done")])
    store = MemoryStore()
    sid = (await store.create_session()).session_id
    rc = await run_once(config, store, "go", provider=provider, out=io.StringIO(),
                        session_id=sid, effort=effort)
    assert rc == 0
    return provider.requests[0]


async def test_effort_reaches_the_openai_responses_request(monkeypatch):
    request = await _first_request(monkeypatch, "gpt-6-luna", "high")
    assert openai_body(request)["reasoning"]["effort"] == "high"


async def test_effort_reaches_the_anthropic_request(monkeypatch):
    request = await _first_request(monkeypatch, "claude-sonnet-5", "high")
    assert anthropic_body(request)["output_config"] == {"effort": "high"}


@pytest.mark.parametrize("model", ["gpt-6-luna", "claude-sonnet-5"])
async def test_unset_effort_sends_nothing_new(monkeypatch, model):
    request = await _first_request(monkeypatch, model, None)
    assert request.effort is None
    assert "reasoning" not in openai_body(request)
    assert "output_config" not in anthropic_body(request)


def test_run_parses_effort_and_defaults_to_none():
    parser = build_parser()
    assert parser.parse_args(["run", "--effort", "xhigh", "go"]).effort == "xhigh"
    assert parser.parse_args(["run", "go"]).effort is None
    with pytest.raises(SystemExit):
        parser.parse_args(["run", "--effort", "extreme", "go"])
