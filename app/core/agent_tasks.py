"""Tasks: work the owner's agent keeps going across many background runs (#2261, T1).

The owner says "work on X over the next few days and keep me posted"; the
agent calls ``AgentTask`` (action ``create``) and the owner confirms one card
naming what it will do, how often it checks in, its model, its per-run and
daily limits, the projects it may hand work to (perhaps none) and the budget
for those hand-offs. Creating or changing a task is recurring spend, so it
goes through the watch confirmation's own durable card
(``watches.create_from_conversation``), even in bypass, and the task's terms
are part of the card's headline, the text an Allow must echo
(``permission_handler.scope_was_shown``).

Each open task is scheduled by one hidden ``work`` duty on an interval
schedule; the task row and the duty's link (``agent_duties.task_id``) are
written in the duty's own transaction (:meth:`_Card.link`), so an approved
duty never exists without its task, nor a task without the card. The next run
lives only in the duty's cursor (``app.db.watches.set_next_at``). Pause,
resume and cancel act on that duty; a task's running, paused or stopped state
is its duty's (``app.db.agent_tasks``).

The title, goal and steps are the owner's words. A progress line is written
by a run and is untrusted: the note quotes it like any outside text.

For the run side (``t-runs``), all blocking: :func:`for_run`,
:func:`record_progress`, :func:`set_next_check`, :func:`complete`,
:func:`record_report` and :func:`claim_handoff`.
"""

from __future__ import annotations

import logging
import math
import uuid
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any

from app.db import agent_tasks as store
from app.db.async_database import run_sync

logger = logging.getLogger(__name__)

TOOL = "AgentTask"
TOOL_NAMES = (TOOL, f"mcp__builtins__{TOOL}")
ACTIONS = ("create", "change", "pause", "resume", "cancel", "list")
TITLE_MAX = 80
STEPS_MAX = 12
STEP_MAX = 120
PROJECTS_MAX = 5
#: Hand-offs to project sessions per task (owner decision, phase 5).
HANDOFFS_MAX = 3
HANDOFF_BUDGET_MAX = 50.0
#: How often a task may check in: the bounds ``set_next_at`` clamps to.
EVERY_MIN_MINUTES = 15
EVERY_MAX_MINUTES = 7 * 24 * 60
DEFAULT_PER_RUN_USD = 0.5
DEFAULT_DAILY_USD = 1.0
#: The Tasks section of the turn note: rows shown, and the bytes of each part.
NOTE_ROWS = 5
NOTE_TITLE_BYTES = 40
NOTE_PROGRESS_BYTES = 60
#: The duty's watch status words, as a task's state (``state``).
PAUSED_BY_OWNER = "Paused by the owner"
_FIELDS = {"action", "task_id", "title", "goal", "steps", "every_minutes", "model", "provider_id",
           "per_run_cap_usd", "daily_budget_usd", "capabilities", "projects", "max_handoffs",
           "handoff_budget_usd"}
_TERMS = ("title", "goal", "steps", "every_minutes", "model", "provider_id", "per_run_cap_usd",
          "daily_budget_usd", "capabilities", "projects", "max_handoffs", "handoff_budget_usd")


def _money(amount: float) -> str:
    return f"${amount:,.2f}"


def _quote(value: Any) -> str:
    from app.core.watches import _quote as quote

    return quote(value)


# ---------------------------------------------------------------------------
# Validation (blocking: models and projects are read from their tables)
# ---------------------------------------------------------------------------

def _text(field: str, value: Any, limit: int, *, newlines: bool = False) -> str:
    from app.core.watch_sources import printable

    text = value.strip() if isinstance(value, str) else ""
    if not newlines:
        text = " ".join(text.split())
    if not text or len(text) > limit or not printable(text, newlines=newlines):
        raise ValueError(f"{field} must be 1-{limit} printable characters")
    return text


def _amount(field: str, value: Any, low: float, high: float) -> float:
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or not low <= value <= high):
        raise ValueError(f"{field} must be between {_money(low)} and {_money(high)}")
    return float(value)


