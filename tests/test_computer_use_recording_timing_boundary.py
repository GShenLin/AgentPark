"""Deterministic regressions for same-signal late dispatch, full-episode tails, 64-event diagnostics, and trial boundaries."""
from __future__ import annotations

from copy import deepcopy
from threading import Condition, Event
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.review import timeline
from src.computer_use.realtime.action_space import ActionChunk
from src.computer_use.realtime.color_cues import CueEdge
from src.computer_use.realtime.cue_diagnostics import CueDiagnostics
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.trial_journal import TrialEventJournal
from tests.test_computer_use_temporal_objects import BAR, SIZE, scene


def _compact(events):
    keys = ('frame', 'state', 'presses', 'action_order', 'finished_at_ms', 'observed_bars', 'settled_bars')
    return [{k: e[k] for k in keys if k in e} for e in events]


def _run_same_signal(case: str, early: bool):
    ep = Episode(SIZE, BAR, (), frozenset(), ['s', 'r'])
    clock = [10.0]
    raw: list[tuple[int, str, bool]] = []

    def device_edge(key: str, down: bool):
        if down and ((case == 'native_delay' and key == 's') or (case == 'split_chord' and len(raw) == 1)):
            clock[0] += 0.006
        raw.append((round((clock[0] - 10.0) * 1000), key, down))

    device = NS(verify_reflex=lambda *a: True, check=lambda: None, reflex_edge=device_edge)
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=SIZE[0], height=SIZE[1]), controls=['s', 'r'])
    w = DriveScheduler(device, NS(dispatched=lambda *a: None), 10.0, scope, clock=lambda: clock[0], short=ep.short)
    engine = NS(condition=Condition(), cancel=Event(), scheduler=w, origin=10.0)

    cues = [
        dict(region=dict(x=12, y=12 + i * 24, width=100, height=12), hue=0, pattern='left_bar',
             below=0.3, confirmations=2, control=key, hold_ms=80, cooldown_ms=1000)
        for i, key in enumerate(('s', 'r'))
    ]
    if case in ('follow', 'unsampled'):
        cues[0].update(hold_ms=140, follow_up=[dict(control='r', at_ms=71, duration_ms=40)])
    if case == 'split_chord':
        cues[0].update(hold_ms=140, follow_up=[dict(control='r', at_ms=0, duration_ms=80)])
    if case == 'finish':
        cues[0].update(hold_ms=70)
    w.pending = (1, Drive(view='pan', keys=[], cues=cues))

    saved = []
    trigger = {
        'follow': 85, 'unsampled': 85, 'finish': 85, 'native_delay': 86, 'new_delay': 86,
        'exact': 86, 'split_chord': 86, 'confirm': 77, 'tail_only': 87, 'tail_cleanup': 86, 'tail_feedback': 77,
    }[case]

    def step():
        with engine.condition:
            w.tick(engine.signal, 1, Tuning(), lambda: False)

    def publish(i: int):
        clock[0] = 10.0 + i * 0.065
        first = 0.4 if i < trigger else 0.1 if case not in ('confirm', 'tail_feedback') or i < 82 else 0.5
        changed = (case == 'confirm' and i >= 85) or (case == 'tail_feedback' and i >= 86)
        lv = ((0, first), (1, 0.64 if changed else 0.41))
        edges = (CueEdge(0),) if i == trigger else ()
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1,
                           offset=None, status_revision=0, cue_levels=lv, response_levels=lv, cue_edges=edges)
        engine.latest_frame = NS(seq=i, captured=clock[0], pixels=scene(i))
        engine.signal = Signal(revision=1, seq=i, captured=clock[0], arrived=clock[0],
                               since=10.0, streak=2, match=match, controls=())
        if i != 86 or case not in ('new_delay', 'confirm'):
            step()

    def late():
        if case in ('follow', 'unsampled', 'finish', 'new_delay', 'confirm'):
            clock[0] += 0.010
            step()

    def viewport(pixels):
        if engine.signal.seq == 86 and early:
            late()
        return pixels

    def advance(*args, **kwargs):
        i = engine.signal.seq
        if case == 'unsampled' and i == 84:
            publish(85)
            publish(86)
            return
        if i == 86:
            clip = ep.incidents.ready[0]
            saved.append((clip, deepcopy(clip.cue_events), timeline(clip, max_frames=14)[1]))
            if not early:
                late()
            if case in ('tail_only', 'tail_cleanup', 'tail_feedback'):
                if case in ('tail_only', 'tail_feedback'):
                    publish(87)
                clock[0] += 0.030
                w.release()
                engine.cancel.set()
                return
        if i >= 92:
            engine.cancel.set()
        else:
            publish(i + 1)

    ep.trails.observe = advance
    publish(1)
    ep.observe(engine, NS(viewport=viewport))

    clip, cues_at_seal, payload = saved[0]
    full = ep.clip()
    local_edges = [(e.ms, e.key, e.down) for e in clip.inputs]
    full_edges = [(e.ms, e.key, e.down) for e in full.inputs]
    assert (clip.samples[-1].frame, clip.samples[-1].ms) == (86, 5590)
    assert raw == full_edges
    assert local_edges == [x for x in raw if x[0] <= 5590]
    assert clip.cue_events == cues_at_seal
    assert _compact(payload.get('cue_events', [])) == _compact(cues_at_seal)
    # Direct bounded clip(through_frame=86) without explicit cue_events must also stay bounded.
    assert _compact(ep.clip(through_frame=86).cue_events) == _compact(cues_at_seal)

    local_keys = [e[1] for e in local_edges if e[2]]
    reported = [s['control'] for e in cues_at_seal for s in e.get('action_order', [])]
    assert reported == local_keys
    assert sum(sum(e.get('presses', {}).values()) for e in cues_at_seal) == len(local_keys)
    assert _compact(list(w.chunks.cue_events)) == _compact(full.cue_events)
    return clip, cues_at_seal, payload, full, w


