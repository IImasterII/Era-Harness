"""Windows speech output. The device owns each complete PCM buffer until DONE.

Only the player calls these methods, under its buffer lock. No Python thread
has to wake up in time to supply the next 20 ms of a sentence.
"""
from __future__ import annotations

import ctypes as ct
import time
from collections import deque

import numpy as np


class _Format(ct.Structure):
    _pack_ = 1
    _fields_ = [("format", ct.c_uint16), ("channels", ct.c_uint16),
                ("rate", ct.c_uint32), ("bytes_per_sec", ct.c_uint32),
                ("align", ct.c_uint16), ("bits", ct.c_uint16), ("extra", ct.c_uint16)]


class _Header(ct.Structure):
    _fields_ = [("data", ct.c_void_p), ("size", ct.c_uint32),
                ("recorded", ct.c_uint32), ("user", ct.c_size_t),
                ("flags", ct.c_uint32), ("loops", ct.c_uint32),
                ("next", ct.c_void_p), ("reserved", ct.c_size_t)]


_DONE = 1
_MAPPER = 0xFFFFFFFF


def _check(code: int, name: str):
    if code:
        raise OSError(f"waveOut{name}: MMRESULT {code}")


def pcm16(data: np.ndarray) -> np.ndarray:
    return np.clip(np.rint(data * 32768.), -32768, 32767).astype("<i2", order="C")


class WaveOutput:
    """WinMM shared, default output. PCM and WAVEHDR must outlive waveOutWrite."""
    def __init__(self, rate: int):
        dll = ct.WinDLL("winmm", winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
        handle = ct.c_void_p
        dll.waveOutOpen.argtypes = [ct.POINTER(handle), ct.c_uint, ct.POINTER(_Format),
                                   ct.c_size_t, ct.c_size_t, ct.c_uint]
        for func in (dll.waveOutPrepareHeader, dll.waveOutWrite, dll.waveOutUnprepareHeader):
            func.argtypes = [handle, ct.POINTER(_Header), ct.c_uint]
        dll.waveOutReset.argtypes = dll.waveOutClose.argtypes = [handle]
        self._api = dll
        self._handle = handle()
        self._buffers = deque()
        self.rate = rate
        self.frames = 0
        self.end_at = 0.
        fmt = _Format(1, 1, rate, rate * 2, 2, 16, 0)
        _check(dll.waveOutOpen(ct.byref(self._handle), _MAPPER, ct.byref(fmt), 0, 0, 0), "Open")

    def submit(self, pcm: np.ndarray) -> None:
        if pcm.ndim != 1 or pcm.dtype != np.dtype("<i2") or not pcm.flags.c_contiguous:
            raise ValueError("waveOut expects contiguous PCM16 mono")
        header = _Header(pcm.ctypes.data, pcm.nbytes)
        args = self._handle, ct.byref(header), ct.sizeof(header)
        _check(self._api.waveOutPrepareHeader(*args), "PrepareHeader")
        self._buffers.append((header, pcm))
        result = self._api.waveOutWrite(*args)
        if result:
            _check(self._api.waveOutUnprepareHeader(*args), "UnprepareHeader")
            self._buffers.pop()
            _check(result, "Write")
        self.frames += pcm.size
        self.end_at = max(time.monotonic(), self.end_at) + pcm.size / self.rate

    def poll(self) -> int:
        """Count outstanding buffers in frames. Only the driver marks completion."""
        while self._buffers and self._buffers[0][0].flags & _DONE:
            header, pcm = self._buffers[0]
            _check(self._api.waveOutUnprepareHeader(
                self._handle, ct.byref(header), ct.sizeof(header)), "UnprepareHeader")
            self.frames -= pcm.size
            self._buffers.popleft()
        if not self._buffers:
            self.end_at = 0.
        return self.frames

    def reset(self) -> None:
        if self._buffers:
            _check(self._api.waveOutReset(self._handle), "Reset")
            self.poll()

    def close(self) -> None:
        if self._handle:
            self.reset()
            _check(self._api.waveOutClose(self._handle), "Close")
            self._handle = None
