"""Pending actions of the owner's agent: prepare, decide, and perform once (#2261 phase 2).

Anything the agent would send, post or delete is stored by :func:`prepare` as
a row in ``agent_actions`` holding the exact content to replay. The owner
decides it from any device (:func:`decide`: the card, a typed sentence, a
chat-app reply), and the app (never a model turn) performs that stored
content through the executor registered for its kind and provider
(:func:`run_once`, the watch manager loop's pass). Actions never expire.

Payload text is untrusted data. It is only ever stored, hashed, shown and
replayed by an executor; nothing here interprets it.

Exactly once:

1. :func:`decide` locks the row, checks it is waiting and that
   ``expected_hash`` is the hash of what the deciding surface showed, and
   sets ``approved``.
2. :func:`run_once` claims an approved row (``executing`` with a fresh
   token), committed before the outside call.
3. After the call the row moves on only while that token still holds it.
4. A row left ``executing`` by a crash or restart is probed: ``sent`` ->
   ``done``; ``absent`` -> ``approved`` (sent once more, at most
   :data:`MAX_ATTEMPTS` in all); ``unknown`` -> ``unsure``, which nothing
   sends again automatically. The owner settles it: it went (``done``), it
   didn't (``dismiss``), or, only from the card's button, :data:`RESEND`.

Executors register per ``(kind, provider)`` (:func:`register`). The app picks
the provider for a kind, never the caller's text: the one registered
provider, or what a resolver set with :func:`set_provider_resolver` names.
Never-kinds (:data:`NEVER_KINDS`) have no executor anywhere and are stored
``handed``: only the owner can do them.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Protocol

from app.db import agent_actions as store
from app.db.async_database import run_sync

logger = logging.getLogger(__name__)

NEVER_KINDS = frozenset({"money.pay", "money.refund", "money.move", "account.password"})
#: The provider stored on a never-kind's row: nobody but the owner.
OWNER_PROVIDER = "owner"
#: "Send again" on an ``unsure`` row: only the card's own button (via ``app``).
#: A new value, not the first one (#2277's ``"resend"``): a home worker that
#: does not check the card's attempt count refuses it as unknown, so a guarded
#: worker and an unguarded one can never send again through each other.
RESEND = "send_again"
#: The first value, never accepted as a decision now; only read back from rows
#: decided with it before (see :func:`already_sentence`).
LEGACY_RESEND = "resend"
DECISIONS = ("approve", "skip", "done", "dismiss", RESEND)
VIAS = ("app", "typed", "chat_app")
#: How the owner settles an ``unsure`` row: it went, it didn't go, send it again.
UNSURE_DECISIONS = ("done", "dismiss", RESEND)
#: Longest one executor call (and, separately, one probe) may take.
EXECUTE_TIMEOUT_SECONDS = 120
#: How long a claimed row may stay ``executing`` without a live call in this
#: process before it is probed (a crash or restart left it). Longer than a
#: call plus its probe, so a process starting while another still runs the
#: call (an overlapping restart) never probes a send that is still in flight.
RECOVERY_GRACE = timedelta(seconds=2 * EXECUTE_TIMEOUT_SECONDS + 60)
#: A send the provider showed absent is sent again at most this often in all.
MAX_ATTEMPTS = 2
MAX_PAYLOAD_BYTES = 64 * 1024
MAX_SUMMARY_CHARS = 300
MAX_WHY_CHARS = 2000
POST_PREFIX = "action-"
_KIND = re.compile(r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+")


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

class NotRunningHere(Exception):
    """The connector an executor needs is not running on this worker; the row stays approved."""


class ActionFailed(Exception):
    """The provider refused and nothing was sent; the row becomes ``failed`` with this sentence."""


class Executor(Protocol):
    """What performs one kind for one provider.

    Optional attribute ``editable``: the payload keys the owner may change on
    the card (an edit that touches any other key is refused). Without it no
    edit is accepted.
    """

    async def prepare(self, payload: dict[str, Any]) -> dict[str, Any]:
        """The normalised payload to store and replay; ``ValueError`` (a sentence) refuses it."""
        ...

    def card(self, payload: dict[str, Any]) -> dict[str, Any]:
        """What the approval card shows (to, subject, body, ...), from the stored payload."""
        ...

    async def execute(self, action: dict[str, Any], token: str) -> dict[str, Any]:
        """Perform the stored payload; the result to keep.

        Raises :class:`NotRunningHere` when its connector is not running here
        (nothing sent), :class:`ActionFailed` when the provider refused
        (nothing sent). Any other error is treated as "may have gone" and
        probed.
        """
        ...

    async def probe(self, action: dict[str, Any]) -> Literal["sent", "absent", "unknown"]:
        """Whether an interrupted :meth:`execute` reached the provider."""
        ...


EXECUTORS: dict[tuple[str, str], Executor] = {}
_RESOLVERS: dict[str, Callable[[str, str], str | None]] = {}


def register(kind: str, provider: str, executor: Executor) -> None:
    """Register the executor that performs ``kind`` through ``provider``."""
    if kind in NEVER_KINDS:
        raise ValueError(f"{kind} is done only by the owner and can never have an executor")
    if not _KIND.fullmatch(kind) or not provider or provider == OWNER_PROVIDER:
        raise ValueError("Invalid action kind or provider")
    EXECUTORS[(kind, provider)] = executor


def set_provider_resolver(kind_prefix: str, fn: Callable[[str, str], str | None] | None) -> None:
    """Let ``fn(agent_id, kind)`` pick the provider for kinds starting with ``kind_prefix``.

    The longest matching prefix wins. ``fn`` returning None, or a provider
    with no executor for that kind, falls back to the default (the one
    registered provider). ``None`` removes the resolver.
    """
    if fn is None:
        _RESOLVERS.pop(kind_prefix, None)
    else:
        _RESOLVERS[kind_prefix] = fn


def _refusal(kind: str) -> str:
    return f"This worker has no way to perform {kind}, so the agent can't prepare it."


def resolve(agent_id: str, kind: str) -> tuple[str, Executor]:
    """``(provider, executor)`` the app uses for ``kind``; ``ValueError`` (a sentence) when none."""
    providers = sorted(provider for (k, provider) in EXECUTORS if k == kind)
    for prefix in sorted((p for p in _RESOLVERS if kind.startswith(p)), key=len, reverse=True):
        chosen = _RESOLVERS[prefix](agent_id, kind)
        if chosen and (kind, chosen) in EXECUTORS:
            return chosen, EXECUTORS[(kind, chosen)]
        break  # Only the most specific resolver is asked.
    if len(providers) == 1:
        return providers[0], EXECUTORS[(kind, providers[0])]
    if not providers:
        raise ValueError(_refusal(kind))
    raise ValueError(f"More than one way to perform {kind} is set up and none was chosen, "
                     "so the agent can't prepare it.")


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------

def payload_hash(payload: Any) -> str:
    """sha256 of the payload's canonical JSON: what a deciding surface echoes back."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def card(action: dict[str, Any]) -> dict[str, Any]:
    """What the card shows for a row: the executor's envelope, or a hand-off."""
    payload = action.get("payload") or {}
    if action.get("kind") in NEVER_KINDS or action.get("provider") == OWNER_PROVIDER:
        return {"type": "handoff", "fields": payload}
    executor = EXECUTORS.get((action.get("kind"), action.get("provider")))
    if executor is None:
        return {"type": "unavailable", "fields": payload}
    try:
        return executor.card(payload)
    except Exception:  # noqa: BLE001 - a card never breaks the list
        logger.warning("Executor card failed for action %s", action.get("id"), exc_info=True)
        return {"type": "unavailable", "fields": payload}


