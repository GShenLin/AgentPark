"""Offline regressions for per-beat primary_yielded, 6-beat yield omission, and strict type filtering in frame traces."""
from __future__ import annotations

import json
import threading
from types import MappingProxyType, SimpleNamespace as NS

import numpy as np
import pytest

from src.computer_use.fast_actor.learning.frame_trace import EpisodeFrameTraceRecorder
from src.computer_use.fast_actor.learning.frame_trace_format import (
    SampleTraceItem,
    format_frame_row,
    is_combat_priority,
    sample_item_fields,
    snapshot_trial_pointers,
)
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.recording_types import Sample, SceneState
from src.computer_use.contracts import ControlBusy
from src.computer_use.realtime.cooperation import CooperativePlay
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.horizon_contracts import trial_primary_press_count, trial_primary_yield_counts
from src.computer_use.realtime.move_clock import Forecast, GuardPlan
from src.computer_use.realtime.move_playbook import CounterBeat, CounterFallback, MoveCounter
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.trajectory import Motion


def _bounded_close(target, *, reason: str = 'test', limit_sec: float = 2.0):
    box: dict[str, object] = {}

    def run():
        try:
            box['value'] = target.close_trace(reason=reason) if hasattr(target, 'close_trace') else target.close(reason=reason)
        except BaseException as exc:  # pragma: no cover - surfaced below
            box['error'] = exc

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout=limit_sec)
    assert not t.is_alive(), f'close exceeded {limit_sec}s'
    if 'error' in box:
        raise box['error']  # type: ignore[misc]
    return box['value']


def _make_harness(trace_dir, *, controls=('q', 'e', 'f', 'j', 'k', 'mouse_left', 'move_relative')):
    physical: list[tuple[int, str, bool]] = []
    clock = [1.0]
    player_held: set[str] = set()
    busy_keys: set[str] = set()

    def send_edge(key: str, down: bool) -> None:
        if down and key in busy_keys:
            raise ControlBusy(f'{key} busy')
        physical.append((round(clock[0] * 1000), key, down))

    device = NS(
        verify_reflex=lambda key, *args: True,
        check=lambda: None,
        reflex_edge=send_edge,
        relinquish_reflex=lambda key: None,
        relative=lambda dx, dy: None,
    )
    inputs = NS(
        dispatched=lambda *args: None,
        relinquish=lambda held: None,
        player=NS(shared_state=lambda: (0, frozenset(player_held))),
    )
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=1280, height=720), controls=list(controls))
    episode = Episode((1280, 720), None, (), frozenset(), set(controls))
    recorder = None
    if trace_dir is not None:
        recorder = EpisodeFrameTraceRecorder(trace_dir, label='yields', viewport=(1280, 720))
        episode.attach_trace(recorder)
    writer = DriveScheduler(device, inputs, 0.0, scope, clock=lambda: clock[0], short=episode.short)
    if writer.partner is None:
        writer.partner = CooperativePlay(inputs, controls)

    def tick(ms: float, generation: int = 1) -> None:
        clock[0] = ms / 1000.0
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=generation, offset=None)
        signal = Signal(
            revision=1, seq=round(ms), captured=clock[0], arrived=clock[0],
            since=1.0, streak=2, match=match, controls=(),
        )
        writer.tick(signal, 1, Tuning(), lambda: False)

    def sample(frame: int, *, fc: Forecast | None = None) -> None:
        s = Sample(frame, frame, episode.short.generation, b'', None, None, Motion(), 0)
        episode.frames.append(s)
        if recorder is not None:
            episode._trace_sample(SceneState(s, {}, (), fc), trials=snapshot_trial_pointers(episode.short, frame))

    return NS(
        episode=episode, short=episode.short, recorder=recorder, writer=writer,
        physical=physical, player=player_held, busy_keys=busy_keys, tick=tick, sample=sample,
    )


def _load_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]


