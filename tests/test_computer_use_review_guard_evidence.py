"""Positive, negative, and multi-mode review tests for unified guard receipt evidence."""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.recording_types import Clip, Sample
from src.computer_use.fast_actor.learning.review import (
    Assessment,
    evidence_constraints,
    review_candidates,
    select_frames,
    timeline,
)
from src.computer_use.realtime.action_space import ActionChunk
from src.computer_use.realtime.cooperation import CooperativePlay
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.move_clock import Forecast, GuardFallback, GuardPlan
from src.computer_use.realtime.move_playbook import CounterBeat, CounterFallback, MoveCounter
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.trajectory import Motion


def _live_harness():
    clock = [0.0]
    player: set[str] = set()
    physical: list[tuple[int, str, bool]] = []
    controls = ['j', 'k', 'q', 'e', 'f']
    ep = Episode((64, 64), None, (), frozenset(), controls)

    def send(key, down):
        physical.append((round(clock[0] * 1000), key, down))

    device = NS(
        verify_reflex=lambda *a: True,
        check=lambda: None,
        reflex_edge=send,
        relinquish_reflex=lambda key: None,
        relative=lambda dx, dy: None,
    )
    inputs = NS(
        dispatched=lambda *a: None,
        relinquish=lambda held: None,
        player=NS(shared_state=lambda: (0, frozenset(player))),
    )
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=64, height=64), controls=controls)
    writer = DriveScheduler(
        device, inputs, 0.0, scope,
        clock=lambda: clock[0], short=ep.short,
    )
    if writer.partner is None:
        writer.partner = CooperativePlay(inputs, controls)

    def tick(ms: int, generation: int = 1):
        clock[0] = ms / 1000.0
        match = DriveMatch(
            score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=generation,
            offset=None, status_revision=0, cue_levels=(), response_levels=(), cue_edges=(),
        )
        sig = Signal(
            revision=generation, seq=ms, captured=clock[0], arrived=clock[0],
            since=0.0, streak=2, match=match, controls=(),
        )
        writer.tick(sig, generation, Tuning(), lambda: False)

    return NS(episode=ep, writer=writer, tick=tick, player=player, physical=physical, clock=clock)


def _run_scenario(case: str) -> Clip:
    h = _live_harness()
    ep, sh = h.episode, h.episode.short
    guard = GuardPlan(
        control='j', companion='q', hold_ms=130, earliest_ms=260, latest_ms=60, interrupt=True,
        fallback=GuardFallback(control='k', companion='f', hold_ms=90),
    )
    sh.publish(1, None, guard=guard, captured_ms=987)
    h.writer.pending = 1, Drive(view='pan', keys=[])
    h.tick(1000)
    frame_ids = (1000, 1010, 1020, 1100, 1150, 1260, 1330, 1360, 1500)
    ep.frames.extend(Sample(n, n, 1, b'', None, None, Motion(), 0) for n in frame_ids)

    def offer(move: int, frame: int, contact: int):
        m = NS(number=move, experiment=lambda plan, **kw: 120, counter=None)
        if 'multi' in case:
            m.counter = MoveCounter(
                beats=[
                    CounterBeat(control='j', companion='q', hold_ms=70),
                    CounterBeat(control='e', at_ms=100, hold_ms=65),
                ],
                earliest_ms=270, latest_ms=40, authorized=True,
                fallback=CounterFallback(control='k', companion='e', hold_ms=85),
            )
        fc = Forecast(move, frame, frame, contact, 0.9, 1.0, True)
        ep.forecasts.append(fc)
        sh.offer_contact(fc, m, 1, frame / 1000.0, h.writer.control_epoch)

    if case == 'same_frame':
        offer(6, 1010, 1390)
    offer(7, 1010, 1260)

    if case == 'cancelled':
        sh.publish(2, None, guard=guard, captured_ms=1005)
    elif case == 'primary_yielded':
        h.player.add('j')
    elif case == 'multi_second_only':
        h.player.update(['j', 'q'])
    elif case == 'multi_fallback_yielded':
        sh.state_reading = (h.writer.control_epoch, 1.145, frozenset({'j'}))
        h.player.add('k')
    elif case == 'multi_fallback_executed':
        sh.state_reading = (h.writer.control_epoch, 1.145, frozenset({'j'}))
    elif case == 'busy':
        h.writer.chunks.trigger_reflex(
            ActionChunk(steps=[dict(control='e', duration_ms=200)]), 'cue', 1.105,
            cooldown_ms=0, event=dict(frame=1105, policy=1, presses={}, state='active', reason='cue'),
        )

    h.tick(1150)
    if case == 'end_on_down':
        h.writer.chunks.clear()
    else:
        for t in (1160, 1190, 1240, 1260, 1310, 1330, 1360):
            h.tick(t)
    return ep.clip()


