"""Portable regressions: two-trial competition with explicit malformed bounds on A and full/legacy B."""
from copy import deepcopy
from dataclasses import replace

import pytest

from src.computer_use.fast_actor.learning import motor_learning
from src.computer_use.fast_actor.learning.impact_evidence import capture_intervention
from src.computer_use.fast_actor.learning.recording_types import Clip, Sample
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

PARENT_A = 'a' * 32
PARENT_B = 'b' * 32
VIEW = View(anchor=880, subject=1, lead_ms=420, span_ms=120, poses='15' * 600, threshold=0.28, margin=0.15)
JPEGS = [s.jpeg for s in _combo_clip().samples]
STRIKE = _strike(None, 1080, 1300)


def _propose(ev: ImpactEvidence) -> TimingProposal:
    return TimingProposal.model_validate(propose_timing(ev.model_dump(), [VIEW.model_dump()]))


def _offer(h, plan: GuardPlan, key: str, sample: int, contact: int, due: int):
    win = ResponseWindow(**{k: getattr(plan, k) for k in ResponseWindow.model_fields})
    prop = _propose(ImpactEvidence(key=key, response=win, before=0.9, after=0.8, reaction_ms=18))
    fc = Forecast(None, sample, sample, contact, 0.91, 1.0, False, source='impact', subject=1, impact_key=key)
    sh = h.episode.short
    sh.apply_tactical_guard(plan, frame=sample - 1)
    sh.offer_contact(fc, prop, 1, sample / 1000, h.writer.control_epoch)
    assert sh.appointment and sh.appointment.due_ms == due
    return prop, fc


def _learn_next(clip: Clip, plan: GuardPlan) -> tuple[int, int | None, int]:
    motor = motor_learning.MotorMemory()
    motor.advance(clip, [STRIKE], fingerprint(clip))
    assert len(motor.moves) == 1
    move = motor.moves[0]
    next_h = _make_harness()
    sh = next_h.episode.short
    sh.publish(1, None, guard=plan, captured_ms=1900)
    sh.offer_contact(Forecast(move.number, 2000, 2000, 2420, 0.91, 1.0, False, subject=1), move, 1, 2.0, next_h.writer.control_epoch)
    assert sh.appointment and not next_h.physical
    return len(move.timing_experiments), move.experiment(plan, available_ms=420), sh.appointment.lead


def _damage(trial: dict, which: str) -> None:
    if which == 'valid':
        return
    if which == 'absent':
        del trial['earliest_ms'], trial['latest_ms']
    elif which == 'null':
        trial.update(earliest_ms=None, latest_ms=None)
    elif which == 'null_e':
        del trial['latest_ms']
        trial['earliest_ms'] = None
    elif which == 'null_l':
        del trial['earliest_ms']
        trial['latest_ms'] = None
    elif which == 'partial':
        del trial['latest_ms']
    elif which == 'inverted':
        trial.update(earliest_ms=100, latest_ms=160)
    else:
        raise AssertionError(which)


def _run_two_trial_case(mode: str, role: str, sample: int, swap: bool, which: str, *, legacy_b: bool = False):
    h = _make_harness()
    ep, sh = h.episode, h.episode.short
    keys = {'solo': ('j',), 'chord': ('f', 'j'), 'fallback': ('q', 'k')}[mode]
    primary = keys[-1]
    first = {'other': 'q' if mode == 'chord' else 'f', 'same': primary, 'partner': keys[0]}[role]
    early = GuardPlan(control=first, hold_ms=55, earliest_ms=160, latest_ms=100)
    later = GuardPlan(
        control='j', companion='f' if mode == 'chord' else None, hold_ms=300, earliest_ms=160, latest_ms=60,
        fallback=GuardFallback(control='k', companion='q', hold_ms=180),
    )
    sh.publish(1, None, guard=early, captured_ms=990)
    h.writer.pending = 1, Drive(view='pan', keys=[])
    h.tick(1000)
    p1, f1 = _offer(h, early, PARENT_A, 1005, 1200, 1070)
    h.tick(1060)
    h.tick(1071)
    if sample > 1130:
        h.tick(1130)
    p2, f2 = _offer(h, later, PARENT_B, sample, 1300, 1190)
    if sample <= 1130:
        h.tick(1130)
    h.tick(1170)
    if mode == 'fallback':
        sh.state_reading = h.writer.control_epoch, 1.18, frozenset({'j'})
    h.tick(1191)
    if swap:
        sh.apply_tactical_guard(GuardPlan(control='e', hold_ms=80, earliest_ms=160, latest_ms=60), frame=1200)
    for ms in (1250, 1300, 1330):
        h.tick(ms)
    one, two = sh.history
    _damage(one, which)
    if legacy_b:
        _damage(two, 'absent')
        for field in ('primary_presses', 'primary_beats', 'primary_yielded'):
            del two[field]
    saved = deepcopy(tuple(sh.history))
    loss = Loss(1300, 1300, 1330, 0.8, 0.65)
    times = sorted({1300 + (i - 18) * 30 for i in range(1, 34)} | {1005, 1080, 1130, 1140})
    samples = tuple(
        Sample(ms, ms, 1, JPEGS[i % len(JPEGS)], 0.8 if ms < 1300 else 0.65, loss if ms == 1330 else None, Motion(), 1)
        for i, ms in enumerate(times)
    )
    ep.frames.extend(s for s in samples if s.ms <= 1330)
    ep.ages.append(18)
    tr = PlayerTimeline(['j', 'f', 'q', 'k', 'e'])
    tr.sample(dict(available=True, events=[]), 1330)
    ep.player_trace = tr
    ev = capture_intervention(ep, ep.frames[-1], sh.guard)
    child = Study(frame=1300, at_ms=1300, timing=_propose(ev), tested=1, passes=1, candidates=[VIEW])
    parents = [Study(frame=ms, at_ms=ms, timing=p, tested=1, passes=1, candidates=[]) for ms, p in ((790, p1), (820, p2))]
    clock = MoveClock([])
    clock._subject_scores(1330, 1330, 1, (), parents + [child])
    assert PARENT_A in clock.proposals
    removed = PARENT_B not in clock.proposals
    clip = Clip(samples, tuple(ep.edges), (), saved, forecasts=(f1, f2), studies=(child,))
    next_plan = GuardPlan(control=primary, companion=two['companion'], hold_ms=two['hold_ms'], earliest_ms=160, latest_ms=60)
    baseline = _learn_next(replace(clip, studies=()), next_plan)
    outcome = _learn_next(clip, next_plan)
    return ev, child.timing, removed, baseline, outcome, primary, two['companion'], two['hold_ms']


