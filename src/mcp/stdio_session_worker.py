"""Single persistent Stdio MCP session worker owning one subprocess and ClientSession."""
from __future__ import annotations

import asyncio
from concurrent.futures import Future
import contextvars
from dataclasses import dataclass
from datetime import timedelta
import inspect
import queue
import threading
from typing import Any, Callable

import anyio

from src.mcp.bounded_stdio_transport import bounded_stdio_client
from src.runtime_cancellation import CancellationRequested, is_cancel_requested

_STOP_SENTINEL = object()


@dataclass(frozen=True)
class StdioSessionKey:
    server_name: str
    command: str
    args: tuple[str, ...]
    cwd: str
    env: tuple[tuple[str, str], ...]
    elicitation_enabled: bool

    def base_identity(self) -> tuple[Any, ...]:
        return (self.server_name, self.command, self.args, self.cwd, self.env)


@dataclass
class _SessionRequest:
    op: Callable[..., Any]
    caller_context: contextvars.Context
    elicitation_callback: Any
    read_timeout: timedelta | None
    cancel_source: Any
    future: Future[Any]


def unwrap_single_exception_group(exc: BaseException) -> BaseException:
    current = exc
    while isinstance(current, BaseExceptionGroup) and len(current.exceptions) == 1:
        current = current.exceptions[0]
    return current


def is_transport_failure(exc: BaseException) -> bool:
    unwrapped = unwrap_single_exception_group(exc)
    if isinstance(
        unwrapped,
        (
            anyio.ClosedResourceError,
            anyio.BrokenResourceError,
            anyio.EndOfStream,
            BrokenPipeError,
            ConnectionError,
            EOFError,
            TimeoutError,
            OSError,
        ),
    ):
        return True
    if type(unwrapped).__name__ == "McpError":
        text = str(unwrapped).lower()
        return any(token in text for token in ("connection closed", "closed", "broken pipe", "eof"))
    return False


async def _invoke_op(op: Callable[..., Any], session: Any, init_result: Any) -> Any:
    if len(inspect.signature(op).parameters) >= 2:
        return await op(session, init_result)
    return await op(session)


async def _run_op_with_cancel(coro_factory: Callable[[], Any], cancel_source: Any) -> Any:
    if cancel_source is None:
        return await coro_factory()
    if is_cancel_requested(cancel_source):
        raise CancellationRequested("Operation cancelled.")
    result_box: dict[str, Any] = {}
    error_box: list[BaseException] = []
    cancelled = False

    async with anyio.create_task_group() as task_group:
        async def execute() -> None:
            try:
                result_box["value"] = await coro_factory()
            except BaseException as exc:
                if not isinstance(exc, anyio.get_cancelled_exc_class()):
                    error_box.append(exc)
            finally:
                task_group.cancel_scope.cancel()

        async def watch_cancel() -> None:
            nonlocal cancelled
            while True:
                if is_cancel_requested(cancel_source):
                    cancelled = True
                    task_group.cancel_scope.cancel()
                    return
                await anyio.sleep(0.05)

        task_group.start_soon(execute)
        task_group.start_soon(watch_cancel)

    if cancelled:
        raise CancellationRequested("Operation cancelled.")
    if error_box:
        raise error_box[0]
    return result_box.get("value")


