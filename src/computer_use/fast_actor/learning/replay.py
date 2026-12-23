"""Induce a simple temporal rule from a nominated example. Future frames are labels, never features."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from hashlib import blake2b

from src.runtime_cancellation import raise_if_cancel_requested
from ...realtime.anticipation import Condition, Prediction, Rule, Trigger, strength
from ...realtime.temporal_pattern import SequenceBank, Template
from ...realtime.visual_pattern import Design, FrameView, ObjectReader, ObjectSignal, Pattern
from .recording import Clip, Sample


class InsufficientEvidence(ValueError):
    """A declarative proposal failed grounding or replay, not an infrastructure failure."""


@dataclass(frozen=True)
class Score:
    leads_ms: tuple[int, ...]
    matched: tuple[int, ...]
    unmatched: tuple[int, ...]
    unknown: tuple[int, ...]
    late: tuple[int, ...]
    eligible_losses: int
    observed_negative_ms: int

    @property
    def supported(self) -> bool:
        return bool(self.matched and not (self.unmatched or self.late or self.unknown)
                    and self.observed_negative_ms >= 3000)

    def report(self):
        return dict(asdict(self), supported=self.supported)


def fingerprint(clip: Clip) -> str:
    digest = blake2b(digest_size=16)
    for frame in clip.samples:
        digest.update(frame.jpeg)
    return digest.hexdigest()


def evaluate(rule: Rule, clip: Clip, predictions: tuple[Prediction, ...]) -> Score:
    """One warning may explain at most one subsequent measured loss, never the reverse."""
    losses = clip.discrete_losses
    gradual = [event for event in clip.losses if event.decline_from is not None]
    by_frame = {s.frame: s for s in clip.samples}
    def gradual_ahead(sample):
        return any(sample.ms <= event.at_ms <= sample.ms+rule.horizon_ms
                   and sample.segment == by_frame[event.frame].segment for event in gradual)

    used, matched, unmatched, unknown, leads, late = set(), [], [], [], [], []
    eligible = set()
    negative_ms = 0
    previous = None
    for sample in clip.samples:
        if sample.level is not None:
            targets = [event for event in losses if rule.min_lead_ms <= event.at_ms-sample.ms <= rule.horizon_ms
                       and sample.segment == by_frame[event.frame].segment]
            eligible.update(event.frame for event in targets)
            if (not targets and previous and previous.level is not None
                    and previous.segment == sample.segment and not gradual_ahead(sample)):
                negative_ms += sample.ms-previous.ms
        previous = sample
    for hit in predictions:
        if hit.rule != rule.number:
            continue
        anchor = by_frame[hit.frame]
        later = [event for event in losses if hit.at_ms <= event.at_ms <= hit.at_ms+rule.horizon_ms
                 and anchor.segment == by_frame[event.frame].segment]
        if later and later[0].at_ms-hit.at_ms < rule.min_lead_ms:
            late.append(hit.frame)
        elif later and later[0].frame not in used and anchor.level is not None:
            matched.append(hit.frame)
            used.add(later[0].frame)
            leads.append(later[0].at_ms-hit.at_ms)
        elif (anchor.level is None or gradual_ahead(anchor)
              or not any(s.ms >= hit.at_ms+rule.horizon_ms and s.segment == anchor.segment
                         and s.level is not None for s in clip.samples)):
            unknown.append(hit.frame)
        else:
            unmatched.append(hit.frame)
    return Score(tuple(leads), tuple(matched), tuple(unmatched), tuple(unknown), tuple(late),
                 len(eligible), negative_ms)


def responses(rule: Rule, series: list[tuple[Sample, ObjectSignal]]) -> tuple[Prediction, ...]:
    trigger, hits, previous = Trigger(rule), [], None
    for s, signal in series:
        if s.segment != previous:
            trigger.reset()
            previous = s.segment
        hit = trigger.observe(s.frame, s.ms, signal)
        if hit:
            hits.append(hit)
    return tuple(hits)


def _series(patterns: tuple[Pattern, ...], clip: Clip, cancel):
    readers = [ObjectReader(p) for p in patterns]
    sequences = SequenceBank() if any(p.transition is not None for p in patterns) else None
    needs_pixels = any(p.design.method in ('color_cluster', 'pose') for p in patterns)
    share_gray = sum(1 for p in patterns if p.transition is None and p.design.method == 'pose') > 1
    share_hsv = sum(1 for p in patterns if p.transition is None and p.design.method == 'color_cluster') > 1
    series = [[] for p in patterns]
    prior = None
    for s in clip.samples:
        raise_if_cancel_requested(cancel)
        if prior != s.segment:
            if sequences is not None:
                sequences.reset()
            for reader in readers:
                reader.reset()
            prior = s.segment
        pixels = s.decode() if needs_pixels else None
        view = (FrameView(pixels, s.ms, s.motion, sequences=sequences, share_gray=share_gray, share_hsv=share_hsv)
                if pixels is not None else None)
        for reader, signals in zip(readers, series, strict=True):
            signals.append((s, reader.observe(pixels, s.ms, s.motion, s.loss, view=view)))
    return series


def replay(rule: Rule, clip: Clip, cancel=None) -> tuple[Score, tuple[Prediction, ...]]:
    series, = _series((rule.pattern,), clip, cancel)
    hits = responses(rule, series)
    return evaluate(rule, clip, hits), hits


def _candidates(pattern: Pattern, series: list, positive: set[int], number: int, horizon_ms: int):
    if pattern.transition:
        variants: tuple[Condition, ...] = ('transition',)
    elif pattern.design.method == 'resource_loss':
        variants = ('drop',)
    elif pattern.design.method == 'color_cluster':
        variants = ('present', 'moving', 'growth')
    else:
        variants = ('present',)
    for mode in variants:
        # Appearance alone requires a plateau. Transitions contain both preceding samples.
        values = [strength(v, mode) if s.frame in positive else 0. for s, v in series]
        peak = max(values) if mode in ('drop', 'transition') else max(min(a, b) for a, b in zip(values, values[1:]))
        if peak <= 0:
            continue
        for fraction in (.35, .5, .7, .85):
            threshold = peak*fraction
            if (pattern.design.method == 'pose' or pattern.transition) and threshold < .55:
                continue
            yield Rule(number, pattern, mode, threshold, max(900, horizon_ms), 120, horizon_ms)


def induce(design: Design, clip: Clip, number: int, cancel=None) -> tuple[Rule, Score]:
    by_frame = {s.frame: s for s in clip.samples}
    if design.example not in by_frame or design.contact not in by_frame:
        raise InsufficientEvidence('missing_evidence_frame')
    example, impact = by_frame[design.example], by_frame[design.contact]
    if example.segment != impact.segment:
        raise InsufficientEvidence('discontinuous_clip')
    losses = {loss.frame: loss for loss in clip.discrete_losses}
    if design.contact not in losses:
        raise InsufficientEvidence('impact_not_measured')
    if design.method == 'resource_loss' and design.example not in losses:
        raise InsufficientEvidence('precursor_not_measured')
    lead = impact.ms-example.ms
    if not 120 <= lead <= 3500:
        raise InsufficientEvidence('no_actionable_lead')
    try:
        pattern = Pattern.ground(design, example.decode())
    except ValueError as exc:
        raise InsufficientEvidence(str(exc)) from exc
    patterns = (pattern,)
    if design.method in ('pose', 'color_cluster'):
        history = [s for s in clip.samples if s.segment == example.segment and s.frame <= example.frame][-3:]
        transition = Template.learn(design, ((s.decode(), s.ms, s.motion) for s in history))
        if transition:
            patterns += (replace(pattern, transition=transition),)
    horizon = max(650, lead+350)
    positive = {s.frame for s in clip.samples if example.ms-300 <= s.ms <= min(example.ms+400, impact.ms-120)
                and s.segment == example.segment}
    best = None
    for pattern, series in zip(patterns, _series(patterns, clip, cancel), strict=True):
        for rule in _candidates(pattern, series, positive, number, horizon):
            hits = responses(rule, series)
            score = evaluate(rule, clip, hits)
            if not score.supported:
                continue
            if not any(frame in positive and by_frame[frame].ms+delay == impact.ms
                       for frame, delay in zip(score.matched, score.leads_ms, strict=True)):
                continue
            # Prefer repeatable evidence and a simpler signal. No retuning against subsequent attempts.
            rank = (len(score.matched), rule.condition in ('present', 'drop'), min(score.leads_ms))
            if best is None or rank > best[0]:
                best = (rank, rule, score)
    if not best:
        raise InsufficientEvidence('no_early_specific_trigger')
    return best[1], best[2]
