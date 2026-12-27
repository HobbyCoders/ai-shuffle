"""The owner agent's settings, changed by talking in its conversation (#2261, S8).

One tool, ``AgentSettings``, registered only for the agent's own conversation
(``tools``) and allowed there past the chat lane's ceiling
(``widen_access``). It reads the settings and today's spend by duty, and
changes the name, quiet hours and the triage and drafting models. Every value
is validated here, on the server, whatever the model sends. Changes take
effect at once.

The agent has no spending cap of its own: the owner's limits in Settings >
Usage (``app.core.spending_limits``) are the one policy for its background
work, and no model-facing tool changes them. A ``daily_cap_usd`` an earlier
build's habit still sends is refused with that explanation.
"""

from __future__ import annotations

import logging
import math
import re
import threading
from datetime import datetime
from typing import Any

from app.db import owner_agents as store
from app.db.async_database import run_sync

logger = logging.getLogger(__name__)

TOOL = "AgentSettings"
TOOL_NAMES = (TOOL, f"mcp__builtins__{TOOL}")
#: What an earlier build's ``daily_cap_usd`` gets: there is no such cap now.
NO_CAP = ("There is no separate daily cap for you: the owner's spending limits in Settings > Usage"
          " are the only limits for all background work, and only the owner can change them."
          " Nothing was changed.")
NAME_MAX = 40
# Letters, digits, spaces and a little punctuation: no markup, quotes or brackets.
_NAME = re.compile(r"[^\W_]+(?:[ .'&-][^\W_]+)*\.?", re.UNICODE)
_CLOCK = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)", re.ASCII)


# ---------------------------------------------------------------------------
# Validation (blocking: model checks read the provider tables)
# ---------------------------------------------------------------------------

def clean_name(value: Any) -> str:
    # Runs of spaces collapse; a line break, tab or other whitespace is refused.
    text = " ".join(part for part in value.split(" ") if part) if isinstance(value, str) else ""
    if not text or len(text) > NAME_MAX or not _NAME.fullmatch(text):
        raise ValueError(f"name must be 1-{NAME_MAX} characters of letters, digits and spaces"
                         " (with . ' & - between words); no markup")
    return text


def clean_clock(field: str, value: Any) -> str:
    match = _CLOCK.fullmatch(value.strip()) if isinstance(value, str) else None
    if not match:
        raise ValueError(f"{field} must be a 24-hour time such as 22:00")
    return f"{int(match[1]):02d}:{match[2]}"


def _plain_id(value: str) -> bool:
    return 0 < len(value) <= 200 and value.isprintable() and not any(ch.isspace() for ch in value)


def offered_natively(selection: str) -> bool:
    """Accept a picker choice or the exact id an offered alias runs now."""
    from app.core import claude_auth_mode, claude_cli_models, model_registry

    offered = model_registry.selectable_model_values()
    if selection in offered or model_registry.normalize_picked(selection) in offered:
        return True
    if not selection.startswith("claude-"):
        return False

    # The subscription CLI may list the current generation only as an alias.
    # Never substitute delegated fallbacks or API ids for a missing CLI list.
    mode = claude_auth_mode.current_mode()
    if mode == claude_auth_mode.MODE_SUBSCRIPTION:
        targets = claude_cli_models.alias_targets()
        if selection in claude_cli_models.disabled_models():
            return False
    elif mode == claude_auth_mode.MODE_CLOUD:
        targets = model_registry.delegated_model_aliases()
    else:
        return False
    return any(alias in offered and target == selection for alias, target in targets.items())


def offered_hint() -> str:
    """What to name instead of a refused model: the aliases offered now and the
    provider form, so the model can correct its call in the same turn."""
    from app.core.model_registry import model_values, selectable_model_values

    offered = set(selectable_model_values())
    aliases = [alias for alias in model_values() if alias in offered]
    first = (", ".join(aliases[:-1]) + " or " + aliases[-1] if len(aliases) > 1
             else aliases[0] if aliases else "")
    native = f"an alias ({first})" if first else "a model from the model list"
    return f"Use {native}, or 'prov:<providerId>:<modelId>' for a provider's model."


