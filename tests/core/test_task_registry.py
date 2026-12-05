"""
Tests for the in-memory background-task registry (app/core/task_registry.py),
the TaskList MCP builtin tool, and the /live `activeTasks` exposure.

Covers:
- start/update/complete lifecycle
- get_active vs get_all filtering & ordering (newest-first)
- to_wire shape (exact camelCase keys)
- clear_session and reset_all
- unknown-task no-ops (update/complete on a missing task never raise)
- the TaskList tool result envelope (running_count + wire tasks)
- the /live response carrying a top-level `activeTasks` field

No Postgres is required: the /live test drives the in-memory live-store path
(which skips all DB message loading) with require_session/auth mocked.
"""

import json
from unittest.mock import patch, AsyncMock

import pytest

from app.core.task_registry import TaskRegistry, to_wire, task_registry, _COMPLETED_VISIBLE_WINDOW_SECONDS, _RECENT_TERMINAL_WINDOW_SECONDS


# =============================================================================
# Fixtures
# =============================================================================

@pytest.fixture
def reg():
    """A fresh, isolated registry per test."""
    return TaskRegistry()


# =============================================================================
# Lifecycle: start / update / complete
# =============================================================================

class TestLifecycle:
    def test_start_creates_running_record(self, reg):
        reg.start_task("s1", "t1", "agent", "Build the thing")
        active = reg.get_active("s1")
        assert len(active) == 1
        rec = active[0]
        assert rec["id"] == "t1"
        assert rec["subject"] == "Build the thing"
        assert rec["status"] == "running"
        assert rec["kind"] == "agent"
        assert rec["summary"] is None
        assert rec["startedAt"] is not None
        assert rec["updatedAt"] is not None


    def test_complete_sets_terminal_status(self, reg):
        reg.start_task("s1", "t1", "shell", "npm test")
        reg.complete_task("s1", "t1", "completed")
        # No longer active...
        assert reg.get_active("s1") == []
        # ...but present in get_all with terminal status.
        all_tasks = reg.get_all("s1")
        assert len(all_tasks) == 1
        assert all_tasks[0]["status"] == "completed"

    def test_complete_stamps_the_report_handle(self, reg):
        """A background worker's report is unreachable without this — by the
        time it finishes there is no caller frame left to hand it back to."""
        reg.start_task(
            "s1", "w-1", "agent", "Audit the retry path",
            summary="Audit the retry path", model="OpenRouter · gpt-5.6-luna",
        )
        reg.complete_task(
            "s1", "w-1", "completed",
            summary="Retry backoff is unbounded",
            report_path="/repo/.fluid/task-reports/w-1.md",
            report_chars=27_000,
        )

        record = reg.get_task("s1", "w-1")
        assert record["reportPath"] == "/repo/.fluid/task-reports/w-1.md"
        assert record["reportChars"] == 27_000
        assert record["summary"] == "Retry backoff is unbounded"
        assert record["model"] == "OpenRouter · gpt-5.6-luna"


    def test_resume_revives_completed_task_to_running(self, reg):
        # Regression (task #13, live 2026-07-08): a background sub-agent that
        # completed and is RESUMED via the SendMessage tool re-emits a
        # TaskStartedMessage under the SAME task_id. It must reappear as active
        # (running) — otherwise the resumed run is invisible in /live activeTasks
        # while genuinely executing, and Stop still kills the live SDK query.
        reg.start_task("s1", "t1", "agent", "background work")
        reg.complete_task("s1", "t1", "completed")
        assert reg.get_active("s1") == []  # completed -> not active (baseline)
        # Resume: fresh TaskStartedMessage for the same task_id.
        reg.start_task("s1", "t1", "agent", "background work")
        active = reg.get_active("s1")
        assert [t["id"] for t in active] == ["t1"]
        assert active[0]["status"] == "running"
        # And it shows on the DISPLAY view too (no stale "completed" snapshot).
        visible = reg.get_visible("s1")
        assert [t["id"] for t in visible] == ["t1"]
        assert visible[0]["status"] == "running"


    def test_resume_does_not_revive_failed_task(self, reg):
        # A re-emitted start for a FAILED/killed task is the force-cleanup /
        # dead-pooled-client stale leak, NOT a resume — it must stay terminal.
        for status in ("error", "killed"):
            reg.start_task("s2", "t", "agent", "x")
            reg.complete_task("s2", "t", status)
            reg.start_task("s2", "t", "agent", "late start")
            assert reg.get_active("s2") == []
            assert reg.get_visible("s2")[0]["status"] == status
            reg.clear_session("s2")
            reg.reset_all()


# =============================================================================
# tool_use_id plumbing (subagent-card reconcile on /live fresh load)
# =============================================================================

