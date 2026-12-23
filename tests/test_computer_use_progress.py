from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

from src.computer_use.fast_actor.advisory import ParallelAdvisor
from src.computer_use.fast_actor.live import Decision
from src.computer_use.fast_actor.progress import EffectReview, ProgressLedger
from src.computer_use.realtime.drive import Drive
from src.runtime_cancellation import raise_if_cancel_requested
from tests.test_computer_use_actor_plans import game, run_actor
from tests.test_computer_use_live import live


def review(effect='crossed', place='arch', revisit=None, milestone='passed gate',
           goal_progress=None, affected_subject=None):
    if goal_progress is None:
        if effect in ('crossed', 'objective_changed', 'verified_action'):
            goal_progress = 'advances_goal'
        elif effect == 'uncertain':
            goal_progress = 'unclear'
        else:
            goal_progress = 'neutral'
    if affected_subject is None:
        if effect == 'crossed':
            affected_subject = 'route_or_stage'
        elif effect in ('objective_changed', 'verified_action'):
            affected_subject = 'goal_target'
        elif effect == 'uncertain':
            affected_subject = 'unclear'
        else:
            affected_subject = 'unrelated_or_view'
    return EffectReview(place=place, revisit=revisit, effect=effect,
                        goal_progress=goal_progress, affected_subject=affected_subject,
                        evidence='gate now behind player',
                        milestone=milestone, note='check the far side', limitation='')


def test_no_cutoff_still_verifies_actions_after_long_stagnation():
    now = 0.
    ledger = ProgressLedger(None, clock=lambda: now)
    observe(ledger, 1)
    now = 35.
    ledger.record(observe(ledger, 2, 'w'), review('obstructed', place='wall', milestone=''))
    assert not ledger.is_set() and ledger.unproductive == 1
    now = 3600.
    ledger.record(observe(ledger, 3, 'w'), review())
    assert ledger.report()['credited_count'] == 1
    assert ledger.report()['timeout_sec'] is None
    assert ledger.last_verified['index'] == 3


def test_maintenance_does_not_renew_the_inactivity_clock():
    now = 0.
    ledger = ProgressLedger(30, clock=lambda: now)
    observe(ledger, 1)
    now = 26.
    ledger.record(observe(ledger, 2, 'r'), review('maintenance', milestone='resources restored'))
    now = 30.
    assert ledger.is_set() and ledger.report()['credited_count'] == 0


def test_observed_limitations_are_local_evidence_and_not_action_restrictions():
    ledger = ProgressLedger(30)
    observe(ledger, 1)
    event = review(place='alley').model_copy(update=dict(limitation='operation unavailable here'))
    ledger.record(observe(ledger, 2, 'w'), event)
    assert ledger.report()['credited_count'] == 1
    for i in range(3, 8):
        ledger.record(observe(ledger, i, 'move_relative'), review('view_only', milestone=''))
    assert ledger.context()['earlier_limitations'] == [
        dict(view=2, place='alley', message='operation unavailable here')]
    ledger.record(observe(ledger, 8, 'e'), review('objective_changed', milestone='next stage'))
    assert 'earlier_limitations' not in ledger.context()
    ledger.record(observe(ledger, 9, 'e'), event)
    assert 'earlier_limitations' in ledger.context()
    ledger.observe('different', 10, ('scene', '', 'ten'), [], True)
    assert 'earlier_limitations' not in ledger.context()


def test_contextual_traversal_requires_visible_new_arrival_and_distinct_outcome():
    ledger = ProgressLedger(30)
    observe(ledger, 1)
    ledger.record(observe(ledger, 2, 'space'), review('uncertain', 'air', milestone=''))
    assert ledger.last_verified is None
    ledger.record(observe(ledger, 3, 'space'), review(place='lower landing', milestone='reached ground'))
    assert ledger.last_verified == dict(index=3, milestone='reached ground')
    ledger.record(observe(ledger, 4, 'e'), review(place='lower landing', milestone='same ground'))
    ledger.record(observe(ledger, 5, 'e'), review('verified_action', milestone=''))
    assert ledger.report()['credited_count'] == 1


