"""An agent spending one of the owner's subscription usage resets.

``UseUsageReset`` (``app.mcp.builtin_tools``) lets an agent use a banked Claude,
ChatGPT/Codex or SuperGrok reset. A spent reset cannot be given back, so the
host checks two owner rules itself and never takes the agent's word:

1. **Low usage.** A limit the reset clears has less than :data:`LOW_PERCENT`
   left. The app asks the provider at that moment, with the sign-in the claim
   will use (:func:`_read`). The usage panel's stored figures are not enough:
   they can be old, or reported by a turn that ran on the previous account.
   After a yes on the prompt it asks again: the limit may have refilled, and
   the account must still be the one the owner said yes for.
2. **The owner said so.** The newest message in this chat, or in the chat whose
   task it is, is the request and nothing else (:func:`asked_for`), names the
   provider, is under :data:`MESSAGE_AGE` old, and was typed here by the
   install owner (``action_tools._typed_by_owner``: never an API key, a preview
   link, a device that does not own the install, the voice model, a peer or a
   picked question-card option). Any later message ends it. One message allows
   one reset per provider: the spend is recorded under a fixed id before the
   claim is sent, so a retry, a restart or two agents at once cannot spend a
   second one.
   Anything else asks the owner on a permission prompt, in every mode and past
   every saved rule, and only the install owner's own tap can approve it
   (``permission_handler.OWNER_CARD_TOOLS``). The wording check is strict on
   purpose: a miss costs the owner one click, a false match costs a reset.

The claims themselves are the ones Settings > Usage makes.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
from fastapi import HTTPException

from app.db.async_database import run_sync

logger = logging.getLogger(__name__)

LOW_PERCENT = 10.0
#: Decimals kept of a percentage: enough to compare it as the provider reported
#: it, few enough that floating point noise cannot put 10% under 10%.
_DECIMALS = 6
MESSAGE_AGE = 24 * 3600

#: The pseudo-tool the owner's prompt is raised under.
PROMPT_TOOL = "UsageReset"
#: ``pending_interactions`` kind of a message's spent allowance.
SPENT_KIND = "usage_reset_spent"

CLAUDE, CHATGPT, GROK = "claude", "chatgpt", "grok"
_KIND_LABELS = {CLAUDE: "Claude", CHATGPT: "ChatGPT", GROK: "SuperGrok"}
_KIND_WORDS = {
    CLAUDE: frozenset({"claude", "anthropic"}),
    CHATGPT: frozenset({"chatgpt", "codex", "openai", "gpt"}),
    GROK: frozenset({"grok", "supergrok", "xai"}),
}
_WINDOW_LABELS = {
    "five_hour": "5-hour limit",
    "seven_day": "weekly limit",
    "seven_day_overage_included": "weekly Fable limit",
    "seven_day_opus": "weekly Opus limit",
    "seven_day_sonnet": "weekly Sonnet limit",
}
#: What a Claude grant clears when it does not list its windows.
_GRANT_WINDOWS = {
    "session": ("five_hour",),
    "weekly": ("seven_day",),
    "fable": ("seven_day_overage_included",),
    "full": ("five_hour", "seven_day"),
}


class Refused(Exception):
    """No reset was used; the message says why."""


@dataclass(frozen=True)
class Target:
    """The subscription a reset is for (``provider_id`` None = Claude Code)."""
    kind: str
    label: str
    provider_id: str | None = None


@dataclass(frozen=True)
class Reading:
    """What the provider itself reported just now: percent left per limit, an
    opaque key of the sign-in it was read with, and Claude's reset status."""
    left: dict[str, float]
    account: str
    status: Any = None


# ---------------------------------------------------------------------------
# The owner's words
# ---------------------------------------------------------------------------

