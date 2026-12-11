"""The Google fence (issue 2261, g-access): while the owner agent's
conversation holds Google's tools, every tool that could carry text out of the
worker asks the owner on EACH call, showing what would go, past Bypass, a
profile's allow rules and an earlier "always allow"; a turn nobody can answer
is refused. Built as an allowlist, so a tool nobody listed asks."""

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.core import background_permissions as ap
from app.core import generation_resolver
from app.core.agent_types import PermissionResultAllow, PermissionResultDeny
from app.core.google_workspace import tools as gtools
from app.core.provider import harness_adapter as ha
from app.core.provider.types import SessionOptions

CONVERSATION = "agent-conversation"
ROOT = os.path.abspath("agent-home")
SCOPE = {"session_id": CONVERSATION, "home_session_id": CONVERSATION, "roots": [ROOT], "cwd": ROOT}

OUTWARD = {
    "WebSearch": {"query": "dentist appointment owner@example.test"},
    "WebFetch": {"url": "https://example.test/?q=private"},
    "mcp__ai-tools__generateImage": {"prompt": "the meeting notes"},
    "mcp__some-plugin__post": {"text": "calendar entry"},
    "StartSession": {"prompt": "summarise the owner's mail"},
    "MessageSession": {"session": "x", "message": "a thread"},
    "HandOffSession": {"worker": "other"},
    "mcp__slack__slack_actions": {"text": "hi"},
    "Remember": {"fact": "mail text"},
}


def _spec(name, risk="safe"):
    from fluid.tools.registry import ToolSpec
    return ToolSpec(name=name, description="", input_schema={}, risk=risk)


@pytest.fixture
def fenced():
    gtools._FENCED.add(CONVERSATION)
    yield
    gtools._FENCED.discard(CONVERSATION)


def test_with_google_tools_present_every_outward_tool_asks_even_under_bypass(fenced):
    for name, data in OUTWARD.items():
        assert ap.needs_owner(name, data, SCOPE, spec_risk="safe", permission_mode="bypassPermissions"), name
        assert ap.needs_owner(f"mcp__fluid_bundled__{name}", data, SCOPE,
                              permission_mode="bypassPermissions"), name
    # A tool nobody listed asks too: the list is of tools allowed through.
    assert ap.needs_owner("mcp__brand-new__anything", {}, SCOPE, permission_mode="bypassPermissions")


def test_pre_approved_tools_and_the_status_tool_do_not_ask(fenced):
    for name in ("Read", "Grep", "Recall", "TodoWrite", gtools.STATUS_TOOL, "gmail_search_threads",
                 "calendar_list_events", "drive_search_files"):
        assert name in ap.GOOGLE_FENCE_PRE_APPROVED or name not in gtools.MODEL_TOOLS, name
    assert not ap.needs_owner(gtools.STATUS_TOOL, {}, SCOPE, permission_mode="bypassPermissions")
    assert not ap.needs_owner("gmail_search_threads", {"query": "in:inbox"}, SCOPE,
                              permission_mode="bypassPermissions")
    assert not ap.needs_owner("Read", {"file_path": os.path.join(ROOT, "notes.txt")}, SCOPE, permission_mode="bypassPermissions")
    # Writing a draft is not pre-approved: it asks.
    assert "gmail_create_draft" not in ap.GOOGLE_FENCE_PRE_APPROVED
    # No outward tool is pre-approved.
    assert not set(OUTWARD) & ap.GOOGLE_FENCE_PRE_APPROVED


def test_without_google_tools_nothing_changes():
    assert not gtools.fenced(CONVERSATION)
    assert not ap.needs_owner("WebSearch", OUTWARD["WebSearch"], SCOPE, spec_risk="safe",
                              permission_mode="bypassPermissions")
    assert not ap.google_fenced("WebFetch", SCOPE)


def test_offering_google_tools_fences_the_conversation_and_only_it(monkeypatch):
    from app.core import owner_agent

    monkeypatch.setattr(owner_agent, "is_conversation", lambda sid: sid == CONVERSATION)
    monkeypatch.setattr(gtools, "available", lambda caps: [])
    gtools.conversation_tools([], CONVERSATION, True)
    assert not gtools.fenced(CONVERSATION)  # no grant: nothing offered, nothing fenced
    monkeypatch.setattr(gtools, "available", lambda caps: ["gmail_search_threads"])
    try:
        gtools.conversation_tools([], CONVERSATION, True)
        assert gtools.fenced(CONVERSATION)
        gtools.conversation_tools([], "another-chat", True)
        assert not gtools.fenced("another-chat")
    finally:
        gtools._FENCED.discard(CONVERSATION)


