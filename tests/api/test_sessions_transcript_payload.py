"""Transcript payload shaping: pagination, tool-input caps, screenshot URLs.

Covers finding B1 (backend performance review 2026-08): session open returned
the entire transcript, with untruncated ``toolInput`` (a Write call carries the
whole file) and inline base64 screenshot data URIs.
"""

import base64
import hashlib
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import sessions_helpers
from app.api.sessions import router
from app.api.auth import require_auth


# =============================================================================
# Unit: keyset pagination
# =============================================================================

def _msgs(n):
    return [{"id": i, "role": "user", "content": f"m{i}"} for i in range(n)]


class TestPaginateMessages:

    def test_newest_window_first(self):
        page, meta = sessions_helpers.paginate_messages(_msgs(10), limit=3)
        assert [m["content"] for m in page] == ["m7", "m8", "m9"]
        assert meta["first_seq"] == 7
        assert meta["last_seq"] == 9
        assert meta["has_more"] is True
        assert meta["next_before_seq"] == 7

    def test_cursor_walks_backwards_without_gaps_or_repeats(self):
        messages = _msgs(10)
        seen = []
        cursor = None
        for _ in range(4):
            page, meta = sessions_helpers.paginate_messages(
                messages, limit=3, before_seq=cursor
            )
            seen = [m["content"] for m in page] + seen
            cursor = meta["next_before_seq"]
            if not meta["has_more"]:
                break
        assert seen == [f"m{i}" for i in range(10)]
        assert cursor is None


# =============================================================================
# Unit: tool-input capping
# =============================================================================

class TestToolInputCap:
    def test_long_string_field_is_truncated_with_a_marker(self):
        big = "x" * 50_000
        capped, truncated = sessions_helpers.cap_tool_input(
            {"file_path": "/a.py", "content": big}
        )
        assert truncated is True
        assert capped["file_path"] == "/a.py"  # short fields untouched
        assert len(capped["content"]) < 3000
        assert capped["content"].startswith("x" * 100)
        assert "truncated" in capped["content"]


    def test_nested_edits_are_capped(self):
        original = {"edits": [{"old_string": "y" * 9000, "new_string": "ok"}]}
        capped, truncated = sessions_helpers.cap_tool_input(original)
        assert truncated is True
        assert len(capped["edits"][0]["old_string"]) < 3000
        assert capped["edits"][0]["new_string"] == "ok"
        # The original payload is never mutated.
        assert len(original["edits"][0]["old_string"]) == 9000

    def test_compact_marks_the_message_and_rewrites_both_key_spellings(self):
        payload = {"content": "z" * 20_000}
        message = {
            "role": "assistant",
            "type": "tool_use",
            "toolInput": payload,
            "tool_input": payload,
        }
        sessions_helpers.compact_messages_for_display([message])

        assert message["metadata"]["toolInputTruncated"] is True
        assert message["metadata"]["tool_input_truncated"] is True
        assert message["toolInput"] is message["tool_input"]
        assert len(message["toolInput"]["content"]) < 3000

    def test_compact_is_idempotent(self):
        """A second pass must not stack a second truncation marker."""
        message = {"toolInput": {"content": "z" * 20_000}}
        sessions_helpers.compact_messages_for_display([message])
        once = message["toolInput"]["content"]
        sessions_helpers.compact_messages_for_display([message])
        assert message["toolInput"]["content"] == once


# =============================================================================
# Unit: screenshots served by artifact URL
# =============================================================================

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"fake-screenshot-bytes"
PNG_DIGEST = hashlib.sha256(PNG_BYTES).hexdigest()
PNG_DATA_URI = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode()


class TestScreenshotArtifactUrl:

    def test_unstored_screenshot_keeps_its_inline_data_uri(self):
        """Never drop pixels we cannot serve another way."""
        message = {"type": "tool_use", "toolScreenshot": PNG_DATA_URI}
        with patch("app.core.artifact_store.artifact_path", return_value=None):
            sessions_helpers.compact_messages_for_display([message])
        assert message["toolScreenshot"] == PNG_DATA_URI


# =============================================================================
# Endpoint: GET /sessions/{id} and /live
# =============================================================================

