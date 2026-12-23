"""Regression tests for off-path shadow rule validation and shared temporal feature caching."""
from __future__ import annotations

from dataclasses import replace
from threading import Condition, Event
from time import monotonic, sleep

import cv2
import numpy as np
import pytest

from src.computer_use.fast_actor.learning.field_trials import Candidate, DetectorBank
from src.computer_use.fast_actor.learning.incident_review import IncidentLearner
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.replay import fingerprint, induce, replay
from src.computer_use.realtime.anticipation import Predictor, Rule
from src.computer_use.realtime.temporal_pattern import SequenceBank, Template
from src.computer_use.realtime.trajectory import Motion
from src.computer_use.realtime.visual_pattern import Design, FrameView, ObjectReader, Pattern, Rectangle
from tests.test_computer_use_temporal_objects import BAR, SIZE, SPEC, fixture, scene
from tests.test_computer_use_temporal_patterns import flash, rule_for, sequence


def test_shared_sequence_bank_and_frame_view_match_standalone_readers_exactly():
    pose_trans_a = rule_for('pose')
    pose_trans_b = replace(
        rule_for('pose', Rectangle(left=150, right=950, top=100, bottom=900)),
        number=2,
    )
    color_trans_a = replace(rule_for('color_cluster'), number=3)
    color_trans_b = replace(
        rule_for('color_cluster', Rectangle(left=100, right=980, top=50, bottom=950)),
        number=4,
    )
    frames_pose_origin = sequence('pose', offset=0)
    frames_pose = sequence('pose', offset=80)
    pose_design_a = SPEC.model_copy(update=dict(method='pose', hue=None, search=None))
    pose_design_b = SPEC.model_copy(update=dict(method='pose', hue=None,
                                                search=Rectangle(left=100, right=950, top=100, bottom=900)))
    pose_present_a = Rule(5, Pattern.ground(pose_design_a, frames_pose_origin[-1][0]), 'present', 0.6, 900, 120, 800)
    pose_present_b = Rule(6, Pattern.ground(pose_design_b, frames_pose_origin[-1][0]), 'present', 0.6, 900, 120, 800)

    rules = (pose_trans_a, pose_trans_b, color_trans_a, color_trans_b, pose_present_a, pose_present_b)
    standalone = {r.number: Predictor(r) for r in rules}
    shared = {r.number: Predictor(r) for r in rules}
    bank = SequenceBank()

    # Feed a mixed sequence with motion, camera compensation, gap > 180ms, and resumed sequence.
    test_stream = [
        (sequence('color_cluster', offset=70)[0][0], 0, Motion()),
        (sequence('color_cluster', offset=70)[1][0], 50, Motion((0.01, -0.005, 1.0))),
        (sequence('color_cluster', offset=70)[2][0], 100, Motion()),
        (frames_pose[0][0], 400, Motion()),  # >180ms gap must reset both standalone and shared
        (frames_pose[1][0], 450, Motion()),
        (frames_pose[2][0], 500, Motion()),
    ]
    for idx, (bgr, ms, motion) in enumerate(test_stream):
        view = FrameView(bgr, ms, motion, sequences=bank, share_gray=True, share_hsv=True)
        for r in rules:
            s_obj, s_hit = standalone[r.number].observe(idx, ms, bgr, motion, None)
            c_obj, c_hit = shared[r.number].observe(idx, ms, bgr, motion, None, view=view)
            assert abs(s_obj.score - c_obj.score) <= 1e-12
            assert s_obj.center == c_obj.center
            assert s_obj.size == c_obj.size
            assert s_obj.age_ms == c_obj.age_ms
            assert s_hit == c_hit


