from types import SimpleNamespace

import pytest

from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.live import Decision, live_tool
from src.computer_use.realtime.drive import Drive
from src.computer_use.realtime.interception import Intercept
from src.computer_use.realtime.trajectory import Motion, Movement
from tests.test_computer_use_cooperation import shared_writer


def plan(**extra):
    spec = dict(x=.5, y=.5, radius=.1, lead_ms=250,
                response=dict(steps=[dict(control='a', duration_ms=80)], preempt_movement=True),
                after_clear=dict(steps=[dict(control='mouse_left')]))
    return Intercept(**{**spec, **extra})


def setup_writer():
    writer, edges, tick, player = shared_writer()
    episode = Episode((224, 144), None, (), frozenset(), writer.scope.controls)
    writer.short = episode.short
    writer.short.publish(1, None, intercept=plan())
    writer.pending = 1, Drive(view='pan', keys=['w'])
    tick(1.)
    return writer, edges, tick, player


def read(writer, ms, x=None, *, vx=1., y=.5, number=1, level=1., loss=None, camera=(0., 0., 1.)):
    tracks = () if x is None else (Movement(number, ms-950, x, y, vx, 0., 8, 1.),)
    sample = SimpleNamespace(frame=ms, ms=ms, policy=1, loss=loss, level=level, motion=Motion(camera, tracks))
    writer.short.observe_motion(sample, ms/1000, writer.control_epoch, metered=True)


def approach(writer):
    read(writer, 1000, .18)
    read(writer, 1050, .23)


def test_contact_interrupts_travel_and_clearance_requires_actual_dispatch_and_two_samples():
    w, edges, tick, _ = setup_writer()
    approach(w)
    tick(1.065)
    event = w.short.history[0]
    assert event['track'] == 1 and event['eta_ms'] == 170 and event['first_press_delay_ms'] == 15
    assert edges == [('w', True), ('w', False), ('a', True)]
    tick(1.15)
    read(w, 1160)
    tick(1.17)
    assert len(w.short.history) == 1
    read(w, 1210)
    tick(1.22)
    assert w.short.history[-1]['reason'] == 'after_clear'
    assert edges[-1] == ('mouse_left', True)


@pytest.mark.parametrize('change', [dict(vx=-1.), dict(number=2), dict(y=.9), dict(camera=None),
                                    dict(level=None), dict(level=0.), dict(loss=True)])
def test_no_contact_from_unrelated_motion_or_missing_evidence(change):
    w, edges, tick, _ = setup_writer()
    read(w, 1000, .18)
    read(w, 1050, .23, **change)
    tick(1.08)
    assert not w.short.history and edges == [('w', True)]


@pytest.mark.parametrize('stop', ['gap', 'player', 'loss', 'unknown', 'new_drive', 'epoch'])
def test_no_follow_up_after_interruption_or_yield(stop):
    w, edges, tick, player = setup_writer()
    if stop == 'player':
        player.add('a')
    approach(w)
    tick(1.06)
    if stop == 'player':
        assert ('a', True) not in edges and not w.short.history[0]['presses']
    tick(1.15)
    if stop == 'new_drive':
        w.short.publish(2, None)
    if stop == 'epoch':
        w.control_epoch = type(w.control_epoch)()
    start = 1250 if stop == 'gap' else 1160
    read(w, start, level=None if stop == 'unknown' else 1., loss=True if stop == 'loss' else None)
    read(w, start+50)
    read(w, start+100)
    tick((start+110)/1000)
    assert ('mouse_left', True) not in edges


def test_no_replay_on_stale_or_sustained_motion():
    w, edges, tick, _ = setup_writer()
    approach(w)
    tick(1.25)
    assert w.short.history[-1]['state'] == 'stale'
    for ms in range(1300, 1900, 50):
        read(w, ms, .6, vx=-1.)
        tick(ms/1000+.01)
    assert edges == [('w', True)]


def test_armed_review_overlaps_movement_unless_actor_requested_specific_timing():
    w, _, tick, _ = setup_writer()
    w.short.publish(2, None, intercept=plan())
    w.pending = 2, Drive(view='pan', keys=['w'], keys_ms=2000)
    tick(1.05, generation=2)
    assert w.awaiting_feedback_frame(1.15) and not w.awaiting_feedback_frame(1.21)
    w.short.publish(3, None, intercept=plan())
    w.pending = 3, Drive(view='pan', keys=['w'], keys_ms=2000, review_ms=900)
    tick(1.25, generation=3)
    assert w.awaiting_feedback_frame(2.) and not w.awaiting_feedback_frame(2.16)


