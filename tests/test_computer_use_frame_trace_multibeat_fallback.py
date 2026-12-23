"""Offline regressions for multi-beat primary controls, fallback separation, and timing evidence in frame traces."""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace as NS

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
from src.computer_use.realtime.action_space import ActionChunk
from src.computer_use.realtime.cooperation import CooperativePlay
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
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


def _make_harness(trace_dir, *, controls=('ctrl', 'shift', 'd', 'mouse_right', 'e', 'q'), with_partner: bool = True):
    physical: list[tuple[int, str, bool]] = []
    clock = [1.0]
    player_held: set[str] = set()
    device = NS(
        verify_reflex=lambda key, *args: True,
        check=lambda: None,
        reflex_edge=lambda key, down: physical.append((round(clock[0] * 1000), key, down)),
        relinquish_reflex=lambda key: None,
        relative=lambda dx, dy: None,
    )
    inputs = NS(
        dispatched=lambda *args: None,
        relinquish=lambda held: None,
        player=NS(shared_state=lambda: (0, frozenset(player_held))) if with_partner else None,
    )
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=1280, height=720), controls=list(controls))
    episode = Episode((1280, 720), None, (), frozenset(), set(controls))
    recorder = None
    if trace_dir is not None:
        recorder = EpisodeFrameTraceRecorder(trace_dir, label='multibeat', viewport=(1280, 720))
        episode.attach_trace(recorder)
    writer = DriveScheduler(device, inputs, 0.0, scope, clock=lambda: clock[0], short=episode.short)
    if with_partner and writer.partner is None:
        writer.partner = CooperativePlay(inputs, controls)

    def tick(ms: float, generation: int = 1) -> None:
        clock[0] = ms / 1000.0
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=generation, offset=None)
        signal = Signal(
            revision=1, seq=round(ms), captured=clock[0], arrived=clock[0],
            since=1.0, streak=2, match=match, controls=(),
        )
        writer.tick(signal, 1, Tuning(), lambda: False)

    def sample(frame: int, ms: int, *, fc: Forecast | None = None, policy: int | None = None) -> None:
        s = Sample(frame, ms, episode.short.generation if policy is None else policy, b'', 0.5, None, Motion(), 1)
        episode.frames.append(s)
        if recorder is not None:
            episode._trace_sample(SceneState(s, {}, (), fc), trials=snapshot_trial_pointers(episode.short, frame))

    return NS(
        episode=episode, short=episode.short, recorder=recorder, writer=writer,
        physical=physical, clock=clock, player=player_held, tick=tick, sample=sample,
    )


def _load_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]


