"""Which tool (MCP) servers at an address did not answer a moment ago.

A chat connects its servers before its first model call, so one that is not
running used to delay every new chat (about 2 s for a refused connection on
Windows, 30 s for a server that never answers). After such a failure the next
connects skip the server for a minute, then for up to five while it keeps
failing.

Only that verdict is shared between chats, never a connection or a credential.
It is keyed by a hash of the whole connection config, headers included, so
changed settings are tried at once. It lives in this process only, and
``forget_all`` drops it when the owner saves server settings or refreshes the
tool list.

A server started as a local command is never skipped: starting it is the only
way to know, and an idle chat must not start programs to find out. Neither is
one that answered with an error (a sign-in it wants, say).
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

FIRST_SKIP_S = 60.0
MAX_SKIP_S = 300.0
# A server that has not failed for this long after its skip ended starts over.
FORGET_AFTER_S = 600.0

REFUSED = "it refused the connection or could not be reached"
NO_ANSWER = "it did not answer in time"


@dataclass(frozen=True)
class Skip:
    reason: str
    until: float  # on the memory's clock
    failures: int


def server_key(config: Any) -> Optional[str]:
    """The key for a server reached by address, or None for any other config."""
    if not isinstance(config, dict) or config.get("transport") not in ("http", "streamable_http"):
        return None
    text = json.dumps(config, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def unreachable_reason(exc: BaseException) -> Optional[str]:
    """Why ``exc`` means nobody answered, or None for any other failure."""
    import httpx

    if isinstance(exc, BaseExceptionGroup):
        return next((why for e in exc.exceptions if (why := unreachable_reason(e))), None)
    if isinstance(exc, httpx.ConnectError):
        return REFUSED
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return NO_ANSWER
    return None


class UnreachableServers:
    """The memory. Its methods may be called from any thread."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._lock = threading.Lock()
        self._skips: dict[str, Skip] = {}
        self._reached: dict[str, float] = {}
        self._forgotten_at = float("-inf")
        self._checking: set[str] = set()

    def skip(self, key: Optional[str]) -> Optional[Skip]:
        """The verdict to act on now, or None when the server is to be tried."""
        with self._lock:
            found = self._skips.get(key) if key else None
            return found if found is not None and self.clock() < found.until else None

    def failed(self, key: str, reason: str, started: float) -> None:
        """An attempt that began at ``started`` got no answer."""
        with self._lock:
            now = self.clock()
            self._prune(now)
            if started <= max(self._reached.get(key, float("-inf")), self._forgotten_at):
                return  # older than a success or a reset: it says nothing about now
            last = self._skips.get(key)
            if last is not None and started < last.until:
                return  # began alongside the failure already counted
            failures = last.failures + 1 if last is not None else 1
            wait = min(FIRST_SKIP_S * 2 ** (failures - 1), MAX_SKIP_S)
            self._skips[key] = Skip(reason, now + wait, failures)

    def reached(self, key: str) -> None:
        with self._lock:
            now = self.clock()
            self._prune(now)
            self._skips.pop(key, None)
            self._reached[key] = now

    def forget_all(self) -> None:
        with self._lock:
            self._skips.clear()
            self._forgotten_at = self.clock()

    def begin_check(self, key: str) -> bool:
        """Claim the next background check, so waiting chats ask one at a time."""
        with self._lock:
            if key in self._checking:
                return False
            self._checking.add(key)
            return True

    def end_check(self, key: str) -> None:
        with self._lock:
            self._checking.discard(key)

    def _prune(self, now: float) -> None:
        for key in [k for k, s in self._skips.items() if now > s.until + FORGET_AFTER_S]:
            del self._skips[key]
        for key in [k for k, at in self._reached.items() if now > at + FORGET_AFTER_S]:
            del self._reached[key]


unreachable_servers = UnreachableServers()
