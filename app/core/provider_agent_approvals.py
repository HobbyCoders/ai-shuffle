"""Route a worker's tool approvals to the PARENT session.

A Task-dispatched worker (:mod:`app.core.provider_agent`) runs its turn on its
OWN session, so its ``can_use_tool`` callback (built by
``query_engine._stream_to_websocket_impl``) is closed over the WORKER's session
id. Without this module its approval prompt would be raised on a session nobody
is looking at, and the worker would sit blocked until the TTL denied it.

The rule: the prompt surfaces on the **parent** session's UI, tagged with the
worker's label, through the existing ``pending_interactions`` machinery;
unanswered prompts fall to the existing TTL sweeper
(``permission_handler.PERMISSION_TTL_SECONDS``). One surface to watch.

Raising on another session's id is legitimate: ``pending_interactions`` has
**no ownership check** (``interactions.answer_interaction`` guards only on id,
``pending`` state and expiry), so an in-process caller may raise an interaction
on any session's behalf.

Correlation uses TWO ids. The waiter blocks on ``pending_interactions.id``; the
UI only sees ``payload["request_id"]``. The answer path
(``PermissionHandler._respond_v2``) re-derives the row by scanning
``(session_id, kind, payload.request_id)`` and calls
``interaction_wait.notify_changed(session_id)``, which wakes EVERY waiter on
that session; each re-reads its OWN row and resolves only on its own change. So
the one invariant with many workers prompting the same parent is that no two
live prompts on that parent share a ``request_id``. :func:`scoped_request_id`
guarantees it by namespacing every redirected id by the worker's session id (a
fresh uuid4). The id ``query_engine`` mints (``perm-<session_id>-<8 hex>``)
already contains it, so normalization is a no-op there.

Delivery to the parent's UI has two best-effort legs, because the parent may or
may not have a live socket:

1. the parent's own pooled ``callback_refs["broadcast_func"]`` — for a
   synchronous dispatch the parent is mid-turn (blocked in the Task tool
   call), so this is the socket that owns the tab the user is looking at;
2. a user-level fan-out (``sync_engine.broadcast_user_permission``) for every
   other device, mirroring ``sync_engine.broadcast_user_question``. Background
   and read-only dispatches return a receipt instead of blocking, so their
   parent may be parked or idle with no live socket, and this leg is what
   reaches the user then.

Neither leg is required for correctness: the durable row plus the parent's
``interaction.requested`` log event let any device restore the prompt.

The same rule covers a chat the owner's assistant started with StartSession
(:func:`assistant_route`): it is not a Task child, but its approvals belong in
the assistant's conversation, where the owner answers the real card. A peer
message or report can never answer it.

Scope: the permission path only. ``AskUserQuestion`` (a different handler with
its own TTL) is not redirected; ``query_options`` withholds it from workers.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

from app.core.agent_types import PermissionResultDeny

logger = logging.getLogger(__name__)


#: Separator used by :func:`scoped_request_id` when it has to namespace an id
#: that does not already carry the worker's session id. Chosen so it cannot
#: occur in the production ``perm-<uuid>-<hex>`` shape.
SCOPE_SEPARATOR = "@w:"

#: Returned to the worker's engine when the redirect itself fails (a vanished
#: parent, a DB error raising the row). The tool call must resolve, never hang.
ROUTE_FAILURE_MESSAGE = (
    "Approval could not be routed to the parent session, so the tool call was "
    "denied."
)


# ---------------------------------------------------------------------------
# Route registry
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class WorkerApprovalRoute:
    """Where a worker session's approvals go, and how they are tagged."""

    worker_session_id: str
    parent_session_id: str
    label: str = ""
    provider_id: Optional[str] = None
    model_id: Optional[str] = None
    requester: str = "ProviderAgent worker"
    #: Who called Task. A nested worker's prompts go past it, to the root.
    caller_session_id: Optional[str] = None

    @property
    def display_label(self) -> str:
        """A never-empty human label for the asking worker."""
        return (self.label or "").strip() or "ProviderAgent worker"

    @property
    def binding(self) -> str:
        """``provider · model``, or "" when neither is known."""
        return " · ".join(p for p in (self.provider_id, self.model_id) if p)

    def as_payload(self) -> Dict[str, Any]:
        """The structured tag persisted on the interaction row and broadcast.

        Carries the worker's label AND its session id, so a future card can link
        the prompt to the worker's transcript without a second lookup.
        """
        return {
            "worker_session_id": self.worker_session_id,
            "parent_session_id": self.parent_session_id,
            "label": self.display_label,
            "provider_id": self.provider_id,
            "model_id": self.model_id,
        }