def _whole(field: str, value: Any, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{field} must be a whole number from {low} to {high}")
    return value


def _steps(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > STEPS_MAX:
        raise ValueError(f"steps must be a list of at most {STEPS_MAX} short steps")
    return [_text("each step", step, STEP_MAX) for step in value]


def _projects(value: Any) -> list[dict[str, str]]:
    """Registered projects by id, name or checkout path, as StartSession resolves them."""
    from app.core.session_orchestration import _resolve_project

    if value is None:
        return []
    if not isinstance(value, list) or len(value) > PROJECTS_MAX:
        raise ValueError(f"projects must be a list of at most {PROJECTS_MAX} project names or ids")
    found: dict[str, dict[str, str]] = {}
    for name in value:
        row = _resolve_project(name)
        found[row["id"]] = {"id": row["id"], "name": str(row.get("name") or row["id"])}
    return sorted(found.values(), key=lambda p: (p["name"].casefold(), p["id"]))


def clean(args: dict[str, Any], agent: dict[str, Any],
          current: dict[str, Any] | None = None) -> dict[str, Any]:
    """The task's whole terms: ``args`` over ``current`` (a change) or defaults.

    Model, limits and capabilities are validated again by ``prepare_duty``
    when the card is raised and when it is approved; here they get defaults
    and the task's own bounds.
    """
    unknown = set(args) - _FIELDS
    if unknown:
        raise ValueError("AgentTask takes " + ", ".join(sorted(_FIELDS)))
    base = dict(current or {})
    terms: dict[str, Any] = {}
    terms["title"] = _text("title", args.get("title", base.get("title")), TITLE_MAX)
    from app.core.watches import INSTRUCTION_MAX

    terms["goal"] = _text("goal", args.get("goal", base.get("goal")), INSTRUCTION_MAX, newlines=True)
    terms["steps"] = _steps(args.get("steps", base.get("steps")))
    every = args.get("every_minutes", base.get("every_minutes"))
    if every is None:
        raise ValueError("every_minutes is required: how often the task checks in")
    terms["every_minutes"] = _whole("every_minutes", every, EVERY_MIN_MINUTES, EVERY_MAX_MINUTES)
    model = args.get("model", base.get("model")) or agent.get("draft_model")
    if not model:
        raise ValueError("model is required: your agent has no drafting model to default to")
    terms["model"] = model
    # A change keeps the duty's provider unless it names a model or provider anew.
    provider = args.get("provider_id", None if "model" in args else base.get("provider_id"))
    if provider:
        terms["provider_id"] = provider
    terms["per_run_cap_usd"] = args.get("per_run_cap_usd", base.get("per_run_cap_usd", DEFAULT_PER_RUN_USD))
    terms["daily_budget_usd"] = args.get("daily_budget_usd",
                                         base.get("daily_budget_usd", DEFAULT_DAILY_USD))
    terms["capabilities"] = args.get("capabilities", base.get("capabilities", []))
    if "projects" in args:
        terms["projects"] = _projects(args["projects"])
    else:
        terms["projects"] = list(base.get("projects") or [])
    if terms["projects"]:
        terms["max_handoffs"] = _whole(
            "max_handoffs", args.get("max_handoffs", base.get("max_handoffs") or HANDOFFS_MAX),
            1, HANDOFFS_MAX)
        budget = args.get("handoff_budget_usd", base.get("handoff_budget_usd") or None)
        if budget is None:
            raise ValueError("handoff_budget_usd is required when the task may hand work to projects")
        terms["handoff_budget_usd"] = _amount("handoff_budget_usd", budget, 0.25, HANDOFF_BUDGET_MAX)
    else:
        if args.get("max_handoffs") or args.get("handoff_budget_usd"):
            raise ValueError("max_handoffs and handoff_budget_usd go with projects; name the projects")
        terms["max_handoffs"], terms["handoff_budget_usd"] = 0, 0.0
    return terms


def watch_data(terms: dict[str, Any], *, starts_at: str | None = None) -> dict[str, Any]:
    """What ``create_from_conversation`` validates and shows: the hidden duty."""
    source: dict[str, Any] = {"kind": "schedule", "interval_seconds": terms["every_minutes"] * 60}
    if starts_at:
        source["starts_at"] = starts_at
    duty = {"instruction": terms["goal"], "model": terms["model"],
            "capabilities": terms["capabilities"], "per_run_cap_usd": terms["per_run_cap_usd"]}
    if terms.get("provider_id"):
        duty["provider_id"] = terms["provider_id"]
    return {"description": terms["title"], "source": source, "action": "work",
            "daily_budget_usd": terms["daily_budget_usd"], "duty": duty}


def handoff_sentence(terms: dict[str, Any]) -> str:
    """The card's hand-off terms, in the host's words."""
    projects = terms.get("projects") or []
    if not projects:
        return "It may not hand work to any project."
    names = [_quote(p["name"]) for p in projects]
    listed = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    count = terms["max_handoffs"]
    return (f"It may hand work to the project{'s' if len(names) > 1 else ''} {listed}, in Ask mode,"
            f" at most {count} time{'s' if count != 1 else ''} and up to"
            f" {_money(terms['handoff_budget_usd'])} in all for that work, apart from the daily limit.")


# ---------------------------------------------------------------------------
# The owner's card and the one transaction
# ---------------------------------------------------------------------------

class _Card:
    """What a task adds to the watch confirmation (``create_from_conversation``'s ``task``)."""

    def __init__(self, task_id: str, agent_id: str, terms: dict[str, Any],
                 old: dict[str, Any] | None = None, replaces: str | None = None) -> None:
        self.task_id, self.agent_id, self.terms = task_id, agent_id, terms
        self.old, self.replaces = old, replaces

    def card(self, scope: str, words: str) -> tuple[str, str]:
        """The task's headline (the scope an Allow echoes) and the owner's words."""
        scope = scope.replace(", run a duty on ", ", work on this task on ", 1)
        lead = (f"Change the task {_quote(self.old['title'])} to this: " if self.old
                else "Start a task: ")
        scope = f"{lead}{scope} {handoff_sentence(self.terms)}"
        steps = self.terms["steps"]
        if steps:
            words += " Its steps: " + "; ".join(
                f"{n}. {_quote(step)}" for n, step in enumerate(steps, 1)) + "."
        return scope, words

    def link(self, conn: Any, watch_id: str) -> None:
        """Write the task and link its duty, inside the duty's transaction.

        The agent's row is already locked (``lock_live_agent``), so two
        creates or changes of one agent's tasks run one after the other.
        Raises (rolling the duty back with it) on a duplicate title, a task
        that ended or is scheduled already, or a duty that did not insert.
        """
        key = store.title_key(self.terms["title"])
        same = store.open_titled(conn, self.agent_id, key, other_than=self.task_id)
        if same:
            raise ValueError(f"A task called {_quote(self.terms['title'])} is already open"
                             f" (id {same}); change that one instead")
        if self.old is None:
            store.insert(conn, self.task_id, self.agent_id, self.terms)
        else:
            task = store.lock(conn, self.task_id)
            if not task or task["status"] != store.OPEN:
                raise ValueError("The task ended while the owner was answering; nothing changed")
            # A task is never scheduled twice: the duty this replaces is
            # stopped by now, and no other may still be live.
            if store.live_duties(conn, self.task_id):
                raise ValueError("The task is already scheduled by another duty; nothing changed")
            store.update_terms(conn, self.task_id, self.terms)
        store.link_duty(conn, self.task_id, watch_id)


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

def _agent_for(session_id: str) -> dict[str, Any]:
    from app.core.owner_agent import local_active
    from app.core.watches import owner_session

    owner_session(session_id)
    agent = local_active()
    if not agent or agent.get("conversation_session_id") != session_id:
        raise PermissionError("AgentTask works only in the agent's own conversation")
    return agent


def state(task: dict[str, Any], watch: dict[str, Any] | None) -> str:
    """``active``, ``paused``, ``stopped``, ``done`` or ``cancelled``: an open
    task is in its duty's state. The one place this is decided."""
    if task["status"] != store.OPEN:
        return task["status"]
    if not watch or watch.get("status") == "stopped":
        return "stopped"
    return str(watch.get("status") or "active")


def _next_run(watch: dict[str, Any] | None) -> datetime | None:
    from app.core import watch_sources

    if not watch or watch.get("status") != "active":
        return None
    try:
        return watch_sources.next_due(watch)
    except Exception:  # noqa: BLE001 - an odd row still lists
        return None


def _terms_of(task: dict[str, Any], watch: dict[str, Any], duty: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": task["title"], "goal": task["goal"], "steps": task.get("steps") or [],
        "every_minutes": int((watch.get("source") or {}).get("interval_seconds") or 0) // 60,
        "model": duty.get("model"), "provider_id": duty.get("provider_id"),
        "per_run_cap_usd": float(duty.get("per_run_cap_usd") or 0),
        "daily_budget_usd": float(watch.get("daily_budget_usd") or 0),
        "capabilities": list((watch.get("permissions") or {}).get("capabilities") or []),
        "projects": task.get("projects") or [], "max_handoffs": int(task.get("max_handoffs") or 0),
        "handoff_budget_usd": float(task.get("handoff_budget_usd") or 0),
    }


def view(task: dict[str, Any], found: tuple[dict[str, Any], dict[str, Any]] | None) -> dict[str, Any]:
    watch, duty = found if found else (None, {})
    due = _next_run(watch)
    out = {
        "task_id": task["id"], "title": task["title"], "goal": task["goal"],
        "status": state(task, watch), "steps": task.get("steps") or [], "step": task.get("step") or 0,
        "last_progress": task.get("progress"), "progress_at": _iso(task.get("progress_at")),
        "next_run_at": due.isoformat() if due else None,
        "projects": [p.get("name") for p in task.get("projects") or []],
        "handoffs_used": task.get("handoffs") or 0, "max_handoffs": task.get("max_handoffs") or 0,
        "handoff_budget_usd": task.get("handoff_budget_usd") or 0,
        "handoff_spent_usd": round(float(task.get("handoff_cost_usd") or 0), 4),
    }
    if watch:
        terms = _terms_of(task, watch, duty)
        out.update({key: terms[key] for key in ("every_minutes", "model", "per_run_cap_usd",
                                                "daily_budget_usd", "capabilities")},
                   watch_id=watch["id"],
                   reason=watch.get("reason") if watch.get("status") != "active" else None)
    if task["status"] != store.OPEN:
        out["reason"] = task.get("reason")
    return out


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else (str(value) if value else None)


def _open_task(agent: dict[str, Any], task_id: Any) -> dict[str, Any]:
    task = store.get(task_id) if isinstance(task_id, str) and task_id else None
    if not task or task["agent_id"] != agent["id"]:
        raise ValueError(f"No task with id {task_id!r}; AgentTask list shows them")
    if task["status"] != store.OPEN:
        raise ValueError(f"The task {_quote(task['title'])} is {task['status']} already")
    return task


def listing(session_id: str) -> dict[str, Any]:
    agent = _agent_for(session_id)
    # Open tasks first, then the latest ended ones, newest first.
    tasks = store.for_agent(agent["id"]) + store.latest_ended(agent["id"], 10)
    duties = store.duties_for([t["id"] for t in tasks])
    return {"tasks": [view(t, duties.get(t["id"])) for t in tasks]}


# ---------------------------------------------------------------------------
# The turn note's Tasks section (rows built here; agent_state places them)
# ---------------------------------------------------------------------------

def note_section(agent: dict[str, Any], now: datetime, tz: tzinfo, today: date) -> Any:
    """The Tasks section: at most :data:`NOTE_ROWS` rows of about 140 bytes.

    Each row: id, title, state, step k/n, next run, the last progress line.
    The title is the owner's and the progress line a run's: both are quoted
    (``agent_state.quoted``), so neither can start a line or close the block.
    """
    from app.core.agent_state import _Section, _when, quoted

    tasks = store.for_agent(agent["id"])
    duties = store.duties_for([t["id"] for t in tasks])
    order = {"active": 0, "paused": 1, "stopped": 2}
    far = datetime.max.replace(tzinfo=UTC)

    def placed(task: dict[str, Any]) -> tuple[int, datetime, str]:
        watch = (duties.get(task["id"]) or (None, None))[0]
        return order.get(state(task, watch), 3), _next_run(watch) or far, task["id"]

    rows = []
    for task in sorted(tasks, key=placed)[:NOTE_ROWS]:
        watch = (duties.get(task["id"]) or (None, None))[0]
        status = state(task, watch)
        if status == "paused" and watch.get("reason") and watch["reason"] != PAUSED_BY_OWNER:
            status += f" ({quoted(watch['reason'], 40)})"
        parts = [f"- {task['id']} {quoted(task['title'], NOTE_TITLE_BYTES)} {status}"]
        steps = task.get("steps") or []
        if steps:
            parts.append(f"step {task.get('step') or 0}/{len(steps)}")
        due = _next_run(watch)
        if due:
            parts.append(f"next {_when(due, tz, today)}")
        line = " ".join(parts)
        if task.get("progress"):
            line += f"; last: {quoted(task['progress'], NOTE_PROGRESS_BYTES)}"
        rows.append(line)
    return _Section("Tasks", rows, "none", lambda n: f"- ...and {n} more; AgentTask list shows every one.",
                    total=max(store.count_open(agent["id"]), len(tasks)))


# ---------------------------------------------------------------------------
# Talking to it: create, change, pause, resume, cancel
# ---------------------------------------------------------------------------

def _title_free(agent_id: str, title: str, other_than: str | None = None) -> None:
    """Refuse, before any card, a title another open task has (``_Card.link``
    checks again under the lock)."""
    from app.db.base import get_db

    with get_db() as conn:
        same = store.open_titled(conn, agent_id, store.title_key(title), other_than=other_than)
    if same:
        raise ValueError(f"A task called {_quote(title)} is already open (id {same});"
                         " change that one instead")


def _prepare_create(session_id: str, args: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    agent = _agent_for(session_id)
    terms = clean(args, agent)
    _title_free(agent["id"], terms["title"])
    return agent, terms


async def create(session_id: str, args: dict[str, Any]) -> dict[str, Any]:
    from app.core.watches import create_from_conversation

    agent, terms = await run_sync(_prepare_create, session_id, args)
    task_id = "task-" + uuid.uuid4().hex[:10]
    card = _Card(task_id, agent["id"], terms)
    await create_from_conversation(session_id, watch_data(terms), task=card)
    found = await run_sync(store.duties_for, [task_id])
    task = await run_sync(store.get, task_id)
    return {"task": view(task, found.get(task_id)),
            "confirmation": f"Started the task {_quote(terms['title'])}."}


def _prepare_change(session_id: str, args: dict[str, Any]) -> dict[str, Any]:
    from app.core.watch_values import now

    agent = _agent_for(session_id)
    task = _open_task(agent, args.get("task_id"))
    found = store.duties_for([task["id"]]).get(task["id"])
    live = found and found[0]["status"] != "stopped"
    current = _terms_of(task, *found) if found else {
        "title": task["title"], "goal": task["goal"], "steps": task.get("steps") or [],
        "projects": task.get("projects") or []}
    terms = clean({k: v for k, v in args.items() if k not in ("action", "task_id")}, agent, current)
    if live and {k: terms.get(k) for k in _TERMS} == {k: current.get(k) for k in _TERMS}:
        raise ValueError("Nothing to change: those are already the task's terms")
    _title_free(agent["id"], terms["title"], other_than=task["id"])
    starts_at = None
    if live:
        due = _next_run(found[0])
        if due and due > now():
            starts_at = due.isoformat()  # A change keeps the time of the next run.
    return {"agent": agent, "task": task, "terms": terms, "starts_at": starts_at,
            "replaces": found[0]["id"] if live else None}


async def change(session_id: str, args: dict[str, Any]) -> dict[str, Any]:
    from app.core.watches import create_from_conversation

    plan = await run_sync(_prepare_change, session_id, args)
    task, terms = plan["task"], plan["terms"]
    data = watch_data(terms, starts_at=plan["starts_at"])
    if plan["replaces"]:
        data["replace_watch_id"] = plan["replaces"]
    card = _Card(task["id"], plan["agent"]["id"], terms, old=task, replaces=plan["replaces"])
    await create_from_conversation(session_id, data, task=card)
    found = await run_sync(store.duties_for, [task["id"]])
    fresh = await run_sync(store.get, task["id"])
    return {"task": view(fresh, found.get(task["id"])),
            "confirmation": f"Changed the task {_quote(terms['title'])}; it is active."}


def _set(session_id: str, args: dict[str, Any], action: str) -> dict[str, Any]:
    from app.core.watch_values import now
    from app.db import watches as watch_store

    agent = _agent_for(session_id)
    if set(args) - {"action", "task_id"}:
        raise ValueError(f"action {action} takes only task_id")
    task = _open_task(agent, args.get("task_id"))
    if action == "cancel":
        ended = store.end(task["id"], store.CANCELLED, "Cancelled by the owner")
        return {"task": view(ended, store.duties_for([task["id"]]).get(task["id"])),
                "confirmation": f"Cancelled the task {_quote(task['title'])}; its runs stopped."}
    found = store.duties_for([task["id"]]).get(task["id"])
    watch = found[0] if found else None
    status = state(task, watch)
    if status == "stopped":
        raise ValueError(f"The task {_quote(task['title'])} has no running duty (it was stopped);"
                         " change it to schedule it again, or cancel it")
    if action == "pause":
        if status == "paused":
            raise ValueError(f"The task {_quote(task['title'])} is paused already")
        watch_store.set_status(watch["id"], "admin", "paused", PAUSED_BY_OWNER)
        done = f"Paused the task {_quote(task['title'])}."
    else:
        if status == "active":
            raise ValueError(f"The task {_quote(task['title'])} is running already")
        # The next run first, while still paused, so reactivating never fires
        # a backlog of missed runs; a crash between the two leaves it paused.
        watch_store.set_next_at(watch["id"], now())
        watch_store.set_status(watch["id"], "admin", "active")
        done = f"Resumed the task {_quote(task['title'])}."
    fresh = store.get(task["id"])
    return {"task": view(fresh, store.duties_for([task["id"]]).get(task["id"])), "confirmation": done}


# ---------------------------------------------------------------------------
# For the run side (t-runs). All blocking.
# ---------------------------------------------------------------------------

def for_run(task_id: str) -> dict[str, Any] | None:
    """The task as a run's prompt needs it, or None when it does not exist.

    ``title``, ``goal`` and ``steps`` are the owner's; ``last_progress`` is an
    earlier run's text (untrusted). ``projects`` are those named at confirmation.
    """
    task = store.get(task_id)
    if not task:
        return None
    found = store.duties_for([task_id]).get(task_id)
    return {
        "task_id": task["id"], "agent_id": task["agent_id"], "title": task["title"],
        "goal": task["goal"], "status": state(task, found[0] if found else None),
        "steps": task.get("steps") or [], "step": task.get("step") or 0,
        "last_progress": task.get("progress"), "progress_at": _iso(task.get("progress_at")),
        "projects": task.get("projects") or [], "handoffs_used": task.get("handoffs") or 0,
        "max_handoffs": task.get("max_handoffs") or 0,
        "handoff_budget_usd": float(task.get("handoff_budget_usd") or 0),
        "handoff_spent_usd": float(task.get("handoff_cost_usd") or 0),
        "watch_id": found[0]["id"] if found else None,
    }


def record_progress(
    task_id: str, line: str, step: int | None = None, *, conn: Any = None,
) -> dict[str, Any] | None:
    """Store a run's progress line (one line, at most ``store.PROGRESS_MAX``
    characters) and, when given, the step it reached (clamped to the plan).
    None when the task is not open. ``conn``: the caller's transaction,
    neither committed nor rolled back here; the locks it takes and what a
    caller may hold: ``store.record_progress``."""
    text = " ".join(str(line or "").split())
    if not text:
        raise ValueError("A progress line needs text")
    if step is not None and (isinstance(step, bool) or not isinstance(step, int)):
        raise ValueError("step must be a whole number")
    return store.record_progress(task_id, text, step, conn=conn)


def set_next_check(task_id: str, minutes: int | float, *, conn: Any = None) -> datetime | None:
    """Set when the task's duty runs next: ``minutes`` from now, clamped to
    15 minutes .. 7 days (``watches.set_next_at``). The time set, or None
    when the task is not open or has no live duty.

    ``conn``: the caller's transaction, neither committed nor rolled back here.
    Locks the agent's row first, then the task's, then its duty's watch row
    (``app.db.agent_tasks``' one lock order). ``conn`` precondition: the caller
    holds no task, duty or watch row lock of this agent unless it took the
    agent's row lock first (documented, not detected)."""
    from contextlib import nullcontext

    from app.core.watch_values import now
    from app.db import watches as watch_store
    from app.db.base import get_db

    if isinstance(minutes, bool) or not isinstance(minutes, (int, float)):
        raise ValueError("minutes must be a number")
    # Clamped before the timedelta (a huge value would overflow it); the store
    # clamps the time again, to 15 minutes .. 7 days from its own now.
    if isinstance(minutes, float) and math.isnan(minutes):
        minutes = 0.0
    minutes = float(min(max(minutes, 0), EVERY_MAX_MINUTES))  # Exact for any int, and inf.
    with nullcontext(conn) if conn is not None else get_db() as conn:
        store.lock_agent_of(conn, task_id)  # First: a change holds it, then the watch, then the task.
        task = store.lock(conn, task_id)
        if not task or task["status"] != store.OPEN:
            return None
        live = store.live_duties(conn, task_id)
        if not live:
            return None
        return watch_store.set_next_at(live[0], now() + timedelta(minutes=minutes), conn=conn)


def complete(task_id: str, *, conn: Any = None) -> dict[str, Any] | None:
    """Mark the task done and stop its duty in the same transaction.
    ``conn``: the caller's transaction, neither committed nor rolled back
    here; the locks it takes and what a caller may hold: ``store.end``."""
    return store.end(task_id, store.DONE, "Task done", conn=conn)


def record_report(
    task_id: str, text: str, *, cost_usd: float = 0.0, conn: Any = None, own: bool = False,
) -> dict[str, Any] | None:
    """A handed-off session reported back (``own``: the app's own line about
    the chat, shown without the chat-report prefix): its cost goes to the task's hand-off
    budget (never the agent's daily cap), its text becomes the progress line,
    and the task runs again as soon as the clamp allows. None, recording
    nothing, when the task is not open.

    ``conn``: the caller's transaction (with the receipt that dedupes a report
    delivered twice): the report and the next run are written on it, neither
    committed nor rolled back here. Locks the agent's row first, then the
    task's, then its duty's watch row (``app.db.agent_tasks``' one lock
    order). ``conn`` precondition: the caller holds no task, duty or watch row
    lock of this agent unless it took the agent's row lock first."""
    from contextlib import nullcontext

    from app.db.base import get_db

    line = " ".join(str(text or "").split())
    cost = float(cost_usd) if isinstance(cost_usd, (int, float)) and math.isfinite(cost_usd) else 0.0
    with nullcontext(conn) if conn is not None else get_db() as conn:
        prefix = "" if own else "Report from a project session: "
        task = store.record_report(task_id, prefix + line if line else None, cost, conn=conn)
        if task is not None:
            set_next_check(task_id, 0, conn=conn)
    return task


def claim_handoff(task_id: str, project_id: str, *, conn: Any = None) -> dict[str, Any]:
    """Count one hand-off. Raises ValueError, counting nothing, unless the
    agent is live, the task is open and its duty active, the project was named
    at confirmation and the count and budget allow it. ``conn``: the caller's
    transaction, neither committed nor rolled back here; the locks it takes and
    what a caller may already hold: ``store.claim_handoff``."""
    return store.claim_handoff(task_id, project_id, conn=conn)


# ---------------------------------------------------------------------------
# Tool surface
# ---------------------------------------------------------------------------

def widen_access(access: Any, config: Any, *, session_mode: Any, proactive: Any = None) -> Any:
    """``access`` plus ``AgentTask`` on the agent conversation's code lane.

    Callers pass it only for the agent's own conversation, after
    ``agent_settings.widen_access``, whose rules it shares. A turn a watch
    started never holds it, on any lane; a turn that keeps the chat ceiling
    (a chat app's) is not widened, so a task is created or changed only from
    a turn the owner typed in the app.
    """
    from app.core.agent_settings import widen_access as widen

    if proactive is None and session_mode != "code":
        return access
    return widen(access, config, agent_conversation=True, proactive=proactive, names=TOOL_NAMES)


def tools(session_id: str | None) -> list[Any]:
    """The ``AgentTask`` tool for the agent's own conversation; [] elsewhere."""
    from app.core.agent_settings import is_agent_conversation

    if not is_agent_conversation(session_id):
        return []
    from app.db.watches import encode
    from app.mcp.inproc import tool

    def wrap(value: Any) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": encode(value)}]}

    @tool(
        TOOL,
        "Tasks are work you keep going over several background runs, for example 'work on X over"
        " the next few days and keep me posted'. action create needs title (up to 80"
        " characters), goal (the owner's instruction) and every_minutes (how often it checks in,"
        f" {EVERY_MIN_MINUTES}-{EVERY_MAX_MINUTES}); optional steps (up to {STEPS_MAX} short"
        " ones), model (default: your drafting model), provider_id, per_run_cap_usd"
        f" (default {_money(DEFAULT_PER_RUN_USD)}), daily_budget_usd (default"
        f" {_money(DEFAULT_DAILY_USD)}), capabilities (as a duty's), projects it may hand work to"
        f" (names or ids; then handoff_budget_usd and max_handoffs, at most {HANDOFFS_MAX}). The"
        " owner confirms a card with these terms, even in bypass mode, and the call waits for the"
        " answer. action change takes task_id and only the terms that change, on a new card."
        " pause, resume and cancel take task_id. list shows every task. Restate the task in one"
        " sentence before creating it, and report the result in one sentence.",
        {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": list(ACTIONS)},
                "task_id": {"type": "string"},
                "title": {"type": "string"},
                "goal": {"type": "string"},
                "steps": {"type": "array", "items": {"type": "string"}},
                "every_minutes": {"type": "integer"},
                "model": {"type": "string"},
                "provider_id": {"type": "string"},
                "per_run_cap_usd": {"type": "number"},
                "daily_budget_usd": {"type": "number"},
                "capabilities": {"type": "array", "items": {"type": "string"}},
                "projects": {"type": "array", "items": {"type": "string"}},
                "max_handoffs": {"type": "integer"},
                "handoff_budget_usd": {"type": "number"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    )
    async def agent_task(args: Any) -> dict[str, Any]:
        data = dict(args or {})
        action = data.get("action")
        try:
            if action == "list":
                if set(data) - {"action"}:
                    raise ValueError("action list takes no other fields")
                return wrap(await run_sync(listing, str(session_id)))
            if action == "create":
                if "task_id" in data:
                    raise ValueError("action create makes a new task; use change for task_id")
                data.pop("action")
                return wrap(await create(str(session_id), data))
            if action == "change":
                return wrap(await change(str(session_id), data))
            if action in ("pause", "resume", "cancel"):
                return wrap(await run_sync(_set, str(session_id), data, action))
            raise ValueError("action must be one of " + ", ".join(ACTIONS))
        except (ValueError, PermissionError) as exc:
            return dict(wrap(str(exc)), is_error=True)

    return [agent_task]
