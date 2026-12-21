"""Bounded, viewport-only recorder. WGC frames and dispatched edges share the writer's QPC origin."""
from __future__ import annotations

from collections import deque
from dataclasses import asdict
from time import perf_counter

import cv2
import numpy as np

from ...contracts import ComputerUseError
from ...realtime.bar_state import BarReading
from ...realtime.cue_diagnostics import merge_dispatch_skips
from ...realtime.anticipation import Prediction, Predictor, Rule
from .move_retrieval import MoveRetrieval
from ...realtime.observed_meter import Meter
from ...realtime.player_evidence import PlayerTimeline
from ...realtime.resource_signal import Loss, Resource, ResourceHistory
from ...realtime.short_horizon import ShortHorizon
from ...realtime.trajectory import Trajectories
from ...realtime.subject_tracks import Subjects
from ...realtime.learned_state import StateMonitor
from ...realtime.key_prompt import PromptReader
from .damage_replay import DamageReplay
from .impact_evidence import capture_intervention
from .signal_discovery import discover_loss_bursts
from ..route_trail import TrailRecorder
from .recording_types import Clip, Edge, IncidentWindows, Sample, SceneState, assisted

MAX_SHADOW_PREDICTORS = 8


def _active_rules(rules: tuple[Rule, ...], eligible: frozenset[int]) -> tuple[Rule, ...]:
    """Keep all validated rules live and cap unvalidated shadow rules to preserve real-time perception FPS."""
    validated = [r for r in rules if r.number in eligible]
    shadow = sorted((r for r in rules if r.number not in eligible), key=lambda r: r.number, reverse=True)
    return tuple(validated) + tuple(shadow[:MAX_SHADOW_PREDICTORS])


