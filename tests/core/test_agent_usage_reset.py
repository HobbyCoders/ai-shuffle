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

import httpx
import pytest
from fastapi import HTTPException

from app.api import model_providers as providers_api
from app.api import usage as usage_api
from app.core import agent_usage_reset as aur
from app.core import model_override, provider_usage
from app.core import owner_confirm as confirm
from app.core import permission_handler as ph
from app.core.usage_limits import account_key_for
from app.db import turns
from app.db.base import get_db
from tests.core import test_approval_pending_message_delivery as approval
from tests.core.test_approval_pending_message_delivery import (  # noqa: F401
    assistant_fixture,
    clean_confirm,
    home,
    no_connector_delivery,
    no_gateway_listener,
    no_push,
    quiet_scheduler,
    reset_backfill_memo_on_setup,
    reset_interaction_wait_state,
)

CLAUDE, CHATGPT = aur.CLAUDE, aur.CHATGPT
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
    ("use a grok reset", aur.GROK),
    ("Let's use a Claude reset.", CLAUDE), ("Let’s use a Claude reset, please!", CLAUDE),
    ("Yes, please use a Claude reset", CLAUDE), ("Yes. Use a Claude reset.", CLAUDE),
    ("Use a Claude reset please and keep going.", CLAUDE), ("Use a Claude reset. Keep going.", CLAUDE),
    ("Use a Claude reset if usage is less than 10%", CLAUDE),
    ("If usage is less than 10% left, use a Codex reset, then keep going.", CHATGPT),
    ("If usage is below 10 percent, then use a grok reset", aur.GROK),
    ("  Use a  Claude reset.\r\nKeep going with the task.\n", CLAUDE), ("ok\n\nuse a claude reset", CLAUDE),
    ("use\u00a0a claude reset", CLAUDE), ("Use a Claude reset. Then, continue.", CLAUDE),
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
    "'Use a Claude reset.'", "‘Use a Claude reset.’", "- use a claude reset",
    "If Claude usage is below 10%, use a ChatGPT reset.", "Use a Claude reset for Codex.",
    "Use one of my Claude and Codex resets.", "use a claude and a codex reset",
    "Use a Claude reset and continue with Codex",
    "use a reset", "Continue with Codex. Use a reset.", "use a weekly claude reset", "use two claude resets",
    # A name, a path or a list is not a sentence.
    "use-a-claude-reset", "reset.claude.usage", "reset-claude-usage", "reset_claude_usage", "use_a_claude_reset",
    "use.a.claude.reset", "Use-a claude reset", "use a claude-reset", "use a claude.reset", "reset claude-usage",
    "use a claude reset.md", "use-a-claude-reset.", "./use a claude reset", "use/a/claude/reset",
    "docs/use-a-claude-reset", "use,a,claude,reset", "use, a, claude, reset", "reset, claude, usage",
    "use a claude, reset", "use\na\nclaude\nreset", "reset\nclaude\nusage", "use. a. claude. reset.",
    "use\ta\tclaude\treset", "yes-use a claude reset", "use a claude reset,continue",
    "use a claude reset-and-continue", "use a claude reset.then.continue", "use a claude reset then keep-going",
    "use a claude reset, then,continue", "use a claude reset then, codex",
    "If usage is below .10% use a Claude reset", "use'a'claude'reset", "use\u200ba\u200bclaude\u200breset",
])
def test_anything_but_the_plain_request_is_not_one(text):
    assert aur.asked_for(text) is None


# ---------------------------------------------------------------------------
# The whole call
# ---------------------------------------------------------------------------

