from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any


class _AsyncWaiter:
    __slots__ = ("loop", "event", "notified")

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.event = asyncio.Event()
        self.notified = False


class GraphEventStreamStore:
    def __init__(self, *, history_limit: int = 4096) -> None:
        self._lock = threading.Lock()
        self._condition = threading.Condition(self._lock)
        self._versions: dict[str, int] = {}
        self._events: dict[str, dict[str, Any]] = {}
        self._history_limit = max(1, int(history_limit))
        self._history: dict[str, deque[dict[str, Any]]] = {}
        self._global_version = 0
        self._global_history: deque[dict[str, Any]] = deque(maxlen=self._history_limit)
        self._listeners: set[Callable[[dict[str, Any]], None]] = set()
        self._async_waiters: set[_AsyncWaiter] = set()

    def subscribe(self, listener: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        """Subscribe to live publications without replay or bounded-history loss."""
        with self._lock:
            self._listeners.add(listener)

        def unsubscribe() -> None:
            with self._lock:
                self._listeners.discard(listener)
        return unsubscribe

    @staticmethod
    def _graph_id(value: object) -> str:
        return str(value or "default").strip() or "default"

    def publish(self, graph_id: str, event: dict[str, Any]) -> None:
        safe_graph_id = self._graph_id(graph_id)
        if not isinstance(event, dict):
            raise TypeError("graph event must be an object")
        with self._condition:
            version = int(self._versions.get(safe_graph_id) or 0) + 1
            self._versions[safe_graph_id] = version
            payload = dict(event)
            payload["graph_id"] = safe_graph_id
            payload["version"] = version
            self._events[safe_graph_id] = payload
            history = self._history.setdefault(safe_graph_id, deque(maxlen=self._history_limit))
            history.append(payload)
            self._global_version += 1
            global_payload = dict(payload)
            global_payload["global_version"] = self._global_version
            self._global_history.append(global_payload)
            self._condition.notify_all()
            listeners = tuple(self._listeners)
            waiters = [w for w in self._async_waiters if not w.notified]
            for waiter in waiters:
                waiter.notified = True
        for waiter in waiters:
            try:
                waiter.loop.call_soon_threadsafe(waiter.event.set)
            except RuntimeError:
                pass
        for listener in listeners:
            listener(dict(global_payload))

    def evict_graph(self, graph_id: str) -> None:
        safe_graph_id = self._graph_id(graph_id)
        with self._lock:
            self._versions.pop(safe_graph_id, None)
            self._events.pop(safe_graph_id, None)
            self._history.pop(safe_graph_id, None)

    def get(self, graph_id: str) -> dict[str, Any]:
        safe_graph_id = self._graph_id(graph_id)
        with self._lock:
            version = int(self._versions.get(safe_graph_id) or 0)
            event = self._events.get(safe_graph_id)
            if isinstance(event, dict):
                return dict(event)
            return {"graph_id": safe_graph_id, "version": version}

    def _pick_graph_event_locked(self, safe_graph_id: str, target_version: int) -> dict[str, Any]:
        version = int(self._versions.get(safe_graph_id) or 0)
        history = self._history.get(safe_graph_id)
        if history:
            oldest = int(history[0].get("version") or 0)
            idx = max(0, target_version - oldest + 1)
            if idx < len(history):
                return dict(history[idx])
        event = self._events.get(safe_graph_id)
        if isinstance(event, dict):
            return dict(event)
        return {"graph_id": safe_graph_id, "version": version}

    def _pick_global_event_locked(self, target_version: int) -> dict[str, Any] | None:
        if self._global_version <= target_version:
            return None
        if self._global_history:
            oldest_version = int(self._global_history[0].get("global_version") or 0)
            expected_version = target_version + 1
            if oldest_version > expected_version:
                return {
                    "event": "stream_gap",
                    "from_global_version": expected_version,
                    "to_global_version": oldest_version - 1,
                    "global_version": oldest_version - 1,
                }
            idx = max(0, expected_version - oldest_version)
            if idx < len(self._global_history):
                return dict(self._global_history[idx])
        return None

    def _pick_global_batch_locked(self, target_version: int, max_batch: int = 64) -> list[dict[str, Any]]:
        if self._global_version <= target_version or not self._global_history:
            return []
        oldest_version = int(self._global_history[0].get("global_version") or 0)
        expected_version = target_version + 1
        if oldest_version > expected_version:
            return [{
                "event": "stream_gap",
                "from_global_version": expected_version,
                "to_global_version": oldest_version - 1,
                "global_version": oldest_version - 1,
            }]
        start_idx = max(0, expected_version - oldest_version)
        limit = max(1, int(max_batch or 1))
        end_idx = min(len(self._global_history), start_idx + limit)
        return [dict(self._global_history[i]) for i in range(start_idx, end_idx)]

    def wait_for_change(self, graph_id: str, last_version: int, timeout: float = 15.0) -> dict[str, Any]:
        safe_graph_id = self._graph_id(graph_id)
        target_version = int(last_version or 0)
        deadline = time.monotonic() + max(0.1, float(timeout or 0.1))
        with self._condition:
            while int(self._versions.get(safe_graph_id) or 0) <= target_version:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._condition.wait(timeout=remaining)
            return self._pick_graph_event_locked(safe_graph_id, target_version)

    def get_global_version(self) -> int:
        with self._lock:
            return self._global_version

    def wait_for_global_change(self, last_version: int, timeout: float = 15.0) -> dict[str, Any] | None:
        target_version = int(last_version or 0)
        deadline = time.monotonic() + max(0.1, float(timeout or 0.1))
        with self._condition:
            while self._global_version <= target_version:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._condition.wait(timeout=remaining)
            return self._pick_global_event_locked(target_version)

    async def wait_for_global_change_async(self, last_version: int, timeout: float = 15.0) -> dict[str, Any] | None:
        """Await the next global event without blocking a worker thread."""
        target_version = int(last_version or 0)
        deadline = time.monotonic() + max(0.1, float(timeout or 0.1))
        waiter = _AsyncWaiter(asyncio.get_running_loop())
        with self._lock:
            ready = self._pick_global_event_locked(target_version)
            if ready is not None:
                return ready
            self._async_waiters.add(waiter)
        try:
            while True:
                with self._lock:
                    ready = self._pick_global_event_locked(target_version)
                    if ready is not None:
                        return ready
                    waiter.event.clear()
                    waiter.notified = False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                try:
                    await asyncio.wait_for(waiter.event.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    with self._lock:
                        return self._pick_global_event_locked(target_version)
        finally:
            with self._lock:
                self._async_waiters.discard(waiter)

    async def wait_for_global_changes_async(
        self,
        last_version: int,
        timeout: float = 15.0,
        max_batch: int = 64,
    ) -> list[dict[str, Any]]:
        """Await and drain up to ``max_batch`` global events in a single lock/wake cycle."""
        target_version = int(last_version or 0)
        deadline = time.monotonic() + max(0.1, float(timeout or 0.1))
        waiter = _AsyncWaiter(asyncio.get_running_loop())
        with self._lock:
            batch = self._pick_global_batch_locked(target_version, max_batch)
            if batch:
                return batch
            self._async_waiters.add(waiter)
        try:
            while True:
                with self._lock:
                    batch = self._pick_global_batch_locked(target_version, max_batch)
                    if batch:
                        return batch
                    waiter.event.clear()
                    waiter.notified = False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return []
                try:
                    await asyncio.wait_for(waiter.event.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    with self._lock:
                        return self._pick_global_batch_locked(target_version, max_batch)
        finally:
            with self._lock:
                self._async_waiters.discard(waiter)


__all__ = ["GraphEventStreamStore"]