def test_equal_physical_edges_distinguish_multibeat_primary_vs_companion_roles_without_bloat(tmp_path):
    def run_case(subdir, *, second_primary: bool, trace: bool = True):
        h = _make_harness(tmp_path / subdir if trace else None)
        sh = h.short
        sh.publish(10, None, guard=GuardPlan(control='ctrl', hold_ms=300, earliest_ms=320, latest_ms=80), captured_ms=1000)
        h.writer.pending = 10, Drive(view='pan', keys=[])
        h.tick(1050, 10)

        beat2 = (
            CounterBeat(control='mouse_right', at_ms=220, hold_ms=180)
            if second_primary
            else CounterBeat(control='e', companion='mouse_right', at_ms=220, hold_ms=180)
        )
        counter = MoveCounter(
            beats=[CounterBeat(control='d', companion='shift', hold_ms=180), beat2],
            earliest_ms=280, latest_ms=65, authorized=True,
            fallback=CounterFallback(control='mouse_right', hold_ms=180),
        )
        move = NS(number=81, counter=counter, experiment=lambda *a, **kw: 70)
        fc = Forecast(81, 1100, 1100, 1344, 0.33, 1.0, False)
        h.player.add('e')
        try:
            sh.offer_contact(fc, move, 10, 1.100, h.writer.control_epoch, age_ms=168)
            h.sample(1100, 1100, fc=fc)
            h.tick(1272.59, 10)  # fractional scheduler_delay_ms = 4.59ms past due=1268ms (1344-76)
            h.sample(1110, 1275)
            h.tick(1465, 10)     # beat 1 release
            h.tick(1505, 10)     # beat 2 press (mouse_right)
            h.sample(1120, 1505)
            h.tick(1700, 10)     # beat 2 release & finish
            h.sample(1130, 1700)
        finally:
            if trace:
                st = _bounded_close(h.episode)
                assert st['status'] == 'closed' and st['counts']['write_errors'] == 0
        out = {'physical': h.physical, 'opportunity': sh.guard_journal.opportunity_snapshot()[0], 'trial': sh.history[-1]}
        if trace:
            assert h.recorder is not None and h.recorder.dir is not None
            out['frames'] = _load_jsonl(h.recorder.dir / 'frames.jsonl')
            out['inputs'] = _load_jsonl(h.recorder.dir / 'inputs.jsonl')
        return out

    primary = run_case('primary', second_primary=True)
    companion = run_case('companion', second_primary=False)
    for case, is_primary in ((primary, True), (companion, False)):
        off = run_case('off', second_primary=is_primary, trace=False)
        assert off['physical'] == case['physical']
        assert off['opportunity'] == case['opportunity']
        assert off['trial'] == case['trial']

    # Physical edges and inputs.jsonl are identical (compact appointment_id linkage only); frames.jsonl distinguishes them!
    assert primary['physical'] == companion['physical'] and len(primary['physical']) == 6
    assert primary['inputs'] == companion['inputs']
    assert all(e['trial']['appointment_id'] == 1 for e in primary['inputs'])
    assert primary['frames'] != companion['frames']

    p_f0, p_f2, p_f3 = primary['frames'][0]['trials'], primary['frames'][2]['trials'], primary['frames'][3]['trials']
    c_f0, c_f2, c_f3 = companion['frames'][0]['trials'], companion['frames'][2]['trials'], companion['frames'][3]['trials']

    assert p_f0['opportunity']['per_move_counter'] is True and p_f0['opportunity']['beats'] == 2
    assert p_f0['opportunity']['slack_ms'] == 11 and p_f0['opportunity']['guard_controls'] == ['d', 'mouse_right']
    assert c_f0['opportunity']['slack_ms'] == 11 and c_f0['opportunity']['guard_controls'] == ['d', 'e']

    assert p_f2['latest_trial']['control'] == 'd' and p_f2['latest_trial']['companion'] == 'shift'
    assert p_f2['latest_trial']['scheduler_delay_ms'] == pytest.approx(4.59)
    assert p_f2['latest_trial']['guard_controls'] == ['d', 'mouse_right']
    assert p_f2['latest_trial']['primary_presses'] == {'d': 1, 'mouse_right': 1}
    assert p_f2['latest_trial']['primary_beats'] == [0, 1]
    assert 'yielded' not in p_f2['latest_trial']

    assert c_f2['latest_trial']['guard_controls'] == ['d', 'e']
    assert c_f2['latest_trial']['yielded'] == {'e': 'player_overlap'}
    assert c_f2['latest_trial']['primary_presses'] == {'d': 1}
    assert c_f2['latest_trial']['primary_beats'] == [0]
    assert p_f3['latest_trial']['state'] == 'finished' and c_f3['latest_trial']['state'] == 'finished'


