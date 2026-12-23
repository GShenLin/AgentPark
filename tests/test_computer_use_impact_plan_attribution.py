"""Executed-plan attribution regressions: never backfill a newer confirmation guard onto a prior trial."""
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.impact_evidence import capture_intervention
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.recording_types import Edge
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow, TimingProposal
from src.computer_use.realtime.move_clock import Forecast, GuardPlan, MoveClock
from src.computer_use.realtime.phase_match import Study
from src.computer_use.realtime.player_evidence import PlayerTimeline
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.replay_kernel import propose_timing
from src.computer_use.realtime.resource_signal import Loss

ORIGINAL = GuardPlan(control='x', hold_ms=300, earliest_ms=160, latest_ms=60)
OTHER_HOLD = GuardPlan(control='x', hold_ms=60, earliest_ms=160, latest_ms=60)
OTHER_LEAD = GuardPlan(control='x', hold_ms=300, earliest_ms=350, latest_ms=250)
CHORD = GuardPlan(control='x', companion='v', hold_ms=300, earliest_ms=160, latest_ms=60)
OTHER_KEY = GuardPlan(control='v', hold_ms=300, earliest_ms=160, latest_ms=60)


def _proposal(evidence: ImpactEvidence, anchor: int, horizon_ms: int = 420) -> TimingProposal:
    return TimingProposal.model_validate(
        propose_timing(evidence.model_dump(), [dict(anchor=anchor, lead_ms=horizon_ms)])
    )


def _run_scheduled_plan_change(
    sent: GuardPlan,
    current: GuardPlan | None,
    *,
    renew: bool = False,
    change_before_dispatch: bool = False,
    strip_scheduled_interval: bool = False,
):
    """Drive real DriveScheduler + ShortHorizon + Episode + Study + MoveClock with a fake device."""
    physical: list[tuple[int, str, bool]] = []
    clock = [1.0]
    device = NS(
        verify_reflex=lambda *args: True,
        check=lambda: None,
        reflex_edge=lambda key, down: physical.append((round(1000 * clock[0]), key, down)),
    )
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=1280, height=720), controls=['x', 'v'])
    ep = Episode((1280, 720), None, (), frozenset(), set(scope.controls))
    short = ep.short
    writer = DriveScheduler(
        device, NS(dispatched=lambda *args: None), 0.0, scope, clock=lambda: clock[0], short=short,
    )

    def tick(ms: int, generation: int) -> None:
        clock[0] = ms / 1000.0
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=generation, offset=None)
        signal = Signal(
            revision=1, seq=ms, captured=clock[0], arrived=clock[0], since=1.0, streak=2,
            match=match, controls=(),
        )
        writer.tick(signal, 1, Tuning(), lambda: False)

    short.publish(1, None, guard=sent, captured_ms=990)
    writer.pending = 1, Drive(view='pan', keys=[])
    tick(1000, 1)
    parent_key = 'b' * 32
    sent_window = ResponseWindow(
        control=sent.control, companion=sent.companion, hold_ms=sent.hold_ms,
        earliest_ms=sent.earliest_ms, latest_ms=sent.latest_ms,
    )
    previous = _proposal(ImpactEvidence(key=parent_key, response=sent_window, before=0.9, after=0.8, reaction_ms=18), 400)
    forecast = Forecast(None, 1040, 1040, 1300, 0.91, 1.0, False, source='impact', subject=1, impact_key=parent_key)
    short.offer_contact(forecast, previous, 1, 1.04, writer.control_epoch)
    assert short.appointment and short.appointment.lead == 110
    if change_before_dispatch:
        short.apply_tactical_guard(current, frame=1100)
    tick(1191, 1)
    assert physical and physical[0][0] == 1191
    assert short.history[-1].get('earliest_ms') == sent.earliest_ms
    assert short.history[-1].get('latest_ms') == sent.latest_ms
    if strip_scheduled_interval:
        short.history[-1].pop('earliest_ms', None)
        short.history[-1].pop('latest_ms', None)
    if renew:
        short.publish(2, None, guard=current, captured_ms=1200)
        writer.pending = 2, Drive(view='pan', keys=[])
    elif not change_before_dispatch:
        short.apply_tactical_guard(current, frame=1200)
    tick(1230, 2 if renew else 1)
    tick(1320, 2 if renew else 1)
    assert physical == [(e.ms, e.key, e.down) for e in ep.edges]

    sample = NS(segment=1, frame=1330, ms=1330, loss=Loss(1300, 1300, 1330, 0.8, 0.65))
    ep.frames.extend([NS(segment=1, ms=900, loss=None), sample])
    ep.ages.append(18)
    evidence = capture_intervention(ep, sample, short.guard)
    timing = _proposal(evidence, 1010)
    before = Study(frame=820, at_ms=820, timing=previous, tested=1, passes=1, candidates=[])
    after = Study(frame=1300, at_ms=1300, timing=timing, tested=1, passes=1, candidates=[])
    reader = MoveClock([])
    reader._subject_scores(1330, 1330, 1, (), [before])
    assert parent_key in reader.proposals
    reader._subject_scores(1330, 1330, 1, (), [before, after])
    return evidence, timing, (parent_key not in reader.proposals)