#: worker session id -> route, newest last. In-process and bounded on purpose,
#: exactly like ``provider_agent._WORKER_SESSION_IDS``: a restart kills every
#: live worker anyway, so a forgotten entry can only matter for a session a
#: human later resumes by hand. Never unregistered on worker completion — the
#: worker's turn can still be draining tool calls when ``dispatch_worker``
#: returns, and a stale entry is inert (a route only matters when a session with
#: that id actually raises a permission prompt).
_ROUTES: "OrderedDict[str, WorkerApprovalRoute]" = OrderedDict()
_ROUTE_LIMIT = 10_000


def register_route(
    *,
    worker_session_id: str,
    parent_session_id: str,
    label: str = "",
    provider_id: Optional[str] = None,
    model_id: Optional[str] = None,
    caller_session_id: Optional[str] = None,
) -> Optional[WorkerApprovalRoute]:
    """Record that ``worker_session_id``'s approvals belong to its parent.

    Idempotent (a re-register replaces and promotes). Returns the stored route,
    or ``None`` when either id is missing — a worker with no parent simply keeps
    the default behaviour rather than raising here.
    """
    if not worker_session_id or not parent_session_id:
        return None
    route = WorkerApprovalRoute(
        worker_session_id=worker_session_id,
        parent_session_id=parent_session_id,
        label=label or "",
        provider_id=provider_id,
        model_id=model_id,
        caller_session_id=caller_session_id,
    )
    _ROUTES.pop(worker_session_id, None)
    _ROUTES[worker_session_id] = route
    while len(_ROUTES) > _ROUTE_LIMIT:
        _ROUTES.popitem(last=False)
    return route


def get_route(session_id: Optional[str]) -> Optional[WorkerApprovalRoute]:
    """The approval route for ``session_id``, or ``None`` for a normal session."""
    if not session_id:
        return None
    return _ROUTES.get(session_id)


def reset_routes() -> None:
    """Drop every route (tests only)."""
    _ROUTES.clear()


# ---------------------------------------------------------------------------
# Correlation
# ---------------------------------------------------------------------------

def scoped_request_id(route: WorkerApprovalRoute, request_id: Optional[str]) -> str:
    """A request id that cannot collide with another worker on the same parent.

    The answer path matches on ``(session_id, kind, payload.request_id)``, and
    every worker prompting one parent now shares that ``session_id``. Namespacing
    by the worker's session id (a fresh uuid4) is what keeps the scan
    single-valued.

    Idempotent, and a NO-OP on the production id (``query_engine`` mints
    ``perm-<worker_session_id>-<8 hex>``, which already contains the worker id) so
    the redirected id stays the one the engine/logs already reference.
    """
    rid = (request_id or "").strip()
    if not rid:
        rid = f"perm-{uuid.uuid4().hex[:8]}"
    if SCOPE_SEPARATOR in rid:
        return rid
    if route.worker_session_id and route.worker_session_id in rid:
        return rid
    return f"{rid}{SCOPE_SEPARATOR}{route.worker_session_id}"


# ---------------------------------------------------------------------------
# Tagging (rides EXISTING payload fields — no frontend change needed)
# ---------------------------------------------------------------------------

def tagged_title(route: WorkerApprovalRoute, title: Optional[str]) -> str:
    """The prompt heading, prefixed with the asking worker's label.

    ``PermissionRequest.svelte`` renders ``title || display_name || <tool label>``
    as the modal heading (with the tool name on the line beneath), and
    ``PermissionQueue.svelte`` uses the same precedence for queued items — so a
    label here tags BOTH surfaces with no frontend change. A caller-provided
    title is kept, never replaced.
    """
    base = (title or "").strip()
    label = route.display_label
    return f"{label} — {base}" if base else label


