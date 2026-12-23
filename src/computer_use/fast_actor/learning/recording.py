"""Bounded, viewport-only recorder. WGC frames and dispatched edges share the writer's QPC origin."""
from __future__ import annotations

from collections import deque
from dataclasses import asdict
from time import perf_counter

import cv2
import numpy as np

from src.runtime_cancellation import raise_if_cancel_requested
from ...contracts import ComputerUseError
from ...realtime.bar_state import BarReading
from ...realtime.combat_observation import CombatObservationTracker, ObservationLoss, explicit_combat_intent
from ...realtime.horizon_contracts import copy_journal_entry
from ...realtime.anticipation import Prediction, Rule
from .move_retrieval import MoveRetrieval
from ...realtime.observed_meter import Meter
from ...realtime.player_evidence import PlayerTimeline
from ...realtime.resource_signal import Loss, Resource, ResourceHistory
from ...realtime.short_horizon import ShortHorizon
from ...realtime.visual_events import ConfirmedStateChange
from ...realtime.trajectory import Trajectories
from ...realtime.subject_tracks import Subjects
from ...realtime.learned_state import StateMonitor
from ...realtime.key_prompt import PromptReader
from .damage_replay import DamageReplay
from .detector_handover import DetectorHandover
from .guard_observation import GuardObservation
from .impact_evidence import capture_intervention
from .signal_discovery import discover_loss_bursts
from ..route_trail import TrailRecorder
from ..terminal_screen import TerminalScreen, TerminalScreenMatch, TerminalScreenWatcher
from ..terminal_watch import TERMINAL_WATCH_INTERVAL_SEC, TerminalWatchStats, observe_terminal_screens as _observe_terminal_screens
from .frame_trace_format import next_player_window, snapshot_trial_pointers, unavailable_trace_stats
from .recording_types import Clip, Edge, IncidentWindows, Sample, SceneState, assisted