def test_unvalidated_shadow_rules_stay_off_realtime_sample_path_with_exact_clip_equivalence():
    train = flash()
    rule, score = induce(SPEC, train, 1)
    rule2 = replace(rule, number=2)

    # Unvalidated rules: eligible is empty -> predictors dict on Episode must stay empty!
    ep = Episode(SIZE, BAR, (rule, rule2), frozenset(), ['w'])
    assert not ep.predictors
    assert ep.shadow.active and set(ep.shadow.rule_ids) == {1, 2}

    for i in range(106):
        bgr = scene(0 if i < 60 else 70)
        if i == 52:
            bgr[46:76, 144:170] = (0, 128, 255)
        st = ep.sample(i, i * 65, bgr, 1)
        # No shadow rule ran synchronously inside sample()
        assert st.objects == {}
        assert st.predictions == ()

    clip = ep.clip()
    assert all(set(s.detectors) == {1, 2} for s in clip.samples)
    assert [(p.rule, p.frame) for p in clip.predictions] == [(1, 52), (2, 52)]

    # Verify independent validation promotes both rules cleanly
    bank = DetectorBank(candidates=[
        Candidate(rule, score, fingerprint(train)),
        Candidate(rule2, score, fingerprint(train)),
    ], next_rule=2)
    decisions = bank.advance(clip, (), fingerprint(clip), None)
    assert all(d['eligible'] for d in decisions)
    assert bank.eligible == frozenset({1, 2})

    # After install, promoted eligible rules move to live predictors and shadow becomes empty
    ep.install(bank, clip.samples[-1].frame)
    assert set(ep.predictors) == {1, 2}
    assert not ep.shadow.active
    ep.shadow.close(wait=True)


def test_shadow_discontinuity_never_splices_across_gap():
    train = flash()
    rule, _ = induce(SPEC, train, 1)

    # Explicit discontinuity right on frame 52 must prevent transition trigger in shadow worker too
    gapped = flash(x=144, rules=(rule,), gap=True)
    assert all(1 in s.detectors for s in gapped.samples)
    assert gapped.predictions == ()

    # Gap > 180ms between frames must also reset shadow sequences
    ep = Episode(SIZE, BAR, (rule,), frozenset(), ['w'])
    frames = sequence('color_cluster', offset=100, times=(0, 50, 300))
    for i, (bgr, ms, _) in enumerate(frames):
        ep.sample(i, ms, bgr, 1)
    clip = ep.clip()
    assert all(1 in s.detectors for s in clip.samples)
    assert clip.predictions == ()
    ep.shadow.close(wait=True)


def test_unvalidated_shadow_false_alarm_cuts_noloss_clip_and_refutes_rule():
    train = fixture().clip()
    rule, score = induce(SPEC, train, 1)
    bank = DetectorBank(candidates=[Candidate(rule, score, fingerprint(train))], next_rule=1)
    assert not bank.eligible

    ep = Episode(SIZE, BAR, bank.rules, bank.eligible, ['w'])
    assert not ep.predictors and ep.shadow.active

    # Run a no-loss sequence where the unvalidated shadow rule fires a false positive around frame 52
    for i in range(145):
        st = ep.sample(i, i * 65, scene(i, x=140, damage=False), 1)
        ep.incidents.observe(ep, st, wait_shadow=False)

    # Flushing shadow drains the false-alarm hit into IncidentWindows and cuts a no-loss clip
    assert ep.flush_shadow(timeout=5.0)
    assert ep.incidents.ready and not ep.incidents.ready[0].losses
    clip = ep.incidents.ready.popleft()
    assert clip.predictions and clip.predictions[0].rule == 1
    assert all(1 in s.detectors for s in clip.samples)

    decisions = bank.advance(clip, (), fingerprint(clip), None)
    assert decisions[0]['suspended'] == 'unmatched_or_late'
    assert not bank.candidates
    ep.shadow.close(wait=True)


