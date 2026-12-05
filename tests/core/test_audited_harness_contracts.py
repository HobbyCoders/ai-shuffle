"""Audited harness contracts are capability-aware and executable."""
import re


from app.core.provider import harness_adapter as ha
from app.core.provider.types import SessionOptions


async def test_advertised_search_example_drives_real_grep_and_read(tmp_path):
    from fluid.codemode import HostBridge, Projection, SubprocessKernel
    from fluid.permissions.engine import PermissionEngine
    from fluid.tools.builtins import grep, read
    from fluid.tools.registry import ToolCtx, ToolRegistry
    for name in ("a.py", "b.py"):
        (tmp_path / name).write_text("usage = 1\nusage = 2\n")
    registry = ToolRegistry()
    reads = []
    async def tracked_read(input, ctx):
        reads.append(input["file_path"])
        return await read.handler(input, ctx)
    registry.register_builtin(read.SPEC, tracked_read)
    registry.register_builtin(grep.SPEC, grep.handler)
    bridge = HostBridge(registry, PermissionEngine("never_ask"), ctx=ToolCtx(cwd=str(tmp_path)))
    kernel = SubprocessKernel()
    await kernel.start()
    try:
        await kernel.set_vfs(Projection(registry.list_tools()).sources())
        code = re.search(r"```python\n(.*?)```", ha._CODE_MODE_SEARCH_EXAMPLE, re.S).group(1)
        result = await kernel.exec(code.replace('"/repo/src"', repr(str(tmp_path))), timeout=8,
                                   on_host_call=bridge.on_host_call)
        assert result.error is None, result.error
        assert len(reads) == len(set(reads)) == 2
        assert "usage = 1" in result.stdout
    finally:
        await kernel.stop()


def test_adapter_snapshot_uses_real_store_and_current_checkout(tmp_path, monkeypatch):
    from app.core import fluid_memory
    from fluid.codemode.skills import SkillStore
    store = SkillStore(tmp_path / "memory")
    old = store.save_memory("fix/old has .venv installed.", provenance="session")
    current = store.save_memory("fix/current has .venv installed.", provenance="session")
    routed = []
    def route(sid, cwd):
        routed.append((sid, cwd))
        return store, None
    monkeypatch.setattr(fluid_memory, "session_memory", route)
    adapter = ha.HarnessAdapter()
    adapter._options = SessionOptions(model="fake", cwd=str(tmp_path / "fix-current"))
    adapter._resolve_app_session_id = lambda: "owner-scoped-session"
    snapshot = adapter._memory_snapshot()
    assert old.text not in snapshot and current.text in snapshot
    # The snapshot and just-in-time delivery (told which index the session
    # now holds) both resolve the store; each lookup is owner-scoped and
    # uses the current checkout.
    assert routed and set(routed) == {("owner-scoped-session", adapter._options.cwd)}
    assert len(store.memories()) == 2
