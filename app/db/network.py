"""Worker-network tables: network state, members, sync log, watermarks, conflicts.

Everything here is local to one worker's private database. Nothing in these
tables is ever copied as-is to another worker; the sync engine reads them to
build envelopes and writes them while applying envelopes it received.

Schema is created by :func:`create_schema`, which ``schema_postgres`` calls
for fresh databases and ``database._run_column_migrations`` calls on upgrade
(every statement is idempotent).
"""
from __future__ import annotations

import json
import logging
import math
import os
from array import array
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from app.db.base import (background_database_work, fetch_dicts, get_db, row_to_dict, rows_to_list,
                         utc_now_iso as _now)

logger = logging.getLogger(__name__)

CONFLICT_RETENTION_DAYS = 30
LANE_SETTINGS = "settings"
LANE_HISTORY = "history"


def _json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str)


def _load(value: Any, default=None):
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

def drop_legacy_sync_ops_index(cursor) -> bool:
    """Best-effort index retirement; busy shared databases retry on next boot."""
    import psycopg2

    if not isinstance(cursor, psycopg2.extensions.cursor):
        cursor.execute("DROP INDEX IF EXISTS idx_sync_ops_record")
        return True
    cursor.execute("SELECT to_regclass('idx_sync_ops_record') AS name")
    if cursor.fetchone()["name"] is None:
        return True
    from app.db.base import execute_savepoint
    execute_savepoint(cursor, "SAVEPOINT sp_sync_ops_record_index")
    try:
        cursor.execute("SHOW lock_timeout")
        previous = cursor.fetchone()["lock_timeout"]
        cursor.execute("SET LOCAL lock_timeout = '1s'")
        cursor.execute("DROP INDEX IF EXISTS idx_sync_ops_record")
        cursor.execute("SELECT set_config('lock_timeout', %s, true)", (previous,))
    except (psycopg2.errors.LockNotAvailable, psycopg2.errors.DeadlockDetected):
        execute_savepoint(cursor, "ROLLBACK TO SAVEPOINT sp_sync_ops_record_index")
        logger.warning("Deferring legacy sync-op index removal until next boot: table busy")
        return False
    except Exception:
        execute_savepoint(cursor, "ROLLBACK TO SAVEPOINT sp_sync_ops_record_index")
        raise
    finally:
        execute_savepoint(cursor, "RELEASE SAVEPOINT sp_sync_ops_record_index")
    return True


