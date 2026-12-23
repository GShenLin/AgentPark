"""Deterministic regressions for TrialEventJournal multi-beat COW, boundary freezing, and caller isolation."""
from __future__ import annotations

from copy import deepcopy
from threading import Condition, Event
from types import SimpleNamespace as NS

import numpy as np
import pytest

from src.computer_use.fast_actor.learning import recording
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.recording_types import Sample
from src.computer_use.fast_actor.learning.review import timeline
from src.computer_use.realtime.cooperation import CooperativePlay
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.horizon_contracts import trial_primary_press_count
from src.computer_use.realtime.move_clock import Forecast, GuardPlan
from src.computer_use.realtime.move_playbook import CounterBeat, CounterFallback, MoveCounter
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.trajectory import Motion
from src.computer_use.realtime.trial_journal import TrialEventJournal
from tests.test_computer_use_temporal_objects import BAR as _BAR, SIZE as _SCENE_SIZE, scene as _scene

_SIZE = (112, 64)


def _run_multi_beat_observe(monkeypatch, *, beats: list[CounterBeat], ahead: bool):
    ep = Episode(_SIZE, None, (), frozenset(), ['j', 'e'])
    clock = [0.0]
    raw: list[tuple[int, str, bool]] = []

    def device_edge(key: str, down: bool):
        raw.append((round(clock[0] * 1000), key, down))

    device = NS(verify_reflex=lambda *a: True, check=lambda: None, reflex_edge=device_edge)
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=_SIZE[0], height=_SIZE[1]), controls=['j', 'e'])
    writer = DriveScheduler(
        device, NS(dispatched=lambda *a: None), 0.0, scope,
        clock=lambda: clock[0], short=ep.short,
    )
    engine = NS(condition=Condition(), cancel=Event(), scheduler=writer, origin=0.0)
    pixels = np.zeros((_SIZE[1], _SIZE[0], 3), dtype=np.uint8)
    ep.short.publish(1, None, guard=GuardPlan(control='j', hold_ms=90, earliest_ms=250, latest_ms=60), captured_ms=960)
    writer.pending = (1, Drive(view='pan', keys=[]))
    counter = MoveCounter(beats=beats, earliest_ms=250, latest_ms=40, authorized=True)
    ep.clock.moves[7] = NS(number=7, experiment=lambda *a, **kw: 120, counter=counter)

    def detect(seq, ms, *args, **kwargs):
        if seq in (1000, 4000, 7000, 10000):
            return Forecast(6, seq, ms, ms + 210, 0.9, 1.0, True)
        if seq == 12850:
            return Forecast(7, seq, ms, 13060, 0.9, 1.0, True)
        return None

    ep.clock.observe = detect
    monkeypatch.setattr(recording, 'perf_counter', lambda: clock[0])

    def publish(t_ms: int) -> None:
        clock[0] = t_ms / 1000.0
        match = DriveMatch(
            score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1, offset=None,
        )
        sig = Signal(
            revision=1, seq=t_ms, captured=clock[0], arrived=clock[0],
            since=1.0, streak=2, match=match, controls=(),
        )
        with engine.condition:
            engine.latest_frame = NS(seq=t_ms, captured=clock[0], pixels=pixels)
            engine.signal = sig
            writer.tick(sig, 1, Tuning(), lambda: False)

    schedule = [1000, 4000, 7000, 10000, 12850, 12950, 13000, 13050, 13100, 13150]
    idx = [0]
    sealed: list[dict] = []

    def viewport(p):
        if ahead and engine.signal.seq == 13000:
            publish(13050)
        return p

    def after_observe(*args, **kwargs):
        cur = ep.latest.sample.frame
        if cur == 13000 and ep.incidents.ready and not sealed:
            clip = ep.incidents.ready[-1]
            sealed.append(dict(
                clip=clip,
                trials_at_seal=deepcopy(clip.trials),
                cov_at_seal=deepcopy(timeline(clip, max_frames=18)[1]['guard_coverage']),
            ))
        idx[0] += 1
        if ahead and idx[0] < len(schedule) and schedule[idx[0]] == 13050:
            # 13050 was already published inside viewport(); still let Episode observe 13050 next.
            with engine.condition:
                engine.latest_frame = NS(seq=13050, captured=13.05, pixels=pixels)
            return
        if idx[0] >= len(schedule):
            engine.cancel.set()
        else:
            publish(schedule[idx[0]])

    ep.trails.observe = after_observe
    publish(schedule[0])
    ep.observe(engine, NS(viewport=viewport))
    return ep, sealed[0], raw


