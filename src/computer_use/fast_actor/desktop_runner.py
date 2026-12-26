"""Sliding-window desktop UI execution loop with optional streaming steps and safety gate."""
from __future__ import annotations

import inspect
import time
from typing import Any, Callable

from src.runtime_cancellation import CancellationRequested
from ..contracts import ComputerUseError
from ..frame_diff import mean_abs_diff
from ..human_guard import HumanInterruptToken
from ..sequence_executor import SequenceInterrupted
from ..service import ComputerUseService
from .contracts import (
    FastActorConfig,
    FastActorResult,
    FastActorTurnTiming,
    FastVisionClient,
    SteeringQueue,
)
from .desktop_prompt import (
    build_desktop_prompt as _build_desktop_prompt,
    collect_images as _collect_images,
    image_size as _image_size,
    match_window as _match_window,
    obs_elements as _obs_elements,
    thumbnail_bytes as _thumbnail_bytes,
)
from .safety_gate import RepeatActionGuard, SafetyConfirmationRequired, classify_steps_risk
from .stream_steps import IncrementalStepParser
from .turn_control import RunCancellation, TurnCancellation, elapsed_ms


def _close_stream_if_active(service: ComputerUseService, stream_session: Any) -> None:
    if stream_session is not None and stream_session.active:
        service._emit('on_action_end', {'method': 'act_sequence', 'window': stream_session._window})


