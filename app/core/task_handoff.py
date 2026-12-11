"""A task hands work to a project chat, and that chat reports back to the task (#2261 T5).

Two ways a project chat becomes a task's hand-off, and both pass through
:func:`bind`, in the transaction that creates the chat:

* A task's background run cannot start chats. It calls
  ``PrepareAction(kind="session.start", {project, prompt, model})``; the owner
  sees the project, the whole prompt and the model on a card, and only after
  they approve does :class:`SessionStartExecutor` start the chat.
* The owner's agent conversation calls ``StartSession`` with a ``task_id``
  (``session_orchestration._queue``).

:func:`bind` is the one place every hand-off passes through. In the chat's own
transaction it counts the hand-off against the task (``agent_tasks.
claim_handoff``: only a project the owner named when confirming the task, at
most ``max_handoffs``, while the hand-off budget lasts; the task row lock makes
two approvals at once count one after the other), sets the chat to Ask mode
with Ask as its durable ceiling (``sessions.permission_ceiling``, which caps
every later turn's mode, so a sender in bypass still starts an Ask chat), and
writes the ``task_handoffs`` row. A refusal rolls the chat back with it.

Report routing (:func:`route_report`) finds a settled chat's task only in that
app-written row. The report becomes the task's progress line (untrusted data,
which the next run reads inside its framed task block) and brings the next run
forward; it never starts a turn in the agent conversation or reaches another
task.

Money: a hand-off chat's spend is not counted in the agent's daily cap (which
holds only duty runs). It is charged to the task's hand-off budget
(``agent_tasks.handoff_cost_usd``) from what ``usage_log`` booked for the chat,
on every limit-loop pass and with each report (:func:`enforce_budgets`). When
the charged spend plus the running turn's live cost reaches the budget, the
chat's running hand-off work is stopped and the task's progress line says so;
no further hand-off is counted (``claim_handoff`` refuses a spent budget). The
owner's own spending limits apply to these chats as to any other.
"""

from __future__ import annotations

import logging
from typing import Any, Literal
from uuid import NAMESPACE_URL, uuid5

from app.db.async_database import run_sync

logger = logging.getLogger(__name__)

KIND = "session.start"
PROVIDER = "app"
PROMPT_MAX = 8000
#: The permission mode every hand-off chat runs in, and its durable ceiling.
ASK = "default"
_PAYLOAD_KEYS = {"project", "prompt", "model"}


def handoff_session_id(action_id: str) -> str:
    """The one chat an approved action can start: retries land on the same id."""
    return str(uuid5(NAMESPACE_URL, "ai-shuffle:task-handoff:" + str(action_id)))


def _quote(value: Any) -> str:
    return "“" + " ".join(str(value or "").split())[:80] + "”"


def _names(projects: list[dict[str, Any]]) -> str:
    names = [_quote(p.get("name") or p.get("id")) for p in projects]
    if not names:
        return "none"
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


# ---------------------------------------------------------------------------
# The one bind point
# ---------------------------------------------------------------------------

def bind(conn: Any, *, session_id: str, task_id: str, project_id: str, action_id: str | None,
         start_turn_id: str | None) -> dict[str, Any]:
    """Make ``session_id`` a hand-off of ``task_id``, in the chat's transaction.

    Counts the hand-off (ValueError, writing nothing, when the task refuses
    it), forces Ask mode and the Ask ceiling on the chat row, and writes the
    ``task_handoffs`` row. Returns the task as counted. Lock order: the agent,
    the task and its duty (``claim_handoff``), then the chat row it updates.
    """
    from app.core import agent_tasks
    from app.db import task_runs

    task = agent_tasks.claim_handoff(task_id, project_id, conn=conn)
    c = conn.cursor()
    c.execute("UPDATE sessions SET permission_mode=%s, permission_ceiling=%s WHERE id=%s"
              " RETURNING permission_mode, permission_ceiling", (ASK, ASK, session_id))
    row = c.fetchone()
    if not row or row["permission_mode"] != ASK or row["permission_ceiling"] != ASK:
        raise ValueError("The project chat could not be set to Ask mode; nothing was started")
    task_runs.insert_handoff(conn, session_id=session_id, task_id=task_id, agent_id=task["agent_id"],
                             project_id=project_id, action_id=action_id, start_turn_id=start_turn_id)
    return task


