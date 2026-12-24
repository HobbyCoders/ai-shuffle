"""One ``subagent.started`` row per app-dispatched spawn.

On the native/fluid leg an app-dispatched sub-agent spawn had TWO announcers:

* the streaming loop in ``app/core/query_engine.py``, which emitted a GENERIC
  ``subagent_start`` (agent_type "Agent", no agent name, task_id = the model's
  Task ``tool_use`` id), plus a redundant generic ``subagent_done`` via the
  defer / end-of-turn-flush machinery; and
* ``WorkerFeed.started()`` in ``app/core/provider_agent_feed.py``, which emits
  the CANONICAL row — real agent name, model slug in agent_type, task_id = the
  worker session id, ``launch_tool_use_id`` joining it back to the tool_use.

WorkerFeed's row wins, so the streaming loop must stay silent for app-dispatched
spawns ONLY. The discriminator is the tool input's SHAPE: fluid's bare-named
"Task" dispatch builtin (``fluid/fluid/tools/builtins/task.py``) takes
``{agent, prompt, mode, label}`` — always an ``agent`` key, never
``subagent_type`` — while the CLI's genuine Task/Agent sub-agent tools carry
``subagent_type`` / ``description`` / ``prompt`` and never ``agent``.

Harness is borrowed wholesale from
``tests/core/test_cross_turn_background_subagent_routing.py`` (no Postgres, no
real SDK).
"""

from contextlib import ExitStack

import pytest
from fluid.context.steering import STEER_SKIP_TEXT, format_steer

import app.core.query_engine as qe
from app.core.task_registry import task_registry

