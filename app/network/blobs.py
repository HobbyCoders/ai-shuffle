"""Content-addressed blobs: artifacts and note attachments, fetched on demand.

A synced record names a hash; the bytes are not in the envelope. Every
device that holds the bytes serves them in encrypted parts at
``/peer/blob/{hash}/parts/{index}`` (``peer_files``); a device that
materialized a record without bytes asks online holders (the owner first)
and stores what it gets. ``sync_blobs`` tracks what is present and who else
has it.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
import uuid
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

import httpx

from app.db import network as store
from app.db.async_database import run_sync
from app.db.base import get_db
from app.network import engine, transport

logger = logging.getLogger(__name__)

MAX_BLOB_BYTES = 256 * 1024 * 1024

#: A kept file no conflict names is removed only once it is this old, so a
#: sweep never takes bytes whose conflict an apply has not committed yet.
KEPT_GRACE_SECONDS = 24 * 3600

_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
#: Serializes writing a kept file with the sweep's age check and removal.
_kept_lock = threading.Lock()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Kept attachment bytes (#1693)
# ---------------------------------------------------------------------------
#
# ``note_attachments.data`` is a local field: no op carries the bytes. When a
# peer's winning deletion removes an attachment row this worker holds (the
# note's ``ON DELETE CASCADE``, or the attachment's own tombstone) and the
# loss is recorded as a conflict, the bytes are copied here first, so the
# ``blob_hash`` the conflict names stays readable (and servable to peers).
# The copy lives as long as a conflict names its hash. Copies are filed by
# network: only the network that kept them can read them, and after a switch
# the sweep reclaims the old network's copies (its conflicts left with it).

def _kept_root() -> Path:
    from app.core.config import settings
    return settings.effective_data_dir / "network-kept-blobs"


def _kept_folder(network_id: Optional[str]) -> Optional[str]:
    # The network id is never a path by itself.
    return sha256(str(network_id).encode())[:32] if network_id else None


def _kept_path(hash_value: str, network_id: Optional[str]) -> Optional[Path]:
    folder = _kept_folder(network_id)
    if folder is None or not isinstance(hash_value, str) or not _HASH_RE.match(hash_value):
        return None
    return _kept_root() / folder / hash_value[:2] / hash_value


def _kept_file(hash_value: str, network_id: Optional[str]) -> Optional[Path]:
    path = _kept_path(hash_value, network_id)
    return path if path is not None and path.is_file() else None


def _network_id(cursor) -> Optional[str]:
    cursor.execute("SELECT network_id FROM network_state WHERE id = 1")
    row = cursor.fetchone()
    return row["network_id"] if row else None


def keep_attachment_bytes(row: Mapping[str, Any], network_id: str) -> None:
    """Copy a note attachment row's bytes out of the row before it is removed.

    Raises ``engine.TransientApplyError`` when the copy cannot be written:
    the deletion waits rather than destroy the only copy.
    """
    data, digest = row.get("data"), row.get("blob_hash")
    if data is None or not digest:
        return  # no bytes here to lose
    data = data.tobytes() if isinstance(data, memoryview) else bytes(data)
    path = _kept_path(digest, network_id)
    if path is None or sha256(data) != digest:
        logger.warning("Attachment %s does not match its hash; its bytes are not kept", row.get("id"))
        return
    with _kept_lock:
        try:
            if path.is_file():
                os.utime(path)  # restart the grace period for this new keep
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.tmp-{uuid.uuid4().hex}")
            try:
                with open(tmp, "wb") as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, path)
            finally:
                if tmp.exists():
                    tmp.unlink()
        except OSError as exc:
            raise engine.TransientApplyError(f"could not keep attachment bytes: {exc}") from exc


def _named_by_conflict(hash_value: str) -> bool:
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT 1 FROM sync_conflicts WHERE collection = %s AND losing_record ->> 'blob_hash' = %s "
                       "LIMIT 1", ("note_attachments", hash_value))
        return cursor.fetchone() is not None


def sweep_kept(hash_value: Optional[str] = None) -> int:
    """Remove kept bytes no conflict names any more (all, or one hash's), in
    every network's folder. Conflicts belong to the current network, so they
    protect only its folder: a former network's copies are only aged."""
    root = _kept_root()
    if not root.is_dir():
        return 0
    with get_db() as conn:
        current = _kept_folder(_network_id(conn.cursor()))
    if hash_value is not None:
        if not isinstance(hash_value, str) or not _HASH_RE.match(hash_value):
            return 0
        paths = sorted(root.glob(f"*/{hash_value[:2]}/{hash_value}"))
    else:
        paths = sorted(root.glob("*/??/*"))
    removed = 0
    for path in paths:
        name = path.name.split(".tmp-", 1)[0]
        if not _HASH_RE.match(name):
            continue
        # A temp file is a write a crash interrupted: never named, only aged.
        if name == path.name and path.parent.parent.name == current and _named_by_conflict(name):
            continue
        with _kept_lock:
            try:
                if path.stat().st_mtime > time.time() - KEPT_GRACE_SECONDS:
                    continue
                path.unlink()
                removed += 1
            except FileNotFoundError:
                pass
            except OSError:
                logger.warning("Could not remove kept attachment bytes %s", name[:12], exc_info=True)
    return removed


# ---------------------------------------------------------------------------
# Local inventory
# ---------------------------------------------------------------------------

def backfill_attachment_hashes() -> int:
    """Stamp ``blob_hash`` on attachments that predate the network."""
    updated = 0
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id, data FROM note_attachments WHERE blob_hash IS NULL AND data IS NOT NULL")
        rows = [dict(r) for r in cursor.fetchall()]
        for row in rows:
            data = row["data"]
            if isinstance(data, memoryview):
                data = data.tobytes()
            if data is None:
                continue
            digest = sha256(bytes(data))
            cursor.execute("UPDATE note_attachments SET blob_hash = %s WHERE id = %s", (digest, row["id"]))
            store.upsert_blob(digest, size=len(data), present=True, _conn=conn)
            updated += 1
    return updated


def register_present(hash_value: str, size: int) -> None:
    ctx = engine.context()
    store.upsert_blob(hash_value, size=size, present=True, holder=ctx.device_id if ctx else None)


def read_local(hash_value: str, *, _conn=None) -> Optional[bytes]:
    """Bytes for a hash from the artifact store, a note attachment or kept
    attachment bytes, else None."""
    try:
        from app.core.artifact_store import artifact_path
        path = artifact_path(hash_value)
        if path is not None:
            return path.read_bytes()
    except Exception:  # noqa: BLE001
        pass
    network_id = None
    with nullcontext(_conn) if _conn is not None else get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT data FROM note_attachments WHERE blob_hash = %s AND data IS NOT NULL LIMIT 1", (hash_value,))
        row = cursor.fetchone()
        if not (row and row["data"] is not None):
            network_id = _network_id(cursor)
    if row and row["data"] is not None:
        data = row["data"]
        return data.tobytes() if isinstance(data, memoryview) else bytes(data)
    try:
        kept = _kept_file(hash_value, network_id)
        if kept is not None:
            return kept.read_bytes()
    except OSError:
        pass
    return None


def read_local_range(hash_value: str, offset: int, length: int) -> Optional[Tuple[bytes, int]]:
    """``(bytes[offset:offset+length], total size)`` without loading a whole file, else None.

    A file-backed blob is seeked; a database-backed one is read once per call.
    """
    try:
        from app.core.artifact_store import artifact_path
        path = artifact_path(hash_value)
        if path is None and _HASH_RE.match(hash_value or ""):
            with get_db() as conn:
                path = _kept_file(hash_value, _network_id(conn.cursor()))
        if path is not None:
            size = path.stat().st_size
            with open(path, "rb") as fh:
                fh.seek(offset)
                return fh.read(max(0, length)), size
    except Exception:  # noqa: BLE001
        pass
    data = read_local(hash_value)
    if data is None:
        return None
    return data[offset:offset + max(0, length)], len(data)


def note_missing(hash_value: str, size: int, holder: Optional[str], *, _cursor=None) -> None:
    """A record arrived whose bytes we do not have."""
    # Read on the caller's transaction: an apply must not hold a second pool
    # connection (or, on a shared one, commit its savepoints away).
    data = read_local(hash_value, _conn=getattr(_cursor, "connection", None))
    if data is not None:
        # Bytes held under another name (kept, an artifact, another
        # attachment): give them to an attachment row that lacks them, or it
        # would count as present while its download finds nothing.
        with nullcontext(_cursor) if _cursor is not None else get_db() as handle:
            cursor = handle if _cursor is not None else handle.cursor()
            cursor.execute("UPDATE note_attachments SET data = %s WHERE blob_hash = %s AND data IS NULL",
                           (data, hash_value))
        store.upsert_blob(hash_value, size=size, present=True, holder=holder, _cursor=_cursor)
        return
    store.upsert_blob(hash_value, size=size, present=False, holder=holder, _cursor=_cursor)


def store_fetched(hash_value: str, data: bytes) -> bool:
    if sha256(data) != hash_value:
        logger.warning("Blob %s failed its hash check", hash_value[:12])
        return False
    wrote = False
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE note_attachments SET data = %s, size_bytes = %s WHERE blob_hash = %s AND data IS NULL",
                       (data, len(data), hash_value))
        wrote = bool(cursor.rowcount)
        cursor.execute("SELECT 1 FROM artifacts WHERE hash = %s", (hash_value,))
        is_artifact = cursor.fetchone() is not None
    if is_artifact:
        try:
            from app.core.artifact_store import store_bytes
            from app.core.config import settings
            store_bytes(data, runner_id=settings.effective_instance_id)
            wrote = True
        except Exception:  # noqa: BLE001
            logger.warning("Could not store fetched artifact %s", hash_value[:12], exc_info=True)
            # A matching note may have been written, but artifact consumers need
            # the disk copy too. Keep retrying until every referenced sink exists.
            store.upsert_blob(hash_value, size=len(data), present=False)
            return False
    present = wrote or read_local(hash_value) is not None
    store.upsert_blob(hash_value, size=len(data), present=present)
    return present


