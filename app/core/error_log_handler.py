"""
Root-logger handler that funnels backend ERROR+ logs into the durable
``error_log`` table (see ``app/db/error_logs.py``).

Attached once at startup (``app/main.py`` lifespan, after the DB pool is up) via
``install_error_log_handler``. Every ``logger.error(...)`` /
``logger.exception(...)`` — including the global unhandled-exception handler —
then lands in the same store the ``GetAppErrors`` MCP tool and the admin UI read
from, with no scattered explicit calls.

Capture level
-------------
ERROR and above are always persisted. WARNING is captured too by default
(``ERROR_LOG_CAPTURE_WARNINGS=false`` turns it off), because ERROR-only capture
made whole classes of failure invisible to the one tool an agent has for
looking: the provider credit pollers logged their HTTP failures at warning and
debug, so an agent chasing a silent 403 got ``{"errors": [], "count": 0}`` from
``GetAppErrors`` and concluded nothing was wrong. Warnings do NOT change what
that tool returns by default — it still asks for ERROR+ unless the caller passes
``min_level: "WARNING"`` — they are simply there to be asked for.

The warning population is bounded rather than unbounded: repeats inside the
dedupe window collapse onto one row (``app.db.error_logs``; keyed on the call
site and message template, see ``_group_key``), and pruning trims
warnings to their own smaller ceiling BEFORE the table-wide trim, so a chatty
warning can never evict the errors this table exists for.

Guards (all essential):
- Records from ``app.db*`` loggers are skipped — a DB error logging into the DB
  would risk a feedback loop.
- A thread-local re-entrancy flag stops anything logged *inside* record_error
  from recursing.
- ``emit()`` never raises; logging must never break the app.
"""

from __future__ import annotations

import copy
import logging
import logging.handlers
import numbers
import queue
import re
import threading
from collections.abc import Mapping

logger = logging.getLogger(__name__)

_local = threading.local()
_formatter = logging.Formatter()

# Module-level singleton so install/uninstall are idempotent.
_handler: "_QueuedErrorLogHandler | None" = None

# Conservative marker for the SDK reader-task fatal we most need forensics on.
_FATAL_READER_MARKER = "Fatal error in message reader"


def _fatal_stderr_tail(session_id: str) -> "str | None":
    """Return the pooled subprocess's captured stderr tail for ``session_id``.

    Used to enrich a "Fatal error in message reader" error_log row with the
    real CLI output the SDK's ProcessError never carries. Best-effort and never
    raises: pool import is deferred (avoid an import cycle) and every lookup is
    guarded, so a missing session / empty ring simply yields None.
    """
    try:
        # Deferred import: session_pool imports the provider stack; importing it
        # at module load could form a cycle with the logging bootstrap.
        # Read the module-level singleton directly rather than get_session_pool()
        # so a logging emit never *creates* a pool as a side effect.
        from app.core import session_pool as _sp

        pool = _sp._session_pool
        if pool is None:
            return None
        state = pool.peek(session_id)  # non-mutating (no LRU promote)
        if state is None:
            return None
        lines = getattr(state, "cli_stderr_lines", None)
        if not lines:
            return None
        tail = [ln.strip() for ln in list(lines) if ln and ln.strip()]
        if not tail:
            return None
        return "\n".join(tail)
    except Exception:  # noqa: BLE001 — enrichment must never break emit
        return None


def _capture_level() -> int:
    """Lowest level persisted to ``error_log``.

    WARNING unless ``ERROR_LOG_CAPTURE_WARNINGS=false``. Read through a
    function (not a constant) so a test — or an operator flipping the setting —
    does not have to reinstall the handler.
    """
    try:
        from app.core.config import settings

        if getattr(settings, "error_log_capture_warnings", True):
            return logging.WARNING
    except Exception:  # noqa: BLE001 — logging must not depend on config load
        pass
    return logging.ERROR


# Longest piece of text (template or argument) that counts towards the key.
_KEY_TEXT_CAP = 256
_DIGITS = re.compile(r"\d+")