#: Between two parts of the request: a space or a new line, after a comma or a
#: sentence end. Inside a part every word follows ONE SPACE, so that a file name,
#: a path, a list or a column of words never reads as the sentence it spells.
_SEP = r"(?:,|[.!]+)?[ \n]+"
_KIND = "(?:" + "|".join(sorted(word for words in _KIND_WORDS.values() for word in words)) + ")(?: code)?"
_LEAD = (
    rf"(?:(?:ok|okay|yes|yeah|yep|sure|hey|please|now|just|then){_SEP})*"
    r"(?:(?:you can|you may|go ahead and|i want you to|i need you to|let's) )?(?:(?:please|just|now) )*"
)
#: The one condition the host checks itself. It names no provider: "if Claude
#: usage is below 10% use a ChatGPT reset" is about a limit nobody checks.
_LOW = (r"(?:if|when|once) (?:(?:my|the|your|remaining) )*usage is (?:below|under|less than) "
        r"10(?:%| percent)(?: left)?")
#: No limit names here: the host picks the reset that clears a low limit, so
#: "use a weekly reset" goes to the prompt, which says which limit is low.
_DET = r"(?:(?:a|an|one|another|the|my|your|of|banked|saved|available) )*"
_NOUN = r"(?:(?:usage|subscription|banked|saved|available) )*"
_TAIL = (
    rf"(?:{_SEP}(?:now|please|right now))?"
    rf"(?:{_SEP}(?:(?:and|then|and then|so you can),? )?(?:keep going|keep working|continue|carry on|resume|proceed)"
    r"(?: with (?:it|this|(?:the|this|your) (?:work|task|job|rest)))?)?"
    r"[.!]*"
)
#: Exactly one provider: "a Claude reset for Codex" and "my Claude and Codex
#: resets" do not say which one reset to spend. Quotes, code, colons, brackets,
#: bullets, tabs and question marks are nowhere in it: they make a message
#: something other than a plain instruction.
_REQUEST = re.compile(
    rf"(?:{_LOW}{_SEP})?{_LEAD}"
    rf"(?:(?:use|spend|redeem|claim) {_DET}(?:(?P<named>{_KIND}) {_NOUN}resets?"
    rf"|{_NOUN}resets? (?:on|for) (?:my |the )?(?P<target>{_KIND}))"
    rf"|reset (?:my |the )?(?P<usage>{_KIND}) (?:usage|limits?|usage limits?))"
    rf"(?:{_SEP}{_LOW})?{_TAIL}")


def asked_for(text: str) -> str | None:
    """The one subscription a message asks to reset; None unless the WHOLE
    message is that request."""
    text = str(text or "").replace("’", "'").replace("\r\n", "\n").lower()
    match = _REQUEST.fullmatch(re.sub("[ \u00a0]+", " ", text).strip(" \n"))
    if match is None:
        return None
    word = (match["named"] or match["target"] or match["usage"]).split()[0]
    return next(kind for kind, names in _KIND_WORDS.items() if word in names)


def _newest_message(session_id: str) -> dict[str, Any] | None:
    """The newest message sent to this chat or to the chat whose task it is,
    whoever sent it. One taken back before it ran does not count; one still
    queued does, so a waiting "don't" is never overtaken."""
    from app.core.model_override import USER_SOURCES, chat_of
    from app.db.base import get_db

    found = []
    with get_db() as conn:
        cursor = conn.cursor()
        for chat in {session_id, chat_of(session_id)}:
            cursor.execute(
                f"SELECT * FROM turns WHERE session_id=%s AND source IN ({', '.join(['%s'] * len(USER_SOURCES))}) "
                "AND NOT (state='aborted' AND started_at IS NULL) ORDER BY position DESC LIMIT 1",
                (chat, *USER_SOURCES))
            row = cursor.fetchone()
            if row:
                found.append(dict(row))
    return max(found, key=lambda row: _epoch(row.get("created_at")), default=None)


def _request_turn(session_id: str, kind: str) -> dict[str, Any] | None:
    """The owner's newest message when it asks for a ``kind`` reset, or None."""
    from app.core.action_tools import _typed_by_owner

    turn = _newest_message(session_id)
    if (turn is None or turn["state"] == "queued" or time.time() - _epoch(turn.get("created_at")) > MESSAGE_AGE
            or asked_for(turn.get("prompt")) != kind or not _typed_by_owner(turn)):
        return None
    return turn