def test_confirmed_results_survive_navigation_but_do_not_leak_to_new_scope():
    ledger = ProgressLedger(30)
    observe(ledger, 1)
    ledger.record(observe(ledger, 2, 'e'), review('verified_action', milestone='checkpoint lit'))
    for i in range(3, 30):
        ledger.record(observe(ledger, i), review(place=f'platform {i}', milestone=f'crossed {i}'))
    assert ledger.context()['last_verified']['index'] == 29
    assert ledger.context()['confirmed_results'] == [dict(index=2, milestone='checkpoint lit')]
    ledger.observe((1,), 30, ('view', 'image/jpeg', '30'), [], True)
    assert ledger.context()['confirmed_results'] == []
    assert ledger.context()['last_verified'] is None


def test_desktop_task_retains_early_confirmed_facts_and_the_original_reading():
    ledger = ProgressLedger(30)
    for index in range(1, 31):
        pair = ledger.observe((1,), index, ('view', 'image/jpeg', str(index)), ['click'], False)
        if pair:
            observed = review('verified_action', place='column', milestone=f'inspected row {index}')
            observed.evidence = f'row {index} shows {index * 9} entries'
            ledger.record(pair, observed)
    results = ledger.context()['confirmed_results']
    assert len(results) == 29
    assert results[0] == dict(index=2, milestone='inspected row 2', evidence='row 2 shows 18 entries')
    assert ledger.report()['confirmed_results'] == results
    ledger.observe((2,), 31, ('view', 'image/jpeg', '31'), [], False)
    assert not ledger.context()['confirmed_results']


def test_passive_playback_only_credits_a_distinct_visible_objective_change():
    ledger = ProgressLedger(30)
    observe(ledger, 1)
    for i, effect in enumerate(('crossed', 'verified_action', 'objective_changed', 'objective_changed'), 2):
        pair = ledger.observe((0,), i, ('view', 'image/jpeg', str(i)), [], True)
        ledger.record(pair, review(effect, milestone='chapter two'))
    ledger.record(observe(ledger, 6, 'move_relative'), review('objective_changed', milestone='pan'))
    assert ledger.report()['credited_count'] == 1
    assert ledger.context()['confirmed_results'] == [dict(index=4, milestone='chapter two')]


def observe(ledger, i, control='w', data=None):
    return ledger.observe((0,), i, ('view', 'image/jpeg', data or str(i)), [control], True)


def test_delayed_arrival_can_be_confirmed_by_a_camera_check_without_double_credit():
    ledger = ProgressLedger(30)
    observe(ledger, 1)
    launch = observe(ledger, 2, 'space')
    ledger.record(launch, review('uncertain', 'air', milestone=''))
    landing = observe(ledger, 3, 'move_relative')
    assert landing.before.index == 1 and landing.action.controls == ('space',)
    ledger.record(landing, review(place='dock'))
    assert ledger.history[-1]['credited'] and ledger.history[-1]['input_at'] == 2
    ledger.record(observe(ledger, 4, 'move_relative'), review(place='gate', milestone='gate'))
    assert ledger.report()['credited_count'] == 1


@pytest.mark.parametrize('effect,key,same', [
    ('crossed', 'move_relative', False), ('crossed', 'w', True),
    ('view_only', 'w', False), ('unchanged', 'w', False),
    ('obstructed', 'w', False), ('uncertain', 'mouse_left', False),
    ('verified_action', 'move_relative', False),
    ('verified_action', 'w', False),
])
def test_no_credit_for_attempts_and_rotation(effect, key, same):
    clock = [0]
    ledger = ProgressLedger(30, clock=lambda: clock[0])
    observe(ledger, 1)
    clock[0] = 11
    ledger.record(observe(ledger, 2, key, '1' if same else None), review(effect))
    clock[0] = 30
    assert ledger.is_set() and not ledger.last_verified


def test_measured_goal_does_not_count_self_recovery_or_credit_the_same_damage_twice():
    now = [0.]
    ledger = ProgressLedger(30, clock=lambda: now[0])
    observe(ledger, 1)
    def check(index, effect, label):
        pair = ledger.observe((0,), index, ('view', 'image/jpeg', str(index)), ['a', 'q'], True, measuring=True)
        ledger.record(pair, review(effect, place=label, milestone=label))
    now[0] = 6.
    ledger.record_depletion(dict(before=1., after=.91))
    now[0] = 12.
    check(2, 'verified_action', 'damage')
    check(3, 'verified_action', 'resource recovered')
    check(4, 'crossed', 're-entered')
    assert ledger.report()['credited_count'] == 1
    assert ledger.report()['seconds_since_progress'] == 6.
    check(5, 'objective_changed', 'next phase')
    assert ledger.report()['credited_count'] == 2 and ledger.last_progress == 12.


