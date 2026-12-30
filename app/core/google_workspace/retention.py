"""Thirty days after a Google duty's run, the text it handled leaves the app.

A duty whose granted capabilities include one that reads Google data
(``mail.read``, ``mail.draft``, ``calendar.read``, ``drive.read``: the
``session_modes.WORK_DATA_CAPABILITIES``) leaves that data in five places.
Once a day :func:`sweep` clears, for everything older than :data:`EXPIRY`:

* the hidden run sessions (``work_sessions``): first the transcript the
  engine keeps outside ``sessions`` (the native engine's ``fluid_*`` rows,
  which also empties the search cache ``session_recall_text``; the session
  store's rows; a delegated CLI's own file), the purges a chat delete makes
  (``app.api.sessions._cleanup_session_artifacts``), then the session itself
  with ``sessions.delete_session``, which also sends its tombstone to the
  mirrors on other workers;
* the payload and summary of its finished watch events (``delivered`` or
  ``cancelled``), and the text of their outcomes (``work_outcomes``);
* the files in its scratch folder (``session_modes.work_scratch_dir``),
  never following a link;
* the text of its posts (``agent_posts``) and of each post's event in the
  agent conversation: a true rewrite (``session_events.redact_note``), which
  marks the log rewritten and is published to the mirrors on other workers;
* the payload, summary, reason and result of its finished actions.

Never touched: an action that is still waiting, approved, executing, handed
or unsure (its payload is what gets sent), or a post that carries one. Those
are swept on a later day, thirty days after they settled.

Not expired: what the owner and the agent said to each other in the agent
conversation. The agent's own description of duties says so.

Every step selects by age and skips what is already cleared, in its own small
transaction, so a sweep stopped half way is simply run again. A redaction the
network did not take (the outbox was held, the conversation was owned
elsewhere that day) is offered again on every sweep for
:data:`REPUBLISH_WINDOW` more days; publishing an unchanged row is a no-op.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.db.async_database import run_sync

logger = logging.getLogger(__name__)

EXPIRY = timedelta(days=30)
SWEEP_EVERY_SECONDS = 86400
REPUBLISH_WINDOW = timedelta(days=60)
REMOVED_TEXT = ("Removed after 30 days. This duty reads Google mail, calendar or Drive, so the app "
                "does not keep what its runs saw.")
REMOVED_SUMMARY = "Removed after 30 days"
EXPIRED_CARD = {"type": "expired", "fields": {}}
FINISHED_EVENTS = ("delivered", "cancelled")

_last_sweep = 0.0
_task: asyncio.Task | None = None


def _google_capabilities() -> frozenset[str]:
    from app.core.session_modes import WORK_DATA_CAPABILITIES

    return frozenset(WORK_DATA_CAPABILITIES)


def _json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _aware(value: Any) -> datetime | None:
    if value is None:
        return None
    from app.core import watch_values

    return watch_values.at(value)


def google_duties() -> list[str]:
    """Ids of every duty (any status, any worker column) granted a Google capability. Blocking."""
    from app.db.base import get_db

    google = _google_capabilities()
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, permissions FROM watches WHERE action = 'work'")
        rows = cur.fetchall()
    duties = []
    for row in rows:
        permissions = _json(row["permissions"]) or {}
        granted = permissions.get("capabilities") if isinstance(permissions, dict) else None
        if isinstance(granted, list) and google & set(granted):
            duties.append(row["id"])
    return duties


# ---------------------------------------------------------------------------
# One store at a time; each idempotent
# ---------------------------------------------------------------------------

def _finished_actions(watch_id: str, cutoff: datetime) -> int:
    from app.db import agent_actions as store
    from app.db.base import get_db

    finished = tuple(s for s in store.STATUSES if s not in store.OPEN)
    marks = ",".join(["%s"] * len(finished))
    cleared = 0
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            f"SELECT id, summary, created_at, decided_at, executed_at, updated_at FROM agent_actions "
            f"WHERE watch_id = %s AND status IN ({marks}) AND created_at < %s",
            (watch_id, *finished, cutoff),
        )
        for row in cur.fetchall():
            settled = max(d for d in (_aware(row[k]) for k in
                                      ("created_at", "decided_at", "executed_at", "updated_at")) if d)
            if settled >= cutoff or row["summary"] == REMOVED_SUMMARY:
                continue
            # Re-checks the status: a row that moved since the read is left alone.
            cur.execute(
                f"UPDATE agent_actions SET payload = %s, original_payload = NULL, result = NULL, "
                f"summary = %s, why = NULL, handles = %s WHERE id = %s AND status IN ({marks})",
                (json.dumps({"expired": True}), REMOVED_SUMMARY, json.dumps([]), row["id"], *finished),
            )
            cleared += cur.rowcount or 0
    return cleared


def _watch_events(watch_id: str, cutoff: datetime) -> int:
    from app.db.base import get_db

    marks = ",".join(["%s"] * len(FINISHED_EVENTS))
    cleared = 0
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            f"SELECT id, payload, summary FROM watch_events WHERE watch_id = %s "
            f"AND status IN ({marks}) AND created_at < %s",
            (watch_id, *FINISHED_EVENTS, cutoff),
        )
        for row in cur.fetchall():
            payload = _json(row["payload"]) or {}
            kept = {"event_type": payload.get("event_type"), "expired": True} if isinstance(payload, dict) \
                else {"expired": True}
            if payload == kept and row["summary"] is None:
                continue
            cur.execute(
                f"UPDATE watch_events SET payload = %s, summary = NULL WHERE id = %s AND status IN ({marks})",
                (json.dumps(kept), row["id"], *FINISHED_EVENTS),
            )
            cleared += cur.rowcount or 0
        # The run's own words (its DutyOutcome text) for those events.
        cur.execute(
            f"UPDATE work_outcomes SET text = NULL WHERE text IS NOT NULL AND event_id IN ("
            f"SELECT id FROM watch_events WHERE watch_id = %s AND status IN ({marks}) AND created_at < %s)",
            (watch_id, *FINISHED_EVENTS, cutoff),
        )
    return cleared


def _purge_transcript(session_id: str) -> None:
    """The run's transcript kept outside ``sessions``; raises when a store could not be cleared.

    The same purges a chat delete makes, synchronously: ``sessions`` has no
    foreign key into these stores. Run before the session row goes, which
    holds the engine's id: a purge that fails leaves the session for the next
    sweep, and a purge run twice removes nothing more.
    """
    from app.core.cli_sessions import delete_session as delete_cli_file
    from app.core.pg_session_store import _delete_session_data_by_session_id_sync
    from app.core.provider.fluid_transcript import (
        delete_fluid_session_data,
        get_cli_session_id,
        looks_like_fluid_session_id,
    )
    from app.db import database

    session = database.get_session(session_id)
    sdk_id = (session or {}).get("sdk_session_id")
    if not sdk_id:
        return
    fluid = looks_like_fluid_session_id(sdk_id)
    # The CLI file goes first: its name lives on a row the purge below drops,
    # so a file that can't be removed now (locked) stops the sweep here and
    # the next sweep still finds it.
    cli_id = get_cli_session_id(sdk_id) if fluid else sdk_id
    if cli_id:
        try:
            delete_cli_file(session_id=cli_id)
        except (FileNotFoundError, ValueError):
            pass  # No such file, or not a CLI session id.
    _delete_session_data_by_session_id_sync(sdk_id)
    if fluid:
        delete_fluid_session_data(sdk_id)


def _run_sessions(watch_id: str, cutoff: datetime) -> int:
    from app.core.session_modes import WORK_SESSION_PREFIX
    from app.db import sessions
    from app.db.base import get_db

    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT session_id FROM work_sessions WHERE watch_id = %s AND created_at < %s",
                    (watch_id, cutoff))
        ids = [row["session_id"] for row in cur.fetchall()]
    deleted = 0
    for session_id in ids:
        # The marker classifies the session; the prefix is a second guard, so
        # nothing but a work run's hidden session is ever deleted here.
        if not str(session_id).startswith(WORK_SESSION_PREFIX):
            continue
        try:
            _purge_transcript(session_id)
            if sessions.delete_session(session_id):
                deleted += 1
        except Exception:  # noqa: BLE001 - the next sweep tries again
            logger.warning("Could not delete expired run session %s", session_id, exc_info=True)
    return deleted


def _scratch(watch_id: str, cutoff: datetime) -> int:
    """Delete files (and links, never their targets) last changed before ``cutoff``."""
    from app.core.session_modes import work_scratch_dir

    try:
        root = work_scratch_dir(watch_id)
    except ValueError:
        return 0
    try:
        if not stat.S_ISDIR(os.lstat(root).st_mode):
            return 0  # missing, or replaced by a link: nothing of ours to clear
    except OSError:
        return 0
    limit = cutoff.timestamp()
    removed = 0
    for directory, dirs, files in os.walk(root, topdown=False, followlinks=False):
        here = Path(directory)
        for name in files + [d for d in dirs if os.path.islink(here / d)]:
            path = here / name
            try:
                if os.lstat(path).st_mtime < limit:
                    os.unlink(path)
                    removed += 1
            except OSError:
                logger.warning("Could not remove expired scratch file of duty %s", watch_id, exc_info=True)
        if here != root:
            try:
                os.rmdir(here)  # Only when empty.
            except OSError:
                pass
    return removed


def _publish(cur: Any, row: dict[str, Any]) -> None:
    """Send a rewritten transcript row to the mirrors (the catalog sends only new seqs)."""
    from app.db import network as network_store
    from app.network import engine, policy

    ctx = engine.context()
    if ctx is None:
        return  # Not on a network.
    if int(row["seq"]) > network_store.catalog_cursor(cur, row["session_id"]):
        return  # Not published yet: the catalog sends the redacted row itself.
    coll = policy.collection("session_events")
    engine.record(cur, "session_events", coll.record_id(row), row, ctx=ctx, order_seq=int(row["seq"]))


def _redacted_entries(entries: Any) -> Any:
    if not isinstance(entries, list):
        return entries
    return [{**entry, "summary": REMOVED_SUMMARY, "card": EXPIRED_CARD} if isinstance(entry, dict) else entry
            for entry in entries]


def _redact_event(post: dict[str, Any], fields: dict[str, Any]) -> bool:
    """Rewrite the post's event where this worker owns the conversation; True when it did."""
    from app.core import owner_agent
    from app.db import database, network as network_store, session_event_store, session_events
    from app.db.base import get_event_db

    session_id = post.get("session_id")
    if not session_id:
        return False
    session = database.get_session(session_id)
    if session is None or not owner_agent._owned_here(session):
        return False  # A mirror: the owner rewrites it, and the mirror follows.
    with get_event_db() as conn:
        cur = conn.cursor()
        # Publishing takes it; the lock order wants it before the chat's counter.
        network_store.lock_state(cur)
        # Wakes connected readers on commit (``note_log_rewritten``).
        row = session_events.redact_note(cur, session_id, post["event_id"], fields)
        changed = row is not None
        if row is None:
            # Already redacted here: offered to the network again, in case it
            # did not take it last time (a no-op when it did).
            row = next(iter(session_event_store.by_id(cur, session_id, [post["event_id"]])), None)
        if row is not None:
            _publish(cur, row)
    return changed