def _stamp(value: Any) -> Any:
    return value.isoformat() if isinstance(value, datetime) else value


def view(action: dict[str, Any]) -> dict[str, Any]:
    """The API shape of one row (no idempotency key, token or request id)."""
    out = {key: action.get(key) for key in (
        "id", "agent_id", "code", "kind", "provider", "status", "summary", "why", "rule",
        "payload", "payload_hash", "original_payload", "post_id", "watch_id", "event_id",
        "run_session_id", "replaces_id", "depends_on", "decision", "decided_via", "attempts",
        "result", "error", "task_id",
    )}
    for key in ("decided_at", "executed_at", "created_at", "updated_at"):
        out[key] = _stamp(action.get(key))
    out["edited"] = action.get("original_payload") is not None
    out["card"] = card(action)
    return out


def proposed_entry(action: dict[str, Any]) -> dict[str, Any]:
    """One item of a post's ``proposed_actions``."""
    return {"action_id": action["id"], "code": action["code"], "kind": action["kind"],
            "summary": action["summary"], "card": card(action), "payload_hash": action["payload_hash"]}


def proposed_actions_for_event(event_id: str) -> list[dict[str, Any]]:
    """The ``proposed_actions`` of the post a work run's event makes. Blocking.

    Every action that event prepared, oldest first, including any decided or
    replaced since: the card reads live state from the actions API.
    """
    return [proposed_entry(row) for row in store.for_event(event_id)]


# ---------------------------------------------------------------------------
# prepare
# ---------------------------------------------------------------------------

def _text(value: Any, limit: int, what: str, *, required: bool) -> str | None:
    text = str(value or "").strip()
    if not text:
        if required:
            raise ValueError(f"An action needs a {what}")
        return None
    return text[:limit]


def _check_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("An action's payload must be an object")
    try:
        size = len(json.dumps(payload, ensure_ascii=False).encode())
    except (TypeError, ValueError) as exc:
        raise ValueError("An action's payload must be plain JSON") from exc
    if size > MAX_PAYLOAD_BYTES:
        raise ValueError("An action's payload is too large")
    return payload


def _handles(summary: str) -> list[str]:
    """Words the owner may use to name the action when typing (lower case)."""
    words = re.findall(r"[\w'@.-]{3,}", summary.lower())
    seen: list[str] = []
    for word in words:
        if word not in seen:
            seen.append(word)
    return seen[:20]


def _live_agent(agent_id: str) -> dict[str, Any]:
    from app.db import owner_agents

    agent = owner_agents.get(agent_id)
    if agent is None or agent.get("set_aside_at") or owner_agents.is_claim(agent):
        raise ValueError("Owner agent does not exist")
    return agent


