"""Portable regressions for cue diagnostics ordering/trim, nested resume terminals, and late bar cleanup."""
from __future__ import annotations

from collections import Counter, deque
from copy import deepcopy
import gc
from threading import Condition, Event
from types import SimpleNamespace as NS
import weakref

import pytest

from src.computer_use.fast_actor.learning import recording
from src.computer_use.fast_actor.learning.receipt import local_timing
from src.computer_use.fast_actor.learning.review import timeline
from src.computer_use.realtime.color_cues import ColorOnsets, CueEdge
from src.computer_use.realtime.cue_diagnostics import merge_dispatch_skips
from src.computer_use.realtime.cue_diagnostics_journal import CueDiagnosticsJournal
from src.computer_use.realtime.cue_journal import CueEventJournal
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.policy import Box, Signal, Tuning
from tests.test_computer_use_temporal_objects import BAR, SIZE, scene


def _diag_brief(rows):
    return [
        {k: r.get(k, 0) for k in ('control', 'frames', 'triggers', 'dispatched', 'blocked_cooldown')}
        for r in rows
    ]


def _policy(key: str | None) -> Drive:
    cues = [] if not key else [dict(
        region=dict(x=12, y=12, width=100, height=12), hue=0, pattern='left_bar',
        below=0.3, on_visible_below=True, confirmations=1, control=key, hold_ms=80, cooldown_ms=10000,
    )]
    return Drive(view='pan', keys=[], cues=cues)