@pytest.mark.parametrize(
    'name, sent, current, kwargs',
    [
        ('unchanged', ORIGINAL, ORIGINAL, {}),
        ('identical_republished', ORIGINAL, ORIGINAL, {'renew': True}),
        ('tactical_hold_after', ORIGINAL, OTHER_HOLD, {}),
        ('tactical_hold_before', ORIGINAL, OTHER_HOLD, {'change_before_dispatch': True}),
        ('republished_hold', ORIGINAL, OTHER_HOLD, {'renew': True}),
        ('tactical_interval', ORIGINAL, OTHER_LEAD, {}),
        ('new_chord', ORIGINAL, CHORD, {}),
        ('removed_chord', CHORD, ORIGINAL, {}),
        ('different_key', ORIGINAL, OTHER_KEY, {}),
        ('swapped_companion_as_new_primary', CHORD, OTHER_KEY, {}),
    ],
)
def test_complete_executed_trial_restores_original_plan_without_mixing(name, sent, current, kwargs):
    evidence, timing, replaced = _run_scheduled_plan_change(sent, current, **kwargs)
    assert evidence.response == ResponseWindow(
        control=sent.control, companion=sent.companion, hold_ms=sent.hold_ms,
        earliest_ms=sent.earliest_ms, latest_ms=sent.latest_ms,
    ), name
    assert evidence.press_lead_ms == 109 and not evidence.overlap and not evidence.missing_companion, name
    assert evidence.predicted_frame == 1040 and evidence.previous_request_ms == 110, name
    assert timing.finding == 'overlap_with_drop' and timing.target_lead_ms == 134 and replaced, name


@pytest.mark.parametrize(
    'name, sent, current, kwargs, expect_press, expect_finding',
    [
        ('tactical_hold_after', ORIGINAL, OTHER_HOLD, {}, 109, 'shared_or_confounded'),
        ('tactical_hold_before', ORIGINAL, OTHER_HOLD, {'change_before_dispatch': True}, 109, 'shared_or_confounded'),
        ('republished_hold', ORIGINAL, OTHER_HOLD, {'renew': True}, 109, 'shared_or_confounded'),
        ('tactical_interval', ORIGINAL, OTHER_LEAD, {}, 109, 'shared_or_confounded'),
        ('new_chord', ORIGINAL, CHORD, {}, 109, 'shared_or_confounded'),
        ('removed_chord', CHORD, ORIGINAL, {}, 109, 'shared_or_confounded'),
        ('different_key', ORIGINAL, OTHER_KEY, {}, None, 'no_press'),
    ],
)
def test_incomplete_conflicting_plan_never_supersedes_parent_or_claims_untested_chord(
    name, sent, current, kwargs, expect_press, expect_finding,
):
    evidence, timing, replaced = _run_scheduled_plan_change(
        sent, current, strip_scheduled_interval=True, **kwargs,
    )
    assert evidence.press_lead_ms == expect_press, name
    assert not evidence.missing_companion, name
    assert timing.finding == expect_finding and not replaced, name
    if expect_press is not None:
        assert evidence.predicted_frame == 1040 and evidence.previous_request_ms == 110, name


def test_unarmed_at_confirmation_does_not_restore_old_authorization():
    evidence, timing, replaced = _run_scheduled_plan_change(ORIGINAL, None)
    assert evidence.response is None and evidence.press_lead_ms is None
    assert timing.finding == 'no_response_plan' and not replaced


