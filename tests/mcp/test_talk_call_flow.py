"""A spoken correction reaches the running agent, not a second desktop job.

Only the provider, storage and native devices are stand-ins. The normal
voice producer, steer sweep, receipt, SDK handlers and input guard run.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.core import (
    session_runtime,
    talk_control,
    turn_manager,
    voice_remote,
    voice_stream,
)
from app.core.voice_models import LIVE_MODEL
from app.mcp import computer_use_sdk as sdk
from app.mcp.sdk_compat import patch_sdk_server as record_server
from app.mcp.computer_use import access, safety
from tests.mcp import test_computer_use_tools as devices

desktop = devices.desktop
payload = devices.payload


@pytest.mark.asyncio
async def test_spoken_edit_interrupts_then_corrects_in_place(desktop, monkeypatch):
    sid = "test"
    session = {"id": sid, "model": "example", "mode": "code", "profile_id": "main"}
    monkeypatch.setattr(voice_stream.database, "get_session", lambda _: session)
    monkeypatch.setattr(voice_remote, "owner_of", lambda _: None)
    monkeypatch.setattr(sdk, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(safety.SafeInput, "sleep", lambda self, seconds: self.check())
    access.revoke(sid)  # No prior approval, even though the device fixture normally has one.
    tools = sdk.create_computer_use_server(enabled=True, session_id=sid, permission_mode="default")
    lease = talk_control.Lease(sid)
    monkeypatch.setattr(talk_control, "_call", lease)
    rows = {}

    async def submit(session_id, source, **fields):
        assert session_id == sid and source == "user"
        tid = f"voice-{len(rows)}"
        rows[tid] = dict(fields, session_id=session_id, source=source, id=tid, state="queued")
        return tid

    monkeypatch.setattr(turn_manager, "submit_async", submit)
    monkeypatch.setattr(session_runtime.turns_db, "get_turn", rows.get)
    monkeypatch.setattr(session_runtime.turns_db, "get_queued_turns",
                        lambda _, **_kw: [r for r in rows.values() if r["state"] == "queued"])
    monkeypatch.setattr(session_runtime, "_broadcast_queue_after_start", AsyncMock())
    call = voice_stream.VoiceStream(
        SimpleNamespace(send_json=AsyncMock()), session,
        {"model": LIVE_MODEL, "voice": "marin", "conversation_surface": True},
        "unused", 1, caller="authenticated",
    )
    call.lease = lease
    call.progress = SimpleNamespace(submitted=AsyncMock(), heard=Mock())
    call.flush = AsyncMock()
    call.settle_speech = AsyncMock()
    call.send = AsyncMock()
    mic = b"\x01\x00" * 50

    async def transcribed(text):
        await call.caption("user", text)
        call.settling = [f"handoff-{len(rows)}"]
        await call.dispatch_when_settled()

    call.count_mic(mic)
    await transcribed("Open Paint. Put a title in Notepad.")
    initial = rows["voice-0"]
    assert lease.instructions in initial["payload"]["voice_instructions"]
    initial["state"] = "running"
    live = session_runtime.SessionRuntime(initial)
    adapter = SimpleNamespace(steer=AsyncMock())
    monkeypatch.setattr(live, "_live_adapter", lambda: adapter)
    monkeypatch.setattr(live, "_turn_is_dying", AsyncMock(return_value=False))
    monkeypatch.setattr(live, "_absorb_delivered_row", AsyncMock(return_value=True))
    monkeypatch.setitem(session_runtime._live_runtimes, sid, live)
    token = talk_control.bind(live)
    try:
        grant = await tools["request_access"]({"apps": ["Paint", "Notepad"], "reason": "Edit"})
        assert set(payload(grant)["granted_apps"]) == {"Paint", "Notepad"}
        assert not access.is_granted(sid)
        assert payload(await tools["open_application"]({"app": "Paint"}))["method"] == "start_menu"
        assert payload(await tools["open_application"]({"app": "Notepad"}))["window"]["id"] == 101
        desktop.keyboard.type.reset_mock()

        loop = asyncio.get_running_loop()

        async def microphone():
            call.count_mic(mic)

        def interrupt_between_keys(controller, seconds):
            if desktop.keyboard.type.call_count == 1:
                asyncio.run_coroutine_threadsafe(microphone(), loop).result(timeout=3)
            controller.check()

        monkeypatch.setattr(safety.SafeInput, "sleep", interrupt_between_keys)
        assert (await tools["type"]({"text": "abc"}))["isError"]
        desktop.keyboard.type.assert_called_once_with("a")
        monkeypatch.setattr(safety.SafeInput, "sleep", lambda self, seconds: self.check())
        assert talk_control.current(sid).paused
        await transcribed("No, use x instead.")
        adapter.steer.assert_awaited_once()
        assert "use x instead" in adapter.steer.await_args.args[0]
        assert (await tools["type"]({"text": "b"}))["isError"]
        await live._on_steer_delivered(None, {"steers": [{"id": adapter.steer.await_args.kwargs["id"]}]})
        assert not talk_control.current(sid).paused
        await tools["focus_window"]({"window_id": 101})
        assert not (await tools["type"]({"text": "x"})).get("isError")
        call.revoke_control()
        assert (await tools["type"]({"text": "late"}))["isError"]
        assert [c.args[0] for c in desktop.keyboard.type.call_args_list] == ["a", "x"]
        assert not access.is_granted(sid)
    finally:
        lease.close()
        talk_control.unbind(token)


@pytest.mark.asyncio
async def test_native_call_keeps_target_across_two_requests(desktop, monkeypatch):
    """Two turns, one desktop: real registered tools and dispatch, no physical input."""
    import json

    from fluid.engine.native import NativeLoop
    from fluid.messages import Message, Text
    from fluid.providers.openai_responses.client import OpenAIResponsesClient
    from fluid.providers.openai_responses.serialize import build_request_body
    from fluid.store.base import MemoryStore
    from fluid.tools.registry import ToolRegistry

    from app.core import pc_surface
    from app.core.provider.fluid_tool_bridge import register_recorded_sdk_servers
    from app.mcp.computer_use import abort, activity

    sid = "test"
    monkeypatch.setattr(sdk, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(safety.SafeInput, "sleep", lambda self, seconds: self.check())
    access.revoke(sid)
    monkeypatch.setattr("app.mcp.sdk_compat.patch_sdk_server", record_server)
    cfg = sdk.create_computer_use_server(enabled=True, session_id=sid, permission_mode="default")
    registry = ToolRegistry()
    assert register_recorded_sdk_servers(registry, {"computer-use": cfg}) == ["computer-use"]
    engine = NativeLoop(provider=OpenAIResponsesClient(api_key="test"), store=MemoryStore(),
                        model="gpt-6.3-astra", registry=registry)
    engine.ctx.extra["primary_turn_surface"] = pc_surface.DesktopSurface(sid, engine)
    lease = talk_control.Lease(sid)
    lease.direct = True
    monkeypatch.setattr(talk_control, "_call", lease)
    try:
        for i, letter in enumerate("xy"):
            tid = f"task-{i}"
            lease.pause()
            lease.submitted(tid, lease.revision)
            abort.resume(sid)
            runtime = SimpleNamespace(session_id=sid, turn_id=tid)
            token = talk_control.bind(runtime)
            try:
                runtime.talk_permit.heard(lease.revision)
                request = engine._build_request([Message("user", [Text("Edit the note")])])
                body = build_request_body(request)
                wire = {entry["name"]: entry for entry in body["tools"]}
                assert "app" in wire[pc_surface.BATCH]["parameters"]["properties"]
                assert set(wire) <= {pc_surface.PREFIX + action for action in pc_surface.TOOLS}
                assert len(json.dumps(body["tools"])) < 14000
                batch = wire[pc_surface.BATCH]
                assert "duration_ms" in batch["description"]
                assert "queued=[] keeps" in batch["description"] and "state=done" in batch["description"]
                steps = batch["parameters"]["properties"]["actions"]
                assert steps["maxItems"] == 12
                assert steps["items"]["properties"]["duration_ms"]["maximum"] == 5000
                # Bound the extended schema as well as its pre-guidance core.
                props = batch["parameters"]["properties"]
                assert {"question", "state", "queued", "mark"} <= props.keys()
                assert {"coordinate", "screenshot_id"} <= steps["items"]["properties"].keys()
                assert len(json.dumps(batch)) < 2600
                for kind in ("text", "oval", "stroke"):
                    assert kind in batch["description"] and kind in props["mark"]["properties"]["kind"]["enum"]
                assert "progress" in batch["parameters"]["properties"]
                caption = f"Writing {letter}"
                visible = []
                def typed(char):
                    visible.append(talk_control.overlay_state()["response"])
                    desktop.screen.color = (ord(char), 90, 150)  # a visible edit changes the next frame

                desktop.keyboard.type.side_effect = typed
                args = {"progress": caption, "actions": [{"action": "type", "text": letter}]}
                if not i:
                    args["app"] = "Notepad"
                else:
                    # A new spoken turn cannot blindly type over a takeover.
                    early = await engine._gated_call(sid, tid, pc_surface.BATCH, "early", args)
                    assert early.is_error and "STALE_OBSERVATION" in early.text
                    view = await engine._gated_call(sid, tid, pc_surface.BATCH, "check", {"actions": []})
                    assert view.images and not view.is_error
                outcome = await engine._gated_call(sid, tid, pc_surface.BATCH, f"step-{i}", args)
                assert not outcome.is_error and outcome.images, outcome.text
                assert desktop.native.focused == [101]
                assert not access.is_granted(sid)
                assert visible == [caption]
                runtime.talk_permit.caption(0, "Done")
                assert talk_control.overlay_state()["response"] == "Done"
                lease.pause()
                assert not talk_control.overlay_state()["response"]
                blocked = await engine._gated_call(sid, tid, pc_surface.BATCH, f"late-{i}", args)
                assert blocked.is_error and "paused or ended" in blocked.text, blocked.text
                assert not talk_control.overlay_state()["response"]
                abort.complete_turn(sid, runtime.talk_permit)
                assert not abort.is_stopped(sid)
                status = activity.snapshot()
                assert status["active"] and not status["busy"] and not status["stop_reason"]
            finally:
                talk_control.unbind(token)
            assert talk_control.overlay_state()["status"] == "Listening"
        assert [c.args[0] for c in desktop.keyboard.type.call_args_list] == ["x", "y"]
    finally:
        lease.close()
    assert abort.is_stopped(sid) and not activity.snapshot()["active"]
