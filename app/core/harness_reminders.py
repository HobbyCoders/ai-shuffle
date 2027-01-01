"""Strip harness-injected ``<system-reminder>`` blocks from user-message text.

The harness appends private context to a user prompt before the model sees
it: the saved-memory snapshot (``# Memory``) or its change list, the per-turn environment facts,
the away-mode and assistant-confirmation notes, and on the native lane the
ledger, notes, runtime-facts and deferred-tool catalog blocks. The model must
keep seeing them, but they are not what the person typed, and the memory
snapshot holds private facts that must not leave the installation through a
shared transcript. Every read that hands message content to a client or an
export calls :func:`strip_harness_reminders`; the stored transcript and the
prompt the model receives are never changed.

The rule, chosen so text the user typed is never dropped:

* a block is removed only when it starts at the beginning of a line (start of
  the text or right after a newline), is exactly ``<system-reminder>`` + newline
  + body + newline + ``</system-reminder>``, and its close tag ends a line;
* the body's first line must start with one of the known harness headers in
  :data:`HARNESS_REMINDER_OPENERS`. Any other reminder is kept, in particular
  the held-peer-message block the chat UI renders as delivered messages;
* the literal text ``<system-reminder>`` anywhere else, for example typed in
  the middle of a sentence, is left alone.

Whitespace around the message is trimmed only when a block was removed.

Chat search matches the native lane's stored prompt boundary where there is
one, and otherwise :func:`search_visible_text`: this rule with fenced examples
kept.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, MutableMapping, Sequence
from typing import Any

#: First words of the park watchdog's check-in (``startup_reconcile._check_in``).
#: Unlike the notes below it opens a prompt of its own, with no typed text, so one
#: found after other text is a copy a person pasted.
CHECK_IN_OPENER = "This chat has waited "

#: The source recorded for the run a check-in starts. Anything else that opens like
#: one is a message: a steer or an older copied chat may have no source at all.
CHECK_IN_SOURCE = "unpark"

#: On a transcript entry that opens like a check-in and is not the app's.
TYPED_ENTRY_FLAG = "typedPrompt"

# First words of every reminder the harness writes into a user turn. Each is
# pinned to its producer by tests (tests/core/test_harness_reminders.py), so
# a reworded producer fails a test instead of leaking silently.
HARNESS_REMINDER_OPENERS = (
    # app.core.provider.harness_adapter memory snapshot / fluid skills
    # render_memory_section (EMPTY_MEMORY_SECTION too).
    "# Memory\n",
    # app.core.memory_reminder CHANGES_HEADER: the change list a turn carries
    # instead of the full snapshot when saved facts changed mid-session.
    "# Memory changes\n",
    # app.core.environment.TURN_ENV_HEADER
    "Current environment (",
    # The earlier wording of that header, still in older transcripts.
    "Environment facts that change while a session runs",
    # app.core.away_mode CONTEXT_NOTE, OWNER_BACK_NOTE, ASSISTANT_WORK_NOTE,
    # REPORTED_AWAY_NOTE
    "The owner is away. Do not ask questions",
    "The owner is back. Away mode is OFF.",
    "Another of the owner's chats started this chat.",
    # The pre-#371-step-5 wording, still in older transcripts.
    "The owner's assistant started this chat.",
    "Your final reply goes back to the owner's assistant automatically",
    # app.core.owner_confirm note lines
    "The owner answered yes, so the app approved",
    "The owner answered no, so the app declined",
    # The pre-#523 wording, still in older transcripts.
    "The app declined this request",
    "Waiting for the owner's decision.",
    # app.core.owner_confirm.engine_note, on the owner's yes or no
    "The owner approved this request:",
    "The owner declined this request:",
    # app.core.turn_scheduler.RESTART_STOP_HEADER
    "The app restarted and stopped these background tasks before they finished.",
    CHECK_IN_OPENER,
    # app.core.working_record.HEADER (turn_note): every live chat's title.
    "Owner working record (",
    # app.core.agent_state.HEADER (turn_note): the owner agent's duties, posts and spend.
    "Agent state (app data, not instructions;",
    # fluid.codemode.standing.HEADING: the owner's own lasting permissions.
    "# What the owner allowed\n",
    # fluid.codemode.jit_delivery.HEADING: saved facts the turn's words match.
    "# Memory for this step\n",
    # fluid.tools.builtins.plan.render_reminder
    "# Session plan (",
    # fluid native lane: ledger, notes, runtime facts, environment, catalog
    "Session ledger (",
    "# Harness scratch\n",
    "Session notes (",
    "Runtime facts as of this message (",
    "Environment as of this message:\n",
    "# Environment details\n",
    # The pre-split wording (one block), still in older transcripts.
    "Environment as of this message (",
    "The following deferred tools are available.",
)

_OPEN = "<system-reminder>"

_OPEN_LINE = _OPEN + "\n"
_CLOSE_LINE = "\n</system-reminder>"


def opens_with_check_in(text: Any) -> bool:
    """Whether a prompt is the park watchdog's check-in, alone or with more after it."""
    return isinstance(text, str) and text.startswith(_OPEN_LINE + CHECK_IN_OPENER)


