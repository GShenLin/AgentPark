"""Offline regression tests for appointment IDs, retirements, and edge trial linkage in frame traces."""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.frame_trace import EpisodeFrameTraceRecorder, SCHEMA_VERSION, TRACE_OWNER
from src.computer_use.fast_actor.learning.frame_trace_format import (
    EdgeTraceItem,
    SampleTraceItem,
    extract_edge_trial,
    format_edge_row,
    format_frame_row,
    is_combat_priority,
    sample_item_fields,
    snapshot_trial_pointers,
)
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.recording_types import Sample, SceneState
from src.computer_use.realtime.action_space import ActionChunk
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow, TimingProposal
from src.computer_use.realtime.move_clock import Forecast, GuardPlan
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.trajectory import Motion


def _bounded_close(episode_or_rec, *, reason: str = 'test', limit_sec: float = 2.0):
    box: dict[str, object] = {}

    def target():
        try:
            box['value'] = (
                episode_or_rec.close_trace(reason=reason)
                if hasattr(episode_or_rec, 'close_trace')
                else episode_or_rec.close(reason=reason)
            )
        except BaseException as exc:  # pragma: no cover - surfaced below
            box['error'] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout=limit_sec)
    assert not thread.is_alive(), f'close exceeded {limit_sec}s'
    if 'error' in box:
        raise box['error']  # type: ignore[misc]
    return box['value']


def _make_sim_harness(trace_dir, *, controls=('w', 'q', 'j', 'move_relative'), max_frames=64, max_bytes=64 * 1024):
    clock = [1.0]
    device = NS(
        verify_reflex=lambda key, *args: True,
        check=lambda: None,
        reflex_edge=lambda key, down: None,
        relinquish_reflex=lambda key: None,
        relative=lambda dx, dy: None,
    )
    inputs = NS(dispatched=lambda *args: None, relinquish=lambda held: None, player=None)
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=1280, height=720), controls=list(controls))
    episode = Episode((1280, 720), None, (), frozenset(), set(controls))
    recorder = EpisodeFrameTraceRecorder(
        trace_dir, label='links', viewport=(1280, 720), max_frames=max_frames, max_bytes=max_bytes,
    )
    episode.attach_trace(recorder)
    writer = DriveScheduler(device, inputs, 0.0, scope, clock=lambda: clock[0], short=episode.short)

    def tick(ms: int, generation: int = 1) -> None:
        clock[0] = ms / 1000.0
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=generation, offset=None)
        signal = Signal(
            revision=1, seq=ms, captured=clock[0], arrived=clock[0],
            since=1.0, streak=2, match=match, controls=(),
        )
        writer.tick(signal, 1, Tuning(), lambda: False)

    def sample(frame: int, *, fc: Forecast | None = None, jpeg: bytes = b'') -> None:
        s = Sample(frame, frame, episode.short.generation, jpeg, None, None, Motion(), 0)
        episode.frames.append(s)
        episode._trace_sample(SceneState(s, {}, (), fc), trials=snapshot_trial_pointers(episode.short, frame))

    return NS(episode=episode, short=episode.short, recorder=recorder, writer=writer, tick=tick, sample=sample)