class ModelUnchecked(ValueError):
    """A model refused only because the list that would offer it is not
    loaded right now (:func:`clean_model`); it may well be offered."""


_probe_lock = threading.Lock()
#: The one background read of the Claude Code sign-in (see :func:`_probe_soon`).
_probe: threading.Thread | None = None


def _probe_sign_in() -> None:
    from app.core import claude_cli_status

    try:
        claude_cli_status.get_status()
    except Exception:  # noqa: BLE001 — an unreadable sign-in leaves the list unknown
        logger.warning("Could not read the Claude Code sign-in", exc_info=True)


def _probe_soon() -> None:
    """Read the Claude Code sign-in in the background (its probe may take up
    to 15 s), unless a read started here is still running. Never waits: a
    check answers "unknown" now and the next one finds the list."""
    global _probe
    with _probe_lock:
        if _probe is not None and _probe.is_alive():
            return
        _probe = threading.Thread(target=_probe_sign_in, name="model-list-probe", daemon=True)
        _probe.start()


def _subscription_list_missing(selection: str) -> bool:
    """Whether bare ``selection`` may be a version the subscription CLI lists
    but its list is not loaded right now. Blocking (reads settings), never
    waits on the CLI.

    The list (``claude_cli_models.catalog``) is used only while the sign-in it
    was captured under is known; after ``claude_cli_status.invalidate()`` (a
    401, a saved-login switch) or before the first probe it reads as None, and
    one background read of the sign-in is started (:func:`_probe_soon`). A
    list never captured is left to the app's own capture (startup, a sign-in
    switch, the next chat). An alias, an id outside subscription mode, and an
    id the owner turned off for pickers are known whatever the list holds.
    """
    from app.core import claude_cli_models, claude_cli_status, model_registry

    if not model_registry.keeps_own_id(selection) or selection in model_registry.model_values():
        return False
    if selection in claude_cli_models.disabled_models():
        return False
    if claude_cli_models.catalog() is not None:
        return False
    if claude_cli_status.peek() is None:
        _probe_soon()
    return True


def _provider_list_missing(selection: str) -> bool:
    """Whether provider pick ``selection`` names the built-in Claude API row
    while its key's own model list has not been read (the read failed or was
    skipped), so the row's built-in list cannot say the model is not offered."""
    from app.core import claude_api_provider
    from app.core.query_options import decode_provider_model

    decoded = decode_provider_model(selection)
    return bool(decoded) and claude_api_provider.is_claude_api_id(decoded[0]) \
        and claude_api_provider.models_unread()


def clean_model(field: str, model: Any, provider_id: Any) -> str | None:
    """A model the owner's providers offer now, or None to clear it.

    The one rule for a model the agent picks: its settings (``validate``) and
    each duty's model (``watches.prepare_duty``, and :func:`model_problem`
    before a saved duty runs). A provider's model must be one that enabled
    provider lists; a bare id must be one the model picker offers
    (:func:`offered_natively`): ``claude-`` and a made-up suffix is not a model.
    A refusal ends with :func:`offered_hint`. When the list that would decide
    is not loaded, the refusal is a :class:`ModelUnchecked` that says so.
    """
    from app.core.automation_service import normalize_model_choice

    if model is None or model == "":
        if provider_id not in (None, ""):
            raise ValueError(f"{field}: pick a model for that provider")
        return None
    if not isinstance(model, str) or (provider_id is not None and not isinstance(provider_id, str)):
        raise ValueError(f"{field} must be a model id")
    if not _plain_id(model) or (provider_id and not _plain_id(provider_id)):
        raise ValueError(f"{field} must be a model id with no spaces or control characters")
    try:
        selection, provider = normalize_model_choice(model, provider_id or None)
    except ValueError as exc:
        if provider_id or model.startswith("prov:"):
            from app.core.query_options import decode_provider_model

            prefixed = decode_provider_model(model)
            # A prefixed model under another provider_id is a mismatch, said as such.
            agrees = not (prefixed and provider_id and prefixed[0] != provider_id)
            picked = model if prefixed else f"prov:{provider_id}:{model}"
            if agrees and _provider_list_missing(picked):
                raise ModelUnchecked(
                    f"{field}: '{model}' cannot be checked right now: the Claude API model list"
                    f" could not be read. {offered_hint()}") from None
            raise ValueError(f"{field}: {str(exc).rstrip('.')}. {offered_hint()}") from None
        selection, provider = model, None  # A bare id that is not a Claude model.
    if provider is None:
        from app.core import claude_cli_models

        # One view of the list for both reads: a background read that loads it
        # in between must not turn "not loaded" into "not offered".
        with claude_cli_models.pinned():
            if offered_natively(selection):
                return selection
            if _subscription_list_missing(selection):
                raise ModelUnchecked(f"{field}: '{selection}' cannot be checked right now: the"
                                     f" Claude model list is not loaded. {offered_hint()}")
            raise ValueError(f"{field}: '{selection}' is not a model this install offers. "
                             + offered_hint())
    return selection


