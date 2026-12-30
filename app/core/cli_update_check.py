"""Update checks for the two delegated CLIs: Claude Code and Antigravity.

A worker asks each vendor once per start which version is current and keeps
the answer in memory for the update button (provider_updates.py). Nothing here downloads,
installs or removes anything: that happens only when the owner asks for it,
in Settings > Providers or outside the app.
"""
from __future__ import annotations

import os
import re
import threading
import time
from typing import Any, Dict, List, Optional

CLAUDE = "claude"
ANTIGRAVITY = "antigravity"
NAMES = {CLAUDE: "Claude Code", ANTIGRAVITY: "Antigravity"}
# One switch per provider and per worker; on until the owner turns it off.
_SETTINGS = {CLAUDE: "claude_cli_update_check", ANTIGRAVITY: "antigravity_cli_update_check"}
_lock = threading.Lock()
_found: Dict[str, Dict[str, Any]] = {}
# Vendors being asked now: {provider: when to stop believing it}.
_asking: Dict[str, float] = {}
ASKING_SECONDS = 60
# Checks that ended, so a reader can tell whether it has seen the latest answer.
_answers = 0


def _key(provider: str) -> str:
    from app.core.config import settings
    return _SETTINGS[provider] + ":" + settings.effective_instance_id


def enabled(provider: str) -> bool:
    from app.db import database
    return database.get_system_setting(_key(provider)) != "0"


def set_enabled(provider: str, value: bool) -> None:
    from app.db import database
    # Under the lock record() reads the switch under: a check still waiting on
    # the vendor when the owner switches it off cannot publish afterwards.
    with _lock:
        database.set_system_setting(_key(provider), "1" if value else "0")
        if not value:
            _found.pop(provider, None)


def suppressed() -> bool:
    """The test suite and the dev loop, whose CLIs are scripted, ask no vendor."""
    if os.environ.get("TESTING") == "1":
        return True
    from app.core.claude_api_models import dev_base_url
    return dev_base_url() is not None


def version_key(text: Optional[str]) -> Optional[tuple]:
    """``1.5.7`` → ``(1, 5, 7)``; None when the text is not a plain dotted version
    (``1.5.7-rc1`` included: such versions compare by equality only)."""
    match = re.fullmatch(r"\d+(?:\.\d+)*", (text or "").strip())
    return tuple(int(part) for part in match.group(0).split(".")) if match else None


def is_current(installed: Optional[str], latest: str) -> bool:
    """Whether ``installed`` is ``latest`` or newer."""
    if not installed:
        return False
    if installed == latest:
        return True
    have, want = version_key(installed), version_key(latest)
    return have is not None and want is not None and have >= want


def record(provider: str, installed: Optional[str], latest: Optional[str]) -> bool:
    """Remember what a check found. True when ``latest`` is newer than
    ``installed`` and the check is still switched on.

    A version that cannot be compared (an unknown install, a pre-release tag)
    is never reported as an update. Does a settings read: call it off the
    event loop.
    """
    newer = bool(installed and latest and version_key(installed) and version_key(latest)
                 and not is_current(installed, latest))
    with _lock:
        # The owner may have switched the check off while it was asking.
        newer = newer and enabled(provider)
        if newer:
            _found[provider] = {"installed_version": installed, "latest_version": latest,
                                "checked_at": time.time()}
        else:
            _found.pop(provider, None)
    return newer


def forget(provider: str) -> None:
    """After an install, update or removal the last answer no longer applies."""
    with _lock:
        _found.pop(provider, None)


def latest_version(provider: str, installed: Optional[str] = None) -> Optional[str]:
    """The newer version the last check found, or None.

    With ``installed``, an answer that version has caught up with (the CLI
    updated itself, or was updated outside the app) is dropped.
    """
    with _lock:
        found = _found.get(provider)
        if not found:
            return None
        if installed and is_current(installed, found["latest_version"]):
            del _found[provider]
            return None
        return found["latest_version"]


def begin(provider: str) -> None:
    """A check of ``provider`` started; ``end`` follows whatever it answers."""
    with _lock:
        _asking[provider] = time.monotonic() + ASKING_SECONDS


def end(provider: str) -> None:
    global _answers
    with _lock:
        _asking.pop(provider, None)
        _answers += 1


def answers() -> int:
    with _lock:
        return _answers


def checking() -> bool:
    """Whether a vendor is still being asked, so "no update" is not known yet."""
    with _lock:
        return any(until > time.monotonic() for until in _asking.values())


def pending() -> bool:
    """Whether any check has an answer worth reading. Never touches a CLI."""
    with _lock:
        return bool(_found)


def checked_at(provider: str) -> float:
    """When the check that found ``provider``'s update ran; 0 without one."""
    with _lock:
        return _found.get(provider, {}).get("checked_at", 0.0)


def available() -> List[Dict[str, Any]]:
    """The updates to tell the owner about, for the update button."""
    with _lock:
        found = {provider: dict(entry) for provider, entry in _found.items()}
    updates = []
    for provider in (CLAUDE, ANTIGRAVITY):
        entry = found.get(provider)
        if not entry:
            continue
        if provider == CLAUDE:
            # The CLI may have updated itself since the check; its probe is cached.
            from app.core import claude_cli_status
            installed = claude_cli_status.get_status().cli_version
            if not installed or latest_version(provider, installed) is None:
                continue
            entry["installed_version"] = installed
        updates.append({"provider": provider, "name": NAMES[provider],
                        "installed_version": entry["installed_version"],
                        "latest_version": entry["latest_version"]})
    return updates
