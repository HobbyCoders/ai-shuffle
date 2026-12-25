"""Mechanical compaction of Claude Code's handle-bearing message rows.

``DelegatedLoop(claude_mod_compaction=...)`` decides whether a loop mounts it
(on by default); nothing here reads the environment.

One compactor runs over the whole conversation, the way the native leg's
does, so its recency tail is the conversation's newest work, not the tail of
each fragment between opaque rows. Fluid's own earlier output is read back as
what it is: a digest or epoch row names the stored range it stands for, so a
later compaction folds it again (older folds merge into one coarser epoch)
instead of keeping it as an opaque barrier, and the separator rows it adds
are dropped and made anew. Rows that are not in the session's stored history
(Claude Code's attachments and reminders, an earlier Claude Code summary)
stay verbatim while recent; once older than compacted history they collapse
into one bounded note. Every stored message that leaves the view stays
reachable through HistoryExpand / HistorySearch. No transcript is imported,
no stored node is mutated, and no model is called.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any

from fluid.context.compaction import (
    EPOCH_STUB,
    SPAN_DIGEST,
    CompactionConfig,
    Compactor,
    Promotion,
    carries_request,
    is_turn_start,
    runs_between,
)
from fluid.context.peer import PEER_OPEN_PREFIX
from fluid.context.steering import NOTICE_OPEN, STEER_CLOSE, STEER_OPEN
from fluid.context.trim import block_chars
from fluid.messages import Image, Message, Text, ToolResultBlock, ToolUseBlock
from fluid.store.base import SessionNode

COMPACT_PATH = "/claude-mod/compact"
MAX_COMPACT_BODY_BYTES = 8 * 1024 * 1024
MAX_MESSAGES = 20_000

# The separator between two rows of one role that cannot be merged (Claude
# Code needs alternating roles). Never stored; a later compaction drops it.
SPACER_TEXT = "Earlier context continues below."
# The one row standing for Claude Code rows that are not in the session's
# stored history once they are older than compacted history.
NOTE_HEADER = "[Fluid compaction note — "
NOTE_EXCERPT_CHARS = 1_500
_NOTE_LINE_CHARS = 200
# Hex digits of an archived row's content-derived id (see ``archive_ref``).
ARCHIVE_REF_HEX = 24
# The largest portable checkpoint a compaction persists (JSON chars of its
# rows); a bigger one is left out and a re-seed falls back to the history.
CHECKPOINT_MAX_CHARS = 400_000
# Used when the host does not know the model's window.
DEFAULT_CONTEXT_WINDOW = 200_000
# Soft goal, not a hard limit: recent results and instructions stay intact
# even when they exceed it. The selected context window is a separate limit.
# Aim at the deep target of a known window, capped here (a 1M window would
# otherwise keep 150k tokens of conversation).
TARGET_CAP_TOKENS = 50_000
# Guarded passes until the target or a fixed point; each pass runs every rung.
MAX_ROUNDS = 8
# History older than this many targets' worth of content before the recent
# tail folds straight into one epoch (see ``_deep_history_end``).
DEEP_FOLD_FACTOR = 4
# An automatic compaction runs at Claude Code's threshold: one that keeps
# more than this share of the conversation would leave it there, so Claude
# Code's own summary runs instead. A manual one only has to save something.
AUTO_MAX_RETAINED = 0.75
MANUAL_MIN_SAVING = 0.02
# The working request is never digested, so its calls stay as the model made
# them, and the long text inside an old call's input (a script, a file's new
# content, an edit's strings) stayed with them: measured on real chats, about
# a third of what an over-target answer kept. That text is on disk or one
# HistoryExpand away, so in every call older than the newest
# ``KEEP_INPUT_CALLS`` a string longer than ``INPUT_STRING_CHARS`` is cut to
# its first ``INPUT_HEAD_CHARS``. Keys, short values (a path, a description)
# and the calls the model is working from stay as they are. Only the tools
# whose long input is a command or file text, nearly all of that volume: a
# plan, a brief sent to another agent or a question asked is state the model
# still works from, and stays whole.
KEEP_INPUT_CALLS = 6
CUT_INPUT_TOOLS = frozenset({"Bash", "Write", "Edit", "MultiEdit", "NotebookEdit"})
INPUT_STRING_CHARS = 300
INPUT_HEAD_CHARS = 160

# A row Fluid builds for stored content it will not rebuild (a call Claude
# Code holds with blocks Fluid cannot reproduce, a message with nothing it
# can show): it names the nodes, and the next compaction folds them.
STAND_IN_HEADER = "[earlier content not shown here"
_REF = re.compile(r'HistoryExpand\("(node_[0-9a-f]+(?:\.\.node_[0-9a-f]+)?)"')
# How Fluid's own placeholders for a tool result open: a result Claude Code
# shows differently from the stored one, and not like this, carries blocks
# only Claude Code can show (a tool_reference, an image).
_PLACEHOLDER_OPENINGS = ("[old tool result trimmed", "[large tool result", "[image consumed",
                         "[image attachment consumed")
# What a trim can write after a delivered message: when the next one was sent, or
# a long harness notice's receipt, one line (``steer_render``).
_BETWEEN_DELIVERIES = re.compile(r"(?:\[sent/delivered [^\]\n]*\]|\n\[harness[^\n]*\])\Z")
# Tools whose results carry blocks only Claude Code holds.
_OPAQUE_RESULT_TOOLS = frozenset({"ToolSearch"})

_DIGEST_HEADER = re.compile(r"\[compacted turn (\S+?)(?:\.\.(\S+?))? — mechanical digest")
_EPOCH_HEADER = re.compile(r"\[epoch (\S+?)\.\.(\S+?) — \d+ older turns folded")
_NOTE_COUNT = re.compile(re.escape(NOTE_HEADER) + r"(\d+) ")


class CompactionRefused(ValueError):
    """Fluid does not answer these rows. The message is always one written in
    Fluid's own code, with counts and never message content, so it is safe to
    log. A log names any other error by its type alone.
    """


class NothingToCompact(CompactionRefused):
    """Fluid's compaction cannot make this conversation (enough) smaller.

    The bridge answers it as an honest no-op: a manual compaction leaves the
    conversation as it is, an automatic one falls back to Claude Code. The
    message says why in numbers.
    """


def project(message: Message) -> dict[str, Any]:
    """The CLI's public row projection, not its opaque thinking/image blocks."""
    row: dict[str, Any] = {
        "role": message.role,
        "text": "".join(b.text for b in message.content if isinstance(b, Text)),
        "toolUses": [
            {"tool_use_id": b.id, "tool": b.name, "input": b.input}
            for b in message.content if isinstance(b, ToolUseBlock)
        ],
    }
    results = [
        {"tool_use_id": b.tool_use_id,
         "text": "".join(c.text for c in b.content if isinstance(c, Text)),
         "isError": b.is_error}
        for b in message.content if isinstance(b, ToolResultBlock)
    ]
    if results:
        row["toolResults"] = results
    return row


def _signature(row: dict[str, Any]) -> str:
    # toolUses carry enriched result/meta fields in the CLI; these are not
    # prompt blocks. Compare only the actual tool call and result projection.
    return json.dumps({
        "role": row["role"], "text": row["text"],
        "toolUses": [{k: use[k] for k in ("tool_use_id", "tool", "input")}
                     for use in row["toolUses"]],
        "toolResults": [{"tool_use_id": r["tool_use_id"], "text": r["text"],
                         "isError": r.get("isError", False)}
                        for r in row.get("toolResults", [])],
    }, sort_keys=True, ensure_ascii=False, allow_nan=False)


def _call_row(row: Any) -> bool:
    return (isinstance(row, dict) and row.get("role") == "assistant"
            and isinstance(row.get("toolUses"), list) and bool(row["toolUses"])
            and not row.get("toolResults"))


def _result_row(row: Any) -> bool:
    return (isinstance(row, dict) and row.get("role") == "user" and row.get("text") == ""
            and row.get("toolUses") == [] and isinstance(row.get("toolResults"), list)
            and bool(row["toolResults"]))


def _ids(items: list[Any], key: str) -> set[Any]:
    return {item.get(key) for item in items if isinstance(item, dict)}


def _stray_row(row: Any) -> bool:
    """A row with no tool call or result: thinking, text, a note."""
    return (isinstance(row, dict) and row.get("role") in ("user", "assistant")
            and row.get("toolUses") == [] and not row.get("toolResults"))


def _tool_groups(rows: list[Any]) -> list[tuple[int, int]]:
    """``[start, end)`` of each tool group: call rows and the result rows that
    answer them, in whatever order the CLI lists them, until no call is open.

    Claude Code runs a tool while it still streams the rest of the message, so
    one parallel group can read call, call, result, call, result, result. No
    model turn can start while a call is open, so every call row seen then is
    part of the same group. So is a row with no tool block that the CLI lists
    while a call is open (the model's thinking or text between two calls of
    the message, a note attached to an early result).
    """
    spans: list[tuple[int, int]] = []
    i = 0
    while i < len(rows):
        if not _call_row(rows[i]):
            i += 1
            continue
        pending: set[Any] = set()
        j = i
        while j < len(rows):
            row = rows[j]
            if _call_row(row):
                pending |= _ids(row["toolUses"], "tool_use_id")
            elif _result_row(row) and _ids(row["toolResults"], "tool_use_id") <= pending:
                pending -= _ids(row["toolResults"], "tool_use_id")
            elif not _stray_row(row):
                break
            j += 1
            if not pending:
                break
        if not pending and j > i + 1:
            spans.append((i, j))
        i = max(j, i + 1)
    return spans


