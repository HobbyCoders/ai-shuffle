"""Owner watch policy and conversational tools; all authorization is host-owned."""

from __future__ import annotations
from typing import Any

import json
import uuid
from datetime import timedelta

from app.db import database, turns, watches as store
from app.db.async_database import run_sync
from app.db.base import get_db
from app.core import watch_sources as sources

READ_TOOLS = {"WebSearch", "WebFetch"}
# A third action next to alert and investigate: a background run does the work.
ACTION_WORK = "work"
# On since the run engine (app.core.duty_runs) landed; tests may flip it.
WORK_ACTION_ENABLED = True
WORK_DISABLED = "Duties that do work are not available yet; use action alert"
# The plain sentences that refuse a duty anywhere but the agent's conversation.
WORK_NO_AGENT = (
    "Duties that do work belong to your agent, and you don't have one yet. Start it from the"
    " New Chat menu in the sidebar (\"Start your agent here\"), then ask it in its conversation."
)
WORK_NOT_AGENT_CHAT = (
    "Only your agent takes on duties that do work: ask it in its own conversation."
)
# New watches are alerts or duties. Existing investigate rows keep running and
# can still move between workers, so prepare() still accepts them.
NEW_ACTIONS = ("alert", ACTION_WORK)
# A duty's run instruction may be far longer than the 200-character description.
INSTRUCTION_MAX = 4000
INVESTIGATE_GONE = "action investigate is no longer offered; use action alert"
# The owner's yes/no prompt for a watch. The model has no tool by this name, so
# a prompt with it always comes from create_from_conversation.
CONFIRM_TOOL = "ConfirmWatch"
# The agent's morning brief (#2261 S9): a duty marked ``kind`` brief in agent_duties.
KIND_BRIEF = "brief"
BRIEF_SCHEDULE = (
    "A morning brief runs once a day: use source {kind: 'schedule'} (it defaults to the end of"
    " quiet hours) or {kind: 'schedule', daily_at: 'HH:MM'}"
)


def brief_defaults(data: dict[str, Any]) -> dict[str, Any]:
    """Fill a brief's defaults before validation. Blocking.

    A brief with a schedule source that names no time runs at the end of the
    agent's quiet hours, in the zone quiet hours use; with no model it runs on
    the agent's drafting model when one is set. Asking for a brief while the
    agent has one (paused or active) replaces it, on the same owner card.
    """
    from app.core import owner_agent
    from app.core.spending_limits import owner_timezone
    from app.db import agent_duties, owner_agents

    duty = data.get("duty")
    if data.get("action") != ACTION_WORK or not isinstance(duty, dict):
        return data
    if duty.get("kind") != KIND_BRIEF:
        return data
    agent = owner_agent.local_active() or {}
    source = data.get("source")
    if isinstance(source, dict) and source.get("kind") == "schedule" and not (
        source.get("daily_at") or source.get("interval_seconds")
    ):
        end = agent.get("quiet_end") or owner_agents.DEFAULT_QUIET_END
        if agent.get("quiet_start") == agent.get("quiet_end"):
            end = owner_agents.DEFAULT_QUIET_END  # Quiet hours off: the default morning.
        data = dict(data, source=dict(source, daily_at=end, timezone=owner_timezone()[1]))
    if not duty.get("model") and agent.get("draft_model"):
        data = dict(data, duty=dict(duty, model=agent["draft_model"]))
    if agent.get("id") and not data.get("replace_watch_id") and not data.get("move_watch_id"):
        existing = agent_duties.brief_watch_id(agent["id"])
        if existing:
            data = dict(data, replace_watch_id=existing)
    return data


def owner_zone(session_id: str | None) -> str:
    """The zone the chat's time context shows the owner (the browser's on "Local").

    A peer prepares rows that already carry their zone, so it never reaches the
    fallback. Blocking.
    """
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    from app.core.spending_limits import owner_timezone
    from app.core.time_awareness import session_zone

    zone = session_zone(session_id) if session_id else None
    if zone:
        try:
            ZoneInfo(zone)
            return zone
        except (ValueError, ZoneInfoNotFoundError):
            pass
    return owner_timezone()[1]


def owner_session(session_id: str) -> dict[str, Any]:
    from app.core import owner_services

    session = database.get_session(session_id)
    if (
        not session
        or session.get("api_user_id")
        or session.get("parent_session_id")
        or not owner_services._owned_here(session)
    ):
        raise PermissionError("Watches require a local owner top-level session")
    return session


