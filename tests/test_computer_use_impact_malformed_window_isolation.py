"""Portable regressions: explicit invalid trial bounds never pollute an unpressed confirmation key's next trial."""
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning import motor_learning
from src.computer_use.fast_actor.learning.impact_evidence import capture_intervention
from src.computer_use.fast_actor.learning.recording_types import Clip, Edge, Sample
from src.computer_use.fast_actor.learning.replay import fingerprint
from src.computer_use.realtime.drive_contracts import Drive
from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow, TimingProposal
from src.computer_use.realtime.move_clock import Forecast, GuardFallback, GuardPlan, MoveClock
from src.computer_use.realtime.phase_match import Study, View
from src.computer_use.realtime.player_evidence import PlayerTimeline
from src.computer_use.realtime.replay_kernel import propose_timing
from src.computer_use.realtime.resource_signal import Loss
from src.computer_use.realtime.trajectory import Motion
from tests.test_computer_use_edge_ownership import _make_harness
from tests.test_computer_use_multihit_attribution import _combo_clip, _strike

PARENT = 'b' * 32
VIEW = View(anchor=880, subject=1, lead_ms=420, span_ms=120, poses='15' * 600, threshold=0.28, margin=0.15)
JPEGS = [s.jpeg for s in _combo_clip().samples]
STRIKE = _strike(None, 1080, 1300)


def _propose(ev: ImpactEvidence) -> TimingProposal:
    return TimingProposal.model_validate(propose_timing(ev.model_dump(), [VIEW.model_dump()]))


def _learn_next_appointment(clip: Clip, plan: GuardPlan) -> tuple[int, int | None, int]:
    motor = motor_learning.MotorMemory()
    motor.advance(clip, [STRIKE], fingerprint(clip))
    assert len(motor.moves) == 1
    move = motor.moves[0]
    next_h = _make_harness()
    sh = next_h.episode.short
    sh.publish(1, None, guard=plan, captured_ms=1900)
    fc = Forecast(move.number, 2000, 2000, 2420, 0.91, 1.0, False, subject=1)
    sh.offer_contact(fc, move, 1, 2.0, next_h.writer.control_epoch)
    assert sh.appointment is not None and not next_h.physical
    return len(move.timing_experiments), move.experiment(plan, available_ms=420), sh.appointment.lead


