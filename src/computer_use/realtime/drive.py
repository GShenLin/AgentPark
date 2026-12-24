"""Continuous 125Hz game controls with 2D camera servo, action chunks, and local combat reflexes."""
from __future__ import annotations

from collections import deque
from dataclasses import replace
from threading import Event
from time import perf_counter

from ..contracts import ComputerUseError
from .action_space import CombatReflex, TrackerConfig
from .camera_servo import SensitivityCalibrator
from .camera_motion import CameraMotion, resolve_camera_intent
from .chunk_runner import ChunkRunner
from .combat_observation import explicit_combat_intent
from .cooperation import CooperativePlay
from .cue_diagnostics import merge_dispatch_skips
from .cue_journal import CueEventJournal
from .trial_journal import TrialEventJournal
from .short_horizon import ShortHorizon, WRITER_TICK_MS
from .policy_receipts import PolicyTiming
from .travel import Travel
from .visual_events import ConfirmedStateChange, VisualEvents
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
        self.cue_journal = CueEventJournal()
        self.trial_journal = TrialEventJournal()
        if self.short is not None:
            self.short.guard_journal.bind_evidence(clock_ms=self._now_ms, trial_journal=self.trial_journal)
        self.reactions = DriveReactions(self.chunks, cfg, on_depletion, camera=self.camera)

        self.stop_reason = self.started = self.pending = self.drive = None
        self._beat_deadline: float | None = None
        self._live_signal: tuple[int, int, float] | None = None
        self.pending_source: tuple[int, bool] | None = None
        self.pending_observed_ms: int | None = None
        self.pending_obs_dependency: tuple[int, int] | None = None
        self._policy_source_frame: int = -1
        self._policy_combat: bool = False
        self._policy_obs_dependency: tuple[int, int] | None = None
        self._policy_timing: PolicyTiming | None = None
        self._policy_timings: deque[PolicyTiming] = deque(maxlen=32)
        self._policy_chunk_state = None
        self._chunk_skipped_gen: int | None = None
        self._last_prompt_gate_seq: int = -1
        self.suppressed = []
        self.blocked_controls = frozenset()
        self._blocked_since_review: set[str] = set()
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
        self._stillness_event_cursor: int = 0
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
        self._retired_cues: tuple[int, list] | None = None
        self._retired_for_successor: int | None = None

    @property
    def finished(self):
        return False

    @property
    def held(self):
        return bool(self.down)

    def _short_deadline(self, seq: int, match_generation: int, captured: float, now: float) -> float | None:
        if (self.short is None or self.pending is not None or not self.generation
                or self.paused_at is not None or match_generation != self.generation
                or not (0.0 <= now - captured <= LIVE_EDGE_MAX_AGE)):
            return None
        return self.short.next_deadline(self.control_epoch, self.generation, seq, now, LIVE_EDGE_MAX_AGE)

    @property
    def next_deadline(self) -> float | None:
        beat = self._beat_deadline
        if self._live_signal is None:
            return beat
        seq, match_gen, captured = self._live_signal
        due = self._short_deadline(seq, match_gen, captured, self.clock())
        if beat is None:
            return due
        return beat if due is None else min(beat, due)

    @next_deadline.setter
    def next_deadline(self, value: float | None) -> None:
        self._beat_deadline = value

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

    @property
    def policy_source_frame(self) -> int:
        return self._policy_source_frame

    @property
    def policy_combat(self) -> bool:
        return self._policy_combat

    @property
    def policy_obs_dependency(self) -> tuple[int, int] | None:
        return self._policy_obs_dependency

    def retire_combat_policy(self, signal) -> tuple[int, ...]:
        """Retire stale active/pending combat or combat-observation-dependent controls on observation loss."""
        retired_gens: list[int] = []
        retired_reflexes: list = []
        gauge_reading = getattr(getattr(signal, 'match', None), 'gauge', None)
        gauge_lost_now = bool(gauge_reading is not None and gauge_reading.lost)
        d = self.drive
        active_dep = self._policy_obs_dependency
        active_obs_dep = bool(active_dep is not None and active_dep[0] == self.generation)
        active_source_frame = active_dep[1] if active_obs_dep else self._policy_source_frame
        active_gauge = bool(self.reactions.gauge_fired and not gauge_lost_now)
        active_combat = bool(
            self._policy_combat
            or active_gauge
            or explicit_combat_intent(d)
            or (self.short is not None and self.short.policy_combat_for(self.generation))
        )
        stale_active = active_source_frame < 0 or active_source_frame < signal.seq
        if self.generation and (active_combat or active_obs_dep) and stale_active:
            self.chunks.retire_combat('observation_lost')
            self._finalize_unstarted_policy_chunk('observation_lost')
            self.publish_evidence()
            self.reactions.rechecks.clear()
            self.button_released = True
            self.camera.reset()
            self._facing_align_until = 0.0
            if d is not None and (not d.travel or self._policy_combat or explicit_combat_intent(d)):
                self.drive = Drive(view='pan', keys=[])
                if self.detector is not None and self.pending is None:
                    self.detector.publish(self.generation, None)
            self._policy_combat = False
            self._policy_obs_dependency = None
            retired_gens.append(self.generation)
        else:
            retired_reflexes = self.chunks.retire_stale_reflexes(signal.seq)
            for state in retired_reflexes:
                self.publish_evidence(reflex=state)
            self.reactions.rechecks.retire_before(signal.seq)
        if self.pending is not None:
            pending_gen, pending_drive = self.pending
            source_frame, pending_combat = (
                self.pending_source
                if self.pending_source is not None
                else (-1, bool(
                    explicit_combat_intent(pending_drive)
                    or (self.short is not None and self.short.policy_combat_for(pending_gen))
                ))
            )
            dep = self.pending_obs_dependency
            pending_obs_dep = bool(dep is not None and dep[0] == pending_gen)
            if pending_obs_dep and source_frame < 0:
                source_frame = dep[1]
            pending_resets_gauge = bool(pending_drive.on_gauge and not self.reactions.release_armed)
            pending_gauge = bool(
                self.reactions.gauge_fired and not gauge_lost_now and not pending_resets_gauge
            )
            stale_pending = source_frame < 0 or source_frame < signal.seq
            if (pending_combat or pending_obs_dep) and stale_pending:
                self.pending = (pending_gen, Drive(view='pan', keys=[]))
                self.pending_source = (source_frame, False)
                self.pending_obs_dependency = None
                self.measured_chunk = None
                self.reviews_discarded += 1
                if self.detector is not None:
                    self.detector.publish(pending_gen, None)
                if pending_gen not in retired_gens:
                    retired_gens.append(pending_gen)
            elif pending_gauge and stale_pending:
                if pending_drive.travel and not explicit_combat_intent(pending_drive):
                    stripped = pending_drive.model_copy(update=dict(
                        chunk=None,
                        chunk_wait_ms=None,
                        chunk_requires_unchanged=False,
                        chunk_prompt=None,
                        button=None,
                        cues=[],
                        watch=None,
                        icon_watch=None,
                        on_gauge=None,
                        on_no_depletion=None,
                    ))
                    self.pending = (pending_gen, stripped)
                else:
                    self.pending = (pending_gen, Drive(view='pan', keys=[]))
                    if self.detector is not None:
                        self.detector.publish(pending_gen, None)
                self.pending_source = (source_frame, False)
                self.pending_obs_dependency = None
                if self.measured_chunk == pending_gen:
                    self.measured_chunk = None
                if pending_gen not in retired_gens:
                    retired_gens.append(pending_gen)
        retired = bool(retired_gens)
        if retired:
            self.clear_stillness_wait()
            self.applied_seq = max(self.applied_seq, signal.seq)
        reflex_gen = next(
            (ev['policy'] for state in reversed(retired_reflexes)
             if (ev := state.event) is not None and isinstance(ev.get('policy'), int)
             and ev['policy'] != self.generation),
            None,
        )
        signal_gen = getattr(getattr(signal, 'match', None), 'generation', None)
        event_gen = (
            retired_gens[-1] if retired
            else (reflex_gen if reflex_gen is not None
                  else (signal_gen if signal_gen is not None else self.generation))
        )
        self.visual.publish(
            'observation_lost', signal, event_gen,
            effect='combat_observation_lost',
            urgent=retired,
            refresh_review=retired,
        )
        return tuple(retired_gens)

    def retire_stale_actions_for_terminal_view(
        self, signal, *, cutoff_frame: int | None = None, kind: str = 'prior_terminal_view',
    ) -> tuple[int, ...]:
        """Invalidate pre-event active/pending/in-flight work independently without touching fresh state."""
        cutoff = signal.seq if cutoff_frame is None else min(signal.seq, cutoff_frame)
        retired_gens: list[int] = []
        retired_reflexes: list = []
        if self.short is not None:
            self.short.note_terminal_view(cutoff, reason=kind)
        stale_pending = False
        fresh_pending: tuple[int, Drive] | None = None
        if self.pending is not None:
            pending_gen, pending_drive = self.pending
            source_frame = self.pending_source[0] if self.pending_source is not None else -1
            if source_frame < 0 or source_frame < cutoff:
                stale_pending = True
            else:
                fresh_pending = (pending_gen, pending_drive)
        stale_active = bool(
            self.generation and (self._policy_source_frame < 0 or self._policy_source_frame < cutoff)
        )
        if stale_active:
            prior_cues = (
                list(self.drive.cues)
                if (self.drive is not None and self.drive.cues)
                else (list(self._retired_cues[1]) if self._retired_cues is not None else [])
            )
            kept_cues = fresh_pending[1].cues if fresh_pending is not None else ()
            keep_rechecks = bool(fresh_pending is not None and prior_cues and prior_cues == fresh_pending[1].cues)
            retired_reflexes = self.chunks.retire_policy_for_terminal_view(
                cutoff,
                kept_cues=kept_cues,
                keep_independent_reflexes=fresh_pending is not None,
            )
            self._finalize_unstarted_policy_chunk('cancelled')
            for state in retired_reflexes:
                self.publish_evidence(reflex=state)
            self.publish_evidence()
            self.reactions.retire_stale_policy(keep_rechecks_from=cutoff if keep_rechecks else None)
            self._retired_cues = (fresh_pending[0], prior_cues) if keep_rechecks else None
            self._retired_for_successor = (
                fresh_pending[0]
                if (
                    fresh_pending is not None
                    and (
                        self.chunks.reflex is not None
                        or self.chunks._suspended is not None
                        or bool(self.reactions.rechecks.pending)
                    )
                )
                else None
            )
            self.button_released = True
            self.camera.reset()
            self._facing_align_until = 0.0
            self.travel.reset()
            self.drive = Drive(view='pan', keys=[])
            if self.detector is not None and self.pending is None:
                self.detector.publish(self.generation, None)
            self._policy_combat = False
            self._policy_obs_dependency = None
            retired_gens.append(self.generation)
        else:
            retired_reflexes = self.chunks.retire_stale_reflexes(
                cutoff, include_stillness=True, release_unpressed_cooldown=True,
            )
            for state in retired_reflexes:
                self.publish_evidence(reflex=state)
            self.reactions.rechecks.retire_before(cutoff)
        if stale_pending and self.pending is not None:
            pending_gen, _ = self.pending
            self.pending = (pending_gen, Drive(view='pan', keys=[]))
            self.pending_source = (cutoff, False)
            self.pending_obs_dependency = None
            self.measured_chunk = None
            self.reviews_discarded += 1
            self._retired_cues = None
            self._retired_for_successor = None
            if self.detector is not None:
                self.detector.publish(pending_gen, None)
            if pending_gen not in retired_gens:
                retired_gens.append(pending_gen)
        if stale_active or not self.generation:
            self.clear_stillness_wait()
        review_frame = self.visual.review_frame
        stale_review = review_frame is not None and review_frame < cutoff
        fresh_review = review_frame is not None and review_frame >= cutoff
        has_fresh_policy = bool((self.generation and not stale_active) or (self.pending is not None and not stale_pending))
        should_refresh = stale_review or (bool(retired_gens) and not fresh_review and not has_fresh_policy)
        should_wake = (stale_review or bool(retired_gens)) and not fresh_review and not has_fresh_policy
        if should_wake:
            self.applied_seq = max(self.applied_seq, cutoff)
        reflex_gen = next(
            (ev['policy'] for state in reversed(retired_reflexes)
             if (ev := state.event) is not None and isinstance(ev.get('policy'), int)
             and (stale_active or ev['policy'] != self.generation)),
            None,
        )
        signal_gen = getattr(getattr(signal, 'match', None), 'generation', None)
        event_gen = (
            retired_gens[-1] if retired_gens
            else (reflex_gen if reflex_gen is not None
                  else (signal_gen if signal_gen is not None else self.generation))
        )
        self.visual.publish(
            kind, signal, event_gen,
            effect='reobserve_fresh_frame' if (should_wake or should_refresh) else 'terminal_view_noted',
            urgent=should_wake,
            refresh_review=should_refresh,
            cutoff_frame=cutoff,
        )
        return tuple(retired_gens)

    def clear_stillness_wait(self) -> None:
        self._stillness_wake_at = None
        self._stillness_resume_pending = False
        self._stillness_event_cursor = 0

    def stillness_preempted_by_combat(self) -> bool:
        if self._stillness_wake_at is None:
            return False
        if self.visual.has_urgent_combat_since(self._stillness_event_cursor, policy=self.generation):
            return True
        return bool(
            self.short is not None
            and self.short.generation == self.generation
            and (self.short.guard is not None or self.short.combat_active)
        )

    def _finalize_unstarted_policy_chunk(self, reason: str, *, only_if_waiting: bool = False) -> None:
        """Record the real end reason for the current policy's exact original chunk if it never pressed."""
        chunk = self._policy_chunk_state
        self._policy_chunk_state = None
        if chunk is None or chunk.has_dispatched_press or self._policy_timing is None:
            return
        outcome = self._policy_timing.chunk_outcome
        if only_if_waiting:
            if outcome not in ('waiting', 'waiting_prompt') and chunk.admitted:
                return
        elif outcome not in (None, 'waiting', 'waiting_prompt'):
            return
        adm_state = chunk.admission.get('state') if isinstance(chunk.admission, dict) else None
        final_state = adm_state if (adm_state and adm_state not in ('waiting', 'waiting_prompt', 'started')) else reason
        self._policy_timing.mark_chunk_outcome(final_state)

    def observe_prompt_gate(self, signal) -> bool:
        """Apply a fresh perception-thread prompt reading to an unstarted prompt-dependent chunk."""
        base = self.chunks.base
        if base is None or not base.requires_prompt or base.has_dispatched_press:
            return False
        if signal.match.generation != self.generation:
            return False
        if base.source_frame >= 0 and signal.seq <= base.source_frame:
            return False
        if signal.seq == self._last_prompt_gate_seq:
            return False
        reading = signal.match.prompt_gate
        if reading is None or reading.generation != self.generation:
            self._last_prompt_gate_seq = signal.seq
            base.prompt_verified = False
            return False
        self._last_prompt_gate_seq = signal.seq
        captured_ms = round((signal.captured - self.origin) * 1000)
        received_ms = self._now_ms()
        outcome, details = self.chunks.observe_prompt_gate(
            reading, frame=signal.seq, confirmed_ms=captured_ms, received_ms=received_ms,
        )
        if details is not None and self._policy_timing is not None:
            self._policy_timing.record_prompt_gate(details)
        if outcome in ('skipped_prompt_absent', 'skipped_prompt_changed'):
            self._policy_chunk_state = None
            self._chunk_skipped_gen = self.generation
            if self._policy_timing is not None:
                self._policy_timing.mark_chunk_outcome(outcome, prompt_details=details)
            kind = 'prompt_changed' if outcome == 'skipped_prompt_changed' else 'prompt_absent'
            self.visual.publish(
                kind, signal, self.generation,
                effect='reobserve_fresh_frame', urgent=True, refresh_review=True,
            )
            self.applied_seq = max(self.applied_seq, signal.seq)
            return True
        return False

    def apply_recorded_state_change(self, change: ConfirmedStateChange) -> bool:
        """Apply an already-recorded state change without re-logging or fabricating delivery clocks."""
        if self._policy_timing is not None:
            self._policy_timing.record_change(change, at_activation=False)
        if self.chunks.retire_unstarted_if_stale(change):
            self._policy_chunk_state = None
            self._chunk_skipped_gen = self.generation
            if self._policy_timing is not None:
                self._policy_timing.mark_chunk_outcome('skipped_state_changed', change=change)
            return True
        return False

    def note_confirmed_state_change(self, change: ConfirmedStateChange) -> bool:
        """Record a verified state change and drop only an unstarted state-dependent chunk if stale."""
        if change.received_ms is None and callable(self.clock) and isinstance(self.origin, (int, float)):
            received = self._now_ms()
            if received >= 0:
                change = replace(change, received_ms=received)
        self.visual.record_state_change(change)
        return self.apply_recorded_state_change(change)

    def awaiting_feedback_frame(self, captured: float) -> bool:
        if not self.drive or self.paused_at is not None or not self._policy_started_at:
            return False
        if self.travel.route_check and not (self.short and (self.short.combat_active or self.short.guard)):
            return self.travel.held_since is not None or (
                self.travel.last_end is not None and captured <= self.travel.last_end)
        if self._stillness_wake_at is not None and not self.stillness_preempted_by_combat():
            return True
        if self.visual.urgent:
            return False
        effective_drive = (
            self.drive.model_copy(update={
                'chunk': None, 'chunk_wait_ms': None,
                'chunk_requires_unchanged': False, 'chunk_prompt': None,
            })
            if (self._chunk_skipped_gen is not None and self._chunk_skipped_gen == self.generation)
            else self.drive
        )
        duration = effective_drive.review_delay_ms
        # While local protection is armed, start the next review as soon as we have
        # feedback on the opening move. Preserve explicit timing and temporal studies.
        if (self.short and self.short.motion and self.generation == self.short.generation
                and effective_drive.review_ms is None and not effective_drive.observe_motion):
            duration = min(duration, 150)
        # Use capture time so a buffered pre-motion image cannot satisfy the wait.
        return bool(duration and captured < self._policy_started_at + duration / 1000)

    def release(self):
        self.control_epoch.set()
        self._beat_deadline = None
        self._live_signal = None
        self._retired_cues = None
        self._retired_for_successor = None
        self.chunks.clear()
        self._finalize_unstarted_policy_chunk('cancelled', only_if_waiting=True)
        self.publish_evidence()
        self.reactions.interrupted()
        errors = []
        for key in sorted(self.down):
            try:
                end_hold(self, key)
            except Exception as exc:
                errors.append(f'{key}: {exc}')
        self.publish_evidence()
        if errors:
            raise ComputerUseError('Failed to release gameplay input: ' + ', '.join(errors))

    def suspend(self, now: float | None = None) -> None:
        """Release held gameplay inputs while waiting for the target window to return to foreground."""
        at = self.clock() if now is None else now
        self._beat_deadline = None
        self._live_signal = None
        if self.paused_at is None:
            self.paused_at = at
        self._suspend_edges(at)

    def _suspend_edges(self, now):
        """Physical input freshness only. Keep the policy and its original deadlines."""
        self.chunks.evidence.clear()
        if not self.down:
            self.travel.observe(self.down, now)
            if self.detector is not None:
                self.detector.record_motion(frozenset(), False, now)
            return
        self.feedback.interrupt(self.generation, 'input_unavailable', self.chunks, self.down)
        self.interrupts += 1
        self.last_interrupt = 'input_unavailable'
        self.paused_at = now
        for key in sorted(self.down):
            end_hold(self, key)
        self.travel.observe(self.down, now)
        if self.detector is not None:
            self.detector.record_motion(frozenset(), False, now)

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
            self._beat_deadline = None
            self._live_signal = None
            if tuning.paused or now - self.last_tick >= LIVE_FRAME_GAP_TOLERANCE:
                self._suspend_edges(now)
            return
        if now - signal.captured > LIVE_EDGE_MAX_AGE:
            self._beat_deadline = None
            self._live_signal = None
            if now - signal.captured >= LIVE_FRAME_GAP_TOLERANCE:
                self._suspend_edges(now)
            return
        match: DriveMatch = signal.match
        if self.paused_at is not None:
            self.max_pause = max(self.max_pause, now - self.paused_at)
            self.paused_at = None
        if self.pending and match.generation == self.pending[0]:
            previous = self.drive
            prev_timing = self._policy_timing
            retired_cues, self._retired_cues = self._retired_cues, None
            self._retired_for_successor = None
            self.generation, raw_drive = self.pending
            source_meta, self.pending_source = self.pending_source, None
            observed_ms, self.pending_observed_ms = self.pending_observed_ms, None
            dep_meta, self.pending_obs_dependency = self.pending_obs_dependency, None
            self._policy_source_frame = source_meta[0] if source_meta is not None else -1
            self._policy_combat = bool(source_meta[1]) if source_meta is not None else explicit_combat_intent(raw_drive)
            self._policy_obs_dependency = (
                dep_meta
                if (dep_meta is not None and dep_meta[0] == self.generation)
                else ((self.generation, self._policy_source_frame) if self._policy_combat else None)
            )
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
            activated_ms = self._now_ms(now)
            receipt = None
            if self.short:
                receipt = self.short.receipts.get(self.generation)
                if receipt is not None:
                    receipt.activate(activated_ms, self.down)
                    if observed_ms is None:
                        observed_ms = receipt.capture_ms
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
            self.clear_stillness_wait()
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
            expired_before_takeover = self.chunks.expire_overdue_reflex(now)
            if expired_before_takeover is not None:
                self.publish_evidence(activated_ms, reflex=expired_before_takeover)
            revoked = self.take_over_frame is not None and self.chunks.take_over(self.take_over_frame, now=now)
            self.take_over_frame = None
            keep = not revoked and (
                (previous is not None and previous.cues == self.drive.cues)
                or (retired_cues is not None and retired_cues[0] == self.generation and retired_cues[1] == self.drive.cues)
            )
            stale_changes = self.visual.state_changes_after(self._policy_source_frame)
            stale_change = stale_changes[0] if stale_changes else None
            raw_prompt = match.prompt_gate if self.drive.chunk_prompt is not None else None
            initial_prompt = (
                raw_prompt
                if (raw_prompt is not None
                    and raw_prompt.generation == self.generation
                    and raw_prompt.control == self.drive.chunk_prompt.control
                    and (self._policy_source_frame < 0 or signal.seq > self._policy_source_frame))
                else None
            )
            captured_ms = round((signal.captured - self.origin) * 1000)
            timing = PolicyTiming(
                policy=self.generation,
                source_frame=(self._policy_source_frame if self._policy_source_frame >= 0 else None),
                observed_ms=observed_ms,
                activated_frame=signal.seq,
                activated_ms=activated_ms,
                chunk_requires_unchanged=bool(self.drive.chunk_requires_unchanged),
                chunk_prompt_control=(self.drive.chunk_prompt.control if self.drive.chunk_prompt is not None else None),
                chunk_controls=tuple(sorted(self.drive.chunk.controls_used())) if self.drive.chunk else (),
            )
            for change in stale_changes:
                timing.record_change(change, at_activation=True)
            if prev_timing is not None and prev_timing.chunk_outcome in ('waiting', 'waiting_prompt'):
                prev_timing.mark_chunk_outcome('superseded')
            self._policy_timing = timing
            self._policy_timings.append(timing)
            if receipt is not None:
                receipt.timing = timing
            self._last_prompt_gate_seq = signal.seq if initial_prompt is not None else -1
            chunk_state = self.reactions.arm(
                self.drive, now, continuing_cues=keep, generation=self.generation,
                measured_chunk=self.measured_chunk == self.generation,
                source_frame=self._policy_source_frame, stale_change=stale_change,
                prompt_reading=initial_prompt, prompt_frame=signal.seq,
                prompt_confirmed_ms=captured_ms, prompt_received_ms=activated_ms,
                observed_ms=observed_ms, activated_ms=activated_ms,
            )
            initial_prompt_details = None
            if initial_prompt is not None:
                first_absent_frame = signal.seq if initial_prompt.absent_streak > 0 else None
                first_absent_ms = captured_ms if first_absent_frame is not None else None
                initial_prompt_details = initial_prompt.to_dict(
                    source_frame=self._policy_source_frame,
                    first_absent_frame=first_absent_frame,
                    first_absent_ms=first_absent_ms,
                    confirmed_frame=signal.seq,
                    confirmed_ms=captured_ms,
                    received_ms=activated_ms,
                    observed_ms=observed_ms,
                    activated_ms=activated_ms,
                )
                timing.record_prompt_gate(initial_prompt_details)
            if chunk_state == 'skipped_state_changed':
                self._chunk_skipped_gen = self.generation
                timing.mark_chunk_outcome('skipped_state_changed', change=stale_change)
            elif chunk_state in ('skipped_prompt_absent', 'skipped_prompt_changed'):
                self._chunk_skipped_gen = self.generation
                reason = 'prompt_changed' if chunk_state == 'skipped_prompt_changed' else 'prompt_absent'
                timing.mark_chunk_outcome(
                    chunk_state,
                    prompt_details={**(initial_prompt_details or {}), 'reason': reason},
                )
                self.visual.publish(
                    reason, signal, self.generation,
                    effect='reobserve_fresh_frame', urgent=True, refresh_review=True,
                )
                self.applied_seq = max(self.applied_seq, signal.seq)
            elif chunk_state in ('waiting', 'waiting_prompt'):
                timing.mark_chunk_outcome(chunk_state)
            self._policy_chunk_state = (
                self.chunks.base
                if (self.drive.chunk is not None
                    and chunk_state not in ('skipped_state_changed', 'skipped_prompt_absent', 'skipped_prompt_changed'))
                else None
            )
            self.publish_evidence(activated_ms)
            if self.started is None:
                self.started = self.last_tick = now
        if self.reactions.observe_status(signal, now, generation=self.generation):
            self.clear_stillness_wait()
            self.button_released = self.reactions.config.on_hit == 'release'
            captured_ms = round((signal.captured - self.origin) * 1000)
            self.note_confirmed_state_change(ConfirmedStateChange(
                kind='status_changed', frame=signal.seq, policy=self.generation,
                onset_frame=signal.seq, onset_ms=captured_ms, confirmed_ms=captured_ms,
            ))
            self.visual.publish('status_changed', signal, self.generation,
                                effect='end_button' if self.button_released else self.reactions.config.on_hit)
        self._live_signal = (signal.seq, match.generation, signal.captured)
        d = self.drive
        if signal.seq == self.last_seq and self._beat_deadline is not None:
            due = self._short_deadline(signal.seq, match.generation, signal.captured, now)
            deadline = self._beat_deadline if due is None else min(self._beat_deadline, due)
            if now < deadline:
                return
        if self.short:
            self.short.resource_blocks = frozenset(key for r in match.resources for key in r.unavailable)
        if signal.seq != self.last_seq:
            self.last_seq = signal.seq
            self.last_match = match
            if match.generation == self.generation:
                self.cue_journal.record_diagnostics(signal.seq, self.generation, match.cue_diagnostics or ())
                self.last_cue_diagnostics = (
                    merge_dispatch_skips(match.cue_diagnostics, self.chunks.cue_events, self.generation)
                    if match.cue_diagnostics else []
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
                obs_event = self.chunks.evidence.event
                reaction = self.reactions.observe(d, signal, now, pending=self.pending is not None,
                                                  unavailable=unavailable)
                self.publish_evidence(self._now_ms(now), obs_seq=signal.seq, obs_event=obs_event)
            if reaction in ('enter', 'refresh', 'icon_stop'):
                # Allow at most one cue-triggered review cancellation per policy so rapid combat
                # cues never starve the remote Actor across consecutive reviews while 125Hz reflexes keep firing.
                should_refresh = reaction != 'refresh' or self._cue_refreshed_gen != self.generation
                if reaction == 'refresh' and should_refresh:
                    self._cue_refreshed_gen = self.generation
                if should_refresh:
                    self.clear_stillness_wait()
                self.visual.publish({'refresh': 'cue', 'enter': 'gauge', 'icon_stop': 'icon'}[reaction],
                                    signal, self.generation, effect=reaction,
                                    urgent=reaction == 'refresh' and should_refresh,
                                    refresh_review=should_refresh)
                self.applied_seq = signal.seq
            if reaction == 'enter' and self.short:
                self.short.entered(signal.seq, measuring=bool(self.reactions.meters))
            if reaction in ('enter', 'icon_stop'):
                self._finalize_unstarted_policy_chunk('gauge' if reaction == 'enter' else 'icon_stop')
                if self._chunk_skipped_gen == self.generation:
                    self._chunk_skipped_gen = None
                self._policy_started_at = now
                self.clear_stillness_wait()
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
            self.short.guard_journal.clear_dispatch_ms()
            self.short.select(signal, self.control_epoch, self.chunks, now, LIVE_EDGE_MAX_AGE)
            self.publish_evidence(self.short.guard_journal.take_dispatch_ms())
        if (d is not None and not d.cues and self.short is not None and self.short.guard is not None
                and self.short.standby_cues and self.detector is not None
                and match.generation == self.generation):
            activated = list(self.short.standby_cues)
            if self.detector.attach_cues(self.generation, activated):
                self.drive = d = d.model_copy(update={'cues': activated})
        if self._retired_for_successor is not None:
            if self.pending is None or self.pending[0] != self._retired_for_successor:
                self._retired_for_successor = None
                self._retired_cues = None
                self.chunks.clear()
                self.reactions.rechecks.clear()
            else:
                self.next_deadline = now + WRITER_TICK_MS / 1000
                apply_controls(self, [], None, None, now, signal, cancelled)
                self.publish_evidence()
                return
        if d is not None:
            advance_drive(self, d, signal, now, cancelled)
        elif self.generation and (self.chunks.reflex or self.down):
            # A finite Actor reaction can finish without a locomotion plan.
            self.next_deadline = now + WRITER_TICK_MS / 1000
            controls, _ = self.chunks.active_controls(now)
            apply_controls(self, sorted(controls) if self.chunks.reflex else [], None, None, now, signal, cancelled)
        self.publish_evidence()

    def _now_ms(self, at: float | None = None) -> int:
        t = self.clock() if at is None else at
        return round((t - self.origin) * 1000)

    def publish_evidence(self, exec_ms: int | None = None, *, obs_seq: int | None = None,
                         obs_event: dict | None = None, reflex=None) -> None:
        """Publish immutable cue & trial snapshots at exact execution ms and sensor seq."""
        ms = self._now_ms() if exec_ms is None else exec_ms
        focus: tuple[dict, ...] = ()
        if (reflex is not None or self.chunks.reflex is not None
                or self.chunks._suspended is not None or self.chunks.evidence.event is not None):
            items = []
            for obj in (reflex, self.chunks.reflex, self.chunks._suspended):
                ev = getattr(obj, 'event', None)
                if ev is not None:
                    items.append(ev)
            ev = self.chunks.evidence.event
            if ev is not None:
                items.append(ev)
            focus = tuple(items)
        self.cue_journal.record_execution(ms, self.chunks.cue_events, focus_events=focus)
        if obs_seq is not None:
            if obs_event is not None:
                self.cue_journal.record_observation(obs_seq, obs_event)
            current_obs = self.chunks.evidence.event
            if current_obs is not None and current_obs is not obs_event:
                self.cue_journal.record_observation(obs_seq, current_obs)
        if self.short is not None:
            self.trial_journal.record_execution(
                ms, self.short.history, self.short.guard_journal.trials, focus_events=focus,
            )
            self.short.guard_journal.sync_dispatched(at_ms=ms)

    def record_cue_diagnostics(self, seq: int, policy: int, raw_diagnostics) -> bool:
        """Record raw per-frame cue diagnostics (including explicit empty) from either sensor or writer."""
        return self.cue_journal.record_diagnostics(seq, policy, raw_diagnostics or ())

    def trim_cue_diagnostics(self, first_frame: int) -> int:
        """Release cue diagnostics strictly older than `first_frame` when Episode.frames trims."""
        return self.cue_journal.trim_diagnostics(first_frame)

    def record_trial_bars_evidence(self, obs_ms: int) -> None:
        if self.short is not None:
            self.trial_journal.record_bars(obs_ms, self.short.history)

    def cue_events_at(self, seq: int, *, through_ms: int, limit: int | None = None) -> tuple[dict, ...]:
        """Return immutable cue_events with execution <= through_ms and sensor readings <= seq."""
        return self.cue_journal.at(seq, through_ms=through_ms, limit=limit)

    def cue_events_latest(self, *, limit: int | None = None) -> tuple[dict, ...]:
        """Return immutable latest cue_events across the active episode."""
        return self.cue_journal.latest(limit=limit)

    def cue_diagnostics_at(self, seq: int, *, through_ms: int) -> tuple[dict, ...]:
        """Return isolated cue diagnostics for the policy active at <= seq merged with <= through_ms events."""
        return self.cue_journal.diagnostics_at(seq, through_ms=through_ms)

    def cue_diagnostics_latest(self) -> tuple[dict, ...]:
        """Return isolated latest cue diagnostics across the active episode."""
        return self.cue_journal.diagnostics_latest()

    def trials_at(self, seq: int, *, through_ms: int, first_frame: int = 0) -> tuple[dict, ...]:
        """Return immutable trial snapshots with execution <= through_ms and frame in [first_frame, seq]."""
        return self.trial_journal.at(seq, through_ms=through_ms, first_frame=first_frame)

    def state_snapshot(self) -> dict:
        return build_drive_snapshot(self)

    def review_snapshot(self, captured=None) -> dict:
        state = self.state_snapshot()
        self.visual.acknowledge()
        state.update(self.feedback.take(self.down))
        if self.partner:
            at = self.clock() if captured is None else captured
            self.partner.align(state, round((at-self.origin)*1000), self.feedback.movement)
        if self._blocked_since_review:
            state['interval_blocked_controls'] = sorted(self._blocked_since_review)
            self._blocked_since_review.clear()
        state['stillness_updates'] = self.travel.take_review_updates(cutoff=captured)
        return state

    def stats(self):
        stats = build_drive_stats(self)
        if self.partner:
            stats['cooperation'] = self.partner.report()
        return stats
