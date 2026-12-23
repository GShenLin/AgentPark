"""Conflict, pointer-mixing, same-ms, and optional-field tests for decision_evidence timing."""
from __future__ import annotations

import copy

import pytest

from src.computer_use.fast_actor.learning.decision_timing import TIMING_BASIS
from src.computer_use.fast_actor.learning.receipt import decisions_with_evidence
from src.computer_use.realtime.policy_receipts import DispatchReceipt, PolicyTiming
from src.computer_use.realtime.visual_events import ConfirmedStateChange
from tests.test_computer_use_decision_timing_attribution import _run_cross_gen_chain


def _pair(
    *,
    first_edge_ms: int | None,
    timing: dict | None,
    capture_ms: int = 450,
    activated_ms: int | None = 350,
    pointer_events: int | None = 0,
    presses: dict[str, int] | None = None,
    first_press_ms: dict[str, int] | None = None,
    observed_controls: list[str] | None = None,
    inherited: list[str] = ('a',),
) -> list[dict]:
    dispatch: dict = dict(
        observed_ms=260,
        activated_ms=activated_ms,
        inherited=list(inherited),
        withheld={},
        transferred={},
    )
    if presses is not None:
        dispatch['presses'] = dict(presses)
    if first_press_ms is not None:
        dispatch['first_press_ms'] = dict(first_press_ms)
    if pointer_events is not None:
        dispatch['pointer_events'] = pointer_events
    if timing is not None:
        dispatch['timing'] = timing
    return [
        dict(
            decision=3, frame=26, policy=3, adopted=True, summary='finite strike',
            observed_controls=list(observed_controls or []),
            first_edge_ms=first_edge_ms,
            dispatch=dispatch,
            subsequent_effect='unchanged',
            subsequent_evidence='obs',
            subsequent_credited=False,
            player_assisted_after=False,
        ),
        dict(
            decision=4, frame=45, policy=4, first_edge_ms=None,
            dispatch=dict(observed_ms=capture_ms, activated_ms=capture_ms + 50, inherited=[]),
        ),
    ]


