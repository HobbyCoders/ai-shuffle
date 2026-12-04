"""Worker start-up, ownership and end-of-turn reporting (2026-09-05 audit).

Five defects, one lifecycle:

* **A** a worker whose provider connection never opened sat "started" for
  ~900s before anyone was told — ten of them across seven sessions, about 2.7
  hours of parked time. It is now failed at a first-frame deadline and
  re-dispatched once.
* **B** a ``mode='sync'`` Task blocked its parent turn for 15m03s and 19m28s on
  the same zero-frame failure. It now has a hard cap and returns.
* **C** eleven workers died on one org's 500k tokens-per-minute ceiling.
  Capacity refusals are now rescheduled, and admission counts workers per
  provider credential — over the cap a dispatch queues instead of failing.
* **D** a worker's worker was registered, chipped, woken and steered on the
  ROOT session, which never dispatched it; the owner meanwhile ended its turn
  waiting for a wake that went somewhere else.
* **E** a worker that ended its turn with a Monitor still running was booked
  ``completed`` with its interim sentence as the whole report.

Nothing here spawns a session or touches a network: ``turn_manager`` and the DB
layer are stubbed exactly as in ``test_provider_agent``. The task registry is
the real one — its ownership predicates are the thing under test.
"""

import asyncio
import re
import time
from unittest.mock import patch

import pytest

from tests.conftest import async_twin

import app.core.task_dispatch as td
from app.core import provider_agent as pa
from app.core import provider_agent_supervisor as sup
from app.core.provider_agent import WorkerOutcome
from app.core.session_pool import AdmissionSnapshot
from app.core.task_registry import task_registry


# ---------------------------------------------------------------------------
# provider_agent-level fixtures
# ---------------------------------------------------------------------------

class _FakePool:
    """A pool with room; only the provider ceiling can hold anything back."""

    def admission_snapshot(self, lane="delegated"):
        return AdmissionSnapshot(
            refusal=None, in_pool=0, delegated_in_pool=0,
            native_in_pool=0, lane=lane,
        )

    def peek(self, session_id):
        return None


@pytest.fixture(autouse=True)
def _roomy_pool(monkeypatch):
    """Never let a real ``admission_snapshot`` (psutil, process walks) run here.

    Every ceiling under test in this module is a task-dispatch one; the pool's
    own guards are covered in ``test_task_dispatch_admission``.
    """
    from app.core import session_pool

    monkeypatch.setattr(session_pool, "_session_pool", _FakePool(), raising=False)


class _FakeTurnManager:
    def __init__(self):
        self.submitted = []
        self.interrupts = []
        #: Set by a test to stall ``wait_session_idle`` forever.
        self.hang = False
        #: Called with the worker's session id on the FIRST idle wait — the
        #: only hook a test has for "the worker's turn is under way", which is
        #: where a worker would start a Monitor of its own.
        self.on_wait = None
        self.waits = 0
        self._waited = False

    def submit(self, session_id, source, **kwargs):
        self.submitted.append({
            "session_id": session_id, "source": source,
            "payload": kwargs.get("payload"),
        })
        return "turn-1"

    async def wait_session_idle(self, session_id, timeout=300.0):
        self.waits += 1
        if self.on_wait is not None and not self._waited:
            self._waited = True
            self.on_wait(session_id)
        if self.hang:
            await asyncio.sleep(3600)
        return True

    def interrupt(self, session_id, mode, **kwargs):
        self.interrupts.append((session_id, mode))
        return None


@pytest.fixture
def worker_env(monkeypatch, tmp_path, session_factory):
    """Stub every out-of-process dependency of ``dispatch_worker``."""
    from app.core import project_resolver
    from app.core import turn_manager as tm_mod
    from app.core import turn_scheduler as ts_mod
    from app.db import database as db

    fake_tm = _FakeTurnManager()
    checkout = tmp_path / "repo"
    checkout.mkdir(parents=True)
    captured_wakes = []

    async def _on_task_terminal(session_id, frame):
        captured_wakes.append((session_id, dict(frame)))
        return None

    monkeypatch.setattr(ts_mod, "on_task_terminal", _on_task_terminal)
    monkeypatch.setattr(tm_mod, "submit", fake_tm.submit)
    monkeypatch.setattr(tm_mod, "submit_async", async_twin(fake_tm.submit))
    monkeypatch.setattr(tm_mod, "wait_session_idle", fake_tm.wait_session_idle)
    monkeypatch.setattr(tm_mod, "interrupt", fake_tm.interrupt)
    monkeypatch.setattr(tm_mod, "interrupt_async", async_twin(fake_tm.interrupt))
    monkeypatch.setattr(db, "update_session", lambda session_id, **kw: None)
    monkeypatch.setattr(
        db, "get_session", lambda sid: {"id": sid, "project_id": "task-project", "worktree_path": str(checkout)}
    )
    for session_id in ("root-1", "owner-1", "parent-1"):
        session_factory(session_id)

    def create_session(**kw):
        session_factory(kw["session_id"], parent_session_id=kw.get("parent_session_id"))
        return {"id": kw["session_id"]}

    monkeypatch.setattr(db, "create_session", create_session)
    monkeypatch.setattr(
        db, "set_session_branch", lambda session_id, branch, project_v2_id=None: None
    )
    monkeypatch.setattr(
        project_resolver, "resolve_existing_cwd", lambda row: str(checkout)
    )
    monkeypatch.setattr(project_resolver, "resolve_project_v2",
                        lambda row: {"id": "task-project", "path": str(checkout)})
    monkeypatch.setattr(
        pa, "final_turn_outcome",
        lambda sid: {
            "usage": {}, "error": None, "interrupted": False, "terminal_found": True,
        },
    )
    monkeypatch.setattr(pa, "final_assistant_text", lambda sid: "the report")
    monkeypatch.setattr(pa, "WAIT_SLICE_SECONDS", 0.01)
    monkeypatch.setattr(pa, "PARK_RECHECK_SECONDS", 0.01)

    class _Env:
        tm = fake_tm
        cwd = str(checkout)
        #: ``(session_id, frame)`` for every ``turn_scheduler.on_task_terminal``
        #: call — i.e. every parent this dispatch actually woke.
        wakes = captured_wakes

    yield _Env()

    for sid in ("root-1", "owner-1", "parent-1"):
        task_registry.clear_session(sid)
    sup.reset()
    pa.reset_worker_sessions()


def _run(coro):
    return asyncio.run(coro)


# ===========================================================================
# A — the first-frame watchdog
# ===========================================================================

class TestFirstFrameWatchdog:
    """``frames_forwarded == 0`` is the harness saying "it never connected"."""

    def test_a_worker_that_streams_nothing_is_failed_at_the_deadline(
        self, worker_env, mock_db
    ):
        worker_env.tm.hang = True

        outcome = _run(pa.dispatch_worker(
            parent_session_id="parent-1",
            profile_id="p1",
            prompt="go",
            label="silent",
            first_frame_seconds=0.05,
        ))

        assert outcome.ok is False
        assert outcome.frames_forwarded == 0
        assert outcome.killed is False
        assert "forwarded no output" in outcome.error
        # The registry row distinguishes a watchdog stop from a preflight
        # failure because the provider-side request state is unknown.
        record = task_registry.get_task("parent-1", outcome.session_id)
        assert record["status"] == "error"
        assert record["summary"].startswith("worker stopped before first output:")
        # And the wedged turn is stopped rather than left running.
        assert worker_env.tm.interrupts == [(outcome.session_id, "stop")]

    def test_a_working_worker_is_never_bounded_by_it(self, worker_env, mock_db):
        """One frame retires the deadline; a slow worker is not a dead one."""
        seen = {}

        async def _wait(session_id, timeout=300.0):
            seen["timeout"] = timeout
            return True

        from app.core import turn_manager as tm_mod

        with patch.object(tm_mod, "wait_session_idle", _wait):
            outcome = _run(pa.dispatch_worker(
                parent_session_id="parent-1",
                profile_id="p1",
                prompt="go",
                first_frame_seconds=0.05,
            ))

        assert outcome.ok is True
        # The underlying idle wait still gets no ceiling of its own.
        assert seen["timeout"] == float("inf")

    @pytest.mark.parametrize("row_type, expect_stop", [
        # Reasoning, tool-argument and usage rows prove the provider is
        # answering even though the parent card never mirrors them (#1418).
        ("assistant.thinking_delta", False),
        ("tool.input_delta", False),
        ("turn.usage", False),
        # The provider accepted the request and is streaming, though nothing
        # else is visible yet: encrypted-only reasoning.
        ("turn.provider_alive", False),
        # turn.started is written before any provider request exists.
        ("turn.started", True),
    ])
    def test_provider_progress_holds_off_the_watchdog(
        self, worker_env, mock_db, row_type, expect_stop,
    ):
        from app.core import turn_manager as tm_mod
        from app.db import session_events

        async def _reasoning_worker(session_id, timeout=300.0):
            # The row lands right before the deadline, between two feed polls:
            # only the watchdog's own catch-up read can see it in time.
            session_events.append_events(
                session_id, [{"type": row_type, "payload": {"text": "hmm"}}],
            )
            await asyncio.sleep(0.4)
            return True

        with patch.object(tm_mod, "wait_session_idle", _reasoning_worker):
            outcome = _run(pa.dispatch_worker(
                parent_session_id="parent-1",
                profile_id="p1",
                prompt="go",
                label="thinker",
                first_frame_seconds=0.05,
            ))

        assert outcome.frames_forwarded == 0
        if expect_stop:
            assert outcome.ok is False
            assert "forwarded no output" in outcome.error
            assert worker_env.tm.interrupts == [(outcome.session_id, "stop")]
        else:
            assert outcome.ok is True
            assert worker_env.tm.interrupts == []

    def test_the_deadline_can_be_disabled(self, worker_env, mock_db, monkeypatch):
        from app.core import config as cfg

        monkeypatch.setattr(
            cfg.settings, "task_worker_first_frame_seconds", 0, raising=False
        )
        # Off the subscription: the loop guard's worker cap does not apply
        # (tests/core/test_loop_guard.py covers it).
        from app.core import claude_auth_mode
        monkeypatch.setattr(claude_auth_mode, "current_mode", lambda: claude_auth_mode.MODE_CLOUD)
        first, hard, _guarded = pa._worker_deadlines(True, None, None)
        assert first == 0.0 and hard == 0.0