def _spent_id(turn_id: str, kind: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([SPENT_KIND, turn_id, kind])))


def _take(turn: dict[str, Any], kind: str) -> str | None:
    """Spend the message's one allowance; None when it is already spent."""
    from app.db.base import get_db

    receipt = _spent_id(turn["id"], kind)
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO pending_interactions (id, session_id, kind, payload, state, answer, answered_at) "
            "VALUES (%s, %s, %s, %s, 'answered', %s, NOW()) ON CONFLICT (id) DO NOTHING RETURNING id",
            (receipt, turn["session_id"], SPENT_KIND,
             json.dumps({"turn_id": turn["id"], "provider": kind}), json.dumps({"decision": "allow"})))
        return receipt if cursor.fetchone() else None


def _give_back(receipt: str) -> None:
    from app.db.base import get_db

    with get_db() as conn:
        conn.cursor().execute("DELETE FROM pending_interactions WHERE id=%s AND kind=%s", (receipt, SPENT_KIND))


async def _consent(session_id: str, profile_id: str | None, target: Target, reading: Reading,
                   usage: str) -> str | None:
    """The receipt of the owner's message this reset spends, or None when they
    said yes on the prompt. Raises :class:`Refused` otherwise."""
    from app.core import model_override

    turn = await run_sync(_request_turn, session_id, target.kind)
    if turn is not None:
        receipt = await run_sync(_take, turn, target.kind)
        if receipt is not None:
            return receipt
    action = f"use one of your {target.label} usage resets"
    outcome = await model_override.prompt_owner(
        session_id, profile_id, tool_name=PROMPT_TOOL, thing="reset",
        # A yes given after the call was let go admits a retry with this exact
        # input: so the account is in it, and the percentage is not.
        tool_input={"provider": target.provider_id or target.kind, "usage_reset": action,
                    "account": reading.account[:16]},
        request_id=f"usage-reset-{uuid.uuid4().hex[:12]}",
        question=f"{action[0].upper()}{action[1:]}? {usage} A used reset can't be given back.",
        display_name="Use a usage reset",
        reason=("Your newest message is not a plain, unused request for this reset. "
                "A yes uses one reset, once."))
    if outcome != model_override.APPROVED:
        raise Refused(f"No reset was used: {outcome}")
    return None


# ---------------------------------------------------------------------------
# The subscription and its usage
# ---------------------------------------------------------------------------

def _row_kind(row: dict[str, Any]) -> str | None:
    from app.api.model_providers import (
        _is_codex_reset_provider,
        _is_grok_reset_provider,
    )

    if _is_codex_reset_provider(row):
        return CHATGPT
    return GROK if _is_grok_reset_provider(row) else None


def _target(provider: str) -> Target:
    from app.db.model_providers import get_enabled_model_providers

    kind = next((k for k, names in _KIND_WORDS.items() if provider.strip().lower() in names), None)
    if kind is None:
        raise Refused("No reset was used: provider must be claude, chatgpt or grok.")
    label = _KIND_LABELS[kind]
    if kind == CLAUDE:
        return Target(kind, label)
    # One account per subscription is active (app.db.model_provider_slots): the
    # one chats run on, so the one a reset is for.
    row = next((row for row in get_enabled_model_providers() or [] if _row_kind(row) == kind), None)
    if row is None:
        raise Refused(f"No reset was used: no {label} subscription is signed in.")
    name = str(row.get("name") or label)
    return Target(kind, name if label.lower() in name.lower() else f"{label} ({name})", row["id"])


