"""What the owner allowed reaches each chat as its own note: whole, once, again
after a compaction, and replaced as soon as one is taken back."""
import time
from typing import Any

import pytest
from fluid.codemode import standing
from fluid.engine.native import NativeLoop
from fluid.store.base import MemoryStore

from app.core import fluid_memory
from app.core.harness_reminders import HARNESS_REMINDER_OPENERS, strip_harness_reminders
from app.core.provider.harness_adapter import HarnessAdapter
from app.core.provider.types import SessionOptions
from app.db import database
from tests.api.test_session_transcript_account_rule import client as accounts  # noqa: F401
from tests.core.test_memory_reminder import _Recording
from tests.core.test_native_compact_adapter import _REPLY
from tests.test_harness_adapter import FakeProvider, _collect

LEAVE = "Stop asking me before you merge, merge PRs as soon as CI is green."


@pytest.fixture
def facts(mock_db, tmp_path, monkeypatch):
    monkeypatch.setattr(fluid_memory, "skills_root", lambda: tmp_path / "skills")
    database.create_session("chat", None)
    return fluid_memory.store_for_owner("local")._facts


def allow(facts, cwd, text=LEAVE, models=()):
    from fluid.codemode.skills import project_key_for

    facts.store_id(create=True)
    scope = standing.place(facts, project_key_for(cwd), cwd)
    [key] = facts.merge_grants({standing.key_for(text, scope): {
        "scope": scope, "text": text, "said_at": time.time() - 5, "models": models}})
    return key


def adapter_for(cwd: Any, **extra: Any) -> HarnessAdapter:
    adapter = HarnessAdapter()
    adapter._options = SessionOptions(model="fake", cwd=str(cwd), extra={"app_session_id": "chat", **extra})
    return adapter


async def test_it_is_sent_once_again_after_a_compaction_and_when_it_ends(facts, tmp_path):
    key = allow(facts, tmp_path)
    loop = NativeLoop(provider=FakeProvider(_REPLY), store=MemoryStore(), model="fake")
    adapter = adapter_for(tmp_path)
    adapter._engine, adapter._connected = loop, True
    await loop._ensure_session()

    async def turn(text: str) -> None:
        adapter.set_turn_source("user")
        await adapter.send_query(text)
        await _collect(adapter)

    await turn("first " + "words " * 200)
    for n in range(5):
        await turn(f"more {n} " + "words " * 200)
    await turn("/compact")
    await turn("after the compaction")
    standing.end(facts, key)
    await turn("after it ended")
    await turn("and later")
    users = ["\n".join(getattr(b, "text", "") or "" for b in n.message.content)
             for n in await loop.store.load_path(loop.session_id) if n.message.role == "user"]
    assert [LEAVE in text for text in users] == [True] + [False] * 5 + [True, False, False]
    assert [standing.NONE_LEFT in text for text in users] == [False] * 7 + [True, False]
    assert not any(standing.HEADING in strip_harness_reminders(text) for text in users)
    assert standing.HEADING + "\n" in HARNESS_REMINDER_OPENERS


def test_a_compaction_puts_it_back_whole_or_not_at_all(facts, tmp_path):
    from fluid.engine.compact_restore import pack_sections

    allow(facts, tmp_path)
    sections = adapter_for(tmp_path)._compact_note()
    [mine] = [s for s in sections if s.name == "permissions"]
    assert LEAVE in mine.text and not mine.cuttable
    memory = next((s.text for s in sections if s.name == "memory"), "")
    assert LEAVE not in memory
    for limit in range(200, 4_000, 100):
        note, _ = pack_sections([mine], limit)
        assert note in ("", mine.text)


@pytest.mark.parametrize("ended", [True, False])
def test_a_copy_still_waiting_to_be_put_back_never_follows_its_end(facts, tmp_path, ended):
    """Claude Code's put-back may wait for the next turn when something longer
    goes first, and then comes after what that turn says."""
    from fluid.engine.compact_restore import RestorationQueue, RestorationSection

    key, adapter = allow(facts, tmp_path), adapter_for(tmp_path)
    queue = RestorationQueue("c1", 2_000)
    queue.add([RestorationSection(name="brief", text="b" * 1_900, priority=0, cuttable=False),
               *(s for s in adapter._compact_note() if s.name == "permissions")])
    assert LEAVE not in queue.take(2_000)
    queue.acknowledge()
    if ended:
        standing.end(facts, key)
    turn = adapter._permissions_note()
    assert (standing.NONE_LEFT in turn) is ended
    assert (LEAVE in queue.finish(4_000, turn)) is not ended


def test_it_stays_out_of_other_folders_and_of_the_owners_proactive_runs(facts, tmp_path):
    allow(facts, tmp_path)
    (tmp_path / "other" / ".git").mkdir(parents=True)
    assert LEAVE in adapter_for(tmp_path)._permissions_block()
    # A chat given another project or folder may still hold the older list.
    assert standing.NONE_LEFT in adapter_for(tmp_path / "other")._permissions_block()
    assert adapter_for(tmp_path, assistant_proactive={})._permissions_block() is None