@pytest.mark.parametrize('ahead', [False, True])
def test_two_beats_local_clip_freezes_beat_one_and_isolates_caller_mutation(monkeypatch, ahead):
    beats = [
        CounterBeat(control='j', hold_ms=45),
        CounterBeat(control='e', hold_ms=45, at_ms=95),
    ]
    ep, cap, raw = _run_multi_beat_observe(monkeypatch, beats=beats, ahead=ahead)
    assert raw == [(12950, 'j', True), (13000, 'j', False), (13050, 'e', True), (13100, 'e', False)]

    clip = cap['clip']
    assert clip.samples[-1].frame == 13000 and clip.samples[-1].ms == 13000
    assert cap['trials_at_seal'] == clip.trials
    assert len(clip.trials) == 1
    t_local = clip.trials[0]
    assert t_local['state'] == 'active'
    assert t_local['presses'] == {'j': 1}
    assert t_local['primary_presses'] == {'j': 1}
    assert t_local['primary_beats'] == [0]
    assert cap['cov_at_seal']['timed_guard_presses'] == 1
    assert cap['cov_at_seal']['trials_with_press'] == 1
    assert timeline(clip, max_frames=18)[1]['guard_coverage']['timed_guard_presses'] == 1

    # Re-reading through_frame=13000 returns the exact same beat-1-only trial snapshot.
    assert ep.clip(through_frame=13000).trials == cap['trials_at_seal']

    # Full episode retains both beats and finished state.
    full_before = deepcopy(ep.clip().trials)
    assert len(full_before) == 1
    assert full_before[0]['state'] == 'finished'
    assert full_before[0]['presses'] == {'j': 1, 'e': 1}
    assert full_before[0]['primary_presses'] == {'j': 1, 'e': 1}
    assert full_before[0]['primary_beats'] == [0, 1]
    assert timeline(ep.clip())[1]['guard_coverage']['timed_guard_presses'] == 2

    # Caller mutating sealed clip's nested containers must NOT corrupt journal re-reads or full episode.
    clip.trials[0]['presses']['corrupt'] = 2
    clip.trials[0]['primary_presses']['corrupt'] = 2
    clip.trials[0]['primary_beats'].append(88)
    clip.trials[0]['primary_yielded'].append({'beat': 9, 'control': 'x', 'reason': 'tamper'})
    clip.trials[0]['guard_controls'].append('z')

    assert ep.clip(through_frame=13000).trials == cap['trials_at_seal']
    assert ep.clip().trials == full_before


def test_single_beat_caller_mutation_cannot_corrupt_full_episode_or_journal(monkeypatch):
    # Single-beat trial never replaces primary_presses/primary_beats after sealing,
    # catching any latent aliasing between TrialEventJournal and live ep.short.history.
    beats = [CounterBeat(control='j', hold_ms=45)]
    ep, cap, raw = _run_multi_beat_observe(monkeypatch, beats=beats, ahead=False)
    assert raw == [(12950, 'j', True), (13000, 'j', False)]

    clip = cap['clip']
    full_before = deepcopy(ep.clip().trials)
    assert clip.trials[0]['primary_presses'] == {'j': 1}
    assert clip.trials[0]['primary_beats'] == [0]

    clip.trials[0]['presses']['corrupt'] = 9
    clip.trials[0]['primary_presses']['corrupt'] = 9
    clip.trials[0]['primary_beats'].append(77)
    clip.trials[0]['primary_yielded'].append({'beat': 0, 'control': 'j', 'reason': 'tamper'})
    clip.trials[0]['state'] = 'corrupted'

    assert ep.clip(through_frame=13000).trials == cap['trials_at_seal']
    assert ep.clip().trials == full_before