@pytest.mark.parametrize('case', ['follow', 'unsampled', 'finish'])
def test_same_signal_late_dispatch_and_finish_are_order_invariant(case):
    _, a_cues, a_payload, a_full, _ = _run_same_signal(case, False)
    _, b_cues, b_payload, b_full, _ = _run_same_signal(case, True)
    assert _compact(a_cues) == _compact(b_cues)
    assert a_cues[0]['state'] == 'active'
    assert a_cues[0]['presses'] == {'s': 1}
    assert 'finished_at_ms' not in a_cues[0]
    assert 'missing_up' in a_payload['execution_audit']['incomplete_reasons']
    assert 'missing_up' in b_payload['execution_audit']['incomplete_reasons']
    assert _compact(a_full.cue_events) == _compact(b_full.cue_events)


@pytest.mark.parametrize('case', ['native_delay', 'new_delay', 'split_chord', 'exact', 'confirm'])
def test_same_signal_native_delay_split_chord_and_confirm_controls(case):
    clip, cues, payload, full, _ = _run_same_signal(case, True)
    if case == 'native_delay':
        assert clip.inputs == ()
        assert cues[0]['presses'] == {} and 'action_order' not in cues[0]
        assert full.cue_events[0]['presses'] == {'s': 1}
    elif case == 'new_delay':
        assert clip.inputs == () and cues == ()
        assert len(full.cue_events) == 1 and full.cue_events[0]['presses'] == {'s': 1}
    elif case == 'split_chord':
        assert [(e.ms, e.key, e.down) for e in clip.inputs] == [(5590, 'r', True)]
        assert cues[0]['presses'] == {'r': 1}
        assert 'missing_up' in payload['execution_audit']['incomplete_reasons']
        assert full.cue_events[0]['presses'] == {'r': 1, 's': 1}
    elif case == 'exact':
        assert [(e.ms, e.key, e.down) for e in clip.inputs] == [(5590, 's', True)]
        assert cues[0]['presses'] == {'s': 1}
    else:
        assert cues[0]['settled_bars'][1]['frame'] == 86