def test_async_end_to_end_links_appointments_replacements_cancellations_and_physical_edges(tmp_path):
    h = _make_sim_harness(tmp_path)
    sh = h.short
    guard = GuardPlan(control='j', companion='q', hold_ms=100, earliest_ms=250, latest_ms=60)

    def publish(gen: int, captured_ms: int, *, keys=(), g=guard):
        sh.publish(gen, None, guard=g, captured_ms=captured_ms)
        drive = Drive(view='pan', keys=list(keys), yaw=200, pan_ms=300) if keys else Drive(view='pan', keys=[])
        h.writer.pending = gen, drive

    def offer(move_num: int, frame: int, contact_ms: int):
        move = NS(number=move_num, experiment=lambda plan, **kw: 120, counter=None)
        fc = Forecast(move_num, frame, frame, contact_ms, 0.9, 1.0, True)
        sh.offer_contact(fc, move, sh.generation, frame / 1000.0, h.writer.control_epoch)
        h.sample(frame, fc=fc)

    try:
        publish(1, 989, keys=('w',))
        h.tick(1000, 1)       # policy 'w' press + camera move_relative (unrelated inputs)
        offer(6, 1010, 1480)  # appointment 1 scheduled
        offer(7, 1020, 1390)  # appointment 2 replaces 1 (earlier due)
        publish(2, 1005)      # policy_published cancels appointment 2
        h.tick(1110, 2)
        h.sample(1110)        # no active appointment; latest_retirement reveals appointment 2 cancellation
        offer(8, 1120, 1350)  # appointment 3 scheduled under policy 2
        h.tick(1240, 2)       # appointment 3 dispatches -> presses q, j
        h.sample(1240)
        h.tick(1370, 2)       # appointment 3 finishes -> releases j, q
        h.sample(1370)
    finally:
        stats = _bounded_close(h.episode)

    assert stats['status'] == 'closed' and stats['counts']['write_errors'] == 0
    assert h.recorder.dir is not None
    frames = [json.loads(line) for line in (h.recorder.dir / 'frames.jsonl').read_text(encoding='utf-8').splitlines()]
    edges = [json.loads(line) for line in (h.recorder.dir / 'inputs.jsonl').read_text(encoding='utf-8').splitlines()]
    by_frame = {row['frame']: row for row in frames}

    # f1010: appointment 1 scheduled, no retirement yet, never backfilled after later replacement.
    t1010 = by_frame[1010]['trials']
    assert t1010['appointment'] == {
        'appointment_id': 1, 'frame': 1010, 'policy': 1, 'move': 6, 'impact_key': None,
        'due_ms': 1360, 'contact_ms': 1480, 'lead_ms': 120, 'control': 'j', 'per_move': False,
    }
    assert t1010['opportunity']['appointment_id'] == 1
    assert t1010['opportunity']['due_ms'] == 1360 and t1010['opportunity']['lifecycle'] == 'scheduled'
    assert 'latest_retirement' not in t1010 and 'replaces' not in t1010['opportunity']

    # f1020: appointment 2 replaces appointment 1 (both direct replaces ref + latest_retirement summary).
    t1020 = by_frame[1020]['trials']
    assert t1020['appointment']['appointment_id'] == 2 and t1020['appointment']['due_ms'] == 1270
    assert t1020['opportunity']['appointment_id'] == 2
    assert t1020['opportunity']['replaces'] == {
        'appointment_id': 1, 'frame': 1010, 'policy': 1, 'move': 6, 'due_ms': 1360, 'contact_ms': 1480, 'lead_ms': 120,
    }
    assert t1020['latest_retirement'] == {
        'appointment_id': 1, 'frame': 1010, 'policy': 1, 'move': 6, 'lead_ms': 120, 'due_ms': 1360,
        'contact_ms': 1480, 'control': 'j', 'lifecycle': 'replaced', 'cancel_reason': 'replaced_earlier_due',
        'per_move': False,
        'replaced_by': {
            'appointment_id': 2, 'frame': 1020, 'policy': 1, 'move': 7,
            'due_ms': 1270, 'contact_ms': 1390, 'lead_ms': 120,
        },
    }

    # f1110: appointment 2 cancelled by policy_published (latest_retirement carries exact actor context).
    t1110 = by_frame[1110]['trials']
    assert 'appointment' not in t1110 and 'opportunity' not in t1110
    assert t1110['latest_retirement'] == {
        'appointment_id': 2, 'frame': 1020, 'policy': 1, 'move': 7, 'lead_ms': 120, 'due_ms': 1270,
        'contact_ms': 1390, 'control': 'j', 'lifecycle': 'cancelled', 'cancel_reason': 'policy_published',
        'per_move': False,
        'cancelled_by': {'policy': 2, 'captured_ms': 1005, 'next_guard_control': 'j'},
    }
    # Routine frame carrying only guard_control + latest_retirement is NOT elevated to combat priority!
    assert by_frame[1110]['priority'] is False

    # f1120 -> f1240 -> f1370: appointment 3 scheduled -> active -> finished; f1240 snapshot stays 'active'.
    assert by_frame[1120]['trials']['appointment']['appointment_id'] == 3
    assert by_frame[1120]['trials']['opportunity']['appointment_id'] == 3
    assert by_frame[1240]['trials']['latest_trial']['appointment_id'] == 3
    assert by_frame[1240]['trials']['latest_trial']['state'] == 'active'
    assert by_frame[1240]['trials']['latest_trial']['lead_ms'] == 120
    assert by_frame[1240]['trials']['latest_trial']['presses_keys'] == ['j', 'q']
    assert by_frame[1370]['trials']['latest_trial']['appointment_id'] == 3
    assert by_frame[1370]['trials']['latest_trial']['state'] == 'finished'

    # Physical edges: timed_guard press/release carry appointment_id=3; policy keys & camera carry trial=None.
    guard_edges = [e for e in edges if e['origin'] == 'reflex:timed_guard']
    assert len(guard_edges) == 4
    assert [(e['ms'], e['key'], e['kind'], e['trial']) for e in guard_edges] == [
        (1240, 'q', 'press', {'reason': 'timed_guard', 'frame': 1120, 'rule': None, 'move': 8, 'impact_key': None, 'appointment_id': 3}),
        (1240, 'j', 'press', {'reason': 'timed_guard', 'frame': 1120, 'rule': None, 'move': 8, 'impact_key': None, 'appointment_id': 3}),
        (1370, 'j', 'release', {'reason': 'timed_guard', 'frame': 1120, 'rule': None, 'move': 8, 'impact_key': None, 'appointment_id': 3}),
        (1370, 'q', 'release', {'reason': 'timed_guard', 'frame': 1120, 'rule': None, 'move': 8, 'impact_key': None, 'appointment_id': 3}),
    ]
    unrelated = [e for e in edges if e['origin'] != 'reflex:timed_guard']
    assert unrelated and all(e['trial'] is None for e in unrelated)


