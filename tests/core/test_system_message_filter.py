"""Tests for the shared system-message subtype filter used on history reload."""

from app.core.system_message_filter import is_hidden_system_subtype


class TestHiddenSystemSubtypes:
    """Only internal/transient routed-and-returned subtypes are hidden."""

    def test_thinking_tokens_hidden(self):
        # Routed to the live thinking-block counter; never a card live.
        assert is_hidden_system_subtype("thinking_tokens") is True


class TestDbLoaderFiltersHiddenSystemSubtypes:
    """The DB loader's row transform drops hidden system subtypes."""

    def _row(self, subtype):
        return {
            "id": 1,
            "role": "system",
            "content": "{}",
            "metadata": {"subtype": subtype, "system_data": {}},
            "created_at": "2024-01-01T00:00:00Z",
        }

    def test_thinking_tokens_row_dropped(self):
        from app.core.db_message_loader import _transform_row

        assert _transform_row(self._row("thinking_tokens")) is None


    def test_compact_boundary_row_kept(self):
        from app.core.db_message_loader import _transform_row

        msg = _transform_row(self._row("compact_boundary"))
        assert msg is not None
        assert msg["type"] == "system"
        assert msg["subtype"] == "compact_boundary"


class TestDbLoaderTimestampSerializable:
    """Regression: PostgreSQL returns timestamp columns as datetime objects
    (SQLite returned ISO strings). A raw datetime in metadata.timestamp is not
    JSON-serializable and breaks every stdlib json.dumps() consumer of these
    messages — the JSONL parse cache pre-seed/store and the SyncEngine WS
    broadcast — so history loads pay a slow re-parse and modals/sync events
    silently drop. The loader must normalize it to an ISO string."""

    import json
    from datetime import datetime, timezone

    def test_datetime_created_at_normalized_to_string(self):
        from app.core.db_message_loader import _transform_row

        row = {
            "id": 7,
            "role": "user",
            "content": "hi",
            "metadata": {},
            "created_at": self.datetime(2026, 6, 18, 9, 22, 40, tzinfo=self.timezone.utc),
        }
        msg = _transform_row(row)
        ts = msg["metadata"]["timestamp"]
        assert isinstance(ts, str), f"timestamp must be a string, got {type(ts).__name__}"
        # And the whole message must be json.dumps-able (the property that broke).
        self.json.dumps(msg)


class TestThinkingProgressFrame:
    """Live thinking estimates move the working line without entering the log (#1271)."""


    def test_reaches_the_socket_and_is_never_recorded(self):
        from app.core.session_runtime import _is_trimmed_render_frame
        from app.core.turn_recorder import _translate_shared

        frame = {"type": "thinking_progress", "estimated_tokens": 12400}
        assert not _is_trimmed_render_frame(frame["type"])
        assert _translate_shared(frame, "session-1") == []