def handoff_note(task: dict[str, Any]) -> str:
    """What a hand-off chat is told on its first turn (system prompt append)."""
    return ("# Your task\nThe owner's agent started this chat for its task "
            f"{_quote(task.get('title'))}, with a prompt the owner approved. It runs in Ask mode."
            " When you finish, end with a short report of what you did and what is left: that"
            " last message is sent back to the task.")


# ---------------------------------------------------------------------------
# StartSession(task_id) from the agent conversation
# ---------------------------------------------------------------------------

def check_start(sender_id: str, task_id: Any, project_id: str | None, remote: bool) -> dict[str, Any]:
    """The open task a conversation StartSession names, or ValueError. Blocking.

    Only the agent's own conversation, only on a turn the owner typed there
    (this start skips the approval card, so a peer's message or event text
    must not be able to make one: those go through
    ``PrepareAction(kind="session.start")``), only a start in a named project
    on this worker, only the agent's own open task naming that project. The
    count and budget are checked again in the chat's transaction (:func:`bind`).
    """
    from app.core.agent_settings import is_agent_conversation
    from app.core.owner_agent import local_active
    from app.db import agent_tasks as task_store
    from app.db import turns

    if not isinstance(task_id, str) or not task_id.strip() or len(task_id) > 100:
        raise ValueError("task_id must be the id of one of your open tasks")
    if not is_agent_conversation(sender_id):
        raise ValueError("task_id works only in your agent conversation; nothing was started.")
    if not turns.person_entered(turns.get_live_turn(sender_id)):
        raise ValueError("A task's chat starts this way only on a message the owner typed here; for"
                         " anything else, prepare it with PrepareAction(kind=\"session.start\") so the"
                         " owner approves its card. Nothing was started.")
    if remote or not project_id:
        raise ValueError("A task's chat starts in one of the task's projects on this worker: pass"
                         " project and omit worker; nothing was started.")
    agent = local_active()
    task = task_store.get(task_id.strip())
    if not agent or not task or task["agent_id"] != agent["id"] or task["status"] != task_store.OPEN:
        raise ValueError(f"No open task has the id {task_id.strip()!r}; nothing was started.")
    projects = task.get("projects") or []
    if project_id not in {p.get("id") for p in projects}:
        raise ValueError(f"The task {_quote(task['title'])} may hand work only to {_names(projects)};"
                         " nothing was started.")
    return task


# ---------------------------------------------------------------------------
# The session.start executor
# ---------------------------------------------------------------------------

def _named_by_open_task(project_id: str) -> bool:
    """Whether any open task of this worker's agent names ``project_id``. Blocking."""
    from app.core.owner_agent import local_active
    from app.db import agent_tasks as task_store

    agent = local_active()
    if not agent:
        return False
    return any(project_id in {p.get("id") for p in task.get("projects") or []}
               for task in task_store.for_agent(agent["id"]))


def _prepare(payload: dict[str, Any]) -> dict[str, Any]:
    """The stored payload: the project as registered, the prompt, the model's id. Blocking."""
    from app.core import model_override
    from app.core.owner_agent import local_active
    from app.core.session_orchestration import _resolve_project

    if not isinstance(payload, dict) or set(payload) - _PAYLOAD_KEYS or "project" not in payload \
            or "prompt" not in payload:
        raise ValueError("session.start takes project, prompt and model (optional)")
    project = _resolve_project(payload["project"])
    prompt = payload["prompt"]
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > PROMPT_MAX:
        raise ValueError(f"prompt must be the chat's instructions, at most {PROMPT_MAX} characters")
    if not _named_by_open_task(project["id"]):
        raise ValueError(f"No open task may hand work to the project {_quote(project.get('name'))};"
                         " only projects the owner named when confirming a task can be used.")
    model = payload.get("model")
    if model is None:
        model = (local_active() or {}).get("draft_model")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("model is required: which model the project chat runs on")
    choice = model_override.resolve(model.strip(), None, runs_here=True)
    return {"project": {"id": project["id"], "name": str(project.get("name") or project["id"])},
            "prompt": prompt.strip(), "model": choice.model}


