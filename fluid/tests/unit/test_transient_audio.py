"""Transient video context through the native loop and Responses wire protocol."""

import base64
import json
from dataclasses import asdict
from unittest.mock import AsyncMock

import httpx
import pytest
from fluid.audio import (
    MAX_CLIPS,
    MAX_RECORDING_SECONDS,
    RECORDING_BITRATE,
    RECORDING_TYPE,
    valid_audio,
    valid_pcm,
)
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


def _recording(seconds, fill=b"\x01"):
    return base64.b64encode(fill * (RECORDING_BITRATE // 8 * seconds)).decode()


def _sent(request_input):
    return [part["audio_url"] for item in request_input if isinstance(item.get("content"), list)
            for part in item["content"] if part["type"] == "input_audio"]


async def _listen(results, turns, refuse=None, cell=None):
    """Run turns against a fake endpoint. A turn is the number of ``listen`` calls it makes.

    ``refuse`` is the number of the request the endpoint rejects for its audio.
    ``cell`` is a program to run instead of a direct call (code mode).
    """
    calls = []
    registry = ToolRegistry()
    queue = iter(results)

    async def listen(_input, _ctx):
        return next(queue)

    registry.register_builtin(ToolSpec(
        name="listen", description="Play a file.",
        input_schema={"type": "object", "properties": {"n": {"type": "integer"}}},
    ), listen)
    script = [step for n in turns for step in ("tool",) * n + ("text",)]

    def respond(request):
        calls.append(json.loads(request.content)["input"])
        if len(calls) == refuse:
            return httpx.Response(400, json={"error": {
                "message": "The audio input is too long.", "type": "invalid_request_error",
                "param": "input", "code": "audio_too_large"}})
        if script[len(calls) - 1] == "text":
            return _sse(_CREATED + _TEXT + _COMPLETED)
        args = {"code": cell} if cell else {"n": len(calls)}
        item = {"id": f"fc_{len(calls)}", "type": "function_call", "name": "run_python" if cell else "listen",
                "call_id": f"call_{len(calls)}", "arguments": json.dumps(args)}
        return _sse(_CREATED + _event("response.output_item.added", {"item": item})
                    + _event("response.output_item.done", {"item": item}) + _COMPLETED)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        loop = NativeLoop(
            provider=_subscription(http_client=http), store=MemoryStore(), model=MODEL,
            registry=registry, permissions=PermissionEngine("never_ask"),
            codemode=CodeModeSession(registry) if cell else None,
        )
        try:
            for n in range(len(turns)):
                await loop.submit(UserTurn(content=f"turn {n}"))
                await loop.wait_turn()
            events = [e for e in loop.bus.log(loop.session_id) if isinstance(e, ToolResult)]
            nodes = await loop.store.load_path(loop.session_id)
        finally:
            await loop.aclose()
    assert len(calls) == len(script)
    return calls, events, repr([asdict(n) for n in nodes] + [asdict(e) for e in events])


async def test_recording_stays_for_follow_up_turns_and_clips_do_not():
    song = _recording(74)
    out = ToolOutcome(text="Audio: 0–74s", audio=(
        ToolAudio(data=song, media_type=RECORDING_TYPE), ToolAudio(data=PCM)))
    calls, _, persisted = await _listen([out], [1, 0, 0])
    url = f"data:audio/mpeg;base64,{song}"
    assert [_sent(c) for c in calls] == [[], [url, f"data:audio/pcm;base64,{PCM}"], [url], [url]]
    # It keeps its place right after the result, so the cached prefix holds.
    for items in calls[1:]:
        index = next(i for i, item in enumerate(items) if item["type"] == "function_call_output")
        part = items[index + 1]["content"][1]
        assert part == {"type": "input_audio", "audio_url": url}
    assert song not in persisted


@pytest.mark.parametrize("code_mode", [False, True])
async def test_clips_and_recordings_do_not_push_each_other_out(code_mode):
    """One recording, five clips, then four more recordings: only a clip goes."""
    songs = [ToolAudio(data=_recording(5, bytes([n])), media_type=RECORDING_TYPE) for n in range(1, 6)]
    clips = [ToolAudio(data=base64.b64encode(bytes([n]) * 32).decode()) for n in range(1, 6)]
    audio = (songs[0], *clips, *songs[1:])
    if code_mode:
        results = [ToolOutcome(text=f"part {n}", audio=(one,)) for n, one in enumerate(audio)]
        cell = "from tools.listen import listen\nfor n in range(10):\n    print(listen(n=n))"
    else:
        results, cell = [ToolOutcome(text="ok", audio=audio)], None
    calls, _, _ = await _listen(results, [1, 0], cell=cell)
    names = {one.data: f"{kind}{n}" for kind, group in (("song", songs), ("clip", clips))
             for n, one in enumerate(group, 1)}
    heard = [[names[url.partition("base64,")[2]] for url in _sent(c)] for c in calls]
    assert heard[1] == ["song1", "clip2", "clip3", "clip4", "clip5", "song2", "song3", "song4", "song5"]
    assert heard[2] == ["song1", "song2", "song3", "song4", "song5"]
    result = next(json.dumps(i["output"]) for i in calls[1] if i["type"] == "function_call_output")
    assert "Earlier audio omitted" in result and "no longer attached" not in result


async def test_cell_over_the_limit_keeps_an_earlier_recording_that_still_fits():
    lengths = (60, None, 600, 600)  # The first cell plays one file, the second two.
    songs = [n and _recording(n, bytes([i])) for i, n in enumerate(lengths, 1)]
    results = [ToolOutcome(text=f"part {i}", audio=(
        (ToolAudio(data=song, media_type=RECORDING_TYPE),) if song else ()))
        for i, song in enumerate(songs)]
    cell = "from tools.listen import listen\nfor n in range(2):\n    print(listen(n=n))"
    calls, _, _ = await _listen(results, [1, 1, 0], cell=cell)
    # By index: a mismatch must not print megabytes of base64.
    heard = [[songs.index(url.partition("base64,")[2]) for url in _sent(c)] for c in calls]
    assert heard == [[], [0], [0], [0, 3], [0, 3]]
    told = [json.dumps(i["output"]) for i in calls[3] if i["type"] == "function_call_output"]
    assert ["Some older recordings" in t for t in told] == [False, True]


async def test_refused_recording_does_not_break_later_turns():
    out = ToolOutcome(text="ok", audio=(ToolAudio(data=_recording(5), media_type=RECORDING_TYPE),))
    calls, _, _ = await _listen([out], [1, 0, 0], refuse=3)
    assert [len(_sent(c)) for c in calls] == [0, 1, 1, 0]


async def test_total_recording_length_is_bounded_and_the_model_is_told():
    minute = MAX_RECORDING_SECONDS // 19
    first, second, third = (_recording(8 * minute, bytes([n])) for n in (1, 2, 3))
    results = [ToolOutcome(text="ok", audio=(ToolAudio(data=d, media_type=RECORDING_TYPE),))
               for d in (first, second, third)]
    calls, _, _ = await _listen(results, [2, 1])
    urls = [f"data:audio/mpeg;base64,{d}" for d in (first, second, third)]
    # By index: a mismatch must not print megabytes of base64.
    assert [urls.index(u) for u in _sent(calls[2])] == [0, 1]
    assert [urls.index(u) for u in _sent(calls[4])] == [1, 2]
    told = [json.dumps(i["output"]) for i in calls[4] if i["type"] == "function_call_output"]
    assert ["no longer attached" in t for t in told] == [False, False, True]


def test_recording_validation():
    longest = _recording(MAX_RECORDING_SECONDS)
    assert valid_audio(longest, 24000, RECORDING_TYPE)
    assert not valid_audio(_recording(MAX_RECORDING_SECONDS + 2), 24000, RECORDING_TYPE)
    assert not valid_audio(longest, 24000, "audio/pcm") and not valid_audio(PCM, 24000, "audio/x")
    assert not valid_audio("bad!", 24000, RECORDING_TYPE)
    # Only the host's own decoder makes recordings: a tool's MP3 is not passed on.
    outcome = _normalize({"audio": [{"data": PCM, "media_type": RECORDING_TYPE}]})
    assert not outcome.audio and "omitted" in outcome.text
