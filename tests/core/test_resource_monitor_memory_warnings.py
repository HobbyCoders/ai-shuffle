"""The resource monitor's memory warnings follow the settled level.

Measured on an always-on worker over 7 days: "Process RSS is N MB" fired 2,150
times (a fixed 500 MB line the warm app never drops below) and "sustained
memory leak likely" 1,063 times (newest raw sample against the oldest of the
last 50, so a spike at either end swung the figure from -97 to +112 MB/h).

Shapes the synthetic series copy from that worker:
- a background pass every 329 s pushes RSS up by 230-475 MB and the memory
  goes back to the OS within a minute; the monitor samples every 300 s, so it
  catches a peak about once an hour;
- a slow real rise of the settled level in steps, 482 -> 529 -> 556 -> 613 ->
  638 -> 670 MB over 16 hours.

The tests drive the real monitor loop and its real metric collection, with
only the process RSS, the clock and the memory size faked.
"""

from __future__ import annotations

import asyncio
import logging
import time

import pytest

INTERVAL = 300        # monitor tick, seconds
SPIKE_PERIOD = 329    # background pass cadence, seconds
SPIKE_LENGTH = 45     # the pass's memory is handed back within a minute


def _series(hours: float, settled_at) -> list[float]:
    """One RSS sample per tick: the settled level, plus a spike when the tick
    lands inside a pass, plus a few MB of noise."""
    out = []
    for k in range(1, int(hours * 3600 / INTERVAL) + 1):
        t = k * INTERVAL
        level = settled_at(t / 3600)
        if t % SPIKE_PERIOD < SPIKE_LENGTH:
            level += 230 + (k * 97) % 246          # 230..475 MB
        level += (k * 37) % 7 - 3                  # -3..+3 MB
        out.append(round(level, 1))
    return out


def _steps(levels: list[float], every_hours: float):
    def settled_at(hour: float) -> float:
        return levels[min(int(hour / every_hours), len(levels) - 1)]
    return settled_at


