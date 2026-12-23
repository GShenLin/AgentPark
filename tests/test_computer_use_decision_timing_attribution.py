"""Cross-generation real-chain attribution tests for decision_evidence timing."""
from __future__ import annotations

import copy
from types import SimpleNamespace as NS

from src.computer_use.fast_actor.learning.attempt import Attempt
from src.computer_use.fast_actor.learning.decision_timing import TIMING_BASIS
from src.computer_use.fast_actor.learning.handoff_summary import summarize_learning
from src.computer_use.fast_actor.learning.receipt import decisions_with_evidence
from src.computer_use.realtime.color_cues import CueEdge
from src.computer_use.realtime.drive import Drive
from src.computer_use.realtime.policy_receipts import DispatchReceipt, PolicyTiming
from src.computer_use.realtime.visual_events import ConfirmedStateChange
from tests.test_computer_use_chunk_state_freshness import (
    FINITE_STRIKE,
    RULES,
    _push,
    _setup_writer,
)


def _run_cross_gen_chain(
    *,
    chunk_requires_unchanged: bool,
    extra_ticks: tuple[tuple[float, int], ...] = (),
    cutoff_ms: int = 450,
    next_frame: int | None = None,
    p3_status_revision: int = 1,
    post_d_change: ConfirmedStateChange | None = None,
    credited: bool = False,
    player_assisted: bool = False,
    effect: str = 'unchanged',
):
    """Run real DriveScheduler -> Episode -> Attempt.report -> decisions_with_evidence chain."""
    w, _, ep, _ = _setup_writer()
    w.origin = 0.0
    cues = [dict(c, hold_ms=250) for c in RULES]
    ep.short.publish(1, None, captured_ms=100)
    w.pending = (1, Drive(view='pan', keys=[], cues=cues))
    w.pending_source, w.pending_observed_ms = (10, False), 100
    _push(w, 0.20, gen=1, seq=20, status_revision=0)

    two_step_cues = [dict(RULES[0], hold_ms=80, follow_up=[dict(control='d', at_ms=150, duration_ms=80)])]
    ep.short.publish(2, None, captured_ms=220)
    w.pending = (2, Drive(view='pan', keys=[], cues=two_step_cues))
    w.pending_source, w.pending_observed_ms = (22, False), 220
    _push(w, 0.24, gen=2, seq=24, status_revision=0)
    _push(w, 0.25, gen=2, seq=25, status_revision=0, cue_edges=(CueEdge(0),))

    ep.short.publish(3, None, captured_ms=260)
    w.pending = (
        3,
        Drive(
            view='pan', keys=[], cues=two_step_cues,
            chunk=FINITE_STRIKE, chunk_requires_unchanged=chunk_requires_unchanged,
        ),
    )
    w.pending_source, w.pending_observed_ms = (26, False), 260
    _push(w, 0.35, gen=3, seq=35, status_revision=p3_status_revision)
    _push(w, 0.42, gen=3, seq=42, status_revision=p3_status_revision)
    if post_d_change is not None:
        w.note_confirmed_state_change(post_d_change)
    for t, seq in extra_ticks:
        _push(w, t, gen=3, seq=seq, status_revision=p3_status_revision)

    ep.short.publish(4, None, captured_ms=cutoff_ms)
    nxt_frame = next_frame if next_frame is not None else cutoff_ms // 10
    history_row = dict(
        before=3, after=4, input_at=4, effect=effect, credited=credited,
        evidence='same', player_assisted=player_assisted,
    )
    selections = Attempt.report(
        NS(episode=ep, selections=[
            dict(decision=3, frame=26, policy=3, adopted=True, summary='finite strike'),
            dict(decision=4, frame=nxt_frame, policy=4),
        ]),
        dict(progress=dict(history=[history_row])),
    )
    return selections, decisions_with_evidence(selections)


