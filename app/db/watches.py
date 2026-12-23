"""Durable watches, atomic source cursors and an idempotent delivery outbox.

Source I/O never holds a database transaction. A compare-and-swap cursor admits
one polling generation; unique event keys deduplicate callbacks and polling.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from datetime import datetime, timedelta
from typing import Any

from app.core.watch_values import at, encode, now
from app.db.base import get_db, row_to_dict


def parse(row: dict[str, Any]) -> dict[str, Any] | None:
    row = row_to_dict(row)
    if row:
        for key in ("source", "filter", "permissions", "cursor", "payload"):
            if isinstance(row.get(key), str):
                row[key] = json.loads(row[key])
    return row


def create_schema(cursor: Any) -> None:
    from app.db.watch_delivery import create_schema as delivery_schema

    delivery_schema(cursor)
    cursor.execute("""CREATE TABLE IF NOT EXISTS watches (
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, creating_session_id TEXT,
        worker_id TEXT NOT NULL, agent_id TEXT NOT NULL, description TEXT NOT NULL,
        source JSONB NOT NULL, filter JSONB NOT NULL, action TEXT NOT NULL,
        permissions JSONB NOT NULL, cursor JSONB NOT NULL DEFAULT '{}',
        daily_budget_usd DOUBLE PRECISION NOT NULL, status TEXT NOT NULL DEFAULT 'active',
        reason TEXT, last_fired_at TIMESTAMPTZ, cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
        ends_at TIMESTAMPTZ, failures INTEGER NOT NULL DEFAULT 0,
        revision INTEGER NOT NULL DEFAULT 0, creator_notified BOOLEAN NOT NULL DEFAULT FALSE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""")
    cursor.execute("""CREATE TABLE IF NOT EXISTS watch_events (
        id TEXT PRIMARY KEY, watch_id TEXT NOT NULL REFERENCES watches(id) ON DELETE CASCADE,
        event_key TEXT NOT NULL, payload JSONB NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
        session_id TEXT, turn_id TEXT, command_id TEXT, route TEXT,
        reserved_usd DOUBLE PRECISION NOT NULL DEFAULT 0, cost_usd DOUBLE PRECISION,
        summary TEXT, summary_attempted BOOLEAN NOT NULL DEFAULT FALSE,
        notification_sent BOOLEAN NOT NULL DEFAULT FALSE,
        deadline_at TIMESTAMPTZ, admitted_at TIMESTAMPTZ,
        lease_until TIMESTAMPTZ, lease_owner TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE(watch_id, event_key)
    )""")
    cursor.execute("""CREATE TABLE IF NOT EXISTS watch_connector_inbox (
        seq BIGSERIAL PRIMARY KEY, connector_id TEXT NOT NULL, event_key TEXT NOT NULL,
        payload JSONB NOT NULL, UNIQUE(connector_id,event_key)
    )""")
    from app.db import watch_journal

    watch_journal.schema(cursor)
    cursor.execute("""CREATE TABLE IF NOT EXISTS watch_transfers (
        watch_id TEXT PRIMARY KEY, token TEXT NOT NULL, target TEXT NOT NULL,
        snapshot JSONB NOT NULL, completed BOOLEAN NOT NULL DEFAULT FALSE
    )""")
    # Watches first ship with all columns above. Do not probe the hard-coded
    # public schema and ALTER this new table: migrations also create private
    # search_path schemas for atomic worker snapshots.
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_watch_events_pending ON watch_events(watch_id,status)"
    )
    # What a `work` watch runs lives in its own table, never in new columns here.
    from app.db.agent_duties import create_schema as duties_schema

    duties_schema(cursor)
    # How a work run ended, one row per event (#2261). The run writes `post`
    # or `nothing` through its DutyOutcome tool; the engine writes `stopped`
    # (with the reason) when it interrupts the run. The first row wins.
    cursor.execute("""CREATE TABLE IF NOT EXISTS work_outcomes (
        event_id TEXT PRIMARY KEY REFERENCES watch_events(id) ON DELETE CASCADE,
        kind TEXT NOT NULL, text TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""")
    # Whether the run said it cannot go on until the owner answers its post.
    # Added to a table that already shipped: older rows read as false.
    cursor.execute("ALTER TABLE work_outcomes ADD COLUMN IF NOT EXISTS needs_reply BOOLEAN NOT NULL DEFAULT FALSE")


def create_work_sessions_schema(cursor: Any) -> None:
    """The local marker of a background work run's own session (#2261).

    Only ``create_session(work_session=...)`` writes it, in the row's own
    transaction; it is in no sync collection, so peers, catalog replication
    and imports never write it. It goes with its session, not its watch: a
    deleted watch's work session stays a work session (and allows nothing).
    It references ``sessions``, so the schema passes call it after that table
    exists, not from :func:`create_schema` (which runs without it).
    """
    cursor.execute("""CREATE TABLE IF NOT EXISTS work_sessions (
        session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
        watch_id TEXT NOT NULL, event_id TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""")


def mark_work_session(cursor: Any, session_id: str, watch_id: str, event_id: str) -> None:
    """Write a work session's local marker. Only ``create_session`` calls this."""
    cursor.execute(
        "INSERT INTO work_sessions (session_id, watch_id, event_id) VALUES (%s,%s,%s)",
        (session_id, watch_id, event_id),
    )


def work_session_marker(session_id: str) -> dict[str, Any] | None:
    """The local marker of work session ``session_id`` (its watch and event), or None."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT session_id, watch_id, event_id FROM work_sessions WHERE session_id=%s",
            (session_id,),
        )
        return row_to_dict(c.fetchone())


def create(
    *,
    owner: str,
    creating_session_id: Any,
    worker_id: str,
    agent_id: str,
    description: str,
    source: dict[str, Any],
    filter: dict[str, Any],
    action: str,
    permissions: dict[str, Any],
    daily_budget_usd: float,
    ends_at: datetime | None = None,
    watch_id: str | None = None,
    cursor: Any = None,
    status: str = "active",
    creating_device_id: str | None = None,
    conn: Any = None,
) -> str:
    from contextlib import nullcontext

    wid = watch_id or str(uuid.uuid4())
    with nullcontext(conn) if conn is not None else get_db() as connection:
        c = connection.cursor()
        if source.get("connector_id"):
            from app.db import watch_journal

            state = watch_journal.lock(c, source["connector_id"])
            if state["fence"]:
                raise ValueError("Telegram receiver is fenced for transfer")
            if cursor and "seq" in cursor and int(cursor["seq"]) < state["floor_seq"]:
                raise ValueError(watch_journal.EXPIRED)
        c.execute(
            """INSERT INTO watches
            (id,owner,creating_session_id,worker_id,agent_id,description,source,filter,action,
             permissions,daily_budget_usd,ends_at,cursor,status)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(id) DO NOTHING""",
            (
                wid,
                owner,
                creating_session_id,
                worker_id,
                agent_id,
                description,
                encode(source),
                encode(filter),
                action,
                encode(permissions),
                daily_budget_usd,
                ends_at,
                encode(cursor or {}),
                status,
            ),
        )
        if creating_device_id:
            from app.db.watch_delivery import set_origin

            set_origin(c, wid, creating_device_id)
    return wid


REPLACE_GONE = "The watch to replace does not exist or is already stopped"
TASK_DUTY = ("That duty runs one of the agent's tasks: change it with AgentTask in the agent's"
             " conversation, not by replacing the watch")
TASK_OWN_DUTY = "A task's change replaces only that task's own duty"


def task_mismatch(old_task_id: str | None, task_id: str | None) -> str | None:
    """Why a replace must not stop a duty of ``old_task_id`` for ``task_id``
    (the task being changed, None for a plain watch), or None when it may."""
    if (old_task_id or None) == (task_id or None):
        return None
    return TASK_DUTY if old_task_id and not task_id else TASK_OWN_DUTY


def replace(
    old_id: str, *, watch_id: str, duty: dict[str, Any] | None = None,
    link: Any = None, task_id: str | None = None, **row: Any,
) -> str:
    """Stop ``old_id`` and create its successor ``watch_id`` in one transaction.

    The successor id is fixed per owner approval, so a retried call is a no-op,
    and a second approval to replace the same watch finds it already stopped.
    ``link(conn, watch_id)`` (a task's, ``app.core.agent_tasks``) runs last, in
    the same transaction. ``task_id``: the task being changed (None for a plain
    watch); the old duty must belong to exactly that task (:func:`task_mismatch`).
    """
    before = get(old_id)
    with get_db() as conn:
        c = conn.cursor()
        if duty is not None:
            from app.db import agent_duties

            # The agent row first, as owner_agents.retire takes it.
            agent_duties.lock_live_agent(conn, duty["agent_id"])
        # Connector locks before the row lock, in the order set_status takes them.
        for connector_id in sorted({
            s["connector_id"] for s in ((before or {}).get("source") or {}, row["source"])
            if s.get("connector_id")
        }):
            lock_connector(c, connector_id)
        c.execute("SELECT id FROM watches WHERE id=%s", (watch_id,))
        if c.fetchone():
            return watch_id
        c.execute(
            "SELECT id FROM watches WHERE id=%s AND owner=%s AND status <> 'stopped' "
            "AND worker_id NOT LIKE 'transfer:%%' FOR UPDATE",
            (old_id, row["owner"]),
        )
        if not c.fetchone():
            # A resend that waited on the lock behind its own original.
            c.execute("SELECT id FROM watches WHERE id=%s", (watch_id,))
            if c.fetchone():
                return watch_id
            raise ValueError(REPLACE_GONE)
        # A task's duty changes only through its own task's card (AgentTask change).
        c.execute("SELECT task_id FROM agent_duties WHERE watch_id=%s", (old_id,))
        refused = task_mismatch((row_to_dict(c.fetchone()) or {}).get("task_id"), task_id)
        if refused:
            raise ValueError(refused)
        c.execute(
            "UPDATE watches SET status='stopped',reason='Replaced',revision=revision+1,"
            "updated_at=NOW() WHERE id=%s",
            (old_id,),
        )
        c.execute(
            "UPDATE watch_events SET status='cancelled' WHERE watch_id=%s AND status='pending'",
            (old_id,),
        )
        create(**row, watch_id=watch_id, conn=conn)
        if duty is not None:
            from app.db import agent_duties

            agent_duties.create(conn, watch_id, duty)
        if link is not None:
            link(conn, watch_id)
    return watch_id


#: How soon and how late a task may set its duty's next run (``set_next_at``).
NEXT_AT_MIN = timedelta(minutes=15)
NEXT_AT_MAX = timedelta(days=7)


def set_next_at(watch_id: str, at: Any, *, conn: Any = None) -> datetime | None:
    """Move schedule watch ``watch_id``'s next run to ``at``; the time stored, or None.

    ``at`` is clamped to between :data:`NEXT_AT_MIN` and :data:`NEXT_AT_MAX`
    from now. The cursor write is guarded by revision like ``checkpoint``,
    under the row lock: a poll that read the row before this commits fails
    its checkpoint and reads the new time on its next pass, and a checkpoint
    that committed first is built on, never overwritten with an older cursor.
    A paused watch takes it (a resume sets the time before it reactivates);
    a stopped, moving or missing watch, or one that is not a schedule, does not.
    ``conn``: the caller's transaction, neither committed nor rolled back here.
    """
    from contextlib import nullcontext

    from app.core.watch_values import at as moment_of

    with nullcontext(conn) if conn is not None else get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT * FROM watches WHERE id=%s FOR UPDATE", (watch_id,))
        watch = parse(c.fetchone())
        if (
            not watch or watch["status"] == "stopped"
            or str(watch["worker_id"]).startswith("transfer:")
            or (watch.get("source") or {}).get("kind") != "schedule"
        ):
            return None
        stamp = now()
        wanted = moment_of(at)
        moment = min(max(wanted, stamp + NEXT_AT_MIN), stamp + NEXT_AT_MAX)
        cursor = dict(watch.get("cursor") or {}, next_at=moment.isoformat())
        c.execute(
            "UPDATE watches SET cursor=%s,revision=revision+1,updated_at=NOW() "
            "WHERE id=%s AND revision=%s",
            (encode(cursor), watch_id, watch["revision"]),
        )
        return moment if c.rowcount else None


def export_watch(
    wid: str, target: str, telegram_identity: str | None = None,
) -> dict[str, Any]:
    """Fence polling/admission under reserve's row lock before taking a snapshot."""
    with get_db() as conn:
        c = conn.cursor()
        before = get(wid)
        if before and before["source"].get("connector_id"):
            lock_connector(c, before["source"]["connector_id"])
        c.execute("SELECT * FROM watches WHERE id=%s FOR UPDATE", (wid,))
        watch = parse(c.fetchone())
        if not watch or watch["owner"] != "admin":
            raise ValueError("Watch does not exist")
        c.execute("SELECT * FROM watch_transfers WHERE watch_id=%s", (wid,))
        previous = c.fetchone()
        if previous and str(previous["target"]).startswith("import:"):
            c.execute("DELETE FROM watch_transfers WHERE watch_id=%s", (wid,))
            previous = None
        if previous:
            if previous["target"] != target or previous["completed"]:
                raise ValueError("Watch has already moved or is moving to another worker")
            snapshot = previous["snapshot"]
            snapshot = json.loads(snapshot) if isinstance(snapshot, str) else snapshot
            if not snapshot:
                raise ValueError("Watch transfer was invalidated by connector deletion")
            return snapshot
        if watch["status"] == "stopped":
            raise ValueError("Stopped watches cannot move")
        c.execute("SELECT * FROM watch_events WHERE watch_id=%s ORDER BY created_at,id", (wid,))
        rows = [parse(row) for row in c.fetchall()]
        if any(row["status"] in ("admitted", "running") for row in rows):
            raise ValueError("Wait for in-flight deliveries to finish before moving this watch")
        if len(rows) > 10000:
            raise ValueError("Watch history is too large for a single transfer")
        from app.db.watch_delivery import origin

        c.execute(
            "SELECT o.* FROM watch_notification_outbox o JOIN watch_events e "
            "ON e.id=o.event_id WHERE e.watch_id=%s", (wid,),
        )
        reports = [dict(row) for row in c.fetchall()]
        snapshot = dict(watch=watch, events=rows, token=str(uuid.uuid4()), target=target,
                        creating_device_id=origin(wid), reports=reports)
        if telegram_identity is not None:
            from app.db import watch_journal

            snapshot["journal"] = dict(watch_journal.tail(c, watch), identity=telegram_identity)
        if len(encode(snapshot).encode()) > 3 * 1024 * 1024:
            raise ValueError("Watch history exceeds the transfer payload limit")
        if telegram_identity is not None:
            cid = watch["source"]["connector_id"]
            state = watch_journal.lock(c, cid)
            fence = "export:" + wid + ":" + target
            if state["fence"] and state["fence"] != fence:
                raise ValueError("Telegram receiver is fenced by another transfer")
            c.execute("UPDATE watch_connector_journals SET fence=%s WHERE connector_id=%s",
                      (fence, cid))
        c.execute(
            "INSERT INTO watch_transfers (watch_id,token,target,snapshot) VALUES (%s,%s,%s,%s)",
            (wid, snapshot["token"], target, encode(snapshot)),
        )
        c.execute(
            "UPDATE watches SET status='paused',reason='Transfer pending',"
            "worker_id=%s,revision=revision+1 WHERE id=%s", ("transfer:" + target, wid),
        )
    return snapshot


def import_watch(
    snapshot: dict[str, Any], row: dict[str, Any], from_device: str
) -> dict[str, Any]:
    """Import once, including past reports for dedupe, caps and accounting continuity."""
    original = snapshot["watch"]
    wid = original["id"]
    token = snapshot["token"]
    with get_db() as conn:
        c = conn.cursor()
        if row["source"].get("connector_id"):
            lock_connector(c, row["source"]["connector_id"])
        # Serialize even two first imports of a previously absent id.
        lock_id = int(hashlib.sha256(("watch-import:" + wid).encode()).hexdigest()[:15], 16)
        c.execute("SELECT pg_advisory_xact_lock(%s)", (lock_id,))
        c.execute("SELECT * FROM watches WHERE id=%s", (wid,))
        existing = parse(c.fetchone())
        if existing:
            c.execute("SELECT token FROM watch_transfers WHERE watch_id=%s", (wid,))
            receipt = c.fetchone()
            if receipt and receipt["token"] == token:
                return existing
            c.execute("SELECT * FROM watch_transfers WHERE watch_id=%s", (wid,))
            previous = c.fetchone()
            if not (
                existing["worker_id"].startswith("transfer:") and previous
                and previous["completed"] and previous["target"] == from_device
            ):
                raise ValueError("Watch id is already owned here")
            # Returning to a former executor replaces only its fenced tombstone.
            c.execute("DELETE FROM watch_events WHERE watch_id=%s", (wid,))
            c.execute("DELETE FROM watches WHERE id=%s", (wid,))
            c.execute("DELETE FROM watch_transfers WHERE watch_id=%s", (wid,))
        cursor = original["cursor"]
        if "journal" in snapshot:
            from app.db import watch_journal

            cursor = watch_journal.restore(c, row, snapshot["journal"])
        create(
            **row, watch_id=wid, cursor=cursor, status=original["status"], conn=conn,
            creating_device_id=snapshot.get("creating_device_id"),
        )
        c.execute(
            "UPDATE watches SET cost_usd=%s,last_fired_at=%s,created_at=%s,reason=%s "
            "WHERE id=%s",
            (original["cost_usd"], original["last_fired_at"], original["created_at"],
             original.get("reason"), wid),
        )
        for event in snapshot["events"]:
            if event["status"] in ("admitted", "running") or event["watch_id"] != wid:
                raise ValueError("Invalid transfer event")
            fields = tuple(event)
            if not set(fields) <= {
                "id", "watch_id", "event_key", "payload", "status", "session_id", "turn_id",
                "command_id", "route", "reserved_usd", "cost_usd", "summary",
                "summary_attempted", "notification_sent", "deadline_at", "admitted_at",
                "lease_until", "lease_owner", "created_at",
            }:
                raise ValueError("Invalid transfer fields")
            c.execute(
                "INSERT INTO watch_events (" + ",".join(fields) + ") VALUES ("
                + ",".join(["%s"] * len(fields)) + ")",
                tuple(encode(event[f]) if f == "payload" else event[f] for f in fields),
            )
        event_ids = {event["id"] for event in snapshot["events"]}
        for report in snapshot.get("reports", []):
            if report["event_id"] not in event_ids:
                raise ValueError("Invalid transfer report")
            c.execute(
                "INSERT INTO watch_notification_outbox(event_id,target,body,acknowledged) "
                "VALUES (%s,%s,%s,%s) ON CONFLICT(event_id,target) DO NOTHING",
                (report["event_id"], report["target"], encode(report["body"]),
                 report["acknowledged"]),
            )
        c.execute(
            "INSERT INTO watch_transfers (watch_id,token,target,snapshot,completed) "
            "VALUES (%s,%s,%s,%s,TRUE)", (wid, token, "import:" + from_device, "{}"),
        )
    return get(wid)


def import_receipt(wid: str) -> dict[str, Any]:
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT token,target FROM watch_transfers WHERE watch_id=%s", (wid,))
        receipt = c.fetchone()
        if not receipt or not receipt["target"].startswith("import:"):
            return {}
        return {"source": receipt["target"][len("import:"):], "token": receipt["token"]}


def complete_transfer(wid: str, target: str, token: str) -> None:
    with get_db() as conn:
        c = conn.cursor()
        watch = get(wid)
        cid = watch["source"].get("connector_id") if watch else None
        if cid:
            lock_connector(c, cid)
        c.execute(
            "UPDATE watch_transfers SET completed=TRUE,snapshot='{}' "
            "WHERE watch_id=%s AND target=%s AND token=%s",
            (wid, target, token),
        )
        if not c.rowcount:
            raise ValueError("Transfer does not exist")
        c.execute("UPDATE watches SET reason='Transferred' WHERE id=%s", (wid,))
        if cid:
            from app.db.watch_journal import trim

            trim(c, cid)


def get(wid: str) -> dict[str, Any] | None:
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT * FROM watches WHERE id=%s", (wid,))
        return parse(c.fetchone())


def list_watches(owner: str = "admin", worker_id: str | None = None) -> list[dict[str, Any]]:
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT * FROM watches WHERE owner=%s"
            + (" AND worker_id=%s" if worker_id else "")
            + " ORDER BY created_at,id",
            (owner, worker_id) if worker_id else (owner,),
        )
        return [parse(row) for row in c.fetchall()]


def set_status(wid: str, owner: str, status: str, reason: str | None = None) -> dict[str, Any]:
    if status not in ("active", "paused", "stopped"):
        raise ValueError("Unknown watch status")
    with get_db() as conn:
        c = conn.cursor()
        before = get(wid)
        if before and before["source"].get("connector_id"):
            lock_connector(c, before["source"]["connector_id"])
            before = get(wid)
        if status == "active" and before and before["cursor"].get("expired"):
            from app.db.watch_journal import EXPIRED

            raise ValueError(EXPIRED)
        # Stop is terminal: a new confirmation is needed to create another watch.
        c.execute(
            "UPDATE watches SET status=%s,reason=%s,revision=revision+1,updated_at=NOW() "
            "WHERE id=%s AND owner=%s AND status <> 'stopped' AND worker_id NOT LIKE 'transfer:%%'",
            (status, reason, wid, owner),
        )
        changed = c.rowcount
        if status != "active":
            c.execute(
                "UPDATE watch_events SET status='cancelled' WHERE watch_id=%s AND status='pending'",
                (wid,),
            )
    row = get(wid)
    if not row or row["owner"] != owner:
        raise ValueError("Watch does not exist")
    return row


def stop_in(cursor: Any, watch_ids: list[str], reason: str) -> list[str]:
    """Stop ``watch_ids`` inside the caller's transaction; the ids this stopped.

    What ``set_status`` does for a stop, for several watches in one commit
    (retiring the owner agent stops all its duties with it). Locks are taken
    in a fixed order: every connector first, sorted, then each watch by id,
    so two of these, or this and ``set_status``, never wait on each other in
    a cycle. Stopped and mid-transfer watches are left as they are.
    """
    if not watch_ids:
        return []
    rows = []
    for wid in sorted(set(watch_ids)):
        cursor.execute("SELECT * FROM watches WHERE id=%s", (wid,))
        row = parse(cursor.fetchone())
        if row:
            rows.append(row)
    for connector_id in sorted({r["source"].get("connector_id") for r in rows} - {None, ""}):
        lock_connector(cursor, connector_id)
    stopped = []
    for row in rows:
        cursor.execute(
            "UPDATE watches SET status='stopped',reason=%s,revision=revision+1,updated_at=NOW() "
            "WHERE id=%s AND status <> 'stopped' AND worker_id NOT LIKE 'transfer:%%'",
            (reason, row["id"]),
        )
        if cursor.rowcount:
            stopped.append(row["id"])
        cursor.execute(
            "UPDATE watch_events SET status='cancelled' WHERE watch_id=%s AND status='pending'",
            (row["id"],),
        )
    return stopped


def lock_connector(cursor: Any, connector_id: str) -> None:
    """Keep sequence allocation, commit and cursor reads ordered per connector."""
    key = int(hashlib.sha256(("watch-ingress:" + connector_id).encode()).hexdigest()[:15], 16)
    cursor.execute("SELECT pg_advisory_xact_lock(%s)", (key,))


def record_connector_event(connector_id: str, key: str, payload: dict[str, Any]) -> None:
    """Commit before the connector acknowledges the incoming update."""
    from app.db.watch_journal import append

    append(connector_id, key, payload)


def connector_page(
    connector_id: str, channel_id: str, cursor: dict[str, Any]
) -> tuple[list[tuple[str, dict[str, Any]]], dict[str, Any]]:
    from app.db.watch_journal import page

    return page(connector_id, channel_id, cursor)


def event_id(wid: str, key: str) -> str:
    return hashlib.sha256((wid + "\0" + key).encode()).hexdigest()


def get_event(eid: str) -> dict[str, Any] | None:
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT * FROM watch_events WHERE id=%s", (eid,))
        return parse(c.fetchone())


def _insert(c: Any, watch: dict[str, Any], events: list[tuple[str, dict[str, Any]]]) -> None:
    for key, payload in events:
        c.execute(
            """INSERT INTO watch_events (id,watch_id,event_key,payload)
            VALUES (%s,%s,%s,%s) ON CONFLICT(watch_id,event_key) DO NOTHING""",
            (event_id(watch["id"], key), watch["id"], key, encode(payload)),
        )


def append_events(watch: dict[str, Any], events: list[tuple[str, dict[str, Any]]]) -> None:
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE watches SET revision=revision+1 WHERE id=%s AND status='active'", (watch["id"],)
        )
        if c.rowcount:
            _insert(c, watch, events)


def checkpoint(
    watch: dict[str, Any], events: list[tuple[str, dict[str, Any]]], cursor: dict[str, Any]
) -> bool:
    """Inbox and bookmark commit together; a raced/paused poll cannot advance."""
    with get_db() as conn:
        c = conn.cursor()
        cid = watch["source"].get("connector_id")
        if cid:
            lock_connector(c, cid)
        c.execute(
            "UPDATE watches SET cursor=%s,revision=revision+1,updated_at=NOW() "
            "WHERE id=%s AND revision=%s AND status='active'",
            (encode(cursor), watch["id"], watch["revision"]),
        )
        if not c.rowcount:
            return False
        _insert(c, watch, events)
        if cid:
            from app.db.watch_journal import trim

            trim(c, cid)
    return True


def events(
    wid: str, statuses: tuple[str, ...] = ("pending", "admitted", "running")
) -> list[dict[str, Any]]:
    with get_db() as conn:
        c = conn.cursor()
        marks = ",".join(["%s"] * len(statuses))
        c.execute(
            f"SELECT * FROM watch_events WHERE watch_id=%s AND status IN ({marks}) ORDER BY"
            " created_at,id",
            (wid, *statuses),
        )
        return [parse(row) for row in c.fetchall()]


def update_event(eid: str, **values: Any) -> None:
    allowed = {
        "status",
        "session_id",
        "turn_id",
        "route",
        "cost_usd",
        "summary",
        "summary_attempted",
        "notification_sent",
    }
    if not values or not values.keys() <= allowed:
        raise ValueError("Invalid event update")
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE watch_events SET " + ",".join(f"{k}=%s" for k in values) + " WHERE id=%s",
            (*values.values(), eid),
        )


#: How long an admitted alert or investigation may take before its tools stop.
ADMISSION_SECONDS = 180

#: What a new watch row stores in its legacy ``daily_budget_usd`` column. No
#: build since the one spending policy (Settings > Usage) reads it: the owner's
#: daily spending limit is the only money control for background work. It is
#: kept non-zero in case a worker on an older release reads the row (watch
#: set-up between releases is refused: ``watch_placement.SPENDING_POLICY``).
LEGACY_DAILY_BUDGET_USD = 100.0

#: The reason older builds paused a watch with when its own rolling daily
#: budget ran out. Such a pause is lifted by :func:`resume_budget_paused`.
LEGACY_BUDGET_PAUSE = "Daily budget reached (including reserved in-flight cost)"
#: A three-failures pause whose last failure was one of the old per-duty
#: limits (its per-run cap, its fixed run time) or a stop by the owner's own
#: spending limit, which older builds counted as a failure.
_LEGACY_LIMIT_FAILURES = re.compile(
    r"^Three runs in a row did not finish: (?:it reached its \$[\d,.]+ limit for one run"
    r"|it ran out of time \(\d+ minutes\)|today's spending limit was reached)$"
)


def agent_spent(agent_id: str, since: datetime) -> float:
    """What the agent's duty runs used since ``since``, in USD: settled cost,
    or the reservation while a run is admitted or running (whatever day it
    was admitted: it is still spending). A figure only; nothing caps it but
    the owner's spending limits (``spending_limits``)."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT e.cost_usd,e.reserved_usd FROM watch_events e"
            " JOIN agent_duties d ON d.watch_id=e.watch_id WHERE d.agent_id=%s"
            " AND (e.status IN ('admitted','running')"
            " OR (e.status='delivered' AND COALESCE(e.admitted_at,e.created_at)>=%s))",
            (agent_id, since),
        )
        return math.fsum(
            float(r["cost_usd"] if r["cost_usd"] is not None else r["reserved_usd"])
            for r in c.fetchall()
        )


#: How an older build's engine recorded a run it stopped at the duty's own
#: per-run cap or its fixed run time (``work_outcomes.text``).
_LEGACY_LIMIT_OUTCOME = re.compile(
    r"^(?:it reached its \$[\d,.]+ limit for one run|it ran out of time \(\d+ minutes\))$"
)


def budget_paused(watch: dict[str, Any]) -> bool:
    """Whether ``watch``'s pause reason names only a spending or run-time limit
    that no longer applies on its own (its old daily budget, per-run cap or
    fixed run time). A cheap first test: a three-failures reason names only
    the last failure, so :func:`resume_budget_paused` also proves every one."""
    reason = watch.get("reason") or ""
    return watch.get("status") == "paused" and (
        reason == LEGACY_BUDGET_PAUSE or bool(_LEGACY_LIMIT_FAILURES.match(reason))
    )


def _failures_all_limits(c: Any, watch: dict[str, Any]) -> bool:
    """Whether every failure a three-failures pause counted was a limit stop.

    The pause reason names only the last one. The counted failures are the
    watch's latest delivered runs, ``failures`` of them (a success resets the
    count), leaving out runs the owner cancelled. Each must show it: an outcome
    the old engine recorded at the per-run cap or fixed run time, or a stop the
    owner's limits recorded for its turn. Anything else, or too few runs to
    show it, is not proof, and the pause stays."""
    count = int(watch.get("failures") or 0)
    if count < 3:
        return False
    c.execute(
        "SELECT e.id, o.kind, o.text, s.turn_id AS limit_stop FROM watch_events e"
        " LEFT JOIN work_outcomes o ON o.event_id=e.id"
        " LEFT JOIN assistant_limit_stops s ON s.turn_id=e.turn_id"
        " WHERE e.watch_id=%s AND e.status='delivered' AND COALESCE(o.kind,'')<>'cancelled'"
        " ORDER BY COALESCE(e.admitted_at,e.created_at) DESC, e.id DESC LIMIT %s",
        (watch["id"], count),
    )
    rows = c.fetchall()
    return len(rows) == count and all(
        row["limit_stop"]
        or (row["kind"] == OUTCOME_STOPPED and _LEGACY_LIMIT_OUTCOME.match(row["text"] or ""))
        for row in rows
    )


def resume_budget_paused(worker_id: str) -> list[dict[str, Any]]:
    """Reactivate this worker's watches that only a retired per-watch limit
    paused (:func:`budget_paused`); the rows it resumed.

    Each row is resumed under its row lock with a revision check, so an owner
    pause, stop or replace that lands first wins. Events cancelled by the
    pause stay cancelled (their keys are taken, so polling never admits them
    again), and missed schedule slots are not replayed one by one: a schedule
    fires once for its latest missed slot (``watch_sources.poll``), and slots
    left pending are coalesced (``coalesce_schedule_backlog``). The failure
    count starts again from zero.
    """
    resumed = []
    for row in list_watches(worker_id=worker_id):
        if not budget_paused(row) or str(row["worker_id"]).startswith("transfer:"):
            continue
        with get_db() as conn:
            c = conn.cursor()
            if row["source"].get("connector_id"):
                lock_connector(c, row["source"]["connector_id"])
            c.execute("SELECT * FROM watches WHERE id=%s FOR UPDATE", (row["id"],))
            current = parse(c.fetchone())
            if not current or current["revision"] != row["revision"] or not budget_paused(current):
                continue
            if current.get("reason") != LEGACY_BUDGET_PAUSE and not _failures_all_limits(c, current):
                continue  # A real failure among them: only the owner resumes it.
            if current["cursor"].get("expired"):
                continue  # Its connector history expired: only the owner can restart it.
            stamp = now()
            if current.get("ends_at") and at(current["ends_at"]) <= stamp:
                continue
            c.execute(
                "UPDATE watches SET status='active',reason=NULL,failures=0,"
                "revision=revision+1,updated_at=NOW() WHERE id=%s AND revision=%s"
                " AND status='paused'",
                (row["id"], row["revision"]),
            )
            if c.rowcount:
                resumed.append(current)
    return resumed


def reserve(
    wid: str, eid: str, reserve_usd: float, *, max_per_hour: int = 20,
    deadline_seconds: int = ADMISSION_SECONDS,
) -> bool:
    """Admit pending event ``eid``: serialize end-date and flood admission on
    the watch row, and hold ``reserve_usd`` against the owner's spending limit
    while the run is in flight.

    Money is not checked here: the owner's one spending policy (Settings >
    Usage, ``spending_limits.status``) gates every admission before this call
    and counts the reservation once it is made. A watch has no budget of its own.
    """
    with get_db() as conn:
        c = conn.cursor()
        c.execute("UPDATE watches SET revision=revision+1 WHERE id=%s AND status='active'", (wid,))
        if not c.rowcount:
            return False
        c.execute("SELECT * FROM watches WHERE id=%s", (wid,))
        watch = parse(c.fetchone())
        c.execute("SELECT status FROM watch_events WHERE id=%s AND watch_id=%s", (eid, wid))
        candidate = c.fetchone()
        if not candidate or candidate["status"] != "pending":
            return False
        c.execute(
            "SELECT * FROM watch_events WHERE watch_id=%s AND status IN"
            " ('admitted','running','delivered')",
            (wid,),
        )
        rows = [parse(r) for r in c.fetchall()]
        stamp = now()
        count = sum(
            at(r.get("admitted_at") or r["created_at"]) > stamp - timedelta(hours=1) for r in rows
        )
        reason = None
        if watch.get("ends_at") and at(watch["ends_at"]) <= stamp:
            reason = "End date reached"
        elif count >= max_per_hour:
            reason = "Event flood: hourly firing limit reached"
        if reason:
            c.execute("UPDATE watches SET status='paused',reason=%s WHERE id=%s", (reason, wid))
            return False
        c.execute(
            "UPDATE watch_events SET"
            " status='admitted',reserved_usd=%s,deadline_at=%s,admitted_at=%s WHERE id=%s AND"
            " watch_id=%s AND status='pending'",
            (reserve_usd, stamp + timedelta(seconds=deadline_seconds), stamp, eid, wid),
        )
        if not c.rowcount:
            return False
        c.execute("UPDATE watches SET last_fired_at=%s WHERE id=%s", (stamp, wid))
        return True


def renew_admission(
    eid: str, token: str, deadline_seconds: int = ADMISSION_SECONDS, *, readmit: bool = False,
) -> dict[str, Any] | None:
    """Renew only a provably undispatched event, retaining its command and reservation.

    ``readmit`` (a duty's work run): the renewal is a new admission, so
    ``admitted_at`` moves to now and the run counts toward the owner's
    spending limit on the day it really runs. Money is not checked here: the
    caller asks the owner's limit (``spending_limits.status``) first.
    """
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT watch_id FROM watch_events WHERE id=%s", (eid,))
        identity = c.fetchone()
        if not identity:
            return None
        # Match reserve's lock order: watch, then the event.
        c.execute("SELECT * FROM watches WHERE id=%s FOR UPDATE", (identity["watch_id"],))
        watch = parse(c.fetchone())
        c.execute("SELECT * FROM watch_events WHERE id=%s FOR UPDATE", (eid,))
        event = parse(c.fetchone())
        if (
            not watch
            or watch["status"] != "active"
            or event["status"] != "admitted"
            or event["lease_owner"] != token
            or event.get("turn_id")
            or event.get("summary_attempted")
            or event.get("summary")
            or (
                event.get("notification_sent")
                and event.get("route") not in ("investigate", "remote")
            )
            or event.get("cost_usd") is not None
        ):
            return None
        if event.get("session_id"):
            c.execute(
                "SELECT id FROM turns WHERE session_id=%s AND command_id=%s",
                (event["session_id"], event.get("command_id") or event["id"]),
            )
            if c.fetchone():
                return None
        stamp = now()
        if watch.get("ends_at") and at(watch["ends_at"]) <= stamp:
            c.execute(
                "UPDATE watches SET status='paused',reason=%s WHERE id=%s",
                ("End date reached", watch["id"]),
            )
            return None
        c.execute(
            "UPDATE watch_events SET deadline_at=%s"
            + (",admitted_at=%s" if readmit else "") + " WHERE id=%s",
            (stamp + timedelta(seconds=deadline_seconds), *((stamp,) if readmit else ()), eid),
        )
        c.execute("SELECT * FROM watch_events WHERE id=%s", (eid,))
        return parse(c.fetchone())


def release_admission(eid: str, status: str) -> bool:
    """Give back an undispatched admitted event's reservation (#2261).

    ``status`` is ``pending`` (it waits, and is admitted again through
    ``reserve`` with the owner's limit asked again) or ``cancelled`` (its duty can no
    longer run it). Only an admitted event with no turn is touched.
    """
    if status not in ("pending", "cancelled"):
        raise ValueError(f"Cannot release an admission to {status}")
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE watch_events SET status=%s WHERE id=%s AND status='admitted'"
            " AND turn_id IS NULL",
            (status, eid),
        )
        return bool(c.rowcount)


def coalesce_schedule_backlog(watch: dict[str, Any]) -> int:
    """Cancel all but the newest pending event of schedule watch ``watch``;
    how many were cancelled. Any other source is left alone.

    A schedule's missed slots are not separate work: a run fired now does
    what each would have done. Slots pile up as pending events while the
    owner's daily limit holds admission (polling still checkpoints each due
    slot) and stayed pending under an older build's budget pause; without
    this, the first pass with room would fire them all, one after another.
    Events already admitted or running are untouched, and a cancelled
    event's key stays taken, so polling never brings it back.
    """
    if (watch.get("source") or {}).get("kind") != "schedule":
        return 0
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT id FROM watch_events WHERE watch_id=%s AND status='pending'"
            " ORDER BY created_at DESC, event_key DESC",
            (watch["id"],),
        )
        stale = [row["id"] for row in c.fetchall()][1:]
        for eid in stale:
            c.execute(
                "UPDATE watch_events SET status='cancelled' WHERE id=%s AND status='pending'",
                (eid,),
            )
        return len(stale)


def skip_pending(eid: str) -> bool:
    """Cancel pending event ``eid`` that its duty cannot run; nothing was reserved."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE watch_events SET status='cancelled' WHERE id=%s AND status='pending'", (eid,)
        )
        return bool(c.rowcount)


