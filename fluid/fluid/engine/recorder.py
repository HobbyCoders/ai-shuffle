"""One way to save and announce a session's events, shared by every engine.

The native loop, the delegated Claude Code loop and the Antigravity loop all
used to publish an event on the bus first and save it second. When the save
failed, live clients had already seen something the session record does not
hold: a turn that started but never did, a reply a reopened chat has lost, two
endings for one turn. :class:`SessionRecorder` reverses the order for every
event that matters and makes each write's result explicit.

Each event type has one policy (:func:`policy_for`):

``LIVE``
    Never saved (``LIVE_ONLY_EVENTS``): announced only. May be skipped.
``REBUILDABLE``
    Streaming deltas (``RECONSTRUCTIBLE_EVENTS``). Announced first so a
    reply appears as it is written, then saved best-effort; a failed save
    costs a gap in the replay log, never the turn, because the stored
    assistant message carries the same text.
``MUST_SAVE``
    Everything else. Saved, then announced; an event the store did not take
    is not announced, and :meth:`SessionRecorder.record` raises
    :class:`EventNotSaved` so the engine ends the turn on an error.
``LAST_WORD``
    ``ErrorEvent`` and ``Interrupted``, the events that end a turn that is
    already failing or stopping. Saved first like ``MUST_SAVE``, but
    announced even when the save fails: a turn whose final error cannot be
    stored must still end where the user can see it.

Every write reports one :class:`Outcome`: ``COMMITTED`` (the store has it),
``REFUSED`` (the store does not) or ``UNKNOWN`` (the write failed and reading
it back failed too, or the store said the record landed but may not be
durable: :class:`~fluid.store.base.WriteNotDurable`). A write that raises is
read back before it is judged, so a store that commits and then reports an
error does not end a turn twice. A refused event's seq is used again by the
next event; an unknown one's is retired, because the store may hold it.

A turn whose ``TurnComplete`` is unknown may already be stored as ended. The
``LAST_WORD`` ending the engine falls back to reads that seq back once more:
saved as usual when the store says the completion is absent, otherwise
announced but not saved, so a reopened chat never replays two endings for one
turn.

The resume handle goes through :meth:`SessionRecorder.save_handle`, which
says whether the store holds the handle rather than hiding a failure. A store
whose ``get_session`` serves a cache can offer ``stored_cli_session_id`` to
read the handle from storage itself; a write that raised is judged by it.
"""

from __future__ import annotations

import asyncio
import enum
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from fluid.events.model import (
    LIVE_ONLY_EVENTS,
    ErrorEvent,
    Event,
    Interrupted,
    TurnComplete,
)
from fluid.store.base import RECONSTRUCTIBLE_EVENTS, WriteNotDurable, persist_event

log = logging.getLogger(__name__)


class Policy(enum.Enum):
    LIVE = "live"
    REBUILDABLE = "rebuildable"
    MUST_SAVE = "must_save"
    LAST_WORD = "last_word"


class Outcome(enum.Enum):
    COMMITTED = "committed"
    REFUSED = "refused"
    UNKNOWN = "unknown"


LAST_WORD_EVENTS: tuple[type[Event], ...] = (ErrorEvent, Interrupted)


def policy_for(event_type: type[Event]) -> Policy:
    """The save policy for one event type (see the module docstring)."""
    if issubclass(event_type, LIVE_ONLY_EVENTS):
        return Policy.LIVE
    if issubclass(event_type, RECONSTRUCTIBLE_EVENTS):
        return Policy.REBUILDABLE
    if issubclass(event_type, LAST_WORD_EVENTS):
        return Policy.LAST_WORD
    return Policy.MUST_SAVE


@dataclass(frozen=True)
class Written:
    """What became of one event: its sequenced form, the store's answer
    (None for an event never written: a ``LIVE`` one, or the fallback ending
    of a turn whose ``TurnComplete`` is unknown) and whether live clients
    were told."""

    event: Event
    outcome: Outcome | None
    announced: bool
    error: BaseException | None = None


class EventNotSaved(RuntimeError):
    """A ``MUST_SAVE`` event the store did not take; it was not announced."""

    def __init__(self, written: Written) -> None:
        self.written = written
        outcome = written.outcome.value if written.outcome else "not saved"
        super().__init__(
            f"{type(written.event).__name__} was not saved ({outcome}): {written.error!r}"
        )


class _Owner(Protocol):
    bus: Any
    store: Any


