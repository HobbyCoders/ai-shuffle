"""When a chat's running agents last did something, for its running-tasks list.

A long wait and a lost one look the same from outside. The newest transcript
event of each running agent tells them apart: every model message, tool call
and tool result is one.
"""
from __future__ import annotations

from typing import Any


def last_activity(session_id: str) -> dict[str, str]:
    """Task id (an agent's, or a swarm's) -> ISO time of its newest activity.

    Commands have no transcript and are left out, as is an agent whose
    transcript this worker does not hold. Blocking DB reads.
    """
    from app.core.swarm import TERMINAL_STATUSES
    from app.core.task_registry import task_registry
    from app.db.session_events import get_latest_swarm_snapshots, newest_event_times

    agents = {
        str(task["id"]) for task in task_registry.get_active(session_id)
        if task.get("kind") == "agent" and task.get("id")
    }
    swarms: dict[str, list[str]] = {}
    stamps: dict[str, Any] = {}
    for snapshot in get_latest_swarm_snapshots(session_id):
        if snapshot.get("status") in TERMINAL_STATUSES:
            continue
        key = str(snapshot["id"])
        stamps[key] = snapshot.get("updated_at")
        swarms[key] = [
            str(member["worker_session_id"]) for member in snapshot.get("tasks") or []
            if member.get("status") == "running" and member.get("worker_session_id")
        ]
    members = {worker for workers in swarms.values() for worker in workers}
    newest = newest_event_times(sorted((agents | members) - set(swarms)))
    result = dict(newest)
    for key, workers in swarms.items():
        times = [newest[w] for w in workers if w in newest] + ([stamps[key]] if stamps[key] else [])
        if times:
            result[key] = max(times, key=_instant)
    return result


def _instant(stamp: str) -> float:
    from datetime import datetime, timezone

    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()
