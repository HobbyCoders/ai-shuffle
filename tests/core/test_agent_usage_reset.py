"""UseUsageReset: an agent spends a usage reset only on the owner's say-so and
only under 10% left (app/core/agent_usage_reset.py).

The provider calls, the CLI status and the owner's prompt are faked; the
messages, their provenance and the spent receipts are real rows.
"""
import asyncio
import json
import time
from datetime import UTC
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api import model_providers as providers_api
from app.api import usage as usage_api
from app.core import agent_usage_reset as aur
from app.core import claude_cli_status, model_override
from app.core.usage_limits import account_key_for
from app.db import turns
from app.db.base import get_db

CLAUDE = frozenset({"claude"})
CHATGPT = frozenset({"chatgpt"})
CLI = SimpleNamespace(signed_in=True, org_id="org-1", email="owner@example.invalid")


# ---------------------------------------------------------------------------
# What counts as asking
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text, kinds", [
    ("use a claude reset", CLAUDE),
    ("Go ahead and use one of my banked Codex resets.", CHATGPT),
    ("ok, use a Claude Code usage reset now", CLAUDE),
    ("Use a reset on Claude and keep going", CLAUDE),
    ("If usage is below 10% use a ChatGPT reset", CHATGPT),
    ("Use a Claude reset if my usage is under 10%, then continue with the task.", CLAUDE),
    ("reset my claude usage", CLAUDE),
    ("use a claude and a codex reset", CLAUDE | CHATGPT),
    ("use a grok reset", frozenset({"grok"})),
])
def test_requests(text, kinds):
    assert aur.asked_for(text) == kinds


@pytest.mark.parametrize("text", [
    "fix the login page",
    "I want to allow my agents to use usage resets when I explicitly tell them to",
    "Use Claude to write the password reset page",
    "use the reset button on the claude page",
    "should I use a claude reset?", "Can you use a Claude reset?",
    "git reset the branch", "reset the claude form state",
    "> use a claude reset", "```\nuse a claude reset\n```", "\"use a claude reset\"", "“Use a Claude reset.”",
    "For the documentation, use this example: “Use a Claude reset.”",
    "Write this in the README:\nUse a Claude reset.",
    "If usage falls below 2% use a Claude reset", "If usage is below 50% use a Claude reset",
    "use a claude reset when the tests pass", "use a claude reset tomorrow",
    "Use a Claude reset. Actually no, don't use a reset.", "Use a Claude reset. Wait, hold off.",
    "don’t use a claude reset", "Never use my claude resets", "stop using claude resets",
    "use a reset", "Continue with Codex. Use a reset.", "use a weekly claude reset", "use two claude resets",
])
def test_anything_but_the_plain_request_is_not_one(text):
    assert aur.asked_for(text) == frozenset()


def test_what_follows_the_request_names_no_other_provider():
    # "... and continue with Codex" once allowed a ChatGPT reset as well.
    assert "chatgpt" not in aur.asked_for("Use a Claude reset and continue with Codex")


# ---------------------------------------------------------------------------
# The whole call
# ---------------------------------------------------------------------------

