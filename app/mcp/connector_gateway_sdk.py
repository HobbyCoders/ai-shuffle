"""Connector action gateway — the generic ``{type}_actions`` / ``{type}_invoke``
MCP tool pair.

Instead of one MCP tool per platform capability, each gateway-enabled connector
(``SUPPORTS_ACTION_GATEWAY = True``) exposes exactly two tools to a linked AI
session:

    {type}_actions  — discover the action catalog (ids, schemas, availability,
                      filtered by the install's enabled categories and the
                      bot's live platform permissions)
    {type}_invoke   — execute one action: {action, params}, validated against
                      the catalog schema server-side before dispatch

Tools are built per AI session and registered under the shared ``builtins``
SDK server ONLY when that session is linked to a connector of the matching
type (same seam the legacy Discord-native tools used), so nothing leaks to
unrelated sessions. Connector/channel resolution is re-done on every call —
no live handles are captured in the closures.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict
from typing import Any, Dict, List, Mapping, Optional, Tuple

from app.mcp.config_helpers import _json_default

logger = logging.getLogger(__name__)


def _ok(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps({"success": True, **payload}, default=_json_default)}]}


def _err(message: str, **extra: Any) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps({"success": False, "error": message, **extra}, default=_json_default)}]}


# ---------------------------------------------------------------------------
# Call-time resolution: session_id + connector_type -> running instance + ctx
# ---------------------------------------------------------------------------

def _pick_connection(
    running: List[Tuple[str, Any]], connector_type: str, wanted: str
) -> Tuple[Optional[str], Optional[Any], Optional[Dict[str, Any]]]:
    """``(connector_id, instance, error)`` among the running connections of a type.

    Two mailboxes are never told apart by which one started first: with several
    and no usable ``wanted``, the caller is told what there is to choose from:
    id, name, and the email address a Google sign-in saved. A connection set up
    by hand has none (its client runs in the plugin's own process).
    """
    from app.db import database as _db

    if len(running) == 1 and not wanted:
        return (*running[0], None)
    names: Dict[str, Dict[str, str]] = {}
    for cid, instance in running:
        row = _db.get_connector(cid) or {}
        email = str((getattr(instance, "config", None) or {}).get("email_address") or "")
        names[cid] = {"id": cid, "name": str(row.get("name") or ""), **({"email": email} if email else {})}
    matches = [c for c in running
               if wanted.lower() in {value.lower() for value in names[c[0]].values() if value}]
    if wanted and len(matches) == 1:
        return (*matches[0], None)
    problem = (f"No single {connector_type} connection matches {wanted!r}." if wanted
               else f"More than one {connector_type} connection is running.")
    return None, None, _err(f"{problem} Pass the id of one as account.", accounts=list(names.values()))


def _withhold_accounts(error: Dict[str, Any], work_actions: Optional[frozenset]) -> Dict[str, Any]:
    """A work run that may not read the mailbox's identity is not told it by an error."""
    if (work_actions is None or "get_profile" in work_actions
            or "accounts" not in json.loads(error["content"][0]["text"])):
        return error
    return _err("This duty has to name the connection to use as account; it may not list them.")


async def _resolve_gateway(
    session_id: Optional[str], connector_type: str, allow_global: bool = False, account: str = "",
) -> Tuple[Optional[Any], Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Resolve ``(instance, context, error_envelope)`` for a gateway call.

    Re-done on every call so connector restarts and channel rebinds are always
    respected. ``context`` carries the session scoping handed to the
    connector's availability/execute hooks.

    ``allow_global`` is set for non-messaging connectors (Home Assistant,
    Gmail, ...): when the session has no link to a connector of this type, the
    running instance of the type is used with no bound channel — the same
    reach their legacy globally-registered tools had. ``account`` says which
    one when there are several (``_pick_connection``).
    """
    if not session_id:
        return None, None, _err("No session context — connector tools require an active session.")

    from app.db import database as _db

    try:
        sessions = await asyncio.to_thread(
            _db.get_connector_sessions_for_ai_session, session_id
        )
    except Exception as e:
        return None, None, _err(f"Failed to resolve connector session: {e}")

    linked_cs: Optional[Dict[str, Any]] = None
    connector_id: Optional[str] = None
    for cs in sessions or []:
        cid = cs.get("connector_id")
        if not cid:
            continue
        try:
            row = await asyncio.to_thread(_db.get_connector, cid)
        except Exception:
            row = None
        if row and row.get("type") == connector_type:
            linked_cs = cs
            connector_id = cid
            break

    from app.core.connectors.manager import connector_manager

    if not linked_cs or not connector_id:
        if not allow_global:
            return None, None, _err(
                f"This session is not linked to a {connector_type} connector."
            )
        running = list(connector_manager.get_running_connectors(connector_type))
        if not running:
            return None, None, _err(
                f"No {connector_type} connector is running on this device."
            )
        connector_id, instance, error = await asyncio.to_thread(
            _pick_connection, running, connector_type, account)
        if error:
            return None, None, error
        context = {
            "session_id": session_id,
            "connector_id": connector_id,
            "bound_chat_id": "",
        }
        return instance, context, None

    instance = connector_manager.get_running_instance(connector_id)
    if instance is None:
        return None, None, _err(
            f"The {connector_type} connector is not running on this device."
        )

    context = {
        "session_id": session_id,
        "connector_id": connector_id,
        "bound_chat_id": str(linked_cs.get("platform_chat_id") or ""),
    }
    return instance, context, None


async def _work_run_gate(
    session_id: Optional[str], connector_type: str
) -> Tuple[Optional[frozenset], Optional[Dict[str, Any]]]:
    """``(allowed action ids, error)`` when a background work run is calling.

    ``(None, None)`` for every other session. A work run may use only Gmail,
    and only the action ids its duty's capabilities allow
    (``session_modes.WORK_MAIL_ACTIONS``): send is a PARAMETER of the one
    generic invoke tool, so it is refused here by action, not by tool name.
    The run's tool fence checks the same list first; this is the gateway's
    own check, independent of how the run's tools were wired. A lookup that
    fails refuses.
    """
    from app.core.session_modes import work_run_mail_actions

    try:
        allowed = await asyncio.to_thread(work_run_mail_actions, session_id)
    except Exception:
        logger.warning("Work-run lookup failed for %s; refusing the gateway call", session_id,
                       exc_info=True)
        return frozenset(), _err(
            "Could not check this session's background limits; the call was refused."
        )
    if allowed is None:
        return None, None
    if connector_type != "gmail":
        return frozenset(), _err(
            f"Background work runs cannot use the {connector_type} connector."
        )
    return allowed, None


def invoked_action(args: Mapping[str, Any]) -> str:
    """The action id a ``{type}_invoke`` call names. Whatever classifies a call
    reads it here, so it can never disagree with what the gateway runs."""
    return str(args.get("action") or "").strip()


#: The owner's action card (``agent_actions`` kind) each Gmail action that sends
#: mail becomes in the owner agent's own conversation (:func:`_agent_mail_card`).
AGENT_MAIL_CARDS = {"send_email": "mail.send", "reply_email": "mail.reply"}


def _sends_mail(action_id: str) -> bool:
    """Whether a Gmail action sends mail, or may: the app's own catalog lists it
    as composing mail and it is not the draft, or does not list it."""
    from app.core.connectors.gmail_actions import ACTIONS_BY_ID

    known = ACTIONS_BY_ID.get(action_id)
    return known is None or (known.category == "compose" and known.id != "create_draft")


async def _agent_mail_card(
    session_id: str, connector_id: str, action_id: str, params: Dict[str, Any], *, agent_tool: bool,
) -> Optional[Dict[str, Any]]:
    """The answer to a Gmail action that sends mail from the owner agent's own
    conversation; None for every other session, which sends as before.

    Nothing is sent here: the mail is stored as the owner's action card, as
    ``PrepareAction`` stores it, and the app sends it once the owner approves
    (``app.core.action_executors``). This is the one place every engine's call
    goes through, so no mode, saved rule or permission prompt decides it.
    ``agent_tool``: the tool was built for the agent's conversation, so it
    never sends, even if the agent has moved since. A failed check refuses.
    """
    if not agent_tool:
        from app.core.owner_agent import local_active

        try:
            agent = await asyncio.to_thread(local_active)
        except Exception:
            logger.warning("Agent lookup failed for %s; refusing to send mail", session_id, exc_info=True)
            return _err("Could not check whose conversation this is, so nothing was sent.")
        if not agent or agent.get("conversation_session_id") != session_id:
            return None
    kind = AGENT_MAIL_CARDS.get(action_id)
    if kind is None:
        return _err(f"Nothing was sent: there is no approval card for {action_id!r}, and your agent sends mail "
                    "only through one. Save a draft instead (create_draft).")
    from app.core.action_tools import prepare_in_conversation

    summary = "Reply to an email" if kind == "mail.reply" else f"Email to {params.get('to')}"
    try:
        card = await prepare_in_conversation(session_id, {
            "kind": kind, "payload": {**params, "connector_id": connector_id}, "summary": summary})
    except (ValueError, PermissionError) as exc:
        return _err(f"Nothing was sent. Sending from this conversation makes a {kind} card for the owner, "
                    f"and this one could not be made: {exc}")
    return _ok({"action": action_id, "sent": False, **card})


def _config_flag(config: Optional[Dict[str, Any]], key: str) -> bool:
    """Truthy config flag that treats 'false'/'0'/'no' strings as False."""
    value = (config or {}).get(key)
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "on")
    return bool(value)


def _action_payload(action: Any) -> Dict[str, Any]:
    data = asdict(action)
    return {
        "id": data["id"],
        "name": data["name"],
        "description": data["description"],
        "category": data.get("category", "general"),
        "risk": data.get("risk", "safe"),
        "required_permission": data.get("required_permission"),
        "input_schema": data.get("input_schema") or {"type": "object", "properties": {}},
    }


# ---------------------------------------------------------------------------
# Tool factory
# ---------------------------------------------------------------------------

def build_gateway_tools(session_id: Optional[str]) -> List[Any]:
    """Build the gateway ``@tool`` pairs for every gateway-enabled connector
    type linked to ``session_id``. Returns [] when none apply."""
    try:
        from app.mcp.inproc import tool
    except ImportError:  # pragma: no cover - SDK always present in app runtime
        logger.debug("Fluid tool helpers not available — gateway tools disabled")
        return []

    if not session_id:
        return []

    try:
        from mcp.types import ToolAnnotations
        annotations = ToolAnnotations(maxResultSizeChars=200_000)
    except Exception:  # pragma: no cover
        annotations = None

    # Which gateway-enabled connector types is this session linked to?
    linked_types: List[str] = []
    try:
        from app.db import database as _db
        from app.core.connectors.registry import get_connector_class

        for cs in _db.get_connector_sessions_for_ai_session(session_id) or []:
            cid = cs.get("connector_id")
            row = _db.get_connector(cid) if cid else None
            ctype = (row or {}).get("type")
            if not ctype or ctype in linked_types:
                continue
            try:
                cls = get_connector_class(ctype)
            except ValueError:
                continue
            if getattr(cls, "SUPPORTS_ACTION_GATEWAY", False) and cls.ACTIONS:
                linked_types.append(ctype)
    except Exception:
        logger.debug("Gateway tool linkage lookup failed", exc_info=True)
        return []

    # Non-messaging gateway connectors (Home Assistant, Gmail, ...) have no
    # session/channel binding, so their pairs register for every session while
    # an instance is running — the same reach their legacy tools had.
    global_types: List[str] = []
    try:
        from app.core.connectors.manager import connector_manager

        for _cid, instance in connector_manager.get_running_connectors():
            ctype = instance.connector_type
            if ctype in linked_types or ctype in global_types:
                continue
            if (
                getattr(instance, "SUPPORTS_ACTION_GATEWAY", False)
                and instance.ACTIONS
                and not instance.CAPABILITIES.is_messaging
            ):
                global_types.append(ctype)
    except Exception:
        logger.debug("Gateway global connector lookup failed", exc_info=True)

    tools: List[Any] = []
    for connector_type in linked_types:
        tools.extend(_build_pair_for_type(tool, annotations, session_id, connector_type))
    for connector_type in global_types:
        tools.extend(_build_pair_for_type(
            tool, annotations, session_id, connector_type, allow_global=True,
        ))

    if tools:
        logger.info(
            "Registered %d gateway tool(s) for session %s (%s)",
            len(tools), session_id, ", ".join(linked_types + global_types),
        )
    return tools


def _build_pair_for_type(
    tool: Any, annotations: Any, session_id: str, connector_type: str,
    allow_global: bool = False,
) -> List[Any]:
    """Build the {type}_actions / {type}_invoke pair for one connector type."""

    actions_tool_name = f"{connector_type}_actions"
    invoke_tool_name = f"{connector_type}_invoke"
    agent_tool = False
    if connector_type == "gmail":
        from app.core.agent_settings import is_agent_conversation

        agent_tool = is_agent_conversation(session_id)

    tool_kwargs = {"annotations": annotations} if annotations is not None else {}
    account_property = {"account": {
        "type": "string",
        "description": "Which connection, by id, name or saved email address. Only needed when several are connected.",
    }} if allow_global else {}

    @tool(
        actions_tool_name,
        f"Discover every {connector_type} action available to this session: ids, "
        "input schemas, categories, and risk tiers, filtered by this install's "
        "enabled categories and the bot's live platform permissions. Call this "
        f"before {invoke_tool_name}.",
        {
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "description": "Optional: only return actions in this category.",
                },
                "include_unavailable": {
                    "type": "boolean",
                    "description": "Include full definitions of unavailable actions too.",
                },
                **account_property,
            },
            "required": [],
        },
        **tool_kwargs,
    )
    async def gateway_actions(args: dict) -> dict:
        work_actions, err = await _work_run_gate(session_id, connector_type)
        if err:
            return err
        instance, context, err = await _resolve_gateway(
            session_id, connector_type, allow_global, str(args.get("account") or "").strip())
        if err:
            return _withhold_accounts(err, work_actions)
        try:
            availability = await instance.get_action_availability(context)
        except Exception as e:
            logger.exception("get_action_availability failed for %s", connector_type)
            return _err(f"Failed to compute action availability: {e}")

        category = str(args.get("category") or "").strip().lower()
        include_unavailable = bool(args.get("include_unavailable"))

        available_out: List[Dict[str, Any]] = []
        unavailable_out: List[Dict[str, Any]] = []
        for action in instance.ACTIONS:
            if category and action.category.lower() != category:
                continue
            if work_actions is not None and action.id not in work_actions:
                continue  # A background work run is shown only what it may invoke.
            ok, reason = availability.get(action.id, (True, None))
            if ok:
                available_out.append(_action_payload(action))
            elif include_unavailable:
                unavailable_out.append({**_action_payload(action), "unavailable_reason": reason})
            else:
                unavailable_out.append({"id": action.id, "unavailable_reason": reason})

        categories = sorted({a.category for a in instance.ACTIONS})
        return _ok({
            "connector_type": connector_type,
            "actions": available_out,
            "unavailable": unavailable_out,
            "categories": categories,
            "note": (
                f"Invoke with {invoke_tool_name}({{action, params}}). Actions with "
                "risk 'destructive' require in-channel user approval before running."
            ),
        })

    @tool(
        invoke_tool_name,
        f"Execute one {connector_type} action by id with parameters matching its "
        f"input schema (discover both via {actions_tool_name}). Destructive "
        "actions prompt the user for Approve/Deny in-channel first.",
        {
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": "Action id from the catalog."},
                "params": {"type": "object", "description": "Parameters per the action's input_schema."},
                **account_property,
            },
            "required": ["action"],
        },
        **tool_kwargs,
    )
    async def gateway_invoke(args: dict) -> dict:
        from app.core.connectors.base import validate_action_params

        action_id = invoked_action(args)
        params = args.get("params") or {}
        if not action_id:
            return _err("action is required.")
        if not isinstance(params, dict):
            return _err("params must be an object.")

        # Before anything reaches the connector: a work run's action allow list.
        work_actions, err = await _work_run_gate(session_id, connector_type)
        if err:
            return err
        if work_actions is not None and action_id not in work_actions:
            allowed = ", ".join(sorted(work_actions)) or "none"
            return _err(
                f"Background work runs may not use {connector_type} action {action_id!r}. "
                f"Allowed by this duty: {allowed}. Describe anything else in the outcome."
            )

        instance, context, err = await _resolve_gateway(
            session_id, connector_type, allow_global, str(args.get("account") or "").strip())
        if err:
            return _withhold_accounts(err, work_actions)

        action_def = next((a for a in instance.ACTIONS if a.id == action_id), None)
        if action_def is None:
            return _err(
                f"Unknown action {action_id!r}. Call {actions_tool_name} for the catalog."
            )

        try:
            availability = await instance.get_action_availability(context)
        except Exception as e:
            logger.exception("get_action_availability failed for %s", connector_type)
            return _err(f"Failed to compute action availability: {e}")
        ok, reason = availability.get(action_id, (True, None))
        if not ok:
            return _err(f"Action {action_id!r} is not available: {reason}")

        validation_error = validate_action_params(action_def, params)
        if validation_error:
            return _err(f"Invalid params for {action_id!r}: {validation_error}")

        if connector_type == "gmail" and _sends_mail(action_id):
            card = await _agent_mail_card(session_id, context["connector_id"], action_id, params,
                                          agent_tool=agent_tool)
            if card is not None:
                return card

        if action_def.risk == "destructive" and not _config_flag(
            instance.config, "auto_approve_destructive"
        ):
            approved, approval_reason = await instance.request_action_approval(
                context.get("bound_chat_id") or "", action_def, params
            )
            if not approved:
                return _err(f"Destructive action not approved: {approval_reason}")

        try:
            result = await instance.execute_action(action_id, params, context=context)
        except NotImplementedError:
            return _err(f"Action {action_id!r} is not implemented by {connector_type}.")
        except Exception as e:
            logger.exception("Gateway invoke %s/%s failed", connector_type, action_id)
            return _err(f"Action {action_id!r} failed: {e}")

        if isinstance(result, dict) and result.get("success") is False:
            return _err(str(result.get("error") or "Action failed."), action=action_id)
        payload = result if isinstance(result, dict) else {"result": result}
        payload.pop("success", None)
        return _ok({"action": action_id, **payload})

    return [gateway_actions, gateway_invoke]


# ---------------------------------------------------------------------------
# Allowed-tools names
# ---------------------------------------------------------------------------

def get_gateway_tool_names() -> List[str]:
    """MCP tool names for every gateway-enabled connector type.

    Allow-listed unconditionally (like the legacy Discord-native tools):
    per-session REGISTRATION in ``create_builtin_tools_server`` is what
    actually gates availability.
    """
    names: List[str] = []
    try:
        from app.core.connectors.registry import get_available_types, get_bundled_connector_class

        for ctype in get_available_types():
            try:
                cls = get_bundled_connector_class(ctype)
            except ValueError:
                continue
            if getattr(cls, "SUPPORTS_ACTION_GATEWAY", False) and cls.ACTIONS:
                names.append(f"mcp__builtins__{ctype}_actions")
                names.append(f"mcp__builtins__{ctype}_invoke")
    except Exception:
        logger.debug("Could not enumerate gateway tool names", exc_info=True)
    return names
