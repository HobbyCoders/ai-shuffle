"""
Application startup and shutdown orchestration.

Extracts initialization phases from the main lifespan function
into focused, testable functions.
"""

import asyncio
import logging
import os
import subprocess
import sys
import time
from typing import List, Optional

from app.core.config import settings, ensure_directories, load_workspace_from_database
from app.db import database
from app.db.async_database import run_sync
from app.db.database import init_database
from app.core.profiles import run_migrations
from app.core.auth import auth_service
from app.core import encryption

logger = logging.getLogger(__name__)


PR_SET_DUMPABLE = 4
PR_SET_THP_DISABLE = 41


def process_age_ms() -> float | None:
    """Milliseconds since this process was spawned (Linux), else None."""
    try:
        with open("/proc/self/stat", encoding="ascii") as handle:
            # Field 22 (starttime, clock ticks since boot) follows the ")"-ended name.
            started = int(handle.read().rsplit(")", 1)[1].split()[19])
        with open("/proc/uptime", encoding="ascii") as handle:
            uptime = float(handle.read().split()[0])
        return max(0.0, (uptime - started / os.sysconf("SC_CLK_TCK")) * 1000)
    except (OSError, ValueError, IndexError):
        return None


class StartupClock:
    """Wall-clock phases of one app start, logged once as ``perf.app_startup``.

    Content-free: phase names and milliseconds only. ``spawn_to_lifespan_ms``
    covers interpreter start and importing ``app.main`` (Linux only).
    """

    def __init__(self, clock=time.perf_counter):
        self._clock = clock
        self._start = self._last = clock()
        self._spawn_ms = process_age_ms()
        self.phases: list[tuple[str, float]] = []

    def mark(self, phase: str) -> None:
        now = self._clock()
        self.phases.append((phase, (now - self._last) * 1000))
        self._last = now

    def line(self) -> str:
        total = (self._last - self._start) * 1000
        spawn = "" if self._spawn_ms is None else f" spawn_to_lifespan_ms={self._spawn_ms:.0f}"
        phases = " ".join(f"{name}={ms:.0f}" for name, ms in self.phases)
        return f"perf.app_startup lifespan_ms={total:.0f}{spawn} modules={len(sys.modules)} {phases}"

    def log(self) -> None:
        logger.info(self.line())


def harden_process_introspection(*, force: bool = False) -> bool:
    """Make this process non-dumpable on Linux; True when it now is.

    Every model-run child (code-mode kernel, hooks, the CLI, MCP servers) runs
    as the app's uid, and a same-uid process may read ``/proc/<pid>/environ``,
    ``maps`` and ``mem`` of a dumpable one, so scrubbing secrets out of the
    children's own environment would not keep the app's start-up secrets from
    them. ``prctl(PR_SET_DUMPABLE, 0)`` restricts those files to root. Children
    are unaffected: ``execve`` makes them dumpable again. Best effort: a
    failure is logged once and startup continues. ``ALLOW_PROCESS_INTROSPECTION
    =true`` skips it, keeping core dumps and same-uid debugging.

    Under the test suite (``TESTING=1``) it is skipped too: tests that run the
    app lifespan would otherwise make the pytest process itself non-dumpable
    for the rest of the session (no ``py-spy dump`` of a hung worker, no
    reading its own ``/proc/self/io`` or ``environ``). ``force=True`` applies
    it anyway, for the test that checks the hardening.
    """
    if not sys.platform.startswith("linux"):
        return False
    if not force and os.environ.get("TESTING") == "1":
        logger.debug("TESTING=1: the process stays dumpable")
        return False
    if settings.allow_process_introspection:
        logger.info("ALLOW_PROCESS_INTROSPECTION is set: this process stays dumpable")
        return False
    try:
        import ctypes
        import ctypes.util

        libc = ctypes.CDLL(ctypes.util.find_library("c") or None, use_errno=True)
        if libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "prctl(PR_SET_DUMPABLE, 0) failed")
    except Exception as exc:
        logger.warning(
            "Could not mark the app process non-dumpable (%s); same-uid child "
            "processes can read its /proc environ", exc,
        )
        return False
    return True


def disable_huge_pages() -> bool:
    """Keep this process and what it starts on ordinary 4 KB pages: on any Linux,
    container or not. Other systems have no such setting, and nothing happens there.

    With the host's transparent huge pages on "always", the kernel rebuilds 2 MB
    pages out of the memory a trim just gave back, so the resident size returns
    within minutes. The container supervisor does the same for PostgreSQL and
    Chromium (docker/container_runtime.py), but only a container restart replaces
    it; an app update starts here. Best effort. Skipped under the test suite, as
    :func:`harden_process_introspection` is.
    """
    if not sys.platform.startswith("linux") or os.environ.get("TESTING") == "1":
        return False
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(PR_SET_THP_DISABLE, 1, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "prctl(PR_SET_THP_DISABLE, 1) failed")
    except Exception as exc:  # noqa: BLE001 - never fails a start
        logger.info("Transparent huge pages stay on for this process (%s)", exc)
        return False
    return True


def _reject_legacy_sqlite() -> None:
    """Never import, rename, or ignore an old database during managed startup."""
    sqlite_path = settings.db_path
    if sqlite_path.exists() or sqlite_path.is_symlink():
        raise RuntimeError(
            "Legacy SQLite data detected. Startup is stopped without modifying it; "
            "explicit offline migration is required."
        )