class TestZeroFrameRedispatch:
    """A worker that never started is re-dispatched with the same brief."""

    @pytest.fixture(autouse=True)
    def _clean(self):
        td._PENDING_ADMISSIONS.clear()
        td._ADMISSION_LOCK = None
        yield
        td._PENDING_ADMISSIONS.clear()
        td._ADMISSION_LOCK = None

    @staticmethod
    async def _run_retries(dispatcher, *, background=True, label="brief", **over):
        kwargs = dict(
            parent_session_id="root-1",
            profile_id="p1",
            prompt="the brief",
            label=label,
            worker_session_id="w-1",
        )
        return await td._dispatch_worker_with_retries(
            kwargs=kwargs,
            background=background,
            lane="native",
            provider_id=None,
            parent_session_id="root-1",
            dispatcher=dispatcher,
            **over,
        )

    def test_a_zero_frame_failure_is_re_dispatched_exactly_once(self, monkeypatch):
        from app.core import config as cfg

        monkeypatch.setattr(cfg.settings, "task_worker_start_retries", 1, raising=False)
        monkeypatch.setattr(td, "_START_RETRY_BACKOFF_SECONDS", 0.01)
        calls = []

        async def dispatcher(**kwargs):
            calls.append(kwargs)
            return WorkerOutcome(
                ok=False,
                session_id=kwargs["worker_session_id"],
                error="RemoteProtocolError: peer closed connection",
                frames_forwarded=0,
            )

        outcome = _run(self._run_retries(dispatcher))

        assert outcome.ok is False
        assert len(calls) == 2, "one retry, not a loop"
        # Same brief, new worker session, and the retry is visible as its own
        # task row rather than silently reusing the first attempt's card.
        assert calls[0]["prompt"] == calls[1]["prompt"] == "the brief"
        assert calls[0]["worker_session_id"] != calls[1]["worker_session_id"]
        assert calls[1]["label"] == "brief · retry 1"
        assert calls[1]["launch_tool_use_id"] is None

    def test_the_retry_gets_double_the_first_frame_leash(self, monkeypatch):
        """A late first token and a dead connection look identical from here.

        So the retry is given twice the deadline: a slow reasoning model
        survives it, a connection that never opens fails both.
        """
        from app.core import config as cfg

        monkeypatch.setattr(cfg.settings, "task_worker_start_retries", 1, raising=False)
        monkeypatch.setattr(
            cfg.settings, "task_worker_first_frame_seconds", 90.0, raising=False
        )
        monkeypatch.setattr(td, "_START_RETRY_BACKOFF_SECONDS", 0.01)
        calls = []

        async def dispatcher(**kwargs):
            calls.append(kwargs)
            return WorkerOutcome(
                ok=False,
                session_id=kwargs["worker_session_id"],
                error="RemoteProtocolError: peer closed connection",
                frames_forwarded=0,
            )

        _run(self._run_retries(dispatcher))

        assert calls[0].get("first_frame_seconds") is None, "attempt 1 takes the default"
        assert calls[1]["first_frame_seconds"] == 180.0

    def test_the_doomed_attempts_wake_is_suppressed(self, monkeypatch):
        """Only the attempt that settles the dispatch spends a parent turn."""
        from app.core import config as cfg

        monkeypatch.setattr(cfg.settings, "task_worker_start_retries", 1, raising=False)
        monkeypatch.setattr(td, "_START_RETRY_BACKOFF_SECONDS", 0.01)
        verdicts = []

        async def dispatcher(**kwargs):
            predicate = kwargs["suppress_caller_wake"]
            # This is what ``dispatch_worker``'s ``finally`` asks.
            verdicts.append(predicate("error", "connection reset", 0))
            return WorkerOutcome(
                ok=False,
                session_id=kwargs["worker_session_id"],
                error="connection reset",
                frames_forwarded=0,
            )

        _run(self._run_retries(dispatcher))

        assert verdicts == [True, False], (
            "the first attempt is about to be retried, the second is final"
        )

    def test_a_worker_that_ran_is_never_re_dispatched(self, monkeypatch):
        from app.core import config as cfg

        monkeypatch.setattr(cfg.settings, "task_worker_start_retries", 1, raising=False)
        calls = []

        async def dispatcher(**kwargs):
            calls.append(kwargs)
            return WorkerOutcome(
                ok=False,
                session_id="w-1",
                error="the model gave up half way",
                frames_forwarded=17,
            )

        outcome = _run(self._run_retries(dispatcher))

        assert outcome.ok is False
        assert len(calls) == 1, "repeating real work is not free"

    def test_no_first_frame_watchdog_is_never_re_dispatched(self, monkeypatch):
        """An interrupted admitted worker may already have provider work in flight."""
        from app.core import config as cfg

        monkeypatch.setattr(cfg.settings, "task_worker_start_retries", 1, raising=False)
        calls = []
        wakes = []

        async def dispatcher(**kwargs):
            calls.append(kwargs)
            wakes.append(kwargs["suppress_caller_wake"](
                "error", "The worker forwarded no output within 90s.", 0
            ))
            return WorkerOutcome(
                ok=False,
                session_id=kwargs["worker_session_id"],
                error="The worker forwarded no output within 90s.",
                frames_forwarded=0,
            )

        outcome = _run(self._run_retries(dispatcher))

        assert outcome.ok is False
        assert len(calls) == 1
        # The final watchdog failure still wakes the parent; only a real retry
        # is allowed to suppress an intermediate attempt's wake.
        assert wakes == [False]

    def test_actual_watchdog_dispatch_does_not_launch_a_replacement(
        self, worker_env, mock_db, monkeypatch
    ):
        """The real producer path leaves a late-settling child as one child."""
        from app.core import config as cfg

        monkeypatch.setattr(cfg.settings, "task_worker_start_retries", 1, raising=False)
        worker_env.tm.hang = True
        calls = []

        async def producer(**kwargs):
            calls.append(kwargs)
            return await pa.dispatch_worker(**kwargs)

        outcome = _run(td._dispatch_worker_with_retries(
            kwargs=dict(
                parent_session_id="root-1",
                profile_id="p1",
                prompt="the brief",
                label="brief",
                worker_session_id="w-1",
                first_frame_seconds=0.01,
            ),
            background=True,
            lane="native",
            provider_id=None,
            parent_session_id="root-1",
            dispatcher=producer,
        ))

        assert outcome.ok is False
        assert "forwarded no output" in outcome.error
        assert outcome.frames_forwarded == 0
        assert len(calls) == 1

    def test_user_stop_between_transport_attempts_cancels_the_retry(self, monkeypatch):
        from app.core import config as cfg

        monkeypatch.setattr(cfg.settings, "task_worker_start_retries", 1, raising=False)
        monkeypatch.setattr(td, "_START_RETRY_BACKOFF_SECONDS", 0.01)
        calls = []

        async def dispatcher(**kwargs):
            calls.append(kwargs)
            task_registry.mark_user_stopped("root-1")
            return WorkerOutcome(
                ok=False,
                session_id=kwargs["worker_session_id"],
                error="RemoteProtocolError: peer closed connection",
                frames_forwarded=0,
            )

        try:
            outcome = _run(self._run_retries(dispatcher))
        finally:
            task_registry.clear_user_stop("root-1")

        assert outcome.ok is False
        assert outcome.killed is True
        assert len(calls) == 1

    def test_a_torn_down_worker_is_never_re_dispatched(self, monkeypatch):
        from app.core import config as cfg

        monkeypatch.setattr(cfg.settings, "task_worker_start_retries", 1, raising=False)
        calls = []

        async def dispatcher(**kwargs):
            calls.append(kwargs)
            return WorkerOutcome(
                ok=False,
                session_id="w-1",
                error="The worker was stopped (stop-all) before it finished.",
                frames_forwarded=0,
                killed=True,
            )

        _run(self._run_retries(dispatcher))
        assert len(calls) == 1, "a Stop is the answer, not a transport hiccup"

    def test_a_hopeless_start_failure_is_never_re_dispatched(self, monkeypatch):
        from app.core import config as cfg

        monkeypatch.setattr(cfg.settings, "task_worker_start_retries", 1, raising=False)
        calls = []

        async def dispatcher(**kwargs):
            calls.append(kwargs)
            return WorkerOutcome(
                ok=False,
                session_id="w-1",
                error=(
                    "Model provider 'OpenAI' has no credentials configured, so "
                    "the worker would fail at connect."
                ),
                frames_forwarded=0,
            )

        _run(self._run_retries(dispatcher))
        assert len(calls) == 1

    def test_the_sync_lane_does_not_silently_retry(self, monkeypatch):
        """B: a live caller gets the failure to act on, not another block."""
        from app.core import config as cfg

        monkeypatch.setattr(cfg.settings, "task_worker_start_retries", 1, raising=False)
        calls = []

        async def dispatcher(**kwargs):
            calls.append(kwargs)
            return WorkerOutcome(
                ok=False, session_id="w-1", error="connection reset",
                frames_forwarded=0,
            )

        _run(self._run_retries(dispatcher, background=False))
        assert len(calls) == 1


# ===========================================================================
# B — the synchronous hard cap
# ===========================================================================

class TestSyncCap:

    def test_a_sync_worker_that_never_finishes_returns_instead_of_blocking(
        self, worker_env, mock_db
    ):
        worker_env.tm.hang = True

        outcome = _run(pa.dispatch_worker(
            parent_session_id="parent-1",
            profile_id="p1",
            prompt="go",
            background=False,
            # No first-frame watchdog, so only the wall-clock cap can end this.
            first_frame_seconds=0,
            max_wall_seconds=0.05,
        ))

        assert outcome.ok is False
        assert "did not finish within the" in outcome.error
        # It was stopped, so nothing tells the parent it is still running or
        # to re-dispatch it (#408).
        assert "was stopped" in outcome.error
        assert "re-dispatch" not in outcome.error.lower()
        assert worker_env.tm.interrupts == [(outcome.session_id, "stop")]

    def test_background_gets_no_hard_cap_by_default(self, mock_db, monkeypatch):
        # Off the subscription; on a Claude subscription the loop guard adds its
        # default worker cap (tests/core/test_loop_guard.py).
        from app.core import claude_auth_mode
        monkeypatch.setattr(claude_auth_mode, "current_mode", lambda: claude_auth_mode.MODE_CLOUD)
        first, hard, _guarded = pa._worker_deadlines(True, None, None)
        assert hard == 0.0, "a parked parent can be woken; it needs no ceiling"
        assert first > 0

    def test_sync_gets_one(self):
        first, hard, _guarded = pa._worker_deadlines(False, None, None)
        assert hard > 0
        assert first > 0

    def test_the_cap_bounds_the_retries_too(self, monkeypatch):
        """A "capacity, retrying" loop must not become the unbounded block."""
        import time as _time

        calls = []

        async def dispatcher(**kwargs):
            calls.append(kwargs)
            return WorkerOutcome(
                ok=False,
                session_id="w-1",
                error="Rate limit reached ... Please try again in 30s.",
                frames_forwarded=0,
            )

        from app.core import config as cfg

        monkeypatch.setattr(
            cfg.settings, "task_worker_rate_limit_retries", 5, raising=False
        )
        outcome = _run(td._dispatch_worker_with_retries(
            kwargs=dict(
                parent_session_id="root-1", profile_id="p1", prompt="go",
                label="x", worker_session_id="w-1",
            ),
            background=False,
            lane="native",
            provider_id=None,
            parent_session_id="root-1",
            dispatcher=dispatcher,
            overall_deadline=_time.monotonic() + 0.2,
        ))

        assert outcome.ok is False
        assert len(calls) == 1, "the 30s backoff does not fit inside the cap"


