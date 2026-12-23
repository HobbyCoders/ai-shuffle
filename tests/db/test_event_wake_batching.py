"""Reader wakes under load share notify transactions; a quiet worker's go at once."""
import threading
import time

from app.db import session_events as se


def _until(check):
    deadline = time.monotonic() + 5
    while not check():
        assert time.monotonic() < deadline
        time.sleep(0.005)


def test_a_lone_wake_is_sent_on_the_callers_thread(monkeypatch):
    sent = []
    monkeypatch.setattr(se, "_send_wakes", lambda wakes: sent.append((threading.get_ident(), wakes)))
    se.send_wake("a", 1)
    se.send_wake("a", 2, recheck_log=True)
    me = threading.get_ident()
    assert sent == [(me, {"a": (1, False)}), (me, {"a": (2, True)})]


def test_wakes_during_a_send_share_the_next_one_and_keep_the_newest(monkeypatch):
    sent, sending, release = [], threading.Event(), threading.Event()

    def send(wakes):
        sent.append(wakes)
        sending.set()
        assert release.wait(5)

    monkeypatch.setattr(se, "_send_wakes", send)
    first = threading.Thread(target=se.send_wake, args=("first", 1))
    first.start()
    assert sending.wait(5)
    started = time.monotonic()
    for seq in range(1, 51):
        for agent in range(20):
            se.send_wake(f"s{agent}", seq, recheck_log=seq == 3)
    se.send_wake("s0", 7)  # an older cursor must not move it back
    assert time.monotonic() - started < 2  # none of them waited for the stuck send
    release.set()
    first.join(5)
    _until(lambda: len(sent) == 2 and not se._wakes_sending)
    assert sent == [{"first": (1, False)}, {f"s{agent}": (50, True) for agent in range(20)}]
    se.send_wake("later", 1)
    assert sent[-1] == {"later": (1, False)}