def _backfill_attachment_data() -> None:
    """Copy local attachment files into the shared database (idempotent).

    Older attachments stored their bytes only on the uploading machine's disk.
    For any attachment whose ``data`` column is still empty, read the local
    cache file (if present on this machine) and store its bytes so installs
    sharing the database can serve it. Attachments whose file lives on another
    machine are skipped here and get picked up when that machine starts.
    """
    from app.core.note_files import read_attachment_bytes

    try:
        missing = database.get_attachments_missing_data()
    except Exception:
        logger.exception("Failed to query attachments needing byte backfill")
        return

    if not missing:
        return

    backfilled = 0
    for att in missing:
        data = read_attachment_bytes(att["file_path"])
        if data is None:
            continue  # File not on this machine; another install may hold it.
        try:
            database.set_note_attachment_data(att["id"], data)
            backfilled += 1
        except Exception:
            logger.exception("Failed to backfill attachment %s into database", att["id"])

    if backfilled:
        logger.info(f"Backfilled {backfilled} note attachment(s) into the shared database")


def _adopt_orphaned_instance_data() -> None:
    """Re-parent projects and sessions orphaned by Docker container ID changes.

    Before the fix, effective_instance_id fell back to socket.gethostname(),
    which in Docker equals the container ID — a random hex string that changes
    on every rebuild. This left data tagged with the old container ID invisible.

    This function finds instance_ids that look like Docker container hex IDs
    (12-char hex strings) and re-assigns them to the current stable instance_id.
    It only touches hex-looking IDs to avoid clobbering data from legitimately
    separate named instances.

    Runs synchronously at boot, before the server accepts traffic, so it stays
    ONE round trip: the two ``SELECT DISTINCT instance_id`` scans are unioned
    into a single statement, and both columns are indexed
    (``idx_projects_instance`` / ``idx_sessions_instance``) so each side is an
    index scan rather than a sequential scan of the table.
    """
    import re
    from app.db.base import get_db

    current_id = settings.effective_instance_id

    # Docker container IDs/hostnames are 12-char lowercase hex strings.
    # Real user-set instance_ids (like "ai-shuffle") won't match this.
    _DOCKER_HEX_RE = re.compile(r'^[0-9a-f]{12}$')

    try:
        with get_db() as conn:
            cursor = conn.cursor()

            # Candidate orphan instance_ids from BOTH tables in one statement
            # (UNION already deduplicates).
            cursor.execute(
                "SELECT instance_id FROM projects "
                "WHERE instance_id IS NOT NULL AND instance_id != %s "
                "UNION "
                "SELECT instance_id FROM sessions "
                "WHERE instance_id IS NOT NULL AND instance_id != %s",
                (current_id, current_id),
            )
            orphan_ids = []
            for row in cursor.fetchall():
                value = row["instance_id"] if isinstance(row, dict) else row[0]
                if value and _DOCKER_HEX_RE.match(value):
                    orphan_ids.append(value)

            if not orphan_ids:
                return

            # Re-parent orphaned projects
            for oid in orphan_ids:
                cursor.execute(
                    "UPDATE projects SET instance_id = %s WHERE instance_id = %s",
                    (current_id, oid)
                )
                proj_count = cursor.rowcount
                cursor.execute(
                    "UPDATE sessions SET instance_id = %s WHERE instance_id = %s",
                    (current_id, oid)
                )
                sess_count = cursor.rowcount
                if proj_count or sess_count:
                    logger.info(
                        f"Adopted orphaned data from container '{oid}': "
                        f"{proj_count} projects, {sess_count} sessions"
                    )

            conn.commit()
    except Exception as e:
        logger.warning(f"Orphaned instance data adoption failed (non-fatal): {e}")


def propagate_child_priority() -> None:
    """Make ``child_process_nice`` govern fluid's Bash as well as Monitor.

    fluid's Bash runs in this process and reads ``FLUID_CHILD_NICE`` from the
    environment on each spawn, so the setting is copied there. The app's
    value replaces one an operator put in ``FLUID_CHILD_NICE`` directly, so
    both tools always use the same priority.
    """
    from app.core.process_tree import child_nice
    from fluid.tools.priority import CHILD_NICE_ENV

    os.environ[CHILD_NICE_ENV] = str(child_nice())


