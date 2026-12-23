"""Deterministic interleaving & boundary isolation tests for local clips vs ongoing episodes."""
from __future__ import annotations

from copy import deepcopy
from threading import Condition, Event
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.review import timeline
from src.computer_use.realtime.color_cues import CueEdge
from src.computer_use.realtime.cue_journal import CueEventJournal
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.policy import Box, Signal, Tuning
from tests.test_computer_use_temporal_objects import BAR, SIZE, scene


def test_cue_event_journal_reuses_unchanged_snapshots_coalesces_same_ms_and_never_leaks_future():
    with pytest.raises(ValueError):
        CueEventJournal(max_snapshots=0)
    with pytest.raises(ValueError):
        CueEventJournal(max_events=False)

    journal = CueEventJournal(max_snapshots=3, max_events=8)
    assert journal.record_execution(1000, ()) is False
    assert journal.at(10, through_ms=1000) == () and journal.latest() == ()

    e0 = dict(frame=10, state='finished', presses={'s': 1}, observed_bars={0: {'after': 0.1}})
    e1 = dict(frame=12, state='active', presses={'r': 1})
    assert journal.record_execution(1200, [e0, e1]) is True
    assert journal.record_observation(10, e0) is True
    assert journal.record_execution(1300, [e0, e1]) is False  # unchanged tick: O(1) no-op

    snap12 = journal.at(12, through_ms=1200)
    assert len(snap12) == 2

    # Mutate only e1 at 1400ms and record sensor observation at seq=14: e0 exec snapshot stays intact.
    e1['state'] = 'finished'
    e1['observed_bars'] = {1: {'after': 0.5}}
    assert journal.record_execution(1400, [e0, e1]) is True
    assert journal.record_observation(14, e1) is True
    snap14 = journal.at(14, through_ms=1400)
    assert snap12[1]['state'] == 'active' and 'observed_bars' not in snap12[1]
    assert snap14[1]['state'] == 'finished' and snap14[1]['observed_bars'][1]['after'] == 0.5
    # Sensor observation on seq=14 stays isolated from seq=12 even if execution snapshot matches.
    assert 'observed_bars' not in journal.at(12, through_ms=1400)[1]

    # Sensor settlement on seq=14 coalesces cleanly without mutating snap14.
    e1['settled_bars'] = {1: {'after': 0.7}}
    assert journal.record_observation(14, e1) is True
    assert 'settled_bars' not in snap14[1]
    assert journal.at(14, through_ms=1400)[1]['settled_bars'][1]['after'] == 0.7

    # Multi-ms advance + bounded eviction never returns a future snapshot.
    e2 = dict(frame=15, state='active', presses={'s': 1})
    e3 = dict(frame=16, state='active', presses={'r': 1})
    assert journal.record_execution(1500, [e0, e1, e2]) is True
    assert journal.record_execution(1600, [e0, e1, e2, e3]) is True
    assert journal._evicted is True
    assert journal.at(12, through_ms=1200) == ()  # evicted 1200ms never falls forward to 1400..1600ms
    assert len(journal.at(15, through_ms=1500)) == 3
    assert len(journal.latest()) == 4


def _make_harness(cues, *, controls=('s', 'r')):
    ep = Episode(SIZE, BAR, (), frozenset(), list(controls))
    clock = [10.0]
    device = NS(verify_reflex=lambda *args: True, check=lambda: None, reflex_edge=lambda *args: None)
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=SIZE[0], height=SIZE[1]), controls=list(controls))
    writer = DriveScheduler(device, NS(dispatched=lambda *args: None), 10.0, scope,
                            clock=lambda: clock[0], short=ep.short)
    writer.pending = 1, Drive(view='pan', keys=[], cues=cues)
    engine = NS(condition=Condition(), cancel=Event(), scheduler=writer, origin=10.0)
    return ep, writer, engine, clock