@pytest.mark.parametrize('case,expected_press,expected_candidates,expected_lifecycles', [
    ('normal', 1, [(7, True)], {'executed': 1}),
    ('cancelled', 0, [(7, False)], {'cancelled': 1}),
    ('primary_yielded', 0, [(7, False)], {'dispatched_unpressed': 1}),
    ('multi_fallback_yielded', 0, [(7, False)], {'dispatched_unpressed': 1}),
    ('multi_fallback_executed', 1, [(7, True)], {'executed': 1}),
    ('multi_second_only', 1, [(7, True)], {'executed': 1}),
    ('same_frame', 1, [(7, True), (6, False)], {'replaced': 1, 'executed': 1}),
    ('busy', 0, [(7, False)], {'dispatch_rejected': 1}),
    ('end_on_down', 1, [(7, True)], {'executed': 1}),
])
@pytest.mark.parametrize('mode', ['full', 'compact_18', 'compact_10', 'local_14'])
def test_live_guard_receipts_align_across_review_modes(
    case, expected_press, expected_candidates, expected_lifecycles, mode,
):
    clip = _run_scenario(case)
    if mode == 'local_14':
        clip = clip.after(1000)
        max_frames = 14
    else:
        max_frames = {'full': None, 'compact_18': 18, 'compact_10': 10}[mode]

    _, payload, frames = timeline(clip, max_frames=max_frames)
    cov = payload['guard_coverage']
    cands = payload['candidate_phases']

    assert cov['trials_with_press'] == expected_press
    assert cov['lifecycles'] == expected_lifecycles
    assert [(row['move'], row['guard_pressed']) for row in cands] == expected_candidates
    assert sum(row['guard_pressed'] for row in cands) == expected_press

    # Candidate frames stay displayed; only frames uniquely identifying a single refutable prediction
    # are permitted in full/local false_alarms schemas and runtime checks.
    from jsonschema import Draft202012Validator
    from src.computer_use.fast_actor.learning.incident_review import IncidentReview, _constrain_incident
    from tests.test_computer_use_review_evidence import _assessment_payload

    listed = {row['frame'] for row in cands}
    assert listed <= set(payload['displayed_frame_ids']) == frames
    ev_frame = max(frames)
    for cls, constrain, body in (
        (Assessment, evidence_constraints(frames, clip), _assessment_payload(evidence_frame=ev_frame, false_alarms=[1010])),
        (IncidentReview, _constrain_incident(frames, clip, ()), dict(
            state='unclear', evidence_frame=ev_frame, evidence='guard receipt check',
            response_effect='unknown', next_test='reobserve', verify='observe cue',
            false_alarms=[1010], strikes=[], designs=[], hook_proposals=[], counter_proposals=[],
        )),
    ):
        schema = cls.model_json_schema()
        constrain(schema)
        alarm_spec = schema['properties']['false_alarms']
        parsed = cls.model_validate(body)
        if case == 'same_frame':
            assert alarm_spec.get('maxItems') == 0 and 'enum' not in alarm_spec['items']
            assert not Draft202012Validator(alarm_spec).is_valid([1010])
            with pytest.raises(ValueError, match='non-candidate false_alarms'):
                parsed.check(frames, set(), clip=clip) if cls is Assessment else parsed.check(frames, clip=clip)
        else:
            assert alarm_spec['items']['enum'] == [1010]
            assert Draft202012Validator(alarm_spec).is_valid([1010])
            parsed.check(frames, set(), clip=clip) if cls is Assessment else parsed.check(frames, clip=clip)

    if case == 'cancelled':
        assert cov['cancel_reasons'] == {'policy_published': 1}
        assert len(cov['retirements']) == 1 and cov['retirements'][0]['cancelled_by']['policy'] == 2
        assert cands[0]['guard_outcome']['lifecycle'] == 'cancelled'
        assert cands[0]['guard_outcome']['cancel_reason'] == 'policy_published'
    elif case == 'primary_yielded':
        assert cov['yielded_primary'] == {'player_overlap': 1}
        assert cands[0]['guard_outcome']['lifecycle'] == 'dispatched_unpressed'
        assert cands[0]['guard_outcome']['yielded'] == {'j': 'player_overlap'}
    elif case == 'multi_fallback_yielded':
        assert cov['yielded_primary'] == {'player_overlap': 1}
        assert cands[0]['guard_outcome']['used_fallback'] is True
        assert cands[0]['guard_outcome']['control'] == 'k'
        assert cands[0]['guard_outcome']['yielded'] == {'k': 'player_overlap'}
    elif case == 'multi_fallback_executed':
        assert cands[0]['guard_outcome']['used_fallback'] is True
        assert cands[0]['guard_outcome']['control'] == 'k'
    elif case == 'same_frame':
        assert cov['cancel_reasons'] == {'replaced_earlier_due': 1}
        assert len(cov['retirements']) == 1 and cov['retirements'][0]['move'] == 6
        assert cands[0]['guard_outcome']['lifecycle'] == 'executed'
        assert cands[1]['guard_outcome']['lifecycle'] == 'replaced'
        assert cands[1]['guard_outcome']['replaced_by']['move'] == 7
    elif case == 'busy':
        assert cov['trial_states'] == {'busy': 1}
        assert cov['blocked_by'] == {'cue': 1}
        assert cands[0]['guard_outcome']['lifecycle'] == 'dispatch_rejected'
        assert cands[0]['guard_outcome']['blocked_by'] == 'cue'
    elif case == 'end_on_down':
        assert cov['trial_states'] == {'cancelled': 1}
        assert cands[0]['guard_outcome']['trial_state'] == 'cancelled'