def decide_cost(eid: str, cost: float) -> float | None:
    """Close a duty run for completion and fix the one figure it settles at.

    One statement, before anything shows the figure: it records ``cost`` (the
    first call's; a later call gets that first figure back) and moves an event
    admitted but never started (its start was refused) to ``running``, so no
    pass can start it any more (dispatch needs ``admitted``; renewal and
    release need ``admitted`` too). A finish cut off after its post is then
    retried as a running run with no turn (``duty_runs.deliver``'s lost-submit
    path), at the figure recorded here, however its session or access changed
    meanwhile, so the post, the task card, the event and the watch's total
    never show two figures for one run. ``None``: the event is no longer this
    run's to finish (released, cancelled or settled first); nothing is posted.
    """
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE watch_events SET cost_usd=COALESCE(cost_usd,%s),status='running'"
            " WHERE id=%s AND status IN ('admitted','running') RETURNING cost_usd",
            (cost, eid),
        )
        row = c.fetchone()
    return float(row["cost_usd"]) if row else None


def settle(eid: str, cost: float) -> None:
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT * FROM watch_events WHERE id=%s", (eid,))
        event = parse(c.fetchone())
        if not event or event["status"] == "delivered":
            return
        c.execute(
            "UPDATE watch_events SET status='delivered',cost_usd=%s WHERE id=%s AND status <>"
            " 'delivered'",
            (cost, eid),
        )
        if c.rowcount:
            c.execute(
                "UPDATE watches SET cost_usd=cost_usd+%s WHERE id=%s", (cost, event["watch_id"])
            )


