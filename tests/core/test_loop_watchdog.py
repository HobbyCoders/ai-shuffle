"""Event-loop stall watchdog: a blocked loop gets its stack dumped."""

import asyncio
import json
import logging
import sys
import threading
import time
from pathlib import Path

import pytest

from app.core.loop_watchdog import LoopStallWatchdog


@pytest.fixture(autouse=True)
def isolated_heartbeat(tmp_path, monkeypatch):
    from app.core import file_logging

    monkeypatch.setattr(file_logging, "get_log_dir", lambda: tmp_path)


def _wait_for_watchdog_test(stop: threading.Event) -> None:
    stop.wait()


@pytest.fixture
def diagnostic_logs(tmp_path, monkeypatch):
    from app.core import file_logging

    freeze_path = tmp_path / "freeze.log"
    app_path = tmp_path / "app.log"
    handler = logging.FileHandler(app_path, encoding="utf-8")
    log = logging.getLogger("app.core.loop_watchdog")
    log.addHandler(handler)
    stop = threading.Event()
    thread = threading.Thread(target=_wait_for_watchdog_test, args=(stop,), name="test-idle-thread")
    thread.start()
    try:
        with freeze_path.open("w", encoding="utf-8") as stream:
            monkeypatch.setattr(file_logging, "_freeze_file", stream)
            yield app_path, freeze_path
    finally:
        stop.set()
        thread.join(timeout=1)
        log.removeHandler(handler)
        handler.close()


def _block_the_loop_for(seconds: float) -> None:
    # A distinct frame name so the dump assertion can find it.
    time.sleep(seconds)


def _block_the_loop_for_dump(dumped: threading.Event, blocking: threading.Event) -> None:
    # Keep the sleeping frame (including its source marker) stable for the dump.
    deadline = time.monotonic() + 5
    blocking.set()
    while not dumped.is_set() and time.monotonic() < deadline: time.sleep(0.01)  # noqa: E701
    assert dumped.is_set(), "watchdog did not finish the requested dump while the loop was blocked"


async def _exercise_stall(
    wd: LoopStallWatchdog,
    monkeypatch: pytest.MonkeyPatch,
    *,
    dumps: int = 1,
    checks_after_dump: int = 0,
    records: list[logging.LogRecord] | None = None,
    gate_boot: bool = False,
) -> None:
    """Real boot/pong -> blocked loop -> outstanding ping -> dump -> recovery."""
    loop = asyncio.get_running_loop()
    boot_entered = asyncio.Event()
    boot_release = threading.Event()
    warmed = asyncio.Event()
    blocking = threading.Event()
    ping_sent = threading.Event()
    dumped = threading.Event()
    requested_dump_finished = threading.Event()
    additional_checks = 0
    recovered = asyncio.Event()
    boot, pong, send_ping, dump, check = (
        wd._boot_heartbeat, wd._pong, wd._send_ping, wd._dump, wd._check,
    )

    def gated_boot() -> None:
        loop.call_soon_threadsafe(boot_entered.set)
        assert boot_release.wait(5), "loop did not release watchdog startup"
        boot()

    def observed_pong() -> None:
        pong()
        warmed.set()

    def gated_ping(now: float) -> None:
        after_warmup = warmed.is_set() and not ping_sent.is_set()
        if after_warmup:
            assert blocking.wait(5), "loop never entered the blocking frame"
        # Do not age the ping by the time spent waiting at the test gate.
        send_ping(time.monotonic())
        if after_warmup:
            with wd._lock:
                assert wd._pending_since is not None, "blocked loop answered the ping"
            ping_sent.set()

    def observed_dump(age: float, *, first: bool) -> None:
        dump(age, first=first)
        if wd.dump_count == dumps:
            # Both the durable write and normal logging have finished.
            requested_dump_finished.set()
            if checks_after_dump == 0:
                dumped.set()

    def observed_check(now: float) -> None:
        nonlocal additional_checks
        after_requested_dump = requested_dump_finished.is_set()
        check(now)
        # Do not count the check that produced the requested dump. Keep the
        # same real ping unanswered through further production budget checks.
        if after_requested_dump:
            additional_checks += 1
            if additional_checks >= checks_after_dump:
                dumped.set()
        if wd.last_stall_seconds is not None:
            loop.call_soon_threadsafe(recovered.set)

    if gate_boot:
        monkeypatch.setattr(wd, "_boot_heartbeat", gated_boot)
    monkeypatch.setattr(wd, "_pong", observed_pong)
    monkeypatch.setattr(wd, "_send_ping", gated_ping)
    monkeypatch.setattr(wd, "_dump", observed_dump)
    monkeypatch.setattr(wd, "_check", observed_check)
    wd.start()
    try:
        if gate_boot:
            await asyncio.wait_for(boot_entered.wait(), timeout=5)
            assert not warmed.is_set(), "startup gate must prevent the first ping"
            boot_release.set()
        await asyncio.wait_for(warmed.wait(), timeout=5)
        assert wd.dump_count == 0
        _block_the_loop_for_dump(dumped, blocking)
        assert ping_sent.is_set(), "dump did not follow a real outstanding ping"
        assert additional_checks >= checks_after_dump
        assert wd.dump_count == dumps, "continuing stall exceeded its dump budget"
        if records is not None:
            assert sum("still stalled" in record.getMessage() for record in records) == 1
        # Only now may the loop yield to the outstanding pong and recover.
        await asyncio.wait_for(recovered.wait(), timeout=5)
    finally:
        boot_release.set()
        blocking.set()
        wd.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("gate_boot", [False, True], ids=["normal-boot", "gated-boot"])
