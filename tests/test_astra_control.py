"""Direct computer conversations: local, temporary and not a separate voice agent."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, Request

from app.api import computer_use, voice
from app.core import owner_auth, talk_control, voice_stream
from app.mcp.computer_use import abort, safety, scaling
from app.network import control as network

SID = "new-control"
MODEL = "gpt-6.3-astra"
ROW = {"id": SID, "profile_id": "main", "mode": "chat", "model": "prov:sub:" + MODEL}


@pytest.fixture
def local(monkeypatch):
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
    with pytest.raises(HTTPException, match="ChatGPT subscription"):
        await astra_control.binding(ROW)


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
    from app.core.provider import delegated_saved_rules
    from app.mcp.computer_use import windows

    call = await direct(local, monkeypatch)
    monkeypatch.setattr(delegated_saved_rules, "saved_rule_decision", lambda *args: None)
    monkeypatch.setattr(windows, "input_desktop_locked", lambda: False)
    frames = iter([b"initial", b"moved"])
    monkeypatch.setattr(scaling.DisplayManager, "capture", lambda self: (next(frames), {}))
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
        for screen in (b"initial", b"moved"):
            projected = await engine._with_request_media(request)
            parts = build_request_body(projected, input_audio=True)["input"][-1]["content"]
            audio = [base64.b64decode(x["audio_url"].split(",")[1]) for x in parts if x["type"] == "input_audio"]
            assert len(audio) == 2 and b"".join(audio).startswith(sound)
            assert base64.b64decode(parts[-1]["image_url"].split(",")[1]) == screen
            assert not runtime.talk_permit.paused and len(request.messages) == 1
        await call.receive_pcm(sound[:480])
        assert runtime.talk_permit.paused and await engine._with_request_media(request) is request
    finally:
        await call.close()
        talk_control.unbind(token)
