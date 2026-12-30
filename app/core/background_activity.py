"""What a chat's running agents are doing, and when they last did something.

A long wait and a lost one look the same from outside. The newest transcript
event of each running agent tells them apart: every model message, tool call
and tool result is one. The running-tasks list shows the time; the chat's own
model gets both (TaskList, TaskGet and the park watchdog's check-in).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

#: What the worker running an agent last answered about it (``task-status``).
#: Asked again every minute, so it is not kept across a restart.
_remote: dict[str, dict[str, Any]] = {}

_DOING_CHARS = 160
#: The input field that says most about a call, best first.
_TELLING_INPUTS = ("description", "command", "file_path", "path", "pattern", "query", "url", "label", "title")


def _doing(event_type: str, payload: dict[str, Any]) -> str:
    if event_type == "tool.use":
        given = payload.get("input") if isinstance(payload.get("input"), dict) else {}
        detail = next((given[k] for k in _TELLING_INPUTS if isinstance(given.get(k), str) and given[k].strip()), "")
        text = f"{payload.get('name') or 'tool'}: {detail}" if detail else str(payload.get("name") or "tool")
    else:
        # What an agent writes last says best what it does next.
        text = " ".join(str(payload.get("content") or "").split())
        return text if len(text) <= _DOING_CHARS else "…" + text[1 - _DOING_CHARS:]
    text = " ".join(text.split())
    return text if len(text) <= _DOING_CHARS else text[:_DOING_CHARS - 1] + "…"


def _newer(local: str | None, remote: str | None) -> bool:
    """Whether the remote answer is the newer of the two: the local copy of an
    agent running on another worker may lag behind, or be all there is."""
    return remote is not None and (local is None or _instant(remote) > _instant(local))


def remote_idle_beyond(worker_id: str, seconds: float) -> bool:
    """Whether the worker running this agent said it did nothing for that long.

    False while nothing was said: an earlier release sends no activity.
    """
    entry = _remote.get(worker_id)
    return entry is not None and datetime.now(timezone.utc).timestamp() - _instant(entry["last_active"]) > seconds


def agent_activity(worker_ids: Iterable[str]) -> dict[str, dict[str, str]]:
    """``{worker session id: {"last_active": ISO time, "doing": last step}}``.

    An agent running on another worker is described by that worker's last
    answer or by its copied transcript, whichever is newer. One nothing is
    known about is absent. Blocking DB reads.
    """
    from app.db.background_tasks import latest_worker_steps
    from app.db.session_events import newest_event_times

    ids = sorted({str(i) for i in worker_ids if i})
    times, steps = newest_event_times(ids), latest_worker_steps(ids)
    found: dict[str, dict[str, str]] = {}
    for worker_id in ids:
        answer = _remote.get(worker_id)
        if answer and _newer(times.get(worker_id), answer["last_active"]):
            found[worker_id] = {k: v for k, v in answer.items() if k != "waiting"}
        elif worker_id in times:
            found[worker_id] = {"last_active": times[worker_id]}
            doing = _doing(*steps[worker_id]) if worker_id in steps else ""
            if doing:
                found[worker_id]["doing"] = doing
    return found


def waiting_agents(worker_ids: Iterable[str]) -> set[str]:
    """Those of these agents whose turn ended to wait for work of their own.

    A command, an agent or a timer they started wakes them, so their silence
    is expected. That work must still exist: the parked marker alone can
    outlive a lost wake. The worker running an agent checks that and says so in
    its answer to the worker that sent it there. Only that worker asks, so a
    copy of the chat elsewhere shows the published state, as the sidebar does.
    Blocking DB reads.
    """
    from app.db.background_tasks import sessions_with_live_work
    from app.db.remote_tasks import tracked_dispatches
    from app.network import runners, session_runtime

    ids = sorted({str(i) for i in worker_ids if i})
    if not ids:
        return set()
    here = session_runtime.owned_states(runners.own_device_id(), session_ids=ids)
    waiting = sessions_with_live_work([i for i in ids if here.get(i) == "parked"])
    elsewhere = [i for i in ids if i not in here]
    if not elsewhere:
        return waiting
    waiting.update(i for i in elsewhere if _remote.get(i, {}).get("waiting"))
    # An earlier release answers without saying: not a reason to trust the marker.
    asked = {row["worker_session_id"] for row in tracked_dispatches()} | set(_remote)
    published = session_runtime.for_sessions([i for i in elsewhere if i not in asked])
    waiting.update(i for i, row in published.items() if row["state"] == "parked")
    return waiting


def activity_answer(worker_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
    """:func:`agent_activity` for another worker: an age, as clocks differ."""
    now = datetime.now(timezone.utc).timestamp()
    activity = agent_activity(worker_ids)
    waiting = waiting_agents(activity)
    return {
        worker_id: {"idle_seconds": max(0, int(now - _instant(entry["last_active"]))),
                    "doing": entry.get("doing", ""), "waiting": worker_id in waiting}
        for worker_id, entry in activity.items()
    }


def note_remote(worker_id: str, answer: Any) -> None:
    """Keep what the worker running this agent said about it. Never raises."""
    idle = answer.get("idle_seconds") if isinstance(answer, dict) else None
    if type(idle) is not int or not 0 <= idle <= 10 ** 8:
        return
    entry: dict[str, Any] = {
        "last_active": (datetime.now(timezone.utc) - timedelta(seconds=idle)).isoformat(),
        # Absent from an earlier release: nothing is known to wait.
        "waiting": answer.get("waiting") is True}
    doing = answer.get("doing")
    if isinstance(doing, str) and doing.strip():
        entry["doing"] = " ".join(doing.split())[:_DOING_CHARS]
    _remote[worker_id] = entry


def forget_remote(keep: Iterable[str]) -> None:
    """Drop the answers about agents that are no longer tracked."""
    kept = set(keep)
    for worker_id in [i for i in _remote if i not in kept]:
        del _remote[worker_id]


def idle_text(stamp: str) -> str:
    """How long ago ``stamp`` was, in words."""
    minutes = max(0, int(datetime.now(timezone.utc).timestamp() - _instant(stamp))) // 60
    if minutes < 1:
        return "under a minute ago"
    if minutes < 120:
        return f"{minutes} min ago"
    return f"{minutes // 60} h ago"


def running_swarms(session_id: str) -> dict[str, list[dict[str, Any]]]:
    """Each unfinished Swarm's members by the Swarm's task id. Blocking."""
    from app.core.swarm import TERMINAL_STATUSES
    from app.db.session_events import get_latest_swarm_snapshots

    return {
        str(s["id"]): list(s.get("tasks") or []) for s in get_latest_swarm_snapshots(session_id)
        if s.get("id") and s.get("status") not in TERMINAL_STATUSES
    }


def describe_running(session_id: str, tasks: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """What to add to each running agent or Swarm in ``tasks`` (registry wire
    dicts), by task id: its activity, and for a Swarm each member's. Blocking."""
    ids = [str(t.get("id") or "") for t in tasks if t.get("status") == "running"]
    swarms = running_swarms(session_id) if any(i.startswith("swarm_") for i in ids) else {}
    members = {
        str(m.get("worker_session_id")) for i in ids for m in swarms.get(i, [])
        if m.get("status") == "running" and m.get("worker_session_id")
    }
    agents = {
        str(t["id"]) for t in tasks
        if t.get("id") and t.get("status") == "running" and t.get("kind") == "agent"
    }
    activity = agent_activity((agents | members) - set(swarms))
    for worker_id in waiting_agents(activity):
        activity[worker_id]["waiting_for"] = "background work of its own"
    found: dict[str, dict[str, Any]] = {i: dict(activity[i]) for i in ids if i in activity}
    for key in ids:
        if key in swarms:
            found[key] = {"members": [
                {"id": m.get("id"), "status": m.get("status"),
                 **(activity.get(str(m.get("worker_session_id")), {}) if m.get("status") == "running" else {})}
                for m in swarms[key]
            ]}
    return found


