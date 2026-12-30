"""
Permission Handler for Tool Requests

Manages tool permission requests with a queue system that supports:
- Multiple concurrent permission requests per session
- Batch approval/denial when rules match multiple queued requests
- Persistent permission rules (session-level and profile-level)
- Pattern matching for tool inputs (e.g., "Bash:npm*")
"""

import asyncio
import logging
import fnmatch
from typing import Any, Callable, Dict, List, Literal, Mapping, Optional, Union
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum

from app.core import api_user_scope
from app.core.agent_types import PermissionResultAllow, PermissionResultDeny
from app.core.interaction_wait import Cards
from app.core.owner_confirm import PAYLOAD_KEY as OWNER_APPROVAL_KEY, approval_of

from app.db import database
from app.db.async_database import run_sync

logger = logging.getLogger(__name__)

# Permission prompts persist as ``pending_interactions`` rows of this kind, so
# any install answers them relay-free. An unanswered prompt is denied when its
# TTL lapses.
PERMISSION_KIND = "permission"

# The bundled bridge's prefix for the app tools it serves to an outside agent.
_BRIDGE_PREFIX = "mcp__fluid_bundled__"
PERMISSION_TTL_SECONDS = 300
# The deny text a person's "deny" answer gives the call (card, voice or a typed
# no in an owner chat).
OWNER_DENIAL = "User denied permission"

class PermissionDecision(str, Enum):
    ALLOW = "allow"
    DENY = "deny"
    DEFER = "defer"


class _DeferSentinel:
    """Returned by request_permission when the user defers; query_engine turns it
    into a PreToolUse ``defer`` decision."""


WATCH_NEEDS_CARD = (
    "Approve this watch on its own card, which shows everything it will check and do."
)


def scope_was_shown(payload: Dict[str, Any], shown_scope: Optional[str]) -> bool:
    """Whether an Allow may resolve ``payload``.

    A watch confirmation (the exact host tool id, never a tool server's
    ``mcp__x__ConfirmWatch``) is approved only by a surface that showed the
    owner its whole server-written scope, the payload's ``title``, and says so
    by sending it back. An :data:`OWNER_CARD_TOOLS` prompt is the same, so
    "Allow All" never answers it. Every other request: always True.
    """
    from app.core.watches import CONFIRM_TOOL

    if payload.get("tool_name") not in (CONFIRM_TOOL, *OWNER_CARD_TOOLS):
        return True
    scope = str(payload.get("title") or "").strip()
    return bool(scope) and isinstance(shown_scope, str) and shown_scope.strip() == scope


OWN_CARD_ONLY = "Approve this on its own card, which shows what it uses."
OWNER_NEEDS_CARD = "Only the owner can approve this, on its own card in the app."
#: Prompts whose Allow spends something that cannot be given back
#: (``app.core.agent_usage_reset``): only the install owner's own tap counts.
OWNER_CARD_TOOLS = frozenset({"UsageReset"})


def is_deferrable(tool_name: Optional[str]) -> bool:
    """Whether a prompt for ``tool_name`` may be answered "defer".

    A Switch model prompt's caller treats a defer as a refusal and does not
    come back, so a deferred one would be re-shown later with nobody waiting
    for its answer: Approve would do nothing. A provider safety-check prompt
    (``ModelGuardrail``) is the same: a deferred block ends the turn, and so
    is a usage reset's. They are answered yes or no only, and carry ``deferrable: false`` in their payload
    and events.
    """
    from app.core.model_override import PROMPT_TOOL
    from fluid.engine.guardrail import GUARDRAIL_TOOL

    return tool_name not in (PROMPT_TOOL, GUARDRAIL_TOOL, *OWNER_CARD_TOOLS)


@dataclass
class PermissionRequest:
    """A pending permission request for a tool use"""
    request_id: str
    session_id: str
    profile_id: str
    tool_name: str
    tool_input: Dict[str, Any]
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    # Permission-context fields — enable disambiguating parallel requests
    tool_use_id: Optional[str] = None
    agent_id: Optional[str] = None

    # Permission-context enrichment fields (SDK-shaped)
    title: Optional[str] = None
    display_name: Optional[str] = None
    description: Optional[str] = None
    decision_reason: Optional[str] = None
    blocked_path: Optional[str] = None

    # Set ONLY when this prompt was raised by a Task worker and redirected
    # onto its parent's session (see app/core/provider_agent_approvals).
    # Carries the asking worker's label + session id so the UI can tag it. None
    # on every ordinary permission request, and omitted from payloads/events when
    # None, so the non-worker path is unchanged.
    provider_agent: Optional[Dict[str, Any]] = None

    # Set ONLY on a prompt the owner answers in the assistant's conversation
    # (see app/core/owner_confirm): ``{question, chat_session_id?}``.
    assistant_confirm: Optional[Dict[str, Any]] = None

    # Request lifecycle state: "pending" | "deferred"
    state: str = "pending"

    # Async event for waiting on response
    response_event: asyncio.Event = field(default_factory=asyncio.Event)
    response: Optional[Dict[str, Any]] = None


@dataclass
class PermissionRule:
    """A saved permission rule"""
    id: str
    session_id: Optional[str]  # None = applies to all sessions
    profile_id: Optional[str]  # None = applies to all profiles
    tool_name: str
    tool_pattern: Optional[str]  # Optional pattern for tool input matching
    decision: PermissionDecision
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    # The API key that made a session rule, which covers only what that key
    # asked for. None = the owner's, for the whole chat.
    api_user_id: Optional[str] = None

    def matches(self, tool_name: str, tool_input: Dict[str, Any]) -> bool:
        """Check if this rule matches the given tool use"""
        if self.tool_name != tool_name and self.tool_name != "*":
            return False

        if not self.tool_pattern:
            return True

        if str(tool_name or "").endswith("chat-access__ChatHttpRequest"):
            # A batched call carries its requests in a list the generic match
            # cannot see. A Deny that names any request covers the call; an
            # Allow (or Defer) only one that names every request. A malformed
            # batch is refused by the tool, so only a Deny claims it.
            from app.core import vault_http_batch
            try:
                batch = vault_http_batch.items(tool_input)
            except ValueError:
                return self.decision == PermissionDecision.DENY
            if batch is not None:
                hits = [self._match_pattern(item) for item in batch]
                return any(hits) if self.decision == PermissionDecision.DENY else all(hits)

        # Pattern matching based on tool type
        return self._match_pattern(tool_input)

    def _match_pattern(self, tool_input: Dict[str, Any]) -> bool:
        """Match pattern against tool input"""
        pattern = self.tool_pattern

        # Handle different tool types
        if self.tool_name == "Bash":
            command = tool_input.get("command", "")
            return fnmatch.fnmatch(command, pattern)

        elif self.tool_name in ("Read", "Write", "Edit", "Glob"):
            file_path = tool_input.get("file_path") or tool_input.get("path") or ""
            return fnmatch.fnmatch(file_path, pattern)

        elif self.tool_name == "Grep":
            path = tool_input.get("path") or ""
            return fnmatch.fnmatch(path, pattern)

        elif self.tool_name == "WebFetch":
            url = tool_input.get("url", "")
            return fnmatch.fnmatch(url, pattern)

        # Generic: try to match against any string value in input
        for value in tool_input.values():
            if isinstance(value, str) and fnmatch.fnmatch(value, pattern):
                return True

        return False


