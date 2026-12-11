"""A task hands work to a project chat, and that chat reports back to the task (#2261 T5).

Two ways a project chat becomes a task's hand-off, and both pass through
:func:`bind`, in the transaction that creates the chat:

* A task's background run cannot start chats. It calls
  ``PrepareAction(kind="session.start", {project, prompt, model})``; the owner
  sees the project, the whole prompt and the model on a card, and only after
  they approve does :class:`SessionStartExecutor` start the chat.
* The owner's agent conversation calls ``StartSession`` with a ``task_id``
  (``session_orchestration._queue``). This is the one exception to "a project
  chat starts only after the owner approved its card": it is allowed only on
  a turn the owner typed in that conversation (:func:`check_start`), so the
  owner asked for it in his own words; a peer's message, a run or event text
  cannot use it.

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
task. A message the owner queued in that chat while the hand-off ran does not
hold the report back (:func:`report_before_queued`).

The hand-off's own work is its first turn and what continued it, up to the
first turn that began other work there (:func:`own_turns`). That one test
decides what is charged to the task, what the budget stops and what is
reported: a turn the owner starts in that chat later is his own.

Money: a hand-off chat's spend is not counted in the agent's daily cap (which
holds only duty runs). It is charged to the task's hand-off budget
(``agent_tasks.handoff_cost_usd``) from what ``usage_log`` booked for the
hand-off's own turns, on every limit-loop pass and with each report
(:func:`enforce_budgets`). Every budget check reads one figure, :func:`_spend`:
what is charged, plus what the hand-offs' own turns booked and is not charged
yet, plus the live unbooked cost of each running own turn's current attempt.
It is checked at admission (a new hand-off in :func:`admit_spend`, just before
the transaction that binds it, and a turn that continues one in
:func:`refuse_turn`, at the turn start every turn passes) and
by every limit-loop pass, which stops all of the task's running hand-off turns
once it reaches the budget; the task's progress line then says so. There is
no reservation: a turn already running can go over the budget by what it
spends between two passes. The owner's own spending limits apply to these
chats as to any other.

A message the owner steers into a running hand-off turn joins that turn, so
it is the hand-off's work (the owner directing it): the task pays for it and
it is reported to the task.

Ending the task (cancelled or done) does not interrupt a hand-off turn already
running; the cap applies to it until it settles. A turn that would continue
the hand-off after that is refused at the turn start; the owner's own turns in
that chat run as before. A chat that can still do the task's work is not
moved to another worker (:func:`refuse_move`): the binding stays here.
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
#: Why ``PrepareAction(kind="session.start")`` is refused before any card
#: exists outside a task's background run (in the conversation, or in an
#: ordinary duty's run): only a task's run binds the action to its task (the
#: app-written ``watch_id``), so such a card would be refused at the executor
#: after the owner approved it.
START_REFUSAL = ("A coding session in a project can only be started by the task's own"
                 " background run; nothing was prepared.")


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
    Both callers check the task's spend with :func:`admit_spend` just before
    this transaction.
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
        raise ValueError("A task's chat starts this way only on a message the owner typed here;"
                         " otherwise a coding session can only be started by the task's own"
                         " background run. Nothing was started.")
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
    admit_spend(task)
    return task


def admit_spend(task: dict[str, Any]) -> None:
    """ValueError, starting nothing, when the task's spend (:func:`_spend`) has
    reached its hand-off budget. Blocking.

    Called just before the transaction that starts a hand-off (not inside it:
    its reads use their own connections). The task row lock is not needed for
    it: a new hand-off adds no spend, so two approvals at once read the same
    figure, and the count they race for is taken under that lock
    (``claim_handoff``). Spend that running turns add after this read is the
    overshoot the limit pass bounds."""
    from app.db import task_runs

    spent, _running = _spend(task, task_runs.for_task(task["id"]))
    if spent >= float(task.get("handoff_budget_usd") or 0):
        raise ValueError(_over_budget(task, spent) + "; nothing was started.")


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
    try:
        admit_spend(task)
    except ValueError as exc:
        text = str(exc).rstrip(".")
        raise _Refused(text[:1].lower() + text[1:] + ".") from None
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


def refuse_move(session_id: str) -> None:
    """Move boundary (``network.handoff._begin``, which every move and
    resume-here of a chat passes): a chat that can still do work for a task
    stays on the worker that meters and stops it. Blocking.

    Its task is open, or it has ended and a pending wake would carry the
    work on elsewhere (here the turn start refuses it). The move itself waits
    for no running turn already (``_idle``)."""
    from app.db import agent_tasks as task_store
    from app.db import task_runs, wakeups

    handoff = task_runs.handoff(session_id)
    if not handoff:
        return
    task = task_store.get(handoff["task_id"])
    if (task and task["status"] == task_store.OPEN) or wakeups.get_session_wakeups(session_id):
        name = f"the task {_quote(task.get('title'))}" if task else "a task"
        raise ValueError(f"This chat is doing work for {name}; it can be moved once that work"
                         " has finished or the task has ended.")


# ---------------------------------------------------------------------------
# Reports and money
# ---------------------------------------------------------------------------

def _continues(session_id: str, start_turn_id: str, turn: dict[str, Any]) -> bool:
    """Whether ``turn`` is the hand-off's first turn or continues it."""
    from app.core import session_orchestration as so
    from app.db import turns

    if turns.logical_source(turn) in turns.HUMAN_INPUT_SOURCES:
        return False  # The owner's message, even one that resumed the hand-off's own row.
    if turn["id"] == start_turn_id:
        return True
    origin = so._origin_turn(session_id, turn)
    return origin is None or origin["id"] == start_turn_id


