"""2D dual-axis PID camera servo, online sensitivity calibration, and combat visual telemetry."""
from __future__ import annotations

from dataclasses import dataclass
import math
from time import perf_counter

import cv2
import numpy as np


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
        base_yaw_gain: float = 1500.0,
        base_pitch_gain: float = 600.0,
        deadzone_x: float = 0.05,
        deadzone_y: float = 0.09,
        d_gain: float = 0.12,
        lead_sec: float = 0.08,
        max_yaw_rate: float = 3600.0,
        max_pitch_rate: float = 1400.0,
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
            self.calibrated_yaw_gain = float(np.clip(scale_x, 900.0, 3200.0))
        if scale_y is not None:
            self.calibrated_pitch_gain = float(np.clip(scale_y, 350.0, 1400.0))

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

    def __init__(self, *, initial_gain: float = 1500.0, alpha: float = 0.15):
        self.gain_x = initial_gain
        self.alpha = alpha
        self.samples = 0
        self._pending_dx = 0.0
        self._pending_t: float | None = None

    def record_turn(self, dx: int, now: float) -> None:
        if dx == 0:
            return
        if self._pending_t is None or (now - self._pending_t) > 0.25:
            self._pending_dx = float(dx)
            self._pending_t = now
        else:
            self._pending_dx += float(dx)

    def observe_flow(self, flow_dx_norm: float, now: float) -> float | None:
        """Compare dispatched mouse counts against measured horizontal camera flow (half-view units)."""
        if self._pending_t is None or (now - self._pending_t) > 0.25:
            self._pending_dx = 0.0
            self._pending_t = None
            return None
        sent = self._pending_dx
        self._pending_dx = 0.0
        self._pending_t = None
        # Turning right (positive dx) pushes world pixels left (negative flow_dx_norm).
        if abs(sent) < 12.0 or abs(flow_dx_norm) < 0.015:
            return None
        if sent * (-flow_dx_norm) <= 0:
            return None
        # Desired gain = counts needed to traverse 1 half-view width in ~0.35s proportional tracking.
        counts_per_half = abs(sent) / abs(flow_dx_norm)
        target_gain = float(np.clip(counts_per_half * 1.6, 900.0, 3200.0))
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
        self._stuck_since: float | None = None
        self._prev_threat_ratio: float = 0.0
        self._status_ref: np.ndarray | None = None
        self._status_changed = 0
        self._status_revision = 0

    def observe_status(self, crop: np.ndarray) -> tuple[int, bool]:
        """Detect persistent status-bar changes (e.g. HP drop) without misreading 1-frame VFX flashes."""
        sample = cv2.resize(crop[:, :, :3], (32, 12), interpolation=cv2.INTER_AREA)
        if self._status_ref is None:
            self._status_ref = sample
            return self._status_revision, False
        delta = cv2.absdiff(self._status_ref, sample).max(axis=2)
        if (delta >= 32).mean() >= 0.08:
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
        if self.stuck_detection:
            small = cv2.resize(cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY), (96, 54), interpolation=cv2.INTER_AREA)
            if self._prev_small is not None:
                flow = cv2.calcOpticalFlowFarneback(
                    self._prev_small, small, None, 0.5, 2, 11, 2, 5, 1.1, 0
                )
                fx = flow[..., 0]
                fy = flow[..., 1]
                # Median horizontal flow captures camera rotation robustly even with moving foreground actors.
                flow_dx_norm = float(np.median(fx)) / 48.0
                flow_mag = float(np.mean(np.hypot(fx, fy)))
            self._prev_small = small
            if moving:
                if flow_mag < 0.22:
                    if self._stuck_since is None:
                        self._stuck_since = now
                    elif (now - self._stuck_since) >= 0.45:
                        stuck = True
                else:
                    self._stuck_since = None
            else:
                self._stuck_since = None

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
                roi = bgr[y0:y1, x0:x1]
            else:
                roi = bgr[h // 5: 4 * h // 5, w // 5: 4 * w // 5]
            if roi.size > 0:
                small_roi = cv2.resize(roi, (64, 64), interpolation=cv2.INTER_AREA)
                hsv = cv2.cvtColor(small_roi, cv2.COLOR_BGR2HSV)
                hue, sat, val = hsv[..., 0], hsv[..., 1], hsv[..., 2]
                # High-saturation bright red / crimson / golden-amber attack telegraph flash.
                hot_mask = (sat >= 165) & (val >= 190) & ((hue <= 28) | (hue >= 165))
                ratio = float(hot_mask.mean())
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
        )