def prepare(
    session_id: str | None, data: dict[str, Any], *,
    _session: dict[str, Any] | None = None, _worker: str | None = None,
    _allow_stopped_connector: bool = False, _existing: bool = False,
) -> dict[str, Any]:
    """Validate a watch row. ``_existing``: an authenticated move or import of a
    row created earlier keeps the description and filter it was created with,
    under the rules of the build that created it; grants and placement are
    still checked."""
    from app.core.owner_services import assistant_id

    from app.core import watch_placement

    session = _session if _session is not None else owner_session(session_id)
    action = data.get("action", "alert")
    if action not in ("alert", "investigate", ACTION_WORK):
        raise ValueError("action must be alert or work")
    agent = None
    if action == ACTION_WORK:
        if not WORK_ACTION_ENABLED:
            raise ValueError(WORK_DISABLED)
        if _worker:
            # Only a peer places a row with _worker (remote create, move, import).
            raise ValueError("A duty stays on its agent's worker and cannot move")
        agent = work_agent(session_id)
        worker = data.get("worker_id") or assistant_id()
        if not watch_placement.local(worker):
            raise ValueError("A duty runs on its agent's worker; leave worker_id out")
        worker = assistant_id()
    else:
        worker = _worker or watch_placement.resolve(data.get("worker_id"))
    description = str(data.get("description", "")).strip()
    shown = (
        not any(ord(c) < 32 for c in description) if _existing
        else sources.printable(description)
    )
    if not description or len(description) > 200 or not shown:
        raise ValueError("description must be 1-200 printable characters")
    source = dict(data.get("source") or {})
    filter = dict(data.get("filter") or {})
    if source.get("kind") == "schedule" and source.get("daily_at") and not source.get("timezone"):
        # Stored with the row, so the sentence the owner approved stays true.
        source["timezone"] = owner_zone(session_id)
    if not _existing:
        # On every worker: the sentence the owner approves must render each condition.
        sources.validate_filter(source, filter)
    if worker == assistant_id():
        sources.validate(source, filter, existing=_existing)
    # A watch has no budget of its own: the owner's one spending policy
    # (Settings > Usage) covers every watch. A daily_budget_usd an older
    # caller, a peer's row or an agent's habit still sends is ignored.
    permissions = dict(data.get("permissions") or {})
    if action == ACTION_WORK and permissions.get("tools"):
        raise ValueError("A duty's access is its duty.capabilities; leave permissions out")
    # Only the host writes permissions.capabilities (from duty.capabilities, below).
    if (
        set(permissions) - {"tools"}
        or not isinstance(permissions.get("tools", []), list)
        or not set(permissions.get("tools", [])) <= READ_TOOLS
    ):
        raise ValueError(
            "Background permissions are read-only: tools may only contain WebSearch and WebFetch"
        )
    permissions = dict(tools=sorted(set(permissions.get("tools", []))), read_only=True)
    duty = None
    if action == ACTION_WORK:
        duty = prepare_duty(data.get("duty"), agent_id=agent["id"])
        # The grant's one stored copy, server-written from the validated list:
        # the confirmation scope and the work-run ceiling (``metadata``) both
        # read it here. A caller's permissions.capabilities is refused above.
        # (The ceiling ignores permissions.read_only; a work run's read_only is
        # set from its action in ``metadata``.)
        permissions["capabilities"] = duty.pop("capabilities")
        if source.get("kind") == "google_mail" and "mail.read" not in permissions["capabilities"]:
            raise ValueError("A google_mail duty needs the mail.read capability")
        if duty["kind"] == KIND_BRIEF and not (
            source.get("kind") == "schedule" and source.get("daily_at")
        ):
            raise ValueError(BRIEF_SCHEDULE)
    elif "duty" in data:
        raise ValueError("duty is only for action work")
    elif source.get("kind") == "google_mail":
        raise ValueError("A google_mail source is only for a duty (action work)")
    ends_at = data.get("ends_at")
    if ends_at and store.at(ends_at) <= store.now():
        raise ValueError("ends_at must be in the future")
    row = dict(
        owner="admin",
        creating_session_id=session_id,
        worker_id=worker,
        # A watch being made now runs as the agent making it.
        agent_id=session["profile_id"] if _existing else turns.running_agent(session_id, session["profile_id"]),
        description=description,
        source=source,
        filter=filter,
        action=action,
        permissions=permissions,
        daily_budget_usd=store.LEGACY_DAILY_BUDGET_USD,
        ends_at=ends_at,
    )
    if source["kind"] == "connector" and worker == assistant_id():
        sources.connector_allowed(row, allow_stopped=_allow_stopped_connector)
    if duty is not None:
        row["duty"] = duty  # The caller stores it in agent_duties, not in watches.
    return row


def work_agent(session_id: str | None) -> dict[str, Any]:
    """The agent a ``work`` duty created from ``session_id`` belongs to. Blocking.

    Only this worker's active agent, and only from its own conversation: a
    duty runs on the agent's home worker and posts into that conversation.
    Anywhere else raises ValueError with one plain sentence for the owner.
    """
    from app.core import owner_agent

    agent = owner_agent.local_active()
    if agent is None:
        if owner_agent.remote_active() is not None:
            raise ValueError(WORK_NOT_AGENT_CHAT)
        raise ValueError(WORK_NO_AGENT)
    # The local agent is the active one, so this is its own conversation here.
    if not owner_agent.is_conversation(session_id):
        raise ValueError(WORK_NOT_AGENT_CHAT)
    return agent


