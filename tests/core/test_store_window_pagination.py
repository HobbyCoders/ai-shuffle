"""Store transcript parsing, parse-time screenshot substitution, pagination metadata.

Proved here: the store parse returns the whole transcript, and message
pagination accepts the dict the API builds.

Plus: a screenshot whose bytes are NOT in the artifact store still renders
inline, so nothing can disappear from a transcript.
"""

from __future__ import annotations

import base64
from typing import List, Optional


from app.core import jsonl_parser as jp


# ---------------------------------------------------------------------------
# Transcript fixtures
# ---------------------------------------------------------------------------


def _text_transcript(n_turns: int) -> List[dict]:
    """``n_turns`` plain user/assistant exchanges — 2 entries, 2 messages each."""
    out: List[dict] = []
    for i in range(n_turns):
        out.append({
            "type": "user",
            "uuid": f"u-{i}",
            "timestamp": f"2024-01-01T00:{i:02d}:00Z",
            "message": {"role": "user", "content": f"question {i}"},
        })
        out.append({
            "type": "assistant",
            "uuid": f"a-{i}",
            "timestamp": f"2024-01-01T00:{i:02d}:30Z",
            "message": {
                "role": "assistant",
                "model": "claude-x",
                "content": [{"type": "text", "text": f"answer {i}"}],
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
        })
    return out


def _full_loader(entries):
    def _loader(session_id: str, subpath: Optional[str] = None):
        return list(entries) if subpath is None else []
    return _loader


def _version_loader(entries):
    def _loader(session_id: str):
        return (len(entries), len(entries))
    return _loader


def setup_function(_f):
    jp.invalidate_parse_cache()


def teardown_function(_f):
    jp.invalidate_parse_cache()


# ---------------------------------------------------------------------------
# 1. The default path is unchanged
# ---------------------------------------------------------------------------


def test_default_parse_returns_the_whole_transcript(monkeypatch):
    """The unwindowed parse still yields every message, and caches under the
    bare session-id key."""
    entries = _text_transcript(4)
    messages, usage = jp.parse_session_history_from_store(
        "sess-window", "/workspace", _full_loader(entries),
        store_version_loader=_version_loader(entries),
    )
    assert len(messages) == 8
    assert usage["total_tokens_out"] == 20
    assert "windowed" not in usage
    assert "sess-window" in jp._store_parse_cache.keys()


# ---------------------------------------------------------------------------
# 3. Screenshots resolved at parse time
# ---------------------------------------------------------------------------


PNG = b"\x89PNG\r\n\x1a\n" + b"pretend-pixels" * 8
B64 = base64.b64encode(PNG).decode()


def _screenshot_transcript() -> List[dict]:
    return [
        {
            "type": "assistant",
            "uuid": "s-a",
            "timestamp": "2024-01-03T00:00:00Z",
            "message": {
                "role": "assistant",
                "content": [{
                    "type": "tool_use", "id": "toolu-shot",
                    "name": "chrome_screenshot", "input": {},
                }],
            },
        },
        {
            "type": "user",
            "uuid": "s-r",
            "timestamp": "2024-01-03T00:00:05Z",
            "message": {
                "role": "user",
                "content": [{
                    "type": "tool_result",
                    "tool_use_id": "toolu-shot",
                    "content": [
                        {"type": "text", "text": "captured"},
                        {"type": "image", "source": {
                            "type": "base64", "media_type": "image/png", "data": B64,
                        }},
                    ],
                }],
            },
        },
    ]


def _patch_artifact_store(monkeypatch, present: bool):
    import app.core.artifact_store as store
    monkeypatch.setattr(
        store, "artifact_path",
        lambda h: ("/artifacts/" + h) if present else None,
    )


def test_screenshot_missing_from_the_artifact_store_stays_inline(monkeypatch):
    """The fallback that must never break: no stored bytes -> the data URI, so
    the screenshot still renders."""
    _patch_artifact_store(monkeypatch, present=False)
    entries = _screenshot_transcript()

    messages, _usage = jp._transform_entries(entries, "sess-shot", "/workspace")
    shot = [m for m in messages if m.get("toolScreenshot")][0]["toolScreenshot"]
    assert shot == f"data:image/png;base64,{B64}"


def test_screenshot_already_stored_becomes_an_artifact_url(monkeypatch):
    """The whole point: the multi-megabyte string is never built."""
    import hashlib
    _patch_artifact_store(monkeypatch, present=True)
    entries = _screenshot_transcript()

    messages, _usage = jp._transform_entries(entries, "sess-shot", "/workspace")
    shot = [m for m in messages if m.get("toolScreenshot")][0]["toolScreenshot"]
    assert shot == f"/api/v1/artifacts/{hashlib.sha256(PNG).hexdigest()}"


def test_screenshot_substitution_matches_the_api_layer_rewrite(monkeypatch):
    """Parse-time and API-time substitution must agree exactly — the API rewrite
    still runs on the page and must be a no-op on what the parser produced."""
    from app.api.sessions_helpers import compact_messages_for_display

    import hashlib
    _patch_artifact_store(monkeypatch, present=True)
    messages, _usage = jp._transform_entries(
        _screenshot_transcript(), "sess-shot", "/workspace"
    )
    before = [m.get("toolScreenshot") for m in messages]
    compact_messages_for_display(messages)
    assert [m.get("toolScreenshot") for m in messages] == before
    assert f"/api/v1/artifacts/{hashlib.sha256(PNG).hexdigest()}" in before


def test_screenshot_lookup_failure_never_breaks_the_parse(monkeypatch):
    """An artifact store that raises degrades to the inline data URI."""
    import app.core.artifact_store as store

    def _boom(_h):
        raise RuntimeError("artifact store is on fire")

    monkeypatch.setattr(store, "artifact_path", _boom)
    messages, _usage = jp._transform_entries(
        _screenshot_transcript(), "sess-shot", "/workspace"
    )
    shot = [m for m in messages if m.get("toolScreenshot")][0]["toolScreenshot"]
    assert shot == f"data:image/png;base64,{B64}"


# ---------------------------------------------------------------------------
# 4. message_pagination on the response model
# ---------------------------------------------------------------------------


def _session_row(**over):
    import datetime
    row = {
        "id": "sess-1",
        "created_at": datetime.datetime(2024, 1, 1),
        "updated_at": datetime.datetime(2024, 1, 1),
        "messages": [],
    }
    row.update(over)
    return row


def test_message_pagination_accepts_the_dict_the_api_already_builds():
    """``paginate_messages`` returns a superset of the six fields; the extras
    are ignored rather than rejected, so it can be assigned straight through."""
    from app.api.sessions_helpers import paginate_messages
    from app.core.models import SessionWithMessages

    _page, pagination = paginate_messages([{"id": f"m{i}"} for i in range(50)], 20)
    model = SessionWithMessages.model_validate(
        _session_row(message_pagination=pagination)
    )
    assert model.message_pagination.total == 50
    assert model.message_pagination.returned == 20
    assert model.message_pagination.limit == 20
    assert model.message_pagination.has_more is True
    assert model.message_pagination.first_seq == 30
    assert model.message_pagination.next_before_seq == 30
