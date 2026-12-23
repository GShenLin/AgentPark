"""Actor-selected one-shot recovery uses the same timing, ownership and input boundaries as travel."""
from types import SimpleNamespace as NS

import pytest

from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.live import live_tool
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.policy import Signal, Tuning
from tests.test_computer_use_cooperation import shared_writer
from tests.test_computer_use_live_cadence import scheduler_fixture


CORRECTION = dict(steps=[dict(control='d', duration_ms=240)])


def travel(**options):
    return Drive(view='pan', keys=['w'], travel=True, on_stillness=CORRECTION, **options)


def stalled(writer, t, *, generation=1, delay=0.):
    original = writer.clock
    writer.clock = lambda: t+delay
    match = DriveMatch(score=1., x=0, y=0, scale=1., anchor_score=1., generation=generation,
                       offset=None, stuck=True)
    signal = Signal(revision=1, seq=round(t*1000), captured=t, arrived=t+delay, since=1.,
                    streak=2, match=match, controls=())
    try:
        writer.tick(signal, 1, Tuning(), lambda: False)
    finally:
        writer.clock = original


def test_contract_and_device_scope_include_contingency():
    with pytest.raises(ValueError, match='on_stillness'):
        Drive(view='pan', keys=['w'], on_stillness=CORRECTION)
    with pytest.raises(ValueError, match='on_stillness'):
        Drive(view='pan', keys=['w'], travel=True, on_stillness=dict(CORRECTION, repeat=True))
    with pytest.raises(ComputerUseError, match='authorized'):
        travel().authorize(NS(controls=['w']))
    travel().authorize(NS(controls=['w', 'd']))
    def schema(*keys):
        return live_tool(keys)['parameters']['properties']['drive']['properties']
    assert 'on_stillness' not in schema('move_relative')
    prop = schema('w', 'd', 'move_relative')['on_stillness']
    assert prop['anyOf'][0]['properties']['steps']['items']['properties']['control']['enum'] == ['w', 'd']


def test_correct_once_same_tick_without_resuming_blocked_motion():
    writer, edges, tick = scheduler_fixture()
    writer.pending = 1, travel()
    tick(1.)
    stalled(writer, 1.58, delay=.021)
    assert edges == [('w', True), ('w', False), ('d', True)]
    current = writer.state_snapshot()['last_stillness']
    assert current == dict(policy=1, frame=1580, keys=['w'], state='active', held_ms=580,
                           age_ms=21, control='d', presses={'d': 1})
    stalled(writer, 1.71)
    tick(1.9)
    stalled(writer, 2.4)
    tick(7.)
    assert edges[3:] == [('d', False)]
    assert current['state'] == 'active'
    assert writer.stats()['stillness_events'] == [dict(current, state='finished')]
    assert writer.stats()['stillness_stops'] == 1


@pytest.mark.parametrize('resume', [False, True])
def test_multistep_detour_owns_keys_and_review_until_last_step_ends(resume):
    writer, _, tick = scheduler_fixture()
    writer.pending = 1, Drive(
        view='pan', keys=['w', 'a'], travel=True, stillness_resume=resume,
        on_stillness=dict(steps=[dict(control='a', duration_ms=350),
                                 dict(control='w', at_ms=400, duration_ms=600)]),
    )
    tick(1.)
    stalled(writer, 1.60)
    assert writer.down == {'a'}
    tick(1.97)
    assert not writer.down
    for ts in (2.01, 2.16, 2.58):
        tick(ts)
        assert writer.down == {'w'}
        assert not writer.travel.resumed and writer.awaiting_feedback_frame(ts)
    # The writer has reached the end, but the capture predates the final step's end.
    stalled(writer, 2.59, delay=.02)
    assert writer.down == ({'w', 'a'} if resume else set())
    assert writer.awaiting_feedback_frame(2.59) and not writer.visual.urgent
    tick(2.63)
    assert writer.visual.urgent and not writer.awaiting_feedback_frame(2.63)
    assert writer.travel.resumed is resume


