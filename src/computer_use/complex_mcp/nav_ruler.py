"""Closed-loop 360-degree turn ruler calibration, radial forward-flow odometry, and vision JPEG ruler bar."""
from __future__ import annotations

import time
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

from ..realtime.contracts import LivePolicy
from ..realtime.frame_metrics import downsample_gray, estimate_camera_and_world_shift, estimate_forward_expansion


def upper_band_gray(bgra: np.ndarray) -> np.ndarray:
    """Return top 45% grayscale thumbnail to exclude 3rd-person character silhouette from rotation matching."""
    thumb = downsample_gray(bgra)
    return thumb[:max(6, int(thumb.shape[0] * 0.45)), :]


def match_horizontal_shift_2d(
    u0: np.ndarray,
    u1: np.ndarray,
    *,
    max_lag_ratio: float = 0.35,
) -> tuple[float, float]:
    """2D normalized cross-correlation over horizontal lags; returns (best_corr, pan_shift_pct +right/-left)."""
    if u0.shape != u1.shape or u0.shape[1] < 16 or u0.shape[0] < 4:
        return 0.0, 0.0
    a = u0 - u0.mean()
    b = u1 - u1.mean()
    w = a.shape[1]
    max_lag = max(4, min(w // 2, int(round(w * max_lag_ratio))))
    best_c = -1.0
    best_lag = 0
    for lag in range(-max_lag, max_lag + 1):
        if lag >= 0:
            sa, sb = a[:, :w - lag], b[:, lag:]
        else:
            k = -lag
            sa, sb = a[:, k:], b[:, :w - k]
        da = float(sa.std())
        db = float(sb.std())
        if da < 0.8 or db < 0.8:
            continue
        corr = float(((sa / da) * (sb / db)).mean())
        if corr > best_c:
            best_c = corr
            best_lag = lag
    if best_c < -0.5:
        return 0.0, 0.0
    pan_pct = round((-best_lag / float(w)) * 100.0, 2)
    return round(best_c, 4), pan_pct


def calibrate_360_ruler(
    task: Any,
    *,
    live_session: Any,
    calibrator: Any,
    lease: Any = None,
    step_dx: int = 120,
    max_steps: int = 34,
) -> dict[str, Any]:
    """Perform a one-time ~3.5s stationary 360-degree loop-closure sweep to measure exact counts_per_360.

    Rotates clockwise in small settled steps until the upper background returns to the starting frame,
    eliminating 3rd-person indoor parallax bias and arbitrary HFOV guesses.
    """
    started = time.monotonic()
    live_session.apply_policy(LivePolicy(keep_reflexes=True, keep_modes=True))
    task.wake_event.wait(timeout=0.12)
    f0 = getattr(live_session, 'latest_frame', lambda: None)()
    if f0 is None:
        return {'calibrated': False, 'reason': 'no_initial_frame'}
    u0 = upper_band_gray(f0.pixels)
    prev_u = u0

    step_ms = 75
    settle_sec = 0.165
    total_dx = 0
    step_pans: list[float] = []
    candidates: list[tuple[float, int, float]] = []  # (corr, total_dx, residual_lag_pct)
    left_origin = False

    for _ in range(max_steps):
        if task.stop_event.is_set() or task.wake_event.is_set():
            return {'calibrated': False, 'reason': 'interrupted'}
        if lease is not None:
            still_owner, _ = lease.check_owner()
            if not still_owner:
                live_session.apply_policy(LivePolicy())
                return {'calibrated': False, 'reason': 'lease_preempted'}

        live_session.apply_policy(
            LivePolicy(camera_dx=step_dx, camera_dy=0, camera_ms=step_ms, keep_reflexes=True, keep_modes=True)
        )
        task.wake_event.wait(timeout=settle_sec)
        f = getattr(live_session, 'latest_frame', lambda: None)()
        if f is None:
            continue
        total_dx += step_dx
        u = upper_band_gray(f.pixels)
        c_step, pan_step = match_horizontal_shift_2d(prev_u, u, max_lag_ratio=0.38)
        if c_step >= 0.35 and 3.0 <= pan_step <= 35.0:
            step_pans.append(pan_step)
        prev_u = u

        c0, lag0 = match_horizontal_shift_2d(u0, u, max_lag_ratio=0.30)
        if total_dx >= 480 and c0 < 0.35:
            left_origin = True
        if left_origin and total_dx >= 840:
            if abs(lag0) <= 18.0:
                candidates.append((c0, total_dx, lag0))
            # Stop early once we passed a clear closure peak (>= 0.42) and correlation is falling.
            if len(candidates) >= 3:
                best_so_far = max(candidates, key=lambda x: x[0])
                if best_so_far[0] >= 0.42 and total_dx >= best_so_far[1] + 2 * step_dx:
                    break

    if not candidates:
        return {'calibrated': False, 'reason': 'no_closure_peak', 'elapsed_sec': round(time.monotonic() - started, 2)}

    best_corr, best_dx, best_lag = max(candidates, key=lambda x: x[0])
    if best_corr < 0.36:
        return {
            'calibrated': False,
            'reason': f'weak_closure_peak({best_corr:.2f})',
            'elapsed_sec': round(time.monotonic() - started, 2),
        }

    # Refine exact 360 using step pan scale for the small residual lag (lag < 0 means slightly short of 360).
    med_pan = float(np.median(step_pans)) if step_pans else 12.5
    est_cpx = step_dx / max(0.04, med_pan / 100.0)
    # Cap residual correction to ±1 step so noisy residual lags cannot distort the peak.
    residual_dx = max(-step_dx * 0.9, min(step_dx * 0.9, -(best_lag / 100.0) * est_cpx))
    measured_360 = float(best_dx) + residual_dx

    # Restore heading smoothly back to 0 deg (we overshot best_dx by total_dx - measured_360).
    overshoot = int(round(total_dx - measured_360))
    if abs(overshoot) >= 25:
        rewind = max(-600, min(600, -overshoot))
        r_ms = int(max(90, min(280, 70 + abs(rewind) * 0.3)))
        live_session.apply_policy(
            LivePolicy(camera_dx=rewind, camera_dy=0, camera_ms=r_ms, keep_reflexes=True, keep_modes=True)
        )
        task.wake_event.wait(timeout=r_ms / 1000.0 + 0.12)

    calibrator.apply_360_measurement(
        counts_per_360=measured_360,
        measured_cpx=est_cpx if step_pans else None,
        confidence=best_corr,
    )

    # Quick ~0.45s self-cancelling vertical pitch probe (+55 then -55) so counts_per_screen_y calibrates too!
    pitch_probe_pct = 0.0
    if calibrator.samples_y == 0 and not task.stop_event.is_set() and not task.wake_event.is_set():
        fp0 = getattr(live_session, 'latest_frame', lambda: None)()
        if fp0 is not None:
            t0 = downsample_gray(fp0.pixels)
            probe_dy = 55
            live_session.apply_policy(
                LivePolicy(camera_dx=0, camera_dy=probe_dy, camera_ms=110, keep_reflexes=True, keep_modes=True)
            )
            task.wake_event.wait(timeout=0.22)
            fp1 = getattr(live_session, 'latest_frame', lambda: None)()
            live_session.apply_policy(
                LivePolicy(camera_dx=0, camera_dy=-probe_dy, camera_ms=110, keep_reflexes=True, keep_modes=True)
            )
            task.wake_event.wait(timeout=0.20)
            if fp1 is not None:
                _, pitch_probe_pct, _ = estimate_camera_and_world_shift(t0, downsample_gray(fp1.pixels))
                calibrator.observe_round(
                    camera_dx=0,
                    camera_dy=probe_dy,
                    pan_shift_pct=0.0,
                    tilt_shift_pct=pitch_probe_pct,
                )

    return {
        'calibrated': True,
        'counts_per_360': round(calibrator.counts_per_360, 1),
        'counts_per_90deg': round(calibrator.counts_per_90deg, 1),
        'counts_per_screen_x': round(calibrator.counts_per_screen_x, 1),
        'counts_per_screen_y': round(calibrator.counts_per_screen_y, 1),
        'pitch_probe_tilt_pct': pitch_probe_pct,
        'closure_corr': round(best_corr, 3),
        'elapsed_sec': round(time.monotonic() - started, 2),
    }


def draw_vision_ruler_overlay(img: Image.Image, *, hfov_deg: float = 85.0) -> Image.Image:
    """Draw unobtrusive top-edge X/yaw and left-edge Y/pitch ruler ticks purely on Coach JPEGs."""
    w, h = img.size
    if w < 320 or h < 180:
        return img
    bar_h = 15
    side_w = 22
    out = img.copy()
    strip = np.asarray(out.crop((0, 0, w, bar_h)), dtype=np.float32) * 0.35
    out.paste(Image.fromarray(strip.astype(np.uint8), mode='RGB'), (0, 0))
    # Subtle left-edge vertical ruler from y=0.14..0.82 (avoids top bar and bottom-left HUD bars).
    vy0, vy1 = int(round(h * 0.14)), int(round(h * 0.82))
    vstrip = np.asarray(out.crop((0, vy0, side_w, vy1)), dtype=np.float32) * 0.45
    out.paste(Image.fromarray(vstrip.astype(np.uint8), mode='RGB'), (0, vy0))
    draw = ImageDraw.Draw(out)
    draw.line([(0, bar_h - 1), (w, bar_h - 1)], fill=(95, 110, 120), width=1)
    draw.line([(side_w - 1, vy0), (side_w - 1, vy1)], fill=(85, 100, 110), width=1)

    for i in range(1, 10):
        x = int(round(w * (i / 10.0)))
        is_center = i == 5
        color = (120, 245, 255) if is_center else (210, 220, 225)
        draw.line([(x, bar_h - (8 if is_center else 5)), (x, bar_h - 1)], fill=color, width=1)
        deg = int(round(((i / 10.0) - 0.5) * hfov_deg))
        label = '0.5(0)' if is_center else (f'0.{i}({deg:+d})' if i in (2, 3, 7, 8) else f'.{i}')
        tx = max(2, min(w - 42, x - (16 if len(label) > 3 else 5)))
        draw.text((tx, 1), label, fill=color)

    for j in (2, 3, 5, 7, 8):
        y = int(round(h * (j / 10.0)))
        is_mid = j == 5
        color = (120, 245, 255) if is_mid else (200, 210, 215)
        draw.line([(side_w - (7 if is_mid else 4), y), (side_w - 1, y)], fill=color, width=1)
        draw.text((1, max(vy0, y - 6)), f'.{j}', fill=color)
    return out
