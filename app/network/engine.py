"""The sync engine: outbox, inbox, apply, conflicts, snapshot.

One worker, one private database, one ``NetworkContext`` in memory (this
device's identity, the network it belongs to, the decrypted key ring and the
members it trusts). Everything below runs inside the caller's transaction
cursor so a row write and its outbox entry commit together.

Write path
    ``record(cursor, collection, record_id, row)`` serializes the row,
    compares it with what the network already knows (``sync_records``) and,
    when it changed, bumps the Lamport clock, allocates the next origin
    sequence, seals and signs an envelope and appends it to ``sync_ops``.
    ``scan_collection`` does the same for every row of a table so domain
    code needs no per-function hooks; ``record`` is for hot paths.

Read path
    ``apply_envelope`` verifies, orders (per origin stream, holes are held in
    ``sync_pending``), decrypts, decides by last-writer-wins, materializes the
    row in the domain table, keeps the loser in ``sync_conflicts``, stores the
    envelope for forwarding and advances the watermark. All in one
    transaction.

Bootstrap
    ``snapshot_manifest`` / ``snapshot_chunk`` serve a member the current
    records of every collection; ``open_snapshot_chunk`` + ``apply_snapshot_chunk``
    apply them. A joining worker keeps
    ``bootstrap_state='syncing'`` (no outbox) until the snapshot is complete.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from itertools import groupby
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple
from uuid import uuid4

from app.core import encryption, gemini_provider, native_providers
from app.db import network as store
from app.db import session_event_store
from app.db.base import background_database_work, fetch_dicts, get_db
from app.db.profiles import RETIRED_BUILTIN_IDS
from app.db.session_events import one_wake
from app.network import crypto, envelope as envelope_mod, identity as identity_mod, membership, policy, nested_secret_sync
from app.network.envelope import Envelope, OP_DELETE, OP_UPSERT
from app.network.membership import Member

logger = logging.getLogger(__name__)

_lock = threading.RLock()
_rollback_lock = threading.RLock()


def _network_transition(fn):
    """Serialize enrollment changes with proof-driven identity recovery."""
    from functools import wraps
    @wraps(fn)
    def guarded(*args, **kwargs):
        with _rollback_lock:
            return fn(*args, **kwargs)
    return guarded
_context: Optional["NetworkContext"] = None
_listeners: List[Callable[[List[Tuple[str, str, str]]], None]] = []
_kick: Optional[Callable[[], None]] = None

BOOTSTRAP_READY = "ready"
BOOTSTRAP_SYNCING = "syncing"
_REVISION_TABLES = {"user_preferences", "system_settings", "model_providers"}
_HISTORY_COLLECTIONS = {"session_events", "artifacts", "note_attachments"}
# One atomic subscription credential generation. Ordinary provider edits still
# use row LWW, but must not roll a rotated refresh token back (#207).
# A NULL codex_last_refresh cannot clear a stored bundle: any future sign-out
# must publish a versioned clear rather than an unversioned empty bundle.
_PROVIDER_CREDENTIAL_FIELDS = (
    "auth_mode", "codex_access_token", "codex_refresh_token", "codex_account_id",
    "codex_id_token_expires_at", "codex_last_refresh", "needs_reauth",
)


class _KeepObservation(Exception):
    """Reject a value without adopting its clock/origin as our record's source."""


class _RefusedDeletedSession(_KeepObservation):
    """A live version of a chat this worker deleted as owner (#1308).

    Unlike other rejections, its version IS adopted as the local sync record
    (live, no row): that record is what makes the owner's tombstone owed.
    """


class NotEnrolled(RuntimeError):
    """This worker has no network yet."""


class ApplyError(ValueError):
    """An envelope was rejected for good; the message says why (no secrets).

    A permanent rejection at the head of a stream advances the watermark past
    the operation: the same identity can never carry a different, valid
    operation, so retrying it would only stall everything behind it.
    """


class CannotPublish(Exception):
    """Nothing can be published with this context now; a later pass must try again."""


class TransientApplyError(ApplyError):
    """An envelope cannot be applied *yet* (a key or certificate from another
    stream has not arrived, credential storage is locked). The watermark stays
    put and the peer resends it on the next pass."""


# Storage errors usually describe the operation, not the database. Foreign-key
# violations are the exception: a parent from another stream may arrive later.
# Connection loss, disk exhaustion and other operational errors also retry.
def _permanent_db_errors() -> tuple:
    import sqlite3
    import psycopg2
    return (psycopg2.IntegrityError, psycopg2.DataError, sqlite3.IntegrityError, sqlite3.DataError)


def _savepoint(cursor, statement: str) -> None:
    """PostgreSQL aborts the whole transaction on a statement error, so the
    apply of one op runs under a savepoint. SQLite (the test shim) fails only
    the statement and cannot nest savepoints under the shim; skip it there."""
    if type(cursor).__module__.startswith("psycopg2"):
        from app.db.base import execute_savepoint
        execute_savepoint(cursor, statement)


# Out-of-order ops are buffered per stream. Beyond these bounds a peer is
# either broken or hostile; its later ops are re-requested once the hole fills.
PENDING_CAP_PER_STREAM = 5000
PENDING_WINDOW = 20000

_outbox_held = False
_outbox_device: Optional[str] = None


def hold_outbox(held: bool) -> None:
    """Keep local writes out of the outbox until the transport has compared
    this device's stream with a peer (see ``transport.sync_pass``): a worker
    restored from a backup must learn its new incarnation before it allocates
    sequence numbers that peers already hold under different content."""
    global _outbox_held, _outbox_device
    _outbox_held = bool(held)
    ctx = cached_context()
    _outbox_device = ctx.device_id if held and ctx is not None else None


def outbox_held() -> bool:
    ctx = cached_context()
    return _outbox_held and (ctx is None or _outbox_device is None or ctx.device_id == _outbox_device)


# Set on the thread applying a required state copy once its peer's view of
# our stream has been checked (``transport._apply_received``): that apply may
# sign the local changes it would otherwise replace (``_sign_unscanned``,
# ``_check_local``) while every other publisher stays held until it applied.
_copy_signs_while_held = threading.local()


@contextmanager
def signing_while_held():
    _copy_signs_while_held.on = True
    try:
        yield
    finally:
        _copy_signs_while_held.on = False


def _held_here() -> bool:
    return _outbox_held and not getattr(_copy_signs_while_held, "on", False)


@dataclass
class _PendingRetry:
    seq: int
    delay: float
    until: float


@dataclass
class NetworkContext:
    identity: identity_mod.DeviceIdentity
    network_id: str
    name: Optional[str]
    founder_device_id: str
    generation: int
    key_version: int
    keyring: Dict[int, bytes]
    members: Dict[str, Member]
    bootstrap_state: str
    legacy_instance_map: Dict[str, str] = field(default_factory=dict)
    key_candidates: Dict[int, Dict[str, bytes]] = field(default_factory=dict)
    key_recipients: Dict[str, set] = field(default_factory=dict)
    key_generations: Dict[str, int] = field(default_factory=dict)
    # Shared across equivalent context reloads; only real key/member changes
    # invalidate cooldowns. Never retain exceptions or tracebacks here.
    _pending_retries: Dict[Tuple[str, int], _PendingRetry] = field(default_factory=dict, repr=False, compare=False)

    @property
    def device_id(self) -> str:
        return self.identity.device_id

    @property
    def network_key(self) -> bytes:
        return self.keyring[self.key_version]

    def member(self, device_id: str) -> Optional[Member]:
        return self.members.get(device_id)

    def active_members(self) -> List[Member]:
        return [m for m in self.members.values() if m.status == membership.STATUS_ACTIVE]

    def summary(self) -> dict:
        return {
            "network_id": self.network_id,
            "name": self.name,
            "device_id": self.device_id,
            "fingerprint": self.identity.fingerprint,
            "founder_device_id": self.founder_device_id,
            "generation": self.generation,
            "key_version": self.key_version,
            "bootstrap_state": self.bootstrap_state,
            "member_count": len(self.active_members()),
        }


# ---------------------------------------------------------------------------
# Context lifecycle
# ---------------------------------------------------------------------------

def _member_from_row(row: Mapping[str, Any]) -> Member:
    return Member(device_id=row["device_id"], signing_public=crypto.b64u_decode(row["signing_public"]),
                  encryption_public=crypto.b64u_decode(row["encryption_public"]), name=row["name"],
                  kind=row["kind"], generation=int(row["generation"]), status=row["status"],
                  last_seq_accepted=row.get("last_seq_accepted"),
                  last_incarnation_accepted=row.get("last_incarnation_accepted"))


def _unwrap_keyring(wrapped: Mapping[str, Any], device_identity: identity_mod.DeviceIdentity) -> Dict[int, bytes]:
    keyring: Dict[int, bytes] = {}
    for version, wrap in (wrapped or {}).items():
        if not str(version).isdigit():
            continue
        try:
            keyring[int(version)] = crypto.unwrap_key(device_identity.encryption_private, wrap)
        except (crypto.CryptoError, ValueError, TypeError):
            logger.error("Network key version %s does not open with this device's key", version)
    return keyring


def load_context(_conn=None, *, publish: bool = True) -> Optional[NetworkContext]:
    """Read context; snapshot readers must not replace the live context."""
    global _context
    state = store.get_state(_conn)
    if state is None:
        if publish:
            with _lock:
                _context = None
        return None
    device_identity = identity_mod.load(create=False)
    keyring = _unwrap_keyring(state.get("keyring") or {}, device_identity)
    members = {row["device_id"]: _member_from_row(row) for row in store.list_members(_conn)}
    ctx = NetworkContext(
        identity=device_identity, network_id=state["network_id"], name=state.get("name"),
        founder_device_id=state["founder_device_id"], generation=int(state["generation"]),
        key_version=int(state["key_version"]), keyring=keyring, members=members,
        bootstrap_state=state.get("bootstrap_state") or BOOTSTRAP_READY,
        legacy_instance_map=dict(state.get("legacy_instance_map") or {}),
    )
    from app.network import keyring as keyring_store
    keyring_store.restore(ctx, state.get("keyring") or {})
    if ctx.key_version not in keyring:
        logger.error("Network key version %d is not available on this device", ctx.key_version)
    if publish:
        with _lock:
            previous = _context
            retry_count = len(previous._pending_retries) if previous is not None else 0
            if (previous is not None and previous.network_id == ctx.network_id
                    and previous.device_id == ctx.device_id
                    and previous.identity.incarnation == ctx.identity.incarnation):
                # Usage polls and remote claims routinely refresh the context.
                # Share the map so in-flight readers of the old context agree.
                ctx._pending_retries = previous._pending_retries
                if previous.keyring != ctx.keyring:
                    ctx._pending_retries.clear()
                else:
                    for stream in list(ctx._pending_retries):
                        if previous.member(stream[0]) != ctx.member(stream[0]):
                            ctx._pending_retries.pop(stream, None)
            _context = ctx
            retries_dropped = len(ctx._pending_retries) < retry_count
        if retries_dropped:
            _wake_pending()
    return ctx


def context(*, refresh: bool = False) -> Optional[NetworkContext]:
    with _lock:
        if _context is not None and not refresh:
            return _context
    return load_context()


def cached_context() -> Optional[NetworkContext]:
    """The loaded context, never read from the database (hot-path hooks)."""
    with _lock:
        return _context


def require_context() -> NetworkContext:
    ctx = context()
    if ctx is None:
        raise NotEnrolled("This worker has not joined a network")
    if ctx.key_version not in ctx.keyring:
        raise NotEnrolled("The network key is not available on this device")
    return ctx


def reset_for_tests() -> None:
    global _context, _kick
    with _lock:
        _context = None
        _listeners.clear()
        _kick = None
        _parent_waits.clear()


def on_applied(listener: Callable[[List[Tuple[str, str, str]]], None]) -> Callable[[], None]:
    """Register a post-commit listener: receives [(collection, record_id, op)].

    Returns a function that removes this one registration (#2097). Calling it
    again, or after reset_for_tests, does nothing; other listeners stay.
    """
    _listeners.append(listener)
    removed = False

    def unsubscribe() -> None:
        nonlocal removed
        if removed:
            return
        removed = True
        for index in range(len(_listeners) - 1, -1, -1):
            if _listeners[index] is listener:
                del _listeners[index]
                return

    return unsubscribe


_pending_kick: Optional[Callable[[], None]] = None


def set_pending_kick(callback: Optional[Callable[[], None]]) -> None:
    """Wake only local catch-up, without triggering a new network exchange."""
    global _pending_kick
    _pending_kick = callback


def _wake_pending() -> None:
    if _pending_kick is not None:
        try:
            _pending_kick()
        except Exception:  # noqa: BLE001 - durable work is still found at the next pass
            logger.debug("Pending catch-up wake failed", exc_info=True)


def set_kick(callback: Optional[Callable[[], None]]) -> None:
    """The transport registers a callback fired after new local ops exist."""
    global _kick
    _kick = callback


def kick() -> None:
    if _kick is not None:
        try:
            _kick()
        except Exception:  # noqa: BLE001
            logger.debug("Sync kick failed", exc_info=True)


def _notify(touched: List[Tuple[str, str, str]]) -> None:
    if not touched:
        return
    if any(collection == "membership" for collection, _, _ in touched):
        try:
            from app.network.handoff import recover_revoked_transfers
            recover_revoked_transfers()
        except Exception:  # noqa: BLE001 — retry when status is read or at boot
            logger.warning("Could not recover revoked-source transfers", exc_info=True)
    collections = {collection for collection, _, _ in touched}
    if collections & {"membership", "presence", "model_providers"}:
        # A member joined or left, its presence changed or a provider row
        # arrived: judge the capability-gated provider rows again (#1519).
        # Presence records are keyed by device id; anything else re-judges all.
        from app.core import provider_capability
        provider_capability.recheck(
            {record_id for collection, record_id, _ in touched if collection == "presence"}
            if not (collections & {"membership", "model_providers"}) else None)
    for listener in list(_listeners):
        try:
            listener(touched)
        except Exception:  # noqa: BLE001
            logger.warning("Sync listener failed", exc_info=True)


# ---------------------------------------------------------------------------
# Creating a network of one
# ---------------------------------------------------------------------------

def new_network_id() -> str:
    return "net_" + secrets.token_hex(12)


@_network_transition
def create_network(name: Optional[str] = None, *, device_name: Optional[str] = None,
                   legacy_instance_id: Optional[str] = None) -> NetworkContext:
    """Make this worker the founder of a fresh network."""
    device_identity = identity_mod.load()
    if store.get_state() is not None:
        raise RuntimeError("This worker already belongs to a network")
    network_key = crypto.generate_network_key()
    network_id = new_network_id()
    device_name = device_name or _default_device_name()
    legacy_map = {legacy_instance_id: device_identity.device_id} if legacy_instance_id else {}
    with get_db() as conn:
        cursor = conn.cursor()
        store.create_state(network_id=network_id, name=name, founder_device_id=device_identity.device_id,
                           keyring={"1": crypto.wrap_key(device_identity.encryption_public, network_key)},
                           legacy_instance_map=legacy_map, _conn=conn)
        certificate = membership.issue_certificate(
            network_id=network_id, issuer_device_id=device_identity.device_id,
            issuer_signing_private=device_identity.signing_private, device_id=device_identity.device_id,
            signing_public=device_identity.signing_public, encryption_public=device_identity.encryption_public,
            name=device_name, kind=membership.KIND_WORKER, generation=0, legacy_instance_id=legacy_instance_id)
        store.upsert_member(device_id=device_identity.device_id, name=device_name, kind=membership.KIND_WORKER,
                            platform=identity_mod.platform_name(),
                            signing_public=crypto.b64u_encode(device_identity.signing_public),
                            encryption_public=crypto.b64u_encode(device_identity.encryption_public),
                            generation=0, added_by=device_identity.device_id,
                            legacy_instance_id=legacy_instance_id, _conn=conn)
        ctx = load_context(conn)
        record_membership(cursor, certificate, ctx=ctx)
    logger.info("Created network %s as device %s", network_id, device_identity.device_id)
    return context(refresh=True)


@_network_transition
def leave_network() -> dict:
    """Forget this worker's network so it can join another one.

    Domain rows stay where they are. The sync bookkeeping of the old network
    is dropped: its operations cannot verify under another network's members,
    and its record hashes would otherwise stop the scanner from publishing
    local rows the new network lacks. After the next enrollment, records
    applied from the joined network overwrite same-id local rows (the joined
    network wins) and rows only this worker holds are published to it.
    """
    global _context
    ctx = context()
    if ctx is None:
        raise RuntimeError("This worker does not belong to a network")
    if ctx.bootstrap_state != BOOTSTRAP_READY:
        raise RuntimeError("Wait for the current settings sync to finish before switching networks")
    left = {"network_id": ctx.network_id, "name": ctx.name, "member_count": len(ctx.active_members())}
    with get_db() as conn:
        cursor = conn.cursor()
        store.lock_state(cursor)  # State lock first, like the other network-state writers.
        session_event_store.forget_versions(cursor)  # Before sync_records: it keeps packing out.
        for table in ("sync_pending", "sync_conflicts", "sync_watermarks", "sync_records", "sync_ops",
                      "sync_peers", "network_presence", "network_catalog_cursors", "network_membership_records",
                      "network_joins", "network_member_names", "network_instance_aliases", "network_members",
                      "network_transcript_backfill", "network_transcript_backfill_state",
                      "network_transcript_repairs", "network_session_deletions"):
            cursor.execute(f"DELETE FROM {table}")
        cursor.execute("DELETE FROM sync_blobs WHERE present = FALSE")
        store.delete_state(_conn=conn)
    with _lock:
        _context = None
    try:
        from app.network import transport
        transport.forget_peers()
    except Exception:  # noqa: BLE001
        pass
    try:
        from app.network import transcripts
        transcripts.forget()
    except Exception:  # noqa: BLE001
        pass
    try:
        # A partial state copy from the old network is of no use (gigabytes).
        from app.network import peer_snapshot
        peer_snapshot.discard_received()
    except Exception:  # noqa: BLE001
        logger.warning("Could not delete a partial state copy", exc_info=True)
    try:
        from app.network import hub
        hub.forget_network()
    except Exception:  # noqa: BLE001
        pass
    logger.info("Left network %s", left["network_id"])
    return left


def _default_device_name() -> str:
    from app.core.cluster import default_device_name
    return default_device_name()


def _my_instance_id() -> str:
    from app.core.config import settings
    return settings.effective_instance_id


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------

def _parse_json(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _normalize_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray, memoryview)):
        return crypto.b64u_encode(bytes(value))
    return value


def _map_nested_secrets(coll: policy.Collection, record: Dict[str, Any], *, storing: bool = False,
                        nested_rekey: bool = True) -> Tuple[str, ...]:
    if coll.map_secrets is None:
        return ()

    def transform(value: str) -> str:
        original, encrypted = value, encryption.is_encrypted(value)
        if encrypted:
            if not encryption.is_encryption_ready():
                raise TransientApplyError("Credential storage is locked for " + coll.name)
            try:
                value = encryption.decrypt_value(value)
            except (RuntimeError, ValueError):
                if storing:
                    # A legacy peer sent a leaf under its own data key. Keep
                    # our row, consume the op, and allow the repaired successor.
                    raise _KeepObservation from None
                # An unreadable mirror must never republish garbage over the
                # original worker's good value. Its next scan repairs the row:
                # decrypted leaf hashes differ from the old ciphertext hashes.
                raise TransientApplyError("Cannot read credential storage for " + coll.name) from None
        if storing or (not nested_rekey and not encrypted):
            if not encryption.is_encryption_ready():
                raise TransientApplyError("Credential storage is locked for " + coll.name)
            return encryption.encrypt_value(value)
        return value if nested_rekey else original

    try:
        columns = coll.map_secrets(record, transform)
        return columns if storing or nested_rekey else ()
    except (ApplyError, _KeepObservation):
        raise
    except (ValueError, TypeError):
        if storing:
            raise _KeepObservation from None
        raise TransientApplyError("Cannot read nested credentials for " + coll.name) from None


def serialize_row(coll: policy.Collection, row: Mapping[str, Any], *, cursor=None,
                  nested_rekey: Optional[bool] = None) -> Optional[Dict[str, Any]]:
    """Plaintext record for a row, or None when the row is not shared."""
    if coll.shared_row is not None and not coll.shared_row(row):
        return None
    if coll.name == "sessions":
        from app.db.session_archive_migration import canonical_session
        row = canonical_session(row)
    record: Dict[str, Any] = {}
    encrypted_columns: List[str] = []
    excluded = set(coll.local_fields)
    if coll.name == "model_providers":
        # Filter backup-only credentials before decryption: an unreadable key
        # trusted by another install must not prevent unrelated row sync or
        # hold back the collection's tombstones. Keep explicit local clears.
        if row.get("provider_type") != "xai" or row.get("balance_instance_id") != _my_instance_id():
            excluded.add("balance_key")
    for name in coll.fields:
        if name in excluded:
            continue
        value = row.get(name)
        if name in coll.json_fields:
            value = _parse_json(value)
        elif name in coll.encrypted and isinstance(value, str) and encryption.is_encrypted(value):
            if not encryption.is_encryption_ready():
                raise TransientApplyError("Credential storage is locked; cannot share " + coll.name)
            try:
                value = encryption.decrypt_value(value)
            except (RuntimeError, ValueError):
                raise TransientApplyError("Cannot read credential storage for " + coll.name) from None
            encrypted_columns.append(name)
        record[name] = _normalize_value(value)
    if coll.map_secrets is not None:
        quorum = nested_secret_sync.quorum(cursor) if nested_rekey is not False else None
        nested_rekey = bool(quorum)
        nested_columns = _map_nested_secrets(coll, record, nested_rekey=nested_rekey)
        encrypted_columns.extend(nested_columns)
        if nested_columns:
            record["_nested_rekey"] = quorum
        if not nested_rekey and coll.name == "automations" and isinstance(record.get("triggers"), list):
            # The legacy materializer expects TEXT here, not a wire JSON array.
            record["triggers"] = json.dumps(record["triggers"])
    if encrypted_columns:
        record["_enc"] = sorted(set(encrypted_columns))
    if coll.serialize_hook is not None:
        record = coll.serialize_hook(record)
    return record


def content_hash(coll: policy.Collection, record: Mapping[str, Any]) -> str:
    if coll.name == "sessions":
        from app.db.session_archive_migration import canonical_session
        record = canonical_session(record)
    subset = {name: record.get(name) for name in coll.hash_fields if name not in coll.local_fields
              and not (name in coll.late_fields and record.get(name) is None)}
    if coll.name == "model_providers":
        # An explicit local disconnect is an update even when the previously
        # published row omitted an untrusted/restored billing credential.
        billing = [name for name in ("balance_key",)
                   if name in coll.hash_fields and name not in coll.local_fields]
        if billing:
            subset["_billing_present"] = [name for name in billing if name in record]
    subset["_enc"] = record.get("_enc") or []
    if "_nested_rekey" in record:
        subset["_nested_rekey"] = record["_nested_rekey"]
    return crypto.sha256_hex(envelope_mod.record_bytes(subset))


# The hash of a nested-secret row -> the same row's hash without the quorum
# fingerprint, for rows this process has hashed. A sync record names only the
# first; this is what lets ``_unsigned`` tell a changed quorum from a changed
# row when no signed op is retained (a state copy stores none). A pure function
# of the row's content, so an entry is never wrong, only absent.
_QUORUM_FREE: Dict[Tuple[str, str], str] = {}


def _without_quorum(coll: policy.Collection, record: Mapping[str, Any]) -> str:
    return content_hash(coll, {name: value for name, value in record.items() if name != "_nested_rekey"})


def _baseline(coll, plaintext):
    return _without_quorum(coll, plaintext) if plaintext and "_nested_rekey" in plaintext else None


def _row_hash(coll: policy.Collection, record: Mapping[str, Any]) -> str:
    """``content_hash`` of a row this worker holds, remembered in ``_QUORUM_FREE``."""
    digest = content_hash(coll, record)
    if "_nested_rekey" in record:
        if len(_QUORUM_FREE) >= 4096:
            _QUORUM_FREE.clear()
        _QUORUM_FREE[(coll.name, digest)] = _without_quorum(coll, record)
    return digest


def _column_value(coll: policy.Collection, name: str, value: Any, encrypted_columns: Sequence[str]) -> Any:
    if name in coll.json_fields:
        # Wire values are already decoded JSON, including scalar strings/null.
        # Passing a string through produces invalid JSONB (or unparseable text).
        return json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    if name in encrypted_columns and isinstance(value, str) and value:
        if not encryption.is_encryption_ready():
            raise TransientApplyError("Credential storage is locked; cannot store " + coll.name)
        return encryption.encrypt_value(value)
    return value


def _provider_value_changed(coll: policy.Collection, previous: Mapping[str, Any],
                            name: str, incoming: Any) -> bool:
    """An unreadable old credential cannot validate a cached observation."""
    value = previous.get(name)
    if name in coll.encrypted and encryption.is_encrypted(value):
        try:
            value = encryption.decrypt_value(value)
        except (RuntimeError, ValueError):
            return True
    return value != incoming


def _local_keys(coll: policy.Collection, record_id: str) -> Tuple[Any, ...]:
    """Key column values for a record id, after the identity hook (``@owner`` -> local)."""
    values = dict(zip(coll.keys, coll.key_values(record_id)))
    if coll.materialize_hook is not None:
        values = coll.materialize_hook(values)
    return tuple(values[k] for k in coll.keys)


def _incoming_row_is_shared(coll: policy.Collection, record_id: str,
                            record: Optional[Mapping[str, Any]]) -> bool:
    if coll.shared_row is None:
        return True
    if record is not None and not coll.shared_row(record):
        return False
    # Materialization takes key columns from the signed record id, not the
    # payload. Check that identity too, including for payload-free deletes.
    row = dict(record or {})
    row.update(zip(coll.keys, coll.key_values(record_id)))
    return coll.shared_row(row)


