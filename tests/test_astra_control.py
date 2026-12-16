"""Direct computer conversations: local, temporary and not a separate voice agent."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import Request

from app.api import computer_use, voice
from app.core import owner_auth, talk_control, voice_stream
from app.mcp.computer_use import abort, safety, scaling
from app.network import control as network

SID = "new-control"
MODEL = "gpt-6.3-astra"
ROW = {"id": SID, "profile_id": "main", "mode": "chat", "model": "prov:sub:" + MODEL}


@pytest.fixture
def local(monkeypatch):
    monkeypatch.setattr("app.core.desktop_feed._allowed", lambda *args: False)
    monkeypatch.setattr(talk_control, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(talk_control, "_call", None)
    monkeypatch.setattr(owner_auth.desktop_listener, "configured", lambda: False)
    monkeypatch.setattr(computer_use, "get_computer_use_enabled", lambda: True)
    monkeypatch.setattr(scaling, "computer_use_available", lambda: (True, ""))
    monkeypatch.setattr(safety, "ensure_started", lambda: True)
    monkeypatch.setattr(network, "owner_of", lambda row: row.get("owner_device_id"))
    req = Request({"type": "http", "scheme": "http", "path": "/", "shuffle.ingress": "local",
                   "client": ("127.0.0.1", 1234), "headers": [(b"host", b"localhost"), (b"origin", b"http://localhost")]})
    req.state.auth_token = "local-owner"
    from app.core import session_orchestration
    from app.core.config import settings
    from app.db import turns
    monkeypatch.setattr(session_orchestration, "_principal", lambda sid: {"kind": "admin", "principal_id": "install"})
    monkeypatch.setattr(turns, "get_live_turn", lambda sid: None)
    monkeypatch.setattr(turns, "get_latest_turn", lambda sid: None)
    monkeypatch.setattr(voice.database, "get_session", lambda sid: dict(ROW, instance_id=settings.effective_instance_id))
    monkeypatch.setattr(voice.database, "resolve_model_provider", lambda pid: {"provider_type": "chatgpt", "id": pid})
    monkeypatch.setattr(voice, "_require_voice_enabled", AsyncMock(return_value={"voice_max_call_minutes": 1}))
    abort.resume(SID)
    yield req
    if talk_control._call:
        talk_control._call.close()
    abort.resume(SID)


@pytest.mark.asyncio
async def test_fresh_chat_direct_no_second_provider(local, monkeypatch):
    from app.db import sessions
    saved = {}
    monkeypatch.setattr(sessions, "set_session_voice_binding", lambda sid, cfg: saved.update(cfg))
    bind = AsyncMock(side_effect=AssertionError("unnecessary voice provider"))
    monkeypatch.setattr(voice, "_bind_new_call", bind)
    await talk_control.start(local, ROW)
    talk_control._call.close()
    result = await voice.prepare_voice_attachment(local, SID, voice.VoiceAttachRequest(computer_control=True))
    assert result.client_secret == "" and result.model == MODEL
    assert saved["model"] == MODEL and saved["provider_id"] == "sub"
    assert saved["conversation_surface"]
    assert not talk_control._call
    bind.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_provider_must_be_selected_subscription(local, monkeypatch):
    from app.core import astra_control
    assert await astra_control.binding(dict(ROW, model="some-other-model")) is None
    monkeypatch.setattr(voice.database, "resolve_model_provider", lambda pid: {"provider_type": "openai"})
    assert await astra_control.binding(ROW) is None
    assert await astra_control.binding(dict(ROW, model=MODEL)) is None


async def direct(local, monkeypatch):
    from app.core import astra_control, provider_agent, session_runtime, turn_manager, voice_remote
    ws = SimpleNamespace(send_json=AsyncMock(), close=AsyncMock())
    call = astra_control.ComputerStream(ws, ROW, await astra_control.binding(ROW), "", 1, caller="authenticated")
    call.lease = await talk_control.start(local, ROW)
    call.lease.direct = True
    call.connected = True
    monkeypatch.setitem(voice_stream.calls, SID, call)
    monkeypatch.setattr(voice_remote, "owner_of", lambda row: None)
    monkeypatch.setattr(session_runtime, "try_steer_pending", AsyncMock(return_value=0))
    monkeypatch.setattr(provider_agent, "validate_provider_model", lambda *a, **k: SimpleNamespace(ok=True))
    monkeypatch.setattr(turn_manager, "submit_async", AsyncMock(side_effect=["first", "second"]))
    monkeypatch.setattr(turn_manager, "wait_settled", AsyncMock(side_effect=AssertionError("blocked on last reply")))
    return call


@pytest.mark.asyncio
async def test_pcm_reader_admits_and_interrupts_during_a_running_turn(local, monkeypatch):
    from app.core import astra_control as direct_pc, turn_manager
    call = await direct(local, monkeypatch)
    sound = b"\x10\x08" * 4800
    silence = bytes(direct_pc.END_GAP)
    await call.receive_pcm(silence)
    assert call.lease.revision == 0
    await call.receive_pcm(sound)
    assert not call.delegation_task
    await call.receive_pcm(silence)
    await call.delegation_task
    assert not call.failed.is_set() and call.lease.pending == {"first": 1}
    payload = turn_manager.submit_async.call_args.kwargs
    assert payload["prompt"] == direct_pc.MARKER
    assert payload["overrides"]["provider"] == "sub"
    assert "audio" not in payload["payload"]
    runtime = SimpleNamespace(session_id=SID, turn_id="first")
    token = talk_control.bind(runtime)
    try:
        permit = runtime.talk_permit
        assert permit.paused
        permit.heard(1)
        assert not permit.paused
        await call.receive_pcm(sound)
        assert permit.paused
        await call.receive_pcm(silence)
        await call.delegation_task
        assert call.lease.pending == {"second": 2}
        talk_control.delivered(runtime, "second")
        assert permit.paused
        permit.heard(1)
        assert permit.paused
        permit.heard(2)
        assert not permit.paused
        await call.close()
        assert permit.paused and not call.clips
    finally:
        talk_control.unbind(token)


@pytest.mark.asyncio
async def test_disconnect_during_an_utterance_discards_it(local, monkeypatch):
    from app.core import turn_manager
    call = await direct(local, monkeypatch)
    call.websocket.receive = AsyncMock(side_effect=[{"type": "websocket.receive", "bytes": b"\x10\x00" * 3200},
                                                   {"type": "websocket.disconnect"}])
    await asyncio.wait_for(call.run(), 2)
    assert call.closed and not call.buffer and not talk_control._call
    assert call.websocket.send_json.await_args.args[0]["type"] == "ready"
    turn_manager.submit_async.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["control", "ordinary", "resume", "changed"])
async def test_stored_binding_cannot_start_without_control(local, monkeypatch, case):
    from fastapi import WebSocket
    from app.core import astra_control
    from app.core.config import settings
    binding = await astra_control.binding(ROW)
    row = dict(ROW, instance_id=settings.effective_instance_id, voice_config=binding)
    if case == "changed":
        row["model"] = "another-model"
    monkeypatch.setattr(voice.database, "get_session", lambda _: row)
    monkeypatch.setattr("app.api.ws_auth.authenticate_websocket", AsyncMock(return_value=(True, None)))
    mint = AsyncMock(side_effect=AssertionError("Do not open a voice provider"))
    monkeypatch.setattr(voice, "_provider_api_key", mint)
    send = AsyncMock()
    ws = WebSocket(dict(local.scope, type="websocket", scheme="ws"),
                   receive=AsyncMock(side_effect=[{"type": "websocket.connect"}, {"type": "websocket.disconnect"}]),
                   send=send)
    ws.state.mobile_tool_principal = {"kind": "admin", "principal_id": "install"}
    await voice.voice_audio_socket(ws, SID, token=None, resume="1" if case == "resume" else None,
                                   computer_control=None if case == "ordinary" else "1")
    events = [item.args[0] for item in send.await_args_list]
    if case == "control":
        assert events[0]["type"] == "websocket.accept"
        assert MODEL in events[1]["text"]
    else:
        assert events[0]["type"] == "websocket.close" and events[0]["code"] >= 4400
    assert not talk_control._call and SID not in voice_stream.calls
    mint.assert_not_awaited()


@pytest.mark.asyncio
async def test_browser_hangover_does_not_add_a_second_silence_wait(local, monkeypatch):
    from app.core.astra_control import BYTES_PER_MS
    call = await direct(local, monkeypatch)
    # The page passes 600ms of real room noise after the last loud block.
    # A shorter natural pause inside a sentence should stay in the clip.
    speech = b"\x00\x08" * 480
    quiet = b"\x05\x00" * 480
    for frame in [speech] * 12 + [quiet] * 10 + [speech] * 8:
        await call.receive_pcm(frame)
    assert not call.delegation_task
    for _ in range(25):
        await call.receive_pcm(quiet)
    assert call.delegation_task is not None
    await call.delegation_task
    assert call.lease.revision == 1 and len(call.clips) == 1
    assert 600 * BYTES_PER_MS <= len(call.clips[0][1]) < 1100 * BYTES_PER_MS
    await call.close()


@pytest.mark.asyncio
async def test_speech_and_current_screen_reach_only_the_active_request(local, monkeypatch):
    import base64
    from fluid.engine.native import NativeLoop
    from fluid.messages import Message, Text
    from fluid.providers.base import ProviderRequest
    from fluid.providers.openai_responses.serialize import build_request_body
    from fluid.store.base import MemoryStore
    from app.core import astra_control as pc

    call = await direct(local, monkeypatch)
    monkeypatch.setattr("app.core.desktop_feed._allowed", lambda *args: True)
    frames = iter([b"initial", b"menu opened", b"menu opened", b"initial", b"moved"])
    monkeypatch.setattr("app.core.desktop_feed._capture", lambda *args: next(frames))
    monkeypatch.setattr(abort, "is_stopped", lambda *args: False)
    engine = NativeLoop(provider=SimpleNamespace(supports_input_audio=lambda m: m == MODEL),
                        store=MemoryStore(), model=MODEL)
    monkeypatch.setattr(engine, "registry", SimpleNamespace(get=lambda name: name == pc._SCREENSHOT))
    monkeypatch.setattr(engine, "_tool_wired", lambda name: name == pc._SCREENSHOT)
    engine.media_context = pc.media_source(engine, SID, "main", "sub")
    request = ProviderRequest(model=MODEL, messages=[Message("user", [Text(pc.MARKER)])])
    sound = b"\x00\x08" * (13 * 24000)
    await call.receive_pcm(sound)
    await call.receive_pcm(bytes(pc.END_GAP))
    await call.delegation_task
    runtime = SimpleNamespace(session_id=SID, turn_id="first")
    token = talk_control.bind(runtime)
    try:
        for expected in ([b"initial", b"menu opened", b"initial"], [b"initial", b"moved"]):
            for _ in range(4 if len(expected) == 3 else 1):
                await call.feed.sample()
            projected = await engine._with_request_media(request)
            parts = build_request_body(projected, input_audio=True)["input"][-1]["content"]
            audio = [base64.b64decode(x["audio_url"].split(",")[1]) for x in parts if x["type"] == "input_audio"]
            assert len(audio) == 2 and b"".join(audio).startswith(sound)
            assert [base64.b64decode(p["image_url"].split(",")[1])
                    for p in parts if p["type"] == "input_image"] == expected
            assert sum("Desktop at" in p.get("text", "") for p in parts) == len(expected)
            assert not runtime.talk_permit.paused and len(request.messages) == 1
        await call.receive_pcm(sound[:480])
        assert runtime.talk_permit.paused and await engine._with_request_media(request) is request
    finally:
        await call.close()
        talk_control.unbind(token)


@pytest.mark.asyncio
async def test_oversized_speech_never_dispatches_a_tail_and_call_recovers(local, monkeypatch):
    from app.core import astra_control as pc
    call = await direct(local, monkeypatch)
    speech = b"\x01\x07" * 2400
    for _ in range(255):
        await call.receive_pcm(speech)
    await call.receive_pcm(bytes(pc.END_GAP))
    assert not call.buffer and not call.delegation_task and not call.failed.is_set()
    await call.receive_pcm(speech)
    await call.receive_pcm(bytes(pc.END_GAP))
    await call.delegation_task
    assert call.lease.pending == {"first": 2}
    await call.close()


@pytest.mark.asyncio
async def test_typed_correction_preserves_lease_and_dedupes(local, monkeypatch):
    from app.core import turn_manager
    call = await direct(local, monkeypatch)
    event = '{"type":"input_text","id":"a","text":"Use blue instead"}'
    await call.receive_text(event)
    await call.receive_text(event)
    assert call.lease.revision == 1
    assert call.lease.pending == {"first": 1}
    assert turn_manager.submit_async.await_count == 1
    assert turn_manager.submit_async.call_args.kwargs["prompt"] == "Use blue instead"
    assert not turn_manager.submit_async.call_args.kwargs["payload"]["user_message_already_recorded"]
    await call.receive_text('{"type":"input_text","id":"b","text":"read","upload_paths":["x"]}')
    assert call.websocket.send_json.await_args.args[0]["type"] == "text.rejected"
    assert call.lease.revision == 1
    monkeypatch.setattr(voice_stream, "delegate_to_selected_model", AsyncMock(return_value="unavailable"))
    await call.receive_text('{"type":"input_text","id":"c","text":"rejected draft"}')
    assert call.websocket.send_json.await_args.args[0]["type"] == "text.rejected"
    assert all(text != "rejected draft" for _, text in call.clips)
    monkeypatch.setattr(voice_stream, "delegate_to_selected_model", AsyncMock(side_effect=ValueError("stopped")))
    await call.receive_text('{"type":"input_text","id":"d","text":"cancelled draft"}')
    assert call.websocket.send_json.await_args.args[0]["type"] == "text.rejected"
    assert not call.closed and all(text != "cancelled draft" for _, text in call.clips)
    await call.close()


@pytest.mark.asyncio
async def test_eligibility_separates_platform_from_setup(local, monkeypatch):
    monkeypatch.setattr(computer_use, "get_computer_use_enabled", lambda: False)
    info = await talk_control.capability(local)
    assert info["local_windows"] and not info["available"]
    monkeypatch.setattr(talk_control, "sys", SimpleNamespace(platform="linux"))
    assert not (await talk_control.capability(local))["local_windows"]


@pytest.mark.asyncio
async def test_background_producer_esc_and_end_release_frames(local, monkeypatch):
    from app.core import desktop_feed as video
    from fluid.messages import Image
    call = await direct(local, monkeypatch)
    monkeypatch.setattr(video, "PERIOD", 0.03)
    monkeypatch.setattr(video, "_allowed", lambda *a: True)
    loop = asyncio.get_running_loop()
    done = asyncio.Event()
    samples = []

    def capture(*args):
        samples.append(len(samples))
        if len(samples) == 8:
            loop.call_soon_threadsafe(done.set)
        return bytes([len(samples)])

    monkeypatch.setattr(video, "_capture", capture)
    task = asyncio.create_task(call.feed.run())
    try:
        await asyncio.wait_for(done.wait(), 2)
        talk_control.stop("escape")
        assert not await call.feed.take()
        await call.feed.sample()
        assert not call.feed.frames
        call.lease.pause()
        await call.feed.sample()
        assert len([item for item in await call.feed.take() if isinstance(item, Image)]) == 1
        monkeypatch.setattr(video, "_allowed", lambda *a: False)
        assert not await call.feed.take() and not call.feed.frames
    finally:
        await call.close()
        await asyncio.wait_for(task, 2)
    assert not call.feed.frames and not await call.feed.take()


@pytest.mark.asyncio
async def test_display_feed_and_input_never_block_each_other(local, monkeypatch):
    import sys
    import threading
    from unittest.mock import MagicMock
    from app.core import desktop_feed as video

    call = await direct(local, monkeypatch)
    source = MagicMock()
    source.monitors = [{}, {"left": 0, "top": 0}]
    monkeypatch.setitem(sys.modules, "mss", SimpleNamespace(mss=lambda: MagicMock(__enter__=lambda self: source)))
    monkeypatch.setattr(scaling, "_ensure_dpi_awareness", lambda: None)
    monkeypatch.setattr(video, "_allowed", lambda *a: True)
    monkeypatch.setattr(video, "_jpeg", lambda raw: raw)
    entered, finish = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def grab(region):
        loop.call_soon_threadsafe(entered.set)
        assert finish.wait(timeout=3)
        return b"before"

    source.grab.side_effect = grab
    capture = asyncio.create_task(call.feed.sample())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        # The SDK and release_control both fail immediately if this is busy.
        acquired = safety.DESKTOP_LOCK.acquire(blocking=False)
        if acquired:
            safety.DESKTOP_LOCK.release()
    finally:
        finish.set()
        await capture
    source.grab.side_effect = None
    source.grab.return_value = b"during"
    with safety.DESKTOP_LOCK:
        await asyncio.wait_for(call.feed.sample(), 2)
    try:
        assert (acquired, [data for _, data in call.feed.frames]) == (True, [b"before", b"during"])
    finally:
        await call.close()


@pytest.mark.asyncio
async def test_feed_encodes_primary_and_bounds_window_and_tokens(local, monkeypatch):
    from app.core import desktop_feed as video
    from fluid.messages import Image
    import base64
    import sys
    import time
    import io
    from PIL import Image as PilImage
    from unittest.mock import MagicMock

    call = await direct(local, monkeypatch)
    monkeypatch.setattr(video, "_allowed", lambda *a: True)
    primary = {"left": 0, "top": 0, "width": 1200, "height": 800}
    source = MagicMock()
    source.monitors = [{}, {"left": -600, "top": 0}, primary]
    source.grab.return_value = SimpleNamespace(width=1200, height=800, raw=bytearray(b"\x00\x00\xff\x00" * 960000))
    monkeypatch.setitem(sys.modules, "mss", SimpleNamespace(mss=lambda: MagicMock(__enter__=lambda self: source)))
    monkeypatch.setattr(scaling, "_ensure_dpi_awareness", lambda: None)
    jpeg = await asyncio.to_thread(video._capture, SID, "main", lambda: True)
    source.grab.assert_called_once_with(primary)
    with PilImage.open(io.BytesIO(jpeg)) as image:
        assert image.height <= 480 and image.width <= 768 and image.getpixel((0, 0))[0] > 240
    frames = iter(bytes([i]) for i in range(28))
    monkeypatch.setattr(video, "_capture", lambda *a: next(frames))
    for _ in range(28):
        await call.feed.sample()
    assert len(call.feed.frames) == 20
    parts = [base64.b64decode(p.data) for p in await call.feed.take() if isinstance(p, Image)]
    assert len(parts) == 4 and parts == sorted(parts) and parts[-1] == bytes([27])
    call.feed.frames[-1] = (time.monotonic() - video.WINDOW - 1, b"expired")
    assert not await call.feed.take()
    await call.close()


@pytest.mark.asyncio
async def test_asides_retain_active_goal_but_escape_drops_it(local, monkeypatch):
    from app.core import astra_control as pc
    from fluid.messages import Audio
    import base64

    call = await direct(local, monkeypatch)
    call.lease.pause()
    call.remember_input(b"goal")
    call.lease.submitted("one", 1)
    runtime = SimpleNamespace(session_id=SID, turn_id="one")
    token = talk_control.bind(runtime)
    try:
        for i in range(6):
            call.lease.pause()
            call.remember_input(bytes([i, 0]))
            call.lease.submitted(str(i), call.lease.revision)
            talk_control.delivered(runtime, str(i))
        engine = SimpleNamespace(provider=SimpleNamespace(supports_input_audio=lambda m: True),
                                 registry=SimpleNamespace(get=lambda name: None))
        blocks = await pc.media_source(engine, SID, "main", "sub")(SimpleNamespace(model=MODEL))
        data = [base64.b64decode(b.data) for b in blocks if isinstance(b, Audio)]
        assert data[0] == b"goal" and len(data) == 4 and data[-1] == bytes([5, 0])
        assert "continue any unfinished task" in pc.MARKER
        monkeypatch.setattr(abort, "request_stop", lambda *a, **k: None)
        talk_control.stop("escape")
        call.lease.pause()
        call.remember_input(b"next")
        assert len(call.clips) == 1 and call.anchor[1] == b"next"
    finally:
        await call.close()
        talk_control.unbind(token)