@pytest.fixture
def world(mock_db, monkeypatch):
    from app.db import database as db

    db.create_profile("agent", "Agent", None, {"model": "opus"})
    db.create_session(session_id="chat", profile_id="agent", title="Chat")
    state = SimpleNamespace(db=db, left={"seven_day": 4.0}, age=60, prompts=[], claims=[],
                            answer=model_override.APPROVED, result={"result": "reset", "cleared": ["seven_day"]})

    async def payload():
        stamp = int((time.time() - state.age) * 1000)
        return {
            "available": True, "windows": [], "accounts": [],
            "snapshots": [
                {"instance_id": "other", "account_key": "someone-else", "available": True,
                 "windows": [{"type": "seven_day", "utilization": 1.0, "observed_at": stamp}]},
                {"instance_id": "self", "account_key": account_key_for(CLI), "available": True,
                 "windows": [{"type": kind, "utilization": left, "resets_at": str(int(time.time()) + 9999),
                              "observed_at": stamp} for kind, left in state.left.items()]}],
            "providers": [{"provider_id": "gpt", "provider_type": "chatgpt", "status": "fresh", "fetched_at": stamp,
                           "windows": [{"type": kind, "utilization": 100 - left}
                                       for kind, left in state.left.items()]}],
        }

    async def cli(force=False):
        return CLI

    async def resets(_):
        return usage_api.ClaudeResetsResponse(account_key=account_key_for(CLI), weekly={
            "eligible": True, "at_limit": False, "exhausted": [], "grants": [
                {"id": "full", "label": "", "resets_total": 1, "resets_left": 1, "kind": "full", "paused": False,
                 "clears": ["five_hour", "seven_day"], "gives_back_weekly": False, "usable_now": True,
                 "use_requires_limit": False, "blocking": []},
                {"id": "week", "label": "", "resets_total": 1, "resets_left": 1, "kind": "weekly", "paused": False,
                 "clears": ["seven_day"], "gives_back_weekly": False, "usable_now": True,
                 "use_requires_limit": False, "blocking": []}]})

    async def claim(body, _):
        state.claims.append(body)
        if isinstance(state.result, Exception):
            raise state.result
        return usage_api.ClaudeWeeklyResetResponse(**{"cleared": [], **state.result})

    async def prompt(session_id, profile_id, **kwargs):
        state.prompts.append(kwargs)
        return state.answer

    monkeypatch.setattr(usage_api, "get_cached_usage_payload", payload)
    monkeypatch.setattr(usage_api, "get_claude_resets", resets)
    monkeypatch.setattr(usage_api, "claim_claude_weekly_reset", claim)
    monkeypatch.setattr(claude_cli_status, "get_status_async", cli)
    monkeypatch.setattr(model_override, "prompt_owner", prompt)
    return state


def _say(text, *, person=True, session="chat", hours_ago=0.0, state="completed", **payload):
    turn = turns.enqueue_turn(session, "user", prompt=text, profile_id="agent", person_entered=person,
                              payload={"user_id": "admin", **payload})
    with get_db() as conn:
        conn.cursor().execute("UPDATE turns SET state=%s WHERE id=%s", (state, turn["id"]))
        if hours_ago:
            from datetime import datetime, timedelta
            conn.cursor().execute("UPDATE turns SET created_at=%s WHERE id=%s",
                                  (datetime.now(UTC) - timedelta(hours=hours_ago), turn["id"]))
    return turn


async def _use(provider="claude"):
    return await aur.use_reset("chat", "agent", provider)


async def test_the_owners_message_spends_one_reset_without_a_prompt(world):
    _say("use a claude reset")
    done = await _use()
    assert done["used"] and done["allowed_by"] == "the owner's message"
    assert world.prompts == []
    # The narrowest grant that clears the low limit, on the account that was read.
    assert [(c.grant_id, c.account_key) for c in world.claims] == [("week", account_key_for(CLI))]


async def test_one_message_never_spends_two(world):
    _say("use a claude reset")
    await _use()
    world.answer = "the owner declined the reset."
    with pytest.raises(aur.Refused, match="declined"):
        await _use()
    assert len(world.prompts) == 1 and len(world.claims) == 1
    # A new message is a new request.
    _say("use another claude reset")
    assert (await _use())["used"] and len(world.claims) == 2


async def test_two_agents_at_once_share_the_one_allowance(world):
    _say("use a claude reset")
    world.answer = "the owner declined the reset."
    results = await asyncio.gather(_use(), _use(), return_exceptions=True)
    assert sorted(type(r).__name__ for r in results) == ["Refused", "dict"]
    assert len(world.claims) == 1


