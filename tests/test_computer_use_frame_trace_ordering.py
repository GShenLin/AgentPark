"""Deterministic offline tests for frame-trace publish timing, same-ms ordering, and epoch linkage."""
from __future__ import annotations

import json
import threading
from time import perf_counter, sleep
from types import SimpleNamespace as NS

import numpy as np

from src.computer_use.fast_actor.learning import recording as recording_mod
from src.computer_use.fast_actor.learning.frame_trace import EpisodeFrameTraceRecorder
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.drive import Drive, DriveMatch, DriveScheduler
from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow, TimingProposal
from src.computer_use.realtime.move_clock import Forecast, GuardPlan
from src.computer_use.realtime.policy import Box, Signal, Tuning


def _blank_frame(tag: int = 0) -> np.ndarray:
    img = np.zeros((90, 160, 3), dtype=np.uint8)
    img[:, :, 0] = tag % 255
    return img


def _wait_until(predicate, timeout: float = 3.0) -> None:
    deadline = perf_counter() + timeout
    while perf_counter() < deadline:
        if predicate():
            return
        sleep(0.002)
    raise AssertionError('Condition not met before timeout.')


def _wait_locked(cond: threading.Condition, predicate, timeout: float = 3.0) -> None:
    deadline = perf_counter() + timeout
    while perf_counter() < deadline:
        with cond:
            if predicate():
                return
        sleep(0.002)
    raise AssertionError('Condition not met before timeout.')


def _read_jsonl(path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]


def _make_live_writer(controls: list[str], origin: float, clock_box: list[float]):
    edges: list[tuple[str, bool]] = []
    device = NS(verify_reflex=lambda *a: True, reflex_edge=lambda key, down: edges.append((key, down)),
                reflex_move=lambda dx, dy: None, relinquish_reflex=lambda key: None)
    inputs = NS(dispatched=lambda *a: None, relinquish=lambda *a: None)
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=160, height=90), controls=controls)
    return DriveScheduler(device, inputs, origin, scope, clock=lambda: clock_box[0]), edges


def _sig(seq: int, origin: float, cap_ms: int, gen: int = 1) -> tuple[float, Signal]:
    cap = origin + cap_ms / 1000.0
    match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=gen, offset=None)
    return cap, Signal(revision=1, seq=seq, captured=cap, arrived=cap, since=origin, streak=2, match=match, controls=())