def _epoch(value: Any) -> float:
    """Epoch seconds from a datetime, an ISO text or an epoch s/ms stamp; 0 when unreadable."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return 0.0
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=UTC)).timestamp()
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return value / 1000 if value > 1e10 else float(value)


def _token_key(access_token: str) -> str:
    return hashlib.sha256(f"usage-reset:{access_token}".encode()).hexdigest()


async def _read(target: Target) -> Reading:
    """This subscription's limits, asked of the provider now with the sign-in a
    claim would use. Raises :class:`Refused` when it does not answer."""
    from app.core.provider_usage import read_subscription_now

    try:
        if target.kind == CLAUDE:
            from app.api import usage

            status = await usage.get_claude_resets(_="agent-tool")
            account, used = status.account_key, status.used_percent
        else:
            from app.api import model_providers as api

            async def ask(access_token, account_id, client):
                windows, code = await read_subscription_now(
                    target.kind == CHATGPT, access_token, account_id, client=client)
                if code != 200:
                    # The shared helper renews the sign-in once on a 401.
                    raise spec.error_class()("upstream_status", status_code=code)
                return _token_key(access_token), windows

            status, spec = None, api._CODEX_RESET if target.kind == CHATGPT else api._GROK_RESET
            account, windows = await api._reset_request_with_refresh(target.provider_id, spec, ask)
            used = {w["type"]: w["utilization"] for w in windows if w.get("utilization") is not None}
    except HTTPException as exc:
        raise Refused(f"No reset was used: {exc.detail}") from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise Refused(f"No reset was used: {target.label} did not report its usage. Try again in a minute.") from exc
    left = {kind: round(100 - float(percent), _DECIMALS) for kind, percent in used.items() if kind in _WINDOW_LABELS}
    if not account or not left:
        raise Refused(f"No reset was used: {target.label} reported no usage figures, so the app cannot tell that "
                      "less than 10% is left.")
    return Reading(left, account, status)


def _low(target: Target, reading: Reading) -> dict[str, float]:
    """``{limit: percent left}`` for every limit under 10%, or :class:`Refused`."""
    low = {window: left for window, left in reading.left.items() if left < LOW_PERCENT}
    if not low:
        raise Refused(f"No reset was used: resets need less than 10% left, and {target.label} has "
                      f"{_describe(reading.left)}.")
    return low


def _describe(windows: dict[str, float]) -> str:
    """Two decimals, rounded down: under 10% never reads as "10%"."""
    return ", ".join(f"{math.floor(round(left * 100, _DECIMALS)) / 100:g}% of the {_WINDOW_LABELS[window]} left"
                     for window, left in windows.items())


# ---------------------------------------------------------------------------
# The claim
# ---------------------------------------------------------------------------

#: Sends the claim: (was a reset used, what the provider answered, extra facts).
#: The claims answer only what the provider confirmed either way; anything else
#: raises a 502, which leaves open whether the reset was used.
Claim = Callable[[], Awaitable[tuple[bool, str, dict[str, Any]]]]


def _claude_claim(low: dict[str, float], reading: Reading) -> Claim:
    """The usable Claude reset that clears the most low limits, then the fewest
    others, then the one that expires first. The claim names the account, and
    is refused when Claude Code is signed in to another one by then."""
    from app.api import usage

    status, key = reading.status, reading.account
    options = []
    if status.session and status.session.eligible and status.session.available:
        options.append((("five_hour",), "", None))
    if status.weekly and status.weekly.eligible:
        options += [(tuple(g.clears) or _GRANT_WINDOWS[g.kind], g.ends_at or "9999", g)
                    for g in status.weekly.grants if g.usable_now and not g.paused and g.resets_left > 0]
    options = [option for option in options if set(option[0]) & set(low)]
    if not options:
        raise Refused(f"No reset was used: Claude offers no reset right now for {_describe(low)}. Some resets "
                      "open only once the limit is fully used; Settings > Usage lists them.")
    _clears, _ends, grant = min(options, key=lambda o: (-len(set(o[0]) & set(low)), len(o[0]), o[1]))

    async def claim():
        if grant is None:
            done = await usage.claim_claude_session_reset(
                usage.ClaudeSessionResetRequest(account_key=key), _="agent-tool")
            return done.result == "reset", done.result, {"reset": "5-hour"}
        done = await usage.claim_claude_weekly_reset(
            usage.ClaudeWeeklyResetRequest(grant_id=grant.id, idempotency_key=str(uuid.uuid4()), account_key=key),
            _="agent-tool")
        return done.result == "reset", done.reason or done.result, {
            "reset": grant.kind, "cleared": done.cleared, "resets_left": done.resets_left}

    return claim


async def _credit_claim(target: Target, reading: Reading) -> Claim:
    """The ChatGPT or SuperGrok credit that expires first, on the account the
    usage was read from. The claim names that account's credit."""
    from app.api import model_providers as api

    codex = target.kind == CHATGPT
    listed = await (api.codex_rate_limit_reset_credits if codex else api.grok_rate_limit_reset_credits)(
        target.provider_id, token="agent-tool")
    credits = [c for c in listed["credits"] if c["status"] == "available" and c["reset_type"] != "unknown"]
    if not credits:
        raise Refused(f"No reset was used: this {target.label} account has no reset available.")
    credit = min(credits, key=lambda c: c["expires_at"] or float("inf"))
    access_token, _account = await run_sync(
        api._reset_credentials, target.provider_id, api._CODEX_RESET if codex else api._GROK_RESET)
    if _token_key(access_token) != reading.account:
        raise Refused(_changed(target))

    async def claim():
        consume = (api.codex_consume_rate_limit_reset_credit if codex
                   else api.grok_consume_rate_limit_reset_credit)
        done = await consume(target.provider_id, api.CodexConsumeResetCreditRequest(
            credit_id=credit["id"], idempotency_key=str(uuid.uuid4())), token="agent-tool")
        return done["outcome"] == "reset", done["outcome"], {"resets_left": len(credits) - 1}

    return claim


