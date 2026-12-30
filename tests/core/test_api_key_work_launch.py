"""Work belongs to the requester of the run that launched it, and so does its report.

Turns run in the real runtime and direct runs through their real routes; each launches
work with the real tool, and the work's own completion wakes the chat. Only the
provider is fake.
"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest

import app.core.query_engine  # noqa: F401 — binds the real session pool before a test replaces it
from app.core import api_user_scope, provider_agent, query_background, query_engine, session_runtime, swarm
from app.core import turn_scheduler
from app.core.provider import session_admission
from app.core.provider.events import TaskStartedMessage
from app.core.task_registry import task_registry
from app.db import background_tasks, database, turns, wakeups
from tests.core.test_api_key_lifetime import BY_KEY, OWNER, SPOKEN, _chat, _holds, _ran
from tests.core.test_api_key_lifetime import _clean_state as _clean_state
from tests.core.test_api_key_lifetime import kicks as kicks
from tests.core.test_api_key_owner_settings import _fresh as _fresh
from tests.core.test_api_key_owner_settings import _hold, _other
from tests.core.test_api_key_requester import _worker
from tests.core.test_api_key_requester import http as http
from tests.core.test_session_runtime import _runtime_env
from tests.core.test_voice_bridge import _stop_bridges as _stop_bridges
from tests.core.test_voice_bridge import fake_sockets as fake_sockets
from tests.core.test_voice_call_access_end import KEY_ID, SID, _cleaned_up, _until
from tests.core.test_voice_call_access_end import env as env
from tests.core.test_voice_call_access_end import waiting as waiting
from tests.mcp.tool_helpers import builtin_tools_by_name

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _no_lease():
    session_admission.clear()
    yield
    session_admission.clear()


@pytest.fixture
def chat(env, waiting, kicks, monkeypatch):
    from app.api import query

    monkeypatch.setattr(query, "_refuse_unready_leg", AsyncMock())
    database.create_project("p-1", "Project", None, "p-1")
    _chat(mode=None, project_id="p-1")


def _queue(payload, source="user", **fields):
    return turns.enqueue_turn(SID, source, prompt="work", profile_id="caller", payload=payload, **fields)


async def _runs(turn, launch=None):
    """Run a queued turn in the real runtime; ``launch`` is what its agent does."""
    async def pump(**_kwargs):
        if launch:
            await launch()
        yield {"type": "done", "metadata": {}}

    with _runtime_env(pump=pump), patch("app.core.task_registry.task_registry", task_registry):
        await session_runtime.SessionRuntime(turns.get_turn(turn["id"])).execute()
    assert turns.get_turn(turn["id"])["state"] in ("completed", "parked"), turns.get_turn(turn["id"])


async def _runs_directly(http, route, launch):
    """A run of the key that goes past the turn queue."""
    done = asyncio.Event()

    async def background(*_args, **_kwargs):
        await launch()
        done.set()

    async def streamed(*_args, **_kwargs):
        await launch()
        done.set()
        yield {"type": "done", "session_id": SID, "metadata": {}}

    async def headless(*_args, **_kwargs):
        await background()
        return {"response": "", "session_id": SID, "metadata": {}}

    with patch.object(query_background, "_run_background_query", background), \
            patch.object(query_engine, "_stream_query_turn", streamed), \
            patch.object(query_engine, "_execute_query_turn", headless):
        response = await http("POST", route, by_key=True, json={
            "prompt": "theirs", "session_id": SID, "profile": "caller"})
        assert response.status_code == 200, response.text
        await asyncio.wait_for(done.wait(), 10)
        assert await _until(lambda: SID not in session_admission._holders)


# -- what an agent launches, and how that work reports ----------------------

def _task(_monkeypatch):
    launched = []

    async def launch():
        launched.append((await _worker(SID))["session_id"])

    async def ends():
        await provider_agent._notify_caller_terminal(SID, launched[0], launched[0], "completed", "done")
    return launch, ends


def _swarm(monkeypatch):
    from app.core import task_dispatch

    end = asyncio.Event()

    async def worker(**kwargs):
        await end.wait()
        return provider_agent.WorkerOutcome(ok=True, session_id=kwargs["worker_session_id"], report="done")

    monkeypatch.setattr(swarm, "persist", AsyncMock())
    monkeypatch.setattr(task_dispatch, "_await_worker_registration", AsyncMock(return_value=True))
    monkeypatch.setattr(provider_agent, "dispatch_worker", worker)

    async def launch():
        tool = builtin_tools_by_name(SID, profile_id="caller", model="opus", workflow_guidance=True)["Swarm"]
        result = await tool.handler({"action": "start", "tasks": [{"id": "a", "agent": "helper", "prompt": "one"}]})
        assert not result.get("isError"), result

    async def ends():
        end.set()
    return launch, ends


def _command(_monkeypatch):
    async def launch():
        # As the engine reports a background command and its launch.
        task_registry.mark_background_launch(SID, "use-1")
        query_engine._record_task_message(SID, TaskStartedMessage(
            subtype="task_started", data={}, task_id="command-1", description="Build", uuid="u", session_id=SID,
            tool_use_id="use-1", task_type="local_bash"))

    async def ends():
        task_registry.complete_task(SID, "command-1", "completed", notify=False)
        await turn_scheduler.on_task_terminal(
            SID, {"task_id": "command-1", "status": "completed", "summary": "done"})
    return launch, ends


def _timer(_monkeypatch):
    async def launch():
        tool = builtin_tools_by_name(SID, profile_id="caller", model="opus")["ScheduleWakeup"]
        await tool.handler({"delaySeconds": 3600, "prompt": "later"})

    async def ends():
        from app.core import wakeup_service
        (stored,) = wakeups.get_session_wakeups(SID)
        await wakeup_service._fire(stored)
    return launch, ends


WORK = pytest.mark.parametrize("work", [_task, _swarm, _command, _timer], ids=["task", "swarm", "command", "timer"])
ROUTES = pytest.mark.parametrize("route", ["/conversation/start", "/conversation/stream", "/query"])


async def _woken():
    assert await _until(lambda: turns.get_queued_turns(SID)), "nothing woke the chat"
    return [api_user_scope.owner_asked(turn["payload"], turn["source"]) for turn in turns.get_queued_turns(SID)]


@WORK
@ROUTES
async def test_work_of_a_direct_run_reports_to_its_key(chat, http, monkeypatch, work, route):
    launch, ends = work(monkeypatch)
    async with _cleaned_up():
        await _runs(_queue(OWNER))
        await _runs_directly(http, route, launch)
        await ends()
        assert await _woken() == [False]


@WORK
@pytest.mark.parametrize("asked", [OWNER, SPOKEN, BY_KEY], ids=["typed", "spoken", "key"])
@pytest.mark.parametrize("later", ["turn", "direct"])
async def test_work_reports_to_whoever_launched_it(chat, http, monkeypatch, work, asked, later):
    """Whoever's request ran after the launch."""
    launch, ends = work(monkeypatch)
    async with _cleaned_up():
        await _runs(_queue(asked), launch)
        if later == "direct":
            await _runs_directly(http, "/conversation/start", AsyncMock())
        else:
            await _runs(_queue(_other(asked)))
        await ends()
        assert await _woken() == [asked is not BY_KEY]