@pytest.mark.parametrize('case', ['tail_only', 'tail_cleanup', 'tail_feedback'])
def test_full_episode_captures_post_last_frame_tail_while_local_stays_frozen(case):
    clip, cues, _, full, _ = _run_same_signal(case, True)
    if case == 'tail_only':
        assert cues == () and clip.cue_events == ()
        assert len(full.cue_events) == 1 and full.cue_events[0]['frame'] == 87
        assert full.cue_events[0]['state'] == 'cancelled'
    elif case == 'tail_cleanup':
        assert cues[0]['state'] == 'active' and clip.cue_events[0]['state'] == 'active'
        assert full.cue_events[0]['state'] == 'cancelled'
    else:
        assert 1 not in cues[0]['settled_bars'] and 1 not in clip.cue_events[0]['settled_bars']
        assert full.cue_events[0]['settled_bars'][1]['frame'] == 87


@pytest.mark.parametrize('count', [31, 32, 33, 40])
def test_cue_diagnostics_keeps_64_event_counts_while_detail_stays_capped_at_32(count):
    ep = Episode(SIZE, BAR, (), frozenset(), ['s'])
    clk = [10.0]
    device = NS(verify_reflex=lambda *a: True, check=lambda: None, reflex_edge=lambda *a: None)
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=SIZE[0], height=SIZE[1]), controls=['s'])
    w = DriveScheduler(device, NS(dispatched=lambda *a: None), 10.0, scope, clock=lambda: clk[0], short=ep.short)
    engine = NS(condition=Condition(), cancel=Event(), scheduler=w, origin=10.0)
    cue = dict(region=dict(x=12, y=12, width=100, height=12), hue=0, pattern='area',
               rise=0.2, control='s', hold_ms=80, cooldown_ms=10000)
    drive = Drive(view='pan', keys=[], cues=[cue])
    w.pending = (1, drive)
    diag = CueDiagnostics(1)

    def publish(i: int):
        clk[0] = 10.0 + i * 0.065
        cross = i % 2 == 0 and i <= 2 * count
        diag.items[0].record_sample(fraction=0.5 if cross else 0.1, delta=0.4 if cross else 0.0,
                                    threshold=0.2, triggered=cross, is_below=False)
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1,
                           offset=None, status_revision=0, cue_edges=(CueEdge(0),) if cross else (),
                           cue_diagnostics=diag.snapshot(drive.cues))
        engine.latest_frame = NS(seq=i, captured=clk[0], pixels=scene(i))
        engine.signal = Signal(revision=1, seq=i, captured=clk[0], arrived=clk[0],
                               since=10.0, streak=2, match=match, controls=())
        with engine.condition:
            w.tick(engine.signal, 1, Tuning(), lambda: False)

    def advance(*args, **kwargs):
        if engine.signal.seq == 86:
            engine.cancel.set()
        else:
            publish(engine.signal.seq + 1)

    ep.trails.observe = advance
    publish(1)
    ep.observe(engine, NS(viewport=lambda p: p))

    clip = ep.incidents.ready[0]
    full = ep.clip()
    expected = dict(triggers=count, dispatched=1, blocked_cooldown=count - 1)
    brief = lambda d: {k: d[k] for k in ('triggers', 'dispatched', 'blocked_cooldown')}
    assert brief(w.state_snapshot()['cue_diagnostics'][0]) == expected
    assert brief(timeline(clip, max_frames=14)[1]['cue_diagnostics'][0]) == expected
    assert brief(timeline(full)[1]['cue_diagnostics'][0]) == expected
    assert len(clip.cue_events) <= 32 and len(full.cue_events) <= 32