async def test_blocked_loop_dumps_sleeping_frame(
    caplog: pytest.LogCaptureFixture,
    diagnostic_logs: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    gate_boot: bool,
) -> None:
    caplog.set_level(logging.ERROR, logger="app.core.loop_watchdog")
    wd = LoopStallWatchdog(
        asyncio.get_running_loop(),
        threshold_s=0.2,
        ping_interval_s=0.05,
        second_threshold_s=45.0,
    )
    await _exercise_stall(wd, monkeypatch, gate_boot=gate_boot)

    assert wd.stall_count == 1
    assert wd.dump_count == 1  # below the second threshold
    assert wd.last_stall_seconds is not None and wd.last_stall_seconds >= 0.2

    dumps = [r for r in caplog.records if "loop thread stack" in r.getMessage()]
    assert len(dumps) == 1
    text = dumps[0].getMessage()
    assert "_block_the_loop_for" in text
    assert "time.sleep" in text
    assert "(event-loop thread)" in text
    assert "_wait_for_watchdog_test" in text
    app_path, freeze_path = diagnostic_logs
    for path in (app_path, freeze_path):
        durable = path.read_text(encoding="utf-8")
        assert "_block_the_loop_for" in durable
        assert "_wait_for_watchdog_test" in durable
        assert durable.count("Event loop stalled for") == 1

    ended = [r for r in caplog.records if "stall ended after" in r.getMessage()]
    assert len(ended) == 1
    recovery = ended[0].getMessage()
    assert "threads=" in recovery and "thread_frames=[" in recovery
    assert f"thread_frames=[{threading.current_thread().name}=" in recovery
    assert "asyncio_tasks=" in recovery
    assert wd._recovery_task_count > 0


def test_new_stall_gets_its_own_dump_budget(monkeypatch, caplog):
    loop = asyncio.new_event_loop()
    try:
        wd = LoopStallWatchdog(loop, threshold_s=10, second_threshold_s=45)
        calls = []
        monkeypatch.setattr(wd, "_dump", lambda age, *, first: calls.append(first))
        wd._pending_since = 0
        for now in (10, 44, 45, 90, 300):
            wd._check(now)
        assert calls == [True, False]
        wd._pong()
        wd._check(301)
        assert wd.last_stall_seconds == 301
        assert "stall ended after" in caplog.text
        wd._pending_since = 302
        for now in (312, 347, 600):
            wd._check(now)
        assert calls == [True, False, True, False]
        assert wd.stall_count == 2
    finally:
        loop.close()


