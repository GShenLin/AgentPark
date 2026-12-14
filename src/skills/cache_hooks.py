"""Decoupled cache invalidation hook so skills need not import capabilities."""
from __future__ import annotations

import threading
from typing import Callable

_LOCK = threading.Lock()
_INVALIDATORS: list[Callable[[str | None, str | None], None]] = []


def register_discovery_cache_invalidator(fn: Callable[[str | None, str | None], None]) -> None:
    with _LOCK:
        if fn not in _INVALIDATORS:
            _INVALIDATORS.append(fn)


def invalidate_discovery_cache(namespace: str | None = None, root: str | None = None) -> None:
    with _LOCK:
        callbacks = tuple(_INVALIDATORS)
    for callback in callbacks:
        callback(namespace, root)


__all__ = ["invalidate_discovery_cache", "register_discovery_cache_invalidator"]
