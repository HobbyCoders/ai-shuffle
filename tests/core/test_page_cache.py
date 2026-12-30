"""The ceiling on cached database files and the release of finished transcripts
(app/core/page_cache.py), and the loop that runs them (app/core/worker_memory.py)."""
from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

import pytest

from app.core import page_cache, worker_memory
from app.core.page_cache import INTERVAL_SECONDS, FileCacheCeiling, Transcripts

MB = 1024**2
CEILING = 1000 * MB

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="cached files are bounded on Linux only")


class World:
    """Real files; what is cached, and what the disk costs, are simulated."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
        self.root, self.now = root, 0.0
        self.others = 10_000 * MB  # builds, node_modules, ...
        self.cache = lambda: self.others + self.total()
        self.cached: dict[str, int] = {}
        self.dirty: dict[str, int] = {}
        self.given: list[str] = []
        self.opened: list[tuple[str, int]] = []
        self.lines: list[str] = []
        self.read_seconds = 0.0001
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
            if advice == os.POSIX_FADV_DONTNEED:
                self.given.append(names[fd])
                self.cached[names[fd]] = 0

        monkeypatch.setattr(page_cache.os, "open", opening)
        monkeypatch.setattr(page_cache.os, "close", closing)
        monkeypatch.setattr(page_cache.os, "posix_fadvise", advise)
        self.bound = FileCacheCeiling([root], ceiling=CEILING, cache=lambda: self.cache(),
                                      clock=lambda: self.now, report=self.lines.append)
        self.bound._measure = lambda libc, fd, offset, length: (
            self.cached.get(names[fd], 0), self.dirty.get(names[fd], 0))
        self.bound._time_a_read = lambda fd, offset: self.bound._read_seconds.append(self.read_seconds)

    def file(self, name: str, cached_mb: int) -> Path:
        path = self.root / name
        path.write_bytes(b"x" * MB)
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


def test_the_first_pass_already_ends_below_the_ceiling(world: World) -> None:
    for index in range(400):
        world.file(f"piece-{index:03}", 32)
    world.step()
    assert CEILING * 0.9 <= world.total() <= CEILING
    assert world.step() == []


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


def _measures(world: World, seconds: float = INTERVAL_SECONDS) -> bool:
    world.opened.clear()
    world.step(seconds)
    return bool(world.opened)


def test_an_idle_database_is_measured_once_a_minute(world: World) -> None:
    world.file("piece", 700)
    assert [_measures(world) for _ in range(10)].count(True) <= 4
    world.others += 400 * MB  # more than the room below the ceiling: look at once
    assert _measures(world)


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


@pytest.mark.parametrize("read_seconds, highest", [(0.0005, 1), (0.002, 1), (0.02, 2)], ids=["ssd", "busy-ssd", "hard-disk"])
def test_everything_in_use_and_trickling_back_never_passes_the_ceiling_for_long(
    world: World, read_seconds: float, highest: int,
) -> None:
    """More in use than fits, spread over every piece. A hard disk gets more room, but not without end."""
    world.read_seconds = read_seconds
    for index in range(200):
        world.file(f"piece-{index:03}", 1)
    peak = 0
    for _ in range(4 * 240):  # four hours
        for name in world.cached:
            world.cached[name] = min(30 * MB, world.cached[name] + MB)
        world.step()
        peak = max(peak, world.total())
    assert peak <= highest * CEILING * 1.25  # one interval's growth on top
    if highest > 1:
        assert peak > CEILING * 1.5
    for _ in range(3 * 240):  # it goes quiet, apart from one reader that still fills the cache
        world.cached["piece-000"] += MB
        world.step()
    assert world.total() <= CEILING * 1.1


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
    world.file("piece", 2000)
    assert world.step() == ["piece"]
    assert {name for name, _ in world.opened} == {"piece"}
    for _, flags in world.opened:
        assert flags & os.O_ACCMODE == os.O_RDONLY
        assert flags & os.O_NOFOLLOW
        assert not flags & (os.O_CREAT | os.O_TRUNC | os.O_APPEND)
    # A name that turns into a link between the listing and the open is refused too.
    with pytest.raises(OSError):
        page_cache._open(str(world.root / "link"))


def test_one_line_for_something_notable_and_not_every_pass(world: World) -> None:
    for index in range(200):
        world.file(f"piece-{index:03}", 100)
        world.step()
    assert len(world.lines) == 1 and "gave back" in world.lines[0]
    assert "piece" not in world.lines[0] and str(world.root) not in world.lines[0]


def test_a_folder_of_another_account_or_none_is_skipped(tmp_path: Path) -> None:
    assert list(page_cache._files(tmp_path / "missing", 1)) == []
    if os.geteuid() != 0:
        (tmp_path / "theirs").mkdir(mode=0o000)
        assert list(page_cache._files(tmp_path / "theirs", 1)) == []


@pytest.mark.parametrize("own, present, expected", [
    ("0::/\n", True, 4249),
    ("0::/system.slice/docker-1.scope\n", True, 4249),  # the host's cgroup namespace
    ("0::/\n", False, None),  # the machine's own root group: no container
    ("12:memory:/docker/1\n11:cpu:/docker/1\n0::/docker/1\n", True, None),  # cgroup v1
], ids=["container", "host-namespace", "no-container", "v1"])
def test_reads_the_containers_file_cache(tmp_path: Path, own: str, present: bool, expected: int | None) -> None:
    group = tmp_path / "cgroup" / own.strip().rpartition("::/")[2]
    group.mkdir(parents=True)
    (group / "memory.stat").write_text("anon 1\nactive_file 4242\ninactive_file 7\n")
    if present:
        (group / "memory.current").write_text("9\n")
    record = tmp_path / "self"
    record.write_text(own)
    assert page_cache.file_cache_bytes(tmp_path / "cgroup", record) == expected
    assert page_cache.file_cache_bytes(tmp_path / "nowhere", record) is None


@pytest.mark.parametrize("measure", ["cachestat", "mincore"])
def test_the_kernel_really_lets_go_and_the_data_stays(tmp_path: Path, measure: str) -> None:
    path, data = tmp_path / "segment", os.urandom(8 * MB)
    path.write_bytes(data)
    with path.open("rb") as stream:
        os.fsync(stream.fileno())
        stream.read()
    modified = path.stat().st_mtime_ns
    bound = FileCacheCeiling([tmp_path], ceiling=MB, cache=lambda: 10 * MB)
    if measure == "mincore":
        bound._measure = page_cache._mincore
    if sum(bound._cached().values()) < 8 * MB:
        pytest.skip("this filesystem does not use the page cache")
    assert bound.run_once() == 8 * MB
    assert sum(bound._cached().values()) <= MB  # the timed read brings a little back
    assert path.read_bytes() == data
    assert path.stat().st_mtime_ns == modified
    assert bound._read_seconds


def test_a_kernel_without_cachestat_falls_back_to_mincore(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "segment").write_bytes(b"x" * 4 * MB)
    monkeypatch.setattr(page_cache, "_SYS_CACHESTAT", 100_000)
    bound = FileCacheCeiling([tmp_path], cache=lambda: None)
    assert list(bound._cached().values()) == [4 * MB]
    assert bound._measure is page_cache._mincore


def _transcript(projects: Path, name: str, age: float = 0.0) -> Path:
    path = projects / "-project" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * 128 * 1024)
    os.utime(path, (time.time() - age,) * 2)
    return path


def test_a_finished_turn_gives_its_transcripts_back_twice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Twice, because the kernel cannot let go of pages that are not on disk yet."""
    projects, clock, given = tmp_path / "projects", [0.0], []
    monkeypatch.setattr(page_cache, "_give_back", lambda path: given.append(os.path.basename(path)))
    transcripts = Transcripts(clock=lambda: clock[0])
    transcripts.run_once(projects)  # the sweep after a start; nothing there yet
    _transcript(projects, "mine.jsonl")
    _transcript(projects, "running.jsonl")
    (projects / "-project" / "mine" / "subagents").mkdir(parents=True)
    (projects / "-project" / "mine" / "subagents" / "agent-1.jsonl").write_bytes(b"x")
    transcripts.finished(str(tmp_path), "mine")
    seen = []
    for moment in (1, 10, 20, 60, 120):
        clock[0], given[:] = moment, []
        transcripts.run_once(projects)
        seen.append(sorted(given))
    assert seen == [[], ["agent-1.jsonl", "mine.jsonl"], [], ["agent-1.jsonl", "mine.jsonl"], []]
    assert not transcripts._finished