def test_observe_publish_vs_input_interleaving_before_after_same_ms_and_repeat_keys(tmp_path):
    """Real Episode.observe + DriveScheduler verifies pre-publish, pre-delivery, same-ms, and repeat-key ordering."""
    controls, origin, now_box = ['w', 'mouse_right'], 100.0, [100.050]
    writer, _ = _make_live_writer(controls, origin, now_box)
    ep = Episode((160, 90), None, (), frozenset(), controls)
    writer.short = ep.short
    recorder = EpisodeFrameTraceRecorder(tmp_path, label='interleave', viewport=(160, 90))
    ep.attach_trace(recorder)

    cond, cancel = threading.Condition(), threading.Event()
    engine = NS(condition=cond, cancel=cancel, origin=origin, latest_frame=None, signal=None, scheduler=writer)
    img_f10, img_f11, img_f12 = _blank_frame(10), _blank_frame(11), _blank_frame(12)
    f11_in, f11_go, f12_in, f12_go = threading.Event(), threading.Event(), threading.Event(), threading.Event()

    def viewport(px):
        if px is img_f11:
            f11_in.set()
            assert f11_go.wait(3.0)
            now_box[0] = 100.184
        elif px is img_f12:
            f12_in.set()
            assert f12_go.wait(3.0)
            now_box[0] = 100.220
        elif px is img_f10:
            now_box[0] = 100.112
        return px

    def push_frame(seq: int, cap_ms: int, pixels):
        cap, sig = _sig(seq, origin, cap_ms)
        with cond:
            now_box[0] = cap
            engine.latest_frame = Frame(seq=seq, captured=cap, arrived=cap, pixels=pixels)
            engine.signal = sig
            writer.tick(sig, 1, Tuning(), lambda: False)
            cond.notify_all()

    worker = threading.Thread(target=ep.observe, args=(engine, NS(viewport=viewport, prompt_viewport=lambda p: p)), daemon=True)
    worker.start()
    try:
        # 1) Input emitted BEFORE any Episode sample has published -> episode_state='none'.
        _, sig0 = _sig(1, origin, 50)
        with cond:
            now_box[0] = 100.050
            ep.short.publish(1, None, captured_ms=50)
            writer.pending = (1, Drive(view='pan', keys=['w'], travel=True))
            writer.pending_source = (1, False)
            writer.tick(sig0, 1, Tuning(), lambda: False)

        # 2) Publish f10 (captured 100ms, ready & published 112ms).
        push_frame(10, 100, img_f10)
        _wait_locked(cond, lambda: ep.latest is not None and ep.latest.sample.frame == 10)

        # 3) Capture f11 at 150ms, stall off-lock; dispatch input at 180ms BEFORE f11 publishes (R173 pattern).
        push_frame(11, 150, img_f11)
        assert f11_in.wait(2.0)
        with cond:
            now_box[0] = 100.180
            reflex = NS(reason='timed_guard', event={'frame': 10, 'reason': 'timed_guard', 'move': 7, 'sample_ms': 100})
            ep.record(180, 1, 'mouse_right', True, 0, 0, reflex, origin='reflex:timed_guard')
        f11_go.set()
        _wait_locked(cond, lambda: ep.latest is not None and ep.latest.sample.frame == 11)

        # 4) Publish f12 at 220ms, then emit TWO identical-key edges in the EXACT SAME millisecond (220ms).
        push_frame(12, 200, img_f12)
        assert f12_in.wait(2.0)
        f12_go.set()
        _wait_locked(cond, lambda: ep.latest is not None and ep.latest.sample.frame == 12)
        with cond:
            now_box[0] = 100.220
            ep.record(220, 1, 'mouse_right', False, 0, 0, None, origin='reflex:timed_guard')
            ep.record(220, 1, 'mouse_right', True, 0, 0, None, origin='keys')
    finally:
        f11_go.set()
        f12_go.set()
        with cond:
            cancel.set()
            cond.notify_all()
        worker.join(timeout=3.0)
        assert not worker.is_alive()

    assert ep.close_trace(reason='normal')['status'] == 'closed'
    frames = {r['frame']: r for r in _read_jsonl(recorder.dir / 'frames.jsonl')}
    e_pre, e_mid, e_same1, e_same2 = _read_jsonl(recorder.dir / 'inputs.jsonl')

    assert frames[10]['ms'] == 100 and frames[10]['ready_ms'] == 112 and frames[10]['published_ms'] == 112
    assert frames[11]['ms'] == 150 and frames[11]['ready_ms'] == 184 and frames[11]['published_ms'] == 184
    assert frames[12]['ms'] == 200 and frames[12]['ready_ms'] == 220 and frames[12]['published_ms'] == 220

    assert e_pre['key'] == 'w' and e_pre['ms'] == 50 and e_pre['episode_state'] == 'none'
    assert e_pre['episode_frame'] is None and e_pre['episode_publish_seq'] is None

    # Signal already held f11, yet Episode had only published f10 -> links f10, with order_seq < f11.publish_seq.
    assert e_mid['key'] == 'mouse_right' and e_mid['ms'] == 180 and e_mid['prediction_frame'] == 10
    assert e_mid['episode_frame'] == 10 and e_mid['episode_publish_seq'] == frames[10]['publish_seq']
    assert e_mid['episode_state'] == 'current'
    assert frames[10]['publish_seq'] < e_mid['order_seq'] < frames[11]['publish_seq']

    # Same-millisecond (220ms) & repeated key 'mouse_right' strictly ordered by order_seq after f12 publish.
    assert e_same1['ms'] == 220 and e_same2['ms'] == 220 and e_same1['down'] is False and e_same2['down'] is True
    assert frames[12]['publish_seq'] < e_same1['order_seq'] < e_same2['order_seq']
    assert e_same1['episode_frame'] == 12 and e_same2['episode_frame'] == 12


