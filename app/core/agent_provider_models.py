"""Provider-scoped model assignments and model-facing subagent discovery.

``config.provider_models`` is the ONE model binding an agent still carries: the
default model it runs on when another agent dispatches it as a Task subagent.
Task may choose another model from that provider's curated list. Top-level
chat sessions do not read an agent's model — they carry their own, picked at
creation — so the legacy ``config.provider`` / ``config.model`` pair survives
here only as a fallback for agents configured before that change.

The current caller provider chooses the map **entry**. That entry may name any
leg — a native Claude alias or a ``prov:<providerId>:<modelId>`` composite —
and a mismatch pins the worker onto the named provider. A model-authored Task
call never chooses or changes providers.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

logger = logging.getLogger(__name__)

# ``model_providers.id`` values are ordinary row ids. This deliberately noisy
# sentinel cannot be mistaken for one of those rows and gives the native Claude
# leg a stable JSON/UI key.
NATIVE_PROVIDER_KEY = "__native__"

# The voice agent is not a provider: a voice call is funded by an OpenAI
# Realtime row, but the WORKERS it dispatches can run on any leg. This key in
# ``config.provider_models`` holds the agent's voice-mode assignment — a bare
# native model id (Claude) or a ``prov:<providerId>:<modelId>`` composite — and
# is what makes an agent dispatchable from a voice call at all. Same sentinel
# discipline as the native key: it can never collide with a provider row id.
VOICE_PROVIDER_KEY = "__voice__"


def provider_key(provider_id: str | None) -> str:
    """Return the config-map key for a provider binding."""
    return str(provider_id).strip() if provider_id else NATIVE_PROVIDER_KEY


def _load_provider_row(provider_id: str) -> Any:
    """Return a ``model_providers`` row, or ``None`` on lookup failure."""
    from app.db import database

    try:
        return database.resolve_model_provider(provider_id, include_token=False)
    except TypeError:
        # Test doubles and older database adapters may not accept the
        # include_token keyword.
        try:
            return database.resolve_model_provider(provider_id)
        except Exception:
            logger.debug("Could not load subagent provider", exc_info=True)
            return None
    except Exception:
        logger.debug("Could not load subagent provider", exc_info=True)
        return None


def _validated_provider_model(
    provider_id: str, model: str, provider: Any
) -> bool:
    """True when ``model`` is a curated, enabled assignment on ``provider``."""
    if not provider or not provider.get("enabled"):
        return False
    from app.core.provider_agent import validate_provider_model

    try:
        validation = validate_provider_model(
            provider_id,
            model,
            provider_row=provider,
            require_servable=False,
        )
    except Exception:
        logger.debug(
            "Could not validate subagent model %s on provider %s",
            model,
            provider_id,
            exc_info=True,
        )
        return False
    return bool(getattr(validation, "ok", False))


def normalized_provider_models(config: Mapping[str, Any]) -> dict[str, str]:
    """Return valid stored assignments plus the legacy top-level binding.

    The legacy fallback is intentionally provider-local. An old native-Claude
    agent becomes available on native Claude, and an old provider-bound agent
    becomes available on that provider. Neither is inferred onto other
    providers. Newer agents have no top-level model at all, so for them the
    stored map is the whole answer.
    """
    result: dict[str, str] = {}
    raw = config.get("provider_models")
    if isinstance(raw, Mapping):
        for key, value in raw.items():
            if not isinstance(key, str) or not isinstance(value, str):
                continue
            clean_key = key.strip()
            clean_value = value.strip()
            if clean_key and clean_value:
                result[clean_key] = clean_value

    legacy_model = config.get("model")
    if isinstance(legacy_model, str) and legacy_model.strip():
        result.setdefault(
            provider_key(config.get("provider")), legacy_model.strip()
        )
    return result


def model_for_provider(
    config: Mapping[str, Any], provider_id: str | None
) -> str | None:
    """Resolve an agent's saved assignment on the caller's original binding.

    Runtime row reads follow the active slot, but map keys stay pinned: switching
    credentials must not choose a different subagent model saved under a sibling.
    """
    return normalized_provider_models(config).get(provider_key(provider_id))


@dataclass(frozen=True)
class SubagentTarget:
    """One provider-compatible Task target exposed to a model."""

    id: str
    name: str
    description: str
    model: str
    # True when the target's declared tool surface cannot write files, i.e. it
    # is a read-only research agent. ``task_dispatch`` dispatches these in
    # the background whatever the call asks for, so the contract must not offer
    # ``mode`` as if it were a live choice.
    background_default: bool = False
    # A target normally runs on the CALLER's provider. ``provider_pinned`` says
    # ``provider_id`` (``None`` = native Claude) is the leg the worker must run
    # on instead — voice assignments always pin, and a chat Task assignment pins
    # when its stored value names a different provider than the caller.
    provider_id: str | None = None
    provider_pinned: bool = False
    # Where ``model`` came from (#1827): ``pin`` (the agent's own assignment
    # for this caller provider), ``default`` (the owner's subagent default) or
    # ``unset`` (neither: ``model`` is empty and dispatch refuses unless the
    # call names an allowed model). File/plugin targets keep ``pin``.
    model_source: str = "pin"

    def as_dict(self) -> dict[str, str]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "model": self.model,
        }


def _clean_description(value: Any, *, limit: int = 240) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    # Cut at a word boundary — a mid-word chop ("how do A…") reads as prompt
    # corruption to the model. Fall back to a hard cut only for a single
    # pathological token.
    cut = text.rfind(" ", 0, limit)
    if cut < limit // 2:
        cut = limit - 1
    return text[:cut].rstrip() + "…"


def caller_subagents_refusal(caller_profile_id: str | None) -> tuple[str, str] | None:
    """The reason and message for a disallowed or unreadable caller policy.

    A caller identity whose profile cannot be read fails closed. A stale tool
    surface or an explicit voice roster must never bypass the stored policy.
    No identity retains the legacy/default policy, not an unreadable profile.
    """
    if not caller_profile_id:
        return None
    from app.core.tool_access import subagents_disabled
    from app.db import database

    try:
        caller = database.get_profile(caller_profile_id)
    except Exception:
        logger.debug("Could not load caller profile for roster mode", exc_info=True)
        caller = None
    if not caller:
        return (
            "caller_profile_unavailable",
            "The calling agent profile is unavailable; its subagent policy could not be read. "
            "Nothing was dispatched; restore the profile or retry when it is readable.",
        )
    if subagents_disabled(caller.get("config")):
        return (
            "subagents_disabled",
            "This agent is set to call no subagents (Subagents: None). "
            "Nothing was dispatched; do the work yourself.",
        )
    return None


def caller_subagents_disabled(caller_profile_id: str | None) -> bool:
    """Whether subagents are disallowed or the caller policy is unreadable."""
    return caller_subagents_refusal(caller_profile_id) is not None


def available_subagents(
    caller_profile_id: str | None, provider_id: str | None
) -> tuple[SubagentTarget, ...]:
    """Return the exact Task roster for a caller and its current provider.

    Every agent in the caller's optional invoke allowlist is listed. Its model
    is its own valid assignment **for** the current provider when it has one
    (``model_source="pin"``), else the owner's subagent default
    (``"default"``), else nothing (``"unset"``: dispatch refuses and asks the
    owner, never falling back to the session's model). An assignment or the
    default may name another leg; those targets come back pinned so dispatch
    runs the worker there. An agent whose own assignment names a provider that
    is missing, disabled or no longer lists the model is skipped, as before.
    The same function feeds Task's schema and its runtime admission check.
    """
    if not caller_profile_id:
        return ()

    from app.core.builtin_subagents import is_read_only_tool_surface
    from app.db import database

    try:
        caller = database.get_profile(caller_profile_id)
    except Exception:
        logger.debug("Could not load caller profile for subagent discovery", exc_info=True)
        return ()
    if not caller:
        return ()
    caller_config = caller.get("config") or {}
    raw_allowlist = caller_config.get("enabled_agents")
    # Current profiles persist the choice explicitly: ``all`` exposes every
    # provider-compatible target, ``custom`` exposes exactly the selected IDs
    # (including an empty set) and ``none`` exposes nothing (the delegation
    # tools are off the surface too, see ``tool_access.resolve_tool_access``).
    # Older profiles had no mode; preserve their historical empty-means-all
    # behavior.
    invoke_mode = caller_config.get("agent_invoke_mode")
    if invoke_mode == "none":
        return ()
    if invoke_mode == "custom":
        allowlist = {
            str(value)
            for value in (raw_allowlist or [])
            if isinstance(value, str)
        }
    elif invoke_mode == "all":
        allowlist = None
    else:
        allowlist = (
            {str(value) for value in raw_allowlist if isinstance(value, str)}
            if isinstance(raw_allowlist, list) and raw_allowlist
            else None
        )

    # Fail closed when the CALLER's provider is missing or disabled — the parent
    # could not be running on it. A *target* assignment that names a bad
    # provider is skipped per-agent below, not treated as an empty roster.
    provider_cache: dict[str, Any] = {}
    if provider_id:
        caller_provider = _load_provider_row(provider_id)
        if not caller_provider or not caller_provider.get("enabled"):
            return ()
        provider_cache[provider_id] = caller_provider
    targets = []
    try:
        rows = database.get_all_profiles() or []
    except Exception:
        logger.debug("Could not list profiles for subagent discovery", exc_info=True)
        return ()
    caller_key = provider_id or None
    map_key = provider_key(provider_id)

    def _valid_on_leg(leg: str | None, model: str) -> bool:
        if not leg:
            return True
        if leg not in provider_cache:
            provider_cache[leg] = _load_provider_row(leg)
        return _validated_provider_model(leg, model, provider_cache[leg])

    # The owner's subagent default, decoded once for this caller's key the way
    # an assignment is: a composite pins its provider, a Claude alias the
    # native leg. A default that can no longer run reads as no default.
    from app.core import subagent_default

    default_binding = decode_subagent_binding(map_key, subagent_default.read().model)
    if default_binding is not None and not _valid_on_leg(*default_binding):
        default_binding = None

    for row in rows:
        target_id = str(row.get("id") or "").strip()
        if not target_id or target_id == caller_profile_id:
            continue
        if allowlist is not None and target_id not in allowlist:
            continue

        config = row.get("config") or {}
        source = "pin"
        binding = decode_subagent_binding(
            map_key, model_for_provider(config, provider_id)
        )
        if binding is not None:
            if not _valid_on_leg(*binding):
                continue
        elif default_binding is not None:
            binding, source = default_binding, "default"
        else:
            binding, source = (caller_key, ""), "unset"
        target_provider_id, model = binding

        pinned = target_provider_id != caller_key
        targets.append(
            SubagentTarget(
                id=target_id,
                name=str(row.get("name") or target_id).strip() or target_id,
                description=_clean_description(row.get("description")),
                model=model,
                # ``allowed_tools`` is the same field db.subagents surfaces as
                # ``tools`` and task_dispatch classifies on — one source, so
                # schema and runtime cannot disagree about a target's mode.
                background_default=is_read_only_tool_surface(
                    config.get("allowed_tools")
                ),
                provider_id=target_provider_id if pinned else None,
                provider_pinned=pinned,
                model_source=source,
            )
        )

    return tuple(sorted(targets, key=lambda target: (target.name.casefold(), target.id)))


def decode_subagent_binding(
    key: str, value: Any
) -> tuple[str | None, str] | None:
    """``(provider_id, model_id)`` for a stored Task assignment, else ``None``.

    A ``prov:<providerId>:<modelId>`` composite names that provider row. A bare
    Claude alias is the native leg, even when stored under a caller-provider
    key (the Agents tab lets every row pick any model). A bare non-Claude id
    under a provider key is the pre-unscoped legacy shape: that model on that
    provider. Empty or malformed reads as "not assigned".
    """
    if not isinstance(value, str) or not value.strip():
        return None
    if not isinstance(key, str) or not key.strip():
        return None
    from app.core.query_options import decode_provider_model, is_native_claude_model

    text = value.strip()
    decoded = decode_provider_model(text)
    if decoded is not None:
        return decoded
    if text.startswith("prov:"):
        return None  # a composite with a missing half — not a native id
    clean_key = key.strip()
    if (
        clean_key in (NATIVE_PROVIDER_KEY, VOICE_PROVIDER_KEY)
        or is_native_claude_model(text)
    ):
        return None, text
    return clean_key, text


def decode_voice_binding(value: Any) -> tuple[str | None, str] | None:
    """``(provider_id, model_id)`` for a stored voice assignment, else ``None``.

    Voice values use the same codec as Task assignments on ``__voice__``: a bare
    model id is the native Claude leg; a composite names a provider row.
    """
    return decode_subagent_binding(VOICE_PROVIDER_KEY, value)


def available_voice_subagents(
    exclude_profile_id: str | None = None,
) -> tuple[SubagentTarget, ...]:
    """The roster a VOICE call may dispatch: agents with a voice assignment.

    Voice mode has no caller provider to scope by — the call is funded by an
    OpenAI Realtime row that says nothing about where a worker should run — so
    eligibility is the agent's own ``__voice__`` entry, decoded into the leg it
    pins. A provider-bound assignment is dropped (never offered) when its row is
    missing or disabled, or the model fails the provider's validation, so a name
    the voice model reads back is always one dispatch accepts.
    """
    from app.db import database

    try:
        rows = database.get_all_profiles() or []
    except Exception:
        logger.debug("Could not list profiles for voice subagent discovery", exc_info=True)
        return ()

    from app.core.builtin_subagents import is_read_only_tool_surface

    provider_cache: dict[str, Any] = {}
    targets: list[SubagentTarget] = []
    for row in rows:
        target_id = str(row.get("id") or "").strip()
        if not target_id or target_id == exclude_profile_id:
            continue
        config = row.get("config") or {}
        binding = decode_voice_binding(
            normalized_provider_models(config).get(VOICE_PROVIDER_KEY)
        )
        if binding is None:
            continue
        provider_id, model = binding

        if provider_id:
            if provider_id not in provider_cache:
                provider_cache[provider_id] = _load_provider_row(provider_id)
            if not _validated_provider_model(
                provider_id, model, provider_cache[provider_id]
            ):
                continue

        targets.append(
            SubagentTarget(
                id=target_id,
                name=str(row.get("name") or target_id).strip() or target_id,
                description=_clean_description(row.get("description")),
                model=model,
                background_default=is_read_only_tool_surface(config.get("allowed_tools")),
                provider_id=provider_id,
                provider_pinned=True,
            )
        )

    return tuple(sorted(targets, key=lambda target: (target.name.casefold(), target.id)))


def resolve_subagent(
    ref: str, targets: Sequence[SubagentTarget]
) -> tuple[SubagentTarget | None, str | None]:
    """Resolve an ID or unambiguous name inside an already-admitted roster."""
    value = (ref or "").strip()
    if not value:
        return None, "Task requires a target subagent ID."
    for target in targets:
        if target.id == value:
            return target, None
    matches = [target for target in targets if target.name.casefold() == value.casefold()]
    if len(matches) == 1:
        return matches[0], None
    if len(matches) > 1:
        ids = ", ".join(sorted(target.id for target in matches))
        return None, f"Subagent name '{value}' is ambiguous; use an ID: {ids}."
    available = ", ".join(target.id for target in targets) or "none"
    return None, (
        f"Subagent '{value}' is not available on the current provider. "
        f"Available subagent IDs: {available}."
    )


def host_worker_limits_text() -> str:
    """The configured worker limits, stated with their actual values.

    SWARM_ROUTING says only that the host has limits, which left models
    guessing the numbers (and reading the depth default as a five-agent Swarm
    cap). The text frames them as safety ceilings, never a recommended worker
    count. The values come from settings, not runtime state, so
    the Task description stays byte-identical across turns until the
    configuration changes. Each read mirrors how task_dispatch interprets the
    setting: 0 falls back to the default for depth and the root budget, and
    disables the per-parent and per-provider limits.
    """
    try:
        from app.core.config import settings

        max_depth = int(getattr(settings, "task_tool_max_depth", 5) or 5)
        max_workers = int(getattr(settings, "task_tool_max_workers", 64) or 64)
        per_parent = int(getattr(settings, "subagent_max_concurrent_per_session", 0) or 0)
        per_provider = int(getattr(settings, "task_worker_max_per_provider", 0) or 0)
    except Exception:  # noqa: BLE001 — a missing setting must not break the contract
        logger.debug("Could not read worker limits for the Task contract", exc_info=True)
        return ""

    parts = [
        f"at most {max_workers} live workers per root session tree, nested "
        "workers included",
        (
            f"at most {per_parent} concurrent workers per parent session"
            if per_parent > 0
            else "no separate per-parent concurrency limit"
        ),
        f"agent-invokes-agent nesting at most {max_depth} levels deep",
    ]
    if per_provider > 0:
        parts.append(f"at most {per_provider} concurrent workers per provider")
    # Stated as ceilings so a model reading "64" does not plan 64 workers;
    # the sizing guidance in SWARM_ROUTING, just before this, sets the count.
    return (
        "Host safety ceilings (from configuration): " + "; ".join(parts) + ". "
        "They protect the host and are not targets or a recommended worker "
        "count; they cap concurrency and delegation depth, not how many tasks "
        "a Swarm may declare."
    )


# Where the owner changes what Task can dispatch. Named in the contract and in
# every model refusal so neither the model nor the user has to guess.
TASK_MODEL_SETTINGS_HINT = (
    "The owner sets the subagent default on the Agents page, and can pin one "
    "agent to its own model there."
)


def leg_model_id(leg: str | None, value: str) -> str | None:
    """The model id ``value`` names on ``leg``, or None when it is another leg's.

    ``leg`` None is native Claude (registry aliases, legacy Claude ids
    normalized onto them); a provider leg takes its composite or a bare id.
    """
    from app.core.query_options import decode_provider_model, is_native_claude_model

    text = (value or "").strip()
    if not text:
        return None
    decoded = decode_provider_model(text)
    if decoded is not None:
        return decoded[1] if leg and decoded[0] == leg else None
    if text.startswith("prov:"):
        return None
    if not leg:
        if not is_native_claude_model(text):
            return None
        from app.core.model_registry import native_choice

        return native_choice(text)
    return None if is_native_claude_model(text) else text


def task_model_choices(provider_id: str | None) -> tuple[str, tuple[str, ...]]:
    """``(leg label, model ids)`` a Task ``model`` may name on one leg.

    ``None`` is native Claude (the registry's aliases). A provider row offers
    its curated list, and nothing when it is missing or disabled.
    """
    if not provider_id:
        from app.core.model_registry import model_values

        return "Claude", tuple(model_values())
    from app.core.provider_agent import curated_model_ids

    row = _load_provider_row(provider_id)
    label = str((row or {}).get("name") or provider_id)
    if not row or not row.get("enabled"):
        return label, ()
    return label, tuple(curated_model_ids(row))


def task_model_unavailable_error(
    requested: str, target_name: str, provider_id: str | None, reason: str = "",
) -> str:
    """A Task refusal for a model the target's leg does not offer.

    Lists what the target CAN take, names any other enabled provider whose
    list holds the requested model (written as that provider's
    ``prov:`` id, which the user may ask for), and says where the owner
    changes either.
    """
    value = (requested or "").strip()
    label, ids = task_model_choices(provider_id)
    parts = [reason.strip()] if reason.strip() else []
    parts.append(
        f"Model '{value}' is not available for subagent '{target_name}', "
        f"which runs on {label}. "
        + (f"Choose one of: {', '.join(ids)}" if ids else "That provider offers no models")
        + ", or omit model to use the agent's default."
    )
    from app.core.query_options import decode_provider_model

    decoded = decode_provider_model(value)
    bare = decoded[1] if decoded else value
    elsewhere: list[str] = []
    try:
        from app.db import database
        from app.core.provider_agent import curated_model_ids

        for row in database.get_enabled_model_providers() or []:
            if row.get("id") == provider_id:
                continue
            if bare in curated_model_ids(row):
                elsewhere.append(str(row.get("name") or row.get("id")))
    except Exception:  # noqa: BLE001 — the hint is advisory
        logger.debug("Could not list providers for a Task model hint", exc_info=True)
    if elsewhere:
        parts.append(
            f"'{bare}' is configured on {', '.join(sorted(elsewhere))}. If the "
            "user asked for it, pass it as prov:<providerId>:<modelId>; a model "
            "on another provider moves this one dispatch there."
        )
    parts.append(TASK_MODEL_SETTINGS_HINT)
    return " ".join(parts)


@dataclass(frozen=True)
class TaskContract:
    description: str
    input_schema: dict[str, Any]
    targets: tuple[SubagentTarget, ...]


def _worker_traits(row: Mapping[str, Any]) -> str:
    caps = row.get("capabilities") or {}
    traits = [str(caps.get("os") or row.get("platform") or "unknown OS")]
    traits.append("display" if caps.get("has_display") else "no display")
    if caps.get("computer_use"):
        traits.append("computer use")
    if caps.get("has_chrome"):
        traits.append("Chrome")
    if caps.get("claude_cli_signed_in"):
        traits.append("Claude CLI signed in")
    if not caps.get("remote_task"):
        traits.append("older release that cannot run remote subagents")
    return ", ".join(traits)


def task_worker_property() -> dict[str, Any] | None:
    """The optional ``worker`` property of Task and Swarm items, or None.

    Offered only when the account has at least one other active worker. Each
    worker is listed once with the traits that matter for routing. Online state
    is deliberately left out, as in the environment block's worker line: it
    flips far more often than the worker set, and every flip would rewrite the
    cached tool prefix. An offline pick is refused by name at dispatch.
    """
    from app.network import runners

    peers = runners.other_workers()
    if not peers:
        return None
    peers = sorted(peers, key=lambda row: (str(row.get("device_name") or "").casefold(), row["device_id"]))
    names = [str(row.get("device_name") or row["device_id"]) for row in peers]
    listed = "; ".join(
        (f"{name} [{row['device_id']}]" if names.count(name) > 1 else name)
        + f" ({_worker_traits(row)})"
        for name, row in zip(names, peers)
    )
    return {
        "type": "string",
        "minLength": 1,
        "maxLength": 200,
        "description": (
            "Optional: another of the owner's workers to run this subagent "
            f"on, by exact name or device id. Other workers: {listed}. Name "
            "this worker to run here; omitted, it runs here unless the owner "
            "set a default worker for the assistant. An unknown or offline "
            "worker is refused, never replaced by this one. There it always "
            "runs in the background, in its own checkout of this project "
            "(committed work only; the project must be checked out there), with "
            "that worker's own logins and no Vault grants. The owner "
            "answers its approval prompts in the parent conversation; its "
            "questions and Vault requests are held back and listed in "
            "its report. Its report comes back to you automatically when it "
            "finishes; SendMessage reaches it there. Agents defined "
            "in files or plugins run only here."
        ),
    }


def build_task_contract(
    caller_profile_id: str | None,
    provider_id: str | None,
    additional_targets: Sequence[SubagentTarget] = (),
    *, workflow_guidance: bool = False,
    session_id: str | None = None,
    cwd: str | None = None,
) -> TaskContract:
    """Build Task's contract; omit shared rules only when the host supplies them.

    Standalone callers retain the full rules. App native and CLI sessions set
    workflow_guidance when parent_subagent_guidance is compiled into the prompt.
    ``session_id`` (and its ``cwd``) adds the saved owner model routing the
    host accepts for that chat's starts (``model_override.routing_block``).
    """
    from fluid.tools.fragments import SUBAGENT_WORKTREE_GUIDANCE, SWARM_ROUTING

    targets = list(available_subagents(caller_profile_id, provider_id))
    if caller_subagents_disabled(caller_profile_id):
        # "None" means no subagent at all: file/plugin agents are not offered
        # either (the tool itself is off this caller's surface as well).
        additional_targets = ()

    # File/plugin agents borrow the caller's provider and selected model. They
    # are valid Task targets too, but a stored DB agent wins every ID/name
    # collision even when that DB agent is unavailable on this provider. Match
    # dispatch_task_tool's host-first resolution so schema and runtime cannot
    # disagree about a file target.
    reserved_ids = {target.id for target in targets}
    reserved_names = {target.name.casefold() for target in targets}
    try:
        from app.db import database

        for row in database.get_all_profiles() or []:
            target_id = str(row.get("id") or "").strip()
            target_name = str(row.get("name") or target_id).strip()
            if target_id:
                reserved_ids.add(target_id)
            if target_name:
                reserved_names.add(target_name.casefold())
    except Exception:
        logger.debug("Could not reserve DB agent names for Task contract", exc_info=True)

    # File/plugin agents have no row to pin a model on: they run on the
    # owner's subagent default when it runs on this caller's leg (they never
    # switch legs), else on this session's model as before.
    from app.core import subagent_default as _subagent_default

    default_model = _subagent_default.effective().model
    file_default = leg_model_id(provider_id or None, default_model or "")
    for target in sorted(additional_targets, key=lambda item: (item.name.casefold(), item.id)):
        if not target.id or target.id in reserved_ids:
            continue
        if target.name.casefold() in reserved_names:
            continue
        if file_default:
            target = replace(target, model=file_default, model_source="default")
        targets.append(target)
        reserved_ids.add(target.id)
        reserved_names.add(target.name.casefold())

    resolved_targets = tuple(targets)
    # Task's ``model`` takes any model this install can run, but dispatch uses
    # one other than the target's own only when the user asked for it (#1830).
    # Listing every provider's models would bloat the schema, so the roster
    # lines (each target's model) and the default stand as examples.
    leg_labels: dict[str | None, str] = {}
    for target in resolved_targets:
        leg = (target.provider_id if target.provider_pinned else provider_id) or None
        if leg not in leg_labels:
            leg_labels[leg] = task_model_choices(leg)[0]

    if resolved_targets:
        # IDs and models only — each agent's description already rides the
        # system prompt's "# Available agent types" index (built from the same
        # roster), and repeating it here doubled the tokens for every session.
        def _line(target: SubagentTarget) -> str:
            leg = (target.provider_id if target.provider_pinned else provider_id) or None
            where = f"runs on {leg_labels[leg]}"
            if target.model_source == "unset":
                return (
                    f"- {target.id} (no model: not pinned and the owner has not "
                    "chosen a subagent default; a call without an allowed "
                    f"model is refused) — {target.name}"
                )
            if target.model_source == "default":
                return (
                    f"- {target.id} (model: {target.model}, the subagent "
                    f"default; {where}) — {target.name}"
                )
            return f"- {target.id} (model: {target.model}; {where}) — {target.name}"

        roster = "\n".join(_line(target) for target in resolved_targets)
        # Saved owner routing sits beside the default it overrides per job.
        from app.core.model_override import routing_block

        routing = routing_block(session_id, cwd) if session_id else ""
        availability = (
            "Available subagents on this provider (descriptions are under "
            "'# Available agent types' in the system prompt):\n"
            f"{roster}\n"
            + (
                f"The owner's subagent default: {default_model}.\n"
                if default_model else ""
            )
            + (f"{routing}\n" if routing else "")
            + "Use only these agent IDs; do not invent an agent, model or provider. "
            + TASK_MODEL_SETTINGS_HINT
        )
    else:
        availability = (
            "No subagents are configured and runnable on this provider. "
            "Do not call Task until the configuration changes. "
            + TASK_MODEL_SETTINGS_HINT
        )

    # Every dispatch defaults to background; a background-default (read-only)
    # target is dispatched in the background whatever the call says
    # (task_dispatch._effective_task_mode). When EVERY reachable
    # target is one, ``mode`` is not a choice at all, so it is dropped from the
    # schema — models defeat the default simply because the key is there to
    # pass. On a mixed roster the key has to stay
    # for the write-capable targets; the description then names the agents that
    # ignore it, so an ignored value is documented rather than surprising.
    background_only_ids = [
        target.id for target in resolved_targets if target.background_default
    ]
    offer_mode = not resolved_targets or len(background_only_ids) < len(
        resolved_targets
    )

    if offer_mode:
        mode_text = (
            "Dispatches run in the background unless mode='sync' (which waits "
            "for the report): the result is a worker session ID and "
            "completion is push-based, so do not busy-poll."
        )
        if background_only_ids:
            mode_text += (
                " These targets always run in the background and ignore mode "
                "entirely: " + ", ".join(background_only_ids) + "."
            )
    else:
        mode_text = (
            "Every target on this roster is a read-only research agent, so "
            "every dispatch runs in the background and there is no mode "
            "parameter. The worker's completion is announced to you; do not "
            "busy-poll."
        )

    # Documented once, here, because delegating sessions otherwise burn turns
    # rediscovering it by KeyError.
    sync_shape = (
        "Sync JSON: report_head (bounded prefix), report_chars (full length), "
        "report_path (full file). NO 'report' key unless writing failed (then it "
        "has the full text and a note). Only if report_head "
        "is insufficient, read report_path via Read(offset=..., limit=...) in ONE cell; never "
        "print the whole file. Background returns worker_session_id/task_id, "
        "no report; completion arrives later."
    )

    limits = host_worker_limits_text()
    description = (
        "Delegate independent or context-heavy work, not quick lookups. The "
        "subagent has its own session, prompt, memory and tools, not your conversation. "
        + ("Follow the system prompt's delegation and checkout rules."
           if workflow_guidance else SWARM_ROUTING)
        + (f" {limits}" if limits else "")
        + ("" if workflow_guidance else f"\n\n{SUBAGENT_WORKTREE_GUIDANCE}")
        + f"\n\n{mode_text}\n\n{sync_shape}\n\n" + availability
    )

    agent_property: dict[str, Any] = {
        "type": "string",
        "description": "Target subagent ID from the provider-scoped roster above.",
    }
    # A session's published schema can outlive this roster (including a
    # createSubagent call in the same model turn). Do not freeze IDs in a
    # client-side enum: dispatch_task_tool re-reads the roster and enforces the
    # caller's current allowlist/provider eligibility on every invocation.

    properties: dict[str, Any] = {
        "agent": agent_property,
        "prompt": {
            "type": "string",
            "description": (
                "Self-contained assignment: objective, relevant paths/data, "
                "constraints, verification, and expected report. The subagent "
                "does not see the parent conversation."
            ),
        },
    }
    from fluid.tools.builtins.session_orchestration import MODEL_OVERRIDE_RULE, EFFORT_PROPERTY

    properties["project"] = {
        "type": "string", "minLength": 1, "maxLength": 500,
        "description": (
            "Registered project name/id/path; the subagent gets its own checkout of it. "
            "Omit to work where you are."
        ),
    }
    properties["branch"] = {
        "type": "string", "description": "Target-only project's source branch (default: worker's default).",
    }
    properties["base_commit"] = {
        "type": "string",
        "pattern": "^(?:[0-9a-f]{40}|[0-9a-f]{64})$",
        "description": (
            "Optional full commit SHA for a local review checkout. Fetch the PR head "
            "first; it must already exist in the caller's repository. Omitted: caller's "
            "committed HEAD. Never inferred from the brief. Not supported with worker."
        ),
    }
    properties["effort"] = dict(EFFORT_PROPERTY)
    properties["model"] = {
        "type": "string",
        "minLength": 1,
        "maxLength": 300,
        "description": (
            "Optional: the model this subagent runs on, for this task only. "
            "Omitted, the agent runs on its own pinned model, else on the "
            "owner's subagent default; it never runs on this session's model. "
            + MODEL_OVERRIDE_RULE
            + " A bare id that is not a Claude name means a model of the "
            "agent's own provider."
        ),
    }
    if offer_mode:
        mode_description = (
            "Omit for background, the default for every agent: returns the "
            "worker session ID immediately. Pass sync only when you cannot "
            "take a single further step without the report; it blocks this "
            "turn until the report or the time limit, where a still-running "
            "worker moves to the background (never re-dispatch it)."
        )
        if background_only_ids:
            mode_description += (
                " Ignored for these always-background targets: "
                + ", ".join(background_only_ids)
                + "."
            )
        properties["mode"] = {
            "type": "string",
            "enum": ["sync", "background"],
            "description": mode_description,
        }
    properties["label"] = {
        "type": "string",
        "description": "Optional short progress label.",
    }
    worker_property = task_worker_property()
    if worker_property is not None:
        properties["worker"] = worker_property

    return TaskContract(
        description=description,
        input_schema={
            "type": "object",
            "properties": properties,
            "required": ["agent", "prompt"],
            "additionalProperties": False,
        },
        targets=resolved_targets,
    )


def file_subagent_targets(
    registry: Mapping[str, Any] | None,
    selected_model: str | None,
) -> tuple[SubagentTarget, ...]:
    """Project discovered Fluid definitions into Task-contract targets."""
    if not registry:
        return ()
    from app.core.builtin_subagents import is_read_only_tool_surface

    model = str(selected_model or "current model").strip() or "current model"
    targets = []
    for key, definition in registry.items():
        if isinstance(definition, Mapping):
            name = str(definition.get("name") or key).strip()
            description = definition.get("description")
            tools = definition.get("tools")
        else:
            name = str(getattr(definition, "name", None) or key).strip()
            description = getattr(definition, "description", None)
            tools = getattr(definition, "tools", None)
        if not name:
            continue
        targets.append(
            SubagentTarget(
                id=name,
                name=name,
                description=_clean_description(description),
                model=model,
                # The definition's ``tools:`` frontmatter is what dispatch
                # classifies a file agent on (task_dispatch's
                # ``_definition_tool_allowlist``).
                background_default=is_read_only_tool_surface(
                    list(tools) if isinstance(tools, (list, tuple)) else None
                ),
            )
        )
    return tuple(targets)


# Every session waits for the user to authorize subagents.
DELEGATE_WHEN_AUTHORIZED = "Delegate only when the user authorizes subagents. "

# The rendered-UI rule, written once. "# Verification" carries it in its
# browser paragraph; a browser-capable session without that section (another
# lane, or no Edit/Write) gets it as "# Verifying a UI change" instead.
UI_RENDER_CHECK_RULE = (
    "Check rendered UI (frontend/, .svelte, .css, viewport meta) in the "
    "browser at each affected viewport before the PR, not with unit tests alone."
)


def parent_subagent_guidance(
    *, task_available: bool = True, swarm_available: bool = True,
    monitor_available: bool = True, browser_available: bool = True,
    ui_rule_elsewhere: bool = False,
) -> str:
    """Describe only workflows exposed by this session's effective surface.

    ``ui_rule_elsewhere`` says the compiled "# Verification" already states
    the rendered-UI rule (it does only with its browser paragraph); otherwise
    a browser-capable session gets "# Verifying a UI change" here.
    """
    from fluid.tools.fragments import (
        DELEGATION_SIZING_BRIEF, END_TURN_ON_BACKGROUND, SUBAGENT_WORKTREE_BRIEF,
        SWARM_ROUTING_BRIEF,
    )

    parts = []
    if task_available:
        parts.append(
            "# Subagent delegation\n"
            + DELEGATE_WHEN_AUTHORIZED
            + "Handle quick direct work yourself. Use only the roster IDs "
            "exposed by the current provider (defaults may run on another "
            "provider); with an empty roster, do not delegate. Never invent a "
            "subagent ID or provider. For model, do not fabricate an id: pass "
            "the name the user used even if absent from the roster (Task.model "
            "has the rules); never silently use the default after a model "
            "refusal. Rendered UI goes to the frontend role when present.\n"
            + SUBAGENT_WORKTREE_BRIEF + "\n"
            # Swarm's coverage/limit rules ride its own deferred docs
            # (harness_adapter._install_task_contract adds them there).
            + (SWARM_ROUTING_BRIEF if swarm_available else
               DELEGATION_SIZING_BRIEF + " Use Task for independent or adaptive "
               "assignments; do not invent an unavailable workflow tool; never "
               "override a restriction on delegation.")
        )
    if task_available or monitor_available:
        parts.append(
            "# Background work\n"
            + ("Long builds, installs, suites and CI waits belong in Monitor, "
               "never a blocking Bash call. "
               if monitor_available else
               "If no background runner is exposed, report that limitation; "
               "do not invent one. ")
            + END_TURN_ON_BACKGROUND + " Completion wakes the owning session, "
            "subagents included; inspect it before calling the work done "
            "(parking is not a final report)."
        )
    if browser_available and not ui_rule_elsewhere:
        parts.append("# Verifying a UI change\n" + UI_RENDER_CHECK_RULE)
    return "\n\n".join(parts)
