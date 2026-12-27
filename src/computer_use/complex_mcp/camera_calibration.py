"""Online 360-degree turn ruler, movement pace ruler, and semantic look_at / turn_deg / move_steps compiler."""
from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

from ..realtime.contracts import LivePolicy
from .window_lease import default_lease_dir

_SAFE_KEY_RE = re.compile(r'[^a-zA-Z0-9._-]+')
_DEFAULT_COUNTS_PER_360 = 2400.0   # 600 counts / 90 deg before 360 loop-closure calibration
_DEFAULT_COUNTS_PER_SCREEN_X = 620.0
_DEFAULT_COUNTS_PER_SCREEN_Y = 160.0
_DEFAULT_VFOV_DEG = 48.0
_MIN_CP360, _MAX_CP360 = 800.0, 6000.0
_MIN_CPX, _MAX_CPX = 180.0, 1400.0
_MIN_CPY, _MAX_CPY = 60.0, 260.0
_DEFAULT_MS_PER_STEP_WALK = 500.0    # ~1 body-length (~1.5m) walk stride
_DEFAULT_MS_PER_STEP_SPRINT = 280.0  # ~1 body-length (~1.5m) sprint stride
_MIN_WALK_MS, _MAX_WALK_MS = 280.0, 900.0
_MIN_SPRINT_MS, _MAX_SPRINT_MS = 160.0, 550.0


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


