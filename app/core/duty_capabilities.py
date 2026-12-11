"""The plain words for a ``work`` duty's capabilities, for the owner's sentence.

The vocabulary itself, and the rule that mail may not be combined with
``web.fetch``, live in ONE place: ``app.core.session_modes``
(``WORK_CAPABILITY_TOOLS`` and ``work_capabilities``), where the work-run
ceiling enforces them. This module only validates through that check and
words each name; a test keeps the two key sets equal.
"""

from __future__ import annotations

from typing import Any

from app.core.session_modes import WORK_CAPABILITY_TOOLS, work_capabilities

# Name -> the plain words the owner's confirmation sentence uses.
WORDS: dict[str, str] = {
    "files": "use files in its own scratch folder",
    "web.search": "search the web",
    "web.fetch": "fetch web pages",
    "github.read": "read GitHub",
    "sessions.read": "read your chats",
    "usage.read": "check usage",
    "mail.read": "read mail",
    "mail.draft": "write drafts",
    "calendar.read": "read your calendar",
    "drive.read": "read your Google Drive",
}

# The names, in the ceiling's order.
CAPABILITIES: tuple[str, ...] = tuple(WORK_CAPABILITY_TOOLS)


def validate(names: Any) -> list[str]:
    """The sorted, de-duplicated capability list, or the ceiling's ValueError."""
    if not isinstance(names, list):
        raise ValueError("Duty capabilities must be a list of capability names")
    return sorted(work_capabilities(names))


def describe(names: list[str]) -> str:
    """'read mail and write drafts' for the confirmation sentence."""
    words = [WORDS.get(name, name) for name in CAPABILITIES if name in names]
    if not words:
        return ""
    if len(words) == 1:
        return words[0]
    return ", ".join(words[:-1]) + " and " + words[-1]