def test_ordinary_or_unrelated_other_key_actions_are_never_rebound():
    guard_v = GuardPlan(control='v', hold_ms=300, earliest_ms=160, latest_ms=60)
    seg = NS(loss=None, ms=900, segment=1)
    sample = NS(loss=Loss(1300, 1300, 1330, 0.8, 0.65), ms=1330, segment=1)

    # Ordinary chunk action on 'x' is NOT a timed_guard and must not be rebound onto guard 'v'.
    ep_chunk = NS(
        frames=[seg, sample],
        edges=[Edge(1191, 1, 'x', True, 0, 0, None, False, 'chunk')],
        ages=[18.0], player_trace=None, short=NS(history=[]),
    )
    ev_chunk = capture_intervention(ep_chunk, sample, guard_v)
    assert ev_chunk.response.control == 'v' and ev_chunk.press_lead_ms is None

    # Unrelated timed_guard on 'x' (contact error 594ms > 240ms) must not be rebound onto guard 'v'.
    stale_trial = dict(
        frame=1040, policy=1, reason='timed_guard', state='finished', move=3,
        control='x', companion=None, hold_ms=300, earliest_ms=160, latest_ms=60,
        sample_ms=1000, predicted_ms=706, lead_ms=110, impact_key='b' * 32, presses={'x': 1},
    )
    ep_far = NS(
        frames=[seg, sample],
        edges=[Edge(1191, 1, 'x', True, 0, 0, 1040, False, 'reflex:timed_guard')],
        ages=[18.0], player_trace=None, short=NS(history=[stale_trial]),
    )
    ev_far = capture_intervention(ep_far, sample, guard_v)
    assert ev_far.response.control == 'v' and ev_far.press_lead_ms is None

    # Half-present / invalid interval on a same-key trial is treated as a plan conflict, never verified.
    half_trial = dict(
        frame=1040, policy=1, reason='timed_guard', state='active', move=3,
        control='x', companion=None, hold_ms=300, earliest_ms=160,
        sample_ms=1040, predicted_ms=1300, lead_ms=110, impact_key='b' * 32, presses={'x': 1},
    )
    ep_half = NS(
        frames=[seg, sample],
        edges=[Edge(1191, 1, 'x', True, 0, 0, 1040, False, 'reflex:timed_guard')],
        ages=[18.0], player_trace=None, short=NS(history=[half_trial]),
    )
    ev_half = capture_intervention(ep_half, sample, ORIGINAL)
    assert ev_half.press_lead_ms == 109 and ev_half.overlap and ev_half.parent_key is None


