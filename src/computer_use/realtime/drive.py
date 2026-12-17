"""Continuous 125Hz game controls with 2D camera servo, action chunks, and local combat reflexes."""
from __future__ import annotations

from threading import Event
from time import perf_counter

from ..contracts import ComputerUseError
from ..timed_input import Edge
from .action_space import ActionChunk, ChunkAction, CombatReflex, TrackerConfig
from .camera_servo import CameraServo2D, SensitivityCalibrator
from .chunk_runner import ChunkRunner
from .drive_contracts import (
    Drive, DriveMatch, LIVE_EDGE_MAX_AGE, LIVE_FRAME_GAP_TOLERANCE, LIVE_START_TIMEOUT,
    MAX_POLICY_PITCH_COUNTS, MAX_SEARCH_YAW_RATE, NAV_TRACKING_LOSS_TIMEOUT, SEARCH_STEP_COUNTS,
    SEARCH_SWEEP_RATE, TRACKING_LOSS_TIMEOUT, build_drive_snapshot, build_drive_stats,
    resolve_wanted_controls, select_attack_button, update_track_runaway,
)


class DriveScheduler:
    """Apply each new policy on its first local evaluation, preserving unchanged inputs."""

    def __init__(self, device, inputs, origin, scope, *, clock=perf_counter, detector=None):
        self.device, self.inputs, self.origin, self.scope, self.clock = device, inputs, origin, scope, clock
        self.detector = detector
        self.reflex_cfg: CombatReflex = getattr(scope, 'combat_reflex', None) or CombatReflex()
        self.tracker_cfg: TrackerConfig = getattr(scope, 'tracker', None) or TrackerConfig()
        self.servo = CameraServo2D()
        self.calibrator = SensitivityCalibrator()
        self.chunks = ChunkRunner()

        self.stop_reason = self.next_deadline = self.started = self.onset = self.pending = self.drive = None
        self.generation = self.applied_seq = self.last_seq = 0
        self.down: set[str] = set()
        self.direction = 1
        self.last_tick = self.next_press = self.release_at = self.x = self.y = 0.0
        self._policy_yaw_spent = self._policy_pitch_spent = self._policy_started_at = 0.0
        self._yaw_since_move = self._track_runaway_yaw = self._facing_align_until = 0.0
        self._watch_fired = self._arrived = self.visible = self.coasting = self.searching = False
        self._consecutive_searches = self.seen = self.turns = self.overlap = self.pulses = self.losses = self.recovered = 0
        self.last_turn = self.paused_at = self.lost_at = self.scan_until = self.last_interrupt = None
        self.invalidated = Event()
        self.resume_after = self.max_pause = self._tracker_ms_sum = 0.0
        self.status_revision = self.interrupts = self.reviews_discarded = self._tracker_ms_count = 0
        self.max_turn_gap = self.max_age = self.active_time = self.turn_time = self.idle = self.max_idle = 0.0
        self.hit_events = self.threat_events = self.stuck_events = 0
        self.last_match: DriveMatch | None = None

    @property
    def finished(self):
        return False

    @property
    def held(self):
        return bool(self.down)

    @property
    def search_settling(self) -> bool:
        d = self.drive
        return bool(
            d is not None and d.view == 'search' and not d.keys and self.scan_until is None
            and abs(self._policy_yaw_spent) < SEARCH_STEP_COUNTS * 0.55
        )

    def _record(self, key, down=False, dx=0, dy=0):
        ms = round((self.clock() - self.origin) * 1000)
        self.inputs.dispatched(Edge(ms, self.generation - 1, key, down, dx, dy), ms, tuple(sorted(self.down)))

    def _up(self, key):
        self.device.reflex_edge(key, False)
        self.down.remove(key)
        self._record(key)

    def release(self):
        errors = []
        for key in sorted(self.down):
            try:
                self._up(key)
            except Exception as exc:
                errors.append(f'{key}: {exc}')
        if errors:
            raise ComputerUseError('Failed to release gameplay input: ' + ', '.join(errors))

    def _interrupt(self, now, reason):
        # Called only by the device writer under the engine condition. Invalidate
        # the in-flight decision, including a late terminal answer, before rearming.
        prev_combat = bool(self.drive and self.drive.button)
        self.release()
        self.chunks.clear()
        self.servo.reset()
        self.invalidated.set()
        self.invalidated = Event()
        self.interrupts += 1
        self.last_interrupt = reason
        if self.paused_at is None:
            self.paused_at = now
        self.resume_after = now + 0.10
        self.drive = self.pending = self.next_deadline = None
        self.last_turn = self.lost_at = self.scan_until = None
        self.x = self.y = 0.0
        self._policy_yaw_spent = self._policy_pitch_spent = 0.0
        self._track_runaway_yaw = self._facing_align_until = self._policy_started_at = 0.0
        self._watch_fired = False
        self.searching = self.visible = self.coasting = False
        self.seen = 0
        if reason == 'tracking_lost':
            self.paused_at = None
            self.resume_after = now
            if prev_combat:
                self.scan_until = now + 2.5
                self.drive = Drive(view='search', keys=[])
                self.searching = True
            else:
                # Non-combat navigation: keep heading steady when a distant landmark is briefly occluded.
                self.drive = Drive(view='pan', keys=[])
            self.applied_seq = self.last_seq
        else:
            self.onset = None

    def _handle_combat_events(self, match: DriveMatch, now: float) -> bool:
        """Process HP status change and telegraph threat flashes. Return True if interrupted."""
        if match.status_revision != self.status_revision:
            self.status_revision = match.status_revision
            self.hit_events += 1
            mode = self.reflex_cfg.on_hit
            if mode == 'release':
                self._interrupt(now, 'status_changed')
                return True
            if mode == 'chunk' and self.reflex_cfg.hit_chunk is not None:
                self.chunks.trigger_reflex(
                    self.reflex_cfg.hit_chunk,
                    'hit_reflex',
                    now,
                    cooldown_ms=self.reflex_cfg.hit_cooldown_ms,
                )
        if match.threat_flash:
            self.threat_events += 1
            if self.reflex_cfg.on_threat_flash is not None:
                self.chunks.trigger_reflex(
                    self.reflex_cfg.on_threat_flash,
                    'threat_reflex',
                    now,
                    cooldown_ms=self.reflex_cfg.threat_cooldown_ms,
                )
        return False

    def tick(self, signal, revision, tuning, cancelled):
        now = self.clock()
        if cancelled():
            self.stop_reason = 'cancelled'
            return
        if self.started is not None and self.scope.max_ms is not None and (now - self.started) * 1000 >= self.scope.max_ms:
            self.stop_reason = 'duration'
            return
        timeout = 1.0 if self.paused_at is not None else LIVE_START_TIMEOUT
        if self.onset is None and now - (self.paused_at if self.paused_at is not None else self.origin) >= timeout:
            self.stop_reason = 'scene_lost'
            return
        scene_ok = bool(
            signal and signal.revision == revision and not tuning.paused
            and signal.streak >= tuning.confirmations and signal.captured <= signal.arrived <= now
        )
        if not scene_ok or (self.onset is not None and signal.since != self.onset):
            if self.onset is not None:
                self._interrupt(now, 'scene_gap')
            return
        frame_age = now - signal.captured
        if frame_age > LIVE_FRAME_GAP_TOLERANCE:
            if self.onset is not None:
                self._interrupt(now, 'scene_gap')
            return
        if frame_age > LIVE_EDGE_MAX_AGE:
            return
        match: DriveMatch = signal.match
        if self._handle_combat_events(match, now):
            return
        if self.paused_at is not None:
            if signal.captured < self.resume_after:
                return
            self.max_pause = max(self.max_pause, now - self.paused_at)
            self.paused_at = None
        self.onset = signal.since
        if self.pending and match.generation == self.pending[0]:
            self.generation, self.drive = self.pending
            self.pending = None
            self.applied_seq = signal.seq
            self.seen = 0
            self.lost_at = self.scan_until = None
            self._policy_yaw_spent = self._policy_pitch_spent = self._track_runaway_yaw = 0.0
            self._policy_started_at = now
            self._watch_fired = self._arrived = False
            self._consecutive_searches = (
                self._consecutive_searches + 1 if (self.drive and self.drive.view == 'search' and not self.drive.keys) else 0
            )
            if not self.drive or not self.drive.button or self.drive.view == 'search':
                self._facing_align_until = 0.0
            self.servo.reset()
            self.chunks.set_policy_chunk(self.drive.chunk if self.drive else None, now)
            if self.started is None:
                self.started = self.last_tick = now
            elif self.last_tick < self.resume_after:
                self.last_tick = now
        if self.scan_until is not None and now >= self.scan_until:
            self.scan_until = self.drive = self.next_deadline = self.last_turn = None
            self.searching = False
            self.resume_after = now
            self.x = self.y = 0.0
        d = self.drive
        if not d:
            return
        if signal.seq == self.last_seq and self.next_deadline and now < self.next_deadline:
            return
        if signal.seq != self.last_seq:
            self.last_seq = signal.seq
            self.last_match = match
            confirmed_visual = match.offset is not None and not match.coasting
            self.seen = self.seen + 1 if confirmed_visual else 0
            if match.tracker_ms > 0.0:
                self._tracker_ms_sum += match.tracker_ms
                self._tracker_ms_count += 1
            if match.stuck:
                self.stuck_events += 1
            if self.tracker_cfg.auto_calibrate and match.flow_dx_norm:
                calibrated = self.calibrator.observe_flow(match.flow_dx_norm, now)
                if calibrated is not None:
                    self.servo.apply_calibration(calibrated, calibrated * 0.65)
        self._update(d, signal, now, cancelled)

    def _update(self, d: Drive, signal, now: float, cancelled):
        dt = min(now - self.last_tick, 0.050)
        self.last_tick = now
        self.next_deadline = now + 0.008
        match: DriveMatch = signal.match
        offset_x = match.offset
        offset_y = match.offset_y
        coasting = match.coasting if d.view == 'track' else False
        has_aim = d.view == 'track' and offset_x is not None
        found = has_aim and not coasting
        nav_running = d.view == 'track' and 'w' in d.keys and d.button is None
        # During non-combat forward run, brief occlusion behind a tree/prop holds heading steady
        # instead of jerking the camera sideways at SEARCH_SWEEP_RATE.
        searching = (d.view == 'search') or (d.view == 'track' and not has_aim and not nav_running)
        if match.watch_triggered and not self._watch_fired and d.watch is not None:
            self._watch_fired = True
            self.chunks.trigger_reflex(
                ActionChunk(steps=[ChunkAction(control=d.watch.control, at_ms=0, duration_ms=d.watch.hold_ms)]),
                'watch_reflex', now, cooldown_ms=150,
            )

        if not found and self.visible:
            self.losses += 1
        if d.view == 'track' and not has_aim:
            if self.lost_at is None:
                self.lost_at = now
            elif now - self.lost_at >= (NAV_TRACKING_LOSS_TIMEOUT if nav_running else TRACKING_LOSS_TIMEOUT):
                if not nav_running:
                    self._interrupt(now, 'tracking_lost')
                else:
                    # Non-combat occlusion: stop walking cleanly without discarding the in-flight visual review.
                    self.release()
                    self.drive = Drive(view='pan', keys=[])
                    self.lost_at = None
                return
        else:
            self.lost_at = None
        if found and (self.searching or self.coasting):
            self.recovered += 1
        self.visible, self.coasting, self.searching = found, coasting, searching

        yaw, pitch = float(d.yaw), float(d.pitch)
        if searching:
            step_search = d.view == 'search' and not d.keys
            if step_search and abs(self._policy_yaw_spent) >= SEARCH_STEP_COUNTS:
                yaw = 0.0
                self.x = 0.0
            else:
                raw_yaw = float(d.yaw) if (d.view == 'search' and d.yaw) else self.direction * SEARCH_SWEEP_RATE
                yaw = max(-MAX_SEARCH_YAW_RATE, min(MAX_SEARCH_YAW_RATE, raw_yaw))
            pitch = float(d.pitch) if d.view == 'search' else 0.0
        elif has_aim:
            cmd = self.servo.compute(
                offset_x,
                offset_y,
                velocity=match.velocity,
                override_yaw_gain=float(d.yaw),
                override_pitch_gain=float(d.pitch),
                pitch_enabled=bool(d.pitch_enabled and self.tracker_cfg.pitch_enabled),
                coasting=coasting,
                now=now,
            )
            yaw, pitch = cmd.yaw_rate, cmd.pitch_rate
            if yaw:
                self.direction = cmd.direction
        if yaw:
            self.direction = 1 if yaw > 0 else -1
        if pitch and not (d.view == 'track' and has_aim) and abs(self._policy_pitch_spent) >= MAX_POLICY_PITCH_COUNTS:
            # Cap open-loop pitch per 3-second policy so floor/sky recovery lands on the horizon instead of ping-ponging.
            pitch = 0.0
            self.y = 0.0

        chunk_controls, suppress_move = self.chunks.active_controls(now)
        confirmed = self.seen >= 2 or d.button in self.down
        button = select_attack_button(d, match, found=found, confirmed=confirmed, down=self.down)
        wanted, self._facing_align_until = resolve_wanted_controls(
            d, button=button, chunk_controls=chunk_controls, suppress_move=suppress_move,
            found=found, is_reflex_chunk=bool(self.chunks.reflex), down=self.down,
            scope_controls=getattr(self.scope, 'controls', ()),
            yaw_since_move=self._yaw_since_move, facing_align_until=self._facing_align_until,
            next_press=self.next_press, release_at=self.release_at, now=now, match=match,
        )
        self._arrived = bool(d.view == 'track' and d.button is None and 'w' in d.keys and 'w' not in wanted and not suppress_move)

        for key in sorted(self.down.difference(wanted)):
            self._up(key)
        for key in wanted:
            if key in self.down:
                continue
            if not self.device.verify_reflex(key, self.scope.area, 'none'):
                self.stop_reason = 'control_conflict'
                return
            if cancelled():
                self.stop_reason = 'cancelled'
                return
            edge_age = self.clock() - signal.captured
            if edge_age > LIVE_FRAME_GAP_TOLERANCE:
                self._interrupt(self.clock(), 'scene_gap')
                return
            if edge_age > LIVE_EDGE_MAX_AGE:
                return
            self.device.reflex_edge(key, True)
            self.down.add(key)
            self._record(key, True)
            if key == button:
                self.pulses += 1
                self.release_at = now + d.hold_ms / 1000.0
                self.next_press = now + d.interval_ms / 1000.0

        moving_now = bool(self.down.intersection({'w', 'a', 's', 'd'}))
        if moving_now:
            self._yaw_since_move = 0.0
        if self.detector is not None:
            self.detector.set_moving(moving_now)

        self.active_time += dt
        self.idle = 0.0 if (yaw or pitch or self.down) else self.idle + dt
        self.max_idle = max(self.max_idle, self.idle)
        if not yaw and not pitch:
            self.last_turn = None
            self.x = self.y = 0.0
            return
        self.turn_time += dt
        self.x += dt * yaw
        self.y += dt * pitch
        dx, dy = round(self.x), round(self.y)
        if not dx and not dy:
            return
        self.device.check()
        if cancelled():
            self.stop_reason = 'cancelled'
            return
        edge_age = self.clock() - signal.captured
        if edge_age > LIVE_FRAME_GAP_TOLERANCE:
            self._interrupt(self.clock(), 'scene_gap')
            return
        if edge_age > LIVE_EDGE_MAX_AGE:
            return
        self.device.relative(dx, dy)
        if self.tracker_cfg.auto_calibrate and dx:
            self.calibrator.record_turn(dx, now)
        self._record(None, dx=dx, dy=dy)
        self.x -= dx
        self.y -= dy
        if dx:
            if not moving_now:
                self._yaw_since_move += dx
            if d.view == 'search' and not d.keys:
                self._policy_yaw_spent += dx
            elif d.view == 'track' and has_aim:
                self._track_runaway_yaw, runaway = update_track_runaway(self._track_runaway_yaw, dx, offset_x)
                if runaway:
                    self._interrupt(now, 'tracking_lost')
                    return
        if dy and not (d.view == 'track' and has_aim):
            self._policy_pitch_spent += dy
        self.turns += 1
        self.overlap += int(bool(self.down))
        self.max_age = max(self.max_age, self.clock() - signal.captured)
        if self.last_turn is not None:
            self.max_turn_gap = max(self.max_turn_gap, now - self.last_turn)
        self.last_turn = now

    def state_snapshot(self) -> dict:
        return build_drive_snapshot(self)

    def stats(self):
        return build_drive_stats(self)
