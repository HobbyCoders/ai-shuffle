"""
Resource Monitor - Periodic logging of system resource usage.

Logs resource counts (dict sizes, connection counts, pool sizes) at regular
intervals to help diagnose progressive slowdown issues. All metrics are
logged at INFO level with a consistent prefix for easy grep filtering.

Usage:
    from app.core.resource_monitor import start_resource_monitor, stop_resource_monitor

    # In lifespan:
    task = await start_resource_monitor(interval_seconds=300)
    yield
    await stop_resource_monitor(task)
"""

import asyncio
import logging
import os
import sys
import time
from collections import Counter
from typing import Optional

logger = logging.getLogger(__name__)

# Prefix all resource monitor logs for easy filtering
_PREFIX = "[ResourceMonitor]"

# Track monitor start time for uptime reporting
_start_time: float = 0.0

# Snapshot counter for trend tracking
_snapshot_count: int = 0

# --- Memory warnings follow the SETTLED level, not raw samples ---
# Raw RSS is spiky: on an always-on worker a background pass every ~5.5 min
# pushed it up 230-475 MB and the memory went back to the OS within a minute,
# while the monitor samples every 300 s. The lowest sample in an hour (12
# ticks) misses those spikes, so it is the level the process settles at.
_SETTLED_WINDOW_SECONDS = 3600
# An hour counts only with at least half its 12 ticks. The monitor catches a
# spike about once an hour, so six samples that are all spikes do not happen;
# a window the machine slept through most of (a desktop install) is thin, and
# its few samples may be nothing but a spike.
_SETTLED_MIN_SAMPLES = 6
# A settled level that rises across three consecutive one-hour windows (the
# warm-up hour excluded) by more than this is worth one warning per run. Below
# the slowest real rise measured over two hours (12 MB/h while idle, 24 MB)
# and the smallest real step (+25 MB); far above the few MB the settled level
# moves on a flat run.
_SETTLED_RISE_MARGIN_MB = 20.0
# The size warning: the settled level above this share of the memory the
# process can actually use (container limit, else the machine). Half, because
# the session CLIs, browsers and (in the Docker image) the database share that
# memory with the backend.
_SETTLED_SHARE_OF_LIMIT = 0.5


