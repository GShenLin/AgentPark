from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager, nullcontext
from dataclasses import asdict
import threading
import time

from src.runtime_cancellation import CancellationRequested, raise_if_cancel_requested
from .contracts import ComputerUseError, integer
from .frame_diff import render_roi_crop, scale_coordinate
from .observations import collect_observations, observation_options
from .sequence_executor import SequenceInterrupted, execute_sequence, normalize_step_coordinates, validate_sequence_steps


class ComputerUseService:
    """Serialize desktop access and bind every input to a recent owned observation."""

    def __init__(self, backend, *, clock=time.monotonic, observation_ttl=60, capacity=64):
        self.backend = backend
        self.clock = clock
        self.ttl = observation_ttl
        self.capacity = capacity
        self.lock = threading.Lock()
        self.observations = OrderedDict()
        self.generation = 0
        self.shared = getattr(backend, 'desktop_session', None)
        self._listeners = []
        self._watch = None
        self._watch_lock = threading.Lock()
        self._controllers = 0

    @contextmanager
    def controlling(self):
        with self._watch_lock:
            if self._watch is not None:
                raise ComputerUseError('Stop the read-only watch before requesting desktop control.')
            self._controllers += 1
        try:
            yield
        finally:
            with self._watch_lock:
                self._controllers -= 1

    @contextmanager
    def observing(self, owner, watch, cancel):
        """While mouse control belongs to the human, this service cannot send input."""
        with self.access(cancel), self._watch_lock:
            if self._watch is not None or self._controllers:
                raise ComputerUseError('Another desktop control or observation task is active.')
            watch.window = self.backend.resolve(watch.window)
            self._invalidate()
            self._watch = (owner, watch)
        try:
            yield
        finally:
            with self.lock, self._watch_lock:
                self.observations.clear()
                self._watch = None

    def watch_for(self, owner, task_id=None):
        with self._watch_lock:
            if self._watch is not None and self._watch[0] == owner:
                watch = self._watch[1]
                if task_id is None or task_id == watch.task_id:
                    return watch
            return None

    def sample(self, window, cancel):
        # No UIA, activation, popup discovery, visible-region fallback or input credentials.
        with self.access(cancel):
            target = self.backend.resolve(window)
            bounds = self.backend.rectangle(target)
            image = self.backend.capture(target, cancel, 'window')
            current = self.backend.resolve(window)
            if self.backend.rectangle(current) != bounds:
                bounds = None  # Still a valid sample, but not a stable desktop annotation target.
            return image, bounds

    def annotation_target(self, owner, watch, bounds, cancel):
        with self.access(cancel):
            target = self.backend.resolve(watch.window)
            if self._watch != (owner, watch) or not target.get('is_foreground'):
                raise ComputerUseError('Annotations require the watched window in the foreground.')
            if bounds is None or self.backend.rectangle(target) != bounds:
                raise ComputerUseError('Window moved or resized; read a fresh sample.')
            return bounds

    def add_listener(self, listener):
        self._listeners.append(listener)

    def remove_listener(self, listener):
        try:
            self._listeners.remove(listener)
        except ValueError:
            pass

    def _emit(self, event_name: str, payload: dict):
        for listener in list(self._listeners):
            callback = getattr(listener, event_name, None)
            if callback is not None:
                callback(payload)

    @contextmanager
    def access(self, cancel):
        while not self.lock.acquire(timeout=0.05):
            raise_if_cancel_requested(cancel)
        try:
            raise_if_cancel_requested(cancel)
            with self.shared.access(cancel) if self.shared else nullcontext():
                yield
        finally:
            self.lock.release()

    def call(self, method, owner, args, cancel=None):
        with self.access(cancel):
            if self._watch is not None and method not in {
                'list_windows', 'list_apps', 'get_window', 'get_window_state', 'inspect_region',
            }:
                raise ComputerUseError('Read-only observation active. Stop it and obtain fresh authorization before control.')
            if method == 'list_windows':
                return {'windows': self.backend.list_windows()}
            if method == 'list_apps':
                return {'apps': self.backend.list_apps()}
            if method == 'launch_app':
                app = args['app']
                if not isinstance(app, str) or not app:
                    raise ComputerUseError('app must be a nonempty app identifier')
                self._invalidate()
                self.backend.launch(app)
                raise_if_cancel_requested(cancel)
                return {'launched': app, 'next': 'Call list_windows to select the resulting window.'}
            if method == 'get_window':
                candidates = [w for w in self.backend.list_windows() if w['id'] == integer(args['id'], 'id', 1)]
                if args.get('app'):
                    candidates = [w for w in candidates if w['app'] == args['app']]
                if len(candidates) != 1:
                    raise ComputerUseError('Window is unavailable; call list_windows again.')
                return {'window': candidates[0]}
            window = self.backend.resolve(args['window'])
            if method == 'get_window_state':
                return self._observe(owner, window, args, cancel)
            if method == 'activate_window':
                self._invalidate()
                self.backend.activate(window)
                return self._refresh_after_action(owner, window, window, method, {}, cancel)
            if method == 'inspect_region':
                return self._inspect_region(owner, window, args, cancel)

            observation = self._observation(owner, window, args)
            if self.backend.rectangle(window) != observation.rect:
                raise ComputerUseError('Window moved or resized; call get_window_state again.')

            if method == 'act_sequence':
                return self._execute_sequence(owner, window, observation, args, cancel)

            normalized_args = normalize_step_coordinates(method, args, observation)
            # Invalidate before input: a failed/partially cancelled action is never replayable.
            self._invalidate()
            self._emit('on_action_start', {'method': method, 'window': window, 'args': normalized_args})
            try:
                pointer_feedback = self.backend.act(method, window, observation, normalized_args, cancel)
            finally:
                self._emit('on_action_end', {'method': method, 'window': window})
            raise_if_cancel_requested(cancel)
            return self._refresh_after_action(
                owner, window, observation.refresh_window, method, observation.options, cancel,
                pointer_feedback=pointer_feedback,
                pre_thumbnail=observation.thumbnail,
                previous_transient_ids=observation.transient_ids,
            )

    def _inspect_region(self, owner, window, args, cancel):
        observation = self._observation(owner, window, args)
        rect = self.backend.rectangle(window)
        if rect != observation.rect:
            raise ComputerUseError('Window moved or resized; call get_window_state again.')
        if not observation.has_image:
            raise ComputerUseError('inspect_region requires a screenshot observation.')
        coord_space = args.get('coordinate_space', 'image_pixels')
        if coord_space not in ('image_pixels', 'window_pixels'):
            raise ComputerUseError('coordinate_space must be image_pixels or window_pixels')

        win_w = rect[2] - rect[0]
        win_h = rect[3] - rect[1]
        img_w = observation.image_width or win_w
        img_h = observation.image_height or win_h

        raw_x = integer(args.get('x'), 'x', 0, max(0, (win_w if coord_space == 'window_pixels' else img_w) - 1))
        raw_y = integer(args.get('y'), 'y', 0, max(0, (win_h if coord_space == 'window_pixels' else img_h) - 1))
        raw_w = integer(args.get('width'), 'width', 16, 640)
        raw_h = integer(args.get('height'), 'height', 16, 640)
        grid_step = integer(args.get('grid_step', 20), 'grid_step', 10, 100)

        if coord_space == 'image_pixels' and (img_w != win_w or img_h != win_h):
            x = scale_coordinate(raw_x, image_extent=img_w, window_extent=win_w, name='x')
            y = scale_coordinate(raw_y, image_extent=img_h, window_extent=win_h, name='y')
            width = min(640, max(16, round(raw_w * win_w / img_w)))
            height = min(640, max(16, round(raw_h * win_h / img_h)))
        else:
            x, y, width, height = raw_x, raw_y, raw_w, raw_h

        mode = observation.options.get('capture_mode', 'window')
        raw_image = self.backend.capture(window, cancel, mode)
        raise_if_cancel_requested(cancel)
        if raw_image.size != (win_w, win_h):
            raise ComputerUseError(f'Capture size {raw_image.size} does not match window bounds; observe again.')
        b64, meta = render_roi_crop(raw_image, x=x, y=y, width=width, height=height, grid_step=grid_step)
        return {
            'kind': 'computer_use_roi',
            'window': window,
            'observation_id': args.get('observation_id') or args.get('screenshotId'),
            'window_width': win_w,
            'window_height': win_h,
            'roi': {**meta, 'base64_image': b64},
            'observation_consumed': False,
            'next': (
                'Read exact window-pixel coordinates from the 1:1 grid and call click/drag/act_sequence '
                'with coordinate_space="window_pixels" and the same observation_id.'
            ),
        }

    def _execute_sequence(self, owner, window, observation, args, cancel):
        completed = 0

        def record(count):
            nonlocal completed
            completed = count

        try:
            return self._dispatch_sequence(owner, window, observation, args, cancel, record)
        except CancellationRequested as exc:
            raise SequenceInterrupted(completed) from exc

    def _dispatch_sequence(self, owner, window, observation, args, cancel, record):
        steps = validate_sequence_steps(args.get('steps'), observation)
        stop_on_window_change = args.get('stop_on_window_change', True)
        if not isinstance(stop_on_window_change, bool):
            raise ComputerUseError('stop_on_window_change must be a boolean')
        refresh_options = dict(observation.options)
        for override_key in ('image_profile', 'settle_mode', 'settle_ms', 'include_related'):
            if override_key in args and args[override_key] is not None:
                refresh_options[override_key] = args[override_key]
        # Validate any overridden observation options before dispatching input.
        observation_options(refresh_options)

        self._invalidate()
        self._emit('on_action_start', {'method': 'act_sequence', 'window': window, 'total_steps': len(steps)})
        try:
            seq = execute_sequence(
                self.backend, window, observation, steps, cancel,
                stop_on_window_change=stop_on_window_change,
                on_step_complete=record,
                on_step_start=lambda idx, total, step: self._emit(
                    'on_sequence_step', {'step_index': idx, 'total_steps': total, 'step': step, 'window': window}
                ),
            )
        finally:
            self._emit('on_action_end', {'method': 'act_sequence', 'window': window})

        raise_if_cancel_requested(cancel)
        extra = {
            'completed_steps': seq.completed_steps,
            'total_steps': seq.total_steps,
            'stopped_at_step': seq.stopped_at_step,
            'stop_reason': seq.stop_reason,
        }
        return self._refresh_after_action(
            owner, window, observation.refresh_window, 'act_sequence', refresh_options, cancel,
            pointer_feedback=seq.pointer_feedback,
            pre_thumbnail=observation.thumbnail,
            previous_transient_ids=observation.transient_ids,
            extra_receipt=extra,
        )

    def _refresh_after_action(
        self,
        owner,
        target,
        refresh_window,
        method,
        options,
        cancel,
        pointer_feedback=None,
        pre_thumbnail=None,
        previous_transient_ids=(),
        extra_receipt=None,
    ):
        receipt = {
            'input_window': target,
            'action': method,
            'input_dispatched': True,
            'result_verified': False,
            'previous_observation_consumed': True,
        }
        if extra_receipt:
            receipt.update(extra_receipt)
        if pointer_feedback is not None:
            receipt['dispatched_pointer_points'] = [asdict(point) for point in pointer_feedback.points]
        try:
            window = self.backend.resolve(refresh_window)
            state = self._observe(
                owner, window, options, cancel, pointer_feedback,
                pre_thumbnail=pre_thumbnail,
                previous_transient_ids=previous_transient_ids,
            )
        except CancellationRequested:
            raise
        except Exception as exc:
            return {
                **receipt,
                'status': 'error',
                'phase': 'post_action_observation',
                'error': f'{type(exc).__name__}: {exc}',
                'observation_available': False,
                'next': 'Input was already sent. Do not repeat it blindly. Reacquire the remaining window and observe to determine the outcome.',
            }
        return {**state, **receipt, 'observation_available': True}

    def _observe(
        self,
        owner,
        window,
        args,
        cancel,
        pointer_feedback=None,
        *,
        pre_thumbnail=None,
        previous_transient_ids=(),
    ):
        for token, item in list(self.observations.items()):
            if item.owner == owner:
                del self.observations[token]
        options = observation_options(args)
        result, observations = collect_observations(
            self.backend, owner, window, options, cancel,
            clock=self.clock,
            generation=self._generation(),
            ttl=self.ttl,
            pointer_feedback=pointer_feedback,
            pre_thumbnail=pre_thumbnail,
            previous_transient_ids=previous_transient_ids,
        )
        now = self.clock()
        for token, item in list(self.observations.items()):
            if item.owner == owner or now - item.created > self.ttl:
                del self.observations[token]
        self.observations.update(observations)
        while len(self.observations) > self.capacity:
            self.observations.popitem(last=False)
        return result

    def _observation(self, owner, window, args):
        token = args.get('observation_id') or args.get('screenshotId')
        observation = self.observations.get(token)
        if (observation is None or observation.owner != owner or
                observation.generation != self._generation() or self.clock() - observation.created > self.ttl):
            raise ComputerUseError('Observation is missing, expired, or already consumed; call get_window_state.')
        for field in ('id', 'app', 'pid', 'process_started'):
            if observation.window[field] != window[field]:
                raise ComputerUseError('Observation belongs to another window or process.')
        if args.get('screenshotId') and args['screenshotId'] != token:
            raise ComputerUseError('screenshotId must match observation_id.')
        if args.get('element_index') is None and any(args.get(k) is not None for k in ('x', 'y', 'from_x', 'to_x')):
            if not observation.has_image:
                raise ComputerUseError('Coordinate input requires a screenshot observation.')
        return observation

    def _invalidate(self):
        self.generation += 1
        if self.shared:
            self.shared.bump()
        self.observations.clear()

    def _generation(self):
        return self.shared.epoch() if self.shared else self.generation
