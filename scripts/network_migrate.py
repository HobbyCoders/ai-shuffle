"""Move one install's session data out of a shared database into its own.

Shared-database clusters are retired: every worker owns a private database
and joins the others as a network device. Settings, profiles, keys and the
session catalog travel through the network once the new worker is enrolled,
but the executing state of the sessions an install ran (transcripts, the
fluid node tree, session store entries, messages) has to move once, from
the shared database to that install's new database. This tool does that.

On the install being migrated, pointing at the SHARED database:

    python -m scripts.network_migrate export --instance-id <its instance id> --out sessions.json

Then, after the install has been given a fresh database and has joined the
network (so its device id exists), pointing at the NEW database:

    python -m scripts.network_migrate import --bundle sessions.json

Rows are copied with ``INSERT ... ON CONFLICT DO NOTHING``; re-running an
import is harmless. Coordination rows (runs, turns, wakeups, checkouts) are
never copied: the new worker re-materializes them. ``--dry-run`` reports
counts only.
"""
from __future__ import annotations

import argparse
import base64
import json
import sys
from datetime import date, datetime
from itertools import groupby, islice
from operator import itemgetter
from typing import Any, Dict, Iterable, List

BUNDLE_VERSION = 1

# (table, column that names the session)
SESSION_TABLES = (
    ("sessions", "id"),
    ("session_messages", "session_id"),
    ("session_events", "session_id"),
    ("session_event_counters", "session_id"),
    ("session_store_entries", "session_id"),
    ("session_store_summaries", "session_id"),
    ("session_tags", "session_id"),
    ("queued_messages", "session_id"),
    ("connector_sessions", "session_id"),
    ("upload_blobs", "session_id"),
    ("pending_interactions", "session_id"),
    ("usage_log", "session_id"),
)
# Fluid transcript tables are keyed by the SDK session id.
FLUID_TABLES = (
    ("fluid_sessions", "session_id"),
    ("fluid_session_nodes", "session_id"),
)
# The display log's name, in the database and in a bundle. Older events are packed
# (app.db.session_event_store), and a bundle always carries plain rows.
DISPLAY_LOG = "session_events"
DISPLAY_BLOCKS = "session_event_blocks"
# The fluid event log's name in a bundle. app.db.fluid_event_store reads and
# writes it: older events are packed, and a bundle always carries plain rows.
EVENT_LOG = "fluid_session_events"
EVENT_BLOCKS = "fluid_session_event_blocks"


def _encode(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"__bytes__": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, (datetime, date)):
        return {"__datetime__": value.isoformat()}
    if isinstance(value, (dict, list)):
        return {"__json__": json.dumps(value, default=str)}
    return value


def _decode(value: Any) -> Any:
    if isinstance(value, dict):
        if "__bytes__" in value:
            return base64.b64decode(value["__bytes__"])
        if "__datetime__" in value:
            return value["__datetime__"]
        if "__json__" in value:
            return value["__json__"]
    return value


def _table_exists(cursor, table: str) -> bool:
    cursor.execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema = current_schema() AND table_name = %s", (table,),
    )
    return cursor.fetchone() is not None


def _column_exists(cursor, table: str, column: str) -> bool:
    cursor.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = %s AND column_name = %s", (table, column),
    )
    return cursor.fetchone() is not None


