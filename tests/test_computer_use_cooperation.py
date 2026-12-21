"""Contended control and physical player assistance during a continuous task."""
from types import SimpleNamespace
import pytest

from src.computer_use.contracts import ComputerUseError, ControlBusy
from src.computer_use.fast_actor.learning.bindings import ControlMemory
from src.computer_use.fast_actor.progress import ProgressLedger
from src.computer_use.realtime.cooperation import CooperativePlay
from src.computer_use.realtime.drive import Drive
from tests.test_computer_use_binding_memory import fact
from tests.test_computer_use_live_cadence import scheduler_fixture
from tests.test_computer_use_progress import review


def shared_writer():
    writer, edges, tick = scheduler_fixture()
    player = set()
    writer.inputs.player = SimpleNamespace(shared_state=lambda: (0, frozenset(player)))
    writer.inputs.relinquish = lambda held: None
    writer.device.relinquish_reflex = lambda key: None
    writer.partner = CooperativePlay(writer.inputs)
    writer.pending = 1, Drive(view='pan', keys=['w', 'd'], keys_ms=500)
    return writer, edges, tick, player


def test_player_held_during_first_tick_does_not_abort_or_duplicate():
    writer, edges, tick, player = shared_writer()
    player.add('w')
    tick(1.)
    assert writer.stop_reason is None and edges == [('d', True)]
    assert writer.review_snapshot()['player_assisted']
    player.clear()
    tick(1.2)
    assert edges == [('d', True)]
    tick(1.55)
    writer.pending = 2, Drive(view='pan', keys=['w'], keys_ms=200)
    tick(1.6, generation=2)
    writer.release()
    assert edges[-2:] == [('w', True), ('w', False)]
    assert writer.stats()['cooperation']['yielded'] == {'w': 1}


def test_human_press_during_synthetic_hold_never_generates_a_false_release():
    writer, edges, tick, player = shared_writer()
    tick(1.)
    assert writer.down == {'w', 'd'}
    player.add('w')
    tick(1.1)
    assert writer.down == {'d'} and ('w', False) not in edges
    writer.release()
    assert not writer.held and ('w', False) not in edges
    assert writer.stats()['cooperation']['transferred'] == {'w': 1}
    report = writer.review_snapshot()['actor_actions']
    assert report['source'] == 'agent' and report['transferred_to_player_ms'] == [['w', 1100]]
    assert ['w', 1000, 100, False, False] in report['actions']


def test_overlapping_reflex_is_explicitly_yielded_not_dispatched():
    from src.computer_use.realtime.action_space import ActionChunk
    writer, edges, tick, player = shared_writer()
    player.add('w')
    tick(1.)
    event = dict(presses={})
    chunk = ActionChunk.model_validate(dict(steps=[dict(control='w', at_ms=0, duration_ms=120)]))
    assert writer.chunks.trigger_reflex(chunk, 'confirmed_loss', 1.01, cooldown_ms=0, event=event)
    tick(1.02)
    assert event['yielded'] == {'w': 'player_overlap'} and not event['presses']
    assert ('w', True) not in edges


def test_known_opposing_controls_yield_only_their_own_axis():
    writer, edges, tick, player = shared_writer()
    player.add('a')
    tick(1.)
    assert edges == [('w', True)]
    writer.release()


@pytest.mark.parametrize('late', [True, False])
def test_race_or_unknown_occupant_yields_safely_without_replay(late):
    writer, edges, tick, _ = shared_writer()
    if late:
        original = writer.device.reflex_edge
        def send(key, down):
            if key == 'w':
                raise ControlBusy('Physical key down after preflight.')
            original(key, down)
        writer.device.reflex_edge = send
    else:
        writer.device.verify_reflex = lambda key, *args: key != 'w'
    tick(1.)
    tick(1.08)
    writer.release()
    assert edges == [('d', True), ('d', False)] and not writer.stop_reason


def test_preflight_focus_errors_still_stop_and_normal_mode_still_requires_exclusive_control():
    writer, edges, tick, _ = shared_writer()
    def lost(*args):
        raise ComputerUseError('focus changed')
    writer.device.verify_reflex = lost
    with pytest.raises(ComputerUseError, match='focus changed'):
        tick(1.)
    assert not edges
    writer, edges, tick = scheduler_fixture()
    writer.device.verify_reflex = lambda *args: False
    writer.pending = 1, Drive(view='pan', keys=['w'])
    tick(1.)
    assert writer.stop_reason == 'control_conflict' and not edges


def test_mixed_player_effect_cannot_create_false_semantic_binding():
    ledger = ProgressLedger(None)
    memory = ControlMemory('demo', None)
    ledger.observe('arena', 1, ('screen', '', '1'), (), True)
    pair = ledger.observe('arena', 2, ('screen', '', '2'), ['z'], True, player_assisted=True)
    ledger.record(pair, review())
    memory.record(pair, [fact()], effect='crossed')
    assert ledger.history[-1]['player_assisted']
    assert memory.updates[-1]['reason'] == 'mixed_player_input'
    assert not memory.entries


def test_capture_cutoff_attributes_later_keys_and_camera_counts_to_the_next_view():
    writer, edges, tick, _ = shared_writer()
    tick(1.)
    writer.partner.actor.record(1002, None, False, dx=31, dy=-18)
    writer.partner.actor.record(1020, None, False, dx=10, dy=7)
    # Even if the writer has completed sending the actions by review time, a past screenshot
    # cannot show their result. The current holds remain known independently.
    before = writer.review_snapshot(.990)
    assert not before['dispatched'] and before['relative_counts'] == (0, 0)
    assert 'actor_actions' not in before and 'movement_ms' not in before
    observed = writer.review_snapshot(1.010)
    assert observed['dispatched'] == ['d', 'move_relative', 'w']
    assert observed['relative_counts'] == (31, -18)
    assert sorted(observed['movement_ms']) == [('d', 0, 10), ('w', 0, 10)]
    assert observed['actor_actions']['actions'][0][-1]
    later = writer.review_snapshot(1.040)
    assert later['relative_counts'] == (10, 7)
    assert later['actor_actions']['actions'][0][-2:] == [True, True]
    writer.release()


def test_withheld_press_appears_once_in_the_correct_view_and_is_not_dispatched():
    writer, edges, tick, player = shared_writer()
    player.add('w')
    tick(1.)
    assert 'withheld' not in writer.review_snapshot(.995)
    first = writer.review_snapshot(1.010)
    assert first['withheld']['events'] == [(1000, 'w', 'player_overlap')]
    assert first['dispatched'] == ['d']
    tick(1.1)
    assert 'withheld' not in writer.review_snapshot(1.150)
    assert edges == [('d', True)]
    writer.release()
