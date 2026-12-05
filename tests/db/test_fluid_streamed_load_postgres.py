"""Real server-cursor timeouts, rollback, pool reuse, and atomic cold hydration."""
from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
import time
from uuid import uuid4

import pytest

from tests.db.postgres_harness import pg_schema, requires_real_pg  # noqa: F401 (autouse)

pytestmark = requires_real_pg


async def _transcript():
    from app.core.provider.fluid_pg_store import PgFluidStore
    from fluid.messages import Message, Text
    from fluid.store.base import SessionNode

    writer = PgFluidStore()
    session_id = f"ses_{uuid4().hex}"
    await writer.create_session(session_id)
    parent = None
    # Cross the 32-row FETCH boundary; the writer is the real producing path.
    for i in range(33):
        key = f"node-{i:02d}"
        await writer.append(session_id, SessionNode(
            node_id=key, parent_id=parent,
            message=Message(role="user", content=[Text(text=key)])))
        parent = key
    return PgFluidStore(), session_id


@pytest.fixture
def load_budgets(monkeypatch):
    from app.core.provider import fluid_pg_store as module
    from app.db import base

    # Healthy loads use production budgets unless a test explicitly opts in.
    control = SimpleNamespace(idle=None, completed=[])
    real_db = base.get_db
    budgets = ("idle_in_transaction_session_timeout", "statement_timeout", "lock_timeout")

    def settings(conn):
        values = []
        cur = conn.cursor()
        for key in budgets:
            cur.execute(f"SHOW {key}")
            values.append(cur.fetchone()[key])
        return tuple(values)

    @contextmanager
    def opened():
        previous = None
        try:
            with real_db() as conn:
                previous = settings(conn)
                pid = conn.get_backend_pid()
                original = conn
                cur = conn.cursor()
                if control.idle is not None:
                    cur.execute("SET LOCAL idle_in_transaction_session_timeout = %s", (control.idle,))
                yield conn
        finally:
            # The real get_db has committed/rolled back and returned its slot.
            if previous is not None:
                with real_db() as conn:
                    if not original.closed:
                        assert conn.get_backend_pid() == pid
                    assert settings(conn) == previous
                    control.completed.append(pid)

    monkeypatch.setattr(module, "get_db", opened)
    return control


def _empty_cache(store, session_id):
    assert session_id not in store._loaded
    assert session_id not in store._sessions
    assert not store._nodes
    assert not store._node_sizes


@pytest.mark.asyncio
async def test_slow_decode_failure_rolls_back_without_publishing_and_retries(monkeypatch, load_budgets):
    from app.core.provider import fluid_pg_store as module
    from app.db import base

    cold, session_id = await _transcript()
    original = module.Message.from_dict

    def broken(raw):
        time.sleep(0.08)
        if raw["content"][0]["text"] == "node-32":
            raise ValueError("decode failed after the next FETCH")
        return original(raw)

    monkeypatch.setattr(module.Message, "from_dict", broken)
    with pytest.raises(ValueError, match="decode failed"):
        await cold.get_session(session_id)
    _empty_cache(cold, session_id)
    assert not base._pg_pool._used
    # This is the same store, session, and PostgreSQL pool after rollback.
    monkeypatch.setattr(module.Message, "from_dict", original)
    assert await cold.get_session(session_id)
    assert len(cold._nodes[session_id]) == 33
    assert load_budgets.completed
    assert not base._pg_pool._used
