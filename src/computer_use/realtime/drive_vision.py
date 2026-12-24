"""Bind System-2 targets to the exact frame seen and run GPU/local 2D tracking + combat telemetry."""
from __future__ import annotations

from dataclasses import dataclass, replace
from threading import Lock
from time import perf_counter

import cv2
import numpy as np

from src.native import computer_use as native_cu
from .action_space import CombatReflex, TrackerConfig
from .camera_servo import CombatTelemetryAnalyzer
from .color_cues import ColorOnsets
from .drive import DriveMatch
from .gauge import GaugeDetector
from .gauge_session import GaugeSession
from .icon_watch import IconCatalog, IconDetector
from .motion_evidence import MotionEvidence
from .neural_tracker import VisualTargetTracker
from .panorama import Panorama
from .prompt_gate import PromptGateDetector
from .route_samples import RouteSamples
from .scene_expansion import matches_view
from .vision import Reference

TRACK_SCALES = (0.80, 1.0, 1.25)


def _review_gray(bgr):
    return cv2.resize(cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY), (96, 54), interpolation=cv2.INTER_AREA)


class StatusMonitor:
    """Detect persistent changes in a selected fixed HUD patch, without inferring their meaning."""

    def __init__(self):
        self.reference = None
        self.changed = self.revision = 0

    def observe(self, crop):
        # Compare to the last accepted state, so gradual changes also accumulate.
        # Ignore isolated flashes and small differences from rendering noise.
        h, w = crop.shape[:2]
        sample, ratio = native_cu.crop_resize_diff_ratio(
            self.reference, crop, crop_x=0, crop_y=0, crop_w=w, crop_h=h, dst_w=32, dst_h=12, threshold=32
        )
        if self.reference is None:
            self.reference = sample
            return self.revision
        self.changed = self.changed + 1 if ratio >= 0.08 else 0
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
        if x1 <= x0 or y1 <= y0:
            return False
        sample, ratio = native_cu.crop_resize_diff_ratio(
            self.baseline, bgr, crop_x=x0, crop_y=y0, crop_w=x1 - x0, crop_h=y1 - y0,
            dst_w=48, dst_h=48, threshold=28,
        )
        if self.baseline is None:
            self.baseline = sample
            return False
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
    cues: ColorOnsets | None = None
    survey: bool = False
    gauge: GaugeDetector | None = None
    icons: IconDetector | None = None
    prompt_gate: PromptGateDetector | None = None
    inspection: tuple[np.ndarray, int] | None = None
    approach_scale: float = 1.0