@pytest.mark.parametrize('case', ['initial', 'settled', 'next_trigger', 'inside'])
def test_interleaved_overtake_and_inside_control_match_boundary_without_changing_full_episode(case):
    def run(overtake: bool):
        cues = [
            dict(region=dict(x=12, y=12 + i * 24, width=100, height=12), hue=0, pattern='left_bar',
                 below=0.3, confirmations=8 if i and case == 'initial' else 2,
                 control=key, hold_ms=80, cooldown_ms=1000)
            for i, key in enumerate(('s', 'r'))
        ]
        ep, writer, engine, clock = _make_harness(cues)
        saved, boundary = [], []

        def publish(i: int):
            clock[0] = 10.0 + i * 0.065 - (0.049 if i >= 87 else 0.0)
            lv1 = 0.41
            if case == 'settled' and i >= 86:
                lv1 = 0.64
            if case == 'inside' and i >= 85:
                lv1 = 0.64
            if case == 'next_trigger' and i >= 86:
                lv1 = 0.1
            levels = ((0, 0.4 if i < 77 else 0.1 if i < 82 else 0.5), (1, lv1))
            edges = (CueEdge(0),) if i == 77 else (CueEdge(1),) if i == 87 and case == 'next_trigger' else ()
            match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1,
                               offset=None, status_revision=0, cue_levels=levels,
                               response_levels=levels, cue_edges=edges)
            sig = Signal(revision=1, seq=i, captured=clock[0], arrived=clock[0],
                         since=10.0, streak=2, match=match, controls=())
            with engine.condition:
                engine.latest_frame = NS(seq=i, captured=clock[0], pixels=scene(i))
                engine.signal = sig
                if i != 86 or case != 'inside':
                    writer.tick(sig, 1, Tuning(), lambda: False)

        def viewport(pixels):
            if engine.signal.seq == 86:
                if case == 'inside':
                    with engine.condition:
                        writer.tick(engine.signal, 1, Tuning(), lambda: False)
                boundary.append(deepcopy(list(writer.chunks.cue_events)))
                if overtake:
                    publish(87)
            return pixels

        def advance(*args, **kwargs):
            i = engine.signal.seq
            if ep.incidents.ready and not saved:
                clip = ep.incidents.ready[0]
                saved.append((clip, deepcopy(clip.cue_events), timeline(clip, max_frames=14)[1]))
            if i == 95:
                engine.cancel.set()
            else:
                if i == 86:
                    publish(87)
                    i += 1
                publish(i + 1)

        ep.trails.observe = advance
        publish(1)
        ep.observe(engine, NS(viewport=viewport))
        clip, sealed_cues, payload = saved[0]
        full = ep.clip()
        assert clip.samples[-1].frame == 86
        assert list(sealed_cues) == boundary[0]
        assert sealed_cues == clip.cue_events
        assert list(sealed_cues) == payload['cue_events']
        assert all(e.ms <= clip.samples[-1].ms for e in clip.inputs)
        return payload['displayed_frame_ids'], full.cue_events, full.inputs, sealed_cues

    seq_ids, seq_full, seq_edges, seq_sealed = run(False)
    ov_ids, ov_full, ov_edges, ov_sealed = run(True)
    assert seq_ids == ov_ids
    assert seq_full == ov_full
    assert seq_edges == ov_edges
    assert seq_sealed == ov_sealed
    if case == 'inside':
        assert seq_sealed[0]['settled_bars'][1]['frame'] == 86


