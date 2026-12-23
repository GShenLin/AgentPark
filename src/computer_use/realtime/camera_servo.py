"""2D dual-axis PID camera servo, online sensitivity calibration, and combat visual telemetry."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
from time import perf_counter

import cv2
import numpy as np

from src.native import computer_use as native_cu
from .scene_expansion import SceneExpansion, similar_background
from .travel import STILLNESS_SECONDS


@dataclass(frozen=True)
class CameraCommand:
    yaw_rate: float
    pitch_rate: float
    direction: int


class CameraServo2D:
    """Smooth 2D yaw+pitch PD visual servoing with velocity feedforward and deadzone."""

    def __init__(
        self,
        *,
        base_yaw_gain: float = 2200.0,
        base_pitch_gain: float = 320.0,
        deadzone_x: float = 0.035,
        deadzone_y: float = 0.16,
        d_gain: float = 0.12,
        lead_sec: float = 0.08,
        max_yaw_rate: float = 5200.0,
        max_pitch_rate: float = 600.0,
    ):
        self.base_yaw_gain = base_yaw_gain
        self.base_pitch_gain = base_pitch_gain
        self.deadzone_x = deadzone_x
        self.deadzone_y = deadzone_y
        self.d_gain = d_gain
        self.lead_sec = lead_sec
        self.max_yaw_rate = max_yaw_rate
        self.max_pitch_rate = max_pitch_rate
        self.calibrated_yaw_gain = base_yaw_gain
        self.calibrated_pitch_gain = base_pitch_gain
        self._prev_x: float | None = None
        self._prev_y: float | None = None
        self._prev_t: float | None = None

    def reset(self) -> None:
        self._prev_x = self._prev_y = self._prev_t = None

    def apply_calibration(self, scale_x: float | None, scale_y: float | None) -> None:
        if scale_x is not None:
            self.calibrated_yaw_gain = float(np.clip(scale_x, 1200.0, 4800.0))
        if scale_y is not None:
            self.calibrated_pitch_gain = float(np.clip(scale_y, 200.0, 550.0))

    def compute(
        self,
        offset_x: float,
        offset_y: float | None,
        *,
        velocity: tuple[float, float] = (0.0, 0.0),
        override_yaw_gain: float = 0.0,
        override_pitch_gain: float = 0.0,
        pitch_enabled: bool = True,
        coasting: bool = False,
        now: float,
    ) -> CameraCommand:
        vx, vy = velocity
        # Lead compensation anticipates moving targets; attenuate gently during occlusion coasting.
        lead_scale = 0.65 if coasting else 1.0
        eff_x = offset_x + vx * self.lead_sec * lead_scale
        eff_y = (offset_y + vy * self.lead_sec * lead_scale) if (offset_y is not None and pitch_enabled) else 0.0

        dx_dt = dy_dt = 0.0
        if self._prev_t is not None and self._prev_x is not None:
            dt = now - self._prev_t
            if 0.004 <= dt <= 0.25:
                dx_dt = (offset_x - self._prev_x) / dt
                if offset_y is not None and self._prev_y is not None:
                    dy_dt = (offset_y - self._prev_y) / dt
        self._prev_x, self._prev_y, self._prev_t = offset_x, offset_y, now

        yaw_gain = abs(override_yaw_gain) if override_yaw_gain else self.calibrated_yaw_gain
        pitch_gain = abs(override_pitch_gain) if override_pitch_gain else self.calibrated_pitch_gain

        if abs(eff_x) < self.deadzone_x:
            yaw_rate = 0.0
        else:
            raw_x = (eff_x + self.d_gain * dx_dt) * yaw_gain
            if coasting:
                raw_x *= 0.72
            yaw_rate = float(np.clip(raw_x, -self.max_yaw_rate, self.max_yaw_rate))

        if not pitch_enabled or offset_y is None or abs(eff_y) < self.deadzone_y:
            pitch_rate = 0.0
        else:
            raw_y = (eff_y + self.d_gain * dy_dt) * pitch_gain
            if coasting:
                raw_y *= 0.60
            pitch_rate = float(np.clip(raw_y, -self.max_pitch_rate, self.max_pitch_rate))

        direction = 1 if (yaw_rate > 0 or (yaw_rate == 0 and eff_x >= 0)) else -1
        return CameraCommand(yaw_rate=yaw_rate, pitch_rate=pitch_rate, direction=direction)


class SensitivityCalibrator:
    """Online mouse-counts-per-viewport-width estimator from camera turn vs background optical flow."""

    def __init__(self, *, initial_gain: float = 1500.0, alpha: float = 0.25):
        self.gain_x = initial_gain
        self.alpha = alpha
        self.samples = 0
        self.counts_per_half: float | None = None
        self._window_t: float | None = None
        self._last_dx_t: float | None = None
        self._dx_sum = 0.0
        self._flow_sum = 0.0

    def record_turn(self, dx: int, now: float) -> None:
        if dx == 0:
            return
        if (
            self._window_t is None
            or (self._last_dx_t is not None and (now - self._last_dx_t) > 0.28)
            or (now - self._window_t) > 0.85
            or (self._dx_sum and dx * self._dx_sum < 0)
        ):
            self._window_t = now
            self._dx_sum = float(dx)
            self._flow_sum = 0.0
        else:
            self._dx_sum += float(dx)
        self._last_dx_t = now

    def observe_flow(self, flow_dx_norm: float, now: float, *, counts_per_revolution: int | None = None) -> float | None:
        """Compare settled mouse counts against settled background optical flow after render latency."""
        if self._window_t is None or self._last_dx_t is None:
            return None
        since_last = now - self._last_dx_t
        if (now - self._window_t) > 1.0 or since_last > 0.45:
            self._window_t = self._last_dx_t = None
            self._dx_sum = self._flow_sum = 0.0
            return None
        # Turning right (positive dx) pushes world pixels left (negative flow_dx_norm).
        if since_last <= 0.22 and abs(flow_dx_norm) >= 0.005 and self._dx_sum * (-flow_dx_norm) > 0:
            self._flow_sum += -float(flow_dx_norm)
        # Wait until the turn stops and the ~60-120ms render/capture pipeline tail settles
        # before dividing, preventing mid-turn latency skew (dx ahead of visual flow).
        if since_last < 0.14:
            return None
        dx_abs = abs(self._dx_sum)
        flow_abs = abs(self._flow_sum)
        self._window_t = self._last_dx_t = None
        self._dx_sum = self._flow_sum = 0.0
        if dx_abs < 60.0 or flow_abs < 0.15:
            return None
        counts_per_half = dx_abs / flow_abs
        if counts_per_revolution and counts_per_revolution > 0:
            # Physical perspective camera bound: horizontal FOV 50..130 deg -> half-FOV 25..65 deg.
            lo = counts_per_revolution * (25.0 / 360.0)
            hi = counts_per_revolution * (65.0 / 360.0)
            if not (lo * 0.75 <= counts_per_half <= hi * 1.25):
                return None
            counts_per_half = float(np.clip(counts_per_half, lo, hi))
        else:
            counts_per_half = float(np.clip(counts_per_half, 80.0, 900.0))
        self.counts_per_half = (
            counts_per_half if self.counts_per_half is None
            else (1.0 - self.alpha) * self.counts_per_half + self.alpha * counts_per_half
        )
        # Desired gain = counts needed to traverse 1 half-view width in ~0.35s proportional tracking.
        target_gain = float(np.clip(self.counts_per_half * 2.2, 900.0, 3200.0))
        self.gain_x = (1.0 - self.alpha) * self.gain_x + self.alpha * target_gain
        self.samples += 1
        return self.gain_x


@dataclass(frozen=True)
class TelemetryReading:
    flow_dx_norm: float
    flow_magnitude: float
    stuck: bool
    threat_flash: bool
    threat_score: float
    hit_detected: bool
    status_revision: int
    sector_flow_px: tuple[float, float, float] | None = None


class CombatTelemetryAnalyzer:
    """60Hz local combat perception: optical-flow stuck detection, telegraph flash, and HP delta."""

    def __init__(
        self,
        *,
        stuck_detection: bool = True,
        threat_detection: bool = False,
        threat_threshold: float = 0.14,
        clock=perf_counter,
    ):
        self.stuck_detection = stuck_detection
        self.threat_detection = threat_detection
        self.threat_threshold = threat_threshold
        self.clock = clock
        self._prev_small: np.ndarray | None = None
        self._expansion = SceneExpansion()
        self._motion_frames: deque[tuple[float, np.ndarray]] = deque(maxlen=120)
        self._radial_u: tuple[np.ndarray, np.ndarray] | None = None
        self._prev_threat_ratio: float = 0.0
        self._status_ref: np.ndarray | None = None
        self._status_changed = 0
        self._status_revision = 0

    def observe_status(self, crop: np.ndarray) -> tuple[int, bool]:
        """Detect persistent status-bar changes (e.g. HP drop) without misreading 1-frame VFX flashes."""
        h, w = crop.shape[:2]
        sample, ratio = native_cu.crop_resize_diff_ratio(
            self._status_ref, crop, crop_x=0, crop_y=0, crop_w=w, crop_h=h, dst_w=32, dst_h=12, threshold=32
        )
        if self._status_ref is None:
            self._status_ref = sample
            return self._status_revision, False
        if ratio >= 0.08:
            self._status_changed += 1
        else:
            self._status_changed = 0
        hit = False
        if self._status_changed >= 2:
            self._status_revision += 1
            self._status_changed = 0
            self._status_ref = sample
            hit = True
        return self._status_revision, hit

    def observe_frame(
        self,
        bgr: np.ndarray,
        *,
        moving: bool = False,
        motion_epoch: int | None = 0,
        target_box_norm: tuple[float, float, float, float] | None = None,
        status_crop: np.ndarray | None = None,
    ) -> TelemetryReading:
        now = self.clock()
        status_rev = self._status_revision
        hit_detected = False
        if status_crop is not None:
            status_rev, hit_detected = self.observe_status(status_crop)

        flow_dx_norm = 0.0
        flow_mag = 0.0
        stuck = False
        sector_flow_px: tuple[float, float, float] | None = None
        if self.stuck_detection:
            gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
            small = cv2.resize(gray, (96, 54), interpolation=cv2.INTER_AREA)
            short_still = False
            # Exclude lower-center third-person avatar zone (rows 18..51, cols 28..68) and use median
            # so running-in-place avatar animation or localized weather cannot mask wall collisions.
            bg_mask = getattr(self, '_bg_mask', None)
            if bg_mask is None:
                bg_mask = np.ones((54, 96), dtype=bool)
                bg_mask[18:51, 28:68] = False
                self._bg_mask = bg_mask
            if self._radial_u is None:
                yy, xx = np.mgrid[0:54, 0:96].astype(np.float32)
                rx, ry = xx - 48.0, yy - 24.0
                rn = np.maximum(np.hypot(rx, ry), 1.0)
                self._radial_u = (rx / rn, ry / rn)
            if self._prev_small is not None:
                flow = cv2.calcOpticalFlowFarneback(
                    self._prev_small, small, None, 0.5, 3, 11, 2, 5, 1.1, 0
                )
                fx = flow[..., 0]
                fy = flow[..., 1]
                # Median horizontal background flow (excluding third-person avatar zone)
                # avoids under-reporting rotation speed due to static foreground avatar pixels.
                flow_dx_norm = float(np.median(fx[bg_mask])) / 48.0
                flow_mag = float(np.median(np.hypot(fx, fy)[bg_mask]))
            self._prev_small = small
            # A turn, direction change or capture gap invalidates both flow
            # baselines, even when no intermediate frame saw the keys released.
            epoch = motion_epoch if moving else None
            if not self._expansion.record(gray, now, epoch):
                self._motion_frames.clear()
            if epoch is not None:
                if not self._motion_frames or (now - self._motion_frames[-1][0]) >= 0.03:
                    self._motion_frames.append((now, small))
                macro_window = max(STILLNESS_SECONDS, 1.2)
                while len(self._motion_frames) >= 2 and (now - self._motion_frames[1][0]) >= macro_window:
                    self._motion_frames.popleft()
                short_origin = None
                for ts, frame_small in reversed(self._motion_frames):
                    if (now - ts) >= STILLNESS_SECONDS:
                        short_origin = frame_small
                        break
                if short_origin is not None:
                    # Compare against a true rolling STILLNESS_SECONDS anchor so single-frame rain/bob spikes
                    # never reset stillness detection while genuine slow displacement still accumulates.
                    span = cv2.calcOpticalFlowFarneback(short_origin, small, None, 0.5, 2, 11, 2, 5, 1.1, 0)
                    sx, sy = span[..., 0], span[..., 1]
                    span_hypot = np.hypot(sx, sy)
                    span_mag = float(np.median(span_hypot[bg_mask]))
                    p75_span = float(np.percentile(span_hypot[bg_mask], 75))
                    ux, uy = self._radial_u
                    radial_exp = float(np.median((sx * ux + sy * uy)[bg_mask]))
                    shift_x = float(np.median(sx[bg_mask]))
                    uniform_pan = abs(shift_x)
                    sector_flow_px = (
                        round(float(np.median(span_hypot[6:40, 4:32])), 2),
                        round(float(np.median(span_hypot[6:40, 32:64])), 2),
                        round(float(np.median(span_hypot[6:40, 64:92])), 2),
                    )
                    # Running head-first into a flat wall/door can show tiny uniform camera drift
                    # (p75/median <= 1.25, near-zero depth parallax & radial expansion).
                    flat_wall_drift = (
                        span_mag < 0.70
                        and p75_span <= max(span_mag, 1e-4) * 1.25
                        and abs(radial_exp) < 0.10
                        and uniform_pan < 0.55
                    )
                    # A dark foreground obstruction can dominate the flow
                    # median even as visible scenery moves through the gaps.
                    low_motion = (
                        span_mag < 0.38
                        or flat_wall_drift
                        or (span_mag < 0.90 and abs(radial_exp) < 0.10 and uniform_pan < 0.35)
                    )
                    short_still = low_motion and similar_background(short_origin, small, bg_mask)
                    if flat_wall_drift and not short_still:
                        # Even subpixel translation decorrelates fine texture.
                        # Compare the same landmarks after the measured uniform shift.
                        shift_y = float(np.median(sy[bg_mask]))
                        aligned = cv2.warpAffine(short_origin, np.float32(
                            [[1, 0, shift_x], [0, 1, shift_y]]), small.shape[::-1])
                        short_still = similar_background(aligned, small, bg_mask)
                    if (now - self._motion_frames[0][0]) >= macro_window:
                        # Catch oscillatory rock/corner snags where 0.45s bobbed back and forth
                        # yet net 1.2s coherent translation and radial expansion cancel near zero.
                        # Guard against Farneback aliasing on fast open-stair/corridor travel by
                        # requiring high actual background frame similarity over the 1.2s span.
                        if similar_background(self._motion_frames[0][1], small, bg_mask):
                            macro = cv2.calcOpticalFlowFarneback(
                                self._motion_frames[0][1], small, None, 0.5, 2, 11, 2, 5, 1.1, 0
                            )
                            mx, my = macro[..., 0], macro[..., 1]
                            macro_mag = float(np.median(np.hypot(mx, my)[bg_mask]))
                            macro_shift = math.hypot(
                                float(np.median(mx[bg_mask])), float(np.median(my[bg_mask]))
                            )
                            macro_radial = abs(float(np.median((mx * ux + my * uy)[bg_mask])))
                            if macro_mag < 1.8 and macro_shift < 0.35 and macro_radial < 0.12:
                                stuck = True
            # Repeated textures can alias in a direct 450 ms comparison.
            # Never overrule the long-window oscillation detector.
            stuck = stuck or (short_still and not self._expansion.expanding())

        threat_flash = False
        threat_score = 0.0
        if self.threat_detection:
            h, w = bgr.shape[:2]
            if target_box_norm is not None:
                tx, ty, tw, th = target_box_norm
                pad_x, pad_y = tw * 0.45, th * 0.45
                x0 = max(0, int((tx - pad_x) * w))
                y0 = max(0, int((ty - pad_y) * h))
                x1 = min(w, int((tx + tw + pad_x) * w))
                y1 = min(h, int((ty + th + pad_y) * h))
            else:
                x0, y0, x1, y1 = w // 5, h // 5, 4 * w // 5, 4 * h // 5
            if x1 > x0 and y1 > y0:
                ratio = native_cu.threat_flash_ratio(bgr, x0=x0, y0=y0, x1=x1, y1=y1)
                spike = ratio - self._prev_threat_ratio
                self._prev_threat_ratio = 0.7 * self._prev_threat_ratio + 0.3 * ratio
                threat_score = round(max(0.0, spike), 4)
                if spike >= self.threat_threshold and ratio >= self.threat_threshold:
                    threat_flash = True

        return TelemetryReading(
            flow_dx_norm=round(flow_dx_norm, 4),
            flow_magnitude=round(flow_mag, 4),
            stuck=stuck,
            threat_flash=threat_flash,
            threat_score=threat_score,
            hit_detected=hit_detected,
            status_revision=status_rev,
            sector_flow_px=sector_flow_px,
        )
