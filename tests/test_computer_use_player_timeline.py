"""The verified control journal is read once and both roles survive review and learning."""
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from src.computer_use.action_inputs import ActionInputs
from src.computer_use.fast_actor.learning.bindings import ControlMemory
from src.computer_use.fast_actor.learning.recording import Clip, Edge
from src.computer_use.fast_actor.learning.review import input_windows, timeline, timing
from src.computer_use.fast_actor.live_observation import ObservationHistory
from src.computer_use.fast_actor.progress import ProgressLedger
from src.computer_use.realtime.cooperation import CooperativePlay
from src.computer_use.realtime.player_evidence import PlayerTimeline
from tests.test_computer_use_binding_memory import fact
from tests.test_computer_use_progress import review


def edge(key, ms, down=True, source='player'):
    return dict(control=key, at_ms=ms, down=down, source=source)


def sample(*events):
    return dict(events=list(events), held=[], available=True)


def test_one_verified_sample_serves_original_journal_and_cooperative_actor(monkeypatch):
    inputs = ActionInputs(dict(id=9), None)
    data = sample(edge('w', 5), edge('w', 90, False))
    inputs.player = NS(snapshot=lambda origin, cutoff: (cutoff(), data)[1],
                       shared_state=lambda: (2, frozenset()))
    partner = CooperativePlay(inputs, ['w'])
    monkeypatch.setattr('src.computer_use.action_inputs.time.perf_counter', lambda: inputs.origin+.100)
    _, controls = inputs.snapshot(live=True)
    assert controls['events'] == data['events']
    first = partner.review(50)
    assert first['player_assisted']
    assert first['player_actions']['actions'] == [
        dict(control='w', at_ms=5, duration_ms=45, continued=False, held=True)]
    following = partner.review(140)['player_actions']
    assert following['through_ms'] == 100 and following['frame_ms'] == 140
    assert following['actions'] == [dict(control='w', at_ms=51, duration_ms=39, held=False, continued=True)]
    inputs.player_trace.sample(sample(edge('w', 117)), 150)
    assert partner.review(180)['player_actions']['actions'][0]['at_ms'] == 117
    history = ObservationHistory(NS(live_image=lambda frame: ('view', '', 'screen')))
    frame = NS(seq=1, captured=1.)
    state = dict(first, dispatched=['r'], relative_counts=[0, 0])
    history.observe(frame, state, None, [])
    prompt = history.describe(frame, state, [])
    assert '"source":"player"' in prompt and '["w",5,45,false,true]' in prompt and "['r']" in prompt


def test_no_future_edges_or_unauthorized_controls_are_reported():
    journal = PlayerTimeline(['w', 'move_relative'])
    journal.sample(sample(edge('w', 3, source='agent'), edge('w', 8), edge('mouse_move', 10),
                          edge('w', 20, False), edge('r', 90)), 100)
    window = journal.window(0, 15)
    assert len(window['actions']) == 1
    assert window['actions'][0]['held'] and window['actions'][0]['duration_ms'] == 7
    assert window['pointer_motion_ms'] == [10, 10]
    assert not window['incomplete']
    assert 'r' not in [a['control'] for a in journal.window(0, 100)['actions']]
    assert journal.window(0, 100)['incomplete']
    journal.sample(dict(available=False), 120)
    assert journal.window(101, 120)['incomplete']


def test_incident_uses_coincident_player_evidence_and_excludes_previous_incidents():
    journal = PlayerTimeline(['w', 'e'])
    journal.sample(sample(edge('e', 5), edge('e', 20, False), edge('w', 30), edge('w', 65, False)), 100)
    samples = tuple(NS(frame=i, ms=ms, policy=2, level=None, loss=None, jpeg=b'jpeg', segment=1,
                       resources=(), subjects=(), motion=NS(groups=[])) for i, ms in enumerate((0, 20, 41, 90)))
    clip = Clip(samples, (), (), (), journal.window(0, 90))
    _, payload, _ = timeline(clip.after(1))
    assert payload['player_actions']['actions'] == [['w', 41, 24, True, False]]
    assert not payload['inputs']