def tagged_description(route: WorkerApprovalRoute, description: Optional[str]) -> str:
    """The supporting subhead, prefixed with who is asking and on what.

    Kept short deliberately: the frontend collapses descriptions past 120 chars
    behind a "Show more" toggle, and the tag must be readable without expanding.
    A caller-provided description is preserved after a blank line.
    """
    binding = route.binding
    tag = f"Requested by {route.requester} “{route.display_label}”"
    if binding:
        tag = f"{tag} ({binding})"
    tag += "."
    base = (description or "").strip()
    return f"{tag}\n\n{base}" if base else tag


#: Tools whose prompt description is code: ``PermissionRequest.svelte`` shows
#: the whole description as the "Code to run" block, so a worker tag prepended
#: there would read as the first lines of the code.
CODE_PROMPT_TOOLS = frozenset({"run_python"})


def tagged_code_title(route: WorkerApprovalRoute, title: Optional[str]) -> str:
    """The heading of a code prompt, carrying the whole worker tag (label and
    binding) because its description must hold only the code."""
    label = route.display_label
    if route.binding:
        label = f"{label} ({route.binding})"
    base = (title or "").strip()
    return f"{label} — {base}" if base else label


# ---------------------------------------------------------------------------
# Delivery to the parent's UI
# ---------------------------------------------------------------------------

def _parent_refs(parent_session_id: str) -> Dict[str, Any]:
    """The parent's live callback refs, or ``{}`` when it is not pooled."""
    try:
        from app.core.session_pool import get_session_pool

        state = get_session_pool().peek(parent_session_id)
    except Exception:  # noqa: BLE001 — delivery is best-effort
        logger.debug(
            "ProviderAgent approvals: pool lookup failed for parent %s",
            parent_session_id, exc_info=True,
        )
        return {}
    refs = getattr(state, "callback_refs", None)
    return refs if isinstance(refs, dict) else {}


async def deliver_to_parent(parent_session_id: str, event: Dict[str, Any]) -> None:
    """Push one permission WS frame at the parent's UI. Never raises.

    Both legs are best-effort and independent; the durable interaction row is
    what actually guarantees the prompt is answerable.
    """
    refs = _parent_refs(parent_session_id)

    origin = refs.get("broadcast_func")
    if callable(origin):
        try:
            await origin(event)
        except Exception:  # noqa: BLE001
            logger.debug(
                "ProviderAgent approvals: parent origin broadcast failed for %s",
                parent_session_id, exc_info=True,
            )

    user_id = refs.get("user_id")
    if user_id:
        try:
            from app.core.sync_engine import sync_engine

            await sync_engine.broadcast_user_permission(user_id, event)
        except Exception:  # noqa: BLE001
            logger.debug(
                "ProviderAgent approvals: parent device fan-out failed for %s",
                parent_session_id, exc_info=True,
            )


def parent_broadcast(route: WorkerApprovalRoute):
    """A ``broadcast_func`` that targets the PARENT instead of the worker.

    The worker's own broadcast reaches devices watching the WORKER session,
    which is nobody — this replaces it wholesale for the redirected prompt.
    """
    async def _broadcast(event: Dict[str, Any]) -> None:
        await deliver_to_parent(route.parent_session_id, event)

    return _broadcast


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def redirect_kwargs(
    route: WorkerApprovalRoute, kwargs: Dict[str, Any]
) -> Dict[str, Any]:
    """Rewrite ``request_permission`` kwargs to raise on the parent.

    ``profile_id`` is deliberately left alone: a worker inherits the parent's
    profile, so profile rules already agree. Note the consequence of moving the
    row: ``_check_rules`` and any ``remember: "session"`` rule now key off the
    PARENT's session id for worker prompts too — which is the coherent reading of
    "the prompt lives on the parent".
    """
    out = dict(kwargs)
    out["session_id"] = route.parent_session_id
    out["request_id"] = scoped_request_id(route, kwargs.get("request_id"))
    out["broadcast_func"] = parent_broadcast(route)
    if kwargs.get("tool_name") in CODE_PROMPT_TOOLS:
        out["title"] = tagged_code_title(route, kwargs.get("title"))
    else:
        out["title"] = tagged_title(route, kwargs.get("title"))
        out["description"] = tagged_description(route, kwargs.get("description"))
    out["provider_agent"] = route.as_payload()
    return out


ASSISTANT_REQUESTER = "a chat your assistant started"


