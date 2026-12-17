"""Per-call Windows speaker loopback. Never fall back to an input device."""
from __future__ import annotations

import ctypes as ct
import struct
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from uuid import UUID

_RATE = 24_000
_WINDOW = 5
_LIMIT = _WINDOW * _RATE * 2
# WASAPI shared mode: ask the Windows mixer for the wire format, including
# channel mapping and sample-rate conversion. No extra codec or virtual cable.
_LOOPBACK = 0x00020000
_AUTOCONVERTPCM = 0x80000000
_SRC_DEFAULT_QUALITY = 0x08000000
_SILENT = 2
_BUFFER_EMPTY = 0x08890001
_PTR = ct.c_void_p
_UINT = ct.c_uint32


def _check(hr: int) -> None:
    if hr < 0:
        raise OSError(f"WASAPI error {hr & 0xffffffff:08x}")


def _method(obj, slot, *args):
    """Bind one method from an IUnknown vtable (mmdeviceapi.h / audioclient.h)."""
    table = ct.cast(obj, ct.POINTER(ct.POINTER(_PTR)))[0]
    func = ct.WINFUNCTYPE(ct.c_int32, _PTR, *args)(table[slot])
    return lambda *values: func(obj, *values)


@contextmanager
def _loopback() -> Iterator[Callable[[], bytes]]:
    """All COM calls, including Release, belong to the capture thread."""
    if sys.platform != "win32":
        raise OSError("Windows loopback is unavailable")
    ole = ct.WinDLL("ole32")
    ole.CoInitializeEx.argtypes = [_PTR, _UINT]
    ole.CoCreateInstance.argtypes = [_PTR, _PTR, _UINT, _PTR, _PTR]
    ole.CoUninitialize.restype = None
    with ExitStack() as cleanup:
        _check(ole.CoInitializeEx(None, 0))  # COINIT_MULTITHREADED
        cleanup.callback(ole.CoUninitialize)

        def acquire(call, *args):
            interface = _PTR()
            _check(call(*args, ct.byref(interface)))
            if not interface.value:
                raise OSError("Missing audio interface")
            cleanup.callback(_method(interface, 2))  # IUnknown::Release
            return interface

        enumerator = acquire(ole.CoCreateInstance,
                             UUID("bcde0395-e52f-467c-8e3d-c4579291692e").bytes_le, None, 1,
                             UUID("a95664d2-9614-4f35-a746-de8db63617e6").bytes_le)
        # IMMDeviceEnumerator::GetDefaultAudioEndpoint(eRender, eConsole)
        speakers = acquire(_method(enumerator, 4, _UINT, _UINT, _PTR), 0, 0)
        client = acquire(_method(speakers, 3, _PTR, _UINT, _PTR, _PTR),
                         UUID("1cb9ad4c-dbfa-4c32-b178-c2f568a703b2").bytes_le, 1, None)
        # IAudioClient::Initialize(shared, flags, 100 ms, 0, WAVEFORMATEX, NULL)
        fmt = struct.pack("<HHIIHHH", 1, 1, _RATE, _RATE * 2, 2, 16, 0)
        initialize = _method(client, 3, _UINT, _UINT, ct.c_int64, ct.c_int64, _PTR, _PTR)
        _check(initialize(0, _LOOPBACK | _AUTOCONVERTPCM | _SRC_DEFAULT_QUALITY,
                          1_000_000, 0, fmt, None))
        capture = acquire(_method(client, 14, _PTR, _PTR),
                          UUID("c8adbd64-e71e-48a0-a4de-185c395cd317").bytes_le)
        get_buffer = _method(capture, 3, _PTR, _PTR, _PTR, _PTR, _PTR)
        release_buffer = _method(capture, 4, _UINT)
        _check(_method(client, 10)())  # Start
        cleanup.callback(_method(client, 11))  # Stop
        yield lambda: _packet(get_buffer, release_buffer)


def _packet(get_buffer, release_buffer) -> bytes:
    data, frames, flags = _PTR(), _UINT(), _UINT()
    hr = get_buffer(ct.byref(data), ct.byref(frames), ct.byref(flags), None, None)
    _check(hr)
    if hr == _BUFFER_EMPTY:
        return b""
    try:
        size = frames.value * 2
        if size > _LIMIT or (not data.value and not flags.value & _SILENT):
            raise OSError("Invalid audio packet")
        return bytes(size) if flags.value & _SILENT else ct.string_at(data, size)
    finally:
        _check(release_buffer(frames.value))


class Playback:
    """One opt-in. Drain only fresh PCM, then discard it, including on failure."""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._chunks: deque[tuple[float, bytes]] = deque()
        self._size = 0
        self.ready = False
        self.failed = False

    def start(self, active: Callable[[], bool]) -> None:
        threading.Thread(target=self._run, args=(active,), name="pc-playback", daemon=True).start()

    def _run(self, active: Callable[[], bool]) -> None:
        try:
            if self._stop.is_set() or not active():
                return
            with _loopback() as read:
                with self._lock:
                    self.ready = not self._stop.is_set()
                while not self._stop.is_set() and active():
                    pcm = read()
                    if not pcm:
                        self._stop.wait(0.01)
                        continue
                    with self._lock:
                        if self._stop.is_set():
                            break
                        now = time.monotonic()
                        self._chunks.append((now, pcm))
                        self._size += len(pcm)
                        self._trim(now)
        except (OSError, ValueError, AttributeError, ct.ArgumentError):
            self.failed = True
        finally:
            self.close()

    def _trim(self, now: float) -> None:
        while self._chunks and (self._size > _LIMIT or now - self._chunks[0][0] >= _WINDOW):
            self._size -= len(self._chunks.popleft()[1])

    def take(self) -> bytes:
        with self._lock:
            if not self.ready or self.failed:
                return b""
            self._trim(time.monotonic())
            sound = b"".join(data for _, data in self._chunks)
            self._chunks.clear()
            self._size = 0
            return sound

    def close(self) -> None:
        # Never block the websocket on a sound driver. Fence the in-flight
        # packet synchronously; the polling thread unwinds its own COM stack.
        self._stop.set()
        with self._lock:
            self.ready = False
            self._chunks.clear()
            self._size = 0
