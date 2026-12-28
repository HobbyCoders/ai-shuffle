"""Run chat's real approval callback, SDK, recorder and overlay with fake native devices."""
import asyncio
import json
import time
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.websockets import WebSocket

from app.api.chat_ws_handler import ChatWebSocketHandler
from app.core import (
    astra_control,
    chat_control,
    owner_auth,
    session_runtime,
    talk_control,
    voice_bridge,
    voice_models,
    voice_stream,
)
from app.core.agent_types import PermissionResultAllow, PermissionResultDeny
from app.core.pc_surface import DesktopSurface
from app.core.permission_handler import permission_handler
from app.core.voice_approval import SpokenApprovals
from app.mcp import computer_use_sdk as sdk
from app.mcp.computer_use import abort, access, activity, safety, scaling
from tests.core import test_computer_use_request_access_callback as permissions
from tests.mcp.test_computer_use_tools import desktop as desktop
from tests.mcp.test_computer_use_tools import payload

SID = "test"
ARGS = {"apps": ["Notepad"], "reason": "Edit the note"}
pytestmark = pytest.mark.asyncio


@pytest.fixture
def chat(desktop, monkeypatch):
    # The shared test monitor exposes RGB; the recorder also uses MSS's raw BGRX buffer.
    device = sys.modules["mss"].mss
    grab = device.grab

    def frame(self, region):
        image = grab(self, region)
        image.raw = bytes((150, 90, 40, 255)) * image.width * image.height
        return image

    monkeypatch.setattr(device, "grab", frame)
    access.revoke(SID)
    monkeypatch.setattr(permissions, "SID", SID)
    monkeypatch.setattr(talk_control, "_call", None)
    for module in (sdk, talk_control, chat_control):
        monkeypatch.setattr(module, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(owner_auth.desktop_listener, "configured", lambda: False)
    monkeypatch.setattr(scaling, "computer_use_available", lambda: (True, ""))
    monkeypatch.setattr(safety.Takeover, "start", lambda self: None)
    monkeypatch.setattr(safety.SafeInput, "sleep", lambda self, duration: self.check())
    monkeypatch.setattr("app.network.control.owner_of", lambda row: None)
    monkeypatch.setattr("app.api.computer_use.is_dedicated_desktop", lambda: False)
    monkeypatch.setattr("app.core.provider.delegated_saved_rules.saved_rule_decision", lambda *args: None)
    monkeypatch.setattr(chat_control.database, "get_session", lambda sid: {"id": sid, "mode": "code"})
    monkeypatch.setattr(voice_stream, "calls", {})
    monkeypatch.setattr(permission_handler, "respond", AsyncMock(return_value={"resolved": True}))
    monkeypatch.setattr(permission_handler, "get_pending_requests", lambda sid: [])
    runtime = session_runtime.SessionRuntime({"session_id": SID, "id": "turn"})
    monkeypatch.setitem(session_runtime._live_runtimes, SID, runtime)
    engine = SimpleNamespace(model="example", registry={"mcp__computer-use__" + name: tool
                                                        for name, tool in desktop.tools.items()},
                             _tool_wired=lambda name: True, ctx=SimpleNamespace(extra={}))
    surface = engine.ctx.extra["primary_turn_surface"] = DesktopSurface(SID, engine)
    monkeypatch.setattr(runtime, "_live_adapter", lambda: SimpleNamespace(_engine=engine))
    socket = WebSocket({"type": "websocket", "scheme": "ws", "path": "/", "shuffle.ingress": "local",
                        "client": ("127.0.0.1", 1234), "headers": [(b"host", b"localhost"), (b"origin", b"http://localhost")]},
                       AsyncMock(), AsyncMock())
    socket.state.mobile_tool_principal = {"kind": "admin", "principal_id": "install"}
    handler = SimpleNamespace(websocket=socket, api_user_id=None, device_id="desktop", send_json=AsyncMock(),
                              _may_act_on_session=AsyncMock(return_value=True), _network_owner=AsyncMock(return_value=None))
    token = talk_control.bind(runtime)
    try:
        yield SimpleNamespace(runtime=runtime, handler=handler, engine=engine, tools=desktop.tools, surface=surface)
    finally:
        talk_control.unbind(token)
        access.revoke(SID)


async def approve(chat, tmp_path, monkeypatch, *, voice=False, scope=True, deny=False):
    callback = await permissions._callback(tmp_path, "default")
    if voice:
        desk = SpokenApprovals(SID)
        voice_stream.calls[SID] = SimpleNamespace(lease=None, connected=True, local_desktop_owner=True,
                                                   progress=SimpleNamespace(approvals=desk))

    async def route(kwargs, handler):
        assert kwargs["title"] == chat_control.SCOPE
        if voice:
            assert chat_control.SCOPE in desk.offer(kwargs)
            desk.delivered(kwargs["request_id"])
            await desk.hear("yes")
        else:
            await ChatWebSocketHandler.handle_permission_response(chat.handler, {
                "request_id": kwargs["request_id"], "session_id": SID, "decision": "deny" if deny else "allow",
                "shown_scope": kwargs["title"] if scope else None,
            })
        assert talk_control.current(SID) is None
        return PermissionResultDeny() if deny else PermissionResultAllow()

    monkeypatch.setattr("app.core.provider_agent_approvals.route_permission", route)
    result = await callback(permissions.TOOL, ARGS, SimpleNamespace(tool_use_id="one", agent_id=None))
    allowed = not deny and scope and bool(chat.handler.websocket.state.mobile_tool_principal)
    assert result.behavior == ("allow" if allowed else "deny")
    if allowed:
        access.approve_request(SID)


async def test_code_mode_runs_the_approved_call_under_another_id(chat, tmp_path, monkeypatch):
    from fluid.tools.registry import current_tool_use_id

    await approve(chat, tmp_path, monkeypatch)
    token = current_tool_use_id.set("inner")
    try:
        result = await chat.tools["request_access"](ARGS)
    finally:
        current_tool_use_id.reset(token)
    assert payload(result)["granted_apps"] == ["Notepad"] and chat.surface.active()
    abort.stop_active()


async def test_an_unused_yes_dies_with_its_turn(chat, tmp_path, monkeypatch):
    """A call denied after its card must not leave a session-wide grant behind."""
    await approve(chat, tmp_path, monkeypatch)
    later = session_runtime.SessionRuntime({"session_id": SID, "id": "later"})
    monkeypatch.setattr(later, "_live_adapter", lambda: SimpleNamespace(_engine=chat.engine))
    monkeypatch.setitem(session_runtime._live_runtimes, SID, later)
    access.approve_request(SID)  # as Bypass, a rule or a hook lets the next call in
    result = await chat.tools["request_access"](ARGS)
    assert result["isError"] and not access.is_granted(SID) and chat.surface.active() is None


@pytest.mark.parametrize("voice", [False, True])
async def test_chat_task(chat, tmp_path, monkeypatch, voice):
    await approve(chat, tmp_path, monkeypatch, voice=voice)
    result = await chat.tools["request_access"](ARGS)
    assert payload(result)["granted_apps"] == ["Notepad"]
    permit = chat.surface.active()
    assert permit and not permit.paused and not access.is_granted(SID)
    assert activity.active_sessions() == [SID]
    task = permit.call.task
    if voice:
        assert voice_stream.calls[SID].lease is permit.call
    else:
        assert not voice_stream.calls
    await task.feed.sample()
    media = astra_control.media_source(chat.engine, SID, None, None)
    request = SimpleNamespace(model="example", messages=[])
    assert await media(request)
    result = await chat.tools["computer_batch"]({"app": "Notepad", "actions": [], "progress": "Checking the note"})
    assert not result.get("isError"), result
    assert talk_control.overlay_state()["response"] == "Checking the note"
    abort.stop_active()
    assert permit.paused and not await media(request)
    assert (await chat.tools["computer_batch"]({"actions": []}))["isError"]
    assert not access.is_granted(SID)


async def test_realtime_typed_correction_is_bound_to_its_response(chat, tmp_path, monkeypatch):
    await approve(chat, tmp_path, monkeypatch, voice=True)
    await chat.tools["request_access"](ARGS)
    permit = chat.surface.active()
    bridge = voice_bridge.VoiceBridge(SID, "rtc_1", api_key="unused", model="gpt-realtime-2",
                                      max_call_minutes=30, conversation_surface=True, lease=permit.call)
    bridge._send = bridge._flush_exchange = bridge._record_tool_exchange = AsyncMock()
    delegate = AsyncMock(return_value="")
    monkeypatch.setattr(voice_stream, "delegate_to_selected_model", delegate)

    async def typed(identity, text):
        item = {"id": identity, "role": "user", "content": [{"type": "input_text", "text": text}]}
        await bridge._handle_event({"type": "conversation.item.added", "item": item})

    await typed("note", "[agent update] checking progress")
    assert not permit.paused
    await typed("correction", "Use the second tab instead")
    assert permit.paused
    await bridge._handle_event({"type": "response.created", "response": {"id": "fresh"}})
    args = json.dumps({"request": "provider summary"})
    await bridge._maybe_service_call("old", "submit_to_chat", args, "stale")
    delegate.assert_not_awaited()
    await bridge._maybe_service_call("new", "submit_to_chat", args, "fresh")
    assert delegate.await_args.args[1] == "Use the second tab instead"
    assert delegate.await_args.kwargs["lease"] is permit.call
    permit.call.submitted("edit", permit.call.revision)
    talk_control.delivered(chat.runtime, "edit")
    assert not permit.paused and permit.call.need_view


async def test_typed_correction_during_talk_keeps_the_task(chat, tmp_path, monkeypatch):
    await approve(chat, tmp_path, monkeypatch, voice=True)
    await chat.tools["request_access"](ARGS)
    permit = chat.surface.active()
    permit.call.takeover(permit.revision)
    call = voice_stream.VoiceStream(
        SimpleNamespace(send_json=AsyncMock()), {"id": SID, "profile_id": "main"},
        {"model": voice_models.LIVE_MODEL, "voice": "marin", "conversation_surface": True}, "unused", 1,
    )
    call.lease = permit.call
    call.connected = True
    call.flush = call.send = call.caption = AsyncMock()
    call.progress = None
    delegate = AsyncMock(return_value="Acknowledged")
    monkeypatch.setattr(voice_stream, "delegate_to_selected_model", delegate)
    await asyncio.sleep(.02)  # one tick of the Windows clock
    await call.receive_text(json.dumps({"type": "input_text", "text": "Use red instead", "id": "red"}))
    permit.call.touched = time.time() + 1  # back on the mouse after pressing Enter
    await call.delegation_task
    assert delegate.await_args.kwargs.get("lease") is permit.call
    permit.call.submitted("red", permit.call.revision, delegate.await_args.kwargs["given"])
    assert permit.paused and not talk_control.separate(chat.runtime, "red")
    talk_control.delivered(chat.runtime, "red")
    assert not permit.paused and permit.call.need_view


async def test_takeover_needs_person_entered_correction(chat, tmp_path, monkeypatch):
    await approve(chat, tmp_path, monkeypatch)
    await chat.tools["request_access"](ARGS)
    permit = chat.surface.active()
    permit.call.takeover(permit.revision)
    assert permit.paused and "chat" in talk_control.overlay_state()["response"]
    row = {"source": "user", "id": "correct", "prompt": "Use red instead"}
    assert chat.runtime._steer_refusal(row, guarded_now=False)
    talk_control.delivered(chat.runtime, row["id"], row=row)
    assert permit.paused
    row["payload"] = {"person_entered": True, "owner_message_at": time.time() + 1}
    assert not chat.runtime._steer_refusal(row, guarded_now=False)
    talk_control.delivered(chat.runtime, "other", row=row)
    assert permit.paused
    talk_control.delivered(chat.runtime, row["id"], row=row)
    assert not permit.paused and permit.call.need_view
    result = await chat.tools["computer_batch"]({"app": "Notepad", "actions": []})
    assert not result.get("isError"), result
    abort.stop_active()
    talk_control.delivered(chat.runtime, row["id"], row=row)
    assert permit.paused


async def test_video_share_excludes_control(chat, tmp_path, monkeypatch):
    await approve(chat, tmp_path, monkeypatch, voice=True)
    call = voice_stream.calls[SID]
    call.video = SimpleNamespace(state="sharing")
    assert (await chat.tools["request_access"](ARGS))["isError"]
    assert call.lease is None and not activity.active_sessions()
    assert talk_control.overlay_state() is None


async def test_task_sound_requires_current_opt_in(chat, tmp_path, monkeypatch):
    await approve(chat, tmp_path, monkeypatch, voice=True)
    call = voice_stream.calls[SID]
    receive_text = voice_stream.VoiceStream.receive_text
    monkeypatch.setattr(voice_stream, "VoiceStream", SimpleNamespace)
    call.emit = AsyncMock()
    chat.engine.model = voice_models.DIRECT_MODEL
    chat.engine.provider = SimpleNamespace(supports_input_audio=lambda model: True)
    monkeypatch.setattr(astra_control, "binding", AsyncMock(return_value={"provider_id": "matching"}))
    player = SimpleNamespace(start=lambda active: None, close=lambda: None, ready=True, failed=False,
                             take=lambda: b"sound")
    monkeypatch.setitem(sys.modules, "app.core.pc_audio", SimpleNamespace(Playback=lambda: player))
    await chat.tools["request_access"](ARGS)
    task = call.lease.task
    call.emit.assert_awaited_with({"type": "pc_audio_task", "task": task.audio_id})
    assert task.audio_id and task.playback is None
    await task.feed.sample()
    await receive_text(call, json.dumps({"type": "pc_audio", "enabled": True, "task": "old"}))
    assert task.playback is None
    await receive_text(call, json.dumps({"type": "pc_audio", "enabled": True, "task": task.audio_id}))
    await task._check_playback()
    assert call.lease.pc_audio
    call.emit.assert_awaited_with({"type": "pc_audio", "enabled": True, "task": task.audio_id})
    call.lease.close()
    assert not task.playback and call.lease is None


async def test_provider_renewal_detaches_task_but_keeps_talk(chat, tmp_path, monkeypatch):
    await approve(chat, tmp_path, monkeypatch, voice=True)
    await chat.tools["request_access"](ARGS)
    call = voice_stream.calls[SID]
    call.closed = False
    call.is_live = True
    call.deaf = SimpleNamespace(is_set=lambda: False)
    call._control_timer = None
    call.revoke_control = lambda: voice_stream.VoiceStream.revoke_control(call)
    call.reconnect_reason = lambda *args: voice_stream.VoiceStream.reconnect_reason(call, *args)
    reason = voice_stream.VoiceStream._provider_finished(call, object(), {object()}, [])
    assert reason == "renew" and call.lease is None
    assert chat.surface.active().paused and talk_control.overlay_state() is None


@pytest.mark.parametrize("case", ["deny", "bulk", "not-owner", "stopped", "other-engine"])
async def test_no_silent_live_grant(chat, tmp_path, monkeypatch, case):
    if case == "not-owner":
        chat.handler.websocket.state.mobile_tool_principal = None
    await approve(chat, tmp_path, monkeypatch, scope=case != "bulk", deny=case == "deny")
    if case == "stopped":
        abort.request_stop(SID)
    if case == "other-engine":
        monkeypatch.setattr(chat_control, "_surface", lambda sid: None)
    if case in ("stopped", "other-engine"):
        assert (await chat.tools["request_access"](ARGS))["isError"]
    assert not access.is_granted(SID)
    assert talk_control.current(SID) is None and talk_control.overlay_state() is None
    assert not activity.active_sessions()