class Episode:
    """Perception worker consumes the latest verified frame. No backlog or inference on the input path."""

    def __init__(self, size: tuple[int, int], resource: Resource | Meter | None, rules: tuple[Rule, ...],
                 eligible: frozenset[int], controls, moves=()):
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
        self.predictors = {rule.number: Predictor(rule) for rule in _active_rules(rules, eligible)}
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
        self.predictions: deque[Prediction] = deque(maxlen=256)
        self.losses: deque[Loss] = deque(maxlen=16)
        self.recent: deque[SceneState] = deque(maxlen=24)
        self.segment = self.total = self.stale = self.encoded_bytes = 0
        self.costs: deque[float] = deque(maxlen=2048)
        self.ages: deque[float] = deque(maxlen=2048)
        self.latest: SceneState | None = None
        self.latest_cue_diagnostics: tuple[dict, ...] = ()
        self.latest_cue_events: tuple[dict, ...] = ()
        self.recent_bursts: deque[dict] = deque(maxlen=12)
        self.trails = TrailRecorder()
        self._damage_refreshed_gen = 0

    @property
    def clock(self):
        return self.retrieval.clock

    def install(self, detectors, through: int):
        """At a decision boundary under the engine condition. No action is selected here."""
        if through <= self.learned_through:
            raise ValueError('Out-of-order incident result.')
        self.learned_through = through
        self.predictors = {r.number: self.predictors[r.number] if r.number in self.predictors else Predictor(r)
                           for r in _active_rules(detectors.rules, detectors.eligible)}
        self.short.eligible = detectors.eligible
        self.previous_phase_frames += self.clock.phases.frames
        self.phase_log.extend(self.clock.phases.seen)
        self.retrieval.refresh(detectors.motor.moves)
        self.clock.refuted_impacts = frozenset(detectors.motor.refuted_impacts)
        if self.short.trial and self.short.trial.rule not in self.short.eligible:
            self.short.trial = None
            if self.short.pending and self.short.pending.rule is not None:
                self.short.pending = None

    def record(self, ms, policy, key, down, dx, dy, reflex, origin=None, *, transferred=False):
        # Tiny append only. Native input already dispatched by DriveScheduler.
        receipt = self.short.receipts.get(policy)
        if receipt is not None:
            receipt.record(ms, key, down, dx, dy, transferred)
        event = (reflex.event if reflex and reflex.reason in (
            'timed_guard', 'visual_trial', 'confirmed_loss', 'intercept', 'after_clear') and key in reflex.chunk.controls_used()
                 else None)
        if event and down and 'sample_ms' in event:
            event.setdefault('first_press_delay_ms', ms-event['sample_ms'])
        if key:
            if down:
                self.held_origins[key] = origin
            else:
                origin = self.held_origins.pop(key, None)
        if len(self.edges) == self.edges.maxlen:
            self.inputs_truncated = True
        self.edges.append(Edge(ms, policy, key or 'move_relative', down, dx, dy,
                               event['frame'] if event else None, transferred,
                               'transferred' if transferred else origin))

    def clip(self) -> Clip:
        frames = tuple(self.frames)
        if not frames:
            return Clip((), (), (), ())
        first = frames[0].ms
        edges = tuple(self.edges)
        player = None
        if self.player_trace:
            player, through = self.player_trace.read(first, frames[-1].ms, limit=256)
            if player is None and through < frames[-1].ms:
                player = dict(source='player', from_ms=first, through_ms=through, frame_ms=frames[-1].ms,
                              incomplete=False, omitted=0, actions=[])
        return Clip(frames, tuple(e for e in edges if e.ms >= first),
                    tuple(p for p in self.predictions if p.at_ms >= first),
                    self.short.guard_journal.snapshot(self.short.history, frames[0].frame, frames[-1].frame),
                    player,
                    tuple(f for f in self.forecasts if f.ms >= first),
                    tuple(s for s in self.damage.snapshot() if s.at_ms >= first),
                    self.latest_cue_diagnostics,
                    tuple(e for e in self.latest_cue_events if e.get('frame', 0) >= frames[0].frame),
                    tuple(b for b in self.recent_bursts if b.get('loss_frame', 0) >= frames[0].frame),
                    self.inputs_truncated or any(e.ms < first for e in edges),
                    tuple(dict(o) for o in tuple(self.short.guard_journal.opportunities)
                          if frames[0].frame <= o['frame'] <= frames[-1].frame), self.short.directions.keys)

    def discontinuity(self):
        self.segment += 1
        self.motion.reset()
        self.subjects.reset()
        self.history = ResourceHistory(self.resource.min_loss) if self.resource else None
        for predictor in self.predictors.values():
            predictor.reset()

    def sample(self, seq: int, ms: int, frame, policy: int, *, jpeg: bytes | None = None,
               resources: tuple[BarReading, ...] = ()) -> SceneState:
        started = perf_counter()
        if self.frames:
            last = self.frames[-1]
            if last.frame >= seq or ms <= last.ms:
                raise ValueError('Non-monotonic gameplay evidence.')
            if ms-last.ms > 180:
                self.discontinuity()
        if frame.shape[1] > 512:
            ratio = 512/frame.shape[1]
            frame = cv2.resize(frame, (512, max(1, round(frame.shape[0]*ratio))), interpolation=cv2.INTER_AREA)
            jpeg = None
        motion = self.motion.observe(frame, ms)
        subjects = self.subjects.observe(frame, motion, ms)
        clock = self.clock
        experimenting = self.short.guard is not None or self.short.allow_experiment
        if experimenting and not clock.experimenting:
            clock.next_probe = 0
        clock.experimenting = experimenting
        forecast = clock.observe(seq, ms, self.segment, frame, subjects, self.prior_impacts+self.damage.snapshot())
        reading = self.resource.inspect(frame, self.size) if self.resource else None
        level = reading.level if reading else None
        obscured = bool(reading and reading.obscured)
        loss = self.history.observe(seq, ms, level, obscured=obscured) if self.history else None
        objects, hits = {}, []
        for number, predictor in self.predictors.items():
            obj, hit = predictor.observe(seq, ms, frame, motion, loss)
            objects[number] = obj
            if hit:
                hits.append(hit)
        if jpeg is None:
            ok, data = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 88])
            if not ok:
                raise ComputerUseError('Cannot retain learning evidence.')
            jpeg = data.tobytes()
        sample = Sample(seq, ms, policy, jpeg, level, loss, motion, self.segment, obscured, tuple(objects), subjects, resources)
        self.frames.append(sample)
        self.encoded_bytes += len(jpeg)
        while len(self.frames) > 1 and (ms-self.frames[0].ms > 30_000 or self.encoded_bytes > 32*1024*1024):
            self.encoded_bytes -= len(self.frames.popleft().jpeg)
        self.short.guard_journal.trim(self.frames[0].frame)
        self.predictions.extend(hits)
        self.visible_total += int(level is not None)
        self.obscured_total += int(obscured)
        self.total += 1
        self.costs.append((perf_counter()-started)*1000)
        return SceneState(sample, objects, tuple(hits), forecast, tuple(clock.phases.describe(ms, subjects)),
                          self.monitor.observe(frame, seq, self.segment))

    def _on_confirmed_loss(self, loss: Loss, signal, generation: int, writer, engine) -> None:
        self.losses.append(loss)
        if loss.decline_from is not None:
            return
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
            if epoch is not prior_epoch:
                self.discontinuity()
                prior_epoch = epoch
            bgr = detector.viewport(frame.pixels)
            state = self.sample(frame.seq, round((frame.captured-engine.origin)*1000), bgr, generation,
                                resources=signal.match.resources)
            watch = self.tactics.watch if (self.tactics and self.tactics.armed_epoch is epoch
                                            and self.short.allow_prompt) else None
            prompt_image = detector.prompt_viewport(frame.pixels) if watch else bgr
            prompt = self.prompts.observe(prompt_image, watch, state.sample, epoch)
            self.ages.append((perf_counter()-frame.captured)*1000)
            with engine.condition:
                if engine.cancel.is_set() or epoch.is_set() or writer.control_epoch is not epoch:
                    self.stale += 1
                    continue
                if self.tactics:
                    self.tactics.apply(self.short, epoch, generation, frame.seq, retrieval=self.retrieval,
                                       after=writer.visual.last_gauge_loss, measuring=bool(writer.reactions.meters))
                if prompt and self.tactics.watch is watch:
                    self.short.offer_prompt(prompt, state.sample, frame.captured, epoch)
                self.latest = state
                self.short.state_reading = (epoch, frame.captured, state.unavailable)
                self.short.observe_trial_bars(state.sample.ms, state.sample.resources, level=state.sample.level)
                self.recent.append(state)
                if state.forecast:
                    self.forecasts.append(state.forecast)
                    move = (self.clock.proposals.get(state.forecast.impact_key) if state.forecast.impact_key
                            else self.clock.moves.get(state.forecast.move))
                    if move:
                        self.short.offer_contact(state.forecast, move, generation, frame.captured, epoch,
                                                 age_ms=max(0, round((perf_counter()-frame.captured)*1000)))
                for hit in state.predictions:
                    self.short.offer(hit, generation, frame.captured, epoch)
                if state.sample.loss:
                    self._on_confirmed_loss(state.sample.loss, signal, generation, writer, engine)
                if state.sample.loss and self.short.on_loss:
                    loss = state.sample.loss
                    onset = loss.frame if loss.decline_from is None else loss.decline_from
                    origin = next((s for s in reversed(self.frames) if s.frame == onset), None)
                    if origin and origin.policy == generation and origin.segment == state.sample.segment:
                        self.short.confirm_loss(frame.seq, generation, frame.captured, epoch,
                                                sample_ms=state.sample.ms)
                if self.monitor.entries:
                    self.short.offer_entry(self.monitor.entries, state.sample, frame.captured, epoch)
                self.short.observe_motion(state.sample, frame.captured, epoch, metered=self.resource is not None)
                if self.short.prompt or self.short.pending or state.forecast:
                    engine.condition.notify_all()
                if writer.partner:
                    self.player_trace = writer.partner.timeline
                loss = state.sample.loss
                if signal.match.cue_diagnostics:
                    self.latest_cue_diagnostics = tuple(
                        merge_dispatch_skips(signal.match.cue_diagnostics, writer.chunks.cue_events, generation)
                    )
                if writer.chunks.cue_events:
                    self.latest_cue_events = tuple(dict(e, presses=dict(e.get('presses', {})))
                                                   for e in list(writer.chunks.cue_events)[-32:])
                intervention = (capture_intervention(self, state.sample, self.short.guard)
                                if loss and loss.decline_from is None else None)
                frames_snapshot = tuple(self.frames) if (loss and loss.decline_from is None) else ()
                diag_snapshot = self.latest_cue_diagnostics
                edges_snapshot = tuple(self.edges)
                player_trace = self.player_trace
                in_combat = bool(state.sample.level is not None or writer.reactions.gauge_fired)
                self.incidents.observe(self, state)
                if self.tactics:
                    notices = writer.visual.for_tactics(self.tactics.seen_visual, generation, frame.seq)
            if state.sample.motion and state.sample.motion.camera:
                self.trails.observe_camera(state.sample.motion.camera[0])
            self.trails.observe(bgr, state.sample.ms, edges_snapshot, player_trace, in_combat=in_combat)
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
        def distribution(data):
            return [round(float(v), 2) for v in np.percentile(data, [50, 95])] if data else []
        return dict(appearance=dict(self.clock.appearance), indexed_moves=len(self.clock.moves),
                    impact_plans=len(self.clock.proposals), indexed_prefixes=len(self.clock.templates), indexed_tracks=len(self.clock.named),
                    key_prompts=self.prompts.stats(),
                    retrieval=list(self.retrieval.events), timing_choices=self.timing_choices, guard_opportunities=list(self.short.opportunities),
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
                    predictions=[asdict(p) for p in self.predictions], trials=list(self.short.history),
                    interception=list(self.short.motion_stats))
