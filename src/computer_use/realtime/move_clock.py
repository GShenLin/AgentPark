"""Causal multi-frame matching and time-to-contact estimates. No device or model calls."""
from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass, replace
from math import isfinite
from statistics import median
from typing import Literal

import numpy as np
from pydantic import ConfigDict, Field, model_validator

from .action_space import LiveDispatchControl
from .guard_timing import choose_guard_lead
from .impact import TimingExperiment
from .move_playbook import MoveCounter
from .policy import Contract
from .phase_match import NamedView, Phases, superseded_parent_keys
from .prefix_bank import PrefixBank
from .prefix_match import GRID, TEMPOS, feature, local_motion_evidence, local_motion_residual, sequence, sequence_samples
from .visual_pattern import Rectangle


class Strike(Contract):
    move: int | None = Field(description='Known move ID only for same opponent and same attack phase, else null.')
    name: str = Field(min_length=1, max_length=64)
    windup: int = Field(description='Displayed frame of visible preparation, before contact.')
    box: Rectangle
    contact: int = Field(description='Displayed frame nearest contact or closest approach, not a timestamp.')
    outcome: Literal['hit', 'guard', 'perfect', 'evade', 'miss', 'unknown']
    evidence: str = Field(min_length=1, max_length=160)
    clear: bool


class GuardFallback(Contract):
    control: LiveDispatchControl
    companion: LiveDispatchControl | None = Field(default=None, description=(
        'Optional simultaneous movement or modifier for the fallback defense. Held for the same duration.'))
    hold_ms: int = Field(ge=30, le=3000)

    @model_validator(mode='after')
    def ordered(self, info):
        if self.companion:
            from .directions import validation_directions
            if self.companion == self.control or any({a, b} == self.controls for a, b in validation_directions(info).opposing):
                raise ValueError('Choose distinct compatible controls for a chord.')
        return self

    @property
    def controls(self):
        return {self.control, self.companion} if self.companion else {self.control}

    def response(self, directions):
        from .action_space import ActionChunk
        return ActionChunk.model_validate(dict(preempt_movement=True, steps=[
            dict(control=c, duration_ms=self.hold_ms) for c in (self.companion, self.control) if c
        ]), context={'directions': directions})


class GuardPlan(Contract):
    control: LiveDispatchControl
    companion: LiveDispatchControl | None = Field(default=None, description=(
        'Optional simultaneous movement or modifier learned for this response. Held for the same duration.'))
    hold_ms: int = Field(ge=30, le=3000)
    earliest_ms: int = Field(ge=0, le=1500, description='Largest acceptable lead before predicted contact.')
    latest_ms: int = Field(ge=0, le=1500, description='Smallest acceptable lead before predicted contact.')
    learned_state: int | None = Field(default=None, ge=1, description=(
        'Also use this guard once on entry into this verified prefer mechanic ID with matching control.'))
    interrupt: bool = Field(default=False, description='Allow interrupting other local responses on a validated match.')
    fallback: GuardFallback | None = Field(default=None, description=(
        'Optional alternative defense (e.g. directional evade) used only when the primary guard control is '
        'temporarily unavailable due to a depleted resource or verified avoid state.'))

    @model_validator(mode='after')
    def ordered(self, info):
        if self.companion:
            from .directions import validation_directions
            if self.companion == self.control or any({a, b} == self.primary_controls for a, b in validation_directions(info).opposing):
                raise ValueError('Choose distinct compatible controls for a chord.')
        if self.latest_ms > self.earliest_ms:
            raise ValueError('earliest_ms must be at least latest_ms.')
        return self

    @property
    def primary_controls(self):
        return {self.control, self.companion} if self.companion else {self.control}

    @property
    def controls(self):
        return self.primary_controls | self.fallback.controls if self.fallback else self.primary_controls

    def response(self, directions):
        from .action_space import ActionChunk
        return ActionChunk.model_validate(dict(preempt_movement=True, steps=[
            dict(control=c, duration_ms=self.hold_ms) for c in (self.companion, self.control) if c
        ]), context={'directions': directions})


