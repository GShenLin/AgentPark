"""Exercise real scheduling and edge dispatch against a virtual device and clock."""
from src.computer_use.realtime.action_space import CombatReflex
from src.computer_use.realtime.drive import Drive
from src.computer_use.realtime.gauge import GaugeReading
from src.computer_use.realtime.move_clock import Forecast, GuardPlan, Move
from src.computer_use.realtime.short_horizon import ShortHorizon
from tests.test_computer_use_live_cadence import REGION, RULES, scheduler_fixture


ENTRY = GaugeReading(1., True, 27.8)
LOSS = GaugeReading(0., True, 27.8, lost=True)


def armed_writer():
    writer, edges, tick = scheduler_fixture()
    writer.scope.controls.append('mouse_right')
    writer.short = ShortHorizon(frozenset(), writer.scope.controls, lambda *args: None)
    writer.short.publish(3, None, guard=GuardPlan(control='mouse_right', hold_ms=120,
                                                earliest_ms=180, latest_ms=90))
    return writer, edges, tick


def approach(repeat=False):
    return Drive(view='pan', keys=['w'], cues=RULES, on_gauge=dict(
        region=REGION, release_on_loss_ms=400, action=dict(
            steps=[dict(control='mouse_left', duration_ms=8000)], repeat=repeat)))


def schedule_guard(writer):
    forecast = Forecast(3, 42995, 42995, 43836, .8, 1., False)
    move = Move.model_construct(number=3, name='arc', prefixes=[])
    writer.short.offer_contact(forecast, move, 3, 42.995, writer.control_epoch)
    return writer.short.appointment.due


def test_local_responses_during_slow_review_after_loss():
    # Reproduce the 33.822..44.692 review gap, with explicit synthetic cue and guard permissions.
    writer, edges, tick = armed_writer()
    epoch = writer.control_epoch
    writer.pending = 3, approach()
    tick(27.7, generation=3)
    tick(27.8, generation=3, gauge=ENTRY)
    assert writer.down == {'mouse_left'}
    writer.review_snapshot()
    review = writer.visual.review
    tick(33.405, generation=3, gauge=ENTRY)
    tick(33.822, generation=3, gauge=LOSS)
    assert not writer.down and not writer.chunks.base
    assert writer.visual.urgent and not writer.awaiting_feedback_frame(33.822)
    assert writer.state_snapshot()['visual_events'][-1]['effect'] == 'end_gauge_action'
    tick(42.560, cue=0, generation=3, gauge=LOSS)
    assert writer.down == {'a'}
    tick(42.995, generation=3, gauge=LOSS)
    due = schedule_guard(writer)
    tick(due + .001, generation=3, gauge=LOSS)
    assert writer.down == {'mouse_right'}
    tick(due + .15, generation=3, gauge=LOSS)
    assert not writer.down and edges.count(('mouse_right', True)) == 1
    assert writer.control_epoch is epoch and not epoch.is_set()
    assert writer.visual.review is review and not review.is_set()
    assert writer.interrupts == 0 and len(writer.chunks.gauge_losses) == 1
    writer.pending = 4, Drive(view='pan', keys=['d'])
    tick(44.692, generation=4)
    assert writer.down == {'d'}
    writer.release()
    assert epoch.is_set() and not writer.down


def test_coincident_cue_survives_loss_and_unrelated_reflex_survives_entry():
    writer, _, tick = scheduler_fixture()
    writer.pending = 1, approach()
    tick(27.79, cue=0)
    tick(27.8, gauge=ENTRY)
    assert writer.down == {'a'}
    tick(28.2, gauge=ENTRY)
    assert writer.down == {'mouse_left'}
    tick(33.822, gauge=LOSS, cue=1)
    assert writer.down == {'d'} and writer.chunks.reflex
    assert not writer.chunks.base and not writer.interrupts


def test_same_frame_entry_and_cue_do_not_drop_either_request():
    writer, _, tick = scheduler_fixture()
    writer.pending = 1, approach()
    tick(27.8, gauge=ENTRY, cue=0)
    assert writer.down == {'a'} and writer.chunks.base.reason == 'gauge'
    tick(28.2, gauge=ENTRY)
    assert writer.down == {'mouse_left'} and not writer.control_epoch.is_set()


def test_same_loop_renewal_is_owned_by_new_policy():
    writer, edges, tick = scheduler_fixture()
    drive = approach(repeat=True)
    writer.pending = 1, drive
    tick(27.8, gauge=ENTRY)
    base = writer.chunks.base
    writer.pending = 2, Drive(view='pan', keys=[], chunk=drive.on_gauge.action)
    tick(30., generation=2, gauge=ENTRY)
    tick(33.822, generation=2, gauge=LOSS)
    assert writer.chunks.base is base and base.generation == 2
    assert writer.chunks.gauge_losses[-1]['effect'] == 'notice'
    assert edges == [('mouse_left', True)]


def test_explicit_hit_release_only_ends_primary_button():
    writer, _, tick = scheduler_fixture()
    writer.reactions.config = CombatReflex(on_hit='release')
    writer.pending = 1, Drive(view='pan', keys=['w'], button='mouse_left', cues=RULES)
    tick(1.)
    assert writer.down == {'w', 'mouse_left'}
    tick(1.01, status_revision=1)
    tick(2., status_revision=1)
    assert writer.down == {'w'} and not writer.interrupts
    tick(2.1, status_revision=1, cue=0)
    assert 'a' in writer.down
    assert writer.visual.history[-1]['effect'] == 'end_button'


def test_tracking_can_resume_and_camera_fault_leaves_other_inputs_running():
    writer, edges, tick = scheduler_fixture()
    turns = []
    writer.device.relative = lambda dx, dy: turns.append(dx)
    writer.pending = 1, Drive(view='track', keys=['w', 'a'], target=REGION, button='mouse_left')
    tick(1., offset=0.)
    tick(1.01, offset=0.)
    tick(1.1)
    tick(1.55)
    assert writer.down == {'a'} and writer.searching
    tick(4.1)
    assert not writer.searching
    tick(4.2, offset=0.)
    assert 'w' in writer.down and ('a', False) not in edges
    assert writer.visual.history[-1]['kind'] == 'reacquired'
    writer.camera.sent = lambda *args: True
    tick(4.3, offset=.55)
    assert writer.aim_disabled and writer.visual.history[-1]['kind'] == 'tracking_diverged'
    count = len(turns)
    tick(4.4, offset=.55)
    assert count == len(turns) and {'w', 'a'} <= writer.down
    assert not writer.interrupts and not writer.control_epoch.is_set()


def test_local_guard_without_locomotion_still_requires_active_generation():
    writer, edges, tick = armed_writer()
    due = schedule_guard(writer)
    tick(due, generation=3)
    assert not edges
    writer.generation = 3
    tick(due + .001, generation=3)
    tick(due + .15, generation=3)
    assert edges == [('mouse_right', True), ('mouse_right', False)]
