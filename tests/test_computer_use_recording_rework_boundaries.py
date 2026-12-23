"""Deterministic portable regressions for window cut, cue diagnostics, resumed terminals, and token identity."""
from __future__ import annotations

from collections import deque
from copy import deepcopy
import gc
from threading import Condition, Event
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.review import timeline
from src.computer_use.realtime.color_cues import CueEdge
from src.computer_use.realtime.cue_diagnostics import CueDiagnostics
from src.computer_use.realtime.cue_journal import CueEventJournal
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.key_prompt import KeyHit, Watch
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.trial_journal import TrialEventJournal
from src.computer_use.realtime.visual_pattern import Rectangle
from tests.test_computer_use_temporal_objects import BAR, SIZE, scene


def _run_window_case(order: str):
    ep = Episode(SIZE, BAR, (), frozenset(), ['f'])
    clock, raw = [10.0], []
    dev = NS(verify_reflex=lambda *a: True, check=lambda: None,
             reflex_edge=lambda k, d: raw.append((round((clock[0] - 10.0) * 1000), k, d)))
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=SIZE[0], height=SIZE[1]), controls=['f'])
    w = DriveScheduler(dev, NS(dispatched=lambda *a: None), 10.0, scope, clock=lambda: clock[0], short=ep.short)
    engine = NS(condition=Condition(), cancel=Event(), scheduler=w, origin=10.0)
    w.pending = (1, Drive(view='pan', keys=[]))
    ep.short.publish(1, None, allow_prompt=True)
    watch = Watch('f', Rectangle(left=100, top=100, right=180, bottom=180), 100, 80)
    captured = []

    def tick():
        with engine.condition:
            w.tick(engine.signal, 1, Tuning(), lambda: False)

    def publish(i: int):
        clock[0] = 10.0 + i * 0.065
        m = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1, offset=None, status_revision=0)
        engine.latest_frame = NS(seq=i, captured=clock[0], pixels=scene(i))
        engine.signal = Signal(revision=1, seq=i, captured=clock[0], arrived=clock[0],
                               since=10.0, streak=2, match=m, controls=())
        if i != 86 or order == 'exact':
            tick()

    def late():
        clock[0] += 0.010
        tick()

    def viewport(px):
        if engine.signal.seq == 86 and order == 'before':
            late()
        return px

    def advance(*args, **kwargs):
        s = ep.latest.sample
        if s.frame == (86 if order == 'tail' else 85):
            ep.short.offer_prompt(KeyHit(watch, (140, 140), 0.92, 0.25, s.ms), s, engine.signal.captured, w.control_epoch)
        if s.frame == 86:
            if order == 'after':
                late()
            captured.append(dict(
                at_86=[c.samples[-1].frame for c in ep.incidents.ready],
                through=ep.incidents.through, last_ms=ep.incidents.last_ms, response=ep.incidents.last_response,
            ))
            if order == 'tail':
                publish(87)
                live = ep.clip()
                assert live.trials[0]['state'] == 'active' and live.trials[0]['presses'] == {'f': 1}
                clock[0] += 0.030
                w.release()
                assert live.trials[0]['state'] == 'active'
                assert ep.clip().trials[0]['state'] == 'cancelled'
                assert list(ep.clip().trials) == ep.stats()['trials']
                assert not ep.clip(through_frame=86).trials
                engine.cancel.set()
                return
        if s.frame >= 116:
            engine.cancel.set()
        else:
            publish(s.frame + 1)

    ep.trails.observe = advance
    publish(1)
    ep.observe(engine, NS(viewport=viewport))
    full = ep.clip()
    assert raw == [(e.ms, e.key, e.down) for e in full.inputs]
    clips = [dict(end=c.samples[-1].frame, edges=[e.ms for e in c.inputs], trial_frames=[t['frame'] for t in c.trials])
             for c in ep.incidents.ready]
    return dict(raw=raw, full_trials=full.trials, window=captured[0], clips=clips,
                direct_86=[t['frame'] for t in ep.clip(through_frame=86).trials])