@pytest.mark.parametrize("session", ["", "../../etc", "a/b", "a\\b", "c:d"])
def test_a_session_id_never_names_a_path(session: str) -> None:
    transcripts = Transcripts()
    transcripts.finished("/home/someone/.claude", session)
    assert not transcripts._finished


def test_older_transcripts_go_after_a_start_and_then_hourly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock, given = [0.0], []
    monkeypatch.setattr(page_cache, "_give_back", lambda path: given.append(os.path.basename(path)))
    _transcript(tmp_path, "old.jsonl", age=7200)
    _transcript(tmp_path, "running.jsonl")
    _transcript(tmp_path, "old.txt", age=7200)
    transcripts = Transcripts(clock=lambda: clock[0])
    for clock[0] in (0.0, 15.0, 3590.0):
        transcripts.run_once(tmp_path)
    assert given == ["old.jsonl"]
    clock[0] = 3605.0
    transcripts.run_once(tmp_path)
    assert given == ["old.jsonl"] * 2


@pytest.mark.asyncio
async def test_the_loop_survives_a_failing_step(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    ran: list[str] = []

    def broken() -> None:
        ran.append("broken")
        raise OSError("disk went away")

    monkeypatch.setattr(worker_memory, "_steps", lambda: {"one": broken, "two": lambda: ran.append("two")})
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


@pytest.mark.parametrize("container", [True, False])
def test_files_are_bounded_only_in_a_container(monkeypatch: pytest.MonkeyPatch, container: bool) -> None:
    monkeypatch.setattr(worker_memory, "container_marker_present", lambda: container)
    names = set(worker_memory._steps())
    assert "idle database connections" in names
    assert ("cached database files" in names) is ("finished transcripts" in names) is container
