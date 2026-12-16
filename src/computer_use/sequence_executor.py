"""Validated multi-step atomic action sequences with per-step safety guards."""
from __future__ import annotations

from dataclasses import dataclass
import time

from src.runtime_cancellation import CancellationRequested, raise_if_cancel_requested, sleep_with_cancel
from .contracts import ComputerUseError, Observation, PointerFeedback, PointerPoint, integer
from .frame_diff import scale_coordinate
from .timed_input import TIMED_ACTIONS

SUPPORTED_STEP_ACTIONS = frozenset({
    'click', 'move', 'drag', 'scroll', 'type_text', 'press_key', 'wait',
    'set_value', 'perform_secondary_action',
})
_UIA_BACKGROUND_ACTIONS = frozenset({'set_value', 'perform_secondary_action'})
_SECONDARY_UIA_VERBS = frozenset({'invoke', 'expand', 'collapse', 'select', 'toggle'})


@dataclass(frozen=True)
class SequenceExecutionResult:
    completed_steps: int
    total_steps: int
    stopped_at_step: int | None
    stop_reason: str | None
    pointer_feedback: PointerFeedback | None


class SequenceInterrupted(CancellationRequested):
    """Completed steps are known; a step interrupted during dispatch may be partial."""

    def __init__(self, completed_steps):
        super().__init__('Sequence cancelled; inspect the window before replanning.')
        self.completed_steps = completed_steps


def normalize_step_coordinates(action: str, step: dict, observation: Observation) -> dict:
    """Translate image-space coordinates to native window-pixel coordinates."""
    coord_space = step.get('coordinate_space', 'image_pixels')
    if coord_space not in ('image_pixels', 'window_pixels'):
        raise ComputerUseError('coordinate_space must be image_pixels or window_pixels')
    if step.get('element_index') is not None:
        return step
    window_w = observation.rect[2] - observation.rect[0]
    window_h = observation.rect[3] - observation.rect[1]
    image_w = observation.image_width or window_w
    image_h = observation.image_height or window_h
    if coord_space == 'window_pixels' or (image_w == window_w and image_h == window_h):
        return step

    mapped = dict(step)
    if action in ('click', 'move', 'scroll'):
        if mapped.get('x') is not None:
            mapped['x'] = scale_coordinate(mapped['x'], image_extent=image_w, window_extent=window_w, name='x')
        if mapped.get('y') is not None:
            mapped['y'] = scale_coordinate(mapped['y'], image_extent=image_h, window_extent=window_h, name='y')
    elif action == 'drag':
        for xk, yk in (('from_x', 'from_y'), ('to_x', 'to_y')):
            if mapped.get(xk) is not None:
                mapped[xk] = scale_coordinate(mapped[xk], image_extent=image_w, window_extent=window_w, name=xk)
            if mapped.get(yk) is not None:
                mapped[yk] = scale_coordinate(mapped[yk], image_extent=image_h, window_extent=window_h, name=yk)
    return mapped


