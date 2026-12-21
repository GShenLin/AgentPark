"""Motion observations are scoped to an uninterrupted movement without a camera turn."""
import cv2
import numpy as np
import pytest

from src.computer_use.realtime.drive_feedback import DriveFeedback
from src.computer_use.realtime.motion_evidence import MotionEvidence


def pixels():
    return np.random.default_rng(7).integers(0, 256, (144, 256, 3), dtype=np.uint8)


def test_distributed_tracks_distinguish_static_view_from_translation_with_changing_foreground():
    img = pixels()
    scene = MotionEvidence()
    assert scene.observe(img, .5, 1) is None
    still = img.copy()
    still[40:95, 101:143] = 0
    obs = scene.observe(still, 1., 1)
    assert obs.tracks >= 12 and obs.median_px < .1
    shifted = cv2.warpAffine(still, np.float32([[1, 0, 4], [0, 1, 3]]), (256, 144))
    obs = scene.observe(shifted, 1.53, 1)
    assert obs.span_ms == 530
    assert obs.median_px == pytest.approx(5., abs=.3)
    assert obs.p75_px >= obs.median_px


def test_no_report_across_a_gap_turn_or_featureless_image():
    s = MotionEvidence()
    p = pixels()
    assert s.observe(p, 1., (1, 1)) is None
    assert s.observe(p, 1.2, (1, 1)) is None
    assert s.observe(p, 1.52, (1, 2)) is None
    assert s.observe(p, 2.06, (2, 2)) is None
    assert s.observe(p, 3., (2, 2)) is None
    s.reset()
    blank = np.zeros_like(p)
    assert s.observe(blank, 3.5, 1) is None
    assert s.observe(blank, 4., 1) is None
    blank[40:75, 28:65] = p[40:75, 28:65]
    assert s.observe(blank, 5., 1) is None
    assert s.observe(blank, 5.6, 1) is None


def test_feedback_consumes_only_current_samples_and_never_credits_progress():
    motion = MotionEvidence()
    img = pixels()
    motion.observe(img, .5, 1)
    stat = motion.observe(img, 1., 1)
    feedback = DriveFeedback()
    feedback.observe_motion(3, 11, stat)
    value = feedback.take(set())
    assert value['feature_motion']['measured_ms'] == 500
    assert value['feature_motion']['latest']['tracks'] == stat.tracks
    assert 'feature_motion' not in feedback.take(set())
    assert feedback.motion_history[-1]['frame'] == 11