def test_fallback_separates_executed_response_from_original_multibeat_plan(tmp_path):
    h = _make_harness(tmp_path)
    sh = h.short
    sh.publish(1, None, guard=GuardPlan(control='ctrl', hold_ms=200, earliest_ms=300, latest_ms=80), captured_ms=990)
    h.writer.pending = 1, Drive(view='pan', keys=[])
    h.tick(1000, 1)

    counter = MoveCounter(
        beats=[
            CounterBeat(control='d', companion='shift', hold_ms=140),
            CounterBeat(control='e', at_ms=200, hold_ms=140),
        ],
        earliest_ms=280, latest_ms=65, authorized=True,
        fallback=CounterFallback(control='mouse_right', companion='q', hold_ms=120),
    )
    move = NS(number=82, counter=counter, experiment=lambda *a, **kw: 100)
    fc = Forecast(82, 1010, 1010, 1280, 0.85, 1.0, True)

    # Beat-1 primary control 'd' is unavailable from verified state at dispatch -> must fall back to mouse_right + q!
    sh.state_reading = (h.writer.control_epoch, 1.180, frozenset({'d'}))
    try:
        sh.offer_contact(fc, move, 1, 1.010, h.writer.control_epoch)
        h.sample(1010, 1010, fc=fc)
        h.tick(1186.37, 1)  # due=1180ms -> scheduler_delay_ms=6.37ms; fallback presses q & mouse_right
        h.sample(1020, 1187)
        h.tick(1320, 1)     # fallback finishes & releases
        h.sample(1030, 1320)
    finally:
        st = _bounded_close(h.episode)
        assert st['status'] == 'closed'

    frames = {r['frame']: r for r in _load_jsonl(h.recorder.dir / 'frames.jsonl')}
    edges = _load_jsonl(h.recorder.dir / 'inputs.jsonl')

    # Scheduling frame preserves original multi-beat plan.
    opp = frames[1010]['trials']['opportunity']
    assert opp['appointment_id'] == 1 and opp['plan_source'] == 'per_move'
    assert opp['per_move_counter'] is True and opp['beats'] == 2 and opp['guard_controls'] == ['d', 'e']

    # Execution frame reflects fallback control/companion and NEVER leaks original multi-beat guard_controls/beats!
    lt = frames[1020]['trials']['latest_trial']
    assert lt['appointment_id'] == 1 and lt['used_fallback'] is True and lt['per_move_counter'] is True
    assert lt['control'] == 'mouse_right' and lt['companion'] == 'q'
    assert lt['scheduler_delay_ms'] == pytest.approx(6.37)
    assert 'guard_controls' not in lt and 'beats' not in lt
    assert lt['primary_presses'] == {'mouse_right': 1} and lt['primary_beats'] == [0]
    assert lt['presses_keys'] == ['mouse_right', 'q']
    assert all(e['trial']['appointment_id'] == 1 for e in edges)