# ---------------------------------------------------------------------------
# Fetching from peers
# ---------------------------------------------------------------------------

async def fetch_missing(limit: int = 20) -> int:
    ctx = engine.context()
    if ctx is None:
        return 0
    missing = await run_sync(store.missing_blobs, limit)
    if not missing:
        return 0
    fetched = 0
    online = transport.online_devices()
    async with httpx.AsyncClient(follow_redirects=False) as client:
        for blob in missing:
            candidates = [h for h in blob.get("holders") or [] if h in online and h != ctx.device_id]
            candidates += [d for d in online if d not in candidates and d != ctx.device_id]
            for holder in candidates:
                link = transport._links.get(holder)
                if link is None:
                    continue
                try:
                    await link.open(client, ctx)
                    from app.network import peer_files
                    data = await peer_files.fetch(client, link, blob['hash'])
                except (httpx.HTTPError, transport.PeerError, ValueError):
                    continue
                if data is None:
                    continue
                if await run_sync(store_fetched, blob["hash"], data):
                    fetched += 1
                    break
    return fetched


async def fetch_one(hash_value: str) -> bool:
    """Fetch a single blob from any online holder right now (an artifact download)."""
    ctx = engine.context()
    if ctx is None:
        return False
    local = await run_sync(read_local, hash_value)
    if local is not None:
        from app.core.artifact_store import artifact_path
        if artifact_path(hash_value) is not None:
            return True
        # Held here under another name (an attachment, kept bytes): write the
        # artifact file the download serves, as a fetched copy would.
        return await run_sync(store_fetched, hash_value, local)
    existing = await run_sync(store.get_blob, hash_value)
    holders = list((existing or {}).get("holders") or [])
    online = transport.online_devices()
    candidates = [h for h in holders if h in online and h != ctx.device_id]
    candidates += [d for d in online if d not in candidates and d != ctx.device_id]
    async with httpx.AsyncClient(follow_redirects=False) as client:
        for holder in candidates:
            link = transport._links.get(holder)
            if link is None:
                continue
            try:
                await link.open(client, ctx)
                from app.network import peer_files
                data = await peer_files.fetch(client, link, hash_value)
            except (httpx.HTTPError, transport.PeerError, ValueError):
                continue
            if data is not None:
                if await run_sync(store_fetched, hash_value, data):
                    return True
    return False


def blob_status() -> Dict[str, Any]:
    missing = store.missing_blobs(1000)
    return {"missing": len(missing), "bytes_missing": sum(int(b.get("size") or 0) for b in missing)}
