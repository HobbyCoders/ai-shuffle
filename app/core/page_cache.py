"""Hold down the part of the container's memory that is only cached files.

Linux keeps every file page it ever read or wrote until memory runs short, and
Docker counts the pages used more than once as the container's memory. On a
machine with free RAM that becomes most of what a worker seems to use: one with
3.7 GB of its own memory showed 19 GB, nearly all of it PostgreSQL's files and
finished Claude transcripts. The cgroup is read-only from inside the container,
so the kernel cannot be told a limit.

Two parts, both started with the app and needing nobody:

* :class:`Transcripts` gives a transcript's pages back when its Claude CLI turn or
  process ends. Nothing reads them again until that chat is resumed.
* :class:`FileCacheCeiling` keeps PostgreSQL's files at about CEILING_BYTES or
  less, in small steps every few seconds: no slow climb and no big clear.

Both only open a file for reading and call posix_fadvise(POSIX_FADV_DONTNEED).
Nothing is written, locked or truncated; a page that is needed again is read from
the disk again.

Standard library only: with agent isolation on, the container supervisor runs the
ceiling, because the app's account cannot open PostgreSQL's files.
"""
from __future__ import annotations

import ctypes
import glob
import logging
import os
import stat
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = 15.0
CEILING_BYTES = 1024**3
# Measuring every file takes a quarter of a CPU second on a 60 GB database. While
# the database's part is not growing towards the ceiling, this often is enough.
_LONGEST_WAIT_SECONDS = 60.0
# Files are handled in pieces: a 1 GB PostgreSQL segment usually has a busy part
# and a part nobody reads.
PIECE_BYTES = 32 * 1024**2
_MIN_CACHED_BYTES = 64 * 1024
# What was given back and is cached again had to be read again. How much that
# counts for its piece halves in the first time; it is forgotten after the second.
HEAT_HALF_LIFE_SECONDS = 3600.0
_FORGET_SECONDS = 12 * 3600.0
# A hard disk, which has to move its head for every read, must not read the same
# pages over and over: once that takes more than this share of its time, the ceiling
# rises step by step, to twice its height at most, and comes down again after. An
# SSD answers faster than this even while it is busy, and keeps the ceiling.
_SEEK_SECONDS = 0.004
DISK_SHARE = 0.2
_HIGHEST = 2
_PROBE_BYTES = 64 * 1024
_NOTABLE_BYTES = 1024**3
_LOG_SECONDS = 6 * 3600.0

# The last pages of a turn reach the disk within 30 seconds; until then the kernel
# cannot let go of them, so a finished transcript is visited twice.
_TRANSCRIPT_VISITS_SECONDS = (5.0, 45.0)
_TRANSCRIPT_IDLE_SECONDS = 600.0
_TRANSCRIPT_MIN_BYTES = 64 * 1024
_TRANSCRIPT_SWEEP_SECONDS = 3600.0

_SYS_CACHESTAT = 451  # The same number on every architecture; kernel 6.5 or newer.
_CGROUP = Path("/sys/fs/cgroup")
_PAGE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096


def file_cache_bytes(root: Path = _CGROUP, own: Path = Path("/proc/self/cgroup")) -> int | None:
    """The container's file cache, or None: cgroup v1, no container, not readable."""
    try:
        line = own.read_text().strip()
        if not line.startswith("0::/") or "\n" in line:
            return None
        directory = root / line[len("0::/"):]
        # The machine's own root group has no memory.current: that is not a container.
        if not (directory / "memory.current").is_file():
            return None
        fields = dict(entry.split() for entry in (directory / "memory.stat").read_text().splitlines())
        return int(fields["active_file"]) + int(fields["inactive_file"])
    except (OSError, ValueError, KeyError):
        return None


class _Range(ctypes.Structure):
    _fields_ = [("off", ctypes.c_uint64), ("len", ctypes.c_uint64)]


class _Stat(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint64) for name in (
        "cache", "dirty", "writeback", "evicted", "recently_evicted")]


def _libc():
    libc = ctypes.CDLL(None, use_errno=True)
    libc.mmap.restype = ctypes.c_void_p
    libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int,
                          ctypes.c_int, ctypes.c_int64]
    libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    libc.mincore.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_char_p]
    return libc


def _cachestat(libc, fd: int, offset: int, length: int) -> tuple[int, int]:
    """(cached bytes, of which not yet on disk)."""
    result = _Stat()
    if libc.syscall(_SYS_CACHESTAT, fd, ctypes.byref(_Range(offset, length)), ctypes.byref(result), 0) != 0:
        raise OSError(ctypes.get_errno(), "cachestat failed")
    return result.cache * _PAGE, (result.dirty + result.writeback) * _PAGE


def _mincore(libc, fd: int, offset: int, length: int) -> tuple[int, int]:
    """Before kernel 6.5. Mapping a file reads nothing; dirty pages are not told apart."""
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