def _related(agent_id: str, action_id: str | None, what: str) -> dict[str, Any] | None:
    if not action_id:
        return None
    row = store.get(action_id)
    if row is None or row["agent_id"] != agent_id:
        raise ValueError(f"The {what} action does not exist")
    return row


def _post_for(row: dict[str, Any]) -> None:
    """Queue the conversation post that carries a conversation action's card. Blocking.

    Idempotent (the post id is fixed), so a retried prepare after a crash
    between the insert and this call queues it then.
    """
    from app.core import agent_poster

    if row.get("event_id") or row.get("post_id") != POST_PREFIX + row["id"]:
        return
    agent_poster.enqueue_post(
        row["agent_id"], row["summary"], post_id=row["post_id"], watch_id=row.get("watch_id"),
        proposed_actions=[proposed_entry(row)], task_id=row.get("task_id"),
    )


async def _published() -> None:
    """An action changed: publish the waiting count, and have the phone's alert
    follow it now (deciding the last card clears it) rather than at the next scan.

    Never raises: the change is saved, and each step has a later pass of its own.
    """
    from app.core import owner_agent
    from app.services.attention_dispatcher import wake

    try:
        await run_sync(owner_agent.publish)
    except Exception:  # noqa: BLE001 - the copy is published again every loop pass
        logger.warning("Agent display copy publish failed", exc_info=True)
    try:
        agent = await run_sync(owner_agent.local_active)
        if agent is not None:
            owner_agent.announce_change()
            if agent.get("conversation_session_id"):
                wake(agent["conversation_session_id"])
    except Exception:  # noqa: BLE001 - the dispatcher scans, and the sidebar polls
        logger.warning("Agent change was not announced", exc_info=True)


async def prepare(
    agent_id: str, kind: str, payload: dict[str, Any], *, summary: str, why: str | None,
    idem_key: str, watch_id: str | None = None, event_id: str | None = None,
    run_session_id: str | None = None, conversation_turn_id: str | None = None,
    replaces_id: str | None = None, depends_on: str | None = None,
) -> dict[str, Any]:
    """Store what the agent wants done and return its view (``already`` when it existed).

    Idempotent on ``(agent_id, idem_key)``: the same key again returns the
    first row unchanged. A never-kind is stored ``handed``; any other kind
    needs an executor registered here (else ``ValueError`` with a sentence)
    and is stored ``waiting``. ``event_id`` marks an action from a work run
    (its run's post carries the card, see :func:`proposed_actions_for_event`);
    without it the action came from the conversation and queues its own post
    ``action-<id>``. ``replaces_id`` sets that waiting row to ``replaced`` in
    the same transaction; ``depends_on`` holds this one until that row is
    ``done``.
    """
    idem = _text(idem_key, 400, "idempotency key", required=True)
    existing = await run_sync(store.get_by_idem, agent_id, idem)
    if existing is not None:
        await run_sync(_post_for, existing)
        return dict(view(existing), already=True)
    kind = str(kind or "").strip()
    if not _KIND.fullmatch(kind):
        raise ValueError("An action needs a kind like mail.send")
    summary_text = _text(summary, MAX_SUMMARY_CHARS, "summary", required=True)
    why_text = _text(why, MAX_WHY_CHARS, "reason", required=False)
    payload = _check_payload(payload)
    await run_sync(_live_agent, agent_id)
    replaced = await run_sync(_related, agent_id, replaces_id, "replaced")
    await run_sync(_related, agent_id, depends_on, "depended-on")
    if kind in NEVER_KINDS:
        provider, status, rule = OWNER_PROVIDER, store.HANDED, store.RULE_NEVER
    else:
        provider, executor = resolve(agent_id, kind)
        payload = _check_payload(await executor.prepare(dict(payload)))
        status, rule = store.WAITING, store.RULE_ASK
    if replaced is not None:
        if replaced["kind"] != kind:
            raise ValueError("A replacement must be the same kind of action as the one it replaces")
        if replaced["status"] != store.WAITING:
            raise ValueError("The action to replace was already decided, so nothing was changed.")
    from app.core import duty_runs

    action_id = str(uuid.uuid4())
    row, created = await run_sync(store.insert, {
        "id": action_id, "agent_id": agent_id, "idem_key": idem,
        "post_id": duty_runs.post_id(event_id) if event_id else POST_PREFIX + action_id,
        "watch_id": watch_id, "event_id": event_id, "run_session_id": run_session_id,
        "conversation_turn_id": conversation_turn_id, "kind": kind, "provider": provider,
        "payload": payload, "payload_hash": payload_hash(payload), "summary": summary_text,
        "why": why_text, "handles": _handles(summary_text), "rule": rule,
        "status": status, "replaces_id": replaces_id, "depends_on": depends_on,
    })
    await run_sync(_post_for, row)
    if created:
        logger.info("Agent %s prepared action %s (%s via %s, %s)", agent_id, row["id"], kind, provider, status)
    await _published()
    return dict(view(row), already=not created)


# ---------------------------------------------------------------------------
# decide
# ---------------------------------------------------------------------------

