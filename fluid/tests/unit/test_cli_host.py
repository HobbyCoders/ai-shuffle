"""The standalone CLI host: Task and Monitor work without an embedding app.

Offline end to end — a scripted provider drives the parent (and, for Task, the
child) through spawn → park → completion → wake. Monitor runs a real short
``python -c`` subprocess so the detached-process path is exercised on every
platform the suite runs on.
"""

import asyncio
import io
import json
import sys
from collections.abc import AsyncIterator

import pytest

import fluid.cli.repl as repl_mod
import fluid.engine.background as background_mod
from fluid.cli.__main__ import run_once
from fluid.cli.config import host_of, make_engine
from fluid.cli.host import GENERIC_SUBAGENT_PROMPT, CliHost, Worker
from fluid.config.loader import BUILTIN_DEFAULTS, deep_merge
from fluid.config.model import HarnessConfig
from fluid.engine.native import NativeLoop
from fluid.events import (
    PermissionRequest,
    SessionParked,
    SessionWoken,
    SubagentEvent,
    UserTurn,
)
from fluid.providers.base import ProviderCaps, ProviderRequest, StreamChunk
from fluid.store.base import MemoryStore
from tests.fixtures.faulty_store import FaultyStore
from tests.unit.test_tool_loop import ScriptedProvider, _error, _text, _tool

PY = sys.executable


def _config(tmp_path, **overrides) -> HarnessConfig:
    d = deep_merge(BUILTIN_DEFAULTS, {"cwd": str(tmp_path), **overrides})
    return HarnessConfig.from_dict(d)


async def _allow(event: PermissionRequest) -> str:
    return "allow"


def _monitor_call(command: str, tuid: str = "call-mon") -> list[StreamChunk]:
    return _tool(tuid, "Monitor", json.dumps({"command": command}))


def _task_call(mode: str, agent: str = "helper", tuid: str = "call-task") -> list[StreamChunk]:
    return _tool(
        tuid, "Task",
        json.dumps({"agent": agent, "prompt": "find the answer", "mode": mode, "label": "research"}),
    )


def _system_text(request: ProviderRequest) -> str:
    system = request.system
    if isinstance(system, list):
        return "\n".join(str(b.get("text", "")) for b in system)
    return system or ""


class RoutingProvider:
    """Parent and child share one ProviderClient; scripts are picked by the
    system prompt so each engine replays its own story."""

    name = "anthropic"
    caps = ProviderCaps(explicit_cache_breakpoints=True, max_cache_breakpoints=4)

    def __init__(self, parent: list[list[StreamChunk]], child: list[list[StreamChunk]],
                 child_marker: str = GENERIC_SUBAGENT_PROMPT[:40]) -> None:
        self.parent, self.child, self.marker = parent, child, child_marker
        self.parent_calls = 0
        self.child_calls = 0
        self.requests: list[ProviderRequest] = []
        self.child_requests: list[ProviderRequest] = []

    async def stream(self, request: ProviderRequest) -> AsyncIterator[StreamChunk]:
        self.requests.append(request)
        if self.marker in _system_text(request):
            self.child_requests.append(request)
            script = self.child[min(self.child_calls, len(self.child) - 1)]
            self.child_calls += 1
        else:
            script = self.parent[min(self.parent_calls, len(self.parent) - 1)]
            self.parent_calls += 1
        for chunk in script:
            yield chunk


# ── Monitor ──


async def test_monitor_receipt_park_finish_wake_in_one_shot_run(tmp_path) -> None:
    provider = ScriptedProvider([
        _monitor_call(f'"{PY}" -c "print(\'hi from monitor\')"'),
        _text("Started the build; waiting."),
        _text("The monitored command finished."),
    ])
    out = io.StringIO()
    store = MemoryStore()

    rc = await run_once(_config(tmp_path), store, "watch it", provider=provider,
                        out=out, on_permission=_allow)

    assert rc == 0
    text = out.getvalue()
    assert "Monitoring started" in text
    assert "[parked]" in text
    assert "[woken]" in text
    assert "[background] finished" in text
    assert "The monitored command finished." in text
    assert provider.calls == 3
    wake = provider.requests[-1].messages[-1].text()
    assert "hi from monitor" in wake
    assert "exit code 0" in wake


