"""A player's earlier traversal survives delayed verification without silently moving the cutoff."""
import pytest

from src.computer_use.fast_actor.learning.mission_evidence import MissionEvidence, TrackedObjective


def passage(i, credited=True):
    return dict(before=i-1, after=i, live=True, credited=credited, effect='crossed',
                evidence='new court', place='arcade', milestone='arrival', attribution='agent')


def demo(control, *, continued=False, partial=False):
    return dict(actions=[dict(control=control, continued=continued)], incomplete=partial)


def test_delayed_arrival_retains_an_earlier_demonstration_and_excludes_later_actions():
    facts = MissionEvidence(None)
    facts.observe(1, [], demo('s'), assisted=True)
    facts.observe(2, [], demo('s', continued=True), assisted=True)
    facts.observe(3, ['e'], None, assisted=False)
    facts.observe(4, ['w'], None, assisted=False)
    facts.observe(5, ['d'], demo('f'), assisted=True)
    facts.record(passage(4), None)
    example, = facts.snapshot().approaches
    assert example['last_interval'] == 'agent'
    path = example['preceding_observations']
    assert path[0]['player_presses'] == {'s': 1}
    assert path[1]['already_held'] == ('s',) and not path[1]['player_presses']
    assert path[-1]['view'] == 4 and path[-1]['actor'] == ('w',)
    facts.record(passage(5), None)
    second = facts.snapshot().approaches[-1]['preceding_observations']
    assert len(second) == 1 and second[0]['player_presses'] == {'f': 1}
    with pytest.raises(ValueError, match='increasing'):
        facts.observe(4, [], None, assisted=False)


def test_only_confirmed_crossings_and_no_old_approach_after_objective_change():
    facts = MissionEvidence(None)
    facts.observe(1, ['a'], demo('r', partial=True), assisted=True)
    facts.record(passage(1, False), None)
    assert not facts.snapshot().approaches
    facts.observe(2, [], None, assisted=False)
    facts.record(passage(2), None)
    assert facts.snapshot().approaches[0]['preceding_observations'][0]['partial']
    facts.observe(3, ['e'], None, assisted=False)
    facts.record(passage(3), TrackedObjective(title='next', step='leave', marker='flag'))
    assert not facts.snapshot().approaches
    facts.observe(4, ['d'], None, assisted=False)
    facts.record(passage(4), None)
    assert not facts.snapshot().approaches