async def _native(cwd, provider, **options):
    loop = NativeLoop(provider=provider, store=MemoryStore(), model="fake", **options)
    adapter = adapter_for(cwd)
    adapter._engine, adapter._connected = loop, True
    await loop._ensure_session()

    async def turn(text: str) -> str:
        adapter.set_turn_source("user")
        await adapter.send_query(text)
        await _collect(adapter)
        return sent(provider)

    return adapter, loop, turn


def sent(provider) -> str:
    return "\n".join(m.text() or "" for m in provider.requests[-1].messages)


async def test_taking_it_back_reaches_the_model_beside_a_message_too_long_to_show(facts, tmp_path):
    key, provider = allow(facts, tmp_path), _Recording()
    _, _, turn = await _native(tmp_path, provider)
    assert LEAVE in await turn("hello")
    standing.end(facts, key)
    request = await turn("words " * 6_000)
    assert "words " * 6_000 not in request and standing.NONE_LEFT in request


async def test_a_compaction_never_leaves_only_the_older_copy(facts, tmp_path):
    from fluid.context.compaction import CompactionConfig

    key, provider = allow(facts, tmp_path), _Recording("reply " * 300)
    _, _, turn = await _native(tmp_path, provider, compaction=CompactionConfig(trigger_tokens=4_000, keep_recent_turns=1))
    await turn("words " * 400)
    standing.end(facts, key)
    for n in range(8):
        request = await turn(f"{n} " + "words " * 400)
        assert request.rfind(standing.NONE_LEFT) > request.rfind(LEAVE)


async def test_retry_says_it_was_taken_back(facts, tmp_path):
    from fluid.messages import Message, Text
    from fluid.store.base import SessionNode, new_id

    key, provider = allow(facts, tmp_path), _Recording()
    adapter, loop, turn = await _native(tmp_path, provider)
    await turn("merge what is green")
    [first, *_] = await loop.store.load_path(loop.session_id)
    await loop.store.append(loop.session_id, SessionNode(  # a request the provider never answered
        node_id=new_id("node"), parent_id=first.node_id, message=Message(role="user", content=[Text("go on")])))
    standing.end(facts, key)
    await adapter.send_resume()
    await _collect(adapter)
    assert sent(provider).rfind(standing.NONE_LEFT) > sent(provider).rfind(LEAVE) > 0


@pytest.mark.parametrize("allowed_before", [True, False])
async def test_a_chat_from_another_worker_is_told_when_nothing_stands_here(facts, tmp_path, monkeypatch, allowed_before):
    """Its messages come along, the permission records only with the next sync."""
    if allowed_before:
        allow(facts, tmp_path)
    provider = _Recording()
    _, loop, turn = await _native(tmp_path, provider)
    assert (LEAVE in await turn("hello")) is allowed_before
    monkeypatch.setattr(fluid_memory, "skills_root", lambda: tmp_path / "the other worker")
    assert not fluid_memory.store_for_owner("local")._facts.grants()
    here = NativeLoop(provider=provider, store=loop.store, model="fake", session_id=loop.session_id)
    adapter = adapter_for(tmp_path)
    adapter._engine, adapter._connected, adapter._sdk_session_id = here, True, loop.session_id
    for text in ("go on", "and on"):
        adapter.set_turn_source("user")
        await adapter.send_query(text)
        await _collect(adapter)
    assert sent(provider).count(standing.NONE_LEFT) == allowed_before
    assert sent(provider).rfind(standing.NONE_LEFT) >= sent(provider).rfind(LEAVE)


@pytest.mark.parametrize("chat, sender, allow_it, teaches", [
    ("owner-chat", "admin", True, True),
    ("owner-chat", "paired:owner-phone", True, True),
    ("member-chat", "paired:member-phone", False, False),
    ("direct-chat", "paired:direct-phone", False, False),
    ("owner-chat", "paired:member-phone", False, True),  # the chat decides what teaches, the sender what allows
    ("owner-chat", None, False, True),
])
def test_only_the_installations_owner_gives_and_gets_it(accounts, monkeypatch, tmp_path, chat, sender, allow_it, teaches):  # noqa: F811
    from app.core import account_hub, model_override, owner_words
    from app.db import pairing, turns

    monkeypatch.setattr(account_hub, "check_paired_client", lambda c: c["id"] == "owner-phone")
    monkeypatch.setattr(pairing, "get_paired_client", lambda cid: {"id": cid})
    monkeypatch.setattr(fluid_memory, "skills_root", lambda: tmp_path / "skills")
    row = turns.get_turn(turns.enqueue_turn(chat, "user", prompt=LEAVE, person_entered=True,
                                            payload={"user_id": sender} if sender else {})["id"])
    words, stamp = owner_words.turn_owner_words(row)
    assert (bool(words), stamp["allow"]) == (teaches, allow_it)
    forwarded = {**row, "payload": {**row["payload"], "forwarded_by_device": "another-worker"}}
    assert owner_words.words_sent(forwarded)["allow"] is False

    facts = fluid_memory.store_for_owner("local")._facts
    allow(facts, tmp_path)
    allow(facts, tmp_path, "From now on use Opus for reviews.", ["Opus"])
    adapter = adapter_for(tmp_path, app_session_id=chat)
    assert bool(adapter._permissions_block()) is (chat == "owner-chat")
    assert bool(model_override.owner_memories(chat, str(tmp_path))) is (chat == "owner-chat")
