"""Portable regressions for per-trial incremental retention, O(1) idle response queries, and trim reclamation."""
from __future__ import annotations

from collections import deque
from copy import deepcopy
import gc
import inspect
import sys
from types import SimpleNamespace as NS
import weakref

import pytest

from src.computer_use.fast_actor.learning.recording_types import Sample, SceneState
from src.computer_use.realtime.drive_contracts import Drive
from src.computer_use.realtime.move_clock import Forecast, GuardPlan
from src.computer_use.realtime.trajectory import Motion
from src.computer_use.realtime.trial_journal import TrialEventJournal
from src.computer_use.realtime.trial_journal_records import PressedResponseIndex
from tests.test_computer_use_edge_ownership import _make_harness


def _short(clip):
    return (
        [(e.ms, e.key, e.down) for e in clip.inputs],
        [(t['frame'], t['state'], dict(t['presses'])) for t in clip.trials],
    )


def _count_response_loop_visits(fn):
    target = PressedResponseIndex.latest_frame
    body, start_line = inspect.getsourcelines(target)
    marks = {start_line + i for i, line in enumerate(body) if 'rec = self.records[idx]' in line}
    assert marks, 'expected pressed-index loop line in PressedResponseIndex.latest_frame'
    visits = 0

    def tracer(frame, event, arg):
        nonlocal visits
        if frame.f_code is target.__code__:
            if event == 'line' and frame.f_lineno in marks:
                visits += 1
            return tracer
        return None

    old = sys.gettrace()
    try:
        sys.settrace(tracer)
        result = fn()
    finally:
        sys.settrace(old)
    return result, visits


def test_retained_135_guard_trials_keep_old_cuts_avoid_idle_scans_and_reclaim_on_trim():
    h = _make_harness()
    ep, sh = h.episode, h.episode.short
    gj, tj = sh.guard_journal, h.writer.trial_journal
    sh.publish(1, None, guard=GuardPlan(control='j', hold_ms=90, earliest_ms=250, latest_ms=60), captured_ms=900)
    h.writer.pending = (1, Drive(view='pan', keys=[]))
    move = NS(number=7, experiment=lambda *a, **kw: 120, counter=None)

    def sample(t: int, offer: bool = False):
        h.tick(t)
        s = Sample(t, t, 1, b'', None, None, Motion(), 0)
        ep.frames.append(s)
        gj.trim(ep.frames[0].frame)
        if offer:
            fc = Forecast(7, t, t, t + 180, 0.9, 1.0, True)
            sh.offer_contact(fc, move, 1, t / 1000.0, h.writer.control_epoch)
        ep.incidents.observe(ep, SceneState(s, {}, ()))

    saved = None
    at_down = at_end = None
    last_t = 1000
    for n in range(1, 136):
        t = 1000 + 200 * (n - 1)
        last_t = t
        sample(t, offer=True)
        sample(t + 70)
        if n == 1:
            saved = ep.clip(through_frame=1070)
            at_down = deepcopy(_short(saved))
        sample(t + 170)
        if n == 1:
            at_end = deepcopy(_short(ep.clip(through_frame=1170)))
        if n in (1, 64, 65, 100, 128, 129, 130, 135):
            assert _short(ep.clip(through_frame=1070)) == at_down
            assert _short(ep.clip(through_frame=1170)) == at_end

    assert saved is not None and _short(saved) == at_down
    assert len(h.physical) == 270 and h.physical == [(e.ms, e.key, e.down) for e in ep.clip().inputs]
    assert len(ep.clip().trials) == 135 and len(ep.stats()['trials']) == 64
    assert ep.incidents.last_response == last_t
    assert len(tj) == 135

    # 32 unchanged samples must visit 0 trial records in latest_response_frame (O(1) fast path).
    before_resp = ep.incidents.last_response

    def observe_32_idle():
        for k in range(1, 33):
            s = Sample(last_t + 170 + k * 50, last_t + 170 + k * 50, 1, b'', None, None, Motion(), 0)
            ep.incidents.observe(ep, SceneState(s, {}, ()))

    _, idle_visits = _count_response_loop_visits(observe_32_idle)
    assert idle_visits == 0
    assert ep.incidents.last_response == before_resp

    # Trimming past frame 5000 releases older trial records & pressed index entries without borrowing future.
    gj.trim(5000)
    expected_remaining = sum(1 for n in range(1, 136) if 1000 + 200 * (n - 1) >= 5000)
    assert len(tj) == expected_remaining
    assert len(tj._pressed) == expected_remaining
    assert ep.clip(through_frame=1070).trials == ()
    assert ep.clip(through_frame=1170).trials == ()
    assert _short(saved) == at_down


