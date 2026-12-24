"""
LRU Session Pool for AI provider sessions.

Keeps provider adapters alive between queries to avoid spawning a new
subprocess for every message. Bounded by max_size to limit memory usage — a
SUBPROCESS bound, so it counts delegated-lane sessions only (see
:data:`DELEGATED_LANE`); native in-process sessions are bounded by the real
resource guards in ``admission_check`` instead.

Eviction has two triggers:
  * LRU pressure — the pool is full and a new session needs to enter; and
  * the TIERED IDLE POLICY (:class:`IdlePolicy`) — a recency tier, a
    last-device-disconnect grace, and an activity floor, enforced by a
    deadline-driven watchdog that sleeps exactly until the next deadline (and
    not at all while the pool is empty), so a subprocess's ~100-300MB is
    released when it goes stale rather than on some unrelated 5-minute tick.

The lifecycle is: connect() -> [query() -> receive_events()]* -> disconnect()
This module keeps adapters in the [query -> receive_events]* phase between
user messages, avoiding repeated subprocess spawns and JSONL history replays.
"""

import asyncio
import inspect
import logging
import os
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Dict, Any, Callable, Awaitable

from app.core.agent_types import AgentOptions

from app.core.provider.types import mcp_servers_equivalent
from app.core.session_context import set_current_session_id

if TYPE_CHECKING:
    from app.core.provider.harness_adapter import HarnessAdapter

logger = logging.getLogger(__name__)
_ANY_GENERATION_CONTEXT = object()

# Env keys that carry provider identity/config (base URL, auth, model overlays).
# A change to any of these means the subprocess is talking to a different
# provider/account and must be respawned — this is the canonical definition.
# Deliberately NOT full env-dict equality (benign env churn would force
# respawns that kill background subagents) and NOT a narrower 3-key tuple
# (would miss provider config edits).
#
# SPLIT into identity vs overlay keys (see provider_env_requires_reconnect):
#   * IDENTITY keys select the provider/account and are ALWAYS compared.
#   * OVERLAY keys (small/fast + subagent model, output/compaction tuning,
#     upstream-mitigation flags) are only meaningful for a PROVIDER (gateway)
#     session; comparing them on a NATIVE session wrongly forces a respawn.
#     Concretely: native sessions do not emit CLAUDE_CODE_AUTO_COMPACT_WINDOW
#     at all (the CLI derives per-model windows), but a profile-preset value can
#     still appear/disappear across native model switches, which must stay a
#     hot-swap (respawning kills every background subagent). So overlay keys are
#     compared ONLY when either side is a provider session.
PROVIDER_IDENTITY_ENV_KEYS = (
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_API_KEY",
)
PROVIDER_OVERLAY_ENV_KEYS = (
    "ANTHROPIC_SMALL_FAST_MODEL",
    # TRANSITION GUARD. Dead as a write-target: subagent model selection is
    # per-agent frontmatter stamping and NOTHING emits this var (see
    # app/core/environment.py — it is intentionally not set). It stays in this
    # overlay set ONLY to purge pooled sessions that still carry
    # CLAUDE_CODE_SUBAGENT_MODEL in their old_env: the env var OVERRIDES every
    # frontmatter pin, so a surviving pinned session would silently ignore
    # per-subagent config. Keeping the key here makes the key-present→absent
    # diff force the one respawn that drops the pin.
    "CLAUDE_CODE_SUBAGENT_MODEL",
    "CLAUDE_CODE_MAX_OUTPUT_TOKENS",
    "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
    "CLAUDE_CODE_MAX_CONTEXT_TOKENS",
    "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
    "CLAUDE_CODE_SKIP_FAST_MODE_ORG_CHECK",
)


def _delegated_cli_limit_values(env: Optional[Dict[str, str]]) -> Dict[str, Any]:
    """What the delegated CLI will make of its context limits for this env.

    Same precedence as the spawn (environment.apply_delegated_cli_limits): a
    profile or provider value, then the worker's own environment, then
    DELEGATED_CLI_ENV_DEFAULTS. So an absent key, an explicit default and an
    inherited value the profile leaves alone each compare as the CLI sees them.
    Values are read the way Claude Code reads them: the two sizes as integers,
    the auto-memory switch as off / forced on / unset.
    """
    from fluid.tools.child_env import UNSET_ENV

    from app.core.environment import DELEGATED_CLI_ENV_DEFAULTS, apply_delegated_cli_limits

    env = env or {}
    overlay = {key: env[key] for key in (*DELEGATED_CLI_ENV_DEFAULTS, UNSET_ENV) if key in env}
    # An inherited value the CLI keeps is what it reads; one the overlay
    # unsets was replaced by the default above.
    sources = {**os.environ, **apply_delegated_cli_limits(overlay)}
    values: Dict[str, Any] = {}
    for key in DELEGATED_CLI_ENV_DEFAULTS:
        raw = sources.get(key, "")
        text = str(raw).strip().lower()
        if key == "CLAUDE_CODE_DISABLE_AUTO_MEMORY":
            values[key] = (
                "off" if text in ("1", "true", "yes", "on")
                else "forced_on" if text in ("0", "false", "no", "off")
                else "unset"
            )
        else:
            try:
                values[key] = int(text)
            except ValueError:
                values[key] = text
    return values


def delegated_cli_limits_require_reconnect(
    old_env: Optional[Dict[str, str]], new_env: Optional[Dict[str, str]]
) -> bool:
    """True when the delegated CLI's context limits differ between two envs.

    Compared on every delegated session, subscription and gateway alike: the
    CLI reads them only at spawn, so a profile edit needs a fresh subprocess.
    Kept out of PROVIDER_OVERLAY_ENV_KEYS, which only gateway sessions compare.
    """
    old_values = _delegated_cli_limit_values(old_env)
    new_values = _delegated_cli_limit_values(new_env)
    for key, value in old_values.items():
        if new_values.get(key) != value:
            logger.debug(
                f"[SessionPool] requires_reconnect: delegated CLI limit differs: {key}"
            )
            return True
    return False


def _claude_cloud_identity_keys() -> tuple:
    """The Claude cloud methods' variables: a change (switching the auth mode,
    the method, a region or a key) is a different account, so a respawn."""
    from app.core.claude_cloud_auth import CLOUD_IDENTITY_ENV_KEYS

    return tuple(k for k in CLOUD_IDENTITY_ENV_KEYS if k not in PROVIDER_IDENTITY_ENV_KEYS)


def provider_env_requires_reconnect(
    old_env: Optional[Dict[str, str]], new_env: Optional[Dict[str, str]]
) -> bool:
    """True when a provider env change between queries requires a fresh subprocess.

    Identity keys (base URL / auth) are always compared. Overlay keys are
    compared ONLY when either side is a provider (gateway) session — detected by
    KEY PRESENCE of ``ANTHROPIC_BASE_URL`` (presence, not truthiness), since a
    provider overlay always sets it. This keeps native model switches — where
    overlay-key values (e.g. a profile-preset ``CLAUDE_CODE_AUTO_COMPACT_WINDOW``)
    can appear or disappear — as hot-swaps rather than subagent-killing respawns.

    Logs the differing key NAME only, never its value (provider env carries the
    decrypted auth token).

    LEG SEMANTICS — the designed contract, DO NOT "fix":
    With frontmatter stamping, the ONLY leg-driven respawn is the legs
    empty↔non-empty flip on an anthropic-provider main, because that flips
    ANTHROPIC_BASE_URL identity between direct and gateway (caught by the
    identity-key loop above). A leg-CONTENT change (same non-empty legs,
    different subagent models/providers) re-mints the SAME gateway token →
    byte-identical env → this function returns False → no respawn. That is
    correct: the gateway leg-map refresh takes effect IMMEDIATELY for routing,
    and frontmatter stamping takes effect on the NEXT spawn. Profile-default-leg
    edits are likewise next-spawn-effective. This is ACCEPTED behavior, not a
    bug. A future maintainer must NEVER add any leg-derived value into
    PROVIDER_OVERLAY_ENV_KEYS or into the emitted env content to make
    leg-content changes respawn — that would churn a subagent-killing respawn on
    every mapping edit. Immediate-routing + next-spawn-stamping is the contract.
    """
    old_env = old_env or {}
    new_env = new_env or {}

    for key in PROVIDER_IDENTITY_ENV_KEYS + _claude_cloud_identity_keys():
        if old_env.get(key) != new_env.get(key):
            logger.debug(
                f"[SessionPool] requires_reconnect: provider identity env key differs: {key}"
            )
            return True

    # Overlay keys only matter for a provider session on either side.
    is_provider = ("ANTHROPIC_BASE_URL" in old_env) or ("ANTHROPIC_BASE_URL" in new_env)
    if is_provider:
        for key in PROVIDER_OVERLAY_ENV_KEYS:
            if old_env.get(key) != new_env.get(key):
                logger.debug(
                    f"[SessionPool] requires_reconnect: provider overlay env key differs: {key}"
                )
                return True

    return False


# ─── Lanes: what a pooled session actually costs ──────────────────────────
#
# The pool started life when every entry was a Claude Code CLI subprocess — a
# node process at 100-300MB RSS — which is what the warm pool size was sized
# against. That is still true of the DELEGATED lane, and only of it.
# A NATIVE-lane session (fluid's openai_responses / anthropic / openrouter
# engines) is a set of coroutines inside THIS process: it owns no subprocess, so
# counting it against a subprocess ceiling refuses work that costs nothing.
#
# The lane is decided at connect() time by the harness adapter
# (``_decide_provider_kind``) and read back off the adapter here, so the pool
# never re-derives it. Anything we cannot read resolves to DELEGATED, which is
# the pool's historic behaviour and the conservative answer: an unknown session
# is assumed to cost a subprocess.
DELEGATED_LANE = "delegated"
NATIVE_LANE = "native"


def adapter_lane(adapter: Any) -> str:
    """``"delegated"`` | ``"native"`` for a provider adapter.

    Reads the adapter's own leg decision (``provider_kind``); everything that
    is not the delegated claude CLI runs in-process and is native. Defensive by
    design: a missing attribute, a not-yet-connected adapter, or a test double
    whose attribute is not a string all answer ``"delegated"``.
    """
    kind = getattr(adapter, "provider_kind", None)
    if not isinstance(kind, str) or not kind.strip():
        return DELEGATED_LANE
    return DELEGATED_LANE if kind.strip().lower() == DELEGATED_LANE else NATIVE_LANE


