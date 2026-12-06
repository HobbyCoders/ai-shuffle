"""Damping of the event-gateway busy re-check (audit W5 / F8).

``streaming_status`` registers a listener that fires on EVERY notify tick — ~7
per second per streaming session (the recorder's 150 ms flush). Each tick used
to pop the guard TTL cache and run an uncached ``runs`` + ``turns`` read that
almost always diffed to "no change". These tests pin the two dampers and the
transitions they must NOT break.
"""

import asyncio

import pytest

from app.core import streaming_status


@pytest.fixture(autouse=True)
def _reset():
    streaming_status._reset_state()
    yield
    streaming_status._reset_state()


async def test_idle_to_busy_edge_still_broadcasts_through_a_tick(
    mock_db, monkeypatch
):
    sent = []

    async def _send(session_id, is_streaming, info):
        sent.append((session_id, is_streaming))

    monkeypatch.setattr(streaming_status, "_send_streaming_changed", _send)
    monkeypatch.setattr(streaming_status, "_has_active_run_db", lambda sid: True)
    monkeypatch.setattr(
        streaming_status, "_broadcast_info", lambda sid: {"user_id": "admin"}
    )

    streaming_status.notify_gateway_tick("s1")
    for _ in range(20):
        streaming_status.notify_gateway_tick("s1")
    await asyncio.sleep(0.2)

    assert sent == [("s1", True)]  # exactly one spinner-on frame


def test_tick_from_a_foreign_thread_without_a_loop_is_a_noop(monkeypatch):
    """The listener thread has no running loop and may see none captured."""
    streaming_status._loop = None
    streaming_status.notify_gateway_tick("s1")  # must not raise
    assert streaming_status._tick_pending == {}