def assistant_route(
    session_id: Optional[str], worker_route: Optional[WorkerApprovalRoute] = None,
) -> Optional[WorkerApprovalRoute]:
    """Route approvals of a chat the owner's assistant started to its home.

    ``worker_route`` is set when the asker is a Task worker whose parent is that
    chat; its prompt goes one level further up, to the assistant. None for
    every other session, and when that chat is in Away mode itself (Away then
    defers the prompt as usual). Never raises.
    """
    chat = worker_route.parent_session_id if worker_route else session_id
    if not session_id or not chat:
        return None
    try:
        from app.core.away_mode import is_away
        from app.core.session_orchestration import approval_starter
        from app.db import sessions

        home = approval_starter(chat)
        if not home or is_away(chat):
            return None
        title = str((sessions.get_session(chat) or {}).get("title") or "").strip() or "Started chat"
    except Exception:  # noqa: BLE001 — an ordinary prompt stays where it is
        logger.debug("Assistant approval route lookup failed for %s", session_id, exc_info=True)
        return None
    label = f"{worker_route.display_label} in {title}" if worker_route else title
    return WorkerApprovalRoute(
        worker_session_id=session_id, parent_session_id=home, label=label,
        provider_id=worker_route.provider_id if worker_route else None,
        model_id=worker_route.model_id if worker_route else None,
        requester=ASSISTANT_REQUESTER,
    )


def lineage(session_id: str) -> list[str]:
    """``session_id`` and every chat its work descends from: the callers of a
    Task worker, and the chat that started a chat, all the way up.

    For saved Denies, which hold for all work under the chat they were saved
    on. Not where a prompt goes: Away mode and a settled chat change that, and
    must not lift a Deny. Blocking DB reads; one that fails raises.
    """
    from app.core.session_orchestration import parent_or_starter

    chats = [session_id]
    for chat in chats:  # Grows as it climbs.
        route = get_route(chat)
        above = ({route.caller_session_id, route.parent_session_id} if route
                 else {parent_or_starter(chat)})
        chats += [c for c in above if c and c not in chats]
    return chats


def _assistant_confirm(
    target: Optional[str], kwargs: Dict[str, Any], route: Optional[WorkerApprovalRoute],
) -> Optional[Dict[str, Any]]:
    """The owner-approval marker when the prompt lands on an owner chat
    (app/core/owner_confirm). None for every other session, and for a provider
    safety check, which keeps its buttons
    (``owner_confirm.is_owner_approval``). Never raises."""
    if not target:
        return None
    try:
        from app.core import owner_confirm
        from app.core.session_orchestration import is_owner_session

        if not owner_confirm.is_owner_approval(kwargs.get("tool_name"), kwargs.get("tool_input")):
            return None
        if not is_owner_session(target):
            return None
        chat = job = None
        if route is not None and route.requester == ASSISTANT_REQUESTER:
            chat = route.label
        elif route is not None:
            # A background job (Task worker) under the owner chat: its question
            # names the job, so it is not mistaken for the current request.
            job = route.display_label
        return owner_confirm.marker(
            kwargs.get("tool_name") or "", kwargs.get("tool_input"),
            chat_title=chat,
            chat_session_id=route.worker_session_id if route is not None else None,
            job=job,
        )
    except Exception:  # noqa: BLE001 — an ordinary card is the fallback
        logger.debug("assistant confirm marker failed for %s", target, exc_info=True)
        return None


async def _remote_parent(
    kwargs: Dict[str, Any], route: Optional[WorkerApprovalRoute],
) -> Any:
    """The answer from another worker when the prompt's owner is a Task child
    that worker dispatched here (``remote_task_approvals``), else None.

    Covers the remote child itself and a local worker under it, whose prompt
    is passed one level further up. Any failure denies; it never allows.
    """
    from app.core import remote_task_approvals

    from app.core.provider_agent import is_worker_session

    child = route.parent_session_id if route is not None else kwargs.get("session_id")
    if not child or not is_worker_session(child):
        return None  # an ordinary chat: no thread hop, no database read
    owed = await asyncio.to_thread(remote_task_approvals.remote_child, child)
    if owed is None:
        return None
    try:
        return await remote_task_approvals.ask_parent(
            kwargs, owed, child_session_id=child,
            asker=route.display_label if route is not None else None)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 — a tool call must always resolve
        logger.exception("Remote approval for %s failed", child)
        return PermissionResultDeny(message=ROUTE_FAILURE_MESSAGE)