from app.core.provider.events import (
    AssistantMessage,
    StreamEvent,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from tests.core.engine_harness import StubPool, collect
from tests.core.test_cross_turn_background_subagent_routing import (
    _chat_patches,
    _fake_state,
)


APP_DISPATCH_INPUT = {"agent": "explore", "prompt": "go", "mode": "sync"}
CLI_TASK_INPUT = {"subagent_type": "explore", "description": "d", "prompt": "go"}


def _launch(tool_id, name, tool_input):
    return AssistantMessage(
        content=[ToolUseBlock(id=tool_id, name=name, input=tool_input)],
        model="claude",
    )


def _result(tool_id, content, is_error=False):
    return UserMessage(
        content=[ToolResultBlock(tool_use_id=tool_id, content=content, is_error=is_error)]
    )


async def _run(session_id, messages):
    state = _fake_state(messages)
    pool = StubPool(state)
    with ExitStack() as stack:
        _chat_patches(stack, pool)
        return await collect(qe._stream_to_websocket_impl("prompt", session_id, "claude-code"))


class TestAppDispatchSubagentStartSuppressed:
    def setup_method(self):
        task_registry.reset_all()

    def teardown_method(self):
        task_registry.reset_all()

    async def test_app_dispatch_task_emits_no_generic_subagent_start(self):
        events = await _run(
            "sess-app-dispatch", [_launch("toolu_ad", "Task", APP_DISPATCH_INPUT)]
        )
        assert not any(e.get("type") == "subagent_start" for e in events), (
            "app-dispatched spawn emitted a generic subagent_start; WorkerFeed's "
            f"row is canonical: {events}"
        )

    async def test_cli_shaped_task_still_emits_subagent_start(self):
        events = await _run(
            "sess-cli-task", [_launch("toolu_cli", "Task", CLI_TASK_INPUT)]
        )
        starts = [e for e in events if e.get("type") == "subagent_start"]
        assert len(starts) == 1, f"CLI-shaped Task lost its subagent_start: {events}"
        assert starts[0]["tool_id"] == "toolu_cli"
        assert starts[0]["agent_type"] == "explore"


class TestAppDispatchSubagentDoneSuppressed:
    """The terminal half: neither the end-of-turn drain flush nor the
    launch-failure ``emit`` arm may fire a generic ``subagent_done`` for an
    app-dispatched spawn."""

    def setup_method(self):
        task_registry.reset_all()

    def teardown_method(self):
        task_registry.reset_all()

    async def test_app_dispatch_sync_result_not_flushed_as_subagent_done(self):
        # mode="sync": the dispatcher returns the worker's real report inline.
        # No background evidence and no ACK phrase → the gate DEFERS, and the
        # end-of-turn flush would normally emit. It must not, here.
        events = await _run("sess-ad-sync", [
            _launch("toolu_ad2", "Task", APP_DISPATCH_INPUT),
            _result("toolu_ad2", "The worker finished: STEP-1 and STEP-2 done."),
        ])
        assert not any(e.get("type") == "subagent_done" for e in events), (
            f"app-dispatched spawn emitted a generic subagent_done: {events}"
        )

    async def test_cli_shaped_sync_result_still_flushes_subagent_done(self):
        events = await _run("sess-cli-sync", [
            _launch("toolu_cli2", "Task", CLI_TASK_INPUT),
            _result("toolu_cli2", "The worker finished: STEP-1 and STEP-2 done."),
        ])
        dones = [e for e in events if e.get("type") == "subagent_done"]
        assert len(dones) == 1, f"CLI-shaped Task lost its subagent_done: {events}"
        assert dones[0]["tool_id"] == "toolu_cli2"

    async def test_app_dispatch_launch_failure_emits_nothing_generic(self):
        # An is_error ToolResult is positive terminal evidence → the `emit` arm.
        # Suppressed for app dispatch, but the tracking cleanup must still run
        # (no stale entry left for the end-of-turn flush to re-emit).
        events = await _run("sess-ad-error", [
            _launch("toolu_ad3", "Task", APP_DISPATCH_INPUT),
            _result("toolu_ad3", "unknown agent 'explore'", is_error=True),
        ])
        assert not any(e.get("type") == "subagent_done" for e in events), (
            f"app-dispatched launch failure emitted a generic subagent_done: {events}"
        )

    async def test_cli_shaped_launch_failure_still_emits_subagent_done(self):
        events = await _run("sess-cli-error", [
            _launch("toolu_cli3", "Task", CLI_TASK_INPUT),
            _result("toolu_cli3", "unknown agent 'explore'", is_error=True),
        ])
        dones = [e for e in events if e.get("type") == "subagent_done"]
        assert len(dones) == 1, f"CLI-shaped launch failure lost its terminal: {events}"
        assert dones[0]["is_error"] is True


@pytest.mark.parametrize("lane", [UserMessage, AssistantMessage], ids=["user lane", "assistant lane"])
@pytest.mark.parametrize("tail", ["", format_steer("do B instead")], ids=["skipped", "carries the message"])
class TestATaskTheUsersMessageSkipped:
    """No worker was ever started, so WorkerFeed announces nothing."""

    def setup_method(self):
        task_registry.reset_all()

    def teardown_method(self):
        task_registry.reset_all()

    async def _events(self, lane, tool_input, tail):
        block = ToolResultBlock(tool_use_id="toolu_s", content=STEER_SKIP_TEXT + tail, is_error=False)
        extra = {"model": "claude"} if lane is AssistantMessage else {}
        return await _run("sess-skipped", [
            _launch("toolu_s", "Task", tool_input), lane(content=[block], **extra),
            StreamEvent(uuid="u", session_id="s", event={
                "type": "content_block_delta", "index": 0,
                "delta": {"type": "text_delta", "text": "Read it."}}),
        ])

    async def test_app_dispatch_shows_the_call_as_an_ordinary_one(self, lane, tail):
        events = await self._events(lane, APP_DISPATCH_INPUT, tail)
        shown = [e for e in events if e.get("type") in ("tool_use", "tool_result")
                 or str(e.get("type")).startswith("subagent")]
        assert [e["type"] for e in shown] == ["tool_use", "tool_result"]
        assert shown[0]["id"] == shown[1]["tool_use_id"] == "toolu_s"
        assert shown[0]["input"] == APP_DISPATCH_INPUT
        assert shown[1]["output"].startswith(STEER_SKIP_TEXT) and shown[1]["is_error"] is False

    async def test_the_clis_own_card_settles_at_once(self, lane, tail):
        events = await self._events(lane, CLI_TASK_INPUT, tail)
        shown = [e for e in events if str(e.get("type")).startswith(("subagent", "tool_", "stream_delta"))]
        # Before the reply goes on, not with the flush at the end of the turn.
        assert [e["type"] for e in shown] == ["subagent_start", "subagent_done", "stream_delta"]
        assert shown[1]["result"].startswith(STEER_SKIP_TEXT) and shown[1]["is_error"] is False


async def test_a_call_cut_while_it_was_written_keeps_its_name():
    """"Send now" ends it with a result, and no finished block ever names it."""
    start = StreamEvent(uuid="u", session_id="s", event={"type": "content_block_start", "index": 0, "content_block": {
        "type": "tool_use", "id": "toolu_h", "name": "Bash", "input": {}}})
    events = await _run("sess-half", [start, _result("toolu_h", STEER_SKIP_TEXT)])
    result, = [e for e in events if e.get("type") == "tool_result"]
    assert (result["tool_use_id"], result["name"], result["is_error"]) == ("toolu_h", "Bash", False)
