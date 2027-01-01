"""The ceiling on cached database files and the release of finished transcripts
(app/core/page_cache.py), and the loop that runs them (app/core/worker_memory.py)."""
from __future__ import annotations

import asyncio
import contextlib
import ctypes
import itertools
import logging
import os
import random
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil
import pytest

from app.core import page_cache, worker_memory
from app.core.page_cache import INTERVAL_SECONDS, FileCacheCeiling, Transcripts

MB = 1024**2
CEILING = 1000 * MB

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="cached files are bounded on Linux only")


class World:
    """Real files; what is cached of them is simulated."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
        self.root, self.now = root, 0.0
        self.others = 10_000 * MB  # builds, node_modules, ...
        self.cache = lambda: self.others + self.total()
        self.processes = 500 * MB  # and everything else that is not file cache
        self.cached: dict[str, int] = {}
        self.dirty: dict[str, int] = {}
        self.kept = 0  # of each piece, what the kernel does not let go of
        self.given: list[str] = []
        self.opened: list[tuple[str, int]] = []
        self.lines: list[str] = []
        names: dict[int, str] = {}
        real_open, real_close = os.open, os.close

        def opening(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            if str(path).startswith(str(root)):
                names[fd] = os.path.basename(path)
                self.opened.append((names[fd], flags))
            return fd

        def closing(fd):
            names.pop(fd, None)
            real_close(fd)

        def advise(fd, offset, length, advice):
            stays = max(self.kept, self.dirty.get(names[fd], 0))
            if advice == os.POSIX_FADV_DONTNEED and self.cached.get(names[fd], 0) > stays:
                self.given.append(names[fd])
                self.cached[names[fd]] = stays

        monkeypatch.setattr(page_cache, "PIECE_BYTES", 1024**4)  # every file is one piece here
        monkeypatch.setattr(page_cache.os, "open", opening)
        monkeypatch.setattr(page_cache.os, "close", closing)
        monkeypatch.setattr(page_cache.os, "posix_fadvise", advise)
        self.bound = FileCacheCeiling([root], ceiling=CEILING, memory=self.memory,
                                      clock=lambda: self.now, report=self.lines.append)
        self.bound._measure = lambda fd, offset, length: (
            self.cached.get(names[fd], 0), self.dirty.get(names[fd], 0))

    def memory(self) -> tuple[int, int] | None:
        cache = self.cache()
        return None if cache is None else (cache, self.processes)

    def file(self, name: str, cached_mb: int) -> Path:
        path = self.root / name
        with path.open("wb") as stream:
            stream.truncate(max(cached_mb, 32) * MB)
        self.cached[name] = cached_mb * MB
        return path

    def step(self, seconds: float = INTERVAL_SECONDS) -> list[str]:
        self.now += seconds
        self.given.clear()
        self.bound.run_once()
        return list(self.given)

    def total(self) -> int:
        return sum(self.cached.values())


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> World:
    return World(monkeypatch, tmp_path)


def test_comes_down_from_far_above_in_even_passes(world: World) -> None:
    """What a scan or a backup left behind."""
    for index in range(400):
        world.file(f"piece-{index:03}", 32)
    totals = [world.total()]
    while world.step():
        totals.append(world.total())
    assert all(before - after <= 1024 * MB for before, after in itertools.pairwise(totals))
    assert len(totals) <= 14
    assert CEILING * 0.9 <= world.total() <= CEILING


def test_growth_is_held_at_the_ceiling_in_small_steps(world: World) -> None:
    peak, steps = 0, []
    for index in range(300):  # a steady scan of files nobody reads twice
        world.file(f"piece-{index:03}", 32)
        steps.append(len(world.step()))
        peak = max(peak, world.total())
    assert peak <= CEILING * 17 / 16  # measured again after that much growth
    assert max(steps) <= 4


@pytest.mark.parametrize("cache", [None, 0, CEILING], ids=["unreadable", "empty", "at-the-ceiling"])
def test_does_nothing_and_opens_nothing_below_the_ceiling_or_without_numbers(world: World, cache: int | None) -> None:
    world.file("piece", 5000)
    world.cache = lambda: cache
    assert world.step() == []
    assert world.opened == []


def test_other_peoples_files_do_not_cost_us_our_cache(world: World) -> None:
    world.file("piece", 700)  # the other 10 GB are not the database
    assert world.step() == []


def _measures(world: World) -> bool:
    world.opened.clear()
    world.step()
    return bool(world.opened)


def test_a_small_cache_is_measured_only_once_a_minute(world: World) -> None:
    world.file("piece", 300)
    assert [_measures(world) for _ in range(12)].count(True) == 3
    world.file("another", 500)
    world.step(60)
    assert [_measures(world) for _ in range(12)].count(True) == 12


def test_a_growing_database_is_held_while_the_rest_of_the_cache_shrinks(world: World) -> None:
    """The container's whole cache falls, so it says nothing about the database's part."""
    world.others = 100_000 * MB
    for index in range(200):
        world.file(f"piece-{index:03}", 30)
        world.others -= 400 * MB
        world.step()
        assert world.total() <= CEILING * 17 / 16


def test_what_is_read_again_is_kept_and_what_is_not_goes(world: World) -> None:
    for index in range(10):
        world.file(f"busy-{index}", 60)
    dropped = 0
    for index in range(200):
        world.file(f"once-{index:03}", 60)
        given = world.step()
        dropped += sum(name.startswith("busy") for name in given)
        for name in given:
            if name.startswith("busy"):
                world.cached[name] = 60 * MB  # read again at once
    assert world.total() <= CEILING * 1.1
    # Without the memory of what came back, every tenth step or so would drop one.
    assert dropped <= 2 * 10


def test_what_was_read_last_goes_last(world: World) -> None:
    for index in range(9):
        world.file(f"old-{index}", 100)
    world.step(60)
    chat = world.file("chat-just-opened", 150)  # the largest piece, and the newest
    assert set(world.step(60)) <= {f"old-{index}" for index in range(9)}
    assert world.cached[chat.name] == 150 * MB


def _read_all_again(world: World) -> int:
    """Every file is in constant use: what is missing is read at once. Returns the bytes."""
    missing = sum(32 * MB - size for size in world.cached.values())
    world.cached = dict.fromkeys(world.cached, 32 * MB)
    return missing


def test_more_in_constant_use_than_fits_is_not_read_over_and_over(world: World) -> None:
    for index in range(45):  # 1,440 MB: more than the ceiling, less than the bound
        world.file(f"piece-{index:03}", 32)
    read = []
    for _ in range(4 * 60):
        world.step()
        read.append(_read_all_again(world))
    learnt = 45 * 32 * MB  # each piece has to come back once before it is known to be in use
    assert sum(read) <= learnt + len(read) * 64 * MB
    assert max(read[60:]) <= 64 * MB
    for _ in range(4 * 60 * 6):  # the first line said what was given back while it learnt
        world.step()
        _read_all_again(world)
    assert len(world.lines) == 2 and "stay in use" in world.lines[1]
    # It is no longer used: the ceiling holds again.
    for _ in range(4 * 90):
        world.step()
    assert world.total() <= CEILING


def test_a_set_too_large_to_visit_in_an_hour_stays_known_to_be_in_use(world: World) -> None:
    for index in range(45):  # two of them a pass
        world.file(f"piece-{index:03}", 32)
    read = []
    for _ in range(4 * 60):
        world.step(300)
        read.append(_read_all_again(world))
    assert sum(read[:7]) >= 45 * 32 * MB  # by now each came back once
    assert max(read[7:]) <= 64 * MB
    # The kernel lets go of nothing, then of a part: what stays is still known to be in use.
    world.kept = 32 * MB
    assert [world.step() for _ in range(3)] == [[]] * 3
    world.kept = 24 * MB
    assert all(world.step() for _ in range(5))
    world.kept = 0
    # Read again once and then left alone: it goes, within the same budget.
    totals = [world.total()]
    while world.step():
        totals.append(world.total())
    assert all(before - after <= 64 * MB for before, after in itertools.pairwise(totals))
    assert world.total() <= CEILING


def _looks(world: World) -> bool:
    """One second later: whether that made for a pass."""
    world.opened.clear()
    world.step(1)
    return bool(world.opened)


def test_a_fast_scan_is_noticed_and_held_while_it_reads(world: World) -> None:
    """Maintenance after a start: several GB in some seconds, all for the first time."""
    world.file("before", 300)
    world.step()  # a small cache: the next pass would be due in a minute
    totals = []
    for index in range(12 * 5):  # 500 MB a second
        world.file(f"piece-{index:03}", 100)
        if index % 5 == 4:
            world.step(1)
            totals.append(world.total())
    assert max(totals) <= CEILING * 3 // 2
    for _ in range(3):
        world.step(1)
    assert world.total() <= CEILING


def test_passes_one_after_the_other_share_one_budget(world: World) -> None:
    for index in range(45):  # 1,440 MB in constant use: below the bound
        world.file(f"piece-{index:03}", 32)
    read, looks = [], []
    for _ in range(600):
        looks.append(_looks(world))
        read.append(_read_all_again(world))
    learnt = next(second for second in range(600) if sum(read[:second]) >= 45 * 32 * MB)
    after = read[learnt + 15:]
    assert all(sum(after[at:at + 15]) <= 64 * MB for at in range(0, len(after) - 15, 15))
    assert sum(looks[learnt + 15:]) <= len(after) // 15 + 1


def test_a_scan_does_not_multiply_what_is_read_again(world: World) -> None:
    """The scan makes for a pass every two seconds. What the app uses meanwhile keeps its budget."""
    busy = [world.file(f"busy-{index:02}", 32).name for index in range(45)]  # 1,440 MB
    for _ in range(60):
        world.step()
        _read_all_again(world)
    read, looks = [], []
    for second in range(60):
        for part in range(3):  # 300 MB a second, each read once
            world.file(f"scan-{second:02}-{part}", 100)
        looks.append(_looks(world))
        read.append(sum(32 * MB - world.cached[name] for name in busy))
        world.cached.update(dict.fromkeys(busy, 32 * MB))
    assert sum(looks) >= 25
    assert sum(read) <= (60 // 15 + 1) * 64 * MB


@pytest.mark.parametrize("pieces, seconds", [(100, page_cache.RETRY_SECONDS), (45, INTERVAL_SECONDS)],
                         ids=["above-the-bound", "below-it"])
@pytest.mark.parametrize("why", ["being-written", "kept-by-the-kernel"])
def test_does_not_look_all_the_time_when_nothing_can_be_given_back(
    world: World, why: str, pieces: int, seconds: float,
) -> None:
    for index in range(pieces):
        name = world.file(f"piece-{index:03}", 32).name
        world.dirty[name] = 32 * MB if why == "being-written" else 0
    world.kept = 32 * MB
    saved = 3.0 / (page_cache.RETRY_SECONDS / 10)  # as many quick looks at the start
    assert 1 <= sum(_looks(world) for _ in range(300)) <= 300 // seconds + saved + 1


def test_a_slow_look_rests_longer(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    for index in range(100):
        world.file(f"piece-{index:03}", 32)
    world.kept = 32 * MB
    Reading(world, monkeypatch, walk=2)  # without cachestat, or on a slow disk
    # And at the start, one that the size may bring about at once.
    assert 1 <= sum(_looks(world) for _ in range(300)) <= world.now // INTERVAL_SECONDS + 1


def test_what_is_being_written_counts_and_goes_soon_after(world: World) -> None:
    """VACUUM reads and writes one large index after the other."""
    for index in range(30):
        world.file(f"written-{index:02}", 100)
        world.dirty[f"written-{index:02}"] = 20 * MB
    for index in range(14):
        world.file(f"read-{index:02}", 100)
    assert len(world.step()) == 10  # not the 5 that would do if only these counted
    assert len(world.step(2)) == 4
    assert world.step(2) == []
    world.dirty.clear()  # on disk now
    given = world.step(2) + world.step(2)
    assert len(given) >= 10 and world.total() <= 2000 * MB


def test_the_bound_leaves_the_others_their_memory(world: World) -> None:
    for index in range(60):
        world.file(f"piece-{index:02}", 32)
    for _ in range(100):  # all of it in constant use: it stands at the bound
        world.step()
        _read_all_again(world)
    world.step()
    assert CEILING * 1.4 <= world.total() <= CEILING * 1.5
    world.processes = 1900 * MB  # 25 agents start
    for _ in range(3):  # all of it is read again some time, so this takes a while
        world.step()
    assert world.total() + world.processes <= page_cache.TOTAL_BYTES
    assert world.total() >= page_cache.TOTAL_BYTES - 1900 * MB - 192 * MB  # and hardly more than that
    world.processes = 5500 * MB
    for _ in range(3):
        world.step()
    assert page_cache.FLOOR_BYTES - 128 * MB <= world.total() <= page_cache.FLOOR_BYTES
    world.processes = 500 * MB
    for _ in range(4 * 6):
        world.step()
        _read_some_again(world, 100, 0)
    assert world.total() >= CEILING * 1.4


def test_bursts_do_not_empty_and_fill_the_cache_in_turn(world: World) -> None:
    for index in range(60):
        world.file(f"piece-{index:02}", 32)
    read, place = 0, 0
    for second in range(20 * 60):
        world.processes = (2000 if second % 60 < 20 else 500) * MB  # agents for 20 seconds, every minute
        world.step(1)
        before = world.total()  # and what was given up is read again as soon as there is room
        place = _read_some_again(world, (world.bound._limit - before) // MB - 32, place)
        read += world.total() - before
    # The budget once for what the bursts take, and once for the passes that would come anyway.
    assert read <= 1500 * MB + 20 * 60 / INTERVAL_SECONDS * 2 * page_cache.READ_AGAIN_BYTES


def _hot_at_the_floor(world: World, pieces: int) -> list[str]:
    """Pieces of 32 MB that were given back and read again, in a container that needs its memory."""
    world.processes = 5500 * MB
    names = [world.file(f"hot-{index:02}", 32).name for index in range(40)]
    for _ in range(30):
        world.step()
        _read_all_again(world)
    for name in names[pieces:]:
        (world.root / name).unlink()
        del world.cached[name]
    world.step()
    _read_all_again(world)
    return names[:pieces]


def _read_every_second(world: World, hot: list[str], seconds: int) -> list[int]:
    read = []
    for _ in range(seconds):
        world.step(1)
        read.append(sum(32 * MB - world.cached[name] for name in hot))
        world.cached.update(dict.fromkeys(hot, 32 * MB))
    return read


def test_what_is_being_written_does_not_cost_what_is_in_use_its_place(world: World) -> None:
    hot = _hot_at_the_floor(world, 4)
    for index in range(18):  # 576 MB, more than the bound on its own, and none of it can go
        world.file(f"written-{index:02}", 32)
        world.dirty[f"written-{index:02}"] = 5 * MB
    read = _read_every_second(world, hot, 150)
    assert sum(read) <= 11 * page_cache.READ_AGAIN_BYTES


def test_nor_does_what_was_not_on_disk_yet_when_the_rest_of_it_went(world: World) -> None:
    hot = _hot_at_the_floor(world, 16)  # 512 MB, all that the bound allows
    for index in range(32):
        world.file(f"read-{index:02}", 32)
        world.dirty[f"read-{index:02}"] = 3 * MB
    given = world.step()
    assert len(given) >= 32 and len(set(given) & set(hot)) * 32 <= 64


def test_what_costs_no_reading_goes_whatever_was_spent(world: World) -> None:
    _known_in_use(world)  # below the bound now, after a time above it 14 seconds ago
    world.bound._cost, world.bound._cost_since = page_cache.READ_AGAIN_ABOVE_BYTES, world.now + 1
    world.file("scan", 40)
    assert world.step() == ["scan"]


def test_more_in_use_than_the_bound_is_not_read_again_at_any_rate(world: World) -> None:
    hot = _hot_at_the_floor(world, 20)  # 640 MB
    read = _read_every_second(world, hot, 150)
    assert 0 < sum(read) <= 11 * page_cache.READ_AGAIN_ABOVE_BYTES
    # And what a scan reads meanwhile still goes at once.
    peak = 0
    for second in range(30):
        world.file(f"scan-{second:02}", 200)
        world.step(1)
        world.cached.update(dict.fromkeys(hot, 32 * MB))
        peak = max(peak, world.total())
    assert peak <= 640 * MB + 2 * 200 * MB


def test_growth_that_is_not_the_databases_is_looked_into_at_the_slow_pace(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world.processes = 5500 * MB
    for index in range(10):
        world.file(f"piece-{index}", 32)  # below the ceiling
    world.step()
    Reading(world, monkeypatch, walk=1.15)

    def grows() -> bool:
        world.others += 100 * MB  # a build, or a git clone
        return _looks(world)

    assert 1 <= sum(grows() for _ in range(300)) <= 300 // 10
    # A scan of the database is still noticed, and then followed closely.
    peak = 0
    for index in range(60):
        world.file(f"scan-{index:02}", 100)
        for name in world.step(1):  # files of a sort: gone afterwards, so that a look stays as quick
            (world.root / name).unlink()
            del world.cached[name]
        peak = max(peak, world.total())
    for _ in range(15):
        world.step(1)
    # At the next regular pass at the latest: this container is above 3 GB in any case.
    assert world.total() <= page_cache.FLOOR_BYTES and peak <= 320 * MB + (INTERVAL_SECONDS + 2) * 100 * MB


def test_a_trickle_to_give_back_does_not_make_for_one_slow_look_after_the_other(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    hot = _hot_at_the_floor(world, 15)
    Reading(world, monkeypatch, walk=1.15)
    looks = 0
    for second in range(300):
        world.others += 100 * MB  # a build
        world.file(f"new-{second:03}", 1)
        looks += _looks(world)
        world.cached.update(dict.fromkeys(hot, 32 * MB))
    assert 1 <= looks <= 300 // (10 * 1.15)


def test_a_slow_look_in_several_parts_does_not_take_all_the_time(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    hot = _hot_at_the_floor(world, 16)
    for index in range(4):  # 128 MB, and none of it can go
        world.file(f"written-{index}", 32)
        world.dirty[f"written-{index}"] = 32 * MB
    walked, files = [0.0], page_cache._files

    def slowly(root: Path):
        for entry in files(root):
            world.now += 0.4  # 8 seconds, in 3 parts
            walked[0] += 0.4
            yield entry

    monkeypatch.setattr(page_cache, "_files", slowly)
    monkeypatch.setattr(page_cache.time, "monotonic", lambda: world.now)
    began = world.now
    while world.now < began + 600:
        world.step(0.5)
        world.cached.update(dict.fromkeys(hot, 32 * MB))
    # A part every 15 seconds, and one after the other only in a row of passes that help.
    assert 0.1 <= walked[0] / (world.now - began) <= 0.5


def _known_in_use(world: World) -> list[str]:
    """1,440 MB that were given back once and read again: more than the ceiling, less than the bound."""
    names = [world.file(f"busy-{index:02}", 32).name for index in range(45)]
    for _ in range(60):
        world.step()
        _read_all_again(world)
    return names


def _begin_to_give_back(world: World) -> None:
    """One pass, cut short right after the first thing it gives back."""
    world.now += INTERVAL_SECONDS
    world.given.clear()
    world.bound.run_once(lambda: bool(world.given))
    assert len(world.given) == 1 and world.given[0].startswith("cold")


def test_a_pass_that_goes_on_later_spends_the_budget_of_that_moment(world: World) -> None:
    busy = _known_in_use(world)
    world.file("cold", 40)
    _begin_to_give_back(world)
    given = world.step(INTERVAL_SECONDS)  # goes on
    world.cached.update(dict.fromkeys(busy, 32 * MB))
    world.file("scan", 300)  # makes for another pass
    given += world.step(2)
    assert "scan" in given
    assert sum(name.startswith("busy") for name in given) * 32 <= 64


def test_a_pass_that_goes_on_later_does_not_trust_its_old_numbers(world: World) -> None:
    _known_in_use(world)
    for index in range(10):
        world.file(f"cold-{index}", 100)
    _begin_to_give_back(world)
    for index in range(10):  # the kernel evicts some, PostgreSQL removes others
        world.cached[f"cold-{index}"] = 0
        if index % 2:
            (world.root / f"cold-{index}").unlink()
    assert world.total() < CEILING * 3 // 2
    given = world.step()
    assert sum(name.startswith("busy") for name in given) * 32 <= 64


def test_what_goes_away_while_a_pass_still_looks_does_not_count(world: World) -> None:
    _known_in_use(world)
    cold = [world.file(f"cold-{index}", 100).name for index in range(10)]
    world.now += INTERVAL_SECONDS
    world.opened.clear()
    world.given.clear()
    world.bound.run_once(lambda: len(world.opened) == 55)  # everything measured, nothing given back
    assert len(world.opened) == 55 and not world.given
    world.cached.update(dict.fromkeys(cold, 0))
    given = world.step()
    assert sum(name.startswith("busy") for name in given) * 32 <= 64


def test_a_budget_window_that_ends_during_the_measurement_is_over(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _known_in_use(world)
    world.bound._cost, world.bound._cost_since = 0, world.now + 1  # 14 seconds old at the next pass
    measured = world.bound._still_there

    def slowly(*args) -> dict:
        world.now += 2
        return measured(*args)

    monkeypatch.setattr(world.bound, "_still_there", slowly)
    assert len(world.step()) * 32 == 64


def test_a_look_that_always_takes_several_parts_still_holds_the_bound(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow disk: walking the folders takes longer than a pass may, and all of it is in use."""
    for index in range(60):  # 1,920 MB
        world.file(f"busy-{index:02}", 32)
    for _ in range(60):
        world.step()
        _read_all_again(world)
    seconds, files = [0.0], page_cache._files

    def slowly(root: Path):
        for entry in files(root):
            seconds[0] += 1
            yield entry

    monkeypatch.setattr(page_cache, "_files", slowly)
    monkeypatch.setattr(page_cache.time, "monotonic", lambda: seconds[0])
    totals = []
    for _ in range(4 * 24):  # a look takes 24 parts, 6 minutes
        _read_all_again(world)
        world.step()
        totals.append(world.total())
    assert sum(total <= CEILING * 3 // 2 for total in totals) >= 3  # once per look


def test_a_scan_is_noticed_from_the_lowest_point_on(world: World) -> None:
    world.others = 900 * MB
    world.file("small", 300)
    world.step()  # a small database: the next look would be due in a minute
    world.others = 0
    world.step(1)  # and now the container's whole cache is below the ceiling
    for index in range(11):
        world.file(f"scan-{index:02}", 100)
    world.step(1)
    assert world.total() <= CEILING


def test_an_empty_cache_is_a_number_too(world: World) -> None:
    counts = iter([1200 * MB, 0, 1100 * MB, 1100 * MB])  # before a pass, after it, and later
    world.cache = lambda: next(counts)
    world.file("small", 300)
    world.now += INTERVAL_SECONDS
    world.bound.run_once()
    world.now += 1
    assert _looks(world)


class Stopping:
    """An event whose waits pass on the fake clock."""

    def __init__(self, world: World, waits: int) -> None:
        self.world, self.left, self.waits = world, waits, []

    def wait(self, seconds: float) -> bool:
        self.waits.append(seconds)
        self.world.now += seconds
        self.left -= 1
        return self.left < 0

    def is_set(self) -> bool:
        return False


def test_far_above_the_bound_nothing_waits_between_passes(world: World) -> None:
    for index in range(60):
        world.file(f"piece-{index:02}", 100)
    stopping = Stopping(world, 40)
    world.now += INTERVAL_SECONDS
    world.bound.hold(stopping, pytest.fail).join(10)
    watch = page_cache.WATCH_SECONDS
    assert stopping.waits[:6] == [watch, 0, 0, 0, 0, watch]  # 1,000 MB each, down to the ceiling
    assert set(stopping.waits[5:]) == {watch}
    assert world.total() <= CEILING


def test_waits_as_usual_while_nothing_can_be_given_back(world: World) -> None:
    for index in range(60):
        world.file(f"piece-{index:02}", 100)
    world.kept = 100 * MB
    stopping = Stopping(world, 40)
    world.bound.hold(stopping, pytest.fail).join(10)
    assert set(stopping.waits) == {page_cache.WATCH_SECONDS}


def test_survives_its_errors_and_reports_the_first_in_a_row(world: World) -> None:
    calls = itertools.count(1)

    def cache() -> int:
        if next(calls) in (2, 3, 5):  # two in a row, and one more
            raise RuntimeError("not now")
        return 0

    world.cache, failures, stopping = cache, [], Stopping(world, 8)
    world.bound.hold(stopping, failures.append).join(10)
    watch = page_cache.WATCH_SECONDS
    assert next(calls) == 9 and len(failures) == 2
    assert stopping.waits == [watch, watch, INTERVAL_SECONDS, INTERVAL_SECONDS, watch, INTERVAL_SECONDS, *[watch] * 3]


def test_stops_in_the_middle_of_a_wait(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(page_cache, "WATCH_SECONDS", 3600)
    stopping = threading.Event()
    thread = FileCacheCeiling([tmp_path], memory=lambda: (0, 0)).hold(stopping, pytest.fail)
    stopping.set()
    thread.join(10)
    assert not thread.is_alive()


def _read_some_again(world: World, megabytes: int, start: int) -> int:
    """The next missing pieces from ``start`` on, as a reader that goes round and round. Returns where it stopped."""
    names = sorted(world.cached)
    for index in range(start, start + len(names)):
        name = names[index % len(names)]
        if megabytes <= 0:
            return index
        megabytes -= (32 * MB - world.cached[name]) // MB
        world.cached[name] = 32 * MB
    return start


def test_a_reader_faster_than_the_budget_cannot_push_the_cache_past_the_bound(world: World) -> None:
    for index in range(200):  # 6,400 MB in constant use
        world.file(f"piece-{index:03}", 32)
    after, given, place = [], [], 0
    for _ in range(200):
        before = world.total()
        world.step()
        after.append(world.total())
        given.append(before - world.total())
        place = _read_some_again(world, 300, place)  # between two passes, and the budget is 64
    assert all(total <= CEILING * 3 // 2 for total in after[6:])
    # Only what is over the bound goes beyond the budget: no more than was read, and one piece.
    assert max(given[7:]) <= 320 * MB + 32 * MB
    assert min(after[7:]) >= CEILING * 3 // 2 - 64 * MB - 32 * MB


class Reading:
    """Reads the database at a steady speed, also while the ceiling looks for ``walk``
    seconds, and notes the most that the container needed at any moment."""

    def __init__(self, world: World, monkeypatch: pytest.MonkeyPatch, walk: float = 0.05) -> None:
        self.world, self.speed, self.read = world, 0, self.new
        self.peak = self.walked = self.count = 0
        files = page_cache._files

        def slowly(root: Path):
            entries = list(files(root))
            for entry in entries:
                self.walked += walk / len(entries)
                self.passes(walk / len(entries))
                yield entry

        monkeypatch.setattr(page_cache, "_files", slowly)
        monkeypatch.setattr(page_cache.time, "monotonic", lambda: world.now)

    def passes(self, seconds: float) -> None:
        self.world.now += seconds
        if self.speed:
            self.read(int(self.speed * seconds * MB))
        self.peak = max(self.peak, self.world.processes + self.world.total())

    def new(self, size: int) -> None:
        """For the first time: into files of 32 MB."""
        while size > 0:
            name, part = f"new-{self.count // (32 * MB):04}", min(size, 32 * MB - self.count % (32 * MB))
            if name not in self.world.cached:
                self.world.file(name, 0)
            self.world.cached[name] += part
            self.count, size = self.count + part, size - part

    def round_and_round(self, size: int) -> None:
        """All files, one after the other, and then again."""
        names = sorted(self.world.cached)
        while size > 0:
            name, begun = names[self.count // (32 * MB) % len(names)], self.count % (32 * MB)
            part = min(size, 32 * MB - begun)
            self.world.cached[name] = min(32 * MB, max(self.world.cached[name], begun) + part)
            self.count, size = self.count + part, size - part

    def go_on(self, seconds: float, speed: int = 0) -> int:
        """As the thread does it; the highest total of this time in MB."""
        self.peak, self.speed, end = 0, speed, self.world.now + seconds
        while self.world.now < end:
            self.passes(page_cache.WATCH_SECONDS)
            while self.world.bound.run_once():
                pass
        return self.peak // MB


def test_a_repeated_scan_does_not_push_the_container_past_3_gb(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world.processes, reading = 1250 * MB, Reading(world, monkeypatch)
    for index in range(200):  # 6,400 MB
        world.file(f"piece-{index:03}", 0)
    reading.read = reading.round_and_round
    assert reading.go_on(300, speed=105) < 3 * 1024


def test_nor_does_a_very_fast_one_until_the_first_look_is_over(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    _hot_at_the_floor(world, 16)
    world.processes, reading = 2176 * MB, Reading(world, monkeypatch, walk=0.25)
    reading.go_on(30)
    assert reading.go_on(20, speed=320) < 3 * 1024


def test_what_was_being_written_before_does_not_keep_it_from_looking(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _hot_at_the_floor(world, 11)
    world.file("written", 32)
    world.dirty["written"] = 32 * MB
    world.processes, reading = 2544 * MB, Reading(world, monkeypatch)
    reading.go_on(15)
    world.dirty.clear()
    assert reading.go_on(20, speed=160) < 3 * 1024


def test_nor_do_25_agents_that_start(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    _known_in_use(world)  # the cache stands at its bound
    world.processes, reading = 1150 * MB, Reading(world, monkeypatch, walk=0.1)
    peaks = []
    for _ in range(40):
        world.processes = min(world.processes + 60 * MB, 1750 * MB)
        peaks.append(reading.go_on(1, speed=190))
    assert max(peaks) < 3 * 1024


def test_what_the_agents_take_near_3_gb_is_noticed_without_any_reading(world: World) -> None:
    _known_in_use(world)
    world.processes = 1300 * MB
    world.step()
    world.processes = 1600 * MB
    assert world.step(0.5)


@pytest.mark.parametrize("idle", [0.5, 5, 40])
@pytest.mark.parametrize("walk", [0.05, 1, 2])
def test_a_scan_that_goes_on_is_noticed_whatever_was_looked_at_in_between(
    world: World, monkeypatch: pytest.MonkeyPatch, walk: float, idle: float,
) -> None:
    hot = _hot_at_the_floor(world, 16)
    for index in range(2):  # 64 MB, and none of it can go
        world.file(f"written-{index}", 32)
        world.dirty[f"written-{index}"] = 32 * MB
    world.processes, reading = 2176 * MB, Reading(world, monkeypatch, walk)
    reading.go_on(3, speed=100)
    reading.go_on(idle)
    world.file("tail", 1)
    reading.go_on(idle)
    world.cached.update(dict.fromkeys(hot, 32 * MB))
    # What is read during a walk of two seconds is more than is kept free for it.
    assert reading.go_on(60, speed=105) < 3 * 1024 + (walk > 1) * walk * 105


@pytest.mark.parametrize("walk", [4, 8])
def test_a_look_in_several_parts_goes_on_while_a_scan_adds_files(
    world: World, monkeypatch: pytest.MonkeyPatch, walk: float,
) -> None:
    _hot_at_the_floor(world, 16)
    world.processes, reading = 2176 * MB, Reading(world, monkeypatch, walk)
    # Twice what is read during one look, and not more with every part of it.
    assert reading.go_on(120, speed=105) < 3 * 1024 + 2 * walk * 105


def test_a_small_excess_near_3_gb_is_noticed(world: World) -> None:
    hot = _hot_at_the_floor(world, 17)  # 544 MB
    world.processes = 2544 * MB
    assert world.step()
    world.cached.update(dict.fromkeys(hot, 32 * MB))
    assert world.step(0.5)


@pytest.mark.parametrize("written", [0, 6])
def test_a_small_hot_set_near_3_gb_is_not_read_over_and_over(world: World, written: int) -> None:
    hot = _hot_at_the_floor(world, 18)  # 576 MB
    world.processes = 2400 * MB
    for index in range(written):  # with these 192 MB, 3 GB are out of reach
        world.file(f"written-{index}", 32)
        world.dirty[f"written-{index}"] = 32 * MB
    read = 0
    for _ in range(600):
        world.step(0.5)
        read += sum(32 * MB - world.cached[name] for name in hot)
        world.cached.update(dict.fromkeys(hot, 32 * MB))
    assert 0 < read <= (300 // 15 + 1) * page_cache.READ_AGAIN_ABOVE_BYTES


def test_but_where_the_rest_alone_needs_that_much_what_is_in_use_keeps_its_budget(world: World) -> None:
    hot = _hot_at_the_floor(world, 32)  # 1 GB
    world.processes = 2800 * MB
    read = _read_every_second(world, hot, 150)
    assert 0 < sum(read) <= 11 * page_cache.READ_AGAIN_ABOVE_BYTES


def test_all_that_was_given_back_counts_until_it_is_read_again(world: World) -> None:
    world.bound._ceiling = 0
    names = [world.file(f"piece-{index}", 32).name for index in range(3)]
    assert len(world.step()) == 3
    world.cached = dict.fromkeys(names, 1 * MB)
    assert len(world.step()) == 3
    world.cached = dict.fromkeys(names, 32 * MB)
    assert len(world.step()) == 2  # 32 MB each, and not the 1 MB of the last time
    assert [world.bound._pieces[str(world.root / name), 0].again for name in names if world.cached[name]] == [32 * MB]


def test_what_the_kernel_keeps_may_be_what_was_read_again(world: World) -> None:
    world.bound._ceiling = 0
    names = [world.file(f"piece-{index:02}", 4).name for index in range(60)]
    assert len(world.step()) == 60
    # 4 MB of each are read again and written to, and 28 MB are read for the first time.
    world.cached, world.dirty = dict.fromkeys(names, 32 * MB), dict.fromkeys(names, 4 * MB)
    world.kept = 4 * MB
    while world.step():
        pass
    assert set(world.cached.values()) == {4 * MB}
    # Now they are on disk. Each still costs its 4 MB, and one pass gives back no more than 64 MB.
    world.dirty.clear()
    world.kept = 0
    given = world.step()
    assert len(given) == 16
    assert {world.bound._pieces[str(world.root / name), 0].again for name in given} == {0}


def test_never_counts_more_than_is_missing(world: World) -> None:
    world.bound._ceiling, chance = 0, random.Random(1)
    names = [world.file(f"piece-{index}", 32).name for index in range(4)]
    for _ in range(3000):
        for name in chance.sample(names, 2):  # read, or evicted by the kernel itself
            world.cached[name] = chance.randrange(33) * MB
        world.kept = chance.choice((0, 0, chance.randrange(33) * MB))
        world.step(chance.choice((15, 15, 15, 2000)))
        for piece in world.bound._pieces.values():
            assert 0 <= piece.given <= 32 * MB - piece.cached
            assert 0 <= piece.again <= 32 * MB - piece.given


def test_a_shortened_or_replaced_file_is_not_held_to_its_past(world: World) -> None:
    world.bound._ceiling = 0
    names = [world.file(name, 32).name for name in ("released", "idle", "replaced")]
    assert len(world.step()) == 3
    for name in names[:2]:
        os.truncate(world.root / name, 2 * MB)
        world.cached[name] = 1 * MB
    pieces = {name: (str(world.root / name), 0) for name in names}
    world.kept = 0
    world.step()
    assert world.bound._pieces[pieces["released"]].given == 2 * MB  # all there is of it
    # Below the ceiling nothing is given back, so only time can correct these.
    world.bound._ceiling = CEILING
    world.bound._pieces[pieces["idle"]] = page_cache._Piece(cached=1 * MB, clean=1 * MB, grew=world.now, given=31 * MB)
    world.cached["idle"] = 1 * MB
    (world.root / "replaced").unlink()
    world.file("replaced", 0)
    for _ in range(61):
        world.step(60)
    assert world.bound._pieces[pieces["idle"]].given == 0
    assert set(world.bound._pieces) == {pieces["idle"]}


def test_what_changed_since_the_look_waits_for_the_next(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A slow pass gives back some passes after it looked."""
    for index in range(128):
        world.file(f"piece-{index:03}", 16)
    compare = world.bound._compare

    def meanwhile(*args) -> None:
        compare(*args)
        for index in range(100):  # a scan of the database reads on
            world.cached[f"piece-{index:03}"] = 32 * MB
        for index in range(100, 110):
            world.dirty[f"piece-{index:03}"] = 1 * MB  # a write starts
        for index in range(110, 120):
            world.cached[f"piece-{index:03}"] = 4 * MB  # the kernel took some itself

    monkeypatch.setattr(world.bound, "_compare", meanwhile)
    assert set(world.step()) == {f"piece-{index:03}" for index in range(110, 128)}
    assert {world.bound._pieces[str(world.root / f"piece-{index:03}"), 0].given for index in range(110, 120)} == {4 * MB}
    monkeypatch.setattr(world.bound, "_compare", compare)
    before = world.total()
    world.step()
    assert 0 < before - world.total() <= 1024 * MB


def test_read_in_part_and_then_idle_counts_once(world: World) -> None:
    """Pages that merely stay cached were not read again."""
    for index in range(40):
        world.file(f"piece-{index:03}", 32)
    given = world.step()
    for name in given:
        world.cached[name] = 1 * MB
    for _ in range(40):
        world.step()
    assert {world.bound._pieces[str(world.root / name), 0].again for name in given} == {1 * MB}


def test_all_pieces_filling_up_slowly_are_held_near_the_ceiling(world: World) -> None:
    """Reads spread over every file, as an index lookup's are, up to the read-again budget."""
    for index in range(200):
        world.file(f"piece-{index:03}", 1)
    peak = 0
    for step in range(4 * 240):
        for index in range(60):  # 60 MB between two passes
            name = f"piece-{(step * 60 + index) % 200:03}"
            world.cached[name] = min(32 * MB, world.cached[name] + MB)
        world.step()
        peak = max(peak, world.total())
    assert peak <= CEILING * 1.1


def test_a_piece_postgresql_is_writing_is_left_to_its_checkpoint(world: World) -> None:
    world.file("written", 2000)
    world.dirty["written"] = 500 * MB
    assert world.step() == []


def test_only_read_only_descriptors_that_refuse_links(world: World, tmp_path: Path) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    (outside / "target").write_bytes(b"x" * MB)
    world.cached["target"] = world.cached["link"] = 5000 * MB
    (world.root / "link").symlink_to(outside / "target")
    (world.root / "folder").symlink_to(outside, target_is_directory=True)
    os.mkfifo(world.root / "pipe")
    for name in ("piece-1", "piece-2"):
        world.file(name, 600)
    assert len(world.step()) == 1
    assert {name for name, _ in world.opened} == {"piece-1", "piece-2"}
    for _, flags in world.opened:
        assert flags & os.O_ACCMODE == os.O_RDONLY
        assert flags & os.O_NOFOLLOW
        assert not flags & (os.O_CREAT | os.O_TRUNC | os.O_APPEND)
    # A name that turns into a link between the listing and the open is refused too.
    with pytest.raises(OSError), page_cache._opened(str(world.root / "link")):
        pass


def test_a_slow_pass_stops_in_time_and_goes_on_at_the_next(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    for index in range(40):
        world.file(f"piece-{index:03}", 100)
    clock = iter(range(10**6))  # every file takes a second
    monkeypatch.setattr(page_cache.time, "monotonic", lambda: float(next(clock)))
    looked: list[str] = []
    for _ in range(200):
        world.opened.clear()
        world.step()
        if not world.given:  # before the first is given back, all 40 are measured in one go
            assert len(world.opened) <= page_cache.PASS_SECONDS
        looked += [name for name, _ in world.opened]
        if world.total() <= CEILING:
            break
    assert world.total() <= CEILING
    assert len(set(looked[:40])) == 40  # went on, instead of starting over


def test_stops_between_files_when_the_worker_stops(world: World) -> None:
    for index in range(40):
        world.file(f"piece-{index:03}", 100)
    world.now += INTERVAL_SECONDS
    world.bound.run_once(lambda: len(world.opened) >= 5)
    assert len(world.opened) == 5 and world.given == []


def test_files_postgresql_removes_shortens_or_replaces_during_a_pass(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for index in range(20):
        world.file(f"piece-{index:02}", 100)
    measured = world.bound._still_there

    def meanwhile(*args) -> int:
        """After the last measurement, before anything is given back."""
        there = measured(*args)
        for index in range(5):
            (world.root / f"piece-{index:02}").unlink()
        for index in range(5, 10):
            os.truncate(world.root / f"piece-{index:02}", 0)
        for index in range(10, 15):
            (world.root / f"piece-{index:02}").unlink()
            (world.root / f"piece-{index:02}").symlink_to(world.root / "piece-19")
        return there

    monkeypatch.setattr(world.bound, "_still_there", meanwhile)
    given = world.step()
    assert given and not {f"piece-{index:02}" for index in (*range(5), *range(10, 15))} & set(given)
    monkeypatch.setattr(world.bound, "_still_there", measured)
    world.step()  # and the next pass simply sees what there is


def test_one_line_for_something_notable_and_not_every_pass(world: World) -> None:
    for index in range(200):
        world.file(f"piece-{index:03}", 100)
        world.step()
    assert len(world.lines) == 1 and "gave back" in world.lines[0] and "in use" not in world.lines[0]
    assert "piece" not in world.lines[0] and str(world.root) not in world.lines[0]


def test_a_folder_of_another_account_or_none_is_skipped(tmp_path: Path) -> None:
    assert list(page_cache._files(tmp_path / "missing")) == []
    if os.geteuid() != 0:
        (tmp_path / "theirs").mkdir(mode=0o000)
        assert list(page_cache._files(tmp_path / "theirs")) == []


@pytest.mark.parametrize("own, present, expected", [
    ("0::/\n", True, (4249, 751)),
    ("0::/system.slice/docker-1.scope\n", True, (4249, 751)),  # the host's cgroup namespace
    ("0::/\n", False, None),  # the machine's own root group: no container
    ("12:memory:/docker/1\n11:cpu:/docker/1\n0::/docker/1\n", True, None),  # cgroup v1
], ids=["container", "host-namespace", "no-container", "v1"])
def test_reads_the_containers_memory(
    tmp_path: Path, own: str, present: bool, expected: tuple[int, int] | None,
) -> None:
    group = tmp_path / "cgroup" / own.strip().rpartition("::/")[2]
    group.mkdir(parents=True)
    (group / "memory.stat").write_text("anon 1\nactive_file 4242\ninactive_file 7\n")
    if present:
        (group / "memory.current").write_text("5000\n")
    record = tmp_path / "self"
    record.write_text(own)
    assert page_cache.container_memory(tmp_path / "cgroup", record) == expected
    assert page_cache.container_memory(tmp_path / "nowhere", record) is None


def _cached(bound: FileCacheCeiling, path: Path) -> int:
    seen: dict = {}
    bound._look_at(str(path), seen)
    return sum(cached for cached, _clean in seen.values())


@pytest.mark.parametrize("measure", ["cachestat", "mincore"])
def test_the_kernel_really_lets_go_and_the_data_stays(tmp_path: Path, measure: str) -> None:
    path, data = tmp_path / "segment", os.urandom(8 * MB)
    path.write_bytes(data)
    with path.open("rb") as stream:
        os.fsync(stream.fileno())
        stream.read()
    modified = path.stat().st_mtime_ns
    bound = FileCacheCeiling([tmp_path], ceiling=MB, memory=lambda: (10 * MB, 0), clock=lambda: 0.0)
    if measure == "mincore":
        bound._measure = page_cache._mincore
    if _cached(bound, path) < 8 * MB:
        pytest.skip("this filesystem does not use the page cache")
    bound.run_once()
    assert _cached(bound, path) == 0
    assert path.read_bytes() == data
    assert path.stat().st_mtime_ns == modified


def test_forgets_what_the_kernel_evicted_itself(tmp_path: Path) -> None:
    """Its entries for those pages made one look take a CPU second on a large database."""
    path, size = tmp_path / "segment", 4 * MB
    path.write_bytes(os.urandom(size))
    libc = page_cache._libc()
    libc.madvise.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]

    def pages(fd: int) -> tuple[int, int]:
        """Cached, and entries of evicted ones; (0, 0) without cachestat."""
        result = page_cache._Stat()
        area = ctypes.byref(page_cache._Range(0, size))
        libc.syscall(page_cache._SYS_CACHESTAT, fd, area, ctypes.byref(result), 0)
        return result.cache, result.evicted

    with path.open("r+b") as stream:
        os.fsync(stream.fileno())
        address = libc.mmap(None, size, 1, 1, stream.fileno(), 0)
        ctypes.string_at(address, size)
        for _ in range(20):
            libc.madvise(address, size, 21)  # MADV_PAGEOUT: evicted as under memory pressure
            left, entries = pages(stream.fileno())
            if not left:
                break
            time.sleep(0.05)  # it passes over a page that is in use at that moment
        libc.munmap(address, size)
        if left or not entries:
            pytest.skip("this kernel or filesystem does not evict on request")
        bound = FileCacheCeiling([tmp_path], memory=lambda: None)
        assert _cached(bound, path) == 0
        assert pages(stream.fileno()) == (0, 0)


def test_a_kernel_without_cachestat_falls_back_to_mincore(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "segment").write_bytes(b"x" * 4 * MB)
    monkeypatch.setattr(page_cache, "_SYS_CACHESTAT", 100_000)
    bound = FileCacheCeiling([tmp_path], memory=lambda: None)
    assert _cached(bound, tmp_path / "segment") == 4 * MB
    assert bound._measure is page_cache._mincore


class Chats:
    """A Claude projects folder, and which of its files are given back."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
        self.projects, self.now, self.names = root / "projects", 0.0, {}
        (self.projects / "-project").mkdir(parents=True)
        self.given: list[str] = []
        self.transcripts = Transcripts(clock=lambda: self.now)
        monkeypatch.setattr(page_cache.os, "posix_fadvise", lambda fd, *_: self.given.append(
            os.path.relpath(os.readlink(f"/proc/self/fd/{fd}"), os.path.realpath(self.projects))))

    def write(self, name: str, quiet: float) -> None:
        path = self.projects / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        os.utime(path, (time.time() - quiet,) * 2)

    def step(self, projects: Path | None = None) -> list[str]:
        self.now += page_cache._TRANSCRIPT_QUIET_SECONDS
        self.given.clear()
        self.transcripts.run_once(projects or self.projects)
        return sorted(self.given)


@pytest.fixture
def chats(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Chats:
    return Chats(monkeypatch, tmp_path)


def test_a_transcript_is_given_back_once_when_its_turn_is_over(chats: Chats) -> None:
    chats.write("-project/old.jsonl", quiet=86400)
    chats.write("-project/mine.jsonl", quiet=0)
    assert chats.step() == ["-project/old.jsonl"]  # after a start: everything older
    chats.write("-project/mine.jsonl", quiet=70)
    assert chats.step() == ["-project/mine.jsonl"]
    assert chats.step() == []
    # The chat is resumed: left alone while it is written to, and given back after.
    chats.write("-project/mine.jsonl", quiet=1)
    assert chats.step() == []
    chats.write("-project/mine.jsonl", quiet=65)
    assert chats.step() == ["-project/mine.jsonl"]


def test_a_transcript_that_could_not_be_given_back_is_tried_again(
    chats: Chats, monkeypatch: pytest.MonkeyPatch,
) -> None:
    chats.write("-project/a.jsonl", quiet=86400)
    advise = page_cache.os.posix_fadvise

    def failing(*_args) -> None:
        raise OSError("not now")

    monkeypatch.setattr(page_cache.os, "posix_fadvise", failing)
    assert chats.step() == []
    monkeypatch.setattr(page_cache.os, "posix_fadvise", advise)
    assert chats.step() == ["-project/a.jsonl"]
    assert chats.step() == []


def test_only_transcripts_and_never_through_a_link_below_the_projects_folder(chats: Chats, tmp_path: Path) -> None:
    for name in ("-project/a.jsonl", "-project/a/subagents/agent-1.jsonl", "-project/a/subagents/deeper/agent-2.jsonl",
                 "-project/a/tool-results/image.png", "-project/a/tool-results/rows.jsonl", "-project/a.txt", "top.jsonl"):
        chats.write(name, quiet=86400)
    outside = tmp_path / "outside"
    (outside / "a").mkdir(parents=True)
    for path in (outside / "b.jsonl", outside / "a" / "c.jsonl"):
        path.write_bytes(b"x")
        os.utime(path, (0, 0))
    (chats.projects / "-linked").symlink_to(outside, target_is_directory=True)
    (chats.projects / "-project" / "link.jsonl").symlink_to(outside / "b.jsonl")
    wanted = ["-project/a.jsonl", "-project/a/subagents/agent-1.jsonl", "-project/a/subagents/deeper/agent-2.jsonl"]
    assert chats.step() == wanted
    # The folder itself may be a link: extra sign-ins share one.
    chats.transcripts = Transcripts(clock=lambda: chats.now)
    (tmp_path / "shared").symlink_to(chats.projects, target_is_directory=True)
    assert chats.step(tmp_path / "shared") == wanted


@pytest.mark.asyncio
async def test_the_loop_survives_a_failing_step(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    ran: list[str] = []

    def broken() -> None:
        ran.append("broken")
        raise OSError("disk went away")

    monkeypatch.setattr(worker_memory, "_steps", lambda _stop: {"one": broken, "two": lambda: ran.append("two")})
    monkeypatch.setattr(page_cache, "INTERVAL_SECONDS", 0.001)
    task = asyncio.create_task(worker_memory.maintain_worker_memory())
    try:
        async with asyncio.timeout(10):
            while ran.count("two") < 3:
                await asyncio.sleep(0.005)
    finally:
        task.cancel()
    assert ran[:4] == ["broken", "two", "broken", "two"]
    assert len([record for record in caplog.records if record.levelname == "WARNING"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("container, isolated", [(True, False), (True, True), (False, False)])
async def test_files_are_bounded_only_in_a_container(
    monkeypatch: pytest.MonkeyPatch, container: bool, isolated: bool,
) -> None:
    monkeypatch.setenv("SHUFFLE_AGENT_ISOLATION", "on" if isolated else "off")
    monkeypatch.setattr(worker_memory, "container_marker_present", lambda: container)
    started = []

    async def start(*command, **_):
        started.append(command)
        raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    with contextlib.suppress(asyncio.CancelledError):
        await worker_memory._hold_file_cache()
    folders = map(str, page_cache.postgres_folders(worker_memory.settings.effective_data_dir))
    wanted = (sys.executable, "-I", page_cache.__file__, *folders)
    assert started == ([wanted] if container and not isolated else [])  # isolated: the supervisor does it
    names = set(worker_memory._steps(lambda: False))
    assert "idle database connections" in names
    assert any(name.startswith("finished transcripts") for name in names) is container


def test_transcripts_of_a_moved_cli_home_are_given_back_too(chats: Chats, monkeypatch: pytest.MonkeyPatch) -> None:
    home = chats.projects.parent / "home"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    monkeypatch.setattr(worker_memory.settings, "claude_projects_dir", chats.projects)
    monkeypatch.setattr(worker_memory, "container_marker_present", lambda: True)

    def sweep() -> list[str]:
        chats.given.clear()
        steps = [step for name, step in worker_memory._steps(lambda: False).items() if "transcripts" in name]
        for step in steps:
            step()
        return sorted(chats.given)

    chats.write("-project/a.jsonl", quiet=86400)
    chats.write("../home/projects/-project/b.jsonl", quiet=86400)
    assert sweep() == ["-project/a.jsonl", "../home/projects/-project/b.jsonl"]
    # One folder by two names is looked at once.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / "linked"))
    (home / "linked").mkdir()
    (home / "linked" / "projects").symlink_to(chats.projects, target_is_directory=True)
    assert sweep() == ["-project/a.jsonl"]


@pytest.mark.asyncio
async def test_a_running_step_hears_that_the_worker_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancelling the task alone would leave its thread scanning."""
    running, stopped = threading.Event(), threading.Event()

    def steps(stop):
        def slow() -> None:
            running.set()
            while not stop():
                time.sleep(0.005)
            stopped.set()
        return {"slow": slow}

    monkeypatch.setattr(worker_memory, "_steps", steps)
    monkeypatch.setattr(page_cache, "INTERVAL_SECONDS", 0.001)
    task = asyncio.create_task(worker_memory.maintain_worker_memory())
    assert await asyncio.to_thread(running.wait, 10)
    task.cancel()
    assert await asyncio.to_thread(stopped.wait, 10)


async def _until(what, seconds: float = 20):
    async with asyncio.timeout(seconds):
        while not (found := what()):
            await asyncio.sleep(0.01)
    return found


def _child(command: list[str], parent: int | None = None) -> int | None:
    """The process that holds the ceiling."""
    for child in psutil.Process(parent).children():
        with contextlib.suppress(psutil.Error):  # one that an earlier test left may just be ending
            if child.cmdline()[1:] == command[1:]:
                return child.pid
    return None


async def _ended(task: asyncio.Task) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


@pytest.fixture
def ceiling_command(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    command = [sys.executable, "-I", page_cache.__file__, str(tmp_path)]
    monkeypatch.setattr(worker_memory, "_ceiling_command", lambda: command)
    monkeypatch.setattr(worker_memory, "_steps", lambda _stop: {})
    return command


@pytest.mark.asyncio
async def test_the_ceiling_gets_no_secrets_and_ends_with_the_loop(
    ceiling_command: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SECRET_KEY", "not for others")
    task = asyncio.create_task(worker_memory.maintain_worker_memory())
    child = await _until(lambda: _child(ceiling_command))
    assert Path(f"/proc/{child}/environ").read_bytes() == b""
    assert os.getpriority(os.PRIO_PROCESS, child) == os.getpriority(os.PRIO_PROCESS, 0)
    assert os.getpgid(child) == os.getpgid(0)  # so what stops the app stops it as well
    began = time.monotonic()
    await _ended(task)
    assert not psutil.pid_exists(child)  # nor is it a zombie
    assert time.monotonic() - began < 2


@pytest.mark.asyncio
async def test_the_ceiling_starts_again_when_it_dies(
    ceiling_command: list[str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(page_cache, "INTERVAL_SECONDS", 0.01)
    task = asyncio.create_task(worker_memory.maintain_worker_memory())
    try:
        for _ in range(3):
            child = await _until(lambda: _child(ceiling_command))
            os.kill(child, signal.SIGKILL)
            await _until(lambda child=child: not psutil.pid_exists(child))
    finally:
        await _ended(task)
    told = [record for record in caplog.records if "ended with -9" in record.getMessage()]
    assert [record.levelname for record in told[:2]] == ["WARNING", "DEBUG"]
    assert [record.args[1] for record in told[:2]] == [0.01, 0.02]  # growing pauses


@pytest.mark.asyncio
async def test_the_rest_goes_on_when_the_ceiling_cannot_start(
    ceiling_command: list[str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    ceiling_command[0] = "/no/such/python"
    ran: list[int] = []
    monkeypatch.setattr(worker_memory, "_steps", lambda _stop: {"one": lambda: ran.append(1)})
    monkeypatch.setattr(page_cache, "INTERVAL_SECONDS", 0.001)
    task = asyncio.create_task(worker_memory.maintain_worker_memory())
    try:
        await _until(lambda: len(ran) >= 20)
    finally:
        await _ended(task)
    assert len([record for record in caplog.records if record.levelname == "WARNING"]) == 1


@pytest.mark.asyncio
async def test_a_stop_of_the_whole_group_is_no_failure(
    ceiling_command: list[str], caplog: pytest.LogCaptureFixture,
) -> None:
    task = asyncio.create_task(worker_memory.maintain_worker_memory())
    child = await _until(lambda: _child(ceiling_command))

    def ignored() -> int:
        fields = dict(line.split(":", 1) for line in Path(f"/proc/{child}/status").read_text().splitlines())
        return int(fields["SigIgn"], 16) >> signal.SIGTERM - 1 & 1

    await _until(ignored)
    os.kill(child, signal.SIGTERM)  # the supervisor sends it to the app and to this one
    await asyncio.sleep(0.2)
    await _ended(task)
    assert not psutil.pid_exists(child)
    assert not [record for record in caplog.records if record.levelname == "WARNING"]


def test_the_ceiling_ends_when_the_app_is_killed(ceiling_command: list[str], tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[2]
    code = ("import asyncio, sys\nfrom app.core import worker_memory\n"
            "worker_memory._ceiling_command = lambda: sys.argv[1:]\n"
            "asyncio.run(worker_memory._hold_file_cache())\n")
    app = subprocess.Popen([sys.executable, "-c", code, *ceiling_command], cwd=root,
                           env={**os.environ, "PYTHONPATH": str(root), "DATA_DIR": str(tmp_path)})
    try:
        ceiling = psutil.Process(asyncio.run(_until(lambda: _child(ceiling_command, app.pid), 60)))
    finally:
        app.kill()  # SIGKILL: nothing of it gets to clean up
        app.wait()
    # In a container without an init nobody may collect it.
    def ended() -> bool:
        try:
            return ceiling.status() == psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return True

    asyncio.run(_until(ended))


@pytest.mark.asyncio
async def test_a_look_is_quick_while_the_app_computes(
    ceiling_command: list[str], tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """What it was moved out of the app for: there each of these files cost a turn at the interpreter."""
    caplog.set_level(logging.INFO)
    files, timer = tmp_path / "files", tmp_path / "timer.py"
    files.mkdir()
    for index in range(1000):
        with (files / f"{index}").open("wb") as stream:
            stream.truncate(MB)
    timer.write_text(
        "import importlib.util, itertools, sys, time\n"
        f"spec = importlib.util.spec_from_file_location('ceiling', {page_cache.__file__!r})\n"
        "ceiling = sys.modules['ceiling'] = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(ceiling)\n"
        f"look = ceiling.FileCacheCeiling([ceiling.Path({str(files)!r})])._look_and_give_back()\n"
        "began = time.monotonic()\n"
        "parts = sum(1 for _ in look)\n"
        "print('[FileCache] looked at', parts, 'in', time.monotonic() - began, flush=True)\n"
        "sys.stdin.read()\n")
    ceiling_command[2:] = [str(timer)]
    done = threading.Event()

    def compute() -> None:
        while not done.is_set():
            sum(number * number for number in range(1000))

    busy = threading.Thread(target=compute)
    busy.start()
    task = asyncio.create_task(worker_memory.maintain_worker_memory())
    try:
        [line] = await _until(lambda: [r.getMessage() for r in caplog.records if "looked at" in r.getMessage()], 60)
    finally:
        await _ended(task)
        done.set()
        busy.join()
    assert line.split()[3] == "1000"
    assert float(line.split()[-1]) < page_cache.PASS_SECONDS  # 0.02 s, and 18 as a thread of the app