@WORK
@pytest.mark.parametrize("asked", [OWNER, BY_KEY], ids=["owner", "key"])
async def test_work_of_a_request_that_a_retry_overtook(chat, monkeypatch, work, asked):
    """The retry was queued later and runs first, so its input order is higher."""
    launch, ends = work(monkeypatch)
    async with _cleaned_up():
        request = _queue(asked)
        other = {"api_user_id": KEY_ID, **({} if asked is OWNER else {"owner_asked": True})}
        retry = _queue(other, "unpark", at_front=True)
        assert retry["insert_order"] > request["insert_order"]
        await _runs(retry)
        await _runs(request, launch)
        await ends()
        assert await _woken() == [asked is OWNER]


async def test_a_direct_run_is_its_keys_beside_a_turn_that_never_recorded_its_end(chat, http):
    seen = []

    async def launch():
        seen.append((api_user_scope.asking_key(SID),
                     api_user_scope.owner_asks(SID, database.get_session(SID))))

    async with _cleaned_up():
        assert turns.start_turn(_queue(OWNER)["id"])["state"] == "running"
        await _runs_directly(http, "/conversation/start", launch)
        assert seen == [(KEY_ID, False)]


@pytest.mark.parametrize("asked", [OWNER, BY_KEY], ids=["owner", "key"])
@pytest.mark.parametrize("key", ["on", "deleted"])
async def test_a_swarm_that_wakes_the_chat_leaves_later_work_to_its_requester(env, waiting, monkeypatch, asked, key):
    """A member's message starts a turn, and the next request runs right after it."""
    from app.core import task_dispatch, turn_manager

    if key == "deleted" and asked is OWNER:
        pytest.skip("a deleted key's request does not start")
    speak, end, woken, results = asyncio.Event(), asyncio.Event(), asyncio.Event(), []
    monkeypatch.setattr(swarm, "persist", AsyncMock())
    monkeypatch.setattr(task_dispatch, "_await_worker_registration", AsyncMock(return_value=True))
    started = []

    async def worker(**kwargs):
        started.append(kwargs)
        if len(started) == 1:
            member = kwargs["worker_session_id"]
            database.create_session(member, "helper", api_user_id=KEY_ID, parent_session_id=SID, is_worker=True,
                                    owner_worker=bool(kwargs.get("for_owner")))
            _ran(member, payload={"api_user_id": KEY_ID, "owner_asked": bool(kwargs.get("for_owner"))},
                 source="provider_agent", state="running")
            await speak.wait()
            assert await turn_scheduler.on_agent_message(SID, member, "a question")
        await end.wait()
        return provider_agent.WorkerOutcome(ok=True, session_id=kwargs["worker_session_id"], report="done")
    monkeypatch.setattr(provider_agent, "dispatch_worker", worker)

    async def pump(**kwargs):
        if "a question" in kwargs["prompt"]:
            woken.set()
            await end.wait()
        elif kwargs["prompt"] == "work":
            results.append(await task_dispatch.dispatch_task_tool(
                {"prompt": "Look", "agent": "helper", "mode": "background"}, caller_session_id=SID))
        yield {"type": "done", "metadata": {}}

    database.create_project("p-1", "Project", None, "p-1")
    _chat(mode=None, project_id="p-1")
    live = _ran(SID, payload=asked, state="running")
    _holds(live)
    async with _cleaned_up():
        with _runtime_env(pump=pump), patch("app.core.task_registry.task_registry", task_registry):
            session_runtime.register_scheduler(turn_scheduler.on_turn_settled)
            turn_manager.register_kick(turn_scheduler.kick)
            tool = builtin_tools_by_name(SID, profile_id="caller", model="opus", workflow_guidance=True)["Swarm"]
            result = await tool.handler({"action": "start", "tasks": [{"id": "a", "agent": "helper", "prompt": "one"}]})
            assert not result.get("isError"), result
            assert await _until(lambda: started)
            session_admission.clear()
            turns.park_turn(live["id"])
            speak.set()
            await asyncio.wait_for(woken.wait(), 10)
            _queue(_other(asked))
            if key == "deleted":
                await env.change("delete")
            end.set()
            assert await _until(lambda: len(started) == 2 or (results and not results[0]["ok"]), 10), turns.get_queued_turns(SID)
            assert results == [] or results[0]["ok"], results
            assert [bool(kwargs.get("for_owner")) for kwargs in started] == [asked is OWNER, asked is not OWNER]
            await swarm.close(SID)
            assert await _until(lambda: SID not in session_admission._holders and not [
                task for task in asyncio.all_tasks() if "_close_after_writes" in repr(task)])


