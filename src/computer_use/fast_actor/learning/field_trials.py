"""No-counterfactual accounting for authorizations, button edges and later visible evidence."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from ...realtime.anticipation import Rule
from .recording import Clip, assisted as _assisted
from .motor_learning import MotorMemory
from .replay import InsufficientEvidence, Score, evaluate, induce

STALE_UNVALIDATED_CLIPS = 16
STALE_UNVALIDATED_MS = 90_000


def effects(clip: Clip, rule: Rule) -> list[dict]:
    actual = []
    for event in clip.trials:
        if event['rule'] != rule.number:
            continue
        frame = event['frame']
        anchor = next(s for s in clip.samples if s.frame == frame)
        presses = [e for e in clip.inputs if e.prediction_frame == frame and e.down and e.ms >= anchor.ms]
        result = dict(frame=frame, state=event['state'], dispatch_ms=[(e.key, e.ms-anchor.ms) for e in presses],
                      result='not_dispatched')
        end = anchor.ms+rule.horizon_ms
        if event.get('yielded'):
            result.update(yielded=event['yielded'])
        if event.get('yielded') or _assisted(clip, anchor.ms, end):
            result['shared_or_incomplete'] = True
        if presses:
            start = presses[0].ms
            future = [s for s in clip.samples if s.segment == anchor.segment and anchor.ms <= s.ms <= end+180]
            loss = next((s.loss for s in future if s.loss and anchor.ms <= s.loss.at_ms <= end), None)
            result.update(before=anchor.level, next_loss_ms=loss.at_ms-start if loss else None)
            if start > end:
                result['result'] = 'expired'
            elif loss:
                result['result'] = 'loss_before_press' if loss.at_ms < start else 'loss_after_press'
            elif future and future[-1].ms >= end and all(s.level is not None for s in future):
                result.update(result='no_measured_loss', after=future[-1].level)
            else:
                result['result'] = 'inconclusive'
        actual.append(result)
    return actual


@dataclass
class Candidate:
    rule: Rule
    training: Score
    origin: str
    tested: set[str] = field(default_factory=set)
    validated: int = 0
    negative_ms: int = 0
    failed: str | None = None
    results: list[dict] = field(default_factory=list)

    @property
    def eligible(self):
        return not self.failed and self.validated > 0

    def check(self, clip: Clip, digest: str):
        """Once a trial fires, the outcome is treatment evidence, not an untreated test label."""
        if digest == self.origin or digest in self.tested:
            return dict(id=self.rule.number, status='duplicate')
        self.tested.add(digest)
        outcomes = effects(clip, self.rule)
        if any(e['dispatch_ms'] or e.get('yielded') for e in outcomes):
            self.results.extend(outcomes)
            self.results = self.results[-8:]
            if any(e['result'] in ('loss_before_press', 'expired')
                   or (e['result'] == 'loss_after_press' and not e.get('shared_or_incomplete')) for e in outcomes):
                self.failed = 'review_response_timing'
            return dict(id=self.rule.number, status='trial', effects=outcomes, suspended=self.failed)
        score = evaluate(self.rule, clip, clip.predictions)
        self.negative_ms += score.observed_negative_ms
        if score.unmatched or score.late:
            self.failed = 'unmatched_or_late'
        elif score.unknown:
            self.failed = 'unverified_trigger'
        elif score.supported:
            self.validated += 1
        elif (self.validated == 0 and len(self.tested) >= STALE_UNVALIDATED_CLIPS
              and self.negative_ms >= STALE_UNVALIDATED_MS):
            self.failed = 'unvalidated_stale'
        return dict(id=self.rule.number, status='validation', score=score.report(),
                    eligible=self.eligible, suspended=self.failed)

    def description(self) -> dict:
        return dict(self.rule.describe(), holdouts=self.validated, eligible=self.eligible,
                    tested_clips=len(self.tested), negative_ms=self.negative_ms,
                    training_leads_ms=self.training.leads_ms, latest_effects=self.results[-2:])


@dataclass
class DetectorBank:
    """Owned by a single learner. A candidate can only be promoted by a later, disjoint clip."""

    candidates: list[Candidate] = field(default_factory=list)
    next_rule: int = 0
    failures: deque[dict] = field(default_factory=lambda: deque(maxlen=8))
    motor: MotorMemory = field(default_factory=MotorMemory)

    @property
    def rules(self):
        return tuple(c.rule for c in self.candidates)

    @property
    def eligible(self):
        return frozenset(c.rule.number for c in self.candidates if c.eligible)

    def describe(self):
        return [c.description() for c in self.candidates]

    def advance(self, clip: Clip, designs, digest, cancel):
        decisions = []
        retained = []
        for old in self.candidates:
            if not all(old.rule.number in s.detectors for s in clip.samples):
                retained.append(old)
                decisions.append(dict(id=old.rule.number, status='incomplete_coverage'))
                continue
            result = old.check(clip, digest)
            decisions.append(result)
            if old.failed:
                self.failures.append(dict(subject=old.rule.pattern.design.subject, method=old.rule.pattern.design.method,
                                          reason=old.failed))
            else:
                retained.append(old)
        for design in designs:
            self.next_rule += 1
            try:
                rule, training = induce(design, clip, self.next_rule, cancel)
            except InsufficientEvidence as exc:
                rejected = dict(subject=design.subject, method=design.method, reason=str(exc))
                decisions.append(dict(rejected, status='rejected'))
                self.failures.append(rejected)
            else:
                retained.append(Candidate(rule, training, digest))
                decisions.append(dict(status='shadow', rule=rule.describe(), score=training.report()))
        # Evidence can refute a detector. Adding a new identity cannot evict an older one.
        self.candidates = sorted(retained, key=lambda c: (c.eligible, c.rule.number), reverse=True)
        return decisions