def group_tool_calls(rows: Any) -> Any:
    """Each tool group as one block of calls, then its results, in their order.

    The order the model's API request has: the model's own rows listed while
    a call was open (thinking, text) go before the calls, and a user row with
    no result (a note) after the results. Anything else (no list, a group
    that never closes) is returned as it came, for ``validate_rows`` to judge.
    """
    if not isinstance(rows, list):
        return rows
    grouped = list(rows)
    for start, end in _tool_groups(rows):
        span = rows[start:end]
        strays = [r for r in span if _stray_row(r)]
        grouped[start:end] = (
            [r for r in strays if r["role"] == "assistant"]
            + [r for r in span if _call_row(r)]
            + [r for r in span if _result_row(r)]
            + [r for r in strays if r["role"] == "user"])
    return grouped


def validate_rows(rows: Any, *, handles: bool) -> None:
    if not isinstance(rows, list) or not 0 < len(rows) <= MAX_MESSAGES:
        raise CompactionRefused("invalid message count")
    if not isinstance(rows[0], dict) or rows[0].get("role") != "user":
        raise CompactionRefused("history must start with a user message")
    seen_handles: set[str] = set()
    calls: set[str] = set()
    pending: set[str] = set()
    previous_role: str | None = None

    def unpaired(reason: str) -> CompactionRefused:
        # Where, without content: enough for a log line to name the shape.
        kinds = "+".join(k for k, v in (("text", row["text"]), ("calls", row["toolUses"]),
                                        ("results", row.get("toolResults"))) if v) or "empty"
        return CompactionRefused(f"{reason} (row {r + 1} of {len(rows)}: {row['role']} {kinds}, "
                                 f"{len(pending)} open)")

    for r, row in enumerate(rows):
        if not isinstance(row, dict) or row.get("role") not in ("user", "assistant"):
            raise CompactionRefused("invalid message role")
        if not isinstance(row.get("text"), str) or not isinstance(row.get("toolUses"), list):
            raise CompactionRefused("invalid message projection")
        if handles or "handle" in row:
            handle = row.get("handle")
            if not isinstance(handle, str) or not handle or handle in seen_handles:
                raise CompactionRefused("missing or duplicate handle")
            seen_handles.add(handle)
        results = row.get("toolResults", [])
        if not isinstance(results, list):
            raise CompactionRefused("invalid tool results")
        if (row["toolUses"] and row["role"] != "assistant") or (results and row["role"] != "user"):
            raise CompactionRefused("tools on wrong role")
        # The CLI can stream a parallel call/result group as multiple rows.
        # A call group must be followed by only its results, with no unrelated
        # user text or new assistant turn inserted before it is complete.
        extending_calls = row["role"] == previous_role == "assistant" and bool(row["toolUses"])
        if pending and not results and not extending_calls:
            raise unpaired("tool call without adjacent results")
        if pending and previous_role == "user" and row["role"] == "assistant":
            raise unpaired("incomplete tool result group")
        for result in results:
            if (not isinstance(result, dict) or not isinstance(result.get("text"), str)
                    or type(result.get("isError", False)) is not bool):
                raise CompactionRefused("invalid tool result")
            tid = result.get("tool_use_id")
            if not isinstance(tid, str) or tid not in pending:
                raise CompactionRefused("orphan tool result")
            pending.remove(tid)
        for use in row["toolUses"]:
            if (not isinstance(use, dict) or not isinstance(use.get("tool"), str)
                    or not isinstance(use.get("input"), dict)):
                raise CompactionRefused("invalid tool use")
            tid = use.get("tool_use_id")
            if not isinstance(tid, str) or not tid or tid in calls:
                raise CompactionRefused("duplicate or missing tool id")
            calls.add(tid)
            pending.add(tid)
        previous_role = row["role"]
        try:
            _signature(row)
        except (KeyError, TypeError, ValueError) as exc:
            raise CompactionRefused("invalid message content") from exc
    if pending:
        raise CompactionRefused("unfinished tool call")




@dataclass(frozen=True)
class _Anchor:
    """A row's place in the stored path: nodes ``start..end`` (inclusive),
    read as ``node``. ``exact`` when the row is that projection verbatim;
    a row matched by its tool ids or a stateless stub may differ (an earlier
    trim, a result only Claude Code can rebuild)."""

    start: int
    end: int
    node: SessionNode
    exact: bool


def _stub_signature(node: SessionNode, compactor: Compactor) -> str | None:
    """The projection a size stub (oversize user text or tool result, a pure
    function of size) renders for ``node``; None when it renders unchanged."""
    message = compactor.view([node])[0]
    if message is node.message:
        return None
    return _signature(project(message))


def _mapped_nodes(
    rows: list[dict[str, Any]], nodes: list[SessionNode], *,
    avoid: set[int] = frozenset(), compactor: Compactor | None = None,
) -> list[_Anchor | None]:
    """Monotone matching of rows to stored nodes; never a guessed recall ref.

    Claude may stream an assistant message as several nodes. Combine only
    contiguous same-role nodes, retaining a real end-node anchor for recall.

    A row whose handle is the uuid of exactly one stored frame with the same
    projection is that frame, wherever the cursor is: the CLI lists a parallel
    group's calls before their results, while the stream stored them in the
    order they ran (call, result, call, result).

    A repeated projection takes the oldest candidate after the cursor that no
    earlier fold covers (``avoid``): the text is identical, so the ref reads
    the same words either way. A row that differs from every projection
    still anchors by its tool ids (unique in a session) or as the stateless
    stub of a node, never anywhere else.
    """
    signatures: dict[str, list[int]] = {}
    stubs: dict[str, list[int]] = {}
    node_signatures: list[str] = []
    uuids: dict[str, list[int]] = {}
    owners: dict[str, int] = {}
    for i, node in enumerate(nodes):
        node_signature = _signature(project(node.message))
        node_signatures.append(node_signature)
        signatures.setdefault(node_signature, []).append(i)
        if compactor is not None:
            stub = _stub_signature(node, compactor)
            if stub is not None:
                stubs.setdefault(stub, []).append(i)
        uuid = node.message.provider_meta.get("claude_uuid")
        if isinstance(uuid, str):
            uuids.setdefault(uuid, []).append(i)
        for block in node.message.content:
            if isinstance(block, ToolUseBlock):
                owners.setdefault(block.id, i)
            elif isinstance(block, ToolResultBlock):
                owners.setdefault(f"result:{block.tool_use_id}", i)

    def first(candidates: list[int]) -> int | None:
        preferred = [j for j in candidates if j not in avoid]
        return (preferred or candidates or [None])[0]

    cursor = 0
    used: set[int] = set()
    mapped: list[_Anchor | None] = []
    for row in rows:
        signature = _signature(row)
        candidates = [i for i in signatures.get(signature, []) if i >= cursor and i not in used]
        anchor: _Anchor | None = None
        uuid_group = [j for j in uuids.get(row["handle"], []) if j >= cursor]
        preferred = [j for j in candidates if j in uuid_group]
        same_frame = [j for j in uuids.get(row["handle"], [])
                      if j not in used and node_signatures[j] == signature]
        if len(same_frame) == 1:
            j = same_frame[0]
            anchor = _Anchor(j, j, nodes[j], True)
        elif len(preferred) == 1 or candidates:
            j = preferred[0] if len(preferred) == 1 else first(candidates)
            anchor = _Anchor(j, j, nodes[j], True)
        elif (uuid_group and not row.get("toolResults")
              and uuid_group == list(range(uuid_group[0], uuid_group[-1] + 1))
              and all(nodes[j].message.role == row["role"] for j in uuid_group)):
            message = Message(row["role"], [b for j in uuid_group for b in nodes[j].message.content])
            if _signature(project(message)) == signature:
                end = uuid_group[-1]
                anchor = _Anchor(uuid_group[0], end,
                                 SessionNode(nodes[end].node_id, nodes[end].parent_id, message), True)
        if anchor is None:
            stubbed = [i for i in stubs.get(signature, []) if i >= cursor and i not in used]
            j = first(stubbed)
            if j is not None:
                anchor = _Anchor(j, j, nodes[j], False)
        if anchor is None and (row["toolUses"] or row.get("toolResults")):
            keys = ([use.get("tool_use_id") for use in row["toolUses"]]
                    + [f"result:{r.get('tool_use_id')}" for r in row.get("toolResults", [])])
            found = {owners.get(key) for key in keys}
            if len(found) == 1 and None not in found:
                j = found.pop()
                if nodes[j].message.role == row["role"]:
                    anchor = _Anchor(j, j, nodes[j], False)
        mapped.append(anchor)
        if anchor is not None and anchor.exact:
            used.update(range(anchor.start, anchor.end + 1))
            cursor = max(cursor, anchor.end + 1)
    return mapped


