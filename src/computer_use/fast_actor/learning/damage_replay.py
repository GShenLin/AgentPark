"""One process-wide launch gate. Every discrete loss keeps an independent training example."""
from __future__ import annotations

from collections import deque
from threading import Condition, Thread
from time import monotonic
from uuid import uuid4

from ...realtime.impact import ImpactEvidence
from .damage_replay_worker import (
    LaunchGate,
    ReplayWorker,
    _GATE,
    _ProtocolError,
    _ShutdownDeadlineError,
    _StudyExecutionError,
    _WORKER,
    _WorkerTransientError,
)

DEFAULT_STARTUP_TIMEOUT_S = 15.0
DEFAULT_REQUEST_TIMEOUT_S = 8.0
DEFAULT_SHUTDOWN_TIMEOUT_S = 2.0
DEFAULT_CLOSE_TIMEOUT_S = 30.0
DEFAULT_MAX_ATTEMPTS = 2
_TEARDOWN_GRACE_S = 1.5


class DamageReplay:
    """Queue immutable references only on the perception thread. All IPC is off the input path."""

    def __init__(
        self,
        *,
        startup_timeout_s: float = DEFAULT_STARTUP_TIMEOUT_S,
        request_timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
        shutdown_timeout_s: float = DEFAULT_SHUTDOWN_TIMEOUT_S,
        close_timeout_s: float = DEFAULT_CLOSE_TIMEOUT_S,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        worker_command: tuple[str, ...] | list[str] | None = None,
        launch_gate: LaunchGate | None = None,
    ):
        if startup_timeout_s <= 0 or request_timeout_s <= 0:
            raise ValueError('Startup and request timeouts must be positive.')
        if shutdown_timeout_s < 0 or close_timeout_s < 0:
            raise ValueError('Shutdown and close timeouts must be non-negative.')
        if max_attempts < 1:
            raise ValueError('max_attempts must be at least 1.')
        self.condition = Condition()
        self.pending = deque()
        self.closed = False
        self.thread = None
        self.results = []
        self.persist = None
        self.tasks = {}
        self.jobs = []
        self.accepted = set()
        self.declines = 0
        self._startup_timeout_s = float(startup_timeout_s)
        self._request_timeout_s = float(request_timeout_s)
        self._shutdown_timeout_s = float(shutdown_timeout_s)
        self._close_timeout_s = float(close_timeout_s)
        self._max_attempts = int(max_attempts)
        self._command = tuple(worker_command) if worker_command is not None else None
        self._gate = launch_gate if launch_gate is not None else _GATE
        self._worker: ReplayWorker | None = None
        self._close_deadline: float | None = None
        self._persisting_frame: int | None = None
        self._shutdown_timed_out = False

    def submit(self, loss, samples, segment, *, intervention=None):
        if loss.decline_from is not None:
            self.declines += 1
            return
        with self.condition:
            if self.closed or loss.frame in self.accepted:
                return
            self.accepted.add(loss.frame)
            # No JPEG or desktop data leaves the recorder. Keep independent cuts in a burst.
            frames = [(s.ms, s.frame, s.subjects) for s in samples
                      if s.segment == segment and loss.at_ms - 2300 <= s.ms < loss.at_ms]
            evidence = intervention or ImpactEvidence(
                key=uuid4().hex, response=None, before=loss.before, after=loss.after, reaction_ms=0,
            )
            self.tasks[loss.frame] = dict(key=evidence.key, at_ms=loss.at_ms, status='queued')
            self.pending.append((loss, frames, evidence))
            if self.thread is None:
                self.thread = Thread(target=self._run, daemon=True, name='damage-replay-dispatch')
                self.thread.start()
            self.condition.notify()

    @property
    def single_item_budget_s(self) -> float:
        """Bounded worst-case wall budget for one queued hit across configured attempts."""
        return self._max_attempts * (self._startup_timeout_s + self._request_timeout_s + self._gate.interval_s)

    def _get_close_deadline(self) -> float | None:
        with self.condition:
            return self._close_deadline

    def _set_worker(self, worker: ReplayWorker | None) -> None:
        with self.condition:
            self._worker = worker

    def _discard_worker(self) -> None:
        with self.condition:
            worker = self._worker
            self._worker = None
        if worker is not None:
            worker.kill()

    def _record_failure(
        self, frames: list[int], error: str, *, attempts: int, worker: ReplayWorker | None, reused: bool,
        elapsed_ms: int = 0, attempt_elapsed_ms: int | None = None, prior_attempts: list[dict] | None = None,
    ) -> None:
        job = dict(status='failed', frames=frames, attempts=attempts, elapsed_ms=elapsed_ms, error=error[:360])
        if attempt_elapsed_ms is not None:
            job['attempt_elapsed_ms'] = attempt_elapsed_ms
        if worker is not None:
            job.update(pid=worker.pid, launched_ms=worker.launched_ms, reused=reused)
        if prior_attempts:
            job['prior_error'] = prior_attempts[0]['error']
            job['prior_attempts'] = list(prior_attempts)
        with self.condition:
            for frame in frames:
                self.tasks[frame].update(status='failed', error=job['error'])
            self.jobs.append(job)
            self.condition.notify_all()

    def _fail_remaining(
        self, current_frame: int | None, error: str, *, attempts: int, worker: ReplayWorker | None, reused: bool,
        elapsed_ms: int = 0, attempt_elapsed_ms: int | None = None, prior_attempts: list[dict] | None = None,
    ) -> None:
        if current_frame is not None:
            self._record_failure(
                [current_frame], error, attempts=attempts, worker=worker, reused=reused,
                elapsed_ms=elapsed_ms, attempt_elapsed_ms=attempt_elapsed_ms, prior_attempts=prior_attempts,
            )
        with self.condition:
            remaining = [loss.frame for loss, _, _ in self.pending]
            self.pending.clear()
        if remaining:
            self._record_failure(remaining, error, attempts=0, worker=None, reused=False, elapsed_ms=0)

    def _ensure_worker(self, *, frame: int, attempt: int) -> tuple[ReplayWorker, bool, int]:
        worker = self._worker
        if worker is not None and worker.is_alive():
            with self.condition:
                self.tasks[frame].update(status='processing', pid=worker.pid, attempt=attempt)
            return worker, True, 0
        if worker is not None:
            self._discard_worker()
        child, started = self._gate.start(self._command, get_close_deadline=self._get_close_deadline)
        worker = ReplayWorker(child, started)
        self._set_worker(worker)
        with self.condition:
            self.tasks[frame].update(status='processing', pid=worker.pid, attempt=attempt)
        startup_ms = worker.wait_ready(self._startup_timeout_s, get_close_deadline=self._get_close_deadline)
        return worker, False, startup_ms

    def _persist_row(self, frame: int, row) -> bool:
        if not self.persist:
            return False
        with self.condition:
            self._persisting_frame = frame
            self.tasks[frame].update(status='persisting')
            self.condition.notify_all()
        try:
            return bool(self.persist([row]))
        finally:
            with self.condition:
                self._persisting_frame = None
                self.condition.notify_all()

    def _process_one(self, loss, frames, evidence) -> bool:
        """Process one hit with bounded recovery. Returns False when shutdown deadline stops the loop."""
        event = dict(
            frame=loss.frame,
            at_ms=loss.at_ms,
            intervention=evidence.model_dump(),
            samples=[[ms, frame, [[s.number, s.views.hex()] for s in subjects]] for ms, frame, subjects in frames],
        )
        item_started = monotonic()
        prior_attempts: list[dict] = []
        for attempt in range(1, self._max_attempts + 1):
            close_deadline = self._get_close_deadline()
            if close_deadline is not None and monotonic() >= close_deadline:
                self._discard_worker()
                self._fail_remaining(
                    loss.frame, 'TimeoutError: Replay shutdown deadline exceeded.',
                    attempts=attempt - 1, worker=None, reused=False,
                    elapsed_ms=round((monotonic() - item_started) * 1000), prior_attempts=prior_attempts,
                )
                return False
            attempt_started = monotonic()
            worker: ReplayWorker | None = None
            reused = False
            startup_ms = 0
            try:
                worker, reused, startup_ms = self._ensure_worker(frame=loss.frame, attempt=attempt)
                compute_started = monotonic()
                row = worker.study(
                    event, timeout_s=self._request_timeout_s, get_close_deadline=self._get_close_deadline,
                )
                if (row.frame, row.at_ms, row.timing.evidence if row.timing else None) != (
                    loss.frame, loss.at_ms, evidence
                ):
                    raise _ProtocolError('Replay did not preserve contact identities.')
                stored = self._persist_row(loss.frame, row)
                finished = monotonic()
                job = dict(
                    pid=worker.pid, launched_ms=worker.launched_ms, reused=reused, attempts=attempt,
                    status='learned', frames=[loss.frame], startup_ms=startup_ms,
                    compute_ms=round((finished - compute_started) * 1000),
                    attempt_elapsed_ms=round((finished - attempt_started) * 1000),
                    elapsed_ms=round((finished - item_started) * 1000),
                    studies=[row.summary()],
                )
                if prior_attempts:
                    job['prior_error'] = prior_attempts[0]['error']
                    job['prior_attempts'] = list(prior_attempts)
                with self.condition:
                    self.results.append(row)
                    self.tasks[row.frame].update(
                        status='learned', durable=stored, finding=row.timing.finding,
                        next_test=row.timing.next_test, target_lead_ms=row.timing.target_lead_ms,
                    )
                    self.jobs.append(job)
                    self.condition.notify_all()
                return True
            except _ShutdownDeadlineError as exc:
                failed_at = monotonic()
                failed_worker = worker or self._worker
                self._discard_worker()
                self._fail_remaining(
                    loss.frame, f'TimeoutError: {exc}', attempts=attempt, worker=failed_worker, reused=reused,
                    elapsed_ms=round((failed_at - item_started) * 1000),
                    attempt_elapsed_ms=round((failed_at - attempt_started) * 1000), prior_attempts=prior_attempts,
                )
                return False
            except _WorkerTransientError as exc:
                failed_at = monotonic()
                failed_worker = worker or self._worker
                self._discard_worker()
                err = exc.format()
                attempt_ms = round((failed_at - attempt_started) * 1000)
                if attempt < self._max_attempts:
                    close_deadline = self._get_close_deadline()
                    if close_deadline is None or monotonic() < close_deadline:
                        record = dict(attempt=attempt, elapsed_ms=attempt_ms, error=err)
                        if failed_worker is not None:
                            record.update(pid=failed_worker.pid, launched_ms=failed_worker.launched_ms, reused=reused)
                        prior_attempts.append(record)
                        continue
                self._record_failure(
                    [loss.frame], err, attempts=attempt, worker=failed_worker, reused=reused,
                    elapsed_ms=round((failed_at - item_started) * 1000),
                    attempt_elapsed_ms=attempt_ms, prior_attempts=prior_attempts,
                )
                return True
            except _ProtocolError as exc:
                failed_at = monotonic()
                failed_worker = worker or self._worker
                self._discard_worker()
                self._record_failure(
                    [loss.frame], f'ValueError: {exc}', attempts=attempt, worker=failed_worker, reused=reused,
                    elapsed_ms=round((failed_at - item_started) * 1000),
                    attempt_elapsed_ms=round((failed_at - attempt_started) * 1000), prior_attempts=prior_attempts,
                )
                return True
            except _StudyExecutionError as exc:
                failed_at = monotonic()
                self._record_failure(
                    [loss.frame], f'RuntimeError: {exc}', attempts=attempt, worker=worker, reused=reused,
                    elapsed_ms=round((failed_at - item_started) * 1000),
                    attempt_elapsed_ms=round((failed_at - attempt_started) * 1000), prior_attempts=prior_attempts,
                )
                return True
            except Exception as exc:
                failed_at = monotonic()
                if worker is None:
                    self._discard_worker()
                self._record_failure(
                    [loss.frame], f'{type(exc).__name__}: {exc}', attempts=attempt, worker=worker, reused=reused,
                    elapsed_ms=round((failed_at - item_started) * 1000),
                    attempt_elapsed_ms=round((failed_at - attempt_started) * 1000), prior_attempts=prior_attempts,
                )
                return True
        return True

    def _run(self):
        try:
            while True:
                with self.condition:
                    self.condition.wait_for(lambda: self.pending or self.closed)
                    if not self.pending:
                        return
                    loss, frames, evidence = self.pending.popleft()
                if not self._process_one(loss, frames, evidence):
                    return
        finally:
            with self.condition:
                worker = self._worker
                self._worker = None
                close_deadline = self._close_deadline
                leftover = [loss.frame for loss, _, _ in self.pending]
                self.pending.clear()
            if worker is not None:
                wait_s = self._shutdown_timeout_s
                if close_deadline is not None:
                    wait_s = min(wait_s, max(0.0, close_deadline - monotonic()))
                worker.shutdown(wait_s)
            if leftover:
                self._record_failure(
                    leftover, 'RuntimeError: Replay worker stopped before draining queued studies.',
                    attempts=0, worker=None, reused=False, elapsed_ms=0,
                )

    def snapshot(self):
        with self.condition:
            return tuple(self.results)

    def finish(self, timeout: float | None = None) -> bool:
        """Close submissions and wait boundedly for drain/teardown. Returns False if persist remains blocked."""
        limit = self._close_timeout_s if timeout is None else max(0.0, float(timeout))
        deadline = monotonic() + limit
        with self.condition:
            self.closed = True
            if self._close_deadline is None or deadline < self._close_deadline:
                self._close_deadline = deadline
            worker = self._worker
            self.condition.notify_all()
        if worker is not None:
            worker.wake()
        thread = self.thread
        if thread is None:
            return True
        remaining = deadline - monotonic()
        if remaining > 0:
            thread.join(timeout=remaining)
        if not thread.is_alive():
            return True
        with self.condition:
            in_persist = self._persisting_frame is not None
        if not in_persist:
            thread.join(timeout=_TEARDOWN_GRACE_S)
        if not thread.is_alive():
            return True
        # Dispatcher is blocked inside synchronous persist past the shutdown budget.
        # Kill any idle worker subprocess and fail unstarted queued items without forging
        # completion or retryable failure for the in-flight persist.
        with self.condition:
            self._shutdown_timed_out = True
            worker = self._worker
            self._worker = None
            queued = [loss.frame for loss, _, _ in self.pending]
            self.pending.clear()
        if worker is not None:
            worker.kill()
        if queued:
            self._record_failure(
                queued, 'TimeoutError: Replay shutdown deadline exceeded while persist remained blocked.',
                attempts=0, worker=None, reused=False, elapsed_ms=0,
            )
        return False

    def stats(self):
        with self.condition:
            out = dict(
                accepted=len(self.accepted),
                cumulative_declines=self.declines,
                completed=len(self.results),
                jobs=list(self.jobs),
                tasks=[dict(row, frame=frame) for frame, row in self.tasks.items()],
            )
            if self._shutdown_timed_out:
                out['shutdown_timed_out'] = True
                out['shutdown_incomplete'] = bool(self.thread and self.thread.is_alive())
                if self._persisting_frame is not None:
                    out['persisting_frame'] = self._persisting_frame
            return out


__all__ = [
    'DEFAULT_CLOSE_TIMEOUT_S',
    'DEFAULT_MAX_ATTEMPTS',
    'DEFAULT_REQUEST_TIMEOUT_S',
    'DEFAULT_SHUTDOWN_TIMEOUT_S',
    'DEFAULT_STARTUP_TIMEOUT_S',
    'DamageReplay',
    'LaunchGate',
    'ReplayWorker',
    '_GATE',
    '_WORKER',
]