def _worker_ending(event) -> bool:
    return isinstance(event, SubagentEvent) and event.kind == "finished"


@pytest.fixture
def quick_store_retry(monkeypatch):
    monkeypatch.setattr(background_mod, "_BACKGROUND_STORE_RETRY_BASE_SECONDS", 0.01)
    monkeypatch.setattr(repl_mod, "_BACKGROUND_IDLE_CHECK_SECONDS", 0.05)


class _ReplyAfter(ScriptedProvider):
    """Holds reply ``at`` (the second by default) until ``ready()``, so a
    worker an earlier one started ends while the foreground turn still runs."""

    def __init__(self, scripts, ready, at: int = 1) -> None:
        super().__init__(scripts)
        self.ready = ready
        self.at = at

    async def stream(self, request: ProviderRequest) -> AsyncIterator[StreamChunk]:
        if self.calls == self.at:
            while not self.ready():
                await asyncio.sleep(0.005)
        async for chunk in super().stream(request):
            yield chunk


async def test_one_shot_run_waits_out_a_refused_worker_ending(
    tmp_path, monkeypatch, quick_store_retry,
) -> None:
    # The worker ends during the foreground reply. The store refuses its
    # ending then and again as the turn ends, and takes it on the timer's
    # try. The run neither exits on the reply nor loses the result: it waits
    # for that retry and then for the wake turn (#1769).
    monkeypatch.setattr(background_mod, "_BACKGROUND_STORE_RETRY_BASE_SECONDS", 0.2)
    store = FaultyStore(tmp_path / "sessions")
    fault = store.arm("append_event", "refuse", match=_worker_ending, times=2)
    provider = _ReplyAfter([
        _monitor_call(f'"{PY}" -c "print(\'hi from monitor\')"'),
        _text("Started the build; waiting."),
        _text("The monitored command finished."),
    ], ready=lambda: fault.fired >= 1)
    out = io.StringIO()

    rc = await asyncio.wait_for(
        run_once(_config(tmp_path), store, "watch it", provider=provider,
                 out=out, on_permission=_allow),
        timeout=20,
    )

    assert fault.fired == 2
    assert rc == 0
    assert "[background] finished" in out.getvalue()
    assert provider.calls == 3
    assert "hi from monitor" in provider.requests[-1].messages[-1].text()


@pytest.mark.parametrize("worker_first", [True, False],
                         ids=["worker-ends-first", "turn-ends-first"])
async def test_one_shot_run_fails_when_a_worker_ending_cannot_be_saved(
    tmp_path, quick_store_retry, worker_first,
) -> None:
    # Worker first: the run must not exit 0 on the reply. Turn first: the
    # run, waiting on the worker, must not hang once its ending is given up
    # on (nothing is announced for it).
    store = FaultyStore(tmp_path / "sessions")
    fault = store.arm("append_event", "refuse", match=_worker_ending, times=99)
    command = (f'"{PY}" -c "print(\'hi from monitor\')"' if worker_first
               else f'"{PY}" -c "import time; time.sleep(0.5); print(\'hi from monitor\')"')
    provider = _ReplyAfter([
        _monitor_call(command),
        _text("Started the build; waiting."),
        _text("never reached"),
    ], ready=(lambda: fault.fired >= 1) if worker_first else (lambda: True))
    out = io.StringIO()

    rc = await asyncio.wait_for(
        run_once(_config(tmp_path), store, "watch it", provider=provider,
                 out=out, on_permission=_allow),
        timeout=20,
    )

    # Not a silent success: the result is not saved, and the run says so.
    assert rc == 1
    assert "could not save the result of background task" in out.getvalue()
    assert provider.calls == 2


class _FirstTwiceSecondOnce:
    """Refuses the first worker's ending twice and the second's once."""

    def __init__(self) -> None:
        self.order: list[str] = []
        self.refused: dict[str, int] = {}

    def __call__(self, event) -> bool:
        if not _worker_ending(event):
            return False
        if event.task_id not in self.order:
            self.order.append(event.task_id)
        allowed = 2 if event.task_id == self.order[0] else 1
        if self.refused.get(event.task_id, 0) >= allowed:
            return False
        self.refused[event.task_id] = self.refused.get(event.task_id, 0) + 1
        return True


