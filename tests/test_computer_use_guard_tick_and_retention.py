"""Portable regressions for same-tick dispatch/rejection cut alignment and incremental opportunity retention."""
from __future__ import annotations

from collections import deque
from copy import deepcopy
from threading import Condition, Event
from types import SimpleNamespace as NS

import numpy as np
import pytest

from src.computer_use.fast_actor.learning import recording
from src.computer_use.fast_actor.learning.recording_types import Sample, SceneState
from src.computer_use.fast_actor.learning.review import timeline
from src.computer_use.realtime.bar_state import BarReading
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.move_clock import Forecast, GuardPlan
from src.computer_use.realtime.opportunity_journal import OpportunityTimeline
from src.computer_use.realtime.policy import Signal, Tuning
from src.computer_use.realtime.trajectory import Motion
from tests.test_computer_use_edge_ownership import _make_harness

_CUT = 13000
_LAST = 13200


def _frame(t: int) -> int:
    return 11 + (t - 1000) // 100


def _clip_view(clip):
    _, payload, _ = timeline(clip, max_frames=18)
    return deepcopy(dict(
        end=clip.samples[-1].ms,
        edges=[(e.ms, e.key, e.down) for e in clip.inputs],
        offers=clip.opportunities,
        trials=clip.trials,
        coverage=payload['guard_coverage'],
    ))


@pytest.mark.parametrize('path', ['direct', 'observe'])
@pytest.mark.parametrize('outcome,stage,delay_ms', [
    ('press', 'before_select', 0),
    ('press', 'before_select', 1),
    ('press', 'verify', 1),
    ('blocked', 'before_select', 0),
    ('blocked', 'before_select', 1),
    ('late', 'before_select', 0),
    ('late', 'before_select', 1),
])
def test_same_tick_clock_advance_aligns_opportunity_and_trial_timestamp(path, outcome, stage, delay_ms):
    h = _make_harness()
    ep, writer = h.episode, h.writer
    sh = ep.short
    sh.publish(1, None, guard=GuardPlan(control='j', hold_ms=90, earliest_ms=250, latest_ms=60), captured_ms=955)
    writer.pending = (1, Drive(view='pan', keys=[]))
    move = NS(number=7, experiment=lambda *a, **kw: 120, counter=None)
    ep.clock.moves[7] = move
    engine = NS(condition=Condition(), cancel=Event(), scheduler=writer, origin=0.0)
    pixels = np.zeros((64, 112, 3), np.uint8)
    due = 12930 if outcome == 'late' else 12990
    saved = []

    def detect(seq, t, *args, **kw):
        if t in (1000, 4000, 7000, 10000):
            return Forecast(6, seq, t, t + 210, 0.9, 1.0, True)
        if t == 12800:
            return Forecast(7, seq, t, due + 120, 0.9, 1.0, True)
        return None

    def publish(t: int):
        h.clock[0] = t / 1000.0
        resources = (
            (BarReading(0, (0, 0, 10, 10), 0.1, 'low', ('j',)),)
            if t == _CUT and outcome == 'blocked' else ()
        )
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1,
                           offset=None, resources=resources)
        sig = Signal(revision=1, seq=_frame(t), captured=h.clock[0], arrived=h.clock[0],
                     since=1.0, streak=2, match=match, controls=())
        engine.signal = sig
        engine.latest_frame = NS(seq=sig.seq, captured=sig.captured, pixels=pixels)
        calls = 0

        def cancelled():
            nonlocal calls
            calls += 1
            if t == _CUT and calls == 1 and stage == 'before_select':
                h.clock[0] = (_CUT + delay_ms) / 1000.0
            return False

        def verify(key):
            if t == _CUT and stage == 'verify':
                h.clock[0] = (_CUT + delay_ms) / 1000.0
            return True

        h.verify_ok[0] = verify
        with engine.condition:
            writer.tick(sig, 1, Tuning(), cancelled)

    def capture(t: int):
        if t == _CUT:
            assert len(ep.incidents.ready) == 1
            clip = ep.incidents.ready[-1]
            assert clip.samples[-1].frame == _frame(_CUT)
            saved.append((clip, _clip_view(clip)))

    def advance(*args, **kw):
        t = ep.latest.sample.ms
        capture(t)
        if t == _LAST:
            engine.cancel.set()
        else:
            publish(t + 100)

    if path == 'observe':
        ep.clock.observe = detect
        ep.trails.observe = advance
        orig_perf = recording.perf_counter
        try:
            recording.perf_counter = lambda: h.clock[0]
            publish(1000)
            ep.observe(engine, NS(viewport=lambda p: p))
        finally:
            recording.perf_counter = orig_perf
    else:
        for t in range(1000, _LAST + 1, 100):
            publish(t)
            seq = _frame(t)
            s = Sample(seq, t, 1, b'', None, None, Motion(), 0)
            ep.frames.append(s)
            fc = detect(seq, t)
            if fc is not None:
                ep.forecasts.append(fc)
                if fc.move == 7:
                    sh.offer_contact(fc, move, 1, t / 1000.0, writer.control_epoch)
            ep.incidents.observe(ep, SceneState(s, {}, (), fc))
            capture(t)

    sealed_clip, first = saved[0]
    reread = _clip_view(ep.clip(through_frame=_frame(_CUT)))
    later = _clip_view(ep.clip(through_frame=_frame(_CUT + 100)))
    full = _clip_view(ep.clip())
    stats = ep.stats()

    selected = stage != 'before_select' or delay_ms == 0
    pressed = outcome == 'press' and delay_ms == 0
    event_state = {'press': 'active', 'blocked': 'learned_unavailable', 'late': 'late'}[outcome]
    want_lifecycle = (
        'scheduled' if not selected
        else 'dispatch_rejected' if outcome != 'press'
        else 'executed' if pressed
        else 'dispatched'
    )
    want_trials = [event_state] if selected else []
    want_physical = [(_CUT + delay_ms, 'j', True), (_CUT + 100, 'j', False)] if outcome == 'press' else []

    assert h.physical == want_physical == full['edges']
    assert first['edges'] == ([want_physical[0]] if pressed else [])
    assert [v['state'] for v in first['trials']] == want_trials
    assert [o['lifecycle'] for o in first['offers']] == [want_lifecycle]
    assert [(o['appointment_id'], o['trial_state']) for o in first['offers'] if 'trial_state' in o] == [
        (v['appointment_id'], v['state']) for v in first['trials']
    ]
    assert first['coverage']['trials_with_press'] == int(pressed)
    assert _clip_view(sealed_clip) == first == reread
    assert later['trials'] == full['trials'] == tuple(stats['trials'])
    assert later['offers'] == full['offers'] == tuple(stats['guard_opportunities'])
    assert [v['state'] for v in full['trials']] == ['finished' if outcome == 'press' else event_state]


