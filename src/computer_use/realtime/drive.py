"""Continuous 125Hz game controls with 2D camera servo, action chunks, and local combat reflexes."""
from __future__ import annotations

from threading import Event
from time import perf_counter

from ..contracts import ComputerUseError
from ..timed_input import Edge
from .action_space import CombatReflex, TrackerConfig
from .camera_servo import CameraServo2D, SensitivityCalibrator
from .chunk_runner import ChunkRunner
from .drive_contracts import Drive, DriveMatch, build_drive_snapshot, build_drive_stats

# A 3D game engine (e.g. UE5 HitStop ~100ms or shader/GC hitch ~160ms) can briefly pause
# frame delivery without losing the verified scene. Keep normal 30-60fps frames moving smoothly
# up to LIVE_EDGE_MAX_AGE, hold steady across brief hitches up to LIVE_FRAME_GAP_TOLERANCE,
# and still interrupt immediately on actual anchor loss or freezes beyond tolerance.
LIVE_EDGE_MAX_AGE = 0.180
LIVE_FRAME_GAP_TOLERANCE = 0.350
LIVE_START_TIMEOUT = 3.0
_TRACKING_LOSS_TIMEOUT = 0.35
# Stationary search uses Step-and-Hold (~55 deg in ~0.95s, then holds steady while vision decides)
# so the camera never spins past a spotted target during a 3s visual review.
_SEARCH_SWEEP_RATE = 1400.0
_SEARCH_STEP_COUNTS = 1350.0
_MAX_SEARCH_YAW_RATE = 1800.0
_MAX_POLICY_PITCH_COUNTS = 450.0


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

        self.stop_reason = self.next_deadline = self.started = self.onset = None
        self.pending = self.drive = None
        self.generation = self.applied_seq = self.last_seq = 0
        self.down: set[str] = set()
        self.direction = 1
        self.last_tick = self.next_press = self.release_at = 0.0
        self.x = self.y = 0.0
        self._policy_yaw_spent = 0.0
        self._policy_pitch_spent = 0.0
        self.seen = self.turns = self.overlap = self.pulses = self.losses = self.recovered = 0
        self.visible = False
        self.coasting = False
        self.searching = False
        self.last_turn = None
        self.invalidated = Event()
        self.paused_at = self.lost_at = self.scan_until = None
        self.resume_after = 0.0
        self.status_revision = self.interrupts = self.reviews_discarded = 0
        self.last_interrupt = None
        self.max_pause = 0.0
        self.max_turn_gap = self.max_age = self.active_time = self.turn_time = self.idle = self.max_idle = 0.0
        self.hit_events = self.threat_events = self.stuck_events = 0
        self.last_match: DriveMatch | None = None
        self._tracker_ms_sum = 0.0
        self._tracker_ms_count = 0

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
            and abs(self._policy_yaw_spent) < _SEARCH_STEP_COUNTS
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
        self.searching = self.visible = self.coasting = False
        self.seen = 0
        if reason == 'tracking_lost':
            self.paused_at = None
            self.resume_after = now
            self.scan_until = now + 2.5
            self.drive = Drive(view='search', keys=[])
            self.searching = True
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
            self._policy_yaw_spent = self._policy_pitch_spent = 0.0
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
        coasting = match.coasting
        found = offset_x is not None and not coasting
        has_aim = offset_x is not None
        searching = (d.view == 'search') or (d.view == 'track' and not has_aim)

        if not found and self.visible:
            self.losses += 1
        if d.view == 'track' and not has_aim:
            if self.lost_at is None:
                self.lost_at = now
            elif now - self.lost_at >= _TRACKING_LOSS_TIMEOUT:
                self._interrupt(now, 'tracking_lost')
                return
        else:
            self.lost_at = None
        if found and (self.searching or self.coasting):
            self.recovered += 1
        self.visible, self.coasting, self.searching = found, coasting, searching

        yaw, pitch = float(d.yaw), float(d.pitch)
        if searching:
            step_search = d.view == 'search' and not d.keys and self.scan_until is None
            if step_search and abs(self._policy_yaw_spent) >= _SEARCH_STEP_COUNTS:
                yaw = 0.0
                self.x = 0.0
            else:
                raw_yaw = float(d.yaw) if (d.view == 'search' and d.yaw) else self.direction * _SEARCH_SWEEP_RATE
                yaw = max(-_MAX_SEARCH_YAW_RATE, min(_MAX_SEARCH_YAW_RATE, raw_yaw))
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
        if pitch and not (d.view == 'track' and has_aim) and abs(self._policy_pitch_spent) >= _MAX_POLICY_PITCH_COUNTS:
            # Cap open-loop pitch per 3-second policy so floor/sky recovery lands on the horizon instead of ping-ponging.
            pitch = 0.0
            self.y = 0.0

        chunk_controls, suppress_move = self.chunks.active_controls(now)
        if d.view == 'pan':
            button = d.button
        else:
            confirmed = self.seen >= 2 or d.button in self.down
            # When approaching with 'w' during track, wait until target enters melee screen height (>=14%)
            # or grows >=1.35x before swinging so attacks never root the player 6m away hitting thin air.
            box_h = match.box_norm[3] if match.box_norm is not None else 1.0
            in_melee = (
                'w' not in d.keys
                or d.button in self.down
                or box_h >= 0.14
                or match.scale_ratio >= 1.35
            )
            button = d.button if found and confirmed and abs(offset_x) <= 0.42 and in_melee else None

        wanted: list[str] = []
        if not suppress_move:
            wanted.extend(d.keys)
        for ctrl in sorted(chunk_controls):
            if ctrl.startswith('mouse_') and d.view == 'track' and not found and not self.chunks.reflex:
                continue
            if ctrl not in wanted:
                wanted.append(ctrl)
        if button and button not in wanted and (now < self.release_at if button in self.down else now >= self.next_press):
            wanted.append(button)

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

        if self.detector is not None:
            self.detector.set_moving(bool(self.down.intersection({'w', 'a', 's', 'd'})))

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
        if dx and d.view == 'search' and not d.keys and self.scan_until is None:
            self._policy_yaw_spent += dx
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
