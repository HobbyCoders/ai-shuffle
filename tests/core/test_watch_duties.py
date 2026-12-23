"""`work` duties behind WORK_ACTION_ENABLED, their side table, and replacing a watch."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from pytest import MonkeyPatch

from app.core import duty_capabilities, duty_runs, watches, watch_manager as manager
from app.core.agent_types import PermissionResultAllow, PermissionResultDeny
from app.core.permission_handler import permission_handler
from app.core.model_registry import get_model
from app.db import agent_duties, database, notifications, watches as store
from tests.core.helpers import take_alert
from tests.core.test_watches import make_watch as make_watch, owner as owner

INBOX = {
    "description": "the support inbox",
    "source": {"kind": "schedule", "interval_seconds": 900},
    "action": "work",
    "daily_budget_usd": 1,
    "duty": {
        "instruction": "Draft replies and flag refunds",
        "model": "haiku",
        "capabilities": ["mail.draft", "mail.read"],
        "per_run_cap_usd": 0.25,
    },
}


@pytest.fixture
async def chat(owner: dict[str, Any], monkeypatch: MonkeyPatch) -> dict[str, Any]:
    """The agent's own conversation: the one place a duty can be created.

    The agent is created the real way (``owner_agent.ensure``) on this worker,
    on the owner fixture's agent profile.
    """
    from app.core import owner_agent
    from app.services import attention_dispatcher

    monkeypatch.setattr(attention_dispatcher.dispatcher, "reconcile",
                        AsyncMock(side_effect=take_alert))
    agent = await owner_agent.ensure()
    return database.get_session(agent["conversation_session_id"])


def duty(**changes: Any) -> dict[str, Any]:
    return dict(INBOX, duty=dict(INBOX["duty"], **changes))


def answer(monkeypatch: MonkeyPatch, decision: Any) -> AsyncMock:
    request = AsyncMock(return_value=decision)
    monkeypatch.setattr(permission_handler, "request_permission", request)
    return request


@pytest.mark.asyncio
async def test_work_is_refused_in_plain_words_while_the_flag_is_off(
    owner: dict[str, Any], monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.setattr(watches, "WORK_ACTION_ENABLED", False)
    request = answer(monkeypatch, PermissionResultAllow())
    create = next(t for t in watches.tools(owner["id"]) if t.name == "CreateWatch")
    assert create.input_schema["properties"]["action"]["enum"] == ["alert"]
    assert "duty" not in create.input_schema["properties"]
    result = await create.handler(INBOX)
    assert result["is_error"] and watches.WORK_DISABLED in result["content"][0]["text"]
    request.assert_not_awaited()
    assert store.list_watches() == []


@pytest.mark.asyncio
async def test_check_the_support_inbox_every_15_minutes_creates_a_duty(
    owner: dict[str, Any], monkeypatch: MonkeyPatch, chat: dict[str, Any]
) -> None:
    request = answer(monkeypatch, PermissionResultAllow())
    create = next(t for t in watches.tools(chat["id"]) if t.name == "CreateWatch")
    assert create.input_schema["properties"]["action"]["enum"] == ["alert", "work"]
    result = await watches.create_from_conversation(chat["id"], INBOX)
    question = request.call_args.kwargs["assistant_confirm"]["question"]
    scope, words = question.split(" It runs on ")
    assert scope == (
        f"Every 15 minutes, run a duty on {get_model('haiku').label}."
        " It may read mail and write drafts."
    )
    # The agent's own words (instruction, description) come only after the scope.
    # The scope ends saying a duty has no budget of its own (the owner's limit).
    assert words.split(". ", 1)[1] == (
        watches.SPEND_NOTE + ' Its instructions: "Draft replies and flag refunds". The agent'
        ' calls this "the support inbox".'
    )
    watch = result["watch"]
    assert watch["action"] == "work"
    assert watch["source"] == {"kind": "schedule", "interval_seconds": 900}
    assert watch["filter"] == {}
    row = agent_duties.get(watch["id"])
    from app.core import owner_agent

    # The duty belongs to the agent the host resolved, not to a model-sent id.
    assert row["agent_id"] == owner_agent.local_active()["id"] and row["model"] == "haiku"
    assert row["instruction"] == "Draft replies and flag refunds"
    assert "capabilities" not in row  # Stored once, on the watch row.
    assert watch["permissions"] == {
        "tools": [], "read_only": True, "capabilities": ["mail.draft", "mail.read"],
    }
    # The old money fields INBOX still sends are ignored: the column holds only
    # the run's reservation estimate, and no watch or duty budget is listed.
    assert row["per_run_cap_usd"] == duty_runs.WORK_RESERVE_USD and row["task_id"] is None
    assert watch["daily_budget_usd"] == store.LEGACY_DAILY_BUDGET_USD
    listed = next(r for r in watches.panel_rows() if r["id"] == watch["id"])
    assert "daily_budget_usd" not in listed and "per_run_cap_usd" not in listed["duty"]
    assert listed["duty"]["instruction"] == "Draft replies and flag refunds"
    assert listed["permissions"]["capabilities"] == ["mail.draft", "mail.read"]


async def test_a_duty_approved_as_the_agent_is_retired_is_not_created(
    owner: dict[str, Any], monkeypatch: MonkeyPatch, chat: dict[str, Any]
) -> None:
    """The owner says yes on the card in one tab while retiring in another: the
    retire commits after the agent was checked and before the insert."""
    from app.core import owner_agent
    from app.db import owner_agents

    agent = owner_agent.local_active()
    answer(monkeypatch, PermissionResultAllow())
    real = watches._create_local

    def retired_first(*args: Any, **kwargs: Any) -> str:
        assert owner_agents.retire(agent["id"], owner_agent.RETIRED_REASON) is not None
        return real(*args, **kwargs)

    monkeypatch.setattr(watches, "_create_local", retired_first)
    with pytest.raises(ValueError, match=agent_duties.AGENT_GONE):
        await watches.create_from_conversation(chat["id"], duty(capabilities=[]))
    assert store.list_watches() == []
    assert agent_duties.brief_watch_id(agent["id"]) is None


def test_capabilities_are_checked_against_the_vocabulary() -> None:
    assert duty_capabilities.validate(["web.search", "files", "web.search"]) == [
        "files", "web.search",
    ]
    with pytest.raises(ValueError, match="Unknown duty capability: gmail_invoke"):
        duty_capabilities.validate(["gmail_invoke"])
    # Every capability that sends model-chosen text out is refused next to
    # mail, calendar or Drive, with the way out: two duties.
    for data in ("mail.read", "mail.draft", "calendar.read", "drive.read"):
        for outward in ("web.fetch", "web.search", "github.read"):
            with pytest.raises(ValueError, match=rf"cannot also search the web.*\({outward}\).*two duties"):
                duty_capabilities.validate([data, outward])
    assert duty_capabilities.validate(["files", "web.search", "github.read"]) == [
        "files", "github.read", "web.search"]


def test_creation_and_the_ceiling_share_one_vocabulary(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import session_modes

    # Every name the ceiling knows has plain words, and nothing else does.
    assert set(duty_capabilities.WORDS) == set(session_modes.WORK_CAPABILITY_TOOLS)
    assert duty_capabilities.CAPABILITIES == tuple(session_modes.WORK_CAPABILITY_TOOLS)
    # The creation check IS the ceiling's: a rule added there applies here too.
    monkeypatch.setattr(session_modes, "WORK_MAIL_EXCLUDES", frozenset({"web.fetch"}))
    assert duty_capabilities.validate(["mail.read", "web.search"]) == ["mail.read", "web.search"]
    with pytest.raises(ValueError, match="cannot also search the web"):
        duty_capabilities.validate(["mail.read", "web.fetch"])


@pytest.mark.parametrize(("changes", "message"), [
    ({"capabilities": ["mail.read", "web.fetch"]}, "cannot also search the web"),
    ({"capabilities": ["drive.read", "web.search"]}, "Split the work into two duties"),
    ({"capabilities": ["send_email"]}, "Unknown duty capability"),
    ({"model": "not-a-real-model"}, "not a model this install offers"),
    ({"model": ""}, "one model"),
    ({"instruction": "x" * (watches.INSTRUCTION_MAX + 1)}, "printable characters"),
    ({"agent_id": ""}, "agent_id"),
    ({"agent_id": "someone-else"}, "your own agent"),
])
def test_duty_fields_are_validated(
    owner: dict[str, Any], chat: dict[str, Any], changes: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        watches.prepare(chat["id"], duty(**changes))


@pytest.mark.parametrize(("data", "message"), [
    # An object is not stringified into an instruction.
    (duty(instruction={"text": "Draft replies"}), "instruction must be 1-4000 printable"),
    (duty(instruction="Draft replies\x7f"), "instruction must be 1-4000 printable"),
    # A non-string provider id is refused before model normalisation sees it.
    (duty(provider_id=7), "provider_id must be a provider id"),
    # Any duty key on an alert is refused, even an empty one.
    (dict(INBOX, action="alert", duty={}), "only for action work"),
    (dict(INBOX, action="alert", duty=None), "only for action work"),
])
def test_duty_input_contract_is_enforced(
    owner: dict[str, Any], chat: dict[str, Any], data: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        watches.prepare(chat["id"], data)


def test_duty_cannot_be_placed_elsewhere_or_moved(owner: dict[str, Any], chat: dict[str, Any]) -> None:
    from app.core import watch_placement

    with pytest.raises(ValueError, match="leave worker_id out"):
        watches.prepare(chat["id"], dict(INBOX, worker_id="another-worker"))
    with pytest.raises(ValueError, match="permissions"):
        watches.prepare(chat["id"], dict(INBOX, permissions={"tools": ["WebSearch"]}))
    row = watches.prepare(chat["id"], INBOX)
    # A peer validating a move, a remote create or an import goes through
    # execution_row: a row carrying a capability grant is refused outright,
    # whatever its action, so no peer can bring in or widen a grant...
    for action in ("work", "alert"):
        with pytest.raises(ValueError, match="read-only ceiling"):
            watch_placement.execution_row(dict(row, action=action))
    # ...and a work row without one is still refused: a duty never moves.
    with pytest.raises(ValueError, match="cannot move"):
        watch_placement.execution_row(dict(row, permissions={"tools": [], "read_only": True}))
    # A caller can never pass the grant in by a side door.
    with pytest.raises(ValueError, match="read-only"):
        watches.prepare(chat["id"], dict(INBOX, permissions={"capabilities": ["files"]}))
    with pytest.raises(ValueError, match="only for action work"):
        watches.prepare(chat["id"], dict(INBOX, action="alert"))


@pytest.mark.asyncio
async def test_move_of_a_duty_is_refused(
    owner: dict[str, Any], monkeypatch: MonkeyPatch, chat: dict[str, Any]
) -> None:
    answer(monkeypatch, PermissionResultAllow())
    watch = (await watches.create_from_conversation(chat["id"], INBOX))["watch"]
    with pytest.raises(ValueError, match="cannot move"):
        await watches.create_from_conversation(
            chat["id"], {"move_watch_id": watch["id"], "worker_id": "another-worker"}
        )


@pytest.mark.asyncio
async def test_replace_stops_the_old_watch_only_after_yes(
    owner: dict[str, Any], monkeypatch: MonkeyPatch, chat: dict[str, Any]
) -> None:
    old = make_watch(owner, description="the old inbox check")
    request = answer(monkeypatch, PermissionResultDeny(message="No"))
    with pytest.raises(PermissionError):
        await watches.create_from_conversation(chat["id"], dict(INBOX, replace_watch_id=old["id"]))
    assert [(w["id"], w["status"]) for w in store.list_watches()] == [(old["id"], "active")]
    assert request.call_args.kwargs["description"].startswith(
        "Replace an existing watch with this: Every 15 minutes, run a duty"
    )
    assert 'It replaces "the old inbox check".' in request.call_args.kwargs["description"]

    async def still_active(**kwargs: Any) -> Any:
        assert store.get(old["id"])["status"] == "active"
        return PermissionResultAllow()

    request.side_effect = still_active
    result = await watches.create_from_conversation(
        chat["id"], dict(INBOX, replace_watch_id=old["id"])
    )
    assert request.await_count == 2
    assert store.get(old["id"])["status"] == "stopped"
    assert result["watch"]["status"] == "active" and result["watch"]["action"] == "work"
    assert result["confirmation"].startswith('Replaced "the old inbox check"')
    with pytest.raises(ValueError, match="already stopped"):
        await watches.create_from_conversation(chat["id"], dict(INBOX, replace_watch_id=old["id"]))


@pytest.mark.asyncio
async def test_duty_skips_the_creating_chat_settled_notice(
    owner: dict[str, Any], monkeypatch: MonkeyPatch, chat: dict[str, Any]
) -> None:
    answer(monkeypatch, PermissionResultAllow())
    later = (store.now().replace(year=store.now().year + 1)).isoformat()
    data = dict(INBOX, source={"kind": "schedule", "interval_seconds": 900, "starts_at": later})
    watch = (await watches.create_from_conversation(chat["id"], data))["watch"]
    alert = make_watch(owner, source=data["source"])
    # The owner can't settle the agent's conversation (its writers refuse it);
    # a settle replicated from an older peer still can, so write that state.
    from app.db.base import get_db

    with get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET is_active=FALSE WHERE id=%s", (chat["id"],))
    database.set_session_active(owner["id"], False)
    await manager.WatchManager().run_once()
    assert notifications.get_notification("admin", "watch-survives-" + watch["id"]) is None
    assert not store.get(watch["id"])["creator_notified"]
    assert notifications.get_notification("admin", "watch-survives-" + alert["id"])


def _admit_work_event(watch: dict[str, Any]) -> dict[str, Any]:
    """An admitted event on the work route, in the dedicated session the run
    engine's creation path makes (the run engine itself is another slice)."""
    import json
    import uuid
    from datetime import timedelta

    from app.core.session_modes import work_session_id
    from app.db.base import get_db

    event_id = str(uuid.uuid4())
    sid = work_session_id(event_id)
    database.create_session(sid, watch["agent_id"], title="Duty", mode="chat", is_active=True,
                            target_instance_id=watch["worker_id"],
                            work_session={"watch_id": watch["id"], "event_id": event_id})
    with get_db() as conn:
        conn.cursor().execute(
            "INSERT INTO watch_events (id,watch_id,event_key,payload,status,route,session_id,"
            "deadline_at,admitted_at) VALUES (%s,%s,%s,%s,'admitted',%s,%s,%s,NOW())",
            (event_id, watch["id"], "seam", json.dumps({}), watches.ACTION_WORK, sid,
             store.now() + timedelta(minutes=10)),
        )
    return next(e for e in store.events(watch["id"]) if e["id"] == event_id)