class _SettledMemory:
    """Lowest RSS sample per one-hour window of this process run."""

    def __init__(self):
        self._origin: Optional[float] = None
        self._window: Optional[int] = None
        self._window_min = 0.0
        self._window_samples = 0
        # The last three windows with enough samples: (window index, min MB).
        # A thin window is dropped, so it leaves a hole in the indices.
        self.completed: list[tuple[int, float]] = []

    def add(self, now: float, rss_mb: float) -> None:
        if self._origin is None:
            self._origin = now
        window = int((now - self._origin) // _SETTLED_WINDOW_SECONDS)
        if window != self._window:
            if self._window is not None and self._window_samples >= _SETTLED_MIN_SAMPLES:
                self.completed.append((self._window, self._window_min))
                del self.completed[:-3]
            self._window, self._window_min, self._window_samples = window, rss_mb, 1
        else:
            self._window_min = min(self._window_min, rss_mb)
            self._window_samples += 1

    def settled_mb(self) -> Optional[float]:
        """The last full hour's settled level (None until one has passed)."""
        return self.completed[-1][1] if self.completed else None

    def rise(self) -> Optional[tuple[float, float]]:
        """(from, to) when the last three full windows after the warm-up hour
        are consecutive (no thin or skipped hour between them), never fall,
        and rise by more than the margin."""
        if len(self.completed) < 3:
            return None
        (i, a), (j, b), (k, c) = self.completed
        if i < 1 or (j, k) != (i + 1, i + 2):
            return None
        if b >= a and c >= b and c - a > _SETTLED_RISE_MARGIN_MB:
            return a, c
        return None


_settled_memory = _SettledMemory()
# Once per process run, and once per crossing: the monitor's own state, so the
# on-demand diagnostics view (which calls _check_warnings too) never uses up a
# warning the log should get.
_settled_rise_warned = False
_settled_over_share = False
_RISE_TEMPLATE = ("Settled RSS rose from %.0fMB to %.0fMB over three consecutive "
                  "hours - possible memory leak (warned once per run)")
_SIZE_TEMPLATE = "Settled RSS is %.0fMB, over %.0f%% of the %.0fMB memory available (%s)"

# --- Long streaming: a warning only when the turn has gone quiet ---
# A busy orchestration streams for hours while producing output all the time,
# so elapsed streaming time alone is an observation (INFO). A turn with no
# output for this long, and not waiting on the person, is likely wedged: a
# warning, well before the progress watchdog ends it (30 minutes by default).
_STALLED_STREAM_SECONDS = 600
# More asyncio tasks than this is only a warning when the event loop also lags
# by more than _LOOP_LAG_WARN_MS: many tasks on a responsive loop are load
# (busy sessions, sync, watches), not a leak that hurts anything yet.
_TASKS_WARN_COUNT = 100
_LOOP_LAG_WARN_MS = 100


def _silent_seconds(session_id: str) -> Optional[float]:
    """Seconds since this session's live turn last produced any event; 0 while
    it waits on the person; None when no live turn here can say (unknown)."""
    try:
        from app.core import session_runtime

        runtime = session_runtime.get_live_runtime(session_id)
        if runtime is None:
            return None
        if session_runtime._awaiting_user_input(session_id):
            return 0.0
        return max(0.0, time.perf_counter() - runtime._last_progress_at)
    except Exception:  # noqa: BLE001 - unknown, which keeps the warning
        return None


def _stream_is_stalled(silent: Optional[float]) -> bool:
    """Unknown counts as stalled, so a turn nothing can vouch for still warns."""
    return silent is None or silent >= _STALLED_STREAM_SECONDS


_memory_limit_cache: Optional[tuple[float, str]] = None
_memory_limit_read = False


def _read_text(path: str) -> str:
    with open(path) as f:
        return f.read()


def _machine_memory_mb() -> Optional[float]:
    """Physical memory of the machine in MB (Linux, macOS and Windows)."""
    try:
        import psutil
        return psutil.virtual_memory().total / (1024 * 1024)
    except Exception:
        pass
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / (1024 * 1024)
    except (AttributeError, OSError, ValueError):
        return None


def _read_memory_limit() -> Optional[tuple[float, str]]:
    """(MB, source) of the memory this process can use: the container's cgroup
    limit when it has one (v2, then v1), else the machine's memory."""
    machine = _machine_memory_mb()
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            raw = _read_text(path).strip()
        except (OSError, ValueError):
            continue
        if not raw.isdigit():
            continue  # "max": no limit
        limit = int(raw) / (1024 * 1024)
        # cgroup v1 writes "no limit" as a number near 2**63 bytes.
        if limit < (machine or 2 ** 40):
            return limit, "cgroup"
    return (machine, "machine") if machine else None


def _memory_limit() -> Optional[tuple[float, str]]:
    global _memory_limit_cache, _memory_limit_read
    if not _memory_limit_read:
        _memory_limit_cache = _read_memory_limit()
        _memory_limit_read = True
    return _memory_limit_cache

# Process names of the CLI a delegated session runs. Only the backend's DIRECT
# children with one of these names can be a session subprocess; everything
# else in the tree (postgres, cloudflared, agent tool and Monitor shells, the
# browser MCP, a session CLI's own children) is not one.
_SESSION_CLI_NAMES = frozenset({"claude", "claude.exe"})
# A CLI younger than this may still be connecting, before the pool records it.
_UNTRACKED_CLI_MIN_AGE_SECONDS = 120.0


def _untracked_session_clis(tracked_pids: set[int]) -> tuple[int, int]:
    """(session CLIs that are direct children, those no pooled session owns).

    A CLI the pool does not own and that is older than the connect window is
    what a real subprocess leak looks like. Blocking psutil walk: call it off
    the event loop.
    """
    import psutil

    total = untracked = 0
    now = time.time()
    for child in psutil.Process(os.getpid()).children(recursive=False):
        try:
            if child.name().lower() not in _SESSION_CLI_NAMES:
                continue
            total += 1
            if (child.pid not in tracked_pids
                    and now - child.create_time() >= _UNTRACKED_CLI_MIN_AGE_SECONDS):
                untracked += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return total, untracked


async def _collect_metrics() -> dict:
    """Collect all resource metrics from across the application."""
    metrics = {}

    # Read existing browser state only: no get(), CDP request or actor startup.
    from app.core import browser_control, browser_runtime
    brokers = tuple(browser_control._brokers.values())
    metrics["browser_actors"] = len(browser_runtime._runtimes)
    metrics["browser_active_calls"] = sum(r.active for r in browser_runtime._runtimes.values())
    metrics["browser_viewers"] = sum(len(b.viewers) for b in brokers)
    metrics["browser_tabs_reported"] = sum(len(b.state["tabs"]) for b in brokers if b.state["available"])
    metrics["browser_available_workspaces"] = sum(bool(b.state["available"]) for b in brokers)
    metrics["browser_tab_counts_are_last_reported"] = True

    # Count all adapters, including those retained outside the session pool.
    from app.core.provider.harness_adapter import HarnessAdapter
    adapters = tuple(HarnessAdapter._instances)
    metrics["harness_adapters"] = len(adapters)
    metrics["harness_adapters_with_store"] = sum(a._store is not None for a in adapters)
    by_provider = {}
    for adapter in adapters:
        provider = adapter.provider_kind or "unknown"
        group = by_provider.setdefault(provider, dict(adapters=0, adapters_with_store=0,
            retained_nodes=0, message_json_bytes=0, event_cache_estimated_bytes=0,
            windowed_sessions=0, stores_without_json_byte_counter=0))
        group["adapters"] += 1
        store = adapter._store
        if store is None:
            continue
        group["adapters_with_store"] += 1
        stats = getattr(store, "cache_stats", None)
        if callable(stats):
            for key, value in stats().items():
                group[key] += value
        else:
            group["retained_nodes"] += sum(map(len, getattr(store, "_nodes", {}).values()))
            group["stores_without_json_byte_counter"] += 1
    metrics["harness_cache_by_provider"] = by_provider
    metrics["harness_retained_nodes"] = sum(g["retained_nodes"] for g in by_provider.values())
    metrics["harness_retained_message_json_bytes"] = sum(g["message_json_bytes"] for g in by_provider.values())
    try:
        from app.core.session_pool import _session_pool
        pooled = {id(state.adapter) for state in _session_pool._pool.values()} if _session_pool else set()
        # Every adapter the pool does not hold, store or not: a disconnected
        # adapter kept alive by a leftover reference has no store (#2082).
        metrics["harness_adapters_outside_pool"] = sum(id(a) not in pooled for a in adapters)
        metrics["harness_stored_adapters_outside_pool"] = sum(
            a._store is not None and id(a) not in pooled for a in adapters)
    except Exception as e:
        logger.debug(f"{_PREFIX} Failed to count adapters outside the session pool: {e}")
    del adapters

    # --- Session Pool ---
    try:
        from app.core.session_pool import (
            get_session_pool, _session_pool, is_subprocess_alive, subprocess_pid,
        )
        from datetime import datetime as dt_cls, timezone as tz_cls
        if _session_pool is not None:
            pool = get_session_pool()
            metrics["pool_size"] = len(pool._pool)
            # The WARM size: how many idle subprocess sessions stay pooled. Not
            # a concurrency limit; busy sessions grow the pool past it.
            metrics["pool_max_size"] = pool._max_size
            metrics["pool_delegated"] = pool.delegated_size
            # The real limit on new subprocess sessions (resource guards).
            refusal = pool.admission_check()
            if refusal:
                metrics["pool_admission_refusal"] = refusal
            # Evicted CLIs still exiting hold no slot, but they are live processes.
            closing_pids = pool.closing_pids()
            metrics["pool_closing"] = len(closing_pids)
            tracked_pids = {p for p in map(subprocess_pid, list(pool._pool.values())) if p} | closing_pids
            try:
                (metrics["session_cli_processes"],
                 metrics["session_cli_untracked"]) = await asyncio.to_thread(
                    _untracked_session_clis, tracked_pids)
            except Exception as e:  # psutil missing or unreadable: no leak signal
                logger.debug(f"{_PREFIX} Failed to count session CLI processes: {e}")
            # Count streaming sessions in pool
            pool_streaming = sum(1 for s in pool._pool.values() if s.is_streaming)
            metrics["pool_streaming"] = pool_streaming
            metrics["pool_connected"] = sum(1 for s in pool._pool.values() if s.is_connected)
            for state in pool._pool.values():
                engine = getattr(state.adapter, "_engine", None)
                bus = getattr(engine, "bus", None)
                if bus is not None:
                    for key, value in bus.memory_stats().items():
                        metrics[key] = metrics.get(key, 0) + value
            # Count dead subprocesses (connected flag set but process is gone)
            pool_dead = sum(
                1 for s in pool._pool.values()
                if s.is_connected and not is_subprocess_alive(s)
            )
            metrics["pool_dead_subprocesses"] = pool_dead
            # Track longest-running streaming session duration
            # and how many of the long ones have gone quiet (or have no live
            # turn to ask): the ones the long-streaming warning is for.
            now_utc = dt_cls.now(tz_cls.utc)
            max_streaming_secs = 0.0
            stalled = 0
            for sid, s in list(pool._pool.items()):
                if s.is_streaming:
                    started = s.streaming_started_at or s.last_activity
                    duration = (now_utc - started).total_seconds()
                    max_streaming_secs = max(max_streaming_secs, duration)
                    if duration >= _STALLED_STREAM_SECONDS and _stream_is_stalled(_silent_seconds(sid)):
                        stalled += 1
            if max_streaming_secs > 0:
                metrics["pool_max_streaming_seconds"] = round(max_streaming_secs, 0)
            if stalled:
                metrics["pool_stalled_streaming"] = stalled
    except Exception as e:
        logger.debug(f"{_PREFIX} Failed to collect session pool metrics: {e}")

    # --- Host memory (Linux) ---
    # The server's own RSS stays flat while agents' children fill the host
    # (#436), so the whole-host figure is the one that shows an OOM coming.
    try:
        from app.core.session_pool import _host_available_mb
        host_available = _host_available_mb()
        if host_available is not None:
            metrics["host_available_mb"] = round(host_available)
    except Exception as e:
        logger.debug(f"{_PREFIX} Failed to read host available memory: {e}")

    # --- Database connection pool (PostgreSQL) ---
    # Distinct from the SDK "session pool" above. db_pool_in_use is the
    # exhaustion/leak indicator: if it sits at db_pool_max the next DB call
    # raises "connection pool exhausted".
    try:
        from app.db.base import pool_stats, pressure_stats
        db_stats = pool_stats()
        if db_stats is not None:
            metrics["db_pool_in_use"] = db_stats["in_use"]
            metrics["db_pool_idle"] = db_stats["idle"]
            metrics["db_pool_max"] = db_stats["max"]
        pressure = pressure_stats()
        if pressure is not None:
            metrics.update({f"db_pool_{key}": value for key, value in pressure.items()})
    except Exception as e:
        logger.debug(f"{_PREFIX} Failed to collect DB pool metrics: {e}")

    # --- Sync Engine ---
    try:
        from app.core.sync_engine import sync_engine
        metrics["sync_connections"] = len(sync_engine._connections)
        metrics["sync_total_devices"] = sum(
            len(devices) for devices in sync_engine._connections.values()
        )
        metrics["sync_user_connections"] = len(sync_engine._user_connections)
    except Exception as e:
        logger.debug(f"{_PREFIX} Failed to collect sync engine metrics: {e}")

    # --- Automation Manager ---
    try:
        from app.core.automation_manager import automation_manager
        metrics["automation_running"] = len(automation_manager._running)
        # Check for done tasks still in _running
        done_automations = sum(1 for t in automation_manager._running.values() if t.done())
        metrics["automation_done_not_cleaned"] = done_automations
    except Exception as e:
        logger.debug(f"{_PREFIX} Failed to collect automation metrics: {e}")

    # --- Process-level metrics ---
    # Prefer psutil (cross-platform, and gives child-process RSS so a leak in the
    # bundled Node CLI / spawned Chrome subprocesses is visible — not just our own
    # heap). Fall back to /proc on Linux so a container without psutil still reports
    # at least its own RSS instead of silently dropping all memory metrics.
    try:
        from app.core.process_metrics import collect_process_metrics
        process_metrics = await asyncio.to_thread(collect_process_metrics)
        groups = process_metrics["groups"]
        backend = groups.get("backend", {})
        rss_mb = round(backend.get("rss_mib", 0), 1)
        metrics["process_rss_mb"] = rss_mb
        metrics["process_threads"] = backend.get("threads", 0)
        metrics["child_processes"] = sum(g["processes"] for k, g in groups.items() if k != "backend")
        child_rss_mb = sum(g["rss_mib"] for k, g in groups.items() if k != "backend")
        metrics["child_rss_mb"] = round(child_rss_mb, 1)
        metrics["tree_rss_mb"] = round(rss_mb + child_rss_mb, 1)
        metrics["tree_rss_scope"] = "backend_tree"
        metrics["tree_rss_counts_shared_pages_multiple_times"] = True
    except ImportError:
        # psutil not installed — fall back to /proc for our own RSS (Linux only).
        try:
            with open(f"/proc/{os.getpid()}/status") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        # VmRSS is reported in kB.
                        metrics["process_rss_mb"] = round(int(line.split()[1]) / 1024, 1)
                        break
        except Exception:
            pass  # non-Linux without psutil: no RSS available
    except Exception as e:
        logger.debug(f"{_PREFIX} Failed to collect process metrics: {e}")

    # --- Settled RSS (lowest sample per hour) and the memory it can use ---
    rss_mb = metrics.get("process_rss_mb", 0)
    if rss_mb > 0:
        _settled_memory.add(time.monotonic(), rss_mb)
        settled = _settled_memory.settled_mb()
        if settled is not None:
            metrics["rss_settled_mb"] = round(settled, 1)
        rise = _settled_memory.rise()
        if rise is not None:
            metrics["rss_settled_rise_from_mb"] = round(rise[0], 1)
    limit = _memory_limit()
    if limit is not None:
        metrics["memory_limit_mb"] = round(limit[0], 1)
        metrics["memory_limit_source"] = limit[1]

    # --- asyncio task count ---
    try:
        all_tasks = asyncio.all_tasks()
        metrics["asyncio_tasks"] = len(all_tasks)
        metrics["asyncio_tasks_by_coroutine"] = _task_census(all_tasks)
    except Exception:
        pass

    # --- Event loop responsiveness ---
    try:
        lag_start = time.monotonic()
        await asyncio.sleep(0)  # Yield to event loop
        lag = time.monotonic() - lag_start
        metrics["event_loop_lag_ms"] = round(lag * 1000, 1)
    except Exception:
        pass

    # --- File descriptors ---
    try:
        fd_path = f"/proc/{os.getpid()}/fd"
        if os.path.isdir(fd_path):
            metrics["open_file_descriptors"] = len(os.listdir(fd_path))
    except Exception:
        pass

    # --- Git caches ---
    try:
        from app.core.git_cache import _git_cache
        metrics.update(_git_cache.memory_stats())
    except Exception:
        pass
    try:
        from app.api.git_helpers import _repo_record_cache
        metrics["repo_record_cache_entries"] = len(_repo_record_cache)
    except Exception:
        pass

    # --- Python GC stats (detect reference cycle pressure) ---
    try:
        import gc
        counts = gc.get_count()
        metrics["gc_gen0"] = counts[0]
        metrics["gc_gen1"] = counts[1]
        metrics["gc_gen2"] = counts[2]
        # gc.get_stats() is O(1), unlike gc.get_objects() which is O(n)
        stats = gc.get_stats()
        metrics["gc_gen2_collections"] = stats[2].get("collections", 0)
        metrics["gc_gen2_uncollectable"] = stats[2].get("uncollectable", 0)
    except Exception:
        pass

    # --- Git thread pool ---
    try:
        from app.api.git_helpers import _git_executor
        metrics["git_pool_queue_depth"] = _git_executor._work_queue.qsize()
        metrics["git_pool_threads_active"] = len(_git_executor._threads)
    except Exception:
        pass

    # --- Handler accumulation tracking ---
    try:
        from app.core.permission_handler import permission_handler
        metrics["perm_session_rules"] = len(permission_handler._session_rules)
    except Exception:
        pass

    try:
        metrics.update(_retention_metrics())
    except Exception:
        logger.debug("Retention metrics unavailable", exc_info=True)
    return metrics


def _task_census(tasks) -> dict:
    """Bounded code-name counts, never task names/locals/session identifiers."""
    counts = Counter()
    for task in tasks:
        coro = task.get_coro()
        code = getattr(coro, "cr_code", None) or getattr(coro, "gi_code", None)
        counts[code.co_qualname if code is not None else "other"] += 1
    result = dict(counts.most_common(20))
    remainder = sum(counts.values()) - sum(result.values())
    if remainder:
        result["<remaining>"] = remainder
    return result


def _retention_metrics() -> dict:
    """Read only already-loaded registries; no DB, payload scans or GC walk.

    These counters distinguish reachable state from allocator high-water RSS.
    Byte counts are the caches' insertion-time estimates, NOT heap measurements.
    """
    metrics = {}
    try:
        module = sys.modules.get("app.core.jsonl_parser")
        if module is not None:
            for name in ("_parse_cache", "_store_parse_cache"):
                cache = getattr(module, name)
                metrics[f"{name.lstrip('_')}_entries"] = len(cache)
                metrics[f"{name.lstrip('_')}_estimated_bytes"] = cache.current_bytes
    except Exception:
        logger.debug("Retention metric section unavailable", exc_info=True)
    try:
        module = sys.modules.get("app.core.session_runtime")
        if module is not None:
            metrics["session_reader_locks"] = len(module._reader_locks)
            metrics["session_live_runtimes"] = len(module._live_runtimes)
            metrics["session_executions"] = len(module._executions)
            metrics["session_idle_readers"] = len(module._idle_readers)
            metrics["session_done_idle_readers"] = sum(t.done() for t in module._idle_readers.values())
    except Exception:
        logger.debug("Retention metric section unavailable", exc_info=True)
    try:
        module = sys.modules.get("app.core.event_gateway")
        if module is not None and module._gateway is not None:
            metrics.update(module._gateway.memory_stats())
    except Exception:
        logger.debug("Retention metric section unavailable", exc_info=True)
    try:
        module = sys.modules.get("app.core.detached_tasks")
        if module is not None:
            metrics["detached_tasks"] = len(module._DETACHED_TASKS)
    except Exception:
        logger.debug("Retention metric section unavailable", exc_info=True)
    try:
        module = sys.modules.get("app.network.transport")
        if module is not None:
            for name in ("_session_interests", "_session_watermarks", "_applying", "_links"):
                metrics[f"network{name}"] = len(getattr(module, name))
    except Exception:
        logger.debug("Retention metric section unavailable", exc_info=True)
    try:
        module = sys.modules.get("app.core.task_persistence")
        if module is not None:
            metrics["task_persistence_pending"] = len(module._pending)
    except Exception:
        logger.debug("Retention metric section unavailable", exc_info=True)
    try:
        module = sys.modules.get("app.mcp.builtin_tools")
        if module is not None:
            tasks = list(module._background_tasks.values())
            metrics["monitor_shells"] = len(tasks)
            metrics["monitor_running_shells"] = sum(t.is_running() for t in tasks)
            metrics["monitor_buffered_lines"] = sum(len(t.lines) for t in tasks)
    except Exception:
        logger.debug("Retention metric section unavailable", exc_info=True)
    return metrics


def _format_metrics(metrics: dict) -> str:
    """Format metrics into a readable log line."""
    parts = []
    for key, value in sorted(metrics.items()):
        parts.append(f"{key}={value}")
    return " ".join(parts)


def _check_warnings(metrics: dict) -> list[str]:
    """Check metrics for concerning values and return warning messages."""
    return [template % args for template, args in _check_warning_records(metrics)]


def _check_warning_records(metrics: dict) -> list[tuple[str, tuple]]:
    """The warnings as (template, args) pairs.

    The monitor logs them argument-style, so every tick's warning keeps one
    template and its repeats group in the error log instead of each new
    number making a new row.
    """
    warnings = []

    # Done cleanup tasks indicate cleanup tasks that completed but weren't removed from dict
    done_cleanups = metrics.get("ws_done_cleanup_tasks", 0)
    if done_cleanups > 0:
        warnings.append(("websocket has %s completed cleanup tasks still in tracking dict", (done_cleanups,)))

    # Done automations still in _running
    done_auto = metrics.get("automation_done_not_cleaned", 0)
    if done_auto > 0:
        warnings.append(("automation_manager has %s completed tasks still in _running dict", (done_auto,)))

    # Settled memory above a share of what the process can use. The settled
    # level, not a raw sample: a raw sample may be a spike handed back within
    # a minute.
    settled = metrics.get("rss_settled_mb")
    limit_mb = metrics.get("memory_limit_mb")
    if settled is not None and limit_mb and settled > _SETTLED_SHARE_OF_LIMIT * limit_mb:
        warnings.append((_SIZE_TEMPLATE, (settled, _SETTLED_SHARE_OF_LIMIT * 100, limit_mb,
                                          metrics.get("memory_limit_source", "machine"))))

    # Host close to the kernel OOM killer: warn at twice the admission floor,
    # before new top-level sessions start being refused at the floor itself.
    host_available = metrics.get("host_available_mb")
    if host_available is not None:
        try:
            from app.core.config import settings
            floor_mb = int(getattr(settings, "sdk_admission_min_available_mb", 0) or 0)
        except Exception:
            floor_mb = 0
        if floor_mb > 0 and host_available < 2 * floor_mb:
            warnings.append((
                "Host memory low: %sMB available "
                "(new sessions are refused below %sMB)",
                (host_available, floor_mb),
            ))

    # Too many asyncio tasks while the loop lags (alone: _check_info_records)
    task_count = metrics.get("asyncio_tasks", 0)
    lag = metrics.get("event_loop_lag_ms", 0)
    if task_count > _TASKS_WARN_COUNT and lag > _LOOP_LAG_WARN_MS:
        warnings.append(("%s asyncio tasks active with %sms event loop lag - possible task leak",
                         (task_count, lag)))

    # Subprocess leak: a session CLI still running that no pooled session owns.
    # child_processes is NOT compared with the pool: it counts every descendant
    # (each CLI's own children, postgres, tunnels, tool and Monitor shells,
    # the browser MCP), so it outgrows the session count with no leak at all.
    untracked = metrics.get("session_cli_untracked", 0)
    if untracked > 0:
        warnings.append((
            "%s session CLI subprocess(es) not owned by any pooled "
            "session - possible subprocess leak",
            (untracked,),
        ))

    # New subprocess sessions refused. pool_max_size is only the WARM size
    # (idle sessions kept); busy sessions grow past it by design, so reaching
    # it is not a problem. The admission guards are the real limit.
    refusal = metrics.get("pool_admission_refusal")
    if refusal:
        warnings.append(("New subprocess sessions are being refused: %s", (refusal,)))

    # DB connection pool near/at exhaustion. Warn early (>=80%) so a slow
    # slot leak is visible before it surfaces as "connection pool exhausted".
    db_in_use = metrics.get("db_pool_in_use")
    db_max = metrics.get("db_pool_max", 0)
    if db_in_use is not None and db_max and db_in_use >= 0.8 * db_max:
        warnings.append((
            "DB connection pool near capacity (%s/%s) - "
            "possible slot leak or insufficient db_pool_max",
            (db_in_use, db_max),
        ))

    # Dead subprocesses in pool (connected flag but process gone)
    pool_dead = metrics.get("pool_dead_subprocesses", 0)
    if pool_dead > 0:
        warnings.append(("Session pool has %s dead subprocess(es) - eviction will clean these", (pool_dead,)))

    # Long-streaming sessions (OBSERVE-ONLY — the monitor does NOT evict these;
    # a long stream may be a legitimately busy multi-subagent orchestration).
    # A warning only while some streaming session has gone quiet (see
    # _STALLED_STREAM_SECONDS); otherwise an observation in _check_info_records.
    max_stream_secs = metrics.get("pool_max_streaming_seconds", 0)
    stalled = metrics.get("pool_stalled_streaming", 0)
    if max_stream_secs > 600 and stalled:  # 10 minutes
        warnings.append((
            "Longest streaming session: %.0fs; %s streaming session(s) with no output "
            "for %ss (observe-only — not evicted)",
            (max_stream_secs, stalled, _STALLED_STREAM_SECONDS),
        ))

    # Settled level rising hour after hour (see _SettledMemory.rise)
    rise_from = metrics.get("rss_settled_rise_from_mb")
    if rise_from is not None and settled is not None:
        warnings.append((_RISE_TEMPLATE, (rise_from, settled)))

    # Event loop lag
    if lag > _LOOP_LAG_WARN_MS:
        warnings.append(("Event loop lag is %sms - asyncio may be congested", (lag,)))

    # File descriptor growth
    fds = metrics.get("open_file_descriptors", 0)
    if fds > 500:
        warnings.append(("%s open file descriptors - possible FD leak", (fds,)))

    # GC uncollectable objects (reference cycles that can't be freed)
    uncollectable = metrics.get("gc_gen2_uncollectable", 0)
    if uncollectable > 0:
        warnings.append(("%s uncollectable objects in GC gen2 - reference cycle leak", (uncollectable,)))

    # Git pool saturation
    git_queue = metrics.get("git_pool_queue_depth", 0)
    if git_queue > 4:
        warnings.append(("Git thread pool queue depth is %s - operations are backing up", (git_queue,)))

    return warnings


def _check_info_records(metrics: dict) -> list[tuple[str, tuple]]:
    """Observations below the warning bar, as (template, args) for an INFO
    line: the same conditions _check_warning_records reports once they come
    with a stall or loop lag."""
    infos = []
    task_count = metrics.get("asyncio_tasks", 0)
    if task_count > _TASKS_WARN_COUNT and metrics.get("event_loop_lag_ms", 0) <= _LOOP_LAG_WARN_MS:
        infos.append(("%s asyncio tasks active (event loop responsive)", (task_count,)))
    max_stream_secs = metrics.get("pool_max_streaming_seconds", 0)
    if max_stream_secs > 600 and not metrics.get("pool_stalled_streaming", 0):
        infos.append(("Longest streaming session: %.0fs (still producing output)", (max_stream_secs,)))
    return infos


async def _cleanup_evicted_sessions(session_ids: list[str], cleaned: dict, reason: str) -> None:
    """Tear down per-session registry/shell/handler state for evicted pool sessions.

    When the session pool evicts a session (dead subprocess or idle), the
    per-session task registry and Monitor shells must also be cleaned up.
    Without this, registry rows and shell subprocesses accumulate. (V2: there
    is no in-memory message buffer to purge — render state lives in the
    durable event log, and busy truth is the runs table.)

    NOTE: this is NEVER called for live/streaming sessions — the monitor no
    longer force-evicts streaming sessions on a timer (see report_long_streaming).
    """
    # ``dead`` (subprocess died) is the only reason that can remove a session
    # PARKED on in-flight background work — normal ``lru``/``idle`` eviction
    # skip parked sessions, and the pool never force-evicts a busy one. Here
    # the pooled adapter is already gone, so the parked work can never deliver
    # its terminal notification: the background-work guard below would refuse
    # teardown FOREVER, leaking the registry and stranding the UI's task strip.
    # Force the teardown so the orphaned tasks are reaped to killed.
    force = reason == "dead"
    for session_id in session_ids:
        try:
            from app.core import streaming_status
            from app.core.turn_finalize import persist_turn_end_state
            from app.core.task_registry import task_registry

            # Durable end-of-turn writes first if still busy (runs-table read) —
            # replaces the old in-memory end_streaming call. The stale run
            # lease itself self-heals via TTL.
            if streaming_status.has_active_run(session_id):
                await persist_turn_end_state(session_id)

            if force:
                # The pooled adapter is gone — in-flight background work can never
                # finish on its own. Reap it to "killed" so the taskbar shows
                # the failure (the registry retains killed rows for a short
                # window past clear_session — see task_registry.get_visible).
                # Shutdown-origin attribution: a force reap during server
                # teardown is a restart consequence, not a task failure.
                from app.core import startup as _startup
                from app.core.task_registry import (
                    SERVER_SHUTDOWN_SUMMARY,
                    SERVER_SHUTDOWN_REASON,
                )
                _shutdown_reap = getattr(_startup, "is_shutting_down", False)
                reaped = 0
                for rec in task_registry.get_active(session_id):
                    if _shutdown_reap:
                        task_registry.complete_task(
                            session_id, rec["id"], "killed",
                            summary=SERVER_SHUTDOWN_SUMMARY,
                            reason=SERVER_SHUTDOWN_REASON,
                        )
                    else:
                        task_registry.complete_task(session_id, rec["id"], "killed")
                    reaped += 1
                if reaped:
                    logger.warning(
                        f"{_PREFIX} Force-cleanup of session {session_id}: reaped "
                        f"{reaped} orphaned background task(s) to killed "
                        f"(SDK client destroyed; work cannot complete)"
                    )
            if not force and (
                task_registry.has_active_background_work(session_id)
                or task_registry.has_running_monitor_shell(session_id)
            ):
                # A session parked on background work keeps its registry
                # until the work completes (a later turn end, eviction, or
                # sweep clears it) — this only DEFERS removal, never blocks it.
                # Monitor shells defer too: they are OS processes independent
                # of the pooled client (they deliberately don't PIN the pool),
                # and their completion watcher wakes the parked parent through
                # a durable turn — but only while the registry still holds the
                # task's OWN-lane mark. Clearing + reaping here killed a live
                # CI watcher 3.5 minutes into a routine idle eviction and left
                # its task "running" forever (the terminal frame was suppressed
                # as not-own work once the marks were wiped).
                logger.info(
                    f"{_PREFIX} Skipping registry teardown of session "
                    f"{session_id}: active background task(s)"
                )
            else:
                # Drop the registry bucket, then reap any Monitor shell
                # subprocesses this session spawned (they are excluded from the
                # background-work guard, so without an explicit reap they
                # strand: the subprocess keeps running and its reader leaks).
                task_registry.clear_session(session_id)
                try:
                    from app.mcp.builtin_tools import reap_session_background_shells
                    reap_session_background_shells(session_id)
                except Exception:
                    logger.debug(
                        f"{_PREFIX} background shell reap scheduling failed",
                        exc_info=True,
                    )
                cleaned_key = f"registry_cleaned_{reason}"
                cleaned[cleaned_key] = cleaned.get(cleaned_key, 0) + 1
        except Exception as e:
            logger.debug(f"{_PREFIX} Failed to clean evicted session {session_id}: {e}")

        try:
            from app.api.ws_cleanup import cleanup_session_handlers
            await cleanup_session_handlers(session_id)
        except Exception as e:
            logger.debug(f"{_PREFIX} Failed to clean session handlers for {session_id}: {e}")


async def _on_pool_eviction(session_id: str, reason: str) -> None:
    """Eviction callback registered on the session pool (see set_eviction_callback).

    Fired from SessionPool._do_evict the moment an LRU or idle eviction removes a
    session, so the task registry + Monitor shells are torn down on the SAME
    event that ends the pooled adapter — one lifecycle, no separate timer.
    Dead-eviction does NOT route here (it bypasses _do_evict); the periodic
    sweep cleans those via _cleanup_evicted_sessions.
    """
    await _cleanup_evicted_sessions([session_id], {}, reason)


async def _periodic_cleanup() -> dict:
    """Run periodic cleanup sweeps to prevent resource accumulation.

    Returns a dict of cleanup actions taken (for logging).
    """
    cleaned = {}

    # Evict dead subprocesses from the session pool
    try:
        from app.core.session_pool import get_session_pool, _session_pool
        if _session_pool is not None:
            pool = get_session_pool()
            dead = await pool.evict_dead()
            if dead:
                cleaned["dead_pool_sessions"] = len(dead)
                # Also tear down registry/shell/handler state for dead
                # sessions — it won't be cleaned automatically
                await _cleanup_evicted_sessions(dead, cleaned, "dead")
    except Exception as e:
        logger.debug(f"{_PREFIX} Failed to evict dead pool sessions: {e}")

    # Settle orphaned durable background-task rows (periodic sibling of the
    # boot reconcile): a non-terminal row this install owns whose task the
    # in-memory registry no longer knows can never settle on its own — the UI
    # chip it renders would show "running" until the next restart.
    try:
        from app.core.startup_reconcile import settle_stale_background_task_rows
        stale_tasks = await settle_stale_background_task_rows()
        if stale_tasks:
            cleaned["stale_background_task_rows"] = stale_tasks
    except Exception as e:
        logger.debug(f"{_PREFIX} Stale background-task sweep failed: {e}")

    # Keep the on-disk process ledger current: drop exited processes and
    # remember what the live ones started, so a restart after an abrupt
    # server death can stop a dev server whose shell already exited.
    try:
        from app.core import process_ledger
        await asyncio.to_thread(process_ledger.refresh)
    except Exception as e:
        logger.debug(f"{_PREFIX} Process ledger refresh failed: {e}")

    # Park watchdog: a session parked on background work that never woke. The
    # sibling sweep above settles ORPHANED rows; this one bounds the PARK
    # itself — report it past the warn threshold, and past the hard ceiling
    # force the terminal frames so the session wakes instead of sitting
    # parked until the next restart.
    try:
        from app.core.startup_reconcile import sweep_stalled_parks
        forced_parks = await sweep_stalled_parks()
        if forced_parks:
            cleaned["forced_stalled_parks"] = forced_parks
    except Exception as e:
        logger.debug(f"{_PREFIX} Park watchdog sweep failed: {e}")

    # Evict idle sessions from the session pool.
    #
    # BELT, not braces: the pool's own idle watchdog (started below in
    # start_resource_monitor) evicts ON the deadline, so by the time this
    # 5-minute sweep runs there is normally nothing left to do. It stays because
    # it costs one dict scan and covers the case where the watchdog task died.
    # No ``max_idle_seconds`` argument — passing one would force the FLAT legacy
    # timeout and silently defeat the tiered policy.
    try:
        from app.core.session_pool import get_session_pool, _session_pool
        if _session_pool is not None:
            pool = get_session_pool()
            idle = await pool.evict_idle()
            if idle:
                cleaned["idle_pool_sessions"] = len(idle)
    except Exception as e:
        logger.debug(f"{_PREFIX} Failed to evict idle pool sessions: {e}")

    # OBSERVE-ONLY: report (do NOT evict) sessions streaming for a long time.
    #
    # We deliberately do NOT force-terminate live/streaming sessions on a timer.
    # Elapsed streaming time cannot distinguish a legitimately busy long
    # orchestration (e.g. one orchestrator driving 30+ subagents overnight) from
    # a genuinely hung session. The previous timer-based eviction SIGTERM'd a
    # healthy orchestrator mid-run in production: it killed the SDK subprocess,
    # discarded the 161-message in-memory transcript, truncated the Postgres
    # mirror, and orphaned the subagent child trees — the watchdog created the
    # very leak it existed to detect. The SDK owns query lifecycle and is the
    # ONLY thing that ends a live session (completion or user interrupt);
    # genuinely dead subprocesses are handled by evict_dead() + the dead-tree
    # reaper below. So here we only emit an observation: INFO while the turn
    # keeps producing output, a warning once it has gone quiet (or no live turn
    # here can say), see _STALLED_STREAM_SECONDS.
    try:
        from app.core.session_pool import get_session_pool, _session_pool
        if _session_pool is not None:
            pool = get_session_pool()
            long_streaming = pool.report_long_streaming(warn_after_seconds=600)
            for session_id, secs in long_streaming:
                silent = _silent_seconds(session_id)
                logger.log(
                    logging.WARNING if _stream_is_stalled(silent) else logging.INFO,
                    "%s session %s streaming for %.0fs, last output %s "
                    "(observe-only — NOT evicting; SDK owns lifecycle)",
                    _PREFIX, session_id, secs,
                    "unknown" if silent is None else f"{silent:.0f}s ago",
                    extra={"session_id": session_id},
                )
            if long_streaming:
                cleaned["long_streaming_observed"] = len(long_streaming)
    except Exception as e:
        logger.debug(f"{_PREFIX} Failed to report long-streaming sessions: {e}")

    # Reap PROVABLY-DEAD process trees: orphaned descendants (e.g. subagent node
    # CLIs) of SDK subprocesses that have ALREADY terminated. This is process
    # hygiene only — it operates exclusively on recorded descendant snapshots of
    # subprocesses that already exited and never signals a live session.
    try:
        from app.core.session_pool import reap_terminated_process_trees
        reaped = await reap_terminated_process_trees()
        if reaped:
            cleaned["reaped_orphan_processes"] = reaped
    except Exception as e:
        logger.debug(f"{_PREFIX} Failed to reap terminated process trees: {e}")

    # Evict sessions whose worktree directory was deleted externally
    try:
        from app.core.session_pool import get_session_pool, _session_pool
        if _session_pool is not None:
            pool = get_session_pool()
            orphaned = await pool.evict_orphaned_worktree_sessions()
            if orphaned:
                cleaned["orphaned_worktree_sessions"] = len(orphaned)
    except Exception as e:
        logger.debug(f"{_PREFIX} Failed to evict orphaned worktree sessions: {e}")

    # Clean up done automation tasks from _running
    try:
        from app.core.automation_manager import automation_manager
        async with automation_manager._lock:
            done_auto_ids = [aid for aid, task in automation_manager._running.items() if task.done()]
            for aid in done_auto_ids:
                del automation_manager._running[aid]
            if done_auto_ids:
                cleaned["done_automation_tasks"] = len(done_auto_ids)
    except Exception as e:
        logger.debug(f"{_PREFIX} Failed to clean automation tasks: {e}")

    # Purge expired git cache entries
    try:
        from app.core.git_cache import _git_cache
        count = _git_cache.purge_expired()
        if count:
            cleaned["git_cache_expired"] = count
    except Exception as e:
        logger.debug(f"{_PREFIX} Failed to purge git cache: {e}")

    # Purge expired repo record cache entries
    try:
        from app.api.git_helpers import _repo_record_cache, _REPO_RECORD_TTL
        import time as _time
        now = _time.monotonic()
        expired_keys = [k for k, (_, ts) in _repo_record_cache.items() if (now - ts) > _REPO_RECORD_TTL * 2]
        for k in expired_keys:
            del _repo_record_cache[k]
        if expired_keys:
            cleaned["repo_record_cache_expired"] = len(expired_keys)
    except Exception as e:
        logger.debug(f"{_PREFIX} Failed to purge repo record cache: {e}")

    return cleaned


async def reconcile_orphans_once(max_age_days: Optional[int] = None) -> list:
    """Run the orphaned-session reconciler off the event loop.

    Heals sessions whose ``sdk_session_id`` was left NULL by a mid-turn crash but
    whose transcript is intact in the session store (blank history in
    postgres_only mode). Each heal is logged at ERROR by the reconciler so the
    operator is alerted that a crash occurred. Never raises — a reconcile failure
    must not take down the monitor or startup.
    """
    try:
        from app.core.orphan_reconciler import reconcile_orphaned_sessions
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None,
            lambda: reconcile_orphaned_sessions(max_age_days=max_age_days),
        )
    except Exception as e:
        logger.error(f"{_PREFIX} orphan reconcile failed: {e}", exc_info=True)
        return []