def validate_sequence_steps(steps, observation: Observation) -> list[dict]:
    """Strictly validate every step before dispatching any input."""
    if not isinstance(steps, list) or not steps:
        raise ComputerUseError('steps must be a non-empty list of actions.')
    validated = []
    for idx, raw in enumerate(steps):
        if not isinstance(raw, dict):
            raise ComputerUseError(f'step[{idx}] must be an object.')
        action = raw.get('action')
        if action in TIMED_ACTIONS:
            if not observation.has_image or observation.options.get('capture_mode') != 'window':
                raise ComputerUseError('Timed actions require an exact-window screenshot.')
            validated.append(dict(raw))
            continue
        if any(k in raw for k in ('at_ms', 'dx', 'dy')) or ('duration_ms' in raw and action not in ('drag', 'move')):
            raise ComputerUseError('Timing/relative fields require timed actions; use hold_key for duration.')
        if 'duration_ms' in raw:
            integer(raw['duration_ms'], f'step[{idx}].duration_ms', 50)
        if action not in SUPPORTED_STEP_ACTIONS:
            raise ComputerUseError(
                f'step[{idx}].action must be one of {sorted(SUPPORTED_STEP_ACTIONS)}'
            )
        if action == 'wait':
            integer(raw.get('ms'), f'step[{idx}].ms', 10)
            validated.append({'action': 'wait', 'ms': raw['ms']})
            continue
        if raw.get('no_activate') and action not in _UIA_BACKGROUND_ACTIONS:
            raise ComputerUseError(f'step[{idx}] no_activate is only allowed on UIA set_value or perform_secondary_action.')
        if action == 'set_value':
            integer(raw.get('element_index'), f'step[{idx}].element_index', 0, max(0, len(observation.elements) - 1))
            value = raw.get('value')
            if not isinstance(value, str) or len(value) > 4000:
                raise ComputerUseError(f'step[{idx}].value must be text of at most 4000 characters.')
            validated.append({
                'action': 'set_value',
                'element_index': raw['element_index'],
                'value': value,
                'no_activate': bool(raw.get('no_activate', False)),
            })
            continue
        if action == 'perform_secondary_action':
            integer(raw.get('element_index'), f'step[{idx}].element_index', 0, max(0, len(observation.elements) - 1))
            verb = raw.get('secondary_action')
            if verb not in _SECONDARY_UIA_VERBS:
                raise ComputerUseError(f'step[{idx}].secondary_action must be one of {sorted(_SECONDARY_UIA_VERBS)}.')
            validated.append({
                'action': 'perform_secondary_action',
                'element_index': raw['element_index'],
                'secondary_action': verb,
                'no_activate': bool(raw.get('no_activate', False)),
            })
            continue
        if action in ('click', 'move', 'drag', 'scroll'):
            if raw.get('element_index') is None and not observation.has_image:
                raise ComputerUseError(f'step[{idx}] ({action}) requires a screenshot observation.')
        if action == 'type_text':
            text = raw.get('text')
            if not isinstance(text, str) or not text or len(text) > 4000:
                raise ComputerUseError(f'step[{idx}].text must contain 1-4000 characters.')
        elif action == 'press_key':
            key = raw.get('key')
            if not isinstance(key, str) or not key.strip():
                raise ComputerUseError(f'step[{idx}].key must be a non-empty key chord.')
        elif action == 'drag':
            for key in ('from_x', 'from_y', 'to_x', 'to_y'):
                if raw.get(key) is None:
                    raise ComputerUseError(f'step[{idx}] drag requires {key}.')
        elif action in ('move', 'scroll'):
            for key in ('x', 'y'):
                if raw.get(key) is None:
                    raise ComputerUseError(f'step[{idx}] {action} requires {key}.')
        elif action == 'click':
            if raw.get('element_index') is None and (raw.get('x') is None or raw.get('y') is None):
                raise ComputerUseError(f'step[{idx}] click requires element_index or (x, y).')
        validated.append(normalize_step_coordinates(action, raw, observation))
    return validated


