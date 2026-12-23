"""Portable regressions for bounded guard opportunity & trial timing across cut boundaries and +/-1ms retirements."""
from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.recording_types import Sample, SceneState
from src.computer_use.fast_actor.learning.review import timeline
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.guard_journal import GuardJournal
from src.computer_use.realtime.move_clock import Forecast, GuardPlan
from src.computer_use.realtime.opportunity_journal import OpportunityTimeline
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.trajectory import Motion
from tests.test_computer_use_edge_ownership import _make_harness

_CUT = 13000
_ORIGIN = 37.5


def _clip_summary(clip):
    _, payload, _ = timeline(clip, max_frames=18)
    offer_keys = ('appointment_id', 'frame', 'lifecycle', 'cancel_reason', 'replaced_by', 'cancelled_by', 'trial_state', 'pressed')
    trial_keys = ('frame', 'appointment_id', 'state', 'presses', 'sample_ms')
    return dict(
        through=clip.samples[-1].ms,
        inputs=[(e.ms, e.key, e.down) for e in clip.inputs],
        offers=[{k: v for k, v in o.items() if k in offer_keys} for o in clip.opportunities],
        trials=[{k: v for k, v in t.items() if k in trial_keys} for t in clip.trials],
        coverage=payload['guard_coverage'],
    )


def _run_direct_guard_cut(case: str, ahead: bool):
    h = _make_harness()
    ep = h.episode
    sh = ep.short
    plan = GuardPlan(control='j', hold_ms=90, earliest_ms=250, latest_ms=60)
    sh.publish(1, None, guard=plan, captured_ms=955)
    h.writer.pending = (1, Drive(view='pan', keys=[]))

    def sample(t: int, fc=None):
        s = Sample(t, t, 1, b'', None, None, Motion(), 0)
        ep.frames.append(s)
        if fc is not None:
            ep.forecasts.append(fc)
        return SceneState(s, {}, (), fc)

    move = NS(number=7, experiment=lambda *a, **kw: 120, counter=None)
    due_by_case = dict(press=13040, finish=12940, cancel=13110, on_cut=12990, pending=13110)
    for t in range(1000, _CUT, 50):
        h.tick(t)
        fc = None
        if t in (1000, 4000, 7000, 10000):
            fc = Forecast(6, t, t, t + 230, 0.9, 1.0, True)
        if t == 12850:
            fc = Forecast(7, t, t, due_by_case[case] + 120, 0.9, 1.0, True)
            sh.offer_contact(fc, move, 1, t / 1000.0, h.writer.control_epoch)
        ep.incidents.observe(ep, sample(t, fc))

    assert not ep.incidents.ready
    h.tick(_CUT)
    last = sample(_CUT)

    def next_tick():
        h.tick(13050)
        if case == 'cancel':
            # Source image time (12980) precedes cut (13000), but publication happens at 13050.
            sh.publish(2, None, captured_ms=12980)

    if ahead:
        next_tick()
    ep.incidents.observe(ep, last)
    assert len(ep.incidents.ready) == 1
    incident = ep.incidents.ready[-1]
    frozen = deepcopy(_clip_summary(incident))
    if not ahead:
        next_tick()
    h.tick(13100)
    h.tick(13150)
    sample(13150)
    full = _clip_summary(ep.clip())
    assert _clip_summary(incident) == frozen
    return dict(incident=frozen, reread=_clip_summary(ep.clip(through_frame=_CUT)), full=full, edges=h.physical)


@pytest.mark.parametrize('case', ['press', 'finish', 'cancel', 'on_cut', 'pending'])
def test_direct_guard_cut_aligns_offers_trials_coverage_and_reread_without_observe_thread(case):
    normal = _run_direct_guard_cut(case, False)
    ahead = _run_direct_guard_cut(case, True)
    assert normal['edges'] == ahead['edges']
    assert normal['full'] == ahead['full']
    assert normal['incident'] == ahead['incident'] == normal['reread'] == ahead['reread']

    offer = normal['incident']['offers'][0]
    if case in ('press', 'cancel', 'pending'):
        assert offer['lifecycle'] == 'scheduled'
        assert normal['incident']['trials'] == []
        assert normal['incident']['coverage']['trials_with_press'] == 0
    elif case in ('finish', 'on_cut'):
        assert offer['lifecycle'] == 'executed' and offer['trial_state'] == 'active' and offer['pressed'] is True
        assert normal['incident']['trials'][0]['state'] == 'active'
        assert normal['incident']['coverage']['trials_with_press'] == 1
    if case == 'cancel':
        assert normal['full']['offers'][0]['lifecycle'] == 'cancelled'
        assert normal['full']['offers'][0]['cancelled_by']['captured_ms'] == 12980
    if case == 'finish':
        assert normal['full']['offers'][0]['trial_state'] == 'finished'


