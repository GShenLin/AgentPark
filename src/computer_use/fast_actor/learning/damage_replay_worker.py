"""Isolated persistent worker transport and process-wide launch throttle for DamageReplay."""
from __future__ import annotations

from collections import deque
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Condition, Lock, Thread
from time import monotonic, sleep

from pydantic import TypeAdapter, ValidationError

from ...realtime.phase_match import Study

_WORKER = Path(__file__).resolve().parents[2] / 'realtime' / 'replay_service.py'
_PROTOCOL_VERSION = 1
_STUDY = TypeAdapter(Study)
_MAX_STDERR_BYTES = 4096
_SHUTDOWN_SENTINEL = object()
_ABORT_SENTINEL = object()


def _reject_json_constant(token: str):
    raise ValueError(f'Unsupported JSON constant: {token}')


class _ShutdownDeadlineError(TimeoutError):
    """Raised when finish() shutdown budget expires before work completes."""


class _WorkerTransientError(RuntimeError):
    """Worker process died or timed out before producing a study result."""

    def __init__(self, message: str, *, error_type: str = 'RuntimeError'):
        super().__init__(message)
        self.error_type = error_type

    def format(self) -> str:
        return f'{self.error_type}: {self}'[:360]


class _ProtocolError(ValueError):
    """Worker violated wire protocol, schema, or contact identity contract."""


class _StudyExecutionError(RuntimeError):
    """Worker explicitly reported an exception while evaluating one study."""


class LaunchGate:
    """Throttle distinct replay worker process launches across the host process."""

    def __init__(self, interval_s: float = 1.0):
        self.lock = Lock()
        self.next_launch = 0.0
        self.interval_s = float(interval_s)

    def start(self, command=None, *, get_close_deadline=None):
        with self.lock:
            while True:
                now = monotonic()
                close_deadline = get_close_deadline() if get_close_deadline else None
                if close_deadline is not None and now >= close_deadline:
                    raise _ShutdownDeadlineError('Replay shutdown deadline exceeded.')
                delay = self.next_launch - now
                if delay <= 0:
                    break
                wait = delay
                if close_deadline is not None:
                    wait = min(wait, max(0.0, close_deadline - now))
                if get_close_deadline is not None:
                    wait = min(wait, 0.05)
                if wait <= 0:
                    raise _ShutdownDeadlineError('Replay shutdown deadline exceeded.')
                sleep(wait)
            cmd = list(command) if command is not None else [sys.executable, '-I', str(_WORKER)]
            # Spawn without BELOW_NORMAL so Windows DLL/Python/NumPy init avoids loader priority
            # starvation under load; replay_service.py lowers itself to BELOW_NORMAL before ready.
            flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
            child = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=flags,
                env=dict(os.environ, OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1', MKL_NUM_THREADS='1'),
            )
            started = monotonic()
            self.next_launch = started + self.interval_s
            return child, started


_GATE = LaunchGate()


