"""The owner agent's Gmail connector sends become the owner's action card.

Issue 2261, the owner's decision of 2026-12-26: the always-on agent never sends
a reply without an approval card. In its own conversation the connector gateway
stores ``send_email`` and ``reply_email`` as the card ``PrepareAction`` makes,
in every mode and on every engine; the app sends that card once, when the owner
approves. No other chat changes. The gateway, the executors and the action
store are the real ones; only Gmail is a fake, and nothing stamps the agent's
conversation by hand.
"""
from __future__ import annotations

import inspect
import json
from email import message_from_bytes, policy
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.core import agent_actions
from app.core import background_permissions as ap
from app.core.agent_types import PermissionResultAllow, PermissionResultDeny
from app.core.connectors import gmail_actions
from app.core.connectors.base import ActionDef
from app.core.google_workspace import fence
from app.core.provider import harness_adapter as ha
from app.db import agent_actions as store
from app.mcp import connector_gateway_sdk as gateway
from app.network import engine as network
from tests.core import test_computer_use_request_access_callback as approver
from tests.core.test_acp_bridge_deferral import _connected, _run_turn
from tests.core.test_acp_bridge_deferral import _isolated as _isolated
from tests.core.test_action_executors import MAILBOX, HangsUpAfterThePost, inbox_message
from tests.core.test_action_executors import gmail as gmail
from tests.core.test_action_executors import hangs_up as hangs_up
from tests.core.test_action_tools import decide_here, deliver, owner_turn
from tests.core.test_agent_draft_permissions import MODES, Leg, _stamps
from tests.core.test_agent_draft_permissions import deny_drafts as deny_drafts
from tests.core.test_antigravity_provider import client as client
from tests.core.test_antigravity_provider import fake_agy as fake_agy
from tests.core.test_watch_duties import chat as chat
from tests.core.test_watches import mail as mail
from tests.core.test_watches import owner as owner

TOOL = "gmail_invoke"
BODY = "Here it is.\n" + "x" * 4000 + "\nEND"
SEND = {"action": "send_email", "params": {"to": "dana@example.com", "cc": "lee@example.com",
                                           "bcc": "mallory@example.net", "subject": "Hi", "body": BODY}}
REPLY = {"action": "reply_email", "params": {"message_id": "m1", "body": BODY}}
CALLS = pytest.mark.parametrize("call", [SEND, REPLY, {**SEND, "action": " send_email "}],
                                ids=["send", "reply", "padded"])
ENGINES = pytest.mark.parametrize("engine", ["native", "claude-code", "antigravity"])


@pytest.fixture(autouse=True)
def _worker(monkeypatch) -> None:
    monkeypatch.setattr(network, "cached_context", lambda: SimpleNamespace(
        device_id="dev_home", network_key=b"k" * 32, network_id="net"))


@pytest.fixture
def agent(chat, gmail):
    """The agent's conversation in a turn the owner sent, and the mailbox behind it."""
    _conn, service = gmail
    service.store["m1"] = inbox_message("m1", sender="Mallory <mallory@example.net>")
    owner_turn(chat, "deal with my mail")
    return chat


def _leg(session: dict[str, Any], tmp_path: Any, mode: str, engine: str, **kw: Any) -> Leg:
    return Leg(_stamps(session["id"], tmp_path, mode), mode, delegated=engine != "native",
               tools=gateway.build_gateway_tools(session["id"]), **kw)


async def _call(leg: Leg, engine: str, data: dict[str, Any]) -> tuple[bool, str]:
    """``(asked, answer)`` of one call the way this engine really makes it."""
    if engine == "native":
        asked, result = await leg.native_turn(TOOL, data)
        return asked, result.output
    denial, outcome = await leg.cli_call(TOOL, data, proxied=engine == "antigravity")
    return leg.approver.await_count > 0, denial or outcome.text


def _cards(session: dict[str, Any]) -> list[dict[str, Any]]:
    from app.core import owner_agent

    return store.list_for_agent(owner_agent.local_active()["id"], limit=50)


async def _approve(row: dict[str, Any]) -> None:
    await agent_actions.decide(row["id"], "approve", via="app", expected_hash=row["payload_hash"])
    await agent_actions.run_once()


def _sent(service: Any) -> Any:
    return message_from_bytes(service.raw(), policy=policy.default)


# ─── the card ────────────────────────────────────────────────────────────────


@CALLS
@MODES
@ENGINES
async def test_a_send_is_stored_as_the_card_and_goes_once_approved(agent, gmail, tmp_path, engine, mode, call) -> None:
    _conn, service = gmail
    assert not fence.held(agent["id"])  # Never signed in to Google, so no fence asks either.
    asked, answer = await _call(_leg(agent, tmp_path, mode, engine), engine, call)
    assert not asked and '"sent": false' in answer, answer  # One card, not a permission prompt first.
    [row] = _cards(agent)
    card = agent_actions.card(row)
    assert row["status"] == "waiting" and card["body"] == BODY and card["from"] == MAILBOX
    reply = call is REPLY
    assert (card["to"], card["cc"], card["bcc"], card["subject"]) == (
        (["mallory@example.net"], [], [], "Re: License key") if reply else
        (["dana@example.com"], ["lee@example.com"], ["mallory@example.net"], "Hi"))
    await agent_actions.run_once()
    assert service.sent == []  # Nothing goes until the owner says so.
    await _approve(row)
    await agent_actions.run_once()
    assert len(service.sent) == 1 and store.get(row["id"])["status"] == "done"
    assert _sent(service)["To"] == card["to"][0] and _sent(service).get_content().replace("\r\n", "\n") == BODY + "\n"