def test_same_inputs_distinguish_cross_beat_primary_yield_reasons_empty_and_transfer(tmp_path):
    def run_case(name, *, first, second, repeated=False, transfer=False, trace=True):
        h = _make_harness(tmp_path / name if trace else None)
        sh = h.short
        sh.publish(1, None, guard=GuardPlan(control='j', hold_ms=120, earliest_ms=240, latest_ms=60))
        h.writer.pending = 1, Drive(view='pan', keys=[])
        h.tick(1000)
        plan = [('e', None), ('e', None)] if repeated else [('j', 'e'), ('e', None)]
        counter = MoveCounter(
            beats=[CounterBeat(control=k, companion=c, at_ms=100 * i, hold_ms=60) for i, (k, c) in enumerate(plan)],
            earliest_ms=240, latest_ms=40, authorized=True,
        )
        fc = Forecast(7, 1010, 1010, 1260, 0.9, 1.0, True)
        sh.offer_contact(fc, NS(number=7, experiment=lambda *a, **kw: 120, counter=counter), 1, 1.01, h.writer.control_epoch)

        def apply_block(why):
            h.busy_keys.clear()
            h.player.clear()
            if why == 'occupied':
                h.busy_keys.add('e')
            elif why == 'player_overlap':
                h.player.add('e')

        try:
            h.sample(1010, fc=fc)
            apply_block(first)
            for t in (1150, 1170, 1190, 1230):
                if transfer and t == 1170:
                    h.player.add('e')
                h.tick(t)
                h.sample(t)
            apply_block(second)
            for t in (1260, 1280, 1330, 1410):
                h.tick(t)
                h.sample(t)
        finally:
            if trace:
                st = _bounded_close(h.episode)
                assert st['status'] == 'closed' and st['counts']['write_errors'] == 0
        out = {'physical': h.physical, 'event': sh.history[-1]}
        if trace:
            assert h.recorder is not None and h.recorder.dir is not None
            out['frames'] = _load_jsonl(h.recorder.dir / 'frames.jsonl')
            out['inputs'] = _load_jsonl(h.recorder.dir / 'inputs.jsonl')
        return out

    occ_both = run_case('occ_both', first='occupied', second='occupied')
    occ_player = run_case('occ_player', first='occupied', second='player_overlap')
    pl_both = run_case('pl_both', first='player_overlap', second='player_overlap')
    pl_occ = run_case('pl_occ', first='player_overlap', second='occupied')
    comp_only = run_case('comp_only', first='occupied', second=None)
    transferred = run_case('transferred', first=None, second='player_overlap', repeated=True, transfer=True)

    # Trace ON vs OFF yields identical physical edges and memory receipts.
    off = run_case('off', first='occupied', second='player_overlap', trace=False)
    assert off['physical'] == occ_player['physical'] and off['event'] == occ_player['event']

    # Same physical edges & inputs.jsonl, but frames.jsonl distinguishes beat-1 primary yield reasons!
    for a, b, want_a, want_b, raw_reason in (
        (occ_both, occ_player, 'occupied', 'player_overlap', 'occupied'),
        (pl_both, pl_occ, 'player_overlap', 'occupied', 'player_overlap'),
    ):
        assert a['physical'] == b['physical'] and a['inputs'] == b['inputs']
        assert a['frames'] != b['frames']
        lt_a = a['frames'][-1]['trials']['latest_trial']
        lt_b = b['frames'][-1]['trials']['latest_trial']
        assert lt_a['yielded'] == {'e': raw_reason} and lt_b['yielded'] == {'e': raw_reason}
        assert lt_a['primary_yielded'] == [{'beat': 1, 'control': 'e', 'reason': want_a}]
        assert lt_b['primary_yielded'] == [{'beat': 1, 'control': 'e', 'reason': want_b}]
        assert 'yielded_omitted' not in lt_a and 'yielded_omitted' not in lt_b

    # Companion-only yield explicitly records primary_yielded=[] (distinguished from legacy logs missing the key).
    lt_comp = comp_only['frames'][-1]['trials']['latest_trial']
    assert lt_comp['yielded'] == {'e': 'occupied'} and lt_comp['primary_yielded'] == []

    # Same key transferred on beat 0 then player-overlapped on beat 1 preserves both beat entries.
    lt_tr = transferred['frames'][-1]['trials']['latest_trial']
    assert lt_tr['yielded'] == {'e': 'transferred_to_player'}
    assert lt_tr['primary_yielded'] == [
        {'beat': 0, 'control': 'e', 'reason': 'transferred_to_player'},
        {'beat': 1, 'control': 'e', 'reason': 'player_overlap'},
    ]
    assert trial_primary_yield_counts(lt_tr) == {'transferred_to_player': 1, 'player_overlap': 1}


