from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from src.computer_use.fast_actor.learning.bindings import ControlMemory, Finding
from src.computer_use.fast_actor.live import Decision
from src.computer_use.fast_actor.live_memory import LiveMemory
from src.computer_use.realtime.directions import Directions
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch, resolve_wanted_controls


def pair(*keys, changed=True, delayed=False):
    return SimpleNamespace(before=SimpleNamespace(image=('b', '', '1')),
                           after=SimpleNamespace(image=('a', '', '2' if changed else '1'), index=3),
                           action=SimpleNamespace(controls=keys), delayed=delayed, player_assisted=False)


def fact(key='z', basis='observed', context='play', meaning='avance', direction='forward'):
    return Finding(control=key, context=context, gesture='hold', meaning=meaning,
                   basis=basis, direction=direction, evidence='After the isolated probe the avatar advanced.')


def test_learning_retains_only_semantic_evidence_per_application_and_input_scope(tmp_path):
    app = dict(app='process:viewer', title='Sample One', class_name='Play')
    cache = LiveMemory()
    first = cache.bindings(app, tmp_path)
    first.record(pair('z'), [fact()], effect='view_only')
    first.record(pair('z'), [fact(context='menu', direction=None, meaning='next tab')], effect='view_only')
    first.record(pair('z'), [fact(basis='denied', direction=None, meaning='unavailable here')], effect='view_only')
    first.save()
    second = LiveMemory().bindings(app, tmp_path)
    assert second.directions(['z']) == Directions(forward='z')
    assert len(first.context(['z'])) == 3 and len(second.context(['z'])) == 2
    assert not second.context(['a']) and not second.directions(['a']).keys
    assert not cache.bindings(dict(app, title='Sample Two'), tmp_path).entries
    assert not cache.bindings(dict(app, app='process:other'), tmp_path).entries
    assert not LiveMemory().bindings(app, tmp_path/'other_profile').entries
    assert not any(ext in second.path.read_text(encoding='utf-8') for ext in ('image', 'jpeg', 'script'))


@pytest.mark.parametrize('source', [pair(), pair('z', 'w'), pair('w'), pair('z', changed=False), pair('z', delayed=True)])
def test_not_an_isolated_effect(source):
    memory = ControlMemory('test', None)
    memory.record(source, [fact()], effect='view_only')
    assert not memory.context(['z'])
    assert memory.updates[-1]['reason'] == 'no_isolated_visual_effect'


def test_disagreement_with_a_label_is_explicit_no_movement_is_inferred():
    memory = ControlMemory('test', None)
    memory.record(pair(), [fact(basis='label')], effect='view_only')
    memory.record(pair('z'), [fact(direction='left', meaning='side step')], effect='view_only')
    assert memory.directions(['z']) == Directions()
    assert len(memory.context(['z'])) == 2
    with pytest.raises(ValidationError):
        Finding.model_validate(dict(fact().model_dump(), execute='x'))


def test_nonstandard_layout_drives_validation_and_does_not_inject_unsolicited_wasd():
    directions = Directions(forward='z', backward='s', left='q', right='d')
    payload = dict(kind='drive', summary='reversible test', drive=dict(keys=['z', 's'], view='pan'))
    with pytest.raises(ValidationError):
        Decision.model_validate(payload, context=dict(directions=directions))
    payload['drive']['keys'] = ['w', 's']
    Decision.model_validate(payload, context=dict(directions=directions))
    match = DriveMatch(1., 1, 1, 1., 1., 1, .2, stuck=True)
    for keys in (['w'], ['z']):
        actual, _ = resolve_wanted_controls(
            Drive(view='pan', keys=keys), button=None, chunk_controls=set(), suppress_move=False,
            found=False, is_reflex_chunk=False, down=set(), scope_controls=['w', 'z', 'a', 'd', 'q'],
            yaw_since_move=0., facing_align_until=0., next_press=0., release_at=0., now=1.,
            match=match, directions=directions, automatic_steps=False)
        assert actual == keys


def test_conditional_actions_never_overwrite_a_different_tool_or_define_global_movement(tmp_path):
    from src.computer_use.fast_actor.learning.bindings import Discovery
    memory = ControlMemory('test', tmp_path)
    base = fact(basis='label').model_dump()
    with pytest.raises(ValidationError):
        Discovery.model_validate({k: v for k, v in base.items() if k != 'requires'})
    for name, meaning in [('vehicle', 'accelerate'), ('drone', 'lift')]:
        binding = Discovery.model_validate(dict(base, requires=name, meaning=meaning))
        memory.record(pair(), [binding], effect='view_only')
    assert not memory.directions(['z']).keys
    memory.save()
    restored = ControlMemory('test', tmp_path)
    assert restored.digest(['z']) == [['play', ['z'], 'hold', 'accelerate', 'label', 'vehicle'],
                                      ['play', ['z'], 'hold', 'lift', 'label', 'drone']]
    assert not restored.digest(['w'])


def test_offer_and_restriction_are_scoped_ui_history_never_activation_or_progress():
    from src.computer_use.fast_actor.learning.mission_evidence import Availability, MissionEvidence
    memory = MissionEvidence(None)
    def record(frame, visible=None):
        memory.record(dict(place='gate', after=frame, evidence='test', credited=False, effect='view_only'),
                      None, availability=visible)
    record(1, Availability(subject='lens', state='offered', indicator='Equip lens?'))
    record(2)
    evidence = memory.snapshot()
    assert not evidence.revision and evidence.availability[0]['state'] == 'offered'
    assert evidence.availability[0]['observed_at'] == 1
    record(3, Availability(subject='lens', state='active', indicator='Equipped: lens'))
    assert memory.snapshot().availability[0]['state'] == 'active'
    record(4, Availability(subject='lens', state='unavailable', indicator='Lens disabled in this area'))
    assert len(memory.snapshot().availability) == 1
    assert memory.snapshot().availability[0]['state'] == 'unavailable'
    assert not MissionEvidence(None).snapshot().availability