class Prefix(Contract):
    source: str
    width: int = Field(ge=4, le=GRID[0])
    height: int = Field(ge=4, le=GRID[1])
    lead_ms: int = Field(ge=80, le=2000)
    threshold: float = Field(gt=0, le=1)
    verified: bool = False
    features: str = Field(pattern='^[0-9a-f]+$', max_length=GRID[0]*GRID[1]*8)

    @model_validator(mode='after')
    def shape(self):
        if len(self.features) != self.width*self.height*8:
            raise ValueError('Wrong feature dimensions.')
        return self

    def array(self):
        return np.frombuffer(bytes.fromhex(self.features), np.uint8).reshape(self.height, self.width, 4)


@dataclass(frozen=True)
class Forecast:
    move: int | None
    frame: int
    ms: int
    contact_ms: int
    score: float
    tempo: float
    validated: bool
    source: str = ""
    correction_ms: int = 0
    subject: int | None = None
    mirrored: bool = False
    scales: tuple[int, int] | None = None
    peak_frame: int | None = None
    region: tuple[int, int, int, int] | None = None
    impact_key: str | None = None
    aligned_subject: int | None = None
    motion_support: float | None = None

    def __post_init__(self):
        if (self.move is None) == (self.impact_key is None):
            raise ValueError('A forecast needs exactly one named move or provisional impact identity.')
        if self.impact_key and (self.validated or self.subject is None or len(self.impact_key) != 32):
            raise ValueError('A damage hypothesis requires a tracked subject and cannot be validated.')

    @property
    def identity(self):
        return self.move if self.move is not None else self.impact_key


def has_local_prefix_support(
    support: float, threshold: float, aligned: int | None, local_residual: float | None = None,
    validated: bool = True, local_support: float | None = None,
) -> bool:
    """Require phase-ordered submotion plus independent or non-global local motion."""
    if not (isfinite(support) and isfinite(threshold)) or support < .08:
        return False
    if support >= max(.15, threshold):
        if validated or (local_support is not None and isfinite(local_support) and local_support >= .15):
            return True
    return aligned is not None and local_residual is not None and isfinite(local_residual) and local_residual >= .65


