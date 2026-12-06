"""
Unit tests for JSONL Rewind Service.

Tests cover:
- Checkpoint and RewindResult dataclasses
- JSONL file path resolution
- JSONL entry parsing (including malformed JSON)
- Message text extraction
- Checkpoint extraction from session history
- Truncation operations (with/without response retention)
- Last message UUID retrieval
- JSONL backup creation
- Edge cases: empty files, missing files, malformed JSON
"""

import json
import tempfile
import os
from pathlib import Path
from unittest.mock import patch

from app.core.jsonl_rewind import JSONLRewindService


# =============================================================================
# Checkpoint Dataclass Tests
# =============================================================================


# =============================================================================
# RewindResult Dataclass Tests
# =============================================================================


# =============================================================================
# JSONLRewindService Tests
# =============================================================================

class TestJSONLRewindServiceGetJsonlPath:
    """Test JSONL path resolution."""

    def test_get_jsonl_path_found_in_expected_location(self):
        """Should find JSONL in expected project directory."""
        with tempfile.TemporaryDirectory() as tmpdir:
            projects_dir = Path(tmpdir) / "projects"
            project_dir = projects_dir / "-workspace"
            project_dir.mkdir(parents=True)

            session_id = "test-session-123"
            jsonl_file = project_dir / f"{session_id}.jsonl"
            jsonl_file.write_text('{"test": true}')

            service = JSONLRewindService()

            with patch.object(service, 'claude_projects_dir', projects_dir):
                result = service._get_jsonl_path(session_id, "/workspace")

                assert result is not None
                assert result == jsonl_file


    def test_get_jsonl_path_search_fallback(self):
        """Should search all project directories as fallback."""
        with tempfile.TemporaryDirectory() as tmpdir:
            projects_dir = Path(tmpdir) / "projects"

            # Create JSONL in different project directory
            other_project = projects_dir / "-other-project"
            other_project.mkdir(parents=True)

            session_id = "wandering-session"
            jsonl_file = other_project / f"{session_id}.jsonl"
            jsonl_file.write_text('{"test": true}')

            service = JSONLRewindService()

            with patch.object(service, 'claude_projects_dir', projects_dir):
                result = service._get_jsonl_path(session_id, "/workspace")

                assert result is not None
                assert result == jsonl_file

    def test_get_jsonl_path_projects_dir_not_exists(self):
        """Should return None if projects directory doesn't exist."""
        service = JSONLRewindService()

        with patch.object(service, 'claude_projects_dir', Path("/nonexistent/path")):
            result = service._get_jsonl_path("any-session", "/workspace")

            assert result is None


class TestJSONLRewindServiceParseEntries:
    """Test JSONL entry parsing."""

    def test_parse_valid_entries(self):
        """Should parse valid JSONL entries."""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
            f.write('{"uuid": "1", "type": "user", "message": {"role": "user", "content": "Hello"}}\n')
            f.write('{"uuid": "2", "type": "assistant", "message": {"role": "assistant", "content": "Hi"}}\n')
            f.flush()

            service = JSONLRewindService()
            entries = service._parse_jsonl_entries(Path(f.name))

            assert len(entries) == 2
            assert entries[0]["uuid"] == "1"
            assert entries[1]["uuid"] == "2"
            assert entries[0]["_line_num"] == 1
            assert entries[1]["_line_num"] == 2
            assert "_raw_line" in entries[0]

        os.unlink(f.name)


    def test_parse_malformed_json_preserves_raw(self):
        """Should preserve malformed JSON lines with error marker."""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
            f.write('{"uuid": "1"}\n')
            f.write('not valid json\n')
            f.write('{"uuid": "2"}\n')
            f.flush()

            service = JSONLRewindService()
            entries = service._parse_jsonl_entries(Path(f.name))

            assert len(entries) == 3
            assert entries[0]["uuid"] == "1"
            assert "_parse_error" in entries[1]
            assert entries[1]["_raw_line"] == "not valid json"
            assert entries[2]["uuid"] == "2"

        os.unlink(f.name)

    def test_parse_nonexistent_file(self):
        """Should handle nonexistent file gracefully."""
        service = JSONLRewindService()
        entries = service._parse_jsonl_entries(Path("/nonexistent/file.jsonl"))

        assert entries == []