@pytest.fixture
def api_client():
    """Sessions router with auth + the DB stubbed for a transcript read."""
    with patch("app.api.sessions.database") as mock_db, \
            patch("app.api.sessions_helpers.database", mock_db), \
            patch("app.api.sessions_export.database", mock_db), \
            patch("app.api.sessions_fork.database", mock_db), \
            patch("app.api.sessions_worktree.database", mock_db), \
            patch("app.api.common.database", mock_db), \
            patch("app.api.sessions.get_api_user_from_request", return_value=None), \
            patch("app.api.sessions_helpers.get_api_user_from_request", return_value=None), \
            patch("app.api.common.get_api_user_from_request", return_value=None):
        mock_db.get_installs_map.return_value = {}
        mock_db.get_project.return_value = None
        mock_db.get_session_tags.return_value = []
        mock_db.session_has_forks.return_value = False
        mock_db.get_all_session_usage.return_value = []
        mock_db.get_session_context_usage_snapshot.return_value = None

        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[require_auth] = lambda: "test-token"
        with TestClient(app) as client:
            yield client, mock_db


SESSION_ROW = {
    "id": "sess-1",
    "title": "Long session",
    "profile_id": "default",
    "project_id": None,
    "status": "active",
    "is_active": False,
    "sdk_session_id": "sdk-1",
    "created_at": "2026-08-28T10:00:00",
    "updated_at": "2026-08-28T10:00:00",
}


def _store_transcript(count):
    return [
        {"id": f"m{i}", "role": "user" if i % 2 == 0 else "assistant",
         "content": f"body-{i}", "type": "text", "metadata": {}}
        for i in range(count)
    ], {}


class TestGetSessionPagination:
    def _get(self, api_client, query=""):
        client, mock_db = api_client
        mock_db.get_session.return_value = dict(SESSION_ROW)
        with patch("app.core.message_resolver.resolve_working_dir", return_value="/w"), \
                patch("app.core.cost_utils.get_cached_profile_map", return_value={}), \
                patch("app.core.cost_utils.get_cached_user_metadata_map", return_value={}), \
                patch("app.core.cost_utils.attach_cost_metadata"), \
                patch("app.api.sessions.parse_session_history_via_store",
                      return_value=_store_transcript(10)):
            return client.get(f"/api/v1/sessions/sess-1{query}")

    def test_default_returns_the_whole_transcript(self, api_client):
        """Backward compatible: existing clients see exactly what they saw."""
        response = self._get(api_client)
        assert response.status_code == 200
        assert len(response.json()["messages"]) == 10
        assert response.headers["X-Message-Total"] == "10"
        assert response.headers["X-Message-Has-More"] == "false"
        assert "X-Message-Next-Before-Seq" not in response.headers

    def test_limit_returns_the_newest_window_with_a_cursor(self, api_client):
        response = self._get(api_client, "?message_limit=4")
        assert response.status_code == 200
        contents = [m["content"] for m in response.json()["messages"]]
        assert contents == ["body-6", "body-7", "body-8", "body-9"]
        assert response.headers["X-Message-Total"] == "10"
        assert response.headers["X-Message-Returned"] == "4"
        assert response.headers["X-Message-Has-More"] == "true"
        assert response.headers["X-Message-Next-Before-Seq"] == "6"


    def test_tool_input_and_screenshot_are_capped_on_the_detail_wire(self, api_client):
        """A Write call's whole-file input never reaches the client verbatim."""
        client, mock_db = api_client
        mock_db.get_session.return_value = dict(SESSION_ROW)
        transcript = [{
            "id": "m0", "role": "assistant", "type": "tool_use",
            "content": "", "toolName": "Write",
            "toolInput": {"file_path": "/big.py", "content": "print(1)\n" * 20_000},
            "toolScreenshot": PNG_DATA_URI,
            "metadata": {},
        }]
        with patch("app.core.message_resolver.resolve_working_dir", return_value="/w"), \
                patch("app.core.cost_utils.get_cached_profile_map", return_value={}), \
                patch("app.core.cost_utils.get_cached_user_metadata_map", return_value={}), \
                patch("app.core.cost_utils.attach_cost_metadata"), \
                patch("app.core.artifact_store.artifact_path",
                      side_effect=lambda h: Path("/tmp") / h if h == PNG_DIGEST else None), \
                patch("app.api.sessions.parse_session_history_via_store",
                      return_value=(transcript, {})):
            response = client.get("/api/v1/sessions/sess-1")

        assert response.status_code == 200
        message = response.json()["messages"][0]
        assert len(message["toolInput"]["content"]) < 3000
        assert message["toolInput"]["file_path"] == "/big.py"
        assert message["tool_input"] == message["toolInput"]  # both spellings capped
        assert message["metadata"]["toolInputTruncated"] is True
        assert message["toolScreenshot"] == f"/api/v1/artifacts/{PNG_DIGEST}"
        # The parser's cached transcript is never mutated by the response shaping.
        assert len(transcript[0]["toolInput"]["content"]) == len("print(1)\n") * 20_000
        assert transcript[0]["toolScreenshot"] == PNG_DATA_URI


