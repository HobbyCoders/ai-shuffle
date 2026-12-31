"""Hold down the part of the container's memory that is only cached files.

Linux keeps every file page it ever read or wrote until memory runs short, and
Docker counts the pages used more than once as the container's memory. On a
machine with free RAM that becomes most of what a worker seems to use: one with
3.7 GB of its own memory showed 19 GB, nearly all of it PostgreSQL's files and
finished Claude transcripts. The cgroup is read-only from inside the container,
so the kernel cannot be told a limit.

Two parts, both started with the app and needing nobody:

* :class:`Transcripts` gives a Claude CLI transcript's pages back once nobody writes
  to it any more. Nothing reads them again until that chat is resumed.
* :class:`FileCacheCeiling` keeps PostgreSQL's files at about CEILING_BYTES, and at less
  while the rest of the container needs the memory, in small steps every few seconds:
  no slow climb and no big clear.

Both open files read-only and call posix_fadvise(POSIX_FADV_DONTNEED). No content
changes; a page needed again is read from the disk again. For pages not on disk yet
the call can start the kernel's own write-out early, so a file being written is left
alone where the kernel tells (cachestat, 6.5 and newer; mincore cannot).

Linux containers only. Standard library only: the app runs this file as a process of its
own for the ceiling (app/core/worker_memory.py). With agent isolation on, the container
supervisor runs the ceiling, as the app's account cannot open PostgreSQL's files.
"""
from __future__ import annotations

import contextlib
import ctypes
import functools
import itertools
import logging
import math
import os
import re
import signal
import stat
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = 15.0
CEILING_BYTES = 1024**3
# What the container is to stay below. The bound aims lower, as some more is read before
# a pass follows and while it works: 200 MB a second when 25 agents start.
MOST_BYTES = 3 * 1024**3
TOTAL_BYTES = MOST_BYTES - 384 * 1024**2
# From here on the ceiling looks again after every few MB, and gives back at any price.
NEAR_BYTES = MOST_BYTES - 192 * 1024**2
_NEAR_STEP_BYTES = 32 * 1024**2
# The bound, 1.5 times the ceiling, never falls below this, whatever the rest needs.
FLOOR_BYTES = 512 * 1024**2
# A large scan reads several GB before the next pass is due: maintenance does after
# every start. So this often, the container's own count tells whether a pass comes early.
WATCH_SECONDS = 0.5
# But not before it rested ten times as long as it worked, or this long where that is
# quick, unless the container comes near MOST_BYTES. What was just written can go by then.
RETRY_SECONDS = 2.0
# What one pass may take. It goes on where it stopped at the next one.
PASS_SECONDS = 3.0
PASS_BYTES = 1024**3
# And what it may cost the disk: bytes that were read again after they were last
# given back, and so probably will be once more. This bounds repeated reading on any
# disk. A worker that keeps reading more than that may stand above the ceiling, by up
# to half of it. Above that, the bound, it may cost more; and from NEAR_BYTES on only what
# was given back within these 15 seconds counts, where that can hold MOST_BYTES at all.
# Per INTERVAL_SECONDS, however many passes there are in it. A bound that fell comes
# back at the pace of the first one.
READ_AGAIN_BYTES = 64 * 1024**2
READ_AGAIN_ABOVE_BYTES = 1024**3
# How long to wait for what was given back to be read again.
_REMEMBER_SECONDS = 3600.0
# Looked at less often while the cache is below half the ceiling.
_QUIET_SECONDS = 60.0
# Files are handled in pieces: a 1 GB PostgreSQL segment usually has a busy part
# and a part nobody reads.
PIECE_BYTES = 32 * 1024**2
_SMALLEST_BYTES = 64 * 1024
_NOTABLE_BYTES = 1024**3
_LOG_SECONDS = 6 * 3600.0

# A turn's last pages reach the disk within 30 seconds; until then the kernel cannot
# let go of them. A chat that goes on after a pause is given back again after it.
_TRANSCRIPT_QUIET_SECONDS = 60.0
_TRANSCRIPT = re.compile(r"[^/]+/[^/]+(/subagents/.+)?\.jsonl")  # not the tool results beside them

_SYS_CACHESTAT = 451  # The same number on every architecture; kernel 6.5 or newer.
_CGROUP = Path("/sys/fs/cgroup")
_PAGE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096


