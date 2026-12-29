"""Arrival-order (FIFO) fair read-write concurrency lock for tool execution."""
from __future__ import annotations

from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field
import threading
from typing import Any, Literal

from src.runtime_cancellation import (
    CancellationRequested,
    cancel_source_from_agent,
    is_cancel_requested,
    register_cancel_callback,
)
from src.tool.tool_call_protocol import ToolCallEnvelope, build_tool_call_error_execution

ConcurrencyMode = Literal["read", "write"]
_VALID_MODES = frozenset({"read", "write"})

READ_ONLY_TOOL_NAMES: frozenset[str] = frozenset({
    "read_file", "rg_list_files", "rg_search_text", "view_image",
    "search_workspace_files", "list_directories", "inspect_workspace",
    "list_execution_devices", "inspect_execution_workspace", "list_peer_devices",
    "list_deferred_context_keys", "get_deferred_context", "tool_search",
    "search_node_memory", "read_node_memory", "search_memory", "get_task_direction",
    "list_knowledge", "search_knowledge", "read_knowledge",
    "list_skill_resources", "read_skill_resource",
    "list_windows", "list_apps", "get_window", "get_window_state",
    "inspect_region", "read_window_watch", "read_console_session", "read_tool_task",
})
_RW_LOCK_EXEMPT_TOOLS: frozenset[str] = frozenset({"wait_tool_task", "read_tool_task", "stop_tool_task"})

_BIND_LOCK = threading.Lock()
_ACTIVE_TICKET_DEFER: ContextVar[Callable[[Callable[[Callable[[Any], None]], None]], bool] | None] = ContextVar(
    "agentpark_active_rw_ticket_defer",
    default=None,
)
_RESERVED_RW_TICKET: ContextVar[tuple["ToolRWLock", "RWLockTicket"] | None] = ContextVar(
    "agentpark_reserved_rw_ticket",
    default=None,
)


def _normalize_mode(mode: object) -> ConcurrencyMode:
    text = str(mode or "").strip().lower()
    if text not in _VALID_MODES:
        raise ValueError(f"Tool concurrency mode must be 'read' or 'write', got {mode!r}.")
    return text  # type: ignore[return-value]


def resolve_tool_concurrency_mode(
    func: object,
    tool_name: str | None,
    *,
    declaration: dict[str, Any] | None = None,
) -> ConcurrencyMode:
    """Resolve whether a tool runs with shared 'read' or exclusive 'write' concurrency."""
    if func is not None:
        explicit = getattr(func, "tool_concurrency_mode", None)
        if explicit is not None:
            return _normalize_mode(explicit)
        read_only = getattr(func, "read_only", None)
        if isinstance(read_only, bool):
            return "read" if read_only else "write"
    if isinstance(declaration, dict) and declaration.get("concurrency_mode") is not None:
        return _normalize_mode(declaration.get("concurrency_mode"))
    return "read" if str(tool_name or "").strip() in READ_ONLY_TOOL_NAMES else "write"


@dataclass
class RWLockTicket:
    """Queue ticket preserving strict model tool_call arrival order."""

    mode: ConcurrencyMode
    granted: bool = False
    cancelled: bool = False
    released: bool = False
    _lock_id: int = field(default=0, repr=False)