def init_core() -> None:
    """Phase 1: Initialize core infrastructure (directories, database, encryption)."""
    propagate_child_priority()
    _reject_legacy_sqlite()
    ensure_directories()

    # Initialize PostgreSQL connection pool
    from app.db.base import init_pool
    init_pool(
        min_conn=settings.db_pool_min,
        max_conn=settings.db_pool_max,
    )

    # One worker at a time from here to the end of seeding: two workers
    # booting on one database would otherwise race the seeds below.
    with database.boot_init_lock():
        # Before anything alters or fills a table that a killed process was
        # rebuilding: until this ran, every write to it is written twice.
        try:
            from app.db import table_rebuild
            table_rebuild.clean_up()
        except Exception:  # noqa: BLE001 - maintenance tries again; the app works meanwhile
            logger.warning("Could not check for an unfinished table rebuild", exc_info=True)
        init_database()
        try:
            from app.db.sql_timeouts import autovacuum_writes_soon
            with database.get_db() as conn:
                autovacuum_writes_soon(conn.cursor())
        except Exception:  # noqa: BLE001 - only the file cache has more to hold then
            logger.warning("Could not make autovacuum write out its changes soon", exc_info=True)
        # Publisher sender keys belong only in the account-hub relay. Run on
        # every boot, even when schema migrations have already been applied.
        database.delete_system_setting("fcm_service_account")
        run_migrations()

        from app.db import crash_marker, mobile_tools, mobile_tool_identity, remote_tasks
        mobile_tools.init_schema()
        mobile_tool_identity.init_schema()
        remote_tasks.init_schema()
        with database.get_db() as conn:
            crash_marker.install(conn)

        # Adopt orphaned projects/sessions from previous Docker containers.
        # Before this fix, instance_id fell back to socket.gethostname() which
        # returns the Docker container ID — a value that changes on every rebuild.
        # This left projects and sessions invisible after a rebuild.
        _adopt_orphaned_instance_data()

        # Materialize notes as physical markdown files
        from app.core.note_files import materialize_all_notes, get_notes_dir
        notes_dir = get_notes_dir()
        unmaterialized = database.get_notes_without_file_path()
        if unmaterialized:
            logger.info(f"Materializing {len(unmaterialized)} notes as markdown files...")
            path_updates = materialize_all_notes(unmaterialized)
            database.bulk_update_note_file_paths(path_updates)
            logger.info(f"Materialized {len(path_updates)} note files to {notes_dir}")

        # Backfill attachment bytes into the shared database. Attachments uploaded
        # before bytes were stored in the DB only exist on the machine that uploaded
        # them; this pass copies any local file into the DB so installs sharing the
        # database can serve it. Runs on every machine — whichever holds the file
        # wins, and missing files are simply skipped.
        _backfill_attachment_data()

        # Seed built-in subagents
        from app.core.builtin_subagents import seed_builtin_subagents
        seed_results = seed_builtin_subagents()
        created = [k for k, v in seed_results.items() if v == "created"]
        promoted = [k for k, v in seed_results.items() if v == "promoted"]
        if created:
            logger.info(f"Created built-in subagents: {', '.join(created)}")
        if promoted:
            logger.info(f"Promoted to built-in subagents: {', '.join(promoted)}")

        # Retire the chat-history-summarizer builtin (superseded by fluid's
        # session-search tool). Seeding does not prune removed builtins, so
        # drop the stale row explicitly — once; later boots find nothing.
        from app.core.builtin_subagents import get_builtin_subagent_ids
        if "chat-history-summarizer" not in get_builtin_subagent_ids():
            if database.delete_subagent("chat-history-summarizer"):
                logger.info("Removed retired built-in subagent: chat-history-summarizer")


def init_encryption_and_sessions() -> None:
    """Phase 2: Initialize encryption key and manage sessions."""
    if encryption.initialize_server_key(database):
        logger.info("Credential storage initialized from private server key custody")
        try:
            # Saved Vault sign-ins used to stay on the worker that saved them.
            # Sync starts after this phase, so it sees them already moved.
            from app.core import vault_store
            moved = vault_store.adopt_local_entries()
            if moved:
                logger.info("Moved %d saved Vault sign-in(s) into the Vault that syncs across workers", moved)
        except Exception as exc:  # noqa: BLE001 - never block boot; the next start tries again
            # The type only: a storage error can quote the row it failed on.
            logger.warning("Could not move this worker's saved Vault sign-ins into the synced Vault: %s",
                           type(exc).__name__)
    else:
        # Keep the local UI available for an honest recovery status. Auth and
        # secret writers must fail closed; sign-in cannot unlock server custody.
        logger.error("Credential storage requires local recovery (%s). Run python -m scripts.credential_keys --help",
                     encryption.credential_key_status()['state'])


def init_workspace() -> None:
    """Phase 3: Configure and verify workspace directory."""
    load_workspace_from_database()
    settings.effective_workspace_dir.mkdir(parents=True, exist_ok=True)
    # Docker replaces the home directory independently of the worker data.
    # Restore Git defaults before any clone, agent or scheduled job can run.
    from app.core.git_integration import git_integration
    try:
        git_integration.restore_includes()
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError) as exc:
        logger.warning("Could not restore worker Git configuration (%s)", type(exc).__name__)
    # Legacy workspace-relative checkout rows can only be resolved now that the
    # workspace folder is known; repair them before anything reads checkouts.
    try:
        from app.db import checkouts
        repaired = checkouts.repair_relative_checkout_paths(
            settings.effective_instance_id, settings.effective_workspace_dir)
        if repaired["deleted"] or repaired["rewritten"]:
            logger.info("Repaired legacy relative checkout rows: %s", repaired)
    except Exception:  # noqa: BLE001 - a repair must never block boot
        logger.warning("Legacy checkout row repair failed", exc_info=True)


