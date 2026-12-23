"""Validate route recall against actual spans, independently of task progress."""
from dataclasses import replace
from threading import Event

import numpy as np
import pytest

from src.computer_use.fast_actor.advisory import ParallelAdvisor
from src.computer_use.fast_actor.live_memory import LiveMemory, Scene
from src.computer_use.fast_actor.progress import EffectReview, ProgressLedger
from src.computer_use.fast_actor.route_memory import RouteMemory, RouteView
from src.computer_use.realtime.drive_feedback import DriveFeedback


def view(seed=1):
    pixels = np.random.default_rng(seed).integers(256, size=(180, 320, 3), dtype=np.uint8)
    return RouteView.capture(pixels, dict(movement_ms=[('w', 0, 1500), ('a', 300, 400)], relative_counts=(10, 0)))


def event(**extra):
    return dict(dict(controls=['w', 'a', 'move_relative'], measuring=False, live=True, input_at=2, after=2,
                     credited=True, effect='crossed', place='bridge', evidence='bank reached'), **extra)


def test_motion_window_clips_carryover_and_counts_only_physical_time():
    t = 10.
    feedback = DriveFeedback(lambda: t)
    feedback.record('w', True, 0, 0)
    t += .3
    feedback.record('a', True, 0, 0)
    t += .4
    feedback.record('a', False, 0, 0)
    t += .8
    assert feedback.take({'w'})['movement_ms'] == [('w', 0, 1500), ('a', 300, 400)]
    t += .42
    feedback.record('w', False, 0, 0)
    assert feedback.take(set())['movement_ms'] == [('w', 0, 420)]
    assert 'movement_ms' not in feedback.take(set())


def test_opposite_outcomes_at_same_view_survive_without_guessing_the_best_route():
    archive = RouteMemory()
    a, b = view(), view(4)
    assert archive.record(a, b, event())
    assert archive.record(a, b, event(effect='obstructed', credited=False, evidence='railing'))
    assert {r['outcome'] for r in archive.lookup(a)} == {'crossed', 'obstructed'}
    assert archive.lookup(b) == []
    assert archive.lookup(replace(a, signature=np.zeros_like(a.signature))) == []
    assert archive.lookup(a)[0]['movement_ms'] == b.movement_ms


@pytest.mark.parametrize('changed', [
    dict(measuring=True), dict(live=False), dict(input_at=1), dict(credited=False), dict(evidence=''),
    dict(controls=['w', 'a', 'e']), dict(effect='view_only'), dict(effect='uncertain'), dict(controls=['a']),
])
def test_ambiguous_or_mixed_inputs_are_not_remembered(changed):
    assert not RouteMemory().record(view(), view(2), event(**changed))


def test_returning_to_a_view_gets_context_without_resetting_deadline():
    scene = Scene("pilot", (42,), (0, 0), frozenset(['w', 'a', 'move_relative']))
    memory = LiveMemory()
    ledger = ProgressLedger(30)
    ledger.routes = memory.routes(scene)
    a, b = view(), view(2)
    ledger.observe(1, 1, ('a', '', 'a'), [], True, route=a)
    pair = ledger.observe(1, 2, ('b', '', 'b'), ['a', 'w'], True, route=b)
    ledger.record(pair, EffectReview(effect='crossed', goal_progress='advances_goal',
                                     affected_subject='route_or_stage',
                                     milestone='cross', evidence='new bank',
                                     place='bank', revisit=None, note='', limitation=''))
    assert ledger.report()['recorded_routes'] == 1
    t = 0.
    later = ProgressLedger(30, clock=lambda: t)
    later.routes = memory.routes(scene)
    advisor = ParallelAdvisor(None, share_image=True, progress=later)
    t = 29.
    context = advisor.consult(scope=(1,), goal='return', steering=[], trace=[], live=True, route=a,
                              images=[('a', '', 'a')], cancel=Event())
    assert 'new bank' in context and 'movement_ms' in context and not later.history
    assert later.report()['route_matches'][0]['index'] == 1
    t += 1.
    assert later.is_set()
    assert memory.routes(replace(scene, owner='other')).lookup(a) == []


def test_shared_crossing_retains_visible_route_but_no_invented_motion_or_turn_angle():
    memory = RouteMemory()
    ledger = ProgressLedger(None)
    ledger.routes = memory
    a, b = view(), view(4)
    ledger.observe(1, 1, ('a', '', 'a'), [], True, route=a)
    ledger.observe(1, 2, ('b', '', 'b'), ['move_relative'], True, route=a)
    assert 'turn_history' in ledger.context()
    human = dict(pointer_motion_ms=[10, 300], incomplete=False, actions=[
        dict(control='w', at_ms=10, duration_ms=300, continued=False, held=False)])
    pair = ledger.observe(1, 3, ('c', '', 'c'), ['move_relative'], True, route=b, player_actions=human)
    assert 'turn_history' not in ledger.context()
    ledger.record(pair, EffectReview(effect='crossed', goal_progress='advances_goal',
                                     affected_subject='route_or_stage',
                                     milestone='cross', evidence='new bank',
                                     place='bank', revisit=None, note='', limitation=''))
    passage, = memory.lookup(a)
    assert passage['attribution'] == 'mixed' and passage['place'] == 'bank'
    assert 'movement_ms' not in passage and 'relative_counts' not in passage
    assert ledger.report()['passages'][0]['attribution'] == 'mixed'
    assert ledger.context()['transitions'][-1]['attribution'] == 'mixed'
    assert memory.record(a, b, event())
    assert {item['attribution'] for item in memory.lookup(a)} == {'agent', 'mixed'}
    assert not memory.record(a, b, event(effect='obstructed', player_assisted=True, attribution='mixed'))


def test_static_overlay_alone_cannot_identify_a_place():
    signature = view().signature.copy()
    signature[...,:,5:] = 0.
    signature /= np.linalg.norm(signature)
    a = replace(view(), signature=signature)
    archive = RouteMemory()
    assert archive.record(a, view(2), event())
    assert archive.lookup(a) == []


def test_net_turn_history_tracks_dispatched_views_without_granting_credit():
    ledger = ProgressLedger(30)
    sample = view()
    for i, dx in enumerate((220, 1000, -63, 130, -25), 1):
        ledger.observe(1, i, ('frame', '', str(i)), ['move_relative'], True,
                       route=replace(sample, relative_counts=(dx, -52)))
    state = ledger.context()['turn_history']
    assert state['mouse_dx_since_view'] == {1: 1042}
    assert 'turn_degrees_since_view' not in state
    ledger.observe(1, 6, ('frame', '', '6'), ['move_relative'], True,
                   route=replace(sample, relative_counts=(358, 0), counts_per_revolution=1600))
    assert ledger.context()['turn_history']['turn_degrees_since_view'] == {1: -45.}
    assert ledger.report()['credited_count'] == 0
    ledger.observe(1, 7, ('frame', '', '7'), [], True, route=replace(sample, discontinuity=True))
    assert 'turn_history' not in ledger.context()
    ledger.observe(1, 8, ('frame', '', '8'), [], True, route=sample)
    assert ledger.context()['turn_history']['mouse_dx_since_view'] == {7: 10}
    ledger.observe(2, 9, ('frame', '', '9'), [], True, route=sample)
    assert 'turn_history' not in ledger.context()
    ledger.observe(2, 10, ('frame', '', '10'), [], True, route=sample, measuring=True)
    ledger.observe(2, 11, ('frame', '', '11'), [], True, route=sample)
    assert 'turn_history' not in ledger.context()