def test_stale_epoch_and_offline_sample_never_fabricate_publish_and_mark_epoch_transition(tmp_path):
    """stale_epoch and direct offline sample leave published_ms/publish_seq null; post-release edges mark stale_epoch."""
    controls, origin, now_box = ['w'], 200.0, [200.050]
    writer, _ = _make_live_writer(controls, origin, now_box)
    ep = Episode((160, 90), None, (), frozenset(), controls)
    writer.short = ep.short
    rec = EpisodeFrameTraceRecorder(tmp_path / 'live', label='epochs', viewport=(160, 90))
    ep.attach_trace(rec)

    cond, cancel = threading.Condition(), threading.Event()
    engine = NS(condition=cond, cancel=cancel, origin=origin, latest_frame=None, signal=None, scheduler=writer)
    img1, img2, img3 = _blank_frame(1), _blank_frame(2), _blank_frame(3)
    f2_in, f2_go = threading.Event(), threading.Event()

    def viewport(px):
        if px is img2:
            f2_in.set()
            assert f2_go.wait(3.0)
            now_box[0] = 200.160
        elif px is img1:
            now_box[0] = 200.060
        elif px is img3:
            now_box[0] = 200.260
        return px

    def push_sig(seq: int, cap_ms: int, pixels):
        cap, sig = _sig(seq, origin, cap_ms)
        with cond:
            now_box[0] = cap
            engine.latest_frame = Frame(seq=seq, captured=cap, arrived=cap, pixels=pixels)
            engine.signal = sig
            writer.tick(sig, 1, Tuning(), lambda: False)
            cond.notify_all()

    worker = threading.Thread(target=ep.observe, args=(engine, NS(viewport=viewport, prompt_viewport=lambda p: p)), daemon=True)
    worker.start()
    try:
        with cond:
            ep.short.publish(1, None, captured_ms=50)
            writer.pending = (1, Drive(view='pan', keys=['w'], travel=True))
            writer.pending_source = (1, False)
        push_sig(1, 50, img1)
        _wait_locked(cond, lambda: ep.latest is not None and ep.latest.sample.frame == 1)

        push_sig(2, 110, img2)
        assert f2_in.wait(2.0)
        with cond:
            now_box[0] = 200.140
            writer.release()  # invalidates epoch1 and emits 'w' release via end_hold -> ep.record
        f2_go.set()
        _wait_locked(cond, lambda: ep.stale >= 1)

        with cond:
            writer.control_epoch = threading.Event()
            now_box[0] = 200.200
            ep.record(200, 1, 'w', True, 0, 0, None, origin='keys')

        push_sig(3, 250, img3)
        _wait_locked(cond, lambda: ep.latest is not None and ep.latest.sample.frame == 3)
        with cond:
            now_box[0] = 200.270
            ep.record(270, 1, 'w', False, 0, 0, None, origin='keys')
    finally:
        f2_go.set()
        with cond:
            cancel.set()
            cond.notify_all()
        worker.join(timeout=3.0)
        assert not worker.is_alive()

    ep.close_trace(reason='normal')
    frames = {r['frame']: r for r in _read_jsonl(rec.dir / 'frames.jsonl')}
    edges = _read_jsonl(rec.dir / 'inputs.jsonl')

    assert frames[1]['stale_epoch'] is False and frames[1]['published_ms'] == 60 and frames[1]['publish_seq'] is not None
    assert frames[2]['stale_epoch'] is True and frames[2]['ready_ms'] == 160
    assert frames[2]['published_ms'] is None and frames[2]['publish_seq'] is None
    assert frames[3]['stale_epoch'] is False and frames[3]['published_ms'] == 260 and frames[3]['publish_seq'] is not None

    assert edges[0]['episode_state'] == 'none' and edges[0]['episode_frame'] is None
    assert edges[1]['episode_state'] == 'stale_epoch' and edges[1]['episode_frame'] == 1
    assert edges[1]['episode_publish_seq'] == frames[1]['publish_seq']
    assert edges[2]['episode_state'] == 'stale_epoch' and edges[2]['episode_frame'] == 1
    assert edges[3]['episode_state'] == 'stale_epoch' and edges[3]['episode_frame'] == 1  # tick(f3) before f3 publish
    assert edges[4]['episode_state'] == 'current' and edges[4]['episode_frame'] == 3
    assert edges[4]['episode_publish_seq'] == frames[3]['publish_seq']

    # Direct offline sample() + record() must never fabricate ready_ms, published_ms, publish_seq, or episode_frame.
    offline_ep = Episode((160, 90), None, (), frozenset(), controls)
    off_rec = EpisodeFrameTraceRecorder(tmp_path / 'offline', label='direct', viewport=(160, 90))
    offline_ep.attach_trace(off_rec)
    offline_ep.sample(5, 500, _blank_frame(5), 1)
    offline_ep.record(510, 1, 'w', True, 0, 0, None, origin='keys')
    offline_ep.close_trace(reason='normal')
    off_f = _read_jsonl(off_rec.dir / 'frames.jsonl')[0]
    off_e = _read_jsonl(off_rec.dir / 'inputs.jsonl')[0]
    assert off_f['ready_ms'] is None and off_f['published_ms'] is None and off_f['publish_seq'] is None
    assert off_e['episode_frame'] is None and off_e['episode_publish_seq'] is None and off_e['episode_state'] == 'none'