def test_pointer_mixing_missing_pointer_events_and_minimal_optional_fields():
    # 1) Pointer-only before capture (no prior reflex, own key press later at 520ms).
    sels_ptr = _pair(
        first_edge_ms=420, pointer_events=3,
        timing=dict(policy=3, source_frame=26, observed_ms=260, activated_ms=350, first_press_ms=520),
    )
    t_ptr = decisions_with_evidence(sels_ptr)['live_advice'][0]['subsequent_timing']
    assert t_ptr['relation'] == 'first_input_before_capture' and t_ptr['new_input_before_capture'] is True
    assert t_ptr['own_press_before_capture'] is False and t_ptr['first_edge_source'] == 'pointer'
    assert t_ptr['policy_first_press_ms'] == 520

    # 2) Pointer + prior reflex mixed (both untimestamped counts) with own press after capture -> uncertain!
    sels_mixed = _pair(
        first_edge_ms=420, pointer_events=3,
        timing=dict(
            policy=3, source_frame=26, observed_ms=260, activated_ms=350,
            first_press_ms=520, prior_reflex_presses={'d': 1},
        ),
    )
    t_mixed = decisions_with_evidence(sels_mixed)['live_advice'][0]['subsequent_timing']
    assert t_mixed['relation'] == 'first_edge_attribution_uncertain'
    assert t_mixed['active_before_capture'] is True and t_mixed['new_input_before_capture'] is None
    assert t_mixed['physical_edge_before_capture'] is True and t_mixed['own_press_before_capture'] is False
    assert t_mixed['first_edge_source'] == 'pointer_or_prior_reflex' and t_mixed['policy_first_press_ms'] == 520

    # 3) Missing pointer_events key in dispatch cannot rule out pointer motion -> preserve uncertainty!
    sels_missing_ptr = _pair(
        first_edge_ms=420, pointer_events=None,
        timing=dict(policy=3, source_frame=26, observed_ms=260, activated_ms=350, prior_reflex_presses={'d': 1}),
    )
    t_missing = decisions_with_evidence(sels_missing_ptr)['live_advice'][0]['subsequent_timing']
    assert t_missing['relation'] == 'first_edge_attribution_uncertain' and t_missing['new_input_before_capture'] is None
    assert t_missing['own_press_before_capture'] is False
    assert t_missing['first_edge_source'] == 'pointer_unknown_or_prior_reflex'

    # 4) Minimal optional fields omitted (no first_press_by_control / no dispatch.presses / no dispatch.first_press_ms):
    #    must succeed cleanly without forcing optional fields to be populated.
    sels_min = _pair(
        first_edge_ms=420, pointer_events=0,
        timing=dict(policy=3, activated_ms=350, first_press_ms=520, prior_reflex_presses={'d': 1}),
    )
    t_min = decisions_with_evidence(sels_min)['live_advice'][0]['subsequent_timing']
    assert t_min['relation'] == 'prior_reflex_before_capture_own_press_after'
    assert t_min['new_input_before_capture'] is False and t_min['first_edge_source'] == 'prior_reflex'

    # 5) Valid dual-empty presses={} and first_press_ms={}: both pure pointer-only and no-input policies succeed.
    sels_pure_ptr = _pair(
        first_edge_ms=380, pointer_events=2, presses={}, first_press_ms={}, observed_controls=['move_relative'],
        timing=dict(policy=3, source_frame=26, observed_ms=260, activated_ms=350),
    )
    t_pure_ptr = decisions_with_evidence(sels_pure_ptr)['live_advice'][0]['subsequent_timing']
    assert t_pure_ptr['relation'] == 'first_input_before_capture' and t_pure_ptr['first_edge_source'] == 'pointer'
    assert t_pure_ptr['new_input_before_capture'] is True and t_pure_ptr['own_press_before_capture'] is False

    sels_no_edge = _pair(
        first_edge_ms=None, pointer_events=0, presses={}, first_press_ms={},
        timing=dict(policy=3, source_frame=26, observed_ms=260, activated_ms=350),
    )
    t_no_edge = decisions_with_evidence(sels_no_edge)['live_advice'][0]['subsequent_timing']
    assert t_no_edge['relation'] == 'activated_no_new_input' and t_no_edge['new_input_before_capture'] is False

    # 6) Real DispatchReceipt with same-ms move_relative@420 and prior reflex d@420: cannot exclude mixing -> uncertain!
    pt = PolicyTiming(3, 26, 260, 35, 350)
    rec = DispatchReceipt(3, 260, timing=pt)
    rec.activate(350, ('a',))
    rec.record(420, None, False, 5, 0, False)
    rec.record(420, 'd', True, 0, 0, False)
    pt.record_press(420, 'd', 'reflex:cue', reflex_policy=2)
    rep = rec.report()
    sels_same_ptr = [
        dict(decision=3, frame=26, policy=3, adopted=True, summary='mixed same ms', **rep,
             subsequent_effect='unchanged', subsequent_evidence='obs', subsequent_credited=False, player_assisted_after=False),
        dict(decision=4, frame=45, policy=4, first_edge_ms=None, dispatch=dict(observed_ms=450, activated_ms=500, inherited=[])),
    ]
    t_same_ptr = decisions_with_evidence(sels_same_ptr)['live_advice'][0]['subsequent_timing']
    assert t_same_ptr['relation'] == 'first_edge_attribution_uncertain'
    assert t_same_ptr['new_input_before_capture'] is None and t_same_ptr['first_edge_source'] == 'pointer_or_prior_reflex'


