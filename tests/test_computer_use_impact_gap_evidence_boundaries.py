"""Portable regressions for missing-start interference, cross-segment forecast origin, and handoff release ownership."""
from copy import deepcopy
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.impact_evidence import capture_intervention
from src.computer_use.fast_actor.learning.recording_types import Edge, Sample
from src.computer_use.realtime.drive_contracts import Drive
from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow, TimingProposal
from src.computer_use.realtime.move_clock import Forecast, GuardFallback, GuardPlan, MoveClock
from src.computer_use.realtime.phase_match import Study
from src.computer_use.realtime.replay_kernel import propose_timing
from src.computer_use.realtime.resource_signal import Loss, ResourceHistory
from src.computer_use.realtime.trajectory import Motion
from tests.test_computer_use_edge_ownership import _make_harness

PARENT = 'b' * 32


def _propose(ev: ImpactEvidence, anchor: int) -> TimingProposal:
    return TimingProposal.model_validate(propose_timing(ev.model_dump(), [dict(anchor=anchor, lead_ms=300)]))


def _publish(h, gen: int, keys: list[str], ms: int, duration: int | None, plan: GuardPlan) -> None:
    h.episode.short.publish(gen, None, guard=plan, captured_ms=ms - 1)
    h.writer.pending = gen, Drive(view='pan', keys=keys, keys_ms=duration if keys else None)
    h.writer.pending_source = (ms - 1, True)
    h.writer.pending_observed_ms = ms - 1
    h.writer.pending_obs_dependency = (gen, ms - 1)


@pytest.mark.parametrize('kind', ['single', 'chord', 'fallback'])
@pytest.mark.parametrize('press,up,missing', [
    (1281, 0, False),
    (1281, 1280, True),
    (1281, 1299, True),
    (1281, 1300, False),
    (1281, 1300, True),
    (1281, 1301, True),
    (1281, 1321, False),
    (1281, 1321, True),
    (1281, 1322, True),
    (1191, 1231, True),
    (1191, 1232, True),
])
def test_orphan_interfering_release_at_or_after_drop_cannot_supersede_parent(kind, press, up, missing):
    h = _make_harness()
    ep, sh = h.episode, h.episode.short
    plan = GuardPlan(
        control='j', companion='q' if kind == 'chord' else None, hold_ms=300, earliest_ms=160, latest_ms=60,
        fallback=GuardFallback(control='k', companion='q', hold_ms=180) if kind == 'fallback' else None,
    )
    sh.publish(1, None, guard=plan, captured_ms=990)
    h.writer.pending = 1, Drive(view='pan', keys=[])
    h.tick(1000)
    h.tick(1060)
    resp = ResponseWindow(**{k: getattr(plan, k) for k in ResponseWindow.model_fields})
    parent = _propose(ImpactEvidence(key=PARENT, response=resp, before=0.9, after=0.8, reaction_ms=18), 520)
    fc = Forecast(None, 1080, 1080, press + 109, 0.91, 1.0, False, source='impact', subject=1, impact_key=PARENT)
    sh.offer_contact(fc, parent, 1, 1.08, h.writer.control_epoch)
    if kind == 'fallback':
        sh.state_reading = h.writer.control_epoch, (press - 10) / 1000, frozenset({'j'})
    for ms in sorted({press, 1300, 1330}):
        h.tick(ms)
    ep.segment = 1
    ep.frames.append(Sample(700, 700, 1, b'', 0.8, None, Motion(), 1))
    ep.discontinuity()
    levels = ResourceHistory(0.06)
    sample = None
    for ms, lev in [(1000, 0.8), (1080, 0.8), (1200, 0.8), (1250, 0.8), (1300, 0.65), (1330, 0.65)]:
        loss = levels.observe(ms, ms, lev)
        sample = Sample(ms, ms, 1, b'', lev, loss, Motion(), ep.segment)
        ep.frames.append(sample)
    ep.ages.append(18)
    if up:
        edges = list(ep.edges)
        if not missing:
            edges.append(Edge(800, 1, 'e', True, 0, 0, None, False, 'keys'))
        edges.append(Edge(up, 1, 'e', False, 0, 0, None, False, 'keys'))
        ep.edges.clear()
        ep.edges.extend(sorted(edges, key=lambda x: x.ms))
    ev = capture_intervention(ep, sample, sh.guard)
    prop = _propose(ev, 1000)
    before = Study(frame=820, at_ms=820, tested=1, passes=1, candidates=[], timing=parent)
    child = Study(frame=1300, at_ms=1300, tested=1, passes=1, candidates=[], timing=prop)
    clock = MoveClock([])
    clock._subject_scores(1330, 1330, ep.segment, (), [before, child])
    removed = PARENT not in clock.proposals
    expected_mixed = bool(up and (up >= 1300 or up > press + 40))
    assert (ev.press_lead_ms, ev.release_lead_ms, ev.predicted_frame, ev.previous_request_ms) == (1300 - press, None, 1080, 110)
    assert ev.overlap is expected_mixed and removed is (not expected_mixed)
    assert ev.parent_key == (None if expected_mixed else PARENT)
    assert prop.finding == ('shared_or_confounded' if expected_mixed else 'overlap_with_drop')