def _key_text(value: object) -> str:
    """Text that names a cause, with its counts and sizes masked: "host low
    on memory: 812MB available" and "...640MB..." are one cause."""
    return _DIGITS.sub("#", str(value)[:_KEY_TEXT_CAP])


def _group_key(record: logging.LogRecord) -> str:
    """What makes two records "the same warning": where and how it was logged.

    The logger, level, module and line and the message TEMPLATE
    (``record.msg`` before its arguments are filled in), plus one of:
    - ``extra={"error_log_group": ...}`` when the call site names its own
      group (the access log groups by route and status);
    - for a record with a traceback, the exception type and the frame it was
      raised in, not its message: the global handler logs every unhandled
      exception from one line, and the same fault on another id is one fault;
    - otherwise the text arguments (numbers are measurements, text names the
      cause: which admission guard refused, which session is streaming).
    Digits in text are masked and each piece is capped, so ids and sizes
    embedded in a cause still group.

    ``prepare`` computes this on the producer side, where the arguments
    still exist; the persistence thread only sees the formatted message.
    """
    key = getattr(record, "error_log_key", None)
    if key is not None:
        return key
    exc_type, _exc, tb = record.exc_info or (None, None, None)
    group = getattr(record, "error_log_group", None)
    if group:
        identity = [str(group)]
    elif tb is not None:
        while tb.tb_next is not None:
            tb = tb.tb_next
        code = tb.tb_frame.f_code
        identity = [tb.tb_frame.f_globals.get("__name__", ""), code.co_name, str(tb.tb_lineno)]
    else:
        args = record.args
        if isinstance(args, Mapping):
            args = [args[k] for k in sorted(args, key=str)]
        identity = [_key_text(a) for a in (args or ())
                    if isinstance(a, bool) or not isinstance(a, numbers.Number)]
    return "\x1f".join((
        record.name,
        record.levelname,
        record.module,
        str(record.lineno),
        _key_text(record.msg),
        f"{exc_type.__module__}.{exc_type.__qualname__}" if exc_type else "",
        *identity,
    ))


class ErrorLogDBHandler(logging.Handler):
    """Persist WARNING+ (configurable; ERROR+ always) records to ``error_log``."""

    def __init__(self) -> None:
        # The handler's own level is the widest it may ever capture; the
        # per-record check below applies the current setting.
        super().__init__(level=logging.WARNING)

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno < _capture_level():
            return
        # Never capture our own DB layer or this handler — avoids feedback loops.
        if record.name.startswith("app.db") or record.name == __name__:
            return
        # Re-entrancy guard: anything logged while we persist must not recurse.
        if getattr(_local, "in_emit", False):
            return
        _local.in_emit = True
        try:
            from app.db import error_logs

            detail = None
            if record.exc_info:
                detail = _formatter.formatException(record.exc_info)
            elif record.stack_info:
                detail = _formatter.formatStack(record.stack_info)

            message = record.getMessage()

            # Session attribution: the SDK's detached message-reader task (which
            # logs the fatal below) inherits a ContextVar set at the spawn/query
            # site. Only fill it when the record doesn't already carry a session
            # id, and never let the read raise out of this logging path.
            session_id = getattr(record, "session_id", None)
            if session_id is None:
                try:
                    from app.core.session_context import get_current_session_id
                    session_id = get_current_session_id()
                except Exception:
                    session_id = None

            # Expected-shutdown demotion: when the fatal-reader record belongs to
            # a session the adapter just flagged for intentional teardown (options
            # reconnect, rewind, idle/LRU or interrupt eviction), the non-zero
            # subprocess exit is the force-terminate we asked for — not a live
            # crash. Log it at WARNING for visibility but do NOT persist a durable
            # ERROR row. One-shot + time-bounded (see expected_shutdown.py), so a
            # genuine reader crash on a later turn of the same session still lands
            # as an ERROR. Records without a flag keep the current behavior.
            if session_id and _FATAL_READER_MARKER in message:
                try:
                    from app.core.expected_shutdown import consume_expected_shutdown

                    if consume_expected_shutdown(session_id):
                        logger.warning(
                            "Suppressed expected-shutdown fatal-reader error for "
                            "session %s (adapter-initiated teardown): %s",
                            session_id,
                            message,
                        )
                        return
                except Exception:
                    # Never let the demotion check break the logging path — fall
                    # through and persist the record as before.
                    pass

            # Enrich the fatal-reader record with the real CLI stderr tail the
            # SDK's ProcessError never carries. Conservative substring match;
            # fully guarded so a missing state / empty ring is a no-op.
            if session_id and _FATAL_READER_MARKER in message:
                try:
                    tail = _fatal_stderr_tail(session_id)
                except Exception:
                    tail = None
                if tail:
                    prefix = f"{detail}\n\n" if detail else ""
                    detail = f"{prefix}[Captured CLI stderr]\n{tail}"

            error_logs.record_error(
                source="backend",
                message=message,
                level=record.levelname,
                detail=detail,
                logger_name=record.name,
                session_id=session_id,
                context={
                    "module": record.module,
                    "func": record.funcName,
                    "line": record.lineno,
                },
                group_key=_group_key(record),
            )
        except Exception:
            pass
        finally:
            _local.in_emit = False


