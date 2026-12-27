"""Boot-time wiring for the worker network.

``initialize()`` runs synchronously right after the database is ready:

- makes sure this worker has a device identity
- turns an existing single install into a network of one (a fresh install
  waits for the first-run choice instead), stamping ``owner_device_id`` on
  the rows that still only carry ``instance_id`` that one time
- hooks resource invalidation so a domain write triggers a scan

``start()`` launches the sync, scan and presence loops once credentials are
unlocked; ``stop()`` cancels them at shutdown.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Callable, List, Optional

from app.core.config import settings
from app.db import database
from app.db.async_database import run_sync
from app.db import network as store
from app.network import engine, identity as identity_mod, policy

logger = logging.getLogger(__name__)

_tasks: List[asyncio.Task] = []
_unsubscribe_applied: Optional[Callable[[], None]] = None


class PrivateDatabaseRequiredError(RuntimeError):
    """Starting work against another device's network database is unsafe."""


def initialize() -> Optional[engine.NetworkContext]:
    state = store.get_state()
    try:
        ident = identity_mod.load(create=state is None)
    except identity_mod.IdentityError as exc:
        # The application treats this as fatal before starting hub registration
        # or schedulers. A missing key is recovery, not a brand-new worker.
        raise PrivateDatabaseRequiredError(str(exc)) from exc
    logger.info("Device identity %s (%s)", ident.device_id, ident.fingerprint)
    if state is not None and not any(
        row["device_id"] == ident.device_id for row in store.list_members()
    ):
        raise PrivateDatabaseRequiredError(
            "A worker network requires a private database and its matching device keys. "
            "Do not point another worker at this database; migrate it to a fresh database "
            "or restore the matching .credential-keys backup."
        )
    ctx = engine.load_context()
    if ctx is None and _is_existing_install():
        ctx = _migrate_single_install()
        if ctx is not None:
            # Once, when the private database becomes a network: later boots
            # leave ownership alone so an explicit ``assign(None)`` holds.
            backfill_owner_device_ids(ctx.device_id)
    if ctx is not None:
        try:
            # Workers admitted through the account before their joins carried
            # an instance id have none on their own member row, so lookups by
            # this install's id (``cluster.register_self`` among them) missed
            # it. Peers learn the id from this device's next presence record.
            if engine.heal_own_instance_alias():
                logger.info("Recorded this install's instance id on its own network membership")
        except Exception:  # noqa: BLE001
            logger.warning("Could not record this install's instance id on its membership", exc_info=True)
        try:
            repaired = repair_stamped_mirror_pins(ctx.device_id)
            if repaired:
                logger.info("Released %d mirrored sessions pinned to this install by a boot backfill", repaired)
        except Exception:  # noqa: BLE001
            logger.warning("Could not repair mirrored session placements", exc_info=True)
        try:
            from app.network import blobs
            blobs.backfill_attachment_hashes()
        except Exception:  # noqa: BLE001
            logger.debug("Attachment hash backfill failed", exc_info=True)
    try:
        # Older builds kept a losing remote write to an encrypted column in
        # plaintext; scrub those rows (a no-op once they are redacted).
        redacted = engine.redact_stored_conflicts()
        if redacted:
            logger.info("Redacted secrets in %d stored sync conflicts", redacted)
    except Exception:  # noqa: BLE001
        logger.warning("Could not redact stored sync conflicts", exc_info=True)
    _install_resource_hook()
    _install_session_write_hook()
    return ctx


def _is_existing_install() -> bool:
    """A database that already served a user gets a network of one silently."""
    try:
        with store.get_db() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) AS n FROM installs")
            if int(cursor.fetchone()["n"]) > 1:
                logger.warning("Shared database detected; automatic network enrollment is disabled. Follow the migration runbook.")
                return False
        if database.get_system_setting("onboarding_complete") in ("true", "1", "True"):
            return True
        with store.get_db() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) AS n FROM sessions")
            row = cursor.fetchone()
            return bool(row and int(row["n"]) > 0)
    except Exception:  # noqa: BLE001
        return False