def test_multi_frame_overtake_isolates_same_reaction_updates_and_cross_boundary_holds():
    """Scheduler overtakes by 4 frames (f87..f90) during f86 image processing:
    - f85 triggers multi-step cue (s@0ms hold 140ms -> r@130ms hold 80ms)
    - at f86 (5590ms): reaction is still active with only s pressed (held across 5590ms)
    - during f87..f90 overtake: s releases, r presses & releases, state->finished, observed_bars confirms, f90 triggers new cue
    - at f95 end: writer.release() dispatches a tail release after f95.ms
    """
    cues = [
        dict(region=dict(x=12, y=12, width=100, height=12), hue=0, pattern='left_bar', below=0.3,
             confirmations=2, control='s', hold_ms=140, cooldown_ms=1000,
             follow_up=[dict(control='r', at_ms=130, duration_ms=40)]),
        dict(region=dict(x=12, y=36, width=100, height=12), hue=0, pattern='left_bar', below=0.3,
             confirmations=2, control='a', hold_ms=80, cooldown_ms=200),
    ]
    ep, writer, engine, clock = _make_harness(cues, controls=('s', 'r', 'a'))
    saved, boundary = [], []

    def publish(i: int):
        clock[0] = 10.0 + i * 0.065
        levels = ((0, 0.4 if i < 85 else 0.1), (1, 0.4 if i < 90 else 0.1 if i == 90 else 0.4 if i < 95 else 0.1))
        edges = (CueEdge(0),) if i == 85 else (CueEdge(1),) if i in (90, 95) else ()
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1,
                           offset=None, status_revision=0, cue_levels=levels,
                           response_levels=levels, cue_edges=edges)
        sig = Signal(revision=1, seq=i, captured=clock[0], arrived=clock[0],
                     since=10.0, streak=2, match=match, controls=())
        with engine.condition:
            engine.latest_frame = NS(seq=i, captured=clock[0], pixels=scene(i))
            engine.signal = sig
            writer.tick(sig, 1, Tuning(), lambda: False)

    def viewport(pixels):
        if engine.signal.seq == 86:
            boundary.append(deepcopy(list(writer.chunks.cue_events)))
            for ahead in (87, 88, 89, 90):
                publish(ahead)
        return pixels

    def advance(*args, **kwargs):
        i = engine.signal.seq
        if ep.incidents.ready and not saved:
            clip = ep.incidents.ready[0]
            saved.append((clip, deepcopy(clip.cue_events), timeline(clip, max_frames=14)[1]))
        if i >= 95:
            # Tail release after last sampled frame f95 must remain visible on full episode clip.
            clock[0] += 0.030
            writer.release()
            engine.cancel.set()
        else:
            publish(i + 1)

    ep.trails.observe = advance
    publish(1)
    ep.observe(engine, NS(viewport=viewport))

    clip, sealed_cues, payload = saved[0]
    assert clip.samples[-1].frame == 86
    end_ms = clip.samples[-1].ms

    # Local f86 clip reflects exact f86 state: only f85 active with s pressed, no r, no finished, no f90.
    assert list(sealed_cues) == boundary[0]
    assert len(sealed_cues) == 1
    assert sealed_cues[0]['frame'] == 85
    assert sealed_cues[0]['state'] == 'active'
    assert sealed_cues[0]['presses'] == {'s': 1}
    assert [step['control'] for step in sealed_cues[0]['action_order']] == ['s']
    assert 'observed_bars' not in sealed_cues[0]

    # Cross-boundary held key 's' stays visible in clip with explicit missing_up incompleteness; no post-end edges.
    assert all(e.ms <= end_ms for e in clip.inputs)
    assert any(e.key == 's' and e.down for e in clip.inputs)
    assert not any(e.key == 's' and not e.down for e in clip.inputs)
    assert not any(e.key in ('r', 'a') for e in clip.inputs)
    assert payload['execution_audit']['complete'] is False
    assert 'missing_up' in payload['execution_audit']['incomplete_reasons']
    s_windows = [w for w in payload['inputs'] if w['key'] == 's']
    assert s_windows and s_windows[-1]['down'] <= end_ms and s_windows[-1]['up'] is None

    # Full ongoing episode retains completed f85 (s+r+observed_bars), f90, f95, complete [down, up) for s,
    # and the real post-f95 tail release edge emitted by writer.release().
    full = ep.clip()
    assert len(full.cue_events) == 3
    assert full.cue_events[0]['state'] == 'finished'
    assert full.cue_events[0]['presses'] == {'s': 1, 'r': 1}
    assert 0 in full.cue_events[0]['observed_bars']
    assert full.cue_events[1]['frame'] == 90
    assert full.cue_events[2]['frame'] == 95
    full_inputs = timeline(full)[1]['inputs']
    full_s = [w for w in full_inputs if w['key'] == 's']
    assert full_s and full_s[-1]['down'] <= end_ms and full_s[-1]['up'] > end_ms
    assert any(e.key == 'a' and not e.down and e.ms > full.samples[-1].ms for e in full.inputs)


