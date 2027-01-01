"""Streamlined real-time visual gameplay loop over LiveGameSession."""
from __future__ import annotations

from collections import deque
import json
from time import perf_counter
from typing import TYPE_CHECKING, Any, Callable

from src.providers.provider_errors import ProviderTransportError
from src.runtime_cancellation import CancellationRequested, sleep_with_cancel
from ..contracts import ComputerUseError
from ..human_guard import HumanInterruptToken
from ..realtime.contracts import LIVE_ALL_CONTROLS, LIVE_KEYS, LIVE_MOUSE_BUTTONS, LivePolicy
from ..service import ComputerUseService

if TYPE_CHECKING:
    from ..realtime.session import CapturedView
from .contracts import (
    FastActorConfig,
    FastActorResult,
    FastActorTurnTiming,
    FastVisionClient,
    SteeringQueue,
)
from .turn_control import RunCancellation, elapsed_ms
from .vision_response import VisualRequestError, VisualResponseError, VisualStreamError

_MAX_CONSECUTIVE_MODEL_ERRORS = 4


def _match_game_window(windows: list[dict[str, Any]], hint: str) -> dict[str, Any]:
    if hint:
        needle = hint.strip().lower()
        for win in windows:
            title = str(win.get('title') or '').lower()
            app = str(win.get('app') or '').lower()
            if needle in title or needle in app:
                return win
        raise ComputerUseError(f'No visible window matched window_hint={hint!r}.')
    for win in windows:
        if win.get('is_foreground'):
            return win
    raise ComputerUseError('No foreground game window found; specify window_hint.')


_LIVE_CONTROL_GROUPS: dict[str, tuple[str, ...]] = {
    'all': LIVE_ALL_CONTROLS,
    'keyboard': LIVE_KEYS,
    'mouse': (*LIVE_MOUSE_BUTTONS, 'move_relative'),
}
_LIVE_CONTROL_ALIASES: dict[str, str] = {
    'escape': 'esc',
    'return': 'enter',
    'control': 'ctrl',
    'lmb': 'mouse_left',
    'left_click': 'mouse_left',
    'rmb': 'mouse_right',
    'right_click': 'mouse_right',
    'mmb': 'mouse_middle',
    'middle_click': 'mouse_middle',
}


def resolve_live_controls(controls: Any) -> tuple[str, ...]:
    if controls is None:
        return LIVE_ALL_CONTROLS
    if isinstance(controls, str):
        key = controls.strip().lower()
        if key in _LIVE_CONTROL_GROUPS:
            return _LIVE_CONTROL_GROUPS[key]
        controls = [controls]
    if not isinstance(controls, (list, tuple)) or not controls:
        raise ComputerUseError('controls must be "all", "keyboard", "mouse", or a non-empty list of valid game controls.')
    allowed_set = set(LIVE_ALL_CONTROLS)
    clean: list[str] = []
    for raw in controls:
        if not isinstance(raw, str):
            raise ComputerUseError(f'Unsupported live control: {raw!r}.')
        key = raw.strip().lower()
        if key in _LIVE_CONTROL_GROUPS:
            for item in _LIVE_CONTROL_GROUPS[key]:
                if item not in clean:
                    clean.append(item)
            continue
        mapped = _LIVE_CONTROL_ALIASES.get(key, key)
        if mapped not in allowed_set:
            raise ComputerUseError(
                f'Unsupported live control: {raw!r}. Valid values: "all", "keyboard", "mouse", or keys in {list(LIVE_ALL_CONTROLS)}.'
            )
        if mapped not in clean:
            clean.append(mapped)
    return tuple(clean)


def _format_live_prompt(
    *,
    goal: str,
    steering: list[str],
    view: CapturedView,
    prev_view: CapturedView | None,
    controls: tuple[str, ...],
    history: deque[str],
    turn: int,
    retry_note: str,
) -> str:
    lines = [
        f'Goal: {goal}',
        f'Turn: {turn} | Viewport: {view.width}x{view.height} | Frame seq={view.seq} t={view.at_ms}ms',
        f'Authorized controls: {", ".join(controls)}',
    ]
    if prev_view is not None:
        lines.append(f'Delta since previous frame: {max(0, view.at_ms - prev_view.at_ms)}ms')
    if steering:
        lines.append('User steering: ' + ' ; '.join(steering[-4:]))
    lines.append('Inputs sent since last frame: ' + json.dumps(view.input_summary.to_brief(), ensure_ascii=False))
    if history:
        lines.append('Recent turns:')
        lines.extend(f'  - {item}' for item in history)
    if retry_note:
        lines.append(f'Note: {retry_note}')
    return '\n'.join(lines)