def check_prerequisites() -> None:
    """Phase 4: Verify external dependencies are available."""
    # Ask the CLI itself (`claude auth status`); this also warms the probe
    # cache that /health and the runner capabilities read.
    import os
    from pathlib import Path
    from app.core import claude_cli_status, claude_subscriptions
    native_bin = str(Path.home() / ".local" / "bin")
    if native_bin not in os.environ.get("PATH", "").split(os.pathsep):
        os.environ["PATH"] = native_bin + os.pathsep + os.environ.get("PATH", "")
    # Re-link saved subscription sign-in folders before the first probe uses one.
    claude_subscriptions.repair_on_startup()
    cli = claude_cli_status.get_status(force=True)
    if cli.signed_in:
        logger.info("Claude Code CLI %s: signed in", cli.cli_version or "")
        # The picker's model list: asked of the CLI without a prompt when none
        # is saved yet or the CLI was updated. Off the startup path.
        import threading
        from app.core import claude_cli_models
        threading.Thread(target=claude_cli_models.refresh_if_stale, args=(cli.cli_version,),
                         name="claude-cli-models-startup", daemon=True).start()
    elif cli.installed:
        # Claude is one provider among several: not signed in is information.
        # Whether any agent can run is logged by the credential gate below.
        logger.info("Claude Code CLI: not signed in. Claude subscription runs need a sign-in "
                    "(Settings > Providers > Claude, or `claude auth login` on this worker)")
    else:
        logger.info("Claude Code CLI: %s", cli.error or "not installed")
    from app.core import claude_cli_install, claude_relogin_notice
    # A worker start never installs, updates or removes Claude Code or
    # Antigravity: only the owner does, in Settings > Providers or outside the
    # app. Never fatal: a worker that cannot write the file still boots.
    try:
        claude_cli_install.retire_keep_installed()
    except Exception:
        logger.warning("Could not turn off the start-time Claude Code install of older "
                       "Docker images", exc_info=True)
    # Ask whether a newer Claude Code exists (a version number, nothing more).
    # Never fatal, never awaited: the answer becomes a notice in the app.
    try:
        if claude_cli_install.check_on_startup(cli):
            logger.info("Claude Code CLI: checking for an update")
    except Exception:
        logger.warning("Could not check for a Claude Code update", exc_info=True)
    # The same for Antigravity: a background task on the loop.
    try:
        from app.core import antigravity
        if antigravity.check_on_startup():
            logger.info("Antigravity: checking for an update")
    except Exception:
        logger.warning("Could not check for an Antigravity update", exc_info=True)
    claude_relogin_notice.mark_if_needed()

    # Record the Claude Code auth mode once for an install that has none, so a
    # later change in credentials can never switch it silently.
    from app.core import claude_auth_mode
    try:
        mode = claude_auth_mode.ensure_mode_recorded(cli.signed_in)
        logger.info("Claude Code auth mode: %s", mode)
    except Exception:
        logger.warning("Could not record the Claude Code auth mode", exc_info=True)

    # The one credential gate: the license plus at least one usable agent
    # provider (Claude or any other). With no provider at all the worker stays
    # in a blocking setup state. A Claude turn with no Claude credential is
    # still refused on its own; nothing falls back to another credential.
    from app.core import credential_gate
    credential_gate.record_startup(cli)

    if auth_service.is_setup_required():
        logger.info("Local setup required - visit /setup on this computer or your LAN")
    else:
        logger.info("Local installation configured; account sign-in is optional for remote access")

    _check_browser_mcp_prereqs()
    _warn_removed_env_vars()


def _warn_removed_env_vars() -> None:
    """Log names (never values) of removed application environment flags."""
    import os

    for removed in ("SESSION_STORE_MODE",):
        if os.environ.get(removed):
            logger.warning(
                "%s is set but no longer read — the flag was removed. "
                "Remove it from your environment/.env.", removed
            )


def _check_browser_mcp_prereqs() -> None:
    """Log guidance (non-fatally) about the ``browser`` built-in.

    The browser built-in is a spawned STDIO MCP server that attaches to the
    supervised browser over CDP (``CHROME_CDP_PORT``, default 9221). What it
    CANNOT do on its own is provide that running browser — so we just remind
    operators that a supervised browser must be up. This is a guidance log
    only; it never blocks startup.
    """
    try:
        if not settings.start_chrome:
            logger.info(
                "Browser automation is DISABLED (START_CHROME=0): no Chromium is "
                "launched and sessions do not receive the 'browser' MCP server."
            )
            return
        logger.info(
            "Browser automation is ENABLED (sessions spawn the 'browser' MCP "
            "server, exposing mcp__browser__* tools). Requires a supervised "
            "Chromium reachable over CDP (CHROME_CDP_PORT, default 9221)."
        )

        # Native Chrome is demand-started by browser_runtime.Runtime._connect
        # for both panel and agent use. Startup alone must not create a browser;
        # once started, it stays supervised while sessions may own pages.
        # A browser that outlived the previous app may still hold its tabs.
        from app.core.browser_runtime import reclaim_pages
        reclaim_pages()
    except Exception:
        # Never let a best-effort prereq check break startup.
        logger.debug("Browser MCP prereq check skipped", exc_info=True)