class MoveClock:
    """Matched prefixes use only samples at or before the decision timestamp."""

    def __init__(self, moves):
        self.moves = {m.number: m for m in moves}
        self.templates = [(m.number, m.validated and p.verified, p, m.correction_ms)
                          for m in moves for p in m.prefixes]
        self.bank = PrefixBank([p for _, _, p, _ in self.templates])
        self.history = deque(maxlen=48)
        self.cooldown = {}
        self.peaks = {}
        self.appearance = Counter()
        self.next_probe = 0
        self.experimenting = False
        self.segment = None
        self.phases = Phases()
        self.named = [(m, v) for m in moves for v in m.views]
        self.named_poses = {v.poses for _, v in self.named}
        self.study_count = -1
        self._installed_studies = None
        self.proposals = {}
        self.refuted_impacts = frozenset()
        self._installed_refuted = None
        self.weak_until = 0

    def reset_pending(self) -> None:
        """Discard ephemeral in-flight match state without erasing learned moves or proposals."""
        self.peaks.clear()
        self.phases.stage.clear()
        self.phases.proposals.clear()
        self.weak_until = 0

    def _sync_studies(self, studies) -> None:
        refuted = self.refuted_impacts if isinstance(self.refuted_impacts, frozenset) else frozenset(self.refuted_impacts)
        snapshot = studies if isinstance(studies, tuple) else tuple(studies)
        if self._installed_studies == snapshot and self._installed_refuted == refuted:
            return
        self.study_count = len(snapshot)
        self._installed_studies = snapshot
        self._installed_refuted = refuted
        superseded = superseded_parent_keys(snapshot, refuted=refuted)
        self.proposals = {s.timing.evidence.key: s.timing for s in snapshot
                          if s.timing and s.timing.anchor_frame is not None
                          and s.timing.evidence.key not in refuted
                          and s.timing.evidence.key not in superseded}
        self.peaks = {k: v for k, v in self.peaks.items()
                      if v.impact_key is None or v.impact_key in self.proposals}
        self.phases.prune_proposals(self.proposals)
        self.weak = [(v, s.timing) for s in snapshot for v in s.candidates
                     if s.timing is None or (s.timing.evidence.key in self.proposals
                                            and v.anchor == s.timing.anchor_frame and v.poses not in self.named_poses)]
        self.phases.install([v for _, v in self.named]+[v for v, _ in self.weak])

    def _subject_scores(self, frame, ms, segment, subjects, studies, image_shape=None):
        self._sync_studies(studies)
        matches = self.phases.observe(ms, segment, subjects, frame_shape=image_shape)
        scores = {}
        for match in matches:
            if match.item >= len(self.named):
                view, timing = self.weak[match.item-len(self.named)]
                if timing is None:
                    if ms >= self.weak_until and match.subject not in self.phases.stage:
                        self.phases.mark(match.subject, ms, match.contact, None)
                        self.weak_until = match.contact
                    continue
                key = timing.evidence.key
                if self.cooldown.get(key, -1) >= ms or ms < self.next_probe:
                    continue
                scores[key] = Forecast(None, frame, ms, match.contact, match.score, match.tempo, False,
                                       source='impact', subject=match.subject, mirrored=match.mirror,
                                       scales=match.scale_pair, peak_frame=frame, impact_key=key)
                continue
            move, v = self.named[match.item]
            valid = v.verified and move.validated
            if self.cooldown.get(move.number, -1) >= ms or (not valid and ms < self.next_probe):
                continue
            item = Forecast(move.number, frame, ms, match.contact+move.correction_ms,
                            match.score, match.tempo, valid, v.source, move.correction_ms,
                            match.subject, match.mirror, match.scale_pair, peak_frame=frame)
            old = scores.get(move.number)
            if not old or (valid, item.score) > (old.validated, old.score):
                scores[move.number] = item
        return scores

    def observe(self, frame, ms, segment, bgr, subjects=(), studies=()):
        if not self.templates and not studies and not self.named:
            if self._installed_studies or self.peaks or self.phases.proposals:
                self._sync_studies(studies)
            return None
        if segment != self.segment or (self.history and not 0 < ms-self.history[-1][0] <= 100):
            self.history.clear()
            self.cooldown.clear()
            self.peaks.clear()
            self.next_probe = self.weak_until = 0
            self.segment = segment
        self.history.append((ms, feature(bgr)))
        scores = self._subject_scores(frame, ms, segment, subjects, studies, getattr(bgr, 'shape', None))
        if self.templates:
            eligible, skipped_cooldown, skipped_probe = [], 0, 0
            for index, (number, valid, _, _) in enumerate(self.templates):
                if self.cooldown.get(number, -1) >= ms:
                    skipped_cooldown += 1
                elif not valid and ms < self.next_probe:
                    skipped_probe += 1
                else:
                    eligible.append(index)
            probes = [(t, v) for t in TEMPOS if (v := sequence(self.history, t)) is not None] if eligible else []
            has_probe = bool(probes) if eligible else any(sequence_samples(self.history, t) is not None for t in TEMPOS)
            if has_probe:
                if skipped_cooldown:
                    self.appearance['skipped_cooldown'] += skipped_cooldown
                if skipped_probe:
                    self.appearance['skipped_probe_window'] += skipped_probe
                if not eligible:
                    self.appearance['not_evaluated'] += skipped_cooldown + skipped_probe
                    self.appearance['skipped_searches'] += 1
            candidates = None if len(eligible) == len(self.templates) else eligible
            items = self.bank.proposals([v for _, v in probes], self.appearance, candidates=candidates) if probes else ()
            for i, j, score, region, support in items:
                number, valid, prefix, correction = self.templates[j]
                tempo = probes[i][0]
                left, top, right, bottom = region
                aligned = next((t.number for t in subjects if t.age_ms >= 120*tempo
                                and left <= 1000*t.x <= right and top <= 1000*t.y <= bottom), None)
                local_residual = local_support = None
                if .08 <= support < max(.15, prefix.threshold) and aligned is not None:
                    local_residual = local_motion_residual(
                        probes[i][1], round(left * GRID[0] / 1000), round(top * GRID[1] / 1000), prefix.width, prefix.height)
                elif not valid and support >= max(.15, prefix.threshold):
                    local_residual, local_support = local_motion_evidence(
                        probes[i][1], round(left * GRID[0] / 1000), round(top * GRID[1] / 1000),
                        prefix.width, prefix.height, prefix.array())
                if not has_local_prefix_support(support, prefix.threshold, aligned, local_residual, valid, local_support):
                    self.appearance['without_local_support'] += 1
                    continue
                lead = round(prefix.lead_ms*tempo + correction)
                if lead <= 0:
                    continue
                item = Forecast(number, frame, ms, ms+lead, round(score, 4), tempo, valid, prefix.source, correction,
                                peak_frame=frame, region=region, aligned_subject=aligned,
                                motion_support=round(support, 4))
                if number not in scores or (valid, score) > (scores[number].validated, scores[number].score):
                    scores[number] = item
        # Confirm a temporal maximum on the following sample. Stamp the actual
        # decision frame and keep the original absolute time of contact.
        confirmed = [replace(old, frame=frame, ms=ms) for key, old in self.peaks.items()
                     if old.contact_ms > ms and (key not in scores or scores[key].score <= old.score)]
        self.peaks = scores
        if not confirmed:
            return None
        ranked = sorted(
            confirmed,
            key=lambda f: (
                not f.validated,
                not (f.move in self.moves and self.moves[f.move].counter is not None and self.moves[f.move].counter.authorized),
                -f.score,
            ),
        )
        if (len(ranked) > 1 and ranked[0].validated == ranked[1].validated
                and ranked[0].score-ranked[1].score < .04
                and not (ranked[0].move in self.moves and self.moves[ranked[0].move].counter
                         and self.moves[ranked[0].move].counter.authorized)):
            return None
        best = ranked[0]
        self.peaks.pop(best.identity, None)
        if best.subject is not None:
            self.phases.mark(best.subject, ms, best.contact_ms, best.move,
                             proposal=self.proposals.get(best.impact_key))
        self.cooldown[best.identity] = best.contact_ms
        if not best.validated:
            # Only thin observation-only prompts. A running experiment or authorized
            # per-move counter must never wipe concurrent combo peaks.
            self.next_probe = best.contact_ms + (0 if self.experimenting else 4100)
            if not self.experimenting:
                self.peaks = {k: v for k, v in self.peaks.items() if v.validated}
        return best