@dataclass
class SessionState:
    """Track state for an active provider session.

    The adapter field holds the provider-agnostic interface.

    - callback_refs: Mutable dict for indirect callback references (broadcast_func, etc.)
      These are updated at the start of each query so the can_use_tool callback
      (bound at connect() time) always references the current WebSocket.
    - connect_options: The AgentOptions used at connect() time, for detecting
      whether a reconnect is needed when options change between queries.
    """
    adapter: "HarnessAdapter"
    sdk_session_id: Optional[str] = None
    is_connected: bool = False
    is_streaming: bool = False
    interrupt_requested: bool = False
    # True while the drain reader (app/core/idle_reader.py) holds this pooled
    # client. Set at reader start and cleared in the reader's exit ``finally``
    # (run_idle_reader), so a crashed or cancelled reader can never leave it
    # stuck. Checked by the LRU/idle eviction guards: the reader holds the
    # client with ``is_streaming`` False and reads via ``peek`` (no LRU
    # promote), so ``last_activity`` never bumps; the reader does its own
    # eviction once the wedge resolves.
    idle_reader_active: bool = False
    last_activity: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    # When the LAST device (browser/app) watching this session disconnected, or
    # None while a device is attached / while attachment is unknown. Stamped by
    # SessionPool.note_session_detached (pushed by the sync engine) and/or by the
    # pool's own attachment probe during a watchdog re-evaluation; cleared by
    # note_session_attached and by any put() (a query is running, so somebody is
    # driving this session). Feeds the DETACHED leg of the idle policy — see
    # IdlePolicy.detached_grace_seconds.
    detached_since: Optional[datetime] = None
    streaming_started_at: Optional[datetime] = None  # Track when streaming began (for timeout detection)
    background_task: Optional[asyncio.Task] = None
    # Mutable dict for callback indirection — updated each query, read by can_use_tool closure
    callback_refs: Dict[str, Any] = field(default_factory=lambda: {
        "broadcast_func": None,
        "permission_mode": "default",
        "allowed_tools": [],
        "disallowed_tools": [],
        "profile_id": None,
        "config": {},
        "session_id": None,
    })

    # Exact active binding this client owns, refreshed on every turn. Removal
    # may clear only this context, never another client's/newer turn's entry.
    generation_context: object | None = None

    # Options snapshot from connect() time — for reconnect detection
    connect_options: Optional[AgentOptions] = None

    # Live capture list for this subprocess's stderr, shared with the wrapped
    # stderr callback registered at connect() time (see _wrap_stderr_capture).
    # Persisted here so the streaming exception handlers can log the captured
    # CLI output at ERROR when the subprocess dies MID-STREAM — at that point
    # the connect-scoped cli_stderr_lines local is long out of scope. None until a
    # client is created (a reused pooled client keeps the ring from creation).
    # A bounded ``deque(maxlen=50)`` (see _wrap_stderr_capture) — an unbounded
    # list would leak for the subprocess's whole lifetime.
    cli_stderr_lines: "Optional[deque[str]]" = None

    @property
    def lane(self) -> str:
        """``"delegated"`` (a CLI subprocess) or ``"native"`` (in-process).

        Computed from the adapter on every read rather than latched at put()
        time: a session can hot-swap its model between turns, and the adapter is
        the only thing that knows which engine it actually built. The read is a
        single getattr, so the pool can afford it per admission check.
        """
        return adapter_lane(self.adapter)


def is_subprocess_alive(state: SessionState) -> bool:
    """Check if the subprocess for a session state is still running."""
    return state.adapter.is_alive()


def is_mid_turn(state: "SessionState") -> bool:
    """A route is running this client, or its engine still has a turn going.

    The engine refuses a new turn in that state, and a route that hears that takes
    the client for broken, so a request must be refused before it gets that far.
    """
    engine = getattr(state.adapter, "engine", None)
    return state.is_streaming or getattr(engine, "turn_running", None) is True


async def retire_if_replaced(pool: Any, session_id: str) -> None:
    """Before a reuse gate, close a pooled client another engine has replaced.

    A takeover normally removes the pooled client first, but a rewind whose
    eviction failed or another install's engine can leave it here. Reusing it
    would drop the whole turn's writes without a word, so the gate builds a new
    one instead. A client mid-turn is left to finish, and a failed check keeps
    the client: this must not be what fails a turn.

    Last, wait for a client of this chat that is still closing after an
    eviction: two CLIs must never write one transcript. Nothing may suspend
    between that wait and the caller's ``pool.get``.
    """
    await _retire_replaced(pool, session_id)
    wait_closed = getattr(pool, "wait_closed", None)
    if inspect.iscoroutinefunction(wait_closed):
        await wait_closed(session_id)


async def _retire_replaced(pool: Any, session_id: str) -> None:
    state = pool.get(session_id)
    if state is None or state.is_streaming:
        return
    check = getattr(state.adapter, "replaced_by_another_engine", None)
    if not inspect.iscoroutinefunction(check):
        return
    try:
        replaced = await check()
    except Exception:
        logger.warning("Could not check who owns a pooled session", exc_info=True)
        return
    # A turn may have started on this client during that await.
    if replaced is True and pool.get(session_id) is state and not state.is_streaming:
        await pool.remove(session_id, preserve_session=True)


def subprocess_pid(state: SessionState) -> Optional[int]:
    """PID of the session's CLI subprocess (``adapter.subprocess_pid()``), or None.

    None for native sessions (in-process) and for a delegated session whose CLI
    has not spawned yet. Used by the dead-tree reaper and the OOM-score
    adjustment. Never raises.
    """
    try:
        pid = state.adapter.subprocess_pid()
    except Exception:
        return None
    return pid if isinstance(pid, int) and pid > 0 else None


def _host_available_mb() -> Optional[float]:
    """Host MemAvailable in MB from /proc/meminfo, or None if unavailable.

    MemAvailable already accounts for reclaimable page cache, so it is a good
    proxy for "how close is the WHOLE host to OOM" — which, on a shared host
    with little/no swap, is exactly what trips the global kernel OOM-killer that
    reaps our subprocesses. Whole-host, every-container view. Returns None on any
    error (non-Linux, missing file) so callers fail open.
    """
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1024.0
    except Exception:
        return None
    return None


def mark_subprocess_oom_killable(state: SessionState) -> None:
    """Make the session's CLI subprocess the kernel's preferred OOM-kill victim.

    Writes a positive ``oom_score_adj`` to the subprocess; subagents it forks
    afterward inherit the value. Under a host OOM the kernel then reaps one
    session's disposable, auto-recoverable node subprocess instead of the Python
    orchestrator (PID 1, which runs EVERY session) or the database. Raising the
    score needs no privilege — only lowering does — so this works in an
    unprivileged container. Best-effort: never raises, never blocks a turn.
    """
    try:
        from app.core.config import settings
        adj = int(getattr(settings, "sdk_subprocess_oom_score_adj", 0) or 0)
    except Exception:
        adj = 0
    if adj <= 0:
        return
    pid = subprocess_pid(state)
    if not pid:
        return
    try:
        with open(f"/proc/{pid}/oom_score_adj", "w") as f:
            f.write(str(min(adj, 1000)))
    except Exception:
        pass  # non-Linux, missing /proc, or denied — degrade silently


async def graceful_disconnect(
    adapter: "HarnessAdapter", session_id: str, *, preserve_session: bool = False,
    deadline: Optional[float] = None,
) -> None:
    """Disconnect the provider adapter, giving the subprocess time to flush JSONL writes.

    The adapter's disconnect() handles the full grace period logic:
    waiting for natural exit, SIGTERM, then SIGKILL if needed. ``deadline``
    (event-loop time, app shutdown's) bounds the session's workflow close.
    """
    try:
        if preserve_session:
            await adapter.disconnect_transport(session_id=session_id)
        elif deadline is not None:
            await adapter.disconnect(session_id=session_id, deadline=deadline)
        else:
            await adapter.disconnect(session_id=session_id)
        logger.debug(f"[Pool] Disconnected adapter for session {session_id}")
    except Exception as e:
        logger.warning(f"[Pool] Error during graceful disconnect for {session_id}: {e}")


async def release_dead_adapter(adapter: "HarnessAdapter", session_id: str) -> None:
    """Free what a client dropped as dead still holds. A dead CLI does not close
    the parent's side: the engine's tool server stays open until this runs."""
    try:
        await adapter.release_dead_transport()
    except Exception as e:
        logger.warning(f"[Pool] Error releasing dead session {session_id}: {e}")


# ─── Dead process-tree reaper ─────────────────────────────────────────────
#
# When a CLI subprocess terminates (natural exit, eviction-disconnect, or a
# silently-dead subprocess we removed), it can leave behind orphaned descendant
# processes — e.g. the node CLIs spawned for each subagent in a large fan-out.
# These orphans never get cleaned up by the normal lifecycle and show up as the
# "N child processes but pool size is M" leak.
#
# We record the PID of each TERMINATED session's subprocess into a bounded
# registry. reap_terminated_process_trees() then walks the descendants of those
# PIDs and kills any that are still alive. This only ever touches the process
# tree of a subprocess that has ALREADY terminated — it never signals a live
# session. (Note: once the parent PID is gone the OS reparents orphans, so we
# snapshot the descendant set at record time and reap by that snapshot.)
#
# Each descendant is recorded with its process start time, and the reaper only
# signals a pid whose start time still matches: the snapshot can sit here for a
# whole resource-monitor interval, long enough for the kernel to hand a dead
# descendant's pid to an unrelated process (a hook shell, git, an MCP server).

# Bounded set of (pid, [(descendant_pid, create_time)]) snapshots awaiting reaping.
_terminated_trees: "OrderedDict[int, list[tuple[int, float]]]" = OrderedDict()
_TERMINATED_TREES_MAX = 256


def snapshot_descendants(pid: Optional[int]) -> list[tuple[int, float]]:
    """Return ``(pid, create_time)`` for every live descendant of `pid`, or [].

    Must be called WHILE the parent is still alive — once the parent exits the
    OS reparents orphans and they can no longer be discovered via the parent.
    Never raises.
    """
    if not pid:
        return []
    try:
        import psutil
    except ImportError:
        return []
    try:
        children = psutil.Process(pid).children(recursive=True)
    except (psutil.NoSuchProcess, psutil.AccessDenied, Exception):
        return []
    snapshot: list[tuple[int, float]] = []
    for child in children:
        try:
            snapshot.append((child.pid, child.create_time()))
        except (psutil.NoSuchProcess, psutil.AccessDenied, Exception):
            continue
    return snapshot


def _with_create_times(descendants: list) -> list[tuple[int, float]]:
    """Normalise a descendant list to ``(pid, create_time)`` pairs.

    A bare pid gets the start time of whatever holds it now; a pid that is
    already gone (or unreadable) is dropped.
    """
    pairs: list[tuple[int, float]] = []
    bare: list[int] = []
    for entry in descendants:
        if isinstance(entry, tuple):
            pairs.append(entry)
        else:
            bare.append(entry)
    if bare:
        try:
            import psutil
        except ImportError:
            return pairs
        for dpid in bare:
            try:
                pairs.append((dpid, psutil.Process(dpid).create_time()))
            except (psutil.NoSuchProcess, psutil.AccessDenied, Exception):
                continue
    return pairs


def record_terminated_subprocess(pid: Optional[int], descendants: Optional[list] = None) -> None:
    """Record a now-terminated CLI subprocess's descendant tree for reaping.

    Pass `descendants` captured via snapshot_descendants() BEFORE the parent
    exited; if omitted we try to snapshot now (only useful if the parent is
    still resolvable). Bare pids are accepted and stamped with their current
    start time. Safe to call with None / without psutil — no-ops.
    """
    if not pid:
        return
    if descendants is None:
        descendants = snapshot_descendants(pid)
    descendants = _with_create_times(descendants or [])
    if not descendants:
        return
    _terminated_trees[pid] = descendants
    _terminated_trees.move_to_end(pid)
    while len(_terminated_trees) > _TERMINATED_TREES_MAX:
        _terminated_trees.popitem(last=False)


# A descendant counts as the SAME process when its start time is within this
# many seconds of the snapshot. psutil derives create_time() from the boot time,
# which the kernel shifts when the wall clock is stepped (NTP, host resync), so
# exact float equality would silently disable the reaper after a small step.
# A recycled pid belongs to a process started later than the original, so a
# 1 s window does not let an unrelated process through.
_START_TIME_TOLERANCE_SECONDS = 1.0


def _is_same_process(current: float, recorded: float) -> bool:
    """True when `current` start time matches the `recorded` one.

    Anything that cannot be compared (NaN, a non-number) counts as a mismatch,
    so an undeterminable identity skips the kill.
    """
    try:
        return abs(float(current) - float(recorded)) < _START_TIME_TOLERANCE_SECONDS
    except (TypeError, ValueError):
        return False


def _live_subprocess_pids() -> set[int]:
    """PIDs of every CLI subprocess currently LIVE in the pool.

    Descendants of these belong to an active session and must never be touched.
    Runs on the event loop: it reads the pool, which only the loop mutates.
    """
    live: set[int] = set()
    try:
        if _session_pool is not None:
            # Snapshot — the pool dict can be mutated (evictions/removals) while
            # this loop runs; iterating a live view would raise RuntimeError and
            # abort with a PARTIAL live-pid set, risking a live session's tree.
            for st in list(_session_pool._pool.values()):
                p = subprocess_pid(st)
                if p and is_subprocess_alive(st):
                    live.add(p)
    except Exception:
        pass
    return live


