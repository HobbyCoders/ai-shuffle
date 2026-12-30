"""A voice call lasts as long as the access it was opened with.

Calls are attached through the real ``/call`` route with a real key, and the
key is changed through its admin routes. Only the provider is fake.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from app.core import voice_bridge as vb
from app.core.provider_agent import WorkerOutcome
from app.db import database, turns
from tests.core.test_voice_bridge import _audio_item as _audio_item
from tests.core.test_voice_bridge import _outputs as _outputs
from tests.core.test_voice_bridge import _stop_bridges as _stop_bridges
from tests.core.test_voice_bridge import fake_permissions as fake_permissions
from tests.core.test_voice_bridge import fake_sockets as fake_sockets

SID = "call-1"
KEY_ID = "key-1"
KEY = "aih_test_key"
MODEL = "gpt-realtime-2.1"
KEY_CHANGES = ("delete", "disable", "rotate")

pytestmark = pytest.mark.asyncio


@pytest.fixture
def env(mock_db, fake_sockets, monkeypatch, tmp_path):
    """The voice and key routes over a private registry and workspace; ``env.key`` is live."""
    from app.api import api_users, auth, voice
    from app.core import config, turn_manager, voice_progress

    workspace = tmp_path / "workspace"
    (workspace / "p-1").mkdir(parents=True)  # The folder of the project tests create as "p-1".
    monkeypatch.setitem(config._runtime_overrides, "workspace_dir", workspace)
    monkeypatch.setattr(vb, "registry", vb.VoiceCallRegistry())
    monkeypatch.setattr(voice, "_require_voice_enabled", AsyncMock(return_value={
        "voice_max_call_minutes": 60, "voice_model": MODEL, "voice_voice": "marin"}))
    monkeypatch.setattr(voice, "_resolve_provider_row", lambda *a, **k: {"id": "p"})
    monkeypatch.setattr(voice, "_provider_api_key", AsyncMock(return_value="provider-key"))
    monkeypatch.setattr(voice_progress.VoiceProgress, "run", lambda self: asyncio.sleep(3600))
    turn_manager.register_kick(None)

    posts = []

    async def post(url, **kwargs):
        posts.append((url, kwargs.get("headers", {}).get("Authorization")))
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr("app.core.http_client.get_http_client", lambda: SimpleNamespace(post=post))

    database.create_profile("caller", "Caller", None, {"model": "opus"})
    database.create_profile("helper", "Helper", None, {"model": "opus"})
    database.create_api_user(KEY_ID, "Key", hashlib.sha256(KEY.encode()).hexdigest(),
                             profile_ids=["caller", "helper"])

    app = FastAPI()
    app.include_router(voice.router)
    app.include_router(api_users.router)
    app.dependency_overrides[auth.require_admin] = lambda: "owner"
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    async def attach(*, mode="voice", key=KEY, api_user_id=KEY_ID, call_id="rtc_1"):
        if not database.get_session(SID):
            database.create_session(SID, "caller", api_user_id=api_user_id, mode=mode, model="opus",
                                    voice_config={"model": MODEL, "voice": "marin", "provider_id": "p",
                                                  "conversation_surface": mode == "chat"})
        if key is None:
            app.dependency_overrides[auth.require_auth] = lambda: "owner"
        else:
            app.dependency_overrides.pop(auth.require_auth, None)
        response = await client.post(f"/api/v1/voice/sessions/{SID}/call", json={"call_id": call_id},
                                     headers={"Authorization": f"Bearer {key}"} if key else {})
        assert response.status_code == 200, response.text
        return vb.registry.get(SID), fake_sockets[-1]

    async def change(how):
        url = f"/api/v1/api-users/{KEY_ID}"
        if how == "delete":
            response = await client.delete(url)
        elif how == "disable":
            response = await client.patch(url, json={"is_active": False})
        elif how == "rotate":
            response = await client.post(f"{url}/rotate-key")
        else:
            response = await client.patch(url, json=how)
        assert response.status_code < 300, response.text

    async def hang_up(*, by_key=False, **body):
        if by_key:
            app.dependency_overrides.pop(auth.require_auth, None)
        else:
            app.dependency_overrides[auth.require_auth] = lambda: "owner"
        response = await client.post(f"/api/v1/voice/sessions/{SID}/hangup", json=body,
                                     headers={"Authorization": f"Bearer {KEY}"} if by_key else {})
        assert response.status_code == 200, response.text

    return SimpleNamespace(attach=attach, change=change, posts=posts, hang_up=hang_up)


@pytest.fixture
def before_the_call_ends(monkeypatch):
    """Hold the call open, to see what it does in the moment before it ends."""
    from app.api import ws_key_watch

    monkeypatch.setattr(ws_key_watch, "recheck", lambda key: 0)


async def _until(check, timeout=3.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if check():
            return True
        await asyncio.sleep(0.01)
    return False


async def _tool(bridge, name, **args):
    await bridge._service_call(f"c-{name}", name, json.dumps(args))


# -- the call ends ----------------------------------------------------------

@pytest.mark.parametrize("how", KEY_CHANGES)
@pytest.mark.parametrize("mode", ["voice", "chat"])
async def test_the_call_ends_with_its_key(env, how, mode):
    bridge, sock = await env.attach(mode=mode)
    await env.change(how)
    assert await _until(lambda: sock.closed and vb.registry.get(SID) is None)
    assert not bridge.active and bridge.stop_reason == "access_ended"
    # The provider's own leg too: the caller talks to it directly.
    assert await _until(lambda: env.posts)
    assert env.posts == [("https://api.openai.com/v1/realtime/calls/rtc_1/hangup", "Bearer provider-key")]


async def test_a_call_that_takes_over_ends_the_one_it_replaced(env):
    def hung_up():
        return [url.split("/")[-2] for url, _ in env.posts]

    first, _ = await env.attach()
    again, sock = await env.attach()  # The same call, registered again.
    assert again is not first and not first.active
    await asyncio.sleep(0.05)
    assert hung_up() == [] and not sock.closed

    await env.attach(key=None, call_id="rtc_2")
    assert await _until(hung_up) and hung_up() == ["rtc_1"]
    await env.change("delete")
    assert vb.registry.get(SID).active  # The owner's own call goes on.


async def test_a_late_hang_up_leaves_the_call_that_took_over(env):
    from app.api import voice

    await env.attach(key=None)
    second, sock = await env.attach(key=None, call_id="rtc_2")
    voice._remember_client_secret(SID, "secret-2", None)
    await env.hang_up(reason="webrtc-failed", call_ids=["rtc_1"])
    assert vb.registry.get(SID) is second and second.active and not sock.closed
    assert vb.registry.call_started_at(SID) and voice._recall_client_secret(SID) == "secret-2"
    await env.hang_up(reason="user", call_ids=["rtc_2"])
    assert vb.registry.get(SID) is None and sock.closed
    assert vb.registry.call_started_at(SID) is None and voice._recall_client_secret(SID) is None


@pytest.mark.parametrize("call_ids", [{}, {"call_ids": []}, {"call_ids": ["rtc_1", "rtc_2"]}],
                         ids=["older-page", "none", "renewed"])
async def test_a_hang_up_ends_the_pages_own_call(env, call_ids):
    """A page that renewed its connection names both; an older one names none."""
    await env.attach(key=None)
    await env.hang_up(reason="user", **call_ids)
    assert vb.registry.get(SID) is None


async def test_a_late_hang_up_leaves_a_streamed_call(env, monkeypatch):
    from app.core import voice_stream

    await env.attach(key=None)
    await vb.registry.detach(SID)
    stream = SimpleNamespace(close=AsyncMock())
    monkeypatch.setitem(voice_stream.calls, SID, stream)
    await env.hang_up(call_ids=["rtc_1"])
    stream.close.assert_not_awaited()
    await env.hang_up()
    stream.close.assert_awaited_once()


@pytest.mark.parametrize("call_id, ended", [("rtc_1", 0), ("rtc_2", 1)])
async def test_a_call_that_fails_to_take_over_ends_the_one_it_replaced(env, monkeypatch, call_id, ended):
    """The app stopped serving it, so nothing would end it later."""
    await env.attach()
    monkeypatch.setattr(vb, "_open_sideband", AsyncMock(side_effect=OSError("no sideband")))
    with pytest.raises(AssertionError):  # The route refused the call.
        await env.attach(call_id=call_id)
    await asyncio.sleep(0.05)
    assert [url.split("/")[-2] for url, _ in env.posts] == ["rtc_1"] * ended


async def test_the_hang_up_tries_the_calls_own_secret_first(monkeypatch):
    tried = []

    async def post(url, *, headers, timeout):
        tried.append(headers["Authorization"])
        return SimpleNamespace(status_code=404 if len(tried) == 1 else 200)

    monkeypatch.setattr("app.core.http_client.get_http_client", lambda: SimpleNamespace(post=post))
    await vb.VoiceBridge(SID, "rtc_1", api_key="provider-key", model=MODEL, max_call_minutes=60,
                         client_secret="call-secret").hang_up_provider()
    assert tried == ["Bearer call-secret", "Bearer provider-key"]


async def test_a_key_removed_while_the_call_connects_does_not_get_it(env, monkeypatch):
    opened = vb._open_sideband

    async def slow_open(*args, **kwargs):
        sock = await opened(*args, **kwargs)
        await env.change("delete")
        return sock

    monkeypatch.setattr(vb, "_open_sideband", slow_open)
    _, sock = await env.attach()
    assert await _until(lambda: sock.closed and vb.registry.get(SID) is None)
    assert sock.sent == []  # Not even the instructions or the history.


async def test_the_call_ends_when_its_key_loses_the_chats_agent(env):
    _, sock = await env.attach(mode="chat")
    await env.change({"profile_ids": ["helper"]})
    assert await _until(lambda: sock.closed and vb.registry.get(SID) is None)


async def test_the_audio_socket_closes_when_its_key_loses_the_chat(monkeypatch):
    from app.api import ws_key_watch

    monkeypatch.setattr("app.core.mobile_tool_identity.validate", lambda value: None)
    websocket = SimpleNamespace(
        state=SimpleNamespace(mobile_tool_principal={"kind": "api_user", "principal_id": KEY_ID}),
        close=AsyncMock())
    lost = []
    ended = AsyncMock()
    async with ws_key_watch.watch_api_key(websocket, on_revoke=ended, refusal=lambda: lost and "lost"):
        ws_key_watch.recheck(KEY_ID)
        await asyncio.sleep(0.05)
        websocket.close.assert_not_awaited()
        lost.append(True)
        ws_key_watch.recheck(KEY_ID)
        assert await _until(lambda: ended.await_count)
    assert websocket.close.await_args.kwargs["code"] == 4001


# -- nothing happens in the moment before it ends ---------------------------

@pytest.mark.parametrize("how", KEY_CHANGES)
async def test_no_chat_request_after_the_key_ends(env, before_the_call_ends, how):
    bridge, sock = await env.attach(mode="chat")
    await env.change(how)
    await _tool(bridge, "submit_to_chat", request="Do this")
    assert turns.get_queued_turns(SID) == []
    assert _outputs(sock) == []


@pytest.mark.parametrize("how", KEY_CHANGES)
async def test_no_spoken_answer_after_the_key_ends(env, before_the_call_ends, fake_permissions, how):
    bridge, sock = await env.attach()
    await env.change(how)
    said = len(sock.sent)
    fake_permissions.append({"request_id": "req-1", "tool_name": "Bash", "title": "Run it"})
    await _tool(bridge, "respond_approval", request_id="req-1", decision="allow")
    await asyncio.sleep(0.1)  # Several polls of the pending list.
    assert fake_permissions.responded == []
    assert sock.sent[said:] == []


@pytest.mark.parametrize("how", KEY_CHANGES)
async def test_no_answer_from_the_callers_voice_after_the_key_ends(env, before_the_call_ends, monkeypatch, how):
    from tests.core.test_voice_bridge import _ask

    bridge, _ = await env.attach(mode="chat")
    calls = await _ask(bridge, monkeypatch)
    await env.change(how)
    await bridge._handle_event(_audio_item("after"))
    await bridge._handle_event({"type": "conversation.item.input_audio_transcription.completed",
                                "item_id": "after", "transcript": "Yes, go ahead."})
    await asyncio.gather(*bridge._call_tasks)
    assert calls == []


@pytest.mark.parametrize("how", KEY_CHANGES)
async def test_no_worker_reports_or_controls_after_the_key_ends(env, before_the_call_ends, monkeypatch, how):
    from app.core import turn_manager

    settled = asyncio.Event()

    async def idle(session_id, timeout=300.0, **kw):
        await settled.wait()
        return True

    stopped = AsyncMock(return_value={"id": "t"})
    monkeypatch.setattr(turn_manager, "wait_session_idle", idle)
    monkeypatch.setattr(turn_manager, "interrupt_async", stopped)
    monkeypatch.setattr(vb, "_worker_summary", lambda sid: ("completed", "PRIVATE REPORT"))
    monkeypatch.setattr(vb, "_agent_task_status", lambda sid, tid: {"ok": True, "report": "PRIVATE REPORT"})
    monkeypatch.setattr("app.core.task_registry.task_registry.get_task",
                        lambda sid, tid: {"id": tid, "kind": "agent", "status": "running"})
    bridge, sock = await env.attach()
    bridge._start_watcher("worker-1", "Report")
    await env.change(how)
    said = len(sock.sent)
    settled.set()
    await asyncio.gather(*bridge._watchers)
    await _tool(bridge, "check_agent", task_id="worker-1")
    await _tool(bridge, "list_agents")
    await _tool(bridge, "stop_agent", task_id="worker-1")
    assert sock.sent[said:] == []
    stopped.assert_not_awaited()


async def test_a_streamed_request_is_refused_once_the_key_lost_the_chat(env):
    from app.core.voice_stream import VoiceStream

    database.create_session(SID, "caller", api_user_id=KEY_ID, mode="chat", model="opus")
    call = VoiceStream(SimpleNamespace(), database.get_session(SID), {"model": "gpt-live-1", "options": {}},
                       "provider-key", 60, api_user_id=KEY_ID)
    call.send = AsyncMock()
    call.flush = AsyncMock()
    words = [{"role": "user", "text": "Do this", "seq": 1}]
    call.progress = SimpleNamespace(submitted=AsyncMock())
    await call.run_delegation("d-1", words)
    (allowed,) = turns.get_queued_turns(SID)
    assert allowed["payload"]["api_user_id"] == KEY_ID

    database.update_api_user(KEY_ID, profile_ids=["helper"])
    await call.run_delegation("d-2", words)
    database.delete_api_user(KEY_ID)
    await call.run_delegation("d-3", words)
    assert [turn["id"] for turn in turns.get_queued_turns(SID)] == [allowed["id"]]
    assert "Nothing was sent to chat" in call.send.await_args.args[0]["content"]


# -- work that was still waiting --------------------------------------------

@pytest.fixture
def waiting(env, monkeypatch, tmp_path):
    """A dispatch from the call that waits; ``release`` lets it go on."""
    from app.core import project_resolver, task_dispatch
    from app.core.config import settings

    monkeypatch.setattr(settings, "fluid_projects_dir", str(tmp_path / "global"))
    monkeypatch.setattr(project_resolver, "resolve_existing_cwd", lambda row: str(tmp_path))
    monkeypatch.setattr(task_dispatch, "_credential_gap", lambda provider_id: None)
    target = SimpleNamespace(id="helper", name="Helper", description="", model="opus", model_source="pin",
                             provider_id=None, provider_pinned=True)
    monkeypatch.setattr(vb, "_voice_roster_targets", lambda *a: (target,))
    monkeypatch.setattr("app.core.agent_provider_models.resolve_subagent", lambda ref, roster: (target, None))
    monkeypatch.setattr(database, "create_session", _recorded(created := [], database.create_session))
    return SimpleNamespace(created=created, reached=asyncio.Event(), release=asyncio.Event())


def _recorded(created, create):
    def create_session(*args, **kwargs):
        if kwargs.get("is_worker"):
            created.append(kwargs.get("api_user_id"))
        return create(*args, **kwargs)
    return create_session


@asynccontextmanager
async def _cleaned_up():
    from app.core import task_dispatch

    try:
        yield
    finally:
        jobs = list(task_dispatch._BACKGROUND_TASKS)
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)


def _hold_admission(monkeypatch, waiting):
    from app.core import task_dispatch

    async def reserve(*args, **kwargs):
        waiting.reached.set()
        await waiting.release.wait()
        return None, 0.0

    monkeypatch.setattr(task_dispatch, "_reserve_admission", reserve)


@pytest.mark.parametrize("how, starts", [("delete", []), ("disable", []), (None, [KEY_ID])])
async def test_a_dispatch_waiting_for_a_slot_starts_only_for_its_key(
        env, waiting, before_the_call_ends, monkeypatch, how, starts):
    _hold_admission(monkeypatch, waiting)
    bridge, _ = await env.attach()
    async with _cleaned_up():
        asked = asyncio.create_task(_tool(bridge, "dispatch_agent", prompt="Look", agent="helper"))
        await asyncio.wait_for(waiting.reached.wait(), 5)
        if how:
            await env.change(how)
        waiting.release.set()
        await asyncio.wait_for(asked, 10)
        assert waiting.created == starts


@pytest.mark.parametrize("how, starts", [("delete", []), ("disable", []), (None, [KEY_ID])])
async def test_a_dispatch_retried_after_a_rate_limit_starts_only_for_its_key(
        env, waiting, monkeypatch, how, starts):
    from app.core import provider_agent, task_dispatch

    real, attempts = provider_agent.dispatch_worker, []

    async def limited_once(**kwargs):
        attempts.append(kwargs)
        if len(attempts) == 1:
            waiting.reached.set()
            await waiting.release.wait()
            return WorkerOutcome(ok=False, session_id=kwargs["worker_session_id"], error="429 rate limit")
        return await real(**kwargs)

    monkeypatch.setattr(provider_agent, "dispatch_worker", limited_once)
    monkeypatch.setattr(task_dispatch, "_await_worker_registration", AsyncMock(return_value=True))
    monkeypatch.setattr(task_dispatch, "_retry_kind", lambda *a, **k: "rate" if len(attempts) == 1 else None)
    monkeypatch.setattr(task_dispatch, "_retry_backoff", lambda *a, **k: 0)
    bridge, _ = await env.attach()
    async with _cleaned_up():
        await _tool(bridge, "dispatch_agent", prompt="Look", agent="helper")
        await asyncio.wait_for(waiting.reached.wait(), 5)
        if how:
            await env.change(how)
        waiting.release.set()
        assert await _until(lambda: len(attempts) == 2)
        if starts:
            assert await _until(lambda: waiting.created)
        else:
            assert await _until(lambda: not task_dispatch._BACKGROUND_TASKS)
        assert waiting.created == starts


@pytest.mark.parametrize("by_key", [True, False])
async def test_a_finished_worker_wakes_for_the_requester_it_ran_for(env, monkeypatch, by_key):
    from app.core import turn_scheduler

    monkeypatch.setattr(turn_scheduler, "kick", lambda sid: None)
    owner = KEY_ID if by_key else None
    database.create_session(SID, "caller", api_user_id=owner, mode="voice")
    database.create_session("worker-1", "helper", api_user_id=owner, parent_session_id=SID, is_worker=True)
    turns.enqueue_turn("worker-1", "provider_agent", prompt="work",
                       payload={"api_user_id": owner} if owner else None)
    database.delete_api_user(KEY_ID)
    await turn_scheduler._enqueue_context_wake(
        SID, "unpark", [{"task_id": "worker-1", "summary": "done"}], ["worker-1"], "done")
    assert [turn["payload"].get("api_user_id") for turn in turns.get_queued_turns(SID)] == [owner]


# -- a step that fails does not count as done -------------------------------

@pytest.fixture
def one_failed_check(monkeypatch):
    """The next access check after ``arm()`` raises, as a short outage does."""
    from app.core import api_user_scope

    real, due = api_user_scope.call_refusal, []

    def check(*args):
        if due:
            due.pop()
            raise RuntimeError("database unavailable")
        return real(*args)

    monkeypatch.setattr(api_user_scope, "call_refusal", check)
    return SimpleNamespace(arm=lambda: due.append(True), due=due)


async def test_a_question_that_did_not_go_out_is_asked_again(env, one_failed_check, fake_permissions):
    _, sock = await env.attach()
    one_failed_check.arm()
    fake_permissions.append({"request_id": "req-1", "tool_name": "Bash", "title": "Run it"})
    assert await _until(lambda: "req-1" in json.dumps(sock.sent))
    assert one_failed_check.due == []
    said = len(sock.sent)
    await asyncio.sleep(0.1)  # Several polls: heard once, it is not repeated.
    assert len(sock.sent) == said


async def test_a_yes_is_no_answer_to_a_question_the_caller_never_heard(env, one_failed_check, monkeypatch):
    from app.core.permission_handler import permission_handler

    bridge, sock = await env.attach(mode="chat")
    calls = []

    async def respond(**kwargs):
        calls.append(kwargs)
        return {"resolved": True}

    async def yes(item):
        await bridge._handle_event(_audio_item(item))
        await bridge._handle_event({"type": "conversation.item.input_audio_transcription.completed",
                                    "item_id": item, "transcript": "Yes, go ahead."})
        await asyncio.gather(*bridge._call_tasks)

    monkeypatch.setattr(permission_handler, "respond", respond)
    progress = bridge._conversation_progress
    monkeypatch.setattr(progress.approvals, "_refusal", lambda rid: None)
    progress.consume({"event_type": "interaction.requested", "turn_id": "t", "payload": {
        "kind": "permission", "interaction_id": "i1", "request_id": "req-1",
        "request": {"tool_name": "Bash", "title": "Run the tests"}}})
    one_failed_check.arm()
    await progress.flush(force=True)
    assert "Run the tests" not in json.dumps(sock.sent)
    await yes("before")
    assert calls == []
    await progress.flush(force=True)
    assert "Run the tests" in json.dumps(sock.sent)
    await yes("after")
    assert len(calls) == 1


async def test_a_tool_result_that_did_not_go_out_is_sent_again(env, one_failed_check, monkeypatch):
    monkeypatch.setattr(vb, "TOOL_RESULT_RETRY_SECONDS", 0)
    bridge, sock = await env.attach()
    one_failed_check.arm()
    await bridge._send_call_output("c-1", {"ok": True})
    assert _outputs(sock) == [{"ok": True}]
    assert json.loads(sock.sent[-1]) == {"type": "response.create"}


async def test_the_hang_up_goes_on_after_a_failed_attempt(monkeypatch):
    tried = []

    async def post(url, *, headers, timeout):
        tried.append(headers["Authorization"])
        if len(tried) == 1:
            raise httpx.ConnectError("no route")
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr("app.core.http_client.get_http_client", lambda: SimpleNamespace(post=post))
    await vb.VoiceBridge(SID, "rtc_1", api_key="provider-key", model=MODEL, max_call_minutes=60,
                         client_secret="call-secret").hang_up_provider()
    assert tried == ["Bearer call-secret", "Bearer provider-key"]


async def test_a_call_that_fails_to_attach_leaves_nothing_open(env, fake_sockets, monkeypatch):
    from app.core import voice_progress
    from app.core.event_gateway import get_gateway

    opened, bridges = voice_progress.VoiceProgress.open, []

    async def fail_late(self):
        await opened(self)
        raise RuntimeError("database unavailable")

    start = vb.VoiceBridge.start

    async def recorded(self):
        bridges.append(self)
        await start(self)

    left = []
    monkeypatch.setattr(get_gateway(), "unsubscribe", lambda sid, queue: left.append(sid))
    monkeypatch.setattr(voice_progress.VoiceProgress, "open", fail_late)
    monkeypatch.setattr(vb.VoiceBridge, "start", recorded)
    with pytest.raises(AssertionError):
        await env.attach(mode="chat")
    (bridge,) = bridges
    assert fake_sockets[-1].closed and left == [SID]
    assert await _until(lambda: bridge._access_task.done() and bridge._reader_task.done())
    assert vb.registry.get(SID) is None


# -- the audio route --------------------------------------------------------

LIVE = {"model": "gpt-live-1", "provider_id": "p", "conversation_surface": True}


@pytest.fixture
def audio(env, monkeypatch):
    """``route, sent = audio()``: the key opens its audio socket through the real route."""
    from starlette.websockets import WebSocket

    from app.api import voice
    from app.core import voice_stream

    ended = asyncio.Event()

    async def run(self):
        await ended.wait()

    async def close(self):
        ended.set()

    monkeypatch.setattr(voice_stream.VoiceStream, "run", run)
    monkeypatch.setattr(voice_stream.VoiceStream, "close", close)
    monkeypatch.setattr(voice, "_require_voice_enabled", AsyncMock(return_value={
        "voice_max_call_minutes": 60, "voice_model": "gpt-live-1", "voice_voice": "marin"}))

    def start():
        sent = []

        async def receive():
            return {"type": "websocket.connect"}

        async def send(message):
            sent.append(message)

        socket = WebSocket({"type": "websocket", "path": f"/api/v1/voice/sessions/{SID}/audio", "headers": [],
                            "query_string": b"", "client": ("203.0.113.9", 1), "server": ("test", 80),
                            "scheme": "ws", "app": None, "state": {}}, receive, send)
        return asyncio.create_task(voice.voice_audio_socket(
            socket, SID, token=KEY, resume=None, computer_control=None)), sent
    yield start
    ended.set()


@pytest.mark.parametrize("how", [*KEY_CHANGES, {"profile_ids": ["helper"]}],
                         ids=[*KEY_CHANGES, "loses the agent"])
async def test_the_audio_route_closes_with_the_calls_key(env, audio, how):
    """The route's own wiring: its sign-in, its check and its clean-up."""
    from app.core import voice_stream

    database.create_session(SID, "caller", api_user_id=KEY_ID, mode="chat", model="opus", voice_config=LIVE)
    route, sent = audio()
    assert await _until(lambda: SID in voice_stream.calls and any(m["type"] == "websocket.accept" for m in sent)), sent
    await env.change(how)
    await asyncio.wait_for(route, 5)
    assert sent[-1]["type"] == "websocket.close" and sent[-1]["code"] == 4001
    assert SID not in voice_stream.calls


