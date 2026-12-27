"""Game-agnostic 5Hz ROI telemetry, frame-motion stuck detector, and keyframe ring buffer."""
from __future__ import annotations

from collections import deque
import threading
import time
from typing import Any

import numpy as np

from .capture import Frame
from .contracts import Box, InputSummary
from .frame_metrics import (
    FlightKeyframe,
    FlightSample,
    RoiMetrics,
    downsample_gray as _downsample_gray,
    estimate_camera_and_world_shift,
    estimate_forward_expansion,
    estimate_pan_and_world_shift,
    estimate_pan_shift_pct,
    measure_ui_prompt_score,
    probe_roi,
)
from .session import encode_frame_jpeg

_STUCK_MOTION_THRESHOLD = 0.015
_STUCK_HOLD_SEC = 0.60


class FlightRecorder:
    """Thread-safe rolling telemetry + motion stuck detector + keyframe recorder."""

    def __init__(
        self,
        image_size: tuple[int, int],
        *,
        window_sec: float = 15.0,
        max_keyframes: int = 4,
        sample_interval_sec: float = 0.20,
        max_encode_width: int = 960,
        jpeg_quality: int = 72,
        stuck_motion_threshold: float = _STUCK_MOTION_THRESHOLD,
        stuck_hold_sec: float = _STUCK_HOLD_SEC,
    ) -> None:
        self._image_size = image_size
        self._window_sec = max(5.0, float(window_sec))
        self._max_keyframes = max(1, min(8, int(max_keyframes)))
        self._sample_interval = max(0.08, float(sample_interval_sec))
        self._max_encode_width = max(320, int(max_encode_width))
        self._jpeg_quality = max(40, min(95, int(jpeg_quality)))
        self._stuck_threshold = max(0.002, float(stuck_motion_threshold))
        self._stuck_hold_sec = max(0.25, float(stuck_hold_sec))

        self._lock = threading.Lock()
        self._origin = time.monotonic()
        self._last_sample_at = 0.0
        self._probe_rois: dict[str, Box] = {}
        self._samples: deque[FlightSample] = deque(maxlen=180)
        self._keyframes: deque[FlightKeyframe] = deque(maxlen=self._max_keyframes * 3)
        self._last_bars: dict[str, float] = {}
        self._last_bar_valid: dict[str, bool] = {}
        self._verified_bar_peaks: dict[str, float] = {}
        self._last_luma: float | None = None
        self._start_thumb: np.ndarray | None = None
        self._prev_thumb: np.ndarray | None = None
        self._events: deque[str] = deque(maxlen=40)

        self._move_monitor_active = False
        self._monitor_forward = False
        self._move_monitor_until = 0.0
        self._move_grace_until = 0.0
        self._low_motion_since: float | None = None
        self._no_fwd_since: float | None = None
        self.stuck_event = threading.Event()
        self.danger_event = threading.Event()
        self._danger_reason = ''
        self._cum_forward_flow = 0.0

        self._prompt_monitor_active = False
        self._prompt_roi: Box | None = None
        self._prompt_baseline: float | None = None
        self._prompt_streak = 0
        self._last_prompt_check_at = 0.0
        self._last_prompt_score = 0.0
        self.prompt_event = threading.Event()

    def reset_round(
        self,
        probe_rois: dict[str, Box] | None = None,
        *,
        monitor_move: bool = False,
        monitor_forward: bool = False,
        move_duration_sec: float = 0.0,
        grace_sec: float = 0.45,
        monitor_prompt: bool = False,
        prompt_roi: Box | None = None,
    ) -> None:
        now = time.monotonic()
        with self._lock:
            self._origin = now
            self._last_sample_at = 0.0
            if probe_rois is not None:
                self._probe_rois = dict(probe_rois)
            self._samples.clear()
            self._keyframes.clear()
            self._last_bars.clear()
            self._last_bar_valid.clear()
            self._verified_bar_peaks.clear()
            self._last_luma = None
            self._start_thumb = None
            self._prev_thumb = None
            self._events.clear()
            self._move_monitor_active = bool(monitor_move)
            self._monitor_forward = bool(monitor_forward) and bool(monitor_move)
            eff_grace = max(0.0, float(grace_sec))
            if move_duration_sec > 0:
                eff_grace = min(eff_grace, max(0.20, float(move_duration_sec) * 0.30))
            self._move_grace_until = now + eff_grace
            self._move_monitor_until = (now + float(move_duration_sec)) if move_duration_sec > 0 else float('inf')
            self._low_motion_since = None
            self._no_fwd_since = None
            self.stuck_event.clear()
            self.danger_event.clear()
            self._danger_reason = ''
            self._cum_forward_flow = 0.0
            self._prompt_monitor_active = bool(monitor_prompt)
            self._prompt_roi = prompt_roi
            self._prompt_baseline = None
            self._prompt_streak = 0
            self._last_prompt_check_at = 0.0
            self._last_prompt_score = 0.0
            self.prompt_event.clear()

    def set_probe_rois(self, probe_rois: dict[str, Box]) -> None:
        with self._lock:
            self._probe_rois = dict(probe_rois)

    def is_stuck(self) -> bool:
        return self.stuck_event.is_set()

    def is_prompt_detected(self) -> bool:
        return self.prompt_event.is_set()

    def danger_reason(self) -> str:
        with self._lock:
            return self._danger_reason if self.danger_event.is_set() else ''

    def verified_bar_names(self, *, min_fill: float = 0.0) -> set[str]:
        with self._lock:
            return {k for k, v in self._verified_bar_peaks.items() if v >= min_fill}

    def capture_boundary_frame(self, frame: Frame | None, *, as_start: bool = False) -> None:
        """Synchronously record a round start/end thumbnail without waiting for 5Hz throttling."""
        if frame is None:
            return
        thumb = _downsample_gray(frame.pixels)
        with self._lock:
            if as_start or self._start_thumb is None:
                self._start_thumb = thumb
            self._prev_thumb = thumb

    def record_summary(self, summary: InputSummary) -> None:
        """Attach driver mode switches and reflex logs harvested on the control thread."""
        if not (summary.mode_switches or summary.reflex_log or summary.active_mode):
            return
        with self._lock:
            t_sec = round(time.monotonic() - self._origin, 2)
            if summary.mode_switches:
                self._events.append(f't={t_sec}s mode:{",".join(summary.mode_switches[-2:])}')
            if summary.reflex_log:
                self._events.append(f't={t_sec}s rfx:{",".join(summary.reflex_log[-2:])}')
            if self._samples:
                last = self._samples[-1]
                self._samples[-1] = FlightSample(
                    t_sec=last.t_sec,
                    arena_luma=last.arena_luma,
                    motion=last.motion,
                    probes=last.probes,
                    active_mode=summary.active_mode or last.active_mode,
                    mode_switches=tuple((*last.mode_switches, *summary.mode_switches)[-4:]),
                    reflex_log=tuple((*last.reflex_log, *summary.reflex_log)[-4:]),
                )

    def _record_probe_events_unlocked(
        self, t_sec: float, probes_brief: dict[str, dict[str, float]], bar_valid_map: dict[str, bool]
    ) -> str:
        reason = ''
        for name, m in probes_brief.items():
            cur_bar, prev_bar = m['bar'], self._last_bars.get(name)
            cur_valid, prev_valid = bool(bar_valid_map.get(name, False)), bool(self._last_bar_valid.get(name, False))
            if cur_valid:
                self._verified_bar_peaks[name] = max(cur_bar, self._verified_bar_peaks.get(name, 0.0))
            if prev_bar is not None and (prev_valid or cur_valid) and (prev_bar - cur_bar) >= 0.14:
                ev = f'bar_drop:{name}({prev_bar:.2f}->{cur_bar:.2f})'
                self._events.append(f't={t_sec}s {ev}')
                reason = reason or ev
            lname = name.lower()
            if (('player' in lname and 'hp' in lname) or lname in ('player_hp', 'hp', 'health')) and prev_bar is not None:
                drop = prev_bar - cur_bar
                # Gate danger wakeup on genuine left-anchored HUD bar presence to prevent stair/rock false alarms.
                hud_ok = prev_valid and (cur_valid or cur_bar <= 0.01)
                crossed_low = hud_ok and cur_valid and prev_bar > 0.48 and 0.02 < cur_bar <= 0.48
                critical_hit = hud_ok and cur_valid and cur_bar <= 0.32 and drop >= 0.05
                big_drop = hud_ok and drop >= 0.22 and (cur_valid or prev_bar >= 0.25)
                if not self.danger_event.is_set() and (big_drop or crossed_low or critical_hit):
                    self._danger_reason = f'player_hp_danger:{name}({prev_bar:.2f}->{cur_bar:.2f})'
                    self.danger_event.set()
                    self._events.append(f't={t_sec}s {self._danger_reason}')
                    reason = self._danger_reason
            self._last_bars[name] = cur_bar
            self._last_bar_valid[name] = cur_valid
        return reason

    def record_frame(self, frame: Frame, summary: InputSummary | None = None) -> None:
        now = time.monotonic()
        # Fast 25Hz interact-prompt brake check runs ahead of 5Hz telemetry throttling.
        prompt_fired = False
        prompt_score = 0.0
        with self._lock:
            check_prompt = (
                self._prompt_monitor_active
                and not self.prompt_event.is_set()
                and (now - self._last_prompt_check_at) >= 0.04
            )
            prompt_roi = self._prompt_roi
            if check_prompt:
                self._last_prompt_check_at = now
        if check_prompt:
            prompt_score = measure_ui_prompt_score(frame.pixels, self._image_size, prompt_roi)
            with self._lock:
                self._last_prompt_score = prompt_score
                if self._prompt_baseline is None:
                    self._prompt_baseline = prompt_score
                else:
                    # Fire on a crisp localized UI keycap surge above the round-start baseline.
                    threshold = max(self._prompt_baseline * 1.65 + 0.0012, 0.0018)
                    if prompt_score >= threshold:
                        self._prompt_streak += 1
                        if self._prompt_streak >= 2:
                            self.prompt_event.set()
                            prompt_fired = True
                    else:
                        self._prompt_streak = 0
                        self._prompt_baseline = 0.85 * self._prompt_baseline + 0.15 * prompt_score

        with self._lock:
            has_activity = bool(summary and (summary.mode_switches or summary.reflex_log)) or prompt_fired
            if not has_activity and (now - self._last_sample_at) < self._sample_interval:
                return
            self._last_sample_at = now
            rois = dict(self._probe_rois)
            t_sec = round(now - self._origin, 2)

        full_box = Box(x=0, y=0, width=max(1, self._image_size[0]), height=max(1, self._image_size[1]))
        arena_luma = probe_roi(frame.pixels, self._image_size, full_box).luma
        thumb = _downsample_gray(frame.pixels)
        probes_brief: dict[str, dict[str, float]] = {}
        bar_valid_map: dict[str, bool] = {}
        key_reason = ''

        for name, box in rois.items():
            metrics = probe_roi(frame.pixels, self._image_size, box)
            probes_brief[name] = metrics.to_brief()
            bar_valid_map[name] = metrics.bar_valid

        with self._lock:
            if self._start_thumb is None:
                self._start_thumb = thumb
            step_ff = 0.0
            step_ws = 0.0
            if self._prev_thumb is not None and self._prev_thumb.shape == thumb.shape:
                h_cut = max(4, int(thumb.shape[0] * 0.6))
                motion = round(float(np.abs(thumb[:h_cut, :] - self._prev_thumb[:h_cut, :]).mean()) / 255.0, 4)
                if self._move_monitor_active and self._move_grace_until <= now <= self._move_monitor_until:
                    step_ff = estimate_forward_expansion(self._prev_thumb, thumb)
                    self._cum_forward_flow += step_ff
                    if self._monitor_forward and step_ff < 0.008:
                        _, _, step_ws = estimate_camera_and_world_shift(self._prev_thumb, thumb)
            else:
                motion = 0.0
            self._prev_thumb = thumb

            if self._last_luma is not None and (self._last_luma - arena_luma) >= 0.08:
                key_reason = f'dark_drop({self._last_luma:.2f}->{arena_luma:.2f})'
                self._events.append(f't={t_sec}s {key_reason}')
            self._last_luma = arena_luma

            probe_reason = self._record_probe_events_unlocked(t_sec, probes_brief, bar_valid_map)
            if probe_reason and (not key_reason or probe_reason.startswith('player_hp_danger:')):
                key_reason = probe_reason

            if (
                self._move_monitor_active
                and not self.stuck_event.is_set()
                and self._move_grace_until <= now <= self._move_monitor_until
            ):
                if motion < self._stuck_threshold:
                    if self._low_motion_since is None:
                        self._low_motion_since = now
                    elif (now - self._low_motion_since) >= self._stuck_hold_sec:
                        self.stuck_event.set()
                        ev = f'stuck_obstacle(mot={motion:.3f})'
                        self._events.append(f't={t_sec}s {ev}')
                        key_reason = ev
                else:
                    self._low_motion_since = None

                if self._monitor_forward and not self.stuck_event.is_set():
                    if step_ff < 0.008 and step_ws < 0.028:
                        if self._no_fwd_since is None:
                            self._no_fwd_since = now
                        elif (now - self._no_fwd_since) >= max(0.80, self._stuck_hold_sec):
                            self.stuck_event.set()
                            ev = f'stuck_obstacle(no_fwd_progress:ff={step_ff:.3f},ws={step_ws:.3f})'
                            self._events.append(f't={t_sec}s {ev}')
                            key_reason = ev
                    else:
                        self._no_fwd_since = None

            if prompt_fired:
                ev = f'interact_prompt(score={prompt_score:.4f})'
                self._events.append(f't={t_sec}s {ev}')
                key_reason = ev

            if summary and summary.mode_switches:
                ev = f'mode:{",".join(summary.mode_switches[-2:])}'
                self._events.append(f't={t_sec}s {ev}')
                if not key_reason:
                    key_reason = ev

            if not self._keyframes:
                key_reason = key_reason or 'round_start'

            sample = FlightSample(
                t_sec=t_sec,
                arena_luma=arena_luma,
                motion=motion,
                probes=probes_brief,
                active_mode=summary.active_mode if summary else '',
                mode_switches=tuple(summary.mode_switches) if summary else (),
                reflex_log=tuple(summary.reflex_log) if summary else (),
            )
            self._samples.append(sample)
            cutoff = t_sec - self._window_sec
            while self._samples and self._samples[0].t_sec < cutoff:
                self._samples.popleft()

        if key_reason:
            b64, w, h = encode_frame_jpeg(frame.pixels, max_width=self._max_encode_width, quality=self._jpeg_quality)
            with self._lock:
                self._keyframes.append(FlightKeyframe(t_sec=t_sec, reason=key_reason, b64_data=b64, width=w, height=h))

    def snapshot(self, *, latest_b64: str = '', latest_size: tuple[int, int] = (0, 0)) -> tuple[dict[str, Any], list[FlightKeyframe]]:
        with self._lock:
            samples = [s.to_brief() for s in self._samples]
            motions = [s.motion for s in self._samples if s.t_sec >= 0.2]
            avg_motion = round(sum(motions) / len(motions), 4) if motions else 0.0
            pan_shift_pct, tilt_shift_pct, world_shift = (
                estimate_camera_and_world_shift(self._start_thumb, self._prev_thumb)
                if (self._start_thumb is not None and self._prev_thumb is not None)
                else (0.0, 0.0, 0.0)
            )
            stuck = self.stuck_event.is_set()
            prompt_detected = self.prompt_event.is_set()
            danger = self._danger_reason if self.danger_event.is_set() else ''
            cum_flow = round(self._cum_forward_flow, 4)
            events = list(self._events)
            kfs = list(self._keyframes)
            max_kf = self._max_keyframes

        selected: list[FlightKeyframe]
        if len(kfs) <= max_kf:
            selected = kfs
        else:
            idxs = sorted({round(i * (len(kfs) - 1) / (max_kf - 1)) for i in range(max_kf)})
            selected = [kfs[i] for i in idxs]

        if latest_b64 and (not selected or selected[-1].b64_data != latest_b64):
            if len(selected) >= max_kf:
                selected = selected[-(max_kf - 1):] if max_kf > 1 else []
            t_last = samples[-1]['t'] if samples else 0.0
            selected.append(FlightKeyframe(t_sec=t_last, reason='latest', b64_data=latest_b64, width=latest_size[0], height=latest_size[1]))

        summary: dict[str, Any] = {
            'sample_count': len(samples),
            'avg_motion': avg_motion,
            'pan_shift_pct': pan_shift_pct,
            'tilt_shift_pct': tilt_shift_pct,
            'world_shift': world_shift,
            'forward_flow': cum_flow,
            'stuck': stuck,
            'prompt_detected': prompt_detected,
            'danger_reason': danger,
            'events': events[-16:],
            'recent_samples': samples[-10:],
            'keyframe_reasons': [f't={k.t_sec}s:{k.reason}' for k in selected],
        }
        return summary, selected