def _reap_trees(
    trees: list[tuple[int, list[tuple[int, float]]]],
    live_subprocess_pids: set[int],
) -> int:
    """Blocking psutil half of the reaper; runs in a worker thread.

    Walks process ancestry and waits up to 2 s for SIGTERM stragglers, so it
    must stay off the event loop. Touches no shared app state.
    """
    try:
        import psutil
    except ImportError:
        return 0

    reaped = 0
    own_pid = os.getpid()

    def _has_live_protected_ancestor(proc: "psutil.Process") -> bool:
        """True if the process descends from a still-live CLI subprocess.

        Guards against killing a descendant that, after the original parent
        died, happens to share a PID-reuse or got reparented under a new live
        session. We walk up to our own server PID; if we cross a live CLI
        subprocess PID on the way, the process is protected.
        """
        try:
            cur = proc
            for _ in range(64):  # bounded walk
                ppid = cur.ppid()
                if ppid in live_subprocess_pids:
                    return True
                if ppid in (0, 1) or ppid == own_pid:
                    return False
                cur = psutil.Process(ppid)
        except (psutil.NoSuchProcess, psutil.AccessDenied, Exception):
            return False
        return False

    to_kill: list["psutil.Process"] = []
    for parent_pid, descendant_pids in trees:
        # If the recorded parent is somehow alive again, skip — only reap trees
        # whose parent has genuinely terminated.
        try:
            if psutil.pid_exists(parent_pid) and psutil.Process(parent_pid).is_running():
                # Parent still around (rare PID reuse) — leave its tree alone.
                continue
        except (psutil.NoSuchProcess, psutil.AccessDenied, Exception):
            pass
        for dpid, created in descendant_pids:
            try:
                proc = psutil.Process(dpid)
                if not _is_same_process(proc.create_time(), created):
                    continue  # pid reused by an unrelated process
            except (psutil.NoSuchProcess, psutil.AccessDenied, Exception):
                continue  # identity cannot be confirmed: never signal it
            if _has_live_protected_ancestor(proc):
                continue
            to_kill.append(proc)

    if not to_kill:
        return 0

    # SIGTERM first, then SIGKILL the stragglers.
    for proc in to_kill:
        try:
            proc.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied, Exception):
            continue
    gone, alive = psutil.wait_procs(to_kill, timeout=2.0)
    reaped += len(gone)
    for proc in alive:
        try:
            proc.kill()
            reaped += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied, Exception):
            continue
    return reaped


async def reap_terminated_process_trees() -> int:
    """Kill orphaned descendants of subprocesses that have already terminated.

    Walks each recorded terminated-subprocess descendant snapshot and, for any
    descendant PID that is still alive, is still the SAME process (its start
    time matches the snapshot within ``_START_TIME_TOLERANCE_SECONDS``, so a
    recycled pid is never signalled) AND no longer has a live ancestor inside
    our own server process, sends SIGTERM (then SIGKILL on stragglers).

    This is process hygiene only — it operates exclusively on the recorded
    descendants of subprocesses that have already exited, so it can never kill
    a live session. Returns the number of orphans reaped.

    The registry and pool are read on the event loop; the psutil work (process
    table reads plus up to 2 s of ``wait_procs``) runs in a worker thread so it
    never stalls other sessions.

    Safe no-op if psutil is unavailable or there is nothing to reap.
    """
    if not _terminated_trees:
        return 0
    # Every recorded tree is consumed by this pass, reaped or not.
    trees = list(_terminated_trees.items())
    _terminated_trees.clear()
    live_subprocess_pids = _live_subprocess_pids()

    reaped = await asyncio.to_thread(_reap_trees, trees, live_subprocess_pids)
    if reaped:
        logger.warning(
            f"[Pool] Reaped {reaped} orphaned descendant process(es) of "
            f"terminated SDK subprocess(es)"
        )
    return reaped


async def reap_closed_subprocess(pid: Optional[int], descendants: Optional[list]) -> int:
    """Record a just-closed CLI's descendant snapshot and reap the survivors now.

    The resource monitor's pass runs every five minutes, so leaving the
    snapshot for it kept whatever the agent had started (a test run, a dev
    server, a build) running for up to five minutes after its session closed,
    and a server that died in that window left them to the next boot (#436).
    Same safety rules as :func:`reap_terminated_process_trees`. Never raises.
    """
    record_terminated_subprocess(pid, descendants)
    try:
        return await reap_terminated_process_trees()
    except Exception:  # noqa: BLE001 — hygiene must never fail a teardown
        logger.debug("[Pool] immediate reap of a closed subprocess tree failed", exc_info=True)
        return 0


def _start_time(pid: Optional[int]) -> Optional[float]:
    """The start time of ``pid``, which tells it from a later holder of the number."""
    try:
        import psutil

        return psutil.Process(pid).create_time() if pid else None
    except Exception:  # noqa: BLE001 — gone, unreadable, or no psutil
        return None


def _kill_process_tree(client: "_ClosingClient") -> None:
    """SIGKILL a closing CLI that outlived its time limit, and its descendants.

    Only a process whose start time still matches is signalled, as in the
    reaper above. Blocking psutil work: call it off the event loop.
    """
    tree = list(client.descendants)
    if client.started is not None and _is_same_process(_start_time(client.pid), client.started):
        tree += [*snapshot_descendants(client.pid), (client.pid, client.started)]
    for pid, started in dict(tree).items():
        try:
            import psutil

            proc = psutil.Process(pid)
            if _is_same_process(proc.create_time(), started):
                proc.kill()
        except Exception:  # noqa: BLE001 — already gone, or not ours to signal
            continue


@dataclass(eq=False)
class _ClosingClient:
    """A client that left the pool while its process may still be running."""

    session_id: str
    lane: str
    pid: Optional[int]
    #: An evicted chat waits for this before it connects again.
    evicted: bool
    descendants: list = field(default_factory=list)
    started: Optional[float] = None

    def __post_init__(self) -> None:
        self.started = _start_time(self.pid)


# ─── Tiered idle policy ───────────────────────────────────────────────────
#
# One pooled session == one long-lived Node CLI subprocess at 100-300+MB RSS,
# so the pool's steady-state occupancy IS the app's idle-RAM floor. The policy
# below is the SINGLE place that decides when a subprocess has outlived its
# usefulness; nothing else in the codebase should carry an idle constant.
#
# Three legs, evaluated together, earliest deadline wins:
#
#   * TIER   — the ``hot_size`` most-recently-used sessions keep the long
#     ``hot_idle_seconds``; everything ranked below them is COLD and gets the
#     much shorter ``cold_idle_seconds``. A flat timeout has to be set for the
#     session you are most likely to return to, which means paying that timeout
#     for every session you are NOT going to return to. Ranking by recency is
#     precisely the signal that separates the two.
#
#   * DETACHED — once the last device watching a session disconnects, its
#     subprocess is evicted after ``detached_grace_seconds`` regardless of tier.
#     A session nobody is watching cannot receive a UI message without a
#     reconnect first, and that reconnect is slower than the respawn it would
#     have saved. The grace absorbs page reloads and brief network drops.
#
#   * FLOOR  — no session is ever evicted within ``min_idle_floor_seconds`` of
#     its last activity, whatever the other legs say. This is the guard against
#     an over-eager detach: a WS flap between two turns of a live conversation
#     must not cost the subprocess.
#
# Eviction never overrides the pool's existing busy guards (streaming, idle
# reader, in-flight background work) — those are checked first and independently.


@dataclass(frozen=True)
class IdlePolicy:
    """Declarative idle/eviction policy for the session pool.

    Immutable so a policy can be swapped atomically (tests, runtime reconfig)
    without a half-applied state. Build the configured one with
    :meth:`from_settings`.
    """

    hot_size: int = 2
    hot_idle_seconds: float = 1800.0
    cold_idle_seconds: float = 420.0
    detached_grace_seconds: float = 180.0
    min_idle_floor_seconds: float = 60.0
    reevaluate_seconds: float = 60.0

    @classmethod
    def from_settings(cls, settings: Any = None) -> "IdlePolicy":
        """Build the policy from app settings, falling back to the defaults.

        Never raises: a missing/garbled setting degrades to this class's default
        rather than leaving the pool with no policy at all.
        """
        if settings is None:
            try:
                from app.core.config import settings as _settings
                settings = _settings
            except Exception:  # pragma: no cover - config import is not optional
                return cls()

        def _num(name: str, default: float) -> float:
            try:
                value = getattr(settings, name, None)
                if value is None:
                    return default
                value = float(value)
            except (TypeError, ValueError):
                return default
            return value if value >= 0 else default

        return cls(
            hot_size=max(0, int(_num("sdk_session_hot_pool_size", cls.hot_size))),
            hot_idle_seconds=_num(
                "sdk_session_idle_timeout_seconds", cls.hot_idle_seconds
            ),
            cold_idle_seconds=_num(
                "sdk_session_cold_idle_timeout_seconds", cls.cold_idle_seconds
            ),
            detached_grace_seconds=_num(
                "sdk_session_detached_grace_seconds", cls.detached_grace_seconds
            ),
            min_idle_floor_seconds=cls.min_idle_floor_seconds,
            reevaluate_seconds=_num(
                "sdk_session_idle_reevaluate_seconds", cls.reevaluate_seconds
            ),
        )

    def tier_idle_seconds(self, rank_from_mru: int) -> float:
        """Idle allowance for a session at ``rank_from_mru`` (0 == most recent).

        A cold timeout longer than the hot one would be nonsense (it would make
        an old session outlive a fresh one), so the cold leg is clamped.
        """
        if rank_from_mru < self.hot_size:
            return self.hot_idle_seconds
        return min(self.cold_idle_seconds, self.hot_idle_seconds)


def _default_attachment_probe(session_id: str) -> Optional[bool]:
    """Best-effort "is a device watching this session right now?".

    Returns True/False, or None when the answer cannot be determined — the
    caller MUST treat None as "assume attached" and leave any existing detach
    stamp alone, so a sync-engine hiccup can never manufacture an eviction.

    Lazy-imported: the pool must not depend on the WS layer at module load.
    """
    try:
        from app.core.sync_engine import sync_engine

        return sync_engine.get_device_count(session_id) > 0
    except Exception:
        return None


@dataclass(frozen=True)
class AdmissionSnapshot:
    """One admission verdict plus the occupancy it was decided on.

    ``refusal`` is exactly what :meth:`SessionPool.admission_check` returns
    (``None`` == admit) for ``lane``.

    There is no session-count ceiling: a refusal only ever comes from a real
    resource guard (host memory, descendant processes, tree RSS, the native
    safety valve). The lane counts are reported for logs and observability.
    """

    refusal: Optional[str]
    in_pool: int
    delegated_in_pool: int = 0
    native_in_pool: int = 0
    lane: str = DELEGATED_LANE


