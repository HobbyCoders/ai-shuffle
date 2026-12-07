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
"""

from __future__ import annotations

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


def _regex_literal(text: str) -> str:
    """``text`` as a PostgreSQL ARE literal: every other character escaped."""
    return "".join(ch if ch.isalnum() or ch in " \n" else "\\" + ch for ch in text)


# The module rule as one PostgreSQL ARE: the first quantifier is lazy, so the
# whole expression is (each block ends at its first line-ending close).
_SQL_PATTERN = (
    "(?:^|\n)" + _regex_literal(_OPEN_LINE)
    + "(?:" + "|".join(_regex_literal(h) for h in HARNESS_REMINDER_OPENERS) + ")"
    + ".*?" + _regex_literal(_CLOSE_LINE) + "(?=\n|$)"
)


def sql_strip_harness_reminders(expression: str) -> str:
    """SQL for the text ``expression`` with harness reminder blocks removed.

    For search, which matches stored transcripts in SQL: a block is replaced
    by a space under the same rule as :func:`strip_harness_reminders`, so a
    query cannot match (or quote) what the harness appended. ``%`` is doubled
    for the ``%s`` parameter style the queries are executed with.
    """
    pattern = _SQL_PATTERN.replace("%", "%%")
    return f"regexp_replace({expression}, $hr${pattern}$hr$, ' ', 'g')"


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