def create_handoff_history_schema(cursor) -> None:
    # Private, unindexed import staging: bounded commits must not expose a
    # half-installed mirror. Published atomically with the receiver's owner row.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS handoff_history_chunks (
            token TEXT NOT NULL,
            session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
            sdk_session_id TEXT,
            table_name TEXT NOT NULL,
            batch_no INTEGER NOT NULL,
            rows JSONB NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (token, table_name, batch_no)
        )
    """)


def create_schema(cursor) -> None:
    # Owner-produced display state only: never runner leases or executable work.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS network_session_runtime (
            session_id TEXT PRIMARY KEY,
            owner_device_id TEXT NOT NULL,
            state TEXT NOT NULL,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS network_state (
            id INTEGER PRIMARY KEY DEFAULT 1,
            network_id TEXT NOT NULL,
            name TEXT,
            founder_device_id TEXT NOT NULL,
            generation INTEGER NOT NULL DEFAULT 0,
            key_version INTEGER NOT NULL DEFAULT 1,
            clock BIGINT NOT NULL DEFAULT 0,
            bootstrap_state TEXT NOT NULL DEFAULT 'ready',
            keyring JSONB NOT NULL DEFAULT '{}',
            recovery JSONB,
            hub JSONB,
            legacy_instance_map JSONB NOT NULL DEFAULT '{}',
            created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
            CHECK (id = 1)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS network_members (
            device_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'worker',
            platform TEXT,
            signing_public TEXT NOT NULL,
            encryption_public TEXT NOT NULL,
            generation INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'active',
            last_seq_accepted BIGINT,
            last_incarnation_accepted INTEGER,
            incarnation INTEGER NOT NULL DEFAULT 1,
            capabilities JSONB NOT NULL DEFAULT '{}',
            endpoints JSONB NOT NULL DEFAULT '[]',
            version TEXT,
            legacy_instance_id TEXT,
            last_seen TIMESTAMP WITH TIME ZONE,
            added_by TEXT,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        )
    """)
    # Local evidence only: never included in join snapshots or scanned into sync.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS network_instance_aliases (
            device_id TEXT PRIMARY KEY,
            instance_id TEXT NOT NULL
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS network_membership_records (
            id TEXT PRIMARY KEY,
            record JSONB NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS sync_ops (
            ingest_id BIGSERIAL PRIMARY KEY,
            origin_device_id TEXT NOT NULL,
            incarnation INTEGER NOT NULL,
            seq BIGINT NOT NULL,
            collection TEXT NOT NULL,
            record_id TEXT NOT NULL,
            op TEXT NOT NULL,
            clock BIGINT NOT NULL,
            lane TEXT NOT NULL DEFAULT 'settings',
            envelope JSONB NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
            UNIQUE (origin_device_id, incarnation, seq)
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_sync_ops_record_ingest ON sync_ops(collection, record_id, ingest_id)")
    # The covering index also serves its leading (collection, record_id) prefix.
    # This migration is transactional; do not wait indefinitely for its lock.
    drop_legacy_sync_ops_index(cursor)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS sync_records (
            collection TEXT NOT NULL,
            record_id TEXT NOT NULL,
            clock BIGINT NOT NULL,
            origin_device_id TEXT NOT NULL,
            content_hash TEXT NOT NULL DEFAULT '',
            deleted BOOLEAN NOT NULL DEFAULT FALSE,
            order_seq BIGINT,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
            PRIMARY KEY (collection, record_id)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS sync_watermarks (
            origin_device_id TEXT NOT NULL,
            incarnation INTEGER NOT NULL,
            last_seq BIGINT NOT NULL DEFAULT 0,
            min_retained_seq BIGINT NOT NULL DEFAULT 1,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
            PRIMARY KEY (origin_device_id, incarnation)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS sync_pending (
            origin_device_id TEXT NOT NULL,
            incarnation INTEGER NOT NULL,
            seq BIGINT NOT NULL,
            envelope JSONB NOT NULL,
            received_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
            PRIMARY KEY (origin_device_id, incarnation, seq)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS sync_conflicts (
            id BIGSERIAL PRIMARY KEY,
            collection TEXT NOT NULL,
            record_id TEXT NOT NULL,
            losing_clock BIGINT NOT NULL,
            losing_device_id TEXT NOT NULL,
            losing_record JSONB,
            winning_clock BIGINT NOT NULL,
            winning_device_id TEXT NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
            expires_at TIMESTAMP WITH TIME ZONE NOT NULL
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_sync_conflicts_version "
                   "ON sync_conflicts(collection, record_id, losing_clock)")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS sync_peers (
            device_id TEXT PRIMARY KEY,
            base_url TEXT,
            delivered_incarnation INTEGER NOT NULL DEFAULT 0,
            delivered_seq BIGINT NOT NULL DEFAULT 0,
            last_contact TIMESTAMP WITH TIME ZONE,
            last_error TEXT,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS network_joins (
            id TEXT PRIMARY KEY,
            role TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            device_id TEXT,
            name TEXT,
            platform TEXT,
            signing_public TEXT,
            encryption_public TEXT,
            fingerprint TEXT,
            grant_id TEXT,
            poll_secret_hash TEXT,
            endpoint_url TEXT,
            inviter_fingerprint TEXT,
            legacy_instance_id TEXT,
            response JSONB,
            error TEXT,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
            expires_at TIMESTAMP WITH TIME ZONE
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS network_plugins_desired (
            id TEXT PRIMARY KEY,
            version TEXT,
            enabled BOOLEAN NOT NULL DEFAULT TRUE,
            config JSONB NOT NULL DEFAULT '{}',
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS network_memory_records (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            scope TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL DEFAULT '',
            content_hash TEXT NOT NULL DEFAULT '',
            deleted BOOLEAN NOT NULL DEFAULT FALSE,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS network_session_active (
            session_id TEXT PRIMARY KEY,
            is_active BOOLEAN NOT NULL,
            local_pending BOOLEAN NOT NULL DEFAULT FALSE,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
            -- Canonical ISO-8601 UTC wake time of a snoozed (settled) chat, as
            -- signed. TEXT so the signed spelling round-trips unchanged.
            snoozed_until TEXT
        )
    """)
    # A chat this worker deleted as its owner (#1308): incoming sync never
    # recreates it, and its tombstone is owed while the chat's sync record
    # here is live (``owed_session_tombstones``). ``network_id`` is the
    # network that authorized it: a fact of a network this worker has since
    # left is ignored and pruned.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS network_session_deletions (
            session_id TEXT PRIMARY KEY,
            network_id TEXT NOT NULL DEFAULT '',
            deleted_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS network_catalog_cursors (
            session_id TEXT PRIMARY KEY,
            published_seq BIGINT NOT NULL DEFAULT 0,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS network_member_names (
            device_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS network_presence (
            device_id TEXT PRIMARY KEY,
            endpoints JSONB NOT NULL DEFAULT '[]',
            capabilities JSONB NOT NULL DEFAULT '{}',
            version TEXT,
            source_revision TEXT,
            platform TEXT,
            incarnation INTEGER NOT NULL DEFAULT 1,
            instance_id TEXT,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        )
    """)
    # Transcripts still to copy after a first copy that left them out (see
    # ``app.network.transcripts``): one row per session, newest first, with
    # the last event seq copied so an interrupted copy resumes there.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS network_transcript_backfill (
            session_id TEXT PRIMARY KEY,
            priority BIGINT NOT NULL DEFAULT 0,
            after_seq BIGINT NOT NULL DEFAULT 0,
            done BOOLEAN NOT NULL DEFAULT FALSE,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        )
    """)
    # The copy those rows belong to: who sent it and the watermarks it was
    # taken at. A source must hold at least these before it may fill a gap.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS network_transcript_backfill_state (
            id INTEGER PRIMARY KEY DEFAULT 1,
            publisher TEXT NOT NULL,
            floor JSONB NOT NULL DEFAULT '{}',
            generation BIGINT NOT NULL DEFAULT 1,
            stalled_since BIGINT,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
            CHECK (id = 1)
        )
    """)
    # Mirrored transcripts the merged-delta rule could not reconcile (#1278):
    # the held rows are kept until the owner's whole log replaces them.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS network_transcript_repairs (
            session_id TEXT PRIMARY KEY,
            reason TEXT NOT NULL DEFAULT '',
            token TEXT NOT NULL DEFAULT '',
            attempts INTEGER NOT NULL DEFAULT 0,
            not_before BIGINT NOT NULL DEFAULT 0,
            marked_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS sync_blobs (
            hash TEXT PRIMARY KEY,
            size BIGINT NOT NULL DEFAULT 0,
            present BOOLEAN NOT NULL DEFAULT FALSE,
            holders JSONB NOT NULL DEFAULT '[]',
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        )
    """)
    _ensure_columns(cursor)


def _ensure_columns(cursor) -> None:
    """Additive columns for databases created before they existed (idempotent).

    PostgreSQL does this natively and in whatever schema ``search_path``
    names; the SQLite shim has no ``IF NOT EXISTS`` for columns, so it asks
    the catalog first.
    """
    additive = (("network_members", "token_binding_required", "BOOLEAN NOT NULL DEFAULT FALSE"),
                ("network_members", "last_incarnation_accepted", "INTEGER"),
                ("network_presence", "instance_id", "TEXT"),
                ("network_presence", "source_revision", "TEXT"),
                ("network_session_active", "local_revision", "BIGINT NOT NULL DEFAULT 0"),
                ("network_session_active", "local_revision_epoch", "TEXT NOT NULL DEFAULT ''"),
                ("network_session_active", "snoozed_until", "TEXT"),
                ("sync_records", "quorum_free_hash", "TEXT"),
                ("network_transcript_backfill_state", "generation", "BIGINT NOT NULL DEFAULT 1"),
                ("network_transcript_backfill_state", "stalled_since", "BIGINT"))
    if type(cursor).__module__.startswith("psycopg2"):
        for table, column, kind in additive:
            cursor.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {kind}")
        return
    from app.db.base import column_exists
    for table, column, kind in additive:
        if not column_exists(cursor, table, column):
            cursor.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")


# ---------------------------------------------------------------------------
# Network state
# ---------------------------------------------------------------------------

def _state_row(row) -> Optional[dict]:
    if not row:
        return None
    state = row_to_dict(row)
    for key in ("keyring", "recovery", "hub", "legacy_instance_map"):
        state[key] = _load(state.get(key), {} if key != "recovery" and key != "hub" else None)
    return state


def get_state(_conn=None) -> Optional[dict]:
    if _conn is not None:
        cursor = _conn.cursor()
        cursor.execute("SELECT * FROM network_state WHERE id = 1")
        return _state_row(cursor.fetchone())
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM network_state WHERE id = 1")
        return _state_row(cursor.fetchone())


def create_state(*, network_id: str, name: Optional[str], founder_device_id: str, keyring: Dict[str, Any],
                 bootstrap_state: str = "ready", generation: int = 0, key_version: int = 1,
                 legacy_instance_map: Optional[Dict[str, str]] = None, _conn=None) -> dict:
    sql = """INSERT INTO network_state (id, network_id, name, founder_device_id, generation, key_version, clock,
                                        bootstrap_state, keyring, legacy_instance_map, created_at, updated_at)
             VALUES (1, %s, %s, %s, %s, %s, 0, %s, %s, %s, %s, %s)
             ON CONFLICT (id) DO NOTHING"""
    now = _now()
    params = (network_id, name, founder_device_id, generation, key_version, bootstrap_state, _json(keyring),
              _json(legacy_instance_map or {}), now, now)
    if _conn is not None:
        _conn.cursor().execute(sql, params)
        return get_state(_conn)
    with get_db() as conn:
        conn.cursor().execute(sql, params)
    return get_state()


def update_state(_conn=None, **fields) -> Optional[dict]:
    if not fields:
        return get_state(_conn)
    sets, params = [], []
    for key, value in fields.items():
        if key not in ("name", "generation", "key_version", "clock", "bootstrap_state", "keyring", "recovery",
                       "hub", "legacy_instance_map", "founder_device_id"):
            raise ValueError("Unknown network_state field: " + key)
        if key in ("keyring", "recovery", "hub", "legacy_instance_map"):
            value = None if value is None else _json(value)
        sets.append(f"{key} = %s")
        params.append(value)
    sets.append("updated_at = %s")
    params.append(_now())
    sql = "UPDATE network_state SET " + ", ".join(sets) + " WHERE id = 1"
    if _conn is not None:
        _conn.cursor().execute(sql, tuple(params))
        return get_state(_conn)
    with get_db() as conn:
        conn.cursor().execute(sql, tuple(params))
    return get_state()


def delete_state(_conn=None) -> None:
    sql = "DELETE FROM network_state WHERE id = 1"
    if _conn is not None:
        _conn.cursor().execute(sql)
        return
    with get_db() as conn:
        conn.cursor().execute(sql)


def lock_state(cursor) -> Optional[dict]:
    """Row-lock the state for a clock or sequence bump (the shim ignores FOR UPDATE)."""
    cursor.execute("SELECT * FROM network_state WHERE id = 1 FOR UPDATE")
    return _state_row(cursor.fetchone())


def bump_clock(cursor, observed: int = 0) -> int:
    """Lamport tick: max(local, observed) + 1, persisted."""
    # One round trip: this runs once per published op.
    cursor.execute("UPDATE network_state SET clock = CASE WHEN clock > %s THEN clock ELSE %s END + 1 WHERE id = 1 "
                   "RETURNING clock", (observed, observed))
    row = cursor.fetchone()
    return int(row["clock"]) if row else 0


def observe_clock(cursor, observed: int) -> None:
    cursor.execute("UPDATE network_state SET clock = CASE WHEN clock > %s THEN clock ELSE %s END WHERE id = 1",
                   (observed, observed))


# ---------------------------------------------------------------------------
# Members
# ---------------------------------------------------------------------------

def _member_row(row) -> Optional[dict]:
    if not row:
        return None
    member = row_to_dict(row)
    shared_name = member.pop("shared_name", None)
    if shared_name is not None:
        member["name"] = shared_name
    member["capabilities"] = _load(member.get("capabilities"), {}) or {}
    member["endpoints"] = _load(member.get("endpoints"), []) or []
    return member


def upsert_member(*, device_id: str, name: str, kind: str, signing_public: str, encryption_public: str,
                  generation: int, status: str = "active", platform: Optional[str] = None,
                  added_by: Optional[str] = None, legacy_instance_id: Optional[str] = None,
                  last_seq_accepted: Optional[int] = None, last_incarnation_accepted: Optional[int] = None,
                  _conn=None) -> dict:
    sql = """INSERT INTO network_members (device_id, name, kind, platform, signing_public, encryption_public,
                                          generation, status, last_seq_accepted, last_incarnation_accepted,
                                          legacy_instance_id, added_by, created_at, updated_at)
             VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
             ON CONFLICT (device_id) DO UPDATE SET
                 name = EXCLUDED.name, kind = EXCLUDED.kind,
                 platform = COALESCE(EXCLUDED.platform, network_members.platform),
                 signing_public = EXCLUDED.signing_public, encryption_public = EXCLUDED.encryption_public,
                 generation = EXCLUDED.generation, status = EXCLUDED.status,
                 last_seq_accepted = EXCLUDED.last_seq_accepted,
                 last_incarnation_accepted = EXCLUDED.last_incarnation_accepted,
                 legacy_instance_id = COALESCE(EXCLUDED.legacy_instance_id, network_members.legacy_instance_id),
                 added_by = COALESCE(EXCLUDED.added_by, network_members.added_by),
                 updated_at = EXCLUDED.updated_at"""
    now = _now()
    params = (device_id, name, kind, platform, signing_public, encryption_public, generation, status,
              last_seq_accepted, last_incarnation_accepted, legacy_instance_id, added_by, now, now)
    if _conn is not None:
        _conn.cursor().execute(sql, params)
        return get_member(device_id, _conn=_conn)
    with get_db() as conn:
        conn.cursor().execute(sql, params)
    return get_member(device_id)


def get_member(device_id: str, _conn=None) -> Optional[dict]:
    sql = ("SELECT m.*, n.name AS shared_name FROM network_members m "
           "LEFT JOIN network_member_names n ON n.device_id = m.device_id WHERE m.device_id = %s")
    if _conn is not None:
        cursor = _conn.cursor()
        cursor.execute(sql, (device_id,))
        return _member_row(cursor.fetchone())
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(sql, (device_id,))
        return _member_row(cursor.fetchone())


def list_members(_conn=None, *, include_revoked: bool = True) -> List[dict]:
    sql = ("SELECT m.*, n.name AS shared_name FROM network_members m "
           "LEFT JOIN network_member_names n ON n.device_id = m.device_id"
           + ("" if include_revoked else " WHERE m.status = 'active'")
           + " ORDER BY m.created_at, m.device_id")
    if _conn is not None:
        cursor = _conn.cursor()
        cursor.execute(sql)
        return [_member_row(r) for r in cursor.fetchall()]
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(sql)
        return [_member_row(r) for r in cursor.fetchall()]


# ``last_seen`` is shown in the worker list and nothing reads it for decisions.
MEMBER_SEEN_REFRESH_SECONDS = 60
MEMBER_HEARTBEAT_LOCK_MS = 500


def touch_member(device_id: str, *, capabilities: Optional[dict] = None, endpoints: Optional[list] = None,
                 version: Optional[str] = None, incarnation: Optional[int] = None, name: Optional[str] = None,
                 platform: Optional[str] = None, heartbeat: bool = False, _conn=None) -> bool:
    """Record that a member was heard from and what it said about itself.

    The row is rewritten only when a described value changed or ``last_seen``
    is older than ``MEMBER_SEEN_REFRESH_SECONDS``. Peers call this on every
    exchange with the same description, and an unconditional write took the
    row lock and rewrote both JSON columns each time.

    ``heartbeat`` is for callers whose own work does not depend on the write
    (an exchange, a token issue): it waits ``MEMBER_HEARTBEAT_LOCK_MS`` for a
    busy row instead of the session default, then gives up and returns False.
    The next contact repeats the same description.
    """
    sets = ["last_seen = %s", "updated_at = %s"]
    now = _now()
    params: List[Any] = [now, now]
    changed = ["last_seen IS NULL", "last_seen < %s"]
    stale = datetime.now(timezone.utc) - timedelta(seconds=MEMBER_SEEN_REFRESH_SECONDS)
    conditions: List[Any] = [stale.isoformat()]

    def describe(column: str, value: Any, cast: str = "") -> None:
        sets.append(f"{column} = %s")
        params.append(value)
        changed.append(f"{column} IS DISTINCT FROM %s{cast}")
        conditions.append(value)

    if capabilities is not None:
        describe("capabilities", _json(capabilities), "::jsonb")
    if endpoints is not None:
        describe("endpoints", _json(endpoints), "::jsonb")
    if version is not None:
        describe("version", version)
    if incarnation is not None:
        describe("incarnation", incarnation)
    if name:
        describe("name", name)
    if platform:
        describe("platform", platform)
    sql = ("UPDATE network_members SET " + ", ".join(sets) + " WHERE device_id = %s AND ("
           + " OR ".join(changed) + ")")
    values = (*params, device_id, *conditions)
    if _conn is not None:
        _conn.cursor().execute(sql, values)
        return True
    if not heartbeat:
        with get_db() as conn:
            conn.cursor().execute(sql, values)
        return True
    import psycopg2
    try:
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute(f"SET LOCAL lock_timeout = '{MEMBER_HEARTBEAT_LOCK_MS}ms'")
            cursor.execute(sql, values)
        return True
    except psycopg2.errors.LockNotAvailable:
        logger.debug("Member %s is being updated elsewhere; skipping this heartbeat", device_id)
        return False


def pin_token_binding(device_id: str, signing_public: str) -> bool:
    """Local monotonic evidence; never accepted by upsert/touch or snapshot import.

    Device ids identify signing keys. Re-enrollment/revocation of the same id
    preserves the pin; a new identity starts unpinned. Network reset deletes it.
    Call only after verifying a bound proof or a signed capability statement.

    Both sides call this on every exchange. A row already pinned is left
    alone: rewriting it each time cost a row lock and a durable commit per
    exchange. Returns True when this call set the pin.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE network_members SET token_binding_required = TRUE "
            "WHERE device_id = %s AND signing_public = %s AND status = 'active' "
            "AND token_binding_required IS NOT TRUE",
            (device_id, signing_public))
        return cursor.rowcount > 0


def rename_member(device_id: str, name: str) -> Optional[dict]:
    """Persist a display-name edit and its signed sync operation together."""
    from app.network import engine

    with get_db() as conn:
        cursor = conn.cursor()
        # network_state before the name row, the order an incoming apply
        # takes them; engine.record below would otherwise wait for it holding it.
        lock_state(cursor)
        cursor.execute("UPDATE network_members SET name = %s, updated_at = %s WHERE device_id = %s",
                       (name, _now(), device_id))
        if not cursor.rowcount:
            return None
        row = {"device_id": device_id, "name": name, "updated_at": _now()}
        cursor.execute("""INSERT INTO network_member_names (device_id, name, updated_at) VALUES (%s, %s, %s)
                          ON CONFLICT (device_id) DO UPDATE SET name = EXCLUDED.name, updated_at = EXCLUDED.updated_at""",
                       (device_id, name, row["updated_at"]))
        engine.record(cursor, "member_names", device_id, row)
    engine.kick()
    return get_member(device_id)


# ---------------------------------------------------------------------------
# Membership records (the synced collection's local table)
# ---------------------------------------------------------------------------

def put_membership_record(record_id: str, record: dict, _conn=None) -> None:
    sql = """INSERT INTO network_membership_records (id, record, created_at) VALUES (%s, %s, %s)
             ON CONFLICT (id) DO UPDATE SET record = EXCLUDED.record"""
    params = (record_id, _json(record), _now())
    if _conn is not None:
        _conn.cursor().execute(sql, params)
        return
    with get_db() as conn:
        conn.cursor().execute(sql, params)


def list_membership_records(_conn=None) -> List[dict]:
    sql = "SELECT id, record, created_at FROM network_membership_records ORDER BY created_at, id"
    def _rows(cursor):
        cursor.execute(sql)
        out = []
        for row in cursor.fetchall():
            item = row_to_dict(row)
            item["record"] = _load(item.get("record"), {})
            out.append(item)
        # Catch-up arrival times (or tied host timestamps) are not trust-chain
        # order. Certificates must precede the generations they authorize.
        out.sort(key=lambda item: int(item["record"].get("generation", 0)))
        return out
    if _conn is not None:
        return _rows(_conn.cursor())
    with get_db() as conn:
        return _rows(conn.cursor())


# ---------------------------------------------------------------------------
# Sync ops log
# ---------------------------------------------------------------------------

def next_origin_seq(cursor, device_id: str, incarnation: int) -> int:
    # ORDER BY ... LIMIT 1, not MAX(seq): while a stream grows faster than
    # autovacuum re-analyzes (a first publish of a large backlog), PostgreSQL
    # can plan MAX as an aggregate over the whole stream, one heap fetch per
    # op, for every op it allocates (#1978). This form always reads one entry.
    cursor.execute("SELECT seq AS s FROM sync_ops WHERE origin_device_id = %s AND incarnation = %s "
                   "ORDER BY seq DESC LIMIT 1", (device_id, incarnation))
    row = cursor.fetchone()
    current = row["s"] if row and row["s"] is not None else 0
    return int(current) + 1


def insert_op(cursor, env: dict, lane: str) -> bool:
    cursor.execute(
        """INSERT INTO sync_ops (origin_device_id, incarnation, seq, collection, record_id, op, clock, lane, envelope, created_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (origin_device_id, incarnation, seq) DO NOTHING""",
        (env["origin_device_id"], env["origin_incarnation"], env["origin_seq"], env["collection"], env["record_id"],
         env["op"], env["clock"], lane, _json(env), _now()))
    return bool(cursor.rowcount)


# Most retained logs have many operations per origin/incarnation. Seek between
# streams in the existing unique index, then read each stream's last entry.
# Bound the walk: an unusually wide log falls back to the aggregate instead of
# doing an unbounded number of index probes. No separately maintained head can
# drift from the log after pruning, restore, rollback or direct maintenance.
HEAD_PROBE_LIMIT = 256
_LOG_HEADS_QUERY = """
    WITH RECURSIVE sync_streams(origin_device_id, incarnation, depth) AS (
        SELECT origin_device_id, incarnation, 1
        FROM (SELECT origin_device_id, incarnation FROM sync_ops
              ORDER BY origin_device_id, incarnation LIMIT 1) first_stream
        UNION ALL
        SELECT
            (SELECT op.origin_device_id FROM sync_ops op
             WHERE (op.origin_device_id, op.incarnation) > (previous.origin_device_id, previous.incarnation)
             ORDER BY op.origin_device_id, op.incarnation LIMIT 1),
            (SELECT op.incarnation FROM sync_ops op
             WHERE (op.origin_device_id, op.incarnation) > (previous.origin_device_id, previous.incarnation)
             ORDER BY op.origin_device_id, op.incarnation LIMIT 1),
            previous.depth + 1
        FROM sync_streams previous
        WHERE previous.origin_device_id IS NOT NULL AND previous.depth < %s
    )
    SELECT origin_device_id, incarnation,
           (SELECT MAX(seq) FROM sync_ops op
            WHERE op.origin_device_id = sync_streams.origin_device_id
              AND op.incarnation = sync_streams.incarnation) AS s,
           FALSE AS is_applied
    FROM sync_streams WHERE origin_device_id IS NOT NULL
"""
_APPLIED_WATERMARKS_UNION = """
    UNION ALL
    SELECT origin_device_id, incarnation, last_seq AS s, TRUE AS is_applied FROM sync_watermarks
"""


def _log_heads(cursor, *, include_applied: bool = False) -> list[dict]:
    # One frontier read for exchange; retention still needs raw log anchors only.
    applied = _APPLIED_WATERMARKS_UNION if include_applied else ""
    cursor.execute(_LOG_HEADS_QUERY + applied, (HEAD_PROBE_LIMIT,))
    rows = cursor.fetchall()
    stream_count = sum(not row["is_applied"] for row in rows) if include_applied else len(rows)
    if stream_count >= HEAD_PROBE_LIMIT:
        # The bounded probe may not have reached the final stream. Re-read a
        # complete frontier in one statement, never advertise a partial one.
        cursor.execute("SELECT origin_device_id, incarnation, MAX(seq) AS s, FALSE AS is_applied "
                       "FROM sync_ops GROUP BY origin_device_id, incarnation " + applied)
        rows = cursor.fetchall()
    return rows


def _canonical_incarnation(key: Any) -> Optional[int]:
    """A peer-advertised incarnation key as an int, or None if it is not one.

    Only the forms the seq lookup in :func:`ops_since` matches count: a plain
    int or its exact decimal string. ``"02"`` or ``"²"`` must not hide a tail.
    """
    if isinstance(key, bool):
        return None
    if isinstance(key, int):
        return key if key >= 0 else None
    if isinstance(key, str) and key.isascii() and key.isdigit() and str(int(key)) == key:
        return int(key)
    return None


def ops_since(watermarks: Dict[str, Dict[str, int]], *, limit: int = 500, lane: Optional[str] = None,
              exclude_origin: Optional[str] = None, _conn=None,
              _heads: Optional[Dict[str, Dict[str, int]]] = None) -> List[dict]:
    """Ops the caller lacks: per origin/incarnation, everything past its watermark.

    ``watermarks`` is ``{origin_device_id: {incarnation: last_seq}}``. Origins
    the caller has never seen come back from seq 1. Results are ordered per
    origin by (incarnation, seq) so the receiver can apply them in order.

    The budget is shared fairly: every lagging stream first gets an equal
    slice, then the leftovers go to streams that still have more. Handing the
    whole budget to the first stream let one stream the receiver cannot apply
    yet (a child whose parent comes from another origin) be resent forever
    while the parent's stream never got a turn. Each stream's slice is still
    a contiguous prefix past the caller's watermark.
    """
    def _fetch(cursor, origin: str, incarnation: int, after: int, head: int, count: int) -> List[dict]:
        # A concurrent append belongs to the next exchange, not beyond
        # the frontier advertised with this batch.
        params: List[Any] = [origin, incarnation, after, head]
        sql = ("SELECT seq, envelope FROM sync_ops WHERE origin_device_id = %s AND incarnation = %s "
               "AND seq > %s AND seq <= %s")
        if lane:
            sql += " AND lane = %s"
            params.append(lane)
        sql += " ORDER BY seq LIMIT %s"
        params.append(count)
        cursor.execute(sql, tuple(params))
        return [dict(r) for r in cursor.fetchall()]

    def _query(cursor):
        if _heads is None:
            streams = sorted((r["origin_device_id"], int(r["incarnation"]), int(r["s"]))
                             for r in _log_heads(cursor))
        else:
            streams = sorted((origin, int(inc), int(head))
                             for origin, incarnations in _heads.items() for inc, head in incarnations.items())
        # Once the caller holds a later incarnation of an origin (it restarted
        # from a backup), it refuses every earlier one for good ("stale
        # incarnation" in ``engine.apply_envelope``) and its watermark there
        # never moves: that tail came back on every exchange. The caller's own
        # streams keep their own rule below.
        newest = {origin: max((n for n in map(_canonical_incarnation, held or {}) if n is not None), default=0)
                  for origin, held in watermarks.items()}
        streams = [(origin, incarnation, head) for origin, incarnation, head in streams
                   if origin == exclude_origin or incarnation >= newest.get(origin, 0)]
        lagging = []
        for origin, incarnation, head in streams:
            if origin == exclude_origin:
                continue
            last = int((watermarks.get(origin) or {}).get(str(incarnation), (watermarks.get(origin) or {}).get(incarnation, 0)) or 0)
            if last < head:
                lagging.append((origin, incarnation, last, head))
        if not lagging or limit <= 0:
            return []
        share = max(1, limit // len(lagging))
        remaining = limit
        picked: List[List[dict]] = []
        for origin, incarnation, last, head in lagging:
            if remaining <= 0:
                picked.append([])
                continue
            rows = _fetch(cursor, origin, incarnation, last, head, min(remaining, share))
            remaining -= len(rows)
            picked.append(rows)
        for index, (origin, incarnation, last, head) in enumerate(lagging):
            if remaining <= 0:
                break
            rows = picked[index]
            if len(rows) < share:
                continue  # this stream had no more to give
            more = _fetch(cursor, origin, incarnation, int(rows[-1]["seq"]), head, remaining)
            remaining -= len(more)
            rows.extend(more)
        return [_load(r["envelope"], {}) for rows in picked for r in rows]
    if _conn is not None:
        return _query(_conn.cursor())
    with get_db() as conn:
        return _query(conn.cursor())


def stream_clocks(watermarks: Dict[str, Dict[str, int]]) -> Dict[str, Dict[str, int]]:
    """The clock of the newest op this worker's log holds at or below each watermark.

    A stream's clock grows with its seq, so a peer whose own log has gaps can
    still tell which records changed past it (``changed_since``). A stream
    adopted from a copy may hold no op yet: it is left out.
    """
    clocks: Dict[str, Dict[str, int]] = {}
    with get_db() as conn:
        cursor = conn.cursor()
        for origin, streams in (watermarks or {}).items():
            for incarnation, last in (streams or {}).items():
                clock = _clock_at(cursor, origin, int(incarnation), int(last))
                if clock:
                    clocks.setdefault(origin, {})[str(incarnation)] = clock
    return clocks


def _clock_at(cursor, origin: str, incarnation: int, last: int) -> int:
    cursor.execute("SELECT clock FROM sync_ops WHERE origin_device_id = %s AND incarnation = %s AND seq <= %s "
                   "ORDER BY seq DESC LIMIT 1", (origin, incarnation, last))
    row = cursor.fetchone()
    return int(row["clock"]) if row else 0


def changed_since(cursor, watermarks: Dict[str, Dict[str, int]], *, heads: Dict[str, Dict[str, int]],
                  clocks: Optional[Dict[str, Dict[str, int]]] = None,
                  ) -> Tuple[Dict[str, set], Dict[str, array]]:
    """What changed past ``watermarks`` up to ``heads``: ``(records, transcripts)``.

    ``records`` is ``{collection: record ids}`` without transcript events;
    ``transcripts`` is ``{session id: its changed event seqs, ascending}``,
    deletions included. A stream whose ops are all still in the log is read
    from it. One with a gap (pruned, compacted, or adopted from a copy) is
    read from the current records instead: an op past the caller's position
    left a version with a later clock of that origin, or lost to a version
    that did. The caller names its position by clock (``stream_clocks``);
    without one the answer is only wider than needed, never short.
    """
    records: Dict[str, set] = {}
    events: Dict[str, set] = {}

    def collect(table: str, where: str, params: tuple) -> None:
        cursor.execute(f"SELECT DISTINCT collection, record_id FROM {table} WHERE {where} "
                       "AND collection <> 'session_events'", params)
        for row in cursor.fetchall():
            records.setdefault(row["collection"], set()).add(row["record_id"])
        for session_id, seqs in _event_seqs(cursor, table, where, params):
            events.setdefault(session_id, set()).update(seqs)

    gaps: Dict[str, int] = {}  # origin -> clock its changed records are above
    for origin, streams in heads.items():
        for incarnation, head in streams.items():
            last = int((watermarks.get(origin) or {}).get(str(incarnation), 0))
            if last >= int(head):
                continue
            where = "origin_device_id = %s AND incarnation = %s AND seq > %s AND seq <= %s"
            params: tuple = (origin, int(incarnation), last, int(head))
            cursor.execute(f"SELECT COUNT(*) AS n FROM sync_ops WHERE {where}", params)
            if int(cursor.fetchone()["n"]) == int(head) - last:
                collect("sync_ops", where, params)
                continue
            known = int(((clocks or {}).get(origin) or {}).get(str(incarnation), 0))
            known = max(known, _clock_at(cursor, origin, int(incarnation), last))
            gaps[origin] = min(known, gaps.get(origin, known))
    if gaps:
        # All in one scan: no index serves this, and the table can be large.
        collect("sync_records", "(" + " OR ".join(["(origin_device_id = %s AND clock > %s)"] * len(gaps)) + ")",
                tuple(value for gap in gaps.items() for value in gap))
    return records, {session_id: array("q", sorted(seqs)) for session_id, seqs in events.items()}


def _event_seqs(cursor, table: str, where: str, params: tuple) -> List[Tuple[str, List[int]]]:
    if type(cursor).__module__.startswith("psycopg2"):
        # Grouped in the database: a long absence is hundreds of thousands of events.
        cursor.execute(
            "SELECT split_part(record_id, '|', 1) AS session_id, "
            "array_agg(DISTINCT split_part(record_id, '|', 2)::bigint) AS seqs "
            f"FROM {table} WHERE {where} AND collection = 'session_events' "
            "AND split_part(record_id, '|', 2) ~ '^[0-9]{1,18}$' GROUP BY 1", params)
        return [(row["session_id"], row["seqs"]) for row in cursor.fetchall()]
    cursor.execute(f"SELECT record_id FROM {table} WHERE {where} AND collection = 'session_events'", params)
    found: Dict[str, List[int]] = {}
    for row in cursor.fetchall():
        session_id, _, seq = row["record_id"].partition("|")
        if seq.isdigit():
            found.setdefault(session_id, []).append(int(seq))
    return list(found.items())


def takable_streams(watermarks: Dict[str, Dict[str, int]], heads: Dict[str, Dict[str, int]],
                    recipient: Optional[str]) -> Dict[str, Dict[str, int]]:
    """The streams of ``heads`` that ``recipient``, at ``watermarks``, may still take.

    Not its own, and none of an incarnation older than the newest it knows:
    those are refused for good (``ops_since``). They are no gap to fill, and
    it must not come to claim their operations either.
    """
    streams: Dict[str, Dict[str, int]] = {}
    for origin, incarnations in heads.items():
        if origin != recipient:
            newest = max((n for n in map(_canonical_incarnation, watermarks.get(origin) or {}) if n is not None),
                         default=0)
            streams[origin] = {str(inc): int(head) for inc, head in incarnations.items() if int(inc) >= newest}
    return streams


def recreated_agents(cursor, watermarks: Dict[str, Dict[str, int]], *, heads: Dict[str, Dict[str, int]]) -> Dict[str, dict]:
    """``{agent id: its deletion}`` for those created anew since, among the operations past ``watermarks``."""
    deleted: Dict[str, dict] = {}
    for origin, streams in heads.items():
        for incarnation, head in streams.items():
            last = int((watermarks.get(origin) or {}).get(str(incarnation), 0))
            if last < int(head):
                cursor.execute("SELECT record_id, clock FROM sync_ops WHERE origin_device_id = %s AND incarnation = %s "
                               "AND seq > %s AND seq <= %s AND collection = 'agents' AND op = 'delete'",
                               (origin, int(incarnation), last, int(head)))
                for row in cursor.fetchall():
                    if int(row["clock"]) > deleted.get(row["record_id"], {"clock": 0})["clock"]:
                        deleted[row["record_id"]] = {"clock": int(row["clock"]), "origin_device_id": origin}
    current = records_for_ids(cursor, "agents", sorted(deleted))
    return {agent_id: deleted[agent_id] for agent_id, row in current.items()
            if not row["deleted"] and int(row["clock"]) > deleted[agent_id]["clock"]}


def operations_for_ids(cursor, collection: str, record_ids: List[str]) -> set:
    """Which of ``record_ids`` have a signed operation here."""
    if not record_ids:
        return set()
    cursor.execute("SELECT DISTINCT record_id FROM sync_ops WHERE collection = %s AND record_id IN "
                   f"({', '.join(['%s'] * len(record_ids))})", (collection, *record_ids))
    return {row["record_id"] for row in cursor.fetchall()}


def stream_evidence(cursor, watermarks: Dict[str, Dict[str, int]], *,
                    heads: Dict[str, Dict[str, int]]) -> List[dict]:
    """Signed operations a worker that skips from ``watermarks`` to ``heads`` still needs.

    The newest one held of each stream proves how far it went, should its
    origin be restored from a backup (``transport._check_rollback``). The
    membership ones say where in its stream a device admitted another, which
    a later removal is reconciled against (``membership_ops_after``), and the
    deleted agents are what it tells the next worker (``recreated_agents``).
    """
    envelopes: List[dict] = []
    for origin, streams in heads.items():
        for incarnation, head in streams.items():
            last = int((watermarks.get(origin) or {}).get(str(incarnation), 0))
            if last >= int(head):
                continue
            stream = (origin, int(incarnation), last, int(head))
            where = "WHERE origin_device_id = %s AND incarnation = %s AND seq > %s AND seq <= %s"
            cursor.execute(f"SELECT envelope FROM sync_ops {where} AND (collection = 'membership' OR "
                           "(collection = 'agents' AND op = 'delete')) ORDER BY seq", stream)
            rows = list(cursor.fetchall())
            cursor.execute(f"SELECT envelope FROM sync_ops {where} ORDER BY seq DESC LIMIT 1", stream)
            envelopes += [_load(row["envelope"], {}) for row in rows + list(cursor.fetchall())]
    return envelopes


def ops_after_ingest(ingest_id: int, *, limit: int = 200, _conn=None) -> List[Tuple[int, dict]]:
    def _query(cursor):
        cursor.execute("SELECT ingest_id, envelope FROM sync_ops WHERE ingest_id > %s ORDER BY ingest_id LIMIT %s",
                       (ingest_id, limit))
        return [(int(r["ingest_id"]), _load(r["envelope"], {})) for r in cursor.fetchall()]
    if _conn is not None:
        return _query(_conn.cursor())
    with get_db() as conn:
        return _query(conn.cursor())


def own_watermark(cursor, device_id: str, incarnation: int) -> int:
    return next_origin_seq(cursor, device_id, incarnation) - 1


def local_watermarks(_conn=None) -> Dict[str, Dict[str, int]]:
    """Everything this worker holds, as ``{origin: {incarnation: last_seq}}``.

    Includes our own outbox (from sync_ops) so a peer knows what to skip.
    For received streams the applied watermark is authoritative, even when a
    legacy writer left a larger forwarding-log head. Advertising that head
    would skip the prefix the receiver still needs and stall all later rows.
    """
    def _query(cursor):
        out: Dict[str, Dict[str, int]] = {}
        for row in _log_heads(cursor, include_applied=True):
            bucket = out.setdefault(row["origin_device_id"], {})
            key = str(int(row["incarnation"]))
            if row["is_applied"]:
                bucket[key] = int(row["s"])
            else:
                bucket.setdefault(key, int(row["s"] or 0))
        return out
    if _conn is not None:
        return _query(_conn.cursor())
    with get_db() as conn:
        return _query(conn.cursor())


def count_ops(_conn=None) -> int:
    def _query(cursor):
        cursor.execute("SELECT COUNT(*) AS n FROM sync_ops")
        return int(cursor.fetchone()["n"])
    if _conn is not None:
        return _query(_conn.cursor())
    with get_db() as conn:
        return _query(conn.cursor())


def retention_heads(_conn=None) -> List[dict]:
    """Capture signed stream anchors once for both retention passes."""
    from app.db import retention

    with (nullcontext(_conn) if _conn is not None else get_db()) as conn:
        cur = conn.cursor()
        retention.set_timeout(cur)
        return _log_heads(cur)


@background_database_work
def prune_ops(*, keep_days: int = 30, _conn=None, stop=None, _heads: Optional[List[dict]] = None) -> int:
    """Legacy retention for superseded ops; latest transcript ops are pruned separately.

    Snapshots read sync_records + materialized rows, not these envelopes. Keep
    this conservative rule for other collections; see prune_transcript_ops.
    Every stream-head anchor survives both passes, whatever its collection and
    even if a different origin later superseded the same record.
    """
    if stop is not None and stop.is_set():
        return 0
    heads = retention_heads(_conn) if _heads is None else _heads
    if not heads:
        return 0
    cutoff = (datetime.now(timezone.utc) - timedelta(days=keep_days)).isoformat()
    from app.db.retention import BATCH_SIZE, delete_batches

    protected = ", ".join("(%s, %s, %s)" for _ in heads)
    anchors = tuple(value for h in heads for value in (h["origin_device_id"], h["incarnation"], h["s"]))
    sql = """DELETE FROM sync_ops WHERE ingest_id IN (
                 SELECT o.ingest_id FROM sync_ops o
                 WHERE o.created_at < %s AND o.ingest_id > %s
                   AND (o.origin_device_id, o.incarnation, o.seq) NOT IN (""" + protected + """)
                   AND EXISTS (
                       SELECT 1 FROM sync_ops h WHERE h.origin_device_id = o.origin_device_id
                         AND h.incarnation = o.incarnation AND h.seq > o.seq)
                   AND EXISTS (
                     SELECT 1 FROM sync_ops n
                     WHERE n.collection = o.collection AND n.record_id = o.record_id
                       AND n.ingest_id > o.ingest_id)
                 ORDER BY o.ingest_id LIMIT %s) RETURNING ingest_id"""

    def advance(cursor):
        rows = cursor.fetchall()
        return cutoff, max((r["ingest_id"] for r in rows), default=0), *anchors, BATCH_SIZE

    return delete_batches(sql, (cutoff, 0, *anchors, BATCH_SIZE), advance=advance, stop=stop,
                          cursor=_conn.cursor() if _conn is not None else None)


TRANSCRIPT_OP_RETENTION_ENV = "AI_SHUFFLE_PERF_TRANSCRIPT_OP_RETENTION"
PEER_GRACE_DAYS_ENV = "AI_SHUFFLE_SYNC_OP_PEER_GRACE_DAYS"
# How old a transcript envelope must be before the transcript pass may drop it.
# Peer frontiers are what make a drop safe; this floor only keeps the newest
# writes out of a pass that races them. It used to be 30 days, which kept a
# second copy of every transcript event for a month (#1167).
TRANSCRIPT_OP_MIN_AGE_HOURS_ENV = "AI_SHUFFLE_SYNC_TRANSCRIPT_OP_MIN_AGE_HOURS"
DEFAULT_TRANSCRIPT_OP_MIN_AGE_HOURS = 1.0


def _transcript_op_min_age_hours() -> Optional[float]:
    """The transcript pass's age floor in hours, or None (fail closed) when misconfigured."""
    try:
        hours = float(os.environ.get(TRANSCRIPT_OP_MIN_AGE_HOURS_ENV, DEFAULT_TRANSCRIPT_OP_MIN_AGE_HOURS))
        if not (math.isfinite(hours) and hours >= 0):
            raise ValueError("age floor must be a finite, non-negative number")
    except ValueError:
        logger.warning("Skipping transcript op retention: invalid %s", TRANSCRIPT_OP_MIN_AGE_HOURS_ENV)
        return None
    return hours


def _transcript_op_cutoff(now: datetime, min_age_hours: float) -> Optional[str]:
    """``now`` minus the floor, or None (fail closed) when no datetime can hold it.

    An oversized floor (say ``1e12`` hours) must skip only this pass: an
    OverflowError would abort the whole maintenance round, memory and session
    compaction and the legacy prune included.
    """
    try:
        return (now - timedelta(hours=min_age_hours)).isoformat()
    except (OverflowError, ValueError):
        logger.warning("Skipping transcript op retention: %s=%r is out of range",
                       TRANSCRIPT_OP_MIN_AGE_HOURS_ENV, min_age_hours)
        return None


def _peer_grace_days(purpose: str) -> Optional[int]:
    """The contact grace in days, or None (fail closed) when misconfigured."""
    try:
        grace_days = int(os.environ.get(PEER_GRACE_DAYS_ENV, "30"))
        if grace_days < 1:
            raise ValueError("peer grace must be positive")
    except ValueError:
        logger.warning("Skipping %s: invalid %s", purpose, PEER_GRACE_DAYS_ENV)
        return None
    return grace_days


def _recent_peers(cur, local_device_id: str, peer_observations: dict, *, now: datetime,
                  grace_days: int) -> Tuple[Dict[str, dict], List[str]]:
    """Watermarks of recently contacted active worker peers, and the expired ones.

    A recent peer without an observed frontier maps to ``{}`` and so pins
    every stream at zero. Persists authenticated contact times in sync_peers.
    """
    peer_cutoff = now - timedelta(days=grace_days)
    peers: Dict[str, dict] = {}
    expired: List[str] = []
    cur.execute("SELECT device_id FROM network_members WHERE status = 'active' "
                "AND kind = 'worker' AND device_id <> %s", (local_device_id,))
    members = [row["device_id"] for row in cur.fetchall()]
    for device_id in members:
        observation = peer_observations.get(device_id) or {}
        seen_at = observation.get("seen_at")
        seen = datetime.fromtimestamp(seen_at, timezone.utc).isoformat() if seen_at is not None else None
        # updated_at is a one-time grace baseline for a never-contacted peer,
        # NOT network_members.last_seen (directory refreshes change that).
        cur.execute("""INSERT INTO sync_peers (device_id, last_contact, updated_at)
                       VALUES (%s, %s, %s) ON CONFLICT (device_id) DO UPDATE SET
                       last_contact = EXCLUDED.last_contact
                       WHERE sync_peers.last_contact IS NULL OR sync_peers.last_contact < EXCLUDED.last_contact""",
                    (device_id, seen, now.isoformat()))
        cur.execute("SELECT last_contact, updated_at FROM sync_peers WHERE device_id = %s", (device_id,))
        row = cur.fetchone()
        contact = row["last_contact"] or row["updated_at"]
        if isinstance(contact, str):
            contact = datetime.fromisoformat(contact)
        if contact >= peer_cutoff:
            peers[device_id] = observation.get("watermarks") or {}
        else:
            expired.append(device_id)
    return peers, expired


# Main's transcript age and legacy prune age: what an op a member has not
# acknowledged keeps under the short-retention passes (see _member_frontiers).
LEGACY_RETENTION_DAYS = 30


def _member_frontiers(cur, peers: Dict[str, dict], expired: List[str], peer_observations: dict,
                      generation: int) -> Dict[str, dict]:
    """Every active worker member, recent or not, mapped to its acknowledged frontier.

    Liveness is not inferred: a member past the contact grace may still sync
    through another worker, and nothing local proves it does not (presence is
    republished only when it changes). So every member that has not been
    revoked pins at its last authenticated frontier, or at zero when this
    worker has none in memory (after a restart, say). The short-retention
    passes apply only below this; above it an op keeps main's 30-day rule.

    A frontier is cached by device id alone, so it also pins at zero unless it
    still describes this member as it is now (:func:`_acknowledged`).
    """
    return {device_id: _acknowledged(cur, device_id, peer_observations.get(device_id) or {}, generation)
            for device_id in [*peers, *expired]}


def _acknowledged(cur, device_id: str, observation: dict, generation: int) -> dict:
    """An observation's frontier, or ``{}`` unless it can still be relied on.

    Unusable when the member has since moved to a newer incarnation (it was
    restored from a backup and may have lost what it acknowledged), when it
    has been re-admitted under a new certificate, or when the peer reported a
    newer membership than this worker has applied: it may know a member this
    worker does not yet pin. A fresh acknowledgement replaces the observation.
    """
    binding = observation.get("binding") or {}
    if binding.get("generation") is None or binding["generation"] > generation:
        return {}
    cur.execute("SELECT generation, incarnation FROM network_members WHERE device_id = %s", (device_id,))
    member = cur.fetchone()
    if member is None or binding.get("member_generation") != member["generation"]:
        return {}
    incarnation = binding.get("incarnation")
    if incarnation is None or incarnation < max(int(member["incarnation"]), highest_incarnation(cur, device_id)):
        return {}
    return observation.get("watermarks") or {}


def _membership_generation(cur) -> int:
    """The membership generation; read before the members so a change in between aborts the pass."""
    cur.execute("SELECT generation FROM network_state WHERE id = 1")
    row = cur.fetchone()
    return int(row["generation"]) if row else 0


# Early deletes stop as soon as membership moves past what their bounds were computed from.
_MEMBERSHIP_UNCHANGED = "(SELECT generation FROM network_state WHERE id = 1) = %s"


def _merged_into_later_row() -> str:
    """SQL proof that live event record ``r`` was merged into the next row of its session.

    Idle delta compaction (``session_events.compact_session_deltas``) keeps one
    row per run at the run's last seq, naming the run's first seq in
    ``merged_from_seq``, and deletes the other fragments without tombstones.
    A missing row alone proves nothing (#1328). This holds only when the
    session still exists and the next row above ``r.order_seq`` is a delta
    whose valid marker (what ``session_events._merged_from`` accepts: a JSON
    integer with ``0 < merged_from_seq < seq``) reaches down to ``r.order_seq``,
    and that row has its own live record newer than ``r``. The payload is
    JSONB, so ``->>`` on any payload cannot fail, and the numeric cast runs
    only behind the CASE that checked the text is digits.
    """
    from app.db.session_events import COMPACTABLE_DELTA_TYPES, MERGED_FROM_KEY

    def literal(value: str) -> str:
        if not value.replace(".", "").replace("_", "").isalnum():
            raise ValueError(f"unexpected SQL literal {value!r}")
        return "'" + value + "'"

    marker = "n.payload ->> " + literal(MERGED_FROM_KEY)
    types = ", ".join(literal(name) for name in COMPACTABLE_DELTA_TYPES)
    return """(NOT r.deleted
                 AND EXISTS (SELECT 1 FROM sessions s WHERE s.id = split_part(r.record_id, '|', 1))
                 AND EXISTS (
                     SELECT 1 FROM (
                         SELECT e.session_id, e.seq, e.event_type, e.payload FROM session_events e
                         WHERE e.session_id = split_part(r.record_id, '|', 1) AND e.seq > r.order_seq
                         ORDER BY e.seq LIMIT 1) n
                     JOIN sync_records sr ON sr.collection = r.collection
                      AND sr.record_id = n.session_id || '|' || n.seq::text
                     WHERE n.event_type IN (""" + types + """)
                       AND NOT sr.deleted AND sr.clock > r.clock
                       AND CASE WHEN jsonb_typeof(n.payload -> """ + literal(MERGED_FROM_KEY) + """) = 'number'
                                     AND """ + marker + """ ~ '^[0-9]+$'
                                THEN (""" + marker + """)::numeric > 0
                                     AND (""" + marker + """)::numeric <= r.order_seq
                                     AND (""" + marker + """)::numeric < n.seq
                                ELSE FALSE END))"""


def _stream_frontier(origin: str, incarnation: int, head: int, peers: Dict[str, dict]) -> int:
    """Highest seq of a stream that every recent peer already holds (<= head)."""
    return min([head, *(int((marks.get(origin) or {}).get(str(incarnation), 0)) for marks in peers.values())])


@background_database_work
def prune_transcript_ops(local_device_id: str, peer_observations: dict, *,
                         min_age_hours: Optional[float] = None, _conn=None, stop=None,
                         _heads: Optional[List[dict]] = None) -> int:
    """Retire redundant transcript envelopes, never transcript/record rows.

    Recent active workers pin at their last authenticated committed frontier;
    a missing frontier (including after restart) pins at zero. After a bounded
    contact grace they recover through exchange's existing state-copy path.
    Only maintenance persists contact times, avoiding SQL on every exchange.
    Keep each stream's head: sequence allocation and rollback proof need it.

    Below every recent peer's frontier an envelope serves no reader: state
    copies and transcript backfill read rows plus sync_records, and hand-off
    ships its own history. So the age floor is short (``min_age_hours``,
    default :data:`DEFAULT_TRANSCRIPT_OP_MIN_AGE_HOURS`), not 30 days.

    The short floor holds only below the acknowledged frontier of every
    active worker member, however long ago it was in contact
    (:func:`_member_frontiers`). Above it an op keeps main's 30-day age,
    whatever the configured grace: a member past the grace may still be
    syncing through another worker, and deleting what it lacks would force it
    into a state copy.
    """
    if os.environ.get(TRANSCRIPT_OP_RETENTION_ENV, "").strip().lower() in ("0", "false", "off"):
        return 0
    from app.db.retention import BATCH_SIZE, delete_batches, set_timeout

    if stop is not None and stop.is_set():
        return 0
    grace_days = _peer_grace_days("transcript op retention")
    if grace_days is None:
        return 0
    if min_age_hours is None:
        min_age_hours = _transcript_op_min_age_hours()
        if min_age_hours is None:
            return 0
    now = datetime.now(timezone.utc)
    cutoff = _transcript_op_cutoff(now, min_age_hours)
    if cutoff is None:
        return 0
    with nullcontext(_conn) if _conn is not None else get_db() as conn:
        cur = conn.cursor()
        set_timeout(cur)
        generation = _membership_generation(cur)
        peers, expired = _recent_peers(cur, local_device_id, peer_observations, now=now, grace_days=grace_days)
        members = _member_frontiers(cur, peers, expired, peer_observations, generation)
        heads = _log_heads(cur) if _heads is None else _heads
    legacy_cutoff = (now - timedelta(days=LEGACY_RETENTION_DAYS)).isoformat()

    total = bytes_estimate = 0
    frontiers = {}
    merged = _merged_into_later_row()
    for stream in heads:
        origin, incarnation, head = stream["origin_device_id"], int(stream["incarnation"]), int(stream["s"])
        frontier = _stream_frontier(origin, incarnation, head, peers)
        # Ops every member has acknowledged take the short floor; the rest main's 30 days.
        short = _stream_frontier(origin, incarnation, frontier, members)
        frontiers.setdefault(origin, {})[str(incarnation)] = frontier
        if frontier <= 0:
            continue
        # Keyset-page the stream's UNIQUE(origin, incarnation, seq) index. Never
        # repeatedly sort/rescan the whole retained log. A materialized version
        # (or tombstone) must still exist for the ordinary snapshot path, or a
        # merged delta row proven to stand for it (:func:`_merged_into_later_row`).
        sql = """DELETE FROM sync_ops WHERE ingest_id IN (
                     SELECT o.ingest_id FROM sync_ops o
                     WHERE o.origin_device_id = %s AND o.incarnation = %s
                       AND o.created_at < CASE WHEN o.seq <= %s AND """ + _MEMBERSHIP_UNCHANGED + """
                                          THEN %s::timestamptz ELSE %s::timestamptz END
                       AND o.seq > %s AND o.seq < %s AND o.seq <= %s
                       AND o.collection = 'session_events' AND EXISTS (
                           SELECT 1 FROM sync_records r WHERE r.collection = o.collection
                             AND r.record_id = o.record_id AND r.clock >= o.clock
                             AND (r.deleted OR EXISTS (
                                 SELECT 1 FROM session_events e
                                 WHERE e.session_id = split_part(r.record_id, '|', 1) AND e.seq = r.order_seq)
                               OR """ + merged + """))
                     ORDER BY o.seq LIMIT %s)
                 RETURNING seq, pg_column_size(envelope) AS bytes_estimate"""

        def advance(cursor):
            nonlocal bytes_estimate
            rows = cursor.fetchall()
            bytes_estimate += sum(int(row["bytes_estimate"]) for row in rows)
            return (origin, incarnation, short, generation, cutoff, legacy_cutoff,
                    max((row["seq"] for row in rows), default=0), head, frontier, BATCH_SIZE)

        total += delete_batches(sql, (origin, incarnation, short, generation, cutoff, legacy_cutoff, 0, head,
                                      frontier, BATCH_SIZE),
                                advance=advance, stop=stop, cursor=_conn.cursor() if _conn is not None else None)
    logger.info("Transcript sync operation retention %s", _json({
        "deleted_ops": total, "bytes_estimate": bytes_estimate, "min_age_hours": min_age_hours,
        "peer_grace_days": grace_days, "peer_frontiers": peers, "expired_peers": expired,
        "retained_frontiers": frontiers}))
    return total


MEMORY_OP_COMPACTION_ENV = "AI_SHUFFLE_SYNC_MEMORY_OP_COMPACTION"
# A memory envelope carries a whole store (hundreds of kB); keep each
# committed delete small so it finishes well inside the statement deadline.
MEMORY_COMPACTION_BATCH = 100
SESSION_OP_COMPACTION_ENV = "AI_SHUFFLE_SYNC_SESSION_OP_COMPACTION"
# Last-writer-wins session catalog rows the owner republishes on every change
# (title, status, cost, runtime state): many superseded copies, few records.
SESSION_COMPACTION_COLLECTIONS = ("sessions", "session_runtime")
# Session envelopes are a few kB each.
SESSION_COMPACTION_BATCH = 1000


def _compact_superseded_ops(collections: Tuple[str, ...], *, label: str, kill_switch_env: str, batch: int,
                            local_device_id: str, peer_observations: dict, pin_all_members: bool = False,
                            _conn=None, stop=None, _heads: Optional[List[dict]] = None) -> int:
    """Drop superseded envelopes of whole-state records that every recent peer holds.

    Shared by :func:`compact_memory_ops` and :func:`compact_session_ops`; see
    those for why each collection qualifies. No age floor. It never deletes
    the newest envelope of a record, any stream's head, or anything above the
    minimum frontier of the recent active worker peers (the same pins as
    :func:`prune_transcript_ops`), so no online peer meets a gap. A peer past
    the contact grace recovers through the existing state copy. With
    ``pin_all_members`` every active worker member pins, however long ago it
    was in contact (:func:`_member_frontiers`); what one has not acknowledged
    is left to the legacy 30-day prune, as on main.
    """
    if os.environ.get(kill_switch_env, "").strip().lower() in ("0", "false", "off"):
        return 0
    from app.db.retention import delete_batches, set_timeout

    if stop is not None and stop.is_set():
        return 0
    grace_days = _peer_grace_days(label.lower())
    if grace_days is None:
        return 0
    now = datetime.now(timezone.utc)
    with nullcontext(_conn) if _conn is not None else get_db() as conn:
        cur = conn.cursor()
        set_timeout(cur)
        generation = _membership_generation(cur)
        peers, expired = _recent_peers(cur, local_device_id, peer_observations, now=now, grace_days=grace_days)
        pins = _member_frontiers(cur, peers, expired, peer_observations, generation) if pin_all_members else peers
        heads = _log_heads(cur) if _heads is None else _heads
    bounds = []
    for stream in heads:
        origin, incarnation, head = stream["origin_device_id"], int(stream["incarnation"]), int(stream["s"])
        frontier = _stream_frontier(origin, incarnation, head, pins)
        if frontier > 0:
            bounds.append((origin, incarnation, frontier, head))
    total = bytes_estimate = 0
    if bounds:
        values = ", ".join("(%s, %s, %s, %s)" for _ in bounds)
        flat = tuple(value for bound in bounds for value in bound)
        names = ", ".join("%s" for _ in collections)
        # Only the all-member pass is early; memory compaction keeps its own rules.
        guard, guard_params = (" AND " + _MEMBERSHIP_UNCHANGED, (generation,)) if pin_all_members else ("", ())
        # Driven by the (collection, record_id, ingest_id) index: only rows of
        # these collections are visited, never a stream's transcript backlog.
        sql = """DELETE FROM sync_ops WHERE ingest_id IN (
                     SELECT o.ingest_id FROM sync_ops o
                     JOIN (VALUES """ + values + """) AS f(origin_device_id, incarnation, frontier, head)
                       ON o.origin_device_id = f.origin_device_id AND o.incarnation = f.incarnation
                     WHERE o.collection IN (""" + names + """)""" + guard + """ AND o.ingest_id > %s
                       AND o.seq <= f.frontier AND o.seq < f.head
                       AND EXISTS (
                           SELECT 1 FROM sync_ops n
                           WHERE n.collection = o.collection AND n.record_id = o.record_id
                             AND n.ingest_id > o.ingest_id AND n.clock > o.clock)
                     ORDER BY o.ingest_id LIMIT %s)
                 RETURNING ingest_id, pg_column_size(envelope) AS bytes_estimate"""

        def advance(cursor):
            nonlocal bytes_estimate
            rows = cursor.fetchall()
            bytes_estimate += sum(int(row["bytes_estimate"]) for row in rows)
            return (*flat, *collections, *guard_params, max((row["ingest_id"] for row in rows), default=0), batch)

        total = delete_batches(sql, (*flat, *collections, *guard_params, 0, batch), advance=advance, stop=stop,
                               cursor=_conn.cursor() if _conn is not None else None,
                               batch_size=batch)
    logger.info("%s %s", label, _json({
        "deleted_ops": total, "bytes_estimate": bytes_estimate,
        "peer_grace_days": grace_days, "peer_frontiers": peers, "expired_peers": expired,
        "pin_all_members": pin_all_members}))
    return total


@background_database_work
def compact_memory_ops(local_device_id: str, peer_observations: dict, *,
                       _conn=None, stop=None, _heads: Optional[List[dict]] = None) -> int:
    """Drop superseded ``memory`` envelopes every recent peer already holds.

    A memory record (``memory-v2:<device>:<owner>``, a skill, a draft) is a
    whole-state record: receivers apply only its current materialized row, and
    state copies read sync_records, so an older envelope of the same record
    carries nothing a peer still needs once a newer one (higher clock) is in
    the log. Rules and pins: :func:`_compact_superseded_ops`.
    """
    return _compact_superseded_ops(("memory",), label="Memory sync operation compaction",
                                   kill_switch_env=MEMORY_OP_COMPACTION_ENV, batch=MEMORY_COMPACTION_BATCH,
                                   local_device_id=local_device_id, peer_observations=peer_observations,
                                   _conn=_conn, stop=stop, _heads=_heads)


@background_database_work
def compact_session_ops(local_device_id: str, peer_observations: dict, *,
                        _conn=None, stop=None, _heads: Optional[List[dict]] = None) -> int:
    """Drop superseded ``sessions`` / ``session_runtime`` envelopes every recent peer holds.

    Both are owner-ordered, last-writer-wins rows keyed by session: each
    envelope carries the whole row, receivers keep only the newest version
    (``sync_records``), and state copies read that version plus the row. A
    busy session republishes them on every title, status, cost or runtime
    change, so the generic 30-day pass kept tens of copies per record (#1167).
    Rules and pins: :func:`_compact_superseded_ops`; every active worker member
    pins, so nothing a member has not acknowledged goes earlier than on main.
    """
    return _compact_superseded_ops(SESSION_COMPACTION_COLLECTIONS, label="Session sync operation compaction",
                                   kill_switch_env=SESSION_OP_COMPACTION_ENV, batch=SESSION_COMPACTION_BATCH,
                                   local_device_id=local_device_id, peer_observations=peer_observations,
                                   pin_all_members=True,
                                   _conn=_conn, stop=stop, _heads=_heads)


# ---------------------------------------------------------------------------
# Record versions
# ---------------------------------------------------------------------------

def _insert_rows(cursor, table: str, columns, values: List, conflict: str = "", *, batch: int = 0) -> None:
    """Multi-row INSERT, ``batch`` rows per statement (0: all in one)."""
    step = batch or max(1, len(values))
    for start in range(0, len(values), step):
        part = values[start:start + step]
        placeholders = ", ".join(["(" + ", ".join(["%s"] * len(columns)) + ")"] * len(part))
        cursor.execute(f"INSERT INTO {table} ({', '.join(columns)}) VALUES {placeholders} {conflict}",
                       tuple(value for row in part for value in row))


def insert_snapshot_events(cursor, fields, rows: List[List[Any]], versions: List[tuple], *,
                           batch: int = 500) -> set:
    """Transcript rows from a state copy, with their sync records, in multi-row INSERTs.

    ``versions`` holds ``(record_id, clock, origin_device_id, content_hash,
    order_seq)`` per row; ``fields`` must include ``id``. The caller
    checked that neither the rows nor the records existed. A row a local
    writer inserted since then is left alone (``ON CONFLICT DO NOTHING``) and
    gets no record here; the ids of the rows inserted come back, and the
    caller applies the others the per-record way. Nothing goes to
    ``sync_ops``: a copy carries records, not operations.
    """
    now = _now()
    inserted: set = set()
    step = max(1, batch)
    for start in range(0, len(rows), step):
        part = rows[start:start + step]
        placeholders = ", ".join(["(" + ", ".join(["%s"] * len(fields)) + ")"] * len(part))
        cursor.execute(f"INSERT INTO session_events ({', '.join(fields)}) VALUES {placeholders} "
                       "ON CONFLICT DO NOTHING RETURNING id", tuple(value for row in part for value in row))
        inserted.update(row["id"] for row in cursor.fetchall())
    position = list(fields).index("id")
    ids = [row[position] for row in rows]
    _insert_rows(cursor, "sync_records", ("collection", "record_id", "clock", "origin_device_id", "content_hash",
                                          "deleted", "order_seq", "updated_at"),
                 [("session_events", record_id, clock, origin, digest, False, order_seq, now)
                  for event_id, (record_id, clock, origin, digest, order_seq) in zip(ids, versions)
                  if event_id in inserted], "ON CONFLICT (collection, record_id) DO NOTHING", batch=batch)
    return inserted


def insert_event_batch(cursor, coll, rows: List[dict], envelopes: List[dict], hashes: List[str]) -> None:
    """The append-only transcript fast path; caller verified ordering and ownership."""
    now = _now()

    def insert(table, columns, values, conflict):
        _insert_rows(cursor, table, columns, values, conflict)

    insert("session_events", coll.fields,
           [[_json(row.get(name)) if name in coll.json_fields else row.get(name) for name in coll.fields]
            for row in rows], "")
    insert("sync_records", ("collection", "record_id", "clock", "origin_device_id", "content_hash",
                            "deleted", "order_seq", "updated_at"),
           [(env["collection"], env["record_id"], env["clock"], env["origin_device_id"], digest,
             False, env.get("order_seq"), now) for env, digest in zip(envelopes, hashes)], "")
    insert("sync_ops", ("origin_device_id", "incarnation", "seq", "collection", "record_id", "op",
                        "clock", "lane", "envelope", "created_at"),
           [(env["origin_device_id"], env["origin_incarnation"], env["origin_seq"], env["collection"],
             env["record_id"], env["op"], env["clock"], LANE_HISTORY, _json(env), now) for env in envelopes],
           "ON CONFLICT (origin_device_id, incarnation, seq) DO NOTHING")


def insert_published_events(cursor, envelopes: List[dict], hashes: List[str]) -> None:
    """Fresh local outbox rows, under the publisher's network-state lock.

    Event rows already exist. No conflict suppression: a failed insertion must
    roll back the clock reservation and catalog cursor with this whole window.
    """
    now = _now()
    _insert_rows(cursor, "sync_ops", ("origin_device_id", "incarnation", "seq", "collection", "record_id", "op",
                                     "clock", "lane", "envelope", "created_at"),
                 [(env["origin_device_id"], env["origin_incarnation"], env["origin_seq"], env["collection"],
                   env["record_id"], env["op"], env["clock"], LANE_HISTORY, _json(env), now) for env in envelopes])
    _insert_rows(cursor, "sync_records", ("collection", "record_id", "clock", "origin_device_id", "content_hash",
                                         "deleted", "order_seq", "updated_at"),
                 [(env["collection"], env["record_id"], env["clock"], env["origin_device_id"], digest,
                   False, env.get("order_seq"), now) for env, digest in zip(envelopes, hashes)])


def get_record(cursor, collection: str, record_id: str) -> Optional[dict]:
    cursor.execute("SELECT * FROM sync_records WHERE collection = %s AND record_id = %s", (collection, record_id))
    row = cursor.fetchone()
    return row_to_dict(row) if row else None


def put_record(cursor, collection: str, record_id: str, *, clock: int, origin_device_id: str, content_hash: str,
               deleted: bool, order_seq: Optional[int] = None, quorum_free_hash: Optional[str] = None) -> None:
    cursor.execute(
        """INSERT INTO sync_records (collection, record_id, clock, origin_device_id, content_hash, deleted, order_seq, updated_at, quorum_free_hash)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (collection, record_id) DO UPDATE SET
               clock = EXCLUDED.clock, origin_device_id = EXCLUDED.origin_device_id,
               content_hash = EXCLUDED.content_hash, deleted = EXCLUDED.deleted,
               order_seq = EXCLUDED.order_seq, updated_at = EXCLUDED.updated_at, quorum_free_hash = EXCLUDED.quorum_free_hash""",
        (collection, record_id, clock, origin_device_id, content_hash, bool(deleted), order_seq, _now(), quorum_free_hash))


def remember_session_deletion(cursor, session_id: str, *, network_id: str) -> None:
    """Record, in the owner's delete transaction, that it deleted this chat (#1308)."""
    cursor.execute(
        """INSERT INTO network_session_deletions (session_id, network_id, deleted_at)
           VALUES (%s, %s, %s)
           ON CONFLICT (session_id) DO UPDATE SET network_id = EXCLUDED.network_id,
               deleted_at = EXCLUDED.deleted_at""",
        (session_id, network_id, _now()))


# Only a fact of the network this worker is in counts (#1308 review S8).
_CURRENT_NETWORK = "d.network_id = (SELECT network_id FROM network_state WHERE id = 1)"
_NO_ROW = "NOT EXISTS (SELECT 1 FROM sessions s WHERE s.id = d.session_id)"
# The one rule for what is owed (#1308): a live version of the chat that this
# worker knows of and that no tombstone it holds has beaten. The sync record
# is the newest version this worker has seen, from anyone, by any route.
_LIVE_RECORD = ("EXISTS (SELECT 1 FROM sync_records r WHERE r.collection = 'sessions' "
                "AND r.record_id = d.session_id AND NOT r.deleted)")


def deleted_session_ids(cursor, session_ids: List[str]) -> set:
    """The chats among ``session_ids`` this worker deleted as owner and holds no row of."""
    if not session_ids:
        return set()
    cursor.execute(
        f"SELECT d.session_id FROM network_session_deletions d WHERE {_CURRENT_NETWORK} AND {_NO_ROW} "
        "AND d.session_id IN (" + ", ".join(["%s"] * len(session_ids)) + ")", tuple(session_ids))
    return {row["session_id"] for row in cursor.fetchall()}


def owed_session_tombstones(cursor, session_ids: Optional[List[str]] = None, *, limit: int = 100) -> List[str]:
    """Chats this worker deleted as owner whose sync record here is still live.

    Derived from durable state on every call; nothing marks or clears it. A
    tombstone this worker signed, or a peer's that won, makes the record
    deleted and ends the obligation; a live version that arrives later and
    outranks it makes the record live again (``engine._refuse_deleted_session``).
    """
    sql = (f"SELECT d.session_id FROM network_session_deletions d WHERE {_CURRENT_NETWORK} "
           f"AND {_NO_ROW} AND {_LIVE_RECORD}")
    params: tuple = ()
    if session_ids is not None:
        if not session_ids:
            return []
        sql += " AND d.session_id IN (" + ", ".join(["%s"] * len(session_ids)) + ")"
        params = tuple(session_ids)
    cursor.execute(sql + " ORDER BY d.session_id LIMIT %s", params + (limit,))
    return [row["session_id"] for row in cursor.fetchall()]


_EVENT_RECORD_BATCH = 500


def delete_mirrored_session_events(cursor, session_id: str) -> int:
    """Delete a mirrored chat's events and their sync records together.

    For a copy of another worker's chat only: once its events are gone no one
    can name their versions again, so they go in the same transaction. The
    owner keeps its own for the 30-day prune. A local delete calls it holding
    the chat's C; a tombstone's apply, holding N, X, H and S (see
    app/db/session_locks.py). Publishes nothing.
    """
    from app.network import policy

    events = policy.collection("session_events")
    # Rows in seq order, as compaction takes them (it deletes an earlier delta,
    # then updates the later survivor): a heap-order DELETE could deadlock it.
    cursor.execute("SELECT seq FROM session_events WHERE session_id = %s ORDER BY seq FOR UPDATE", (session_id,))
    cursor.fetchall()
    cursor.execute("DELETE FROM session_events WHERE session_id = %s RETURNING seq", (session_id,))
    ids = [events.record_id({"session_id": session_id, "seq": row["seq"]}) for row in cursor.fetchall()]
    for start in range(0, len(ids), _EVENT_RECORD_BATCH):
        part = ids[start:start + _EVENT_RECORD_BATCH]
        cursor.execute("DELETE FROM sync_records WHERE collection = %s AND record_id IN ("
                       + ", ".join(["%s"] * len(part)) + ")", (events.name, *part))
    return len(ids)


def forget_session_deletion(cursor, session_id: str) -> None:
    cursor.execute("DELETE FROM network_session_deletions WHERE session_id = %s", (session_id,))


def prune_session_deletions(cursor) -> int:
    """Forget the deletion facts that no longer stand; never by age.

    A fact lives as long as the chat's own deleted sync record (sessions
    records are kept until this worker leaves the network, which clears
    both): a peer offline for months can still deliver a live version above
    the owner's tombstone, and only the fact refuses it (#1308 review S13).
    Dropped: a fact of another network (a delete that raced leaving it), and
    one whose chat has a row here again. The delete removed the row in the
    fact's own transaction, so a row now means the chat was recreated
    (whole-database recovery) since.
    """
    cursor.execute("DELETE FROM network_session_deletions WHERE session_id IN ("
                   f"SELECT d.session_id FROM network_session_deletions d WHERE NOT ({_CURRENT_NETWORK}) "
                   f"OR NOT {_NO_ROW})")
    return cursor.rowcount or 0


def records_for_collection(cursor, collection: str) -> Dict[str, dict]:
    cursor.execute("SELECT * FROM sync_records WHERE collection = %s", (collection,))
    return {r["record_id"]: r for r in fetch_dicts(cursor)}


def records_for_ids(cursor, collection: str, record_ids: List[str]) -> Dict[str, dict]:
    """The records among ``record_ids`` (primary-key lookups, not a collection walk)."""
    if not record_ids:
        return {}
    placeholders = ", ".join(["%s"] * len(record_ids))
    cursor.execute(f"SELECT * FROM sync_records WHERE collection = %s AND record_id IN ({placeholders})",
                   (collection, *record_ids))
    return {r["record_id"]: row_to_dict(r) for r in cursor.fetchall()}


def records_with_prefixes(cursor, collection: str, prefixes: List[str]) -> Dict[str, dict]:
    """Records whose id starts with one of ``prefixes`` (``session_id|`` for session children)."""
    if not prefixes:
        return {}
    likes = " OR ".join(["record_id LIKE %s ESCAPE '!'"] * len(prefixes))
    patterns = [prefix.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%" for prefix in prefixes]
    cursor.execute(f"SELECT * FROM sync_records WHERE collection = %s AND ({likes})", (collection, *patterns))
    return {r["record_id"]: row_to_dict(r) for r in cursor.fetchall()
            if any(r["record_id"].startswith(prefix) for prefix in prefixes)}


def count_records(_conn=None) -> Dict[str, int]:
    def _query(cursor):
        cursor.execute("SELECT collection, COUNT(*) AS n FROM sync_records WHERE deleted = FALSE GROUP BY collection")
        return {r["collection"]: int(r["n"]) for r in cursor.fetchall()}
    if _conn is not None:
        return _query(_conn.cursor())
    with get_db() as conn:
        return _query(conn.cursor())


# ---------------------------------------------------------------------------
# Watermarks and pending (out-of-order) ops
# ---------------------------------------------------------------------------

def get_watermark(cursor, origin: str, incarnation: int) -> int:
    cursor.execute("SELECT last_seq FROM sync_watermarks WHERE origin_device_id = %s AND incarnation = %s",
                   (origin, incarnation))
    row = cursor.fetchone()
    return int(row["last_seq"]) if row else 0


def set_watermark(cursor, origin: str, incarnation: int, last_seq: int) -> None:
    """Advance a received stream; a concurrent older apply/copy cannot rewind it."""
    cursor.execute(
        """INSERT INTO sync_watermarks (origin_device_id, incarnation, last_seq, updated_at)
           VALUES (%s, %s, %s, %s)
           ON CONFLICT (origin_device_id, incarnation) DO UPDATE SET
               last_seq = CASE WHEN sync_watermarks.last_seq > EXCLUDED.last_seq
                   THEN sync_watermarks.last_seq ELSE EXCLUDED.last_seq END,
               updated_at = EXCLUDED.updated_at""",
        (origin, incarnation, last_seq, _now()))


def highest_incarnation(cursor, origin: str) -> int:
    cursor.execute("SELECT MAX(incarnation) AS i FROM sync_watermarks WHERE origin_device_id = %s", (origin,))
    row = cursor.fetchone()
    return int(row["i"]) if row and row["i"] is not None else 0


def stash_pending(cursor, env: dict) -> None:
    cursor.execute(
        """INSERT INTO sync_pending (origin_device_id, incarnation, seq, envelope, received_at)
           VALUES (%s, %s, %s, %s, %s)
           ON CONFLICT (origin_device_id, incarnation, seq) DO NOTHING""",
        (env["origin_device_id"], env["origin_incarnation"], env["origin_seq"], _json(env), _now()))


def stash_pending_batch(cursor, envelopes: List[dict]) -> None:
    """Stash a bounded, validated wire chunk under the caller's state lock."""
    now = _now()
    _insert_rows(cursor, "sync_pending", ("origin_device_id", "incarnation", "seq", "envelope", "received_at"),
                 [(env["origin_device_id"], env["origin_incarnation"], env["origin_seq"], _json(env), now)
                  for env in envelopes],
                 "ON CONFLICT (origin_device_id, incarnation, seq) DO NOTHING")


def pending_ready(cursor, origin: str, incarnation: int) -> bool:
    """One lock-free primary-key probe before opening a drain's state lock."""
    cursor.execute(
        """SELECT 1 FROM sync_pending WHERE origin_device_id=%s AND incarnation=%s
           AND seq=COALESCE((SELECT last_seq FROM sync_watermarks
               WHERE origin_device_id=%s AND incarnation=%s), 0)+1""",
        (origin, incarnation, origin, incarnation))
    return cursor.fetchone() is not None


def pending_prefix(cursor, origin: str, incarnation: int, seq: int, *, limit: int) -> List[dict]:
    """Read a bounded contiguous prefix without consuming it before validation."""
    cursor.execute(
        """SELECT seq, envelope FROM sync_pending
           WHERE origin_device_id=%s AND incarnation=%s AND seq>=%s AND seq<%s
           ORDER BY seq""", (origin, incarnation, seq, seq + limit))
    prefix = []
    for row in cursor.fetchall():
        if int(row["seq"]) != seq + len(prefix):
            break
        prefix.append(_load(row["envelope"], {}))
    return prefix


def delete_pending_prefix(cursor, origin: str, incarnation: int, seq: int, count: int) -> None:
    """Consume only the prefix validated and applied in this transaction."""
    cursor.execute(
        """DELETE FROM sync_pending
           WHERE origin_device_id=%s AND incarnation=%s AND seq>=%s AND seq<%s""",
        (origin, incarnation, seq, seq + count))


def pop_pending(cursor, origin: str, incarnation: int, seq: int) -> Optional[dict]:
    cursor.execute("SELECT envelope FROM sync_pending WHERE origin_device_id = %s AND incarnation = %s AND seq = %s",
                   (origin, incarnation, seq))
    row = cursor.fetchone()
    if not row:
        return None
    cursor.execute("DELETE FROM sync_pending WHERE origin_device_id = %s AND incarnation = %s AND seq = %s",
                   (origin, incarnation, seq))
    return _load(row["envelope"], {})


def ready_pending_streams(cursor, *, limit: int = 4) -> List[Tuple[str, int]]:
    """Streams whose next op is already buffered, oldest frontier first.

    Probe the pending primary key once per watermark instead of scanning or
    aggregating every buffered payload. No row locks or writes at idle.
    """
    cursor.execute(
        """SELECT w.origin_device_id, w.incarnation FROM sync_watermarks w
           WHERE EXISTS (SELECT 1 FROM sync_pending p
               WHERE p.origin_device_id=w.origin_device_id AND p.incarnation=w.incarnation
                 AND p.seq=w.last_seq+1)
           ORDER BY w.updated_at, w.origin_device_id, w.incarnation LIMIT %s""", (limit,))
    return [(row["origin_device_id"], int(row["incarnation"])) for row in cursor.fetchall()]


def pending_holes(_conn=None) -> List[dict]:
    """Streams with buffered out-of-order ops: what we hold and what is missing."""
    def _query(cursor):
        cursor.execute("SELECT origin_device_id, incarnation, MIN(seq) AS lo, COUNT(*) AS n FROM sync_pending GROUP BY origin_device_id, incarnation")
        out = []
        for row in cursor.fetchall():
            out.append({"origin_device_id": row["origin_device_id"], "incarnation": int(row["incarnation"]),
                        "first_pending": int(row["lo"]), "count": int(row["n"]),
                        "watermark": get_watermark(cursor, row["origin_device_id"], int(row["incarnation"]))})
        return out
    if _conn is not None:
        return _query(_conn.cursor())
    with get_db() as conn:
        return _query(conn.cursor())


def clear_pending_stream(cursor, origin: str, incarnation: int) -> None:
    cursor.execute("DELETE FROM sync_pending WHERE origin_device_id = %s AND incarnation = %s", (origin, incarnation))


def drop_pending_upto(cursor, origin: str, incarnation: int, seq: int) -> None:
    """Forget buffered copies of ops the stream has already moved past."""
    cursor.execute("DELETE FROM sync_pending WHERE origin_device_id = %s AND incarnation = %s AND seq <= %s",
                   (origin, incarnation, seq))


def clear_pending_origin(cursor, origin: str) -> None:
    """Drop every buffered op of an origin (it was revoked; nothing of it will apply)."""
    cursor.execute("DELETE FROM sync_pending WHERE origin_device_id = %s", (origin,))


def count_pending(cursor, origin: str, incarnation: int) -> int:
    cursor.execute("SELECT COUNT(*) AS n FROM sync_pending WHERE origin_device_id = %s AND incarnation = %s",
                   (origin, incarnation))
    row = cursor.fetchone()
    return int(row["n"]) if row else 0


def get_op(cursor, origin: str, incarnation: int, seq: int, *, at_or_after: bool = False,
           highest: bool = False) -> Optional[dict]:
    """One stored envelope, optionally the first (or, with ``highest``, the last) retained op at or after seq."""
    comparison = ">=" if at_or_after else "="
    order = "DESC" if at_or_after and highest else "ASC"
    cursor.execute("SELECT envelope FROM sync_ops WHERE origin_device_id = %s AND incarnation = %s "
                   f"AND seq {comparison} %s ORDER BY seq {order} LIMIT 1", (origin, incarnation, seq))
    row = cursor.fetchone()
    return _load(row["envelope"], {}) if row else None


def record_ops(cursor, collection: str, record_id: str, *, origin_device_id: str, clock: int) -> List[dict]:
    """The retained envelopes that carry this version (origin and clock) of a record."""
    cursor.execute("SELECT envelope FROM sync_ops WHERE collection = %s AND record_id = %s "
                   "AND origin_device_id = %s AND clock = %s ORDER BY ingest_id DESC LIMIT 4",
                   (collection, record_id, origin_device_id, clock))
    return [_load(row["envelope"], {}) for row in cursor.fetchall()]


def membership_ops_after(cursor, origin: str, incarnation: int, seq: int) -> List[dict]:
    """Membership records this worker applied from ``origin`` past ``(incarnation, seq)``."""
    cursor.execute("""SELECT record_id, incarnation, seq FROM sync_ops
                      WHERE origin_device_id = %s AND collection = 'membership'
                        AND (incarnation > %s OR (incarnation = %s AND seq > %s))
                      ORDER BY incarnation, seq""", (origin, incarnation, incarnation, seq))
    return [dict(r) for r in cursor.fetchall()]


# ---------------------------------------------------------------------------
# Conflicts
# ---------------------------------------------------------------------------

def add_conflict(cursor, *, collection: str, record_id: str, losing_clock: int, losing_device_id: str,
                 losing_record: Any, winning_clock: int, winning_device_id: str) -> None:
    # Apply transactions serialize on the network_state clock row. A replay
    # of the same loss should neither append a row nor renew its retention.
    version = (collection, record_id, losing_clock, losing_device_id, _json(losing_record),
               winning_clock, winning_device_id)
    now = datetime.now(timezone.utc)
    cursor.execute(
        """INSERT INTO sync_conflicts (collection, record_id, losing_clock, losing_device_id, losing_record,
                                       winning_clock, winning_device_id, created_at, expires_at)
           SELECT %s, %s, %s, %s, %s, %s, %s, %s, %s
           WHERE NOT EXISTS (SELECT 1 FROM sync_conflicts
                             WHERE collection = %s AND record_id = %s AND losing_clock = %s
                               AND losing_device_id = %s AND losing_record = %s
                               AND winning_clock = %s AND winning_device_id = %s)""",
        (*version, now.isoformat(), (now + timedelta(days=CONFLICT_RETENTION_DAYS)).isoformat(), *version))


def list_conflicts(limit: int = 200) -> List[dict]:
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM sync_conflicts WHERE expires_at > %s ORDER BY created_at DESC, id DESC LIMIT %s",
                       (_now(), limit))
        rows = rows_to_list(cursor.fetchall())
    for row in rows:
        row["losing_record"] = _load(row.get("losing_record"))
    return rows


def delete_conflict(conflict_id: int) -> bool:
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM sync_conflicts WHERE id = %s RETURNING collection, losing_record",
                       (conflict_id,))
        row = cursor.fetchone()
    if row is None:
        return False
    losing = _load(row["losing_record"]) if row["collection"] == "note_attachments" else None
    if isinstance(losing, dict) and isinstance(losing.get("blob_hash"), str):
        _sweep_kept_bytes(losing["blob_hash"])
    return True


def expire_conflicts(*, stop=None) -> int:
    from app.db.retention import mutate_batches
    expired = mutate_batches("sync_conflicts", "expires_at <= %s", (_now(),), stop=stop)
    if stop is None or not stop.is_set():
        _sweep_kept_bytes(None)
    return expired


def _sweep_kept_bytes(hash_value: Optional[str]) -> None:
    """Free attachment bytes a conflict kept (#1693) once none names them."""
    from app.network import blobs
    try:
        blobs.sweep_kept(hash_value)
    except Exception:  # noqa: BLE001 - the conflict change itself is committed
        logger.warning("Could not sweep kept attachment bytes", exc_info=True)


# ---------------------------------------------------------------------------
# Peers
# ---------------------------------------------------------------------------

def upsert_peer(device_id: str, *, base_url: Optional[str] = None, delivered: Optional[Tuple[int, int]] = None,
                error: Optional[str] = None, contacted: bool = False, _conn=None) -> None:
    now = _now()
    sql = """INSERT INTO sync_peers (device_id, base_url, delivered_incarnation, delivered_seq, last_contact, last_error, updated_at)
             VALUES (%s, %s, %s, %s, %s, %s, %s)
             ON CONFLICT (device_id) DO UPDATE SET
                 base_url = COALESCE(EXCLUDED.base_url, sync_peers.base_url),
                 delivered_incarnation = CASE WHEN %s THEN EXCLUDED.delivered_incarnation ELSE sync_peers.delivered_incarnation END,
                 delivered_seq = CASE WHEN %s THEN EXCLUDED.delivered_seq ELSE sync_peers.delivered_seq END,
                 last_contact = COALESCE(EXCLUDED.last_contact, sync_peers.last_contact),
                 last_error = EXCLUDED.last_error,
                 updated_at = EXCLUDED.updated_at"""
    inc, seq = delivered if delivered else (0, 0)
    has_delivered = delivered is not None
    params = (device_id, base_url, inc, seq, now if contacted else None, error, now, has_delivered, has_delivered)
    if _conn is not None:
        _conn.cursor().execute(sql, params)
        return
    with get_db() as conn:
        conn.cursor().execute(sql, params)


def list_peers() -> List[dict]:
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM sync_peers ORDER BY device_id")
        return rows_to_list(cursor.fetchall())


# ---------------------------------------------------------------------------
# Joins
# ---------------------------------------------------------------------------

def _join_row(row) -> Optional[dict]:
    if not row:
        return None
    join = row_to_dict(row)
    join["response"] = _load(join.get("response"))
    return join


def create_join(join: dict) -> dict:
    columns = ["id", "role", "status", "device_id", "name", "platform", "signing_public", "encryption_public",
               "fingerprint", "grant_id", "poll_secret_hash", "endpoint_url", "inviter_fingerprint",
               "legacy_instance_id", "response", "error", "created_at", "updated_at", "expires_at"]
    now = _now()
    values = {**join, "created_at": now, "updated_at": now}
    if "response" in values and values["response"] is not None:
        values["response"] = _json(values["response"])
    params = tuple(values.get(c) for c in columns)
    with get_db() as conn:
        conn.cursor().execute(
            f"INSERT INTO network_joins ({', '.join(columns)}) VALUES ({', '.join(['%s'] * len(columns))})", params)
    return get_join(join["id"])


def get_join(join_id: str) -> Optional[dict]:
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM network_joins WHERE id = %s", (join_id,))
        return _join_row(cursor.fetchone())


def update_join(join_id: str, **fields) -> Optional[dict]:
    sets, params = [], []
    for key, value in fields.items():
        if key == "response":
            value = None if value is None else _json(value)
        sets.append(f"{key} = %s")
        params.append(value)
    sets.append("updated_at = %s")
    params.extend([_now(), join_id])
    with get_db() as conn:
        conn.cursor().execute("UPDATE network_joins SET " + ", ".join(sets) + " WHERE id = %s", tuple(params))
    return get_join(join_id)


def list_joins(role: Optional[str] = None, status: Optional[str] = None) -> List[dict]:
    sql, params = "SELECT * FROM network_joins", []
    clauses = []
    if role:
        clauses.append("role = %s")
        params.append(role)
    if status:
        clauses.append("status = %s")
        params.append(status)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY created_at DESC"
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(sql, tuple(params))
        return [_join_row(r) for r in cursor.fetchall()]


def delete_join(join_id: str) -> bool:
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM network_joins WHERE id = %s", (join_id,))
        return bool(cursor.rowcount)


def expire_joins(*, stop=None) -> int:
    from app.db.retention import mutate_batches
    return mutate_batches("network_joins",
                          "status = 'pending' AND expires_at IS NOT NULL AND expires_at < %s",
                          (_now(),), update="status = 'expired', updated_at = %s",
                          update_params=(_now(),), stop=stop)


# ---------------------------------------------------------------------------
# Blobs
# ---------------------------------------------------------------------------

def upsert_blob(hash_value: str, *, size: int, present: Optional[bool] = None, holder: Optional[str] = None,
                _conn=None, _cursor=None) -> None:
    def _apply(cursor):
        cursor.execute("SELECT holders, present FROM sync_blobs WHERE hash = %s", (hash_value,))
        row = cursor.fetchone()
        holders = list(_load(row["holders"], []) or []) if row else []
        if holder and holder not in holders:
            holders.append(holder)
        is_present = bool(row["present"]) if row and present is None else bool(present)
        cursor.execute(
            """INSERT INTO sync_blobs (hash, size, present, holders, updated_at) VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (hash) DO UPDATE SET size = EXCLUDED.size, present = EXCLUDED.present,
                   holders = EXCLUDED.holders, updated_at = EXCLUDED.updated_at""",
            (hash_value, size, is_present, _json(holders), _now()))
    if _cursor is not None:
        _apply(_cursor)
        return
    if _conn is not None:
        _apply(_conn.cursor())
        return
    with get_db() as conn:
        _apply(conn.cursor())


def get_blob(hash_value: str) -> Optional[dict]:
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM sync_blobs WHERE hash = %s", (hash_value,))
        row = cursor.fetchone()
    if not row:
        return None
    blob = row_to_dict(row)
    blob["holders"] = _load(blob.get("holders"), []) or []
    blob["present"] = bool(blob.get("present"))
    return blob


def missing_blobs(limit: int = 50) -> List[dict]:
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM sync_blobs WHERE present = FALSE ORDER BY updated_at LIMIT %s", (limit,))
        rows = rows_to_list(cursor.fetchall())
    for row in rows:
        row["holders"] = _load(row.get("holders"), []) or []
    return rows


# ---------------------------------------------------------------------------
# Catalog cursors (owner-ordered transcript publishing)
# ---------------------------------------------------------------------------

def catalog_cursor(cursor, session_id: str) -> int:
    cursor.execute("SELECT published_seq FROM network_catalog_cursors WHERE session_id = %s", (session_id,))
    row = cursor.fetchone()
    return int(row["published_seq"]) if row else 0


def set_catalog_cursor(cursor, session_id: str, published_seq: int) -> None:
    cursor.execute(
        """INSERT INTO network_catalog_cursors (session_id, published_seq, updated_at) VALUES (%s, %s, %s)
           ON CONFLICT (session_id) DO UPDATE SET published_seq = EXCLUDED.published_seq, updated_at = EXCLUDED.updated_at""",
        (session_id, published_seq, _now()))


# ---------------------------------------------------------------------------
# Transcript backfill (receiving side of a copy that left transcripts out)
# ---------------------------------------------------------------------------

def merge_watermarks(*maps: Dict[str, Dict[str, int]]) -> Dict[str, Dict[str, int]]:
    """Element-wise maximum of ``{origin: {incarnation: seq}}`` maps."""
    out: Dict[str, Dict[str, int]] = {}
    for marks in maps:
        for origin, streams in (marks or {}).items():
            bucket = out.setdefault(origin, {})
            for incarnation, seq in (streams or {}).items():
                bucket[str(incarnation)] = max(int(bucket.get(str(incarnation), 0)), int(seq))
    return out


def backfill_state(_conn=None) -> Optional[dict]:
    def _query(cursor):
        cursor.execute("SELECT * FROM network_transcript_backfill_state WHERE id = 1")
        row = cursor.fetchone()
        if not row:
            return None
        state = row_to_dict(row)
        state["floor"] = _load(state.get("floor"), {})
        state["generation"] = int(state.get("generation") or 1)
        return state
    if _conn is not None:
        return _query(_conn.cursor())
    with get_db() as conn:
        return _query(conn.cursor())


def lock_backfill(cursor, *, exclusive: bool = False) -> Optional[dict]:
    """Lock the backfill state row (shared, or for update) and return it.

    Lock order everywhere: ``network_state`` first, then this row, then the
    per-session rows. A registration (``start_backfill``) takes it for update;
    applying a reply takes it shared, so the two never interleave.
    """
    cursor.execute("SELECT * FROM network_transcript_backfill_state WHERE id = 1 "
                   + ("FOR UPDATE" if exclusive else "FOR SHARE"))
    row = cursor.fetchone()
    if not row:
        return None
    state = row_to_dict(row)
    state["floor"] = _load(state.get("floor"), {})
    state["generation"] = int(state.get("generation") or 1)
    return state


def start_backfill(cursor, *, publisher: str, floor: Dict[str, Dict[str, int]], session_ids: List[str]) -> int:
    """Record the transcripts a copy left out, every session from the start. Returns the generation.

    A copy registered on top of an unfinished one keeps the higher floor,
    starts every session over and bumps the generation: the new copy was
    taken because operations were missing, so a session finished earlier may
    lack events again, and a reply fetched for the old floor must not count.
    The caller holds the ``network_state`` lock (the copy's last transaction).
    """
    current = lock_backfill(cursor, exclusive=True)
    merged = merge_watermarks(current["floor"] if current else {}, floor)
    generation = (current["generation"] + 1) if current else 1
    now = _now()
    cursor.execute(
        """INSERT INTO network_transcript_backfill_state (id, publisher, floor, generation, stalled_since,
                                                          created_at, updated_at)
           VALUES (1, %s, %s, %s, NULL, %s, %s)
           ON CONFLICT (id) DO UPDATE SET publisher = EXCLUDED.publisher, floor = EXCLUDED.floor,
               generation = EXCLUDED.generation, stalled_since = NULL, updated_at = EXCLUDED.updated_at""",
        (publisher, _json(merged), generation, now, now))
    cursor.execute("DELETE FROM network_transcript_backfill")
    _insert_rows(cursor, "network_transcript_backfill", ("session_id", "priority", "after_seq", "done", "updated_at"),
                 [(session_id, priority, 0, False, now) for priority, session_id in enumerate(session_ids)], batch=500)
    return generation


def backfill_stalled(generation: int, *, stalled: bool, now: int) -> Optional[int]:
    """Note whether no source could serve (``stalled``); returns since when it has been stalled."""
    with get_db() as conn:
        cursor = conn.cursor()
        state = lock_backfill(cursor, exclusive=True)
        if state is None or state["generation"] != generation:
            return None
        since = state.get("stalled_since")
        if not stalled:
            if since is not None:
                cursor.execute("UPDATE network_transcript_backfill_state SET stalled_since = NULL WHERE id = 1")
            return None
        if since is None:
            cursor.execute("UPDATE network_transcript_backfill_state SET stalled_since = %s WHERE id = 1", (now,))
            return now
        return int(since)


def backfill_next(cursor, *, limit: int, first: Optional[List[str]] = None) -> List[dict]:
    """Sessions still to copy: those named in ``first`` (in that order), then newest first."""
    picked: List[dict] = []
    wanted = [sid for sid in dict.fromkeys(first or []) if isinstance(sid, str)][:limit]
    if wanted:
        cursor.execute("SELECT session_id, after_seq FROM network_transcript_backfill WHERE done = FALSE "
                       f"AND session_id IN ({', '.join(['%s'] * len(wanted))})", tuple(wanted))
        found = {r["session_id"]: int(r["after_seq"]) for r in cursor.fetchall()}
        picked = [{"id": sid, "after": found[sid]} for sid in wanted if sid in found]
    if len(picked) < limit:
        cursor.execute("SELECT session_id, after_seq FROM network_transcript_backfill WHERE done = FALSE "
                       "ORDER BY priority LIMIT %s", (limit + len(picked),))
        chosen = {p["id"] for p in picked}
        for r in cursor.fetchall():
            if len(picked) >= limit:
                break
            if r["session_id"] not in chosen:
                picked.append({"id": r["session_id"], "after": int(r["after_seq"])})
    return picked


def backfill_position(cursor, session_id: str) -> Optional[dict]:
    """The session's row, locked for its update (the shim ignores FOR UPDATE)."""
    cursor.execute("SELECT session_id, after_seq, done FROM network_transcript_backfill WHERE session_id = %s "
                   "FOR UPDATE", (session_id,))
    row = cursor.fetchone()
    return row_to_dict(row) if row else None


def backfill_advance(cursor, session_id: str, *, after_seq: int, done: bool) -> None:
    cursor.execute("UPDATE network_transcript_backfill SET after_seq = %s, done = %s, updated_at = %s "
                   "WHERE session_id = %s", (after_seq, bool(done), _now(), session_id))


def backfill_counts(_conn=None) -> Tuple[int, int]:
    """``(sessions done, sessions in all)`` of the pending backfill."""
    def _query(cursor):
        cursor.execute("SELECT COUNT(*) AS total, SUM(CASE WHEN done THEN 1 ELSE 0 END) AS done "
                       "FROM network_transcript_backfill")
        row = cursor.fetchone()
        return int(row["done"] or 0), int(row["total"] or 0)
    if _conn is not None:
        return _query(_conn.cursor())
    with get_db() as conn:
        return _query(conn.cursor())


def backfill_session_pending(session_id: str) -> bool:
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT 1 FROM network_transcript_backfill WHERE session_id = %s AND done = FALSE",
                       (session_id,))
        return cursor.fetchone() is not None


def transcript_repairs_due(limit: int, now: int) -> List[str]:
    """Sessions whose whole-log reinstall may be tried now, least recently tried first.

    Eligibility is in the query, so sessions that keep failing cannot fill the
    page and hide one whose owner is reachable.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT session_id FROM network_transcript_repairs WHERE not_before <= %s "
                       "ORDER BY not_before, session_id LIMIT %s", (now, limit))
        return [row["session_id"] for row in cursor.fetchall()]


def transcript_repair_token(cursor, session_id: str) -> Optional[str]:
    """The queue entry's token, new each time the session is marked; None when not queued."""
    cursor.execute("SELECT token FROM network_transcript_repairs WHERE session_id = %s", (session_id,))
    row = cursor.fetchone()
    return None if row is None else str(row["token"])


def defer_transcript_repair(session_id: str, *, now: int, base: float, ceiling: float) -> None:
    """Try this reinstall again later: ``base`` seconds, doubling up to ``ceiling``."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT attempts FROM network_transcript_repairs WHERE session_id = %s FOR UPDATE",
                       (session_id,))
        row = cursor.fetchone()
        if row is None:
            return
        attempts = int(row["attempts"]) + 1
        delay = min(ceiling, base * 2 ** min(attempts - 1, 16))
        cursor.execute("UPDATE network_transcript_repairs SET attempts = %s, not_before = %s WHERE session_id = %s",
                       (attempts, now + int(delay), session_id))


def clear_transcript_repair(cursor, session_id: str) -> None:
    cursor.execute("DELETE FROM network_transcript_repairs WHERE session_id = %s", (session_id,))


def max_event_seq(session_id: str) -> int:
    """The highest seq this worker holds for a session (0 for none)."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT MAX(seq) AS s FROM session_events WHERE session_id = %s", (session_id,))
        row = cursor.fetchone()
        return int(row["s"] or 0) if row else 0


def finish_backfill(generation: int, _conn=None) -> bool:
    """Forget the backfill once every session of ``generation`` is done; True when it was finished.

    The state row is locked for update first, so a registration committing
    meanwhile is either seen (another generation: nothing is deleted) or
    waits until this transaction ends.
    """
    def _query(cursor):
        state = lock_backfill(cursor, exclusive=True)
        if state is None or state["generation"] != generation:
            return False
        cursor.execute("SELECT 1 FROM network_transcript_backfill WHERE done = FALSE LIMIT 1")
        if cursor.fetchone() is not None:
            return False
        cursor.execute("DELETE FROM network_transcript_backfill")
        cursor.execute("DELETE FROM network_transcript_backfill_state WHERE id = 1 AND generation = %s", (generation,))
        return True
    if _conn is not None:
        return _query(_conn.cursor())
    with get_db() as conn:
        return _query(conn.cursor())


def exchange_batch(watermarks: dict, *, limit: int = 500, lane: Optional[str] = None,
                   exclude_origin: str | None = None) -> tuple[List[dict], dict, bool]:
    """Read one frontier for a bounded batch and its snapshot-gap check."""
    with get_db() as conn:
        heads = local_watermarks(conn)
        if _has_retired_settings_tail(conn.cursor(), watermarks, exclude_origin):
            return [], heads, True
        # A normal gap still advertises reconciliation, but available deltas
        # can flow while a peer is unable to serve a snapshot during backfill.
        snapshot = requires_snapshot(watermarks, exclude_origin=exclude_origin,
                                     _conn=conn, _heads=heads, _check_retired_tail=False)
        ops = ops_since(watermarks, limit=limit, lane=lane, exclude_origin=exclude_origin,
                        _conn=conn, _heads=heads)
        from app.network import nested_secret_sync
        if not nested_secret_sync.ops_compatible(ops, exclude_origin, conn.cursor()):
            # Signed history cannot be rewritten or filtered without stream
            # holes. An old peer must adopt a ciphertext-form state copy.
            return [], heads, True
        return ops, heads, snapshot


def preserved_builtin_ids(_conn=None) -> List[str]:
    """Local agent projections that can change without advancing the sync log."""
    def _query(conn):
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM agents WHERE id IN (%s, %s) AND is_builtin = FALSE ORDER BY id",
                       ("general-purpose", "frontend-designer"))
        return [row["id"] for row in cursor.fetchall()]
    if _conn is not None:
        return _query(_conn)
    with get_db() as conn:
        return _query(conn)


def _has_retired_settings_tail(cursor, watermarks: dict, exclude_origin: str | None) -> bool:
    from app.network import policy
    retired_keys = policy.RETIRED_SHARED_SETTING_KEYS
    if not retired_keys:
        return False
    # Look up the few retired rows by (collection, record_id). Do not filter a
    # signed stream in place: peers behind those rows need a snapshot instead.
    placeholders = ", ".join(["%s"] * len(retired_keys))
    cursor.execute("SELECT origin_device_id, incarnation, MAX(seq) AS seq FROM sync_ops "
                   f"WHERE collection='system_settings' AND record_id IN ({placeholders}) "
                   "GROUP BY origin_device_id, incarnation", retired_keys)
    retired: Dict[str, Dict[str, int]] = {}
    for row in cursor.fetchall():
        retired.setdefault(row["origin_device_id"], {})[str(row["incarnation"])] = int(row["seq"])
    return any(seq > int((watermarks.get(origin) or {}).get(incarnation, 0))
               for origin, streams in takable_streams(watermarks, retired, exclude_origin).items()
               for incarnation, seq in streams.items())


def requires_snapshot(watermarks: dict, *, exclude_origin: str | None = None,
                      check_tail_compatibility: bool = False, _conn=None,
                      _heads: Optional[Dict[str, Dict[str, int]]] = None,
                      _check_retired_tail: bool = True) -> bool:
    """Detect log gaps; only cached snapshots need whole-tail compatibility.

    Normal exchanges validate just the bounded batch they are about to send.
    """
    def _query(conn):
        cursor = conn.cursor()
        heads = local_watermarks(conn) if _heads is None else _heads
        # An upgrade can preserve a starter role solely because it has permission
        # rules. Its ordinary-agent projection is local upkeep at the original
        # clock, so no agent op precedes the pending permission op. A peer that
        # retired its unchanged copy needs a state copy, not an endless FK retry.
        # Use the existing signed snapshot protocol; never mint a winning clock.
        permission_only_projection = None
        legacy_recipient = None
        protected = ()
        from app.network import policy
        if _check_retired_tail and _has_retired_settings_tail(cursor, watermarks, exclude_origin):
            return True
        for origin, streams in takable_streams(watermarks, heads, exclude_origin).items():
            for incarnation, head in streams.items():
                last = int((watermarks.get(origin) or {}).get(str(incarnation), 0))
                if last >= head:
                    continue
                cursor.execute("""SELECT COUNT(*) AS n FROM sync_ops WHERE origin_device_id=%s
                                  AND incarnation=%s AND seq>%s AND seq<=%s""",
                               (origin, int(incarnation), last, head))
                if int(cursor.fetchone()["n"]) != head - last:
                    return True
                if check_tail_compatibility and legacy_recipient is None:
                    from app.network import nested_secret_sync
                    legacy_recipient = exclude_origin is not None and not nested_secret_sync.enabled(cursor, recipient=exclude_origin)
                    if legacy_recipient:
                        protected = tuple(c.name for c in policy.COLLECTIONS.values() if c.map_secrets is not None)
                if legacy_recipient and protected:
                    # A retained tail can still be unservable to this receiver.
                    # Inspect the entire protected tail, not just the next batch:
                    # otherwise both state caches can repeatedly return a frontier
                    # that exchange will always refuse further along the stream.
                    placeholders = ", ".join(["%s"] * len(protected))
                    cursor.execute("SELECT envelope FROM sync_ops WHERE origin_device_id=%s "
                                   "AND incarnation=%s AND seq>%s AND seq<=%s "
                                   f"AND collection IN ({placeholders})",
                                   (origin, int(incarnation), last, head, *protected))
                    ops = [_load(row["envelope"], {}) for row in cursor.fetchall()]
                    if not nested_secret_sync.ops_compatible(ops, exclude_origin, cursor):
                        return True
                if permission_only_projection is None:
                    cursor.execute("SELECT * FROM agents WHERE id IN (%s, %s) AND is_builtin = FALSE",
                                   ("general-purpose", "frontend-designer"))
                    from app.core.builtin_retirement import is_untouched_builtin
                    permission_only_projection = any(is_untouched_builtin(dict(row)) for row in cursor.fetchall())
                if permission_only_projection:
                    # The rule may already be deleted locally, so joining its
                    # current row would miss an earlier upsert still owed to the
                    # peer. Conservatively copy for any lagging permission op.
                    # Once the copy advances its frontier this is false again.
                    cursor.execute("""SELECT 1 FROM sync_ops WHERE origin_device_id=%s
                                      AND incarnation=%s AND seq>%s AND seq<=%s
                                      AND collection='permission_rules' LIMIT 1""",
                                   (origin, int(incarnation), last, head))
                    if cursor.fetchone() is not None:
                        return True
        return False
    if _conn is not None:
        return _query(_conn)
    with get_db() as conn:
        return _query(conn)