def prepare_duty(raw: Any, *, agent_id: str) -> dict[str, Any]:
    """Validate what a duty's run gets: instruction, one model, capabilities.

    ``agent_id`` is the agent the host resolved (``work_agent``); the duty
    belongs to it. A ``duty.agent_id`` the model sends must name that agent.
    A duty has no cost cap of its own (the owner's spending limit covers it):
    a ``per_run_cap_usd`` an older caller sends is ignored, and the stored
    column holds only the run's reservation estimate (``duty_runs.WORK_RESERVE_USD``).
    """
    from app.core import duty_capabilities
    from app.core.agent_settings import clean_model

    if not isinstance(raw, dict):
        raise ValueError(
            "action work needs duty {instruction, model, capabilities}"
        )
    if set(raw) - {"agent_id", "instruction", "model", "provider_id", "capabilities",
                   "per_run_cap_usd", "kind"}:
        raise ValueError(
            "duty takes instruction, model, provider_id, capabilities and kind"
        )
    from app.db.agent_duties import KIND_ORDINARY, KINDS

    kind = raw.get("kind") or KIND_ORDINARY
    if kind not in KINDS:
        raise ValueError("duty.kind must be ordinary or brief")
    if raw.get("agent_id") not in (None, agent_id):
        raise ValueError("duty.agent_id must be your own agent's id; leave it out")
    instruction = raw.get("instruction")
    instruction = instruction.strip() if isinstance(instruction, str) else ""
    if (
        not instruction
        or len(instruction) > INSTRUCTION_MAX
        or not sources.printable(instruction, newlines=True)
    ):
        raise ValueError(f"duty.instruction must be 1-{INSTRUCTION_MAX} printable characters")
    if not isinstance(raw.get("model"), str) or not raw["model"].strip():
        raise ValueError("duty.model is required: each duty runs on one model")
    provider_id = raw.get("provider_id")
    if provider_id is not None and (not isinstance(provider_id, str) or not provider_id.strip()):
        raise ValueError("duty.provider_id must be a provider id")
    # The agent settings' rule: a model the model picker or an enabled provider
    # offers now. The owner's card therefore never shows an id that cannot run.
    model = clean_model("duty.model", raw["model"], provider_id)
    from app.core.duty_runs import WORK_RESERVE_USD

    return dict(
        agent_id=agent_id,
        instruction=instruction,
        model=model,
        capabilities=duty_capabilities.validate(raw.get("capabilities", [])),
        per_run_cap_usd=WORK_RESERVE_USD,
        kind=kind,
    )


def _clock(hour: int, minute: int) -> str:
    return f"{hour % 12 or 12}:{minute:02d} {'AM' if hour < 12 else 'PM'}"


def _date(value: Any, zone: str) -> str:
    from zoneinfo import ZoneInfo

    local = store.at(value).astimezone(ZoneInfo(zone))
    return f"{local:%b} {local.day}, {local.year} at {_clock(local.hour, local.minute)}"


def _quote(value: Any) -> str:
    """A stored value in quotes. Quote marks inside it are escaped, so it cannot
    end the quote early, and hidden characters are written out (as on a row from
    an earlier build, which may also hold any JSON value here)."""
    text = str(value)
    return json.dumps(text, ensure_ascii=not sources.printable(text))


CONNECTOR_KINDS = {"gmail": "Gmail", "slack": "Slack", "discord": "Discord",
                   "telegram": "Telegram"}


def connector_label(row: dict[str, Any]) -> str | None:
    """The validated connector, as its owner named it, on the worker that runs it.

    When another connector of the same kind on this worker has the same name, a
    short id tells them apart. Blocking.
    """
    from app.db.connectors import get_all_connectors

    source = row["source"]
    if source.get("kind") != "connector":
        return None
    connector = database.get_connector(source.get("connector_id")) or {}
    if not connector.get("name"):
        return None
    kind = CONNECTOR_KINDS.get(connector.get("type"), "")
    label = f"the {kind} connector {_quote(connector['name'])}".replace("the  ", "the ")
    if any(
        other["id"] != connector["id"] and other.get("name") == connector["name"]
        and other.get("type") == connector.get("type")
        and other.get("runner_id") == connector.get("runner_id")
        for other in get_all_connectors()
    ):
        label += f" (id {str(connector['id'])[:8]})"
    return label


def _every(seconds: int) -> str:
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds % size == 0:
            count = seconds // size
            return f"every {unit}" if count == 1 else f"every {count} {unit}s"
    return f"every {seconds} seconds"


def _model_label(selection: str) -> str:
    from app.core.automation_service import split_model_selection
    from app.core.model_registry import display_provider_model_label, get_model

    model_id, provider_id = split_model_selection(selection)
    if provider_id:
        return str(display_provider_model_label(None, None, model_id))
    option = get_model(selection)
    return option.label if option else selection