def _migrate_single_install() -> Optional[engine.NetworkContext]:
    """Milestone 6 (single install): this database becomes a network of one."""
    try:
        ctx = engine.create_network(None, legacy_instance_id=settings.effective_instance_id)
        logger.info("Existing install migrated to network %s (device %s)", ctx.network_id, ctx.device_id)
        return ctx
    except Exception:  # noqa: BLE001
        logger.exception("Could not create the network for this install; the worker keeps running standalone")
        return None


def backfill_owner_device_ids(device_id: str, *, include_unscoped: bool = True) -> dict:
    """Rows owned by this install (by instance_id or NULL) get this device id.

    Rows that name another install's instance id are left for that install's
    device to claim through the legacy map when it joins. Runs once, when an
    install migrates or admits a legacy install — not at every boot.

    Automations carry no install column, so every unowned one is claimed
    only with ``include_unscoped`` (the single-install migration). A later
    legacy admission leaves them alone: an unowned automation by then is one
    somebody unassigned on purpose.
    """
    counts = {}
    me = settings.effective_instance_id
    ctx = engine.context()
    legacy_map = engine.instance_aliases() if ctx else {}
    legacy_map[me] = device_id
    with store.get_db() as conn:
        cursor = conn.cursor()
        for table, column in (("sessions", "instance_id"), ("automations", None), ("connectors", "runner_id"),
                              ("artifacts", "runner_id")):
            if column:
                cursor.execute(
                    f"UPDATE {table} SET owner_device_id = %s WHERE owner_device_id IS NULL AND ({column} IS NULL OR {column} = '' OR {column} = %s)",
                    (device_id, me))
            elif include_unscoped:
                cursor.execute(f"UPDATE {table} SET owner_device_id = %s WHERE owner_device_id IS NULL", (device_id,))
            else:
                counts[table] = 0
                continue
            counts[table] = cursor.rowcount or 0
            if column:
                for instance_id, mapped in legacy_map.items():
                    if instance_id == me:
                        continue
                    cursor.execute(
                        f"UPDATE {table} SET owner_device_id = %s WHERE owner_device_id IS NULL AND {column} = %s",
                        (mapped, instance_id))
                    counts[table] += cursor.rowcount or 0
    if any(counts.values()):
        logger.info("Stamped owner_device_id: %s", counts)
    return counts


def repair_stamped_mirror_pins(device_id: str) -> int:
    """Clear the pin older boot backfills put on other workers' sessions (#782).

    Older builds stamped this install's ``instance_id`` on every mirror whose
    ``instance_id`` was NULL, and the placement backfill then pinned it here
    (``{"where": "runner:<this install>"}``). The pin claimed another
    worker's session for this one, so sends queued here and never ran. Its
    owner never publishes such a pin: its own pins name itself or, after a
    composer pick or a handoff, the device that then owns the row. So on a
    row another device owns, that exact pin came from the backfill, and the
    owner's placement under it was NULL. Clearing it lets placement resolve
    the row to ``owner_device_id``; the owner's next publish overwrites it
    anyway. Rows this device owns are never touched; re-running changes
    nothing. Returns the number of rows cleared.
    """
    from app.db.base import parse_jsonb
    me = settings.effective_instance_id
    stamped = {"where": "runner:" + me}
    cleared = 0
    with store.get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, placement FROM sessions WHERE instance_id = %s AND placement IS NOT NULL "
            "AND owner_device_id IS NOT NULL AND owner_device_id <> %s",
            (me, device_id))
        for row in cursor.fetchall():
            if parse_jsonb(row["placement"]) != stamped:
                continue
            cursor.execute(
                "UPDATE sessions SET placement = NULL WHERE id = %s AND instance_id = %s "
                "AND owner_device_id IS NOT NULL AND owner_device_id <> %s",
                (row["id"], me, device_id))
            cleared += cursor.rowcount or 0
    return cleared