@pytest.mark.parametrize('tail', [1545, 1600])
def test_confirmed_loss_trial_boundary_matches_local_inputs_under_overtake(tail):
    def run(early: bool):
        ep = Episode(SIZE, BAR, (), frozenset(), ['s', 'r'])
        clock = [10.0]
        device = NS(verify_reflex=lambda *a: True, check=lambda: None, reflex_edge=lambda *a: None)
        scope = NS(max_ms=None, area=Box(x=0, y=0, width=SIZE[0], height=SIZE[1]), controls=['s', 'r'])
        w = DriveScheduler(device, NS(dispatched=lambda *a: None), 10.0, scope, clock=lambda: clock[0], short=ep.short)
        engine = NS(condition=Condition(), cancel=Event(), scheduler=w, origin=10.0)
        ep.short.publish(1, None, on_loss=ActionChunk(steps=[
            dict(control='s', duration_ms=1580),
            dict(control='r', at_ms=tail, duration_ms=80),
        ]))
        w.pending = (1, Drive(view='pan', keys=[]))
        saved = []

        def publish(i: int):
            clock[0] = 10.0 + i * 0.065
            match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1,
                               offset=None, status_revision=0)
            engine.latest_frame = NS(seq=i, captured=clock[0], pixels=scene(i))
            engine.signal = Signal(revision=1, seq=i, captured=clock[0], arrived=clock[0],
                                   since=10.0, streak=2, match=match, controls=())
            with engine.condition:
                w.tick(engine.signal, 1, Tuning(), lambda: False)

        def viewport(pixels):
            if early and engine.signal.seq == 86:
                publish(87)
            return pixels

        def advance(*args, **kwargs):
            cur = ep.latest.sample.frame
            if cur == 86:
                clip = ep.incidents.ready[0]
                saved.append((clip, deepcopy(clip.trials), timeline(clip, max_frames=14)[1]))
            if cur >= 90:
                engine.cancel.set()
            elif engine.signal.seq <= cur:
                publish(cur + 1)

        ep.trails.observe = advance
        publish(1)
        ep.observe(engine, NS(viewport=viewport))
        clip, trials, payload = saved[0]
        assert clip.samples[-1].frame == 86 and clip.samples[-1].ms == 5590
        assert trials == clip.trials and tuple(payload['trials']) == trials
        return clip, trials, ep.clip()

    a_clip, a_trials, a_full = run(False)
    b_clip, b_trials, b_full = run(True)
    assert a_trials == b_trials
    assert a_full.trials == b_full.trials
    assert a_trials[0]['state'] == 'active'
    assert a_trials[0]['presses'] == ({'s': 1, 'r': 1} if tail == 1545 else {'s': 1})
    assert a_full.trials[0]['state'] == 'finished'
    assert a_full.trials[0]['presses'] == {'s': 1, 'r': 1}


def test_trial_journal_separates_bar_observations_and_bounded_through_frame_without_writer():
    with pytest.raises(ValueError):
        TrialEventJournal(max_snapshots=0)
    journal = TrialEventJournal(max_snapshots=2)
    t1 = dict(frame=10, reason='timed_guard', predicted_ms=1200, state='active', presses={'j': 1})
    assert journal.record_execution(1000, [t1]) is True
    assert journal.record_execution(1050, [t1]) is False  # unchanged -> O(1) no-op

    # Bar observation recorded at 1400ms does not leak into 1000ms snapshot.
    t1['bars_after'] = {0: 0.75}
    assert journal.record_bars(1400, [t1]) is True
    assert 'bars_after' not in journal.at(10, through_ms=1000)[0]
    assert journal.at(10, through_ms=1400)[0]['bars_after'] == {0: 0.75}

    # Bounded eviction never falls forward to future snapshots.
    t1['state'] = 'finished'
    assert journal.record_execution(1500, [t1]) is True
    t2 = dict(frame=12, reason='confirmed_loss', state='active', presses={'s': 1})
    assert journal.record_execution(1600, [t1, t2]) is True
    assert journal._evicted is True
    assert journal.at(10, through_ms=1000) == ()
    assert journal.at(10, through_ms=1500)[0]['state'] == 'finished'

    # Episode.clip(through_frame=...) without an attached writer or explicit cue_events never leaks latest_cue_events.
    ep = Episode(SIZE, None, (), frozenset(), ['s'])
    from src.computer_use.fast_actor.learning.recording_types import Sample
    from src.computer_use.realtime.trajectory import Motion
    ep.frames.append(Sample(1, 100, 1, b'', None, None, Motion(), 0))
    ep.latest_cue_events = (dict(frame=1, state='finished', presses={'s': 1}),)
    assert ep.clip(through_frame=1).cue_events == ()
    assert len(ep.clip().cue_events) == 1