def claim_delivery(eid: str, token: str) -> bool:
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE watch_events SET lease_until=%s,lease_owner=%s WHERE id=%s AND status IN"
            " ('admitted','running') AND (lease_until IS NULL OR lease_until<%s OR lease_owner=%s)",
            (now() + timedelta(seconds=60), token, eid, now(), token),
        )
        return bool(c.rowcount)


def release_delivery(eid: str, token: str) -> None:
    with get_db() as conn:
        conn.cursor().execute(
            "UPDATE watch_events SET lease_until=NULL,lease_owner=NULL WHERE id=%s AND"
            " lease_owner=%s",
            (eid, token),
        )


def assign_route(eid: str, route: str, sid: str) -> dict[str, Any]:
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE watch_events SET route=%s,session_id=%s WHERE id=%s AND route IS NULL",
            (route, sid, eid),
        )
        c.execute("SELECT * FROM watch_events WHERE id=%s", (eid,))
        return parse(c.fetchone())


def mark_creator_notified(wid: str) -> None:
    with get_db() as conn:
        conn.cursor().execute("UPDATE watches SET creator_notified=TRUE WHERE id=%s", (wid,))


def failure(wid: str, message: str) -> None:
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE watches SET failures=failures+1,reason=%s WHERE id=%s",
            (str(message)[:500], wid),
        )
        c.execute(
            "UPDATE watches SET status='paused',reason=%s WHERE id=%s AND failures>=3 AND"
            " status='active'",
            ("Repeated source/delivery failures: " + str(message)[:400], wid),
        )


