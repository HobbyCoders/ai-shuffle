"""Unit tests for app/core/streaming_status.py — the durable session-busy view.

Busy truth comes from REAL runs-table writer sequences (``runs.claim_run`` /
``release_run``, plus the negative-TTL trick from tests/db/test_runs.py for an
already-expired lease) — never from planting state into the module's private
dicts. Broadcast assertions capture the module's send hook (or, for the
wire-shape test, the sync engine's ``_broadcast_user_message`` helper itself).
"""

import asyncio
import time

import pytest

from app.core import streaming_status
from app.db import database
from app.db import runs


@pytest.fixture(autouse=True)
def _fresh_status_state():
    """The guard cache / last-broadcast map are module-global — isolate tests."""
    streaming_status._reset_state()
    yield
    streaming_status._reset_state()


class _Recorder:
    """Async stand-in for streaming_status._send_streaming_changed."""

    def __init__(self):
        self.calls = []

    async def __call__(self, session_id, is_streaming, info):
        self.calls.append((session_id, is_streaming, info))


async def _wait_until(pred, timeout=2.0):
    """Poll ``pred`` until true or timeout (notify schedules background tasks)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        await asyncio.sleep(0.01)
    return pred()


# =============================================================================
# has_active_run — lease-valid busy reads
# =============================================================================


def test_notify_drops_the_guard_cache(mock_db):
    """notify() must pop the cache entry so guards see transitions promptly.

    Called here with no running loop and no captured loop, so the async
    re-check is skipped — the synchronous cache drop is the part under test.
    """
    r = runs.claim_run("s1", "runnerA", 60)
    assert streaming_status.has_active_run("s1") is True
    runs.release_run(r["id"], r["fence_token"])
    assert streaming_status.has_active_run("s1") is True  # still cached

    streaming_status.notify("s1")

    assert streaming_status.has_active_run("s1") is False


# =============================================================================
# notify -> uncached re-check -> diff -> broadcast
# =============================================================================

async def test_notify_broadcasts_once_per_transition(mock_db, monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(streaming_status, "_send_streaming_changed", rec)
    database.create_session(session_id="s1", profile_id="default")
    r = runs.claim_run("s1", "runnerA", 60)

    # idle -> busy: exactly one spinner-on broadcast.
    streaming_status.notify("s1")
    assert await _wait_until(lambda: len(rec.calls) == 1)
    sid, busy, info = rec.calls[0]
    assert (sid, busy) == ("s1", True)
    assert info["user_id"] == "admin"  # api_user_id NULL -> admin routing

    # Still busy: the diff says unchanged -> NO second broadcast.
    streaming_status.notify("s1")
    await asyncio.sleep(0.2)
    assert len(rec.calls) == 1

    # busy -> idle: exactly one spinner-off broadcast.
    runs.release_run(r["id"], r["fence_token"])
    streaming_status.notify("s1")
    assert await _wait_until(lambda: len(rec.calls) == 2)
    assert rec.calls[1][:2] == ("s1", False)

    # Already idle: unchanged again -> no extra broadcast.
    streaming_status.notify("s1")
    await asyncio.sleep(0.2)
    assert len(rec.calls) == 2


async def test_broadcast_uses_exact_legacy_wire_shape(mock_db, monkeypatch):
    """The frame must be byte-compatible with the legacy sync_engine emission —
    the frontend's user_streaming_changed handler needs ZERO changes."""
    from app.core.sync_engine import sync_engine

    sent = []

    async def _capture(user_id, message, source_device_id=None):
        sent.append((user_id, message))

    monkeypatch.setattr(sync_engine, "_broadcast_user_message", _capture)

    mock_db.execute(
        "INSERT INTO projects (id, name, path) VALUES ('p1', 'P', '/tmp/p')"
    )
    mock_db.commit()
    database.create_session(
        session_id="s1", profile_id="default", project_id="p1"
    )
    runs.claim_run("s1", "runnerA", 60)

    streaming_status.notify("s1")

    assert await _wait_until(lambda: len(sent) == 1)
    user_id, message = sent[0]
    assert user_id == "admin"
    # worktree_branch joins the legacy shape (additive): v2 branch sessions
    # carry their logical branch there so consumers can tell own-checkout
    # streaming apart from main-checkout streaming.
    assert message == {
        "type": "user_streaming_changed",
        "session_id": "s1",
        "is_streaming": True,
        "project_id": "p1",
        "worktree_id": None,
        "worktree_branch": None,
    }