def test_late_key_prompt_never_delays_incident_cut_while_exact_and_tail_hold():
    after, before, exact, tail = (_run_window_case(k) for k in ('after', 'before', 'exact', 'tail'))
    assert after['raw'] == before['raw'] == [(5600, 'f', True), (5720, 'f', False)]
    assert after['full_trials'] == before['full_trials']
    assert after['window'] == before['window'] == {'at_86': [86], 'through': 86, 'last_ms': None, 'response': -1}
    assert after['clips'] == before['clips']
    assert after['clips'][0]['end'] == 86 and after['clips'][0]['edges'] == [] and after['direct_86'] == []
    assert exact['raw'][0][0] == 5590 and exact['window']['response'] == 85 and exact['window']['at_86'] == []
    assert exact['clips'][0]['end'] == 111 and exact['direct_86'] == [85]
    assert tail['raw'] == [(5655, 'f', True), (5685, 'f', False)] and tail['window']['at_86'] == [86]


@pytest.mark.parametrize('scenario', ['normal', 'dense', 'switch', 'new_tail', 'cooldown_tail', 'switch_tail'])
def test_cue_diagnostics_bounded_reread_tail_switch_and_caller_mutation_isolation(scenario):
    ep = Episode(SIZE, BAR, (), frozenset(), ['s', 'r'])
    clk, raw = [10.0], []
    dev = NS(verify_reflex=lambda *a: True, check=lambda: None,
             reflex_edge=lambda k, d: raw.append((round((clk[0] - 10.0) * 1000), k, d)))
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=SIZE[0], height=SIZE[1]), controls=['s', 'r'])
    w = DriveScheduler(dev, NS(dispatched=lambda *a: None), 10.0, scope, clock=lambda: clk[0], short=ep.short)
    engine = NS(condition=Condition(), cancel=Event(), scheduler=w, origin=10.0)

    def make_policy(key: str):
        cue = dict(region=dict(x=12, y=12, width=100, height=12), hue=0,
                   confirmations=2, control=key, hold_ms=80, cooldown_ms=10000)
        cue.update(pattern='left_bar', below=0.3) if scenario == 'normal' else cue.update(pattern='area', rise=0.2)
        return Drive(view='pan', keys=[], cues=[cue])

    drive, gen, counter = make_policy('s'), 1, CueDiagnostics(1)
    w.pending = (gen, drive)
    saved = []

    def brief(clip):
        rows = timeline(clip, max_frames=14)[1].get('cue_diagnostics', [])
        return [{k: r.get(k, 0) for k in ('frames', 'triggers', 'dispatched', 'blocked_cooldown', 'control')} for r in rows]

    def publish(i: int):
        nonlocal gen, drive, counter
        if i == 87 and scenario.startswith('switch'):
            gen, drive, counter = 2, make_policy('r'), CueDiagnostics(1)
            w.pending = (gen, drive)
        clk[0] = 10.0 + i * 0.065
        cross = (i == 87 or (scenario not in ('new_tail', 'dense') and i == 77)
                 or (scenario == 'dense' and i % 2 == 0 and i <= 80))
        if scenario == 'normal':
            frac = 0.1 if (76 <= i <= 81 or 86 <= i <= 87) else 0.55
            counter.items[0].record_sample(fraction=frac, delta=None, threshold=0.3, triggered=cross, is_below=True)
        else:
            frac = 0.5 if cross else 0.1
            counter.items[0].record_sample(fraction=frac, delta=0.4 if cross else 0.0, threshold=0.2, triggered=cross, is_below=False)
        lv = ((0, frac),)
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=gen, offset=None, status_revision=0,
                           cue_edges=(CueEdge(0),) if cross else (), cue_diagnostics=counter.snapshot(drive.cues),
                           cue_levels=lv, response_levels=lv)
        engine.latest_frame = NS(seq=i, captured=clk[0], pixels=scene(i))
        engine.signal = Signal(revision=1, seq=i, captured=clk[0], arrived=clk[0],
                               since=10.0, streak=2, match=match, controls=())
        with engine.condition:
            w.tick(engine.signal, 1, Tuning(), lambda: False)

    def advance(*args, **kwargs):
        i = ep.latest.sample.frame
        if i == 86:
            clip = ep.incidents.ready[0]
            saved.append((clip, brief(clip), deepcopy(clip.cue_events)))
            if scenario.endswith('tail'):
                publish(87)
                clk[0] += 0.030
                w.release()
                engine.cancel.set()
                return
        if i == 90:
            engine.cancel.set()
        else:
            publish(i + 1)

    ep.trails.observe = advance
    publish(1)
    ep.observe(engine, NS(viewport=lambda p: p))
    local, sealed_diag, sealed_cues = saved[0]
    reread = ep.clip(through_frame=86)
    full = ep.clip()
    writer_diag = [{k: r.get(k, 0) for k in ('frames', 'triggers', 'dispatched', 'blocked_cooldown', 'control')}
                   for r in w.state_snapshot()['cue_diagnostics']]
    assert brief(local) == brief(reread) == sealed_diag
    assert brief(full) == writer_diag
    assert local.cue_events == reread.cue_events == sealed_cues
    assert len(local.cue_events) <= 32 and len(full.cue_events) <= 32

    if scenario == 'normal':
        orig_writer = deepcopy(list(w.chunks.cue_events))
        orig_full = deepcopy(full.cue_events)
        item = local.cue_events[0]
        item['state'] = 'tainted'
        item['presses']['s'] = 777
        item['action_order'][0]['at_ms'] = -88
        item['observed_bars'][0]['after'] = -7
        item['settled_bars'][0]['source']['hue'] = -93
        local.cue_diagnostics[0]['region'][0] = -22

        assert list(w.chunks.cue_events) == orig_writer
        assert w.cue_events_latest()[0] == orig_full[0]
        assert w.cue_events_at(86, through_ms=5590)[0] == orig_full[0]
        assert ep.clip().cue_events[0] == orig_full[0]
        assert full.cue_events[0] == orig_full[0]
        assert ep.clip(through_frame=86).cue_events[0] == orig_full[0]
        assert reread.cue_events[0] == orig_full[0]
        assert [c.cue_diagnostics[0]['region'][0] for c in (reread, full, ep.clip(through_frame=86), ep.clip())] == [12] * 4


