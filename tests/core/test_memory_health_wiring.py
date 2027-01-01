"""The worker runs the memory health check by itself and announces it once."""
import time
from unittest.mock import AsyncMock, patch

import pytest

from app.core import fluid_memory
from app.core.config import settings


def _owner_store_needing_attention():
    store = fluid_memory.store_for_owner("local")
    store.save_memory("The user's editor is Helix.", protected=True)
    for i in range(25):  # sessions happened, but the learner never ran
        store.journal_append({"kind": "user", "text": f"Synthetic request {i}"})
    return store


def test_owner_health_without_a_store_is_healthy_and_creates_nothing():
    view = fluid_memory.owner_health()
    assert view == {"state": "healthy", "checked_at": None, "signals": [], "repairs": []}
    from fluid.codemode.facts import store_exists
    assert not store_exists(fluid_memory.skills_root())


def test_sweep_does_not_announce_attention_without_a_loss(monkeypatch):
    # The learner has not run: shown in Settings, Memory, but nothing was
    # lost or refused, so no notification.
    monkeypatch.setattr(settings, "fluid_continual", True)
    _owner_store_needing_attention()
    now = time.time()
    assert fluid_memory.sweep_memories(now=now) == []
    assert fluid_memory.owner_health()["state"] == "attention"
    assert fluid_memory.sweep_memories(now=now + 2 * 86400) == []


@pytest.mark.asyncio
async def test_sweep_checks_health_and_announces_once(monkeypatch):
    monkeypatch.setattr(settings, "fluid_continual", True)
    store = _owner_store_needing_attention()
    doc = store._facts.snapshot()
    doc["losses"] = {"explicit_dropped": 1, "last_explicit_dropped_at": time.time()}
    store._save_memories(doc)
    now = time.time()
    announce = fluid_memory.sweep_memories(now=now)
    assert len(announce) == 1
    owner, store, state = announce[0]
    assert owner == "local" and state["state"] == "attention"
    emit = AsyncMock(return_value={"id": "n1"})
    with patch("app.services.notification_service.emit_notification", emit):
        await fluid_memory._announce_health(owner, store, state)
    emit.assert_awaited_once()
    args, kwargs = emit.await_args
    assert args == ("admin",) and kwargs["category"] == "memory_health"
    assert "dropped for space" in kwargs["message"] and "Settings, Memory" in kwargs["message"]
    assert "Learning has not run" not in kwargs["message"], "only alerts are named"
    # Not due again within the hour; when due, the same stretch stays quiet.
    assert fluid_memory.sweep_memories(now=now + 60) == []
    assert fluid_memory.sweep_memories(now=now + 2 * fluid_memory.HEALTH_INTERVAL_SECONDS) == []


def _leave_waiting(store, text: str, *, now: float) -> str:
    """One fact a build with the review inbox left waiting for the owner."""
    from fluid.codemode import reflection
    inbox = reflection.ProposalInbox(store.root)
    row = {"id": reflection.proposal_id(reflection.PROJECT, "global", text), "kind": reflection.PROJECT,
           "text": text, "scope": "global", "sessions": ["ses_old"], "quote": None, "when": None,
           "created_at": now, "updated_at": now, "expires_at": now + reflection.PROPOSAL_TTL_SECONDS,
           "status": reflection.OPEN}
    rows, mine = inbox._local()
    inbox._save([*rows, row], mine, now)
    return row["id"]


def test_sweep_saves_facts_that_waited_for_review(monkeypatch):
    # Nothing waits for the owner any more: the sweep saves what an older
    # build left in the review inbox, once, as agent-saved facts.
    from fluid.codemode import reflection
    monkeypatch.setattr(settings, "fluid_continual", True)
    store = fluid_memory.store_for_owner("local")
    store.save_memory("The user's editor is Helix.", protected=True)
    now = time.time()
    waited = _leave_waiting(store, "The staging database listens on port 6543.", now=now)

    fluid_memory.sweep_memories(now=now)

    inbox = reflection.ProposalInbox(store.root)
    assert inbox.open(now) == []
    assert inbox.decision(waited)["status"] == reflection.ACCEPTED
    [fact] = [m for m in store.memories() if "6543" in m.text]
    assert not fact.protected, "an agent-saved fact, never an owner-kept one"
    fluid_memory.sweep_memories(now=now + 600)
    assert len([m for m in store.memories() if "6543" in m.text]) == 1


def test_sweep_saves_nothing_while_learning_is_off(monkeypatch):
    from fluid.codemode import reflection
    monkeypatch.setattr(settings, "fluid_continual", False)
    store = fluid_memory.store_for_owner("local")
    store.save_memory("The user's editor is Helix.", protected=True)
    now = time.time()
    _leave_waiting(store, "The staging database listens on port 6543.", now=now)

    fluid_memory.sweep_memories(now=now)

    assert len(reflection.ProposalInbox(store.root).open(now)) == 1
    assert not [m for m in store.memories() if "6543" in m.text]