def test_blocked_by_impact_cancellation_and_non_guard_reflex_never_fabricate_ids(tmp_path):
    h = _make_sim_harness(tmp_path)
    sh = h.short
    guard = GuardPlan(control='j', hold_ms=90, earliest_ms=260, latest_ms=60)
    on_loss = ActionChunk(steps=[dict(control='q', duration_ms=90)], preempt_movement=False)

    try:
        sh.publish(1, None, guard=guard, on_loss=on_loss, captured_ms=990)
        h.writer.pending = 1, Drive(view='pan', keys=[])
        h.tick(1000, 1)

        # Schedule an impact proposal (appointment 1) with impact_key and move=None.
        impact_key = 'c' * 32
        evidence = ImpactEvidence(
            key=impact_key,
            response=ResponseWindow(control='j', companion=None, hold_ms=90, earliest_ms=260, latest_ms=60),
            before=0.9, after=0.7, reaction_ms=120,
        )
        proposal = TimingProposal(
            evidence=evidence, finding='no_press', anchor_frame=1010,
            observed_horizon_ms=370, target_lead_ms=120, after_anchor_ms=250, next_test='first_trial',
        )
        f_impact = Forecast(
            move=None, frame=1010, ms=1010, contact_ms=1380, score=0.72, tempo=1.0,
            validated=False, source='impact', subject=5, peak_frame=1010, impact_key=impact_key,
        )
        sh.offer_contact(f_impact, proposal, 1, 1.01, h.writer.control_epoch)
        h.sample(1010, fc=f_impact)

        # Later-due offer is blocked by appointment 1 (earlier_pending -> NO appointment_id, HAS blocked_by).
        move_late = NS(number=9, experiment=lambda plan, **kw: 120, counter=None)
        f_late = Forecast(9, 1020, 1020, 1520, 0.85, 1.0, True)
        sh.offer_contact(f_late, move_late, 1, 1.02, h.writer.control_epoch)
        h.sample(1020, fc=f_late)

        # Policy publish with guard=None cancels appointment 1 and preserves next_guard_control=None.
        sh.publish(2, None, guard=None, on_loss=on_loss, captured_ms=1030)
        h.writer.pending = 2, Drive(view='pan', keys=[])
        h.tick(1040, 2)
        h.sample(1040)

        # Non-guard confirmed_loss reflex executes: must NOT fabricate appointment_id on trial or edges!
        sh.confirm_loss(1050, 2, 1.05, h.writer.control_epoch, sample_ms=1050)
        h.tick(1060, 2)
        h.sample(1060)
        h.tick(1160, 2)
        h.sample(1160)
    finally:
        stats = _bounded_close(h.episode)

    assert stats['status'] == 'closed'
    assert h.recorder.dir is not None
    frames = {
        row['frame']: row
        for row in (json.loads(l) for l in (h.recorder.dir / 'frames.jsonl').read_text(encoding='utf-8').splitlines())
    }
    edges = [json.loads(l) for l in (h.recorder.dir / 'inputs.jsonl').read_text(encoding='utf-8').splitlines()]

    assert frames[1010]['trials']['appointment']['appointment_id'] == 1
    assert frames[1010]['trials']['appointment']['impact_key'] == impact_key
    assert frames[1010]['trials']['appointment']['move'] is None

    opp1020 = frames[1020]['trials']['opportunity']
    assert opp1020['status'] == 'earlier_pending' and 'appointment_id' not in opp1020
    assert opp1020['blocked_by'] == {
        'appointment_id': 1, 'frame': 1010, 'policy': 1, 'impact_key': impact_key,
        'due_ms': 1260, 'contact_ms': 1380, 'lead_ms': 120,
    }

    ret1040 = frames[1040]['trials']['latest_retirement']
    assert ret1040['appointment_id'] == 1 and ret1040['impact_key'] == impact_key
    assert ret1040['move'] is None and ret1040['cancel_reason'] == 'policy_published'
    assert ret1040['cancelled_by'] == {'policy': 2, 'captured_ms': 1030, 'next_guard_control': None}

    loss_trial = frames[1060]['trials']['latest_trial']
    assert loss_trial['reason'] == 'confirmed_loss' and 'appointment_id' not in loss_trial
    loss_edges = [e for e in edges if e['origin'] == 'reflex:confirmed_loss']
    assert len(loss_edges) == 2
    assert all(
        e['trial'] == {'reason': 'confirmed_loss', 'frame': 1050, 'rule': None, 'move': None, 'impact_key': None}
        for e in loss_edges
    )


