"""Portable regressions: cross-policy second beat covering a drop retains beat-2 timing and resists third-input hijacking."""
from collections import Counter
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.impact_evidence import capture_intervention
from src.computer_use.fast_actor.learning.recording_types import Edge, Sample
from src.computer_use.realtime.drive_contracts import Drive
from src.computer_use.realtime.impact import TimingProposal
from src.computer_use.realtime.move_clock import Forecast, GuardPlan, Move, Prefix
from src.computer_use.realtime.move_playbook import CounterBeat, MoveCounter
from src.computer_use.realtime.phase_match import Study
from src.computer_use.realtime.replay_kernel import propose_timing
from src.computer_use.realtime.resource_signal import Loss, ResourceHistory
from src.computer_use.realtime.trajectory import Motion
from tests.test_computer_use_edge_ownership import _make_harness


def _publish(h, gen: int, plan: GuardPlan, ms: int) -> None:
    writer = h.writer
    h.episode.short.publish(gen, None, guard=plan, captured_ms=ms - 1)
    writer.pending = gen, Drive(view='pan', keys=[])
    writer.pending_source = (ms - 1, True)
    writer.pending_observed_ms = ms - 1
    writer.pending_obs_dependency = (gen, ms - 1)


def _prefix() -> Prefix:
    return Prefix(source='synthetic', width=4, height=4, lead_ms=220, threshold=0.9, verified=True, features='01' * 64)


def _run_coverage(kind: str, renew: tuple[int, ...], *, at: int, confirm: int, cadence: bool = False, swap: bool = False):
    h = _make_harness()
    ep, sh = h.episode, h.episode.short
    interval = dict(earliest_ms=126, latest_ms=94)
    first = dict(control='j', companion='q' if kind != 'single' else None, hold_ms=126)
    second = dict(control='j', companion='q' if kind == 'chord' else None, hold_ms=90)
    if kind == 'reversed':
        second.update(control='q', companion='j')
    plan = GuardPlan(**first, **interval)
    other = GuardPlan(control='e', hold_ms=90, earliest_ms=160, latest_ms=60)
    _publish(h, 1, plan, 1000)
    ep.frames.append(Sample(900, 900, 1, b'', 0.9, None, Motion(), 1))
    h.tick(1000)
    h.tick(1060)
    counter = MoveCounter(beats=[CounterBeat(**first), CounterBeat(**second, at_ms=129)], authorized=True, **interval)
    move = Move(number=7, name='synthetic', prefixes=[_prefix()], counter=counter, residuals=[0], recent_outcomes=[True])
    sh.offer_contact(Forecast(7, 1080, 1080, 1300, 0.91, 1.0, True), move, 1, 1.08, h.writer.control_epoch)
    up, down2, up2 = (1319, 1327, 1415) if cadence else (1318, 1321, 1412)
    times = (
        list(range(1191, confirm + 1, 8))
        if cadence else [t for t in (1191, 1250, 1300, 1318, 1321, 1350, 1360, 1380, 1400, 1412, 1440) if t <= confirm]
    )
    for ms in times:
        if ms in renew:
            _publish(h, sh.generation + 1, other if swap else plan, ms)
        h.tick(ms, sh.generation)
    history = ResourceHistory(0.06)
    obs = None
    for ms, level in [(1220, 0.8), (1275, 0.8), (at, 0.65), (confirm, 0.65)]:
        loss = history.observe(ms, ms, level)
        obs = Sample(ms, ms, 1 + sum(e <= ms for e in renew), b'', level, loss, Motion(), 1)
        ep.frames.append(obs)
    ep.ages.append(18)
    ev = capture_intervention(ep, obs, sh.guard)
    prop = TimingProposal.model_validate(propose_timing(ev.model_dump(), [dict(anchor=1010, lead_ms=420)]))
    study = Study(frame=at, at_ms=at, timing=prop, tested=1, passes=1, candidates=[])
    covered = (1191, up) if at < up else (down2, up2 if confirm >= up2 else None)
    expected_leads = (at - covered[0], at - covered[1] if covered[1] else None)
    return ev, prop, study, expected_leads, {**first, **interval}