class Episode:
    """Perception worker consumes the latest verified frame. No backlog or inference on the input path."""

    def __init__(self, size: tuple[int, int], resource: Resource | Meter | None, rules: tuple[Rule, ...],
                 eligible: frozenset[int], controls, moves=(), *,
                 terminal_screens: tuple[TerminalScreen, ...] = ()):
        self.size, self.resource = size, resource
        if resource:
            resource.check(size)
        self.motion = Trajectories()
        self.subjects = Subjects()
        self.damage = DamageReplay()
        self.prior_impacts = ()
        self.monitor = StateMonitor()
        self.prompts = PromptReader()
        self.tutor = self.tactics = None
        self.timing_choices = []
        self.history = ResourceHistory(resource.min_loss) if resource else None
        self.observation_validity = CombatObservationTracker() if resource else None
        self._last_observation_loss: ObservationLoss | None = None
        self.terminal_screens = TerminalScreenWatcher(terminal_screens)
        self._last_terminal_match: TerminalScreenMatch | None = None
        self.terminal_matches: deque[dict] = deque(maxlen=16)
        self.terminal_watch_stats = TerminalWatchStats()
        self._terminal_watcher_dedicated = False
        self._terminal_clock_reset_frame = -1
        self._applied_terminal_clock_reset = -1
        self._handover = DetectorHandover(self, rules, eligible)
        self.shadow = self._handover.shadow
        self.short = ShortHorizon(eligible, controls, self.record)
        self.retrieval = MoveRetrieval(moves)
        self.previous_phase_frames = 0
        self.phase_log = deque(maxlen=100)
        self.forecasts = deque(maxlen=128)
        self.frames: deque[Sample] = deque()
        self.incidents = IncidentWindows()
        self.player_trace: PlayerTimeline | None = None
        self.learned_through = -1
        self.visible_total = self.obscured_total = 0
        self.held_origins = {}
        self.inputs_truncated = False
        self.edges: deque[Edge] = deque(maxlen=8192)
        self.predictions: deque[Prediction] = self._handover.summary_predictions
        self.losses: deque[Loss] = deque(maxlen=16)
        self.recent: deque[SceneState] = deque(maxlen=24)
        self.segment = self.total = self.stale = self.encoded_bytes = 0
        self.costs: deque[float] = deque(maxlen=2048)
        self.ages: deque[float] = deque(maxlen=2048)
        self.latest: SceneState | None = None
        self._latest_cue_diagnostics: tuple[dict, ...] = ()
        self.latest_cue_events: tuple[dict, ...] = ()
        self._writer = None
        self.recent_bursts: deque[dict] = deque(maxlen=12)
        self.trails = TrailRecorder()
        self._damage_refreshed_gen = 0
        self.trace_recorder = None
        self.trace_unavailable_reason: str | None = None
        self._trace_last_ms: int | None = None
        self._trace_player_through: int = -1
        self._trace_order_seq: int = 0
        self._trace_published_frame: int | None = None
        self._trace_published_seq: int | None = None
        self._trace_published_epoch = None
        self._trace_writer = None

    def attach_trace(self, recorder, *, unavailable_reason: str | None = None) -> None:
        self.trace_recorder = recorder
        self.trace_unavailable_reason = unavailable_reason
        self._trace_last_ms = None
        self._trace_player_through = -1
        self._trace_order_seq = 0
        self._trace_published_frame = None
        self._trace_published_seq = None
        self._trace_published_epoch = None
        self._trace_writer = None

    def close_trace(self, *, reason: str = 'normal') -> dict | None:
        self._trace_writer = None
        if self.trace_recorder is None:
            return None
        return self.trace_recorder.close(
            reason=reason, player_trace=self.player_trace, inputs_truncated=self.inputs_truncated,
        )

    def _trace_sample(self, state: SceneState, *, trials=None, stale_epoch: bool = False,
                      ready_ms: int | None = None, published_ms: int | None = None,
                      publish_seq: int | None = None) -> None:
        if self.trace_recorder is None:
            return
        player_window, through = next_player_window(self.player_trace, self._trace_last_ms, self._trace_player_through, state.sample.ms)
        self._trace_last_ms = state.sample.ms
        if through > self._trace_player_through:
            self._trace_player_through = through
        self.trace_recorder.enqueue_sample(
            state, trials=trials, player_window=player_window, stale_epoch=stale_epoch,
            ready_ms=ready_ms, published_ms=published_ms, publish_seq=publish_seq,
        )

    @property
    def latest_cue_diagnostics(self) -> tuple[dict, ...]:
        if self._writer is not None:
            return self._writer.cue_diagnostics_latest()
        return self._latest_cue_diagnostics

    @latest_cue_diagnostics.setter
    def latest_cue_diagnostics(self, value: tuple[dict, ...]) -> None:
        self._latest_cue_diagnostics = value

    def latest_response_frame(self, last_frame: int, *, through_ms: int,
                              after_frame: int, reasons: frozenset[str]) -> int | None:
        if self.short.guard_journal.has_trial_journal:
            return self.short.guard_journal.latest_response_frame(
                last_frame, through_ms=through_ms, after_frame=after_frame, reasons=reasons,
            )
        best: int | None = None
        for trial in self.short.history:
            frame = trial.get('frame', -1)
            if after_frame < frame <= last_frame and trial.get('presses') and trial.get('reason') in reasons:
                if best is None or frame > best:
                    best = frame
        return best

    @property
    def clock(self):
        return self.retrieval.clock

    @property
    def predictors(self):
        return self._handover.predictors

    @predictors.setter
    def predictors(self, value) -> None:
        self._handover.predictors = value

    @property
    def _pending_install(self):
        return self._handover.pending_install

    def _drain_shadow_predictions(self) -> tuple[Prediction, ...]:
        return self._handover.drain_shadow_predictions()

    def _commit_pending_install(self) -> bool:
        return self._handover.commit_pending()

    def flush_shadow(self, *, timeout: float | None = None, cancel=None) -> bool:
        """Wait for off-path shadow validation to catch up, advance pending windows, and commit handovers."""
        caught_up = self.shadow.wait_through(timeout=timeout, cancel=cancel)
        self._drain_shadow_predictions()
        self.incidents.advance(self)
        if caught_up:
            self._commit_pending_install()
        return caught_up

    def finish_shadow(self, *, wait: bool = True, cancel=None) -> None:
        """Drain and close off-path shadow validation at episode end without masking primary failures."""
        if not self.shadow.has_history and not self.shadow.active:
            self.shadow.close(wait=False)
            return
        if not wait or (cancel is not None and cancel.is_set()):
            self.shadow.close(wait=False)
            return
        try:
            self.flush_shadow(cancel=cancel)
        except BaseException:
            self.shadow.close(wait=False)
            raise
        self.shadow.close(wait=True, cancel=cancel)

    def complete_shadow_clip(self, clip: Clip, *, cancel=None) -> Clip:
        """Wait for off-path shadow validation through clip's last frame and merge coverage/predictions."""
        if not self.shadow.has_history:
            return clip
        return self.shadow.merge_clip(clip, wait=True, bounded=True, cancel=cancel)

    def try_install(self, detectors, through: int) -> bool:
        """Atomically install detectors at a clean frame boundary or stage monotonic handover."""
        return self._handover.try_install(detectors, through)

    def poll_staged_install(self, detectors, through: int) -> str:
        """Check whether a staged handover committed at a clean gap, is still pending, or was superseded."""
        return self._handover.poll_staged_install(detectors, through)

    def install(self, detectors, through: int):
        """At a decision boundary under the engine condition. Stages handover if a frame or promotion is in flight."""
        self._handover.install(detectors, through)

    def record(self, ms, policy, key, down, dx, dy, reflex, origin=None, *, transferred=False):
        # Tiny append only. Native input already dispatched by DriveScheduler.
        receipt = self.short.receipts.get(policy)
        if receipt is not None:
            receipt.record(ms, key, down, dx, dy, transferred)
        if key:
            if down:
                self.held_origins[key] = origin
            else:
                origin = self.held_origins.pop(key, origin)
        edge_reflex = (
            reflex if (key and not transferred and reflex is not None and origin == f'reflex:{reflex.reason}')
            else None
        )
        event = (
            edge_reflex.event if edge_reflex is not None and edge_reflex.reason in (
                'timed_guard', 'visual_trial', 'confirmed_loss', 'intercept', 'after_clear')
            else None
        )
        if event and down and 'sample_ms' in event:
            event.setdefault('first_press_delay_ms', ms-event['sample_ms'])
        if len(self.edges) == self.edges.maxlen:
            self.inputs_truncated = True
        edge = Edge(ms, policy, key or 'move_relative', down, dx, dy,
                    event['frame'] if event else None, transferred,
                    'transferred' if transferred else origin)
        self.edges.append(edge)
        if self.trace_recorder is not None:
            self._trace_order_seq += 1
            order_seq = self._trace_order_seq
            pub_frame = self._trace_published_frame
            pub_seq = self._trace_published_seq
            pub_epoch = self._trace_published_epoch
            if pub_frame is None:
                pub_state = 'none'
            elif pub_epoch is not None and (
                pub_epoch.is_set()
                or (self._trace_writer is not None
                    and getattr(self._trace_writer, 'control_epoch', pub_epoch) is not pub_epoch)
            ):
                pub_state = 'stale_epoch'
            else:
                pub_state = 'current'
            self.trace_recorder.enqueue_edge(
                edge, reflex=edge_reflex, event=event,
                order_seq=order_seq, episode_frame=pub_frame,
                episode_publish_seq=pub_seq, episode_state=pub_state,
            )

    def clip(self, *, through_frame: int | None = None,
             cue_events: tuple[dict, ...] | None = None,
             cue_diagnostics: tuple[dict, ...] | None = None,
             wait_shadow: bool = True,
             cancel=None,
             samples_override: tuple[Sample, ...] | None = None,
             has_edges: bool | None = None,
             edge_tail_id: int | None = None,
             window_token: int | None = None) -> Clip:
        if cancel is not None:
            raise_if_cancel_requested(cancel)
        self._drain_shadow_predictions()
        if samples_override is not None:
            frames = tuple(s for s in samples_override if through_frame is None or s.frame <= through_frame)
        else:
            frames = tuple(self.frames) if through_frame is None else tuple(s for s in self.frames if s.frame <= through_frame)
        if not frames:
            return Clip((), (), (), ())
        first = frames[0].ms
        last_ms = frames[-1].ms
        first_frame, last_frame = frames[0].frame, frames[-1].frame
        edges = tuple(self.edges)
        if has_edges is False:
            edges = ()
        elif edge_tail_id is not None and edges:
            for idx in range(len(edges) - 1, -1, -1):
                if id(edges[idx]) == edge_tail_id:
                    edges = edges[:idx + 1]
                    break
        player = None
        if self.player_trace:
            player, through = self.player_trace.read(first, last_ms, limit=256)
            if player is None and through < last_ms:
                player = dict(source='player', from_ms=first, through_ms=through, frame_ms=last_ms,
                              incomplete=False, omitted=0, actions=[])
        bounded = through_frame is not None
        writer = self._writer
        if cue_events is not None:
            source_cues = tuple(copy_journal_entry(e) for e in cue_events)
        elif bounded:
            source_cues = (
                writer.cue_events_at(last_frame, through_ms=last_ms, limit=32)
                if writer is not None else ()
            )
        else:
            source_cues = (
                writer.cue_events_latest(limit=32)
                if writer is not None else tuple(copy_journal_entry(e) for e in self.latest_cue_events[-32:])
            )
        if cue_diagnostics is not None:
            clip_diagnostics = tuple(copy_journal_entry(r) for r in cue_diagnostics)
        elif bounded:
            clip_diagnostics = (
                writer.cue_diagnostics_at(last_frame, through_ms=last_ms)
                if writer is not None else ()
            )
        elif writer is not None:
            clip_diagnostics = writer.cue_diagnostics_latest()
        else:
            clip_diagnostics = tuple(copy_journal_entry(r) for r in self._latest_cue_diagnostics)
        clip_edges = tuple(e for e in edges if first <= e.ms <= last_ms) if bounded else tuple(e for e in edges if e.ms >= first)
        clip_predictions = self._handover.clip_live_predictions(first, last_ms, last_frame, bounded=bounded)
        clip_forecasts = (tuple(f for f in self.forecasts if first <= f.ms <= last_ms and f.frame <= last_frame)
                          if bounded else tuple(f for f in self.forecasts if f.ms >= first))
        clip_damage = (tuple(s for s in self.damage.snapshot() if first <= s.at_ms <= last_ms)
                       if bounded else tuple(s for s in self.damage.snapshot() if s.at_ms >= first))
        clip_cues = (tuple(e for e in source_cues if first_frame <= e.get('frame', 0) <= last_frame)
                     if bounded else tuple(e for e in source_cues if e.get('frame', 0) >= first_frame))
        clip_bursts = (tuple(b for b in self.recent_bursts if first_frame <= b.get('loss_frame', 0) <= last_frame)
                       if bounded else tuple(b for b in self.recent_bursts if b.get('loss_frame', 0) >= first_frame))
        if bounded and writer is not None:
            clip_trials = writer.trials_at(last_frame, through_ms=last_ms, first_frame=first_frame)
        elif bounded and self.short.guard_journal.has_trial_journal:
            clip_trials = self.short.guard_journal.trials_at(last_frame, through_ms=last_ms, first_frame=first_frame)
        else:
            clip_trials = self.short.guard_journal.snapshot(self.short.history, first_frame, last_frame)
        clip_opportunities = (
            self.short.guard_journal.opportunity_snapshot_at(first_frame, last_frame, through_ms=last_ms)
            if bounded
            else self.short.guard_journal.opportunity_snapshot(first_frame, last_frame)
        )
        clip = Clip(frames, clip_edges, clip_predictions, clip_trials,
                    player, clip_forecasts, clip_damage,
                    clip_diagnostics, clip_cues, clip_bursts,
                    self.inputs_truncated or any(e.ms < first for e in edges),
                    clip_opportunities,
                    self.short.directions.keys)
        if self.shadow.has_history:
            clip = self.shadow.merge_clip(
                clip, wait=wait_shadow, bounded=bounded, cancel=cancel, window_token=window_token,
            )
            if wait_shadow:
                self._drain_shadow_predictions()
                self._commit_pending_install()
        return clip

    def discontinuity(self):
        self._handover.on_discontinuity()
        self.motion.reset()
        self.subjects.reset()
        self.history = ResourceHistory(self.resource.min_loss) if self.resource else None
        if self.observation_validity is not None:
            self.observation_validity.on_discontinuity()
        if not self._terminal_watcher_dedicated:
            self.terminal_screens.on_discontinuity()
        self.trails.on_discontinuity()

    def sample(self, seq: int, ms: int, frame, policy: int, *, jpeg: bytes | None = None,
               resources: tuple[BarReading, ...] = (), record_trace: bool = True,
               combat_context: bool | None = None,
               experiment_allowed: bool | None = None,
               guard_observation: GuardObservation | None = None) -> SceneState:
        started = perf_counter()
        if self.frames:
            last = self.frames[-1]
            if last.frame >= seq or ms <= last.ms:
                raise ValueError('Non-monotonic gameplay evidence.')
            if ms-last.ms > 180:
                self.discontinuity()
        resized = False
        if frame.shape[1] > 512:
            ratio = 512/frame.shape[1]
            frame = cv2.resize(frame, (512, max(1, round(frame.shape[0]*ratio))), interpolation=cv2.INTER_AREA)
            jpeg = None
            resized = True
        motion = self.motion.observe(frame, ms)
        subjects = self.subjects.observe(frame, motion, ms)
        reading = self.resource.inspect(frame, self.size) if self.resource else None
        level = reading.level if reading else None
        obscured = bool(reading and reading.obscured)
        loss = self.history.observe(seq, ms, level, obscured=obscured) if self.history else None
        obs_loss = None
        if self.observation_validity is not None:
            in_combat = (
                bool(combat_context or loss is not None)
                if combat_context is not None
                else bool(loss is not None or self.short.combat_active or self.short.guard is not None)
            )
            obs_loss = self.observation_validity.observe(
                seq, ms, self.segment, level,
                obscured=obscured,
                combat_context=in_combat,
            )
        self._last_observation_loss = obs_loss
        observation_lost = bool(self.observation_validity is not None and self.observation_validity.is_lost)
        can_experiment = (
            experiment_allowed
            if experiment_allowed is not None
            else (self.short.guard is not None or self.short.allow_experiment)
        )
        standby_traversal = guard_observation is not None and guard_observation.standby(
            self.observation_validity, self.segment, visible=level is not None or obscured,
            loss_detected=loss is not None,
        )
        experimenting = not observation_lost and can_experiment and not standby_traversal
        objects, hits = {}, []
        snapshot = self._handover.begin_frame()
        clock = snapshot.clock
        segment_snapshot = snapshot.segment
        try:
            if obs_loss is not None:
                clock.reset_pending()
            if experimenting and not clock.experimenting:
                clock.next_probe = 0
            clock.experimenting = experimenting
            forecast = (
                None if observation_lost
                else clock.observe(seq, ms, segment_snapshot, frame, subjects, self.prior_impacts+self.damage.snapshot())
            )
            objects, hits = self._handover.evaluate_live(snapshot, seq, ms, frame, motion, loss)
            if snapshot.shadow_active:
                self.shadow.submit(seq, ms, segment_snapshot, frame, motion, loss, owned=resized)
            phases_desc = tuple(clock.phases.describe(ms, subjects))
        finally:
            self._handover.end_frame()
        if self.shadow.has_history:
            self._drain_shadow_predictions()
        if jpeg is None:
            ok, data = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 88])
            if not ok:
                raise ComputerUseError('Cannot retain learning evidence.')
            jpeg = data.tobytes()
        sample = Sample(seq, ms, policy, jpeg, level, loss, motion, segment_snapshot, obscured, tuple(objects), subjects, resources)
        self.frames.append(sample)
        self.encoded_bytes += len(jpeg)
        while len(self.frames) > 1 and (ms-self.frames[0].ms > 30_000 or self.encoded_bytes > 32*1024*1024):
            self.encoded_bytes -= len(self.frames.popleft().jpeg)
        min_frame = self.frames[0].frame
        retained_floor = self.incidents.earliest_retained_frame
        evidence_floor = min(min_frame, retained_floor) if retained_floor is not None else min_frame
        self.short.guard_journal.trim(evidence_floor)
        if self._writer is not None and hasattr(self._writer, 'trim_cue_diagnostics'):
            self._writer.trim_cue_diagnostics(evidence_floor)
        self._handover.record_live_hits(hits)
        self._handover.trim_live(evidence_floor)
        if self.shadow.has_history:
            self.shadow.trim(min_frame)
        self.visible_total += int(level is not None)
        self.obscured_total += int(obscured)
        self.total += 1
        self.costs.append((perf_counter()-started)*1000)
        state = SceneState(sample, objects, tuple(hits), forecast, phases_desc,
                           self.monitor.observe(frame, seq, segment_snapshot))
        if record_trace and self.trace_recorder is not None:
            self._trace_sample(state, trials=snapshot_trial_pointers(self.short, seq))
        return state

    def _on_confirmed_loss(
        self, loss: Loss, signal, generation: int, writer, engine, *, last_terminal: int = -1,
    ) -> None:
        self.losses.append(loss)
        if loss.decline_from is not None:
            return
        onset = getattr(loss, 'frame', None)
        if signal.seq < last_terminal or (isinstance(onset, int) and onset < last_terminal):
            return
        change = ConfirmedStateChange(
            kind='damage',
            frame=signal.seq,
            policy=generation,
            onset_frame=getattr(loss, 'frame', None),
            onset_ms=getattr(loss, 'at_ms', None),
            confirmed_ms=getattr(loss, 'confirmed_ms', None),
            before=getattr(loss, 'before', None),
            after=getattr(loss, 'after', None),
        )
        note_change = getattr(writer, 'note_confirmed_state_change', None)
        if callable(note_change):
            note_change(change)
        elif hasattr(writer, 'visual') and hasattr(writer.visual, 'record_state_change'):
            writer.visual.record_state_change(change)
        was_unarmed = self.short.guard is None
        in_travel_only = bool(
            writer.drive and writer.drive.travel
            and writer.drive.chunk is None and writer.drive.button is None
        )
        self.short.wake_on_damage(generation)
        if (was_unarmed or in_travel_only) and generation != self._damage_refreshed_gen:
            self._damage_refreshed_gen = generation
            writer.visual.publish(
                'damage', signal, generation, effect='entered_combat',
                urgent=True, refresh_review=True,
            )
            engine.condition.notify_all()

    def commit_terminal_match_locked(
        self,
        terminal_match,
        signal,
        writer,
        engine,
        *,
        reset_clock: bool = False,
        ready_ts: float | None = None,
    ) -> None:
        """Apply a confirmed terminal enter/exit transition under engine.condition without mutating MoveClock cross-thread."""
        self._last_terminal_match = terminal_match
        entry = asdict(terminal_match)
        exited = getattr(terminal_match, 'transition', 'entered') == 'exited'
        cutoff = terminal_match.onset_frame if exited else signal.seq
        kind = 'terminal_view_exited' if exited else 'prior_terminal_view'
        if reset_clock:
            self.clock.reset_pending()
            self._applied_terminal_clock_reset = max(self._applied_terminal_clock_reset, terminal_match.frame)
        else:
            self._terminal_clock_reset_frame = max(self._terminal_clock_reset_frame, terminal_match.frame)
        retired_gens = writer.retire_stale_actions_for_terminal_view(
            signal, cutoff_frame=cutoff, kind=kind,
        )
        for gen in retired_gens:
            self.short.retire_stale_policy(gen, reason=kind)
        if self.tactics:
            self.tactics.retire_stale_for_terminal_view(cutoff, reason=kind)
        engine.condition.notify_all()
        origin = getattr(engine, 'origin', None)
        capture_ts = getattr(signal, 'captured', None)
        if ready_ts is not None and isinstance(origin, (int, float)):
            commit_done_ts = perf_counter()
            entry['ready_ms'] = round((ready_ts - origin) * 1000)
            entry['committed_ms'] = round((commit_done_ts - origin) * 1000)
            entry['ready_to_commit_ms'] = round((commit_done_ts - ready_ts) * 1000, 2)
            if isinstance(capture_ts, (int, float)):
                entry['capture_to_ready_ms'] = round((ready_ts - capture_ts) * 1000, 2)
                entry['capture_to_commit_ms'] = round((commit_done_ts - capture_ts) * 1000, 2)
                if not reset_clock:
                    self.terminal_watch_stats.record_commit(
                        ready_to_commit_ms=entry['ready_to_commit_ms'],
                        capture_to_commit_ms=entry['capture_to_commit_ms'],
                    )
        self.terminal_matches.append(entry)

    def observe_terminal_screens(self, engine, detector, *, interval_sec: float = TERMINAL_WATCH_INTERVAL_SEC) -> None:
        _observe_terminal_screens(self, engine, detector, interval_sec=interval_sec)

    def observe(self, engine, detector):
        previous = -1
        last_time = -1.
        prior_epoch = None
        while not engine.cancel.is_set():
            with engine.condition:
                frame, signal, writer = engine.latest_frame, engine.signal, engine.scheduler
                if (not frame or frame.seq <= previous or frame.captured-last_time < (.022 if self.clock.templates else .04) or not signal
                        or frame.seq != signal.seq or writer.paused_at is not None):
                    engine.condition.wait(.01)
                    continue
                previous, last_time = frame.seq, frame.captured
                epoch, generation = writer.control_epoch, signal.match.generation
                self._writer = writer
                if self.trace_recorder is not None:
                    self._trace_writer = writer
                writer_gen = writer.generation
                guard_observation = GuardObservation.capture(writer, self.short, signal.match)
                gauge_active = guard_observation.gauge_active
                active_reflex = getattr(getattr(writer, 'chunks', None), 'reflex', None)
                reflex_obs_dep = bool(active_reflex is not None and active_reflex.reason != 'stillness')
                short_combat = self.short.policy_combat_for(generation)
                experiment_allowed = self.short.policy_experiment_for(generation)
                if guard_observation.pending:
                    pending_source = getattr(writer, 'pending_source', None)
                    pending_dep = getattr(writer, 'pending_obs_dependency', None)
                    combat_context = bool(
                        short_combat
                        or (pending_source is not None and pending_source[1])
                        or explicit_combat_intent(guard_observation.drive)
                    )
                    obs_dependent = bool(
                        (pending_dep is not None and pending_dep[0] == generation)
                        or reflex_obs_dep
                        or gauge_active
                    )
                    policy_source_frame = pending_source[0] if pending_source is not None else -1
                else:
                    combat_context = bool(
                        short_combat
                        or (writer_gen == generation and (
                            getattr(writer, 'policy_combat', False)
                            or explicit_combat_intent(guard_observation.drive)
                        ))
                    )
                    active_obs_dep = getattr(writer, 'policy_obs_dependency', None)
                    obs_dependent = bool(
                        (active_obs_dep is not None
                         and active_obs_dep[0] == generation
                         and active_obs_dep[0] == writer_gen)
                        or reflex_obs_dep
                        or gauge_active
                    )
                    policy_source_frame = getattr(writer, 'policy_source_frame', -1)
                last_obs_loss = getattr(writer.visual, 'last_observation_loss', -1)
                if (self.observation_validity is not None and self.observation_validity.is_lost
                        and combat_context and last_obs_loss >= 0
                        and policy_source_frame > last_obs_loss):
                    self.observation_validity.note_fresh_combat_policy()
                if writer.partner:
                    self.player_trace = writer.partner.timeline
            if epoch is not prior_epoch:
                self.discontinuity()
                prior_epoch = epoch
            if self._terminal_clock_reset_frame > self._applied_terminal_clock_reset:
                self.clock.reset_pending()
                self._applied_terminal_clock_reset = self._terminal_clock_reset_frame
            bgr = detector.viewport(frame.pixels)
            state = self.sample(frame.seq, round((frame.captured-engine.origin)*1000), bgr, generation,
                                resources=signal.match.resources, record_trace=False,
                                combat_context=combat_context or obs_dependent,
                                experiment_allowed=experiment_allowed,
                                guard_observation=guard_observation)
            watch = self.tactics.watch if (self.tactics and self.tactics.armed_epoch is epoch
                                            and self.short.allow_prompt) else None
            prompt_image = detector.prompt_viewport(frame.pixels) if watch else bgr
            prompt = self.prompts.observe(prompt_image, watch, state.sample, epoch)
            terminal_match = (
                self.terminal_screens.observe(frame.seq, state.sample.ms, state.sample.segment, bgr)
                if (self.terminal_screens.has_references and not self._terminal_watcher_dedicated) else None
            )
            ready_now = perf_counter()
            self.ages.append((ready_now-frame.captured)*1000)
            ready_ms = published_ms = publish_seq = None
            if self.trace_recorder is not None:
                clock = getattr(writer, 'clock', None)
                ready_clock = clock() if (callable(clock) and clock is not perf_counter) else ready_now
                ready_ms = round((ready_clock-engine.origin)*1000)
            stale_epoch = False
            trial_snap = None
            with engine.condition:
                if engine.cancel.is_set() or epoch.is_set() or writer.control_epoch is not epoch:
                    if prompt is not None:
                        self.prompts.release_unissued_hit(prompt)
                    self.stale += 1
                    stale_epoch = True
                    if self.trace_recorder is not None:
                        trial_snap = snapshot_trial_pointers(self.short, frame.seq)
                else:
                    if self._last_observation_loss is not None:
                        retired_gens = writer.retire_combat_policy(signal)
                        for gen in retired_gens:
                            self.short.retire_combat_observation(gen)
                        engine.condition.notify_all()
                    if terminal_match is not None:
                        self.commit_terminal_match_locked(
                            terminal_match, signal, writer, engine, reset_clock=True, ready_ts=ready_now,
                        )
                    last_terminal = getattr(writer.visual, 'last_terminal_view', -1)
                    observation_lost = bool(
                        self.observation_validity is not None and self.observation_validity.is_lost
                    )
                    watch_before_apply = self.tactics.watch if self.tactics else None
                    if self.tactics:
                        after_frame = max(
                            writer.visual.last_gauge_loss,
                            getattr(writer.visual, 'last_observation_loss', -1),
                        )
                        anchor_present = (
                            bool(state.sample.level is not None or state.sample.obscured)
                            if self.resource is not None else None
                        )
                        self.tactics.apply(self.short, epoch, generation, frame.seq, retrieval=self.retrieval,
                                           after=after_frame, terminal_after=last_terminal,
                                           measuring=bool(writer.reactions.meters),
                                           segment=state.sample.segment, anchor_present=anchor_present)
                    watch_after_apply = self.tactics.watch if self.tactics else None
                    if (watch_before_apply is not None
                            and (watch_after_apply is None
                                 or watch_after_apply.choice_key() != watch_before_apply.choice_key())):
                        self.prompts.handover_watch(
                            watch_before_apply,
                            watch_after_apply,
                            executed_hit=self.short.last_dispatched_prompt,
                        )
                    queued_prompt = False
                    if prompt and watch_after_apply is watch and not observation_lost and state.sample.frame >= last_terminal:
                        queued_prompt = self.short.offer_prompt(prompt, state.sample, frame.captured, epoch)
                    if prompt and not queued_prompt:
                        self.prompts.release_unissued_hit(prompt)
                    self.latest = state
                    self.short.state_reading = (epoch, frame.captured, state.unavailable)
                    self.short.observe_trial_bars(state.sample.ms, state.sample.resources, level=state.sample.level)
                    writer.record_trial_bars_evidence(state.sample.ms)
                    self.recent.append(state)
                    if state.forecast and not observation_lost and state.forecast.frame >= last_terminal:
                        self.forecasts.append(state.forecast)
                        move = (self.clock.proposals.get(state.forecast.impact_key) if state.forecast.impact_key
                                else self.clock.moves.get(state.forecast.move))
                        if move:
                            # The writer can activate a pending policy while the image is sampled.
                            current = GuardObservation.capture(writer, self.short, signal.match)
                            offer_standby = current.standby(
                                self.observation_validity, state.sample.segment,
                                visible=state.sample.level is not None or state.sample.obscured,
                                loss_detected=state.sample.loss is not None,
                            )
                            self.short.offer_contact(
                                state.forecast, move, generation, frame.captured, epoch,
                                age_ms=max(0, round((perf_counter()-frame.captured)*1000)),
                                speculative_allowed=not offer_standby,
                            )
                    if not observation_lost:
                        for hit in state.predictions:
                            if hit.frame >= last_terminal:
                                self.short.offer(hit, generation, frame.captured, epoch)
                    if state.sample.loss:
                        self._on_confirmed_loss(
                            state.sample.loss, signal, generation, writer, engine, last_terminal=last_terminal,
                        )
                    if state.sample.loss and self.short.on_loss:
                        loss = state.sample.loss
                        onset = loss.frame if loss.decline_from is None else loss.decline_from
                        origin = next((s for s in reversed(self.frames) if s.frame == onset), None)
                        if (origin and origin.policy == generation and origin.segment == state.sample.segment
                                and frame.seq >= last_terminal and onset >= last_terminal):
                            self.short.confirm_loss(frame.seq, generation, frame.captured, epoch,
                                                    sample_ms=state.sample.ms)
                    if self.monitor.entries and not observation_lost and state.sample.frame >= last_terminal:
                        self.short.offer_entry(self.monitor.entries, state.sample, frame.captured, epoch)
                    if not observation_lost and state.sample.frame >= last_terminal:
                        self.short.observe_motion(state.sample, frame.captured, epoch, metered=self.resource is not None)
                    if self.short.prompt or self.short.pending or state.forecast:
                        engine.condition.notify_all()
                    if writer.partner:
                        self.player_trace = writer.partner.timeline
                    if hasattr(writer, 'record_cue_diagnostics'):
                        writer.record_cue_diagnostics(
                            frame.seq, generation, getattr(signal.match, 'cue_diagnostics', ()) or (),
                        )
                    loss = state.sample.loss
                    intervention = (capture_intervention(self, state.sample, self.short.guard)
                                    if loss and loss.decline_from is None else None)
                    frames_snapshot = tuple(self.frames) if (loss and loss.decline_from is None) else ()
                    diag_snapshot = (
                        writer.cue_diagnostics_at(frame.seq, through_ms=state.sample.ms)
                        if (loss and loss.decline_from is None) else ()
                    )
                    edges_snapshot = tuple(self.edges)
                    player_trace = self.player_trace
                    trail_combat = bool(loss is not None or writer.reactions.gauge_fired)
                    trail_resource_present = bool(state.sample.level is not None or state.sample.obscured)
                    trail_observation_lost = self._last_observation_loss is not None
                    self.incidents.observe(self, state, wait_shadow=False)
                    if self.tactics:
                        notices = writer.visual.for_tactics(self.tactics.seen_visual, generation, frame.seq)
                    if self.trace_recorder is not None:
                        trial_snap = snapshot_trial_pointers(self.short, frame.seq)
                        clock = getattr(writer, 'clock', None)
                        pub_clock = clock() if callable(clock) else perf_counter()
                        published_ms = round((pub_clock-engine.origin)*1000)
                        self._trace_order_seq += 1
                        publish_seq = self._trace_order_seq
                        self._trace_published_frame = frame.seq
                        self._trace_published_seq = publish_seq
                        self._trace_published_epoch = epoch
            if self.trace_recorder is not None:
                self._trace_sample(
                    state, trials=trial_snap, stale_epoch=stale_epoch,
                    ready_ms=ready_ms, published_ms=published_ms, publish_seq=publish_seq,
                )
            if stale_epoch:
                continue
            if state.sample.motion and state.sample.motion.camera:
                self.trails.observe_camera(state.sample.motion.camera[0])
            self.trails.observe(
                bgr, state.sample.ms, edges_snapshot, player_trace,
                in_combat=trail_combat,
                resource_present=trail_resource_present,
                observation_lost=trail_observation_lost,
                segment=state.sample.segment,
            )
            if state.sample.loss:
                if frames_snapshot:
                    bursts = discover_loss_bursts(
                        frames_snapshot, state.sample.loss,
                        viewport_size=self.size, cue_diagnostics=diag_snapshot,
                    )
                    if bursts:
                        with engine.condition:
                            self.recent_bursts.extend(bursts)
                self.damage.submit(state.sample.loss, self.frames, state.sample.segment, intervention=intervention)
            if self.tactics:
                self.tactics.tick(self, state.sample, epoch, engine.cancel, notices=notices,
                                  impacts=self.damage.snapshot())
            if self.tutor:
                self.tutor.tick(self, engine.origin)

    def stats(self):
        if self.shadow.has_history and self.shadow.error is None:
            self._drain_shadow_predictions()
        def distribution(data):
            return [round(float(v), 2) for v in np.percentile(data, [50, 95])] if data else []
        result = dict(appearance=dict(self.clock.appearance), indexed_moves=len(self.clock.moves),
                    impact_plans=len(self.clock.proposals), indexed_prefixes=len(self.clock.templates), indexed_tracks=len(self.clock.named),
                    key_prompts=self.prompts.stats(),
                    retrieval=list(self.retrieval.events), timing_choices=self.timing_choices,
                    guard_opportunities=self.short.guard_journal.recent_opportunities_snapshot(),
                    learned_states=list(self.monitor.transitions), damage_replay=self.damage.stats(), subjects=self.subjects.stats(),
                    phase_matches=(list(self.phase_log)+list(self.clock.phases.seen))[-100:],
                    phase_frames=self.previous_phase_frames+self.clock.phases.frames,
                    sampled=self.total, retained=len(self.frames), retained_bytes=self.encoded_bytes,
                    skipped_incidents=self.incidents.skipped, learned_through=self.learned_through,
                    visible_total=self.visible_total, obscured_total=self.obscured_total,
                    visible_levels=sum(s.level is not None for s in self.frames),
                    obscured_levels=sum(s.obscured for s in self.frames),
                    rejected_epoch=self.stale, perception_ms_p50_p95=distribution(self.costs),
                    capture_to_ready_ms_p50_p95=distribution(self.ages),
                    forecasts=[asdict(f) for f in self.forecasts],
                    predictions=[asdict(p) for p in self.predictions],
                    shadow_validation=self.shadow.stats(),
                    terminal_matches=list(self.terminal_matches),
                    **(dict(terminal_watch=self.terminal_watch_stats.snapshot())
                       if self.terminal_watch_stats.sampled else {}),
                    trials=self.short.guard_journal.recent_trials_snapshot(self.short.history),
                    interception=list(self.short.motion_stats))
        if self.trace_recorder is not None:
            result['frame_trace'] = self.trace_recorder.stats()
        elif self.trace_unavailable_reason is not None:
            result['frame_trace'] = unavailable_trace_stats(self.trace_unavailable_reason)
        return result
