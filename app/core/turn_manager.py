"""The command layer over the ``turns`` table.

This is the thin, transport-agnostic API that callers (WebSocket chat handlers,
automation, cluster/cloud intake, …) use to *command* a session's turn queue.
It owns none of the state machine — every real transition lives in
:mod:`app.db.turns` and is resolved at the database. Two responsibilities:

* **submit** a new turn (enqueue) and **kick** the session so the scheduler
  starts it, and **interrupt** the live turn — both delegating straight to the
  DB layer.
* **wait** helpers (``wait_settled`` / ``wait_session_idle``) used by automation
  (which must block until a headless turn finishes) and by tests. They are
  event-driven first (the PostgreSQL ``session_events`` NOTIFY gateway wakes
  them the moment a turn settles) with an exponentially backing-off poll as the
  correctness backstop.

Every DB touch here is synchronous ``psycopg2``, so each command has an ``_async``
twin (:func:`submit_async` / :func:`interrupt_async`) that runs the blocking part
in a worker thread and keeps the loop-bound part (the kick / the interrupt
executor, both of which need a running loop) on the caller's event loop. **Async
callers must use the ``_async`` twins** — calling the sync form from a coroutine
blocks every other connection on the worker.

The *kick* is an injected seam: this module does not know how a queued turn gets
started — ``turn_scheduler.install`` registers a kick callback via
:func:`register_kick` at boot. Until something registers one the kick is a
no-op, so ``submit`` still safely enqueues (the reap/boot sweep or a later kick
will pick the turn up). Nothing here imports a caller.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import logging
import threading
from typing import Any, Callable, Dict, Optional, Set, Tuple

from app.core.db_polling import DB_POLL_ERRORS, DBPollWarnings
from app.core import message_admission
from app.core.api_user_scope import OWNER_SENT_KEY, owner_asked, worker_payload
from app.db import turns

logger = logging.getLogger(__name__)

# Injected kick seam. A kick callback takes a ``session_id`` and nudges the
# scheduler to try to start that session's next queued turn. It MUST be
# non-blocking / fire-and-forget (e.g. schedule an asyncio task); ``submit`` runs
# it synchronously right after enqueue. Default: no-op.
_kick_hook: Optional[Callable[[str], Any]] = None


def register_kick(hook: Optional[Callable[[str], Any]]) -> None:
    """Register (or clear, with ``None``) the kick callback the scheduler uses
    to start queued turns. Later commits register the real scheduler kick; tests
    inject a spy."""
    global _kick_hook
    _kick_hook = hook


# Injected interrupt-executor seam (mirrors ``_kick_hook``). Takes
# ``(session_id, mode)`` and reacts to the live turn having just been flipped to
# ``interrupting`` — the boot wiring routes it to
# ``session_runtime.get_live_runtime(sid).interrupt(mode)`` (the adapter
# interrupt + evict/drain escalation). Fire-and-forget; ``interrupt`` runs it synchronously
# right after the durable row flip. Default: no-op — with no executor (or no
# live runtime) the durable ``interrupting`` row stands and ``reap_expired`` is
# the backstop. ``turn_manager`` never imports ``session_runtime``; the wiring
# lives at boot (``startup``).
_interrupt_executor: Optional[Callable[..., Any]] = None


def register_interrupt_executor(hook: Optional[Callable[..., Any]]) -> None:
    """Register (or clear, with ``None``) the interrupt executor the boot wiring
    uses to drive the live runtime's adapter interrupt/escalation. Tests inject a
    spy.

    The hook is called ``hook(session_id, mode, turn_id)`` where ``turn_id`` is
    the optional turn identity a user stop targets (``None`` for the
    session-scoped internal callers)."""
    global _interrupt_executor
    _interrupt_executor = hook


def _fire_interrupt_executor(
    session_id: str, mode: str, turn_id: Optional[str] = None
) -> None:
    """Fire the registered interrupt executor, if any. Swallows errors — a
    failed executor must never break the interrupt: the durable ``interrupting``
    row already stands and the reap sweep is the backstop."""
    hook = _interrupt_executor
    if hook is None:
        return
    try:
        result = hook(session_id, mode, turn_id)
        # Tolerate an async executor (the runtime's ``interrupt`` is a
        # coroutine): schedule it on the running loop rather than dropping it.
        if asyncio.iscoroutine(result):
            try:
                asyncio.get_running_loop().create_task(result)
            except RuntimeError:
                result.close()
    except Exception:  # noqa: BLE001 — an interrupt must never raise here.
        logger.exception("turn interrupt executor failed for session %s", session_id)


def _kick(session_id: str) -> None:
    """Fire the registered kick, if any. Swallows kick errors — a failed kick
    must never lose the just-enqueued turn (it stays queued for the next kick or
    the periodic sweep)."""
    hook = _kick_hook
    if hook is None:
        return
    try:
        result = hook(session_id)
        # Tolerate an async kick registered by an async runtime: schedule it on
        # the running loop rather than dropping the coroutine. No running loop
        # (sync caller) → best-effort no-op, same as a fire-and-forget kick.
        if asyncio.iscoroutine(result):
            try:
                asyncio.get_running_loop().create_task(result)
            except RuntimeError:
                result.close()
    except Exception:  # noqa: BLE001 — a kick must never break enqueue.
        logger.exception("turn kick failed for session %s", session_id)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

# Turn sources that count as "a person just spoke" and therefore cancel every
# wakeup the session had armed. Server-originated sources (automation, unpark,
# failover, auto_continue, wakeup itself) deliberately leave wakes alone.
# "resume" is a person pressing Retry on a failed turn — a newer instruction
# than an armed wake for the same reason a typed message is, even though it
# carries no prompt of its own.
_WAKEUP_SUPERSEDING_SOURCES = turns.PERSON_INPUT_SOURCES

# Explicit sends (including REST/worktree intake) resume sidebar membership.
# API keys belong to the owner, so an API send counts as an owner action too.
# Background work must not undo a person's decision to settle a chat. Keep
# this separate from wake cancellation / Stop: those source policies are unchanged.
_REACTIVATING_SOURCES = (*_WAKEUP_SUPERSEDING_SOURCES, "api", "worktree")

# Turns whose text the OWNER wrote (typed, or a spoken transcript). Only these
# may answer a yes/no question the assistant is waiting on.
_OWNER_ANSWER_SOURCES = ("user", "queue")
# Payload flag on a turn a voice call handed to chat. Its text came from a voice
# model or wraps the call transcript, so it neither answers, declines nor
# counts as an unclear reply to a pending question; spoken approvals are
# decided on the voice side from the caller's own audio.
VOICE_DELEGATION = "voice_delegation"

# Sources whose ``overrides`` carry a PERSON's current pick of model / effort /
# permission mode, so the session's stored binding follows them. An
# automation, a wakeup replay, and a Task worker all run with overrides that
# were decided elsewhere — writing those back would silently re-bind a session
# the user never touched (a wakeup replays the model the SCHEDULING turn used,
# which may be older than what the user has since chosen).
_BINDING_SOURCES = ("user", "queue", "api", "worktree", "connector")

# Human turns of a chat that may have no project: each is stamped with who sent
# it (``session_modes.CALLER_KEY``), which decides whether the owner's
# no-project chat gets its full tools (#641). A worktree turn always has a
# project; an API turn is an API key's.
_CALLER_STAMPED_SOURCES = ("user", "queue")


def _entry(value: Any) -> Any:
    """An admission's ``person_entered`` value as it is stored and carried:
    ``True``, a reason code (``turns.entry_state``), or ``False``."""
    from app.db.turns import entry_state

    return entry_state(value)


def _stamp_caller(source: str, overrides: Optional[Dict[str, Any]],
                  caller: Optional[str]) -> Optional[Dict[str, Any]]:
    """``overrides`` with the turn's caller stamped, for a human source.

    The stamp is only ever the ``caller`` the intake states: the chat socket,
    the authenticated peer channel, or a held message re-sent with its own
    stored stamp (``session_handoff``). A stamp riding in on ``overrides`` is
    replaced, so no message body sets it. Without a known caller the turn is
    :data:`session_modes.CALLER_UNKNOWN`, which keeps the no-project ceiling.
    Other sources are returned unchanged.
    """
    if source not in _CALLER_STAMPED_SOURCES:
        return overrides
    from app.core.session_modes import CALLER_KEY, CALLER_UNKNOWN, CALLERS

    stamp = caller if caller in CALLERS else CALLER_UNKNOWN
    return {**(overrides or {}), CALLER_KEY: stamp}

# Override key a composer sends beside ``context_window``: the chat's saved pin
# as that client last saw it acknowledged (0 for none). A pick made on another
# tab, device or worker is not pushed to every open client, so a client can
# still hold an older window and send it. When the base differs from the pin
# saved now, the send's window is outdated: it is not saved and the turn runs
# on the saved pin (#1895). A send without the key (an older client, the API)
# keeps the earlier behaviour. Never stored on the turn.
CONTEXT_WINDOW_BASE = "context_window_base"


def _split_window_base(
    overrides: Optional[Dict[str, Any]],
) -> Tuple[Optional[Dict[str, Any]], Optional[int], bool]:
    """``(overrides without the base, base, whether a base was sent)``.

    A base that is not a whole number is treated as not sent.
    """
    if not overrides or CONTEXT_WINDOW_BASE not in overrides:
        return overrides, None, False
    raw = overrides[CONTEXT_WINDOW_BASE]
    rest = {k: v for k, v in overrides.items() if k != CONTEXT_WINDOW_BASE} or None
    if raw is None:
        return rest, None, True
    if type(raw) is not int or raw < 0:
        return rest, None, False
    return rest, raw or None, True


# Override key a composer sends beside ``effort``: the chat's saved effort as
# that client last saw it acknowledged (null for Auto). Same rule as
# ``CONTEXT_WINDOW_BASE``: an effort picked on another tab, device or worker is
# not pushed to every open client, so a client can still show and send an
# older level. When the base differs from the effort saved now, the send's
# effort is outdated: it is not saved and the turn runs on the saved effort
# (#1609). A send without the key keeps the earlier behaviour. Never stored on
# the turn.
EFFORT_BASE = "effort_base"


def _split_effort_base(
    overrides: Optional[Dict[str, Any]],
) -> Tuple[Optional[Dict[str, Any]], Optional[str], bool]:
    """``(overrides without the base, base, whether a base was sent)``.

    A base that is neither null nor a known effort is treated as not sent.
    """
    if not overrides or EFFORT_BASE not in overrides:
        return overrides, None, False
    from app.core.generation_options import VALID_EFFORTS

    raw = overrides[EFFORT_BASE]
    rest = {k: v for k, v in overrides.items() if k != EFFORT_BASE} or None
    if raw is None:
        return rest, None, True
    if not isinstance(raw, str) or raw not in VALID_EFFORTS:
        return rest, None, False
    return rest, raw, True


# Payload flag on a person's message that was given a live Task worker's own
# binding (see ``_active_worker_turn``). A turn carrying it is still the worker's
# work, so a later message in the same chat joins it the same way.
WORKER_BOUND = "worker_bound"


def _active_worker_turn(session_id: str, *, sent_by_owner: bool = False) -> Optional[Dict[str, Any]]:
    """The in-progress turn of a Task worker a person is typing into, or None.

    A worker's turn runs under settings its dispatch chose: the worker's own
    agent, the model the Task call picked, the caller's permission mode, its
    checkout and tool limits. None of that is on the composer the person types
    into — a subagent's chat shows whatever agent the composer last had and the
    session row's bindings, and the row does not even carry the permission mode
    the worker runs under. Stamped with those values, the message differs from
    the live turn on profile and binding, so ``SessionRuntime.steer_pending``
    refuses it and it waits behind the whole turn; when it finally runs, it
    runs under the composer's agent and mode rather than the worker's.

    A peer message to the same worker already inherits the worker's context
    turn (``turn_scheduler._enqueue_context_wake``), which is why it steers. A
    person's message to a live worker gets the same inheritance here.

    What the owner writes to a worker of an API key's (``sent_by_owner``) always
    goes on with the worker's last turn, also after its work has ended: it is the
    key's work, not the owner's (``api_user_scope.worker_payload``).

    Otherwise only while the worker's work is in progress — its turn is live, queued and
    not yet claimed, or parked on background work its dispatch is still
    waiting for. A worker chat a person
    resumes after the work has ended is an ordinary chat and keeps the
    composer's picks, and so does any session that is not a worker. A turn that
    is a person's own (not ``WORKER_BOUND``) means the chat was already resumed
    as an ordinary one. Fails open to the ordinary path on any read error.
    """
    try:
        from app.db import sessions as sessions_db

        live = turns.get_live_turn(session_id)
        if sent_by_owner:
            from app.core import turn_scheduler

            row = sessions_db.get_session(session_id) or {}
            return live or turn_scheduler._latest_context_turn(session_id) or {
                key: row.get(key) for key in ("profile_id", "project_id", "worktree_id")}
        if live is None:
            # Not ``get_latest_turn``: a message already steered into the
            # worker's turn settles its own row at once, newer than the turn
            # that read it and later parked. A QUEUED one is the worker's next
            # turn not claimed yet — its first, or a message this branch bound
            # a moment ago — and a message sent behind it is the worker's too.
            latest = turns.get_latest_run_turn(session_id)
            live = latest if latest and latest.get("state") in ("parked", "queued") else None
        if live is None:
            return None
        if (live.get("source") in _OWNER_ANSWER_SOURCES
                and not (live.get("payload") or {}).get(WORKER_BOUND)):
            return None
        row = sessions_db.get_session(session_id) or {}
        return live if row.get("is_worker") else None
    except Exception:  # noqa: BLE001 — the composer's own binding still applies.
        logger.exception("live worker check failed for session %s", session_id)
        return None


def _supersede_wakeups(session_id: str, asked: bool) -> None:
    """A person's message supersedes the pending wakeups of their own requests
    (``asked``: whether it is the owner's)."""
    try:
        from app.core import wakeup_service

        # Held peer messages are not a wake the agent armed; their row is
        # the only copy of the messages, so the user's turn keeps it.
        wakeup_service.cancel_session_wakeups(
            session_id, exclude_source=wakeup_service.HELD_PEER_SOURCE, asked=asked,
        )
    except Exception:  # noqa: BLE001 — never let this break an enqueue.
        logger.exception(
            "wakeup supersede failed for session %s", session_id
        )


def _save_agent_pick(session_id: str, profile_id: str | None, *, by_key: bool = False) -> bool:
    """Save the agent a person sent with as the chat's own; True if it changed.

    The composer names the agent it shows with every send, and everything that
    reads the chat later (``/live``, a reload, another device, Retry, a send
    that names no agent) reads the row. Without this write the chat went back
    to the agent it was created with after each send.

    An API user's chat keeps its agent when the owner sends there with one that
    user may not use: the row's agent decides whether they can open the chat
    (``check_session_access_for_api_user``).
    """
    if not profile_id:
        return False
    try:
        from app.core import api_user_scope
        from app.db import database

        row = database.get_session(session_id)
        if not row or row.get("profile_id") == profile_id:
            return False
        # A worker chat runs as the user its parent chat belongs to.
        api_user_id = api_user_scope.session_api_user_id(row)
        if api_user_id:
            allowed = (database.get_api_user(api_user_id) or {}).get("profile_ids")
            if allowed and profile_id not in allowed:
                return False
        return database.set_session_agent(session_id, profile_id, by_key=by_key)
    except Exception:  # noqa: BLE001 — never let this break an enqueue.
        logger.exception("agent pick persist failed for session %s", session_id)
        return False


def _submit_blocking(
    session_id: str,
    source: str,
    *,
    prompt: Optional[str] = None,
    profile_id: Optional[str] = None,
    project_id: Optional[str] = None,
    worktree_id: Optional[str] = None,
    overrides: Optional[Dict[str, Any]] = None,
    explicit_permission: bool = False,
    payload: Optional[Dict[str, Any]] = None,
    command_id: Optional[str] = None,
    parent_turn_id: Optional[str] = None,
    instance_id: Optional[str] = None,
    window_pin: Optional[Dict[str, Any]] = None,
    reactivated: dict[str, Any] | None = None,
    caller: Optional[str] = None,
    person_entered: Any = False,
    received_at: Optional[float] = None,
) -> str:
    """Every BLOCKING part of :func:`submit` (reactivation, run binding,
    wakeup supersede, enqueue) — and nothing else.

    Split out so :func:`submit_async` can pay ONE thread hop for the whole
    logical operation instead of one per write, while the kick (which needs a
    running event loop) stays with the caller. Never fires the kick.

    ``window_pin``, when given, receives ``{"context_window": pin}`` if the
    send carried a ``context_window_base`` that is not the pin saved after it,
    the saved ``fast``/``speed`` pair when the send carried a speed pick,
    ``{"profile_id": agent}`` when the send changed the chat's agent, and
    ``{"effort": saved}`` when an outdated ``effort_base`` dropped the send's
    effort, so :func:`submit_async` can push them to the chat's open clients.

    Returns the new turn's id. The turn is durably ``queued`` before the kick
    fires, so even if the kick is a no-op (nothing registered yet) or fails, the
    work is never lost — a later kick or the periodic reap sweep starts it.

    Explicit sends reactivate settled membership before admission. When given,
    ``reactivated`` receives the owning user id for the async caller's fan-out.
    This does not revive old turns or change the wake/Stop source policies.

    A turn from a human-facing source also PERSISTS its model / effort /
    permission overrides onto the session row. Agents do not pin a
    model, so the composer's current pick is the session's binding, and writing
    it here is what makes a mid-session switch survive a reload, reach another
    device, and govern the next server-initiated turn.

    A genuine user turn (``source`` in ``user``/``queue``) SUPERSEDES the
    session's pending wakeups: whatever an agent armed for later, the person
    who just typed is the newer instruction, and the agent can re-arm on its
    next turn. Without this a parked session with an armed wake would take the
    user's turn and then a second, stale one on top of it.

    An archived session takes no turn from any source: this raises
    :class:`app.core.archive_guard.SessionArchived` before anything is written,
    so a refused send neither queues a row nor lifts a Stop. The start-time
    check in ``SessionRuntime.execute`` is the guard for rows queued before
    the chat was archived.
    """
    from app.core import api_user_scope, archive_guard

    message_admission.check_cancelled(session_id, command_id)
    if archive_guard.is_archived(session_id):
        archive_guard.log_dropped(session_id, source, "refused at submit")
        raise archive_guard.SessionArchived(session_id)
    from app.db import sessions as sessions_db

    # First, so that nothing is written or lifted for a message a worker refuses.
    row = sessions_db.get_session(session_id)
    payload = worker_payload(row, source, payload)
    named = profile_id if source in api_user_scope.REQUEST_SOURCES else None
    refusal = api_user_scope.worker_agent_refusal(row, named)
    if refusal:
        raise api_user_scope.WorkerRefused(refusal)
    one_agent = api_user_scope.worker_side(row) is False
    # Before the hold below, so a message held through a move keeps its caller.
    overrides = _stamp_caller(source, overrides, caller)
    _reactivate_for_send(session_id, source, payload, reactivated)
    if command_id and (payload or {}).get("compact_first"):
        from app.db import turns as turns_db
        existing = turns_db.get_turn_by_command(session_id, command_id)
        if existing is not None:
            return existing["id"]
    from app.core import session_handoff

    # A move to another worker waits for this chat (#1819): the owner's
    # message waits with it and is sent after the move, or here when the move
    # does not happen. The returned id is a queue-chip id, not a turn id.
    held_id = session_handoff.hold(session_id, source, {
        "prompt": prompt, "profile_id": profile_id, "project_id": project_id,
        "worktree_id": worktree_id, "overrides": overrides,
        "explicit_permission": explicit_permission, "payload": payload, "command_id": command_id,
        "person_entered": _entry(person_entered),
    })
    if held_id is not None:
        if source in _WAKEUP_SUPERSEDING_SOURCES and not session_handoff.moving(session_id):
            # The person's newer instruction supersedes the agent's wakes now,
            # so none fires here before it. The Stop latch stays: lifting it
            # here would let a wake start work here and hold the move. The
            # message lifts it where it runs. Once the move is under way the
            # wakes are left alone: begin sent them to the new worker and the
            # commit refuses a changed set. The durable held-message flag
            # cancels the receiver's staged wakes before finalization (#1963),
            # or the message supersedes them here if the move fails.
            _supersede_wakeups(session_id, owner_asked(payload or {}, source))
        return held_id
    overrides, window_base, has_window_base = _split_window_base(overrides)
    overrides, effort_base, has_effort_base = _split_effort_base(overrides)
    if source == "connector":
        # Connector turns always go through their API user's approval policy.
        overrides = {**(overrides or {}), "_permission_ceiling": "default"}
    if (payload or {}).get(VOICE_DELEGATION):
        explicit_permission = False
    worker_turn = (
        _active_worker_turn(session_id, sent_by_owner=(payload or {}).get(OWNER_SENT_KEY) is True)
        if source in _OWNER_ANSWER_SOURCES else None
    )
    if worker_turn is not None:
        # The worker's binding, not the composer's (see ``_active_worker_turn``):
        # the message joins a live turn at its next tool boundary, and when it
        # cannot (an attachment, a /compact, a parked worker) it runs as a turn
        # of the worker's own, never under the composer's agent or a broader
        # permission mode. The person picked none of these, so none is written
        # to the session row.
        profile_id = worker_turn.get("profile_id")
        project_id = worker_turn.get("project_id")
        worktree_id = worker_turn.get("worktree_id")
        own_text = {"system_prompt_append": (overrides or {}).get("system_prompt_append")}
        overrides = dict(worker_turn.get("overrides") or {})
        if api_user_scope.worker_launch(row):
            # That turn may have had instructions of its own; the role is kept apart.
            overrides.update(own_text)
        # A copied folder list would survive as this "user" row's own pick;
        # naming none runs it with the chat's stored folders (#1852).
        overrides.pop("workspace_project_ids", None)
        overrides = overrides or None
        payload = {**(payload or {}), WORKER_BOUND: True}
        explicit_permission = False
    elif source in _BINDING_SOURCES and overrides:
        try:
            from app.core.model_speed import stored_pair
            from app.db import database
            from app.db.sessions import SENT_BY_OWNER

            # Composer sends carry the shown pair every time; only a change is announced.
            picks_speed = window_pin is not None and (overrides.get("fast") is not None
                                                      or bool(overrides.get("speed")))
            pair_before = stored_pair(prior=database.get_session(session_id) or {}) if picks_speed else None
            if has_effort_base and overrides.get("effort"):
                saved_effort = (database.get_session(session_id) or {}).get("effort") or None
                if effort_base != saved_effort:
                    # The client's view of the effort is outdated (another tab,
                    # device or worker picked since): its level must not
                    # replace the newer one, which this turn runs on instead.
                    logger.info(
                        "Ignoring outdated effort %s for session %s "
                        "(client base %s, saved effort %s)",
                        overrides["effort"], session_id, effort_base, saved_effort,
                    )
                    overrides = {k: v for k, v in overrides.items() if k != "effort"}
                    if window_pin is not None:
                        # The caller tells open clients, so they show it.
                        window_pin["effort"] = saved_effort
            database.set_session_run_binding(
                session_id,
                model=overrides.get("model"),
                effort=overrides.get("effort"),
                permission_mode=overrides.get("permission_mode") if explicit_permission else None,
                set_by=SENT_BY_OWNER if owner_asked(payload or {}, source) else None,
                fast=overrides.get("fast"),
                speed=overrides.get("speed"),
                workspace_project_ids=overrides.get("workspace_project_ids"),
            )
            if picks_speed:
                # The pair as saved (a speed picked with a model switch is
                # stored only now), for the chat's other clients.
                saved = stored_pair(prior=database.get_session(session_id) or {})
                if saved["fast"] is not None and saved != pair_before:
                    window_pin.update(saved)
            if overrides.get("context_window"):
                # Checked against the model just saved, as the picker checks
                # it. A window the model does not offer is ignored: never
                # saved as the pin (which would be enforced as a ceiling)
                # and dropped from this turn, which runs on the saved pin or
                # the model default.
                from app.core.model_registry import offered_context_window

                row = database.get_session(session_id)
                if has_window_base and window_base != ((row or {}).get("context_window") or None):
                    # The client's view of the pin is outdated (another tab or
                    # device picked since): its window must not replace the
                    # newer pin, which this turn runs on instead.
                    logger.info(
                        "Ignoring outdated context window %s for session %s "
                        "(client base %s, saved pin %s)",
                        overrides["context_window"], session_id, window_base,
                        (row or {}).get("context_window"),
                    )
                    window = None
                else:
                    window = offered_context_window(row, overrides["context_window"])
                if window is None:
                    overrides = {k: v for k, v in overrides.items() if k != "context_window"}
                else:
                    database.set_session_run_binding(session_id, context_window=window)
                saved_pin = window or (row or {}).get("context_window") or None
                if window_pin is not None and has_window_base and saved_pin and saved_pin != window_base:
                    # The sending client's pin is now out of date (this send
                    # saved another window, e.g. after a model change, or
                    # another client picked first). The caller tells open
                    # clients, or their next send would be dropped as stale.
                    window_pin["context_window"] = saved_pin
        except Exception:  # noqa: BLE001 — never let this break an enqueue.
            logger.exception(
                "run-binding persist failed for session %s", session_id
            )
    # Only what a person sent from a chat: a connector's or an API call's agent
    # is that caller's configuration, and a voice delegation copies the row's.
    # A worker of a key's takes its agent as the request is queued.
    if (worker_turn is None and source in _OWNER_ANSWER_SOURCES and not one_agent
            and not (payload or {}).get(VOICE_DELEGATION)
            and _save_agent_pick(session_id, profile_id, by_key=not owner_asked(payload or {}, source))
            and window_pin is not None):
        # The chat's other open clients show it, or their next send would name
        # the earlier agent and put it back.
        window_pin["profile_id"] = profile_id
    if source in _WAKEUP_SUPERSEDING_SOURCES:
        # Durable, so the install that holds the session's latch (or a wake this
        # cancel cannot reach) learns of this message too.
        payload = {**(payload or {}), turns.PERSON_INPUT_KEY: True}
        _supersede_wakeups(session_id, owner_asked(payload, source))
        # ...and release the Stop latch. Stop means "nothing wakes this session
        # until the user sends a new message"; this IS that message,
        # so every wake producer is live again from here on. The same source set
        # as the wakeup supersede above, for the same reason — these are the
        # turns a PERSON authors. A server-originated turn must never lift a
        # stop the person asked for.
        try:
            from app.core.task_registry import task_registry

            if task_registry.clear_user_stop(session_id):
                logger.info(
                    "turn_manager: %s turn released the user-stop latch on %s",
                    source, session_id,
                )
        except Exception:  # noqa: BLE001 — never let this break an enqueue.
            logger.exception(
                "stop-latch release failed for session %s", session_id
            )
    with message_admission.submission(session_id, source, command_id):
        turn = turns.enqueue_turn(
            session_id,
            source,
            prompt=prompt,
            profile_id=profile_id,
            project_id=project_id,
            worktree_id=worktree_id,
            overrides=overrides,
            explicit_permission=explicit_permission,
            payload=payload,
            command_id=command_id,
            parent_turn_id=parent_turn_id,
            instance_id=instance_id,
            person_entered=_entry(person_entered),
            received_at=received_at,
            names_agent=named,
        )
    if (one_agent and named and not row["profile_id"] and turn.get("profile_id") == named
            and window_pin is not None):
        window_pin.update(profile_id=named, agent_fixed=True)
    return turn["id"]


def submit(
    session_id: str,
    source: str,
    *,
    prompt: Optional[str] = None,
    profile_id: Optional[str] = None,
    project_id: Optional[str] = None,
    worktree_id: Optional[str] = None,
    overrides: Optional[Dict[str, Any]] = None,
    explicit_permission: bool = False,
    payload: Optional[Dict[str, Any]] = None,
    command_id: Optional[str] = None,
    parent_turn_id: Optional[str] = None,
    instance_id: Optional[str] = None,
    no_kick: bool = False,
    caller: Optional[str] = None,
    person_entered: Any = False,
    received_at: Optional[float] = None,
) -> str:
    """Enqueue a new turn and kick the scheduler — the SYNCHRONOUS form.

    See :func:`_submit_blocking` for the full contract. This does the DB work on
    the CALLING thread; coroutine callers use :func:`submit_async` so the DB
    work never blocks their event loop. Synchronous handoff release uses this
    form in a worker thread and announces membership through the thread-safe
    lifecycle bus.

    ``no_kick=True`` skips the in-process kick entirely — used by the
    placement submit seam when the session is placed on ANOTHER
    runner: the durable queued row is the whole hand-off (that runner's
    turn_claim loop picks it up via NOTIFY wake or its 5s poll), and a local
    kick would only lose the placement-gate race in session_runtime.execute.
    The skip is an optimization, not a correctness gate — the execute-side
    placement check is the backstop either way.

    That hand-off needs a database both runners share. A chat a paired worker
    runs (its own database) never sees a row queued here; send that work to
    the owner instead (see the note at the top of ``turn_claim``, #1443).
    """
    reactivated: dict[str, Any] = {}
    try:
        turn_id = _submit_blocking(
            session_id,
            source,
            prompt=prompt,
            profile_id=profile_id,
            project_id=project_id,
            worktree_id=worktree_id,
            overrides=overrides,
            explicit_permission=explicit_permission,
            payload=payload,
            command_id=command_id,
            parent_turn_id=parent_turn_id,
            instance_id=instance_id,
            reactivated=reactivated,
            caller=caller,
            person_entered=person_entered,
            received_at=received_at,
        )
    finally:
        if reactivated:
            # Sync handoff release runs in a worker thread. The lifecycle bus
            # marshals delivery to each subscriber's loop without creating a
            # foreign event loop for sync_engine's locks and connection writers.
            _announce_reactivated_sync(session_id, reactivated)
    if not no_kick:
        _kick(session_id)
    return turn_id


async def submit_async(
    session_id: str,
    source: str,
    *,
    prompt: Optional[str] = None,
    profile_id: Optional[str] = None,
    project_id: Optional[str] = None,
    worktree_id: Optional[str] = None,
    overrides: Optional[Dict[str, Any]] = None,
    explicit_permission: bool = False,
    payload: Optional[Dict[str, Any]] = None,
    command_id: Optional[str] = None,
    parent_turn_id: Optional[str] = None,
    instance_id: Optional[str] = None,
    no_kick: bool = False,
    caller: Optional[str] = None,
    person_entered: Any = False,
    received_at: Optional[float] = None,
    announced: Optional[Dict[str, Any]] = None,
) -> str:
    """:func:`submit` for async callers — identical semantics, off the loop.

    ``announced``, when given, receives the saved run settings this send
    pushed to the chat's open clients here (an outdated effort or context
    window it dropped, a speed pick, a new agent). A forwarded send returns them to the
    sending worker, whose open clients this worker cannot reach (#1609).

    ``person_entered`` (both forms): only the host's admission points of the
    owner's own input pass True (the chat socket's composer send, a worktree
    chat's opening prompt) or the value of the row they carry (hand-off).
    It is never read from a payload (``turns.PERSON_ENTERED_KEY``).

    ``received_at`` (both forms): see :func:`turns.enqueue_turn`.

    ``caller`` (both forms): who sent a ``user`` or ``queue`` turn, as
    ``session_modes.caller_of`` names the authenticated principal. Omitted,
    the turn is stamped unknown and the owner's no-project chat keeps its
    ceiling for it (see :func:`_stamp_caller`).

    ONE thread hop covers the blocking DB work; the kick then fires HERE, on the
    caller's event loop, because the registered kick
    (``turn_scheduler.kick``) needs ``asyncio.get_running_loop()`` to schedule
    the start and silently drops the nudge from a worker thread. Ordering is
    unchanged: the turn is durably ``queued`` before the kick.
    """
    message_admission.check_cancelled(session_id, command_id)
    held: Optional[Dict[str, Any]] = None
    if source in _OWNER_ANSWER_SOURCES and prompt and not (payload or {}).get(VOICE_DELEGATION):
        # A message never answers a permission request in the app, even "yes"
        # (app/core/owner_confirm). The requests stay pending on their prompts,
        # and the calls this chat waits on are let go once this message is
        # queued, so it is never stranded behind them (#523).
        from app.core import owner_confirm

        held = await owner_confirm.on_owner_message(session_id, prompt)
    window_pin: Dict[str, Any] = {}
    reactivated: dict[str, Any] = {}
    picks_speed = source in _BINDING_SOURCES and bool(overrides) and (
        overrides.get("fast") is not None or bool(overrides.get("speed")))
    from app.api.sessions_permissions import settings_lock

    # A speed pick is saved and announced under the lock live picks use, so
    # the chat's clients hear the pairs in the order they were saved.
    async with settings_lock(session_id) if picks_speed else contextlib.nullcontext():
        try:
            blocking = asyncio.to_thread(
                _submit_blocking,
                session_id,
                source,
                prompt=prompt,
                profile_id=profile_id,
                project_id=project_id,
                worktree_id=worktree_id,
                overrides=overrides,
                explicit_permission=explicit_permission,
                payload=payload,
                command_id=command_id,
                parent_turn_id=parent_turn_id,
                instance_id=instance_id,
                window_pin=window_pin,
                reactivated=reactivated,
                caller=caller,
                person_entered=person_entered,
                received_at=received_at,
            )
            turn_id = await (_to_the_end(blocking) if picks_speed else blocking)
        finally:
            if reactivated:
                await _announce_reactivated(session_id, reactivated["user_id"])
        if window_pin:
            await _announce_window_pin(session_id, window_pin)
            if announced is not None:
                announced.update(window_pin)
    if held is not None:
        # The message is durably queued now, so the waiting call's release
        # can hand it to the engine before answering the call "not run yet".
        from app.core import owner_confirm

        await owner_confirm.park(session_id, held.get("park") or ())
    if not no_kick:
        _kick(session_id)
    return turn_id


async def _to_the_end(work: Any) -> Any:
    """Await ``work``; a cancel waits for it to finish first, then propagates.

    The save runs on a thread that a cancel does not stop, so the lock around
    it is let go only once the pair is written.
    """
    task = asyncio.ensure_future(work)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.wait({task})
        raise


def _reactivate_for_send(
    session_id: str, source: str, payload: Optional[Dict[str, Any]],
    reactivated: dict[str, Any] | None,
) -> None:
    """Shared membership write for a local intake OR a forwarding sender."""
    if source not in _REACTIVATING_SOURCES:
        return
    if (payload or {}).get(VOICE_DELEGATION):
        _wake_snoozed_for_voice(session_id, reactivated)
        return
    from app.core import archive_guard
    from app.db import database

    if archive_guard.is_archived(session_id):
        raise archive_guard.SessionArchived(session_id)
    row = database.get_session(session_id)
    if row and not row.get("is_active", True):
        # On the sending worker this supersedes its own possibly unreplicated
        # settle with a newer membership clock. The runner still does this too.
        # Activating also ends a snooze: the owner's message wakes it early.
        database.set_session_active(session_id, True)
        if reactivated is not None:
            reactivated.update(user_id=row.get("api_user_id") or "admin",
                               user_type="api_user" if row.get("api_user_id") is not None else "admin")


def _wake_snoozed_for_voice(session_id: str, reactivated: dict[str, Any] | None) -> None:
    """A spoken request ends a snooze; a plain settled chat stays settled.

    A call keeps a settled chat settled (it is not the owner reopening it), but
    a snoozed chat comes back when the owner talks to it, as a typed message
    would bring it back. The write is conditional under the row lock, so a
    newer settle or unsnooze wins.
    """
    from app.network import session_active

    row = session_active.write_wake(session_id)
    if row is not None and reactivated is not None:
        reactivated.update(user_id=row.get("api_user_id") or "admin",
                           user_type="api_user" if row.get("api_user_id") is not None else "admin")


async def reactivate_for_send(
    session_id: str, source: str = "user", payload: Optional[Dict[str, Any]] = None,
) -> None:
    """Reactivate and notify HERE before forwarding an explicit owner's send."""
    reactivated: dict[str, Any] = {}
    try:
        await asyncio.to_thread(_reactivate_for_send, session_id, source, payload, reactivated)
    finally:
        if reactivated:
            await _announce_reactivated(session_id, reactivated["user_id"])


def _announce_reactivated_sync(session_id: str, reactivated: dict[str, Any]) -> None:
    from app.core.global_events import global_events

    try:
        global_events.lifecycle(reactivated["user_id"], {
            "type": "user_session_updated", "session_id": session_id, "updates": {"is_active": True, "snoozed_until": None},
        }, user_type=reactivated["user_type"])
    except Exception:  # noqa: BLE001 — a durable membership write still needs its turn.
        logger.warning("Could not announce reactivation of %s", session_id, exc_info=True)


async def _announce_reactivated(session_id: str, user_id: str) -> None:
    """Reach watchers and unopened sidebars, including the sending device."""
    from app.core.sync_engine import sync_engine

    try:
        await sync_engine.broadcast_session_updated(
            session_id=session_id, updates={"is_active": True, "snoozed_until": None}, source_device_id=None,
        )
        await sync_engine.broadcast_user_session_updated(
            user_id=user_id, session_id=session_id, updates={"is_active": True, "snoozed_until": None}, source_device_id=None,
        )
    except Exception:  # noqa: BLE001 — membership and the queued turn are durable.
        logger.warning("Could not announce reactivation of %s", session_id, exc_info=True)


async def take_worker_agent(session: Dict[str, Any], profile_id: str) -> None:
    """:func:`api_user_scope.settle_worker_agent` for a direct run in ``session`` that
    is about to start, and show it; ``enqueue_turn`` does so for a queued one."""
    if not session.get("is_worker"):
        return
    from app.core import api_user_scope
    from app.db.async_database import run_sync
    from app.db.base import get_db

    def settle() -> bool:
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM sessions WHERE id = %s FOR UPDATE", (session["id"],))
            row = cursor.fetchone()
            key = row and api_user_scope.session_api_user_id(row, cursor)
            return bool(key) and api_user_scope.settle_worker_agent(cursor, {**row, "api_user_id": key}, profile_id)

    if await run_sync(settle):
        await _announce_window_pin(session["id"], {"profile_id": profile_id, "agent_fixed": True})


async def _announce_window_pin(session_id: str, updates: Dict[str, Any]) -> None:
    """Push the chat's saved context-window pin (and speed pair) to its open clients.

    The same ``session_updated`` push a picker change sends (#1895): a client
    adopts it as its pin, so its next send's ``context_window_base`` matches.
    """
    try:
        from app.core.sync_engine import sync_engine

        await sync_engine.broadcast_session_updated(
            session_id=session_id, updates=updates, source_device_id=None,
        )
    except Exception:  # noqa: BLE001 — the turn is queued either way.
        logger.warning("Could not announce the context window of %s", session_id, exc_info=True)


def remove_queued(turn_id: str) -> Optional[Dict[str, Any]]:
    """Remove a still-``queued`` turn (a queue chip the user dropped).

    Thin wrapper over the guarded terminal transition: settle the turn to
    ``aborted`` with ``stop_reason='removed_from_queue'``. The history row is
    KEPT (the log is the record) and NO scheduler kick fires — removing a queued
    item never starts anything.

    The ``state == 'queued'`` guard is atomic inside the UPDATE, so a turn that
    raced to live between the user's click and this call is left alone (``None``
    returned) rather than aborted mid-flight. Returns the aborted turn row on
    success, else ``None``.
    """
    return turns.remove_queued_turn(turn_id)


def _interrupt_turn(session_id, mode, stop_background=False, turn_id=None, source=None):
    # A dead runner cannot observe interrupt intent. Settle its turn and append
    # the terminal event so connected clients also leave their working state.
    if mode == "stop":
        recovered = turns.stop_orphaned_turns(
            session_id, turn_id, stop_background=stop_background,
            capture_input=stop_background and source in (None, *turns.USER_STOP_SOURCES),
        )
        if recovered:
            from app.db.session_events import append_events_with_lock_retry

            append_events_with_lock_retry(session_id, [
                {"type": "turn.aborted", "turn_id": row["id"],
                 "payload": {"reason": "interrupt", "message": "Session stopped"}}
                for row in recovered
            ])
            return recovered[0]
    return turns.interrupt_turn(
        session_id, mode, stop_background=stop_background, turn_id=turn_id,
        **({"source": source} if source else {}),
    )


def interrupt(
    session_id: str,
    mode: str,
    stop_background: bool = False,
    turn_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Interrupt a session's live turn — the ONE interrupt implementation.

    ``mode`` is ``'stop'`` or ``'send_now'``; ``stop_background`` records whether
    background children should be torn down. Flips the durable row FIRST (the
    guarded ``running -> interrupting`` transition — the durable intent), THEN
    fires the interrupt executor so the live runtime reacts (adapter interrupt +
    escalation). A Stop with no valid lease settles the orphaned turn and
    records its terminal event instead. Returns the changed turn row, or
    ``None`` when there is no matching live turn.

    ``turn_id`` (optional) binds the interrupt to a specific turn identity: it
    is threaded to BOTH the DB transition (so a stale stop whose target turn
    already settled matches zero rows → ``None`` → no executor fire) and the
    runtime signal (so the live runtime is only signalled when it is executing
    that turn). ``None`` keeps the session-scoped behavior used by the
    internal auto/resource/send-now callers.

    SYNCHRONOUS: the guarded UPDATE runs on the calling thread. **From a
    coroutine use :func:`interrupt_async`** — this is the stop button's hot
    path, and a sync DB write there freezes every other connection.
    """
    row = _interrupt_turn(
        session_id, mode, stop_background=stop_background, turn_id=turn_id
    )
    if row is not None and row["state"] == "interrupting":
        _fire_interrupt_executor(session_id, mode, turn_id)
    if mode == "send_now":
        # Parking releases the live slot. There may be nothing to interrupt,
        # but the user's already-queued messages still need a scheduling tick.
        # A live turn keeps the early kick out; its settlement drains as usual.
        _kick(session_id)
    return row


async def interrupt_async(
    session_id: str,
    mode: str,
    stop_background: bool = False,
    turn_id: Optional[str] = None,
    *, source: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """:func:`interrupt` for async callers — identical semantics, off the loop.

    The durable ``running -> interrupting`` flip runs in a worker thread; the
    executor then fires HERE, on the caller's event loop, because the registered
    executor is a coroutine function that needs a running loop to be scheduled
    (from a worker thread ``_fire_interrupt_executor`` would have to drop it).
    Ordering is unchanged: durable row first, runtime signal second.
    """
    row = await asyncio.to_thread(
        _interrupt_turn,
        session_id,
        mode,
        stop_background=stop_background,
        turn_id=turn_id,
        **({"source": source} if source else {}),
    )
    if row is not None and row["state"] == "interrupting":
        _fire_interrupt_executor(session_id, mode, turn_id)
    if mode == "send_now":
        # Parking releases the live slot. There may be nothing to interrupt,
        # but the user's already-queued messages still need a scheduling tick.
        # A live turn keeps the early kick out; its settlement drains as usual.
        _kick(session_id)
    return row


def capture_stop_receipt(
    session_id: str, turn_id: Optional[str], flipped: Optional[Dict[str, Any]],
) -> Optional[dict]:
    """One guarded admission/receipt, not check-then-act cleanup permission."""
    return turns.capture_stop_receipt(session_id, turn_id, flipped)


def stop_target_finished(session_id: str, turn_id: Optional[str]) -> bool:
    """Whether a turn-scoped Stop that reached nothing named a turn that has ENDED.

    Only then may the page hear "nothing was stopped". A target still
    ``interrupting`` or ``draining`` is being stopped by an earlier Stop: the
    repeat matched no row, but its page must keep waiting on that Stop (#1258).
    """
    if not turn_id:
        return False
    row = turns.get_turn(turn_id)
    return bool(row and row.get("session_id") == session_id and row["state"] in turns.TERMINAL_STATES)


# ---------------------------------------------------------------------------
# Wait helpers (event-driven, with a backing-off poll as the safety net)
# ---------------------------------------------------------------------------
#
# These block a caller (automation, the cluster/cloud intake, the voice bridge,
# tests) for as long as five minutes, so they must not poll the turns table
# synchronously on the event loop (that stalls every other coroutine on the
# worker for the whole wait). Two legs:
#
# * **Latency** rides the PostgreSQL ``session_events`` NOTIFY gateway. Every
#   terminal turn event (``turn.completed`` / ``turn.aborted`` / ``turn.parked``)
#   is appended to ``session_events``, and that append fires ``pg_notify`` on the
#   ``session_events`` channel (see :mod:`app.db.session_events`). The gateway's
#   LISTEN thread hands us the tick, we set the waiter's event and re-check at
#   once — so the common case settles in one extra query, within a millisecond
#   of the turn actually settling.
# * **Correctness** rides a poll that starts at the caller's ``poll_interval``
#   and doubles up to :data:`MAX_POLL_INTERVAL`. With PostgreSQL unreachable, on
#   the SQLite test shim, or for a settle that somehow appends no event, the poll
#   alone still returns the right answer, just later: a full 300 s wait costs
#   ~155 reads at the 2 s ceiling instead of the ~6000 the 50 ms cadence issued
#   (~0.5/s instead of 20/s), and with the gateway healthy it is two.
#
# Both legs run their DB reads through :func:`asyncio.to_thread`, so nothing in
# here ever touches psycopg2 from the loop thread.

# Ceiling for the exponential poll backoff. A caller that explicitly asks for a
# SLOWER cadence than this keeps its own interval (the ceiling is never allowed
# to speed a poll up).
MAX_POLL_INTERVAL = 2.0
# asyncio treats a timer as due when it is within one clock resolution of
# firing, so a wait can return that much before the deadline it was given.
_CLOCK_SLACK = time.get_clock_info("monotonic").resolution

# Growth factor per un-woken poll.
POLL_BACKOFF_FACTOR = 2.0

# session_id -> set of (loop, asyncio.Event) waiter pairs. Mutated from the
# gateway's LISTEN thread as well as from the loop, so it is guarded by a
# THREADING lock (never an asyncio one).
_waiters: Dict[str, Set[Tuple[Any, Any]]] = {}
_waiters_lock = threading.Lock()
_gateway_listener_registered = False


def _on_gateway_tick(session_id: str) -> None:
    """Gateway global listener — runs on the LISTEN thread, so it must be cheap
    and must never raise. Sets every waiter event registered for the session."""
    with _waiters_lock:
        pairs = list(_waiters.get(session_id, ()))
    for loop, event in pairs:
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:
            pass  # Loop already closed — that waiter is gone anyway.


def _ensure_gateway_listener() -> None:
    """Register the gateway global listener exactly once (best-effort).

    No gateway (PostgreSQL unreachable, test shim) ⇒ the waits degrade to the
    backing-off poll, which is still correct — only slower to notice. Mirrors
    :func:`app.core.interaction_wait._ensure_listener`.
    """
    global _gateway_listener_registered
    if _gateway_listener_registered:
        return
    try:
        from app.core.event_gateway import get_gateway

        get_gateway().add_global_listener(_on_gateway_tick)
        _gateway_listener_registered = True
    except Exception:  # noqa: BLE001
        logger.warning(
            "turn_manager: gateway listener unavailable — wait helpers fall "
            "back to poll-only cadence",
            exc_info=True,
        )


class _SessionWake:
    """A wake handle for one session's NOTIFY ticks.

    ``session_id`` may be unknown at construction time (``wait_settled`` only
    learns it from the turn row it is waiting on), so the binding is lazy and
    idempotent — :meth:`bind` registers on the first real id and does nothing
    thereafter. Always used from a single coroutine; :meth:`close` MUST run in
    that coroutine's ``finally`` so a cancelled wait leaves no registration
    behind.
    """

    __slots__ = ("_event", "_loop", "_session_id")

    def __init__(self, session_id: Optional[str] = None) -> None:
        self._session_id: Optional[str] = None
        self._event = asyncio.Event()
        self._loop = asyncio.get_running_loop()
        self.bind(session_id)

    def bind(self, session_id: Optional[str]) -> None:
        """Register for ``session_id``'s ticks (first non-empty id wins)."""
        if not session_id or self._session_id is not None:
            return
        _ensure_gateway_listener()
        with _waiters_lock:
            _waiters.setdefault(session_id, set()).add((self._loop, self._event))
        self._session_id = session_id

    async def wait(self, timeout: float) -> bool:
        """Sleep until a NOTIFY tick arrives or ``timeout`` elapses.

        Returns ``True`` when a tick woke us (the caller resets its backoff:
        the session is moving), ``False`` on the plain timeout.
        """
        try:
            await asyncio.wait_for(self._event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            return False
        finally:
            self._event.clear()
        return True

    def close(self) -> None:
        """Drop the registration; the session key goes with the last waiter."""
        session_id = self._session_id
        if session_id is None:
            return
        self._session_id = None
        with _waiters_lock:
            pairs = _waiters.get(session_id)
            if not pairs:
                return
            pairs.discard((self._loop, self._event))
            if not pairs:
                _waiters.pop(session_id, None)


def _next_interval(interval: float, poll_interval: float) -> float:
    """Back off one step, never past the ceiling (or the caller's own, slower,
    cadence)."""
    return min(interval * POLL_BACKOFF_FACTOR, max(MAX_POLL_INTERVAL, poll_interval))


def _session_is_idle(session_id: str) -> bool:
    """No turn row in ANY non-terminal state — one atomic read.

    This must be a SINGLE statement (``turns.session_has_unsettled_turns``),
    never separate live/queued reads: the queued→running handoff moves a turn
    from the second-checked set into the first-checked set, so a two-read
    predicate that straddles ``start_turn``'s commit can see neither and declare
    a session idle while its turn is running. Blocking — call off the loop.
    """
    return not turns.session_has_unsettled_turns(session_id)


async def wait_settled(
    turn_id: str,
    timeout: float = 300.0,
    poll_interval: float = 0.05,
) -> Optional[Dict[str, Any]]:
    """Wait until ``turn_id`` reaches a terminal state (completed/aborted/parked)
    and return its row, or ``None`` on timeout / unknown turn.

    Used by automation (block until a headless turn finishes) and tests.

    Wakes on the session's NOTIFY ticks; ``poll_interval`` is the FIRST re-check
    delay of the backstop poll, which then backs off exponentially to
    :data:`MAX_POLL_INTERVAL`. Return values and timeout semantics are exactly
    those of the original 50 ms poll: the state is checked once before any sleep,
    an unknown turn keeps being retried until the deadline, and a lapsed deadline
    yields ``None``.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    interval = poll_interval
    wake = _SessionWake()
    try:
        while True:
            turn = await asyncio.to_thread(turns.get_turn, turn_id)
            if turn is not None:
                if turn["state"] in turns.TERMINAL_STATES:
                    return turn
                # Only now do we know which session's ticks to listen for.
                wake.bind(turn.get("session_id"))
            remaining = deadline - loop.time()
            # asyncio may fire a timer up to one clock resolution early, so
            # a deadline within that slack has lapsed: without this the final
            # backstop wait returns with microseconds left and the loop reads
            # the row one extra time before giving up.
            if remaining <= _CLOCK_SLACK:
                return None
            if await wake.wait(min(interval, remaining)):
                interval = poll_interval  # Session is moving — stay responsive.
            else:
                interval = _next_interval(interval, poll_interval)
    finally:
        wake.close()


async def wait_session_idle(
    session_id: str,
    timeout: float = 300.0,
    poll_interval: float = 0.05,
) -> bool:
    """Wait until ``session_id`` is idle — no live turn AND no queued turns —
    and return ``True``, or ``False`` on timeout.

    Used by the non-WS intake callers (automation / cluster / cloud) that submit
    then block until the session has fully drained. Same wake/backoff design and
    the same timeout semantics as :func:`wait_settled`.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    interval = poll_interval
    wake = _SessionWake(session_id)
    warnings = DBPollWarnings()
    try:
        while True:
            try:
                if await asyncio.to_thread(_session_is_idle, session_id):
                    return True
            except DB_POLL_ERRORS:
                # An unavailable read is not proof of idle. Keep the same
                # deadline and wake/backoff cadence; cancellation still escapes.
                warnings.warn(logger, "Session idle", session_id)
            remaining = deadline - loop.time()
            # asyncio may fire a timer up to one clock resolution early, so
            # a deadline within that slack has lapsed: without this the final
            # backstop wait returns with microseconds left and the loop reads
            # the row one extra time before giving up.
            if remaining <= _CLOCK_SLACK:
                return False
            if await wake.wait(min(interval, remaining)):
                interval = poll_interval
            else:
                interval = _next_interval(interval, poll_interval)
    finally:
        wake.close()