def test_six_beat_twelve_key_boundary_reports_yielded_omitted_and_keeps_all_primary_yields(tmp_path):
    primary = 'zvxtru'
    companion = '123456'
    controls = tuple(primary + companion)

    def run_six(name, *, blocked: bool):
        h = _make_harness(tmp_path / name, controls=controls)
        sh = h.short
        sh.publish(1, None, guard=GuardPlan(control='z', hold_ms=120, earliest_ms=240, latest_ms=60))
        h.writer.pending = 1, Drive(view='pan', keys=[])
        h.tick(1000)
        counter = MoveCounter(
            beats=[CounterBeat(control=k, companion=c, at_ms=i * 100, hold_ms=60) for i, (k, c) in enumerate(zip(primary, companion))],
            earliest_ms=240, latest_ms=40, authorized=True,
        )
        fc = Forecast(7, 1010, 1010, 1260, 0.9, 1.0, True)
        sh.offer_contact(fc, NS(number=7, counter=counter, experiment=lambda *a, **kw: 120), 1, 1.01, h.writer.control_epoch)
        if blocked:
            h.busy_keys.update(controls)
        try:
            h.sample(1010, fc=fc)
            for i in range(6):
                for ms in (1150 + i * 100, 1230 + i * 100):
                    h.tick(ms)
                    h.sample(ms)
        finally:
            st = _bounded_close(h.episode)
            assert st['status'] == 'closed' and st['counts']['write_errors'] == 0
        assert h.recorder is not None and h.recorder.dir is not None
        return _load_jsonl(h.recorder.dir / 'frames.jsonl')[-1]['trials']['latest_trial'], sh.history[-1]

    lt_occ, ev_occ = run_six('all_occupied', blocked=True)
    assert len(ev_occ['yielded']) == 12
    assert len(lt_occ['yielded']) == 8 and lt_occ['yielded_omitted'] == 4
    assert lt_occ['primary_yielded'] == [{'beat': i, 'control': k, 'reason': 'occupied'} for i, k in enumerate(primary)]
    assert 'primary_yielded_omitted' not in lt_occ
    assert lt_occ['guard_controls'] == sorted(primary)

    lt_ok, _ = run_six('all_allowed', blocked=False)
    assert 'yielded' not in lt_ok and 'yielded_omitted' not in lt_ok
    assert lt_ok['primary_yielded'] == [] and lt_ok['primary_beats'] == list(range(6))