class TestToolUseId:


    def test_get_task_tool_use_id_just_completed(self, reg):
        # complete_task keeps the live record, so a JUST-completed task still
        # resolves (chip enrichment runs AFTER complete_task).
        reg.start_task("s1", "t1", "agent", "bg", tool_use_id="toolu_done")
        reg.complete_task("s1", "t1", "killed")
        assert reg.get_task_tool_use_id("s1", "t1") == "toolu_done"

    def test_get_task_tool_use_id_from_recent_terminal_after_clear(self, reg):
        # After clear_session wipes the live map, the retention snapshot
        # (_recent_terminal, which survives clear) still resolves the id.
        reg.start_task("s1", "t1", "agent", "bg", tool_use_id="toolu_reaped")
        reg.complete_task("s1", "t1", "killed")
        reg.clear_session("s1")
        assert "s1" not in reg._tasks  # live map gone
        assert reg.get_task_tool_use_id("s1", "t1") == "toolu_reaped"


# =============================================================================
# Filtering & ordering
# =============================================================================

class TestFilteringOrdering:
    def test_get_active_excludes_finished(self, reg):
        reg.start_task("s1", "running", "agent", "still going")
        reg.start_task("s1", "done", "agent", "finished")
        reg.complete_task("s1", "done", "completed")
        active = reg.get_active("s1")
        assert [t["id"] for t in active] == ["running"]


# =============================================================================
# has_active_background_agent (the session-pool busy signal)
# =============================================================================

class TestHasActiveBackgroundAgent:

    def test_true_while_agent_running(self, reg):
        reg.start_task("s1", "t1", "agent", "Background work")
        assert reg.has_active_background_agent("s1") is True

    def test_false_after_agent_completes(self, reg):
        reg.start_task("s1", "t1", "agent", "Background work")
        reg.complete_task("s1", "t1", "completed")
        assert reg.has_active_background_agent("s1") is False


    def test_shell_task_does_not_count(self, reg):
        # Only kind=="agent" pins a session in the pool; a running shell
        # subprocess (the Monitor tool family) is independent of the SDK client.
        reg.start_task("s1", "sh1", "shell", "tail -f log")
        assert reg.has_active_background_agent("s1") is False

    def test_true_if_any_agent_running_among_finished(self, reg):
        reg.start_task("s1", "done", "agent", "First")
        reg.complete_task("s1", "done", "completed")
        reg.start_task("s1", "live", "agent", "Second")
        assert reg.has_active_background_agent("s1") is True


# =============================================================================
# SDK-backgrounded shells: _sdk_background_tasks + get/has_active_background_work
# =============================================================================

class TestSdkBackgroundWork:
    """A backgrounded local_bash shell parks its parent and unparks via a terminal
    notification on the pooled SDK client — exactly like a background sub-agent — so
    it MUST pin the session and drive an unpark. ``mark_sdk_background_task`` records
    it; ``get/has_active_background_work`` widen the busy signal to cover it while the
    agent-only ``has_active_background_agent`` stays unchanged. App-managed Monitor
    shells (registered via ``start_task`` but NEVER marked) must NOT pin.
    """


    def test_marked_shell_counts(self, reg):
        # An SDK-backgrounded local_bash shell pins ONLY once marked.
        reg.start_task("s1", "sh1", "shell", "long build")
        assert reg.has_active_background_work("s1") is False
        reg.mark_sdk_background_task("s1", "sh1")
        assert reg.has_active_background_work("s1") is True
        assert [t["id"] for t in reg.get_active_background_work("s1")] == ["sh1"]

    def test_unmarked_shell_does_not_count(self, reg):
        # App Monitor shell: registered but never marked -> must NOT pin the pool.
        reg.start_task("s1", "mon1", "shell", "tail -f app.log")
        assert reg.has_active_background_work("s1") is False
        assert reg.get_active_background_work("s1") == []

    @pytest.mark.parametrize("serves", [False, True])
    def test_monitor_parking_does_not_pin_pool(self, reg, serves):
        reg.start_task("s1", "mon1", "shell", "build")
        reg.mark_monitor_shell_task("s1", "mon1", serves=serves)
        assert reg.get_active_background_work("s1") == []
        assert reg.has_active_background_work("s1") is False
        assert reg.has_active_background_agent("s1") is False
        assert [r["id"] for r in reg.get_parking_background_work("s1")] == (
            [] if serves else ["mon1"]
        )
        reg.complete_task("s1", "mon1", "completed")
        assert reg.get_parking_background_work("s1") == []
        assert reg.get_parking_background_work("missing") == []

    def test_unpublished_monitor_wakes_ages_from_the_recorded_end(self, reg, monkeypatch):
        """#1869 item 1: only a finished Monitor with no wake yet is pending,
        and its age counts from when its end was recorded, not its start."""
        import app.core.task_registry as tr

        clock = {"now": "2026-10-05T10:00:00+00:00"}
        monkeypatch.setattr(tr, "_now_iso", lambda: clock["now"])
        for tid, serves in (("done", False), ("running", False), ("serving", True),
                            ("stopped", False), ("woken", False)):
            reg.start_task("s1", tid, "shell", tid)
            reg.mark_monitor_shell_task("s1", tid, serves=serves)
        reg.start_task("s1", "plain", "shell", "not a Monitor")
        clock["now"] = "2026-10-05T10:30:00+00:00"
        for tid in ("done", "serving", "stopped", "woken", "plain"):
            reg.complete_task("s1", tid, "completed")
        reg.suppress_wake("s1", "stopped")
        reg.mark_woken("s1", "woken")
        monkeypatch.setattr(
            tr, "_now_epoch",
            lambda: tr.datetime.fromisoformat("2026-10-05T10:30:45+00:00").timestamp(),
        )
        ids = ["done", "running", "serving", "stopped", "woken", "plain", "unknown"]
        assert reg.unpublished_monitor_wakes("s1", ids) == {"done": 45.0}
        assert reg.unpublished_monitor_wakes("", ids) == {}