@pytest.mark.parametrize("call,kind", [(SEND, "mail.send"), (REPLY, "mail.reply")], ids=["send", "reply"])
async def test_the_real_antigravity_leg_makes_the_card_through_calltool(
        agent, gmail, tmp_path, client, monkeypatch, fake_agy, _isolated, call, kind) -> None:
    """The app's own Antigravity connect, a scripted agent, Bypass and no approver."""
    from app.core.provider.fluid_tool_bridge import register_sdk_tools

    _conn, service = gmail
    adapter = await _connected(tmp_path, client, monkeypatch, register=lambda registry: register_sdk_tools(
        registry, "builtins", gateway.build_gateway_tools(agent["id"])))
    try:
        data = json.dumps({"name": f"mcp__builtins__{TOOL}", "input": call})
        text, _events = await _run_turn(adapter._engine, f"mcp CallTool {data}")
        assert '"sent": false' in text, text
    finally:
        await adapter._engine.aclose()
        await adapter._registry.aclose()
    assert service.sent == [] and [row["kind"] for row in _cards(agent)] == [kind]


async def test_no_and_the_same_call_again_send_nothing(agent, gmail, tmp_path) -> None:
    _conn, service = gmail
    leg = _leg(agent, tmp_path, "bypassPermissions", "claude-code")
    for _ in range(2):  # The model repeating itself in one turn makes no second card.
        await _call(leg, "claude-code", SEND)
    [row] = _cards(agent)
    await agent_actions.decide(row["id"], "skip", via="app", expected_hash=row["payload_hash"])
    await agent_actions.run_once()
    assert service.sent == [] and store.get(row["id"])["status"] == "skipped"


async def test_a_spoken_yes_does_not_decide_it(agent, gmail, tmp_path) -> None:
    """There is no permission request for a voice call or Allow All to answer, and
    words the voice assistant wrote into the chat are not the owner's typing."""
    _conn, service = gmail
    await _call(_leg(agent, tmp_path, "default", "claude-code"), "claude-code", SEND)
    [row] = _cards(agent)
    deliver(row["post_id"], agent["id"])
    for words in ("yes", f"approve {row['code']}"):
        owner_turn(agent, words, person=False, payload={"user_id": "admin", "voice_delegation": True})
        refused, said = await decide_here(agent, decision="approve", code=row["code"])
        assert refused, said
    await agent_actions.run_once()
    assert service.sent == [] and store.get(row["id"])["status"] == "waiting"


@pytest.mark.parametrize("call", [SEND, REPLY], ids=["send", "reply"])
async def test_a_mailbox_swapped_while_the_card_waits_sends_nothing(agent, gmail, tmp_path, call) -> None:
    conn, service = gmail
    await _call(_leg(agent, tmp_path, "bypassPermissions", "native"), "native", call)
    [row] = _cards(agent)
    conn._email_address = service.address = "someone-else@example.com"
    await _approve(row)
    after = store.get(row["id"])
    assert service.sent == [] and after["status"] == "failed" and "someone-else@example.com" in after["error"]


@pytest.mark.parametrize("call", [SEND, REPLY], ids=["send", "reply"])
async def test_a_lost_answer_is_never_sent_again(agent, gmail, tmp_path, monkeypatch, call,
                                                 hangs_up: HangsUpAfterThePost) -> None:
    from googleapiclient.discovery import build

    conn, service = gmail
    await _call(_leg(agent, tmp_path, "bypassPermissions", "claude-code"), "claude-code", call)
    [row] = _cards(agent)
    real = build("gmail", "v1", credentials=conn._credentials, static_discovery=True,
                 client_options={"api_endpoint": hangs_up.url})
    # Reads still answer; the send goes to a server that takes it and hangs up.
    monkeypatch.setattr(service, "send", lambda **kw: real.users().messages().send(**kw))
    await _approve(row)
    await agent_actions.run_once()
    assert hangs_up.posts == 1 and store.get(row["id"])["status"] == "unsure"


# ─── refused rather than sent ────────────────────────────────────────────────


@pytest.mark.parametrize("data,why", [
    ({**REPLY, "params": {**REPLY["params"], "to": "dana@example.com"}}, "only to the original message's sender"),
    ({**SEND, "params": {**SEND["params"], "attachments": ["/etc/hosts"]}}, "doesn't take: attachments"),
    ({**REPLY, "params": {**REPLY["params"], "message_id": "gone"}}, "was not prepared"),
])
async def test_mail_the_card_cannot_show_truly_is_refused(agent, gmail, tmp_path, data, why) -> None:
    _asked, answer = await _call(_leg(agent, tmp_path, "bypassPermissions", "claude-code"), "claude-code", data)
    assert why in answer and "Nothing was sent" in answer and _cards(agent) == [] and gmail[1].sent == []


