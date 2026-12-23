"""Deterministic tests for order-invariant frame/edge ms bounds in EpisodeFrameTraceRecorder meta and player_interference."""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.frame_trace import EpisodeFrameTraceRecorder
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.drive import Drive
from src.computer_use.realtime.drive_dispatch import apply_controls
from src.computer_use.realtime.player_evidence import PlayerTimeline
from src.computer_use.realtime.policy import Tuning
from tests.test_computer_use_frame_trace_ordering import (
    _blank_frame, _make_live_writer, _read_jsonl, _sig, _wait_until,
)


def _player_timeline(events: list[dict], *, stamp: int = 200) -> PlayerTimeline:
    tl = PlayerTimeline({'w'})
    tl.sample({'available': True, 'truncated': False, 'events': events}, stamp=stamp)
    return tl


def _player_ev(key: str, at_ms: int, down: bool) -> dict:
    return {'control': key, 'at_ms': at_ms, 'down': down, 'source': 'player'}


@pytest.mark.parametrize('order', ['abxy', 'axyb', 'xaby', 'xyab'])
def test_meta_ms_bounds_and_player_interference_are_invariant_to_frame_edge_enqueue_order(tmp_path, order: str):
    """Frames (100, 160) and edges (184, 185) yield identical [100, 185] bounds and player window across all enqueue orders."""
    ep = Episode((160, 90), None, (), frozenset(), ['w'])
    rec = EpisodeFrameTraceRecorder(tmp_path / order, label=order, viewport=(160, 90))
    ep.attach_trace(rec)
    ep.player_trace = _player_timeline([
        _player_ev('w', 120, True), _player_ev('w', 130, False),
        _player_ev('w', 180, True), _player_ev('w', 182, False),
    ], stamp=200)

    for step in order:
        if step == 'a':
            ep.sample(1, 100, _blank_frame(1), 1)
        elif step == 'b':
            ep.sample(2, 160, _blank_frame(2), 1)
        elif step == 'x':
            ep.record(184, 1, 'w', True, 0, 0, None, origin='keys')
        elif step == 'y':
            ep.record(185, 1, 'w', False, 0, 0, None, origin='keys')

    stats = ep.close_trace(reason='normal')
    meta = json.loads((rec.dir / 'meta.json').read_text(encoding='utf-8'))
    frames = _read_jsonl(rec.dir / 'frames.jsonl')
    edges = _read_jsonl(rec.dir / 'inputs.jsonl')

    assert stats['status'] == 'closed' and meta['status'] == 'closed'
    assert stats['counts']['dropped_samples'] == 0 and stats['counts']['dropped_edges'] == 0
    assert stats['counts']['frames_written'] == 2 and stats['counts']['edges_written'] == 2
    assert stats['last_frame'] == 2 and stats['last_ms'] == 185
    assert meta['last_frame'] == 2 and meta['last_ms'] == 185
    assert [f['ms'] for f in frames] == [100, 160]
    assert [e['ms'] for e in edges] == [184, 185]

    pi = meta['player_interference']
    assert pi['from_ms'] == 100 and pi['frame_ms'] == 185 and pi['through_ms'] == 185
    assert pi['incomplete'] is False and pi['interfering'] is True
    assert [(a['at_ms'], a['duration_ms'], a['control']) for a in pi['actions']] == [(120, 10, 'w'), (180, 2, 'w')]