# =============================================================================
# Subagent-lane background markers: _subagent_background_launches/_tasks
# =============================================================================

class TestSubagentBackgroundMarkers:
    """A background task launched FROM a sub-agent sidechain (run_in_background,
    parent_tool_id set) gets a DEDICATED marker pair so the unpark gates can
    deliver its terminal notification (2026-07-10 stranded-subagent incident) —
    WITHOUT joining ``_background_launches``/``_sdk_background_tasks``, which
    feed pool pinning and chip scoping the grandchild must never touch.
    """


    def test_mark_then_was_subagent_background_launch_true(self, reg):
        reg.mark_subagent_background_launch("s1", "tu-gc")
        assert reg.was_subagent_background_launch("s1", "tu-gc") is True
        # The parent's own launch gate is untouched.
        assert reg.was_background_launch("s1", "tu-gc") is False


    def test_mark_then_is_subagent_background_task_true(self, reg):
        reg.start_task("s1", "gc1", "shell", "monitor loop")
        reg.mark_subagent_background_task("s1", "gc1")
        assert reg.is_subagent_background_task("s1", "gc1") is True


    # --- blast-radius pins: NO pool pinning, NO chip eligibility -----------------
    def test_marked_task_does_not_pin_pool(self, reg):
        # A subagent-lane backgrounded shell must NOT widen the pool busy signal
        # (the launching sub-agent's own kind=="agent" record is what pins).
        reg.start_task("s1", "gc1", "shell", "monitor loop")
        reg.mark_subagent_background_task("s1", "gc1")
        assert reg.has_active_background_work("s1") is False
        assert reg.get_active_background_work("s1") == []

    def test_marked_task_is_not_own_background_task(self, reg):
        # Chip scoping unchanged: a grandchild never chips as the parent's own.
        reg.start_task("s1", "gc1", "shell", "monitor loop", tool_use_id="tu-gc")
        reg.mark_subagent_background_launch("s1", "tu-gc")
        reg.mark_subagent_background_task("s1", "gc1")
        assert reg.is_own_background_task("s1", "gc1") is False


# =============================================================================
# to_wire shape
# =============================================================================

class TestToWire:
    def test_exact_keys(self):
        record = {
            "task_id": "t1",
            "kind": "agent",
            "title": "Do work",
            "status": "running",
            "summary": "in progress",
            "tool_use_id": "toolu_abc",
            "started_at": "2024-01-01T00:00:00+00:00",
            "updated_at": "2024-01-01T00:05:00+00:00",
        }
        wire = to_wire(record)
        assert wire == {
            "id": "t1",
            "subject": "Do work",
            "status": "running",
            "kind": "agent",
            "summary": "in progress",
            "startedAt": "2024-01-01T00:00:00+00:00",
            "updatedAt": "2024-01-01T00:05:00+00:00",
            "toolUseId": "toolu_abc",
        }
        # Exact key set — no snake_case leak, no extras.
        assert set(wire.keys()) == {
            "id", "subject", "status", "kind", "summary", "startedAt",
            "updatedAt", "toolUseId",
        }


    def test_model_label_and_report_handle_are_additive(self):
        """The model label has its own field so ``summary`` can say what the
        task IS, and a completed worker's report is reachable by path."""
        record = {"task_id": "t1", "kind": "agent", "status": "completed"}
        wire = to_wire(record)
        assert "model" not in wire
        assert "reportPath" not in wire and "reportChars" not in wire

        record["model"] = "OpenRouter · openai/gpt-5.6-luna"
        record["report_path"] = "/repo/.fluid/task-reports/t1.md"
        record["report_chars"] = 27_000
        wire = to_wire(record)
        assert wire["model"] == "OpenRouter · openai/gpt-5.6-luna"
        assert wire["reportPath"] == "/repo/.fluid/task-reports/t1.md"
        assert wire["reportChars"] == 27_000
        # A zero-length report still reports its size rather than vanishing.
        record["report_chars"] = 0
        assert to_wire(record)["reportChars"] == 0


# =============================================================================
# clear_session / reset_all / unknown no-ops
# =============================================================================

class TestMarkWoken:
    """A-3 late-frame latch: a task drives AT MOST ONE unpark/pump wake per
    lifetime, re-armed only by a genuine resume (completed→running revival)."""

    def test_true_once_then_false_for_task(self, reg):
        # First time a task is woken -> True; a later (late) frame -> False.
        assert reg.mark_woken("s1", "t1") is True
        assert reg.mark_woken("s1", "t1") is False
        assert reg.is_woken("s1", "t1") is True


    def test_cleared_on_resume_revival(self, reg):
        # A completed->running revival (SendMessage resume under the same task_id)
        # re-arms the wake latch so the resumed run can drive a fresh wake.
        reg.start_task("s1", "t1", "agent", "bg", tool_use_id="tu-1")
        assert reg.mark_woken("s1", "t1") is True
        assert reg.mark_woken("s1", "t1") is False
        reg.complete_task("s1", "t1", "completed")
        reg.start_task("s1", "t1", "agent", "bg", tool_use_id="tu-1")  # revival
        assert reg.is_woken("s1", "t1") is False
        assert reg.mark_woken("s1", "t1") is True