class SessionRecorder:
    """Save, then announce, for one engine's ``bus`` and ``store``.

    Reads ``owner.bus`` and ``owner.store`` on every write, so an engine (or a
    test) that replaces either keeps recording through the new one.
    ``on_dropped`` is told about a streaming delta the store did not take.
    """

    def __init__(
        self,
        owner: _Owner,
        *,
        on_dropped: Callable[[Event, BaseException], None] | None = None,
    ) -> None:
        self._owner = owner
        self._on_dropped = on_dropped
        self._handle_unsupported_logged = False
        # The turn (and seq) whose TurnComplete may or may not be stored: its
        # fallback ending is never saved beside a stored one.
        self._ending_unknown: tuple[str, int] | None = None

    async def record(self, event: Event) -> Event:
        """Write ``event`` and return it as announced (with its seq).

        Raises :class:`EventNotSaved` when a ``MUST_SAVE`` event was not
        saved, and so not announced.
        """
        written = await self.write(event)
        if not written.announced:
            raise EventNotSaved(written) from written.error
        return written.event

    async def write(self, event: Event) -> Written:
        """Write ``event`` under its policy and report what happened. Store
        failures are reported, not raised; cancellation propagates."""
        bus, store = self._owner.bus, self._owner.store
        policy = policy_for(type(event))
        if policy is Policy.LIVE:
            return Written(await bus.publish(event), None, True)
        sid = event.session_id
        async with bus.holding(sid):
            if policy is Policy.REBUILDABLE:
                sequenced = await bus.publish(event)
                try:
                    await persist_event(store, sequenced)
                except Exception as exc:  # noqa: BLE001 — a delta never costs the turn
                    self._dropped(sequenced, exc)
                    return Written(sequenced, Outcome.UNKNOWN, True, exc)
                return Written(sequenced, Outcome.COMMITTED, True)
            if policy is Policy.LAST_WORD and await self._ending_may_be_stored(store, event):
                log.warning(
                    "%s for %s announced, not saved: the turn's TurnComplete may "
                    "already be stored", type(event).__name__, sid,
                )
                return Written(await bus.publish(event), None, True)
            sequenced = bus.stamp(event)
            error: BaseException | None = None
            try:
                try:
                    await persist_event(store, sequenced)
                    outcome = Outcome.COMMITTED
                except WriteNotDurable as exc:
                    # Landed, so the store reads it back, yet it may not
                    # survive a crash: neither saved nor refused.
                    error, outcome = exc, Outcome.UNKNOWN
                except Exception as exc:  # noqa: BLE001 — judged and reported below
                    error = exc
                    outcome = await self._read_back(store, sid, sequenced.seq)
            except asyncio.CancelledError:
                # Cancelled in the write or in reading it back: it may have
                # landed, so never number another event the same.
                bus.skip(sid, sequenced.seq)
                raise
            if (outcome is Outcome.UNKNOWN and isinstance(event, TurnComplete)
                    and event.turn_id is not None):
                self._ending_unknown = (event.turn_id, sequenced.seq)
            if outcome is Outcome.COMMITTED or policy is Policy.LAST_WORD:
                if outcome is not Outcome.COMMITTED:
                    log.warning(
                        "store did not save %s for %s (%s: %s); announcing it anyway "
                        "so the turn visibly ends", type(event).__name__, sid,
                        outcome.value, error,
                    )
                published = await bus.publish(sequenced)
                return Written(published, outcome, True, error)
            if outcome is Outcome.UNKNOWN:
                bus.skip(sid, sequenced.seq)
            log.warning(
                "store did not save %s for %s (%s: %s); not announced",
                type(event).__name__, sid, outcome.value, error,
            )
            return Written(sequenced, outcome, False, error)

    async def save_handle(self, session_id: str, handle: str | None) -> Outcome:
        """Save the resume handle (``None`` clears it) and say whether the
        store holds it. A write that raises is judged by reading the session
        back; never raises for a store failure, and cancellation propagates."""
        store = self._owner.store
        setter = getattr(store, "set_cli_session_id", None)
        if setter is None:
            if not self._handle_unsupported_logged:
                self._handle_unsupported_logged = True
                log.warning(
                    "store %s cannot save a resume handle; the agent's conversation "
                    "is not resumed after a restart", type(store).__name__,
                )
            return Outcome.REFUSED
        try:
            await setter(session_id, handle)
            return Outcome.COMMITTED
        except WriteNotDurable as exc:
            error, outcome = exc, Outcome.UNKNOWN
        except Exception as exc:  # noqa: BLE001 — judged and reported below
            error = exc
            try:
                held = await self.stored_handle(session_id) == handle
            except Exception:
                log.debug("reading back the resume handle failed", exc_info=True)
                outcome = Outcome.UNKNOWN
            else:
                outcome = Outcome.COMMITTED if held else Outcome.REFUSED
        if outcome is not Outcome.COMMITTED:
            log.warning(
                "store did not save the resume handle for %s (%s: %s: %s)",
                session_id, outcome.value, type(error).__name__, error,
            )
        return outcome

    async def stored_handle(self, session_id: str) -> str | None:
        """The resume handle the store holds, from storage itself where the
        store can say (``stored_cli_session_id``). Raises when it cannot be
        read."""
        store = self._owner.store
        stored = getattr(store, "stored_cli_session_id", None)
        if callable(stored):
            return await stored(session_id)
        meta = await store.get_session(session_id)
        return meta.cli_session_id if meta is not None else None

    async def _ending_may_be_stored(self, store: Any, event: Event) -> bool:
        """Whether ``event`` (a ``LAST_WORD``) ends a turn whose unknown
        ``TurnComplete`` the store may hold. Read back once more: a store that
        has recovered and lacks it gets the fallback ending saved as usual."""
        unknown = self._ending_unknown
        if unknown is None or event.turn_id != unknown[0]:
            return False
        if await self._read_back(store, event.session_id, unknown[1]) is Outcome.REFUSED:
            self._ending_unknown = None
            return False
        return True

    async def landed(self, session_id: str, seq: int) -> Outcome:
        """Whether the store now holds ``seq``, a write that was judged
        ``UNKNOWN``: ``UNKNOWN`` again while the store cannot say."""
        return await self._read_back(self._owner.store, session_id, seq)

    async def _read_back(self, store: Any, session_id: str, seq: int) -> Outcome:
        """Whether the write of ``seq`` that raised landed anyway."""
        try:
            tail = await store.events_since(session_id, seq - 1)
        except Exception:
            log.debug("reading back seq %s failed", seq, exc_info=True)
            return Outcome.UNKNOWN
        landed = any(stored.seq == seq for stored in tail)
        return Outcome.COMMITTED if landed else Outcome.REFUSED

    def _dropped(self, event: Event, exc: BaseException) -> None:
        if self._on_dropped is not None:
            self._on_dropped(event, exc)
        else:
            log.debug("store did not save a %s event: %r", type(event).__name__, exc)
