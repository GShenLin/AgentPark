"""Background round executor orchestrating Coach, 60Hz LiveGameSession, FlightRecorder, and FastDesktopActor."""
from __future__ import annotations

import time
from typing import Any, Callable

from src.computer_use_settings import ComputerUseSettings
from src.providers.provider_errors import ProviderTransportError
from src.runtime_cancellation import CancellationRequested
from ..contracts import ComputerUseError
from ..fast_actor.vision_response import VisualRequestError, VisualResponseError, VisualStreamError
from ..mcp.recorder import AsyncMp4Recorder
from ..realtime.contracts import LivePolicy
from ..realtime.flight_recorder import FlightKeyframe, FlightRecorder
from .camera_calibration import CameraCalibrator
from .live_hold import capture_window_frame_resilient, finalize_live_round_feedback, hold_live_policy_round
from .nav_ruler import calibrate_360_ruler
from .panorama_scan import run_panorama_scan_360
from .sub_actor import run_fast_actor_subphase
from .task_state import ComplexTask, EventCancelSource
from .window_lease import WindowLease

_MAX_CONSECUTIVE_ERRORS = 4


def execute_complex_task(
    task: ComplexTask,
    *,
    service: Any,
    owner: str,
    resolve_window: Callable[[str], dict[str, Any]],
    settings_loader: Callable[[], ComputerUseSettings],
    session_factory: Callable[..., Any],
    coach_factory: Callable[[ComputerUseSettings], Any],
    actor_runner: Callable[..., Any] | None = None,
) -> None:
    """Run the Coach-in-the-Loop closed cycle until completion, block, budget, or stop."""
    cfg = settings_loader()
    cancel = EventCancelSource(task.stop_event)
    coach = coach_factory(cfg)
    lease = WindowLease(task.window_id, owner=owner, task_id=task.task_id)
    lease.claim()
    calibrator = CameraCalibrator(task.window_title or str(task.window_id))
    live_session: Any = None
    flight: FlightRecorder | None = None
    recorder: AsyncMp4Recorder | None = None
    last_seq = 0
    last_sub_result: dict[str, Any] | None = None
    pending_keyframes: list[FlightKeyframe] | None = None
    retry_note = ''
    consecutive_errors = 0
    stagnant_rounds = 0
    turn_only_rounds = 0

    def _close_live() -> None:
        nonlocal live_session, last_seq
        if live_session is not None:
            try:
                live_session.close()
            finally:
                live_session = None
                last_seq = 0

    def _ensure_live(target_win: dict[str, Any], cur_cfg: ComputerUseSettings) -> dict[str, Any]:
        nonlocal live_session, flight, recorder, last_seq
        if live_session is not None:
            return target_win
        if not target_win.get('is_foreground'):
            service.call('activate_window', owner, {'window': target_win}, cancel)
            target_win = resolve_window(str(target_win.get('title') or ''))
        for attempt in range(2):
            target_win, obs_state, b64, mime, size = capture_window_frame_resilient(
                service, owner, target_win, cur_cfg, resolve_window, cancel
            )
            try:
                target_win, obs = service.actor_reference(owner, obs_state, cancel)
                break
            except ComputerUseError:
                if attempt >= 1:
                    raise
                target_win = resolve_window(str(target_win.get('title') or ''))
        enc_w = min(obs.image_width, cur_cfg.mcp.max_image_width)
        enc_h = max(1, int(round(obs.image_height * (enc_w / float(max(1, obs.image_width))))))
        if flight is None:
            flight = FlightRecorder(
                (enc_w, enc_h),
                window_sec=cur_cfg.complex.flight_recorder_sec,
                max_keyframes=cur_cfg.complex.max_keyframes_per_review,
                max_encode_width=cur_cfg.mcp.max_image_width,
                jpeg_quality=cur_cfg.mcp.jpeg_quality,
            )
        if task.record_path and recorder is None:
            recorder = AsyncMp4Recorder(
                task.record_path,
                fps=cur_cfg.mcp.default_record_fps,
                out_width=cur_cfg.mcp.default_record_width,
            )

        def _on_frame(frame: Any) -> None:
            if recorder is not None:
                recorder.push_frame(frame)
            if flight is not None:
                flight.record_frame(frame)

        live_session = session_factory(
            service.backend,
            target_win,
            obs,
            frozenset(task.controls),
            cancel,
            on_frame=_on_frame,
            max_encode_width=cur_cfg.mcp.max_image_width,
            jpeg_quality=cur_cfg.mcp.jpeg_quality,
        )
        live_session.start()
        set_ruler = getattr(live_session, 'set_ruler_hfov_deg', None)
        if callable(set_ruler):
            set_ruler(calibrator.est_hfov_deg)
        last_seq = 0
        if b64:
            with task.state_cond:
                task.latest_b64, task.latest_mime, task.latest_size = b64, mime, size
                task.state_cond.notify_all()
        return target_win

    try:
        win = dict(task.window)
        if not win.get('is_foreground'):
            service.call('activate_window', owner, {'window': win}, cancel)
            win = resolve_window(str(win.get('title') or ''))
            task.window = dict(win)

        win, _, init_b64, init_mime, init_size = capture_window_frame_resilient(
            service, owner, win, cfg, resolve_window, cancel
        )
        with task.state_cond:
            task.latest_b64, task.latest_mime, task.latest_size = init_b64, init_mime, init_size
            task.state_cond.notify_all()

        while not task.stop_event.is_set():
            still_owner, rival = lease.check_owner()
            if not still_owner:
                with task.state_cond:
                    task.state, task.diagnosis = 'stopped', WindowLease.preempted_message(rival)
                    task.state_cond.notify_all()
                break
            cur_cfg = settings_loader()
            with task.lock:
                if task.round >= task.max_rounds:
                    task.state = 'stopped'
                    task.diagnosis = f'Reached max_rounds ({task.max_rounds}). Call cu_complex_start to continue.'
                    break
                task.round += 1
                round_idx = task.round
                goal_now = task.goal
                max_rounds_now = task.max_rounds
                controls_now = task.controls
                # Consume pending tactical hints ONCE for this round, then archive as applied history.
                steering_now = list(task.pending_hints)
                if steering_now:
                    for item in steering_now:
                        task.applied_hints.append(f'r{round_idx}: {item[:120]}')
                    task.applied_hints = task.applied_hints[-4:]
                    task.pending_hints.clear()
                applied_hints_now = list(task.applied_hints) if not steering_now else list(task.applied_hints[:-len(steering_now)])
                landmarks_now = list(task.landmark_notes)
                prior_now = list(task.history[-5:])
                task.wake_event.clear()

            if pending_keyframes:
                keyframes = pending_keyframes
                pending_keyframes = None
                last_kf = keyframes[-1]
                cur_b64, cur_mime, cur_size = last_kf.b64_data, last_kf.mime_type, (last_kf.width, last_kf.height)
                tele_summary = dict(task.telemetry_summary)
            elif live_session is not None:
                try:
                    view = live_session.wait_for_frame(after_seq=last_seq, timeout_sec=2.5)
                except ComputerUseError:
                    _close_live()
                    win, _, cur_b64, cur_mime, cur_size = capture_window_frame_resilient(
                        service, owner, win, cur_cfg, resolve_window, cancel
                    )
                    tele_summary = dict(task.telemetry_summary)
                    keyframes = [FlightKeyframe(0.0, 'latest', cur_b64, cur_mime, cur_size[0], cur_size[1])] if cur_b64 else []
                else:
                    last_seq = view.seq
                    cur_b64, cur_mime, cur_size = view.b64_data, view.mime_type, (view.width, view.height)
                    if flight is not None:
                        flight.record_summary(view.input_summary)
                        tele_summary, keyframes = flight.snapshot(latest_b64=cur_b64, latest_size=cur_size)
                    else:
                        tele_summary = {}
                        keyframes = [FlightKeyframe(0.0, 'latest', cur_b64, cur_mime, cur_size[0], cur_size[1])]
            else:
                win, _, cur_b64, cur_mime, cur_size = capture_window_frame_resilient(
                    service, owner, win, cur_cfg, resolve_window, cancel
                )
                tele_summary = dict(task.telemetry_summary)
                keyframes = [FlightKeyframe(0.0, 'latest', cur_b64, cur_mime, cur_size[0], cur_size[1])] if cur_b64 else []

            with task.state_cond:
                task.latest_b64, task.latest_mime, task.latest_size = cur_b64, cur_mime, cur_size
                task.telemetry_summary = tele_summary
                task.state_cond.notify_all()

            try:
                plan_kwargs: dict[str, Any] = {
                    'goal': goal_now,
                    'mode_hint': task.mode_hint,
                    'controls': controls_now,
                    'viewport': cur_size,
                    'round_index': round_idx,
                    'max_rounds': max_rounds_now,
                    'steering_notes': steering_now,
                    'prior_rounds': prior_now,
                    'telemetry_summary': {**tele_summary, 'camera_cal': calibrator.telemetry()},
                    'keyframes': keyframes,
                    'last_sub_result': last_sub_result,
                    'retry_note': retry_note,
                    'cancel': cancel,
                }
                if landmarks_now or applied_hints_now:
                    plan_kwargs['landmark_notes'] = landmarks_now
                    plan_kwargs['applied_hints'] = applied_hints_now
                plan = coach.plan_round(**plan_kwargs)
                consecutive_errors = 0
                retry_note = ''
            except CancellationRequested:
                break
            except (VisualResponseError, VisualStreamError, ProviderTransportError) as exc:
                consecutive_errors += 1
                retry_note = f'Previous plan error: {exc}. Return a valid ComplexPlan.'
                with task.state_cond:
                    task.round = max(0, task.round - 1)
                    task.last_error = str(exc)
                    task.diagnosis = f'Coach retry {consecutive_errors}/{_MAX_CONSECUTIVE_ERRORS}: {exc}'
                    task.state_cond.notify_all()
                if consecutive_errors >= _MAX_CONSECUTIVE_ERRORS:
                    with task.state_cond:
                        task.state = 'error'
                        task.state_cond.notify_all()
                    break
                continue

            with task.state_cond:
                task.route = plan.route
                task.diagnosis = plan.diagnosis
                task.strategy_note = plan.strategy_note or ''
                task.last_error = ''
                task.updated_at = time.monotonic()
                mem = (plan.memory_note or '').strip()
                if mem and (not task.landmark_notes or task.landmark_notes[-1] != mem):
                    task.landmark_notes = [n for n in task.landmark_notes if n != mem][-7:] + [mem]
                task.history.append({
                    'round': round_idx, 'status': plan.status, 'route': plan.route,
                    'diagnosis': plan.diagnosis[:160], 'strategy_note': (plan.strategy_note or '')[:120],
                })
                task.state_cond.notify_all()

            if plan.status == 'completed':
                if cur_cfg.complex.verify_completion:
                    if live_session is not None:
                        live_session.apply_policy(LivePolicy())
                    if task.stop_event.wait(0.45):
                        break
                    if live_session is not None:
                        vview = live_session.wait_for_frame(after_seq=last_seq, timeout_sec=2.0)
                        last_seq = vview.seq
                        vb64, vmime, vsize = vview.b64_data, vview.mime_type, (vview.width, vview.height)
                    else:
                        win, _, vb64, vmime, vsize = capture_window_frame_resilient(
                            service, owner, win, cur_cfg, resolve_window, cancel
                        )
                    with task.state_cond:
                        if vb64:
                            task.latest_b64, task.latest_mime, task.latest_size = vb64, vmime, vsize
                    verify_imgs = [(f'verify_frame ({vsize[0]}x{vsize[1]})', vmime, vb64)] if vb64 else []
                    if cur_b64 and cur_b64 != vb64:
                        verify_imgs.insert(0, (f'claim_frame ({cur_size[0]}x{cur_size[1]})', cur_mime, cur_b64))
                    check = coach.verify_goal(
                        goal=goal_now,
                        claim=f'{plan.diagnosis} ({plan.goal_evidence or ""})',
                        images=verify_imgs,
                        cancel=cancel,
                    )
                    if not check.achieved:
                        retry_note = f'Goal verifier rejected completion: {check.reason}. Continue working.'
                        last_sub_result = {'verifier': 'rejected', 'reason': check.reason}
                        continue
                with task.state_cond:
                    task.state = 'completed'
                    task.diagnosis = f'{plan.diagnosis} ({plan.goal_evidence or ""})'
                    task.state_cond.notify_all()
                break

            if plan.status == 'blocked':
                with task.state_cond:
                    task.state = 'blocked'
                    task.state_cond.notify_all()
                break

            if plan.route == 'live_policy' and plan.scan_360:
                win = _ensure_live(win, cur_cfg)
                last_seq, pano_kfs, last_sub_result = run_panorama_scan_360(
                    task,
                    live_session=live_session,
                    calibrator=calibrator,
                    last_seq=last_seq,
                    lease=lease,
                )
                set_ruler = getattr(live_session, 'set_ruler_hfov_deg', None)
                if callable(set_ruler):
                    set_ruler(calibrator.est_hfov_deg)
                if pano_kfs:
                    pending_keyframes = pano_kfs
                turn_only_rounds = 0
                stagnant_rounds = 0
                continue

            if plan.route == 'live_policy':
                assert plan.policy is not None
                win = _ensure_live(win, cur_cfg)
                if (
                    not calibrator.calibrated_360
                    and not plan.policy.repeat
                    and (plan.look_at is not None or plan.turn_deg is not None)
                    and callable(getattr(live_session, 'latest_frame', None))
                ):
                    calibrate_360_ruler(task, live_session=live_session, calibrator=calibrator, lease=lease)
                    set_ruler = getattr(live_session, 'set_ruler_hfov_deg', None)
                    if callable(set_ruler):
                        set_ruler(calibrator.est_hfov_deg)
                resolved_policy, cam_meta = calibrator.resolve_policy(
                    plan.policy,
                    look_at=plan.look_at,
                    turn_deg=plan.turn_deg,
                    move_steps=plan.move_steps,
                )
                hold_sec = float(plan.review_after_sec or cur_cfg.complex.round_review_sec)
                last_seq, last_sub_result = hold_live_policy_round(
                    task,
                    live_session=live_session,
                    flight=flight,
                    policy=resolved_policy,
                    probe_rois=plan.probe_rois,
                    hold_sec=hold_sec,
                    last_seq=last_seq,
                    lease=lease,
                    stop_on_prompt=plan.stop_on_prompt,
                    prompt_roi=plan.prompt_roi,
                )
                turn_only_rounds, stagnant_rounds, stall_diag = finalize_live_round_feedback(
                    resolved_policy=resolved_policy,
                    cam_meta=cam_meta,
                    calibrator=calibrator,
                    feedback=last_sub_result,
                    turn_only_rounds=turn_only_rounds,
                    stagnant_rounds=stagnant_rounds,
                    requested_steps=plan.move_steps,
                )
                if stall_diag:
                    with task.state_cond:
                        task.state = 'blocked'
                        task.diagnosis = stall_diag
                        task.state_cond.notify_all()
                    break
                continue

            stagnant_rounds = 0
            turn_only_rounds = 0
            _close_live()
            last_sub_result = run_fast_actor_subphase(
                task,
                plan=plan,
                service=service,
                owner=owner,
                cur_cfg=cur_cfg,
                cancel=cancel,
                actor_runner=actor_runner,
            )
    except CancellationRequested:
        pass
    except (ComputerUseError, VisualRequestError, Exception) as exc:
        with task.state_cond:
            task.state, task.last_error, task.diagnosis = 'error', str(exc), f'Complex Mode error: {exc}'
            task.state_cond.notify_all()
    finally:
        _close_live()
        lease.release()
        if recorder is not None:
            with task.lock:
                task.recording_info = recorder.close()
        coach.close()
        with task.state_cond:
            if task.state == 'running':
                task.state = 'stopped'
            task.active_mode = ''
            task.updated_at = time.monotonic()
            task.state_cond.notify_all()