@pytest.mark.parametrize('kind', ['single', 'chord', 'reversed'])
@pytest.mark.parametrize('at,confirm', [(1300, 1330), (1360, 1400), (1360, 1440)])
@pytest.mark.parametrize('mode,renew', [
    ('keep', ()),
    ('before', (1250,)),
    ('on_up', (1318,)),
    ('on_down', (1321,)),
    ('twice', (1250, 1321)),
    ('swap', (1321,)),
    ('8ms_keep', ()),
    ('8ms_cross', (1319,)),
])
def test_second_beat_covering_drop_across_policy_renewal_matches_unswitched_control(kind, at, confirm, mode, renew):
    ev, prop, study, expected_leads, expected_window = _run_coverage(
        kind, renew, at=at, confirm=confirm, cadence=mode.startswith('8ms'), swap=(mode == 'swap'),
    )
    assert ev.parent_key is None and study.superseded_parent() is None
    assert (ev.predicted_move, ev.predicted_error_ms, ev.previous_request_ms, ev.predicted_frame) == (7, at - 1300, 110, 1080)
    assert ev.response.model_dump() == expected_window
    assert (ev.press_lead_ms, ev.release_lead_ms) == expected_leads
    assert not ev.overlap and not ev.missing_companion
    expected_target = 118 if at < 1318 else 94
    assert (prop.finding, prop.next_test, prop.target_lead_ms) == ('overlap_with_drop', 'vary_lead', expected_target)


@pytest.mark.parametrize('role', ['single', 'primary', 'companion'])
@pytest.mark.parametrize('mode', ['none', 'ordinary', 'fresh', 'duplicate_frame'])
@pytest.mark.parametrize('switch', [False, True])
def test_third_input_after_cross_policy_second_beat_confounds_without_hijacking_attribution(role, mode, switch):
    keys = ['j'] if role == 'single' else ['q', 'j']
    key = 'q' if role == 'companion' else 'j'
    h = _make_harness()
    ep, sh = h.episode, h.episode.short
    controls = dict(control='j', companion='q' if len(keys) == 2 else None)
    interval = dict(earliest_ms=126, latest_ms=94)
    plan = GuardPlan(**controls, **interval, hold_ms=126)
    _publish(h, 1, plan, 1000)
    ep.frames.append(Sample(900, 900, 1, b'', 0.9, None, Motion(), 1))
    h.tick(1000)
    h.tick(1060)
    counter = MoveCounter(
        beats=[CounterBeat(**controls, hold_ms=126), CounterBeat(**controls, at_ms=129, hold_ms=90)],
        authorized=True, **interval,
    )
    move = Move(number=7, name='synthetic', prefixes=[_prefix()], counter=counter, residuals=[0], recent_outcomes=[True])
    sh.offer_contact(Forecast(7, 1080, 1080, 1300, 0.91, 1.0, True), move, 1, 1.08, h.writer.control_epoch)
    for ms in (1191, 1250, 1300, 1318, 1321, 1350, 1360, 1380, 1400, 1412):
        if ms == 1321 and switch:
            _publish(h, 2, plan, ms)
        h.tick(ms, sh.generation)
    next_plan = GuardPlan(control=key, hold_ms=220, earliest_ms=130, latest_ms=114)
    _publish(h, sh.generation + 1, next_plan, 1415)
    if mode == 'ordinary':
        h.writer.pending = sh.generation, Drive(view='pan', keys=[key], keys_ms=120)
    elif mode in ('fresh', 'duplicate_frame'):
        frame = 1080 if mode == 'duplicate_frame' else 1415
        other = Move(number=9, name='independent', prefixes=[_prefix()], residuals=[0], recent_outcomes=[True])
        sh.offer_contact(
            Forecast(9, frame, frame, 1550, 0.91, 1.0, True), other, sh.generation, frame / 1000,
            h.writer.control_epoch, age_ms=1415 - frame,
        )
    h.tick(1421, sh.generation)
    h.tick(1440, sh.generation)
    history = ResourceHistory(0.06)
    obs = None
    for ms, level in [(1220, 0.8), (1275, 0.8), (1360, 0.65), (1440, 0.65)]:
        loss = history.observe(ms, ms, level)
        policy = sh.generation if ms == 1440 else 1 + int(ms >= 1321 and switch)
        obs = Sample(ms, ms, policy, b'', level, loss, Motion(), 1)
        ep.frames.append(obs)
    ep.ages.append(18)
    ev = capture_intervention(ep, obs, sh.guard)
    prop = TimingProposal.model_validate(propose_timing(ev.model_dump(), [dict(anchor=1010, lead_ms=420)]))
    mixed = mode != 'none'
    assert ev.parent_key is None
    assert (ev.predicted_move, ev.predicted_frame, ev.predicted_error_ms, ev.previous_request_ms) == (7, 1080, 60, 110)
    assert ev.response.model_dump() == {**controls, **interval, 'hold_ms': 126}
    assert (ev.press_lead_ms, ev.release_lead_ms) == (39, -52)
    assert ev.overlap is mixed and not ev.missing_companion
    expected = ('shared_or_confounded', 'isolate_control', 110) if mixed else ('overlap_with_drop', 'vary_lead', 94)
    assert (prop.finding, prop.next_test, prop.target_lead_ms) == expected