def test_revisit_and_late_results_cannot_renew_deadline():
    now = [0]
    ledger = ProgressLedger(30, clock=lambda: now[0])
    observe(ledger, 1)
    now[0] = 18
    pair = observe(ledger, 2)
    now[0] = 22
    ledger.record(pair, review())
    assert ledger.last_progress == 18 and ledger.last_verified['index'] == 2
    now[0] = 37
    ledger.record(observe(ledger, 3), review(milestone='same gate new angle'))
    ledger.record(observe(ledger, 4), review(place='other side', revisit=2, milestone='gate again'))
    ledger.record(observe(ledger, 5), review(place='river'))
    assert ledger.unproductive == 3 and not ledger.is_set()
    late = observe(ledger, 6)
    now[0] = 48
    ledger.record(late, review(place='bridge', milestone='crossed bridge'))
    assert ledger.is_set() and ledger.report()['credited_count'] == 1


def test_delayed_result_is_attributed_once_and_never_across_another_input():
    ledger = ProgressLedger(30)
    observe(ledger, 1)
    first = observe(ledger, 2, 'e')
    delayed = ledger.observe((0,), 3, ('view', 'image/jpeg', '3'), [], True)
    assert [i[0] for i in ledger.frames(delayed)] == ['BEFORE #1', 'Immediate response #2', 'AFTER #3']
    ledger.record(first, review('uncertain'))
    ledger.record(delayed, review('verified_action', milestone='required clue revealed'))
    assert ledger.history[-1]['input_at'] == 2 and ledger.last_verified['index'] == 3
    unrelated = ledger.observe((0,), 4, ('view', 'image/jpeg', '4'), [], True)
    ledger.record(unrelated, review('verified_action', milestone='still talking'))
    observe(ledger, 5, 'e')
    assert observe(ledger, 6, 'w').delayed is None
    assert ledger.report()['credited_count'] == 1


def test_delayed_observation_cannot_credit_already_verified_action_twice():
    ledger = ProgressLedger(30)
    observe(ledger, 1)
    first = observe(ledger, 2, 'e')
    delayed = ledger.observe((0,), 3, ('view', 'image/jpeg', '3'), [], True)
    ledger.record(first, review('verified_action'))
    ledger.record(delayed, review('objective_changed', milestone='same action, later text'))
    assert ledger.report()['credited_count'] == 1


def test_independent_review_has_before_after_and_updates_next_prompt():
    calls = []
    def verify(**kw):
        calls.append(kw)
        return review()
    ledger = ProgressLedger(30)
    advisor = ParallelAdvisor(SimpleNamespace(verify_effect=verify, close=lambda: None),
                              share_image=True, progress=ledger)
    def tick(i, controls=()):
        return advisor.consult(scope=(1,), goal='cross', steering=[], trace=[], live=True, controls=controls,
                               images=[('view', 'image/jpeg', str(i))], cancel=Event())
    assert not tick(1)
    tick(2, ('w',))
    deadline = monotonic() + 2
    while advisor._active and monotonic() < deadline:
        sleep(.002)
    assert [image[0] for image in calls[0]['images']] == ['BEFORE movement #1', 'AFTER #2']
    prompt = tick(3)
    assert 'passed gate' in prompt and 'check the far side' in prompt
    assert advisor.close()['progress']['credited_count'] == 1


def test_visiting_an_old_view_under_a_different_name_records_the_route_without_credit():
    ledger = ProgressLedger(30)
    observe(ledger, 1)
    ledger.record(observe(ledger, 2), review())
    ledger.record(observe(ledger, 3, 's', '1'), review(place='unrecognized', milestone='returned'))
    assert ledger.history[-1]['to_node'] == 1
    assert not ledger.history[-1]['credited']
    ledger.record(observe(ledger, 4), review('obstructed', place='entrance', revisit=1))
    assert ledger.context()['unverified_exits'][-1]['controls'] == ('w',)
    assert ledger.report()['credited_count'] == 1


