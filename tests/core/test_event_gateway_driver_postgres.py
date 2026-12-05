"""Real LISTEN driver controls and isolation, with an external process deadline."""
import json
import os

import pytest

from app.core import event_listener
from tests.core.network.test_transcript_op_retention_postgres import cluster  # noqa: F401
from tests.db.schema_lifecycle_helpers import pg_connect

pytestmark = pytest.mark.skipif(os.name == "nt", reason="raw socket descriptor replacement")


def kwargs_for(cluster):
    conn = pg_connect(cluster)
    try:
        return {**conn.get_dsn_parameters(), "password": cluster["password"]}
    finally:
        conn.close()


def test_real_listener_delivers_then_recovers_from_child_exit(cluster):
    listener = event_listener.NotificationListener(kwargs_for(cluster))
    try:
        import time
        deadline = time.monotonic() + 5
        while not listener.connected:
            listener.read()
            assert time.monotonic() < deadline
            time.sleep(.01)
        sender = pg_connect(cluster)
        try:
            sender.cursor().execute("SELECT pg_notify('session_events', %s)", ('{"session_id":"chat","max_seq":8}',))
        finally:
            sender.close()
        payloads = []
        while not payloads:
            payloads, overflow = listener.read()
            assert not overflow and time.monotonic() < deadline
            time.sleep(.01)
        assert json.loads(payloads[0]) == {"session_id": "chat", "max_seq": 8}
        listener._child.kill()
        listener._child.wait(timeout=2)
        with pytest.raises(RuntimeError, match="exited"):
            listener.read()
    finally:
        listener.close()


def test_mailbox_overflow_forces_reconcile_without_unbounded_growth():
    import mmap
    import time
    from unittest.mock import Mock

    listener = object.__new__(event_listener.NotificationListener)
    listener._memory = mmap.mmap(-1, event_listener._SIZE)
    listener._child = Mock()
    listener._child.poll.return_value = None
    listener._seen = 0
    listener._started = time.monotonic()
    try:
        event_listener._store(listener._memory, 8, time.monotonic_ns())
        for sequence in range(1, event_listener._SLOTS + 10):
            event_listener._publish(listener._memory, sequence, str(sequence))
        payloads, overflow = listener.read()
        assert overflow and len(payloads) == event_listener._SLOTS
        assert payloads[-1] == str(event_listener._SLOTS + 9)
        assert listener.read() == ([], False)
    finally:
        listener._memory.close()
