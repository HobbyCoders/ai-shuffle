"""
Agent option building for queries.

Contains functions that construct AgentOptions, assemble system prompts,
configure MCP servers, build tool/permission configurations, and manage
subagent definitions.

Core types, thinking config, and the main build_options_from_profile function
live here. MCP config, agent config, and environment setup are split into
sibling modules and re-exported for backward compatibility.
"""

import asyncio
import contextlib
import contextvars
import hashlib
import json
import logging
import threading
import time
from pathlib import Path
from functools import partial
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional

if TYPE_CHECKING:
    from app.core.generation_resolver import RunContext

from app.core.agent_types import AgentOptions

from app.db import database
from app.core.config import settings
from app.core.git_worktree_ops import WorktreeAddError, worktree_error_detail
from app.core.platform import detect_deployment_mode, DeploymentMode

from app.core.project_utils import get_project_working_dir
from app.core.model_registry import is_offered_context_window
from app.core.turn_sources import INTERACTIVE_TURN_SOURCES as _INTERACTIVE_TURN_SOURCES

# --- Re-exports for backward compatibility ---
# All symbols that were previously defined here are re-exported so that
# existing ``from app.core.query_options import X`` statements keep working.
from app.core.mcp_config import (  # noqa: F401
    _build_mcp_servers_dict,
    _build_mcp_servers_dict_with_ai_tools,
    _build_plugins_list,
)
from app.core.agent_config import (  # noqa: F401
    resolve_note_references,
)
from app.core.environment import (  # noqa: F401
    DEFAULT_SECURITY_INSTRUCTIONS,
    get_security_instructions,
    without_show_page,
    _is_git_repo,
    _get_os_version,
    _get_decrypted_api_key,
    _resolve_api_credential,
    _get_hook_tool_names,
    _build_extra_args,
    _build_env_with_ai_tools,
    apply_context_window_override,
    apply_provider_env,
)

from app.core.show_page import REGISTERED_NAME as SHOW_PAGE_NAME, PageFiles, reads_files

logger = logging.getLogger(__name__)

# ``working_dir_source`` of an owner no-project chat or its projectless worker (#641).
OWNER_CHAT_SOURCE = "no-project folder"


class OptionsBuildTiming:
    """Wall-clock phases of one ``build_options_from_profile`` call, in ms.

    Measurement only: the build reads it through ``_options_timing`` and marks
    each phase as it ends; a build with no recorder set marks nothing.

    A phase also gets parts: named steps inside it (``mark_part``), then the
    blocking work metered while it ran (``startup_timing.record_work``):
    ``lock_wait`` (repository checkout lock), ``git`` (Git subprocesses) and
    ``db_wait`` (database-pool queue), each with an ``_n`` count. Steps split
    the phase; the metered work overlaps them.
    """

    def __init__(self, *, clock=time.perf_counter, meter: Optional[Dict[str, float]] = None):
        self._clock = clock
        self._previous = self._part_previous = clock()
        self._meter = meter if meter is not None else {}
        self._meter_previous: Dict[str, float] = {}
        self.phases: Dict[str, float] = {}
        self.parts: Dict[str, Dict[str, float]] = {}
        self._steps: Dict[str, float] = {}

    def mark_part(self, part: str) -> None:
        now = self._clock()
        self._steps[part] = self._steps.get(part, 0.0) + (now - self._part_previous) * 1000
        self._part_previous = now

    def mark(self, phase: str) -> None:
        now = self._clock()
        self.phases[phase] = self.phases.get(phase, 0.0) + (now - self._previous) * 1000
        self._previous = self._part_previous = now
        parts = self.parts.setdefault(phase, {})
        for name, ms in self._steps.items():
            parts[name] = parts.get(name, 0.0) + ms
        self._steps = {}
        for kind, total in list(self._meter.items()):
            delta = total - self._meter_previous.get(kind, 0.0)
            if delta:
                parts[kind] = parts.get(kind, 0.0) + delta
        self._meter_previous = dict(self._meter)

    def summary(self) -> str:
        return ",".join(f"{name}:{ms:.1f}" for name, ms in self.phases.items())

    def slow_parts(self, min_ms: float = 500.0) -> str:
        """``phase[part:ms,...]`` for each phase of at least ``min_ms``, ``;``-joined.

        Empty when every phase was faster, so fast builds log nothing extra.
        """
        return ";".join(
            f"{phase}[" + ",".join(
                f"{name}:{value:.0f}" if name.endswith("_n") else f"{name}:{value:.1f}"
                for name, value in self.parts[phase].items()
            ) + "]"
            for phase, ms in self.phases.items()
            if ms >= min_ms and self.parts.get(phase)
        )


_options_timing: "contextvars.ContextVar[Optional[OptionsBuildTiming]]" = contextvars.ContextVar(
    "options_build_timing", default=None
)


@contextlib.contextmanager
def time_options_build():
    """Record the phases of the options build run inside this block (same thread)."""
    from app.core.startup_timing import metered_work

    with metered_work() as meter:
        timing = OptionsBuildTiming(meter=meter)
        token = _options_timing.set(timing)
        try:
            yield timing
        finally:
            _options_timing.reset(token)


def _start_turn_prewarms() -> None:
    """Start the per-process probes this turn will read later, so they overlap
    the build instead of following it. Never blocks; never raises.

    - The connect's "# Workspace facts" card needs the pytest probe (a 0.3 s
      spawn on a worker whose interpreter lacks pytest), once per process.
    - The ``stamps`` phase reads the gh signal; an expired or empty answer
      starts refreshing now (no-op while it is fresh).
    """
    try:
        from app.core import environment
        from app.core.auth import prefetch_github_auth

        if environment.pytest_probe_pending():
            threading.Thread(
                target=environment.prewarm_pytest_probe, name="pytest-probe-prewarm", daemon=True,
            ).start()
        prefetch_github_auth()
    except Exception:  # noqa: BLE001 — a warm-up never fails a turn
        logger.debug("turn prewarm failed", exc_info=True)


def _build_phase(phase: str) -> None:
    timing = _options_timing.get()
    if timing is not None:
        timing.mark(phase)


def _build_part(part: str) -> None:
    """End the named step inside the current phase (see ``OptionsBuildTiming``)."""
    timing = _options_timing.get()
    if timing is not None:
        timing.mark_part(part)


# Tool servers the options build imports on first use. Importing them (the
# ``mcp`` package and its pydantic models, mostly) cost the first turn after a
# start about 200-450 ms of its tools and mcp_servers phases.
TURN_WARM_MODULES = (
    "app.mcp.ai_tools_sdk",
    "app.mcp.builtin_tools",
    "app.mcp.app_config_sdk",
    "app.mcp.vault_sdk",
)


def warm_turn_imports() -> None:
    """Import ``TURN_WARM_MODULES`` ahead of the first turn. A turn that
    arrives first waits on Python's import lock for the same import it would
    have done itself."""
    import importlib

    for name in TURN_WARM_MODULES:
        try:
            importlib.import_module(name)
        except Exception:  # noqa: BLE001 - the build imports it again and reports
            logger.debug("Turn warm-up could not import %s", name, exc_info=True)


async def warm_turn_imports_after_start(delay_seconds: float = 5.0) -> None:
    """Run ``warm_turn_imports`` on a worker thread once the app is serving.
    The delay keeps its CPU work (it holds the GIL) out of the start itself:
    started at once, it put up to 0.5 s on the time to the first answer."""
    await asyncio.sleep(delay_seconds)
    await asyncio.to_thread(warm_turn_imports)


def computer_use_virtual_size(cfg: Any) -> tuple[int, int]:
    """The computer-use screenshot target, inside what reaches the model
    unscaled (1568 px long edge, ~1.15 MP; see ``scaling.fit_virtual_size``,
    the one place those caps live). Null-safe."""
    from app.mcp.computer_use.scaling import fit_virtual_size

    return fit_virtual_size(cfg)


def _ai_tools_credential_fingerprint(tool_env: Optional[Dict[str, str]]) -> Optional[str]:
    """Return a non-secret identity for the fal credential and edit settings.

    The ``ai-tools`` server fixes its tools and edit models when it is built (a
    run's fal key is read when it is priced). A fingerprint lets the session pool detect credential rotation, first
    configuration or another edit model without storing or comparing the secret.
    """
    from app.services.generation_sources import EDIT_SETTINGS

    values = {name: value for name, value in (tool_env or {}).items() if value and name in {"FAL_KEY", *EDIT_SETTINGS}}
    if not values:
        return None
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode("utf-8")).hexdigest()


def _ai_tools_credential_config(
    ai_tools_config: Optional[Dict[str, Any]], ai_tool_names: List[str]
) -> Dict[str, Any]:
    """The ``ai_tools`` toggle map the credential env is built from.

    The ai-tools server is attached from the permitted tool set, not the
    profile's retired ``ai_tools`` switches. The env that carries ``FAL_KEY`` and
    the per-category default models has to follow the same set: gated on the
    switches alone, the tools would attach to a Node worker with no key.
    Unlike ``ai_tools_config_from_names`` this keeps the catch-all tools, since
    ``runFalModel`` and ``searchModels`` run on the same key.
    """
    from app.mcp.ai_tools_sdk import TOOL_CONFIG_MAP

    config = dict(ai_tools_config or {})
    for name in {n.split("__")[-1] for n in ai_tool_names}:
        mapping = TOOL_CONFIG_MAP.get(name) or {}
        for key in mapping.get("config_keys") or [mapping.get("config_key")]:
            if key:
                config[key] = True
    return config


# The interactive question tools, blocked for worker sessions: a worker must
# not be able to ask the human anything. Approvals redirect to the parent;
# questions do not — they would stall on the question TTL. Fluid's AskUser has
# the same interaction kind as the CLI's AskUserQuestion.
WORKER_DISALLOWED_TOOLS = ("AskUserQuestion", "AskUser")

# What a worker turn gets instead of the chat instructions ("Chat display",
# about 1.8k tokens on how the chat renders replies). A worker's reply goes to
# the agent that started it, which has those instructions and makes the links.
WORKER_REPORT_INSTRUCTIONS = (
    "## Your report\n"
    "Your replies go to the agent that started you, not to a chat screen. "
    "Name files by absolute path and copy media URLs verbatim from tool "
    "results; that agent turns them into links."
)


def _is_worker_run(session_id: Optional[str]) -> bool:
    """Whether this build is for a Task/Swarm worker's turn (the same guard
    that withholds ``AskUserQuestion``). A worker chat a human later types
    into runs a ``user`` turn and is not a worker run. Never raises."""
    if not (settings.provider_agent_enabled and session_id):
        return False
    try:
        from app.core.provider_agent import is_provider_agent_worker
        return is_provider_agent_worker(session_id)
    except Exception:  # noqa: BLE001 — the full instructions are the safe default
        logger.debug("Worker check failed for %s", session_id, exc_info=True)
        return False


# The Claude Code CLI ships a ``claude-api`` skill (Anthropic SDK reference
# docs). Invoking it injects ~142K tokens of documentation in one shot, and its
# broad trigger ("the prompt names Claude in any form") makes non-Claude models
# fire it constantly (see the ``CLAUDE_CODE_BLOCKING_LIMIT_OVERRIDE`` note in
# ``environment.apply_provider_env``). Denied with a ``Skill(<name>)`` rule in
# ``--disallowed-tools``, which the CLI matches against the skill name (verified
# against the CLI once bundled with claude-agent-sdk 0.2.126; re-check on CLI
# upgrades).
NON_CLAUDE_DISALLOWED_SKILL = "Skill(claude-api)"


# ---------------------------------------------------------------------------
# Provider-model composite codec (`prov:<providerId>:<modelId>`)
# ---------------------------------------------------------------------------
#
# The frontend counterpart lives in
# ``frontend/src/lib/constants/models.svelte.ts``
# (``encodeProviderModel`` / ``decodeProviderModel``). Both the profile editor's
# ModelPicker and the chat composer's model override emit this shape; only the
# composer's value reaches here (as ``overrides["model"]``), where the decoded
# provider id REBINDS the turn's provider.

PROVIDER_MODEL_PREFIX = "prov:"


def decode_provider_model(value: Any) -> Optional[tuple]:
    """Decode ``prov:<providerId>:<modelId>`` → ``(provider_id, model_id)``.

    Returns ``None`` when ``value`` is not a well-formed composite (a plain
    model alias, a custom id, a non-string, an empty half, …).

    Splits on the FIRST colon after the prefix only: provider model ids
    routinely contain ``/`` and ``:`` themselves (e.g. OpenRouter's
    ``meta-llama/llama-3.1-8b-instruct:free``), which a naive ``split(":")``
    would corrupt.
    """
    if not isinstance(value, str) or not value.startswith(PROVIDER_MODEL_PREFIX):
        return None
    rest = value[len(PROVIDER_MODEL_PREFIX):]
    sep = rest.find(":")
    if sep <= 0:
        return None
    provider_id, model_id = rest[:sep], rest[sep + 1:]
    if not provider_id or not model_id:
        return None
    return provider_id, model_id


def is_native_claude_model(value: Any) -> bool:
    """Whether ``value`` names a model the NATIVE/delegated Claude leg serves.

    True for the registry's short aliases (``sonnet``/``opus``/``fable``/
    ``haiku``, including legacy ids that normalize onto them) and for raw
    ``claude-*`` ids. Mirrors
    the same test ``harness_adapter._decide_provider_kind`` applies to the model
    string, so "the composer picked a Claude model" and "the leg decision routes
    it to Claude" can never disagree.
    """
    if not isinstance(value, str) or not value:
        return False
    from app.core.model_registry import get_model_family

    return get_model_family(value) is not None or value.lower().startswith("claude")


def _append_system_block(prompt: Any, block: Optional[str]) -> Any:
    """Append app-owned guidance to either supported system-prompt shape."""
    if not block or not block.strip():
        return prompt
    if isinstance(prompt, dict):
        updated = dict(prompt)
        current = str(updated.get("append") or "").strip()
        updated["append"] = f"{current}\n\n{block}" if current else block
        return updated
    current = str(prompt or "").strip()
    return f"{current}\n\n{block}" if current else block


# The sidepanel mode a session belongs to, and the tool ceiling it imposes.
# Same import discipline as ``tool_access`` below — it is the only thing
# ``session_modes`` imports, so neither can close a cycle.
from app.core.session_modes import (
    ensure_chat_uploads_dir,
    is_work_run,
    lane_tool_access,
    owner_chat_cwd,
    owner_workspace_chat,
    permission_mode_for_session_mode,
    prepare_work_scratch,
    runs_in_owner_chat_folder,
    runtime_session_mode,
    session_mode_of,
    turn_caller,
    turn_tool_surface,
)

