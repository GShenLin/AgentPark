"""Actor-defined threshold rechecks need current evidence and cannot revive an old policy."""
import numpy as np
import pytest

from src.computer_use.realtime.color_cues import ColorCue, ColorOnsets, CueEdge
from src.computer_use.realtime.drive import Drive
from src.computer_use.realtime.drive_vision import DriveDetector
from tests.test_computer_use_actor_plans import game
from tests.test_computer_use_live import live
from tests.test_computer_use_live_cadence import REGION, RULES, scheduler_fixture


BAR = dict(region=REGION, hue=120, control='d', below=.5, pattern='left_bar', recheck_below_ms=350)


def ready(*, simultaneous=False):
    writer, edges, tick = scheduler_fixture()
    policy = Drive(view='pan', keys=[], cues=[dict(RULES[0], hold_ms=500, priority=2, priority_ms=240), BAR])
    writer.pending = 1, policy
    tick(1.)
    if simultaneous:
        tick(1.1, 0, levels=((1, .2),), extra_edges=(CueEdge(1),))
    else:
        tick(1.1, 0)
        tick(1.17, 1, levels=((1, .4),))
    tick(1.22, levels=((1, .4),))
    assert edges == [('a', True)]
    return writer, edges, tick, policy


@pytest.mark.parametrize('simultaneous', [True, False])
def test_fresh_crossing_after_protection(simultaneous):
    writer, edges, tick, _ = ready(simultaneous=simultaneous)
    tick(1.37, levels=((1, .42),))
    tick(1.38, levels=((1, .11),))
    assert edges == [('a', True), ('a', False), ('d', True)]
    last = writer.review_snapshot()['recent_reactions'][-1]
    assert last['frame'] == 1370
    assert last['rechecked_from'] == (1100 if simultaneous else 1170)
    assert last['rechecked_ms'] == (270 if simultaneous else 200)
    assert not writer.reactions.rechecks.pending


@pytest.mark.parametrize('levels', [(), ((1, .0),), ((1, .5),), ((1, .65),)])
def test_hidden_missing_or_recovered_measurement_cancels(levels):
    writer, edges, tick, _ = ready()
    tick(1.26, levels=levels)
    tick(1.36, levels=((1, .4),))
    assert edges == [('a', True)]
    assert not writer.reactions.rechecks.pending


def test_expiry_and_actor_revocation():
    for revoke in (True, False):
        writer, edges, tick, policy = ready()
        if revoke:
            writer.pending = 2, Drive(view='pan', keys=[], cues=policy.cues[:1])
            tick(1.36, generation=2, levels=((1, .22),))
        else:
            tick(1.53, levels=((1, .22),))
        assert edges == [('a', True)]
        assert not writer.reactions.rechecks.pending


@pytest.mark.parametrize('take_over,expect', [(None, True), (1010, True), (1100, False)])
def test_movement_preserves_recheck_but_current_takeover_revokes_it(take_over, expect):
    writer, edges, tick, policy = ready()
    writer.take_over_frame = take_over
    writer.pending = 2, Drive(view='pan', keys=['w'], cues=policy.cues)
    tick(1.31, generation=2, levels=((1, .24),))
    tick(1.37, generation=2, levels=((1, .23),))
    assert (('d', True) in edges) is expect
    assert not writer.reactions.rechecks.pending


def test_raw_fraction_available_only_for_enabled_rechecks():
    with pytest.raises(ValueError, match='requires a below'):
        ColorCue(**RULES[0], recheck_below_ms=200)
    sensor = ColorOnsets([ColorCue(**BAR), ColorCue(**dict(BAR, recheck_below_ms=0))], 1.)
    img = np.zeros((24, 24, 3), dtype=np.uint8)
    img[:, :10, 1] = 255
    sensor.observe(img)
    assert sensor.response_levels == {0: 10/24}


