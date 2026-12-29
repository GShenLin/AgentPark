"""Thread-safe pool of persistent Stdio MCP sessions with idle eviction and auto-recovery."""
from __future__ import annotations

import atexit
from datetime import timedelta
from pathlib import Path
import threading
from typing import Any, Callable

import anyio

from src.mcp.lifecycle import mark_mcp_stopped
from src.mcp.oversized_reply import OversizedReplyUnrecoverableError
from src.mcp.stdio_session_worker import (
    PersistentStdioSession,
    StdioSessionKey,
    is_transport_failure,
)
from src.runtime_cancellation import is_cancel_requested

DEFAULT_STDIO_SESSION_IDLE_TIMEOUT_SECONDS = 300.0


def _local_python_module_mtime(key: StdioSessionKey) -> float:
    """Return latest source mtime for local `-m src.<pkg>` stdio MCP servers so code edits auto-recycle stale processes."""
    args = key.args
    if len(args) < 2 or args[0] != "-m":
        return 0.0
    mod = str(args[1] or "").strip()
    if not mod.startswith("src."):
        return 0.0
    base_root = Path(key.cwd) if key.cwd else Path.cwd()
    parts = mod.split(".")
    pkg_dir = base_root.joinpath(*parts)
    search_dirs: list[Path] = []
    if pkg_dir.is_dir():
        search_dirs.append(pkg_dir)
    if len(parts) >= 2:
        parent_dir = base_root.joinpath(*parts[:2])
        if parent_dir.is_dir() and parent_dir not in search_dirs:
            search_dirs.append(parent_dir)
    latest = 0.0
    for folder in search_dirs:
        for py_file in folder.rglob("*.py"):
            try:
                mt = py_file.stat().st_mtime
                if mt > latest:
                    latest = mt
            except OSError:
                pass
    return latest


