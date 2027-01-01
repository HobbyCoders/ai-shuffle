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
from tests.core.test_native_compact_adapter import _REPLY
from tests.test_harness_adapter import FakeProvider, _collect

LEAVE = "Stop asking me before you merge, merge PRs as soon as CI is green."


@pytest.fixture
def facts(mock_db, tmp_path, monkeypatch):
    monkeypatch.setattr(fluid_memory, "skills_root", lambda: tmp_path / "skills")
    database.create_session("chat", None)
    return fluid_memory.store_for_owner("local")._facts


def allow(facts, cwd):
    from fluid.codemode.skills import project_key_for

    said = {"kind": "user", "by": "owner", "text": LEAVE, "ts": time.time() - 5}
    [change] = standing.apply_output(facts, '<permission quote="Stop asking me"/>', [said], project_key_for(cwd), [])
    return change.removeprefix("permission:")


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
    standing.end(facts, key, time.time())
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


def test_it_stays_out_of_other_folders_and_of_the_owners_proactive_runs(facts, tmp_path):
    allow(facts, tmp_path)
    (tmp_path / "other" / ".git").mkdir(parents=True)
    assert adapter_for(tmp_path)._permissions_block()
    assert adapter_for(tmp_path / "other")._permissions_block() is None
    assert adapter_for(tmp_path, assistant_proactive={})._permissions_block() is None