def test_real_chain_case_a_and_case_b_at_450ms():
    sels_a, ev_a = _run_cross_gen_chain(chunk_requires_unchanged=True, cutoff_ms=450, next_frame=45)
    assert sels_a[0]['first_edge_ms'] == 420
    assert sels_a[0]['dispatch']['timing']['chunk_outcome'] == 'skipped_state_changed'
    assert ev_a['live_advice'][0]['subsequent_timing'] == {
        'relation': 'prior_reflex_before_capture_no_own_input',
        'active_before_capture': True,
        'new_input_before_capture': False,
        'physical_edge_before_capture': True,
        'first_edge_source': 'prior_reflex',
        'next_decision': 4,
        'next_frame_ms': 450,
        'activated_ms': 350,
        'first_edge_ms': 420,
        'policy_first_press_ms': None,
        'chunk_outcome': 'skipped_state_changed',
        'inherited_controls': ['a'],
        'basis': TIMING_BASIS,
    }

    sels_b, ev_b = _run_cross_gen_chain(
        chunk_requires_unchanged=False, extra_ticks=((0.52, 52), (0.60, 60)), cutoff_ms=450, next_frame=45,
    )
    item_b = ev_b['live_advice'][0]
    assert item_b['subsequent_timing'] == {
        'relation': 'prior_reflex_before_capture_own_press_after',
        'active_before_capture': True,
        'new_input_before_capture': False,
        'physical_edge_before_capture': True,
        'first_edge_source': 'prior_reflex',
        'next_decision': 4,
        'next_frame_ms': 450,
        'activated_ms': 350,
        'first_edge_ms': 420,
        'policy_first_press_ms': 520,
        'inherited_controls': ['a'],
        'basis': TIMING_BASIS,
    }

    learning = dict(
        stop='blocked', elapsed_ms=1000, steps=4, decisions=4,
        rounds=[dict(round=1, status='blocked', selections=sels_b, bindings={'updates': []})],
    )
    snapshot = copy.deepcopy(learning)
    summary = summarize_learning(learning, decision_evidence_fn=decisions_with_evidence)
    assert learning == snapshot
    assert summary['rounds'][0]['actor'] == {'lesson_uses': 0, 'adopted': 1, 'armed_loss': 0, 'player_assisted': 0}
    assert summary['rounds'][0]['decision_evidence']['live_advice'][0] == item_b


def test_real_chain_case_a_and_b_retain_cross_gen_source_at_400_350_and_340ms():
    # 1) Cutoff 400ms / F40 (activated before capture, prior reflex d@420 after capture).
    sels_a400, ev_a400 = _run_cross_gen_chain(chunk_requires_unchanged=True, cutoff_ms=400, next_frame=40)
    sels_b400, ev_b400 = _run_cross_gen_chain(
        chunk_requires_unchanged=False, extra_ticks=((0.52, 52), (0.60, 60)), cutoff_ms=400, next_frame=40,
    )
    assert ev_a400['live_advice'][0]['subsequent_timing'] == {
        'relation': 'activated_before_new_input_after',
        'active_before_capture': True,
        'new_input_before_capture': False,
        'next_decision': 4,
        'next_frame_ms': 400,
        'activated_ms': 350,
        'first_edge_ms': 420,
        'first_edge_source': 'prior_reflex',
        'policy_first_press_ms': None,
        'chunk_outcome': 'skipped_state_changed',
        'inherited_controls': ['a'],
        'basis': TIMING_BASIS,
    }
    assert ev_b400['live_advice'][0]['subsequent_timing'] == {
        'relation': 'activated_before_new_input_after',
        'active_before_capture': True,
        'new_input_before_capture': False,
        'next_decision': 4,
        'next_frame_ms': 400,
        'activated_ms': 350,
        'first_edge_ms': 420,
        'first_edge_source': 'prior_reflex',
        'policy_first_press_ms': 520,
        'inherited_controls': ['a'],
        'basis': TIMING_BASIS,
    }
    # End-to-end summarize_learning preserves the distinction between A and B at 400ms.
    sum_a = summarize_learning(
        dict(stop='blocked', rounds=[dict(round=1, selections=sels_a400, bindings={'updates': []})]),
        decision_evidence_fn=decisions_with_evidence,
    )
    sum_b = summarize_learning(
        dict(stop='blocked', rounds=[dict(round=1, selections=sels_b400, bindings={'updates': []})]),
        decision_evidence_fn=decisions_with_evidence,
    )
    assert sum_a['rounds'][0]['decision_evidence']['live_advice'][0]['subsequent_timing']['policy_first_press_ms'] is None
    assert sum_b['rounds'][0]['decision_evidence']['live_advice'][0]['subsequent_timing']['policy_first_press_ms'] == 520

    # 2) Cutoff 350ms / F35 (same-ms activation boundary) and 340ms / F34 (activated after capture):
    #    preserve original activation relation, retain cross-gen source & own press, never leak F35/350 skip.
    _, ev_a350 = _run_cross_gen_chain(chunk_requires_unchanged=True, cutoff_ms=350, next_frame=35)
    _, ev_b350 = _run_cross_gen_chain(
        chunk_requires_unchanged=False, extra_ticks=((0.52, 52), (0.60, 60)), cutoff_ms=350, next_frame=35,
    )
    for ev, expected_own in ((ev_a350, None), (ev_b350, 520)):
        t = ev['live_advice'][0]['subsequent_timing']
        assert t['relation'] == 'same_ms_uncertain' and t['active_before_capture'] is None
        assert t['new_input_before_capture'] is False and t['first_edge_ms'] == 420
        assert t['first_edge_source'] == 'prior_reflex' and t['policy_first_press_ms'] == expected_own
        assert 'chunk_outcome' not in t and 'inherited_controls' not in t

    _, ev_a340 = _run_cross_gen_chain(chunk_requires_unchanged=True, cutoff_ms=340, next_frame=34)
    _, ev_b340 = _run_cross_gen_chain(
        chunk_requires_unchanged=False, extra_ticks=((0.52, 52), (0.60, 60)), cutoff_ms=340, next_frame=34,
    )
    for ev, expected_own in ((ev_a340, None), (ev_b340, 520)):
        t = ev['live_advice'][0]['subsequent_timing']
        assert t['relation'] == 'activated_after_capture' and t['active_before_capture'] is False
        assert t['new_input_before_capture'] is False and t['first_edge_ms'] == 420
        assert t['first_edge_source'] == 'prior_reflex' and t['policy_first_press_ms'] == expected_own
        assert 'chunk_outcome' not in t and 'inherited_controls' not in t


