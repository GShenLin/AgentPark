"""Temporal learning has to explain ordered change in the same place, before a measured event."""
from dataclasses import replace

import numpy as np
import pytest

from src.computer_use.fast_actor.learning.field_trials import Candidate
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.replay import InsufficientEvidence, fingerprint, induce, replay
from src.computer_use.realtime.anticipation import Predictor, Rule
from src.computer_use.realtime.temporal_pattern import Template
from src.computer_use.realtime.trajectory import Motion
from src.computer_use.realtime.visual_pattern import ObjectReader, Pattern, Rectangle
from tests.test_computer_use_temporal_objects import BAR, SIZE, SPEC, scene


def sequence(method, *, offset=0, phase=(0, 1, 2), times=(0, 50, 100)):
    frames = []
    for n, ms in zip(phase, times, strict=True):
        bgr = np.zeros((144, 224, 3), np.uint8)
        x = offset+47+12*n
        bgr[48:74, x:x+11] = (0, 128, 255) if method == 'color_cluster' else (218,)*3
        frames.append((bgr, ms, Motion()))
    return frames


def rule_for(method, search=None):
    design = SPEC.model_copy(update=dict(method=method, hue=30 if method == 'color_cluster' else None,
                                          search=search))
    frames = sequence(method)
    pattern = Pattern.ground(design, frames[-1][0])
    temporal = Template.learn(design, frames)
    assert temporal is not None
    return Rule(1, replace(pattern, transition=temporal), 'transition', .7, 900, 120, 800)


@pytest.mark.parametrize('method', ['color_cluster', 'pose'])
def test_localized_three_frame_sequence_can_translate_but_not_stand_still_or_reverse(method):
    rule = rule_for(method)
    for phase, expected in [((0, 1, 2), True), ((2, 2, 2), False), ((2, 1, 0), False), ((1, 0, 2), False)]:
        p = Predictor(rule)
        seen = []
        for i, (frame, ms, motion) in enumerate(sequence(method, phase=phase, offset=100)):
            signal, hit = p.observe(i, ms, frame, motion, None)
            if hit:
                seen.append(i)
        assert seen == ([2] if expected else [])
        if expected:
            assert signal.age_ms == 100
            assert hit.center[0] == pytest.approx(.74, abs=.01)
    region = Rectangle(left=0, right=450, top=0, bottom=1000)
    bounded = ObjectReader(rule_for(method, region).pattern)
    assert all(not bounded.observe(f, t, m, None).score for f, t, m in sequence(method, offset=110))


def test_a_camera_pan_is_not_object_motion():
    frames = sequence('pose')
    compensated = [(f, t, Motion((12/224, 0., 1.))) for f, t, _ in frames]
    rule = rule_for('pose')
    assert Template.learn(rule.pattern.design, compensated) is None
    reader = ObjectReader(rule.pattern)
    for f, t, motion in compensated:
        assert reader.observe(f, t, motion, None).score == 0


@pytest.mark.parametrize('times', [(0, 50, 300), (0, 0, 50), (50, 30, 100)])
def test_discontinuity_or_reset_invalidates_the_earlier_observations(times):
    rule = rule_for('pose')
    frames = sequence('pose', times=times)
    assert Template.learn(rule.pattern.design, frames) is None
    reader = ObjectReader(rule.pattern)
    for f, t, motion in frames:
        assert reader.observe(f, t, motion, None).score == 0
    for f, t, motion in sequence('pose'):
        if t == 100:
            reader.reset()
        assert reader.observe(f, t, motion, None).score == 0
    with pytest.raises(ValueError, match='transition'):
        replace(rule, condition='present')


def flash(*, x=52, rules=(), distractor=False, gap=False):
    episode = Episode(SIZE, BAR, rules, frozenset(), ['w'])
    for i in range(106):
        bgr = scene(0 if i < 60 else 70)
        if i == 52 or (distractor and i == 20):
            bgr[46:76, x:x+26] = (0, 128, 255)
        if i == 52 and gap:
            episode.discontinuity()
        episode.sample(i, i*65, bgr, 1)
    return episode.clip()


def test_brief_onset_has_causal_context_and_stays_shadow_only_until_later_evidence():
    clip = flash()
    rule, score = induce(SPEC, clip, 8)
    assert rule.condition == 'transition' and score.matched == (52,)
    candidate = Candidate(rule, score, fingerprint(clip))
    assert not candidate.eligible
    validation = flash(x=144, rules=(rule,))
    measured, hits = replay(rule, validation)
    assert measured.supported and measured.leads_ms == (520,)
    assert [hit.frame for hit in hits] == [hit.frame for hit in validation.predictions] == [52]
    assert candidate.check(validation, fingerprint(validation))['eligible']
    negative = flash(x=130, rules=(rule,), distractor=True)
    assert candidate.check(negative, fingerprint(negative))['suspended'] == 'unmatched_or_late'
    for invalid in (flash(gap=True), flash(distractor=True)):
        with pytest.raises(InsufficientEvidence, match='no_early_specific_trigger'):
            induce(SPEC, invalid, 9)