def _synthetic_clip(frame_ids, *, forecasts=(), trials=(), opportunities=()):
    samples = tuple(Sample(n, n * 100, 1, b'', None, None, Motion(), 0) for n in frame_ids)
    return Clip(samples, (), (), trials, forecasts=forecasts, opportunities=opportunities)


def test_same_frame_distinct_impact_keys_and_earlier_pending_never_hijack_pressed_trial():
    k1, k2 = 'a' * 32, 'b' * 32
    forecasts = (
        Forecast(None, 10, 1000, 1300, 0.85, 1.0, False, subject=1, impact_key=k1),
        Forecast(None, 10, 1000, 1200, 0.85, 1.0, False, subject=2, impact_key=k2),
    )
    opportunities = (
        dict(
            frame=10, move=None, impact_key=k2, policy=1, horizon_ms=200, status='scheduled',
            plan_source='guard', control='j', lead_ms=100, appointment_id=5, lifecycle='executed',
            trial_state='finished', pressed=True,
        ),
        dict(
            frame=10, move=None, impact_key=k1, policy=1, horizon_ms=300, status='earlier_pending',
            plan_source='guard', control='j',
            blocked_by=dict(appointment_id=5, frame=10, policy=1, due_ms=1100, contact_ms=1200, impact_key=k2),
        ),
    )
    trials = (
        dict(
            frame=10, policy=1, reason='timed_guard', move=None, impact_key=k2,
            predicted_ms=1200, control='j', companion='q', state='finished',
            presses={'j': 1, 'q': 1}, appointment_id=5,
        ),
    )
    clip = _synthetic_clip(range(1, 20), forecasts=forecasts, trials=trials, opportunities=opportunities)
    _, payload, _ = timeline(clip)
    rows = {row['impact_key']: row for row in payload['candidate_phases']}
    assert rows[k2]['guard_pressed'] is True
    assert rows[k2]['guard_outcome']['lifecycle'] == 'executed'
    assert rows[k1]['guard_pressed'] is False
    assert rows[k1]['guard_outcome']['opportunity_status'] == 'earlier_pending'
    assert rows[k1]['guard_outcome']['blocked_by']['impact_key'] == k2


def test_candidate_ranking_and_frame_priority_ignore_companion_only_presses():
    # 4 genuine primary-pressed moves on frames 1..4 + 2 companion-only trials on newer frames 10..11.
    forecasts = tuple(
        Forecast(m, fr, fr * 100, fr * 100 + 200, 0.8, 1.0, True)
        for m, fr in [(1, 1), (2, 2), (3, 3), (4, 4), (5, 10), (6, 11)]
    )
    trials = (
        *(
            dict(frame=fr, policy=1, reason='timed_guard', move=m, predicted_ms=fr * 100 + 200,
                 control='j', companion='q', state='finished', presses={'j': 1, 'q': 1})
            for m, fr in [(1, 1), (2, 2), (3, 3), (4, 4)]
        ),
        # Newer companion-only and fallback-companion-only trials must NOT displace real primary presses.
        dict(frame=10, policy=1, reason='timed_guard', move=5, predicted_ms=1200,
             control='j', companion='q', state='finished', presses={'q': 1}),
        dict(frame=11, policy=1, reason='timed_guard', move=6, predicted_ms=1300,
             control='k', companion='e', used_fallback=True, guard_controls=['e', 'j'],
             state='finished', presses={'e': 1}),
    )
    clip = _synthetic_clip(range(1, 30), forecasts=forecasts, trials=trials)
    selected_cands = review_candidates(clip)
    assert [f.move for f in selected_cands] == [4, 3, 2, 1]

    # Under tight max_frames=10, select_frames prioritizes the 2 latest REAL pressed trials (frames 3, 4),
    # not companion-only frames 10, 11.
    picked = {s.frame for s in select_frames(clip, max_frames=10)}
    assert len(picked) <= 10
    assert {3, 4} <= picked

    # When NO trial pressed a chosen primary control, unissued candidates stay visible up to the cap of 2.
    unpressed_only = replace(clip, trials=trials[-2:])
    assert len(review_candidates(unpressed_only)) == 2
    _, payload, _ = timeline(unpressed_only, max_frames=10)
    assert payload['guard_coverage']['trials_with_press'] == 0
    assert all(row['guard_pressed'] is False for row in payload['candidate_phases'])