def execute_sequence(
    backend,
    window: dict,
    observation: Observation,
    steps: list[dict],
    cancel,
    *,
    stop_on_window_change: bool = True,
    on_step_start=None,
    on_step_complete=None,
) -> SequenceExecutionResult:
    """Execute a validated sequence of short actions, halting cleanly on any guard failure."""
    points: list[PointerPoint] = []
    completed = 0
    total = len(steps)

    for idx, step in enumerate(steps):
        raise_if_cancel_requested(cancel)
        action = step['action']

        if idx > 0:
            try:
                current = backend.resolve(window)
                current_rect = backend.rectangle(current)
            except ComputerUseError as exc:
                return SequenceExecutionResult(
                    completed_steps=completed,
                    total_steps=total,
                    stopped_at_step=idx,
                    stop_reason=f'target_unavailable: {exc}',
                    pointer_feedback=PointerFeedback(tuple(points)) if points else None,
                )
            if stop_on_window_change and current_rect != observation.rect:
                return SequenceExecutionResult(
                    completed_steps=completed,
                    total_steps=total,
                    stopped_at_step=idx,
                    stop_reason='window_bounds_changed',
                    pointer_feedback=PointerFeedback(tuple(points)) if points else None,
                )

        if on_step_start is not None:
            on_step_start(idx, total, step)
        raise_if_cancel_requested(cancel)

        if action == 'wait':
            sleep_with_cancel(step['ms'] / 1000.0, cancel)
            completed += 1
            if on_step_complete is not None:
                on_step_complete(completed)
            continue

        # After step 0 (e.g. a click that moved keyboard focus to a text box),
        # subsequent keyboard steps in the same sequence are allowed to type into
        # the window's newly focused control rather than requiring pre-click focus.
        step_observation = observation
        if idx > 0 and action in ('type_text', 'press_key'):
            step_observation = Observation(
                owner=observation.owner,
                window=observation.window,
                rect=observation.rect,
                elements=observation.elements,
                focus=None,
                created=observation.created,
                generation=observation.generation,
                has_image=observation.has_image,
                native_focus=None,
                refresh_window=observation.refresh_window,
                options=observation.options,
                image_width=observation.image_width,
                image_height=observation.image_height,
                thumbnail=observation.thumbnail,
                transient_ids=observation.transient_ids,
            )

        try:
            act_args = step
            if action == 'perform_secondary_action':
                act_args = {
                    'element_index': step['element_index'],
                    'action': step['secondary_action'],
                    'no_activate': bool(step.get('no_activate', False)),
                }
            feedback = backend.act(action, window, step_observation, act_args, cancel)
        except ComputerUseError as exc:
            if completed == 0:
                raise
            return SequenceExecutionResult(
                completed_steps=completed,
                total_steps=total,
                stopped_at_step=idx,
                stop_reason=f'step_error: {exc}',
                pointer_feedback=PointerFeedback(tuple(points)) if points else None,
            )
        if feedback is not None:
            points.extend(feedback.points)
        completed += 1
        if on_step_complete is not None:
            on_step_complete(completed)

    return SequenceExecutionResult(
        completed_steps=completed,
        total_steps=total,
        stopped_at_step=None,
        stop_reason=None,
        pointer_feedback=PointerFeedback(tuple(points)) if points else None,
    )