async def start_services() -> None:
    """Phase 5: Start async services (connectors, automations, catalog)."""
    from app.core.global_events import global_events
    global_events.start()
    from app.core import composer_suggestions
    composer_suggestions.start()
    from app.core.connectors.manager import connector_manager
    connector_manager.reopen()  # a previous shutdown in this process refused starts
    await connector_manager.start_all()
    connector_manager.start_event_relay()

    from app.core.automation_manager import automation_manager
    await automation_manager.start()

    from app.core import action_executors
    action_executors.register_all()  # Before the loop's first agent-actions pass.
    from app.core.watch_manager import watch_manager

    await watch_manager.start()

    from app.core.pr_watch import pr_watch_manager

    await pr_watch_manager.start()

    from app.core.google_workspace import backend as google_mail_backend

    google_mail_backend.start()
    # Registers the mail.send / mail.reply executors through Google's servers.
    from app.core.google_workspace import send as _google_send  # noqa: F401

    from app.services.fal_catalog import FILE_NAME, catalog_service
    # Reads the whole catalog file; keep it off the loop so boot does not stall
    # the first requests.
    await run_sync(catalog_service.start, settings.effective_data_dir / FILE_NAME)
    catalog_service.warm()

    from app.services.model_prices import model_prices
    model_prices.start()

    # Guaranteed terminal notification (lifecycle batch, item 4b): register the
    # chat layer's callback ONCE so every error/killed transition of a parent's
    # own background work surfaces a durable terminal chip (and, when a live
    # client exists, one consolidated unpark) — even on kill paths with no
    # reader (force-eviction reaps, ghost reaps, pool teardown).
    from app.api.chat_ws_handler import register_terminal_notification_callback
    register_terminal_notification_callback()


def report_nested_projects() -> int:
    """Warn about each project whose folder sits inside another Git repository.

    Create and update refuse such folders; projects added before that rule are
    reported here and never changed. Returns how many were found.
    """
    from pathlib import Path
    from app.core.project_utils import enclosing_repo_root, get_project_working_dir

    nested = 0
    for project in database.get_all_projects():
        try:
            path = get_project_working_dir(project)
            root = enclosing_repo_root(path) if Path(path).is_dir() else None
        except Exception:  # noqa: BLE001 — one bad row must not stop the report
            logger.debug("Nested-project check failed for %s", project.get("id"), exc_info=True)
            continue
        if root:
            nested += 1
            logger.warning(
                "Project %s (%s) is inside the Git repository at %s. Projects must be a "
                "repository root; add %s as a project instead. The existing project was not changed.",
                project.get("id"), path, root, root,
            )
    return nested


def _no_foreground_turn() -> bool:
    """Background index work waits for running turns."""
    from app.core import streaming_status

    return not streaming_status.has_any_active_run()