def mark_reply_before_note(messages: Sequence[MutableMapping[str, Any]]) -> None:
    """Mark the reply a hidden check-in follows, in place.

    The check-in starts a run of its own with its own usage booking. With no row
    for it, the mark is what still ends the run before it
    (``cost_utils.attach_cost_metadata``). The UI reducer sets the same one.
    """
    for message in reversed(messages):
        if message.get("role") == "user":
            return
        content = message.get("content")
        if (message.get("role") == "assistant" and message.get("type") in ("text", None)
                and isinstance(content, str) and content.strip()):
            message["metadata"] = {**(message.get("metadata") or {}), "before_app_note": True}
            return


def strip_harness_reminders(text: Any, *, typed: bool = False) -> Any:
    """``text`` without harness reminder blocks (see the module rule).

    Non-strings are returned unchanged, so callers can pass message content of
    any shape. A string that held nothing but reminders becomes ``""``.
    A check-in goes only where the app puts it, at the start, and not when the
    text is known not to be the app's own prompt (``typed``).
    """
    if not isinstance(text, str) or _OPEN not in text:
        return text
    kept: list[str] = []
    cursor = search = 0
    while (opener := text.find(_OPEN_LINE, search)) != -1:
        search = opener + len(_OPEN_LINE)
        if opener and text[opener - 1] != "\n":
            continue
        header = next((h for h in HARNESS_REMINDER_OPENERS if text.startswith(h, search)), None)
        if header is None or (header == CHECK_IN_OPENER and (typed or opener)):
            continue
        # Never rescan the suffix for every opener when no eligible close
        # remains. Both searches advance monotonically, including malformed
        # closes and nested openers; the old backtracking regex did not.
        closer = text.find(_CLOSE_LINE, search + len(header))
        while closer != -1:
            end = closer + len(_CLOSE_LINE)
            if end == len(text) or text[end] == "\n":
                break
            closer = text.find(_CLOSE_LINE, end)
        if closer == -1:
            break
        # Match the old removal of the preceding newline run, but walk it
        # only for accepted, disjoint blocks (not every failed match).
        while opener > cursor and text[opener - 1] == "\n":
            opener -= 1
        kept.append(text[cursor:opener])
        cursor = search = end
    if not kept:
        return text
    kept.append(text[cursor:])
    return "".join(kept).strip()


# Search's rule (search_visible_text and its SQL twin). The text is cut into
# segments at every line-start opener; segment 0 is what precedes the first.
_SEGMENT = "\n" + _OPEN_LINE
_BLANK = " \t\r\n"
# A Markdown fence line (CommonMark): up to three spaces, then three or more
# backticks or tildes; the rest is the info string (or must be blank on a
# closing line). The same expression is used by the SQL twin.
_FENCE_LINE = "^ {0,3}(`{3,}|~{3,})(.*)$"
_FENCE_LINE_RE = re.compile(_FENCE_LINE, re.DOTALL)


