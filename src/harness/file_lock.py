"""OS-backed shared/exclusive leases, including spawned node workers."""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import time

if os.name == "nt":
    import ctypes
    from ctypes import wintypes
    import msvcrt

    class _Overlapped(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _KERNEL32.LockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_Overlapped),
    ]
    _KERNEL32.LockFileEx.restype = wintypes.BOOL
    _KERNEL32.UnlockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_Overlapped),
    ]
    _KERNEL32.UnlockFileEx.restype = wintypes.BOOL

_LOCK_BUSY_MESSAGE = "Harness installation or runtime is busy in another process."
_LOCK_RETRY_INITIAL_SEC = 0.005
_LOCK_RETRY_MAX_SEC = 0.025


class HarnessBusyError(RuntimeError):
    """The installation lease is already held by an incompatible operation."""


@contextmanager
def file_lease(path: Path, *, exclusive: bool, timeout: float = 0.0):
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = (time.monotonic() + timeout) if timeout > 0 else 0.0
    delay = _LOCK_RETRY_INITIAL_SEC
    with path.open("a+b") as stream:
        if os.name == "nt":
            handle = msvcrt.get_osfhandle(stream.fileno())
            flags = 1 | (2 if exclusive else 0)
            overlap = _Overlapped()
            while True:
                if _KERNEL32.LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(overlap)):
                    break
                code = ctypes.get_last_error()
                if code != 33:
                    raise ctypes.WinError(code)
                if deadline <= 0.0:
                    raise HarnessBusyError(_LOCK_BUSY_MESSAGE)
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise HarnessBusyError(_LOCK_BUSY_MESSAGE)
                time.sleep(min(delay, remaining))
                delay = min(delay * 2.0, _LOCK_RETRY_MAX_SEC)
            try:
                yield
            finally:
                if not _KERNEL32.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(overlap)):
                    raise ctypes.WinError(ctypes.get_last_error())
        else:
            import fcntl

            flags = (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB
            while True:
                try:
                    fcntl.flock(stream.fileno(), flags)
                    break
                except BlockingIOError as exc:
                    if deadline <= 0.0:
                        raise HarnessBusyError(_LOCK_BUSY_MESSAGE) from exc
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        raise HarnessBusyError(_LOCK_BUSY_MESSAGE) from exc
                    time.sleep(min(delay, remaining))
                    delay = min(delay * 2.0, _LOCK_RETRY_MAX_SEC)
            try:
                yield
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