def last_activity(session_id: str) -> tuple[dict[str, str], set[str]]:
    """Task id (an agent's, or a swarm's) -> ISO time of its newest activity,
    and the ids of those that only wait for background work of their own.

    Commands have no transcript and are left out. So is an agent whose
    transcript this worker does not hold, and a swarm with such a member
    running: its silence here would say nothing. A swarm waits when every
    running member does. Blocking DB reads.
    """
    from app.core.swarm import TERMINAL_STATUSES
    from app.core.task_registry import task_registry
    from app.db.session_events import (
        get_latest_swarm_snapshots, get_latest_task_updates, newest_event_times,
    )

    agents = {
        str(task["id"]) for task in task_registry.get_active(session_id)
        if task.get("kind") == "agent" and task.get("id")
    }
    # A chat mirrored from another worker is only in its events, not in this
    # process's registry.
    agents.update(
        str(update["task_id"]) for update in get_latest_task_updates(session_id)
        if update.get("kind") == "agent" and update.get("state") in ("started", "running")
    )
    swarms: dict[str, list[str]] = {}
    stamps: dict[str, Any] = {}
    for snapshot in get_latest_swarm_snapshots(session_id):
        if snapshot.get("status") in TERMINAL_STATUSES:
            continue
        key = str(snapshot["id"])
        stamps[key] = snapshot.get("updated_at")
        swarms[key] = [
            str(member.get("worker_session_id") or "")
            for member in snapshot.get("tasks") or [] if member.get("status") == "running"
        ]
    members = {worker for workers in swarms.values() for worker in workers if worker}
    wanted = (agents | members) - set(swarms)
    newest = newest_event_times(sorted(wanted))
    newest.update({
        i: _remote[i]["last_active"] for i in wanted
        if i in _remote and _newer(newest.get(i), _remote[i]["last_active"])
    })
    result = dict(newest)
    waiting = waiting_agents(newest)
    for key, workers in swarms.items():
        if any(worker not in newest for worker in workers):
            continue
        times = [newest[worker] for worker in workers] + ([stamps[key]] if stamps[key] else [])
        if times:
            result[key] = max(times, key=_instant)
        if workers and waiting.issuperset(workers):
            waiting.add(key)
    return result, waiting


def _instant(stamp: str) -> float:
    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()
