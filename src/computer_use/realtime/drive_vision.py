"""Bind System-2 targets to the exact frame seen and run GPU/local 2D tracking + combat telemetry."""
from __future__ import annotations

from dataclasses import dataclass
from threading import Lock
from time import perf_counter

import cv2

from .action_space import CombatReflex, TrackerConfig
from .camera_servo import CombatTelemetryAnalyzer
from .drive import DriveMatch
from .neural_tracker import VisualTargetTracker
from .vision import AnchorDetector

TRACK_SCALES = (0.80, 1.0, 1.25)


class StatusMonitor:
    """Detect persistent changes in a selected fixed HUD patch, without inferring their meaning."""

    def __init__(self):
        self.reference = None
        self.changed = self.revision = 0

    def observe(self, crop):
        # Compare to the last accepted state, so gradual changes also accumulate.
        # Ignore isolated flashes and small differences from rendering noise.
        sample = cv2.resize(crop[:, :, :3], (32, 12), interpolation=cv2.INTER_AREA)
        if self.reference is None:
            self.reference = sample
        delta = cv2.absdiff(self.reference, sample).max(axis=2)
        self.changed = self.changed + 1 if (delta >= 32).mean() >= 0.08 else 0
        if self.changed >= 2:
            self.revision += 1
            self.changed = 0
            self.reference = sample
        return self.revision


class RegionWatchDetector:
    """60fps local visual-change reflex inside a viewport box (bobber splash, QTE zone, prompt)."""

    def __init__(self, region, *, scale: float, settle_ms: int, threshold: float, clock=perf_counter):
        self.box = (
            max(0, round(region.x * scale)),
            max(0, round(region.y * scale)),
            max(4, round(region.width * scale)),
            max(4, round(region.height * scale)),
        )
        self.settle_sec = settle_ms / 1000.0
        self.threshold = float(threshold)
        self.clock = clock
        self.armed_at = clock()
        self.baseline = None
        self.streak = 0
        self.triggered = False

    def observe(self, bgr) -> bool:
        if self.triggered:
            return True
        now = self.clock()
        if (now - self.armed_at) < self.settle_sec:
            return False
        h, w = bgr.shape[:2]
        x, y, bw, bh = self.box
        x0, y0 = min(x, max(0, w - 4)), min(y, max(0, h - 4))
        x1, y1 = min(w, x0 + bw), min(h, y0 + bh)
        crop = bgr[y0:y1, x0:x1]
        if crop.size == 0:
            return False
        sample = cv2.resize(crop, (48, 48), interpolation=cv2.INTER_AREA)
        if self.baseline is None:
            self.baseline = sample
            return False
        delta = cv2.absdiff(self.baseline, sample).max(axis=2)
        ratio = float((delta >= 28).mean())
        self.streak = self.streak + 1 if ratio >= self.threshold else 0
        if self.streak >= 2:
            self.triggered = True
        return self.triggered


@dataclass(frozen=True)
class PreparedTarget:
    """Initialized local tracker and/or watch reflex bound to a specific System-2 review frame."""

    tracker: VisualTargetTracker | None
    scale_levels: int
    watcher: RegionWatchDetector | None = None

    def __len__(self) -> int:
        return self.scale_levels