def container_memory(root: Path = _CGROUP, own: Path = Path("/proc/self/cgroup")) -> tuple[int, int] | None:
    """(file cache, everything else) of the container, or None: cgroup v1, no container,
    not readable."""
    try:
        line = own.read_text().strip()
        if not line.startswith("0::/") or "\n" in line:
            return None
        directory = root / line[len("0::/"):]
        # The machine's own root group has no memory.current: that is not a container.
        used = int((directory / "memory.current").read_text())
        fields = dict(entry.split() for entry in (directory / "memory.stat").read_text().splitlines())
        cache = int(fields["active_file"]) + int(fields["inactive_file"])
        return cache, max(0, used - cache)
    except (OSError, ValueError, KeyError):
        return None


class _Range(ctypes.Structure):
    _fields_ = [("off", ctypes.c_uint64), ("len", ctypes.c_uint64)]


class _Stat(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint64) for name in (
        "cache", "dirty", "writeback", "evicted", "recently_evicted")]


@functools.cache
def _libc():
    libc = ctypes.CDLL(None, use_errno=True)
    libc.mmap.restype = ctypes.c_void_p
    libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int,
                          ctypes.c_int, ctypes.c_int64]
    libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    libc.mincore.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_char_p]
    return libc


def _cachestat(fd: int, offset: int, length: int) -> tuple[int, int]:
    """(cached bytes, of which not yet on disk)."""
    result = _Stat()
    if _libc().syscall(_SYS_CACHESTAT, fd, ctypes.byref(_Range(offset, length)), ctypes.byref(result), 0) != 0:
        raise OSError(ctypes.get_errno(), "cachestat failed")
    return result.cache * _PAGE, (result.dirty + result.writeback) * _PAGE