def test_verified_desktop_result_and_scope_change():
    ledger = ProgressLedger(30)
    first = ('window', 'image/jpeg', 'one')
    second = ('window', 'image/jpeg', 'two')
    ledger.observe((0, 2), 1, first, (), False)
    pair = ledger.observe((0, 2), 2, second, ('click',), False)
    ledger.record(pair, review('verified_action', place='editor', milestone='saved'))
    assert ledger.last_verified['milestone'] == 'saved'
    assert ledger.observe((1, 3), 3, second, (), False) is None
    assert not ledger.history and not ledger.places


def test_only_the_named_return_can_earn_one_crossing_and_needs_travel():
    ledger = ProgressLedger(30, prior_landmarks=('hall', 'pond'), return_landmark='pond')
    assert ledger.context()['return_landmark'] == 'pond'
    observe(ledger, 1)
    ledger.record(observe(ledger, 2), review(place='hall', revisit=-1))
    ledger.record(observe(ledger, 3, 'v'), review(place='water', revisit=-2))
    assert not ledger.last_verified
    ledger.record(observe(ledger, 4), review(place='hall', revisit=-1))
    ledger.record(observe(ledger, 5), review(place='water', revisit=-2, milestone='back at pond'))
    assert ledger.report()['returned'] and ledger.last_verified['index'] == 5
    assert ledger.history[-1]['return_landmark'] == 'pond'
    assert 'return_landmark' not in ledger.context()
    ledger.record(observe(ledger, 6), review(place='hall', revisit=-1))
    ledger.record(observe(ledger, 7), review(place='shore', revisit=-2, milestone='back again'))
    assert ledger.report()['credited_count'] == 1


def test_return_rejects_unlisted_destination_before_opening_a_session():
    from src.computer_use.contracts import ComputerUseError
    from src.computer_use.fast_actor.runtime import create_advisor

    with pytest.raises(ComputerUseError, match='return_landmark'):
        create_advisor(None, None, 'off', prior_landmarks=['one'], return_landmark='other')


def test_prior_landmarks_prevent_backtracking_credit_but_allow_new_outcomes():
    ledger = ProgressLedger(30, prior_landmarks=('hall', 'pond'))
    observe(ledger, 1)
    ledger.record(observe(ledger, 2), review(place='hall'))
    assert ledger.history[-1]['to_node'] == -1 and not ledger.last_verified
    ledger.record(observe(ledger, 3), review(place='water', revisit=-2))
    assert ledger.history[-1]['to_node'] == -2 and not ledger.last_verified
    ledger.record(observe(ledger, 4, 'e'), review('objective_changed', place='pond', milestone='unlocked'))
    assert ledger.report()['credited_count'] == 1


@pytest.mark.parametrize('control,expected', [('press_key', True), ('click', True), ('move', False)])
def test_verified_arrival_after_ui_travel(control, expected):
    ledger = ProgressLedger(30)
    ledger.observe((1,), 1, ('view', 'image/jpeg', 'confirm'), (), False)
    pair = ledger.observe((1,), 2, ('view', 'image/jpeg', 'arrived'), (control,), False)
    ledger.record(pair, review('crossed', place='pier', milestone='arrived at pier'))
    assert ledger.history[-1]['credited'] is expected


def test_watchdog_releases_held_input_during_inference(game):
    service, device = game
    class Client:
        def decide_live(self, *, cancel, **kw):
            if not device.events:
                return Decision(kind='drive', summary='go', drive=Drive(view='pan', keys=['w']))
            while not cancel.is_set():
                sleep(.005)
            raise_if_cancel_requested(cancel)
    chooser = SimpleNamespace(verify_effect=lambda **kw: review('unchanged'), close=lambda: None)
    advisor = ParallelAdvisor(chooser, share_image=True, progress=ProgressLedger(1))
    result = run_actor(service, Client(), gameplay=live(service, controls=['w']), advisor=advisor)
    stats = advisor.close()
    assert result.status == 'stalled' and result.interrupt_reason == 'no_progress', result
    assert result.elapsed_ms < 2000 and stats['progress']['expired']
    assert device.events == [('w', True), ('w', False)]