def own_turns(session_id: str, start_turn_id: str | None) -> list[dict[str, Any]]:
    """The hand-off's own work: its first turn and the turns that continued it,
    in order, up to the first turn that began other work in that chat (a
    message the owner typed or queued there, another chat's message). Blocking.

    The one test for what is charged to the task, what the budget stops and
    what is reported to it. An absorbed message's receipt (a steer into the
    running turn) is skipped, not an end: the origin lookup that decides a
    continuation skips it by the same rule (``session_orchestration.absorbed``),
    so the two cannot disagree about what continues the hand-off."""
    from app.core.session_orchestration import absorbed
    from app.db import turns
    from app.db.base import get_db

    if not start_turn_id:
        return []
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT * FROM turns WHERE session_id=%s AND position >="
                  " (SELECT position FROM turns WHERE id=%s AND session_id=%s) ORDER BY position",
                  (session_id, start_turn_id, session_id))
        rows = turns._rows(c.fetchall())
    own = []
    for turn in rows:
        if absorbed(turn):
            continue
        if not _continues(session_id, start_turn_id, turn):
            break
        own.append(turn)
    return own


def _own_ids(session_id: str, start_turn_id: str | None) -> list[str]:
    return [turn["id"] for turn in own_turns(session_id, start_turn_id)]


def _locked(conn: Any, session_id: str) -> dict[str, Any] | None:
    """The hand-off's row, locked after its agent's (the order the task store
    takes: agent, then task, so ``record_report`` never waits behind it)."""
    from app.db import agent_tasks as task_store
    from app.db import task_runs

    found = task_runs.handoff(session_id, conn)
    if not found:
        return None
    task_store.lock_agent(conn, found["agent_id"])
    return task_runs.handoff(session_id, conn, lock=True)


def _charge(conn: Any, handoff: dict[str, Any], own: list[str], line: str | None = None, *,
            reported_turn_id: str | None = None, stopped: bool = False) -> dict[str, Any] | None:
    """Charge the newly booked spend of the hand-off's ``own`` turns (and
    ``line``) to its task, in ``conn``.

    The receipt (``counted_usd``, ``reported_turn_id``) is written in the
    same transaction, so a crash neither drops nor doubles a cost. An ended
    task records nothing more, so its hand-off's later spend stays uncounted
    and :func:`_spend` keeps adding it: the cap still holds that work."""
    from app.core import agent_tasks
    from app.db import agent_tasks as task_store
    from app.db import task_runs

    booked = sum(task_runs.booked_usd(handoff["session_id"], own, conn).values())
    counted = float(handoff.get("counted_usd") or 0)
    delta = max(0.0, booked - counted)
    if line:
        task = agent_tasks.record_report(handoff["task_id"], line, cost_usd=delta, conn=conn)
    elif delta > 0:
        task = task_store.record_report(handoff["task_id"], None, delta, conn=conn)
    else:
        task = None
    if task is not None or delta == 0:
        counted = max(booked, counted)
    task_runs.set_counted(conn, handoff["session_id"], counted,
                          reported_turn_id=reported_turn_id, stopped=stopped)
    return task


def _report(session_id: str, settled: dict[str, Any], outcome: str) -> dict[str, Any] | None:
    """Record a settled hand-off chat's report on its task, once. Blocking.

    Only the hand-off's own work (:func:`own_turns`); a turn the owner
    started in that chat later is theirs and is not reported. Returns what
    to show on the task's card, or None."""
    from app.core import session_orchestration as so
    from app.db import task_runs
    from app.db.base import transaction

    handoff = task_runs.handoff(session_id)
    if not handoff:
        return None
    own = _own_ids(session_id, handoff.get("start_turn_id"))
    if settled["id"] not in own:
        return None
    status, report, _needs = so._turn_report(session_id, settled["id"], outcome,
                                             handoff["start_turn_id"])
    project = _project_name(handoff["project_id"])
    # Untrusted text: the next run reads it only inside its framed task block.
    line = so.defang_harness_markers(f"{project} chat {status}: {' '.join(report.split())}")
    with transaction() as conn:
        locked = _locked(conn, session_id)
        if not locked or locked.get("reported_turn_id") == settled["id"]:
            return None  # Delivered before: its receipt is here.
        if locked.get("stopped_at") is not None and outcome == "aborted":
            # Stopped at the budget: the card keeps saying why, not "interrupted".
            line = None
        task = _charge(conn, locked, own, line, reported_turn_id=settled["id"])
    if line is None:
        return None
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