class TestWakeSuppressed:
    """Explicit cancellation blocks wakes without overloading duplicate dedupe."""

    def test_independent_per_task_and_session(self, reg):
        assert reg.suppress_wake("s1", "t1") is True
        assert reg.suppress_wake("s1", "t1") is False
        assert reg.is_wake_suppressed("s1", "t1") is True
        assert reg.is_wake_suppressed("s1", "t2") is False
        assert reg.is_wake_suppressed("s2", "t1") is False


    def test_genuine_completed_task_revival_rearms_wake(self, reg):
        reg.start_task("s1", "t1", "agent", "bg", tool_use_id="tu-1")
        reg.suppress_wake("s1", "t1")
        reg.complete_task("s1", "t1", "completed")
        reg.start_task("s1", "t1", "agent", "bg", tool_use_id="tu-1")
        assert reg.is_wake_suppressed("s1", "t1") is False


class TestChildOwnerLinkage:
    """B-1: resolve a terminal grandchild task to its running owner sub-agent."""

    def _wire(self, reg):
        # Owner sub-agent A (its own launch tuid = tu-A) and a grandchild B it
        # launched (child launch tuid = tu-B), linked child⇐owner.
        reg.start_task("s1", "owner-A", "agent", "sub", tool_use_id="tu-A")
        reg.start_task("s1", "child-B", "agent", "gc", tool_use_id="tu-B")
        reg.link_child_to_owner("s1", "tu-B", "tu-A")

    def test_resolves_owner_task(self, reg):
        self._wire(reg)
        assert reg.owner_task_for_child("s1", "child-B") == "owner-A"

    def test_missing_linkage_returns_none(self, reg):
        # child record exists but no linkage armed → unresolvable.
        reg.start_task("s1", "child-B", "agent", "gc", tool_use_id="tu-B")
        assert reg.owner_task_for_child("s1", "child-B") is None


class TestStartedThisTurn:
    """The per-turn scope set that suppresses spurious in-stream unparks.

    A background agent's TaskStartedMessage in the CURRENT turn marks it
    "started this turn"; a terminal notification for a task NOT in this set is a
    prior-turn orphan and must NOT fire an in-stream unpark. The set is reset at
    the start of every turn.
    """

    def test_mark_then_query_true(self, reg):
        reg.mark_started_this_turn("s1", "t1")
        assert reg.was_started_this_turn("s1", "t1") is True

    def test_unknown_task_is_false(self, reg):
        # Never marked -> a prior-turn orphan.
        assert reg.was_started_this_turn("s1", "t1") is False
        reg.mark_started_this_turn("s1", "t1")
        # A DIFFERENT task in the same session is still unknown.
        assert reg.was_started_this_turn("s1", "t2") is False

    def test_reset_clears_only_that_session(self, reg):
        reg.mark_started_this_turn("s1", "t1")
        reg.mark_started_this_turn("s2", "t9")
        reg.reset_started_this_turn("s1")
        # s1 cleared (turn boundary), s2 untouched.
        assert reg.was_started_this_turn("s1", "t1") is False
        assert reg.was_started_this_turn("s2", "t9") is True


class TestBackgroundLaunch:
    """The cross-turn set gating the unpark to genuinely-backgrounded sub-agents.

    A Task/Agent tool_use launched with run_in_background=true records its launch
    tool_use_id; the at-rest TaskNotificationMessage's tool_use_id equals that id,
    so the unpark paths only fire for recorded launches. SYNCHRONOUS sub-agents
    (result already inline) and sub-agent-launched grandchildren (never recorded)
    return False. UNLIKE started_this_turn, this set is NOT reset per turn — only
    cleared on clear_session — because a turn-N launch notifies between turn N/N+1.
    """

    def test_mark_then_query_true(self, reg):
        reg.mark_background_launch("s1", "tool-1")
        assert reg.was_background_launch("s1", "tool-1") is True

    def test_unknown_tool_use_is_false(self, reg):
        # Never recorded -> synchronous sub-agent or untracked grandchild.
        assert reg.was_background_launch("s1", "tool-1") is False
        reg.mark_background_launch("s1", "tool-1")
        # A DIFFERENT launch id in the same session is still unrecorded.
        assert reg.was_background_launch("s1", "tool-2") is False


    def test_not_reset_per_turn(self, reg):
        # The legit slow path: a launch in turn N must still be recognized when its
        # notification arrives between turn N and N+1. reset_started_this_turn (the
        # per-turn scope reset) must NOT touch the background-launch set.
        reg.mark_background_launch("s1", "tool-1")
        reg.reset_started_this_turn("s1")
        assert reg.was_background_launch("s1", "tool-1") is True


