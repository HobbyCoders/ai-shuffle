"""MCP deadlines and reconnects against the in-repo fake stdio server.

A server that never answers must not stall the caller: a slow ``tools/call``
returns an error result at ``call_timeout``, a stuck handshake fails at
``connect_timeout`` while the other servers still connect, and ``aclose``
returns even when the server is mid-sleep.
"""

import asyncio
from pathlib import Path

import pytest


FIXTURE = str(Path(__file__).parent.parent / "fixtures" / "fake_mcp_server.py")


# ─── Actor error handling against fake sessions (no server process) ─────────


class _SdkTimeout(Exception):
    """Shaped like the SDK's McpError for its own read timeout (code 408)."""

    def __init__(self, code: int) -> None:
        super().__init__(f"mcp error {code}")
        self.error = type("ErrorData", (), {"code": code})()


class _FakeSession:
    def __init__(self, raise_exc: Exception | None = None, legacy: bool = False) -> None:
        self.raise_exc = raise_exc
        self.legacy = legacy
        self.calls: list[tuple] = []

    async def call_tool(self, tool, input, **kwargs):
        self.calls.append((tool, input, kwargs))
        if self.legacy and kwargs:
            raise TypeError("unexpected keyword argument 'allow_input_required'")
        if self.raise_exc is not None:
            raise self.raise_exc
        return {"content": [{"type": "text", "text": f"ran {tool}"}], "isError": False}


async def test_sdk_read_timeout_is_reported_as_a_tool_timeout_result() -> None:
    from fluid.tools.mcp.client import McpClient

    client = McpClient("srv", {"call_timeout": 7})
    out = await client._do_call(_FakeSession(_SdkTimeout(408)), "slow", {})
    assert out["is_error"] and out["error_code"] == "tool_timeout"
    assert "did not respond to slow within 7 s" in out["text"]
    # Fires before the registry's deadline, so it carries the same warning.
    assert "may have completed; retrying may repeat it" in out["text"]


async def test_other_session_errors_propagate_rather_than_masquerading_as_timeouts() -> None:
    from fluid.tools.mcp.client import McpClient

    client = McpClient("srv", {})
    for exc in (_SdkTimeout(500), ValueError("bad params")):
        try:
            await client._do_call(_FakeSession(exc), "t", {})
        except Exception as raised:  # noqa: BLE001
            assert raised is exc
        else:
            raise AssertionError(f"{exc!r} was swallowed")


async def test_mrtr_keywords_reach_the_sdk_once_and_are_never_dropped() -> None:
    """A ``call_tool`` that takes the MRTR keywords (mcp 2.x) gets them on a
    single call. A ``TypeError`` is never answered by resending the call
    without them: that used to drop the user's answer (#1560). The mcp 1.x
    path is covered on the app's own SDK by
    tests/core/test_mcp_mrtr_pinned_sdk.py."""
    from fluid.tools.mcp.client import McpClient

    answers = {"confirm": {"action": "accept", "content": {"ok": True}}}
    session = _FakeSession()
    out = await McpClient("srv", {})._do_call(
        session, "echo", None, input_responses=answers, request_state="rs-1",
    )
    assert out == {
        "kind": "result", "text": "ran echo", "images": [], "is_error": False,
        "structured": None,
    }
    assert session.calls == [("echo", {}, {
        "allow_input_required": True, "input_responses": answers, "request_state": "rs-1",
    })]

    rejecting = _FakeSession(legacy=True)
    try:
        await McpClient("srv", {})._do_call(
            rejecting, "echo", {}, input_responses=answers, request_state="rs-1",
        )
    except TypeError:
        pass
    else:
        raise AssertionError("the TypeError was swallowed")
    assert len(rejecting.calls) == 1


async def test_actor_death_fails_every_queued_command() -> None:
    """``_fail_pending`` resolves each queued future with an error (skipping
    the stop sentinel and futures a caller already abandoned), so no caller
    waits on a dead actor."""
    from fluid.tools.mcp.client import McpClient

    client = McpClient("srv", {})
    client._fail_pending("never started")  # no queue yet: a no-op
    client._cmd_q = asyncio.Queue()
    loop = asyncio.get_running_loop()
    waiting = [loop.create_future() for _ in range(2)]
    abandoned = loop.create_future()
    abandoned.cancel()
    await client._cmd_q.put((waiting[0], "list", (), {}))
    await client._cmd_q.put(None)
    await client._cmd_q.put((abandoned, "call", ("t", {}), {}))
    await client._cmd_q.put((waiting[1], "call", ("t", {}), {}))
    client._fail_pending("connection closed")
    assert client._cmd_q.empty()
    for fut in waiting:
        exc = fut.exception()
        assert isinstance(exc, RuntimeError) and "'srv': connection closed" in str(exc)
    assert abandoned.cancelled()


class _BlockingSession(_FakeSession):
    """``call_tool`` parks until cancelled; records how each call ended."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()
        self.cancelled: list[str] = []
        self.finished: list[str] = []

    async def call_tool(self, tool, input, **kwargs):
        self.calls.append((tool, input, kwargs))
        self.entered.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            self.cancelled.append(tool)
            raise
        self.finished.append(tool)
        return {"content": [], "isError": False}


async def test_a_caller_that_gives_up_cancels_its_queued_and_in_flight_mcp_work() -> None:
    """tools.md #4: a cancelled or timed-out caller left its Future queued, so
    the call still ran later and a retry repeated its side effects. Now a
    queued command is skipped and one in flight is cancelled on the actor,
    which keeps serving later commands."""
    from fluid.tools.mcp.client import McpClient

    client = McpClient("srv", {})
    client._cmd_q = asyncio.Queue()
    session = _BlockingSession()
    client._task = asyncio.create_task(client._command_loop(session))
    try:
        in_flight = asyncio.create_task(client.call_tool("slow_write", {}))
        await asyncio.wait_for(session.entered.wait(), 5)
        queued = asyncio.create_task(client.call_tool("queued_write", {}))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        # A timeout (the registry's wait_for) cancels the queued caller first.
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(queued, 0.01)
        in_flight.cancel()
        with pytest.raises(asyncio.CancelledError):
            await in_flight
        for _ in range(5):
            await asyncio.sleep(0)
        assert session.cancelled == ["slow_write"]
        assert session.finished == []
        # The queued command never reached the server, and the actor lives on.
        session.entered.clear()
        later = asyncio.create_task(client.call_tool("later", {}))
        await asyncio.wait_for(session.entered.wait(), 5)
        assert [c[0] for c in session.calls] == ["slow_write", "later"]
        later.cancel()
        with pytest.raises(asyncio.CancelledError):
            await later
        assert not client._task.done()
    finally:
        await client._cmd_q.put(None)
        await asyncio.wait_for(client._task, 5)
