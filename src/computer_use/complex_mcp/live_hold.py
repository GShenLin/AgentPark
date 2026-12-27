"""Live-policy round holding with stuck-obstacle early wakeup and resilient foreground capture."""
from __future__ import annotations

import time
from typing import Any, Callable

from src.computer_use_settings import ComputerUseSettings
from ..contracts import ComputerUseError
from ..realtime.contracts import LivePolicy
from ..realtime.flight_recorder import FlightRecorder
from ..realtime.frame_metrics import downsample_gray, estimate_camera_and_world_shift
from .event_handoff import is_combat_hud_present, trigger_combat_handoff_if_needed, trigger_prompt_handoff
from .local_nav import choose_clearance_side, execute_obstacle_slide
from .nav_ruler import estimate_forward_expansion
from .semantic_lane import SemanticLanePilot
from .task_state import ComplexTask


def capture_window_frame_resilient(
    service: Any,
    owner: str,
    win: dict[str, Any],
    cfg: ComputerUseSettings,
    resolve_window: Callable[[str], dict[str, Any]],
    cancel: Any = None,
) -> tuple[dict[str, Any], dict[str, Any], str, str, tuple[int, int]]:
    """Capture a window screenshot, automatically re-activating the target window once if focus drifted."""
    target = dict(win)
    for attempt in range(2):
        try:
            state = service.call(
                'get_window_state',
                owner,
                {
                    'window': target, 'include_screenshot': True, 'include_text': False,
                    'include_related': False, 'capture_mode': 'window',
                    'settle_mode': 'none', 'settle_ms': 0, 'image_profile': cfg.mcp.default_image_profile,
                },
                None,
            )
            shots = state.get('screenshots') or []
            first = shots[0] if shots else {}
            b64 = str(first.get('base64_image') or first.get('data') or '')
            mime = str(first.get('mime_type') or 'image/jpeg')
            size = (
                int(state.get('width') or first.get('width') or 0),
                int(state.get('height') or first.get('height') or 0),
            )
            return target, state, b64, mime, size
        except ComputerUseError:
            if attempt >= 1:
                raise
            target = resolve_window(str(target.get('title') or ''))
            if not target.get('is_foreground'):
                service.call('activate_window', owner, {'window': target}, cancel)
                target = resolve_window(str(target.get('title') or ''))
    raise ComputerUseError('Failed to capture target window.')


