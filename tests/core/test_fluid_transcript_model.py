"""API clients see which model answered each Fluid reply (#1643).

A real native turn, a mid-chat model switch and a second turn, saved through
the app's PostgreSQL store; the transcript the session API serves names the
model per assistant entry.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

from fluid.engine.native import NativeLoop
from fluid.events import UserTurn
from fluid.events.ops import SetModel
from fluid.permissions.engine import PermissionEngine
from fluid.providers.base import ProviderCaps, ProviderRequest, StreamChunk
from fluid.tools.registry import ToolRegistry

from app.core.provider.fluid_pg_store import PgFluidStore
from app.core.provider.fluid_transcript import (
    fluid_live_messages, fluid_transcript_entries, new_fluid_session_id,
)


class _OneReply:
    name = "anthropic"
    caps = ProviderCaps()

    async def stream(self, request: ProviderRequest) -> AsyncIterator[StreamChunk]:
        for chunk in (
            StreamChunk("message_start", {"usage": {"input_tokens": 10}}),
            StreamChunk("block_start", {"index": 0, "block_type": "text"}),
            StreamChunk("text_delta", {"index": 0, "text": "ok"}),
            StreamChunk("block_stop", {"index": 0}),
            StreamChunk("usage", {"usage": {"input_tokens": 10, "output_tokens": 1},
                                  "stop_reason": "end_turn"}),
            StreamChunk("message_stop", {}),
        ):
            yield chunk


async def test_each_reply_in_the_served_transcript_names_its_model(mock_db) -> None:
    sid = new_fluid_session_id()
    loop = NativeLoop(provider=_OneReply(), store=PgFluidStore(), model="claude-sonnet-5",
                      registry=ToolRegistry(), permissions=PermissionEngine("never_ask"),
                      session_id=sid)
    try:
        await loop.submit(UserTurn(content="one"))
        await loop.wait_turn()
        await loop.submit(SetModel(model="claude-opus-5"))
        await loop.submit(UserTurn(content="two"))
        await loop.wait_turn()
    finally:
        await loop.aclose()
    assistant = [e["message"] for e in fluid_transcript_entries(sid)
                 if e["type"] == "assistant"]
    assert [m.get("model") for m in assistant] == ["claude-sonnet-5", "claude-opus-5"]
    # The session API's own messages carry it as ``metadata.model``.
    messages, _usage = fluid_live_messages(sid)
    replies = [m for m in messages if m["role"] == "assistant" and m.get("type") == "text"]
    assert [m["metadata"]["model"] for m in replies] == ["claude-sonnet-5", "claude-opus-5"]