def _open(path: str) -> int:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError("not a regular file")
    return fd


def _give_back(path: str) -> None:
    try:
        fd = _open(path)
    except OSError:
        return  # gone, or replaced by something else
    try:
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    except OSError:
        pass
    finally:
        os.close(fd)


def _files(root: Path, smallest: int) -> Iterator[tuple[str, os.stat_result]]:
    """Regular files below ``root``, following no link. Unreadable folders are skipped."""
    folders = [str(root)]
    while folders:
        try:
            with os.scandir(folders.pop()) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            folders.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            info = entry.stat(follow_symlinks=False)
                            if info.st_size >= smallest:
                                yield entry.path, info
                    except OSError:
                        continue  # gone since the listing
        except OSError:
            continue


def postgres_folders(data_dir: Path) -> list[Path]:
    """The embedded cluster's tables and indexes, and its write-ahead log."""
    cluster = Path(data_dir) / "postgres" / "data"
    return [cluster / "base", cluster / "pg_wal"]


@dataclass
class _Piece:
    given: int = 0  # bytes given back and not seen again yet
    heat: float = 0.0  # bytes that had to be read again
    at: float = 0.0  # when either last changed


class FileCacheCeiling:
    """One pass per :meth:`run_once`. Keep the instance: it remembers what came back."""

    def __init__(self, folders: list[Path], *, ceiling: int = CEILING_BYTES,
                 cache: Callable[[], int | None] = file_cache_bytes,
                 clock: Callable[[], float] = time.monotonic,
                 report: Callable[[str], None] = logger.info) -> None:
        self._folders, self._ceiling, self._limit = folders, ceiling, ceiling
        self._cache, self._clock, self._report = cache, clock, report
        self._pieces: dict[tuple[str, int], _Piece] = {}
        # What was cached of each piece at the last look, and when that last grew:
        # the only sign of use the kernel gives.
        self._grew: dict[tuple[str, int], tuple[int, float]] = {}
        self._measure = _cachestat
        self._read_seconds: deque[float] = deque(maxlen=15)
        self._probed_at, self._given_back, self._next_report = 0.0, 0, 0.0
        # Of the last measurement: when, the container's whole cache, the database's
        # part after giving back; and when to measure again at the latest.
        self._at, self._whole, self._left, self._next = clock(), 0, 0, clock()

    def run_once(self) -> int:
        """Bytes given back. Blocking file work: call it off the event loop."""
        now = self._clock()
        whole = self._cache() if sys.platform.startswith("linux") else None
        if whole is None or whole <= self._ceiling:
            return 0
        if now < self._next and whole - self._whole < self._limit - self._left:
            return 0
        cached = self._cached()
        before = self._grew
        self._grew = {key: (size, before[key][1] if key in before and size <= before[key][0] else now)
                      for key, size in cached.items()}
        self._heed_the_disk(self._read_again(cached, now), max(now - self._at, 1.0))
        total, freed = sum(cached.values()), 0
        if total > self._limit:  # The rest of the container's cache is not ours.
            # A little below, so that small steps follow and not one every pass.
            wanted = total - self._limit + self._ceiling // 16
            # First what costs the least reading for the memory it frees, and of that
            # what was not read for longest.
            for key in sorted(cached, key=lambda key: (
                    self._heat(key, now) / cached[key], self._grew[key][1], -cached[key])):
                freed += self._drop(key, cached[key], now)
                if freed >= wanted:
                    break
            self._pieces = {key: piece for key, piece in self._pieces.items() if now - piece.at < _FORGET_SECONDS}
            self._note(freed, total, now)
        growth = (total - self._left) / max(now - self._at, 1.0)
        self._at, self._whole, self._left = now, whole - freed, total - freed
        wait = (self._limit - self._left) / growth if growth > 0 else _LONGEST_WAIT_SECONDS
        self._next = now + min(max(wait - INTERVAL_SECONDS, 0.0), _LONGEST_WAIT_SECONDS)
        return freed

    def _heat(self, key: tuple[str, int], now: float) -> float:
        piece = self._pieces.get(key)
        return 0.0 if piece is None else piece.heat * 0.5 ** ((now - piece.at) / HEAT_HALF_LIFE_SECONDS)

    def _read_again(self, cached: dict[tuple[str, int], int], now: float) -> int:
        """Bytes that were given back and are here again since the last measurement."""
        total = 0
        for key, piece in self._pieces.items():
            again = min(piece.given, cached.get(key, 0))
            if again:
                piece.heat, piece.given, piece.at = self._heat(key, now) + again, piece.given - again, now
                total += again
        return total

    def _heed_the_disk(self, read_again: int, elapsed: float) -> None:
        if not self._read_seconds:
            return
        # The quicker reads say what the disk is, the slower ones how busy it was.
        seconds = sorted(self._read_seconds)[len(self._read_seconds) // 4]
        share = read_again / _PROBE_BYTES * seconds / elapsed if seconds >= _SEEK_SECONDS else 0.0
        if share > DISK_SHARE:
            self._limit = min(self._limit * 5 // 4, self._ceiling * _HIGHEST)
        elif share < DISK_SHARE / 2:
            self._limit = max(self._limit * 9 // 10, self._ceiling)

    def _cached(self) -> dict[tuple[str, int], int]:
        """Clean cached bytes of every piece worth giving back, by (path, offset)."""
        found, libc = {}, _libc()
        for path, info in (item for folder in self._folders for item in _files(folder, _MIN_CACHED_BYTES)):
            try:
                fd = _open(path)
            except OSError:
                continue
            try:
                for offset in range(0, info.st_size, PIECE_BYTES):
                    cached, busy = self._measured(libc, fd, offset, min(PIECE_BYTES, info.st_size - offset))
                    # DONTNEED starts writing dirty pages out. Leave a piece that is
                    # being written to PostgreSQL's own checkpoint.
                    if cached - busy >= _MIN_CACHED_BYTES and busy <= cached // 8:
                        found[path, offset] = cached - busy
            except OSError:
                continue
            finally:
                os.close(fd)
        return found

    def _measured(self, libc, fd: int, offset: int, length: int) -> tuple[int, int]:
        try:
            return self._measure(libc, fd, offset, length)
        except OSError:
            if self._measure is _mincore:
                raise
            self._measure = _mincore  # An older kernel, or a sandbox without cachestat.
            return _mincore(libc, fd, offset, length)

    def _drop(self, key: tuple[str, int], size: int, now: float) -> int:
        """What the kernel really let go of."""
        path, offset = key
        try:
            fd = _open(path)
        except OSError:
            return 0
        try:
            os.posix_fadvise(fd, offset, PIECE_BYTES, os.POSIX_FADV_DONTNEED)
            length = min(PIECE_BYTES, os.fstat(fd).st_size - offset)
            kept = self._measured(_libc(), fd, offset, length)[0] if length > 0 else 0
            if len(self._read_seconds) < self._read_seconds.maxlen or now > self._probed_at:
                self._probed_at = now
                self._time_a_read(fd, offset)
        except OSError:
            return 0
        finally:
            os.close(fd)
        freed = max(0, size - kept)
        self._pieces[key] = _Piece(given=freed, heat=self._heat(key, now), at=now)
        return freed

    def _time_a_read(self, fd: int, offset: int) -> None:
        """What reading again costs on this disk, right now."""
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_RANDOM)  # this descriptor only: no read-ahead
        began = time.perf_counter()
        os.pread(fd, _PROBE_BYTES, offset)
        self._read_seconds.append(time.perf_counter() - began)

    def _note(self, freed: int, total: int, now: float) -> None:
        self._given_back += freed
        if self._given_back >= _NOTABLE_BYTES and now >= self._next_report:
            self._report(f"[FileCache] gave back {self._given_back // 1024**2} MB of cached database files "
                         f"(ceiling {self._limit // 1024**2} MB, last seen {total // 1024**2} MB)")
            self._given_back, self._next_report = 0, now + _LOG_SECONDS


class Transcripts:
    """Claude Code's own session files, given back when the CLI is done with them."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock, self._lock = clock, threading.Lock()
        self._finished: dict[tuple[str, str], list[float]] = {}
        self._next_sweep = clock()

    def finished(self, config_dir: str, cli_session_id: str) -> None:
        """A turn or process of this CLI session ended. Cheap; any thread."""
        if not cli_session_id or any(char in cli_session_id for char in "/\\:") or ".." in cli_session_id:
            return  # an id is a bare name; never let one walk the tree
        now = self._clock()
        with self._lock:
            self._finished[config_dir, cli_session_id] = [now + wait for wait in _TRANSCRIPT_VISITS_SECONDS]

    def run_once(self, projects_dir: Path) -> None:
        """Visit what is due and, after a start and then hourly, everything older."""
        now, due = self._clock(), []
        with self._lock:
            for key, visits in list(self._finished.items()):
                if visits[0] <= now:
                    due.append(key)
                    del visits[0]
                    if not visits:
                        del self._finished[key]
        for config_dir, session in due:
            pattern = os.path.join(glob.escape(config_dir), "projects", "*", glob.escape(session))
            for path in glob.glob(pattern + ".jsonl"):
                _give_back(path)
            for folder in glob.glob(pattern):  # its subagents' transcripts
                for path, _ in _files(Path(folder), 1):
                    _give_back(path)
        if now >= self._next_sweep:
            self._next_sweep = now + _TRANSCRIPT_SWEEP_SECONDS
            for path, info in _files(projects_dir, _TRANSCRIPT_MIN_BYTES):
                if path.endswith(".jsonl") and time.time() - info.st_mtime >= _TRANSCRIPT_IDLE_SECONDS:
                    _give_back(path)


transcripts = Transcripts()