class TestJSONLRewindServiceExtractMessageText:
    """Test message text extraction."""


    def test_extract_from_mixed_blocks(self):
        """Should extract only text from mixed content blocks."""
        service = JSONLRewindService()
        entry = {
            "message": {
                "content": [
                    {"type": "text", "text": "Start"},
                    {"type": "image", "source": "..."},
                    {"type": "text", "text": "End"}
                ]
            }
        }

        result = service._extract_message_text(entry)

        assert result == "Start End"


    def test_user_enrichment_is_removed_only_from_complete_trailing_reminders(self):
        service = JSONLRewindService()
        for tag in ("system•reminder", "system-reminder"):
            note = f"<{tag}>\nInjected facts\n</{tag}>"
            for content in (
                "Inspect @/uploads/map.webp\n\n" + note + "\n\n" + note,
                [{"type": "text", "text": "Inspect @/uploads/map.webp\n\n" + note},
                 {"type": "image", "source": {}}, {"type": "text", "text": note}],
            ):
                entry = {"message": {"role": "user", "content": content}}
                assert service._extract_message_text(entry) == "Inspect @/uploads/map.webp"

            # Do not eat genuine text between or after reminder blocks, or
            # treat malformed/incomplete wrappers as host enrichment.
            for text in (f"prompt {note} literal text", f"prompt <{tag}>unfinished"):
                assert service._extract_message_text(
                    {"message": {"role": "user", "content": text}}
                ) == text
            text = f"prompt {note} literal text"
            assert service._extract_message_text(
                {"message": {"role": "user", "content": text + " " + note}}
            ) == text
            text = "assistant quotes " + note
            assert service._extract_message_text(
                {"message": {"role": "assistant", "content": text}}
            ) == text


class TestJSONLRewindServiceGetCheckpoints:
    """Test checkpoint extraction from JSONL."""


    def test_get_checkpoints_basic(self):
        """Should extract both user and assistant message checkpoints."""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
            # User message (should be checkpoint)
            f.write(json.dumps({
                "uuid": "user-1",
                "type": "user",
                "message": {"role": "user", "content": "First message"}
            }) + '\n')
            # Assistant message (now also a checkpoint)
            f.write(json.dumps({
                "uuid": "asst-1",
                "type": "assistant",
                "message": {"role": "assistant", "content": "Response"}
            }) + '\n')
            # Another user message
            f.write(json.dumps({
                "uuid": "user-2",
                "type": "user",
                "message": {"role": "user", "content": "Second message"}
            }) + '\n')
            f.flush()

            service = JSONLRewindService()

            with patch.object(service, '_get_jsonl_path', return_value=Path(f.name)):
                checkpoints = service.get_checkpoints("test-session")

                assert len(checkpoints) == 3  # Now includes assistant message
                assert checkpoints[0].uuid == "user-1"
                assert checkpoints[0].index == 0
                assert checkpoints[0].full_message == "First message"
                assert checkpoints[0].role == "user"
                assert checkpoints[1].uuid == "asst-1"
                assert checkpoints[1].index == 1
                assert checkpoints[1].full_message == "Response"
                assert checkpoints[1].role == "assistant"
                assert checkpoints[2].uuid == "user-2"
                assert checkpoints[2].role == "user"

        os.unlink(f.name)

    def test_get_checkpoints_skips_meta_messages(self):
        """Should skip meta messages (slash commands, system prompts)."""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
            f.write(json.dumps({
                "uuid": "meta-1",
                "type": "user",
                "isMeta": True,
                "message": {"role": "user", "content": "/compact"}
            }) + '\n')
            f.write(json.dumps({
                "uuid": "user-1",
                "type": "user",
                "message": {"role": "user", "content": "Real message"}
            }) + '\n')
            f.flush()

            service = JSONLRewindService()

            with patch.object(service, '_get_jsonl_path', return_value=Path(f.name)):
                checkpoints = service.get_checkpoints("test-session")

                assert len(checkpoints) == 1
                assert checkpoints[0].uuid == "user-1"

        os.unlink(f.name)

    def test_get_checkpoints_skips_sidechain_messages(self):
        """Should skip sidechain messages (alternate branches)."""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
            f.write(json.dumps({
                "uuid": "side-1",
                "type": "user",
                "isSidechain": True,
                "message": {"role": "user", "content": "Sidechain message"}
            }) + '\n')
            f.write(json.dumps({
                "uuid": "user-1",
                "type": "user",
                "message": {"role": "user", "content": "Main message"}
            }) + '\n')
            f.flush()

            service = JSONLRewindService()

            with patch.object(service, '_get_jsonl_path', return_value=Path(f.name)):
                checkpoints = service.get_checkpoints("test-session")

                assert len(checkpoints) == 1
                assert checkpoints[0].uuid == "user-1"

        os.unlink(f.name)

    def test_get_checkpoints_skips_tool_results(self):
        """Should skip user messages that contain tool results."""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
            # Tool result message (should be skipped)
            f.write(json.dumps({
                "uuid": "tool-result-1",
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "tool-123", "content": "Result"}
                    ]
                }
            }) + '\n')
            # Regular user message
            f.write(json.dumps({
                "uuid": "user-1",
                "type": "user",
                "message": {"role": "user", "content": "Normal message"}
            }) + '\n')
            f.flush()

            service = JSONLRewindService()

            with patch.object(service, '_get_jsonl_path', return_value=Path(f.name)):
                checkpoints = service.get_checkpoints("test-session")

                assert len(checkpoints) == 1
                assert checkpoints[0].uuid == "user-1"

        os.unlink(f.name)