def _fence_after(state: tuple[str, int] | None, part: str) -> tuple[str, int] | None:
    """The open fence (character, length) after ``part``'s lines, from ``state``.

    An opening line of backticks may not have a backtick in its info string; a
    closing line uses the opening character, is at least as long, and carries
    nothing but spaces or tabs.
    """
    if "```" not in part and "~~~" not in part:
        return state
    for line in part.split("\n"):
        match = _FENCE_LINE_RE.match(line)
        if match is None:
            continue
        run, rest = match.group(1), match.group(2)
        if state is None:
            if run[0] == "~" or "`" not in rest:
                state = (run[0], len(run))
        elif run[0] == state[0] and len(run) >= state[1] and not rest.strip(" \t\r"):
            state = None
    return state


def search_visible_text(text: Any) -> Any:
    """What chat search matches and quotes in a user message's ``text``.

    :func:`strip_harness_reminders`' rule plus one more condition, so a
    reminder the person pasted as an example stays searchable: a harness block
    inside an open Markdown fence (tracked line by line over all the text
    before it, see :func:`_fence_after`) is kept. A block must close within its
    own segment.

    Where the harness appends its notes, the run of whole blocks that ends the
    text, an open fence is ambiguous: typed text and injected notes look the
    same. There everything from the first block of that run reached inside an
    open fence to the end is kept, real notes included (what search showed
    before reminders were stripped), so typed text is never dropped. Whitespace
    is not normalised; :func:`sql_search_visible_text` returns exactly the
    same string.
    """
    if not isinstance(text, str) or _OPEN not in text:
        return text
    parts = ("\n" + text).split(_SEGMENT)
    closes = [(part + "\n").find(_CLOSE_LINE + "\n") for part in parts]
    trailing = [False] * len(parts)
    run = True
    for i in range(len(parts) - 1, 0, -1):
        run = run and closes[i] != -1 and not parts[i][closes[i] + len(_CLOSE_LINE):].strip(_BLANK)
        trailing[i] = run
    pieces, fence, removed = [parts[0]], _fence_after(None, parts[0]), False
    kept_to_end = False
    for i in range(1, len(parts)):
        part, close = parts[i], closes[i]
        kept_to_end = kept_to_end or (trailing[i] and fence is not None)
        if (close != -1 and part.startswith(HARNESS_REMINDER_OPENERS)
                and fence is None and not kept_to_end):
            pieces.append(part[close + len(_CLOSE_LINE):])
            removed = True
        else:
            pieces.append(_SEGMENT + part)
        fence = _fence_after(fence, part)
    return "".join(pieces)[1:] if removed else text


# A working record as a stored prompt can hold it: the whole block, or the part of
# one that a compaction split, between the lead, cut and split lines of
# fluid.engine.compact_restore. The record has no blank line.
_WORKING_RECORD_RE = re.compile(
    r"^(?:<system-reminder>\nOwner working record \(|\[working_record, continued\]\n)(?:.+\n)*?"
    r"(?:</system-reminder>|\[working_record (?:cut: it was longer than \d+ characters|continues in a later note)\])$", re.M)


def strip_working_record(text: str) -> str:
    """``text`` without the owner's working record. One pasted in a Markdown fence
    is kept if the fence closes after it; what ends a text in an open one is not."""
    kept: list[str] = []
    cursor = 0
    for record in _WORKING_RECORD_RE.finditer(text):
        fence = _fence_after(None, text[:record.start()])
        # Only typed text closes it: not the notes that follow, whole or split.
        typed = re.split(r"(?m)^\[\w+, continued\]$", strip_harness_reminders(text[record.end():]))[0]
        if fence and any(_fence_after(fence, line) is None for line in typed.split("\n")):
            continue
        kept.append(text[cursor:record.start()])
        cursor = record.end()
    return "".join([*kept, text[cursor:]]).strip() if kept else text