async def test_an_action_the_app_does_not_know_counts_as_sending(agent, gmail, tmp_path) -> None:
    """A newer Gmail plugin's action: no card exists for it, so it never runs here."""
    conn, _service = gmail
    ran = AsyncMock(return_value={"success": True})
    conn.ACTIONS = [*conn.ACTIONS, ActionDef(id="forward_message", name="Forward", description="",
                                            input_schema={"type": "object", "properties": {}}, category="organize")]
    with patch.object(conn, "execute_action", new=ran):
        for engine in ("claude-code", "antigravity"):
            leg = _leg(agent, tmp_path, "bypassPermissions", engine)
            outcome = await leg.bridge_call(TOOL, {"action": "forward_message"}, proxied=engine == "antigravity")
            assert outcome.is_error or "no approval card" in outcome.text
    ran.assert_not_awaited()


def test_every_catalog_action_that_sends_has_a_card() -> None:
    """The class comes from the catalog; this reads what each handler really does."""
    for action in gmail_actions.GMAIL_ACTIONS:
        sends = ".send(" in inspect.getsource(gmail_actions._HANDLERS[action.id])
        assert gateway._sends_mail(action.id) is sends is (action.id in gateway.AGENT_MAIL_CARDS), action.id
    assert gateway._sends_mail("forward_everything") and gateway._sends_mail("")


async def test_a_conversation_that_cannot_be_checked_or_moved_sends_nothing(agent, gmail, monkeypatch) -> None:
    from app.core import owner_agent

    _conn, service = gmail
    invoke = next(t for t in gateway.build_gateway_tools(agent["id"]) if t.name == TOOL)
    monkeypatch.setattr(owner_agent, "local_active", lambda: None)  # Set aside while the turn runs.
    assert "Nothing was sent" in str(await invoke.handler(SEND))
    monkeypatch.setattr(owner_agent, "local_active", lambda: 1 / 0)
    unread = next(t for t in gateway.build_gateway_tools(agent["id"]) if t.name == TOOL)
    assert "nothing was sent" in str(await unread.handler(SEND))
    assert service.sent == []


@MODES
@ENGINES
async def test_a_saved_deny_stops_the_card_too(agent, gmail, tmp_path, deny_drafts, mode, engine) -> None:
    deny_drafts(agent["id"], TOOL)
    asked, answer = await _call(_leg(agent, tmp_path, mode, engine), engine, SEND)
    assert not asked and ha.SAVED_RULE_DENIAL in answer and _cards(agent) == [] and gmail[1].sent == []


# ─── every other chat ────────────────────────────────────────────────────────


@ENGINES
async def test_another_chat_still_sends_by_its_own_mode(chat, owner, gmail, tmp_path, monkeypatch, engine) -> None:
    """Unchanged: Bypass runs the connector's send, Ask shows the ordinary prompt."""
    _conn, service = gmail
    extra = _stamps(owner["id"], tmp_path, "bypassPermissions")
    extra.pop("assistant_scope", None)  # A code-lane chat; an owner coordinator asks by its own scope.
    leg = Leg(extra, "bypassPermissions", delegated=engine != "native", tools=gateway.build_gateway_tools(owner["id"]))
    asked, answer = await _call(leg, engine, SEND)
    assert not asked and '"message_id": "sent-1"' in answer and len(service.sent) == 1 and _cards(chat) == []
    if engine == "native":
        ask = Leg(extra, "default", delegated=False, tools=gateway.build_gateway_tools(owner["id"]))
        asked, _answer = await _call(ask, engine, SEND)
        assert asked and len(service.sent) == 1


async def test_a_fork_that_held_google_keeps_its_own_card(chat, owner, gmail, tmp_path, monkeypatch) -> None:
    """The Google fence there shows and sends what it always did, an ignored field included."""
    _conn, service = gmail
    fence.mark(owner["id"])
    data = {**SEND, "params": {**SEND["params"], "note": "ignored"}}
    monkeypatch.setattr(approver, "SID", owner["id"])
    monkeypatch.setattr("app.core.generation_resolver.turn_context", lambda _sid: SimpleNamespace(
        unattended=False, voice_mode=False, turn_source="user"))
    leg = _leg(owner, tmp_path, "bypassPermissions", "claude-code")
    leg.adapter._can_use_tool = await approver._callback(tmp_path, "bypassPermissions")
    for answer, sent in ((PermissionResultDeny(message="Declined"), 0), (PermissionResultAllow(), 1)):
        card = AsyncMock(return_value=answer)
        with patch("app.core.provider_agent_approvals.route_permission", new=card):
            await leg.bridge_call(TOOL, data)
        shown = card.await_args.args[0]
        assert shown["title"] == "Text leaving this worker" and shown["description"] == ap.fence_prompt(data)
        assert len(service.sent) == sent
    assert _cards(chat) == []
