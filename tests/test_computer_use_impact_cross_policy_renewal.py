"""Portable regressions for cross-policy continuation of one multi-beat timed_guard appointment."""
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


def _run_renewal(again: str, renew: tuple[int, ...], *, swap: bool = False, single: bool = False, cadence: bool = False):
    h = _make_harness()
    ep, sh = h.episode, h.episode.short
    first = dict(control='j', companion=None if single else 'q', hold_ms=126)
    interval = dict(earliest_ms=126, latest_ms=94)
    plan = GuardPlan(**first, **interval)
    other = GuardPlan(control='e', hold_ms=90, earliest_ms=160, latest_ms=60)
    _publish(h, 1, plan, 1000)
    ep.frames.append(Sample(900, 900, 1, b'', 0.9, None, Motion(), 1))
    h.tick(1000)
    h.tick(1060)
    counter = MoveCounter(
        beats=[CounterBeat(**first), CounterBeat(control=again, at_ms=129, hold_ms=90)],
        authorized=True, **interval,
    )
    move = Move(number=7, name='synthetic', prefixes=[_prefix()], counter=counter, residuals=[0], recent_outcomes=[True])
    sh.offer_contact(Forecast(7, 1080, 1080, 1300, 0.91, 1.0, True), move, 1, 1.08, h.writer.control_epoch)
    times = list(range(1191, 1330, 8)) if cadence else [1191, 1250, 1300, 1318, 1321, 1330]
    up = 1319 if cadence else 1318
    active = None
    for ms in times:
        if ms in renew:
            _publish(h, sh.generation + 1, other if swap else plan, ms)
        h.tick(ms, sh.generation)
        if ms == 1191:
            active = h.writer.chunks.reflex
        assert active is not None and h.writer.chunks.reflex is active
    assert len(sh.history) == 1
    levels = ResourceHistory(0.06)
    obs = None
    for ms, level in [(1200, 0.8), (1260, 0.8), (1300, 0.65), (1330, 0.65)]:
        loss = levels.observe(ms, ms, level)
        policy = 1 + sum(s <= ms for s in renew)
        obs = Sample(ms, ms, policy, b'', level, loss, Motion(), 1)
        ep.frames.append(obs)
    ep.ages.append(18)
    ev = capture_intervention(ep, obs, sh.guard)
    prop = TimingProposal.model_validate(propose_timing(ev.model_dump(), [dict(anchor=1010, lead_ms=420)]))
    study = Study(frame=1300, at_ms=1300, timing=prop, tested=1, passes=1, candidates=[])
    return ev, prop, study, up, {**first, **interval}


@pytest.mark.parametrize('kind,again', [('chord_primary', 'j'), ('chord_companion', 'q'), ('single_primary', 'j')])
@pytest.mark.parametrize('label,ticks', [
    ('keep', ()),
    ('after', (1330,)),
    ('before', (1250,)),
    ('release', (1318,)),
    ('second', (1321,)),
    ('twice', (1250, 1321)),
    ('different_plan', (1321,)),
    ('8ms_keep', ()),
    ('8ms_cross', (1319,)),
])
def test_same_appointment_cross_policy_second_beat_matches_unswitched_control(kind, again, label, ticks):
    ev, prop, study, up, expected_window = _run_renewal(
        again, ticks, swap=(label == 'different_plan'), single=(kind == 'single_primary'), cadence=label.startswith('8ms'),
    )
    assert (ev.press_lead_ms, ev.release_lead_ms, ev.predicted_frame) == (109, 1300 - up, 1080)
    assert (ev.predicted_move, ev.previous_request_ms, ev.predicted_error_ms) == (7, 110, 0)
    assert ev.response.model_dump() == expected_window
    assert ev.parent_key is None and study.superseded_parent() is None
    assert not ev.overlap and (prop.finding, prop.next_test, prop.target_lead_ms) == ('overlap_with_drop', 'vary_lead', 118)