# Tool access. ``resolve_tool_access`` is the one seam both legs read; it lives
# in ``app.core.tool_access`` (no app imports, so migrations and the API layer
# can use it too) and is re-exported here for existing importers.
from app.core.tool_access import (  # noqa: F401  (re-exports, see above)
    DENY_ALL,
    LEGACY_TOOL_ALIASES as _LEGACY_TOOL_ALIASES,
    ToolAccess,
    apply_legacy_tool_aliases as _apply_legacy_tool_aliases,
    intersect_tool_surfaces,
    resolve_tool_access,
    tool_permitted,
    tool_selection_mode,
)

def _ai_tools_available() -> bool:
    """Whether the AI-generation tools have a credential to run on.

    The ai-tools server is attached when at least one AI tool is both
    AVAILABLE and permitted — every one of them runs on the same fal.ai key, so
    without it the picker's selection would put non-functional tools on the
    model's surface.
    """
    try:
        from app.mcp.ai_tools_sdk import _get_fal_api_key

        return bool(_get_fal_api_key())
    except Exception:  # noqa: BLE001 — an unreadable key is an unavailable one
        logger.debug("could not resolve the fal.ai key", exc_info=True)
        return False


def _subscription_image_tool_names() -> set:
    """Bare image tool names that run on the ChatGPT subscription, not fal.ai.

    Those tools need no fal.ai key (#1796), so they stay on the surface of a
    worker without one. Mirrors the env the tools read: editing and reference
    generation use ``image_edit_model``, then ``image_model``.
    """
    try:
        from app.core.provider.subscription_images import is_subscription_model

        image_model = database.get_system_setting("image_model") or ""
        edit_model = database.get_system_setting("image_edit_model") or image_model
    except Exception:  # noqa: BLE001 — an unreadable setting selects nothing
        logger.debug("could not read the image model settings", exc_info=True)
        return set()
    names = set()
    if is_subscription_model(image_model):
        names.add("generateImage")
    if is_subscription_model(edit_model):
        names.update({"editImage", "generateWithReference"})
    return names


# The background-work MANAGERS. Every one of them reports on, reads or stops
# work that Task or Monitor started — none of them can start anything — so a
# surface with neither producer leaves the model four tools that can only ever
# answer "no tasks". Bare names are checked alongside the bridged ones because
# a native leg runs fluid's bare Task/Monitor while keeping these MCP copies.
_TASK_MANAGER_TOOLS = (
    "mcp__builtins__TaskGet",
    "mcp__builtins__TaskList",
    "mcp__builtins__TaskOutput",
    "mcp__builtins__TaskStop",
)
_BACKGROUND_PRODUCERS = (
    "mcp__builtins__Task",
    "mcp__builtins__Monitor",
    "Task",
    "Monitor",
)


def _drop_orphan_task_managers(
    names: List[str],
    allowed: Optional[Iterable[str]],
    disallowed: Optional[Iterable[str]],
) -> List[str]:
    """Strip the task managers when nothing on the surface can start a task.

    Monitor counts as a producer, not just Task: TaskOutput/TaskStop are the
    Monitor's companions and a session with Monitor but no Task still needs
    them. Only when BOTH producers are off do the four managers become tools
    with nothing to manage.
    """
    if any(
        tool_permitted(name, allowed, disallowed)
        for name in _BACKGROUND_PRODUCERS
    ):
        return names
    return [name for name in names if name not in _TASK_MANAGER_TOOLS]


def _app_config_permitted(config: Optional[Dict[str, Any]]) -> bool:
    """Whether this agent's tool access permits ANY ``mcp__app-config__*`` tool.

    There is no standalone ``app_config_tools`` switch: the group is
    permitted or not by the same picker every other tool goes through. Admin-ness
    is a separate, unchanged gate the callers apply.
    """
    from app.mcp.app_config_sdk import get_app_config_tool_names

    access = resolve_tool_access(config)
    return any(
        tool_permitted(name, access.allowed, access.disallowed)
        for name in get_app_config_tool_names()
    )


class MissingWorkingDirectoryError(ValueError):
    """A filesystem-validated cwd failure, never provider/model error text."""

    def __init__(self, path: str, message: str):
        self.path = str(path)
        super().__init__(message)


class WorktreeUnavailableError(Exception):
    """Raised when a worktree-flagged session's working directory no longer exists
    on disk and we refuse to silently fall back to the main checkout.

    Running a worktree session in the project's main directory is never correct —
    it lands the user's work on the wrong branch. A worktree session only needs
    its initial working directory to exist (exactly like a local session); we do
    NOT recreate anything on the resume path. When the directory is genuinely
    gone, callers (the query engines) convert this into a user-visible error
    event instead of executing in main.
    """

    def __init__(
        self,
        session_id: Optional[str],
        branch_name: Optional[str] = None,
        reason: str = "",
        path: Optional[str] = None,
        mismatch: Optional[str] = None,
        checkout_error: Optional[str] = None,
        message: Optional[str] = None,
    ):
        self.session_id = session_id
        self.branch_name = branch_name
        self.reason = reason
        self.path = path
        self.mismatch = mismatch
        if message:
            super().__init__(message)
            return
        branch = f" (branch '{branch_name}')" if branch_name else ""
        if mismatch:
            # The folder is present but on another branch: saying it "no
            # longer exists" sends the user looking for a deleted checkout.
            super().__init__(
                f"This session's checkout{branch} is on the wrong branch: "
                f"{mismatch}. Switch that folder back to its branch (keep the "
                f"other work on its own branch or checkout), then retry. "
                f"Refusing to run on the wrong branch or in the main checkout."
            )
            return
        if checkout_error:
            super().__init__(
                f"This session's worktree{branch} could not be prepared: "
                f"{worktree_error_detail(checkout_error)}. Fix the Git error and retry. "
                "Refusing to run in the main checkout."
            )
            return
        where = f" at {path}" if path else ""
        detail = f" ({reason})" if reason else ""
        hint = (
            f" — you can ask the agent there to recreate the worktree from "
            f"branch '{branch_name}'" if branch_name else ""
        )
        super().__init__(
            f"The working directory for this session{branch} no longer exists"
            f"{where}{detail}. Start a new session{hint}. Refusing to run in the "
            f"main checkout."
        )


def worktree_unavailable_error(session_row: Dict[str, Any]) -> Optional[WorktreeUnavailableError]:
    """The common upload/send refusal for a bound, unavailable checkout.

    Pure diagnosis only: callers decide when an existing checkout was required;
    this never prepares a checkout or changes placement.
    """
    from app.core import project_resolver

    branch = session_row.get("branch") or session_row.get("worktree_branch")
    if not (branch or session_row.get("worktree_id") or session_row.get("worktree_path")):
        return None
    mismatch = None
    try:
        mismatch = project_resolver.describe_checkout_mismatch(session_row)
    except Exception:  # noqa: BLE001 — diagnosis only; still refuse
        logger.debug("checkout mismatch diagnosis failed", exc_info=True)
    project = project_resolver.resolve_project_v2(session_row)
    return WorktreeUnavailableError(
        session_row.get("id"), branch_name=branch,
        reason="its checkout is not materialized on this device (or could not be prepared — see server logs)",
        mismatch=mismatch,
        checkout_error=_last_checkout_error(project["id"], branch) if project and branch else None,
    )


def _resolve_checkout_for_options(session_row: Dict[str, Any]) -> Optional[str]:
    from app.core import project_resolver

    # Only turn starts build options: a clean detached checkout of this
    # session's own goes back on its branch before the binding check (#1437).
    project_resolver.reattach_own_detached_checkout(session_row)
    _build_part("reattach")
    try:
        return project_resolver.resolve_cwd(session_row, raise_add_errors=True)
    except WorktreeAddError as exc:
        raise WorktreeUnavailableError(
            session_row.get("id"),
            branch_name=session_row.get("branch") or session_row.get("worktree_branch"),
            checkout_error=str(exc),
        ) from exc
    finally:
        # Lookup, validation and any materialization under the checkout lock.
        _build_part("resolve")


def own_new_branch_refusal(session_row: Dict[str, Any]) -> Optional[WorktreeUnavailableError]:
    """Refuse a turn whose own remote "new branch" checkout is not ready.

    A chat created from another device carries its new-branch intent on an
    ``ensure_worktree`` op that names its ``session_id`` (only new-branch ops
    do). Until that op is done the branch may already exist for ANOTHER chat,
    and resolving the binding would run this turn in that chat's tree. Failed
    and still-being-prepared get different messages; chats with no such op
    (local, existing-branch, sharing) are untouched. Only ``done`` proves this
    chat made the checkout: the branch-owner marker is written before
    ``git worktree add`` and proves an attempt, so a failed op is refused even
    when it names this chat. A chat has one such op, so retention deleting a
    ``done`` one leaves no op (normal resolution), never a failure behind it.
    """
    from app.db import git_ops as git_ops_db

    sid = session_row.get("id")
    branch = session_row.get("branch") or session_row.get("worktree_branch")
    if not sid or not branch:
        return None
    try:
        own = git_ops_db.latest_session_op(settings.effective_instance_id, "ensure_worktree", sid)
        if own is None or (own.get("params") or {}).get("branch") != branch or own.get("status") == "done":
            return None
        if own.get("status") in ("queued", "running"):
            return WorktreeUnavailableError(sid, branch_name=branch, message=(
                f"This chat's new branch '{branch}' is still being prepared on this device. "
                "Nothing ran; send your message again in a moment."))
    except Exception:  # noqa: BLE001 — a lookup failure must not block every turn
        logger.debug("Could not read this chat's checkout op", exc_info=True)
        return None
    error = (own.get("result") or {}).get("error") or "the checkout could not be created"
    return WorktreeUnavailableError(sid, branch_name=branch, message=(
        f"This chat's new branch could not be created on this device: {worktree_error_detail(error).rstrip('.')}. "
        "Nothing ran, and this chat will not use another chat's checkout. Start a new chat "
        f"with a different branch name, or with '{branch}' selected as an existing branch to share it."))


def _last_checkout_error(project_id: str, branch: str) -> Optional[str]:
    """Retain an inline/async claim's Git diagnostic if no ref was left to retry."""
    from app.db import git_ops as git_ops_db

    try:
        for row in git_ops_db.list_ops_for_runner(settings.effective_instance_id, "ensure_worktree"):
            if (row.get("project_v2_id") == project_id
                    and (row.get("params") or {}).get("branch") == branch):
                error = (row.get("result") or {}).get("error")
                return worktree_error_detail(error) if row.get("status") == "error" and error else None
    except Exception:  # noqa: BLE001 — diagnostic lookup must not change refusal
        logger.debug("Could not read checkout failure", exc_info=True)
    return None


def _claim_and_run_pending_checkout(
    project_v2: Dict[str, Any], branch: Optional[str]
) -> bool:
    """Spawn-path inline claim of a queued ``ensure_worktree`` git op.

    Returns True when an op for (this runner, this project, this branch) was
    found, won, and executed successfully — meaning a retry of ``resolve_cwd``
    is worth attempting. Returns False for "nothing queued", "someone else won
    the claim", or "the op failed"; every one of those leaves the caller on its
    normal refusal path.

    Never raises: a bug here must degrade to the honest
    ``WorktreeUnavailableError``, never to an opaque spawn crash.
    """
    if not branch:
        return False
    try:
        from app.core import git_ops_runner
        from app.core.config import settings as _settings
        from app.db import git_ops as git_ops_db

        me = _settings.effective_instance_id
        pending = git_ops_db.find_queued(
            me, project_v2.get("id"), "ensure_worktree", branch=branch
        )
        if pending is None:
            return False
        claimed = git_ops_db.claim_op(pending["id"], me)
        if claimed is None:
            # Lost the race. Must not wait here: this runs inside the sync
            # option builder and would occupy a run_sync worker for 30s.
            # The async preflight (ensure_pending_checkout) is the waiter.
            return False
        # This is the EXPECTED path for a session created from another device,
        # so it is announced as ordinary work (INFO) before it runs — not as the
        # aftermath of a failure.
        logger.info(
            "Materializing worktree via queued ensure_worktree op %s (branch %s)",
            claimed["id"], branch,
        )
        try:
            result = git_ops_runner.execute_ensure_worktree(claimed)
        except Exception as exc:  # noqa: BLE001 — the failure belongs on the row
            logger.warning(
                "Inline ensure_worktree claim failed for branch %s: %s", branch, exc
            )
            git_ops_db.fail_op(claimed["id"], str(exc))
            return False
        git_ops_db.complete_op(claimed["id"], result)
        logger.info(
            "Queued ensure_worktree op %s materialized branch %s -> %s",
            claimed["id"], branch, result.get("path"),
        )
        return True
    except Exception:  # noqa: BLE001 — degrade to the normal refusal path
        logger.warning(
            "Inline git-op claim errored for branch %s", branch, exc_info=True
        )
        return False


def _session_runtime(
    session_id: Optional[str],
    session_row: Optional[Dict[str, Any]],
    binding_row: Optional[Dict[str, Any]],
    working_dir_source: str,
    *,
    chat: bool = False,
) -> Dict[str, Any]:
    """``{"execution_mode", "base_branch", "placement_where"}`` for this session.

    Worktree mode is a v2 checkout bound to a branch; its base branch comes
    from the legacy worktree row when there is one, else None (unknown).
    ``placement_where`` is an EXPLICIT
    ``sessions.placement["where"]`` only: the implicit ``instance_id`` pin is
    every session, including the local lane, so surfacing it would say "shared
    runner" everywhere. Best-effort throughout: these are prompt facts, never
    a gate.
    """
    execution_mode, base_branch = "local", None
    if not chat and working_dir_source == "project-v2" and session_row and (
        session_row.get("branch") or session_row.get("worktree_branch")
    ):
        execution_mode = "worktree"
        try:
            wt_row = database.get_worktree_by_session(session_id)
            base_branch = (wt_row or {}).get("base_branch")
        except Exception:  # noqa: BLE001 — best-effort base_branch enrichment
            base_branch = None
    placement_where: Optional[str] = None
    try:
        from app.core.placement import _normalize_placement

        placement = _normalize_placement((binding_row or {}).get("placement"))
        placement_where = str((placement or {}).get("where") or "").strip() or None
    except Exception:  # noqa: BLE001 — placement is a prompt nicety, never a gate
        placement_where = None
    return {
        "execution_mode": execution_mode,
        # Unknown stays unknown (#1964): the chat may have forked from a
        # default branch that is not ``main``, or from a picked branch.
        "base_branch": (base_branch or None) if execution_mode == "worktree" else None,
        "placement_where": placement_where,
    }