CONCLUSION_VERBS = {
    "failure": "fails", "success": "succeeds", "cancelled": "is cancelled",
    "timed_out": "times out",
}


def trigger_phrase(
    source: dict[str, Any], filter: dict[str, Any], *, zone: str = "UTC",
    connector: str | None = None,
) -> str:
    """'every 15 minutes' or 'when a CI run on branch "main" in owner/repo fails'.

    Every filter the row stores appears here with its literal value, so the
    sentence is never broader than what fires. Blocking.
    """
    kind = source["kind"]
    shown: set[str] = set()
    if kind == "schedule":
        if source.get("daily_at"):
            at_time, _ = sources.daily_time(source)
            name = str(source["timezone"])
            place = "UTC" if name == "UTC" else name.rsplit("/", 1)[-1].replace("_", " ") + " time"
            phrase = f"every day at {_clock(at_time.hour, at_time.minute)} {place}"
        else:
            phrase = _every(source["interval_seconds"])
        if source.get("starts_at"):
            phrase += f", starting {_date(source['starts_at'], source.get('timezone') or zone)}"
        # New schedules take no filter; a row from an earlier build may have one.
    elif kind == "github":
        resource = source["resource"]
        thing = {"ci": "a CI run", "pulls": "a pull request", "issues": "an issue"}[resource]
        if "number" in filter:
            thing += f" #{filter['number']}"
        if "branch" in filter:
            thing += f" on branch {_quote(filter['branch'])}"
        thing += f" in {source['repo']}"
        shown |= {"number", "branch"}
        conclusion = filter.get("conclusion")
        if isinstance(conclusion, str) and conclusion in CONCLUSION_VERBS and "state" not in filter:
            verb = CONCLUSION_VERBS[conclusion]
            shown.add("conclusion")
        else:
            verb = "starts or changes" if resource == "ci" else "opens or changes"
        phrase = f"when {thing} {verb}"
    elif kind == "usage":
        if source["metric"] == "utilization":
            phrase = f"when usage passes {source['threshold']:g}%"
            if source.get("window"):
                phrase += f" of the {str(source['window']).replace('_', ' ')} window"
            if source.get("provider_id"):
                phrase += f" on {source['provider_id']}"
        else:
            phrase = (
                f"when the credit left on {source['provider_id']} drops to"
                f" {source['threshold']:g}"
            )
    elif kind == "session":
        chat = "the chat " + source["session_id"][:8] if source.get("session_id") else "a chat"
        phrase = {
            "stuck": f"when {chat} is stuck for {source.get('stuck_seconds', 900) // 60} minutes",
            "waiting_on_owner": f"when {chat} is waiting for you",
            "finished": f"when {chat} finishes",
        }[source["state"]]
    elif kind == "google_mail":
        phrase = f"when new Gmail mail matches {_quote(source.get('query') or 'in:inbox')}"
    else:
        # The caller passes the label the executing worker validated; without
        # one, the exact id, never a guess or the model's description.
        label = connector or f"the connector {_quote(source.get('connector_id'))}"
        phrase = f"when a new message arrives in {label}"
        if source.get("channel_id"):
            phrase += f" channel {_quote(source['channel_id'])}"
    conditions = [
        f"{key.replace('_', ' ')} {filter[key] if key == 'number' else _quote(filter[key])}"
        for key in sources.EXACT_FILTERS if key in filter and key not in shown
    ]
    if conditions:
        phrase += " with " + " and ".join(conditions)
    if "contains" in filter:
        phrase += f" mentioning {_quote(filter['contains'])}"
    return phrase


#: What the owner's card says about money: a watch has no budget of its own.
SPEND_NOTE = "What it spends counts toward your spending limit in Settings > Usage."


def confirmation_parts(
    row: dict[str, Any], worker_name: str | None = None, *, zone: str | None = None,
    connector: str | None = None,
) -> tuple[str, str]:
    """``(scope, words)`` for the owner's yes or no. No JSON. Blocking.

    ``scope`` is only what the host validated and stores: the trigger, what
    happens, access, cost and worker. ``words`` is the agent's own text (its
    description and a duty's instruction), always after the scope, so nothing
    that shortens the prompt can hide the scope behind it.
    """
    zone = zone or owner_zone(row.get("creating_session_id"))
    trigger = trigger_phrase(row["source"], row["filter"], zone=zone, connector=connector)
    trigger = trigger[:1].upper() + trigger[1:]
    duty = row.get("duty")
    words = []
    if row["action"] == ACTION_WORK and duty:
        from app.core.duty_capabilities import describe

        may = describe(row["permissions"]["capabilities"])
        what = "write your morning brief" if duty.get("kind") == KIND_BRIEF else "run a duty"
        parts = [
            f"{trigger}, {what} on {_model_label(duty['model'])}.",
            ("It may " + may if may else "It uses no tools") + ".",
        ]
        words.append(f"Its instructions: {_quote(' '.join(duty['instruction'].split()))}.")
    else:
        what = ("look into it in a short chat" if row["action"] == "investigate"
                else "tell you about it")
        tools = row["permissions"]["tools"]
        extra = [w for t, w in (("WebSearch", "search the web"), ("WebFetch", "fetch web pages"))
                 if t in tools]
        parts = [
            f"{trigger}, {what}.",
            ("It may read the event and " + " and ".join(extra) if extra
             else "It may only read the event") + ".",
        ]
    parts.append(f"It runs on {worker_name or row['worker_id']}.")
    parts.append(SPEND_NOTE)
    if row.get("ends_at"):
        parts.append(f"It stops on {_date(row['ends_at'], zone)}.")
    words.append(f"The agent calls this {_quote(row['description'])}.")
    return " ".join(parts), " ".join(words)


