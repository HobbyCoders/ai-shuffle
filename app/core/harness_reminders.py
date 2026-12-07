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
from collections.abc import Mapping
from typing import Any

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
    # app.core.working_record.HEADER (turn_note): every live chat's title.
    "Owner working record (",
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


def strip_harness_reminders(text: Any) -> Any:
    """``text`` without harness reminder blocks (see the module rule).

    Non-strings are returned unchanged, so callers can pass message content of
    any shape. A string that held nothing but reminders becomes ``""``.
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
        if header is None:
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
    before it, see :func:`_fence_after`) is kept, unless it belongs to the run
    of whole reminder blocks that ends the text, which is where the harness
    appends its notes (so an unclosed fence the person typed cannot expose
    them). A block must close within its own segment. Whitespace is not
    normalised; :func:`sql_search_visible_text` returns exactly the same
    string.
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
    for i in range(1, len(parts)):
        part, close = parts[i], closes[i]
        if close != -1 and part.startswith(HARNESS_REMINDER_OPENERS) and (fence is None or trailing[i]):
            pieces.append(part[close + len(_CLOSE_LINE):])
            removed = True
        else:
            pieces.append(_SEGMENT + part)
        fence = _fence_after(fence, part)
    return "".join(pieces)[1:] if removed else text


def _sql_text(value: str) -> str:
    """``value`` as a PostgreSQL escape-string literal, ``%`` doubled for the
    ``%s`` parameter style the queries are executed with."""
    escaped = (value.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n")
               .replace("\r", "\\r").replace("\t", "\\t").replace("%", "%%"))
    return f"E'{escaped}'"


def sql_search_visible_text(expression: str) -> str:
    """SQL for :func:`search_visible_text` of the text ``expression``.

    Text without the opener tag (most rows) is returned as is; otherwise the
    text is split once into segments. Only segments holding a fence run are
    split into lines; the fence lines (few) are walked in order by a recursive
    query, the same state machine as :func:`_fence_after`.
    """
    e = f"({expression})"
    nl = _sql_text("\n")
    headers = "ARRAY[" + ", ".join(_sql_text(h) for h in HARNESS_REMINDER_OPENERS) + "]::text[]"
    segment, close, skip = _sql_text(_SEGMENT), _sql_text(_CLOSE_LINE + "\n"), len(_CLOSE_LINE)
    # The fence line ev.n opens a fence from a closed state / closes w's fence.
    opens = "(ev.ch = '~' OR ev.plain)"
    closes = "(ev.ch = w.ch AND ev.len >= w.len AND ev.blank)"
    return f"""CASE WHEN strpos({e}, {_sql_text(_OPEN)}) = 0 THEN {e} ELSE COALESCE((
        WITH RECURSIVE seg AS (
            SELECT p.ord, p.part, strpos(p.part || {nl}, {close}) AS close
            FROM unnest(string_to_array({nl} || {e}, {segment})) WITH ORDINALITY AS p(part, ord)
        ), ev AS (
            SELECT row_number() OVER (ORDER BY s.ord, l.lord) AS n, s.ord,
                left(m[1], 1) AS ch, length(m[1]) AS len,
                strpos(m[2], '`') = 0 AS plain, btrim(m[2], {_sql_text(" " + chr(9) + chr(13))}) = '' AS blank
            FROM seg s
            CROSS JOIN LATERAL unnest(string_to_array(s.part, {nl})) WITH ORDINALITY AS l(line, lord)
            CROSS JOIN LATERAL regexp_match(l.line, {_sql_text(_FENCE_LINE)}) AS m
            WHERE (strpos(s.part, '```') > 0 OR strpos(s.part, '~~~') > 0) AND m IS NOT NULL
        ), walk(n, ord, ch, len) AS (
            SELECT 0::bigint, 0::bigint, ''::text, 0
            UNION ALL
            SELECT ev.n, ev.ord,
                CASE WHEN w.len = 0 THEN CASE WHEN {opens} THEN ev.ch ELSE '' END
                     WHEN {closes} THEN '' ELSE w.ch END,
                CASE WHEN w.len = 0 THEN CASE WHEN {opens} THEN ev.len ELSE 0 END
                     WHEN {closes} THEN 0 ELSE w.len END
            FROM walk w JOIN ev ON ev.n = w.n + 1
        ), flagged AS (
            SELECT s.ord, s.part, s.close,
                s.close > 0 AND s.ord > 1 AND s.part ^@ ANY ({headers})
                AND ((SELECT w.len FROM walk w WHERE w.ord < s.ord ORDER BY w.n DESC LIMIT 1) = 0
                     OR bool_and(s.close > 0 AND btrim(substr(s.part, s.close + {skip}), {_sql_text(_BLANK)}) = '')
                        OVER (ORDER BY s.ord ROWS BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING)) AS removed
            FROM seg s
        )
        SELECT CASE WHEN bool_or(f.removed) THEN substr(string_agg(CASE
                WHEN f.removed THEN substr(f.part, f.close + {skip})
                WHEN f.ord = 1 THEN f.part ELSE {segment} || f.part END, '' ORDER BY f.ord), 2) END
        FROM flagged f
        ), {e}) END"""


def strip_harness_reminders_from_content(content: Any) -> Any:
    """Message ``content`` (a string or a list of blocks) with reminder blocks
    stripped from its text. Text blocks left empty are dropped; other blocks
    are untouched. Returns the original object when nothing changed."""
    if isinstance(content, str):
        return strip_harness_reminders(content)
    if not isinstance(content, list):
        return content
    out = []
    changed = False
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            new = strip_harness_reminders(text)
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
    new = strip_harness_reminders_from_content(content)
    if new is content:
        return entry
    out: dict[str, Any] = dict(entry)
    out["message"] = {**message, "content": new}
    return out