class StdioMcpSessionPool:
    """Thread-safe pool of persistent stdio MCP sessions keyed by server launch config."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[StdioSessionKey, PersistentStdioSession] = {}
        self._session_mtimes: dict[StdioSessionKey, float] = {}

    def _on_session_closed(self, key: StdioSessionKey, session: PersistentStdioSession) -> None:
        mark_stopped = False
        with self._lock:
            if self._sessions.get(key) is session:
                del self._sessions[key]
                self._session_mtimes.pop(key, None)
            mark_stopped = not any(
                k.server_name == key.server_name and s.is_alive
                for k, s in self._sessions.items()
            )
        if mark_stopped and key.server_name:
            mark_mcp_stopped(key.server_name, transport="stdio")

    def _acquire(
        self,
        key: StdioSessionKey,
        *,
        idle_timeout_seconds: float,
        cancel_source: Any = None,
        prefer_any_existing_base: bool = False,
    ) -> tuple[PersistentStdioSession, bool]:
        cur_mtime = _local_python_module_mtime(key)
        stale_to_close: list[PersistentStdioSession] = []
        with self._lock:
            existing = self._sessions.get(key)
            if existing is not None and existing.is_alive:
                started_mt = self._session_mtimes.get(key, 0.0)
                if cur_mtime > 0.0 and started_mt > 0.0 and cur_mtime > started_mt + 1e-6:
                    del self._sessions[key]
                    self._session_mtimes.pop(key, None)
                    stale_to_close.append(existing)
                else:
                    return existing, True
            if prefer_any_existing_base:
                base = key.base_identity()
                for candidate_key, candidate in list(self._sessions.items()):
                    if candidate_key.base_identity() == base and candidate.is_alive:
                        started_mt = self._session_mtimes.get(candidate_key, 0.0)
                        if cur_mtime > 0.0 and started_mt > 0.0 and cur_mtime > started_mt + 1e-6:
                            del self._sessions[candidate_key]
                            self._session_mtimes.pop(candidate_key, None)
                            stale_to_close.append(candidate)
                        else:
                            return candidate, True
            created = PersistentStdioSession(
                key,
                idle_timeout_seconds=idle_timeout_seconds,
                on_closed=self._on_session_closed,
                startup_cancel=cancel_source,
            )
            self._sessions[key] = created
            self._session_mtimes[key] = cur_mtime
        for stale in stale_to_close:
            stale.close(join_timeout=1.5)
        return created, False

    def _discard(self, key: StdioSessionKey, session: PersistentStdioSession) -> None:
        with self._lock:
            if self._sessions.get(key) is session:
                del self._sessions[key]
                self._session_mtimes.pop(key, None)
        session.close(join_timeout=1.5)

    def run_operation_sync(
        self,
        key: StdioSessionKey,
        op: Callable[..., Any],
        *,
        idle_timeout_seconds: float = DEFAULT_STDIO_SESSION_IDLE_TIMEOUT_SECONDS,
        elicitation_callback: Any = None,
        read_timeout: timedelta | None = None,
        cancel_source: Any = None,
        prefer_any_existing_base: bool = False,
    ) -> Any:
        session, reused = self._acquire(
            key,
            idle_timeout_seconds=idle_timeout_seconds,
            cancel_source=cancel_source,
            prefer_any_existing_base=prefer_any_existing_base,
        )
        try:
            return session.submit(
                op,
                elicitation_callback=elicitation_callback,
                read_timeout=read_timeout,
                cancel_source=cancel_source,
            )
        except BaseException as exc:
            poisoned = isinstance(exc, OversizedReplyUnrecoverableError) or bool(getattr(session, "oversized_reply_poisoned", False))
            if poisoned:
                self._discard(session.key, session)
                raise
            if reused and is_transport_failure(exc) and not is_cancel_requested(cancel_source):
                self._discard(session.key, session)
                fresh, _ = self._acquire(
                    key,
                    idle_timeout_seconds=idle_timeout_seconds,
                    cancel_source=cancel_source,
                    prefer_any_existing_base=False,
                )
                return fresh.submit(
                    op,
                    elicitation_callback=elicitation_callback,
                    read_timeout=read_timeout,
                    cancel_source=cancel_source,
                )
            if is_transport_failure(exc):
                self._discard(session.key, session)
            raise

    def close_server(self, server_name: str) -> int:
        with self._lock:
            targets = [
                (key, sess)
                for key, sess in list(self._sessions.items())
                if key.server_name == server_name
            ]
            for key, _ in targets:
                self._sessions.pop(key, None)
        for _, sess in targets:
            sess.close()
        if targets and server_name:
            mark_mcp_stopped(server_name, transport="stdio")
        return len(targets)

    def close_all(self) -> int:
        with self._lock:
            server_names = {key.server_name for key in self._sessions if key.server_name}
            targets = list(self._sessions.values())
            self._sessions.clear()
        for sess in targets:
            sess.close()
        for name in server_names:
            mark_mcp_stopped(name, transport="stdio")
        return len(targets)

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for sess in self._sessions.values() if sess.is_alive)


_DEFAULT_POOL = StdioMcpSessionPool()
atexit.register(_DEFAULT_POOL.close_all)


def get_stdio_mcp_session_pool() -> StdioMcpSessionPool:
    return _DEFAULT_POOL


def close_all_stdio_mcp_sessions() -> int:
    return _DEFAULT_POOL.close_all()


async def run_pooled_stdio_operation(
    *,
    server_name: str,
    command: str,
    args: list[str],
    cwd: str | None,
    env: dict[str, str] | None,
    op: Callable[..., Any],
    idle_timeout_seconds: float = DEFAULT_STDIO_SESSION_IDLE_TIMEOUT_SECONDS,
    elicitation_callback: Any = None,
    read_timeout: timedelta | None = None,
    cancel_source: Any = None,
    prefer_any_existing_base: bool = False,
) -> Any:
    key = StdioSessionKey(
        server_name=server_name,
        command=command,
        args=tuple(args),
        cwd=cwd or "",
        env=tuple(sorted((env or {}).items())),
        elicitation_enabled=elicitation_callback is not None,
    )
    pool = get_stdio_mcp_session_pool()
    return await anyio.to_thread.run_sync(
        lambda: pool.run_operation_sync(
            key,
            op,
            idle_timeout_seconds=idle_timeout_seconds,
            elicitation_callback=elicitation_callback,
            read_timeout=read_timeout,
            cancel_source=cancel_source,
            prefer_any_existing_base=prefer_any_existing_base,
        )
    )


__all__ = [
    "DEFAULT_STDIO_SESSION_IDLE_TIMEOUT_SECONDS",
    "StdioMcpSessionPool",
    "StdioSessionKey",
    "close_all_stdio_mcp_sessions",
    "get_stdio_mcp_session_pool",
    "run_pooled_stdio_operation",
]
