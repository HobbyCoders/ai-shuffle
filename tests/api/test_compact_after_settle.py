"""Settle/compact reproduction through HTTP intake, runtime and the real pump.

NativeLoop does the compaction; HTTP admission, membership, lease, pump,
recorder and terminal events remain real. Provider/options/pool and idle-reader
boundaries use the existing engine harness. Old wait rows use the real DB and
question producer rather than seeding settled flags.
"""


from app.db import sessions, turns
from tests.api import test_compact_first

compact_chat = test_compact_first.compact_chat


def test_retry_endpoint_reactivates_settled_chat(compact_chat):
    sessions.update_session("compact-chat", sdk_session_id="ses_existing")
    settled = compact_chat.patch("/api/v1/sessions/compact-chat/active", json={"is_active": False})
    assert settled.status_code == 200, settled.text
    response = compact_chat.post("/api/v1/sessions/compact-chat/resume")
    assert response.status_code == 200, response.text
    assert turns.get_turn(response.json()["turn_id"])["source"] == "resume"
    assert sessions.get_session("compact-chat")["is_active"]