@pytest.mark.parametrize('case,order', [
    ('switch', 'before'),
    ('switch', 'after'),
    ('switch', 'exact'),
    ('switch', 'skip'),
    ('switch', 'ahead'),
    ('renew', 'after'),
    ('empty', 'after'),
    ('retire', 'after'),
    ('empty_tail', 'before'),
    ('retained', 'exact'),
])
def test_color_onsets_diagnostics_respect_sample_order_empty_policy_and_retained_window(case, order):
    ep = recording.Episode(SIZE, BAR, (), frozenset(), ['s', 'r'])
    clock = [10.0]
    raw_edges = []
    device = NS(
        verify_reflex=lambda *a: True,
        check=lambda: None,
        reflex_edge=lambda k, d: raw_edges.append((round((clock[0] - 10.0) * 1000), k, d)),
    )
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=SIZE[0], height=SIZE[1]), controls=['s', 'r'])
    w = DriveScheduler(device, NS(dispatched=lambda *a: None), 10.0, scope, clock=lambda: clock[0], short=ep.short)
    engine = NS(condition=Condition(), cancel=Event(), scheduler=w, origin=10.0)
    gen = 1
    drive = _policy('s')
    w.pending = (gen, drive)
    detector = ColorOnsets(drive.cues, 1.0)
    saved = []
    expected = []

    def tick():
        with engine.condition:
            w.tick(engine.signal, 1, Tuning(), lambda: False)

    def publish(i: int):
        nonlocal gen, drive, detector
        if (i == 86 and case in ('switch', 'renew', 'empty', 'empty_tail')) or (i == 87 and case == 'retire'):
            gen = 2
            drive = _policy('r' if case == 'switch' else 's' if case == 'renew' else None)
            w.pending = (gen, drive)
            if case != 'renew':
                detector = ColorOnsets(drive.cues, 1.0) if drive.cues else None
        clock[0] = 10.0 + (i * 0.065 if i <= 86 else 5.590 + (i - 86) * 0.016)
        bgr = scene(i)
        low = i == 77 or (i == 86 and case in ('switch', 'renew', 'retire'))
        bgr[12:24, 12:12 + (15 if low else 75)] = (0, 0, 255)
        if detector:
            detector.observe(bgr, clock[0])
        rows = detector.diagnostics() if detector else ()
        match = DriveMatch(
            score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=gen, offset=None, status_revision=0,
            cue_diagnostics=rows, cue_edges=tuple(detector.edges) if detector else (),
            cue_levels=tuple(detector.levels.items()) if detector else (),
            resources=tuple(detector.readings.values()) if detector else (),
        )
        engine.signal = Signal(revision=1, seq=i, captured=clock[0], arrived=clock[0],
                               since=10.0, streak=2, match=match, controls=())
        engine.latest_frame = NS(seq=i, captured=clock[0], pixels=bgr)
        if i == 86:
            if order == 'exact':
                tick()
            expected.extend(merge_dispatch_skips(rows, list(w.chunks.cue_events), gen))
            if order == 'before':
                clock[0] += 0.010
                tick()
        else:
            tick()
        if case == 'retained' and i - 86 in (255, 256, 300):
            reread = ep.clip(through_frame=86)
            assert list(reread.cue_diagnostics) == expected

    def viewport(bgr):
        if engine.signal.seq == 86 and order == 'ahead':
            publish(87)
        return bgr

    def advance(*args, **kwargs):
        i = ep.latest.sample.frame
        if i == 85 and case == 'empty_tail':
            publish(86)
            engine.cancel.set()
            return
        if i == 86:
            clip = ep.incidents.ready[0]
            assert clip.samples[-1].frame == 86
            saved.append(clip)
            if order == 'after':
                clock[0] += 0.010
                tick()
        end = 386 if case == 'retained' else 95
        if i >= end:
            engine.cancel.set()
            return
        target = i + 1 if i < 86 else min(end, i + 3)
        for k in range(engine.signal.seq + 1, target + 1):
            publish(k)

    ep.trails.observe = advance
    publish(1)
    ep.observe(engine, NS(viewport=viewport))
    w.release()

    full = ep.clip()
    assert raw_edges == [(e.ms, e.key, e.down) for e in full.inputs]
    state_diag = _diag_brief(w.state_snapshot().get('cue_diagnostics', ()))
    receipt_diag = _diag_brief(local_timing(w.stats())['cue_diagnostics'])
    prompt_diag = _diag_brief(ep.latest_cue_diagnostics)
    whole_diag = _diag_brief(full.cue_diagnostics)
    assert whole_diag == state_diag == receipt_diag == prompt_diag
    if case in ('empty', 'retire', 'empty_tail'):
        assert whole_diag == []

    if saved:
        reread = ep.clip(through_frame=86)
        assert list(saved[0].cue_diagnostics) == expected
        assert list(reread.cue_diagnostics) == expected
        assert _diag_brief(timeline(saved[0], max_frames=14)[1].get('cue_diagnostics', ())) == _diag_brief(expected)

    if case == 'retained':
        # Explicit trim releases frames < 90 immediately without borrowing from future.
        assert w.trim_cue_diagnostics(90) > 0
        assert w.cue_diagnostics_at(86, through_ms=5590) == ()


def test_cue_diagnostics_journal_out_of_order_trim_and_bounded_eviction():
    with pytest.raises(ValueError):
        CueDiagnosticsJournal(max_entries=0)
    dj = CueDiagnosticsJournal(max_entries=3)
    r87 = (dict(index=0, control='r', frames=2, triggers=1),)
    r86 = (dict(index=0, control='r', frames=1, triggers=0),)
    assert dj.record(87, 2, r87) is True
    # Out-of-order insert of older frame 86 must not overwrite newer latest 87.
    assert dj.record(86, 2, r86) is True
    assert dj.at(86) == (2, r86)
    assert dj.at(87) == (2, r87)
    assert dj.latest() == (2, r87)
    # Explicit empty diagnostic overrides prior policy cleanly.
    assert dj.record(88, 3, ()) is True
    assert dj.at(88) == (3, ())
    assert dj.latest() == (3, ())
    # Bounded eviction (max_entries=3) drops oldest (86) without borrowing from future.
    assert dj.record(89, 3, ()) is True
    assert dj.at(86) is None and len(dj) == 3
    # Trim releases < 88 and blocks zombie resurrection while keeping latest.
    assert dj.trim(88) == 1
    assert dj.at(87) is None
    assert dj.record(85, 1, r86) is False
    assert dj.latest() == (3, ())