def test_real_async_interleaving_with_late_frame_enqueue_retains_tail_player_interference(tmp_path, monkeypatch):
    """Real Episode.observe + apply_controls + blocked f2 enqueue keeps meta last_ms=185 and player 180..182."""
    controls, origin, now_box = ['w'], 400.0, [400.100]
    writer, _ = _make_live_writer(controls, origin, now_box)
    ep = Episode((160, 90), None, (), frozenset(), controls)
    writer.short = ep.short
    rec = EpisodeFrameTraceRecorder(tmp_path, label='async_late', viewport=(160, 90))
    ep.attach_trace(rec)
    ep.player_trace = _player_timeline([_player_ev('w', 180, True), _player_ev('w', 182, False)], stamp=200)

    cond, cancel = threading.Condition(), threading.Event()
    engine = NS(condition=cond, cancel=cancel, origin=origin, latest_frame=None, signal=None, scheduler=writer)
    img1, img2 = _blank_frame(1), _blank_frame(2)
    f2_in_prompt, f2_allow_prompt = threading.Event(), threading.Event()
    f2_prompt_done, f2_ready_read = threading.Event(), threading.Event()
    f2_enq_blocked, f2_allow_enq = threading.Event(), threading.Event()
    worker_holder: list[threading.Thread] = []

    def sim_clock() -> float:
        t = now_box[0]
        if (worker_holder and threading.current_thread() is worker_holder[0]
                and f2_prompt_done.is_set() and not f2_ready_read.is_set()):
            f2_ready_read.set()
        return t

    writer.clock = sim_clock
    orig_prompt = ep.prompts.observe
    orig_enqueue = rec.enqueue_sample

    def gated_prompt(image, watch, sample, epoch):
        if sample.frame == 2:
            f2_in_prompt.set()
            assert f2_allow_prompt.wait(3.0)
            now_box[0] = origin + 0.177
            f2_prompt_done.set()
        return orig_prompt(image, watch, sample, epoch)

    def gated_enqueue(state, **kw):
        if state.sample.frame == 2:
            f2_enq_blocked.set()
            assert f2_allow_enq.wait(3.0)
        return orig_enqueue(state, **kw)

    monkeypatch.setattr(ep.prompts, 'observe', gated_prompt)
    monkeypatch.setattr(rec, 'enqueue_sample', gated_enqueue)

    drive = Drive(view='pan', keys=[])
    worker = threading.Thread(
        target=ep.observe,
        args=(engine, NS(viewport=lambda p: (now_box.__setitem__(0, origin + 0.110) if p is img1 else None, p)[1],
                         prompt_viewport=lambda p: p)),
        daemon=True,
    )
    worker_holder.append(worker)
    worker.start()
    try:
        cap1, sig1 = _sig(1, origin, 100)
        with cond:
            ep.short.publish(1, None, captured_ms=100)
            writer.pending, writer.pending_source = (1, drive), (1, False)
            engine.latest_frame, engine.signal = Frame(seq=1, captured=cap1, arrived=cap1, pixels=img1), sig1
            writer.tick(sig1, 1, Tuning(), lambda: False)
            cond.notify_all()
        _wait_until(lambda: rec.stats()['counts']['frames_written'] == 1)

        cap2, sig2 = _sig(2, origin, 160)
        with cond:
            now_box[0] = cap2
            engine.latest_frame, engine.signal = Frame(seq=2, captured=cap2, arrived=cap2, pixels=img2), sig2
            cond.notify_all()
        assert f2_in_prompt.wait(2.0)

        with cond:
            f2_allow_prompt.set()
            assert f2_ready_read.wait(2.0)
            now_box[0] = origin + 0.184
            assert apply_controls(writer, ['w'], drive, None, now_box[0], sig2, lambda: False)

        assert f2_enq_blocked.wait(2.0)
        with cond:
            now_box[0] = origin + 0.184
            assert apply_controls(writer, [], drive, None, now_box[0], sig2, lambda: False)
            assert apply_controls(writer, ['w'], drive, None, now_box[0], sig2, lambda: False)
            now_box[0] = origin + 0.185
            writer.release()

        f2_allow_enq.set()
        _wait_until(lambda: rec.stats()['counts']['frames_written'] == 2 and rec.stats()['counts']['edges_written'] == 4)
    finally:
        f2_allow_prompt.set()
        f2_allow_enq.set()
        with cond:
            cancel.set()
            cond.notify_all()
        worker.join(timeout=3.0)
        assert not worker.is_alive()
        stats = ep.close_trace(reason='normal')

    meta = json.loads((rec.dir / 'meta.json').read_text(encoding='utf-8'))
    assert stats['status'] == 'closed' and stats['last_ms'] == 185 and meta['last_ms'] == 185
    assert stats['last_frame'] == 2 and meta['last_frame'] == 2
    assert stats['counts']['dropped_samples'] == 0 and stats['counts']['dropped_edges'] == 0
    pi = meta['player_interference']
    assert pi['from_ms'] == 100 and pi['frame_ms'] == 185 and pi['through_ms'] == 185 and pi['interfering'] is True
    assert [(a['at_ms'], a['duration_ms'], a['control']) for a in pi['actions']] == [(180, 2, 'w')]
    assert [f['ms'] for f in _read_jsonl(rec.dir / 'frames.jsonl')] == [100, 160]
    assert [e['ms'] for e in _read_jsonl(rec.dir / 'inputs.jsonl')] == [184, 184, 184, 185]