def _install_resource_hook() -> None:
    """Resource invalidations (post-commit) ask the scanner to look now."""
    from app.core import resource_sync
    from app.network import memory_records
    memory_records.install_write_hook()
    if getattr(resource_sync, "_network_hooked", False):
        return
    original = resource_sync._emit

    def emit(resource, scope, arguments, before, result):
        original(resource, scope, arguments, before, result)
        collections = policy.collections_for_resource(resource)
        if resource == "sessions":
            # Shared sidebar membership publishes at its explicit writer;
            # title/cost/runtime changes must still wake only the catalog.
            # The periodic full pass covers membership held at startup.
            collections = [c for c in collections if c.name != "session_active"]
        if collections:
            # Every registered session mutation names one ``session_id`` and
            # writes only that session's rows, except ``delete_session``, which
            # also unlinks forks; a missing session widens the pass to the
            # whole catalog (``catalog.publish_owned``). Otherwise leave the
            # ids out so the next catalog pass covers every session.
            session_id = arguments.get("session_id") if resource == "sessions" and scope == "session" else None
            try:
                from app.network import transport
                transport.request_scan([collection.name for collection in collections],
                                       session_ids=[session_id] if isinstance(session_id, str) and session_id else None)
            except Exception:  # noqa: BLE001
                pass

    resource_sync._emit = emit
    resource_sync._network_hooked = True


def _install_session_write_hook() -> None:
    """Committed event appends, prompt and run changes wake the scanner."""
    from app.db import session_events
    session_events.set_session_write_hook(_on_session_write)


def _on_session_write(session_id: str, collection: str) -> None:
    """Runs on the writer's thread or the event loop: no database reads here.

    The scanner drops sessions this device does not own (``owned_only``), so
    a write to a mirror never widens a pass to the whole catalog.
    """
    ctx = engine.cached_context()
    if ctx is None or ctx.bootstrap_state != engine.BOOTSTRAP_READY:
        return
    from app.network import transport
    transport.request_scan([collection], session_ids=[session_id], owned_only=True)


# Reconciles run one at a time, each holding the lock only to decide (row
# reads, the claim) and to hand each connector RUN or STOP; the connector's
# lane in the manager does the connect or disconnect, so one that never
# returns holds up neither the next reconcile nor any other connector.
_reconcile_lock: Optional[asyncio.Lock] = None
_reconcile_lock_loop: Optional[asyncio.AbstractEventLoop] = None
# Scheduled reconciles not finished yet, so ``stop()`` can settle them; each
# drops itself when done. Touched from any thread, under ``_reconcile_guard``,
# with ``_refused_loop``: the loop ``stop()`` ran on, whose reconciles are
# refused until ``start()`` clears it. Bound to that loop, like the lock above,
# so it never outlives it.
_reconcile_guard = threading.Lock()
_reconcile_futures: set = set()
_refused_loop: Optional[asyncio.AbstractEventLoop] = None
RECONCILE_SETTLE_SECONDS = 5.0


def _connector_reconcile_lock() -> asyncio.Lock:
    """One lock per event loop: reconciles run one at a time, in order."""
    global _reconcile_lock, _reconcile_lock_loop
    loop = asyncio.get_running_loop()
    if _reconcile_lock is None or _reconcile_lock_loop is not loop:
        _reconcile_lock, _reconcile_lock_loop = asyncio.Lock(), loop
    return _reconcile_lock


def _stop_running_connectors(connector_manager) -> None:
    """Ask every connector with a client here to stop: registered, still
    connecting (its connect is cancelled) or still tearing down."""
    for connector_id in sorted(connector_manager.held_connector_ids()):
        try:
            connector_manager.request_stop(connector_id)
        except Exception:  # noqa: BLE001 - one failure must not keep the rest connected
            logger.warning("Stopping fenced connector %s failed", connector_id, exc_info=True)


def _connector_should_run(connector_id: str) -> Optional[bool]:
    """Whether this worker should hold *connector_id*'s client now (None: not in a network).

    Reads the committed row, so a repeated or out-of-order record changes
    nothing: the latest row decides. An unowned active row is claimed here
    only by the claimant ``start_all`` would pick. A claim that changes no row
    may have lost to this worker's own ``start_all``, so the row is read again
    and its owner then decides.
    """
    from app.network import ownership
    if not ownership.enrolled():
        return None
    row = database.get_connector(connector_id)
    if not row or not row.get("is_active"):
        return False
    decision = ownership.decide_connector(row)
    if decision == "claim":
        if ownership.claim("connectors", connector_id):
            return True
        row = database.get_connector(connector_id)
        if not row or not row.get("is_active"):
            return False
        decision = ownership.decide_connector(row)
    return decision == "start"