@pytest.mark.parametrize("failing", ["A", "B"], ids=["wake-a-fails", "wake-b-fails"])
async def test_one_shot_run_keeps_reading_while_store_retries_settle(
    tmp_path, monkeypatch, quick_store_retry, failing,
) -> None:
    # Worker A's ending is refused twice; B's ending, later, saves A but is
    # refused itself; wake A's turn end saves B, and wake B starts, all
    # before A's retry timer fires. The run must read on through wake B, and
    # either wake failing makes it exit 1 with that error: wake A's failure
    # is not undone by wake B succeeding after it.
    monkeypatch.setattr(background_mod, "_BACKGROUND_STORE_RETRY_BASE_SECONDS", 2.0)
    store = FaultyStore(tmp_path / "sessions")
    refusals = _FirstTwiceSecondOnce()
    store.arm("append_event", "refuse", match=refusals, times=3)
    go = tmp_path / "b-may-end"
    b_command = (f'"{PY}" -c "import os, time; '
                 f'[time.sleep(0.01) for _ in iter(lambda: os.path.exists({str(go)!r}), True)]; '
                 f'print(\'b done\')"')
    wakes = {
        "A": [_error("wake A blew up", {"input_tokens": 10}), _text("Noted B.")],
        "B": [_text("Noted A."), _error("wake B blew up", {"input_tokens": 10})],
    }[failing]
    provider = _ReplyAfter([
        _monitor_call(f'"{PY}" -c "print(\'a done\')"', tuid="call-a"),
        _monitor_call(b_command, tuid="call-b"),
        _text("Started both; waiting."),
        *wakes,
    ], ready=lambda: bool(refusals.order), at=2)

    async def release_b() -> None:
        # B may end once the main turn's end has refused A again.
        while not refusals.order or refusals.refused[refusals.order[0]] < 2:
            await asyncio.sleep(0.005)
        go.touch()

    releaser = asyncio.create_task(release_b())
    out = io.StringIO()
    try:
        rc = await asyncio.wait_for(
            run_once(_config(tmp_path), store, "watch both", provider=provider,
                     out=out, on_permission=_allow),
            timeout=30,
        )
    finally:
        releaser.cancel()
    text = out.getvalue()
    assert len(refusals.order) == 2, text
    assert f"wake {failing} blew up" in text
    assert ("Noted B." if failing == "A" else "Noted A.") in text
    assert rc == 1
    assert provider.calls == 5


class _SilentAt(ScriptedProvider):
    """Call ``at`` starts its reply and then goes silent until cancelled."""

    def __init__(self, scripts, at: int) -> None:
        super().__init__(scripts)
        self.at = at
        self.cancelled = asyncio.Event()

    async def stream(self, request: ProviderRequest) -> AsyncIterator[StreamChunk]:
        if self.calls != self.at:
            async for chunk in super().stream(request):
                yield chunk
            return
        self.requests.append(request)
        self.calls += 1
        yield StreamChunk("message_start", {"usage": {"input_tokens": 10}})
        try:
            await asyncio.sleep(60)
        finally:
            self.cancelled.set()