@pytest.mark.parametrize('kind', ['single', 'chord', 'reversed'])
@pytest.mark.parametrize('mode,renew', [('keep', ()), ('cross', (1321,)), ('8ms_keep', ()), ('8ms_cross', (1319,))])
def test_matched_confirmation_switches_between_beat_one_and_beat_two_by_drop_time(kind, mode, renew):
    cadence = mode.startswith('8ms')
    ev1, prop1, _, leads1, _ = _run_coverage(kind, renew, at=1300, confirm=1440, cadence=cadence)
    ev2, prop2, _, leads2, _ = _run_coverage(kind, renew, at=1360, confirm=1440, cadence=cadence)
    assert (ev1.press_lead_ms, ev1.release_lead_ms) == leads1 and prop1.finding == 'overlap_with_drop'
    assert (ev2.press_lead_ms, ev2.release_lead_ms) == leads2 and prop2.finding == 'overlap_with_drop'
    assert ev1.press_lead_ms == 109 and ev2.press_lead_ms == (33 if cadence else 39)


def test_uncorroborated_cross_policy_second_press_cannot_bind_to_single_beat_trial():
    guard = GuardPlan(control='j', hold_ms=126, earliest_ms=126, latest_ms=94)
    seg = NS(loss=None, ms=900, segment=1)
    sample = NS(loss=Loss(1360, 1360, 1400, 0.8, 0.65), ms=1400, segment=1)
    single_beat = dict(
        reason='timed_guard', state='active', frame=1080, sample_ms=1080, predicted_ms=1300, move=7,
        policy=1, control='j', companion=None, hold_ms=126, earliest_ms=126, latest_ms=94, lead_ms=110,
        presses=Counter({'j': 1}), primary_presses={'j': 1}, primary_beats=[0], primary_yielded=[],
    )
    edges = [
        Edge(1191, 1, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard'),
        Edge(1318, 1, 'j', False, 0, 0, None, False, 'reflex:timed_guard'),
        Edge(1321, 2, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard'),
    ]
    ep = NS(frames=[seg, sample], edges=edges, ages=[18.0], player_trace=None, short=NS(history=[single_beat]), inputs_truncated=False)
    ev = capture_intervention(ep, sample, guard)
    assert ev.overlap and ev.parent_key is None
