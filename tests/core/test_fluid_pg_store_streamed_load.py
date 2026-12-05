"""Cold hydration bounds libpq's raw copy, preserving the complete node tree."""

import pytest

from app.core.provider import fluid_pg_store as module
from fluid.messages import Message, Text
from fluid.store.base import SessionNode


@pytest.mark.asyncio
async def test_streamed_cold_tree_preserves_branches_pins_and_evicted_reads(mock_db):
    writer = module.PgFluidStore()
    await writer.create_session("stream-tree")
    nodes = [SessionNode(node_id=key, parent_id=parent,
                        message=Message(role="user", content=[Text(text=text)]))
             for key, parent, text in [("root", None, "task\nkeep café"),
                                       ("old", "root", "old text"),
                                       ("fork", "root", "other branch"),
                                       ("end", "old", "checkpoint"),
                                       ("tail", "end", "tail")]]
    nodes[0].message.pin_context("keep café")
    for node in nodes:
        await writer.append("stream-tree", node)
    cold = module.PgFluidStore()
    assert [n.node_id for n in await cold.load_path("stream-tree")] == ["root", "old", "end", "tail"]
    assert [n.node_id for n in await cold.load_path("stream-tree", "fork")] == ["root", "fork"]
    for node in nodes:
        assert (await cold.get_node("stream-tree", node.node_id)).message.to_dict() == node.message.to_dict()
    await cold.evict_prefix("stream-tree", "end", {"root"})
    assert [n.node_id for n in await cold.load_path("stream-tree", "fork")] == ["root", "fork"]
    assert (await cold.get_node("stream-tree", "root")).message.pinned_text() == "keep café"


@pytest.mark.asyncio
async def test_decode_failure_never_publishes_a_partial_tree_and_can_retry(mock_db, monkeypatch):
    writer = module.PgFluidStore()
    await writer.create_session("retry-stream")
    for key in ("a", "b"):
        await writer.append("retry-stream", SessionNode(node_id=key, parent_id=None,
            message=Message(role="user", content=[Text(text=key)])))
    cold = module.PgFluidStore()
    original = module.Message.from_dict
    def broken(raw):
        if raw["content"][0]["text"] == "b":
            raise ValueError("bad node")
        return original(raw)
    monkeypatch.setattr(module.Message, "from_dict", broken)
    with pytest.raises(ValueError, match="bad node"):
        await cold.get_session("retry-stream")
    assert "retry-stream" not in cold._loaded
    assert not cold._nodes
    monkeypatch.setattr(module.Message, "from_dict", original)
    assert await cold.get_session("retry-stream")
    assert set(cold._nodes["retry-stream"]) == {"a", "b"}