def _project_legacy_agent(coll: policy.Collection, record_id: str,
                          record: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    """Interpret an old worker's built-in flag without rewriting its signed op.

    Customized starter roles are owner data on this version. Project the flag
    before conflict comparison/materialization, keeping the original Lamport
    clock and origin. Discarding the op would lose edits made before that peer
    upgrades: its local flag conversion intentionally doesn't mint a new clock.
    Explore/Plan and proven unchanged starter defaults still cannot resurrect.
    """
    if coll.name != "agents" or record_id not in RETIRED_BUILTIN_IDS or not record.get("is_builtin"):
        return record
    from app.core.builtin_retirement import SHIPPED_AGENT_STATES, is_untouched_builtin
    if record_id not in SHIPPED_AGENT_STATES or is_untouched_builtin({**record, "id": record_id}):
        return None
    return {**record, "is_builtin": False}


def _provider_selection(coll: policy.Collection, record_id: str) -> bool:
    """Whether writing this record takes the model provider slot lock first."""
    from app.db.model_provider_slots import SLOT_SETTING_PREFIX
    return coll.name == "model_providers" or (
        coll.name == "system_settings" and record_id.startswith(SLOT_SETTING_PREFIX))


def _billing_refresh_needed(cursor, coll, record_id, record):
    """Private post-commit signal; never a synced collection or trust marker."""
    if coll.name != "model_providers" or not record:
        return False
    previous = _read_row(cursor, coll, record_id) or {}
    return (record.get("provider_type", previous.get("provider_type")) == "xai"
            and bool(record.get("balance_key")) and (
                previous.get("balance_instance_id") != _my_instance_id()
                or _provider_value_changed(coll, previous, "balance_key", record["balance_key"])))


def materialize(
    cursor: Any, coll: policy.Collection, record_id: str,
    record: Optional[Mapping[str, Any]], *, origin_device_id: Optional[str] = None,
    if_absent: bool = False, signer: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Write (or delete) the domain row. Returns the row as re-read, or None.

    ``origin_device_id`` is the device that signed the record, when known.
    ``signer``: whose signature this worker verified for a deletion (the
    envelope's origin, or the snapshot page's publisher).
    ``if_absent``: the caller saw no row under lock (``_check_local``). A
    row inserted since is a local change no op carries yet, so the write
    then raises ``TransientApplyError`` (the op waits; its retry signs the
    row first) instead of replacing it.
    """
    keys = _local_keys(coll, record_id)
    where = " AND ".join(f"{k} = %s" for k in coll.keys)
    from app.db.model_provider_slots import (
        lock_model_provider_slots, reconcile_model_provider_slots,
    )
    provider_selection = _provider_selection(coll, record_id)
    if provider_selection:
        lock_model_provider_slots(cursor)
    if record is not None:
        record = _project_legacy_agent(coll, record_id, record)
        if record is None:
            return None
    if coll.name == "pending_interactions":
        from app.core.model_override import RECEIPT_KINDS
        from app.core.session_orchestration import REPORT_RECEIPT_KIND
        # Ordinary sync is a read mirror, not an owner consent channel. Only
        # the explicit leased handoff may import these execution receipts, or
        # a started chat's report receipt (it travels with the chat, #1443).
        existing = _read_row(cursor, coll, record_id)
        held = (*RECEIPT_KINDS, REPORT_RECEIPT_KIND)
        if (record or {}).get("kind") in held or (existing or {}).get("kind") in held:
            return existing
        # Only the worker that owns the chat records a prompt's decision: a
        # remote device's answer reaches it through the signed control channel
        # (control.answer_permission), never through the mirror. A peer row
        # must not answer, add or rewrite a prompt of a chat owned here. A
        # peer delete is still applied: losing the row denies, never allows.
        ctx = cached_context()
        if (record is not None and ctx is not None and origin_device_id
                and origin_device_id != ctx.device_id and _owns_session(cursor, ctx, (
                    record.get("session_id"), (existing or {}).get("session_id")))):
            return existing
    if record is None:
        if coll.name == "sessions":
            # The FK cascade deletes staged hand-off rows: hold their headers
            # before this DELETE locks the session (#1215). Batch callers
            # already took them after network_state; this re-lock is free.
            # X first: no header may be created between the scan and DELETE.
            from app.db.session_locks import lock_handoff_creation, lock_handoff_history
            lock_handoff_creation(cursor, [record_id])
            lock_handoff_history(cursor, record_id)
            if signer:
                _delete_mirrored_session_runtime(cursor, record_id, signer)
        if coll.name == "connectors":
            # The local delete's own path: its journal data goes too (#1399).
            from app.db.connectors import delete_connector_row
            delete_connector_row(cursor, *keys)
            return None
        if coll.name == "api_users":
            # Only an older peer deletes the row. Here the key is removed as a
            # local delete removes it, and the scan publishes that over the
            # tombstone, so a worker without the row gets it too.
            from app.db.api_users import remove_key_row
            remove_key_row(cursor, record_id)
            return None
        if coll.name == "session_events":
            session_event_store.make_writable(cursor, keys[0], low=int(keys[1]), high=int(keys[1]))
        cursor.execute(f"DELETE FROM {coll.table} WHERE {where}", keys)
        if coll.name == "session_events":
            session_event_store.keep_ends_live(cursor, keys[0])
        if coll.name == "sessions":
            # The same durable deletion record a local delete writes, so a
            # started chat held here still defers its report after leaving the
            # network clears sync_records (#1443). Also when the row never
            # reached this worker: the accepted tombstone is the proof.
            from app.db.sessions import record_deleted_chat
            record_deleted_chat(cursor, record_id)
        return None
    record = dict(record)
    if coll.name == "api_users":
        from app.db.api_users import delete_key_owned_rows, removed_key_fields
        existing = _read_row(cursor, coll, record_id, lock=True) or {}
        removed_at = record.get("removed_at") or existing.get("removed_at")
        if removed_at:  # Deleted for good: an edit made elsewhere does not undo it.
            record.update(removed_key_fields(record_id, removed_at))
            delete_key_owned_rows(cursor, record_id)
    if coll.name == "sessions":
        _refuse_deleted_session(cursor, record_id)
    elif coll.name in _SESSION_CHILD_COLLECTIONS:
        _refuse_child_of_deleted_session(cursor, record)
    if coll.name == "session_events":
        # One rule for merged delta runs on every apply path (#1278).
        from app.db.session_events import fit_mirrored_delta
        fitted = fit_mirrored_delta(cursor, keys[0], keys[1], record)
        if fitted is None:
            raise _KeepObservation  # a merged row held here already stands for it
        record = fitted
        # An old event that is only in a block, by its place or by its id.
        session_event_store.make_writable(cursor, keys[0], low=int(keys[1]), high=int(keys[1]),
                                          ids=[str(record.get("id"))])
    if coll.name == "system_settings" and record_id.startswith("provider_observation:"):
        from app.core.provider_observations import _number
        existing = _read_row(cursor, coll, record_id)
        try:
            incoming = json.loads(record.get("value") or "{}")
            current = json.loads((existing or {}).get("value") or "{}")
        except (ValueError, TypeError):
            raise _KeepObservation from None
        if not isinstance(incoming, dict) or not _number(incoming.get("observed_at")):
            raise _KeepObservation
        if (isinstance(current, dict) and _number(current.get("observed_at"))
                and current.get("credential_revision") == incoming.get("credential_revision")
                and incoming["observed_at"] < current["observed_at"]):
            raise _KeepObservation
        # Use the sync record's origin, not a claim inside the value. Envelopes
        # sign this origin; unsigned snapshot items rely on their publisher.
        # A rejected value must not replace the stored origin or clock either.
        incoming["source_worker"] = origin_device_id
        record["value"] = json.dumps(incoming)
    new_agent = False
    if coll.name == "agents":
        cursor.execute("SELECT 1 FROM agents WHERE id = %s", keys)
        if cursor.fetchone() is None:
            # Only a re-creation (this worker holds the old agent's tombstone)
            # detaches grants. On a first arrival, grants already here came
            # from another origin ahead of this agent and name this very
            # agent: streams from different origins are not causally ordered.
            known = store.get_record(cursor, coll.name, record_id)
            new_agent = known is not None and bool(known["deleted"])
    retired_automation = None
    if coll.name in ("sessions", "automations") and record.get("profile_id") in RETIRED_BUILTIN_IDS:
        retired_id = record["profile_id"]
        cursor.execute("SELECT is_builtin FROM agents WHERE id = %s", (retired_id,))
        agent = cursor.fetchone()
        if agent is None or agent["is_builtin"]:
            if coll.name == "sessions":
                # Preserve history without substituting a runnable agent. The
                # catalog normally clears missing references before this seam;
                # direct callers and stale built-in rows must be safe too.
                record["profile_id"] = None
            else:
                # Same unlinked, disabled state as startup retirement. This
                # also covers bootstrap snapshots through materialize.
                record["profile_id"] = None
                record["is_enabled"] = False
                retired_automation = retired_id
    if coll.materialize_hook is not None:
        record = coll.materialize_hook(record)
    nested_columns = _map_nested_secrets(coll, record, storing=True)
    encrypted_columns = [name for name in record.get("_enc") or [] if name not in nested_columns]
    if coll.name == "model_providers":
        # Provider row before its usage snapshot, the order every usage writer
        # takes: deleting the snapshot first can deadlock against a poll.
        cursor.execute(f"SELECT 1 FROM {coll.table} WHERE {where} FOR UPDATE", keys)
    previous = _read_row(cursor, coll, record_id) if coll.name == "model_providers" else None
    columns: List[str] = []
    values: List[Any] = []
    for name in coll.fields:
        if name in coll.local_fields or name not in record:
            continue
        if (coll.name == "model_providers" and name == "balance_key"
                and record.get("provider_type", (previous or {}).get("provider_type")) != "xai"):
            continue  # Do not decrypt or store retired Platform session keys.
        columns.append(name)
        if (previous and name == "balance_key"
                and not _provider_value_changed(coll, previous, name, record.get(name))):
            # Unrelated edits must not invalidate an in-flight balance poll.
            values.append(previous.get(name))
        else:
            values.append(_column_value(coll, name, record.get(name), encrypted_columns))
    if coll.name == "model_providers":
        # Presence, not truthiness: explicit NULL clears propagate. Old peers
        # omit these fields entirely; their edits must preserve local access.
        if record.get("provider_type", (previous or {}).get("provider_type")) != "xai":
            # An older peer may still send a Platform session key. Never store it.
            if "balance_key" in columns:
                values[columns.index("balance_key")] = None
            else:
                columns.append("balance_key")
                values.append(None)
            columns.extend(("balance_instance_id", "balance_snapshot"))
            values.extend((None, None))
        elif "balance_key" in columns:
            columns.append("balance_instance_id")
            values.append(_my_instance_id())
        if previous and "balance_snapshot" not in columns and any(
                name in columns and _provider_value_changed(coll, previous, name, record.get(name))
                for name in ("auth_token", "provider_type", "base_url", "auth_mode", "enabled", "balance_key")):
            columns.append("balance_snapshot")
            values.append(None)
        if previous and any(name in columns and _provider_value_changed(coll, previous, name, record.get(name))
                            for name in ("auth_token", "provider_type", "base_url", "auth_mode", "enabled")):
            # Never display a pre-rotation usage reading.
            cursor.execute("DELETE FROM provider_usage_snapshots WHERE provider_id = %s", keys)
    if previous:
        from app.db.model_providers import _same_secret
        # The verdict is worker-local and belongs to this credential/endpoint,
        # just as on update_model_provider. Re-encryption is not a new key.
        if ("auth_token" in record and not _same_secret(previous.get("auth_token"), record["auth_token"])) or any(
                name in record and (previous.get(name) or None) != (record[name] or None)
                for name in ("base_url", "provider_type", "auth_mode")):
            columns.append("credential_status")
            values.append(None)
    # Key columns always come from the record id so a hook cannot move a row.
    for name, value in zip(coll.keys, keys):
        if name in columns:
            values[columns.index(name)] = value
        else:
            columns.append(name)
            values.append(value)
    if coll.table in _REVISION_TABLES:
        columns.append("revision")
        values.append(str(uuid4()))
    updates = ", ".join(
        f"{c} = " + (
            f"CASE WHEN {coll.table}.codex_last_refresh IS NOT NULL AND "
            f"(EXCLUDED.codex_last_refresh IS NULL OR "
            f"{coll.table}.codex_last_refresh > EXCLUDED.codex_last_refresh) "
            f"THEN {coll.table}.{c} ELSE EXCLUDED.{c} END"
            if coll.name == "model_providers" and c in _PROVIDER_CREDENTIAL_FIELDS
            else f"EXCLUDED.{c}"
        ) for c in columns if c not in coll.keys
    )
    # Compare inside the write, not against a previously read row: a refresh
    # committing concurrently with this UPSERT must also be protected.
    # Local NOT NULL columns get a placeholder on first insert only; an
    # existing row keeps whatever this worker put there.
    insert_columns, insert_values = list(columns), list(values)
    for name, default in coll.mirror_defaults.items():
        if name not in insert_columns:
            insert_columns.append(name)
            insert_values.append(default)
    conflict = ", ".join(coll.keys)
    sql = (f"INSERT INTO {coll.table} ({', '.join(insert_columns)}) VALUES ({', '.join(['%s'] * len(insert_columns))}) "
           f"ON CONFLICT ({conflict}) " + ("DO NOTHING" if if_absent else f"DO UPDATE SET {updates}"))
    cursor.execute(sql, tuple(insert_values))
    if if_absent and cursor.rowcount == 0:
        raise TransientApplyError(LOCAL_CHANGE_WAITS + ": " + coll.name)
    if provider_selection:
        # The shared slot register, not row arrival order, selects the account.
        reconcile_model_provider_slots(cursor)
    if new_agent:
        # As for a local create: a deleted agent's API-key assignments must not
        # attach to a new agent with its id. Covers bootstrap snapshots too.
        from app.db.api_users import release_grants_for_new_agent
        release_grants_for_new_agent(cursor, keys[0])
    if retired_automation:
        # last_error is local-only: never add it to the shared field list.
        cursor.execute("UPDATE automations SET last_error = %s WHERE id = %s", (
            f"Built-in {retired_automation} was removed; choose an agent before re-enabling.", keys[0]))
    cursor.execute(f"SELECT * FROM {coll.table} WHERE {where}", keys)
    row = cursor.fetchone()
    if row and coll.name == "sessions":
        from app.db.session_mode_migration import normalize_legacy_owner

        # Old peers can arrive after the startup fingerprint is satisfied.
        # Project only the local row, never the signed operation or its clock.
        if normalize_legacy_owner(cursor, row):
            row["mode"] = "chat"
    return dict(row) if row else None


def _grant_deletion_widens_key(cursor, coll: policy.Collection, record_id: str) -> bool:
    """True when deleting this API-key assignment would open the key up.

    An older build's ``api_user_profiles`` still cascades from ``agents``:
    when an agent is deleted there (or its tombstone arrives there), it
    publishes the deletion of every assignment to that agent. For a key whose
    last assignment that is, applying it here would leave the key with no
    assignments, which means unrestricted. An assignment to an agent this
    worker no longer has is exactly that side effect, so its deletion is not
    applied. A deletion that leaves other assignments only narrows the key,
    and one for an agent that still exists is a deliberate edit.
    """
    if coll.name != "api_user_profiles":
        return False
    api_user_id, profile_id = _local_keys(coll, record_id)
    # The older worker deletes assignments only after it has the agent's
    # tombstone, which it forwards with them. Ops from different origins in a
    # batch are not causally ordered, so a tombstone later in this batch counts
    # as gone too.
    if profile_id not in (getattr(_batch_agent_deletions, "ids", None) or ()):
        cursor.execute("SELECT 1 FROM agents WHERE id = %s", (profile_id,))
        if cursor.fetchone() is not None:
            return False
    cursor.execute("SELECT profile_id FROM api_user_profiles WHERE api_user_id = %s", (api_user_id,))
    return {row["profile_id"] for row in cursor.fetchall()} == {profile_id}


def _owns_session(cursor, ctx: NetworkContext, session_ids: Sequence[Optional[str]]) -> bool:
    """Whether this device owns any of ``session_ids`` (the catalog publisher's rule)."""
    ids = sorted({sid for sid in session_ids if isinstance(sid, str) and sid})
    if not ids:
        return False
    cursor.execute(
        "SELECT 1 FROM sessions WHERE id IN (" + ", ".join(["%s"] * len(ids)) + ") "
        "AND (owner_device_id = %s OR (owner_device_id IS NULL AND instance_id = %s)) LIMIT 1",
        (*ids, ctx.device_id, _my_instance_id()))
    return cursor.fetchone() is not None


def _read_row(cursor, coll: policy.Collection, record_id: str, *, lock: bool = False) -> Optional[dict]:
    keys = _local_keys(coll, record_id)
    if coll.name == "session_events":
        # Never locked here: the chat's counter row guards its events.
        return next(iter(session_event_store.read(cursor, keys[0], seqs=[int(keys[1])])), None)
    where = " AND ".join(f"{k} = %s" for k in coll.keys)
    cursor.execute(f"SELECT * FROM {coll.table} WHERE {where}" + (" FOR UPDATE" if lock else ""), keys)
    row = cursor.fetchone()
    return dict(row) if row else None


def _lane(coll: policy.Collection) -> str:
    return store.LANE_HISTORY if coll.name in _HISTORY_COLLECTIONS else store.LANE_SETTINGS


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

def record(cursor, collection: str, record_id: str, row: Optional[Mapping[str, Any]], *,
           ctx: Optional[NetworkContext] = None, force: bool = False,
           order_seq: Optional[int] = None) -> Optional[dict]:
    """Publish a row (or its deletion) if the network does not know it yet.

    Returns the envelope dict that was appended, or None when nothing
    changed or the worker is still bootstrapping.
    """
    ctx = ctx or context()
    if ctx is None or ctx.bootstrap_state != BOOTSTRAP_READY or ctx.key_version not in ctx.keyring:
        return None
    if _held_here() and collection != "membership":
        return None  # the scanner publishes the row once the transport has compared streams
    if collection != "membership":
        from app.network.keyring import safe
        if not safe(ctx, crypto.sha256_hex(ctx.network_key)):
            return None
    coll = policy.collection(collection)
    if row is None and not _incoming_row_is_shared(coll, record_id, None):
        return None  # do not retract an already-synced copy of a now-local row
    plaintext = serialize_row(coll, row, cursor=cursor) if row is not None else None
    if row is not None and plaintext is None:
        return None  # not a shared row
    existing = store.get_record(cursor, collection, record_id)
    if plaintext is None:
        if not force and (existing is None or bool(existing["deleted"])):
            return None
        new_hash = ""
    else:
        new_hash = _row_hash(coll, plaintext)
        pending_active = coll.name == "session_active" and bool(row.get("local_pending"))
        if (not force and not pending_active and existing is not None and not bool(existing["deleted"])
                and existing["content_hash"] == new_hash):
            return None
    # Sequence numbers are allocated under the state row lock: two writers in
    # separate transactions must never sign the same (device, incarnation,
    # seq). ``bump_clock`` takes that lock implicitly; keep it explicit.
    store.lock_state(cursor)
    clock = store.bump_clock(cursor)
    seq = store.next_origin_seq(cursor, ctx.device_id, ctx.identity.incarnation)
    env = envelope_mod.build(
        network_id=ctx.network_id, collection=collection, record_id=record_id,
        op=OP_DELETE if plaintext is None else OP_UPSERT, clock=clock,
        origin_device_id=ctx.device_id, origin_incarnation=ctx.identity.incarnation, origin_seq=seq,
        schema_version=coll.schema_version, key_version=ctx.key_version, network_key=ctx.network_key,
        signing_private=ctx.identity.signing_private, record=plaintext, order_seq=order_seq)
    data = env.to_dict()
    store.insert_op(cursor, data, _lane(coll))
    store.put_record(cursor, collection, record_id, clock=clock, origin_device_id=ctx.device_id,
                     content_hash=new_hash, deleted=plaintext is None, order_seq=order_seq,
                     quorum_free_hash=_baseline(coll, plaintext))
    if collection == "session_active":
        cursor.execute("UPDATE network_session_active SET local_pending=FALSE WHERE session_id=%s", (record_id,))
    return data


def require_signing(ctx: NetworkContext) -> None:
    """Raise ``CannotPublish`` if ``record`` returns None for every transcript
    event now, whatever the event: it says nothing about this one."""
    from app.network.keyring import safe
    if (ctx.bootstrap_state != BOOTSTRAP_READY or ctx.key_version not in ctx.keyring or _held_here()
            or not safe(ctx, crypto.sha256_hex(ctx.network_key))):
        raise CannotPublish


def lock_to_publish(cursor, ctx: NetworkContext) -> dict:
    """Take the network state to publish with ``ctx``, or raise ``CannotPublish``.

    A pass keeps its context over many transactions. Between two of them the
    worker can leave the network, or learn of a revocation that makes the key
    unsafe. Both happen under this lock, so the answer holds until the commit.
    An outbox hold can begin at any time: see ``require_signing`` when
    ``record`` returns None.
    """
    state = store.lock_state(cursor)
    if (state is None or state["network_id"] != ctx.network_id
            or (state.get("bootstrap_state") or BOOTSTRAP_READY) != BOOTSTRAP_READY):
        raise CannotPublish
    require_signing(ctx)
    return state


def record_event_batch(cursor, rows: Sequence[Mapping[str, Any]], *, ctx: NetworkContext) -> Optional[int]:
    """Publish a fresh transcript window, or return None for ``record`` fallback.

    The catalog already checked ownership and the size cap. No other collection,
    rewrite or deletion takes this path. Serialize/hash before locking; reserve
    one contiguous clock/sequence range under the same state lock as ``record``.
    The caller commits the outbox and its catalog cursor in ONE transaction.
    Raises ``CannotPublish`` like ``lock_to_publish``.
    """
    if not rows:
        return 0
    require_signing(ctx)
    coll = policy.collection("session_events")
    prepared = []
    try:
        for row in rows:
            plaintext = serialize_row(coll, row, cursor=cursor)
            if plaintext is None:
                return None
            prepared.append((coll.record_id(row), plaintext, content_hash(coll, plaintext), int(row["seq"])))
    except (envelope_mod.EnvelopeError, ApplyError, ValueError, TypeError):
        return None
    ids = [item[0] for item in prepared]
    if len(set(ids)) != len(ids):
        return None
    # Do not lock session rows/counters: this is an outbox-only write. The
    # ordinary recorder and session deletion retain their R/C/S lock order.
    state = lock_to_publish(cursor, ctx)
    if store.records_for_ids(cursor, coll.name, ids, hashes=False):
        return None  # includes rewrites, tombstones and echoes/imported events
    clock = max(0, int(state["clock"]))
    seq = store.next_origin_seq(cursor, ctx.device_id, ctx.identity.incarnation)
    envelopes = []
    try:
        for offset, (record_id, plaintext, digest, order_seq) in enumerate(prepared):
            envelopes.append(envelope_mod.build(
                network_id=ctx.network_id, collection=coll.name, record_id=record_id,
                op=OP_UPSERT, clock=clock + offset + 1, origin_device_id=ctx.device_id,
                origin_incarnation=ctx.identity.incarnation, origin_seq=seq + offset,
                schema_version=coll.schema_version, key_version=ctx.key_version, network_key=ctx.network_key,
                signing_private=ctx.identity.signing_private, record=plaintext, order_seq=order_seq).to_dict())
    except (envelope_mod.EnvelopeError, ApplyError, ValueError, TypeError):
        # No persistent counters/rows changed yet. Let record() retain its
        # per-event skip semantics, including clock ticks for invalid envelopes.
        return None
    cursor.execute("UPDATE network_state SET clock = %s WHERE id = 1", (clock + len(envelopes),))
    store.insert_published_events(cursor, envelopes, [item[2] for item in prepared])
    return len(envelopes)


def keep_local_rewrite(cursor, collection: str, record_id: str, before_row: Mapping[str, Any]) -> bool:
    """Accept a local rewrite of a row without publishing it.

    For upkeep every updated worker repeats on its own at start-up (the
    built-in default refresh). Publishing it would stamp this replica's whole
    row with a fresh clock and could beat a peer's edit not yet received
    here. When the network already knew ``before_row``, the rewritten row's
    hash is filed under the same clock and origin, so the scanner sees no
    change and any peer write still wins. Returns False (the scanner then
    publishes as usual) when this worker had an unpublished change of its own.
    """
    coll = policy.collection(collection)
    existing = store.get_record(cursor, collection, record_id)
    if existing is None or bool(existing["deleted"]):
        return False
    before = serialize_row(coll, before_row, cursor=cursor)
    if before is None or content_hash(coll, before) != existing["content_hash"]:
        return False
    after_row = _read_row(cursor, coll, record_id)
    after = serialize_row(coll, after_row, cursor=cursor) if after_row is not None else None
    if after is None:
        return False
    store.put_record(cursor, collection, record_id, clock=int(existing["clock"]),
                     origin_device_id=existing["origin_device_id"], content_hash=content_hash(coll, after),
                     deleted=False, order_seq=existing.get("order_seq"), quorum_free_hash=_baseline(coll, after))
    return True


def record_membership(cursor, membership_record: Mapping[str, Any], *, ctx: Optional[NetworkContext] = None) -> Optional[dict]:
    """Store a membership record locally and publish it."""
    kind = membership_record.get("type")
    if kind in (membership.TYPE_CERTIFICATE, membership.TYPE_RECOVERY):
        record_id = f"cert:{membership_record['device_id']}:{membership_record['generation']}"
    elif kind == membership.TYPE_REVOCATION:
        record_id = f"rev:{membership_record['device_id']}:{membership_record['generation']}"
    elif kind == membership.TYPE_KEY:
        from app.network.keyring import record_id as key_record_id
        record_id = key_record_id(membership_record)
    else:
        raise ValueError("Unknown membership record")
    store.put_membership_record(record_id, dict(membership_record), _conn=_CursorConn(cursor))
    row = {"id": record_id, "record": dict(membership_record), "created_at": envelope_mod.now_iso()}
    return record(cursor, "membership", record_id, row, ctx=ctx, force=True)


class _CursorConn:
    """Adapter so store helpers taking ``_conn`` can reuse an open cursor."""

    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor


def record_after_commit(collection: str, record_id: str) -> None:
    """Convenience for domain code: publish one row in its own transaction, then kick."""
    ctx = context()
    if ctx is None:
        return
    coll = policy.collection(collection)
    changed = False
    with get_db() as conn:
        cursor = conn.cursor()
        row = _read_row(cursor, coll, record_id)
        changed = record(cursor, collection, record_id, row, ctx=ctx) is not None
    if changed:
        kick()


# ---------------------------------------------------------------------------
# Chats this worker deleted as their owner (#1308)
# ---------------------------------------------------------------------------
# The owner's delete writes ``network_session_deletions`` in its own
# transaction. The rule: a chat its owner deleted stays deleted, and the
# owner's tombstone must outrank every live version of it this worker has
# seen. Nothing else is tracked: incoming live versions are refused but kept
# as the chat's sync record, so "owed" is simply fact + no row + live record
# (``store.owed_session_tombstones``). Signing the tombstone makes the record
# deleted; a peer's winning tombstone does too; a newer live version makes
# it live again.

# Session children sync applies through ``materialize``; their parent is
# ``record["session_id"]``. Transcript events are checked in bulk by
# ``_lock_mirror_event_counters``.
_SESSION_CHILD_COLLECTIONS = frozenset({"session_tags", "session_runtime", "session_active",
                                        "pending_interactions"})


def _delete_mirrored_session_runtime(cursor, session_id: str, signer: str) -> None:
    """Drop what this worker holds of a chat whose tombstone it applies.

    The local delete's table list (``sessions._SESSION_RUNTIME_TABLES``): none
    of it has a foreign key to ``sessions``, so the tombstone's DELETE cascades
    to none of it, and a mirror kept the deleted chat's transcript and turn
    prompts.

    Only when the row is here, its owner is another worker, and ``signer`` (the
    envelope's verified signer, or a snapshot page's verified publisher, never
    an item's origin field) is that owner. Every other tombstone applies as it
    always did and leaves the runtime rows: a mirror that learns of the delete
    through someone other than the owner, or before it has the row, keeps the
    transcript rows as before this fix. ``runs`` and
    ``session_event_counters`` stay: they hold no text, and deleting them
    would take R and C, which a tombstone's apply never took. A late event is
    refused by the chat's tombstone record (#1222), not by its counter.

    Lock order (app/db/session_locks.py): the caller holds N, X and H; then S
    (the lock the caller's DELETE takes anyway), the rows, and the DELETE.

    Publishes nothing: the catalog publishes and retracts only chats with a
    row here. The removed events' sync records go with them; their sync_ops
    envelopes stay until the transcript prune.
    """
    from app.db.sessions import _SESSION_RUNTIME_TABLES, DELETED_CHATS
    if session_id == DELETED_CHATS:
        return  # the reserved id of every deleted chat's receipt (turns rows), not a chat
    cursor.execute("SELECT owner_device_id FROM sessions WHERE id = %s FOR UPDATE", (session_id,))
    row = cursor.fetchone()
    owner = row["owner_device_id"] if row is not None else None
    ctx = cached_context()
    if owner is None or owner != signer or ctx is None or owner == ctx.device_id:
        if row is not None:
            logger.info("Chat %s deleted through %s (owner %s): its transcript stays", session_id, signer, owner)
        return
    session_event_store.delete(cursor, session_id, keep_versions=False)
    for table in _SESSION_RUNTIME_TABLES:
        if table not in ("runs", "session_event_counters", "session_events"):
            # Table names are a module-level literal tuple, never user input.
            cursor.execute(f"DELETE FROM {table} WHERE session_id = %s", (session_id,))


def _refuse_child_of_deleted_session(cursor, record: Mapping[str, Any]) -> None:
    """Consume a child of a chat this worker deleted as owner: store nothing, raise no error.

    A session foreign key would otherwise abort the whole page or copy, and a
    table without one would keep an orphan.
    """
    session_id = record.get("session_id")
    if isinstance(session_id, str) and store.deleted_session_ids(cursor, [session_id]):
        raise _KeepObservation


def _refuse_deleted_session(cursor, session_id: str) -> None:
    """Keep a chat this worker deleted as its owner deleted against an incoming row.

    Runs under the apply's N and before the row is written. S first: a delete
    of this chat that is still running holds the row, so this waits for it and
    then reads its committed fact. A row present again was recreated here (the
    fact is stale and dropped). Otherwise the caller stores the incoming
    version as the live record, which owes the tombstone.
    """
    cursor.execute("SELECT id FROM sessions WHERE id = %s FOR UPDATE", (session_id,))
    if cursor.fetchone() is not None:
        store.forget_session_deletion(cursor, session_id)
        return
    if store.deleted_session_ids(cursor, [session_id]):
        raise _RefusedDeletedSession


def publish_session_deletions(*, ctx: Optional[NetworkContext] = None,
                              session_ids: Optional[Iterable[str]] = None) -> int:
    """Sign the owed tombstones of chats this worker deleted as owner.

    One short transaction per chat, N first, then the condition again. A
    tombstone that cannot be recorded yet (outbox held, bootstrap not ready)
    stays owed for the next owner scan.
    """
    ctx = ctx or context()
    if ctx is None:
        return 0
    wanted = None if session_ids is None else sorted(set(session_ids))
    with get_db() as conn:
        cursor = conn.cursor()
        ids = store.owed_session_tombstones(cursor, wanted)
        if wanted is None:
            store.prune_session_deletions(cursor)
    published = 0
    for session_id in ids:
        with get_db() as conn:
            cursor = conn.cursor()
            store.lock_state(cursor)
            if not store.owed_session_tombstones(cursor, [session_id]):
                continue
            existing = store.get_record(cursor, "sessions", session_id)
            store.observe_clock(cursor, int(existing["clock"]))  # outrank the version seen, not tie it
            if record(cursor, "sessions", session_id, None, ctx=ctx, force=True) is not None:
                published += 1
    if published:
        kick()
    return published


# ---------------------------------------------------------------------------
# Scanning (change detection without per-function hooks)
# ---------------------------------------------------------------------------

def scan_collection(collection: str, *, ctx: Optional[NetworkContext] = None, owner_only: bool = False,
                    record_ids: Optional[Iterable[str]] = None, retain: Iterable[str] = ()) -> int:
    """Publish every row that differs from the network's view; return the count.

    ``record_ids`` limits the pass to those records of a single-key
    collection: their rows are published and those that no longer match are
    retracted, as a whole-collection pass would for the same ids.

    ``retain`` names records another publisher owns this pass (held
    sessions): an owner-only scan skips them without retracting them.
    """
    ctx = ctx or context()
    if ctx is None or ctx.bootstrap_state != BOOTSTRAP_READY:
        return 0
    coll = policy.collection(collection)
    ids: Optional[List[str]] = None
    if record_ids is not None:
        if len(coll.keys) != 1:
            raise ValueError("record_ids needs a single-key collection")
        ids = sorted(set(record_ids))
        if not ids:
            return 0
    published = 0
    # Phase one reads without publishing, so the state row lock that
    # ``record`` takes is held only while the changed rows are written out
    # (in bounded batches), not for the whole table walk.
    changed: List[Tuple[str, Optional[dict]]] = []
    with get_db() as conn:
        cursor = conn.cursor()
        if ids is None:
            known = store.records_for_collection(cursor, collection)
        else:
            known = store.records_for_ids(cursor, collection, ids)
        query = f"SELECT {_scan_columns(cursor, coll)} FROM {coll.table}"
        params: tuple[Any, ...] = ()
        where: List[str] = []
        if owner_only:
            # Keep mirrored payloads out of this process. Match the legacy
            # NULL/empty-instance rule below; runtime rows have no instance.
            legacy = "owner_device_id IS NULL"
            params = (ctx.device_id,)
            if "instance_id" in coll.local_fields:
                legacy += " AND (instance_id IS NULL OR instance_id = '' OR instance_id = %s)"
                params += (_my_instance_id(),)
            where.append(f"(owner_device_id = %s OR ({legacy}))")
        if ids is not None:
            where.append(f"{coll.keys[0]} IN ({', '.join(['%s'] * len(ids))})")
            params += tuple(ids)
        if where:
            query += " WHERE " + " AND ".join(where)
        cursor.execute(query, params)
        rows = fetch_dicts(cursor)
    seen = set()
    skipped = 0
    for row in rows:
        if owner_only:
            owner = row.get("owner_device_id")
            if owner not in (None, ctx.device_id):
                continue
            # NULL owner means "this worker" only for rows this install
            # wrote; a shared database's rows from other installs wait for
            # their device to join (legacy map) before anyone publishes them.
            if owner is None and (row.get("instance_id") or "") not in ("", _my_instance_id()):
                continue
        try:
            plaintext = serialize_row(coll, row)
        except ApplyError:
            # One unreadable row (locked credential storage, a bad value) must
            # not stop the rest of the collection.
            skipped += 1
            continue
        if plaintext is None:
            continue
        record_id = coll.record_id(plaintext)
        seen.add(record_id)
        if coll.name == "presence" and record_id != ctx.device_id:
            continue  # only that device publishes it; peers refuse it from anyone else
        existing = known.get(record_id)
        pending_active = coll.name == "session_active" and bool(row.get("local_pending"))
        if (not pending_active and existing is not None and not bool(existing["deleted"])
                and existing["content_hash"] == content_hash(coll, plaintext)):
            continue
        changed.append((record_id, row))
    if skipped:
        # A row we could not read has a record id we could not compute, so a
        # missing id proves nothing this pass: publish no deletions.
        logger.debug("Scan of %s skipped %d unreadable rows; deletions deferred", collection, skipped)
    else:
        retained = set(retain)
        for record_id, existing in known.items():
            if record_id in seen or record_id in retained or bool(existing["deleted"]):
                continue
            if owner_only and existing.get("origin_device_id") != ctx.device_id:
                continue
            if coll.name == "presence" and record_id != ctx.device_id:
                continue
            changed.append((record_id, None))
    for start in range(0, len(changed), SCAN_PUBLISH_BATCH):
        with get_db() as conn:
            cursor = conn.cursor()
            for record_id, row in changed[start:start + SCAN_PUBLISH_BATCH]:
                if row is None and owner_only and _owned_in_network(cursor, ctx, coll, record_id):
                    continue
                try:
                    if record(cursor, collection, record_id, row, ctx=ctx) is not None:
                        published += 1
                except TransientApplyError:
                    continue
    return published


SCAN_PUBLISH_BATCH = 200


def _owned_in_network(cursor, ctx: NetworkContext, coll: policy.Collection, record_id: str) -> bool:
    """Missing from the owner query, yet not gone: a hand-off moved it.

    Reread in the publishing transaction: the row is still here and owned by
    this device (handed back since phase one; the next scan publishes it) or
    by another active member of this network (every hand-off target is one;
    that worker publishes it). Any other missing row is retracted as before.
    """
    row = _read_row(cursor, coll, record_id)
    owner = row.get("owner_device_id") if row is not None else None
    if not owner:
        return False
    if owner == ctx.device_id:
        return True
    member = ctx.member(owner)
    return member is not None and member.status == membership.STATUS_ACTIVE


def _scan_columns(cursor, coll: policy.Collection) -> str:
    """The select list for a collection scan: every column but ``scan_skip``.

    Read from the live table rather than the policy, so a column a migration
    added still reaches ``shared_row`` and the serializer.
    """
    if not coll.scan_skip:
        return "*"
    cursor.execute(f"SELECT * FROM {coll.table} LIMIT 0")
    names = [column[0] for column in cursor.description or () if column[0] not in coll.scan_skip]
    return ", ".join('"' + name.replace('"', '""') + '"' for name in names) if names else "*"


@background_database_work
def scan_all(*, ctx: Optional[NetworkContext] = None, include_catalog: bool = True,
             strict: bool = False, collections: Optional[Iterable[str]] = None,
             session_ids: Optional[Iterable[str]] = None) -> int:
    """Reconcile selected shared collections and, if selected, the catalog.

    With no selection, include the memory/plugin file publishers too. A narrow
    catalog pass preserves ordering between session rows and their children.
    ``session_ids`` limits a selected catalog pass to those sessions (see
    ``catalog.publish_owned``); without it the whole catalog is reconciled.
    """
    ctx = ctx or context()
    if ctx is None:
        return 0
    ctx = _ensure_safe_write_key(ctx)
    total = 0
    selected = set(collections) if collections is not None else None
    for name in policy.SCANNED_COLLECTIONS:
        if selected is not None and name not in selected:
            continue
        try:
            total += scan_collection(name, ctx=ctx)
        except Exception:  # noqa: BLE001
            logger.warning("Scan of %s failed", name, exc_info=True)
            if strict:
                raise
    if include_catalog and (selected is None or selected.intersection(policy.CATALOG_COLLECTIONS)):
        try:
            from app.network import catalog
            total += catalog.publish_owned(
                ctx=ctx, session_ids=None if selected is None else session_ids)
        except Exception:  # noqa: BLE001
            logger.warning("Catalog publish failed", exc_info=True)
            if strict:
                raise
    if selected is not None and "memory" in selected:
        try:
            # Stage committed files before scanning SQL, even without a catalog
            # pass. Memory is an explicit publisher, not SCANNED_COLLECTIONS.
            from app.network import memory_records
            total += memory_records.publish(ctx=ctx)
        except Exception:  # noqa: BLE001
            logger.warning("memory_records publish failed", exc_info=True)
            if strict:
                raise
    if include_catalog and selected is not None and "plugins_desired" in selected:
        # Plugin mutations request a narrow pass too, not just periodic scans.
        from app.network import plugins_sync
        total += plugins_sync.publish(ctx=ctx)
    if include_catalog and selected is None:
        for module_name in ("memory_records", "plugins_sync"):
            try:
                import importlib
                module = importlib.import_module("app.network." + module_name)
                total += module.publish(ctx=ctx)
            except Exception:  # noqa: BLE001
                logger.warning("%s publish failed", module_name, exc_info=True)
                if strict:
                    raise
    if total:
        kick()
    return total


# ---------------------------------------------------------------------------
# Applying
# ---------------------------------------------------------------------------

@dataclass
class ApplyResult:
    applied: int = 0
    duplicate: int = 0
    pending: int = 0
    rejected: int = 0  # permanent: the op can never apply and the stream moved past it
    retry: int = 0     # transient: kept in place, the peer resends it
    lost: int = 0
    own_ahead: int = 0  # highest seq of our own current stream seen that we do not hold
    own_ahead_clock: int = 0  # highest clock among those ops (#1506)
    reasons: List[str] = field(default_factory=list)
    blocked: List[dict] = field(default_factory=list)
    touched: List[Tuple[str, str, str]] = field(default_factory=list)
    # Private, post-commit continuations; never advertised as applied frontiers.
    _pending_drains: set[Tuple[str, int]] = field(default_factory=set, repr=False)
    _pending_more: bool = field(default=False, repr=False)

    def retry_operation(self, data: Mapping[str, Any], reason: str) -> None:
        self.retry += 1
        self.reasons.append(reason)
        if len(self.blocked) < 20:
            self.blocked.append({"origin_device_id": data.get("origin_device_id"),
                                 "incarnation": data.get("origin_incarnation"),
                                 "seq": data.get("origin_seq"), "reason": reason[:200]})

    def as_dict(self) -> dict:
        return {"applied": self.applied, "duplicate": self.duplicate, "pending": self.pending,
                "rejected": self.rejected, "retry": self.retry, "lost": self.lost,
                "reasons": self.reasons[:20], "blocked": self.blocked[:20]}


def _origin_allowed(cursor, ctx: NetworkContext, env: Envelope) -> Optional[Member]:
    """The member an envelope claims to come from, or None for an unknown origin.

    A revoked device is honoured only up to the stream position recorded in
    its revocation: nothing from a newer incarnation (a removed device could
    otherwise open a fresh stream with a fresh sequence budget) and nothing
    past ``last_seq_accepted`` in the incarnation the revoker knew.
    """
    member = ctx.member(env.origin_device_id)
    if member is None:
        return None
    if member.status == membership.STATUS_REVOKED:
        limit = member.last_seq_accepted
        limit_incarnation = member.last_incarnation_accepted
        if limit_incarnation is None:
            # Revocation from before incarnations were recorded: the streams
            # this worker already knew are the only ones it will ever honour.
            limit_incarnation = store.highest_incarnation(cursor, env.origin_device_id)
        if limit is None or env.origin_incarnation > int(limit_incarnation):
            raise ApplyError("origin revoked")
        if env.origin_incarnation == int(limit_incarnation) and env.origin_seq > int(limit):
            raise ApplyError("origin revoked")
    return member


def _verify_recovery_origin(ctx: NetworkContext, env: Envelope) -> Member:
    """An unknown origin may only introduce itself with a self-certifying record.

    Two cases: a recovery certificate (proof under the network key), and the
    founder's own self-signed certificate when a replica is replayed from
    the beginning (hub restore) and the founder is not yet in the members.
    """
    if env.collection != "membership" or env.key_version not in ctx.keyring:
        raise TransientApplyError("unknown origin")
    try:
        from app.network.keyring import open_envelope
        row, decryption_key = open_envelope(ctx, env)
        record_data = _parse_json((row or {}).get("record"))
        member = membership.verify_certificate(record_data, network_id=ctx.network_id, members=ctx.members,
                                               founder_device_id=ctx.founder_device_id,
                                               network_key=decryption_key)
    except (crypto.CryptoError, envelope_mod.EnvelopeError, membership.MembershipError, AttributeError, TypeError) as exc:
        raise TransientApplyError("unknown origin") from exc
    if member.device_id != env.origin_device_id:
        raise TransientApplyError("unknown origin")
    is_recovery = record_data.get("type") == membership.TYPE_RECOVERY
    is_founder = (record_data.get("type") == membership.TYPE_CERTIFICATE
                  and record_data.get("issued_by") == member.device_id == ctx.founder_device_id)
    if not (is_recovery or is_founder):
        raise TransientApplyError("unknown origin")
    return member


def apply_envelope(cursor, data: Mapping[str, Any], *, ctx: Optional[NetworkContext] = None,
                   result: Optional[ApplyResult] = None) -> str:
    """Apply one envelope; ``apply_batch`` drains buffered successors after commit.

    Returns ``applied`` | ``duplicate`` | ``pending`` | ``lost`` | ``rejected``.
    ``rejected`` means the op was refused for good and, when it was the next
    in its stream, the watermark moved past it. Raises ``TransientApplyError``
    when the op must be retried later and ``ApplyError`` for a refusal that
    happened before the op's place in its stream was known (bad signature,
    wrong network, malformed).
    """
    ctx = ctx or require_context()
    result = result if result is not None else ApplyResult()
    try:
        env = Envelope.from_dict(data)
    except envelope_mod.EnvelopeError as exc:
        raise ApplyError("malformed: " + str(exc)) from exc
    if env.network_id != ctx.network_id:
        raise ApplyError("wrong network")
    if env.origin_device_id == ctx.device_id:
        if not env.verify_signature(ctx.identity.signing_public):
            raise ApplyError("bad signature")
        if env.origin_incarnation >= ctx.identity.incarnation:
            if env.origin_incarnation == ctx.identity.incarnation and \
                    env.origin_seq > store.own_watermark(cursor, ctx.device_id, env.origin_incarnation):
                # Signed by this device, yet not in its outbox: our history
                # went backwards (restore from backup). ``apply_batch`` moves
                # to a fresh incarnation once the batch is stored.
                result.own_ahead = max(result.own_ahead, env.origin_seq)
                result.own_ahead_clock = max(result.own_ahead_clock, env.clock)
            return "duplicate"  # our own op coming back
        # An op this device signed in an earlier incarnation: our own history
        # that a backup restore lost. Re-import it like any other stream.
        member = ctx.member(ctx.device_id)
        if member is None:
            return "duplicate"
    else:
        refused: Optional[str] = None
        try:
            member = _origin_allowed(cursor, ctx, env)
        except ApplyError as exc:
            member, refused = ctx.member(env.origin_device_id), str(exc)
        if member is None:
            member = _verify_recovery_origin(ctx, env)
        if not env.verify_signature(member.signing_public):
            raise ApplyError("bad signature")
        if refused is not None:
            # The stream moved past what this device may still say. When the
            # op is the next in its stream, advance past it so the peer stops
            # resending it; otherwise simply drop it.
            highest = store.highest_incarnation(cursor, env.origin_device_id)
            if env.origin_incarnation >= highest:
                watermark = store.get_watermark(cursor, env.origin_device_id, env.origin_incarnation)
                if env.origin_seq == watermark + 1:
                    store.set_watermark(cursor, env.origin_device_id, env.origin_incarnation, env.origin_seq)
            result.reasons.append(refused)
            return "rejected"
    if env.key_version not in ctx.keyring:
        raise TransientApplyError("unknown key version %d" % env.key_version)

    # Stream ordering per (origin, incarnation).
    highest = store.highest_incarnation(cursor, env.origin_device_id)
    if env.origin_incarnation < highest:
        raise ApplyError("stale incarnation")
    watermark = store.get_watermark(cursor, env.origin_device_id, env.origin_incarnation)
    if env.origin_seq <= watermark:
        # A previous catch-up may have stopped between committed chunks.
        result._pending_drains.add((env.origin_device_id, env.origin_incarnation))
        return "duplicate"
    if env.origin_seq > watermark + 1:
        if env.origin_seq > watermark + PENDING_WINDOW:
            raise ApplyError("sequence too far ahead of the stream")
        if store.count_pending(cursor, env.origin_device_id, env.origin_incarnation) >= PENDING_CAP_PER_STREAM:
            raise ApplyError("too many buffered operations for this stream")
        store.stash_pending(cursor, env.to_dict())
        return "pending"

    outcome = _apply_next(cursor, ctx, env, member, result)
    store.set_watermark(cursor, env.origin_device_id, env.origin_incarnation, env.origin_seq)
    store.drop_pending_upto(cursor, env.origin_device_id, env.origin_incarnation, env.origin_seq)
    if env.origin_incarnation > highest and highest:
        store.clear_pending_stream(cursor, env.origin_device_id, highest)
    # Continue only after this transaction commits, not recursively under its
    # state lock. A legacy pending buffer can contain thousands of successors.
    result._pending_drains.add((env.origin_device_id, env.origin_incarnation))
    return outcome


SECRET_PLACEHOLDER = "<secret>"


def redact_secrets(record: Any) -> Any:
    """A conflict's losing record with its encrypted columns replaced by a placeholder.

    ``sync_conflicts`` is kept in plaintext JSON and listed through the API, so
    a column that is encrypted at rest (``_enc``) must never be stored there.
    """
    if not isinstance(record, Mapping) or not record.get("_enc"):
        return record
    encrypted_columns = set(record["_enc"])
    return {k: (SECRET_PLACEHOLDER if k in encrypted_columns else v) for k, v in record.items() if k != "_enc"}


def redact_stored_conflicts() -> int:
    """Redact conflicts stored before losing remote writes were redacted.

    Idempotent: a redacted record has no ``_enc`` left. Returns rows rewritten.
    Runs on every boot, so only rows that still carry ``_enc`` leave the
    database: reading and parsing every stored conflict cost seconds on a
    worker with a large conflict history.
    """
    rewritten = 0
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id, losing_record FROM sync_conflicts WHERE losing_record ->> '_enc' IS NOT NULL")
        for row in cursor.fetchall():
            record = _parse_json(row["losing_record"])
            redacted = redact_secrets(record)
            if redacted is not record:
                cursor.execute("UPDATE sync_conflicts SET losing_record = %s WHERE id = %s",
                               (json.dumps(redacted, separators=(",", ":"), ensure_ascii=False, default=str), row["id"]))
                rewritten += 1
    return rewritten


def _deleted_parent(cursor, ctx: NetworkContext, env: Envelope, *, waited: bool = False) -> Optional[str]:
    """An enforced child dependency that was deleted, not merely slow to arrive.

    Only CASCADE children are terminal on parent deletion. Optional references
    and RESTRICT relationships retain their existing materialization/retry rules.
    Never infer deletion from absence alone, or while a local parent is present.
    The allowlisted parents have generated IDs with no undelete API:
    tags: app/api/tags.py:31; notes: app/api/notes.py:153;
    api_users: app/api/api_users.py:76; sessions:
    app/core/session_orchestration.py:1243, app/core/session_sync.py:150.
    Their tombstones are terminal even when concurrent child clocks are higher.
    Agent IDs are routinely reused: permission rules always wait for their agent.
    Do not add reusable-ID parents here without a causal/recreation check.

    ``waited``: every shared reference a parent's deletion cascades or clears
    (``_PARENT_REFERENCES``, scanned collections only, so never an
    owner-ordered one). The caller asks only once the op has waited
    ``DELETED_PARENT_WAIT_S`` for a re-creation (#1720).
    """
    dependencies = _PARENT_REFERENCES.get(env.collection, ()) if waited else {
        "session_tags": (("session_id", "sessions"), ("tag_id", "tags")),
        "note_attachments": (("note_id", "notes"),),
        "api_user_credentials": (("api_user_id", "api_users"),),
        "api_user_profiles": (("api_user_id", "api_users"),),
        "user_credential_policies": (("api_user_id", "api_users"),),
    }.get(env.collection, ())
    if env.op != OP_UPSERT or not dependencies:
        return None
    from app.network.keyring import open_envelope
    row, _key = open_envelope(ctx, env)
    for column, parent in dependencies:
        rid = row.get(column)
        if not isinstance(rid, str) or not rid:
            continue
        version = store.get_record(cursor, parent, rid)
        if version and version["deleted"] and _read_row(cursor, policy.collection(parent), rid) is None:
            return f"parent deleted: {parent}/{rid}"
    return None


# #1720: a child of a parent this worker holds a tombstone for, where the
# parent's id can be reused (agents) or the reference is optional (SET NULL),
# may name a re-creation still on its way in another origin's stream, so it
# waits. Not forever: after this long since its first such refusal here it is
# kept as a conflict like a terminal parent's child, and the rest of its stream
# applies. The wait is in memory; a restart starts it again.
DELETED_PARENT_WAIT_S = 600.0
# (network, this device, origin, incarnation) -> {seq: first refusal}.
_parent_waits: Dict[Tuple[str, str, str, int], Dict[int, float]] = {}


def _parent_wait_over(ctx: NetworkContext, env: Envelope) -> bool:
    """Whether this op has waited ``DELETED_PARENT_WAIT_S`` for its deleted parent.

    The entry stays after the wait is over, so a rolled-back apply (the
    shim's chunk fallback, a redone batch, a failed commit) or a peer that
    went offline does not start the wait again. The stream's next blocked op
    does not replace it either: the transaction that rejected it may still
    roll back. One transaction applies at most ``APPLY_CHUNK`` ops of a
    stream, so an entry that far behind the op asking is committed and goes.
    """
    key = (ctx.network_id, ctx.device_id, env.origin_device_id, env.origin_incarnation)
    now = time.monotonic()
    with _lock:
        waits = _parent_waits.setdefault(key, {})
        for seq in [seq for seq in waits if seq < env.origin_seq - APPLY_CHUNK]:
            del waits[seq]
        first = waits.setdefault(env.origin_seq, now)
    return now - first >= DELETED_PARENT_WAIT_S


def _lock_deleted_session_handoffs(cursor, items: Iterable[Mapping[str, Any]]) -> None:
    """Lock the hand-off creation (X) and headers (H) of every session this batch deletes.

    Right after network_state, before any counter: the tombstone's FK cascade
    deletes those staged rows, and a local delete or hand-off holding H waits
    for the counter or session rows (order: app/db/session_locks.py, #1215).
    """
    from app.db.session_locks import lock_handoff_creation, lock_handoff_history

    deleted = sorted({item.get("record_id") for item in items
                      if isinstance(item, Mapping) and item.get("collection") == "sessions"
                      and (item.get("op") == OP_DELETE or bool(item.get("deleted")))
                      and isinstance(item.get("record_id"), str)})
    # Every creation lock (X) before any header: a header created between a
    # scan and the cascade would be locked by nobody (review S6).
    lock_handoff_creation(cursor, deleted)
    for sid in deleted:
        lock_handoff_history(cursor, sid)


def _lock_deleted_connectors(cursor, items: Iterable[Mapping[str, Any]]) -> None:
    """Take the journal lock of every connector this batch deletes, sorted.

    Before any envelope: the delete takes it before the row (#1399), and an
    earlier write of the same row in this transaction would hold the row while
    import_watch holds the lock and waits for the row. Upserts never take it.
    """
    from app.db.watches import lock_connector

    for cid in sorted({item.get("record_id") for item in items
                       if isinstance(item, Mapping) and item.get("collection") == "connectors"
                       and (item.get("op") == OP_DELETE or bool(item.get("deleted")))
                       and isinstance(item.get("record_id"), str)}):
        lock_connector(cursor, cid)


def _lock_mirror_event_counters(cursor, record_ids: Iterable[str], *,
                                existed: Iterable[str] = ()) -> set[str]:
    """After network_state, take sorted counters BEFORE any mirror event rows.

    Delete takes C before sweeping events. Reconciliation's UPSERT can lock an
    existing committed event, so event -> C deadlocks against that sweep. Batch
    callers reserve the entire page/window here, not one session at a time.
    Keep this inside the synchronous DB transaction, never across network I/O.

    Returns the sessions deleted before or while this reservation ran.
    Callers MUST drop those sessions' events: inserting them would recreate
    orphan events and a positive counter for a deleted chat (#1222). A chat
    counts as deleted when the fresh-snapshot cleanup sees it vanish, when
    ``existed`` (the caller saw its row earlier in this transaction) names a
    chat now absent, or when its row is absent but ``sync_records`` knows it
    (the durable answer; the process-local ``mark_sessions_deleted`` cache only
    saves that lookup). Absence alone means "not arrived yet".
    """
    from app.db.session_locks import deleted_sessions, mark_sessions_deleted

    session_ids = sorted({rid.split("|", 1)[0] for rid in record_ids
                          if isinstance(rid, str) and "|" in rid})
    reserved, present = [], set()
    for sid in session_ids:
        cursor.execute(
            "INSERT INTO session_event_counters (session_id, next_seq) "
            "SELECT id, 0 FROM sessions WHERE id = %s "
            "ON CONFLICT (session_id) DO UPDATE SET next_seq = session_event_counters.next_seq "
            "RETURNING session_id, next_seq",
            (sid,),
        )
        row = cursor.fetchone()
        # A post-delete recreation is always zero. A positive locked counter
        # already serializes deletion, so hot ingestion needs no cleanup SQL.
        if row is not None:
            present.add(sid)
            if int(row["next_seq"]) == 0:
                reserved.append(sid)
    # A delete that committed between the caller's read and this INSERT left
    # no row for the INSERT to find: the caller's observation proves it.
    gone = {sid for sid in existed if sid in session_ids and sid not in present}
    if reserved:
        # INSERT's snapshot may see S, wait behind deletion's C, then recreate
        # C after deletion commits. This MUST be a fresh statement/snapshot.
        # Only clean zero-valued reservations we actually acquired: a durable
        # post-delete Stop warning can legitimately own a positive counter.
        placeholders = ", ".join(["%s"] * len(reserved))
        # The INSERT saw the session; this fresh statement does not: the
        # delete committed while we waited. Same statement, no extra trip.
        cursor.execute(
            f"DELETE FROM session_event_counters WHERE session_id IN ({placeholders}) "
            "AND next_seq = 0 AND NOT EXISTS (SELECT 1 FROM sessions "
            "WHERE sessions.id = session_event_counters.session_id) RETURNING session_id",
            tuple(reserved),
        )
        vanished = {row["session_id"] for row in cursor.fetchall()}
        present -= vanished
        gone |= vanished
    marked = deleted_sessions(session_ids, present=present)
    unknown = [sid for sid in session_ids if sid not in present and sid not in gone and sid not in marked]
    if unknown:
        # The marks are only a cache (bounded, lost on restart). The durable
        # answer: sync_records knows the chat but its row is gone. A tombstone,
        # or a local delete the scan has not published yet; sessions have no
        # undelete. No record at all means the create has not arrived yet.
        placeholders = ", ".join(["%s"] * len(unknown))
        cursor.execute(
            f"SELECT record_id FROM sync_records WHERE collection = 'sessions' "
            f"AND record_id IN ({placeholders})",
            tuple(unknown),
        )
        gone |= {row["record_id"] for row in cursor.fetchall()}
    absent = [sid for sid in session_ids if sid not in present]
    if absent:
        # A chat this worker deleted as owner may have no record at all
        # (never synced here): its fact is the durable answer (#1308).
        gone |= store.deleted_session_ids(cursor, absent)
    if gone:
        # Carry the fact to a later reservation in this batch (per-op apply)
        # without another lookup.
        mark_sessions_deleted(gone)
    return gone | marked


def _apply_next(cursor, ctx: NetworkContext, env: Envelope, member: Member, result: ApplyResult) -> str:
    """Apply the next op of a stream; classify what cannot be applied.

    Transient failures propagate (the watermark stays, the peer resends).
    Permanent ones (a membership record that does not verify, a row the
    database refuses) become ``rejected``: the loser is kept in the conflicts
    list so nothing disappears silently, and the caller moves the watermark.
    """
    _savepoint(cursor, "SAVEPOINT apply_op")
    try:
        outcome = _apply_in_order(cursor, ctx, env, member, result)
    except TransientApplyError:
        _savepoint(cursor, "ROLLBACK TO SAVEPOINT apply_op")
        raise
    except ApplyError as exc:
        _savepoint(cursor, "ROLLBACK TO SAVEPOINT apply_op")
        result.reasons.append(str(exc))
        return "rejected"
    except (*_permanent_db_errors(), *session_event_store.BLOCK_ERRORS) as exc:
        _savepoint(cursor, "ROLLBACK TO SAVEPOINT apply_op")
        import sqlite3
        from psycopg2.errors import ForeignKeyViolation

        reason = "storage refused the record: " + type(exc).__name__
        unopened = isinstance(exc, session_event_store.BLOCK_ERRORS)
        if unopened:
            # It changes an old event whose block cannot be opened or put back.
            # Waiting would not mend that, and would hold up every other chat of
            # this peer. The owner's whole log, asked for in the transaction that
            # moves the watermark, brings what is refused here.
            reason = str(exc)
            from app.network import transcripts
            if env.collection == "session_events" and transcripts.queue_damaged(
                    cursor, env.record_id.rpartition("|")[0], exc, ctx):
                store.insert_op(cursor, env.to_dict(), _lane(policy.collection(env.collection)))
                result.reasons.append(reason)
                return "rejected"
            # A chat this worker runs: its own log is the one that counts.
        if (isinstance(exc, ForeignKeyViolation) or getattr(exc, "pgcode", None) == "23503"
                or getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY):
            deleted = _deleted_parent(cursor, ctx, env)
            if deleted is None:
                deleted = _deleted_parent(cursor, ctx, env, waited=True)
                if deleted is None or not _parent_wait_over(ctx, env):
                    # Ordering is per origin, not global. A genuinely missing
                    # parent can still arrive; retain the child and its position.
                    raise TransientApplyError("Referenced record has not arrived yet") from exc
            # CASCADE deletion wins over an in-flight child. Keep the refusal
            # as a conflict, then allow its retraction and later lifecycle ops
            # to drain instead of retrying an impossible dependency forever.
            reason = deleted
        logger.warning("Operation %s/%s from %s could not be stored (%s); kept as a conflict",
                       env.collection, env.record_id, env.origin_device_id, reason)
        try:
            from app.network.keyring import open_envelope
            plaintext, _key = open_envelope(ctx, env)
        except (crypto.CryptoError, envelope_mod.EnvelopeError):
            plaintext = None
        # The version held here may be in that same block.
        existing = None if unopened else store.get_record(cursor, env.collection, env.record_id)
        store.add_conflict(cursor, collection=env.collection, record_id=env.record_id, losing_clock=env.clock,
                           losing_device_id=env.origin_device_id,
                           losing_record=redact_secrets(plaintext) if env.op == OP_UPSERT else {"_deleted": True},
                           winning_clock=int(existing["clock"]) if existing else env.clock,
                           winning_device_id=existing["origin_device_id"] if existing else ctx.device_id)
        result.reasons.append(reason)
        # A local materialization refusal is not a hole in the signed log.
        # Preserve it for relays just like a losing LWW operation; downstream
        # peers evaluate their own dependencies without a forced bootstrap.
        store.insert_op(cursor, env.to_dict(), _lane(policy.collection(env.collection)))
        return "rejected"
    _savepoint(cursor, "RELEASE SAVEPOINT apply_op")
    return outcome


def _local_values_kept(coll: policy.Collection, incoming: Mapping[str, Any],
                       row: Mapping[str, Any]) -> bool:
    """Republish what this worker kept over a peer's record: an API key's
    deletion, or credentials retained from an omitted field or newer generation.

    Compare the returned timestamp as an instant. A naive incoming timestamp
    was interpreted in the database session's zone; the returned offset gives
    its interpretation when it represents the same local wall time.
    """
    if coll.name == "api_users":  # A key deleted here stays deleted.
        return bool(row.get("removed_at") and not incoming.get("removed_at"))
    if coll.name != "model_providers":
        return False
    # A winning old/just-upgraded peer can omit billing fields that this
    # installation already trusts. Publish the merged row rather than marking
    # its key-bearing local hash as acknowledged by a peer that never saw it.
    if any(secret in coll.fields and secret not in coll.local_fields
           and secret not in incoming and row.get(binding) == _my_instance_id()
           for secret, binding in (("balance_key", "balance_instance_id"),)):
        return True
    if row.get("codex_last_refresh") is None:
        return False
    if incoming.get("codex_last_refresh") is None:
        return True
    stored = datetime.fromisoformat(str(row["codex_last_refresh"]))
    received = datetime.fromisoformat(str(incoming["codex_last_refresh"]))
    if received.tzinfo is None:
        received = received.replace(tzinfo=stored.tzinfo)
    return stored != received


def _merge_losing_provider_credentials(cursor, ctx: NetworkContext, coll: policy.Collection, record_id: str,
                                       incoming: Mapping[str, Any], existing: Mapping[str, Any]) -> bool:
    """A row-LWW loser can still carry the newest subscription generation.

    Keep the ordinary fields and their winning clock/origin. Leave the winning
    hash unchanged so scan publishes the combined row, including to old peers.
    Never revive a tombstone, and never advance with an unversioned bundle.
    Like a winning replacement, a merge that would change the row waits while
    it holds an unsigned local change (``_check_local``, #1605).
    """
    if (coll.name != "model_providers" or existing["deleted"]
            or not incoming.get("codex_last_refresh")):
        return False
    # Writers (including older versions) send the whole bundle. A partial
    # record must not advance its timestamp while leaving old token columns.
    if not all(name in incoming for name in _PROVIDER_CREDENTIAL_FIELDS):
        return False
    from app.db.model_provider_slots import lock_model_provider_slots, reconcile_model_provider_slots
    lock_model_provider_slots(cursor)
    cursor.execute("SELECT 1 FROM model_providers WHERE id = %s "
                   "AND (codex_last_refresh IS NULL OR codex_last_refresh < %s) FOR UPDATE",
                   (record_id, incoming["codex_last_refresh"]))
    if cursor.fetchone() is None:
        return False  # not newer: nothing changes
    _check_local(cursor, ctx, coll, record_id, existing, deleting=False, incoming=incoming)
    encrypted = list(incoming.get("_enc") or [])
    values = [_column_value(coll, name, incoming[name], encrypted)
              for name in _PROVIDER_CREDENTIAL_FIELDS]
    updates = ", ".join(f"{name} = %s" for name in _PROVIDER_CREDENTIAL_FIELDS)
    cursor.execute(
        f"UPDATE model_providers SET {updates}, revision = %s WHERE id = %s "
        "AND (codex_last_refresh IS NULL OR codex_last_refresh < %s)",
        (*values, str(uuid4()), record_id, incoming["codex_last_refresh"]))
    changed = bool(cursor.rowcount)
    if changed:
        reconcile_model_provider_slots(cursor)
    return changed


def _insert_op_unwritten(cursor, coll: policy.Collection, env: Envelope,
                         existing: Optional[Mapping[str, Any]]) -> None:
    """Keep for forwarding an operation whose record stays as it is here."""
    if coll.name == "session_events" and existing is not None:
        # Written events become rows on the way; this one may still be packed.
        # (Without a version here, retention keeps the operation either way.)
        session_id, seq = _local_keys(coll, env.record_id)
        session_event_store.make_next_writable(cursor, session_id, int(seq))
    store.insert_op(cursor, env.to_dict(), _lane(coll))


@session_event_store.refusals_are_block_errors()
def _apply_in_order(cursor, ctx: NetworkContext, env: Envelope, member: Member, result: ApplyResult) -> str:
    if env.collection in policy.RETIRED_COLLECTIONS:
        # A peer on an older build still publishes a collection this build
        # retired: consume the op (the watermark moves) but never store,
        # materialize or forward it.
        _observe_clock(cursor, env.clock)
        return "applied"
    coll = policy.collection(env.collection) if env.collection in policy.COLLECTIONS else None
    if coll is None:
        # Unknown collection (newer peer): keep the op for forwarding, skip materialization.
        store.insert_op(cursor, env.to_dict(), store.LANE_SETTINGS)
        _observe_clock(cursor, env.clock)
        return "applied"
    _observe_clock(cursor, env.clock)
    try:
        from app.network.keyring import open_envelope
        plaintext, _decryption_key = open_envelope(ctx, env)
    except (crypto.CryptoError, envelope_mod.EnvelopeError) as exc:
        raise ApplyError("cannot open payload") from exc

    if not _incoming_row_is_shared(coll, env.record_id, plaintext):
        # A permanent refusal consumes this sequence without storing the
        # payload in domain rows, sync records, conflicts or the forwarding log.
        raise ApplyError("local-only row")

    if coll.name == "presence" and not _presence_names_only(
            env.origin_device_id, env.record_id, plaintext if env.op == OP_UPSERT else None):
        # Each device publishes its own presence (endpoints, capabilities,
        # install id). A member's signed op about another device would
        # replace that device's reachability on every peer.
        raise ApplyError("presence for another device")

    if env.op == OP_UPSERT:
        plaintext = _project_legacy_agent(coll, env.record_id, plaintext)
        if plaintext is None:
            # No absent default row enters scan's tombstone path, which would
            # fail an older peer's automation FK before its rewrite arrives.
            return "applied"

    # _observe_clock (or the enclosing chunk) already owns network_state.
    if coll.name == "session_events" and _lock_mirror_event_counters(cursor, [env.record_id]):
        # The chat was deleted under us: consume the op, store nothing.
        return "duplicate"

    if coll.name == "session_active":
        if env.op == OP_UPSERT and (
                plaintext.get("session_id") != env.record_id or not isinstance(plaintext.get("is_active"), bool)
                or not _valid_snooze(plaintext.get("snoozed_until"))):
            raise ApplyError("malformed session membership")
        _sign_pending_membership(cursor, ctx, coll, env.record_id, env.clock)
    existing = store.get_record(cursor, env.collection, env.record_id)
    if coll.mode == policy.MODE_OWNER_ORDERED:
        # Owner-ordered: the owner's stream order is the order. No clock race.
        wins = existing is None or env.origin_device_id == existing["origin_device_id"] or \
            envelope_mod.compare(env.clock, env.origin_device_id, int(existing["clock"]), existing["origin_device_id"]) > 0
    else:
        wins = existing is None or envelope_mod.compare(
            env.clock, env.origin_device_id, int(existing["clock"]), existing["origin_device_id"]) > 0
    if not wins:
        merged = env.op == OP_UPSERT and _merge_losing_provider_credentials(
            cursor, ctx, coll, env.record_id, plaintext, existing)
        if merged:
            result.touched.append((env.collection, env.record_id, env.op))
        # The network already moved past this write; keep it as a conflict
        # record, unless it says the same thing as what we already hold.
        incoming_hash = content_hash(coll, plaintext) if env.op == OP_UPSERT else ""
        if incoming_hash == (existing["content_hash"] or "") and bool(existing["deleted"]) == (env.op == OP_DELETE):
            _insert_op_unwritten(cursor, coll, env, existing)
            return "applied" if merged else "lost"
        losing_record = redact_secrets(plaintext) if env.op == OP_UPSERT else {"_deleted": True}
        store.add_conflict(cursor, collection=env.collection, record_id=env.record_id, losing_clock=env.clock,
                           losing_device_id=env.origin_device_id, losing_record=losing_record,
                           winning_clock=int(existing["clock"]), winning_device_id=existing["origin_device_id"])
        _insert_op_unwritten(cursor, coll, env, existing)
        return "applied" if merged else "lost"

    if env.op == OP_DELETE and _grant_deletion_widens_key(cursor, coll, env.record_id):
        # Fail closed (see _grant_deletion_widens_key): keep the assignment and
        # this worker's view of it, record the refused deletion as a conflict,
        # and keep the op for forwarding so the origin's stream has no gap.
        logger.warning("Kept API-key assignment %s: its deletion from %s would make the key unrestricted",
                       env.record_id, env.origin_device_id)
        store.add_conflict(cursor, collection=env.collection, record_id=env.record_id, losing_clock=env.clock,
                           losing_device_id=env.origin_device_id, losing_record={"_deleted": True},
                           winning_clock=int(existing["clock"]) if existing else env.clock,
                           winning_device_id=existing["origin_device_id"] if existing else ctx.device_id)
        store.insert_op(cursor, env.to_dict(), _lane(coll))
        return "lost"

    if env.collection == "membership":
        _apply_membership(cursor, ctx, plaintext)

    # A local change no op carries yet waits to be signed first (#1605).
    present = _check_local(cursor, ctx, coll, env.record_id, existing, deleting=env.op == OP_DELETE,
                           incoming=plaintext if env.op == OP_UPSERT else None,
                           winner=(env.clock, env.origin_device_id))

    # Keep the local loser (a concurrent local edit) for the conflicts list.
    if existing is not None and existing["origin_device_id"] != env.origin_device_id:
        local_row = _read_row(cursor, coll, env.record_id)
        if local_row is not None and not bool(existing["deleted"]):
            try:
                local_plain = serialize_row(coll, local_row, cursor=cursor)
            except ApplyError:
                local_plain = None
            incoming_hash = content_hash(coll, plaintext) if env.op == OP_UPSERT else ""
            if local_plain is not None and content_hash(coll, local_plain) != incoming_hash:
                store.add_conflict(cursor, collection=env.collection, record_id=env.record_id,
                                   losing_clock=int(existing["clock"]), losing_device_id=existing["origin_device_id"],
                                   losing_record=redact_secrets(local_plain), winning_clock=env.clock,
                                   winning_device_id=env.origin_device_id)
        elif local_row is None and bool(existing["deleted"]) and env.op == OP_UPSERT:
            # A deletion this upsert brings back: its loser on every worker,
            # the one that signed it included.
            store.add_conflict(cursor, collection=env.collection, record_id=env.record_id,
                               losing_clock=int(existing["clock"]), losing_device_id=existing["origin_device_id"],
                               losing_record={"_deleted": True}, winning_clock=env.clock,
                               winning_device_id=env.origin_device_id)

    refresh_billing = False
    if env.op == OP_DELETE:
        if coll.name == "presence":
            cursor.execute("DELETE FROM network_instance_aliases WHERE device_id = %s", (env.origin_device_id,))
        if present is not False:
            # Absent when read under lock: a row inserted since is a newer
            # local change, which the scanner publishes over this tombstone.
            _keep_attachments_before_delete(cursor, ctx, coll, env.record_id, (env.clock, env.origin_device_id))
            _materialize_op(cursor, coll, env.record_id, None, origin_device_id=env.origin_device_id,
                            signer=env.origin_device_id)
        store.put_record(cursor, env.collection, env.record_id, clock=env.clock, origin_device_id=env.origin_device_id,
                         content_hash="", deleted=True, order_seq=env.order_seq)
    else:
        plaintext = _prepare_mirror(cursor, coll, plaintext, origin_device_id=env.origin_device_id, ctx=ctx)
        refresh_billing = _billing_refresh_needed(cursor, coll, env.record_id, plaintext)
        try:
            row = _materialize_op(cursor, coll, env.record_id, plaintext,
                                  origin_device_id=env.origin_device_id, if_absent=present is False)
        except _KeepObservation as kept:
            if isinstance(kept, _RefusedDeletedSession):  # owes the tombstone (#1308)
                store.put_record(cursor, env.collection, env.record_id, clock=env.clock,
                                 origin_device_id=env.origin_device_id, content_hash="", deleted=False,
                                 order_seq=env.order_seq)
            # Consume/forward the origin stream without relabelling the value
            # we kept. A snapshot must still carry that value's original source.
            _insert_op_unwritten(cursor, coll, env, existing)
            return "lost"
        _after_mirror(cursor, coll, plaintext)
        if coll.name == "presence":
            _learn_presence_alias(cursor, ctx, plaintext, env.origin_device_id)
        local_hash = env.content_hash
        reserialized = None
        if row is not None:
            try:
                reserialized = serialize_row(coll, row, cursor=cursor)
                if reserialized is not None:
                    local_hash = _row_hash(coll, reserialized)
            except ApplyError:
                pass
        if row is not None and _local_values_kept(coll, plaintext, row):
            # Only an actual merge needs a new signed op, including when the
            # local rotation had not yet reached the outbox. Never compare a
            # wire hash to a database row's timezone-dependent spelling.
            local_hash = ""
        store.put_record(cursor, env.collection, env.record_id, clock=env.clock, origin_device_id=env.origin_device_id,
                         content_hash=local_hash, deleted=False, order_seq=env.order_seq,
                         quorum_free_hash=_baseline(coll, reserialized) if local_hash else None)
    # Stored for forwarding only once it applied: a failure above must not
    # leave an op in the log that this worker never materialized.
    store.insert_op(cursor, env.to_dict(), _lane(coll))
    result.touched.append((env.collection, env.record_id, env.op))
    if refresh_billing:
        result.touched.append(("provider_billing", env.record_id, OP_UPSERT))
    return "applied"


def _valid_snooze(value: Any) -> bool:
    """A membership record's optional wake time: absent/None or ISO-8601 with a zone."""
    if value is None:
        return True
    if not isinstance(value, str) or len(value) > 64:
        return False
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def _prepare_mirror(cursor, coll: policy.Collection, plaintext: Mapping[str, Any], *,
                    origin_device_id: Optional[str] = None, ctx: Optional[NetworkContext] = None) -> Mapping[str, Any]:
    """Owner-ordered rows may reference local-only rows; drop what we cannot see.

    ``origin_device_id`` is the worker that wrote the copy (the envelope's
    signer, or a snapshot item's recorded origin).
    """
    if coll.name == "sessions":
        from app.network import catalog
        return catalog.prepare_session_mirror(cursor, dict(plaintext), origin_device_id=origin_device_id,
                                              device_id=ctx.device_id if ctx is not None else None)
    return plaintext


def _after_mirror(cursor, coll: policy.Collection, plaintext: Mapping[str, Any]) -> None:
    if coll.name == "session_active":
        from app.network import session_active
        session_active.project(cursor, plaintext)
    elif coll.name == "sessions" and plaintext.get("id"):
        # The snooze is not a catalog field. When membership arrived before
        # the catalog row existed, carry its wake time onto the new row.
        from app.network import session_active
        session_active.project_snooze(cursor, plaintext["id"])
    elif coll.name == "session_events":
        from app.network import catalog
        catalog.after_event_mirrored(cursor, dict(plaintext))
    elif coll.name in ("artifacts", "note_attachments"):
        # Bytes are fetched on demand from a holder; remember what is missing.
        from app.network import blobs
        digest = plaintext.get("hash") if coll.name == "artifacts" else plaintext.get("blob_hash")
        size = plaintext.get("size") if coll.name == "artifacts" else plaintext.get("size_bytes")
        holder = plaintext.get("owner_device_id")
        if isinstance(digest, str) and digest:
            # Without the savepoint a failed upsert aborts the apply transaction.
            _savepoint(cursor, "SAVEPOINT blob_note")
            try:
                blobs.note_missing(digest, int(size or 0), holder, _cursor=cursor)
            except Exception:  # noqa: BLE001
                _savepoint(cursor, "ROLLBACK TO SAVEPOINT blob_note")
                logger.debug("Blob bookkeeping failed for %s", digest[:12], exc_info=True)
            _savepoint(cursor, "RELEASE SAVEPOINT blob_note")


def _apply_membership(cursor, ctx: NetworkContext, plaintext: Mapping[str, Any]) -> None:
    record_data = _parse_json(plaintext.get("record")) if plaintext else None
    if not isinstance(record_data, dict):
        raise ApplyError("malformed membership record")
    members = dict(ctx.members)
    try:
        members = membership.apply_record(record_data, network_id=ctx.network_id, members=members,
                                          founder_device_id=ctx.founder_device_id,
                                          network_key=ctx.keyring.get(ctx.key_version))
    except membership.MembershipError as exc:
        raise ApplyError("membership: " + str(exc)) from exc
    kind = record_data.get("type")
    generation = int(record_data.get("generation", ctx.generation))
    conn = _CursorConn(cursor)
    if kind in (membership.TYPE_CERTIFICATE, membership.TYPE_RECOVERY):
        member = members[record_data["device_id"]]
        store.upsert_member(device_id=member.device_id, name=member.name, kind=member.kind,
                            signing_public=crypto.b64u_encode(member.signing_public),
                            encryption_public=crypto.b64u_encode(member.encryption_public),
                            generation=member.generation, status=member.status,
                            added_by=record_data.get("issued_by"),
                            legacy_instance_id=record_data.get("legacy_instance_id"), _conn=conn)
        legacy = record_data.get("legacy_instance_id")
        if legacy:
            ctx.legacy_instance_map[legacy] = member.device_id
            store.update_state(_conn=conn, legacy_instance_map=ctx.legacy_instance_map)
    elif kind == membership.TYPE_REVOCATION:
        member = members[record_data["device_id"]]
        last_incarnation = member.last_incarnation_accepted
        if last_incarnation is None:
            # An older revoker did not record the incarnation: honour only the
            # streams this worker already knew when it learned the revocation.
            last_incarnation = store.highest_incarnation(cursor, member.device_id)
            members[member.device_id] = member = membership.Member(
                device_id=member.device_id, signing_public=member.signing_public,
                encryption_public=member.encryption_public, name=member.name, kind=member.kind,
                generation=member.generation, status=member.status, last_seq_accepted=member.last_seq_accepted,
                last_incarnation_accepted=int(last_incarnation))
        store.upsert_member(device_id=member.device_id, name=member.name, kind=member.kind,
                            signing_public=crypto.b64u_encode(member.signing_public),
                            encryption_public=crypto.b64u_encode(member.encryption_public),
                            generation=member.generation, status=membership.STATUS_REVOKED,
                            last_seq_accepted=member.last_seq_accepted,
                            last_incarnation_accepted=int(last_incarnation), _conn=conn)
        # Nothing buffered from the removed device will ever apply.
        store.clear_pending_origin(cursor, member.device_id)
        # Certificates the removed device issued past the point its revoker
        # honours were applied here but rejected by the revoker: unwind them
        # so every member agrees on who is in the network.
        for op in store.membership_ops_after(cursor, member.device_id, int(last_incarnation),
                                             int(member.last_seq_accepted or 0)):
            parts = str(op.get("record_id") or "").split(":")
            if len(parts) != 3 or parts[0] != "cert":
                continue
            late = members.get(parts[1])
            if late is None or late.status != membership.STATUS_ACTIVE or late.device_id == ctx.device_id:
                continue
            row = store.get_member(late.device_id, _conn=conn)
            if not row or row.get("added_by") != member.device_id:
                continue
            members[late.device_id] = membership.Member(
                device_id=late.device_id, signing_public=late.signing_public,
                encryption_public=late.encryption_public, name=late.name, kind=late.kind,
                generation=generation, status=membership.STATUS_REVOKED, last_seq_accepted=0,
                last_incarnation_accepted=0)
            store.upsert_member(device_id=late.device_id, name=late.name, kind=late.kind,
                                signing_public=crypto.b64u_encode(late.signing_public),
                                encryption_public=crypto.b64u_encode(late.encryption_public),
                                generation=generation, status=membership.STATUS_REVOKED,
                                last_seq_accepted=0, last_incarnation_accepted=0, _conn=conn)
            store.clear_pending_origin(cursor, late.device_id)
            logger.warning("Device %s was admitted by %s after its revocation point; membership withdrawn",
                           late.device_id, member.device_id)
        if member.device_id == ctx.device_id:
            logger.error("This device was removed from network %s", ctx.network_id)
        # A recovery certificate under a predecessor key is no longer an
        # authority after any membership revocation.  Keep this in the same
        # transaction as the learned revocation.
        from app.network import recovery
        recovery.refresh_wrap_after_rotation(_conn=conn)
    elif kind == membership.TYPE_KEY:
        try:
            key = membership.unwrap_from_key_record(record_data, ctx.device_id, ctx.identity.encryption_private)
        except crypto.CryptoError as exc:
            raise ApplyError("key record does not open") from exc
        if key is not None:
            from app.network import keyring as keyring_store
            ctx.members = members
            keyring_store.install(ctx, record_data, key, conn)
    if generation > ctx.generation:
        ctx.generation = generation
        store.update_state(_conn=conn, generation=generation)
    ctx.members = members
    # The membership record itself is materialized by the generic path.


def _ensure_safe_write_key(ctx: NetworkContext) -> NetworkContext:
    """Reconcile concurrent revocations without choosing a key known to an exile."""
    from app.network import keyring as keyring_store
    me = ctx.member(ctx.device_id)
    if (ctx.bootstrap_state != BOOTSTRAP_READY or me is None
            or me.status != membership.STATUS_ACTIVE or ctx.key_version not in ctx.keyring):
        return ctx
    if keyring_store.safe(ctx, crypto.sha256_hex(ctx.network_key)):
        return ctx
    with get_db() as conn:
        cursor = conn.cursor()
        store.lock_state(cursor)
        current = load_context(conn)
        if keyring_store.select(current):
            keyring_store.persist_choice(current, dict(store.get_state(conn)["keyring"]), conn)
        else:
            version = max(current.key_candidates, default=current.key_version) + 1
            key = crypto.generate_network_key()
            record_data = membership.issue_key_record(
                network_id=current.network_id, issuer_device_id=current.device_id,
                issuer_signing_private=current.identity.signing_private,
                key_version=version, generation=current.generation, new_key=key,
                recipients={m.device_id: m.encryption_public for m in current.active_members()},
            )
            # Only the wraps travel under a predecessor key. Subsequent user
            # operations use the fresh key, which excludes ALL known revocations.
            record_membership(cursor, record_data, ctx=current)
            keyring_store.install(current, record_data, key, conn)
            from app.network import recovery
            recovery.refresh_wrap_after_rotation(_conn=conn)
    kick()
    return current


# Envelopes applied per transaction. Small on purpose: the chunk observes the
# Lamport clock on the network_state row, and a local write (``record``)
# needs that row lock too.
APPLY_CHUNK = 64
# Transcript events that append in bulk are checked and opened before the
# transaction (``_prepare_events``), so four times as many hold the state lock
# only about 1.4 times as long (25 ms, not 18) and a backlog about a third as
# long in all. Every chunk ends in one durable commit, which a long catch-up
# otherwise mostly waits for.
EVENT_APPLY_CHUNK = 4 * APPLY_CHUNK

# Set while a chunk applies: the highest clock seen, observed once at the end
# of the chunk instead of one network_state update per envelope.
_deferred_clock = threading.local()
#: Agent ids deleted somewhere in the batch being applied (see
#: :func:`_grant_deletion_widens_key`).
_batch_agent_deletions = threading.local()


def _sign_pending_membership(cursor, ctx: NetworkContext, coll: policy.Collection, record_id: str,
                             clock: int) -> None:
    """A sidebar click committed while the outbox was held (``local_pending``)
    must survive reconnect, whether the peer's version arrives as an op or in
    a state copy. Sign it after observing the incoming clock, before the
    incoming record can overwrite it. Never allocate while still held: the
    peer's version waits."""
    if coll.name != "session_active":
        return
    local = _read_row(cursor, coll, record_id)
    if local is not None and bool(local.get("local_pending")):
        # Batch application normally defers clock observation. Flush its
        # high-water mark before allocating a causally newer local op.
        observed = max(clock, (getattr(_deferred_clock, "box", None) or [0])[0])
        store.observe_clock(cursor, observed)
        if record(cursor, coll.name, record_id, local, ctx=ctx, force=True) is None:
            raise TransientApplyError("Local session membership is waiting for publishing")


def _observe_clock(cursor, clock: int) -> None:
    box = getattr(_deferred_clock, "box", None)
    if box is not None:
        box[0] = max(box[0], int(clock))
        return
    store.observe_clock(cursor, clock)


# An apply never destroys a local change this worker's scanner has not
# published yet (#1605) unless that change was signed first, through
# ``record()`` as the scanner signs it. Then ordinary last-writer-wins decides
# between the two and the loser is a conflict like any scanned edit's. Two
# steps enforce it in every apply path (live chunk, one-by-one, pending
# drain, state copy):
#
# 1. ``_sign_unscanned``, at the start of the apply transaction, under the
#    state lock and before the batch's clock is observed, signs such changes
#    of the records the batch touches (and of the shared children a parent's
#    deletion cascades into). It is the same transaction as the apply, so a
#    crash or rollback undoes both.
# 2. ``_check_local``, just before a winning peer version replaces the row,
#    reads it again FOR UPDATE. A change still unsigned (the outbox is held
#    and this is not a required state copy applied on a checked peer view,
#    ``signing_while_held``; the batch proves this worker was restored,
#    credential storage is locked, an app write landed after step 1) makes the op wait
#    (``TransientApplyError``, retried like a missing dependency); the retry's
#    step 1 signs it.
#
# Lock order: network_state, the provider slot lock or a deleted connector's
# journal lock where materialize takes them, the record's row, then its
# cascaded children. Domain writers that lock a shared row and then sign it in
# the same transaction take network_state first (``_delete_permission_rules``,
# ``rename_member``, ``publish_presence``). A losing provider credential merge
# goes through step 2 too: it changes the row as a winning op would.

# Shared children a parent's deletion removes through ON DELETE CASCADE:
# parent collection -> (child collection, foreign-key column). A test checks
# this list against the schema's foreign keys.
_CASCADE_CHILDREN: Dict[str, Tuple[Tuple[str, str], ...]] = {
    "agents": (("permission_rules", "profile_id"),),
    "api_users": (("api_user_credentials", "api_user_id"), ("api_user_profiles", "api_user_id"),
                  ("user_credential_policies", "api_user_id")),
    "notes": (("note_attachments", "note_id"),),
}
# Parents whose ids are reused (``_deleted_parent`` leaves their children
# waiting for the parent): a peer that deleted one can never store a child
# upsert signed against it, and would retry it ahead of the rest of the
# signer's stream. The apply signs no unscanned child of theirs; the winning
# deletion keeps it as this worker's conflict (``_check_local``), as it does
# for a cleared SET NULL reference.
_REUSED_ID_PARENTS = frozenset({"agents"})

# Shared rows a parent's deletion rewrites through ON DELETE SET NULL, same
# shape. The apply of the parent's tombstone clears the reference on every
# worker, so the child's sync record follows its row (``_follow_rewrites``). A
# test checks this list against the schema's foreign keys too.
_SET_NULL_CHILDREN: Dict[str, Tuple[Tuple[str, str], ...]] = {
    "agents": (("api_users", "profile_id"), ("templates", "profile_id")),
    "api_users": (("connectors", "api_user_id"),),
}
# child collection -> (foreign-key column, parent collection)
_CLEARED_REFERENCES: Dict[str, Tuple[Tuple[str, str], ...]] = {}
for _parent, _set_null in _SET_NULL_CHILDREN.items():
    for _child, _column in _set_null:
        _CLEARED_REFERENCES[_child] = _CLEARED_REFERENCES.get(_child, ()) + ((_column, _parent),)
# child collection -> (foreign-key column, parent collection), CASCADE and SET
# NULL alike: what ``_deleted_parent(waited=True)`` checks (#1720).
_PARENT_REFERENCES: Dict[str, Tuple[Tuple[str, str], ...]] = dict(_CLEARED_REFERENCES)
for _parent, _cascade in _CASCADE_CHILDREN.items():
    for _child, _column in _cascade:
        _PARENT_REFERENCES[_child] = _PARENT_REFERENCES.get(_child, ()) + ((_column, _parent),)

LOCAL_CHANGE_WAITS = "A local change is waiting to be signed"


def _scanned_here(ctx: Optional[NetworkContext], coll: policy.Collection, record_id: str) -> bool:
    """Whether this worker's scanner publishes this record (nothing, without a context)."""
    return (ctx is not None and ctx.bootstrap_state == BOOTSTRAP_READY and coll.name != "session_active"
            and coll.name in policy.SCANNED_COLLECTIONS
            and not (coll.name == "presence" and record_id != ctx.device_id))


def backfill_quorum_baselines() -> None:
    """Prove upgrade baselines before this boot changes presence/quorum."""
    with get_db() as conn:
        cursor = conn.cursor()
        store.lock_state(cursor)
        for coll in policy.COLLECTIONS.values():
            if not coll.map_secrets:
                continue
            cursor.execute("SELECT record_id, content_hash FROM sync_records WHERE collection=%s "
                           "AND deleted=FALSE AND quorum_free_hash IS NULL", (coll.name,))
            for known in cursor.fetchall():
                rid = known["record_id"]
                row = _read_row(cursor, coll, rid)
                if row is None:
                    continue
                try:
                    plain = serialize_row(coll, row, cursor=cursor)
                except ApplyError:
                    continue
                # If the old quorum or original contents are gone, do not
                # certify an unscanned edit as a previously signed version.
                if plain is not None and content_hash(coll, plain) == known["content_hash"]:
                    cursor.execute("UPDATE sync_records SET quorum_free_hash=%s WHERE collection=%s AND record_id=%s",
                                   (_without_quorum(coll, plain), coll.name, rid))


def _holds_signed_version(cursor, ctx: NetworkContext, coll: policy.Collection, record_id: str,
                          plaintext: Mapping[str, Any], existing: Mapping[str, Any]) -> bool:
    """Whether a nested-secret row still says what its sync record names, the
    quorum fingerprint aside.

    ``_nested_rekey`` is in these rows' hash so that the scanner republishes
    them when the quorum changes. A peer's presence op therefore changes the
    hash of a row nobody edited here, and signing that row during an apply
    would put this worker's old copy above the peer edit about to replace
    it. Save the quorum-independent baseline alongside the version, including
    when adopting a state copy that has no signed op. For records predating
    that baseline, try the process memo and then the retained op; if neither
    proves this is the signed row, preserve it rather than overwrite an edit.
    """
    from app.network.keyring import open_envelope
    current = _without_quorum(coll, plaintext)
    if existing.get("quorum_free_hash") == current or _QUORUM_FREE.get((coll.name, existing["content_hash"])) == current:
        return True
    for data in store.record_ops(cursor, coll.name, record_id, origin_device_id=existing["origin_device_id"],
                                 clock=int(existing["clock"])):
        try:
            env = Envelope.from_dict(data)
            if env.op != OP_UPSERT:
                continue
            signed = dict(open_envelope(ctx, env)[0])
            for column, parent in _CLEARED_REFERENCES.get(coll.name, ()):
                if plaintext.get(column) is None and isinstance(signed.get(column), str):
                    gone = store.get_record(cursor, parent, signed[column])
                    if gone is not None and bool(gone["deleted"]):
                        signed[column] = None
            if _without_quorum(coll, signed) == current:
                return True
        except (crypto.CryptoError, envelope_mod.EnvelopeError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return False


def _unsigned(cursor, ctx: NetworkContext, coll: policy.Collection, record_id: str,
              row: Optional[Mapping[str, Any]], existing: Optional[Mapping[str, Any]],
              incoming_hash: Optional[str] = None, *, deleting: bool = False) -> bool:
    """Whether the apply must have this row signed first: ``record()`` would
    sign something for it (the scanner's rule) that is a local change.

    A row that differs from its sync record, or a live record whose row is
    gone, unless the incoming version deletes the record (``deleting``): the
    row is gone either way, here usually through the cascade of its parent's
    tombstone earlier in the same stream.
    A row no scan can read for good (or not shared) is not a change,
    nor is one that already holds the incoming version (``incoming_hash``):
    replacing it loses nothing. Nor is a nested-secret row that differs from
    its record only by the quorum (``_holds_signed_version``): republishing
    for that stays the regular scanner's job.
    Raises ``TransientApplyError`` while credential storage is locked.
    """
    live = existing is not None and not bool(existing["deleted"])
    if row is None:
        return live and not deleting and _incoming_row_is_shared(coll, record_id, None)
    try:
        plaintext = serialize_row(coll, row, cursor=cursor)
    except TransientApplyError:
        if not encryption.is_encryption_ready():
            raise TransientApplyError("Credential storage is locked; a local change of " + coll.name
                                      + " waits for it") from None
        return False
    except ApplyError:
        return False
    if plaintext is None:
        return False
    current = _row_hash(coll, plaintext)
    if current == incoming_hash or (live and existing["content_hash"] == current):
        return False
    return not (live and "_nested_rekey" in plaintext
                and _holds_signed_version(cursor, ctx, coll, record_id, plaintext, existing))


def _children(cursor, ctx: NetworkContext, coll: policy.Collection, record_id: str, *,
              lock: bool) -> List[Tuple[policy.Collection, str, dict, Optional[str]]]:
    """The scanned shared children a deletion of the record removes (ON DELETE
    CASCADE) or rewrites (ON DELETE SET NULL), as (collection, record id, row,
    the column the deletion clears, None for a removed child)."""
    found = []
    for child_name, column in _CASCADE_CHILDREN.get(coll.name, ()):
        child = policy.collection(child_name)
        cursor.execute(f"SELECT * FROM {child.table} WHERE {column} = %s ORDER BY " + ", ".join(child.keys)
                       + (" FOR UPDATE" if lock else ""), (record_id,))
        for row in cursor.fetchall():
            row = dict(row)
            child_id = child.record_id(row)
            if _scanned_here(ctx, child, child_id):
                found.append((child, child_id, row, None))
    for child_name, column in _SET_NULL_CHILDREN.get(coll.name, ()):
        child = policy.collection(child_name)
        cursor.execute(f"SELECT * FROM {child.table} WHERE {column} = %s ORDER BY " + ", ".join(child.keys)
                       + (" FOR UPDATE" if lock else ""), (record_id,))
        for row in cursor.fetchall():
            row = dict(row)
            child_id = child.record_id(row)
            if _scanned_here(ctx, child, child_id):
                found.append((child, child_id, row, column))
    return found


def _cleared_child_unsigned(cursor, ctx: NetworkContext, child: policy.Collection, child_id: str,
                            row: Mapping[str, Any], column: str) -> Tuple[bool, bool]:
    """For a row whose reference the deletion of its parent clears (ON DELETE
    SET NULL): (whether the row holds an unsigned local change, whether the
    row as the deletion leaves it still differs from its sync record).

    Review S1: the deletion clears an unsigned assignment to the parent. The
    row is signed as the deletion leaves it (reference cleared), the content
    every peer derives once it applies the tombstone: a signed op naming the
    deleted parent could never be applied by a peer that already holds the
    tombstone (#1720). What the deletion destroys is kept as a conflict here
    (``_check_local``). A row that held its signed version is no local edit:
    its record follows the cleared reference (``_follow_rewrites``).
    """
    known = store.get_record(cursor, child.name, child_id)
    if not _unsigned(cursor, ctx, child, child_id, row, known):
        return False, False
    return True, _unsigned(cursor, ctx, child, child_id, {**row, column: None}, known)


def _rewrite_candidates(cursor, coll: policy.Collection, record_id: str, *,
                        deleting: bool) -> List[Tuple[policy.Collection, str, dict, str]]:
    """Before ``materialize``: the rows of other shared records the write may
    rewrite, as (collection, record id, row, the one column it rewrites).

    A deletion clears the references to the record (``_SET_NULL_CHILDREN``);
    a provider account or slot selection projects ``enabled`` onto the other
    accounts (``reconcile_model_provider_slots``). Plain reads, no locks: see
    ``_follow_rewrites``.
    """
    found: List[Tuple[policy.Collection, str, dict, str]] = []
    if deleting:
        for child_name, column in _SET_NULL_CHILDREN.get(coll.name, ()):
            child = policy.collection(child_name)
            cursor.execute(f"SELECT * FROM {child.table} WHERE {column} = %s", (record_id,))
            found += [(child, child.record_id(row), dict(row), column) for row in cursor.fetchall()]
    elif _provider_selection(coll, record_id):
        from app.db.model_provider_slots import model_provider_slot
        providers = policy.collection("model_providers")
        cursor.execute(f"SELECT * FROM {providers.table}")
        # Only a slotted account's flag is a projection; the caller holds the
        # slot lock every local selection takes (_check_local).
        found += [(providers, providers.record_id(row), dict(row), "enabled") for row in cursor.fetchall()
                  if model_provider_slot(row)
                  and (coll.name, record_id) != (providers.name, providers.record_id(row))]
    return found


def _follow_rewrites(cursor, candidates: Sequence[Tuple[policy.Collection, str, dict, str]]
                     ) -> List[Tuple[str, str]]:
    """After ``materialize``: move the sync record of each row the write
    itself rewrote to the row's new hash, at the version it already names.

    The same rule as for the applied record, whose stored hash is of the row
    as this worker holds it. Every worker that applies the op derives the
    same rewrite, so nothing is signed for it; left alone, the row would read
    as an unsigned local change and be signed above the peer's next version
    of it (#1605).

    Only when the row held exactly the recorded hash before and now differs
    from that in the rewritten column alone. A local write that committed in
    between changes something else or makes the comparison fail: the record
    stays, the row stays an unsigned local change and the scanner publishes
    it. One that waits for the row commits after this transaction and then
    differs from the moved record. So this needs, and takes, no lock beyond
    those the write took: plain reads of the row, and one ``sync_records`` row
    written under ``network_state``, which every apply holds. A nested-secret
    row whose hash is behind the quorum keeps its record too, for the
    scanner's republish; ``_holds_signed_version`` knows the cleared reference.

    Returns the (collection, record id) of each record it moved: a caller
    holding sync records read before this write must read those again.
    """
    moved_records: List[Tuple[str, str]] = []
    for target, target_id, before, column in candidates:
        after = _read_row(cursor, target, target_id)
        if after is None or after.get(column) == before.get(column):
            continue
        if target.name != "model_providers" and after.get(column) is not None:
            continue  # a local write pointed it elsewhere: not the cleared reference
        known = store.get_record(cursor, target.name, target_id)
        if known is None or bool(known["deleted"]):
            continue
        try:
            was = serialize_row(target, before, cursor=cursor)
            now = serialize_row(target, after, cursor=cursor)
        except ApplyError:
            continue  # unreadable here: the scanner decides once it can read it
        if was is None or now is None:
            continue
        if content_hash(target, was) != known["content_hash"]:
            # The quorum moved since the record was signed. If the row still
            # held that version apart from the quorum, the quorum-free
            # baseline follows the clear; the record's hash stays behind for
            # the scanner's republish (review S4).
            baseline = _baseline(target, was)
            if (baseline is not None
                    and baseline in (known.get("quorum_free_hash"), _QUORUM_FREE.get((target.name, known["content_hash"])))
                    and _without_quorum(target, {**was, column: now.get(column)}) == _without_quorum(target, now)):
                store.put_record(cursor, target.name, target_id, clock=int(known["clock"]),
                                 origin_device_id=known["origin_device_id"], content_hash=known["content_hash"],
                                 deleted=False, order_seq=known.get("order_seq"), quorum_free_hash=_baseline(target, now))
                moved_records.append((target.name, target_id))
            continue
        moved = _row_hash(target, now)
        if content_hash(target, {**was, column: now.get(column)}) != moved:
            continue
        store.put_record(cursor, target.name, target_id, clock=int(known["clock"]),
                         origin_device_id=known["origin_device_id"], content_hash=moved,
                         deleted=False, order_seq=known.get("order_seq"), quorum_free_hash=_baseline(target, now))
        moved_records.append((target.name, target_id))
    return moved_records


def _materialize_op(cursor, coll: policy.Collection, record_id: str,
                    record: Optional[Mapping[str, Any]], *,
                    cached: Optional[Dict[str, dict]] = None, **kwargs) -> Optional[dict[str, Any]]:
    """``materialize`` for a peer's version; the sync records of the other
    rows the write rewrites follow them (``_follow_rewrites``). ``cached``:
    the caller's sync records of ``coll`` by record id, read before this
    write; a moved one is read again (review S2)."""
    candidates = _rewrite_candidates(cursor, coll, record_id, deleting=record is None)
    row = materialize(cursor, coll, record_id, record, **kwargs)
    for name, moved_id in _follow_rewrites(cursor, candidates):
        if cached is not None and name == coll.name and moved_id in cached:
            cached[moved_id] = store.get_record(cursor, name, moved_id)
    return row


class _UnappliedProjection(Exception):
    """Discard this transaction: its anticipated FK clear never committed."""


class _BatchClears:
    def __init__(self, ignored=()):
        self.ignored = set(ignored)
        self.required = set()

    def verify(self, part):
        if not self.required:
            return
        missing = self.required - {(name, rid) for name, rid, op in part.touched if op == OP_DELETE}
        if missing:
            raise _UnappliedProjection(self.ignored | missing)

    def prepare(self, cursor, ctx, wanted):
        # Only when a direct child write precedes its own parent's deletion.
        # Earlier parent deletes are already handled inside their savepoint.
        # Record/conflict/row are private to this transaction until verify().
        prior = set()
        prior_collections = set()
        journal_locked = False
        for key, (deleting, _, _) in wanted.items():
            name, rid = key
            children = _SET_NULL_CHILDREN.get(name, ())
            if deleting and key not in self.ignored and any(c in prior_collections for c, _ in children):
                if not journal_locked:
                    # The rows locked below may be a connector the batch also
                    # deletes: its journal lock comes before its row (#1399).
                    _lock_deleted_connectors(cursor, ({"collection": n, "record_id": r, "deleted": d}
                                                      for (n, r), (d, _, _) in wanted.items()))
                    journal_locked = True
                parent = policy.collection(name)
                if _read_row(cursor, parent, rid, lock=True):
                    for child, cid, row, column in _children(cursor, ctx, parent, rid, lock=True):
                        if not column or (child.name, cid) not in prior:
                            continue
                        changed, survivor = _cleared_child_unsigned(cursor, ctx, child, cid, row, column)
                        if not changed:
                            continue
                        losing = serialize_row(child, row, cursor=cursor)
                        if survivor and record(cursor, child.name, cid, {**row, column: None}, ctx=ctx) is None:
                            raise TransientApplyError(LOCAL_CHANGE_WAITS + ": " + child.name)
                        known = store.get_record(cursor, child.name, cid)
                        store.add_conflict(cursor, collection=child.name, record_id=cid,
                                           losing_clock=int(known["clock"]), losing_device_id=ctx.device_id,
                                           losing_record=redact_secrets(losing), winning_clock=int(known["clock"]),
                                           winning_device_id=known["origin_device_id"])
                        cursor.execute(f"UPDATE {child.table} SET {column}=NULL WHERE id=%s", (cid,))
                        self.required.add(key)
            prior.add(key)
            prior_collections.add(name)


def _sign_unscanned(cursor, ctx: NetworkContext, items: Iterable[Any], *, locked: bool, clears=None) -> bool:
    """Step 1 (see above): sign the unscanned local changes ``items`` would replace.

    ``items`` are envelopes or snapshot items (collection, record_id, op or
    deleted). Unless ``locked`` says the caller holds the state lock, take it
    when any item is in a scanned collection; return whether it is held. A
    batch with nothing scanned (transcript events) costs no extra round trip.
    Nothing is signed while the batch carries proof that this worker was
    restored from a backup (``_own_ahead_proof``): the sequence numbers it
    would allocate are taken by its own retained ops.
    """
    wanted: Dict[Tuple[str, str], List[Any]] = {}
    for data in items:
        if not isinstance(data, Mapping):
            continue
        name, record_id = data.get("collection"), data.get("record_id")
        if not (isinstance(name, str) and isinstance(record_id, str) and name in policy.SCANNED_COLLECTIONS):
            continue
        deleting = data.get("op") == OP_DELETE or data.get("deleted") is True
        # A state copy's item is plaintext: a row already equal to it (the
        # record's only item here) is no change. An envelope's hash is of its
        # sealed bytes, not comparable.
        record_data = None if deleting else data.get("record")
        incoming = None
        if isinstance(record_data, Mapping):
            try:  # as the apply sees it (see apply_snapshot_items)
                projected = _project_legacy_agent(policy.collection(name), record_id, record_data)
                incoming = None if projected is None else content_hash(policy.collection(name), projected)
            except (ValueError, KeyError, TypeError, ApplyError):
                incoming = None
        # [some item deletes it, the one item's hash, every item deletes it]
        if (name, record_id) in wanted:
            previous = wanted[(name, record_id)]
            wanted[(name, record_id)] = [previous[0] or deleting, None, previous[2] and deleting]
        else:
            wanted[(name, record_id)] = [deleting, incoming, deleting]
    if not wanted or ctx is None or ctx.bootstrap_state != BOOTSTRAP_READY:
        return locked
    if not locked:
        store.lock_state(cursor)
    if getattr(_own_ahead_batch, "found", False):
        return True
    if clears is not None:
        clears.prepare(cursor, ctx, wanted)
    # Preserve arrival order: a later direct child edit must not sign a row
    # whose reference an earlier tombstone may clear. The winning delete
    # preserves the child under lock; a duplicate/loser projects nothing.
    deferred = set()
    for (name, record_id), (deleting, incoming, only_deleted) in wanted.items():
        coll = policy.collection(name)
        try:
            targets = [(coll, record_id, _read_row(cursor, coll, record_id), incoming, only_deleted, None)]
            if deleting:
                targets += [(child, child_id, row, None, False, cleared)
                            for child, child_id, row, cleared in _children(cursor, ctx, coll, record_id, lock=False)]
        except (ValueError, KeyError, TypeError, ApplyError):
            continue  # malformed: the apply refuses it
        for target, target_id, row, target_hash, target_deleted, cleared in targets:
            if not _scanned_here(ctx, target, target_id):
                continue
            try:
                if cleared is not None or (target is not coll and name in _REUSED_ID_PARENTS):
                    deferred.add((target.name, target_id))
                    continue
                if (target.name, target_id) in deferred:
                    continue
                if _unsigned(cursor, ctx, target, target_id, row,
                               store.get_record(cursor, target.name, target_id), target_hash,
                               deleting=target_deleted):
                    record(cursor, target.name, target_id, row, ctx=ctx)
            except ApplyError:
                continue  # step 2 makes the op wait
    return True


def _check_local(cursor, ctx: NetworkContext, coll: policy.Collection, record_id: str,
                 existing: Optional[Mapping[str, Any]], *, deleting: bool,
                 incoming: Optional[Mapping[str, Any]] = None,
                 winner: Tuple[int, str] = (0, "")) -> Optional[bool]:
    """Step 2 (see above): lock the row a winning peer version replaces; wait
    while it holds an unsigned change.

    Returns whether the row existed (None: not a scanned record). The
    caller's write must not replace a row that appeared since (``materialize``
    ``if_absent``); a deletion skips a row that was absent.
    """
    if not _scanned_here(ctx, coll, record_id):
        return None
    if _provider_selection(coll, record_id):
        from app.db.model_provider_slots import lock_model_provider_slots
        lock_model_provider_slots(cursor)
    if coll.name == "connectors" and deleting:
        # A connector's deletion takes its journal lock before the row (#1399);
        # batch callers already hold it (_lock_deleted_connectors).
        from app.db.watches import lock_connector
        lock_connector(cursor, record_id)
    row = _read_row(cursor, coll, record_id, lock=True)
    targets = [(coll, record_id, row, existing,
                content_hash(coll, incoming) if incoming is not None and not deleting else None, deleting)]
    cleared_children = []
    if deleting and row is not None:
        for child, child_id, child_row, cleared in _children(cursor, ctx, coll, record_id, lock=True):
            if cleared is None:
                targets.append((child, child_id, child_row, store.get_record(cursor, child.name, child_id),
                                None, False))
            else:
                cleared_children.append((child, child_id, child_row, cleared))
    lost = []
    for target, target_id, target_row, known, target_hash, target_deleted in targets:
        if _unsigned(cursor, ctx, target, target_id, target_row, known, target_hash, deleting=target_deleted):
            if target is coll or coll.name not in _REUSED_ID_PARENTS:
                raise TransientApplyError(LOCAL_CHANGE_WAITS + ": " + target.name)
            lost.append((target, target_id, target_row, known))
    for child, child_id, child_row, known in lost:
        # This deletion won and its cascade removes the unsigned child: keep
        # it here, unsigned (see ``_REUSED_ID_PARENTS``).
        try:
            losing = serialize_row(child, child_row, cursor=cursor)
        except ApplyError:
            losing = None
        if losing is not None:
            store.add_conflict(cursor, collection=child.name, record_id=child_id,
                               losing_clock=int(known["clock"]) if known else 0, losing_device_id=ctx.device_id,
                               losing_record=redact_secrets(losing), winning_clock=winner[0],
                               winning_device_id=winner[1])
    kept = []
    for child, child_id, child_row, cleared in cleared_children:
        changed, unsigned_after = _cleared_child_unsigned(cursor, ctx, child, child_id, child_row, cleared)
        if unsigned_after:
            # This parent won. Commit the surviving edit and conflict in the
            # same savepoint as its cascade, never in speculative preflight.
            if (getattr(_own_ahead_batch, "found", False) or
                    record(cursor, child.name, child_id, {**child_row, cleared: None}, ctx=ctx) is None):
                raise TransientApplyError(LOCAL_CHANGE_WAITS + ": " + child.name)
        if changed:
            kept.append((child, child_id, child_row))
    for child, child_id, child_row in kept:
        # The deletion clears this worker's unsigned reference to the record:
        # keep the row as it was (the surviving changes are now signed).
        try:
            losing = serialize_row(child, child_row, cursor=cursor)
        except ApplyError:
            losing = None
        known = store.get_record(cursor, child.name, child_id)
        if losing is not None and known is not None:
            store.add_conflict(cursor, collection=child.name, record_id=child_id,
                               losing_clock=int(known["clock"]), losing_device_id=ctx.device_id,
                               losing_record=redact_secrets(losing), winning_clock=int(known["clock"]),
                               winning_device_id=known["origin_device_id"])
    return row is not None


def _keep_attachments_before_delete(cursor, ctx: NetworkContext, coll: policy.Collection, record_id: str,
                                    winner: Tuple[int, str]) -> None:
    """A peer's winning deletion is about to remove ``record_id`` (#1693).

    Attachment bytes are in no op, so an attachment row this deletion removes
    (the note's ``ON DELETE CASCADE``, or the attachment's own tombstone) may
    hold the only copy. Unless the deleter signed the version held here, keep
    its bytes while a conflict names them (``blobs.keep_attachment_bytes``)
    and list the loss. Runs whatever the scanner's state: a worker that
    rejoins applies its first snapshot before it scans, and holds no sync
    record for the rows it kept while away.
    """
    if coll.name == "notes":
        # Locking the note holds off a new attachment until this commits.
        if _read_row(cursor, coll, record_id, lock=True) is None:
            return
        cursor.execute("SELECT * FROM note_attachments WHERE note_id = %s ORDER BY id", (record_id,))
        rows = [dict(row) for row in cursor.fetchall()]
        attachments = policy.collection("note_attachments")
    elif coll.name == "note_attachments":
        row = _read_row(cursor, coll, record_id, lock=True)
        rows = [row] if row is not None else []
        attachments = coll
    else:
        return
    from app.network import blobs
    for row in rows:
        known = store.get_record(cursor, attachments.name, row["id"])
        signed = known is not None and not bool(known["deleted"])
        if signed and known["origin_device_id"] == winner[1]:
            continue  # the deleter had this version in front of it
        blobs.keep_attachment_bytes(row, ctx.network_id)
        if coll is attachments and signed:
            continue  # listed by the caller, as any local loser of a tombstone
        try:
            losing = serialize_row(attachments, row, cursor=cursor)
        except ApplyError:
            losing = None
        if losing is not None:
            store.add_conflict(cursor, collection=attachments.name, record_id=row["id"],
                               losing_clock=int(known["clock"]) if known else 0,
                               losing_device_id=known["origin_device_id"] if signed else ctx.device_id,
                               losing_record=redact_secrets(losing), winning_clock=winner[0],
                               winning_device_id=winner[1])


# Set by ``_apply_batch`` for the whole batch: it carries verified proof that
# this worker's history went backwards (see ``_own_ahead_proof``).
_own_ahead_batch = threading.local()


def _own_ahead_proof(items: Sequence[Any], ctx: NetworkContext) -> bool:
    """Whether ``items`` hold an op this device signed in its current
    incarnation past its outbox: the proof ``apply_envelope`` turns into
    ``own_ahead`` (restore from backup, #1570). Checked for the whole batch
    before any of it applies, wherever the proof sits in it.
    """
    own = [data for data in items if isinstance(data, Mapping)
           and data.get("origin_device_id") == ctx.device_id
           and data.get("origin_incarnation") == ctx.identity.incarnation]
    if not own:
        return False
    with get_db() as conn:
        held = store.own_watermark(conn.cursor(), ctx.device_id, ctx.identity.incarnation)
    for data in own:
        try:
            env = Envelope.from_dict(data)
        except envelope_mod.EnvelopeError:
            continue
        if (env.network_id == ctx.network_id and env.origin_seq > held
                and env.verify_signature(ctx.identity.signing_public)):
            return True
    return False


def _count_outcome(result: ApplyResult, outcome: str) -> None:
    if outcome == "applied":
        result.applied += 1
    elif outcome == "duplicate":
        result.duplicate += 1
    elif outcome == "pending":
        result.pending += 1
    elif outcome == "lost":
        result.lost += 1
    elif outcome == "rejected":
        result.rejected += 1


def _merge_result(into: ApplyResult, part: ApplyResult) -> None:
    into.applied += part.applied
    into.duplicate += part.duplicate
    into.pending += part.pending
    into.rejected += part.rejected
    into.retry += part.retry
    into.lost += part.lost
    into.own_ahead = max(into.own_ahead, part.own_ahead)
    into.own_ahead_clock = max(into.own_ahead_clock, part.own_ahead_clock)
    into.reasons.extend(part.reasons)
    into.blocked.extend(part.blocked[:max(0, 20 - len(into.blocked))])
    into.touched.extend(part.touched)
    into._pending_drains.update(part._pending_drains)


def _append_pending(cursor, chunk: Sequence[Mapping[str, Any]], ctx: NetworkContext) -> Optional[ApplyResult]:
    """Use the existing validated append path, or retry under per-op savepoints."""
    part = ApplyResult()
    _savepoint(cursor, "SAVEPOINT pending_append")
    try:
        appended = _apply_event_append(cursor, chunk, ctx, part, _from_pending=True)
    except Exception as exc:  # noqa: BLE001 - a failed batch must not poison good predecessors
        logger.debug("Buffered bulk append failed; falling back to per-op apply", exc_info=True)
        if not type(cursor).__module__.startswith("psycopg2"):
            # The shim has no savepoints: roll back the whole attempt first.
            raise _ChunkAbandoned() from exc
        _savepoint(cursor, "ROLLBACK TO SAVEPOINT pending_append")
        _savepoint(cursor, "RELEASE SAVEPOINT pending_append")
        return None
    _savepoint(cursor, "RELEASE SAVEPOINT pending_append")
    return part if appended else None


PENDING_RETRY_BASE = 30.0
PENDING_RETRY_MAX = 600.0
PENDING_DEPENDENCY_RETRY_MAX = 60.0


def _pending_failed(ctx: NetworkContext, origin: str, incarnation: int, seq: int, error: Exception) -> None:
    """One retry schedule and at most one unexpected traceback per retry step."""
    now = time.monotonic()
    with _lock:
        old = ctx._pending_retries.get((origin, incarnation))
        if old is not None and old.seq == seq and now < old.until:
            return
        # These dependencies can recover without a membership/key change.
        short_retry = isinstance(error, TransientApplyError) and str(error).startswith(
            ("Referenced record has not arrived yet", "Credential storage is locked", LOCAL_CHANGE_WAITS))
        ceiling = PENDING_DEPENDENCY_RETRY_MAX if short_retry else PENDING_RETRY_MAX
        delay = (min(ceiling, old.delay * 2)
                 if old is not None and old.seq == seq else PENDING_RETRY_BASE)
        ctx._pending_retries[(origin, incarnation)] = _PendingRetry(seq, delay, now + delay)
    if not isinstance(error, ApplyError):
        logger.warning("Applying buffered operations failed; retry backoff %.0fs", delay,
                       exc_info=(type(error), error, error.__traceback__))


def _apply_pending_chunk(origin: str, incarnation: int, ctx: NetworkContext,
                         result: ApplyResult, *, _try_append: bool = True, _ignored=()) -> bool:
    """Drain at most APPLY_CHUNK successors; return whether the state lock was taken.

    Re-read the committed frontier after locking: another inbound request may
    have drained this stream since the continuation was queued. The pending
    rows and watermark move atomically; a failed commit leaves both retryable.
    """
    part = ApplyResult()
    box = [0]
    _deferred_clock.box = box
    first_seq = next_seq = 0
    locked = False
    failure = None
    try:
        with one_wake(), get_db() as conn:
            cursor = conn.cursor()
            if not store.pending_ready(cursor, origin, incarnation):
                with _lock:
                    ctx._pending_retries.pop((origin, incarnation), None)
                return False
            store.lock_state(cursor)
            locked = True
            first_seq = next_seq = store.get_watermark(cursor, origin, incarnation) + 1
            window = store.pending_prefix(cursor, origin, incarnation, next_seq, limit=APPLY_CHUNK)
            clears = _BatchClears(_ignored)
            _sign_unscanned(cursor, ctx, window, locked=True, clears=clears)
            _lock_deleted_session_handoffs(cursor, window)
            _lock_deleted_connectors(cursor, window)
            _lock_mirror_event_counters(cursor, (data.get("record_id") for data in window
                                                if isinstance(data, Mapping)
                                                and data.get("collection") == "session_events"))
            # Keep event and metadata runs inside the same bounded lock hold.
            # The shim's rollback fallback still reserves the whole window's
            # counters before applying envelopes individually.
            if not _try_append:
                window = []
            runs = (groupby(window, key=lambda data: isinstance(data, Mapping)
                            and data.get("collection") == "session_events"
                            and data.get("op") == OP_UPSERT) if window else [(False, ())])
            for events, run in runs:
                pending = list(run)
                appended = _append_pending(cursor, pending, ctx) if events else None
                if appended is not None:
                    _merge_result(part, appended)
                    store.delete_pending_prefix(cursor, origin, incarnation, next_seq, len(pending))
                    box[0] = max(box[0], max(int(data["clock"]) for data in pending))
                    next_seq += len(pending)
                    continue
                for _ in range(len(pending) or APPLY_CHUNK):
                    buffered = store.pop_pending(cursor, origin, incarnation, next_seq)
                    if buffered is None:
                        break
                    _savepoint(cursor, "SAVEPOINT pending_envelope")
                    try:
                        outcome = apply_envelope(cursor, buffered, ctx=ctx, result=part)
                    except Exception as exc:  # noqa: BLE001 - isolate a bad buffered op
                        _savepoint(cursor, "ROLLBACK TO SAVEPOINT pending_envelope")
                        _savepoint(cursor, "RELEASE SAVEPOINT pending_envelope")
                        if not isinstance(exc, ApplyError) or isinstance(exc, TransientApplyError):
                            failure = exc
                            store.stash_pending(cursor, buffered)
                            reason = str(exc) if isinstance(exc, TransientApplyError) else "buffered apply failed"
                            part.retry_operation(buffered, reason)
                            break
                        part.rejected += 1
                        part.reasons.append(str(exc))
                        store.set_watermark(cursor, origin, incarnation, next_seq)
                    else:
                        _savepoint(cursor, "RELEASE SAVEPOINT pending_envelope")
                        _count_outcome(part, outcome)
                    part._pending_drains.discard((origin, incarnation))
                    next_seq += 1
                if failure is not None:
                    break
            if failure is None and next_seq - first_seq == APPLY_CHUNK:
                part._pending_drains.add((origin, incarnation))
            clears.verify(part)
            if box[0]:
                store.observe_clock(cursor, box[0])
    except _UnappliedProjection as missing:
        return _apply_pending_chunk(origin, incarnation, ctx, result, _try_append=_try_append, _ignored=missing.args[0])
    except _ChunkAbandoned:
        _apply_pending_chunk(origin, incarnation, ctx, result, _try_append=False)
        return locked
    except Exception as exc:  # noqa: BLE001 - peer can resend from the committed frontier
        _pending_failed(ctx, origin, incarnation, first_seq, exc)
        result.retry_operation({"origin_device_id": origin,
                                "origin_incarnation": incarnation,
                                "origin_seq": first_seq}, "buffered apply failed")
        return locked
    finally:
        _deferred_clock.box = None
    if failure is not None:
        _pending_failed(ctx, origin, incarnation, next_seq, failure)
    else:
        with _lock:
            ctx._pending_retries.pop((origin, incarnation), None)
    _merge_result(result, part)
    return locked


class _ChunkAbandoned(Exception):
    """Roll back a batch attempt before retrying through the general per-op path."""


def _apply_one(data: Mapping[str, Any], ctx: NetworkContext, result: ApplyResult) -> None:
    """One envelope in its own transaction (the fallback for a chunk that failed)."""
    try:
        with get_db() as conn:
            cursor = conn.cursor()
            # Like _apply_chunk's clock observation, serialize BEFORE reading
            # the frontier. Otherwise a slow single-op apply can replay an old
            # owner-ordered row after a concurrent batch has advanced it.
            store.lock_state(cursor)
            _sign_unscanned(cursor, ctx, [data], locked=True)  # #1605
            outcome = apply_envelope(cursor, data, ctx=ctx, result=result)
    except TransientApplyError as exc:
        result.retry_operation(data, str(exc))
        return
    except ApplyError as exc:
        result.rejected += 1
        result.reasons.append(str(exc))
        return
    except Exception as exc:  # noqa: BLE001 - keep the loop alive; log once per op
        logger.warning("Applying an operation failed: %s", exc, exc_info=True)
        result.retry_operation(data, "apply failed")
        return
    _count_outcome(result, outcome)


@dataclass(frozen=True)
class _WireStream:
    origin: str
    incarnation: int
    first_seq: int
    highest: int
    watermark: int
    pending: int


def _wire_stream(cursor, chunk: Sequence[Mapping[str, Any]], ctx: NetworkContext) -> Optional[_WireStream]:
    """Read the first stream once for the buffer and ordered-append fast paths.

    The caller already holds network_state. This is only a candidate: each fast
    path still validates every envelope before writing anything.
    """
    try:
        first = Envelope.from_dict(chunk[0])
    except (ValueError, TypeError, KeyError):
        return None
    member = ctx.member(first.origin_device_id)
    if (first.network_id != ctx.network_id or first.origin_device_id == ctx.device_id
            or member is None or member.status != membership.STATUS_ACTIVE):
        return None
    # These three nonlocking stream reads share the same state-locked snapshot.
    # Fetch them together to retain the existing per-chunk round-trip budget
    # while keeping the counter reservation's separate fresh existence check.
    cursor.execute(
        "SELECT COALESCE(MAX(incarnation), 0) AS highest, "
        "COALESCE(MAX(CASE WHEN incarnation = %s THEN last_seq END), 0) AS watermark, "
        "(SELECT COUNT(*) FROM sync_pending WHERE origin_device_id = %s AND incarnation = %s) AS pending "
        "FROM sync_watermarks WHERE origin_device_id = %s",
        (first.origin_incarnation, first.origin_device_id, first.origin_incarnation, first.origin_device_id),
    )
    stream = cursor.fetchone()
    return _WireStream(first.origin_device_id, first.origin_incarnation, first.origin_seq,
                       int(stream["highest"]), int(stream["watermark"]), int(stream["pending"]))


def _duplicate_prefix(chunk: Sequence[Mapping[str, Any]], ctx: NetworkContext,
                      stream: _WireStream) -> int:
    """Verify a contiguous remote run before skipping its committed prefix.

    The frontier was read while holding network_state, which serializes all
    apply/publication writers until this chunk commits. Never infer authenticity
    from a sequence number: every envelope still passes the ordinary shape,
    network, member, incarnation, key and signature gates. Unusual runs retain
    the per-envelope path, including its revocation/backup and pending evidence.
    """
    if (stream.first_seq > stream.watermark or stream.incarnation < stream.highest
            or stream.pending):
        return 0
    member = ctx.member(stream.origin)
    if (stream.origin == ctx.device_id or member is None
            or member.status != membership.STATUS_ACTIVE):
        return 0
    try:
        for index, data in enumerate(chunk):
            env = Envelope.from_dict(data)
            if (env.network_id != ctx.network_id or env.origin_device_id != stream.origin
                    or env.origin_incarnation != stream.incarnation
                    or env.origin_seq != stream.first_seq + index
                    or env.key_version not in ctx.keyring
                    or not env.verify_signature(member.signing_public)):
                return 0
    except (ValueError, TypeError, KeyError, crypto.CryptoError):
        return 0
    return min(len(chunk), stream.watermark - stream.first_seq + 1)


def _buffer_pending_chunk(cursor, chunk: Sequence[Mapping[str, Any]], ctx: NetworkContext,
                          result: ApplyResult, stream: _WireStream) -> bool:
    """Bulk-stash only a contiguous, fully validated run beyond a real gap.

    Revoked/unknown/own origins, mixed streams, malformed envelopes and chunks
    crossing the sequence/cap budgets retain the per-envelope path. In
    particular cap-boundary chunks must preserve partial acceptance and the
    existing duplicate-at-cap behavior. Payload validation still happens when
    the missing head arrives, exactly as for single-row buffering.
    """
    if (stream.first_seq <= stream.watermark + 1 or stream.incarnation < stream.highest
            or stream.pending + len(chunk) > PENDING_CAP_PER_STREAM):
        return False  # Ordered appends must not parse the entire chunk twice.
    member = ctx.member(stream.origin)
    if member is None or member.status != membership.STATUS_ACTIVE:
        return False
    try:
        envs = [Envelope.from_dict(data) for data in chunk]
        first_seq = envs[0].origin_seq
        if first_seq <= stream.watermark + 1 or envs[-1].origin_seq > stream.watermark + PENDING_WINDOW:
            return False
        for index, env in enumerate(envs):
            if (env.network_id != ctx.network_id or env.origin_device_id != stream.origin
                    or env.origin_incarnation != stream.incarnation or env.origin_seq != first_seq + index
                    or env.key_version not in ctx.keyring or not env.verify_signature(member.signing_public)):
                return False
    except (ValueError, TypeError, KeyError, crypto.CryptoError):
        return False
    store.stash_pending_batch(cursor, [env.to_dict() for env in envs])
    result.pending += len(envs)
    return True


def _is_event_upsert(data: Any) -> bool:
    return (isinstance(data, Mapping) and data.get("collection") == "session_events"
            and data.get("op") == OP_UPSERT)


class _PreparedEvent(NamedTuple):
    """An event envelope checked and opened before the state lock was taken."""

    env: Envelope
    signer: bytes  # the key its signature verified under
    row: Any
    digest: str


# Ed25519 verification runs outside the interpreter lock, so a few threads
# really check a batch side by side. Threads start on first use.
_VERIFY_THREADS = min(4, os.cpu_count() or 1)
_VERIFY_SLICE = 32
_verify_pool = ThreadPoolExecutor(max_workers=_VERIFY_THREADS, thread_name_prefix="sync-verify")


def _signatures_valid(envs: Sequence[Envelope], signer: bytes) -> bool:
    def valid(part: Sequence[Envelope]) -> bool:
        return all(env.verify_signature(signer) for env in part)

    if len(envs) <= _VERIFY_SLICE or _VERIFY_THREADS == 1:
        return valid(envs)
    return all(_verify_pool.map(valid, [envs[start:start + _VERIFY_SLICE]
                                        for start in range(0, len(envs), _VERIFY_SLICE)]))


def _prepare_events(chunk: Sequence[Mapping[str, Any]], ctx: NetworkContext) -> Optional[List[_PreparedEvent]]:
    """Do the work of ``_apply_event_append`` that needs no database, unlocked.

    Only what cannot change is settled here: the signature under one key, the
    opened row and its hash. Whether that key, stream and sequence are still
    acceptable is decided under the lock. None (anything unusual) leaves the
    whole chunk to the ordinary checks there. A chat's other records
    (``_apply_chat_run``) are opened too, without a hash: only a superseded
    one is taken from here.
    """
    from app.network.keyring import open_envelope
    coll = policy.collection("session_events")
    try:
        envs = [Envelope.from_dict(data) for data in chunk]
        member = ctx.member(envs[0].origin_device_id)
        if member is None or any(env.origin_device_id != envs[0].origin_device_id
                                 or env.key_version not in ctx.keyring for env in envs):
            return None
        signer = member.signing_public
        if not _signatures_valid(envs, signer):
            return None
        prepared = []
        for env in envs:
            row, _key = open_envelope(ctx, env)
            if env.collection != coll.name:
                if not isinstance(row, dict):
                    return None
                prepared.append(_PreparedEvent(env, signer, row, ""))
                continue
            if not isinstance(row, dict) or set(row) != set(coll.fields):
                return None
            prepared.append(_PreparedEvent(env, signer, row, content_hash(coll, row)))
        return prepared
    except (ValueError, TypeError, KeyError, crypto.CryptoError):
        return None


def _apply_event_append(cursor, chunk: Sequence[Mapping[str, Any]], ctx: NetworkContext,
                        result: ApplyResult, *, _from_pending: bool = False,
                        _stream: Optional[_WireStream] = None,
                        _prepared: Optional[Sequence[_PreparedEvent]] = None,
                        _superseded: Set[int] = frozenset(),
                        _mirrored: Optional[Dict[str, Mapping[str, Any]]] = None) -> bool:
    """Batch only fresh, contiguous events from a known remote session owner.

    Rewrites, holes, revocations, conflicts and malformed input use the normal
    savepoint path. No SQL write happens until the whole chunk is checked.
    The surrounding chunk transaction rolls back a failed bulk insert before
    retrying envelopes individually. Only the locked pending-drain path may
    bypass the wire path's pending guard, after selecting a contiguous prefix.
    ``_superseded`` (positions in ``chunk``, only with ``_prepared``) are the
    versions ``_apply_chat_run`` replaces later in this transaction: they are
    kept for forwarding and take their place in the stream, nothing more.
    ``_mirrored`` collects each chat's newest row for a caller that follows up
    on it (``catalog.after_event_mirrored``) once for several of these.
    """
    if any(data.get("collection") != "session_events" or data.get("op") != OP_UPSERT
           for index, data in enumerate(chunk) if index not in _superseded):
        return False
    from app.network.keyring import open_envelope
    from app.network import catalog
    coll = policy.collection("session_events")
    try:
        envs = [item.env for item in _prepared] if _prepared else [Envelope.from_dict(data) for data in chunk]
        first = envs[0]
        origin, incarnation = first.origin_device_id, first.origin_incarnation
        member = ctx.member(origin)
        if origin == ctx.device_id or member is None or member.status != membership.STATUS_ACTIVE:
            return False
        if _stream is None:
            highest = store.highest_incarnation(cursor, origin)
            watermark = store.get_watermark(cursor, origin, incarnation)
            pending = 0 if _from_pending else store.count_pending(cursor, origin, incarnation)
        else:
            if (_stream.origin, _stream.incarnation) != (origin, incarnation):
                return False
            highest, watermark, pending = _stream.highest, _stream.watermark, _stream.pending
        if incarnation < highest or (not _from_pending and pending):
            return False
        rows, digests, skipped = [], [], []
        for index, env in enumerate(envs):
            if (env.network_id != ctx.network_id or env.origin_device_id != origin
                    or env.origin_incarnation != incarnation or env.origin_seq != watermark + index + 1
                    or env.key_version not in ctx.keyring):
                return False
            if index in _superseded:
                if not _prepared or _prepared[index].signer != member.signing_public:
                    return False
                skipped.append(env)
                continue
            if _prepared and _prepared[index].signer == member.signing_public:
                row, digest = _prepared[index].row, _prepared[index].digest
            else:
                if not env.verify_signature(member.signing_public):
                    return False
                row, _key = open_envelope(ctx, env)
                digest = None
            if (not isinstance(row, dict) or set(row) != set(coll.fields)
                    or type(row.get("seq")) is not int or row["seq"] < 1
                    or coll.record_id(row) != env.record_id or not _incoming_row_is_shared(coll, env.record_id, row)):
                return False
            rows.append(row)
            digests.append(digest or content_hash(coll, row))
    except (ValueError, TypeError, KeyError, crypto.CryptoError):
        return False
    last_seq = envs[-1].origin_seq
    if skipped:
        envs = [env for index, env in enumerate(envs) if index not in _superseded]
    ids = [env.record_id for env in envs]
    if len(set(ids)) != len(ids) or store.records_for_ids(cursor, coll.name, ids, hashes=False):
        return False
    if not rows:  # nothing but superseded versions
        store.insert_event_batch(cursor, coll, [], [], [], _forwarded(skipped))
        store.set_watermark(cursor, origin, incarnation, last_seq)
        if incarnation > highest and highest:
            store.clear_pending_stream(cursor, origin, highest)
        result.applied += len(skipped)
        result.touched.extend((env.collection, env.record_id, env.op) for env in skipped)
        return True
    sessions = sorted({row["session_id"] for row in rows})
    owners = _session_owners(cursor, sessions)
    if any(owners.get(sid) != origin for sid in sessions):
        return False
    # ``owners`` read these sessions in this transaction: one missing at
    # reservation was deleted in between, not "not arrived yet" (#1222).
    # Reserved before the rows are read: compaction rewrites a run under these
    # counters, so a fragment judged not to need fitting cannot land beneath a
    # run merged after that judgement.
    deleted = _lock_mirror_event_counters(cursor, ids, existed=owners)
    # A journal row without a sync record is a local/legacy write, not a fresh append.
    # One seq list per chat, not one OR branch (an index probe each) per row.
    seqs = {sid: [row["seq"] for row in rows if row["session_id"] == sid] for sid in sessions}
    clauses = " OR ".join("(session_id = %s AND seq IN (" + ", ".join(["%s"] * len(held)) + "))"
                          for held in seqs.values())
    cursor.execute(f"SELECT 1 FROM session_events WHERE {clauses} LIMIT 1",
                   tuple(value for sid, held in seqs.items() for value in (sid, *held)))
    if cursor.fetchone() is not None:
        return False
    for sid, held in seqs.items():
        # Nor is one in a block, where neither key of the table can refuse it.
        if (session_event_store.in_blocks(cursor, sid, held)
                or session_event_store.packed_ids(cursor, sid, [str(row["id"]) for row in rows
                                                                if row["session_id"] == sid])):
            return False
    from app.db.session_events import delta_rows_need_fitting
    if delta_rows_need_fitting(cursor, rows):
        return False  # a merged run is involved: the per-op path applies its rule (#1278)
    if deleted:
        # Chats deleted while we waited: consume their ops, store nothing.
        kept = [index for index, row in enumerate(rows) if row["session_id"] not in deleted]
        result.duplicate += len(envs) - len(kept)
        envs, rows, digests = ([values[index] for index in kept] for values in (envs, rows, digests))
        sessions = [sid for sid in sessions if sid not in deleted]
    if rows or skipped:
        store.insert_event_batch(cursor, coll, rows, [env.to_dict() for env in envs], digests,
                                 _forwarded(skipped))
    for sid in sessions:
        newest = max((row for row in rows if row["session_id"] == sid), key=lambda row: int(row["seq"]))
        if _mirrored is None:
            catalog.after_event_mirrored(cursor, newest)
        else:
            _mirrored[sid] = max(_mirrored.get(sid, newest), newest, key=lambda row: int(row["seq"]))
    store.set_watermark(cursor, origin, incarnation, last_seq)
    if incarnation > highest and highest:
        store.clear_pending_stream(cursor, origin, highest)
    if skipped:
        envs = sorted(envs + skipped, key=lambda env: env.origin_seq)
    result.applied += len(envs)
    result.touched.extend((env.collection, env.record_id, env.op) for env in envs)
    return True


def _forwarded(envs: Iterable[Envelope]) -> List[Tuple[dict, str]]:
    return [(env.to_dict(), _lane(policy.collection(env.collection))) for env in envs]


def _session_owners(cursor, session_ids: Sequence[str]) -> Dict[str, Optional[str]]:
    if not session_ids:
        return {}
    placeholders = ", ".join(["%s"] * len(session_ids))
    cursor.execute(f"SELECT id, owner_device_id FROM sessions WHERE id IN ({placeholders})", tuple(session_ids))
    return {row["id"]: row["owner_device_id"] for row in cursor.fetchall()}


# A chat's own records. Only its owner publishes them, so none can hold a
# local edit waiting to be signed, and none changes membership or keys. That
# is what lets them share one transaction (``_apply_chat_run``); any other
# record keeps to a transaction of its own kind (#2428).
_CHAT_COLLECTIONS = frozenset(("session_events", "sessions", "session_runtime", "session_tags",
                               "pending_interactions"))
# Of these, the ones whose newer version replaces the whole older one.
_REPLACED_COLLECTIONS = frozenset(("sessions", "session_runtime"))
# ... except what an older chat row leaves behind when the newer one is silent
# about it (``catalog.prepare_session_mirror``, ``_materialize_session_questions``).
_KEPT_SESSION_FIELDS = ("api_user_id", "google_data_at")
CHAT_RUN_CHUNK = 500


def _chat_stream(data: Any) -> Optional[Tuple[Any, Any]]:
    """The stream of a chat record's new version; None for everything else."""
    if (isinstance(data, Mapping) and data.get("op") == OP_UPSERT
            and isinstance(data.get("collection"), str) and data["collection"] in _CHAT_COLLECTIONS):
        return data.get("origin_device_id"), data.get("origin_incarnation")
    return None


def _chunk_chat_stream(chunk: Sequence[Any]) -> Optional[Tuple[Any, Any]]:
    """The one stream all of a chunk's chat records come from, or None."""
    stream = _chat_stream(chunk[0])
    return stream if all(_chat_stream(data) == stream for data in chunk) else None


def _chat_run_pieces(chunks: Iterable[List[Any]]) -> Iterator[List[List[Any]]]:
    """Consecutive whole chunks, up to CHAT_RUN_CHUNK records together."""
    piece: List[List[Any]] = []
    for chunk in chunks:
        if piece and sum(map(len, piece)) + len(chunk) > CHAT_RUN_CHUNK:
            yield piece
            piece = []
        piece.append(chunk)
    if piece:
        yield piece


def _superseded_versions(prepared: Sequence[_PreparedEvent]) -> Set[int]:
    """Positions whose record a later one in ``prepared`` replaces without a trace."""
    # A chat that moved to another worker and back: who may set its owner-only
    # columns depends on the owner before each version. Write every one.
    moved = {item.env.record_id for item in prepared if item.env.collection == "sessions"
             and item.row.get("owner_device_id") != item.env.origin_device_id}
    found, newer = set(), {}
    for index in range(len(prepared) - 1, -1, -1):
        env, row = prepared[index].env, prepared[index].row
        if env.collection not in _REPLACED_COLLECTIONS:
            continue
        after = newer.get((env.collection, env.record_id))
        newer[(env.collection, env.record_id)] = row
        # A column the newer version does not name keeps its value.
        if after is None or not set(row) <= set(after):
            continue
        if env.collection == "sessions" and not (
                env.record_id not in moved and row.get("id") == after.get("id") == env.record_id
                and all(not row.get(name) or row[name] == after.get(name) for name in _KEPT_SESSION_FIELDS)):
            continue
        found.add(index)
    return found


def _apply_chat_run(chunk: Sequence[Mapping[str, Any]], ctx: NetworkContext, result: ApplyResult) -> bool:
    """Apply consecutive chat records of one stream in one transaction.

    A chat that worked while this worker was away left short runs of events
    with a new version of its row after each. One transaction per run made a
    backlog cost thousands of commits, each waiting for the disk, and wrote
    the same row over and over. Here the events go in bulk, and only the last
    version of a row is written: nothing can read the ones before it. Every
    operation is still verified, kept for forwarding and counted in order.

    All or nothing. False means nothing was committed, and the caller applies
    the chunk the ordinary way, which knows every unusual case.
    """
    from app.db.session_locks import lock_multi_session_mutation
    from app.network import catalog
    prepared = _prepare_events(chunk, ctx)
    if prepared is None:
        return False
    first = prepared[0].env
    if any(item.env.origin_seq != first.origin_seq + index or item.env.network_id != ctx.network_id
           for index, item in enumerate(prepared)):
        return False
    superseded = _superseded_versions(prepared)
    if sum(index not in superseded and item.env.collection != "session_events"
           for index, item in enumerate(prepared)) > APPLY_CHUNK:
        return False  # too many rows to write under one state lock
    part = ApplyResult()
    _deferred_clock.box = [0]
    try:
        with one_wake(), get_db() as conn:
            cursor = conn.cursor()
            # Rows of several chats, some without events and so without a
            # reserved counter: gated against a delete of a whole chat family,
            # which takes both per chat (app/db/session_locks.py).
            lock_multi_session_mutation(cursor)
            # Takes the state lock before the rest, like every apply.
            store.observe_clock(cursor, max(item.env.clock for item in prepared))
            stream = _wire_stream(cursor, chunk, ctx)
            if stream is None:
                raise _ChunkAbandoned()
            start = _duplicate_prefix(chunk, ctx, stream)
            if start:
                part.duplicate += start
                part._pending_drains.add((stream.origin, stream.incarnation))
            if start < len(chunk) and (stream.pending or stream.incarnation < stream.highest
                                       or stream.first_seq + start != stream.watermark + 1):
                raise _ChunkAbandoned()
            # The counters of the whole run before any row (_lock_mirror_event_counters).
            if _lock_mirror_event_counters(cursor, (item.env.record_id for item in prepared[start:]
                                                    if item.env.collection == "session_events")):
                raise _ChunkAbandoned()
            _keep_first_versions(cursor, prepared, start, superseded, stream.origin)
            highest, one_by_one = stream.highest, 0
            mirrored: Dict[str, Mapping[str, Any]] = {}

            def follow_up() -> None:
                for row in mirrored.values():
                    catalog.after_event_mirrored(cursor, dict(row))
                mirrored.clear()

            def bulk(index: int) -> bool:
                return index in superseded or prepared[index].env.collection == "session_events"

            while start < len(chunk):
                end = start + 1
                while bulk(start) and end < len(chunk) and bulk(end):
                    end += 1
                seq = prepared[start].env.origin_seq
                appended = bulk(start) and _apply_event_append(
                    cursor, chunk[start:end], ctx, part, _prepared=prepared[start:end],
                    _stream=_WireStream(stream.origin, stream.incarnation, seq, highest, seq - 1, 0),
                    _superseded={index - start for index in superseded if start <= index < end},
                    _mirrored=mirrored)
                if not appended:
                    one_by_one += end - start
                    if one_by_one > APPLY_CHUNK or any(start <= index < end for index in superseded):
                        raise _ChunkAbandoned()
                    if bulk(start):
                        follow_up()  # an event on its own reads the chat's counter
                    for data in chunk[start:end]:
                        outcome = apply_envelope(cursor, data, ctx=ctx, result=part)
                        if outcome != "applied":
                            raise _ChunkAbandoned()
                        _count_outcome(part, outcome)
                start, highest = end, stream.incarnation
            follow_up()
    except _ChunkAbandoned:
        return False
    except Exception:  # noqa: BLE001 - nothing landed; the ordinary path classifies it
        logger.warning("Applying a run of %d chat records failed; applying it in parts", len(chunk), exc_info=True)
        return False
    finally:
        _deferred_clock.box = None
    _merge_result(result, part)
    return True


def _keep_first_versions(cursor, prepared: Sequence[_PreparedEvent], start: int, superseded: Set[int],
                         origin: str) -> None:
    """Take from ``superseded`` the first version of a record not held here as ``origin``'s.

    What follows may need it (a chat's events need the chat), and it settles
    whose record this is. Once it applied, the ones after it only replace it.
    """
    first: Dict[Tuple[str, str], int] = {}
    for index in sorted(superseded):
        if index >= start:
            first.setdefault((prepared[index].env.collection, prepared[index].env.record_id), index)
    owners = _session_owners(cursor, [rid for name, rid in first if name == "sessions"])
    for name in {name for name, _ in first}:
        ids = [rid for collection, rid in first if collection == name]
        held = store.records_for_ids(cursor, name, ids)
        for rid in ids:
            known = held.get(rid)
            if (known is None or bool(known["deleted"]) or known["origin_device_id"] != origin
                    or (name == "sessions" and owners.get(rid) != origin)):
                superseded.discard(first[(name, rid)])


def _apply_chunk(chunk: Sequence[Mapping[str, Any]], ctx: NetworkContext, result: ApplyResult, *, _ignored=()) -> bool:
    """Bulk-apply fresh appends or buffer gaps; otherwise use per-op savepoints.

    A refused envelope rolls back to its savepoint and the rest of the chunk
    goes on, as if each had its own transaction. Without savepoints (the
    SQLite test shim, see ``_savepoint``) any refusal abandons the chunk.
    Returns False when nothing was committed: the caller then applies the
    chunk in smaller pieces, or one envelope per transaction.
    """
    # Before the transaction: this holds no lock.
    prepared = _prepare_events(chunk, ctx) if all(map(_is_event_upsert, chunk)) else None
    part = ApplyResult()
    box = [0]
    _deferred_clock.box = box
    # Lock network_state first, as the scanner does. Observe peer clocks at
    # commit: direct and buffered delivery must both sign a pre-existing
    # local edit at its pre-observation clock.
    seen = 0
    for data in chunk:
        try:
            seen = max(seen, int(data.get("clock") or 0))
        except (TypeError, ValueError):
            continue
    try:
        with one_wake(), get_db() as conn:
            cursor = conn.cursor()
            savepoints = type(cursor).__module__.startswith("psycopg2")
            # Before the chunk's clock: see _sign_unscanned (#1605).
            clears = _BatchClears(_ignored)
            original_chunk = chunk
            locked = _sign_unscanned(cursor, ctx, chunk, locked=False, clears=clears)
            observed = 0
            if not locked:
                # Nothing of the chunk can be signed here (transcript events):
                # observing its clock now takes the state lock in one statement.
                if seen:
                    store.observe_clock(cursor, seen)
                    observed = seen
                else:
                    store.lock_state(cursor)
            bulk_pending = os.environ.get("AI_SHUFFLE_PERF_BULK_PENDING", "").strip().lower() not in (
                "0", "false", "off", "no")
            stream = _wire_stream(cursor, chunk, ctx) if bulk_pending else None
            skipped = _duplicate_prefix(chunk, ctx, stream) if stream is not None else 0
            if skipped:
                part.duplicate += skipped
                # Duplicates must still request the normal post-commit pending
                # readiness check, even when this locked snapshot has no buffer.
                part._pending_drains.add((stream.origin, stream.incarnation))
                chunk = chunk[skipped:]
                prepared = prepared and prepared[skipped:]
                stream = _WireStream(stream.origin, stream.incarnation,
                                     stream.first_seq + skipped, stream.highest,
                                     stream.watermark, stream.pending)
            appended = not chunk or (stream is not None and _buffer_pending_chunk(cursor, chunk, ctx, part, stream))
            if not appended:
                # Fast append reserves the whole chunk itself. Pure gap
                # buffering needs no C; only the per-op fallback reserves here.
                appended = _apply_event_append(cursor, chunk, ctx, part, _stream=stream, _prepared=prepared)
                if not appended:
                    if len(chunk) > APPLY_CHUNK:
                        # The per-op path holds the state lock much longer for
                        # each envelope: not this many in one transaction.
                        raise _ChunkAbandoned()
                    _lock_deleted_session_handoffs(cursor, chunk)
                    _lock_deleted_connectors(cursor, chunk)
                    _lock_mirror_event_counters(cursor, (data.get("record_id") for data in chunk
                                                        if isinstance(data, Mapping)
                                                        and data.get("collection") == "session_events"))
            for data in (() if appended else chunk):
                if savepoints:
                    _savepoint(cursor, "SAVEPOINT apply_envelope")
                try:
                    outcome = apply_envelope(cursor, data, ctx=ctx, result=part)
                except Exception as exc:  # noqa: BLE001 - classified below
                    if not savepoints:
                        raise _ChunkAbandoned() from exc
                    _savepoint(cursor, "ROLLBACK TO SAVEPOINT apply_envelope")
                    _savepoint(cursor, "RELEASE SAVEPOINT apply_envelope")
                    if isinstance(exc, TransientApplyError):
                        part.retry_operation(data, str(exc))
                    elif isinstance(exc, ApplyError):
                        part.rejected += 1
                        part.reasons.append(str(exc))
                    else:
                        logger.warning("Applying an operation failed: %s", exc, exc_info=True)
                        part.retry_operation(data, "apply failed")
                    continue
                if savepoints:
                    # A "rejected" outcome may have moved the watermark: keep it.
                    _savepoint(cursor, "RELEASE SAVEPOINT apply_envelope")
                _count_outcome(part, outcome)
            _deferred_clock.box = None
            clears.verify(part)
            if max(seen, box[0]) > observed:
                store.observe_clock(cursor, max(seen, box[0]))
    except _UnappliedProjection as missing:
        return _apply_chunk(original_chunk, ctx, result, _ignored=missing.args[0])
    except _ChunkAbandoned:
        return False
    except Exception:  # noqa: BLE001 - e.g. the commit failed; nothing of the chunk landed
        logger.debug("Applying a chunk of %d operations failed; applying them one by one",
                     len(chunk), exc_info=True)
        return False
    finally:
        _deferred_clock.box = None
    _merge_result(result, part)
    return True


_applying: Dict[str, int] = {}


def applying_batch() -> bool:
    ctx = cached_context()
    with _lock:
        return bool(ctx is not None and _applying.get(ctx.device_id))


INBOUND_PENDING_CHUNKS = 4
INBOUND_PENDING_SECONDS = 0.250


def apply_batch(envelopes: Iterable[Mapping[str, Any]], *,
                ctx: NetworkContext | None = None,
                _pending_streams: Sequence[Tuple[str, int]] = (),
                _pending_chunk_limit: int = INBOUND_PENDING_CHUNKS) -> ApplyResult:
    """Expose inbound catch-up work too, including pushes without a local peer link."""
    ctx = ctx or require_context()
    with _lock:
        _applying[ctx.device_id] = _applying.get(ctx.device_id, 0) + 1
    try:
        result = _apply_batch(envelopes, ctx=ctx, _pending_streams=_pending_streams,
                              _pending_chunk_limit=_pending_chunk_limit)
        if result._pending_more:
            _wake_pending()
        return result
    finally:
        with _lock:
            remaining = _applying[ctx.device_id] - 1
            if remaining:
                _applying[ctx.device_id] = remaining
            else:
                _applying.pop(ctx.device_id, None)


def resume_pending() -> ApplyResult:
    """One bounded background pass, including leftovers from a previous process.

    No peer replay is required. The indexed readiness probe takes no state
    lock; each selected stream is rechecked under its own chunk transaction.
    """
    ctx = cached_context()
    if ctx is None or ctx.bootstrap_state != BOOTSTRAP_READY:
        return ApplyResult()
    now = time.monotonic()
    with _lock:
        for stream, retry in list(ctx._pending_retries.items()):
            if now >= retry.until + PENDING_RETRY_MAX:
                ctx._pending_retries.pop(stream, None)
        retrying = dict(ctx._pending_retries)
    # Every skipped/deprioritized stream gets an extra probe slot. A fixed
    # overscan cap would merely move starvation to the stream after that cap.
    with get_db() as conn:
        # One sentinel beyond the four slots detects unattempted ready work.
        candidates = store.ready_pending_streams(conn.cursor(), limit=5 + len(retrying))
    with _lock:
        streams = [stream for stream in candidates
                   if stream not in ctx._pending_retries or now >= ctx._pending_retries[stream].until]
    streams.sort(key=lambda stream: stream in retrying)
    if not streams:
        return ApplyResult()  # Do not flash applying_batch() for skipped heads.
    result = apply_batch((), ctx=ctx, _pending_streams=streams[:4])
    result._pending_more |= len(streams) > 4
    return result


def _apply_run(run: Sequence[Mapping[str, Any]], ctx: NetworkContext, result: ApplyResult, *, size: int) -> None:
    """Apply ``run`` in chunks of ``size``; one that cannot commit goes again in smaller pieces."""
    for start in range(0, len(run), size):
        chunk = run[start:start + size]
        if len(chunk) > 1 and _apply_chunk(chunk, ctx, result):
            continue
        if len(chunk) > APPLY_CHUNK:
            _apply_run(chunk, ctx, result, size=APPLY_CHUNK)
            continue
        for data in chunk:
            _apply_one(data, ctx, result)


def _apply_batch(envelopes: Iterable[Mapping[str, Any]], *,
                 ctx: NetworkContext | None = None,
                 _pending_streams: Sequence[Tuple[str, int]] = (),
                 _pending_chunk_limit: int = INBOUND_PENDING_CHUNKS) -> ApplyResult:
    """Apply a batch in chunks of one kind (``_apply_run``), each in its own transaction.

    One bad op cannot poison the rest: each envelope applies under its own
    savepoint, and a chunk that cannot commit is applied again one
    transaction per envelope.
    """
    ctx = ctx or require_context()
    result = ApplyResult()
    items = list(envelopes)
    _batch_agent_deletions.ids = {
        data.get("record_id") for data in items
        if isinstance(data, Mapping) and data.get("collection") == "agents" and data.get("op") == OP_DELETE
    }
    _own_ahead_batch.found = _own_ahead_proof(items, ctx)
    try:
        # Which records share a chunk decides what clock an unsigned local edit
        # gets, so the cuts never depend on what a chat run takes: it takes
        # whole chunks, and one it cannot apply goes on as these same chunks.
        cut: List[List[Any]] = []
        for events, group in groupby(items, key=_is_event_upsert):
            run, size = list(group), EVENT_APPLY_CHUNK if events else APPLY_CHUNK
            cut += [run[start:start + size] for start in range(0, len(run), size)]
        for stream, group in groupby(cut, key=_chunk_chat_stream):
            for piece in _chat_run_pieces(group) if stream is not None else ([chunk] for chunk in group):
                # Events alone, or rows alone, are already applied in bulk.
                mixed = len({_is_event_upsert(chunk[0]) for chunk in piece}) == 2
                if mixed and _apply_chat_run([data for chunk in piece for data in chunk], ctx, result):
                    continue
                for chunk in piece:
                    _apply_run(chunk, ctx, result, size=len(chunk))
        chunks = 0
        # Budget only request-side continuation, not the incoming wire batch.
        # Finish any started transaction; never cancel it while holding the lock.
        drain_deadline = time.monotonic() + INBOUND_PENDING_SECONDS
        while (result._pending_drains and chunks < _pending_chunk_limit
               and time.monotonic() < drain_deadline):
            streams = sorted(result._pending_drains)
            result._pending_drains.clear()
            for index, (origin, incarnation) in enumerate(streams):
                if chunks >= _pending_chunk_limit or time.monotonic() >= drain_deadline:
                    result._pending_drains.update(streams[index:])
                    break
                if _apply_pending_chunk(origin, incarnation, ctx, result):
                    chunks += 1
        # One background chunk per selected stream preserves fairness. The
        # loop yields without a timed sleep while a continuation is ready.
        for origin, incarnation in _pending_streams:
            _apply_pending_chunk(origin, incarnation, ctx, result)
        # Durable pending rows are the continuation; do not hold HTTP requests
        # open for the whole offline backlog or retain an in-memory work queue.
        result._pending_more = bool(result._pending_drains)
        result._pending_drains.clear()
    finally:
        _batch_agent_deletions.ids = None
        _own_ahead_batch.found = False
    if result.own_ahead:
        restored_from_backup(result.own_ahead, ctx.identity.incarnation,
                             evidence_network_id=ctx.network_id, evidence_device_id=ctx.device_id,
                             evidence_clock=result.own_ahead_clock)
    if result.touched:
        touched = list(result.touched)
        if any(c in ("membership", "member_names") for c, _, _ in touched):
            ctx = load_context()
            _ensure_safe_write_key(ctx)
        _notify(touched)
    return result


def restored_from_backup(evidence_seq: int, evidence_incarnation: int, *,
                         evidence_network_id: str, evidence_device_id: str,
                         evidence_clock: int = 0) -> Optional[NetworkContext]:
    """Start a fresh stream: an op this device signed exists that it does not hold.

    Called with proof only (an envelope that verifies under our own signing
    key, at a sequence past our outbox), never on a peer's bare claim.

    The restore also put back an older Lamport clock, while peers keep the
    versions this device signed after the backup (they never send a device
    its own ops). ``evidence_clock`` is the highest clock among those proofs:
    the clock moves past it before anything is signed in the new stream, or
    this device's next write, a tombstone included, would lose to its own
    older version on every peer that holds it (#1506).
    """
    with _rollback_lock:
        ctx = load_context()
        if (ctx is None or ctx.network_id != evidence_network_id
                or ctx.device_id != evidence_device_id):
            return ctx
        if evidence_clock > 0:
            # Also when another link already moved the stream on: its proof
            # may have been an older op with a lower clock than this one.
            with get_db() as conn:
                store.observe_clock(conn.cursor(), int(evidence_clock))
        # Startup and background peer links can deliver the same proof. It
        # belongs to its signed stream, not a newer incarnation's outbox.
        if ctx.identity.incarnation != evidence_incarnation:
            return ctx
        with get_db() as conn:
            cursor = conn.cursor()
            held = store.own_watermark(cursor, ctx.device_id, evidence_incarnation)
        if evidence_seq <= held:
            return ctx
        logger.error("An operation this device signed (seq %d) is not in its outbox (last %d); this worker was "
                     "restored from a backup and moves to a new incarnation", evidence_seq, held)
        identity_mod.bump_incarnation()
        ctx = load_context()
    kick()
    return ctx


# ---------------------------------------------------------------------------
# Snapshots
# ---------------------------------------------------------------------------

SNAPSHOT_CHUNK = 500


def snapshot_manifest(*, ctx: Optional[NetworkContext] = None) -> dict:
    ctx = ctx or require_context()
    # Everything local must be in sync_records before a joiner copies it.
    scan_all(ctx=ctx)
    return {
        "network_id": ctx.network_id,
        "generation": ctx.generation,
        "key_version": ctx.key_version,
        "collections": [c.name for c in policy.ordered_collections()],
        "counts": store.count_records(),
        "watermarks": store.local_watermarks(),
        "device_id": ctx.device_id,
    }


def snapshot_chunk(collection: str, offset: int = 0, *, ctx: Optional[NetworkContext] = None,
                   limit: int = SNAPSHOT_CHUNK, _conn=None, recipient: Optional[str] = None) -> dict:
    """Legacy offset-addressed snapshot page, with the existing wire format."""
    chunk, _ = _snapshot_page(collection, offset, ctx=ctx, limit=limit, _conn=_conn, recipient=recipient)
    return chunk


def snapshot_page(collection: str, offset: int = 0, *, after_record_id: Optional[str] = None,
                  ctx: Optional[NetworkContext] = None, limit: int = SNAPSHOT_CHUNK, _conn=None,
                  encoding: Optional[str] = None, recipient: Optional[str] = None):
    """Seek through one repeatable-read export without rescanning earlier pages.

    The record cursor stays local; the signed/encrypted page still uses the
    numeric offset understood by older workers. ``encoding="zlib"``
    compresses the page body before it is encrypted (only for a recipient
    that asked for it: an older worker cannot open such a page).
    """
    return _snapshot_page(collection, offset, ctx=ctx, limit=limit, _conn=_conn,
                          keyset=True, after_record_id=after_record_id, encoding=encoding, recipient=recipient)


#: Largest page body accepted after decompression.
MAX_SNAPSHOT_BODY = 64 * 1024 * 1024
#: Largest page body a sender compresses into one page: half of what a
#: recipient accepts, so a page that compresses very well still opens there.
MAX_SEALED_BODY = MAX_SNAPSHOT_BODY // 2


class SnapshotBodyTooLarge(ValueError):
    """A page body is over ``MAX_SEALED_BODY`` before compression: send fewer items per page."""


def seal_snapshot_chunk(collection: str, offset: int, items: list, more: bool, *, ctx: NetworkContext,
                        encoding: Optional[str] = None) -> dict:
    """Encrypt and sign one page of snapshot items (the wire format of ``snapshot_page``)."""
    body = {"collection": collection, "offset": offset, "items": items, "more": more,
            "network_id": ctx.network_id, "device_id": ctx.device_id, "generation": ctx.generation}
    plaintext = envelope_mod.record_bytes(body)
    sealed = plaintext
    if encoding == "zlib":
        if len(plaintext) > MAX_SEALED_BODY:
            raise SnapshotBodyTooLarge("Snapshot page body is too large")
        # Compress before encrypting: ciphertext does not compress.
        sealed = zlib.compress(plaintext, 6)
    elif encoding is not None:
        raise ValueError("Unknown snapshot encoding")
    aad = crypto.canonical_json({"collection": collection, "offset": offset, "network_id": ctx.network_id})
    ciphertext = crypto.encrypt_payload(ctx.network_key, sealed, aad)
    signed = {"collection": collection, "offset": offset, "network_id": ctx.network_id,
              "key_version": ctx.key_version, "device_id": ctx.device_id, "ciphertext": ciphertext,
              "content_hash": crypto.sha256_hex(plaintext), "more": more, "count": len(items)}
    if encoding is not None:
        # Signed with the rest, so a page cannot be passed off as uncompressed.
        signed["encoding"] = encoding
    signed["signature"] = crypto.b64u_encode(crypto.sign(ctx.identity.signing_private, crypto.canonical_json(
        {k: v for k, v in signed.items() if k != "signature"})))
    return signed


def snapshot_item(cursor, coll: policy.Collection, version: Mapping[str, Any], *,
                  row: Optional[Mapping[str, Any]] = None, row_known: bool = False,
                  nested_rekey: Optional[bool] = None) -> dict:
    """One record as a snapshot carries it: its sync version and its row (None when deleted)."""
    item = {"record_id": version["record_id"], "clock": int(version["clock"]),
            "origin_device_id": version["origin_device_id"], "deleted": bool(version["deleted"]),
            "order_seq": version.get("order_seq"), "record": None}
    if not item["deleted"]:
        if not row_known:
            row = _read_row(cursor, coll, version["record_id"])
        item["record"] = serialize_row(coll, row, cursor=cursor, nested_rekey=nested_rekey) if row is not None else None
        if item["record"] is None:
            item["deleted"] = True
    return item


def _snapshot_page(collection, offset, *, ctx, limit, _conn, keyset=False, after_record_id=None, encoding=None,
                   recipient=None):
    """Build a page and return its private continuation cursor."""
    ctx = ctx or require_context()
    retired = collection in policy.RETIRED_COLLECTIONS
    coll = None if retired else policy.collection(collection)
    with nullcontext(_conn) if _conn is not None else get_db() as conn:
        cursor = conn.cursor()
        if retired:
            versions = []
        elif collection == "session_events":
            # Part of the versions may be in blocks. A legacy offset page counts
            # from the start.
            skip = 0 if keyset else offset
            versions = session_event_store.versions_after(
                cursor, after_record_id if keyset else None, skip + limit + 1)[skip:]
        else:
            where = "collection = %s"
            params = [collection]
            if collection == "system_settings" and policy.RETIRED_SHARED_SETTING_KEYS:
                # Exclude old versions (live or deleted) before paging. An
                # offset page must neither skip the next row nor invent a delete.
                placeholders = ", ".join(["%s"] * len(policy.RETIRED_SHARED_SETTING_KEYS))
                where += f" AND record_id NOT IN ({placeholders})"
                params.extend(policy.RETIRED_SHARED_SETTING_KEYS)
            if keyset and after_record_id is not None:
                where += " AND record_id > %s"
                params.append(after_record_id)
            sql = f"SELECT * FROM sync_records WHERE {where} ORDER BY record_id LIMIT %s"
            params.append(limit + 1)
            if not keyset:
                sql += " OFFSET %s"
                params.append(offset)
            cursor.execute(sql, tuple(params))
            versions = [dict(r) for r in cursor.fetchall()]
        more = len(versions) > limit
        versions = versions[:limit]
        nested_rekey = None
        if coll is not None and coll.map_secrets is not None:
            nested_rekey = nested_secret_sync.enabled(cursor) and (
                recipient is None or nested_secret_sync.enabled(cursor, recipient=recipient))
        if collection == "session_events":
            rows = session_event_store.rows_of(
                cursor, [version["record_id"] for version in versions if not version["deleted"]])
            items = [snapshot_item(cursor, coll, version, row=rows.get(version["record_id"]), row_known=True)
                     for version in versions]
        else:
            items = [snapshot_item(cursor, coll, version, nested_rekey=nested_rekey) for version in versions]
        if keyset:
            # A live record without a readable row here (lost without a
            # tombstone, or now local only) is not a deletion: nobody signed
            # one at that version, and a recipient would adopt it as though
            # its owner had (#1506). Leave the record out; its owner's ops
            # still carry it. The legacy offset pages keep one item per
            # record because their readers advance the offset by ``count``.
            items = [item for item, version in zip(items, versions)
                     if not item["deleted"] or bool(version["deleted"])]
    signed = seal_snapshot_chunk(collection, offset, items, more, ctx=ctx, encoding=encoding)
    return signed, versions[-1]["record_id"] if versions else after_record_id


def open_snapshot_chunk(chunk: Mapping[str, Any], *, ctx: NetworkContext) -> dict:
    try:
        sender = ctx.member(chunk["device_id"])
        if sender is None or sender.status != membership.STATUS_ACTIVE:
            raise ApplyError("snapshot sender is not an active member")
        unsigned = {k: v for k, v in chunk.items() if k != "signature"}
        if not crypto.verify(sender.signing_public, crypto.canonical_json(unsigned), crypto.b64u_decode(chunk["signature"])):
            raise ApplyError("snapshot signature is invalid")
        if chunk["network_id"] != ctx.network_id:
            raise ApplyError("snapshot belongs to another network")
        from app.network.keyring import open_payload
        aad = crypto.canonical_json({"collection": chunk["collection"], "offset": chunk["offset"], "network_id": ctx.network_id})
        plaintext = open_payload(ctx, int(chunk["key_version"]), chunk["ciphertext"], aad)
        encoding = chunk.get("encoding")
        if encoding == "zlib":
            inflate = zlib.decompressobj()
            plaintext = inflate.decompress(plaintext, MAX_SNAPSHOT_BODY)
            if inflate.unconsumed_tail or not inflate.eof:
                raise ApplyError("snapshot page is too large or truncated")
        elif encoding is not None:
            raise ApplyError("snapshot page uses an unknown encoding")
        if crypto.sha256_hex(plaintext) != chunk["content_hash"]:
            raise ApplyError("snapshot hash mismatch")
        return json.loads(plaintext.decode("utf-8"))
    except ApplyError:
        raise
    except (KeyError, TypeError, ValueError, zlib.error, crypto.CryptoError) as exc:
        raise ApplyError("malformed snapshot chunk") from exc


def apply_snapshot_chunk(chunk: Mapping[str, Any], *, ctx: NetworkContext | None = None,
                         _conn=None, validated_membership: bool = False,
                         body: Optional[Mapping[str, Any]] = None,
                         _touched: Optional[list] = None) -> int:
    """Apply a chunk: records newer than what we hold replace ours (LWW by clock).

    A page for a collection this build does not know (retired here, or added
    by a newer peer) is verified and skipped: it applies nothing. ``body`` is
    the chunk already opened by ``open_snapshot_chunk`` (it is not opened twice).
    """
    ctx = ctx or require_context()
    if body is None:
        body = open_snapshot_chunk(chunk, ctx=ctx)
    if body["collection"] not in policy.COLLECTIONS:
        return 0
    coll = policy.collection(body["collection"])
    with nullcontext(_conn) if _conn is not None else get_db() as conn:
        applied, touched = apply_snapshot_items(conn.cursor(), coll, body["items"], ctx=ctx,
                                                validated_membership=validated_membership,
                                                publisher=chunk["device_id"])
    if _touched is not None:
        _touched.extend(touched)
    if touched and _conn is None:
        if coll.name in ("membership", "member_names"):
            load_context()
        _notify(touched)
    return applied


# Rows per multi-row INSERT and ids per IN (...) lookup while applying a page.
SNAPSHOT_SQL_BATCH = 500


@session_event_store.refusals_are_block_errors()
def apply_snapshot_items(cursor, coll: policy.Collection, items: Sequence[Mapping[str, Any]], *,
                         ctx: NetworkContext, validated_membership: bool = False,
                         existed: Iterable[str] = (), publisher: Optional[str] = None,
                         ) -> Tuple[int, List[Tuple[str, str, str]]]:
    """Apply one page of opened snapshot items in the caller's transaction.

    ``publisher``: the device whose signature on the page was verified.

    The Lamport clock is observed once for the page, before any record lock
    (the order ``engine.record`` and ``_apply_chunk`` use), not once per item:
    millions of updates of the one ``network_state`` row inside a single
    transaction made a large first copy crawl. Transcript events this worker
    has never held are inserted in bulk; everything else goes through the
    per-record path (last writer wins, conflicts, hooks). ``existed`` names
    sessions whose rows the caller read in this transaction (#1222).

    A chat whose packed events cannot be opened or put back fails the page
    (``session_event_store.BLOCK_ERRORS``): the caller must not record what it
    carried as received.
    """
    items = list(items)
    touched: List[Tuple[str, str, str]] = []
    if not items:
        return 0, touched
    # Before the page's clock: see _sign_unscanned (#1605).
    _sign_unscanned(cursor, ctx, ({**item, "collection": coll.name} for item in items), locked=False)
    store.observe_clock(cursor, max(int(item["clock"]) for item in items))
    ids = [item["record_id"] for item in items]
    if coll.name == "sessions":
        _lock_deleted_session_handoffs(cursor, ({**item, "collection": coll.name} for item in items))
    if coll.name == "connectors":
        _lock_deleted_connectors(cursor, ({**item, "collection": coll.name} for item in items))
    if coll.name == "session_events":
        deleted = _lock_mirror_event_counters(cursor, ids, existed=existed)
        if deleted:
            # Chats deleted while we waited keep no snapshot events (#1222).
            items = [item for item in items if item["record_id"].split("|", 1)[0] not in deleted]
            ids = [item["record_id"] for item in items]
            if not items:
                return 0, touched
    # A page names each record once; anything else is read one by one. An
    # apply that moves another record of the page refreshes it (_materialize_op).
    known = _records_by_id(cursor, coll.name, ids) if len(set(ids)) == len(ids) else None
    applied = 0
    bulk: set = set()
    if coll.name == "session_events" and known is not None:
        bulk = _insert_fresh_events(cursor, coll, items, known, touched)
        applied += len(bulk)
    for index, item in enumerate(items):
        if index in bulk:
            continue
        if not _incoming_row_is_shared(coll, item["record_id"],
                                       None if item["deleted"] else item["record"]):
            continue
        if not item["deleted"]:
            projected = _project_legacy_agent(coll, item["record_id"], item["record"])
            if projected is None:
                continue
            item = {**item, "record": projected}
        if coll.name == "session_active":
            _sign_pending_membership(cursor, ctx, coll, item["record_id"], int(item["clock"]))
            if known is not None:  # the version just signed, if any
                known[item["record_id"]] = store.get_record(cursor, coll.name, item["record_id"])
        existing = known.get(item["record_id"]) if known is not None else store.get_record(
            cursor, coll.name, item["record_id"])
        conflict = None
        if existing is not None and existing["origin_device_id"] != item["origin_device_id"] and coll.name != "membership":
            comparison = envelope_mod.compare(int(item["clock"]), item["origin_device_id"],
                                              int(existing["clock"]), existing["origin_device_id"])
            incoming_hash = "" if item["deleted"] else content_hash(coll, item["record"])
            if incoming_hash != existing["content_hash"]:
                loser, winner = (existing, item) if comparison > 0 else (item, existing)
                if loser["deleted"]:
                    losing_record = {"_deleted": True}
                elif comparison > 0:
                    local_row = _read_row(cursor, coll, item["record_id"])
                    try:
                        losing_record = serialize_row(coll, local_row, cursor=cursor) if local_row else {}
                    except ApplyError:
                        losing_record = {}  # a repaired snapshot may replace an unreadable legacy mirror
                else:
                    losing_record = dict(item["record"] or {})
                losing_record = redact_secrets(losing_record)
                conflict = dict(collection=coll.name, record_id=item["record_id"],
                                losing_clock=int(loser["clock"]), losing_device_id=loser["origin_device_id"],
                                losing_record=losing_record, winning_clock=int(winner["clock"]),
                                winning_device_id=winner["origin_device_id"])
        if existing is not None and envelope_mod.compare(
                int(item["clock"]), item["origin_device_id"], int(existing["clock"]), existing["origin_device_id"]) <= 0:
            if conflict:
                store.add_conflict(cursor, **conflict)
            if not item["deleted"] and _merge_losing_provider_credentials(
                    cursor, ctx, coll, item["record_id"], item["record"], existing):
                touched.append((coll.name, item["record_id"], OP_UPSERT))
                applied += 1
            continue
        present = _check_local(cursor, ctx, coll, item["record_id"], existing, deleting=bool(item["deleted"]),
                               incoming=None if item["deleted"] else item["record"],
                               winner=(int(item["clock"]), item["origin_device_id"]))
        if coll.name == "membership" and not item["deleted"] and not validated_membership:
            record_data = _parse_json((item["record"] or {}).get("record"))
            if isinstance(record_data, dict):
                try:
                    _apply_membership(cursor, ctx, {"record": record_data})
                except ApplyError as exc:
                    logger.warning("Snapshot membership record skipped: %s", exc)
                    continue
        if item["deleted"] and _grant_deletion_widens_key(cursor, coll, item["record_id"]):
            store.add_conflict(cursor, collection=coll.name, record_id=item["record_id"],
                               losing_clock=int(item["clock"]), losing_device_id=item["origin_device_id"],
                               losing_record={"_deleted": True},
                               winning_clock=int(existing["clock"]) if existing else int(item["clock"]),
                               winning_device_id=existing["origin_device_id"] if existing else ctx.device_id)
            continue
        if item["deleted"]:
            if present is not False:  # see _apply_in_order
                _keep_attachments_before_delete(cursor, ctx, coll, item["record_id"],
                                                (int(item["clock"]), item["origin_device_id"]))
                _materialize_op(cursor, coll, item["record_id"], None, cached=known,
                                origin_device_id=item["origin_device_id"], signer=publisher)
            local_hash = ""
        else:
            prepared = _prepare_mirror(cursor, coll, item["record"], origin_device_id=item["origin_device_id"],
                                       ctx=ctx)
            refresh_billing = _billing_refresh_needed(cursor, coll, item["record_id"], prepared)
            try:
                row = _materialize_op(cursor, coll, item["record_id"], prepared, cached=known,
                                      origin_device_id=item["origin_device_id"], if_absent=present is False)
            except _KeepObservation as kept:
                if isinstance(kept, _RefusedDeletedSession):  # owes the tombstone (#1308)
                    store.put_record(cursor, coll.name, item["record_id"], clock=int(item["clock"]),
                                     origin_device_id=item["origin_device_id"], content_hash="", deleted=False,
                                     order_seq=item.get("order_seq"))
                continue
            _after_mirror(cursor, coll, prepared)
            # Snapshot items have no per-item signature. In particular,
            # their claimed origin is not evidence for an instance alias.
            local_hash = content_hash(coll, item["record"])
            reserialized = None
            if row is not None:
                try:
                    reserialized = serialize_row(coll, row, cursor=cursor)
                    if reserialized is not None:
                        local_hash = _row_hash(coll, reserialized)
                except ApplyError:
                    pass
            if row is not None and _local_values_kept(coll, prepared, row):
                local_hash = ""  # scan publishes only a genuinely merged bundle
        # An observation rejected by materialize did not win this record and
        # must not create another misleading conflict on every snapshot round.
        if conflict:
            store.add_conflict(cursor, **conflict)
        store.put_record(cursor, coll.name, item["record_id"], clock=int(item["clock"]),
                         origin_device_id=item["origin_device_id"], content_hash=local_hash,
                         deleted=bool(item["deleted"]), order_seq=item.get("order_seq"),
                         quorum_free_hash=_baseline(coll, reserialized) if local_hash and not item["deleted"] else None)
        applied += 1
        touched.append((coll.name, item["record_id"], OP_DELETE if item["deleted"] else OP_UPSERT))
        if not item["deleted"] and refresh_billing:
            touched.append(("provider_billing", item["record_id"], OP_UPSERT))
    return applied, touched


def _records_by_id(cursor, collection: str, record_ids: Sequence[str]) -> Dict[str, dict]:
    found: Dict[str, dict] = {}
    for start in range(0, len(record_ids), SNAPSHOT_SQL_BATCH):
        found.update(store.records_for_ids(cursor, collection, list(record_ids[start:start + SNAPSHOT_SQL_BATCH])))
    return found


def _insert_fresh_events(cursor, coll: policy.Collection, items: Sequence[Mapping[str, Any]],
                         known: Mapping[str, dict], touched: List[Tuple[str, str, str]]) -> set:
    """Insert, in bulk, the transcript events of a page this worker holds no trace of.

    Only an event with no sync record and no journal row (by ``(session_id,
    seq)`` or by ``id``) qualifies: for those, last writer wins has nothing
    to compare and the per-record path would insert exactly this row. The
    rest take that path. Returns the indexes of the items inserted.
    """
    fields = set(coll.fields)
    candidates: Dict[int, Mapping[str, Any]] = {}
    seen_ids: set = set()
    for index, item in enumerate(items):
        record = item.get("record")
        if item.get("deleted") or item["record_id"] in known or not isinstance(record, dict):
            continue
        if (set(record) != fields or not isinstance(record.get("session_id"), str)
                or not isinstance(record.get("id"), str) or not isinstance(record.get("event_type"), str)
                or type(record.get("seq")) is not int or record["seq"] < 1
                or record["id"] in seen_ids):
            continue
        try:
            if coll.record_id(record) != item["record_id"]:
                continue
        except (KeyError, TypeError):
            continue
        seen_ids.add(record["id"])
        candidates[index] = record
    if not candidates:
        return set()
    from app.db import session_events as events_db
    by_session: Dict[str, List[int]] = {}
    for index, record in candidates.items():
        by_session.setdefault(record["session_id"], []).append(index)
    for session_id, indexes in by_session.items():
        seqs = [candidates[index]["seq"] for index in indexes]
        cursor.execute("SELECT seq FROM session_events WHERE session_id = %s AND seq >= %s AND seq <= %s",
                       (session_id, min(seqs), max(seqs)))
        held = {int(row["seq"]) for row in cursor.fetchall()} | session_event_store.in_blocks(
            cursor, session_id, seqs)
        held_ids = session_event_store.packed_ids(cursor, session_id, [candidates[index]["id"] for index in indexes])
        for index in indexes:
            if candidates[index]["seq"] in held or candidates[index]["id"] in held_ids:
                del candidates[index]
        # A merged delta run is involved: the per-record path applies its rule (#1278).
        if events_db.delta_rows_need_fitting(
                cursor, [candidates[index] for index in indexes if index in candidates]):
            for index in indexes:
                if index in candidates and candidates[index]["event_type"] in events_db.COMPACTABLE_DELTA_TYPES:
                    del candidates[index]
    event_ids = [record["id"] for record in candidates.values()]
    taken: set = set()
    for start in range(0, len(event_ids), SNAPSHOT_SQL_BATCH):
        part = event_ids[start:start + SNAPSHOT_SQL_BATCH]
        cursor.execute(f"SELECT id FROM session_events WHERE id IN ({', '.join(['%s'] * len(part))})", tuple(part))
        taken.update(row["id"] for row in cursor.fetchall())
    for index in [i for i, record in candidates.items() if record["id"] in taken]:
        del candidates[index]
    if not candidates:
        return set()
    order = sorted(candidates)
    rows = [[_column_value(coll, name, candidates[index].get(name), ()) for name in coll.fields] for index in order]
    versions = [(items[index]["record_id"], int(items[index]["clock"]), items[index]["origin_device_id"],
                 content_hash(coll, candidates[index]), items[index].get("order_seq")) for index in order]
    inserted = store.insert_snapshot_events(cursor, coll.fields, rows, versions, batch=SNAPSHOT_SQL_BATCH)
    # A row a local writer added meanwhile takes the per-record path instead.
    order = [index for index in order if candidates[index]["id"] in inserted]
    newest: Dict[str, Mapping[str, Any]] = {}
    for index in order:
        record = candidates[index]
        top = newest.get(record["session_id"])
        if top is None or record["seq"] > top["seq"]:
            newest[record["session_id"]] = record
    from app.network import catalog
    for record in newest.values():
        catalog.after_event_mirrored(cursor, dict(record))
    touched.extend((coll.name, items[index]["record_id"], OP_UPSERT) for index in order)
    return set(order)


def adopt_watermarks(watermarks: Mapping[str, Mapping[str, int]], *, ctx: NetworkContext | None = None, _conn=None) -> None:
    """After a snapshot, start tailing from the sender's view of every stream."""
    ctx = ctx or require_context()
    with nullcontext(_conn) if _conn is not None else get_db() as conn:
        cursor = conn.cursor()
        for origin, streams in (watermarks or {}).items():
            if origin == ctx.device_id:
                continue
            for incarnation, last_seq in (streams or {}).items():
                current = store.get_watermark(cursor, origin, int(incarnation))
                if int(last_seq) > current:
                    store.set_watermark(cursor, origin, int(incarnation), int(last_seq))
                cursor.execute("DELETE FROM sync_pending WHERE origin_device_id=%s AND incarnation=%s AND seq<=%s",
                               (origin, int(incarnation), int(last_seq)))


def finish_bootstrap(*, ctx: Optional[NetworkContext] = None) -> NetworkContext:
    store.update_state(bootstrap_state=BOOTSTRAP_READY)
    ctx = context(refresh=True)
    # Transcripts a format 2 copy left out start downloading now.
    from app.network import transcripts
    transcripts.kick()
    # A device admitted through recovery certified itself; nobody else has
    # published that certificate, so it must be this device's first operation
    # (peers learn the new member from it before anything else arrives).
    own_recovery = [r["record"] for r in store.list_membership_records()
                    if r["record"].get("type") == membership.TYPE_RECOVERY
                    and r["record"].get("device_id") == ctx.device_id]
    if own_recovery:
        with get_db() as conn:
            cursor = conn.cursor()
            if store.next_origin_seq(cursor, ctx.device_id, ctx.identity.incarnation) == 1:
                record_membership(cursor, own_recovery[0], ctx=ctx)
    return ctx


# ---------------------------------------------------------------------------
# Membership actions
# ---------------------------------------------------------------------------

def admit_device(*, device_id: str, signing_public: bytes, encryption_public: bytes, name: str,
                 kind: str = membership.KIND_WORKER, platform: Optional[str] = None,
                 legacy_instance_id: Optional[str] = None) -> dict:
    """Issue a certificate for a new device and publish it. Returns the join response."""
    ctx = require_context()
    holder = _active_alias_holder(ctx, legacy_instance_id, device_id) if legacy_instance_id else None
    if holder is not None:
        # The account hub relays the description and the proof does not cover
        # this field: never hand another device's install id to a newcomer.
        logger.warning("Device %s presented an instance id that belongs to %s; admitting it without one",
                       device_id, holder)
        legacy_instance_id = None
    with get_db() as conn:
        cursor = conn.cursor()
        state = store.lock_state(cursor)
        generation = int(state["generation"]) + 1
        certificate = membership.issue_certificate(
            network_id=ctx.network_id, issuer_device_id=ctx.device_id,
            issuer_signing_private=ctx.identity.signing_private, device_id=device_id,
            signing_public=signing_public, encryption_public=encryption_public, name=name, kind=kind,
            generation=generation, legacy_instance_id=legacy_instance_id)
        store.upsert_member(device_id=device_id, name=name, kind=kind, platform=platform,
                            signing_public=crypto.b64u_encode(signing_public),
                            encryption_public=crypto.b64u_encode(encryption_public), generation=generation,
                            added_by=ctx.device_id, legacy_instance_id=legacy_instance_id, _conn=conn)
        legacy_map = dict(ctx.legacy_instance_map)
        if legacy_instance_id:
            legacy_map[legacy_instance_id] = device_id
        store.update_state(_conn=conn, generation=generation, legacy_instance_map=legacy_map)
        ctx.generation = generation
        ctx.legacy_instance_map = legacy_map
        ctx.members[device_id] = membership.certificate_fields(certificate)
        record_membership(cursor, certificate, ctx=ctx)
    if legacy_instance_id:
        # Rows this database still holds for that install now belong to its device.
        try:
            from app.network.startup import backfill_owner_device_ids
            backfill_owner_device_ids(ctx.device_id, include_unscoped=False)
        except Exception:  # noqa: BLE001
            logger.debug("Legacy owner backfill failed", exc_info=True)
    # Gated provider rows reach this member too: judge them for it now (#1519).
    from app.core import provider_capability
    provider_capability.recheck([device_id])
    kick()
    return join_response(device_id=device_id, encryption_public=encryption_public, certificate=certificate)


def join_response(*, device_id: str, encryption_public: bytes, certificate: Mapping[str, Any]) -> dict:
    """Everything a new device needs: keys wrapped to it, the members, the trust roots."""
    ctx = require_context()
    from app.network.keyring import for_recipient
    keyring = for_recipient(ctx, encryption_public)
    return {
        "network_id": ctx.network_id,
        "name": ctx.name,
        "founder_device_id": ctx.founder_device_id,
        "generation": ctx.generation,
        "key_version": ctx.key_version,
        "keyring": keyring,
        "certificate": dict(certificate),
        "membership_records": [r["record"] for r in store.list_membership_records()],
        "members": [_public_member(m) for m in store.list_members()],
        "legacy_instance_map": dict(ctx.legacy_instance_map),
        "issuer": {"device_id": ctx.device_id, "fingerprint": ctx.identity.fingerprint,
                   "endpoints": _own_endpoints()},
    }


# Managed-connection states in which the account has assigned this worker its
# https tunnel address: the account link exists, even while the connector is
# (re)starting. ``disconnected`` (signed out), ``waiting`` (claim pending),
# ``limited`` (tunnel refused) and ``locked``/``unavailable`` advertise none.
_TUNNEL_STATES = frozenset({"connected", "connecting", "reconnecting"})


def _own_endpoints() -> List[str]:
    """The addresses this worker tells peers to dial, tunnel first.

    Peers dial the https tunnel alone whenever it is listed
    (``endpoints.dial_endpoints``), so it is advertised for as long as the
    account link exists, not only while the connector is up: a worker whose
    tunnel is momentarily down reads as offline to its peers rather than
    being reached over plain http. The LAN address follows for workers that
    have no account link. Docker's guessed LAN address can also be private to
    its bridge; peers authenticate the device identity at either address.

    Automatically detected addresses beside a tunnel are private LAN addresses
    (``lan.advertised_addresses``); explicit owner-configured dial aliases are
    appended independently, including public HTTPS aliases. For LAN addresses:
    peers on the same network dial them first through a sealed session
    (``app.network.lan``) and never dial anything else there in the clear.
    """
    endpoints: List[str] = []
    try:
        from app.core import managed_connection
        connection = managed_connection.status()
        url = connection.get("url")
        if connection.get("status") in _TUNNEL_STATES and url:
            endpoints.append(url)
    except Exception:  # noqa: BLE001
        pass
    from app.core.config import settings
    from app.network import lan
    url, source = None, "none"
    try:
        from app.core.cluster import advertise_url
        url, source = advertise_url()
    except Exception:  # noqa: BLE001
        pass
    try:
        enabled = lan.lan_direct_enabled()
        extra = lan.owner_addresses() if enabled else []
    except Exception:  # noqa: BLE001
        enabled, extra = False, []
    from app.serve import is_loopback_host
    listener = None
    if is_loopback_host(settings.host):
        # Bound only to loopback (the desktop app's worker): nothing answers on
        # the guessed address. Peers on the LAN reach the LAN-sync listener
        # instead, when there is one (``app.serve.configured_lan_port``).
        if source == "guess":
            url, source = None, "none"
        listener = lan.listener_endpoint() if enabled else None
    tunnels = len(endpoints)
    for address in lan.advertised_addresses(tunnel=bool(endpoints), advertise=url, source=source,
                                            docker=not settings.is_local_mode(), enabled=enabled, extra=extra):
        if address not in endpoints:
            endpoints.append(address)
    from app.network import advertisements
    for address in advertisements.owner_urls():
        if address not in endpoints:
            endpoints.append(address)
    # The listener is dialed first on the LAN, but only takes a free slot of
    # the wire limit: an owner-configured address is never dropped for it.
    from app.network.endpoints import MAX_ENDPOINTS
    if listener and listener not in endpoints and len(endpoints) < MAX_ENDPOINTS:
        endpoints.insert(tunnels, listener)
    return endpoints


def _public_member(row: Mapping[str, Any]) -> dict:
    return {k: row.get(k) for k in ("device_id", "name", "kind", "platform", "signing_public", "encryption_public",
                                    "generation", "status", "last_seq_accepted", "legacy_instance_id", "endpoints",
                                    "capabilities", "version")}


@_network_transition
def enroll_from_response(response: Mapping[str, Any], *, device_name: str,
                         legacy_instance_id: Optional[str] = None) -> NetworkContext:
    """Install the network state a join (or recovery) handed us; start in Syncing."""
    device_identity = identity_mod.load()
    if store.get_state() is not None:
        raise RuntimeError("This worker already belongs to a network")
    keyring_wrapped = dict(response["keyring"])
    keyring = _unwrap_keyring(keyring_wrapped, device_identity)
    if not keyring:
        raise RuntimeError("The network keys do not open with this device's key")
    network_id = response["network_id"]
    founder = response["founder_device_id"]
    with get_db() as conn:
        store.create_state(network_id=network_id, name=response.get("name"), founder_device_id=founder,
                           keyring=keyring_wrapped, bootstrap_state=BOOTSTRAP_SYNCING,
                           generation=int(response.get("generation", 0)), key_version=int(response.get("key_version", 1)),
                           legacy_instance_map=dict(response.get("legacy_instance_map") or {}), _conn=conn)
        # Trust chain: replay every membership record in order through the verifier.
        members: Dict[str, Member] = {}
        replay = list(response.get("membership_records") or [])
        if not any(r.get("device_id") == device_identity.device_id for r in replay if isinstance(r, dict)):
            replay.append(response["certificate"])
        key_for_verify = keyring.get(max(keyring))
        for record_data in replay:
            try:
                members = membership.apply_record(record_data, network_id=network_id, members=members,
                                                  founder_device_id=founder, network_key=key_for_verify)
            except membership.MembershipError as exc:
                logger.warning("Skipping membership record during enrollment: %s", exc)
                continue
            kind = record_data.get("type")
            if kind in (membership.TYPE_CERTIFICATE, membership.TYPE_RECOVERY):
                record_id = f"cert:{record_data['device_id']}:{record_data['generation']}"
            elif kind == membership.TYPE_REVOCATION:
                record_id = f"rev:{record_data['device_id']}:{record_data['generation']}"
            else:
                from app.network.keyring import record_id as key_record_id
                record_id = key_record_id(record_data)
            store.put_membership_record(record_id, dict(record_data), _conn=conn)
        if device_identity.device_id not in members:
            raise RuntimeError("The join response does not admit this device")
        legacy_by_device = {r.get("device_id"): r.get("legacy_instance_id") for r in replay if isinstance(r, dict)}
        for member in members.values():
            store.upsert_member(device_id=member.device_id, name=member.name, kind=member.kind,
                                signing_public=crypto.b64u_encode(member.signing_public),
                                encryption_public=crypto.b64u_encode(member.encryption_public),
                                generation=member.generation, status=member.status,
                                last_seq_accepted=member.last_seq_accepted,
                                legacy_instance_id=legacy_by_device.get(member.device_id), _conn=conn)
        for public in response.get("members") or []:
            if public.get("device_id") in members and (public.get("endpoints") or public.get("capabilities")):
                # Forwarded descriptors are routing hints, not direct-contact evidence.
                store.touch_member(public["device_id"], endpoints=public.get("endpoints") or [],
                                   version=public.get("version"), platform=public.get("platform"), _conn=conn)
        issuer = response.get("issuer") or {}
        if issuer.get("device_id") in members and issuer.get("endpoints"):
            store.touch_member(issuer["device_id"], endpoints=issuer["endpoints"], _conn=conn)
    ctx = load_context()
    logger.info("Enrolled device %s in network %s (%d members)", device_identity.device_id, network_id, len(members))
    return ctx


def revoke_device(device_id: str, *, reason: str = "") -> dict:
    """Remove a member: publish the revocation, rotate the key for the rest."""
    ctx = require_context()
    if device_id == ctx.device_id:
        raise ValueError("A device cannot remove itself")
    target = ctx.member(device_id)
    if target is None:
        raise KeyError("Unknown device")
    with get_db() as conn:
        cursor = conn.cursor()
        state = store.lock_state(cursor)
        generation = int(state["generation"]) + 1
        # The stream position we will still honour from the removed device:
        # its newest incarnation we know, up to what we have applied of it.
        last_incarnation = store.highest_incarnation(cursor, device_id)
        last_seq = store.get_watermark(cursor, device_id, last_incarnation) if last_incarnation else 0
        revocation = membership.issue_revocation(
            network_id=ctx.network_id, issuer_device_id=ctx.device_id,
            issuer_signing_private=ctx.identity.signing_private, device_id=device_id, generation=generation,
            last_seq_accepted=last_seq, last_incarnation_accepted=last_incarnation, reason=reason)
        ctx.members = membership.apply_record(revocation, network_id=ctx.network_id, members=dict(ctx.members),
                                              founder_device_id=ctx.founder_device_id)
        revoked = ctx.members[device_id]
        store.upsert_member(device_id=device_id, name=revoked.name, kind=revoked.kind,
                            signing_public=crypto.b64u_encode(revoked.signing_public),
                            encryption_public=crypto.b64u_encode(revoked.encryption_public),
                            generation=generation, status=membership.STATUS_REVOKED,
                            last_seq_accepted=last_seq, last_incarnation_accepted=last_incarnation, _conn=conn)
        store.clear_pending_origin(cursor, device_id)
        ctx.generation = generation
        store.update_state(_conn=conn, generation=generation)
        record_membership(cursor, revocation, ctx=ctx)
        # Rotate: a fresh key for everyone still active.
        new_version = ctx.key_version + 1
        new_key = crypto.generate_network_key()
        recipients = {m.device_id: m.encryption_public for m in ctx.active_members()}
        key_record = membership.issue_key_record(
            network_id=ctx.network_id, issuer_device_id=ctx.device_id,
            issuer_signing_private=ctx.identity.signing_private, key_version=new_version, generation=generation,
            new_key=new_key, recipients=recipients)
        record_membership(cursor, key_record, ctx=ctx)  # sealed under the old key so members can read it
        from app.network import keyring as keyring_store
        keyring_store.install(ctx, key_record, new_key, conn)
        from app.network import recovery
        recovery.refresh_wrap_after_rotation(_conn=conn)
    _notify([("membership", f"rev:{device_id}:{generation}", "upsert")])
    try:
        # The account hub must stop relaying for the removed device too; its
        # registration would otherwise keep feeding the account after the
        # LAN stopped listening to it. Retried by the hub loop on failure.
        from app.network import hub
        hub.notify_revoked(device_id)
    except Exception:  # noqa: BLE001
        logger.debug("Hub revocation notice deferred for %s", device_id, exc_info=True)
    kick()
    return {"device_id": device_id, "generation": generation, "key_version": new_version}


# ---------------------------------------------------------------------------
# Presence
# ---------------------------------------------------------------------------

def running_revision() -> Optional[str]:
    """Short running build SHA, never the mutable checkout's HEAD."""
    import re
    from app.core.file_logging import source_revision

    value = source_revision().strip()
    return value[:9].lower() if re.fullmatch(r"[0-9a-fA-F]{7,64}", value) else None


def publish_presence(*, capabilities: Optional[dict] = None, version: Optional[str] = None,
                     endpoints: Optional[List[str]] = None) -> bool:
    ctx = context()
    if ctx is None:
        return False
    if capabilities is None:
        # Enrollment/hub/API publish before the periodic presence loop. Use the
        # same locally detected protocol map now; do not erase enforcement for
        # a heartbeat interval. An explicit empty/old map remains explicit.
        from app.network.transport import _capabilities
        capabilities = _capabilities()
    from app.network import memory_records  # imports this module
    row = {
        "device_id": ctx.device_id,
        "endpoints": endpoints if endpoints is not None else _own_endpoints(),
        "capabilities": {nested_secret_sync.CAPABILITY: 1, native_providers.CAPABILITY: 1,
                         gemini_provider.CAPABILITY: 1, memory_records.CAPABILITY: 1,
                         memory_records.STORE_CAPABILITY: 1,
                         # Literal: importing app.core.antigravity pulls in fluid.
                         "antigravity_acp_v1": 1,
                         **capabilities},
        "version": version,
        "source_revision": running_revision(),
        "platform": identity_mod.platform_name(),
        "incarnation": ctx.identity.incarnation,
        # This install's own instance id, signed by this device's stream:
        # peers adopt it as the member's alias when its certificate has none.
        "instance_id": _own_instance_id(),
        "updated_at": envelope_mod.now_iso(),
    }
    changed = False
    with get_db() as conn:
        cursor = conn.cursor()
        # network_state before the presence and member rows (see _check_local).
        store.lock_state(cursor)
        cursor.execute(
            """INSERT INTO network_presence (device_id, endpoints, capabilities, version, source_revision, platform, incarnation,
                                             instance_id, updated_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (device_id) DO UPDATE SET endpoints = EXCLUDED.endpoints,
                   capabilities = EXCLUDED.capabilities, version = EXCLUDED.version,
                   source_revision = EXCLUDED.source_revision, platform = EXCLUDED.platform,
                   incarnation = EXCLUDED.incarnation, instance_id = EXCLUDED.instance_id,
                   updated_at = EXCLUDED.updated_at""",
            (row["device_id"], json.dumps(row["endpoints"]), json.dumps(row["capabilities"]), row["version"],
             row["source_revision"], row["platform"], row["incarnation"], row["instance_id"], row["updated_at"]))
        cursor.execute("UPDATE network_members SET capabilities = %s WHERE device_id = %s",
                       (json.dumps(row["capabilities"]), ctx.device_id))
        changed = record(cursor, "presence", ctx.device_id, row, ctx=ctx) is not None
        # Upgrade old local-only renames without asking the user to rename again.
        # Only seed our own name: a peer's cached hostname is not authoritative.
        cursor.execute("""INSERT INTO network_member_names (device_id, name, updated_at)
                          SELECT device_id, name, updated_at FROM network_members WHERE device_id = %s
                          ON CONFLICT (device_id) DO NOTHING""", (ctx.device_id,))
        cursor.execute("SELECT * FROM network_member_names WHERE device_id = %s", (ctx.device_id,))
        name_row = cursor.fetchone()
        if name_row is not None:
            changed = record(cursor, "member_names", ctx.device_id, dict(name_row), ctx=ctx) is not None or changed
    if changed:
        kick()
    return changed


def _own_instance_id() -> Optional[str]:
    from app.core.config import settings
    try:
        return (settings.effective_instance_id or "").strip() or None
    except Exception:  # noqa: BLE001 — an unreadable id file must not stop presence
        logger.debug("Instance id unavailable", exc_info=True)
        return None


# ---------------------------------------------------------------------------
# Instance-id aliases
#
# A member's legacy instance id lets rows keyed by an install's instance id
# (usage rows, sessions, ``get_install(<instance id>)``) resolve to its device.
# The admitting member writes it into the certificate from the joiner's
# description. Account (hub) joins sent no instance id until this build, so
# every worker admitted through the account had none. The certificate cannot
# be reissued by the device itself; instead each device fills in its OWN alias
# locally at startup and publishes it in its presence record, which its peers
# accept only from that device's own signed stream. A membership alias is only
# added where none is recorded: a value from a certificate is never replaced,
# and an id another device already holds is never taken over.
# ---------------------------------------------------------------------------

MAX_INSTANCE_ID_LENGTH = 200


def _active_alias_holder(ctx: NetworkContext, instance_id: str, device_id: str) -> Optional[str]:
    """The ACTIVE member other than ``device_id`` that the map gives ``instance_id`` to, if any.

    A revoked holder does not count: a worker that was removed and joined
    again under a new device key keeps its install id.
    """
    holder = ctx.legacy_instance_map.get(instance_id)
    if holder is None or holder == device_id:
        return None
    member = ctx.member(holder)
    return holder if member is not None and member.status == membership.STATUS_ACTIVE else None


def _adopt_member_alias(cursor, ctx: NetworkContext, device_id: str, instance_id: str) -> bool:
    """Record ``instance_id`` as ``device_id``'s alias when nothing contradicts it."""
    if not instance_id or len(instance_id) > MAX_INSTANCE_ID_LENGTH:
        return False
    member = store.get_member(device_id, _conn=_CursorConn(cursor))
    if member is None or member.get("status") != membership.STATUS_ACTIVE:
        return False
    if member.get("legacy_instance_id"):
        # The certificate (or an earlier repair) already names one.
        return False
    holder = _active_alias_holder(ctx, instance_id, device_id)
    if holder is None:
        cursor.execute("SELECT device_id FROM network_members WHERE legacy_instance_id = %s AND device_id <> %s "
                       "AND status = %s", (instance_id, device_id, membership.STATUS_ACTIVE))
        found = cursor.fetchone()
        holder = found["device_id"] if found else None
    if holder is not None:
        logger.warning("Device %s claims an instance id that active member %s holds; alias not recorded",
                       device_id, holder)
        return False
    cursor.execute("UPDATE network_members SET legacy_instance_id = %s, updated_at = %s "
                   "WHERE device_id = %s AND legacy_instance_id IS NULL",
                   (instance_id, envelope_mod.now_iso(), device_id))
    if ctx.legacy_instance_map.get(instance_id) != device_id:
        ctx.legacy_instance_map[instance_id] = device_id
        store.update_state(_conn=_CursorConn(cursor), legacy_instance_map=ctx.legacy_instance_map)
    logger.info("Recorded instance id alias for device %s", device_id)
    return True


def _presence_names_only(device_id: str, record_id: str, presence: Optional[Mapping[str, Any]]) -> bool:
    """True when a presence record (or its deletion) describes ``device_id`` alone."""
    if record_id != device_id:
        return False
    return presence is None or presence.get("device_id") == device_id


def _learn_presence_alias(cursor, ctx: NetworkContext, presence: Mapping[str, Any], origin_device_id: str) -> None:
    """A peer's presence names its own instance id; trust it only from that peer."""
    device_id = presence.get("device_id") if presence else None
    instance_id = presence.get("instance_id") if presence else None
    if not isinstance(device_id, str) or not isinstance(instance_id, str):
        return
    if device_id != origin_device_id or device_id == ctx.device_id:
        # Only the device itself may name its alias; this worker names its own.
        return
    instance_id = instance_id.strip()
    member = ctx.member(device_id)
    if (not instance_id or len(instance_id) > MAX_INSTANCE_ID_LENGTH or member is None
            or member.kind != membership.KIND_WORKER or member.status != membership.STATUS_ACTIVE):
        return
    # This function is called only after verifying a signed envelope. Keep
    # that evidence separately from presence, which snapshots can overwrite.
    cursor.execute("""INSERT INTO network_instance_aliases (device_id, instance_id) VALUES (%s, %s)
                      ON CONFLICT (device_id) DO UPDATE SET instance_id = EXCLUDED.instance_id""",
                   (device_id, instance_id))
    _adopt_member_alias(cursor, ctx, device_id, instance_id)


def instance_aliases() -> Dict[str, str]:
    """Active worker aliases, including current ids learned from signed presence.

    Certificate aliases are retained. A second alias cannot shadow an active
    member's device/certificate id; conflicting current claims are unresolved.
    Existing presence rows are deliberately not migrated: their provenance is
    unknown until the worker publishes a new signed envelope.
    """
    ctx = context()
    if ctx is None:
        return {}
    active = {m.device_id: m for m in ctx.active_members()}
    reserved = {device_id: device_id for device_id in active}
    reserved.update({alias: device_id for alias, device_id in ctx.legacy_instance_map.items()
                     if device_id in active and alias not in reserved})
    out = {alias: device_id for alias, device_id in reserved.items()
           if active[device_id].kind == membership.KIND_WORKER}
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT device_id, instance_id FROM network_instance_aliases")
        claims: Dict[str, set] = {}
        for row in cursor.fetchall():
            member = active.get(row["device_id"])
            if member is not None and member.kind == membership.KIND_WORKER:
                claims.setdefault(row["instance_id"], set()).add(row["device_id"])
    own = _own_instance_id()
    if own:
        reserved[own] = ctx.device_id
    for alias, devices in claims.items():
        if alias not in reserved and len(devices) == 1:
            out[alias] = next(iter(devices))
    if own and ctx.device_id in active and active[ctx.device_id].kind == membership.KIND_WORKER:
        out[own] = ctx.device_id
    return out


def heal_own_instance_alias() -> bool:
    """Fill in this worker's own instance id on its own member row when it is missing.

    Only this device's row, only with this install's instance id, and only
    when no alias is recorded and no other device holds that id. Approval is
    unchanged: the row belongs to an active member either way; this only lets
    lookups by instance id find it. Returns True when the row was repaired.
    """
    ctx = context()
    instance_id = _own_instance_id()
    if ctx is None or not instance_id:
        return False
    with get_db() as conn:
        cursor = conn.cursor()
        store.lock_state(cursor)
        repaired = _adopt_member_alias(cursor, ctx, ctx.device_id, instance_id)
    if repaired:
        kick()
    return repaired


def presence_of(device_id: str) -> Optional[dict]:
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM network_presence WHERE device_id = %s", (device_id,))
        row = cursor.fetchone()
    if not row:
        return None
    out = dict(row)
    out["endpoints"] = _parse_json(out.get("endpoints")) or []
    out["capabilities"] = _parse_json(out.get("capabilities")) or {}
    return out


def all_presence() -> Dict[str, dict]:
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM network_presence")
        rows = [dict(r) for r in cursor.fetchall()]
    out = {}
    for row in rows:
        row["endpoints"] = _parse_json(row.get("endpoints")) or []
        row["capabilities"] = _parse_json(row.get("capabilities")) or {}
        out[row["device_id"]] = row
    return out
