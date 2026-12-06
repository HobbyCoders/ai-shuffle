"""
Regression tests for WebSocket API (app/api/websocket.py)

Each test targets a specific bug from the commit history.

Bug references:
- Commit 53243e4f: Ping protocol mismatch (event_type vs type key)
- Commit 53243e4f: Stale streaming session entries on connect
- Commit 519be578: tool_result name='unknown' (tool_id→name tracking)
- Commit fe95e38f: Persistent "Not connected" error
"""

import asyncio
from unittest.mock import MagicMock, patch
from fastapi.websockets import WebSocketState


# =============================================================================
# Bug: Ping protocol mismatch (commit 53243e4f)
#
# Server ping_loop sent pings with `event_type` key but client handler only
# processed `type` key. Pings were silently swallowed by the frontend.
# Fix: Changed server ping key to `type`.
# =============================================================================

class TestPingProtocol:


    async def test_ping_uses_type_key_not_event_type(self):
        """REGRESSION: Ping messages must use 'type' key, not 'event_type'.

        The client-side handler only processes messages with msg.type === 'ping'.
        If we use 'event_type', the client silently ignores the ping and the
        connection health check fails, leading to false disconnects.
        """
        from app.api.websocket import ping_loop

        sent_messages = []
        mock_ws = MagicMock()
        mock_ws.client_state = WebSocketState.CONNECTED

        async def capture_send(data):
            sent_messages.append(data)
            return True

        # The ping interval is 30s. Patch the loop's sleep so it cycles a couple
        # of times instantly and then unwinds via CancelledError (which ping_loop
        # catches), instead of waiting real wall-clock seconds.
        calls = {"n": 0}

        async def fake_sleep(_seconds):
            calls["n"] += 1
            if calls["n"] >= 3:
                raise asyncio.CancelledError

        with patch("app.api.ws_utils.asyncio.sleep", fake_sleep):
            await ping_loop(mock_ws, send_fn=capture_send)

        assert len(sent_messages) >= 1, "No ping messages sent"
        ping_msg = sent_messages[0]
        # CRITICAL: Must use 'type', not 'event_type'
        assert "type" in ping_msg, f"Ping missing 'type' key: {ping_msg}"
        assert ping_msg["type"] == "ping", f"Ping type wrong: {ping_msg['type']}"
        assert "event_type" not in ping_msg, f"Ping must NOT have 'event_type' key (old bug): {ping_msg}"

    async def test_ping_stops_when_send_fails(self):
        """Ping loop should exit when send_fn returns False (connection dead)."""
        from app.api.websocket import ping_loop

        call_count = 0

        async def failing_send(data):
            nonlocal call_count
            call_count += 1
            return False  # Simulate dead connection

        mock_ws = MagicMock()
        mock_ws.client_state = WebSocketState.CONNECTED

        # Patch the loop's 30s interval so the first ping goes out at once
        # instead of holding the suite for real wall-clock seconds.
        async def no_sleep(_seconds):
            return None

        with patch("app.api.ws_utils.asyncio.sleep", no_sleep):
            await asyncio.wait_for(
                ping_loop(mock_ws, send_fn=failing_send), timeout=2
            )
        # The loop exits after the first failed send
        assert call_count == 1


# =============================================================================
# Bug: Streaming sessions snapshot on connect (commit 53243e4f)
#
# Previously, the streaming sessions snapshot was only sent when there WERE
# streaming sessions. This meant stale entries from a missed `done` event
# would persist indefinitely on the client.
# Fix: Always send the snapshot, even if empty.
# =============================================================================


# =============================================================================
# Bug: send_json TOCTOU race (commit 53243e4f/fe95e38f)
#
# A close frame could arrive between the connection state check and the
# send call, causing an exception. Fix: Lock makes check+send atomic.
# =============================================================================


# =============================================================================
# Bug: MCP content block extraction (commit e53a8094)
#
# MCP tools return content as a list of blocks:
# [{"type": "text", "text": "{...}"}, {"type": "image", ...}]
# truncate_large_payload used str() on this list, producing Python repr
# instead of the actual text content.
# =============================================================================

class TestMCPContentExtraction:

    def test_truncate_extracts_text_from_mcp_content_blocks(self):
        """MCP content block lists must have text extracted, not Python repr'd."""
        from app.core.query_engine import truncate_large_payload

        # Simulated MCP browser tool result
        mcp_content = [
            {"type": "text", "text": '{"url": "https://example.com", "title": "Test"}'},
            {"type": "image", "data": "iVBORbase64data..."},
        ]

        result = truncate_large_payload(mcp_content)

        # Must contain the actual JSON text, not Python list repr
        assert '{"url":' in result or '"url"' in result
        assert "[{" not in result or "{'type'" not in result  # Not Python repr
        assert "example.com" in result


    def test_extract_mcp_image(self):
        """extract_mcp_image returns a data URI for the first image block.

        Mime defaults to image/png when the block omits mimeType.
        """
        from app.core.query_engine import extract_mcp_image

        content = [
            {"type": "text", "text": "some text"},
            {"type": "image", "data": "base64imagedata"},
        ]
        result = extract_mcp_image(content)
        assert result == "data:image/png;base64,base64imagedata"


    def test_extract_mcp_image_pydantic_object_block(self):
        """SDK ImageContent objects (not dicts) are also extracted."""
        from app.core.query_engine import extract_mcp_image
        from mcp.types import ImageContent

        block = ImageContent(type="image", data="objdata", mimeType="image/png")
        assert extract_mcp_image([block]) == "data:image/png;base64,objdata"

    def test_extract_mcp_image_api_source_format(self):
        """Anthropic API format (data nested under ``source``) is extracted.

        This is the shape the Agent SDK actually delivers at runtime and writes
        to the JSONL transcript for Claude-in-Chrome / computer-use screenshots:
            {"type": "image",
             "source": {"type": "base64", "media_type": "image/jpeg",
                        "data": "<base64>"}}
        Regression guard for #419, where the extractor only read a flat top-level
        ``data`` key and silently returned None for every real screenshot.
        """
        from app.core.query_engine import extract_mcp_image

        content = [
            {"type": "text", "text": "Successfully captured screenshot"},
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": "image/jpeg",
                    "data": "realb64data",
                },
            },
        ]
        assert extract_mcp_image(content) == "data:image/jpeg;base64,realb64data"


    def test_extract_mcp_image_empty_data_is_ignored(self):
        """An image block without data must not produce a bare 'data:...,' URI."""
        from app.core.query_engine import extract_mcp_image

        assert extract_mcp_image([{"type": "image", "data": ""}]) is None
        assert extract_mcp_image([{"type": "image"}]) is None


# =============================================================================
# Bug: tool_result name='unknown' (commit 519be578)
#
# UserMessage ToolResultBlock doesn't have a 'name' attribute in the SDK.
# Tool results were yielded with name="unknown". Fix: track tool_use_id→name
# mapping from preceding ToolUseBlock events.
# =============================================================================
