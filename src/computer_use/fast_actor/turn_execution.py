"""Mode validation, streaming UI step execution, and six-clock recording for FastDesktopActor."""
from __future__ import annotations

import inspect
import time
from typing import Any

from ..contracts import ComputerUseError
from ..step_schema import check_actor_steps, check_background_steps
from .contracts import FastActorConfig, FastActorDecision, FastActorTurnTiming
from .prompt import _match_window
from .telemetry import TurnClocks


def confirmed_inputs(decision: FastActorDecision, result: dict) -> tuple[str, ...]:
    """Only report performed input types; never expose typed text to a reviewer."""
    steps = (decision.steps or [])[:int(result.get('completed_steps', 0))]
    return tuple(step['action'] for step in steps if step['action'] != 'wait')


def observation_options(config: FastActorConfig, *, immediate: bool) -> dict[str, Any]:
    return {
        'image_profile': config.image_profile,
        'settle_mode': 'none' if immediate else config.settle_mode,
        'settle_ms': 0 if immediate else config.settle_ms,
        'include_related': 'new_only',
        'include_text': config.mode == 'background',
    }


def resolve_initial_target(
    service: Any,
    config: FastActorConfig,
    owner: str,
    window_hint: str,
    cancel: Any,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Select free desktop scope by default on desktop-capable backends, or a matched single window."""
    windows = service.call('list_windows', owner, {}, cancel)['windows']
    desktop_fn = getattr(service.backend, 'desktop_target', None)
    if config.mode != 'background' and config.scope == 'desktop' and callable(desktop_fn):
        if window_hint and config.mode == 'drive':
            hinted = _match_window(windows, window_hint)
            if hinted is not None and not hinted.get('is_foreground'):
                service.call('activate_window', owner, {
                    'window': hinted,
                    'refresh_desktop': True,
                    'include_screenshot': False,
                    'include_related': False,
                    'include_text': False,
                    'settle_mode': 'none',
                    'settle_ms': 0,
                }, cancel)
                windows = service.call('list_windows', owner, {}, cancel)['windows']
        return windows, desktop_fn()
    return windows, _match_window(windows, window_hint)


def supports_kwarg(fn: Any, name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    if name in sig.parameters:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


def call_vision_decision(
    vision_client: Any,
    *,
    config: FastActorConfig,
    view: Any,
    prompt_text: str,
    images: list[tuple[str, str, str]],
    cancel: Any,
    stream_session: Any | None,
) -> tuple[FastActorDecision, int | None]:
    """Invoke the vision client, optionally streaming UI steps as deltas arrive."""
    started = time.perf_counter()
    if view is not None:
        decision = vision_client.decide_gameplay(
            prompt_text=prompt_text, images=images, scope=view.choices, cancel=cancel,
        )
        return decision, None

    kwargs: dict[str, Any] = dict(prompt_text=prompt_text, images=images, cancel=cancel)
    if config.mode != 'drive' and supports_kwarg(vision_client.decide, 'mode'):
        kwargs['mode'] = config.mode
    if stream_session is not None and supports_kwarg(vision_client.decide, 'on_step'):
        kwargs['on_step'] = stream_session.dispatch_step
    decision = vision_client.decide(**kwargs)
    ttfa_ms: int | None = None
    if stream_session is not None and stream_session.first_dispatch_at is not None:
        ttfa_ms = max(0, round((stream_session.first_dispatch_at - started) * 1000))
    return decision, ttfa_ms


def validate_mode_decision(
    mode: str,
    decision: FastActorDecision,
    size: tuple[int, int] | None,
) -> tuple[FastActorDecision, bool]:
    """Enforce drive/background/guide action boundaries; returns (decision, is_timed)."""
    if mode == 'guide':
        if decision.kind in ('act_sequence', 'reflex', 'launch_app'):
            raise ComputerUseError('Guide mode is read-only and never dispatches desktop input.')
        return decision, False
    if mode == 'background':
        if decision.kind in ('reflex', 'launch_app', 'inspect_region'):
            raise ComputerUseError(f'Background UIA mode does not allow {decision.kind}.')
        if decision.kind == 'act_sequence':
            if decision.continuation is not None:
                raise ComputerUseError('Background UIA mode does not allow timed continuation.')
            steps = check_background_steps(decision.steps)
            return decision.model_copy(update={'steps': steps}), False
        return decision, False
    if decision.kind == 'act_sequence':
        if size is None:
            raise ComputerUseError('A desktop action requires a current observation.')
        return decision, check_actor_steps(decision.steps, size)
    return decision, False


def finish_streamed_sequence(
    stream_session: Any,
    decision: FastActorDecision,
    refresh_options: dict[str, Any],
) -> dict[str, Any]:
    """Dispatch any remaining non-streamed tail steps and refresh once."""
    steps = decision.steps or []
    for step in steps[stream_session.received_steps :]:
        if not stream_session.dispatch_step(step):
            break
    return stream_session.finish(refresh_options)


def attach_turn_clocks(
    timing: FastActorTurnTiming,
    vision_client: Any,
    *,
    ttfa_ms: int | None = None,
    action_result: dict[str, Any] | None = None,
) -> None:
    """Populate six-clock telemetry on timing without breaking existing timing fields."""
    call_metrics = getattr(vision_client, 'last_call_metrics', None)
    transport_kind = call_metrics.get('transport_kind') if isinstance(call_metrics, dict) else None
    transport_ms = call_metrics.get('transport_ms') if isinstance(call_metrics, dict) else None
    inference_ms = (
        call_metrics.get('inference_ms')
        if isinstance(call_metrics, dict) and call_metrics.get('inference_ms') is not None
        else (timing.decision_ms if timing.decision_ms > 0 else None)
    )
    dispatch_ms: int | None = None
    feedback_ms: int | None = None
    timing_ms = action_result.get('timing_ms') if isinstance(action_result, dict) else None
    if isinstance(timing_ms, dict):
        raw_dispatch = timing_ms.get('dispatch', timing_ms.get('playback'))
        raw_feedback = timing_ms.get('feedback')
        if isinstance(raw_dispatch, (int, float)):
            dispatch_ms = int(round(raw_dispatch))
        if isinstance(raw_feedback, (int, float)):
            feedback_ms = int(round(raw_feedback))
    timing.clocks = TurnClocks(
        observation_ms=timing.observation_ms,
        transport_ms=int(round(transport_ms)) if isinstance(transport_ms, (int, float)) else None,
        ttfa_ms=ttfa_ms,
        inference_ms=int(round(inference_ms)) if isinstance(inference_ms, (int, float)) else None,
        dispatch_ms=dispatch_ms,
        feedback_ms=feedback_ms,
        transport_kind=transport_kind if isinstance(transport_kind, str) else None,
    ).to_dict()


def prepare_step_stream(service, config, owner, observation, cancel, monitor, *, view):
    """Bind the same observed UI elements to both streaming and final safety checks."""
    record = (service.observations.get(observation['observation_id'])
              if observation and observation.get('observation_id') else None)
    elements = record.elements if record is not None else None
    stream = None
    if (not view and config.mode == 'drive' and config.stream_steps and observation is not None
            and hasattr(service, 'create_streaming_sequence')):
        stream = service.create_streaming_sequence(
            owner, observation, cancel, monitor, step_guard=build_step_guard(elements))
    return elements, stream


def build_step_guard(elements: list[dict[str, Any]] | None):
    """Build a per-step pre-dispatch safety gate callback for streaming sequences."""
    from .safety_gate import SafetyConfirmationRequired, classify_step_risk

    def _guard(step: dict[str, Any]) -> None:
        risk = classify_step_risk(step, elements=elements)
        if risk is not None:
            raise SafetyConfirmationRequired(risk)

    return _guard


def execute_navigation_decision(
    *,
    service: Any,
    config: FastActorConfig,
    owner: str,
    decision: FastActorDecision,
    last_observation: dict[str, Any] | None,
    windows: list[dict[str, Any]],
    cancel: Any,
    trace: list[str],
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, tuple[str, str, str] | None, bool]:
    """Handle launch_app, select_window, and inspect_region. Returns (windows, obs, roi, observed_new)."""
    desktop_fn = getattr(service.backend, 'desktop_target', None)
    use_desktop = config.mode != 'background' and config.scope == 'desktop' and callable(desktop_fn)

    if decision.kind == 'launch_app':
        if not decision.app:
            raise ComputerUseError('launch_app decision missing app identifier.')
        service.call('launch_app', owner, {'app': decision.app}, cancel)
        trace.append(f'launch_app({decision.app}): {decision.summary}')
        new_windows = service.call('list_windows', owner, {}, cancel)['windows']
        if use_desktop:
            obs = service.call('get_window_state', owner, {
                'window': desktop_fn(),
                'image_profile': config.image_profile,
                'settle_mode': 'fixed',
                'settle_ms': max(300, config.settle_ms),
                'include_related': False,
                'include_text': False,
            }, cancel)
            return new_windows, obs, None, True
        return new_windows, None, None, False

    if decision.kind == 'select_window':
        if decision.window_id is None:
            raise ComputerUseError('select_window decision missing window_id.')
        new_windows = service.call('list_windows', owner, {}, cancel)['windows']
        target = next((w for w in new_windows if w['id'] == decision.window_id), None)
        if target is None:
            trace.append(f'select_window({decision.window_id}) not found')
            return new_windows, None, None, False
        if use_desktop and config.mode != 'guide':
            obs = service.call('activate_window', owner, {
                'window': target,
                'refresh_desktop': True,
                'image_profile': config.image_profile,
                'settle_mode': config.settle_mode,
                'settle_ms': config.settle_ms,
                'include_related': False,
                'include_text': False,
            }, cancel)
            trace.append(f'select_window({target["id"]} {target.get("title", "")[:24]} -> desktop)')
            return new_windows, obs, None, True
        obs = service.call('get_window_state', owner, {
            'window': target,
            'image_profile': config.image_profile,
            'settle_mode': config.settle_mode,
            'settle_ms': config.settle_ms,
            'include_related': 'new_only',
            'include_text': config.mode == 'background',
        }, cancel)
        trace.append(f'select_window({target["id"]} {target.get("title", "")[:24]})')
        return new_windows, obs, None, True

    if last_observation is None or decision.roi is None:
        raise ComputerUseError('inspect_region requires an active observation and roi.')
    roi_res = service.call('inspect_region', owner, {
        'window': last_observation['window'],
        'observation_id': last_observation['observation_id'],
        **decision.roi.model_dump(),
    }, cancel)
    roi = roi_res['roi']
    pending_roi = (
        f"1:1 native ROI crop ({roi['origin_x']},{roi['origin_y']}) "
        f"{roi['width']}x{roi['height']} — grid numbers are window_pixels.",
        roi['mime_type'],
        roi['base64_image'],
    )
    trace.append(f'inspect_region({roi["origin_x"]},{roi["origin_y"]} {roi["width"]}x{roi["height"]})')
    return windows, last_observation, pending_roi, False
