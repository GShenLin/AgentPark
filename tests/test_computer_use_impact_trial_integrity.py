"""Independent regressions for executed-trial internal consistency and missing/corrupted field handling."""
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.impact_evidence import capture_intervention
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.recording_types import Edge
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow, TimingProposal
from src.computer_use.realtime.move_clock import Forecast, GuardFallback, GuardPlan, MoveClock
from src.computer_use.realtime.phase_match import Study
from src.computer_use.realtime.player_evidence import PlayerTimeline
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.replay_kernel import propose_timing
from src.computer_use.realtime.resource_signal import Loss

PARENT_KEY = 'b' * 32


def _proposal(evidence: ImpactEvidence, anchor: int, horizon_ms: int = 420) -> TimingProposal:
    return TimingProposal.model_validate(
        propose_timing(evidence.model_dump(), [dict(anchor=anchor, lead_ms=horizon_ms)])
    )


def _run_trial_case(
    *,
    early: str | None = None,
    swap: bool = True,
    fallback: bool = False,
    chord: bool = False,
    lag: int = 0,
    remove: tuple[str, ...] = (),
    mutate: dict | None = None,
):
    """Drive real DriveScheduler + ShortHorizon + Episode + PlayerTimeline + Study + MoveClock."""
    physical: list[tuple[int, str, bool]] = []
    clock = [1.0]
    controls = ('q', 'e', 'f', 'j', 'k')
    device = NS(
        verify_reflex=lambda *args: True,
        check=lambda: None,
        reflex_edge=lambda key, down: physical.append((round(clock[0] * 1000), key, down)),
        relinquish_reflex=lambda key: None,
    )
    inputs = NS(dispatched=lambda *args: None, relinquish=lambda held: None, player=None)
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=1280, height=720), controls=list(controls))
    ep = Episode((1280, 720), None, (), frozenset(), set(controls))
    sh = ep.short
    writer = DriveScheduler(device, inputs, 0.0, scope, clock=lambda: clock[0], short=sh)

    def tick(ms: int, generation: int = 1) -> None:
        clock[0] = ms / 1000.0
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=generation, offset=None)
        sig = Signal(revision=1, seq=ms, captured=clock[0], arrived=clock[0], since=1.0, streak=2, match=match, controls=())
        writer.tick(sig, 1, Tuning(), lambda: False)

    plan = GuardPlan(
        control='j', companion='f' if chord else None, hold_ms=300, earliest_ms=160, latest_ms=60,
        fallback=GuardFallback(control='k', companion='q', hold_ms=180),
    )
    current = GuardPlan(control='e', hold_ms=60, earliest_ms=350, latest_ms=250) if swap else plan
    sh.publish(1, None, guard=plan, captured_ms=990)
    writer.pending = 1, Drive(view='pan', keys=[early] if early else [], keys_ms=50 if early else None)
    tick(1000, 1)
    tick(1060, 1)

    parent_win = ResponseWindow(control=plan.control, companion=plan.companion, hold_ms=300, earliest_ms=160, latest_ms=60)
    parent = _proposal(ImpactEvidence(key=PARENT_KEY, response=parent_win, before=0.9, after=0.8, reaction_ms=18), 400)
    forecast = Forecast(None, 1080, 1080, 1300, 0.91, 1.0, False, source='impact', subject=1, impact_key=PARENT_KEY)
    sh.offer_contact(forecast, parent, 1, 1.08, writer.control_epoch)
    assert sh.appointment and sh.appointment.lead == 110
    if swap:
        sh.apply_tactical_guard(current, frame=1100)
    if fallback:
        sh.state_reading = writer.control_epoch, 1.18, frozenset({'j'})
    tick(1191, 1)
    if swap:
        sh.publish(2, None, guard=current, captured_ms=1200)
        writer.pending = 2, Drive(view='pan', keys=[])
    for ms in (1220, 1260, 1300, 1330):
        tick(ms, 2 if swap else 1)
    assert [(e.ms, e.key, e.down) for e in ep.edges] == physical

    trial, = sh.history
    for field in remove:
        trial.pop(field)
    if mutate:
        trial.update(mutate)

    sample = NS(segment=1, frame=1330, ms=1330, loss=Loss(1300, 1300, 1330, 0.8, 0.65))
    ep.frames.extend([NS(segment=1, ms=900, loss=None), sample])
    ep.ages.append(18)
    trace = PlayerTimeline(list(controls))
    trace.sample(dict(available=True, events=[]), 1330 - lag)
    ep.player_trace = trace

    ev = capture_intervention(ep, sample, sh.guard)
    prop = _proposal(ev, 1010)
    left = Study(frame=820, at_ms=820, timing=parent, tested=1, passes=1, candidates=[])
    right = Study(frame=1300, at_ms=1300, timing=prop, tested=1, passes=1, candidates=[])
    reader = MoveClock([])
    reader._subject_scores(1330, 1330, 1, (), [left])
    assert PARENT_KEY in reader.proposals
    reader._subject_scores(1330, 1330, 1, (), [left, right])
    return ev, prop, (PARENT_KEY not in reader.proposals)


