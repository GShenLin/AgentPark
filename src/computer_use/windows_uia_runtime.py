"""Serial MTA execution with a checked, data-only boundary to backend threads."""
from __future__ import annotations

import queue
import threading
from concurrent.futures import Future
from contextvars import Context, copy_context
from dataclasses import dataclass
from typing import Callable, Generic, TypeVar

from src.runtime_cancellation import CancellationRequested
from .contracts import ComputerUseError

Client = TypeVar('Client')
Result = TypeVar('Result')


def _check_plain_data(value: object, ancestors: set[int] | None = None) -> None:
    if value is None or type(value) in (str, bool, int, float):
        return
    if type(value) not in (list, tuple, dict):
        raise TypeError(f'UI Automation returned a non-data object: {type(value).__name__}')
    ancestors = set() if ancestors is None else ancestors
    if id(value) in ancestors:
        raise TypeError('UI Automation returned cyclic data.')
    ancestors.add(id(value))
    try:
        if type(value) is dict:
            if any(type(key) is not str for key in value):
                raise TypeError('UI Automation data keys must be strings.')
            values = value.values()
        else:
            values = value
        for item in values:
            _check_plain_data(item, ancestors)
    finally:
        ancestors.remove(id(value))


def _forward_error(exc: BaseException) -> Exception:
    if isinstance(exc, CancellationRequested):
        return CancellationRequested(str(exc))
    if isinstance(exc, ComputerUseError):
        return ComputerUseError(str(exc))
    return RuntimeError(f'UI Automation {type(exc).__name__}: {exc}')


@dataclass
class _Request(Generic[Client, Result]):
    operation: Callable[[Client], Result]
    future: Future[Result]
    context: Context


_STOP = object()


class AutomationRuntime(Generic[Client]):
    def __init__(self, initializer: Callable[[], Client], finalizer: Callable[[Client], None]):
        self._initializer = initializer
        self._finalizer = finalizer
        self._requests: queue.Queue = queue.Queue()
        self._ready = threading.Event()
        self._lifecycle_lock = threading.Lock()
        self._closed = False
        self._client: Client | None = None
        self._startup_error: Exception | None = None
        self._shutdown_error: Exception | None = None
        self._thread = threading.Thread(target=self._run, name='computer-use-uia', daemon=True)
        self._thread.start()
        self._ready.wait()
        if self._startup_error is not None:
            self._thread.join()
            raise self._startup_error

    def _execute(self, request: _Request) -> None:
        if not request.future.set_running_or_notify_cancel():
            return
        try:
            result = request.context.run(request.operation, self._client)
            _check_plain_data(result)
        except BaseException as exc:
            # Do not attach the original traceback: it can retain COM pointers.
            request.future.set_exception(_forward_error(exc))
        else:
            request.future.set_result(result)

    def _run(self) -> None:
        try:
            self._client = self._initializer()
        except BaseException as exc:
            self._startup_error = _forward_error(exc)
            self._ready.set()
            return
        self._ready.set()
        try:
            while True:
                request = self._requests.get()
                if request is _STOP:
                    return
                self._execute(request)
                del request
        finally:
            try:
                self._finalizer(self._client)
            except BaseException as exc:
                self._shutdown_error = _forward_error(exc)
            finally:
                self._client = None

    def call(self, operation: Callable[[Client], Result], *, timeout: float | None = None) -> Result:
        if threading.current_thread() is self._thread:
            result = operation(self._client)
            _check_plain_data(result)
            return result
        future: Future[Result] = Future()
        with self._lifecycle_lock:
            if self._closed:
                raise RuntimeError('UI Automation runtime is closed.')
            self._requests.put(_Request(operation, future, copy_context()))
        try:
            return future.result(timeout=timeout)
        except TimeoutError:
            # A COM call already in progress stays on its MTA. Never wait
            # for it with keys held or run a queued, expired request later.
            future.cancel()
            raise

    def close(self) -> None:
        if threading.current_thread() is self._thread:
            raise RuntimeError('UI Automation runtime cannot join its own thread.')
        with self._lifecycle_lock:
            if not self._closed:
                self._closed = True
                self._requests.put(_STOP)
        self._thread.join()
        if self._shutdown_error is not None:
            raise self._shutdown_error
