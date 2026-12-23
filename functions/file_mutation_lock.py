"""Per-canonical-path mutation lock so parallel tool calls on the same file serialize safely."""
from __future__ import annotations

from collections.abc import Iterable
from contextlib import ExitStack, contextmanager
import os
import threading

_REGISTRY_LOCK = threading.Lock()
_PATH_LOCKS: dict[str, threading.RLock] = {}


def canonical_mutation_key(path: str) -> str:
    resolved = os.path.realpath(os.path.abspath(str(path)))
    return os.path.normcase(resolved)


def _lock_for_key(key: str) -> threading.RLock:
    with _REGISTRY_LOCK:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


@contextmanager
def lock_file_paths(paths: Iterable[str]):
    """Acquire canonical per-file locks in sorted order to prevent deadlocks across multi-file patches."""
    keys = sorted({canonical_mutation_key(p) for p in paths if isinstance(p, str) and p.strip()})
    with ExitStack() as stack:
        for key in keys:
            stack.enter_context(_lock_for_key(key))
        yield


__all__ = ["canonical_mutation_key", "lock_file_paths"]
