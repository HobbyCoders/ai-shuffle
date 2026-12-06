"""Slow log output must not borrow the caller's event-loop thread."""
import io
import logging


from app.core.queued_logging import QueuedHandler


def record(message="message", level=logging.ERROR, exc_info=None):
    return logging.LogRecord("test.queued", level, __file__, 1, message, (), exc_info)


def test_sink_failure_does_not_kill_consumer_or_recurse():
    messages = []

    class FailingSink(logging.Handler):
        def emit(self, entry):
            if entry.msg == "bad":
                raise OSError("disk unavailable")
            messages.append(entry.getMessage())

    handler = QueuedHandler(FailingSink())
    try:
        handler.handle(record("bad"))
        handler.handle(record("good"))
        handler.flush()
        assert handler.failed == 1
        assert messages == ["good"]
    finally:
        handler.close()


def test_sink_level_changes_are_respected_and_arguments_are_snapshotted():
    output = io.StringIO()
    sink = logging.StreamHandler(output)
    handler = QueuedHandler(sink)
    try:
        sink.setLevel(logging.CRITICAL)
        handler.handle(record("hidden"))
        handler.flush()
        assert not output.getvalue()
        sink.setLevel(logging.INFO)
        args = {"value": "before"}
        entry = logging.LogRecord("test.queued", logging.INFO, __file__, 1, "%(value)s", (args,), None)
        handler.handle(entry)
        args["value"] = "after"
        handler.flush()
        assert output.getvalue() == "before\n"
    finally:
        handler.close()


def test_installation_is_idempotent_and_replaces_a_closed_consumer():
    from app.core.queued_logging import install_queued_handler

    logger = logging.Logger("isolated-console", level=logging.INFO)
    output = io.StringIO()
    sink = logging.StreamHandler(output)
    sink.set_name("isolated-console-sink")
    logger.addHandler(sink)
    first = install_queued_handler(logger, sink)
    try:
        assert install_queued_handler(logger, sink) is first
        assert logger.handlers == [first]
        logger.info("first lifespan")
        first.flush()
        first.close()  # logging.config.dictConfig closes registered handlers
        second = install_queued_handler(logger, sink)
        try:
            assert second is not first
            assert second.get_name() == sink.get_name()
            assert logger.handlers == [second]
            logger.info("second lifespan")
            second.flush()
            assert output.getvalue() == "first lifespan\nsecond lifespan\n"
        finally:
            second.close()
    finally:
        first.close()