@pytest.mark.parametrize('variant', ['plain', 'recovery', 'cancel', 'expire'])
def test_resumed_reaction_publishes_terminal_state_without_new_edges(variant):
    ep = Episode(SIZE, BAR, (), frozenset(), ['s', 'j', 'r'])
    clock, raw = [10.0], []
    dev = NS(verify_reflex=lambda *a: True, check=lambda: None,
             reflex_edge=lambda k, d: raw.append((round((clock[0] - 10.0) * 1000), k, d)))
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=SIZE[0], height=SIZE[1]), controls=['s', 'j', 'r'])
    w = DriveScheduler(dev, NS(dispatched=lambda *a: None), 10.0, scope, clock=lambda: clock[0], short=ep.short)
    engine = NS(condition=Condition(), cancel=Event(), scheduler=w, origin=10.0)
    cues = [dict(region=dict(x=12, y=12 + i * 24, width=100, height=12), hue=0, pattern='area', rise=0.25,
                 control=k, hold_ms=80, cooldown_ms=800) for i, k in enumerate(('s', 'j'))]
    cues[0].update(hold_ms=130, resume_within_ms=80 if variant == 'expire' else 450,
                   recovery_ms=100 if variant == 'recovery' else 0,
                   follow_up=[dict(control='r', at_ms=350, duration_ms=80)])
    w.pending = (1, Drive(view='pan', keys=[], cues=cues))
    at_80_writer = []

    def states(evs):
        return [(r['frame'], r['state'], r.get('resumes', 0), dict(r['presses'])) for r in evs]

    def publish(i: int):
        clock[0] = 10.0 + i * 0.065
        m = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1, offset=None, status_revision=0,
                       cue_edges=(CueEdge(i - 75),) if 75 <= i <= 76 else ())
        engine.latest_frame = NS(seq=i, captured=clock[0], pixels=scene(i))
        engine.signal = Signal(revision=1, seq=i, captured=clock[0], arrived=clock[0],
                               since=10.0, streak=2, match=m, controls=())
        with engine.condition:
            w.tick(engine.signal, 1, Tuning(), lambda: False)

    def advance(*args, **kwargs):
        s = ep.latest.sample
        if s.frame == 80:
            at_80_writer.append(states(w.chunks.cue_events))
        if s.frame == 80 and variant == 'cancel':
            assert not w.down
            clock[0] += 0.020
            w.release()
            engine.cancel.set()
        elif s.frame == 86:
            engine.cancel.set()
        else:
            publish(s.frame + 1)

    ep.trails.observe = advance
    publish(1)
    ep.observe(engine, NS(viewport=lambda p: p))
    full = ep.clip()
    expected = {'expire': 'expired', 'cancel': 'cancelled'}.get(variant, 'finished')
    current = states(w.chunks.cue_events)
    assert current[0][1] == expected
    assert current == states(w.cue_events_latest()) == states(full.cue_events)
    assert states(ep.clip(through_frame=80).cue_events) == at_80_writer[0]
    if variant != 'cancel':
        local = ep.incidents.ready[0]
        assert states(local.cue_events) == current
        assert timeline(local, max_frames=14)[1]['cue_events'][0]['state'] == expected


