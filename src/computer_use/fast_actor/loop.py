"""High-speed sliding-window closed loop for desktop visual execution."""
from __future__ import annotations

import json
import time
from typing import Any, Callable

from src.runtime_cancellation import CancellationRequested, raise_if_cancel_requested
from ..contracts import ComputerUseError
from ..frame_diff import mean_abs_diff
from ..human_guard import HumanInputGuard, HumanInterruptToken, HumanOverrideInterrupt
from ..overlay_hud import DesktopOverlayHud
from ..service import ComputerUseService
from .contracts import FastActorConfig, FastActorResult, SteeringQueue
from .vision_client import FastVisionClient


class FastDesktopActor:
    """Bounded fast-brain visual executor with constant-size context and instant human override."""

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
    ) -> FastActorResult:
        started = time.monotonic()
        deadline = started + max(5, self.config.timeout_sec)
        steering = steering_queue or SteeringQueue()
        active_steering: list[str] = []
        trace: list[str] = []
        steps_executed = 0
        llm_turns = 0
        stalled_count = 0
        last_observation: dict[str, Any] | None = None
        pending_roi: tuple[str, str, str] | None = None
        last_thumb: bytes | None = None

        hud = self.hud
        if hud is None and self.config.enable_hud:
            hud = DesktopOverlayHud()

        active_token = interrupt_token or HumanInterruptToken()
        hud_attached = False
        if hud is not None:
            hud_attached = hud.start(active_token, label=f'执行中: {goal[:28]}')
            if hud_attached:
                self.service.add_listener(hud)

        try:
            with self.human_guard.session(upstream_cancel, token=active_token) as (token, cancel):
                windows = self.service.call('list_windows', owner, {}, cancel)['windows']
                selected = _match_window(windows, window_hint)
                if selected is not None:
                    last_observation = self.service.call('get_window_state', owner, {
                        'window': selected,
                        'image_profile': self.config.image_profile,
                        'settle_mode': self.config.settle_mode,
                        'settle_ms': self.config.settle_ms,
                        'include_related': 'new_only',
                    }, cancel)
                    last_thumb = _observation_thumbnail(self.service, last_observation)
                    if on_frame_event is not None:
                        on_frame_event(last_observation)

                for turn in range(1, self.config.max_steps + 1):
                    raise_if_cancel_requested(cancel)
                    if time.monotonic() >= deadline:
                        return FastActorResult(
                            status='stopped',
                            summary='Desktop task reached time budget before completion.',
                            steps_executed=steps_executed,
                            llm_turns=llm_turns,
                            elapsed_ms=round((time.monotonic() - started) * 1000),
                            trace=trace,
                            final_observation=last_observation,
                        )

                    new_steers = steering.drain()
                    if new_steers:
                        active_steering.extend(new_steers)
                        trace.append(f'steer: {"; ".join(new_steers)}')
                        stalled_count = 0

                    images = _collect_turn_images(last_observation, pending_roi)
                    pending_roi = None
                    prompt_text = _build_turn_prompt(
                        goal=goal,
                        window_hint=window_hint,
                        steering=active_steering[-4:],
                        trace=trace[-8:],
                        windows=windows if last_observation is None else None,
                        observation=last_observation,
                        turn=turn,
                        max_steps=self.config.max_steps,
                    )

                    if hud_attached and hud is not None:
                        hud.update_status(f'思考下一步: {goal[:24]}', step=f'{turn}/{self.config.max_steps}')

                    llm_turns += 1
                    decision = self.vision_client.decide(
                        prompt_text=prompt_text,
                        images=images,
                        cancel=cancel,
                    )
                    raise_if_cancel_requested(cancel)

                    if hud_attached and hud is not None:
                        hud.update_status(decision.summary[:40], step=f'{turn}/{self.config.max_steps}')

                    if decision.kind == 'done':
                        trace.append(f'done: {decision.summary}')
                        return FastActorResult(
                            status='completed',
                            summary=decision.summary,
                            steps_executed=steps_executed,
                            llm_turns=llm_turns,
                            elapsed_ms=round((time.monotonic() - started) * 1000),
                            trace=trace,
                            final_observation=last_observation,
                        )

                    if decision.kind == 'blocked':
                        trace.append(f'blocked: {decision.summary}')
                        return FastActorResult(
                            status='blocked',
                            summary=decision.summary,
                            steps_executed=steps_executed,
                            llm_turns=llm_turns,
                            elapsed_ms=round((time.monotonic() - started) * 1000),
                            trace=trace,
                            final_observation=last_observation,
                        )

                    if decision.kind == 'needs_confirmation':
                        reason = decision.confirmation_reason or decision.summary
                        trace.append(f'needs_confirmation: {reason}')
                        return FastActorResult(
                            status='needs_confirmation',
                            summary=decision.summary,
                            confirmation_reason=reason,
                            steps_executed=steps_executed,
                            llm_turns=llm_turns,
                            elapsed_ms=round((time.monotonic() - started) * 1000),
                            trace=trace,
                            final_observation=last_observation,
                        )

                    if decision.kind == 'launch_app':
                        if not decision.app:
                            raise ComputerUseError('launch_app decision missing app identifier.')
                        self.service.call('launch_app', owner, {'app': decision.app}, cancel)
                        trace.append(f'launch_app({decision.app}): {decision.summary}')
                        windows = self.service.call('list_windows', owner, {}, cancel)['windows']
                        last_observation = None
                        continue

                    if decision.kind == 'select_window':
                        if decision.window_id is None:
                            raise ComputerUseError('select_window decision missing window_id.')
                        windows = self.service.call('list_windows', owner, {}, cancel)['windows']
                        target = next((w for w in windows if w['id'] == decision.window_id), None)
                        if target is None:
                            trace.append(f'select_window({decision.window_id}) not found')
                            last_observation = None
                            continue
                        last_observation = self.service.call('get_window_state', owner, {
                            'window': target,
                            'image_profile': self.config.image_profile,
                            'settle_mode': self.config.settle_mode,
                            'settle_ms': self.config.settle_ms,
                            'include_related': 'new_only',
                        }, cancel)
                        last_thumb = _observation_thumbnail(self.service, last_observation)
                        trace.append(f'select_window({target["id"]} {target.get("title", "")[:24]})')
                        if on_frame_event is not None:
                            on_frame_event(last_observation)
                        continue

                    if decision.kind == 'inspect_region':
                        if last_observation is None or decision.roi is None:
                            raise ComputerUseError('inspect_region requires an active observation and roi.')
                        roi_res = self.service.call('inspect_region', owner, {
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
                        continue

                    if decision.kind == 'act_sequence':
                        if last_observation is None or not decision.steps:
                            raise ComputerUseError('act_sequence requires an active observation and steps.')
                        result = self.service.call('act_sequence', owner, {
                            'window': last_observation['window'],
                            'observation_id': last_observation['observation_id'],
                            'steps': decision.steps,
                            'image_profile': self.config.image_profile,
                            'settle_mode': self.config.settle_mode,
                            'settle_ms': self.config.settle_ms,
                            'include_related': 'new_only',
                        }, cancel)
                        steps_executed += int(result.get('completed_steps', 0))
                        trace.append(
                            f'act_sequence({result.get("completed_steps")}/{result.get("total_steps")}): {decision.summary}'
                        )
                        if result.get('observation_available'):
                            new_thumb = _observation_thumbnail(self.service, result)
                            if last_thumb is not None and new_thumb is not None and mean_abs_diff(last_thumb, new_thumb) < 0.4:
                                stalled_count += 1
                            else:
                                stalled_count = 0
                            last_thumb = new_thumb
                            last_observation = result
                            if on_frame_event is not None:
                                on_frame_event(last_observation)
                            if stalled_count >= self.config.stalled_limit:
                                return FastActorResult(
                                    status='stalled',
                                    summary=f'UI showed no visual change across {stalled_count} consecutive actions.',
                                    steps_executed=steps_executed,
                                    llm_turns=llm_turns,
                                    elapsed_ms=round((time.monotonic() - started) * 1000),
                                    trace=trace,
                                    final_observation=last_observation,
                                )
                        else:
                            windows = self.service.call('list_windows', owner, {}, cancel)['windows']
                            last_observation = None

                return FastActorResult(
                    status='max_steps',
                    summary=f'Reached max_steps ({self.config.max_steps}) without visual confirmation of completion.',
                    steps_executed=steps_executed,
                    llm_turns=llm_turns,
                    elapsed_ms=round((time.monotonic() - started) * 1000),
                    trace=trace,
                    final_observation=last_observation,
                )
        except HumanOverrideInterrupt as exc:
            return FastActorResult(
                status='interrupted_by_user',
                summary=str(exc),
                interrupt_reason=exc.reason,
                steps_executed=steps_executed,
                llm_turns=llm_turns,
                elapsed_ms=round((time.monotonic() - started) * 1000),
                trace=trace,
                final_observation=last_observation,
            )
        except CancellationRequested as exc:
            if active_token.is_triggered:
                return FastActorResult(
                    status='interrupted_by_user',
                    summary=active_token.detail,
                    interrupt_reason=active_token.reason,
                    steps_executed=steps_executed,
                    llm_turns=llm_turns,
                    elapsed_ms=round((time.monotonic() - started) * 1000),
                    trace=trace,
                    final_observation=last_observation,
                )
            return FastActorResult(
                status='stopped',
                summary=str(exc) or 'Cancelled.',
                steps_executed=steps_executed,
                llm_turns=llm_turns,
                elapsed_ms=round((time.monotonic() - started) * 1000),
                trace=trace,
                final_observation=last_observation,
            )
        finally:
            if hud_attached and hud is not None:
                self.service.remove_listener(hud)
                hud.hide()
                if self.hud is None:
                    hud.close()


def _match_window(windows: list[dict[str, Any]], hint: str) -> dict[str, Any] | None:
    hint_clean = (hint or '').strip().lower()
    if hint_clean:
        for w in windows:
            title = str(w.get('title') or '').lower()
            app = str(w.get('app') or '').lower()
            if hint_clean in title or hint_clean in app:
                return w
    return next((w for w in windows if w.get('is_foreground') and w.get('title')), None)


def _observation_thumbnail(service: ComputerUseService, state: dict[str, Any]) -> bytes | None:
    obs_id = state.get('observation_id')
    if not obs_id:
        return None
    obs = service.observations.get(obs_id)
    return obs.thumbnail if obs is not None else None


def _collect_turn_images(
    observation: dict[str, Any] | None,
    pending_roi: tuple[str, str, str] | None,
) -> list[tuple[str, str, str]]:
    images: list[tuple[str, str, str]] = []
    if observation is not None:
        for shot in (observation.get('screenshots') or [])[:2]:
            label = (
                f"Window {shot['window']['id']} ({shot['window'].get('title', '')}) "
                f"image={shot['width']}x{shot['height']} window={shot.get('window_width', shot['width'])}x"
                f"{shot.get('window_height', shot['height'])} coord_space={shot.get('coordinate_space', 'image_pixels')}"
            )
            images.append((label, shot['mime_type'], shot['base64_image']))
    if pending_roi is not None:
        images.append(pending_roi)
    return images


def _build_turn_prompt(
    *,
    goal: str,
    window_hint: str,
    steering: list[str],
    trace: list[str],
    windows: list[dict[str, Any]] | None,
    observation: dict[str, Any] | None,
    turn: int,
    max_steps: int,
) -> str:
    lines = [f'Goal: {goal}', f'Turn: {turn}/{max_steps}']
    if window_hint:
        lines.append(f'Window hint: {window_hint}')
    if steering:
        lines.append('LIVE USER STEERING (highest priority): ' + ' | '.join(steering))
    if trace:
        lines.append('Recent steps:\n' + '\n'.join(f'- {item}' for item in trace))
    if observation is not None:
        w = observation['window']
        lines.append(
            f"Active window: id={w['id']} title={w.get('title', '')!r} "
            f"image={observation.get('width')}x{observation.get('height')} "
            f"window={observation.get('window_width')}x{observation.get('window_height')} "
            f"settled_by={observation.get('settled_by')}"
        )
    elif windows is not None:
        compact = [{'id': w['id'], 'title': w.get('title', ''), 'fg': w.get('is_foreground', False)}
                   for w in windows[:25] if w.get('title')]
        lines.append('Visible windows (choose select_window or launch_app): ' + json.dumps(compact, ensure_ascii=False))
    return '\n'.join(lines)