def test_real_dispatch_receipt_pointer_before_all_presses_proves_pointer_source():
    # Real DispatchReceipt.record/report for A and B with physical move_relative@380, prior reflex d@420,
    # cutoff 400ms: complete first_press_ms table proves 380 can ONLY be pointer motion, never d@420.
    for is_case_a in (True, False):
        pt = PolicyTiming(3, 26, 260, 35, 350, chunk_requires_unchanged=is_case_a, chunk_controls=('mouse_left',))
        if is_case_a:
            pt.mark_chunk_outcome(
                'skipped_state_changed',
                change=ConfirmedStateChange(
                    kind='status_changed', frame=35, policy=3, onset_frame=35, onset_ms=350,
                    confirmed_ms=350, received_ms=350,
                ),
            )
        rec = DispatchReceipt(3, 260, timing=pt)
        rec.activate(350, ('a',))
        rec.record(380, None, False, 12, 0, False)
        rec.record(420, 'd', True, 0, 0, False)
        pt.record_press(420, 'd', 'reflex:cue', reflex_policy=2)
        if not is_case_a:
            rec.record(520, 'mouse_left', True, 0, 0, False)
            pt.record_press(520, 'mouse_left', 'chunk', is_base_chunk=True)
        rep = rec.report()
        assert rep['first_edge_ms'] == 380 and rep['dispatch']['pointer_events'] == 1
        assert 'move_relative' in rep['observed_controls'] and rep['dispatch']['first_press_ms']['d'] == 420

        sels = [
            dict(
                decision=3, frame=26, policy=3, adopted=True, summary='finite strike', **rep,
                subsequent_effect='unchanged', subsequent_evidence='obs',
                subsequent_credited=False, player_assisted_after=False,
            ),
            dict(decision=4, frame=40, policy=4, first_edge_ms=None,
                 dispatch=dict(observed_ms=400, activated_ms=450, inherited=[])),
        ]
        t = decisions_with_evidence(sels)['live_advice'][0]['subsequent_timing']
        assert t['relation'] == 'first_input_before_capture'
        assert t['active_before_capture'] is True and t['new_input_before_capture'] is True
        assert t['own_press_before_capture'] is False and t['first_edge_source'] == 'pointer'
        assert t['first_edge_ms'] == 380 and t['policy_first_press_ms'] == (None if is_case_a else 520)
        if is_case_a:
            assert t['chunk_outcome'] == 'skipped_state_changed'
        else:
            assert 'chunk_outcome' not in t


def test_same_millisecond_boundaries_with_policy_timing():
    # A) Prior reflex before capture (420 < 450), own key press on exact same ms (450 == 450).
    sels_own_same = _pair(
        first_edge_ms=420, capture_ms=450, pointer_events=0,
        timing=dict(
            policy=3, source_frame=26, observed_ms=260, activated_ms=350,
            first_press_ms=450, prior_reflex_presses={'d': 1},
        ),
    )
    t_own_same = decisions_with_evidence(sels_own_same)['live_advice'][0]['subsequent_timing']
    assert t_own_same['relation'] == 'same_ms_uncertain' and t_own_same['active_before_capture'] is True
    assert t_own_same['new_input_before_capture'] is None and t_own_same['physical_edge_before_capture'] is True
    assert t_own_same['own_press_before_capture'] is None and t_own_same['first_edge_source'] == 'prior_reflex'
    assert t_own_same['policy_first_press_ms'] == 450

    # B) Physical prior-reflex edge on exact same ms (450 == 450), own press strictly after (520 > 450).
    sels_edge_same = _pair(
        first_edge_ms=450, capture_ms=450, pointer_events=0,
        timing=dict(
            policy=3, source_frame=26, observed_ms=260, activated_ms=350,
            first_press_ms=520, prior_reflex_presses={'d': 1},
        ),
    )
    t_edge_same = decisions_with_evidence(sels_edge_same)['live_advice'][0]['subsequent_timing']
    assert t_edge_same['relation'] == 'same_ms_uncertain' and t_edge_same['new_input_before_capture'] is False
    assert t_edge_same['physical_edge_before_capture'] is None and t_edge_same['first_edge_source'] == 'prior_reflex'

    # C) Activation + prior-reflex edge on exact same ms (450 == 450), own press after (520 > 450).
    sels_act_same = _pair(
        first_edge_ms=450, capture_ms=450, activated_ms=450, pointer_events=0,
        timing=dict(
            policy=3, source_frame=26, observed_ms=260, activated_ms=450,
            first_press_ms=520, prior_reflex_presses={'d': 1},
        ),
    )
    t_act_same = decisions_with_evidence(sels_act_same)['live_advice'][0]['subsequent_timing']
    assert t_act_same['relation'] == 'same_ms_uncertain' and t_act_same['active_before_capture'] is None
    assert t_act_same['new_input_before_capture'] is False and t_act_same['first_edge_source'] == 'prior_reflex'