@pytest.mark.parametrize("delta", [False, True])
@pytest.mark.parametrize("suffix", ["", "/live?include_messages=true"])
def test_populated_fluid_transcript_reconciles_event_positions(suffix, delta):
    from app.db import database, session_events
    from tests.core.test_fluid_transcript import _insert, _user, _assistant

    sid, sdk_id = "local-revision", "ses_local_revision"
    database.create_session(sid, "default")
    database.update_session(sid, sdk_session_id=sdk_id)
    _insert(sdk_id, [
        ("local-prompt", None, _user("Prompt")),
        ("local-question", "local-prompt", _assistant("Which one?")),
        ("local-answer", "local-question", _user("First")),
    ])
    question = ([
        {"type": "assistant.text_delta", "payload": {"text": "Which "}},
        {"type": "assistant.text_delta", "payload": {"text": "one?"}},
    ] if delta else [{"type": "message.assistant", "payload": {"content": "Which one?"}}])
    session_events.append_events(sid, [
        {"type": "message.user", "payload": {"content": "Prompt"}},
        *question,
        {"type": "message.user", "payload": {"content": "First"}},
    ])
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_auth] = lambda: "test-token"
    with TestClient(app) as client:
        response = client.get(f"/api/v1/sessions/{sid}{suffix}")
    assert response.status_code == 200, response.text
    payload = response.json()
    messages = payload["messages"]
    assert [m["content"] for m in messages] == ["Prompt", "Which one?", "First"]
    # Local node identity/metadata survives: this is not the fallback projection.
    assert "local-question" in messages[1]["id"]
    assert messages[1]["metadata"]
    assert [m["seq"] for m in messages] == ([1, 3, 4] if delta else [1, 2, 3])
    meta = payload["session_meta"] if suffix else payload
    assert messages[1]["seq"] < meta["last_user_message_seq"]
    assert all(m["epoch"] == meta["last_user_message_epoch"] for m in messages)


def test_delayed_pre_clear_snapshots_cannot_answer_a_new_epoch_question():
    from app.db import database, session_events, sessions

    sid = "snapshot-epoch-reset"
    database.create_session(sid, "default")
    user_event = {"type": "message.user", "payload": {"content": "Prompt"}}
    session_events.append_events(sid, [user_event] * 20)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_auth] = lambda: "test-token"
    with TestClient(app) as client:
        def snapshots():
            return [
                next(row for row in client.get("/api/v1/sessions").json() if row["id"] == sid),
                client.get(f"/api/v1/sessions/{sid}").json(),
                client.get(f"/api/v1/sessions/{sid}/live?include_messages=false").json()["session_meta"],
                client.get(f"/api/v1/sessions/{sid}/state").json(),
            ]

        delayed = snapshots()
        sessions.clear_session_conversation(sid)
        session_events.append_events(sid, [user_event, {
            "type": "message.assistant", "payload": {"content": "New unanswered question?"},
        }])
        question = client.get(f"/api/v1/sessions/{sid}/live").json()["messages"][-1]
        assert question["seq"] == 2
        for old in delayed:
            assert old["last_user_message_seq"] == 20
            assert old["last_user_message_epoch"] != question["epoch"]
        session_events.append_events(sid, [user_event])
        for answer in snapshots():
            assert answer["last_user_message_epoch"] == question["epoch"]
            assert answer["last_user_message_seq"] == 3


def test_reconciliation_is_occurrence_ordered_and_fails_closed_on_ambiguity():
    from app.db import database, session_events

    sid = "repeated-question"
    database.create_session(sid, "default")
    session_events.append_events(sid, [
        {"type": "message.assistant", "payload": {"content": "Again?"}},
        {"type": "message.user", "payload": {"content": "Yes"}},
        {"type": "message.assistant", "payload": {"content": "Again?"}},
    ])
    messages = [{"id": f"local-{i}", "role": role, "content": content}
                for i, (role, content) in enumerate([
                    ("assistant", "Again?"), ("user", "Yes"), ("assistant", "Again?"),
                ])]
    sessions_helpers.attach_event_positions(messages, sid)
    assert [m["seq"] for m in messages] == [1, 2, 3]
    ambiguous = [{"id": "local", "role": "assistant", "content": "Again?"}]
    sessions_helpers.attach_event_positions(ambiguous, sid)
    assert ambiguous[0]["seq"] is None and ambiguous[0]["epoch"] is None