def _mincore(fd: int, offset: int, length: int) -> tuple[int, int]:
    """Before kernel 6.5. Mapping a file reads nothing. Dirty pages look like clean ones."""
    libc = _libc()
    address = libc.mmap(None, length, 1, 1, fd, offset)  # PROT_READ, MAP_SHARED
    if address in (None, ctypes.c_void_p(-1).value):
        raise OSError(ctypes.get_errno(), "mmap failed")
    try:
        pages = ctypes.create_string_buffer((length + _PAGE - 1) // _PAGE)
        if libc.mincore(address, length, pages) != 0:
            raise OSError(ctypes.get_errno(), "mincore failed")
        return (len(pages.raw) - pages.raw.count(0)) * _PAGE, 0
    finally:
        libc.munmap(address, length)


@contextlib.contextmanager
def _opened(path: str) -> Iterator[int]:
    """Read-only, and never through a link."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a regular file")
        yield fd
    finally:
        os.close(fd)


def _files(root: Path) -> Iterator[tuple[str, os.stat_result | None]]:
    """Regular files below ``root``; None for the stat of anything else. Follows no
    link below ``root``, and skips what is unreadable or gone since the listing."""
    folders = [str(root)]
    while folders:
        try:
            with os.scandir(folders.pop()) as listing:
                entries = list(listing)
        except OSError:
            continue
        for entry in entries:
            info = None
            try:
                if entry.is_dir(follow_symlinks=False):
                    folders.append(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    info = entry.stat(follow_symlinks=False)
            except OSError:
                pass
            yield entry.path, info


def _go_on(work: Iterator[None], stop: Callable[[], bool]) -> bool:
    """Go on with ``work`` until it is done (True), or for a few seconds, or until
    the worker stops. ``work`` yields after every file."""
    end = time.monotonic() + PASS_SECONDS
    for _ in work:
        if stop() or time.monotonic() >= end:
            return False
    return True


def postgres_folders(data_dir: Path) -> list[Path]:
    """The embedded cluster's tables and indexes, and its write-ahead log."""
    cluster = Path(data_dir) / "postgres" / "data"
    return [cluster / "base", cluster / "pg_wal"]


@dataclass
class _Piece:
    cached: int = 0  # at the last look, or right after it was given back
    clean: int = 0  # of that, what may be given back
    grew: float = 0.0  # when it last went up: the only sign of use the kernel gives
    given: int = 0  # bytes given back and not read again yet
    again: int = 0  # bytes read again since they were given back
    gone: float = -math.inf  # when it was last given back


class FileCacheCeiling:
    """A pass every 15 seconds, and one after the other while the cache is above its
    bound, 1.5 times the ceiling. Keep the instance: it remembers what came back."""

    def __init__(self, folders: list[Path], *, ceiling: int = CEILING_BYTES,
                 memory: Callable[[], tuple[int, int] | None] = container_memory,
                 clock: Callable[[], float] = time.monotonic,
                 report: Callable[[str], None] = logger.info) -> None:
        self._folders, self._ceiling = folders, ceiling
        self._limit = self._most = ceiling * 3 // 2
        self._memory, self._clock, self._report = memory, clock, report
        self._measure = _cachestat
        self._pieces: dict[tuple[str, int], _Piece] = {}
        self._pass: Iterator[None] | None = None
        self._next_pass = self._next_report = self._cost_since = self._followed = self._rested = clock()
        self._given_back = self._cost = 0
        self._others = 0  # what the rest of the container needs
        self._left = self._stuck = 0  # of the database, after the last pass; and what of it could not go
        self._lowest = math.inf  # of the container's cache since the last pass
        self._looked = math.inf  # and of all its memory since the last part of one
        self._wait = INTERVAL_SECONDS

    def hold(self, stopping: threading.Event, failed: Callable[[Exception], None]) -> threading.Thread:
        """Until ``stopping``, in a thread of its own: a slow disk delays nobody.
        It survives its own errors; ``failed`` hears of the first in a row."""
        def watch() -> None:
            wait, broken = WATCH_SECONDS, False
            while not stopping.wait(wait):
                try:
                    wait, broken = 0 if self.run_once(stopping.is_set) else WATCH_SECONDS, False
                except Exception as error:  # noqa: BLE001 - a later pass tries again
                    if not broken:
                        failed(error)
                    wait, broken = INTERVAL_SECONDS, True

        thread = threading.Thread(target=watch, name="file-cache", daemon=True)
        thread.start()
        return thread

    def run_once(self, stop: Callable[[], bool] = lambda: False) -> bool:
        """A pass, or the next part of one, if it is time. Blocking file work.
        True when the next pass should follow at once."""
        memory = self._memory() if sys.platform.startswith("linux") else None
        if memory is None:
            return False
        cache, now = memory[0], self._clock()
        self._others = memory[1]
        self._follow(self._others, now)
        self._lowest, self._looked = min(self._lowest, cache), min(self._looked, sum(memory))
        grown = cache - self._lowest  # all of it may be the database's
        early = now >= self._rested and (
            grown >= self._ceiling // 4 or self._left + grown > self._limit * 17 // 16
        ) or sum(memory) - self._looked >= _NEAR_STEP_BYTES and self._near(self._left + grown, self._stuck)
        if (cache <= self._ceiling and self._pass is None) or (now < self._next_pass and not early):
            return False
        if self._pass is None:  # what is read from now on, the look may miss
            self._pass, self._lowest = self._look_and_give_back(), cache
        began = time.monotonic()
        done = _go_on(self._pass, stop)
        rest = min(max(10 * (time.monotonic() - began), RETRY_SECONDS), INTERVAL_SECONDS)
        memory, now = self._memory() or memory, self._clock()
        self._rested, self._looked = now + rest, sum(memory)
        if done:
            self._pass, self._lowest = None, min(self._lowest, memory[0])
        self._next_pass = now + (self._wait if done else min(self._wait, INTERVAL_SECONDS))
        return done and self._wait == 0

    def _follow(self, others: int, now: float) -> None:
        """The bound is what the rest of the container leaves of TOTAL_BYTES. It falls at
        once and comes back slowly, so that bursts do not empty and fill the cache in turn."""
        back = self._limit + int(READ_AGAIN_BYTES * (now - self._followed) / INTERVAL_SECONDS)
        limit = min(max(TOTAL_BYTES - others, FLOOR_BYTES), self._most, back)
        self._followed = now
        if limit != self._limit:
            self._limit, self._ceiling = limit, limit * 2 // 3

    def _look_and_give_back(self) -> Iterator[None]:
        seen: dict[tuple[str, int], tuple[int, int]] = {}
        for path, info in itertools.chain.from_iterable(map(_files, self._folders)):
            if info is not None and info.st_size >= _SMALLEST_BYTES:
                self._look_at(path, seen)
            yield
        now, looked = self._clock(), -math.inf
        self._compare(seen, now)
        pieces, freed, in_use = self._pieces, 0, False
        # With what cannot go yet, as it is being written: it is memory too.
        total = sum(piece.cached for piece in pieces.values())
        # But what is in use must not go in its place. So this is without it, and without
        # what stayed when its turn came.
        todo = {key: pieces[key].clean for key in seen if pieces[key].clean}
        # A little below the ceiling, so that small steps follow and not one every pass.
        step = self._ceiling // 16
        # First what costs the least reading for the memory it frees, and of that what
        # was not read for longest. Last what had to be read again at once.
        for key in sorted(todo, key=lambda key: (
                now - pieces[key].gone < INTERVAL_SECONDS,
                pieces[key].again / pieces[key].clean, pieces[key].grew, -pieces[key].clean)):
            piece, now = pieces[key], self._clock()  # it may be a later part of this pass
            if total > self._ceiling and now - looked > PASS_SECONDS:
                # The look may have taken many parts, and some of what it found be gone.
                current = self._still_there(seen)
                total = freed + sum(cached for cached, _ in current.values())
                todo = {key: current[key][1] for key in todo}
                now = looked = self._clock()
            wanted = min(total - self._ceiling + step, PASS_BYTES) if total > self._ceiling else 0
            if now - self._cost_since >= INTERVAL_SECONDS:
                self._cost, self._cost_since = 0, now
            cached, may_go = total - freed, sum(todo.values())
            above = may_go > self._limit
            cost = 0 if (above and now - piece.gone >= INTERVAL_SECONDS
                         and self._near(cached, cached - may_go)) else piece.again
            if cost and self._cost + cost > (READ_AGAIN_ABOVE_BYTES if above else READ_AGAIN_BYTES):
                in_use = True
                break
            if freed >= wanted or freed + piece.cached > PASS_BYTES:
                break
            if given := self._drop(key, now):
                freed, self._cost = freed + given, self._cost + cost
            del todo[key]
            yield
        left, may_go = total - freed, sum(todo.values())
        self._left, self._stuck, self._lowest = left, left - may_go, self._lowest - freed
        # At once while that helps: not when what is left is in use or being written.
        self._wait = (0 if may_go > self._limit and freed >= step and not in_use
                      else _QUIET_SECONDS if total < self._ceiling // 2 else INTERVAL_SECONDS)
        self._note(freed, left, left > self._ceiling and in_use, now)

    def _near(self, cached: int, stuck: int) -> bool:
        """Whether the container comes near MOST_BYTES with this much of the database, and
        can stay below it. If not, looking and reading more than usual would be in vain."""
        return self._others + cached > NEAR_BYTES and self._others + self._limit + stuck < MOST_BYTES

    def _still_there(self, seen: dict[tuple[str, int], tuple[int, int]]) -> dict[tuple[str, int], tuple[int, int]]:
        """What is left of what the look found. Only the files that had something cached, so
        this is quick where walking the whole database is not, and is done in one go."""
        current: dict[tuple[str, int], tuple[int, int]] = {}
        for path in dict.fromkeys(path for path, _ in seen):
            self._look_at(path, current)
        gone = 0, 0
        return {key: (min(cached, current.get(key, gone)[0]), min(clean, current.get(key, gone)[1]))
                for key, (cached, clean) in seen.items()}

    def _look_at(self, path: str, seen: dict[tuple[str, int], tuple[int, int]]) -> None:
        # PostgreSQL may remove or shorten a file at any moment.
        with contextlib.suppress(OSError), _opened(path) as fd:
            size = os.fstat(fd).st_size
            for offset in range(0, size, PIECE_BYTES):
                cached, busy = self._measured(fd, offset, min(PIECE_BYTES, size - offset))
                if cached >= _SMALLEST_BYTES:
                    # A piece PostgreSQL is writing is left to its own checkpoint.
                    seen[path, offset] = cached, cached - busy if busy <= cached // 8 else 0
                elif not cached:
                    # Nothing to lose. The kernel keeps an entry for each page that it
                    # evicted itself, and measuring walks them: a CPU second on 60 GB.
                    os.posix_fadvise(fd, offset, PIECE_BYTES, os.POSIX_FADV_DONTNEED)

    def _compare(self, seen: dict[tuple[str, int], tuple[int, int]], now: float) -> None:
        """Only what is cached now and was not at the last look has been read."""
        for key in seen.keys() | self._pieces.keys():
            piece = self._pieces.setdefault(key, _Piece())
            before, (piece.cached, piece.clean) = piece.cached, seen.get(key, (0, 0))
            if piece.cached > before:
                again = min(piece.cached - before, piece.given)
                piece.grew, piece.given, piece.again = now, piece.given - again, piece.again + again
            elif now - piece.grew >= _REMEMBER_SECONDS:
                piece.given = 0
                if not piece.cached:
                    del self._pieces[key]

    def _measured(self, fd: int, offset: int, length: int) -> tuple[int, int]:
        try:
            return self._measure(fd, offset, length)
        except OSError:
            if self._measure is _mincore:
                raise
            self._measure = _mincore  # An older kernel, or a sandbox without cachestat.
            return _mincore(fd, offset, length)

    def _drop(self, key: tuple[str, int], now: float) -> int:
        """What the kernel really let go of. The look may be some passes old: a piece that
        was read or written since is in use, and waits for the next look."""
        (path, offset), seen = key, self._pieces[key]
        with contextlib.suppress(OSError), _opened(path) as fd:
            length = min(PIECE_BYTES, os.fstat(fd).st_size - offset)
            if length <= 0:
                return 0
            cached, busy = self._measured(fd, offset, length)
            if cached > seen.cached or busy > seen.cached - seen.clean:
                return 0
            os.posix_fadvise(fd, offset, PIECE_BYTES, os.POSIX_FADV_DONTNEED)
            left = self._measured(fd, offset, length)[0]
            freed = max(0, cached - left)
            if freed:  # what the kernel kept, it may not have written yet; that can be what was read again
                self._pieces[key] = _Piece(cached=left, grew=now, gone=now, again=min(seen.again, left),
                                           given=min(seen.given + freed, length - left))
            return freed
        return 0

    def _note(self, freed: int, left: int, in_use: bool, now: float) -> None:
        self._given_back += freed
        if now >= self._next_report and (in_use or self._given_back >= _NOTABLE_BYTES):
            self._report(f"[FileCache] gave back {self._given_back // 1024**2} MB of cached database files, "
                         f"{left // 1024**2} MB stay{' in use' * in_use} (ceiling {self._ceiling // 1024**2} MB)")
            self._given_back, self._next_report = 0, now + _LOG_SECONDS


def _main() -> None:
    """The ceiling as a process: ``page_cache.py FOLDER...``. It ends when its input does,
    which is when the one who started it is gone, however that came about."""
    def say(line: str) -> None:
        print(line, flush=True)

    FileCacheCeiling([Path(folder) for folder in sys.argv[1:]], report=say).hold(
        threading.Event(), lambda error: say(f"[FileCache] nothing could be given back this time: {error!r}"))
    # What stops the app stops its whole group. Going first would look like a failure.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    while os.read(0, 4096):
        pass
    os._exit(0)  # not a moment longer for a pass that is under way


class Transcripts:
    """Claude Code's own session files. One look a minute; each file once per change."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock, self._next_look = clock, clock()
        self._given_back: dict[str, int] = {}  # when each was last modified then
        self._look: Iterator[None] | None = None

    def run_once(self, projects: Path, stop: Callable[[], bool] = lambda: False) -> None:
        """Blocking file work: call it off the event loop."""
        if self._look is None:
            if self._clock() < self._next_look:
                return
            self._next_look = self._clock() + _TRANSCRIPT_QUIET_SECONDS
            self._look = self._give_back_quiet_ones(str(projects))
        if _go_on(self._look, stop):
            self._look = None

    def _give_back_quiet_ones(self, projects: str) -> Iterator[None]:
        quiet = {}
        for path, info in _files(Path(projects)):
            if (info is not None and info.st_mtime < time.time() - _TRANSCRIPT_QUIET_SECONDS
                    and _TRANSCRIPT.fullmatch(os.path.relpath(path, projects))):
                done = self._given_back.get(path) == info.st_mtime_ns
                if not done:
                    with contextlib.suppress(OSError), _opened(path) as fd:
                        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
                        done = True
                if done:
                    quiet[path] = info.st_mtime_ns
            yield
        self._given_back = quiet


if __name__ == "__main__":
    _main()