def start_background_tasks() -> List[asyncio.Task]:
    """Phase 6: Start periodic background tasks. Returns tasks for shutdown cancellation."""
    tasks = []

    from app.core.worktree_reclaim import periodic_reclaim

    tasks.append(asyncio.create_task(periodic_reclaim(), name="checkout-reclaim"))

    async def _report_nested_projects_once():
        """One pass after start-up, off the loop: Git runs once per project."""
        try:
            await asyncio.sleep(20)
            await asyncio.to_thread(report_nested_projects)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Nested-project report failed: {e}")

    tasks.append(asyncio.create_task(_report_nested_projects_once()))

    async def _periodic_session_cleanup():
        """Background task: purge expired sessions every hour."""
        while True:
            try:
                await asyncio.sleep(3600)  # 1 hour
                _cleanup_start = time.monotonic()
                from app.db.async_database import run_maintenance
                await run_maintenance(database.cleanup_expired_sessions)
                _cleanup_elapsed = time.monotonic() - _cleanup_start
                logger.info(f"Periodic session cleanup completed in {_cleanup_elapsed:.2f}s")
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Periodic session cleanup failed: {e}")

    tasks.append(asyncio.create_task(_periodic_session_cleanup()))
    logger.info("Periodic session cleanup task started (every 1 hour)")

    async def _periodic_requested_retention():
        from app.db.error_logs import prune_requested_errors
        from app.db.mobile_tools import purge_requested_commands, _PURGE_INTERVAL_S
        from app.db.async_database import run_maintenance
        from app.db.fluid_events import record_running_time
        await asyncio.sleep(300)
        while True:
            try:
                await run_maintenance(record_running_time)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("Could not record running time for event packing", exc_info=True)
            try:
                await run_maintenance(prune_requested_errors)
                await run_maintenance(purge_requested_commands)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("Requested retention failed", exc_info=True)
            await asyncio.sleep(_PURGE_INTERVAL_S)

    tasks.append(asyncio.create_task(_periodic_requested_retention()))

    async def _periodic_db_maintenance():
        """Background task: database maintenance every 4 hours."""
        from app.core import streaming_status

        # Run once on startup after a short delay (catch up after long uptime).
        await asyncio.sleep(30)
        while True:
            try:
                # Skip VACUUM if any session is actively streaming — VACUUM
                # acquires an exclusive lock that would block all DB reads/writes
                # for potentially several seconds on large databases. Busy truth
                # comes from the durable runs table (lease-valid active runs).
                has_streaming = await asyncio.to_thread(
                    streaming_status.has_any_active_run
                )
                _maint_start = time.monotonic()
                from app.db.async_database import run_maintenance
                result = await run_maintenance(
                    database.run_database_maintenance,
                    skip_vacuum=has_streaming,
                )
                _maint_elapsed = time.monotonic() - _maint_start
                logger.info(f"Database maintenance completed in {_maint_elapsed:.2f}s: {result}")
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Database maintenance failed: {e}")
            await asyncio.sleep(4 * 3600)  # 4 hours

    tasks.append(asyncio.create_task(_periodic_db_maintenance()))
    logger.info("Database maintenance task started (every 4 hours, first run in 30s)")

    async def _project_remote_reconcile():
        """Apply repository changes made while this worker was offline: a
        project pointed at another repository (or a duplicate merged into
        one) reaches this worker as a synced row; this points its own copy at
        it. Two small reads when nothing is pending."""
        from app.core.project_remote import reconcile_soon

        await asyncio.sleep(60)
        while True:
            reconcile_soon()
            await asyncio.sleep(120)

    tasks.append(asyncio.create_task(_project_remote_reconcile()))

    async def _session_recall_backfill():
        """Install and backfill SessionSearch's text projection in short
        batches off the event loop, then keep checking it every minute: rows
        too long for a user's write to index are cut into pieces, and a
        dropped object is reinstalled (and every source copied again)."""
        from app.db import session_recall

        await asyncio.sleep(45)
        while True:
            try:
                ready = await asyncio.to_thread(
                    session_recall.run_backfill, can_work=_no_foreground_turn,
                )
                from app.db import history_indexing, recall_index_retirement, search_index, sync_record_index
                await asyncio.to_thread(sync_record_index.run_pass)
                await asyncio.to_thread(search_index.run_pass)
                if ready:
                    await asyncio.to_thread(recall_index_retirement.run_pass)
                history_ready = await asyncio.to_thread(
                    history_indexing.run_pass, can_work=_no_foreground_turn,
                )
                # Waiting on a foreground turn should not spin the checks above.
                await asyncio.sleep(1 if not ready else 60 if history_ready else 5)
            except asyncio.CancelledError:
                break
            except Exception as e:  # noqa: BLE001 — recall keeps its legacy queries
                logger.warning(f"SessionSearch projection backfill paused: {e}")
                await asyncio.sleep(600)

    tasks.append(asyncio.create_task(_session_recall_backfill()))

    notes_interval = settings.notes_sync_interval_seconds
    if notes_interval and notes_interval > 0:
        async def _periodic_notes_sync():
            """Background task: reconcile note .md files with the shared DB.

            Notes are materialized to per-install local files for the agent to
            edit; nothing else actively pushes those direct file edits back to
            the shared database (or pulls another install's DB changes down to
            local files). This worker closes that loop in both directions so an
            edit made anywhere — agent, SSH/SMB, or a peer install — converges
            everywhere without anyone opening the note in the UI.
            """
            from app.core import notes_sync

            # Let startup materialization finish first.
            await asyncio.sleep(10)
            while True:
                try:
                    await asyncio.to_thread(notes_sync.sync_notes_once)
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"Periodic notes sync failed: {e}")
                try:
                    await asyncio.sleep(notes_interval)
                except asyncio.CancelledError:
                    break

        tasks.append(asyncio.create_task(_periodic_notes_sync()))
        logger.info(
            f"Notes disk-sync task started (every {notes_interval}s, first run in 10s)"
        )

    codex_refresh_interval = settings.codex_token_refresh_interval_seconds
    if codex_refresh_interval and codex_refresh_interval > 0:
        async def _periodic_codex_token_refresh():
            """Background task: refresh due Codex/ChatGPT provider OAuth tokens.

            Scans every enabled Codex provider and refreshes any whose access
            token is proactively due (8-day interval) or nearing JWT ``exp``
            (15-min skew). In a worker network only one worker renews (see
            app.network.refresh_authority). Refreshes are serialized per provider
            (rotating refresh token — a double refresh is permanent death), and permanent failures
            flip ``needs_reauth`` + surface a reconnect prompt. See
            app.core.codex_token_refresh.
            """
            from app.core import codex_token_refresh

            await asyncio.sleep(20)  # let startup settle before the first sweep
            while True:
                try:
                    n = await codex_token_refresh.refresh_due_providers()
                    if n:
                        logger.info(f"Codex token refresh: rotated {n} provider(s)")
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"Periodic Codex token refresh failed: {e}")
                try:
                    await asyncio.sleep(codex_refresh_interval)
                except asyncio.CancelledError:
                    break

        tasks.append(asyncio.create_task(_periodic_codex_token_refresh()))
        logger.info(
            f"Codex token-refresh task started "
            f"(every {codex_refresh_interval}s, first run in 20s)"
        )

    xai_refresh_interval = settings.xai_token_refresh_interval_seconds
    if xai_refresh_interval and xai_refresh_interval > 0:
        async def _periodic_xai_token_refresh():
            """Background task: refresh due Grok/SuperGrok provider OAuth tokens.

            Scans every enabled Grok-subscription provider and refreshes any
            whose access token is proactively due or nearing JWT ``exp``.
            Permanent failures flip ``needs_reauth`` + surface a reconnect
            prompt. See app.core.xai_token_refresh.
            """
            from app.core import xai_token_refresh

            await asyncio.sleep(20)
            while True:
                try:
                    n = await xai_token_refresh.refresh_due_providers()
                    if n:
                        logger.info(f"Grok token refresh: rotated {n} provider(s)")
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"Periodic Grok token refresh failed: {e}")
                try:
                    await asyncio.sleep(xai_refresh_interval)
                except asyncio.CancelledError:
                    break

        tasks.append(asyncio.create_task(_periodic_xai_token_refresh()))
        logger.info(
            f"Grok token-refresh task started "
            f"(every {xai_refresh_interval}s, first run in 20s)"
        )

    # Durable busy-status reconciler (v2 core): re-checks sessions last
    # broadcast as busy so a lease that expires with no terminal event (crashed
    # runner) still turns the board spinner off. Also registers the event
    # gateway global listener as the secondary re-check trigger.
    from app.core import streaming_status
    streaming_status.install_gateway_listener()
    tasks.append(asyncio.create_task(streaming_status.sweep_loop()))
    logger.info(
        f"Streaming-status sweep task started "
        f"(every {int(streaming_status.SWEEP_INTERVAL_SECONDS)}s)"
    )

    # Durable wakeups: rehydrate this install's persisted pending wakeups
    # (ScheduleWakeup + idle-watchdog nudges dropped by the restart) and re-arm
    # their timers. Fire-and-forget: claim-on-fire makes a double-arm harmless,
    # so this never needs to block boot.
    from app.core import wakeup_service
    tasks.append(asyncio.create_task(wakeup_service.rehydrate_pending()))
    logger.info("Durable-wakeup rehydrate scheduled")

    # fal.ai jobs submitted before the restart: followed to their end again.
    from app.core import generation_jobs
    tasks.append(asyncio.create_task(generation_jobs.resume(), name="generation-jobs-resume"))

    # Queued moves to another worker are kept in the database: they wait
    # again with their held messages, or expire as usual (#1819). Moves noted
    # by an older version only in a file are announced as cancelled.
    from app.core import session_handoff
    from app.network import handoff
    tasks.append(asyncio.create_task(session_handoff.on_boot()))
    tasks.append(asyncio.create_task(handoff.history_recovery_loop()))


    # Reports owed by Task children other workers started here: delivered
    # at boot and retried until their parent acknowledges them.
    from app.core import remote_task
    tasks.append(asyncio.create_task(remote_task.delivery_loop(), name="remote-task-reports"))
    # Task children this worker sent elsewhere: re-attached after a boot and
    # their workers checked, so a quiet worker shows as unreachable.
    tasks.append(asyncio.create_task(remote_task.tracking_loop(), name="remote-task-tracking"))

    return tasks


