import math
from types import SimpleNamespace

import pytest

from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.live_memory import Recall
from src.computer_use.realtime.drive import Drive
from src.computer_use.realtime.gauge import GaugeReading, GaugeTrigger, NoDepletionResponse
from src.computer_use.realtime.gauge_attempts import GaugeAttempts
from tests.test_computer_use_live_cadence import scheduler_fixture, REGION, RULES

RULE = NoDepletionResponse(control='mouse_left', min_presses=2, after_ms=290,
                           action=dict(steps=[dict(control='w', duration_ms=150)]))


def entry():
    trigger = GaugeTrigger(region=REGION, depletion_step=.02, release_on_loss_ms=100,
                           action=dict(steps=[dict(control='mouse_left', duration_ms=90)],
                                       repeat=True, interval_ms=110))
    return Drive(view='pan', keys=[], on_gauge=trigger, cues=RULES)


def game(*, second_window_at: float | None = 1.20):
    writer, edges, tick = scheduler_fixture()
    plan = Recall(slot=0, phase='approach', on_no_depletion=RULE).resolve((entry(),))
    writer.pending = 1, plan

    def at(t, value=.95, *, cue=None, gen=1, lost=False):
        tick(t, generation=gen, gauge=GaugeReading(value or 0, True, 1., value, lost=lost), cue=cue)

    at(1.)
    at(1.1)
    if second_window_at is not None:
        at(second_window_at)
    at(1.21)
    return writer, edges, at


def test_only_real_presses_count_and_only_one_response_before_effect():
    writer, edges, at = game()
    assert edges == [('mouse_left', True), ('mouse_left', False)] * 2
    snap = writer.review_snapshot()['without_drop']
    assert snap['presses'] == {'mouse_left': 2} and snap['ms'] == 210
    assert not writer.stats()['no_depletion_events']
    at(1.32)
    assert edges[-1] == ('w', True)
    assert writer.review_snapshot()['active_reaction']['reason'] == 'no_depletion'
    at(1.48)
    for t in [1.6, 1.71, 1.81, 1.92, 2.01]:
        at(t)
    e, = writer.stats()['no_depletion_events']
    assert e['presses'] == {'w': 1} and e['state'] == 'finished'
    assert e['before']['base_presses'] == 2 and e['before']['ms'] == 320
    assert edges.count(('w', True)) == 1
    at(2.05, .7)
    at(2.29, .7)
    assert len(writer.stats()['verified_depletion']) == 1
    assert writer.review_snapshot()['without_drop']['ms'] == 0
    for ms in range(2300, 3010, 10):
        at(ms / 1000, .7)
    assert edges.count(('w', True)) == 2


def test_pending_verification_new_drive_and_lost_target_prevent_response():
    writer, edges, at = game()
    at(1.32, .81)
    assert ('w', True) not in edges
    at(1.56, .81)
    assert writer.stats()['verified_depletion']
    writer.pending = 2, Drive(view='pan', keys=[], chunk=entry().on_gauge.action)
    for t in (1.6, 1.7, 1.81, 1.95, 2.01):
        at(t, .81, gen=2)
    assert ('w', True) not in edges
    writer, edges, at = game()
    at(1.32, None)
    at(1.44, None, lost=True)
    assert not writer.held and not writer.stats()['no_depletion_events']


def test_response_never_preempts_visual_cue_and_actor_can_withdraw():
    writer, edges, at = game()
    at(1.32, cue=0)
    assert ('a', True) in edges and ('w', True) not in edges
    at(1.44)
    at(1.46)
    assert edges[-1] == ('w', True)
    writer.pending = 2, Drive(view='pan', keys=[])
    at(1.50, gen=2)
    assert edges[-1] == ('w', False)
    assert writer.stats()['no_depletion_events'][0]['state'] == 'superseded'


def test_held_and_reflex_inputs_do_not_inflate_base_presses():
    window = GaugeAttempts(RULE)
    window.observe(1., visible=True, dropped=False, moved=False)
    window.press('mouse_left', 1., base=True)
    window.press('mouse_left', 1.4, base=False)
    assert not window.due(1.8)
    window.press('mouse_left', 1.91, base=True)
    assert window.due(1.92)
    for visible, moved in [(False, False), (True, True)]:
        window.observe(2., visible=visible, dropped=False, moved=moved)
        assert not window.due(3.)


def test_authorization_and_replacement_apply_to_both_actions():
    drive = Recall(slot=0, phase='approach', on_no_depletion=RULE).resolve((entry(),))
    with pytest.raises(ComputerUseError, match='authorized'):
        drive.authorize(SimpleNamespace(area=REGION, controls=['mouse_left', 'a', 'd']))
    changed = Recall(slot=0, phase='approach', action=dict(steps=[dict(control='d')])).resolve((drive,))
    assert changed.on_no_depletion is None and drive.on_no_depletion == RULE
    with pytest.raises(ValueError, match='control from'):
        Recall(slot=0, phase='approach', action=dict(steps=[dict(control='d')]),
               on_no_depletion=RULE).resolve((entry(),))
    with pytest.raises(ValueError, match='must end'):
        NoDepletionResponse(control='d', min_presses=1, after_ms=500, action=entry().on_gauge.action)


def test_actor_can_change_response_while_goal_is_being_measured():
    writer, edges, at = game()
    rule = NoDepletionResponse(control='mouse_left', min_presses=1, after_ms=180,
                               action=dict(steps=[dict(control='d', duration_ms=140)]))
    active = Recall(slot=0, phase='active', on_no_depletion=rule).resolve((entry(),))
    assert active.on_gauge is None and active.on_no_depletion == rule
    writer.pending = 2, active
    for ms in range(1220, 1730, 10):
        at(ms/1000, gen=2)
    assert ('w', True) not in edges and ('d', True) in edges
    assert len(writer.stats()['gauge_events']) == 1
    assert writer.stats()['no_depletion_events'][0]['policy'] == 2


@pytest.mark.parametrize(('second_window_at', 'expect_second_press'), [
    (None, False),                            # Skips [1.12, 1.21) completely -> 1.21 exact end never presses
    (math.nextafter(1.12, -math.inf), False), # Immediately before second window start -> still 1 press
    (1.12, True),                             # Exact second window start [1.12, 1.21) -> 2nd press & release at 1.21
    (1.20, True),                             # Inside second window -> 2nd press & release at 1.21
])
def test_second_repeat_window_sampling_controls_real_press_count_and_no_depletion(
    second_window_at: float | None, expect_second_press: bool,
):
    writer, edges, at = game(second_window_at=second_window_at)
    expected_count = 2 if expect_second_press else 1
    assert edges == [('mouse_left', True), ('mouse_left', False)] * expected_count
    snap = writer.review_snapshot()['without_drop']
    assert snap['presses'] == {'mouse_left': expected_count} and snap['ms'] == 210
    assert not writer.stats()['no_depletion_events']
    at(1.32)
    after = writer.review_snapshot()
    if expect_second_press:
        assert edges[-1] == ('w', True)
        assert after['active_reaction']['reason'] == 'no_depletion'
        assert len(writer.stats()['no_depletion_events']) == 1
    else:
        assert ('w', True) not in edges
        assert 'active_reaction' not in after
        assert not writer.stats()['no_depletion_events']
