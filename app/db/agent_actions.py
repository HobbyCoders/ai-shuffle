"""Actions the owner's agent wants done outside the app, kept until the owner decides.

A row holds the exact content to replay (``payload``) and its hash. The app,
never a model turn, performs an approved row (``app.core.agent_actions``),
once. Rows never expire. No foreign keys and no sync collection: the agent's
home worker holds them, and other workers reach them through the
``owner-agent`` control action.

Status:

- ``waiting``: the owner has not decided yet.
- ``approved``: the owner said yes; the executor pass will claim it.
- ``executing``: claimed with an ``attempt_token``, committed before the
  outside call is made.
- ``done``: performed (or, for a handed row, the owner said they did it).
- ``failed``: the provider refused; nothing was sent.
- ``unsure``: a send was interrupted and the provider cannot tell whether it
  went. It is never sent again automatically.
- ``skipped``: the owner said no (or dismissed a hand-off).
- ``handed``: a never-kind (payments, refunds, passwords): only the owner can
  do it.
- ``replaced``: a newer version, with its own code, took its place.
- ``cancelled``: the agent was retired before it ran.

``agent_action_rules`` holds standing rules per kind. Nothing creates a row
yet (the owner has not decided on standing rules), so every action is
``ask`` unless its kind is a never-kind.
"""

from __future__ import annotations

import json
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from app.db.base import get_db, parse_jsonb, row_to_dict, rows_to_list

WAITING = "waiting"
APPROVED = "approved"
EXECUTING = "executing"
DONE = "done"
FAILED = "failed"
UNSURE = "unsure"
SKIPPED = "skipped"
HANDED = "handed"
REPLACED = "replaced"
CANCELLED = "cancelled"
STATUSES = (WAITING, APPROVED, EXECUTING, DONE, FAILED, UNSURE, SKIPPED, HANDED, REPLACED, CANCELLED)
#: Rows still waiting on someone: their code stays reserved.
OPEN = (WAITING, APPROVED, EXECUTING, HANDED, UNSURE)
#: Rows the owner still has to look at (the sidebar count).
NEEDS_OWNER = (WAITING, HANDED, UNSURE)
#: Rows a retire cancels: nothing has been sent for them. A row already
#: ``executing`` finishes; an ``unsure`` one stays as the record it is.
CANCELLABLE = (WAITING, APPROVED, HANDED)

RULE_ASK = "ask"
RULE_ALWAYS = "always"
RULE_NEVER = "never"

#: A code is not drawn again within this long of its row's last change.
CODE_COOLDOWN = timedelta(days=30)

_COLUMNS = (
    "id", "agent_id", "code", "idem_key", "post_id", "watch_id", "event_id", "run_session_id",
    "conversation_turn_id", "kind", "provider", "payload", "payload_hash", "summary", "why",
    "handles", "rule", "status", "replaces_id", "depends_on", "task_id",
)
_JSON_COLUMNS = ("payload", "original_payload", "handles", "result")


def create_schema(cursor: Any) -> None:
    cursor.execute("""CREATE TABLE IF NOT EXISTS agent_actions (
        id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        code TEXT NOT NULL,
        idem_key TEXT NOT NULL,
        post_id TEXT,
        watch_id TEXT,
        event_id TEXT,
        run_session_id TEXT,
        conversation_turn_id TEXT,
        kind TEXT NOT NULL,
        provider TEXT NOT NULL,
        payload JSONB NOT NULL,
        payload_hash TEXT NOT NULL,
        original_payload JSONB,
        summary TEXT NOT NULL,
        why TEXT,
        handles JSONB,
        rule TEXT NOT NULL,
        status TEXT NOT NULL,
        replaces_id TEXT,
        depends_on TEXT,
        decision TEXT,
        decided_via TEXT,
        decided_by TEXT,
        decided_request_id TEXT,
        decided_at TIMESTAMPTZ,
        executed_at TIMESTAMPTZ,
        attempt_token TEXT,
        attempts INTEGER NOT NULL DEFAULT 0,
        claimed_at TIMESTAMPTZ,
        result JSONB,
        error TEXT,
        task_id TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""")
    cursor.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_actions_idem "
        "ON agent_actions(agent_id, idem_key)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_actions_agent_status "
        "ON agent_actions(agent_id, status, created_at)"
    )
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_agent_actions_event ON agent_actions(event_id)")
    cursor.execute("""CREATE TABLE IF NOT EXISTS agent_action_rules (
        id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        watch_id TEXT,
        scope JSONB,
        mode TEXT NOT NULL,
        created_via TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        revoked_at TIMESTAMPTZ
    )""")


