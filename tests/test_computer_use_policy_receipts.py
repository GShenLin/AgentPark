"""Requests, activation and actual dispatch remain distinct over a long co-play session."""
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.attempt import Attempt
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.realtime.policy_receipts import DispatchReceipt
from tests.test_computer_use_cooperation import shared_writer
from tests.test_computer_use_player_timeline import edge, sample


def test_command_approved_during_human_input_is_reported_as_withheld_and_never_as_pressed():
    writer, edges, tick, player = shared_writer()
    episode = Episode((224, 144), None, (), frozenset(), ['w', 'd'])
    writer.short = episode.short
    writer.partner.timeline.controls = frozenset(['w'])
    writer.partner.timeline.sample(sample(edge('w', 400), edge('w', 500, False), edge('w', 900)), 1020)
    writer.short.publish(1, None, captured_ms=120)
    player.add('w')
    tick(1.)
    state = writer.review_snapshot(1.010)
    assert state['policy_activation'] == dict(policy=1, source_view_ms=120, activated_ms=1000,
                                               player_presses_before_activation={'w': 2}, partial=False)
    assert 'policy_activation' not in writer.review_snapshot(1.015)
    assert edges == [('d', True)]
    writer.release()
    receipt = writer.short.receipts[1].report()
    assert receipt['dispatch']['withheld'] == {'w': 1}
    assert receipt['dispatch']['presses'] == {'d': 1}
    assert receipt['observed_controls'] == ['d']
    assert receipt['first_edge_ms'] == 1000


def test_receipts_outlive_edge_ring_and_report_keeps_plan_without_presses_separate():
    episode = Episode((224, 144), None, (), frozenset(), ['z', 'w', 'move_relative'])
    episode.short.publish(1, None, captured_ms=0)
    episode.short.receipts[1].activate(300, {'w'})
    episode.record(310, 1, 'z', True, 0, 0, None)
    episode.record(350, 1, 'z', False, 0, 0, None, transferred=True)
    episode.short.publish(2, None, captured_ms=355)
    episode.short.receipts[2].activate(400, set())
    for ms in range(401, 401+episode.edges.maxlen+10):
        episode.record(ms, 2, None, False, 1, 0, None)
    assert all(e.policy == 2 for e in episode.edges)
    episode.short.publish(3, None, captured_ms=9500)
    selections = [dict(decision=i, policy=p) for i, p in enumerate((1, 2, 3, None), 1)]
    first, next_, pending, passive = Attempt.report(NS(episode=episode, selections=selections), {})
    assert first['observed_controls'] == ['z'] and first['first_edge_ms'] == 310
    assert first['dispatch']['inherited'] == ('w',)
    assert first['dispatch']['transferred'] == {'z': 1}
    assert first['dispatch']['first_press_ms'] == {'z': 310}
    assert next_['observed_controls'] == ['move_relative'] and next_['first_edge_ms'] == 401
    assert next_['dispatch']['pointer_events'] == episode.edges.maxlen+10
    assert pending['dispatch']['activated_ms'] is None and not pending['observed_controls']
    assert passive['dispatch'] is None


def test_exact_cutoff_excludes_ambiguous_edges_and_disallows_reordered_receipts():
    receipt = DispatchReceipt(2, 150)
    with pytest.raises(ValueError, match='predates'):
        receipt.activate(120, set())
    receipt.activate(200, {'z'})
    with pytest.raises(ValueError, match='twice'):
        receipt.activate(400, set())
    actions = [dict(at_ms=t, control='a', continued=False) for t in (150, 155, 200)]
    data = dict(from_ms=150, through_ms=205, incomplete=False, actions=actions)
    context = receipt.activation_context(data)
    assert context['player_presses_before_activation'] == {'a': 1}
    assert context['already_held_by_actor'] == ('z',)
    assert receipt.activation_context(dict(data, through_ms=195))['partial']


def test_early_comparison_outlives_prompt_eviction_and_delayed_evidence_stays_separate():
    player = dict(source='player',actions=[dict(control='e',duration_ms=90)])
    selections = [dict(decision=i, policy=None, player_actions_before=player if i==2 else None)
                  for i in range(1,54)]
    def outcome(i):
        return dict(before=i-1, after=i, input_at=i, effect='view_only', evidence='view', credited=False)
    history = [outcome(i) for i in range(30,54)]
    early = dict(outcome(2), player_assisted=True, effect='crossed', evidence='new shore', credited=True)
    later = dict(outcome(4), before=2, input_at=3, effect='verified_action', evidence='open', credited=True)
    skipped = dict(outcome(6), before=4)
    report = Attempt.report(NS(selections=selections), dict(progress=dict(history=history),
                            reviews=[dict(comparison=c) for c in (early, later, skipped)]))
    assert report[0]['subsequent_credited'] and report[0]['subsequent_effect']=='crossed'
    assert report[0]['player_assisted_after'] and report[0]['player_actions_after']==player
    assert report[1]['delayed_result']['evidence']=='open' and report[1]['subsequent_effect'] is None
    assert report[2]['subsequent_effect'] is None and report[4]['subsequent_effect'] is None
    assert report[-2]['subsequent_effect']=='view_only' and report[-1]['subsequent_credited'] is None