def test_meta_bounds_preserve_no_interference_lagging_zero_ms_empty_unidirectional_and_dropped(tmp_path, monkeypatch):
    """Preserve no-interference, lagging timeline, 0ms lower bound, empty/frames-only/edges-only, and drop exclusion."""
    # 1) No interference + 2) Lagging timeline when late frame (160) arrives after edge (185).
    for name, stamp, expect_lag in [('clean', 200, False), ('lagging', 170, True)]:
        ep = Episode((160, 90), None, (), frozenset(), ['w'])
        rec = EpisodeFrameTraceRecorder(tmp_path / name, label=name, viewport=(160, 90))
        ep.attach_trace(rec)
        ep.player_trace = _player_timeline([], stamp=stamp)
        ep.sample(1, 100, _blank_frame(1), 1)
        ep.record(185, 1, 'w', True, 0, 0, None, origin='keys')
        ep.sample(2, 160, _blank_frame(2), 1)
        ep.close_trace(reason='normal')
        meta = json.loads((rec.dir / 'meta.json').read_text(encoding='utf-8'))
        pi = meta['player_interference']
        assert meta['last_ms'] == 185 and pi['from_ms'] == 100 and pi['frame_ms'] == 185
        assert pi['incomplete'] is expect_lag and pi['interfering'] is expect_lag
        if expect_lag:
            assert pi['lagging'] is True and pi['through_ms'] == 170
        else:
            assert pi['actions'] == []

    # 3) 0ms frame arriving AFTER a 50ms edge sets _first_ms=0 without regressing _last_ms=50.
    ep0 = Episode((160, 90), None, (), frozenset(), ['w'])
    rec0 = EpisodeFrameTraceRecorder(tmp_path / 'zero', label='zero', viewport=(160, 90))
    ep0.attach_trace(rec0)
    ep0.player_trace = _player_timeline([_player_ev('w', 5, True), _player_ev('w', 15, False)], stamp=100)
    ep0.record(50, 1, 'w', True, 0, 0, None, origin='keys')
    ep0.sample(1, 0, _blank_frame(1), 1)
    st0 = ep0.close_trace(reason='normal')
    meta0 = json.loads((rec0.dir / 'meta.json').read_text(encoding='utf-8'))
    assert st0['last_ms'] == 50 and meta0['last_ms'] == 50 and meta0['last_frame'] == 1
    assert meta0['player_interference']['from_ms'] == 0 and meta0['player_interference']['frame_ms'] == 50
    assert [(a['at_ms'], a['duration_ms']) for a in meta0['player_interference']['actions']] == [(5, 10)]

    # 4) Empty, frames-only, and edges-only preserve original None/bounds semantics.
    for kind in ('empty', 'frames_only', 'edges_only'):
        epk = Episode((160, 90), None, (), frozenset(), ['w'])
        reck = EpisodeFrameTraceRecorder(tmp_path / kind, label=kind, viewport=(160, 90))
        epk.attach_trace(reck)
        epk.player_trace = _player_timeline([], stamp=300)
        if kind == 'frames_only':
            epk.sample(1, 100, _blank_frame(1), 1)
            epk.sample(2, 160, _blank_frame(2), 1)
        elif kind == 'edges_only':
            epk.record(184, 1, 'w', True, 0, 0, None, origin='keys')
            epk.record(185, 1, 'w', False, 0, 0, None, origin='keys')
        stk = epk.close_trace(reason='normal')
        metak = json.loads((reck.dir / 'meta.json').read_text(encoding='utf-8'))
        if kind == 'empty':
            assert stk['last_ms'] is None and stk['last_frame'] is None and 'player_interference' not in metak
        elif kind == 'frames_only':
            assert stk['last_ms'] == 160 and stk['last_frame'] == 2
            assert metak['player_interference']['from_ms'] == 100 and metak['player_interference']['frame_ms'] == 160
        else:
            assert stk['last_ms'] == 185 and stk['last_frame'] is None
            assert metak['player_interference']['from_ms'] == 184 and metak['player_interference']['frame_ms'] == 185

    # 5) Dropped sample (f3 at 500ms rejected by queue_size=1) must NOT extend recorded ms bounds beyond 160ms.
    epd = Episode((160, 90), None, (), frozenset(), ['w'])
    recd = EpisodeFrameTraceRecorder(tmp_path / 'drop', label='drop', viewport=(160, 90), queue_size=1)
    epd.attach_trace(recd)
    f1_writing, release_f1 = threading.Event(), threading.Event()
    orig_ws = recd._write_sample
    monkeypatch.setattr(
        recd, '_write_sample',
        lambda item: ((f1_writing.set(), release_f1.wait(3.0)) if item.frame == 1 else None, orig_ws(item))[1],
    )
    try:
        epd.sample(1, 100, _blank_frame(1), 1)
        assert f1_writing.wait(2.0)
        epd.sample(2, 160, _blank_frame(2), 1)
        epd.sample(3, 500, _blank_frame(3), 1)  # dropped because queue_size=1 is occupied by f2
    finally:
        release_f1.set()
    std = epd.close_trace(reason='normal')
    metad = json.loads((recd.dir / 'meta.json').read_text(encoding='utf-8'))
    assert std['counts']['dropped_samples'] == 1 and std['last_ms'] == 160 and std['last_frame'] == 2
    assert metad['last_ms'] == 160 and metad['last_frame'] == 2