def test_real_chain_future_unconfirmed_same_ms_and_prior_policy_chunk_skips():
    # 1) Future skip with confirmed_ms=None (frame=48, onset=470) MUST NOT leak skipped_state_changed at F45/450.
    unconfirmed_future = ConfirmedStateChange(
        kind='damage', frame=48, policy=3, onset_frame=47, onset_ms=470, confirmed_ms=None,
    )
    sels_none, ev_none = _run_cross_gen_chain(
        chunk_requires_unchanged=True, cutoff_ms=450, next_frame=45,
        p3_status_revision=0, post_d_change=unconfirmed_future,
    )
    assert sels_none[0]['dispatch']['timing']['chunk_outcome'] == 'skipped_state_changed'
    t_none = ev_none['live_advice'][0]['subsequent_timing']
    assert t_none['relation'] == 'prior_reflex_before_capture_no_own_input'
    assert 'chunk_outcome' not in t_none

    # 2) Future skip with explicit confirmed_ms=480 (> 450) and same-ms confirmed_ms=450 (== 450) also stay hidden.
    for confirmed_ms, frame in ((480, 48), (450, 45)):
        change = ConfirmedStateChange(
            kind='damage', frame=frame, policy=3, onset_frame=frame - 1,
            onset_ms=confirmed_ms - 10, confirmed_ms=confirmed_ms,
        )
        _, ev = _run_cross_gen_chain(
            chunk_requires_unchanged=True, cutoff_ms=450, next_frame=45,
            p3_status_revision=0, post_d_change=change,
        )
        assert 'chunk_outcome' not in ev['live_advice'][0]['subsequent_timing']

    # 3) Delayed delivery (received_ms): confirmed at F40/400ms, received at r=430/449/450/480.
    #    Only strictly pre-capture received_ms (< 450) may assert skipped_state_changed; missing confirmed_ms never passes.
    for received_ms, expect_skip in ((430, True), (449, True), (450, False), (480, False)):
        change = ConfirmedStateChange(
            kind='damage', frame=40, policy=3, onset_frame=39, onset_ms=390,
            confirmed_ms=400, received_ms=received_ms,
        )
        _, ev = _run_cross_gen_chain(
            chunk_requires_unchanged=True, cutoff_ms=450, next_frame=45,
            p3_status_revision=0, post_d_change=change,
        )
        t_rec = ev['live_advice'][0]['subsequent_timing']
        assert t_rec['relation'] == 'prior_reflex_before_capture_no_own_input'
        if expect_skip:
            assert t_rec['chunk_outcome'] == 'skipped_state_changed'
        else:
            assert 'chunk_outcome' not in t_rec

    # Missing confirmed_ms with early received_ms=430 must STILL not pass.
    _, ev_no_conf = _run_cross_gen_chain(
        chunk_requires_unchanged=True, cutoff_ms=450, next_frame=45, p3_status_revision=0,
        post_d_change=ConfirmedStateChange(
            kind='damage', frame=40, policy=3, onset_frame=39, onset_ms=390, confirmed_ms=None, received_ms=430,
        ),
    )
    assert 'chunk_outcome' not in ev_no_conf['live_advice'][0]['subsequent_timing']

    # 4) Positive control: confirmed change during PRIOR policy (policy=2, frame=30, confirmed_ms=300, received_ms=305)
    #    validly skips P3 (source_frame=26, activated_ms=350) before F45/450 — never rejected by policy ID!
    w, _, ep, _ = _setup_writer()
    w.origin = 0.0
    two_step_cues = [dict(RULES[0], hold_ms=80, follow_up=[dict(control='d', at_ms=150, duration_ms=80)])]
    ep.short.publish(2, None, captured_ms=220)
    w.pending = (2, Drive(view='pan', keys=[], cues=two_step_cues))
    w.pending_source, w.pending_observed_ms = (22, False), 220
    _push(w, 0.24, gen=2, seq=24)
    _push(w, 0.25, gen=2, seq=25, cue_edges=(CueEdge(0),))
    w.note_confirmed_state_change(
        ConfirmedStateChange(
            kind='damage', frame=30, policy=2, onset_frame=29, onset_ms=290, confirmed_ms=300, received_ms=305,
        )
    )
    ep.short.publish(3, None, captured_ms=260)
    w.pending = (3, Drive(view='pan', keys=[], cues=two_step_cues, chunk=FINITE_STRIKE, chunk_requires_unchanged=True))
    w.pending_source, w.pending_observed_ms = (26, False), 260
    _push(w, 0.35, gen=3, seq=35)
    _push(w, 0.42, gen=3, seq=42)
    ep.short.publish(4, None, captured_ms=450)
    sels_prior = Attempt.report(
        NS(episode=ep, selections=[
            dict(decision=3, frame=26, policy=3, adopted=True, summary='finite strike'),
            dict(decision=4, frame=45, policy=4),
        ]),
        dict(progress=dict(history=[dict(before=3, after=4, input_at=4, effect='unchanged', credited=False, evidence='same')])),
    )
    assert sels_prior[0]['dispatch']['timing']['skipped_chunk']['policy'] == 2
    t_prior = decisions_with_evidence(sels_prior)['live_advice'][0]['subsequent_timing']
    assert t_prior['relation'] == 'prior_reflex_before_capture_no_own_input'
    assert t_prior['chunk_outcome'] == 'skipped_state_changed'


