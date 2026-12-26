"""Game-agnostic 5Hz ROI telemetry, frame-motion stuck detector, and keyframe ring buffer."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import threading
import time
from typing import Any

import numpy as np

from .capture import Frame
from .contracts import Box, InputSummary
from .frame_metrics import (
    RoiMetrics,
    downsample_gray as _downsample_gray,
    estimate_camera_and_world_shift,
    measure_ui_prompt_score,
    probe_roi,
)
from .session import encode_frame_jpeg

_STUCK_MOTION_THRESHOLD = 0.015
_STUCK_HOLD_SEC = 0.60


@dataclass(frozen=True)
class FlightSample:
    t_sec: float
    arena_luma: float
    motion: float = 0.0
    probes: dict[str, dict[str, float]] = field(default_factory=dict)
    active_mode: str = ''
    mode_switches: tuple[str, ...] = ()
    reflex_log: tuple[str, ...] = ()

    def to_brief(self) -> dict[str, Any]:
        out: dict[str, Any] = {'t': self.t_sec, 'luma': self.arena_luma, 'mot': self.motion}
        if self.active_mode:
            out['mode'] = self.active_mode
        if self.probes:
            out['probes'] = self.probes
        if self.mode_switches:
            out['sw'] = list(self.mode_switches)
        if self.reflex_log:
            out['rfx'] = list(self.reflex_log)
        return out


@dataclass(frozen=True)
class FlightKeyframe:
    t_sec: float
    reason: str
    b64_data: str
    mime_type: str = 'image/jpeg'
    width: int = 0
    height: int = 0


def estimate_pan_and_world_shift(start_thumb: np.ndarray, end_thumb: np.ndarray) -> tuple[float, float]:
    """Estimate horizontal camera pan (% width, +right/-left) and pan-aligned upper-scene translation (0..1)."""
    pan_pct, _tilt_pct, world_shift = estimate_camera_and_world_shift(start_thumb, end_thumb)
    return pan_pct, world_shift


def estimate_pan_shift_pct(start_thumb: np.ndarray, end_thumb: np.ndarray) -> float:
    """Estimate horizontal camera pan (% of screen width, +right / -left) from two grayscale thumbnails."""
    return estimate_camera_and_world_shift(start_thumb, end_thumb)[0]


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
        self._last_luma: float | None = None
        self._start_thumb: np.ndarray | None = None
        self._prev_thumb: np.ndarray | None = None
        self._events: deque[str] = deque(maxlen=40)

        self._move_monitor_active = False
        self._move_monitor_until = 0.0
        self._move_grace_until = 0.0
        self._low_motion_since: float | None = None
        self.stuck_event = threading.Event()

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
            self._last_luma = None
            self._start_thumb = None
            self._prev_thumb = None
            self._events.clear()
            self._move_monitor_active = bool(monitor_move)
            eff_grace = max(0.0, float(grace_sec))
            if move_duration_sec > 0:
                eff_grace = min(eff_grace, max(0.20, float(move_duration_sec) * 0.30))
            self._move_grace_until = now + eff_grace
            self._move_monitor_until = (now + float(move_duration_sec)) if move_duration_sec > 0 else float('inf')
            self._low_motion_since = None
            self.stuck_event.clear()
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
        key_reason = ''

        for name, box in rois.items():
            metrics = probe_roi(frame.pixels, self._image_size, box)
            probes_brief[name] = metrics.to_brief()

        with self._lock:
            if self._start_thumb is None:
                self._start_thumb = thumb
            if self._prev_thumb is not None and self._prev_thumb.shape == thumb.shape:
                h_cut = max(4, int(thumb.shape[0] * 0.6))
                motion = round(float(np.abs(thumb[:h_cut, :] - self._prev_thumb[:h_cut, :]).mean()) / 255.0, 4)
            else:
                motion = 0.0
            self._prev_thumb = thumb

            if self._last_luma is not None and (self._last_luma - arena_luma) >= 0.08:
                key_reason = f'dark_drop({self._last_luma:.2f}->{arena_luma:.2f})'
                self._events.append(f't={t_sec}s {key_reason}')
            self._last_luma = arena_luma

            for name, m in probes_brief.items():
                cur_bar = m['bar']
                prev_bar = self._last_bars.get(name)
                if prev_bar is not None and (prev_bar - cur_bar) >= 0.14:
                    ev = f'bar_drop:{name}({prev_bar:.2f}->{cur_bar:.2f})'
                    self._events.append(f't={t_sec}s {ev}')
                    if not key_reason:
                        key_reason = ev
                self._last_bars[name] = cur_bar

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
            b64, w, h = encode_frame_jpeg(
                frame.pixels,
                max_width=self._max_encode_width,
                quality=self._jpeg_quality,
            )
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
            selected.append(
                FlightKeyframe(
                    t_sec=samples[-1]['t'] if samples else 0.0,
                    reason='latest',
                    b64_data=latest_b64,
                    width=latest_size[0],
                    height=latest_size[1],
                )
            )

        summary: dict[str, Any] = {
            'sample_count': len(samples),
            'avg_motion': avg_motion,
            'pan_shift_pct': pan_shift_pct,
            'tilt_shift_pct': tilt_shift_pct,
            'world_shift': world_shift,
            'stuck': stuck,
            'prompt_detected': prompt_detected,
            'events': events[-16:],
            'recent_samples': samples[-10:],
            'keyframe_reasons': [f't={k.t_sec}s:{k.reason}' for k in selected],
        }
        return summary, selected