@pytest.mark.parametrize('chord', [False, True])
@pytest.mark.parametrize('gap,mode', [
    (True, 'intact'),
    (True, 'missing'),
    (True, 'null'),
    (True, 'incorrect_new_time'),
    (False, 'intact'),
    (False, 'missing'),
    (False, 'null'),
])
def test_forecast_frame_recorded_in_previous_segment_stays_isolated_even_with_missing_or_wrong_sample_ms(chord, gap, mode):
    h = _make_harness()
    ep, sh = h.episode, h.episode.short
    plan = GuardPlan(control='j', companion='q' if chord else None, hold_ms=300, earliest_ms=160, latest_ms=60)
    sh.publish(1, None, guard=plan, captured_ms=990)
    h.writer.pending = 1, Drive(view='pan', keys=[])
    h.tick(1000)
    ep.segment = 1
    for ms in (900, 1000):
        ep.frames.append(Sample(ms, ms, 1, b'', 0.8, None, Motion(), ep.segment))
    h.tick(1060)
    ep.frames.append(Sample(1080, 1080, 1, b'', 0.8, None, Motion(), ep.segment))
    resp = ResponseWindow(**{k: getattr(plan, k) for k in ResponseWindow.model_fields})
    parent = _propose(ImpactEvidence(key=PARENT, response=resp, before=0.9, after=0.8, reaction_ms=18), 520)
    fc = Forecast(None, 1080, 1080, 1390, 0.91, 1.0, False, source='impact', subject=1, impact_key=PARENT)
    sh.offer_contact(fc, parent, 1, 1.08, h.writer.control_epoch)
    if gap:
        ep.discontinuity()
    else:
        ep.frames.append(Sample(1180, 1180, 1, b'', 0.8, None, Motion(), ep.segment))
    levels = ResourceHistory(0.06)
    sample = None
    for ms, lev in [(1265, 0.8), (1285, 0.8), (1300, 0.65), (1330, 0.65)]:
        if ms == 1285:
            h.tick(1281)
        h.tick(ms)
        loss = levels.observe(ms, ms, lev)
        sample = Sample(ms, ms, 1, b'', lev, loss, Motion(), ep.segment)
        ep.frames.append(sample)
    ep.ages.append(18)
    trial, = sh.history
    trial_copy = deepcopy(trial)
    if mode == 'missing':
        del trial_copy['sample_ms']
    elif mode == 'null':
        trial_copy['sample_ms'] = None
    elif mode == 'incorrect_new_time':
        trial_copy['sample_ms'] = 1265
    trial.clear()
    trial.update(trial_copy)
    ev = capture_intervention(ep, sample, sh.guard)
    prop = _propose(ev, 1000)
    before = Study(frame=820, at_ms=820, tested=1, passes=1, candidates=[], timing=parent)
    child = Study(frame=1300, at_ms=1300, tested=1, passes=1, candidates=[], timing=prop)
    clock = MoveClock([])
    clock._subject_scores(1330, 1330, ep.segment, (), [before, child])
    removed = PARENT not in clock.proposals
    assert ev.press_lead_ms == 19 and ev.release_lead_ms is None
    assert ev.predicted_frame == (None if gap else 1080)
    assert ev.predicted_error_ms == (None if gap else -90)
    assert ev.previous_request_ms == (None if gap else 110)
    assert removed is (not gap and mode == 'intact')
    assert ev.parent_key == (PARENT if removed else None)