def test_trial_journal_cow_inplace_mutation_bars_and_no_writer_contract():
    journal = TrialEventJournal(max_snapshots=8)
    t0 = dict(
        frame=10, reason='timed_guard', predicted_ms=1100, state='finished',
        presses={'k': 1}, primary_presses={'k': 1}, primary_beats=[0],
        primary_yielded=[], guard_controls=['k'],
    )
    t1 = dict(
        frame=20, reason='timed_guard', predicted_ms=13060, state='active',
        presses={'j': 1}, primary_presses={'j': 1}, primary_beats=[0],
        primary_yielded=[], yielded={}, shared_presses={}, guard_controls=['e', 'j'],
        bars_before={0: 0.9},
    )
    assert journal.record_execution(12950, [t0, t1]) is True
    frozen_t0 = journal._records[0].version_at(12950)
    assert frozen_t0 is not None
    # Unchanged tick is an O(1) no-op even with nested dicts/lists populated.
    assert journal.record_execution(13000, [t0, t1]) is False

    snap_13000 = journal.at(20, through_ms=13000)
    assert snap_13000[1]['primary_presses'] == {'j': 1}
    assert snap_13000[1]['primary_beats'] == [0]
    assert snap_13000[1]['bars_before'] == {0: 0.9}

    # In-place mutation of nested containers on live t1 must NOT alter historical snapshot
    # and MUST be detected on next record_execution while COW-reusing unchanged t0.
    t1['presses']['e'] = 1
    t1['primary_presses']['e'] = 1
    t1['primary_beats'].append(1)
    t1['primary_yielded'].append({'beat': 1, 'control': 'e', 'reason': 'occupied'})
    t1['yielded']['q'] = 'player_overlap'
    t1['shared_presses']['e'] = 1
    assert journal.record_execution(13050, [t0, t1]) is True

    # Updating t1 must reuse t0's frozen data without adding a redundant version.
    assert len(journal._records[0].versions) == 1
    assert journal._records[0].version_at(13050) is frozen_t0

    # Historical 13000ms snapshot remains completely frozen at beat 0.
    hist_13000 = journal.at(20, through_ms=13000)
    assert hist_13000[1]['presses'] == {'j': 1}
    assert hist_13000[1]['primary_presses'] == {'j': 1}
    assert hist_13000[1]['primary_beats'] == [0]
    assert hist_13000[1]['primary_yielded'] == []
    assert hist_13000[1]['yielded'] == {}
    assert hist_13000[1]['shared_presses'] == {}

    # 13050ms snapshot captures every updated nested field.
    hist_13050 = journal.at(20, through_ms=13050)
    assert hist_13050[1]['primary_presses'] == {'j': 1, 'e': 1}
    assert hist_13050[1]['primary_beats'] == [0, 1]
    assert hist_13050[1]['primary_yielded'] == [{'beat': 1, 'control': 'e', 'reason': 'occupied'}]
    assert hist_13050[1]['yielded'] == {'q': 'player_overlap'}
    assert hist_13050[1]['shared_presses'] == {'e': 1}

    # Bar observation isolation + bidirectional caller mutation isolation (neither live t1 nor re-read mutates).
    t1['bars_after'] = {0: 0.6}
    t1['bar_deltas'] = {0: -0.3}
    assert journal.record_bars(13250, [t0, t1]) is True
    live_before = deepcopy(t1)
    snap_with_bars = journal.at(20, through_ms=13250)
    snap_with_bars[1]['state'] = 'cancelled'
    snap_with_bars[1]['presses']['e'] = 8
    snap_with_bars[1]['bars_after'][0] = 0.0
    snap_with_bars[1]['primary_presses']['corrupt'] = 5
    snap_with_bars[1]['primary_beats'].append(5)
    snap_with_bars[1]['guard_controls'].append('z')
    snap_with_bars[1]['primary_yielded'][0]['reason'] = 'tampered'

    assert t1 == live_before
    clean = journal.at(20, through_ms=13250)
    assert clean[1]['state'] == 'active'
    assert clean[1]['presses'] == {'j': 1, 'e': 1}
    assert clean[1]['bars_after'] == {0: 0.6}
    assert clean[1]['primary_presses'] == {'j': 1, 'e': 1}
    assert clean[1]['primary_beats'] == [0, 1]
    assert clean[1]['guard_controls'] == ['e', 'j']
    assert clean[1]['primary_yielded'] == [{'beat': 1, 'control': 'e', 'reason': 'occupied'}]

    # No-writer Episode.clip() contract remains intact and isolated.
    ep = Episode(_SIZE, None, (), frozenset(), ['j'])
    ep.frames.append(Sample(10, 1000, 1, b'', None, None, Motion(), 0))
    live_trial = dict(
        frame=10, reason='timed_guard', state='active',
        presses={'j': 1}, primary_presses={'j': 1}, primary_beats=[0],
    )
    ep.short.history.append(live_trial)
    c_no_writer = ep.clip(through_frame=10)
    assert len(c_no_writer.trials) == 1 and c_no_writer.trials[0]['primary_presses'] == {'j': 1}
    c_no_writer.trials[0]['primary_presses']['corrupt'] = 9
    c_no_writer.trials[0]['primary_beats'].append(99)
    assert ep.clip().trials[0]['primary_presses'] == {'j': 1}
    assert ep.clip().trials[0]['primary_beats'] == [0]