def run_live_session(
    *,
    service: ComputerUseService,
    client: FastVisionClient,
    config: FastActorConfig,
    owner: str,
    goal: str,
    window_hint: str,
    controls: tuple[str, ...],
    run: RunCancellation,
    token: HumanInterruptToken,
    steering: SteeringQueue,
    on_frame_event: Callable[[dict[str, Any]], None] | None = None,
    on_turn_log: Callable[[dict[str, Any]], None] | None = None,
) -> FastActorResult:
    started = perf_counter()
    windows = service.call('list_windows', owner, {}, run)['windows']
    target = _match_game_window(windows, window_hint)
    if not target.get('is_foreground'):
        service.call('activate_window', owner, {'window': target}, run)
        sleep_with_cancel(0.15, run)
        windows = service.call('list_windows', owner, {}, run)['windows']
        target = _match_game_window(windows, window_hint)

    obs_state = service.call(
        'get_window_state',
        owner,
        {
            'window': target,
            'include_screenshot': True,
            'include_text': False,
            'include_related': False,
            'capture_mode': 'window',
            'settle_mode': 'none',
            'settle_ms': 0,
            'image_profile': 'fast',
        },
        run,
    )
    window, obs = service.actor_reference(owner, obs_state, run)

    active_steering: list[str] = []
    history: deque[str] = deque(maxlen=6)
    trace: list[str] = []
    timings: list[FastActorTurnTiming] = []
    prev_view: CapturedView | None = None
    last_view: CapturedView | None = None
    last_policy_at = 0.0
    next_review_ms = config.live_review_interval_ms
    llm_turns = 0
    policies_applied = 0
    consecutive_errors = 0
    retry_note = ''
    limit = config.max_steps if config.max_steps is not None else float('inf')

    def _final_obs(view: CapturedView | None) -> dict[str, Any]:
        if view is None:
            return obs_state
        return {
            'window': window,
            'screenshots': [{
                'mime_type': view.mime_type,
                'data': view.b64_data,
                'width': view.width,
                'height': view.height,
                'seq': view.seq,
            }],
        }

    from ..realtime.session import LiveGameSession

    with LiveGameSession(
        service.backend,
        window,
        obs,
        frozenset(controls),
        run,
        pause_token=token,
    ) as session:
        turn = 0
        while turn < limit:
            run.check()
            token.wait_if_paused(run)
            _, new_steers = steering.drain_with_revision()
            if new_steers:
                active_steering.extend(new_steers)

            # Respect target review pacing without adding artificial delay if inference already took longer.
            if last_policy_at > 0.0:
                min_wait = max(config.live_review_interval_ms, next_review_ms) / 1000.0
                remaining = (last_policy_at + min_wait) - perf_counter()
                if remaining > 0.01:
                    sleep_with_cancel(remaining, run)

            turn += 1
            turn_started = perf_counter()
            timing = FastActorTurnTiming(turn=turn)
            timings.append(timing)

            obs_t0 = perf_counter()
            view = session.wait_for_frame(after_seq=last_view.seq if last_view else 0, timeout_sec=3.0)
            timing.observation_ms = elapsed_ms(obs_t0)
            last_view = view

            images: list[tuple[str, str, str]] = []
            if prev_view is not None:
                images.append((f'previous_frame (seq={prev_view.seq}, t={prev_view.at_ms}ms)', prev_view.mime_type, prev_view.b64_data))
            images.append((f'current_frame (seq={view.seq}, t={view.at_ms}ms)', view.mime_type, view.b64_data))

            prompt = _format_live_prompt(
                goal=goal,
                steering=active_steering,
                view=view,
                prev_view=prev_view,
                controls=controls,
                history=history,
                turn=turn,
                retry_note=retry_note,
            )
            retry_note = ''

            dec_t0 = perf_counter()
            llm_turns += 1
            try:
                decision = client.decide_live(
                    prompt_text=prompt,
                    images=images,
                    controls=controls,
                    cancel=run,
                )
                consecutive_errors = 0
            except CancellationRequested:
                raise
            except (VisualResponseError, VisualStreamError, ProviderTransportError) as exc:
                timing.decision_ms = elapsed_ms(dec_t0)
                timing.total_ms = elapsed_ms(turn_started)
                consecutive_errors += 1
                trace.append(f'turn {turn}: model_error ({exc})')
                if consecutive_errors >= _MAX_CONSECUTIVE_MODEL_ERRORS:
                    return FastActorResult(
                        status='error',
                        summary=f'Live vision failed repeatedly: {exc}',
                        steps_executed=policies_applied,
                        llm_turns=llm_turns,
                        elapsed_ms=elapsed_ms(started),
                        trace=trace,
                        final_observation=_final_obs(last_view),
                        turn_timings=timings,
                    )
                retry_note = f'Previous response error: {exc}. Return valid LiveDecision JSON.'
                prev_view = view
                continue
            except VisualRequestError as exc:
                timing.decision_ms = elapsed_ms(dec_t0)
                timing.total_ms = elapsed_ms(turn_started)
                trace.append(f'turn {turn}: request_error ({exc})')
                return FastActorResult(
                    status='error',
                    summary=str(exc),
                    steps_executed=policies_applied,
                    llm_turns=llm_turns,
                    elapsed_ms=elapsed_ms(started),
                    trace=trace,
                    final_observation=_final_obs(last_view),
                    turn_timings=timings,
                )
            timing.decision_ms = elapsed_ms(dec_t0)

            if on_turn_log is not None:
                on_turn_log({
                    'turn': turn,
                    'seq': view.seq,
                    'at_ms': view.at_ms,
                    'decision_ms': timing.decision_ms,
                    'kind': decision.kind,
                    'summary': decision.summary,
                    'policy': decision.policy.model_dump() if decision.policy else None,
                    'inputs': view.input_summary.to_brief(),
                })

            if decision.kind == 'act' and decision.policy is not None:
                exec_t0 = perf_counter()
                session.apply_policy(decision.policy)
                timing.execute_ms = elapsed_ms(exec_t0)
                timing.total_ms = elapsed_ms(turn_started)
                policies_applied += 1
                last_policy_at = perf_counter()
                next_review_ms = decision.policy.review_after_ms
                actions_brief = [a.control for a in decision.policy.actions]
                entry = (
                    f'T{turn}: {decision.summary} | move={decision.policy.move} '
                    f'cam=({decision.policy.camera_dx},{decision.policy.camera_dy}) '
                    f'act={actions_brief} rep={decision.policy.repeat}'
                )
                history.append(entry)
                trace.append(entry)
                prev_view = view
                if on_frame_event is not None:
                    on_frame_event(_final_obs(view))
                continue

            if decision.kind == 'done':
                # Pause combat inputs and verify independently on a fresh frame.
                session.apply_policy(LivePolicy())
                sleep_with_cancel(0.45, run)
                verify_view = session.wait_for_frame(after_seq=view.seq, timeout_sec=2.0)
                last_view = verify_view
                verify_images = [
                    (f'claim_frame (seq={view.seq})', view.mime_type, view.b64_data),
                    (f'verify_frame (seq={verify_view.seq})', verify_view.mime_type, verify_view.b64_data),
                ]
                check = client.verify_goal(
                    goal=goal,
                    claim=f'{decision.summary} ({decision.goal_evidence})',
                    image=verify_images,
                    cancel=run,
                )
                timing.total_ms = elapsed_ms(turn_started)
                if check.achieved:
                    trace.append(f'T{turn}: VERIFIED DONE - {check.reason}')
                    return FastActorResult(
                        status='completed',
                        summary=f'{decision.summary} (Verified: {check.reason})',
                        steps_executed=policies_applied,
                        llm_turns=llm_turns,
                        elapsed_ms=elapsed_ms(started),
                        trace=trace,
                        final_observation=_final_obs(verify_view),
                        turn_timings=timings,
                        live_stats={'policies_applied': policies_applied, 'verified': True},
                    )
                retry_note = f'Goal verifier rejected completion: {check.reason}. Continue fighting/acting!'
                history.append(f'T{turn}: done rejected -> {check.reason}')
                trace.append(f'T{turn}: done rejected ({check.reason})')
                prev_view = verify_view
                last_policy_at = 0.0
                continue

            timing.total_ms = elapsed_ms(turn_started)
            if decision.kind == 'needs_confirmation':
                return FastActorResult(
                    status='needs_confirmation',
                    summary=decision.summary,
                    steps_executed=policies_applied,
                    llm_turns=llm_turns,
                    elapsed_ms=elapsed_ms(started),
                    trace=trace,
                    final_observation=_final_obs(last_view),
                    confirmation_reason=decision.summary,
                    turn_timings=timings,
                )

            return FastActorResult(
                status='blocked',
                summary=decision.summary,
                steps_executed=policies_applied,
                llm_turns=llm_turns,
                elapsed_ms=elapsed_ms(started),
                trace=trace,
                final_observation=_final_obs(last_view),
                turn_timings=timings,
            )

    return FastActorResult(
        status='stopped',
        summary=f'Reached live decision budget ({config.max_steps}).',
        steps_executed=policies_applied,
        llm_turns=llm_turns,
        elapsed_ms=elapsed_ms(started),
        trace=trace,
        final_observation=_final_obs(last_view),
        turn_timings=timings,
        live_stats={'policies_applied': policies_applied, 'verified': False},
    )
