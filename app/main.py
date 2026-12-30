"""
AI Shuffle web interface and API.
Main FastAPI application entry point
"""

import asyncio
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import ClientDisconnect

from app.core.config import settings
from app.core.cors import configured_origins
from app.db.event_blocks import DamagedBlockError
# Takes the desktop listener token out of the environment before anything can
# spawn a child process that would inherit it.
from app.core import desktop_listener  # noqa: F401

# Import API routers
from app.api import auth, model_providers, agents, projects, sessions, query, system, websocket, commands, preferences, settings as settings_api, settings_import, generated_images, generated_videos, generated_audio, shared_files, tags, analytics, templates, security, github, github_inbox, github_repos, git, git_operations, plugins, notes, hooks, generation, project_agents, project_plugins, project_memory, mcp, browser_panel, mobile, pairing, internal, workspace_files, connectors, automations, api_users, documentation, catalog, logs, model_registry, computer_use, cluster, notifications, usage, voice
from app.api import voice_context, owner_services, watches, pr_watches as pr_watches_api
from app.api import tools as tools_api
from app.api import events as events_api
from app.api import artifacts as artifacts_api
from app.api import network as network_api
from app.api import plugin_oauth as plugin_oauth_api
from app.api import google_signin as google_signin_api
from app.api import terminals as terminals_api

# Import middleware
from app.middleware.csrf import CSRFProtectionMiddleware


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Add security headers for reverse proxy deployments"""

    async def dispatch(self, request: Request, call_next):
        response: Response = await call_next(request)

        # Security headers - essential for reverse proxy setups
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["X-XSS-Protection"] = "1; mode=block"
        # Preserve the Google forms' and OAuth responses' stricter policies.
        if not (request.url.path.startswith(google_signin_api.router.prefix + "/")
                and response.headers.get("Referrer-Policy") in ("same-origin", "no-referrer")):
            response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"

        # Content Security Policy
        # Note: 'unsafe-inline' is required for both script-src (SvelteKit's
        # bootstrap inline script in index.html) and style-src (SvelteKit's
        # runtime style injection and component libraries).
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' https://static.cloudflareinsights.com https://cdn.plaid.com; "
            "style-src 'self' 'unsafe-inline'; "
            # http:: cross-install artifact requests answer with a 307 to the
            # peer install that actually holds the blob, and cluster peers
            # advertise plain-http LAN base_urls. https: is already a blanket
            # image wildcard here and img-src grants no script execution, so
            # this only lets those images render — mixed-content rules still
            # govern them on an https page.
            "img-src 'self' data: blob: https: http:; "
            "media-src 'self' blob:; "
            # api.openai.com: the voice call surface POSTs its WebRTC SDP offer
            # directly from the browser to OpenAI Realtime (voiceCall.ts) —
            # without this the fetch dies as a CSP block ("Failed to fetch").
            "connect-src 'self' ws: wss: https://*.cloudflareaccess.com https://static.cloudflareinsights.com https://img.shields.io https://em-content.zobj.net https://api.openai.com https://*.plaid.com; "
            "frame-src 'self' https://cdn.plaid.com; "
            "font-src 'self'; "
            "frame-ancestors 'self';"
        )

        # HTML selects the revision's hashed JS/CSS. A cached entry page can keep
        # showing the previous UI after the worker has been updated. Immutable
        # assets remain cacheable; API responses still must never be stored.
        is_html = response.headers.get("content-type", "").split(";", 1)[0] == "text/html"
        if request.url.path.startswith("/api/") or is_html:
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"

        return response


# Configure logging with both console and file handlers
# Guard against duplicate handlers when module is imported multiple times
# (e.g., uvicorn.run("app.main:app") re-imports the module)
log_level = getattr(logging, settings.log_level.upper())
log_format = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")

# Root logger setup
root_logger = logging.getLogger()
root_logger.setLevel(log_level)

# Console handler (for docker logs), added once. Found by name, not by "root
# has no handlers": importing app.api.logs above already attached its ring
# buffer to the root logger, so that check never added this handler and the
# console carried no application logs at all. Test runs (TESTING=1) keep the
# console quiet, as they always have since then.
CONSOLE_HANDLER_NAME = "ai-shuffle-console"
if os.environ.get("TESTING") != "1" and not any(
    handler.get_name() == CONSOLE_HANDLER_NAME for handler in root_logger.handlers
):
    console_handler = logging.StreamHandler()
    console_handler.set_name(CONSOLE_HANDLER_NAME)
    console_handler.setLevel(log_level)
    console_handler.setFormatter(log_format)
    root_logger.addHandler(console_handler)

logger = logging.getLogger(__name__)

# httpx logs every outbound request at INFO: about two thirds of all app.log
# lines on an always-on worker (mostly LAN sync calls and tunnel auth probes).
# A failed request raises, and its caller logs the failure. LOG_LEVEL=DEBUG
# keeps the request lines for debugging.
if log_level > logging.DEBUG:
    logging.getLogger("httpx").setLevel(logging.WARNING)

# Filter out noisy WebSocket connection logs from uvicorn
# (e.g., "('127.0.0.1', 55839) - "WebSocket /api/v1/ws/chat..." [accepted]")
class _UvicornWebSocketFilter(logging.Filter):
    """Suppress routine WebSocket accepted/open/closed messages, and redact
    credentials from the query strings uvicorn logs.

    uvicorn logs a WebSocket path WITH its query string when a socket is
    refused before accept (``"WebSocket /path?..." 403``) or answered with an
    HTTP response; sockets such as the terminal one carry ``?token=``.
    """
    NOISE = ("connection open", "connection closed", "[accepted]")
    _QUERY_SECRET = re.compile(
        r"([?&](?:[A-Za-z0-9_.-]*(?:token|ticket|key|secret|sig|signature|password|auth|session|code))=)"
        r"[^&#\s\"']*",
        re.IGNORECASE,
    )

    @classmethod
    def _redact(cls, value):
        if isinstance(value, str) and "=" in value:
            return cls._QUERY_SECRET.sub(r"\1[redacted]", value)
        return value

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(self._redact(arg) for arg in record.args)
        record.msg = self._redact(record.msg)
        msg = record.getMessage()
        return not any(phrase in msg for phrase in self.NOISE)

logging.getLogger("uvicorn.error").addFilter(_UvicornWebSocketFilter())


# How often this install bumps its registry last_seen. Online window in the
# registry (app/db/installs.py) is ~3x this so a single missed beat won't flap.
CLUSTER_HEARTBEAT_INTERVAL_SECONDS = 30


async def _cluster_heartbeat_loop():
    """Periodically refresh this install's last_seen in the shared registry."""
    from app.core import cluster
    from app.db.async_database import run_sync
    while True:
        try:
            await asyncio.sleep(CLUSTER_HEARTBEAT_INTERVAL_SECONDS)
            await run_sync(cluster.heartbeat_self)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — a failed beat must not kill the loop
            logger.debug("Cluster heartbeat tick failed", exc_info=True)