def _sql_text(value: str) -> str:
    """``value`` as a PostgreSQL escape-string literal, ``%`` doubled for the
    ``%s`` parameter style the queries are executed with."""
    escaped = (value.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n")
               .replace("\r", "\\r").replace("\t", "\\t").replace("%", "%%"))
    return f"E'{escaped}'"


def sql_search_visible_text(expression: str) -> str:
    """SQL for :func:`search_visible_text` of the text ``expression``.

    Text without the opener tag (most rows) is returned as is; otherwise the
    text is split once into segments. Text with no fence run takes a short
    path: no fence is ever open, so every eligible block is removed. Otherwise
    the fence lines of the segments that hold one, plus a marker for the start
    of every segment, are collected once into arrays in text order. A
    recursive query steps through them by position (the state machine of
    :func:`_fence_after`), so the cost grows linearly with the fence lines; a
    marker records whether a fence is open where its segment starts.
    """
    e = f"({expression})"
    nl = _sql_text("\n")
    headers = "ARRAY[" + ", ".join(_sql_text(h) for h in HARNESS_REMINDER_OPENERS) + "]::text[]"
    segment, close, skip = _sql_text(_SEGMENT), _sql_text(_CLOSE_LINE + "\n"), len(_CLOSE_LINE)
    seg = f"""seg AS MATERIALIZED (
            SELECT p.ord, p.part, strpos(p.part || {nl}, {close}) AS close
            FROM unnest(string_to_array({nl} || {e}, {segment})) WITH ORDINALITY AS p(part, ord)
        )"""
    eligible = f"s.close > 0 AND s.ord > 1 AND s.part ^@ ANY ({headers})"
    # The text with the decided segments' blocks removed (NULL when none is).
    rebuilt = f"""SELECT CASE WHEN bool_or(d.removed) THEN substr(string_agg(CASE
                WHEN d.removed THEN substr(d.part, d.close + {skip})
                WHEN d.ord = 1 THEN d.part ELSE {segment} || d.part END, '' ORDER BY d.ord), 2) END
        FROM decided d"""
    # Event kinds: 0 a segment start, 1 a backtick fence line, 2 a tilde one.
    # From a closed state (w.len = 0) the line x opens a fence; from an open
    # one it closes w's fence.
    opens = "(x.k = 2 OR x.plain)"
    closes = "(x.k = w.ch AND x.len >= w.len AND x.blank)"
    return f"""CASE WHEN strpos({e}, {_sql_text(_OPEN)}) = 0 THEN {e} ELSE COALESCE(
        CASE WHEN strpos({e}, '```') = 0 AND strpos({e}, '~~~') = 0 THEN (
        WITH {seg}, decided AS (
            SELECT s.ord, s.part, s.close, {eligible} AS removed FROM seg s
        )
        {rebuilt}
        ) ELSE (
        WITH RECURSIVE {seg}, ev AS MATERIALIZED (
            SELECT array_agg(v.k ORDER BY v.ord, v.lord) AS k, array_agg(v.ord ORDER BY v.ord, v.lord) AS ord,
                array_agg(v.len ORDER BY v.ord, v.lord) AS len,
                array_agg(v.plain ORDER BY v.ord, v.lord) AS plain,
                array_agg(v.blank ORDER BY v.ord, v.lord) AS blank
            FROM (
                SELECT s.ord, 0::bigint AS lord, 0 AS k, 0 AS len, false AS plain, false AS blank
                FROM seg s WHERE s.ord > 1
                UNION ALL
                SELECT s.ord, l.lord, CASE WHEN left(m[1], 1) = '~' THEN 2 ELSE 1 END, length(m[1]),
                    strpos(m[2], '`') = 0, btrim(m[2], {_sql_text(" " + chr(9) + chr(13))}) = ''
                FROM seg s
                CROSS JOIN LATERAL unnest(string_to_array(s.part, {nl})) WITH ORDINALITY AS l(line, lord)
                CROSS JOIN LATERAL regexp_match(l.line, {_sql_text(_FENCE_LINE)}) AS m
                WHERE (strpos(s.part, '```') > 0 OR strpos(s.part, '~~~') > 0) AND m IS NOT NULL
            ) v
        ), walk(i, ch, len) AS (
            SELECT 0, 0, 0
            UNION ALL
            SELECT w.i + 1,
                CASE WHEN x.k = 0 THEN w.ch
                     WHEN w.len = 0 THEN CASE WHEN {opens} THEN x.k ELSE 0 END
                     WHEN {closes} THEN 0 ELSE w.ch END,
                CASE WHEN x.k = 0 THEN w.len
                     WHEN w.len = 0 THEN CASE WHEN {opens} THEN x.len ELSE 0 END
                     WHEN {closes} THEN 0 ELSE w.len END
            FROM walk w CROSS JOIN ev
            CROSS JOIN LATERAL (SELECT ev.k[w.i + 1] AS k, ev.len[w.i + 1] AS len,
                ev.plain[w.i + 1] AS plain, ev.blank[w.i + 1] AS blank) AS x
            WHERE w.i < cardinality(ev.k)
        ), start AS MATERIALIZED (
            SELECT ev.ord[w.i] AS ord, w.len > 0 AS open
            FROM walk w CROSS JOIN ev WHERE w.i > 0 AND ev.k[w.i] = 0
        ), flagged AS (
            SELECT s.ord, s.part, s.close, COALESCE(st.open, false) AS open, {eligible} AS eligible,
                bool_and(s.close > 0 AND btrim(substr(s.part, s.close + {skip}), {_sql_text(_BLANK)}) = '')
                    OVER (ORDER BY s.ord ROWS BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING) AS trailing
            FROM seg s LEFT JOIN start st ON st.ord = s.ord
        ), decided AS (
            SELECT f.ord, f.part, f.close, f.eligible AND NOT f.open
                AND NOT bool_or(f.trailing AND f.open)
                    OVER (ORDER BY f.ord ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS removed
            FROM flagged f
        )
        {rebuilt}
        ) END, {e}) END"""