def _fluid_parts(
    row: dict[str, Any], index: dict[str, int],
) -> tuple[list[tuple[int, int, str]], str | None] | None:
    """What a row Fluid built stands for: the stored ranges it covers, and its
    compaction note; None for any other row.

    A Fluid row opens with a digest, epoch or note header (a user text row)
    or with the stand-in header (either role). Rows Fluid merged are joined by
    a blank line, so a header counts at the start or after one. Every
    ``HistoryExpand`` ref the row carries outside those ranges is claimed too
    (a stand-in's nodes, or anything an older build merged in), so no stored
    message a Fluid row names can fall out of the view.
    """
    text = row.get("text")
    if row.get("toolUses") or row.get("toolResults") or not isinstance(text, str):
        return None
    stand_in = text.startswith(STAND_IN_HEADER)
    if not stand_in and (row.get("role") != "user" or not (
            text.startswith(NOTE_HEADER) or _DIGEST_HEADER.match(text)
            or _EPOCH_HEADER.match(text))):
        return None
    ranges: list[tuple[int, int, str]] = []
    note: str | None = None
    starts = [0] + [m.end() for m in re.finditer(r"\n\n", text)]
    for n, pos in enumerate(starts):
        if text.startswith(NOTE_HEADER, pos):
            if note is None:
                stop = next((p for p in starts[n + 1:] if _DIGEST_HEADER.match(text, p)
                             or _EPOCH_HEADER.match(text, p)), len(text) + 2)
                note = text[pos:stop - 2]
            continue
        match = _DIGEST_HEADER.match(text, pos)
        kind = SPAN_DIGEST
        if match is None:
            match = _EPOCH_HEADER.match(text, pos)
            kind = EPOCH_STUB
        if match is None:
            continue
        lo = index.get(match.group(1))
        hi = index.get(match.group(2) or match.group(1))
        if lo is None or hi is None or hi < lo or (ranges and lo <= ranges[-1][1]):
            continue
        ranges.append((lo, hi, kind))
    inside = {k for lo, hi, _ in ranges for k in range(lo, hi + 1)}
    for ref in _REF.findall(text):
        first, _, last = ref.partition("..")
        lo, hi = index.get(first), index.get(last or first)
        if lo is None or hi is None or hi < lo or any(k in inside for k in range(lo, hi + 1)):
            continue
        ranges.append((lo, hi, SPAN_DIGEST))
        inside.update(range(lo, hi + 1))
    ranges.sort()
    return ranges, note


def _is_fluid_text(row: dict[str, Any]) -> bool:
    """A digest, epoch or note row Fluid built (never a stored message)."""
    text = row.get("text", "")
    return (row.get("role") == "user" and "handle" not in row and not row.get("toolUses")
            and not row.get("toolResults")
            and (text.startswith(NOTE_HEADER) or bool(_DIGEST_HEADER.match(text))
                 or bool(_EPOCH_HEADER.match(text))))


def _is_spacer(row: dict[str, Any]) -> bool:
    return row.get("text") == SPACER_TEXT and not row.get("toolUses") and not row.get("toolResults")


def _archive_text(row: dict[str, Any]) -> str:
    """Everything a dropped row showed the model, as plain text."""
    parts = [row.get("text", "")]
    for use in row.get("toolUses", []):
        parts.append(f"[tool call {use.get('tool', '')} {use.get('tool_use_id', '')}: "
                     f"{json.dumps(use.get('input', {}), ensure_ascii=False)}]")
    for result in row.get("toolResults", []):
        status = "error" if result.get("isError") else "result"
        parts.append(f"[tool {status} {result.get('tool_use_id', '')}]: {result.get('text', '')}")
    return "\n".join(p for p in parts if p)


def archive_ref(role: str, text: str) -> str:
    """The ``node_…`` id an archived row is cited by: a hash of what it
    showed, so the same row archived twice is one entry. Longer than a stored
    node's id (``new_id``), so the two never collide."""
    digest = hashlib.sha256(f"{role}\0{text}".encode("utf-8", "surrogatepass")).hexdigest()
    return f"node_{digest[:ARCHIVE_REF_HEX]}"


def _excerpt(row: dict[str, Any], ref: str | None, mark: str = "") -> str | None:
    """One note line for a dropped row; None for a row with nothing visible
    (signed thinking alone, an image): it is counted, not quoted."""
    text = " ".join(row.get("text", "").split())
    tools = [use.get("tool", "") for use in row.get("toolUses", [])]
    if tools:
        text = f"{text} [calls: {', '.join(tools)}]".strip()
    if row.get("toolResults"):
        text = f"{text} [{len(row['toolResults'])} tool result(s)]".strip()
    if not text:
        return None
    if len(text) > _NOTE_LINE_CHARS:
        text = text[:_NOTE_LINE_CHARS] + "…"
    where = f' HistoryExpand("{ref}")' if ref else ""
    return f"- {row.get('role')}{where}{mark}: {text}"


def _note_row(
    dropped: list[dict[str, Any]], notes: list[str], archive: list[dict[str, str]] | None,
    opening: dict[str, Any] | None = None, request: str = "",
) -> dict[str, Any] | None:
    """One bounded row for every dropped row not in the stored history,
    folding in the notes earlier compactions left.

    With ``archive`` each dropped row's whole text goes there under a node id
    derived from its content (:func:`archive_ref`), and its note line cites
    that id: the caller persists the archive before the answer is used, so
    ``HistoryExpand`` reads it back and ``HistorySearch`` finds it. The same
    row dropped again (a compaction Claude Code never applied, say, because
    its wait ran out) gets the same id, so the caller archives it once.
    Without one, the note says plainly that its excerpts are all that is left.

    ``opening`` is the row the running request (node ``request``) opened with, a
    skill body say. Its line comes first, here and in every later note while that
    request runs, so newer rows never use up the room for its ref. A request has
    one: once a note names it, the first row left now is a later addition.
    """
    mark = f" (what the running request {request} opened with)"

    def marked(line: str) -> bool:
        return line.partition(": ")[0].endswith(mark)

    earlier = [line for note in reversed(notes) for line in note.split("\n")[1:] if line.startswith("- ")]
    if any(map(marked, earlier)):
        opening = None
    count = len(dropped)
    refs: list[str | None] = [None] * len(dropped)
    if archive is not None:
        listed = {entry.get("node_id") for entry in archive}
        for n, row in enumerate(dropped):
            role, text = row.get("role", "user"), _archive_text(row)
            refs[n] = ref = archive_ref(role, text)
            if ref not in listed:
                listed.add(ref)
                archive.append({"node_id": ref, "role": role, "text": text})
    lines = [line for row, ref in zip(reversed(dropped), reversed(refs))
             if (line := _excerpt(row, ref, mark if row is opening else "")) is not None]
    for note in reversed(notes):
        match = _NOTE_COUNT.match(note)
        count += int(match.group(1)) if match else 0
    lines += earlier
    if not count:
        return None
    lines.sort(key=lambda line: not marked(line))
    kept: list[str] = []
    used = 0
    for line in lines:
        if used + len(line) > NOTE_EXCERPT_CHARS:
            break
        kept.append(line)
        used += len(line) + 1
    where = (
        "were archived with the session: HistoryExpand a ref below reads one whole, "
        "HistorySearch finds any of them"
        if archive is not None else
        "were dropped and are not recoverable: the excerpts below are all that is left of them"
    )
    header = (
        f"{NOTE_HEADER}{count} older rows of Claude Code's own context (reminders, attachments, "
        f"skill or command text, or an earlier Claude Code summary) were not in this session's "
        f"stored history; they {where}. Newest first:]"
    )
    return {"role": "user", "text": "\n".join([header, *kept]), "toolUses": []}


def _group_spans(rows: list[dict[str, Any]]) -> list[tuple[int, int]]:
    """``[start, end)`` of each run that opens a tool call and closes it,
    counting a result row that also carries text (``_tool_groups`` does not)."""
    spans: list[tuple[int, int]] = []
    pending: set[Any] = set()
    start = 0
    for i, row in enumerate(rows):
        if not pending:
            start = i
        pending |= _ids(row.get("toolUses", []), "tool_use_id")
        pending -= _ids(row.get("toolResults", []), "tool_use_id")
        if not pending and i > start:
            spans.append((start, i + 1))
    return spans


def shows_deliveries(text: str, block: ToolResultBlock) -> bool:
    """Whether a result shown as ``text`` ends with every message delivered on it.

    Fluid only ever appends them, to the output or to a trim's placeholder, so
    only the end counts: the same words further up are a tool quoting them. What
    a host adds after them (a reminder) is a text part of its own."""
    parts = [c.text for c in block.content if isinstance(c, Text)]
    return any(_ends_with_deliveries(end, block)
               for end in (text, *(parts if text.startswith("".join(parts)) else ())))


def _ends_with_deliveries(text: str, block: ToolResultBlock) -> bool:
    for steer in reversed(block.delivered_steers):
        text = text.rstrip()
        while between := _BETWEEN_DELIVERIES.search(text, max(0, text.rfind("\n"))):
            text = text[:between.start()].rstrip()
        words = steer.render().strip()
        if text.endswith(words):
            text = text[:-len(words)]
        elif steer.origin != "system":  # a notice may show as a receipt line, or not at all
            return False
    return True


def with_deliveries(text: str, block: ToolResultBlock) -> str:
    """``text``, a result, ending with the messages delivered on it. Harness
    notices are not repeated."""
    if shows_deliveries(text, block):
        return text
    return text + "".join(s.render() for s in block.delivered_steers if s.origin != "system")


