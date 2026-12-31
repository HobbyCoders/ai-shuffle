"""Resume a chat or a Task worker by itself once a usage limit resets (#1831).

A provider usage limit (HTTP 429, "You've hit your session limit · resets
11:10pm (America/New_York)") ends the turn: the turn scheduler's failover
policy sees ``api_error_status == 429`` on the settled turn and only posts the
"usage limit reached" notice (``account_failover``). With the setting "Resume
when the limit resets" on (one switch for every provider, :func:`get_settings`),
this module also arranges one resume shortly after the reset. The owner can
instead arm just the last stopped turn with :func:`arm`, without changing that
setting. Reset information is recorded even when the global switch is off:

* **Reset time.** Structured readings first: the Claude windows the CLI
  reported (``usage_limits``: a ``rejected`` window is stored at 0% remaining
  with its ``resets_at``) or the provider's usage snapshot (Codex and Grok
  windows at 100% used, ``provider_usage_snapshots``). Only when none is found
  is the error text parsed: an epoch after ``limit reached|``, or "resets
  11:10pm (America/New_York)" with its time zone (the worker's local zone when
  the text names none). No reset time, no resume: the chat says so.
* **Schedule.** One durable wake-up (``pending_wakeups``, source
  :data:`LIMIT_RESUME_SOURCE`), so it survives a restart the way every wake-up
  does. It fires :data:`GRACE_SECONDS` after the reset, plus a random delay of
  up to :data:`JITTER_SECONDS`, plus :data:`STAGGER_SECONDS` for each other
  chat on this worker already due at about the same time, so several chats do
  not all start together. The row's ``reason`` column carries this module's
  metadata as JSON (provider, windows, limit key, owner of a worker).
* **Once per limit per chat.** The limit is identified by provider and reset
  minute (:func:`limit_key`). Every decision is recorded on the chat's own
  log as a ``system`` row with subtype :data:`SYSTEM_SUBTYPE`, which is both
  what the chat shows ("Paused: usage limit. Resumes at 11:10 pm") and the
  durable record that a limit was already handled.
* **Never for a chat the owner stopped, archived or moved.** Scheduling and
  firing both check the Stop latch, the archive guard and that the session
  still runs on this worker. A message from the owner cancels the wake-up
  (``turn_manager.submit`` drops a session's pending wake-ups on every
  user-authored turn), and so does Cancel (:func:`cancel`).
* **Push back.** Just before firing, the provider's usage is read again; a
  window that blocked the turn and is still exhausted moves the resume to its
  new reset, at most :data:`MAX_PUSHBACKS` times.
* **Compact first.** With "Compact before resuming" on (the default) a
  session whose leg can compact (:data:`COMPACTING_LEGS`) gets a real
  ``/compact`` turn queued ahead of the continuation, so the continuation
  re-reads a small context instead of the whole conversation. Both turns are
  one atomic admission (the Compact-first pair), idempotent on the wake's id.
* **One try, and nothing before the reset.** The resume's own turns are
  marked (:data:`PAYLOAD_KEY`); one that hits a limit again schedules no
  further resume. Until the reset the chat's automatic turns (wakes, peer
  messages, automations) stay queued (:func:`hold_until`, read by
  ``turn_scheduler``); the owner's own messages and the marked resume run.
* **Task workers.** A background worker stopped by the limit keeps its row in
  the parent's running tasks (marked paused) and its parent is not woken. The
  resume continues the worker through the same path a SendMessage to a
  finished worker uses (``turn_scheduler.on_agent_message`` with
  ``reply_to``), so the parent hears once, with the worker's report, that it
  was paused and resumed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
import weakref
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from app.core import api_user_scope

logger = logging.getLogger(__name__)

#: ``pending_wakeups.source`` of a scheduled limit resume.
LIMIT_RESUME_SOURCE = "limit_resume"
#: ``system`` row subtype recorded on the chat's log.
SYSTEM_SUBTYPE = "limit_resume"
#: ``system_settings`` key of the two switches, which apply to every provider.
SETTING_KEY = "limit_resume"
#: Key prefix of the per-provider switches they replaced (read once, by
#: :func:`_migrate_settings`, then deleted).
LEGACY_SETTING_PREFIX = "limit_resume:"
#: The provider key of Claude Code (the delegated leg, which has no
#: ``model_providers`` row).
CLAUDE_KEY = "claude"

DEFAULTS: Dict[str, bool] = {
    "resume_on_reset": False,
    "compact_before_resume": True,
}

#: Wait this long after the reset before resuming.
GRACE_SECONDS = 60.0
#: Plus a random delay of up to this many seconds.
JITTER_SECONDS = 60.0
#: Plus this much per other chat already due near the same time.
STAGGER_SECONDS = 60.0
#: Resumes due within this many seconds of each other share a stagger cluster.
STAGGER_WINDOW_SECONDS = 15 * 60.0
#: How many times a resume is moved because the limit was still in force.
MAX_PUSHBACKS = 3
#: A structured window counts only when the provider reported it this recently
#: before the stop (an old exhausted bucket of another model says nothing about
#: this stop).
RECENT_WINDOW_SECONDS = 30 * 60.0
#: A reset further away than this is not believed.
MAX_RESET_AHEAD_SECONDS = 8 * 24 * 3600.0

#: Legs that carry out a ``/compact`` turn: Claude Code itself, and the native
#: legs through the engine's own compaction (``NativeLoop`` manual compaction).
COMPACTING_LEGS = frozenset({"delegated", "anthropic", "openai_responses", "openrouter", "gemini"})

#: The continuation turn. Labelled, so it never reads as the owner's words.
RESUME_PROMPT = (
    "[auto-resume] Your previous turn was stopped by the provider's usage "
    "limit, which has now reset. Continue the task you were working on, "
    "picking up exactly where you left off. If everything was already "
    "complete, stop after a brief acknowledgement; do not invent new work."
)
COMPACT_PROMPT = "/compact"

#: ``command_id`` prefix of a resume turn; the rest is its wake's id. The
#: idempotency key of the compact-then-resume admission.
RESUME_COMMAND_PREFIX = "limit-resume-"
#: The sender a resumed worker sees, and the message it gets.
RESUME_SENDER = "AI Shuffle"
WORKER_RESUME_TEXT = (
    "Your previous turn was stopped by the provider's usage limit, which has "
    "now reset. Continue your task where you left off and finish with your "
    "report."
)
#: The note a resumed worker's report carries to its parent.
WORKER_REPORT_NOTE = (
    "This worker was paused by a usage limit and resumed by itself after the "
    "limit reset."
)
#: Turn payload key marking a worker continuation this module started.
PAYLOAD_KEY = "limit_resumed"
#: The registry summary of a paused worker.
PAUSED_SUMMARY = "Paused: usage limit"

_STATUS_SCHEDULED = "scheduled"
_STATUS_DEFERRED = "deferred"
_STATUS_RESUMED = "resumed"
_STATUS_CANCELLED = "cancelled"
_STATUS_DROPPED = "dropped"
_STATUS_NO_RESET = "no_reset"
#: Statuses that mean this limit was handled for the chat.
_HANDLED = frozenset({_STATUS_SCHEDULED, _STATUS_DEFERRED, _STATUS_RESUMED,
                      _STATUS_CANCELLED, _STATUS_NO_RESET})

_rng = random.Random()
# Only the execution owner schedules/fires. Serialize its HTTP arm/cancel and
# settlement paths; the durable log and claimed wake protect restarts/reloads.
_locks: weakref.WeakValueDictionary = weakref.WeakValueDictionary()


def _lock(session_id: str) -> asyncio.Lock:
    lock = _locks.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _locks[session_id] = lock
    return lock


# ─── Settings ───────────────────────────────────────────────────────────────


def _parse_setting(raw: Optional[str]) -> Dict[str, bool]:
    out = dict(DEFAULTS)
    if not raw:
        return out
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return out
    if isinstance(data, dict):
        for name in DEFAULTS:
            if isinstance(data.get(name), bool):
                out[name] = data[name]
    return out


def _legacy_settings() -> Dict[str, Optional[str]]:
    """The per-provider rows (``limit_resume:<provider>``) still stored."""
    from app.db.base import get_db

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT key, value FROM system_settings WHERE key LIKE %s",
            (LEGACY_SETTING_PREFIX + "%",),
        )
        rows = cursor.fetchall()
    return {row["key"]: row["value"] for row in rows}


def _migrate_settings() -> Dict[str, bool]:
    """Fold the per-provider switches into the global ones, once.

    A switch starts on when it was on for any provider, counting a provider
    with no stored row at its default (so "Compact before resuming" stays on
    unless every provider had turned it off). The global row is written and
    the per-provider rows are deleted, so they are never read again.
    """
    from app.db import database

    legacy = _legacy_settings()
    if not legacy:
        return dict(DEFAULTS)
    stored = {key[len(LEGACY_SETTING_PREFIX):]: _parse_setting(raw) for key, raw in legacy.items()}
    every = [stored.get(key, dict(DEFAULTS)) for key in provider_keys()]
    every += [value for key, value in stored.items() if key not in provider_keys()]
    merged = {name: any(s[name] for s in every) for name in DEFAULTS}
    database.set_system_setting(SETTING_KEY, json.dumps(merged, sort_keys=True))
    for key in legacy:
        database.delete_system_setting(key)
    logger.info("limit_resume: per-provider switches folded into the global ones: %s", merged)
    return merged


def get_settings() -> Dict[str, bool]:
    """The two switches, which apply to every provider. Sync (DB).

    Defaults when never set. The first read after an upgrade folds the old
    per-provider rows in (:func:`_migrate_settings`).
    """
    from app.db import database

    raw = database.get_system_setting_cached(SETTING_KEY)
    if raw is None:
        try:
            return _migrate_settings()
        except Exception:  # noqa: BLE001 — a failed migration serves the defaults
            logger.warning("limit_resume: settings migration failed", exc_info=True)
            return dict(DEFAULTS)
    return _parse_setting(raw)


def provider_keys() -> List[str]:
    """Every provider key: Claude and each provider row."""
    from app.db import database

    keys = [CLAUDE_KEY]
    try:
        keys += [str(row.get("id")) for row in database.get_all_model_providers() if row.get("id")]
    except Exception:  # noqa: BLE001 — a listing failure still serves Claude
        logger.debug("limit_resume: provider listing failed", exc_info=True)
    return keys


def all_settings() -> Dict[str, Any]:
    """The settings payload: the two switches and their defaults."""
    return {**get_settings(), "defaults": dict(DEFAULTS)}


def update_settings(**changes: Optional[bool]) -> Dict[str, bool]:
    """Change the switches. ``None`` leaves a switch alone.

    Raises ``ValueError`` for an empty change or a value that is not a bool.
    Stored as one shared ``system_settings`` row, so it reaches the owner's
    other workers like the loop guard's settings.
    """
    current = get_settings()
    touched = False
    for name in DEFAULTS:
        value = changes.get(name)
        if value is None:
            continue
        if not isinstance(value, bool):
            raise ValueError(f"{name} must be true or false")
        current[name] = value
        touched = True
    if not touched:
        raise ValueError("Nothing to change: send resume_on_reset or compact_before_resume")
    from app.db import database

    database.set_system_setting(SETTING_KEY, json.dumps(current, sort_keys=True))
    return current


# ─── Which provider a session runs on ───────────────────────────────────────


def session_leg(session: Any) -> Optional[str]:
    """The leg ``session`` runs on (``delegated``, ``anthropic``...), or None."""
    if not session:
        return None
    try:
        from app.api.command_context import command_provider_kind

        return command_provider_kind(None, session, None, None, None)
    except Exception:  # noqa: BLE001 — unknown leg: no resume
        logger.debug("limit_resume: leg lookup failed for %s", session.get("id"), exc_info=True)
        return None


def session_provider_key(session: Any, leg: Optional[str]) -> Optional[str]:
    """The provider key whose setting governs ``session``.

    Claude Code (the delegated leg) is :data:`CLAUDE_KEY`; any other leg is the
    session's bound provider row, read from the session or its ``prov:`` model.
    """
    if not session or not leg or leg in ("voice", "unavailable"):
        return None
    if leg == "delegated":
        return CLAUDE_KEY
    provider_id = session.get("provider_id")
    if not provider_id:
        try:
            from app.core.query_options import decode_provider_model

            decoded = decode_provider_model(session.get("model"))
        except Exception:  # noqa: BLE001
            decoded = None
        if decoded:
            provider_id = decoded[0]
    return provider_id or None


# ─── Reset time ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ResetInfo:
    """When a limit resets, and how that was learned."""

    at: float
    source: str  # "structured" | "text" | "retry_after"
    windows: Tuple[str, ...] = field(default_factory=tuple)
    tz: Optional[str] = None


_EPOCH_RE = re.compile(r"limit\s+reached\s*\|\s*(\d{10,13})", re.IGNORECASE)
_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
_RESETS_RE = re.compile(
    r"\bresets?\s+(?:at\s+)?"
    r"(?:(?P<mon>jan|feb|mar|apr|may|jun|jul|aug|sept?|oct|nov|dec)[a-z]*\.?\s+"
    r"(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s+(?:at\s+)?)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>[ap]\.?\s?m\b\.?)?"
    r"(?:\s*\((?P<tz>[A-Za-z][A-Za-z0-9_+\-]*(?:/[A-Za-z0-9_+\-]+)*)\))?",
    re.IGNORECASE,
)


def _zone(name: Optional[str]) -> Optional[tzinfo]:
    if not name:
        return None
    if name.upper() in ("UTC", "GMT", "Z"):
        return timezone.utc
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 — an unknown zone name: fall back
        return None


def _local_zone() -> tzinfo:
    return datetime.now().astimezone().tzinfo or timezone.utc


def reset_from_text(text: Optional[str], *, now: Optional[float] = None) -> Optional[ResetInfo]:
    """The reset time a limit message states, or None.

    Understands ``Claude AI usage limit reached|<epoch>`` and Claude Code's
    "resets 11:10pm (America/New_York)" / "resets Oct 6, 3pm (Europe/Berlin)".
    A time without a date is the next such time after ``now``. With no zone in
    the text the worker's local zone is used.
    """
    if not text:
        return None
    current = time.time() if now is None else now
    match = _EPOCH_RE.search(text)
    if match:
        stamp = float(match.group(1))
        stamp = stamp / 1000.0 if stamp >= 1e12 else stamp
        return _believable(ResetInfo(at=stamp, source="text"), current)
    for match in _RESETS_RE.finditer(text):
        info = _clock_reset(match, current)
        if info is not None:
            return info
    return None


def _clock_reset(match: "re.Match[str]", now: float) -> Optional[ResetInfo]:
    hour = int(match.group("hour"))
    minute = int(match.group("minute") or 0)
    ampm = (match.group("ampm") or "").lower().replace(".", "").replace(" ", "")
    if not ampm and match.group("minute") is None:
        return None  # "resets 3" is not a time
    if ampm:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if ampm.startswith("p") else 0)
    elif hour > 23:
        return None
    if minute > 59:
        return None
    tz_name = match.group("tz")
    zone = _zone(tz_name) or _local_zone()
    here = datetime.fromtimestamp(now, zone)
    try:
        if match.group("mon"):
            month = _MONTHS[match.group("mon")[:3].lower()]
            day = int(match.group("day"))
            when = here.replace(month=month, day=day, hour=hour, minute=minute,
                                second=0, microsecond=0)
            if when < here - timedelta(days=1):
                when = when.replace(year=when.year + 1)
        else:
            when = here.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if when <= here:
                when = when + timedelta(days=1)
    except ValueError:
        return None
    return _believable(
        ResetInfo(at=when.timestamp(), source="text", tz=tz_name if _zone(tz_name) else None),
        now,
    )


def _believable(info: ResetInfo, now: float) -> Optional[ResetInfo]:
    if info.at <= now - 60 or info.at - now > MAX_RESET_AHEAD_SECONDS:
        return None
    return info


def _claude_windows() -> List[Dict[str, Any]]:
    from app.core.usage_limits import roll_over_windows, usage_limits_monitor

    return roll_over_windows(list(usage_limits_monitor._windows))


def _provider_windows(provider_id: str) -> List[Dict[str, Any]]:
    from app.db import database

    for row in database.get_all_provider_usage_snapshots():
        if row.get("provider_id") == provider_id:
            return [w for w in row.get("windows") or [] if isinstance(w, dict)]
    return []


def _exhausted(provider_key: str, window: Dict[str, Any]) -> bool:
    util = window.get("utilization")
    if isinstance(util, bool) or not isinstance(util, (int, float)):
        return False
    # Claude's windows carry REMAINING percent; provider snapshots carry USED.
    return util <= 0.0 if provider_key == CLAUDE_KEY else util >= 100.0


def _blocking_windows(
    provider_key: str,
    *,
    now: float,
    only: Optional[Iterable[str]] = None,
    recent_since: Optional[float] = None,
) -> List[Tuple[str, float]]:
    """``(type, reset epoch)`` for each exhausted window with a future reset."""
    from app.core.usage_limits import reset_epoch_seconds

    try:
        windows = _claude_windows() if provider_key == CLAUDE_KEY else _provider_windows(provider_key)
    except Exception:  # noqa: BLE001 — no reading is "unknown", never a guess
        logger.debug("limit_resume: usage read failed for %s", provider_key, exc_info=True)
        return []
    wanted = set(only) if only is not None else None
    out: List[Tuple[str, float]] = []
    for window in windows:
        kind = window.get("type")
        if not isinstance(kind, str) or (wanted is not None and kind not in wanted):
            continue
        if not _exhausted(provider_key, window):
            continue
        reset = reset_epoch_seconds(window.get("resets_at"))
        if reset is None or reset <= now:
            continue
        if recent_since is not None:
            observed = window.get("observed_at")
            # Claude windows record when they were reported (epoch ms);
            # provider snapshots are re-read on every poll and carry none.
            if isinstance(observed, (int, float)) and observed / 1000.0 < recent_since:
                continue
        out.append((kind, reset))
    return out


def structured_reset(provider_key: Optional[str], *, now: Optional[float] = None) -> Optional[ResetInfo]:
    """The reset of the windows the provider reports exhausted right now.

    The latest reset wins: every window still exhausted blocks the resume.
    Sync (reads the usage snapshot).
    """
    if not provider_key:
        return None
    current = time.time() if now is None else now
    blocking = _blocking_windows(
        provider_key, now=current, recent_since=current - RECENT_WINDOW_SECONDS,
    )
    if not blocking:
        return None
    at = max(reset for _, reset in blocking)
    return _believable(
        ResetInfo(at=at, source="structured", windows=tuple(sorted({k for k, _ in blocking}))),
        current,
    )


def find_reset(
    provider_key: Optional[str],
    error_text: Optional[str],
    *,
    retry_at: Optional[float] = None,
    now: Optional[float] = None,
) -> Optional[ResetInfo]:
    """When the limit resets: the structured reset time first, the error text
    only as the fallback, and never before ``retry_at``.

    ``retry_at`` is the typed deadline of a refusal whose Retry-After the client
    did not wait out (:func:`retry_deadline`). It is a minimum, not a fallback:
    when another estimate is earlier the reset moves to ``retry_at`` (keeping
    that estimate's windows), so neither the banner nor the resume or the hold
    on automatic turns sends again while the provider still refuses.
    """
    current = time.time() if now is None else now
    estimate = structured_reset(provider_key, now=current) or reset_from_text(error_text, now=current)
    if retry_at is None:
        return estimate
    trusted = _believable(ResetInfo(at=float(retry_at), source="retry_after"), current)
    if trusted is None:
        return estimate
    if estimate is None:
        return trusted
    if trusted.at > estimate.at:
        return replace(estimate, at=trusted.at)
    return estimate


def retry_deadline(terminal: Optional[Dict[str, Any]]) -> Optional[float]:
    """The typed ``retry_at`` a settled turn's terminal payload carries, or None.

    Only the typed field counts: provider text never sets a deadline.
    """
    from app.core.provider.events import retry_fields

    return retry_fields(terminal or {}).get("retry_at")


def still_blocked_until(
    provider_key: Optional[str], windows: Iterable[str], *, now: Optional[float] = None,
) -> Optional[float]:
    """When the windows that stopped the turn reset, if they are still exhausted.

    Only the windows named at the stop are read, so an unrelated bucket cannot
    hold the resume. None when nothing structured says the limit is in force.
    """
    names = [w for w in windows or () if isinstance(w, str)]
    if not provider_key or not names:
        return None
    current = time.time() if now is None else now
    blocking = _blocking_windows(provider_key, now=current, only=names)
    return max((reset for _, reset in blocking), default=None)


def limit_key(provider_key: str, reset_at: float) -> str:
    """One limit: a provider and the minute it resets."""
    return f"{provider_key}:{int(reset_at // 60)}"


def plan_fire_at(
    reset_at: float, *, now: float, taken: Iterable[float], rng: Optional[random.Random] = None,
) -> float:
    """When to resume: after the reset, staggered behind other resumes due then.

    ``taken`` are the fire times of the resumes already scheduled on this
    worker. Each one within :data:`STAGGER_WINDOW_SECONDS` of this resume's
    base time pushes it back by :data:`STAGGER_SECONDS`; a random delay of up
    to :data:`JITTER_SECONDS` keeps two workers apart as well.
    """
    base = max(reset_at, now) + GRACE_SECONDS
    slot = sum(1 for at in taken if abs(float(at) - base) < STAGGER_WINDOW_SECONDS)
    return base + slot * STAGGER_SECONDS + (rng or _rng).uniform(0.0, JITTER_SECONDS)


# ─── Durable bits ───────────────────────────────────────────────────────────


def meta_of(row: Dict[str, Any]) -> Dict[str, Any]:
    """The metadata a limit-resume wake-up row carries in ``reason``."""
    try:
        meta = json.loads(row.get("reason") or "{}")
    except (TypeError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def _taken_fire_times(exclude_session: Optional[str]) -> List[float]:
    from app.core.config import settings
    from app.db import wakeups as wakeups_db

    out = []
    for row in wakeups_db.get_pending_wakeups(settings.effective_instance_id):
        if row.get("source") != LIMIT_RESUME_SOURCE or row.get("session_id") == exclude_session:
            continue
        try:
            out.append(float(row.get("fire_at") or 0.0))
        except (TypeError, ValueError):
            continue
    return out


def paused_workers_of(owner_session_id: str) -> List[str]:
    """Worker session ids this session waits on that are paused by a limit.

    The park watchdog leaves such a parent alone: its worker is not lost, it
    resumes at a known time. Sync (DB).
    """
    from app.core.config import settings
    from app.db import wakeups as wakeups_db

    out = []
    for row in wakeups_db.get_pending_wakeups(settings.effective_instance_id):
        if row.get("source") == LIMIT_RESUME_SOURCE and meta_of(row).get("owner") == owner_session_id:
            out.append(row.get("session_id"))
    return [s for s in out if s]


def handled_limit_keys(session_id: str) -> set:
    """Limit keys already handled for this chat, from its own log. Sync (DB)."""
    from app.db import session_event_store
    from app.db.base import get_db, parse_jsonb

    keys = set()
    with get_db() as conn:
        rows = session_event_store.read(conn.cursor(), session_id, ("payload",), types=("system.note",),
                                        limit=500, newest_first=True)
    for row in rows:
        payload = parse_jsonb(row["payload"])
        if not isinstance(payload, dict) or payload.get("subtype") != SYSTEM_SUBTYPE:
            continue
        data = payload.get("data") or {}
        if isinstance(data, dict) and data.get("status") in _HANDLED and data.get("limit_key"):
            keys.add(data["limit_key"])
    return keys


_CONTENT = {
    _STATUS_SCHEDULED: "Paused: usage limit. Resumes by itself after the reset.",
    _STATUS_DEFERRED: "Paused: usage limit, still in force. Resume moved to the next reset.",
    _STATUS_RESUMED: "Resumed after the usage limit reset.",
    _STATUS_CANCELLED: "Automatic resume cancelled.",
    _STATUS_DROPPED: "Automatic resume dropped.",
    _STATUS_NO_RESET: "Stopped by a usage limit with no reset time, so it will not resume by itself.",
    "available": "Stopped by a usage limit. Resume once at reset is available.",
}


async def _record(session_id: str, status: str, data: Dict[str, Any]) -> None:
    """Record one ``limit_resume`` row on a chat's log. Never raises."""
    content = data.pop("content", None) or _CONTENT.get(status, "")
    data = {"armed": status in (_STATUS_SCHEDULED, _STATUS_DEFERRED), "resume_at": None, **data}
    try:
        from app.core.turn_recorder import record_drained_event

        await record_drained_event(session_id, {
            "type": "system", "subtype": SYSTEM_SUBTYPE,
            "data": {**data, "status": status, "content": content},
        })
    except Exception:  # noqa: BLE001 — the row is a report
        logger.warning("limit_resume: could not record %s row for %s", status, session_id,
                       exc_info=True)


# ─── Guards ─────────────────────────────────────────────────────────────────


def _user_stopped(session_id: Optional[str]) -> bool:
    if not session_id:
        return False
    from app.core.task_registry import task_registry

    return task_registry.is_user_stopped(session_id)


def is_local(session: Any) -> bool:
    """Whether ``session`` still runs on this worker (it was not moved)."""
    if not session:
        return False
    from app.core.config import settings

    if session.get("instance_id") not in (None, "", settings.effective_instance_id):
        return False
    owner = session.get("owner_device_id")
    if owner:
        try:
            from app.network.runners import self_device_id

            return owner == self_device_id()
        except Exception:  # noqa: BLE001 — off a network there is no other owner
            return True
    return True


async def _refused(session_id: str, session: Any) -> Optional[str]:
    """Why ``session_id`` must not be resumed now, or None."""
    from app.core import archive_guard

    if session is None:
        return "deleted"
    if _user_stopped(session_id):
        return "stopped"
    if await archive_guard.is_archived_async(session_id):
        return "archived"
    if not is_local(session):
        return "moved"
    return None


# ─── Scheduling ─────────────────────────────────────────────────────────────


def _errors_text(terminal: Dict[str, Any]) -> str:
    errors = terminal.get("errors")
    if isinstance(errors, list):
        return " ".join(str(e) for e in errors)
    return str(errors or terminal.get("message") or "")


async def on_limit_stop(
    session_id: str,
    turn: Dict[str, Any],
    terminal: Dict[str, Any],
    *,
    worker_owner: Optional[str] = None,
    now: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """A turn of ``session_id`` was stopped by a usage limit: schedule its resume.

    ``turn`` is the settled turn row, ``terminal`` its ``turn.completed``
    payload. ``worker_owner`` is the session waiting on a background Task
    worker (the worker path in ``provider_agent``); a worker session reached
    without one is left to that path. Returns the scheduled resume
    (``{"fire_at", "reset_at", "limit_key", ...}``) or None. Never raises.
    """
    try:
        async with _lock(session_id):
            return await _on_limit_stop(session_id, turn, terminal, worker_owner, now)
    except Exception:  # noqa: BLE001 — a resume must never break settlement
        logger.warning("limit_resume: scheduling failed for %s", session_id, exc_info=True)
        return None


async def _on_limit_stop(
    session_id: str,
    turn: Dict[str, Any],
    terminal: Dict[str, Any],
    worker_owner: Optional[str],
    now: Optional[float],
    *,
    once: bool = False,
) -> Optional[Dict[str, Any]]:
    from app.core import turn_scheduler, wakeup_service
    from app.db import database
    from app.db.async_database import run_sync

    session: Any = await run_sync(database.get_session, session_id)
    if session and session.get("parent_session_id") and not worker_owner:
        return None  # a Task worker: provider_agent decides for it
    if ((turn or {}).get("payload") or {}).get(PAYLOAD_KEY):
        # The resume itself hit a limit: it had its one try. Nothing more is
        # scheduled, so a limit never turns into a loop of resumes.
        for sid in [session_id] + ([worker_owner] if worker_owner else []):
            await _record(sid, _STATUS_NO_RESET, {
                "content": "Stopped by the usage limit again after resuming, so it "
                           "will not resume by itself.",
                **({"task_id": session_id} if sid != session_id else {}),
            })
        logger.info("limit_resume: %s hit a limit again after its resume — not again",
                    session_id)
        return None
    refused = await _refused(session_id, session)
    if refused is None and worker_owner:
        owner_row = await run_sync(database.get_session, worker_owner)
        refused = await _refused(worker_owner, owner_row)
    if refused is not None:
        logger.info("limit_resume: not resuming %s (%s)", session_id, refused)
        return None
    leg = await run_sync(session_leg, session)
    provider_key = session_provider_key(session, leg)
    if not provider_key:
        return None
    switches = await run_sync(get_settings)
    if not switches["resume_on_reset"] and (worker_owner or session.get("parent_session_id")):
        # Workers cannot opt in themselves. With global resume off, leave their
        # ordinary failure/report path alone instead of advertising an arm.
        return None
    current = (_epoch(turn.get("ended_at")) or time.time()) if now is None else now
    reset = await run_sync(lambda: find_reset(
        provider_key, _errors_text(terminal), retry_at=retry_deadline(terminal), now=current))
    note_sessions = [session_id] + ([worker_owner] if worker_owner else [])
    if reset is None:
        for sid in note_sessions:
            await _record(sid, _STATUS_NO_RESET, {
                "provider": provider_key, "turn_id": turn.get("id"),
                "reset_at": None, "reset_known": False, "armed": False, "resume_at": None,
                **({"task_id": session_id} if sid != session_id else {}),
            })
        logger.info("limit_resume: %s stopped by a limit with no reset time", session_id)
        return None

    key = limit_key(provider_key, reset.at)
    if not once and not switches["resume_on_reset"]:
        await _record(session_id, "available", {
            "provider": provider_key, "turn_id": turn.get("id"), "reset_at": reset.at,
            "reset_known": True, "armed": False, "resume_at": None, "limit_key": key,
        })
        return None
    if key in await run_sync(handled_limit_keys, session_id):
        logger.info("limit_resume: %s already handled limit %s — not again", session_id, key)
        return None

    taken = await run_sync(_taken_fire_times, session_id)
    fire_at = plan_fire_at(reset.at, now=time.time() if once else current, taken=taken)
    compact = bool(switches["compact_before_resume"]) and leg in COMPACTING_LEGS
    meta = {
        "provider": provider_key,
        "leg": leg,
        "reset_at": reset.at,
        "windows": list(reset.windows),
        "reset_source": reset.source,
        "tz": reset.tz,
        "limit_key": key,
        "compact": compact and not worker_owner,
        "owner": worker_owner,
        "pushbacks": 0,
        "turn_id": turn.get("id"),
        **({"once": True, "fence": await run_sync(_once_fence, session_id)} if once else {}),
    }
    row = await wakeup_service.schedule(
        session_id=session_id,
        profile_id=turn.get("profile_id") or session.get("profile_id"),
        project_id=turn.get("project_id") or session.get("project_id"),
        prompt=RESUME_PROMPT,
        delay_seconds=max(0.0, fire_at - time.time()),
        reason=json.dumps(meta, sort_keys=True),
        model=(turn.get("overrides") or {}).get("model"),
        source=LIMIT_RESUME_SOURCE,
        # Kept on the timer: the turn itself does not move with the chat.
        owner_asked=bool(api_user_scope.follow_up(turn)),
        overrides=(await run_sync(turn_scheduler.follow_up_run, session, False, turn)).get("overrides"),
    )
    if not row:
        return None
    data = {
        "provider": provider_key, "resume_at": float(row.get("fire_at") or fire_at),
        "reset_at": reset.at, "limit_key": key, "compact": meta["compact"],
        "turn_id": turn.get("id"), "reset_known": True, "armed": True, "once": once,
    }
    await _record(session_id, _STATUS_SCHEDULED, dict(data))
    if worker_owner:
        await _record(worker_owner, _STATUS_SCHEDULED, {**data, "task_id": session_id})
    logger.info(
        "limit_resume: %s paused by %s limit (reset %s from %s) — resumes in %.0fs",
        session_id, provider_key, int(reset.at), reset.source, max(0.0, fire_at - current),
    )
    return {**data, "fire_at": data["resume_at"], "wakeup_id": row.get("id")}


# ─── Owner opt-in for the last stopped turn ─────────────────────────────────


def _last_decision(session_id: str) -> Dict[str, Any]:
    from app.db import session_event_store
    from app.db.base import get_db, parse_jsonb

    with get_db() as conn:
        for row in session_event_store.read(conn.cursor(), session_id, ("payload",), types=("system.note",),
                                            limit=500, newest_first=True):
            payload = parse_jsonb(row["payload"])
            if isinstance(payload, dict) and payload.get("subtype") == SYSTEM_SUBTYPE:
                data = payload.get("data") or {}
                if (data.get("limit_key") and not data.get("task_id")
                        and data.get("status") in _HANDLED | {_STATUS_DROPPED}):
                    return data
    return {}


def _once_fence(session_id: str) -> Dict[str, Any]:
    """Durable membership/ownership revision: settle/unsettle is not a reload.

    A snooze, re-snooze or wake does not advance it (``session_active.project``).
    """
    from app.db import database
    from app.db.base import get_db

    session = database.get_session(session_id) or {}
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT local_revision, local_revision_epoch FROM network_session_active "
                    "WHERE session_id=%s", (session_id,))
        membership = cur.fetchone()
    return {"instance_id": session.get("instance_id"),
            "owner_device_id": session.get("owner_device_id"),
            "last_user_message_seq": session.get("last_user_message_seq"),
            "last_user_message_epoch": session.get("last_user_message_epoch"),
            "membership": dict(membership) if membership else None}


def _same_fence(stored: Dict[str, Any], current: Dict[str, Any]) -> bool:
    """Revision 0 is a row no fenced write advanced yet (a first snooze can
    create it): the same as no row, so a snooze never reads as a change."""
    def norm(fence):
        membership = fence.get("membership")
        return {**fence, "membership": membership if membership and membership.get("local_revision") else None}
    return norm(stored) == norm(current)


async def _once_refused(session_id: str, session: Any, meta: Dict[str, Any]) -> Optional[str]:
    from app.core import session_handoff
    from app.db.async_database import run_sync

    reason = await _refused(session_id, session)
    if reason:
        return reason
    from app.core.session_snooze import runs_work
    # A snooze defers the chat; an armed resume still fires (without waking it).
    if session.get("is_active") is not None and not runs_work(session):
        return "settled"
    if session_handoff.pending_for(session_id):
        return "handoff"
    last = await run_sync(_last_settled_turn, session_id)
    if not last or last["id"] != meta.get("turn_id"):
        return "newer_turn"
    if "fence" in meta and not _same_fence(meta["fence"], await run_sync(_once_fence, session_id)):
        return "session_changed"
    if meta.get("once"):
        decision = await run_sync(_last_decision, session_id)
        if (decision.get("limit_key") == meta.get("limit_key")
                and decision.get("status") in (_STATUS_CANCELLED, _STATUS_DROPPED, _STATUS_RESUMED)):
            return decision["status"]
    return None


async def state(session_id: str) -> Dict[str, Any]:
    """Reloadable state, including the last limit stop even with auto-resume off."""
    from app.core import account_failover
    from app.core.turn_scheduler import _turn_limit_payload
    from app.db import database, turns
    from app.db.async_database import run_sync

    session = await run_sync(database.get_session, session_id)
    current = await run_sync(pending, session_id)
    if current and current.get("once") and await _once_refused(session_id, session, current):
        current = None
    last = await run_sync(_last_settled_turn, session_id)
    stopped = None
    if last:
        terminal = await run_sync(_turn_limit_payload, session_id, last["id"])
        if account_failover.is_usage_limit_error(terminal):
            turn = await run_sync(turns.get_turn, last["id"])
            provider = await run_sync(lambda: session_provider_key(session, session_leg(session)))
            reset = await run_sync(lambda: find_reset(
                provider, _errors_text(terminal), retry_at=retry_deadline(terminal),
                now=_epoch(last.get("ended_at")) or time.time()))
            reason = await _once_refused(session_id, session, {"turn_id": last["id"]})
            if not reason and await run_sync(turns.session_has_unsettled_turns, session_id):
                reason = "busy"
            if not reason and session.get("parent_session_id"):
                reason = "task_worker"
            if not reason and not provider:
                reason = "unsupported_provider"
            if not reason and ((turn or {}).get("payload") or {}).get(PAYLOAD_KEY):
                reason = "already_resumed"
            if not reason and reset is None:
                reason = "reset_unknown"
            if not reason and limit_key(provider, reset.at) in await run_sync(handled_limit_keys, session_id):
                reason = "already_handled"
            stopped = {"turn_id": last["id"], "provider": provider,
                       "reset_at": reset.at if reset else None, "reset_known": reset is not None,
                       "can_arm": reason is None and current is None, "reason": reason}
    return {"session_id": session_id, "pending": current,
            "workers": await run_sync(paused_workers_of, session_id),
            "limit_stopped": stopped, "armed": current is not None,
            "resume_at": current["fire_at"] if current else None}


async def arm(session_id: str, turn_id: str) -> Dict[str, Any]:
    """Opt in once without changing settings. A stale UI cannot arm a newer stop."""
    from app.core.turn_scheduler import _turn_limit_payload
    from app.db import turns
    from app.db.async_database import run_sync

    async with _lock(session_id):
        snapshot = await state(session_id)
        stopped = snapshot["limit_stopped"]
        if not stopped or stopped["turn_id"] != turn_id:
            raise ValueError("This is no longer the last usage-limit-stopped turn. Refresh the chat.")
        if snapshot["armed"]:
            return snapshot
        if not stopped["can_arm"]:
            reasons = {"reset_unknown": "Reset time unknown. Retry manually when the provider is available.",
                       "already_handled": "This limit was already handled. Retry manually.",
                       "already_resumed": "This turn already used its one resume. Retry manually."}
            raise ValueError(reasons.get(stopped["reason"],
                                        "This chat cannot resume: " + str(stopped["reason"])))
        turn = await run_sync(turns.get_turn, turn_id)
        terminal = await run_sync(_turn_limit_payload, session_id, turn_id)
        result = await _on_limit_stop(session_id, turn, terminal, None, None, once=True)
        if not result:
            raise ValueError("The resume could not be armed. Refresh the chat or retry manually.")
        return await state(session_id)


# ─── Holding automatic work while the limit is in force ────────────────────

#: How long automatic turns stay held after a usage-limit stop whose reset
#: time is unknown: Claude's session window, the most common limit.
HOLD_FALLBACK_SECONDS = 5 * 3600.0


def _epoch(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()
    return None


def _last_settled_turn(session_id: str) -> Optional[Dict[str, Any]]:
    """The session's most recent turn that ran and came to rest, or None."""
    from app.db.base import get_db

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, ended_at FROM turns WHERE session_id=%s "
            "AND state IN ('completed','aborted','parked') "
            "AND started_at IS NOT NULL "
            "AND COALESCE(stop_reason, '') <> 'steered' "
            # Recovery has unknown end time, but must supersede older holds.
            "ORDER BY COALESCE(ended_at, started_at) DESC, ended_at DESC NULLS LAST, id DESC LIMIT 1",
            (session_id,),
        )
        row = cursor.fetchone()
    return dict(row) if row else None


def hold_until(session_id: str, *, now: Optional[float] = None) -> Optional[float]:
    """Until when automatic turns of ``session_id`` are held, or None.

    The session's last turn stopped on a usage limit: a wake, a peer message,
    an automation or any other turn nobody typed would only ask the provider
    again before the reset, so it waits (``turn_scheduler`` does not start it)
    until the reset, or :data:`HOLD_FALLBACK_SECONDS` after the stop when the
    reset time is unknown. A 429 that is not a usage limit (its typed
    ``usage_limit`` is False: a per-minute rate limit) holds only until its
    own typed ``retry_at``, the wait the provider asked for and the client did
    not sit out, and nothing at all without one: a usage snapshot never holds
    it. Sync (DB).
    """
    from app.core import account_failover
    from app.core.turn_scheduler import _turn_limit_payload
    from app.db import database
    from fluid.providers._retry import is_usage_limit_text

    last = _last_settled_turn(session_id)
    if not last:
        return None
    terminal = _turn_limit_payload(session_id, last["id"])
    if not account_failover.is_rate_limited(terminal):
        return None
    current = time.time() if now is None else now
    if not account_failover.is_usage_limit_error(terminal):
        deadline = retry_deadline(terminal)
        return deadline if deadline is not None and current < deadline else None
    ended = _epoch(last.get("ended_at")) or current
    text = _errors_text(terminal)
    session = database.get_session(session_id)
    reset = find_reset(session_provider_key(session, session_leg(session)), text,
                       retry_at=retry_deadline(terminal), now=ended)
    typed = account_failover.typed_usage_limit(terminal)
    if reset is not None:
        until = reset.at
    elif typed or (typed is None and is_usage_limit_text(text)):
        # A usage limit with no known reset: hold for the common window. Only
        # a terminal without the typed field falls back to reading its text.
        until = ended + HOLD_FALLBACK_SECONDS
    else:
        return None
    return until if current < until else None


# ─── Firing ─────────────────────────────────────────────────────────────────


async def fire(row: Dict[str, Any]) -> Optional[str]:
    """Run one claimed limit-resume wake-up (``wakeup_service._fire``).

    Returns the continuation turn id, or None when it was pushed back,
    dropped, or handed back to the wake-up service's retry. Never raises.
    """
    try:
        async with _lock(row["session_id"]):
            return await _fire(row)
    except Exception:  # noqa: BLE001
        logger.warning("limit_resume: firing %s failed", row.get("id"), exc_info=True)
        return None


async def _fire(row: Dict[str, Any]) -> Optional[str]:
    from app.core import wakeup_service
    from app.db import database
    from app.db.async_database import run_sync

    meta = meta_of(row)
    session_id = row["session_id"]
    owner = meta.get("owner")
    note_sessions = [session_id] + ([owner] if owner else [])
    session = await run_sync(database.get_session, session_id)
    refused = (await _once_refused(session_id, session, meta) if meta.get("once")
               else await _refused(session_id, session))
    if refused is None and owner:
        refused = await _refused(owner, await run_sync(database.get_session, owner))
    if refused is not None:
        logger.info("limit_resume: dropping resume of %s (%s)", session_id, refused)
        if refused not in ("moved", "deleted"):
            for sid in note_sessions:
                await _record(sid, _STATUS_DROPPED, {
                    "reason": refused, "limit_key": meta.get("limit_key"),
                    **({"task_id": session_id} if sid != session_id else {}),
                })
        return None

    now = time.time()
    blocked = await run_sync(
        lambda: still_blocked_until(meta.get("provider"), meta.get("windows") or [], now=now)
    )
    if blocked is not None and int(meta.get("pushbacks") or 0) < MAX_PUSHBACKS:
        meta["pushbacks"] = int(meta.get("pushbacks") or 0) + 1
        taken = await run_sync(_taken_fire_times, session_id)
        fire_at = plan_fire_at(blocked, now=now, taken=taken)
        again = await wakeup_service.schedule(
            session_id=session_id, profile_id=row.get("profile_id"),
            project_id=row.get("project_id"), prompt=row.get("prompt") or RESUME_PROMPT,
            delay_seconds=max(0.0, fire_at - now), reason=json.dumps(meta, sort_keys=True),
            model=row.get("model"), source=LIMIT_RESUME_SOURCE,
            created_at=row.get("created_at"), stop_seq=row.get("stop_seq"),
            owner_asked=bool(await run_sync(_asked, row, meta)), overrides=row.get("overrides"),
        )
        if again:
            for sid in note_sessions:
                await _record(sid, _STATUS_DEFERRED, {
                    "provider": meta.get("provider"), "resume_at": float(again.get("fire_at") or fire_at),
                    "reset_at": blocked, "limit_key": meta.get("limit_key"),
                    "turn_id": meta.get("turn_id"), "once": bool(meta.get("once")),
                    **({"task_id": session_id} if sid != session_id else {}),
                })
            logger.info("limit_resume: %s still limited — moved to %s", session_id, int(fire_at))
        return None

    if owner:
        from app.core import restart_fence

        if restart_fence.is_closed():
            # An idle restart is being prepared (#1121): the worker resume
            # would be refused and dropped; try again after it instead. No
            # await between this check and the resume's own admission.
            from app.core import wakeup_service

            await wakeup_service._rearm_after_failed_submit(row, restart_fence.RETRY_MESSAGE)
            return None
        return await _resume_worker(session_id, owner, meta, row)
    return await _resume_chat(row, meta)


def _asked(row: Dict[str, Any], meta: Dict[str, Any]) -> Dict[str, Any]:
    """Who asked for the turn the limit stopped, for the one that goes on with it:
    what the timer recorded, or that turn for a timer armed before it did."""
    from app.db import turns

    asked = row.get(api_user_scope.OWNER_ASKED_KEY)
    if asked is not None:
        return {api_user_scope.OWNER_ASKED_KEY: True} if asked else {}
    return api_user_scope.follow_up(turns.get_turn(meta["turn_id"]) if meta.get("turn_id") else None)


async def _resume_worker(worker_id: str, owner: str, meta: Dict[str, Any],
                         row: Optional[Dict[str, Any]] = None) -> Optional[str]:
    from app.core import turn_scheduler
    from app.core.task_registry import task_registry
    from app.core.worker_checkout import WorkerCheckoutError

    row = row or {}
    wake_stop_seq = row.get("stop_seq")
    # Capture before admission AND reporting waits. Even a later user message
    # clearing Stop's latch must not revive this wake's terminal commit.
    worker_generation = task_registry.stop_generation(worker_id)
    owner_generation = task_registry.stop_generation(owner)
    refusal = "refused"
    try:
        turn_id = await turn_scheduler.on_agent_message(
            worker_id, RESUME_SENDER, WORKER_RESUME_TEXT, reply_to=owner,
            extra_payload={PAYLOAD_KEY: {"limit_key": meta.get("limit_key"),
                                         "reset_at": meta.get("reset_at")},
                           "wake_stop_seq": wake_stop_seq, **await asyncio.to_thread(_asked, row, meta)},
        )
    except WorkerCheckoutError as exc:
        refusal, turn_id = str(exc) or "refused", None
    if wake_stop_seq is not None:
        from app.db import turns
        if await asyncio.to_thread(turns.wake_cancelled_by_stop,
                                   {"session_id": worker_id, "payload": {"wake_stop_seq": wake_stop_seq}}):
            # Stop won while admission waited, even if checkout restoration
            # then failed. Do not replace its killed task with a false error.
            for sid, extra in ((worker_id, {}), (owner, {"task_id": worker_id})):
                await _record(sid, _STATUS_DROPPED, {"reason": "user_stopped", **extra,
                    "limit_key": meta.get("limit_key")})
            return None
    if not turn_id or turn_id == turn_scheduler.HELD:
        for sid, extra in ((worker_id, {}), (owner, {"task_id": worker_id})):
            await _record(sid, _STATUS_DROPPED, {"reason": refusal, **extra,
                **({"content": f"Automatic resume dropped: {refusal}"} if refusal != "refused" else {}),
                "limit_key": meta.get("limit_key")})
        if refusal != "refused":
            # The durable read above can precede Stop, and either note can
            # await it. Fence the actual terminal commit, not just admission:
            # no await between this generation check and complete_task below.
            if (task_registry.stop_invalidated(worker_id, worker_generation)
                    or task_registry.stop_invalidated(owner, owner_generation)):
                for sid, extra in ((worker_id, {}), (owner, {"task_id": worker_id})):
                    await _record(sid, _STATUS_DROPPED, {"reason": "user_stopped", **extra,
                        "limit_key": meta.get("limit_key")})
                return None
            summary = f"Automatic resume could not start: {refusal}"
            task_registry.complete_task(owner, worker_id, "error", summary=summary)
            await turn_scheduler.on_task_terminal(owner, {
                "task_id": worker_id, "tool_use_id": worker_id, "kind": "agent",
                "status": "error", "summary": summary,
            })
        return None
    for sid, extra in ((worker_id, {}), (owner, {"task_id": worker_id})):
        await _record(sid, _STATUS_RESUMED, {"limit_key": meta.get("limit_key"), **extra})
    logger.info("limit_resume: worker %s resumed for %s as turn %s", worker_id, owner, turn_id)
    return turn_id


async def _resume_chat(row: Dict[str, Any], meta: Dict[str, Any]) -> Optional[str]:
    from app.core import archive_guard, turn_manager, wakeup_service
    from app.db import wakeups as wakeups_db

    session_id = row["session_id"]
    try:
        profile_id = await wakeup_service._resolve_profile_id(row)
    except wakeup_service.AgentLookupFailed as exc:
        await wakeup_service._rearm_after_failed_submit(row, f"the resume's agent could not be looked up ({exc})")
        return None
    if not profile_id:
        await wakeup_service._announce_dropped_wake(row, "no agent profile could be resolved")
        return None
    api_user_id = await asyncio.to_thread(wakeup_service._session_api_user_id, session_id)
    # Marked, so the hold on automatic turns lets them through and a limit
    # they hit again is not resumed a second time.
    payload: Dict[str, Any] = {PAYLOAD_KEY: {"limit_key": meta.get("limit_key"),
                                             "reset_at": meta.get("reset_at")}}
    payload["wake_stop_seq"] = row.get("stop_seq")
    if api_user_id:
        payload.update({"api_user_id": api_user_id, **await asyncio.to_thread(_asked, row, meta)})

    compacted = bool(meta.get("compact")) and meta.get("leg") in COMPACTING_LEGS
    if compacted:
        # One admission, the Compact-first pair: the compaction and the resume
        # behind it are inserted together, so nothing lands between them and
        # a claimant never sees one without the other.
        payload["compact_first"] = True
    try:
        overrides = await asyncio.to_thread(wakeups_db.run_settings, row)
        turn_id = await turn_manager.submit_async(
            session_id, "wakeup", prompt=RESUME_PROMPT, profile_id=profile_id,
            project_id=row.get("project_id"), overrides=overrides,
            payload=payload,
            # The wake's own id survives a re-armed retry, so a retry after a
            # lost acknowledgement finds the turns it already admitted.
            command_id=f"{RESUME_COMMAND_PREFIX}{row.get('id')}" if row.get("id") else None,
        )
    except archive_guard.SessionArchived:
        return None
    except Exception as exc:  # noqa: BLE001 — the wake-up service retries it
        await wakeup_service._rearm_after_failed_submit(row, f"{type(exc).__name__}: {exc}")
        return None
    from app.db import turns
    if await asyncio.to_thread(turns.wake_cancelled_by_stop,
                               {"session_id": session_id, "payload": payload}):
        await _record(session_id, _STATUS_DROPPED, {"reason": "user_stopped", "limit_key": meta.get("limit_key")})
        return None
    if not turn_id:
        await wakeup_service._rearm_after_failed_submit(row, "the turn manager refused the resume")
        return None
    await _record(session_id, _STATUS_RESUMED, {
        "limit_key": meta.get("limit_key"), "compacted_first": compacted,
    })
    logger.info("limit_resume: %s resumed as turn %s (compact first: %s)",
                session_id, turn_id, compacted)
    return turn_id


# ─── Cancel ─────────────────────────────────────────────────────────────────


def pending(session_id: str, wakeup_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """The session's scheduled resume (``{"fire_at", ...meta}``), or None: the
    first one due, or the one with ``wakeup_id``. Sync."""
    from app.db import wakeups as wakeups_db

    rows = wakeups_db.get_session_wakeups(session_id, LIMIT_RESUME_SOURCE)
    if wakeup_id is not None:
        rows = [row for row in rows if row.get("id") == wakeup_id]
    if not rows:
        return None
    row = rows[0]
    return {**meta_of(row), "fire_at": float(row.get("fire_at") or 0.0), "wakeup_id": row.get("id")}


async def cancel(session_id: str, *, authorize_once: Optional[Callable[[], None]] = None,
                 wakeup_id: Optional[str] = None) -> bool:
    async with _lock(session_id):
        return await _cancel(session_id, authorize_once=authorize_once, wakeup_id=wakeup_id)


async def _cancel(session_id: str, *, authorize_once: Optional[Callable[[], None]] = None,
                  wakeup_id: Optional[str] = None) -> bool:
    """Cancel ``session_id``'s scheduled resume, or that of the paused worker
    with this id. Returns whether one was pending. ``wakeup_id`` cancels that
    resume only: a key's chat can hold the owner's and the key's own."""
    from app.core import wakeup_service
    from app.db.async_database import run_sync

    current = await run_sync(pending, session_id, wakeup_id)
    if current is None and wakeup_id is not None:
        return False  # it fired or went while we waited for the lock
    if current is None:
        # The timer may have claimed its durable row and be waiting for our
        # lock. Cancel that opt-in in the durable log before fire can proceed.
        decision = await run_sync(_last_decision, session_id)
        if decision.get("once") and decision.get("status") in (_STATUS_SCHEDULED, _STATUS_DEFERRED):
            current = decision
    # Authorize while holding the same lock as arm/fire, before removing any
    # wake. Ordinary automatic resumes and paused workers keep their old auth.
    if (current or {}).get("once") and authorize_once is not None:
        authorize_once()
    if wakeup_id is not None:
        if not await wakeup_service.cancel_named_wakeups_async(session_id, [wakeup_id], []):
            return False
    elif (not await wakeup_service.cancel_session_wakeups_async(session_id, LIMIT_RESUME_SOURCE)
          and not (current or {}).get("once")):
        return False
    owner = (current or {}).get("owner")
    await _record(session_id, _STATUS_CANCELLED, {
        "limit_key": (current or {}).get("limit_key"), "turn_id": (current or {}).get("turn_id"),
        "armed": False, "resume_at": None,
    })
    if owner:
        await _record(owner, _STATUS_CANCELLED, {"limit_key": (current or {}).get("limit_key"),
                                                 "task_id": session_id})
        await _settle_cancelled_worker(owner, session_id)
    return True


async def _settle_cancelled_worker(owner: str, worker_id: str) -> None:
    """A paused worker whose resume was cancelled will not finish: settle its
    row and tell the parent, the way any failed background worker does."""
    try:
        from app.core.task_registry import task_registry
        from app.core.turn_recorder import record_task_settle_frame

        summary = "Stopped by a usage limit; its automatic resume was cancelled."
        task_registry.complete_task(owner, worker_id, "killed", summary=summary)
        if task_registry.mark_chipped(owner, worker_id, "terminal"):
            await record_task_settle_frame(owner, worker_id, "killed", summary,
                                           tool_use_id=worker_id)
    except Exception:  # noqa: BLE001
        logger.warning("limit_resume: could not settle cancelled worker %s", worker_id,
                       exc_info=True)


def report_note(payload: Optional[Dict[str, Any]]) -> Optional[str]:
    """The line a resumed worker's report carries to its parent, or None."""
    if isinstance(payload, dict) and payload.get(PAYLOAD_KEY):
        return WORKER_REPORT_NOTE
    return None