def model_problem(selection: str) -> str | None:
    """Why a saved model choice is not one this install offers now, or None.

    :func:`clean_model`'s rule, for a value stored by an earlier build or
    since retired, disabled for pickers or dropped by its provider. Only what
    the install positively knows: while the list that would decide is not
    loaded (:class:`ModelUnchecked`) the answer is None, and a model that is
    really gone is reported from the provider's own answer to the run.
    Blocking.
    """
    if not selection:
        return f"model: no model is saved. {offered_hint()}"
    try:
        clean_model("model", selection, None)
    except ModelUnchecked:
        return None
    except ValueError as exc:
        return str(exc)
    return None


_FIELDS = {"action", "name", "quiet_start", "quiet_end", "triage_model", "triage_provider_id",
           "draft_model", "draft_provider_id"}


def validate(args: dict[str, Any]) -> dict[str, Any]:
    """The requested changes, validated, as ``owner_agents`` column values."""
    if "daily_cap_usd" in args:
        raise ValueError(NO_CAP)
    unknown = set(args) - _FIELDS
    if unknown:
        raise ValueError("AgentSettings takes " + ", ".join(sorted(_FIELDS - {"action"})))
    out: dict[str, Any] = {}
    if "name" in args:
        out["name"] = clean_name(args["name"])
    for field in ("quiet_start", "quiet_end"):
        if field in args:
            out[field] = clean_clock(field, args[field])
    for kind in ("triage", "draft"):
        model, provider = f"{kind}_model", f"{kind}_provider_id"
        if provider in args and model not in args:
            # Alone it would clear the saved model: say which model goes with it.
            raise ValueError(f"{provider} goes with {model}: name the model too")
        if model in args:
            out[model] = clean_model(model, args.get(model), args.get(provider))
    if not out:
        raise ValueError("Name at least one setting to change")
    return out


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

def _agent_for(session_id: str) -> dict[str, Any]:
    """The active agent whose conversation ``session_id`` is, on its home worker."""
    from app.core.owner_agent import local_active
    from app.core.watches import owner_session

    owner_session(session_id)
    agent = local_active()
    if not agent or agent.get("conversation_session_id") != session_id:
        raise PermissionError("AgentSettings works only in the agent's own conversation")
    return agent


def settings_view(agent: dict[str, Any]) -> dict[str, Any]:
    return {key: agent.get(key) for key in (
        "name", "quiet_start", "quiet_end", "triage_model", "draft_model")}