def parse(row: Any) -> dict[str, Any] | None:
    row = row_to_dict(row)
    if row:
        for key in _JSON_COLUMNS:
            if row.get(key) is not None:
                row[key] = parse_jsonb(row[key])
    return row


def get(action_id: str) -> dict[str, Any] | None:
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT * FROM agent_actions WHERE id=%s", (action_id,))
        return parse(c.fetchone())


def get_by_idem(agent_id: str, idem_key: str) -> dict[str, Any] | None:
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT * FROM agent_actions WHERE agent_id=%s AND idem_key=%s", (agent_id, idem_key))
        return parse(c.fetchone())


def lock(action_id: str, conn: Any) -> dict[str, Any] | None:
    """The row, locked for the caller's transaction."""
    c = conn.cursor()
    c.execute("SELECT * FROM agent_actions WHERE id=%s FOR UPDATE", (action_id,))
    return parse(c.fetchone())


def _marks(values: tuple[str, ...] | list[str]) -> str:
    return ",".join(["%s"] * len(values))


def count(agent_id: str, statuses: tuple[str, ...]) -> int:
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            f"SELECT COUNT(*) AS n FROM agent_actions WHERE agent_id=%s AND status IN ({_marks(statuses)})",
            (agent_id, *statuses),
        )
        return int(c.fetchone()["n"])