def confirmation(row: dict[str, Any], worker_name: str | None = None, **kwargs: Any) -> str:
    """The whole sentence: the validated scope, then the agent's words. Blocking."""
    return " ".join(confirmation_parts(row, worker_name, **kwargs))


async def create_from_conversation(
    session_id: str, data: dict[str, Any], *, task: Any = None,
) -> dict[str, Any]:
    # No model-supplied `confirmed` bit, bypass mode or saved allow rule can
    # authorize recurring work. Yes/no uses the existing durable owner card.
    # ``task`` comes only from app.core.agent_tasks, never from tool input: its
    # host-written terms join the card's scope (the headline an Allow must
    # echo), and its ``link`` writes the task in the duty's own transaction.
    from app.core.permission_handler import permission_handler
    from app.core.agent_types import PermissionResultAllow

    from app.core import watch_placement

    data = await run_sync(brief_defaults, data)
    move_id = data.get("move_watch_id")
    replace_id = data.get("replace_watch_id")
    if move_id and replace_id:
        raise ValueError("Use move_watch_id or replace_watch_id, not both")
    if move_id:
        await run_sync(owner_session, session_id)
        existing = next((w for w in await watch_placement.rows() if w["id"] == move_id), None)
        if not existing or "source" not in existing:
            raise ValueError("Watch is not available for moving")
        if existing.get("action") == ACTION_WORK:
            raise ValueError("A duty stays on its agent's worker and cannot move")
        if not data.get("worker_id"):
            raise ValueError("Moving a watch requires worker_id")
        data = dict(existing, worker_id=data["worker_id"], permissions={
            "tools": existing["permissions"]["tools"]
        })
    elif data.get("action") == "investigate":
        # Existing investigate watches keep running; new ones are alerts or duties.
        raise ValueError(INVESTIGATE_GONE)
    old = await _replaceable(session_id, replace_id) if replace_id else None
    task_id = task.task_id if task is not None else None
    refused = old and await run_sync(store.task_mismatch, (old.get("duty") or {}).get("task_id"), task_id)
    if refused:
        raise ValueError(refused)  # Re-checked under the lock (store.replace).
    if old and data.get("action") != ACTION_WORK:
        # The executor stops the old row and creates its successor in one transaction.
        # (A duty always runs here; the same-worker check below explains a mismatch.)
        data = dict(data, worker_id=data.get("worker_id") or old["placement_device_id"])
    # Resolved once; the approved row carries it, so approval never recomputes it.
    zone = await run_sync(owner_zone, session_id)
    source = data.get("source")
    if (
        isinstance(source, dict) and source.get("kind") == "schedule"
        and source.get("daily_at") and not source.get("timezone")
    ):
        data = dict(data, source=dict(source, timezone=zone))
    row = await run_sync(
        prepare, session_id, data, _allow_stopped_connector=bool(move_id),
        _existing=bool(move_id),
    )
    target = row["worker_id"]
    if old and old["placement_device_id"] != await run_sync(watch_placement.canonical, target):
        raise ValueError(
            "A replacement runs on the same worker as the watch it replaces; leave worker_id"
            " out, or move the old watch first"
        )
    if watch_placement.local(target):
        label = await run_sync(connector_label, row)
    else:
        validated = await watch_placement.call(
            target, "validate", row=row, stopped_connector=bool(move_id)
        )
        label = validated.get("connector_label")  # None from an older peer: the exact id.
    worker_name = await run_sync(watch_placement.label, target)
    scope, words = await run_sync(
        confirmation_parts, row, worker_name, zone=zone, connector=label
    )
    if task is not None:
        scope, words = task.card(scope, words)
    elif move_id:
        scope = "Move this existing watch: " + scope
    elif old:
        scope = "Replace an existing watch with this: " + scope
        words = f"It replaces {_quote(old['description'])}. " + words
    # The prompt's headline is the scope alone, written here and never cut on
    # desktop or phone; the description adds the agent's words after it.
    sentence = f"{scope} {words}"

    async def broadcast(event: dict[str, Any]) -> None:
        pass  # permission_handler also broadcasts to the authenticated owner.

    # One id per approval: it names the new watch, so retrying a create or a
    # replace with it is a no-op rather than a second watch.
    request = str(uuid.uuid4())
    decision = await permission_handler.request_permission(
        request_id="watch-" + request,
        session_id=session_id,
        profile_id=row["agent_id"],
        # Not a tool the model can call: the prompt shows this host-written
        # title as its headline (permission-summary.ts, CONFIRM_WATCH).
        tool_name=CONFIRM_TOOL,
        tool_input=data,
        broadcast_func=broadcast,
        title=scope,
        display_name="Watch",
        description=sentence,
        skip_saved_rules=True,
        safety_check=True,
        assistant_confirm={"question": sentence, "action": sentence},
    )
    if not isinstance(decision, PermissionResultAllow):
        from app.core.owner_confirm import NOT_RUN_YET

        # A card parked because the owner sent another message stays open:
        # say so, so the agent waits instead of thinking it was refused.
        if getattr(decision, "message", None) == NOT_RUN_YET:
            raise PermissionError(NOT_RUN_YET)
        raise PermissionError("Watch not created: owner confirmation was not granted")
    # Grants and ownership may have changed while the owner was answering.
    row = await run_sync(
        prepare, session_id, dict(data, worker_id=target, source=row["source"]),
        _allow_stopped_connector=bool(move_id), _existing=bool(move_id),
    )
    if move_id:
        return {"watch": await watch_placement.move(move_id, target)}
    duty = row.pop("duty", None)
    done = "Watching " + row["description"] + "."
    if old:
        done = f"Replaced {_quote(old['description'])}: watching {row['description']}."
    if not watch_placement.local(target):
        # The executor re-checks that the old watch is still running, under its row lock.
        extra = {"replace_watch_id": replace_id} if replace_id else {}
        result = await watch_placement.call(
            target, "replace" if replace_id else "create", row=row, watch_id=request, **extra
        )
        return dict(result, confirmation=done)
    # Connector baselines are captured at approval, not on the first loop.
    cursor = {}
    if row["source"]["kind"] == "connector":
        _, cursor = await sources.poll(dict(row, cursor={}))
    device = await run_sync(watch_placement.canonical, watch_placement.assistant_id())
    link = task.link if task is not None else None
    wid = await run_sync(_create_local, row, duty, cursor, device, request, replace_id, link, task_id)
    return dict(watch=await run_sync(store.get, wid), confirmation=done)


