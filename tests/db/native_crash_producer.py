"""Scripted streaming provider for the native PostgreSQL tests (not collected by pytest)."""

from __future__ import annotations


def scripted_provider(deltas: int):
    """A deterministic native provider: one text block of ``deltas`` chunks."""
    from fluid.providers.base import ProviderCaps, StreamChunk

    class Provider:
        name = "anthropic"
        caps = ProviderCaps()

        async def stream(self, request):
            yield StreamChunk("message_start", {"usage": {"input_tokens": 1}})
            yield StreamChunk("block_start", {"index": 0, "block_type": "text"})
            for i in range(deltas):
                yield StreamChunk("text_delta", {"index": 0, "text": f"w{i} "})
            yield StreamChunk("block_stop", {"index": 0})
            yield StreamChunk(
                "message_stop",
                {"stop_reason": "end_turn", "usage": {"output_tokens": deltas}},
            )

    return Provider()