async def _follow_connector_rows(connector_manager, connector_ids) -> None:
    """Want the named connectors running or stopped to match their rows' owner and switch."""
    ids = set(connector_ids)
    if "" in ids:  # a collection-wide notice (a bootstrap import): every row and every client
        ids.discard("")
        ids.update(row["id"] for row in await run_sync(database.get_all_connectors))
        ids.update(connector_manager.held_connector_ids())
    for connector_id in sorted(ids):
        try:
            run_here = await run_sync(_connector_should_run, connector_id)
            if run_here:  # keeps a live client; replaces an errored, stuck or outdated one
                connector_manager.request_run(connector_id)
            elif run_here is False and connector_id in connector_manager.held_connector_ids():
                connector_manager.request_stop(connector_id)
        except Exception:  # noqa: BLE001 - one connector must not hold the others back
            logger.warning("Reconciling connector %s failed", connector_id, exc_info=True)


def request_connector_reconcile(connector_ids=None) -> None:
    """Schedule a reconcile on the app loop without waiting for it.

    ``None`` is the membership pass; a list of ids follows those connector
    rows. Safe from the sync thread or the loop. Refused once ``stop()`` has
    begun; the scheduled reconcile is kept until it finishes.
    """
    from app.core.global_events import global_events
    loop = getattr(global_events, "_loop", None)
    if not loop or loop.is_closed():
        return
    ids = None if connector_ids is None else list(connector_ids)
    with _reconcile_guard:
        if _refused_loop is loop:
            logger.debug("Connector reconcile refused: the worker network is stopping")
            return
        future = asyncio.run_coroutine_threadsafe(_reconcile_owned_connectors(ids), loop)
        if future is None:  # a test scheduler
            return
        _reconcile_futures.add(future)
    future.add_done_callback(_forget_reconcile)


def _forget_reconcile(future) -> None:
    with _reconcile_guard:
        _reconcile_futures.discard(future)
    if not future.cancelled() and future.exception() is not None:
        logger.warning("Connector reconcile failed; the next membership or row change retries it",
                       exc_info=future.exception())


async def _settle_reconciles() -> None:
    """Refuse new reconciles, then cancel and await those scheduled (``stop()``)."""
    global _refused_loop
    with _reconcile_guard:
        _refused_loop = asyncio.get_running_loop()
        pending = list(_reconcile_futures)
    for future in pending:
        future.cancel()
    if pending:
        await asyncio.wait([asyncio.wrap_future(f) for f in pending], timeout=RECONCILE_SETTLE_SECONDS)


async def _reconcile_owned_connectors(connector_ids=None) -> None:
    """Hand connectors RUN or STOP when committed membership fences or
    re-admits this worker, or, given connector ids, after their rows changed
    owner, were switched on or off, or were deleted.

    Serialised, and decides only: a fence and the re-admission right after
    it are decided in the order they were scheduled, and each connector's lane
    applies the latest decision. Nothing here awaits a connect or disconnect.
    """
    from app.core.connectors.manager import connector_manager
    from app.network import ownership
    async with _connector_reconcile_lock():
        if _refused_loop is asyncio.get_running_loop():
            return
        if connector_ids is not None:
            await _follow_connector_rows(connector_manager, connector_ids)
            return
        if ownership.can_execute_local():
            await connector_manager.start_all(wait=False)
            return
        # Stop the connectors but keep the lifecycle relay: ``start_all`` does
        # not restart it when execution is re-admitted. No sweep for late
        # registrations: a connect in flight is cancelled by the STOP, and
        # every start re-reads the start rule after registering.
        _stop_running_connectors(connector_manager)


def _adopt_presence_endpoints(device_ids) -> None:
    """A peer's presence record is its latest word on its own addresses.

    Keep the member row in step with it, so an address the peer withdrew (its
    tunnel, after signing out of the account) stops being dialed even when
    the record reached us through another worker. Peers dial the tunnel
    alone while it is listed, so a stale listing would keep them offline.
    """
    from app.db import network as store
    from app.network import engine
    from app.network.endpoints import validate_endpoints
    ctx = engine.context()
    if ctx is None:
        return
    for device_id in set(device_ids):
        if device_id == ctx.device_id or store.get_member(device_id) is None:
            continue
        endpoints = validate_endpoints((engine.presence_of(device_id) or {}).get("endpoints"))
        if endpoints:
            store.touch_member(device_id, endpoints=endpoints)