def _built(message: Message, node_id: str, deliveries: bool = True) -> dict[str, Any]:
    """A row Claude Code builds from text and tool blocks. Opaque blocks
    (signed thinking, images) are never rebuilt; a row left with nothing
    says where its original is.

    Claude Code shows a message delivered with a result beside that result's own
    row, so a row built anew carries it in the text, as a trimmed result does."""
    row = project(message)
    if deliveries and row.get("toolResults"):
        blocks = [b for b in message.content if isinstance(b, ToolResultBlock)]
        for result, block in zip(row["toolResults"], blocks):
            result["text"] = with_deliveries(result["text"], block)
    if not row["text"] and not row["toolUses"] and not row.get("toolResults"):
        row["text"] = f'{STAND_IN_HEADER}; HistoryExpand("{node_id}") re-reads it]'
    return row


def _checked(row: dict[str, Any], calls: set[Any]) -> dict[str, Any]:
    if any(use["tool_use_id"] not in calls for use in row["toolUses"]):
        raise CompactionRefused("cannot rebuild a call Claude Code does not have")
    return row


def _stand_in(role: str, node_ids: list[str]) -> dict[str, Any]:
    """Stored messages left out whole rather than rebuilt, named for recall."""
    refs = ", ".join(f'HistoryExpand("{node_id}")' for node_id in node_ids)
    return {"role": role, "text": f"{STAND_IN_HEADER} (tool calls and results only Claude Code "
                                  f"could show whole); {refs} re-reads them]", "toolUses": []}