class SessionPool:
    """
    Bounded LRU pool of provider adapter sessions.

    - OrderedDict for O(1) LRU tracking (move_to_end on access)
    - Configurable max_size (``settings.sdk_session_pool_size``): how many
      IDLE subprocess sessions stay warm. It is not a concurrency limit.
    - Eviction on insertion when full (LRU, idle sessions only) AND on the
      tiered idle policy's deadlines (see :class:`IdlePolicy` and
      :meth:`start_idle_watchdog`)
    - Thread-safe within a single asyncio event loop

    There is NO ceiling on how many sessions may run at once. A busy session
    (streaming, held by the idle reader, or running background work) is never
    evicted to make room; when every pooled session is busy the pool simply
    grows past ``max_size``. What bounds the box is real resources, checked by
    :meth:`admission_check` (host memory floor, descendant processes, tree RSS,
    and the generous native safety valve).

    ``max_size`` counts DELEGATED-lane sessions only (see
    :data:`DELEGATED_LANE`): it reclaims idle node CLI subprocesses, and a
    native in-process session owns none. Native sessions are reclaimed by the
    tiered idle policy like everything else.
    """

    def __init__(
        self, max_size: int = 3, idle_policy: Optional[IdlePolicy] = None
    ):
        self._pool: OrderedDict[str, SessionState] = OrderedDict()
        self._max_size = max(1, max_size)
        self._eviction_lock = asyncio.Lock()
        # Tiered idle policy — the single source of truth for "when may
        # this subprocess be reclaimed". Defaults are used when no settings are
        # available (tests construct bare pools).
        self._idle_policy: IdlePolicy = idle_policy or IdlePolicy()
        # Attachment probe: "is a device watching this session?" (None = unknown).
        self._attachment_probe: Callable[[str], Optional[bool]] = (
            _default_attachment_probe
        )
        # Idle watchdog plumbing. The watchdog sleeps until the NEXT known
        # eviction deadline instead of riding the resource monitor's 5-minute
        # tick, so RAM is released on time; it sleeps forever (no wake at all)
        # while the pool is empty.
        self._idle_task: Optional[asyncio.Task] = None
        self._idle_wake: Optional[asyncio.Event] = None
        # Optional async hook fired from _do_evict AFTER a session leaves the pool
        # (LRU + idle paths, which both funnel through _do_evict). It lets a higher
        # layer tear down the per-session artifacts the pool itself knows nothing
        # about — the live-store message buffer and the task registry — so a
        # session's lifecycle is driven by ONE clock (pool membership) instead of a
        # separate cleanup timer. See SessionPool.set_eviction_callback and the
        # resource_monitor wiring. The pool stays decoupled: it never imports the
        # live store or registry; the callback is injected at startup.
        # NOTE: dead-eviction (evict_dead) does NOT go through _do_evict and is
        # cleaned by the resource monitor directly, so it does not double-fire here.
        self._eviction_callback: Optional[Callable[[str, str], Awaitable[None]]] = None
        # Strong refs to teardown tasks nobody has to await — the event loop
        # only holds weak refs, so an unreferenced task can be GC'd
        # mid-disconnect.
        self._background_teardowns: set[asyncio.Task] = set()
        # The teardowns whose process may still be alive. They hold no pool
        # slot, so every count of live processes adds them, a chat waits for
        # its own before reconnecting, and shutdown waits for or kills them.
        self._closing: Dict[asyncio.Task, _ClosingClient] = {}
        # session_id -> monotonic deadline for a WAKE that has been enqueued but
        # has not claimed the client yet. See note_wake_pending.
        self._wake_pending: Dict[str, float] = {}

    def set_eviction_callback(
        self, callback: Optional[Callable[[str, str], Awaitable[None]]]
    ) -> None:
        """Register the async hook fired after a session is evicted via _do_evict.

        The callback receives ``(session_id, reason)`` where reason ∈
        {"lru", "idle", "evicted"}. Injected at startup so the pool need not
        import the live store or task registry. Passing ``None`` clears it.
        """
        self._eviction_callback = callback

    def _has_background_work(self, session_id: str) -> bool:
        """True iff in-flight background work is still running for this session.

        Covers BOTH a backgrounded sub-agent (``kind=="agent"``) AND a
        backgrounded shell command (``local_bash`` run_in_background, tracked
        in the registry's ``_sdk_background_tasks``) — both park the parent turn and
        deliver their completion LATER on the pooled adapter.

        Lazy-imports the task registry (a leaf module that imports nothing back)
        to avoid an import cycle while keeping ONE source of truth for the busy
        signal. A session parked on such work looks idle to ``is_streaming`` (its
        parent turn already returned), so without this check LRU/idle eviction would
        disconnect the pooled adapter out from under the running work — killing it
        mid-run, dropping the completion notification, and stranding the parent so the
        frontend never unparks. Defensive: any failure resolves to ``False`` (never
        block eviction on a registry hiccup; the hard-cap force path remains the
        ultimate bound).
        """
        try:
            from app.core.task_registry import task_registry
            return task_registry.has_active_background_work(session_id)
        except Exception:
            return False

    @property
    def max_size(self) -> int:
        return self._max_size

    @max_size.setter
    def max_size(self, value: int):
        self._max_size = max(1, value)

    # ─── Idle policy / attachment ────────────────────────────────────────

    @property
    def idle_policy(self) -> IdlePolicy:
        return self._idle_policy

    @idle_policy.setter
    def idle_policy(self, policy: IdlePolicy) -> None:
        self._idle_policy = policy
        self._wake_idle_watchdog()

    def set_attachment_probe(
        self, probe: Optional[Callable[[str], Optional[bool]]]
    ) -> None:
        """Replace the "is a device watching this session?" probe.

        ``None`` restores the default (sync-engine) probe. A probe MUST return
        ``None`` when it cannot tell — the pool treats unknown as attached.
        """
        self._attachment_probe = probe or _default_attachment_probe

    def note_session_attached(self, session_id: str) -> None:
        """A device (re)connected to this session — clear any detach stamp.

        Push hook for the WS layer. Safe to call for a session that is not
        pooled, and safe to call repeatedly.
        """
        state = self._pool.get(session_id)
        if state is not None and state.detached_since is not None:
            state.detached_since = None
            self._wake_idle_watchdog()

    def note_session_detached(self, session_id: str) -> None:
        """The LAST device watching this session disconnected.

        Starts the detach grace (see IdlePolicy.detached_grace_seconds) and
        wakes the watchdog so the eviction is scheduled for the grace deadline
        rather than discovered on some later tick. Idempotent: an existing
        stamp is kept, so repeated calls do not extend the grace.
        """
        state = self._pool.get(session_id)
        if state is None:
            return
        if state.detached_since is None:
            state.detached_since = datetime.now(timezone.utc)
            self._wake_idle_watchdog()

    def get(self, session_id: str) -> Optional[SessionState]:
        """Get session state, promoting to MRU position. Returns None if not found."""
        state = self._pool.get(session_id)
        if state is not None:
            # A promotion re-ranks the pool, which can demote another session
            # from the hot tier to the cold one (and so pull its deadline in).
            was_mru = next(reversed(self._pool)) == session_id
            self._pool.move_to_end(session_id)
            if not was_mru:
                self._wake_idle_watchdog()
        return state

    def peek(self, session_id: str) -> Optional[SessionState]:
        """Get session state WITHOUT promoting (for read-only checks like interrupt)."""
        return self._pool.get(session_id)

    def put(self, session_id: str, state: SessionState) -> None:
        """Insert or update a session, promoting to MRU position.

        Call evict_if_needed() before put() for new sessions to maintain the size bound.
        """
        self._pool[session_id] = state
        self._pool.move_to_end(session_id)
        # A query is running against this session, so it is not abandoned:
        # clear any detach stamp left by a probe that ran while no browser
        # happened to be attached (automations, API-driven turns).
        state.detached_since = None
        self._wake_idle_watchdog()

    def lane_counts(self) -> tuple[int, int]:
        """``(delegated, native)`` pooled-session counts, in one pass.

        Iterates a snapshot: the mutation methods pop entries without the
        eviction lock, and a count must never raise "dictionary changed size".
        """
        delegated = 0
        native = 0
        for state in list(self._pool.values()):
            if state.lane == NATIVE_LANE:
                native += 1
            else:
                delegated += 1
        return delegated, native

    @property
    def delegated_size(self) -> int:
        """Pooled sessions that own a CLI subprocess — what the caps count."""
        return self.lane_counts()[0]

    @property
    def native_size(self) -> int:
        """Pooled in-process sessions. Cost no subprocess, gate nothing."""
        return self.lane_counts()[1]

    def admission_snapshot(self, lane: str = DELEGATED_LANE) -> "AdmissionSnapshot":
        """:func:`admission_check` plus the occupancy numbers behind it.

        Callers that must decide BEFORE starting work — Task dispatch, which
        would otherwise hand the model a background receipt for a worker the
        pool cannot admit — need the counts as well as the verdict: to tell a
        caller how full the box is, and to reason about dispatches already
        admitted but not yet connected. Pure read; same refusal string.

        ``lane`` is the lane the CALLER is about to admit onto: it decides
        whether the native safety valve is part of the verdict.
        """
        delegated, native = self.lane_counts()
        return AdmissionSnapshot(
            refusal=self.admission_check(lane),
            in_pool=len(self._pool),
            delegated_in_pool=delegated,
            native_in_pool=native,
            lane=lane,
        )

    def admission_check(self, lane: str = DELEGATED_LANE) -> Optional[str]:
        """Admission backpressure: decide whether a NEW session may be admitted.

        This is the non-destructive alternative to a watchdog that reaps
        in-flight work. When the box is short of a REAL resource (host memory,
        descendant processes from subagent fan-out, tree RSS), we REFUSE to
        admit a new session rather than killing a running one. There is
        deliberately no session-count ceiling: running many agents at once is
        the point of the app, so only actual resource pressure refuses.

        ``lane`` says what the new session will cost. Every resource guard
        applies to both lanes; the native lane additionally has its generous
        in-process safety valve (``sdk_native_session_soft_cap``).

        Returns None if admission is allowed, or a human-readable refusal reason
        string if the new session should be rejected. Never terminates anything.
        """
        native_lane = lane == NATIVE_LANE

        # 1) Native safety valve: a generous ceiling on in-process sessions so
        #    a runaway fan-out still meets a bound before the RSS guard has to
        #    catch it. 0 (or unset) disables it.
        if native_lane:
            try:
                from app.core.config import settings
                soft_cap = getattr(settings, "sdk_native_session_soft_cap", 0) or 0
            except Exception:
                soft_cap = 0
            if soft_cap > 0:
                native = self.native_size
                if native >= soft_cap:
                    return (
                        f"server busy: {native} native in-process sessions "
                        f">= ceiling {soft_cap}"
                    )

        # 2) Host memory floor. The crash that stops live sessions is the GLOBAL
        #    kernel OOM-killer (NOT a cgroup limit — this container has none) SIGKILLing
        #    our node subprocesses when the WHOLE host is out of memory, which is
        #    catastrophic with little/no swap. When host MemAvailable is below the
        #    floor, refuse to admit a NEW top-level session so we stop piling on at
        #    the cliff — existing sessions and their subagent fan-out keep running.
        #    This is the only check that sees the whole host (every container), not
        #    just our own tree. Fails open (None) on any read error.
        try:
            from app.core.config import settings
            min_avail_mb = getattr(settings, "sdk_admission_min_available_mb", 0) or 0
        except Exception:
            min_avail_mb = 0
        if min_avail_mb > 0:
            avail_mb = _host_available_mb()
            if avail_mb is not None and avail_mb < min_avail_mb:
                return (
                    f"host low on memory: {avail_mb:.0f}MB available "
                    f"< floor {min_avail_mb}MB"
                )

        # 3) Process / RAM ceiling (covers subagent node subprocess fan-out,
        #    which is NOT counted by the pool). Configurable; disabled at 0.
        #    Applies to EVERY lane: tree RSS is the honest ceiling for a native
        #    fan-out, whose cost is Python objects in this process rather than
        #    processes, and the refusal below names RSS so a native dispatch
        #    refused here says what actually stopped it.
        try:
            from app.core.config import settings
            max_children = getattr(settings, "sdk_max_child_processes", 0) or 0
            max_rss_mb = getattr(settings, "sdk_admission_rss_mb", 0) or 0
        except Exception:
            max_children = 0
            max_rss_mb = 0

        if max_children <= 0 and max_rss_mb <= 0:
            return None  # ceiling checks disabled

        try:
            import psutil
            proc = psutil.Process(os.getpid())
            if max_children > 0:
                child_count = len(proc.children(recursive=True))
                if child_count >= max_children:
                    return (
                        f"server busy: {child_count} descendant processes "
                        f">= ceiling {max_children}"
                    )
            if max_rss_mb > 0:
                tree_rss = proc.memory_info().rss
                for c in proc.children(recursive=True):
                    try:
                        tree_rss += c.memory_info().rss
                    except Exception:
                        continue
                tree_rss_mb = tree_rss / (1024 * 1024)
                if tree_rss_mb >= max_rss_mb:
                    return (
                        f"server busy: tree RSS {tree_rss_mb:.0f}MB "
                        f">= ceiling {max_rss_mb}MB"
                    )
        except ImportError:
            return None  # psutil unavailable — cannot enforce, allow
        except Exception:
            return None  # never block admission on a measurement error

        return None

    async def evict_if_needed(self, incoming_lane: str = DELEGATED_LANE) -> Optional[str]:
        """If pool is at capacity, evict the LRU non-streaming session.

        Returns the evicted session_id, or None if no eviction was needed/possible.

        IMPORTANT: Only IDLE sessions are ever evicted here. If every pooled
        subprocess session is busy (streaming, held by the idle reader, or
        running background work), nothing is evicted and the pool grows past
        ``max_size``: live work is never torn down to make room. Resource
        pressure is handled by :meth:`admission_check`, which refuses NEW work
        instead.

        LANES: this whole path counts and evicts DELEGATED sessions only. It
        exists to reclaim a node CLI subprocess, and evicting a native
        in-process session frees no subprocess while doing the same damage a
        force-evict does — tearing the engine out from under a parked
        background worker. Native sessions are reclaimed by the tiered idle
        policy (:meth:`evict_idle`), which is time-based and lane-blind, so
        they are still not immortal.

        LOCK SCOPE: `_eviction_lock` (non-reentrant asyncio.Lock) guards ONLY
        victim selection + removal from the pool dict — a critical section with
        NO awaits, so it can never be held across a context switch. The slow
        subprocess teardown + eviction callback run AFTER the lock is released
        (see _finish_evict), so concurrent new-session admissions are never
        stalled behind a multi-second disconnect and a callback that re-enters
        the pool cannot deadlock on the lock.

        The caller does not wait for the teardown either: the slot is free, and
        the evicted chat is not the one starting. Only when the closing
        processes exceed the warm size by more than ``MAX_OVERLAPPING_CLOSES``
        does it wait for one to end, and never longer than for its own victim.
        A start that takes a slot somebody else just freed follows the same
        rule, or a burst of starts would pass the bound that way.
        """
        if incoming_lane == NATIVE_LANE:
            return None
        async with self._eviction_lock:
            delegated_size = self.delegated_size
            victim: Optional[tuple[str, SessionState, str]] = None

            # Find the LRU session that is neither streaming, NOR held by the
            # between-turns idle reader, NOR parked on an in-flight background
            # sub-agent. Evicting any of these would disconnect the pooled
            # adapter out from under live work: a streaming turn, a backgrounded
            # sub-agent whose parent turn already returned (parked), or — the
            # drain-reader case — a wedged client the reader keeps until its
            # background work resolves, then evicts itself while settling the
            # draining turn. Snapshot the items so a mutation from
            # concurrently-scheduled code (remove/remove_broken/evict_dead run
            # WITHOUT this lock) can never raise "dictionary changed size during
            # iteration".
            full = delegated_size >= self._max_size
            for session_id, state in list(self._pool.items()) if full else ():
                if state.lane == NATIVE_LANE:
                    continue
                if (
                    not state.is_streaming
                    and not state.idle_reader_active
                    and not self._has_background_work(session_id)
                    and not self._bridge_work_holds(state)
                ):
                    victim = (session_id, state, "lru")
                    break

            if victim is None and full:
                # Every subprocess session is busy (streaming, held by an idle
                # reader, or running a background sub-agent). Grow past the warm
                # size rather than tear down live work.
                logger.info(
                    f"[Pool] All {delegated_size} subprocess sessions are busy; "
                    f"growing past the warm pool size ({self._max_size})."
                )
                return None

            # Remove the entry while still holding the lock so concurrent
            # evict_if_needed callers immediately see the freed slot.
            if victim is not None:
                self._pop_session(victim[0])

        # Slow work (subprocess teardown, eviction callback) happens OUTSIDE the
        # critical section, in a tracked task.
        own = self._begin_evict(*victim) if victim is not None else None
        while own is None or not own.done():
            closing = [task for task, client in self._closing.items()
                       if client.lane != NATIVE_LANE and not task.done()]
            spare = max(0, self._max_size - 1 - self.delegated_size)
            if len(closing) - spare <= self.MAX_OVERLAPPING_CLOSES:
                break
            await asyncio.wait(closing, return_when=asyncio.FIRST_COMPLETED)
        return victim[0] if victim is not None else None

    # ─── Clients still closing ───────────────────────────────────────────

    #: How many evicted CLIs may still be exiting while new ones start. Each
    #: holds 100-300 MB, so this is the memory a burst of starts may borrow.
    MAX_OVERLAPPING_CLOSES = 2
    #: How long a chat waits for its own old process before that is killed. A
    #: close is bounded well under this (exit grace, engine deadline, reap).
    CLOSE_WAIT_SECONDS = 15.0
    #: Shutdown: wait this long for closing clients, then cancel (which ends
    #: the CLI) and give that this long, then kill.
    SHUTDOWN_CLOSE_SECONDS = 8.0
    SHUTDOWN_CLOSE_CANCEL_SECONDS = 2.0

    def _track_closing(self, client: _ClosingClient, teardown: Awaitable[None]) -> asyncio.Task:
        """Run ``teardown`` in a task the pool holds until it has finished."""

        async def run() -> None:
            # The task copies the context of whoever caused the eviction: an
            # error it logs must name the chat that is closing.
            set_current_session_id(client.session_id)
            await teardown

        def done(finished: asyncio.Task) -> None:
            self._closing.pop(finished, None)
            self._background_teardowns.discard(finished)
            if not finished.cancelled() and finished.exception() is not None:
                logger.warning("[Pool] Closing session %s failed", client.session_id,
                               exc_info=finished.exception())

        task = asyncio.create_task(run())
        self._closing[task] = client
        self._background_teardowns.add(task)
        task.add_done_callback(done)
        return task

    def closing_pids(self) -> set[int]:
        """PIDs of CLIs that left the pool but may still be exiting."""
        return {client.pid for client in self._closing.values() if client.pid}

    async def wait_closed(self, session_id: str) -> None:
        """Return once no evicted client of this chat is still closing.

        A process that outlives ``CLOSE_WAIT_SECONDS`` is killed, so the caller
        never goes on beside it. Costs nothing when nothing is closing.
        """
        current = asyncio.current_task()
        own = {task: client for task, client in list(self._closing.items())
               if client.evicted and client.session_id == session_id and task is not current}
        if not own:
            return
        _, late = await asyncio.wait(own, timeout=self.CLOSE_WAIT_SECONDS)
        for task in late:
            client = own[task]
            logger.warning("[Pool] Session %s was still closing after %.0fs; killing its process",
                           session_id, self.CLOSE_WAIT_SECONDS)
            await asyncio.to_thread(_kill_process_tree, client)

    async def _finish_closing(self, budget: float) -> None:
        """Shutdown: wait up to ``budget`` seconds for closing clients, end the rest."""
        pending = dict(self._closing)
        if not pending:
            return
        budget = max(0.0, budget)
        unwind = min(self.SHUTDOWN_CLOSE_CANCEL_SECONDS, budget / 4)
        _, late = await asyncio.wait(pending, timeout=budget - unwind)
        if not late:
            return
        logger.warning("[Pool] %d session(s) still closing at shutdown; ending them now", len(late))
        for task in late:
            task.cancel()
        await asyncio.wait(late, timeout=unwind)
        for task in late:
            client = pending[task]
            await asyncio.to_thread(_kill_process_tree, client)

    async def _do_evict(
        self, session_id: str, state: SessionState, reason: str = "evicted"
    ) -> str:
        """Evict a specific session. Returns the evicted session_id.

        After the subprocess is torn down, fires ``_eviction_callback`` (if set)
        so the higher layer can clean up the live-store buffer + task registry for
        this session. This is the single funnel for LRU + idle eviction, which is
        why wiring cleanup here covers both without a separate timer. The callback
        is best-effort: its failure never propagates out of eviction.

        NOTE: does NOT take ``_eviction_lock`` — callers (evict_idle,
        evict_orphaned_worktree_sessions) run without it, and the removal itself
        is a single sync dict op (atomic on the event loop). evict_if_needed does
        its own locked removal and calls _begin_evict directly.

        Returns after the teardown. A caller cancelled meanwhile leaves it
        running: the pool still holds the task.
        """
        if self._pop_session(session_id, expected_state=state) is None:
            return session_id
        await asyncio.shield(self._begin_evict(session_id, state, reason))
        return session_id

    def _begin_evict(self, session_id: str, state: SessionState, reason: str) -> asyncio.Task:
        """Start the teardown of a client the caller has just popped."""
        was_connected = state.is_connected
        state.is_connected = False
        client = _ClosingClient(session_id, state.lane, subprocess_pid(state), evicted=True)
        return self._track_closing(
            client, self._finish_evict(client, state, reason, was_connected))

    async def _finish_evict(
        self, client: _ClosingClient, state: SessionState, reason: str, was_connected: bool,
    ) -> None:
        """Teardown half of eviction: disconnect the subprocess + fire the callback.

        The pool entry has ALREADY been removed by the caller. Deliberately runs
        outside ``_eviction_lock``: graceful_disconnect can take multiple seconds
        (exit-grace/SIGTERM/SIGKILL) and the eviction callback is arbitrary
        higher-layer code — holding the lock across either would stall every
        new-session admission and risk deadlock if the callback re-enters the
        pool (the lock is non-reentrant).
        """
        # Snapshot the subprocess PID + descendant tree BEFORE disconnect (while
        # the parent is still alive and its children are discoverable) so the
        # dead-tree reaper can clean up any orphaned descendants (e.g. subagent
        # node CLIs) that outlive the parent after disconnect terminates it.
        session_id, pid = client.session_id, client.pid
        # psutil's recursive children() scans the whole process table — off
        # the loop.
        descendants = client.descendants = await asyncio.to_thread(snapshot_descendants, pid)
        if was_connected and is_subprocess_alive(state):
            try:
                await graceful_disconnect(state.adapter, session_id)
            except Exception as e:
                logger.warning(f"[Pool] Error during eviction disconnect for {session_id}: {e}")
        else:
            await release_dead_adapter(state.adapter, session_id)
        await reap_closed_subprocess(pid, descendants)
        logger.info(f"[Pool] Evicted session {session_id} (pool size: {len(self._pool)})")
        if self._eviction_callback is not None:
            try:
                await self._eviction_callback(session_id, reason)
            except Exception:
                logger.warning(
                    f"[Pool] Eviction callback failed for {session_id}", exc_info=True
                )

    def _pop_session(
        self, session_id: str, *, expected_state=None,
        expected_context=_ANY_GENERATION_CONTEXT,
    ) -> Optional[SessionState]:
        # Check ownership and clear synchronously, before teardown can yield.
        # A late removal must not pop a replacement client or erase its turn.
        from app.core.generation_resolver import clear_turn_context

        state = self._pool.get(session_id)
        if state is None or (expected_state is not None and state is not expected_state):
            return None
        context = getattr(state, "generation_context", None)
        if expected_context is not _ANY_GENERATION_CONTEXT and context is not expected_context:
            return None
        self._pool.pop(session_id)
        clear_turn_context(session_id, expected=context)
        return state

    async def remove(
        self, session_id: str, *, preserve_session: bool = False,
        deadline: Optional[float] = None,
    ) -> Optional[SessionState]:
        """Remove a client; options replacement preserves session-owned jobs.

        Explicit close, clear and delete retain destructive teardown by default.
        ``deadline`` (event-loop time) bounds the session's workflow close.

        With no client left in the pool, it still waits for one that an
        eviction is closing: callers delete the checkout or rewrite the
        transcript next, and need the process gone.
        """
        state = self._pop_session(session_id)
        if state is None:
            await self.wait_closed(session_id)
            return None
        was_connected = state.is_connected
        state.is_connected = False
        pid = subprocess_pid(state)
        # psutil's recursive children() scans the whole process table — off
        # the loop (this runs on the new-session admission path).
        descendants = await asyncio.to_thread(snapshot_descendants, pid)
        if was_connected and is_subprocess_alive(state):
            try:
                await graceful_disconnect(
                    state.adapter, session_id, preserve_session=preserve_session,
                    deadline=deadline,
                )
            except Exception as e:
                logger.warning(f"[Pool] Error disconnecting session {session_id}: {e}")
        else:
            await release_dead_adapter(state.adapter, session_id)
        await reap_closed_subprocess(pid, descendants)
        logger.info(f"[Pool] Removed session {session_id} (pool size: {len(self._pool)})")
        return state

    async def remove_dead(
        self, session_id: str, *, expected_context=_ANY_GENERATION_CONTEXT,
    ) -> Optional[SessionState]:
        """Remove a dead session entry and free what its adapter still holds.

        Used when the subprocess has already died and the caller wants a fresh
        client now, so the release runs in the background and publishes nothing
        (see ``release_dead_transport``). Turn-owned cleanup can supply its
        binding to leave a reused client alone.
        """
        state = self._pop_session(session_id, expected_context=expected_context)
        if state is None:
            return None
        state.is_connected = False
        self._release_dead_in_background(session_id, state)
        logger.info(f"[Pool] Removed dead session {session_id} (pool size: {len(self._pool)})")
        return state

    def _release_dead_in_background(self, session_id: str, state: SessionState) -> None:
        """Free a dead client's resources without holding up the caller."""
        task = asyncio.create_task(release_dead_adapter(state.adapter, session_id))
        self._background_teardowns.add(task)
        task.add_done_callback(self._background_teardowns.discard)

    async def remove_broken(
        self, session_id: str, *, expected_context=_ANY_GENERATION_CONTEXT,
        preserve_session: bool = False,
    ) -> Optional[SessionState]:
        """Evict a session whose subprocess is alive but in an unknown state.

        Used by the two-phase interrupt when the streaming task had to be
        force-cancelled: the CLI never acknowledged the interrupt and is
        likely still mid-turn, so reusing the client would write the next
        user message into a busy subprocess and kill it ("Fatal error in
        message reader"). The pool entry is removed synchronously — the
        follow-up query must get a fresh client — while the subprocess
        teardown (up to several seconds of exit-grace/SIGTERM) runs in the
        background so the interrupt confirmation is not delayed past the
        frontend's window.
        """
        state = self._pop_session(session_id, expected_context=expected_context)
        if state is None:
            return None
        state.is_connected = False
        pid = subprocess_pid(state)
        client = _ClosingClient(session_id, state.lane, pid, evicted=False)

        async def _teardown() -> None:
            # Snapshot while the parent is still alive (the disconnect below is
            # what ends it) — orphans are undiscoverable after it exits.
            # psutil's recursive children() scans the whole process table, so
            # it runs off the loop.
            descendants = client.descendants = await asyncio.to_thread(snapshot_descendants, pid)
            try:
                await graceful_disconnect(
                    state.adapter, session_id, preserve_session=preserve_session,
                )
            finally:
                await reap_closed_subprocess(pid, descendants)

        self._track_closing(client, _teardown())
        logger.info(
            f"[Pool] Removed broken session {session_id} (pool size: {len(self._pool)}); "
            f"subprocess teardown continues in background"
        )
        return state

    # ─── Wake-pending / awaiting-input hold ──────────────────────────────

    #: Backstop TTL for a wake-pending hold. A wake that never claims the client
    #: (the runner died, the turn lost its start race to another install) must
    #: not pin a subprocess forever, so the hold self-expires. Generous relative
    #: to the enqueue→start latency it covers, which is sub-second in the normal
    #: case and a few seconds through the terminal batch window.
    WAKE_PENDING_GRACE_SECONDS = 300.0

    def note_wake_pending(self, session_id: str, ttl: Optional[float] = None) -> None:
        """Mark a session as owing a wake turn that has not started yet.

        The gap this closes: between a background task going terminal and the
        wake turn claiming the pooled client, NOTHING marked the session busy.
        ``is_streaming`` is False (the parked turn already returned),
        ``_has_background_work`` goes False the instant the task finishes, and
        ``last_activity`` is as stale as the park was long. A park longer than
        the session's idle tier would therefore have its client evicted just
        before the wake tries to use it, forcing a full client respawn plus
        conversation resume.

        Also bumps ``last_activity``: the wake IS activity, and leaving the
        stamp at park time makes the session look idle for the whole park.
        Safe to call for a session that is not pooled (the hold is keyed on the
        id and honoured whenever the session does appear).
        """
        deadline = time.monotonic() + (
            ttl if ttl is not None else self.WAKE_PENDING_GRACE_SECONDS
        )
        self._wake_pending[session_id] = deadline
        state = self._pool.get(session_id)
        if state is not None:
            state.last_activity = datetime.now(timezone.utc)
        self._wake_idle_watchdog()

    def clear_wake_pending(self, session_id: str) -> None:
        """Release the hold — the wake started, settled, or was abandoned."""
        if self._wake_pending.pop(session_id, None) is not None:
            self._wake_idle_watchdog()

    def _wake_pending_active(self, session_id: str) -> bool:
        """True while an un-started wake still holds this session, dropping the
        hold once its backstop TTL lapses."""
        deadline = self._wake_pending.get(session_id)
        if deadline is None:
            return False
        if time.monotonic() >= deadline:
            self._wake_pending.pop(session_id, None)
            logger.info(
                "[Pool] Wake-pending hold expired for %s — the wake never "
                "claimed the client", session_id,
            )
            return False
        return True

    #: Longest a request the session's tool bridge is still answering (a
    #: compaction the Claude mod asked for, a bridged tool call, a hook) holds
    #: the session. The request's own ``finally`` clears it when its work ends,
    #: caller or no caller; this backstop is for work that never ends, so a
    #: wedged tool cannot pin a subprocess forever. It matches the longest
    #: wait a bridged call is designed for (the 1h user-question timeout).
    BRIDGE_WORK_HOLD_SECONDS = 3600.0
    #: How often the watchdog looks again while only bridge work holds a
    #: session: the bridge has no hook back into the pool, so this is how
    #: the session's normal deadlines resume once the request is answered.
    BRIDGE_WORK_RECHECK_SECONDS = 5.0

    @staticmethod
    def _bridge_work_age(state: SessionState) -> Optional[float]:
        """Seconds the oldest request the session's tool bridge is answering
        has run, or None. Defensive: anything unreadable is None."""
        try:
            age = state.adapter.bridge_work_age()
        except Exception:  # noqa: BLE001
            return None
        if isinstance(age, bool) or not isinstance(age, (int, float)):
            return None
        return float(age)

    def _bridge_work_holds(self, state: SessionState) -> bool:
        age = self._bridge_work_age(state)
        return age is not None and age < self.BRIDGE_WORK_HOLD_SECONDS

    @staticmethod
    def _is_awaiting_user_input(session_id: str) -> bool:
        """True while this session blocks on a durable ``pending_interactions``
        round-trip (an AskUser question, a permission prompt, a plan gate).

        The turn is live but produces nothing while it waits, and the wait is
        bounded by ``user_question_timeout_seconds`` (1h) — comfortably past the
        pool's 30-minute hot idle tier. Reclaiming the subprocess under a
        blocked ``AskUser`` would turn the lost answer into ``input_required
        round-trip interrupted`` while the durable row still advertises an hour,
        leaving a live modal on the user's device that nothing is listening to.

        Reads the in-process waiter registry, not the DB: it is populated for
        exactly as long as ``interaction_wait.await_interaction`` blocks, so it
        costs nothing on this hot path. Defensive — an unreadable registry
        resolves to False, exactly like ``_has_background_work``.
        """
        try:
            from app.core import interaction_wait

            return interaction_wait.has_waiters(session_id)
        except Exception:  # noqa: BLE001
            return False

    # ─── Idle eviction (tiered) ──────────────────────────────────────────

    def _is_busy(self, session_id: str, state: SessionState) -> bool:
        """True when live work forbids evicting this session.

        Streaming turns, the drain reader (which holds a wedged client until
        its background work resolves while looking idle to ``is_streaming``,
        then evicts it itself), in-flight background sub-agents / backgrounded
        shells, an enqueued-but-unstarted wake, a turn blocked on a user
        question, and a request the session's tool bridge is still answering
        between turns (a compaction, a tool call, a hook) all mean
        "disconnecting would kill running work". This guard is
        checked BEFORE any deadline arithmetic and is never overridden by the
        idle policy.
        """
        return (
            state.is_streaming
            or state.idle_reader_active
            or self._has_background_work(session_id)
            or self._wake_pending_active(session_id)
            or self._is_awaiting_user_input(session_id)
            or self._bridge_work_holds(state)
        )

    def _refresh_detachment(self, session_id: str, state: SessionState,
                            now: datetime) -> None:
        """Sync ``state.detached_since`` with the attachment probe.

        The push hooks (:meth:`note_session_detached` / :meth:`note_session_attached`)
        are the responsive path; this is the self-healing one, so the policy
        still works on an install where nothing wired the hooks up. An *unknown*
        probe result (None) is deliberately inert: it neither stamps nor clears,
        so a sync-engine failure can never manufacture an eviction.
        """
        try:
            attached = self._attachment_probe(session_id)
        except Exception:
            attached = None
        if attached is None:
            return
        if attached:
            state.detached_since = None
        elif state.detached_since is None:
            state.detached_since = now

    def _delegated_rank(self, session_id: str) -> int:
        """How many delegated sessions were used more recently than this one."""
        rank = 0
        for other_id in reversed(self._pool):
            if other_id == session_id:
                return rank
            other = self._pool.get(other_id)
            if other is not None and other.lane != NATIVE_LANE:
                rank += 1
        return rank

    def idle_seconds_remaining(
        self, session_id: str, now: Optional[datetime] = None
    ) -> Optional[float]:
        """Seconds until this session becomes idle-evictable, or None.

        None means "not evictable on a timer": the session is busy, or it is not
        pooled. A value <= 0 means it is due now. This is the one place the
        three policy legs (tier / detached / floor) are combined, and it is what
        both :meth:`evict_idle` and the watchdog's sleep computation read, so a
        deadline can never be evaluated two different ways.
        """
        state = self._pool.get(session_id)
        if state is None:
            return None
        if self._is_busy(session_id, state):
            return None

        now = now or datetime.now(timezone.utc)
        policy = self._idle_policy

        # Rank from the MRU end: 0 is the most recently used session.
        try:
            rank = len(self._pool) - 1 - list(self._pool.keys()).index(session_id)
        except ValueError:  # pragma: no cover - popped concurrently
            return None

        idle_seconds = (now - state.last_activity).total_seconds()
        remaining = policy.tier_idle_seconds(rank) - idle_seconds

        # DETACHED leg: nobody is watching, so the subprocess is dead weight
        # once the grace expires — whatever tier the session is in.
        if policy.detached_grace_seconds > 0 and state.detached_since is not None:
            detached_for = (now - state.detached_since).total_seconds()
            remaining = min(remaining, policy.detached_grace_seconds - detached_for)

        # OVERFLOW leg: ``max_size`` is how many CLI subprocesses stay warm,
        # not how many agents may run. Busy sessions grow the pool past it;
        # once one of them goes idle while more recently used CLIs already
        # fill the warm size, it is released after the floor instead of
        # holding its CLI, MCP servers and children for the cold timeout.
        if state.lane != NATIVE_LANE and self._delegated_rank(session_id) >= self._max_size:
            remaining = min(remaining, 0.0)

        # FLOOR leg: never reclaim a subprocess that was doing something a
        # moment ago, no matter which leg fired. Guards a WS flap mid-conversation.
        floor_remaining = policy.min_idle_floor_seconds - idle_seconds
        return max(remaining, floor_remaining)

    async def evict_idle(
        self, max_idle_seconds: Optional[int] = None
    ) -> list[str]:
        """Evict pooled sessions whose idle deadline has passed.

        ``max_idle_seconds=None`` (the default) applies the tiered
        :class:`IdlePolicy` — recency tier, detach grace, and activity floor.
        Passing an explicit ``max_idle_seconds`` applies that FLAT timeout to
        every session instead, which is what the flat-timeout callers/tests expect and
        what an operator wants from a one-off "reclaim everything older than N"
        sweep.

        Busy sessions (streaming, idle-reader-held, or parked on in-flight
        background work) are never evicted by either mode.

        Returns the list of evicted session IDs.
        """
        now = datetime.now(timezone.utc)
        evicted: list[str] = []

        # Decide against a SNAPSHOT: evicting mutates LRU ranks, and a session's
        # tier must not change because an earlier victim left the pool mid-sweep.
        victims: list[tuple[str, SessionState, float]] = []
        for session_id, state in list(self._pool.items()):
            if self._is_busy(session_id, state):
                continue
            if max_idle_seconds is None:
                self._refresh_detachment(session_id, state, now)
                remaining = self.idle_seconds_remaining(session_id, now)
                if remaining is None or remaining > 0:
                    continue
            else:
                idle_seconds = (now - state.last_activity).total_seconds()
                if idle_seconds < max_idle_seconds:
                    continue
            victims.append(
                (session_id, state, (now - state.last_activity).total_seconds())
            )

        for session_id, state, idle_seconds in victims:
            if self._pool.get(session_id) is not state:
                continue  # removed while we were awaiting an earlier eviction
            if self._is_busy(session_id, state):
                continue  # became busy mid-sweep
            bridge_age = self._bridge_work_age(state)
            if bridge_age is not None:
                logger.warning(
                    "[Pool] Session %s: a request to its tool bridge has run "
                    "for %.0fs, past the %.0fs hold; evicting it anyway",
                    session_id, bridge_age, self.BRIDGE_WORK_HOLD_SECONDS,
                )
            await self._do_evict(session_id, state, "idle")
            evicted.append(session_id)
            logger.info(
                "[Pool] Idle-evicted session %s (idle %.0fs, detached=%s, "
                "policy=%s)",
                session_id,
                idle_seconds,
                state.detached_since is not None,
                "flat" if max_idle_seconds is not None else "tiered",
            )
        return evicted

    # ─── Idle watchdog ───────────────────────────────────────────────────

    def _wake_idle_watchdog(self) -> None:
        """Ask the watchdog to recompute its sleep (cheap, never raises)."""
        wake = self._idle_wake
        if wake is None:
            return
        try:
            wake.set()
        except Exception:  # pragma: no cover - defensive
            pass

    def next_idle_deadline(self) -> Optional[float]:
        """Seconds until the EARLIEST idle deadline in the pool, or None.

        None means no pooled session is on a timer right now (empty pool, or
        every session busy) — the watchdog then parks on its wake event and
        costs nothing at all.
        """
        now = datetime.now(timezone.utc)
        soonest: Optional[float] = None
        for session_id, state in list(self._pool.items()):
            self._refresh_detachment(session_id, state, now)
            remaining = self.idle_seconds_remaining(session_id, now)
            if remaining is None:
                if not self._bridge_work_holds(state):
                    continue
                remaining = self.BRIDGE_WORK_RECHECK_SECONDS
            if soonest is None or remaining < soonest:
                soonest = remaining
        return soonest

    async def _idle_watchdog_loop(self) -> None:
        """Evict on the deadline instead of on someone else's tick.

        Sleeps until the earliest known eviction deadline (capped by
        ``IdlePolicy.reevaluate_seconds`` so a state change nobody told us about
        — typically a device disconnect on an install that has not wired the
        push hooks — is noticed within a bounded window), and parks on the wake
        event with no timeout at all while the pool is empty. Pure in-process
        timing: no DB, no thread, no work while idle.
        """
        assert self._idle_wake is not None
        while True:
            try:
                delay = self.next_idle_deadline()
                if delay is None:
                    timeout: Optional[float] = None
                elif delay <= 0:
                    timeout = 0.0
                else:
                    timeout = min(delay, self._idle_policy.reevaluate_seconds)

                if timeout is None:
                    await self._idle_wake.wait()
                    self._idle_wake.clear()
                    continue
                if timeout > 0:
                    try:
                        await asyncio.wait_for(self._idle_wake.wait(), timeout=timeout)
                        self._idle_wake.clear()
                        continue  # state changed — recompute before evicting
                    except asyncio.TimeoutError:
                        pass
                self._idle_wake.clear()
                await self.evict_idle()
            except asyncio.CancelledError:
                break
            except Exception:  # noqa: BLE001 — the watchdog must survive anything
                logger.warning("[Pool] idle watchdog pass failed", exc_info=True)
                try:
                    await asyncio.sleep(5.0)
                except asyncio.CancelledError:
                    break

    def start_idle_watchdog(self) -> Optional[asyncio.Task]:
        """Start the deadline-driven idle watchdog (idempotent)."""
        if self._idle_task is not None and not self._idle_task.done():
            return self._idle_task
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.warning("[Pool] idle watchdog not started (no running loop)")
            return None
        self._idle_wake = asyncio.Event()
        self._idle_task = loop.create_task(self._idle_watchdog_loop())
        logger.info(
            "[Pool] Idle watchdog started (hot=%d/%.0fs cold=%.0fs "
            "detached_grace=%.0fs)",
            self._idle_policy.hot_size,
            self._idle_policy.hot_idle_seconds,
            self._idle_policy.cold_idle_seconds,
            self._idle_policy.detached_grace_seconds,
        )
        return self._idle_task

    async def stop_idle_watchdog(self) -> None:
        """Cancel the idle watchdog and wait for it to exit (idempotent)."""
        task = self._idle_task
        self._idle_task = None
        self._idle_wake = None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001 — teardown must never raise
            logger.debug("[Pool] idle watchdog raised during shutdown", exc_info=True)

    async def evict_dead(self) -> list[str]:
        """Evict sessions whose subprocess has died silently.

        CLI subprocesses can die without the pool being notified (e.g., OOM kill,
        signal). This method checks ALL sessions — including streaming ones — and
        removes those with dead subprocesses.

        Streaming sessions are included because an OOM-killed subprocess during
        streaming would otherwise leave is_streaming=True forever,
        preventing all eviction paths from cleaning it up.

        Returns:
            List of evicted session IDs.
        """
        evicted = []
        for session_id in list(self._pool.keys()):
            state = self._pool.get(session_id)
            if state is None:
                continue
            if state.is_connected and not is_subprocess_alive(state):
                was_streaming = state.is_streaming
                pid = subprocess_pid(state)
                self._pop_session(session_id)
                self._release_dead_in_background(session_id, state)
                # Subprocess is already dead, so its descendants are already
                # orphaned (reparented to init). Best-effort record so the
                # reaper still tries; descendants may be empty here.
                record_terminated_subprocess(pid)
                if was_streaming:
                    logger.warning(
                        f"[Pool] Removed dead STREAMING subprocess for session {session_id} "
                        f"(subprocess died during active stream, pool size: {len(self._pool)})"
                    )
                else:
                    logger.warning(
                        f"[Pool] Removed dead subprocess for session {session_id} "
                        f"(pool size: {len(self._pool)})"
                    )
                evicted.append(session_id)
        return evicted

    def report_long_streaming(self, warn_after_seconds: int = 600) -> list[tuple[str, float]]:
        """OBSERVE-ONLY report of sessions that have been streaming a long time.

        WHY THIS IS NOT AN EVICTION
        ---------------------------
        Elapsed wall-clock streaming time cannot distinguish a legitimately busy
        long orchestration (e.g. driving 30+ subagents overnight) from a
        genuinely hung session. Force-terminating LIVE sessions on a timer would
        SIGTERM a healthy orchestrator mid-run, discard its in-memory
        transcript, truncate the Postgres mirror, and orphan the subagent child
        trees — creating the very leak the watchdog exists to detect.

        The adapter owns query lifecycle and is the ONLY thing that ends a live
        session (completion or user interrupt). Genuinely dead subprocesses are
        reaped by evict_dead() + the dead-tree reaper. This method therefore
        only OBSERVES: it returns (session_id, streaming_seconds) for sessions
        streaming longer than warn_after_seconds so the monitor can log a
        warning. It NEVER evicts, disconnects, or signals a live session.

        Returns:
            List of (session_id, streaming_seconds) for long-streaming sessions.
        """
        now = datetime.now(timezone.utc)
        report: list[tuple[str, float]] = []
        for session_id in list(self._pool.keys()):
            state = self._pool.get(session_id)
            if state is None:
                continue
            if not state.is_streaming:
                continue
            started = state.streaming_started_at
            if started is None:
                # Legacy session without timestamp — use last_activity as fallback
                started = state.last_activity
            streaming_seconds = (now - started).total_seconds()
            if streaming_seconds >= warn_after_seconds:
                report.append((session_id, streaming_seconds))
        return report

    async def evict_orphaned_worktree_sessions(self) -> list[str]:
        """Evict sessions whose working directory no longer exists.

        Safety net for worktree sessions that weren't cleaned up properly —
        e.g., worktree removed via CLI, or terminate_worktree_sessions() was
        skipped due to a crash. If the CWD recorded at connect time no longer
        exists on disk, the session is useless and should be evicted.

        Returns:
            List of evicted session IDs.
        """
        evicted = []
        for session_id in list(self._pool.keys()):
            state = self._pool.get(session_id)
            if state is None:
                continue
            if state.is_streaming:
                continue
            # Check if the session's CWD still exists
            cwd = getattr(state.connect_options, 'cwd', None) if state.connect_options else None
            if cwd and not Path(cwd).exists():
                await self._do_evict(session_id, state)
                evicted.append(session_id)
                logger.info(
                    f"[Pool] Evicted orphaned worktree session {session_id} "
                    f"(cwd no longer exists: {cwd})"
                )
        return evicted

    async def evict_idle_claude_auth_changed(self, fingerprint: str) -> list[str]:
        """Evict idle Claude CLI sessions spawned under another credential.

        Called after the active Claude subscription sign-in or credential
        changes. A busy session keeps its CLI and reconnects on its next turn
        through the normal ``claude_auth`` options check; provider sessions
        (no fingerprint) are untouched.
        """
        evicted: list[str] = []
        for session_id, state in list(self._pool.items()):
            old = getattr(state.connect_options, "aih_claude_auth_fingerprint", None)
            if old is None or old == fingerprint or self._is_busy(session_id, state):
                continue
            if self._pool.get(session_id) is not state:
                continue
            await self._do_evict(session_id, state, "claude_auth")
            evicted.append(session_id)
        if evicted:
            logger.info("[Pool] Evicted %d idle Claude session(s) after a sign-in change", len(evicted))
        return evicted

    async def shutdown(self, *, deadline: Optional[float] = None) -> None:
        """Disconnect all sessions. Called during server shutdown.

        ``deadline`` is the app's absolute stop deadline (event-loop time):
        session settlement may have used most of it, and the workflows each
        session closes get only what is left.

        Each engine's close stops its transport without waiting for its
        chat's session reflection; every reflection still running is then
        waited for together, at most ``SHUTDOWN_DRAIN_SECONDS`` in total and
        never into the cleanup reserve before ``deadline``
        (``query_shutdown.CLEANUP_RESERVE_SECONDS``, kept for connectors,
        pending event writes and database teardown). One cut off is retried
        when its chat next closes (fluid.codemode.journal.finish_drains).

        Clients evicted or force-closed just before this left the pool but may
        still be exiting: they are waited for next, and what is left at the
        cutoff is killed, so no CLI outlives the app.
        """
        from fluid.codemode import journal

        await self.stop_idle_watchdog()
        session_ids = list(self._pool.keys())
        with journal.deferred_drain_waits():
            for session_id in session_ids:
                try:
                    await self.remove(session_id, deadline=deadline)
                except Exception as e:
                    logger.warning(f"[Pool] Error during shutdown for session {session_id}: {e}")

        def within(seconds: float) -> float:
            if deadline is None:
                return seconds
            from app.core.query_shutdown import CLEANUP_RESERVE_SECONDS

            return min(seconds, deadline - CLEANUP_RESERVE_SECONDS - asyncio.get_running_loop().time())

        try:
            await self._finish_closing(within(self.SHUTDOWN_CLOSE_SECONDS))
        except Exception as e:
            logger.warning(f"[Pool] Error ending sessions still closing: {e}")
        try:
            await journal.finish_drains(within(journal.SHUTDOWN_DRAIN_SECONDS))
        except Exception as e:
            logger.warning(f"[Pool] Error waiting for session reflections: {e}")
        logger.info("[Pool] Shutdown complete")

    def contains(self, session_id: str) -> bool:
        """Whether this chat has a client here, or an evicted one still closing.

        A caller that must have the process gone asks this, then
        :meth:`remove`, which waits for either.
        """
        return session_id in self._pool or any(
            client.evicted and client.session_id == session_id for client in self._closing.values())

    def __len__(self) -> int:
        return len(self._pool)

    def __contains__(self, session_id: str) -> bool:
        return session_id in self._pool

    def items(self):
        """Snapshot of (session_id, state) pairs.

        Returns a LIST (not a live view) so callers can iterate across awaits
        while removals/evictions mutate the pool without raising
        "dictionary changed size during iteration".
        """
        return list(self._pool.items())

    def streaming_session_ids(self) -> list:
        """Get list of session IDs currently streaming."""
        return [sid for sid, s in list(self._pool.items()) if s.is_streaming]