def _rescue_pending_checkout(session_row: Dict[str, Any]) -> bool:
    """Pre-flight half of the branch-session race guard: materialize this
    session's checkout from a queued ``ensure_worktree`` op BEFORE the cwd
    resolver runs.

    Running first matters for the logs, not the outcome: letting
    ``resolve_cwd`` try and fail first records the checkout as "branch … not
    materializable on this runner" — a WARNING for the case that is about to
    succeed. The probe is one small indexed read, and a spawn with nothing
    queued (the overwhelming majority) pays only that, resolving the project
    only once an op is actually waiting.

    Never raises: any trouble here simply leaves the post-resolve guard —
    unchanged, still the authority on refusing — to run as before.
    """
    try:
        branch = session_row.get("branch") or session_row.get("worktree_branch")
        if not branch:
            return False
        from app.core import project_resolver
        from app.db import git_ops as git_ops_db

        probe = git_ops_db.find_queued(
            settings.effective_instance_id, None, "ensure_worktree", branch=branch
        )
        if probe is None:
            return False
        project_v2 = project_resolver.resolve_project_v2(session_row)
        if project_v2 is None:
            return False
        return _claim_and_run_pending_checkout(project_v2, branch)
    except Exception:  # noqa: BLE001 — degrade to the post-resolve guard
        logger.warning("Pending-checkout pre-flight errored", exc_info=True)
        return False


async def ensure_pending_checkout(
    session_row: Optional[Dict[str, Any]],
    timeout_s: float = 30.0,
) -> bool:
    """Wait for (or claim-run) a matching ``ensure_worktree`` on the event loop.

    One timeout budget for the whole preflight. Never calls ``ensure_checkout``
    unless this task won ``claim_op`` — the wait path must not double-add.
    Returns True if an owned missing Task checkout was restored or a matching
    op completed; False on timeout/error/nothing-to-do. The caller still runs
    ``build_session_options`` because cwd may already exist.
    """
    if not session_row:
        return False
    branch = session_row.get("branch") or session_row.get("worktree_branch")
    if not branch:
        return False
    # MessageSession and user-typed turns do not use Task message admission.
    # Restore a reclaimed Task cwd at execution too, before either native or
    # delegated options resolve it. Refusals remain actionable checkout errors
    # from build_session_options, never permission to use another checkout.
    from app.core.worker_checkout import (
        is_worker_branch, owns_switched_checkout, restore_worker_checkout_async,
    )

    path = session_row.get("worktree_path")
    restored = False
    # A worker that switched its own checkout to another branch is bound to
    # that branch; its missing folder still needs restoring (#944). Enter by
    # ownership of the saved path, never by the folder: a finisher holding the
    # lock may be about to remove a folder that exists right now. A refusal
    # becomes terminal in build_options_from_profile (switched_checkout_refusal).
    switched = (isinstance(path, str) and bool(path)
                and not is_worker_branch(branch, session_row.get("id") or "")
                and await asyncio.to_thread(owns_switched_checkout, session_row))
    if isinstance(path, str) and path and (switched or is_worker_branch(branch, session_row.get("id") or "")):
        from app.core.turn_scheduler import message_resume_lock

        # An old finisher may already be deleting the initially existing cwd.
        # Wait before checking it; a later finisher sees this queued/live turn.
        async with message_resume_lock(session_row["id"]):
            # A switched checkout that exists still goes through the restore:
            # it publishes a restore whose Git add finished but whose record
            # did not, before this turn edits the folder.
            from app.core.checkout_manager import _is_empty_cleanup_remnant

            def absent() -> bool:
                # Includes the empty folder a Windows cwd lock leaves (#1481).
                return not Path(path).is_dir() or _is_empty_cleanup_remnant(path, {"path": path})

            missing = await asyncio.to_thread(absent)
            if switched or missing:
                ok, note = await restore_worker_checkout_async(session_row["id"], follow_live_switch=False)
                restored = ok and missing and not await asyncio.to_thread(absent)
                if not ok:
                    logger.info("Checkout restore refused for %s: %s", session_row["id"], note)
    # Even after restoration, claim/wait for a queued operation below. Another
    # chat bound to this branch must not pretend it restored the owner's cwd.
    try:
        from app.core import git_ops_runner
        from app.core.config import settings as _settings
        from app.db import git_ops as git_ops_db
        from app.db.async_database import run_sync

        me = _settings.effective_instance_id
        pv2_id = session_row.get("project_v2_id")
        deadline = time.monotonic() + timeout_s

        def remaining() -> float:
            return max(0.0, deadline - time.monotonic())

        pending = await run_sync(
            git_ops_db.find_matching, me, pv2_id, "ensure_worktree", branch
        )
        zombies = await run_sync(
            git_ops_db.list_stale_running, me, pv2_id, "ensure_worktree", branch
        )
        pending_id = pending["id"] if pending else None
        for zombie in zombies:
            if zombie.get("runner_id") != me:
                continue
            if pending_id is not None and zombie["id"] == pending_id:
                continue
            logger.warning(
                "git_ops: failing stale running op=%s", zombie["id"]
            )
            await run_sync(git_ops_db.fail_op, zombie["id"], "stale running")
        if pending is None:
            return restored
        if pending["status"] == "queued":
            claimed = await run_sync(git_ops_db.claim_op, pending["id"], me)
            if claimed is not None:
                logger.info(
                    "Materializing worktree via queued ensure_worktree op %s "
                    "(branch %s)",
                    claimed["id"], branch,
                )
                try:
                    result = await run_sync(
                        git_ops_runner.execute_ensure_worktree, claimed
                    )
                except Exception as exc:  # noqa: BLE001 — failure belongs on the row
                    logger.warning(
                        "Inline ensure_worktree claim failed for branch %s: %s",
                        branch, exc,
                    )
                    # Keep the bounded Git diagnostic on the durable op; option
                    # building reads it even if the failed -b left no branch.
                    await run_sync(git_ops_db.fail_op, claimed["id"], worktree_error_detail(str(exc)))
                    return False
                await run_sync(git_ops_db.complete_op, claimed["id"], result)
                logger.info(
                    "Queued ensure_worktree op %s materialized branch %s -> %s",
                    claimed["id"], branch, result.get("path"),
                )
                return True
            # Lost the race; wait on the same id rather than double-add.
        wait_started = time.monotonic()
        while remaining() > 0:
            row = await run_sync(git_ops_db.get_op, pending["id"])
            if row is None or row["status"] in ("done", "error"):
                status = (row or {}).get("status")
                logger.info(
                    "git_ops: spawn wait finished op=%s status=%s duration=%.2fs",
                    pending["id"], status, time.monotonic() - wait_started,
                )
                return bool(row) and row["status"] == "done"
            await asyncio.sleep(min(0.2, remaining()))
        logger.warning("git_ops: spawn wait timed out op=%s", pending["id"])
        return False
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 — degrade to the normal refusal path
        logger.warning(
            "ensure_pending_checkout errored for branch %s", branch, exc_info=True
        )
        return False


# Token budgets for thinking modes (token-based thinking)
THINKING_TOKEN_BUDGETS = {
    'think': 8000,
    'think_harder': 24000,
    'ultra_think': 64000
}


def _build_thinking_config(
    config: Dict[str, Any],
    model: Optional[str],
    overrides: Optional[Dict[str, Any]] = None,
    session_effort: Optional[str] = None,
    allow_profile_effort: bool = True,
) -> Dict[str, Any]:
    """
    Build thinking/effort configuration for AgentOptions.

    Thinking and effort are independent fields:
    - thinking: ThinkingConfigAdaptive|ThinkingConfigEnabled|ThinkingConfigDisabled
      - 'adaptive': model decides when/how much to think
      - 'enabled' + budget_tokens: token-budget based thinking
      - 'disabled': suppress extended thinking
    - effort: 'low'|'medium'|'high'|'max' - controls reasoning depth
      Works independently of (and alongside) thinking config.

    Chat-level overrides (thinking_mode, effort) take priority over profile config.

    Args:
        config: Profile configuration dict
        model: Model name (e.g., 'opus', 'sonnet', 'haiku')
        overrides: Optional query-level overrides dict (may contain 'thinking_mode' and/or 'effort')
        session_effort: The effort the session itself is bound to (picked at
            session creation, not pinned by the agent). Beaten by a
            query-level override, beats the agent's legacy config.effort.
        allow_profile_effort: False for worker sessions, which use the model
            default when neither spawn nor caller selected an effort.

    Returns:
        Dict with thinking/effort configuration to spread into AgentOptions
    """
    result: Dict[str, Any] = {}
    overrides = overrides or {}

    # Resolve thinking config: override takes priority over profile config
    thinking_mode = overrides.get('thinking_mode') or config.get('thinking_mode', 'default')

    if thinking_mode == 'disabled':
        result['thinking'] = {'type': 'disabled'}
        logger.debug("Thinking disabled by config")
    elif thinking_mode == 'adaptive':
        result['thinking'] = {'type': 'adaptive'}
        logger.debug("Using adaptive thinking")
    elif thinking_mode in THINKING_TOKEN_BUDGETS:
        budget_tokens = THINKING_TOKEN_BUDGETS[thinking_mode]
        result['thinking'] = {'type': 'enabled', 'budget_tokens': budget_tokens}
        logger.debug(f"Using token-based thinking with budget={budget_tokens}")
    # 'default' or unrecognized: omit thinking field, so the leg uses its default

    # Resolve effort: override takes priority over profile config (independent of thinking)
    # Preserve recognized values here; the adapter validates the selected route and model.
    effort = overrides.get('effort') or session_effort
    if not effort and allow_profile_effort:
        effort = config.get('effort')
    if effort and effort in ('none', 'minimal', 'low', 'medium', 'high', 'max', 'xhigh', 'ultra'):
        result['effort'] = effort
        logger.debug(f"Using effort={effort}")

    return result