@pytest.mark.parametrize('mode,role,swap', [
    ('solo', 'other', False),
    ('solo', 'same', True),
    ('chord', 'partner', False),
    ('chord', 'same', True),
    ('fallback', 'other', False),
    ('fallback', 'partner', True),
])
@pytest.mark.parametrize('sample', [1080, 1130, 1140])
@pytest.mark.parametrize('which', ['valid', 'null', 'null_e', 'null_l', 'partial', 'inverted', 'absent'])
def test_competing_trial_with_malformed_bounds_respects_release_vs_sample_boundary(mode, role, swap, sample, which):
    ev, timing, removed, baseline, outcome, primary, comp, hold = _run_two_trial_case(mode, role, sample, swap, which)
    assert baseline == (0, 110, 110)
    assert (ev.response.control, ev.response.companion, ev.response.hold_ms, ev.response.earliest_ms, ev.response.latest_ms) == (
        primary, comp, hold, 160, 60,
    )
    assert (ev.press_lead_ms, ev.release_lead_ms, ev.predicted_frame, ev.predicted_error_ms, ev.previous_request_ms) == (
        109, None, sample, 0, 110,
    )
    shared = sample <= 1130 and which != 'absent'
    if shared:
        assert ev.overlap and ev.parent_key is None and not removed
        assert (timing.finding, timing.next_test) == ('shared_or_confounded', 'isolate_control')
        assert outcome == baseline
    else:
        assert not ev.overlap and ev.parent_key == PARENT_B and removed
        assert (timing.finding, timing.next_test) == ('overlap_with_drop', 'vary_lead')
        assert outcome == (1, 134, 134)


@pytest.mark.parametrize('mode,role', [('solo', 'other'), ('chord', 'other'), ('solo', 'same')])
@pytest.mark.parametrize('sample', [1080, 1130, 1140])
@pytest.mark.parametrize('which', ['valid', 'null', 'null_e', 'null_l', 'partial', 'inverted', 'absent'])
def test_legacy_later_trial_uses_unified_competition_timing_against_valid_or_malformed_earlier_trial(mode, role, sample, which):
    ev, timing, removed, baseline, outcome, primary, comp, hold = _run_two_trial_case(
        mode, role, sample, False, which, legacy_b=True,
    )
    assert baseline == (0, 110, 110)
    assert (ev.response.control, ev.response.companion, ev.response.hold_ms) == (primary, comp, hold)
    assert (ev.press_lead_ms, ev.release_lead_ms, ev.predicted_frame, ev.predicted_error_ms, ev.previous_request_ms) == (
        109, None, sample, 0, 110,
    )
    shared = sample <= 1130 and which != 'absent'
    if shared:
        assert ev.overlap and ev.parent_key is None and not removed
        assert (timing.finding, timing.next_test) == ('shared_or_confounded', 'isolate_control')
        assert outcome == baseline
    else:
        assert not ev.overlap and ev.parent_key == PARENT_B and removed
        assert (timing.finding, timing.next_test) == ('overlap_with_drop', 'vary_lead')
        assert outcome == (1, 134, 134)