class DecideRefused(ValueError):
    """``decide`` refused; ``code`` says why for the API and the control action."""

    code = "refused"

    def __init__(self, message: str, action: dict[str, Any] | None = None,
                 shown: dict[str, Any] | None = None):
        super().__init__(message)
        self.action = action  # The stored row, on the home worker.
        self.shown = shown  # Its view, as a peer answered it.


class NeedsCard(DecideRefused):
    """What the deciding surface showed is not what is stored now."""

    code = "needs_card"


class AlreadyDecided(DecideRefused):
    code = "already_decided"


class NotFound(DecideRefused):
    code = "not_found"


_DONE_WORDS = {
    "approve": "approved", "skip": "skipped", "done": "marked done", "dismiss": "dismissed",
    RESEND: "set to send again", LEGACY_RESEND: "set to send again",
}
_VIA_WORDS = {"app": "from the app", "typed": "in the conversation", "chat_app": "from the chat app",
              "rule": "by a standing rule"}


def _when(value: Any, now: datetime | None = None) -> str:
    """A decision time as the owner reads it, never in the host's zone.

    In the owner's zone (the one the morning brief and quiet hours use).
    Without one that zone is UTC, so the time says "UTC": a bare hour would
    read as the owner's own clock and be wrong. Another day than today (in
    that zone) carries its date.
    """
    from app.core.spending_limits import owner_timezone

    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return "earlier"
    if not isinstance(value, datetime):
        return "earlier"
    if value.tzinfo is None:  # Stored in UTC; never read as the host's local time.
        value = value.replace(tzinfo=timezone.utc)
    tz, name = owner_timezone()
    local = value.astimezone(tz)
    today = (now or datetime.now(timezone.utc)).astimezone(tz).date()
    clock = local.strftime("%I:%M %p").lstrip("0") + (" UTC" if name == "UTC" else "")
    return clock if local.date() == today else f"{local:%a} {local.day} {local:%b}, {clock}"


def already_sentence(row: dict[str, Any]) -> str:
    """"Already approved at 9:41 AM from the app" for a decided row."""
    if row.get("decision") in ("approve", RESEND, LEGACY_RESEND) and row["status"] == store.DONE:
        verb = "sent"
    else:
        verb = _DONE_WORDS.get(row.get("decision") or "", "decided")
    return (f"Already {verb} at {_when(row.get('decided_at'))} "
            f"{_VIA_WORDS.get(row.get('decided_via') or '', '')}".rstrip() + ".")


def _status_refusal(row: dict[str, Any], decision: str) -> DecideRefused | None:
    status = row["status"]
    if status == store.REPLACED:
        return NeedsCard("This card was replaced by a newer version; decide the new card.", row)
    if status == store.CANCELLED:
        return DecideRefused("This action was cancelled when the agent was retired or the run that"
                             " prepared it ended without posting it.", row)
    if decision == RESEND:
        return DecideRefused("Only an action that may not have gone can be sent again.", row)
    if decision in ("done", "dismiss") and status != store.HANDED:
        return DecideRefused("Only a hand-off can be marked done or dismissed.", row)
    if decision in ("approve", "skip") and status == store.HANDED:
        return DecideRefused("This one is yours to do: mark it done or dismiss it.", row)
    if decision in ("approve", "skip") and status != store.WAITING:
        return DecideRefused("This action is no longer waiting for a decision.", row)
    return None


def _apply(
    action_id: str, decision: str, via: str, expected_hash: str, by: str | None,
    request_id: str | None, edited: dict[str, Any] | None, has_edit: bool,
    expected_attempts: int | None = None,
) -> tuple[dict[str, Any], bool]:
    """The decision in one locked transaction; ``(row, already)``. Blocking.

    On a decided row, ``already`` only for the same decision and either the
    same ``request_id`` (a retried forwarded call, answered as the first time
    even though an edit moved the hash) or no new edit and the row's current
    hash. Anything else would be answered as if it had been applied when it
    was not, so it is refused with when and from where it was decided.

    An ``unsure`` row is settled by :data:`UNSURE_DECISIONS` (see
    :func:`_settle_unsure`); ``approve`` or ``skip`` on it is answered as on
    any decided row, so a stale card's approval can never send it again.
    """
    from app.db.base import get_db

    with get_db() as conn:
        row = store.lock(action_id, conn)
        if row is None:
            raise NotFound("That action does not exist.")
        if request_id and row.get("decided_request_id") == request_id and row.get("decision") == decision:
            return row, True  # A retried forwarded call: answered as the first time.
        if row["status"] == store.UNSURE and decision in UNSURE_DECISIONS:
            # No edit can reach here: decide() takes one only with "approve".
            return _settle_unsure(conn, row, decision, via, expected_hash, by, request_id,
                                  expected_attempts), False
        if row.get("decision"):
            if row["decision"] == decision and not has_edit and row["payload_hash"] == expected_hash:
                return row, True
            raise AlreadyDecided(already_sentence(row), row)
        refused = _status_refusal(row, decision)
        if refused is not None:
            raise refused
        if row["payload_hash"] != expected_hash:
            raise NeedsCard("This action changed since that card was shown; look at it again.", row)
        status = {"approve": store.APPROVED, "skip": store.SKIPPED, "done": store.DONE,
                  "dismiss": store.SKIPPED}[decision]
        extra: dict[str, Any] = {}
        if edited is not None:
            extra = {"payload": edited, "payload_hash": payload_hash(edited),
                     "original_payload": row["payload"]}
        store.record_decision(conn, action_id, status=status, decision=decision, via=via, by=by,
                              request_id=request_id, **extra)
        return store.lock(action_id, conn), False


