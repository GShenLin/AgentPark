"""Portable regressions: same-segment interfering key covering the drop cannot be cleared by 40ms grace."""
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.impact_evidence import capture_intervention
from src.computer_use.fast_actor.learning.recording_types import Edge, Sample
from src.computer_use.realtime.action_space import ActionChunk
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


@pytest.mark.parametrize('kind', ['single', 'chord', 'fallback'])
@pytest.mark.parametrize('press,up', [
    (1281, 1280),
    (1281, 1299),
    (1281, 1300),
    (1281, 1301),
    (1281, 1321),
    (1281, 1322),
    (1191, 1231),
    (1191, 1232),
])
@pytest.mark.parametrize('when', ['same', 'gap', 'omitted'])
def test_same_segment_interfering_key_covering_drop_within_grace_still_confounds_timed_guard(kind, press, up, when):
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
    trial, = sh.history
    controls = list(ep.edges)
    if when != 'omitted':
        controls.append(Edge(1000, 1, 'e', True, 0, 0, None, False, 'keys'))
    controls.append(Edge(up, 1, 'e', False, 0, 0, None, False, 'keys'))
    controls.sort(key=lambda e: e.ms)
    history = ResourceHistory(0.06)
    frames = []
    for ms in (1000, 1060, 1080, 1150, 1200, 1250, 1300, 1330):
        seg = 2 if when == 'gap' and ms >= 1080 else 1
        lev = 0.8 if ms < 1300 else 0.65
        frames.append(Sample(ms, ms, 1, b'', lev, history.observe(ms, ms, lev), Motion(), seg))
    ep_eval = NS(frames=frames, edges=controls, ages=[18], player_trace=None, short=NS(history=[trial]), inputs_truncated=False)
    ev = capture_intervention(ep_eval, frames[-1], plan)
    prop = _propose(ev, 1000)
    before = Study(frame=820, at_ms=820, tested=1, passes=1, candidates=[], timing=parent)
    child = Study(frame=1300, at_ms=1300, tested=1, passes=1, candidates=[], timing=prop)
    clock = MoveClock([])
    clock._subject_scores(1330, 1330, frames[-1].segment, (), [before, child])
    removed = PARENT not in clock.proposals
    mixed = up >= 1300 or up > press + 40
    assert (ev.press_lead_ms, ev.release_lead_ms, ev.predicted_frame, ev.previous_request_ms) == (1300 - press, None, 1080, 110)
    assert ev.overlap is mixed and removed is (not mixed) and ev.parent_key == (None if mixed else PARENT)
    assert prop.finding == ('shared_or_confounded' if mixed else 'overlap_with_drop')
    if press == 1281 and mixed:
        assert (prop.next_test, prop.target_lead_ms) == ('isolate_control', 110)


@pytest.mark.parametrize('chord', [False, True])
@pytest.mark.parametrize('press,up', [
    (1281, 0),
    (1281, 1278),
    (1281, 1299),
    (1281, 1300),
    (1281, 1305),
    (1281, 1321),
    (1281, 1322),
    (1191, 1231),
    (1191, 1232),
])
@pytest.mark.parametrize('gap', [False, True])
def test_ordinary_action_chunk_confounds_when_concurrent_key_covers_drop(chord, press, up, gap):
    h = _make_harness()
    ep, sh = h.episode, h.episode.short
    plan = GuardPlan(control='j', companion='q' if chord else None, hold_ms=300, earliest_ms=160, latest_ms=60)
    sh.publish(1, None, guard=plan, captured_ms=990)
    controls = ['j', 'q'] if chord else ['j']
    seq = ActionChunk(steps=[dict(control=k, at_ms=press - 1001, duration_ms=300) for k in controls], preempt_movement=False)
    h.writer.pending = 1, Drive(view='pan', keys=['e'] if up else [], keys_ms=up - 1001 if up else None, chunk=seq)
    ep.segment = 1
    levels = ResourceHistory(0.06)
    sample = None
    for ms in sorted({1000, 1060, 1080, 1150, 1200, 1250, press, 1300, 1330} | ({up} if up else set())):
        if ms == 1080 and gap:
            ep.discontinuity()
        h.tick(ms)
        if ms in (1000, 1060, 1080, 1150, 1200, 1250, 1300, 1330):
            lev = 0.8 if ms < 1300 else 0.65
            loss = levels.observe(ms, ms, lev) if ms >= 1080 else None
            sample = Sample(ms, ms, 1, b'', lev, loss, Motion(), ep.segment)
            ep.frames.append(sample)
    ep.ages.append(18)
    ev = capture_intervention(ep, sample, sh.guard)
    prop = _propose(ev, 1000)
    mixed = bool(up and (up >= 1300 or up > press + 40))
    assert (ev.press_lead_ms, ev.release_lead_ms, ev.predicted_frame, ev.parent_key) == (1300 - press, None, None, None)
    assert not ev.missing_companion and ev.overlap is mixed
    assert prop.finding == ('shared_or_confounded' if mixed else 'overlap_with_drop')


def test_release_before_late_press_preserves_non_simultaneous_late_attribution():
    """R165 F12002 pattern: prior key released at 214978 before late guard press at 214981 is NOT concurrent overlap."""
    guard = GuardPlan(control='mouse_right', hold_ms=300, earliest_ms=180, latest_ms=50)
    seg = NS(frame=11900, ms=209733, loss=None, segment=79)
    drop = NS(frame=12005, ms=215000, loss=Loss(12002, 214966, 215000, 0.9625, 0.85), segment=79)
    edges = [
        Edge(214700, 1, 'w', True, 0, 0, None, False, 'keys'),
        Edge(214978, 1, 'w', False, 0, 0, None, False, 'keys'),
        Edge(214981, 1, 'mouse_right', True, 0, 0, 11998, False, 'reflex:timed_guard'),
    ]
    ep = NS(frames=[seg, drop], edges=edges, ages=[18.0], player_trace=None, short=NS(history=[]), inputs_truncated=False)
    ev = capture_intervention(ep, drop, guard)
    prop = TimingProposal.model_validate(propose_timing(ev.model_dump(), [dict(anchor=11950, lead_ms=350)]))
    assert ev.press_lead_ms == -15 and not ev.overlap and prop.finding == 'late'