def test_cross_boundary_held_key_preserves_release_in_next_window_and_full_episode():
    cues = [dict(region=dict(x=12, y=12, width=100, height=12), hue=0, pattern='left_bar',
                 below=0.3, confirmations=2, control='s', hold_ms=120, cooldown_ms=1000)]
    ep, writer, engine, clock = _make_harness(cues, controls=('s',))
    saved = []

    def publish(i: int):
        clock[0] = 10.0 + i * 0.065
        levels = ((0, 0.4 if i < 85 else 0.1),)
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1,
                           offset=None, status_revision=0, cue_levels=levels, response_levels=levels,
                           cue_edges=(CueEdge(0),) if i == 85 else ())
        sig = Signal(revision=1, seq=i, captured=clock[0], arrived=clock[0],
                     since=10.0, streak=2, match=match, controls=())
        with engine.condition:
            engine.latest_frame = NS(seq=i, captured=clock[0], pixels=scene(i))
            engine.signal = sig
            writer.tick(sig, 1, Tuning(), lambda: False)

    def viewport(pixels):
        if engine.signal.seq == 86:
            publish(87)  # f87 releases 's' (130ms >= hold_ms=120) while f86 is still in image processing
        return pixels

    def advance(*args, **kwargs):
        cur = ep.latest.sample.frame
        if ep.incidents.ready and not saved:
            clip = ep.incidents.ready[0]
            saved.append((clip, timeline(clip, max_frames=14)[1]))
        if cur >= 90:
            engine.cancel.set()
        elif engine.signal.seq <= cur:
            publish(cur + 1)

    ep.trails.observe = advance
    publish(1)
    ep.observe(engine, NS(viewport=viewport))

    clip, payload = saved[0]
    assert clip.samples[-1].frame == 86
    end_ms = clip.samples[-1].ms
    assert all(e.ms <= end_ms for e in clip.inputs)
    assert any(e.key == 's' and e.down for e in clip.inputs)
    assert not any(e.key == 's' and not e.down for e in clip.inputs)
    assert payload['execution_audit']['complete'] is False
    assert 'missing_up' in payload['execution_audit']['incomplete_reasons']

    after_86 = ep.clip().after(86)
    assert after_86.samples[0].frame == 87
    after_payload = timeline(after_86, max_frames=14)[1]
    assert any(e.key == 's' and not e.down for e in after_86.inputs)
    assert 'missing_down' in after_payload['execution_audit']['incomplete_reasons']

    full = ep.clip()
    full_payload = timeline(full)[1]
    assert full_payload['execution_audit']['complete'] is True
    s_win = [w for w in full_payload['inputs'] if w['key'] == 's']
    assert len(s_win) == 1 and s_win[0]['down'] <= end_ms < s_win[0]['up']


def test_empty_cue_events_at_seal_never_leaks_first_cue_triggered_on_overtaking_frame():
    cues = [dict(region=dict(x=12, y=12, width=100, height=12), hue=0, pattern='left_bar',
                 below=0.3, confirmations=2, control='r', hold_ms=80, cooldown_ms=1000)]
    ep, writer, engine, clock = _make_harness(cues, controls=('r',))
    saved = []

    def publish(i: int):
        clock[0] = 10.0 + i * 0.065 - (0.049 if i >= 87 else 0.0)
        levels = ((0, 0.4 if i < 87 else 0.1),)
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1,
                           offset=None, status_revision=0, cue_levels=levels, response_levels=levels,
                           cue_edges=(CueEdge(0),) if i == 87 else ())
        sig = Signal(revision=1, seq=i, captured=clock[0], arrived=clock[0],
                     since=10.0, streak=2, match=match, controls=())
        with engine.condition:
            engine.latest_frame = NS(seq=i, captured=clock[0], pixels=scene(i))
            engine.signal = sig
            writer.tick(sig, 1, Tuning(), lambda: False)

    def viewport(pixels):
        if engine.signal.seq == 86:
            publish(87)
        return pixels

    def advance(*args, **kwargs):
        i = engine.signal.seq
        if ep.incidents.ready and not saved:
            clip = ep.incidents.ready[0]
            saved.append((clip, timeline(clip, max_frames=14)[1]))
        if i == 92:
            engine.cancel.set()
        else:
            publish(i + 1)

    ep.trails.observe = advance
    publish(1)
    ep.observe(engine, NS(viewport=viewport))

    clip, payload = saved[0]
    assert clip.samples[-1].frame == 86
    assert clip.cue_events == ()
    assert 'cue_events' not in payload and 'cue_event_limits' not in payload
    assert clip.inputs == ()
    # Full episode still captures the f87 reaction and its input.
    full = ep.clip()
    assert len(full.cue_events) == 1 and full.cue_events[0]['frame'] == 87
    assert any(e.key == 'r' and e.down for e in full.inputs)