class ReplayWorker:
    """Single isolated line-framed worker subprocess with kill-interruptible stdio pumps."""

    def __init__(self, child: subprocess.Popen, started: float):
        self.child = child
        self.pid = child.pid
        self.started = started
        self.launched_ms = round(started * 1000)
        self.ready = False
        self.startup_ms = 0
        self._seq = 0
        self._closed = False
        self._io_cond = Condition()
        self._outbox: deque[bytes | object] = deque()
        self._lines: deque[bytes] = deque()
        self._stdout_eof = False
        self._stdin_failed = False
        self._stderr_lock = Lock()
        self._stderr_chunks: deque[bytes] = deque()
        self._stderr_bytes = 0
        self._stdin_thread = Thread(target=self._pump_stdin, daemon=True, name=f'damage-replay-in-{child.pid}')
        self._stdout_thread = Thread(target=self._pump_stdout, daemon=True, name=f'damage-replay-out-{child.pid}')
        self._stderr_thread = Thread(target=self._pump_stderr, daemon=True, name=f'damage-replay-err-{child.pid}')
        self._stdin_thread.start()
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _pump_stdin(self) -> None:
        stream = self.child.stdin
        try:
            while True:
                with self._io_cond:
                    while not self._outbox:
                        self._io_cond.wait()
                    item = self._outbox.popleft()
                if item is _ABORT_SENTINEL:
                    return
                if item is _SHUTDOWN_SENTINEL:
                    if stream is not None:
                        try:
                            payload = (
                                json.dumps({'protocol': _PROTOCOL_VERSION, 'type': 'shutdown'}, separators=(',', ':'))
                                + '\n'
                            ).encode('ascii')
                            stream.write(payload)
                            stream.flush()
                        except OSError:
                            pass
                        try:
                            stream.close()
                        except OSError:
                            pass
                    return
                if stream is None:
                    raise OSError('Replay worker stdin unavailable.')
                stream.write(item)
                stream.flush()
        except OSError:
            with self._io_cond:
                self._stdin_failed = True
                self._io_cond.notify_all()

    def _pump_stdout(self) -> None:
        stream = self.child.stdout
        try:
            if stream is not None:
                while True:
                    line = stream.readline()
                    if not line:
                        break
                    with self._io_cond:
                        self._lines.append(line)
                        self._io_cond.notify_all()
        except OSError:
            pass
        finally:
            with self._io_cond:
                self._stdout_eof = True
                self._io_cond.notify_all()

    def _pump_stderr(self) -> None:
        stream = self.child.stderr
        try:
            if stream is not None:
                while True:
                    chunk = stream.read(1024)
                    if not chunk:
                        break
                    with self._stderr_lock:
                        self._stderr_chunks.append(chunk)
                        self._stderr_bytes += len(chunk)
                        while self._stderr_bytes > _MAX_STDERR_BYTES and len(self._stderr_chunks) > 1:
                            removed = self._stderr_chunks.popleft()
                            self._stderr_bytes -= len(removed)
        except OSError:
            pass

    def wake(self) -> None:
        with self._io_cond:
            self._io_cond.notify_all()

    def is_alive(self) -> bool:
        if self._closed or not self.ready or self.child.poll() is not None:
            return False
        with self._io_cond:
            return not self._stdout_eof and not self._stdin_failed

    def stderr_tail(self, limit: int = 260) -> str:
        with self._stderr_lock:
            raw = b''.join(self._stderr_chunks)
        return raw.decode('utf-8', 'replace').strip()[-limit:]

    def _exit_error(self, phase: str) -> _WorkerTransientError:
        if self.child.poll() is None:
            try:
                self.child.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass
        self._stderr_thread.join(timeout=0.2)
        rc = self.child.poll()
        tail = self.stderr_tail()
        detail = f'Replay worker exited {rc} during {phase}'
        if tail:
            detail += f': {tail}'
        return _WorkerTransientError(detail, error_type='RuntimeError')

    def _read_line(self, *, phase: str, timeout_s: float, phase_deadline: float, get_close_deadline) -> bytes:
        with self._io_cond:
            while not self._lines and not self._stdout_eof and not self._stdin_failed:
                close_deadline = get_close_deadline() if get_close_deadline else None
                effective = min(phase_deadline, close_deadline) if close_deadline is not None else phase_deadline
                remaining = effective - monotonic()
                if remaining <= 0:
                    if close_deadline is not None and close_deadline <= phase_deadline:
                        raise _ShutdownDeadlineError('Replay shutdown deadline exceeded.')
                    raise _WorkerTransientError(
                        f'Replay worker timed out during {phase} after {timeout_s:g}s.',
                        error_type='TimeoutError',
                    )
                self._io_cond.wait(timeout=remaining)
            if self._lines:
                return self._lines.popleft()
        raise self._exit_error(phase)

    def _parse_line(self, raw_line: bytes, *, phase: str) -> dict:
        try:
            msg = json.loads(raw_line.decode('utf-8'), parse_constant=_reject_json_constant)
        except (UnicodeDecodeError, ValueError) as exc:
            raise _ProtocolError(f'Invalid replay worker JSON during {phase}: {exc}') from exc
        if not isinstance(msg, dict) or msg.get('protocol') != _PROTOCOL_VERSION:
            raise _ProtocolError(f'Invalid replay protocol envelope during {phase}.')
        return msg

    def wait_ready(self, timeout_s: float, get_close_deadline=None) -> int:
        phase_deadline = monotonic() + timeout_s
        raw_line = self._read_line(
            phase='startup', timeout_s=timeout_s, phase_deadline=phase_deadline, get_close_deadline=get_close_deadline,
        )
        msg = self._parse_line(raw_line, phase='startup')
        if msg.get('type') != 'ready':
            raise _ProtocolError(f"Expected replay ready handshake, got {msg.get('type')!r}.")
        self.ready = True
        self.startup_ms = round((monotonic() - self.started) * 1000)
        return self.startup_ms

    def study(self, event: dict, *, timeout_s: float, get_close_deadline=None) -> Study:
        # Both request transmission (which may block on a full pipe) and response wait share one deadline.
        phase_deadline = monotonic() + timeout_s
        self._seq += 1
        req_id = self._seq
        payload = (json.dumps(
            {'protocol': _PROTOCOL_VERSION, 'type': 'study', 'id': req_id, 'event': event},
            separators=(',', ':'),
            allow_nan=False,
        ) + '\n').encode('ascii')
        with self._io_cond:
            if self._closed or self._stdin_failed:
                raise self._exit_error('study')
            self._outbox.append(payload)
            self._io_cond.notify_all()
        raw_line = self._read_line(
            phase='study', timeout_s=timeout_s, phase_deadline=phase_deadline, get_close_deadline=get_close_deadline,
        )
        msg = self._parse_line(raw_line, phase='study')
        if msg.get('type') != 'result' or msg.get('id') != req_id:
            raise _ProtocolError('Replay worker response envelope or request id mismatch.')
        ok = msg.get('ok')
        if not isinstance(ok, bool):
            raise _ProtocolError('Replay worker response missing boolean ok flag.')
        if not ok:
            raise _StudyExecutionError(str(msg.get('error') or 'Replay worker study failed.'))
        try:
            return _STUDY.validate_python(msg.get('study'), strict=True)
        except ValidationError as exc:
            raise _ProtocolError(f'Invalid replay study payload: {exc}') from exc

    def _kill_process(self) -> None:
        if self.child.poll() is None:
            try:
                self.child.kill()
            except OSError:
                pass
            try:
                self.child.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass

    def _finish_teardown(self) -> None:
        for thread in (self._stdin_thread, self._stdout_thread, self._stderr_thread):
            thread.join(timeout=1.0)
        for stream, thread in (
            (self.child.stdin, self._stdin_thread),
            (self.child.stdout, self._stdout_thread),
            (self.child.stderr, self._stderr_thread),
        ):
            if stream is not None and not thread.is_alive():
                try:
                    stream.close()
                except OSError:
                    pass

    def shutdown(self, timeout_s: float) -> None:
        with self._io_cond:
            if self._closed:
                return
            self._closed = True
            self._outbox.append(_SHUTDOWN_SENTINEL)
            self._io_cond.notify_all()
        if self.child.poll() is None:
            try:
                self.child.wait(timeout=max(0.0, timeout_s))
            except subprocess.TimeoutExpired:
                # Terminate child FIRST so any blocked stdin write or read unblocks before closing pipes.
                self._kill_process()
        self._finish_teardown()

    def kill(self) -> None:
        with self._io_cond:
            if self._closed:
                return
            self._closed = True
            self._outbox.clear()
            self._outbox.append(_ABORT_SENTINEL)
            self._io_cond.notify_all()
        # Terminate child FIRST to break pipes immediately without blocking on BufferedWriter.close().
        self._kill_process()
        self._finish_teardown()