class _Clock:
    """``time`` with a hand-moved monotonic clock (everything else real)."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


async def _memory_warnings(monkeypatch, caplog, series, *, memory_mb, source="machine", gaps=None):
    """``gaps`` maps a sample number (1-based) to extra seconds the machine
    slept before taking it."""
    from app.core import process_metrics
    from app.core import resource_monitor as rm

    # A fresh process run.
    monkeypatch.setattr(rm, "_settled_memory", rm._SettledMemory())
    monkeypatch.setattr(rm, "_settled_rise_warned", False)
    monkeypatch.setattr(rm, "_settled_over_share", False)
    monkeypatch.setattr(rm, "_memory_limit", lambda: (float(memory_mb), source))

    clock = _Clock()
    samples = iter(series)
    taken = {"n": 0}
    real_sleep = asyncio.sleep

    def collect():
        rss = next(samples)
        return {"groups": {"backend": {"rss_mib": rss, "threads": 4, "processes": 1}}}

    async def fake_sleep(seconds, *args, **kwargs):
        if seconds == INTERVAL:
            if taken["n"] >= len(series):
                raise asyncio.CancelledError
            taken["n"] += 1
            clock.now += INTERVAL + (gaps or {}).get(taken["n"], 0)
            return None
        return await real_sleep(0)

    async def nothing():
        return {}

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(rm, "time", clock)
    monkeypatch.setattr(process_metrics, "collect_process_metrics", collect)
    monkeypatch.setattr(rm, "_periodic_cleanup", nothing)
    monkeypatch.setattr(rm, "_orphan_reconcile_due", lambda: False)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=rm.__name__):
        with pytest.raises(asyncio.CancelledError):
            await rm._monitor_loop(INTERVAL)

    lines = [r.getMessage() for r in caplog.records
             if r.name == rm.__name__ and r.levelno == logging.WARNING and "RSS" in r.getMessage()]
    leak = [line for line in lines if "leak" in line]
    size = [line for line in lines if "leak" not in line]
    return leak, size


@pytest.mark.asyncio
async def test_spiky_but_flat_memory_raises_no_warning(monkeypatch, caplog):
    series = _series(16, lambda hour: 700.0)
    assert max(series) > 1100 and min(series) < 700   # the spikes are in it

    leak, size = await _memory_warnings(monkeypatch, caplog, series, memory_mb=32768)

    assert leak == []
    assert size == []


@pytest.mark.asyncio
async def test_a_steadily_rising_settled_level_warns_exactly_once(monkeypatch, caplog):
    series = _series(16, _steps([482, 529, 556, 613, 638, 670], every_hours=2.7))

    leak, size = await _memory_warnings(monkeypatch, caplog, series, memory_mb=32768)

    assert len(leak) == 1, leak
    assert size == []


@pytest.mark.asyncio
async def test_warm_up_growth_in_the_first_hour_raises_no_warning(monkeypatch, caplog):
    def warm_up_then_flat(hour):
        return 300 + 400 * hour if hour < 1 else 700.0

    leak, size = await _memory_warnings(monkeypatch, caplog, _series(8, warm_up_then_flat),
                                        memory_mb=32768)

    assert leak == []
    assert size == []


@pytest.mark.asyncio
async def test_a_spike_just_before_the_machine_sleeps_is_not_a_settled_hour(monkeypatch, caplog):
    """Three hours settle at 500 MB; the fourth hour's first sample catches a
    spike, then a desktop sleeps for five hours. That one sample is not where
    the process settled, and the hours it slept through break the trend."""
    series = [500.0] * 36 + [800.0] + [500.0] * 36

    leak, size = await _memory_warnings(monkeypatch, caplog, series, memory_mb=32768,
                                        gaps={38: 5 * 3600})

    assert leak == []
    assert size == []


@pytest.mark.asyncio
async def test_ordinary_operation_at_700_mb_on_a_large_machine_raises_no_size_warning(monkeypatch, caplog):
    leak, size = await _memory_warnings(monkeypatch, caplog, _series(3, lambda hour: 700.0),
                                        memory_mb=65536)

    assert size == []


@pytest.mark.asyncio
async def test_crossing_a_share_of_the_container_limit_warns_once(monkeypatch, caplog):
    """A 2 GB container: the settled level climbs past half of it and stays
    there; ticks keep coming, the warning does not."""
    series = _series(8, _steps([700, 800, 900, 1100, 1150, 1150, 1150, 1150], every_hours=1))

    leak, size = await _memory_warnings(monkeypatch, caplog, series, memory_mb=2048, source="cgroup")

    assert len(size) == 1, size
    assert "2048" in size[0]


@pytest.mark.asyncio
async def test_the_size_warning_re_arms_after_falling_back_under_the_share(monkeypatch, caplog):
    series = _series(8, _steps([700, 1100, 1100, 800, 800, 1100, 1100, 1100], every_hours=1))

    leak, size = await _memory_warnings(monkeypatch, caplog, series, memory_mb=2048, source="cgroup")

    assert len(size) == 2, size


# --- How much memory there is -------------------------------------------------

def _limit_with(monkeypatch, files: dict, machine_mb):
    from app.core import resource_monitor as rm

    def read(path):
        if path not in files:
            raise FileNotFoundError(path)
        return files[path]

    monkeypatch.setattr(rm, "_read_text", read)
    monkeypatch.setattr(rm, "_machine_memory_mb", lambda: machine_mb)
    return rm._read_memory_limit()


def test_a_cgroup_v2_limit_is_used_in_a_container(monkeypatch):
    limit = _limit_with(monkeypatch, {"/sys/fs/cgroup/memory.max": "2147483648\n"}, 65536.0)
    assert limit == (2048.0, "cgroup")


def test_an_unlimited_cgroup_falls_back_to_the_machine(monkeypatch):
    assert _limit_with(monkeypatch, {"/sys/fs/cgroup/memory.max": "max\n"}, 16384.0) == (16384.0, "machine")
    # cgroup v1 writes "no limit" as a huge number.
    assert _limit_with(monkeypatch, {"/sys/fs/cgroup/memory/memory.limit_in_bytes": "9223372036854771712\n"},
                       16384.0) == (16384.0, "machine")


def test_a_cgroup_v1_limit_is_used(monkeypatch):
    limit = _limit_with(monkeypatch, {"/sys/fs/cgroup/memory/memory.limit_in_bytes": "1073741824\n"}, 8192.0)
    assert limit == (1024.0, "cgroup")


def test_no_cgroup_files_means_the_machine_size(monkeypatch):
    """Windows and macOS: no cgroup files, psutil's machine total."""
    assert _limit_with(monkeypatch, {}, 32768.0) == (32768.0, "machine")
    assert _limit_with(monkeypatch, {}, None) is None


def test_the_machine_size_reads_on_this_platform():
    from app.core import resource_monitor as rm
    machine = rm._machine_memory_mb()
    assert machine is None or machine > 64