class PersistentStdioSession:
    """Owns one stdio MCP subprocess and ClientSession inside a dedicated worker event loop."""

    def __init__(
        self,
        key: StdioSessionKey,
        *,
        idle_timeout_seconds: float,
        on_closed: Callable[[StdioSessionKey, "PersistentStdioSession"], None],
        startup_cancel: Any = None,
        max_line_bytes: int | None = None,
        max_recoverable_bytes: int | None = None,
    ) -> None:
        self.key = key
        self._idle_timeout = max(0.05, float(idle_timeout_seconds))
        self._on_closed = on_closed
        self._startup_cancel = startup_cancel
        self._max_line_bytes = max_line_bytes
        self._max_recoverable_bytes = max_recoverable_bytes
        self._queue: queue.Queue[Any] = queue.Queue()
        self._state_lock = threading.Lock()
        self._closed = False
        self._ready = threading.Event()
        self._startup_error: BaseException | None = None
        self._oversized_reply_poisoned = False
        self._active_elicitation_callback: Any = None
        self._thread = threading.Thread(
            target=self._run_worker,
            name=f"mcp-stdio-{key.server_name}",
            daemon=True,
        )
        self._thread.start()

    @property
    def is_alive(self) -> bool:
        with self._state_lock:
            return not self._closed and self._thread.is_alive()

    @property
    def oversized_reply_poisoned(self) -> bool:
        with self._state_lock:
            return self._oversized_reply_poisoned

    def _mark_oversized_poisoned(self, _exc: BaseException) -> None:
        with self._state_lock:
            self._oversized_reply_poisoned = True

    def wait_ready(self) -> None:
        self._ready.wait()
        if self._startup_error is not None:
            raise self._startup_error

    def submit(
        self,
        op: Callable[..., Any],
        *,
        elicitation_callback: Any = None,
        read_timeout: timedelta | None = None,
        cancel_source: Any = None,
    ) -> Any:
        self.wait_ready()
        with self._state_lock:
            if self._closed:
                raise anyio.ClosedResourceError("Persistent stdio MCP session is closed.")
            req = _SessionRequest(
                op=op,
                caller_context=contextvars.copy_context(),
                elicitation_callback=elicitation_callback,
                read_timeout=read_timeout,
                cancel_source=cancel_source,
                future=Future(),
            )
            self._queue.put(req)
        return req.future.result()

    def close(self, *, join_timeout: float = 3.0) -> None:
        with self._state_lock:
            if not self._closed:
                self._closed = True
                self._queue.put(_STOP_SENTINEL)
        if join_timeout > 0 and self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=join_timeout)

    def _run_worker(self) -> None:
        try:
            anyio.run(self._serve, backend="asyncio")
        except BaseException as exc:
            unwrapped = unwrap_single_exception_group(exc)
            if not self._ready.is_set():
                self._startup_error = unwrapped
                self._ready.set()
        finally:
            self._drain_pending_on_exit()
            self._on_closed(self.key, self)

    def _drain_pending_on_exit(self) -> None:
        with self._state_lock:
            self._closed = True
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            if isinstance(item, _SessionRequest) and not item.future.done():
                item.future.set_exception(anyio.ClosedResourceError("Persistent stdio MCP session closed."))

    def _next_request_blocking(self) -> _SessionRequest | None:
        try:
            item = self._queue.get(timeout=self._idle_timeout)
        except queue.Empty:
            with self._state_lock:
                if not self._queue.empty():
                    item = self._queue.get_nowait()
                else:
                    self._closed = True
                    return None
        if item is _STOP_SENTINEL:
            return None
        return item

    async def _dispatch_elicitation(self, context: Any, params: Any) -> Any:
        cb = self._active_elicitation_callback
        if cb is not None:
            return await cb(context, params)
        import mcp.types as mcp_types

        return mcp_types.ErrorData(
            code=mcp_types.INVALID_REQUEST,
            message="Elicitation not supported",
        )

    async def _serve(self) -> None:
        from mcp import ClientSession
        from mcp.client.stdio import StdioServerParameters

        env_dict = dict(self.key.env) if self.key.env else None
        params = StdioServerParameters(
            command=self.key.command,
            args=list(self.key.args),
            env=env_dict,
            cwd=self.key.cwd or None,
        )
        session_kwargs: dict[str, Any] = {"read_timeout_seconds": None}
        if self.key.elicitation_enabled:
            session_kwargs["elicitation_callback"] = self._dispatch_elicitation

        async with bounded_stdio_client(
            params,
            max_line_bytes=self._max_line_bytes,
            max_recoverable_bytes=self._max_recoverable_bytes,
            on_unrecoverable=self._mark_oversized_poisoned,
        ) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream, **session_kwargs) as session:
                init_result = await _run_op_with_cancel(session.initialize, self._startup_cancel)
                self._ready.set()

                while True:
                    req = await anyio.to_thread.run_sync(self._next_request_blocking)
                    if req is None:
                        return
                    keep_alive = await self._execute_request(session, init_result, req)
                    if not keep_alive:
                        with self._state_lock:
                            self._closed = True
                        return

    async def _execute_request(
        self,
        session: Any,
        init_result: Any,
        req: _SessionRequest,
    ) -> bool:
        self._active_elicitation_callback = req.elicitation_callback
        loop = asyncio.get_running_loop()

        async def _run() -> Any:
            async def _call() -> Any:
                return await _invoke_op(req.op, session, init_result)

            if req.read_timeout is not None:
                with anyio.fail_after(req.read_timeout.total_seconds()):
                    return await _run_op_with_cancel(_call, req.cancel_source)
            return await _run_op_with_cancel(_call, req.cancel_source)

        try:
            task = loop.create_task(_run(), context=req.caller_context)
            value = await task
        except BaseException as exc:
            unwrapped = unwrap_single_exception_group(exc)
            if not req.future.done():
                req.future.set_exception(unwrapped)
            if isinstance(unwrapped, CancellationRequested) or is_transport_failure(unwrapped):
                return False
            return True
        else:
            if not req.future.done():
                req.future.set_result(value)
            return True
        finally:
            self._active_elicitation_callback = None