async def route_permission(kwargs: Dict[str, Any], request_fn: Callable) -> Any:
    """Raise a permission prompt, on the parent when the caller is a worker.

    ``request_fn`` is the caller's own ``permission_handler.request_permission``.
    A NON-worker session gets the unmodified call — the SAME function with the
    SAME kwargs — so this is a pure pass-through for every ordinary session.

    A worker's prompt is redirected and failure-contained: a vanished parent or a
    DB error raising the row resolves the worker's tool call as a DENY rather
    than propagating into the engine, where it would surface as a broken turn.
    Deny, TTL expiry and cancellation already resolve through
    ``request_permission``'s own arms.
    """
    route = get_route(kwargs.get("session_id"))
    remote = await _remote_parent(kwargs, route)
    if remote is not None:
        return remote
    assistant = await asyncio.to_thread(assistant_route, kwargs.get("session_id"), route)
    if assistant is not None:
        route = assistant
    target = route.parent_session_id if route is not None else kwargs.get("session_id")
    confirm = await asyncio.to_thread(_assistant_confirm, target, kwargs, route)
    if route is None:
        if confirm is not None:
            kwargs = {**kwargs, "assistant_confirm": confirm}
        return await request_fn(**kwargs)

    try:
        redirected = redirect_kwargs(route, kwargs)
        if confirm is not None:
            redirected["assistant_confirm"] = confirm
        return await request_fn(**redirected)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 — a tool call must always resolve
        logger.exception(
            "ProviderAgent approvals: redirect to parent %s failed for worker %s",
            route.parent_session_id, route.worker_session_id,
        )
        return PermissionResultDeny(message=ROUTE_FAILURE_MESSAGE)


# ---------------------------------------------------------------------------
# Teardown: sweeping a killed worker's prompts off the parent
# ---------------------------------------------------------------------------

def worker_id_of(row: Optional[Dict[str, Any]]) -> Optional[str]:
    """The worker session id a pending-interaction row was redirected FROM.

    ``None`` for an ordinary (non-worker) prompt. Reads the same
    ``payload.provider_agent`` tag :meth:`WorkerApprovalRoute.as_payload` writes
    and ``permission_handler._build_permission_payload`` persists.
    """
    payload = (row or {}).get("payload")
    if not isinstance(payload, dict):
        return None
    tag = payload.get("provider_agent")
    if not isinstance(tag, dict):
        return None
    worker = tag.get("worker_session_id")
    return worker if isinstance(worker, str) and worker else None


def cancel_worker_prompts(worker_session_id: str, parent_session_id: str) -> int:
    """Cancel a killed worker's still-pending prompts on its PARENT. Never raises.

    Worker approvals live on the parent's session id (that is the whole point of
    this module), so killing the worker's session does NOT touch them: the row
    stays pending on a surface the user is still looking at, for a prompt whose
    asker no longer exists, until the 5-minute TTL sweeps it. Worse, the worker's
    ``await_interaction`` waiter runs in a DETACHED task that only the row
    flipping out of ``pending`` can unblock.

    Selection is by the ``payload.provider_agent.worker_session_id`` tag rather
    than by the route registry, deliberately: routes are never unregistered (the
    registry is bounded and self-trimming — see ``_ROUTES``), so a lookup there
    would tell us nothing about which ROWS belong to this worker, and a sibling
    worker prompting the same parent must be left strictly alone.

    ONE ``notify_changed`` for the whole sweep: it wakes every waiter registered
    on the parent and each re-reads its own row, so per-row notifies would be
    pure duplicate work.

    Returns the number of rows actually cancelled (0 when there were none).
    Database only: :func:`dismiss_worker_prompts` also closes the open cards.
    """
    return len(_sweep_worker_prompts(worker_session_id, parent_session_id))