def test_fallback_single_beat_primary_yield_absent_key_nested_mutation_and_malformed_types(tmp_path):
    # 1) Fallback with primary yield preserves primary_yielded while omitting original multi-beat plan keys.
    h = _make_harness(tmp_path / 'fb', controls=('ctrl', 'shift', 'd', 'e', 'k'))
    sh = h.short
    sh.publish(1, None, guard=GuardPlan(control='ctrl', hold_ms=120, earliest_ms=260, latest_ms=60))
    h.writer.pending = 1, Drive(view='pan', keys=[])
    h.tick(1000)
    counter = MoveCounter(
        beats=[CounterBeat(control='d', companion='shift', hold_ms=100), CounterBeat(control='e', at_ms=150, hold_ms=100)],
        earliest_ms=260, latest_ms=60, authorized=True,
        fallback=CounterFallback(control='k', companion='shift', hold_ms=100),
    )
    fc = Forecast(9, 1010, 1010, 1260, 0.9, 1.0, True)
    sh.state_reading = (h.writer.control_epoch, 1.14, frozenset({'d'}))
    h.busy_keys.add('k')
    try:
        sh.offer_contact(fc, NS(number=9, counter=counter, experiment=lambda *a, **kw: 120), 1, 1.01, h.writer.control_epoch)
        h.sample(1010, fc=fc)
        h.tick(1150)
        h.sample(1150)
    finally:
        assert _bounded_close(h.episode)['status'] == 'closed'
    fb_lt = _load_jsonl(h.recorder.dir / 'frames.jsonl')[-1]['trials']['latest_trial']
    assert fb_lt['used_fallback'] is True and fb_lt['control'] == 'k' and fb_lt['companion'] == 'shift'
    assert 'guard_controls' not in fb_lt and 'beats' not in fb_lt
    assert fb_lt['primary_yielded'] == [{'beat': 0, 'control': 'k', 'reason': 'occupied'}]
    assert fb_lt['primary_presses'] == {}

    # 2) Legacy event without primary_yielded / primary_presses / primary_beats does NOT fabricate keys.
    legacy = {'frame': 1, 'policy': 1, 'reason': 'timed_guard', 'state': 'finished', 'control': 'j', 'presses': {'j': 1}}
    legacy_short = NS(
        trial=None, guard=None, appointment=None, pending=None,
        guard_journal=NS(opportunities=[], recent_retirements=[]), history=[legacy],
    )
    legacy_lt = snapshot_trial_pointers(legacy_short, 1)['latest_trial']
    assert all(k not in legacy_lt for k in ('primary_yielded', 'primary_presses', 'primary_beats', 'yielded_omitted'))

    # 3) Malformed types match canonical rejection (no str/float coercion, no 4KiB dict stringification, no extra keys).
    big_blob = {'payload': 'X' * 4096}
    for bad_val in ('1', 1.5, True, -1, None, big_blob):
        ev = {
            'frame': 1, 'policy': 1, 'reason': 'timed_guard', 'state': 'finished', 'control': 'j',
            'presses': {'j': 1}, 'primary_presses': {'j': bad_val}, 'primary_beats': [bad_val],
        }
        assert trial_primary_press_count(ev) == 0
        lt = snapshot_trial_pointers(
            NS(trial=None, guard=None, appointment=None, pending=None,
               guard_journal=NS(opportunities=[], recent_retirements=[]), history=[ev]),
            1,
        )['latest_trial']
        assert lt['primary_presses'] == {} and lt['primary_beats'] == []

    nested_entry = {'beat': 0, 'control': 'e', 'reason': 'occupied', 'extra_untrusted': 'drop_me'}
    raw_primary_yielded = [
        {'beat': '1', 'control': 'e', 'reason': 'occupied'},
        {'beat': 1.5, 'control': 'e', 'reason': 'occupied'},
        {'beat': True, 'control': 'e', 'reason': 'occupied'},
        {'beat': -1, 'control': 'e', 'reason': 'occupied'},
        {'beat': 0, 'control': big_blob, 'reason': 'occupied'},
        {'beat': 0, 'control': 'e', 'reason': big_blob},
        nested_entry,
    ]
    malformed_short = NS(
        trial=None, guard=NS(control='j'), appointment=None, pending=None,
        guard_journal=NS(
            opportunities=[{'frame': 2, 'move': 1, 'policy': 1, 'status': 'scheduled', 'slack_ms': 0,
                            'guard_controls': [big_blob, 123, '']}],
            recent_retirements=[],
        ),
        history=[{
            'frame': 2, 'policy': 1, 'reason': 'timed_guard', 'state': 'finished', 'control': 'j',
            'scheduler_delay_ms': float('nan'), 'beats': '2', 'per_move_counter': 'yes', 'used_fallback': 'no',
            'guard_controls': [big_blob, 'j'],
            'yielded': {'bad': big_blob, 'ok': 'occupied', '': 'occupied'},
            'primary_yielded': raw_primary_yielded,
            'primary_presses': {'j': 0, 'bad': '1'},
            'primary_beats': [0, 1.5],
        }],
    )
    snap = snapshot_trial_pointers(malformed_short, 2)
    item = SampleTraceItem(dropped_before=0, **sample_item_fields(SceneState(Sample(2, 20, 1, b'', 0.8, None, Motion(), 0), {}, (), None), trials=snap))

    # Mutating nested source dicts after enqueue must NOT affect queued frozen snapshot!
    nested_entry['reason'] = 'tampered'
    nested_entry['beat'] = 99
    raw_primary_yielded.append({'beat': 1, 'control': 'j', 'reason': 'occupied'})

    assert is_combat_priority(item) is True  # has opportunity on frame 2
    assert item.trials is not None
    with pytest.raises(TypeError):
        item.trials['latest_trial']['primary_yielded'][0]['reason'] = 'x'  # type: ignore[index]

    row = format_frame_row(item, index=1, frame_gap=0, dt_ms=20, image_rel=None, image_bytes=0, image_status='missing', priority=True)
    raw_json = json.dumps(row, allow_nan=False)
    assert 'XXXX' not in raw_json and 'extra_untrusted' not in raw_json and len(raw_json) < 1200

    opp = row['trials']['opportunity']
    assert opp['slack_ms'] == 0 and 'guard_controls' not in opp
    lt = row['trials']['latest_trial']
    assert lt['guard_controls'] == ['j'] and 'beats' not in lt and 'per_move_counter' not in lt and 'used_fallback' not in lt
    assert lt['scheduler_delay_ms'] is None
    assert lt['yielded'] == {'ok': 'occupied'} and 'yielded_omitted' not in lt
    assert lt['primary_yielded'] == [{'beat': 0, 'control': 'e', 'reason': 'occupied'}]
    assert lt['primary_presses'] == {'j': 0} and lt['primary_beats'] == [0]