class StreamingStepSession:
    """Dispatch validated non-timed UI steps incrementally as model deltas arrive."""

    def __init__(
        self,
        *,
        service,
        owner: str,
        window: dict,
        observation: Observation,
        inputs,
        cancel,
        stop_on_window_change: bool = True,
        step_guard=None,
    ) -> None:
        self._service = service
        self._owner = owner
        self._window = window
        self._observation = observation
        self._inputs = inputs
        self._cancel = cancel
        self._stop_on_window_change = stop_on_window_change
        self._step_guard = step_guard
        self.completed_steps = 0
        self.received_steps = 0
        self.stopped_at_step: int | None = None
        self.stop_reason: str | None = None
        self._points: list[PointerPoint] = []
        self._invalidated = False
        self.first_dispatch_at: float | None = None
        self.dispatch_elapsed_s = 0.0

    @property
    def active(self) -> bool:
        return self._invalidated

    def dispatch_step(self, raw_step: dict) -> bool:
        """Validate and execute one streamed UI step immediately. Returns True if dispatched."""
        if self.stop_reason is not None:
            return False
        raise_if_cancel_requested(self._cancel)
        validated = validate_sequence_steps([raw_step], self._observation)[0]
        if validated['action'] in TIMED_ACTIONS:
            return False
        if self._step_guard is not None:
            self._step_guard(validated)
        idx = self.received_steps
        self.received_steps += 1
        t0 = time.perf_counter()
        if self.first_dispatch_at is None:
            self.first_dispatch_at = t0
        with self._service.access(self._cancel):
            if not self._invalidated:
                if self._service.backend.rectangle(self._window) != self._observation.rect:
                    self.stopped_at_step = idx
                    self.stop_reason = 'window_bounds_changed'
                    return False
                self._service._store.invalidate()
                self._invalidated = True
                self._service._emit('on_action_start', {'method': 'act_sequence', 'window': self._window})
            elif idx > 0:
                try:
                    current = self._service.backend.resolve(self._window)
                    current_rect = self._service.backend.rectangle(current)
                except ComputerUseError as exc:
                    self.stopped_at_step = idx
                    self.stop_reason = f'target_unavailable: {exc}'
                    return False
                if self._stop_on_window_change and current_rect != self._observation.rect:
                    self.stopped_at_step = idx
                    self.stop_reason = 'window_bounds_changed'
                    return False

            self._service._emit('on_sequence_step', {
                'step_index': idx, 'total_steps': idx + 1, 'step': validated, 'window': self._window,
            })
            action = validated['action']
            if action == 'wait':
                sleep_with_cancel(validated['ms'] / 1000.0, self._cancel)
            else:
                step_obs = self._observation
                if idx > 0 and action in ('type_text', 'press_key'):
                    step_obs = Observation(
                        owner=self._observation.owner, window=self._observation.window,
                        rect=self._observation.rect, elements=self._observation.elements,
                        focus=None, created=self._observation.created, generation=self._observation.generation,
                        has_image=self._observation.has_image, native_focus=None,
                        refresh_window=self._observation.refresh_window, options=self._observation.options,
                        image_width=self._observation.image_width, image_height=self._observation.image_height,
                        thumbnail=self._observation.thumbnail, transient_ids=self._observation.transient_ids,
                    )
                act_args = validated
                if action == 'perform_secondary_action':
                    act_args = {
                        'element_index': validated['element_index'],
                        'action': validated['secondary_action'],
                        'no_activate': bool(validated.get('no_activate', False)),
                    }
                try:
                    with self._inputs.recording():
                        feedback = self._service.backend.act(action, self._window, step_obs, act_args, self._cancel)
                except ComputerUseError as exc:
                    self.stopped_at_step = idx
                    self.stop_reason = f'step_error: {exc}'
                    if self.completed_steps == 0:
                        raise
                    return False
                if feedback is not None:
                    self._points.extend(feedback.points)
            self.completed_steps += 1
            self._inputs.completed(action, idx)
        self.dispatch_elapsed_s += time.perf_counter() - t0
        return True

    def finish(self, refresh_options: dict) -> dict:
        """Close the streaming sequence with a single refreshed observation and timing receipt."""
        if self._invalidated:
            self._service._emit('on_action_end', {'method': 'act_sequence', 'window': self._window})
        raise_if_cancel_requested(self._cancel)
        fb_start = time.perf_counter()
        receipt = self._inputs.receipt()
        extra = {
            **receipt,
            'completed_steps': self.completed_steps,
            'total_steps': self.received_steps,
            'stopped_at_step': self.stopped_at_step,
            'stop_reason': self.stop_reason,
        }
        with self._service.access(self._cancel):
            result = self._service._store.refresh(
                self._owner, self._window, self._observation.refresh_window, 'act_sequence',
                refresh_options, self._cancel,
                pointer_feedback=PointerFeedback(tuple(self._points)) if self._points else None,
                pre_thumbnail=self._observation.thumbnail,
                previous_transient_ids=self._observation.transient_ids,
                extra_receipt=extra,
            )
        result['timing_ms'] = {
            'dispatch': round(self.dispatch_elapsed_s * 1000),
            'feedback': round((time.perf_counter() - fb_start) * 1000),
        }
        return result
