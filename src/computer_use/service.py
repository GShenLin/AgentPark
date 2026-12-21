from __future__ import annotations

from contextlib import contextmanager, nullcontext
import threading
import time

from src.runtime_cancellation import CancellationRequested, raise_if_cancel_requested
from .action_sampling import ActionSampling
from .timed_input import TIMED_ACTIONS, compile_timeline
from .contracts import ComputerUseError, ForegroundLost, integer
from .action_inputs import ActionInputs
from .observation_store import ObservationStore
from .realtime.cues import CueBank
from .observations import observation_options, inspect_region
from .sequence_executor import (
    SequenceInterrupted,
    StreamingStepSession,
    execute_sequence,
    normalize_step_coordinates,
    validate_sequence_steps,
)


class ComputerUseService:
    """Serialize desktop access and bind every input to a recent owned observation."""

    def __init__(self, backend, *, clock=time.perf_counter, observation_ttl=60, capacity=64):
        self.backend = backend
        self.clock = clock
        self.lock = threading.Lock()
        self.shared = getattr(backend, 'desktop_session', None)
        self._store = ObservationStore(backend, self.shared, lambda: self.clock(), observation_ttl, capacity)
        self.cues = CueBank(lambda: self.clock())
        self._listeners = []
        self._watch = None
        self._watch_lock = threading.Lock()
        self._controllers = 0
        self._reflex = None

    @property
    def observations(self):
        return self._store.entries

    @contextmanager
    def controlling(self):
        with self._watch_lock:
            if self._reflex is not None:
                raise ComputerUseError('Realtime session owns desktop control.')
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
            if self._watch is not None or self._controllers or self._reflex is not None:
                raise ComputerUseError('Another desktop control or observation task is active.')
            watch.window = self.backend.resolve(watch.window)
            self._store.invalidate()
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

    def realtime_for(self, owner, task_id=None):
        with self._watch_lock:
            if self._reflex and self._reflex[0] == owner:
                session = self._reflex[1]
                if task_id is None or task_id == session.task_id:
                    return session
            return None

    @contextmanager
    def realtime(self, owner, session, args):
        # Hold both the service lock and the native cross-process lease until all releases.
        with self._watch_lock:
            if self._watch or self._controllers or self._reflex:
                raise ComputerUseError('Another desktop session is active.')
            self._reflex = owner, session
        try:
            with self.access(session.cancel):
                yield self._consume_reference(owner, args)
        finally:
            with self._watch_lock:
                self._reflex = None

    def _consume_reference(self, owner, args):
        window, obs = self._require_reference(owner, args)
        self._store.invalidate()
        return window, obs

    def _require_reference(self, owner, args):
        window = self.backend.resolve(args['window'])
        obs = self._store.require(owner, window, args)
        if obs.reference_error:
            raise ComputerUseError(obs.reference_error)
        if not window.get('is_foreground'):
            raise ForegroundLost('Target window is no longer in the foreground; activate it and observe again.')
        if self.backend.rectangle(window) != obs.rect:
            raise ComputerUseError('Window moved or resized; call get_window_state again.')
        if not obs.reference_image:
            raise ComputerUseError('Require a fresh foreground window screenshot without overlays.')
        return window, obs

    def actor_reference(self, owner, args, cancel):
        """Check the selected scope for a visual decision without consuming input authority."""
        with self.access(cancel):
            if args.get('window') is None:
                args = dict(args, window=self._store.bound_window(owner, args))
            return self._require_reference(owner, args)

    def run_actor_plan(self, owner, state, plan, cancel, monitor):
        """One short plan inside the fast actor's guard, HUD and control session."""
        with self.access(cancel):
            with self._watch_lock:
                if self._watch or self._reflex or self._controllers != 1 or monitor is None:
                    raise ComputerUseError('A single guarded desktop controller is required.')
            window, obs = self._consume_reference(owner, state)
            self._emit('on_action_start', {'method': 'reflex', 'window': window})
            try:
                try:
                    receipt = plan.execute(self.backend, window, obs, monitor, cancel)
                finally:
                    self._emit('on_action_end', {'method': 'reflex', 'window': window})
                raise_if_cancel_requested(cancel)
                options = dict(obs.options, settle_mode='none', settle_ms=0,
                               include_related=False if plan.view else 'new_only')
                return self._store.refresh(owner, window, obs.refresh_window, 'reflex', options, cancel,
                                           previous_transient_ids=obs.transient_ids, extra_receipt=receipt)
            except CancellationRequested as exc:
                raise SequenceInterrupted(plan.completed) from exc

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

    def call(self, method, owner, args, cancel=None, *, monitor=None):
        with self._watch_lock:
            if self._reflex is not None:
                raise ComputerUseError('Realtime control active. Use read_realtime_session or stop it first.')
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
                self._store.invalidate()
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
            if method == 'get_window_state' and args.get('window') is None:
                desktop_fn = getattr(self.backend, 'desktop_target', None)
                if not callable(desktop_fn):
                    raise ComputerUseError('window is required on this backend.')
                window = self.backend.resolve(desktop_fn())
            elif method in ('act_sequence', 'inspect_region', 'click', 'drag', 'scroll', 'press_key', 'type_text') and args.get('window') is None:
                # Resolve the exact observed target (window or desktop screen) again.
                window = self.backend.resolve(self._store.bound_window(owner, args))
            else:
                window = self.backend.resolve(args['window'])
            if method == 'get_window_state':
                return self._store.observe(owner, window, args, cancel)
            if method == 'activate_window':
                self._store.invalidate()
                self.backend.activate(window)
                refresh_window = window
                refresh_args = {}
                if args.get('refresh_desktop'):
                    desktop_fn = getattr(self.backend, 'desktop_target', None)
                    if callable(desktop_fn):
                        try:
                            target = desktop_fn(window)
                        except TypeError:
                            target = desktop_fn()
                        refresh_window = self.backend.resolve(target)
                        refresh_args = {
                            k: v for k, v in args.items()
                            if k not in ('window', 'refresh_desktop')
                        }
                return self._store.refresh(owner, refresh_window, refresh_window, method, refresh_args, cancel)
            if method == 'inspect_region':
                return inspect_region(self.backend, window, self._store.require(owner, window, args), args, cancel)

            observation = self._store.require(owner, window, args)
            if self.backend.rectangle(window) != observation.rect:
                raise ComputerUseError('Window moved or resized; call get_window_state again.')

            inputs = ActionInputs(window, monitor, verified_root=observation.root_id)
            if method == 'act_sequence':
                return self._execute_sequence(owner, window, observation, args, cancel, inputs)

            normalized_args = normalize_step_coordinates(method, args, observation)
            # Invalidate before input: a failed/partially cancelled action is never replayable.
            self._store.invalidate()
            self._emit('on_action_start', {'method': method, 'window': window, 'args': normalized_args})
            try:
                with inputs.recording():
                    pointer_feedback = self.backend.act(method, window, observation, normalized_args, cancel)
                    inputs.completed(method, 0)
                    receipt = inputs.receipt()
            finally:
                self._emit('on_action_end', {'method': method, 'window': window})
            raise_if_cancel_requested(cancel)
            return self._store.refresh(
                owner, window, observation.refresh_window, method, observation.options, cancel,
                pointer_feedback=pointer_feedback, extra_receipt=receipt,
                pre_thumbnail=observation.thumbnail,
                previous_transient_ids=observation.transient_ids,
            )

    def _execute_sequence(self, owner, window, observation, args, cancel, inputs):
        completed = 0

        def record(count):
            nonlocal completed
            completed = count

        try:
            return self._dispatch_sequence(owner, window, observation, args, cancel, record, inputs)
        except CancellationRequested as exc:
            raise SequenceInterrupted(completed) from exc

    def _dispatch_sequence(self, owner, window, observation, args, cancel, record, inputs):
        started = time.perf_counter()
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

        if any(step['action'] in TIMED_ACTIONS for step in steps):
            include_history = args.get('include_history', True)
            if not isinstance(include_history, bool):
                raise ComputerUseError('include_history must be a boolean')
            if not stop_on_window_change:
                raise ComputerUseError('Cannot disable window guards for timed input.')
            edges = compile_timeline(steps, image_size=(observation.image_width, observation.image_height))
            # Continuous motion need not settle. Suppress only the implicit UI
            # reaction poll for this refresh, preserving the next UI action's options.
            poll = (refresh_options['settle_mode'] != 'smart' or args.get('settle_mode') is not None
                    or args.get('settle_ms') is not None)
            sampling = ActionSampling(self.backend, window, observation, cancel, inputs)
            self._store.invalidate()
            self._emit('on_action_start', {'method': 'act_sequence', 'window': window, 'total_steps': len(steps)})
            try:
                # Focus verification can take longer than an edge deadline. Start the clock after preflight.
                device = self.backend.timed_device(window, observation, {e.key for e in edges if e.key})
                with inputs.recording():
                    sampling.run(edges, device, cancel, include_history=include_history)
                    played = time.perf_counter()
                    record(len(steps))
                    receipt = inputs.receipt()
            finally:
                self._emit('on_action_end', {'method': 'act_sequence', 'window': window})
            result = sampling.attach(self._store.refresh(
                owner, window, observation.refresh_window, 'act_sequence', refresh_options, cancel,
                pre_thumbnail=observation.thumbnail if poll else None, previous_transient_ids=observation.transient_ids,
                extra_receipt=dict(**receipt, completed_steps=len(steps), total_steps=len(steps), stopped_at_step=None, stop_reason=None),
            ))
            result['timing_ms'] = dict(preflight=round(1000 * (inputs.origin - started)),
                                       playback=round(1000 * (played - inputs.origin)),
                                       feedback=round(1000 * (time.perf_counter() - played)))
            return result

        self._store.invalidate()
        self._emit('on_action_start', {'method': 'act_sequence', 'window': window, 'total_steps': len(steps)})
        dispatch_started = time.perf_counter()
        try:
            def completed(count):
                record(count)
                inputs.completed(steps[count-1]['action'], count-1)

            with inputs.recording():
                seq = execute_sequence(
                    self.backend, window, observation, steps, cancel,
                    stop_on_window_change=stop_on_window_change,
                    on_step_complete=completed,
                    on_step_start=lambda idx, total, step: self._emit(
                        'on_sequence_step', {'step_index': idx, 'total_steps': total, 'step': step, 'window': window}
                    ),
                )
                receipt = inputs.receipt()
        finally:
            self._emit('on_action_end', {'method': 'act_sequence', 'window': window})

        dispatched = time.perf_counter()
        raise_if_cancel_requested(cancel)
        extra = {
            **receipt,
            'completed_steps': seq.completed_steps,
            'total_steps': seq.total_steps,
            'stopped_at_step': seq.stopped_at_step,
            'stop_reason': seq.stop_reason,
        }
        result = self._store.refresh(
            owner, window, observation.refresh_window, 'act_sequence', refresh_options, cancel,
            pointer_feedback=seq.pointer_feedback,
            pre_thumbnail=observation.thumbnail,
            previous_transient_ids=observation.transient_ids,
            extra_receipt=extra,
        )
        result['timing_ms'] = {
            'dispatch': round((dispatched - dispatch_started) * 1000),
            'feedback': round((time.perf_counter() - dispatched) * 1000),
        }
        return result

    def create_streaming_sequence(self, owner, args, cancel, monitor, *, step_guard=None):
        """Prepare a lazily-invalidated streaming UI sequence session for one observation."""
        with self.access(cancel):
            window = self.backend.resolve(args['window'])
            observation = self._store.require(owner, window, args)
            if self.backend.rectangle(window) != observation.rect:
                raise ComputerUseError('Window moved or resized; call get_window_state again.')
            inputs = ActionInputs(window, monitor, verified_root=observation.root_id)
            return StreamingStepSession(
                service=self, owner=owner, window=window, observation=observation,
                inputs=inputs, cancel=cancel, step_guard=step_guard,
            )