# Monotonic timestamp of the last orphan-reconcile pass (0 = never run here).
_last_orphan_reconcile: float = 0.0


def _orphan_reconcile_interval() -> float:
    """Configured seconds between periodic orphan-reconcile passes (0 = off)."""
    try:
        from app.core.config import settings
        return float(getattr(settings, "orphan_reconcile_interval_seconds", 3600))
    except Exception:
        return 3600.0


def _orphan_reconcile_due(now: Optional[float] = None) -> bool:
    """True when the periodic orphan reconcile should run on this monitor tick.

    Returns False forever when the interval is configured to 0 (the startup pass
    still runs — this only gates the periodic one).
    """
    global _last_orphan_reconcile
    interval = _orphan_reconcile_interval()
    if interval <= 0:
        return False
    now = time.monotonic() if now is None else now
    if _last_orphan_reconcile and (now - _last_orphan_reconcile) < interval:
        return False
    _last_orphan_reconcile = now
    return True


def _log_once(records: list[tuple[str, tuple]]) -> list[tuple[str, tuple]]:
    """Drop memory warnings the log already has: the settled-level rise once
    per process run, the size warning once per crossing (it re-arms when the
    settled level falls back under the share)."""
    global _settled_rise_warned, _settled_over_share
    over_share = any(template is _SIZE_TEMPLATE for template, _ in records)
    out = []
    for template, args in records:
        if template is _RISE_TEMPLATE:
            if _settled_rise_warned:
                continue
            _settled_rise_warned = True
        elif template is _SIZE_TEMPLATE and _settled_over_share:
            continue
        out.append((template, args))
    _settled_over_share = over_share
    return out