def install_v2_turns_wiring() -> None:
    # V2 turns wiring: install the scheduler seams (kick /
    # on_turn_settled / on_task_terminal) and route turn_manager's interrupt
    # executor to the live SessionRuntime — turn_manager must not import
    # session_runtime, so the routing closure lives here.
    from app.core import session_runtime, turn_manager, turn_scheduler

    turn_scheduler.install()
    from app.core import lifecycle_events
    lifecycle_events.start()

    async def _route_interrupt(
        session_id: str, mode: str, turn_id: Optional[str] = None
    ) -> None:
        runtime = session_runtime.get_live_runtime(session_id)
        if runtime is None:
            return
        # A turn-scoped stop only signals the live runtime when it is
        # actually executing the targeted turn. Belt-and-suspenders behind the
        # DB guard (the durable flip already required id=turn_id, so a mismatch
        # would not have fired the executor); guards the rare window where this
        # process's runtime has already advanced past turn_id. turn_id=None
        # (session-scoped callers) keeps the unconditional signal.
        if turn_id is not None and runtime.turn_id != turn_id:
            return
        await runtime.interrupt(mode)

    turn_manager.register_interrupt_executor(_route_interrupt)
    logger.info("V2 turns wiring installed (scheduler + interrupt executor)")

    # Cross-runner turn-claim loop. Started here (not
    # start_background_tasks) so it is alive BEFORE the boot reconcile sweep:
    # turns recovered on boot for sessions placed on THIS runner are claimed
    # on the first tick instead of waiting out the reconcile's kicks.
    from app.core import turn_claim

    turn_claim.start()

    # Cross-install git-ops claim passes. Poll-only (no NOTIFY wiring — the
    # spawn path's inline claim covers the one latency-critical case); they
    # register on turn_claim's shared sweep driver.
    from app.core import git_ops_runner

    git_ops_runner.start()

    # Pending-interaction expiry sweeper — a ~10s pass on the shared sweep
    # driver that flips lapsed permission/question rows to ``expired`` and wakes
    # their waiters. Belt to the in-process waiter's own local deadline
    # (interaction_wait).
    from app.core import interaction_sweeper

    interaction_sweeper.start()


# Process-wide "we are tearing down" flag. Set FIRST inside shutdown_services
# (before any teardown step runs) and never cleared for the process lifetime.
# Consulted by the lifecycle-notification paths so they degrade gracefully:
#   - unpark delivery (_deliver_unpark_impl / the registry terminal-notification
#     callback) must NOT start a new run_query follow-up turn while the pooled
#     clients are being torn down — the durable terminal chip is persisted
#     instead;
#   - shutdown-origin task reaps stamp "Server restarted — background task
#     stopped" (reason="server_shutdown") so the kill is attributed honestly
#     instead of looking like a user/task failure.
is_shutting_down: bool = False


# One worker lock_timeout: enough to outlast an ordinary lock holder.
_SHUTDOWN_EVENT_WRITE_DRAIN_SECONDS = 5.0


