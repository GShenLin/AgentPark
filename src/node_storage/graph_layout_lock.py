"""Cross-thread and cross-process serialization of graph layout allocation."""
from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator

_thread_locks_guard = threading.Lock()
_thread_locks: dict[str, threading.RLock] = {}


@contextmanager
def graph_layout_lock(graph_dir: str, timeout_seconds: float = 30.0) -> Iterator[None]:
    safe_dir = os.path.abspath(graph_dir)
    os.makedirs(safe_dir, exist_ok=True)
    with _thread_locks_guard:
        thread_lock = _thread_locks.setdefault(safe_dir, threading.RLock())
    with thread_lock:
        lock_path = os.path.join(safe_dir, ".layout.lock")
        with open(lock_path, "a+b") as handle:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            _lock_file(handle, timeout_seconds)
            try:
                yield
            finally:
                _unlock_file(handle)


def _lock_file(handle: Any, timeout_seconds: float) -> None:
    deadline = time.monotonic() + max(0.1, timeout_seconds)
    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        while True:
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("timed out acquiring graph layout lock")
                time.sleep(0.05)
    else:
        import fcntl

        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("timed out acquiring graph layout lock")
                time.sleep(0.05)


def _unlock_file(handle: Any) -> None:
    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
