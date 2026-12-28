"""Direct control of a Claude chat, through the real CLI bridge and hook gate.

The desktop devices are fake. The approval callback, the DelegatedLoop, its
loopback bridge and the computer-use server are the real ones.
"""
import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fluid.engine.delegated import DelegatedLoop
from fluid.hooks.bus import HookBus
from fluid.store.base import MemoryStore
from fluid.tools.mcp import bridge_child
from fluid.tools.registry import ToolCtx, ToolOutcome, ToolRegistry, ToolSpec

from app.core import chat_control, pc_surface, session_runtime, talk_control, voice_stream
from app.core.provider.fluid_tool_bridge import register_sdk_tools
from app.core.provider.harness_adapter import HarnessAdapter
from app.mcp.computer_use import abort, access, activity, safety
from tests.mcp.test_chat_control import ARGS, SID, approve
from tests.mcp.test_chat_control import chat as chat
from tests.mcp.test_computer_use_tools import desktop as desktop

DESKTOP = "mcp__computer-use__"
CLI = "mcp__fluid_bundled__"


@pytest.fixture
async def claude(chat, desktop, monkeypatch):
    registry = ToolRegistry()
    register_sdk_tools(registry, "computer-use", desktop.catalog.values(), default_risk="write")
    ran = []

    async def probe(args, ctx):
        ran.append(args)
        return ToolOutcome(text="ran")

    registry.register_builtin(ToolSpec(name="Probe", description="test", input_schema={"type": "object"}), probe)
    loop = DelegatedLoop(store=MemoryStore(), model="example", registry=registry, ctx=ToolCtx(), hooks=HookBus())
    loop.cli_hooks_registered = True  # as after the CLI's initialize reply
    surface = loop.ctx.extra["primary_turn_surface"] = pc_surface.ClaudeSurface(SID, loop)
    monkeypatch.setattr(chat.runtime, "_live_adapter", lambda: SimpleNamespace(_engine=loop))
    await loop._start_bundled_server()

    async def call(name, args, *, tid="one", agent=None):
        """What the CLI does: its PreToolUse hook first, then our tool server."""
        bundled = loop._registry_spec(name) is not None
        loop._remember_bridge_agent(tid, agent)
        hook = await loop._cli_pre_tool_use({
            "tool_name": (CLI if bundled else "") + name, "tool_input": args,
            **({"agent_id": agent} if agent else {}),
        }, tid)
        denied = hook.get("hookSpecificOutput", {})
        if denied.get("permissionDecision") == "deny":
            return {"is_error": True, "text": denied["permissionDecisionReason"], "by": "hook"}
        if not bundled:
            return {"is_error": False, "text": "", "by": "cli"}

        def ask():
            with bridge_child.dial(loop._socket_path) as sock:
                return bridge_child.exchange(sock, {
                    "op": "call", "name": name, "arguments": args, "tool_use_id": tid,
                }, loop._bridge_token)
        return await asyncio.to_thread(ask)

    try:
        yield SimpleNamespace(loop=loop, surface=surface, call=call, ran=ran, chat=chat)
    finally:
        loop._socket_server.close()
        await loop._socket_server.wait_closed()


async def grant(claude, tmp_path, monkeypatch):
    await approve(claude.chat, tmp_path, monkeypatch)
    result = await claude.call(DESKTOP + "request_access", ARGS)
    assert not result["is_error"], result
    return result


async def test_claude_gets_the_same_card_control_and_rules(claude, tmp_path, monkeypatch):
    # approve() asserts the direct-control card's own scope text.
    result = await grant(claude, tmp_path, monkeypatch)
    permit = claude.surface.active()
    assert permit.call.direct and not permit.paused and not access.is_granted(SID)
    assert permit.call.feed is None and permit.call.task.recorder is None  # nothing could read live frames

    # The rules and schemas are the ones the native projection sends.
    assert pc_surface.RULE in result["text"] and pc_surface.BATCH_HELP in result["text"]
    native = pc_surface.DesktopSurface(SID, SimpleNamespace(
        registry=claude.loop.registry, _tool_wired=lambda name: True))
    schemas = {t["name"]: t for t in native.schemas()}
    assert set(schemas) == {DESKTOP + name for name in pc_surface.TOOLS}
    assert all(CLI + name in result["text"] for name in schemas)
    for name in ("computer_batch", "zoom"):
        schema = schemas[DESKTOP + name]["input_schema"]
        assert json.dumps(schema, separators=(",", ":")) in result["text"]
    assert native.brief() is None  # an engine that projects them needs no copy

    result = await claude.call(DESKTOP + "computer_batch", {
        "app": "Notepad", "actions": [{"action": "key", "text": "a"}]}, tid="two")
    assert not result["is_error"], result
    assert result["images"]  # each action brings the view back