def test_permissions_include_both_branches_and_learning_scope():
    w, *_ = setup_writer()
    with pytest.raises(ComputerUseError):
        w.short.publish(2, None, intercept=plan(after_clear=dict(steps=[dict(control='q')])))
    with pytest.raises(ValueError):
        plan(response=dict(steps=[dict(control='a')], repeat=True))
    with pytest.raises(ValueError):
        Decision(kind='maintain', summary='hold', intercept=plan())
    for controls, learning in [(['a'], False), (['move_relative'], True)]:
        assert 'intercept' not in live_tool(controls, learning=learning)['parameters']['properties']
    schema = live_tool(['a', 'move_relative'], learning=True)['parameters']['properties']['intercept']
    branches = schema['anyOf'][0]['properties']
    for chunk in (branches['response'], branches['after_clear']['anyOf'][0]):
        controls = chunk['properties']['steps']['items']['properties']['control']
        assert controls['enum'] == ['a']


def test_optical_flow_on_textured_frames_distinguishes_approach_from_camera_pan():
    import numpy as np
    from src.computer_use.realtime.trajectory import Trajectories
    rng = np.random.default_rng(4)
    background = rng.integers(0, 130, size=(216, 384, 3), dtype=np.uint8)
    patch = rng.integers(0, 256, size=(54, 54, 3), dtype=np.uint8)
    for independent in (False, True):
        w, edges, tick, _ = setup_writer()
        tracks = Trajectories()
        for index in range(18):
            ms = 1000 + index*50
            image = background.copy()
            left = 25 + (index*5 if independent else 0)
            image[81:135, left:left+54] = patch
            image = np.roll(image, index*2, axis=1)
            motion = tracks.observe(image, ms)
            sample = SimpleNamespace(frame=ms, ms=ms, policy=1, loss=None, level=1., motion=motion)
            w.short.observe_motion(sample, ms/1000, w.control_epoch, metered=True)
            tick(ms/1000+.01)
        assert (('a', True) in edges) == independent


def test_rearm_explicitly_without_replaying_proposals():
    for allowed in (False, True):
        props = live_tool(['a'], learning=True, reusable_intercept=allowed)['parameters']['properties']
        assert ('reuse_intercept' in props) == allowed
    with pytest.raises(ValueError):
        Decision(kind='drive', summary='test', drive=Drive(view='pan'), intercept=plan(), reuse_intercept=True)
    w, edges, tick, _ = setup_writer()
    approach(w)
    w.short.publish(2, None, intercept=w.short.motion.plan)
    w.pending = 2, Drive(view='pan', keys=['w'])
    tick(1.1, generation=2)
    assert edges == [('w', True)] and w.short.motion.samples == 0


def test_review_generation_can_only_cite_supplied_frames_and_visible_contacts():
    from src.computer_use.fast_actor.learning.recording_types import Clip, Sample
    from src.computer_use.fast_actor.learning.review import Assessment, evidence_constraints
    from src.computer_use.fast_actor.learning.incident_review import IncidentReview
    from src.computer_use.realtime.move_clock import Forecast
    from src.computer_use.realtime.resource_signal import Loss

    def pair_set(defn, start_key, end_key):
        branches = defn['anyOf'] if 'anyOf' in defn else [defn]
        return {
            (start, end)
            for branch in branches
            for start in branch['properties'][start_key]['enum']
            for end in branch['properties'][end_key]['enum']
        }

    loss = Loss(12, 1200, 1200, .9, .8)
    samples = tuple(Sample(i, i * 100, 1, b'', None, loss if i == 12 else None, Motion(), 1)
                    for i in range(1, 13))
    forecasts = tuple(Forecast(i, i, i * 100, i * 100 + 200, .9, 1., True) for i in (1, 9, 12))
    clip = Clip(samples, (), (), (), forecasts=forecasts)
    for model in (Assessment, IncidentReview):
        schema = model.model_json_schema()
        evidence_constraints({4, 9, 12}, clip)(schema)
        assert schema['properties']['evidence_frame']['enum'] == [4, 9, 12]
        assert schema['properties']['false_alarms']['items']['enum'] == [9]
        assert pair_set(schema['$defs']['Strike'], 'windup', 'contact') == {(4, 9), (4, 12), (9, 12)}
        design = schema['$defs']['Design']['properties']
        assert design['example']['enum'] == [4, 9]
        assert design['contact']['enum'] == [12]
        if model is Assessment:
            assert pair_set(schema['$defs']['Encounter'], 'first', 'last') == {(4, 9), (4, 12), (9, 12)}
        assert 'enum' not in model.model_json_schema()['properties']['evidence_frame']


def test_local_receipt_retains_evidence_even_when_attempt_changes():
    from src.computer_use.fast_actor.learning.receipt import local_timing
    details = local_timing(dict(evaluated_fps=59., perception=dict(
        trials=[dict(frame=45, state='busy')], interception=[dict(policy=1, samples=5)])))
    assert details['trials'][0]['state'] == 'busy' and details['interception'][0]['samples'] == 5