# ===========================================================================
# #408 — at the sync cap a live worker moves to the background
# ===========================================================================

@pytest.fixture
def handoff_caller(mock_db):
    """A caller session and a write-capable target, seeded BEFORE worker_env
    stubs the session table."""
    from app.db import database

    database.create_profile("root-agent", "Root Agent", None, {"model": "opus"})
    database.create_profile("helper", "Helper", None, {"model": "sonnet"})
    database.create_session(
        session_id="s-handoff", profile_id="root-agent", title="root"
    )
    yield "s-handoff"
    task_registry.clear_session("s-handoff")


class TestSyncHandoff:
    """The REAL sync lane (task_dispatch -> dispatch_worker) past a short cap."""

    CAP = 0.3

    @pytest.fixture(autouse=True)
    def _short_cap(self, monkeypatch):
        from app.core import config as cfg

        monkeypatch.setattr(
            cfg.settings, "task_worker_sync_max_seconds", self.CAP, raising=False
        )

    @staticmethod
    def _worker(progress: bool, release: "asyncio.Event", *, finish_after_move=False):
        """A worker turn that streams progress (or nothing) and runs until
        ``release`` is set; ``finish_after_move`` ends it on the next wait."""
        from app.db import session_events

        calls = []

        async def _wait(session_id, timeout=300.0):
            calls.append(session_id)
            if progress and len(calls) == 1:
                session_events.append_events(
                    session_id, [{"type": "turn.provider_alive", "payload": {}}],
                )
            if finish_after_move and len(calls) > 1:
                return True
            await release.wait()
            return True

        return _wait

    async def _dispatch(self, caller, mode="sync"):
        args = {"agent": "helper", "prompt": "go"}
        if mode:
            args["mode"] = mode
        return await asyncio.wait_for(td.dispatch_task_tool(
            args, caller_session_id=caller, caller_profile_id="root-agent",
        ), 10)

    @staticmethod
    async def _drain_background():
        pending = [t for t in list(td._BACKGROUND_TASKS) if not t.done()]
        if pending:
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), 10)

    def test_a_live_worker_moves_and_reports_once(
        self, handoff_caller, worker_env, monkeypatch
    ):
        from app.core import turn_manager as tm_mod

        async def scenario():
            release = asyncio.Event()
            monkeypatch.setattr(
                tm_mod, "wait_session_idle", self._worker(True, release)
            )
            payload = await self._dispatch(handoff_caller)

            assert payload["ok"] is True
            assert payload["mode"] == "background"
            assert payload["moved_to_background"] is True
            worker_id = payload["task_id"]
            assert payload["worker_session_id"] == worker_id
            assert "report_head" not in payload
            assert "Do not re-dispatch" in payload["note"]
            # The configured cap, not the attempt's remaining budget.
            assert f"at the {self.CAP:.0f}s limit" in payload["note"]
            # Still running: not stopped, nobody woken yet, and armed exactly
            # like a background dispatch (owner's lanes, spared at turn end).
            assert worker_env.tm.interrupts == []
            assert worker_env.wakes == []
            assert task_registry.is_own_background_task(handoff_caller, worker_id)
            record = sup.get_worker(handoff_caller, worker_id)
            assert record is not None and record.background is True
            assert task_registry.get_task(handoff_caller, worker_id)["status"] == "running"
            assert td._PENDING_ADMISSIONS.get(worker_id) is None

            release.set()
            await self._drain_background()
            await asyncio.sleep(0.05)
            return worker_id

        worker_id = _run(scenario())
        assert [(sid, f["task_id"], f["status"]) for sid, f in worker_env.wakes] == [
            (handoff_caller, worker_id, "completed")
        ]
        row = task_registry.get_task(handoff_caller, worker_id)
        assert row["status"] == "completed"
        assert row.get("reportPath"), "the woken parent can read the report"
        assert worker_env.tm.interrupts == []

    def test_a_worker_finishing_right_after_the_move_is_delivered_once(
        self, handoff_caller, worker_env, monkeypatch
    ):
        """The cap and the finish land together: one delivery, the background
        one, and no inline report beside it."""
        from app.core import turn_manager as tm_mod

        async def scenario():
            release = asyncio.Event()
            monkeypatch.setattr(
                tm_mod, "wait_session_idle",
                self._worker(True, release, finish_after_move=True),
            )
            payload = await self._dispatch(handoff_caller)
            await self._drain_background()
            await asyncio.sleep(0.05)
            return payload

        payload = _run(scenario())
        assert payload["moved_to_background"] is True
        assert "report_head" not in payload and "report" not in payload
        assert [f["task_id"] for _sid, f in worker_env.wakes] == [payload["task_id"]]

    def test_a_stuck_worker_still_fails_at_the_cap(
        self, handoff_caller, worker_env, monkeypatch
    ):
        """No progress by the cap: stopped, failed, and no phantom task."""
        from app.core import turn_manager as tm_mod

        async def scenario():
            release = asyncio.Event()
            monkeypatch.setattr(
                tm_mod, "wait_session_idle", self._worker(False, release)
            )
            try:
                return await self._dispatch(handoff_caller)
            finally:
                release.set()
                await self._drain_background()

        payload = _run(scenario())
        assert payload["ok"] is False
        assert payload["mode"] == "sync"
        assert "moved_to_background" not in payload
        assert "did not finish within the" in payload["error"]
        assert "re-dispatch" not in payload["error"].lower()
        worker_id = payload["worker_session_id"]
        assert worker_env.tm.interrupts == [(worker_id, "stop")]
        assert worker_env.wakes == []
        assert not task_registry.is_own_background_task(handoff_caller, worker_id)
        assert task_registry.has_unresolved_background_launches(handoff_caller) is False
        assert task_registry.get_task(handoff_caller, worker_id)["status"] == "error"

    def test_a_sync_worker_that_finishes_in_time_reports_inline(
        self, handoff_caller, worker_env, monkeypatch
    ):
        from app.core import turn_manager as tm_mod

        async def _quick(session_id, timeout=300.0):
            return True

        monkeypatch.setattr(tm_mod, "wait_session_idle", _quick)
        payload = _run(self._dispatch(handoff_caller))
        assert payload["ok"] is True and payload["mode"] == "sync"
        assert payload["report_head"] == "the report"
        assert "moved_to_background" not in payload
        assert worker_env.wakes == [], "an inline report is not also a wake"

    def test_the_parent_turn_ending_after_the_move_spares_the_worker(
        self, handoff_caller, worker_env, monkeypatch
    ):
        """Turn-end teardown kills foreground workers only; a moved one is not."""
        from app.core import turn_manager as tm_mod

        async def scenario():
            release = asyncio.Event()
            monkeypatch.setattr(
                tm_mod, "wait_session_idle", self._worker(True, release)
            )
            payload = await self._dispatch(handoff_caller)
            torn = await sup.teardown_workers(handoff_caller)
            release.set()
            await self._drain_background()
            await asyncio.sleep(0.05)
            return payload, torn

        payload, torn = _run(scenario())
        assert torn == []
        assert [(f["task_id"], f["status"]) for _sid, f in worker_env.wakes] == [
            (payload["task_id"], "completed")
        ]

    def test_a_cancelled_parent_before_the_cap_still_stops_the_worker(
        self, handoff_caller, worker_env, monkeypatch
    ):
        """Until the move the dispatch stays tied to the parent's call."""
        from app.core import turn_manager as tm_mod

        async def scenario():
            release = asyncio.Event()
            monkeypatch.setattr(
                tm_mod, "wait_session_idle", self._worker(True, release)
            )
            call = asyncio.ensure_future(self._dispatch(handoff_caller))
            for _ in range(200):
                if sup.live_workers(handoff_caller):
                    break
                await asyncio.sleep(0.005)
            worker_id = sup.live_workers(handoff_caller)[0].worker_session_id
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
            release.set()
            await self._drain_background()
            return worker_id

        worker_id = _run(scenario())
        assert (worker_id, "stop") in worker_env.tm.interrupts
        assert worker_env.wakes == []
        assert not task_registry.is_own_background_task(handoff_caller, worker_id)
        assert td._BACKGROUND_TASKS == set() or all(
            t.done() for t in td._BACKGROUND_TASKS
        )

    def test_a_parent_cancelled_right_after_the_move_still_gets_one_wake(
        self, handoff_caller, worker_env, monkeypatch
    ):
        """The admitted gap: the call is cancelled once the move has happened
        but before it returns. The worker is background by then, so it keeps
        running and its completion still reaches the parent exactly once."""
        from app.core import turn_manager as tm_mod

        original_move = pa.SyncHandoff.move
        holder = {}

        def move_then_cancel(self_, worker_session_id, seconds):
            original_move(self_, worker_session_id, seconds)
            holder["call"].cancel()

        monkeypatch.setattr(pa.SyncHandoff, "move", move_then_cancel)

        async def scenario():
            release = asyncio.Event()
            monkeypatch.setattr(
                tm_mod, "wait_session_idle", self._worker(True, release)
            )
            call = asyncio.ensure_future(self._dispatch(handoff_caller))
            holder["call"] = call
            with pytest.raises(asyncio.CancelledError):
                await call
            [record] = sup.live_workers(handoff_caller)
            assert record.background is True
            assert worker_env.tm.interrupts == []
            release.set()
            await self._drain_background()
            await asyncio.sleep(0.05)
            return record.worker_session_id

        worker_id = _run(scenario())
        assert worker_env.tm.interrupts == []
        assert [(sid, f["task_id"], f["status"]) for sid, f in worker_env.wakes] == [
            (handoff_caller, worker_id, "completed")
        ]

    def test_stop_reaches_a_moved_job(
        self, handoff_caller, worker_env, monkeypatch
    ):
        """A moved job is supervised like a background dispatch: the user's
        Stop on the session cancels it and the worker is stopped."""
        from app.core import turn_manager as tm_mod

        async def scenario():
            release = asyncio.Event()
            monkeypatch.setattr(
                tm_mod, "wait_session_idle", self._worker(True, release)
            )
            payload = await self._dispatch(handoff_caller)
            assert payload["moved_to_background"] is True
            jobs = [t for t in td._BACKGROUND_TASKS if not t.done()]
            assert len(jobs) == 1
            try:
                task_registry.mark_user_stopped(handoff_caller)
                await asyncio.wait_for(
                    asyncio.gather(*jobs, return_exceptions=True), 5
                )
            finally:
                task_registry.clear_user_stop(handoff_caller)
                release.set()
            return payload["task_id"], jobs[0]

        worker_id, job = _run(scenario())
        assert job.cancelled()
        assert (worker_id, "stop") in worker_env.tm.interrupts
        assert task_registry.get_task(handoff_caller, worker_id)["status"] == "killed"
        assert sup.get_worker(handoff_caller, worker_id) is None

    def test_no_move_when_the_background_limit_is_already_spent(
        self, handoff_caller, worker_env, monkeypatch
    ):
        """A loop-guard limit below the sync cap has run out by the time the
        cap fires: stop with the guard's own result, never "still running"."""
        from app.core import loop_guard
        from app.core import turn_manager as tm_mod

        monkeypatch.setattr(loop_guard, "session_origin", lambda sid: "automation")
        monkeypatch.setattr(loop_guard, "covers_worker", lambda provider_id, origin: True)
        monkeypatch.setattr(
            loop_guard, "worker_max_seconds", lambda provider_id, origin: 0.1
        )

        async def scenario():
            release = asyncio.Event()
            monkeypatch.setattr(
                tm_mod, "wait_session_idle", self._worker(True, release)
            )
            try:
                return await self._dispatch(handoff_caller)
            finally:
                release.set()
                await self._drain_background()

        payload = _run(scenario())
        assert payload["ok"] is False
        assert "moved_to_background" not in payload
        assert payload["error"].startswith("Loop guard:")
        worker_id = payload["worker_session_id"]
        assert worker_env.tm.interrupts == [(worker_id, "stop")]
        assert worker_env.wakes == []
        assert not task_registry.is_own_background_task(handoff_caller, worker_id)

    def test_omitted_mode_dispatches_a_coding_agent_in_the_background(
        self, handoff_caller, worker_env, monkeypatch
    ):
        from app.core import turn_manager as tm_mod

        async def scenario():
            release = asyncio.Event()
            monkeypatch.setattr(
                tm_mod, "wait_session_idle", self._worker(True, release)
            )
            payload = await self._dispatch(handoff_caller, mode=None)
            release.set()
            await self._drain_background()
            await asyncio.sleep(0.05)
            return payload

        payload = _run(scenario())
        assert payload["ok"] is True and payload["mode"] == "background"
        assert "moved_to_background" not in payload
        assert [f["task_id"] for _sid, f in worker_env.wakes] == [payload["task_id"]]