@pytest.mark.parametrize("name", ["Bash", "Read", "Agent", "mcp__other__tool", "Probe",
                                  DESKTOP + "left_click", DESKTOP + "request_access"])
async def test_other_tools_are_refused_until_the_turn_ends(claude, tmp_path, monkeypatch, name):
    assert claude.surface.cli_refusal(name, bridged=False, agent_id=None) is None
    await grant(claude, tmp_path, monkeypatch)
    for stopped in (False, True):
        if stopped:  # a revoked grant must not fall back to other tools
            abort.stop_active()
        args = ARGS if name.endswith("request_access") else {}
        result = await claude.call(name, args, tid=f"later-{stopped}")
        assert result["is_error"] and not claude.ran
        assert ("paused or ended" if stopped else "computer_batch") in result["text"]
    assert not access.is_granted(SID)


async def test_tool_schemas_can_still_be_loaded(claude, tmp_path, monkeypatch):
    await grant(claude, tmp_path, monkeypatch)
    assert (await claude.call("ToolSearch", {"query": "select:x"}))["by"] == "cli"


def message(name, at):
    """A queued row as the app admits it: the host stamps when it was sent."""
    return {"source": "user", "id": name, "prompt": "Use red",
            "payload": {"person_entered": True, "owner_message_at": at}}


async def test_takeover_pauses_until_a_typed_correction(claude, tmp_path, monkeypatch):
    await grant(claude, tmp_path, monkeypatch)
    permit = claude.surface.active()
    now = time.time()
    permit.call.takeover(permit.revision, now)
    permit.call.touched = now + 9  # the hand that sent the message goes back to the mouse
    batch = {"app": "Notepad", "actions": []}
    assert (await claude.call(DESKTOP + "computer_batch", batch, tid="two"))["is_error"]
    # Sent from the phone while Claude was thinking, then the owner clicked here.
    talk_control.delivered(claude.chat.runtime, "early", row=message("early", now - 1))
    assert permit.paused and talk_control.taken_over(SID)
    assert "Paused" in talk_control.overlay_state()["response"]
    result = await claude.call(DESKTOP + "computer_batch", batch, tid="early")
    assert result["is_error"] and "The user took over" in result["text"]
    talk_control.delivered(claude.chat.runtime, "fix", row=message("fix", now + 1))
    result = await claude.call(DESKTOP + "computer_batch", batch, tid="three")
    assert not result["is_error"], result