async def test_force_notify_rebroadcasts_on_despite_stale_busy_entry(
    mock_db, monkeypatch
):
    """A run CLAIM must emit an ON frame even when _last_broadcast still holds
    the PREVIOUS turn's busy entry (the frontend already consumed that turn's
    spinner-off via its done-frame cleanup — the stale entry suppresses the
    next turn's ON frame, leaving the board spinner dark until the session is
    selected or the page refreshed)."""
    rec = _Recorder()
    monkeypatch.setattr(streaming_status, "_send_streaming_changed", rec)
    database.create_session(session_id="s1", profile_id="default")
    r1 = runs.claim_run("s1", "runnerA", 60)

    # Turn 1: plain notify (gateway-tick path) broadcasts ON once.
    streaming_status.notify("s1")
    assert await _wait_until(lambda: len(rec.calls) == 1)
    assert rec.calls[0][:2] == ("s1", True)

    # Turn 1's lease releases with NO notify reaching the module (pre-fix
    # release path / sweep hasn't run): _last_broadcast still says busy.
    runs.release_run(r1["id"], r1["fence_token"])

    # Turn 2 claims. A plain re-notify (the gateway tick its first event
    # append produces) reads busy-again and is SUPPRESSED as "unchanged"...
    r2 = runs.claim_run("s1", "runnerA", 60)
    streaming_status.notify("s1")
    await asyncio.sleep(0.15)
    assert len(rec.calls) == 1

    # ...but the CLAIM-time forced notify pushes the ON frame through.
    streaming_status.notify("s1", force=True)
    assert await _wait_until(lambda: len(rec.calls) == 2)
    assert rec.calls[1][:2] == ("s1", True)

    # Cleanup for the autouse state reset.
    runs.release_run(r2["id"], r2["fence_token"])


# =============================================================================
# Sweep reconciler — lease expiry with no terminal event
# =============================================================================