class TestJSONLRewindServiceTruncateToCheckpoint:
    """Test JSONL truncation operations."""


    def test_truncate_target_not_found(self):
        """Should return error when target UUID not found."""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
            f.write(json.dumps({"uuid": "other-uuid", "type": "user"}) + '\n')
            f.flush()

            service = JSONLRewindService()

            with patch.object(service, '_get_jsonl_path', return_value=Path(f.name)):
                result = service.truncate_to_checkpoint("session-id", "nonexistent-uuid")

                assert result.success is False
                assert "not found" in result.message.lower()

        os.unlink(f.name)

    def test_truncate_include_response_last_message(self):
        """Should report already at checkpoint when target is last user message."""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
            f.write(json.dumps({
                "uuid": "user-1",
                "type": "user",
                "message": {"role": "user", "content": "Message 1"}
            }) + '\n')
            f.write(json.dumps({
                "uuid": "asst-1",
                "type": "assistant",
                "message": {"role": "assistant", "content": "Response 1"}
            }) + '\n')
            f.flush()

            service = JSONLRewindService()

            with patch.object(service, '_get_jsonl_path', return_value=Path(f.name)):
                result = service.truncate_to_checkpoint(
                    "session-id", "user-1", include_response=True
                )

                assert result.success is True
                assert result.messages_removed == 0
                assert "nothing to rewind" in result.message.lower() or "already at" in result.message.lower()

        os.unlink(f.name)

    def test_truncate_include_response_success(self):
        """Should truncate keeping the assistant response."""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
            f.write(json.dumps({
                "uuid": "user-1",
                "type": "user",
                "message": {"role": "user", "content": "Message 1"}
            }) + '\n')
            f.write(json.dumps({
                "uuid": "asst-1",
                "type": "assistant",
                "message": {"role": "assistant", "content": "Response 1"}
            }) + '\n')
            f.write(json.dumps({
                "uuid": "user-2",
                "type": "user",
                "message": {"role": "user", "content": "Message 2"}
            }) + '\n')
            f.write(json.dumps({
                "uuid": "asst-2",
                "type": "assistant",
                "message": {"role": "assistant", "content": "Response 2"}
            }) + '\n')
            f.flush()

            service = JSONLRewindService()
            jsonl_path = Path(f.name)

            with patch.object(service, '_get_jsonl_path', return_value=jsonl_path):
                result = service.truncate_to_checkpoint(
                    "session-id", "user-1", include_response=True
                )

                assert result.success is True
                assert result.messages_removed == 2  # user-2 and asst-2

                # Verify file contents
                with open(jsonl_path, 'r') as check_file:
                    lines = check_file.readlines()
                    assert len(lines) == 2

        os.unlink(f.name)

    def test_truncate_exclude_response_success(self):
        """Should truncate before the target user message."""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
            f.write(json.dumps({
                "uuid": "user-1",
                "type": "user",
                "message": {"role": "user", "content": "Message 1"}
            }) + '\n')
            f.write(json.dumps({
                "uuid": "asst-1",
                "type": "assistant",
                "message": {"role": "assistant", "content": "Response 1"}
            }) + '\n')
            f.write(json.dumps({
                "uuid": "user-2",
                "type": "user",
                "message": {"role": "user", "content": "Message 2"}
            }) + '\n')
            f.flush()

            service = JSONLRewindService()
            jsonl_path = Path(f.name)

            with patch.object(service, '_get_jsonl_path', return_value=jsonl_path):
                result = service.truncate_to_checkpoint(
                    "session-id", "user-2", include_response=False
                )

                assert result.success is True
                assert result.messages_removed == 1  # Only user-2 removed

                # Verify file contents
                with open(jsonl_path, 'r') as check_file:
                    lines = check_file.readlines()
                    assert len(lines) == 2

        os.unlink(f.name)

    def test_truncate_preserves_raw_line_format(self):
        """Should preserve exact JSON formatting from original file."""
        original_line = '{"uuid":"user-1","type":"user","message":{"role":"user","content":"Test"}}'
        asst_line = '{"uuid":"asst-1","type":"assistant","message":{"role":"assistant","content":"Response"}}'
        user2_line = '{"uuid":"user-2","type":"user","message":{"role":"user","content":"Remove"}}'

        with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
            f.write(original_line + '\n')
            f.write(asst_line + '\n')
            f.write(user2_line + '\n')
            f.flush()

            service = JSONLRewindService()
            jsonl_path = Path(f.name)

            with patch.object(service, '_get_jsonl_path', return_value=jsonl_path):
                # include_response=True keeps user-1 and asst-1, removes user-2
                result = service.truncate_to_checkpoint(
                    "session-id", "user-1", include_response=True
                )

                assert result.success is True
                assert result.messages_removed == 1

                # Read back and verify format preserved
                with open(jsonl_path, 'r') as check_file:
                    lines = check_file.readlines()
                    assert len(lines) == 2
                    # Verify exact line format is preserved
                    assert lines[0].strip() == original_line
                    assert lines[1].strip() == asst_line

        os.unlink(f.name)

    def test_truncate_skips_tool_results_in_search(self):
        """Should skip tool results when finding next user message."""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
            f.write(json.dumps({
                "uuid": "user-1",
                "type": "user",
                "message": {"role": "user", "content": "Message 1"}
            }) + '\n')
            f.write(json.dumps({
                "uuid": "asst-1",
                "type": "assistant",
                "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "tool-1", "name": "Test"}
                ]}
            }) + '\n')
            # Tool result (should be skipped when finding next user message)
            f.write(json.dumps({
                "uuid": "tool-result-1",
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "tool-1", "content": "OK"}]
                }
            }) + '\n')
            f.write(json.dumps({
                "uuid": "user-2",
                "type": "user",
                "message": {"role": "user", "content": "Message 2"}
            }) + '\n')
            f.flush()

            service = JSONLRewindService()
            jsonl_path = Path(f.name)

            with patch.object(service, '_get_jsonl_path', return_value=jsonl_path):
                result = service.truncate_to_checkpoint(
                    "session-id", "user-1", include_response=True
                )

                assert result.success is True
                # Should keep user-1, asst-1, tool-result-1 and remove user-2
                assert result.messages_removed == 1

        os.unlink(f.name)


