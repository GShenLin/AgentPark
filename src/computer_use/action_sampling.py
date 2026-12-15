"""Shared desktop playback with read-only evidence collected alongside input."""
from __future__ import annotations

import threading
import time

from src.runtime_cancellation import CancellationRequested, combine_cancel_sources, raise_if_cancel_requested
from .contracts import ComputerUseError
from .observations import MAX_SCREENSHOTS
from .timeline import Timeline, encode_frame, select_samples
from .timed_input import play
from .action_inputs import ActionInputs


class ActionSampling:
    """The calling thread owns the desktop lease; the worker only samples and checks focus."""

    def __init__(self, backend, window, observation, cancel, inputs: ActionInputs):
        self.backend = backend
        self.window = window
        self.observation = observation
        self.stop = threading.Event()
        self.sample_ready = threading.Event()
        self.cancel = combine_cancel_sources(cancel, self.stop)
        self.timeline = Timeline(6, 8 * 1024**2)
        self.inputs = inputs
        self.failure = None
        self.skip_reason = None

    def _sample(self):
        try:
            previous = None
            self.inputs.changed.wait()
            while not self.stop.is_set():
                raise_if_cancel_requested(self.cancel)
                target = self.backend.resolve(self.window)
                if self.backend.rectangle(target) != self.observation.rect:
                    raise ComputerUseError('Target moved during action sampling.')
                start, controls = self.inputs.snapshot()
                raise_if_cancel_requested(self.cancel)
                image = self.backend.capture(target, self.cancel, 'window')
                captured = time.perf_counter()
                current = self.backend.resolve(target)
                if self.backend.rectangle(current) != self.observation.rect:
                    raise ComputerUseError('Target moved during action sampling.')
                frame, previous = encode_frame(image, self.timeline.total + 1, self.inputs.origin, start,
                                               captured, previous, self.observation.rect, controls)
                self.timeline.append(frame)
                self.sample_ready.set()
                self.stop.wait(max(0, start + 1/15 - time.perf_counter()))
                self.inputs.changed.wait(max(0, start + .15 - time.perf_counter()))
        except CancellationRequested as exc:
            if not self.stop.is_set():
                self.failure = exc
                self.stop.set()
        except Exception as exc:
            self.failure = exc
            self.stop.set()

    def run(self, edges, device, cancel, *, include_history=True):
        instant = edges[0].at_ms == edges[-1].at_ms
        if instant or not include_history:
            # play still checks the device and cancellation every <=10 ms.
            # The caller collects the input journal and fresh end observation.
            self.skip_reason = 'instantaneous' if instant else 'final_only'
            play(edges, device, cancel, self.inputs.origin, self.inputs.dispatched)
            return
        worker = threading.Thread(target=self._sample, daemon=True, name='action-samples')
        worker.start()
        try:
            play(edges, device, self.cancel, self.inputs.origin, self.inputs.dispatched)
            # Do not idle after a long sequence: the service takes a fresh final frame.
            # Short taps still need at least one in-flight sample before teardown.
            self.sample_ready.wait(.5)
        except CancellationRequested:
            raise_if_cancel_requested(cancel)
            if self.failure is None:
                raise
        finally:
            self.stop.set()
            self.inputs.changed.set()
            worker.join(timeout=1)
            if worker.is_alive():
                raise ComputerUseError('Input ended but sample worker cleanup is incomplete. Do not replay.')
        raise_if_cancel_requested(cancel)
        if self.failure is not None:
            raise ComputerUseError(f'Action may be partial; sampling failed: {self.failure}. Do not replay.') from self.failure
        if not self.timeline.total:
            raise ComputerUseError('Input dispatched without a completed sample. Observe again; do not replay.')

    def attach(self, result):
        result['action_sampling'] = self.timeline.stats()
        if self.skip_reason:
            result['action_sampling']['reason'] = self.skip_reason
            return result
        if not result.get('observation_available'):
            return result
        shots = result['screenshots']
        slots = MAX_SCREENSHOTS - len(shots)
        if slots > 0:
            for frame in select_samples(list(self.timeline.frames), slots, True):
                shots.append(dict(image_order=len(shots), id=f'action-history-{frame.seq}', historical=True,
                                  window={'id': self.window['id']}, **frame.metadata(),
                                  mime_type='image/jpeg', base64_image=frame.encoded()))
        return result
