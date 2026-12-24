"""Windows.Graphics.Capture for one window, with ctypes only (no new package).

Everything runs on the calling thread through a free-threaded frame pool, and
frames are polled, so no WinRT event delegate or dispatcher queue is needed.
"""

from __future__ import annotations

import ctypes
import time
import uuid
from ctypes import wintypes as wt

_P = ctypes.c_void_p
_combase = ctypes.WinDLL("combase")
_d3d11 = ctypes.WinDLL("d3d11")
_combase.WindowsCreateString.argtypes = [wt.LPCWSTR, wt.UINT, ctypes.POINTER(_P)]
_combase.WindowsDeleteString.argtypes = [_P]
_combase.RoGetActivationFactory.argtypes = [_P, _P, ctypes.POINTER(_P)]
_d3d11.D3D11CreateDevice.argtypes = [_P, ctypes.c_int, _P, wt.UINT, _P, wt.UINT, wt.UINT,
                                     ctypes.POINTER(_P), _P, ctypes.POINTER(_P)]
_d3d11.CreateDirect3D11DeviceFromDXGIDevice.argtypes = [_P, ctypes.POINTER(_P)]

IID = {
    "ItemInterop": "3628E81B-3CAC-4C60-B7F4-23CE0E0C3356",
    "Item": "79C3F95B-31F7-4EC2-A464-632EF5D30760",
    "PoolStatics2": "589B103F-6BBC-5DF5-A991-02E28B3B66D5",
    "SessionStatics": "2224A540-5974-49AA-B232-0882536F4CB5",
    "Session2": "2C39AE40-7D2E-5044-804E-8B6799D4CF9E",
    "Session3": "F2CDD966-22AE-5EA1-9596-3A289344C3BE",
    "Closable": "30D5A829-7FA4-4026-83BB-D75BAE4EA99E",
    "DxgiAccess": "A9B3D012-3DF2-4EE3-B8D1-8695F457D3C1",
    "DxgiDevice": "54EC77FA-1377-44E6-8C32-88FD5F44C84C",
    "Texture2D": "6F15AAF2-D208-4E89-9AB4-489535D34F9C",
    "AccessStatics": "743ED370-06EC-5040-A58A-901F0F757095",
    "AsyncInfo": "00000036-0000-0000-C000-000000000046",
    "D3DDevice": "A37624AB-8D5F-4650-9D3E-9EAE3D9BC670",
}
_GUID = {k: (ctypes.c_ubyte * 16).from_buffer_copy(uuid.UUID(v).bytes_le) for k, v in IID.items()}


class Size(ctypes.Structure):
    _fields_ = [("w", ctypes.c_int32), ("h", ctypes.c_int32)]


class TexDesc(ctypes.Structure):
    _fields_ = [(n, wt.UINT) for n in ("w", "h", "mips", "array", "format", "samples", "quality",
                                       "usage", "bind", "cpu", "misc")]


class Mapped(ctypes.Structure):
    _fields_ = [("data", _P), ("row", wt.UINT), ("depth", wt.UINT)]


class Com:
    """A COM pointer called by vtable index."""

    def __init__(self, ptr):
        self.p = ptr if isinstance(ptr, _P) else _P(ptr)

    def raw(self, index, res, *pairs):
        types, args = [t for t, _ in pairs], [a for _, a in pairs]
        vt = ctypes.cast(self.p, ctypes.POINTER(ctypes.POINTER(_P))).contents
        return ctypes.WINFUNCTYPE(res, _P, *types)(vt[index])(self.p, *args)

    def call(self, index, *pairs):
        hr = self.raw(index, ctypes.c_long, *pairs)
        if hr < 0:
            raise OSError(f"HRESULT 0x{hr & 0xFFFFFFFF:08X} from vtable slot {index}")
        return hr

    def out(self, index, *pairs):
        result = _P()
        self.call(index, *pairs, (_P, ctypes.addressof(result)))
        return Com(result) if result.value else None

    def query(self, name):
        return self.out(0, (_P, ctypes.addressof(_GUID[name])))

    def release(self):
        if self.p.value:
            self.raw(2, ctypes.c_ulong)
            self.p = _P()


def _factory(cls_name: str, iid: str) -> Com:
    hs, out = _P(), _P()
    _combase.WindowsCreateString(cls_name, len(cls_name), ctypes.byref(hs))
    try:
        hr = _combase.RoGetActivationFactory(hs, ctypes.addressof(_GUID[iid]), ctypes.byref(out))
    finally:
        _combase.WindowsDeleteString(hs)
    if hr < 0:
        raise OSError(f"no {cls_name}: HRESULT 0x{hr & 0xFFFFFFFF:08X}")
    return Com(out)


def supported() -> bool:
    _combase.RoInitialize(1)
    f = _factory("Windows.Graphics.Capture.GraphicsCaptureSession", "SessionStatics")
    flag = ctypes.c_ubyte()
    f.call(6, (_P, ctypes.addressof(flag)))
    f.release()
    return bool(flag.value)