@pytest.fixture
def world(mock_db, monkeypatch):
    from app.db import database as db

    db.create_profile("agent", "Agent", None, {"model": "opus"})
    db.create_session(session_id="chat", profile_id="agent", title="Chat")
    state = SimpleNamespace(db=db, left={"seven_day": 4.0}, account=account_key_for(CLI), prompts=[], claims=[],
                            answer=model_override.APPROVED, result={"result": "reset", "cleared": ["seven_day"]}, used=None)

    async def resets(_):
        return usage_api.ClaudeResetsResponse(
            account_key=state.account,
            used_percent=state.used or {kind: 100 - left for kind, left in state.left.items()}, weekly={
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

    state.real = {name: getattr(usage_api, name) for name in ("get_claude_resets", "claim_claude_weekly_reset")}
    monkeypatch.setattr(usage_api, "get_claude_resets", resets)
    monkeypatch.setattr(usage_api, "claim_claude_weekly_reset", claim)
    state.real_prompt = model_override.prompt_owner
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


@pytest.mark.parametrize("used, shown", [
    (90.01, "9.99%"), (90.0001, "9.99%"), (90.05, "9.95%"), (96.0, "4%"), (99.99, "0.01%"),
    (90.0, None), (89.99, "10.01%"), (89.96, "10.04%"), (89.9999, "10%"),
    (90.00000000000001, None), (0.9 * 100 + 1e-13, None),  # 10% with floating point noise
])
async def test_the_limit_is_compared_unrounded(world, used, shown):
    _say("use a claude reset")
    world.used = {"seven_day": used}
    if used > 90.00001:
        assert (await _use())["before"] == f"{shown} of the weekly limit left"
        return
    with pytest.raises(aur.Refused) as refused:
        await _use()
    # What it says is left is never a figure the rule would have let through.
    assert str(refused.value) == (f"No reset was used: resets need less than 10% left, and Claude has "
                                  f"{shown or '10%'} of the weekly limit left.")
    assert world.prompts == [] and world.claims == []


async def test_no_figures_from_the_provider_is_refused(world):
    _say("use a claude reset")
    world.left = {}
    with pytest.raises(aur.Refused, match="no usage figures"):
        await _use()
    assert world.prompts == [] and world.claims == []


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
    lambda: _say("use a claude reset", user_id=None, words_by="admin"),  # what opened a worktree chat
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


@pytest.mark.parametrize("tool, owner_card, shown, allowed", [
    ("UsageReset", False, "Use it?", False), ("UsageReset", True, "Use it?", True),
    ("UsageReset", True, None, False),  # "Allow All" shows no card
    ("Bash", False, None, True)])
async def test_only_the_owners_own_card_approves_a_reset(world, tool, owner_card, shown, allowed):
    from app.core.permission_handler import PERMISSION_KIND, PermissionHandler
    from app.db import interactions

    interactions.create_interaction("chat", PERMISSION_KIND, {
        "request_id": "r1", "tool_name": tool, "tool_input": {}, "profile_id": "agent", "title": "Use it?"}, 300)
    handler = PermissionHandler()
    done = await handler.respond("r1", "chat", "allow", remember="session", owner_card=owner_card, shown_scope=shown)
    assert bool(done.get("resolved")) is allowed
    if not allowed:
        # Left waiting for the owner; anyone in the chat may still say no.
        assert done["needs_card"] and (await handler.respond("r1", "chat", "deny"))["resolved"]


@pytest.mark.parametrize("change, refusal", [
    ({"left": {"seven_day": 100.0}}, "less than 10%"),       # reset elsewhere while the owner decided
    ({"account": "account-b"}, "sign-in changed"),           # low as well, but not what they said yes for
])
async def test_the_provider_is_asked_again_after_a_yes_on_the_prompt(world, monkeypatch, change, refusal):
    async def prompt(*_args, **_kwargs):
        vars(world).update(change)
        return model_override.APPROVED

    monkeypatch.setattr(model_override, "prompt_owner", prompt)
    with pytest.raises(aur.Refused, match=refusal):
        await _use()
    assert world.claims == []


async def test_a_yes_after_the_call_was_let_go_is_only_for_the_account_it_showed(
        home, world, monkeypatch):  # noqa: F811
    """The real prompt in the owner agent's chat: another message lets the
    waiting call go, the owner approves the card later, the agent retries."""
    chat, _ = home
    monkeypatch.setattr(model_override, "prompt_owner", world.real_prompt)
    approval._steers(monkeypatch)

    async def approved_later():
        call = asyncio.create_task(aur.use_reset(chat, "assistant-agent", "claude"))
        [card] = await approval._pending(chat)
        await approval.owner_says(chat, "what is left to do?")
        with pytest.raises(aur.Refused, match="has not answered yet"):
            await asyncio.wait_for(call, 12)
        title = confirm.pending_requests(chat) and ph.permission_handler.get_pending_requests(chat)[0]["title"]
        assert (await ph.permission_handler.respond(
            card["request_id"], chat, "allow", owner_card=True, shown_scope=title))["resolved"]
        assert confirm.arm_pass(chat, approval._wakes(chat)[-1]["payload"], "wake")

    await approved_later()
    world.account = "account-b"  # low too
    retry = asyncio.create_task(aur.use_reset(chat, "assistant-agent", "claude"))
    [card] = await approval._pending(chat)  # asks again
    assert world.claims == [] and not retry.done()
    await approval.decide(chat, card, "deny")
    with pytest.raises(aur.Refused, match="declined"):
        await asyncio.wait_for(retry, 12)
    confirm.drop_passes(chat)

    await approved_later()
    await asyncio.wait_for(aur.use_reset(chat, "assistant-agent", "claude"), 12)
    assert [claim.account_key for claim in world.claims] == ["account-b"]


@pytest.mark.parametrize("result, spent", [
    ({"result": "not_limited"}, False),
    (HTTPException(409, "Sign in again."), False),
    (HTTPException(502, "unavailable"), True),
])
async def test_a_failed_claim_keeps_the_request_only_when_nothing_was_used(world, result, spent):
    _say("use a claude reset")
    world.result = result
    with pytest.raises(aur.Refused, match="did not confirm" if spent else "No reset was used"):
        await _use()
    world.result = {"result": "reset"}
    await _use()
    assert len(world.prompts) == (1 if spent else 0)


@pytest.fixture
def anthropic(world, monkeypatch):
    """The real Claude reads and claims against a fake Anthropic: ``program``
    is the reset it offers and ``reply`` what it answers a claim with."""
    from app.core import claude_cli_status
    from app.core import claude_rate_limit_resets as resets
    from app.core.usage_limits import usage_limits_monitor

    cli = SimpleNamespace(**vars(CLI), auth_method="claude.ai", config_dir="/cfg", cli_version="2.1.355", org_name=None)
    world.program, world.posts = "weekly", []

    def answer(request):
        if request.method == "POST":
            world.posts.append(json.loads(request.content))
            if isinstance(world.reply, Exception):
                raise world.reply
            return world.reply
        body = {"five_hour": {"utilization": 96.0}, "seven_day": {"utilization": 96.0}}
        if world.program == "weekly":
            body["cedar_ember"] = {"eligible": True, "grants": [
                {"id": "week", "resets_left": 3, "type": "weekly", "clears": ["seven_day"], "usable_now": True}]}
        else:
            body["juniper_tide"] = {"eligible": True, "available": True}
        return httpx.Response(200, json=body)

    async def status(force=False):
        return cli

    async def noted(*_args):
        return None

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    for name in ("get_claude_resets", "claim_claude_weekly_reset"):
        monkeypatch.setattr(usage_api, name, world.real[name])
    monkeypatch.setattr(claude_cli_status, "get_status_async", status)
    monkeypatch.setattr(resets, "read_cli_access_token", lambda _config_dir: "tok")
    monkeypatch.setattr(resets, "get_http_client", lambda: client)
    monkeypatch.setattr(usage_limits_monitor, "note_reset_and_broadcast", noted)
    return world


#: Answers that do not prove the reset is still there.
UNPROVEN = [
    httpx.Response(200, json={"result": "exploded"}), httpx.Response(200, json={"result": None}),
    httpx.Response(200, json={"error": {"type": "api_error"}}), httpx.Response(200, json={"result": ["reset"]}),
    httpx.Response(200, json={}), httpx.Response(200, json=[]), httpx.Response(200, text="<html>"),
    httpx.Response(200, content=b""), httpx.Response(204), httpx.Response(500, json={"result": "not_limited"}),
    httpx.Response(200, json={"result": "unavailable"}),
    httpx.ReadTimeout("slow"), httpx.RemoteProtocolError("cut"),
]


async def _claims_once(world, provider="claude"):
    """The unconfirmed claim is told as such, and a second call asks the owner."""
    world.answer = "the owner declined the reset."
    with pytest.raises(aur.Refused, match="may or may not have been used. Do not retry"):
        await _use(provider)
    with pytest.raises(aur.Refused, match="declined"):
        await _use(provider)
    assert len(world.posts) == 1 and len(world.prompts) == 1


@pytest.mark.parametrize("program", ["weekly", "session"])
@pytest.mark.parametrize("reply", UNPROVEN, ids=lambda r: repr(getattr(r, "content", r))[:40])
async def test_an_answer_that_proves_nothing_never_allows_a_second_claim(anthropic, program, reply):
    _say("use a claude reset")
    anthropic.program, anthropic.reply = program, reply
    await _claims_once(anthropic)


@pytest.mark.parametrize("program", ["weekly", "session"])
@pytest.mark.parametrize("answer", [
    {"result": "ineligible", "reason": "reset_unconfirmed"}, {"result": "already_used", "reason": ["paused"]},
    {"result": "unavailable", "reason": "reset_unconfirmed"}, {"result": "ineligible", "reason": "stamp_indeterminate"},
    {"result": "unavailable", "reason": "unavailable"}, {"result": "unavailable", "reason": "brand_new"},
    {"result": "ineligible", "reason": "brand_new"}, {"result": "reset", "reason": "reset_unconfirmed"},
])
async def test_a_claim_with_an_open_reason_is_unconfirmed(anthropic, program, answer):
    _say("use a claude reset")
    anthropic.program, anthropic.reply = program, httpx.Response(200, json=answer)
    await _claims_once(anthropic)


@pytest.mark.parametrize("program, reply", [
    *[(program, httpx.Response(200, json={"result": result}))
      for program in ("weekly", "session") for result in ("already_used", "not_limited", "ineligible")],
    ("weekly", httpx.Response(200, json={"result": "cooldown"})),
    ("weekly", httpx.Response(200, json={"result": "unavailable", "reason": "paused"})),
    # The 5-hour claim gives no reason today; one its status block uses would be a refusal.
    *[("session", httpx.Response(200, json={"result": "ineligible", "reason": reason}))
      for reason in (None, "not_at_wall", "weekly_limit", "extra_usage")],
    ("weekly", httpx.Response(429)), ("session", httpx.Response(401)),
])
async def test_an_answer_that_nothing_was_used_keeps_the_request(anthropic, program, reply):
    _say("use a claude reset")
    anthropic.program, anthropic.reply = program, reply
    with pytest.raises(aur.Refused, match="No reset was used"):
        await _use()
    anthropic.reply = httpx.Response(200, json={"result": "reset"})
    assert (await _use())["allowed_by"] == "the owner's message"
    assert len(anthropic.posts) == 2 and anthropic.prompts == []


@pytest.fixture
def chatgpt(world, monkeypatch):
    """A signed-in ChatGPT row whose provider answers for the token it is asked with."""
    from app.core import encryption

    world.db.create_model_provider("gpt", "Work ChatGPT", "chatgpt", "https://example.invalid", models=[])
    monkeypatch.setattr(encryption, "is_encryption_ready", lambda: True)
    monkeypatch.setattr(encryption, "decrypt_value", lambda value: value.removeprefix("enc:"))
    world.used, world.asked = {"token-a": 96, "token-b": 40}, []

    def sign_in(name):
        from app.db.model_providers import set_codex_token_bundle

        set_codex_token_bundle("gpt", access_token=f"enc:token-{name}", refresh_token="enc:r", account_id=name)

    class Client:
        async def get(self, url, *, headers, timeout, follow_redirects):
            token = headers["Authorization"].removeprefix("Bearer ")
            world.asked.append((url, token))
            return httpx.Response(200, json={"rate_limit": {"primary_window": {
                "used_percent": world.used[token], "limit_window_seconds": 604800, "reset_at": int(time.time()) + 999}}})

    async def listed(provider_id, token):
        return {"available_count": 3, "credits": [
            {"id": "never", "status": "available", "reset_type": "codex_rate_limits", "expires_at": None},
            {"id": "soon", "status": "available", "reset_type": "codex_rate_limits", "expires_at": 10},
            {"id": "gone", "status": "redeemed", "reset_type": "codex_rate_limits", "expires_at": 1}]}

    async def consume(provider_id, body, token):
        world.claims.append((provider_id, body.credit_id))
        return {"outcome": "reset", "windows_reset": 1}

    monkeypatch.setattr("app.core.http_client.get_http_client", Client)
    monkeypatch.setattr(providers_api, "codex_rate_limit_reset_credits", listed)
    monkeypatch.setattr(providers_api, "codex_consume_rate_limit_reset_credit", consume)
    world.sign_in = sign_in
    sign_in("a")
    return world


async def test_chatgpt_uses_the_credit_that_expires_first(chatgpt):
    _say("use a codex reset")
    done = await _use("codex")
    assert chatgpt.claims == [("gpt", "soon")] and done["resets_left"] == 1 and chatgpt.prompts == []
    # The prompt names the account.
    await _use("codex")
    assert "Work ChatGPT" in chatgpt.prompts[0]["question"]
    with pytest.raises(aur.Refused, match="no SuperGrok subscription is signed in"):
        await _use("grok")


@pytest.fixture
def credits(world, monkeypatch, request):
    """A signed-in ChatGPT or SuperGrok row against a fake provider; ``reply``
    is what it answers a claim with."""
    from app.core import encryption
    from app.db.model_providers import set_codex_token_bundle
    from tests.core.test_grok_rate_limit_resets import grpc_ok, token_msg, tokens_resp

    kind = request.param
    world.db.create_model_provider("sub", "Sub", kind, "https://example.invalid", models=[])
    monkeypatch.setattr(encryption, "is_encryption_ready", lambda: True)
    monkeypatch.setattr(encryption, "decrypt_value", lambda value: value.removeprefix("enc:"))
    set_codex_token_bundle("sub", access_token="enc:tok", refresh_token="enc:r", account_id="a", auth_mode=kind)
    world.kind, world.posts = kind, []

    def answer(request):
        path = request.url.path
        if path.endswith(("/consume", "/RedeemReset")):
            world.posts.append(path)
            if isinstance(world.reply, Exception):
                raise world.reply
            return world.reply
        if path.endswith("/GetRemainingResets"):
            return grpc_ok(tokens_resp(token_msg("credit", end=int(time.time()) + 9999)))
        if path.endswith("/rate-limit-reset-credits"):
            return httpx.Response(200, json={"available_count": 1, "credits": [
                {"id": "credit", "reset_type": "codex_rate_limits", "status": "available",
                 "granted_at": "2026-12-01T00:00:00Z", "expires_at": None}]})
        if kind == "grok":
            return httpx.Response(200, json={"config": {"creditUsagePercent": 96}})
        return httpx.Response(200, json={"rate_limit": {"primary_window": {
            "used_percent": 96, "limit_window_seconds": 604800, "reset_at": int(time.time()) + 999}}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    monkeypatch.setattr("app.core.http_client.get_http_client", lambda: client)
    return world


@pytest.mark.parametrize("credits", ["chatgpt", "grok"], indirect=True)
@pytest.mark.parametrize("reply", [
    *UNPROVEN, httpx.Response(200, json={"code": "brand_new"}), httpx.Response(200, json={"code": None}),
    httpx.Response(200, content=b"\x00\x00\x00\x00\x00"),  # a gRPC reply cut before its status
    httpx.Response(200, headers={"grpc-status": "13"}), httpx.Response(200, headers={"grpc-status": "?"}),
], ids=lambda r: repr(getattr(r, "content", r))[:40])
async def test_an_unproven_credit_claim_never_allows_a_second_one(credits, reply):
    _say(f"use a {credits.kind} reset")
    credits.reply = reply
    await _claims_once(credits, credits.kind)


@pytest.mark.parametrize("credits, reply", [
    *[("chatgpt", httpx.Response(200, json={"code": code}))
      for code in ("nothing_to_reset", "no_credit", "already_redeemed")],
    *[("grok", httpx.Response(200, headers={"grpc-status": code})) for code in ("5", "6", "9")],
], indirect=["credits"])
async def test_a_credit_answer_that_nothing_was_used_keeps_the_request(credits, reply):
    _say(f"use a {credits.kind} reset")
    credits.reply = reply
    for _ in range(2):
        with pytest.raises(aur.Refused, match="No reset was used"):
            await _use(credits.kind)
    assert len(credits.posts) == 2 and credits.prompts == []


async def test_a_stored_reading_of_the_previous_account_does_not_count(chatgpt):
    chatgpt.sign_in("b")
    # A turn of account A that ends after the switch still stores A's figures.
    chatgpt.db.upsert_provider_usage_snapshot(
        "gpt", "chatgpt", "pro", [{"type": "seven_day", "utilization": 96.0}], None, {}, int(time.time() * 1000) + 60000)
    _say("use a codex reset")
    with pytest.raises(aur.Refused, match="60% of the weekly limit left"):
        await _use("codex")
    assert [token for _url, token in chatgpt.asked] == ["token-b"] and chatgpt.claims == []


async def test_a_chatgpt_sign_in_replaced_during_the_prompt_is_refused(chatgpt, monkeypatch):
    async def prompt(*_args, **_kwargs):
        chatgpt.sign_in("b")
        return model_override.APPROVED

    monkeypatch.setattr(model_override, "prompt_owner", prompt)
    with pytest.raises(aur.Refused, match="sign-in changed"):
        await _use("codex")
    assert chatgpt.claims == []


async def test_supergrok_usage_is_read_with_the_given_sign_in():
    def handler(request):
        assert request.url.host == provider_usage.GROK_BILLING_HOST
        if request.headers["authorization"] != "Bearer good":
            return httpx.Response(401, json={})
        return httpx.Response(200, json={"config": {"creditUsagePercent": 93.5}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        windows, code = await provider_usage.read_subscription_now(False, "good", None, client=client)
        assert code == 200 and [(w["type"], w["utilization"]) for w in windows] == [("seven_day", 93.5)]
        assert await provider_usage.read_subscription_now(False, "old", None, client=client) == ([], 401)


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
