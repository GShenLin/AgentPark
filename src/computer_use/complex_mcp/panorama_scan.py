"""Fast stationary 4-way 360-degree panorama scan with closed-loop 360 ruler calibration & closure check."""
from __future__ import annotations

import time
from typing import Any

from ..contracts import ComputerUseError
from ..realtime.contracts import LivePolicy
from ..realtime.flight_recorder import FlightKeyframe
from .nav_ruler import calibrate_360_ruler, match_horizontal_shift_2d, upper_band_gray
from .task_state import ComplexTask

_SCAN_STOPS: tuple[tuple[str, float], ...] = (
    ('scan_right_p90deg', 90.0),
    ('scan_back_180deg', 180.0),
    ('scan_left_m90deg', -90.0),
    ('scan_front_restored_0deg', 0.0),
)


def _capture_view(live_session: Any, last_seq: int, timeout_sec: float = 1.2) -> tuple[int, Any | None]:
    try:
        view = live_session.wait_for_frame(after_seq=last_seq, timeout_sec=timeout_sec)
        return view.seq, view
    except ComputerUseError:
        return last_seq, None


def run_panorama_scan_360(
    task: ComplexTask,
    *,
    live_session: Any,
    calibrator: Any,
    last_seq: int,
    lease: Any = None,
    pre_pitch_deg: float = 0.0,
) -> tuple[int, list[FlightKeyframe], dict[str, Any]]:
    """Sweep exact FRONT/RIGHT/BACK/LEFT (90 deg each), optionally leveling pitch first, and check 360 closure."""
    started = time.monotonic()
    auto_cal: dict[str, Any] | None = None
    if not getattr(calibrator, 'calibrated_360', False) and callable(getattr(live_session, 'latest_frame', None)):
        auto_cal = calibrate_360_ruler(task, live_session=live_session, calibrator=calibrator, lease=lease)

    if abs(float(pre_pitch_deg)) >= 5.0:
        cpy = float(getattr(calibrator, 'counts_per_screen_y', 180.0))
        pitch_dy = int(round(max(-400.0, min(400.0, (float(pre_pitch_deg) / 48.0) * cpy))))
        if abs(pitch_dy) >= 12:
            live_session.apply_policy(
                LivePolicy(camera_dx=0, camera_dy=pitch_dy, camera_ms=140, keep_reflexes=True, keep_modes=True)
            )
            task.wake_event.wait(timeout=0.24)

    live_session.apply_policy(LivePolicy(keep_reflexes=True, keep_modes=True))
    step_dx = int(round(max(180.0, min(1400.0, float(calibrator.counts_per_90deg)))))
    cam_ms = int(max(150, min(360, round(100 + step_dx * 0.24))))
    settle_sec = cam_ms / 1000.0 + 0.16

    keyframes: list[FlightKeyframe] = []
    captured_labels: list[str] = []
    interrupted_by = ''

    start_frame = getattr(live_session, 'latest_frame', lambda: None)()
    u_start = upper_band_gray(start_frame.pixels) if start_frame is not None else None

    last_seq, front_view = _capture_view(live_session, last_seq, timeout_sec=1.0)
    if front_view is not None and front_view.b64_data:
        keyframes.append(
            FlightKeyframe(
                t_sec=0.0,
                reason='scan_front_0deg',
                b64_data=front_view.b64_data,
                mime_type=front_view.mime_type,
                width=front_view.width,
                height=front_view.height,
            )
        )
        captured_labels.append('scan_front_0deg')

    latest_view = front_view
    for label, _deg in _SCAN_STOPS:
        if task.stop_event.is_set() or task.wake_event.is_set():
            interrupted_by = 'operator_wake' if task.wake_event.is_set() else 'stopped'
            break
        if lease is not None:
            still_owner, _ = lease.check_owner()
            if not still_owner:
                live_session.apply_policy(LivePolicy())
                interrupted_by = 'lease_preempted'
                break

        live_session.apply_policy(
            LivePolicy(camera_dx=step_dx, camera_dy=0, camera_ms=cam_ms, keep_reflexes=True, keep_modes=True)
        )
        task.wake_event.wait(timeout=settle_sec)
        if task.stop_event.is_set() or task.wake_event.is_set():
            interrupted_by = 'operator_wake' if task.wake_event.is_set() else 'stopped'
            break

        last_seq, view = _capture_view(live_session, last_seq, timeout_sec=1.0)
        if view is not None and view.b64_data:
            latest_view = view
            if label != 'scan_front_restored_0deg':
                keyframes.append(
                    FlightKeyframe(
                        t_sec=round(time.monotonic() - started, 2),
                        reason=label,
                        b64_data=view.b64_data,
                        mime_type=view.mime_type,
                        width=view.width,
                        height=view.height,
                    )
                )
                captured_labels.append(label)

    # Closed-loop 360 closure check between restored FRONT and initial FRONT to keep 90-deg turns razor sharp.
    closure_info: dict[str, Any] | None = None
    if not interrupted_by and u_start is not None:
        end_frame = getattr(live_session, 'latest_frame', lambda: None)()
        if end_frame is not None:
            u_end = upper_band_gray(end_frame.pixels)
            c_corr, c_lag = match_horizontal_shift_2d(u_start, u_end, max_lag_ratio=0.30)
            err_deg = 0.0
            if hasattr(calibrator, 'observe_360_closure'):
                err_deg = calibrator.observe_360_closure(
                    total_dx=step_dx * 4,
                    closure_lag_pct=c_lag,
                    closure_corr=c_corr,
                )
            closure_info = {'corr': c_corr, 'residual_lag_pct': c_lag, 'est_error_deg': err_deg}

    if latest_view is not None and latest_view.b64_data:
        with task.state_cond:
            task.latest_b64 = latest_view.b64_data
            task.latest_mime = latest_view.mime_type
            task.latest_size = (latest_view.width, latest_view.height)
            task.state_cond.notify_all()

    feedback: dict[str, Any] = {
        'route': 'live_policy',
        'action': 'scan_360',
        'elapsed_sec': round(time.monotonic() - started, 2),
        'step_dx_per_90deg': step_dx,
        'views_captured': captured_labels,
        'heading_restored_to': 'FRONT (0 deg)' if not interrupted_by else 'partial',
        'camera_cal': calibrator.telemetry(),
        'instruction': (
            'Inspect all 4 calibrated cardinal views (FRONT=0deg, RIGHT=+90deg, BACK=180deg, LEFT=-90deg), '
            'record a concise room exit checklist in memory_note, and turn_deg=[+90/-90/180, 0] '
            'directly toward the best unexplored exit.'
        ),
    }
    if auto_cal is not None:
        feedback['auto_360_calibration'] = auto_cal
    if closure_info is not None:
        feedback['closure_check'] = closure_info
    if interrupted_by:
        feedback['interrupted_by'] = interrupted_by
    return last_seq, keyframes, feedback