async def report_before_queued(session_id: str, settled: dict[str, Any], outcome: str,
                               front: dict[str, Any]) -> None:
    """Queue-drain hook: a settled hand-off turn's report goes to its task now
    when the queued turn about to start (``front``) is not the hand-off's own
    work, such as a message the owner queued in that chat while it ran.

    The settlement hook runs only once nothing is queued, so without this
    the report would wait behind the owner's turn and then be skipped as
    not the hand-off's. A queued continuation of the hand-off is waited for:
    its own settlement reports. Delivered once (``reported_turn_id``)."""
    from app.db import task_runs

    if outcome not in ("completed", "aborted"):
        return
    try:
        handoff = await run_sync(task_runs.handoff, session_id)
        if not handoff:
            return
        own = await run_sync(_own_ids, session_id, handoff.get("start_turn_id"))
        if settled["id"] in own and front["id"] not in own:
            await route_report(session_id, settled, outcome)
    except Exception:  # noqa: BLE001 - the queue drains regardless; a report is not worth a stall
        logger.exception("Report of hand-off chat %s before its queued turn failed", session_id)


#: Turn states whose current attempt may still be spending.
_LIVE = ("running", "interrupting", "draining")


def _unbooked(session_id: str, turn: dict[str, Any]) -> float:
    """What the turn's current attempt has cost so far and not booked. Blocking.

    Per attempt: the settlement key names the attempt
    (``query_persistence.usage_settlement_key``), so an earlier attempt's
    booking on the same turn id does not hide a resumed attempt's live
    spend, and a booked attempt is not counted twice."""
    from app.core.query_persistence import usage_settlement_key
    from app.core.spending_limits import _in_flight
    from app.db.base import get_db

    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT 1 FROM usage_log WHERE session_id=%s AND settlement_key=%s LIMIT 1",
                  (session_id, usage_settlement_key(session_id, turn)))
        if c.fetchone():
            return 0.0
        return _in_flight(c, {session_id: None}, [turn])


def _spend(task: dict[str, Any], handoffs: list[dict[str, Any]]) -> tuple[float, list[tuple[str, str]]]:
    """The task's spend on project work, the one figure every budget check
    reads, and its hand-offs' running own turns ``(session, turn)``. Blocking.

    What is charged to the task, plus what each hand-off's own turns have
    booked beyond what is charged, plus the live unbooked cost of each live
    own turn's current attempt (:func:`_unbooked`). ``handoffs``: all of the
    task's, read after any charge (their ``counted_usd`` is what is charged).
    """
    from app.db import task_runs

    spent = float(task.get("handoff_cost_usd") or 0)
    running: list[tuple[str, str]] = []
    for handoff in handoffs:
        sid = handoff["session_id"]
        own = own_turns(sid, handoff.get("start_turn_id"))
        booked = sum(task_runs.booked_usd(sid, [turn["id"] for turn in own]).values())
        spent += max(0.0, booked - float(handoff.get("counted_usd") or 0))
        for turn in own:
            if turn["state"] in _LIVE:
                spent += _unbooked(sid, turn)
            if turn["state"] == "running":
                running.append((sid, turn["id"]))
    return spent, running


def _over_budget(task: dict[str, Any], spent: float) -> str:
    return (f"The task {_quote(task.get('title'))} has used its"
            f" ${float(task.get('handoff_budget_usd') or 0):,.2f} budget for project work"
            f" (${spent:,.2f} so far, counting work still running)")


def _budget_pass() -> list[tuple[str, str, float]]:
    """Charge every open hand-off's newly booked spend to its task, then the
    running hand-off turns to stop: all of a task's, once its spend
    (:func:`_spend`) reaches its budget. Blocking.

    A hand-off whose stop is recorded is checked again like any other, so a
    stop that did not take is retried while its turn runs. Turns are only
    stopped here, between passes they run: one already running can go over
    the budget by what it spends until the next pass (no reservation).

    An ended task's hand-off is checked too while its chat still runs
    (``task_runs.open_handoffs``): ending the task does not lift the cap on
    work already running, nor interrupt it while under the cap."""
    from app.db import agent_tasks as task_store
    from app.db import task_runs
    from app.db.base import transaction

    by_task: dict[str, list[dict[str, Any]]] = {}
    for handoff in task_runs.open_handoffs():
        by_task.setdefault(handoff["task_id"], []).append(handoff)
    stops: list[tuple[str, str, float]] = []
    for task_id, handoffs in by_task.items():
        for handoff in handoffs:
            sid = handoff["session_id"]
            own = own_turns(sid, handoff.get("start_turn_id"))
            with transaction() as conn:
                locked = _locked(conn, sid)
                if locked:
                    _charge(conn, locked, [turn["id"] for turn in own])
        task = task_store.get(task_id)
        if not task:
            continue
        spent, running = _spend(task, task_runs.for_task(task_id))
        budget = float(task["handoff_budget_usd"] or 0)
        if running and spent >= budget:
            stops += [(sid, tid, budget) for sid, tid in running]
    return stops


