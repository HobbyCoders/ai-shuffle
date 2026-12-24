"""Which tool (MCP) servers at an address did not answer a moment ago.

A chat connects its servers before its first model call, so one that is not
running used to delay every new chat (about 2 s for a refused connection on
Windows, 30 s for a server that never answers). After such a failure the next
connects skip the server for a minute, then for up to five while it keeps
failing. A chat that skipped some connects anew once, at its first turn when
none of them is skipped any more (``session_pool.reconnect_option_names``).

Only that verdict is shared between chats, never a connection or a credential.
It is keyed by a hash of the whole connection config, headers included, so
changed settings are tried at once. It lives in this process only, and
``forget_all`` drops it when the owner saves server settings or refreshes the
tool list.

A server started as a local command is never skipped: starting it is the only
way to know. Neither is one that answered with an error (a sign-in it wants,
say).
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Iterator, Optional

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

    for leaf in _leaves(exc):
        if isinstance(leaf, httpx.ConnectError):
            return REFUSED
        if isinstance(leaf, (TimeoutError, httpx.TimeoutException)):
            return NO_ANSWER
        # The MCP SDK's own limit (``call_timeout``), when it is the shorter one.
        if getattr(getattr(leaf, "error", None), "code", None) == httpx.codes.REQUEST_TIMEOUT:
            return NO_ANSWER
    return None


def failure_reason(exc: BaseException) -> str:
    """Why a connect failed, in fixed words for the log and the model.

    Never the exception's own text: an HTTP error quotes the server's URL,
    which can carry a token, and a server chooses its own messages."""
    import httpx

    reason = unreachable_reason(exc)
    if reason is not None:
        return reason
    leaves = list(_leaves(exc))
    for leaf in leaves:
        if isinstance(leaf, httpx.HTTPStatusError):
            code = leaf.response.status_code
            what = "it wants a sign-in or refused the one it has" if code in (401, 403) else "it answered with an error"
            return f"{what} (HTTP {code})"
    return f"it failed to connect ({type(leaves[0]).__name__})"


def _leaves(exc: BaseException) -> Iterator[BaseException]:
    if isinstance(exc, BaseExceptionGroup):
        for inner in exc.exceptions:
            yield from _leaves(inner)
    else:
        yield exc


class UnreachableServers:
    """The memory. Its methods may be called from any thread."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._lock = threading.Lock()
        self._skips: dict[str, Skip] = {}
        self._reached: dict[str, float] = {}
        self._forgotten_at = float("-inf")

    def skip(self, key: Optional[str]) -> Optional[Skip]:
        """The verdict to act on now, or None when the server is to be tried."""
        with self._lock:
            found = self._skips.get(key) if key else None
            return found if found is not None and self.clock() < found.until else None

    def all_to_try(self, keys: Iterable[str]) -> bool:
        """Whether none of these skipped servers is to be skipped any more."""
        return all(self.skip(key) is None for key in keys)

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

    def _prune(self, now: float) -> None:
        for key in [k for k, s in self._skips.items() if now > s.until + FORGET_AFTER_S]:
            del self._skips[key]
        for key in [k for k, at in self._reached.items() if now > at + FORGET_AFTER_S]:
            del self._reached[key]


unreachable_servers = UnreachableServers()
