"""Durable wakeups.

:func:`schedule` persists the wake to ``pending_wakeups`` first, so an app
restart does not drop it, and :func:`rehydrate_pending` re-arms this install's
rows on boot. Firing is a *claim* (delete the row, then run) so a rehydrated
timer and a peer install cannot double-fire — and because the claim is
destructive, a submit that raises or refuses puts the row BACK with a
backed-off ``fire_at`` instead of dropping the wake on the floor.

The idle-at-edge watchdog that used to live here (a periodic sweep that sent
bare ``/compact`` turns to idle sessions near the context limit) is retired. A
turn the context limit cuts off now reports it (``needs_compaction``) and the
turn scheduler compacts and continues that work directly
(:mod:`app.core.compact_continue`). An idle session needs nothing: Claude Code
compacts before the request of its next turn, and native sessions before
every request. Rows the old watchdog left behind are dropped at boot
(:data:`RETIRED_SOURCES`).

A wake does NOT run a query of its own. :func:`_fire` enrolls the prompt in the
v2 turn queue (``await turn_manager.submit_async(..., source="wakeup")``), so the wake goes
through the same run lease and one-live-turn-per-session index every other turn
obeys. Firing straight at the query engine would create a second agent loop
against a session that already has one running: a forked conversation DAG, no
``turns`` row, no lease, and untracked spend.

Two cancellation rules keep armed wakes from stacking up:

* :func:`schedule` replaces any outstanding wake for the same
  ``(session_id, source)`` — one pending wake per producer, never a pile;
* a user message supersedes every pending wake for the session
  (:func:`cancel_session_wakeups`, called from ``turn_manager.submit`` on
  ``user``/``queue`` turns). The agent can re-arm on its next turn.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from app.core.api_user_scope import OWNER_ASKED_KEY
from app.core.config import settings
from app.db import wakeups as wakeups_db

logger = logging.getLogger(__name__)

# Overdue-wake rehydrate stagger: on boot, wakes whose fire_at already passed are
# re-armed a few seconds apart (capped) instead of all firing at once, so a long
# outage does not stampede the query engine at startup.
_REHYDRATE_STAGGER_SECONDS = 3.0
_REHYDRATE_STAGGER_CAP_SECONDS = 60.0

# Submit-failure retry policy. The claim is destructive (the row is deleted
# before the turn is submitted, which is what stops a double fire), so a submit
# that raises or refuses would otherwise lose the wake outright. A failed submit
# re-inserts the SAME row id with a backed-off ``fire_at`` and re-arms it; after
# _RETRY_MAX_ATTEMPTS the wake is dropped loudly (log + a system note on the
# session) instead of silently.
_RETRY_BASE_SECONDS = 5.0
_RETRY_MAX_SECONDS = 120.0
_RETRY_MAX_ATTEMPTS = 5

# Per-wakeup submit-failure counter, keyed by wakeup id. In-process only: a
# restart resets it, which at worst grants a rehydrated row one more round of
# retries — the safe direction for a wake that has not run yet.
_retry_attempts: "dict[str, int]" = {}

# Per-wakeup count of held-message screenings that could not finish
# (``turn_scheduler.held_delivery_refusal``), keyed like the above. Only
# paces the re-check; it never counts toward _RETRY_MAX_ATTEMPTS, so a
# screening that keeps failing never drops a message. Cleared once a
# screening decides or the wake is retired; a restart resets it.
_screen_attempts: "dict[str, int]" = {}


def _forget_attempts(wakeup_id: Any) -> None:
    """Retire both per-wakeup counters (the wake is done with)."""
    _retry_attempts.pop(str(wakeup_id), None)
    _screen_attempts.pop(str(wakeup_id), None)

#: ``system.note`` subtype for the "this wake never ran" line.
DROPPED_NOTE_SUBTYPE = "wakeup_dropped"

#: ``pending_wakeups.source`` for peer messages held while their receiver was
#: parked (``turn_scheduler``). The row's prompt is the held messages; firing
#: it promotes them to a ``source="promotion"`` turn. A user's message does not
#: supersede it, because the row is the only copy of those messages.
HELD_PEER_SOURCE = "held_peer_promotion"

#: ``fire_at`` of a held row with no timer: progress notes (#960) never wake
#: a session on their own; they ride its next turn, whatever starts it. A
#: legacy row merged into one keeps its own earlier deadline.
NEVER_FIRE_AT = 253402300799.0  # 9999-12-31T23:59:59Z


def never_fires(row: Dict[str, Any]) -> bool:
    """True for a held row with no timer (:data:`NEVER_FIRE_AT`)."""
    try:
        return float(row.get("fire_at") or 0.0) >= NEVER_FIRE_AT
    except (TypeError, ValueError):
        return False

#: ``pending_wakeups.source`` for a resume after a usage limit resets
#: (``app.core.limit_resume``). Its ``reason`` column holds that module's
#: metadata as JSON. A user's message supersedes it like any other wake.
LIMIT_RESUME_SOURCE = "limit_resume"

# Live references to in-flight wake timer tasks, keyed by wakeup id (asyncio
# keeps only weak refs, and the key is what lets a specific wake be disarmed
# when its row is deleted out from under it).
_timers: "dict[str, asyncio.Task]" = {}

# Strong refs for the (unexpected) idless row — same GC guard, no key.
_anon_timers: "set[asyncio.Task]" = set()

#: ``pending_wakeups.source`` values no producer writes any more: the retired
#: idle-at-edge watchdog's ``/compact`` nudges. A leftover row is dropped at
#: boot instead of firing.
RETIRED_SOURCES = frozenset({"idle_watchdog"})

# The loop the wake timers run on, so a cancel made on a worker thread
# (``cancel_session_wakeups`` from ``turn_manager.submit``) can still publish
# the chat's new state there. Set whenever a timer is armed.
_loop: "Optional[asyncio.AbstractEventLoop]" = None

# Strong refs for in-flight presence publishes (same GC guard as the timers).
_publishes: "set[asyncio.Task]" = set()


async def _publish(session_id: str) -> None:
    from app.core.task_persistence import broadcast_running_task_presence

    await broadcast_running_task_presence([session_id])


def _publish_presence(session_id: Optional[str]) -> None:
    """A wake was armed or retired: republish the chat's running presence.

    An armed wake counts as running work (``wakeups_db.armed_wake_sql``), so
    the sidebar shows the chat parked on it and peers see ``parked``. Without
    this, a chat would keep its old state until something else touched it.
    Fire-and-forget from any thread; never raises.
    """
    if not session_id:
        return
    try:
        from app.db.session_events import notify_session_write

        # Peers' runtime view: queues a network scan, no database work, and is
        # made for the writer's thread, so it runs here rather than on the loop.
        notify_session_write(str(session_id), "session_runtime")
        try:
            running: "Optional[asyncio.AbstractEventLoop]" = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None:
            task = running.create_task(_publish(str(session_id)))
            _publishes.add(task)
            task.add_done_callback(_publishes.discard)
            return
        loop = _loop
        if loop is None or loop.is_closed():
            return
        asyncio.run_coroutine_threadsafe(_publish(str(session_id)), loop)
    except Exception:  # noqa: BLE001 — presence is best-effort.
        logger.debug("wakeup presence publish failed for %s", session_id, exc_info=True)


def _now_epoch() -> float:
    return datetime.now(timezone.utc).timestamp()


# ---------------------------------------------------------------------------
# Firing + arming
# ---------------------------------------------------------------------------

class AgentLookupFailed(Exception):
    """The wake's agent could not be looked up (e.g. a database error).

    Distinct from "no such agent": the agent may well exist, so the wake is
    retried rather than dropped.
    """


async def _resolve_profile_id(row: Dict[str, Any]) -> Optional[str]:
    """The profile a wake should run under: the row's, else the session's.

    A wakeup persisted without a profile (an older row, or a producer that had
    none to hand) would enqueue a turn the runtime cannot resolve an agent for,
    so the session's own profile is the fallback and "neither" is a drop.

    ``None`` means the agent is confirmed missing. A lookup that fails raises
    :class:`AgentLookupFailed` instead: a transient error must not drop a wake
    for good.
    """
    from app.db import database

    profile_id = row.get("profile_id")
    session_id = row.get("session_id")
    try:
        if not profile_id and session_id:
            session = await asyncio.to_thread(database.get_session, session_id)
            profile_id = (session or {}).get("profile_id")
        if profile_id and await asyncio.to_thread(database.get_profile, profile_id):
            return profile_id
    except Exception as exc:  # noqa: BLE001 — a failed lookup must not submit a bad turn.
        logger.warning("wakeup profile lookup failed for session %s", session_id, exc_info=True)
        raise AgentLookupFailed(f"{type(exc).__name__}: {exc}") from exc
    return None


def _session_api_user_id(session_id: Optional[str]) -> Optional[str]:
    """The API key ``session_id`` runs as (``None`` = the owner). Sync (DB)."""
    if not session_id:
        return None
    from app.core import api_user_scope
    from app.db import database

    return api_user_scope.session_api_user_id(database.get_session(session_id))


def note_event(message: str, *, reason: str, source: Optional[str], wakeup_id: Optional[str] = None) -> Dict[str, Any]:
    return {
        "type": "system",
        "subtype": DROPPED_NOTE_SUBTYPE,
        "data": {
            "message": message,
            "reason": reason,
            "source": source,
            "wakeup_id": wakeup_id,
        },
    }


async def announce_note(
    session_id: Optional[str], message: str, *, reason: str,
    source: Optional[str], wakeup_id: Optional[str] = None,
) -> None:
    """Post a "nothing resumed by itself" note on the SESSION's own log.

    An unfenced ``system`` frame (the seam the supervisor's teardown note
    uses), so the stall is visible where the user is already looking.
    Strictly best-effort: never raises.
    """
    if not session_id:
        return
    try:
        from app.core.turn_recorder import record_drained_event

        await record_drained_event(str(session_id), note_event(message, reason=reason, source=source, wakeup_id=wakeup_id))
    except Exception:  # noqa: BLE001 — a note must never break the wake path.
        logger.debug(
            "wakeup drop note failed for session %s", session_id, exc_info=True
        )


async def _announce_dropped_wake(row: Dict[str, Any], reason: str) -> None:
    """Tell the SESSION that a wake it was promised will never run.

    The agent parked expecting to be woken, so without a note the session sits
    silent until a human types something.
    """
    await announce_note(
        row.get("session_id"),
        "A scheduled wake-up for this session could not be started "
        f"({reason}). Nothing resumed automatically — send a message to "
        "continue.",
        reason=reason, source=row.get("source"), wakeup_id=row.get("id"),
    )


async def announce_removed_agent_once(row: Dict[str, Any], reason: str) -> None:
    """Post a removed-agent notice unless the session already shows it.

    One retirement cancels a session's wakes, its parked continuation and
    every later context wake (each background task that finishes asks for
    one). They all have the same cause, so the session gets one notice, not
    one per refusal. Best-effort: a failed check posts the notice.
    """
    session_id = row.get("session_id")
    if not session_id:
        return
    try:
        from app.db import session_events

        latest = await asyncio.to_thread(
            session_events.get_latest_system_note, str(session_id), DROPPED_NOTE_SUBTYPE
        )
    except Exception:  # noqa: BLE001 — never let the check hide the notice.
        logger.debug("dropped-note lookup failed for session %s", session_id, exc_info=True)
        latest = None
    if latest and (latest.get("data") or {}).get("reason") == reason:
        return
    await _announce_dropped_wake(row, reason)


async def _rearm_after_failed_submit(row: Dict[str, Any], reason: str) -> None:
    """Re-insert and re-arm a claimed wake whose turn submission did not take.

    The claim already deleted the row, so this is what keeps the wake alive:
    the SAME id is written back with a backed-off ``fire_at`` and a fresh timer
    is armed on it. Re-using the id keeps the one-row-per-wake invariant (and
    the claim's double-fire guarantee) intact for the retry.

    After :data:`_RETRY_MAX_ATTEMPTS` the wake is given up on — logged at ERROR
    with the last refusal reason and announced on the session — rather than
    retried forever against a condition that is clearly not clearing.
    """
    wakeup_id = row.get("id")
    session_id = row.get("session_id")
    attempt = _retry_attempts.get(str(wakeup_id), 0) + 1 if wakeup_id else 1
    if _keeps_row(row):
        # This wake kept its row (_keeps_row): re-arm the timer only,
        # at the backoff's last step once there, until admission takes it or a
        # Stop, delete, archive or the chat moving away retires it at the next fire.
        delay = min(_RETRY_BASE_SECONDS * (2 ** min(attempt - 1, 8)), _RETRY_MAX_SECONDS)
        _retry_attempts[str(wakeup_id)] = attempt
        logger.warning("wakeup %s (session %s, source %s) submit failed (%s) — re-armed in %.0fs "
                       "(attempt %d)", wakeup_id, session_id, row.get("source"), reason, delay, attempt)
        _arm(row, delay)
        return
    if attempt > _RETRY_MAX_ATTEMPTS:
        if wakeup_id:
            _forget_attempts(wakeup_id)
        logger.error(
            "wakeup %s (session %s, source %s) dropped after %d failed submit "
            "attempts: %s",
            wakeup_id, session_id, row.get("source"), _RETRY_MAX_ATTEMPTS,
            reason,
        )
        await _announce_dropped_wake(row, reason)
        return

    delay = min(
        _RETRY_BASE_SECONDS * (2 ** (attempt - 1)), _RETRY_MAX_SECONDS
    )
    fire_at = _now_epoch() + delay
    try:
        replacement = await asyncio.to_thread(
            wakeups_db.create_wakeup,
            id=str(wakeup_id),
            session_id=str(session_id),
            prompt=row.get("prompt"),
            fire_at=fire_at,
            profile_id=row.get("profile_id"),
            project_id=row.get("project_id"),
            reason=row.get("reason"),
            model=row.get("model"),
            source=row.get("source") or "schedule_wakeup",
            instance_id=row.get("instance_id") or settings.effective_instance_id,
            # The same wake, so it stays older than what a person or a Stop did
            # after it was armed, including while this submit was in flight.
            created_at=row.get("created_at"),
            stop_seq=row.get("stop_seq"),
            owner_asked=row.get("owner_asked"),
            overrides=row.get("overrides"),
        )
    except Exception:  # noqa: BLE001 — a re-arm failure is a real drop.
        logger.exception(
            "wakeup %s (session %s) could not be re-armed after a failed "
            "submit (%s) — the wake is lost",
            wakeup_id, session_id, reason,
        )
        await _announce_dropped_wake(row, reason)
        return

    if wakeup_id:
        _retry_attempts[str(wakeup_id)] = attempt
    logger.warning(
        "wakeup %s (session %s, source %s) submit failed (%s) — re-armed in "
        "%.0fs (attempt %d/%d)",
        wakeup_id, session_id, row.get("source"), reason, delay, attempt,
        _RETRY_MAX_ATTEMPTS,
    )
    _arm(replacement, delay)


def _keeps_row(row: Dict[str, Any]) -> bool:
    """A wake that is the only notice of what it tells (a failed hand-off, #1419,
    or a finished generation) keeps its row until its turn is admitted: its
    stable command id makes a second firing a dropped duplicate."""
    source = row.get("source") or ""
    return source == "handoff_failed" or source.startswith(wakeups_db.GENERATION_SOURCE)


def _session_user_stopped(session_id: Optional[str]) -> bool:
    """True while ``session_id`` is under a user Stop with no newer message.

    Read through a helper so an import/registry failure can never turn a wake
    into an exception: a wakeup service that cannot answer the question fires
    the wake, which is the behaviour that predates the latch.
    """
    if not session_id:
        return False
    try:
        from app.core.task_registry import task_registry

        return task_registry.is_user_stopped(session_id)
    except Exception:  # noqa: BLE001 — never let the check break a wake.
        logger.debug("wakeup: stop-latch check failed", exc_info=True)
        return False


async def _stays_stopped(session_id: Optional[str]) -> bool:
    """The latch above, once it has asked whether a person spoke on another install."""
    if not _session_user_stopped(session_id):
        return False
    from app.core.query_session_lifecycle import reconcile_user_stop

    return not await reconcile_user_stop(session_id)


async def _superseded_by_person(wakeup_id: Optional[str]) -> bool:
    """Same fail-open reading as the latch above: no answer leaves the wake to fire."""
    if not wakeup_id:
        return False
    try:
        return await asyncio.to_thread(wakeups_db.superseded_by_person, wakeup_id)
    except Exception:  # noqa: BLE001 — never let the check break a wake.
        logger.warning("wakeup %s: supersession check failed", wakeup_id, exc_info=True)
        return False


async def _fire(row: Dict[str, Any]) -> None:
    """Claim one wakeup (delete its row) and enrol its prompt in the turn queue.

    The claim stays first and stays atomic: it is what stops a rehydrated timer
    and a peer install from both firing. The wake is a ``source="wakeup"`` turn
    submitted through :func:`app.core.turn_manager.submit` rather than a direct
    query-engine call. If the session already has a live turn the new turn
    simply queues behind it and drains at settlement, instead of racing it with
    a second agent loop.

    Failure-safe: the claim is destructive, so every
    way the submit can fail to produce a turn — it raises, or it refuses and
    returns no turn id — re-inserts the row with a backed-off ``fire_at`` and
    re-arms it (:func:`_rearm_after_failed_submit`). A wake that is ultimately
    given up on, or that cannot resolve a profile at all, says so on the
    session (:func:`_announce_dropped_wake`) instead of vanishing into a log
    line while the agent stays parked waiting for it.
    """
    wakeup_id = row.get("id")
    session_id = row.get("session_id")

    # Cancellation is a notice, not execution, so it is also visible on
    # stopped/archived chats. Never send it through the turn queue.
    if row.get("source") == "profile_cancelled":
        if await asyncio.to_thread(wakeups_db.claim_wakeup, wakeup_id):
            _forget_attempts(wakeup_id)
            await announce_removed_agent_once(row, row.get("reason") or "agent profile was removed")
        return

    # STOP SEMANTICS: a session the user stopped stays stopped until
    # they speak again. Stop already DELETES the session's pending wakeup rows,
    # which is the cross-runner half of this; the latch is the local race-closer
    # for a timer that had already fired (or was mid-flight) when Stop landed.
    # Dropped rather than re-armed: the wake's premise — that the session should
    # pick work back up on its own — is exactly what the user just refused.
    if await _stays_stopped(session_id):
        logger.info(
            "wakeup %s (session %s, source %s) dropped — the user stopped this "
            "session and has not messaged it since",
            wakeup_id, session_id, row.get("source"),
        )
        if wakeup_id:
            await asyncio.to_thread(wakeups_db.claim_wakeup, wakeup_id)
            _forget_attempts(wakeup_id)
        return

    # A person's newer message outranks this wake even when its cancel failed
    # (a held row, a lock timeout). Dropped for the same reason as above.
    if await _superseded_by_person(wakeup_id):
        logger.info("wakeup %s (session %s, source %s) dropped: a person's newer message "
                    "superseded it", wakeup_id, session_id, row.get("source"))
        await asyncio.to_thread(wakeups_db.claim_wakeup, wakeup_id)
        _forget_attempts(wakeup_id)
        return

    # An archived chat is read-only until the owner restores it (#1822).
    # Dropped like a stopped session's wake, never re-armed.
    from app.core import archive_guard

    if await archive_guard.is_archived_async(session_id):
        archive_guard.log_dropped(
            session_id, "wakeup", f"wakeup {wakeup_id}, {row.get('source')}",
        )
        if wakeup_id:
            await asyncio.to_thread(wakeups_db.claim_wakeup, wakeup_id)
            _forget_attempts(wakeup_id)
        return

    from app.core import session_handoff, turn_manager

    if _keeps_row(row):
        if not await asyncio.to_thread(session_handoff.notice_owed, row):
            logger.info("wakeup %s (session %s, source %s) is no longer owed", wakeup_id, session_id, row.get("source"))
            await asyncio.to_thread(wakeups_db.claim_wakeup, wakeup_id)
            _forget_attempts(wakeup_id)
            return
        if row.get("source") == "handoff_failed":
            await asyncio.to_thread(session_handoff.wait_released)  # after its move's held messages
        claimed = True
    else:
        held_refusal: Optional[str] = None
        if row.get("source") == HELD_PEER_SOURCE:
            # Held agent messages: decide before the claim deletes them
            # (turn_scheduler.held_delivery_refusal). A check that cannot
            # finish claims nothing; the row stays and its timer tries again,
            # paced by its own count: never a submission attempt, never a drop.
            from app.core import turn_scheduler

            try:
                held_refusal = await turn_scheduler.held_delivery_refusal(session_id)
            except Exception as exc:  # noqa: BLE001 — inconclusive: keep the row
                attempt = _screen_attempts.get(str(wakeup_id), 0) + 1
                _screen_attempts[str(wakeup_id)] = attempt
                delay = min(_RETRY_BASE_SECONDS * (2 ** min(attempt - 1, 8)), _RETRY_MAX_SECONDS)
                logger.warning("wakeup %s (session %s): could not check its held messages (%s) — "
                               "kept, tried again in %.0fs", wakeup_id, session_id, exc, delay)
                _arm(row, delay)
                return
            _screen_attempts.pop(str(wakeup_id), None)  # decided
        claimed = await asyncio.to_thread(wakeups_db.claim_wakeup, wakeup_id)
        if claimed and held_refusal:
            from app.core import turn_scheduler

            _forget_attempts(wakeup_id)
            turn_scheduler.refuse_held_peer_messages(str(session_id), row.get("prompt") or "", held_refusal)
            return
    if not claimed:
        logger.info(
            "wakeup %s (session %s) already claimed/fired — skipping",
            wakeup_id, session_id,
        )
        _screen_attempts.pop(str(wakeup_id), None)
        return

    # Validate before every consumer, including usage-limit resumes and held
    # peer promotions. An explicit missing ID must never fall back to another agent.
    try:
        profile_id = await _resolve_profile_id(row)
    except AgentLookupFailed as exc:
        # The claim deleted the row: put it back for a retry, like a failed submit.
        await _rearm_after_failed_submit(row, f"the wake's agent could not be looked up ({exc})")
        return
    if not profile_id:
        logger.warning(
            "wakeup %s (session %s) has a missing/unresolvable agent %s — dropping the wake",
            wakeup_id, session_id, row.get("profile_id"),
        )
        _forget_attempts(wakeup_id)
        if _keeps_row(row):
            await asyncio.to_thread(wakeups_db.claim_wakeup, wakeup_id)
        await _announce_dropped_wake(
            row, f"agent profile no longer exists or could not be resolved: {row.get('profile_id') or session_id}"
        )
        return

    if row.get("source") == LIMIT_RESUME_SOURCE:
        # A resume after a usage limit reset (#1831): it re-checks the
        # provider's usage, may compact first or continue a Task worker, and
        # re-arms or records its own outcome.
        from app.core import limit_resume

        if wakeup_id:
            _forget_attempts(wakeup_id)
        await limit_resume.fire(row)
        return

    try:
        if row.get("source") == HELD_PEER_SOURCE:
            # Held peer messages run as a context wake (the parked turn's
            # overrides and attribution), not a bare prompt on the profile.
            from app.core import turn_scheduler

            turn_id = await turn_scheduler.promote_held_peer_messages(
                session_id, row.get("prompt") or "", wake_stop_seq=row.get("stop_seq"),
            )
        else:
            # A wake runs as the key that owns the session, never as the owner:
            # any key's agent can arm one (ScheduleWakeup). The row says whether
            # the owner asked for it.
            api_user_id = await asyncio.to_thread(_session_api_user_id, session_id)
            # The wake must run on the scheduling turn's effective model, not the
            # profile default — otherwise it re-primes the prompt cache on the wrong
            # model. Rows without a model keep the default path.
            overrides = await asyncio.to_thread(wakeups_db.run_settings, row)
            turn_id = await turn_manager.submit_async(
                session_id,
                "wakeup",
                prompt=row.get("prompt"),
                profile_id=profile_id,
                project_id=row.get("project_id"),
                overrides=overrides,
                **({"command_id": str(wakeup_id)}
                   if row.get("source") == "handoff_resume" or _keeps_row(row) else {}),
                payload={**(session_handoff.notice_payload(session_id, str(wakeup_id), bool(row.get("owner_asked")))
                            if row.get("source") == "handoff_failed" else {}),
                         "wake_stop_seq": row.get("stop_seq"),
                         **({"api_user_id": api_user_id} if api_user_id else {}),
                         **({OWNER_ASKED_KEY: True} if api_user_id and row.get("owner_asked") else {})},
            )
    except asyncio.CancelledError:
        raise
    except archive_guard.SessionArchived:
        # Archived between the check above and the submit: drop, never re-arm.
        if _keeps_row(row):
            await asyncio.to_thread(wakeups_db.claim_wakeup, wakeup_id)
        if wakeup_id:
            _forget_attempts(wakeup_id)
        return
    except Exception as exc:  # noqa: BLE001 — a raise must not lose the wake.
        logger.warning(
            "wakeup %s (session %s) submit raised", wakeup_id, session_id,
            exc_info=True,
        )
        await _rearm_after_failed_submit(row, f"{type(exc).__name__}: {exc}")
        return
    if not turn_id:
        await _rearm_after_failed_submit(
            row, "the turn manager refused the wake (no turn id returned)"
        )
        return

    if _keeps_row(row):
        await asyncio.to_thread(wakeups_db.claim_wakeup, wakeup_id)  # retired once its turn exists
    if wakeup_id:
        _forget_attempts(wakeup_id)
    logger.info(
        "wakeup fired: id=%s session=%s source=%s -> turn %s",
        wakeup_id, session_id, row.get("source"), turn_id,
    )


def _cancel_timer_task(task: "asyncio.Task") -> None:
    """Cancel a wake timer from whichever thread we happen to be on.

    ``Task.cancel`` is only safe on the task's own loop; ``cancel_session_wakeups``
    is a sync function callable from a worker thread (``turn_manager.submit``
    runs wherever its caller does), so hop back via ``call_soon_threadsafe``
    when the loops differ.
    """
    if task.done():
        return
    try:
        loop = task.get_loop()
    except Exception:  # noqa: BLE001
        task.cancel()
        return
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        task.cancel()
        return
    try:
        loop.call_soon_threadsafe(task.cancel)
    except RuntimeError:  # loop already closed — nothing left to disarm
        pass


def _disarm(wakeup_ids: "list[str]") -> None:
    """Cancel the in-process timers for ``wakeup_ids`` (missing ids are fine)."""
    for wid in wakeup_ids:
        _screen_attempts.pop(str(wid), None)  # its row was taken or cancelled
        task = _timers.pop(wid, None)
        if task is not None:
            _cancel_timer_task(task)


def cancel_session_wakeups(
    session_id: str,
    source: Optional[str] = None,
    *,
    exclude_source: Optional[str] = None,
    asked: Optional[bool] = None,
) -> int:
    """Delete a session's pending wakeups and disarm their local timers.

    Returns the number of rows removed. ``exclude_source`` keeps that
    source's rows when ``source`` is None; ``asked`` as in
    :func:`app.db.wakeups.pop_session_wakeups`. Synchronous on purpose: the callers are
    sync (``turn_manager.submit``, the session-delete path). Use
    :func:`cancel_session_wakeups_async` from async code so the DB hit lands on
    a worker thread.

    Wakes armed by a PEER install are not reachable from here and do not need to
    be: their timer's :func:`app.db.wakeups.claim_wakeup` finds no row and
    no-ops.
    """
    try:
        ids = wakeups_db.pop_session_wakeups(
            session_id, source,
            **({"exclude_source": exclude_source} if exclude_source else {}),
            **({"asked": asked} if asked is not None else {}),
        )
    except Exception:  # noqa: BLE001 — cancelling must never break the caller.
        logger.exception(
            "wakeup cancel failed for session %s (source=%s)", session_id, source
        )
        return 0
    _disarm(ids)
    if ids:
        logger.info(
            "wakeup cancel: dropped %d pending wake(s) for session %s (source=%s)",
            len(ids), session_id, source or "*",
        )
        _publish_presence(session_id)
    return len(ids)


async def cancel_named_wakeups_async(
    session_id: str, wake_ids: "list[str]", handoff_tokens: "list[str]",
) -> int:
    """A Stop's cancel: only what its receipt named (never raises)."""
    try:
        ids = await asyncio.to_thread(
            wakeups_db.pop_named_wakeups, session_id, wake_ids, handoff_tokens,
        )
    except Exception:  # noqa: BLE001
        logger.exception("wakeup cancel failed for session %s (Stop)", session_id)
        return 0
    _disarm(ids)
    if ids:
        logger.info("wakeup cancel: Stop dropped %d pending wake(s) for session %s",
                    len(ids), session_id)
        _publish_presence(session_id)
    return len(ids)


async def cancel_waiting_wake(
    session_id: str, wake_at: float, *, authorize_once: Optional[Callable[[], None]] = None,
) -> bool:
    """Cancel the one wake a resting chat shows (its ``next_wake_at``, as epoch
    seconds) and nothing else: a Stop would also drop its other wakes and the
    notes held for its next turn. False when no armed wake is due then, because
    it fired, was cancelled or was moved.

    A usage-limit resume is cancelled as its own control does it, so the chat's
    log says so; ``authorize_once`` as in :func:`app.core.limit_resume.cancel`.
    """
    armed = await asyncio.to_thread(wakeups_db.armed_wakes, session_id)
    # Exactly the time shown: a repeated cancel must not take a wake due just after.
    wake = next((w for w in armed if wakeups_db.shown_time(w["fire_at"]).timestamp() == wake_at), None)
    if wake is None:
        return False
    if wake["source"] == LIMIT_RESUME_SOURCE:
        from app.core import limit_resume

        return await limit_resume.cancel(session_id, authorize_once=authorize_once, wakeup_id=wake["id"])
    return await cancel_named_wakeups_async(session_id, [wake["id"]], []) > 0


async def cancel_session_wakeups_async(
    session_id: str, source: Optional[str] = None, *, asked: Optional[bool] = None,
) -> int:
    """Async form of :func:`cancel_session_wakeups` (DB hit off the loop)."""
    try:
        ids = await asyncio.to_thread(wakeups_db.pop_session_wakeups, session_id, source,
                                      **({"asked": asked} if asked is not None else {}))
    except Exception:  # noqa: BLE001
        logger.exception(
            "wakeup cancel failed for session %s (source=%s)", session_id, source
        )
        return 0
    _disarm(ids)
    if ids:
        logger.info(
            "wakeup cancel: dropped %d pending wake(s) for session %s (source=%s)",
            len(ids), session_id, source or "*",
        )
        _publish_presence(session_id)
    return len(ids)


async def take_session_wakeups(session_id: str, source: str, split: Any = None) -> List[Dict[str, Any]]:
    """Delete a session's pending wakeups of ``source``, disarm their timers,
    and return the rows. A row a timer already claimed is not returned.
    ``split``: see :func:`app.db.wakeups.take_session_wakeups`."""
    rows = await asyncio.to_thread(wakeups_db.take_session_wakeups, session_id, source, split)
    _disarm([str(row["id"]) for row in rows if row.get("id") and not row.get("left")])
    if rows:
        _publish_presence(session_id)
    return rows


def _arm(row: Dict[str, Any], delay_seconds: float) -> None:
    """Arm an in-process timer that fires ``row`` after ``delay_seconds``.

    A row that never fires (held progress notes) gets no timer.
    """
    global _loop
    if never_fires(row):
        return
    wakeup_id = row.get("id")
    _loop = asyncio.get_running_loop()

    async def _run() -> None:
        try:
            if delay_seconds > 0:
                await asyncio.sleep(delay_seconds)
            try:
                await _fire(row)
            finally:
                # Fired, dropped or put back for a retry: whichever, the
                # chat's state may have changed (a queued turn now speaks
                # for it once the row is gone).
                _publish_presence(row.get("session_id"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — a wake failure must never leak.
            logger.exception(
                "wakeup task failed id=%s session=%s",
                row.get("id"), row.get("session_id"),
            )
            if _keeps_row(row):  # its row is still there: retried, never abandoned
                await _rearm_after_failed_submit(row, f"a read before its submit failed ({exc})")

    task = asyncio.create_task(_run(), name=f"wakeup-{row.get('session_id')}")
    if not wakeup_id:
        # No id to key on (shouldn't happen for a persisted row) — keep a plain
        # strong ref so asyncio's weak bookkeeping cannot collect the timer.
        _anon_timers.add(task)
        task.add_done_callback(_anon_timers.discard)
        return

    previous = _timers.get(wakeup_id)
    if previous is not None and previous is not task:
        _cancel_timer_task(previous)
    _timers[wakeup_id] = task

    def _forget(finished: "asyncio.Task", _id: str = wakeup_id) -> None:
        if _timers.get(_id) is finished:
            _timers.pop(_id, None)

    task.add_done_callback(_forget)


def is_armed(wakeup_id: str) -> bool:
    """Whether this process still owns a live timer for a persisted wake."""
    task = _timers.get(wakeup_id)
    return task is not None and not task.done()


def arm_persisted(row: Dict[str, Any]) -> None:
    """Arm an immutable persisted row once, at its ``fire_at``.

    A repeated handoff receipt must not cancel its timer after that timer has
    claimed (deleted) the row but before it submits the turn. Producers that
    replace a row disarm its old id first. Without a loop, boot rehydrates it.
    """
    previous = _timers.get(row.get("id"))
    if previous is not None and not previous.done():
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    _arm(row, max(0.0, float(row.get("fire_at") or 0.0) - _now_epoch()))
    if not never_fires(row):
        _publish_presence(row.get("session_id"))


def _held_merge_kwargs(
    session_id: str, prompt: str, delay_seconds: Optional[float], *, prepend: bool,
    profile_id: Optional[str], project_id: Optional[str], model: Optional[str],
) -> Dict[str, Any]:
    """``delay_seconds=None`` holds without a timer (:data:`NEVER_FIRE_AT`)."""
    from app.core.turn_scheduler import measured_held

    return dict(
        id=f"wake-{uuid.uuid4().hex}",
        session_id=session_id,
        source=HELD_PEER_SOURCE,
        prompt=prompt,
        fire_at=(NEVER_FIRE_AT if delay_seconds is None
                 else _now_epoch() + max(0.0, float(delay_seconds))),
        prepend=prepend,
        clean=measured_held,
        profile_id=profile_id,
        project_id=project_id,
        reason="peer messages held while parked",
        model=model,
        instance_id=settings.effective_instance_id,
    )


async def hold_peer_messages(
    session_id: str, prompt: str, *, delay_seconds: Optional[float],
    profile_id: Optional[str], project_id: Optional[str], model: Optional[str],
) -> Dict[str, Any]:
    """Add ``prompt`` to the session's held peer messages and return the row.

    The session keeps one :data:`HELD_PEER_SOURCE` row: the messages so far
    plus this one, promoted at the earliest deadline already set, or
    ``delay_seconds`` from now for the first message. The fold is one
    transaction (:func:`wakeups_db.merge_session_wakeup`), so a promotion
    that fires meanwhile is never delivered twice and earlier text is never
    lost. Refused (``{}``) for a session the user stopped.
    """
    if _session_user_stopped(session_id):
        logger.info(
            "held peer message refused for stopped session %s", session_id,
        )
        return {}
    row, replaced = await asyncio.to_thread(
        wakeups_db.merge_session_wakeup,
        **_held_merge_kwargs(
            session_id, prompt, delay_seconds, prepend=False,
            profile_id=profile_id, project_id=project_id, model=model,
        ),
    )
    _disarm(replaced)
    _arm(row, max(0.0, float(row["fire_at"]) - _now_epoch()))
    return row


def hold_merge_kwargs(
    session_id: str, prompt: str, *, profile_id: Optional[str],
    project_id: Optional[str], model: Optional[str],
) -> Dict[str, Any]:
    """:func:`wakeups_db.merge_session_wakeup` arguments for a timerless hold,
    for a caller that writes it inside its own transaction and then calls
    :func:`after_hold_merge`."""
    return _held_merge_kwargs(session_id, prompt, None, prepend=False,
                              profile_id=profile_id, project_id=project_id, model=model)


def after_hold_merge(row: Dict[str, Any], replaced: List[str]) -> None:
    """Timers after a committed :func:`hold_merge_kwargs` merge: the replaced
    rows' are cancelled; a merged legacy deadline is armed again."""
    _disarm(replaced)
    arm_persisted(row)


def restore_held_peer_messages(
    session_id: str, prompt: str, *, delay_seconds: Optional[float],
    profile_id: Optional[str], project_id: Optional[str], model: Optional[str],
) -> Dict[str, Any]:
    """Sync form of :func:`hold_peer_messages` for messages that were held
    before any still in the store, so they go first. No stop check: the
    caller is putting back text it already took."""
    row, replaced = wakeups_db.merge_session_wakeup(
        **_held_merge_kwargs(
            session_id, prompt, delay_seconds, prepend=True,
            profile_id=profile_id, project_id=project_id, model=model,
        ),
    )
    _disarm(replaced)
    arm_persisted(row)
    return row


async def schedule(
    *,
    session_id: str,
    profile_id: Optional[str],
    project_id: Optional[str],
    prompt: str,
    delay_seconds: float,
    reason: Optional[str] = None,
    model: Optional[str] = None,
    source: str = "schedule_wakeup",
    created_at: Any = None,
    stop_seq: Optional[int] = None,
    owner_asked: Optional[bool] = None,
    overrides: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Persist a wakeup and arm its in-process timer. Returns the persisted row.

    Durable-first: the row is written BEFORE the timer is armed, so a crash in the
    window loses nothing (boot rehydrate re-arms it). ``fire_at`` is an absolute
    unix epoch so rehydrate can compute the remaining delay.

    ``model`` is the scheduling turn's effective model, persisted so the wake
    replays it as a query-level override instead of running on the profile
    default. ``owner_asked``, ``overrides``: see :func:`app.db.wakeups.create_wakeup`.

    Scheduling REPLACES: any outstanding wake for the same
    ``(session_id, source)`` is deleted and disarmed first, so a producer that
    re-arms on every turn leaves one pending wake, not a growing pile that all
    come due together. In an API key's chat the owner and the key have one each.
    """
    if source != "schedule_wakeup" and _session_user_stopped(session_id):
        # No SERVER-originated producer arms a wake on a session the user
        # stopped (a usage-limit resume, a hand-off resume). Any outstanding
        # row for the source is
        # still dropped, so this never leaves a stale wake behind.
        # ``schedule_wakeup`` (the model's own tool, which returns the row to a
        # caller that reads its id) is deliberately not refused here: it can
        # only run inside a turn, and :func:`_fire` drops the wake anyway if the
        # stop still stands when it comes due.
        dropped = await cancel_session_wakeups_async(session_id, source)
        logger.info(
            "wakeup schedule refused for stopped session %s (source=%s, "
            "dropped %d outstanding)",
            session_id, source, dropped,
        )
        return {}
    # A postponed claimed wake retains its original boundary, and must not
    # delete a genuinely new wake armed after that boundary.
    replaced = await cancel_session_wakeups_async(
        session_id, source, asked=bool(owner_asked)) if stop_seq is None else []
    if replaced:
        logger.info(
            "wakeup schedule: replaced %d outstanding %s wake(s) for session %s",
            replaced, source, session_id,
        )
    fire_at = _now_epoch() + max(0.0, float(delay_seconds))
    row = await asyncio.to_thread(
        wakeups_db.create_wakeup,
        id=f"wake-{uuid.uuid4().hex}",
        session_id=session_id,
        prompt=prompt,
        fire_at=fire_at,
        profile_id=profile_id,
        project_id=project_id,
        reason=reason,
        model=model,
        source=source,
        instance_id=settings.effective_instance_id,
        created_at=created_at,
        stop_seq=stop_seq,
        owner_asked=owner_asked,
        overrides=overrides,
    )
    _arm(row, max(0.0, float(delay_seconds)))
    _publish_presence(session_id)
    logger.info(
        "wakeup scheduled: id=%s session=%s source=%s fire_in=%.0fs",
        row["id"], session_id, source, max(0.0, float(delay_seconds)),
    )
    return row


async def rehydrate_pending() -> int:
    """Re-arm this install's persisted wakeups on boot. Returns the count.

    Overdue wakes (``fire_at`` in the past — the common restart case) are armed
    with a small staggered delay rather than firing simultaneously.
    """
    try:
        rows = await asyncio.to_thread(
            wakeups_db.get_pending_wakeups, settings.effective_instance_id
        )
    except Exception:  # noqa: BLE001 — rehydrate must never block boot.
        logger.exception("wakeup rehydrate failed to read pending rows")
        return 0

    now = _now_epoch()
    overdue = 0
    retired = [row for row in rows if row.get("source") in RETIRED_SOURCES]
    for row in retired:
        try:
            await asyncio.to_thread(wakeups_db.claim_wakeup, row.get("id"))
        except Exception:  # noqa: BLE001 — a leftover row must never block boot.
            logger.debug("wakeup rehydrate: could not drop retired row %s", row.get("id"),
                         exc_info=True)
    if retired:
        logger.info("wakeup rehydrate: dropped %d wake(s) from retired producers", len(retired))
    rows = [row for row in rows if row.get("source") not in RETIRED_SOURCES]
    for i, row in enumerate(rows):
        try:
            fire_at = float(row.get("fire_at") or 0.0)
        except (TypeError, ValueError):
            fire_at = 0.0
        remaining = fire_at - now
        if remaining <= 0:
            remaining = min(
                _REHYDRATE_STAGGER_SECONDS * overdue, _REHYDRATE_STAGGER_CAP_SECONDS
            )
            overdue += 1
        _arm(row, remaining)
    if rows:
        logger.info(
            "wakeup rehydrate: re-armed %d pending wakeup(s) (%d overdue) for "
            "install %s", len(rows), overdue, settings.effective_instance_id,
        )
    return len(rows)
