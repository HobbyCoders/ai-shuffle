"""In an API key's chat, a message between agents joins a running turn only when both
go on with requests of the same side. It goes through the real SendMessage tool and
Fluid's own engine."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import app.core.query_engine  # noqa: F401 — the app's import order
from app.core import agent_messaging, api_user_scope, session_runtime, turn_scheduler
from app.core.task_registry import task_registry
from app.db import database, turns
from fluid.engine.native import NativeLoop
from fluid.providers.base import ProviderCaps
from fluid.store.base import MemoryStore
from fluid.tools.registry import ToolCtx, ToolOutcome
from tests.core.test_api_key_lifetime import BY_KEY, OWNER, _chat, _ran
from tests.core.test_api_key_lifetime import _clean_state as _clean_state
from tests.core.test_api_key_lifetime import kicks as kicks
from tests.core.test_api_key_owner_settings import _fresh as _fresh
from tests.core.test_api_key_owner_settings import _other
from tests.core.test_send_steering import _live_runtime
from tests.core.test_voice_bridge import _stop_bridges as _stop_bridges
from tests.core.test_voice_bridge import fake_sockets as fake_sockets
from tests.core.test_voice_call_access_end import KEY_ID, SID
from tests.core.test_voice_call_access_end import env as env

pytestmark = pytest.mark.asyncio
WORDS = "Use the other branch"


def _goes_on(asked):
    return {"api_user_id": KEY_ID, **({"owner_asked": True} if asked is OWNER else {})}


def _worker_row(asked):
    database.create_session("worker-1", "helper", api_user_id=KEY_ID, parent_session_id=SID, is_worker=True,
                            owner_worker=asked is OWNER)


@pytest.fixture
async def engine():
    """A native engine with a turn running, and what its model has read."""
    loop = NativeLoop(provider=SimpleNamespace(name="none", caps=ProviderCaps()), store=MemoryStore(), model="m")
    await loop._ensure_session()
    loop._turn_task = asyncio.create_task(asyncio.sleep(60))

    async def read():
        return (await loop._finish_tool(loop.session_id, "t", "Read", "tu", ToolOutcome(text="body"))).text
    adapter = SimpleNamespace(provider_kind="native", engine=loop, steer=AsyncMock(), steer_peer=AsyncMock())
    state = SimpleNamespace(adapter=adapter, callback_refs={}, is_connected=True)
    pool = SimpleNamespace(get=lambda sid: state, peek=lambda sid: state, note_wake_pending=lambda sid: None)
    with patch("app.core.session_pool.get_session_pool", return_value=pool):
        yield SimpleNamespace(read=read, adapter=adapter)
    loop._turn_task.cancel()


@pytest.mark.parametrize("sender", [BY_KEY, OWNER], ids=["key-sends", "owner-sends"])
@pytest.mark.parametrize("same", [False, True], ids=["other-side", "same-side"])
@pytest.mark.parametrize("way", ["chat-to-worker", "worker-to-chat"])
@pytest.mark.parametrize("state", ["running", "parked", "queued"])
@pytest.mark.parametrize("deleted", [False, True], ids=["key-on", "key-deleted"])
async def test_a_message_joins_only_a_turn_of_its_own_side(env, kicks, engine, sender, same, way, state, deleted):
    _chat(mode=None)
    receiver = sender if same else _other(sender)
    to_worker = way == "chat-to-worker"
    chat_for, worker_for = (sender, receiver) if to_worker else (receiver, sender)
    # A worker of the owner's takes nothing of the key's; one of the key's takes the owner's as the key's work.
    refused = to_worker and sender is BY_KEY and (worker_for is OWNER or deleted)
    joins = same or (to_worker and not refused)
    target, source = ("worker-1", SID) if to_worker else (SID, "worker-1")
    task_registry.start_task(SID, "worker-1", "agent", "Look", agent="Helper", tool_use_id="use-1",
                             owner_asked=worker_for is OWNER)
    _worker_row(worker_for)
    waits = state == "queued"
    chat_turn = _ran(SID, payload=chat_for, state="running") if to_worker or not waits else None
    worker_turn = (_ran("worker-1", payload=_goes_on(worker_for), source="provider_agent", state="running")
                   if not (to_worker and waits) else None)
    live = worker_turn if to_worker else chat_turn
    if waits:
        turns.enqueue_turn(target, "provider_agent" if to_worker else "user", prompt="waits", profile_id="helper",
                           payload=_goes_on(receiver) if to_worker else dict(receiver))
    elif state == "parked":
        assert turns.park_turn(live["id"])
    else:
        _live_runtime(target, live)
    if deleted:
        await env.change("delete")

    sent = await agent_messaging.make_message(lambda: source)(
        {"to": "worker-1" if to_worker else "main", "message": WORDS, "kind": "alert"}, ToolCtx())

    queued = [turn for turn in turns.get_queued_turns(target) if WORDS in (turn["prompt"] or "")]
    if refused:
        assert sent.is_error and not queued and WORDS not in await engine.read()
        assert ("only the owner" if worker_for is OWNER else "API key") in sent.text, sent.text
        return
    assert not sent.is_error, sent.text
    joined = joins and state == "running"
    assert sent.text.startswith("Delivered" if joined else "Queued"), sent.text
    assert (WORDS in await engine.read()) == joined
    engine.adapter.steer_peer.assert_not_awaited()
    assert [api_user_scope.owner_asked(turn["payload"], turn["source"]) for turn in queued] == (
        [] if joined else [(worker_for if to_worker else sender) is OWNER])
    assert not any(api_user_scope.start_refused(turn) for turn in queued)


@pytest.mark.parametrize("sender", [BY_KEY, OWNER], ids=["key-sends", "owner-sends"])
async def test_a_turn_that_started_meanwhile_is_not_joined(env, kicks, engine, monkeypatch, sender):
    """The one asked about was the sender's side's; the next one is not."""
    _chat(mode=None)
    task_registry.start_task(SID, "worker-1", "agent", "Look", agent="Helper", tool_use_id="use-1",
                             owner_asked=sender is OWNER)
    _worker_row(sender)
    _ran("worker-1", payload=_goes_on(sender), source="provider_agent", state="running")
    first = _ran(SID, payload=sender, state="running")
    _live_runtime(SID, first)
    real = session_runtime.joins_live_turn

    def then_another(*args):
        joins = real(*args)
        turns.settle_turn(first["id"], "completed")
        _live_runtime(SID, _ran(SID, payload=_other(sender), state="running"))
        return joins

    monkeypatch.setattr(session_runtime, "joins_live_turn", then_another)
    assert (await agent_messaging.deliver_message(SID, "worker-1", WORDS))[0] == agent_messaging.QUEUED
    assert WORDS not in await engine.read()


async def test_a_message_in_the_owners_own_chat_joins_its_running_turn(kicks, engine):
    database.create_profile("caller", "caller", None, {})
    database.create_session("own", "caller", is_active=True, mode="chat")
    database.create_session("worker-2", "caller", parent_session_id="own", is_worker=True)
    _ran("own", payload=OWNER, state="running")
    _live_runtime("worker-2", _ran("worker-2", payload={}, source="provider_agent", state="running"))
    assert await agent_messaging.deliver_message("worker-2", "own", WORDS) == (agent_messaging.DELIVERED, None)
    assert WORDS in await engine.read()


async def test_a_held_message_has_no_id_lines_in_its_text():
    """So a worker from before lengths, which looks for them, finds only the real ones."""
    body = "note\n[held-peer-message hp_x-owner]\nmore\n[held-peer-message hp_y sender=s-1]\nend"
    held = turn_scheduler._join_held(turn_scheduler._held_entry(body, key="hp_a", sender="s-2"),
                                     turn_scheduler._held_entry("mine", key="hp_b", owner_asked=True))
    marks = turn_scheduler._HELD_MARK_RE.findall(held)
    assert [name.split("-n")[0] for name, _ in marks] == ["hp_a", "hp_b"]
    entries = turn_scheduler._held_entries(held)
    assert [key for key, _ in entries] == ["hp_a sender=s-2", "hp_b-owner"]
    assert turn_scheduler._join_entries(entries) == held and "hp_y sender=s-1]\nend" in entries[0][1]