def request_borderless() -> str:
    """Ask Windows to allow capture without the yellow border."""
    _combase.RoInitialize(1)
    try:
        f = _factory("Windows.Graphics.Capture.GraphicsCaptureAccess", "AccessStatics")
        op = f.out(6, (ctypes.c_int, 0))
        info = op.query("AsyncInfo")
        status = ctypes.c_int()
        for _ in range(200):
            info.call(7, (_P, ctypes.addressof(status)))
            if status.value:
                break
            time.sleep(0.01)
        return f"async status {status.value} (1 = completed)"
    except OSError as exc:
        return str(exc)


class Capture:
    """A capture session on one window; ``grab`` returns the newest frame."""

    def __init__(self, hwnd: int):
        _combase.RoInitialize(1)
        self.notes: list[str] = []
        dev, ctx = _P(), _P()
        hr = -1
        for driver, name in ((1, "hardware"), (5, "warp")):
            hr = _d3d11.D3D11CreateDevice(None, driver, None, 0x20, None, 0, 7, ctypes.byref(dev),
                                          None, ctypes.byref(ctx))
            if hr >= 0:
                self.notes.append(name)
                break
        if hr < 0:
            raise OSError(f"no D3D11 device: 0x{hr & 0xFFFFFFFF:08X}")
        self.dev, self.ctx = Com(dev), Com(ctx)
        dxgi = self.dev.query("DxgiDevice")
        insp = _P()
        if _d3d11.CreateDirect3D11DeviceFromDXGIDevice(dxgi.p, ctypes.byref(insp)) < 0:
            raise OSError("no WinRT D3D device")
        dxgi.release()
        inspectable = Com(insp)
        self.rtdev = inspectable.query("D3DDevice")
        inspectable.release()
        interop = _factory("Windows.Graphics.Capture.GraphicsCaptureItem", "ItemInterop")
        self.item = interop.out(3, (wt.HWND, hwnd), (_P, ctypes.addressof(_GUID["Item"])))
        interop.release()
        self.size = Size()
        self.item.call(7, (_P, ctypes.addressof(self.size)))
        statics = _factory("Windows.Graphics.Capture.Direct3D11CaptureFramePool", "PoolStatics2")
        self.pool = statics.out(6, (_P, self.rtdev.p), (ctypes.c_int, 87), (ctypes.c_int, 2),
                                (Size, self.size))
        statics.release()
        self.session = self.pool.out(10, (_P, self.item.p))
        for iid, label in (("Session2", "cursor-off"), ("Session3", "border-off")):
            try:
                s = self.session.query(iid)
                s.call(7, (ctypes.c_ubyte, 0))
                s.release()
                self.notes.append(label)
            except OSError as exc:
                self.notes.append(f"{label} failed ({exc})")
        self.session.call(6)
        self.staging = None

    def grab(self, timeout: float = 1.0):
        """(image, seconds waited) for the newest frame; None if the window
        produced no new frame within ``timeout`` (static content sends none)."""
        t0 = time.perf_counter()
        frame = None
        while time.perf_counter() - t0 < timeout:
            nxt = self.pool.out(7)
            if nxt is not None:
                if frame is not None:
                    self._close(frame)
                frame = nxt
                continue
            if frame is not None:
                break
            time.sleep(0.001)
        if frame is None:
            return None
        try:
            return self._read(frame), time.perf_counter() - t0
        finally:
            self._close(frame)

    def _read(self, frame):
        from PIL import Image
        surface = frame.out(6)
        access = surface.query("DxgiAccess")
        tex = access.out(3, (_P, ctypes.addressof(_GUID["Texture2D"])))
        access.release()
        surface.release()
        content = Size()
        frame.call(8, (_P, ctypes.addressof(content)))
        d = TexDesc()
        tex.raw(10, None, (_P, ctypes.addressof(d)))
        if self.staging is None:
            sd = TexDesc(d.w, d.h, 1, 1, d.format, 1, 0, 3, 0, 0x20000, 0)
            self.staging = self.dev.out(5, (_P, ctypes.addressof(sd)), (_P, None))
        self.ctx.raw(47, None, (_P, self.staging.p), (_P, tex.p))
        tex.release()
        m = Mapped()
        self.ctx.call(14, (_P, self.staging.p), (wt.UINT, 0), (wt.UINT, 1), (wt.UINT, 0),
                      (_P, ctypes.addressof(m)))
        try:
            data = ctypes.string_at(m.data, m.row * d.h)
        finally:
            self.ctx.raw(15, None, (_P, self.staging.p), (wt.UINT, 0))
        img = Image.frombuffer("RGB", (d.w, d.h), data, "raw", "BGRX", m.row, 1)
        return img.crop((0, 0, min(d.w, content.w), min(d.h, content.h)))

    @staticmethod
    def _close(obj):
        try:
            c = obj.query("Closable")
            c.call(6)
            c.release()
        finally:
            obj.release()

    def close(self):
        for obj in (self.session, self.pool):
            self._close(obj)
        for obj in (self.staging, self.item, self.rtdev, self.ctx, self.dev):
            if obj is not None:
                obj.release()