def _sweep_worker_prompts(
    worker_session_id: str, parent_session_id: str,
    match: Optional[Callable[[Dict[str, Any]], bool]] = None,
) -> list:
    """:func:`cancel_worker_prompts` on any session holding the worker's
    prompts, returning ``(interaction id, request id)`` for each row whose
    guarded cancel won. ``match`` narrows the rows further. Never raises."""
    if not worker_session_id or not parent_session_id:
        return []

    from app.core import interaction_wait
    from app.core.permission_handler import PERMISSION_KIND
    from app.db import interactions

    try:
        rows = interactions.get_pending_interactions(parent_session_id)
    except Exception:  # noqa: BLE001 — teardown must never raise
        logger.warning(
            "ProviderAgent approvals: pending-prompt read failed for parent %s",
            parent_session_id, exc_info=True,
        )
        return []

    cancelled = []
    for row in rows:
        if row.get("kind") != PERMISSION_KIND:
            continue
        if match is not None and not match(row):
            continue
        try:
            # ``relay``: this is the parent's worker, where a stopped remote
            # child's proxies end too (and the relay's own withdrawals run).
            if may_cancel(row, worker_session_id, relay=True) and interactions.cancel_interaction(row["id"]):
                cancelled.append((row["id"], (row.get("payload") or {}).get("request_id")))
        except Exception:  # noqa: BLE001
            logger.warning(
                "ProviderAgent approvals: cancel failed for interaction %s",
                row.get("id"), exc_info=True,
            )

    if cancelled:
        try:
            interaction_wait.notify_changed(parent_session_id)
        except Exception:  # noqa: BLE001
            logger.warning(
                "ProviderAgent approvals: notify_changed failed for parent %s",
                parent_session_id, exc_info=True,
            )
        logger.info(
            "ProviderAgent approvals: cancelled %d pending prompt(s) of worker %s "
            "on parent %s",
            len(cancelled), worker_session_id, parent_session_id,
        )
    return cancelled


def _prompt_holders(parent_session_id: str) -> list:
    """Every session a worker's prompt can be held on: its parent, and the
    assistant's home chat when the parent is a chat the assistant started
    (:func:`assistant_route` sends a Task's prompt one level further up).
    The durable starter, not ``approval_starter``: that one routes NEW prompts
    and refuses a home chat snoozed or settled since, which can still hold one
    sent up before. Blocking; never raises."""
    try:
        from app.core.session_orchestration import started_by_owner

        home = started_by_owner(parent_session_id)
    except Exception:  # noqa: BLE001 — the parent is still swept
        home = None
    return [parent_session_id] + ([home] if home and home != parent_session_id else [])


async def dismiss_worker_prompts(
    worker_session_id: str, parent_session_id: str,
    match: Optional[Callable[[Dict[str, Any]], bool]] = None,
) -> int:
    """Cancel a stopped worker's prompts AND close their cards, on its parent
    and on the assistant's home chat its prompts may have been sent up to.

    The cancel alone left the card open on every screen showing the parent
    (only a reload re-read the pending list), still offering Approve for a
    worker that no longer exists. Each cancelled row gets its durable
    ``interaction.expired`` event, and the sockets of the session that held it
    and the owner's devices get the same ``permission_queue_update`` the other
    dismiss paths send. A row an answer won is left alone and sends nothing.
    ``match`` narrows the rows (a remote child's proxy prompts). Returns the
    number of rows cancelled. Never raises.
    """
    total = 0
    for holder in await asyncio.to_thread(_prompt_holders, parent_session_id):
        cancelled = await asyncio.to_thread(
            _sweep_worker_prompts, worker_session_id, holder, match,
        )
        if cancelled:
            await _close_cards(worker_session_id, holder, cancelled)
            total += len(cancelled)
    return total


async def _close_cards(worker_session_id: str, parent_session_id: str, cancelled: list) -> None:
    """Tell ``parent_session_id``'s screens its cancelled rows are gone. Never raises."""
    try:
        from app.core import interaction_events
        from app.core.permission_handler import permission_handler
        from app.core.sync_engine import sync_engine

        for interaction_id, request_id in cancelled:
            await interaction_events.emit_interaction_expired(
                parent_session_id, interaction_id, request_id, "cancelled",
            )
        frame = {
            "type": "permission_queue_update",
            "session_id": parent_session_id,
            "resolved_ids": [rid for _, rid in cancelled if rid],
            "remaining_count": await asyncio.to_thread(
                permission_handler.get_queue_count, parent_session_id,
            ),
        }
        refs = _parent_refs(parent_session_id)
        origin = refs.get("broadcast_func")
        if callable(origin):
            try:
                await origin(frame)
            except Exception:  # noqa: BLE001 — the device leg still runs
                logger.debug(
                    "ProviderAgent approvals: dismiss to parent socket failed for %s",
                    parent_session_id, exc_info=True,
                )
        # A parent whose turn has just ended may have left the pool, and a
        # background worker's parent may never have been in it.
        user_id = refs.get("user_id") or await permission_handler._resolve_user_id(
            parent_session_id
        )
        if user_id:
            await sync_engine.broadcast_user_permission(user_id, frame)
    except Exception:  # noqa: BLE001 — teardown must never raise
        logger.warning(
            "ProviderAgent approvals: closing stopped worker %s's cards on %s failed",
            worker_session_id, parent_session_id, exc_info=True,
        )