def test_projected_delta_sequence_and_stream_frame_match():
    from app.api.events import _wire
    from app.db import database, session_events

    sid = "delta-sequence"
    database.create_session(sid, "default")
    session_events.append_events(sid, [
        {"type": "message.user", "payload": {"content": "Hello"}},
        {"type": "assistant.text_delta", "payload": {"text": "Which "}},
        {"type": "assistant.text_delta", "payload": {"text": "one?"}},
    ])
    messages, present = sessions_helpers.load_event_messages(sid)
    assert present
    assert [(m["content"], m["seq"]) for m in messages] == [("Hello", 1), ("Which one?", 3)]
    events = session_events.get_events(sid, 0)
    assert [_wire(event)["seq"] for event in events] == [1, 2, 3]
    assert database.get_session(sid)["last_user_message_seq"] < messages[-1]["seq"]


@pytest.mark.parametrize("builder", [sessions_helpers.build_detail_messages, sessions_helpers.build_live_messages])
def test_message_shaping_preserves_sequence_and_legacy_null(builder):
    from app.db import database

    database.create_session("shaping-seq", "default")
    messages = builder("shaping-seq", [
        {"id": "event", "role": "assistant", "content": "Question?", "seq": 7},
        {"id": "legacy", "role": "user", "content": "Old"},
    ])
    assert [m["seq"] for m in messages] == [7, None]


class TestLiveEndpointPayload:

    def _live(self, api_client, query="", session_fields=None):
        client, mock_db = api_client
        mock_db.get_session.return_value = {**SESSION_ROW, **(session_fields or {})}
        transcript, _ = _store_transcript(6)
        transcript[1]["toolInput"] = {"content": "w" * 30_000}
        with patch("app.core.message_resolver.resolve_working_dir", return_value="/w"), \
                patch("app.core.cost_utils.get_cached_profile_map", return_value={}), \
                patch("app.core.cost_utils.get_cached_user_metadata_map", return_value={}), \
                patch("app.core.cost_utils.attach_cost_metadata"), \
                patch("app.api.sessions.parse_session_history_via_store",
                      return_value=(transcript, {})):
            return client.get(f"/api/v1/sessions/sess-1/live{query}")


    def test_window_and_cursor(self, api_client):
        body = self._live(api_client, "?message_limit=2").json()
        assert [m["content"] for m in body["messages"]] == ["body-4", "body-5"]
        assert body["message_pagination"]["next_before_seq"] == 4
        assert body["message_pagination"]["has_more"] is True


    @pytest.mark.parametrize("project_id,project_v2_id", [
        ("ai-shuffle", "pv2-local"),
        (None, "pv2-remote"),
        (None, None),
    ])
    def test_metadata_only_snapshot_restores_project_identity(self, api_client, project_id, project_v2_id):
        response = self._live(api_client, "?include_messages=false", {
            "project_id": project_id,
            "project_v2_id": project_v2_id,
        })
        assert response.status_code == 200
        meta = response.json()["session_meta"]
        assert meta["project_id"] == project_id
        assert meta["project_v2_id"] == project_v2_id


    @pytest.mark.parametrize("query", ["", "?include_messages=false"])
    def test_snapshot_carries_the_worker_composer_binding(self, api_client, query):
        # #418: a hidden Task worker has no sidebar row, so /live is the only
        # place its composer can learn the agent, access and Fast it runs on.
        meta = self._live(api_client, query, {
            "profile_id": "investigator",
            "permission_mode": "bypassPermissions",
            "fast": True,
            "hidden": True,
            "is_worker": True,
        }).json()["session_meta"]
        assert meta["profile_id"] == "investigator"
        assert meta["permission_mode"] == "bypassPermissions"
        assert meta["fast"] is True
        assert meta["is_worker"] is True


    def test_binding_stays_behind_the_transcript_gate(self, api_client):
        from fastapi import HTTPException

        async def denied(_request, _session):
            raise HTTPException(status_code=403, detail="no")

        with patch("app.api.sessions_helpers.check_transcript_access", side_effect=denied):
            response = self._live(api_client, "?include_messages=false", {
                "permission_mode": "bypassPermissions", "fast": True,
            })
        assert response.status_code == 403
        assert "session_meta" not in response.json()

    def test_owner_fields_are_opt_in(self, api_client):
        def annotate(rows):
            for row in rows:
                row["is_remote"] = True
                row["device_name"] = "DesktopWorker"
        with patch("app.api.sessions._annotate_cluster_fields", side_effect=annotate) as annotated:
            plain = self._live(api_client, "?include_messages=false").json()["session_meta"]
            assert annotated.call_count == 0
            assert "is_remote" not in plain and "device_name" not in plain
            meta = self._live(api_client, "?include_messages=false&owner_fields=true").json()["session_meta"]
        assert annotated.call_count == 1
        assert meta["is_remote"] is True
        assert meta["device_name"] == "DesktopWorker"
        assert meta["is_worker"] is False