def test_retained_opportunity_survives_many_declines_with_zero_full_scans_and_releases_on_trim():
    class CountingDeque(deque):
        visits = 0

        def __iter__(self):
            for item in super().__iter__():
                self.visits += 1
                yield item

    h = _make_harness()
    ep, sh = h.episode, h.episode.short
    gj = sh.guard_journal
    gj.opportunities = CountingDeque(gj.opportunities)
    move = NS(number=7, experiment=lambda *a, **kw: 120, counter=None)
    sh.publish(1, None, guard=GuardPlan(control='j', hold_ms=90, earliest_ms=250, latest_ms=60), captured_ms=12700)
    h.writer.pending = (1, Drive(view='pan', keys=[]))

    def step(seq: int, t: int, gen: int, contact: int | None = None):
        h.tick(t, gen)
        ep.frames.append(Sample(seq, t, gen, b'', None, None, Motion(), 0))
        gj.trim(ep.frames[0].frame)
        if contact is not None:
            fc = Forecast(7, seq, t, contact, 0.9, 1.0, True)
            ep.forecasts.append(fc)
            sh.offer_contact(fc, move, gen, t / 1000.0, h.writer.control_epoch)

    step(84, 12850, 1, 13110)
    step(85, 13000, 1)
    saved = ep.clip(through_frame=85)
    expected_down = deepcopy((saved.opportunities, saved.trials, [(e.ms, e.key, e.down) for e in saved.inputs]))
    step(86, 13100, 1)
    done_clip = ep.clip(through_frame=86)
    expected_end = deepcopy((done_clip.opportunities, done_clip.trials, [(e.ms, e.key, e.down) for e in done_clip.inputs]))

    sh.publish(2, None, captured_ms=13100)
    h.writer.pending = (2, Drive(view='pan', keys=[]))
    publish_visits = 0
    for i in range(1, 301):
        t = 13100 + i * 50
        step(86 + i, t, 2, t + 190)
        before = gj.opportunities.visits
        h.clock[0] = (t + 8) / 1000.0
        h.writer.publish_evidence()
        publish_visits += gj.opportunities.visits - before
        if i in (1, 128, 255, 260, 300):
            c85 = ep.clip(through_frame=85)
            c86 = ep.clip(through_frame=86)
            assert (c85.opportunities, c85.trials, [(e.ms, e.key, e.down) for e in c85.inputs]) == expected_down
            assert (c86.opportunities, c86.trials, [(e.ms, e.key, e.down) for e in c86.inputs]) == expected_end

    # Incremental timeline never scans GuardJournal.opportunities during writer.publish_evidence().
    assert publish_visits == 0
    whole = ep.clip()
    stats = ep.stats()
    assert len(whole.opportunities) == 301 and whole.opportunities[:1] == expected_end[0]
    assert tuple(stats['guard_opportunities']) == whole.opportunities[-128:]
    assert whole.trials == expected_end[1] == tuple(stats['trials'])
    assert len(gj._timeline) == 301

    # Rolling trim(first_frame) releases evicted frames immediately and never borrows from future.
    gj.trim(200)
    assert len(gj._timeline) == 386 - 200 + 1
    assert gj.opportunity_snapshot_at(84, 86, through_ms=13100) == ()
    assert gj.opportunity_snapshot_at(84, 199, through_ms=28000) == ()
    assert len(gj.opportunity_snapshot_at(200, 386, through_ms=28500)) == 386 - 200 + 1
    # Previously sealed clip remains untouched after trim.
    assert (saved.opportunities, saved.trials, [(e.ms, e.key, e.down) for e in saved.inputs]) == expected_down


def test_opportunity_timeline_max_entries_eviction_and_out_of_order_trim():
    tl = OpportunityTimeline(max_versions_per_entry=4, max_entries=2)
    a = dict(frame=20, status='scheduled', lifecycle='scheduled')
    b = dict(frame=10, status='scheduled', lifecycle='scheduled')
    c = dict(frame=30, status='scheduled', lifecycle='scheduled')
    assert tl.record_locked(1000, a) is True
    assert tl.record_locked(1100, b) is True
    assert tl._frame_sorted is False
    assert tl.record_locked(1200, c) is True  # evicts oldest entry `a`
    assert tl._evicted is True and len(tl) == 2
    assert tl.select_locked(20, 20, through_ms=1200) == []
    assert [e['frame'] for e in tl.select_locked(0, 40, through_ms=1200)] == [10, 30]
    assert tl.trim_locked(25) == 1
    assert [e['frame'] for e in tl.select_locked(0, 40, through_ms=1200)] == [30]
    assert tl._frame_sorted is True
