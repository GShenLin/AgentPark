import re
from types import SimpleNamespace

import pytest

from src.computer_use.fast_actor.learning.input_audit import audit_windows
from src.computer_use.fast_actor.learning.recording import Clip, Edge, Episode, Sample
from src.computer_use.fast_actor.learning.review import INSTRUCTIONS, input_windows, timeline
from src.computer_use.fast_actor.vision_schemas import LIVE_ACTOR_INSTRUCTIONS
from src.computer_use.realtime.trajectory import Motion


def edge(t, key='a', down=True, policy=1, **kw):
    return Edge(t, policy, key, down, 0, 0, **kw)


def press(key, a, b):
    return [edge(a, key), edge(b, key, False)]


def clip(edges, **kw):
    frames = tuple(Sample(i, i*100, 1, b'', None, None, Motion(), 0) for i in range(4))
    return Clip(frames, tuple(sorted(edges, key=lambda e: e.ms)), (), (), **kw)


def test_full_clip_without_hud():
    c = clip([e for i in range(60) for e in press('a', i*2, i*2+1)])
    full, small = [timeline(c, controls=['a', 'b', 'move_relative'], max_frames=n)[1] for n in (None, 18)]
    assert len(small['inputs']) == 40
    audit = full['execution_audit']
    assert audit == small['execution_audit']
    assert audit['rows']['a'] == [60, 0, 0, 100, []]
    assert audit['not_executed'] == ['b']
    assert 'not_executed' not in audit_windows(c)[1]
    assert c.after(0).inputs_truncated


def test_pairing():
    c = clip([edge(0), edge(10, down=False, policy=2), *press('b', 10, 12),
              *press('x', 2, 4), *press('x', 5, 6), *press('z', 4, 5), *press('y', 6, 9),
              edge(1, 'move_relative'), edge(11, 'move_relative')])
    windows, audit = audit_windows(c)
    assert audit['camera_moves'] == 2
    assert windows == input_windows(c)
    assert len(windows) == 7
    assert windows[0] == dict(key='a', down=0, up=10, policy=1)
    assert audit['rows']['a'] == [0, 1, 0, 0, [['x', 1], ['y', 1]]]
    assert audit['rows']['b'][0] == 1
    assert audit['rows']['x'][1] == 2


@pytest.mark.parametrize('edges', [[edge(9, down=False)], [edge(1)], [edge(1), edge(2), edge(9, down=False)],
                                   [edge(1), edge(9, down=False, transferred=True)]])
def test_ambiguous(edges):
    windows, audit = audit_windows(clip(edges + press('b', 3, 5)), ['c'])
    assert not audit['complete'] and 'not_executed' not in audit
    assert audit['rows']['a'][:2] == [0, 0]
    assert audit['rows']['a'][3] is None
    assert audit['rows']['b'][1] == 1
    if edges[-1].transferred:
        assert windows[0]['end_reason'] == 'transferred_to_player'


@pytest.mark.parametrize('changes', [dict(incomplete=True), dict(from_ms=4), dict(through_ms=4),
                                     dict(actions=[dict(at_ms=2, duration_ms=2)]), dict(pointer_motion_ms=[3, 3])])
def test_player(changes):
    data = dict(incomplete=False, from_ms=0, through_ms=10, actions=[])
    data.update(changes)
    audit = audit_windows(clip(press('a', 1, 6), player_actions=data), ['b'])[1]
    assert audit['rows']['a'][2] == 1 and 'not_executed' not in audit


def test_zero_and_truncated():
    assert audit_windows(clip(press('a', 1, 1)))[1]['rows']['a'][2] == 1
    assert 'not_executed' not in audit_windows(clip([], inputs_truncated=True), ['a'])[1]


def test_origin_and_overflow():
    ep = Episode((64, 64), None, (), frozenset(), ['a'])
    ep.frames.extend(clip([]).samples)
    reflex = SimpleNamespace(reason='visual_trial', event=dict(frame=1),
                             chunk=SimpleNamespace(controls_used=lambda: {'a'}))
    ep.record(1, 1, 'a', True, 0, 0, reflex, 'reflex:visual_trial')
    ep.record(2, 1, 'a', False, 0, 0, None)
    assert ep.clip().inputs[0].prediction_frame == 1
    assert audit_windows(ep.clip())[1]['origins'] == {'a': {'reflex:visual_trial': 1}}
    for t in range(8192):
        ep.record(t+3, 1, None, False, 1, 1, None)
    assert ep.clip().inputs_truncated


def test_prompts():
    for prompt in (INSTRUCTIONS, LIVE_ACTOR_INSTRUCTIONS):
        assert not re.search(r'\b(mouse_left|mouse_middle|ctrl|stairs?|lanterns?|robes?|armor|[wsreqf])\b|35%|<10ms',
                             prompt.replace("e.g.", "").replace("’s", "").replace("'s", ""))
    assert 'execution_audit' in INSTRUCTIONS


def test_dispatch_sources():
    from src.computer_use.realtime.drive_contracts import Drive, resolve_wanted_controls
    d = Drive(view='pan', keys=['a', 'b'])
    origins = {}
    resolve_wanted_controls(d, button=None, chunk_controls={'b', 'c'}, origins=origins,
                            suppress_move=False, found=False, is_reflex_chunk=False,
                            down=set(), scope_controls=(), yaw_since_move=0,
                            facing_align_until=0, next_press=0, release_at=0, now=1)
    assert origins == {'a': 'keys', 'b': 'shared', 'c': 'chunk'}