# A mirrored transcript streams in many small batches. Each "sessions"
# invalidation makes every connected UI page the session list again, so a
# batch of events alone invalidates at most this often (the open transcript
# follows through the event gateway, not through this signal).
EVENTS_ONLY_INVALIDATION_SECONDS = 2.0
_events_only_lock = threading.Lock()
_events_only_last = float("-inf")
_events_only_trailing = False


# Sent beside "sessions" when a peer's prompt rows are applied here. It names
# no session and carries no prompt content; open chats re-read their own.
PROMPTS_RESOURCE = "session_prompts"


def _emit_resource(resource: str) -> None:
    from app.core.global_events import global_events
    try:
        # Remote applies bypass the local mutation decorators. Account and
        # paired browsers need the same content-free refetch signal.
        for kind in ("admin", "api_user", "account", "paired"):
            global_events.resources_changed(resource, user_type=kind)
    except Exception:  # noqa: BLE001
        pass


def _emit_trailing_sessions() -> None:
    global _events_only_last, _events_only_trailing
    with _events_only_lock:
        _events_only_trailing = False
        _events_only_last = time.monotonic()
    _emit_resource("sessions")


def _sessions_changed_by_events() -> None:
    """Coalesce events-only invalidations; the last one in a burst still lands."""
    global _events_only_last, _events_only_trailing
    from app.core.global_events import global_events
    with _events_only_lock:
        wait = _events_only_last + EVENTS_ONLY_INVALIDATION_SECONDS - time.monotonic()
        if wait <= 0:
            _events_only_last = time.monotonic()
        elif _events_only_trailing:
            return
        else:
            _events_only_trailing = True
    if wait <= 0:
        _emit_resource("sessions")
        return
    loop = getattr(global_events, "_loop", None)
    try:
        loop.call_soon_threadsafe(loop.call_later, wait, _emit_trailing_sessions)
    except Exception:  # noqa: BLE001 - no loop to defer on: do not drop the change
        _emit_trailing_sessions()


def _dismiss_settled(touched):
    """A settle that arrived by replication dismisses the owner's waits, on the app loop.

    Returns the scheduled future, or None when nothing was settled or no app
    loop runs (the two-worker test harness awaits it).
    """
    from app.core.global_events import global_events
    settled_ids = [r for c, r, op in touched if c == "session_active" and op == "upsert"]
    if not settled_ids:
        return None
    loop = getattr(global_events, "_loop", None)
    if not loop or loop.is_closed():
        return None
    from app.network.session_active import dismiss_replicated
    return asyncio.run_coroutine_threadsafe(dismiss_replicated(settled_ids), loop)