def test_latest_response_frame_handles_non_response_tail_future_press_and_same_frame_trials():
    tj = TrialEventJournal()
    reasons = frozenset({'timed_guard', 'key_prompt'})
    t1 = dict(frame=100, reason='timed_guard', state='active', presses={'j': 1})
    t2 = dict(frame=120, reason='non_response_meta', state='finished', presses={'x': 1})
    t3 = dict(frame=130, reason='key_prompt', state='active', presses={})
    t4_same_a = dict(frame=140, reason='timed_guard', state='active', presses={'j': 1})
    t4_same_b = dict(frame=140, reason='key_prompt', state='active', presses={})

    assert tj.record_execution(1000, [t1, t2, t3]) is True
    # t2 is at tail with non-matching reason -> walks past t2 and finds t1 in 2 visits.
    res, visits = _count_response_loop_visits(
        lambda: tj.latest_response_frame(130, through_ms=1000, after_frame=50, reasons=reasons)
    )
    assert res == 100 and visits == 2

    # t3 gets pressed later at 1100ms -> querying at through_ms=1000 must NOT consume the future 1100ms press.
    t3['presses'] = {'f': 1}
    assert tj.record_execution(1100, [t1, t2, t3]) is True
    assert tj.latest_response_frame(130, through_ms=1000, after_frame=100, reasons=reasons) is None
    assert tj.latest_response_frame(130, through_ms=1000, after_frame=50, reasons=reasons) == 100
    res_now, visits_now = _count_response_loop_visits(
        lambda: tj.latest_response_frame(130, through_ms=1100, after_frame=100, reasons=reasons)
    )
    assert res_now == 130 and visits_now == 1

    # Two trials on the same frame 140: t4_same_a pressed at 1200ms, t4_same_b pressed at 1300ms.
    assert tj.record_execution(1200, [t1, t2, t3, t4_same_a, t4_same_b]) is True
    t4_same_b['presses'] = {'f': 1}
    assert tj.record_execution(1300, [t1, t2, t3, t4_same_a, t4_same_b]) is True
    assert tj.latest_response_frame(140, through_ms=1200, after_frame=130, reasons=reasons) == 140
    assert tj.latest_response_frame(140, through_ms=1300, after_frame=130, reasons=reasons) == 140


@pytest.mark.parametrize('frames', [(10, 20), (20, 10)])
def test_trim_prunes_pressed_responses_and_keeps_first_retained_frame(frames):
    journal = TrialEventJournal()
    trials = [
        dict(frame=frame, reason='timed_guard', state='finished', presses={'j': 1})
        for frame in frames
    ]
    assert journal.record_execution(1000, trials)
    query = dict(through_ms=1000, after_frame=0, reasons=frozenset({'timed_guard'}))
    assert journal.latest_response_frame(10, **query) == 10
    assert journal.trim(20) == 1
    assert journal.latest_response_frame(10, **query) is None
    assert journal.latest_response_frame(20, **query) == 20
    assert journal.trim(21) == 1
    assert journal.latest_response_frame(20, **query) is None


def test_trial_journal_version_eviction_max_entries_weakref_non_pinning_and_clear():
    class Row(dict):
        pass

    with pytest.raises(ValueError):
        TrialEventJournal(max_versions_per_entry=0)
    with pytest.raises(ValueError):
        TrialEventJournal(max_entries=0)

    # 1) Per-entry version eviction never falls forward.
    tj = TrialEventJournal(max_versions_per_entry=2, max_entries=2)
    e0 = Row(frame=10, reason='timed_guard', state='active', presses={})
    assert tj.record_execution(1000, [e0]) is True
    e0['presses'] = {'j': 1}
    assert tj.record_execution(1100, [e0]) is True
    e0['state'] = 'finished'
    assert tj.record_execution(1200, [e0]) is True
    assert tj._evicted is True
    assert tj.at(10, through_ms=1000) == ()
    assert tj.at(10, through_ms=1100)[0]['state'] == 'active'
    assert tj.at(10, through_ms=1200)[0]['state'] == 'finished'

    # 2) max_entries eviction drops oldest record + its bars and pressed index.
    e0['bars_before'] = {0: 0.5}
    assert tj.record_bars(1200, [e0]) is True
    e1 = Row(frame=20, reason='timed_guard', state='finished', presses={'j': 1})
    e2 = Row(frame=30, reason='timed_guard', state='finished', presses={'j': 1})
    assert tj.record_execution(1300, [e0, e1, e2]) is True
    assert len(tj) == 2
    assert tj.at(10, through_ms=1200) == ()
    assert [t['frame'] for t in tj.at(30, through_ms=1300)] == [20, 30]

    # 3) Rolling queue without pinning evicted objects: only live queue objects stay referenced.
    j = TrialEventJournal(max_snapshots=7)
    q: deque[Row] = deque(maxlen=4)
    refs = []
    for k in range(1, 41):
        ev = Row(frame=k, reason='timed_guard', state='active', presses={'j': 1})
        refs.append(weakref.ref(ev))
        q.append(ev)
        j.record_execution(k * 10, q)
        ev['state'] = 'finished'
        j.record_execution(k * 10, q)
    del ev
    gc.collect()
    assert sum(r() is not None for r in refs) == 4
    q.clear()
    j.clear()
    gc.collect()
    assert not any(r() is not None for r in refs)
    assert len(j) == 0 and len(j._pressed) == 0 and j._pressed.max_frame == -1
