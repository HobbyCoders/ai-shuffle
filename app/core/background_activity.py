"""When a chat's running agents last did something, for its running-tasks list.

A long wait and a lost one look the same from outside. The newest transcript
event of each running agent tells them apart: every model message, tool call
and tool result is one.
"""
from __future__ import annotations

from typing import Any


def last_activity(session_id: str) -> dict[str, str]:
    """Task id (an agent's, or a swarm's) -> ISO time of its newest activity.

    Commands have no transcript and are left out. So is an agent whose
    transcript this worker does not hold, and a swarm with such a member
    running: its silence here would say nothing. Blocking DB reads.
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
    newest = newest_event_times(sorted((agents | members) - set(swarms)))
    result = dict(newest)
    for key, workers in swarms.items():
        if any(worker not in newest for worker in workers):
            continue
        times = [newest[worker] for worker in workers] + ([stamps[key]] if stamps[key] else [])
        if times:
            result[key] = max(times, key=_instant)
    return result


def _instant(stamp: str) -> float:
    from datetime import datetime, timezone

    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()