def _turn_refusal(session_id: str, turn: dict[str, Any]) -> tuple[str, float | None] | None:
    """Why ``turn``, about to start, may not: it continues a task's hand-off
    and the task has ended (budget None), or its spend (:func:`_spend`) has
    reached its budget. Blocking.

    A turn the owner started in that chat is his own and is never refused
    here (:func:`_continues`)."""
    from app.db import agent_tasks as task_store
    from app.db import task_runs

    handoff = task_runs.handoff(session_id)
    if not handoff or not handoff.get("start_turn_id") \
            or not _continues(session_id, handoff["start_turn_id"], turn):
        return None
    task = task_store.get(handoff["task_id"])
    if not task or task["status"] != task_store.OPEN:
        name = f"The task {_quote(task.get('title'))}" if task else "The task this chat was working for"
        return (f"{name} has ended, so this chat's work for it does not go on.", None)
    spent, _running = _spend(task, task_runs.for_task(task["id"]))
    budget = float(task["handoff_budget_usd"] or 0)
    if spent < budget:
        return None
    return (_over_budget(task, spent) + ", so this chat's work for the task does not go on.", budget)


async def refuse_turn(session_id: str, turn: dict[str, Any] | None) -> str | None:
    """Turn-start check (``query_engine``, where every model turn starts): the
    refusal to show when ``turn`` continues a task's hand-off whose budget is
    used up (the task's card then says the chat was stopped) or whose task
    has ended, else None.

    A turn already running is stopped by :func:`enforce_budgets` instead (at
    the budget only; ending the task does not interrupt it); this keeps a new
    or resumed turn of that work from starting. Fails open, as the
    owner's other turn-start limits do: a failed read starts the turn and the
    next limit pass stops it."""
    from app.db import task_runs

    if not turn:
        return None
    try:
        if not await run_sync(task_runs.handoff, session_id):
            return None
        refusal = await run_sync(_turn_refusal, session_id, turn)
        if refusal is None:
            return None
        text, budget = refusal
        if budget is not None:
            update = await run_sync(_record_stop, session_id, budget)
            if update:
                await run_sync(_show, update)
        return text
    except Exception:  # noqa: BLE001 - fail open; the limit pass still stops the turn
        logger.exception("Hand-off budget check for chat %s failed", session_id)
        return None


def _record_stop(session_id: str, budget: float) -> dict[str, Any] | None:
    """After a stop took: charge the chat's booked spend and say so on the
    task's card, once per hand-off. Blocking."""
    from app.db import task_runs
    from app.db.base import transaction

    handoff = task_runs.handoff(session_id)
    if not handoff or handoff.get("stopped_at") is not None:
        return None
    own = _own_ids(session_id, handoff.get("start_turn_id"))
    line = (f"Stopped the {_project_name(handoff['project_id'])} chat: it reached the task's"
            f" ${budget:,.2f} budget for project work.")
    with transaction() as conn:
        locked = _locked(conn, session_id)
        if not locked or locked.get("stopped_at") is not None:
            return None
        task = _charge(conn, locked, own, line, stopped=True)
    if task is None:
        return None
    return {"agent_id": task["agent_id"], "task_id": task["id"], "line": task.get("progress") or line}


async def enforce_budgets() -> None:
    """Charge hand-off spend to its tasks and stop work over a task's budget.

    The stop is recorded (and shown) only once the interrupt took; one that
    failed records nothing, and the next pass tries again."""
    from app.core import turn_manager

    for sid, turn_id, budget in await run_sync(_budget_pass):
        try:
            row = await turn_manager.interrupt_async(sid, "stop", turn_id=turn_id, source="watch")
        except Exception:  # noqa: BLE001 - the next pass tries again
            logger.exception("Could not stop hand-off chat %s", sid)
            continue
        if not row or row.get("state") == "running":
            continue  # Not stopped (it ended on its own, or the flip did not take).
        logger.info("Hand-off chat %s stopped at its task's budget", sid)
        update = await run_sync(_record_stop, sid, budget)
        if update:
            await run_sync(_show, update)


register()