class TestParkGateLaunchResolution:
    """The ``_finalize`` park gate reads ``has_unresolved_background_launches``
    instead of ORing the raw cumulative ``_background_launches`` set (the
    2026-08-08 amendment to the stuck-parked fix). A launch whose task reached a
    TERMINAL registry status is RESOLVED — the gate stops counting it, so a
    finished task no longer re-parks every later turn. A launch with NO registry
    record yet is UNRESOLVED (the launch-before-registration race it exists for).
    The launch SET itself stays cumulative and untouched (PR #765 ruling intact):
    ``complete_task`` no longer discards anything, so ownership signals that read
    ``was_background_launch`` survive completion."""

    def test_launch_with_terminal_record_is_resolved(self, reg):
        reg.mark_background_launch("s1", "tu-1")
        reg.start_task("s1", "t1", "agent", "bg", tool_use_id="tu-1")
        assert reg.has_unresolved_background_launches("s1") is True  # running
        reg.complete_task("s1", "t1", "completed")
        # Finished -> gate no longer counts it, so a later turn won't re-park.
        assert reg.has_unresolved_background_launches("s1") is False
        # The launch SET is UNCHANGED — only the GATE ignores it (PR #765 intact).
        assert reg.get_background_launches("s1") == {"tu-1"}
        assert reg.was_background_launch("s1", "tu-1") is True

    def test_launch_with_no_record_is_unresolved(self, reg):
        # The launch-before-registration race: a bare launch id with no task row
        # keeps the gate armed (True) so the park it exists to hold still fires.
        reg.mark_background_launch("s1", "tu-pending")
        assert reg.has_unresolved_background_launches("s1") is True


    def test_ownership_survives_completion_for_ack_sniff_launch(self, reg):
        # ORDERING-HAZARD REGRESSION. A launch armed ONLY via mark_background_launch
        # (the ACK-sniff path — is_sdk_background_task NOT armed at TaskStarted):
        # after complete_task, was_background_launch is STILL True and
        # is_own_background_task STILL True, so the between-turns terminal handoff
        # still classifies it OWN and delivers the wake. (The removed LEG 3 discard
        # destroyed this and dropped the wake.)
        reg.mark_background_launch("s1", "tu-1")
        reg.start_task("s1", "t1", "agent", "bg", tool_use_id="tu-1")
        reg.complete_task("s1", "t1", "completed")
        assert reg.was_background_launch("s1", "tu-1") is True
        assert reg.is_own_background_task("s1", "t1") is True

    def test_completion_still_fires_the_failure_chip(self, reg):
        # is_own_background_task (which reads was_background_launch) is True during
        # the guaranteed-notification decision, and stays True afterward.
        chips = []
        reg.set_terminal_notification_callback(
            lambda sid, task: chips.append(task["id"])
        )
        reg.mark_background_launch("s1", "t-tu")
        reg.start_task("s1", "bg1", "agent", "bg", tool_use_id="t-tu")
        reg.complete_task("s1", "bg1", "killed")  # failure of own bg work
        assert chips == ["bg1"]                    # chip fired
        assert reg.get_background_launches("s1") == {"t-tu"}  # set unchanged


class TestRunningBackgroundTaskForToolUse:
    """Reverse lookup (launch tool_use_id -> is there a RUNNING background task?),
    the registry evidence powering the #660 defer classifier. True ONLY for a
    task that is (a) running, (b) launched by the matching tool_use_id, and (c)
    background per is_own_background_task / is_subagent_background_task."""


    def test_hit_via_recorded_background_launch(self, reg):
        reg.mark_background_launch("s1", "tu-1")
        reg.start_task("s1", "task-1", "agent", "bg", tool_use_id="tu-1")
        assert reg.running_background_task_for_tool_use("s1", "tu-1") is True

    def test_hit_via_subagent_lane_marker(self, reg):
        reg.start_task("s1", "task-1", "agent", "bg", tool_use_id="tu-1")
        reg.mark_subagent_background_task("s1", "task-1")
        assert reg.running_background_task_for_tool_use("s1", "tu-1") is True


    def test_foreground_running_task_not_counted(self, reg):
        # Running and the tool_use_id matches, but the task is NOT background
        # (no marker, no recorded launch) -> a synchronous foreground sub-agent.
        reg.start_task("s1", "task-1", "agent", "fg", tool_use_id="tu-1")
        assert reg.is_own_background_task("s1", "task-1") is False
        assert reg.running_background_task_for_tool_use("s1", "tu-1") is False

    def test_terminal_status_record_not_counted(self, reg):
        # Background and matching, but COMPLETED (not running) -> not counted; the
        # record is kept by complete_task, so this exercises the status filter.
        reg.start_task("s1", "task-1", "agent", "bg", tool_use_id="tu-1")
        reg.mark_sdk_background_task("s1", "task-1")
        reg.complete_task("s1", "task-1", "completed")
        assert reg.running_background_task_for_tool_use("s1", "tu-1") is False


