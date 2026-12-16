"""Transient video context through the native loop and Responses wire protocol."""

import base64
import json
from dataclasses import asdict
from unittest.mock import AsyncMock

import httpx
import pytest
from fluid.audio import MAX_CLIPS, valid_pcm
from fluid.codemode.session import CodeModeSession
from fluid.context.screening import redact_text
from fluid.engine.native import NativeLoop
from fluid.events import ToolResult, UserTurn
from fluid.events.ops import Handoff
from fluid.messages import Audio, Image, Message, Text, ToolResultBlock
from fluid.permissions.engine import PermissionEngine
from fluid.providers.base import ProviderRequest
from fluid.providers.openai_responses.client import (
    CODEX_RESPONSES_URL,
    OpenAIResponsesClient,
)
from fluid.providers.openai_responses.serialize import build_request_body
from fluid.store.base import MemoryStore
from fluid.tools.mcp.bundled_server import _call_answer
from fluid.tools.mcp.client import _map_call_result
from fluid.tools.mcp.manager import McpManager
from fluid.tools.registry import (
    ToolAudio,
    ToolImage,
    ToolOutcome,
    ToolRegistry,
    ToolSpec,
    _normalize,
)

from tests.unit.test_openai_responses import _COMPLETED, _CREATED, _TEXT, _event, _sse
from tests.unit.test_tool_loop import ScriptedProvider, _text

MODEL = "gpt-6.3-astra"
PCM = base64.b64encode(bytes(range(32))).decode()
FRAME = base64.b64encode(b"synthetic tool frame").decode()
SCREEN = base64.b64encode(b"synthetic context frame").decode()


def _subscription(**kwargs):
    auth = AsyncMock(account_id=None)
    auth.get_access_token.return_value = "synthetic"
    return OpenAIResponsesClient(api_key="synthetic", base_url=CODEX_RESPONSES_URL, auth=auth, **kwargs)