@pytest.mark.parametrize('kind', ['cue', 'trial'])
def test_deterministic_id_collision_never_inherits_old_observations_and_reclaims_incrementally(kind):
    is_cue = kind == 'cue'
    journal = CueEventJournal(max_snapshots=4, max_events=4) if is_cue else TrialEventJournal(max_snapshots=4)
    q: deque[dict] = deque(maxlen=2)

    # 1) Evicted event dicts are NOT retained by journal; forced id() collision never leaks old bars.
    e1 = dict(frame=10, state='finished', presses={'s': 1}) if is_cue else dict(
        frame=10, state='finished', reason='timed_guard', presses={'j': 1}, predicted_ms=1050,
    )
    q.append(e1)
    journal.record_execution(1000, q)
    if is_cue:
        e1['observed_bars'] = {0: {'after': 0.25, 'at_ms': 150}}
        journal.record_observation(12, e1)
    else:
        e1['bars_before'] = {0: 0.25}
        journal.record_bars(1050, q)
    old_addr = id(e1)

    # Push 2 new events so e1 leaves q (maxlen=2) and live_tokens drops e1.
    for n, (fr, ms) in enumerate(((20, 2000), (30, 3000)), start=2):
        ev = dict(frame=fr, state='finished', presses={'s': 1}) if is_cue else dict(
            frame=fr, state='finished', reason='timed_guard', presses={'j': 1}, predicted_ms=ms + 50,
        )
        q.append(ev)
        journal.record_execution(ms, q)
    del e1
    gc.collect()
    assert len(journal._live_tokens) == 2

    # Force a brand-new event e4 to report the EXACT SAME id() as old e1 while e1's obs is still in _obs_history!
    e4 = dict(frame=40, state='finished', presses={'s': 1}) if is_cue else dict(
        frame=40, state='finished', reason='timed_guard', presses={'j': 1}, predicted_ms=4050,
    )
    q.append(e4)
    real_id = id
    with patch('builtins.id', side_effect=lambda obj: old_addr if obj is e4 else real_id(obj)):
        journal.record_execution(4000, q)
    out = journal.latest(limit=1)[0] if is_cue else journal.at(40, through_ms=4000, first_frame=40)[0]
    assert out == e4
    assert 'observed_bars' not in out and 'bars_before' not in out

    # 2) Same-ms overwrite & rolling eviction reclaim refcounts and _obs_history incrementally, plus clear().
    e4['presses']['s' if is_cue else 'j'] = 2
    journal.record_execution(4000, q)
    for fr, ms in ((50, 5000), (60, 6000), (70, 7000)):
        ev = dict(frame=fr, state='finished', presses={'s': 1}) if is_cue else dict(
            frame=fr, state='finished', reason='timed_guard', presses={'j': 1}, predicted_ms=ms + 50,
        )
        q.append(ev)
        journal.record_execution(ms, q)
    assert journal._evicted is True
    if is_cue:
        assert journal._obs_history == {}  # e1's token refcount hit 0 on eviction and was reclaimed!
        assert sum(journal._token_refcount.values()) == sum(len(snap) for _, snap in journal._exec_history)
    else:
        # e1 was evicted before the oldest retained snapshot -> no retained bar history and no forward borrow.
        assert journal.at(10, through_ms=1000) == ()
        assert all(not rec.bars for rec in journal._records)

    journal.clear()
    assert journal._live_tokens == {}
    if is_cue:
        assert journal._token_refcount == {} and journal._obs_history == {}
    else:
        assert len(journal) == 0 and len(journal._pressed) == 0 and journal._by_token == {}
