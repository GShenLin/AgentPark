"""The tool thread owns every input edge. Workers can publish evidence, never input."""
from __future__ import annotations

from time import perf_counter

from src.runtime_cancellation import CancellationRequested, raise_if_cancel_requested
from src.tool_contracts import report_tool_progress
from ..contracts import ComputerUseError
from ..human_guard import HumanInputGuard
from ..overlay_hud import DesktopOverlayHud
from .capture import WgcStream
from .engine import ReflexEngine
from .policy import Policy, Tracker, Tuning
from .scheduler import Scheduler
from .supervisor import supervise


class RealtimeSession(ReflexEngine):
    def __init__(self, task_id, policy: Policy, seconds, stop_if, upstream, *,
                 remember_cue=False, cue_id='', finish_on_cap=False):
        super().__init__(seconds, policy.tuning, upstream)
        self.task_id = task_id
        self.policy = policy
        self.stop_if = stop_if
        self.pause_reason = 'initial' if self.tuning.paused else None
        self.calls = 0
        self.reviews = []
        self.hwnd = None
        self.remember_cue = remember_cue
        self.cue_id = cue_id
        self.finish_on_cap = finish_on_cap
        self.detector = None

    def update(self, expected_revision, changes):
        with self.condition:
            if not self.active or self.cancel.is_set() or expected_revision != self.revision:
                raise ComputerUseError('Session inactive or policy revision changed. Read current state.')
            if not isinstance(changes, dict) or not changes:
                raise ComputerUseError('Expected a non-empty tuning patch.')
            tuning = Tuning.model_validate({**self.tuning.model_dump(), **changes})
            self.detector.check_threshold(tuning.threshold)
            if self.policy.approach and tuning.player_hold in self.policy.approach.keys:
                raise ComputerUseError('Player and approach must use different keys.')
            if self.policy.control == tuning.player_hold:
                raise ComputerUseError('Player hold and action must use different controls.')
            self.tuning = tuning
            self.pause_reason = 'operator' if tuning.paused else None
            self.signal = None
            self.valid_from = perf_counter()
            self.revision += 1
            self.condition.notify_all()
            return dict(revision=self.revision, tuning=tuning.model_dump())

    def pause(self, reason):
        with self.condition:
            result = self.update(self.revision, {'paused': True})
            self.pause_reason = reason
            return result

    def status(self):
        with self.condition:
            data = dict(task_id=self.task_id, window_id=self.hwnd, revision=self.revision,
                        cue_id=self.cue_id or None, finish_on_cap=self.finish_on_cap,
                        tuning=self.tuning.model_dump(), pause_reason=self.pause_reason,
                        control=self.policy.control, search=self.policy.search.model_dump(),
                        max_actions=self.policy.max_actions, review_calls=self.calls, probe_skips=self.probe_skips,
                        expired_evaluations=self.expired_evaluations, engine_diagnostics=self.diagnostics(),
                        reviews=self.reviews[-2:], result_verified=False,
                        **(self.scheduler.stats() if self.scheduler else {}))
        if self.stream:
            data.update(self.stream.stats())
        return dict(**data, **self.feedback.stats())

    def read(self, limit):
        data = self.status()
        if limit:
            data.update(kind='computer_use_state', screenshots=[
                sample.screenshot(i, self.hwnd) for i, sample in enumerate(self.feedback.samples(limit))])
        return data

    def _progress(self):
        # Report under the tool's context, outside the dispatch thread and its lock.
        due = 0.
        while not self.cancel.is_set():
            with self.condition:
                if not self.feedback.total or perf_counter() < due:
                    self.condition.wait(.1)
                    continue
            report_tool_progress(self.status(), request_report=not due)
            due = perf_counter()+.5

    def _execute(self, service, window, observation, monitor):
        from .vision import Detector
        cue = service.cues.require(self.cue_id, observation, self.policy) if self.cue_id else None
        self.detector = detector = Detector(observation, self.policy, cue=cue)
        self.hwnd = window['id']
        device = service.backend.reflex_device(window, observation)
        if self.remember_cue:
            self.cue_id = service.cues.remember(observation, self.policy, detector, self.cancel)
        workers = [('realtime-progress', self._progress)]
        if self.stop_if:
            workers.append(('realtime-review', lambda: supervise(self)))
        self.execute(window, monitor, device, WgcStream(window, observation), detector, Tracker(self.policy),
                     lambda inputs, origin: Scheduler(self.policy, device, inputs, origin), workers=workers,
                     finish_on_cap=self.finish_on_cap)

    def run(self, service, owner, args):
        hud = DesktopOverlayHud()
        try:
            with service.realtime(owner, self, args) as (window, observation):
                with HumanInputGuard().session(self.cancel, token=self.token) as (_, cancel, monitor):
                    raise_if_cancel_requested(cancel)
                    if not hud.start(self.token, label=f'实时协作 · {self.policy.control} · {window["title"][:22]}', required=True):
                        raise ComputerUseError('Cannot display realtime Stop HUD.')
                    raise_if_cancel_requested(cancel)
                    self._execute(service, window, observation, monitor)
        except CancellationRequested as exc:
            if not self.cancel.is_set():
                self.errors.append(f'Unexpected cancellation: {exc}')
        except Exception as exc:
            self.errors.append(f'{type(exc).__name__}: {exc}')
        finally:
            self.token.trigger('closed')
            hud.close()
        remaining = self.remaining_workers
        reason = self.token.reason
        if reason in {'double_escape', 'hud_stop_button', 'voice_stop'}:
            status = 'interrupted_by_user'
        elif remaining:
            status = 'cancellation_failed'
        elif self.errors or reason not in {'duration', 'closed', 'skill_deactivated', 'approach_ended', 'plan_complete'}:
            status = 'error'
        elif reason == 'duration' and not self.feedback.total:
            status = 'error'
            self.errors.append('Expired without a verified visual decision.')
        elif reason in {'duration', 'plan_complete'} and not (self.policy.approach and self.scheduler.approach_aborted):
            status = 'success'
        else:
            status = 'stopped'
        detail = '; '.join(self.errors) or self.token.detail
        return dict(status=status, interrupt_reason=reason, remaining_workers=remaining,
                    cleanup_status='incomplete' if remaining or (self.scheduler and self.scheduler.held) else 'complete',
                    **({'error': detail} if status in {'error','cancellation_failed'} or self.errors else {}),
                    **self.status())