class TestJSONLRewindServiceEdgeCases:
    """Test edge cases and error handling."""


    def test_unicode_content_handling(self):
        """Should handle unicode content in messages."""
        unicode_message = "Hello! Bonjour! Hola!"

        with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False, encoding='utf-8') as f:
            f.write(json.dumps({
                "uuid": "user-1",
                "type": "user",
                "message": {"role": "user", "content": unicode_message}
            }, ensure_ascii=False) + '\n')
            f.flush()

            service = JSONLRewindService()

            with patch.object(service, '_get_jsonl_path', return_value=Path(f.name)):
                checkpoints = service.get_checkpoints("session-id")

                assert len(checkpoints) == 1
                assert checkpoints[0].full_message == unicode_message

        os.unlink(f.name)

    def test_truncate_write_failure_cleanup(self):
        """Should clean up temp file on write failure."""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
            f.write(json.dumps({
                "uuid": "user-1",
                "type": "user",
                "message": {"role": "user", "content": "Test"}
            }) + '\n')
            f.write(json.dumps({
                "uuid": "user-2",
                "type": "user",
                "message": {"role": "user", "content": "Remove"}
            }) + '\n')
            f.flush()

            service = JSONLRewindService()
            jsonl_path = Path(f.name)

            with patch.object(service, '_get_jsonl_path', return_value=jsonl_path):
                # Make shutil.move fail
                with patch('shutil.move', side_effect=PermissionError("No permission")):
                    result = service.truncate_to_checkpoint(
                        "session-id", "user-1", include_response=False
                    )

                    assert result.success is False
                    assert result.error is not None

        os.unlink(f.name)


    def test_get_checkpoints_skips_non_message_entries(self):
        """Should skip queue-operation and file-history-snapshot entries."""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
            # Queue operation (should be skipped)
            f.write(json.dumps({
                "uuid": "queue-1",
                "type": "queue-operation",
                "operation": "some-op"
            }) + '\n')
            # File history snapshot (should be skipped)
            f.write(json.dumps({
                "uuid": "snapshot-1",
                "type": "file-history-snapshot",
                "files": []
            }) + '\n')
            # Regular user message (should be included)
            f.write(json.dumps({
                "uuid": "user-1",
                "type": "user",
                "message": {"role": "user", "content": "Hello"}
            }) + '\n')
            f.flush()

            service = JSONLRewindService()

            with patch.object(service, '_get_jsonl_path', return_value=Path(f.name)):
                checkpoints = service.get_checkpoints("test-session")

                assert len(checkpoints) == 1
                assert checkpoints[0].uuid == "user-1"

        os.unlink(f.name)

    def test_truncate_exclude_response_drops_stranded_queue_op(self):
        """A queue-operation entry logged for the rewound-away message must go
        with it — cutting at the user entry alone stranded it as a trailing
        leftover (the e2e-observed Bug D residue)."""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
            # User message at index 1 preceded by its queue bookkeeping entry
            f.write(json.dumps({
                "uuid": "system-1",
                "type": "queue-operation"
            }) + '\n')
            f.write(json.dumps({
                "uuid": "user-1",
                "type": "user",
                "message": {"role": "user", "content": "Test"}
            }) + '\n')
            f.flush()

            service = JSONLRewindService()
            jsonl_path = Path(f.name)

            with patch.object(service, '_get_jsonl_path', return_value=jsonl_path):
                # Targeting user-1 at index 1, include_response=False: the cut
                # lands at index 1, then swallows the trailing queue-operation.
                result = service.truncate_to_checkpoint(
                    "session-id", "user-1", include_response=False
                )

                assert result.success is True
                assert result.messages_removed == 2
                assert jsonl_path.read_text() == ""

        os.unlink(f.name)
