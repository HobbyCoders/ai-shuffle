"""No sound devices: exercise loopback registration, packet copying and teardown."""
import ctypes as ct
import struct
import threading
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from app.core import pc_audio as audio


def test_render_loopback_silence_and_com_cleanup(monkeypatch):
    events = []
    tone = ct.create_string_buffer(b"\x00\x40\x00\xc0")

    def assign(out, value):
        out._obj.value = value
        return 0

    def interface(*args):
        return assign(args[-1], 1)

    def method(obj, slot, *types):
        if slot == 2:
            return lambda: events.append(("release", obj.value))
        if obj.value == 1 and slot == 4:
            def endpoint(flow, role, out):
                assert flow == 0 and role == 0  # eRender, never a microphone
                return assign(out, 2)
            return endpoint
        if obj.value == 2 and slot == 3:
            return lambda *args: assign(args[-1], 3)
        if obj.value == 3 and slot == 3:
            def initialize(mode, flags, duration, interval, fmt, session):
                assert mode == 0 and flags & 0x20000 and flags & 0x80000000
                assert struct.unpack("<HHIIHHH", fmt) == (1, 1, 24000, 48000, 2, 16, 0)
                return 0
            return initialize
        if obj.value == 3 and slot == 14:
            return lambda *args: assign(args[-1], 4)
        if obj.value == 3 and slot in (10, 11):
            return lambda: events.append(("client", slot)) or 0
        if obj.value == 4 and slot == 3:
            def get_buffer(data, frames, flags, *_):
                step = next(packets)
                if step != 0:
                    return step
                assign(frames, 2)
                if not events.count(("buffer", 2)):
                    return assign(data, ct.addressof(tone))
                return assign(flags, 2)  # SILENT: pointer may be NULL
            return get_buffer
        assert (obj.value, slot) == (4, 4)
        return lambda n: events.append(("buffer", n)) or 0

    packets = iter([0, 0, 0x08890001, -1])
    ole = SimpleNamespace(CoInitializeEx=lambda *_: 0, CoCreateInstance=interface,
                          CoUninitialize=lambda: events.append(("uninit", 0)))
    monkeypatch.setattr(audio, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(audio, "_method", method)
    monkeypatch.setattr(ct, "WinDLL", lambda _: ole, raising=False)
    with pytest.raises(OSError), audio._loopback() as read:
        assert read() == tone.raw[:4]
        assert read() == bytes(4)
        assert read() == b""
        read()  # device lost
    assert events == [("client", 10), ("buffer", 2), ("buffer", 2), ("client", 11),
                      ("release", 4), ("release", 3), ("release", 2), ("release", 1), ("uninit", 0)]


def test_drain_discards_old_samples_and_fences_late_packets(monkeypatch):
    waiting, resume, closed = threading.Event(), threading.Event(), threading.Event()
    chunks = iter([b"a" * 48000] + [b"b" * 48000] * 5)

    @contextmanager
    def source():
        def read():
            packet = next(chunks, None)
            if packet:
                return packet
            waiting.set()
            resume.wait(timeout=3)
            return b"late"
        try:
            yield read
        finally:
            closed.set()

    monkeypatch.setattr(audio, "_loopback", source)
    player = audio.Playback()
    assert not player.ready and not waiting.is_set()
    player.start(lambda: True)
    try:
        assert waiting.wait(timeout=3) and player.ready
        assert player.take() == b"b" * 240000
        assert player.take() == b""
    finally:
        player.close()
        resume.set()
    assert closed.wait(timeout=3)
    assert not player.ready and not player.take() and not player._chunks


def test_no_fallback_on_unsupported_host_and_expired_epoch(monkeypatch):
    monkeypatch.setattr(audio, "sys", SimpleNamespace(platform="linux"))
    stopped = audio.Playback()
    stopped._run(lambda: False)
    assert not stopped.failed and not stopped.ready
    player = audio.Playback()
    player._run(lambda: True)
    assert not player.ready and player.failed and not player.take()
