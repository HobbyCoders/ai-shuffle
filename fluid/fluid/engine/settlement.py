"""Reply settlement: every tool call a reply announced gets exactly one result.

A Stop, engine close, provider error, crash or hook can cut a dispatch short.
:class:`ReplySettlement` tracks which calls were announced, which got a
published result and which results are stored, so before the terminal event
each open call gets an error ToolResult saying it did not complete and why,
and the open batch gets its results node (real results where they exist).
``repair_dangling_tool_calls`` stays for older transcripts.

:class:`ReadLedgerMark` revokes what a call added to the read-before-edit
ledger when it ends without a result: an unseen Read authorizes nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fluid.events.model import ErrorEvent, Event, Interrupted, ToolResult, ToolUse
from fluid.messages import Image, Text, ToolResultBlock, ToolUseBlock

_REASON_LIMIT = 300


def unfinished_text(event: Event | None) -> str:
    """The result text for a call the reply ended before it returned."""
    if isinstance(event, Interrupted):
        why = "the engine shut down" if event.message == "engine closed" else "the turn was stopped"
    elif isinstance(event, ErrorEvent):
        message = " ".join((event.message or "").split())
        if len(message) > _REASON_LIMIT:
            message = message[:_REASON_LIMIT - 1] + "…"
        why = f"the turn ended on an error ({message})" if message else "the turn ended on an error"
    elif event is None:
        why = "the turn ended unexpectedly"
    else:
        why = "the reply ended before it ran"
    return f"Tool did not complete: {why}, so this call returned no result."


class ReplySettlement:
    """The books for one reply's tool calls (see the module docstring)."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        # call id -> (turn id, tool name), in announcement order
        self._announced: dict[str, tuple[str, str]] = {}
        # call id -> its published result
        self._answered: dict[str, ToolResult] = {}
        self._batch_node: str | None = None
        self._batch_ids: list[str] = []
        self._batch_mark: ReadLedgerMark | None = None
        self._kept: list[ToolResultBlock] = []

    def observe(self, event: Event) -> None:
        """Note one event the engine saved and announced."""
        if isinstance(event, ToolUse) and event.tool_use_id:
            self._announced.setdefault(event.tool_use_id, (event.turn_id or "", event.name))
        elif isinstance(event, ToolResult) and event.tool_use_id:
            self._answered.setdefault(event.tool_use_id, event)

    def published_block(self, call_id: str) -> ToolResultBlock | None:
        """The result block for the result already published for ``call_id``
        (its text and images), or None: a call is answered once."""
        event = self._answered.get(call_id)
        if event is None:
            return None
        content: list[Any] = [Text(event.output)]
        content += [Image(media_type=i["media_type"], data=i["data"]) for i in event.images or ()]
        return ToolResultBlock(tool_use_id=call_id, content=content, is_error=event.is_error)

    def open_batch(self, node: Any, ctx: Any) -> None:
        """``node`` (an assistant node) is stored; its calls await results.
        Marks ``ctx``'s read ledger for :meth:`abandon_batch`."""
        ids = [
            block.id for block in node.message.content
            if isinstance(block, ToolUseBlock) and block.id
        ]
        self._batch_node = node.node_id if ids else None
        self._batch_ids = ids
        self._batch_mark = ReadLedgerMark.take(ctx) if ids else None
        self._kept = []

    def kept(self) -> list[ToolResultBlock]:
        """The list the dispatch appends each finished call's real result to;
        settlement stores those if the reply ends before the batch's node."""
        return self._kept

    def close_batch(self) -> None:
        """The batch's results node is stored."""
        self._batch_node = None
        self._batch_ids = []
        self._batch_mark = None
        self._kept = []

    def abandon_batch(self, ctx: Any) -> None:
        """The batch's results node cannot be stored: no read made in the
        batch authorizes an edit, since the model will never see its result."""
        if self._batch_mark is not None:
            self._batch_mark.revoke(ctx)
        self.close_batch()

    def unanswered(self) -> list[tuple[str, str, str]]:
        """``(call id, turn id, name)`` of every announced call with no result."""
        return [
            (call_id, turn_id, name)
            for call_id, (turn_id, name) in self._announced.items()
            if call_id not in self._answered
        ]

    def pending(self) -> bool:
        return bool(self._batch_node) or any(
            call_id not in self._answered for call_id in self._announced
        )

    def closing_blocks(self, text: str) -> tuple[str | None, list[ToolResultBlock]]:
        """The open batch's node id and its results: each call's real result,
        else its published one, else ``text`` as an error."""
        if self._batch_node is None:
            return None, []
        real = {block.tool_use_id: block for block in self._kept}
        return self._batch_node, [
            real.get(call_id) or self.published_block(call_id)
            or ToolResultBlock(tool_use_id=call_id, content=[Text(text)], is_error=True)
            for call_id in self._batch_ids
        ]


@dataclass
class ReadLedgerMark:
    """The read-before-edit ledger as it stood before one tool call ran."""

    files: frozenset[str]
    windows: dict[str, tuple[tuple[int, int | None], ...]]
    seen: dict[Any, Any]

    @classmethod
    def take(cls, ctx: Any) -> ReadLedgerMark:
        return cls(
            files=frozenset(ctx.read_files),
            windows={path: tuple(spans) for path, spans in ctx.read_windows.items()},
            seen=dict(ctx.read_seen),
        )

    def revoke(self, ctx: Any) -> None:
        """Forget every path touched since the mark, whole (conservative: the
        next Edit to it needs a fresh Read)."""
        touched = {path for path in ctx.read_files if path not in self.files}
        touched |= {
            path for path, spans in ctx.read_windows.items()
            if tuple(spans) != self.windows.get(path)
        }
        for path in touched:
            ctx.read_files.discard(path)
            ctx.read_windows.pop(path, None)
        for key, stamp in list(ctx.read_seen.items()):
            if self.seen.get(key) != stamp or (isinstance(key, tuple) and key and key[0] in touched):
                del ctx.read_seen[key]
