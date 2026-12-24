"""Merged replay frames, pinned to a fixture the chat page's tests share.

A replay joins streamed text into one frame that carries the LAST row's seq, so
the same text can reach one reader in pieces and another in one frame. The page
swaps between two readers of one log, and its tests
(``feed-controller-window.test.ts``) need frames cut exactly as the server cuts
them. ``replay-frames.json`` holds one log and its replay from every cursor;
``replay-server.ts`` must reproduce it. Regenerate after an intentional change:
    UPDATE_REPLAY_FRAMES_FIXTURE=1 python -m pytest tests/api/test_events_sse_replay_frames_contract.py
"""

import json
import os
from pathlib import Path

from app.api.events import event_stream
from app.db import session_events as se
from tests.api.sse_helpers import parse_frame
from tests.shared_fixtures import reset_backfill_memo  # noqa: F401  (autouse fixture)

FIXTURE = (Path(__file__).resolve().parents[2] / "frontend" / "src" / "lib" / "stores" / "session"
           / "v2" / "__fixtures__" / "replay-frames.json")
SESSION = "sess-replay-frames"


def _rows():
    def row(event_type, turn, /, **payload):
        return {"type": event_type, "turn_id": turn, "payload": payload}

    def chunk(turn, task, /, **payload):
        return row("subagent.progress", turn, task_id=task, **payload)

    return [
        row("turn.started", "t1"), row("message.user", "t1", content="go"),
        *(row("assistant.thinking_delta", "t1", text=t) for t in ("I ", "should ", "look")),
        *(row("assistant.text_delta", "t1", text=t) for t in ("he", "llo", " there")),
        # Its whole input is in the tool.use, so these pieces are not replayed.
        *(row("tool.input_delta", "t1", tool_use_id="u1", partial_json=t) for t in ('{"a"', ":1}")),
        row("tool.use", "t1", tool_use_id="u1", name="Bash", input={"a": 1}),
        row("tool.result", "t1", tool_use_id="u1", content_preview="out"),
        row("subagent.started", "t1", task_id="a1", description="job"),
        chunk("t1", "a1", kind="chunk", payload={"text": "one "}),
        chunk("t1", "a1", kind="chunk", payload={"text": "two "}),
        chunk("t1", "a1", kind="tool_use", payload={"name": "Read", "id": "c1"}),
        chunk("t1", "a1", kind="chunk", payload={"text": "three "}),
        row("tool.input_delta", "t1", tool_use_id="u3", partial_json="{}"),
        chunk("t1", "a1", kind="chunk", note="four"),
        row("tool.use", "t1", tool_use_id="u3", name="Bash", input={}),
        row("subagent.completed", "t1", task_id="a1", status="completed", result="done"),
        # No tool.use follows: the pieces are the only record and are joined.
        row("tool.input_delta", "t1", tool_use_id="u2", partial_json='{"b"'),
        row("tool.input_delta", "t1", tool_use_id="u2", partial_json=":2", name="Task"),
        row("assistant.text_delta", "t1", text="bye"), row("turn.completed", "t1"),
        row("turn.started", "t2"), row("message.user", "t2", content="go"),
        row("assistant.text_delta", "t2", text="last "), row("assistant.text_delta", "t2", text="words"),
    ]


async def _replay(from_seq):
    frames = []
    stream = event_stream(SESSION, from_seq)
    try:
        async for chunk in stream:
            frame = parse_frame(chunk)
            if frame.get("event") == "caught_up":
                return frames
            # The clock is the database's; the id says whose envelope it is.
            frames.append({k: v for k, v in frame["data"].items() if k != "created_at" and v is not None})
    finally:
        await stream.aclose()


async def test_the_page_tests_replay_like_the_server(mock_db, gw, session_factory):
    session_factory(SESSION)
    rows = [{**row, "id": f"e{i}"} for i, row in enumerate(_rows(), 1)]
    se.append_events(SESSION, rows)
    stored = [
        {**row["payload"], "id": row["id"], "session_id": SESSION, "seq": seq, "turn_id": row["turn_id"], "type": row["type"]}
        for seq, row in enumerate(rows, 1)
    ]
    replays = {}
    for cursor in range(len(rows)):
        # A row sent as stored is just its seq; a joined one is written out.
        replays[str(cursor)] = [
            frame["seq"] if frame == stored[frame["seq"] - 1] else frame for frame in await _replay(cursor)
        ]
    built = {"rows": stored, "replays": replays}
    if os.environ.get("UPDATE_REPLAY_FRAMES_FIXTURE"):
        FIXTURE.write_text(json.dumps(built, indent=1) + "\n", encoding="utf-8")
    assert json.loads(FIXTURE.read_text(encoding="utf-8")) == built