async def test_one_shot_run_fails_when_an_earlier_wake_was_cancelled(
    tmp_path, monkeypatch,
) -> None:
    # Wake A goes silent and the turn watchdog cancels it, which reports an
    # error and then TurnComplete(stop_reason="error") for A. Wake B then
    # succeeds. A's failure still decides the exit code.
    start_watchdog = NativeLoop._start_turn_watchdog

    def short_watchdog(self) -> None:
        self.turn_watchdog_seconds = 0.5
        start_watchdog(self)

    monkeypatch.setattr(NativeLoop, "_start_turn_watchdog", short_watchdog)
    go = tmp_path / "b-may-end"
    b_command = (f'"{PY}" -c "import os, time; '
                 f'[time.sleep(0.01) for _ in iter(lambda: os.path.exists({str(go)!r}), True)]; '
                 f'print(\'b done\')"')
    provider = _SilentAt([
        _monitor_call(f'"{PY}" -c "print(\'a done\')"', tuid="call-a"),
        _monitor_call(b_command, tuid="call-b"),
        _text("Started both; waiting."),
        [],  # wake A: the silent call
        _text("Noted B."),
    ], at=3)

    async def release_b() -> None:
        await provider.cancelled.wait()
        go.touch()

    releaser = asyncio.create_task(release_b())
    out = io.StringIO()
    try:
        rc = await asyncio.wait_for(
            run_once(_config(tmp_path), MemoryStore(), "watch both", provider=provider,
                     out=out, on_permission=_allow),
            timeout=30,
        )
    finally:
        releaser.cancel()
    text = out.getvalue()
    assert "turn watchdog" in text, text
    assert "Noted B." in text
    assert rc == 1
    assert provider.calls == 5


async def test_monitor_nonzero_exit_reports_failed(tmp_path) -> None:
    provider = ScriptedProvider([
        _monitor_call(f'"{PY}" -c "import sys; print(\'boom\'); sys.exit(3)"'),
        _text("waiting"),
        _text("noted the failure"),
    ])
    out = io.StringIO()
    await run_once(_config(tmp_path), MemoryStore(), "go", provider=provider,
                   out=out, on_permission=_allow)
    assert "[background] failed" in out.getvalue()
    wake = provider.requests[-1].messages[-1].text()
    assert "exit code 3" in wake and "boom" in wake


async def test_monitor_cancel_terminates_process_and_wakes_with_cancelled(tmp_path) -> None:
    provider = ScriptedProvider([
        _monitor_call(f'"{PY}" -c "import time; time.sleep(60)"'),
        _text("waiting"),
        _text("ok, cancelled"),
    ])
    store = MemoryStore()
    meta = await store.create_session()
    engine = make_engine(_config(tmp_path, permission={"approval_policy": "never_ask"}),
                         store, provider=provider, session_id=meta.session_id)
    host = host_of(engine)
    assert isinstance(host, CliHost)
    try:
        await engine.submit(UserTurn(content="start"))
        # The parent turn ends while the process sleeps: the session parks.
        for _ in range(200):
            if any(isinstance(e, SessionParked) for e in engine.bus.log(meta.session_id)):
                break
            await asyncio.sleep(0.02)
        running = host.running()
        assert len(running) == 1 and running[0].kind == "monitor"
        worker = running[0]
        assert worker.process is not None and worker.process.returncode is None

        assert await host.cancel(worker.task_id)
        await engine.wait_turn()

        assert worker.process.returncode is not None
        events = engine.bus.log(meta.session_id)
        assert any(isinstance(e, SubagentEvent) and e.kind == "cancelled" for e in events)
        assert any(isinstance(e, SessionWoken) for e in events)
        assert "cancelled" in provider.requests[-1].messages[-1].text()
        assert not await host.cancel(worker.task_id)  # already done
    finally:
        await host.aclose()
        await engine.aclose()


def test_worker_output_buffer_keeps_head_and_tail() -> None:
    w = Worker(task_id="t", kind="monitor", description="x")
    w.feed("A" * 4_000)
    w.feed("B" * 100_000)
    w.feed("END")
    out = w.output()
    assert out.startswith("A" * 4_000)
    assert out.endswith("END")
    assert "[output truncated]" in out


# ── Task ──


async def test_task_background_child_text_reaches_parent_wake(tmp_path) -> None:
    provider = RoutingProvider(
        parent=[_task_call("background"), _text("delegated; waiting"), _text("42 it is")],
        child=[_text("The answer is 42.")],
    )
    out = io.StringIO()
    store = MemoryStore()

    rc = await run_once(_config(tmp_path), store, "research", provider=provider,
                        out=out, on_permission=_allow)

    assert rc == 0
    text = out.getvalue()
    assert "[background] started" in text
    # The scripted child finishes before the parent turn ends, so no park:
    # the completion queues and wakes the session right after TurnComplete.
    assert "[woken]" in text
    assert "42 it is" in text
    assert provider.child_calls == 1
    assert provider.parent_calls == 3
    assert "The answer is 42." in provider.requests[-1].messages[-1].text()
    # The child does not get a Task tool of its own (no recursive fan-out).
    child_tools = {t["name"] for t in provider.child_requests[0].tools}
    assert "Task" not in child_tools
    assert "Monitor" in child_tools
    # The child has its own session in the shared store.
    assert len(store._sessions) == 2