def test_retirements_are_clip_scoped_and_bounded_and_legacy_data_never_fabricates():
    # 1) Bounded retirements across full (cap 10), compact 18/10 (cap 6), and local clip.after().
    offers = tuple(
        dict(
            frame=i, move=i, policy=1, horizon_ms=200, status='scheduled', plan_source='guard',
            control='j', lead_ms=100, appointment_id=i, lifecycle='cancelled',
            cancel_reason='policy_published', cancelled_by=dict(policy=i + 1, next_guard_control=None),
        )
        for i in range(1, 13)
    )
    clip = _synthetic_clip(range(1, 20), opportunities=offers)
    full_cov = timeline(clip, max_frames=None)[1]['guard_coverage']
    c18_cov = timeline(clip, max_frames=18)[1]['guard_coverage']
    c10_cov = timeline(clip, max_frames=10)[1]['guard_coverage']
    local_cov = timeline(clip.after(9), max_frames=14)[1]['guard_coverage']

    assert full_cov['lifecycles'] == {'cancelled': 12}
    assert len(full_cov['retirements']) == 10 and full_cov['omitted_earlier_retirements'] == 2
    assert [r['frame'] for r in full_cov['retirements']] == list(range(3, 13))
    assert full_cov['retirements'][-1]['cancelled_by']['next_guard_control'] is None

    assert len(c18_cov['retirements']) == 6 and c18_cov['omitted_earlier_retirements'] == 6
    assert len(c10_cov['retirements']) == 6 and c10_cov['omitted_earlier_retirements'] == 6

    assert local_cov['lifecycles'] == {'cancelled': 3}
    assert [r['frame'] for r in local_cov['retirements']] == [10, 11, 12]
    assert 'omitted_earlier_retirements' not in local_cov

    # 2) Legacy clip lacking lifecycle/cancel_reason/control never fabricates presses or reasons.
    legacy_forecasts = (Forecast(7, 2, 200, 400, 0.8, 1.0, False),)
    legacy_offers = (dict(frame=2, move=7, status='scheduled', plan_source='guard', control='j', lead_ms=100),)
    legacy_missing_control = (dict(frame=2, reason='timed_guard', move=7, presses={'j': 1}),)
    legacy_clip = _synthetic_clip(
        range(1, 8), forecasts=legacy_forecasts, trials=legacy_missing_control, opportunities=legacy_offers,
    )
    _, legacy_payload, _ = timeline(legacy_clip)
    lcov = legacy_payload['guard_coverage']
    assert lcov['trials_with_press'] == 0
    for absent in ('lifecycles', 'cancel_reasons', 'trial_states', 'blocked_by', 'yielded_primary', 'retirements'):
        assert absent not in lcov
    assert legacy_payload['candidate_phases'][0]['guard_pressed'] is False
    assert 'guard_outcome' not in legacy_payload['candidate_phases'][0]

    # 3) Legacy clip WITH control='j' and presses={'j': 1} recognizes press without fabricating lifecycle.
    legacy_with_control = (dict(frame=2, reason='timed_guard', move=7, control='j', presses={'j': 1}),)
    legacy_ok = _synthetic_clip(range(1, 8), forecasts=legacy_forecasts, trials=legacy_with_control)
    _, ok_payload, _ = timeline(legacy_ok)
    assert ok_payload['guard_coverage']['trials_with_press'] == 1
    assert 'lifecycles' not in ok_payload['guard_coverage']
    assert ok_payload['candidate_phases'][0]['guard_pressed'] is True
    assert 'guard_outcome' not in ok_payload['candidate_phases'][0]

    # 4) Trial with real primary control='j' pressed but NO move/impact_key counts in trial aggregate,
    #    yet MUST NOT be attributed to a specific candidate by frame alone.
    unidentified_trial = (dict(frame=2, reason='timed_guard', control='j', presses={'j': 1}),)
    unidentified_clip = _synthetic_clip(range(1, 8), forecasts=legacy_forecasts, trials=unidentified_trial)
    _, uid_payload, _ = timeline(unidentified_clip)
    assert uid_payload['guard_coverage']['trials_with_press'] == 1
    assert uid_payload['guard_coverage']['timed_guard_presses'] == 1
    assert uid_payload['candidate_phases'][0]['guard_pressed'] is False
    assert 'guard_outcome' not in uid_payload['candidate_phases'][0]