def _run_link_case(mode: str, swap: bool, mutation: str, *, lag: int = 0, rejected: bool = False):
    h = _make_harness()
    ep, sh = h.episode, h.episode.short
    plan = GuardPlan(
        control='j', companion='f' if mode == 'chord' else None, hold_ms=300, earliest_ms=160, latest_ms=60,
        fallback=GuardFallback(control='k', companion='q', hold_ms=180),
    )
    current = GuardPlan(control='e', hold_ms=80, earliest_ms=160, latest_ms=60) if swap else plan
    sh.publish(1, None, guard=plan, captured_ms=990)
    h.writer.pending = 1, Drive(view='pan', keys=[])
    h.tick(1000)
    h.tick(1060)
    parent = _propose(ImpactEvidence(
        key=PARENT, response=ResponseWindow(**{k: getattr(plan, k) for k in ResponseWindow.model_fields}),
        before=0.9, after=0.8, reaction_ms=18,
    ))
    fc = Forecast(None, 1080, 1080, 1300, 0.91, 1.0, False, source='impact', subject=1, impact_key=PARENT)
    sh.offer_contact(fc, parent, 1, 1.08, h.writer.control_epoch)
    if swap:
        sh.apply_tactical_guard(current, frame=1100)
    if rejected:
        sh.state_reading = h.writer.control_epoch, 1.18, frozenset({'j', 'k'})
    elif mode == 'fallback':
        sh.state_reading = h.writer.control_epoch, 1.18, frozenset({'j'})
    h.tick(1191)
    if swap:
        sh.publish(2, None, guard=current, captured_ms=1200)
        h.writer.pending = 2, Drive(view='pan', keys=[])
    for ms in (1220, 1260, 1300, 1330):
        h.tick(ms, 2 if swap else 1)
    trial, = sh.history
    sent = () if rejected else tuple({'solo': ['j'], 'chord': ['f', 'j'], 'fallback': ['q', 'k']}[mode])
    if mutation == 'explicit_null':
        trial.update(earliest_ms=None, latest_ms=None)
    elif mutation == 'only_null_earliest':
        del trial['latest_ms']
        trial['earliest_ms'] = None
    elif mutation == 'only_null_latest':
        del trial['earliest_ms']
        trial['latest_ms'] = None
    elif mutation == 'partial':
        del trial['latest_ms']
    elif mutation == 'inverted':
        trial.update(earliest_ms=60, latest_ms=160)
    elif mutation == 'absent':
        del trial['earliest_ms'], trial['latest_ms']
    elif mutation == 'bad_role':
        trial['primary_presses'] = {}
    loss = Loss(1300, 1300, 1330, 0.8, 0.65)
    times = sorted([1300 + (i - 18) * 30 for i in range(1, 34)] + [1080])
    samples = tuple(
        Sample(ms, ms, 1 if not swap or ms < 1200 else 2, JPEGS[i % len(JPEGS)],
               0.8 if ms < 1300 else 0.65, loss if ms == 1330 else None, Motion(), 1)
        for i, ms in enumerate(times)
    )
    ep.frames.extend(s for s in samples if s.ms <= 1330)
    ep.ages.append(18)
    tr = PlayerTimeline(['j', 'f', 'q', 'k', 'e'])
    tr.sample(dict(available=True, events=[]), 1330 - lag)
    ep.player_trace = tr
    ev = capture_intervention(ep, ep.frames[-1], sh.guard)
    prop = _propose(ev)
    child = Study(frame=1300, at_ms=1300, timing=prop, tested=1, passes=1, candidates=[VIEW])
    left = Study(frame=820, at_ms=820, timing=parent, tested=1, passes=1, candidates=[])
    clock = MoveClock([])
    clock._subject_scores(1330, 1330, 1, (), [left, child])
    removed = PARENT not in clock.proposals
    clip = Clip(samples, tuple(ep.edges), (), (dict(trial),), forecasts=(fc,), studies=(child,))
    baseline = _learn_next_appointment(replace(clip, studies=()), current)
    outcome = _learn_next_appointment(clip, current)
    return ev, prop, removed, sent, baseline, outcome


@pytest.mark.parametrize('mode,swap', [
    ('solo', True), ('chord', True), ('fallback', True), ('fallback', False),
])
@pytest.mark.parametrize('mutation', ['explicit_null', 'only_null_earliest', 'only_null_latest', 'partial', 'inverted'])
def test_explicit_invalid_bounds_after_swap_or_fallback_never_pollute_confirmation_key(mode, swap, mutation):
    ev, prop, removed, sent, baseline, outcome = _run_link_case(mode, swap, mutation)
    assert baseline == (0, 110, 110)
    assert ev.response.control not in sent and ev.press_lead_ms is None
    assert ev.overlap and ev.parent_key is None and not removed
    assert (prop.finding, prop.next_test) == ('shared_or_confounded', 'isolate_control')
    assert outcome == baseline


@pytest.mark.parametrize('mode,swap,mutation,lag,rejected', [
    ('solo', False, 'valid', 0, False),
    ('solo', True, 'valid', 0, False),
    ('fallback', False, 'valid', 0, False),
    ('solo', False, 'absent', 0, False),
    ('solo', True, 'absent', 0, False),
    ('fallback', False, 'absent', 0, False),
    ('solo', True, 'bad_role', 0, False),
    ('solo', True, 'explicit_null', 1, False),
    ('solo', True, 'explicit_null', 0, True),
    ('chord', False, 'explicit_null', 0, True),
])
def test_valid_absent_role_lag_and_rejected_controls_preserve_semantics(mode, swap, mutation, lag, rejected):
    ev, prop, removed, sent, baseline, outcome = _run_link_case(mode, swap, mutation, lag=lag, rejected=rejected)
    assert baseline == (0, 110, 110)
    if rejected:
        assert not ev.overlap and ev.press_lead_ms is None and not removed
        assert (prop.finding, prop.next_test) == ('no_press', 'first_trial') and outcome[0] == 1
    elif mutation in ('bad_role', 'explicit_null') or lag > 0:
        assert ev.overlap and not removed and outcome == baseline
        assert (prop.finding, prop.next_test) == ('shared_or_confounded', 'isolate_control')
    elif mutation == 'valid' or (not swap and mode != 'fallback'):
        assert removed and ev.parent_key == PARENT and ev.press_lead_ms == 109 and not ev.overlap
    else:
        assert not removed and not ev.overlap and ev.press_lead_ms is None and prop.finding == 'no_press'