def spend_report(agent: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """Today's background spend by duty, and the owner's limits (read-only)."""
    from app.core.agent_state import agent_watches, spend_today
    from app.core.spending_limits import day_window, policy

    _day, start, resets, zone = day_window(now)
    watches = agent_watches(agent, include_stopped_since=start)
    duties = [row for row, duty in watches if duty]
    spent = spend_today([row["id"] for row in duties], now)
    by_duty = [{"watch_id": row["id"], "duty": row.get("description"), "status": row.get("status"),
                "spent_usd": round(spent[row["id"]], 4)} for row in duties]
    total = math.fsum(spent.values())
    return {
        "total_usd": round(total, 4),
        "by_duty": by_duty,
        "owner_limits": policy(),
        "resets_at": resets.isoformat() if isinstance(resets, datetime) else resets,
        "time_zone": zone,
        "note": ("Duty runs only; messages the owner types in the conversation are not counted."
                 " owner_limits are the owner's limits in Settings > Usage, the only ones for all"
                 " background work (null: that limit is off); only the owner can change them."),
    }


def read(session_id: str) -> dict[str, Any]:
    agent = _agent_for(session_id)
    return {"settings": settings_view(agent), "spend_today": spend_report(agent)}


# ---------------------------------------------------------------------------
# Changes
# ---------------------------------------------------------------------------

def _apply(session_id: str, values: dict[str, Any]) -> dict[str, Any] | None:
    """Write ``values`` to the agent of ``session_id`` (re-checked); the new row or None."""
    from app.core import owner_agent

    agent = _agent_for(session_id)
    row = store.update_settings(agent["id"], values)
    if row is not None and "name" in values:
        # Other workers show the agent from its published display copy.
        owner_agent.publish()
    return row


async def retitle_conversation(session_id: str, name: str) -> None:
    """Give the agent's conversation its new name as its title.

    Renaming that chat renames the agent, so the title follows the agent's name
    through the app's own title write (other tabs, devices and the mirrored
    copy follow it as they follow any rename). The name is already saved, so
    a failure here is logged, not reported as a failed rename.
    """
    from app.api.sessions import write_title_and_status
    from app.db import database

    try:
        existing = await run_sync(database.get_session, session_id)
        if existing is not None:
            await write_title_and_status(existing, name)
    except Exception:  # noqa: BLE001 - see above
        logger.warning("Could not retitle the agent's conversation %s", session_id, exc_info=True)


def _sentence(values: dict[str, Any], row: dict[str, Any]) -> list[str]:
    parts = []
    if "name" in values:
        parts.append(f"renamed to {row['name']}")
    if "quiet_start" in values or "quiet_end" in values:
        parts.append("quiet hours are off" if row["quiet_start"] == row["quiet_end"]
                     else f"quiet hours are {row['quiet_start']} to {row['quiet_end']}")
    for kind, label in (("triage", "triage"), ("draft", "drafting")):
        if f"{kind}_model" in values:
            model = row.get(f"{kind}_model")
            parts.append(f"the {label} model is {model}" if model else f"the {label} model is the default")
    return parts


def _join(parts: list[str]) -> str:
    if not parts:
        return ""
    text = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
    return text[0].upper() + text[1:] + "."


async def change(session_id: str, args: dict[str, Any]) -> dict[str, Any]:
    """Apply the requested changes."""
    from app.core import owner_agent

    await run_sync(_agent_for, session_id)
    values = await run_sync(validate, args)
    row = await run_sync(_apply, session_id, values)
    if row is None:
        raise ValueError("The agent changed while saving; nothing was changed")
    if "name" in values:
        await retitle_conversation(session_id, row["name"])
        owner_agent.announce_change()
    if "quiet_start" in values or "quiet_end" in values:
        from app.core.watch_manager import watch_manager

        # The poster pass applies the new window now: posts it no longer
        # covers are released once (agent_poster.release_due), not in 15 s.
        watch_manager.notify()
    return {"confirmation": _join(_sentence(values, row)), "settings": settings_view(row)}


# ---------------------------------------------------------------------------
# Tool surface
# ---------------------------------------------------------------------------

def is_agent_conversation(session_id: str | None) -> bool:
    """Whether ``session_id`` is this worker's active agent's conversation. Never raises."""
    if not session_id:
        return False
    try:
        from app.core.owner_agent import local_active

        agent = local_active()
    except Exception:  # noqa: BLE001 - no agent table yet reads as "not the agent"
        return False
    return bool(agent) and agent.get("conversation_session_id") == session_id


def owner_agent_lane(session_id: str | None, lane: str, owner_coordinator: bool) -> bool:
    """Whether a turn in ``lane`` is the agent's own conversation, run by the owner.

    The conversation is a no-project owner chat, so it normally runs in the
    code lane (``session_modes.runtime_session_mode``, #641); a caller that
    keeps the chat ceiling runs it as an owner coordinator. Blocking (one
    read of the agent row). Never raises.
    """
    return (owner_coordinator or lane == "code") and is_agent_conversation(session_id)


def watch_turn_in_conversation(session_id: str | None, proactive: Any, owner_lane: bool) -> bool:
    """Whether a turn a watch started runs in the agent's conversation, on any lane.

    ``owner_lane`` is :func:`owner_agent_lane`'s answer, already read. Blocking
    (at most one read of the agent row). Never raises.
    """
    return proactive is not None and (owner_lane or is_agent_conversation(session_id))


def widen_access(access: Any, config: Any, *, agent_conversation: bool, proactive: Any = None,
                 names: tuple[str, ...] = TOOL_NAMES) -> Any:
    """``access`` plus ``AgentSettings`` (or ``names``) in the agent's own conversation.

    The chat lane's ceiling lists the owner's tools by name; these tools exist
    only in one conversation, so they are added here, after the ceiling, and
    only to an allow list (an unrestricted surface already admits them). The
    agent's own tool lists still decide: a config whose allow list leaves a
    tool out, or whose deny list covers it, keeps it out. ``names`` is every
    spelling of the conversation-only tools to add (``action_tools.
    CONVERSATION_NAMES`` for ``PrepareAction`` and ``DecideAction``).

    A turn a watch started (``proactive``: a live alert carrying untrusted
    event data, or a work run) never gets them, on any lane and whatever its
    grant names: they are denied outright, so only a message the owner typed
    can change the settings or decide an action. Callers pass
    ``agent_conversation`` for such a turn whatever its lane. ``AgentTask``
    passes its own ``names``.
    """
    from app.core.tool_access import ToolAccess, resolve_tool_access, tool_permitted

    if not agent_conversation:
        return access
    if proactive is not None:
        denied = list(access.disallowed or [])
        kept = [name for name in access.allowed or [] if name not in names]
        return ToolAccess(allowed=kept or access.allowed,
                          disallowed=[*denied, *(name for name in names if name not in denied)])
    allowed = access.allowed
    if not allowed:
        return access
    own = resolve_tool_access(config)
    extra = [name for name in names if name not in allowed
             and tool_permitted(name, own.allowed, own.disallowed)
             and tool_permitted(name, None, access.disallowed)]
    if not extra:
        return access
    return ToolAccess(allowed=[*allowed, *extra], disallowed=access.disallowed)


def tools(session_id: str | None) -> list[Any]:
    """The ``AgentSettings`` tool for the agent's own conversation; [] elsewhere."""
    if not is_agent_conversation(session_id):
        return []
    from app.db.watches import encode
    from app.mcp.inproc import tool

    def wrap(value: Any) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": encode(value)}]}

    clock = {"type": "string", "description": "24-hour HH:MM in the owner's time zone"}
    model = {"type": ["string", "null"],
             "description": "haiku, sonnet, opus, fable or 'prov:<providerId>:<modelId>'; null for the default"}

    @tool(
        TOOL,
        "Read or change your own settings. action read returns the settings, today's"
        " background spend by duty and the owner's spending limits (Settings > Usage, the only"
        " limits for background work; only the owner can change them). action update changes any"
        " of: name, quiet_start/quiet_end (equal times turn quiet hours off), triage_model and"
        " draft_model (each with an optional *_provider_id). Changes apply at once. Report the"
        " result in one sentence.",
        {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["read", "update"]},
                "name": {"type": "string"},
                "quiet_start": clock,
                "quiet_end": clock,
                "triage_model": model,
                "triage_provider_id": {"type": "string"},
                "draft_model": model,
                "draft_provider_id": {"type": "string"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    )
    async def agent_settings(args: Any) -> dict[str, Any]:
        data = dict(args or {})
        try:
            if data.get("action") == "read":
                if set(data) - {"action"}:
                    raise ValueError("action read takes no other fields")
                return wrap(await run_sync(read, session_id))
            if data.get("action") != "update":
                raise ValueError("action must be read or update")
            data.pop("action")
            return wrap(await change(str(session_id), data))
        except (ValueError, PermissionError) as exc:
            return dict(wrap(str(exc)), is_error=True)

    return [agent_settings]
