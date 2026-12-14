"""Bounded graceful RTC cleanup, independently owned from signalling tasks."""
from __future__ import annotations

import asyncio
import traceback

from .diagnostics import record_failure

CLOSE_TIMEOUT = 5.0
MAX_PENDING_CLEANUPS = 100


class ConnectionCleanup:
    def __init__(self):
        self.tasks: set[asyncio.Task] = set()
        self.monitors: set[asyncio.Task] = set()

    def require_capacity(self) -> None:
        if len(self.tasks) >= MAX_PENDING_CLEANUPS:
            raise ConnectionError("RTC cleanup backlog reached its resource limit.")

    async def close(self, peer: str, link) -> None:
        task = asyncio.create_task(link.pc.close(), name=f"peer-close-{peer[:12]}")
        self.tasks.add(task)

        def finished(completed):
            self.tasks.discard(completed)
            if not completed.cancelled():
                error = completed.exception()
                if error is not None:
                    record_failure("peer_transport_cleanup_failed", error,
                                   peer_id=peer, session_id=link.session_id)

        task.add_done_callback(finished)

        async def monitor():
            done, _ = await asyncio.wait({task}, timeout=CLOSE_TIMEOUT)
            if not done:
                stack = "".join("".join(traceback.format_stack(frame)) for frame in task.get_stack())
                record_failure("peer_transport_cleanup_failed", TimeoutError(), peer_id=peer,
                               session_id=link.session_id, timeout_seconds=CLOSE_TIMEOUT,
                               pending_stack=stack)
                task.cancel()
                # Don't wait indefinitely for third-party code to acknowledge
                # cancellation. Retain ownership and observe its eventual result.

        watcher = asyncio.create_task(monitor(), name=f"peer-cleanup-{peer[:12]}")
        self.monitors.add(watcher)
        watcher.add_done_callback(self.monitors.discard)
        await asyncio.shield(watcher)

    async def drain(self) -> None:
        if self.monitors:
            await asyncio.gather(*(asyncio.shield(task) for task in self.monitors))
