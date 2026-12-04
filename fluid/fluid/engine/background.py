"""Durable park/wake lifecycle for host-owned background tasks."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from fluid.engine.recorder import EventNotSaved, Outcome, Policy, policy_for
from fluid.events.model import (
    ErrorEvent,
    Event,
    Interrupted,
    WAKE_AUTO,
    WAKE_NOT_APPLICABLE,
    WAKE_SUPPRESSED,
    SessionParked,
    SessionWoken,
    SubagentEvent,
    TurnComplete,
)
from fluid.events.ops import BackgroundTaskFinished, UserTurn
from fluid.engine.questions import QuestionLifecycleMixin
from fluid.store.base import iter_events_of_class
from fluid.tools.hardening import defang_harness_markers, fence_shell_output
from fluid.tools.registry import BackgroundTaskReceipt

log = logging.getLogger(__name__)

_TERMINAL_EVENTS = (TurnComplete, Interrupted, ErrorEvent)
# How much of a long worker report rides the wake turn when the rest is one
# Read away. Only applied when there IS a report path to point at.
_REPORT_HEAD_CHARS = 4_000
_TERMINAL_TASK_KINDS = {"finished", "failed", "cancelled"}
_BACKGROUND_SPAWN_SETTLE_TIMEOUT = 5.0
# A wake that fails before its SessionWoken marker is retried this many times
# (with doubling backoff from the base delay) before delivery is latched off.
# The latch lifts on the next user turn, so one bad spell never blocks every
# later completion for the life of the process.
_BACKGROUND_WAKE_MAX_ATTEMPTS = 3
_BACKGROUND_WAKE_RETRY_BASE_SECONDS = 0.5
# The lifecycle against a failing store (#1769, #1812). A failed read of the
# lifecycle log, or a task's ending the store did not take, is tried again this
# many times in all (the next lifecycle step, or a timer backing off from the
# base delay, whichever comes first) before the engine settles for what memory
# holds. A store with no event log at all (NotImplementedError) settles at once.
_BACKGROUND_STORE_MAX_ATTEMPTS = 3
_BACKGROUND_STORE_RETRY_BASE_SECONDS = 0.5
# How often a host about to exit looks again while a store retry is coming.
_BACKGROUND_STORE_SETTLE_POLL_SECONDS = 0.05


@dataclass
class _UnsavedEnding:
    """A task's ending the store did not take. The task stays pending until
    it is saved; ``unknown_seq`` is the seq of a write that may have landed,
    read back before writing it again so it is never stored twice."""

    op: BackgroundTaskFinished
    attempts: int
    unknown_seq: int | None = None


async def await_cancelled_child(task: asyncio.Task[Any]) -> None:
    """Wait for a child task this caller just cancelled.

    The child's cancellation ends here, but one aimed at the caller, such as a
    close deadline firing during the child's cleanup, must carry on. Compared
    against the count at entry, because a close can run from a task already being
    cancelled.
    """
    current = asyncio.current_task()
    cancels_before = current.cancelling() if current is not None else 0
    try:
        await task
    except asyncio.CancelledError:
        if current is not None and current.cancelling() > cancels_before:
            raise


class BackgroundLifecycleMixin(QuestionLifecycleMixin):
    """Engine mixin implementing durable background-task park and wake.

    The embedding host owns worker execution. Fluid owns the session semantics:
    a structured spawn receipt becomes a durable ``SubagentEvent(started)``;
    terminal turns with live workers emit ``SessionParked``; and a trusted host
    submits ``BackgroundTaskFinished`` to persist the result and start a fresh
    continuation turn. Fluid tracks only the short spawn handshake, never the
    host worker itself.
    """

    async def _seed_bus_seq(self, sid: str) -> None:
        """Continue event numbering after the rows already persisted.

        A fresh bus counts from 1, so a resumed session would re-issue seqs
        the events file already holds and ``events_since`` would skip the
        resumed run's first events. A store may offer ``last_event_seq``;
        otherwise the maximum is taken from a full ``events_since`` read.
        """
        last_event_seq = getattr(self.store, "last_event_seq", None)
        # Failure must abort resume: starting at zero would silently collide
        # with durable events in stores that deduplicate by (session_id, seq).
        if callable(last_event_seq):
            last = int(await last_event_seq(sid))
        else:
            events = await self.store.events_since(sid, 0)
            last = max((e.seq for e in events), default=0)
        self.bus.seed(sid, last)

    def _init_background_lifecycle(self) -> None:
        self._init_questions()
        self._background_pending: dict[str, BackgroundTaskReceipt] = {}
        self._background_terminal: set[str] = set()
        self._background_early: dict[str, BackgroundTaskFinished] = {}
        self._background_completions: dict[str, BackgroundTaskFinished] = {}
        self._background_rehydrated = False
        self._background_replay_failures = 0
        self._background_unsaved: dict[str, _UnsavedEnding] = {}
        self._background_store_retry: asyncio.TimerHandle | None = None
        self._background_store_retry_task: asyncio.Task | None = None
        self._background_store_retry_owed = False
        # Endings recorded that owe a wake, ever: a host waiting out the
        # store retries can tell one was saved meanwhile.
        self._background_wakes_recorded = 0
        self._background_lock = asyncio.Lock()
        self._background_wake_task: asyncio.Task | None = None
        self._background_waiting_on: asyncio.Task | None = None
        self._background_wake_blocked = False
        self._background_wake_failures = 0
        self._background_wake_retry: asyncio.TimerHandle | None = None
        self._background_spawn_tasks: set[asyncio.Task] = set()
        self._background_closed = False
        self._background_turn_terminal = False
        self._active_turn_id: str | None = None
        self.ctx.extra["background_task_started"] = self._background_task_started
        self.ctx.extra["background_spawn_tasks"] = self._background_spawn_tasks

    async def _rehydrate_background_lifecycle_unlocked(self) -> None:
        """Bring the lifecycle up to date with the store before a step: read
        the log (until one read succeeds or the tries run out), then save any
        task ending the store did not take before."""
        if not self._background_rehydrated:
            await self._replay_background_log_unlocked()
        if self._background_unsaved:
            await self._save_unsaved_endings_unlocked()

    async def _replay_background_log_unlocked(self) -> None:
        meta = await self._ensure_session()
        try:
            events = [event async for event in iter_events_of_class(
                self.store, meta.session_id, 0, (SubagentEvent, SessionWoken))]
        except NotImplementedError:
            # A store with no event log: the lifecycle lives in memory only.
            self._background_rehydrated = True
            return
        except Exception:  # noqa: BLE001 — retried; memory carries on meanwhile
            # Not latched as read (#1812): a wake or result the log owes would
            # be lost until the next restart. Read again on the next step or
            # timer; what memory gathered meanwhile merges with the log.
            self._background_replay_failures += 1
            if self._background_replay_failures >= _BACKGROUND_STORE_MAX_ATTEMPTS:
                self._background_rehydrated = True
                log.warning("could not read the background tasks of %s after %d tries; "
                            "carrying on with what this engine holds", meta.session_id,
                            self._background_replay_failures, exc_info=True)
            else:
                log.warning("could not read the background tasks of %s; trying again",
                            meta.session_id, exc_info=True)
                self._schedule_background_store_retry(self._background_replay_failures)
            return

        for event in events:
            if isinstance(event, SubagentEvent):
                if event.kind == "started":
                    if event.task_id not in self._background_terminal:
                        self._background_pending[event.task_id] = BackgroundTaskReceipt(
                            task_id=event.task_id,
                            worker_session_id=event.worker_session_id,
                            description=event.description,
                            serves=event.serves,
                        )
                elif event.kind == "completion_pending":
                    # One this engine already holds keeps its own op: a read
                    # retried after a failure (#1812) must not swap the host's
                    # incarnation fence for a copy rebuilt from the row.
                    if (event.task_id not in self._background_terminal
                            and event.task_id not in self._background_early):
                        self._background_early[event.task_id] = BackgroundTaskFinished(
                            task_id=event.task_id,
                            status=event.status or "finished",
                            summary=event.summary,
                            worker_session_id=event.worker_session_id,
                            wake=event.wake,
                            report_path=event.report_path,
                        )
                elif event.kind in _TERMINAL_TASK_KINDS:
                    self._background_pending.pop(event.task_id, None)
                    self._background_early.pop(event.task_id, None)
                    self._background_terminal.add(event.task_id)
                    if event.wake:
                        self._background_completions[event.task_id] = BackgroundTaskFinished(
                            task_id=event.task_id,
                            status=event.kind,
                            summary=event.summary,
                            worker_session_id=event.worker_session_id,
                            wake=True,
                            report_path=event.report_path,
                        )
                    else:
                        self._background_completions.pop(event.task_id, None)
            elif isinstance(event, SessionWoken):
                for task_id in event.task_ids:
                    self._background_completions.pop(task_id, None)
        self._background_rehydrated = True

        for task_id in tuple(self._background_early):
            if task_id in self._background_pending:
                await self._finalize_early_unlocked(task_id)

        recover_host = self.ctx.extra.get("recover_background")
        if recover_host is not None:
            for op in await recover_host(tuple(self._background_pending)):
                # A non-terminal status would be recorded as "terminal" here
                # but replay as still pending after the next restart.
                if (
                    op.task_id in self._background_pending
                    and op.status in _TERMINAL_TASK_KINDS
                ):
                    await self._settle_background_task_unlocked(op)

    async def _settle_background_task_unlocked(self, op: BackgroundTaskFinished) -> None:
        """Record a pending task's ending, or hold it to save again."""
        if op.task_id in self._background_unsaved:
            # Already held, and tried again on this very step: writing a
            # second copy could store it twice if the first one landed.
            return
        try:
            await self._finalize_background_task_unlocked(op)
        except EventNotSaved as exc:
            self._hold_unsaved_ending_unlocked(op, exc, attempts=0)

    def _hold_unsaved_ending_unlocked(
        self, op: BackgroundTaskFinished, exc: EventNotSaved | None, *, attempts: int,
    ) -> None:
        """Keep a task's ending the store did not take (``exc``; None when a
        read-back could not say), its task still pending, and save it again
        on a later step or timer (#1769)."""
        written = exc.written if exc is not None else None
        held = self._background_unsaved.get(op.task_id)
        unknown_seq = held.unknown_seq if held is not None and exc is None else None
        if written is not None and written.outcome is Outcome.UNKNOWN:
            unknown_seq = written.event.seq
        attempts += 1
        self._background_unsaved[op.task_id] = _UnsavedEnding(op, attempts, unknown_seq)
        if attempts < _BACKGROUND_STORE_MAX_ATTEMPTS:
            log.warning("could not record that background task %s ended; trying again",
                        op.task_id)
            self._schedule_background_store_retry(attempts)
        else:
            # Held still: a later lifecycle step tries again, and a restart
            # finds the task pending in the log, so the host settles it there.
            log.warning("could not record that background task %s ended after %d tries; "
                        "it stays pending", op.task_id, attempts)

    async def _save_unsaved_endings_unlocked(self) -> None:
        sid = (await self._ensure_session()).session_id
        for task_id, held in tuple(self._background_unsaved.items()):
            if self._background_unsaved.get(task_id) is not held:
                continue
            if task_id not in self._background_pending:
                # Recorded meanwhile, by a host that sent it again.
                del self._background_unsaved[task_id]
                continue
            if held.unknown_seq is not None:
                landed = await self._recorder.landed(sid, held.unknown_seq)
                if landed is Outcome.UNKNOWN:
                    self._hold_unsaved_ending_unlocked(held.op, None, attempts=held.attempts)
                    continue
                if landed is Outcome.COMMITTED:
                    # Stored after all, never announced: live clients step
                    # over its seq and a reopened session reads it. After a
                    # failed sync (WriteNotDurable) this says the store reads
                    # it, not that it survives a crash: nothing can confirm
                    # that later (after a failed fsync, the next one may pass
                    # without writing those pages), and writing it again
                    # would store it twice. A crash first finds the task
                    # pending, as for any write that was never synced (the
                    # JSONL store syncs only when asked to).
                    del self._background_unsaved[task_id]
                    self._mark_background_task_finished_unlocked(held.op)
                    continue
            try:
                await self._finalize_background_task_unlocked(held.op)
            except EventNotSaved as exc:
                self._hold_unsaved_ending_unlocked(held.op, exc, attempts=held.attempts)
            else:
                # Saved, or no longer current for the host that sent it.
                self._background_unsaved.pop(task_id, None)
        # Not every step that lands here wakes the parent itself.
        self._kick_background_wake()

    def _schedule_background_store_retry(self, failures: int) -> None:
        """Try the store again later, backing off per failure, for an engine
        with no lifecycle step coming that would try it sooner."""
        if self._background_closed or self._background_store_retry is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        delay = _BACKGROUND_STORE_RETRY_BASE_SECONDS * 2 ** max(failures - 1, 0)
        self._background_store_retry = loop.call_later(
            delay, self._background_store_retry_due
        )

    def _background_store_retry_due(self) -> None:
        self._background_store_retry = None
        self._start_background_store_retry()

    def _start_background_store_retry(self) -> None:
        if self._background_closed:
            return
        running = self._background_store_retry_task
        if running is not None and not running.done():
            # Due while the last pass still runs (awaiting another task's
            # slow write, say): run again once it is done, not never.
            if not self._background_store_retry_owed:
                self._background_store_retry_owed = True
                running.add_done_callback(self._background_store_retry_rerun)
            return
        self._background_store_retry_task = asyncio.create_task(self._retry_background_store())

    def _background_store_retry_rerun(self, _done: asyncio.Task) -> None:
        self._background_store_retry_owed = False
        self._start_background_store_retry()

    def _background_store_retrying(self) -> bool:
        """Whether a store retry is still coming: timed, running or owed."""
        if self._background_closed:
            return False
        running = self._background_store_retry_task
        return (
            self._background_store_retry is not None
            or self._background_store_retry_owed
            or (running is not None and not running.done())
        )

    async def wait_background_store(self) -> tuple[int, tuple[str, ...]]:
        """Wait until no store retry is coming (#1769, #1812), for a host
        about to exit. Returns how many endings owing a wake were recorded
        so far, ever (one recorded meanwhile has its wake turn still to come),
        and the ids of tasks whose ending is still held unsaved: those stay
        pending in this process and in the log."""
        while self._background_store_retrying():
            await asyncio.sleep(_BACKGROUND_STORE_SETTLE_POLL_SECONDS)
        return self._background_wakes_recorded, tuple(sorted(self._background_unsaved))

    async def _retry_background_store(self) -> None:
        async with self._background_lock:
            if self._background_closed:
                return
            try:
                await self._rehydrate_background_lifecycle_unlocked()
            except Exception:  # noqa: BLE001 — nobody awaits a timer's task
                # The store failed before a read or write could be judged
                # (opening the session, say). The next lifecycle step tries
                # again.
                log.warning("could not bring the background tasks of this session up "
                            "to date with the store", exc_info=True)
                return
            should_wake = bool(self._background_completions)
        if should_wake:
            self._kick_background_wake()

    def _park_pending_ids(self) -> tuple[str, ...]:
        """The pending task ids a park is actually WAITING on.

        A ``serves`` receipt (a dev server, a tunnel — see
        ``BackgroundTaskReceipt.serves``) is tracked and surfaced like any
        other background task, but it is not work whose result the session
        wants: its only "completion" is its own death. Counting it would park
        the session on every turn that had a server running, so it is excluded
        here — the one place park accounting is decided. A turn whose only
        live tasks are serving ones therefore parks on nothing and emits no
        ``SessionParked`` at all.
        """
        return tuple(sorted(
            task_id
            for task_id, receipt in self._background_pending.items()
            if not receipt.serves
        ))

    async def _background_task_started(self, receipt: BackgroundTaskReceipt) -> None:
        should_wake = False
        async with self._background_lock:
            await self._rehydrate_background_lifecycle_unlocked()
            known = (
                receipt.task_id in self._background_pending
                or receipt.task_id in self._background_terminal
            )
            if not known:
                self._background_pending[receipt.task_id] = receipt
                meta = await self._ensure_session()
                await self._emit(SubagentEvent(
                    session_id=meta.session_id,
                    turn_id=self._active_turn_id,
                    task_id=receipt.task_id,
                    kind="started",
                    description=receipt.description,
                    worker_session_id=receipt.worker_session_id,
                    # A task that has only just started owes nobody a wake yet.
                    wake_disposition=WAKE_NOT_APPLICABLE,
                    serves=receipt.serves,
                ))
                if receipt.task_id in self._background_early:
                    await self._finalize_early_unlocked(receipt.task_id)
                elif self._background_turn_terminal:
                    parked_on = self._park_pending_ids()
                    if parked_on:
                        await self._emit(SessionParked(
                            session_id=meta.session_id,
                            turn_id=self._active_turn_id,
                            pending_task_ids=parked_on,
                            reason="background_tasks",
                        ))
            should_wake = bool(self._background_completions)
        if should_wake:
            self._kick_background_wake()

    async def _finish_background_task(self, op: BackgroundTaskFinished) -> None:
        if op.status not in _TERMINAL_TASK_KINDS:
            raise ValueError(
                "background task status must be finished, failed, or cancelled"
            )

        async with self._background_lock:
            await self._rehydrate_background_lifecycle_unlocked()
            if op.is_current is not None and not op.is_current():
                return
            if op.task_id not in self._background_terminal:
                if op.task_id in self._background_pending:
                    await self._settle_background_task_unlocked(op)
                elif op.task_id not in self._background_early:
                    meta = await self._ensure_session()
                    if op.is_current is not None and not op.is_current():
                        return
                    try:
                        await self._emit(SubagentEvent(
                            session_id=meta.session_id,
                            turn_id=self._active_turn_id,
                            task_id=op.task_id,
                            kind="completion_pending",
                            summary=op.summary,
                            worker_session_id=op.worker_session_id,
                            wake=op.wake,
                            status=op.status,
                            # Still a placeholder — the real terminal event carries
                            # the disposition that counts.
                            wake_disposition=WAKE_NOT_APPLICABLE,
                            report_path=op.report_path,
                        ))
                    except EventNotSaved:
                        # Held anyway: the receipt still records the real
                        # ending. Only a restart before then loses it, as if
                        # the host had never sent it.
                        log.warning("could not record the early ending of background "
                                    "task %s", op.task_id, exc_info=True)
                    self._background_early[op.task_id] = op
            should_wake = bool(self._background_completions)
        if should_wake:
            self._kick_background_wake()

    async def _finalize_early_unlocked(self, task_id: str) -> None:
        """Settle a completion that arrived before its receipt, now that the
        receipt is pending."""
        await self._settle_background_task_unlocked(self._background_early.pop(task_id))

    def _ending_worker_session_id(self, op: BackgroundTaskFinished) -> str | None:
        receipt = self._background_pending.get(op.task_id)
        return op.worker_session_id or (
            receipt.worker_session_id if receipt is not None else None
        )

    async def _finalize_background_task_unlocked(
        self, op: BackgroundTaskFinished
    ) -> None:
        """Record a task's terminal event, then count it finished (#1769).

        Nothing changes until the store holds the event: one it does not take
        raises :class:`EventNotSaved` with the task still pending, here as in
        the log (callers hold it with :meth:`_hold_unsaved_ending_unlocked`).
        """
        meta = await self._ensure_session()
        if op.is_current is not None and not op.is_current():
            return
        receipt = self._background_pending.get(op.task_id)
        worker_session_id = self._ending_worker_session_id(op)
        await self._emit(SubagentEvent(
            session_id=meta.session_id,
            turn_id=self._active_turn_id,
            task_id=op.task_id,
            kind=op.status,
            description=receipt.description if receipt is not None else None,
            summary=op.summary,
            worker_session_id=worker_session_id,
            wake=op.wake,
            # The one place the distinction is real: a terminal completion the
            # engine will wake for, versus one where a wake is owed but the
            # host performs it instead of us.
            wake_disposition=WAKE_AUTO if op.wake else WAKE_SUPPRESSED,
            report_path=op.report_path,
        ))
        self._mark_background_task_finished_unlocked(op)

    def _mark_background_task_finished_unlocked(self, op: BackgroundTaskFinished) -> None:
        """Count a task finished whose terminal event the store holds."""
        worker_session_id = self._ending_worker_session_id(op)
        self._background_pending.pop(op.task_id, None)
        self._background_terminal.add(op.task_id)
        if op.wake:
            self._background_wakes_recorded += 1
            self._background_completions[op.task_id] = BackgroundTaskFinished(
                task_id=op.task_id,
                status=op.status,
                summary=op.summary,
                worker_session_id=worker_session_id,
                wake=True,
                report_path=op.report_path,
            )

    async def _emit_terminal_with_park(self, event: Event) -> Event:
        if not isinstance(event, _TERMINAL_EVENTS):
            return await self._emit(event)
        async with self._background_lock:
            await self._rehydrate_background_lifecycle_unlocked()
            parked_on = self._park_pending_ids()
            if parked_on:
                try:
                    await self._emit(SessionParked(
                        session_id=event.session_id,
                        node_id=event.node_id,
                        turn_id=event.turn_id,
                        pending_task_ids=parked_on,
                        reason="background_tasks",
                    ))
                except EventNotSaved:
                    # Never announced. A failing or stopped turn still ends
                    # where the user can see it; a completed one fails instead.
                    if policy_for(type(event)) is not Policy.LAST_WORD:
                        raise
                    log.warning("could not park %s on its background tasks; ending "
                                "the turn anyway", event.session_id, exc_info=True)
            emitted = await self._emit(event)
            self._background_turn_terminal = True
            should_wake = bool(self._background_completions)
        if should_wake:
            self._kick_background_wake()
        return emitted

    async def _mark_background_woken(
        self, op: UserTurn, session_id: str, node_id: str, turn_id: str
    ) -> None:
        # Reached by every user turn once its node is written, wake or not: a
        # turn that got this far shows turns can start again, so a latch left
        # by earlier failed wakes lifts here and the retry budget resets.
        self._background_wake_failures = 0
        self._background_wake_blocked = False
        if not op.wake_task_ids:
            return
        async with self._background_lock:
            await self._emit(SessionWoken(
                session_id=session_id,
                node_id=node_id,
                turn_id=turn_id,
                task_ids=op.wake_task_ids,
                reason="background_task_completion",
            ))
            for task_id in op.wake_task_ids:
                self._background_completions.pop(task_id, None)

    def _schedule_background_wake_retry(self) -> None:
        """Kick delivery again after a failed wake, backing off per failure.

        ``wait_turn`` re-kicks on its own as soon as the failed wake settles,
        so the timer only matters when nobody is waiting on the engine.
        """
        if self._background_closed:
            return
        delay = _BACKGROUND_WAKE_RETRY_BASE_SECONDS * 2 ** (
            self._background_wake_failures - 1
        )
        if self._background_wake_retry is not None:
            self._background_wake_retry.cancel()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._background_wake_retry = loop.call_later(
            delay, self._background_wake_retry_due
        )

    def _background_wake_retry_due(self) -> None:
        self._background_wake_retry = None
        self._kick_background_wake()

    def _kick_background_wake(self) -> None:
        if (
            self._background_closed
            or self._background_wake_blocked
            or not self._background_completions
        ):
            return
        current = self._turn_task
        if current is not None and not current.done():
            if self._background_waiting_on is current:
                return
            self._background_waiting_on = current
            current.add_done_callback(self._background_turn_finished)
            return
        if self._background_wake_task is not None and not self._background_wake_task.done():
            return
        try:
            self._background_wake_task = asyncio.create_task(
                self._claim_background_wake()
            )
        except RuntimeError:
            return

    def _background_turn_finished(self, task: asyncio.Task) -> None:
        if self._background_waiting_on is task:
            self._background_waiting_on = None
        self._kick_background_wake()

    async def _claim_background_wake(self) -> None:
        async with self._background_lock:
            if self._background_closed or not self._background_completions:
                return
            current = self._turn_task
            if current is not None and not current.done():
                self._kick_background_wake()
                return
            completions = tuple(self._background_completions.values())
            wake_turn = asyncio.create_task(self._run_background_wake(completions))
            self._turn_task = wake_turn

    async def _run_background_wake(
        self, completions: Iterable[BackgroundTaskFinished]
    ) -> None:
        # Close can win after the wake was claimed but before this task runs.
        # Do not clear its stop flag or start a turn on the closing engine.
        if self._background_closed:
            return
        batch = tuple(completions)
        task_ids = tuple(item.task_id for item in batch)
        self._interrupted.clear()
        try:
            await self._run_turn(UserTurn(
                content=self._background_wake_content(batch),
                wake_task_ids=task_ids,
                source="unpark",
            ))
        finally:
            # The engine failed before persisting the synthetic user node and
            # its SessionWoken marker. Keep the completion and try again a
            # bounded number of times; after that, latch delivery off until a
            # user turn shows the engine can run turns again (or a fresh
            # engine picks the completion up from the store).
            if any(task_id in self._background_completions for task_id in task_ids):
                self._background_wake_failures += 1
                if self._background_wake_failures >= _BACKGROUND_WAKE_MAX_ATTEMPTS:
                    self._background_wake_blocked = True
                else:
                    self._schedule_background_wake_retry()

    @staticmethod
    def _background_wake_content(
        completions: Iterable[BackgroundTaskFinished],
    ) -> str:
        """The synthetic user turn a completed background worker wakes into.

        When the host names a report file, this carries the same contract the
        synchronous Task path does: a head of the report plus the handle that
        opens the whole of it.
        """
        sections = [
            "<system-reminder>",
            (
                "Background work completed while this session was parked. Continue "
                "from the results below. Do not repeat work that is already complete."
            ),
        ]
        for item in completions:
            # Everything below comes from the worker, and this text sits inside
            # the trusted reminder fence: a summary carrying its own closing tag
            # or a steer marker would forge a control channel. Defang all of it.
            task_id = defang_harness_markers(str(item.task_id))
            status = defang_harness_markers(str(item.status))
            sections.append(f"\nTask {task_id} ({status}):")
            summary = defang_harness_markers(item.summary or "(no summary was provided)")
            path = defang_harness_markers((item.report_path or "").strip())
            if not path:
                # Nothing to point at, so nothing may be dropped: an elided
                # summary with no recovery handle is the failure being fixed.
                sections.append(fence_shell_output(summary, f"background task {task_id} output"))
                continue
            if len(summary) > _REPORT_HEAD_CHARS:
                sections.append(fence_shell_output(
                    summary[:_REPORT_HEAD_CHARS].rstrip() + "…",
                    f"background task {task_id} output",
                ))
                sections.append(
                    f"[report head only — {len(summary)} chars in full. The "
                    f"complete report is at {path}: Read it. HistoryExpand "
                    f"cannot help here (the rest was never in this "
                    f"conversation), and re-running the task is never the "
                    f"recovery.]"
                )
            else:
                sections.append(fence_shell_output(summary, f"background task {task_id} output"))
                sections.append(f"[full report: {path} — Read it for detail.]")
        sections.append("</system-reminder>")
        return "\n".join(sections)

    async def _wait_background_turns(self) -> None:
        observed: set[asyncio.Task[Any]] = set()
        while True:
            tasks: list[asyncio.Task[Any]] = []
            for candidate in (self._background_wake_task, self._question_wake_task, self._turn_task):
                if candidate is not None and candidate not in observed and candidate not in tasks:
                    tasks.append(candidate)
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=False)
                observed.update(tasks)
                continue
            await asyncio.sleep(0)
            if (self._background_closed or not self._background_completions
                    or self._background_wake_blocked):
                return
            self._kick_background_wake()

    async def _close_background_lifecycle(self) -> None:
        self._background_closed = True
        question_wake = self._question_wake_task
        if question_wake is not None and not question_wake.done():
            question_wake.cancel()
            await asyncio.gather(question_wake, return_exceptions=True)
        if self._background_wake_retry is not None:
            self._background_wake_retry.cancel()
            self._background_wake_retry = None
        if self._background_store_retry is not None:
            self._background_store_retry.cancel()
            self._background_store_retry = None
        store_retry = self._background_store_retry_task
        if store_retry is not None and not store_retry.done():
            store_retry.cancel()
            await await_cancelled_child(store_retry)
        wake = self._background_wake_task
        if wake is not None and not wake.done():
            wake.cancel()
            await await_cancelled_child(wake)

        spawns = set(self._background_spawn_tasks)
        if spawns:
            _, unsettled = await asyncio.wait(
                spawns, timeout=_BACKGROUND_SPAWN_SETTLE_TIMEOUT
            )
            for task in unsettled:
                task.cancel()
            if unsettled:
                await asyncio.gather(*unsettled, return_exceptions=True)

        async with self._background_lock:
            parked_on = self._park_pending_ids()
            if (
                parked_on
                and not self._background_turn_terminal
                and self._session is not None
            ):
                try:
                    await self._emit(SessionParked(
                        session_id=self._session.session_id,
                        turn_id=self._active_turn_id,
                        pending_task_ids=parked_on,
                        reason="engine_closed",
                    ))
                except EventNotSaved:
                    # The close goes on: the log's own "started" rows already
                    # say these tasks are pending after a restart.
                    log.warning("could not record that %s closed parked", self._session.session_id,
                                exc_info=True)