class CameraCalibrator:
    """Self-calibrating turn (360-degree) and movement-distance ruler compiling semantic nav commands."""

    def __init__(
        self,
        window_key: str,
        *,
        store_dir: Path | None = None,
        counts_per_360: float = _DEFAULT_COUNTS_PER_360,
        counts_per_screen_x: float = _DEFAULT_COUNTS_PER_SCREEN_X,
        counts_per_screen_y: float = _DEFAULT_COUNTS_PER_SCREEN_Y,
    ) -> None:
        self._window_key = str(window_key or '').strip()
        self._dir = store_dir or default_lease_dir()
        safe = _SAFE_KEY_RE.sub('_', self._window_key or 'default').strip('_') or 'default'
        self._path = self._dir / f'cal-{safe}.json'
        self.counts_per_360 = float(counts_per_360)
        self.calibrated_360 = False
        self.counts_per_screen_x = float(counts_per_screen_x)
        self.counts_per_screen_y = float(counts_per_screen_y)
        self.samples_x = 0
        self.samples_y = 0
        self.ms_per_step_walk = _DEFAULT_MS_PER_STEP_WALK
        self.ms_per_step_sprint = _DEFAULT_MS_PER_STEP_SPRINT
        self.flow_rate_walk = 0.0
        self.flow_rate_sprint = 0.0
        self.move_samples = 0
        self._load()

    def _load(self) -> None:
        if not self._window_key:
            return
        try:
            data = json.loads(self._path.read_text(encoding='utf-8'))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return
        if not isinstance(data, dict):
            return
        cp360 = data.get('counts_per_360')
        if isinstance(cp360, (int, float)) and _MIN_CP360 <= float(cp360) <= _MAX_CP360:
            self.counts_per_360 = float(cp360)
            self.calibrated_360 = bool(data.get('calibrated_360', True))
        cpx = data.get('counts_per_screen_x')
        if isinstance(cpx, (int, float)) and _MIN_CPX <= float(cpx) <= _MAX_CPX:
            self.counts_per_screen_x = self._bound_cpx(float(cpx))
            self.samples_x = max(0, int(data.get('samples_x') or 0))
        cpy = data.get('counts_per_screen_y')
        if isinstance(cpy, (int, float)) and _MIN_CPY <= float(cpy) <= _MAX_CPY:
            self.counts_per_screen_y = float(cpy)
            self.samples_y = max(0, int(data.get('samples_y') or 0))
        w_ms = data.get('ms_per_step_walk')
        s_ms = data.get('ms_per_step_sprint')
        if isinstance(w_ms, (int, float)) and _MIN_WALK_MS <= float(w_ms) <= _MAX_WALK_MS:
            self.ms_per_step_walk = float(w_ms)
        if isinstance(s_ms, (int, float)) and _MIN_SPRINT_MS <= float(s_ms) <= _MAX_SPRINT_MS:
            self.ms_per_step_sprint = float(s_ms)
        self.flow_rate_walk = max(0.0, float(data.get('flow_rate_walk') or 0.0))
        self.flow_rate_sprint = max(0.0, float(data.get('flow_rate_sprint') or 0.0))
        self.move_samples = max(0, int(data.get('move_samples') or 0))

    def _save(self) -> None:
        if not self._window_key:
            return
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            payload = {
                'window_key': self._window_key,
                'counts_per_360': round(self.counts_per_360, 1),
                'calibrated_360': self.calibrated_360,
                'counts_per_screen_x': round(self.counts_per_screen_x, 1),
                'counts_per_screen_y': round(self.counts_per_screen_y, 1),
                'samples_x': self.samples_x,
                'samples_y': self.samples_y,
                'ms_per_step_walk': round(self.ms_per_step_walk, 1),
                'ms_per_step_sprint': round(self.ms_per_step_sprint, 1),
                'flow_rate_walk': round(self.flow_rate_walk, 4),
                'flow_rate_sprint': round(self.flow_rate_sprint, 4),
                'move_samples': self.move_samples,
            }
            self._path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        except OSError:
            pass

    def _bound_cpx(self, value: float) -> float:
        """Keep counts_per_screen_x within realistic HFOV (60..115 deg) relative to calibrated 360."""
        if self.calibrated_360:
            lo = max(_MIN_CPX, self.counts_per_360 * (60.0 / 360.0))
            hi = min(_MAX_CPX, self.counts_per_360 * (115.0 / 360.0))
            return _clamp(value, lo, hi)
        return _clamp(value, _MIN_CPX, _MAX_CPX)

    @property
    def counts_per_90deg(self) -> float:
        return self.counts_per_360 / 4.0

    @property
    def est_hfov_deg(self) -> float:
        return round(_clamp(360.0 * (self.counts_per_screen_x / max(1.0, self.counts_per_360)), 55.0, 120.0), 1)

    def apply_360_measurement(
        self,
        *,
        counts_per_360: float,
        measured_cpx: float | None = None,
        confidence: float = 0.5,
    ) -> None:
        """Apply a direct closed-loop 360-degree physical turn measurement (ground truth for turn_deg & scan_360)."""
        clamped_360 = _clamp(float(counts_per_360), _MIN_CP360, _MAX_CP360)
        if self.calibrated_360:
            alpha = _clamp(0.35 * confidence, 0.15, 0.35)
            self.counts_per_360 = (1.0 - alpha) * self.counts_per_360 + alpha * clamped_360
        else:
            self.counts_per_360 = clamped_360
            self.calibrated_360 = True
        if measured_cpx is not None and measured_cpx > 0:
            # 3rd-person indoor parallax slightly inflates apparent cpx; keep bounded within realistic HFOV.
            target_cpx = self._bound_cpx(float(measured_cpx))
            self.counts_per_screen_x = target_cpx if self.samples_x == 0 else (0.6 * self.counts_per_screen_x + 0.4 * target_cpx)
            self.samples_x += 1
        else:
            self.counts_per_screen_x = self._bound_cpx(self.counts_per_360 * (85.0 / 360.0))
        self._save()

    def observe_360_closure(self, *, total_dx: int, closure_lag_pct: float, closure_corr: float) -> float:
        """Refine counts_per_360 using residual horizontal alignment error after a 4-way 360 scan.

        Returns estimated closure error in degrees (+overshot / -undershot).
        """
        if closure_corr < 0.35 or total_dx < _MIN_CP360 or abs(closure_lag_pct) > 25.0:
            return 0.0
        err_deg = round((closure_lag_pct / 100.0) * self.est_hfov_deg, 1)
        if abs(closure_lag_pct) >= 2.0:
            # lag > 0 (scene shifted left more than 360 -> overshot 360): true counts_per_360 is slightly smaller.
            residual_dx = -(closure_lag_pct / 100.0) * self.counts_per_screen_x
            measured_360 = _clamp(float(total_dx) + residual_dx, _MIN_CP360, _MAX_CP360)
            self.counts_per_360 = 0.80 * self.counts_per_360 + 0.20 * measured_360
            self.calibrated_360 = True
            self.counts_per_screen_x = self._bound_cpx(self.counts_per_screen_x)
            self._save()
        return err_deg

    def observe_round(
        self,
        *,
        camera_dx: int,
        camera_dy: int,
        pan_shift_pct: float,
        tilt_shift_pct: float,
        stuck: bool = False,
        moved: bool = False,
    ) -> None:
        """Update online screen-aim sensitivity from pure turns without ever corrupting calibrated counts_per_360."""
        if stuck or moved:
            return
        updated = False
        if 35 <= abs(camera_dx) <= 360 and 6.0 <= abs(pan_shift_pct) <= 42.0:
            if (camera_dx > 0 and pan_shift_pct > 0) or (camera_dx < 0 and pan_shift_pct < 0):
                measured = self._bound_cpx(abs(camera_dx) / (abs(pan_shift_pct) / 100.0))
                alpha = 0.15 if self.calibrated_360 else 0.25
                self.counts_per_screen_x = (1.0 - alpha) * self.counts_per_screen_x + alpha * measured
                self.samples_x += 1
                updated = True

        if 20 <= abs(camera_dy) <= 90 and 6.0 <= abs(tilt_shift_pct) <= 40.0:
            if (camera_dy > 0 and tilt_shift_pct > 0) or (camera_dy < 0 and tilt_shift_pct < 0):
                measured_y = _clamp(abs(camera_dy) / (abs(tilt_shift_pct) / 100.0), _MIN_CPY, _MAX_CPY)
                self.counts_per_screen_y = 0.75 * self.counts_per_screen_y + 0.25 * measured_y
                self.samples_y += 1
                updated = True

        if updated:
            self._save()

    def observe_move_round(
        self,
        *,
        move: list[str],
        move_dur_sec: float,
        forward_flow: float,
        world_shift: float,
        stuck: bool,
        requested_steps: float | None = None,
        abs_pan_pct: float = 0.0,
        abs_tilt_pct: float = 0.0,
    ) -> dict[str, Any] | None:
        """Measure actual forward progress vs commanded move duration/steps and refine walk/sprint pace."""
        if 'w' not in move or move_dur_sec < 0.25:
            return None
        is_sprint = 'shift' in move
        ms_per_step = self.ms_per_step_sprint if is_sprint else self.ms_per_step_walk
        req_steps = round(requested_steps if requested_steps is not None else (move_dur_sec * 1000.0 / ms_per_step), 2)

        # Calibrate empirical walk/sprint visual expansion rate only on clean, low-rotation unobstructed moves,
        # and enforce physical monotonicity (unobstructed sprint flow cannot be slower than walk flow).
        clean_camera = abs_pan_pct <= 20.0 and abs_tilt_pct <= 25.0
        if not stuck and clean_camera and forward_flow >= 0.012:
            rate = forward_flow / move_dur_sec
            accepted = True
            if is_sprint:
                if self.flow_rate_walk > 0.005 and rate < self.flow_rate_walk * 1.05:
                    accepted = False
                else:
                    self.flow_rate_sprint = rate if self.flow_rate_sprint <= 0 else (0.75 * self.flow_rate_sprint + 0.25 * rate)
            else:
                if self.flow_rate_sprint > 0.005 and rate > self.flow_rate_sprint * 0.95:
                    accepted = False
                else:
                    self.flow_rate_walk = rate if self.flow_rate_walk <= 0 else (0.75 * self.flow_rate_walk + 0.25 * rate)
            if accepted:
                self.move_samples += 1
                if self.flow_rate_walk > 0.005 and self.flow_rate_sprint > 0.005:
                    ratio = _clamp(self.flow_rate_sprint / self.flow_rate_walk, 1.25, 2.5)
                    self.ms_per_step_sprint = _clamp(self.ms_per_step_walk / ratio, _MIN_SPRINT_MS, _MAX_SPRINT_MS)
                self._save()

        ref_rate = (self.flow_rate_sprint if is_sprint else self.flow_rate_walk) or (0.045 if is_sprint else 0.025)
        if stuck or world_shift < 0.015:
            efficiency = 0.0
        elif forward_flow > 0.003:
            efficiency = _clamp(forward_flow / max(0.01, ref_rate * move_dur_sec), 0.1, 1.25)
        else:
            # Fallback to world_shift when forward radial expansion is weak in flat corridors.
            efficiency = _clamp(world_shift / max(0.02, 0.04 * min(1.5, move_dur_sec)), 0.15, 1.0)
        est_moved = round(req_steps * min(1.0, efficiency), 2)
        status = 'blocked_or_snagged' if (stuck or efficiency < 0.30) else ('partial' if efficiency < 0.65 else 'clear')
        return {
            'mode': 'sprint' if is_sprint else 'walk',
            'requested_steps': req_steps,
            'est_steps_moved': est_moved,
            'efficiency': round(efficiency, 2),
            'status': status,
        }

    def resolve_policy(
        self,
        policy: LivePolicy,
        *,
        look_at: list[float] | None = None,
        turn_deg: list[float] | None = None,
        move_steps: float | None = None,
    ) -> tuple[LivePolicy, dict[str, Any] | None]:
        """Compile semantic look_at / turn_deg / move_steps into calibrated raw counts and move_ms."""
        if not look_at and not turn_deg and move_steps is None:
            return policy, None

        dx = policy.camera_dx
        dy = policy.camera_dy
        cam_ms = policy.camera_ms
        move_ms = policy.move_ms
        meta: dict[str, Any] = {}

        if look_at is not None and len(look_at) == 2:
            nx = _clamp(float(look_at[0]), 0.0, 1.0)
            ny = _clamp(float(look_at[1]), 0.0, 1.0)
            dx = int(round(_clamp((nx - 0.5) * self.counts_per_screen_x, -1400.0, 1400.0)))
            dy = int(round(_clamp((ny - 0.5) * self.counts_per_screen_y * 0.72, -320.0, 320.0)))
            meta['camera'] = {'mode': 'look_at', 'target': [round(nx, 3), round(ny, 3)], 'resolved_dx_dy': [dx, dy]}
        elif turn_deg is not None and len(turn_deg) == 2:
            yaw_deg = _clamp(float(turn_deg[0]), -180.0, 180.0)
            pitch_deg = _clamp(float(turn_deg[1]), -60.0, 60.0)
            # Compile yaw directly from ground-truth counts_per_360 (zero HFOV guesswork!).
            dx = int(round(_clamp((yaw_deg / 360.0) * self.counts_per_360, -1800.0, 1800.0)))
            dy = int(round(_clamp((pitch_deg / _DEFAULT_VFOV_DEG) * self.counts_per_screen_y, -500.0, 500.0)))
            meta['camera'] = {'mode': 'turn_deg', 'deg': [round(yaw_deg, 1), round(pitch_deg, 1)], 'resolved_dx_dy': [dx, dy]}

        if look_at is not None or turn_deg is not None:
            mag = max(abs(dx), abs(dy) * 2)
            cam_ms = int(_clamp(110 + mag * 0.28, 120, 620)) if mag > 0 else policy.camera_ms

        if move_steps is not None and policy.move:
            steps = _clamp(float(move_steps), 0.5, 15.0)
            is_sprint = 'shift' in policy.move
            ms_per = self.ms_per_step_sprint if is_sprint else self.ms_per_step_walk
            move_ms = int(round(_clamp(steps * ms_per, 180.0, 4000.0)))
            meta['move'] = {'steps': round(steps, 2), 'mode': 'sprint' if is_sprint else 'walk', 'resolved_move_ms': move_ms}

        updated = policy.model_copy(update={'camera_dx': dx, 'camera_dy': dy, 'camera_ms': cam_ms, 'move_ms': move_ms})
        return updated, (meta or None)

    def telemetry(self) -> dict[str, Any]:
        return {
            'counts_per_360': round(self.counts_per_360, 0),
            'counts_per_90deg': round(self.counts_per_90deg, 0),
            'calibrated_360': self.calibrated_360,
            'est_hfov_deg': self.est_hfov_deg,
            'est_counts_per_screen_x': round(self.counts_per_screen_x, 0),
            'est_counts_per_screen_y': round(self.counts_per_screen_y, 0),
            'cal_samples_xy': [self.samples_x, self.samples_y],
            'move_ruler': f'1 step(~1.5m)={round(self.ms_per_step_walk)}ms walk / {round(self.ms_per_step_sprint)}ms sprint',
            'move_samples': self.move_samples,
        }