def _run_cooperative_observe(*, counter: MoveCounter | None, guard: GuardPlan,
                             held: frozenset[str], overtake: bool,
                             resource_blocks: frozenset[str] = frozenset()):
    controls = ['j', 'e', 'k']
    ep = Episode(_SCENE_SIZE, _BAR, (), frozenset(), controls)
    clock = [10.0]
    raw: list[tuple[int, str, bool]] = []
    device = NS(
        verify_reflex=lambda *a: True, check=lambda: None,
        reflex_edge=lambda key, down: raw.append((round((clock[0] - 10.0) * 1000), key, down)),
        relinquish_reflex=lambda *a: None,
    )
    inputs = NS(
        dispatched=lambda *a: None, relinquish=lambda keys: None,
        player=NS(shared_state=lambda: (0, held)),
    )
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=_SCENE_SIZE[0], height=_SCENE_SIZE[1]), controls=controls)
    writer = DriveScheduler(device, inputs, 10.0, scope, clock=lambda: clock[0], short=ep.short)
    if writer.partner is None:
        writer.partner = CooperativePlay(inputs, controls)
    engine = NS(condition=Condition(), cancel=Event(), scheduler=writer, origin=10.0)
    ep.short.publish(1, None, guard=guard)
    if resource_blocks:
        ep.monitor.observe = lambda frame, seq, seg: resource_blocks
    writer.pending = (1, Drive(view='pan', keys=[]))
    saved: list[tuple] = []

    def publish(i: int) -> None:
        clock[0] = 10.0 + i * 0.065
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1, offset=None, status_revision=0)
        sig = Signal(revision=1, seq=i, captured=clock[0], arrived=clock[0], since=10.0, streak=2, match=match, controls=())
        with engine.condition:
            engine.latest_frame = NS(seq=i, captured=clock[0], pixels=_scene(i))
            engine.signal = sig
            writer.tick(sig, 1, Tuning(), lambda: False)

    def viewport(pixels):
        if overtake and engine.signal.seq == 86:
            publish(87)
        return pixels

    def advance(*args, **kwargs):
        i = ep.latest.sample.frame
        if i == 58:
            fc = Forecast(7, i, i * 65, 4000, 0.9, 1.0, True)
            ep.forecasts.append(fc)
            ep.short.offer_contact(fc, NS(number=7, experiment=lambda *a, **kw: 120, counter=counter), 1, clock[0], writer.control_epoch)
        if i == 86:
            local = ep.incidents.ready[0]
            saved.append((local, deepcopy(local.trials), deepcopy(timeline(local, max_frames=18)[1])))
        if i >= 90:
            engine.cancel.set()
        elif engine.signal.seq <= i:
            publish(i + 1)

    ep.trails.observe = advance
    publish(1)
    ep.observe(engine, NS(viewport=viewport))
    return ep, saved[0], raw