@pytest.mark.parametrize('variant', ['recovery', 'cancel'])
@pytest.mark.parametrize('interrupts', [4, 6])
def test_nested_no_press_interrupts_still_publish_earlier_live_terminal_state(variant, interrupts):
    ep = recording.Episode(SIZE, BAR, (), frozenset(), ['s', 'j', 'r'])
    clock = [10.0]
    raw_edges = []
    device = NS(
        verify_reflex=lambda *a: True,
        check=lambda: None,
        reflex_edge=lambda k, d: raw_edges.append((round((clock[0] - 10.0) * 1000), k, d)),
    )
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=SIZE[0], height=SIZE[1]), controls=['s', 'j', 'r'])
    w = DriveScheduler(device, NS(dispatched=lambda *a: None), 10.0, scope, clock=lambda: clock[0], short=ep.short)
    engine = NS(condition=Condition(), cancel=Event(), scheduler=w, origin=10.0)
    cues = [
        dict(region=dict(x=12, y=12 + k * 24, width=100, height=12), hue=0, pattern='area',
             rise=0.25, control=key, hold_ms=30, cooldown_ms=100)
        for k, key in enumerate(('s', 'j'))
    ]
    cues[0].update(
        hold_ms=130, resume_within_ms=1500, recovery_ms=100,
        follow_up=[dict(control='r', at_ms=680, duration_ms=80)],
    )
    cues[1]['delay_ms'] = 20
    w.pending = (1, Drive(view='pan', keys=[], cues=cues))
    source_76 = []

    def publish(i: int):
        clock[0] = 10.0 + i * 0.065
        edges = (CueEdge(0),) if i == 63 else ((CueEdge(1),) if i in range(64, 64 + interrupts * 2, 2) else ())
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1,
                           offset=None, status_revision=0, cue_edges=edges)
        engine.latest_frame = NS(seq=i, captured=clock[0], pixels=scene(i))
        engine.signal = Signal(revision=1, seq=i, captured=clock[0], arrived=clock[0],
                               since=10.0, streak=2, match=match, controls=())
        with engine.condition:
            w.tick(engine.signal, 1, Tuning(), lambda: False)

    def advance(*args, **kwargs):
        s = ep.latest.sample
        if s.frame == 76:
            source_76.extend(deepcopy(list(w.chunks.cue_events)))
            assert not w.down
            if variant == 'cancel':
                clock[0] += 0.020
                w.release()
                engine.cancel.set()
                return
        if s.frame == 86:
            engine.cancel.set()
        else:
            publish(s.frame + 1)

    ep.trails.observe = advance
    publish(1)
    ep.observe(engine, NS(viewport=lambda px: px))

    full = ep.clip()
    expected_state = 'cancelled' if variant == 'cancel' else 'finished'
    assert raw_edges == [(e.ms, e.key, e.down) for e in full.inputs]
    assert w.chunks.cue_events[0]['state'] == expected_state
    assert w.cue_events_latest()[0]['state'] == expected_state
    assert full.cue_events[0]['state'] == expected_state
    assert ep.clip(through_frame=76).cue_events[0]['state'] == source_76[0]['state'] == 'resumed'
    if variant == 'recovery':
        clip = ep.incidents.ready[0]
        assert clip.cue_events[0]['state'] == 'finished'
        assert timeline(clip, max_frames=14)[1]['cue_events'][0]['state'] == 'finished'