class TestClearAndNoOps:
    def test_clear_session(self, reg):
        reg.start_task("s1", "t1", "agent", "x")
        reg.start_task("s2", "t2", "agent", "y")
        reg.clear_session("s1")
        assert reg.get_all("s1") == []
        # Other sessions untouched.
        assert len(reg.get_all("s2")) == 1


    def test_reset_all(self, reg):
        reg.start_task("s1", "t1", "agent", "x")
        reg.start_task("s2", "t2", "agent", "y")
        reg.reset_all()
        assert reg.get_all("s1") == []
        assert reg.get_all("s2") == []


# =============================================================================
# Failure retention: get_visible surfaces reaped/dead tasks past clear_session
# =============================================================================

class TestRecentTerminalRetention:
    """The fix for "a background task vanished from the UI with no failed
    indication".

    When the pooled SDK client dies, force-cleanup reaps the session's running
    tasks to "killed" (``complete_task``) and then immediately ``clear_session``
    wipes the live ``_tasks`` map — so the very next ``/live`` poll saw no tasks
    and the taskbar row dropped silently. A FAILURE terminal status ("error"/
    "killed") is now retained for a short window in ``_recent_terminal`` and
    surfaced by ``get_visible`` (the ``/live`` DISPLAY view) even after
    ``clear_session``. ``get_active`` (the running-only control-flow view) is
    unchanged. A normal "completed" is retained too, but only for the much
    shorter ``_RECENT_COMPLETED_WINDOW_SECONDS`` — just long enough to bridge
    the completion -> ``unpark_pending`` hand-off gap so ``/live`` never reads
    fully idle mid-hand-off (which stopped the poller / classified a loading
    session as idle and stranded the unpark follow-up in a dead UI).
    """

    def test_killed_survives_clear_session_in_get_visible(self, reg):
        # Reproduces the exact force-cleanup sequence at the registry level.
        reg.start_task("s1", "bg1", "agent", "background work")
        assert [t["id"] for t in reg.get_active("s1")] == ["bg1"]
        # Reap to killed (what force-cleanup does), then clear the live bucket.
        reg.complete_task("s1", "bg1", "killed")
        reg.clear_session("s1")
        # Running-only view is empty (task is gone from _tasks)...
        assert reg.get_active("s1") == []
        # ...but the DISPLAY view still surfaces the failure for the window.
        visible = reg.get_visible("s1")
        assert [t["id"] for t in visible] == ["bg1"]
        assert visible[0]["status"] == "killed"
        assert visible[0]["kind"] == "agent"


    def test_completed_retained_briefly_for_unpark_handoff(self, reg):
        # Regression: unparked-while-away session loaded as idle. In the gap
        # between complete_task (task drops from get_active) and the follow-up
        # turn's unpark_pending latch, /live read (is_streaming=false,
        # activeTasks=[], unpark_pending=false) — a poll landing there stopped
        # the poller and a session load classified the session idle, so the
        # unpark follow-up streamed into a dead UI until a manual refresh.
        # A clean completion must therefore stay visible briefly.
        reg.start_task("s1", "bg1", "agent", "done well")
        reg.complete_task("s1", "bg1", "completed")
        reg.clear_session("s1")
        assert reg.get_active("s1") == []  # control flow: gone immediately
        visible = reg.get_visible("s1")
        assert [t["id"] for t in visible] == ["bg1"]
        assert visible[0]["status"] == "completed"


    def test_failure_stays_visible_past_the_completed_display_window(self, reg):
        # A failure aged past the SHORT display window is still on the taskbar
        # — it gets the long display window so the user actually sees it.
        reg.start_task("s1", "bg1", "agent", "boom")
        reg.complete_task("s1", "bg1", "killed")
        entry = reg._recent_terminal["s1"]["bg1"]
        assert entry["ttl"] == _RECENT_TERMINAL_WINDOW_SECONDS
        entry["recorded_at"] -= _COMPLETED_VISIBLE_WINDOW_SECONDS + 1.0
        assert [t["id"] for t in reg.get_visible("s1")] == ["bg1"]

    def test_get_visible_merges_running_and_failed(self, reg):
        reg.start_task("s1", "live", "agent", "still going")
        reg.start_task("s1", "dead", "shell", "crashed")
        reg.complete_task("s1", "dead", "killed")
        # Deterministic newest-first ordering by startedAt.
        reg._tasks["s1"]["live"]["started_at"] = "2024-01-02T00:00:00+00:00"
        reg._recent_terminal["s1"]["dead"]["task"]["startedAt"] = "2024-01-01T00:00:00+00:00"
        visible = reg.get_visible("s1")
        assert [t["id"] for t in visible] == ["live", "dead"]
        # get_active stays running-only — control flow is unaffected.
        assert [t["id"] for t in reg.get_active("s1")] == ["live"]


    def test_retention_expires_after_window(self, reg):
        reg.start_task("s1", "bg1", "agent", "background work")
        reg.complete_task("s1", "bg1", "killed")
        reg.clear_session("s1")
        assert [t["id"] for t in reg.get_visible("s1")] == ["bg1"]
        # Age the retained entry past the window — the next read prunes it.
        reg._recent_terminal["s1"]["bg1"]["recorded_at"] = 0.0
        assert reg.get_visible("s1") == []
        # The empty bucket is dropped rather than lingering forever.
        assert "s1" not in reg._recent_terminal


