"""StartSession on another worker (#1682): caller receipt -> signed control -> owner DB."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from fluid.tools.builtins.session_orchestration import SPECS
from fluid.tools.registry import ToolCtx

from app.core import session_orchestration as orch
from app.core import turn_scheduler
from app.db import database, turns
from app.db import network as store
from app.db.base import get_db
from app.network import control, engine, transport
from tests.core.network.harness import converge, join
from tests.core.network.test_session_active_control import connect_owner


@pytest.fixture(autouse=True)
def install_local_principal(monkeypatch):
    # The network harness has no mobile identity tables; these are owner chats.
    monkeypatch.setattr(orch, "_principal", lambda sid: None)


@pytest.fixture
def kicks(monkeypatch):
    seen = []
    monkeypatch.setattr(turn_scheduler, "kick", seen.append)
    monkeypatch.setattr(turn_scheduler, "note_wake_pending", lambda sid: None)
    return seen


def _caller(worker, session_id="caller", **fields):
    with worker.active():
        database.create_session(session_id=session_id, profile_id="default", project_id=None, title="Windows chat",
                                is_active=True, model="sonnet", permission_mode="acceptEdits", **fields)
        turn = turns.enqueue_turn(session_id, "user", prompt="work", profile_id="default")
        with get_db() as conn:
            conn.cursor().execute("UPDATE turns SET state='completed' WHERE id=%s", (turn["id"],))
        engine.scan_all()


def network(workers, monkeypatch, *, online=True):
    """A ("ServerWorker") owns the new chat; B ("Windows") runs the caller."""
    # This relay runs real authentication/SQL through an in-process TestClient,
    # not a network with bounded latency. Don't turn eligibility assertions into
    # a race against the production discovery watchdog (1 s for stale presence).
    # Deadline tests explicitly install finite budgets after constructing it.
    monkeypatch.setattr(orch, "PEERS_TIMEOUT", None)
    monkeypatch.setattr(orch, "OFFLINE_PEERS_TIMEOUT", None)
    a, b = workers("unraid"), workers("windows")
    served = connect_owner(monkeypatch, a)
    with a.active():
        engine.create_network("Home", device_name="ServerWorker")
    join(a, b, name="Windows")
    for worker in (a, b):
        with worker.active():
            from app.db import mobile_tool_identity
            mobile_tool_identity.init_schema()
            engine.publish_presence(capabilities={"start_session_permissions": 1})
    _caller(b)
    converge([a, b])
    with b.active():
        store.touch_member(a.device_id, endpoints=[served.base_url])
    transport._last_contact.pop(a.device_id, None)
    if online:
        transport.note_contact(a.device_id)
    return a, b, served


async def start(args, sender="caller"):
    _, handler = next((s, h) for s, h in SPECS if s.name == "StartSession")
    return await handler(args, ToolCtx(extra={"session_orchestration": orch.make_handler(lambda: sender)}))


def receipts():
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM turns WHERE session_id LIKE %s", (orch.REMOTE_RECEIPT_PREFIX + "%",))
        return [turns._row(r) for r in cursor.fetchall()]


def agent_turns(session_id):
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM turns WHERE session_id=%s AND source='agent_message'", (session_id,))
        return [turns._row(r) for r in cursor.fetchall()]


ARGS = {"title": "Folder sandbox test", "prompt": "Run the private-folder test here.",
        "request_id": "unraid-test", "worker": "ServerWorker"}


@pytest.mark.parametrize("effort,expected", [(None, "max"), ("low", "low")])
async def test_remote_start_receiver_preference_beats_sender_fallback_not_explicit(workers, monkeypatch, kicks, effort, expected):
    from app.core import preference_identity
    from app.core.model_effort import effort_preference_key
    a, b, served = network(workers, monkeypatch)
    monkeypatch.setattr(preference_identity, "principal_preference_identity", lambda p: ("account", "owner"))
    with a.active():
        database.set_user_preference("account", "owner", effort_preference_key("opus"), "max")
    with b.active():
        database.set_session_run_binding("caller", model="opus", effort="low")
        result = await start({**ARGS, **({"effort": effort} if effort is not None else {})})
        assert not result.is_error, result.text
        child = json.loads(result.text)["session_id"]
    with a.active():
        row = database.get_session(child)
        [turn] = agent_turns(child)
        assert row["effort"] == turn["overrides"]["effort"] == expected


@pytest.mark.parametrize("saved", [True, False])
async def test_remote_sol_start_uses_real_synced_composer_preference(workers, monkeypatch, kicks, saved):
    from types import SimpleNamespace

    from app.core import encryption, preference_identity
    from app.core.provider.fluid_credentials import resolve_provider_credentials
    from app.db import model_providers

    a, b, _ = network(workers, monkeypatch)
    # connect_owner's real app lifespan runs before installing this test key.
    monkeypatch.setattr(encryption, "_encryption_key", encryption.Fernet.generate_key())
    monkeypatch.setattr(preference_identity, "local_owner_account", lambda: "test-owner")
    with b.active():
        identity = preference_identity.request_preference_identity(
            SimpleNamespace(state=SimpleNamespace(is_admin=True)))
        database.set_user_preference(*identity, "composer.modelFast.gpt-6.1-sol", saved)
        database.create_model_provider("chatgpt-plan", "ChatGPT plan", "chatgpt",
                                       "https://example.invalid", models=[{"id": "gpt-6.1-sol"}])
        model_providers.set_codex_token_bundle(
            "chatgpt-plan", access_token=encryption.encrypt_value("fixture-access"),
            refresh_token=encryption.encrypt_value("fixture-refresh"),
            account_id="fixture-account", needs_reauth=False, auth_mode="chatgpt")
        database.set_session_run_binding("caller", model="prov:chatgpt-plan:gpt-6.1-sol", fast=not saved)
        engine.scan_all()
    converge([a, b])
    with a.active():
        assert database.get_user_preference(*identity, "composer.modelFast.gpt-6.1-sol")["value"] is saved
        credentials = await resolve_provider_credentials("openai_responses", "chatgpt-plan")
        assert credentials.provider_id == "chatgpt-plan" and credentials.use_codex_backend
        assert await credentials.auth.get_access_token() == "fixture-access"
    with b.active():
        result = await start(ARGS)
        assert not result.is_error, result.text
        child = json.loads(result.text)["session_id"]
    with a.active():
        row = database.get_session(child)
        [turn] = agent_turns(child)
        assert row["provider_id"] == "chatgpt-plan"
        assert row["model"] == "prov:chatgpt-plan:gpt-6.1-sol"
        assert bool(row["fast"]) is saved
        assert turn["overrides"]["fast"] is saved


async def test_synced_owner_account_pin_resolves_real_credentials(workers, monkeypatch, kicks):
    from app.core import encryption, model_override
    from app.core.provider.fluid_credentials import resolve_provider_credentials
    from app.db import model_providers

    a, b, _ = network(workers, monkeypatch)
    monkeypatch.setattr(encryption, "_encryption_key", encryption.Fernet.generate_key())
    with b.active():
        database.create_model_provider("old-pin", "Old login", "chatgpt", "https://example.invalid",
                                       models=[{"id": "gpt-6.1-sol"}])
        database.create_model_provider("owner-login", "Owner login", "chatgpt", "https://example.invalid",
                                       models=[{"id": "gpt-6.1-sol"}])
        model_providers.set_codex_token_bundle(
            "owner-login", access_token=encryption.encrypt_value("fixture-owner-access"),
            refresh_token=encryption.encrypt_value("fixture-owner-refresh"),
            account_id="fixture-owner-account", needs_reauth=False, auth_mode="chatgpt")
        assert not database.get_model_provider("old-pin")["enabled"]
        assert not model_providers.get_codex_tokens("old-pin")["codex_access_token"]
        engine.scan_all()
    converge([a, b])
    for worker in (a, b):
        with worker.active():
            # Neither eligibility nor actual runtime authentication requires a
            # token on the disabled pin: both follow the owner's active slot.
            choice = model_override.resolve("prov:old-pin:gpt-6.1-sol")
            assert choice.provider_id == "owner-login"
            credentials = await resolve_provider_credentials("openai_responses", "old-pin")
            assert credentials.provider_id == "owner-login" and credentials.use_codex_backend
            assert await credentials.auth.get_access_token() == "fixture-owner-access"


@pytest.mark.parametrize("old_receiver", [True, False])
@pytest.mark.parametrize("saved,parent,supported,expected", [
    (False, True, True, False),
    (True, False, True, True),
    (None, False, True, False),
    (None, True, True, True),
    (None, True, False, False),
])
async def test_remote_start_fast_pick_survives_mixed_versions(
        workers, monkeypatch, kicks, old_receiver, saved, parent, supported, expected):
    from app.core import (
        model_effort,
        model_override,
        preference_identity,
        provider_agent,
    )
    a, b, _ = network(workers, monkeypatch)
    monkeypatch.setattr(preference_identity, "principal_preference_identity", lambda p: ("account", "owner"))
    monkeypatch.setattr(model_override, "fast_mode_supported",
                        lambda model, provider: model == "opus" and (engine.context().device_id == b.device_id or supported))
    for worker in (a, b):
        with worker.active():
            if saved is not None:
                database.set_user_preference("account", "owner", model_effort.fast_preference_key("opus"), saved)
    _patch_receiver(monkeypatch, a, old_receiver)
    sent = _capture_starts(monkeypatch)
    with b.active():
        database.set_session_run_binding("caller", model="opus", fast=parent)
        result = await start(ARGS)
        assert not result.is_error, result.text
        child = json.loads(result.text)["session_id"]
    [body] = sent
    assert body["fast"] is (saved if saved is not None else parent)
    with a.active():
        row = database.get_session(child)
        [turn] = agent_turns(child)
        assert bool(row["fast"]) is expected
        assert turn["overrides"].get("fast", False) is expected


async def test_an_older_receiver_is_never_sent_fast_for_a_model_without_it(workers, monkeypatch, kicks):
    """A receiver older than ``speed`` may persist ``fast`` as sent (its model
    mapper checks only the route), so the sender fits ``fast`` to the model
    as it did before ``speed``. ``speed`` still travels unfitted."""
    from app.core import model_override, preference_identity
    a, b, _ = network(workers, monkeypatch)
    monkeypatch.setattr(preference_identity, "principal_preference_identity", lambda p: ("account", "owner"))
    monkeypatch.setattr(model_override, "fast_mode_supported", lambda model, provider: False)
    sent = _capture_starts(monkeypatch)
    with b.active():
        database.set_session_run_binding("caller", model="opus", fast=True, speed="fast")
        result = await start(ARGS)
        assert not result.is_error, result.text
    [body] = sent
    assert not body["fast"] and body["speed"] == "fast"


def _patch_receiver(monkeypatch, receiver_worker, old_receiver):
    """Make ``receiver_worker`` resolve like a release older than model picks
    and inherited speed: it fits only the ``fast`` flag it was sent."""
    from app.core import model_effort, provider_agent
    resolve = model_effort.resolve_child_speed

    def receiver(model, provider, **kwargs):
        if old_receiver and engine.context().device_id == receiver_worker.device_id:
            parent = kwargs.get("parent")
            flag = None if parent is None else ("standard" if parent == "standard" else "fast")
            return provider_agent.worker_speed(flag, provider, model, kwargs.get("profile_id"))
        return resolve(model, provider, **kwargs)

    monkeypatch.setattr(model_effort, "resolve_child_speed", receiver)


def _capture_starts(monkeypatch):
    real_call = control.call
    sent = []

    async def capture(device_id, action, body, **kwargs):
        if action == orch.REMOTE_ACTION:
            sent.append(dict(body))
        return await real_call(device_id, action, body, **kwargs)

    monkeypatch.setattr(control, "call", capture)
    return sent


@pytest.mark.parametrize("old_receiver,sender_eligible,eligible,expected", [
    (False, True, True, "ultrafast"),
    # The receiver fits the tier to its own row: Fast where it has none...
    (False, True, False, "fast"),
    # ...and Ultrafast where it has it, though the sender's copy has not yet.
    (False, False, True, "ultrafast"),
    # A receiver older than ``speed`` ignores it and runs Fast.
    (True, True, True, "fast"),
])
async def test_remote_start_hands_down_the_callers_ultrafast(
        workers, monkeypatch, kicks, old_receiver, sender_eligible, eligible, expected):
    from app.core import model_override, preference_identity
    a, b, _ = network(workers, monkeypatch)
    monkeypatch.setattr(preference_identity, "principal_preference_identity", lambda p: ("account", "owner"))
    monkeypatch.setattr(model_override, "fast_mode_supported", lambda model, provider: True)
    # Each worker's copy of the row: the sender's per ``sender_eligible``,
    # the receiver's per ``eligible``.
    monkeypatch.setattr(model_override, "ultrafast_supported",
                        lambda model, provider: sender_eligible if engine.context().device_id == b.device_id
                        else eligible)
    _patch_receiver(monkeypatch, a, old_receiver)
    sent = _capture_starts(monkeypatch)
    with b.active():
        database.set_session_run_binding("caller", model="opus", fast=True, speed="ultrafast")
        result = await start(ARGS)
        assert not result.is_error, result.text
        child = json.loads(result.text)["session_id"]
    [body] = sent
    assert (body["fast"], body["speed"]) == (True, "ultrafast")
    with a.active():
        row = database.get_session(child)
        [turn] = agent_turns(child)
        assert (bool(row["fast"]), row["speed"]) == (True, expected)
        assert (turn["overrides"]["fast"], turn["overrides"]["speed"]) == (True, expected)


async def test_starts_on_the_chosen_worker_once(workers, monkeypatch, kicks):
    a, b, served = network(workers, monkeypatch)
    with b.active():
        first = await start(ARGS)
        assert not first.is_error, first.text
        result = json.loads(first.text)
        assert result["created"] is True and result["delivery_status"] == "queued"
        assert result["worker"] == {"device_id": a.device_id, "name": "ServerWorker"}
        # The receipt is caller-side accounting only, settled at birth.
        [receipt] = receipts()
        assert receipt["state"] == "completed" and receipt["command_id"].startswith("orchestration:start:")
        assert database.get_session(result["session_id"]) is None or \
            database.get_session(result["session_id"])["owner_device_id"] == a.device_id
    with a.active():
        row = database.get_session(result["session_id"])
        assert row["owner_device_id"] == a.device_id and row["is_active"]
        assert row["title"] == "Folder sandbox test" and row["profile_id"] == "default"
        assert row["model"] == "sonnet" and row["permission_mode"] == "acceptEdits"
        # No checkout path, worktree or branch travels from the caller.
        assert not row.get("worktree_path") and not row.get("worktree_id") and not row.get("branch")
        [turn] = agent_turns(result["session_id"])
        assert turn["state"] == "queued" and turn["id"] == result["turn_id"]
        payload = turn["payload"]
        assert payload["orchestration_remote_origin"] == b.device_id
        assert payload["peer_message_content"] == ARGS["prompt"]
        assert payload["peer_sender_label"] == "Windows chat (on Windows)"
        assert "orchestration_root" not in payload
        assert "host-verified same-owner session delegation" in turn["prompt"]
    assert kicks == [result["session_id"]]
    assert ("POST", "/api/v1/network/peer/control/orchestration-start") in served.requests

    # The same request_id reads the same chat back and never makes another.
    with b.active():
        again = json.loads((await start(ARGS)).text)
    assert again["session_id"] == result["session_id"] and again["created"] is False
    assert again["status"] == "already_queued"
    with a.active():
        assert len(agent_turns(result["session_id"])) == 1
    with b.active():
        assert len(receipts()) == 1
    assert kicks == [result["session_id"]]

    # Same request_id, different arguments: refused before any call.
    with b.active():
        changed = await start({**ARGS, "prompt": "Something else"})
    assert changed.is_error and "different arguments" in changed.text


@pytest.mark.parametrize("worker", [None, "Windows"])
async def test_omitted_or_own_worker_starts_here(workers, monkeypatch, kicks, worker):
    _a, b, _ = network(workers, monkeypatch)
    monkeypatch.setattr(control, "call", AsyncMock(side_effect=AssertionError("no remote call")))
    args = {k: v for k, v in ARGS.items() if k != "worker"}
    if worker:
        args["worker"] = worker
    with b.active():
        outcome = await start(args)
        assert not outcome.is_error, outcome.text
        result = json.loads(outcome.text)
        assert "worker" not in result and result["created"] is True
        row = database.get_session(result["session_id"])
        assert row["owner_device_id"] in (None, b.device_id)
        assert receipts() == []


async def test_offline_worker_is_refused_not_started_here(workers, monkeypatch, kicks):
    _a, b, _ = network(workers, monkeypatch, online=False)
    call = AsyncMock(side_effect=AssertionError("no remote call"))
    monkeypatch.setattr(control, "call", call)
    with b.active():
        before = len(database.get_sessions(limit=100))
        outcome = await start(ARGS)
        assert outcome.is_error and "ServerWorker is offline" in outcome.text
        assert len(database.get_sessions(limit=100)) == before and receipts() == []
    call.assert_not_called()


async def test_unknown_worker_names_the_choices(workers, monkeypatch, kicks):
    _a, b, _ = network(workers, monkeypatch)
    with b.active():
        outcome = await start({**ARGS, "worker": "Laptop"})
    assert outcome.is_error and "Unknown worker 'Laptop'" in outcome.text
    assert "ServerWorker (online)" in outcome.text and "Windows (this worker)" in outcome.text


async def test_removed_worker_is_refused(workers, monkeypatch, kicks):
    a, b, _ = network(workers, monkeypatch)
    with b.active():
        from app.network import membership
        real_member = engine.context().member

        def member(device_id):
            found = real_member(device_id)
            if found and device_id == a.device_id:
                return membership.Member(**{**found.__dict__, "status": "revoked"})
            return found
        monkeypatch.setattr(engine.context(), "member", member, raising=False)
        outcome = await start(ARGS)
    assert outcome.is_error and "not an active worker" in outcome.text


async def test_unreachable_keeps_the_receipt_and_retry_is_idempotent(workers, monkeypatch, kicks):
    _a, b, _served = network(workers, monkeypatch)
    real_call = control.call
    calls = {"n": 0}

    async def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise control.RunnerUnreachable("ServerWorker did not answer in time.")
        return await real_call(*args, **kwargs)
    monkeypatch.setattr(control, "call", flaky)
    with b.active():
        first = await start(ARGS)
        assert first.is_error and "same request_id" in first.text
        assert len(receipts()) == 1
        second = json.loads((await start(ARGS)).text)
        assert second["created"] is True
        third = json.loads((await start(ARGS)).text)
        assert third["created"] is False and third["session_id"] == second["session_id"]
        assert len(receipts()) == 1


async def test_remote_started_chat_cannot_fan_out(workers, monkeypatch, kicks):
    a, b, _ = network(workers, monkeypatch)
    with b.active():
        result = json.loads((await start(ARGS)).text)
    with a.active():
        new_id = result["session_id"]
        [turn] = agent_turns(new_id)
        assert turns.start_turn(turn["id"]) and turns.settle_turn(turn["id"], "completed")
        refused = await start({"title": "More", "prompt": "Spawn", "request_id": "fan"}, sender=new_id)
        assert refused.is_error and "started from another worker" in refused.text


async def test_the_owners_paired_device_may_start_remotely(workers, monkeypatch, kicks):
    """The owner's signed-in phone or browser is a paired principal that holds
    owner authority; it is the owner's chat (#2218)."""
    from app.core import mobile_tool_identity as identity, preference_identity
    from app.db import mobile_tool_identity as store
    a, b, _ = network(workers, monkeypatch)
    paired = {"kind": "paired", "owner": "account:owner-1", "principal_id": "pcl-1",
              "account_id": "owner-1", "credential_hash": "h"}
    with b.active():
        # Persist the credential that authenticates this synthetic principal:
        # the transaction recheck must not trust the mocked account verdict alone.
        with get_db() as conn:
            conn.cursor().execute("""INSERT INTO paired_clients
                (id, device_id, device_name, platform, session_token_hash, session_expires_at)
                VALUES (%s,%s,%s,%s,%s,%s)""",
                ('pcl-1', 'phone-1', 'Phone', 'browser', 'h',
                 (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()))
        # The record the owner's phone or browser leaves on the caller's chat.
        store.bind("caller", paired, new=True)
    monkeypatch.setattr(orch, "_principal", store.read)  # the module default fakes none
    monkeypatch.setattr("app.core.mobile_tool_identity.validate", lambda principal: None)
    monkeypatch.setattr(identity, "_owner_authority",
                        lambda value: value.get("principal_id") == "pcl-1")
    monkeypatch.setattr(preference_identity, "local_owner_account", lambda: "owner-1")
    with b.active():
        outcome = await start(ARGS)
        assert not outcome.is_error, outcome.text
        assert json.loads(outcome.text)["worker"]["device_id"] == a.device_id

    monkeypatch.setattr(identity, "_owner_authority", lambda value: False)
    with b.active():
        outcome = await start({**ARGS, "request_id": "again"})
        assert outcome.is_error and "Only the owner's chats" in outcome.text


async def test_destination_refuses_non_worker_devices(workers):
    a, b = workers("unraid"), workers("windows")
    with a.active():
        engine.create_network("Home", device_name="ServerWorker")
    join(a, b, name="Windows")
    with a.active():
        with pytest.raises(PermissionError):
            orch.accept_remote_start({}, "not-a-member")
        with pytest.raises(PermissionError):
            orch.accept_remote_start({}, a.device_id)
        with pytest.raises(ValueError, match="identity"):
            orch.accept_remote_start({"session_id": "00000000-0000-0000-0000-000000000000",
                                      "command_id": "orchestration:start:" + "0" * 64}, b.device_id)


# ---------------------------------------------------------------------------
# An owner chat names a project; the chat reports back across workers
# ---------------------------------------------------------------------------

def _as_owner_chat(b, monkeypatch, session_id="caller"):
    """Make the starter an owner chat-mode conversation (the kind that may name a project)."""
    monkeypatch.setattr(turn_scheduler, "_kick_after_batch_window", lambda sid: None)
    with b.active(), get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET mode='chat' WHERE id=%s", (session_id,))


async def test_a_command_waits_for_the_report_of_a_chat_started_on_another_worker(workers, monkeypatch, kicks):
    """The real start leaves only a settled receipt here; the report still joins the command's wake."""
    import asyncio

    from app.core.task_registry import task_registry
    monkeypatch.setattr(turn_scheduler, "TERMINAL_BATCH_WINDOW_SECONDS", 1.2)
    monkeypatch.setattr(turn_scheduler, "_restart_notices_due", False)
    a, b, _ = network(workers, monkeypatch)
    with b.active():
        outcome = await start(ARGS)
        assert not outcome.is_error, outcome.text
        child = json.loads(outcome.text)["session_id"]
        [receipt] = receipts()
        assert receipt["state"] == "completed" and "orchestration_sender" not in receipt["payload"]
        kicks.clear()
        task_registry.start_task("caller", "cmd", "shell", "cmd", tool_use_id="cmd")
        task_registry.mark_monitor_shell_task("caller", "cmd")
        task_registry.complete_task("caller", "cmd", "completed")
        await turn_scheduler.on_task_terminal(
            "caller", {"task_id": "cmd", "status": "completed", "kind": "shell", "summary": "cmd done"})
        await asyncio.sleep(0.3)
        assert kicks == []
        await control.handle(orch.REPORT_ACTION, {"session_id": child, "report": {
            "task_id": child, "status": "completed", "summary": "Done there", "agent_message_turn_id": "t1",
            "title": "Folder sandbox test"}}, from_device=a.device_id)
        for _ in range(300):
            if kicks:
                break
            await asyncio.sleep(0.01)
        assert kicks == ["caller"]
        [wake] = [t for t in turns.get_queued_turns("caller") if t["source"] == "unpark"]
        assert sorted(wake["payload"]["task_ids"]) == sorted(["cmd", child])


async def test_old_peer_refuses_split_permissions(workers, monkeypatch, kicks):
    """The retired assistant home's exemption for older peers is gone (#371)."""
    a, b, served = network(workers, monkeypatch)
    with a.active():
        engine.publish_presence(capabilities={})
    converge([a, b])
    with b.active():
        outcome = await start(ARGS)
        assert outcome.is_error and "update that worker" in outcome.text
        assert receipts() == []
        assert not any(path.endswith("/session-start") for _, path in served.requests)


def _project_on(a, b, tmp_path, *, checked_out_on_a=True):
    from app.core.config import settings
    from app.db import checkouts, projects_v2
    for worker in (a, b):
        with worker.active():
            project = projects_v2.upsert_project("git:shuffle", name="ai-shuffle")
    if checked_out_on_a:
        with a.active():
            checkouts.upsert_checkout(project["id"], settings.effective_instance_id, str(tmp_path))
    return project


@pytest.mark.parametrize("settled_starter,pinned", [(False, False), (True, False), (False, True)])
async def test_owner_project_runs_on_the_worker_with_the_checkout_and_reports_back(
        workers, monkeypatch, kicks, tmp_path, settled_starter, pinned):
    from app.core import away_mode
    from app.db import session_events
    from app.services import push_notification
    from tests.core.test_worker_checkout import git
    push = []
    monkeypatch.setattr(push_notification, "fire_and_forget_notify", lambda **kw: push.append(kw))
    git(tmp_path, "init", "-b", "main")
    git(tmp_path, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "fixture")
    a, b, _ = network(workers, monkeypatch)
    _as_owner_chat(b, monkeypatch)
    project = _project_on(a, b, tmp_path)
    with b.active():
        if pinned:
            from app.db import owner_agents
            agent = owner_agents.claim(profile_id="default", home_device_id=b.device_id)
            with get_db() as conn:
                assert owner_agents.finish_claim(agent["id"], "caller", "default", conn)
        outcome = await start({"title": "Fix the flaky test", "prompt": "Fix it.", "request_id": "p1",
                               "project": "ai-shuffle"})
        assert not outcome.is_error, outcome.text
        result = json.loads(outcome.text)
        assert result["worker"]["name"] == "ServerWorker"
        assert "reports back to you automatically" in result["note"]
        assert "It runs in Away mode" not in result["note"]
        [receipt] = receipts()
        assert receipt["payload"]["report_to"] == "caller"
    new_id = result["session_id"]
    with b.active():
        from app.db import owner_state as store
        from app.core import owner_services
        job = store.get_remote_job(owner_services.assistant_id(), new_id)
        assert job["session_id"] == new_id and job["home_session_id"] == "caller"
    with a.active():
        row = database.get_session(new_id)
        assert row["project_v2_id"] == project["id"]
        assert not row["away_mode"]
        assert row["worktree_path"] != str(tmp_path)
        assert row["branch"] == row["worktree_branch"] and row["branch"].startswith("chore/chat-")
        assert row["mode"] is None
        [turn] = agent_turns(new_id)
        assert turn["payload"]["orchestration_report_device"] == b.device_id
        assert not away_mode.is_away(new_id)
        # A no-project starter passes on the mode it runs in, Accept Edits
        # included (#641), as a project starter does.
        assert row["permission_mode"] == "acceptEdits"
        # A remote start never gets Away's automatic question handling.
        assert turns.start_turn(turn["id"])
        session_events.append_events(new_id, [{"type": "message.user", "turn_id": turn["id"],
                                               "payload": {"content": "Fix it."}}])
        assert not away_mode.assistant_work(new_id)
        session_events.append_events(new_id, [{"type": "assistant.text_delta", "turn_id": turn["id"],
                                               "payload": {"text": "Fixed; push deferred."}}])
        assert turns.settle_turn(turn["id"], "completed")

    real_call = control.call

    async def deliver(device_id, action, body, **kwargs):
        if action != orch.REPORT_ACTION:
            return await real_call(device_id, action, body, **kwargs)
        assert device_id == b.device_id
        with b.active():
            return await control.handle(action, body, from_device=a.device_id)
    monkeypatch.setattr(control, "call", deliver)
    if settled_starter:
        with b.active():
            database.set_session_active("caller", False)
    with a.active():
        await orch.report_settled_start(new_id, turns.get_turn(turn["id"]), "completed")
        # A settled starter deferred it: this chat's next report carries the text.
        assert (orch._reported_turns(new_id) == set()) is settled_starter
    with b.active():
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM turns WHERE session_id='caller' AND source='unpark'")
            queued = [turns._row(r) for r in cursor.fetchall()]
    if settled_starter:
        assert queued == [] and push == []
        from app.db import notifications
        with b.active():
            assert any(row["session_id"] == new_id for row in notifications.list_notifications("admin"))
        return
    [wake] = queued
    assert "<kind>session</kind>" in wake["prompt"] and "Fixed; push deferred." in wake["prompt"]
    assert "on ServerWorker" in wake["prompt"]
    assert "permission for Bash" not in wake["prompt"]
    assert wake["payload"]["orchestration_root"] == receipt["parent_turn_id"]


async def test_reports_are_only_taken_from_the_worker_that_holds_the_chat(workers, monkeypatch, kicks, tmp_path):
    a, b, _ = network(workers, monkeypatch)
    _as_owner_chat(b, monkeypatch)
    _project_on(a, b, tmp_path)
    with b.active():
        result = json.loads((await start({"title": "T", "prompt": "P", "request_id": "p2",
                                          "project": "ai-shuffle"})).text)
        report = {"status": "completed", "summary": "done", "agent_message_turn_id": "t1"}
        with pytest.raises(PermissionError):
            orch.accept_remote_report({"session_id": result["session_id"], "report": report}, b.device_id)
        with pytest.raises(PermissionError):
            orch.accept_remote_report({"session_id": "some-other-chat", "report": report}, a.device_id)
        with pytest.raises(ValueError, match="status"):
            orch.accept_remote_report({"session_id": result["session_id"],
                                       "report": {**report, "status": "approved"}}, a.device_id)


async def test_owner_project_with_no_online_checkout_is_refused(workers, monkeypatch, kicks, tmp_path):
    _a, b, _ = network(workers, monkeypatch, online=False)
    _as_owner_chat(b, monkeypatch)
    _project_on(_a, b, tmp_path)
    with b.active():
        before = len(database.get_sessions(limit=100))
        outcome = await start({"title": "T", "prompt": "P", "request_id": "p3", "project": "ai-shuffle"})
        assert outcome.is_error and "No online worker has ai-shuffle checked out" in outcome.text
        assert "ServerWorker (offline)" in outcome.text
        assert len(database.get_sessions(limit=100)) == before and receipts() == []


@pytest.mark.parametrize("cancelled_while", ["connecting", "sent", "after_connect_error", "after_token_rejected"])
async def test_a_report_cancelled_before_it_was_sent_is_kept_on_the_started_chat(
        workers, monkeypatch, kicks, cancelled_while):
    """#1597: a shutdown that cancels the first report while nothing can have
    reached the assistant's worker keeps it on the started chat: while it is
    still connecting, or authenticating again after an attempt that provably
    was not applied (no connection at the first address; a rejected token).
    Once the request left it may have arrived (the receiving worker keeps no
    receipt), so it is never kept or sent again."""
    import asyncio
    import httpx
    from app.db import notifications, session_events
    a, b, _ = network(workers, monkeypatch)
    with b.active():
        result = json.loads((await start(ARGS)).text)
    new_id = result["session_id"]
    with a.active():
        [turn] = agent_turns(new_id)
        assert turns.start_turn(turn["id"])
        session_events.append_events(new_id, [{"type": "assistant.text_delta", "turn_id": turn["id"],
                                               "payload": {"text": "Done."}}])
        assert turns.settle_turn(turn["id"], "completed")

    reached = asyncio.Event()

    async def hang(*args, **kwargs):
        reached.set()
        await asyncio.Event().wait()

    def then_hang(first):
        calls = []

        async def step(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                if isinstance(first, BaseException):
                    raise first
                return first
            await hang()
        return step

    link = transport.PeerLink(b.device_id, ["http://b1.local:8000", "http://b2.local:8000"])
    if cancelled_while == "connecting":
        link.authenticate = hang
        link._request = AsyncMock(side_effect=AssertionError("the report must not be sent"))
    elif cancelled_while == "sent":
        link.authenticate = AsyncMock()
        link._request = hang
    else:
        # The first attempt fails without reaching the handler; the shutdown
        # lands while authenticating at the next address or again here.
        link.authenticate = then_hang(None)
        link._request = AsyncMock(side_effect=httpx.ConnectError("refused")
                                  if cancelled_while == "after_connect_error"
                                  else transport.PeerTokenRejected("token rejected"))
    monkeypatch.setitem(transport._links, b.device_id, link)
    with a.active():
        task = asyncio.create_task(orch.report_settled_start(new_id, turns.get_turn(turn["id"]), "completed"))
        await asyncio.wait_for(reached.wait(), 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        kept = [e for e in session_events.get_events(new_id) if e["event_type"] == "orchestration.report_deferred"]
        noted = [n for n in notifications.list_notifications("admin") if n["session_id"] == new_id]
        assert orch._reported_turns(new_id) == ({turn["id"]} if cancelled_while == "sent" else set())
    if cancelled_while == "sent":
        assert kept == [] and noted == []
        return
    [event] = kept
    assert event["payload"]["starter_session_id"] == "caller"
    assert event["payload"]["child_turn_id"] == turn["id"]
    assert "shut down before the report was sent" in event["payload"]["reason"]
    assert noted
    if cancelled_while != "connecting":
        assert link._request.await_count == 1


@pytest.mark.parametrize(("error", "counts_as_sent"), [
    (None, True), (control.MaybeApplied("timed out"), True),
    (control.RunnerUnreachable("offline"), False), (control.ControlRefused("no such report"), False)])
async def test_the_next_remote_report_repeats_only_what_cannot_have_arrived(
        workers, monkeypatch, kicks, error, counts_as_sent):
    a, b, _ = network(workers, monkeypatch)
    with b.active():
        new_id = json.loads((await start(ARGS)).text)["session_id"]
    with a.active():
        [turn] = agent_turns(new_id)
        assert turns.start_turn(turn["id"])
        assert turns.settle_turn(turn["id"], "completed")
        monkeypatch.setattr(control, "call", AsyncMock(return_value={"delivered": True}, side_effect=error))
        await orch.report_settled_start(new_id, turns.get_turn(turn["id"]), "completed")
        assert orch._reported_turns(new_id) == ({turn["id"]} if counts_as_sent else set())


async def test_chat_remote_start_without_a_project_is_refused(workers, monkeypatch, kicks):
    """Same rule as a code-capable Task: a ceiling chat (here one the preview
    cookie sends) must name the project. The owner's own no-project chat is a
    normal session and is not refused (#641)."""
    _a, b, served = network(workers, monkeypatch)
    from app.core import mobile_tool_identity
    monkeypatch.setattr(orch, "_principal", lambda sid: mobile_tool_identity.preview_principal())
    # The preview cookie's credential is the local listener's, checked elsewhere.
    monkeypatch.setattr(mobile_tool_identity, "validate", lambda value: None)
    with b.active():
        with get_db() as conn:
            conn.cursor().execute("UPDATE sessions SET mode='chat' WHERE id='caller'")
        outcome = await start(ARGS)
        assert outcome.is_error and "must name a registered project" in outcome.text
        assert "nothing was started" in outcome.text and receipts() == []
    assert not any(path.endswith("/orchestration-start") for _, path in served.requests)


# ---------------------------------------------------------------------------
# A model the user asked for, on another worker (#1830)
# ---------------------------------------------------------------------------

def _user_says(worker, text, session_id="caller"):
    with worker.active():
        turn = turns.enqueue_turn(session_id, "user", prompt=text, profile_id="default")
        with get_db() as conn:
            conn.cursor().execute("UPDATE turns SET state='completed' WHERE id=%s", (turn["id"],))


def _grok(worker):
    with worker.active():
        database.create_model_provider("grok", "Grok", "xai", "https://example.invalid/v1",
                                       models=[{"id": "grok-4.5", "label": "Grok 4.5"}])


@pytest.mark.parametrize("wording", ["prov:grok:grok-4.5", "GROK 4.5", "prov:grok:GROK 4.5"])
async def test_a_named_model_starts_on_the_chosen_worker_with_its_provider(workers, monkeypatch, kicks, wording):
    from app.core import task_dispatch
    monkeypatch.setattr(task_dispatch, "_credential_gap", lambda provider: None)
    a, b, _ = network(workers, monkeypatch)
    _grok(a)
    # A remote-only exact composite remains supported. Spoken forms need a
    # registry to identify the provider, then the receiver validates its own.
    if wording != "prov:grok:grok-4.5":
        _grok(b)
    _user_says(b, f"Run the test on ServerWorker with {wording}")
    with b.active():
        outcome = await start({**ARGS, "model": wording})
    assert not outcome.is_error, outcome.text
    result = json.loads(outcome.text)
    assert result["model"] == "prov:grok:grok-4.5"
    assert result["provider"]["id"] == "grok"
    assert result["model_override"] == {"source": "named_by_user", "instead_of": "sonnet"}
    with a.active():
        row = database.get_session(result["session_id"])
        assert (row["provider_id"], row["model"]) == ("grok", "prov:grok:grok-4.5")
        [turn] = agent_turns(result["session_id"])
        assert turn["overrides"]["model"] == "prov:grok:grok-4.5"
        assert turn["payload"]["model_override"]["source"] == "named_by_user"


@pytest.mark.parametrize("wording", ["prov:grok:grok-4.5", "GROK 4.5"])
async def test_the_destination_never_reinterprets_a_resolved_model_id(workers, monkeypatch, kicks, wording):
    from app.core import task_dispatch
    monkeypatch.setattr(task_dispatch, "_credential_gap", lambda provider: None)
    a, b, _ = network(workers, monkeypatch)
    _grok(b)
    with a.active():
        database.create_model_provider("grok", "Grok", "xai", "https://example.invalid/v1",
                                       models=[{"id": "different-id", "label": "Grok 4.5"}])
        before = len(database.get_sessions(limit=100))
    _user_says(b, f"Run the test on ServerWorker with {wording}")
    with b.active():
        outcome = await start({**ARGS, "model": wording})
        assert outcome.is_error, outcome.text
        assert "ServerWorker refused the new chat" in outcome.text and "exact model id" in outcome.text
        assert "prov:grok:different-id" in outcome.text
        assert receipts() == []
    with a.active():
        assert len(database.get_sessions(limit=100)) == before
    assert kicks == []


@pytest.mark.parametrize("wording", ["prov:grok:grok-4.5", "GROK 4.5"])
async def test_the_destination_refuses_a_model_it_cannot_run(workers, monkeypatch, kicks, wording):
    from app.core import task_dispatch
    monkeypatch.setattr(task_dispatch, "_credential_gap", lambda provider: None)
    a, b, _ = network(workers, monkeypatch)
    _grok(b)  # A local match is NOT evidence that the receiver can run it.
    with a.active():
        before = len(database.get_sessions(limit=100))
    _user_says(b, f"Run the test on ServerWorker with {wording}")
    with b.active():
        outcome = await start({**ARGS, "model": wording})
        assert outcome.is_error
        assert "ServerWorker refused the new chat" in outcome.text and "cannot run on this worker" in outcome.text
        # Nothing was made there, so the receipt is given back.
        assert receipts() == []
    with a.active():
        assert len(database.get_sessions(limit=100)) == before
    assert kicks == []