class ToolRWLock:
    """Strict arrival-order (FIFO) fair read-write lock with cancellation support."""

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._active_readers: int = 0
        self._active_writer: bool = False
        self._queue: deque[RWLockTicket] = deque()

    def reserve(self, mode: ConcurrencyMode) -> RWLockTicket:
        ticket = RWLockTicket(mode=_normalize_mode(mode), _lock_id=id(self))
        with self._cond:
            self._queue.append(ticket)
        return ticket

    def _can_grant_locked(self, ticket: RWLockTicket) -> bool:
        if ticket.cancelled or ticket.granted or ticket.released:
            return False
        if ticket.mode == "write":
            return not self._active_writer and self._active_readers == 0 and bool(self._queue) and self._queue[0] is ticket
        if self._active_writer:
            return False
        for queued in self._queue:
            if queued is ticket:
                return True
            if queued.mode == "write":
                return False
        return False

    def _remove_from_queue_locked(self, ticket: RWLockTicket) -> None:
        try:
            self._queue.remove(ticket)
        except ValueError:
            pass

    def acquire_ticket(self, ticket: RWLockTicket, cancel_event: Any = None) -> bool:
        if ticket._lock_id != id(self):
            raise ValueError("RWLockTicket does not belong to this ToolRWLock instance.")

        def _wake() -> None:
            with self._cond:
                self._cond.notify_all()

        unregister = register_cancel_callback(cancel_event, _wake)
        try:
            with self._cond:
                while True:
                    if ticket.cancelled:
                        raise CancellationRequested("Tool execution cancelled while waiting for RW lock.")
                    if is_cancel_requested(cancel_event):
                        ticket.cancelled = True
                        self._remove_from_queue_locked(ticket)
                        self._cond.notify_all()
                        raise CancellationRequested("Tool execution cancelled while waiting for RW lock.")
                    if self._can_grant_locked(ticket):
                        self._remove_from_queue_locked(ticket)
                        ticket.granted = True
                        if ticket.mode == "write":
                            self._active_writer = True
                        else:
                            self._active_readers += 1
                        return True
                    self._cond.wait(timeout=0.05 if cancel_event is not None else None)
        finally:
            unregister()

    def release_ticket(self, ticket: RWLockTicket) -> None:
        if ticket._lock_id != id(self):
            raise ValueError("RWLockTicket does not belong to this ToolRWLock instance.")
        with self._cond:
            if ticket.released:
                return
            ticket.released = True
            if ticket.granted:
                self._release_mode_locked(ticket.mode)
            else:
                ticket.cancelled = True
                self._remove_from_queue_locked(ticket)
                self._cond.notify_all()

    def discard_ticket(self, ticket: RWLockTicket) -> None:
        if ticket._lock_id != id(self):
            return
        with self._cond:
            if ticket.granted or ticket.released:
                return
            ticket.cancelled = True
            ticket.released = True
            self._remove_from_queue_locked(ticket)
            self._cond.notify_all()

    def acquire(self, mode: ConcurrencyMode, cancel_event: Any = None) -> bool:
        return self.acquire_ticket(self.reserve(mode), cancel_event=cancel_event)

    def release(self, mode: ConcurrencyMode) -> None:
        with self._cond:
            self._release_mode_locked(_normalize_mode(mode))

    def _release_mode_locked(self, mode: ConcurrencyMode) -> None:
        if mode == "write":
            if not self._active_writer:
                raise RuntimeError("Cannot release write lock: no active writer.")
            self._active_writer = False
        else:
            if self._active_readers <= 0:
                raise RuntimeError("Cannot release read lock: no active readers.")
            self._active_readers -= 1
        self._cond.notify_all()

    @contextmanager
    def read(self, cancel_event: Any = None):
        ticket = self.reserve("read")
        self.acquire_ticket(ticket, cancel_event=cancel_event)
        try:
            yield ticket
        finally:
            self.release_ticket(ticket)

    @contextmanager
    def write(self, cancel_event: Any = None):
        ticket = self.reserve("write")
        self.acquire_ticket(ticket, cancel_event=cancel_event)
        try:
            yield ticket
        finally:
            self.release_ticket(ticket)

    @property
    def active_readers(self) -> int:
        with self._cond:
            return self._active_readers

    @property
    def active_writer(self) -> bool:
        with self._cond:
            return self._active_writer

    @property
    def queued_count(self) -> int:
        with self._cond:
            return len(self._queue)


def tool_rw_lock_for(agent: object) -> ToolRWLock:
    if agent is None:
        return ToolRWLock()
    with _BIND_LOCK:
        existing = getattr(agent, "_tool_rw_lock", None)
        if isinstance(existing, ToolRWLock):
            return existing
        lock = ToolRWLock()
        setattr(agent, "_tool_rw_lock", lock)
        return lock


def defer_current_rw_ticket_release(attach_on_completed: Callable[[Callable[[Any], None]], None]) -> bool:
    defer_fn = _ACTIVE_TICKET_DEFER.get()
    return bool(defer_fn(attach_on_completed)) if callable(defer_fn) else False


def _resolve_agent_tool_mode(agent: object, tool_name: str) -> ConcurrencyMode:
    tools = getattr(agent, "tools", None)
    if tools is not None:
        getter = getattr(tools, "get_tool_concurrency_mode", None)
        if callable(getter):
            return getter(tool_name)
        func_map = getattr(tools, "function_map", None)
        return resolve_tool_concurrency_mode(func_map.get(tool_name) if isinstance(func_map, dict) else None, tool_name)
    func_map = getattr(agent, "function_map", None)
    return resolve_tool_concurrency_mode(func_map.get(tool_name) if isinstance(func_map, dict) else None, tool_name)


def _extract_task_meta(task: Any, task_to_meta: Callable[[Any], tuple[Any, Any]] | None) -> tuple[str | None, str | None]:
    if callable(task_to_meta):
        try:
            name, call_id = task_to_meta(task)
            return (str(name).strip() if name else None), (str(call_id) if call_id is not None else None)
        except Exception:
            return None, None
    if isinstance(task, ToolCallEnvelope):
        return task.name, task.call_id
    return None, None