def test_spent_ordinary_key_parity_including_chord_and_1ms_player_lag():
    pairs = [
        (dict(), dict(early='e')),
        (dict(chord=True), dict(early='e', chord=True)),
        (dict(fallback=True), dict(early='e', fallback=True)),
        (dict(swap=False, fallback=True), dict(swap=False, early='j', fallback=True)),
        (dict(lag=1), dict(early='e', lag=1)),
    ]
    for base_kw, prior_kw in pairs:
        ev_a, prop_a, rep_a = _run_trial_case(**base_kw)
        ev_b, prop_b, rep_b = _run_trial_case(**prior_kw)
        assert ev_a.response == ev_b.response
        assert (ev_a.press_lead_ms, ev_a.release_lead_ms, ev_a.overlap, ev_a.predicted_frame, ev_a.previous_request_ms) == (
            ev_b.press_lead_ms, ev_b.release_lead_ms, ev_b.overlap, ev_b.predicted_frame, ev_b.previous_request_ms,
        )
        assert (prop_a.finding, prop_a.target_lead_ms, rep_a) == (prop_b.finding, prop_b.target_lead_ms, rep_b)
        if base_kw.get('lag'):
            assert prop_b.finding == 'shared_or_confounded' and not rep_b
        else:
            assert prop_b.finding == 'overlap_with_drop' and rep_b


def test_executed_trial_internal_bounds_consistency_and_boundary_equality():
    # Request outside trial's own bounds (250 not in [60, 160]) -> confounded, never supersedes parent.
    ev_over, prop_over, rep_over = _run_trial_case(swap=False, mutate={'lead_ms': 250})
    assert ev_over.response == ResponseWindow(control='j', companion=None, hold_ms=300, earliest_ms=160, latest_ms=60)
    assert ev_over.press_lead_ms == 109 and ev_over.predicted_frame == 1080 and ev_over.predicted_error_ms == 0
    assert ev_over.previous_request_ms == 250 and ev_over.overlap and ev_over.parent_key is None
    assert prop_over.finding == 'shared_or_confounded' and not rep_over

    # Trial's own bounds exclude its request (110 not in [250, 350]) even after swap -> confounded, retains press/error.
    ev_excl, prop_excl, rep_excl = _run_trial_case(swap=True, mutate={'latest_ms': 250, 'earliest_ms': 350})
    assert ev_excl.response == ResponseWindow(control='j', companion=None, hold_ms=300, earliest_ms=350, latest_ms=250)
    assert ev_excl.press_lead_ms == 109 and ev_excl.predicted_frame == 1080 and ev_excl.predicted_error_ms == 0
    assert ev_excl.previous_request_ms == 110 and ev_excl.overlap and ev_excl.parent_key is None
    assert prop_excl.finding == 'shared_or_confounded' and not rep_excl

    # Exact boundary equality (lead_ms == latest_ms or lead_ms == earliest_ms) remains valid even after swap.
    for boundary in (60, 160):
        ev_eq, prop_eq, rep_eq = _run_trial_case(swap=True, mutate={'lead_ms': boundary})
        assert ev_eq.press_lead_ms == 109 and ev_eq.previous_request_ms == boundary
        assert not ev_eq.overlap and ev_eq.parent_key == PARENT_KEY
        assert prop_eq.finding == 'overlap_with_drop' and rep_eq

    # Invalid lead_ms types (bool or negative) are rejected as conflicts without fabricating previous_request_ms.
    for bad_lead in (-5, True):
        ev_bad, prop_bad, rep_bad = _run_trial_case(swap=False, mutate={'lead_ms': bad_lead})
        assert ev_bad.press_lead_ms == 109 and ev_bad.previous_request_ms is None
        assert ev_bad.overlap and ev_bad.parent_key is None
        assert prop_bad.finding == 'shared_or_confounded' and not rep_bad