@pytest.mark.parametrize('action', ['publish', 'clear', 'replace'])
@pytest.mark.parametrize('at_ms', [_CUT - 1, _CUT, _CUT + 1])
def test_retire_cut_1ms_precision_without_later_writer_tick_and_nonzero_origin(action, at_ms):
    now = [_ORIGIN + 12.85]
    controls = ['j']
    ep = Episode((1280, 720), None, (), frozenset(), set(controls))
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=1280, height=720), controls=controls)
    writer = DriveScheduler(
        NS(check=lambda: None), NS(dispatched=lambda *a: None),
        _ORIGIN, scope, clock=lambda: now[0], short=ep.short,
    )
    sh = ep.short
    sh.publish(1, None, guard=GuardPlan(control='j', hold_ms=90, earliest_ms=250, latest_ms=60), captured_ms=12700)
    writer.pending = (1, Drive(view='pan', keys=[]))
    match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1, offset=None)
    sig = Signal(revision=1, seq=84, captured=now[0], arrived=now[0], since=_ORIGIN, streak=2, match=match, controls=())
    writer.tick(sig, 1, Tuning(), lambda: False)
    move = NS(number=7, experiment=lambda *a, **kw: 120, counter=None)

    def offer(seq: int, ms: int, due_ms: int):
        fc = Forecast(7, seq, ms, due_ms + 120, 0.9, 1.0, True)
        ep.forecasts.append(fc)
        sh.offer_contact(fc, move, sh.generation, now[0], writer.control_epoch)

    def sample(seq: int, ms: int):
        ep.frames.append(Sample(seq, ms, sh.generation, b'', None, None, Motion(), 0))

    sample(84, 12850)
    offer(84, 12850, 13250)
    before = ep.clip(through_frame=84)
    original = deepcopy(before.opportunities)
    assert len(original) == 1 and original[0]['lifecycle'] == 'scheduled'

    # No subsequent writer.tick(); retirement occurs at 12999, 13000, or 13001ms.
    for seq, ms in ((85, 12999), (86, _CUT), (87, 13001)):
        now[0] = _ORIGIN + ms / 1000.0
        sample(seq, ms)
        if ms != at_ms:
            continue
        if action == 'publish':
            sh.publish(2, None, captured_ms=12980)
        elif action == 'clear':
            sh.apply_tactical_guard(None, frame=84)
        else:
            offer(seq, ms, 13115)

    full = ep.clip()
    stats = ep.stats()
    old = ep.clip(through_frame=84)
    cut = ep.clip(through_frame=86)
    latest = ep.clip(through_frame=87)

    expected_end = 'replaced' if action == 'replace' else 'cancelled'
    assert full.opportunities[0]['lifecycle'] == expected_end
    assert tuple(stats['guard_opportunities']) == full.opportunities
    assert before.opportunities == original
    assert old.opportunities == original
    assert latest.opportunities == full.opportunities
    if at_ms <= _CUT:
        assert cut.opportunities == full.opportunities
    else:
        assert cut.opportunities == original
        assert 'replaced_by' not in cut.opportunities[0]