@pytest.mark.parametrize('case,pair,expected', [
    ('companion_then_primary', (('j', 'e'), ('e', None)), (0, 1)),
    ('same_primary_twice', (('e', None), ('e', None)), (1, 2)),
    ('primary_then_companion', (('e', None), ('j', 'e')), (1, 1)),
])
@pytest.mark.parametrize('overtake', [False, True])
def test_companion_and_same_key_roles_stay_frozen_across_cut_and_overtake(case, pair, expected, overtake):
    beats = [CounterBeat(control=a, companion=b, at_ms=idx * 1750, hold_ms=60) for idx, (a, b) in enumerate(pair)]
    counter = MoveCounter(beats=beats, earliest_ms=240, latest_ms=40, authorized=True)
    guard = GuardPlan(control='j', hold_ms=120, earliest_ms=240, latest_ms=60)
    ep, (local, trials_at_seal, rep_at_seal), raw = _run_cooperative_observe(
        counter=counter, guard=guard, held=frozenset({'j'}), overtake=overtake,
    )
    assert local.samples[-1].ms == 5590
    assert local.trials == trials_at_seal
    assert ep.clip(through_frame=86).trials == trials_at_seal
    t_local = local.trials[0]
    assert trial_primary_press_count(t_local) == expected[0]
    assert rep_at_seal['guard_coverage']['timed_guard_presses'] == expected[0]
    assert rep_at_seal['candidate_phases'][0]['guard_pressed'] is bool(expected[0])
    if case == 'companion_then_primary':
        assert t_local['presses'] == {'e': 1} and t_local['primary_presses'] == {}
        assert t_local['primary_yielded'] == [{'beat': 0, 'control': 'j', 'reason': 'player_overlap'}]
    elif case == 'primary_then_companion':
        assert t_local['primary_yielded'] == []

    full = ep.clip()
    assert [(e.ms, e.key, e.down) for e in full.inputs] == raw
    t_full = full.trials[0]
    assert trial_primary_press_count(t_full) == expected[1]
    assert timeline(full, max_frames=18)[1]['guard_coverage']['timed_guard_presses'] == expected[1]
    if case == 'primary_then_companion':
        assert t_full['primary_yielded'] == [{'beat': 1, 'control': 'j', 'reason': 'player_overlap'}]


@pytest.mark.parametrize('mode', ['ordinary_guard', 'fallback_counter'])
def test_ordinary_guard_and_fallback_isolate_caller_mutations_from_journal_and_full(mode):
    if mode == 'ordinary_guard':
        counter = None
        guard = GuardPlan(control='e', hold_ms=120, earliest_ms=240, latest_ms=60)
        blocks = frozenset()
    else:
        counter = MoveCounter(
            beats=[CounterBeat(control='j', companion='e', at_ms=0, hold_ms=60), CounterBeat(control='e', at_ms=1750, hold_ms=60)],
            earliest_ms=240, latest_ms=40, authorized=True,
            fallback=CounterFallback(control='k', companion='e', hold_ms=60),
        )
        guard = GuardPlan(control='j', hold_ms=120, earliest_ms=240, latest_ms=60)
        blocks = frozenset({'j'})
    ep, (local, trials_at_seal, _), _ = _run_cooperative_observe(
        counter=counter, guard=guard, held=frozenset(), overtake=False, resource_blocks=blocks,
    )
    full_before = deepcopy(ep.clip().trials)
    t_local = local.trials[0]
    if mode == 'fallback_counter':
        assert t_local.get('used_fallback') is True and t_local['primary_presses'] == {'k': 1}
    else:
        assert not t_local.get('used_fallback') and t_local['primary_presses'] == {'e': 1}

    t_local['state'] = 'cancelled'
    t_local['presses']['corrupt'] = 7
    t_local['primary_presses']['corrupt'] = 7
    t_local['primary_beats'].append(9)
    t_local['primary_yielded'].append({'beat': 0, 'control': 'x', 'reason': 'tamper'})

    assert ep.clip(through_frame=86).trials == trials_at_seal
    assert ep.clip().trials == full_before