def test_trim_preserves_missing_player_coverage():
    c = clip(press('a', 120, 160), player_actions=dict(from_ms=0, through_ms=50, incomplete=False, actions=[]))
    assert audit_windows(c.after(0))[1]['rows']['a'][2] == 1


@pytest.mark.parametrize('retry', [0, 1, 2, 4])
def test_runtime_prompt(retry):
    from src.computer_use.fast_actor.live_prompt import runtime_prompt
    result = runtime_prompt('context', traversal=True, schema_hint='invalid nesting' if retry else '',
                            schema_retries=retry)
    assert result.startswith('context') and 'stillness_resume' in result and 'aim_x' in result
    assert ('CRITICAL SCHEMA FIX' in result) == bool(retry)
    assert ('SIMPLE RECOVERY' in result) == (retry >= 2)
    if retry >= 2:
        assert '"keys":[]' in result
    assert not re.search(r'mouse_|stairs?|cart|retaining|700|\b[ws]\b|defend automatically', result)


def test_opener_rebinding():
    from dataclasses import replace
    from src.computer_use.fast_actor.learning.opener_audit import audit_opening_skills, entry_opener_controls
    from src.computer_use.realtime.resource_signal import Loss
    keys = ['mouse_middle', 'mouse_right', 'mouse_left', 'shift', 'w', 'j', 'k', 'move_relative']
    c = clip([edge(10, k) for k in keys])
    c = replace(c, samples=(*c.samples[:1], replace(c.samples[1], loss=Loss(1, 100, 100, 1, .5))))
    steps = [SimpleNamespace(at_ms=10, control=k) for k in keys]
    drive = SimpleNamespace(on_gauge=SimpleNamespace(action=SimpleNamespace(steps=steps)))
    assert {e['control'] for e in audit_opening_skills(c)} == set(keys[:-1])
    opts = dict(movement_keys={'k'}, exclude_controls={'w'})
    assert {e['control'] for e in audit_opening_skills(c, **opts)} == entry_opener_controls(drive, **opts)
    assert entry_opener_controls(drive, **opts) == set(keys[:-1]) - {'w', 'k'}


def test_guard_coverage():
    from dataclasses import replace
    from src.computer_use.realtime.resource_signal import Loss
    states = ['scheduled', 'declined', 'unarmed', 'insufficient_lead', 'obsolete', 'earlier_pending', 'no_policy']
    offers = [dict(frame=1, status=status, plan_source='none') for status in states]
    offers[0].update(plan_source='guard', control='j', lead_ms=90)
    offers.append(dict(frame=2, status='scheduled', plan_source='per_move', lead_ms=40))
    c = clip(press('j', 100, 200) + press('mouse_right', 190, 250))
    samples = tuple(replace(s, loss=Loss(s.frame, s.ms, s.ms, 1, .8,
                                         decline_from=200 if s.frame == 3 else None)) if s.frame else s
                    for s in c.samples)
    trials = (dict(frame=1, reason='timed_guard', control='j', presses={'j': 1, 'x': 1}),
              dict(frame=2, reason='timed_guard', control='j', presses={}))
    c = replace(c, samples=samples, opportunities=tuple(offers), trials=trials)
    assert c.after(1).opportunities == (offers[-1],)
    result = timeline(c)[1]['guard_coverage']
    assert result['opportunity_status'] == {**dict.fromkeys(states, 1), 'scheduled': 2}
    assert result['plan_sources'] == dict(none=6, guard=1, per_move=1)
    assert result['lead_ms'] == dict(min=40, median=65, max=90)
    assert result['timed_guard_presses'] == result['trials_with_press'] == 1
    assert result['discrete_losses'] == dict(held=1, absent=1, unknown=0)
    assert timeline(c, guard_controls={'mouse_right'})[1]['guard_coverage']['discrete_losses']['held'] == 2


def test_offer_source_and_retention():
    from threading import Event
    from src.computer_use.realtime.move_clock import Forecast, GuardPlan
    ep = Episode((64, 64), None, (), frozenset(), ['j'])
    ep.frames.extend(clip([]).samples)
    f = Forecast(1, 1, 100, 300, .8, 1, True)
    for i in range(130):
        ep.short.offer_contact(f, SimpleNamespace(number=1), 0, 0, Event())
    ep.short.guard = GuardPlan(control='j', earliest_ms=100, latest_ms=50, hold_ms=80)
    ep.short.offer_contact(f, SimpleNamespace(number=1), 1, 0, Event())
    offers = ep.clip().opportunities
    assert len(offers) == 131 and offers[0]['plan_source'] == 'none'
    assert offers[-1]['plan_source'] == 'guard' and offers[-1]['control'] == 'j'


def test_guard_coverage_counts_primary_beats_once_per_trial():
    from dataclasses import replace
    trials = (dict(frame=1, reason='timed_guard', control='j', guard_controls=['j', 'k'],
                   presses={'j': 1, 'k': 1, 'x': 1}),)
    result = timeline(replace(clip([]), trials=trials))[1]['guard_coverage']
    assert result['timed_guard_presses'] == 2
    assert result['trials_with_press'] == 1