async def _monitor_loop(interval_seconds: int):
    """Main monitoring loop."""
    global _snapshot_count, _start_time
    _start_time = time.monotonic()

    while True:
        try:
            await asyncio.sleep(interval_seconds)
            _snapshot_count += 1
            uptime_minutes = round((time.monotonic() - _start_time) / 60, 1)

            metrics = await _collect_metrics()
            formatted = _format_metrics(metrics)
            # About 8 KB every tick: DEBUG. GET /api/v1/diagnostics
            # returns the same metrics on demand, and LOG_LEVEL=DEBUG logs them.
            logger.debug(f"{_PREFIX} snapshot={_snapshot_count} uptime={uptime_minutes}m {formatted}")

            # Check for warning conditions
            for template, args in _log_once(_check_warning_records(metrics)):
                logger.warning(f"{_PREFIX} {template}", *args)
            for template, args in _check_info_records(metrics):
                logger.info(f"{_PREFIX} {template}", *args)

            # Run periodic cleanup sweeps
            cleaned = await _periodic_cleanup()
            if cleaned:
                logger.info(f"{_PREFIX} Periodic cleanup: {cleaned}")

            # Self-heal sessions orphaned by a mid-turn crash. Bounded to recent
            # sessions so the sweep stays cheap; the unbounded backfill runs once
            # at startup. Logs an ERROR per heal (recovery implies a prior crash).
            #
            # This is a RECOVERY sweep, not a hot path, so it runs on its own
            # (hourly by default) cadence rather than every monitor tick. New
            # orphans are prevented at the source by the persist-on-init write,
            # the startup pass covers the whole backlog, and the reconciler
            # memoizes inconclusive ids.
            if _orphan_reconcile_due():
                await reconcile_orphans_once(max_age_days=14)

        except asyncio.CancelledError:
            logger.info(f"{_PREFIX} Monitor stopped after {_snapshot_count} snapshots")
            raise
        except Exception as e:
            logger.error(f"{_PREFIX} Monitor error: {e}", exc_info=True)