@pytest.mark.parametrize("left", [10.0, 45.0])
async def test_ten_percent_or_more_left_is_refused_even_when_told(world, left):
    _say("use a claude reset")
    world.left = {"seven_day": left}
    with pytest.raises(aur.Refused, match="less than 10%"):
        await _use()
    assert world.prompts == [] and world.claims == []


async def test_an_old_or_missing_reading_is_refused(world):
    _say("use a claude reset")
    world.age = aur.MAX_READING_AGE + 60
    with pytest.raises(aur.Refused, match="6 hours old"):
        await _use()
    world.left = {}
    with pytest.raises(aur.Refused, match="no usage reading"):
        await _use()
    assert world.claims == []


@pytest.mark.parametrize("setup", [
    lambda: None,                                                    # never mentioned
    lambda: _say("use a claude reset", person=False),                # an API key or preview link
    lambda: _say("use a claude reset", hours_ago=25),                # too old
    lambda: _say("use a codex reset"),                               # another subscription
    lambda: _say("use a reset"),                                     # names no subscription
    lambda: (_say("use a claude reset", hours_ago=1), _say("Hold off on that for now")),  # any later message
    lambda: (_say("use a claude reset", hours_ago=1), _say("wait, don't", state="queued")),  # not delivered yet
    lambda: _say("use a claude reset", state="queued"),
    lambda: _say("use a claude reset", user_id="paired:someone"),    # a device that does not own the install
    lambda: _say("use a claude reset", forwarded_by_device="dev-2"),  # another worker's word for it
    lambda: _say("use a claude reset", question_request_id="q1"),    # an option the agent wrote
])
async def test_without_the_owners_request_the_owner_is_asked(world, setup):
    setup()
    world.answer = "the owner declined the reset."
    with pytest.raises(aur.Refused, match="No reset was used: the owner declined"):
        await _use()
    assert world.claims == [] and "4% of the weekly limit left" in world.prompts[0]["question"]
    # The percentage stays out of the input a later yes has to match.
    assert "%" not in json.dumps(world.prompts[0]["tool_input"])
    world.answer = model_override.APPROVED
    assert (await _use())["allowed_by"] == "the owner's yes on the prompt"


@pytest.mark.parametrize("keep", [False, True])
async def test_a_request_taken_back_from_the_queue_grants_nothing(world, keep):
    turn = turns.enqueue_turn("chat", "user", prompt="use a claude reset", profile_id="agent",
                              person_entered=True, payload={"user_id": "admin"})
    turns.remove_queued_turn(turn["id"], keep_unsent_words=keep)
    world.answer = "the owner declined the reset."
    with pytest.raises(aur.Refused, match="declined"):
        await _use()
    assert world.claims == []


async def test_a_task_reads_the_chat_it_works_for(world):
    world.db.create_session(session_id="task", profile_id="agent", title="Task", parent_session_id="chat",
                            is_worker=True)
    _say("use a claude reset")
    assert (await aur.use_reset("task", "agent", "claude"))["allowed_by"] == "the owner's message"


@pytest.mark.parametrize("tool, owner_card, allowed", [
    ("UsageReset", False, False), ("UsageReset", True, True), ("Bash", False, True)])
async def test_only_the_owners_own_card_approves_a_reset(world, tool, owner_card, allowed):
    from app.core.permission_handler import PERMISSION_KIND, PermissionHandler
    from app.db import interactions

    interactions.create_interaction("chat", PERMISSION_KIND, {
        "request_id": "r1", "tool_name": tool, "tool_input": {}, "profile_id": "agent"}, 300)
    handler = PermissionHandler()
    done = await handler.respond("r1", "chat", "allow", remember="session", owner_card=owner_card)
    assert bool(done.get("resolved")) is allowed
    if not allowed:
        # Left waiting for the owner; anyone in the chat may still say no.
        assert done["needs_card"] and (await handler.respond("r1", "chat", "deny"))["resolved"]