def test_queue_drop_preserves_true_publish_linkage_without_fabricating_older_frame(tmp_path, monkeypatch):
    """Dropping only f3 in a queue_size=1 trace recorder preserves exact f3 linkage and f4.dropped_before == 1."""
    controls, origin, now_box = ['w'], 300.0, [300.050]
    writer, _ = _make_live_writer(controls, origin, now_box)
    ep = Episode((160, 90), None, (), frozenset(), controls)
    writer.short = ep.short
    rec = EpisodeFrameTraceRecorder(tmp_path, label='drop', viewport=(160, 90), queue_size=1)
    ep.attach_trace(rec)

    f1_writing, release_f1 = threading.Event(), threading.Event()
    orig_write = rec._write_sample

    def blocked_write_sample(item):
        if item.frame == 1:
            f1_writing.set()
            assert release_f1.wait(3.0)
        return orig_write(item)

    monkeypatch.setattr(rec, '_write_sample', blocked_write_sample)
    cond, cancel = threading.Condition(), threading.Event()
    engine = NS(condition=cond, cancel=cancel, origin=origin, latest_frame=None, signal=None, scheduler=writer)

    def push_only(seq: int, cap_ms: int):
        cap, sig = _sig(seq, origin, cap_ms)
        now_box[0] = cap
        with cond:
            engine.latest_frame = Frame(seq=seq, captured=cap, arrived=cap, pixels=_blank_frame(seq))
            engine.signal = sig
            cond.notify_all()

    worker = threading.Thread(target=ep.observe, args=(engine, NS(viewport=lambda p: p, prompt_viewport=lambda p: p)), daemon=True)
    worker.start()
    try:
        push_only(1, 50)
        assert f1_writing.wait(2.0)  # f1 popped and paused in writer; queue is now empty (0/1)
        push_only(2, 100)
        _wait_until(lambda: rec.stats()['counts']['samples_received'] == 2)  # f2 enqueued; queue is full (1/1)
        push_only(3, 150)  # published under engine.condition, then deterministically rejected by full queue_size=1
        _wait_until(lambda: rec.stats()['counts']['samples_received'] == 3)
        mid = rec.stats()['counts']
        assert mid['dropped_samples'] == 1 and mid['dropped_edges'] == 0
        release_f1.set()
        _wait_until(lambda: rec.stats()['counts']['frames_written'] == 2)  # f1 and f2 written; queue drained
        with cond:
            now_box[0] = origin + 0.160
            ep.record(160, 1, 'w', True, 0, 0, None, origin='keys')
        _wait_until(lambda: rec.stats()['counts']['edges_written'] == 1)  # edge popped & written before f4 arrives
        push_only(4, 210)
        _wait_until(lambda: rec.stats()['counts']['frames_written'] == 3)
    finally:
        release_f1.set()
        with cond:
            cancel.set()
            cond.notify_all()
        worker.join(timeout=3.0)
        assert not worker.is_alive()

    meta = ep.close_trace(reason='normal')
    assert meta['status'] == 'closed' and meta['counts']['dropped_samples'] == 1 and meta['counts']['dropped_edges'] == 0
    frames = {r['frame']: r for r in _read_jsonl(rec.dir / 'frames.jsonl')}
    edges = _read_jsonl(rec.dir / 'inputs.jsonl')
    assert sorted(frames) == [1, 2, 4] and len(edges) == 1
    assert frames[1]['dropped_before'] == 0 and frames[2]['dropped_before'] == 0 and frames[4]['dropped_before'] == 1
    assert (frames[1]['publish_seq'], frames[2]['publish_seq'], frames[4]['publish_seq']) == (1, 2, 5)
    edge = edges[0]
    assert edge['episode_frame'] == 3 and edge['episode_publish_seq'] == 3 and edge['order_seq'] == 4
    assert edge['episode_state'] == 'current'