def retry_fixture():
    writer, edges, tick = scheduler_fixture()
    cue = dict(BAR, retry_below=1, cooldown_ms=420, confirmations=2, hold_ms=100)
    policy = Drive(view='pan', keys=[], cues=[cue])
    writer.pending = 1, policy
    tick(1.)

    def observe(t, level, trigger=False, bar=True):
        readings = ((0, level),) if level is not None else ()
        tick(t, 0 if trigger else None, levels=readings, bars=readings if bar else ())

    observe(1.1, .30, True)
    observe(1.21, .28)
    return writer, edges, observe


@pytest.mark.parametrize('level,bar,retried', [(.32, True, True), (.33, False, False),
                                                (.5, True, False), (.0, True, False), (None, True, False)])
def test_retry_has_finite_budget_and_requires_sustained_confirmed_low(level, bar, retried):
    writer, edges, observe = retry_fixture()
    for t in (1.25, 1.28, 1.45):
        observe(t, level, bar=bar)
    assert edges == [('d', True), ('d', False)]
    observe(1.53, .2)
    for t in (1.64, 1.68, 1.77, 1.99, 2.22):
        observe(t, .19)
    assert edges == [('d', True), ('d', False)] * (2 if retried else 1)
    if retried:
        response = writer.review_snapshot()['recent_reactions'][-1]
        assert response['attempt'] == 2 and response['rechecked_from'] == 1100
        assert response['observed_bars'][0]['before'] == .2
    assert not writer.reactions.rechecks.pending


def test_retry_contract_and_interrupted_response():
    with pytest.raises(ValueError, match='retry_below'):
        ColorCue(**RULES[0], retry_below=1)
    with pytest.raises(ValueError, match='retry_below'):
        ColorCue(**dict(BAR, hold_ms=400, cooldown_ms=500, recovery_ms=100, retry_below=1))
    writer, edges, observe = retry_fixture()
    writer.chunks.cue_events[0]['state'] = 'interrupted'
    for t in (1.25, 1.28, 1.45, 1.54):
        observe(t, .23)
    assert edges == [('d', True), ('d', False)]
    assert not writer.reactions.rechecks.pending


def test_untracked_pan_frame_publishes_feedback_for_clearance_and_rechecks(game):
    service, device = game
    scope = live(service)
    detector = DriveDetector(service.observations[scope.observation_id], scope)
    policy = Drive(view='pan', keys=[], cues=[BAR, dict(RULES[0], hold_ms=300,
                                                        end_when=dict(level=.1, stable_ms=130))])
    prepared = detector.prepare(None, policy)
    assert prepared.scale_levels == 0
    detector.publish(1, prepared)
    match, _ = detector.detect(device.pixels)
    assert match.anchor_score is None
    assert set(dict(match.response_levels)) == {0, 1}
    assert round(dict(match.response_levels)[0], 3) == dict(match.cue_levels)[0]


@pytest.mark.parametrize(('recheck','mid','when','expected'), [
    (350, .31, 1.51, True), (350, .52, 1.51, False), (350, None, 1.51, False),
    (150, .31, 1.51, False), (0, .31, 1.51, False), (350, .31, 1.67, False)])
def test_independent_low_crossing_during_cooldown(recheck, mid, when, expected):
    writer, edges, tick = scheduler_fixture()
    cue = dict(BAR, hold_ms=90, cooldown_ms=400, recheck_below_ms=recheck)
    writer.pending = 1, Drive(view='pan', keys=[], cues=[cue])
    tick(1.)
    tick(1.1, 0, levels=((0, .40),))
    tick(1.21, levels=((0, .65),))
    tick(1.28, 0, levels=((0, .35),))
    assert writer.chunks.cue_events[-1]['state'] == 'cooldown'
    tick(1.36, levels=((0, mid),) if mid is not None else ())
    tick(1.49, levels=((0, .25),))
    assert len(writer.chunks.cue_events) == 2 and edges.count(('d', True)) == 1
    tick(when, levels=((0, .28),))
    assert edges.count(('d', True)) == 1 + int(expected)
    if expected:
        assert writer.chunks.cue_events[-1]['rechecked_from'] == 1280
    assert not writer.reactions.rechecks.pending