def test_cross_evidence_conflicts_preserve_physical_facts_and_refuse_attribution():
    # 1) Same-key reuse tampered: timing.first_press_ms set to 420 while first_press_by_control={'d': 520}.
    pt = PolicyTiming(3, 26, 260, 35, 350)
    rec = DispatchReceipt(3, 260, timing=pt)
    rec.activate(350, ('a',))
    rec.record(420, 'd', True, 0, 0, False)
    pt.record_press(420, 'd', 'reflex:cue', reflex_policy=2)
    rec.record(520, 'd', True, 0, 0, False)
    pt.record_press(520, 'd', 'chunk', reflex_policy=None, is_base_chunk=True)
    rep = rec.report()
    rep_tampered = copy.deepcopy(rep)
    rep_tampered['dispatch']['timing']['first_press_ms'] = 420
    sels_32 = [
        dict(decision=3, frame=26, policy=3, adopted=True, summary='tampered same key', **rep_tampered,
             subsequent_effect='unchanged', subsequent_evidence='obs', subsequent_credited=False, player_assisted_after=False),
        dict(decision=4, frame=45, policy=4, first_edge_ms=None, dispatch=dict(observed_ms=450, activated_ms=500, inherited=[])),
    ]
    t_32 = decisions_with_evidence(sels_32)['live_advice'][0]['subsequent_timing']
    assert t_32 == {
        'relation': 'first_edge_attribution_uncertain',
        'reason': 'conflicting_policy_timing',
        'active_before_capture': True,
        'new_input_before_capture': None,
        'physical_edge_before_capture': True,
        'next_decision': 4,
        'next_frame_ms': 450,
        'activated_ms': 350,
        'first_edge_ms': 420,
        'inherited_controls': ['a'],
        'basis': TIMING_BASIS,
    }

    # 2) Case B @550 with timing.first_press_ms deleted while first_press_by_control / first_chunk_press_ms remain 520.
    sels_b550, _ = _run_cross_gen_chain(
        chunk_requires_unchanged=False, extra_ticks=((0.52, 52), (0.60, 60)), cutoff_ms=550, next_frame=55,
    )
    del sels_b550[0]['dispatch']['timing']['first_press_ms']
    t_33 = decisions_with_evidence(sels_b550)['live_advice'][0]['subsequent_timing']
    assert t_33['relation'] == 'first_edge_attribution_uncertain'
    assert t_33['reason'] == 'conflicting_policy_timing'
    assert t_33['active_before_capture'] is True and t_33['physical_edge_before_capture'] is True
    assert t_33['new_input_before_capture'] is None and t_33['first_edge_ms'] == 420
    assert 'first_edge_source' not in t_33 and 'policy_first_press_ms' not in t_33

    # 3) Case A @450 with dispatch.first_press_ms['d'] tampered from 420 to 500 (no pointer):
    #    physical first_edge_ms=420 contradicts dispatch.first_press_ms={'d': 500} -> do not attribute 420 as prior reflex,
    #    preserve trustworthy activation boundary (350 < 450).
    sels_a34, _ = _run_cross_gen_chain(chunk_requires_unchanged=True, cutoff_ms=450, next_frame=45)
    sels_a34[0]['dispatch']['first_press_ms']['d'] = 500
    t_34 = decisions_with_evidence(sels_a34)['live_advice'][0]['subsequent_timing']
    assert t_34['relation'] == 'insufficient_timing' and t_34['reason'] == 'inconsistent_dispatch_timing'
    assert t_34['active_before_capture'] is True and t_34['new_input_before_capture'] is None
    assert t_34['activated_ms'] == 350 and t_34['next_frame_ms'] == 450 and t_34['inherited_controls'] == ['a']
    assert 'first_edge_source' not in t_34 and 'first_edge_ms' not in t_34

    # 4) Case A @450 with prior_reflex_presses tampered to another key {'space': 1} while dispatch saw {'d': 1}:
    #    refuse prior_reflex attribution, preserve trustworthy physical facts.
    sels_a35, _ = _run_cross_gen_chain(chunk_requires_unchanged=True, cutoff_ms=450, next_frame=45)
    sels_a35[0]['dispatch']['timing']['prior_reflex_presses'] = {'space': 1}
    t_35 = decisions_with_evidence(sels_a35)['live_advice'][0]['subsequent_timing']
    assert t_35['relation'] == 'first_edge_attribution_uncertain' and t_35['reason'] == 'conflicting_policy_timing'
    assert t_35['active_before_capture'] is True and t_35['physical_edge_before_capture'] is True
    assert t_35['new_input_before_capture'] is None and t_35['first_edge_ms'] == 420
    assert 'first_edge_source' not in t_35 and 'chunk_outcome' not in t_35

    # 5) Explicit empty {} in only one of dispatch.presses / dispatch.first_press_ms (A@450 & B@550):
    #    must reject contradictory empty map instead of treating {} as omitted optional field.
    for is_a, cutoff, nf in ((True, 450, 45), (False, 550, 55)):
        extra = () if is_a else ((0.52, 52), (0.60, 60))
        for empty_key in ('presses', 'first_press_ms'):
            sels_empty, _ = _run_cross_gen_chain(
                chunk_requires_unchanged=is_a, extra_ticks=extra, cutoff_ms=cutoff, next_frame=nf,
            )
            sels_empty[0]['dispatch'][empty_key] = {}
            t_empty = decisions_with_evidence(sels_empty)['live_advice'][0]['subsequent_timing']
            assert t_empty['relation'] == 'insufficient_timing'
            assert t_empty['reason'] == 'inconsistent_dispatch_timing'
            assert t_empty['active_before_capture'] is True and t_empty['new_input_before_capture'] is None
            assert 'first_edge_source' not in t_empty and 'policy_first_press_ms' not in t_empty


