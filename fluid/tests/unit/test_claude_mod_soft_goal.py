"""Compaction's size goal preserves recent work; only a window risk warns."""


from fluid.engine.claude_mod_compaction import compact_messages, project
from fluid.messages import Message, Text, ToolResultBlock, ToolUseBlock
from fluid.store.base import SessionNode, new_id


def test_oversized_recent_stored_result_can_exceed_soft_goal():
    nodes, rows = [], []
    for turn in range(12):
        messages = [Message("user", [Text(f"Request {turn}: retain instructions.")]),
                    Message("assistant", [ToolUseBlock(f"t{turn}", "Read", {"file_path": "sample"})]),
                    Message("user", [ToolResultBlock(f"t{turn}", [Text("recent-result " * 15_000)])]),
                    Message("assistant", [Text(f"Finished {turn}.")])]
        for message in messages:
            node = SessionNode(new_id("node"), nodes[-1].node_id if nodes else None, message)
            nodes.append(node)
            rows.append({**project(message), "handle": new_id("handle")})
    report = {}
    output = compact_messages(rows, nodes, context_window=200_000, report=report)
    assert report["after_tokens"] > report["target_tokens"]
    assert report["met"] is False
    assert any("Request 11: retain instructions." in row["text"] for row in output)
    assert any(row.get("handle") == rows[-2]["handle"] for row in output)
