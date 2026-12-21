"""Continuous 125Hz game controls with 2D camera servo, action chunks, and local combat reflexes."""
from __future__ import annotations

from threading import Event
from time import perf_counter

from ..contracts import ComputerUseError
from .action_space import CombatReflex, TrackerConfig
from .camera_servo import SensitivityCalibrator
from .camera_motion import CameraMotion, resolve_camera_intent
from .chunk_runner import ChunkRunner
from .cooperation import CooperativePlay
from .cue_diagnostics import merge_dispatch_skips
from .short_horizon import ShortHorizon, WRITER_TICK_MS
from .travel import Travel
from .visual_events import VisualEvents
from .directions import STANDARD
from .drive_dispatch import apply_controls, end_hold
from .drive_tick import advance_drive
from .drive_feedback import DriveFeedback
from .drive_reactions import DriveReactions
from .drive_reporting import build_drive_snapshot, build_drive_stats
from .drive_contracts import (
    Drive, DriveMatch, LIVE_EDGE_MAX_AGE, LIVE_FRAME_GAP_TOLERANCE,
    SEARCH_STEP_COUNTS,
)


class DriveScheduler:
    """Apply each new policy on its first local evaluation, preserving unchanged inputs."""

    def __init__(self, device, inputs, origin, scope, *, clock=perf_counter, detector=None, on_depletion=None,
                 short: ShortHorizon | None = None, initial_counts_per_half: float | None = None):
        self.short = short
        self.partner = CooperativePlay(inputs, scope.controls) if getattr(inputs, 'player', None) is not None else None
        self.device, self.inputs, self.origin, self.scope, self.clock = device, inputs, origin, scope, clock
        self.detector = detector
        cfg = getattr(scope, 'combat_reflex', None) or CombatReflex()
        self.tracker_cfg: TrackerConfig = getattr(scope, 'tracker', None) or TrackerConfig()
        self.camera = CameraMotion(track_pitch=self.tracker_cfg.pitch_enabled)
        self.calibrator = SensitivityCalibrator()
        if initial_counts_per_half and 80.0 <= float(initial_counts_per_half) <= 900.0:
            self.calibrator.counts_per_half = float(initial_counts_per_half)
            gain = max(900.0, min(3200.0, float(initial_counts_per_half) * 2.2))
            self.camera.servo.apply_calibration(gain, gain * 0.65)
        self.chunks = ChunkRunner()
        self.reactions = DriveReactions(self.chunks, cfg, on_depletion, camera=self.camera)

        self.stop_reason = self.next_deadline = self.started = self.pending = self.drive = None
        self.suppressed = []
        self.blocked_controls = frozenset()
        self.take_over_frame: int | None = None
        self.measured_chunk: int | None = None
        self.generation = self.applied_seq = self.last_seq = 0
        self.down: set[str] = set()
        self.feedback = DriveFeedback(clock)
        self.travel = Travel()
        self.last_tick = self.next_press = self.release_at = 0.0
        self._policy_started_at = 0.0
        self._stillness_wake_at: float | None = None
        self._stillness_wake_effect: str = 'stopped_on_stillness'
        self._stillness_resume_pending: bool = False
        self._stillness_turn_end: float = 0.0
        self._stillness_refreshed_gen: int = 0
        self._cue_refreshed_gen: int = 0
        self._turn_align_sec: float = 0.0
        self._yaw_since_move = self._facing_align_until = 0.0
        self._arrived = self.visible = self.coasting = self.searching = False
        self._consecutive_searches = self.seen = self.turns = self.overlap = self.pulses = self.losses = self.recovered = 0
        self.last_turn = self.paused_at = self.lost_at = self.scan_until = self.last_interrupt = None
        self.control_epoch = Event()
        self.visual = VisualEvents()
        self.max_pause = 0.0
        self.aim_disabled = self.button_released = False
        self.interrupts = self.reviews_discarded = 0
        self.max_turn_gap = self.max_age = self.active_time = self.turn_time = self.idle = self.max_idle = 0.0
        self.directions = short.directions if short else STANDARD
        self.last_match: DriveMatch | None = None
        self.last_cue_diagnostics: list[dict] = []

    @property
    def finished(self):
        return False

    @property
    def held(self):
        return bool(self.down)

    @property
    def search_step(self) -> float:
        if self.last_match and self.last_match.counts_per_revolution:
            return self.last_match.counts_per_revolution / 4
        return SEARCH_STEP_COUNTS

    @property
    def search_settling(self) -> bool:
        d = self.drive
        return bool(
            not self.visual.urgent and d is not None and d.view == 'search' and not d.keys and self.scan_until is None
            and abs(self.camera.yaw_sent) < self.search_step * 0.55
        )

    @property
    def policy_started_at(self):
        return self._policy_started_at

    def awaiting_feedback_frame(self, captured: float) -> bool:
        if not self.drive or self.paused_at is not None or not self._policy_started_at:
            return False
        if self.visual.urgent:
            return False
        if self._stillness_wake_at is not None and captured < self._stillness_wake_at:
            return True
        duration = self.drive.review_delay_ms
        # While local protection is armed, start the next review as soon as we have
        # feedback on the opening move. Preserve explicit timing and temporal studies.
        if (self.short and self.short.motion and self.generation == self.short.generation
                and self.drive.review_ms is None and not self.drive.observe_motion):
            duration = min(duration, 150)
        # Use capture time so a buffered pre-motion image cannot satisfy the wait.
        return bool(duration and captured < self._policy_started_at + duration / 1000)

    def release(self):
        self.control_epoch.set()
        self.chunks.clear()
        self.reactions.interrupted()
        errors = []
        for key in sorted(self.down):
            try:
                end_hold(self, key)
            except Exception as exc:
                errors.append(f'{key}: {exc}')
        if errors:
            raise ComputerUseError('Failed to release gameplay input: ' + ', '.join(errors))

    def suspend(self, now: float | None = None) -> None:
        """Release held gameplay inputs while waiting for the target window to return to foreground."""
        at = self.clock() if now is None else now
        if self.paused_at is None:
            self.paused_at = at
        self._suspend_edges(at)

    def _suspend_edges(self, now):
        """Physical input freshness only. Keep the policy and its original deadlines."""
        if not self.down:
            return
        self.feedback.interrupt(self.generation, 'input_unavailable', self.chunks, self.down)
        self.interrupts += 1
        self.last_interrupt = 'input_unavailable'
        self.paused_at = now
        for key in sorted(self.down):
            end_hold(self, key)

    def tick(self, signal, revision, tuning, cancelled):
        now = self.clock()
        if cancelled():
            self.stop_reason = 'cancelled'
            return
        if self.started is not None and self.scope.max_ms is not None and (now - self.started) * 1000 >= self.scope.max_ms:
            self.stop_reason = 'duration'
            return
        # No scene matching in continuous mode. A late capture can postpone an
        # edge, but never invalidate the Actor's policy, clock or pending review.
        if not signal or signal.revision != revision or tuning.paused or not signal.captured <= signal.arrived <= now:
            self.next_deadline = None
            if tuning.paused or now - self.last_tick >= LIVE_FRAME_GAP_TOLERANCE:
                self._suspend_edges(now)
            return
        if now - signal.captured > LIVE_EDGE_MAX_AGE:
            self.next_deadline = None
            if now - signal.captured >= LIVE_FRAME_GAP_TOLERANCE:
                self._suspend_edges(now)
            return
        match: DriveMatch = signal.match
        if self.paused_at is not None:
            self.max_pause = max(self.max_pause, now - self.paused_at)
            self.paused_at = None
        if self.pending and match.generation == self.pending[0]:
            previous = self.drive
            self.generation, raw_drive = self.pending
            area = getattr(self.scope, 'area', None)
            viewport_w = int(area['width'] if isinstance(area, dict) else area.width) if area is not None else 1280
            cpr = match.counts_per_revolution or (
                self.detector.panorama.estimate if self.detector is not None else None
            )
            self.drive, self._turn_align_sec = resolve_camera_intent(
                raw_drive,
                viewport_width=viewport_w,
                counts_per_half=self.calibrator.counts_per_half,
                counts_per_revolution=cpr,
            )
            if self.short:
                receipt = self.short.receipts.get(self.generation)
                if receipt is not None:
                    receipt.activate(round((now-self.origin)*1000), self.down)
                if self.partner:
                    self.partner.receipt = receipt
                self.directions = self.short.directions
                self.reactions.movement = self.feedback.movement = self.directions.keys
            self.travel.activate(self.generation, self.drive, self.feedback.movement, now)
            self.feedback.presses.clear()
            self.pending = None
            self.applied_seq = signal.seq
            self.seen = 0
            self.lost_at = self.scan_until = None
            self.aim_disabled = self.button_released = False
            self._policy_started_at = now
            self._stillness_wake_at = None
            self._stillness_resume_pending = False
            self._stillness_turn_end = 0.0
            self._stillness_refreshed_gen = 0
            self._cue_refreshed_gen = 0
            self._arrived = False
            self._consecutive_searches = (
                self._consecutive_searches + 1 if (self.drive and self.drive.view == 'search' and not self.drive.keys) else 0
            )
            if not self.drive or not self.drive.button or self.drive.view == 'search':
                self._facing_align_until = 0.0
            self.camera.reset()
            revoked = self.take_over_frame is not None and self.chunks.take_over(self.take_over_frame)
            self.take_over_frame = None
            keep = not revoked and previous is not None and previous.cues == self.drive.cues
            self.reactions.arm(self.drive, now, continuing_cues=keep, generation=self.generation,
                               measured_chunk=self.measured_chunk == self.generation)
            if self.started is None:
                self.started = self.last_tick = now
        if self.reactions.observe_status(signal, now):
            self.button_released = self.reactions.config.on_hit == 'release'
            self.visual.publish('status_changed', signal, self.generation,
                                effect='end_button' if self.button_released else self.reactions.config.on_hit)
        d = self.drive
        if signal.seq == self.last_seq and self.next_deadline and now < self.next_deadline:
            return
        if self.short:
            self.short.resource_blocks = frozenset(key for r in match.resources for key in r.unavailable)
        if signal.seq != self.last_seq:
            self.last_seq = signal.seq
            self.last_match = match
            if match.cue_diagnostics and match.generation == self.generation:
                self.last_cue_diagnostics = merge_dispatch_skips(
                    match.cue_diagnostics, self.chunks.cue_events, self.generation
                )
            reaction = None
            if d and match.generation == self.generation:
                if match.motion_sample is not None:
                    self.feedback.observe_motion(self.generation, signal.seq, match.motion_sample)
                unavailable = (self.short.unavailable(self.control_epoch, now, LIVE_EDGE_MAX_AGE)
                               if self.short else frozenset())
                loss = self.reactions.observe_loss(signal, now)
                if loss:
                    self.visual.publish('gauge_lost', signal, self.generation, effect=loss)
                    if self.short:
                        self.short.retire_measured_choices(self.generation)
                reaction = self.reactions.observe(d, signal, now, pending=self.pending is not None,
                                                  unavailable=unavailable)
            if reaction in ('enter', 'refresh', 'icon_stop'):
                # Allow at most one cue-triggered review cancellation per policy so rapid combat
                # cues never starve the remote Actor across consecutive reviews while 125Hz reflexes keep firing.
                should_refresh = reaction != 'refresh' or self._cue_refreshed_gen != self.generation
                if reaction == 'refresh' and should_refresh:
                    self._cue_refreshed_gen = self.generation
                self.visual.publish({'refresh': 'cue', 'enter': 'gauge', 'icon_stop': 'icon'}[reaction],
                                    signal, self.generation, effect=reaction,
                                    urgent=reaction == 'refresh' and should_refresh,
                                    refresh_review=should_refresh)
                self.applied_seq = signal.seq
            if reaction == 'enter' and self.short:
                self.short.entered(signal.seq, measuring=bool(self.reactions.meters))
            if reaction in ('enter', 'icon_stop'):
                self._policy_started_at = now
                self._stillness_wake_at = None
                self._stillness_resume_pending = False
                self._stillness_turn_end = 0.0
                self.camera.reset()
                self._facing_align_until = 0.0
                self.drive = d = self.reactions.replacement(d, reaction)
                self.travel.reset()
            confirmed_visual = match.offset is not None and not match.coasting
            self.seen = self.seen + 1 if confirmed_visual else 0
            self.feedback.track(match)
            in_combat_cal = bool(
                self.reactions.gauge_fired
                or (d is not None and (d.button is not None or d.chunk is not None))
                or (self.short is not None and self.short.guard is not None)
            )
            if (self.tracker_cfg.auto_calibrate and not in_combat_cal and not self.travel.stopped
                    and (match.flow_dx_norm or self.calibrator._last_dx_t is not None)):
                cpr = match.counts_per_revolution or (
                    self.detector.panorama.estimate if self.detector is not None else None
                )
                calibrated = self.calibrator.observe_flow(match.flow_dx_norm, now, counts_per_revolution=cpr)
                if calibrated is not None:
                    self.camera.servo.apply_calibration(calibrated, calibrated * 0.65)
        if (self.short and not self.pending and self.generation
                and match.generation == self.generation == self.short.generation):
            self.short.select(signal, self.control_epoch, self.chunks, now, LIVE_EDGE_MAX_AGE)
        if (d is not None and not d.cues and self.short is not None and self.short.guard is not None
                and self.short.standby_cues and self.detector is not None
                and match.generation == self.generation):
            activated = list(self.short.standby_cues)
            if self.detector.attach_cues(self.generation, activated):
                self.drive = d = d.model_copy(update={'cues': activated})
        if d is not None:
            advance_drive(self, d, signal, now, cancelled)
        elif self.generation and (self.chunks.reflex or self.down):
            # A finite Actor reaction can finish without a locomotion plan.
            self.next_deadline = now + WRITER_TICK_MS / 1000
            controls, _ = self.chunks.active_controls(now)
            apply_controls(self, sorted(controls) if self.chunks.reflex else [], None, None, now, signal, cancelled)

    def state_snapshot(self) -> dict:
        return build_drive_snapshot(self)

    def review_snapshot(self, captured=None) -> dict:
        state = self.state_snapshot()
        self.visual.acknowledge()
        state.update(self.feedback.take(self.down))
        if self.partner:
            at = self.clock() if captured is None else captured
            self.partner.align(state, round((at-self.origin)*1000), self.feedback.movement)
        return state

    def stats(self):
        stats = build_drive_stats(self)
        if self.partner:
            stats['cooperation'] = self.partner.report()
        return stats
