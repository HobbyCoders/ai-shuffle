"""One automatic image per response, even for a cell that prints nothing."""
import pytest

from fluid.codemode.session import CodeModeSession
from fluid.engine.native import NativeLoop
from fluid.events import UserTurn
from fluid.messages import Image, ToolResultBlock
from fluid.permissions.engine import PermissionEngine
from fluid.store.base import MemoryStore
from fluid.tools.registry import ToolCtx, ToolImage, ToolOutcome, ToolRegistry, ToolSpec
from tests.unit.test_codemode import _CtxProbeLoop
from tests.unit.test_tool_loop import ScriptedProvider, _text, _tool


@pytest.mark.parametrize("cell", [False, True])
async def test_one_final_view(cell):
    from fluid.tools.registry import current_step_view

    registry = ToolRegistry()
    captures = []
    calls = []

    async def act(args, ctx):
        calls.append(1)
        index = len(calls)

        async def capture():
            captures.append(index)
            return ToolOutcome(text="shot-7", images=(ToolImage(media_type="image/png", data="AAAA"),))

        current_step_view.get().capture = capture
        return ToolOutcome(text="ok")

    registry.register_builtin(ToolSpec(name="act", description="Act.", input_schema={"type": "object",
                              "properties": {"x": {"type": "integer"}}}), act)
    if cell:
        session = CodeModeSession(registry)
        try:
            result = await session.run_python(sid="s", turn_id="t", loop=_CtxProbeLoop(registry, ToolCtx(extra={})),
                input={"code": "from tools.act import act\nfor i in range(5): act(x=i)", "timeout": 10})
            assert len(result.images) == 1 and "shot-7" in result.text
            assert captures == [5]
        finally:
            await session.aclose()
    else:
        script = _tool("a", "act", "{}")[:4] + _tool("b", "act", "{}")[1:]
        for chunk in script[4:7]:
            chunk.payload["index"] = 1
        provider = ScriptedProvider([script, _text("done")])
        loop = NativeLoop(provider=provider, store=MemoryStore(), model="claude-sonnet-5",
                          registry=registry, permissions=PermissionEngine("never_ask"))
        try:
            await loop.submit(UserTurn(content="act twice"))
            await loop.wait_turn()
            results = [b for m in provider.requests[1].messages for b in m.content if isinstance(b, ToolResultBlock)]
            assert len([i for b in results for i in b.content if isinstance(i, Image)]) == 1
            assert captures == [2]
        finally:
            await loop.aclose()
    assert current_step_view.get() is None