# -- everyone else's calls --------------------------------------------------

async def test_a_live_keys_call_carries_on(env):
    bridge, sock = await env.attach(mode="chat")
    await env.change({"name": "Renamed"})
    await env.change({"profile_ids": ["caller"]})
    await env.change({"is_active": True})
    await _tool(bridge, "submit_to_chat", request="Do this")
    (turn,) = turns.get_queued_turns(SID)
    assert turn["payload"]["api_user_id"] == KEY_ID
    assert _outputs(sock)[0]["ok"] is True
    assert bridge.active and not sock.closed and env.posts == []


async def test_a_failed_check_drops_the_step_and_keeps_the_call(env, monkeypatch):
    from app.core import api_user_scope

    bridge, sock = await env.attach(mode="chat")

    def unreachable(*args):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(api_user_scope, "call_refusal", unreachable)
    await _tool(bridge, "submit_to_chat", request="Do this")
    assert turns.get_queued_turns(SID) == []
    assert bridge.active and not sock.closed


@pytest.mark.parametrize("session_key", [None, KEY_ID])
async def test_the_owners_call_is_never_checked(env, monkeypatch, session_key):
    """On the owner's own chat and on one that a key started."""
    from app.core import api_user_scope

    monkeypatch.setattr(api_user_scope, "call_refusal",
                        lambda *a: pytest.fail("the owner's call was checked"))
    bridge, sock = await env.attach(mode="chat", key=None, api_user_id=session_key)
    assert bridge._access_task is None
    for how in ("rotate", "disable", "delete"):
        await env.change(how)
    await _tool(bridge, "submit_to_chat", request="Do this")
    (turn,) = turns.get_queued_turns(SID)
    assert not turn["payload"].get("api_user_id")
    assert _outputs(sock)[0]["ok"] is True
    assert bridge.active and not sock.closed
    assert await vb.registry.detach(SID)
    assert bridge.stop_reason == "hangup" and env.posts == []