async def test_task_child_of_unattended_run_answers_askuser_in_turn(tmp_path, monkeypatch) -> None:
    from fluid.events import QuestionRequest
    from fluid.tools.builtins import ask_user

    monkeypatch.setattr(sys, "stdin", io.StringIO())  # a piped one-shot run
    question = json.dumps({"questions": [{"question": "Which region?"}]})
    provider = RoutingProvider(
        parent=[_task_call("sync"), _text("done")],
        child=[_tool("child-ask", "AskUser", question), _text("picked one")],
    )
    store = MemoryStore()
    await run_once(_config(tmp_path), store, "go", provider=provider,
                   out=io.StringIO(), on_permission=_allow)
    assert provider.child_calls == 2
    child_tools = {t["name"]: t for t in provider.child_requests[0].tools}
    assert child_tools["AskUser"]["description"] == ask_user.describe(attended=False)
    block = provider.child_requests[-1].messages[-1].content[-1]
    assert "".join(p.text for p in block.content) == ask_user.NO_USER_ANSWER
    for sid in list(store._sessions):
        events = await store.events_since(sid, 0)
        assert not any(isinstance(e, QuestionRequest) for e in events)


@pytest.mark.parametrize("mode", ["sync", "Sync", " sync "])
async def test_task_sync_returns_child_text_inline(tmp_path, mode, isolate_home) -> None:
    provider = RoutingProvider(
        parent=[_task_call(mode), _text("done")],
        child=[_text("sync child report")],
    )
    out = io.StringIO()
    await run_once(_config(tmp_path), MemoryStore(), "go", provider=provider,
                   out=out, on_permission=_allow)
    text = out.getvalue()
    assert "[tool] sync child report" in text
    assert "[parked]" not in text
    assert provider.parent_calls == 2
    # The child's report rides back as the Task tool_result block.
    result_block = provider.requests[-1].messages[-1].content[0]
    assert result_block.content[0].text == "sync child report"
    assert not result_block.is_error

    # A real session start writes no environment facts into the CLI's default
    # continual store (this test's private home): they are probed live.
    memories = isolate_home / ".fluid" / "skills" / "memories.json"
    entries = (json.loads(memories.read_text(encoding="utf-8"))["entries"]
               if memories.exists() else [])
    assert not [e for e in entries if str(e.get("key") or "").startswith("env.")]


async def test_task_uses_agent_definition_prompt_and_tools(tmp_path) -> None:
    agents = tmp_path / ".agents" / "agents"
    agents.mkdir(parents=True)
    (agents / "helper.md").write_text(
        "---\nname: helper\ndescription: finds things\ntools: Read, Grep\n---\n"
        "You are HELPER-PROMPT. Only read.\n",
        encoding="utf-8",
    )
    provider = RoutingProvider(
        parent=[_task_call("sync"), _text("done")],
        child=[_text("helper says hi")],
        child_marker="HELPER-PROMPT",
    )
    out = io.StringIO()
    await run_once(_config(tmp_path), MemoryStore(), "go", provider=provider,
                   out=out, on_permission=_allow)
    assert "helper says hi" in out.getvalue()
    assert provider.child_calls == 1
    child_req = provider.child_requests[0]
    assert "HELPER-PROMPT" in _system_text(child_req)
    assert GENERIC_SUBAGENT_PROMPT not in _system_text(child_req)
    assert {t["name"] for t in child_req.tools} == {"Read", "Grep"}