async def test_the_hand_that_approved_is_not_a_takeover(claude, tmp_path, monkeypatch):
    """The owner clicks Approve, then lets go of the mouse. That must not end control."""
    held = []
    monkeypatch.setattr(safety, "_cursor", lambda: (100, 100))
    monkeypatch.setattr(safety, "physical_held", lambda: bool(held))
    monkeypatch.setattr(safety, "_HANDOFF_QUIET_S", .2)
    monkeypatch.setattr(safety, "_HANDOFF_WAIT_S", .1)
    await grant(claude, tmp_path, monkeypatch)
    permit = claude.surface.active()
    watcher = permit.call.task.watcher
    monkeypatch.setattr(safety, "_watch", watcher)

    def push():
        watcher.pointer(0x200, SimpleNamespace(flags=0, pt=SimpleNamespace(x=160, y=100)))

    batch = {"app": "Notepad", "actions": []}
    push()
    await asyncio.sleep(0)
    busy = await claude.call(DESKTOP + "computer_batch", batch, tid="busy")
    assert busy["is_error"] and "USER_BUSY" in busy["text"] and "approval still holds" in busy["text"]
    assert not permit.paused

    monkeypatch.setattr(safety, "_HANDOFF_WAIT_S", .4)
    held.append("a drag, resting with the button down")
    busy = await claude.call(DESKTOP + "computer_batch", batch, tid="drag")
    assert busy["is_error"] and "USER_BUSY" in busy["text"]
    held.clear()

    monkeypatch.setattr(safety, "_HANDOFF_WAIT_S", 5)
    push()
    result = await claude.call(DESKTOP + "computer_batch", batch, tid="two")  # waits for the hand
    assert not result["is_error"], result

    push()  # now it is the owner taking over
    await asyncio.sleep(0)
    assert permit.paused and talk_control.taken_over(SID)
    for name in ("computer_batch", "screenshot"):
        result = await claude.call(DESKTOP + name, batch, tid=name)
        assert result["is_error"] and "The user took over" in result["text"]
    result = await claude.call("Bash", {}, tid="shell")
    assert result["is_error"] and "The user took over" in result["text"]

    for revision in (1, 2):  # a noise in a call pauses and resumes, but answers nothing
        permit.call.pause()
        assert talk_control.taken_over(SID)  # also while the noise is still being judged
        permit.call.continue_work(revision)
        assert permit.paused and talk_control.taken_over(SID)

    async def say(turn, *, then=lambda: None):
        await asyncio.sleep(.02)  # one tick of the Windows clock
        permit.call.pause()
        permit.call.submitted(turn, permit.call.revision, (time.time(), False))
        await asyncio.sleep(.02)
        then()
        await asyncio.sleep(0)
        talk_control.delivered(claude.chat.runtime, turn)

    await say("spoken")
    assert not permit.paused and not talk_control.taken_over(SID)

    async def act(tid):  # the first action after an answer ends the handoff
        result = await claude.call(DESKTOP + "computer_batch", batch, tid=tid)
        assert not result["is_error"], result

    await act("resumed")
    push()
    await asyncio.sleep(0)
    assert permit.paused and talk_control.taken_over(SID)

    for turn, expected in (("a", True), ("b", True), ("c", False)):  # the owner's input after an instruction outlives that instruction
        await say(turn, then=push if expected else lambda: None)
        assert permit.paused is expected and talk_control.taken_over(SID) is expected

    await act("queued")
    push()
    await asyncio.sleep(0)
    assert permit.paused
    await say("noise", then=lambda: watcher.pointer(  # the sensor's, right after the push
        0x200, SimpleNamespace(flags=0, pt=SimpleNamespace(x=101, y=100))))
    assert not permit.paused
    await act("noise")
    permit.call.pause()  # a push while a sound is still being judged
    push()
    await asyncio.sleep(0)
    permit.call.continue_work(permit.call.revision)
    assert permit.paused and talk_control.taken_over(SID)
    permit.call.submitted("undated", permit.call.revision)  # nobody knows when this was said
    talk_control.delivered(claude.chat.runtime, "undated")
    assert permit.paused and talk_control.taken_over(SID)
    await say("next")
    assert not permit.paused

    await act("next")
    permit.guide({"question": "Which document?"})
    push()  # reaching for the chat to answer
    await asyncio.sleep(0)
    assert permit.paused and talk_control.overlay_state()["response"] == "Which document?"
    await say("late", then=push)  # taken over, then an instruction, then the mouse again before it is delivered
    assert permit.paused and talk_control.taken_over(SID)

    talk_control.delivered(claude.chat.runtime, "go", row=message("go", time.time() + 1))
    push()  # the hand that sent the message
    await asyncio.sleep(0)
    result = await claude.call(DESKTOP + "computer_batch", batch, tid="again")
    assert not result["is_error"] and not talk_control.taken_over(SID), result

    push()
    await asyncio.sleep(0)
    permit.call.pause()  # the turn may end while a sound is still being judged
    permit.call.close()
    assert abort.stop_reason(SID) == "takeover" and abort.user_caused("takeover")


@pytest.mark.parametrize("then", ["nothing", "a cough", "a late report of the same speech"])
async def test_words_spoken_before_a_takeover_do_not_end_it(claude, tmp_path, monkeypatch, then):
    """The transcript of a call arrives after the speech, and after a push of the mouse."""
    from tests.test_talk_voice import stream

    await grant(claude, tmp_path, monkeypatch)
    permit = claude.surface.active()
    lease = permit.call
    voice = stream()
    voice.lease = lease

    def speak():
        voice.count_mic(b"\x01\x00" * 50)
        voice.count_mic(bytes(100))

    async def submit(sid, text, *, lease, given, **kwargs):
        turn = f"spoken-{lease.revision}"
        lease.submitted(turn, lease.revision, given)
        talk_control.delivered(claude.chat.runtime, turn)
        return ""

    monkeypatch.setattr(voice_stream, "delegate_to_selected_model", submit)
    voice.settle_speech = AsyncMock()

    async def hand_over(*words):
        for text in words:
            await voice.caption("user", text)
        voice.settling = ["handoff"]
        await voice.dispatch_when_settled()

    speak()
    await asyncio.sleep(.02)  # one tick of the Windows clock
    lease.takeover(lease.revision)
    await asyncio.sleep(.02)
    if then == "a cough":
        speak()
    elif then != "nothing":  # Grok's own voice detection reports the onset again
        voice._control_pause(noise=True)
    await hand_over("Use the other", " folder.")
    assert permit.paused and talk_control.taken_over(SID)
    speak()
    await hand_over("Go on", " with that.")
    assert not permit.paused and not talk_control.taken_over(SID)

    voice.revoke_control()