def test_trace_toggle_preserves_identical_action_sequence_and_zero_overhead_when_off(tmp_path, monkeypatch):
    """Enabling frame_trace produces identical actions/opportunities and leaves trace state untouched when disabled."""
    controls, origin = ['w', 'mouse_right'], 500.0
    guard = GuardPlan(control='mouse_right', hold_ms=120, earliest_ms=220, latest_ms=60, interrupt=True)
    proposal = TimingProposal(
        evidence=ImpactEvidence(
            key='a' * 32, before=0.90, after=0.70, reaction_ms=90,
            response=ResponseWindow(control='mouse_right', companion=None, hold_ms=120, earliest_ms=220, latest_ms=60),
        ),
        finding='no_press', anchor_frame=2, observed_horizon_ms=240,
        target_lead_ms=140, after_anchor_ms=100, next_test='first_trial',
    )

    def run_once(enable_trace: bool):
        now_box = [origin]
        writer, raw_edges = _make_live_writer(controls, origin, now_box)
        monkeypatch.setattr(recording_mod, 'perf_counter', writer.clock)
        ep = Episode((160, 90), None, (), frozenset(), controls)
        writer.short = ep.short
        ep.clock.proposals[proposal.evidence.key] = proposal
        ep.clock.observe = lambda seq, ms, *a, **kw: (
            Forecast(None, seq, ms, ms + 240, 0.94, 1.0, False, source='impact', subject=1,
                     impact_key=proposal.evidence.key) if seq == 2 else None
        )
        rec = EpisodeFrameTraceRecorder(tmp_path / 'on', label='cmp', viewport=(160, 90)) if enable_trace else None
        if rec is not None:
            ep.attach_trace(rec)
        cond, cancel = threading.Condition(), threading.Event()
        engine = NS(condition=cond, cancel=cancel, origin=origin, latest_frame=None, signal=None, scheduler=writer)
        worker = threading.Thread(target=ep.observe, args=(engine, NS(viewport=lambda p: p, prompt_viewport=lambda p: p)), daemon=True)
        worker.start()
        try:
            with cond:
                ep.short.publish(1, None, guard=guard, captured_ms=0)
                writer.pending, writer.pending_source = (1, Drive(view='pan', keys=['w'], travel=True)), (1, True)
            for seq, ms in [(1, 0), (2, 50), (3, 110), (4, 170), (5, 230), (6, 290), (7, 350), (8, 410)]:
                cap, sig = _sig(seq, origin, ms)
                with cond:
                    now_box[0] = cap
                    engine.latest_frame, engine.signal = Frame(seq=seq, captured=cap, arrived=cap, pixels=_blank_frame(seq)), sig
                    writer.tick(sig, 1, Tuning(), lambda: False)
                    cond.notify_all()
                _wait_locked(cond, lambda s=seq: ep.latest is not None and ep.latest.sample.frame >= s)
        finally:
            with cond:
                cancel.set()
                cond.notify_all()
            worker.join(timeout=3.0)
            assert not worker.is_alive()
        trace_edges = None
        if rec is not None:
            ep.close_trace(reason='normal')
            trace_edges = _read_jsonl(rec.dir / 'inputs.jsonl')
        norm = [(e.ms, e.policy, e.key, e.down, e.dx, e.dy, e.prediction_frame, e.origin) for e in ep.edges]
        return norm, raw_edges, ep, trace_edges

    off_edges, off_raw, off_ep, _ = run_once(False)
    on_edges, on_raw, _, on_jsonl = run_once(True)

    assert off_edges == on_edges and off_raw == on_raw
    assert any(e[2] == 'mouse_right' and e[3] is True for e in on_edges)
    assert off_ep._trace_order_seq == 0 and off_ep._trace_published_frame is None and off_ep._trace_writer is None
    guard_press = next(r for r in on_jsonl if r['key'] == 'mouse_right' and r['down'] is True)
    assert guard_press['prediction_frame'] == 2 and guard_press['episode_state'] == 'current' and guard_press['episode_frame'] >= 2