class PermissionHandler:
    """
    Handles permission requests for tool uses with queue support.

    Key features:
    - Queue multiple permission requests per session
    - When a rule is created (e.g., "Allow Always"), automatically resolve
      all queued requests that match the new rule
    - Support session-level and profile-level rules
    - WebSocket integration for real-time permission UI
    """

    def __init__(self):
        # In-memory session rules (cleared when session ends)
        self._session_rules: Dict[str, List[PermissionRule]] = {}
        # Only this handler's live callbacks can install runner-local rules.
        self._active_requests: set[tuple[str, str]] = set()

    @staticmethod
    def _one_shot_only(payload: dict[str, Any]) -> bool:
        """Prompts requiring an individual decision, regardless of client version."""
        from app.core.model_override import PROMPT_TOOL

        return bool(
            payload.get("tool_name") in (PROMPT_TOOL, *OWNER_CARD_TOOLS)
            or (payload.get("provider_agent") or {}).get("remote_approval_id") is not None
            or payload.get("safety_check")
            or payload.get("skip_saved_rules")
        )

    def remember_scopes(self, session_id: str | None, payload: dict[str, Any]) -> list[str]:
        """Conservative UI advice, not authority to reject remembered answers.

        A peer or a released owner-confirm card may still stamp a session hint
        for the executing runner. Session memory ends on teardown/eviction,
        restart and each /query background turn's completion.
        """
        if (
            self._one_shot_only(payload)
            or not self.is_waiting(session_id, payload.get("request_id"))
        ):
            return ["none"]
        scopes = ["none", "session"]
        if payload.get("profile_id"):
            scopes.append("profile")
        return scopes

    async def request_permission(
        self,
        request_id: str,
        session_id: str,
        profile_id: str,
        tool_name: str,
        tool_input: Dict[str, Any],
        broadcast_func: callable,
        tool_use_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        title: Optional[str] = None,
        display_name: Optional[str] = None,
        description: Optional[str] = None,
        decision_reason: Optional[str] = None,
        blocked_path: Optional[str] = None,
        provider_agent: Optional[Dict[str, Any]] = None,
        mode_managed: bool = False,
        skip_saved_rules: bool = False,
        assistant_confirm: Optional[Dict[str, Any]] = None,
        safety_check: bool = False,
        cards: Optional[Cards] = None,
    ) -> Union[PermissionResultAllow, PermissionResultDeny, "_DeferSentinel"]:
        """
        Request permission for a tool use.

        This will:
        1. Check saved rules first (session and profile level)
        2. If no rule matches, queue the request and notify frontend
        3. Wait for user response

        Args:
            request_id: Unique ID for this request
            session_id: The chat session ID
            profile_id: The profile ID for this session
            tool_name: Name of the tool being requested
            tool_input: Tool input parameters
            broadcast_func: Async function to broadcast to WebSocket
            tool_use_id: tool_use_id from the permission callback's context
            agent_id: agent_id from the permission callback's context
            title: context title
            display_name: context display_name
            description: context description
            decision_reason: context decision_reason
            blocked_path: context blocked_path
            provider_agent: worker tag ({worker_session_id, label, ...})
                when this prompt was raised by a Task worker and
                redirected onto its parent's session. None otherwise, and then
                invisible in every payload and WS event.
            skip_saved_rules: always put the call to a person, even when a
                saved rule would decide it (the first computer-use grant in a
                session).
            assistant_confirm: ``{question, ...}`` when the owner answers
                this in the assistant's conversation (app/core/owner_confirm);
                the row then waits ``owner_confirm.TTL_SECONDS``.
            safety_check: the claude CLI asks because of a safety check
                only a person may pass; a switch to Bypass never releases it.
            cards: records the prompt, so the caller can withdraw it.

        Returns:
            PermissionResultAllow, PermissionResultDeny, or _DeferSentinel
        """
        cards = cards or Cards()
        key = (session_id, request_id)
        self._active_requests.add(key)
        try:
            return await self._request_permission_v2(
                request_id=request_id,
                session_id=session_id,
                profile_id=profile_id,
                tool_name=tool_name,
                tool_input=tool_input,
                broadcast_func=broadcast_func,
                tool_use_id=tool_use_id,
                agent_id=agent_id,
                title=title,
                display_name=display_name,
                description=description,
                decision_reason=decision_reason,
                blocked_path=blocked_path,
                provider_agent=provider_agent,
                mode_managed=mode_managed,
                skip_saved_rules=skip_saved_rules,
                assistant_confirm=assistant_confirm,
                safety_check=safety_check,
                cards=cards,
            )
        except asyncio.CancelledError:
            # The call that asked is gone (its client was evicted or crashed, or
            # the app is stopping), so no answer could reach it: its prompt goes
            # too, wherever it is shown. A proxy for a Task child on another
            # worker stays: that child still waits (remote_task_approvals).
            if (provider_agent or {}).get("remote_approval_id") is None:
                cards.shown()
                await asyncio.shield(cards.withdraw())
            raise
        finally:
            cards.shown()
            self._active_requests.discard(key)

    def is_waiting(self, session_id: str | None, request_id: str | None) -> bool:
        """Whether a call in this process is waiting on that prompt's answer."""
        return (session_id, request_id) in self._active_requests

    # ------------------------------------------------------------------
    # pending_interactions-backed permission flow
    #
    # The durable ``pending_interactions`` row is the single source of truth:
    # the executing runner blocks on it via
    # ``interaction_wait.await_interaction`` while ANY install answers it
    # directly against the shared table (no cloud_relay).
    # ``_session_rules`` (a purely local convenience) short-circuits future
    # prompts on the executing runner.
    # ------------------------------------------------------------------

    @staticmethod
    def _build_permission_payload(
        request_id: str,
        profile_id: str,
        tool_name: str,
        tool_input: Dict[str, Any],
        tool_use_id: Optional[str],
        agent_id: Optional[str],
        title: Optional[str],
        display_name: Optional[str],
        description: Optional[str],
        decision_reason: Optional[str],
        blocked_path: Optional[str],
        provider_agent: Optional[Dict[str, Any]] = None,
        assistant_confirm: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Assemble the JSONB payload persisted on a permission interaction row.

        Carries everything the answer/broadcast/rule-match paths need: the FE
        ``request_id`` (matched Python-side), the rule-match keys
        (``profile_id``/``tool_name``/``tool_input``), and the context
        enrichment fields. ``profile_id`` is internal-only and never surfaced
        in a WS event.

        ``provider_agent`` rides the SAME ``is not None`` guard as every
        enrichment field, so an ordinary prompt's payload never carries it.
        """
        payload: Dict[str, Any] = {
            "request_id": request_id,
            "profile_id": profile_id,
            "tool_name": tool_name,
            "tool_input": tool_input,
        }
        for key, value in (
            ("tool_use_id", tool_use_id),
            ("agent_id", agent_id),
            ("title", title),
            ("display_name", display_name),
            ("description", description),
            ("decision_reason", decision_reason),
            ("blocked_path", blocked_path),
            ("provider_agent", provider_agent),
            (OWNER_APPROVAL_KEY, assistant_confirm),
        ):
            if value is not None:
                payload[key] = value
        if not is_deferrable(tool_name):
            payload["deferrable"] = False
        return payload

    @staticmethod
    def _v2_pending_permissions(session_id: str) -> List[Dict[str, Any]]:
        """This session's pending, unexpired permission interaction rows."""
        from app.db import interactions

        return [
            r
            for r in interactions.get_pending_interactions(session_id)
            if r.get("kind") == PERMISSION_KIND
        ]

    def _v2_pending_count(self, session_id: str) -> int:
        return len(self._v2_pending_permissions(session_id))


    def _payload_row_to_dict(self, row: Dict[str, Any], state: str) -> Dict[str, Any]:
        """Serialize a permission interaction row to the request dict shape
        sent over the WebSocket."""
        payload = row.get("payload") or {}
        created = row.get("created_at")
        if hasattr(created, "isoformat"):
            created_at = created.isoformat()
        elif created is not None:
            created_at = str(created)
        else:
            created_at = ""
        d: Dict[str, Any] = {
            "session_id": row.get("session_id"),
            "request_id": payload.get("request_id"),
            "tool_name": payload.get("tool_name"),
            "tool_input": payload.get("tool_input"),
            "created_at": created_at,
            "state": state,
            "remember_scopes": self.remember_scopes(row.get("session_id"), payload),
        }
        for key in (
            "tool_use_id",
            "agent_id",
            "title",
            "display_name",
            "description",
            "decision_reason",
            "blocked_path",
            # Worker tag — present only on a redirected worker prompt.
            "provider_agent",
            # Present only on a prompt raised on an owner chat (voice reads it).
            OWNER_APPROVAL_KEY,
            # The same marker on a row an earlier build wrote.
            "assistant_confirm",
            # False only on a prompt that cannot be deferred (Switch model).
            "deferrable",
        ):
            if payload.get(key) is not None:
                d[key] = payload[key]
        return d

    async def _request_permission_v2(
        self,
        request_id: str,
        session_id: str,
        profile_id: str,
        tool_name: str,
        tool_input: Dict[str, Any],
        broadcast_func: "callable",
        tool_use_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        title: Optional[str] = None,
        display_name: Optional[str] = None,
        description: Optional[str] = None,
        decision_reason: Optional[str] = None,
        blocked_path: Optional[str] = None,
        provider_agent: Optional[Dict[str, Any]] = None,
        mode_managed: bool = False,
        skip_saved_rules: bool = False,
        assistant_confirm: Optional[Dict[str, Any]] = None,
        safety_check: bool = False,
        cards: Optional[Cards] = None,
    ) -> Union[PermissionResultAllow, PermissionResultDeny, "_DeferSentinel"]:
        """Table-backed request_permission."""
        from app.core import interaction_wait
        from app.db import interactions

        # This chat's own call in an owner chat (not a worker's redirected
        # prompt): another message from the owner answers it "not run yet"
        # instead of holding that message, and its prompt stays open (#523).
        own_confirm = assistant_confirm is not None and provider_agent is None
        if own_confirm:
            from app.core import owner_confirm as confirm_flow

        # Saved rules short-circuit on the executing runner (profile rules are
        # shared-DB, session rules are local).
        rule = None if skip_saved_rules else await asyncio.to_thread(
            self._check_rules, session_id, profile_id, tool_name, tool_input,
            worker_session_id=(provider_agent or {}).get("worker_session_id"),
        )
        # Safety checks still honour a saved refusal, but never a saved grant.
        if rule and (not safety_check or rule.decision == PermissionDecision.DENY):
            logger.debug(f"Permission for {tool_name} auto-resolved by rule: {rule.decision}")
            if rule.decision == PermissionDecision.ALLOW:
                return PermissionResultAllow(updated_input=tool_input)
            else:
                return PermissionResultDeny(message="Denied by saved rule")

        # Away mode never grants anything: a prompt nobody is watching is
        # deferred (denied with an explanation) instead of hanging the turn.
        try:
            from app.core.away_mode import defer_if_away
            deferred = await defer_if_away(session_id, f"permission for {tool_name}",
                                           asked_in=(provider_agent or {}).get("worker_session_id"))
        except Exception:  # noqa: BLE001 — fall back to asking as usual
            logger.warning("Away-mode check failed for %s", session_id, exc_info=True)
            deferred = None
        if deferred:
            return PermissionResultDeny(message=deferred)

        if own_confirm and agent_id is None and not blocked_path:
            # The owner said yes after this exact call was answered "not run
            # yet": that yes stands in for the ask itself, once, in the turn
            # that told the agent to run it again. It never outranks a saved
            # Deny, Away or a blocked path, and a subagent never spends the
            # main chat's pass (#523).
            saved = await asyncio.to_thread(self._check_rules, session_id, profile_id, tool_name, tool_input)
            if not (saved and saved.decision == PermissionDecision.DENY) and (
                confirm_flow.take_approved_once(session_id, tool_name, tool_input)
            ):
                return PermissionResultAllow(updated_input=tool_input)

        payload = self._build_permission_payload(
            request_id, profile_id, tool_name, tool_input, tool_use_id,
            agent_id, title, display_name, description, decision_reason,
            blocked_path, provider_agent, assistant_confirm,
        )
        if mode_managed and not provider_agent:
            payload["mode_managed"] = True
        if safety_check:
            payload["safety_check"] = True
        if skip_saved_rules:
            # A person decides this one call, so the prompt offers no "always".
            payload["skip_saved_rules"] = True
        asker = await run_sync(api_user_scope.card_asked_by, session_id, payload)
        if asker:
            payload[api_user_scope.ASKED_BY_KEY] = asker
        ttl_seconds = PERMISSION_TTL_SECONDS
        if assistant_confirm is not None:
            from app.core.owner_confirm import TTL_SECONDS as ttl_seconds
        cards = cards or Cards()
        row = await cards.open(session_id, request_id, lambda: asyncio.to_thread(
            interactions.create_interaction,
            session_id, PERMISSION_KIND, payload, ttl_seconds,
        ))
        if row is None:
            return PermissionResultDeny(message="Request cancelled")
        interaction_id = row["id"]
        from app.core.session_snooze import wake_soon
        wake_soon(session_id)  # needs the owner: a snooze ends early

        # Live before anything can show the prompt: the owner can answer a chat
        # prompt while its delivery is still returning.
        with interaction_wait.awaiting(interaction_id):
            # Queue position counts this session's pending permission rows (the row
            # just created is included).
            queue_position = self._v2_pending_count(session_id)

            # Broadcast the permission_request event (transient request object).
            request = PermissionRequest(
                request_id=request_id,
                session_id=session_id,
                profile_id=profile_id,
                tool_name=tool_name,
                tool_input=tool_input,
                tool_use_id=tool_use_id,
                agent_id=agent_id,
                title=title,
                display_name=display_name,
                description=description,
                decision_reason=decision_reason,
                blocked_path=blocked_path,
                provider_agent=provider_agent,
                assistant_confirm=assistant_confirm,
            )
            await self._broadcast_permission_request(request, queue_position, broadcast_func)

            # Durable lifecycle event: emit AFTER the WS broadcast, swallowed
            # on failure so a log append can never break the permission flow.
            from app.core import interaction_events

            await interaction_events.emit_interaction_requested(
                session_id, interaction_id, request_id, PERMISSION_KIND, payload,
            )
            cards.shown()

            # Connector funnel: sessions owned by a connector conversation have
            # their prompts delivered to the platform (Discord buttons, ...) —
            # best-effort, AFTER the durable row exists so the normal web/mobile
            # answer paths stay authoritative even when delivery fails. Also after
            # the event above: a chat reply can answer the request as soon as it
            # is sent, and the log must not record it as asked after that.
            try:
                from app.core.connector_permissions import deliver_permission_prompt

                await deliver_permission_prompt(
                    session_id=session_id,
                    request_id=request_id,
                    tool_name=tool_name,
                    tool_input=tool_input,
                    description=description or title or f"Allow {display_name or tool_name}?",
                    interaction_id=interaction_id,
                )
            except Exception:  # noqa: BLE001 — the funnel must never break the flow
                logger.debug(
                    "connector permission funnel failed", exc_info=True
                )

            logger.debug(f"Permission request persisted (v2): {request_id} for {tool_name}")

            # Block on the durable row: a peer install's answer wakes us via the
            # gateway NOTIFY; a local answer wakes us in-process. The adapter also
            # honours its own local expires_at deadline so a dead sweeper never
            # wedges the turn.
            # A mode update can race the insert/broadcast above. Recheck after the
            # row is visible, as well as sweeping existing rows from the setter.
            from app.core.away_mode import answers_questions_async, card_owner, release_pending_approvals
            if await answers_questions_async(session_id, owner=card_owner(payload)):
                await release_pending_approvals(session_id)
            if payload.get("mode_managed"):
                from app.core.session_pool import get_session_pool
                state = get_session_pool().peek(session_id)
                if state and state.is_connected:
                    await self.resolve_mode_permissions(session_id, state, asker)
            result_row = await interaction_wait.await_interaction(
                interaction_id, session_id, float(ttl_seconds),
                release=confirm_flow.is_parked if own_confirm else None,
            )

        state = (result_row or {}).get("state")
        if own_confirm and state == "pending" and confirm_flow.is_parked(result_row):
            # The owner sent another message while this call waited. The card
            # stays pending and answerable; the call is let go now with a
            # placeholder result, so the owner's message reaches the model.
            # ``released`` is written first, guarded on the row still being
            # pending: a yes or no that won meanwhile is returned below as
            # usual instead, so one yes never both runs the call and admits it
            # again (#523).
            if await asyncio.to_thread(interactions.mark_interaction_released, interaction_id):
                from app.core import session_runtime

                # Handed to the engine FIRST, so the engine folds it into this
                # very result.
                await session_runtime.try_steer_pending(session_id)
                return PermissionResultDeny(message=confirm_flow.NOT_RUN_YET)
            result_row = await asyncio.to_thread(interactions.get_interaction, interaction_id)
            state = (result_row or {}).get("state")
        if state == "pending" and not await self._expire_lapsed(session_id, interaction_id, request_id):
            # An answer (or cancel) won the race with the deadline: it stands.
            result_row = await asyncio.to_thread(interactions.get_interaction, interaction_id)
            state = (result_row or {}).get("state")
        if result_row is None or state in ("expired", "pending"):
            # Timed out — durably expired, or the local deadline lapsed with the
            # row still pending. Dismiss the modal + deny.
            try:
                await broadcast_func({
                    "type": "permission_timeout",
                    "session_id": session_id,
                    "request_id": request_id,
                })
            except Exception:
                pass
            return PermissionResultDeny(message="Permission request timed out")
        if state == "cancelled":
            return PermissionResultDeny(message="Request cancelled")

        answer = result_row.get("answer") or {}
        # Replay both patterned and tool-wide session rules on the executing
        # runner before the next call. Profile rules are already DB-backed.
        payload_row = result_row.get("payload") or {}
        if answer.get("remember") == "session" and not self._one_shot_only(payload_row):
            self._add_session_rule_idempotent(
                session_id,
                payload_row.get("tool_name", ""),
                answer.get("pattern"),
                answer.get("decision", "allow"),
                answer.get("remember_for"),
            )
        decision = answer.get("decision")
        if decision == "defer":
            return _DeferSentinel()
        if decision == "allow" or answer.get("behavior") == "allow":
            return PermissionResultAllow(
                updated_input=answer.get("updatedInput", tool_input)
            )
        return PermissionResultDeny(
            message=answer.get("message", "Permission denied")
        )

    async def _expire_lapsed(self, session_id: str, interaction_id: str,
                             request_id: str) -> bool:
        """Close a prompt whose wait ran out while its row was still pending.

        Without this the card stayed answerable until the next sweep, so the
        caller could ask the same question again beside it and a late Yes could
        land on a call that was already refused. False when an answer, cancel
        or sweep closed the row first; True otherwise, also when the write
        failed (the call is still refused and the sweeper expires the row).
        """
        from app.core import interaction_events, interaction_wait
        from app.db import interactions

        try:
            if not await asyncio.to_thread(interactions.expire_interaction, interaction_id):
                return False
        except Exception:  # noqa: BLE001 — the sweeper retries; the call is refused
            logger.warning("Could not expire timed-out permission row %s", interaction_id,
                           exc_info=True)
            return True
        interaction_wait.notify_changed(session_id)
        await interaction_events.emit_interaction_expired(session_id, interaction_id, request_id, "ttl")
        # Every device drops the card, not only the tab that owns the call.
        user_id = await self._resolve_user_id(session_id)
        if user_id:
            try:
                from app.core.sync_engine import sync_engine

                await sync_engine.broadcast_user_permission(user_id, {
                    "type": "permission_timeout", "session_id": session_id, "request_id": request_id,
                })
            except Exception:  # noqa: BLE001 — delivery is best-effort
                logger.warning("Permission timeout fan-out failed (session=%s request=%s)",
                               session_id, request_id, exc_info=True)
        return True

    async def _respond_v2(
        self,
        request_id: str,
        session_id: str,
        decision: Literal["allow", "deny", "defer"],
        remember: Optional[Literal["none", "session", "profile"]],
        pattern: Optional[str],
        broadcast_func: Optional["callable"],
        answered_by_device: Optional[str],
        shown_scope: Optional[str] = None,
        owner_card: bool = False,
        sender: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Table-backed respond. Resolves against the shared row so any install
        can answer relay-free."""
        from app.core import interaction_wait
        from app.db import interactions

        row = next(
            (
                r
                for r in self._v2_pending_permissions(session_id)
                if (r.get("payload") or {}).get("request_id") == request_id
            ),
            None,
        )
        if row is None:
            return {"error": "Request not found"}
        payload = row.get("payload") or {}
        if decision not in ("allow", "deny", "defer"):
            return {"error": "Invalid permission decision"}
        key = None
        if sender is not None:
            refusal = await run_sync(api_user_scope.answer_refusal, sender, session_id, payload)
            if refusal:
                return {"error": refusal, "needs_card": True}
            key = await run_sync(api_user_scope.sender_key, sender, session_id)
        if key and remember == "profile":
            remember = "session"  # An agent's saved rules are the owner's to make.
        if decision == "allow" and not scope_was_shown(payload, shown_scope):
            # Left pending: bulk allow, voice that could not say it all, a chat
            # reply and an older client all send the owner to the card instead.
            own = payload.get("tool_name") in OWNER_CARD_TOOLS
            return {"error": OWN_CARD_ONLY if own else WATCH_NEEDS_CARD, "needs_card": True}
        if decision == "allow" and payload.get("tool_name") in OWNER_CARD_TOOLS and owner_card is not True:
            # Left pending: a preview link, another person's device, an API
            # key, the voice model and a chat reply cannot spend a reset.
            return {"error": OWNER_NEEDS_CARD, "needs_card": True}
        if self._one_shot_only(payload):
            # These prompts always need their own explicit decision. An older
            # client's "Always" must neither save a rule nor answer other prompts.
            remember, pattern = None, None
        if decision != "defer" and remember not in (None, "none", "session", "profile"):
            return {"error": "Invalid remember scope"}
        if decision != "defer" and remember == "profile" and not payload.get("profile_id"):
            # Refuse before consuming the interaction: a null/empty agent would
            # otherwise fail the permission_rules FK after the answer committed.
            return {
                "error": "Remember scope unavailable",
                "remember_scopes": self.remember_scopes(session_id, payload),
            }
        if decision == "defer" and not is_deferrable(payload.get("tool_name")):
            # Nobody would wait for the re-shown prompt's answer. Leave the
            # row pending so the owner can still approve or deny it.
            return {"error": "This prompt cannot be deferred. Approve or deny it."}

        # Defer: answer THIS row {decision: defer}; the requeue path later
        # mints a fresh pending row with the same request_id. The awaiting
        # request_permission translates the answered-defer row to a
        # _DeferSentinel.
        if decision == "defer":
            if not await run_sync(
                interactions.answer_interaction,
                row["id"], {"decision": "defer"}, answered_by_device
            ):
                # Lost the TOCTOU — a concurrent responder already answered
                # this row. A defer must not report success or broadcast when it
                # did not actually resolve anything.
                return {"error": "Request not found"}
            interaction_wait.notify_changed(session_id)
            if broadcast_func:
                await broadcast_func({
                    "type": "permission_queue_update",
                    "session_id": session_id,
                    "resolved_ids": [request_id],
                    "deferred_ids": [request_id],
                    "remaining_count": self._v2_pending_count(session_id),
                })
            # Durable lifecycle event: the guarded UPDATE won above, so
            # emit exactly one interaction.answered. AFTER the WS broadcast.
            from app.core import interaction_events

            await interaction_events.emit_interaction_answered(
                session_id, row["id"], request_id, {"decision": "defer"},
            )
            return {
                "resolved": True,
                "deferred": True,
                "auto_resolved_count": 0,
                "auto_resolved_ids": [],
            }

        tool_input = payload.get("tool_input") or {}
        if decision == "allow":
            answer = {"decision": "allow", "behavior": "allow", "updatedInput": tool_input}
        else:
            answer = {"decision": "deny", "behavior": "deny", "message": OWNER_DENIAL}
        # Ride a session-remember hint on the shared answer JSONB so the
        # EXECUTING runner (possibly a different install than the one answering)
        # learns the rule and short-circuits identical follow-ups. Stamp BEFORE
        # the guarded update so the lost-race branch below discards it with
        # every other side effect. (profile rules are DB-persisted and already
        # shared.)
        if remember == "session":
            answer["remember"] = "session"
            answer["pattern"] = pattern
            if key:
                answer["remember_for"] = key
        if not await run_sync(
            interactions.answer_interaction, row["id"], answer, answered_by_device
        ):
            # Lost the TOCTOU — a concurrent responder already answered this
            # row, or it expired between the pending read and here. Report the
            # not-resolved shape and leave NO side effects: no remember rule, no
            # defer requeue, no wake.
            return {"error": "Request not found"}
        interaction_wait.notify_changed(session_id)

        resolved_ids: List[str] = []
        resolved_emits: List[tuple] = []
        if remember and remember != "none":
            profile_id = payload.get("profile_id") or ""
            rule = PermissionRule(
                id=f"rule-{datetime.now().timestamp()}",
                session_id=session_id if remember == "session" else None,
                profile_id=profile_id if remember == "profile" else None,
                tool_name=payload.get("tool_name", ""),
                tool_pattern=pattern,
                decision=PermissionDecision(decision),
                api_user_id=key,
            )
            if remember == "session":
                self._add_session_rule_idempotent(
                    session_id, rule.tool_name, rule.tool_pattern, decision, key,
                )
            else:
                # Awaited, not fire-and-forget: the rule must be durable before
                # the next permission check consults it.
                await run_sync(
                    database.add_permission_rule,
                    profile_id=profile_id,
                    tool_name=rule.tool_name,
                    tool_pattern=rule.tool_pattern,
                    decision=rule.decision.value,
                )
            resolved_ids, resolved_emits = await asyncio.to_thread(
                self._v2_resolve_matching, session_id, rule, answered_by_device, sender,
            )
            if resolved_ids:
                interaction_wait.notify_changed(session_id)
                if broadcast_func:
                    await broadcast_func({
                        "type": "permission_queue_update",
                        "session_id": session_id,
                        "resolved_ids": resolved_ids,
                        "remaining_count": self._v2_pending_count(session_id),
                    })

        # Durable lifecycle events: each guarded UPDATE that won emits
        # exactly one interaction.answered, AFTER the notify_changed + WS
        # broadcast above. The primary row plus every sibling row auto-resolved
        # by a remember rule.
        from app.core import interaction_events

        await interaction_events.emit_interaction_answered(
            session_id, row["id"], request_id, answer,
        )
        for emit_interaction_id, emit_request_id, emit_answer in resolved_emits:
            await interaction_events.emit_interaction_answered(
                session_id, emit_interaction_id, emit_request_id, emit_answer,
            )
        # An owner-chat approval whose call was let go "not run yet" has no
        # waiter: the agent is told (#523). That covers the row answered here
        # and every sibling a remembered rule just answered with it. Each is
        # read back as answered and judged on ``released`` alone (a park and
        # release from another device may land after the read above), so only
        # a call its waiter really let go counts.
        settled = [(row["id"], decision)] if approval_of(payload) else []
        settled += [
            (emit_id, (emit_answer or {}).get("decision"))
            for emit_id, _rid, emit_answer in resolved_emits
        ]
        if settled:
            from app.core import owner_confirm
            from app.db import interactions as interactions_db

            for settled_id, settled_decision in settled:
                answered = await run_sync(interactions_db.get_interaction, settled_id)
                if owner_confirm.is_released(answered):
                    await owner_confirm.answered_elsewhere(
                        session_id, answered, settled_decision,
                    )

        return {
            "resolved": True,
            "auto_resolved_count": len(resolved_ids),
            "auto_resolved_ids": resolved_ids,
        }

    def _v2_resolve_matching(
        self,
        session_id: str,
        rule: PermissionRule,
        answered_by_device: Optional[str],
        sender: Optional[Mapping[str, Any]] = None,
    ) -> tuple:
        """Answer every OTHER pending permission row matching ``rule`` that
        ``sender`` may answer.

        Returns ``(resolved_request_ids, emits)`` where ``emits`` is a list of
        ``(interaction_id, request_id, answer)`` tuples for every row whose
        guarded UPDATE won — the async caller emits the durable
        ``interaction.answered`` events, one per winning transition. Blocking.
        """
        from app.db import interactions

        by_key = sender is not None and api_user_scope.sender_key(sender, session_id) is not None
        resolved: List[str] = []
        emits: List[tuple] = []
        for r in self._v2_pending_permissions(session_id):
            payload = r.get("payload") or {}
            # Safety checks, remote proxies and model switches require their
            # own explicit answer even when an ordinary sibling is remembered.
            if self._one_shot_only(payload):
                continue
            if not rule.matches(payload.get("tool_name", ""), payload.get("tool_input") or {}):
                continue
            if by_key and api_user_scope.key_answer_refusal(session_id, payload):
                continue
            if rule.decision == PermissionDecision.ALLOW:
                answer = {
                    "decision": "allow",
                    "behavior": "allow",
                    "updatedInput": payload.get("tool_input") or {},
                }
            else:
                answer = {"decision": "deny", "behavior": "deny", "message": "Denied by rule"}
            # When the triggering rule is a session-remember (session_id set;
            # profile rules leave it None), stamp the same hint onto each
            # batch-resolved row so the executing runner installs the rule when
            # that row's waiter wakes — matching the direct-answer stamping.
            if rule.session_id is not None:
                answer["remember"] = "session"
                answer["pattern"] = rule.tool_pattern
                if rule.api_user_id:
                    answer["remember_for"] = rule.api_user_id
            if interactions.answer_interaction(r["id"], answer, answered_by_device):
                rid = payload.get("request_id")
                if rid is not None:
                    resolved.append(rid)
                emits.append((r["id"], rid, answer))
        return resolved, emits

    def _add_session_rule_idempotent(
        self,
        session_id: str,
        tool_name: str,
        pattern: Optional[str],
        decision: str,
        api_user_id: Optional[str] = None,
    ) -> None:
        """Install a session-scoped rule locally if an identical one is absent.

        A ``remember: "session"`` answer stamps its rule hint into the shared
        interaction row; the EXECUTING runner — which need not be the install that
        answered — replays it here so identical follow-up requests short-circuit in
        :meth:`_check_rules`. Idempotent: repeated waiter wakes add no duplicate.
        The rule shape matches the local one stored by the respond path.
        """
        rules = self._session_rules.setdefault(session_id, [])
        for existing in rules:
            if (
                existing.tool_name == tool_name
                and existing.tool_pattern == pattern
                and existing.decision.value == decision
                and existing.api_user_id in (None, api_user_id)
            ):
                return
        rules.append(
            PermissionRule(
                id=f"rule-{datetime.now().timestamp()}",
                session_id=session_id,
                profile_id=None,
                tool_name=tool_name,
                tool_pattern=pattern,
                decision=PermissionDecision(decision),
                api_user_id=api_user_id,
            )
        )

    async def _requeue_deferred_v2(
        self,
        session_id: str,
        broadcast_func: Optional["callable"],
    ) -> List[str]:
        """Table-backed requeue: mint a fresh pending row (same request_id,
        fresh TTL) for each not-yet-requeued deferred row."""
        from app.core import interaction_wait
        from app.db import interactions

        requeued_ids: List[str] = []
        new_payloads: List[Dict[str, Any]] = []
        # (new_interaction_id, request_id, payload) for each freshly minted row,
        # so the durable interaction.requested events fire after the WS
        # re-broadcast below.
        requested_emits: List[tuple] = []
        for r in await run_sync(
            interactions.get_answered_interactions, session_id, PERMISSION_KIND
        ):
            answer = r.get("answer") or {}
            if answer.get("decision") != "defer" or answer.get("requeued"):
                continue
            payload = r.get("payload") or {}
            await run_sync(interactions.mark_interaction_requeued, r["id"])
            if not is_deferrable(payload.get("tool_name")):
                # Deferred before defer was refused for it: its caller already
                # got a refusal, so a re-shown card could not start anything.
                continue
            new_row = await run_sync(
                interactions.create_interaction,
                session_id, PERMISSION_KIND, payload, PERMISSION_TTL_SECONDS,
            )
            rid = payload.get("request_id")
            if rid is not None:
                requeued_ids.append(rid)
            new_payloads.append(payload)
            requested_emits.append((new_row["id"], rid, payload))

        if requeued_ids:
            interaction_wait.notify_changed(session_id)
            from app.core.session_snooze import wake_soon
            wake_soon(session_id)  # asks the owner again: a snooze ends early

        # Re-broadcast each requeued request. The caller (the chat socket's
        # requeue_deferred_permissions) confirms with the one
        # permission_queue_update frame, sent even when nothing was requeued.
        if broadcast_func:
            for payload in new_payloads:
                queue_position = self._v2_pending_count(session_id)
                request = PermissionRequest(
                    request_id=payload.get("request_id", ""),
                    session_id=session_id,
                    profile_id=payload.get("profile_id", ""),
                    tool_name=payload.get("tool_name", ""),
                    tool_input=payload.get("tool_input") or {},
                    tool_use_id=payload.get("tool_use_id"),
                    agent_id=payload.get("agent_id"),
                    title=payload.get("title"),
                    display_name=payload.get("display_name"),
                    description=payload.get("description"),
                    decision_reason=payload.get("decision_reason"),
                    blocked_path=payload.get("blocked_path"),
                    provider_agent=payload.get("provider_agent"),
                    assistant_confirm=approval_of(payload),
                )
                await self._broadcast_permission_request(request, queue_position, broadcast_func)

        # Durable lifecycle events: a requeue mints a fresh pending row
        # with a NEW interaction_id (same FE request_id), so emitting a second
        # interaction.requested is correct. AFTER the WS re-broadcast.
        from app.core import interaction_events

        for new_interaction_id, rid, payload in requested_emits:
            await interaction_events.emit_interaction_requested(
                session_id, new_interaction_id, rid, PERMISSION_KIND, payload,
            )

        # A manual re-show is another prompt-creation path. With Away on it
        # must not leave a fresh card parked after the toggle sweep ran.
        from app.core.away_mode import answers_questions_async, card_owner, release_pending_approvals
        asked = {card_owner(payload) for _, _, payload in requested_emits} or {None}
        away = [await answers_questions_async(session_id, owner=owner) for owner in asked]
        if any(away):
            await release_pending_approvals(session_id)
            if all(away):
                return []
        return requeued_ids

    async def _broadcast_permission_request(
        self,
        request: "PermissionRequest",
        queue_position: int,
        broadcast_func: callable,
    ) -> None:
        """Build and broadcast a permission_request event for the given request."""
        permission_event = {
            "type": "permission_request",
            "session_id": request.session_id,
            "request_id": request.request_id,
            "tool_name": request.tool_name,
            "tool_input": request.tool_input,
            "queue_position": queue_position,
            "queue_total": queue_position,
        }
        # Include permission-context fields when available
        if request.tool_use_id:
            permission_event["tool_use_id"] = request.tool_use_id
        if request.agent_id:
            permission_event["agent_id"] = request.agent_id
        # Include context enrichment fields when available
        if request.title is not None:
            permission_event["title"] = request.title
        if request.display_name is not None:
            permission_event["display_name"] = request.display_name
        if request.description is not None:
            permission_event["description"] = request.description
        if request.decision_reason is not None:
            permission_event["decision_reason"] = request.decision_reason
        if request.blocked_path is not None:
            permission_event["blocked_path"] = request.blocked_path
        # Structured worker tag, present ONLY on a Task worker's prompt
        # redirected onto its parent. Absent on every ordinary request.
        if request.provider_agent is not None:
            permission_event["provider_agent"] = request.provider_agent
        # Raised on an owner chat; the client shows its ordinary prompt.
        if request.assistant_confirm is not None:
            permission_event[OWNER_APPROVAL_KEY] = request.assistant_confirm
        if not is_deferrable(request.tool_name):
            permission_event["deferrable"] = False

        # ── Delivery leg 1: the origin socket that owns this query ───────────
        # Best-effort: a dead/closing socket must never propagate out of here,
        # or an origin-socket failure would abort the whole broadcast and leave
        # the caller's flow half-done (a redirected worker prompt's delivery is
        # two-legged and each leg is individually swallowed; this matches it).
        try:
            await broadcast_func(permission_event)
        except Exception:  # noqa: BLE001 — delivery is best-effort
            logger.warning(
                "Permission prompt origin broadcast failed (session=%s request=%s)",
                request.session_id, request.request_id, exc_info=True,
            )

        # ── Delivery leg 2: user-wide device fan-out ─────────────────────────
        # Mirrors ``provider_agent_approvals.deliver_to_parent``: the origin
        # socket only reaches the tab that owns the query, which may be closed,
        # headless, or on another device. The frame carries its own session_id
        # and request_id, so the frontend routes and dedupes it.
        user_id = await self._resolve_user_id(request.session_id)
        if user_id:
            try:
                from app.core.sync_engine import sync_engine

                await sync_engine.broadcast_user_permission(user_id, permission_event)
            except Exception:  # noqa: BLE001 — delivery is best-effort
                logger.warning(
                    "Permission prompt device fan-out failed (session=%s request=%s)",
                    request.session_id, request.request_id, exc_info=True,
                )

    async def _resolve_user_id(self, session_id: str) -> Optional[str]:
        """Owning user for a session, keyed exactly as the sync engine registers.

        ``sync_engine._user_connections`` is keyed by the value /ws/chat computes
        at connect time — ``api_user_id or "admin"`` (app/api/websocket.py) — so
        the session row's ``api_user_id`` maps to it with the same fallback (the
        identical mapping already used by ``app/core/streaming_status.py``).
        Returns ``None`` when the row is missing or the lookup fails; leg 2 is
        then simply skipped, exactly as it is for an unknown user.
        """
        try:
            from app.db import sessions as sessions_db

            row = await asyncio.to_thread(sessions_db.get_session, session_id)
        except Exception:  # noqa: BLE001 — fan-out is best-effort
            logger.warning(
                "Permission prompt user lookup failed (session=%s)",
                session_id, exc_info=True,
            )
            return None
        if not row:
            return None
        return row.get("api_user_id") or "admin"

    async def resolve_mode_permissions(
        self, session_id: str, state, sender: Optional[Mapping[str, Any]] = None,
        *, mode: Optional[str] = None,
    ) -> None:
        """Release only this run's ordinary prompts covered by its live mode
        (or ``mode``), and of those only what ``sender``, who set it, may answer.

        Vault requests, questions, screen-access prompts and redirected worker
        prompts retain their own explicit answer. No remembered rules are added.
        """
        from app.core.session_modes import (
            effective_permission_mode,
            mode_approves_without_prompt,
            session_edit_roots,
        )

        rows = await run_sync(self._v2_pending_permissions, session_id)
        for row in rows:
            payload = row.get("payload") or {}
            if not payload.get("mode_managed") or payload.get("provider_agent"):
                continue
            covering = effective_permission_mode(
                mode or state.callback_refs.get("permission_mode"),
                delegated=getattr(state.adapter, "_is_delegated", False),
            )
            # The same folders the approver that raised the prompt read (see
            # ``callback_refs`` in query_engine): switching to Accept Edits
            # releases a waiting edit of a project file, not one outside it.
            if not mode_approves_without_prompt(
                covering, payload.get("tool_name", ""), payload.get("tool_input"),
                cwd=state.callback_refs.get("cwd"),
                extra_roots=session_edit_roots(
                    session_id, state.callback_refs.get("cwd"),
                    state.callback_refs.get("add_dirs"),
                ),
            ):
                continue
            if payload.get("safety_check"):
                # A safety check only a person may pass is never released by
                # a mode: Bypass refuses such calls outright and Ask leaves
                # them to the person already asked (#105).
                continue
            if covering != "bypassPermissions":
                rule = await run_sync(self.saved_rule, session_id, payload.get("profile_id"),
                                      payload.get("tool_name"), payload.get("tool_input") or {})
                if rule is not None and rule.decision == PermissionDecision.DENY:
                    continue
            await self.respond(
                request_id=payload["request_id"], session_id=session_id, decision="allow",
                broadcast_func=state.callback_refs.get("broadcast_func"), sender=sender,
            )

    async def respond(
        self,
        request_id: str,
        session_id: str,
        decision: Literal["allow", "deny", "defer"],
        remember: Optional[Literal["none", "session", "profile"]] = None,
        pattern: Optional[str] = None,
        broadcast_func: Optional[callable] = None,
        answered_by_device: Optional[str] = None,
        shown_scope: Optional[str] = None,
        owner_card: bool = False,
        sender: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Respond to a permission request.

        If remember is set (and decision != defer), creates a rule and
        auto-resolves matching queued requests.

        Args:
            request_id: The request to respond to
            session_id: The session ID
            decision: "allow", "deny", or "defer"
            remember: Scope to remember the decision (ignored when decision == "defer")
            pattern: Optional pattern for the rule (ignored when decision == "defer")
            broadcast_func: Function to broadcast queue updates
            answered_by_device: Device id of the answering install.
            shown_scope: the whole scope the answering surface showed (a watch
                confirmation's own card, or voice that said all of it). An
                Allow of a watch confirmation without it is refused.
            owner_card: the install owner answered on the card itself, as the
                chat socket decided from its authenticated principal. Without
                it an Allow of an :data:`OWNER_CARD_TOOLS` prompt is refused.
            sender: who answered, as the host authenticated them
                (``api_user_scope.answer_refusal``). None is the app itself,
                applying a decision already made.

        Returns:
            Info about resolved requests
        """
        return await self._respond_v2(
            request_id=request_id,
            session_id=session_id,
            decision=decision,
            remember=remember,
            pattern=pattern,
            broadcast_func=broadcast_func,
            answered_by_device=answered_by_device,
            shown_scope=shown_scope,
            owner_card=owner_card,
            sender=sender,
        )

    def saved_rule(
        self,
        session_id: Optional[str],
        profile_id: Optional[str],
        tool_name: str,
        tool_input: Dict[str, Any],
        asking: Optional[Callable[[], Optional[str]]] = None,
    ) -> Optional[PermissionRule]:
        """The saved rule that decides this call, or None: a Deny in either
        scope, else the first match, session-level before the agent's.
        ``asking`` is the call's ``api_user_scope.asking_key_once``. Blocking.

        The approver consults it before a permission MODE approves a call on
        its own: a remembered Deny beats Accept Edits (and the CLI's Auto) the
        way Claude Code's deny rules beat its modes. Bypass never asks.
        """
        return self._check_rules(session_id or "", profile_id or "", tool_name, tool_input, asking=asking)

    def sessions_denying(
        self, tool_name: str, tool_input: Dict[str, Any], asking: Optional[Callable[[], Optional[str]]] = None,
    ) -> set:
        """The sessions holding a remembered Deny for this call. One an API key
        saved counts only for that key's requests, which ``asking`` tells.
        Blocking only when such a rule matches."""
        names = self._rule_names(tool_name)
        return {
            session_id for session_id, rules in list(self._session_rules.items())
            if any(rule.decision == PermissionDecision.DENY and rule.matches(name, tool_input)
                   and (rule.api_user_id is None or asking is None or rule.api_user_id == asking())
                   for rule in list(rules) for name in names)
        }

    @staticmethod
    def _rule_names(tool_name: str) -> List[str]:
        """The names a saved rule for ``tool_name`` may carry (see ``_check_rules``)."""
        if tool_name.startswith(_BRIDGE_PREFIX):
            return [tool_name]
        return [tool_name, _BRIDGE_PREFIX + tool_name]

    def _check_rules(
        self,
        session_id: str,
        profile_id: str,
        tool_name: str,
        tool_input: Dict[str, Any],
        worker_session_id: Optional[str] = None,
        asking: Optional[Callable[[], Optional[str]]] = None,
    ) -> Optional[PermissionRule]:
        """Check if any saved rule matches this tool use, which
        ``worker_session_id`` made when it is a Task worker's. Blocking.

        A matching Deny wins over every matching Allow, whichever scope each
        was saved in and whichever is newer.

        A rule saved under the bridge's spelling of the same tool
        (``mcp__fluid_bundled__<name>``) applies when no rule names it
        directly: Antigravity cards carried that spelling before they named
        the registry tool, and those rules must keep deciding. A saved Deny
        in either spelling is also enforced ahead of this approver
        (``HarnessAdapter._saved_rule_decision``).
        """
        names = self._rule_names(tool_name)
        asking = asking or api_user_scope.asking_key_once(worker_session_id or session_id)
        db_rules = None
        first = None
        for name in names:
            # Check session-level rules first (more specific)
            for rule in list(self._session_rules.get(session_id, ())):
                if rule.matches(name, tool_input) and (
                        rule.api_user_id is None or rule.api_user_id == asking()):
                    if rule.decision == PermissionDecision.DENY:
                        return rule
                    first = first or rule

            # Check profile-level rules from database
            if db_rules is None:
                db_rules = database.get_permission_rules(profile_id=profile_id)
            for rule_data in db_rules:
                rule = PermissionRule(
                    id=rule_data["id"],
                    session_id=None,
                    profile_id=rule_data["profile_id"],
                    tool_name=rule_data["tool_name"],
                    tool_pattern=rule_data.get("tool_pattern"),
                    decision=PermissionDecision(rule_data["decision"])
                )
                if rule.matches(name, tool_input):
                    if rule.decision == PermissionDecision.DENY:
                        return rule
                    first = first or rule

        return first

    def get_pending_requests(self, session_id: str) -> List[Dict[str, Any]]:
        """Get all pending permission requests for a session"""
        return [
            self._payload_row_to_dict(row, "pending")
            for row in self._v2_pending_permissions(session_id)
        ]

    def get_deferred_requests(self, session_id: str) -> List[Dict[str, Any]]:
        """Get all deferred permission requests for a session"""
        from app.db import interactions

        out: List[Dict[str, Any]] = []
        for row in interactions.get_answered_interactions(session_id, PERMISSION_KIND):
            answer = row.get("answer") or {}
            if answer.get("decision") != "defer" or answer.get("requeued"):
                continue
            if not is_deferrable((row.get("payload") or {}).get("tool_name")):
                continue
            out.append(self._payload_row_to_dict(row, "deferred"))
        return out

    async def requeue_deferred(
        self,
        session_id: str,
        broadcast_func: Optional[callable] = None,
    ) -> List[str]:
        """
        Move all deferred requests for a session back to pending and re-broadcast
        each one as a ``permission_request``.

        Returns the list of requeued request_ids; the caller reports them (the
        chat socket's ``permission_queue_update``).
        """
        return await self._requeue_deferred_v2(session_id, broadcast_func)

    def get_queue_count(self, session_id: str) -> int:
        """Get count of pending requests for a session"""
        return self._v2_pending_count(session_id)

    async def cancel_request(self, request_id: str, session_id: str) -> bool:
        """Cancel a pending permission request"""
        from app.core import interaction_wait
        from app.db import interactions

        row = next(
            (
                r
                for r in self._v2_pending_permissions(session_id)
                if (r.get("payload") or {}).get("request_id") == request_id
            ),
            None,
        )
        if row is None:
            return False
        cancelled = await run_sync(interactions.cancel_interaction, row["id"])
        if cancelled:
            interaction_wait.notify_changed(session_id)
            # Durable lifecycle event: guarded cancel won → emit
            # exactly one interaction.expired (reason="cancelled").
            from app.core import interaction_events

            await interaction_events.emit_interaction_expired(
                session_id, row["id"], request_id, "cancelled",
            )
        return cancelled

    async def cancel_all_requests(self, session_id: str) -> int:
        """Cancel every prompt that ends with this session's calls, here and on
        the chats it was raised on (``provider_agent_approvals.may_cancel``).
        What others ask on this chat, and what it let go "not run yet", stay."""
        from app.core import provider_agent_approvals

        return await provider_agent_approvals.close_prompts(
            await asyncio.to_thread(provider_agent_approvals.prompts_asked_by, session_id))

    def clear_session_rules(self, session_id: str):
        """Clear session-level rules when session ends"""
        self._session_rules.pop(session_id, None)

    def get_session_rules(self, session_id: str) -> List[Dict[str, Any]]:
        """Get session-level rules"""
        if session_id not in self._session_rules:
            return []

        return [
            {
                "id": rule.id,
                "tool_name": rule.tool_name,
                "tool_pattern": rule.tool_pattern,
                "decision": rule.decision.value
            }
            for rule in self._session_rules[session_id]
        ]

    def reset_all(self) -> None:
        """Drop all session rules.

        Used on server shutdown and between tests to prevent unbounded growth
        across sessions. Synchronous so it can run outside an event loop.
        """
        self._session_rules.clear()


# Global singleton instance
permission_handler = PermissionHandler()
