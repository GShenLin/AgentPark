import json
from threading import Event
from types import SimpleNamespace

from src.computer_use.fast_actor.advisory import ParallelAdvisor
from src.computer_use.fast_actor.live import Decision
from src.computer_use.fast_actor.progress import ProgressLedger
from src.computer_use.realtime.drive import Drive
from src.computer_use.realtime.drive_feedback import DriveFeedback
from tests.test_computer_use_actor_plans import game, run_actor
from tests.test_computer_use_advisory import finish_request
from tests.test_computer_use_live import live
from tests.test_computer_use_progress import review


def test_move_ending_between_reviews_is_visible_exactly_through_its_release():
    feedback = DriveFeedback()
    feedback.record('w', True, 0, 0)
    assert feedback.take({'w'})['dispatched'] == ['w']
    feedback.record('w', False, 0, 0)
    assert feedback.take(set())['dispatched'] == ['w']
    assert feedback.take(set())['dispatched'] == []


def test_slow_continuous_displacement_is_not_mistaken_for_an_obstacle():
    import cv2
    import numpy as np
    from src.computer_use.realtime.camera_servo import CombatTelemetryAnalyzer

    t = [0.]
    observer = CombatTelemetryAnalyzer(clock=lambda: t[0])
    scene = np.random.default_rng(65).integers(0, 256, (54, 96, 3), dtype=np.uint8)
    for i in range(61):
        t[0] = i / 100
        pixels = cv2.warpAffine(scene, np.float32([[1, 0, i*.05], [0, 1, 0]]), (96, 54))
        reading = observer.observe_frame(pixels, moving=True)
        assert reading.flow_magnitude < .22 and not reading.stuck
    for i in range(100):
        t[0] += .01
        reading = observer.observe_frame(pixels, moving=True)
    assert reading.stuck
    assert not observer.observe_frame(pixels, moving=False).stuck


def test_isolated_look_then_jump_has_two_effect_frames_and_one_writer(game):
    service, device = game
    turns, decisions, checks = [], [], []
    device.relative = lambda x, y: turns.append((x, y))

    def decide(**kw):
        decisions.append(kw)
        if len(decisions) == 1:
            return Decision(kind='drive', summary='reveal ground',
                            drive=Drive(view='pan', keys=[], yaw=580, pan_ms=220))
        if len(decisions) == 2:
            return Decision(kind='drive', summary='test clearance',
                            drive=Drive(view='pan', keys=[], observe_motion=True,
                                        chunk=dict(steps=[dict(control='space')])))
        return Decision(kind='blocked', summary='same side of wall')

    def verify(**kw):
        checks.append(kw)
        return review('unchanged')

    advisor = ParallelAdvisor(SimpleNamespace(verify_effect=verify, close=lambda: None),
                              share_image=True, progress=ProgressLedger(30))
    result = run_actor(service, SimpleNamespace(decide_live=decide), advisor=advisor,
                       gameplay=live(service, ['move_relative', 'space']))
    stats = advisor.close()
    assert result.status == 'blocked' and len(decisions) == 3, result
    look, jump = result.turn_timings[0].reflex['recent_inputs']
    assert look['camera_only'] and turns
    assert tuple(look['relative_counts']) == (sum(x for x, _ in turns), 0)
    assert not jump['camera_only'] and tuple(jump['relative_counts']) == (0, 0)
    assert jump['motion_frame'] < jump['frame']
    assert device.events == [('space', True), ('space', False)]
    assert len(device.writers) == 1
    before, during, after = decisions[-1]['images']
    assert 'Previous frame' in before[0] and 'Motion sample' in during[0]
    assert checks[-1]['images'][-2] == during and checks[-1]['images'][-1][1:] == after[1:]
    assert json.loads(checks[-1]['prompt_text'])['recent_inputs'][-1]['controls'] == ['space']
    assert stats['progress']['credited_count'] == 0


def test_sample_delay_tracks_the_actual_timeline_and_does_not_block_continuous_input():
    steps = [dict(control='w', duration_ms=1400), dict(control='e', at_ms=200)]
    drive = Drive(view='pan', keys=[], chunk=dict(steps=steps), observe_motion=True)
    assert drive.motion_sample_ms == 550
    assert drive.review_delay_ms == 1620
    continuous = Drive(view='pan', keys=['w'], observe_motion=True)
    assert continuous.motion_sample_ms is None and continuous.review_delay_ms == 0


def test_traversal_samples_follow_the_action_while_direction_keys_remain_held():
    args = dict(view='pan', keys=['w'], keys_ms=1650, observe_motion=True,
                chunk=dict(steps=[dict(control='space', at_ms=900, duration_ms=150)]))
    traversal = Drive(**args)
    assert (traversal.motion_sample_ms, traversal.review_delay_ms) == (1250, 2000)
    long_run = Drive(**{**args, 'keys_ms': 2800})
    assert long_run.review_delay_ms == 3020
    early = Drive(**args, review_ms=500)
    assert early.motion_sample_ms is None and early.review_delay_ms == 500
    trailing = Drive(**args, review_ms=1520)
    assert (trailing.motion_sample_ms, trailing.review_delay_ms) == (1250, 1520)


def test_busy_verifier_receives_motion_pair_after_prior_verdict():
    calls, release, started = [], Event(), Event()

    def verify(**kw):
        calls.append(kw)
        started.set()
        assert release.wait(3)
        return review('unchanged')

    client = SimpleNamespace(verify_effect=verify, close=lambda: None, release=release)
    advisor = ParallelAdvisor(client, share_image=True, progress=ProgressLedger(30))
    sample = ('motion', 'image/jpeg', 'mid')
    for i, controls in enumerate([[], ['w'], ['w', 'space']], 1):
        advisor.consult(scope=(1,), goal='cross', steering=[], trace=[], live=True, controls=controls,
                        images=[('frame', 'image/jpeg', str(i))], cancel=Event(),
                        motion=sample if i == 3 else None)
        if i == 2:
            assert started.wait(2)
    assert len(calls) == 1
    finish_request(advisor)
    stats = advisor.close()
    assert stats['completed'] == 2 and stats['deferred'] == 1 and not stats['skipped']
    assert [frame[2] for frame in calls[1]['images']][-3:] == ['2', 'mid', '3']
    assert json.loads(calls[1]['prompt_text'])['memory']['transitions'][-1]['after'] == 2
    assert stats['progress']['credited_count'] == 0