def test_sweep_saves_nothing_while_the_owner_switched_learning_off(monkeypatch):
    # The owner's own switch (Learn from chats), with the deployment flag on.
    from fluid.codemode import reflection

    from app.core import owner_settings
    monkeypatch.setattr(settings, "fluid_continual", True)
    owner_settings.write({"learner_enabled": False})
    store = fluid_memory.store_for_owner("local")
    store.save_memory("The user's editor is Helix.", protected=True)
    now = time.time()
    _leave_waiting(store, "The staging database listens on port 6543.", now=now)

    fluid_memory.sweep_memories(now=now)

    assert len(reflection.ProposalInbox(store.root).open(now)) == 1
    assert not [m for m in store.memories() if "6543" in m.text]
    # Switched back on, the next sweep saves it.
    owner_settings.write({"learner_enabled": True})
    fluid_memory.sweep_memories(now=now + 600)
    assert [m for m in store.memories() if "6543" in m.text]


def test_sweep_saves_nothing_while_the_owner_switch_cannot_be_read(monkeypatch):
    # The database is down for one sweep: the switch may be off, and a saved
    # fact is not unsaved later, so the row waits for a sweep that can read it.
    from fluid.codemode import reflection

    from app.db import database
    monkeypatch.setattr(settings, "fluid_continual", True)
    store = fluid_memory.store_for_owner("local")
    store.save_memory("The user's editor is Helix.", protected=True)
    now = time.time()
    _leave_waiting(store, "The staging database listens on port 6543.", now=now)

    def down(name):
        raise ConnectionError("database is not reachable")

    with monkeypatch.context() as broken:
        broken.setattr(database, "get_system_setting", down)
        fluid_memory.sweep_memories(now=now)
    assert len(reflection.ProposalInbox(store.root).open(now)) == 1
    assert not [m for m in store.memories() if "6543" in m.text]

    fluid_memory.sweep_memories(now=now + 600)
    assert [m for m in store.memories() if "6543" in m.text]


def test_curation_makes_the_check_due_early(monkeypatch):
    monkeypatch.setattr(settings, "fluid_continual", False)
    store = _owner_store_needing_attention()
    now = time.time()
    fluid_memory.sweep_memories(now=now)
    assert not fluid_memory.health_due(store, now + 60)
    store.set_last_consolidated_at(now + 30)
    assert fluid_memory.health_due(store, now + 60)


def test_memory_health_api_is_owner_only(client):
    response = client.get("/api/v1/memory/health")
    assert response.status_code in (401, 403)


def test_memory_health_api_returns_the_owner_view(authenticated_client, monkeypatch):
    monkeypatch.setattr(settings, "fluid_continual", True)
    _owner_store_needing_attention()
    fluid_memory.sweep_memories()
    body = authenticated_client.get("/api/v1/memory/health").json()
    assert body["state"] == "attention"
    first = body["signals"][0]
    assert first["state"] == "attention" and first["label"] == "Learning"
    assert {"id", "label", "state", "reason", "detail"} <= set(first)
    assert isinstance(body["repairs"], list) and body["checked_at"]



def test_learner_budget_is_a_persisted_owner_setting_read_at_pass_time():
    from fluid.codemode.continual import Synthesizer

    from app.core import owner_settings

    assert fluid_memory.learner_daily_calls() == 0, "automatic by default"
    store = fluid_memory.store_for_owner("local")
    synth = Synthesizer(None, "gpt-test", store, daily_calls=fluid_memory.learner_daily_calls,
                        billing=fluid_memory.learner_billing("chatgpt", "chatgpt"))
    assert synth._budget(refresh=True) == (200, 8, "subscription_default")
    owner_settings.write({"learner_daily_calls": 96})
    assert owner_settings.read().learner_daily_calls == 96
    assert synth._budget(refresh=True) == (96, 4, "setting"), "no restart, no new learner"
    with pytest.raises(ValueError):
        owner_settings.write({"learner_daily_calls": 5000})
    owner_settings.write({"learner_daily_calls": 0})
    assert synth._budget(refresh=True).source == "subscription_default"


@pytest.mark.parametrize("shape,billing", [
    (("chatgpt", "chatgpt"), "subscription"),
    (("openai", "chatgpt"), "subscription"),
    (("grok", None), "subscription"),
    (("openai", "api_key"), "metered"),
    (("anthropic", "api_key"), "metered"),
    (("openrouter", None), "metered"),
    (("anthropic", "oauth"), "subscription"),
    (("antigravity", "oauth-personal"), "subscription"),
    (("antigravity", "gemini-api-key"), "metered"),
])
def test_learner_billing_follows_the_subscription_rows(shape, billing):
    assert fluid_memory.learner_billing(*shape) == billing


@pytest.mark.parametrize("mode,billing", [
    ("subscription", "subscription"),
    ("cloud", "metered"),
])
def test_learner_billing_without_a_row_follows_claude_auth_mode(monkeypatch, mode, billing):
    """No provider row: the pass runs on the Claude Code CLI, billed by the
    Claude auth mode (a Claude plan is flat-rate)."""
    from app.core import claude_auth_mode
    monkeypatch.setattr(claude_auth_mode, "current_mode", lambda: mode)
    assert fluid_memory.learner_billing(None, None) == billing


def test_learner_billing_without_a_row_is_unknown_when_unreadable(monkeypatch):
    from app.core import claude_auth_mode

    def boom():
        raise OSError("unreadable")
    monkeypatch.setattr(claude_auth_mode, "current_mode", boom)
    assert fluid_memory.learner_billing(None, None) is None