def card(payload: dict[str, Any]) -> dict[str, Any]:
    """What the approval card shows: the project, the whole prompt and the model."""
    from app.core import model_override

    return {"type": KIND, "project": dict(payload.get("project") or {}),
            "prompt": payload.get("prompt"), "model": payload.get("model"),
            "model_label": model_override.label(payload.get("model"))}


class _Refused(Exception):
    """The start is refused; the sentence reads after "Not started: "."""


def _task_for(action: dict[str, Any]) -> dict[str, Any]:
    """The task the action's run works on, from the app-written ``watch_id``."""
    from app.db import agent_duties
    from app.db import agent_tasks as task_store

    duty = agent_duties.get(action["watch_id"]) if action.get("watch_id") else None
    task = task_store.get(duty["task_id"]) if duty and duty.get("task_id") else None
    if task is None or task["agent_id"] != action.get("agent_id"):
        raise _Refused("only a task's background run can hand work to a project chat.")
    return task


def _start(action: dict[str, Any]) -> dict[str, Any]:
    """Start the approved chat, once. Blocking; :class:`_Refused` says why not."""
    from app.core import session_orchestration as so
    from app.db import owner_agents, sessions, turns
    from app.db.base import transaction

    sid = handoff_session_id(action["id"])
    if sessions.get_session(sid):
        return {"session_id": sid, "already": True}
    payload = action["payload"]
    project = payload["project"]
    task = _task_for(action)
    projects = task.get("projects") or []
    if project["id"] not in {p.get("id") for p in projects}:
        # The exact check: named by THIS task when the owner confirmed it.
        raise _Refused(f"the task {_quote(task['title'])} may not hand work to the project"
                       f" {_quote(project.get('name'))}; the owner named only {_names(projects)}"
                       " when confirming it.")
    agent = owner_agents.get(task["agent_id"]) or {}
    sender = sessions.get_session(agent.get("conversation_session_id") or "")
    if not sender:
        raise _Refused("the agent's conversation is gone.")
    plan = {"model": payload["model"], "provider_id": _provider_of(payload["model"])}
    # Framed as the conversation's StartSession frames its prompt: a message
    # from the agent's conversation, the text the owner approved on the card.
    text = so.defang_harness_markers(payload["prompt"])
    turn_payload = {"orchestration_sender": sender["id"], "orchestration_depth": 1,
                    "peer_message_content": text, "peer_sender_label": sender.get("title") or sender["id"],
                    "task_handoff": task["id"]}
    run, overrides = so._started_chat_run(sender, {}, plan=plan, payload=turn_payload)
    overrides = {key: value for key, value in overrides.items() if key != "permission_mode"}
    overrides["system_prompt_append"] = handoff_note(task)
    checkout = so._start_checkout({"project_v2_id": project["id"], "profile_id": sender["profile_id"]},
                                  sid, named_project=True)
    title = f"{task['title'][:60]}: {project.get('name') or project['id']}"[:160]
    try:
        with so._UnusedCheckout(checkout) as unused, transaction() as conn:
            target, overrides = so._create_started_chat(
                conn, sender, new_id=sid, title=title, run=run, overrides=overrides,
                started_mode=ASK, checkout=checkout, principal=so._principal(sender["id"]),
                workspace={"project_v2_id": project["id"]}, mode=None,
                note=so._checkout_note(checkout) if checkout is not None else None)
            turn = turns.enqueue_turn(
                sid, "agent_message", prompt=so._peer_prompt(sender["id"], text),
                profile_id=target["profile_id"], overrides=overrides, payload=turn_payload,
                command_id="task-handoff:" + action["id"], _conn=conn)
            bind(conn, session_id=sid, task_id=task["id"], project_id=project["id"],
                 action_id=action["id"], start_turn_id=turn["id"])
            if checkout is not None:
                unused.kept = True
    except ValueError as exc:
        text = str(exc).rstrip(".")
        raise _Refused(text[:1].lower() + text[1:] + ".") from None
    logger.info("Task %s handed work to project %s in chat %s", task["id"], project["id"], sid)
    return {"session_id": sid, "turn_id": turn["id"], "project_id": project["id"]}


def _provider_of(model: str) -> str | None:
    from app.core.query_options import decode_provider_model

    decoded = decode_provider_model(model)
    return decoded[0] if decoded else None


