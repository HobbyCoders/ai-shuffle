"""Run chat's real approval callback, SDK, recorder and overlay with fake native devices."""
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
    assert result.behavior == ("deny" if deny else "allow")
    if not deny:
        access.approve_request(SID)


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


@pytest.mark.parametrize("case", ["deny", "bulk", "not-owner", "stopped", "other-engine"])
async def test_no_silent_live_grant(chat, tmp_path, monkeypatch, case):
    if case == "not-owner":
        chat.handler.websocket.state.mobile_tool_principal = None
    await approve(chat, tmp_path, monkeypatch, scope=case != "bulk", deny=case == "deny")
    if case == "stopped":
        abort.request_stop(SID)
    if case == "other-engine":
        monkeypatch.setattr(chat_control, "_surface", lambda sid: None)
    if case != "deny":
        result = await chat.tools["request_access"](ARGS)
        if case in ("stopped", "other-engine"):
            assert result["isError"]
        else:
            assert payload(result)["granted_apps"] == ["Notepad"]
    assert talk_control.current(SID) is None and talk_control.overlay_state() is None
    assert not activity.active_sessions()