#: ``decision`` on an ``unsure`` row -> (status, result, error).
_UNSURE_OUTCOMES: dict[str, tuple[str, dict[str, Any] | None, str | None]] = {
    "done": (store.DONE, {"owner": "confirmed_sent"}, None),
    "dismiss": (store.SKIPPED, {"owner": "did_not_go"},
                "You said it didn't go; you're handling it, and nothing more will be sent."),
    RESEND: (store.APPROVED, None, None),
}


def _settle_unsure(
    conn: Any, row: dict[str, Any], decision: str, via: str, expected_hash: str, by: str | None,
    request_id: str | None, expected_attempts: int | None = None,
) -> dict[str, Any]:
    """The owner settles a send nobody could confirm, in the caller's locked transaction.

    ``done``: they checked and it went. ``dismiss``: it didn't go and they'll
    handle it (``skipped``, not counted as waiting). :data:`RESEND`: send the
    stored text once more through the normal claim, only from the card's
    button (via ``app``): a typed sentence or a chat-app code can settle it
    but never cause a send. A resend must name the attempt count its card
    showed: the same text sent again since (a lost reply, another device)
    has a higher count, and that card is refused rather than sending again.
    """
    if decision == RESEND and via != "app":
        raise DecideRefused("Only the Send again button on the card can send this again. "
                            "Here you can say it went or it didn't go.", row)
    if row["payload_hash"] != expected_hash:
        raise NeedsCard("This action changed since that card was shown; look at it again.", row)
    if decision == RESEND and expected_attempts != int(row.get("attempts") or 0):
        raise NeedsCard("This was already sent again since that card was shown; look at it again.", row)
    status, result, error = _UNSURE_OUTCOMES[decision]
    store.settle_unsure(conn, row["id"], status=status, decision=decision, via=via, by=by,
                        request_id=request_id, result=result, error=error)
    return store.lock(row["id"], conn)


async def _edited(row: dict[str, Any], edited_payload: Any) -> dict[str, Any]:
    """The owner's edit, normalised by the executor; only its ``editable`` keys may change."""
    if row["status"] != store.WAITING:
        raise _status_refusal(row, "approve") or DecideRefused("Only a waiting action can be edited.", row)
    executor = EXECUTORS.get((row["kind"], row["provider"]))
    if executor is None:
        raise DecideRefused(_refusal(row["kind"]), row)
    editable = frozenset(getattr(executor, "editable", ()) or ())
    try:
        edited = _check_payload(edited_payload)
    except ValueError as exc:
        raise DecideRefused(str(exc), row) from exc
    original = row["payload"] or {}
    changed = {key for key in set(edited) | set(original) if edited.get(key) != original.get(key)}
    if changed - editable:
        raise DecideRefused("Only " + (", ".join(sorted(editable)) or "nothing") + " can be edited on this card.", row)
    try:
        return _check_payload(await executor.prepare(dict(edited)))
    except ValueError as exc:
        raise DecideRefused(str(exc), row) from exc


def _clean_request_id(request_id: Any) -> str | None:
    """The caller's ``request_id``: text (trimmed, at most 200 characters) or None.

    Anything else (a number, a flag, an object from raw control JSON) is
    refused rather than turned into text; blank is None.
    """
    if request_id is None:
        return None
    if not isinstance(request_id, str):
        raise DecideRefused("request_id must be text")
    return request_id.strip()[:200] or None


def _resend_needs_request_id(decision: str, request_id: str | None) -> None:
    """A send again needs the tap's own ``request_id``.

    A resend that fails fast (an executor error probed "unknown") is
    ``unsure`` again within moments, so a retried or doubled tap without the
    same id would be a second send.
    """
    if decision == RESEND and not request_id:
        raise DecideRefused("Send again needs a request_id, one per tap, so a retried tap never sends twice.")


def _resend_attempts(decision: str, expected_attempts: Any) -> int | None:
    """The attempt count the card showed: required for a send again, a whole number.

    A tap whose reply was lost, or a second device still drawing the card,
    shows an older count than a row that was sent again since; that tap is
    refused (:class:`NeedsCard`), never a further send.
    """
    if decision != RESEND:
        return None
    if expected_attempts is None:
        raise DecideRefused("Send again needs expected_attempts, the attempt count the card showed.")
    if isinstance(expected_attempts, bool) or not isinstance(expected_attempts, int) or expected_attempts < 0:
        raise DecideRefused("expected_attempts must be a whole number")
    return expected_attempts