def list_for_agent(
    agent_id: str, *, statuses: tuple[str, ...] | None = None, ids: list[str] | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """The agent's rows, newest first; only ``statuses`` or ``ids`` when given."""
    sql = "SELECT * FROM agent_actions WHERE agent_id=%s"
    params: list[Any] = [agent_id]
    if statuses:
        sql += f" AND status IN ({_marks(statuses)})"
        params += list(statuses)
    if ids:
        sql += f" AND id IN ({_marks(ids)})"
        params += list(ids)
    sql += " ORDER BY created_at DESC, id DESC LIMIT %s"
    params.append(limit)
    with get_db() as conn:
        c = conn.cursor()
        c.execute(sql, tuple(params))
        return [parse(row) for row in c.fetchall()]


def for_event(event_id: str) -> list[dict[str, Any]]:
    """Every row a work run's event prepared, in the order it prepared them."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT * FROM agent_actions WHERE event_id=%s ORDER BY created_at, id", (event_id,))
        return [parse(row) for row in c.fetchall()]


# ---------------------------------------------------------------------------
# Codes
# ---------------------------------------------------------------------------

def _permission_codes(cursor: Any, now: int) -> set[str]:
    """Codes connector chats use for permission replies: open, or still retired.

    ``app.core.connector_permissions`` reads "yes 4821" in the same chat an
    approval reply ("send 4821") arrives in, so an action never takes a code
    one of those requests holds or held recently, in any chat.
    """
    from app.db.interactions import CHAT_CODES_KEY, CHAT_CODES_USED_PREFIX

    taken: set[str] = set()
    cursor.execute(
        "SELECT payload FROM pending_interactions "
        "WHERE state='pending' AND (expires_at IS NULL OR expires_at >= NOW())"
    )
    for row in rows_to_list(cursor.fetchall()):
        codes = (parse_jsonb(row.get("payload")) or {}).get(CHAT_CODES_KEY) or {}
        if isinstance(codes, dict):
            taken.update(str(code) for code in codes.values())
    cursor.execute("SELECT value FROM system_settings WHERE key LIKE %s", (CHAT_CODES_USED_PREFIX + "%",))
    for row in rows_to_list(cursor.fetchall()):
        used = parse_jsonb(row.get("value")) or {}
        if isinstance(used, dict):
            taken.update(str(code) for code, until in used.items()
                         if isinstance(until, (int, float)) and until > now)
    return taken


def codes_in_use(cursor: Any) -> set[str]:
    """Action codes nothing else may take: every open row's, and any row's
    changed within :data:`CODE_COOLDOWN`. The caller holds the connector code
    lock (``interactions._CHAT_CODE_LOCK_KEY``).

    Both directions use it: :func:`_draw_code` for a new action, and
    ``interactions.assign_chat_code`` for a permission request, whose "yes
    4821" arrives in the same chat as "send 4821".
    """
    since = datetime.now(timezone.utc) - CODE_COOLDOWN
    cursor.execute(
        f"SELECT code FROM agent_actions WHERE status IN ({_marks(OPEN)}) OR updated_at > %s",
        (*OPEN, since),
    )
    return {row["code"] for row in rows_to_list(cursor.fetchall())}


def _draw_code(cursor: Any) -> str:
    """A four-digit code free among open and recent actions and every
    connector chat's permission codes. The caller holds the code lock."""
    taken = codes_in_use(cursor) | _permission_codes(cursor, int(time.time()))
    free = [f"{n:04d}" for n in range(10000) if f"{n:04d}" not in taken]
    if not free:
        raise ValueError("The agent has too many actions waiting for a new one to get a code. "
                         "Decide some of the waiting ones first.")
    return secrets.choice(free)


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------

class ReplacedGone(ValueError):
    """The action to replace was decided (or replaced) meanwhile."""


def insert(row: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Save a prepared action; ``(row, created)``.

    One transaction under the connector code lock: the code is drawn, the row
    inserted (the same ``(agent_id, idem_key)`` again keeps the first row) and,
    with ``replaces_id``, the old row set to ``replaced``. If the old row was
    decided meanwhile nothing is saved (``ReplacedGone``).

    The agent's row is locked first and must still be live (ValueError
    otherwise), the order ``owner_agents.retire`` takes: a retire during the
    executor's ``prepare`` either commits first, and nothing is saved, or
    waits for this insert and then cancels the new row.
    """
    from app.db import owner_agents
    from app.db.interactions import _CHAT_CODE_LOCK_KEY

    action_id = row.get("id") or str(uuid.uuid4())
    with get_db() as conn:
        c = conn.cursor()
        agent = owner_agents.lock(row["agent_id"], conn)
        if not agent or agent.get("set_aside_at") or not agent.get("conversation_session_id"):
            raise ValueError("Owner agent does not exist")
        c.execute("SELECT pg_advisory_xact_lock(%s)", (_CHAT_CODE_LOCK_KEY,))
        c.execute("SELECT * FROM agent_actions WHERE agent_id=%s AND idem_key=%s",
                  (row["agent_id"], row["idem_key"]))
        existing = parse(c.fetchone())
        if existing is not None:
            return existing, False
        values = dict(row, id=action_id, code=_draw_code(c))
        params = [json.dumps(values.get(key)) if key in _JSON_COLUMNS and values.get(key) is not None
                  else values.get(key) for key in _COLUMNS]
        now = datetime.now(timezone.utc)
        c.execute(
            f"INSERT INTO agent_actions ({','.join(_COLUMNS)},created_at,updated_at) "
            f"VALUES ({_marks(_COLUMNS)},%s,%s)",
            (*params, now, now),
        )
        if row.get("replaces_id"):
            c.execute(
                "UPDATE agent_actions SET status='replaced',updated_at=NOW() "
                "WHERE id=%s AND agent_id=%s AND status='waiting'",
                (row["replaces_id"], row["agent_id"]),
            )
            if c.rowcount != 1:
                raise ReplacedGone("The action to replace was already decided, so nothing was changed.")
        c.execute("SELECT * FROM agent_actions WHERE id=%s", (action_id,))
        return parse(c.fetchone()), True


def record_decision(
    conn: Any, action_id: str, *, status: str, decision: str, via: str, by: str | None,
    request_id: str | None, payload: dict[str, Any] | None = None, payload_hash: str | None = None,
    original_payload: dict[str, Any] | None = None,
) -> None:
    """Write a decision in the caller's transaction (which holds the row lock)."""
    sets = ["status=%s", "decision=%s", "decided_via=%s", "decided_by=%s", "decided_request_id=%s",
            "decided_at=NOW()", "updated_at=NOW()"]
    params: list[Any] = [status, decision, via, by, request_id]
    if payload is not None:
        sets += ["payload=%s", "payload_hash=%s", "original_payload=%s"]
        params += [json.dumps(payload), payload_hash, json.dumps(original_payload)]
    if status == DONE:
        sets.append("executed_at=NOW()")
    conn.cursor().execute(f"UPDATE agent_actions SET {','.join(sets)} WHERE id=%s", (*params, action_id))


def settle_unsure(
    conn: Any, action_id: str, *, status: str, decision: str, via: str, by: str | None,
    request_id: str | None, result: Any, error: str | None,
) -> None:
    """The owner's word on an ``unsure`` row, in the caller's transaction (which holds the row lock).

    ``approved`` (send it again) clears the old claim, so the pass claims it
    afresh with a new token; ``done`` stamps ``executed_at``.
    """
    sets = ["status=%s", "decision=%s", "decided_via=%s", "decided_by=%s", "decided_request_id=%s",
            "decided_at=NOW()", "updated_at=NOW()", "result=%s", "error=%s"]
    params: list[Any] = [status, decision, via, by, request_id,
                         None if result is None else json.dumps(result), error]
    if status == DONE:
        sets.append("executed_at=NOW()")
    if status == APPROVED:
        sets += ["attempt_token=NULL", "claimed_at=NULL"]
    conn.cursor().execute(
        f"UPDATE agent_actions SET {','.join(sets)} WHERE id=%s AND status='unsure'", (*params, action_id),
    )


def runnable(agent_id: str, limit: int = 50) -> list[dict[str, Any]]:
    """Approved rows whose ``depends_on`` (if any) is ``done``, in decision order."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT a.* FROM agent_actions a WHERE a.agent_id=%s AND a.status='approved' "
            "AND (a.depends_on IS NULL OR EXISTS (SELECT 1 FROM agent_actions d "
            "WHERE d.id=a.depends_on AND d.status='done')) "
            "ORDER BY a.decided_at, a.created_at, a.id LIMIT %s", (agent_id, limit),
        )
        return [parse(row) for row in c.fetchall()]


def stale_executing(older_than: datetime) -> list[dict[str, Any]]:
    """Rows claimed before ``older_than`` and still ``executing``, any agent's."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT * FROM agent_actions WHERE status='executing' AND claimed_at < %s "
            "ORDER BY claimed_at, id", (older_than,),
        )
        return [parse(row) for row in c.fetchall()]


