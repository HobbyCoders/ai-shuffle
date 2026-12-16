"""Agent tasks on disposable PostgreSQL: a change racing the run side (#2261 T1).

The unit suite runs on pg_shim, where ``FOR UPDATE`` never blocks, so a lock
order cycle cannot show there. Here two real transactions overlap: an owner's
confirmed change (``watches.replace`` and the task's ``link``) holds the agent
and the old duty's watch row when a report or a reschedule for the same task
arrives. Both take the agent's row first, so one waits for the other; with the
agent lock left out PostgreSQL aborts one with a deadlock. A caller already
holding the agent's lock passes its connection, and never waits on itself.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from uuid import uuid4

import pytest
from pytest import MonkeyPatch

from tests.db.postgres_harness import pg_schema as pg_schema
from tests.db.postgres_harness import requires_real_pg

pytestmark = requires_real_pg

TERMS = {"title": "Research standing desks", "goal": "Compare five desks under $600",
         "steps": ["Find candidates", "Compare"], "projects": [], "max_handoffs": 0,
         "handoff_budget_usd": 0.0}


def _row(identity: str, agent_id: str) -> dict[str, Any]:
    return {"owner": "admin", "creating_session_id": None, "worker_id": identity, "agent_id": agent_id,
            "description": TERMS["title"], "source": {"kind": "schedule", "interval_seconds": 3600},
            "filter": {}, "action": "work", "permissions": {"tools": [], "read_only": True},
            "daily_budget_usd": 1.0}


def _duty(agent_id: str) -> dict[str, Any]:
    return {"agent_id": agent_id, "instruction": TERMS["goal"], "model": "haiku", "per_run_cap_usd": 0.5}


def _task(monkeypatch: MonkeyPatch, row: dict[str, Any] | None = None) -> tuple[str, str, dict[str, Any]]:
    """An open task scheduled by one active duty, of a new live agent (or of
    ``row``'s agent): the task's id, its duty's watch id and the row a change
    replaces it with."""
    from app.core.config import settings
    from app.db import agent_duties, watches
    from app.db import agent_tasks as store
    from app.db.base import get_db
    from tests.db.test_assistant_postgres import live_agent

    if row is None:
        identity = "tasks-pg-" + uuid4().hex
        monkeypatch.setattr(settings, "instance_id", identity)
        row = _row(identity, live_agent(identity))
    agent_id = row["agent_id"]
    task_id = "task-" + uuid4().hex
    with get_db() as conn:
        wid = watches.create(**row, cursor={}, conn=conn)
        agent_duties.create(conn, wid, _duty(agent_id))
        store.insert(conn, task_id, agent_id, dict(TERMS, title=f"{TERMS['title']} {task_id}"))
        store.link_duty(conn, task_id, wid)
    return task_id, wid, row


def _waiting_on_a_lock() -> bool:
    """Whether another backend of this database is blocked on a row lock."""
    from app.db.base import get_db

    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT COUNT(*) AS n FROM pg_stat_activity WHERE datname=current_database()"
                  " AND wait_event_type='Lock' AND pid <> pg_backend_pid()")
        return int(c.fetchone()["n"]) > 0


def _change_racing(task_id: str, wid: str, row: dict[str, Any], other: Callable[[], Any]) -> tuple[Any, Any]:
    """Approve a change to the task while ``other`` runs against it.

    The change holds the agent and the old watch row when ``other`` starts; it
    goes on to lock the task's row only once ``other`` is blocked on a lock,
    so the two transactions truly overlap. Each result, or what it raised."""
    from app.core import agent_tasks
    from app.db import agent_tasks as store
    from app.db import watches

    old = store.get(task_id)
    agent_id = old["agent_id"]
    card = agent_tasks._Card(task_id, agent_id, dict(TERMS, steps=["Compare"]), old=old)
    holding = threading.Event()

    def link(conn: Any, watch_id: str) -> None:
        holding.set()  # The agent and the old watch are locked; the task is not yet.
        deadline = time.monotonic() + 10
        while not _waiting_on_a_lock():
            assert time.monotonic() < deadline, "the other transaction never reached a lock"
            time.sleep(0.02)
        card.link(conn, watch_id)

    def change() -> str:
        return watches.replace(wid, watch_id="watch-" + uuid4().hex, duty=_duty(agent_id), link=link,
                               task_id=task_id, **row, cursor={})

    def later() -> Any:
        assert holding.wait(10)
        return other()

    def guarded(call: Callable[[], Any]) -> Any:
        try:
            return call()
        except Exception as exc:  # noqa: BLE001 - a deadlock victim is part of the result
            return exc

    with ThreadPoolExecutor(2) as pool:
        changed, reported = pool.map(guarded, (change, later))
    return changed, reported


def _settled(task_id: str, changed: Any) -> dict[str, Any]:
    """The change committed: the old duty stopped, the new one scheduling the task."""
    from app.db import agent_duties, watches
    from app.db import agent_tasks as store

    assert isinstance(changed, str), changed
    assert agent_duties.get(changed)["task_id"] == task_id
    assert watches.get(changed)["status"] == "active"
    task = store.get(task_id)
    assert task["steps"] == ["Compare"]
    return task


def test_a_change_and_a_concurrent_report_both_commit(monkeypatch: MonkeyPatch) -> None:
    from app.core import agent_tasks
    from app.db import watches

    task_id, wid, row = _task(monkeypatch)
    changed, reported = _change_racing(
        task_id, wid, row, lambda: agent_tasks.record_report(task_id, "Shortlist ready", cost_usd=0.25))
    assert not isinstance(reported, Exception), reported
    task = _settled(task_id, changed)
    assert watches.get(wid)["status"] == "stopped"
    # The report waited for the change, then wrote on top of it.
    assert task["handoff_cost_usd"] == pytest.approx(0.25)
    assert "Shortlist ready" in task["progress"]
    assert watches.get(changed)["cursor"].get("next_at")


def test_a_change_and_a_concurrent_reschedule_both_commit(monkeypatch: MonkeyPatch) -> None:
    from app.core import agent_tasks
    from app.db import watches

    task_id, wid, row = _task(monkeypatch)
    changed, moved = _change_racing(task_id, wid, row, lambda: agent_tasks.set_next_check(task_id, 120))
    assert not isinstance(moved, Exception), moved
    _settled(task_id, changed)
    # Rescheduled the duty that stands after the change, not the stopped one.
    assert moved is not None
    assert watches.at(watches.get(changed)["cursor"]["next_at"]) == moved
    assert "next_at" not in (watches.get(wid)["cursor"] or {})


def test_progress_on_the_callers_connection_after_a_reschedule_of_another_task(
    monkeypatch: MonkeyPatch,
) -> None:
    """A run reschedules task A on its connection (which takes the agent's row
    lock) and then records progress for task B of the same agent. On that
    connection it completes; a call on its own connection, the only way the
    old ``record_progress`` without ``conn`` could run, waits for the agent's
    lock until the caller commits, so inside the caller it would wait forever."""
    from app.core import agent_tasks
    from app.db import agent_tasks as store
    from app.db.base import get_db

    first, _wid, row = _task(monkeypatch)
    second, _other, _row_ = _task(monkeypatch, row)
    with ThreadPoolExecutor(1) as pool:
        with get_db() as conn:
            assert agent_tasks.set_next_check(first, 60, conn=conn)
            done = pool.submit(agent_tasks.record_progress, second, "Shortlist ready", conn=conn)
            assert done.result(timeout=10)["progress"] == "Shortlist ready"
            alone = pool.submit(agent_tasks.record_progress, second, "On its own connection")
            deadline = time.monotonic() + 10
            while not _waiting_on_a_lock():
                assert time.monotonic() < deadline, "the separate call never waited on the agent's lock"
                time.sleep(0.02)
            assert not alone.done()
        # The caller committed: the call that waited goes through.
        assert alone.result(timeout=10)["progress"] == "On its own connection"
    assert store.get(second)["progress"] == "On its own connection"


@pytest.mark.parametrize("path", ["read", "clear", "delete"])
def test_a_task_chat_with_an_auxiliary_booking_reads_clears_and_deletes(monkeypatch: MonkeyPatch, path: str) -> None:
    """A native checkpoint books ``["fluid_auxiliary", <sdk session>, <seq>]``:
    the spend read takes no run id from it. pg_shim compares an integer with
    the TEXT ``run_id`` column; PostgreSQL refuses, so only here would the read
    raise and a clear or a delete of the chat roll back."""
    import json

    from app.core import task_handoff
    from app.core.query_persistence import usage_settlement_key
    from app.db import agent_tasks as store
    from app.db import analytics, database, runs, session_events, sessions, task_runs
    from app.db.base import get_db

    task_id, _, row = _task(monkeypatch)
    sid, profile = "aux-chat-" + uuid4().hex, "profile-" + uuid4().hex
    database.create_profile(profile, "Task chat", None, {})
    with get_db() as conn:
        sessions.create_session(sid, profile, _conn=conn)
        task_runs.insert_handoff(conn, session_id=sid, task_id=task_id, agent_id=row["agent_id"],
                                 project_id="project-1", action_id=None, start_turn_id=None)
    interrupted = runs.claim_run(sid, "runner-before-restart", 60)  # Cut off, never booked.
    session_events.append_events(sid, [{"type": "turn.usage", "turn_id": "turn-1",
                                        "payload": {"usage": {"model_call_index": 0, "cost_usd": 0.6}}}],
                                 run_id=interrupted["id"], fence_token=interrupted["fence_token"])
    assert analytics.settle_turn_usage(sid, usage_settlement_key(
        sid, {"id": "turn-1", "run_id": "run-booked", "started_at": "2026-12-11 12:00:00"}), cost_usd=0.2)
    assert analytics.settle_turn_usage(sid, json.dumps(["fluid_auxiliary", "sdk-" + sid, 17]), cost_usd=0.05)

    def figure() -> float:
        """The task's whole spend on project work (charged, booked, unbooked)."""
        total = float(store.get(task_id)["handoff_cost_usd"] or 0)
        for handoff in task_runs.for_task(task_id):
            chat = handoff["session_id"]
            total += max(0.0, task_runs.booked_usd(chat) - float(handoff.get("counted_usd") or 0))
            total += task_handoff.unbooked_usd(chat)[0]
        return total

    assert figure() == pytest.approx(0.85)
    if path == "clear":
        database.clear_session_conversation(sid)
        assert store.get(task_id)["handoff_cost_usd"] == pytest.approx(0.6)
    elif path == "delete":
        assert database.delete_session(sid)
        assert store.get(task_id)["handoff_cost_usd"] == pytest.approx(0.85)
    assert figure() == pytest.approx(0.85)