async def shutdown_services() -> bool:
    """Shutdown async services in correct dependency order.

    ORDER MATTERS (lifecycle-notification batch, item 1). The old order closed
    the Postgres pool FIRST, so every later teardown step (reap persistence,
    parked-marker writes) hit a closed pool and its durable writes were lost.
    The pinned order is:

        1. is_shutting_down = True   (gates new unpark follow-ups everywhere)
        2. stop sessions, then pool  (settle turns before disconnecting clients)
        3. in-memory reset_all()s    (live store / permissions / task registry)
        4. remaining services        (http client, automations, connectors)
        5. close_pool — VERY LAST    (every step above may still need the DB)

    Returns whether the session stop settled by the shared stop deadline.
    """
    global is_shutting_down
    is_shutting_down = True
    from app.core.watch_manager import watch_manager

    await watch_manager.shutdown()
    from app.core.pr_watch import pr_watch_manager

    await pr_watch_manager.shutdown()
    from app.core.global_events import global_events
    await global_events.shutdown()
    from app.core import composer_suggestions
    await composer_suggestions.stop()
    from app.services.fal_catalog import catalog_service
    await catalog_service.stop()
    from app.services.model_prices import model_prices
    model_prices.stop()
    from app.core import lifecycle_events
    await lifecycle_events.stop()

    # Stop the V2 cross-runner claim loop FIRST (rF4): it kicks the scheduler,
    # and a pass racing the pool shutdown below could start new work
    # mid-teardown. Looked up via sys.modules (not imported) so a flag-OFF
    # process — which never imports the module — stays import-free here too.
    try:
        turn_claim_mod = sys.modules.get("app.core.turn_claim")
        if turn_claim_mod is not None:
            await turn_claim_mod.stop()
            logger.info("V2 turn-claim loop stopped")
    except Exception:
        pass

    # Stop the git-ops claim loop alongside it — a pass racing teardown could
    # otherwise start a git worktree add mid-shutdown. Looked up via sys.modules
    # so a process that never started it stays import-free here too.
    try:
        git_ops_mod = sys.modules.get("app.core.git_ops_runner")
        if git_ops_mod is not None:
            await git_ops_mod.stop()
            logger.info("Git-ops claim loop stopped")
    except Exception:
        pass

    # Stop the pending-interaction sweeper alongside the claim loop.
    # Looked up via sys.modules so a flag-OFF process stays import-free.
    try:
        sweeper_mod = sys.modules.get("app.core.interaction_sweeper")
        if sweeper_mod is not None:
            await sweeper_mod.stop()
            logger.info("V2 interaction sweeper stopped")
    except Exception:
        pass

    # Settle turns and release their leases before disconnecting clients or DB,
    # within the one absolute stop deadline of the first stop signal (#1305).
    sessions_settled = False
    stop_deadline = None
    try:
        from app.core import query_shutdown
        from app.core.desktop_lifecycle import stop_running_sessions
        stop_deadline = query_shutdown.begin_shutdown()
        sessions_settled = await stop_running_sessions(deadline=stop_deadline)
    except Exception:
        logger.exception("Failed to stop sessions during shutdown")
    if not sessions_settled:
        logger.warning("Shutdown: sessions were still saving at the stop deadline; "
                       "startup recovery completes them")

    # Shutdown the session pool (disconnect all live adapters). Its Swarm
    # closes share the same deadline rather than starting waits of their own.
    try:
        from app.core.session_pool import get_session_pool
        await get_session_pool().shutdown(deadline=stop_deadline)
        logger.info("SDK session pool shut down")
    except Exception:
        pass

    # Free in-memory permission/task state (never otherwise emptied on a
    # long-lived server).
    try:
        from app.core.permission_handler import permission_handler
        from app.core.task_registry import task_registry
        permission_handler.reset_all()
        task_registry.reset_all()
    except Exception:
        pass

    # Stop the native Chrome supervisor (no-op in container / when never started).
    # Looked up via sys.modules so a process that never imported it stays
    # import-free here too.
    try:
        native_chrome_mod = sys.modules.get("app.core.native_chrome")
        if native_chrome_mod is not None:
            await native_chrome_mod.stop()
            logger.info("Native Chrome supervisor stopped")
    except Exception:
        pass

    from app.core.http_client import close_http_client
    await close_http_client()

    # Shutdown automations before connectors, since automations may use them
    from app.core.automation_manager import automation_manager
    await automation_manager.shutdown()

    from app.core.connectors.manager import connector_manager
    await connector_manager.shutdown_all()

    # A final batch whose caller was cancelled may still be waiting out a lock.
    # Past this the pool closes under it and the write logs the loss.
    from app.core.turn_recorder import drain_event_writes
    await drain_event_writes(_SHUTDOWN_EVENT_WRITE_DRAIN_SECONDS)

    # Close the database connection pool (Postgres) VERY LAST: every teardown
    # step above may still persist durable state (terminal chips, reap
    # attribution, parked markers) and would otherwise die on a closed pool.
    from app.db.base import close_pool
    # A stuck query can occupy every default-executor worker. Draining must
    # not queue behind the borrowers it needs to cancel, nor block the loop
    # while coroutine-held connections return.
    from concurrent.futures import ThreadPoolExecutor

    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="db-shutdown")
    try:
        try:
            drain = asyncio.get_running_loop().run_in_executor(executor, close_pool)
        except RuntimeError:  # executor/loop teardown already started
            close_pool()
        else:
            await drain
    finally:
        executor.shutdown(wait=False)
    return sessions_settled
