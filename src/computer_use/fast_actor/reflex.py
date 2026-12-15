"""Run one bounded, visually guarded actor plan under the existing desktop lease."""
from __future__ import annotations

import base64
import json
from time import perf_counter

from src.runtime_cancellation import raise_if_cancel_requested
from ..contracts import ComputerUseError
from ..realtime.capture import MAX_FRAME_AGE, WgcStream
from ..realtime.engine import ReflexEngine
from ..realtime.navigation import NavigationScheduler, Proposal
from ..realtime.policy import Tracker, Tuning
from ..realtime.scheduler import Scheduler
from ..step_schema import check_actor_steps
from ..timed_input import compile_timeline
from .contracts import FastActorDecision
from .turn_control import elapsed_ms


def _motion_image(frame, size):
    import cv2
    pixels = frame.pixels
    if pixels.shape[1::-1] != size:
        pixels = cv2.resize(pixels, size, interpolation=cv2.INTER_AREA)
    ok, data = cv2.imencode('.jpg', pixels, [cv2.IMWRITE_JPEG_QUALITY, 85])
    if not ok:
        raise ComputerUseError('Failed to encode the current navigation frame.')
    return f'Live navigation frame {frame.seq}', 'image/jpeg', base64.b64encode(data).decode('ascii')


class ActorPlan:
    """The visual worker can only propose a suffix. All dispatch stays on the caller."""

    def __init__(self, decision: FastActorDecision, size, client, prompt, remaining_calls, *, view=None):
        self.view = view
        self.policy, self.navigation = decision.reflex, decision.continuation
        self.steps, self.size = decision.steps, size
        self.client, self.prompt = client, prompt
        self.motion_calls = 0
        self.metrics = None
        self.completed = 0
        if self.policy:
            self.policy.validate_image(*size)
        elif self.navigation:
            if remaining_calls < 1:
                raise ComputerUseError('No model call left for a continuation.')
            self.navigation.anchor.check(*size)
            self.edges = self.navigation.segment(self.steps)
        elif view:
            self.edges = compile_timeline(self.steps, image_size=size)
        else:
            raise ComputerUseError('Expected a reflex policy or a navigation continuation.')

    def _review(self, engine: ReflexEngine):
        scheduler: NavigationScheduler = engine.scheduler
        nav = self.navigation
        with engine.condition:
            while not engine.cancel.is_set():
                frame, signal = engine.latest_frame, engine.signal
                if scheduler.started is not None:
                    if perf_counter() >= scheduler.boundary:
                        return
                    if (frame and signal and signal.since == scheduler.onset
                            and signal.seq == frame.seq and scheduler.first_down is not None
                            and frame.captured > scheduler.first_down + nav.review_at_ms/1000
                            and perf_counter()-frame.captured <= MAX_FRAME_AGE and scheduler.held):
                        break
                engine.condition.wait(.025)
            else:
                return
        # A Frame owns its pixels. Encoding, requests and parsing hold no engine lock.
        image = self.view.live_image(frame) if self.view else _motion_image(frame, self.size)
        prompt = (self.prompt + '\nCurrent movement: ' + json.dumps(self.steps)
                  + f'\nElapsed at frame: {round((frame.captured-scheduler.started)*1000)} ms.'
                  + f' Boundary: {scheduler.boundary_ms} ms.'
                  + f' Remaining after boundary: {nav.max_ms-scheduler.boundary_ms} ms.'
                  + f' Allowed controls: {nav.controls}.')
        started = perf_counter()
        if engine.cancel.is_set() or started >= scheduler.boundary:
            return
        self.motion_calls += 1
        choice = self.client.plan_motion(prompt_text=prompt, images=[image], controls=list(nav.controls),
                                         cancel=engine.cancel)
        if engine.cancel.is_set():
            return
        edges = ()
        if choice.kind == 'append':
            check_actor_steps(choice.steps, self.size)
            edges = tuple(nav.segment(choice.steps, offset=scheduler.boundary_ms, first_step=len(self.steps)))
        proposal = Proposal(choice.kind, edges, frame.seq, choice.summary, elapsed_ms(started))
        with engine.condition:
            if not engine.cancel.is_set():
                scheduler.offer(proposal)
                engine.condition.notify_all()

    def execute(self, backend, window, observation, monitor, cancel):
        from ..realtime.vision import AnchorDetector, Detector

        if self.policy:
            cue = None
            if self.view and self.view.scope.cue_id:
                cue = self.view.cues.require(self.view.scope.cue_id, observation, self.policy)
            detector = Detector(observation, self.policy, cue=cue)
            tracker = Tracker(self.policy)
            # Without a separate cue deadline the enclosing actor task owns cancellation.
            seconds = self.policy.timeout_ms / 1000 if self.policy.timeout_ms is not None else float('inf')
            engine = ReflexEngine(seconds, self.policy.tuning, cancel)
            workers = ()
        else:
            bounds = self.navigation or self.view.scope
            detector = AnchorDetector(observation, bounds.anchor)
            tracker = Tracker(bounds.anchor)
            duration_ms = self.navigation.max_ms if self.navigation else self.edges[-1].at_ms
            engine = ReflexEngine(2 + duration_ms / 1000, Tuning(threshold=bounds.threshold), cancel)
            workers = (('navigation-review', lambda: self._review(engine)),) if self.navigation else ()
        device = backend.reflex_device(window, observation)
        if self.view and 'move_relative' in self.view.scope.controls:
            device.limit_pointer(self.view.scope.area)

        def controller(inputs, origin):
            if self.policy:
                return Scheduler(self.policy, device, inputs, origin)
            return NavigationScheduler(self.edges, device, inputs, origin, review=bool(self.navigation))

        try:
            receipt = engine.execute(window, monitor, device, WgcStream(window, observation),
                                     detector, tracker, controller, workers=workers, finish_on_cap=True)
        finally:
            if engine.scheduler:
                stats = engine.scheduler.stats()
                if self.policy:
                    self.completed = stats['actions'] + int(bool(stats['movement_inputs']))
                    total = self.policy.max_actions + int(bool(stats['movement_inputs']))
                else:
                    self.completed, total = stats['completed_steps'], stats['total_steps']
                frames = engine.feedback.stats()
                self.metrics = dict(stats, reason=engine.token.reason, motion_calls=self.motion_calls,
                                    evaluated=frames['evaluated'], evaluated_fps=frames['evaluated_fps'],
                                    probe_skips=engine.probe_skips, **engine.stream.stats())
        if engine.remaining_workers or engine.errors or engine.scheduler.held:
            detail = engine.errors + engine.remaining_workers
            raise ComputerUseError(f'Reflex stopped. Inspect before replanning. {detail}')
        raise_if_cancel_requested(cancel)
        reason = engine.token.reason
        if receipt is None or reason in ('closed', 'capture_error', 'worker_failed') or not engine.feedback.total:
            raise ComputerUseError(f'Unverified reflex outcome ({reason}): {engine.token.detail}')
        dispatched = any(e['source'] == 'agent' for e in receipt['input_events'])
        return dict(receipt, input_dispatched=dispatched, completed_steps=self.completed, total_steps=total,
                    stop_reason=None if reason == 'plan_complete' else reason, reflex=self.metrics)