def run_desktop_loop(
    *,
    service: ComputerUseService,
    client: FastVisionClient,
    config: FastActorConfig,
    owner: str,
    goal: str,
    window_hint: str,
    run: RunCancellation,
    token: HumanInterruptToken,
    monitor: Any,
    steering: SteeringQueue,
    on_frame_event: Callable[[dict[str, Any]], None] | None,
    started: float,
) -> FastActorResult:
    windows = service.call('list_windows', owner, {}, run)['windows']
    selected = _match_window(windows, window_hint)
    if selected is not None and config.mode == 'drive' and not selected.get('is_foreground'):
        service.call('activate_window', owner, {'window': selected}, run)

    has_desktop_surface = callable(getattr(service.backend, 'desktop_target', None))
    target_window = (
        selected
        if (config.scope == 'window' or config.mode == 'background' or not has_desktop_surface)
        else None
    )
    if not has_desktop_surface and target_window is None and windows:
        target_window = next((w for w in windows if w.get('is_foreground')), windows[0])
    if config.mode == 'background' and target_window is None:
        raise ComputerUseError('Background UIA mode requires window_hint matching a visible window.')

    obs_opts = {
        'include_screenshot': True,
        'include_text': config.mode == 'background',
        'include_related': config.mode == 'drive',
        'capture_mode': 'window',
        'settle_mode': 'smart' if config.settle_ms > 0 else 'none',
        'settle_ms': config.settle_ms,
        'image_profile': 'fast',
    }
    active_steering: list[str] = []
    trace: list[str] = []
    timings: list[FastActorTurnTiming] = []
    repeat_guard = RepeatActionGuard(limit=max(4, config.stalled_limit + 1))
    last_obs: dict[str, Any] | None = None
    pending_roi: dict[str, Any] | None = None
    last_thumb: bytes | None = None
    stalled = 0
    stale_obs_retries = 0
    steps_executed = 0
    llm_turns = 0
    limit = config.max_steps or 12

    for turn in range(1, limit + 1):
        run.check()
        token.wait_if_paused(run)
        rev, new_steers = steering.drain_with_revision()
        if new_steers:
            active_steering.extend(new_steers)
        turn_cancel = TurnCancellation(run, steering, rev)
        turn_started = time.perf_counter()
        timing = FastActorTurnTiming(turn=turn)
        timings.append(timing)

        obs_t0 = time.perf_counter()
        if last_obs is None:
            last_obs = service.call(
                'get_window_state',
                owner,
                {'window': target_window, **obs_opts},
                turn_cancel,
                monitor=monitor,
            )
        timing.observation_ms = elapsed_ms(obs_t0)
        if on_frame_event is not None:
            on_frame_event(last_obs)

        prompt = _build_desktop_prompt(
            goal=goal,
            steering=active_steering,
            windows=windows,
            obs=last_obs,
            trace=trace,
            turn=turn,
            max_steps=limit,
        )
        images = _collect_images(last_obs, pending_roi)
        pending_roi = None

        dec_t0 = time.perf_counter()
        llm_turns += 1
        parser = IncrementalStepParser() if (config.stream_steps and config.mode == 'drive') else None
        stream_session = None

        def step_guard(step: dict[str, Any]) -> None:
            risk = classify_steps_risk([step], elements=_obs_elements(last_obs))
            if risk:
                raise SafetyConfirmationRequired(risk)

        def on_delta(delta: str) -> None:
            nonlocal stream_session, steps_executed
            if parser is None:
                return
            for step in parser.feed(delta):
                if stream_session is None:
                    win = target_window if target_window is not None else last_obs.get('window')
                    stream_session = service.create_streaming_sequence(
                        owner,
                        {'window': win, 'observation_id': last_obs['observation_id']},
                        turn_cancel,
                        monitor,
                        step_guard=step_guard,
                    )
                if stream_session.dispatch_step(step):
                    steps_executed += 1

        try:
            decide_kwargs: dict[str, Any] = {
                'prompt_text': prompt,
                'images': images,
                'cancel': turn_cancel,
            }
            sig = inspect.signature(client.decide)
            accepts_var = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            if accepts_var or 'mode' in sig.parameters:
                decide_kwargs['mode'] = config.mode
            if parser is not None and (accepts_var or 'on_delta' in sig.parameters):
                decide_kwargs['on_delta'] = on_delta
            decision = client.decide(**decide_kwargs)
        except CancellationRequested:
            _close_stream_if_active(service, stream_session)
            timing.decision_ms = elapsed_ms(dec_t0)
            timing.total_ms = elapsed_ms(turn_started)
            if turn_cancel.invalidated:
                timing.outcome = 'invalidated'
                last_obs = None
                continue
            timing.outcome = 'cancelled'
            raise
        except ComputerUseError as exc:
            _close_stream_if_active(service, stream_session)
            if 'Observation is missing, expired, or already consumed' in str(exc) and stale_obs_retries < 2:
                stale_obs_retries += 1
                timing.decision_ms = elapsed_ms(dec_t0)
                timing.total_ms = elapsed_ms(turn_started)
                timing.outcome = 'stale_obs_retry'
                last_obs = None
                continue
            raise
        except Exception:
            _close_stream_if_active(service, stream_session)
            raise
        timing.decision_ms = elapsed_ms(dec_t0)
        if turn_cancel.invalidated:
            _close_stream_if_active(service, stream_session)
            timing.outcome = 'invalidated'
            timing.total_ms = elapsed_ms(turn_started)
            last_obs = None
            continue

        pre_thumb = _thumbnail_bytes(last_obs) if last_obs else None

        if decision.kind in ('guide', 'done', 'needs_confirmation', 'blocked'):
            if decision.kind == 'done' and stream_session is not None and stream_session.active:
                last_obs = stream_session.finish(obs_opts)
            else:
                _close_stream_if_active(service, stream_session)
            timing.total_ms = elapsed_ms(turn_started)
            if decision.kind == 'guide':
                return FastActorResult(
                    status='completed',
                    summary=decision.guide_text or decision.summary,
                    steps_executed=steps_executed,
                    llm_turns=llm_turns,
                    elapsed_ms=elapsed_ms(started),
                    trace=trace,
                    final_observation=last_obs,
                    turn_timings=timings,
                )
            if decision.kind == 'done':
                return FastActorResult(
                    status='completed',
                    summary=decision.summary,
                    steps_executed=steps_executed,
                    llm_turns=llm_turns,
                    elapsed_ms=elapsed_ms(started),
                    trace=trace,
                    final_observation=last_obs,
                    turn_timings=timings,
                )
            if decision.kind == 'needs_confirmation':
                return FastActorResult(
                    status='needs_confirmation',
                    summary=decision.summary,
                    steps_executed=steps_executed,
                    llm_turns=llm_turns,
                    elapsed_ms=elapsed_ms(started),
                    trace=trace,
                    final_observation=last_obs,
                    confirmation_reason=decision.confirmation_reason or decision.summary,
                    turn_timings=timings,
                )
            return FastActorResult(
                status='blocked',
                summary=decision.summary,
                steps_executed=steps_executed,
                llm_turns=llm_turns,
                elapsed_ms=elapsed_ms(started),
                trace=trace,
                final_observation=last_obs,
                turn_timings=timings,
            )

        exec_t0 = time.perf_counter()
        roi_req = decision.inspect or decision.roi
        if roi_req:
            _close_stream_if_active(service, stream_session)
            pending_roi = service.call(
                'inspect_region',
                owner,
                {'window': target_window, 'observation_id': last_obs['observation_id'], **roi_req},
                turn_cancel,
                monitor=monitor,
            )
            trace.append(f'T{turn}: inspect {roi_req}')
            timing.execute_ms = elapsed_ms(exec_t0)
            timing.total_ms = elapsed_ms(turn_started)
            continue

        if decision.window_index is not None and 0 <= decision.window_index < len(windows):
            _close_stream_if_active(service, stream_session)
            chosen = windows[decision.window_index]
            last_obs = service.call('activate_window', owner, {'window': chosen}, turn_cancel, monitor=monitor)
            if config.scope == 'window':
                target_window = chosen
            trace.append(f'T{turn}: switch window -> {chosen.get("title", "")}')
            timing.execute_ms = elapsed_ms(exec_t0)
            timing.total_ms = elapsed_ms(turn_started)
            continue

        if stream_session is not None and stream_session.active:
            remaining = decision.steps[parser.emitted_count:] if parser else []
            for step in remaining:
                if stream_session.dispatch_step(step):
                    steps_executed += 1
            last_obs = stream_session.finish(obs_opts)
        elif decision.steps:
            risk = classify_steps_risk(decision.steps, elements=_obs_elements(last_obs))
            if risk:
                raise SafetyConfirmationRequired(risk)
            img_sz = _image_size(last_obs)
            try:
                last_obs = service.call(
                    'act_sequence',
                    owner,
                    {'window': target_window, 'observation_id': last_obs['observation_id'], 'steps': decision.steps},
                    turn_cancel,
                    monitor=monitor,
                )
                steps_executed += len(decision.steps)
            except SequenceInterrupted as exc:
                steps_executed += getattr(exc, 'completed_steps', 0)
                if turn_cancel.invalidated:
                    timing.outcome = 'invalidated'
                last_obs = None
            except ComputerUseError as exc:
                if 'Observation is missing, expired, or already consumed' in str(exc) and stale_obs_retries < 2:
                    stale_obs_retries += 1
                    timing.execute_ms = elapsed_ms(exec_t0)
                    timing.total_ms = elapsed_ms(turn_started)
                    timing.outcome = 'stale_obs_retry'
                    last_obs = None
                    continue
                raise
            else:
                if repeat_guard.observe(decision.steps, img_sz):
                    timing.execute_ms = elapsed_ms(exec_t0)
                    timing.total_ms = elapsed_ms(turn_started)
                    return FastActorResult(
                        status='stalled',
                        summary=f'Repeated the same action {repeat_guard.limit} times without progress.',
                        steps_executed=steps_executed,
                        llm_turns=llm_turns,
                        elapsed_ms=elapsed_ms(started),
                        trace=trace,
                        final_observation=last_obs,
                        turn_timings=timings,
                    )
        else:
            last_obs = None

        timing.execute_ms = elapsed_ms(exec_t0)
        timing.total_ms = elapsed_ms(turn_started)
        trace.append(f'T{turn}: {decision.summary}')

        thumb = _thumbnail_bytes(last_obs) if last_obs else None
        if thumb and pre_thumb and mean_abs_diff(pre_thumb, thumb) < 0.8:
            stalled += 1
            if stalled >= config.stalled_limit:
                return FastActorResult(
                    status='stalled',
                    summary=f'Screen unchanged after {stalled} consecutive actions.',
                    steps_executed=steps_executed,
                    llm_turns=llm_turns,
                    elapsed_ms=elapsed_ms(started),
                    trace=trace,
                    final_observation=last_obs,
                    turn_timings=timings,
                )
        else:
            stalled = 0
        last_thumb = thumb

    return FastActorResult(
        status='stopped',
        summary=f'Reached desktop step limit ({limit}).',
        steps_executed=steps_executed,
        llm_turns=llm_turns,
        elapsed_ms=elapsed_ms(started),
        trace=trace,
        final_observation=last_obs,
        turn_timings=timings,
    )