class SessionStartExecutor:
    """Performs ``session.start`` for a task's run, after the owner approved its card."""

    editable: tuple[str, ...] = ()  # The owner approves the prompt as shown, or skips.

    async def prepare(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await run_sync(_prepare, payload)

    def card(self, payload: dict[str, Any]) -> dict[str, Any]:
        return card(payload)

    async def execute(self, action: dict[str, Any], token: str) -> dict[str, Any]:
        from app.core.agent_actions import ActionFailed

        try:
            result = await run_sync(_start, action)
        except _Refused as exc:
            raise ActionFailed(str(exc)) from None
        if not result.get("already"):
            from app.core import turn_scheduler

            turn_scheduler.kick(result["session_id"])
            try:
                from app.core.sync_engine import sync_engine
                from app.db import sessions

                row = await run_sync(sessions.get_session, result["session_id"])
                await sync_engine.broadcast_user_session_created(
                    row.get("api_user_id") or "admin", row["id"])
            except Exception:  # noqa: BLE001 - the sidebar refetches on its next load
                logger.warning("Hand-off chat started, but the sidebar broadcast failed", exc_info=True)
        return result

    async def probe(self, action: dict[str, Any]) -> Literal["sent", "absent", "unknown"]:
        """Started when its chat exists; never "absent", so it is never started twice."""
        from app.db import sessions

        found = await run_sync(sessions.get_session, handoff_session_id(action["id"]))
        return "sent" if found else "unknown"


_EXECUTOR = SessionStartExecutor()


def register() -> None:
    """Register the executor (idempotent). Called on import and by the limit loop."""
    from app.core import agent_actions

    if agent_actions.EXECUTORS.get((KIND, PROVIDER)) is not _EXECUTOR:
        agent_actions.register(KIND, PROVIDER, _EXECUTOR)


# ---------------------------------------------------------------------------
# Reports and money
# ---------------------------------------------------------------------------

def _charge(conn: Any, handoff: dict[str, Any], line: str | None = None, *,
            reported_turn_id: str | None = None, stopped: bool = False) -> dict[str, Any] | None:
    """Charge the chat's newly booked spend (and ``line``) to its task, in ``conn``.

    The receipt (``counted_usd``, ``reported_turn_id``) is written in the
    same transaction, so a crash neither drops nor doubles a cost."""
    from app.core import agent_tasks
    from app.db import agent_tasks as task_store
    from app.db import task_runs

    booked = task_runs.booked_usd(handoff["session_id"], conn)
    delta = max(0.0, booked - float(handoff.get("counted_usd") or 0))
    if line:
        task = agent_tasks.record_report(handoff["task_id"], line, cost_usd=delta, conn=conn)
    elif delta > 0:
        task = task_store.record_report(handoff["task_id"], None, delta, conn=conn)
    else:
        task = None
    task_runs.set_counted(conn, handoff["session_id"], max(booked, float(handoff.get("counted_usd") or 0)),
                          reported_turn_id=reported_turn_id, stopped=stopped)
    return task


def _report(session_id: str, settled: dict[str, Any], outcome: str) -> dict[str, Any] | None:
    """Record a settled hand-off chat's report on its task, once. Blocking.

    Only the work the hand-off started (its first turn and what continued
    it); a turn the owner typed into that chat later is theirs and is not
    reported. Returns what to show on the task's card, or None."""
    from app.core import session_orchestration as so
    from app.db import task_runs
    from app.db.base import transaction

    handoff = task_runs.handoff(session_id)
    origin = so._origin_turn(session_id, settled)
    if not handoff or not origin or origin["id"] != handoff.get("start_turn_id"):
        return None
    status, report, _needs = so._turn_report(session_id, settled["id"], outcome, origin["id"])
    project = _project_name(handoff["project_id"])
    # Untrusted text: the next run reads it only inside its framed task block.
    line = so.defang_harness_markers(f"{project} chat {status}: {' '.join(report.split())}")
    with transaction() as conn:
        locked = task_runs.handoff(session_id, conn, lock=True)
        if locked.get("reported_turn_id") == settled["id"]:
            return None  # Delivered before: its receipt is here.
        task = _charge(conn, locked, line, reported_turn_id=settled["id"])
    if task is None:
        logger.info("Report of hand-off chat %s not recorded: its task is not open", session_id)
        return None
    return {"agent_id": task["agent_id"], "task_id": task["id"], "line": task.get("progress") or line}


def _project_name(project_id: str) -> str:
    from app.db import projects_v2

    try:
        row = projects_v2.get_project_v2(project_id)
    except Exception:  # noqa: BLE001 - a label only
        row = None
    return str((row or {}).get("name") or project_id)[:80]


def _show(update: dict[str, Any]) -> None:
    """Show a report on the task's progress card (no phone alert). Blocking."""
    from app.core import agent_poster, agent_tasks

    task = agent_tasks.for_run(update["task_id"]) or {}
    try:
        agent_poster.upsert_progress(update["agent_id"], update["task_id"], update["line"],
                                     watch_id=task.get("watch_id"))
    except ValueError as exc:
        logger.info("Task %s report not shown: %s", update["task_id"], exc)


async def route_report(session_id: str, settled: dict[str, Any], outcome: str) -> bool:
    """Settlement hook: True when ``session_id`` is a task's hand-off.

    Its report then goes to the task (never a turn in the agent
    conversation); the caller sends nothing else."""
    from app.db import task_runs

    if not await run_sync(task_runs.handoff, session_id):
        return False
    if outcome in ("completed", "aborted"):
        update = await run_sync(_report, session_id, settled, outcome)
        if update:
            await run_sync(_show, update)
            from app.core.watch_manager import watch_manager

            watch_manager.notify()
    return True


def _live_turn(session_id: str) -> dict[str, Any] | None:
    from app.db.base import get_db, row_to_dict

    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT * FROM turns WHERE session_id=%s AND state='running'"
                  " ORDER BY position DESC LIMIT 1", (session_id,))
        return row_to_dict(c.fetchone())