# =============================================================================
# TaskList MCP tool envelope
# =============================================================================

def _build_task_list_handler(session_id):
    """Build the builtins MCP server and return the TaskList tool's async handler.

    Captures the tools list passed to create_tool_server so we can invoke the
    real handler directly without standing up an MCP transport. create_builtin_tools_server
    imports create_tool_server lazily from app.mcp.inproc, so we patch it there.
    """
    import app.mcp.inproc as sdk
    import app.mcp.builtin_tools as bt

    captured = {}
    real_create = sdk.create_tool_server

    def _spy(name, version, tools):
        captured["tools"] = tools
        return real_create(name=name, version=version, tools=tools)

    with patch.object(sdk, "create_tool_server", side_effect=_spy):
        bt.create_builtin_tools_server(session_id=session_id, profile_id="p", project_id=None)

    tools = {t.name: t for t in captured["tools"]}
    assert "TaskList" in tools, "TaskList tool was not registered"
    return tools["TaskList"].handler


def _parse_envelope(result):
    """Pull the JSON payload out of the SDK MCP _ok/_err envelope."""
    return json.loads(result["content"][0]["text"])


class TestTaskListTool:

    @pytest.mark.asyncio
    async def test_returns_running_and_count(self):
        task_registry.reset_all()
        task_registry.start_task("sess", "t1", "agent", "live one")
        task_registry.start_task("sess", "t2", "shell", "finished one")
        task_registry.complete_task("sess", "t2", "completed")

        handler = _build_task_list_handler(session_id="sess")

        # Default include_finished=True -> both tasks, running_count counts only running.
        payload = _parse_envelope(await handler({}))
        assert payload["success"] is True
        assert payload["running_count"] == 1
        ids = {t["id"] for t in payload["tasks"]}
        assert ids == {"t1", "t2"}
        # Each task uses the camelCase wire shape.
        sample = payload["tasks"][0]
        assert set(sample.keys()) == {
            "id", "subject", "status", "kind", "summary", "startedAt",
            "updatedAt", "toolUseId",
        }

        # include_finished=False -> only running tasks.
        payload2 = _parse_envelope(await handler({"include_finished": False}))
        assert payload2["running_count"] == 1
        assert [t["id"] for t in payload2["tasks"]] == ["t1"]

        task_registry.reset_all()


# =============================================================================
# /live response carries activeTasks
# =============================================================================

class TestLiveActiveTasks:
    """V2: /live serves the persisted transcript plus lifecycle fields.

    ``activeTasks`` / ``unpark_pending`` are computed by
    ``lifecycle_state.compute`` straight from the task registry (the old
    in-memory live-store path is deleted) and attached to every local
    response. These tests drive the REAL endpoint with only ``require_transcript_session``
    and the cloud-relay check stubbed — registry, lifecycle compute and the
    (empty) DB loaders all run for real.
    """

    @staticmethod
    async def _call_live(session_id):
        from app.api import sessions as sessions_api

        fake_session = {"id": session_id, "title": "T"}
        with patch.object(
            sessions_api, "require_transcript_session", new=AsyncMock(return_value=fake_session)
        ):
            return await sessions_api.get_live_session(
                request=object(),
                session_id=session_id,
                token="tok",
            )

    @pytest.mark.asyncio
    async def test_live_includes_active_tasks_for_session(self):
        """The /live endpoint attaches a top-level activeTasks field."""
        from app.core.task_registry import task_registry as tr

        session_id = "live-sess"
        tr.reset_all()
        tr.start_task(session_id, "bg1", "shell", "tail -f log")

        result = await self._call_live(session_id)

        assert isinstance(result, dict)
        assert "activeTasks" in result
        assert [t["id"] for t in result["activeTasks"]] == ["bg1"]
        assert result["activeTasks"][0]["kind"] == "shell"

        tr.reset_all()


    @pytest.mark.asyncio
    async def test_live_surfaces_reaped_failure_after_clear_session(self):
        """/live surfaces a dead background task as failed instead of vanishing.

        Reproduces the silent-vanish bug end-to-end at the endpoint: a task is
        reaped to "killed" and the registry's live bucket is cleared (what
        force-cleanup does), yet /live still carries the failed row in
        activeTasks because the endpoint reads the DISPLAY view (get_visible),
        which retains the failure for a window.
        """
        from app.core.task_registry import task_registry as tr

        session_id = "live-reaped"
        tr.reset_all()

        # Background task runs, then its SDK client dies: reap to killed + clear.
        tr.start_task(session_id, "bg1", "agent", "doomed work")
        tr.complete_task(session_id, "bg1", "killed")
        tr.clear_session(session_id)
        assert tr.get_active(session_id) == []  # gone from the running-only view

        result = await self._call_live(session_id)

        # The failed row is surfaced (not silently dropped) with its killed status.
        assert [t["id"] for t in result["activeTasks"]] == ["bg1"]
        assert result["activeTasks"][0]["status"] == "killed"

        # Once the retention window lapses, the row ages out of activeTasks.
        tr._recent_terminal[session_id]["bg1"]["recorded_at"] = 0.0
        result2 = await self._call_live(session_id)
        assert result2["activeTasks"] == []

        tr.reset_all()


