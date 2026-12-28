"""Talk & control: real voice event readers and handoffs with no live devices or providers."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from app import core
from app.api import voice
from app.core import (
    api_user_scope,
    session_runtime,
    turn_manager,
    voice_bridge,
    voice_remote,
    voice_stream,
)
from app.core.session_modes import CALLER_AUTHENTICATED
from app.core.voice_codex import CodexVoiceStream
from app.core.voice_codex_transport import incoming_event
from app.core.voice_grok import GrokVoiceStream
from app.core.voice_models import CODEX_MODEL, GROK_MODEL, LIVE_MODEL
from app.db import database


class Lease:
    revision = 0
    closed = False
    instructions = "Only this spoken turn."

    def __init__(self):
        self.events = []

    def pause(self, *, began=True):
        self.revision += 1

    def continue_work(self, revision):
        self.events.append(("continue", revision))

    def close(self):
        self.closed = True

    def require_current(self, revision):
        if self.closed or revision != self.revision:
            raise ValueError("stale speech")

    def submitted(self, turn_id, revision):
        self.require_current(revision)
        self.events.append((turn_id, revision))


def socket():
    return SimpleNamespace(accept=AsyncMock(), close=AsyncMock(), send_json=AsyncMock(),
                           state=SimpleNamespace(), cookies={}, scope={"type": "websocket"})


def stream(cls=voice_stream.VoiceStream, model=LIVE_MODEL):
    call = cls(socket(), {"id": "chat"}, {"model": model, "voice": "marin", "conversation_surface": True},
               "unused", 1, caller=CALLER_AUTHENTICATED)
    call.lease = Lease()
    call.flush = AsyncMock()
    call.send = AsyncMock()
    return call


async def frames(*events):
    for event in events:
        yield json.dumps(event)


@pytest.fixture
def delegate(monkeypatch):
    handoff = AsyncMock(return_value="")
    monkeypatch.setattr(voice_stream, "delegate_to_selected_model", handoff)
    return handoff


@pytest.mark.parametrize("late", ["Yeah.", "How’s it going?"])
async def test_old_caption_cannot_release_a_newer_microphone_hold(late):
    call = stream()
    for _ in range(2):
        call.count_mic(b"\x01\x00" * 50)
        call.count_mic(bytes(100))
    deadline = call._control_wait_until
    assert deadline > 0
    await call.caption("user", late)
    call._settle_control(call.lease.revision)
    assert not call.lease.events
    assert call._control_wait_until >= deadline
    if late.endswith("?"):
        call.progress = SimpleNamespace(submitted=AsyncMock())
        call.settling = ["status"]
        call.settle_speech = AsyncMock()
        call.answer_status = AsyncMock()
        await call.dispatch_when_settled()
        call.answer_status.assert_awaited_once()
        call._settle_control(call.lease.revision)
        assert not call.lease.events
        call.progress = None
    await call.caption("user", " No, wait, don't save.")
    call._control_wait_until = 0.0
    call._settle_control(call.lease.revision)
    assert not call.lease.events
    await call.close()


async def test_control_does_not_treat_late_transcript_as_noise():
    call = stream()
    call.count_mic(b"\x01\x00" * 50)
    call.count_mic(bytes(100))
    await call.caption("assistant", "Sure.")
    onset = call.lease.revision
    call._settle_control(onset)
    assert not call.lease.events
    await call.caption("user", "No, use the other folder.")
    call._settle_control(onset)
    call._settle_control(call.lease.revision)
    assert not call.lease.events
    await call.close()


@pytest.mark.parametrize("follow_up", ["Yeah.", "How’s it going?"])
async def test_confirmation_does_not_unpause_an_earlier_correction(delegate, follow_up):
    call = stream()
    await call.caption("user", "Move it to the other folder.")
    await call.caption("assistant", "The other folder?")
    await call.caption("user", follow_up)
    call._settle_control(call.lease.revision)
    assert not call.lease.events
    call.progress = SimpleNamespace(submitted=AsyncMock())
    call.settling = ["confirm"]
    call.settle_speech = AsyncMock()
    await call.dispatch_when_settled()
    assert "Move it" in delegate.await_args.args[1]
    assert not call.lease.events
    await call.close()


@pytest.mark.parametrize("progress", [True, False])
async def test_stream_only_real_speech_interrupts_and_carries_control(delegate, progress):
    call = stream()
    call.count_mic(bytes(100))
    await call.caption("assistant", "Working.")
    await call.caption("user", "Hmm.")
    await call.receive_text(json.dumps({"type": "input_text", "id": "draft", "text": "Typed"}))
    await call.delegation_task
    assert call.lease.revision == 0
    assert "lease" not in delegate.await_args.kwargs
    call.count_mic(b"\x01\x00" * 50)
    assert call.lease.revision == 1
    await call.caption("user", "Switch to the editor instead.")
    assert call.lease.revision > 1
    if progress:
        call.progress = SimpleNamespace(submitted=AsyncMock())
    call.settling = ["handoff"]
    call.settle_speech = AsyncMock()
    await call.dispatch_when_settled()
    assert delegate.await_count == 2
    assert delegate.await_args.kwargs["lease"] is call.lease
    assert delegate.await_args.kwargs["caller"] == CALLER_AUTHENTICATED
    assert "Typed" not in delegate.await_args.args[1]
    await call.close()
    assert call.lease.closed


async def test_grok_vad_and_check_work_conversion(delegate):
    call = stream(GrokVoiceStream, GROK_MODEL)
    call.upstream = frames(
        {"type": "input_audio_buffer.speech_started", "item_id": "a"},
        {"type": "input_audio_buffer.speech_started", "item_id": "b"},
        {"type": "conversation.item.input_audio_transcription.completed", "item_id": "a", "transcript": "Old"},
        {"type": "conversation.item.input_audio_transcription.completed", "item_id": "b", "transcript": "Switch apps"},
    )
    async for raw in call.upstream_frames():
        assert call.lease.revision == 2
        await call.caption("user", json.loads(raw)["delta"])
    call.wire = call.request_speech = AsyncMock()
    await call.convert_check_work("check", call.upstream)
    await call.delegation_task
    assert delegate.await_args.kwargs["lease"] is call.lease
    assert delegate.await_args.kwargs["spoken"] == "Switch apps"


async def test_codex_caption_and_provider_loss(delegate):
    call = stream(CodexVoiceStream, CODEX_MODEL)
    call.upstream = frames(incoming_event({"type": "input_transcript.added", "item": {"text": "Open editor"}}))
    await call.receive_upstream()
    assert call.lease.revision == 1
    assert call.lease.closed
    await call.run_delegation("late")
    delegate.assert_not_awaited()


async def test_stream_run_does_not_reconnect_on_provider_loss(monkeypatch):
    call = stream()
    pending = asyncio.Event()
    progress = SimpleNamespace(open=AsyncMock(), run=pending.wait, close=Mock())
    monkeypatch.setattr("app.core.voice_progress.VoiceProgress", Mock(return_value=progress))
    monkeypatch.setattr(database, "set_session_active", Mock())
    call.open_upstream = AsyncMock(return_value=SimpleNamespace(close=AsyncMock()))
    call.live_history = AsyncMock(return_value=[])
    call.start_live = AsyncMock()
    call.websocket.receive = pending.wait
    call.upstream_frames = lambda: frames({"type": "session.closed", "reason": "connection_lost"})
    call.reconnect_reason = Mock(return_value="lost")
    await asyncio.wait_for(call.run(), timeout=3)
    assert [c.args[0]["type"] for c in call.websocket.send_json.await_args_list] == ["ready", "ended"]
    call.reconnect_reason.assert_not_called()
    assert call.lease.closed and call.finished.is_set()


async def test_stream_interrupted_before_flush_cannot_rearm(delegate):
    call = stream()
    await call.caption("user", "Open editor")
    call.flush.side_effect = lambda **kw: call.count_mic(b"\x01\x00")
    await call.run_delegation("old")
    delegate.assert_not_awaited()
    call.websocket.receive = AsyncMock(return_value={"type": "websocket.disconnect"})
    await call.receive_browser()
    assert call.lease.closed


def bridge():
    call = voice_bridge.VoiceBridge("chat", "rtc", api_key="unused", model="gpt-realtime", max_call_minutes=1,
                                    conversation_surface=True, caller=CALLER_AUTHENTICATED, lease=Lease())
    call._send_call_output = AsyncMock()
    call._record_tool_exchange = AsyncMock()
    call._flush_exchange = AsyncMock()
    call._persist_usage = AsyncMock()
    return call


async def microphone(call, item="audio"):
    await call._handle_event({"type": "input_audio_buffer.speech_started", "item_id": item})
    await call._handle_event({"type": "input_audio_buffer.committed", "item_id": item})
    await call._handle_event({"type": "response.created", "response": {"id": "response-" + item}})


@pytest.mark.parametrize("fallback", [True, False])
async def test_sideband_matches_one_audio_response_even_if_transcript_arrives_late(delegate, fallback):
    call = bridge()
    await microphone(call)
    assert call.lease.revision == 1
    tool = {"call_id": "submit", "name": "submit_to_chat", "arguments": '{"request":"Model summary"}'}
    if fallback:
        response = {"id": "response-audio", "output": [{"type": "function_call", **tool}]}
        await call._handle_event({"type": "response.done", "response": response})
    else:
        await call._handle_event({"type": "response.function_call_arguments.done",
                                  "response_id": "response-audio", **tool})
    await call._handle_event({"type": "conversation.item.input_audio_transcription.completed",
                              "item_id": "audio", "transcript": "Switch apps instead"})
    await asyncio.gather(*call._call_tasks)
    assert delegate.await_args.args == ("chat", "Switch apps instead")
    assert delegate.await_args.kwargs["lease"] is call.lease
    assert delegate.await_args.kwargs["caller"] == CALLER_AUTHENTICATED
    await call._handle_event({"type": "conversation.item.added", "item": {
        "id": "text", "role": "user", "content": [{"type": "input_text", "text": "Typed"}],
    }})
    await call._maybe_service_call("text", "submit_to_chat", tool["arguments"], "response-audio")
    assert "lease" not in delegate.await_args.kwargs
    assert call.lease.revision == 1


@pytest.mark.parametrize("late", [True, False])
async def test_only_current_unclaimed_status_response_resumes_desktop(late):
    call = bridge()
    await microphone(call, "old")
    await microphone(call, "new")
    await call._handle_event({"type": "response.done", "response": {"id": "response-old"}})
    assert not call.lease.events
    words = {"type": "conversation.item.input_audio_transcription.completed",
             "item_id": "new", "transcript": "How's it going?"}
    done = {"type": "response.done", "response": {"id": "response-new"}}
    await call._handle_event(done if late else words)
    assert not call.lease.events
    await call._handle_event(words if late else done)
    assert call.lease.events == [("continue", 2)]


async def test_late_sideband_response_cannot_borrow_a_new_speech_revision(delegate):
    call = bridge()
    await microphone(call, "old")
    await microphone(call, "new")
    for item in ("new", "old"):
        await call._handle_event({"type": "conversation.item.input_audio_transcription.completed",
                                  "item_id": item, "transcript": item + " instruction"})
    await call._maybe_service_call("a", "submit_to_chat", '{"request":"Old"}', "response-old")
    delegate.assert_not_awaited()
    await call._maybe_service_call("b", "submit_to_chat", '{"request":"New"}', "response-new")
    assert delegate.await_args.args == ("chat", "new instruction")
    assert delegate.await_args.kwargs["lease"] is call.lease


async def test_sideband_interruption_during_flush_and_provider_disconnect(delegate):
    call = bridge()
    await microphone(call)
    await call._handle_event({"type": "conversation.item.input_audio_transcription.completed",
                              "item_id": "audio", "transcript": "Open editor"})
    call._flush_exchange.side_effect = lambda usage: call.lease.pause()
    await call._maybe_service_call("id", "submit_to_chat", '{"request":"Open editor"}', "response-audio")
    delegate.assert_not_awaited()
    call._ws = frames()
    await call._read_loop()
    assert call.lease.closed


async def test_sideband_replacement_hangup_and_failed_setup(monkeypatch):
    registry = voice_bridge.VoiceCallRegistry()
    monkeypatch.setattr(voice_bridge.VoiceBridge, "start", AsyncMock())
    monkeypatch.setattr(voice_bridge.VoiceBridge, "_settle_usage", AsyncMock())
    options = {"api_key": "unused", "model": "gpt-realtime", "max_call_minutes": 1, "conversation_surface": True}
    old, new, failed = Lease(), Lease(), Lease()
    first = await registry.attach("chat", "first", **options, lease=old)
    await registry.attach("chat", "second", **options, lease=new)
    await first.stop()
    assert old.closed and not new.closed
    await registry.detach("chat")
    assert new.closed
    monkeypatch.setattr(voice_bridge.VoiceBridge, "start", AsyncMock(side_effect=OSError))
    with pytest.raises(OSError):
        await registry.attach("chat", "third", **options, lease=failed)
    assert failed.closed


@pytest.mark.parametrize("interrupt", [None, "before", "during", "remote", "upload"])
async def test_delegate_pins_revision_across_admission_and_binds_before_steer(monkeypatch, interrupt):
    lease = Lease()
    lease.pause()
    row = {"id": "chat", "mode": "chat", "profile_id": "profile", "model": "model"}

    def load(sid):
        if interrupt == "before":
            lease.pause()
        return row

    async def submit(*args, **kwargs):
        assert kwargs["caller"] == CALLER_AUTHENTICATED
        assert kwargs["payload"][voice_stream.VOICE_INSTRUCTIONS].endswith(lease.instructions)
        json.dumps(kwargs)  # No lease, transport, or permission object in durable data.
        lease.events.append("submit")
        if interrupt == "during":
            lease.pause()
        return "turn"

    monkeypatch.setattr(database, "get_session", load)
    monkeypatch.setattr(api_user_scope, "session_api_user_id", lambda row: None)
    monkeypatch.setattr(voice_remote, "owner_of", lambda row: "peer" if interrupt == "remote" else None)
    monkeypatch.setattr(turn_manager, "submit_async", submit)
    monkeypatch.setattr(session_runtime, "try_steer_pending",
                        AsyncMock(side_effect=lambda sid: lease.events.append("steer")))
    handoff = voice_stream.delegate_to_selected_model(
        "chat", "Open editor", on_submitted=AsyncMock(), caller=CALLER_AUTHENTICATED,
        lease=lease, uploads={} if interrupt == "upload" else None,
    )
    if interrupt:
        with pytest.raises(ValueError):
            await handoff
        assert lease.events == (["submit"] if interrupt == "during" else [])
    else:
        assert await handoff == ""
        assert lease.events == ["submit", ("turn", 1), "steer"]


@pytest.fixture
def routes(monkeypatch):
    row = {"id": "chat", "mode": "chat", "voice_config": {
        "model": LIVE_MODEL, "conversation_surface": True, "voice": "marin", "provider_id": "voice",
    }}
    control = SimpleNamespace(start=AsyncMock(return_value=Lease()), capability=AsyncMock(return_value={"ok": True}),
                              local_owner=Mock(return_value=True))
    monkeypatch.setattr(core, "talk_control", control, raising=False)
    monkeypatch.setattr(voice, "_require_voice_enabled", AsyncMock(return_value={"voice_max_call_minutes": 5}))
    monkeypatch.setattr(voice, "_load_voice_session", AsyncMock(return_value=row))
    monkeypatch.setattr(voice, "_require_voice_session", AsyncMock(return_value=row))
    monkeypatch.setattr(voice, "_check_voice_session_access", Mock())
    monkeypatch.setattr(voice, "_reject_when_capped", Mock())
    monkeypatch.setattr(voice, "_resolve_provider_row", Mock(return_value={}))
    monkeypatch.setattr(voice, "_provider_api_key", AsyncMock(return_value="unused"))
    monkeypatch.setattr(voice, "_request_caller", lambda request: CALLER_AUTHENTICATED)
    monkeypatch.setattr(voice, "get_api_user_from_request", lambda request: None)
    monkeypatch.setattr(voice_bridge, "_profile_prompt", lambda row: "")
    monkeypatch.setattr("app.api.ws_auth.authenticate_websocket", AsyncMock(return_value=(True, None)))
    return row, control


@pytest.mark.parametrize("case", ["deny", "resume", "legacy", "setup", "ordinary", "allowed"])
async def test_audio_admission_before_ready_and_socket_cleanup(routes, monkeypatch, case):
    row, control = routes
    ws = socket()
    if case == "deny":
        control.start.side_effect = HTTPException(403, "Unavailable")
    if case == "legacy":
        row["mode"] = "voice"
    if case == "setup":
        ws.accept.side_effect = RuntimeError("socket lost")
    seen = []

    async def run(call):
        control.local_owner.assert_called_once_with(ws)
        assert call.local_desktop_owner is True
        seen.append(call.lease)

    monkeypatch.setattr(voice_stream.VoiceStream, "run", run)
    serve = voice.voice_audio_socket(ws, "chat", token=None, resume="1" if case == "resume" else None,
                                     computer_control=None if case == "ordinary" else "1")
    if case == "setup":
        with pytest.raises(RuntimeError, match="socket lost"):
            await serve
    else:
        await serve
    if case in ("deny", "resume", "legacy"):
        ws.accept.assert_not_awaited()
        ws.close.assert_awaited_once()
    assert "chat" not in voice_stream.calls
    if case in ("ordinary", "resume", "legacy"):
        control.start.assert_not_awaited()
    else:
        control.start.assert_awaited_once_with(ws, row)
    if case in ("setup", "allowed"):
        assert control.start.return_value.closed
    assert seen == {"allowed": [control.start.return_value], "ordinary": [None]}.get(case, [])


@pytest.mark.parametrize("case", ["control", "ordinary"])
async def test_live_12_pc_control_keeps_the_plain_socket_without_video(routes, monkeypatch, case):
    """An API-key GPT-Live-1.2 control call never gets the WebRTC video transport,
    even where it could run, and ignores video messages a client forges."""
    from app.core import voice_dependencies, voice_endpoints, voice_live_rtc
    from app.core.voice_models import LIVE_12_MODEL
    row, control = routes
    row["voice_config"]["model"] = LIVE_12_MODEL
    monkeypatch.setattr(voice_endpoints, "live_rtc_url", lambda: "https://api.example.invalid/v1/live/sessions")
    monkeypatch.setattr(voice_dependencies, "availability", lambda: (True, None))
    monkeypatch.setattr(voice_live_rtc, "h264_encoder_available", lambda: True)
    ws = socket()
    seen = []

    async def run(call):
        seen.append((type(call), call.lease, call.video))
        await call.receive_text(json.dumps({"type": "video.start", "source": "screen"}))
        await call.receive_text(json.dumps({"type": "video.frame", "data": "AAAA"}))
        await call.receive_text(json.dumps({"type": "video.stop"}))

    monkeypatch.setattr(voice_stream.VoiceStream, "run", run)
    await voice.voice_audio_socket(ws, "chat", token=None, resume=None,
                                   computer_control="1" if case == "control" else None)
    ws.accept.assert_awaited_once()
    [(cls, lease, video)] = seen
    statuses = [c.args[0] for c in ws.send_json.call_args_list if c.args[0].get("type") == "video"]
    if case == "control":
        assert cls is voice_stream.VoiceStream and lease is control.start.return_value
        assert video is None and statuses == []
    else:
        # The same engine without PC control does get the video transport.
        assert cls is voice_live_rtc.LiveRtcVoiceStream and lease is None and video is not None
        assert statuses and all(s["state"] != "sharing" for s in statuses)
    assert "chat" not in voice_stream.calls


@pytest.mark.parametrize("enabled", [True, False])
async def test_http_control_opt_in_and_attach_failure(routes, monkeypatch, enabled):
    row, control = routes
    row["voice_config"]["model"] = "gpt-realtime"
    request = socket()
    assert await voice.computer_control_capability(request) == {"ok": True}
    control.capability.assert_awaited_once_with(request)
    control.start.assert_not_awaited()
    attach = AsyncMock()
    monkeypatch.setattr(voice_bridge.registry, "attach", attach)
    body = voice.VoiceCallRequest(call_id="rtc", **({"computer_control": True} if enabled else {}))
    response = await voice.attach_voice_call(request, "chat", body)
    assert response.ok
    control.local_owner.assert_called_once_with(request)
    assert attach.return_value.local_desktop_owner is True
    kwargs = attach.await_args.kwargs
    assert ("open_application" in kwargs["instructions_override"]) == enabled
    assert kwargs["caller"] == CALLER_AUTHENTICATED
    if enabled:
        control.start.assert_awaited_once_with(request, row)
        assert kwargs["lease"] is control.start.return_value and not kwargs["lease"].closed
        control.start.return_value = Lease()
        attach.side_effect = asyncio.CancelledError
        with pytest.raises(asyncio.CancelledError):
            await voice.attach_voice_call(request, "chat", body)
        assert control.start.return_value.closed
    else:
        assert kwargs["lease"] is None
        control.start.assert_not_awaited()