def test_r173_f5082_timeline_prevents_old_segment_f5053_leak_when_sample_ms_removed_or_null():
    guard = ResponseWindow(control='ctrl', companion=None, hold_ms=320, earliest_ms=360, latest_ms=80)
    frames = [
        NS(frame=5053, ms=88900, loss=None, segment=24, policy=1),
        NS(frame=5070, ms=89565, loss=None, segment=25, policy=1),
        NS(frame=5087, ms=89866, loss=Loss(5082, 89761, 89866, 0.8, 0.65), segment=25, policy=1),
    ]
    edges = [
        Edge(89570, 1, 'd', True, 0, 0, None, False, 'keys'),
        Edge(89583, 1, 'ctrl', True, 0, 0, 5053, False, 'reflex:timed_guard'),
        Edge(89780, 1, 'ctrl', False, 0, 0, None, False, 'reflex:timed_guard'),
    ]
    base = dict(
        reason='timed_guard', frame=5053, policy=1, control='ctrl', companion=None,
        sample_ms=88900, predicted_ms=89817, lead_ms=110, impact_key=PARENT,
    )
    for mode in ('as_recorded', 'removed_sample_ms', 'null_sample_ms'):
        entry = dict(base)
        if mode == 'removed_sample_ms':
            del entry['sample_ms']
        elif mode == 'null_sample_ms':
            entry['sample_ms'] = None
        ep = NS(ages=[18.0], short=NS(history=[entry]), frames=frames, edges=edges, inputs_truncated=False, player_trace=None)
        ev = capture_intervention(ep, frames[-1], guard)
        assert (ev.press_lead_ms, ev.release_lead_ms, ev.overlap) == (178, -19, True)
        assert ev.predicted_frame is None and ev.predicted_error_ms is None and ev.parent_key is None


@pytest.mark.parametrize('continuous', [False, True])
@pytest.mark.parametrize('handoff,reuse,end,chord,expected_release', [
    (True, 'j', 1360, False, None),
    (True, 'j', 1410, False, None),
    (True, 'e', 1360, False, None),
    (True, None, 0, False, None),
    (False, 'j', 1360, False, -10),
    (False, None, 0, False, -10),
    (True, 'j', 1360, True, -20),
])
def test_handoff_ends_hold_ownership_so_later_repress_release_is_not_borrowed(
    continuous, handoff, reuse, end, chord, expected_release,
):
    h = _make_harness(with_partner=True)
    ep = h.episode
    ep.segment = 1
    plan = GuardPlan(control='j', companion='q' if chord else None, hold_ms=300, earliest_ms=160, latest_ms=60)
    first_keys = ['j', 'q'] if chord else ['j']
    _publish(h, 1, first_keys, 1000, 500, plan)
    for ms in (1000, 1060, 1140, 1200, 1250, 1300):
        h.tick(ms)
    if handoff:
        h.player.add('j')
    else:
        _publish(h, 2, [], 1310, None, plan)
    h.tick(1310, 1 if handoff else 2)
    h.player.clear()
    if reuse:
        _publish(h, 3, [reuse], 1320, end - 1320 - 3, plan)
        for ms in (1320, end, 1450):
            h.tick(ms, 3)
    else:
        for ms in (1320, 1380, 1450):
            h.tick(ms, 1 if handoff else 2)
    trace = h.writer.partner.timeline
    events = [dict(control='j', source='player', down=v, at_ms=t) for t, v in [(1307, True), (1317, False)]] if handoff else []
    trace.sample(dict(available=True, events=events), 1450)
    ep.player_trace = trace
    history = ResourceHistory(0.06)
    for ms in ([1000, 1100] if continuous else [1000]):
        ep.frames.append(Sample(ms, ms, 1, b'', 0.8, None, Motion(), 1))
    if not continuous:
        ep.discontinuity()
    sample = None
    for ms, lev in [(1200, 0.8), (1250, 0.8), (1300, 0.65), (1450, 0.65)]:
        loss = history.observe(ms, ms, lev)
        sample = Sample(ms, ms, 1 if ms <= 1300 else ep.short.generation, b'', lev, loss, Motion(), ep.segment)
        ep.frames.append(sample)
    ep.ages.append(16)
    ev = capture_intervention(ep, sample, ep.short.guard)
    assert ev.press_lead_ms == 300 and ev.release_lead_ms == expected_release
    assert (not handoff or ev.overlap) and ev.parent_key is None and ev.predicted_frame is None