# =============================================================================
# get_task accessor
# =============================================================================


# =============================================================================
# TaskGet tool + registry-aware TaskOutput / TaskStop
# =============================================================================

def _build_builtin_handlers(session_id):
    """Build the builtins server and return {tool_name: async handler}."""
    import app.mcp.inproc as sdk
    import app.mcp.builtin_tools as bt

    captured = {}
    real_create = sdk.create_tool_server

    def _spy(name, version, tools):
        captured["tools"] = tools
        return real_create(name=name, version=version, tools=tools)

    with patch.object(sdk, "create_tool_server", side_effect=_spy):
        bt.create_builtin_tools_server(
            session_id=session_id, profile_id="p", project_id=None
        )
    return {t.name: t.handler for t in captured["tools"]}


class TestTaskGetTool:


    @pytest.mark.asyncio
    async def test_returns_agent_task_record(self):
        task_registry.reset_all()
        task_registry.start_task("sess", "a1", "agent", "background agent", summary="working")
        handlers = _build_builtin_handlers(session_id="sess")
        payload = _parse_envelope(await handlers["TaskGet"]({"task_id": "a1"}))
        assert payload["success"] is True
        assert payload["task"]["id"] == "a1"
        assert payload["task"]["kind"] == "agent"
        # No Monitor shell process backs this id -> no live-process fields.
        assert "running" not in payload
        task_registry.reset_all()


class TestRegistryAwareOutputStop:
    @pytest.mark.asyncio
    async def test_task_output_falls_back_to_agent_record(self):
        task_registry.reset_all()
        task_registry.start_task("sess", "a1", "agent", "agent task", summary="mid")
        handlers = _build_builtin_handlers(session_id="sess")
        payload = _parse_envelope(await handlers["TaskOutput"]({"task_id": "a1"}))
        assert payload["success"] is True
        assert payload["kind"] == "agent"
        assert payload["status"] == "running"
        assert payload["lines"] == []
        assert "note" in payload
        task_registry.reset_all()


    @pytest.mark.asyncio
    async def test_task_stop_stops_the_sessions_own_subagent(self, monkeypatch):
        """#1805: an agent stops a local subagent it started, as the card's Stop does."""
        from unittest.mock import AsyncMock

        from app.core import provider_agent_supervisor as supervisor
        from app.core.task_registry import AGENT_STOP_REASON, PARENT_AGENT_STOP_SUMMARY

        task_registry.reset_all()
        supervisor.reset()
        kill = AsyncMock(return_value="killed")
        monkeypatch.setattr(supervisor, "_kill_worker_session", kill)
        monkeypatch.setattr(supervisor, "settle_killed_worker", AsyncMock())
        monkeypatch.setattr(supervisor, "_cancel_worker_prompts", AsyncMock())
        monkeypatch.setattr("app.db.remote_tasks.get_dispatch", lambda _id: None)
        task_registry.start_task("sess", "a1", "agent", "agent task")
        supervisor.register_worker(supervisor.WorkerRecord(
            parent_session_id="sess", worker_session_id="a1", task_id="a1", tool_use_id="a1"))
        try:
            handlers = _build_builtin_handlers(session_id="sess")
            payload = _parse_envelope(await handlers["TaskStop"]({"task_id": "a1"}))
            assert payload["success"] is True, payload
            assert payload["kind"] == "agent" and payload["running"] is False
            assert payload["reason"] == AGENT_STOP_REASON
            kill.assert_awaited_once_with("a1", reason=AGENT_STOP_REASON)
            record = task_registry.get_task("sess", "a1")
            assert record["status"] == "killed"
            assert record["reason"] == AGENT_STOP_REASON
            assert record["summary"] == PARENT_AGENT_STOP_SUMMARY
            assert supervisor.get_worker("sess", "a1") is None
        finally:
            supervisor.reset()
            task_registry.reset_all()

    @pytest.mark.asyncio
    async def test_task_stop_refuses_a_subagent_another_agent_started(self, monkeypatch):
        """A nested worker is listed on the root only for routing: not stopped."""
        task_registry.reset_all()
        monkeypatch.setattr("app.db.remote_tasks.get_dispatch", lambda _id: None)
        task_registry.start_task("sess", "n1", "agent", "nested worker")
        handlers = _build_builtin_handlers(session_id="sess")
        payload = _parse_envelope(await handlers["TaskStop"]({"task_id": "n1"}))
        assert payload["success"] is False
        assert "another agent" in payload["error"]
        assert task_registry.get_task("sess", "n1")["status"] == "running"
        task_registry.reset_all()

    @pytest.mark.asyncio
    async def test_task_stop_refuses_another_sessions_subagent(self):
        task_registry.reset_all()
        task_registry.start_task("other", "a1", "agent", "agent task")
        handlers = _build_builtin_handlers(session_id="sess")
        payload = _parse_envelope(await handlers["TaskStop"]({"task_id": "a1"}))
        assert payload["success"] is False
        assert "different session" in payload["error"]
        assert task_registry.get_task("other", "a1")["status"] == "running"
        task_registry.reset_all()