def _changed(target: Target) -> str:
    return f"No reset was used: the {target.label} sign-in changed meanwhile. Ask again to use one on the current account."


async def use_reset(session_id: str, profile_id: str | None, provider: str) -> dict[str, Any]:
    """Spend one reset for the owner, or raise :class:`Refused`."""
    target = await run_sync(_target, provider)
    reading = await _read(target)
    low = _low(target, reading)
    receipt = await _consent(session_id, profile_id, target, reading, f"{_describe(low)}.")

    async def give_back() -> None:
        if receipt is not None:
            await run_sync(_give_back, receipt)

    try:
        if await run_sync(_target, provider) != target:
            raise Refused(_changed(target))
        if receipt is None:
            asked_about, reading = reading, await _read(target)
            if reading.account != asked_about.account:
                raise Refused(_changed(target))
            low = _low(target, reading)
        claim = _claude_claim(low, reading) if target.kind == CLAUDE else await _credit_claim(target, reading)
    except HTTPException as exc:
        await give_back()
        raise Refused(f"No reset was used: {exc.detail}") from exc
    except BaseException:
        await give_back()
        raise
    # From here an unanswered claim may have gone through, so the message's
    # allowance stays spent unless the provider says that nothing was used.
    try:
        used, answer, facts = await claim()
    except HTTPException as exc:
        if exc.status_code < 500:
            await give_back()
            raise Refused(f"No reset was used: {exc.detail}") from exc
        logger.warning("Agent usage reset for %s is unconfirmed (session %s): %s", target.kind, session_id, exc.detail)
        raise Refused(f"{target.label} did not confirm the reset, so it may or may not have been used. Do not retry: "
                      "ask the owner to check Settings > Usage.") from exc
    if not used:
        await give_back()
        raise Refused(f"No reset was used: {target.label} answered '{answer}'.")
    logger.info("Agent used one %s usage reset (session %s, %s)", target.kind, session_id,
                "owner message" if receipt else "owner prompt")
    return {"used": True, "provider": target.label, "before": _describe(low),
            "allowed_by": "the owner's message" if receipt else "the owner's yes on the prompt",
            **{key: value for key, value in facts.items() if value is not None}}
