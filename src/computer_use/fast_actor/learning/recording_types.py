from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass

import cv2
import numpy as np

from ...realtime.bar_state import BarReading
from ...realtime.anticipation import Prediction
from ...realtime.move_clock import Forecast
from ...realtime.player_evidence import trim_actions
from ...realtime.resource_signal import Loss
from ...realtime.trajectory import Motion
from ...realtime.subject_tracks import Subject
from ...realtime.phase_match import Study
from ...realtime.visual_pattern import ObjectSignal
from .attribution import shared_window


@dataclass(frozen=True)
class Sample:
    frame: int
    ms: int
    policy: int
    jpeg: bytes
    level: float | None
    loss: Loss | None
    motion: Motion
    segment: int
    obscured: bool = False
    detectors: tuple[int, ...] = ()
    subjects: tuple[Subject, ...] = ()
    resources: tuple[BarReading, ...] = ()

    def decode(self):
        image = cv2.imdecode(np.frombuffer(self.jpeg, np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            raise ValueError('Cannot decode recorded evidence.')
        return image


@dataclass(frozen=True)
class Edge:
    ms: int
    policy: int
    key: str
    down: bool
    dx: int
    dy: int
    prediction_frame: int | None = None
    transferred: bool = False
    origin: str | None = None


def assisted(clip, start, end):
    return shared_window(clip.player_actions, start, end)


@dataclass(frozen=True)
class Clip:
    samples: tuple[Sample, ...]
    inputs: tuple[Edge, ...]
    predictions: tuple[Prediction, ...]
    trials: tuple[dict, ...]
    player_actions: dict | None = None
    forecasts: tuple[Forecast, ...] = ()
    studies: tuple[Study, ...] = ()
    cue_diagnostics: tuple[dict, ...] = ()
    cue_events: tuple[dict, ...] = ()
    bursts: tuple[dict, ...] = ()

    inputs_truncated: bool = False
    opportunities: tuple[dict, ...] = ()
    movement_keys: frozenset[str] = frozenset()

    def after(self, frame: int) -> Clip:
        samples = tuple(s for s in self.samples if s.frame > frame)
        if not samples:
            return Clip((), (), (), ())
        first = samples[0]
        player = trim_actions(self.player_actions, first.ms)
        if player is None and self.player_actions and self.player_actions['through_ms'] < samples[-1].ms:
            player = dict(source='player', from_ms=first.ms, through_ms=self.player_actions['through_ms'],
                          frame_ms=samples[-1].ms, incomplete=self.player_actions['incomplete'], omitted=0, actions=[])
        result = Clip(samples, tuple(e for e in self.inputs if e.ms >= first.ms),
                      tuple(p for p in self.predictions if p.frame >= first.frame),
                      tuple(e for e in self.trials if e['frame'] >= first.frame),
                      player,
                      tuple(f for f in self.forecasts if f.frame >= first.frame),
                      tuple(s for s in self.studies if s.frame >= first.frame),
                      self.cue_diagnostics,
                      tuple(e for e in self.cue_events if e.get('frame', 0) >= first.frame),
                      tuple(b for b in self.bursts if b.get('loss_frame', 0) >= first.frame),
                      self.inputs_truncated or any(e.ms < first.ms for e in self.inputs),
                      tuple(o for o in self.opportunities if o['frame'] >= first.frame), self.movement_keys)
        pin = getattr(self, '_shadow_pin', None)
        if pin is not None:
            object.__setattr__(result, '_shadow_pin', pin)
        return result

    @property
    def losses(self) -> list[Loss]:
        return [s.loss for s in self.samples if s.loss and s.loss.frame >= self.samples[0].frame]

    @property
    def discrete_losses(self) -> list[Loss]:
        """Cumulative thresholds have no observed instant of impact."""
        return [event for event in self.losses if event.decline_from is None]


@dataclass(frozen=True)
class SceneState:
    sample: Sample
    objects: dict[int, ObjectSignal]
    predictions: tuple[Prediction, ...]

    forecast: Forecast | None = None
    phases: tuple[dict, ...] = ()
    unavailable: frozenset[str] = frozenset()

    def describe(self):
        s = self.sample
        result = dict(frame=s.frame, ms=s.ms, resource=s.level,
                      camera_delta_xy_scale=s.motion.camera,
                      residual_motion=[g.summary() for g in s.motion.groups[:4]])
        if self.unavailable:
            result['unavailable_from_verified_state'] = sorted(self.unavailable)
        if self.phases:
            result['attack_hypotheses'] = self.phases
        if s.subjects:
            result['subject_tracks'] = [t.summary() for t in s.subjects[:3]]
        if self.forecast:
            result['forecast'] = asdict(self.forecast)
        if self.objects:
            result['tracked'] = {k: asdict(v) for k, v in self.objects.items() if v.score > 0}
        if self.predictions:
            result['predictions'] = [p.rule for p in self.predictions]
        return result


@dataclass
class _PendingObservation:
    frame: int
    ms: int
    has_discrete_loss: bool
    has_event: bool
    cue_events: tuple[dict, ...] | None
    cue_diagnostics: tuple[dict, ...] | None
    boundary_clip: Clip | None = None
    has_edges: bool | None = None
    edge_tail_id: int | None = None


class IncidentWindows:
    """Disjoint footage centered on a measurement or visual prediction. No execution timeouts."""
    PRE_MS = 8000  # Include the longest induction lead plus negative observations.
    POST_MS = 4100  # Beyond the maximum lead and its confirmation margin.
    MAX_SPAN_MS = 12000
    LOSS_POST_MS = 1600  # Cut discrete-loss incidents promptly so mid-fight adaptation lands before defeat.
    LOSS_MAX_SPAN_MS = 6500

    def __init__(self):
        self.first_ms = self.last_ms = None
        self.has_loss = False
        self.through = -1
        self.ready: deque[Clip] = deque(maxlen=2)
        self.skipped = 0
        self.last_response = -1
        self._pending: deque[_PendingObservation] = deque()
        self._retained_samples: deque[Sample] = deque()
        self._window_pin_token: int | None = None
        self._window_pin_shadow = None

    @property
    def earliest_retained_frame(self) -> int | None:
        if self._retained_samples:
            return self._retained_samples[0].frame
        if self._pending:
            return self._pending[0].frame
        return None

    def _release_window_pin(self) -> None:
        if self._window_pin_token is not None and self._window_pin_shadow is not None:
            self._window_pin_shadow.release_window_pin(self._window_pin_token)
        self._window_pin_token = None
        self._window_pin_shadow = None

    def _ensure_window_pin(self, shadow, first_frame: int, last_frame: int) -> None:
        if shadow is None or not shadow.has_history:
            return
        if self._window_pin_token is None:
            self._window_pin_token = shadow.pin_window(first_frame, last_frame)
            self._window_pin_shadow = shadow
        else:
            shadow.expand_window_pin(self._window_pin_token, last_frame)

    def _prune_retained_samples(self) -> None:
        if not self._pending:
            self._retained_samples.clear()
            return
        anchor_ms = self.first_ms if self.first_ms is not None else self._pending[0].ms
        keep_ms = anchor_ms - self.PRE_MS
        while self._retained_samples and (
            self._retained_samples[0].frame <= self.through or self._retained_samples[0].ms < keep_ms
        ):
            self._retained_samples.popleft()

    def _apply_complete(self, episode, obs: _PendingObservation,
                        *, shadow_hits: tuple[Prediction, ...] | None = None) -> None:
        shadow = getattr(episode, 'shadow', None)
        if shadow_hits is None:
            shadow_hits = (
                shadow.predictions_for_frame(obs.frame, window_token=self._window_pin_token)
                if shadow is not None and shadow.has_history else ()
            )
        if obs.has_discrete_loss:
            self.has_loss = True
        if obs.has_event or shadow_hits:
            self.last_ms = obs.ms
            if self.first_ms is None:
                self.first_ms = obs.ms
        if self.first_ms is None:
            return
        post_ms = self.LOSS_POST_MS if self.has_loss else self.POST_MS
        max_span_ms = self.LOSS_MAX_SPAN_MS if self.has_loss else self.MAX_SPAN_MS
        if obs.ms-self.last_ms < post_ms and obs.ms-self.first_ms < max_span_ms:
            return
        samples_override = (
            tuple(s for s in self._retained_samples if s.frame <= obs.frame)
            if self._retained_samples else None
        )
        clip = episode.clip(
            through_frame=obs.frame,
            cue_events=obs.cue_events,
            cue_diagnostics=obs.cue_diagnostics,
            wait_shadow=False,
            samples_override=samples_override,
            has_edges=obs.has_edges,
            edge_tail_id=obs.edge_tail_id,
            window_token=self._window_pin_token,
        )
        prior = next((s.frame for s in reversed(clip.samples) if s.ms < self.first_ms-self.PRE_MS), -1)
        clip = clip.after(max(self.through, prior))
        if clip.losses or clip.predictions or clip.forecasts or clip.trials:
            if clip.discrete_losses and self.ready and any(not c.discrete_losses for c in self.ready):
                # Prioritize real discrete-loss combat clips over zero-loss non-combat clips.
                kept = [c for c in self.ready if c.discrete_losses]
                self.skipped += len(self.ready) - len(kept)
                self.ready.clear()
                self.ready.extend(kept)
            if len(self.ready) == self.ready.maxlen:
                self.skipped += 1
            self.ready.append(clip)
        else:
            self.skipped += 1
        self.through = obs.frame
        self.first_ms = self.last_ms = None
        self.has_loss = False

    def advance(self, episode) -> None:
        """Process queued frame observations in original order as soon as their shadow evidence is complete."""
        if not self._pending:
            return
        shadow = getattr(episode, 'shadow', None)
        use_shadow = bool(shadow is not None and shadow.has_history)
        earliest_incomplete = abandoned_from = None
        hits_by_frame: dict[int, tuple[Prediction, ...]] | None = None
        if use_shadow:
            earliest_incomplete, abandoned_from, hits_by_frame = shadow.advance_snapshot(self._window_pin_token)
        while self._pending:
            head = self._pending[0]
            if use_shadow:
                if abandoned_from is not None and head.frame >= abandoned_from:
                    break
                if earliest_incomplete is not None and head.frame >= earliest_incomplete:
                    break
            self._pending.popleft()
            self._apply_complete(
                episode, head,
                shadow_hits=(hits_by_frame.get(head.frame, ()) if hits_by_frame is not None else ()),
            )
        self._prune_retained_samples()
        if not self._pending:
            self._release_window_pin()
        elif self._window_pin_token is not None and self._window_pin_shadow is not None:
            pin_floor = self._retained_samples[0].frame if self._retained_samples else self._pending[0].frame
            self._window_pin_shadow.advance_window_pin(self._window_pin_token, pin_floor)

    _RESPONSE_REASONS = frozenset({'intercept', 'key_prompt', 'learned_state', 'timed_guard', 'visual_trial'})

    def observe(self, episode, state: SceneState, *, cue_events: tuple[dict, ...] | None = None,
                cue_diagnostics: tuple[dict, ...] | None = None, wait_shadow: bool = True):
        sample = state.sample
        response_frame = episode.latest_response_frame(
            sample.frame, through_ms=sample.ms, after_frame=self.last_response, reasons=self._RESPONSE_REASONS,
        )
        response = response_frame is not None
        if response:
            self.last_response = response_frame
        has_discrete_loss = bool(sample.loss and sample.loss.decline_from is None)
        meaningful_forecast = bool(state.forecast and (state.forecast.validated or sample.level is not None))
        has_event = bool(sample.loss or state.predictions or meaningful_forecast or response)
        shadow = getattr(episode, 'shadow', None)
        if wait_shadow and shadow is not None and shadow.has_history:
            shadow.wait_through(sample.frame)
        self.advance(episode)
        complete_now = (
            shadow is None or not shadow.has_history or shadow.is_complete_through(sample.frame)
        )
        if not self._pending and complete_now:
            self._apply_complete(
                episode,
                _PendingObservation(
                    sample.frame, sample.ms, has_discrete_loss, has_event,
                    cue_events, cue_diagnostics,
                ),
            )
            return
        if not self._retained_samples:
            anchor_ms = self.first_ms if self.first_ms is not None else sample.ms
            keep_ms = anchor_ms - self.PRE_MS
            for s in episode.frames:
                if s.frame > self.through and s.ms >= keep_ms and s.frame <= sample.frame:
                    self._retained_samples.append(s)
            if not self._retained_samples or self._retained_samples[-1].frame < sample.frame:
                self._retained_samples.append(sample)
        elif self._retained_samples[-1].frame < sample.frame:
            self._retained_samples.append(sample)
        pin_first = self._retained_samples[0].frame
        self._ensure_window_pin(shadow, pin_first, sample.frame)
        has_edges = bool(episode.edges)
        edge_tail_id = id(episode.edges[-1]) if has_edges else None
        self._pending.append(
            _PendingObservation(
                sample.frame, sample.ms, has_discrete_loss, has_event,
                cue_events, cue_diagnostics, None, has_edges, edge_tail_id,
            )
        )
        self.advance(episode)
