"""One automatic desktop view per native message, including code mode."""
import asyncio

import pytest

from fluid.codemode.session import CodeModeSession
from fluid.engine.native import NativeLoop
from fluid.events import ToolResult, UserTurn
from fluid.messages import Image, Text, ToolResultBlock
from fluid.permissions.engine import PermissionEngine
from fluid.store.jsonl import JsonlStore
from fluid.tools.registry import StepView, ToolImage, ToolOutcome, ToolRegistry, ToolSpec, current_step_view
from tests.unit.test_bundled_bridge_images import PNG_B64, _served
from tests.unit.test_codemode import _run_python
from tests.unit.test_tool_loop import ScriptedProvider, _text, _tool


def _assert_view(messages):
    results = [b for m in messages for b in m.content if isinstance(b, ToolResultBlock)]
    assert [i.data for b in results for i in b.content if isinstance(i, Image)] == [PNG_B64]
    assert "shot-7" in "".join(t.text for t in results[-1].content if isinstance(t, Text))


@pytest.mark.parametrize("cell", [False, True, "raises"])
async def test_one_final_view(cell, tmp_path):
    registry = ToolRegistry()
    captures = []
    calls = []

    async def act(args, ctx):
        calls.append(1)
        index = len(calls)

        async def capture():
            captures.append(index)
            return ToolOutcome(text="shot-7", images=(ToolImage(media_type="image/png", data=PNG_B64),))

        current_step_view.get().capture = capture
        return ToolOutcome(text="ok")

    registry.register_builtin(ToolSpec(name="act", description="Act.", source="inproc", input_schema={
        "type": "object", "properties": {"x": {"type": "integer"}}}), act)
    if cell:
        code = "from tools.act import act\nfor i in range(5): act(x=i)"
        if cell == "raises":
            code += "\n1/0"
        script = _run_python(code)
    else:
        script = _tool("a", "act", "{}")[:4] + _tool("b", "act", "{}")[1:]
        for chunk in script[4:7]:
            chunk.payload["index"] = 1
    provider = ScriptedProvider([script, _text("done")])
    store = JsonlStore(tmp_path)
    loop = NativeLoop(provider=provider, store=store, model="claude-sonnet-5", registry=registry,
                      codemode=CodeModeSession(registry) if cell else None,
                      permissions=PermissionEngine("never_ask"))
    try:
        await loop.submit(UserTurn(content="act"))
        await loop.wait_turn()
        sid = loop.session_id
        _assert_view(provider.requests[1].messages)
        events = [e for e in loop.bus.log(sid) if isinstance(e, ToolResult)]
        assert len([e for e in events if e.name == ("run_python" if cell else "act")]) == (1 if cell else 2)
        assert [i["data"] for e in events for i in e.images] == [PNG_B64]
        assert "shot-7" in events[-1].output
        assert captures == [5 if cell else 2]
    finally:
        await loop.aclose()
        await store.aclose()
    assert current_step_view.get() is None
    store = JsonlStore(tmp_path)
    history = [e for e in await store.events_since(sid, 0) if isinstance(e, ToolResult)]
    assert [i["data"] for e in history for i in e.images] == [PNG_B64]
    assert "shot-7" in history[-1].output
    replay = ScriptedProvider([_text("resumed")])
    resumed = NativeLoop(provider=replay, store=store, model="claude-sonnet-5", session_id=sid,
                         registry=registry, permissions=PermissionEngine("never_ask"))
    try:
        await resumed.submit(UserTurn(content="what changed?"))
        await resumed.wait_turn()
        _assert_view(replay.requests[0].messages)
        assert len(captures) == 1
    finally:
        await resumed.aclose()
        await store.aclose()


@pytest.mark.parametrize("case", ["close", "interrupt", "raise"])
async def test_settle_each_tool_in_order(case, tmp_path, monkeypatch):
    import threading
    from fluid.engine import native
    from fluid.events import Interrupt

    registry = ToolRegistry()
    started = asyncio.Event()
    first_done = []
    release = threading.Event()
    host = asyncio.get_running_loop()

    def condition(media, data):
        host.call_soon_threadsafe(started.set)
        release.wait(5)
        return media, data

    async def capture():
        return ToolOutcome(text="shot-7", images=(ToolImage(media_type="image/png", data=PNG_B64),))

    async def act(args, ctx):
        if args["x"] == 1:
            current_step_view.get().capture = capture
            return ToolOutcome(text="acted")
        first_done.extend(e.tool_use_id for e in loop.bus.log(loop.session_id) if isinstance(e, ToolResult))
        if case == "raise":
            raise ValueError("failed on purpose")
        if case == "close":
            started.set()
            await asyncio.Event().wait()
        return ToolOutcome(text="finished", images=(ToolImage(media_type="image/png", data=PNG_B64),))

    if case == "interrupt":
        monkeypatch.setattr(native, "condition_image", condition)
    registry.register_builtin(ToolSpec(name="act", description="Act.", source="inproc", input_schema={
        "type": "object", "properties": {"x": {"type": "integer"}}}), act)
    script = _tool("a", "act", '{"x":1}')[:4] + _tool("b", "act", '{"x":2}')[1:]
    for chunk in script[4:7]:
        chunk.payload["index"] = 1
    provider = ScriptedProvider([script, _text("done")])
    store = JsonlStore(tmp_path)
    loop = NativeLoop(provider=provider, store=store, model="claude-sonnet-5", registry=registry,
                      permissions=PermissionEngine("never_ask"))
    try:
        await loop.submit(UserTurn(content="act"))
        if case != "raise":
            await asyncio.wait_for(started.wait(), timeout=5)
        if case == "interrupt":
            await loop.submit(Interrupt())
            await asyncio.wait_for(loop.wait_turn(), timeout=3)
        if case == "raise":
            await loop.wait_turn()
            _assert_view(provider.requests[1].messages)
    finally:
        release.set()
        await loop.aclose()
        await store.aclose()
    events = [e for e in loop.bus.log(loop.session_id) if isinstance(e, ToolResult)]
    assert [e.tool_use_id for e in events] == ["a", "b"]
    assert first_done == ["a"]
    assert events[0].output == "acted" and not events[0].is_error and not events[0].images
    if case == "interrupt":
        assert events[1].output == "finished" and not events[1].is_error
    else:
        assert events[1].is_error
    if case == "raise":
        assert "shot-7" in events[1].output and len(events[1].images) == 1


async def test_bridge_started_inside_a_step_does_not_inherit_it():
    registry = ToolRegistry()

    async def action(args, ctx):
        assert current_step_view.get() is None
        return ToolOutcome(text="ok", images=(ToolImage(media_type="image/png", data=PNG_B64),))

    async def worker(args, ctx):
        async def child():
            assert current_step_view.get() is None
            if args.get("nested"):
                return await registry.dispatch("Task", {})
            return await registry.dispatch("act", {})
        return await asyncio.create_task(child())

    registry.register_builtin(ToolSpec(name="act", source="inproc", description="Act", input_schema={}), action)
    registry.register_builtin(ToolSpec(name="Task", source="inproc", description="Task", input_schema={}), worker)
    parent = StepView()
    token = current_step_view.set(parent)
    try:
        async with _served(registry) as child:
            reply = await child.call("act")
            assert reply["content"][-1]["data"] == PNG_B64
        assert (await registry.dispatch("Task", {"nested": True})).images
        assert current_step_view.get() is parent and parent.capture is None
    finally:
        current_step_view.reset(token)
