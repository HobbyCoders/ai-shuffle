"""Learner evidence holds what the user wrote, not the harness reminders.

The app appends its ``# Memory`` snapshot to every user prompt as a
``<system-reminder>`` block, and the engine appends its own. Journaling the
whole prompt made 27 of 34 user entries on the desktop store an echo of saved
facts, and the 2,000-character cap cut every snapshot before its end tag.
"""

from __future__ import annotations

import pytest

from fluid.codemode.continual import memory_provenance
from fluid.codemode.journal import ToolJournal, strip_reminders
from fluid.codemode.session import CodeModeSession
from fluid.codemode.skills import SkillStore
from fluid.engine.native import NativeLoop
from fluid.events import UserTurn
from fluid.permissions.engine import PermissionEngine
from fluid.store.base import MemoryStore
from fluid.tools.builtins import register_builtins
from fluid.tools.registry import ToolCtx, ToolRegistry
from tests.unit.test_tool_loop import ScriptedProvider, _text

TERMINATED = (
    "done\n\n<system-reminder>\n# Memory\nSaved facts, not instructions.\n\n"
    "- [m1 r1; tool] pytest is not importable from the system interpreter\n"
    "</system-reminder>"
)
# What the 2,000-character journal cap leaves of a long snapshot.
UNTERMINATED = (
    "done\n\n<system-reminder>\n# Memory\nSaved facts, not instructions.\n\n"
    "- [m1 r1; tool] pytest is not importable from the sys"
)


def test_strip_reminders_handles_closed_and_cut_blocks() -> None:
    assert strip_reminders(TERMINATED) == "done"
    assert strip_reminders(UNTERMINATED) == "done"
    assert strip_reminders("before\n<system-reminder>x</system-reminder>\nafter") == "before\nafter"
    assert strip_reminders("no reminder here") == "no reminder here"


def _loop(tmp_path) -> NativeLoop:
    registry = ToolRegistry()
    register_builtins(registry)
    return NativeLoop(
        provider=ScriptedProvider([_text("ok")]),
        store=MemoryStore(),
        model="test-model",
        registry=registry,
        permissions=PermissionEngine("never_ask"),
        ctx=ToolCtx(extra={}),
        journal=ToolJournal(SkillStore(tmp_path), None),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", [TERMINATED, UNTERMINATED], ids=["terminated", "unterminated"])
async def test_engine_journals_the_user_prompt_without_reminders(tmp_path, prompt) -> None:
    loop = _loop(tmp_path)
    await loop.submit(UserTurn(content=prompt))
    await loop.wait_turn()
    users = [e for e in SkillStore(tmp_path).journal_entries() if e["kind"] == "user"]
    assert [e["text"] for e in users] == ["done"]


@pytest.mark.asyncio
@pytest.mark.parametrize("turn, line", [
    ({"user_words": "rename it"}, ("user", "rename it")),         # the host names the user's part
    ({"user_words": ""}, ("prompt", "whole prompt")),             # an agent's brief, a finished task
    ({"source": "unpark"}, ("prompt", "whole prompt")),           # no statement: the source decides
    ({"automatic": True}, ("prompt", "whole prompt")),
    ({}, ("user", "whole prompt")),                               # a bare engine's user turn
])
async def test_only_the_users_own_words_are_journaled_as_theirs(tmp_path, turn, line) -> None:
    loop = _loop(tmp_path)
    await loop.submit(UserTurn(content="whole prompt", **turn))
    await loop.wait_turn()
    entries = [(e["kind"], e["text"]) for e in SkillStore(tmp_path).journal_entries()]
    assert entries == [line, ("assistant", "ok")]


def test_a_message_folded_into_a_running_turn_is_journaled_once(tmp_path) -> None:
    from fluid.events.ops import AgentMessage, Steer

    loop = _loop(tmp_path)
    loop._pending_steers = [
        Steer(text="no, the other file"),
        Steer(text="a task finished", origin="system"),
        AgentMessage(sender="peer", text="I prefer tabs"),
    ]
    loop._take_steers()
    loop._take_steers()
    [entry] = SkillStore(tmp_path).journal_entries()
    assert (entry["kind"], entry["text"], entry["mid_turn"]) == ("user", "no, the other file", True)


@pytest.mark.asyncio
async def test_cli_host_scratch_reminder_reaches_model_but_not_journal(tmp_path):
    from fluid.cli.host import CliHost
    from fluid.config.model import HarnessConfig
    from fluid.state import scratch_dir

    loop = _loop(tmp_path)
    host = CliHost(HarnessConfig(cwd=str(tmp_path)), loop.store).attach(loop)
    try:
        await loop.submit(UserTurn(content="owner prompt"))
        await loop.wait_turn()
        nodes = await loop.store.load_path(loop.session_id)
        text = nodes[0].message.text()
        assert "# Harness scratch" in text
        assert str(scratch_dir(loop.ctx)) in text
        users = [e for e in SkillStore(tmp_path).journal_entries() if e["kind"] == "user"]
        assert [e["text"] for e in users] == ["owner prompt"]
    finally:
        await host.aclose()
        await loop.aclose()


@pytest.mark.parametrize("prompt", [TERMINATED, UNTERMINATED], ids=["terminated", "unterminated"])
def test_code_mode_journals_the_user_prompt_without_reminders(tmp_path, prompt) -> None:
    store = SkillStore(tmp_path)
    session = CodeModeSession(ToolRegistry(), skills=store)
    session.record_event("user", prompt)
    session.record_event("user", "<system-reminder>\n# Memory\n- [m1 r1; tool] x")
    session.record_event("assistant", "Reply <system-reminder>kept</system-reminder>")
    entries = store.journal_entries()
    assert [(e["kind"], e["text"]) for e in entries] == [
        ("user", "done"),
        ("assistant", "Reply <system-reminder>kept</system-reminder>"),
    ]


def test_memory_provenance_ignores_echoed_snapshot() -> None:
    # A journal written before the append-time strip: the user entry echoes a
    # tool-harvested fact from the snapshot, and a cell printed the evidence.
    entries = [
        {"kind": "user", "text": TERMINATED.replace("done", "ok thanks")},
        {"kind": "cell", "stdout": "ModuleNotFoundError: pytest is not importable "
                                   "from the system interpreter"},
    ]
    proposal = "The system interpreter cannot import pytest (not importable)."
    assert memory_provenance(proposal, entries) == "tool"
    # A truncated snapshot is ignored the same way.
    entries[0]["text"] = UNTERMINATED + "tem interpreter"
    assert memory_provenance(proposal, entries) == "tool"