async def decide(
    action_id: str, decision: str, *, via: str, expected_hash: str,
    edited_payload: dict[str, Any] | None = None, by: str | None = None,
    request_id: str | None = None, expected_attempts: int | None = None,
) -> dict[str, Any]:
    """The owner's decision on one action; its view with ``already``.

    ``expected_hash`` (required) is the hash of what the deciding surface
    showed: a mismatch is refused with :class:`NeedsCard`, so a card drawn
    before an edit or a replacement can never approve the new text. The
    same decision again returns the row with ``already`` True; a different
    one raises :class:`AlreadyDecided` saying when and from where it was
    decided. ``request_id`` makes a forwarded call safe to retry: a retry
    with the same id answers as the first call did. ``done`` and ``dismiss``
    apply to ``handed`` and ``unsure`` rows; :data:`RESEND` only to an
    ``unsure`` row, only via ``app`` and only with ``expected_attempts``
    equal to the row's attempts (a card drawn before the last send again is
    refused with :class:`NeedsCard`); ``edited_payload`` only with
    ``approve`` (the original is kept in ``original_payload``).
    """
    if decision not in DECISIONS:
        raise DecideRefused("Unknown decision")
    if via not in VIAS:
        raise DecideRefused("Unknown decision source")
    if not isinstance(expected_hash, str) or not expected_hash.strip():
        raise DecideRefused("expected_hash is required: the hash of the card that was shown")
    expected_hash = expected_hash.strip()
    if edited_payload is not None and decision != "approve":
        raise DecideRefused("Only an approval can carry an edit")
    request_id = _clean_request_id(request_id)
    _resend_needs_request_id(decision, request_id)
    expected_attempts = _resend_attempts(decision, expected_attempts)
    edited = None
    if edited_payload is not None:
        current = await run_sync(store.get, action_id)
        if current is None:
            raise NotFound("That action does not exist.")
        if not current.get("decision"):  # A decided row is answered (or refused) by _apply.
            if current["payload_hash"] != expected_hash:
                raise NeedsCard("This action changed since that card was shown; look at it again.", current)
            edited = await _edited(current, edited_payload)
    row, already = await run_sync(_apply, action_id, decision, via, expected_hash, by,
                                  request_id, edited, edited_payload is not None, expected_attempts)
    if not already:
        logger.info("Action %s %s %s", action_id, _DONE_WORDS[decision], _VIA_WORDS.get(via, via))
        if row["status"] == store.APPROVED:
            from app.core.watch_manager import watch_manager

            watch_manager.notify()
    await _published()
    return dict(view(row), already=already)


# ---------------------------------------------------------------------------
# The executor pass
# ---------------------------------------------------------------------------

#: Tokens of calls running in this process; a row claimed under any other
#: token was left by a process that is gone.
_IN_FLIGHT: set[str] = set()
#: Approved rows already reported as having no executor in this process.
_NO_EXECUTOR_LOGGED: set[str] = set()


async def _settle_interrupted(action: dict[str, Any], token: str, *, error: str | None = None,
                              resend: bool = True) -> str:
    """Probe a call that may have gone, and move its row on; the new status.

    ``resend`` False (a call that timed out, which the provider may still be
    completing): "absent" is not believed yet, so the row becomes ``unsure``.
    """
    executor = EXECUTORS.get((action["kind"], action["provider"]))
    answer = "unknown"
    if executor is not None:
        try:
            answer = await asyncio.wait_for(executor.probe(action), EXECUTE_TIMEOUT_SECONDS)
        except Exception:  # noqa: BLE001 - can't tell is unsure, never a resend
            logger.warning("Probe failed for action %s", action["id"], exc_info=True)
    if answer == "sent":
        status, kwargs = store.DONE, {"result": {"recovered": "sent"}}
    elif answer == "absent" and resend and int(action.get("attempts") or 0) < MAX_ATTEMPTS:
        status, kwargs = store.APPROVED, {}
    elif answer == "absent" and resend:
        status, kwargs = store.FAILED, {"error": error or "It did not go through after two tries."}
    else:
        status, kwargs = store.UNSURE, {"error": "Couldn't tell whether this went. Check your Sent folder."}
    moved = await run_sync(store.finish, action["id"], token, status, **kwargs)
    if moved:
        logger.info("Interrupted action %s probed %s: now %s", action["id"], answer, status)
    return status if moved else action["status"]


async def _recover() -> int:
    """Probe every row a gone process left ``executing``; how many moved."""
    cutoff = datetime.now(timezone.utc) - RECOVERY_GRACE
    moved = 0
    for action in await run_sync(store.stale_executing, cutoff):
        token = action.get("attempt_token") or ""
        if token in _IN_FLIGHT:
            continue
        if await _settle_interrupted(action, token) != store.EXECUTING:
            moved += 1
    return moved