# ===========================================================================
# The subscription loop guard's per-worker time limit
# ===========================================================================

class TestLoopGuardWorkerCap:
    """Only work an unattended source started is timed by the loop guard, and
    the limit it reads is the current setting, not the one at dispatch."""

    @pytest.fixture
    def guard(self, monkeypatch):
        """A guard limit in seconds the test can change mid-run."""
        from app.core import loop_guard

        limit = {"seconds": 0.05}
        monkeypatch.setattr(
            loop_guard, "worker_max_seconds",
            lambda provider_id, origin: (
                limit["seconds"] if loop_guard.covers_worker(provider_id, origin) else 0.0
            ),
        )
        monkeypatch.setattr(pa, "LOOP_GUARD_RECHECK_SECONDS", 0.02)
        return limit

    @staticmethod
    def _origin(monkeypatch, origin):
        from app.core import loop_guard

        monkeypatch.setattr(loop_guard, "session_origin", lambda sid: origin)

    @staticmethod
    def _slow_worker(seconds):
        async def _wait(session_id, timeout=300.0):
            await asyncio.sleep(seconds)
            return True
        return _wait

    @staticmethod
    async def _dispatch(change=None, after=0.0):
        if change is not None:
            async def _later():
                await asyncio.sleep(after)
                change()
            asyncio.get_running_loop().create_task(_later())
        # Bounded, so a cap that never fires fails the test instead of hanging it.
        return await asyncio.wait_for(pa.dispatch_worker(
            parent_session_id="parent-1", profile_id="p1", prompt="go",
            background=True, first_frame_seconds=0,
        ), 10)

    def test_a_worker_a_chat_started_runs_past_the_limit(
        self, worker_env, mock_db, monkeypatch, guard
    ):
        from app.core import loop_guard
        from app.core import turn_manager as tm_mod
        from app.db import turns as turns_db

        # The owner's chat turn is the one calling Task.
        chat = turns_db.enqueue_turn("parent-1", "user", prompt="build it")
        turns_db.start_turn(chat["id"], "run-1")

        with patch.object(tm_mod, "wait_session_idle", self._slow_worker(0.3)):
            outcome = _run(self._dispatch())

        assert outcome.ok is True, outcome.error
        assert worker_env.tm.interrupts == []
        # Its turn carries the origin, so the hourly budget skips it too.
        [submitted] = worker_env.tm.submitted
        assert submitted["payload"] == {loop_guard.ORIGIN_KEY: "user"}
        assert loop_guard.check(
            outcome.session_id, "provider_agent", "delegated",
            origin=submitted["payload"][loop_guard.ORIGIN_KEY],
        ) is None

    def test_a_worker_an_automation_started_is_stopped_with_the_guard_text(
        self, worker_env, mock_db, monkeypatch, guard
    ):
        from app.core import loop_guard

        self._origin(monkeypatch, "automation")
        worker_env.tm.hang = True

        outcome = _run(self._dispatch())

        assert outcome.ok is False
        assert outcome.error.startswith("Loop guard:")
        assert "Settings > Providers > Claude > Policy" in outcome.error
        assert "in the background" not in outcome.error
        assert worker_env.tm.interrupts == [(outcome.session_id, "stop")]
        [submitted] = worker_env.tm.submitted
        assert submitted["payload"] == {loop_guard.ORIGIN_KEY: "automation"}

    def test_lowering_the_limit_stops_a_running_worker(
        self, worker_env, mock_db, monkeypatch, guard
    ):
        self._origin(monkeypatch, "wakeup")
        guard["seconds"] = 100.0
        worker_env.tm.hang = True

        outcome = _run(self._dispatch(
            change=lambda: guard.update(seconds=0.05), after=0.1,
        ))

        assert outcome.ok is False
        assert outcome.error.startswith("Loop guard:")
        assert worker_env.tm.interrupts == [(outcome.session_id, "stop")]

    @pytest.mark.parametrize("raised_to", [100.0, 0.0], ids=["raised", "off"])
    def test_raising_or_switching_off_the_limit_spares_a_running_worker(
        self, worker_env, mock_db, monkeypatch, guard, raised_to
    ):
        from app.core import turn_manager as tm_mod

        self._origin(monkeypatch, "automation")
        guard["seconds"] = 0.25

        with patch.object(tm_mod, "wait_session_idle", self._slow_worker(0.5)):
            outcome = _run(self._dispatch(
                change=lambda: guard.update(seconds=raised_to), after=0.05,
            ))

        assert outcome.ok is True, outcome.error
        assert worker_env.tm.interrupts == []


# ===========================================================================
# C — provider capacity
# ===========================================================================

class TestRateLimitParsing:

    @pytest.mark.parametrize("text,expected", [
        (
            "Rate limit reached for gpt-5.6-luna in organization org-JTwK2 on "
            "tokens per min (TPM): Limit 500000, Used 478023, Requested 30722. "
            "Please try again in 1.049s.",
            1.049,
        ),
        ("Rate limit reached ... Please try again in 980ms.", 0.98),
        ("429 Too Many Requests {'retry-after': '7'}", 7.0),
    ])
    def test_the_providers_own_hint_is_used(self, text, expected):
        assert pa.rate_limit_retry_after(text) == pytest.approx(expected)

    def test_a_transport_failure_is_not_a_capacity_refusal(self):
        text = "RemoteProtocolError: peer closed connection without sending body"
        assert pa.looks_rate_limited(text) is False
        assert pa.rate_limit_retry_after(text) is None

    def test_a_capacity_refusal_with_no_hint_is_still_capacity(self):
        assert pa.looks_rate_limited("Rate limit reached for gpt-5.6-luna") is True
        assert pa.rate_limit_retry_after("Rate limit reached for gpt-5.6-luna") is None

    def test_an_absurd_hint_is_refused(self):
        assert pa.rate_limit_retry_after(
            "Rate limit reached. Please try again in 4000s."
        ) is None


class TestRateLimitReschedule:

    @pytest.fixture(autouse=True)
    def _clean(self):
        td._PENDING_ADMISSIONS.clear()
        td._ADMISSION_LOCK = None
        yield
        td._PENDING_ADMISSIONS.clear()
        td._ADMISSION_LOCK = None

    def test_a_429_at_connect_is_rescheduled_with_backoff(self, monkeypatch):
        from app.core import config as cfg

        monkeypatch.setattr(
            cfg.settings, "task_worker_rate_limit_retries", 3, raising=False
        )
        monkeypatch.setattr(
            cfg.settings, "task_worker_rate_limit_backoff_cap_seconds", 0.2,
            raising=False,
        )
        monkeypatch.setattr(cfg.settings, "task_worker_start_retries", 0, raising=False)
        slept = []
        calls = []
        real_sleep = asyncio.sleep

        async def _sleep(delay, *a, **kw):
            slept.append(delay)
            return await real_sleep(0)

        monkeypatch.setattr(td.asyncio, "sleep", _sleep)

        async def dispatcher(**kwargs):
            calls.append(kwargs)
            if len(calls) < 3:
                return WorkerOutcome(
                    ok=False,
                    session_id=kwargs["worker_session_id"],
                    error=(
                        "Rate limit reached for gpt-5.6-luna in organization "
                        "org-JTwK2 on tokens per min (TPM): Limit 500000, Used "
                        "494784, Requested 16743. Please try again in 1.383s."
                    ),
                    frames_forwarded=0,
                )
            return WorkerOutcome(ok=True, session_id=kwargs["worker_session_id"])

        outcome = _run(td._dispatch_worker_with_retries(
            kwargs=dict(
                parent_session_id="root-1", profile_id="p1", prompt="go",
                label="research", worker_session_id="w-1",
            ),
            background=True,
            lane="native",
            provider_id=None,
            parent_session_id="root-1",
            dispatcher=dispatcher,
        ))

        assert outcome.ok is True, "a rescheduled worker eventually runs"
        assert len(calls) == 3
        # Backoff is seeded from the provider's own 1.383s and doubles, clamped
        # at the configured cap.
        assert slept == [pytest.approx(0.2), pytest.approx(0.2)]
        assert calls[1]["label"] == "research · retry 1"
        assert calls[2]["label"] == "research · retry 2"

    def test_the_reschedule_budget_is_bounded(self, monkeypatch):
        from app.core import config as cfg

        monkeypatch.setattr(
            cfg.settings, "task_worker_rate_limit_retries", 2, raising=False
        )
        monkeypatch.setattr(
            cfg.settings, "task_worker_rate_limit_backoff_cap_seconds", 0.01,
            raising=False,
        )
        calls = []

        async def dispatcher(**kwargs):
            calls.append(kwargs)
            return WorkerOutcome(
                ok=False,
                session_id=kwargs["worker_session_id"],
                error="Rate limit reached. Please try again in 1s.",
                frames_forwarded=0,
            )

        outcome = _run(td._dispatch_worker_with_retries(
            kwargs=dict(
                parent_session_id="root-1", profile_id="p1", prompt="go",
                label="x", worker_session_id="w-1",
            ),
            background=True,
            lane="native",
            provider_id=None,
            parent_session_id="root-1",
            dispatcher=dispatcher,
        ))

        assert outcome.ok is False
        assert len(calls) == 3, "the original plus two reschedules, then stop"

    @pytest.mark.parametrize("error", [
        "claude reported success: You've hit your session limit · resets "
        "11:10pm (America/New_York)",
        "claude reported success: Claude AI usage limit reached|1790812800",
        "provider returned HTTP 429: The usage limit has been reached",
        "provider returned HTTP 429: Usage limit reached: Rate limited",
    ])
    def test_a_usage_limit_is_never_re_dispatched(self, monkeypatch, error):
        """A spent usage allowance is not capacity: re-dispatching the worker
        only asks the provider again before the reset. The worker fails once,
        says it was a usage limit, and is not reworded as capacity."""
        from app.core import config as cfg

        monkeypatch.setattr(
            cfg.settings, "task_worker_rate_limit_retries", 3, raising=False
        )
        monkeypatch.setattr(cfg.settings, "task_worker_start_retries", 1, raising=False)
        calls = []

        async def dispatcher(**kwargs):
            calls.append(kwargs)
            return WorkerOutcome(
                ok=False, session_id=kwargs["worker_session_id"],
                error=error, frames_forwarded=0,
            )

        outcome = _run(td._dispatch_worker_with_retries(
            kwargs=dict(
                parent_session_id="root-1", profile_id="p1", prompt="go",
                label="x", worker_session_id="w-1",
            ),
            background=True,
            lane="native",
            provider_id=None,
            parent_session_id="root-1",
            dispatcher=dispatcher,
        ))

        assert outcome.ok is False
        assert len(calls) == 1, "a usage limit is not retried"
        assert outcome.error == error
        assert pa._failure_summary("error", error, 0).startswith(
            "worker stopped by a usage limit (not retried):"
        )

    def test_a_per_minute_rate_limit_still_reads_as_capacity(self):
        text = "Rate limit reached for gpt-5.6-luna. Please try again in 3s."
        assert pa.looks_usage_limited(text) is False
        assert pa.looks_rate_limited(text) is True