@pytest.mark.parametrize('keys', [['w'], ['w', 'd']])
def test_continuing_blocked_hold_is_stopped_and_reviewed_immediately(keys):
    writer, edges, tick = scheduler_fixture()
    policy = Drive(view='pan', keys=keys, travel=True, stillness_resume=True,
                   on_stillness=dict(steps=[dict(control=k, duration_ms=7000) for k in keys]))
    writer.pending = 1, Drive(view='pan', keys=keys, travel=True)
    tick(1.)
    stalled(writer, 1.58)
    writer.review_snapshot(1.58)
    edges.clear()
    writer.pending = 2, policy
    tick(1.60, generation=2)
    review = writer.visual.review
    stalled(writer, 2.18, generation=2)
    assert not writer.down and writer.chunks.reflex is None
    assert review.is_set() and writer.visual.urgent and writer._stillness_wake_at is None
    tick(2.2, generation=2)
    assert not writer.down and len(edges) == 2 * len(keys)
    event = writer.review_snapshot(2.2)['stillness_updates'][0]
    assert event['state'] == 'skipped_unchanged_hold' and not event['presses']


def test_initial_contact_allows_planned_slide_without_releasing_forward():
    writer, edges, tick = scheduler_fixture()
    writer.pending = 1, Drive(view='pan', keys=['w'], travel=True,
                              on_stillness=dict(steps=[dict(control='w', duration_ms=1600)]))
    tick(1.)
    stalled(writer, 1.58)
    tick(2.48)
    assert edges == [('w', True)] and writer.chunks.reflex is not None


@pytest.mark.parametrize('yaw,step', [
    (800, dict(control='w', duration_ms=300)),
    (0, dict(control='w', at_ms=100, duration_ms=300)),
    (0, dict(control='w', duration_ms=100, count=2, every_ms=200)),
])
def test_turn_release_or_pulse_changes_the_blocked_input(yaw, step):
    writer, edges, tick = scheduler_fixture()
    writer.device.relative = lambda dx, dy: None
    writer.pending = 1, Drive(view='pan', keys=['w'], travel=True)
    tick(1.)
    stalled(writer, 1.58)
    writer.pending = 2, Drive(view='pan', keys=['w'], travel=True, stillness_yaw=yaw,
                              on_stillness=dict(steps=[step]))
    tick(1.6, generation=2)
    stalled(writer, 2.18, generation=2)
    assert writer.chunks.reflex is not None
    assert writer.state_snapshot()['last_stillness']['state'] == 'active'


def test_no_response_for_stale_frame_or_expired_hold():
    writer, edges, tick = scheduler_fixture()
    writer.pending = 1, travel(keys_ms=1100)
    tick(1.)
    stalled(writer, 1.5, delay=.25)
    stalled(writer, 1.9, generation=0)
    stalled(writer, 2.15)
    assert edges == [('w', True), ('w', False)]
    assert not writer.stats()['stillness_events']


def test_new_policy_cancels_prior_travel_correction():
    writer, edges, tick = scheduler_fixture()
    writer.pending = 1, travel()
    tick(1.)
    stalled(writer, 1.58)
    writer.pending = 2, Drive(view='pan', keys=['a'], travel=True)
    tick(1.65, generation=2)
    assert edges[-2:] == [('d', False), ('a', True)]
    assert writer.stats()['stillness_events'][0]['state'] == 'superseded'


def test_never_override_player_or_credit_a_blocked_response():
    writer, edges, tick, player = shared_writer()
    writer.pending = 1, travel()
    tick(1.)
    player.add('a')
    stalled(writer, 1.58)
    tick(2.1)
    assert edges == [('w', True), ('w', False)]
    info = writer.stats()['stillness_events'][0]
    assert info['presses'] == {} and info['yielded'] == dict(d='player_overlap')


def test_does_not_preempt_higher_priority_response():
    writer, edges, tick = scheduler_fixture()
    writer.pending = 1, travel()
    tick(1.)
    writer.chunks.trigger_reflex(travel().on_stillness, 'confirmed_loss', 1.5, cooldown_ms=0)
    stalled(writer, 1.6)
    assert not writer.stats()['stillness_events']
    assert writer.chunks.reflex.reason == 'confirmed_loss'