def _create_local(
    row: dict[str, Any], duty: dict[str, Any] | None, cursor: dict[str, Any], device: str,
    watch_id: str, replace_id: str | None = None, link: Any = None, task_id: str | None = None,
) -> str:
    from app.db import agent_duties

    if replace_id:
        return store.replace(
            replace_id, watch_id=watch_id, duty=duty, link=link, task_id=task_id, **row, cursor=cursor,
            creating_device_id=device,
        )
    with get_db() as conn:  # The watch and its duty commit together.
        if duty is not None:
            # Re-checked under the agent's row lock, taken before any other
            # (owner_agents.retire's order): a retire that committed while the
            # owner was answering the card leaves no duty behind.
            agent_duties.lock_live_agent(conn, duty["agent_id"])
        wid = store.create(
            **row, cursor=cursor, creating_device_id=device, watch_id=watch_id, conn=conn,
        )
        if duty is not None:
            agent_duties.create(conn, wid, duty)
        if link is not None:
            link(conn, wid)
    return wid


async def _replaceable(session_id: str, watch_id: str) -> dict[str, Any]:
    from app.core import watch_placement

    await run_sync(owner_session, session_id)
    old = next((w for w in await watch_placement.rows() if w["id"] == watch_id), None)
    if not old or old.get("status") == "stopped":
        raise ValueError(store.REPLACE_GONE)
    return old


