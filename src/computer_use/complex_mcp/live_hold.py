"""Live-policy round holding with stuck-obstacle early wakeup and resilient foreground capture."""
from __future__ import annotations

import time
from typing import Any, Callable

from src.computer_use_settings import ComputerUseSettings
from ..contracts import ComputerUseError
from ..realtime.contracts import LivePolicy
from ..realtime.flight_recorder import FlightRecorder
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
) -> tuple[int, dict[str, Any]]:
    """Apply a LivePolicy and wait until deadline, operator wakeup, stop, or stuck-obstacle detection."""
    is_locomotion = bool(policy.move) and not policy.repeat and not policy.actions
    move_dur = (policy.move_ms / 1000.0) if policy.move_ms else hold_sec
    cam_dur = (policy.camera_ms / 1000.0) if (policy.camera_dx or policy.camera_dy) else 0.0
    cam_grace = max(0.45, cam_dur + 0.25) if cam_dur > 0 else 0.45
    # Trim dead idle wait after pure finite camera/locomotion moves finish so 3D navigation reviews 2x faster.
    if not policy.repeat and not policy.actions and not policy.opening_actions:
        if not policy.move and cam_dur > 0:
            hold_sec = min(float(hold_sec), max(0.55, cam_dur + 0.35))
        elif policy.move and policy.move_ms is not None:
            hold_sec = min(float(hold_sec), max(0.75, max(move_dur, cam_dur) + 0.35))
    if flight is not None:
        flight.reset_round(
            probe_rois if probe_rois else None,
            monitor_move=is_locomotion,
            move_duration_sec=move_dur,
            grace_sec=cam_grace,
        )

    live_session.apply_policy(policy)
    started = time.monotonic()
    deadline = started + float(hold_sec)
    next_poll = started + 0.45
    interrupted_by = ''

    while time.monotonic() < deadline and not task.stop_event.is_set() and not task.wake_event.is_set():
        if flight is not None and flight.is_stuck():
            # Immediately stop grinding into the wall/obstacle and wake Coach!
            live_session.apply_policy(LivePolicy(keep_reflexes=True, keep_modes=True))
            interrupted_by = 'stuck_obstacle'
            break
        task.wake_event.wait(timeout=min(0.15, max(0.02, deadline - time.monotonic())))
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

    elapsed_s = round(time.monotonic() - started, 2)
    t_final: dict[str, Any] = flight.snapshot()[0] if flight is not None else {}
    feedback: dict[str, Any] = {
        'route': 'live_policy',
        'elapsed_sec': elapsed_s,
        'move': list(policy.move),
        'move_ms': policy.move_ms,
        'camera': [policy.camera_dx, policy.camera_dy],
        'opening': [a.control for a in policy.opening_actions],
        'actions': [a.control for a in policy.actions],
        'repeat': policy.repeat,
        'avg_motion': t_final.get('avg_motion', 0.0),
        'pan_shift_pct': t_final.get('pan_shift_pct', 0.0),
        'stuck': bool(t_final.get('stuck', False)),
    }
    if interrupted_by:
        feedback['interrupted_by'] = interrupted_by
    return last_seq, feedback
