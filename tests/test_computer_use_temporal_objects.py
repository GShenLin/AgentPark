"""These scenes are generated locally. No game pixel, window or native input required."""

import cv2
import numpy as np
import pytest
from pydantic import ValidationError

from src.computer_use.realtime.resource_signal import Resource, ResourceHistory
from src.computer_use.realtime.trajectory import Motion, Trajectories
from src.computer_use.realtime.visual_pattern import Design, ObjectReader, Pattern
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.replay import InsufficientEvidence, fingerprint, induce, replay
from src.computer_use.fast_actor.learning.field_trials import Candidate

BAR = Resource(name='test energy',
    bar=dict(region=dict(x=12, y=120, width=100, height=12), hue=120, pattern='left_bar'),
    marker=dict(region=dict(x=141, y=120, width=32, height=12), hue=240, min_fraction=.5))
SPEC = Design(subject='beacon', method='color_cluster', hue=30, example=52, contact=60,
              object_box=dict(left=200, top=260, right=385, bottom=620), search=None,
              prediction='measured drain follows')
SIZE = (224, 144)


def scene(i, *, x=60, damage=True, distractor=False):
    bgr = np.zeros((144, 224, 3), np.uint8)
    if 51 <= i <= 55 or (distractor and 20 <= i <= 24):
        cv2.circle(bgr, (x+i-51, 62), 16, (0, 128, 255), -1)
    length = 60 if damage and i >= 60 else 100
    bgr[120:132, 12:12+length] = (0, 255, 0)
    bgr[120:132, 141:173] = (255, 0, 0)
    return bgr


def fixture(*, rules=(), x=60, damage=True, distractor=False, n=102):
    episode = Episode(SIZE, BAR, rules, frozenset(), ['w'])
    for i in range(n):
        episode.sample(i, i*65, scene(i, x=x, damage=damage, distractor=distractor), 1)
    return episode


def test_hud_fade_out_never_becomes_a_defeat_or_measured_loss():
    history = ResourceHistory(.05)
    for i, level in enumerate([.9, .9, .88, 0., 0., None, None, .2, .2]):
        assert history.observe(i, i*50, level) is None
    events = [history.observe(i, i*50, 0.) for i in range(9, 17)]
    assert [event.frame for event in events if event] == [9]
    assert history.observe(17, 2200, .9) is None
    assert history.observe(18, 2240, .9) is None
    assert history.observe(19, 2480, .5) is None
    assert history.observe(20, 2530, .5) is None
    assert BAR.read(scene(0), SIZE) == 1.
    missing = scene(65)
    missing[120:132, 141:173] = 0
    assert BAR.read(missing, SIZE) is None


def test_trajectory_compensates_camera_and_expires_an_id_on_a_gap():
    random = np.random.default_rng(41)
    background = random.integers(0, 206, size=(180, 320, 3), dtype=np.uint8)
    obj = random.integers(0, 255, size=(60, 66, 3), dtype=np.uint8)
    tracker = Trajectories()
    frames = []
    for i in range(5):
        image = np.roll(background, 3*i, axis=1)
        x = 70+10*i
        image[62:122, x:x+66] = obj
        frames.append(tracker.observe(image, i*50))
    assert not frames[0].groups
    assert all(abs(r.camera[0] - 3/320) < .004 for r in frames[1:])
    assert any(g.age_ms >= 100 and g.vx > .25 for r in frames[1:] for g in r.groups)
    assert tracker.observe(image, 800) == Motion()


def test_detected_object_does_not_teleport_between_independent_flashes():
    reader = ObjectReader(Pattern.ground(SPEC, scene(52)))
    a = reader.observe(scene(52), 0, Motion(), None)
    b = reader.observe(scene(53), 50, Motion(), None)
    c = reader.observe(scene(54, x=185), 100, Motion(), None)
    assert a.score and b.velocity[0] > 0 and b.age_ms == 50
    assert c.age_ms == 0 and c.velocity is None
    assert reader.observe(scene(70), 260, Motion(), None).score == 0


def test_candidate_must_survive_independent_validation_and_is_suspended_on_false_alarm():
    train = fixture().clip()
    rule, score = induce(SPEC, train, 8)
    c = Candidate(rule, score, fingerprint(train))
    assert not c.eligible and c.check(train, fingerprint(train))['status'] == 'duplicate'
    test = fixture(rules=(rule,), x=140).clip()
    replay_score, events = replay(rule, test)
    assert replay_score.supported and len(events) == len(test.predictions) == 1
    assert events[0].frame == test.predictions[0].frame and events[0].at_ms < test.losses[0].at_ms
    assert c.check(test, fingerprint(test))['eligible']
    negative = fixture(rules=(rule,), x=130, damage=False).clip()
    assert not c.check(negative, fingerprint(negative))['eligible']
    assert c.failed == 'unmatched_or_late'


def test_reject_unmeasured_late_or_inconsistent_training_and_untrusted_contracts():
    with pytest.raises(InsufficientEvidence, match='not_measured'):
        induce(SPEC, fixture(damage=False).clip(), 1)
    with pytest.raises(InsufficientEvidence, match='early_specific'):
        induce(SPEC, fixture(distractor=True).clip(), 1)
    with pytest.raises(InsufficientEvidence, match='actionable'):
        induce(SPEC.model_copy(update={'example': 59}), fixture().clip(), 1)
    with pytest.raises(ValidationError):
        Design.model_validate(dict(SPEC.model_dump(), input='w'))
    with pytest.raises(ValidationError):
        Design.model_validate(dict(SPEC.model_dump(), example=60))


def test_recording_is_bounded_monotonic_and_never_bridges_a_gap():
    episode = fixture(n=3)
    with pytest.raises(ValueError, match='monotonic'):
        episode.sample(2, 28, scene(2), 1)
    recorded = episode.sample(3, 50000, scene(3), 1)
    assert recorded.sample.segment == 1 and len(episode.clip().samples) == 1
    assert episode.encoded_bytes == len(recorded.sample.jpeg)