def require_agent_isolation():
    """Catch accidental Docker entrypoint overrides, not native/desktop settings."""
    from app.core.owner_auth import container_install

    if not container_install():
        return
    mode = os.environ.get("AGENT_ISOLATION", "").strip().lower() or "off"
    mode = {"1": "on", "true": "on", "yes": "on", "0": "off", "false": "off", "no": "off"}.get(mode, mode)
    if mode not in {"off", "on", "required"}:
        raise RuntimeError("AGENT_ISOLATION: startup refused; valid values: off, on, required")
    if mode == "required" and os.environ.get("SHUFFLE_AGENT_ISOLATION") != "on":
        raise RuntimeError("required agent isolation: startup refused (launch through the Docker container supervisor)")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifecycle manager"""
    require_agent_isolation()
    from app.core.startup import (
        StartupClock, init_core, init_encryption_and_sessions, init_workspace,
        check_prerequisites, start_services, start_background_tasks,
        shutdown_services, harden_process_introspection, disable_huge_pages,
    )
    # One content-free "perf.app_startup" line per start: where boot time goes.
    startup_clock = StartupClock()
    from app.core.resource_monitor import start_resource_monitor, stop_resource_monitor
    from app.core.loop_watchdog import start_loop_watchdog, stop_loop_watchdog
    from app.core.plugin_auto_update import start_plugin_auto_update, stop_plugin_auto_update

    # Uvicorn configures logging after importing this entrypoint and closes
    # existing handlers. Start queue consumers HERE, not at import time, or
    # its dictConfig would silently stop the console/ring consumers.
    from app.api.logs import ring_handler
    from app.core.queued_logging import QueuedHandler, install_queued_handler

    install_queued_handler(root_logger, ring_handler)
    for handler in list(root_logger.handlers):
        if handler.get_name() == CONSOLE_HANDLER_NAME:
            install_queued_handler(root_logger, handler.sink if isinstance(handler, QueuedHandler) else handler)

    # Persistent, crash-surviving on-disk logging: attach a RotatingFileHandler
    # to the root logger + enable faulthandler + a logging excepthook so a crash
    # leaves a post-mortem trail under <data_dir>/logs/<instance_id> (durable
    # volume). Runs HERE, not at import time — a bare `import app.main` (e.g.
    # pytest collection with the real settings singleton) must never create the
    # log dir or truncate a previous crash's fatal.log. Additive only — does not
    # touch the ring buffer (app/api/logs.py) or the error_log DB handler.
    # Then the startup banner (pid/version/revision/instance_id) so restart boundaries —
    # and the LAST line before a crash — are obvious on disk, and the asyncio
    # loop exception handler now that a running loop exists.
    from app.core.file_logging import (
        setup_file_logging, log_startup_banner, install_asyncio_exception_handler,
        source_revision,
    )
    setup_file_logging()
    log_startup_banner()
    install_asyncio_exception_handler()

    logger.info("=" * 60)
    logger.info(f"Starting AI Shuffle v{settings.version} (revision {source_revision()})")
    logger.info("=" * 60)

    # Before any child is spawned: same-uid children must not be able to read
    # this process's /proc environ (its start-up secrets).
    harden_process_introspection()
    disable_huge_pages()  # inherited by every child as well
    # Also before any child is spawned: every child inherits this run's id, so
    # the next boot can stop what this run leaves behind if it dies (#1711).
    if os.environ.get("TESTING") != "1":
        from app.core import process_ledger
        process_ledger.mark_run()

    startup_clock.mark("logging")
    # Startup phases
    init_core()
    startup_clock.mark("init_core")
    # OWNER_PASSWORD seeds the owner password on first boot only; it is taken
    # out of the environment either way so agents never inherit it.
    from app.core import owner_auth
    try:
        if owner_auth.seed_password_from_env() == 'seeded':
            logger.info("Owner password set from OWNER_PASSWORD (first boot)")
    except Exception:
        logger.exception("Could not apply OWNER_PASSWORD (non-fatal)")
    # A network database and its device keys belong together. Do not start
    # schedulers/connector workers against another device's private database.
    from app.network import startup as network_startup
    try:
        network_startup.initialize()
    except network_startup.PrivateDatabaseRequiredError:
        raise
    except Exception:
        logger.exception("Worker network initialization failed (non-fatal)")
    # The DB and settings replication hooks are ready. One-release compatibility
    # adopts explicit old values once; stored UI/peer settings always win.
    from app.core.legacy_settings_import import import_legacy_settings
    from app.db.async_database import run_sync
    startup_clock.mark("network_init")
    await run_sync(import_legacy_settings)
    # Now that the DB pool is up, funnel backend ERROR+ logs into error_log so
    # the GetAppErrors MCP tool and admin UI can surface them.
    from app.core.error_log_handler import install_error_log_handler
    install_error_log_handler()
    # Now the DB handler is attached, persist any pending "previous run crashed"
    # fatal.log warning to error_log too (the boot-check above ran before the
    # DB pool existed, so its WARNING couldn't reach error_log then).
    from app.core.file_logging import emit_pending_fatal_warning
    emit_pending_fatal_warning()

    # Register before starting any shared-DB workers. A brand-new instance id
    # on a populated database is visible to the existing admin but remains
    # quarantined until explicitly approved and restarted.
    from app.core import cluster
    from app.db.async_database import run_sync
    try:
        runner_approved = bool(await run_sync(cluster.register_self))
    except Exception:
        logger.exception("Cluster self-registration failed; keeping runner quarantined")
        runner_approved = False
    cluster_heartbeat_task = asyncio.create_task(_cluster_heartbeat_loop())
    startup_clock.mark("settings_and_register")

    # Archive retirement must finish before wiring starts the claim loop. No
    # runtime from the previous process survives here; durable interrupts remain
    # visible to its runner without admitting a stale queued input on this one.
    from app.db.session_archive_migration import reconcile as reconcile_archive_retirement
    await reconcile_archive_retirement()
    startup_clock.mark("archive_reconcile")

    # Prior-process request queries have no scheduler lease to reap. Recover
    # their durable terminal receipts before admitting any new work. Receipts
    # are scoped to this install; failed recovery leaves them for the next boot.
    if runner_approved:
        try:
            from app.db import query_recovery
            await run_sync(query_recovery.recover)
        except Exception:
            logger.exception("Request-query terminal recovery failed; receipts retained")

    # Saved model prices, before any turn can run: a call that finishes without
    # them is recorded unpriced for good. Installs awaiting approval run turns too.
    from app.services import model_prices
    await run_sync(model_prices.model_prices.load, settings.effective_data_dir / model_prices.FILE_NAME)

    # Install scheduler seams before the ordinary boot recovery sweep, whose
    # recovered turns need turn_scheduler.kick(). This also starts turn claims.
    from app.core.startup import install_v2_turns_wiring
    startup_clock.mark("query_recovery")
    install_v2_turns_wiring()
    startup_clock.mark("turn_wiring")

    # Reconcile from durable truth BEFORE any session machinery starts: a
    # previous run's crash can leave sessions durably marked parked (stuck
    # spinners/badges in the UI) and leak its CLI subprocesses — nothing in
    # memory survived, so clear both now. Guarded: reconcile failure must
    # never block boot. An install awaiting approval still runs turns, so it
    # still stops the processes its own previous run left behind; everything
    # touching shared database state waits for approval (#1711).
    try:
        from app.core import startup_reconcile
        await startup_reconcile.reconcile_at_boot(runner_approved)
    except Exception:
        logger.exception("Startup reconcile failed (non-fatal)")
    startup_clock.mark("boot_reconcile")

    init_encryption_and_sessions()
    startup_clock.mark("encryption")
    from app.preview_run import initialize_preview_access, seed_dev_instance
    await run_sync(initialize_preview_access)
    init_workspace()
    startup_clock.mark("workspace")
    check_prerequisites()
    startup_clock.mark("prerequisites")
    # Dev loop only (SHUFFLE_DEV_SEED on a launcher-marked disposable preview).
    await seed_dev_instance()
    startup_clock.mark("dev_seed")
    # Sync, scan and presence loops need unlocked credential storage (secrets
    # travel decrypted under the network key), so they start after
    # ``init_encryption_and_sessions``.
    network_tasks = []
    try:
        from app.network import startup as network_startup
        network_tasks = await network_startup.start()
    except Exception:
        logger.exception("Worker network loops failed to start (non-fatal)")
    startup_clock.mark("network_start")
    bg_tasks = []
    monitor_task = None
    plugin_task = None
    orphan_backfill_task = None
    # Thread-based diagnostics must also cover workers awaiting approval.
    start_loop_watchdog()
    if runner_approved:
        await start_services()
        startup_clock.mark("services")
        bg_tasks = start_background_tasks()
        from app.services.attention_dispatcher import dispatcher
        bg_tasks.append(asyncio.create_task(dispatcher.run(), name="attention-push"))
        # Snoozed chats go back to Active at their time, with no browser open.
        from app.core.session_snooze import maintain_snoozes
        bg_tasks.append(asyncio.create_task(maintain_snoozes(), name="snooze-wake"))
        # Memory-folder pushes a previous process was stopped during (#1305);
        # off the boot path, and retained for the next start if cut off again.
        from app.core.memory_sync import publish_pending_memory
        bg_tasks.append(asyncio.create_task(publish_pending_memory(), name="memory-publication-recovery"))
        if os.environ.get("AI_SHUFFLE_SCRATCH_REAPER") != "0":
            from app.core.scratch_reaper import maintain_scratch
            bg_tasks.append(asyncio.create_task(maintain_scratch(), name="scratch-maintenance"))
            from app.core.session_scratch import maintain_session_scratch
            bg_tasks.append(asyncio.create_task(maintain_session_scratch(), name="session-scratch-maintenance"))
        else:
            logger.info("Owned scratch maintenance disabled by AI_SHUFFLE_SCRATCH_REAPER=0")
        from app.core.fluid_memory import maintain_memories
        bg_tasks.append(asyncio.create_task(maintain_memories(), name="memory-maintenance"))
        monitor_task = await start_resource_monitor(interval_seconds=300)
        plugin_task = start_plugin_auto_update()
    else:
        logger.warning(
            "Runner services are disabled while this install awaits approval. "
            "The admin UI and heartbeat remain available; processes this "
            "install's own previous run left behind are still stopped at boot."
        )

    # Allocator retention is not specific to resumes or approved runners.
    # Shutdown cancels/awaits this with the other owned background tasks.
    from app.core.resume_memory import maintain_heap_memory
    bg_tasks.append(asyncio.create_task(maintain_heap_memory(), name="heap-reclaim"))
    # Keeps idle database connections and cached files from piling up.
    from app.core.worker_memory import maintain_worker_memory
    bg_tasks.append(asyncio.create_task(maintain_worker_memory(), name="worker-memory"))
    # The first turn's tool-server imports, done off the event loop shortly
    # after the start.
    from app.core.query_options import warm_turn_imports_after_start
    bg_tasks.append(asyncio.create_task(warm_turn_imports_after_start(), name="turn-import-warmup"))

    # One-time, unbounded backfill: heal any sessions orphaned by a past
    # mid-turn crash (NULL sdk_session_id but an intact transcript in the store →
    # blank history in postgres_only). Runs off the event loop and logs an ERROR
    # per heal so the operator is alerted. Periodic re-sweeps (bounded to recent
    # sessions) continue inside the resource monitor loop.
    if runner_approved:
        from app.core.resource_monitor import reconcile_orphans_once
        orphan_backfill_task = asyncio.create_task(reconcile_orphans_once())
        from app.core.fsmonitor_cleanup import cleanup_once as cleanup_fsmonitor_once
        bg_tasks.append(asyncio.create_task(cleanup_fsmonitor_once(), name="fsmonitor-cleanup"))
        from app.core.account_device_cleanup import cleanup_once as cleanup_duplicate_phones_once
        bg_tasks.append(asyncio.create_task(cleanup_duplicate_phones_once(), name="duplicate-phone-cleanup"))
        # Antigravity homes of rows deleted while this process was down or
        # before it finished removing them (a file held open on Windows).
        from app.core import antigravity
        bg_tasks.append(asyncio.create_task(antigravity.prune_orphan_homes(), name="antigravity-home-prune"))

    if settings.api_docs_enabled:
        logger.info(f"API docs: http://localhost:{settings.port}/docs")
    logger.info("=" * 60)

    from app.core.provider_usage import provider_usage_monitor
    transcript_producer = None
    if runner_approved:
        provider_usage_monitor.start()
        # Installation-local shadow records only. No serving route negotiates
        # these reads; a missing Node runtime retains the existing full replay.
        from app.core.transcript_views.manager import ProjectionProducer
        transcript_producer = ProjectionProducer()
        transcript_producer.start()

    startup_clock.mark("background_tasks")
    startup_clock.log()

    queries_settled = sessions_settled = True
    try:
        yield
    finally:
        await computer_use.desktop_live.shutdown()
        # A retired query's HTTP owner may already be gone. Let its isolated
        # finalizer use the remaining absolute drain deadline before DB teardown.
        from app.core import query_shutdown
        queries_settled = await query_shutdown.finish()
        try:
            if transcript_producer is not None:
                await transcript_producer.stop()
        finally:
            # This thread and its driver child belong to the app lifespan,
            # including exceptional exits. Join off-loop while it kills/reaps.
            from app.core.event_gateway import get_gateway
            await asyncio.to_thread(get_gateway().stop)
    await provider_usage_monitor.stop()

    # Shutdown
    if orphan_backfill_task is not None and not orphan_backfill_task.done():
        orphan_backfill_task.cancel()
    if orphan_backfill_task is not None:
        try:
            await orphan_backfill_task
        except asyncio.CancelledError:
            pass
    cluster_heartbeat_task.cancel()
    try:
        await cluster_heartbeat_task
    except asyncio.CancelledError:
        pass
    if network_tasks:
        try:
            from app.network import startup as network_startup
            await network_startup.stop()
        except Exception:
            logger.exception("Worker network shutdown failed")
    for task in bg_tasks:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("Background task %s failed during shutdown", task.get_name())
    from app.core.provider import session_admission
    await session_admission.stop_unattended()
    if plugin_task is not None:
        await stop_plugin_auto_update(plugin_task)
    if monitor_task is not None:
        await stop_resource_monitor(monitor_task)
    stop_loop_watchdog()
    from app.core import browser_runtime
    await browser_runtime.shutdown()
    # Pending Antigravity sign-ins are this process's children.
    try:
        from app.core import antigravity
        antigravity.shutdown_logins()
    except Exception:
        logger.exception("antigravity sign-in shutdown failed")
    # In-app terminals live in this process: kill every shell's process group
    # so none outlives the app (the list is empty after a restart).
    try:
        from app.core.terminals import registry as terminal_registry
        await terminal_registry.shutdown()
    except Exception:
        logger.exception("terminal shutdown failed")
    # Close any live voice sideband: the socket belongs to this process,
    # so a restart must hang up rather than leak a half-open realtime call.
    try:
        from app.core import voice_bridge
        await voice_bridge.shutdown_all()
    except Exception:
        logger.exception("voice_bridge.shutdown_all failed")
    # Per-connection WS writer tasks are normally retired by unregister_*; this
    # cancels any that outlive their connection so none leak past process exit.
    try:
        from app.core.sync_engine import sync_engine
        await sync_engine.shutdown()
    except Exception:
        logger.exception("sync_engine.shutdown failed")
    if runner_approved:
        sessions_settled = await shutdown_services()
    # Journal losses buffered since the last rate-limited warning would die
    # with the process; write them to each store's journal_loss.json.
    try:
        from fluid.codemode.skills import flush_journal_loss
        await run_sync(flush_journal_loss)
    except Exception:
        logger.exception("Inference journal loss flush failed")
    try:
        from app.network.request_metrics import metrics as peer_request_metrics
        peer_request_metrics.flush()
    except Exception:
        logger.exception("Peer request metrics flush failed")
    try:
        from app.core.error_log_handler import uninstall_error_log_handler
        uninstall_error_log_handler()
    except Exception:
        pass
    logger.info("Shutting down AI Shuffle...")
    from app.core.desktop_lifecycle import unfinished_saving
    from app.core.file_logging import log_shutdown_banner
    # Not a clean stop while saving is unfinished at the deadline (#1305).
    await run_sync(log_shutdown_banner, unfinished_saving(
        sessions=bool(sessions_settled), queries=queries_settled))


# Create FastAPI application
app = FastAPI(
    title="AI Shuffle",
    description="AI Shuffle web interface and OpenAI-compatible API",
    version=settings.version,
    lifespan=lifespan,
    # Off unless API_DOCS_ENABLED=true: these routes are unauthenticated and
    # map the whole API for anyone who can reach the port.
    docs_url="/docs" if settings.api_docs_enabled else None,
    redoc_url="/redoc" if settings.api_docs_enabled else None,
    openapi_url="/openapi.json" if settings.api_docs_enabled else None,
)

# Global exception handler — surface actual error details instead of generic
# "Internal Server Error" for unhandled exceptions.  The detail is already
# logged by the AccessLogMiddleware; this just ensures the *client* sees it too.
@app.exception_handler(ClientDisconnect)
async def client_disconnect_handler(request: Request, exc: Exception):
    # The client went away mid-body. Expected, not a server bug, and no
    # traceback: formatting one stats every frame file on the event loop,
    # which stalled the loop under disk pressure (#2112). Registered for the
    # class itself, so the inner exception middleware answers it and nothing
    # escapes: the Exception handler runs in ServerErrorMiddleware, which
    # re-raises after answering, and uvicorn then logs an ERROR traceback.
    logger.info("Client disconnected during %s %s", request.method, request.url.path)
    # This line is the record; AccessLogMiddleware adds no "400" line for it.
    request.state.client_disconnected = True
    return Response(status_code=400)


@app.exception_handler(DamagedBlockError)
async def damaged_history_handler(request: Request, exc: Exception):
    # Every reader raises it rather than answer with part of a chat; the text
    # names the chat and the events that cannot be read.
    logger.error("%s %s: %s", request.method, request.url.path, exc)
    return JSONResponse(status_code=500, content={"detail": str(exc)})


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    if isinstance(exc, ClientDisconnect):
        # Raised by a middleware, outside the exception middleware: at least
        # this handler adds no traceback of its own.
        return await client_disconnect_handler(request, exc)
    # "No response returned." after the client left never gets here:
    # AccessLogMiddleware answers it (see its dispatch).
    logger.exception("Unhandled exception on %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"detail": f"Internal server error: {exc}"},
    )

# Security headers middleware (runs first on response)
app.add_middleware(SecurityHeadersMiddleware)

# Request body size limit middleware
class LimitRequestBodyMiddleware(BaseHTTPMiddleware):
    """Limit request body size to prevent DoS attacks, including chunked transfers."""

    async def dispatch(self, request: Request, call_next):
        max_size = settings.max_request_body_mb * 1024 * 1024

        # Check Content-Length header if present
        content_length = request.headers.get("content-length")
        if content_length and int(content_length) > max_size:
            from fastapi.responses import JSONResponse
            return JSONResponse(
                status_code=413,
                content={"detail": f"Request body too large. Maximum size is {settings.max_request_body_mb}MB"}
            )

        # For chunked transfers (no Content-Length), wrap the body stream
        # to enforce the limit by tracking bytes read.
        if not content_length and request.method in ("POST", "PUT", "PATCH"):
            original_body = request._body if hasattr(request, "_body") else None  # noqa: SLF001
            if original_body is None:
                # Wrap the receive callable to track bytes
                original_receive = request._receive  # noqa: SLF001
                bytes_read = 0

                async def limited_receive():
                    nonlocal bytes_read
                    message = await original_receive()
                    if message.get("type") == "http.request":
                        body_chunk = message.get("body", b"")
                        bytes_read += len(body_chunk)
                        if bytes_read > max_size:
                            raise ValueError(
                                f"Request body too large. Maximum size is {settings.max_request_body_mb}MB"
                            )
                    return message

                request._receive = limited_receive  # noqa: SLF001

        try:
            return await call_next(request)
        except ValueError as e:
            if "Request body too large" in str(e):
                from fastapi.responses import JSONResponse
                return JSONResponse(
                    status_code=413,
                    content={"detail": str(e)}
                )
            raise

app.add_middleware(LimitRequestBodyMiddleware)


class AccessLogMiddleware(BaseHTTPMiddleware):
    """Log only error responses (4xx/5xx) and slow requests.

    Replaces uvicorn's default access log (disabled via access_log=False)
    to eliminate noise from frequent successful polling requests.

    5xx is a WARNING. 4xx is INFO: an expired token, a missing artifact, a
    refused or not-ready action are answers the client handles, and a handler
    that fails behind a 4xx logs its own warning.
    """

    # Lowered from 5000ms so 2-4s "sluggish" actions become visible in the
    # access log (they previously slipped under the threshold). Override with
    # ACCESS_LOG_SLOW_MS if this proves too chatty on a slow host.
    SLOW_REQUEST_THRESHOLD_MS = int(os.environ.get("ACCESS_LOG_SLOW_MS", "1500"))

    SKIP_PATHS = frozenset({"/health", "/api/v1/health", "/favicon.ico", "/favicon.svg"})
    SKIP_PREFIXES = ("/_app/", "/static/")
    # Successful POSTs here are slow by design, never a SLOW line: the panel
    # poll waits for commands (20s), and rpc runs the agent's own browser tool
    # calls (a page load, a wait). Their failures still log.
    SLOW_BY_DESIGN = frozenset({
        "/api/v1/browser/panel/control/poll",
        "/api/v1/browser/panel/rpc",
    })
    # How long to listen for the client's disconnect after a request ended
    # with no response (see dispatch). Only that rare path pays it.
    DISCONNECT_PROBE_SECONDS = 0.1

    async def dispatch(self, request: Request, call_next):
        start = time.monotonic()
        try:
            response = await call_next(request)
        except RuntimeError as exc:
            # "No response returned.": the app below ended without answering.
            # With the client gone that is a disconnect, not a server fault:
            # log it and answer here. Re-raising would reach
            # ServerErrorMiddleware, which re-raises after any handler so
            # uvicorn logs an ERROR traceback anyway. request.is_disconnected()
            # cannot tell here: its zero-wait read is cancelled inside the
            # BaseHTTPMiddleware receive above us before the disconnect
            # arrives, and the exception handler's request has no receive.
            if str(exc) == "No response returned." and await self._client_gone(request):
                route = getattr(request.scope.get("route"), "path", None) or request.url.path
                logger.info("Client disconnected before %s %s answered (%s)", request.method, route, exc)
                return Response(status_code=400)
            raise
        duration_ms = (time.monotonic() - start) * 1000

        path = request.url.path
        status_code = response.status_code

        if (path in self.SKIP_PATHS or path.startswith(self.SKIP_PREFIXES)
                or getattr(request.state, "client_disconnected", False)):
            return response

        # Both lines share one template per call site, so the error log would
        # put every route in one row; group them by route pattern and status.
        route = getattr(request.scope.get("route"), "path", None) or path
        # An envelope route (the LAN peer call) names the call it carried, so
        # a slow line says which call was slow and groups per inner call.
        inner = getattr(request.state, "access_log_inner", None)
        if inner:
            route = f"{route} [{inner}]"
            path = f"{path} [{inner}]"
        group = {"error_log_group": f"{request.method} {route} {status_code}"}
        # A handler that waits on purpose (the hand-off status long poll)
        # declares that wait; only time beyond it counts as slow when it succeeds.
        expected_ms = getattr(request.state, "access_log_expected_ms", 0) if 200 <= status_code < 300 else 0
        slow = duration_ms >= self.SLOW_REQUEST_THRESHOLD_MS + expected_ms and not (
            request.method == "POST"
            and request.url.path in self.SLOW_BY_DESIGN
            and 200 <= status_code < 300
        )
        # A slow request warns whatever its status (a slow 4xx is still a
        # stall); a fast one warns only for 5xx.
        if slow:
            logger.warning(
                'SLOW %s - "%s %s" %d (%.0fms)',
                request.client.host if request.client else "-",
                request.method, path, status_code, duration_ms,
                extra=group,
            )
        elif status_code >= 400:
            logger.log(
                logging.WARNING if status_code >= 500 else logging.INFO,
                '%s - "%s %s" %d (%.0fms)',
                request.client.host if request.client else "-",
                request.method, path, status_code, duration_ms,
                extra=group,
            )

        return response

    @classmethod
    async def _client_gone(cls, request: Request) -> bool:
        """True when the client has disconnected. The server answers a gone
        client's read at once; a connected client's read waits, so a short
        bounded wait tells the two apart. The app below has finished, so
        nothing else reads this request any more."""
        import anyio

        with anyio.move_on_after(cls.DISCONNECT_PROBE_SECONDS):
            try:
                return (await request.receive()).get("type") == "http.disconnect"
            except Exception:  # noqa: BLE001 - unknown is "not gone": keep the ERROR
                return False
        return False

app.add_middleware(AccessLogMiddleware)

# CSRF protection middleware - validates Origin/Referer on state-changing requests.
app.add_middleware(CSRFProtectionMiddleware)

# CORS middleware - configure origins via CORS_ORIGINS environment variable
# Use "*" only for development; in production, specify exact origins
# CORS_ORIGINS plus the Android and iOS apps' bundled-UI origins (see app/core/cors.py).
cors_origins = configured_origins()

# If "*" is in the list, we need to handle it specially
# Note: allow_credentials=True is incompatible with allow_origins=["*"] in production
if "*" in cors_origins:
    # Development mode - allow all origins but warn
    logger.warning("CORS configured with wildcard '*' - this is insecure for production!")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,  # Must be False when using wildcard
        allow_methods=["*"],
        allow_headers=["*"],
    )
else:
    # Production mode - use specific origins with credentials
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

# Desktop listener token (outermost): when the desktop app launched this
# worker with one, local requests without it are refused.
from app.middleware.desktop_listener import DesktopListenerGate
app.add_middleware(DesktopListenerGate)

# FastAPI builds all of an included router's dependencies on the first match
# attempt, even for a miss. Skip unrelated routers before that work hits the loop.
from fastapi import APIRouter
from starlette.routing import Match, get_route_path


class _PathRouter(APIRouter):
    def __init__(self, router: APIRouter):
        # The routes already carry their dependencies, tags and route classes.
        super().__init__(
            routes=router.routes, prefix=router.prefix, lifespan=router.lifespan_context,
            on_startup=router.on_startup, on_shutdown=router.on_shutdown,
            default_response_class=router.default_response_class,
            generate_unique_id_function=router.generate_unique_id_function,
        )
        self.routes = router.routes
        self._path_count = len(self.routes)
        # Only literal prefixes are safe to reject. Nested includes without
        # their own path still have at least the parent router's prefix.
        self._prefixes = tuple({getattr(route, "path", router.prefix).partition("{")[0]
                                for route in self.routes})

    def matches(self, scope):
        if len(self.routes) == self._path_count and not get_route_path(scope).startswith(self._prefixes):
            return Match.NONE, {}
        return super().matches(scope)


def _include(*routers: APIRouter) -> None:
    for router in routers:
        app.include_router(_PathRouter(router))


from app.api import browser_signin, owner_login
from app.api import antigravity as antigravity_api
from app.api import project_workers
from app.api import data_export
from app.api import vault
from app.api.swarms import router as swarm_router
from app.api.settings_updates import channel_router
from app.api import generation_choices as generation_choices_api
from app.api import memories
from app.api import learner
from app.api import push
from app.api import mobile_tools
from app.api import remote_workspace_files
from app.api import support_reports
from app.api import license as license_api

# Project overview/workers and plugin OAuth must precede their catch-all routes.
_include(
    system.router, auth.router, owner_login.router, browser_signin.router, model_providers.router, antigravity_api.router,
    agents.router, owner_services.router, watches.router, pr_watches_api.router,
    project_workers.router, projects.router, sessions.router, data_export.router,
    vault.router, vault.entries_router,
)
app.include_router(swarm_router, prefix="/api/sessions", tags=["Sessions"])
_include(
    query.router, websocket.router, commands.router, preferences.router, settings_api.router,
    channel_router, settings_import.router, generated_images.router, generated_videos.router,
    generated_audio.router, shared_files.router, tags.router, analytics.router, templates.router,
    connectors.router, api_users.router, automations.router, security.router, github.router,
    github_inbox.router, github_repos.router, github_repos.gitlab_router, git.router,
    git_operations.router, plugin_oauth_api.router, google_signin_api.router, plugins.router,
    notes.router, hooks.router, generation.router, generation_choices_api.router,
    project_agents.router, project_plugins.router, project_memory.router, memories.router,
    learner.router, mcp.router, tools_api.router, browser_panel.router, terminals_api.router,
    terminals_api.ws_router, mobile.router, push.router, mobile_tools.router, pairing.router,
    internal.router, workspace_files.router, workspace_files.peer_router,
    remote_workspace_files.router, documentation.router, catalog.router, logs.router,
    support_reports.router, model_registry.router, computer_use.router, cluster.router,
    network_api.router, notifications.router, usage.router, voice.router, voice_context.router,
    events_api.router, artifacts_api.router, license_api.router,
)

# Preview is opt-in and authenticates branch-specific assets on this listener.
from app.preview import install_preview

# Serve packaged assets only when the branch preview has not claimed the UI.
static_dir = Path(__file__).parent / "static"
if not install_preview(app) and static_dir.exists():
    # Mount static assets (js, css, etc.) at /_app
    app_assets = static_dir / "_app"
    if app_assets.exists():
        # Content-hashed files cache for a year (app/static_assets.py).
        from app.static_assets import HashedAssetFiles
        app.mount("/_app", HashedAssetFiles(directory=str(app_assets)), name="app_assets")

    # Serve icons
    icons_dir = static_dir / "icons"
    if icons_dir.exists():
        app.mount("/icons", StaticFiles(directory=str(icons_dir)), name="icons")

    # The phone UI the Android and iOS apps load from this worker (app/mobile_ui.py).
    from app.mobile_ui import install_mobile_ui
    if not install_mobile_ui(app, static_dir / "mobile"):
        logger.warning("app/static/mobile is missing: the phone apps cannot open chat on this worker. "
                       "Rebuild the frontend with mobile/ present.")

    # Serve other static files
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static_files")

    # Serve index.html for SPA routes
    from fastapi.responses import FileResponse

    @app.get("/")
    async def serve_spa_root():
        return FileResponse(static_dir / "index.html")

    @app.get("/login")
    async def serve_spa_login():
        return FileResponse(static_dir / "index.html")

    @app.get("/plaid-link")
    async def serve_plaid_link():
        return FileResponse(static_dir / "index.html")

    @app.get("/setup")
    async def serve_spa_setup():
        return FileResponse(static_dir / "index.html")

    @app.get("/pair")
    async def serve_spa_pair():
        return FileResponse(static_dir / "index.html")

    @app.get("/chat")
    async def serve_spa_chat():
        return FileResponse(static_dir / "index.html")

    @app.get("/chat/{path:path}")
    async def serve_spa_chat_path(path: str):
        return FileResponse(static_dir / "index.html")

    @app.get("/settings")
    async def serve_spa_settings():
        return FileResponse(static_dir / "index.html")

    @app.get("/workspace")
    async def serve_spa_workspace():
        return FileResponse(static_dir / "index.html")

    @app.get("/favicon.svg")
    async def serve_favicon():
        return FileResponse(static_dir / "favicon.svg")

    @app.get("/sw.js")
    async def serve_service_worker():
        return FileResponse(static_dir / "sw.js", media_type="application/javascript")

    @app.get("/manifest.json")
    async def serve_manifest():
        return FileResponse(static_dir / "manifest.json", media_type="application/json")


if __name__ == "__main__":
    from app.core.instance_lock import acquire_or_exit
    from app.serve import run

    # One process per data directory (#2050): before any listener, log file,
    # migration, registration or background loop. Exits if another holds it.
    acquire_or_exit(settings.effective_data_dir)
    run(app, settings)