async def start_resource_monitor(interval_seconds: int = 300) -> asyncio.Task:
    """Start the resource monitor background task.

    Args:
        interval_seconds: How often to collect and log metrics (default: 5 minutes)

    Returns:
        The background task (for cancellation in shutdown)
    """
    # Wire pool eviction → registry/shell cleanup. This makes LRU + idle
    # eviction (both funnel through SessionPool._do_evict) tear down the
    # per-session task registry and Monitor shells on the same event that ends
    # the pooled adapter — one lifecycle, no separate timer.
    try:
        from app.core.session_pool import get_session_pool
        get_session_pool().set_eviction_callback(_on_pool_eviction)
    except Exception as e:
        logger.error(f"{_PREFIX} Failed to register pool eviction callback: {e}")

    # Start the pool's deadline-driven idle watchdog. It wakes exactly on the
    # next eviction deadline (and never while the pool is empty), so RAM comes
    # back on time instead of on this task's 5-minute tick. The sweep in
    # _periodic_cleanup stays as a belt in case the watchdog task dies.
    try:
        from app.core.session_pool import get_session_pool
        get_session_pool().start_idle_watchdog()
    except Exception as e:
        logger.error(f"{_PREFIX} Failed to start pool idle watchdog: {e}")

    task = asyncio.create_task(_monitor_loop(interval_seconds))
    logger.info(f"{_PREFIX} Started (interval={interval_seconds}s)")
    return task


async def stop_resource_monitor(task: asyncio.Task):
    """Stop the resource monitor (and the pool idle watchdog it started)."""
    try:
        from app.core.session_pool import _session_pool
        if _session_pool is not None:
            await _session_pool.stop_idle_watchdog()
    except Exception as e:
        logger.debug(f"{_PREFIX} Failed to stop pool idle watchdog: {e}")
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