@pytest.mark.parametrize(
    ('kwargs', 'expected_relation', 'expected_reason', 'expected_active'),
    [
        # Hard identity / clock conflicts on timing -> insufficient_timing, active unknown.
        (dict(first_edge_ms=420, timing=dict(policy=99, activated_ms=350, first_press_ms=420)),
         'insufficient_timing', 'conflicting_policy_timing', None),
        (dict(first_edge_ms=420, timing=dict(policy=3, activated_ms=355, first_press_ms=420)),
         'insufficient_timing', 'conflicting_policy_timing', None),
        (dict(first_edge_ms=420, timing=dict(policy=3, observed_ms=270, activated_ms=350, first_press_ms=420)),
         'insufficient_timing', 'conflicting_policy_timing', None),
        (dict(first_edge_ms=420, timing=dict(policy=3, source_frame=99, activated_ms=350, first_press_ms=420)),
         'insufficient_timing', 'conflicting_policy_timing', None),
        (dict(first_edge_ms=None, activated_ms=None, timing=dict(policy=3, activated_ms=350)),
         'insufficient_timing', 'conflicting_policy_timing', None),
        # Physical dispatch self-conflict: move_relative in observed_controls with pointer_events=0.
        (dict(first_edge_ms=420, pointer_events=0, observed_controls=['move_relative'],
              timing=dict(policy=3, activated_ms=350, prior_reflex_presses={'d': 1})),
         'insufficient_timing', 'inconsistent_dispatch_timing', True),
        # Attribution-only conflicts inside timing with valid physical timestamps -> preserve physical facts.
        (dict(first_edge_ms=420, timing=dict(policy=3, activated_ms=350, first_press_ms=400)),
         'first_edge_attribution_uncertain', 'conflicting_policy_timing', True),
        (dict(first_edge_ms=420, pointer_events=0, timing=dict(policy=3, activated_ms=350)),
         'first_edge_attribution_uncertain', 'conflicting_policy_timing', True),
        (dict(first_edge_ms=420, pointer_events=0, timing=dict(policy=3, activated_ms=350, first_press_ms=520)),
         'first_edge_attribution_uncertain', 'conflicting_policy_timing', True),
    ],
)
def test_hard_identity_vs_attribution_conflicts(kwargs, expected_relation, expected_reason, expected_active):
    timing = decisions_with_evidence(_pair(**kwargs))['live_advice'][0]['subsequent_timing']
    assert timing['relation'] == expected_relation
    assert timing['reason'] == expected_reason
    assert timing['active_before_capture'] is expected_active
    assert timing['new_input_before_capture'] is None