def metadata(watch: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
    """The provenance a watch run carries, rebuilt from durable rows on every check.

    Alert and investigate runs are read-only. A work run is not, but it is
    confined to its duty's capabilities (``permissions.capabilities``) and its
    own scratch folder (``session_modes.work_run_ceiling``). Both are copied
    here so ``assert_allowed`` refuses any run whose copy differs from the row.
    """
    meta = dict(
        version=1,
        kind="watch",
        watch_id=watch["id"],
        event_id=event["id"],
        read_only=True,
        deadline_at=str(event["deadline_at"]),
        permissions=watch["permissions"],
    )
    if watch.get("action") == ACTION_WORK:
        from app.core.session_modes import work_scratch_dir

        capabilities = (watch.get("permissions") or {}).get("capabilities")
        meta.update(
            read_only=False,
            action=ACTION_WORK,
            # Copied as stored; assert_allowed and the ceiling refuse a list
            # they cannot vouch for, so a bad row never widens anything.
            capabilities=list(capabilities) if isinstance(capabilities, list) else None,
            scratch_dir=str(work_scratch_dir(watch["id"])),
        )
    return meta


def assert_allowed(
    meta: dict[str, Any], session_id: str | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    work = isinstance(meta, dict) and meta.get("action") == ACTION_WORK
    if (
        not isinstance(meta, dict)
        or meta.get("kind") != "watch"
        # Only a work run's provenance may drop the read-only flag, and only
        # while it still equals the durable row's (checked below).
        or meta.get("read_only") is not (not work)
    ):
        raise ValueError("Invalid watch provenance")
    if work:
        from app.core.session_modes import work_run_ceiling

        if meta.get("delivery_device"):
            raise ValueError("Work runs run on their duty's worker; they are never delivered")
        # Unknown capabilities, mail with web.fetch, a missing scratch folder.
        work_run_ceiling(meta.get("capabilities"), meta.get("scratch_dir"))
    if meta.get("delivery_device"):
        from app.core.watch_delivery import assert_allowed as remote_allowed

        return remote_allowed(meta, session_id)
    watch = store.get(meta.get("watch_id"))
    if not watch or watch["status"] != "active":
        raise ValueError("Watch is paused or stopped")
    from app.core.owner_services import assistant_id

    if watch["owner"] != "admin" or watch["worker_id"] != assistant_id():
        raise ValueError("Watch owner or worker changed")
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT * FROM watch_events WHERE id=%s AND watch_id=%s",
            (meta.get("event_id"), watch["id"]),
        )
        event = store.parse(c.fetchone())
    if (
        not event
        or event["status"] not in ("admitted", "running")
        or meta != metadata(watch, event)
    ):
        raise ValueError("Watch event is no longer admitted")
    if work:
        from app.core.session_modes import work_session_id

        # Only in its own dedicated session, on the ``work`` route: refused
        # before the legacy live or action route could write a turn into the
        # creator's chat, and on the executor's cross-worker authorize call.
        # The session must carry the local marker the engine's creation path
        # writes for this watch and event; its id alone is never enough.
        marker = (
            store.work_session_marker(event["session_id"])
            if event.get("route") == ACTION_WORK
            and event["session_id"] == work_session_id(event["id"])
            else None
        )
        if not marker or (marker["watch_id"], marker["event_id"]) != (watch["id"], event["id"]):
            raise ValueError("Work runs run only in their own work session")
    if session_id and event["session_id"] != session_id:
        raise ValueError("Watch session does not match")
    # A work run's deadline only bounds how long its admission waits to start:
    # once its turn exists, run time is the owner's job time limit's alone
    # (``spending_limits.plan``), never a fixed one here.
    if store.at(event["deadline_at"]) <= store.now() and not (work and event.get("turn_id")):
        raise ValueError("Watch deadline expired")
    if not database.get_profile(watch["agent_id"]):
        raise ValueError("Watch is missing its agent")
    if session_id:
        session = owner_session(session_id)
        from app.core.owner_services import session_stopped
        from app.core.session_snooze import runs_work

        # A snooze defers the chat; it does not stop an admitted watch turn.
        if not runs_work(session) or session_stopped(session_id):
            raise ValueError("Watch delivery session was stopped or settled")
    if watch["source"]["kind"] == "connector":
        sources.connector_allowed(watch)
    return watch, event


def tool_surface(meta: dict[str, Any]) -> list[str] | None:
    if isinstance(meta, dict) and meta.get("kind") == "watch":
        if meta.get("action") == ACTION_WORK:
            from app.core.session_modes import work_tool_surface

            return work_tool_surface(meta)
        return sorted(READ_TOOLS.intersection((meta.get("permissions") or {}).get("tools", [])))
    return None


def panel_rows(owner: str = "admin") -> list[dict[str, Any]]:
    from app.db import agent_duties
    from app.db.agent_tasks import duty_rank

    rows = [row for row in store.list_watches(owner) if row.get("reason") != "Transferred"]
    duties = agent_duties.for_watches([r["id"] for r in rows if r["action"] == ACTION_WORK])
    # A task is listed once, by the duty that stands for it (app.core.agent_tasks).
    stands: dict[str, dict[str, Any]] = {}
    for row in rows:
        task_id = (duties.get(row["id"]) or {}).get("task_id")
        if task_id and (task_id not in stands or duty_rank(row) > duty_rank(stands[task_id])):
            stands[task_id] = row
    result = []
    for row in rows:
        task_id = (duties.get(row["id"]) or {}).get("task_id")
        if task_id and stands[task_id]["id"] != row["id"]:
            continue
        due = sources.next_due(row) if row["status"] == "active" else None
        # No per-watch budget or per-run cap: their legacy columns are not shown.
        extra = ({"duty": {k: v for k, v in duties[row["id"]].items() if k != "per_run_cap_usd"}}
                 if row["id"] in duties else {})
        row = {k: v for k, v in row.items() if k != "daily_budget_usd"}
        result.append(dict(
            row,
            kind="watch",
            what=f"Task: {row['description']}" if task_id else row["description"],
            can_pause=row["status"] == "active",
            can_stop=row["status"] != "stopped",
            next_check_at=due.isoformat() if due else None,
            **extra,
        ))
    return result


def tools(session_id: str) -> list[Any]:
    from app.mcp.inproc import tool
    from fluid.tools.inproc import InprocTool

    def wrap(value: Any) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": store.encode(value)}]}

    properties: dict[str, Any] = {
        "description": {
            "type": "string",
            "description": "What is checked, as a short phrase, e.g. 'the support inbox'.",
        },
        "worker_id": {"type": "string"},
        "move_watch_id": {"type": "string"},
        "replace_watch_id": {"type": "string"},
        "source": {"type": "object"},
        "filter": {"type": "object"},
        "action": {"type": "string", "enum": list(NEW_ACTIONS) if WORK_ACTION_ENABLED
                   else ["alert"]},
        "permissions": {"type": "object"},
        "ends_at": {"type": "string"},
    }
    work = ""
    if WORK_ACTION_ENABLED:
        from app.core.duty_capabilities import CAPABILITIES

        properties["duty"] = {"type": "object"}
        work = (
            " Action work runs a background duty and needs duty {instruction (up to"
            f" {INSTRUCTION_MAX} characters), model (haiku, sonnet, opus, fable or"
            " 'prov:<providerId>:<modelId>'), provider_id?, capabilities};"
            " capabilities are "
            + ", ".join(CAPABILITIES)
            + "; mail.*, calendar.read and drive.read cannot be combined with web.fetch, web.search or"
            " github.read. A duty stays on"
            " this worker. A morning brief is a duty with duty.kind 'brief' (one per agent;"
            " asking again replaces it) and source {kind:'schedule'}: daily_at defaults to the"
            " end of quiet hours, model to the drafting model; only when the owner asks."
            " Source google_mail {query?} (Gmail search, default 'in:inbox'; duties only, with"
            " mail.read) wakes the duty on new mail through Google's own servers; its event"
            " holds thread ids and a withheld count, never mail text. Text a Google duty read"
            " is removed from the app 30 days after its run: the run's work, its posts and"
            " finished actions. What you and the owner said in this conversation is not removed."
        )

    @tool(
        "CreateWatch",
        "Create a durable watch, defaulting to an available always-on worker. Override worker_id."
        " To move an existing watch, provide move_watch_id; the host confirms placement."
        " To change a watch, create its replacement with replace_watch_id: the old one stops"
        " only after the owner says yes. It asks one"
        " plain confirmation sentence; the owner must answer yes, even in bypass mode. Never invent"
        " a confirmed flag. No inference while polling. Source kinds:"
        " connector {connector_id,channel_id?};"
        " github {repo,resource:issues|pulls|ci}; session"
        " {state:stuck|waiting_on_owner|finished,session_id?,stuck_seconds?}; usage"
        " {metric:utilization|credit_remaining,threshold,provider_id?,window?,credit_field?};"
        " schedule {interval_seconds,starts_at?} or {daily_at:'HH:MM' 24-hour,timezone?} (IANA"
        " zone, default the owner's). Filter: contains, or exact event_type/state/number/branch/"
        "conclusion (CI failing on main: branch 'main', conclusion 'failure')."
        " Permissions tools are WebSearch/WebFetch only; omitted means event context only. Requests"
        " beyond scope require the owner in the resulting chat. A watch has no budget of its own:"
        " what it spends counts toward the owner's spending limit in Settings > Usage, which"
        " only the owner sets." + work,
        {
            "type": "object",
            "properties": properties,
            "required": ["description", "source"],
            "additionalProperties": False,
        },
    )
    async def create(args: Any) -> dict[str, Any]:
        try:
            return wrap(await create_from_conversation(session_id, args))
        except (ValueError, PermissionError) as exc:
            return dict(wrap(str(exc)), is_error=True)

    @tool(
        "ListWatches",
        "List the owner watches, including paused/stopped rows, costs and reasons. While a"
        " worker is not answering, its rows may be stale (last cached) or missing.",
        {},
    )
    async def listing(args: Any) -> dict[str, Any]:
        await run_sync(owner_session, session_id)
        from app.core.watch_placement import PEER_LIST_TIMEOUT_SECONDS, rows

        # A tool result has no later poll to correct it. Keep the per-peer bound.
        return wrap(await rows(PEER_LIST_TIMEOUT_SECONDS, fresh=True))

    result = [create, listing]
    for name, status in [("PauseWatch", "paused"), ("StopWatch", "stopped")]:

        def build(name: str, status: str) -> InprocTool:
            @tool(
                name,
                "Pause or permanently stop an owner watch. Use the exact id from ListWatches.",
                {"watch_id": str},
            )
            async def change(args: dict[str, Any]) -> dict[str, Any]:
                await run_sync(owner_session, session_id)
                from app.core.watch_placement import change

                return wrap(await change(args["watch_id"], status))

            return change

        result.append(build(name, status))
    return result