@pytest.mark.parametrize("effort", [None, "low", "xhigh", "ultra"])
async def test_task_child_request_inherits_live_caller_effort_not_profile(tmp_path, effort) -> None:
    from fluid.context.agents import AgentDefinition

    provider = ScriptedProvider([_text("child finished")])
    store = MemoryStore()
    meta = await store.create_session()
    engine = make_engine(_config(tmp_path), store, provider=provider, session_id=meta.session_id)
    host = host_of(engine)
    engine.effort = effort  # The effective session setting, absent from HarnessConfig.
    engine.ctx.extra["agent_registry"] = {"helper": AgentDefinition(
        name="helper", path="helper.md", body="Only answer the delegated task.",
        model="gpt-6-astra", raw={"effort": "medium"},
    )}
    try:
        outcome = await host.task_dispatch({"agent": "helper", "prompt": "respond", "mode": "sync"}, engine.ctx)
        assert not outcome.is_error
        assert outcome.text == "child finished"
        assert len(provider.requests) == 1
        request = provider.requests[0]
        assert request.effort == effort
        # Effort inheritance does not discard the child's selected model.
        assert request.model == "gpt-6-astra"
    finally:
        await host.aclose()
        await engine.aclose()


async def test_child_session_effort_override_and_resume_use_effective_settings(tmp_path) -> None:
    provider = ScriptedProvider([_text("first reply"), _text("resumed reply")])
    store = MemoryStore()
    meta = await store.create_session()
    engine = make_engine(_config(tmp_path), store, provider=provider, session_id=meta.session_id)
    host = host_of(engine)
    engine.effort = "xhigh"
    worker = Worker(task_id="first", kind="task", description="helper")
    child = resumed = None
    try:
        child = await host._build_child(None, worker)
        assert child.effort == "xhigh"
        await host._run_child(child, worker.worker_session_id, UserTurn(content="respond"))
        assert provider.requests[-1].effort == "xhigh"
        await child.aclose()
        child = None

        engine.effort = "high"
        resumed_worker = Worker(task_id="resumed", kind="task", description="helper")
        resumed = await host._build_child(None, resumed_worker, session_id=worker.worker_session_id)
        assert resumed.effort == "high"
        # An explicit child-session change after construction takes precedence.
        resumed.effort = "low"
        await host._run_child(resumed, resumed_worker.worker_session_id, UserTurn(content="continue"))
        assert resumed_worker.worker_session_id == worker.worker_session_id
        assert provider.requests[-1].effort == "low"
    finally:
        if child is not None:
            await child.aclose()
        if resumed is not None:
            await resumed.aclose()
        await host.aclose()
        await engine.aclose()


async def test_child_permission_requests_route_to_responder(tmp_path) -> None:
    asked: list[PermissionRequest] = []

    async def responder(event: PermissionRequest) -> str:
        asked.append(event)
        return "allow" if event.name == "Task" else "deny"

    provider = RoutingProvider(
        parent=[_task_call("sync"), _text("done")],
        child=[
            _tool("c1", "Write", json.dumps({"file_path": str(tmp_path / "x"), "content": "x"})),
            _text("could not write"),
        ],
    )
    out = io.StringIO()
    await run_once(_config(tmp_path, permission={"approval_policy": "always_ask"}),
                   MemoryStore(), "go", provider=provider, out=out, on_permission=responder)
    names = [e.name for e in asked]
    assert "Task" in names and "Write" in names
    assert not (tmp_path / "x").exists()
    assert "could not write" in out.getvalue()


async def test_background_task_cancel(tmp_path) -> None:
    release = asyncio.Event()

    class SlowChildProvider(RoutingProvider):
        async def stream(self, request):
            if self.marker in _system_text(request):
                await release.wait()
            async for chunk in super().stream(request):
                yield chunk

    provider = SlowChildProvider(
        parent=[_task_call("background"), _text("waiting"), _text("fine, cancelled")],
        child=[_text("never delivered")],
    )
    store = MemoryStore()
    meta = await store.create_session()
    engine = make_engine(_config(tmp_path, permission={"approval_policy": "never_ask"}),
                         store, provider=provider, session_id=meta.session_id)
    host = host_of(engine)
    try:
        await engine.submit(UserTurn(content="start"))
        for _ in range(200):
            if any(isinstance(e, SessionParked) for e in engine.bus.log(meta.session_id)):
                break
            await asyncio.sleep(0.02)
        worker = host.running()[0]
        assert worker.kind == "task" and worker.worker_session_id is not None
        assert await host.cancel(worker.task_id)
        await engine.wait_turn()
        events = engine.bus.log(meta.session_id)
        assert any(isinstance(e, SubagentEvent) and e.kind == "cancelled" for e in events)
        assert any(isinstance(e, SessionWoken) for e in events)
        assert "never delivered" not in provider.requests[-1].messages[-1].text()
    finally:
        release.set()
        await host.aclose()
        await engine.aclose()