def test_real_chain_own_press_first_both_before_capture_and_same_key_reuse():
    # 1) Own press first (space@380 < 450), prior reflex resumes later (d@620 > 450): stays compact, no false prior claim.
    w, _, ep, _ = _setup_writer()
    w.origin = 0.0
    cue_p2 = dict(RULES[0], hold_ms=80, resume_within_ms=500, priority=0,
                  follow_up=[dict(control='d', at_ms=260, duration_ms=80)])
    cue_p3 = dict(RULES[0], control='space', hold_ms=60, priority=1, hue=240)
    ep.short.publish(2, None, captured_ms=220)
    w.pending = (2, Drive(view='pan', keys=[], cues=[cue_p2, cue_p3]))
    w.pending_source, w.pending_observed_ms = (22, False), 220
    _push(w, 0.24, gen=2, seq=24)
    _push(w, 0.25, gen=2, seq=25, cue_edges=(CueEdge(0),))
    ep.short.publish(3, None, captured_ms=260)
    w.pending = (3, Drive(view='pan', keys=[], cues=[cue_p2, cue_p3]))
    w.pending_source, w.pending_observed_ms = (26, False), 260
    _push(w, 0.35, gen=3, seq=35)
    _push(w, 0.38, gen=3, seq=38, cue_edges=(CueEdge(1),))
    _push(w, 0.45, gen=3, seq=45)
    _push(w, 0.52, gen=3, seq=52)
    _push(w, 0.62, gen=3, seq=62)
    ep.short.publish(4, None, captured_ms=450)
    sels_own = Attempt.report(
        NS(episode=ep, selections=[
            dict(decision=3, frame=26, policy=3, adopted=True, summary='high-priority cue'),
            dict(decision=4, frame=45, policy=4),
        ]),
        dict(progress=dict(history=[dict(before=3, after=4, input_at=4, effect='unchanged', credited=False, evidence='same')])),
    )
    assert sels_own[0]['dispatch']['timing']['prior_reflex_presses'] == {'d': 1}
    assert decisions_with_evidence(sels_own)['live_advice'][0]['subsequent_timing'] == {
        'relation': 'first_input_before_capture', 'active_before_capture': True,
        'new_input_before_capture': True, 'next_decision': 4, 'next_frame_ms': 450,
        'activated_ms': 350, 'first_edge_ms': 380, 'inherited_controls': ['a'], 'basis': TIMING_BASIS,
    }

    # 2) Both prior reflex (d@420) and own press (mouse_left@520) before 550ms capture; credited progress preserved.
    _, ev_both = _run_cross_gen_chain(
        chunk_requires_unchanged=False, extra_ticks=((0.52, 52), (0.60, 60)), cutoff_ms=550, next_frame=55,
    )
    tb = ev_both['live_advice'][0]['subsequent_timing']
    assert tb['relation'] == 'first_input_before_capture' and tb['new_input_before_capture'] is True
    assert tb['first_edge_ms'] == 420 and tb['first_edge_source'] == 'prior_reflex' and tb['policy_first_press_ms'] == 520

    _, ev_cred = _run_cross_gen_chain(
        chunk_requires_unchanged=True, cutoff_ms=450, next_frame=45, credited=True, player_assisted=True, effect='crossed',
    )
    ic = ev_cred['live_advice'][0]
    assert ic['subsequent_effect'] == 'crossed' and ic['subsequent_credited'] is True and ic['player_assisted_after'] is True
    assert ic['subsequent_timing']['relation'] == 'prior_reflex_before_capture_no_own_input'

    # 3) Valid same-key reuse: prior P2 presses 'd'@420, then current P3 presses same key 'd'@520.
    pt = PolicyTiming(3, 26, 260, 35, 350)
    rec = DispatchReceipt(3, 260, timing=pt)
    rec.activate(350, ('a',))
    rec.record(420, 'd', True, 0, 0, False)
    pt.record_press(420, 'd', 'reflex:cue', reflex_policy=2)
    rec.record(520, 'd', True, 0, 0, False)
    pt.record_press(520, 'd', 'chunk', reflex_policy=None, is_base_chunk=True)
    rep = rec.report()
    assert rep['dispatch']['first_press_ms'] == {'d': 420} and rep['dispatch']['presses'] == {'d': 2}
    assert rep['dispatch']['timing']['first_press_by_control'] == {'d': 520}
    assert rep['dispatch']['timing']['prior_reflex_presses'] == {'d': 1}
    for cutoff, nxt_f, expected_rel, expected_new in (
        (450, 45, 'prior_reflex_before_capture_own_press_after', False),
        (550, 55, 'first_input_before_capture', True),
    ):
        sels_same_key = [
            dict(
                decision=3, frame=26, policy=3, adopted=True, summary='same key reuse', **rep,
                subsequent_effect='unchanged', subsequent_evidence='obs',
                subsequent_credited=False, player_assisted_after=False,
            ),
            dict(decision=4, frame=nxt_f, policy=4, first_edge_ms=None,
                 dispatch=dict(observed_ms=cutoff, activated_ms=cutoff + 50, inherited=[])),
        ]
        t_sk = decisions_with_evidence(sels_same_key)['live_advice'][0]['subsequent_timing']
        assert t_sk['relation'] == expected_rel and t_sk['new_input_before_capture'] is expected_new
        assert t_sk['first_edge_ms'] == 420 and t_sk['first_edge_source'] == 'prior_reflex'
        assert t_sk['policy_first_press_ms'] == 520
