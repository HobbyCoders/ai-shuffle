"""The 30-day expiry of a Google duty reaches the mirror on a second worker (#2261 g-mail).

The owner's sweep rewrites a post's event in place and deletes the run's
hidden session; a worker holding a mirror of both ends up with neither the
text nor the session, and its readers start the rewritten log again.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

from app.core.google_workspace import retention
from app.core.session_modes import work_session_id
from app.db import database
from app.db import network as store
from app.db import session_events as events_db
from app.network import engine
from tests.core.network.harness import converge, join

FIELDS = {"text": retention.REMOVED_TEXT, "proposed_actions": [], "run_session_id": None}


def _note(session_id: str, event_id: str) -> dict:
    with store.get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT payload FROM session_events WHERE session_id=%s AND id=%s", (session_id, event_id))
        payload = cur.fetchone()["payload"]
    return (json.loads(payload) if isinstance(payload, str) else payload)["data"]


def test_a_redacted_post_and_a_deleted_run_reach_the_mirror(workers):
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home", device_name="A")
    join(a, b)
    event_id = str(uuid.uuid4())
    run_event = uuid.uuid4().hex + uuid.uuid4().hex
    run = work_session_id(run_event)
    with a.active():
        database.create_session(session_id="conv", profile_id="default", project_id=None, title="Agent",
                                is_active=True)
        events_db.append_events("conv", [{"id": event_id, "type": "system.note", "payload": {
            "subtype": "agent_post", "data": {"post_id": "p1", "text": "Dana asked about invoice 42",
                                              "run_session_id": run}}}])
        database.create_session(session_id=run, profile_id="default", project_id=None, title="run",
                                hidden=True, work_session={"watch_id": "w1", "event_id": run_event})
        events_db.append_events(run, [{"type": "message.user", "payload": {"content": "Dana's thread"}}])
        engine.scan_all()
    converge([a, b])
    with b.active():
        assert _note("conv", event_id)["text"] == "Dana asked about invoice 42"
        assert database.get_session(run) is not None
        epoch = events_db.get_reader_epoch("conv")
        # A mirror never rewrites what its owner holds.
        assert retention._redact_event({"id": "p1", "session_id": "conv", "event_id": event_id}, FIELDS) is False
        assert _note("conv", event_id)["text"] == "Dana asked about invoice 42"

    with a.active():
        post = {"id": "p1", "session_id": "conv", "event_id": event_id}
        assert retention._redact_event(post, FIELDS) is True
        assert retention._run_sessions("w1", datetime.now(timezone.utc) + timedelta(days=1)) == 1
        engine.scan_all()
        published = len(store.ops_since({}))
        # Run again: nothing to rewrite, and nothing new is published.
        assert retention._redact_event(post, FIELDS) is False
        assert retention._run_sessions("w1", datetime.now(timezone.utc) + timedelta(days=1)) == 0
        engine.scan_all()
        assert len(store.ops_since({})) == published
    converge([a, b])

    with b.active():
        note = _note("conv", event_id)
        assert note["text"] == retention.REMOVED_TEXT and note[events_db.REDACTED_KEY] is True
        assert "invoice" not in json.dumps(note)
        assert events_db.get_reader_epoch("conv") != epoch  # Readers and cached views start again.
        assert database.get_session(run) is None
