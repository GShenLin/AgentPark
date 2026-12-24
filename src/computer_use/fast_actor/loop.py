"""High-speed sliding-window closed loop for desktop visual execution."""
from __future__ import annotations

import time
from typing import Any, Callable

from src.providers.provider_errors import ProviderTransportError
from src.runtime_cancellation import CancellationRequested
from ..contracts import ComputerUseError, ForegroundLost, PointerAreaError
from ..frame_diff import mean_abs_diff
from ..human_guard import GUARD_ERROR_REASONS, HumanInputGuard, HumanInterruptToken, HumanOverrideInterrupt
from ..overlay_hud import DesktopOverlayHud, acquire_shared_hud

_DEFAULT_OVERLAY_HUD = DesktopOverlayHud
from ..sequence_executor import SequenceInterrupted
from ..service import ComputerUseService
from .advisory import ParallelAdvisor
from .contracts import FastActorConfig, FastActorResult, FastActorTurnTiming, FastVisionClient, SteeringQueue
from .gameplay import Gameplay, GameplayView
from .live_session import LivePlan
from .vision_response import transport_label
from .live_memory import LiveMemory, Scene
from .prompt import _build_turn_prompt, _collect_turn_images, _match_window, _observation_thumbnail
from .reflex import ActorPlan
from .safety_gate import RepeatActionGuard, SafetyConfirmationRequired, classify_steps_risk
from .turn_control import RunCancellation, TurnCancellation, elapsed_ms, measure
from .turn_execution import (
    attach_turn_clocks,
    prepare_step_stream,
    call_vision_decision,
    execute_navigation_decision,
    finish_streamed_sequence,
    observation_options,
    confirmed_inputs,
    resolve_initial_target,
    validate_mode_decision,
)

_USER_INTERRUPT_REASONS = frozenset({
    'double_escape',
    'hud_stop_button',
    'voice_stop',
})