def _posts(watch_id: str, cutoff: datetime) -> int:
    from app.db import agent_actions as action_store
    from app.db.base import get_db

    open_marks = ",".join(["%s"] * len(action_store.OPEN))
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT * FROM agent_posts WHERE watch_id = %s AND created_at < %s "
            "AND (text <> %s OR created_at >= %s) ORDER BY created_at",
            (watch_id, cutoff, REMOVED_TEXT, cutoff - REPUBLISH_WINDOW),
        )
        posts = [dict(row) for row in cur.fetchall()]
    redacted = 0
    for post in posts:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute(f"SELECT 1 FROM agent_actions WHERE post_id = %s AND status IN ({open_marks}) LIMIT 1",
                        (post["id"], *action_store.OPEN))
            if cur.fetchone() is not None:
                continue  # Its card is still to be decided or sent.
            entries = _redacted_entries(_json(post.get("proposed_actions")))
            if post["text"] != REMOVED_TEXT:
                cur.execute(
                    "UPDATE agent_posts SET text = %s, proposed_actions = %s, run_session_id = NULL WHERE id = %s",
                    (REMOVED_TEXT, json.dumps(entries) if entries is not None else None, post["id"]),
                )
                redacted += 1
        try:
            _redact_event(post, {"text": REMOVED_TEXT, "proposed_actions": entries, "run_session_id": None})
        except Exception:  # noqa: BLE001 - the next sweep tries again
            logger.warning("Could not redact the event of expired post %s", post["id"], exc_info=True)
    return redacted