def finish_work(eid: str, cost: float, failed: str | None, *, counted: bool = True) -> bool:
    """Settle work run ``eid`` at ``cost`` and count how it ended, once.

    In one transaction: the event becomes ``delivered`` with its cost (which
    frees the rest of its reservation in the owner's spending limit), and the duty's failure count goes up when ``failed`` (pausing it at
    three in a row, as ``failure`` does) or back to zero when the run finished.
    ``counted=False`` (the owner paused, stopped or replaced the duty) settles
    the cost and leaves the failure count alone. A second call for the same
    event changes nothing. Returns True when this call paused the duty.
    """
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE watch_events SET status='delivered',cost_usd=%s,lease_until=NULL,"
            "lease_owner=NULL WHERE id=%s AND status <> 'delivered' RETURNING watch_id",
            (cost, eid),
        )
        row = c.fetchone()
        if not row:
            return False
        wid = row["watch_id"]
        c.execute("UPDATE watches SET cost_usd=cost_usd+%s WHERE id=%s", (cost, wid))
        if not counted:
            return False
        if not failed:
            c.execute(
                "UPDATE watches SET failures=0,reason=NULL WHERE id=%s AND failures>0"
                " AND status='active'",
                (wid,),
            )
            return False
        # Only an active duty counts it: one the owner or the app already
        # stopped or paused keeps its reason and its count.
        c.execute(
            "UPDATE watches SET failures=failures+1,reason=%s WHERE id=%s AND status='active'",
            (("A run did not finish: " + failed)[:500], wid),
        )
        c.execute(
            "UPDATE watches SET status='paused',reason=%s,revision=revision+1 WHERE id=%s"
            " AND failures>=3 AND status='active'",
            (("Three runs in a row did not finish: " + failed)[:500], wid),
        )
        return bool(c.rowcount)