class TimingResult(Contract):
    control: LiveDispatchControl
    hold_ms: int
    requested_ms: int
    actual_ms: int
    companion: LiveDispatchControl | None = None
    result: Literal['hit', 'guard', 'perfect', 'evade']


class Exposure(Contract):
    companion: LiveDispatchControl | None = None
    source: str
    control: LiveDispatchControl
    hold_ms: int
    requested_ms: int
    actual_ms: int
    same_move: bool
    complete: bool


class Move(Contract):
    model_config = ConfigDict(frozen=False, validate_assignment=True)
    number: int = Field(ge=1)
    name: str = Field(min_length=1, max_length=64)
    prefixes: list[Prefix]
    views: list[NamedView] = Field(default_factory=list)
    residuals: list[int] = Field(default_factory=list, max_length=16)
    exposures: list[Exposure] = Field(default_factory=list, max_length=16)
    trials: list[TimingResult] = Field(default_factory=list, max_length=48)
    rejected: int = Field(default=0, ge=0)
    recent_outcomes: list[bool] = Field(default_factory=list, max_length=16)
    last_observed: int = Field(default=0, ge=0)
    timing_experiments: list[TimingExperiment] = Field(default_factory=list)
    counter: MoveCounter | None = None

    @model_validator(mode='after')
    def has_evidence(self):
        if not self.prefixes and not self.views:
            raise ValueError('A move requires visual evidence.')
        return self

    def classify(self, matched: bool):
        self.recent_outcomes = (self.recent_outcomes + [matched])[-16:]
        if not matched:
            self.rejected += 1

    @property
    def validated(self):
        if not self.residuals or not any(p.verified for p in (*self.prefixes, *self.views)):
            return False
        window = self.recent_outcomes[-5:]
        return bool(window) and 2*sum(window) > len(window)

    @property
    def correction_ms(self):
        return round(median(self.residuals)) if self.residuals else 0

    def experiment(self, plan: GuardPlan, *, available_ms: int = 2000, pending=()):
        """Explore lead intervals separately per move and control."""
        return choose_guard_lead(self, plan, available_ms=available_ms, pending=pending)