def test_incident_learner_completes_nonblocking_shadow_clip_off_engine_condition():
    train = fixture().clip()
    rule, score = induce(SPEC, train, 1)
    bank = DetectorBank(candidates=[Candidate(rule, score, fingerprint(train))], next_rule=1)

    ep = Episode(SIZE, BAR, bank.rules, bank.eligible, ['w'])
    # Artificially delay the shadow predictor slightly to verify wait_shadow=False never blocks
    # and IncidentLearner._review still receives full shadow coverage before bank.advance().
    orig_observe = ep.shadow._predictors[1].observe

    def slow_observe(*args, **kwargs):
        sleep(0.002)
        return orig_observe(*args, **kwargs)

    ep.shadow._predictors[1].observe = slow_observe

    for i in range(145):
        st = ep.sample(i, i * 65, scene(i, x=140, damage=True), 1)
        ep.incidents.observe(ep, st, wait_shadow=False)

    # Order-invariant IncidentWindows waits for frame evidence before cutting; flushing completes it cleanly.
    assert ep.flush_shadow(timeout=5.0)
    assert ep.incidents.ready

    class StubClient:
        def structured_review(self, *args, **kwargs):
            from src.computer_use.fast_actor.learning.incident_review import IncidentReview
            return IncidentReview(
                state='danger', evidence_frame=60, evidence='loss',
                response_effect='none', next_test='watch', verify='bar', designs=[],
            )

        def close(self):
            pass

    worker = IncidentLearner(lambda: StubClient(), Event(), 'goal')
    cond = Condition()
    worker.consult(ep, cond, bank, 1, {})
    deadline = monotonic() + 5.0
    while monotonic() < deadline:
        with worker.lock:
            if not worker.active:
                break
        sleep(0.01)
    updated = worker.consult(ep, cond, bank, 2, {})
    assert updated.eligible == frozenset({1})
    assert ep.short.eligible == frozenset({1})
    assert 1 in ep.predictors
    assert not ep.shadow.active
    worker.close()
    ep.shadow.close(wait=True)


def test_shadow_validator_preserves_all_unvalidated_candidates_without_new_count_cap():
    design = Design(
        subject='drop', method='resource_loss', example=1, contact=5,
        object_box=None, search=None, hue=None, prediction='second loss',
    )
    rules = tuple(Rule(i, Pattern(design), 'drop', 0.05, 500, 100, 800) for i in range(1, 13))
    ep = Episode(SIZE, BAR, rules, frozenset(), ['w'])
    assert not ep.predictors
    assert len(ep.shadow.rule_ids) == 12
    for i in range(5):
        ep.sample(i, i * 65, scene(i), 1)
    clip = ep.clip()
    assert all(len(s.detectors) == 12 and set(s.detectors) == set(range(1, 13)) for s in clip.samples)
    ep.shadow.close(wait=True)


def test_shadow_validator_propagates_worker_errors_without_swallowing():
    train = fixture().clip()
    rule, _ = induce(SPEC, train, 1)
    ep = Episode(SIZE, BAR, (rule,), frozenset(), ['w'])

    def explode(*args, **kwargs):
        raise RuntimeError('shadow_worker_boom')

    ep.shadow._predictors[1].observe = explode
    with pytest.raises(RuntimeError, match='shadow_worker_boom'):
        ep.sample(0, 0, scene(0), 1)
        ep.clip()
    ep.shadow.close()


def test_shadow_validator_trims_coverage_with_frame_eviction():
    design = Design(
        subject='drop', method='resource_loss', example=1, contact=5,
        object_box=None, search=None, hue=None, prediction='second loss',
    )
    rule = Rule(1, Pattern(design), 'drop', 0.05, 500, 100, 800)
    ep = Episode(SIZE, BAR, (rule,), frozenset(), ['w'])
    ep.sample(0, 0, scene(0), 1)
    ep.sample(1, 50, scene(1), 1)
    ep.flush_shadow(timeout=2.0)
    # Jump >30s so frame 0 and 1 are evicted from ep.frames
    ep.sample(2, 40_000, scene(2), 1)
    ep.flush_shadow(timeout=2.0)
    assert set(ep.shadow._covered) == {2}
    ep.shadow.close(wait=True)