def _on_applied(touched) -> None:
    """Remote records landed: tell connected UIs so they refresh, and materialize side effects."""
    from app.core.global_events import global_events
    resources = set()
    session_sources = set()
    observation_keys = {r for c, r, op in touched if c == "system_settings"
                        and r.startswith("provider_observation:") and op == "upsert"}
    if observation_keys:
        loop = getattr(global_events, "_loop", None)
        if loop and not loop.is_closed():
            from app.core.provider_observations import import_keys
            asyncio.run_coroutine_threadsafe(run_sync(import_keys, observation_keys), loop)
    if any(c == "provider_billing" and op == "upsert" for c, r, op in touched):
        # Applied notifications run after commit, including bootstrap imports.
        # Hop from the sync/DB thread to the app loop; never poll under its locks.
        loop = getattr(global_events, "_loop", None)
        if loop and not loop.is_closed():
            from app.core.provider_usage import provider_usage_monitor
            loop.call_soon_threadsafe(provider_usage_monitor.request_network_refresh)
    if any(c == "model_providers" and op == "delete" for c, r, op in touched):
        # A provider deleted on another worker: an Antigravity row's sign-in
        # here (pending sign-ins, private home) goes with it.
        loop = getattr(global_events, "_loop", None)
        if loop and not loop.is_closed():
            from app.core import antigravity
            asyncio.run_coroutine_threadsafe(antigravity.prune_orphan_homes(), loop)
    changed_providers = [r for c, r, op in touched if c == "model_providers"]
    if changed_providers:
        # Turned off, deleted or given a new key on another worker: an
        # Antigravity agent running here for that row ends now.
        loop = getattr(global_events, "_loop", None)
        if loop and not loop.is_closed():
            from app.core import antigravity
            asyncio.run_coroutine_threadsafe(antigravity.reconcile_agents(changed_providers), loop)
    if any(collection == "membership" for collection, _record, _op in touched):
        request_connector_reconcile()
    connector_ids = [r for c, r, _op in touched if c == "connectors"]
    if connector_ids:
        # A move, a switch on or off, a delete or a config edit made on
        # another worker (``start_connector`` replaces a client whose row's
        # config differs from the one it started with).
        request_connector_reconcile(connector_ids)
    _dismiss_settled(touched)
    from app.core import vault_store
    vault_keys = [r for c, r, _ in touched if c == "system_settings" and r.startswith(vault_store.SYNCED_PREFIXES)]
    if vault_keys:
        # Saved Vault sign-ins added, changed or removed on another worker:
        # grants built here on one that changed end, and open Vault lists refresh.
        try:
            from app.core import vault_access
            vault_access.saved_changed_elsewhere(vault_keys)
        except Exception:  # noqa: BLE001
            logger.warning("Applying Vault changes from another worker failed", exc_info=True)
        resources.add("vault")
    memory_ids = [r for c, r, _ in touched if c == "memory"]
    plugin_ids = [r for c, r, _ in touched if c == "plugins_desired"]
    if memory_ids:
        try:
            from app.network import memory_records
            memory_records.apply_to_files(memory_ids)
        except Exception:  # noqa: BLE001
            logger.warning("Applying memory records failed", exc_info=True)
    if plugin_ids:
        try:
            from app.network import plugins_sync
            plugins_sync.apply_desired(plugin_ids)
        except Exception:  # noqa: BLE001
            logger.warning("Applying plugin state failed", exc_info=True)
    from app.core.owner_compat import OWNER_COLLECTION

    if any(c == OWNER_COLLECTION for c, _r, _o in touched):
        try:
            from app.core import owner_services
            owner_services.on_network_applied(touched)
        except Exception:  # noqa: BLE001
            logger.warning("Applying assistant state failed", exc_info=True)
    if any(c == "usage_snapshots" for c, _r, _o in touched):
        # A peer's Claude usage row landed: open usage panels show it now
        # instead of on their next poll.
        loop = getattr(global_events, "_loop", None)
        if loop and not loop.is_closed():
            from app.core.usage_limits import usage_limits_monitor
            asyncio.run_coroutine_threadsafe(usage_limits_monitor.peer_changed_and_broadcast(), loop)
    presence_ids = [r for c, r, _ in touched if c == "presence"]
    if presence_ids:
        try:
            _adopt_presence_endpoints(presence_ids)
        except Exception:  # noqa: BLE001
            logger.warning("Applying peer addresses failed", exc_info=True)
    for collection, record_id, _op in touched:
        coll = policy.COLLECTIONS.get(collection)
        if collection == "user_preferences":
            try:
                user_type, user_id, key = coll.key_values(record_id)
                if user_id == policy.OWNER_PLACEHOLDER:
                    from app.core import owner_auth
                    user_id = owner_auth.preference_identity()
                global_events.preference_changed(user_type, user_id, key)
            except Exception:  # noqa: BLE001
                pass
            continue
        if collection == "system_settings":
            database.invalidate_system_setting_memo(record_id)
            if record_id in ("claude_auth_selection", "claude_subscription_selection"):
                from app.core import claude_cli_models, claude_cli_status

                claude_cli_status.invalidate()
                loop = getattr(global_events, "_loop", None)
                if loop and not loop.is_closed():
                    loop.call_soon_threadsafe(claude_cli_models.refresh_soon)
            from app.core import owner_agent
            if record_id.startswith(owner_agent.DIRECTORY_PREFIX):
                resources.add(owner_agent.RESOURCE)
            if record_id == "global_away_mode":
                resources.add("away_mode")
                loop = getattr(global_events, "_loop", None)
                if loop and not loop.is_closed():
                    from app.core.global_away_mode import release_if_enabled
                    # Post-commit: never wait for questions/approvals under sync locks.
                    asyncio.run_coroutine_threadsafe(release_if_enabled(), loop)
            if record_id == "allow_updates":
                from app.core.application_updates import mirror_policy
                mirror_policy()
        if coll is not None and coll.resource:
            resources.add(coll.resource)
            if coll.resource == "sessions":
                session_sources.add(collection)
        if collection in ("membership", "presence"):
            resources.update(("network", "sessions"))
            session_sources.add(collection)
    if any(c == "pending_interactions" for c, _r, _o in touched):
        # A prompt row (question or approval) landed, changed or was removed.
        # A chat that is open here re-reads its prompts on this signal: the
        # row and the session event that announces it sync separately, so the
        # read the event triggers can run before the row exists here.
        resources.add(PROMPTS_RESOURCE)
    if session_sources == {"session_events"}:
        resources.discard("sessions")
        _sessions_changed_by_events()
    for resource in resources:
        _emit_resource(resource)