async def test_host_close_kills_running_monitor(tmp_path) -> None:
    provider = ScriptedProvider([
        _monitor_call(f'"{PY}" -c "import time; time.sleep(60)"'),
        _text("waiting"),
    ])
    store = MemoryStore()
    meta = await store.create_session()
    engine = make_engine(_config(tmp_path, permission={"approval_policy": "never_ask"}),
                         store, provider=provider, session_id=meta.session_id)
    host = host_of(engine)
    await engine.submit(UserTurn(content="start"))
    for _ in range(200):
        if host.running():
            break
        await asyncio.sleep(0.02)
    worker = host.running()[0]
    await host.aclose()
    await engine.aclose()
    assert worker.process.returncode is not None
    assert worker.done


def test_make_engine_without_host_leaves_tools_unavailable(tmp_path) -> None:
    engine = make_engine(_config(tmp_path), MemoryStore(),
                         provider=ScriptedProvider([_text("x")]), background_host=False)
    assert host_of(engine) is None
    assert "task_dispatch" not in engine.ctx.extra


def test_worker_finish_note_is_deferred_until_turn_end() -> None:
    """A worker finishing mid-stream must not splice into the answer text."""
    import io

    from fluid.cli.repl import render_event
    from fluid.events.model import SubagentEvent, TextDelta, TurnComplete

    out = io.StringIO()
    render_event(TextDelta(session_id="s", index=0, text="The answer is"), out)
    render_event(
        SubagentEvent(session_id="s", kind="finished", task_id="t1", description="slow job"), out
    )
    render_event(TextDelta(session_id="s", index=0, text=" forty-two."), out)
    render_event(TurnComplete(session_id="s", stop_reason="end_turn", num_model_calls=1), out)
    text = out.getvalue()
    assert "The answer is forty-two." in text
    assert text.index("t1") > text.index("forty-two.")


# ── serving monitors do not hold the run; workers inherit the parent's surface ──


def _serving_call(command: str, tuid: str = "call-serve") -> list[StreamChunk]:
    return _tool(tuid, "Monitor", json.dumps({"command": command, "serves": True}))


async def test_serving_monitor_does_not_hold_the_run(tmp_path) -> None:
    # A dev server never exits. Before ``serves`` reached the host, fluid run
    # waited on it forever; now the run ends when the turn does and the
    # server is stopped with the host.
    provider = ScriptedProvider([
        _serving_call(f'"{PY}" -c "import time; time.sleep(60)"'),
        _text("Server is up."),
    ])
    out = io.StringIO()
    rc = await asyncio.wait_for(
        run_once(_config(tmp_path), MemoryStore(), "serve", provider=provider,
                 out=out, on_permission=_allow),
        timeout=20,
    )
    assert rc == 0
    assert provider.calls == 2
    assert "Server is up." in out.getvalue()


async def test_host_pending_excludes_serving_workers() -> None:
    host = CliHost(config=None, store=None)
    job = Worker(task_id="mon_1", kind="monitor", description="pytest")
    server = Worker(task_id="mon_2", kind="monitor", description="npm run dev", serves=True)
    host.workers = {job.task_id: job, server.task_id: server}
    assert {w.task_id for w in host.running()} == {"mon_1", "mon_2"}
    assert [w.task_id for w in host.pending()] == ["mon_1"]
    assert host.busy()
    job.status = "finished"
    assert not host.busy()