class TestALongRetryAfterIsHonoured:
    """A 429 whose Retry-After was longer than the client waits reaches the
    dispatcher unretried, with the wait as TYPED fields on the worker outcome
    (``api_error_status``, ``retry_after_seconds``, ``retry_at``). Re-dispatching
    on the 5 s fallback spent every reschedule inside the provider's window; the
    typed wait is now a floor, or the reason not to try. Provider text never
    sets, stretches or vetoes it."""

    #: The provider's own words: the adapter adds nothing to them.
    ERROR = "provider returned HTTP 429: Too many requests."
    #: The sentence the round-1 branch appended as its machine signal.
    OLD_NOTE = (
        "The provider asked to wait 600s before another request "
        "(retry-after: 600), longer than the client waits, so the request "
        "was not retried."
    )

    @pytest.fixture(autouse=True)
    def _clean(self):
        td._PENDING_ADMISSIONS.clear()
        td._ADMISSION_LOCK = None
        yield
        td._PENDING_ADMISSIONS.clear()
        td._ADMISSION_LOCK = None

    def _dispatch(self, monkeypatch, *, cap, failures, failure, start_retries=0):
        from app.core import config as cfg

        monkeypatch.setattr(cfg.settings, "task_worker_rate_limit_retries", 3, raising=False)
        monkeypatch.setattr(
            cfg.settings, "task_worker_rate_limit_backoff_cap_seconds", cap, raising=False,
        )
        monkeypatch.setattr(
            cfg.settings, "task_worker_start_retries", start_retries, raising=False,
        )
        slept, calls = [], []
        real_sleep = asyncio.sleep

        async def _sleep(delay, *a, **kw):
            slept.append(delay)
            return await real_sleep(0)

        monkeypatch.setattr(td.asyncio, "sleep", _sleep)

        async def dispatcher(**kwargs):
            calls.append(kwargs)
            if len(calls) <= failures:
                return WorkerOutcome(
                    ok=False, session_id=kwargs["worker_session_id"],
                    frames_forwarded=0, **failure(),
                )
            return WorkerOutcome(ok=True, session_id=kwargs["worker_session_id"])

        outcome = _run(td._dispatch_worker_with_retries(
            kwargs=dict(
                parent_session_id="root-1", profile_id="p1", prompt="go",
                label="x", worker_session_id="w-1",
            ),
            background=True, lane="native", provider_id=None,
            parent_session_id="root-1", dispatcher=dispatcher,
        ))
        return outcome, slept, calls

    def _refused(self, wait, error=None):
        """A refusal as the adapter hands it over, its deadline counted from
        when it arrived."""
        return lambda: dict(
            error=self.ERROR if error is None else error,
            api_error_status=429,
            retry_after_seconds=float(wait),
            retry_at=time.time() + wait,
        )

    def test_a_wait_within_the_budget_is_sat_out_before_each_re_dispatch(self, monkeypatch):
        outcome, slept, calls = self._dispatch(
            monkeypatch, cap=60.0, failures=2, failure=self._refused(60),
        )

        assert outcome.ok is True
        assert len(calls) == 3
        assert slept == [pytest.approx(60.0, abs=0.5), pytest.approx(60.0, abs=0.5)], (
            "each re-dispatch waits the provider's 60s, not the 5s fallback"
        )

    def test_a_wait_beyond_the_budget_is_not_re_dispatched(self, monkeypatch):
        outcome, slept, calls = self._dispatch(
            monkeypatch, cap=30.0, failures=5, failure=self._refused(60),
        )

        assert len(calls) == 1, "a re-dispatch inside the window meets the same 429"
        assert slept == []
        assert outcome.ok is False
        # The retry time leads, so a reader that clips the text keeps it.
        assert re.match(r"Retry after \d\d:\d\d:\d\d UTC\. ", outcome.error)
        assert "the provider asked to wait 60s before another request" in outcome.error
        assert "so the worker was not re-dispatched" in outcome.error
        assert "Provider capacity" not in outcome.error
        assert outcome.error.endswith(self.ERROR)

    def test_provider_text_with_the_old_note_wording_is_still_re_dispatched(
        self, monkeypatch,
    ):
        """S4: a body that happens to say the client did not retry is the
        provider's text, not a trusted wait: the worker is re-dispatched on
        the ordinary capacity backoff."""
        outcome, slept, calls = self._dispatch(
            monkeypatch, cap=0.01, failures=1,
            failure=lambda: dict(error=self.ERROR + " " + self.OLD_NOTE),
        )

        assert outcome.ok is True
        assert len(calls) == 2, "the note wording in a body must not veto a re-dispatch"
        assert slept == [pytest.approx(0.01)]

    def test_an_empty_body_429_with_a_long_wait_is_a_rate_limit(self, monkeypatch):
        """S5: no "429" anywhere in the text, but the typed status and wait
        say rate limit. The startup-retry lane must not fire inside the
        provider's 90 s window."""
        outcome, slept, calls = self._dispatch(
            monkeypatch, cap=60.0, failures=5, start_retries=2,
            failure=self._refused(90, error=""),
        )

        assert len(calls) == 1, "a 90s wait is past the 60s budget: no re-dispatch"
        assert slept == []
        assert outcome.error.startswith("Retry after ")
        assert "asked to wait 90s" in outcome.error

    def test_an_empty_body_429_takes_the_rate_lane(self):
        used = {"start": 0, "rate": 0}
        assert td._retry_kind(
            "error", "", 0, used, start_max=2, rate_max=3, rate_wait_cap=60.0,
            limit={"api_error_status": 429},
        ) == "rate"

    def test_the_failure_summary_leads_with_the_retry_time(self):
        """S6: the registry summary is clipped at 240 chars; the retry time
        goes first so the clip cannot cut it."""
        retry_at = 1_790_000_000.0  # fixed: counted from receipt, not now
        long_error = self.ERROR + " " + "detail " * 80
        summary = pa._failure_summary("error", long_error, 0, retry_at=retry_at)

        assert summary.startswith(
            "retry after " + time.strftime("%H:%M:%S UTC", time.gmtime(retry_at))
            + ": worker failed to start (provider rate limit, not retried):"
        )
        assert "already retried" not in summary
        assert summary.endswith("…")

    @pytest.mark.parametrize("error", [
        "provider returned HTTP 429: Too many requests.",
        "provider returned HTTP 429: Temporary usage limit on requests per minute.",
    ])
    def test_a_typed_transient_429_takes_the_rate_lane_whatever_it_says(
        self, monkeypatch, error,
    ):
        """S4: a 429 the adapter typed as transient (``usage_limit=False``)
        is classified from that field. Wording that mentions a "usage limit"
        must not make it a spent allowance that is never re-dispatched."""
        typed = {"api_error_status": 429, "usage_limit": False}
        used = {"start": 0, "rate": 0}
        assert td._retry_kind("error", error, 0, used, start_max=2, rate_max=3,
                              rate_wait_cap=60.0, limit=typed) == "rate"

        outcome, slept, calls = self._dispatch(
            monkeypatch, cap=0.01, failures=1,
            failure=lambda: dict(error=error, **typed),
        )
        assert outcome.ok is True
        assert len(calls) == 2, "both wordings are re-dispatched on the rate lane"
        assert slept == [pytest.approx(0.01)]

    def test_a_typed_usage_limit_is_not_re_dispatched_whatever_it_says(self, monkeypatch):
        """The reverse: a typed usage limit is never re-dispatched, even when
        its body reads like an ordinary rate limit."""
        outcome, slept, calls = self._dispatch(
            monkeypatch, cap=60.0, failures=5,
            failure=lambda: dict(error=self.ERROR, api_error_status=429, usage_limit=True),
        )
        assert len(calls) == 1 and slept == []
        assert "Provider capacity" not in outcome.error

    @pytest.mark.parametrize("case", ["not_qualified", "retries_spent"])
    def test_a_final_sync_refusal_with_a_deadline_names_the_retry_time(
        self, monkeypatch, case,
    ):
        """S11: a synchronous Task's final refusal that carries a typed
        deadline leads with "Retry after HH:MM:SS UTC", whether it never
        qualified for a re-dispatch (a usage limit) or used every one."""
        from app.core import config as cfg

        monkeypatch.setattr(cfg.settings, "task_worker_rate_limit_retries", 2, raising=False)
        monkeypatch.setattr(
            cfg.settings, "task_worker_rate_limit_backoff_cap_seconds", 60.0, raising=False,
        )
        monkeypatch.setattr(cfg.settings, "task_worker_start_retries", 0, raising=False)
        real_sleep = asyncio.sleep
        monkeypatch.setattr(td.asyncio, "sleep", lambda *a, **kw: real_sleep(0))
        retry_at = time.time() + 20
        refusal = dict(
            error=self.ERROR, api_error_status=429, retry_after_seconds=20.0,
            retry_at=retry_at, usage_limit=case == "not_qualified",
        )
        calls = []

        async def dispatcher(**kwargs):
            calls.append(kwargs)
            return WorkerOutcome(ok=False, session_id=kwargs["worker_session_id"],
                                 frames_forwarded=0, **refusal)

        outcome = _run(td._dispatch_worker_with_retries(
            kwargs=dict(parent_session_id="root-1", profile_id="p1", prompt="go",
                        label="x", worker_session_id="w-1"),
            background=False, lane="native", provider_id=None,
            parent_session_id="root-1", dispatcher=dispatcher,
        ))

        assert len(calls) == (1 if case == "not_qualified" else 3)
        assert outcome.ok is False
        assert outcome.error.startswith(
            "Retry after " + time.strftime("%H:%M:%S UTC", time.gmtime(retry_at))
        ), outcome.error

    def test_a_body_hint_alone_keeps_the_clamped_reschedule(self):
        # Only the typed wait declines a re-dispatch: a body hint longer than
        # the cap keeps the old clamp-to-cap reschedule.
        text = "Rate limit reached. Please try again in 90s."
        used = {"start": 0, "rate": 0}
        assert td._retry_kind("error", text, 0, used, start_max=0, rate_max=3,
                              rate_wait_cap=60.0) == "rate"
        assert td._retry_backoff("rate", text, 0, 60.0) == pytest.approx(60.0)


