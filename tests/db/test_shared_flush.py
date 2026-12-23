"""Many writers, few disk waits, and never a flush that began too early."""
import threading
from concurrent.futures import ThreadPoolExecutor

import psycopg2
import pytest

from app.db.shared_flush import SharedFlush


class Disk:
    """Saves what was committed when a flush begins; the test decides when it ends."""

    def __init__(self):
        self.committed, self.saved = set(), set()
        self.began, self.finish = threading.Semaphore(0), threading.Semaphore(0)
        self.flushes, self.fail = 0, False

    def flush(self):
        covers = set(self.committed)
        self.flushes += 1
        self.began.release()
        assert self.finish.acquire(timeout=10)
        if self.fail:
            raise ConnectionError("disk")
        self.saved |= covers


def test_everyone_waiting_shares_the_next_flush():
    disk, writers = Disk(), 40
    shared = SharedFlush(disk.flush)

    def write(n):
        disk.committed.add(n)
        shared.wait()
        assert n in disk.saved

    with ThreadPoolExecutor(writers + 1) as pool:
        first = pool.submit(write, "first")
        assert disk.began.acquire(timeout=10)
        rest = [pool.submit(write, n) for n in range(writers)]
        while len(disk.committed) <= writers:
            pass
        disk.finish.release()
        first.result(10)
        # They committed after that flush began, so it cannot stand for them.
        assert disk.began.acquire(timeout=10)
        disk.finish.release(5)
        for future in rest:
            future.result(10)
    assert disk.flushes <= 4  # a straggler may miss the second one


def test_a_failed_flush_is_reported_to_all_it_covered_and_the_next_one_works():
    disk = Disk()
    shared = SharedFlush(disk.flush)
    with ThreadPoolExecutor(8) as pool:
        running = pool.submit(shared.wait)
        assert disk.began.acquire(timeout=10)
        waiting = [pool.submit(shared.wait) for _ in range(5)]
        disk.fail = True
        disk.finish.release(8)
        for future in [running, *waiting]:
            with pytest.raises(psycopg2.OperationalError, match="outcome may be unknown"):
                future.result(10)
    disk.fail = False
    shared.wait()