def _set_permissions(watch_id: str, permissions: dict[str, Any]) -> dict[str, Any]:
    import json

    from app.db.base import get_db

    with get_db() as conn:
        conn.cursor().execute(
            "UPDATE watches SET permissions=%s WHERE id=%s", (json.dumps(permissions), watch_id),
        )
    return store.get(watch_id)


@pytest.mark.asyncio
async def test_the_ceiling_sees_exactly_the_capabilities_the_owner_confirmed(
    owner: dict[str, Any], monkeypatch: MonkeyPatch, chat: dict[str, Any]
) -> None:
    """The seam between duty creation and the work-run ceiling (#2261)."""
    request = answer(monkeypatch, PermissionResultAllow())
    created = (await watches.create_from_conversation(chat["id"], INBOX))["watch"]
    confirmed = ["mail.draft", "mail.read"]
    assert "It may read mail and write drafts." in request.call_args.kwargs["title"]
    watch = store.get(created["id"])
    event = _admit_work_event(watch)

    meta = watches.metadata(watch, event)
    assert meta["action"] == watches.ACTION_WORK and meta["read_only"] is False
    assert meta["capabilities"] == confirmed
    allowed_watch, _ = watches.assert_allowed(meta)
    assert allowed_watch["id"] == watch["id"]

    # The list removed by hand: the ceiling cannot vouch for the run.
    bare = _set_permissions(watch["id"], {"tools": [], "read_only": True})
    with pytest.raises(ValueError, match="list of capability names"):
        watches.assert_allowed(watches.metadata(bare, event))
    # Widened by hand: the run issued with the confirmed list is refused...
    _set_permissions(watch["id"], {**watch["permissions"], "capabilities": [*confirmed, "files"]})
    with pytest.raises(ValueError, match="no longer admitted"):
        watches.assert_allowed(meta)
    # ...and a widening the vocabulary forbids is refused however it is issued.
    fetch = _set_permissions(
        watch["id"], {**watch["permissions"], "capabilities": [*confirmed, "web.fetch"]}
    )
    with pytest.raises(ValueError, match="cannot also search the web"):
        watches.assert_allowed(watches.metadata(fetch, event))