def test_malformed_bounds_respect_consumption_segment_alignment_and_real_current_press():
    confirm = GuardPlan(control='e', hold_ms=80, earliest_ms=160, latest_ms=60)
    base_trial = dict(
        reason='timed_guard', state='finished', frame=1080, sample_ms=1080, predicted_ms=1300,
        move=None, policy=1, control='j', companion=None, hold_ms=300, earliest_ms=None, latest_ms=None,
        lead_ms=110, impact_key=PARENT, presses={'j': 1}, primary_presses={'j': 1}, primary_beats=[0], primary_yielded=[],
    )
    seg1 = NS(loss=None, ms=900, segment=1)
    drop = NS(loss=Loss(1300, 1300, 1330, 0.8, 0.65), ms=1330, segment=1)

    # 1. Consumed malformed trial (released after prior drop confirmation) does NOT confound current drop.
    prior = NS(loss=Loss(1210, 1210, 1240, 0.9, 0.8), ms=1240, segment=1)
    ep_cons = NS(
        frames=[seg1, prior, drop],
        edges=[Edge(1191, 1, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard'),
               Edge(1250, 1, 'j', False, 0, 0, None, False, 'reflex:timed_guard')],
        ages=[18.0], player_trace=None, short=NS(history=[dict(base_trial, predicted_ms=1210)]), inputs_truncated=False,
    )
    ev_cons = capture_intervention(ep_cons, drop, confirm)
    assert not ev_cons.overlap and ev_cons.press_lead_ms is None

    # 2. Previous-segment malformed trial (released before seg2) does NOT confound new-segment drop.
    seg2 = NS(loss=None, ms=1260, segment=2)
    drop2 = NS(loss=Loss(1300, 1300, 1330, 0.8, 0.65), ms=1330, segment=2)
    ep_seg = NS(
        frames=[seg1, seg2, drop2],
        edges=[Edge(1191, 1, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard'),
               Edge(1250, 1, 'j', False, 0, 0, None, False, 'reflex:timed_guard')],
        ages=[18.0], player_trace=None, short=NS(history=[base_trial]), inputs_truncated=False,
    )
    ev_seg = capture_intervention(ep_seg, drop2, confirm)
    assert not ev_seg.overlap and ev_seg.press_lead_ms is None

    # 3. Misaligned (far-future) malformed trial (> 240ms away) does NOT confound current drop.
    ep_far = NS(
        frames=[seg1, drop],
        edges=[Edge(1191, 1, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard')],
        ages=[18.0], player_trace=None, short=NS(history=[dict(base_trial, predicted_ms=1700)]), inputs_truncated=False,
    )
    ev_far = capture_intervention(ep_far, drop, confirm)
    assert not ev_far.overlap and ev_far.press_lead_ms is None

    # 4. Real current press on confirmation key 'e' alongside aligned malformed 'j' keeps 'e' press lead and marks overlap.
    ep_both = NS(
        frames=[seg1, drop],
        edges=[
            Edge(1191, 1, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard'),
            Edge(1250, 1, 'j', False, 0, 0, None, False, 'reflex:timed_guard'),
            Edge(1260, 2, 'e', True, 0, 0, None, False, 'keys'),
        ],
        ages=[18.0], player_trace=None, short=NS(history=[base_trial]), inputs_truncated=False,
    )
    ev_both = capture_intervention(ep_both, drop, confirm)
    assert ev_both.response.control == 'e' and ev_both.press_lead_ms == 40 and ev_both.overlap and ev_both.parent_key is None
