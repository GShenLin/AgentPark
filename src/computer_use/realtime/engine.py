"""Shared WGC reflex loop. Only the desktop lease owner ever dispatches input."""
from __future__ import annotations

from contextvars import copy_context
import inspect
import os
import threading
from time import perf_counter, sleep
from typing import Callable, Protocol

from src.runtime_cancellation import CancellationRequested, raise_if_cancel_requested, register_cancel_callback
from ..action_inputs import ActionInputs
from ..contracts import ComputerUseError, ForegroundLost
from ..human_guard import HumanInterruptToken
from ..input_send_telemetry import bind_send_recorder
from .capture import Frame, MAX_FRAME_AGE
from .engine_diagnostics import EngineDiagnostics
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
        wait_on_focus_loss: bool = False,
        on_foreground_wait: Callable[[bool], None] | None = None,
        pause_token: HumanInterruptToken | None = None,
    ):
        self.seconds = seconds
        self.frame_age_limit = frame_age_limit
        self.probe_limit = probe_limit
        self.wait_on_focus_loss = wait_on_focus_loss
        self.on_foreground_wait = on_foreground_wait
        self.pause_token = pause_token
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
        self.awaiting_foreground = False
        self.foreground_waits = 0
        self.errors: list[str] = []
        self.control_surface_error = None
        self.scheduler: Controller | None = None
        self.stream = None
        self.verified_through = self.requested_through = 0.
        self.probe_skips = 0
        self.expired_evaluations = 0
        self._diag = EngineDiagnostics()

    def diagnostics(self, now: float | None = None) -> dict:
        return self._diag.safe_snapshot(self, now)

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

    def cover_inputs(self, captured, invalidated):
        """Called with the condition held. Only the decision reader waits for the existing probe.

        Pin the candidate frame while the input journal catches up. Following the newest frame
        here can starve a reader when the camera runs faster than the UIA worker.
        """
        if self.verified_through < captured:
            self.requested_through = captured
            self.condition.notify_all()
            self.condition.wait_for(
                lambda: self.verified_through >= captured or self.cancel.is_set() or invalidated.is_set(),
                max(0., captured+self.frame_age_limit-perf_counter()))
        return (self.verified_through >= captured and not self.cancel.is_set()
                and not invalidated.is_set() and perf_counter()-captured <= self.frame_age_limit)

    def _control_context(self, inputs):
        live_mode = self.frame_age_limit > MAX_FRAME_AGE
        probe_interval = .040 if live_mode else .012
        consecutive_timeouts = 0
        while not self.cancel.is_set():
            if self.pause_token is not None and self.pause_token.is_paused:
                with self.condition:
                    self.signal = None
                    self.condition.wait_for(lambda: self.cancel.is_set() or not self.pause_token.is_paused, 0.05)
                continue
            with self._diag.probe as started:
                checked, controls = inputs.snapshot(live=True)
            if self.cancel.is_set():
                return
            if not controls['player_available']:
                reason = controls.get('player_reason')
                if live_mode and reason == 'uia_timeout' and consecutive_timeouts < 3:
                    consecutive_timeouts += 1
                    with self.condition:
                        self.probe_skips += 1
                        if self.context is None or perf_counter() - self.context[0] > self.probe_limit:
                            self.signal = None
                        self.condition.notify_all()
                        self.condition.wait_for(self.cancel.is_set, probe_interval)
                    continue
                if self.wait_on_focus_loss and reason in ('native_focus', 'focus_changed', 'uia_focus', 'uia_timeout'):
                    notify_enter = False
                    with self.condition:
                        if not self.awaiting_foreground:
                            self.awaiting_foreground = True
                            self.foreground_waits += 1
                            notify_enter = True
                        self.signal = None
                        self.context = None
                        self.condition.notify_all()
                    if notify_enter and self.on_foreground_wait is not None:
                        self.on_foreground_wait(True)
                    with self.condition:
                        self.condition.wait_for(self.cancel.is_set, 0.15)
                    continue
                self.control_surface_error = reason
                raise ComputerUseError(f"No verified foreground control surface: {reason}")
            consecutive_timeouts = 0
            notify_resume = False
            with self.condition:
                if self.awaiting_foreground:
                    self.awaiting_foreground = False
                    self.valid_from = checked
                    self.feedback.last = perf_counter()
                    notify_resume = True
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
                self.verified_through = checked
                hold = self.tuning.player_hold
                if checked-started > self.probe_limit or (hold != 'none' and hold not in controls['held']['player']):
                    self.signal = None
                self.condition.notify_all()
            if notify_resume and self.on_foreground_wait is not None:
                self.on_foreground_wait(False)
            with self.condition:
                self.condition.wait_for(
                    lambda: self.cancel.is_set() or self.requested_through > checked,
                    max(0., started+probe_interval-perf_counter()))

    def _perceive(self, detector, tracker: Tracker | None):
        parameters = inspect.signature(detector.detect).parameters
        accepts_seq = 'frame_seq' in parameters
        accepts_capture = 'frame_captured' in parameters
        while not self.cancel.is_set():
            frame = self.stream.frames.take(.025)
            if frame is None:
                continue
            with self.condition:
                if (self.awaiting_foreground or (self.pause_token is not None and self.pause_token.is_paused)
                        or not self.context or frame.captured < self.valid_from):
                    continue
                revision, tuning = self.revision, self.tuning
            self._diag.note_frame(frame.seq)
            with self._diag.detect:
                kwargs = {'frame_seq': frame.seq} if accepts_seq else {}
                if accepts_capture:
                    kwargs['frame_captured'] = frame.captured
                match, roi = detector.detect(frame.pixels, **kwargs)
            with self.condition:
                if self.cancel.is_set() or revision != self.revision or self.awaiting_foreground or not self.context:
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
                        if tracker is not None:
                            tracker.last = None
                    self.condition.notify_all()
                    continue
                self.context = checked, dict(controls, events=[], truncated=False)
                controls = dict(controls, probe_age_ms=round(age*1000, 2))
                if tracker is None:
                    # Live control uses the verified window stream directly.
                    signal = Signal(frame.seq, frame.arrived, frame.captured, revision,
                                    match, controls, self.origin, frame.seq)
                else:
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

        was_paused = False
        while not self.cancel.is_set():
            now = perf_counter()
            if self.pause_token is not None and self.pause_token.is_paused:
                with self.condition:
                    if not was_paused:
                        was_paused = True
                        self.signal = None
                    suspend = getattr(scheduler, 'suspend', None)
                    if callable(suspend):
                        suspend(now)
                    else:
                        scheduler.release()
                    self.condition.wait_for(lambda: self.cancel.is_set() or not self.pause_token.is_paused, 0.05)
                continue
            if was_paused:
                was_paused = False
                with self.condition:
                    self.valid_from = now
                    self.feedback.last = now
                    self.condition.notify_all()
            if now >= deadline:
                self.token.trigger('duration')
                break
            if now >= next_check:
                try:
                    with self._diag.check:
                        device.check()
                except ForegroundLost:
                    if not self.wait_on_focus_loss:
                        raise
                    notify_enter = False
                    with self.condition:
                        if not self.awaiting_foreground:
                            self.awaiting_foreground = True
                            self.foreground_waits += 1
                            notify_enter = True
                        self.signal = None
                        self.context = None
                        suspend = getattr(scheduler, 'suspend', None)
                        if callable(suspend):
                            suspend(now)
                        self.condition.notify_all()
                    if notify_enter and self.on_foreground_wait is not None:
                        self.on_foreground_wait(True)
                    next_check = now + .05
                    sleep(.02)
                    continue
                next_check = now+.012
            notify_tick_wait = False
            hit_focus_loss = False
            with self.condition:
                if self.cancel.is_set():
                    break
                now = perf_counter()
                if self.awaiting_foreground:
                    suspend = getattr(scheduler, 'suspend', None)
                    if callable(suspend):
                        suspend(now)
                    self.condition.wait(0.05)
                    continue
                if now-(self.feedback.last or self.origin) > 2:
                    raise ComputerUseError(
                        f'No fresh evaluation for two seconds; session stopped.{self._diag.safe_stall_suffix(self, now)}'
                    )
                if self.context and now-self.context[0] > self.probe_limit:
                    self.signal = None
                try:
                    with self._diag.tick:
                        scheduler.tick(self.signal, self.revision, self.tuning, expired)
                except ForegroundLost:
                    if not self.wait_on_focus_loss:
                        raise
                    hit_focus_loss = True
                    notify_tick_wait = not self.awaiting_foreground
                    self.awaiting_foreground = True
                    if notify_tick_wait:
                        self.foreground_waits += 1
                    self.signal = None
                    self.context = None
                    suspend = getattr(scheduler, 'suspend', None)
                    if callable(suspend):
                        suspend(now)
                    self.condition.notify_all()
                if not hit_focus_loss:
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
            if hit_focus_loss:
                if notify_tick_wait and self.on_foreground_wait is not None:
                    self.on_foreground_wait(True)
                continue
            sleep(min(.001, remaining))

    def execute(self, window, monitor, device, stream, detector, tracker: Tracker | None,
                make_scheduler: Callable[[ActionInputs, float], Controller], *,
                workers=(), finish_on_cap=False, on_final_frame: Callable[[Frame], None] | None = None) -> dict | None:
        """Use the caller's guard, HUD and native lease. Always release before waiting for workers."""
        self.stream = stream
        with bind_send_recorder(self._diag.send_recorder), ActionInputs(window, monitor, verified_root=device.verified_root).recording() as inputs:
            self.origin = self.valid_from = inputs.origin
            self.scheduler = make_scheduler(inputs, self.origin)
            raise_if_cancel_requested(self.cancel)
            unregister = register_cancel_callback(self.cancel, self._wake)
            unsub_pause = self.pause_token.on_pause_change(lambda _p: self._wake()) if self.pause_token is not None else None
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
                if callable(unsub_pause):
                    unsub_pause()
                unregister()
                self.token.trigger('closed')
                self._wake()
                until = perf_counter()+2
                for worker in self.workers:
                    worker.join(max(0., until-perf_counter()))
                frame, self.latest_frame = self.latest_frame, None
                if (on_final_frame is not None and frame and self.signal and self.signal.seq == frame.seq
                        and (tracker is None or self.signal.streak >= self.tuning.confirmations) and not self.errors):
                    on_final_frame(frame)
            if finish_on_cap and not self.remaining_workers and not self.errors:
                return inputs.receipt()
        return None

    @property
    def remaining_workers(self):
        return [worker.name for worker in self.workers if worker.is_alive()]