async def test_sweep_broadcasts_spinner_off_after_lease_expiry(mock_db, monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(streaming_status, "_send_streaming_changed", rec)
    database.create_session(session_id="s1", profile_id="default")
    runs.claim_run("s1", "runnerA", 60)

    streaming_status.notify("s1")
    assert await _wait_until(lambda: len(rec.calls) == 1)  # spinner on

    # Crash scenario: the lease lapses with NO terminal event — no release, no
    # notify. (Direct SQL because production reaches this state by a runner
    # dying, which no writer API can simulate.)
    mock_db.execute(
        "UPDATE runs SET lease_expires_at = datetime('now', '-5 seconds') "
        "WHERE session_id = 's1'"
    )
    mock_db.commit()

    cleared = await streaming_status.sweep_once()

    assert cleared == 1
    assert len(rec.calls) == 2
    assert rec.calls[1][:2] == ("s1", False)  # spinner off
    assert "s1" not in streaming_status._last_broadcast
    # The sweep also dropped the guard cache, so guards converge immediately.
    assert streaming_status.has_active_run("s1") is False

    # Idempotent: nothing left to clear, no duplicate broadcast.
    assert await streaming_status.sweep_once() == 0
    assert len(rec.calls) == 2


async def test_sweep_keeps_live_sessions(mock_db, monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(streaming_status, "_send_streaming_changed", rec)
    database.create_session(session_id="s1", profile_id="default")
    runs.claim_run("s1", "runnerA", 60)

    streaming_status.notify("s1")
    assert await _wait_until(lambda: len(rec.calls) == 1)

    assert await streaming_status.sweep_once() == 0  # lease still valid
    assert len(rec.calls) == 1
    assert "s1" in streaming_status._last_broadcast


# =============================================================================
# V2 turns — live-turn busy union + reap-and-kick sweep (D3)
# =============================================================================

def test_unavailable_live_turn_read_is_busy(monkeypatch):
    def unavailable():
        raise RuntimeError("turn read unavailable")
    monkeypatch.setattr(streaming_status, "get_db", unavailable)
    assert streaming_status._has_live_turn_db("draining-session") is True


async def test_sweep_reaps_dead_lease_turns_and_kicks(mock_db, monkeypatch):
    from app.core import turn_scheduler
    from app.db import turns as turns_db

    kicked = []
    monkeypatch.setattr(turn_scheduler, "kick", lambda sid: kicked.append(sid))
    tid = turns_db.enqueue_turn("s1", "user", prompt="p")["id"]
    turns_db.start_turn(tid, run_id="run-missing")  # no runs row → dead lease

    await streaming_status.sweep_once()

    # User turn requeued at its position; the session was kicked to restart it.
    assert turns_db.get_turn(tid)["state"] == "queued"
    assert kicked == ["s1"]


# =============================================================================
# get_user_streaming_sessions — connect-time snapshot join
# =============================================================================

def test_get_user_streaming_sessions_join(mock_db):
    mock_db.execute(
        "INSERT INTO projects (id, name, path) VALUES ('p1', 'P', '/tmp/p')"
    )
    mock_db.execute(
        "INSERT INTO api_users (id, name, api_key_hash) VALUES ('u1', 'U', 'x')"
    )
    mock_db.commit()
    database.create_session(
        session_id="s-admin", profile_id="default", project_id="p1"
    )
    database.create_session(
        session_id="s-user", profile_id="default", api_user_id="u1"
    )
    database.create_session(session_id="s-admin-idle", profile_id="default")
    database.create_session(session_id="s-admin-expired", profile_id="default")

    runs.claim_run("s-admin", "runnerA", 60)
    runs.claim_run("s-user", "runnerB", 60)
    runs.claim_run("s-admin-expired", "runnerC", -1)  # lapsed lease -> excluded
    # s-admin-idle has no run at all -> excluded.

    # Admin sees only admin-owned (api_user_id NULL) lease-valid sessions.
    assert streaming_status.get_user_streaming_sessions("admin") == [
        {
            "session_id": "s-admin",
            "compacting": False,
            "project_id": "p1",
            "worktree_id": None,
            "worktree_branch": None,
        }
    ]

    # An API user sees only their own.
    assert streaming_status.get_user_streaming_sessions("u1") == [
        {
            "session_id": "s-user",
            "compacting": False,
            "project_id": None,
            "worktree_id": None,
            "worktree_branch": None,
        }
    ]

    # Unknown user -> nothing.
    assert streaming_status.get_user_streaming_sessions("nobody") == []

    # The session list reads the same truth for the rows it lists (#1527).
    listed = ["s-admin", "s-user", "s-admin-idle", "s-admin-expired", "s-missing"]
    assert streaming_status.busy_session_ids(listed) == {"s-admin", "s-user"}
    assert streaming_status.busy_session_ids([]) == set()


@pytest.mark.parametrize("state", ["running", "interrupting", "draining"])
@pytest.mark.parametrize("owner", [None, "u1"])
def test_reconnect_snapshot_matches_live_turn_truth(mock_db, state, owner):
    from app.db import turns

    mock_db.execute(
        "INSERT INTO api_users (id, name, api_key_hash) VALUES ('u1', 'U', 'x')"
    )
    mock_db.commit()
    database.create_session(session_id="s-live", profile_id="default", api_user_id=owner)
    run = runs.claim_run("s-live", "runner", 60)
    turn = turns.enqueue_turn("s-live", "user", prompt="keep working")
    assert turns.start_turn(turn["id"], run_id=run["id"])
    if state in ("interrupting", "draining"):
        assert turns.interrupt_turn("s-live", "stop")
    if state == "draining":
        assert turns.escalate_to_draining(turn["id"])

    user_id = owner or "admin"
    # A live run AND live turn must not duplicate the card.
    snapshot = streaming_status.get_user_streaming_sessions(user_id)
    assert [row["session_id"] for row in snapshot] == ["s-live"]
    assert runs.release_run(run["id"], run["fence_token"])
    # Production transitions, not hand-written rows: the lease is gone but
    # the live turn has not settled. Reconnect must agree with busy guards.
    assert streaming_status._has_active_run_db("s-live") is True
    assert streaming_status.get_user_streaming_sessions(user_id) == snapshot
    assert streaming_status.busy_session_ids(["s-live"]) == {"s-live"}
    other_user = "admin" if owner else "u1"
    assert streaming_status.get_user_streaming_sessions(other_user) == []
    assert streaming_status.get_user_streaming_sessions("nobody") == []
    assert turns.settle_turn(turn["id"], "completed")
    assert streaming_status.get_user_streaming_sessions(user_id) == []
    assert streaming_status.busy_session_ids(["s-live"]) == set()


def test_busy_session_ids_fails_open(monkeypatch):
    def broken():
        raise RuntimeError("database down")

    monkeypatch.setattr(streaming_status, "get_db", broken)
    assert streaming_status.busy_session_ids(["s1"]) == set()


def test_get_user_streaming_sessions_reports_v2_branch(mock_db):
    """A v2 branch-intake session has NO legacy worktree row — its logical
    branch lives in sessions.branch. The snapshot must surface it as
    ``worktree_branch`` so consumers can tell it apart from a main-checkout
    session (it runs its own checkout and must not lock others' git actions)."""
    mock_db.execute(
        "INSERT INTO projects (id, name, path) VALUES ('p1', 'P', '/tmp/p')"
    )
    mock_db.commit()
    database.create_session(session_id="s-v2", profile_id="default", project_id="p1")
    database.set_session_branch("s-v2", "feat/login", None)
    runs.claim_run("s-v2", "runnerA", 60)

    assert streaming_status.get_user_streaming_sessions("admin") == [
        {
            "session_id": "s-v2",
            "compacting": False,
            "project_id": "p1",
            "worktree_id": None,
            "worktree_branch": "feat/login",
        }
    ]


# =============================================================================
# Compaction: a chat in the background says Compacting, not just Working
# =============================================================================

def _append(session_id, *events):
    from app.db import session_events as session_events_db

    session_events_db.append_events(session_id, [
        {"type": event[0], "payload": event[1], "turn_id": event[2] if len(event) > 2 else None}
        for event in events
    ])


@pytest.mark.parametrize("closing", [
    ("system.compaction_status", {"state": "ended"}),
    ("system.compaction_status", {"state": "failed", "error": "too big"}),
    ("system.compaction_boundary", {"subtype": "compact_boundary", "data": {}}),
    ("system.note", {"subtype": "compact_failed"}),
    ("turn.started", {}),
])
def test_snapshot_marks_a_chat_compacting_until_its_compaction_ends(mock_db, closing):
    database.create_session(session_id="s1", profile_id="default")
    runs.claim_run("s1", "runnerA", 60)
    _append("s1", ("turn.started", {}), ("system.compaction_status", {"state": "started"}))

    [row] = streaming_status.get_user_streaming_sessions("admin")
    assert row["compacting"] is True
    # Unrelated output during the compaction does not end it.
    _append("s1", ("system.note", {"subtype": "other"}))
    # Nor does a voice exchange or brief written as its own turn meanwhile.
    _append("s1", ("turn.started", {}, "voice-1"), ("turn.completed", {}, "voice-1"),
            ("turn.completed", {}, "brief-1"))
    assert streaming_status.compacting_session_ids(["s1"]) == {"s1"}

    _append("s1", closing)
    [row] = streaming_status.get_user_streaming_sessions("admin")
    assert row["compacting"] is False


async def test_recorded_compaction_events_announce_start_and_end(monkeypatch):
    from app.core import turn_recorder

    seen = []
    monkeypatch.setattr(streaming_status, "notify_compaction",
                        lambda sid, compacting: seen.append((sid, compacting)))

    turn_recorder._announce_compaction("s1", [{"type": "assistant.delta", "payload": {}}])
    turn_recorder._announce_compaction(
        "s1", [{"type": "system.compaction_status", "payload": {"state": "started"}}])
    # The last compaction event in a batch decides.
    turn_recorder._announce_compaction("s1", [
        {"type": "system.compaction_status", "payload": {"state": "started"}},
        {"type": "system.compaction_boundary", "payload": {"subtype": "compact_boundary"}},
    ])
    # A voice exchange or brief written as its own turn decides nothing.
    turn_recorder._announce_compaction("s1", [
        {"type": "turn.started", "payload": {}, "turn_id": "voice-1"},
        {"type": "turn.completed", "payload": {}, "turn_id": "brief-1"},
    ])
    turn_recorder._announce_compaction("s1", [{"type": "turn.completed", "payload": {}}])
    assert seen == [("s1", True), ("s1", False), ("s1", False)]