def _rows(cursor, table: str, column: str, ids: List[str]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for start in range(0, len(ids), 200):
        chunk = ids[start:start + 200]
        placeholders = ",".join(["%s"] * len(chunk))
        cursor.execute(f"SELECT * FROM {table} WHERE {column} IN ({placeholders})", tuple(chunk))
        out.extend({k: _encode(v) for k, v in dict(r).items()} for r in cursor.fetchall())
    return out


def _display_rows(cursor, session_ids: List[str]) -> List[Dict[str, Any]]:
    from app.db import session_event_store
    columns = session_event_store.COLUMNS
    if _column_exists(cursor, DISPLAY_LOG, "history_index_state"):
        columns += ("history_index_state",)
    return [{k: _encode(v) for k, v in row.items()}
            for session_id in session_ids for row in session_event_store.read(cursor, session_id, columns)]


def _not_packed(cursor, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The events that no block already holds. The insert's ON CONFLICT cannot see
    a packed event, and a write into a packed range is refused: a block without
    one of the bundle's events becomes rows again first."""
    from app.db import session_event_store
    kept: List[Dict[str, Any]] = []
    for session_id, log in groupby(rows, key=itemgetter("session_id")):
        events = list(log)

        def missing() -> List[Dict[str, Any]]:
            inside = session_event_store.in_blocks(cursor, session_id, [int(row["seq"]) for row in events])
            there = session_event_store.rows_of(cursor, [f"{session_id}|{seq}" for seq in sorted(inside)])
            packed = session_event_store.packed_ids(cursor, session_id, [row["id"] for row in events])
            return [row for row in events if f"{session_id}|{int(row['seq'])}" not in there and row["id"] not in packed]

        found = missing()
        if session_event_store.in_blocks(cursor, session_id, [int(row["seq"]) for row in found]):
            session_event_store.lock(cursor, session_id)
            for row in found:
                seq = int(row["seq"])
                session_event_store.make_writable(cursor, session_id, low=seq, high=seq)
            found = missing()
        if found:
            session_event_store.forget_mark(cursor, session_id)
        kept += found
    return kept


def export_bundle(instance_id: str) -> Dict[str, Any]:
    from app.db.base import get_db
    bundle: Dict[str, Any] = {"version": BUNDLE_VERSION, "instance_id": instance_id, "tables": {}}
    with get_db() as conn:
        cursor = conn.cursor()
        # Export one consistent snapshot, not independently committed tables.
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        cursor.execute("SELECT id, sdk_session_id FROM sessions WHERE instance_id = %s", (instance_id,))
        sessions = [dict(r) for r in cursor.fetchall()]
        session_ids = [s["id"] for s in sessions]
        sdk_ids = [s["sdk_session_id"] for s in sessions if s.get("sdk_session_id")]
        bundle["session_ids"] = session_ids
        if session_ids and _table_exists(cursor, "turns"):
            placeholders = ", ".join("%s" for _ in session_ids)
            cursor.execute(
                f"SELECT COUNT(*) AS n FROM turns WHERE session_id IN ({placeholders}) "
                "AND state IN ('queued', 'running', 'interrupting', 'draining')", tuple(session_ids),
            )
            if int(cursor.fetchone()["n"]):
                raise RuntimeError("Drain queued/running turns and stop all shared-database writers before export")
        for table, column in SESSION_TABLES:
            if _table_exists(cursor, table) and session_ids:
                if table == DISPLAY_LOG and _table_exists(cursor, DISPLAY_BLOCKS):
                    bundle["tables"][table] = _display_rows(cursor, session_ids)
                else:
                    bundle["tables"][table] = _rows(cursor, table, column, session_ids)
        for table, column in FLUID_TABLES:
            if _table_exists(cursor, table) and sdk_ids:
                bundle["tables"][table] = _rows(cursor, table, column, sdk_ids)
        if sdk_ids and not _table_exists(cursor, EVENT_BLOCKS):
            # A shared database no version with packed events has started on:
            # every event is a row. The store itself refuses such a database.
            if _table_exists(cursor, EVENT_LOG):
                bundle["tables"][EVENT_LOG] = _rows(cursor, EVENT_LOG, "session_id", sdk_ids)
        elif sdk_ids:
            from app.db import fluid_event_store
            bundle["tables"][EVENT_LOG] = [
                {"session_id": sdk_id, "seq": row["seq"], "event": _encode(row["event"])}
                for sdk_id in sdk_ids for row in fluid_event_store.read(cursor, sdk_id)]
        for table in ("checkouts", "artifacts"):
            if _table_exists(cursor, table) and _column_exists(cursor, table, "runner_id"):
                cursor.execute(f"SELECT * FROM {table} WHERE runner_id = %s", (instance_id,))
                bundle["tables"][table] = [{k: _encode(v) for k, v in dict(r).items()} for r in cursor.fetchall()]
    return bundle


def _import_events(cursor, rows: List[Dict[str, Any]]) -> int:
    from app.db import fluid_event_store
    inserted = 0
    for session_id, log in groupby(rows, key=itemgetter("session_id")):
        while part := [(row["seq"], json.loads(_decode(row["event"]))) for row in islice(log, 200)]:
            inserted += len(part) - len(fluid_event_store.append(cursor, session_id, part))
    return inserted


def _raise_counters_to_log(cursor) -> None:
    """Raise every missing or lagging counter to its session's highest ``seq``.

    The next append takes its seq from it. A counter that is ahead stays. Only
    for a database nothing else writes to: a chat cleared meanwhile would get
    its old counter back.
    """
    cursor.execute("""
        INSERT INTO session_event_counters (session_id, next_seq)
        WITH heads AS MATERIALIZED (
            SELECT s.id AS session_id,
                (SELECT MAX(e.seq) FROM session_events e WHERE e.session_id = s.id) AS top
            FROM sessions s)
        SELECT h.session_id, h.top FROM heads h
        LEFT JOIN session_event_counters k ON k.session_id = h.session_id
        WHERE h.top > COALESCE(k.next_seq, -1)
        ORDER BY h.session_id
        ON CONFLICT (session_id) DO UPDATE SET next_seq = CASE
            WHEN session_event_counters.next_seq > EXCLUDED.next_seq THEN session_event_counters.next_seq
            ELSE EXCLUDED.next_seq END""")


def import_bundle(bundle: Dict[str, Any], *, dry_run: bool = False) -> Dict[str, int]:
    from app.db.base import get_db
    if bundle.get("version") != BUNDLE_VERSION:
        raise SystemExit("Unsupported bundle version")
    counts: Dict[str, int] = {}
    order = [t for t, _ in SESSION_TABLES] + [t for t, _ in FLUID_TABLES] + ["checkouts", "artifacts"]
    with get_db() as conn:
        cursor = conn.cursor()
        try:
            from app.network import engine
            ctx = engine.context()
        except Exception:  # noqa: BLE001
            ctx = None
        device_id = ctx.device_id if ctx else None
        for table in order:
            rows = [dict(row) for row in bundle.get("tables", {}).get(table) or []]
            if not rows or not _table_exists(cursor, table):
                counts[table] = 0
                continue
            if table == DISPLAY_LOG:
                rows = _not_packed(cursor, rows)
                if not rows:
                    counts[table] = 0
                    continue
            columns = [c for c in rows[0].keys() if _column_exists(cursor, table, c)]
            if table == "sessions" and device_id and "owner_device_id" in columns:
                for row in rows:
                    row["owner_device_id"] = device_id
            inserted = 0
            for row in rows:
                values = tuple(_decode(row.get(c)) for c in columns)
                cursor.execute(
                    f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join(['%s'] * len(columns))}) "
                    f"ON CONFLICT DO NOTHING", values)
                inserted += cursor.rowcount or 0
                if table == "sessions":
                    # Joining has already created a catalog mirror, but it
                    # deliberately omits execution-local state such as the SDK
                    # resume handle. Restore missing local fields without
                    # overwriting newer shared metadata or an existing resume.
                    from app.network import policy
                    local_columns = [c for c in policy.collection("sessions").local_fields if c in columns]
                    if local_columns:
                        cursor.execute(
                            "UPDATE sessions SET " + ", ".join(
                                f"{c} = COALESCE({c}, %s)" for c in local_columns
                            ) + " WHERE id = %s",
                            tuple(_decode(row.get(c)) for c in local_columns) + (row["id"],),
                        )
            counts[table] = inserted
        counts[EVENT_LOG] = _import_events(cursor, bundle.get("tables", {}).get(EVENT_LOG) or [])
        if bundle.get("tables", {}).get("session_events"):
            # A session already here keeps its own counter row above, and an
            # older bundle may carry none. Replays repair an earlier import too.
            _raise_counters_to_log(cursor)
        if dry_run:
            conn.rollback()
    return counts


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    exp = sub.add_parser("export", help="write the sessions an install owns to a bundle (run against the shared database)")
    exp.add_argument("--instance-id", required=True)
    exp.add_argument("--out", required=True)
    imp = sub.add_parser("import", help="load a bundle into this worker's private database")
    imp.add_argument("--bundle", required=True)
    imp.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)

    from app.core.startup import init_core  # noqa: F401  (pool + schema)
    from app.db.base import init_pool
    from app.core.config import settings
    init_pool(min_conn=1, max_conn=2)
    if args.command == "export":
        bundle = export_bundle(args.instance_id)
        with open(args.out, "w", encoding="utf-8") as stream:
            json.dump(bundle, stream)
        sizes = {t: len(r) for t, r in bundle["tables"].items()}
        print(json.dumps({"instance_id": args.instance_id, "sessions": len(bundle["session_ids"]), "rows": sizes}, indent=2))
        return 0
    with open(args.bundle, "r", encoding="utf-8") as stream:
        bundle = json.load(stream)
    counts = import_bundle(bundle, dry_run=args.dry_run)
    print(json.dumps({"dry_run": args.dry_run, "inserted": counts, "instance_id": settings.effective_instance_id}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
