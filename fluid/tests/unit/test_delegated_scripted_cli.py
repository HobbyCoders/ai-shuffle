"""End-to-end tests of the delegated (``claude`` CLI) leg against a scripted CLI.

Each test writes the exact stream-json frames the fake CLI plays
(``fixtures/fake_claude_script.py``) and asserts on both sides of the pipe:
the fluid events and store nodes the loop produced, and what the CLI read on
its stdin (permission answers, interrupts, control requests), its argv and its
environment. Hermetic: a Python child process, no network.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Awaitable, Callable

import pytest

import fluid.engine.delegated as delegated_mod
from fluid.engine.delegated import DelegatedLoop
from fluid.events import (
    ErrorEvent,
    PermissionRequest,
    RespondPermission,
    RespondQuestion,
    TextDelta,
    ToolResult,
    ToolUse,
    TurnComplete,
    Usage,
    UserTurn,
)
from fluid.events.model import Interrupted, RateLimit
from fluid.events.ops import Interrupt, SetModel, SetPermissionMode
from fluid.messages import Image, Text
from fluid.store.base import MemoryStore

FAKE = Path(__file__).parent.parent / "fixtures" / "fake_claude_script.py"
TURN_BUDGET = 20.0
_TERMINALS = (TurnComplete, Interrupted, ErrorEvent)

Responder = Callable[[DelegatedLoop, PermissionRequest], Awaitable[None]]


class Scripted:
    """A DelegatedLoop wired to the scripted fake CLI, plus its record file."""

    def __init__(self, tmp_path: Path, script: dict, *, store: MemoryStore | None = None,
                 **loop_kwargs: Any) -> None:
        self.script_path = tmp_path / "script.json"
        self.script_path.write_text(json.dumps(script), encoding="utf-8")
        self.record_path = tmp_path / "record.jsonl"
        self.env = {
            "FAKE_CLAUDE_SCRIPT": str(self.script_path),
            "FAKE_CLAUDE_RECORD": str(self.record_path),
            **loop_kwargs.pop("env", {}),
        }
        self.store = store if store is not None else MemoryStore()
        self.loop = self.new_loop(**loop_kwargs)
        self.sid: str | None = None

    def new_loop(self, **loop_kwargs: Any) -> DelegatedLoop:
        """A loop on this store and fake CLI (a recreated adapter's)."""
        return DelegatedLoop(
            store=self.store, model="claude-fake",
            claude_cmd=[sys.executable, str(FAKE)], env=self.env, **loop_kwargs,
        )

    def records(self, kind: str) -> list[dict]:
        if not self.record_path.exists():
            return []
        rows = [json.loads(line) for line in self.record_path.read_text().splitlines() if line]
        return [r for r in rows if r["kind"] == kind]

    def stdin_frames(self, ftype: str, subtype: str | None = None) -> list[dict]:
        frames = [r["frame"] for r in self.records("stdin") if r["frame"].get("type") == ftype]
        if subtype is not None:
            frames = [f for f in frames if (f.get("request") or {}).get("subtype") == subtype]
        return frames

    async def turn(
        self, text: Any, *, on_permission: Responder | None = None,
        on_event: Callable[[Any], Awaitable[None]] | None = None,
        submitted_prompt: str | None = None, source: str = "user",
    ) -> list:
        """Run one user turn; the events it produced, terminal last.
        ``submitted_prompt`` is what the host sets when ``text`` carries a
        note it rendered around the prompt."""
        if self.sid is None:
            self.sid = (await self.store.create_session()).session_id
            self.loop._session_id = self.sid
        start = self.loop.bus.last_seq(self.sid)
        # A recreated loop's bus replays the stored events of earlier ones.
        stored = await self.store.events_since(self.sid, start)
        start = max([start, *(e.seq for e in stored)])
        seen: list = []

        async def watch() -> None:
            async for event in self.loop.bus.subscribe(self.sid, since_seq=start):
                seen.append(event)
                if isinstance(event, PermissionRequest) and on_permission is not None:
                    await on_permission(self.loop, event)
                if on_event is not None:
                    await on_event(event)
                if isinstance(event, _TERMINALS):
                    return

        watcher = asyncio.create_task(watch())
        await asyncio.sleep(0)  # subscribed before the turn can publish
        await self.loop.submit(UserTurn(content=text, submitted_prompt=submitted_prompt,
                                        source=source))
        await asyncio.wait_for(watcher, TURN_BUDGET)
        await asyncio.wait_for(self.loop.wait_turn(), TURN_BUDGET)
        return seen

    async def aclose(self) -> None:
        await self.loop.aclose()


def _answer(decision: str, **kwargs: Any) -> Responder:
    async def respond(loop: DelegatedLoop, event: PermissionRequest) -> None:
        await loop.submit(RespondPermission(request_id=event.request_id, decision=decision, **kwargs))

    return respond


def _of(events: list, cls: type) -> list:
    return [e for e in events if isinstance(e, cls)]


def _tool_turn(tid: str = "toolu_1", name: str = "Bash", args: dict | None = None,
               *, ask: bool = True, **ask_extra: Any) -> list[dict]:
    args = args if args is not None else {"command": "ls"}
    steps: list[dict] = [{"op": "tool_use", "id": tid, "name": name, "input": args,
                          "usage": {"input_tokens": 100, "output_tokens": 20,
                                    "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}]
    if ask:
        steps.append({"op": "ask", "id": f"cli_req_{tid}", "tool_use_id": tid, "name": name,
                      "input": args, **ask_extra})
    steps += [
        {"op": "tool_result", "tool_use_id": tid, "content": "a.txt\nb.txt"},
        {"op": "text", "text": "Listed the files.",
         "usage": {"input_tokens": 130, "output_tokens": 8,
                   "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}},
        {"op": "result", "num_turns": 2, "cost": 0.0123,
         "usage": {"input_tokens": 230, "output_tokens": 28,
                   "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}},
    ]
    return steps


# ─── A tool call, end to end ────────────────────────────────────────────────


async def test_a_tool_call_surfaces_with_its_name_input_and_result(tmp_path) -> None:
    run = Scripted(tmp_path, {"turns": [_tool_turn(ask=False)]})
    try:
        events = await run.turn("list the files")
        [use] = _of(events, ToolUse)
        assert (use.name, use.input, use.tool_use_id) == ("Bash", {"command": "ls"}, "toolu_1")
        [result] = _of(events, ToolResult)
        assert (result.name, result.output, result.is_error) == ("Bash", "a.txt\nb.txt", False)
        assert result.tool_use_id == "toolu_1"
        assert isinstance(events[-1], TurnComplete)
        assert "".join(e.text for e in _of(events, TextDelta)) == "Listed the files."
        # Order: the call, then its result, then the answer text, then the end.
        kinds = [type(e).__name__ for e in events if isinstance(e, (ToolUse, ToolResult, TurnComplete))]
        assert kinds == ["ToolUse", "ToolResult", "TurnComplete"]

        path = await run.store.load_path(run.sid)
        assert [n.message.role for n in path] == ["user", "assistant", "user", "assistant"]
        # Embedded loops preserve the exact prompt on disk and on the wire;
        # standalone scratch guidance belongs in SessionStart hook context.
        assert path[0].message.text() == "list the files"
        [user] = run.stdin_frames("user")
        assert user["message"]["content"] == [
            {"type": "text", "text": "list the files"},
        ]
    finally:
        await run.aclose()


# ─── Permission prompts (Ask mode) ──────────────────────────────────────────


async def test_an_allowed_prompt_runs_the_call_with_the_rewritten_input(tmp_path) -> None:
    steps = _tool_turn()
    steps[2] = {"op": "tool_result", "tool_use_id": "toolu_1", "echo_input": True}
    run = Scripted(tmp_path, {"turns": [steps]})
    try:
        events = await run.turn(
            "list", on_permission=_answer("allow", updated_input={"command": "ls -la"}),
        )
        [prompt] = _of(events, PermissionRequest)
        assert (prompt.name, prompt.input, prompt.tool_use_id) == ("Bash", {"command": "ls"}, "toolu_1")
        [decision] = run.records("decision")
        assert decision["response"] == {"behavior": "allow", "updatedInput": {"command": "ls -la"}}
        [result] = _of(events, ToolResult)
        assert not result.is_error and json.loads(result.output) == {"command": "ls -la"}
        assert isinstance(events[-1], TurnComplete)
    finally:
        await run.aclose()


async def test_a_denied_prompt_reaches_the_model_as_the_denial_text(tmp_path) -> None:
    run = Scripted(tmp_path, {"turns": [_tool_turn()]})
    try:
        events = await run.turn("list", on_permission=_answer("deny", message="not today"))
        [decision] = run.records("decision")
        assert decision["response"] == {"behavior": "deny", "message": "not today"}
        [result] = _of(events, ToolResult)
        assert result.is_error and result.output == "not today"
        assert isinstance(events[-1], TurnComplete)
    finally:
        await run.aclose()


async def test_allow_always_is_echoed_and_answers_the_next_prompt_itself(tmp_path) -> None:
    suggestion = [{"type": "addRules", "behavior": "allow", "destination": "session",
                   "rules": [{"toolName": "WebFetch"}]}]
    first = _tool_turn("toolu_1", "WebFetch", {"url": "https://a.test"}, suggestions=suggestion)
    second = _tool_turn("toolu_2", "WebFetch", {"url": "https://b.test"})
    run = Scripted(tmp_path, {"turns": [first, second]})
    prompts: list = []

    async def respond(loop, event):
        prompts.append(event)
        await _answer("allow_always")(loop, event)

    try:
        await run.turn("fetch a", on_permission=respond)
        events = await run.turn("fetch b", on_permission=respond)
        # The second prompt never reached the host: the loop answered it.
        assert len(prompts) == 1 and not _of(events, PermissionRequest)
        first_answer, second_answer = [d["response"] for d in run.records("decision")]
        assert first_answer["updatedPermissions"] == suggestion
        assert second_answer["behavior"] == "allow"
        assert not _of(events, ToolResult)[0].is_error
    finally:
        await run.aclose()


async def test_an_unanswered_prompt_is_denied_after_the_timeout(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(delegated_mod, "PERMISSION_TIMEOUT", 0.3)
    run = Scripted(tmp_path, {"turns": [_tool_turn()]})
    try:
        events = await run.turn("list")  # nobody answers
        [decision] = run.records("decision")
        assert decision["response"]["behavior"] == "deny"
        assert "timed out" in decision["response"]["message"]
        [result] = _of(events, ToolResult)
        assert result.is_error and "timed out" in result.output
        assert isinstance(events[-1], TurnComplete)
    finally:
        await run.aclose()


# ─── Pre-approved tools (Auto / accept-edits modes, grants) ─────────────────


async def test_granted_tools_and_accept_edits_run_without_a_prompt(tmp_path) -> None:
    bridged = "mcp__fluid_bundled__mcp__builtins__Recall"
    turn = [
        {"op": "tool_use", "id": "t1", "name": bridged, "input": {"query": "x"}},
        {"op": "ask", "id": "r1", "tool_use_id": "t1", "name": bridged, "input": {"query": "x"},
         "skip_if_allowed": True},
        {"op": "tool_result", "tool_use_id": "t1", "content": "recalled"},
        {"op": "tool_use", "id": "t2", "name": "Edit", "input": {"file_path": "a.txt"}},
        {"op": "ask", "id": "r2", "tool_use_id": "t2", "name": "Edit",
         "input": {"file_path": "a.txt"}, "skip_if_allowed": True},
        {"op": "tool_result", "tool_use_id": "t2", "content": "edited"},
        {"op": "text", "text": "done"},
        {"op": "result"},
    ]
    run = Scripted(tmp_path, {"turns": [turn]}, permission_mode="acceptEdits",
                   permission_grants=[bridged])
    try:
        events = await run.turn("go")
        assert not _of(events, PermissionRequest)
        assert [r.output for r in _of(events, ToolResult)] == ["recalled", "edited"]
        [start] = run.records("start")
        argv = start["argv"]
        assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
        assert argv[argv.index("--allowed-tools") + 1] == bridged
        assert argv[argv.index("--permission-prompt-tool") + 1] == "stdio"
        assert all(d["response"].get("by") == "cli_rules" for d in run.records("decision"))

        # A mode switch mid-session reaches the running CLI.
        await run.loop.submit(SetPermissionMode(mode="bypassPermissions"))
        await run.turn("again")
        [switch] = run.stdin_frames("control_request", "set_permission_mode")
        assert switch["request"]["mode"] == "bypassPermissions"
    finally:
        await run.aclose()


# ─── Stop / cancel ──────────────────────────────────────────────────────────


def _interruptible_turn(result_subtype: str) -> list[dict]:
    return [
        {"op": "stream_text", "text": "Working on it", "chunks": 2},
        {"op": "wait_interrupt"},
        {"op": "frame", "frame": {"type": "user", "message": {"role": "user", "content": [
            {"type": "text", "text": "[Request interrupted by user]"}]}}},
        {"op": "result", "subtype": result_subtype, "cost": 0.004, "num_turns": 1,
         "usage": {"input_tokens": 9, "output_tokens": 3,
                   "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}},
    ]


async def _interrupt_on_first_text(run: Scripted):
    async def on_event(event):
        if isinstance(event, TextDelta):
            await run.loop.submit(Interrupt())
    return on_event


@pytest.mark.parametrize("subtype", ["success", "error_during_execution"])
async def test_stop_mid_turn_ends_it_as_interrupted_with_its_cost(tmp_path, subtype) -> None:
    """The CLI answers an interrupt with a result frame; whichever subtype it
    reports, a turn the user stopped ends as Interrupted, never as an error."""
    run = Scripted(tmp_path, {"turns": [_interruptible_turn(subtype)]}, partial=True)
    try:
        events = await run.turn("long job", on_event=await _interrupt_on_first_text(run))
        assert run.stdin_frames("control_request", "interrupt")
        assert not _of(events, ErrorEvent)
        terminal = events[-1]
        assert isinstance(terminal, Interrupted)
        assert terminal.cost_usd == pytest.approx(0.004)
        # The session still works afterwards.
        after = await run.turn("next")
        assert isinstance(after[-1], TurnComplete)
    finally:
        await run.aclose()


async def test_stop_on_the_first_turn_of_a_resumed_cli_does_not_replay_it(tmp_path) -> None:
    """An interrupted first turn on a ``--resume`` process that maps no frame
    is not a rejected resume handle: the handle stays and the turn is not
    re-sent to a fresh CLI."""
    turn = [{"op": "wait_interrupt"},
            {"op": "result", "subtype": "error_during_execution", "cost": 0.0}]
    run = Scripted(tmp_path, {"turns": [turn]}, cli_session_id="cli-prev")

    async def stop_at_start(event):
        if type(event).__name__ == "TurnStarted":
            await asyncio.sleep(0.2)  # the user frame is on its way
            await run.loop.submit(Interrupt())

    try:
        events = await run.turn("hello again", on_event=stop_at_start)
        assert isinstance(events[-1], Interrupted), events[-1]
        assert len(run.records("start")) == 1  # no respawn
        assert len(run.stdin_frames("user")) == 1  # no replay
        assert run.loop.cli_session_id == "cli-prev"
    finally:
        await run.aclose()


@pytest.mark.parametrize("status", [429, None])
async def test_a_usage_limit_on_a_resumed_cli_is_not_replayed(tmp_path, status) -> None:
    """A resumed CLI that refuses its first turn at the session limit, before
    any frame, has not rejected its --resume handle: the turn stops on the
    limit. No fresh CLI, no second ask, and the conversation handle stays."""
    limit = {"type": "result", "subtype": "success", "is_error": True,
             "result": "You've hit your session limit · resets 11:10pm (America/New_York)",
             "num_turns": 1, "total_cost_usd": 0.0, "usage": {}}
    if status is not None:
        limit["api_error_status"] = status
    run = Scripted(tmp_path, {"turns": [[{"op": "frame", "frame": limit}]]},
                   cli_session_id="cli-prev")
    try:
        events = await run.turn("hello again")
        error = events[-1]
        assert isinstance(error, ErrorEvent), error
        assert "session limit" in error.message
        assert len(run.records("start")) == 1  # no respawn
        assert len(run.stdin_frames("user")) == 1  # no replay
        assert run.loop.cli_session_id == "cli-prev"
    finally:
        await run.aclose()


async def test_a_transient_provider_error_on_a_resumed_cli_keeps_the_handle(tmp_path) -> None:
    """A resumed CLI whose first turn fails with a 503 before any reply has
    not refused its --resume handle: the turn reports the error, and the CLI
    conversation it would have thrown away stays saved for the next turn."""
    outage = {"type": "result", "subtype": "error_during_execution", "is_error": True,
              "result": "API Error: 503 upstream connect error", "api_error_status": 503,
              "num_turns": 1, "total_cost_usd": 0.0, "usage": {}}
    run = Scripted(tmp_path, {"turns": [[{"op": "frame", "frame": outage}]]},
                   cli_session_id="cli-prev")
    try:
        events = await run.turn("hello again")
        error = events[-1]
        assert isinstance(error, ErrorEvent), error
        assert error.status == 503
        assert len(run.records("start")) == 1  # no fresh CLI
        assert len(run.stdin_frames("user")) == 1  # not replayed elsewhere
        assert run.loop.cli_session_id == "cli-prev"
    finally:
        await run.aclose()


async def test_the_cli_saying_no_conversation_found_replaces_the_handle(tmp_path) -> None:
    """CLI 2.1.331 refuses an unknown --resume id with a failed result whose
    ``errors`` say so (and no init frame): the handle is dropped and the turn
    replays on a fresh CLI conversation."""
    refused = {"type": "result", "subtype": "error_during_execution", "is_error": True,
               "num_turns": 0, "total_cost_usd": 0, "usage": {},
               "errors": ["No conversation found with session ID: cli-prev"]}
    run = Scripted(tmp_path, {
        "resume_turns": [[{"op": "frame", "frame": refused}]],
        "turns": [[{"op": "text", "text": "Hello."}, {"op": "result", "cost": 0.0}]],
    }, cli_session_id="cli-prev")
    try:
        events = await run.turn("hello again")
        assert isinstance(events[-1], TurnComplete), events[-1]
        starts = run.records("start")
        assert len(starts) == 2
        assert "--resume" not in starts[-1]["argv"]
        assert run.loop.cli_session_id != "cli-prev"
    finally:
        await run.aclose()


async def test_an_older_cli_saying_no_conversation_on_stderr_replaces_the_handle(tmp_path) -> None:
    """Older CLIs print the refusal on stderr and exit instead of writing a
    result frame: that diagnostic is evidence too, and the turn replays on a
    fresh CLI conversation."""
    refusal = {"op": "exit", "code": 1, "stderr": "No conversation found with session ID: cli-prev"}
    run = Scripted(tmp_path, {
        "resume_turns": [[refusal]],
        "turns": [[{"op": "text", "text": "Hello."}, {"op": "result", "cost": 0.0}]],
    }, cli_session_id="cli-prev")
    try:
        events = await run.turn("hello again")
        assert isinstance(events[-1], TurnComplete), events[-1]
        starts = run.records("start")
        assert len(starts) == 2
        assert "--resume" not in starts[-1]["argv"]
        assert run.loop.cli_session_id != "cli-prev"
    finally:
        await run.aclose()


async def test_a_resumed_cli_that_crashes_after_a_failed_turn_keeps_the_handle(tmp_path) -> None:
    """A resumed CLI proved its handle good (init, then a 503 result), then
    crashed on the next turn before writing a frame, saying nothing about the
    conversation. A crash is not a refusal: the turn fails as retriable and
    the handle stays saved for the next turn's fresh CLI."""
    outage = {"type": "result", "subtype": "error_during_execution", "is_error": True,
              "result": "API Error: 503 upstream connect error", "api_error_status": 503,
              "num_turns": 1, "total_cost_usd": 0.0, "usage": {}}
    run = Scripted(tmp_path, {
        "resume_turns": [[{"op": "frame", "frame": outage}],
                         [{"op": "exit", "code": 1, "stderr": "Segmentation fault"}]],
    }, cli_session_id="cli-prev")
    try:
        first = await run.turn("hello again")
        assert isinstance(first[-1], ErrorEvent) and first[-1].status == 503
        events = await run.turn("and again")
        error = events[-1]
        assert isinstance(error, ErrorEvent), error
        assert error.retriable
        assert len(run.records("start")) == 1  # not replayed into a fresh conversation
        assert run.loop.cli_session_id == "cli-prev"
    finally:
        await run.aclose()


async def test_a_resumed_cli_that_exits_at_start_without_saying_why_keeps_the_handle(tmp_path) -> None:
    """A resumed CLI that dies before its first frame for any other reason
    has not refused the handle either: the turn fails, the handle stays."""
    run = Scripted(tmp_path, {"spawn_exit": {"code": 1, "stderr": "Segmentation fault"}},
                   cli_session_id="cli-prev")
    try:
        events = await run.turn("hello again")
        error = events[-1]
        assert isinstance(error, ErrorEvent), error
        assert error.retriable
        assert len(run.records("start")) == 1
        assert run.loop.cli_session_id == "cli-prev"
    finally:
        await run.aclose()


def _recorder(outcome: delegated_mod.ResumeRecovery) -> tuple[list, Callable]:
    calls: list = []

    async def recover(handle: str, before_node: str, **kw: Any) -> delegated_mod.ResumeRecovery:
        calls.append((handle, before_node))
        return outcome

    return calls, recover


async def _user_node_text(run: Scripted, node_id: str) -> str:
    path = await run.store.load_path(run.sid)
    node = next(n for n in path if n.node_id == node_id)
    return node.message.content[0].text


async def test_a_handle_whose_transcript_went_away_is_reseeded_after_three_silent_exits(
    tmp_path,
) -> None:
    """A pooled loop's resumed CLI exits before any frame on every turn and
    never says why (its transcript was removed after the loop connected).
    The first two turns fail as retriable crashes with the handle kept; the
    third asks the host, which finds the transcript gone and re-seeds it once,
    and the turn replays on the new handle."""
    calls, recover = _recorder(delegated_mod.ResumeRecovery("reseeded", "cli-new"))
    run = Scripted(tmp_path, {
        "spawn_exit": {"code": 1, "stderr": "", "resume": "cli-prev"},
        "turns": [[{"op": "text", "text": "Hello."}, {"op": "result", "cost": 0.0}]],
    }, cli_session_id="cli-prev", recover_resume=recover)
    try:
        for text in ("one", "two"):
            error = (await run.turn(text))[-1]
            assert isinstance(error, ErrorEvent) and error.retriable, error
            assert run.loop.cli_session_id == "cli-prev"
        assert calls == []

        events = await run.turn("three")
        assert isinstance(events[-1], TurnComplete), events[-1]
        assert len(calls) == 1 and calls[0][0] == "cli-prev"
        # The re-seed stops before the replayed turn's prompt.
        assert await _user_node_text(run, calls[0][1]) == "three"
        resumed = [s["argv"][s["argv"].index("--resume") + 1] for s in run.records("start")]
        assert resumed == ["cli-prev", "cli-prev", "cli-prev", "cli-new"]
        assert run.loop.cli_session_id == "cli-new"
        assert "three" in json.dumps(run.stdin_frames("user")[-1])
    finally:
        await run.aclose()


async def test_a_handle_whose_transcript_is_there_ends_the_third_silent_exit_clearly(
    tmp_path,
) -> None:
    """The transcript is still there, yet the CLI keeps exiting on it: the
    third turn ends with an error that says the saved conversation could not
    be resumed, not retriable. Nothing is replayed and the handle stays."""
    calls, recover = _recorder(delegated_mod.ResumeRecovery("present"))
    run = Scripted(tmp_path, {"spawn_exit": {"code": 1, "stderr": ""}},
                   cli_session_id="cli-prev", recover_resume=recover)
    try:
        for text in ("one", "two"):
            assert (await run.turn(text))[-1].retriable
        error = (await run.turn("three"))[-1]
        assert isinstance(error, ErrorEvent), error
        assert "could not resume this chat's saved conversation" in error.message
        assert not error.retriable
        assert len(calls) == 1
        assert len(run.records("start")) == 3
        assert run.loop.cli_session_id == "cli-prev"
    finally:
        await run.aclose()


async def test_a_frame_from_the_cli_resets_the_silent_exit_count(tmp_path) -> None:
    """Silent exits count only in a row: a turn the resumed CLI answered
    between them starts the count again, so the host is not asked."""
    calls, recover = _recorder(delegated_mod.ResumeRecovery("present"))
    run = Scripted(tmp_path, {"spawn_exit": {"code": 1, "stderr": ""}},
                   cli_session_id="cli-prev", recover_resume=recover)
    try:
        await run.turn("one")
        await run.turn("two")
        run.script_path.write_text(json.dumps({
            "turns": [[{"op": "text", "text": "Hi."}, {"op": "result", "cost": 0.0}]],
        }), encoding="utf-8")
        assert isinstance((await run.turn("three"))[-1], TurnComplete)
        await run.loop._stop_process(grace=1.0)  # the next turn spawns again
        run.script_path.write_text(json.dumps({"spawn_exit": {"code": 1, "stderr": ""}}),
                                   encoding="utf-8")
        assert (await run.turn("four"))[-1].retriable
        assert calls == []
    finally:
        await run.aclose()


class _Host:
    """The host's ``recover_resume``: the silent-exit check re-seeds
    ``cli-new``; a restore re-seeds ``cli-restored``. Each re-seed keeps the
    prompts it would write (the stored path before ``before_node``) and stores
    ``recovery`` with the new handle, as the real one does in one row update."""

    def __init__(self, run: Scripted) -> None:
        self.run = run
        self.calls: list[dict] = []
        self.fail_restore = False  # writing the restored transcript fails

    async def __call__(self, handle: str, before_node: str, *, recovery: dict | None = None,
                       restore: bool = False) -> delegated_mod.ResumeRecovery:
        path = await self.run.store.load_path(self.run.sid)
        cut = next(i for i, n in enumerate(path) if n.node_id == before_node)
        users = [n.message for n in path[:cut] if n.message.role == "user"]
        written = [m.content[0].text for m in users]
        new = "cli-restored" if restore else "cli-new"
        self.calls.append({"handle": handle, "restore": restore, "written": written,
                           "text": "\n".join(m.text() for m in users)})
        if restore and self.fail_restore:
            raise OSError("disk full")
        await self.run.store.set_cli_session_id(self.run.sid, new)
        await self.run.store.set_cli_resume_recovery(self.run.sid, {**(recovery or {}), "handle": new})
        return delegated_mod.ResumeRecovery("reseeded", new)


async def _replay_never_recorded(
    tmp_path, third: Any = "three", *, submitted: str | None = None, source: str = "user",
    prepare: Callable[[Scripted], Awaitable[None]] | None = None,
) -> tuple[Scripted, _Host]:
    """Three silent exits on ``cli-prev``; the host re-seeds ``cli-new`` and
    the replay of the third prompt exits on it too, before the CLI records
    it. ``third``/``submitted``/``source`` are that turn's; ``prepare`` runs
    just before it."""
    run = Scripted(tmp_path, {
        "spawn_exit": {"code": 1, "stderr": "", "resume": ["cli-prev", "cli-new"]},
        "turns": [[{"op": "text", "text": "Hello."}, {"op": "result", "cost": 0.0}]],
    }, cli_session_id="cli-prev")
    host = _Host(run)
    run.loop.recover_resume = host
    for i, (text, prompt, kind) in enumerate((("one", None, "user"), ("two", None, "user"),
                                              (third, submitted, source))):
        if i == 2 and prepare is not None:
            await prepare(run)
        error = (await run.turn(text, submitted_prompt=prompt, source=kind))[-1]
        assert isinstance(error, ErrorEvent) and error.retriable, error
    assert [c["restore"] for c in host.calls] == [False]
    assert run.loop.cli_session_id == "cli-new"
    meta = await run.store.get_session(run.sid)
    assert meta.cli_resume_recovery["handle"] == "cli-new"
    assert meta.cli_resume_recovery["pending"]
    assert run.stdin_frames("user") == []  # no CLI read a prompt
    return run, host


def _prompts_sent(run: Scripted) -> list[str]:
    return [json.dumps(f) for f in run.stdin_frames("user")]


async def test_a_replay_the_cli_never_recorded_is_restored_before_a_new_prompt(tmp_path) -> None:
    """The re-seeded handle's replay died before the CLI recorded "three".
    The next, different prompt must not resume a conversation without it:
    the history through "three" is written out again first, and "three"
    reaches the CLI exactly once (in that history, not also as input)."""
    run, host = await _replay_never_recorded(tmp_path)
    try:
        events = await run.turn("four")
        assert isinstance(events[-1], TurnComplete), events[-1]
        assert [c["restore"] for c in host.calls] == [False, True]
        restore = host.calls[1]
        assert restore["handle"] == "cli-new"
        assert restore["written"].count("three") == 1
        sent = _prompts_sent(run)
        assert sum("three" in frame for frame in sent) == 0
        assert len(sent) == 1 and "four" in sent[0]
        resumed = [s["argv"][s["argv"].index("--resume") + 1] for s in run.records("start")]
        assert resumed[-1] == "cli-restored"
        # The CLI recorded "four": nothing is owed, the handle stays marked.
        meta = await run.store.get_session(run.sid)
        assert meta.cli_resume_recovery["handle"] == "cli-restored"
        assert not meta.cli_resume_recovery["pending"]
    finally:
        await run.aclose()


async def test_a_retry_of_a_replay_the_cli_never_recorded_is_sent_once(tmp_path) -> None:
    """The next send retries "three" itself (a resubmitted wake): it goes to
    the CLI once, as the turn's input, and is not written back first."""
    run, host = await _replay_never_recorded(tmp_path)
    try:
        run.script_path.write_text(json.dumps({
            "turns": [[{"op": "text", "text": "Hello."}, {"op": "result", "cost": 0.0}]],
        }), encoding="utf-8")
        events = await run.turn("three")
        assert isinstance(events[-1], TurnComplete), events[-1]
        assert [c["restore"] for c in host.calls] == [False]
        sent = _prompts_sent(run)
        assert len(sent) == 1 and "three" in sent[0]
        assert run.loop.cli_session_id == "cli-new"
        meta = await run.store.get_session(run.sid)
        assert meta.cli_resume_recovery["handle"] == "cli-new"
        assert not meta.cli_resume_recovery["pending"]
    finally:
        await run.aclose()


def _clock(stamp: str) -> str:
    return f"<system-reminder>\nCurrent time: {stamp}\n</system-reminder>"


async def test_a_retried_wake_with_a_fresh_clock_note_is_still_a_retry(tmp_path) -> None:
    """The host renders a fresh clock note around every send, so a wake the
    scheduler retries a minute later has different content but the same
    submitted prompt. It is the owed prompt's retry: sent once, with only
    the new note, and the old wake is not written back first."""
    run, host = await _replay_never_recorded(
        tmp_path, f"three\n\n{_clock('10:00')}", submitted="three")
    try:
        run.script_path.write_text(json.dumps({
            "turns": [[{"op": "text", "text": "Hello."}, {"op": "result", "cost": 0.0}]],
        }), encoding="utf-8")
        events = await run.turn(f"three\n\n{_clock('10:01')}", submitted_prompt="three")
        assert isinstance(events[-1], TurnComplete), events[-1]
        assert [c["restore"] for c in host.calls] == [False]
        sent = _prompts_sent(run)
        assert len(sent) == 1 and "three" in sent[0]
        assert "10:01" in sent[0] and "10:00" not in sent[0]
        assert run.loop.cli_session_id == "cli-new"
        meta = await run.store.get_session(run.sid)
        assert not meta.cli_resume_recovery["pending"]
    finally:
        await run.aclose()


async def test_a_failed_restore_keeps_the_prompt_owed(tmp_path) -> None:
    """Writing the restored transcript fails, so "four" runs on the handle
    that still lacks "three". Its result must not settle the marker: the
    next send restores the history through "three" after all."""
    run, host = await _replay_never_recorded(tmp_path)
    try:
        run.script_path.write_text(json.dumps({
            "turns": [[{"op": "text", "text": "Hello."}, {"op": "result", "cost": 0.0}]] * 2,
        }), encoding="utf-8")
        host.fail_restore = True
        events = await run.turn("four")
        assert isinstance(events[-1], TurnComplete), events[-1]
        assert [c["restore"] for c in host.calls] == [False, True]
        sent = _prompts_sent(run)
        assert len(sent) == 1 and "four" in sent[0]
        assert run.loop.cli_session_id == "cli-new"
        meta = await run.store.get_session(run.sid)
        assert meta.cli_resume_recovery["handle"] == "cli-new"
        assert meta.cli_resume_recovery["pending"]
        assert meta.cli_resume_recovery["prompt"] == delegated_mod._prompt_key("three")

        host.fail_restore = False
        events = await run.turn("five")
        assert isinstance(events[-1], TurnComplete), events[-1]
        assert [c["restore"] for c in host.calls] == [False, True, True]
        assert host.calls[2]["written"].count("three") == 1
        assert run.loop.cli_session_id == "cli-restored"
        meta = await run.store.get_session(run.sid)
        assert not meta.cli_resume_recovery["pending"]
    finally:
        await run.aclose()


def _answered(question: str) -> Callable[[Scripted], Awaitable[None]]:
    """Post an AskUser ``question`` and answer it, leaving the answer for the
    next turn to carry (``wake=False``: the test sends that turn itself)."""
    async def prepare(run: Scripted) -> None:
        [rid] = await run.loop.ctx.extra["post_questions"](
            [{"question": question, "options": [{"label": "9000"}, {"label": "8080"}]}],
            tool_use_id=f"ask-{len(question)}")
        await run.loop.submit(RespondQuestion(request_id=rid, answer="1",
                                              user_answered=True, wake=False))
    return prepare


def _normal_cli(run: Scripted) -> None:
    run.script_path.write_text(json.dumps({
        "turns": [[{"op": "text", "text": "Hello."}, {"op": "result", "cost": 0.0}]] * 2,
    }), encoding="utf-8")


async def test_a_second_question_wake_does_not_settle_an_owed_one(tmp_path) -> None:
    """A question wake (empty content, the answer appended once and marked
    delivered) is owed on the re-seeded handle. The next question wake also
    has empty content, but carries a different answer: it is not a retry,
    so the first answer is restored before it rather than lost."""
    run, host = await _replay_never_recorded(
        tmp_path, [], source="unpark", prepare=_answered("Which port?"))
    try:
        assert not await run.loop.pending_question_answers()  # delivered once
        _normal_cli(run)
        await _answered("Which host name?")(run)
        events = await run.turn([], source="unpark")
        assert isinstance(events[-1], TurnComplete), events[-1]
        assert [c["restore"] for c in host.calls] == [False, True]
        assert host.calls[1]["text"].count("Which port?") == 1
        sent = _prompts_sent(run)
        assert len(sent) == 1 and "Which host name?" in sent[0] and "Which port?" not in sent[0]
        assert run.loop.cli_session_id == "cli-restored"
        meta = await run.store.get_session(run.sid)
        assert not meta.cli_resume_recovery["pending"]
    finally:
        await run.aclose()


async def test_a_retry_without_the_answer_an_owed_turn_carried_restores_it(tmp_path) -> None:
    """"continue" carried a buffered answer and was left owed. A retry of
    "continue" no longer carries it (it was delivered), so it is not the same
    turn: the history through the answer is restored before the retry."""
    run, host = await _replay_never_recorded(
        tmp_path, "continue", prepare=_answered("Which port?"))
    try:
        _normal_cli(run)
        events = await run.turn("continue")
        assert isinstance(events[-1], TurnComplete), events[-1]
        assert [c["restore"] for c in host.calls] == [False, True]
        assert host.calls[1]["text"].count("Which port?") == 1
        sent = _prompts_sent(run)
        assert len(sent) == 1 and "continue" in sent[0] and "Which port?" not in sent[0]
        meta = await run.store.get_session(run.sid)
        assert not meta.cli_resume_recovery["pending"]
    finally:
        await run.aclose()


def test_an_image_only_prompt_has_its_own_key() -> None:
    image = Image(media_type="image/png", data="aGVsbG8=")
    other = Image(media_type="image/png", data="d29ybGQ=")
    keys = {delegated_mod._prompt_key(c) for c in ([], [image], [other])}
    assert len(keys) == 3
    assert delegated_mod._prompt_key("three") == delegated_mod._prompt_key([Text("three")])


async def test_a_new_loop_does_not_reseed_a_handle_a_recovery_already_made(tmp_path) -> None:
    """The adapter is recreated after a recovery re-seed: the new loop reads
    the stored marker, so three more silent exits on that handle end with
    the clear error instead of a second re-seed."""
    calls, recover = _recorder(delegated_mod.ResumeRecovery("reseeded", "cli-other"))
    run = Scripted(tmp_path, {"spawn_exit": {"code": 1, "stderr": ""}},
                   cli_session_id="cli-new", recover_resume=recover)
    try:
        run.sid = (await run.store.create_session()).session_id
        run.loop._session_id = run.sid
        await run.store.set_cli_session_id(run.sid, "cli-new")
        await run.store.set_cli_resume_recovery(
            run.sid, {"handle": "cli-new", "pending": None, "prompt": None})
        for text in ("one", "two"):
            assert (await run.turn(text))[-1].retriable
        error = (await run.turn("three"))[-1]
        assert isinstance(error, ErrorEvent), error
        assert "could not resume this chat's saved conversation" in error.message
        assert calls == []
        assert run.loop.cli_session_id == "cli-new"
    finally:
        await run.aclose()


async def test_stop_before_the_turn_reaches_the_cli_keeps_it_from_running(tmp_path) -> None:
    """A Stop that lands while the CLI is still starting must not let the
    turn run its tools once the CLI is up (the native loop honours an early
    interrupt the same way)."""
    run = Scripted(tmp_path, {"turns": [_tool_turn(ask=False)]})
    try:
        run.sid = (await run.store.create_session()).session_id
        run.loop._session_id = run.sid
        await run.loop.submit(UserTurn(content="do the thing"))
        await run.loop.submit(Interrupt())  # before the task spawned the CLI
        await asyncio.wait_for(run.loop.wait_turn(), TURN_BUDGET)
        events = run.loop.bus.log(run.sid)
        assert isinstance(events[-1], Interrupted), events[-1]
        assert not _of(events, ToolUse) and not _of(events, ToolResult)
        assert not run.stdin_frames("user")
        # The next turn runs normally.
        after = await run.turn("now go")
        assert isinstance(after[-1], TurnComplete)
    finally:
        await run.aclose()


async def test_stop_while_a_prompt_is_open_denies_it_and_ends_the_turn(tmp_path) -> None:
    turn = [*_tool_turn()[:3], {"op": "wait_interrupt"}, {"op": "result"}]
    run = Scripted(tmp_path, {"turns": [turn]})

    async def stop_instead(loop, event):
        await loop.submit(Interrupt())

    try:
        events = await run.turn("list", on_permission=stop_instead)
        [decision] = run.records("decision")
        assert decision["response"] == {
            "behavior": "deny", "message": "interrupted while awaiting permission",
        }
        assert isinstance(events[-1], Interrupted)
    finally:
        await run.aclose()


# ─── Between turns ──────────────────────────────────────────────────────────


async def test_a_wake_between_turns_is_drained_and_its_prompt_denied(tmp_path) -> None:
    first = [
        {"op": "text", "text": "first answer"}, {"op": "result"},
        # A turn the CLI starts on its own after the result, asking permission.
        {"op": "sleep", "s": 0.05},
        {"op": "tool_use", "id": "wake_t", "name": "Bash", "input": {"command": "rm -rf x"}},
        {"op": "ask", "id": "wake_r", "tool_use_id": "wake_t", "name": "Bash",
         "input": {"command": "rm -rf x"}},
        {"op": "tool_result", "tool_use_id": "wake_t"},
        {"op": "text", "text": "WAKE text"}, {"op": "result"},
    ]
    second = [{"op": "text", "text": "second answer"}, {"op": "result"}]
    run = Scripted(tmp_path, {"turns": [first, second]})
    try:
        await run.turn("one")
        await asyncio.sleep(0.3)
        events = await run.turn("two")
        assert "".join(e.text for e in _of(events, TextDelta)) == "second answer"
        assert not _of(events, PermissionRequest) and not _of(events, ToolUse)
        [decision] = run.records("decision")
        assert decision["response"]["behavior"] == "deny"
        assert "between turns" in decision["response"]["message"]
        path = await run.store.load_path(run.sid)
        assert all("WAKE" not in n.message.text() for n in path)
    finally:
        await run.aclose()


async def test_a_wake_still_running_past_the_drain_bound_gets_a_fresh_cli(tmp_path, monkeypatch) -> None:
    """A wake whose result comes after the drain gave up must not end the
    next turn: that turn runs on a fresh CLI resumed from the saved handle,
    not on the stream the wake is still writing to."""
    monkeypatch.setattr(delegated_mod, "_WAKE_DRAIN_TIMEOUT", 0.3)
    first = [
        {"op": "text", "text": "first answer"}, {"op": "result"},
        {"op": "sleep", "s": 0.05},
        {"op": "text", "text": "WAKE text"},
        {"op": "sleep", "s": 2.0},  # past the drain's bound
        {"op": "text", "text": "LATE wake text"}, {"op": "result"},
    ]
    second = [{"op": "text", "text": "second answer"}, {"op": "result"}]
    run = Scripted(tmp_path, {"turns": [first], "resume_turns": [second]})
    try:
        await run.turn("one")
        await asyncio.sleep(0.3)
        events = await run.turn("two")
        assert isinstance(events[-1], TurnComplete), events[-1]
        assert "".join(e.text for e in _of(events, TextDelta)) == "second answer"
        starts = run.records("start")
        assert len(starts) == 2
        argv = starts[-1]["argv"]
        assert argv[argv.index("--resume") + 1] == "cli-sess-1"
    finally:
        await run.aclose()


async def test_an_oversized_frame_ends_the_cli_and_the_next_turn_resumes(tmp_path, monkeypatch) -> None:
    """A stdout line over the stream limit fails its turn and ends that CLI at
    once: what it writes next is never read as the next turn's reply, which
    runs on a fresh CLI resumed from the saved handle."""
    monkeypatch.setattr(delegated_mod, "STREAM_LINE_LIMIT", 64 * 1024)
    first = [
        {"op": "tool_use", "id": "toolu_big", "name": "Read", "input": {"file_path": "big.txt"}},
        {"op": "tool_result", "tool_use_id": "toolu_big", "content": "x" * 200_000},
        {"op": "sleep", "s": 1.0},
        {"op": "text", "text": "LATE text"}, {"op": "result"},
    ]
    second = [{"op": "text", "text": "second answer"}, {"op": "result"}]
    run = Scripted(tmp_path, {"turns": [first], "resume_turns": [second]},
                   permission_mode="bypassPermissions")
    try:
        events = await run.turn("one")
        error = events[-1]
        assert isinstance(error, ErrorEvent), error
        assert "limit" in error.message
        assert run.loop._proc is None  # ended now, not at the next turn
        events = await run.turn("two")
        assert isinstance(events[-1], TurnComplete), events[-1]
        assert "".join(e.text for e in _of(events, TextDelta)) == "second answer"
        starts = run.records("start")
        assert len(starts) == 2
        argv = starts[-1]["argv"]
        assert argv[argv.index("--resume") + 1] == "cli-sess-1"
    finally:
        await run.aclose()


async def test_an_oversized_startup_frame_never_gets_the_turn(tmp_path, monkeypatch) -> None:
    """A frame over the stream limit while the CLI registers its hooks puts
    that CLI out of step before any turn: it is ended and the turn fails
    without the user frame ever being written to it."""
    monkeypatch.setattr(delegated_mod, "STREAM_LINE_LIMIT", 64 * 1024)
    run = Scripted(tmp_path, {"init": {"tools": ["Bash", "x" * 200_000]}})
    try:
        events = await run.turn("one")
        error = events[-1]
        assert isinstance(error, ErrorEvent), error
        assert "startup frame" in error.message
        assert run.loop._proc is None
        assert run.stdin_frames("control_request", "initialize")  # it got that far
        assert not run.stdin_frames("user")
    finally:
        await run.aclose()


# ─── A CLI that fails ───────────────────────────────────────────────────────


class _NotYetReaped:
    """A CLI process that has exited but whose exit the child watcher has not
    recorded yet: ``returncode`` still reads None, as it does for a moment
    after every crash (and for as long as a CLI that closed stdout lingers)."""

    returncode = None

    def __init__(self, proc: Any) -> None:
        self._proc = proc

    def __getattr__(self, name: str) -> Any:
        return getattr(self._proc, name)


async def test_a_cli_crash_mid_turn_errors_it_and_the_next_turn_respawns(tmp_path) -> None:
    script = {
        "turns": [[{"op": "text", "text": "partial"}, {"op": "exit", "code": 3}]],
        # The respawned CLI resumes the conversation.
        "resume_turns": [[{"op": "text", "text": "back again"}, {"op": "result"}]],
    }
    run = Scripted(tmp_path, script)
    try:
        events = await run.turn("one")
        assert isinstance(events[-1], ErrorEvent)
        assert "closed before result" in events[-1].message
        # The next turn may start before the crashed process is reaped.
        run.loop._proc = _NotYetReaped(run.loop._proc)
        events = await run.turn("two")
        assert isinstance(events[-1], TurnComplete), events[-1]
        assert "".join(e.text for e in _of(events, TextDelta)) == "back again"
        starts = run.records("start")
        assert len(starts) == 2 and "--resume" in starts[1]["argv"]
    finally:
        await run.aclose()


async def test_a_cli_that_died_between_turns_behind_buffered_lines_is_respawned(tmp_path) -> None:
    """R8-11: stdout still held lines ahead of EOF, so the dead CLI counted as
    reusable; the between-turn drain read them, hit EOF, and the turn then
    wrote into the closed pipe and failed instead of resuming."""
    script = {
        "turns": [[{"op": "text", "text": "first"}, {"op": "result"},
                   {"op": "raw", "line": "stray output after the result"},
                   {"op": "exit", "code": 0}]],
        "resume_turns": [[{"op": "text", "text": "resumed"}, {"op": "result"}]],
    }
    run = Scripted(tmp_path, script)
    try:
        events = await run.turn("one")
        assert isinstance(events[-1], TurnComplete), events[-1]
        proc = run.loop._proc
        for _ in range(200):  # the stray line and EOF are both buffered
            if proc.stdout._eof:
                break
            await asyncio.sleep(0.01)
        assert proc.stdout._eof and not proc.stdout.at_eof()
        # Exited, but not reaped yet: returncode still reads None.
        run.loop._proc = _NotYetReaped(proc)
        events = await run.turn("two")
        assert isinstance(events[-1], TurnComplete), events[-1]
        assert "".join(e.text for e in _of(events, TextDelta)) == "resumed"
        starts = run.records("start")
        assert len(starts) == 2 and "--resume" in starts[1]["argv"]
    finally:
        await run.aclose()


async def test_a_cli_that_exits_at_start_fails_the_turn_instead_of_hanging(tmp_path) -> None:
    run = Scripted(tmp_path, {"spawn_exit": {"code": 1, "stderr": "Invalid API key"}})
    try:
        events = await run.turn("hi")
        assert isinstance(events[-1], ErrorEvent)
    finally:
        await run.aclose()


async def test_a_failed_result_is_an_error_that_still_bills_the_turn(tmp_path) -> None:
    turn = [{"op": "text", "text": "trying"},
            {"op": "result", "subtype": "error_during_execution", "errors": ["tool crashed"],
             "cost": 0.02, "usage": {"input_tokens": 40, "output_tokens": 4}}]
    run = Scripted(tmp_path, {"turns": [turn]})
    try:
        events = await run.turn("hi")
        error = events[-1]
        assert isinstance(error, ErrorEvent) and "tool crashed" in error.message
        assert error.cost_usd == pytest.approx(0.02)
        assert error.usage["input_tokens"] == 40
        assert error.num_model_calls == 1
    finally:
        await run.aclose()


async def test_malformed_and_foreign_stdout_lines_are_skipped(tmp_path) -> None:
    turn = [
        {"op": "raw", "line": "Warning: something the CLI printed"},
        {"op": "raw", "line": "{not json"},
        {"op": "raw", "line": "[1, 2]"},
        {"op": "raw", "line": "42"},
        {"op": "raw", "line": "null"},
        {"op": "frame", "frame": {"type": "assistant", "message": None}},
        {"op": "frame", "frame": {"type": "user", "message": "x"}},
        {"op": "frame", "frame": {"type": "brand_new_frame", "x": 1}},
        {"op": "text", "text": "still fine"},
        {"op": "result"},
    ]
    run = Scripted(tmp_path, {"turns": [turn]})
    try:
        events = await run.turn("hi")
        assert not _of(events, ErrorEvent), _of(events, ErrorEvent)
        assert isinstance(events[-1], TurnComplete)
        assert "".join(e.text for e in _of(events, TextDelta)) == "still fine"
    finally:
        await run.aclose()


# ─── Usage ──────────────────────────────────────────────────────────────────


async def test_usage_is_reported_once_per_model_call_with_the_clis_totals(tmp_path) -> None:
    call_1 = {"input_tokens": 100, "output_tokens": 20,
              "cache_read_input_tokens": 5000, "cache_creation_input_tokens": 300}
    call_2 = {"input_tokens": 30, "output_tokens": 12,
              "cache_read_input_tokens": 5300, "cache_creation_input_tokens": 0}
    turn = [
        # One model message split into two per-block frames repeating its usage.
        {"op": "thinking", "text": "plan", "msg_id": "m1", "usage": call_1},
        {"op": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "a"},
         "msg_id": "m1", "usage": call_1},
        {"op": "serve", "subtype": "get_context_usage", "count": 1, "timeout": 5},
        {"op": "tool_result", "tool_use_id": "t1", "content": "contents"},
        {"op": "text", "text": "done", "msg_id": "m2", "usage": call_2},
        {"op": "serve", "subtype": "get_context_usage", "count": 2, "timeout": 5},
        {"op": "result", "num_turns": 2, "cost": 0.0456,
         "usage": {"input_tokens": 130, "output_tokens": 32,
                   "cache_read_input_tokens": 10300, "cache_creation_input_tokens": 300}},
    ]
    run = Scripted(tmp_path, {"turns": [turn]})
    try:
        events = await run.turn("hi")
        usages = _of(events, Usage)
        calls = [u for u in usages if u.input_tokens or u.output_tokens]
        snapshots = [u for u in usages if u.context_usage]
        assert [(u.input_tokens, u.output_tokens, u.cache_read_tokens, u.cache_creation_tokens)
                for u in calls] == [(100, 20, 5000, 300), (30, 12, 5300, 0)]
        assert [u.raw["model_call_index"] for u in calls] == [1, 2]
        # The context breakdown after each call, carrying that call's index.
        assert [u.raw.get("model_call_index") for u in snapshots] == [1, 2]
        assert all(u.context_usage["totalTokens"] == 12000 for u in snapshots)
        done = events[-1]
        assert isinstance(done, TurnComplete)
        assert done.cost_usd == pytest.approx(0.0456)
        assert done.num_model_calls == 2
        assert done.usage["cache_read_input_tokens"] == 10300
    finally:
        await run.aclose()


def _se(event: dict) -> dict:
    return {"op": "frame", "frame": {"type": "stream_event", "uuid": "u", "event": event}}


def _block_frame(msg_id: str, block: dict, usage: dict, stop: str | None) -> dict:
    return {"op": "frame", "frame": {"type": "assistant", "message": {
        "id": msg_id, "model": "claude-fake", "role": "assistant", "content": [block],
        "usage": usage, "stop_reason": stop,
    }}}


async def test_usage_takes_each_calls_output_from_its_message_delta(tmp_path) -> None:
    """What CLI 2.1.285 really sends: every per-block assistant frame repeats
    the message_start usage (output a few tokens); the final output count
    arrives only on the partial stream's message_delta."""
    start_1 = {"input_tokens": 100, "output_tokens": 2,
               "cache_read_input_tokens": 5000, "cache_creation_input_tokens": 300}
    start_2 = {"input_tokens": 30, "output_tokens": 1,
               "cache_read_input_tokens": 5300, "cache_creation_input_tokens": 0}
    text = {"type": "text", "text": "reading"}
    tool = {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "a"}}
    turn = [
        _se({"type": "message_start", "message": {"id": "m1", "usage": start_1}}),
        _se({"type": "content_block_start", "index": 0, "content_block": {"type": "text"}}),
        _se({"type": "content_block_delta", "index": 0,
             "delta": {"type": "text_delta", "text": "reading"}}),
        _se({"type": "content_block_stop", "index": 0}),
        _block_frame("m1", text, start_1, None),
        _se({"type": "content_block_start", "index": 1, "content_block": {
            "type": "tool_use", "id": "t1", "name": "Read"}}),
        _se({"type": "content_block_delta", "index": 1, "delta": {
            "type": "input_json_delta", "partial_json": '{"file_path": "a"}'}}),
        _se({"type": "content_block_stop", "index": 1}),
        _block_frame("m1", tool, start_1, None),
        _se({"type": "message_delta", "delta": {"stop_reason": "tool_use"},
             "usage": {"output_tokens": 20}}),
        _se({"type": "message_stop"}),
        {"op": "serve", "subtype": "get_context_usage", "count": 1, "timeout": 5},
        {"op": "tool_result", "tool_use_id": "t1", "content": "contents"},
        _se({"type": "message_start", "message": {"id": "m2", "usage": start_2}}),
        _se({"type": "content_block_start", "index": 0, "content_block": {"type": "text"}}),
        _se({"type": "content_block_delta", "index": 0,
             "delta": {"type": "text_delta", "text": "done"}}),
        _se({"type": "content_block_stop", "index": 0}),
        _block_frame("m2", {"type": "text", "text": "done"}, start_2, None),
        _se({"type": "message_delta", "delta": {"stop_reason": "end_turn"},
             "usage": {"output_tokens": 12}}),
        _se({"type": "message_stop"}),
        {"op": "serve", "subtype": "get_context_usage", "count": 2, "timeout": 5},
        {"op": "result", "num_turns": 2, "cost": 0.0456,
         "usage": {"input_tokens": 130, "output_tokens": 32,
                   "cache_read_input_tokens": 10300, "cache_creation_input_tokens": 300}},
    ]
    run = Scripted(tmp_path, {"turns": [turn]}, partial=True)
    try:
        events = await run.turn("hi")
        usages = _of(events, Usage)
        calls = [u for u in usages if not u.context_usage]
        assert [(u.input_tokens, u.output_tokens, u.cache_read_tokens, u.cache_creation_tokens)
                for u in calls] == [(100, 20, 5000, 300), (30, 12, 5300, 0)]
        assert [u.raw["model_call_index"] for u in calls] == [1, 2]
        # Each call's context snapshot follows that call's own record, so a
        # host never counts a snapshot as a call of its own.
        order = [(u.raw.get("model_call_index"), bool(u.context_usage)) for u in usages]
        assert order == [(1, False), (1, True), (2, False), (2, True)]
        [use] = _of(events, ToolUse)
        assert use.input == {"file_path": "a"}
        done = events[-1]
        assert isinstance(done, TurnComplete) and done.num_model_calls == 2
    finally:
        await run.aclose()


async def test_multi_turn_cost_is_the_increase_of_the_clis_total(tmp_path) -> None:
    """The fake's default result reports the same total (0.001) every turn,
    as a real CLI process would if later turns cost nothing."""
    run = Scripted(tmp_path, {})
    try:
        first = (await run.turn("one"))[-1]
        second = (await run.turn("two"))[-1]
        assert first.cost_usd == pytest.approx(0.001)
        assert second.cost_usd == pytest.approx(0.0)
        assert second.usage["cli_total_cost_usd"] == pytest.approx(0.001)
    finally:
        await run.aclose()


# ─── The CLI's environment ──────────────────────────────────────────────────


async def test_the_cli_child_gets_a_scrubbed_environment(tmp_path, monkeypatch) -> None:
    for name, value in {
        "OWNER_PASSWORD": "hunter2", "DATABASE_URL": "postgres://x", "PGPASSWORD": "pg",
        "SHUFFLE_DESKTOP_LIFECYCLE_TOKEN": "t", "MY_SERVICE_TOKEN": "s",
        "ANTHROPIC_API_KEY": "sk-host", "ANTHROPIC_AUTH_TOKEN": "host-token",
        "HARMLESS_SETTING": "kept",
    }.items():
        monkeypatch.setenv(name, value)
    run = Scripted(tmp_path, {}, env={
        # What inject_claude_code_auth hands over in subscription mode.
        "FLUID_CHILD_ENV_UNSET": "ANTHROPIC_API_KEY,ANTHROPIC_AUTH_TOKEN",
        "FAL_KEY": "fal-on-purpose",
    })
    try:
        await run.turn("hi")
        [start] = run.records("start")
        env = start["env"]
        for secret in ("OWNER_PASSWORD", "DATABASE_URL", "PGPASSWORD",
                       "SHUFFLE_DESKTOP_LIFECYCLE_TOKEN", "MY_SERVICE_TOKEN",
                       "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "FLUID_CHILD_ENV_UNSET"):
            assert secret not in env, secret
        assert env["HARMLESS_SETTING"] == "kept"
        assert env["FAL_KEY"] == "fal-on-purpose"
        assert env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"
    finally:
        await run.aclose()


async def test_rejected_rate_limit_without_utilization_reaches_the_bus(tmp_path) -> None:
    """The 2.1.x CLI can report a window ``rejected`` with no utilization; the
    verdict is the only sign the window is exhausted, so it must not be lost."""
    turn = [
        {"op": "frame", "frame": {"type": "rate_limit_event", "rate_limit_info": {
            "status": "rejected", "rateLimitType": "five_hour", "resetsAt": 1900000000,
        }}},
        {"op": "text", "text": "limited"},
        {"op": "result"},
    ]
    run = Scripted(tmp_path, {"turns": [turn]})
    try:
        events = await run.turn("hi")
        assert isinstance(events[-1], TurnComplete)
        (limit,) = _of(events, RateLimit)
        assert (limit.kind, limit.status, limit.utilization, limit.resets_at) == (
            "five_hour", "rejected", None, 1900000000,
        )
    finally:
        await run.aclose()


# ─── Stop while the loop waits on the CLI ───────────────────────────────────


def _user_texts(run: Scripted) -> list[str]:
    return [f["message"]["content"][0]["text"] for f in run.stdin_frames("user")]


async def _stop_after(run: Scripted, delay: float) -> None:
    await asyncio.sleep(delay)
    await run.loop.submit(Interrupt())


async def test_stop_during_the_between_turn_drain_ends_the_turn_at_once(tmp_path) -> None:
    """A wake turn in flight holds the next turn in the drain (up to 30 s). A
    Stop must end that wait at once, with the turn Interrupted and its message
    never sent, instead of sitting out the wake."""
    wake_s = 2.0
    first = [
        {"op": "text", "text": "first answer"}, {"op": "result"},
        # A turn the CLI starts on its own: its first frame arms the drain wait.
        {"op": "sleep", "s": 0.05},
        {"op": "text", "text": "WAKE started"},
        {"op": "sleep", "s": wake_s},
        {"op": "text", "text": "WAKE text"}, {"op": "result"},
    ]
    second = [{"op": "text", "text": "second answer"}, {"op": "result"}]
    run = Scripted(tmp_path, {"turns": [first, second]})
    try:
        await run.turn("one")
        await asyncio.sleep(0.3)  # the wake's first frame is out
        clock = asyncio.get_running_loop()
        started = clock.time()
        stopper = asyncio.create_task(_stop_after(run, 0.1))
        events = await run.turn("two")
        elapsed = clock.time() - started
        await stopper
        assert isinstance(events[-1], Interrupted), events[-1]
        assert elapsed < 1.0, elapsed
        assert not _of(events, TextDelta)
        # R11-3: the Stop ended the drain, not the wake. The next turn, sent
        # while the wake is still running, waits for the wake's result instead
        # of writing into it and taking "WAKE text" as its answer.
        events = await run.turn("three")
        assert isinstance(events[-1], TurnComplete), events[-1]
        assert "".join(e.text for e in _of(events, TextDelta)) == "second answer"
        assert _user_texts(run) == ["one", "three"]  # "two" never reached the CLI
    finally:
        await run.aclose()


async def test_a_wake_that_starts_during_a_between_turn_switch_is_waited_for(tmp_path) -> None:
    """R12-1: a wake whose first frames the control pump reads (a model switch
    or a context-usage capture between turns) is still owed its result. The
    next turn waits for it instead of writing into it and taking "WAKE text"
    as its answer."""
    first = [
        {"op": "text", "text": "first answer"}, {"op": "result"},
        {"op": "sleep", "s": 0.05},
        {"op": "text", "text": "WAKE started"},
        # The switch is answered mid-wake: the pump reads "WAKE started".
        {"op": "serve", "subtype": "set_model", "count": 1, "timeout": 3},
        {"op": "sleep", "s": 1.5},
        {"op": "text", "text": "WAKE text"}, {"op": "result"},
    ]
    second = [{"op": "text", "text": "second answer"}, {"op": "result"}]
    run = Scripted(tmp_path, {"turns": [first, second]})
    try:
        await run.turn("one")
        await asyncio.sleep(0.3)  # the wake's first frame is out
        await run.loop.submit(SetModel(model="claude-other"))
        assert run.loop.model == "claude-other"
        assert run.loop._wake_in_flight
        events = await run.turn("two")
        assert isinstance(events[-1], TurnComplete), events[-1]
        assert "".join(e.text for e in _of(events, TextDelta)) == "second answer"
        assert _user_texts(run) == ["one", "two"]
    finally:
        await run.aclose()


async def test_stop_during_a_setting_acknowledgement_wait_keeps_the_old_value(
    tmp_path, monkeypatch,
) -> None:
    """A switch the CLI has not acknowledged yet waits up to CONTROL_TIMEOUT
    (5 s); a Stop ends that wait at once and the switch is not recorded. A
    Stop left over from before does not cut the next switch short.

    R11-4: the Stop still ends the turn the switch was preparing, and since
    the frame reached the CLI its model is unknown: the next turn re-sends the
    recorded one, and a CLI that never answers is restarted on it."""
    monkeypatch.setattr(delegated_mod, "CONTROL_TIMEOUT", 0.5)
    run = Scripted(tmp_path, {"controls": {"set_model": "mute"}})
    try:
        await run.turn("hi")
        clock = asyncio.get_running_loop()
        started = clock.time()
        stopper = asyncio.create_task(_stop_after(run, 0.1))
        with pytest.raises(RuntimeError, match="stopped before .* set_model"):
            await run.loop.submit(SetModel(model="claude-other"))
        elapsed = clock.time() - started
        await stopper
        assert elapsed < 1.0, elapsed
        assert run.loop.model == "claude-fake"
        assert not run.loop._pending_controls
        # The earlier Stop is spent for switches: an acknowledged one records.
        await run.loop.submit(SetPermissionMode(mode="acceptEdits"))
        assert run.loop.permission_mode == "acceptEdits"
        # The turn the stopped switch was preparing ends Interrupted, unsent.
        events = await run.turn("two")
        assert isinstance(events[-1], Interrupted), events[-1]
        assert not _of(events, TextDelta)
        # The next turn re-sends the model; unanswered, the CLI is restarted
        # on the recorded values and the session still takes turns.
        events = await run.turn("three")
        assert isinstance(events[-1], TurnComplete), events[-1]
        sent = [f["request"]["model"] for f in run.stdin_frames("control_request", "set_model")]
        assert sent == ["claude-other", "claude-fake"]
        starts = run.records("start")
        assert len(starts) == 2, starts
        argv = starts[1]["argv"]
        assert argv[argv.index("--model") + 1] == "claude-fake"
        assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
        assert _user_texts(run) == ["hi", "three"]
    finally:
        await run.aclose()


def _record_order(run: Scripted) -> list[tuple[str, Any]]:
    """The fake's applied switches and received user texts, in order."""
    rows = [json.loads(line) for line in run.record_path.read_text().splitlines() if line]
    order: list[tuple[str, Any]] = []
    for row in rows:
        if row["kind"] == "applied" and row["subtype"] == "set_model":
            order.append(("model", row["value"]))
        elif row["kind"] == "stdin" and row["frame"].get("type") == "user":
            order.append(("user", row["frame"]["message"]["content"][0]["text"]))
    return order


@pytest.mark.parametrize("how", ["stop", "timeout"])
async def test_a_switch_the_cli_applies_after_the_wait_ended_is_undone_before_the_next_turn(
    tmp_path, monkeypatch, how,
) -> None:
    """R11-4: the CLI applies a set_model whose wait a Stop or the deadline
    already ended, and its late reply is dropped. The loop keeps the old model,
    so the next turn re-sends it before the user frame: the CLI and the
    recorded model agree again. A Stop also ends the turn it was preparing."""
    monkeypatch.setattr(delegated_mod, "CONTROL_TIMEOUT", 0.3)
    run = Scripted(tmp_path, {"controls": {"set_model": {"late": 0.6}}})
    try:
        await run.turn("one")
        stopper = asyncio.create_task(_stop_after(run, 0.1)) if how == "stop" else None
        with pytest.raises(RuntimeError, match="set_model"):
            await run.loop.submit(SetModel(model="claude-other"))
        if stopper is not None:
            await stopper
        assert run.loop.model == "claude-fake"
        if how == "stop":
            events = await run.turn("two")
            assert isinstance(events[-1], Interrupted), events[-1]
        # The CLI applies the switch after all (its reply finds no one waiting).
        for _ in range(500):
            if run.records("applied"):
                break
            await asyncio.sleep(0.01)
        assert run.records("applied")[0]["value"] == "claude-other"
        events = await run.turn("three" if how == "stop" else "two")
        assert isinstance(events[-1], TurnComplete), events[-1]
        last = "three" if how == "stop" else "two"
        assert _record_order(run) == [
            ("user", "one"), ("model", "claude-other"), ("model", "claude-fake"), ("user", last),
        ]
        assert len(run.records("start")) == 1  # re-sent, not restarted
        assert not run.loop._unconfirmed_settings
    finally:
        await run.aclose()


async def test_stop_while_a_dead_cli_is_respawned_does_not_start_the_turn(tmp_path) -> None:
    """R8-11 with a Stop: the CLI died between turns behind buffered lines, so
    the next turn respawns it. A Stop landing during that respawn must keep
    the turn off the new CLI; the turn after it runs there normally."""
    script = {
        "turns": [[{"op": "text", "text": "first"}, {"op": "result"},
                   {"op": "raw", "line": "stray output after the result"},
                   {"op": "exit", "code": 0}]],
        "resume_turns": [[{"op": "text", "text": "resumed"}, {"op": "result"}]],
    }
    run = Scripted(tmp_path, script)
    try:
        events = await run.turn("one")
        assert isinstance(events[-1], TurnComplete), events[-1]
        proc = run.loop._proc
        for _ in range(200):  # the stray line and EOF are both buffered
            if proc.stdout._eof:
                break
            await asyncio.sleep(0.01)
        run.loop._proc = _NotYetReaped(proc)

        respawning = asyncio.Event()
        original_guard = run.loop._version_guard

        async def slow_guard() -> None:
            respawning.set()
            await asyncio.sleep(0.3)
            await original_guard()

        async def stop_on_respawn() -> None:
            await respawning.wait()
            await run.loop.submit(Interrupt())

        run.loop._version_guard = slow_guard
        stopper = asyncio.create_task(stop_on_respawn())
        events = await run.turn("two")
        await stopper
        run.loop._version_guard = original_guard
        assert isinstance(events[-1], Interrupted), events[-1]
        assert not _of(events, TextDelta)

        events = await run.turn("three")
        assert isinstance(events[-1], TurnComplete), events[-1]
        assert "".join(e.text for e in _of(events, TextDelta)) == "resumed"
        starts = run.records("start")
        assert len(starts) == 2 and "--resume" in starts[1]["argv"]
        assert _user_texts(run) == ["one", "three"]  # "two" reached neither CLI
    finally:
        await run.aclose()


# ─── A turn the host's storage cut off ──────────────────────────────────────


class OperationalError(Exception):
    """Stands in for the database driver's base class (matched by name)."""


class LockNotAvailable(OperationalError):
    """PostgreSQL 55P03, as psycopg raises it."""


_LOCK_TIMEOUT = "canceling statement due to lock timeout\nLINE 1: INSERT INTO fluid_session_nodes"


class _FailingStore(MemoryStore):
    """Fails the next write of an assistant node with ``self.fail``."""

    def __init__(self) -> None:
        super().__init__()
        self.fail: Exception | None = None

    async def append(self, session_id: str, node: Any) -> None:
        if self.fail is not None and node.message.role == "assistant":
            exc, self.fail = self.fail, None
            raise exc
        await super().append(session_id, node)


def _cut_off_cli(**extra: Any) -> dict:
    """The CLI answers with text, then keeps working (reads until stdin
    closes); a resumed CLI finishes its turn."""
    done = [{"op": "text", "text": "Done."}, {"op": "result", "cost": 0.0}]
    return {"turns": [[{"op": "text", "text": "Working on it."}, {"op": "hang"}], done],
            "resume_turns": [done, done], **extra}


@pytest.mark.parametrize("exc, wording", [
    (LockNotAvailable(_LOCK_TIMEOUT),
     "the turn stopped on a transient storage or transport failure (LockNotAvailable: "),
    (RuntimeError("boom"), "the turn stopped on an unexpected harness error (RuntimeError: boom)"),
])
async def test_a_turn_a_store_failure_cut_off_ends_in_plain_words_and_stops_the_cli(
    tmp_path, exc, wording,
) -> None:
    """The stored error is the plain wording the native loop gives, not
    ``repr(exc)``; and the CLI, which would run on with nobody reading its
    output (tools included), is stopped with the turn."""
    store = _FailingStore()
    run = Scripted(tmp_path, _cut_off_cli(), store=store)
    try:
        store.fail = exc
        events = await run.turn("go")
        error = events[-1]
        assert isinstance(error, ErrorEvent), error
        assert error.message.startswith(wording), error.message
        assert repr(exc) not in error.message
        assert run.loop._proc is None
    finally:
        await run.aclose()


_NOT_THE_USER = "the user did not stop it"


@pytest.mark.parametrize("new_adapter", [False, True])
async def test_the_turn_after_a_storage_cut_off_says_the_user_did_not_stop_it(
    tmp_path, new_adapter,
) -> None:
    """Killing the CLI mid-turn leaves Claude Code's own "the user doesn't
    want to take this action" marker in its transcript, which the next turn
    read as a stop by the user. The next prompt the model reads says, once,
    that an internal storage error ended the turn — also when the adapter
    was recreated in between (the pool evicts an idle session)."""
    store = _FailingStore()
    run = Scripted(tmp_path, _cut_off_cli(), store=store)
    try:
        store.fail = LockNotAvailable(_LOCK_TIMEOUT)
        assert isinstance((await run.turn("go"))[-1], ErrorEvent)
        if new_adapter:
            handle = run.loop.cli_session_id
            await run.loop.aclose()
            # As the adapter builds it: the stored handle, nothing else.
            run.loop = run.new_loop(cli_session_id=handle)
            run.loop._session_id = run.sid
        second = (await run.turn("carry on"))[-1]
        assert isinstance(second, TurnComplete), getattr(second, "message", second)
        assert isinstance((await run.turn("and then?"))[-1], TurnComplete)
        prompts = [json.dumps(f["message"]["content"]) for f in run.stdin_frames("user")]
        assert len(prompts) == 3
        assert _NOT_THE_USER not in prompts[0]
        assert prompts[1].count(_NOT_THE_USER) == 1
        assert "storage error" in prompts[1]
        assert _NOT_THE_USER not in prompts[2]  # said once
        # It is part of what the model read, so the stored prompt keeps it.
        path = await store.load_path(run.sid)
        users = [n.message.text() for n in path if n.message.role == "user"]
        assert [_NOT_THE_USER in text for text in users] == [False, True, False]
    finally:
        await run.aclose()



async def test_a_storage_cut_off_after_the_cli_took_an_owed_replay_pays_it(tmp_path) -> None:
    """The retried owed prompt reaches the CLI, which answers; saving that
    answer is cut off. The CLI has the prompt, so nothing is owed: left owed,
    the next (different) prompt would write the host's history, which lacks
    what this turn ran, back over the CLI's transcript."""
    run, host = await _replay_never_recorded(tmp_path)
    try:
        run.script_path.write_text(json.dumps({
            "turns": [[{"op": "text", "text": "Working on it."}, {"op": "hang"}]],
        }), encoding="utf-8")
        append = run.store.append

        async def cut_off(session_id: str, node: Any) -> None:
            if node.message.role == "assistant":
                raise LockNotAvailable(_LOCK_TIMEOUT)
            await append(session_id, node)

        run.store.append = cut_off  # type: ignore[method-assign]
        error = (await run.turn("three"))[-1]
        assert isinstance(error, ErrorEvent), error
        assert "transient storage" in error.message
        meta = await run.store.get_session(run.sid)
        assert meta.cli_resume_recovery["handle"] == "cli-new"
        assert not meta.cli_resume_recovery["pending"]
        assert [c["restore"] for c in host.calls] == [False]
    finally:
        await run.aclose()


async def test_a_storage_cut_off_on_the_first_streamed_block_pays_an_owed_replay(tmp_path) -> None:
    """The same, when the write cut off is the first streamed event of the
    answer (before any node is mapped): a streamed answer is the CLI taking
    the prompt too."""
    run, host = await _replay_never_recorded(tmp_path)
    try:
        run.script_path.write_text(json.dumps({
            "turns": [[{"op": "stream_text", "text": "Working on it."}, {"op": "hang"}]],
        }), encoding="utf-8")
        append_event = run.store.append_event
        failed: list[str] = []

        async def cut_off(session_id: str, event: Any) -> None:
            if not failed and type(event).__name__ == "BlockStart":
                failed.append(type(event).__name__)
                raise LockNotAvailable(_LOCK_TIMEOUT)
            await append_event(session_id, event)

        run.store.append_event = cut_off  # type: ignore[method-assign]
        error = (await run.turn("three"))[-1]
        assert failed
        assert isinstance(error, ErrorEvent), error
        meta = await run.store.get_session(run.sid)
        assert meta.cli_resume_recovery["handle"] == "cli-new"
        assert not meta.cli_resume_recovery["pending"]
    finally:
        await run.aclose()


async def test_a_storage_cut_off_after_a_stop_adds_no_not_the_user_note(tmp_path) -> None:
    """The user stopped the turn, then a write of its ending was cut off: the
    CLI is still stopped, but the next prompt must not claim the user did not
    stop it."""
    store = _FailingStore()
    done = [{"op": "text", "text": "Done."}, {"op": "result", "cost": 0.0}]
    stopped = _interruptible_turn("success")
    # An answer frame the CLI writes after the Stop: its write is cut off.
    stopped.insert(2, {"op": "text", "text": "Stopping."})
    run = Scripted(tmp_path, {"turns": [stopped, done],
                              "resume_turns": [done, done]}, store=store, partial=True)
    try:
        async def on_event(event: Any) -> None:
            if isinstance(event, TextDelta) and not run.loop._interrupted.is_set():
                await run.loop.submit(Interrupt())
                store.fail = LockNotAvailable(_LOCK_TIMEOUT)

        error = (await run.turn("long job", on_event=on_event))[-1]
        assert store.fail is None  # the write was cut off
        assert isinstance(error, ErrorEvent), error
        assert run.loop._proc is None
        assert isinstance((await run.turn("next"))[-1], TurnComplete)
        prompts = [json.dumps(f["message"]["content"]) for f in run.stdin_frames("user")]
        assert len(prompts) == 2
        assert _NOT_THE_USER not in prompts[1]
    finally:
        await run.aclose()


class _FailingPromptStore(MemoryStore):
    """Fails the next write of a user (prompt) node with ``self.fail``."""

    def __init__(self) -> None:
        super().__init__()
        self.fail: Exception | None = None

    async def append(self, session_id: str, node: Any) -> None:
        if self.fail is not None and node.message.role == "user":
            exc, self.fail = self.fail, None
            raise exc
        await super().append(session_id, node)


async def test_a_prompt_whose_own_insert_timed_out_says_to_send_it_again(tmp_path) -> None:
    """The prompt never reached the store nor the CLI: there is nothing to
    resume, so the words say to send it again, and no note is owed."""
    store = _FailingPromptStore()
    done = [{"op": "text", "text": "Done."}, {"op": "result", "cost": 0.0}]
    run = Scripted(tmp_path, {"turns": [done, done]}, store=store)
    try:
        assert isinstance((await run.turn("one"))[-1], TurnComplete)
        store.fail = LockNotAvailable(_LOCK_TIMEOUT)
        error = (await run.turn("two"))[-1]
        assert store.fail is None
        assert isinstance(error, ErrorEvent), error
        assert "before its prompt was saved (LockNotAvailable: " in error.message, error.message
        assert "send it again" in error.message
        assert "resume the turn" not in error.message
        assert isinstance((await run.turn("three"))[-1], TurnComplete)
        prompts = [json.dumps(f["message"]["content"]) for f in run.stdin_frames("user")]
        assert len(prompts) == 2
        assert _NOT_THE_USER not in prompts[1]
    finally:
        await run.aclose()