async def _execute(action: dict[str, Any]) -> bool:
    """Claim and perform one runnable row; True when its status changed."""
    executor = EXECUTORS.get((action["kind"], action["provider"]))
    if executor is None:
        if action["id"] not in _NO_EXECUTOR_LOGGED:  # Once, not every loop pass.
            _NO_EXECUTOR_LOGGED.add(action["id"])
            logger.warning("No executor for %s via %s; action %s stays approved",
                           action["kind"], action["provider"], action["id"])
        return False
    token = uuid.uuid4().hex
    _IN_FLIGHT.add(token)
    try:
        if not await run_sync(store.claim, action["id"], token):
            return False
        claimed = await run_sync(store.get, action["id"])
        try:
            result = await asyncio.wait_for(executor.execute(claimed, token), EXECUTE_TIMEOUT_SECONDS)
        except NotRunningHere:
            await run_sync(store.finish, action["id"], token, store.APPROVED, refund_attempt=True)
            return False
        except ActionFailed as exc:
            await run_sync(store.finish, action["id"], token, store.FAILED, error=str(exc)[:500])
            return True
        except asyncio.CancelledError:
            raise  # Left executing: the next process probes it.
        except TimeoutError:
            # The request may still complete at the provider after we stopped
            # waiting, so an "absent" now proves nothing: sent -> done, else unsure.
            logger.warning("Action %s timed out while executing; probing", action["id"])
            await _settle_interrupted(claimed, token, resend=False)
            return True
        except Exception as exc:  # noqa: BLE001 - may have gone: probe, never blindly resend
            logger.warning("Action %s failed while executing; probing", action["id"], exc_info=True)
            await _settle_interrupted(claimed, token, error=str(exc)[:500] or None)
            return True
        if not await run_sync(store.finish, action["id"], token, store.DONE,
                              result=result if isinstance(result, dict) else {}):
            logger.warning("Action %s finished after its claim moved on; kept the newer state", action["id"])
        return True
    finally:
        _IN_FLIGHT.discard(token)


async def run_once() -> int:
    """One executor pass: recover interrupted rows, then perform approved ones.

    Returns how many rows changed. Dormant without an active agent (recovery
    still runs, so an interrupted send's outcome is recorded either way).
    """
    from app.core import owner_agent

    changed = await _recover()
    agent = await run_sync(owner_agent.local_active)
    if agent is not None:
        for action in await run_sync(store.runnable, agent["id"]):
            if await _execute(action):
                changed += 1
    if changed:
        await _published()
    return changed


# ---------------------------------------------------------------------------
# Listing and peer control
# ---------------------------------------------------------------------------

LIST_STATES = {"open": store.OPEN, "needs_owner": store.NEEDS_OWNER, "all": None}
MAX_LIST = 200


def list_local(state: str = "open", ids: list[str] | None = None, limit: int = 50) -> dict[str, Any]:
    """This worker's agent's actions, newest first. Blocking."""
    from app.core import owner_agent

    if state not in LIST_STATES:
        raise ValueError("Unknown action state filter")
    agent = owner_agent.local_active()
    if agent is None:
        return {"agent_id": None, "actions": []}
    rows = store.list_for_agent(agent["id"], statuses=LIST_STATES[state], ids=ids or None,
                                limit=max(1, min(int(limit), MAX_LIST)))
    return {"agent_id": agent["id"], "actions": [view(row) for row in rows]}


def refusal_body(exc: DecideRefused) -> dict[str, Any]:
    """A refusal as the API and the control action carry it."""
    shown = view(exc.action) if exc.action is not None else exc.shown
    return {"code": exc.code, "message": str(exc), "action": shown}


_REFUSALS = {cls.code: cls for cls in (DecideRefused, NeedsCard, AlreadyDecided, NotFound)}


def refusal_from(body: dict[str, Any]) -> DecideRefused:
    """The refusal a peer answered, raised again on the forwarding worker."""
    cls = _REFUSALS.get(str(body.get("code") or ""), DecideRefused)
    shown = body.get("action") if isinstance(body.get("action"), dict) else None
    return cls(str(body.get("message") or "The agent's worker refused that decision."), shown=shown)


class Unavailable(Exception):
    """The agent's worker could not be asked (offline, too old); a sentence for the owner."""


async def _home() -> dict[str, Any] | None:
    """The display copy of the agent another worker holds; None when it is held here or nowhere."""
    from app.core import owner_agent

    if await run_sync(owner_agent.local_active) is not None:
        return None
    return await run_sync(owner_agent.remote_active)


async def _call_home(known: dict[str, Any], body: dict[str, Any], *, retry_maybe: bool) -> dict[str, Any]:
    from app.core import watch_placement
    from app.core.owner_agent import CONTROL_ACTION
    from app.network import control

    target = known["placement_device_id"]
    body = {**body, "agent_id": known["id"]}
    for attempt in range(2 if retry_maybe else 1):
        try:
            answer = await control.call(target, CONTROL_ACTION, body)
            break
        except control.ControlRefused as exc:
            label = await run_sync(watch_placement.label, target)
            if exc.unknown_action:
                raise Unavailable(f"{label} needs an AI Shuffle update before its agent's actions "
                                  "can be seen or decided here.") from exc
            raise Unavailable(str(exc)) from exc
        except control.RunnerUnreachable as exc:
            # maybe-applied: "actions" writes nothing; "decide" carries a request_id, so
            # the home worker answers a repeat exactly as it answered the first call.
            if control.may_have_applied(exc) and attempt == 0 and retry_maybe:
                continue
            label = await run_sync(watch_placement.label, target)
            raise Unavailable(f"The agent's worker {label} is unavailable; try again when it is "
                              "online.") from exc
    if not isinstance(answer, dict):
        raise Unavailable("The agent's worker gave an answer this worker could not read; try again.")
    if answer.get("code") == "not_here":
        raise Unavailable("The agent moved or was retired meanwhile; refresh and try again.")
    return answer