class DriveDetector(AnchorDetector):
    def __init__(self, observation, scope, *, clock=perf_counter):
        super().__init__(observation, scope.anchor)
        self.area = scope.area
        self.threshold = scope.threshold
        self.track_threshold = min(0.62, max(0.50, scope.threshold - 0.15))
        self.tracker_cfg: TrackerConfig = getattr(scope, 'tracker', None) or TrackerConfig()
        self.reflex_cfg: CombatReflex = getattr(scope, 'combat_reflex', None) or CombatReflex()
        self.clock = clock
        self.lock = Lock()
        self.reference: tuple[int, PreparedTarget | None] = (0, None)
        self._moving = False
        self.maps[self.area] = self._mapping(
            self.area,
            (observation.rect[2] - observation.rect[0], observation.rect[3] - observation.rect[1]),
        )
        self.scale = min(1.0, 640.0 / self.area.width)
        self.status = StatusMonitor()
        self.telemetry = CombatTelemetryAnalyzer(
            stuck_detection=self.tracker_cfg.stuck_detection,
            threat_detection=bool(self.tracker_cfg.threat_detection or self.reflex_cfg.on_threat_flash),
            threat_threshold=self.reflex_cfg.threat_threshold,
            clock=clock,
        )
        self.region = scope.status_region
        if self.region:
            self.maps[self.region] = self._mapping(
                self.region,
                (observation.rect[2] - observation.rect[0], observation.rect[3] - observation.rect[1]),
            )

    def set_moving(self, moving: bool) -> None:
        with self.lock:
            self._moving = moving

    def _bgr(self, pixels):
        crop = self._sample(pixels, self.area)
        bgr = cv2.cvtColor(crop, cv2.COLOR_BGRA2BGR) if crop.shape[2] == 4 else crop
        if self.scale < 1.0:
            bgr = cv2.resize(bgr, None, fx=self.scale, fy=self.scale, interpolation=cv2.INTER_AREA)
        return bgr

    def _anchor_suppress_rect(self) -> tuple[int, int, int, int] | None:
        if self.anchor is None:
            return None
        left = round((self.anchor.x - self.area.x) * self.scale)
        top = round((self.anchor.y - self.area.y) * self.scale)
        right = round((self.anchor.x + self.anchor.width - self.area.x) * self.scale)
        bottom = round((self.anchor.y + self.anchor.height - self.area.y) * self.scale)
        if right <= 0 or bottom <= 0:
            return None
        return (max(0, left), max(0, top), right, bottom)

    def prepare(self, frame, drive) -> PreparedTarget | None:
        watcher = (
            RegionWatchDetector(
                drive.watch.region,
                scale=self.scale,
                settle_ms=drive.watch.settle_ms,
                threshold=drive.watch.threshold,
                clock=self.clock,
            )
            if getattr(drive, 'watch', None) is not None else None
        )
        if drive.view != 'track' or drive.target is None:
            # Explicit search/pan clears any stale tracker so it cannot hijack camera search onto a wrong object.
            return PreparedTarget(tracker=None, scale_levels=0, watcher=watcher) if watcher is not None else None
        target = drive.target
        bgr = self._bgr(frame.pixels)
        box = (
            target.x * self.scale,
            target.y * self.scale,
            target.width * self.scale,
            target.height * self.scale,
        )
        tracker = VisualTargetTracker(
            backend=self.tracker_cfg.backend,
            coast_ms=self.tracker_cfg.coast_ms,
            correlation_threshold=self.track_threshold,
            allow_download=(self.tracker_cfg.backend == 'vittrack'),
            clock=self.clock,
        )
        tracker.init(bgr, box)
        levels = len(TRACK_SCALES) if tracker.active_backend == 'correlation_2d' else 1
        return PreparedTarget(tracker=tracker, scale_levels=levels, watcher=watcher)

    def publish(self, generation: int, prepared: PreparedTarget | None) -> None:
        with self.lock:
            self.reference = (generation, prepared)

    def detect(self, pixels):
        with self.lock:
            generation, prepared = self.reference
            moving = self._moving
        anchor, roi = super().detect(pixels)

        status_rev = self.status.revision
        hit_detected = False
        flow_dx = 0.0
        stuck = False
        threat_flash = False
        offset_x = offset_y = None
        box_norm = None
        velocity = (0.0, 0.0)
        scale_ratio = 1.0
        coasting = False
        tracker_score = 0.0
        tracker_backend = 'none'
        tracker_provider = 'none'
        tracker_ms = 0.0
        watch_triggered = False

        if anchor.score >= self.threshold:
            bgr = self._bgr(pixels)
            if prepared is not None and prepared.tracker is not None:
                obs = prepared.tracker.update(bgr, suppress_rect=self._anchor_suppress_rect())
                offset_x = obs.offset_x
                offset_y = obs.offset_y
                box_norm = obs.box_norm
                velocity = obs.velocity
                scale_ratio = obs.scale_ratio
                coasting = obs.coasting
                tracker_score = obs.score
                tracker_backend = obs.backend
                tracker_provider = obs.provider
                tracker_ms = obs.latency_ms
            if prepared is not None and prepared.watcher is not None:
                watch_triggered = prepared.watcher.observe(bgr)

            status_crop = self._sample(pixels, self.region) if self.region else None
            if status_crop is not None:
                prev_rev = self.status.revision
                status_rev = self.status.observe(status_crop)
                hit_detected = status_rev != prev_rev

            reading = self.telemetry.observe_frame(
                bgr,
                moving=moving,
                target_box_norm=box_norm,
                status_crop=None,
            )
            flow_dx = reading.flow_dx_norm
            stuck = reading.stuck
            threat_flash = reading.threat_flash

        match = DriveMatch(
            anchor.score,
            anchor.x,
            anchor.y,
            anchor.scale,
            anchor.anchor_score,
            generation,
            offset_x,
            status_rev,
            offset_y=offset_y,
            box_norm=box_norm,
            velocity=velocity,
            scale_ratio=scale_ratio,
            coasting=coasting,
            tracker_score=tracker_score,
            tracker_backend=tracker_backend,
            tracker_provider=tracker_provider,
            tracker_ms=tracker_ms,
            flow_dx_norm=flow_dx,
            stuck=stuck,
            threat_flash=threat_flash,
            hit_detected=hit_detected,
            watch_triggered=watch_triggered,
        )
        return match, roi