@pytest.mark.parametrize("asked", [OWNER, BY_KEY], ids=["owner", "key"])
async def test_a_restart_finds_the_requester_with_the_work(chat, monkeypatch, asked):
    launch, _ = _command(monkeypatch)
    await _runs(_queue(asked), launch)
    stored = task_registry._tasks[SID]["command-1"]
    background_tasks.upsert_background_task({**stored, "session_id": SID})
    await _runs(_queue(_other(asked)))
    task_registry.reset_all()
    (frame,) = api_user_scope.mark_frames(SID, [{"task_id": "command-1"}])
    assert frame["owner_asked"] == (asked is OWNER)


async def test_work_that_names_no_requester_is_the_keys(chat):
    _ran(SID, payload=OWNER)
    background_tasks.upsert_background_task({
        "task_id": "old", "session_id": SID, "kind": "shell", "status": "running", "turn_order": 1,
        "started_at": "2026-12-01T00:00:00+00:00", "updated_at": "2026-12-01T00:00:00+00:00"})
    frames = api_user_scope.mark_frames(SID, [{"task_id": "old"}, {"task_id": "unknown"}])
    assert [frame["owner_asked"] for frame in frames] == [False, False]


# -- a kept engine ----------------------------------------------------------

@pytest.mark.parametrize("refuses", [False, True], ids=["takes-the-mode", "keeps-its-mode"])
@pytest.mark.parametrize("lane", [query_background, query_engine], ids=["start", "stream"])
async def test_a_direct_run_on_a_kept_engine_asks_under_its_keys_mode(
        env, kicks, monkeypatch, tmp_path, lane, refuses):
    """The engine last ran for the owner, who works here in Bypass."""
    from tests.core.engine_harness import StubPool
    from tests.core.test_busy_write_guard_engine import _reuse_state_with_opts

    database.update_profile("caller", config={"cwd": str(tmp_path), "model": "opus"})
    _chat(mode=None)
    state = _reuse_state_with_opts(perm_mode="bypassPermissions")
    state.callback_refs.update(permission_mode="bypassPermissions", for_owner=True)
    if refuses:
        state.adapter.set_permission_mode.side_effect = RuntimeError("the engine kept its mode")
    monkeypatch.setattr(lane, "get_session_pool", lambda: StubPool(state))
    monkeypatch.setattr(lane, "is_subprocess_alive", lambda _state: True)
    monkeypatch.setattr(lane, "requires_reconnect", lambda *_a: False)
    monkeypatch.setattr("app.core.credential_gate.options_use_subscription", lambda *_a, **_k: False)
    asked = []

    async def send(_prompt):
        asked.append((state.callback_refs["permission_mode"], state.callback_refs["for_owner"]))
        raise RuntimeError("stop at the provider")

    state.adapter.send_query = send
    profile = {"id": "caller", "config": {"cwd": str(tmp_path), "model": "opus"}}
    try:
        if lane is query_background:
            await query_background._run_background_query(SID, "hi", profile, None, None, None, KEY_ID, None)
        else:
            async for _ in query_engine.stream_query("hi", "caller", session_id=SID, api_user_id=KEY_ID):
                pass
    except RuntimeError:
        pass
    state.adapter.set_permission_mode.assert_awaited_once_with("default")
    assert asked == ([] if refuses else [("default", False)]) and state.is_streaming is False


