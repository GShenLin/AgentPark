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
        return Clip(samples, tuple(e for e in self.inputs if e.ms >= first.ms),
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

    def observe(self, episode, state: SceneState):
        sample = state.sample
        last = episode.short.history[-1] if episode.short.history else None
        response = bool(last and last['frame'] > self.last_response and last.get('presses')
                        and last.get('reason') in ('intercept', 'key_prompt', 'learned_state', 'timed_guard', 'visual_trial'))
        if response:
            self.last_response = last['frame']
        if sample.loss and sample.loss.decline_from is None:
            self.has_loss = True
        meaningful_forecast = bool(state.forecast and (state.forecast.validated or sample.level is not None))
        if sample.loss or state.predictions or meaningful_forecast or response:
            self.last_ms = sample.ms
            if self.first_ms is None:
                self.first_ms = sample.ms
        if self.first_ms is None:
            return
        post_ms = self.LOSS_POST_MS if self.has_loss else self.POST_MS
        max_span_ms = self.LOSS_MAX_SPAN_MS if self.has_loss else self.MAX_SPAN_MS
        if sample.ms-self.last_ms < post_ms and sample.ms-self.first_ms < max_span_ms:
            return
        clip = episode.clip()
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
        self.through = sample.frame
        self.first_ms = self.last_ms = None
        self.has_loss = False