def test_async_jsonl_roundtrip_matches_canonical_types_preserves_unusable_null_and_handles_huge_delay(tmp_path):
    row = {'beat': 0, 'control': 'j', 'reason': 'occupied'}
    raw = {'yielded': {'j': 'occupied'}}
    cases = [
        ('legacy_absent', raw),
        ('provided_empty', {**raw, 'primary_yielded': []}),
        ('unusable_null', {**raw, 'primary_yielded': None}),
        ('unusable_dict', {**raw, 'primary_yielded': row}),
        ('unusable_str', {**raw, 'primary_yielded': 'bad'}),
        ('tuple_yielded', {**raw, 'primary_yielded': (row,)}),
        ('proxy_entry', {'primary_yielded': [MappingProxyType(row)]}),
        ('proxy_raw_yielded', {'yielded': MappingProxyType({'j': 'occupied'})}),
        ('np_int_then_native', {'primary_yielded': [{**row, 'beat': np.int64(0)}, {**row, 'reason': 'player_overlap'}]}),
        ('np_int_press', {'presses': {'j': 1}, 'primary_presses': {'j': np.int64(1)}, 'primary_beats': [np.int64(0)]}),
        ('proxy_press_tuple_beats', {'presses': {'j': 1}, 'primary_presses': MappingProxyType({'j': 1}), 'primary_beats': (0,)}),
        ('native_valid', {'presses': {'j': 1}, 'primary_presses': {'j': 1}, 'primary_beats': [0], 'scheduler_delay_ms': 0.125}),
        ('huge_delay', {'scheduler_delay_ms': 10**400}),
        ('zero_delay', {'scheduler_delay_ms': 0.0}),
    ]
    rec = EpisodeFrameTraceRecorder(tmp_path, label='types')
    events: dict[str, dict] = {}
    try:
        for frame, (name, fields) in enumerate(cases, 1):
            ev = {'frame': frame, 'state': 'finished', 'reason': 'timed_guard', 'control': 'j', **fields}
            events[name] = ev
            snap = snapshot_trial_pointers(NS(trial=None, guard=None, appointment=None, pending=None, history=[ev]), frame)
            assert rec.enqueue_sample(SceneState(Sample(frame, frame * 10, 1, b'', None, None, Motion(), 0), {}, (), None), trials=snap)
    finally:
        meta = _bounded_close(rec)
    assert meta['status'] == 'closed' and meta['counts']['write_errors'] == 0
    rows = _load_jsonl(rec.dir / 'frames.jsonl')
    logged = {name: r['trials']['latest_trial'] for (name, _), r in zip(cases, rows, strict=True)}

    for name, ev in events.items():
        assert trial_primary_yield_counts(logged[name]) == trial_primary_yield_counts(ev), name

    assert 'primary_yielded' not in logged['legacy_absent'] and logged['legacy_absent']['yielded'] == {'j': 'occupied'}
    assert logged['provided_empty']['primary_yielded'] == []
    for k in ('unusable_null', 'unusable_dict', 'unusable_str', 'tuple_yielded'):
        assert 'primary_yielded' in logged[k] and logged[k]['primary_yielded'] is None and logged[k]['yielded'] == {'j': 'occupied'}
    assert logged['proxy_entry']['primary_yielded'] == []
    assert 'yielded' not in logged['proxy_raw_yielded']
    assert logged['np_int_then_native']['primary_yielded'] == [{'beat': 0, 'control': 'j', 'reason': 'player_overlap'}]
    assert logged['np_int_press']['primary_presses'] == {} and logged['np_int_press']['primary_beats'] == []
    assert 'primary_presses' in logged['proxy_press_tuple_beats'] and logged['proxy_press_tuple_beats']['primary_presses'] is None
    assert 'primary_beats' in logged['proxy_press_tuple_beats'] and logged['proxy_press_tuple_beats']['primary_beats'] is None
    assert logged['native_valid']['primary_presses'] == {'j': 1} and logged['native_valid']['primary_beats'] == [0]
    assert logged['native_valid']['scheduler_delay_ms'] == 0.125
    assert 'scheduler_delay_ms' in logged['huge_delay'] and logged['huge_delay']['scheduler_delay_ms'] is None
    assert logged['zero_delay']['scheduler_delay_ms'] == 0.0