class TestProviderOrgAdmission:
    """C: session ceilings say nothing about a credential's token budget."""

    @pytest.fixture(autouse=True)
    def _clean(self):
        td._PENDING_ADMISSIONS.clear()
        td._ADMISSION_LOCK = None
        yield
        td._PENDING_ADMISSIONS.clear()
        td._ADMISSION_LOCK = None
        sup.reset()

    @staticmethod
    def _register(worker_id, provider_id):
        sup.register_worker(sup.WorkerRecord(
            parent_session_id="root-1",
            worker_session_id=worker_id,
            task_id=worker_id,
            tool_use_id=worker_id,
            provider_id=provider_id,
        ))

    def test_workers_are_counted_per_provider_row(self, monkeypatch):
        self._register("w-a", "prov-openai")
        self._register("w-b", "prov-openai")
        self._register("w-c", "prov-anthropic")

        assert td._live_worker_count_for_provider("prov-openai") == 2
        assert td._live_worker_count_for_provider("prov-anthropic") == 1
        assert td._live_worker_count_for_provider(None) == 0

    def test_a_dispatch_over_the_cap_queues_and_is_then_admitted(
        self, monkeypatch
    ):
        from app.core import config as cfg

        monkeypatch.setattr(
            cfg.settings, "task_worker_max_per_provider", 2, raising=False
        )
        monkeypatch.setattr(
            cfg.settings, "task_worker_provider_queue_seconds", 30.0, raising=False
        )
        monkeypatch.setattr(
            cfg.settings, "subagent_max_concurrent_per_session", 0, raising=False
        )
        monkeypatch.setattr(td, "_ADMISSION_POLL_SECONDS", 0.01)
        self._register("w-a", "prov-openai")
        self._register("w-b", "prov-openai")

        async def scenario():
            waiter = asyncio.ensure_future(td._reserve_admission(
                "w-new", lane="native", parent_session_id="root-1",
                provider_id="prov-openai",
            ))
            await asyncio.sleep(0.05)
            assert not waiter.done(), "the third worker must WAIT, not fail"
            # A sibling settles; the queued dispatch takes its slot.
            sup.unregister_worker("root-1", "w-a")
            return await asyncio.wait_for(waiter, timeout=5)

        refusal, queued = _run(scenario())

        assert refusal is None, "queued, never refused"
        assert queued > 0, "and the wait is reported so the model can see it"
        assert td._PENDING_ADMISSIONS["w-new"].provider == "prov-openai"

    def test_the_cap_refuses_only_after_the_long_queue_budget(self, monkeypatch):
        from app.core import config as cfg

        monkeypatch.setattr(
            cfg.settings, "task_worker_max_per_provider", 1, raising=False
        )
        monkeypatch.setattr(
            cfg.settings, "task_worker_provider_queue_seconds", 0.05, raising=False
        )
        monkeypatch.setattr(
            cfg.settings, "subagent_max_concurrent_per_session", 0, raising=False
        )
        monkeypatch.setattr(td, "_ADMISSION_POLL_SECONDS", 0.01)
        # The provider queue never refuses FASTER than the general admission
        # wait (it is a max of the two), so both have to be short here.
        monkeypatch.setattr(td, "_ADMISSION_WAIT_SECONDS", 0.05)
        self._register("w-a", "prov-openai")

        refusal, _queued = _run(td._reserve_admission(
            "w-new", lane="native", parent_session_id="root-1",
            provider_id="prov-openai",
        ))

        assert refusal is not None
        assert "Shuffle's configured TASK_WORKER_MAX_PER_PROVIDER limit 1" in refusal
        assert "token-per-minute" not in refusal

    def test_the_delegated_claude_leg_is_exempt(self, monkeypatch):
        from app.core import config as cfg

        monkeypatch.setattr(
            cfg.settings, "task_worker_max_per_provider", 1, raising=False
        )
        monkeypatch.setattr(
            cfg.settings, "subagent_max_concurrent_per_session", 0, raising=False
        )
        self._register("w-a", "")
        self._register("w-b", "")

        refusal, _queued = _run(td._reserve_admission(
            "w-new", lane="native", parent_session_id="root-1", provider_id=None,
        ))

        assert refusal is None


# ===========================================================================
# D — nested worker ownership
# ===========================================================================

class TestNestedWorkerOwnership:
    """The root routes the card; the DISPATCHER owns the notification lanes."""

    def _dispatch_nested(self, background=True):
        return _run(pa.dispatch_worker(
            parent_session_id="root-1",       # routing parent (the human's UI)
            context_session_id="owner-1",     # the worker that called Task
            profile_id="p1",
            prompt="research this",
            label="nested research",
            background=background,
        ))

    def test_the_root_is_not_woken_for_a_worker_it_never_dispatched(
        self, worker_env, mock_db
    ):
        outcome = self._dispatch_nested()

        assert outcome.ok is True
        # The wake goes to the owner...
        wake_sessions = [sid for sid, _frame in worker_env.wakes]
        assert wake_sessions == ["owner-1"]
        # ...and the root fails the ownership gate that ``on_task_terminal``
        # already suppresses on, so even a stray frame could not wake it.
        assert task_registry.is_own_background_task("root-1", outcome.session_id) is False
        assert task_registry.is_own_background_task("owner-1", outcome.session_id) is True

    def test_the_root_still_renders_the_card(self, worker_env, mock_db):
        outcome = self._dispatch_nested()

        root_row = task_registry.get_task("root-1", outcome.session_id)
        assert root_row is not None and root_row["status"] == "completed"
        assert root_row["subject"] == "nested research"

    def test_the_owner_gets_its_own_row_and_it_settles(self, worker_env, mock_db):
        outcome = self._dispatch_nested()

        owner_row = task_registry.get_task("owner-1", outcome.session_id)
        assert owner_row is not None
        assert owner_row["status"] == "completed"
        # Nothing is left holding the owner's park gate.
        assert task_registry.has_unresolved_background_launches("owner-1") is False

    def test_a_failed_worker_still_passes_the_owners_wake_gate(
        self, worker_env, mock_db, monkeypatch
    ):
        """A worker's worker that FAILS must wake its owner with the failure.

        Seen on a real install: two nested Reviewer workers died on a database
        lock timeout and their owners, parked "waiting for the review verdict",
        were never woken. The owner's launch id was purged as the owner row
        settled, so ``on_task_terminal``'s ownership gate suppressed the wake
        as "not the parent's background work".
        """
        from app.core import turn_scheduler as ts_mod

        monkeypatch.setattr(pa, "final_turn_outcome", lambda sid: {
            "usage": {}, "error": "LockNotAvailable: canceling statement due to lock timeout",
            "interrupted": False, "terminal_found": True,
        })
        gate = []

        async def _on_task_terminal(session_id, frame):
            gate.append((session_id, frame["status"], task_registry.is_own_background_task(
                session_id, frame["task_id"])))

        monkeypatch.setattr(ts_mod, "on_task_terminal", _on_task_terminal)

        outcome = self._dispatch_nested()

        assert outcome.ok is False
        assert ("owner-1", "error", True) in gate
        # A scheduler wake that lands later (it runs off the dispatch) passes
        # the gate too, and the dead child does not hold the owner's park gate.
        assert task_registry.is_own_background_task("owner-1", outcome.session_id) is True
        assert task_registry.get_task("owner-1", outcome.session_id)["status"] == "error"
        assert task_registry.has_unresolved_background_launches("owner-1") is False

    @pytest.mark.parametrize("wake_owner, owner_row, still_own", [
        (True, True, True),     # circuit-breaker kill, error: owner must hear it
        (False, True, False),   # stop-all / turn-end teardown: stays quiet
        (True, False, False),   # no owner row: nothing would resolve the launch
    ])
    def test_settling_a_failed_owner_row_keeps_the_launch_only_for_a_wake(
        self, worker_env, wake_owner, owner_row, still_own
    ):
        if owner_row:
            task_registry.start_task("owner-1", "w-9", "agent", "child", tool_use_id="w-9")
        task_registry.mark_background_launch("owner-1", "w-9")

        pa._settle_owner_row(
            "owner-1", "w-9", "w-9", "killed", "stopped", wake_owner=wake_owner,
        )

        assert task_registry.was_background_launch("owner-1", "w-9") is still_own
        # Either way the owner is never left parked on the dead child.
        assert task_registry.has_unresolved_background_launches("owner-1") is False

    @pytest.mark.parametrize("reason, woken", [
        (sup.RATE_LIMITED_REASON, True),   # circuit breaker: owner must hear it
        ("stop_all", False),               # a human stop stays quiet
    ])
    def test_a_circuit_breaker_kill_wakes_the_owner_directly(
        self, worker_env, mock_db, reason, woken
    ):
        """The owner hears a breaker kill now, not after the chip's write."""
        def _tear_down(sid):
            record = sup.get_worker("root-1", sid)
            record.torn_down = True
            record.torn_down_reason = reason

        worker_env.tm.on_wait = _tear_down

        outcome = self._dispatch_nested()

        owner_wakes = [f for sid, f in worker_env.wakes if sid == "owner-1"]
        if woken:
            assert [f["status"] for f in owner_wakes] == ["killed"]
            assert owner_wakes[0]["task_id"] == outcome.session_id
        else:
            assert owner_wakes == []
        assert task_registry.get_task("owner-1", outcome.session_id)["status"] == "killed"
        assert task_registry.has_unresolved_background_launches("owner-1") is False

    def test_retiring_a_superseded_attempt_drops_its_kept_launch(self, worker_env):
        task_registry.start_task("owner-1", "w-9", "agent", "child", tool_use_id="w-9")
        task_registry.mark_background_launch("owner-1", "w-9")
        pa._settle_owner_row("owner-1", "w-9", "w-9", "error", "reset", wake_owner=True)
        assert task_registry.was_background_launch("owner-1", "w-9") is True

        pa.retire_superseded_attempt("owner-1", "w-9")
        pa.retire_superseded_attempt("owner-1", "never-launched")  # never raises

        assert task_registry.was_background_launch("owner-1", "w-9") is False

    def test_a_depth_one_dispatch_is_unchanged(self, worker_env, mock_db):
        outcome = _run(pa.dispatch_worker(
            parent_session_id="root-1",
            context_session_id="root-1",
            profile_id="p1",
            prompt="go",
            background=True,
        ))

        assert [sid for sid, _f in worker_env.wakes] == ["root-1"]
        assert task_registry.is_own_background_task("root-1", outcome.session_id) is True

    def test_the_owners_park_gate_is_armed_while_the_child_runs(
        self, worker_env, mock_db
    ):
        """The half of D that stranded a worker mid-file.

        The owner's park gate is what makes it PARK instead of ending its turn
        while its research child is still running; arming the root's instead is
        why one audited worker was terminated with
        ``app/core/composer_suggestions.py`` missing two function definitions.
        """
        seen = {}

        def _snapshot(_sid):
            seen["owner_launch"] = (
                task_registry.has_unresolved_background_launches("owner-1")
            )
            seen["root_launch"] = (
                task_registry.has_unresolved_background_launches("root-1")
            )
            seen["owner_active"] = [
                r["id"] for r in task_registry.get_active("owner-1")
            ]

        worker_env.tm.on_wait = _snapshot

        outcome = self._dispatch_nested()

        assert seen["owner_launch"] is True, "the dispatching worker must park"
        assert seen["root_launch"] is False, "the root never launched this"
        assert seen["owner_active"] == [outcome.session_id]

    def test_the_root_keeps_the_worker_budget(self, worker_env, mock_db):
        """A worker's worker is still a worker on this box (documented D)."""
        sup.register_worker(sup.WorkerRecord(
            parent_session_id="root-1",
            worker_session_id="nested-1",
            task_id="nested-1",
            tool_use_id="nested-1",
        ))
        assert td._live_worker_count_for_root("root-1") == 1