def test_actual_press_lead_outside_bounds_still_valid_when_request_inside_sent_bounds():
    # Actual press lead (200 early or -20 late) is NOT checked against [latest_ms, earliest_ms] = [60, 160].
    seg = NS(loss=None, ms=900, segment=1)
    sample = NS(loss=Loss(1300, 1300, 1330, 0.8, 0.65), ms=1330, segment=1)
    confirmation_guard = GuardPlan(control='e', hold_ms=60, earliest_ms=350, latest_ms=250)
    trace = PlayerTimeline(['j', 'e'])
    trace.sample(dict(available=True, events=[]), 1330)
    for press_ms, expected_lead, expected_finding in ((1100, 200, 'overlap_with_drop'), (1320, -20, 'late')):
        trial = dict(
            frame=1080, policy=1, reason='timed_guard', state='active', move=None,
            control='j', companion=None, hold_ms=300, earliest_ms=160, latest_ms=60,
            sample_ms=1080, predicted_ms=1300, lead_ms=110, impact_key=PARENT_KEY, presses={'j': 1},
        )
        ep = NS(
            frames=[seg, sample],
            edges=[Edge(press_ms, 1, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard')],
            ages=[18.0], player_trace=trace, short=NS(history=[trial]),
        )
        ev = capture_intervention(ep, sample, confirmation_guard)
        assert ev.response == ResponseWindow(control='j', companion=None, hold_ms=300, earliest_ms=160, latest_ms=60)
        assert ev.press_lead_ms == expected_lead and not ev.overlap and ev.parent_key == PARENT_KEY
        assert _proposal(ev, 1010).finding == expected_finding


@pytest.mark.parametrize(
    'name, kwargs, expect_pred, expect_req, expect_finding',
    [
        ('missing_lead_unchanged', dict(swap=False, remove=('lead_ms',)), 1080, None, 'overlap_with_drop'),
        ('missing_lead_swapped', dict(swap=True, remove=('lead_ms',)), 1080, None, 'overlap_with_drop'),
        ('missing_move', dict(swap=False, remove=('move',)), 1080, 110, 'overlap_with_drop'),
        ('bool_move', dict(swap=False, mutate={'move': True}), 1080, 110, 'overlap_with_drop'),
        ('missing_frame', dict(swap=False, remove=('frame',)), None, None, 'overlap_with_drop'),
        ('missing_policy', dict(swap=False, remove=('policy',)), None, None, 'overlap_with_drop'),
        ('bool_frame', dict(swap=False, mutate={'frame': True}), None, None, 'overlap_with_drop'),
        ('bool_policy', dict(swap=False, mutate={'policy': True}), None, None, 'overlap_with_drop'),
        ('negative_count', dict(swap=False, mutate={'presses': {'j': -1}}), None, None, 'overlap_with_drop'),
        ('bool_count', dict(swap=False, mutate={'presses': {'j': True}}), None, None, 'overlap_with_drop'),
        ('zero_count', dict(swap=False, mutate={'presses': {'j': 0}}), None, None, 'overlap_with_drop'),
        ('bad_companion_count', dict(swap=False, chord=True, mutate={'presses': {'j': 1, 'f': -1}}), None, None, 'overlap_with_drop'),
        ('bool_companion_count', dict(swap=False, chord=True, mutate={'presses': {'j': 1, 'f': True}}), None, None, 'overlap_with_drop'),
        ('partial_bounds', dict(swap=False, remove=('earliest_ms',)), 1080, 110, 'shared_or_confounded'),
        ('missing_hold_with_explicit_bounds', dict(swap=False, remove=('hold_ms',)), 1080, 110, 'shared_or_confounded'),
        ('bool_hold_with_explicit_bounds', dict(swap=False, mutate={'hold_ms': True}), 1080, 110, 'shared_or_confounded'),
    ],
)
def test_missing_or_corrupted_trial_fields_never_crash_fabricate_or_supersede(
    name, kwargs, expect_pred, expect_req, expect_finding,
):
    ev, prop, replaced = _run_trial_case(**kwargs)
    assert ev.press_lead_ms == 109 and ev.release_lead_ms is None, name
    assert ev.predicted_frame == expect_pred and ev.previous_request_ms == expect_req, name
    assert ev.parent_key is None and prop.finding == expect_finding and not replaced, name
    if name in ('missing_move', 'bool_move'):
        assert ev.predicted_move is None, name