def _budget_pass() -> tuple[list[tuple[str, str]], list[dict[str, Any]]]:
    """Charge every open hand-off's new spend; the running hand-off turns to stop
    (over the task's budget) and the card lines to show. Blocking."""
    from app.core.spending_limits import turn_spend
    from app.db import agent_tasks as task_store
    from app.db import task_runs, turns
    from app.db.base import transaction

    stops: list[tuple[str, str]] = []
    shows: list[dict[str, Any]] = []
    for handoff in task_runs.open_handoffs():
        sid = handoff["session_id"]
        with transaction() as conn:
            locked = task_runs.handoff(sid, conn, lock=True)
            if locked:
                _charge(conn, locked)
        task = task_store.get(handoff["task_id"])
        if not task or task["status"] != task_store.OPEN:
            continue
        live = _live_turn(sid)
        # Only the hand-off's own work is stopped, never a turn the owner typed there.
        if not live or turns.logical_source(live) in ("user", "queue"):
            continue
        spent = float(task["handoff_cost_usd"] or 0) + turn_spend(sid, live["id"])
        budget = float(task["handoff_budget_usd"] or 0)
        if spent < budget:
            continue
        stops.append((sid, live["id"]))
        if handoff.get("stopped_at") is None:
            line = (f"Stopped the {_project_name(handoff['project_id'])} chat: it reached the task's"
                    f" ${budget:,.2f} budget for project work.")
            with transaction() as conn:
                locked = task_runs.handoff(sid, conn, lock=True)
                if locked and locked.get("stopped_at") is None:
                    task = _charge(conn, locked, line, stopped=True)
                    if task:
                        shows.append({"agent_id": task["agent_id"], "task_id": task["id"],
                                      "line": task.get("progress") or line})
    return stops, shows


async def enforce_budgets() -> None:
    """Charge hand-off spend to its tasks and stop work over a task's budget."""
    from app.core import turn_manager

    stops, shows = await run_sync(_budget_pass)
    for update in shows:
        await run_sync(_show, update)
    for sid, turn_id in stops:
        try:
            await turn_manager.interrupt_async(sid, "stop", turn_id=turn_id, source="watch")
            logger.info("Hand-off chat %s stopped at its task's budget", sid)
        except Exception:  # noqa: BLE001 - the next pass tries again
            logger.exception("Could not stop hand-off chat %s", sid)


register()