@pytest.mark.parametrize('again', ['j', 'q'])
@pytest.mark.parametrize('third', ['none', 'ordinary', 'fresh', 'duplicate_frame'])
@pytest.mark.parametrize('switch', [False, True])
def test_cross_policy_second_beat_never_excuses_third_independent_input(again, third, switch):
    h = _make_harness()
    ep, sh = h.episode, h.episode.short
    plan = GuardPlan(control='j', companion='q', hold_ms=126, earliest_ms=126, latest_ms=94)
    _publish(h, 1, plan, 1000)
    ep.frames.append(Sample(900, 900, 1, b'', 0.9, None, Motion(), 1))
    h.tick(1000)
    h.tick(1060)
    counter = MoveCounter(
        beats=[CounterBeat(control='j', companion='q', hold_ms=126), CounterBeat(control=again, at_ms=129, hold_ms=90)],
        authorized=True, earliest_ms=126, latest_ms=94,
    )
    first = Move(number=7, name='first', prefixes=[_prefix()], counter=counter, residuals=[0], recent_outcomes=[True])
    sh.offer_contact(Forecast(7, 1080, 1080, 1300, 0.91, 1.0, True), first, 1, 1.08, h.writer.control_epoch)
    for ms in (1191, 1250, 1300, 1318, 1321, 1350, 1400, 1412):
        if ms == 1321 and switch:
            _publish(h, 2, plan, ms)
        h.tick(ms, sh.generation)
    assert h.writer.chunks.reflex is None
    after = GuardPlan(control=again, hold_ms=220, earliest_ms=130, latest_ms=114)
    _publish(h, sh.generation + 1, after, 1415)
    if third == 'ordinary':
        h.writer.pending = sh.generation, Drive(view='pan', keys=[again], keys_ms=120)
    elif third in ('fresh', 'duplicate_frame'):
        frame = 1080 if third == 'duplicate_frame' else 1415
        other = Move(number=9, name='independent', prefixes=[_prefix()], residuals=[0], recent_outcomes=[True])
        sh.offer_contact(
            Forecast(9, frame, frame, 1550, 0.91, 1.0, True), other, sh.generation, frame / 1000,
            h.writer.control_epoch, age_ms=1415 - frame,
        )
    h.tick(1421, sh.generation)
    h.tick(1440, sh.generation)
    history = ResourceHistory(0.06)
    obs = None
    for ms, level in [(1200, 0.8), (1260, 0.8), (1300, 0.65), (1440, 0.65)]:
        loss = history.observe(ms, ms, level)
        obs = Sample(ms, ms, sh.generation if ms == 1440 else 1, b'', level, loss, Motion(), 1)
        ep.frames.append(obs)
    ep.ages.append(18)
    ev = capture_intervention(ep, obs, sh.guard)
    prop = TimingProposal.model_validate(propose_timing(ev.model_dump(), [dict(anchor=1010, lead_ms=420)]))
    mixed = third != 'none'
    assert (ev.press_lead_ms, ev.release_lead_ms, ev.predicted_frame, ev.previous_request_ms) == (109, -18, 1080, 110)
    assert ev.overlap is mixed
    expected = ('shared_or_confounded', 'isolate_control', 110) if mixed else ('overlap_with_drop', 'vary_lead', 118)
    assert (prop.finding, prop.next_test, prop.target_lead_ms) == expected


@pytest.mark.parametrize('label,mutator,second_edge_policy,second_key', [
    ('single_beat_no_beats_field', lambda t: t.pop('beats'), 2, 'j'),
    ('beat_zero_only', lambda t: t.__setitem__('primary_beats', [0]), 2, 'j'),
    ('press_budget_exceeded', lambda t: t.__setitem__('presses', {'q': 1, 'j': 1}), 2, 'j'),
    ('primary_presses_too_small', lambda t: t.__setitem__('primary_presses', {'j': 1}), 2, 'j'),
    ('primary_presses_exceeds_raw', lambda t: t.__setitem__('primary_presses', {'j': 1, 'k': 3}), 2, 'j'),
    ('malformed_primary_beat', lambda t: t.__setitem__('primary_beats', [0, 1, 'bad']), 2, 'j'),
    ('older_policy_edge', lambda _t: None, 0, 'j'),
    ('unobserved_second_beat_key', lambda t: t.__setitem__('presses', {'q': 1, 'j': 1, 'f': 1}), 2, 'f'),
])
def test_cross_policy_continuation_requires_complete_unambiguous_corroboration(label, mutator, second_edge_policy, second_key):
    guard = GuardPlan(control='j', companion='q', hold_ms=126, earliest_ms=126, latest_ms=94)
    seg = NS(loss=None, ms=900, segment=1)
    sample = NS(loss=Loss(1300, 1300, 1330, 0.8, 0.65), ms=1330, segment=1)
    trial = dict(
        reason='timed_guard', state='active', frame=1080, sample_ms=1080, predicted_ms=1300, move=7,
        policy=1, control='j', companion='q', hold_ms=126, earliest_ms=126, latest_ms=94, lead_ms=110,
        beats=2, primary_beats=[0, 1], presses=Counter({'q': 1, 'j': 2}), primary_presses={'j': 2},
        primary_yielded=[],
    )
    mutator(trial)
    edges = [
        Edge(1191, 1, 'q', True, 0, 0, 1080, False, 'reflex:timed_guard'),
        Edge(1191, 1, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard'),
        Edge(1318, 2, 'j', False, 0, 0, None, False, 'reflex:timed_guard'),
        Edge(1318, 2, 'q', False, 0, 0, None, False, 'reflex:timed_guard'),
        Edge(1321, second_edge_policy, second_key, True, 0, 0, 1080, False, 'reflex:timed_guard'),
    ]
    ep = NS(frames=[seg, sample], edges=edges, ages=[18.0], player_trace=None, short=NS(history=[trial]), inputs_truncated=False)
    ev = capture_intervention(ep, sample, guard)
    assert ev.overlap, label
    assert ev.press_lead_ms == 109 and ev.release_lead_ms == -18 and ev.predicted_frame == 1080
    assert ev.parent_key is None