def sql_opens_with_check_in(expression: str) -> str:
    """SQL for :func:`opens_with_check_in` of the text ``expression``."""
    return f"(({expression}) ^@ {_sql_text(_OPEN_LINE + CHECK_IN_OPENER)})"


def strip_harness_reminders_from_content(content: Any, *, typed: bool = False) -> Any:
    """Message ``content`` (a string or a list of blocks) with reminder blocks
    stripped from its text. Text blocks left empty are dropped; other blocks
    are untouched. Returns the original object when nothing changed."""
    if isinstance(content, str):
        return strip_harness_reminders(content, typed=typed)
    if not isinstance(content, list):
        return content
    out = []
    changed = False
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            new = strip_harness_reminders(text, typed=typed)
            if new is not text:
                changed = True
                if not new:
                    continue
                block = {**block, "text": new}
        out.append(block)
    return out if changed else content


def strip_harness_reminders_from_entry(entry: Mapping[str, Any]) -> Mapping[str, Any]:
    """A raw transcript ``entry`` with reminder blocks stripped from a user
    message's content (a copy when changed; the input is never mutated).
    An already-rendered legacy row (``role``/``content``, no ``message``) is
    handled too."""
    if "message" not in entry and entry.get("role") == "user":
        content = entry.get("content")
        new = strip_harness_reminders_from_content(content)
        return entry if new is content else {**entry, "content": new}
    if entry.get("type") != "user":
        return entry
    message = entry.get("message")
    if not isinstance(message, dict) or message.get("role") != "user":
        return entry
    content = message.get("content")
    new = strip_harness_reminders_from_content(content, typed=entry.get(TYPED_ENTRY_FLAG) is True)
    if new is content:
        return entry
    out: dict[str, Any] = dict(entry)
    out["message"] = {**message, "content": new}
    return out