async def test_subagent_surface_stays_inside_the_parents(tmp_path) -> None:
    agents = tmp_path / ".agents" / "agents"
    agents.mkdir(parents=True)
    (agents / "helper.md").write_text(
        "---\nname: helper\ndescription: finds things\ntools: Read, Grep, Write\n---\n"
        "You are HELPER-PROMPT.\n",
        encoding="utf-8",
    )
    provider = RoutingProvider(
        parent=[_task_call("sync"), _text("done")],
        child=[_text("helper says hi")],
        child_marker="HELPER-PROMPT",
    )
    out = io.StringIO()
    config = _config(tmp_path, tools={"allowed": ["Read", "Grep", "Task"]})
    await run_once(config, MemoryStore(), "go", provider=provider,
                   out=out, on_permission=_allow)
    assert "helper says hi" in out.getvalue()
    child_req = provider.child_requests[0]
    # Write was asked for by the definition but the parent cannot write.
    assert {t["name"] for t in child_req.tools} == {"Read", "Grep"}


async def test_subagent_without_a_definition_gets_the_parents_surface(tmp_path) -> None:
    provider = RoutingProvider(
        parent=[_task_call("sync", agent=""), _text("done")],
        child=[_text("generic says hi")],
    )
    out = io.StringIO()
    config = _config(tmp_path, tools={"allowed": ["Read", "Task"]})
    await run_once(config, MemoryStore(), "go", provider=provider,
                   out=out, on_permission=_allow)
    assert "generic says hi" in out.getvalue()
    child_req = provider.child_requests[0]
    assert {t["name"] for t in child_req.tools} == {"Read"}


def _family_rules(skills_dir) -> tuple[str, str]:
    from fluid.codemode import behavior
    from fluid.codemode.skills import SkillStore

    store = SkillStore(skills_dir)
    gpt = "When opening a pull request: open a real PR, never a draft."
    claude = "When reporting: lead with the result, then the blocker."
    for family, text in (("gpt", gpt), ("claude", claude)):
        store.save_memory(text, provenance="user", protected=True,
                          key=behavior.rule_key(family, text), when="When working with the owner")
    return gpt, claude


async def test_a_model_switch_to_another_family_swaps_the_behaviour_rules(tmp_path) -> None:
    from fluid.cli.repl import Repl

    gpt, claude = _family_rules(tmp_path / "skills")
    store = MemoryStore()
    meta = await store.create_session()
    config = _config(tmp_path, continual=True, skills_dir=str(tmp_path / "skills"),
                     model_override="gpt-6.2-sol")
    engine = make_engine(config, store, provider=ScriptedProvider([]), session_id=meta.session_id,
                         background_host=False)
    try:
        assert gpt in engine.system and claude not in engine.system
        repl = Repl(engine, meta.session_id, out=io.StringIO())
        assert await repl.dispatch_slash("/model claude-opus-5-5")
        assert engine.model == "claude-opus-5-5"
        assert claude in engine.system and gpt not in engine.system
        assert claude in "".join(s.text for s in engine.system_sections.sections)
        # Same family: the prompt (and its cached prefix) is left alone.
        before = engine.system
        assert await repl.dispatch_slash("/model claude-sonnet-5")
        assert engine.system is before
    finally:
        await engine.aclose()


async def test_a_subagent_gets_the_rules_of_the_model_it_runs_on(tmp_path) -> None:
    gpt, claude = _family_rules(tmp_path / "skills")
    provider = ScriptedProvider([_text("child finished")])
    store = MemoryStore()
    meta = await store.create_session()
    config = _config(tmp_path, continual=True, skills_dir=str(tmp_path / "skills"),
                     model_override="gpt-6.2-sol")
    engine = make_engine(config, store, provider=provider, session_id=meta.session_id)
    engine.model = "claude-opus-5-5"  # the parent switched; a child still runs the default
    host = host_of(engine)
    try:
        outcome = await host.task_dispatch({"prompt": "respond", "mode": "sync"}, engine.ctx)
        assert not outcome.is_error
        [request] = provider.requests
        assert request.model == "gpt-6.2-sol"
        assert gpt in request.system and claude not in request.system
    finally:
        await host.aclose()
        await engine.aclose()