# ===========================================================================
# E — a worker may not end with its own work still running
# ===========================================================================

class TestWorkerEndsWithOutstandingWork:

    def test_an_outstanding_monitor_fails_the_worker(
        self, worker_env, mock_db, monkeypatch
    ):
        from app.core import config as cfg

        monkeypatch.setattr(
            cfg.settings, "task_worker_background_settle_seconds", 0.05, raising=False
        )
        # The worker starts a Monitor and then ends its turn without waiting
        # for it. Its session id is allocated by the dispatch, so the shell is
        # registered from the idle-wait hook.
        worker_env.tm.on_wait = lambda sid: task_registry.start_task(
            sid, "mon-1", "shell", "pytest tests/core"
        )
        monkeypatch.setattr(
            pa, "final_assistant_text",
            lambda sid: "Baseline tests are running. No files changed yet.",
        )
        from app.mcp import builtin_tools
        stopped = []
        async def stop_owned_shell(task_id, session_id, **kwargs):
            stopped.append((session_id, task_id))
            task_registry.complete_task(session_id, task_id, "killed")
            return {"running": False}
        monkeypatch.setattr(builtin_tools, "stop_background_shell_task", stop_owned_shell)

        outcome = _run(pa.dispatch_worker(
            parent_session_id="parent-1",
            profile_id="p1",
            prompt="go",
            background=True,
        ))

        assert outcome.ok is False, "an interim note is not a result"
        assert "worker ended with background work outstanding" in outcome.error
        assert "mon-1" in outcome.error
        record = task_registry.get_task("parent-1", outcome.session_id)
        assert record["status"] == "error"
        assert record["status"] != "completed"
        # The abandoned Monitor row is settled — nothing will ever read it.
        monitor = task_registry.get_task(outcome.session_id, "mon-1")
        assert monitor["status"] == "killed"
        assert stopped == [(outcome.session_id, "mon-1")]
        task_registry.clear_session(outcome.session_id)

    def test_work_that_drains_in_time_still_completes(
        self, worker_env, mock_db, monkeypatch
    ):
        from app.core import config as cfg

        monkeypatch.setattr(
            cfg.settings, "task_worker_background_settle_seconds", 5.0, raising=False
        )
        state = {}

        def _start_monitor(sid):
            state["sid"] = sid
            task_registry.start_task(sid, "mon-2", "shell", "npm test")

            async def _finish():
                await asyncio.sleep(0.02)
                task_registry.complete_task(sid, "mon-2", "completed")

            state["task"] = asyncio.ensure_future(_finish())

        worker_env.tm.on_wait = _start_monitor
        monkeypatch.setattr(pa, "final_assistant_text", lambda sid: "All 42 tests pass.")

        outcome = _run(pa.dispatch_worker(
            parent_session_id="parent-1",
            profile_id="p1",
            prompt="go",
            background=True,
        ))

        assert outcome.ok is True
        record = task_registry.get_task("parent-1", outcome.session_id)
        assert record["status"] == "completed"
        assert record["summary"] == "All 42 tests pass."
        # The drain re-enters the idle wait, so a WAKE turn the settling work
        # triggers is waited out and read as the worker's real final turn —
        # rather than the interim text the first turn ended on.
        assert worker_env.tm.waits > 1
        task_registry.clear_session(outcome.session_id)

    def test_a_child_between_retries_does_not_spend_the_drain_budget(
        self, worker_env, mock_db, monkeypatch
    ):
        """A rate-limit backoff can outlast the drain; the retry loop bounds it.

        The worker ends its turn while its child waits out a re-dispatch
        backoff longer than the settle budget. It must not be failed with
        "background work outstanding" while the retry is still coming.
        """
        from app.core import config as cfg

        monkeypatch.setattr(
            cfg.settings, "task_worker_background_settle_seconds", 0.05, raising=False
        )
        state = {}

        def _child_backing_off(sid):
            if state:
                return
            state["sid"] = sid
            pa.hold_pending_retry(sid, "child-1", "child")

            async def _retry_then_finish():
                await asyncio.sleep(0.3)  # six drain budgets
                task_registry.start_task(sid, "child-2", "agent", "child")
                pa.release_pending_retry(sid, "child-1")
                await asyncio.sleep(0.01)
                task_registry.complete_task(sid, "child-2", "completed")

            state["task"] = asyncio.ensure_future(_retry_then_finish())

        worker_env.tm.on_wait = _child_backing_off
        monkeypatch.setattr(pa, "final_assistant_text", lambda sid: "Child reported back.")

        outcome = _run(pa.dispatch_worker(
            parent_session_id="parent-1", profile_id="p1", prompt="go", background=True,
        ))

        assert outcome.ok is True, outcome.error
        assert outcome.report == "Child reported back."
        task_registry.clear_session(outcome.session_id)

    def test_a_wake_queued_as_the_drain_empties_is_read_as_the_report(
        self, worker_env, mock_db, monkeypatch
    ):
        """The retry finishes between the drain's idle read and its work read.

        Its hold is gone and its wake is queued, but not yet run: the drain
        must wait that wake out rather than report the interim reply.
        """
        from app.db import turns as turns_db

        state = {"wake_queued": False, "woke": False}
        original_still_working = pa._worker_still_working

        def _still_working(sid):
            answer = original_still_working(sid)
            if state.get("release_now"):
                # The race: right after the idle read, the child's retry ends,
                # its hold is released and the owner's wake is queued.
                state.pop("release_now")
                pa.release_pending_retry(sid, "child-1")
                state["wake_queued"] = True
            return answer

        monkeypatch.setattr(pa, "_worker_still_working", _still_working)
        monkeypatch.setattr(
            turns_db, "session_has_unsettled_turns", lambda sid: state["wake_queued"]
        )
        original_wait = worker_env.tm.wait_session_idle

        async def _wait(session_id, timeout=300.0):
            if state["wake_queued"]:
                state["wake_queued"] = False
                state["woke"] = True
            return await original_wait(session_id, timeout)

        monkeypatch.setattr(worker_env.tm, "wait_session_idle", _wait)
        from app.core import turn_manager as tm_mod
        monkeypatch.setattr(tm_mod, "wait_session_idle", _wait)

        def _child_backing_off(sid):
            pa.hold_pending_retry(sid, "child-1", "child")

            async def _arm():
                await asyncio.sleep(0.05)
                state["release_now"] = True

            state["task"] = asyncio.ensure_future(_arm())

        worker_env.tm.on_wait = _child_backing_off
        monkeypatch.setattr(
            pa, "final_assistant_text",
            lambda sid: "Child reported back." if state["woke"] else "Waiting on the child.",
        )

        outcome = _run(pa.dispatch_worker(
            parent_session_id="parent-1", profile_id="p1", prompt="go", background=True,
        ))

        assert state["woke"] is True, "the queued wake was never waited out"
        assert outcome.report == "Child reported back."
        task_registry.clear_session(outcome.session_id)

    def test_a_clean_worker_pays_nothing_for_the_drain(self, worker_env, mock_db):
        outcome = _run(pa.dispatch_worker(
            parent_session_id="parent-1", profile_id="p1", prompt="go",
        ))
        assert outcome.ok is True


# ===========================================================================
# E — the prompt and receipt strings the model actually reads
# ===========================================================================

class TestWorkerDoctrine:

    def test_the_subagent_prompt_distinguishes_parking_from_final_report(self, monkeypatch):
        monkeypatch.setattr(td, "_is_worker_session", lambda sid: True)
        monkeypatch.setattr(td, "caller_chain", lambda sid: ([], "root-1", 1))

        prompt = td.subagent_system_prompt("w-1")

        assert "NO WAKE SEAM" not in prompt
        assert "runtime parks you and resumes" in prompt
        assert "not your final assignment report" in prompt
        assert "Never submit" in prompt
        assert "ONE sentence stating the result" in prompt

    def test_the_task_receipt_says_to_disambiguate_before_fanning_out(
        self, mock_db, monkeypatch, tmp_path
    ):
        from app.db import database

        database.create_profile("root-agent", "Root Agent", None, {"model": "opus"})
        database.create_profile("helper", "Helper", None, {"model": "sonnet"})
        database.create_project("receipt-project", "Receipt project", None, str(tmp_path))
        database.create_session(
            session_id="s-receipt", profile_id="root-agent", title="root", project_id="receipt-project"
        )

        async def fake_worker(**kwargs):
            return WorkerOutcome(ok=True, session_id=kwargs["worker_session_id"])

        with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker), \
             patch.object(td, "_await_worker_registration", return_value=None):
            payload = _run(td.dispatch_task_tool(
                {"agent": "helper", "prompt": "go", "mode": "background"},
                caller_session_id="s-receipt",
            ))

        note = payload["note"]
        assert "resolve any ambiguity" in note
        assert "End the turn now" in note, "the park-first wording still leads"