async def test_usage_is_read_again_after_the_prompt(world, monkeypatch):
    async def prompt(*_args, **_kwargs):
        world.left = {"seven_day": 100.0}  # reset elsewhere while the owner decided
        return model_override.APPROVED

    monkeypatch.setattr(model_override, "prompt_owner", prompt)
    with pytest.raises(aur.Refused, match="less than 10%"):
        await _use()
    assert world.claims == []


@pytest.mark.parametrize("result, spent", [
    ({"result": "not_limited"}, False),
    (HTTPException(409, "Sign in again."), False),
    (HTTPException(502, "unavailable"), True),
    ({"result": "unavailable", "reason": "reset_unconfirmed"}, True),
])
async def test_a_failed_claim_keeps_the_request_only_when_nothing_was_used(world, result, spent):
    _say("use a claude reset")
    world.result = result
    with pytest.raises(aur.Refused, match="did not confirm" if spent else "No reset was used"):
        await _use()
    world.result = {"result": "reset"}
    await _use()
    assert len(world.prompts) == (1 if spent else 0)


async def test_chatgpt_uses_the_credit_that_expires_first(world, monkeypatch):
    world.db.create_model_provider("gpt", "Work ChatGPT", "chatgpt", "https://example.invalid", models=[])
    used = []

    async def refresh(_target):
        return None

    async def listed(provider_id, token):
        return {"available_count": 3, "credits": [
            {"id": "never", "status": "available", "reset_type": "codex_rate_limits", "expires_at": None},
            {"id": "soon", "status": "available", "reset_type": "codex_rate_limits", "expires_at": 10},
            {"id": "gone", "status": "redeemed", "reset_type": "codex_rate_limits", "expires_at": 1}]}

    async def consume(provider_id, body, token):
        used.append((provider_id, body.credit_id))
        return {"outcome": "reset", "windows_reset": 1}

    monkeypatch.setattr(aur, "_refresh", refresh)
    monkeypatch.setattr(providers_api, "codex_rate_limit_reset_credits", listed)
    monkeypatch.setattr(providers_api, "codex_consume_rate_limit_reset_credit", consume)
    _say("use a codex reset")
    done = await _use("codex")
    assert used == [("gpt", "soon")] and done["resets_left"] == 1 and world.prompts == []
    # The prompt names the account.
    await _use("codex")
    assert "Work ChatGPT" in world.prompts[0]["question"]
    with pytest.raises(aur.Refused, match="no SuperGrok subscription is signed in"):
        await _use("grok")


async def test_a_reading_from_before_the_current_sign_in_does_not_count(world, monkeypatch):
    world.db.create_model_provider("gpt", "Work ChatGPT", "chatgpt", "https://example.invalid", models=[])

    async def refresh(_target):
        return None

    monkeypatch.setattr(aur, "_refresh", refresh)
    from app.db.model_providers import set_codex_token_bundle

    set_codex_token_bundle("gpt", access_token="enc:b", refresh_token="enc:b", account_id="account-b")
    _say("use a codex reset")
    with pytest.raises(aur.Refused, match="sign-in"):
        await _use("codex")
    assert world.prompts == [] and world.claims == []


def test_tool_is_registered_and_refuses_api_key_sessions():
    from app.core.background_permissions import LOW, TOOL_LEVELS
    from app.core.provider.fluid_tool_bridge import BUILTINS_RISK_MAP
    from app.mcp.builtin_tools import get_builtin_tool_names
    from tests.mcp.tool_helpers import builtin_tools_by_name, tool_result_json

    assert "mcp__builtins__UseUsageReset" in get_builtin_tool_names()
    # The handler asks by itself; no lane asks a second time.
    assert BUILTINS_RISK_MAP["UseUsageReset"] == "safe" and TOOL_LEVELS["UseUsageReset"] == LOW
    tool = builtin_tools_by_name("chat", is_admin=False)["UseUsageReset"]
    denied = tool_result_json(asyncio.run(tool.handler({"provider": "claude"})))
    assert denied["success"] is False and "owner" in denied["error"]
