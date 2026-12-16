"""Shared WGC reflex loop. Only the desktop lease owner ever dispatches input."""
from __future__ import annotations

from contextvars import copy_context
import os
import threading
from time import perf_counter, sleep
from typing import Callable, Protocol

from src.runtime_cancellation import CancellationRequested, raise_if_cancel_requested, register_cancel_callback
from ..action_inputs import ActionInputs
from ..contracts import ComputerUseError
from ..human_guard import HumanInterruptToken
from .capture import Frame, MAX_FRAME_AGE
from .feedback import Feedback
from .policy import Signal, Tracker, Tuning
from .scheduler import ReflexDevice

PROBE_LIMIT = .100  # Maximum verification duration and maximum age of a verified input sample.


class Controller(Protocol):
    @property
    def next_deadline(self) -> float | None: ...
    @property
    def finished(self) -> bool: ...
    @property
    def stop_reason(self) -> str | None: ...
    @property
    def held(self) -> bool: ...
    def tick(self, signal: Signal | None, revision: int, tuning: Tuning, cancelled: Callable[[], bool]) -> None: ...
    def release(self) -> None: ...
    def stats(self) -> dict: ...


class ReflexEngine:
    """Single-use engine shared by standalone sessions and one fast actor plan."""

    def __init__(
        self,
        seconds: float,
        tuning: Tuning,
        upstream,
        *,
        frame_age_limit: float = MAX_FRAME_AGE,
        probe_limit: float = PROBE_LIMIT,
    ):
        self.seconds = seconds
        self.frame_age_limit = frame_age_limit
        self.probe_limit = probe_limit
        self.token = HumanInterruptToken()
        self.cancel = self.token.combine(upstream)
        self.condition = threading.Condition()
        self.feedback = Feedback()
        self.revision = 0
        self.tuning = tuning
        self.signal: Signal | None = None
        self.context = None
        self.latest_frame: Frame | None = None
        self.valid_from = 0.
        self.workers: list[threading.Thread] = []
        self.active = False
        self.errors: list[str] = []
        self.scheduler: Controller | None = None
        self.stream = None
        self.probe_skips = 0
        self.expired_evaluations = 0

    def _wake(self):
        # A low-level Windows hook can signal cancellation while SendInput is
        # in progress. Never block that callback on the thread sending input.
        if not self.condition.acquire(blocking=False):
            return
        try:
            self.condition.notify_all()
        finally:
            self.condition.release()

    def _worker(self, name, target):
        def run():
            try:
                target()
            except Exception as exc:
                if isinstance(exc, CancellationRequested) and self.cancel.is_set():
                    return
                self.errors.append(f'{name}: {type(exc).__name__}: {exc}')
                self.token.trigger('worker_failed', str(exc))
        worker = threading.Thread(name=name, target=copy_context().run, args=(run,), daemon=True)
        worker.start()
        self.workers.append(worker)

    def _control_context(self, inputs):
        live_mode = self.frame_age_limit > MAX_FRAME_AGE
        probe_interval = .040 if live_mode else .012
        consecutive_timeouts = 0
        while not self.cancel.is_set():
            started = perf_counter()
            checked, controls = inputs.snapshot(live=True)
            if self.cancel.is_set():
                return
            if not controls['player_available']:
                if live_mode and controls.get('player_reason') == 'uia_timeout' and consecutive_timeouts < 3:
                    consecutive_timeouts += 1
                    with self.condition:
                        self.probe_skips += 1
                        if self.context is None or perf_counter() - self.context[0] > self.probe_limit:
                            self.signal = None
                        self.condition.notify_all()
                        self.condition.wait_for(self.cancel.is_set, probe_interval)
                    continue
                raise ComputerUseError(f"No verified foreground control surface: {controls['player_reason']}")
            consecutive_timeouts = 0
            with self.condition:
                controls['probe_ms'] = round((checked-started)*1000, 2)
                if self.context:
                    previous = self.context[1]
                    pending = previous['events'] + controls['events']
                    controls['events'] = pending[-64:]
                    if len(pending) > 64 or previous.get('truncated'):
                        controls['truncated'] = True
                # Never make a stalled query look fresh just by stamping its
                # return time. Recheck native focus on every control edge, too.
                self.context = (checked if checked-started <= self.probe_limit else started), controls
                hold = self.tuning.player_hold
                if checked-started > self.probe_limit or (hold != 'none' and hold not in controls['held']['player']):
                    self.signal = None
                self.condition.notify_all()
                self.condition.wait_for(self.cancel.is_set, max(0., started+probe_interval-perf_counter()))

    def _perceive(self, detector, tracker: Tracker):
        while not self.cancel.is_set():
            frame = self.stream.frames.take(.025)
            if frame is None:
                continue
            with self.condition:
                if not self.context or frame.captured < self.valid_from:
                    continue
                revision, tuning = self.revision, self.tuning
            match, roi = detector.detect(frame.pixels)
            with self.condition:
                if self.cancel.is_set() or revision != self.revision:
                    continue
                checked, controls = self.context
                now = perf_counter()
                age = now-checked
                expired = now-frame.captured > self.frame_age_limit
                if expired or age > self.probe_limit:
                    self.expired_evaluations += int(expired)
                    self.probe_skips += int(age > self.probe_limit)
                    if age > self.probe_limit or self.signal is None or now-self.signal.captured > self.frame_age_limit:
                        self.signal = None
                        tracker.last = None
                    self.condition.notify_all()
                    continue
                self.context = checked, dict(controls, events=[], truncated=False)
                controls = dict(controls, probe_age_ms=round(age*1000, 2))
                signal = tracker.observe(frame.seq, frame.arrived, revision, match, controls, tuning,
                                         captured=frame.captured)
                self.feedback.append(signal, roi, self.origin)
                self.signal, self.latest_frame = signal, frame
                self.condition.notify_all()

    def _dispatch(self, device: ReflexDevice, finish_on_cap: bool):
        next_check = 0.
        deadline = self.origin+self.seconds
        scheduler = self.scheduler

        def expired():
            return self.cancel.is_set() or perf_counter() >= deadline

        while not self.cancel.is_set():
            now = perf_counter()
            if now >= deadline:
                self.token.trigger('duration')
                break
            if now >= next_check:
                device.check()
                next_check = now+.012
            with self.condition:
                if self.cancel.is_set():
                    break
                now = perf_counter()
                if now-(self.feedback.last or self.origin) > 2:
                    raise ComputerUseError('No fresh evaluation for two seconds; session stopped.')
                if self.context and now-self.context[0] > self.probe_limit:
                    self.signal = None
                scheduler.tick(self.signal, self.revision, self.tuning, expired)
                if scheduler.stop_reason:
                    self.token.trigger(scheduler.stop_reason)
                    break
                if finish_on_cap and scheduler.finished:
                    self.token.trigger('plan_complete')
                    break
                due = min(deadline, scheduler.next_deadline or deadline)
                if self.signal and scheduler.held:
                    due = min(due, self.signal.captured+self.frame_age_limit)
                remaining = due-perf_counter()
                if remaining <= 0:
                    continue
                # Condition timeouts can round up to a full Windows timer tick.
                # Close to an edge use short high-resolution sleeps outside the lock.
                if os.name != 'nt' or remaining > .018:
                    self.condition.wait(min(.005, remaining))
                    continue
            sleep(min(.001, remaining))

    def execute(self, window, monitor, device, stream, detector, tracker: Tracker,
                make_scheduler: Callable[[ActionInputs, float], Controller], *,
                workers=(), finish_on_cap=False) -> dict | None:
        """Use the caller's guard, HUD and native lease. Always release before waiting for workers."""
        self.stream = stream
        with ActionInputs(window, monitor, verified_root=device.verified_root).recording() as inputs:
            self.origin = self.valid_from = inputs.origin
            self.scheduler = make_scheduler(inputs, self.origin)
            raise_if_cancel_requested(self.cancel)
            unregister = register_cancel_callback(self.cancel, self._wake)
            try:
                with self.stream.run(self.token):
                    try:
                        self.active = True
                        self._worker('realtime-controls', lambda: self._control_context(inputs))
                        self._worker('realtime-perception', lambda: self._perceive(detector, tracker))
                        for name, target in workers:
                            self._worker(name, target)
                        self._dispatch(device, finish_on_cap)
                    finally:
                        with self.condition:
                            self.active = False
                            self.token.trigger('closed')
                            self.condition.notify_all()
                            self.scheduler.release()
            finally:
                unregister()
                self.token.trigger('closed')
                self._wake()
                until = perf_counter()+2
                for worker in self.workers:
                    worker.join(max(0., until-perf_counter()))
                self.latest_frame = None
            if finish_on_cap and not self.remaining_workers and not self.errors:
                return inputs.receipt()
        return None

    @property
    def remaining_workers(self):
        return [worker.name for worker in self.workers if worker.is_alive()]