class FastDesktopActor:
    """Bounded fast-brain visual executor with constant-size context and explicit emergency stop."""

    def __init__(
        self,
        service: ComputerUseService,
        vision_client: FastVisionClient,
        *,
        config: FastActorConfig | None = None,
        human_guard: HumanInputGuard | None = None,
        hud: DesktopOverlayHud | None = None,
    ) -> None:
        self.service = service
        self.vision_client = vision_client
        self.config = config or FastActorConfig()
        self.human_guard = human_guard or HumanInputGuard(enable_os_hooks=self.config.enable_human_guard)
        self.hud = hud
        self.live_memory = LiveMemory()
        self.attempt = None

    def run(
        self,
        *,
        owner: str,
        goal: str,
        window_hint: str = '',
        upstream_cancel: Any = None,
        interrupt_token: HumanInterruptToken | None = None,
        steering_queue: SteeringQueue | None = None,
        on_frame_event: Callable[[dict[str, Any]], None] | None = None,
        gameplay: Gameplay | None = None,
        advisor: ParallelAdvisor | None = None,
    ) -> FastActorResult:
        started = time.perf_counter()
        round_sec = self.attempt.options.round_sec if self.attempt else None
        deadline = started + round_sec if round_sec is not None else None
        steering = steering_queue or SteeringQueue()
        active_steering: list[str] = []
        trace: list[str] = []
        steps_executed = 0
        dispatched = ()
        llm_turns = 0
        stalled_count = 0
        repeat_guard = RepeatActionGuard(limit=max(4, self.config.stalled_limit + 1))
        correcting_batch = False
        last_observation: dict[str, Any] | None = None
        public_observation = gameplay_image = pending_roi = last_thumb = None
        timings = []

        def finish(status, summary, **extra):
            return FastActorResult(status=status, summary=summary, steps_executed=steps_executed,
                                   llm_turns=llm_turns, elapsed_ms=elapsed_ms(started), trace=trace,
                                   final_observation=public_observation if gameplay else last_observation,
                                   turn_timings=timings, **extra)

        def publish(state, cancel, *, capture_stage):
            nonlocal public_observation, gameplay_image
            if view:
                _, ref = self.service.actor_reference(owner, state, cancel)
                gameplay_image, public_observation = view.evidence(
                    ref, state, turn, elapsed_ms(started), capture_stage=capture_stage,
                )
            if on_frame_event is not None:
                on_frame_event(public_observation if view else state)

        hud = self.hud
        reused_shared_hud = hud is None and self.config.enable_hud and DesktopOverlayHud is _DEFAULT_OVERLAY_HUD
        if hud is None and self.config.enable_hud:
            hud = acquire_shared_hud() if reused_shared_hud else DesktopOverlayHud()

        active_token = interrupt_token or HumanInterruptToken()
        hud_attached = False
        try:
            with self.service.controlling(), self.human_guard.session(upstream_cancel, token=active_token) as (token, cancel, monitor):
                run = RunCancellation(cancel, token, deadline, advisor.progress if advisor else None)
                run.check()
                if hud is not None:
                    try:
                        hud_attached = hud.start(token, label=f'执行中: {goal[:28]}', required=True)
                    except CancellationRequested:
                        raise
                    except (OSError, RuntimeError, ValueError) as exc:
                        token.trigger('guard_failed', f'Cannot start desktop stop HUD: {exc}')
                    else:
                        if not hud_attached:
                            token.trigger('guard_failed', 'Cannot display desktop stop HUD.')
                    run.check()
                    self.service.add_listener(hud)
                view = None
                if gameplay:
                    if self.config.mode != 'drive':
                        raise ComputerUseError('Gameplay requires drive mode.')
                    selected, reference = self.service.actor_reference(owner, gameplay.model_dump(), run)
                    view = GameplayView(gameplay, reference, cues=self.service.cues)
                    windows = []
                else:
                    windows, selected = resolve_initial_target(self.service, self.config, owner, window_hint, run)
                turn = 0
                limit = self.config.max_steps if self.config.max_steps is not None else float('inf')
                while turn < limit:
                    turn += 1
                    run.check()
                    token.wait_if_paused(run)
                    revision, new_steers = steering.drain_with_revision()
                    cancel = TurnCancellation(run, steering, revision)
                    timing = FastActorTurnTiming(turn)
                    timings.append(timing)
                    turn_started = time.perf_counter()
                    if new_steers:
                        correcting_batch = False
                        active_steering.extend(new_steers)
                        trace.append(f'steer: {"; ".join(new_steers)}')
                        stalled_count = 0
                        repeat_guard.reset()

                        pending_roi = None
                        selected = last_observation['window'] if last_observation else selected
                    try:
                        if selected is not None:
                            with measure(timing, 'observation_ms'):
                                options = view.options if view else observation_options(self.config, immediate=turn == 1)
                                last_observation = self.service.call('get_window_state', owner,
                                                                     dict(options, window=selected), cancel)
                            last_thumb = _observation_thumbnail(self.service, last_observation)
                            publish(last_observation, cancel, capture_stage='pre_control_observation')
                            director = getattr(advisor, 'director', None)
                            if director and director.latest is None:
                                initial = [gameplay_image] if view else _collect_turn_images(last_observation, None)[:1]
                                decision = director.lead(initial, trace)
                                if decision == 'pause':
                                    token.trigger('director_pause', director.latest.brief.evidence)
                                    run.check()
                                # Recapture the authorized target after deliberation, before any input.
                                # Neither opening the mission nor refreshing it consumes an actor action.
                                run.check()
                                turn -= 1
                                continue
                            selected = None
                        elif new_steers and not view:
                            windows = self.service.call('list_windows', owner, {}, cancel)['windows']
                        if view:
                            if not last_observation:
                                return finish('blocked', 'Lost the authorized gameplay observation.')
                            if gameplay.live:
                                plan = LivePlan(view, self.vision_client, goal, active_steering[-4:],
                                                limit-turn+1, trace, hud, pause_token=token)
                                plan.advisor, plan.attempt = advisor, self.attempt
                                scene = Scene.from_view(owner, view)
                                self.live_memory.bind(scene, plan)
                                timing.decision_kind = 'live_game'
                                public_observation = None
                                try:
                                    with measure(timing, 'execute_ms'):
                                        result = self.service.run_actor_plan(owner, last_observation, plan, cancel, monitor)
                                except ForegroundLost:
                                    steps_executed += plan.completed
                                    raise
                                finally:
                                    timing.reflex = plan.metrics
                                    self.live_memory.remember(scene, plan)
                                    llm_turns += plan.calls
                                    turn += max(0, plan.calls-1)
                                    if public_observation is None and plan.last_evidence is not None:
                                        public_observation = plan.last_evidence
                                steps_executed += plan.completed
                                timing.outcome = plan.outcome
                                if not result.get('observation_available'):
                                    return finish('blocked', 'Live gameplay ended without a verified final view.')
                                try:
                                    publish(result, cancel, capture_stage='post_release_refresh')
                                except ForegroundLost:
                                    raise
                                except ComputerUseError as exc:
                                    return finish('blocked', f'Final gameplay verification failed: {exc}')
                                return finish(plan.status, plan.summary, confirmation_reason=(
                                    plan.summary if plan.status == 'needs_confirmation' else None))
                            images = [gameplay_image]
                            prompt_text = view.prompt(goal, active_steering[-4:], trace[-8:], turn, self.config.max_steps)
                        else:
                            images = _collect_turn_images(last_observation, pending_roi)
                            is_desk = bool(last_observation and last_observation.get('capture_scope') == 'full_desktop_screen')
                            prompt_text = _build_turn_prompt(
                                goal=goal, window_hint=window_hint, steering=active_steering[-4:], trace=trace[-8:],
                                windows=windows if (last_observation is None or is_desk) else None,
                                observation=last_observation, turn=turn, max_steps=self.config.max_steps)
                        if advisor and images:
                            window = last_observation.get('window') or {}
                            prompt_text += advisor.consult(
                                scope=(revision, window.get('pid'), window.get('id')), goal=goal,
                                steering=active_steering[-4:], trace=trace, images=images[:1], cancel=cancel,
                                controls=dispatched)
                            dispatched = ()
                            if getattr(advisor, 'director', None) and advisor.director.activity:
                                advisor.director.activity.phase('running')
                                advisor.director.activity.mark('actor', 'working', 'thinking', log=False)
                        pending_roi = None

                        if hud_attached and hud is not None:
                            hud.update_status(f'思考下一步: {goal[:24]}', step=f'{turn}/{self.config.max_steps}')

                        llm_turns += 1
                        obs_elements, stream_session = prepare_step_stream(
                            self.service, self.config, owner, last_observation, cancel, monitor, view=view)
                        with measure(timing, 'decision_ms'):
                            decision, ttfa_ms = call_vision_decision(
                                self.vision_client, config=self.config, view=view,
                                prompt_text=prompt_text, images=images, cancel=cancel, stream_session=stream_session,
                            )
                        timing.decision_kind = decision.kind
                        if getattr(advisor, 'director', None) and advisor.director.activity:
                            advisor.director.activity.mark('actor', 'ready', 'decision', decision.summary or decision.kind)
                        attach_turn_clocks(timing, self.vision_client, ttfa_ms=ttfa_ms)
                        cancel.check()
                        plan = None
                        if view:
                            decision = view.bind(decision)
                        if decision.kind == 'done' and not images:
                            return finish('error', 'Completion needs a current visual observation.')
                        size = (last_observation['width'], last_observation['height']) if last_observation else None
                        if decision.kind in ('act_sequence', 'reflex', 'launch_app', 'inspect_region'):
                            try:
                                decision, timed = validate_mode_decision(self.config.mode, decision, size)
                                if not view and decision.kind == 'act_sequence':
                                    risk_reason = classify_steps_risk(decision.steps, elements=obs_elements)
                                    if risk_reason is not None:
                                        raise SafetyConfirmationRequired(risk_reason)
                                if decision.kind in ('act_sequence', 'reflex'):
                                    if not last_observation:
                                        return finish('error', 'A desktop action requires a current observation.')
                                    if decision.reflex or decision.continuation or view:
                                        ref = self.service.observations.get(last_observation['observation_id'])
                                        if not ref or not ref.reference_image:
                                            raise ComputerUseError('A local plan needs a clean foreground reference.')
                                        plan = ActorPlan(decision, size, self.vision_client, prompt_text,
                                                         self.config.max_steps-turn, view=view)
                            except ComputerUseError as exc:
                                timing.outcome = 'rejected'
                                trace.append(f'Invalid plan, NO input dispatched: {exc}')
                                if correcting_batch or turn == self.config.max_steps:
                                    return finish('error', trace[-1])
                                correcting_batch = True
                                selected = last_observation['window'] if last_observation else None
                                continue
                        correcting_batch = False
                        if hud_attached and hud is not None:
                            hud.update_status(decision.summary[:40], step=f'{turn}/{self.config.max_steps}')

                        cancel.check()
                        timing.outcome = 'accepted'
                        if decision.kind in ('done', 'blocked', 'needs_confirmation'):
                            trace.append(f'{decision.kind}: {decision.summary}')
                            reason = None
                            if decision.kind == 'needs_confirmation':
                                reason = decision.confirmation_reason or decision.summary
                            return finish('completed' if decision.kind == 'done' else decision.kind,
                                          decision.summary, confirmation_reason=reason)

                        with measure(timing, 'execute_ms'):
                            if decision.kind in ('launch_app', 'select_window', 'inspect_region'):
                                windows, last_observation, pending_roi, observed_new = execute_navigation_decision(
                                    service=self.service, config=self.config, owner=owner, decision=decision,
                                    last_observation=last_observation, windows=windows, cancel=cancel, trace=trace,
                                )
                                if observed_new and last_observation is not None:
                                    last_thumb = _observation_thumbnail(self.service, last_observation)
                                    publish(last_observation, cancel, capture_stage='mid_run_observation')
                                continue

                            if decision.kind in ('act_sequence', 'reflex'):
                                if plan:
                                    try:
                                        result = self.service.run_actor_plan(owner, last_observation, plan, cancel, monitor)
                                    finally:
                                        timing.reflex = plan.metrics
                                        llm_turns += plan.motion_calls
                                        turn += plan.motion_calls
                                elif stream_session is not None and stream_session.active:
                                    result = finish_streamed_sequence(stream_session, decision, {
                                        'image_profile': self.config.image_profile,
                                        'settle_mode': self.config.settle_mode,
                                        'settle_ms': self.config.settle_ms,
                                        'include_related': 'new_only',
                                    })
                                else:
                                    result = self.service.call('act_sequence', owner, {
                                        'window': last_observation['window'],
                                        'observation_id': last_observation['observation_id'],
                                        'steps': decision.steps,
                                        **observation_options(self.config, immediate=timed),
                                    }, cancel, monitor=monitor)
                                attach_turn_clocks(timing, self.vision_client, ttfa_ms=ttfa_ms, action_result=result)
                                steps_executed += int(result.get('completed_steps', 0))
                                dispatched = confirmed_inputs(decision, result)
                                trace.append(
                                    f'{decision.kind}({result.get("completed_steps")}/{result.get("total_steps")}): {decision.summary}'
                                )
                                if plan:
                                    trace.append(f'Local plan: {plan.metrics["reason"]}, '
                                                 f'input_dispatched={result["input_dispatched"]}')
                                if result.get('observation_available'):
                                    new_thumb = _observation_thumbnail(self.service, result)
                                    if last_thumb is not None and new_thumb is not None and mean_abs_diff(last_thumb, new_thumb) < 0.4:
                                        stalled_count += 1
                                    else:
                                        stalled_count = 0
                                    last_thumb = new_thumb
                                    last_observation = result
                                    try:
                                        publish(last_observation, cancel, capture_stage='post_action_observation')
                                    except ComputerUseError as exc:
                                        if not view:
                                            raise
                                        public_observation = None
                                        return finish('blocked', f'After gameplay plan: {exc} Inspect before replanning.')
                                    if stalled_count >= self.config.stalled_limit:
                                        return finish('stalled', f'UI showed no visual change across {stalled_count} consecutive actions.')
                                    if not view and decision.kind == 'act_sequence' and repeat_guard.observe(decision.steps, size):
                                        return finish('stalled', f'Repeated the same action {repeat_guard.limit} times without progress.')
                                else:
                                    if view:
                                        public_observation = None
                                        return finish('blocked', 'Gameplay refresh failed. Inspect the viewport before continuing.')
                                    windows = self.service.call('list_windows', owner, {}, cancel)['windows']
                                    last_observation = None

                    except SafetyConfirmationRequired as exc:
                        run.check()
                        timing.outcome = 'blocked'
                        trace.append(f'safety_gate: {exc.reason}')
                        return finish('needs_confirmation', exc.reason, confirmation_reason=exc.reason)
                    except ProviderTransportError as exc:
                        run.check()
                        timing.outcome = 'transport_error'
                        # The transport message may contain private request details.
                        trace.append(f'Visual request failed ({transport_label(exc)}).')
                        return finish('error', 'Vision transport failed. Check the last result before replanning. '
                                      'Do not repeat earlier actions automatically.')
                    except PointerAreaError as exc:
                        run.check()
                        timing.outcome = 'blocked'
                        # Execution may have consumed the reference or sent some input.
                        last_observation = public_observation = None
                        trace.append('Execution blocked. Current batch may be partial. Observe before retrying.')
                        return finish('blocked', str(exc))
                    except CancellationRequested as exc:
                        if isinstance(exc, SequenceInterrupted):
                            steps_executed += exc.completed_steps
                            trace.append(f'Interrupted batch: {exc.completed_steps} confirmed steps; next input may be partial.')
                        timing.outcome = 'cancelled'
                        run.check()
                        if not cancel.invalidated:
                            raise
                        timing.outcome = 'invalidated'
                        trace.append(f'turn {turn} superseded; inspect before replanning, never replay blindly')
                        if last_observation is not None:
                            selected = last_observation['window']
                            last_observation = None
                        pending_roi = None
                    finally:
                        timing.elapsed_ms = elapsed_ms(turn_started)

                run.check()
                return finish('max_steps', f'Reached max_steps ({self.config.max_steps}) without visual confirmation of completion.')
        except ForegroundLost as exc:
            if not self.attempt:
                raise
            return finish('stopped', str(exc), interrupt_reason='foreground_changed')
        except CancellationRequested as exc:
            reason = active_token.reason or getattr(exc, 'reason', None)
            if reason in GUARD_ERROR_REASONS:
                return finish('error', active_token.detail or str(exc), interrupt_reason=reason)
            if reason in _USER_INTERRUPT_REASONS or (reason is None and isinstance(exc, HumanOverrideInterrupt)):
                return finish('interrupted_by_user', active_token.detail or str(exc), interrupt_reason=reason)
            if not reason and advisor and advisor.progress and advisor.progress.is_set():
                return finish('stalled', 'No verified progress within the inactivity budget.', interrupt_reason='no_progress')
            if not reason and deadline is not None and time.perf_counter() >= deadline:
                return finish('stopped', 'Round input limit reached.', interrupt_reason='round_deadline')
            return finish('stopped', active_token.detail or str(exc) or 'Cancelled.', interrupt_reason=reason)
        finally:
            close_vision = getattr(self.vision_client, 'close', None)
            if callable(close_vision):
                close_vision()
            if hud_attached and hud is not None:
                self.service.remove_listener(hud)
                if reused_shared_hud:
                    hud.hide(token=active_token)
                else:
                    hud.hide()
            if self.hud is None and hud is not None and not reused_shared_hud:
                hud.close()
