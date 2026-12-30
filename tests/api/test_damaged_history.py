"""A chat whose packed events are damaged is an error, never a shorter chat.

Each of these paths has another place to read a transcript from (saved messages,
the event feed, a CLI file) and used to go on there after a failed read.
"""
import io
import json
import zipfile

import pytest

from app.core import history_backfill
from app.db import database, fluid_event_store as store
from app.db.base import get_db
from app.db.event_blocks import DamagedBlockError
from tests.db import fluid_event_cases as cases, session_event_cases
from tests.db.fluid_event_cases import CHAT, SDK

ELSEWHERE = "only in the older saved messages"


@pytest.fixture
def damaged(authenticated_client, monkeypatch):
    cases.small_blocks(monkeypatch)
    with get_db() as conn:
        cases.add_chat(conn.cursor())
        cases.add_nodes(conn.cursor())
    database.add_session_message(CHAT, "user", ELSEWHERE)
    with get_db() as conn:  # Saving a message made the chat busy.
        conn.cursor().execute("UPDATE sessions SET updated_at = %s WHERE id = %s",
                              (cases.LONG_AGO.isoformat(), CHAT))
    cases.write(cases.turn(1, "one"))
    assert cases.pack()["rows"]
    assert authenticated_client.get(f"/api/v1/sessions/{CHAT}/export").status_code == 200
    with get_db() as conn:
        conn.cursor().execute(f"UPDATE {store.BLOCKS} SET data = substr(data, 1, 40)")
    yield authenticated_client
    cases.close_gate()


@pytest.mark.parametrize("path", [
    "export", "export?format=json", "export?format=jsonl", "export?format=markdown&share_safe=true",
    "export?format=jsonl&share_safe=true", "", "/live", "fork"])
def test_the_api_says_the_history_is_damaged(damaged, path):
    url = f"/api/v1/sessions/{CHAT}" + (path if path.startswith("/") else f"/{path}" if path else "")
    answer = damaged.post(url, json={}) if path == "fork" else damaged.get(url)
    assert answer.status_code == 500
    assert f"The stored history of chat {SDK}" in answer.json()["detail"]
    assert "is damaged" in answer.json()["detail"] and ELSEWHERE not in answer.text


@pytest.mark.parametrize("path", ["", "/live"])
def test_a_mirrored_chat_with_damaged_display_events_is_an_error(authenticated_client, monkeypatch, path):
    """It has no log of its own to show instead, and an empty chat would look lost."""
    session_event_cases.small_blocks(monkeypatch)
    session_event_cases.seed()
    chat = session_event_cases.CHAT
    database.add_session_message(chat, "user", ELSEWHERE)
    session_event_cases.age()
    with get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET sdk_session_id = NULL WHERE id = %s", (chat,))
    before = authenticated_client.get(f"/api/v1/sessions/{chat}{path}")
    assert session_event_cases.pack()["blocks"] > 1
    packed = authenticated_client.get(f"/api/v1/sessions/{chat}{path}")
    assert before.status_code == 200 and packed.json()["messages"] == before.json()["messages"] != []
    with get_db() as conn:
        conn.cursor().execute("UPDATE session_event_blocks SET data = substr(data, 1, 40)")
    answer = authenticated_client.get(f"/api/v1/sessions/{chat}{path}")
    assert answer.status_code == 500 and "is damaged" in answer.json()["detail"]


def test_the_chat_still_opens_from_the_event_feed(damaged):
    """What the UI asks for reads no block, so the owner can still open it."""
    answer = damaged.get(f"/api/v1/sessions/{CHAT}/live?include_messages=false&owner_fields=true")
    assert answer.status_code == 200


def test_rewinding_needs_no_event_so_damage_does_not_mislead_it(damaged):
    """Its points come from the message tree, which is never packed."""
    answer = damaged.get(f"/api/v1/commands/rewind/checkpoints/{CHAT}")
    assert answer.status_code == 200 and ELSEWHERE not in answer.text
    assert [point["uuid"] for point in answer.json()["checkpoints"] if point["role"] == "user"] == [
        "node-one", "node-two"]


def test_the_full_export_names_the_chat_and_writes_no_part_of_it(damaged):
    answer = damaged.get("/api/v1/data-export/all")
    with zipfile.ZipFile(io.BytesIO(answer.content)) as archive:
        name = next(n for n in archive.namelist() if n.endswith("manifest.json"))
        [chat] = [c for c in json.loads(archive.read(name))["chats"] if c["id"] == CHAT]
        assert not [n for n in archive.namelist() if n.endswith((".jsonl", ".md"))]
    assert chat["files"] == {} and "is damaged" in chat["problems"][0]


@pytest.mark.asyncio
async def test_a_damaged_chat_is_not_backfilled_from_elsewhere(damaged):
    from app.db import session_events

    history_backfill._reset_memo()
    with pytest.raises(DamagedBlockError):
        history_backfill._load_legacy_history(CHAT)
    await history_backfill.ensure_backfilled(CHAT)
    assert session_events.get_max_seq(CHAT) == 0


def test_a_moved_chat_does_not_drop_its_earlier_turns(damaged):
    from app.api.sessions_helpers import build_detail_messages, prepend_pre_move_history

    with pytest.raises(DamagedBlockError):
        prepend_pre_move_history({"id": CHAT, "sdk_session_id": SDK}, [{"role": "user", "content": "later"}],
                                 build_detail_messages)