@pytest.mark.parametrize('extra', [63, 64, 65])
def test_late_bar_observations_never_leave_unreferenced_entries_and_reclaim_on_eviction(extra):
    ep = recording.Episode(SIZE, None, (), frozenset(), ['s'])
    clock = [10.0]
    raw_edges = []
    dev = NS(
        verify_reflex=lambda *a: True,
        check=lambda: None,
        reflex_edge=lambda k, d: raw_edges.append((round((clock[0] - 10.0) * 1000), k, d)),
    )
    w = DriveScheduler(
        dev, NS(dispatched=lambda *a: None), 10.0,
        NS(max_ms=None, area=Box(x=0, y=0, width=SIZE[0], height=SIZE[1]), controls=['s']),
        clock=lambda: clock[0], short=ep.short,
    )
    cue = dict(region=dict(x=12, y=12, width=100, height=12), hue=0, pattern='left_bar',
               below=0.30, confirmations=1, control='s', hold_ms=1410, cooldown_ms=1500)
    drive = Drive(view='pan', keys=[], cues=[cue])
    w.pending = (1, drive)
    onsets = ColorOnsets(drive.cues, 1.0)
    journal = w.cue_journal

    for cycle in range(6):
        for step in range(1, 166):
            i = cycle * 165 + step
            clock[0] = 10.0 + i * 0.010
            bgr = scene(i, damage=False)
            low = step % 2 == 0 and step <= 2 * (extra + 1)
            bgr[12:24, 12:12 + (15 if low else 80)] = (0, 0, 255)
            onsets.observe(bgr, clock[0])
            match = DriveMatch(
                score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1, offset=None, status_revision=0,
                cue_edges=tuple(onsets.edges), cue_diagnostics=onsets.diagnostics(),
                cue_levels=tuple(onsets.levels.items()), response_levels=tuple(onsets.response_levels.items()),
                resources=tuple(onsets.readings.values()),
            )
            sig = Signal(revision=1, seq=i, captured=clock[0], arrived=clock[0],
                         since=10.0, streak=2, match=match, controls=())
            w.tick(sig, 1, Tuning(), lambda: False)
        refs = Counter(tok for _, items in journal._exec_history for tok, _ in items)
        assert refs == journal._token_refcount
        assert set(journal._obs_history) <= set(refs)
        assert set(journal._id_by_token) <= set(refs)
    assert raw_edges == [(e.ms, e.key, e.down) for e in ep.edges]


def test_cue_journal_late_observation_attaches_while_retained_and_drops_when_evicted_without_pinning():
    class Row(dict):
        pass

    j = CueEventJournal(max_snapshots=5, max_events=2)
    q: deque[Row] = deque(maxlen=2)
    e0 = Row(frame=1, policy=1, cue_index=0, state='active', presses={'s': 1})
    ref0 = weakref.ref(e0)
    q.append(e0)
    assert j.record_execution(100, q) is True

    # Push e0 out of live queue (maxlen=2) while e0 is still referenced in _exec_history (max_snapshots=5).
    for k in (2, 3):
        q.append(Row(frame=k, policy=1, cue_index=0, state='coalesced', presses={}))
        assert j.record_execution(100 + k * 10, q) is True

    # Late bar confirmation for e0 still attaches to e0's retained token and is visible on historical read.
    e0['settled_bars'] = {0: {'frame': 3, 'delta': 0.25}}
    assert j.record_observation(3, e0) is True
    hist_read = j.at(3, through_ms=100)
    assert len(hist_read) == 1 and hist_read[0]['settled_bars'][0]['frame'] == 3
    refs = Counter(tok for _, items in j._exec_history for tok, _ in items)
    assert set(j._obs_history) <= set(refs)

    # Journal must NOT hold a strong reference to e0 once caller releases it (only live queue items stay pinned).
    e0_id = id(e0)
    del e0
    gc.collect()
    assert ref0() is None

    # Evict e0's last snapshot from _exec_history -> all observation & retained id metadata reclaimed.
    for k in (4, 5, 6, 7):
        q.append(Row(frame=k, policy=1, cue_index=0, state='coalesced', presses={}))
        assert j.record_execution(100 + k * 10, q) is True
    refs_after = Counter(tok for _, items in j._exec_history for tok, _ in items)
    assert refs_after == j._token_refcount
    assert j._obs_history == {}
    assert e0_id not in j._retained_by_id

    # Observation for an unrecorded/evicted event returns False and creates zero orphan entries.
    orphan = Row(frame=1, policy=1, cue_index=0, state='active', presses={'s': 1}, settled_bars={0: {'frame': 9}})
    assert j.record_observation(9, orphan) is False
    assert j._obs_history == {}
