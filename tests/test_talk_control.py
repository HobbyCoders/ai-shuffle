"""Computer-call authority follows submitted voice turns, not a chat id."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, Request

from app.api import computer_use
from app.core import owner_auth, session_runtime
from app.core import talk_control as control
from app.mcp.computer_use import abort, access, safety, scaling
from app.network import control as network

SID = "talk-session"
ROW = {"id": SID, "mode": "code", "project_id": "example"}


@pytest.fixture
def local(monkeypatch):
    monkeypatch.setattr(control, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(control, "_call", None)
    monkeypatch.setattr(owner_auth.desktop_listener, "configured", lambda: False)
    monkeypatch.setattr(computer_use, "get_computer_use_enabled", lambda: True)
    monkeypatch.setattr(scaling, "computer_use_available", lambda: (True, ""))
    monkeypatch.setattr(safety, "ensure_started", lambda: True)
    monkeypatch.setattr("app.mcp.computer_use.overlay.ensure_started", lambda: None)
    monkeypatch.setattr(network, "owner_of", lambda row: row.get("owner_device_id"))
    request = Request({"type": "http", "scheme": "http", "path": "/", "shuffle.ingress": "local",
                       "client": ("127.0.0.1", 1234), "headers": [(b"host", b"localhost"),
                                                               (b"origin", b"http://localhost")]})
    request.state.auth_token = "local-owner"
    abort.resume(SID)
    yield request
    if control._call:
        control._call.close()
    abort.resume(SID)


def runtime(turn="first"):
    return session_runtime.SessionRuntime({"session_id": SID, "id": turn, "payload": {}})


@pytest.mark.asyncio
async def test_start_is_the_only_opt_in_and_does_not_arm_chat(local, monkeypatch):
    assert await control.capability(local) == {"available": True, "reason": "", "local_windows": True}
    lease = await control.start(local, ROW)
    with pytest.raises(HTTPException) as busy:
        await control.start(local, ROW)
    assert busy.value.status_code == 409
    assert not control.current(SID)
    lease.submitted("first", 0)
    ordinary = runtime("typed")
    assert control.separate(ordinary, "first")
    token = control.bind(ordinary)
    try:
        assert not control.current(SID)
    finally:
        control.unbind(token)
    live = runtime()
    token = control.bind(live)
    try:
        assert not control.current("other")
        permit = control.current(SID)
        assert permit.info() is None
        assert permit.grant(["Blender"]) == {"apps": ["Blender"], "system_keys": False,
                                              "clipboard_read": False, "clipboard_write": False}
        assert permit.grant(["Calculator"])["apps"] == ["Blender", "Calculator"]
        assert not access.is_granted(SID)
        assert live._steer_refusal({"id": "unrelated"})
        assert await asyncio.to_thread(control.current, SID) is permit
        lease.close()
        assert permit.paused and permit.info() is None and abort.is_stopped(SID)
        with pytest.raises(ValueError):
            permit.grant(["Calculator"])
        successor = await control.start(local, ROW)
        lease.close()
        assert control.current(SID) is permit and permit.paused
        successor.require_current(0)
    finally:
        control.unbind(token)
    assert control.current(SID) is None


@pytest.mark.asyncio
async def test_interruption_invalidates_input_until_latest_runtime_receipt(local, monkeypatch):
    lease = await control.start(local, ROW)
    lease.submitted("first", 0)
    live = runtime()
    token = control.bind(live)
    monkeypatch.setattr(live, "_absorb_delivered_row", AsyncMock(return_value=True))
    monkeypatch.setattr(session_runtime, "_broadcast_queue_after_start", AsyncMock())
    monkeypatch.setattr(session_runtime.turns_db, "get_turn", lambda tid: {
        "session_id": SID, "id": tid, "state": "queued", "payload": {"user_message_already_recorded": True},
    })
    try:
        permit = control.current(SID)
        permit.grant(["Blender"])
        before = abort.generation(SID)
        lease.pause()
        with pytest.raises(abort.Aborted), abort.input_guard(SID, before):
            pytest.fail("stale input")
        assert permit.paused and not permit.info()
        lease.submitted("remove", lease.revision)
        lease.pause()
        with pytest.raises(ValueError):
            lease.submitted("late", 1)
        lease.submitted("resize", lease.revision)
        assert not control.separate(live, "resize")
        await live._on_steer_delivered(None, {"steers": [{"id": "remove"}]})
        assert permit.paused
        await live._on_steer_delivered(None, {"steers": [{"id": "resize"}]})
        assert not permit.paused and permit.info()["apps"] == ["Blender"]
        assert not lease.pending
        monkeypatch.setattr("app.mcp.computer_use.activity.active_sessions", list)
        interrupted = lease.revision
        abort.stop_active("escape")
        assert permit.paused and abort.is_stopped(SID)
        with pytest.raises(ValueError):
            lease.require_current(interrupted)
        # Esc stops this work, not the conversation. Only new speech in a
        # fresh runtime can take the desktop again, never the halted turn.
        lease.pause()
        lease.submitted("again", lease.revision)
        assert control.separate(live, "again")
    finally:
        control.unbind(token)
    abort.resume(SID)  # The normal runtime's new-turn boundary.
    token = control.bind(runtime("again"))
    try:
        new = control.current(SID)
        assert not new.paused and new.info() is None and permit.paused
        assert new.grant(["Calculator"])["apps"] == ["Calculator"]
    finally:
        control.unbind(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["Okay.", "How's it going?", ""])
async def test_non_work_speech_resumes_only_current_input(local, words):
    from app.core.voice_models import LIVE_MODEL
    from app.core.voice_stream import VoiceStream

    lease = await control.start(local, ROW)
    lease.submitted("first", 0)
    live = runtime()
    token = control.bind(live)
    call = VoiceStream(SimpleNamespace(send_json=AsyncMock()), ROW,
                       {"model": LIVE_MODEL, "voice": "marin", "conversation_surface": True}, "unused", 1)
    call.lease = lease
    try:
        permit = control.current(SID)
        call.count_mic(b"\x01\x00" * 20)
        call.count_mic(bytes(40))
        if words:
            await call.caption("user", words)
        assert permit.paused
        revision = lease.revision
        call._settle_control(revision)
        # Neither a short silence nor an uncorrelated caption establishes
        # that the most recent audio contained only an aside.
        assert permit.paused
        call._control_wait_until = 0.0  # Long unanswered hold elapsed.
        call._settle_control(revision)
        assert not permit.paused
        lease.submitted("late-handoff", revision)
        assert permit.paused
        control.delivered(live, "late-handoff")
        assert not permit.paused
        await call.caption("user", " No, remove it.")
        call._settle_control(revision)
        call.delegated_seq = call.transcript_seq  # A handoff waiting on its storage write.
        call._settle_control(lease.revision)
        assert permit.paused
        lease.submitted("remove", lease.revision)
        lease.pause()
        lease.continue_work(lease.revision)
        assert permit.paused  # No skipping a pending correction.
    finally:
        call.revoke_control()
        control.unbind(token)


@pytest.mark.asyncio
async def test_stale_callback_never_spends_follow_up_or_old_permission(local):
    lease = await control.start(local, ROW)
    lease.submitted("first", 0)
    token = control.bind(runtime())
    ready = asyncio.Event()

    async def late():
        await ready.wait()
        return control.current(SID)

    worker = asyncio.create_task(late())
    control.unbind(token)
    lease.pause()
    lease.submitted("next", 1)
    token = control.bind(runtime("next"))
    try:
        ready.set()
        assert (await worker).paused
        assert not control.current(SID).paused
    finally:
        control.unbind(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"mode": "voice"}, {"owner_device_id": "peer"}, {"is_worker": True},
    {"api_user_id": "api"}, {"hidden": True}, {"automation_id": "auto"}, {"google_data_at": "held"},
])
async def test_ineligible_conversation(local, change):
    with pytest.raises(HTTPException) as denied:
        await control.start(local, ROW | change)
    assert denied.value.status_code == 403


@pytest.mark.asyncio
async def test_auth_and_machine_gates(local, monkeypatch):
    local.scope["type"] = "websocket"
    for kind, name in [("admin", "preview"), ("api_user", "key"), ("paired", "phone")]:
        local.state.mobile_tool_principal = {"kind": kind, "principal_id": name}
        with pytest.raises(HTTPException):
            await control.start(local, ROW)
    local.state.mobile_tool_principal = {"kind": "admin", "principal_id": "install"}
    assert (await control.capability(local))["available"]
    local.scope["client"] = ("192.0.2.1", 1)
    assert not (await control.capability(local))["available"]
    local.scope["client"] = ("127.0.0.1", 1)
    monkeypatch.setattr(computer_use, "get_computer_use_enabled", lambda: False)
    with pytest.raises(HTTPException):
        await control.start(local, ROW)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["", " -", "https://example.com", "app\n", "notepad /a", "calc && other",
                                 "notepad -x", "shell:AppsFolder", "C:/file", "app.example"])
async def test_only_plain_application_names(local, bad):
    lease = await control.start(local, ROW)
    lease.submitted("first", 0)
    token = control.bind(runtime())
    try:
        with pytest.raises(ValueError):
            control.current(SID).grant(["Calculator", bad])
        assert not lease.apps
    finally:
        control.unbind(token)


@pytest.mark.asyncio
async def test_call_keeps_overlay_and_input_ownership_between_requests(local, monkeypatch):
    from app.mcp.computer_use import activity, overlay
    from unittest.mock import Mock

    started = Mock()
    monkeypatch.setattr(overlay, "ensure_started", started)
    monkeypatch.setattr(activity, "_sessions", {})
    monkeypatch.setattr(activity, "_last_stop", None)
    abort.resume(SID)
    lease = await control.start(local, ROW)
    lease.direct = True
    try:
        assert control.overlay_state()["status"] == "Listening"
        for turn in ("first", "second"):
            lease.pause()
            lease.submitted(turn, lease.revision)
            live = runtime(turn)
            token = control.bind(live)
            try:
                permit = live.talk_permit
                permit.heard(lease.revision)
                if turn == "first":
                    permit.grant(["Paint"])
                assert permit.info()["apps"] == ["Paint"]
                activity.record(1, session_id=SID, action="type")
                generation = abort.generation(SID)
                permit.caption(0, "Done")
                permit.caption(0, ".")
            finally:
                control.unbind(token)
            abort.complete_turn(SID, permit)
            assert permit.paused and abort.generation(SID) != generation
            assert not abort.is_stopped(SID)
            assert activity.active_sessions() == [SID] and not activity.snapshot()["busy"]
            assert control.overlay_state()["response"] == "Done."
            assert control.overlay_state()["status"] == "Listening"
            permit.caption(0, "late text")
            assert control.overlay_state()["response"] == "Done."
        started.assert_called_once()
        abort.stop_active("escape")
        assert not activity.active_sessions() and abort.is_stopped(SID)
        assert not lease.apps and not control.overlay_state()["response"]
    finally:
        lease.close()
    assert control.overlay_state() is None


@pytest.mark.asyncio
async def test_idle_hangup_releases_desktop_and_ordinary_turn_still_stops(local, monkeypatch):
    from app.mcp.computer_use import activity, overlay

    monkeypatch.setattr(overlay, "ensure_started", lambda: None)
    monkeypatch.setattr(activity, "_sessions", {})
    monkeypatch.setattr(activity, "_last_stop", None)
    lease = await control.start(local, ROW)
    lease.submitted("first", 0)
    task = runtime()
    token = control.bind(task)
    abort.resume(SID)
    activity.record(1, session_id=SID)
    control.unbind(token)
    abort.complete_turn(SID, task.talk_permit)
    assert activity.snapshot()["active"]
    lease.close()
    assert not activity.snapshot()["active"] and abort.is_stopped(SID)
    abort.resume(SID)
    activity.record(1, session_id=SID)
    abort.complete_turn(SID, None)
    assert not activity.snapshot()["active"] and abort.stop_reason(SID) == "completed"