class _QueuedErrorLogHandler(logging.handlers.QueueHandler):
    """Bounded, nonblocking bridge; DB latency must never hold the loop/logger lock."""

    def __init__(self) -> None:
        super().__init__(queue.Queue(maxsize=1024))
        self.setLevel(logging.WARNING)
        self.dropped = 0
        self.listener = logging.handlers.QueueListener(self.queue, ErrorLogDBHandler())
        self.listener.start()

    def emit(self, record: logging.LogRecord) -> None:
        if (record.name.startswith("app.db") or record.name == __name__
                or getattr(_local, "in_emit", False)):
            return
        try:
            # ContextVars belong to the producer, not the persistence thread.
            from app.core.session_context import get_current_session_id
            prepared = copy.copy(record)
            # The grouping key needs the template and arguments (see
            # _group_key); build it before the message is formatted.
            prepared.error_log_key = _group_key(record)
            prepared.msg, prepared.args = record.getMessage(), None
            # Keep exc_info: formatting a traceback stats every frame's source
            # file (linecache.checkcache), which stalled the event loop under
            # disk pressure (#2112). The listener thread formats it instead.
            prepared.exc_text = None
            if getattr(prepared, "session_id", None) is None:
                prepared.session_id = get_current_session_id()
            self.enqueue(prepared)
        except queue.Full:
            # Other sinks have independent queues. Never recurse into logging
            # or block the producer when the DB is unavailable.
            self.dropped += 1
        except Exception:
            pass

    def close(self) -> None:
        # QueueListener.stop() joins without a timeout; a stuck DB must not
        # block shutdown either. The listener is a daemon and drains normally.
        thread = self.listener._thread
        if thread is not None:
            try:
                self.listener.enqueue_sentinel()
            except queue.Full:
                # Make space for shutdown, retaining the bounded-loss policy.
                try:
                    self.queue.get_nowait()
                    self.queue.task_done()
                except queue.Empty:
                    pass
                self.listener.enqueue_sentinel()
            thread.join(timeout=2)
            self.listener._thread = None
        super().close()


def install_error_log_handler() -> None:
    """Attach the DB error handler to the root logger (idempotent).

    Call after the DB pool is initialized. If the pool isn't ready when an error
    fires, ``record_error`` simply no-ops, so this is safe either way.
    """
    global _handler
    if _handler is not None:
        return
    _handler = _QueuedErrorLogHandler()
    logging.getLogger().addHandler(_handler)
    logger.info(
        "ErrorLogDBHandler attached — backend records at %s+ persist to error_log",
        logging.getLevelName(_capture_level()),
    )


def uninstall_error_log_handler() -> None:
    """Detach the DB error handler from the root logger (idempotent)."""
    global _handler
    if _handler is None:
        return
    logging.getLogger().removeHandler(_handler)
    _handler.close()
    _handler = None