OUTCOME_POST = "post"
OUTCOME_NOTHING = "nothing"
OUTCOME_STOPPED = "stopped"
#: Stopped because the owner paused, stopped or replaced the duty: no post,
#: not a failure.
OUTCOME_CANCELLED = "cancelled"


def record_outcome(eid: str, kind: str, text: str | None = None, *, needs_reply: bool = False) -> dict[str, Any]:
    """Record how work run ``eid`` ended; the first record wins. Returns the kept row.

    ``needs_reply``: its post waits for the owner's answer (``agent_posts``)."""
    if kind not in (OUTCOME_POST, OUTCOME_NOTHING, OUTCOME_STOPPED, OUTCOME_CANCELLED):
        raise ValueError("Unknown work outcome")
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "INSERT INTO work_outcomes (event_id,kind,text,needs_reply) VALUES (%s,%s,%s,%s)"
            " ON CONFLICT(event_id) DO NOTHING",
            (eid, kind, text, bool(needs_reply)),
        )
        c.execute("SELECT * FROM work_outcomes WHERE event_id=%s", (eid,))
        return row_to_dict(c.fetchone())


def outcome(eid: str) -> dict[str, Any] | None:
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT * FROM work_outcomes WHERE event_id=%s", (eid,))
        return row_to_dict(c.fetchone())


def live_work_runs() -> list[dict[str, Any]]:
    """Every work run whose turn is still live on this worker, found from its
    session's local marker so a run outlives nothing: its event, watch and
    duty columns are NULL when those rows are gone."""
    from app.db.turns import TERMINAL_STATES

    done = ", ".join(["%s"] * len(TERMINAL_STATES))
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT ws.session_id, ws.watch_id, ws.event_id, t.id AS turn_id,"
            " t.state AS turn_state, e.id AS event_row, w.id AS watch_row, d.per_run_cap_usd"
            " FROM work_sessions ws JOIN turns t ON t.session_id=ws.session_id"
            " AND t.command_id=ws.event_id"
            " LEFT JOIN watch_events e ON e.id=ws.event_id AND e.watch_id=ws.watch_id"
            " LEFT JOIN watches w ON w.id=ws.watch_id"
            " LEFT JOIN agent_duties d ON d.watch_id=ws.watch_id"
            f" WHERE t.state NOT IN ({done})",
            tuple(TERMINAL_STATES),
        )
        return [dict(row) for row in c.fetchall()]