def _resolve_thinking_display(
    config: Dict[str, Any],
    overrides: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Resolve the thinking-display CLI flag value ("summarized" | "omitted").

    Opus 4.7 silently defaults ``display`` to ``"omitted"`` (signature-only, no
    thinking text). Callers that want summarized thinking text must pass
    ``summarized``.

    Forwarded via ``extra_args={"thinking-display": ...}``, the one
    ``extra_args`` key the harness adapter honors (it rides to the CLI as a raw
    flag and to the native anthropic lane via ``SessionOptions.extra``).
    """
    overrides = overrides or {}
    value = overrides.get('thinking_display') or config.get('thinking_display')
    if value in ('summarized', 'omitted'):
        return value
    return None


def _is_interactive_run(
    overrides: Dict[str, Any], session_row: Optional[Dict[str, Any]]
) -> bool:
    """Whether a run that names no model was started by the owner typing.

    The same filters ``analytics.get_most_used_models`` counts on: a typed
    turn source in a visible session that is not an automation run, a
    delegated worker or a voice call. Anything unknown is unattended.
    """
    if overrides.get("turn_source") not in _INTERACTIVE_TURN_SOURCES:
        return False
    row = session_row or {}
    if not row:
        return False
    if row.get("automation_id") or row.get("is_worker") or row.get("hidden"):
        return False
    return (row.get("mode") or "") != "voice"


def _continues_approved_generation(
    overrides: Optional[Dict[str, Any]], session_row: Optional[Dict[str, Any]]
) -> bool:
    """Whether this wake carries the owner's Approve of a generation spend
    (``continues_approved_generation``), in a chat a typed turn would be
    interactive in. It may finish that one call and stays unattended otherwise.
    """
    overrides = overrides or {}
    return bool(overrides.get("continues_approved_generation")) and _is_interactive_run(
        {**overrides, "turn_source": "user"}, session_row)


def _generation_choices(ai_tools_config, session_row, api_user_id) -> dict:
    """Remembered generation choices of the account behind this run.

    Read only when one of the four generation tools (image, video, audio, 3D)
    is attached; a searchModels-only or transform-only session neither reads
    nor migrates. Reading also migrates the saved Settings media defaults once
    (app.core.generation_choices).
    """
    from app.mcp.ai_tools_sdk import UNIFIED_TOOL_KINDS, _is_tool_enabled

    if not any(_is_tool_enabled(name, ai_tools_config or {}) for name in UNIFIED_TOOL_KINDS):
        return {"remembered": {}, "last": {}, "migrated": False}
    from app.core import generation_choices

    caller = dict(session_row or {})
    if api_user_id:
        caller["api_user_id"] = api_user_id
    return generation_choices.for_session(caller)


def _generation_context(
    ai_tools_config: dict[str, Any], session_row: dict[str, Any] | None,
    api_user_id: str | None, *, session_id: str | None,
    unattended: bool, chat_mode: bool = False, native_generation: bool = False,
    turn_source: str | None = None, continues_approval: bool = False,
) -> "RunContext":
    from app.core.generation_confirmations import ask_on_prompt
    from app.core.generation_resolver import RunContext

    # Native-only grants still need the same saved choices, without enabling
    # any additional MCP tools on the session's permitted surface.
    choice_config = dict(ai_tools_config)
    if native_generation:
        choice_config["image_generation"] = True
    choices = _generation_choices(choice_config, session_row, api_user_id)
    # Each generation call re-reads the store through the same identity, so a
    # pick saved or forgotten in an earlier turn applies (with_current_choices).
    session_row = dict(session_row) if session_row else None
    owner_prompt = partial(ask_on_prompt, session_id, (session_row or {}).get("profile_id")) if session_id else None
    return RunContext(session_id=session_id, unattended=unattended,
                      owner=bool(session_row) and not api_user_id, api_user_id=api_user_id,
                      chat_mode=chat_mode, remembered_choices=choices["remembered"],
                      last_choices=choices["last"], job_choices=choices.get("job"),
                      choices_unreadable=bool(choices.get("unreadable")),
                      choices_loader=lambda: _generation_choices(choice_config, session_row, api_user_id),
                      turn_source=turn_source if isinstance(turn_source, str) else None,
                      requires_active_turn=bool(session_id),
                      voice_mode=bool(session_row and session_row.get("mode") == "voice"),
                      spend_prompt=None if unattended else owner_prompt,
                      approved_wake_prompt=owner_prompt if unattended and continues_approval else None)


#: A turn whose bound provider row was deleted. Plain words, no raw id.
REMOVED_PROVIDER_MESSAGE = (
    "The AI provider this chat was using has been removed. "
    "Pick another model to continue."
)


def _default_provider_model_without_claude(
    *, prefer_most_used: bool = False,
) -> Optional[tuple]:
    """``(provider id or None, model)`` for a run that names no model, or None.

    ``credential_gate.default_run_model``: with ``prefer_most_used`` (an
    interactive run) the owner's most used model when its provider is still
    usable; then Claude's default while Claude has its credential, else a
    usable provider's own default model, else ``(None, None)`` when ready
    provider(s) have every model disabled (raises ``AgentSetupRequired``), else
    the registry default. None when that is just the registry default.
    """
    from app.core import credential_gate

    try:
        from app.core.model_registry import DEFAULT_MODEL

        provider_id, model = credential_gate.default_run_model(
            prefer_most_used=prefer_most_used,
        )
        if not model:
            raise credential_gate.AgentSetupRequired(credential_gate.NO_ENABLED_MODELS_MESSAGE)
        if provider_id or model != DEFAULT_MODEL:
            return provider_id, model
        return None
    except credential_gate.AgentSetupRequired:
        raise
    except Exception:  # noqa: BLE001
        logger.warning("Could not pick a default provider model", exc_info=True)
        return None


def build_options_from_profile(
    profile: Dict[str, Any],
    project: Optional[Dict[str, Any]] = None,
    overrides: Optional[Dict[str, Any]] = None,
    resume_session_id: Optional[str] = None,
    can_use_tool: Optional[callable] = None,
    hooks: Optional[Dict[str, list]] = None,
    api_user_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> tuple[AgentOptions, None]:
    """
    Convert a profile to AgentOptions with all available options.

    Returns:
        Tuple of (AgentOptions, agents_dict)
        - AgentOptions: SDK options with agents included for Docker/Linux, excluded for Windows
        - agents_dict: Always None; agents are dispatched through the harness

    Args:
        profile: Profile configuration dict
        project: Optional project configuration
        overrides: Optional override settings
        resume_session_id: Optional SDK session ID to resume (from Claude SDK)
        can_use_tool: Optional permission callback
        hooks: Optional hooks configuration
        api_user_id: Optional API user ID for user-specific credential resolution
        session_id: Optional our session ID (for worktree lookup)

    Note: Agents are always passed programmatically via options.agents for tool
    enforcement.
    """
    config = profile["config"]
    overrides = overrides or {}
    _start_turn_prewarms()

    # Determine the working directory. Priority order:
    # 1. Override cwd (explicit worktree path from agent engine)
    # 2. Session worktree (for resumed sessions)
    # 3. Project path
    # 4. Profile config cwd
    # 5. Default workspace
    working_dir_source = "workspace"

    # The session row, fetched ONCE below and reused by both the v2 resolver seam
    # and the fail-fast rebind guard (so neither re-fetches). None outside the
    # session_id branch (e.g. override / project-only spawns).
    session_row = None
    if session_id:
        try:
            session_row = database.get_session(session_id)
        except Exception:
            session_row = None
    _build_phase("session_row")

    # #944: a Task worker that switched its own checkout and lost the folder
    # to cleanup. The pre-turn restore refused, so stop here: no other cwd
    # resolver (a saved cwd override, a recorded-tip branch recovery) may run.
    if session_row:
        from app.core.worker_checkout import switched_checkout_refusal

        refusal = switched_checkout_refusal(session_row)
        if refusal:
            raise WorktreeUnavailableError(
                session_id, branch_name=session_row.get("branch"),
                message=f"This worker cannot run: {refusal}.")
    _build_part("preflight")

    # Who sent this turn (#641): a preview or unknown caller keeps the ceiling.
    turn_caller_value = turn_caller(overrides)
    if runtime_session_mode(session_row, caller=turn_caller_value) == "chat":
        # Do not resolve/materialize a stale project binding before choosing the
        # chat cwd. Even spawning a Chat session must not perform repository work.
        project = None
        working_dir = str(ensure_chat_uploads_dir())
        working_dir_source = "chat uploads"
    elif runs_in_owner_chat_folder(session_row, caller=turn_caller_value):
        # #641: the owner's no-project chat is a normal session in its own
        # workspace folder; its projectless Task workers share it.
        project = None
        working_dir = str(owner_chat_cwd())
        working_dir_source = OWNER_CHAT_SOURCE
    elif overrides.get("cwd"):
        # Override takes highest priority - used by agent engine for worktrees
        working_dir = overrides.get("cwd")
        working_dir_source = "override"
    elif session_id:
        # V2 projects: the origin-keyed resolver is the SINGLE cwd authority for
        # every session (resolver-FIRST, no project_v2_id gate). This is the SPAWN
        # path, so resolve_cwd materializes the checkout (git worktree add) and
        # lazily self-heals project_v2_id + sessions.branch off the legacy
        # project_id / worktree_branch. Fetch the session row ONCE.
        from app.core import project_resolver

        # RACE GUARD, first half. A branch session created FROM ANOTHER
        # DEVICE arrives with a queued ``ensure_worktree`` op instead of a
        # materialized checkout, and its first turn can be claimed before the
        # git-ops loop's next 5s tick. Run that op HERE, so the expected remote
        # path materializes the checkout instead of tripping the resolver's
        # not-materializable warning on the way to the same result. Nothing
        # queued → no-op; the post-resolve guard below still covers ops that
        # appear after this point.
        if session_row:
            _rescue_pending_checkout(session_row)
            # A failed or unfinished own new-branch checkout must not resolve
            # to another chat's checkout of the same branch name.
            refusal = own_new_branch_refusal(session_row)
            if refusal is not None:
                raise refusal
            _build_part("rescue")

        v2_cwd = _resolve_checkout_for_options(session_row) if session_row else None
        if v2_cwd is not None:
            working_dir = v2_cwd
            working_dir_source = "project-v2"
        else:
            # resolve_cwd returned None. Two cases, distinguished by whether the
            # session resolves to a project_v2 at all:
            #  (i) it HAS a project_v2 but that project is not materialized on THIS
            #      runner (its checkout lives only on another install) → refuse
            #      rather than silently running in the wrong place. A worktree-
            #      flagged session raises WorktreeUnavailableError (carrying the
            #      branch); the query engines convert it to a user-visible event. A
            #      plain session raises an actionable "not checked out here" error.
            #  (ii) it has NO project_v2 and no live legacy project row (orphan /
            #      project-less session) → legacy parity: the profile-config cwd,
            #      else the default workspace.
            project_v2 = (
                project_resolver.resolve_project_v2(session_row)
                if session_row
                else None
            )
            if project_v2 is not None:
                row = session_row or {}
                branch = row.get("branch") or row.get("worktree_branch")
                if branch or row.get("worktree_id") or row.get("worktree_path"):
                    # RACE GUARD. A branch session created FROM ANOTHER
                    # DEVICE leaves a queued ``ensure_worktree`` git op for us
                    # instead of a materialized checkout, and its first turn can
                    # be claimed before the git-ops loop's next 5s tick. That op
                    # row is the DURABLE CARRIER of the caller's
                    # ``create_new_branch`` intent — a brand-new branch exists
                    # nowhere yet, so failing here would strand the session
                    # permanently rather than merely delay it. Claim and execute
                    # the matching op INLINE (the claim is the same conditional
                    # UPDATE the loop uses, so exactly one of us ever runs it),
                    # then retry cwd resolution ONCE.
                    retry_cwd = None
                    claimed = bool(session_row) and _claim_and_run_pending_checkout(
                        project_v2, branch
                    )
                    # The fallback lookup and claim are a second rescue, so the
                    # retry's reattach step starts clean.
                    _build_part("rescue")
                    if claimed:
                        retry_cwd = _resolve_checkout_for_options(session_row)
                    if retry_cwd is None:
                        raise worktree_unavailable_error(row)
                    working_dir = retry_cwd
                    working_dir_source = "project-v2"
                else:
                    raise ValueError(
                        f"This session's project is not checked out on this device "
                        f"(project '{project_v2.get('name') or project_v2.get('origin')}'). "
                        f"Clone the repository here and open the project, then try again."
                    )
            elif config.get("cwd"):
                working_dir = config.get("cwd")
                working_dir_source = "profile config"
            else:
                working_dir = str(settings.effective_workspace_dir)
    elif project:
        working_dir = get_project_working_dir(project)
        working_dir_source = "project"
    elif config.get("cwd"):
        working_dir = config.get("cwd")
        working_dir_source = "profile config"
    else:
        working_dir = str(settings.effective_workspace_dir)
    _build_phase("cwd")

    # ── The session's sidepanel lane, resolved BEFORE the cwd is final ───────
    #
    # The chat lane repoints the working directory below, so the lane has to
    # be known here, not at the run-binding block further on.
    # Read off the session row (the same snapshot the binding block reuses);
    # ``session_row`` is only populated inside the session_id branch above, so a
    # cwd-override or project-only spawn re-fetches or resolves to 'code'.
    _binding_row = session_row
    if _binding_row is None and session_id:
        try:
            _binding_row = database.get_session(session_id)
        except Exception:  # noqa: BLE001 — a lookup failure falls back to config
            _binding_row = None
    session_mode = runtime_session_mode(_binding_row, caller=turn_caller_value)
    work_meta = overrides.get("_assistant_proactive")
    work_turn = is_work_run(work_meta)
    if work_turn:
        # A background work run (a ``work`` duty). Its provenance must hold
        # against the durable rows (the local work-session marker included)
        # before anything is built, or the turn gets nothing (this raises).
        # Its session row must be stored as a Chat session, and the Chat
        # transport applies whatever the stored mode resolves to: no setting
        # sources, plugins, hooks, profile CLI arguments or extra MCP servers.
        from app.core.owner_services import assert_proactive_allowed

        if not session_id:
            raise ValueError("A work run needs its session")
        assert_proactive_allowed(work_meta, session_id)
        if session_mode_of(_binding_row) != "chat":
            raise ValueError("A work run's session must be a Chat session")
        session_mode = "chat"
    from app.core.session_orchestration import is_owner_session
    # A no-project chat that keeps the ceiling but is the owner's (a preview
    # cookie's or a watch investigation's): read-only coordination tools.
    # Owner top-level authority, read once: WorkingRecord is registered only
    # where it can run (it refuses children, workers and API-key sessions).
    owner_session = is_owner_session(_binding_row)
    # Never for a work run: it coordinates nothing, asks the owner nothing
    # and gets no app-config server or working record.
    owner_coordinator = session_mode == "chat" and owner_session and not work_turn
    # The owner's own no-project chat: a normal (code-lane) session (#641)
    # that still carries its working record, as a coordinator does.
    owner_chat = session_mode == "code" and owner_workspace_chat(
        _binding_row, caller=turn_caller_value)

    # Where and how this session runs (execution mode, a worktree's base
    # branch, the runtime placement). The adapter renders it into every
    # agent's environment section (environment.session_runtime_lines).
    session_runtime = _session_runtime(
        session_id, session_row, _binding_row, working_dir_source,
        chat=session_mode == "chat",
    )

    if session_mode == "chat":
        # A chat session RUNS INSIDE its own uploads folder. This is not
        # cosmetic and it is not about tidiness: it is half of the read fence.
        # The delegated CLI auto-approves any read whose path resolves inside the
        # session's working directory — before the permission-prompt tool, and so
        # before anything the app could say about it. Left on the workspace root
        # (the parent of every project checkout on this machine) that auto-
        # approval would hand a projectless chat every .env and credential file
        # under it. Pointed at the uploads folder, the CLI's own shortcut lands
        # on exactly the files the fence was going to allow anyway, and every
        # other path falls through to the callback that denies it.
        working_dir = str(ensure_chat_uploads_dir())
        working_dir_source = "chat uploads"
    if work_turn:
        # The validated work run (above) runs in its own lane and in its own
        # scratch folder: the only files it may touch, so the delegated CLI's
        # in-cwd shortcuts land on exactly those (every call is still fenced).
        # A scratch folder redirected by a symlink or junction is refused
        # before it is created or used.
        working_dir = str(prepare_work_scratch(work_meta.get("scratch_dir")))
        working_dir_source = "work scratch"

    # Fail fast when the resolved cwd doesn't exist: an invalid cwd otherwise
    # surfaces as an opaque OS-level spawn failure (WinError 267 "directory name
    # is invalid") deep inside the adapter's connect. Shared-DB installs can
    # carry project rows whose paths only exist on another machine — name the
    # path so the failure is actionable. The default workspace is ours to create.
    if not Path(working_dir).is_dir():
        if working_dir_source == "workspace":
            Path(working_dir).mkdir(parents=True, exist_ok=True)
        else:
            # No cross-install project rebind here anymore: the origin resolver
            # (resolve_cwd, above) owns cwd for every session and already
            # materializes / self-heals onto THIS runner's checkout, so a session
            # cwd never reaches this point stale. The remaining sources — a
            # project-only spawn, an override, or a profile-config cwd — name a
            # concrete path we do NOT own, so surface it honestly.
            detail = (
                f"project '{project['name']}'"
                if working_dir_source == "project" and project and project.get("name")
                else working_dir_source
            )
            raise MissingWorkingDirectoryError(
                str(working_dir),
                f"Working directory does not exist: {working_dir} (from {detail}). "
                f"The path may belong to a different install or have been moved — "
                f"update or remove the project/profile path, or pick another project."
            )
    _build_phase("lane")

    # Get AI tools config (used for MCP tool registration + env vars, not system prompt)
    ai_tools_config = config.get("ai_tools")

    # Build system prompt
    system_prompt = config.get("system_prompt")
    override_append = overrides.get("system_prompt_append", "")

    # Get the active security instructions (custom or default). A worker turn's
    # reply is read by the agent that started it, not shown in the chat, so it
    # gets a short report note instead of the chat-display text.
    security_instructions = (
        WORKER_REPORT_INSTRUCTIONS if _is_worker_run(session_id)
        else get_security_instructions()
    )
    # ShowPage puts a page in this chat: not for a worker, whose reply goes to
    # another agent, nor where the agent's tool list or the lane leaves it out.
    page_access = lane_tool_access(config, session_mode, owner_session=owner_coordinator,
                                   proactive=overrides.get("_assistant_proactive"), session_id=session_id)
    page_surface = turn_tool_surface(page_access.allowed, page_access.disallowed, overrides)
    shows_pages = not _is_worker_run(session_id) and not work_turn and tool_permitted(
        SHOW_PAGE_NAME, *page_surface)
    if not shows_pages:
        security_instructions = without_show_page(security_instructions, creates_files=any(
            tool_permitted(name, *page_surface) for name in ("Write", "Bash")))

    if system_prompt is None:
        # No preset - just security instructions as plain text
        final_system_prompt = security_instructions

        if override_append:
            final_system_prompt += "\n\n" + override_append
    elif isinstance(system_prompt, dict):
        prompt_type = system_prompt.get("type", "preset")

        if prompt_type == "custom":
            # Custom system prompt - use content directly with security instructions
            # Content can be empty/blank
            custom_content = system_prompt.get("content", "") or ""

            # Start building the prompt. No environment block here, whatever
            # the config says: the retired ``inject_env_details`` key is
            # ignored (app/db/profiles.py drops it on read and write). The
            # harness adds the environment for every profile: the compiled
            # ``# Environment`` section (with ``aih_session_runtime``'s lines
            # beside the Worker line) and a per-turn date/branch reminder
            # (fluid's on the native leg, the adapter's on a delegated leg
            # whose prompt replaces Claude Code's preset).
            prompt_parts = [security_instructions]

            # Add custom content if provided
            if custom_content:
                prompt_parts.append(custom_content)

            # Add override append if provided
            if override_append:
                prompt_parts.append(override_append)

            final_system_prompt = "\n\n".join(prompt_parts)
        else:
            # Preset system prompt - pass the preset with append
            existing_append = system_prompt.get("append", "")
            full_append = security_instructions
            if existing_append:
                full_append += "\n\n" + existing_append
            if override_append:
                full_append += "\n\n" + override_append

            final_system_prompt = {
                "type": "preset",
                "preset": system_prompt.get("preset", "claude_code"),
                "append": full_append
            }
    else:
        # String system prompt - use it directly with security instructions
        final_system_prompt = security_instructions + "\n\n" + str(system_prompt)

        if override_append:
            final_system_prompt += "\n\n" + override_append

    # Keep the exact boundary between the selected chat persona and the
    # app-owned blocks appended below. A desktop turn can use its own persona
    # on a pooled session without losing the owner's or host's restrictions.
    profile_prefix = (final_system_prompt.get("append", "") if isinstance(final_system_prompt, dict)
                      else final_system_prompt).strip()

    # SDK AgentDefinitions are retired: the CLI's native Task/Agent/Workflow
    # tools are banned on the delegated leg (harness_adapter passes
    # --disallowed-tools), so ``agents_dict`` is permanently None.
    #
    # ``enabled_agents``/``agent_invoke_mode`` are a CONTEXT-DECLARATION
    # concern — see
    # app.core.agent_provider_models.available_subagents.
    # The resolved name+description list is stamped onto the options object as
    # ``aih_declared_agents`` further down and projected by the fluid
    # HarnessAdapter onto the compiled prompt's agents index. Dispatch itself is
    # never gated by it.
    agents_dict = None

    # No built-in-subagent prompt instructions: the Task tool's own description
    # tells the model how to dispatch agents, and the agents carry their prompts.

    # Inject app-config system prompt instructions when the picker permits the
    # app_config group and the session is an admin one.
    if (session_mode != "chat" or owner_coordinator) and _app_config_permitted(config) and not api_user_id:
        from app.mcp.app_config_sdk import APP_CONFIG_SYSTEM_PROMPT
        if isinstance(final_system_prompt, dict):
            current_append = final_system_prompt.get("append", "")
            final_system_prompt["append"] = current_append + "\n\n" + APP_CONFIG_SYSTEM_PROMPT
        else:
            final_system_prompt += "\n\n" + APP_CONFIG_SYSTEM_PROMPT

    # The owner working record is NOT part of the system prompt: it changes
    # whenever a report lands or an item moves, and a system-prompt change
    # re-bills the whole cached prefix and replaces the pooled client on an
    # ordinary wake (#680). The harness adapter appends the current snapshot to
    # the turn's user message instead (app.core.working_record.turn_note);
    # only the stable eligibility flag rides on the options.
    working_record_context = bool((owner_coordinator or owner_chat) and session_id)
    # The owner agent's own conversation (#2261): who it is goes in the system
    # prompt (stable: it changes only on a rename); its duties, waiting posts
    # and spend ride each turn's user message (app.core.agent_state).
    agent_conversation = False
    if (owner_coordinator or owner_chat) and session_id:
        from app.core.agent_settings import owner_agent_lane

        agent_conversation = owner_agent_lane(session_id, session_mode, owner_coordinator)
    if agent_conversation:
        from app.core.agent_identity import standing_instruction

        final_system_prompt = _append_system_block(final_system_prompt, standing_instruction(session_id))
    _build_phase("prompt")

    # ── The session's own run binding ───────────────────────────────────────
    #
    # The user picks the model, effort level and permission mode when the
    # session is created and they live on the session row. The row is read
    # ONCE, up with the working directory — the chat lane's cwd is derived from
    # it and had to be settled before the environment-details block rendered
    # the path into the prompt — and every binding below reads that same
    # snapshot. A session-LESS build (tests,
    # project-only spawns) has no row and falls through to the agent's config.
    _session_effort = (_binding_row or {}).get("effort")
    _session_fast = (_binding_row or {}).get("fast")
    _session_permission_mode = (_binding_row or {}).get("permission_mode")
    # The turn's own window wins, like model/effort/permission. A queued turn's
    # copy is replaced with the session's saved pin when it is enqueued and
    # again when it is claimed (app.db.turns), so a stale snapshot from an
    # older turn never reaches here; what does is an explicit pick, such as an
    # API stream request that runs without the turn queue.
    _context_window_value = overrides.get("context_window") or (
        _binding_row or {}
    ).get("context_window")
    try:
        context_window = int(_context_window_value) if _context_window_value else None
    except (TypeError, ValueError):
        context_window = None
    if context_window is not None and context_window <= 0:
        context_window = None
    # Fast mode. A BOOLEAN, so the usual ``or`` chain would swallow an
    # explicit False: test the override for presence, not truthiness, and only
    # fall back to the session row when the turn said nothing. There is no
    # agent-config fallback — fast mode is a per-session user choice.
    _fast_value = (
        overrides["fast"]
        if overrides.get("fast") is not None
        else _session_fast
    )
    fast = None if _fast_value is None else bool(_fast_value)
    # The speed tier refines ``fast`` (app/core/model_speed.py). A turn that
    # names a tier wins; one that sends only ``fast`` (an older client) keeps
    # the session's tier when it is on, and ``fast`` off is Standard.
    from app.core.model_speed import normalize_speed, resolve_speed

    _speed_override = normalize_speed(overrides.get("speed"))
    if _speed_override is not None:
        fast = _speed_override != "standard"
        speed = _speed_override
    else:
        speed = resolve_speed(fast, (_binding_row or {}).get("speed"))

    # Determine permission mode. Like the model and effort, this is the
    # session's own binding with the agent's legacy config as the fallback for
    # older sessions; a query-level override still wins for this turn.
    permission_mode = (
        overrides.get("permission_mode")
        or _session_permission_mode
        or config.get("permission_mode")
        or "default"
    )
    # #553: the runtime ceiling applies equally to legacy and explicit chats.
    # Ask/Auto/Bypass stay selected; Accept Edits has nothing to approve here.
    permission_mode = permission_mode_for_session_mode(permission_mode, session_mode)

    # An owner coordination chat (no project): the app asks the owner on the permission prompt for the
    # high-risk calls itself (``app.core.background_permissions``).
    assistant_scope = ({"session_id": session_id, "home_session_id": session_id,
                        "roots": [], "cwd": working_dir,
                        "agent_conversation": agent_conversation} if owner_coordinator else None)
    if owner_coordinator:
        from app.core.coordinator_files import roots
        try:
            assistant_scope["roots"] = [str(path) for path in roots()]
        except Exception:  # noqa: BLE001 — failed registry reads cannot grant paths
            logger.warning("Could not resolve coordinator read roots", exc_info=True)

    # Stderr callback for AgentOptions.stderr (SDK-shaped; the harness adapter
    # ignores it). Lazy %-formatting avoids f-string overhead when debug is off.
    def stderr_callback(line: str):
        logger.debug("[Claude CLI stderr] %s", line)

    # Process model selection.
    # The preset model values (haiku, sonnet, opus, fable) are Claude Code CLI
    # shorthand aliases; custom model IDs pass through as-is too.
    # Model provider. Resolution:
    # a query-level override wins; otherwise the SESSION's bound provider
    # (sessions.provider_id, stamped at creation from the model the user
    # picked) is authoritative for a real session spawn — editing the agent
    # later never reroutes a live session, and a NULL binding stays native even
    # if the agent now carries a provider. Only session-LESS builds (e.g. tests
    # / project-only spawns) fall back to the agent's config.provider. None =
    # native Anthropic; when set, the env is overlaid with the provider's vars
    # (apply_provider_env).
    if _binding_row is not None:
        provider_id = overrides.get("provider") or _binding_row.get("provider_id")
    else:
        provider_id = overrides.get("provider") or config.get("provider")

    # The session's model. Agents do not pin one: the user picks a
    # model when the session is created and it lands on the row, so the
    # SELECTION is this turn's override or the row's own binding. The legacy
    # chain below only carries older sessions, whose column is NULL —
    # ``launched_model`` (what that session actually last ran on) first, then
    # the agent's old config.model — so upgrading never reroutes an existing
    # conversation.
    _selected_model = overrides.get("model") or (_binding_row or {}).get("model")
    _legacy_model = (_binding_row or {}).get("launched_model") or config.get("model")
    raw_model = _selected_model or _legacy_model
    model_to_use = raw_model
    # A legacy fallback may itself be a ``prov:<pid>:<mid>`` composite (an
    # agent whose config.model was picked from a provider, or a launched_model
    # stamped from one). It must not REBIND the provider (see below), but when
    # it names the provider this session is already bound to, only the bare
    # model id may go on the wire — the composite is an app-side encoding a
    # provider would reject, and it would hide the model from per-model
    # checks such as the safety-check fallback.
    if not _selected_model and provider_id:
        _legacy_decoded = decode_provider_model(_legacy_model)
        if _legacy_decoded is not None and _legacy_decoded[0] == provider_id:
            model_to_use = _legacy_decoded[1]

    # ── The composer's model override may REBIND the provider ───────────────
    #
    # The ``or``-chain above can only SET a provider, never clear one, so two
    # selection shapes re-resolve the binding for THIS turn. The selection is
    # durable: the turn intake writes it back to ``sessions.model`` /
    # ``sessions.provider_id`` (``set_session_run_binding``), so the rebind
    # below and the stored row always describe the same leg.
    #
    #   1. a ``prov:<pid>:<mid>`` composite → provider_id = pid (beats the
    #      session binding), model = mid. Validated against the provider row so
    #      an unknown/disabled provider or an uncurated model fails LOUDLY here
    #      (ValueError → a user-visible error frame in both query engines)
    #      instead of shipping garbage upstream and 4xx-ing mid-turn.
    #   2. a plain native-Claude pick (registry alias or ``claude-*``) on a
    #      provider-bound session, where the bound provider does NOT curate that
    #      id → provider_id = None, i.e. back to the native/delegated Claude leg.
    #      The curated-id exemption keeps an Anthropic-API provider row that
    #      serves real ``claude-*`` ids on its own provider (case 3).
    #
    #   3. anything else (a bare model id belonging to the bound provider, a
    #      custom id, no override at all) keeps the binding as resolved above.
    #
    # An explicit ``overrides["provider"]`` (internal callers: Task workers,
    # generation) still pins the provider and is never cleared by a
    # model pick.
    # Only an EXPLICIT selection (this turn's override or the session's own
    # binding) may rebind the provider. The legacy fallbacks above must not:
    # an older provider session whose launched_model happens to read as a
    # native Claude id would otherwise silently drop back to the native leg.
    _override_model = _selected_model
    _decoded_model = decode_provider_model(_override_model)
    provider_pin_id = _decoded_model[0] if _decoded_model else provider_id
    _bound_provider_row = None
    if _decoded_model is not None:
        _decoded_pid, _decoded_mid = _decoded_model
        from app.core.provider_agent import validate_provider_model

        _validation = validate_provider_model(
            _decoded_pid, _decoded_mid, require_servable=False
        )
        if not _validation.ok:
            from app.core.provider_agent import PROVIDER_MISSING

            if _validation.code == PROVIDER_MISSING:
                # The session's bound row was deleted: say so, never reroute.
                raise ValueError(REMOVED_PROVIDER_MESSAGE)
            raise ValueError(
                _validation.reason
                or f"Model '{_decoded_mid}' is not available on provider "
                   f"'{_decoded_pid}'."
            )
        _bound_provider_row = _validation.provider
        provider_id = (_bound_provider_row or {}).get("id") or _decoded_pid
        model_to_use = _decoded_mid
    elif _override_model and provider_id and not overrides.get("provider"):
        _bound_provider_row = database.resolve_model_provider(
            provider_id, include_token=False
        )
        if is_native_claude_model(_override_model):
            from app.core.provider_agent import keeps_bare_pick

            if not keeps_bare_pick(_bound_provider_row, _override_model):
                logger.info(
                    "[Provider] Model override %r clears the session's provider "
                    "binding %r for this turn (native Claude pick).",
                    _override_model,
                    provider_id,
                )
                provider_id = None
                _bound_provider_row = None

    # Last-resort floor: a native session with nothing bound anywhere (a fresh
    # row whose first turn carried no selection, an agent with no legacy model)
    # still needs a model. A PROVIDER-bound session deliberately gets no floor —
    # a native alias would be meaningless on a provider leg, and resolving to an
    # arbitrary curated id would silently pick a model the user never chose.
    # The floor is a DEFAULT, not a credential fallback: a run that named no
    # model starts on the owner's most used model (when its provider is still
    # usable), else a usable provider's own default model, rather than a
    # Claude alias the gate may refuse. A model the user chose is never
    # rerouted.
    if not model_to_use and not provider_id:
        from app.core.model_registry import DEFAULT_MODEL

        model_to_use = DEFAULT_MODEL
        _fallback_default = _default_provider_model_without_claude(
            prefer_most_used=_is_interactive_run(overrides, _binding_row),
        )
        if _fallback_default is not None:
            provider_id, model_to_use = _fallback_default
            if provider_pin_id is None:
                provider_pin_id = provider_id
            logger.info(
                "[Provider] No model named; using default model %r (provider %r).",
                model_to_use, provider_id,
            )
            # A provider default must be bound to the session exactly like an
            # explicit ``prov:`` pick: only the bare model id lands in
            # ``launched_model``, so without the binding the next turn
            # (auto-continue, failover, wake, follow-up) would guess the leg
            # from the model name and run without the row's key or base URL.
            if provider_id and session_id and _binding_row is not None:
                try:
                    database.set_session_run_binding(
                        session_id,
                        model=f"{PROVIDER_MODEL_PREFIX}{provider_id}:{model_to_use}",
                    )
                except Exception:  # noqa: BLE001 — this turn still runs on it
                    logger.exception(
                        "[Provider] could not bind default model for session %s",
                        session_id,
                    )

    # Subagent models are not resolved here: the Task tool resolves the target
    # agent's own binding at dispatch time.

    # True only for a provider-bound session whose MAIN model is NOT a Claude
    # model, read off the session's bound provider row
    # (``provider_type != "anthropic"``). Deliberately a provider-SHAPE signal,
    # not a model-id prefix sniff: a native session (no binding) and an
    # anthropic-type provider row both serve real ``claude-*`` ids and
    # stay False. Consumed by the ``claude-api`` skill exclusion below.
    is_non_claude_provider_session = False
    main_provider_row = None
    if provider_id:
        # Reuse the row the rebind resolution above already fetched (validated
        # composite / binding-clear check) rather than hitting the DB twice.
        main_provider_row = _bound_provider_row
        if main_provider_row is None:
            main_provider_row = database.resolve_model_provider(
                provider_id, include_token=False
            )
        # Persisted pins keep their original account id; the run and its usage
        # carry the active account actually selected for this turn.
        provider_id = (main_provider_row or {}).get("id") or provider_id
        is_non_claude_provider_session = (
            (main_provider_row or {}).get("provider_type") != "anthropic"
        )

    # Validate new/sessionless overrides against the picker, but a saved pin
    # is a ceiling, not permission to silently use a wider model default when
    # the model changes or its catalog entry is missing/stale.
    if not is_offered_context_window(context_window, model_to_use, main_provider_row):
        from app.core.model_registry import get_model, resolve_provider_context_window

        native = get_model(model_to_use) if main_provider_row is None else None
        maximum = (resolve_provider_context_window(main_provider_row, model_to_use)
                   if main_provider_row is not None
                   else native.context_window if native is not None else None)
        if context_window is not None and (_binding_row or {}).get("context_window"):
            if maximum is not None and maximum <= context_window:
                # The default is already no larger than the pin (e.g. Haiku 4.5).
                # No override is needed; leave that model's default unchanged.
                context_window = None
        else:
            context_window = None
    _build_phase("model")

    from app.core.owner_services import assert_proactive_allowed
    assistant_proactive = overrides.get("_assistant_proactive")
    if assistant_proactive is not None:
        assert_proactive_allowed(assistant_proactive, session_id)
    if owner_coordinator:
        final_system_prompt = _append_system_block(final_system_prompt,
            "# No-project coordination\n"
            "Use StartSession(project=...) for project work. Code-capable Task subagents must name project=. "
            "The host provisions their project checkout. You may coordinate owner sessions and use app, web "
            "and granted access-card tools, but cannot run a worker shell, a Python kernel, Edit/Write, "
            "or skill/plugin writes. App configuration writes require owner confirmation. "
            "Read, Glob and Grep are read-only inside registered project roots and chat attachments. "
            "The read-only broker resolves the current registered roots on this worker.")
    elif owner_chat:
        final_system_prompt = _append_system_block(final_system_prompt,
            "# No project\n"
            "This chat has no project. Its working directory is the workspace's no-project folder; "
            "files attached to chats are in the workspace's chat-uploads folder. The shell, file "
            "and code tools work across this machine under the chat's permission mode, as in a "
            "project session. For work in a registered project, use StartSession(project=...), or "
            "Task(project=...) for a subagent in its own checkout. Subagents started without "
            "project= run in this folder.")
    from app.core.spending_limits import role_context as assistant_limits_context
    final_system_prompt = _append_system_block(
        final_system_prompt, assistant_limits_context(session_id),
    )
    _build_phase("limits")
    # SDK-shaped tool fields. ``tools`` / ``tools_preset`` feed
    # ``AgentOptions.tools``, which the harness adapter ignores.
    tools_config = config.get("tools")  # Explicit list of tools
    tools_preset = config.get("tools_preset")  # "claude_code" preset

    # ``tool_selection_mode`` decides, not list emptiness. ``access`` carries the
    # SURFACE (``allowed``) and the blocklist (``disallowed``); "Disable all
    # tools" is ``disallowed=["*"]`` on both legs, not an empty allow list.
    # The session's sidepanel mode is a CEILING over whatever the agent allows
    # (see ``app.core.session_modes``): a chat session gets the general web
    # tools plus a ``Read`` fenced to its own uploads directory, and nothing
    # else, whichever agent it happens to be running. The fence on that Read is
    # a path test no allow list can express, so it is enforced where the
    # runtimes actually look — a fluid permission rule, the delegated CLI's
    # working directory and its withheld bare grant — rather than here; the
    # narrowing below is the NAME half only. This
    # sits before every consumer of ``access`` below, so the AI-tools server and
    # the app-config server drop out on their own — both are already filtered
    # through ``tool_permitted(name, access.allowed, access.disallowed)``.
    # (``session_mode`` was resolved with the run binding above, off the same
    # row — the cwd-override spawn has no ``session_row`` but does have a
    # binding row, and both legs must agree on the lane.)
    access = lane_tool_access(config, session_mode, owner_session=owner_coordinator,
                              proactive=assistant_proactive, session_id=session_id)
    from app.core.agent_settings import watch_turn_in_conversation, widen_access

    if agent_conversation or watch_turn_in_conversation(session_id, assistant_proactive, False):
        from app.core.action_tools import CONVERSATION_NAMES as _action_names

        access = widen_access(access, config, agent_conversation=True, proactive=assistant_proactive)
        # PrepareAction and DecideAction, on the same terms (#2261 phase 2).
        access = widen_access(access, config, agent_conversation=True, proactive=assistant_proactive,
                              names=_action_names)
        from app.core.agent_tasks import widen_access as widen_tasks

        access = widen_tasks(access, config, session_mode=session_mode, proactive=assistant_proactive)
    allowed_tools = list(access.allowed or [])
    disallowed_tools = list(access.disallowed or [])

    # Automatic workflow prose is generated by the adapter only AFTER runtime
    # bindings narrow this permission surface. Keep arbitrary profile text intact.

    # Block the CLI's ``claude-api`` skill on every non-Claude provider session
    # (see NON_CLAUDE_DISALLOWED_SKILL). This sits here — on the shared
    # ``disallowed_tools`` list built from the profile — rather than in the
    # worker branch below, so it covers BOTH a non-Claude main session and
    # a non-Claude worker: a worker is an ordinary session with its
    # own provider binding, so it flows through this same build. Claude sessions
    # (native, or an anthropic-type provider row) are untouched.
    if (
        is_non_claude_provider_session
        and NON_CLAUDE_DISALLOWED_SKILL not in disallowed_tools
    ):
        disallowed_tools = [*disallowed_tools, NON_CLAUDE_DISALLOWED_SKILL]

    sdk_tools = None
    if tools_config:
        # Explicit tool list provided
        sdk_tools = tools_config
    elif tools_preset == "claude_code":
        sdk_tools = {"type": "preset", "preset": "claude_code"}

    # Collect MCP tool names that always need to be in allowed_tools
    # (MCP tools must be explicitly allowed regardless of the tools preset)
    mcp_allowed_tools: list = []

    # ``ai_tools`` and ``app_config_tools`` are not independent switches. The
    # picker decides, through the same access lists every other tool goes
    # through; these two flags stay on the model for import compatibility and
    # are ignored here. The ai-tools server is attached whenever at least one AI
    # tool is permitted, and the app-config server whenever its group is
    # permitted AND the caller is an admin (an API-key session never gets it).
    from app.core.tool_catalog import (
        ai_tool_names_for_config,
        ai_tools_config_from_names,
    )

    # Without a fal.ai key only the image tools set to the ChatGPT
    # subscription can run, so only those are offered.
    _fal_available = _ai_tools_available()
    _subscription_only = set() if _fal_available else _subscription_image_tool_names()
    ai_tool_names = [
        name
        for name in ai_tool_names_for_config(None, every=True)
        if (_fal_available or name.split("__")[-1] in _subscription_only
            or (not api_user_id and name.split("__")[-1] in {"generateImage", "generateVideo", "generateAudio", "textTo3D", "searchModels",
                                                             "getGeneration"}))
        and tool_permitted(name, access.allowed, access.disallowed)
    ]
    if ai_tool_names:
        mcp_allowed_tools.extend(ai_tool_names)
        logger.debug(f"AI MCP tools to allow: {ai_tool_names}")

    from app.mcp.app_config_sdk import get_app_config_tool_names
    app_config_names = [
        name
        for name in get_app_config_tool_names()
        if tool_permitted(name, access.allowed, access.disallowed)
    ]
    app_config_enabled = bool(app_config_names) and not api_user_id
    if app_config_enabled:
        mcp_allowed_tools.extend(app_config_names)
        logger.debug("App-config MCP tools added to allowed_tools")

    # Always expose Claude Code builtin bridge tools (ScheduleWakeup, Monitor,
    # CronCreate, NotifyDevices, ToolSearch, etc). These are
    # harness-level tools that the CLI ships natively; the app provides its own
    # implementations bridged to AI Shuffle infrastructure.
    from app.mcp.builtin_tools import get_builtin_tool_names
    # AgentSettings, PrepareAction and DecideAction only where they are
    # registered: the agent's conversation, on a turn the owner sent (#2261);
    # AgentTask only on its code lane.
    from app.core.action_tools import CONVERSATION_NAMES as _action_names
    from app.core.agent_settings import TOOL_NAMES as _agent_settings_names
    from app.core.agent_tasks import TOOL_NAMES as _agent_task_names
    _agent_settings_listed = agent_conversation and assistant_proactive is None
    _conversation_only = {*_agent_settings_names, *_action_names}
    _agent_task_listed = _agent_settings_listed and session_mode == "code"
    mcp_allowed_tools.extend(
        _drop_orphan_task_managers(
            [n for n in get_builtin_tool_names()
             if (_agent_settings_listed or n not in _conversation_only)
             and (shows_pages or n != SHOW_PAGE_NAME)
             and (_agent_task_listed or n not in _agent_task_names)],
            access.allowed, access.disallowed,
        )
    )

    # Workers keep the Task tool (mcp__builtins__Task / fluid's bare Task
    # builtin); nesting is depth-gated in app.core.task_dispatch, so workers may
    # dispatch sub-workers up to settings.task_tool_max_depth.
    if settings.provider_agent_enabled and session_id:
        try:
            from app.core.provider_agent import is_provider_agent_worker
            if is_provider_agent_worker(session_id):
                # A worker must not be able to ask the
                # human anything. Worker tool APPROVALS are redirected to the
                # parent, but ``AskUserQuestion`` is a different interaction
                # kind with its own handler/TTL and is NOT redirected — a
                # worker that asked would simply stall until
                # ``user_question_timeout_seconds`` expired. The tool stays
                # removed for workers at every nesting depth.
                missing = [n for n in WORKER_DISALLOWED_TOOLS if n not in disallowed_tools]
                if missing:
                    disallowed_tools = [*disallowed_tools, *missing]
        except Exception:
            logger.exception("Failed to apply worker tool restrictions")

    # Built-in/managed MCP servers (e.g. the headless browser server) are
    # passed via mcp_servers (loaded through McpService inside
    # _build_mcp_servers_dict). Their tool names must be explicitly allowed —
    # like other MCP tools — or they would be blocked when a tools preset is
    # active (final_allowed_tools = mcp_allowed_tools in that case). We add a
    # server-level wildcard (mcp__<server>) so every tool from each enabled
    # built-in server is permitted, and skip disabled ones so the
    # disabledMcpServers toggle is honoured here too.
    try:
        from app.core.builtin_mcp_servers import get_builtin_servers
        from app.core.mcp_service import get_mcp_service
        # get_disabled_servers() reads the GLOBAL disable list (settings.json ->
        # disabledMcpServers), which is independent of project_dir, so the
        # unscoped service instance is equivalent here. Built-in servers are
        # toggled globally (the project-level toggle routes to this same path).
        _disabled = get_mcp_service().get_disabled_servers()
        for _srv in get_builtin_servers():
            if _srv.name not in _disabled:
                mcp_allowed_tools.append(f"mcp__{_srv.name}")
    except Exception:
        logger.exception("Failed to add built-in MCP server tools to allowed_tools")

    # Computer-use (host desktop control). Only allow-list its tools when the
    # GLOBAL toggle (Settings > Security > Computer use, persisted as a system setting)
    # is on AND the host can actually run it (native / non-Docker with a usable
    # display). Off by default; tools never reach the model otherwise. The
    # legacy per-profile ``computer_use.enabled`` config key is no longer
    # consulted — the toggle is app-wide, not agent configuration.
    computer_use_cfg = config.get("computer_use") or {}
    try:
        from app.api.computer_use import get_computer_use_enabled
        computer_use_enabled = get_computer_use_enabled()
    except Exception:
        computer_use_enabled = False
        logger.exception("Failed to read the computer-use global toggle")
    if session_mode == "chat":
        computer_use_enabled = False
    if computer_use_enabled:
        try:
            from app.mcp.computer_use.scaling import computer_use_available
            _cu_ok, _cu_reason = computer_use_available()
            if _cu_ok:
                from app.mcp.computer_use_sdk import get_computer_use_tool_names
                mcp_allowed_tools.extend(get_computer_use_tool_names())
            else:
                computer_use_enabled = False
                logger.info("computer-use requested but unavailable (%s)", _cu_reason)
        except Exception:
            computer_use_enabled = False
            logger.exception("Failed to evaluate computer-use availability")

    from app.core.session_modes import CHAT_MODE_RESOURCE_TOOLS
    vault_names = [
        name for name in CHAT_MODE_RESOURCE_TOOLS
        if tool_permitted(name, access.allowed, access.disallowed)
    ] if session_id else []
    mcp_allowed_tools.extend(vault_names)

    # Build final allowed_tools list:
    # - When sdk_tools is set (preset), built-in tools are handled by the preset.
    #   Only MCP tool names need to go in allowed_tools.
    # - When sdk_tools is not set (legacy mode), pass all configured tools + MCP names.
    if sdk_tools:
        final_allowed_tools = mcp_allowed_tools
    else:
        final_allowed_tools = list(allowed_tools) + mcp_allowed_tools

    # Belt and braces for chat mode. Everything appended to ``mcp_allowed_tools``
    # above — the builtin bridge tools, the ``mcp__<server>`` wildcards for every
    # enabled built-in server, the computer-use names — is added UNCONDITIONALLY,
    # without consulting ``access``; and a ``tools_preset`` would hand the leg the
    # whole claude_code toolset while bypassing ``allowed_tools`` entirely. So the
    # ceiling is re-applied to the final list rather than trusted to the narrowing
    # above.
    if session_mode == "chat":
        # ``sdk_tools`` goes first: a preset hands the leg its whole built-in
        # toolset without ever consulting ``allowed_tools``. Dropping it also
        # means the preset branch's "MCP names only" list no longer applies, so
        # the list is rebuilt the legacy way (surface + MCP names) before the
        # ceiling filters it — otherwise a preset agent would land in chat mode
        # with no tools at all, web ones included.
        sdk_tools = None
        final_allowed_tools = [
            t
            for t in (list(allowed_tools) + mcp_allowed_tools)
            if tool_permitted(t, access.allowed, access.disallowed)
        ]
        if not final_allowed_tools and DENY_ALL not in disallowed_tools:
            # An empty allow list reads as "unrestricted" on the runtime legs,
            # so say the denial out loud instead.
            disallowed_tools = [*disallowed_tools, DENY_ALL]
    _build_phase("tools")

    # Build AI tool environment (API keys + provider settings) ONCE, then pass to both:
    # 1. MCP server creation (so Node.js tool subprocesses get the keys)
    # 2. AgentOptions env (so the Claude CLI subprocess also gets them)
    full_env = _build_env_with_ai_tools(
        # A work run takes none of the profile's own variables: it has no
        # tool that reads the environment (no shell; Read only in scratch),
        # and a profile variable can load code at process start.
        None if work_turn else config.get("env"),
        _ai_tools_credential_config(ai_tools_config, ai_tool_names),
        api_user_id,
        provider_id,
    )

    if provider_id:
        # Overlay the model-provider env (base URL, bearer token, mitigation
        # flags, small-fast model, optional window/output caps). Raises
        # ProviderConfigError (a ValueError) for a missing/disabled provider or an
        # undecryptable token — the query engines convert it into a user-visible
        # error rather than silently running native Anthropic.
        apply_provider_env(
            full_env,
            provider_id,
            model_to_use,
            session_id=session_id,
            work_run=work_turn,
        )

    if context_window is not None:
        apply_context_window_override(full_env, context_window)

    ai_tool_env = full_env if full_env else None
    _build_phase("env")

    # Build MCP servers dict (pre-compute so we can add app-config server).
    # The ai-tools server rides the PERMITTED set, not ``config.ai_tools``.
    # ``create_ai_tools_server`` still gates on the per-category booleans, so the
    # picker's selection is projected back onto that shape. (The credential ENV
    # above follows the raw config plus this permitted set, so every attached
    # tool can reach its key.)
    ai_tools_server_config = ai_tools_config_from_names(ai_tool_names)
    generation_context = _generation_context(
        ai_tools_server_config, session_row, api_user_id, session_id=session_id,
        unattended=not _is_interactive_run(overrides, session_row),
        continues_approval=_continues_approved_generation(overrides, session_row),
        turn_source=(overrides or {}).get("turn_source"),
        chat_mode=session_mode == "chat",
        native_generation=any(
            tool_permitted(name, access.allowed, access.disallowed)
            for name in ("GenerateNativeImage", "GenerateNativeVideo")
        ),
    )
    mcp_servers_dict = _build_mcp_servers_dict_with_ai_tools(
        project_dir=Path(working_dir) if working_dir else None,
        ai_tools_config=ai_tools_server_config,
        tool_env=ai_tool_env,
        session_id=session_id,
        generation_context=generation_context,
    ) or {}

    if vault_names:
        from app.mcp.vault_sdk import create_vault_server, GUIDANCE, CHAT_GUIDANCE
        mcp_servers_dict["chat-access"] = create_vault_server(session_id)
        guidance = GUIDANCE
        if session_mode == "chat":
            guidance = CHAT_GUIDANCE + guidance
            # Chat must not inherit the repository-development preset.
            if isinstance(final_system_prompt, dict):
                final_system_prompt = final_system_prompt.get("append", "")
        if isinstance(final_system_prompt, dict):
            final_system_prompt = {
                **final_system_prompt,
                "append": f"{final_system_prompt.get('append', '')}\n\n{guidance}",
            }
        else:
            final_system_prompt = f"{final_system_prompt or ''}\n\n{guidance}"

    # Add app-config MCP server for admin sessions whose picker permits it
    if app_config_enabled:
        try:
            from app.core.generation_resolver import context_for_turn
            from app.mcp.app_config_sdk import create_app_config_server
            app_config_srv = create_app_config_server(
                is_admin=True,
                project_id=project.get("id") if project else None,
                project_dir=working_dir,
                generation_preferences_writable=lambda: not context_for_turn(generation_context).unattended,
            )
            if app_config_srv:
                mcp_servers_dict["app-config"] = app_config_srv
                logger.debug("App-config MCP server registered for admin session")
        except Exception:
            logger.exception("Failed to create app-config MCP server")

    # Register Claude Code builtin bridge tools for every session.
    # Session context (session_id, profile_id, project_id) is baked in so
    # ScheduleWakeup can re-fire prompts back at this session. The effective
    # model is baked in too, so a scheduled wake replays THIS turn's model
    # instead of firing on the profile default (which re-primes the prompt
    # cache on the wrong model).
    try:
        from app.core.usage_sources import is_antigravity_row
        from app.mcp.builtin_tools import create_builtin_tools_server
        builtins_srv = create_builtin_tools_server(
            session_id=session_id,
            profile_id=profile.get("id"),
            project_id=project.get("id") if project else None,
            is_admin=not api_user_id,
            owner_session=owner_session,
            agent_settings=assistant_proactive is None,
            agent_task=session_mode == "code",
            model=model_to_use,
            provider_id=provider_id,
            # This server may outlive newer, equivalent MCP instances on reuse.
            # Read its connect options: the adapter updates these only after an
            # acknowledged hot-swap; a provider change still requires reconnect.
            runtime_model_supplier=lambda: (options.model, options.aih_provider_id),
            # The resolved cwd, so the bridged Task tool can discover the same
            # file/plugin agent definitions a native leg gets from fluid — the
            # delegated (CLI) leg has no engine to publish them (ruling CE6).
            cwd=working_dir,
            workflow_guidance=True,  # aih_automatic_workflows below supplies it
            # Antigravity resumes keep the first system prompt even when the
            # tools change, so Monitor/Swarm keep their own park sentence there.
            park_in_prompt=not is_antigravity_row(main_provider_row),
            # A duty's run: only its granted tools and its outcome tool.
            work_run=work_meta if work_turn else None,
            # The Google fence has no Antigravity lane: no Google tools there.
            google_tools=not is_antigravity_row(main_provider_row),
            pages=PageFiles(
                readable=reads_files(session_mode, *page_surface),
                chat_lane=session_mode == "chat",
                owner_coordinator=owner_coordinator,
                # Set further down, and only ever read when a page is shown.
                folders=lambda: getattr(options, "add_dirs", None) or (),
            ) if shows_pages else None,
        )
        if builtins_srv:
            mcp_servers_dict["builtins"] = builtins_srv
            logger.debug("Builtin bridge MCP server registered")
    except Exception:
        logger.exception("Failed to create builtin bridge MCP server")

    # The Task tool rides the builtins server above (mcp__builtins__Task) and,
    # on native legs, fluid's bare-named Task builtin. Workers get it too —
    # nesting is depth-gated in app.core.task_dispatch
    # (settings.task_tool_max_depth) instead of denied at registration.

    # Register the computer-use server (host desktop control) when enabled and
    # the host supports it. computer_use_enabled was already validated against
    # computer_use_available() above, so this just builds the server.
    if computer_use_enabled:
        try:
            from app.mcp.computer_use_sdk import create_computer_use_server
            cu_srv = create_computer_use_server(
                enabled=True,
                target_display=computer_use_cfg.get("target_display"),
                virtual_size=computer_use_virtual_size(computer_use_cfg),
                permission_mode=permission_mode,
                session_id=session_id,
                profile_id=profile.get("id"),
            )
            if cu_srv:
                mcp_servers_dict["computer-use"] = cu_srv
                logger.info("computer-use MCP server registered for session %s", session_id)
            else:
                computer_use_enabled = False
        except Exception:
            computer_use_enabled = False
            logger.exception("Failed to create computer-use MCP server")

    # When computer-use is active, append its operating rules to the system
    # prompt (screenshot ids, error codes, stops, shared desktop). They come
    # from the server itself, so they match this host's platform and tools.
    # Handle both string and preset (dict with "append") prompt shapes.
    if computer_use_enabled and "computer-use" in mcp_servers_dict:
        from app.mcp.computer_use_sdk import system_guidance

        guidance = system_guidance()
        if isinstance(final_system_prompt, dict):
            _existing = final_system_prompt.get("append", "")
            final_system_prompt["append"] = (
                f"{_existing}\n\n{guidance}" if _existing else guidance
            )
        else:
            _base = str(final_system_prompt) if final_system_prompt else ""
            final_system_prompt = f"{_base}\n\n{guidance}" if _base else guidance

    if session_mode == "chat":
        # Do not spawn project/user MCP processes just to hide their tools.
        # A work run keeps only the app's own server: every tool its ceiling
        # can grant beyond the built-ins (the Gmail pair, the session and
        # usage readers) rides it.
        kept = ({"builtins"} if work_turn
                else {"builtins", "chat-access", "app-config"} if owner_coordinator
                else {"builtins", "chat-access"})
        mcp_servers_dict = {name: server for name, server in mcp_servers_dict.items()
                            if name in kept}
    if work_turn:
        # No hooks of any kind (the caller's, a profile plugin's, the app's
        # DB hooks: attach_hooks_to_options skips a work run too) and none of
        # the profile's raw CLI arguments.
        hooks = None
    _build_phase("mcp_servers")

    # Build options with all AgentOptions fields
    options = AgentOptions(
        # Core settings
        model=model_to_use,
        permission_mode=permission_mode,
        max_turns=overrides.get("max_turns") or config.get("max_turns"),

        # Tool configuration. The harness adapter ignores 'tools'. The delegated
        # leg reads 'allowed_tools' as CLI permission grants (its in-proc MCP entries,
        # via harness_adapter._delegated_permission_grants); native legs read
        # the tool_allowlist stamped below instead. 'disallowed_tools' is the
        # blocklist on both legs.
        tools=sdk_tools,
        allowed_tools=final_allowed_tools,
        disallowed_tools=disallowed_tools,

        # System prompt
        system_prompt=final_system_prompt,

        # Streaming behavior - enable partial messages for real-time streaming
        include_partial_messages=config.get("include_partial_messages", True),

        # Settings loading
        setting_sources=[] if session_mode == "chat" else config.get("setting_sources"),

        # MCP servers - pass all registered MCP servers directly to the adapter
        # This ensures tools from MCP servers are available regardless of
        # whether the CLI discovers them from .mcp.json files
        # Note: ai_tool_env is passed so Node.js tool subprocesses get API keys
        mcp_servers=mcp_servers_dict,

        # Environment and arguments - inject AI tool credentials if enabled
        # Pass api_user_id for policy-based credential resolution
        env=full_env,
        extra_args=_build_extra_args(
            {} if work_turn else config.get("extra_args") or {}, hooks, detect_deployment_mode()),

        # User identification
        user=config.get("user"),

        # Token budget (SDK-shaped; the harness adapter ignores it)
        **({"task_budget": config["task_budget"]} if config.get("task_budget") else {}),

        # The harness owns subagent dispatch; SDK-native agent definitions
        # remain disabled on every platform.
        agents=agents_dict,

        # Permission callback - set if callback provided (handles AskUserQuestion in all modes)
        can_use_tool=can_use_tool if can_use_tool else None,

        # Hooks - for interactive tool handling like AskUserQuestion
        hooks=hooks,

        # Stderr callback (SDK-shaped; the harness adapter ignores it)
        stderr=stderr_callback,

        # Plugins - load from enabled_plugins in profile config
        # Each plugin path is resolved relative to workspace_dir if relative
        # Pass setting_sources to avoid duplicating plugins that Claude Code auto-loads
        plugins=[] if session_mode == "chat" else _build_plugins_list(
            config.get("enabled_plugins"),
            config.get("setting_sources")
        ),

        # File checkpointing (SDK-shaped; the harness adapter ignores it)
        enable_file_checkpointing=config.get("enable_file_checkpointing", False),

        # Extended thinking configuration
        # The provider serializer applies version-aware thinking/effort rules.
        **_build_thinking_config(
            config, model_to_use,
            overrides,
            session_effort=_session_effort,
            # A model-bound session owns its effort choice, including an
            # explicit model default (NULL). Do not resurrect a legacy agent's
            # effort after a live reset. Unbound pre-migration sessions retain
            # their old fallback; workers never inherit a saved role default.
            allow_profile_effort=not bool((_binding_row or {}).get("is_worker"))
            and not bool((_binding_row or {}).get("model")),
        ),
    )

    deployment_mode = detect_deployment_mode()
    logger.debug(f"Built options with model={model_to_use}, permission_mode={permission_mode}, can_use_tool={options.can_use_tool is not None}, hooks={hooks is not None}, deployment_mode={deployment_mode}")
    logger.debug(f"Agents passed via SDK: {list(agents_dict.keys()) if agents_dict else 'None'}")
    if deployment_mode == DeploymentMode.LOCAL:
        logger.debug("Windows local mode: agents also written to filesystem for discovery")

    # Apply working directory (already computed above for env details)
    options.cwd = working_dir

    # Forward thinking-display as a raw CLI flag (see _resolve_thinking_display).
    thinking_display = _resolve_thinking_display(config, overrides)
    if thinking_display is not None:
        if options.extra_args is None:
            options.extra_args = {}
        options.extra_args["thinking-display"] = thinking_display

    # Enable any CLI-flag built-in integrations (generic mechanism: a built-in
    # whose McpServerConfig sets ``cli_flag`` is turned on by adding ``--<flag>``
    # to the CLI rather than being spawned as a server). No built-in currently
    # uses this path — the browser built-in is now a spawned STDIO server (added
    # via mcp_servers with a ``mcp__browser`` wildcard above), so this loop
    # no-ops and never sets ``--chrome``. Kept as generic infra for future flags.
    try:
        from app.core.builtin_mcp_servers import get_builtin_servers
        from app.core.mcp_service import get_mcp_service
        _disabled = get_mcp_service().get_disabled_servers()
        for _srv in get_builtin_servers():
            _flag = getattr(_srv, "cli_flag", None)
            if _flag and _srv.name not in _disabled:
                if options.extra_args is None:
                    options.extra_args = {}
                options.extra_args[_flag] = None
    except Exception:
        logger.exception("Failed to apply CLI-flag built-in MCP servers")

    # Additional directories.
    # Notes live in the data dir (e.g. /data/notes in Docker), which is OUTSIDE
    # every possible working directory (workspace / project / worktree all live
    # under the workspace root). The CLI's file tools can only touch the cwd plus
    # add_dirs, so an @-referenced note path like /data/notes/foo.md would be
    # unreachable. Register the notes dir so referenced notes (and their
    # attachments, stored beneath it) resolve from any owner session.
    # Not for an API key's session: the folder is shared (one flat directory of
    # every note, the owner's included) and an add_dir is an auto-approved read
    # root on the delegated leg, so the key's agent could Glob/Read every note
    # the notes API hides from it. A key's own note is still readable through
    # the notes API and the scoped ``@Notes/`` expansion.
    merged_add_dirs: list = list(config.get("add_dirs") or [])
    if session_mode != "chat":
        from app.core.workspace_folders import workspace_directories
        workspace_ids = overrides.get("workspace_project_ids")
        if workspace_ids is None:
            workspace_ids = (_binding_row or {}).get("workspace_project_ids")
        for directory in workspace_directories(workspace_ids, (project or {}).get("id"), api_user_id):
            if directory not in (str(d) for d in merged_add_dirs):
                merged_add_dirs.append(directory)
    try:
        from app.core.note_files import get_notes_dir
        notes_dir = str(get_notes_dir())
        if api_user_id:
            merged_add_dirs = [d for d in merged_add_dirs if str(d) != notes_dir]
        elif notes_dir not in (str(d) for d in merged_add_dirs):
            merged_add_dirs.append(notes_dir)
    except Exception:
        logger.exception("Failed to register notes dir as an accessible directory")
    if working_dir_source == OWNER_CHAT_SOURCE:
        # #641: the owner's no-project chat runs in its own folder, but the
        # files attached to it land in chat-uploads (referenced by absolute
        # path). Add that folder so the delegated CLI reads them without an
        # Ask prompt, as it reads its cwd. The native leg's Ask never asks for
        # a read (fluid's on_write policy), so it needs nothing more.
        uploads_dir = str(ensure_chat_uploads_dir())
        if uploads_dir not in (str(d) for d in merged_add_dirs):
            merged_add_dirs.append(uploads_dir)
    if session_id:
        # Files attached while this session had no checkout (settled, or not
        # made yet) stay in its own staging folder, outside the cwd.
        from app.core.upload_transfer import staged_read_dir
        staged_dir = staged_read_dir(session_id)
        if staged_dir and staged_dir not in (str(d) for d in merged_add_dirs):
            merged_add_dirs.append(staged_dir)
    if session_mode == "chat":
        # Not for the chat lane. ``add_dirs`` widens the set of directories the
        # delegated CLI treats as "the working directory" for its read
        # auto-approval, so every entry here is another folder the read fence
        # would silently stop covering. The lane's whole file surface is its
        # uploads folder — which is already the cwd — and nothing in it can
        # @-reference a note.
        merged_add_dirs = []
    if merged_add_dirs:
        options.add_dirs = merged_add_dirs
    _build_phase("assemble")

    # Resume existing session
    if resume_session_id:
        options.resume = resume_session_id

    # Carry the resolved model-provider binding on the options object. The fluid
    # HarnessAdapter reads it in connect_with_sdk_options and
    # projects it onto SessionOptions.extra["provider_id"], which is how a native
    # (non-delegated) fluid leg gets the provider row's decrypted credentials
    # instead of failing with a missing-credential 401. Always stamped (None for
    # a native Anthropic session) so the attribute's presence is not a signal.
    options.aih_provider_id = provider_id
    # Account switching changes credentials, not which saved Task model map
    # this chat uses. Keep its original binding separate from the runtime row.
    options.aih_provider_pin_id = provider_pin_id if provider_id else None
    options.aih_generation_context = generation_context
    options.aih_automatic_workflows = True
    # A user-selected input window is fixed when the provider loop connects.
    # The harness adapter uses this for native-loop compaction/usage accounting;
    # delegated Claude also receives the authoritative env pins above.
    options.aih_context_window = context_window
    # Per-session fast mode, same ride-along pattern: the harness adapter
    # reads it off the options object and projects it onto SessionOptions.fast,
    # where the delegated lane turns it into the CLI's ``fastMode`` setting and
    # the OpenAI Responses lane into ``service_tier: priority``. None/False both
    # mean standard; stamped unconditionally so presence is not a signal.
    options.aih_fast = fast
    # The tier inside fast mode: ``ultrafast`` sends ``service_tier:
    # ultrafast`` where the model offers it (the adapter checks); ``fast`` and
    # ``standard`` follow ``aih_fast``.
    options.aih_speed = speed
    # CLI credentials are no longer part of the shared tool environment.
    # Keep account/mode rotation visible to the warm pool using only a digest.
    from app.core import claude_auth_mode

    # The sign-in check behind the digest rides along, so the credential gate
    # and the CLI launch of this turn need not ask the CLI again.
    options.aih_claude_auth_fingerprint, options.aih_claude_sign_in = (
        claude_auth_mode.spawn_identity() if not provider_id else (None, None)
    )
    _build_part("auth_fingerprint")
    # The ``ai-tools`` server is built for the key and edit models of its time.
    # Force a fresh pooled session when the configured credential moves
    # absent → set, rotates, or is removed; the fingerprint contains no secret.
    options.aih_ai_tools_credential_fingerprint = (
        _ai_tools_credential_fingerprint(ai_tool_env)
        if ai_tools_server_config and any(ai_tools_server_config.values())
        else None
    )

    # The bound row's SHAPE, carried alongside the id so the fluid
    # HarnessAdapter can decide the leg from the provider row instead of
    # sniffing the model string: a cross-provider pick like
    # "claude-3.5-sonnet on an OpenRouter row" reads as delegated-Claude to the
    # sniff, which is the wrong leg entirely. Both are None for a native
    # session; the adapter falls back to a lookup (then the sniff) when a
    # provider id arrives without them.
    options.aih_provider_type = (main_provider_row or {}).get("provider_type")
    options.aih_provider_auth_mode = (main_provider_row or {}).get("auth_mode")
    # A custom row's wire format ('anthropic' default | 'openai') — decides
    # which native client serves it. None everywhere else.
    options.aih_provider_dialect = (main_provider_row or {}).get("api_dialect")

    # Same trick for the app's own session id. The fluid HarnessAdapter projects
    # it onto SessionOptions.extra["app_session_id"], which is how a native leg
    # knows which `sessions` row to parent a Task worker onto — the fluid engine
    # only ever knows its own `ses_...` handle, and a brand-new session has no
    # fluid id at connect time at all.
    options.aih_session_id = session_id
    options.aih_worker_run = _is_worker_run(session_id)
    _build_part("worker_run")
    options.aih_profile_id = profile.get("id")
    if computer_use_enabled and "computer-use" in mcp_servers_dict:
        from app.core.pc_surface import host_instructions

        options.aih_pc_instructions = host_instructions(
            final_system_prompt, profile_prefix, security_instructions, override_append,
        )
    options.aih_assistant_proactive = assistant_proactive
    options.aih_assistant_scope = assistant_scope
    # Durable turn provenance must also survive SDK option rebuilding.
    options.aih_session_runtime = session_runtime

    # No per-project memory dir is stamped here and the prompt has no
    # "# Project memory" section: nothing writes one (see
    # docs/MEMORY_ARCHITECTURE.md). Durable facts flow through the continual
    # learner (Remember → journal → synthesizer → the # Memory snapshot).
    # memory_sync still resolves its own dir for the DB mirror and the
    # explicit per-project import.

    # Whether THIS machine can reach GitHub through the gh CLI (installed AND
    # signed in). The adapter projects it onto SessionOptions.extra
    # ["github_connected"], where a native/fluid leg turns it into the prompt's
    # "# GitHub" section — without it the model reconstructs PR/CI state from
    # raw git plumbing or asks the user for something gh would just answer.
    # Cached behind a TTL: the underlying check runs `gh auth status`, and a
    # subprocess per turn is not a price the prompt builder should pay. An
    # expired True is used while it refreshes in the background (turn entry
    # starts that refresh): watch turns arrive past the TTL and each waited
    # 0.7-1.4 s here for gh. An expired False waits for the (cheap) probe, so a
    # sign-in outside the app is not frozen out of a new chat's prompt; the
    # pooled adapter keeps its first prompt for the session. The reverse case
    # (signed out of gh outside the app while a stale True is served) is
    # accepted: the 300 s positive TTL already allows it, the in-app sign-out
    # updates the cache at once, and the section grants no permission. Inert
    # on the delegated leg, whose CLI already knows its own environment.
    try:
        from app.core.auth import is_github_authenticated_cached

        options.aih_github_connected = is_github_authenticated_cached(stale_ok=True)
    except Exception:  # noqa: BLE001 — a prompt section is never a blocker
        logger.warning("could not resolve gh connectivity", exc_info=True)
        options.aih_github_connected = False
    _build_part("github")
    # The app turn source (user, unpark, wakeup, ...). The fluid adapter
    # records it on the turn's TurnStarted event; inert elsewhere.
    options.aih_turn_source = overrides.get("turn_source")
    # Whether a person entered this turn in the app (the row's own admission,
    # host-set by the runtime). The Antigravity guard reads it; only True passes
    # (``turns.entry_state``: a reason code says why not, anything else is "no").
    from app.db.turns import entry_state
    options.aih_turn_person_entered = entry_state(overrides.get("turn_person_entered"))
    # An Away mode answer (host-set too): the engine records it as the host's.
    options.aih_turn_answered_automatically = overrides.get("turn_answered_automatically") is True
    # The owner's own words in this turn (host-set; app.core.owner_words), for
    # the memory learner. Anything but a string is none.
    _user_words = overrides.get("turn_user_words")
    options.aih_turn_user_words = _user_words if isinstance(_user_words, str) else ""
    options.aih_turn_user_words_sent = overrides.get("turn_user_words_sent")  # owner_words.words_sent
    options.aih_owner_receipt = {key: overrides.get(key) for key in ("owner_message_at", "owner_input_id")}
    # The scheduler's emergency compaction at the context limit (a pair's
    # last-resort ``/compact``); the fluid adapter hands it to the engine.
    options.aih_emergency_compaction = bool(overrides.get("emergency_compaction"))
    _completion_frames = overrides.get("background_task_completions")
    options.aih_background_task_completions = (
        [dict(frame) for frame in _completion_frames if isinstance(frame, dict)]
        if isinstance(_completion_frames, (list, tuple))
        else []
    )

    # Per-turn TOOL-SURFACE restriction (ruling CE12), set today by Task
    # dispatch when the target is a file/plugin agent whose definition carries a
    # ``tools:`` list. Deliberately NOT ``allowed_tools`` above: that field is a
    # PERMISSION grant list (it holds every MCP tool name so MCP calls do not
    # prompt, and the delegated leg passes its MCP entries as ``--allowed-tools``
    # grants), so reading it as a surface restriction would strip Read/Bash/Edit
    # from every native session. This one means exactly what it says — a
    # non-empty list is the whole tool surface. ``turn_tool_surface`` applies it.

    # The AGENT's own ``allow`` list is a surface too, and the two
    # compose — when both exist the session gets the INTERSECTION. This is what
    # makes "Allow only selected" real on the native leg: fluid filters the
    # request schemas, the ToolSearch catalog and dispatch, so an unselected
    # tool is invisible, unloadable and uncallable, instead of merely being
    # denied by ``can_use_tool`` after the model has already seen and called it.

    # The session's sidepanel lane, carried to the adapter. The tool LISTS
    # cannot express the chat lane's read fence — it is a path test — so the
    # adapter needs the lane itself to build the fluid permission rule and to
    # decide what the delegated CLI may be handed as a bare grant. Always
    # stamped (not just for chat) so a pooled client comparing old/new options
    # sees a lane CHANGE rather than an absent field on one side.
    options.aih_session_mode = session_mode
    # An explicit no-project folder may sit inside an unrelated checkout.
    # Keep that session scope instead of inferring it from Git's ancestor search.
    options.aih_no_project_cwd = working_dir_source in (OWNER_CHAT_SOURCE, "chat uploads", "work scratch")
    options.aih_owner_coordinator = owner_coordinator
    options.aih_working_record = working_record_context
    options.aih_agent_conversation = agent_conversation

    options.aih_tool_allowlist, options.disallowed_tools = turn_tool_surface(
        access.allowed, options.disallowed_tools, overrides
    )
    _build_phase("stamps")

    # DB agents in the caller's context use the exact same provider-scoped
    # roster as Task's schema and runtime admission. File/plugin definitions are
    # added separately by Fluid and run on the caller's provider.
    try:
        from app.core.agent_provider_models import available_subagents

        options.aih_declared_agents = [
            {
                "name": target.name,
                "description": target.description,
            }
            for target in available_subagents(profile.get("id"), options.aih_provider_pin_id)
        ] or None
    except Exception:  # noqa: BLE001 — context declaration is best-effort
        logger.warning("could not resolve declared agents for context", exc_info=True)
        options.aih_declared_agents = None
    _build_phase("agents")

    return options, agents_dict