class DriveDetector(Reference):
    def __init__(self, observation, scope, *, clock=perf_counter):
        super().__init__(observation, ())
        del self.pixels
        self.area = scope.area
        self.hud = scope.anchor
        self.track_threshold = min(0.62, max(0.50, scope.threshold - 0.15))
        self.tracker_cfg: TrackerConfig = getattr(scope, 'tracker', None) or TrackerConfig()
        self.reflex_cfg: CombatReflex = getattr(scope, 'combat_reflex', None) or CombatReflex()
        self.clock = clock
        self.lock = Lock()
        self.reference: tuple[int, PreparedTarget | None] = (0, None)
        self._last_cues: ColorOnsets | None = None
        self.motion = MotionEvidence()
        self.route_samples = RouteSamples()
        self._direction = frozenset()
        self._movement_epoch = 0
        self._turn_until = 0.
        self.panorama = Panorama()
        self.gauges = GaugeSession()
        self._pan_dx = self._survey_epoch = self._last_epoch = 0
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

    def record_motion(self, direction, turning: bool, now: float) -> None:
        with self.lock:
            if direction != self._direction or turning:
                self._movement_epoch += 1
                self._direction = frozenset(direction)
            if turning:
                self._turn_until = now + .12

    def record_survey_turn(self, dx: int) -> None:
        with self.lock:
            self._pan_dx += dx

    def prompt_viewport(self, pixels):
        # Keep fine glyph strokes that disappear in the motion tracker's downsampled view.
        crop = self._sample(pixels, self.area)
        ratio = min(1., 1280/crop.shape[1])
        if ratio < 1:
            crop = cv2.resize(crop, None, fx=ratio, fy=ratio, interpolation=cv2.INTER_AREA)
        return crop

    def viewport(self, pixels):
        transform = self.maps.get(self.area)
        if transform is None:
            dst_w = max(1, round(self.area.width * self.scale)) if self.scale < 1.0 else self.area.width
            dst_h = max(1, round(self.area.height * self.scale)) if self.scale < 1.0 else self.area.height
            return native_cu.crop_resize_bgr(
                pixels,
                crop_x=self.area.x,
                crop_y=self.area.y,
                crop_w=self.area.width,
                crop_h=self.area.height,
                dst_w=dst_w,
                dst_h=dst_h,
            )
        crop = self._sample(pixels, self.area)
        ch, cw = crop.shape[:2]
        dst_w = max(1, round(cw * self.scale)) if self.scale < 1.0 else cw
        dst_h = max(1, round(ch * self.scale)) if self.scale < 1.0 else ch
        return native_cu.crop_resize_bgr(
            crop, crop_x=0, crop_y=0, crop_w=cw, crop_h=ch, dst_w=dst_w, dst_h=dst_h
        )

    def _excluded_hud(self):
        # A user-specified fixed HUD patch can duplicate the moving target.
        # Exclude it from object tracking, without comparing scene appearance.
        if self.hud is None:
            return None
        x = self.hud.x - self.area.x
        y = self.hud.y - self.area.y
        right, bottom = x + self.hud.width, y + self.hud.height
        if right <= 0 or bottom <= 0 or x >= self.area.width or y >= self.area.height:
            return None
        return tuple(round(v*self.scale) for v in (max(0,x), max(0,y), right, bottom))

    def learn_icons(self, frame, catalog, samples):
        for sample in samples:
            sample.region.check(self.area.width, self.area.height)
        return catalog.updated(samples, self.viewport(frame.pixels), self.scale)

    def prepare(self, frame, drive, *, catalog: IconCatalog | None = None,
                inspection_yaw: int = 0) -> PreparedTarget | None:
        icons = IconDetector(catalog or IconCatalog(), drive.icon_watch, self.scale) if drive.icon_watch else None
        cues = ColorOnsets(drive.cues, self.scale) if drive.cues else None
        bgr = self.viewport(frame.pixels) if drive.on_gauge is not None or drive.view == 'track' else None
        gauge = (GaugeDetector(drive.on_gauge, self.scale, review_bgr=bgr)
                 if drive.on_gauge is not None else None)
        prompt_gate = (
            PromptGateDetector(
                drive.chunk_prompt,
                area_size=(self.area.width, self.area.height),
                source_frame=getattr(frame, 'seq', -1),
                source_bgr=self.prompt_viewport(frame.pixels),
            )
            if getattr(drive, 'chunk_prompt', None) is not None else None
        )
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
            survey = drive.survey and not drive.pitch
            inspection = None
            if inspection_yaw:
                inspection = _review_gray(self.viewport(frame.pixels)), inspection_yaw
            if (watcher is not None or cues is not None or survey or gauge is not None
                    or icons is not None or prompt_gate is not None or inspection is not None):
                return PreparedTarget(None, 0, watcher, cues, survey, gauge, icons, prompt_gate, inspection)
            return None
        target = drive.target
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
        return PreparedTarget(tracker, levels, watcher, cues, gauge=gauge, icons=icons, prompt_gate=prompt_gate)

    def publish(self, generation: int, prepared: PreparedTarget | None) -> None:
        with self.lock:
            # A movement change should not re-arm a sustained condition or lose
            # the history of an unchanged reaction. Only the capture thread samples it.
            previous = self.reference[1]
            prior_cues = (previous.cues if previous is not None and previous.cues else self._last_cues)
            if (prepared is not None and prepared.cues and previous is not None and previous.cues
                    and prepared.cues.cues == previous.cues.cues):
                prepared = replace(prepared, cues=previous.cues)
            elif prepared and prepared.cues and prior_cues is not None:
                prepared.cues.carry_bars(prior_cues)
            if prepared is not None and prepared.cues is not None:
                self._last_cues = prepared.cues
            elif previous is not None and previous.cues is not None:
                self._last_cues = previous.cues
            if (prepared and prepared.icons and previous and previous.icons
                    and previous.icons.watch == prepared.icons.watch
                    and previous.icons.patches and all(a is b for a, b in zip(
                        previous.icons.patches, prepared.icons.patches, strict=True))):
                prepared = replace(prepared, icons=previous.icons)
            if prepared is None or not prepared.survey:
                self._survey_epoch += 1
                self._pan_dx = 0
            self.reference = (generation, prepared)

    def settle_prompt_gate(self, generation: int) -> None:
        """Stop prompt-gate scanning for this generation once its gated chunk starts pressing."""
        with self.lock:
            current_gen, prepared = self.reference
            if current_gen == generation and prepared is not None and prepared.prompt_gate is not None:
                prepared.prompt_gate.settle()

    def attach_cues(self, generation: int, cues) -> bool:
        """Attach Actor-authorized standby combat cues onto an active generation that has none yet."""
        if not cues:
            return False
        with self.lock:
            current_gen, prepared = self.reference
            if current_gen != generation:
                return False
            if prepared is not None and prepared.cues is not None:
                return False
            onsets = ColorOnsets(list(cues), self.scale)
            if self._last_cues is not None:
                onsets.carry_bars(self._last_cues)
            self._last_cues = onsets
            updated = (PreparedTarget(None, 0, cues=onsets)
                       if prepared is None else replace(prepared, cues=onsets))
            self.reference = (generation, updated)
            return True

    def detect(self, pixels, *, frame_seq: int | None = None, frame_captured: float | None = None):
        with self.lock:
            generation, prepared = self.reference
            moving = bool(self._direction)
            motion_epoch, turn_until = self._movement_epoch, self._turn_until
            epoch, dx = self._survey_epoch, self._pan_dx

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
        icon_hit = None
        prompt_gate_reading = None
        cue_edges = cue_levels = cue_diagnostics = response_levels = resources = ()
        gauge = motion_sample = None

        bgr = self.viewport(pixels)
        if frame_seq is not None and frame_captured is not None:
            self.route_samples.observe(frame_seq, frame_captured, bgr)
        if prepared is not None and prepared.prompt_gate is not None:
            gate = prepared.prompt_gate
            if gate.settled and gate.last_reading is not None and gate.last_reading.generation == generation:
                prompt_gate_reading = gate.last_reading
            else:
                prompt_gate_reading = gate.observe(
                    self.prompt_viewport(pixels), generation=generation, frame=frame_seq,
                )
        if prepared is not None and prepared.survey:
            if epoch != self._last_epoch or moving:
                self.panorama.reset()
                self._last_epoch = epoch
            if not moving:
                self.panorama.observe(bgr, dx)
        if prepared is not None and prepared.tracker is not None:
            obs = prepared.tracker.update(bgr, suppress_rect=self._excluded_hud())
            offset_x = obs.offset_x
            offset_y = obs.offset_y
            box_norm = obs.box_norm
            velocity = obs.velocity
            scale_ratio = obs.scale_ratio * prepared.approach_scale
            coasting = obs.coasting
            tracker_score = obs.score
            tracker_backend = obs.backend
            tracker_provider = obs.provider
            tracker_ms = obs.latency_ms
        if prepared is not None and prepared.icons:
            icon_hit = prepared.icons.observe(bgr)
        if prepared is not None and prepared.watcher is not None:
            watch_triggered = prepared.watcher.observe(bgr)
        gauge = self.gauges.observe(bgr, self.clock(), generation, prepared.gauge if prepared else None)
        if prepared is not None and prepared.cues is not None:
            prepared.cues.observe(bgr, self.clock(), gauge_visible=self.gauges.visible(gauge))
            cue_edges = tuple(prepared.cues.edges)
            cue_levels = tuple(prepared.cues.levels.items())
            cue_diagnostics = prepared.cues.diagnostics()
            resources = tuple(prepared.cues.readings.values())
            response_levels = tuple(prepared.cues.response_levels.items())

        now = self.clock()
        if moving and now >= turn_until and not (gauge and gauge.entered and not gauge.lost):
            motion_sample = self.motion.observe(bgr, now, (generation, motion_epoch))
        else:
            self.motion.reset()
        status_crop = self._sample(pixels, self.region) if self.region else None
        if status_crop is not None:
            prev_rev = self.status.revision
            status_rev = self.status.observe(status_crop)
            hit_detected = status_rev != prev_rev

        reading = self.telemetry.observe_frame(
            bgr,
            moving=moving,
            motion_epoch=motion_epoch if now >= turn_until else None,
            target_box_norm=box_norm,
            status_crop=None,
        )
        flow_dx = reading.flow_dx_norm
        stuck = reading.stuck
        inspection_yaw = 0
        if stuck and moving and prepared is not None and prepared.inspection is not None:
            before, rate = prepared.inspection
            if matches_view(before, _review_gray(bgr)):
                inspection_yaw = rate
        sector_flow_px = reading.sector_flow_px
        threat_flash = reading.threat_flash

        match = DriveMatch(
            1., 0, 0, 1., None,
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
            motion_sample=motion_sample,
            flow_dx_norm=flow_dx,
            stuck=stuck,
            inspection_yaw=inspection_yaw,
            sector_flow_px=sector_flow_px,
            threat_flash=threat_flash,
            hit_detected=hit_detected,
            watch_triggered=watch_triggered,
            icon_hit=icon_hit,
            cue_edges=cue_edges,
            cue_levels=cue_levels, cue_diagnostics=cue_diagnostics, resources=resources,
            response_levels=response_levels,
            counts_per_revolution=self.panorama.estimate,
            panorama_matches=self.panorama.samples,
            gauge=gauge,
            prompt_gate=prompt_gate_reading,
        )
        return match, np.empty((0, 0, 4), np.uint8)
