"""Execution-scoped SendInput timing telemetry without global history or key payload retention."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import threading
import time

SLOW_SEND_MS = 50.0


class InputSendRecorder:
    """Exact per-execution send counters; stores only operation kind, counts, and durations."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._count = 0
        self._slow_count = 0
        self._failed_count = 0
        self._last_kind: str | None = None
        self._last_ms = 0.0
        self._max_ms = 0.0
        self._in_flight: tuple[str, float] | None = None
        self._diagnostics_error: str | None = None

    def begin(self, kind: str, started: float) -> None:
        with self._lock:
            self._in_flight = (kind, started)

    def end(self, kind: str, duration_ms: float, ok: bool) -> None:
        with self._lock:
            self._in_flight = None
            self._count += 1
            if duration_ms > SLOW_SEND_MS:
                self._slow_count += 1
            if not ok:
                self._failed_count += 1
            self._last_kind = kind
            self._last_ms = duration_ms
            if duration_ms > self._max_ms:
                self._max_ms = duration_ms

    def note_error(self, exc: Exception, *, clear_in_flight: bool = False) -> None:
        with self._lock:
            if clear_in_flight:
                self._in_flight = None
            self._diagnostics_error = f'{type(exc).__name__}: {exc}'

    def snapshot(self, *, now: float | None = None) -> dict:
        at = time.perf_counter() if now is None else now
        with self._lock:
            in_flight = self._in_flight
            data = {
                'count': self._count,
                'slow_count': self._slow_count,
                'failed_count': self._failed_count,
                'last_kind': self._last_kind,
                'last_ms': round(self._last_ms, 1),
                'max_ms': round(self._max_ms, 1),
                'in_flight_kind': in_flight[0] if in_flight is not None else None,
                'in_flight_ms': round(max(0.0, (at - in_flight[1]) * 1000.0), 1) if in_flight is not None else 0.0,
            }
            if self._diagnostics_error is not None:
                data['diagnostics_error'] = self._diagnostics_error
            return data


_CURRENT_RECORDER: ContextVar[InputSendRecorder | None] = ContextVar('agentpark_input_send_recorder', default=None)


@contextmanager
def bind_send_recorder(recorder: InputSendRecorder):
    """Bind an execution-scoped InputSendRecorder to the current execution context."""
    token = _CURRENT_RECORDER.set(recorder)
    try:
        yield recorder
    finally:
        _CURRENT_RECORDER.reset(token)


def record_send(kind: str, fn):
    """Run fn directly when unbound, or record duration/outcome without masking fn failures."""
    recorder = _CURRENT_RECORDER.get()
    if recorder is None:
        return fn()
    started = time.perf_counter()
    try:
        recorder.begin(kind, started)
    except Exception as exc:
        recorder.note_error(exc)
    ok = False
    try:
        result = fn()
        ok = True
        return result
    finally:
        finished = time.perf_counter()
        duration_ms = max(0.0, (finished - started) * 1000.0)
        try:
            recorder.end(kind, duration_ms, ok)
        except Exception as exc:
            recorder.note_error(exc, clear_in_flight=True)