# ---------------------------------------------------------------------------
# The sweep
# ---------------------------------------------------------------------------

_STEPS = (("actions", _finished_actions), ("posts", _posts), ("events", _watch_events),
          ("sessions", _run_sessions), ("files", _scratch))


def sweep(now: datetime | None = None) -> dict[str, int]:
    """Clear everything older than :data:`EXPIRY` of every Google duty. Blocking; safe to rerun."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - EXPIRY
    totals = {"duties": 0, "actions": 0, "posts": 0, "events": 0, "sessions": 0, "files": 0}
    for watch_id in google_duties():
        totals["duties"] += 1
        for key, step in _STEPS:
            try:
                totals[key] += step(watch_id, cutoff)
            except Exception:  # noqa: BLE001 - one store failing never stops the others
                logger.warning("Google retention: %s of duty %s failed", key, watch_id, exc_info=True)
    if any(totals[key] for key in totals if key != "duties"):
        logger.info("Google retention cleared %s", totals)
    return totals


async def _run() -> None:
    try:
        await run_sync(sweep)
    except Exception:  # noqa: BLE001 - tried again tomorrow
        logger.warning("Google retention sweep failed", exc_info=True)


def run_once() -> None:
    """Start the day's sweep beside the watch loop when it is due; never waits for it."""
    global _last_sweep, _task
    if (_task is not None and not _task.done()) or time.time() - _last_sweep < SWEEP_EVERY_SECONDS:
        return
    _last_sweep = time.time()
    _task = asyncio.create_task(_run(), name="google-retention")