@contextmanager
def acquire_reserved_rw_ticket(cancel_event: Any = None):
    """Acquire the current task's pre-reserved arrival-order RW ticket around actual execution."""
    reserved = _RESERVED_RW_TICKET.get()
    if reserved is None:
        yield
        return
    rw_lock, ticket = reserved
    rw_lock.acquire_ticket(ticket, cancel_event=cancel_event)
    deferred_state = {"deferred": False}

    def _defer(attach_on_completed: Callable[[Callable[[Any], None]], None]) -> bool:
        if not deferred_state["deferred"]:
            deferred_state["deferred"] = True
            attach_on_completed(lambda _final_result: rw_lock.release_ticket(ticket))
        return True

    token = _ACTIVE_TICKET_DEFER.set(_defer)
    try:
        yield
    finally:
        _ACTIVE_TICKET_DEFER.reset(token)
        if not deferred_state["deferred"]:
            rw_lock.release_ticket(ticket)


def _run_with_ticket(
    *, rw_lock: ToolRWLock, ticket: RWLockTicket | None, task: Any,
    run_task: Callable[[Any], Any], cancel_source: Any,
) -> Any:
    if ticket is None:
        return run_task(task)
    if getattr(run_task, "_acquires_reserved_rw_ticket", False):
        reserved_token = _RESERVED_RW_TICKET.set((rw_lock, ticket))
        try:
            return run_task(task)
        finally:
            _RESERVED_RW_TICKET.reset(reserved_token)
            rw_lock.discard_ticket(ticket)
    reserved_token = _RESERVED_RW_TICKET.set((rw_lock, ticket))
    try:
        with acquire_reserved_rw_ticket(cancel_source):
            return run_task(task)
    finally:
        _RESERVED_RW_TICKET.reset(reserved_token)
        rw_lock.discard_ticket(ticket)


def execute_tasks_parallel_ordered(
    agent: object,
    tasks: list[Any],
    run_task: Callable[[Any], Any],
    *,
    build_error_result: Callable[[Any, Exception, int], Any] | None = None,
    task_to_meta: Callable[[Any], tuple[Any, Any]] | None = None,
) -> list[Any]:
    """Execute a turn's tasks in parallel with FIFO arrival-order RW locking and ordered results."""
    if not isinstance(tasks, list) or not tasks:
        return []

    def _handle_error(task: Any, error: Exception, index: int) -> Any:
        if isinstance(error, CancellationRequested) and isinstance(task, ToolCallEnvelope):
            return build_tool_call_error_execution(task, status="stopped", error=str(error))
        if callable(build_error_result):
            return build_error_result(task, error, index)
        tool_name, call_id = _extract_task_meta(task, task_to_meta)
        builder = getattr(agent, "_build_tool_execution_result", None)
        if callable(builder):
            status = "stopped" if isinstance(error, CancellationRequested) else "error"
            return builder(status=status, tool_name=tool_name, call_id=call_id, error=str(error))
        raise error

    rw_lock = tool_rw_lock_for(agent)
    cancel_source = cancel_source_from_agent(agent)
    tickets: list[RWLockTicket | None] = []
    for task in tasks:
        tool_name, _ = _extract_task_meta(task, task_to_meta)
        tickets.append(
            rw_lock.reserve(_resolve_agent_tool_mode(agent, tool_name))
            if (tool_name and tool_name not in _RW_LOCK_EXEMPT_TOOLS)
            else None
        )

    resolve_workers = getattr(agent, "_resolve_parallel_workers", None)
    max_workers = resolve_workers(len(tasks)) if callable(resolve_workers) else len(tasks)
    try:
        if max_workers <= 1 or len(tasks) == 1:
            ordered = []
            for index, task in enumerate(tasks):
                try:
                    ordered.append(_run_with_ticket(rw_lock=rw_lock, ticket=tickets[index], task=task, run_task=run_task, cancel_source=cancel_source))
                except Exception as exc:
                    ordered.append(_handle_error(task, exc, index))
            return ordered

        ordered_results: list[Any] = [None] * len(tasks)
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_index = {
                executor.submit(
                    copy_context().run, _run_with_ticket,
                    rw_lock=rw_lock, ticket=tickets[index], task=task, run_task=run_task, cancel_source=cancel_source,
                ): index
                for index, task in enumerate(tasks)
            }
            for future in as_completed(future_to_index):
                index = future_to_index[future]
                try:
                    ordered_results[index] = future.result()
                except Exception as exc:
                    ordered_results[index] = _handle_error(tasks[index], exc, index)

        for index, result in enumerate(ordered_results):
            if result is None:
                ordered_results[index] = _handle_error(tasks[index], RuntimeError("Tool worker returned no result."), index)
        return ordered_results
    finally:
        for ticket in tickets:
            if ticket is not None:
                rw_lock.discard_ticket(ticket)


__all__ = [
    "ConcurrencyMode",
    "READ_ONLY_TOOL_NAMES",
    "RWLockTicket",
    "ToolRWLock",
    "acquire_reserved_rw_ticket",
    "defer_current_rw_ticket_release",
    "execute_tasks_parallel_ordered",
    "resolve_tool_concurrency_mode",
    "tool_rw_lock_for",
]