class TestCapacityIsSaidOutLoud:
    """C: the parent must read "capacity", not a provider's header dump."""

    def test_the_registry_summary_names_capacity(self):
        summary = pa._failure_summary(
            "error",
            "Rate limit reached for gpt-5.6-luna in organization org-JTwK2 on "
            "tokens per min (TPM): Limit 500000, Used 494784.",
            0,
        )
        assert summary.startswith(
            "worker failed to start (provider at capacity, already retried):"
        )

    def test_a_transport_failure_keeps_the_plain_prefix(self):
        summary = pa._failure_summary(
            "error", "RemoteProtocolError: peer closed connection", 0
        )
        assert summary.startswith("worker failed to start:")
        assert "capacity" not in summary

    def test_the_returned_error_explains_what_to_do(self):
        outcome = WorkerOutcome(
            ok=False,
            session_id="w-1",
            error="Rate limit reached for gpt-5.6-luna. Please try again in 3s.",
            frames_forwarded=0,
        )
        reworded = td._capacity_worded(outcome, 3)
        assert reworded.error.startswith("Provider capacity:")
        assert "rescheduled 3 time(s)" in reworded.error
        assert "the brief is fine" in reworded.error
        # The provider's own text is kept, behind the explanation.
        assert "Please try again in 3s." in reworded.error

    def test_a_worker_that_ran_is_left_alone(self):
        outcome = WorkerOutcome(
            ok=False, session_id="w-1", error="Rate limit reached mid-run",
            frames_forwarded=9,
        )
        assert td._capacity_worded(outcome, 1) is outcome


class TestAbandonedRetryStillTellsTheParent:
    """A suppressed wake plus a retry that never happens = a stranded parent."""

    @pytest.fixture(autouse=True)
    def _clean(self):
        td._PENDING_ADMISSIONS.clear()
        td._ADMISSION_LOCK = None
        yield
        td._PENDING_ADMISSIONS.clear()
        td._ADMISSION_LOCK = None
        task_registry.clear_session("root-1")
        sup.reset()

    def test_a_retry_refused_at_admission_wakes_the_caller_anyway(
        self, mock_db, monkeypatch
    ):
        from app.core import config as cfg

        monkeypatch.setattr(cfg.settings, "task_worker_start_retries", 1, raising=False)
        monkeypatch.setattr(td, "_START_RETRY_BACKOFF_SECONDS", 0.01)
        announced = []

        async def _announce(owner, worker, summary):
            announced.append((owner, worker, summary))

        monkeypatch.setattr(pa, "announce_abandoned_retry", _announce)

        async def _refuse(worker_id, **kwargs):
            return "Server is at capacity — nothing freed.", 0.0

        monkeypatch.setattr(td, "_reserve_admission", _refuse)

        async def dispatcher(**kwargs):
            # The predicate says "I am about to retry", so the wake is skipped.
            assert kwargs["suppress_caller_wake"]("error", "reset", 0) is True
            return WorkerOutcome(
                ok=False, session_id=kwargs["worker_session_id"],
                error="reset", frames_forwarded=0,
            )

        outcome = _run(td._dispatch_worker_with_retries(
            kwargs=dict(
                parent_session_id="root-1", context_session_id="owner-1",
                profile_id="p1", prompt="go", label="x",
                worker_session_id="w-1",
            ),
            background=True,
            lane="native",
            provider_id=None,
            parent_session_id="root-1",
            dispatcher=dispatcher,
        ))

        assert outcome.ok is False
        assert "could not be admitted" in outcome.error
        assert len(announced) == 1
        owner, worker, _summary = announced[0]
        assert owner == "owner-1", "the dispatching session, not the routing root"
        assert worker == "w-1"

    def test_an_admitted_retry_retires_the_failed_attempts_launch(
        self, mock_db, monkeypatch
    ):
        """Only the retry is owed a report once it is admitted."""
        from app.core import config as cfg

        monkeypatch.setattr(cfg.settings, "task_worker_start_retries", 1, raising=False)
        monkeypatch.setattr(td, "_START_RETRY_BACKOFF_SECONDS", 0.01)
        retired = []
        monkeypatch.setattr(
            pa, "retire_superseded_attempt",
            lambda owner, worker: retired.append((owner, worker)),
        )

        async def _admit(worker_id, **kwargs):
            return None, 0.0

        monkeypatch.setattr(td, "_reserve_admission", _admit)
        # A root stopped and resumed earlier: its Stop generation is no longer
        # the fresh owner's, and the retry must still go out.
        monkeypatch.setitem(task_registry._stop_generations, "root-1", 1)
        attempts = []

        async def dispatcher(**kwargs):
            attempts.append(kwargs["worker_session_id"])
            if len(attempts) == 1:
                return WorkerOutcome(
                    ok=False, session_id=kwargs["worker_session_id"],
                    error="reset", frames_forwarded=0,
                )
            return WorkerOutcome(
                ok=True, session_id=kwargs["worker_session_id"], report="done",
            )

        outcome = _run(td._dispatch_worker_with_retries(
            kwargs=dict(
                parent_session_id="root-1", context_session_id="owner-1",
                profile_id="p1", prompt="go", label="x",
                worker_session_id="w-1",
            ),
            background=True,
            lane="native",
            provider_id=None,
            parent_session_id="root-1",
            dispatcher=dispatcher,
        ))

        assert attempts[0] == "w-1" and len(attempts) == 2, "the retry was cancelled"
        assert outcome.ok is True
        assert retired == [("owner-1", "w-1")]

    def test_the_owner_keeps_background_work_while_a_retry_is_pending(
        self, mock_db, monkeypatch
    ):
        """A parked worker whose child waits out a re-dispatch is still working.

        The failed attempt's row is terminal and the retry's row does not exist
        until it is admitted, so without a hold the dispatching worker's park
        probe finds nothing running and books its parking remark as its report.
        """
        from app.core import config as cfg
        from app.core import worker_checkout

        monkeypatch.setattr(cfg.settings, "task_worker_start_retries", 1, raising=False)
        monkeypatch.setattr(td, "_START_RETRY_BACKOFF_SECONDS", 0.01)
        seen = {}

        async def _reclaim(worker_id):
            seen["before_backoff"] = pa._active_worker_background_work("owner-1")

        monkeypatch.setattr(worker_checkout, "reclaim_finished_worker_checkout", _reclaim)

        async def _admit(worker_id, **kwargs):
            seen["at_admission"] = pa._active_worker_background_work("owner-1")
            return None, 0.0

        monkeypatch.setattr(td, "_reserve_admission", _admit)
        attempts = []

        async def dispatcher(**kwargs):
            attempt = kwargs["worker_session_id"]
            attempts.append(attempt)
            # dispatch_worker's finally asks the predicate BEFORE it marks the
            # owner's row terminal; from that answer on, the owner must be held.
            retrying = kwargs["suppress_caller_wake"]("error", "reset", 0)
            seen.setdefault("when_suppressed", pa._active_worker_background_work("owner-1"))
            if len(attempts) == 2:
                assert retrying is False, "the last attempt is not retried"
            return WorkerOutcome(
                ok=False, session_id=attempt, error="reset", frames_forwarded=0,
            )

        outcome = _run(td._dispatch_worker_with_retries(
            kwargs=dict(
                parent_session_id="root-1", context_session_id="owner-1",
                profile_id="p1", prompt="go", label="x",
                worker_session_id="w-1",
            ),
            background=True,
            lane="native",
            provider_id=None,
            parent_session_id="root-1",
            dispatcher=dispatcher,
        ))

        assert len(attempts) == 2 and outcome.ok is False
        for phase in ("when_suppressed", "before_backoff", "at_admission"):
            held = seen[phase]
            assert [r["id"] for r in held] == ["w-1"], phase
            assert held[0]["kind"] == "agent" and held[0]["status"] == "running"
        assert pa._active_worker_background_work("owner-1") == [], "hold released"
        assert pa._active_worker_background_work("root-1") == []

    def test_a_refused_retry_keeps_the_hold_until_its_wake_is_written(
        self, mock_db, monkeypatch
    ):
        """The abandoned-retry wake replaces the hold; no gap between them.

        Released first, a park probe during the announcement would book the
        owner's parking remark as its report before the failure reached it.
        """
        from app.core import config as cfg

        monkeypatch.setattr(cfg.settings, "task_worker_start_retries", 1, raising=False)
        monkeypatch.setattr(td, "_START_RETRY_BACKOFF_SECONDS", 0.01)
        announced = []

        async def _announce(owner, worker, summary):
            announced.append(worker)
            assert [r["id"] for r in pa._active_worker_background_work(owner)] == ["w-1"]

        monkeypatch.setattr(pa, "announce_abandoned_retry", _announce)

        async def _refuse(worker_id, **kwargs):
            return "Server is at capacity — nothing freed.", 0.0

        monkeypatch.setattr(td, "_reserve_admission", _refuse)

        async def dispatcher(**kwargs):
            return WorkerOutcome(
                ok=False, session_id=kwargs["worker_session_id"],
                error="reset", frames_forwarded=0,
            )

        _run(td._dispatch_worker_with_retries(
            kwargs=dict(
                parent_session_id="root-1", context_session_id="owner-1",
                profile_id="p1", prompt="go", label="x",
                worker_session_id="w-1",
            ),
            background=True,
            lane="native",
            provider_id=None,
            parent_session_id="root-1",
            dispatcher=dispatcher,
        ))
        assert announced == ["w-1"]
        assert pa._active_worker_background_work("owner-1") == []

    def test_the_announcement_reaches_the_scheduler(self, worker_env, mock_db):
        task_registry.start_task("owner-1", "w-9", "agent", "stranded")

        _run(pa.announce_abandoned_retry("owner-1", "w-9", "it never started"))

        assert [sid for sid, _f in worker_env.wakes] == ["owner-1"]
        _sid, frame = worker_env.wakes[0]
        assert frame["task_id"] == "w-9"
        assert frame["status"] == "error"
        assert task_registry.get_task("owner-1", "w-9")["status"] == "error"


class TestRateLimitMisclassification:
    """Every failure message carries a session UUID; some contain "429"."""

    def test_a_uuid_containing_429_is_not_a_rate_limit(self):
        text = (
            "The worker forwarded no output within 90s; its provider "
            "request state is unknown after the watchdog interrupt. Its session is "
            "d59fe8cf-d16d-429c-b22f-bcd47a15d6fc."
        )
        assert pa.looks_rate_limited(text) is False
        assert pa._failure_summary("error", text, 0).startswith(
            "worker stopped before first output:"
        )

    def test_a_real_429_still_reads_as_one(self):
        assert pa.looks_rate_limited("HTTP 429 from the provider") is True
        assert pa.looks_rate_limited("status=429, body=...") is True