def test_transfer_and_loss_timing_keep_distinct_sources_and_only_count_real_presses():
    from tests.test_computer_use_temporal_objects import fixture
    episode = fixture()
    clip = episode.clip()
    ms = clip.losses[0].at_ms
    journal = PlayerTimeline(['w', 'mouse_right'])
    journal.sample(sample(edge('w', ms-95), edge('w', ms+180, False), edge('mouse_right', ms+210)), ms+700)
    clip = replace(clip, inputs=(Edge(ms-200, 1, 'w', True, 0, 0),
                                 Edge(ms-80, 1, 'w', False, 0, 0, transferred=True),
                                 Edge(ms+95, 1, 'e', True, 0, 0)), player_actions=journal.window(0, ms+700))
    assert input_windows(clip)[0]['end_reason'] == 'transferred_to_player'
    row = timing(clip)[0]
    assert row['held'] == [] and row['next_press'] == 'e' and row['delay_ms'] == 95
    assert row['player'] == dict(held=['w'], next_press='mouse_right', delay_ms=210, incomplete=False)


def test_shared_combat_evidence_is_not_misclassified_as_an_unaided_reflex_failure():
    from src.computer_use.fast_actor.learning.field_trials import Candidate
    from src.computer_use.fast_actor.learning.replay import induce
    from tests.test_computer_use_temporal_objects import SPEC, fixture
    train = fixture().clip()
    rule, score = induce(SPEC, train, 1)
    candidate = Candidate(rule, score, 'training', validated=1)
    clip = fixture(rules=(rule,), x=140).clip()
    hit = clip.predictions[0]
    journal = PlayerTimeline(['w'])
    journal.sample(sample(edge('w', hit.at_ms-10), edge('w', hit.at_ms+100, False)), clip.samples[-1].ms)
    clip = replace(clip, inputs=(Edge(hit.at_ms+50, 1, 'r', True, 0, 0, hit.frame),),
                   trials=(dict(frame=hit.frame, rule=1, state='finished'),),
                   player_actions=journal.window(0, clip.samples[-1].ms))
    result = candidate.check(clip, 'field')
    assert result['effects'][0]['result'] == 'loss_after_press'
    assert result['effects'][0]['shared_or_incomplete'] and not candidate.failed
    assert candidate.check(replace(clip, player_actions=None), 'solo')['suspended'] == 'review_response_timing'


def test_dense_presses_are_preserved_and_omissions_are_explicit():
    partner = CooperativePlay(NS(player=NS(shared_state=lambda: (100, frozenset()))), ['w'])
    events = [e for i in range(60) for e in (edge('w', i*100), edge('w', i*100+50, False))]
    partner.timeline.sample(sample(*events), 6000)
    actions = partner.review(6000)['player_actions']
    assert len(actions['actions']) == 60 and not actions['incomplete'] and actions['omitted'] == 0
    shorter = partner.timeline.window(0, 6000, limit=30)
    assert shorter['incomplete'] and shorter['omitted'] == 30 and shorter['actions'][0]['at_ms'] == 3000


@pytest.mark.parametrize('state', ['solo', 'overlap', 'motion', 'stale', 'truncated', 'unchanged'])
def test_only_isolated_complete_demonstration_can_teach_a_control(state):
    journal = PlayerTimeline(['w', 'move_relative'])
    events = [edge('w', 20)]
    if state == 'motion':
        events.append(edge('mouse_move', 50))
    events.append(edge('w', 89, False))
    journal.sample(sample(*events), 100)
    demo = journal.window(40 if state == 'stale' else 0, 100)
    demo['incomplete'] = state == 'truncated'
    ledger = ProgressLedger(None)
    memory = ControlMemory('demo', None)
    ledger.observe('game', 1, ('frame', '', '1'), (), True)
    pair = ledger.observe('game', 2, ('frame', '', '1' if state == 'unchanged' else '2'),
                          ['r'] if state == 'overlap' else (), True, player_actions=demo)
    ledger.record(pair, review())
    memory.record(pair, [fact(key='w')], effect='crossed')
    event = ledger.history[-1]
    assert event['attribution'] == ('mixed' if state == 'overlap' else 'player')
    assert bool(memory.entries) == (state == 'solo')
    if state == 'solo':
        assert memory.updates[-1]['source'] == 'player' and event['credited']
        assert not event['controls']
