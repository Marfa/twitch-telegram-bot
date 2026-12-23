"""Windows WASAPI endpoint peak meters (stdlib ctypes, no extra packages)."""
from __future__ import annotations

import ctypes
import sys
from ctypes import POINTER, byref, c_float, c_void_p, c_wchar_p, wintypes

_E_RENDER = 0
_E_CAPTURE = 1
_E_CONSOLE = 0
_CLSCTX_ALL = 23
_COINIT_MULTITHREADED = 0


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", wintypes.BYTE * 8),
    ]


def _guid(text: str) -> _GUID:
    value = _GUID()
    hr = ctypes.windll.ole32.CLSIDFromString(c_wchar_p(text), byref(value))
    if hr:
        raise OSError(f"bad guid {text}")
    return value


def _vcall(obj: c_void_p, index: int, restype, argtypes: list, *args):
    vtbl = ctypes.cast(obj, POINTER(POINTER(c_void_p))).contents
    fn = ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)(vtbl[index])
    return fn(obj, *args)


def _release(obj: c_void_p | None) -> None:
    if obj:
        _vcall(obj, 2, wintypes.ULONG, [])


class WasapiMeters:
    """Peak 0..1 for a capture or render endpoint. ``device_id`` may be ``default``."""

    def __init__(self) -> None:
        self._ok = sys.platform == "win32"
        self._ready = False
        self._enum: c_void_p | None = None
        self._meters: dict[str, c_void_p] = {}

    def close(self) -> None:
        for meter in self._meters.values():
            _release(meter)
        self._meters.clear()
        if self._enum is not None:
            _release(self._enum)
            self._enum = None
        self._ready = False

    def _ensure(self) -> bool:
        if self._ready:
            return self._enum is not None
        self._ready = True
        if not self._ok:
            return False
        ole32 = ctypes.OleDLL("ole32")
        ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
        enum = c_void_p()
        hr = ole32.CoCreateInstance(
            byref(_guid("{BCDE0395-E52F-467C-8E3D-C4579291692E}")),
            None,
            _CLSCTX_ALL,
            byref(_guid("{A95664D2-9614-4F35-A746-DE8DB63617E6}")),
            byref(enum),
        )
        if hr or not enum:
            self._ok = False
            return False
        self._enum = enum
        return True

    def peak_mul(self, kind: str, device_id: str) -> float | None:
        if not self._ensure() or self._enum is None:
            return None
        flow = _E_CAPTURE if kind == "capture" else _E_RENDER
        endpoint = self._endpoint_id(flow, device_id)
        if not endpoint:
            return None
        meter = self._meter(endpoint, flow)
        if meter is None:
            return None
        peak = c_float()
        hr = _vcall(meter, 3, ctypes.HRESULT, [POINTER(c_float)], byref(peak))
        if hr:
            self._drop(endpoint)
            return None
        value = float(peak.value)
        if value < 0:
            return 0.0
        if value > 1:
            return 1.0
        return value

    def _endpoint_id(self, flow: int, device_id: str) -> str:
        raw = (device_id or "").strip()
        if raw and raw.lower() != "default":
            return raw
        assert self._enum is not None
        dev = c_void_p()
        hr = _vcall(
            self._enum,
            4,
            ctypes.HRESULT,
            [wintypes.DWORD, wintypes.DWORD, POINTER(c_void_p)],
            flow,
            _E_CONSOLE,
            byref(dev),
        )
        if hr or not dev:
            return ""
        try:
            out = c_wchar_p()
            hr = _vcall(dev, 5, ctypes.HRESULT, [POINTER(c_wchar_p)], byref(out))
            if hr or not out.value:
                return ""
            endpoint = str(out.value)
            ctypes.windll.ole32.CoTaskMemFree(out)
            return endpoint
        finally:
            _release(dev)

    def _meter(self, endpoint: str, flow: int) -> c_void_p | None:
        cached = self._meters.get(endpoint)
        if cached is not None:
            return cached
        assert self._enum is not None
        dev = c_void_p()
        hr = _vcall(
            self._enum,
            5,
            ctypes.HRESULT,
            [c_wchar_p, POINTER(c_void_p)],
            endpoint,
            byref(dev),
        )
        if hr or not dev:
            # Default id can change; caller passed a concrete id from _endpoint_id.
            _ = flow
            return None
        meter = c_void_p()
        try:
            hr = _vcall(
                dev,
                3,
                ctypes.HRESULT,
                [POINTER(_GUID), wintypes.DWORD, c_void_p, POINTER(c_void_p)],
                byref(_guid("{C02216F6-8C67-4B5B-9D00-D008E73E0064}")),
                _CLSCTX_ALL,
                None,
                byref(meter),
            )
        finally:
            _release(dev)
        if hr or not meter:
            return None
        self._meters[endpoint] = meter
        return meter

    def _drop(self, endpoint: str) -> None:
        meter = self._meters.pop(endpoint, None)
        _release(meter)