async def test_a_later_turn_gets_its_own_grant(claude, tmp_path, monkeypatch):
    """The bridge starts in one turn and serves the next ones too."""
    chat = claude.chat
    chat.runtime = session_runtime.SessionRuntime({"session_id": SID, "id": "later"})
    monkeypatch.setattr(chat.runtime, "_live_adapter", lambda: SimpleNamespace(_engine=claude.loop))
    monkeypatch.setitem(session_runtime._live_runtimes, SID, chat.runtime)
    token = talk_control.bind(chat.runtime)
    try:
        await grant(claude, tmp_path, monkeypatch)
        batch = {"app": "Notepad", "actions": []}
        result = await claude.call(DESKTOP + "computer_batch", batch, tid="two")
        assert not result["is_error"], result
    finally:
        talk_control.unbind(token)
    assert (await claude.call(DESKTOP + "computer_batch", batch, tid="three"))["is_error"]
    assert not access.is_granted(SID) and not activity.active_sessions()


async def test_a_subagent_never_controls_the_desktop(claude, tmp_path, monkeypatch):
    await approve(claude.chat, tmp_path, monkeypatch)
    result = await claude.call(DESKTOP + "request_access", ARGS, agent="helper")
    assert result["is_error"] and claude.surface.active() is None and not access.is_granted(SID)


async def test_a_subagent_is_refused_during_the_main_chats_control(claude, tmp_path, monkeypatch):
    await grant(claude, tmp_path, monkeypatch)
    for name in ("Bash", DESKTOP + "computer_batch"):
        result = await claude.call(name, {"actions": []}, tid="helper", agent="helper")
        assert result["is_error"] and "main chat" in result["text"]


async def test_the_yes_belongs_to_one_call(claude, tmp_path, monkeypatch):
    """Equal arguments are not the same request."""
    await approve(claude.chat, tmp_path, monkeypatch)
    result = await claude.call(DESKTOP + "request_access", ARGS, tid="other")
    assert result["is_error"] and "not approve" in result["text"]
    assert claude.surface.active() is None and not access.is_granted(SID)


@pytest.mark.parametrize("args,agent", [(ARGS, None), ({**ARGS, "apps": ["Paint"]}, None), (ARGS, "helper")])
async def test_a_direct_yes_never_joins_another_requests_grant(claude, tmp_path, monkeypatch, args, agent):
    """Request B gets its own ordinary grant before approved call A runs."""
    await approve(claude.chat, tmp_path, monkeypatch)

    async def prompt(**kwargs):
        return SimpleNamespace(behavior="allow")

    await chat_control.ask(prompt, first_use=True, session_id=SID, request_id="b",
                           tool_input={"apps": ["Calculator"], "clipboardRead": True})
    assert not chat_control.was_direct(SID, "b")
    access.grant(SID, ["Calculator"], clipboard_read=True)
    result = await claude.call(DESKTOP + "request_access", args, agent=agent)
    assert access.info(SID)["apps"] == ["Calculator"]
    allowed = args is ARGS and agent is None
    assert result["is_error"] is not allowed and bool(claude.surface.active()) is allowed


@pytest.mark.parametrize("call", ["voice", "delegated"])
async def test_voice_work_keeps_the_ordinary_card(claude, monkeypatch, call):
    asked = []

    async def prompt(**kwargs):
        asked.append(kwargs.get("title"))

    if call == "voice":
        monkeypatch.setitem(voice_stream.calls, SID, SimpleNamespace(
            lease=None, connected=True, local_desktop_owner=True))
    else:
        claude.chat.runtime.turn["payload"] = {"voice_delegation": True}
    await chat_control.ask(prompt, first_use=True, session_id=SID, request_id="r", tool_input=ARGS)
    assert asked == [None]


async def test_no_direct_card_when_the_cli_does_not_ask_first(claude, monkeypatch):
    """Without its PreToolUse hook the CLI's own shell would stay open."""
    asked = []

    async def prompt(**kwargs):
        asked.append(kwargs.get("title"))

    claude.loop.cli_hooks_registered = False
    await chat_control.ask(prompt, first_use=True, session_id=SID, request_id="r", tool_input=ARGS)
    claude.loop.cli_hooks_registered = True
    await chat_control.ask(prompt, first_use=True, session_id=SID, request_id="r", tool_input=ARGS)
    assert asked == [None, chat_control.SCOPE]


async def test_compaction_puts_the_rules_back_only_during_control(claude, tmp_path, monkeypatch):
    adapter = HarnessAdapter()
    adapter._engine = claude.loop
    assert adapter._direct_control_note() is None
    await grant(claude, tmp_path, monkeypatch)
    assert pc_surface.RULE in adapter._direct_control_note()
