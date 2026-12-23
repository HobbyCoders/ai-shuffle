"""One disk wait shared by every write that is waiting for one.

A commit that waits for the disk holds a connection meanwhile, and a disk completes
a few dozen such waits per second. PostgreSQL writes one ordered log, so a single
flush makes everything committed before it durable: writes commit without waiting,
give their connection back, and then share the next flush. However many agents
write at once, each waits for at most the flush under way and the one after it.
"""
from __future__ import annotations

import threading
from typing import Any, Callable, Optional

import psycopg2


class _Flush:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.error: Optional[BaseException] = None
        self.result: Any = None


class SharedFlush:
    def __init__(self, flush: Callable[[], Any]) -> None:
        self._flush = flush
        self._running = threading.Lock()
        self._lock = threading.Lock()
        self._next: Optional[_Flush] = None  # not started: covers whoever joins it

    def wait(self) -> Any:
        """Return once everything the caller committed before this is on disk, with what the
        flush returned.

        Any failure means the caller's commit may or may not survive a crash, which
        is what a lost connection during COMMIT means, so it is reported as one.
        """
        with self._lock:
            mine = self._next
            leading = mine is None
            if mine is None:
                mine = self._next = _Flush()
        if leading:
            try:
                with self._running:
                    with self._lock:
                        self._next = None  # from here on it covers nobody new
                    mine.result = self._flush()
            except BaseException as exc:
                mine.error = exc
                if not isinstance(exc, Exception):
                    raise
            finally:
                mine.done.set()
        else:
            mine.done.wait()
        if mine.error is not None:
            raise psycopg2.OperationalError("commit was not confirmed on disk; outcome may be unknown") from mine.error
        return mine.result