def _agents_equivalent(old: Optional[Dict], new: Optional[Dict]) -> bool:
    """Compare agent dicts by their serialisable fields.

    AgentDefinition dataclasses don't implement __eq__, so we compare
    the fields that affect subprocess behaviour: description, prompt,
    tools, and model.
    """
    if old is None and new is None:
        return True
    if old is None or new is None:
        return False
    if set(old.keys()) != set(new.keys()):
        return False
    for key in old:
        a, b = old[key], new[key]
        if (getattr(a, 'description', None) != getattr(b, 'description', None)
                or getattr(a, 'prompt', None) != getattr(b, 'prompt', None)
                or getattr(a, 'tools', None) != getattr(b, 'tools', None)
                or getattr(a, 'model', None) != getattr(b, 'model', None)):
            return False
    return True


def reconnect_option_names(state: SessionState, new_options: AgentOptions) -> list[str]:
    """Check if option changes between queries require a fresh subprocess.

    Some options (model, permission_mode) can be changed at runtime via adapter methods.
    Others (system_prompt, cwd, mcp_servers, plugins, the resolved provider
    binding, effort, fast mode, the context window) are fixed at spawn/connect
    time and require a new subprocess.
    """
    changed = []
    old = state.connect_options
    if old is None:
        return ["connect_options"]  # No previous options to compare

    # These are immutable per-subprocess (CLI args at spawn time)
    if old.system_prompt != new_options.system_prompt:
        changed.append("system_prompt")
    if old.cwd != new_options.cwd:
        changed.append("cwd")
    if not mcp_servers_equivalent(old.mcp_servers, new_options.mcp_servers):
        changed.append("mcp_servers")
    if (old.plugins or []) != (new_options.plugins or []):
        changed.append("plugins")
    if (old.tools or []) != (new_options.tools or []):
        changed.append("tools")
    if not _agents_equivalent(old.agents, new_options.agents):
        changed.append("agents")

    # Provider identity/config (base URL, auth, model overlays) — a change here
    # means the subprocess would be talking to a different provider/account.
    # Overlay-key comparison is scoped to provider sessions so a native model
    # switch stays a hot-swap (see provider_env_requires_reconnect).
    if provider_env_requires_reconnect(old.env, new_options.env):
        changed.append("provider_env")
    if adapter_lane(getattr(state, "adapter", None)) == DELEGATED_LANE and delegated_cli_limits_require_reconnect(
        old.env, new_options.env
    ):
        changed.append("delegated_cli_limits")
    if getattr(old, "aih_claude_auth_fingerprint", None) != getattr(
        new_options, "aih_claude_auth_fingerprint", None
    ):
        changed.append("claude_auth")

    # Resolved provider BINDING. The env comparison above only sees the
    # gateway overlay vars, which are identical (absent) on two different
    # NATIVE-leg providers and can coincide across rows — so without this a
    # cross-provider switch would be invisible here and the wrong client
    # silently reused (wrong credentials, wrong leg, wrong base URL). The binding is
    # stamped on the options object by ``query_options`` (None = native), so
    # comparing it catches every provider change, including
    # provider→native-Claude. A provider change MUST evict + reconnect: the
    # engine/leg and its credentials are fixed at connect time, and
    # ``adapter.set_model()`` can only hot-swap the model within one client.
    if getattr(old, "aih_provider_id", None) != getattr(
        new_options, "aih_provider_id", None
    ):
        changed.append("aih_provider_id")
    if getattr(old, "aih_provider_pin_id", None) != getattr(new_options, "aih_provider_pin_id", None):
        # Same active account, different original binding: rebuild Task's model
        # assignments too, rather than reusing the previous chat's map key.
        changed.append("aih_provider_pin_id")

    # Context limits are fixed into both delegated CLI env and native-loop
    # compaction state at connect time, so a picker change must rebuild the leg.
    if getattr(old, "aih_context_window", None) != getattr(
        new_options, "aih_context_window", None
    ):
        changed.append("aih_context_window")

    # Reasoning effort is baked in at connect time too: the delegated leg's
    # ``--effort`` CLI arg, the native leg's NativeLoop ``effort`` (and the
    # ``app_caller_effort`` its Task children inherit), both set once in
    # ``HarnessAdapter.connect``. The reuse call sites only hot-swap model and
    # permission mode, so without this a reused client ran every later turn at
    # the connect-time effort. Compared as sent (before the adapter's
    # per-model normalization) — the same raw value every turn when unchanged.
    if getattr(old, "effort", None) != getattr(new_options, "effort", None):
        changed.append("effort")

    # Per-session fast mode is baked in at connect time the same way — a
    # ``--settings {"fastMode": true}`` CLI arg on the delegated leg, a
    # ``service_tier`` on the native request builder — so a flip must rebuild
    # the leg rather than ride an in-place set_model. Compared as a bool so
    # absent and explicitly-off are the same standard-speed state.
    if bool(getattr(old, "aih_fast", None)) != bool(
        getattr(new_options, "aih_fast", None)
    ):
        changed.append("aih_fast")
    # The speed tier inside fast mode (Fast vs Ultrafast) is the same
    # connect-time ``service_tier``; compared as the resolved tier.
    from app.core.model_speed import options_speed

    if options_speed(old, prefix="aih_") != options_speed(new_options, prefix="aih_"):
        changed.append("aih_speed")

    # The ai-tools MCP server owns a persistent Node worker whose FAL_KEY is
    # captured at spawn. Compare only the non-secret fingerprint stamped by
    # query_options so a credential or edit-model change respawns that
    # worker without broadening MCP identity comparison.
    if getattr(old, "aih_ai_tools_credential_fingerprint", None) != getattr(
        new_options, "aih_ai_tools_credential_fingerprint", None
    ):
        changed.append("ai_tools_credentials")

    # Directory grants are fixed at connection time. Reconnect after either
    # adding or removing a workspace so stale access never survives a turn.
    if set(getattr(old, "add_dirs", None) or []) != set(getattr(new_options, "add_dirs", None) or []):
        changed.append("add_dirs")

    # The session's sidepanel lane. The chat lane's read fence is built INTO the
    # engine at connect time — a fluid permission rule on the native leg,
    # ``--disallowed-tools`` bans plus the bundled attachment reader on the
    # delegated one — so a client
    # connected for one lane cannot be reused for another. The cwd comparison
    # above almost always catches this on its own (a chat session runs in the
    # uploads folder), but the fence must not depend on "almost always".
    if getattr(old, "aih_session_mode", None) != getattr(
        new_options, "aih_session_mode", None
    ):
        changed.append("aih_session_mode")

    # Tool-surface restriction (ruling CE12) — stamped by ``query_options`` as
    # ``aih_tool_allowlist`` and frozen into the engine at connect time (fluid
    # never renegotiates a session's tool surface mid-flight), so a change can
    # only be honored by a rebuild. Also compared directly: None means
    # unrestricted, which is a real and distinct value.
    if getattr(old, "aih_tool_allowlist", None) != getattr(
        new_options, "aih_tool_allowlist", None
    ):
        changed.append("aih_tool_allowlist")

    # The blocklist is spawn-time on BOTH legs now: a CLI arg
    # (``--disallowed-tools``) on the delegated one, and since CE12 a
    # construction-time filter on the native one. Order-insensitive so a
    # reshuffled list is not mistaken for a change.
    if sorted(getattr(old, "disallowed_tools", None) or []) != sorted(
        getattr(new_options, "disallowed_tools", None) or []
    ):
        changed.append("disallowed_tools")

    # The DB PreToolUse handler and its deadline are fixed at connect time; the
    # hooks it runs are read at each call. So only a first hook or a longer
    # deadline needs a new client, never a hook turned off or edited.
    if (getattr(new_options, "aih_hook_deadline_s", None) or 0) > (
        getattr(old, "aih_hook_deadline_s", None) or 0
    ):
        changed.append("hooks")

    # NOTE: the CLI refreshing its own login is deliberately NOT a reconnect
    # reason. Respawning kills every background task/sub-agent parented to the
    # subprocess, and the delegated CLI handles its own re-auth in place.

    # These can be changed at runtime — no reconnect needed
    # (model via client.set_model(), permission_mode via client.set_permission_mode()).
    # ``thinking`` is deliberately neither: the delegated leg does not take it,
    # and the native leg pins it per session from the recorded turns
    # (NativeLoop._resolve_session_thinking), so a rebuild could not apply it.
    return changed