def test_rejected_offer_flush_cow_eviction_caller_isolation_and_unbound_journal():
    # 1) Rejected offer (earlier_pending) is flushed at its exact offer timestamp, not a later cancel ms.
    now = [_ORIGIN + 12.85]
    ep = Episode((1280, 720), None, (), frozenset(), {'j'})
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=1280, height=720), controls=['j'])
    writer = DriveScheduler(
        NS(check=lambda: None), NS(dispatched=lambda *a: None),
        _ORIGIN, scope, clock=lambda: now[0], short=ep.short,
    )
    sh = ep.short
    sh.publish(1, None, guard=GuardPlan(control='j', hold_ms=90, earliest_ms=250, latest_ms=60), captured_ms=12700)
    writer.pending = (1, Drive(view='pan', keys=[]))
    sig = Signal(
        revision=1, seq=84, captured=now[0], arrived=now[0], since=_ORIGIN, streak=2,
        match=DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1, offset=None),
        controls=(),
    )
    writer.tick(sig, 1, Tuning(), lambda: False)
    move = NS(number=7, experiment=lambda *a, **kw: 120, counter=None)

    ep.frames.append(Sample(84, 12850, 1, b'', None, None, Motion(), 0))
    sh.offer_contact(Forecast(7, 84, 12850, 13200, 0.9, 1.0, True), move, 1, now[0], writer.control_epoch)
    now[0] = _ORIGIN + 12.90
    ep.frames.append(Sample(85, 12900, 1, b'', None, None, Motion(), 0))
    # Later due time -> rejected as earlier_pending without calling schedule().
    sh.offer_contact(Forecast(7, 85, 12900, 13350, 0.9, 1.0, True), move, 1, now[0], writer.control_epoch)
    now[0] = _ORIGIN + 13.00
    ep.frames.append(Sample(86, 13000, 1, b'', None, None, Motion(), 0))
    now[0] = _ORIGIN + 13.001
    ep.frames.append(Sample(87, 13001, 1, b'', None, None, Motion(), 0))
    sh.publish(2, None, captured_ms=12980)

    c86 = ep.clip(through_frame=86)
    assert len(c86.opportunities) == 2
    assert c86.opportunities[0]['lifecycle'] == 'scheduled'
    assert c86.opportunities[1]['status'] == 'earlier_pending'
    assert c86.opportunities[1]['blocked_by']['appointment_id'] == 1
    assert len(ep.clip(through_frame=84).opportunities) == 1

    # Caller mutation of bounded clip opportunities must not pollute journal re-reads or full clip.
    full_before = deepcopy(ep.clip().opportunities)
    c86_before = deepcopy(c86.opportunities)
    c86.opportunities[0]['lifecycle'] = 'corrupt'
    c86.opportunities[1]['blocked_by']['appointment_id'] = 999
    assert ep.clip(through_frame=86).opportunities == c86_before
    assert ep.clip().opportunities == full_before

    # 2) OpportunityTimeline incremental per-entry versioning, frame trim, and bounded eviction never fall forward.
    with pytest.raises(ValueError):
        OpportunityTimeline(max_versions_per_entry=0)
    with pytest.raises(ValueError):
        OpportunityTimeline(max_entries=0)
    tl = OpportunityTimeline(max_versions_per_entry=2, max_entries=3)
    e0 = dict(frame=10, status='scheduled', lifecycle='scheduled')
    e1 = dict(frame=12, status='scheduled', lifecycle='scheduled')
    assert tl.record_locked(1000, e0) is True
    assert tl.record_locked(1050, e0) is False  # unchanged entry -> no duplicate version
    assert tl.record_locked(1100, e1) is True
    assert len(tl) == 2
    e1['lifecycle'] = 'dispatched'
    assert tl.record_locked(1150, e1) is True
    e1['lifecycle'] = 'cancelled'
    assert tl.record_locked(1200, e1) is True
    assert tl._evicted is True
    # e1's 1100ms version was evicted (max_versions_per_entry=2); querying 1100ms must NOT fall forward to 1150ms.
    assert tl.select_locked(12, 12, through_ms=1100) == []
    assert tl.select_locked(12, 12, through_ms=1150)[0]['lifecycle'] == 'dispatched'
    assert tl.select_locked(12, 12, through_ms=1200)[0]['lifecycle'] == 'cancelled'
    # Unchanged e0 (only 1 version) is unaffected by e1's lifecycle transitions.
    assert tl.select_locked(10, 10, through_ms=1000)[0]['lifecycle'] == 'scheduled'

    # Frame trimming immediately releases older entries and blocks zombie resurrection.
    assert tl.trim_locked(12) == 1
    assert len(tl) == 1
    assert tl.select_locked(0, 11, through_ms=1200) == []
    e0['lifecycle'] = 'cancelled'
    assert tl.record_locked(1250, e0) is False
    assert len(tl) == 1

    # 3) Unbound GuardJournal (no DriveScheduler clock) preserves live snapshot contract.
    gj = GuardJournal()
    gj.offer(dict(frame=10, status='offered'))
    assert len(gj.opportunity_snapshot_at(0, 20, through_ms=500)) == 1