def asker_of(row: Dict[str, Any]) -> str:
    """The session whose call waits on this prompt: the Task worker or started
    chat it was raised for, else the chat that holds it."""
    return worker_id_of(row) or row["session_id"]


def may_cancel(row: Dict[str, Any], asker: str, *, relay: bool = False) -> bool:
    """The one rule for ending a pending permission prompt without an answer.
    Blocking.

    A prompt lives exactly as long as the call that waits on its answer, so
    only the end of that call may cancel it: on behalf of its ``asker``, never
    of a chat that merely shows it. And even then not:

    * a prompt already let go "not run yet" (``owner_confirm``). It outlives
      its call by design, and its answer or expiry wakes the agent. Also part
      of the cancel's own guard, for one let go after this read;
    * a proxy for a Task child on another worker. That child's call waits over
      there, so only its own ``relay`` (``remote_task_approvals``) and the
      teardown of that child on the parent's worker end it;
    * one held by a chat another worker owns. The row here is a read-only copy.

    Every sweep selects its rows here. A single call that is cut takes down
    just its own prompts (``interaction_wait.Cards``).
    """
    from app.core.owner_confirm import is_released
    from app.db import sessions
    from app.network import control

    if asker_of(row) != asker or is_released(row):
        return False
    if not relay and ((row.get("payload") or {}).get("provider_agent") or {}).get("remote_approval_id"):
        return False
    holder = sessions.get_session(row["session_id"])
    return holder is None or control.owner_of(holder) is None


def prompts_asked_by(session_id: str) -> list:
    """The pending prompts that end with ``session_id``'s calls, on whichever
    chat holds them. Read by the tag each row carries, so a chat snoozed, moved
    or unlinked since is still found. Blocking."""
    from app.core.permission_handler import PERMISSION_KIND
    from app.db import interactions

    return [row for row in interactions.get_all_pending(PERMISSION_KIND) if may_cancel(row, session_id)]


def abandoned_prompts() -> list:
    """The pending prompts whose asking call died with an earlier run of this
    install, for :func:`close_prompts` at startup: :func:`may_cancel`, less any
    a turn of THIS process waits on already and any asked by a chat another
    install runs. Blocking."""
    from app.core.config import settings
    from app.core.permission_handler import PERMISSION_KIND, permission_handler
    from app.db import interactions, sessions
    from app.network import control

    here = settings.effective_instance_id
    dead = []
    for row in interactions.get_all_pending(PERMISSION_KIND):
        asker = asker_of(row)
        if (permission_handler.is_waiting(row["session_id"], (row.get("payload") or {}).get("request_id"))
                or not may_cancel(row, asker)):
            continue
        chat = sessions.get_session(asker) or sessions.get_session(row["session_id"])
        if chat and (chat.get("instance_id") or here) == here and control.owner_of(chat) is None:
            dead.append(row)
    return dead


async def close_prompts(rows: list) -> int:
    """Cancel these prompts and close their cards. It never answers one: a row
    an answer won first is left alone. Returns how many closed."""
    from app.core import interaction_wait
    from app.db import interactions

    closed: Dict[tuple, list] = {}
    for row in rows:
        if await asyncio.to_thread(interactions.cancel_interaction, row["id"]):
            closed.setdefault((asker_of(row), row["session_id"]), []).append(
                (row["id"], (row.get("payload") or {}).get("request_id")))
    for (asker, holder), cancelled in closed.items():
        interaction_wait.notify_changed(holder)
        await _close_cards(asker, holder, cancelled)
    return sum(len(cancelled) for cancelled in closed.values())