async def list_actions(state: str = "open", ids: list[str] | None = None, limit: int = 50) -> dict[str, Any]:
    """The active agent's actions from any worker: ``{agent_id, actions, remote}``."""
    known = await _home()
    if known is None:
        return dict(await run_sync(list_local, state, ids, limit), remote=False)
    answer = await _call_home(known, {"operation": "actions", "state": state, "ids": ids or [],
                                      "limit": limit}, retry_maybe=True)
    actions = answer.get("actions") if isinstance(answer.get("actions"), list) else []
    return {"agent_id": answer.get("agent_id"), "actions": actions, "remote": True}


async def _owned(action_id: str, agent: dict[str, Any] | None) -> None:
    """NotFound unless the action belongs to ``agent``, the one held here."""
    row = await run_sync(store.get, action_id)
    if agent is None or row is None or row["agent_id"] != agent["id"]:
        raise NotFound("That action does not exist.")


#: What the owner reads when the agent's worker is too old to send again.
OLD_HOME_SEND_AGAIN = ("The worker that runs the agent needs updating before Send again works from here. "
                       "Nothing was sent. Update it, or check Sent and say whether it went.")


async def decide_anywhere(
    action_id: str, decision: str, *, expected_hash: str, edited_payload: dict[str, Any] | None = None,
    request_id: str | None = None, via: str, expected_attempts: int | None = None,
) -> dict[str, Any]:
    """:func:`decide` on the agent's home worker, wherever the owner is.

    Forwarded calls always carry a ``request_id`` (one is made when the
    caller sent none), and a call that may have reached the home worker is
    sent once more with the same id: the home worker answers the repeat as
    it answered the first, so nothing is decided or sent twice. A
    :data:`RESEND` must bring the caller's own id (one per tap), checked
    before one could be made here: an id made per call would let a
    double tap through as two sends. It also brings the attempt count its
    card showed (see :func:`decide`).
    """
    from app.core import owner_agent
    from app.core.owner_services import assistant_id

    request_id = _clean_request_id(request_id)
    _resend_needs_request_id(decision, request_id)
    expected_attempts = _resend_attempts(decision, expected_attempts)
    known = await _home()
    if known is None:
        await _owned(action_id, await run_sync(owner_agent.local_active))
        return await decide(action_id, decision, via=via, expected_hash=expected_hash,
                            edited_payload=edited_payload, by=assistant_id(), request_id=request_id,
                            expected_attempts=expected_attempts)
    answer = await _call_home(known, {
        "operation": "decide", "action_id": action_id, "decision": decision, "via": via,
        "expected_hash": expected_hash, "edited_payload": edited_payload, "by": assistant_id(),
        "request_id": request_id or uuid.uuid4().hex, "expected_attempts": expected_attempts,
    }, retry_maybe=True)
    if not answer.get("ok"):
        if decision == RESEND and answer.get("message") == "Unknown decision":
            # A home worker from before the attempt check: it sent nothing.
            raise DecideRefused(OLD_HOME_SEND_AGAIN)
        raise refusal_from(answer)
    action = answer.get("action") if isinstance(answer.get("action"), dict) else {}
    return dict(action, already=bool(answer.get("already")))


async def handle_control(body: dict[str, Any], from_device: str) -> dict[str, Any]:
    """The ``actions`` and ``decide`` operations of the ``owner-agent`` control action.

    A body naming another agent (a stale display copy) gets ``not_here``.
    ``decide`` answers ``{"ok": true, "action", "already"}`` or ``{"ok":
    false, "code", "message", "action"}``, so the forwarding worker raises
    the same refusal.
    """
    from app.core import owner_agent

    agent = await run_sync(owner_agent.local_active)
    wanted = body.get("agent_id")
    if agent is None or (wanted and wanted != agent["id"]):
        return {"ok": False, "code": "not_here", "message": "The agent is not on this worker any more."}
    if body.get("operation") == "actions":
        ids = body.get("ids") if isinstance(body.get("ids"), list) else None
        listed = await run_sync(list_local, str(body.get("state") or "open"),
                                [str(i) for i in ids] if ids else None, int(body.get("limit") or 50))
        return {"ok": True, **listed}
    action_id = str(body.get("action_id") or "")
    try:
        await _owned(action_id, agent)
        decided = await decide(
            # No default source: only "app" may resend, so a body without one is refused.
            action_id, str(body.get("decision") or ""), via=str(body.get("via") or ""),
            expected_hash=str(body.get("expected_hash") or ""), edited_payload=body.get("edited_payload"),
            by=str(body.get("by") or from_device)[:200], request_id=body.get("request_id"),
            expected_attempts=body.get("expected_attempts"),
        )
    except DecideRefused as exc:
        return {"ok": False, **refusal_body(exc)}
    already = decided.pop("already")
    return {"ok": True, "action": decided, "already": already}
