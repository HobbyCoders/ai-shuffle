"""App-side halves of the round-9 fluid seams.

* A ``SubagentEvent(kind="progress")`` whose task id starts with ``peer:`` is a
  peer message fluid queued while the session was parked — engine-internal,
  never a task. No consumer may turn it into a card or a pending id.
* ``ToolRegistry(external_call_timeout=...)`` and
  ``NativeLoop(turn_watchdog_seconds=...)`` are passed when the vendored fluid
  accepts them, from app settings.
* ``_memory_snapshot`` passes fluid's non-empty placeholder "# Memory" section
  through instead of filtering it out.
"""
from __future__ import annotations




# ─── peer progress events ────────────────────────────────────────────────────


def test_translator_drops_queued_peer_messages():
    from fluid.events import model as lm

    import app.core.provider.harness_adapter as ha

    adapter = ha.HarnessAdapter()
    queued = lm.SubagentEvent(
        session_id="ses_x", task_id="peer:review-diff", kind="progress",
        description="review-diff", summary="I found the bug", wake=False,
    )
    assert adapter._translate(queued) == []
    # An ordinary progress event still translates.
    real = lm.SubagentEvent(session_id="ses_x", task_id="t1", kind="progress", description="p")
    assert adapter._translate(real)


def test_orphan_pending_ignores_peer_progress_rows(monkeypatch):
    from app.core import pending_reconcile

    rows = [
        {"event": {"_cls": "SubagentEvent", "task_id": "t1", "kind": "started"}},
        {"event": {"_cls": "SubagentEvent", "task_id": "peer:review-diff", "kind": "progress",
                   "summary": "hello"}},
        {"event": {"_cls": "SubagentEvent", "task_id": "t2", "kind": "started"}},
        {"event": {"_cls": "SubagentEvent", "task_id": "t2", "kind": "finished"}},
    ]
    monkeypatch.setattr(pending_reconcile, "_subagent_event_rows", lambda sid: rows)
    assert pending_reconcile.orphan_pending_ids("ses_x") == ["t1"]


# ─── registry / loop bounds ──────────────────────────────────────────────────


# ─── the memory placeholder rides through ────────────────────────────────────


def test_memory_snapshot_passes_a_non_empty_placeholder_through(monkeypatch):
    import app.core.provider.harness_adapter as ha
    from app.core.provider.types import SessionOptions

    ranked_queries = []

    class _Store:
        def render_memory_section(self, project, *, checkout=None, task_query="", model=None,
                                  plan_out=None):
            assert project == "project:x" and checkout == "." and model == "m"
            ranked_queries.append(task_query)
            return "# Memory\n(no saved facts yet — Remember saves one, Recall searches)"

    monkeypatch.setattr("app.core.fluid_memory.session_memory", lambda *a: (_Store(), "project:x"))
    adapter = ha.HarnessAdapter()
    # Stamped with an app session id: an unstamped adapter fails closed and
    # renders neither facts nor the placeholder.
    adapter._options = SessionOptions(model="m", cwd=".", extra={"app_session_id": "app-sess-1"})
    note = adapter._memory_snapshot()
    assert note is not None and "# Memory" in note and "no saved facts yet" in note
    assert note.startswith("<system-reminder>")

    assert ranked_queries == [""]
    adapter._memory_initial_task = "memory backend"
    assert adapter._memory_snapshot() == note
    assert ranked_queries == ["", "memory backend"]

    class _Empty(_Store):
        def render_memory_section(self, project, *, checkout=None, task_query="", model=None,
                                  plan_out=None):
            assert project == "project:x" and checkout == "." and task_query == "memory backend"
            return None

    monkeypatch.setattr("app.core.fluid_memory.session_memory", lambda *a: (_Empty(), "project:x"))
    assert adapter._memory_snapshot() is None