def test_single_beat_late_zero_slack_unrelated_inputs_and_post_enqueue_mutation_isolation(tmp_path):
    h = _make_harness(tmp_path, controls=('ctrl', 'shift', 'q', 'w', 'move_relative'))
    sh = h.short
    guard = GuardPlan(control='ctrl', companion='shift', hold_ms=120, earliest_ms=260, latest_ms=80)
    on_loss = ActionChunk(steps=[dict(control='q', duration_ms=80)], preempt_movement=False)

    try:
        sh.publish(1, None, guard=guard, on_loss=on_loss, captured_ms=990)
        h.writer.pending = 1, Drive(view='pan', keys=['w'], yaw=180, pan_ms=200)
        h.tick(1000, 1)

        # Single-beat GuardPlan with exact slack_ms=0 that arrives late by 9.17ms (never triggers reflex!).
        move = NS(number=7, counter=None, experiment=lambda *a, **kw: 80)
        fc = Forecast(7, 1010, 1010, 1250, 0.88, 1.0, True)
        sh.offer_contact(fc, move, 1, 1.010, h.writer.control_epoch, age_ms=160)  # available=80 == latest_ms -> slack=0
        h.sample(1010, 1010, fc=fc)
        h.tick(1179.17, 1)  # due=end=1170ms -> late with scheduler_delay_ms=9.17ms
        h.sample(1020, 1180)

        # Non-guard confirmed_loss reflex: no multi-beat, fallback, companion, scheduler_delay_ms, or primary_presses!
        sh.confirm_loss(1200, 1, 1.200, h.writer.control_epoch, sample_ms=1200)
        h.tick(1210, 1)
        h.sample(1210, 1210)
        h.tick(1300, 1)
        h.sample(1300, 1300)
    finally:
        st = _bounded_close(h.episode)
        assert st['status'] == 'closed'

    frames = {r['frame']: r for r in _load_jsonl(h.recorder.dir / 'frames.jsonl')}
    edges = _load_jsonl(h.recorder.dir / 'inputs.jsonl')

    opp = frames[1010]['trials']['opportunity']
    assert opp['slack_ms'] == 0 and opp['appointment_id'] == 1
    assert 'per_move_counter' not in opp and 'beats' not in opp and 'guard_controls' not in opp

    late_trial = frames[1020]['trials']['latest_trial']
    assert late_trial['appointment_id'] == 1 and late_trial['state'] == 'late'
    assert late_trial['scheduler_delay_ms'] == pytest.approx(9.17)
    assert late_trial['control'] == 'ctrl' and late_trial['companion'] == 'shift'
    assert 'per_move_counter' not in late_trial and 'beats' not in late_trial and 'guard_controls' not in late_trial
    assert 'used_fallback' not in late_trial and 'primary_presses' not in late_trial and 'primary_beats' not in late_trial

    loss_trial = frames[1210]['trials']['latest_trial']
    assert loss_trial['reason'] == 'confirmed_loss'
    for absent in ('appointment_id', 'companion', 'scheduler_delay_ms', 'per_move_counter', 'beats',
                   'guard_controls', 'used_fallback', 'primary_presses', 'primary_beats'):
        assert absent not in loss_trial
    assert all(e['trial'] is None for e in edges if e['origin'] in ('keys', 'pan'))

    # Post-enqueue source mutation isolation, bounded list capping, and zero float preservation.
    src_controls = [f'k{i}' for i in range(12)]
    src_beats = list(range(12))
    src_presses = {f'k{i}': i for i in range(12)}
    src_yielded = {f'y{i}': 'occupied' for i in range(12)}
    fake_short = NS(
        trial=None, guard=NS(control='ctrl'), appointment=None, pending=None,
        guard_journal=NS(
            opportunities=[{'frame': 5, 'move': 1, 'policy': 1, 'status': 'scheduled', 'slack_ms': 0,
                            'per_move_counter': True, 'beats': 2, 'guard_controls': src_controls}],
            recent_retirements=[],
        ),
        history=[{
            'appointment_id': 9, 'frame': 5, 'policy': 1, 'reason': 'timed_guard', 'state': 'finished',
            'control': 'k0', 'companion': None, 'scheduler_delay_ms': 0.0, 'per_move_counter': True, 'beats': 2,
            'guard_controls': src_controls, 'primary_presses': src_presses, 'primary_beats': src_beats,
            'yielded': src_yielded, 'presses': {'k0': 1},
        }],
    )
    snap = snapshot_trial_pointers(fake_short, 5)
    item = SampleTraceItem(dropped_before=0, **sample_item_fields(SceneState(Sample(5, 50, 1, b'', 0.8, None, Motion(), 0), {}, (), None), trials=snap))

    src_controls[:] = ['mutated']
    src_beats[:] = [99]
    src_presses['k0'] = 999
    src_yielded['y0'] = 'mutated'

    assert item.trials is not None
    with pytest.raises(TypeError):
        item.trials['latest_trial']['guard_controls'] = ()  # type: ignore[index]
    row = format_frame_row(item, index=1, frame_gap=0, dt_ms=33, image_rel=None, image_bytes=0, image_status='missing', priority=is_combat_priority(item))
    lt = row['trials']['latest_trial']
    assert len(row['trials']['opportunity']['guard_controls']) == 8 and row['trials']['opportunity']['guard_controls'][0] == 'k0'
    assert len(lt['guard_controls']) == 8 and lt['guard_controls'][0] == 'k0'
    assert len(lt['primary_beats']) == 8 and lt['primary_beats'] == list(range(8))
    assert len(lt['primary_presses']) == 8 and lt['primary_presses']['k0'] == 0
    assert len(lt['yielded']) == 8 and lt['yielded']['y0'] == 'occupied'
    assert lt['scheduler_delay_ms'] == 0.0 and lt['companion'] is None
    assert row['trials']['opportunity']['slack_ms'] == 0