def _alternate(out: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """No two user rows in a row outside an open tool group, as the mod demands.

    Two built rows of one role merge: a parallel group's calls with calls and
    its results with results, so a rebuilt group is one call message and one
    result message with every id, input and error bit, and Fluid's digest,
    epoch and note rows with each other. Any other text is never merged into
    another row (the next compaction must still recognise each stored
    message): it gets a separator row, as a kept row (it has a handle) does.

    Assistant rows follow each other with nothing between them, as Claude Code
    lists the text and the calls of one message. A user row there made each
    such message read as "I'll go on with X", a full stop, and somebody asking
    for more; a model that saw a few of them ended its own turn the same way,
    in the middle of the work.
    """
    final: list[dict[str, Any]] = []
    pending: set[Any] = set()
    for row in out:
        if final and final[-1]["role"] == row["role"]:
            left = final[-1]
            built = "handle" not in left and "handle" not in row
            text_only = _is_fluid_text(left) and _is_fluid_text(row)
            calls = left["toolUses"] and row["toolUses"]
            results = (left.get("toolResults") and row.get("toolResults")
                       and not left["toolUses"] and not row["toolUses"])
            if built and ((text_only and not pending) or calls or results):
                merged = {
                    "role": row["role"],
                    "text": "\n\n".join(t for t in (left["text"], row["text"]) if t),
                    "toolUses": left["toolUses"] + row["toolUses"],
                }
                if left.get("toolResults") or row.get("toolResults"):
                    merged["toolResults"] = left.get("toolResults", []) + row.get("toolResults", [])
                final[-1] = merged
            elif pending or row["role"] == "assistant":
                final.append(row)  # the engine's own rows of an open group or message
            else:
                final.append({"role": "assistant", "text": SPACER_TEXT, "toolUses": []})
                final.append(row)
        else:
            if not final and row["role"] != "user":
                final.append({"role": "user", "text": SPACER_TEXT, "toolUses": []})
            final.append(row)
        pending |= _ids(row["toolUses"], "tool_use_id")
        pending -= _ids(row.get("toolResults", []), "tool_use_id")
    return final


def _tool_owners(nodes: list[SessionNode]) -> dict[str, int]:
    """Stored index of each tool call (``id``) and result (``result:id``)."""
    owners: dict[str, int] = {}
    for i, node in enumerate(nodes):
        for block in node.message.content:
            if isinstance(block, ToolUseBlock):
                owners.setdefault(block.id, i)
            elif isinstance(block, ToolResultBlock):
                owners.setdefault(f"result:{block.tool_use_id}", i)
    return owners


def _unit_members(
    group: list[dict[str, Any]], owners: dict[str, int], nodes: list[SessionNode],
) -> list[int] | None:
    """The stored nodes that hold exactly a tool group's calls and results, the
    calls before the results; None unless every row is a tool row of one of them.

    The order of an API request, not the stored one: Claude Code runs a tool
    while it still streams the message, so the store can have call, call,
    result, call, result, result. Rebuilt in that order the third call would
    follow a result while another call is open, and the whole answer is refused.
    """
    members: set[int] = set()
    for row in group:
        keys = ([use.get("tool_use_id") for use in row["toolUses"]]
                + [f"result:{r.get('tool_use_id')}" for r in row.get("toolResults", [])])
        if not keys or any(key not in owners for key in keys):
            return None
        found = {owners[key] for key in keys}
        if any(nodes[j].message.role != row["role"] for j in found):
            return None
        members |= found
    ids = {use.get("tool_use_id") for row in group for use in row["toolUses"]}
    for j in members:
        for block in nodes[j].message.content:
            if isinstance(block, (ToolUseBlock, ToolResultBlock)) and (
                    block.id if isinstance(block, ToolUseBlock) else block.tool_use_id) not in ids:
                return None  # the node also holds something outside the group
    return sorted(members, key=lambda j: (nodes[j].message.role == "user", j))


def _deep_history_end(view: list[SessionNode], tail: int, keep_chars: int) -> int | None:
    """Index of the last node of the history older than ``keep_chars`` of raw
    content before the tail, ending where a turn starts; None when there is
    none worth folding."""
    used = 0
    for i in range(tail - 1, 0, -1):
        used += sum(block_chars(b) for b in view[i].message.content)
        if used > keep_chars:
            for j in range(i, 0, -1):
                if is_turn_start(view[j]):
                    return j - 1
            return None
    return None


def _ends_with_unrecorded_steer(block: ToolResultBlock) -> bool:
    """Whether a result ends with the user's mid-turn words and has no record of
    them. An older build stored such results; a build of today records the words
    beside the result (``delivered_steers``), and a trim repeats those. The
    engine only ever appends, so a marker further up is a tool quoting one."""
    if block.delivery_metadata_version or block.delivered_steers:
        return False
    for inner in block.content or ():
        if isinstance(inner, Text) and STEER_OPEN in inner.text:
            _, closed, after = inner.text.rpartition(STEER_CLOSE)
            after = after.strip()
            if closed and (not after or after.startswith((NOTICE_OPEN, PEER_OPEN_PREFIX))):
                return True
    return False


def _opaque_nodes(nodes: list[SessionNode]) -> set[int]:
    """Stored nodes whose rows carry something a rebuild would lose: an image,
    the result of a tool whose result only Claude Code holds whole (a
    ToolSearch result's tool_reference blocks load the deferred tools later
    calls use), or words of the user nobody recorded
    (:func:`_ends_with_unrecorded_steer`). They stay in the result they came in:
    text in a tool result is never promoted to a message of the user. Such a row
    is kept whole or left out whole, never rebuilt."""
    names = {block.id: block.name for node in nodes for block in node.message.content
             if isinstance(block, ToolUseBlock)}
    opaque: set[int] = set()
    for i, node in enumerate(nodes):
        for block in node.message.content:
            if isinstance(block, Image) or (isinstance(block, ToolResultBlock) and (
                    names.get(block.tool_use_id) in _OPAQUE_RESULT_TOOLS
                    or _ends_with_unrecorded_steer(block)
                    or any(isinstance(inner, Image) for inner in block.content or ()))):
                opaque.add(i)
    return opaque


_COMPACT_COMMAND = re.compile(r"/compact(?:\s|$)")


def _person_requests(nodes: list[SessionNode], host_turns: frozenset[str]) -> list[int]:
    """The stored indexes of the requests a person made: every turn but the
    ones the host started (a usage-limit resume, finished background work, a
    wake, an automation, an Away mode answer, another agent's message) and a
    typed ``/compact``, which is a command.

    ``host_turns`` names the host's by their recorded source. This is the one
    rule for who wrote a request; the text never decides it."""
    return [i for i, node in enumerate(nodes)
            if is_turn_start(node) and node.node_id not in host_turns
            and not _COMPACT_COMMAND.match(node.message.prompt_text().strip())]


def _carries_persons_words(node: SessionNode) -> bool:
    """Whether the node brought something the person typed mid-turn: on a tool
    result, or as a message of its own when their "Send now" cut the reply."""
    if carries_request(node):
        return not is_turn_start(node)
    return any(isinstance(block, ToolResultBlock) and (
        _ends_with_unrecorded_steer(block)
        or any(steer.origin == "user" and steer.sender is None and not steer.automatic
               for steer in block.delivered_steers)) for block in node.message.content)


def _running_words(
    nodes: list[SessionNode], view: list[SessionNode], at: dict[int, int], request: int,
) -> frozenset[str]:
    """The view nodes with the words of the person whose request (stored index
    ``request``) still runs: the request, and each tool group (or cut reply)
    that brought a message they sent since.

    The groups are read from the view, the order a fold cuts in. Claude Code
    lists a parallel group's calls before its results while the store has them
    in the order they ran, so a group read from the store can end between a
    call and its result. A group goes with the text and thinking that open its
    message."""
    kept = {at[request]} if request in at else set()
    carriers = {at[k] for k in range(request + 1, len(nodes))
                if k in at and _carries_persons_words(nodes[k])}
    group: list[int] = []
    pending: set[str] = set()
    for p, node in enumerate([*view, None]):
        if node is not None and (pending or not is_turn_start(node)):
            group.append(p)
            for block in node.message.content:
                if isinstance(block, ToolUseBlock):
                    pending.add(block.id)
                elif isinstance(block, ToolResultBlock):
                    pending.discard(block.tool_use_id)
            if node.message.role != "user" or pending:
                continue
        if carriers.intersection(group):
            kept.update(group)
        group, pending = [], set()
    return frozenset(view[p].node_id for p in kept)


def _pinned_requests(
    requests: list[int], unknown: list[tuple[int, dict[str, Any]]],
) -> set[int]:
    """Which of ``requests`` (view positions of a person's requests) keep their
    Claude Code rows verbatim: the newest, and the newest earlier one that has
    any (a short follow-up must not push the skill or command it follows out
    of context). Two at most, so it stays bounded."""
    if not requests:
        return set()
    pinned = {requests[-1]}
    owners = {_owner(requests, position) for position, _ in unknown}
    earlier = [r for r in requests[:-1] if r in owners]
    if earlier:
        pinned.add(earlier[-1])
    return pinned


def _owner(requests: list[int], position: int) -> int | None:
    """The request a Claude Code row belongs to: the newest one at or before
    the view position it precedes (rows a turn's host-started continuations
    add belong to the request they continue)."""
    owner = None
    for r in requests:
        if r > position:
            break
        owner = r
    return owner


def short_input(value: Any, node_id: str) -> Any:
    """``value`` with every long string cut to its opening, naming the stored
    node whose ``HistoryExpand`` shows the call whole.

    The shape is kept (same keys, same types), so a row built from it is a
    tool call like any other. Returns ``value`` itself when nothing is long.
    """
    if isinstance(value, str):
        if len(value) <= INPUT_STRING_CHARS:
            return value
        return (f'{value[:INPUT_HEAD_CHARS]}… [+{len(value) - INPUT_HEAD_CHARS} chars cut by '
                f'compaction; HistoryExpand("{node_id}") shows the whole call]')
    if isinstance(value, dict):
        cut = {key: short_input(item, node_id) for key, item in value.items()}
        return value if all(cut[key] is value[key] for key in value) else cut
    if isinstance(value, list):
        cut = [short_input(item, node_id) for item in value]
        return value if all(a is b for a, b in zip(cut, value)) else cut
    return value


def _cut_old_inputs(
    out: list[dict[str, Any]], *, refs: dict[Any, str], guarded: set[Any], fixed: set[int],
    shown: dict[Any, Any],
) -> int:
    """Cut the long inputs of the old finished calls in ``out``
    (:func:`short_input`), in place; the JSON chars this compaction newly cut.

    A call is cut when it is one of ``CUT_INPUT_TOOLS``, is not among the
    newest ``KEEP_INPUT_CALLS`` calls of the answer (counted call by call, so
    the older calls of one large parallel group are cut too), its result is in
    the answer and is not an error (a failed command is read again as it was
    written) and ``refs`` names its stored node (the caller lists the stored
    calls before the recency tail). ``guarded`` holds the calls never cut and
    ``fixed`` the ``id`` of the rows never changed.

    Only a row that is tool calls and nothing else, which is how Claude Code
    lists a call (7 days of real chats: 45,714 call rows, none with text). A
    cut row gives up its handle, and the next compaction can then match it,
    and with it its tool group, to the stored path by tool ids alone; text
    beside a call has no stored node behind it there and a later rebuild
    would drop it. So a row with text stays whole, and the caller guards the
    calls of a tool group that has text in any row.

    Only the input changes: the row keeps its other calls and its place, and
    Claude Code builds it from what the row says instead of reading its own
    copy. A row Claude Code already shows cut (an earlier compaction did it)
    is equal to its cut and stays Claude Code's own; a row rebuilt from the
    stored message, which has the whole input, is cut again. ``shown`` is the
    input Claude Code holds for each call, for the count.

    The rows are not marked as compacted: the portable checkpoint ends where
    the ladder's work ends, as it did. :func:`compact_messages` decides what
    is archived and whether a checkpoint is written with every input whole.
    """
    done = {result["tool_use_id"] for row in out for result in row.get("toolResults", [])
            if not result.get("isError", False)}
    order = [use["tool_use_id"] for row in out for use in row["toolUses"]]
    recent = set(order[-KEEP_INPUT_CALLS:])
    saved = 0
    for i, row in enumerate(out):
        if id(row) in fixed or row["text"]:
            continue
        uses = []
        for use in row["toolUses"]:
            call = use["tool_use_id"]
            if (call in refs and call in done and call not in recent and call not in guarded
                    and use["tool"] in CUT_INPUT_TOOLS):
                short = short_input(use["input"], refs[call])
                if short is not use["input"]:
                    saved += max(0, len(json.dumps(shown.get(call, use["input"])))
                                 - len(json.dumps(short)))
                    use = {"tool_use_id": call, "tool": use["tool"], "input": short}
            uses.append(use)
        if any(a is not b for a, b in zip(uses, row["toolUses"])):
            out[i] = {**{k: v for k, v in row.items() if k != "handle"}, "toolUses": uses}
    return saved


def _without_replayed_results(rows: Any) -> Any:
    """A resumed CLI may project a finished result twice under new handles.

    Only collapse an identical whole result row. Never reconstruct missing
    calls, discard a mixed row or let a duplicate handle evade validation.
    """
    if not isinstance(rows, list) or len(rows) > MAX_MESSAGES:
        return rows
    handles: set[str] = set()
    seen: dict[str, dict] = {}
    kept = []
    for row in rows:
        handle = row.get("handle") if isinstance(row, dict) else None
        if not isinstance(handle, str) or not handle or handle in handles:
            return rows
        handles.add(handle)
        if _result_row(row) and len(row["toolResults"]) == 1:
            result = row["toolResults"][0]
            tid = result.get("tool_use_id") if isinstance(result, dict) else None
            if isinstance(tid, str) and isinstance(result.get("isError", False), bool):
                projection = {k: v for k, v in row.items() if k != "handle"}
                if seen.setdefault(tid, projection) is not projection and seen[tid] == projection:
                    continue
        kept.append(row)
    return kept


def compact_messages(
    rows: Any, nodes: list[SessionNode], *, host_turns: frozenset[str] = frozenset(),
    archive: list[dict[str, str]] | None = None, report: dict[str, Any] | None = None,
    **options: Any,
) -> list[dict[str, Any]]:
    """:func:`_compact` with the running request's words kept whole
    (:func:`_running_words`; ``host_turns`` are the nodes of the turns the host
    started). It runs for as long as only such turns follow it.

    Keeping more never costs a chat its compaction. When that saves too little,
    a finished request folds to its opening and a ``HistoryExpand`` ref, and what
    was typed since is repeated beside the answer, up to a size
    (``report["request_folded"]``). When that does too, a turn the host started
    counts as a request of its own, so Claude Code's rows (a skill body) stay
    for the newest turns only. Raises what the last of these raised."""
    requests = _person_requests(nodes, host_turns)
    turns = [i for i, node in enumerate(nodes) if is_turn_start(node)]
    archived = len(archive) if archive is not None else 0
    attempts = [(requests, True), (requests, False), *([(turns, False)] if turns != requests else [])]
    for attempt, (asked, keep_running) in enumerate(attempts, 1):
        try:
            final = _compact(rows, nodes, requests=asked, host_turns=host_turns, keep_running=keep_running,
                             archive=archive, report=report, **options)
        except NothingToCompact:
            if attempt == len(attempts):
                raise
            if archive is not None:
                del archive[archived:]
            if report is not None:
                report.clear()
            continue
        break
    if report is not None:
        report["request_folded"] = bool(requests) and attempt > 1
    return final


def _compact(
    rows: Any, nodes: list[SessionNode], *, requests: list[int], host_turns: frozenset[str],
    keep_running: bool = True, config: CompactionConfig | None = None,
    context_window: int | None = None, trigger: str = "manual",
    archive: list[dict[str, str]] | None = None,
    checkpoint: dict[str, Any] | None = None,
    report: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Claude Code's rows, compacted mechanically against the stored path.
    ``requests`` are the stored indexes of the requests a person made;
    ``keep_running`` keeps the words of the newest whole, and those of every
    message a rebuilt result brought.

    Rows only Claude Code holds (skill and command text, attachments, hook
    context) stay verbatim for the newest request a person made and for the
    newest earlier request that has any (:func:`_pinned_requests`); older
    ones leave through the compaction note, their whole text appended
    to ``archive`` (see :func:`_note_row`), which the caller must persist.

    ``checkpoint``, when given, is filled with the portable form of the
    compacted part (:func:`_checkpoint`), or left empty.

    The target bounds the whole answer, not only the stored view: when the
    pinned Claude Code rows would carry it past the target, superseded ones
    leave through the note (archived) first, those of the earlier pinned
    request, then the newest request's older additions, never the row that
    opens the newest request. ``report``, when given, is filled with
    ``target_tokens``, ``after_tokens``, ``met``, ``input_tokens_cut`` and,
    on a miss, the ``contributors`` still over it (chars/4 tokens by kind).

    Whatever the ladder kept, the long inputs of old finished calls are cut
    to their opening (:func:`_cut_old_inputs`); the stored call is whole
    and its ref is in the cut.

    Raises :class:`NothingToCompact` when the result would not be smaller
    (for ``trigger="auto"``: small enough to leave the threshold), and
    ``ValueError`` for rows that do not validate.
    """
    rows = group_tool_calls(_without_replayed_results(rows))
    validate_rows(rows, handles=True)
    config = config or CompactionConfig()
    window = context_window or DEFAULT_CONTEXT_WINDOW
    index = {n.node_id: i for i, n in enumerate(nodes)}
    parts = [_fluid_parts(row, index) for row in rows]
    covered = {k for p in parts if p for lo, hi, _ in p[0] for k in range(lo, hi + 1)}
    anchors = _mapped_nodes(rows, nodes, avoid=covered, compactor=Compactor(config=config))
    for i, anchor in enumerate(anchors):
        if anchor is not None:
            parts[i] = None  # a stored message, whatever its text opens with
    # A tool group is in the stored view whole or not at all: a kept call
    # or result must never lose its other half. A group some rows of which
    # match no single node (a parallel group Fluid rebuilt as one call row and
    # one result row, a result only Claude Code can show) is still stored when
    # every tool id it carries is: it enters the view as a unit, kept as its
    # own rows while untouched and rebuilt or folded from the stored nodes
    # once it is old, so it keeps a recall ref.
    owners = _tool_owners(nodes)
    opaque = _opaque_nodes(nodes)
    loose = []
    for start, end in _group_spans(rows):
        if any(anchor is None for anchor in anchors[start:end]):
            anchors[start:end] = [None] * (end - start)
            loose.append((start, end))
    taken = {k for a in anchors if a is not None for k in range(a.start, a.end + 1)}
    units: dict[int, tuple[int, list[int]]] = {}  # first row -> (end row, stored indexes)
    for start, end in loose:
        members = _unit_members(rows[start:end], owners, nodes)
        if members is not None and not taken & set(members):
            units[start] = (end, members)
            taken.update(members)

    claimed = taken
    view: list[SessionNode] = []
    at: dict[int, int] = {}  # stored index -> position in view
    rows_of: dict[int, list[dict[str, Any]]] = {}
    seeds: list[tuple[int, int, str]] = []
    trims: list[tuple[str, str]] = []
    unknown: list[tuple[int, dict[str, Any]]] = []  # (view position it precedes, row)
    notes: list[str] = []
    unit_of: dict[int, list[int]] = {}  # view position -> the unit's positions
    skip_to = -1

    # Rows ahead of anything stored (an earlier Claude Code summary, say)
    # stand for the stored history before them: that history is the
    # conversation's oldest epoch, so their originals keep a recall ref.
    first_known = next((i for i, (a, p) in enumerate(zip(anchors, parts)) if a or (p and p[0])),
                       len(rows))
    if any(not _is_spacer(r) and parts[i] is None for i, r in enumerate(rows[:first_known])):
        lowest = min([a.start for a in anchors if a is not None]
                     + [lo for p in parts if p for lo, _, _ in p[0]], default=0)
        prefix = [k for k in range(lowest) if k not in claimed]
        if prefix:
            for k in prefix:
                at[k] = len(view)
                view.append(nodes[k])
            seeds.append((0, len(view) - 1, EPOCH_STUB))

    for r, (row, anchor, fluid) in enumerate(zip(rows, anchors, parts)):
        if r < skip_to:
            continue
        if r in units:
            skip_to, members = units[r]
            positions = list(range(len(view), len(view) + len(members)))
            for k, position in zip(members, positions):
                at[k] = position
                view.append(nodes[k])
                unit_of[position] = positions
            rows_of[positions[0]] = rows[r:skip_to]
            continue
        if anchor is not None:
            placed = next((at[k] for k in range(anchor.start, anchor.end + 1) if k in at), None)
            if placed is None:
                placed = len(view)
                view.append(anchor.node)
                rows_of[placed] = []
            for k in range(anchor.start, anchor.end + 1):
                at.setdefault(k, placed)
            rows_of.setdefault(placed, []).append(row)
            if not anchor.exact:
                stored = {b.tool_use_id: b for b in anchor.node.message.content
                          if isinstance(b, ToolResultBlock)}
                for result in row.get("toolResults", []):
                    block = stored.get(result["tool_use_id"])
                    if block is None:
                        continue
                    text = "".join(c.text for c in block.content if isinstance(c, Text))
                    if result["text"] in (text, with_deliveries(text, block)):
                        continue
                    if result["text"].startswith(_PLACEHOLDER_OPENINGS) and not block.is_error:
                        trims.append((anchor.node.node_id, block.tool_use_id))  # Fluid's trim
                    else:
                        # Claude Code shows it differently (a tool_reference):
                        # its row is the only whole copy.
                        opaque.update(range(anchor.start, anchor.end + 1))
        elif fluid is not None:
            ranges, note = fluid
            if note is not None:
                notes.append(note)
            for lo, hi, kind in ranges:
                members = [k for k in range(lo, hi + 1) if k not in claimed and k not in at]
                if not members:
                    continue
                first = len(view)
                for k in members:
                    at[k] = len(view)
                    view.append(nodes[k])
                seeds.append((first, len(view) - 1, kind))
        elif _is_spacer(row):
            continue
        else:
            unknown.append((len(view), row))
    if not view:
        raise NothingToCompact(f"no safe compaction saving: none of {len(rows)} rows is in the "
                               f"stored history ({len(nodes)} messages)")

    compactor = Compactor(config=config)
    compactor.host_turns = host_turns
    keep = _running_words(nodes, view, at, requests[-1]) if keep_running and requests else frozenset()
    # What an earlier compaction already folded stays folded.
    compactor.keep_whole = keep - {view[p].node_id for a, b, _ in seeds for p in range(a, b + 1)}
    compactor.rehydrate(
        [Promotion(tier=1, trimmed=tuple(dict.fromkeys(trims)))]
        + [Promotion(tier=3 if kind == EPOCH_STUB else 2,
                     spans=((view[a].node_id, view[b].node_id, kind),))
           for a, b, kind in seeds]
    )
    tail = compactor._recency_tail_start(view, window, 1.0)
    tail = len(view) if tail is None else tail
    ratio = config.deep_target_window_ratio or 0.15
    target = min(int(window * ratio), TARGET_CAP_TOKENS)
    # History far older than the target would be digested span by span and
    # then folded anyway; fold it at once (the per-span pass re-renders the
    # whole path for every span, which a long first compaction cannot afford).
    deep = _deep_history_end(view, min(tail, len(view)), target * 4 * DEEP_FOLD_FACTOR)
    if deep is not None:
        # Never through a fold that is already there: its cut-off rest would show.
        if keep_running:
            deep = max([deep] + [b for a, b, _ in seeds if a <= deep < b])
        compactor.rehydrate([Promotion(tier=3, spans=tuple(
            (run[0].node_id, run[-1].node_id, EPOCH_STUB)
            for run in runs_between(view[:deep + 1], compactor.keep_whole)))])
        compactor._settle_replay(view)
    # Every guarded rung per pass, then the old folds merge into one: until
    # the target is met or a pass changes nothing.
    for _ in range(MAX_ROUNDS):
        promoted = compactor.escalate(
            view, context_window=window, guarded_only=True, stop_tokens=target,
            decision_reason="manual",
        )
        merged = compactor.merge_epochs(view, before=tail)
        while merged is not None and compactor.keep_whole and compactor.merge_epochs(view, before=tail):
            pass  # one run between kept nodes at a time
        if compactor.estimate_view_tokens(view) <= target or (not promoted and merged is None):
            break

    segments = compactor.view_segments(view)

    def compacted(first: int, last: int, message: Message) -> bool:
        return first != last or (message is not view[first].message and first < tail)

    def folded(first: int, last: int, message: Message) -> bool:
        """A digest, epoch or summary stands in the nodes' place (not a
        rebuild of one node with some blocks changed)."""
        return first != last or (message is not view[first].message
                                 and _is_fluid_text(project(message)))

    stored_at = {position: k for k, position in at.items()}
    hard = {p for p in range(len(view)) if stored_at.get(p) in opaque}
    in_fold = {k for first, last, m in segments if folded(first, last, m)
               for k in range(first, last + 1)}
    # A unit stays its own rows only while none of its nodes is compacted.
    touched = {k for first, last, m in segments if compacted(first, last, m)
               for k in range(first, last + 1)}
    rebuilt = {p for p, positions in unit_of.items() if touched & set(positions)}

    last_compacted = max((last for first, last, m in segments if compacted(first, last, m)),
                         default=-1)
    # Claude Code's own rows of the newest request, and of the newest earlier
    # request that has any, are the work in hand (a skill being followed, a
    # command's expansion): never dropped.
    asked = sorted({at[k] for k in requests if k in at})
    pinned = _pinned_requests(asked, unknown)

    def kept(position: int) -> bool:
        return _owner(asked, position) in pinned

    calls = {use["tool_use_id"] for row in rows for use in row["toolUses"]}
    out: list[dict[str, Any]] = []
    # Per ``out`` row: the newest stored index it stands for (-1 for a row
    # only Claude Code holds), and whether Fluid compacted it.
    covers: list[int] = []
    shrunk: list[bool] = []
    newest_at: dict[int, int] = {}
    for k, position in at.items():
        newest_at[position] = max(k, newest_at.get(position, -1))

    def mark(cover: int, compacted_rows: bool) -> None:
        grown = len(out) - len(covers)
        covers.extend([cover] * grown)
        shrunk.extend([compacted_rows] * grown)

    dropped: list[dict[str, Any]] = []
    pending = list(unknown)
    emitted_units: set[int] = set()

    def take(upto: int) -> None:
        while pending and pending[0][0] <= upto:
            position, row = pending.pop(0)
            old = position <= last_compacted and not kept(position)
            (dropped if old else out).append(row)

    for first, last, message in segments:
        take(first)
        while pending and pending[0][0] <= last:  # inside a fold
            position, row = pending.pop(0)
            (out if kept(position) else dropped).append(row)
        mark(-1, False)
        span = unit_of.get(first, []) if first == last else []
        cover = max((newest_at.get(p, -1) for p in (span or range(first, last + 1))), default=-1)
        if first == last and first in unit_of:
            positions = unit_of[first]
            head = positions[0]
            if head in emitted_units:
                continue
            if first not in rebuilt:
                out.extend(rows_of.get(head, []))  # the unit's own rows, once
                emitted_units.add(head)
                mark(cover, False)
            elif any(p in hard for p in positions):
                # Never rebuilt: whole as Claude Code holds it, or (some of it
                # folded) the rest named for recall.
                emitted_units.add(head)
                if not in_fold & set(positions):
                    out.extend(rows_of.get(head, []))
                else:
                    rest = [view[p].node_id for p in positions if p not in in_fold]
                    out.append(_stand_in("user", rest))
                mark(cover, True)
            else:
                out.append(_checked(_built(message, view[last].node_id, keep_running), calls))
                mark(cover, True)
        elif folded(first, last, message):
            out.append(_built(message, view[last].node_id, keep_running))
            mark(cover, True)
        elif compacted(first, last, message) and first in hard:
            out.extend(rows_of.get(first) or [_stand_in(view[first].message.role,
                                                        [view[first].node_id])])
            mark(cover, True)
        elif compacted(first, last, message) or not rows_of.get(first):
            out.append(_checked(_built(message, view[last].node_id, keep_running), calls))
            mark(cover, compacted(first, last, message))
        else:
            out.extend(rows_of[first])
            mark(cover, False)
    take(len(view))
    mark(-1, False)
    # The long inputs of old calls are cut in the rows as they stand, whatever
    # the ladder did. Not in a tool group with a block only Claude Code holds
    # (an image, a tool_reference), nor in one with text in any of its rows:
    # those rows stay exactly Claude Code's own (see :func:`_cut_old_inputs`).
    guarded: set[Any] = set()
    for start, end in _group_spans(rows):
        group = rows[start:end]
        keys = ([use["tool_use_id"] for row in group for use in row["toolUses"]]
                + [f"result:{r['tool_use_id']}" for row in group for r in row.get("toolResults", [])])
        if any(row["text"] for row in group) or any(owners.get(key) in opaque for key in keys):
            guarded.update(use["tool_use_id"] for row in group for use in row["toolUses"])
    # What a re-seed on another worker gets must not depend on the cut: which
    # pinned rows are archived, whether a checkpoint is written and where it
    # ends are decided on ``whole``, the answer with every input as stored
    # (also the ones an earlier compaction cut, which Claude Code now posts
    # as its own rows). The cut only makes the text of those rows shorter.
    # Otherwise a pinned row the cut made room for stays in the answer, past
    # the end of the checkpoint and in no archive, and a re-seed loses it; or
    # a checkpoint is written where the stored path, which has every image,
    # was replayed before.
    fixed = {id(row) for _, row in unknown}
    stored = {block.id: block.input for node in nodes for block in node.message.content
              if isinstance(block, ToolUseBlock)}
    whole = _with_stored_inputs(out, stored, fixed)
    archived = len(dropped)
    _fit_pinned(whole, covers, shrunk, dropped, unknown, asked, target, None)
    gone = {id(row) for row in dropped[archived:]}
    out[:] = [row for row in out if id(row) not in gone]
    cut_chars = _cut_old_inputs(
        out,
        refs={key: nodes[k].node_id for key, k in owners.items() if at.get(k, tail) < tail},
        guarded=guarded, fixed=fixed,
        shown={use["tool_use_id"]: use["input"] for row in rows for use in row["toolUses"]},
    )
    _fit_report(out, unknown, target, report)
    if report is not None:
        report["input_tokens_cut"] = cut_chars // 4
    persons = [at[k] for k in _person_requests(nodes, host_turns) if k in at]
    opening = next((row for position, row in unknown if persons and _owner(persons, position) == persons[-1]), None)
    note = _note_row(dropped, notes, archive, opening, view[persons[-1]].node_id if persons else "")
    final = _alternate(([note] if note else []) + out)
    try:
        validate_rows(final, handles=False)
    except CompactionRefused as exc:
        raise CompactionRefused(f"answer: {exc}") from exc  # Fluid's own, not the CLI's rows
    # Answered whenever it would be with every input whole, with the same
    # archive and checkpoint (an earlier cut leaves less to save, and a
    # refusal here would drop both), and also when only the cut makes it
    # worth answering; that answer writes no checkpoint, as when refused.
    limit = AUTO_MAX_RETAINED if trigger == "auto" else 1 - MANUAL_MIN_SAVING
    as_whole = _retained(_with_stored_inputs(rows, stored, set()),
                         _alternate(([note] if note else []) + whole)) <= limit
    retained = _retained(rows, final)
    if not (retained <= limit or (as_whole and retained < 1)):
        raise NothingToCompact(
            f"no safe compaction saving: ~{_row_tokens(rows)} tokens would only become "
            f"~{_row_tokens(final)} ({retained:.0%} kept, at most {limit:.0%} allowed)")
    if checkpoint is not None:
        checkpoint.clear()
        if as_whole:
            made = _checkpoint(whole, covers, shrunk, note, nodes)
            checkpoint.update(_checkpoint(out, covers, shrunk, note, nodes) if made.get("rows") else made)
    return final


def _retained(posted: list[dict[str, Any]], final: list[dict[str, Any]]) -> float:
    """The share of ``posted`` that answering it with ``final`` keeps."""
    # Content only: a handle is how Claude Code names a row, not context.
    before, after = (len(json.dumps([{k: v for k, v in r.items() if k != "handle"} for r in side]))
                     for side in (posted, final))
    return after / before


def _with_stored_inputs(
    rows: list[dict[str, Any]], stored: dict[Any, Any], fixed: set[int],
) -> list[dict[str, Any]]:
    """``rows`` with every call's input as the stored call has it: the rows
    had no compaction cut an input. A row with nothing to restore, or whose
    ``id`` is in ``fixed``, is the same object."""
    whole = []
    for row in rows:
        uses = [use if id(row) in fixed or stored.get(use["tool_use_id"], use["input"]) == use["input"]
                else {**use, "input": stored[use["tool_use_id"]]} for use in row["toolUses"]]
        whole.append(row if all(a is b for a, b in zip(uses, row["toolUses"]))
                     else {**row, "toolUses": uses})
    return whole


def _row_tokens(rows: list[dict[str, Any]]) -> int:
    """chars/4 of the rows' content, the unit the target is in."""
    return len(json.dumps([{k: v for k, v in r.items() if k != "handle"} for r in rows],
                          ensure_ascii=False)) // 4


def _fit_pinned(
    out: list[dict[str, Any]], covers: list[int], shrunk: list[bool],
    dropped: list[dict[str, Any]], unknown: list[tuple[int, dict[str, Any]]],
    requests: list[int], target: int, report: dict[str, Any] | None,
) -> None:
    """Hold the answer to ``target`` by archiving pinned Claude Code rows.

    Pinning keeps the work in hand (a skill being followed, a command's
    expansion), counted by request, not by size: an 800k attachment or hook
    context that accumulated over a long autonomous request stayed whole and
    the answer kept far more than the target. Over the target, the pinned
    rows leave through the note (archived, so a ``HistoryExpand`` ref reads
    each back) in this order until the answer fits: the earlier pinned
    request's, then the newest request's, oldest first. The newest
    request's first row (the instruction or attachment set it opened with)
    stays unless it alone outweighs half the target. A tool group leaves
    whole or stays whole: mid-turn, the newest call and its result are
    Claude Code's rows before the store has the result, and archiving one
    without the other is an answer the mod refuses. Edits
    ``out``/``covers``/``shrunk``/``dropped`` in place.
    """
    total = _row_tokens(out)
    newest = requests[-1] if requests else None
    position_of = {id(row): position for position, row in unknown}
    pinned = [i for i, row in enumerate(out) if id(row) in position_of]
    if total > target and pinned:
        def owner(i: int) -> int | None:
            return _owner(requests, position_of[id(out[i])])

        unit_of = {i: (i,) for i in range(len(out))}
        for start, end in _group_spans(out):
            for i in range(start, end):
                unit_of[i] = tuple(range(start, end))
        earlier = [i for i in pinned if owner(i) != newest]
        current = [i for i in pinned if owner(i) == newest]
        held = set(unit_of[current[0]]) if current else set()
        leave: set[int] = set()

        def try_leave(i: int) -> int:
            """Archive ``i``'s whole unit when every row of it may leave."""
            members = unit_of[i]
            if leave.issuperset(members) or held & set(members) or not all(
                    id(out[k]) in position_of for k in members):
                return 0
            leave.update(members)
            return _row_tokens([out[k] for k in members])

        for i in earlier + current[1:]:
            if total <= target:
                break
            total -= try_leave(i)
        # A row that alone outweighs half the answer cannot be the work in
        # hand at this size: it leaves too, largest first, recallable.
        held = set()
        units = {unit_of[i] for i in pinned if i not in leave}
        for members in sorted(units, key=lambda m: -_row_tokens([out[k] for k in m])):
            if total <= target or _row_tokens([out[k] for k in members]) <= target // 2:
                break
            total -= try_leave(members[0])
        if leave:
            dropped.extend(out[i] for i in sorted(leave))
            keep = [i for i in range(len(out)) if i not in leave]
            out[:] = [out[i] for i in keep]
            covers[:] = [covers[i] for i in keep]
            shrunk[:] = [shrunk[i] for i in keep]
    _fit_report(out, unknown, target, report)


def _fit_report(
    out: list[dict[str, Any]], unknown: list[tuple[int, dict[str, Any]]],
    target: int, report: dict[str, Any] | None,
) -> None:
    """Say in ``report`` whether ``out`` meets ``target``, and what holds it over."""
    if report is not None:
        after = _row_tokens(out)
        report.update(target_tokens=target, after_tokens=after, met=after <= target)
        if after > target:
            claude_only = {id(row) for _, row in unknown}
            kinds = {"claude_code_rows": 0, "stored_kept": 0, "fluid_built": 0}
            for row in out:
                kind = ("claude_code_rows" if id(row) in claude_only
                        else "fluid_built" if "handle" not in row else "stored_kept")
                kinds[kind] += _row_tokens([row])
            report["contributors"] = kinds


def _checkpoint(
    out: list[dict[str, Any]], covers: list[int], shrunk: list[bool],
    note: dict[str, Any] | None, nodes: list[SessionNode],
) -> dict[str, Any]:
    """The compacted part of the answer, portable to another worker.

    ``{"through": node_id, "rows": [...]}``: rows (no handles; only text and
    tool blocks, as Fluid's own projection has them) that stand for the stored
    path up to and including ``through``. A re-seed elsewhere replays these
    rows and then the stored nodes after ``through`` instead of the whole
    history (#685). The cut is the last compacted row, moved later until no
    later row stands for an older stored node and no tool call is left open,
    so nothing is replayed twice and every call keeps its result. Empty when
    nothing was compacted; ``{"skipped": reason}`` when the rows would not
    validate or are larger than ``CHECKPOINT_MAX_CHARS`` (the caller says so:
    a re-seed elsewhere then starts from the full path, sized by its guard).
    """
    compacted_at = [i for i, flag in enumerate(shrunk) if flag]
    if not compacted_at:
        return {}
    cut = compacted_at[-1]
    through = max(covers[: cut + 1], default=-1)
    while True:
        later = [i for i in range(cut + 1, len(out)) if 0 <= covers[i] <= through]
        if later:
            cut = later[-1]
            through = max(covers[: cut + 1])
            continue
        open_calls: set[Any] = set()
        for row in out[: cut + 1]:
            open_calls |= _ids(row["toolUses"], "tool_use_id")
            open_calls -= _ids(row.get("toolResults", []), "tool_use_id")
        if not open_calls or cut + 1 >= len(out):
            break
        cut += 1
        through = max(through, covers[cut])
    if through < 0:
        return {}
    rows = [{k: v for k, v in row.items() if k != "handle"}
            for row in _alternate(([note] if note else []) + out[: cut + 1])]
    try:
        validate_rows(rows, handles=False)
    except CompactionRefused as exc:
        return {"skipped": f"rows do not validate ({exc})"}
    size = len(json.dumps(rows, ensure_ascii=False))
    if size > CHECKPOINT_MAX_CHARS:
        return {"skipped": f"{size} chars, over the {CHECKPOINT_MAX_CHARS} limit"}
    return {"through": nodes[through].node_id, "rows": rows}


def _content_text(content: Any) -> str:
    """A tool result's text as the mod's row projection has it."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(c.get("text", "")) for c in content
                       if isinstance(c, dict) and c.get("type") == "text")
    return ""


def frame_row(frame: dict[str, Any]) -> dict[str, Any] | None:
    """The row projection (:func:`project`) of a Claude Code ``user`` or
    ``assistant`` stream frame; None for any other frame."""
    role = frame.get("type")
    message = frame.get("message")
    if role not in ("user", "assistant") or not isinstance(message, dict):
        return None
    content = message.get("content")
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
    if not isinstance(blocks, list):
        return None
    row: dict[str, Any] = {"role": role, "text": "", "toolUses": []}
    results: list[dict[str, Any]] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text":
            row["text"] += str(block.get("text", ""))
        elif kind == "tool_use":
            row["toolUses"].append({"tool_use_id": block.get("id", ""), "tool": block.get("name", ""),
                                    "input": block.get("input") or {}})
        elif kind == "tool_result":
            results.append({"tool_use_id": block.get("tool_use_id", ""),
                            "text": _content_text(block.get("content")),
                            "isError": bool(block.get("is_error"))})
    if results:
        row["toolResults"] = results
    return row


class ReplayFilter:
    """Tells Claude Code's replay of compacted rows from new activity (#679).

    After a compaction Claude Code prints the conversation it now holds (the
    rows Fluid answered with, its own kept rows) as ordinary ``user`` and
    ``assistant`` frames with fresh uuids. Mapped like new frames, every old
    call and result was stored again as a new node and counted again as tool
    activity: one session held 3,923 tool uses for 1,265 distinct ids.

    A main-conversation frame is a replay when its uuid is a stored frame's,
    when every tool call (or result) it carries is one already recorded, or,
    in the window after a boundary applied an answer of this leg, when it is
    one of the rows of that answer. A tool id is unique in a conversation, so a frame
    made only of recorded ids is never fresh execution. The window closes at
    the next model call (``message_start``), a result, or any assistant frame
    that is not part of the answer. Nothing is filtered, or recorded, until
    the running CLI can compact: the leg seeds the whole stored path when it
    hands back a valid answer, or a compaction Claude Code's summarizer will
    take instead. Before that Claude Code has nothing to replay.
    The leg drops the filter with the CLI process it served: a fresh CLI has
    compacted nothing, so nothing it prints is a replay until it does.
    """

    def __init__(self) -> None:
        self.active = False
        self._calls: set[str] = set()
        self._results: set[str] = set()
        self._uuids: set[str] = set()
        self._expected: Counter[str] = Counter()

    def seed(self, nodes: list[SessionNode]) -> None:
        """Learn everything the stored path already holds; turns the filter on."""
        self.active = True
        for node in nodes:
            self.note(node.message)

    def note(self, message: Message) -> None:
        """Record a message the leg stored (its ids are no longer new). A no-op
        until :meth:`seed`, which reads the stored path whole."""
        if not self.active:
            return
        uuid = message.provider_meta.get("claude_uuid")
        if isinstance(uuid, str) and uuid:
            self._uuids.add(uuid)
        for block in message.content:
            if isinstance(block, ToolUseBlock) and block.id:
                self._calls.add(block.id)
            elif isinstance(block, ToolResultBlock) and block.tool_use_id:
                self._results.add(block.tool_use_id)

    def expect(self, rows: list[dict[str, Any]]) -> None:
        """The rows a compaction answered with: Claude Code may print them next."""
        self._expected = Counter(_signature(row) for row in rows)

    def close(self) -> None:
        self._expected.clear()

    def fresh_results(self, frame: dict[str, Any]) -> dict[str, Any]:
        """Strip stored results from a mixed frame before mapping and emitting."""
        if not self.active or frame.get("type") != "user" or frame.get("parent_tool_use_id"):
            return frame
        message = frame.get("message")
        blocks = message.get("content") if isinstance(message, dict) else None
        if not isinstance(blocks, list):
            return frame
        fresh = [b for b in blocks if not (
            isinstance(b, dict) and b.get("type") == "tool_result"
            and isinstance(b.get("tool_use_id"), str) and b["tool_use_id"] in self._results)]
        if len(fresh) == len(blocks):
            return frame
        return {**frame, "message": {**message, "content": fresh}}

    def is_replay(self, frame: dict[str, Any]) -> bool:
        """Whether ``frame`` re-emits history rather than reporting new work.

        Also closes the post-compaction window on a frame that ends it.
        """
        if not self.active or not isinstance(frame, dict):
            return False
        kind = frame.get("type")
        if kind == "result" or (kind == "stream_event" and isinstance(frame.get("event"), dict)
                                and frame["event"].get("type") == "message_start"):
            self.close()
            return False
        if kind not in ("user", "assistant") or frame.get("parent_tool_use_id"):
            return False
        row = frame_row(frame)
        if row is None:
            return False
        signature = _signature(row)
        expected = self._expected.get(signature, 0) > 0
        uuid = frame.get("uuid")
        calls = [use["tool_use_id"] for use in row["toolUses"]]
        results = [r["tool_use_id"] for r in row.get("toolResults", [])]
        known_ids = bool(calls or results) and all(c in self._calls for c in calls) and all(
            r in self._results for r in results)
        if expected or known_ids or (isinstance(uuid, str) and uuid in self._uuids):
            if expected:
                self._expected[signature] -= 1
            return True
        if kind == "assistant":
            self.close()  # new model output: the replay is over
        return False