# -- messages held for a chat at rest ---------------------------------------

@ROUTES
@pytest.mark.parametrize("earlier", [BY_KEY, OWNER], ids=["after-the-keys", "after-the-owners"])
async def test_a_timer_of_a_direct_run_has_the_settings_of_that_run(chat, http, monkeypatch, tmp_path, route, earlier):
    """Its agent sets the timer from inside the real run, which has no turn of its own yet."""
    from tests.core.engine_harness import StubPool
    from tests.core.test_busy_write_guard_engine import _reuse_state_with_opts

    database.update_profile("caller", config={"cwd": str(tmp_path), "model": "opus"})
    before = _queue(earlier, overrides={"system_prompt_append": "EARLIER", "tool_allowlist": ["Bash"]})
    assert turns.start_turn(before["id"], None, "runner")
    turns.settle_turn(before["id"], "completed")
    state = _reuse_state_with_opts(perm_mode="default")
    ran = []

    async def send(_prompt):
        (sid,) = session_admission._holders  # ``/query`` starts a chat of its own.
        tool = builtin_tools_by_name(sid, profile_id="caller", model="opus")["ScheduleWakeup"]
        await tool.handler({"delaySeconds": 3600, "prompt": "later"})
        ran.append(sid)
        raise RuntimeError("stop at the provider")

    state.adapter.send_query = send
    state.adapter.connect_with_sdk_options = state.adapter.disconnect = AsyncMock()
    for lane in (query_background, query_engine):
        monkeypatch.setattr(lane, "get_session_pool", lambda: StubPool(state))
        monkeypatch.setattr(lane, "is_subprocess_alive", lambda _state: True)
        monkeypatch.setattr(lane, "requires_reconnect", lambda *_a: False)
    monkeypatch.setattr("app.core.provider.factory.make_adapter", lambda *_a, **_k: state.adapter)
    monkeypatch.setattr("app.core.credential_gate.options_use_subscription", lambda *_a, **_k: False)
    await http("POST", route, by_key=True, json={
        "prompt": "theirs", "session_id": SID, "profile": "caller", "overrides": {"system_prompt_append": "THIS ONE"}})
    assert await _until(lambda: ran and not session_admission._holders, 10)
    (timer,) = wakeups.get_session_wakeups(ran[0])
    settings = json.loads(timer["overrides"])
    assert settings["system_prompt_append"] == "THIS ONE" and "tool_allowlist" not in settings
    assert not timer["owner_asked"]


@pytest.mark.parametrize("asked", [OWNER, BY_KEY], ids=["owner", "key"])
async def test_a_failed_write_keeps_every_held_message(env, kicks, monkeypatch, asked):
    _chat()
    _ran(SID, payload=OWNER)
    _hold(OWNER, BY_KEY)
    (before,) = wakeups.get_session_wakeups(SID)
    turn = _ran(SID, payload=asked, state="running")
    real = wakeups.get_cursor

    def failing(conn):
        """Reads and deletes work; the first row written does not."""
        cursor = real(conn)

        class Cursor:
            def execute(self, sql, *args):
                if sql.lstrip().startswith(("INSERT", "UPDATE")):
                    raise RuntimeError("the write failed")
                return cursor.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(cursor, name)
        return Cursor()

    monkeypatch.setattr(wakeups, "get_cursor", failing)
    try:
        taken = await turn_scheduler.fold_held_peer_messages_for_turn(SID, turn, owners=asked is OWNER)
    except RuntimeError:
        taken = None  # The runtime starts the turn without them.
    monkeypatch.setattr(wakeups, "get_cursor", real)
    assert not taken
    (after,) = wakeups.get_session_wakeups(SID)
    assert after["prompt"] == before["prompt"]
    again = await turn_scheduler.fold_held_peer_messages_for_turn(SID, turn, owners=asked is OWNER)
    assert ("note 0" in again, "note 1" in again) == (asked is OWNER, asked is BY_KEY)