def claim(action_id: str, token: str) -> bool:
    """``approved`` -> ``executing`` under ``token``; committed when this returns."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE agent_actions SET status='executing',attempt_token=%s,attempts=attempts+1,"
            "claimed_at=NOW(),updated_at=NOW() WHERE id=%s AND status='approved'",
            (token, action_id),
        )
        return c.rowcount == 1


def finish(action_id: str, token: str, status: str, *, result: Any = None, error: str | None = None,
           refund_attempt: bool = False) -> bool:
    """Move an ``executing`` row on, only while ``token`` still holds it.

    ``status`` ``done`` stamps ``executed_at``; ``approved`` hands the row back
    to the pass (``refund_attempt``: the call never left this worker).
    """
    sets = ["status=%s", "result=%s", "error=%s", "updated_at=NOW()"]
    params: list[Any] = [status, None if result is None else json.dumps(result), error]
    if status == DONE:
        sets.append("executed_at=NOW()")
    if status == APPROVED:
        sets += ["attempt_token=NULL", "claimed_at=NULL"]
        if refund_attempt:
            sets.append("attempts=GREATEST(attempts-1,0)")
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            f"UPDATE agent_actions SET {','.join(sets)} "
            "WHERE id=%s AND status='executing' AND attempt_token=%s",
            (*params, action_id, token),
        )
        return c.rowcount == 1


def cancel_open_in(cursor: Any, agent_id: str) -> int:
    """Cancel the agent's rows nothing was sent for, in the caller's transaction."""
    cursor.execute(
        f"UPDATE agent_actions SET status='cancelled',updated_at=NOW() "
        f"WHERE agent_id=%s AND status IN ({_marks(CANCELLABLE)})",
        (agent_id, *CANCELLABLE),
    )
    return cursor.rowcount