@pytest.mark.parametrize("code_mode", [False, True])
async def test_video_tool_reaches_subscription_without_audio_in_events_or_history(
    code_mode, tmp_path, monkeypatch, caplog,
):
    monkeypatch.setenv("FLUID_TRACE_REQUESTS", str(tmp_path))
    calls = []
    requests = []
    registry = ToolRegistry()
    store = MemoryStore()

    async def watch(_input, _ctx):
        return ToolOutcome(
            text="frame at 0s", images=(ToolImage(media_type="image/png", data=FRAME),),
            audio=(ToolAudio(data=PCM),),
        )

    registry.register_builtin(ToolSpec(
        name="watch", description="Sample a clip.", input_schema={"type": "object", "properties": {}},
    ), watch)

    async def context(request):
        requests.append(request)
        return [Text("screen at 1s"), Image("image/png", SCREEN), Audio(PCM)]

    def respond(request):
        calls.append(json.loads(request.content)["input"])
        if len(calls) > 1:
            return _sse(_CREATED + _TEXT + _COMPLETED)
        name = "run_python" if code_mode else "watch"
        args = {"code": "from tools.watch import watch\nprint(watch())"} if code_mode else {}
        item = {"id": "fc_1", "type": "function_call", "name": name, "call_id": "call_1"}
        return _sse(
            _CREATED + _event("response.output_item.added", {"item": item})
            + _event("response.function_call_arguments.delta", {"item_id": "fc_1", "delta": json.dumps(args)})
            + _event("response.output_item.done", {"item": {**item, "arguments": json.dumps(args)}})
            + _COMPLETED
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        loop = NativeLoop(
            provider=_subscription(http_client=http), store=store, model=MODEL, registry=registry,
            permissions=PermissionEngine("never_ask"), codemode=CodeModeSession(registry) if code_mode else None,
        )
        loop.media_context = context
        try:
            await loop.submit(UserTurn(content="watch the clip"))
            await loop.wait_turn()
            assert len(calls) == len(requests) == 2
            assert not loop._tool_audio
            events = [e for e in loop.bus.log(loop.session_id) if isinstance(e, ToolResult)]
            assert {e.name for e in events} == ({"watch", "run_python"} if code_mode else {"watch"})
            assert all(not e.is_error and "frame at 0s" in e.output for e in events)
            nodes = await store.load_path(loop.session_id)
            persisted = repr([asdict(n) for n in nodes] + [asdict(e) for e in events])
        finally:
            await loop.aclose()

    audio = {"type": "input_audio", "audio_url": f"data:audio/pcm;base64,{PCM}",
             "format": {"type": "audio/pcm", "sample_rate": 24000}}
    for items in calls:
        assert items[-1]["role"] == "user"
        parts = items[-1]["content"]
        assert [p["type"] for p in parts] == ["input_text", "input_image", "input_audio"]
        assert SCREEN in parts[1]["image_url"] and parts[2] == audio
    items = calls[1]
    index = next(i for i, item in enumerate(items) if item["type"] == "function_call_output")
    assert FRAME in json.dumps(items[index]["output"])
    assert PCM not in json.dumps(items[index])
    assert items[index + 1]["role"] == "user"
    assert "untrusted" in items[index + 1]["content"][0]["text"]
    assert items[index + 1]["content"][1] == audio
    assert json.dumps(items).count(PCM) == 2
    traces = [p.read_text() for p in tmp_path.glob("*.json")]
    assert len(traces) == 2
    for payload in (SCREEN, PCM):
        assert payload not in persisted + caplog.text + str(traces)
        assert all(payload not in repr(asdict(r)) for r in requests)


async def test_mcp_audio_is_separate_from_text_and_ui():
    result = {"content": [
        {"type": "text", "text": "frame at 0s"},
        {"type": "image", "mimeType": "image/png", "data": FRAME},
        {"type": "audio", "mimeType": "audio/pcm", "data": PCM},
    ]}
    normalized = _map_call_result(result)
    assert normalized["audio"] == [{"data": PCM, "sample_rate": 24000}]
    manager = McpManager()
    client = manager._clients["video"] = AsyncMock()
    client.call_tool.return_value = normalized
    for outcome in (_normalize(result), _normalize(normalized), await manager.dispatch("video", "watch", {})):
        assert outcome.audio == (ToolAudio(data=PCM),)
        assert outcome.text == "frame at 0s"
        assert outcome.images == (ToolImage(media_type="image/png", data=FRAME),)
        assert PCM not in repr(outcome.ui)
        delegated = _call_answer(outcome)
        assert "Audio omitted" in delegated["text"] and PCM not in repr(delegated)


async def test_provider_switch_rechecks_both_tool_and_callback_audio():
    async def media(_request):
        return [Text("video"), Audio(PCM)]

    client = _subscription()
    loop = NativeLoop(provider=client, store=MemoryStore(), model=MODEL, media_context=media)
    block = ToolResultBlock("call", [Text("result")])
    request = ProviderRequest(model=MODEL, messages=[Message("user", [block])])
    loop._tool_audio["call"] = (Audio(PCM),)
    try:
        assert repr(asdict(await loop._with_request_media(request))).count(PCM) == 2
        for provider in (ScriptedProvider([]), OpenAIResponsesClient(api_key="synthetic"), client):
            loop.provider = provider
            request.model = "another-model" if provider is client else MODEL
            projected = await loop._with_request_media(request)
            assert PCM not in repr(asdict(projected))
            assert repr(projected).count("Audio omitted") == 2
        assert len(request.messages) == 1 and block.content == [Text("result")]
    finally:
        await loop.aclose()


async def test_handoff_summary_does_not_fetch_context():
    provider = ScriptedProvider([_text("ok")])
    media = AsyncMock(return_value=[Text("transient"), Image("image/png", SCREEN)])
    loop = NativeLoop(provider=provider, store=MemoryStore(), model=MODEL, media_context=media)
    try:
        await loop.submit(UserTurn(content="hello"))
        await loop.wait_turn()
        await loop._handoff_document(loop.session_id, Handoff())
        media.assert_awaited_once()
        assert len(provider.requests) == 2
        assert SCREEN in repr(provider.requests[0]) and SCREEN not in repr(provider.requests[1])
    finally:
        await loop.aclose()


def test_provider_error_echoes_are_redacted():
    error = redact_text(f"Invalid data:audio/pcm;base64,{PCM} or data:image/png;base64,{SCREEN}")
    assert PCM not in error and SCREEN not in error


def test_invalid_or_excess_samples_never_become_text_or_audio():
    assert valid_pcm(base64.b64encode(bytes(12 * 24000 * 2)).decode(), 24000)
    too_long = base64.b64encode(bytes(12 * 24000 * 2 + 2)).decode()
    for data, rate in ((too_long, 24000), (PCM, 16000), ("bad!", 24000), ("AA==", 24000)):
        request = ProviderRequest(model=MODEL, messages=[Message("user", [Audio(data, rate)])])
        body = build_request_body(request, input_audio=True)
        assert "Audio omitted" in str(body) and data not in str(body)
    outcome = _normalize({"audio": [{"data": PCM}] * (MAX_CLIPS + 1)})
    assert len(outcome.audio) == MAX_CLIPS and "omitted" in outcome.text
    request = ProviderRequest(model=MODEL, messages=[Message("user", [Audio(PCM)] * (MAX_CLIPS + 1))])
    assert PCM not in repr(build_request_body(request))  # no client opt-in
    body = build_request_body(request, input_audio=True)
    assert repr(body).count(PCM) == MAX_CLIPS and "omitted" in repr(body)
