"""What a ``work`` duty's background run may do, named by what it allows.

Names never mention a connector's action ids, so the mail connector can be
swapped without renaming stored duties. This module is the one copy of the
vocabulary: the duty creation path validates against it and the permission
ceiling maps each name to tools.
"""

from __future__ import annotations

from typing import Any

# Name -> the plain words the owner's confirmation sentence uses.
CAPABILITIES: dict[str, str] = {
    "files": "use files in its own scratch folder",
    "web.search": "search the web",
    "web.fetch": "fetch web pages",
    "github.read": "read GitHub",
    "sessions.read": "read your chats",
    "usage.read": "check usage",
    "mail.read": "read mail",
    "mail.draft": "write drafts",
}

MAIL = frozenset({"mail.read", "mail.draft"})
# A fetched URL can carry mail text out of the run.
MAIL_WITH_FETCH = "A duty that reads or drafts mail cannot also fetch web pages"


def validate(names: Any) -> list[str]:
    """The sorted, de-duplicated capability list, or ValueError in plain words."""
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise ValueError("capabilities must be a list of names")
    unknown = sorted(set(names) - set(CAPABILITIES))
    if unknown:
        raise ValueError(
            "Unknown capabilities: " + ", ".join(unknown)
            + ". Use " + ", ".join(CAPABILITIES) + "."
        )
    chosen = set(names)
    if chosen & MAIL and "web.fetch" in chosen:
        raise ValueError(MAIL_WITH_FETCH)
    return sorted(chosen)


def describe(names: list[str]) -> str:
    """'read mail and write drafts' for the confirmation sentence."""
    words = [CAPABILITIES[name] for name in CAPABILITIES if name in names]
    if not words:
        return ""
    if len(words) == 1:
        return words[0]
    return ", ".join(words[:-1]) + " and " + words[-1]
