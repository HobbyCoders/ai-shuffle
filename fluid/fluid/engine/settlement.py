"""Reply settlement: every tool call a reply announced gets exactly one result.

A ToolUse goes out live the moment its block closes; its ToolResult comes from
the dispatch, which a Stop, an engine close, a provider error, a crash out of
the dispatch or a hook can cut short. :class:`ReplySettlement` keeps the books
for one reply — which calls were announced, which got a published result, and
which results the transcript already holds — so the engine can answer what is
still open before the reply's terminal event goes out:

* every announced call with no published result gets an error ToolResult that
  says plainly it did not complete and why (the live and stored event logs);
* the open batch — the stored assistant node whose tool calls have no stored
  results yet — gets its results node: the real result of each call that
  finished, the published or synthetic error for the rest (the transcript).

The request-time repair (``repair_dangling_tool_calls``) stays for transcripts
written before this existed or by a process that died mid-reply.

:class:`ReadLedgerMark` is the read-before-edit half: a dispatch marks the
ledger before the tool runs and revokes whatever the call added if it ends
without a result, so a Read the model never saw authorizes nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fluid.events.model import ErrorEvent, Event, Interrupted, ToolResult, ToolUse
from fluid.messages import Text, ToolResultBlock, ToolUseBlock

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
        # call id -> (output, is_error) of its published result
        self._answered: dict[str, tuple[str, bool]] = {}
        self._batch_node: str | None = None
        self._batch_ids: list[str] = []
        self._kept: list[ToolResultBlock] = []

    def observe(self, event: Event) -> None:
        """Note one event the engine saved and announced."""
        if isinstance(event, ToolUse) and event.tool_use_id:
            self._announced.setdefault(event.tool_use_id, (event.turn_id or "", event.name))
        elif isinstance(event, ToolResult) and event.tool_use_id:
            self._answered.setdefault(event.tool_use_id, (event.output, event.is_error))

    def open_batch(self, node: Any) -> None:
        """``node`` (an assistant node) is stored; its calls await results."""
        ids = [
            block.id for block in node.message.content
            if isinstance(block, ToolUseBlock) and block.id
        ]
        self._batch_node = node.node_id if ids else None
        self._batch_ids = ids
        self._kept = []

    def kept(self) -> list[ToolResultBlock]:
        """The list the dispatch appends each finished call's real result to;
        settlement stores those if the reply ends before the batch's node."""
        return self._kept

    def close_batch(self) -> None:
        """The batch's results node is stored."""
        self._batch_node = None
        self._batch_ids = []
        self._kept = []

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
        """The open batch's node id and the results node it still needs.

        Each call keeps its real result when the dispatch finished it, else
        the result already published for it, else ``text``.
        """
        if self._batch_node is None:
            return None, []
        real = {block.tool_use_id: block for block in self._kept}
        blocks: list[ToolResultBlock] = []
        for call_id in self._batch_ids:
            if call_id in real:
                blocks.append(real[call_id])
                continue
            output, is_error = self._answered.get(call_id, (text, True))
            blocks.append(ToolResultBlock(
                tool_use_id=call_id, content=[Text(output)], is_error=is_error,
            ))
        return self._batch_node, blocks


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
        """Forget every path the call touched in the ledger.

        Conservative on purpose: a path whose windows changed (a Read that
        widened them, an Edit that shifted them) is dropped whole, so the next
        Edit to it needs a fresh Read rather than trusting lines the model
        never saw or that may have moved.
        """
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