def hold_live_policy_round(
    task: ComplexTask,
    *,
    live_session: Any,
    flight: FlightRecorder | None,
    policy: LivePolicy,
    probe_rois: dict[str, Any] | None,
    hold_sec: float,
    last_seq: int,
    lease: Any = None,
    stop_on_prompt: bool = False,
    prompt_roi: Any = None,
    on_wait_stance: str = 'keep',
    approach_target: list[float] | None = None,
    auto_avoid: bool = False,
    calibrator: Any = None,
    stop_bar_rois: dict[str, Any] | None = None,
    armed_combat_policy: LivePolicy | None = None,
    on_prompt_key: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Apply a LivePolicy and wait until deadline, operator wakeup, stop, stuck-obstacle, or interact-prompt detection."""
    is_locomotion = bool(policy.move) and not policy.repeat
    watch_prompt = bool(stop_on_prompt) and is_locomotion
    move_dur = (policy.move_ms / 1000.0) if policy.move_ms else hold_sec
    cam_dur = (policy.camera_ms / 1000.0) if (policy.camera_dx or policy.camera_dy) else 0.0
    turn_then_move = is_locomotion and cam_dur > 0 and (abs(policy.camera_dx) >= 60 or abs(policy.camera_dy) >= 60)
    move_offset = (cam_dur + 0.08) if turn_then_move else 0.0
    total_move_dur = move_offset + move_dur
    opening_dur = max(((a.at_ms + a.duration_ms) for a in policy.opening_actions), default=0) / 1000.0
    actions_dur = max(((a.at_ms + a.duration_ms) for a in policy.actions), default=0) / 1000.0 if not policy.repeat else 0.0
    cam_grace = max(0.35, move_offset + 0.35) if turn_then_move else (max(0.35, cam_dur + 0.20) if cam_dur > 0 else 0.35)
    # Trim dead idle wait after pure finite camera/locomotion/interact moves finish so 3D navigation reviews faster,
    # while ensuring explicit move_ms sprints are never cut short.
    if not policy.repeat:
        if not policy.move and (cam_dur > 0 or opening_dur > 0 or actions_dur > 0):
            hold_sec = min(float(hold_sec), max(0.55, max(cam_dur, opening_dur, actions_dur) + 0.35))
        elif policy.move and policy.move_ms is not None:
            needed = max(0.75, max(total_move_dur, cam_dur, opening_dur, actions_dur) + 0.35)
            hold_sec = needed if needed > float(hold_sec) else min(float(hold_sec), needed)
    if flight is not None:
        reset_kwargs: dict[str, Any] = {
            'monitor_move': is_locomotion,
            'monitor_forward': is_locomotion and ('w' in policy.move),
            'move_duration_sec': total_move_dur,
            'grace_sec': cam_grace,
        }
        if watch_prompt:
            reset_kwargs['monitor_prompt'] = True
            reset_kwargs['prompt_roi'] = prompt_roi
        # Preserve explicit probe_rois={} so Coach can clear stale combat ROIs when leaving combat.
        flight.reset_round(probe_rois, **reset_kwargs)
        pre_frame = getattr(live_session, 'latest_frame', lambda: None)()
        if pre_frame is not None and hasattr(flight, 'capture_boundary_frame'):
            flight.capture_boundary_frame(pre_frame, as_start=True)
    else:
        pre_frame = None
    pre_thumb = downsample_gray(pre_frame.pixels) if (pre_frame is not None) else None
    move_start_thumb = pre_thumb
    turn_sample_at = (time.monotonic() + cam_dur + 0.065) if (turn_then_move and pre_thumb is not None) else None
    turn_only_pan_pct: float | None = None
    turn_only_tilt_pct: float | None = None
    pilot: SemanticLanePilot | None = None
    has_live_frames = callable(getattr(live_session, 'latest_frame', None))
    if has_live_frames and is_locomotion and ('w' in policy.move) and not watch_prompt:
        if approach_target is not None and len(approach_target) == 2:
            hint_xy = (0.5, float(approach_target[1])) if turn_then_move else (float(approach_target[0]), float(approach_target[1]))
            pilot = SemanticLanePilot(hint_xy)
        elif auto_avoid and total_move_dur >= 0.75:
            pilot = SemanticLanePilot((0.5, 0.45))
    can_auto_avoid = bool(auto_avoid) and has_live_frames and is_locomotion and ('w' in policy.move) and not watch_prompt
    auto_slides: list[dict[str, Any]] = []
    last_slide_side = ''
    cpx_now = float(getattr(calibrator, 'counts_per_screen_x', 620.0)) if calibrator is not None else 620.0
    cp360_now = float(getattr(calibrator, 'counts_per_360', 2100.0)) if calibrator is not None else 2100.0

    live_session.apply_policy(policy)
    started = time.monotonic()
    deadline = started + float(hold_sec)
    if turn_sample_at is not None:
        turn_sample_at = started + cam_dur + 0.065
    next_poll = started + 0.45
    next_depth = started + (move_offset + 0.22)
    interrupted_by = ''

    has_auto_heal = any(r.trigger == 'bar_below' for r in (policy.reflexes or ()))
    hud_at_start = is_combat_hud_present(
        pre_frame.pixels if pre_frame is not None else None, flight=flight, stop_bar_rois=stop_bar_rois
    )
    while time.monotonic() < deadline and not task.stop_event.is_set() and not task.wake_event.is_set():
        now_loop = time.monotonic()
        if turn_sample_at is not None and now_loop >= turn_sample_at:
            turn_sample_at = None
            mid_frame = getattr(live_session, 'latest_frame', lambda: None)()
            if mid_frame is not None and pre_thumb is not None:
                mid_thumb = downsample_gray(mid_frame.pixels)
                move_start_thumb = mid_thumb
                turn_only_pan_pct, turn_only_tilt_pct, _ = estimate_camera_and_world_shift(pre_thumb, mid_thumb)
        if pilot is not None and turn_sample_at is None and now_loop >= next_depth:
            next_depth = now_loop + 0.14
            tf = getattr(live_session, 'latest_frame', lambda: None)()
            if tf is not None:
                steer_dx = pilot.step(tf.pixels, counts_per_screen_x=cpx_now, counts_per_360=cp360_now)
                if steer_dx != 0:
                    nudge_fn = getattr(live_session, 'nudge_camera', None)
                    if callable(nudge_fn):
                        nudge_fn(steer_dx, 0, 120)
                    else:
                        rem_ms = max(120, int(round((deadline - now_loop) * 1000.0)))
                        live_session.apply_policy(
                            LivePolicy(
                                move=list(policy.move), move_ms=min(4000, rem_ms),
                                camera_dx=steer_dx, camera_dy=0, camera_ms=120,
                                keep_reflexes=True, keep_modes=True,
                            )
                        )
        if lease is not None:
            still_owner, _ = lease.check_owner()
            if not still_owner:
                live_session.apply_policy(LivePolicy())
                interrupted_by = 'lease_preempted'
                break
        if watch_prompt and flight is not None and getattr(flight, 'is_prompt_detected', lambda: False)():
            interrupted_by = trigger_prompt_handoff(task, live_session=live_session, on_prompt_key=on_prompt_key)
            break
        if is_locomotion and stop_bar_rois and armed_combat_policy is not None:
            cf_hud = getattr(live_session, 'latest_frame', lambda: None)()
            fired, handoff_reason = trigger_combat_handoff_if_needed(
                task, frame_pixels=cf_hud.pixels if cf_hud is not None else None,
                live_session=live_session, flight=flight, stop_bar_rois=stop_bar_rois,
                armed_combat_policy=armed_combat_policy, hud_present_at_start=hud_at_start,
            )
            if fired:
                interrupted_by = handoff_reason
                break
        if flight is not None and flight.is_stuck():
            if can_auto_avoid and len(auto_slides) < 2 and (deadline - now_loop) > 0.55:
                sf = getattr(live_session, 'latest_frame', lambda: None)()
                side = choose_clearance_side(sf.pixels, prefer_alt=last_slide_side) if sf is not None else ('a' if last_slide_side == 'd' else 'd')
                last_slide_side = side
                slide_info = execute_obstacle_slide(
                    task, live_session=live_session, flight=flight,
                    base_policy=policy, counts_per_360=cp360_now, slide_side=side,
                    attempt=len(auto_slides) + 1,
                )
                auto_slides.append(slide_info)
                if slide_info.get('resumed'):
                    continue
            # Immediately stop grinding into the wall/obstacle and wake Coach!
            live_session.apply_policy(LivePolicy(keep_reflexes=True, keep_modes=True))
            interrupted_by = 'stuck_obstacle'
            break
        if flight is not None:
            danger_now = getattr(flight, 'danger_reason', lambda: '')()
            if danger_now:
                # When 60Hz bar_below auto-heal is active, let it execute smoothly unless HP hits critical (<= 0.28).
                allow_wakeup = not has_auto_heal
                if has_auto_heal and '->' in danger_now:
                    try:
                        cur_v = float(danger_now.rsplit('->', 1)[1].rstrip(')'))
                        allow_wakeup = cur_v <= 0.28
                    except ValueError:
                        allow_wakeup = True
                if allow_wakeup:
                    if on_wait_stance in ('brake', 'defensive'):
                        live_session.apply_policy(
                            LivePolicy(move=[], actions=[], repeat=False, keep_reflexes=True, keep_modes=True)
                        )
                    interrupted_by = 'player_hp_danger'
                    break
        step_sleep = 0.025 if (watch_prompt or turn_sample_at is not None) else 0.15
        task.wake_event.wait(timeout=min(step_sleep, max(0.015, deadline - time.monotonic())))
        if task.stop_event.is_set() or task.wake_event.is_set():
            interrupted_by = 'operator_wake' if task.wake_event.is_set() else 'stopped'
            break
        if time.monotonic() >= next_poll:
            next_poll = time.monotonic() + 0.45
            try:
                view = live_session.wait_for_frame(after_seq=last_seq, timeout_sec=0.35)
                last_seq = view.seq
                if flight is not None:
                    flight.record_summary(view.input_summary)
                    t_sum, _ = flight.snapshot()
                else:
                    t_sum = {}
                with task.state_cond:
                    task.latest_b64 = view.b64_data
                    task.latest_mime = view.mime_type
                    task.latest_size = (view.width, view.height)
                    task.active_mode = view.input_summary.active_mode
                    task.telemetry_summary = t_sum
                    task.state_cond.notify_all()
            except ComputerUseError:
                pass

    if not interrupted_by and on_wait_stance in ('brake', 'defensive'):
        live_session.apply_policy(LivePolicy(move=[], actions=[], repeat=False, keep_reflexes=True, keep_modes=True))

    elapsed_s = round(time.monotonic() - started, 2)
    end_frame = getattr(live_session, 'latest_frame', lambda: None)()
    if flight is not None and hasattr(flight, 'capture_boundary_frame') and end_frame is not None:
        flight.capture_boundary_frame(end_frame, as_start=False)
    t_final: dict[str, Any] = flight.snapshot()[0] if flight is not None else {}
    cum_flow = float(t_final.get('forward_flow', 0.0))
    forward_flow = cum_flow
    if forward_flow <= 0.0 and is_locomotion and 'w' in policy.move and move_start_thumb is not None and end_frame is not None:
        end_thumb = downsample_gray(end_frame.pixels)
        forward_flow = estimate_forward_expansion(move_start_thumb, end_thumb)
    tilt_pct = float(t_final.get('tilt_shift_pct', 0.0))
    danger_msg = str(t_final.get('danger_reason') or '')
    feedback: dict[str, Any] = {
        'route': 'live_policy',
        'elapsed_sec': elapsed_s,
        'move_actual_sec': round(max(0.0, elapsed_s - move_offset), 2),
        'move': list(policy.move),
        'move_ms': policy.move_ms,
        'camera_dx_dy': [policy.camera_dx, policy.camera_dy],
        'opening_actions': [a.control for a in policy.opening_actions],
        'actions': [a.control for a in policy.actions],
        'repeat': policy.repeat,
        'avg_motion': t_final.get('avg_motion', 0.0),
        'pan_shift_pct': t_final.get('pan_shift_pct', 0.0),
        'tilt_shift_pct': tilt_pct,
        'world_shift': t_final.get('world_shift', 0.0),
        'forward_flow': forward_flow,
        'stuck': bool(t_final.get('stuck', False)),
        'prompt_detected': bool(t_final.get('prompt_detected', False)),
    }
    if abs(policy.camera_dy) >= 25 and abs(tilt_pct) <= 3.0:
        if policy.camera_dy < 0:
            feedback['pitch_warning'] = (
                f'VERTICAL GIMBAL PINNED: camera_dy={policy.camera_dy} produced {tilt_pct}% tilt! '
                'Camera is already pinned at the UPPER (sky/ceiling) pitch limit — reverse to camera_dy=+55 to look down.'
            )
        else:
            feedback['pitch_warning'] = (
                f'VERTICAL GIMBAL PINNED: camera_dy={policy.camera_dy} produced {tilt_pct}% tilt! '
                'Camera is already pinned at the LOWER (floor) pitch limit — reverse to camera_dy=-55 to look up.'
            )
    if interrupted_by:
        feedback['interrupted_by'] = interrupted_by
    if danger_msg:
        feedback['danger_reason'] = danger_msg
    if turn_only_pan_pct is not None and turn_only_tilt_pct is not None:
        feedback['turn_only_pan_pct'] = turn_only_pan_pct
        feedback['turn_only_tilt_pct'] = turn_only_tilt_pct
    if pilot is not None and pilot.frames > 0:
        feedback['semantic_lane'] = pilot.summary()
    if auto_slides:
        feedback['auto_slides'] = [s.get('side') for s in auto_slides]
    return last_seq, feedback


def finalize_live_round_feedback(
    *,
    resolved_policy: LivePolicy,
    cam_meta: dict[str, Any] | None,
    calibrator: Any,
    feedback: dict[str, Any],
    turn_only_rounds: int,
    stagnant_rounds: int,
    requested_steps: float | None = None,
) -> tuple[int, int, str]:
    """Update online camera/movement rulers and turn/stagnation counters; returns (turn_only, stagnant, stall_diagnosis)."""
    has_turn_sample = 'turn_only_pan_pct' in feedback and 'turn_only_tilt_pct' in feedback
    calibrator.observe_round(
        camera_dx=resolved_policy.camera_dx,
        camera_dy=resolved_policy.camera_dy,
        pan_shift_pct=float(feedback['turn_only_pan_pct'] if has_turn_sample else feedback.get('pan_shift_pct', 0.0)),
        tilt_shift_pct=float(feedback['turn_only_tilt_pct'] if has_turn_sample else feedback.get('tilt_shift_pct', 0.0)),
        stuck=bool(feedback.get('stuck', False)) and not has_turn_sample,
        moved=False if has_turn_sample else bool(resolved_policy.move),
    )
    if hasattr(calibrator, 'observe_move_round') and resolved_policy.move and not resolved_policy.repeat:
        move_dur_s = min(
            float(feedback.get('move_actual_sec') or feedback.get('elapsed_sec') or 0.0),
            (resolved_policy.move_ms / 1000.0) if resolved_policy.move_ms else 99.0,
        )
        odo = calibrator.observe_move_round(
            move=list(resolved_policy.move),
            move_dur_sec=move_dur_s,
            forward_flow=float(feedback.get('forward_flow', 0.0)),
            world_shift=float(feedback.get('world_shift', 0.0)),
            stuck=bool(feedback.get('stuck', False)),
            requested_steps=requested_steps,
            abs_pan_pct=abs(float(feedback.get('pan_shift_pct', 0.0))),
            abs_tilt_pct=abs(float(feedback.get('tilt_shift_pct', 0.0))),
        )
        if odo is not None:
            feedback['move_odometry'] = odo
    feedback['camera_cal'] = calibrator.telemetry()
    if cam_meta is not None:
        feedback['resolved_rulers'] = cam_meta

    non_cam_opening = [a for a in resolved_policy.opening_actions if a.control != 'mouse_middle']
    is_turn_only = (
        not resolved_policy.move
        and not resolved_policy.actions
        and not non_cam_opening
        and not resolved_policy.modes
        and bool(resolved_policy.camera_dx or resolved_policy.camera_dy)
    )
    if is_turn_only:
        turn_only_rounds += 1
        if turn_only_rounds >= 2:
            feedback['turn_only_rounds'] = turn_only_rounds
            feedback['warning'] = (
                f'Turn-only stall ({turn_only_rounds} straight rounds without walking)! '
                'STOP micro-centering camera — WALK (w/a/d/s) through the visible opening now!'
            )
    else:
        turn_only_rounds = 0

    stall_diagnosis = ''
    if resolved_policy.move and not resolved_policy.repeat:
        ws = float(feedback.get('world_shift', 0.0))
        ps = abs(float(feedback.get('pan_shift_pct', 0.0)))
        if feedback.get('stuck') or (ws < 0.032 and ps < 25.0):
            stagnant_rounds += 1
        else:
            stagnant_rounds = 0
        if stagnant_rounds > 0:
            feedback['stagnant_rounds'] = stagnant_rounds
        if stagnant_rounds >= 2:
            feedback['warning'] = (
                f'Corner/obstacle stall ({stagnant_rounds} straight rounds without progress)! '
                'Back out or turn 135-160 deg toward open floor instead of repeating micro-steps.'
            )
        if stagnant_rounds >= 6:
            stall_diagnosis = (
                f'Navigation stalled for {stagnant_rounds} consecutive rounds in a corner/obstacle loop. '
                'Paused early for operator guidance or goal update.'
            )
    elif abs(float(feedback.get('pan_shift_pct', 0.0))) >= 25.0 or resolved_policy.repeat:
        stagnant_rounds = 0
    return turn_only_rounds, stagnant_rounds, stall_diagnosis