def test_an_allow_rule_does_not_skip_the_ask_on_the_native_leg(fenced):
    from fluid.permissions.rules import Rule

    engine = ha._AssistantPermissionEngine(SCOPE, approval_policy="never_ask",
                                           rules=[Rule(tool="WebSearch", decision="allow")])
    assert engine.decide(_spec("WebSearch"), OUTWARD["WebSearch"]).decision == "ask"
    # "Always allow" remembered for the session does not lift it either.
    engine.allow_always("WebSearch")
    assert engine.decide(_spec("WebSearch"), OUTWARD["WebSearch"]).decision == "ask"
    # A deny rule still wins.
    denying = ha._AssistantPermissionEngine(SCOPE, approval_policy="never_ask",
                                            rules=[Rule(tool="WebSearch", decision="deny")])
    assert denying.decide(_spec("WebSearch"), OUTWARD["WebSearch"]).decision == "deny"


async def test_cli_leg_asks_at_the_tool_hook_past_bypass(fenced):
    adapter = ha.HarnessAdapter()
    adapter._options = SessionOptions(model="m", permission_mode="bypassPermissions",
                                      extra={"assistant_scope": SCOPE})
    adapter._can_use_tool = AsyncMock(return_value=PermissionResultDeny(message="Declined by the owner"))
    policy = adapter._delegated_policy_with_saved_rules(None)
    assert await policy("WebSearch", OUTWARD["WebSearch"]) == "Declined by the owner"
    assert adapter._can_use_tool.await_args.args[2].assistant_owner is True


def _bind(unattended, source):
    generation_resolver._TURN_CONTEXTS[SID] = generation_resolver.RunContext(
        session_id=SID, unattended=unattended, turn_source=source)


SID = "cu-callback"  # the session the approver test helper builds


@pytest.fixture
def fenced_callback_session():
    gtools._FENCED.add(SID)
    yield
    gtools._FENCED.discard(SID)
    generation_resolver._TURN_CONTEXTS.pop(SID, None)


async def test_the_approver_asks_each_call_shows_the_text_and_ignores_saved_rules(tmp_path,
                                                                                 fenced_callback_session):
    from tests.core.test_computer_use_request_access_callback import _callback

    callback = await _callback(tmp_path, "bypassPermissions")
    _bind(False, "user")
    prompt = AsyncMock(return_value=PermissionResultDeny(message="Declined"))
    owner_call = SimpleNamespace(tool_use_id="t", agent_id=None, assistant_owner=True)
    with patch("app.core.provider_agent_approvals.route_permission", new=prompt):
        result = await callback("WebSearch", OUTWARD["WebSearch"], owner_call)
        assert isinstance(result, PermissionResultDeny)  # denied: nothing is sent
        request = prompt.await_args.args[0]
        assert request["skip_saved_rules"] is True
        assert ap.GOOGLE_FENCE_REASON in request["description"]
        assert "dentist appointment owner@example.test" in request["description"]
        # Each call asks again, even after a yes.
        prompt.reset_mock()
        prompt.return_value = PermissionResultAllow()
        assert isinstance(await callback("WebSearch", OUTWARD["WebSearch"], owner_call), PermissionResultAllow)
        assert isinstance(await callback("WebSearch", OUTWARD["WebSearch"], owner_call), PermissionResultAllow)
        assert prompt.await_count == 2


@pytest.mark.parametrize("unattended,source", [(True, "wakeup"), (True, "automation"), (True, None)])
async def test_a_turn_nobody_can_answer_is_refused_not_waited_on(tmp_path, fenced_callback_session,
                                                                 unattended, source):
    from tests.core.test_computer_use_request_access_callback import _callback

    callback = await _callback(tmp_path, "bypassPermissions")
    _bind(unattended, source)
    prompt = AsyncMock(side_effect=AssertionError("nobody can answer: never asked"))
    with patch("app.core.provider_agent_approvals.route_permission", new=prompt):
        result = await callback("StartSession", OUTWARD["StartSession"],
                                SimpleNamespace(tool_use_id="t", agent_id=None, assistant_owner=True))
    assert isinstance(result, PermissionResultDeny) and result.message == ap.GOOGLE_FENCE_NO_OWNER


def test_outgoing_text_is_the_whole_input_truncated():
    text = ap.outgoing_text({"query": "x" * 5000})
    assert text.endswith("[...]") and len(text) <= ap.FENCE_TEXT_LIMIT + 10
    assert '"query"' in ap.outgoing_text({"query": "short"})