_GIL_HOLDER = r"""
import ctypes, sys, threading, time
sys.path.insert(0, sys.argv[2])
from app.core import file_logging

stream = open(sys.argv[1], "a", encoding="utf-8")
file_logging._freeze_file = stream
assert file_logging._register_stack_dump_signal(stream)
assert file_logging.arm_freeze_dump(0.5)
idle = threading.Event()
threading.Thread(target=idle.wait, name="bystander", daemon=True).start()
print("holding", flush=True)
# A PyDLL call keeps the GIL for its whole duration, like the native git call
# in #436: no Python thread (the stall watchdog included) can run meanwhile.
ctypes.PyDLL(None).sleep(3)
"""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="libc sleep through ctypes.PyDLL")
def test_a_gil_held_in_native_code_still_leaves_every_stack_in_the_freeze_log(tmp_path):
    """#436: the interpreter froze with the GIL held and no stack was written."""
    import signal
    import subprocess
    from pathlib import Path

    freeze = tmp_path / "freeze.log"
    freeze.write_text("--- an earlier dump ---\n", encoding="utf-8")
    repo = str(Path(__file__).resolve().parents[2])
    child = subprocess.Popen([sys.executable, "-c", _GIL_HOLDER, str(freeze), repo],
                             stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "holding"
        time.sleep(1.2)  # past the 0.5 s timer, at least twice with repeat=True
        child.send_signal(signal.SIGUSR1)  # the supervisor's pre-stop request
        assert child.wait(timeout=15) == 0
    finally:
        if child.poll() is None:
            child.kill()
    text = freeze.read_text(encoding="utf-8")
    assert text.startswith("--- an earlier dump ---\n"), "appended, never truncated"
    assert text.count("Timeout (0:00:00.500000)!") >= 2, "the timer repeats while the interpreter stays frozen"
    holding = 'File "<string>", line 15 in <module>'  # the PyDLL sleep line
    assert text.count(holding) >= 3, "the GIL-holding frame is in every dump"
    assert text.count(holding) > text.count("Timeout ("), "SIGUSR1 added its own dump while the GIL was held"
    assert "threading.py" in text, "the bystander thread's stack is dumped too"


@pytest.mark.parametrize("clean", [True, False])
def test_boot_reports_stale_heartbeat(tmp_path, caplog, clean):
    path = tmp_path / "loop-heartbeat.json"
    loop = asyncio.new_event_loop()
    try:
        old = LoopStallWatchdog(loop)
        old._boot_heartbeat()
        old._pong()  # Exercise the producing path, not only a seeded consumer.
        old._write_heartbeat(0)
        last_tick = json.loads(path.read_text())["last_tick"]
        if clean:
            old._write_heartbeat(20, stopped_at=last_tick + 30)
        else:
            # Boot time is only a bound for an unclean process end.
            import unittest.mock
            with unittest.mock.patch("app.core.loop_watchdog.time.time", return_value=last_tick + 30):
                restarted = LoopStallWatchdog(loop)
                restarted._boot_heartbeat()
        if clean:
            restarted = LoopStallWatchdog(loop)
            restarted._boot_heartbeat()
        restarted._send_ping(time.monotonic())
        loop.run_until_complete(asyncio.sleep(0))
    finally:
        loop.close()
    assert "previous run stopped ticking at" in caplog.text
    assert ("before shutdown" if clean else "process end time unknown") in caplog.text


def test_clean_shutdown_downtime_is_not_a_stall(tmp_path, caplog):
    now = time.time()
    (tmp_path / "loop-heartbeat.json").write_text(json.dumps({
        "last_tick": now - 3601, "stopped_at": now - 3600,
    }))
    loop = asyncio.new_event_loop()
    try:
        wd = LoopStallWatchdog(loop)
        wd._boot_heartbeat()
        wd._send_ping(time.monotonic())
        loop.run_until_complete(asyncio.sleep(0))
    finally:
        loop.close()
    assert "previous run stopped ticking" not in caplog.text


def _pong_on_a_new_tick(wd: LoopStallWatchdog) -> None:
    """Pong once the wall clock has moved past the tick last written.

    The writer skips a tick it already persisted. time.time() advances in
    15.6 ms steps on Windows, so a pong right after a write can record that
    same tick and the next write would not be attempted at all.
    """
    while time.time() <= wd._heartbeat_written_tick:
        time.sleep(0.001)
    wd._pong()


@pytest.mark.asyncio
@pytest.mark.parametrize("gate_stack_capture", [False, True], ids=["normal", "assertion-frame"])
async def test_heartbeat_failure_cannot_block_durable_stall_dump(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    diagnostic_logs: tuple[Path, Path],
    caplog: pytest.LogCaptureFixture,
    gate_stack_capture: bool,
) -> None:
    from app.core import loop_watchdog

    monkeypatch.setattr(loop_watchdog, "HEARTBEAT_INTERVAL_S", 0.01)
    _, freeze_path = diagnostic_logs
    handler_path = tmp_path / "locked-handler.log"
    handler = logging.FileHandler(handler_path, encoding="utf-8")
    log = logging.getLogger("heartbeat-lock-regression")
    caplog.set_level(logging.WARNING, logger=log.name)
    monkeypatch.setattr(log, "propagate", False)
    log.addHandler(handler)
    inject_failure = threading.Event()
    write_failed = threading.Event()
    handler_read_entered = threading.Event()
    stacks_captured = threading.Event()
    warning_logged = asyncio.Event()
    warnings: list[logging.LogRecord] = []
    # The dump includes source lines. A literal on the assertion's blocked frame
    # can masquerade as a second warning in the final file count (#618).
    warning_message = "Could not persist loop heartbeat"
    replace = loop_watchdog.os.replace
    emit = handler.emit

    def observed_emit(record: logging.LogRecord) -> None:
        emit(record)
        if record.levelno == logging.WARNING:
            warnings.append(record)
            warning_logged.set()  # The deferred warning runs on the loop thread.

    monkeypatch.setattr(handler, "emit", observed_emit)

    def fail_replace(source: Path, target: Path) -> None:
        if inject_failure.is_set():
            write_failed.set()
            raise OSError("heartbeat disk unavailable")
        replace(source, target)

    monkeypatch.setattr(loop_watchdog.os, "replace", fail_replace)
    wd = LoopStallWatchdog(
        asyncio.get_running_loop(), threshold_s=0.08, ping_interval_s=0.01, log=log,
    )
    format_stacks = wd.format_thread_stacks

    def gated_stacks() -> str:
        assert handler_read_entered.wait(2), "loop did not reach the locked-handler assertion"
        try:
            return format_stacks()  # Real stacks, including that assertion's source line.
        finally:
            stacks_captured.set()

    def locked_handler_text() -> str:
        if gate_stack_capture:
            handler_read_entered.set()
            assert stacks_captured.wait(2), "watchdog did not capture the assertion frame"
        return handler_path.read_text()

    if gate_stack_capture:
        monkeypatch.setattr(wd, "format_thread_stacks", gated_stacks)

    def stall_while_holding_logging_lock() -> None:
        handler.acquire()  # Held by the loop, not the watchdog's OS thread.
        try:
            inject_failure.set()
            wd._pong()  # A new successful tick must attempt persistence.
            assert write_failed.wait(2), "heartbeat failure was not exercised"
            deadline = time.monotonic() + 2
            while (
                "Event loop stalled for" not in freeze_path.read_text()
                and time.monotonic() < deadline
            ):
                time.sleep(0.01)
            assert "Event loop stalled for" in freeze_path.read_text()
            assert wd.stall_count == 1
            assert warning_message not in locked_handler_text()
        finally:
            handler.release()

    wd.start()
    try:
        # Let startup and a genuine loop ping/pong complete before the stall.
        deadline = time.monotonic() + 5
        while wd._heartbeat_written_tick is None and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert wd._heartbeat_written_tick is not None
        stall_while_holding_logging_lock()
        await asyncio.wait_for(warning_logged.wait(), timeout=5)
    finally:
        wd.stop()
        log.removeHandler(handler)
        handler.close()
    assert [record.getMessage() for record in warnings] == [warning_message]
    assert handler_path.read_text().count(warning_message) == 1


def _boot_an_hour_after(loop: asyncio.AbstractEventLoop, end: float) -> None:
    """The next run's boot inspection, with its stall notice drained."""
    import unittest.mock

    with unittest.mock.patch("app.core.loop_watchdog.time.time", return_value=end + 3600):
        restarted = LoopStallWatchdog(loop)
        restarted._boot_heartbeat()
    restarted._send_ping(time.monotonic())
    loop.run_until_complete(asyncio.sleep(0))


def test_expected_exit_outlives_the_forced_kill_and_is_not_reported_as_unclean(tmp_path, caplog):
    """A Windows desktop quit ends the worker with taskkill /F: no final write."""
    from app.core import loop_watchdog

    path = tmp_path / "loop-heartbeat.json"
    loop = asyncio.new_event_loop()
    try:
        old = LoopStallWatchdog(loop)
        old._boot_heartbeat()
        old._pong()
        assert old.note_exit_expected()
        noted = json.loads(path.read_text())["stopped_at"]
        assert noted is not None
        # The loop keeps ticking until the kill lands; a periodic write keeps the end.
        _pong_on_a_new_tick(old)
        old._write_heartbeat(time.monotonic() + loop_watchdog.HEARTBEAT_INTERVAL_S + 1)
        assert json.loads(path.read_text()) == {"last_tick": old._last_tick, "stopped_at": noted}
        _boot_an_hour_after(loop, noted)  # killed: _run's final write never ran
    finally:
        loop.close()
    assert "previous run stopped ticking" not in caplog.text


def test_a_process_still_running_after_its_expected_exit_reports_a_later_crash(tmp_path, caplog, monkeypatch):
    from app.core import loop_watchdog

    path = tmp_path / "loop-heartbeat.json"
    loop = asyncio.new_event_loop()
    try:
        old = LoopStallWatchdog(loop)
        old._boot_heartbeat()
        old._pong()
        assert old.note_exit_expected()
        monkeypatch.setattr(loop_watchdog, "EXIT_EXPECTED_TTL_S", 0)
        while time.time() <= old._exit_expected_at:
            time.sleep(0.001)
        _pong_on_a_new_tick(old)
        old._write_heartbeat(time.monotonic() + loop_watchdog.HEARTBEAT_INTERVAL_S + 1)
        last = json.loads(path.read_text())
        assert last["stopped_at"] is None
        _boot_an_hour_after(loop, last["last_tick"])
    finally:
        loop.close()
    assert "unclean exit" in caplog.text