def test_trial_and_edge_snapshots_are_immutable_preserve_zero_values_and_keep_eviction_budget(tmp_path):
    # 1) Zero scalar values survive without falsy drop, and queued snapshots resist external mutation.
    event = {'reason': 'timed_guard', 'frame': 0, 'rule': 0, 'move': 0, 'impact_key': '', 'appointment_id': 0}
    edge_trial = extract_edge_trial(NS(reason='timed_guard'), event)
    event['appointment_id'] = 999
    event['frame'] = 999
    edge_item = EdgeTraceItem(
        ms=0, policy=0, key='j', down=True, dx=0, dy=0, prediction_frame=0,
        transferred=False, origin='reflex:timed_guard', trial=edge_trial, dropped_before=0,
    )
    edge_row = format_edge_row(edge_item, index=1)
    assert edge_row['trial'] == {
        'reason': 'timed_guard', 'frame': 0, 'rule': 0, 'move': 0, 'impact_key': '', 'appointment_id': 0,
    }

    # Unrelated reflex without event never fabricates appointment_id.
    assert format_edge_row(
        EdgeTraceItem(10, 1, 'q', True, 0, 0, None, False, 'reflex:stillness', extract_edge_trial(NS(reason='stillness'), None), 0),
        index=2,
    )['trial'] == {'reason': 'stillness', 'frame': None, 'rule': None, 'move': None, 'impact_key': None}

    raw_trials = {
        'guard_control': 'j',
        'latest_retirement': {
            'appointment_id': 0, 'frame': 0, 'policy': 0, 'move': 0, 'lead_ms': 0, 'due_ms': 0,
            'contact_ms': 0, 'lifecycle': 'cancelled', 'cancel_reason': 'policy_published',
            'cancelled_by': {'policy': 0, 'captured_ms': 0, 'next_guard_control': None},
        },
    }
    sample = Sample(1, 33, 1, b'', 0.9, None, Motion(), 0)
    item = SampleTraceItem(dropped_before=0, **sample_item_fields(SceneState(sample, {}, (), None), trials=raw_trials))

    raw_trials['guard_control'] = 'mutated'
    raw_trials['latest_retirement']['cancel_reason'] = 'mutated'
    raw_trials['latest_retirement']['cancelled_by']['policy'] = 999

    assert is_combat_priority(item) is False
    assert item.trials is not None
    assert item.trials['guard_control'] == 'j'
    assert item.trials['latest_retirement']['appointment_id'] == 0
    assert item.trials['latest_retirement']['cancel_reason'] == 'policy_published'
    assert item.trials['latest_retirement']['cancelled_by']['policy'] == 0
    with pytest.raises(TypeError):
        item.trials['guard_control'] = 'x'  # type: ignore[index]
    with pytest.raises(TypeError):
        item.trials['latest_retirement']['cancel_reason'] = 'x'  # type: ignore[index]

    row1 = format_frame_row(item, index=1, frame_gap=0, dt_ms=33, image_rel=None, image_bytes=0, image_status='missing', priority=False)
    row1['trials']['latest_retirement']['cancel_reason'] = 'tampered'
    row2 = format_frame_row(item, index=1, frame_gap=0, dt_ms=33, image_rel=None, image_bytes=0, image_status='missing', priority=False)
    assert row2['trials']['latest_retirement']['cancel_reason'] == 'policy_published'

    # 2) Eviction budget: routine frames with latest_retirement are evicted before active-appointment combat frames.
    rec = EpisodeFrameTraceRecorder(tmp_path, label='budget', max_frames=2, max_bytes=60, max_segments=2)
    jpg = lambda tag: b'\xff\xd8' + tag.encode('ascii') * 23  # 25 bytes -> max 2 JPEGs (50 <= 60)
    rec.enqueue_sample(SceneState(Sample(1, 33, 1, jpg('1'), 0.9, None, Motion(), 0), {}, (), None), trials=raw_trials)
    rec.enqueue_sample(
        SceneState(Sample(2, 66, 1, jpg('2'), 0.9, None, Motion(), 0), {}, (), None),
        trials={'guard_control': 'j', 'appointment': {'appointment_id': 5, 'frame': 2, 'policy': 1, 'move': 1, 'impact_key': None, 'due_ms': 180, 'contact_ms': 300, 'lead_ms': 120, 'per_move': False}},
    )
    rec.enqueue_sample(SceneState(Sample(3, 99, 1, jpg('3'), 0.9, None, Motion(), 0), {}, (), None), trials=raw_trials)
    st = _bounded_close(rec)
    assert st['status'] == 'closed' and st['counts']['retained_jpegs'] == 2 and st['counts']['evicted_jpegs'] == 1
    assert rec.dir is not None
    meta = json.loads((rec.dir / 'meta.json').read_text(encoding='utf-8'))
    assert meta['owner'] == TRACE_OWNER and meta['schema_version'] == SCHEMA_VERSION
    assert sorted(p.name for p in (rec.dir / 'images').iterdir()) == ['f000002_00000066.jpg', 'f000003_00000099.jpg']