def requires_reconnect(state: SessionState, new_options: AgentOptions) -> bool:
    return bool(reconnect_option_names(state, new_options))


# Global singleton — initialized lazily to avoid circular imports with settings
_session_pool: Optional[SessionPool] = None


def get_session_pool() -> SessionPool:
    """Get the global SessionPool singleton, creating it if needed."""
    global _session_pool
    if _session_pool is None:
        from app.core.config import settings
        pool_size = getattr(settings, 'sdk_session_pool_size', 4)
        policy = IdlePolicy.from_settings(settings)
        _session_pool = SessionPool(max_size=pool_size, idle_policy=policy)
        logger.info(
            "[Pool] Initialized with max_size=%s hot=%s/%.0fs cold=%.0fs "
            "detached_grace=%.0fs",
            pool_size, policy.hot_size, policy.hot_idle_seconds,
            policy.cold_idle_seconds, policy.detached_grace_seconds,
        )
    return _session_pool


def admission_snapshot(lane: str = DELEGATED_LANE) -> AdmissionSnapshot:
    """Module-level :meth:`SessionPool.admission_snapshot`. Never raises.

    Reads the singleton WITHOUT creating it: a process that has not pooled a
    session yet cannot be at any ceiling, so "no pool" answers "admit", and a
    measurement error does the same (admission has always failed open).
    """
    empty = AdmissionSnapshot(refusal=None, in_pool=0, lane=lane)
    pool = _session_pool
    if pool is None:
        return empty
    try:
        return pool.admission_snapshot(lane)
    except Exception:  # noqa: BLE001 — never block on a measurement error
        logger.debug("[Pool] admission_snapshot failed", exc_info=True)
        return empty


def note_session_attached(session_id: str) -> None:
    """Module-level push hook: a device connected to ``session_id``.

    Wiring seam for the WS layer (``sync_engine.register_device``) — it must not
    need to know whether a pool has been created yet, so this is a no-op before
    the singleton exists and never raises.
    """
    if _session_pool is None:
        return
    try:
        _session_pool.note_session_attached(session_id)
    except Exception:  # noqa: BLE001 — a lifecycle hint must never break a WS path
        logger.debug("[Pool] note_session_attached failed", exc_info=True)


def note_session_detached(session_id: str) -> None:
    """Module-level push hook: the LAST device watching ``session_id`` left.

    Wiring seam for ``sync_engine.unregister_device`` (fire it only when the
    session's device map becomes empty). Starts the detach grace and wakes the
    idle watchdog so the subprocess is reclaimed on the grace deadline instead
    of at the end of a long idle timeout. No-op before the pool exists.
    """
    if _session_pool is None:
        return
    try:
        _session_pool.note_session_detached(session_id)
    except Exception:  # noqa: BLE001 — a lifecycle hint must never break a WS path
        logger.debug("[Pool] note_session_detached failed", exc_info=True)