async def start() -> List[asyncio.Task]:
    from app.network import transport, enrollment, hub, queue_sync
    from app.core import managed_connection, sync_engine
    global _unsubscribe_applied, _refused_loop
    with _reconcile_guard:
        _refused_loop = None  # a stop() earlier in this process refused them
    if engine.context() is not None:
        try:
            # Credential storage is unlocked by now (main.lifespan) and no loop
            # below has published presence or applied a peer op yet: prove
            # upgrade baselines while nested secrets decrypt and the quorum
            # is still the one they were signed under (#1605).
            engine.backfill_quorum_baselines()
        except Exception:  # noqa: BLE001 - unproven rows are kept, as before
            logger.warning("Could not backfill quorum-free sync baselines", exc_info=True)
    # One subscription per lifecycle: stop() (or a failed start) removes it,
    # and a start without a stop replaces it, so applies are never delivered
    # twice (#2097).
    _drop_applied_subscription()
    _unsubscribe_applied = engine.on_applied(_on_applied)
    try:
        _tasks[:] = transport.start()
        enrollment.resume_enrollment()
    except BaseException:
        _drop_applied_subscription()
        raise
    # A changed queue of waiting messages is announced to the other workers.
    sync_engine.set_queue_listener(queue_sync.announce_soon)
    try:
        _tasks.extend(hub.start())
    except Exception:  # noqa: BLE001
        logger.debug("Hub feed not started", exc_info=True)
    # Account connectivity is enrollment infrastructure, not workload execution.
    # It must run before approval, including when approval arrives after boot.
    _tasks.append(asyncio.create_task(managed_connection.supervise(), name="managed-account-connection"))
    # Off the loop: records committed before a crash were never written to the files.
    _tasks.append(asyncio.create_task(reconcile_memory(), name="memory-reconcile"))
    return list(_tasks)


async def reconcile_memory() -> None:
    """Write memory records committed before a crash, which no notice will announce again."""
    try:
        from app.network import memory_records
        await run_sync(memory_records.reconcile_files)
    except Exception:  # noqa: BLE001 - still owed: the next publish pass retries
        logger.warning("Reconciling memory records failed", exc_info=True)


def _drop_applied_subscription() -> None:
    global _unsubscribe_applied
    unsubscribe, _unsubscribe_applied = _unsubscribe_applied, None
    if unsubscribe is not None:
        unsubscribe()


async def stop() -> None:
    from app.core import sync_engine
    from app.network import queue_sync, transport, hub, startup_sync
    _drop_applied_subscription()
    # First: a chat ending during shutdown must not start new announcements.
    sync_engine.set_queue_listener(None)
    await queue_sync.stop()
    # Connector clients themselves stop in ``connector_manager.shutdown_all``
    # (app shutdown); this only ends the reconciles that hand out RUN/STOP.
    await _settle_reconciles()
    await startup_sync.stop()
    await transport.stop()
    try:
        await hub.stop()
    except Exception:  # noqa: BLE001
        pass
    for task in _tasks:
        task.cancel()
    await asyncio.gather(*_tasks, return_exceptions=True)
    _tasks.clear()