def test_real_receipt_plan_mismatches_and_r171_f3752_clean_dual_key():
    # Real receipt 3ab3cf9d242f4cb5981ec9e659bde46c (r163 f8907): executed hold_ms=300 vs confirmation 420 (same policy 46).
    guard_r163 = GuardPlan(control='ctrl', hold_ms=420, earliest_ms=320, latest_ms=20)
    s_r163 = NS(loss=Loss(8907, 163108, 163207, 0.85, 0.725), ms=163207, segment=1)
    t_r163 = dict(
        frame=8887, policy=46, reason='timed_guard', state='finished', move=12,
        control='ctrl', companion=None, hold_ms=300, sample_ms=162758,
        predicted_ms=162875, lead_ms=70, first_press_delay_ms=63, presses={'ctrl': 1},
    )
    ep_r163 = NS(
        frames=[NS(loss=None, ms=162000, segment=1), s_r163],
        edges=[
            Edge(162821, 46, 'ctrl', True, 0, 0, 8887, False, 'reflex:timed_guard'),
            Edge(163124, 46, 'ctrl', False, 0, 0, None, False, 'reflex:timed_guard'),
        ],
        ages=[20.0], player_trace=None, short=NS(history=[t_r163]),
    )
    ev_r163 = capture_intervention(ep_r163, s_r163, guard_r163)
    assert ev_r163.press_lead_ms == 287 and ev_r163.release_lead_ms == -16
    assert ev_r163.predicted_frame == 8887 and ev_r163.predicted_error_ms == 233 and ev_r163.previous_request_ms == 70
    assert ev_r163.overlap and ev_r163.parent_key is None

    # Real receipt a3ab6c3ef54045a79eaa39497aa41ace (r165 f3611): executed hold=320, lead=250 > confirmation earliest=200.
    guard_r165 = GuardPlan(control='ctrl', hold_ms=260, earliest_ms=200, latest_ms=60)
    s_r165 = NS(loss=Loss(3611, 67428, 67461, 0.8, 0.65), ms=67461, segment=1)
    t_r165 = dict(
        frame=3584, policy=17, reason='timed_guard', state='finished', move=8,
        control='ctrl', companion=None, hold_ms=320, sample_ms=66934,
        predicted_ms=67311, lead_ms=250, first_press_delay_ms=140, presses={'ctrl': 1},
    )
    ep_r165 = NS(
        frames=[NS(loss=None, ms=66000, segment=1), s_r165],
        edges=[
            Edge(67074, 17, 'ctrl', True, 0, 0, 3584, False, 'reflex:timed_guard'),
            Edge(67398, 17, 'ctrl', False, 0, 0, None, False, 'reflex:timed_guard'),
        ],
        ages=[20.0], player_trace=None, short=NS(history=[t_r165]),
    )
    ev_r165 = capture_intervention(ep_r165, s_r165, guard_r165)
    assert ev_r165.press_lead_ms == 354 and ev_r165.release_lead_ms == 30
    assert ev_r165.predicted_frame == 3584 and ev_r165.predicted_error_ms == 117 and ev_r165.previous_request_ms == 250
    assert ev_r165.overlap and ev_r165.parent_key is None

    # Real recording 20261223_023734_487_r171 f3752: clean dual-key (d + shift) supersedes parent.
    parent_key = 'da24744dd8ca4778b97f54d7975c4a93'
    guard_r171 = GuardPlan(control='shift', companion='d', hold_ms=260, earliest_ms=220, latest_ms=50)
    s_r171 = NS(loss=Loss(3752, 66780, 66843, 0.725, 0.6125), ms=66843, segment=29)
    t_r171 = dict(
        frame=3722, policy=26, reason='timed_guard', state='active', move=None,
        impact_key=parent_key, control='shift', companion='d', hold_ms=260,
        sample_ms=66261, predicted_ms=66855, lead_ms=135, first_press_delay_ms=476,
        presses={'d': 1, 'shift': 1},
    )
    edges_r171 = [
        Edge(66246, 26, 'd', True, 0, 0, None, False, 'keys'),
        Edge(66728, 26, 'd', False, 0, 0, None, False, 'keys'),
        Edge(66737, 26, 'd', True, 0, 0, 3722, False, 'reflex:timed_guard'),
        Edge(66748, 26, 'shift', True, 0, 0, 3722, False, 'reflex:timed_guard'),
    ]
    trace = PlayerTimeline(['d', 'shift'])
    trace.sample(dict(available=True, events=[]), 66843)
    ep_r171 = NS(
        frames=[NS(loss=None, ms=66000, segment=29), s_r171],
        edges=edges_r171, ages=[20.0], player_trace=trace, short=NS(history=[t_r171]),
    )
    ev_r171 = capture_intervention(ep_r171, s_r171, guard_r171)
    assert ev_r171.press_lead_ms == 32 and ev_r171.release_lead_ms is None
    assert not ev_r171.overlap and not ev_r171.missing_companion
    assert ev_r171.predicted_frame == 3722 and ev_r171.predicted_error_ms == -75
    assert ev_r171.previous_request_ms == 135 and ev_r171.parent_key == parent_key
    timing_r171 = _proposal(ev_r171, 3722, horizon_ms=594)
    assert timing_r171.finding == 'overlap_with_drop'
    parent_study = Study(
        frame=3396, at_ms=62444, tested=1, passes=1, candidates=[],
        timing=timing_r171.model_copy(update={'evidence': ev_r171.model_copy(update={'key': parent_key, 'parent_key': None})}),
    )
    child_study = Study(frame=3752, at_ms=66780, tested=1, passes=1, candidates=[], timing=timing_r171)
    clock = MoveClock([])
    clock._subject_scores(3756, 66843, 29, (), [parent_study, child_study])
    assert parent_key not in clock.proposals
