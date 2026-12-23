"""Deterministic tests separating ready_ms from published_ms and proving same-ms interleaving."""
from __future__ import annotations

import threading
from types import SimpleNamespace as NS

from src.computer_use.fast_actor.learning.frame_trace import EpisodeFrameTraceRecorder
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.drive import Drive
from src.computer_use.realtime.drive_dispatch import apply_controls
from src.computer_use.realtime.policy import Tuning
from tests.test_computer_use_frame_trace_ordering import (
    _blank_frame, _make_live_writer, _read_jsonl, _sig, _wait_until,
)


def test_ready_ms_vs_published_ms_split_and_same_ms_interleaving_with_blocked_enqueue(tmp_path, monkeypatch):
    """Distinguish ready_ms (177) from published_ms (184), interleave same-ms apply_controls, and stall enqueue off-lock."""
    controls, origin, now_box = ['w'], 400.0, [400.100]
    writer, raw_edges = _make_live_writer(controls, origin, now_box)
    ep = Episode((160, 90), None, (), frozenset(), controls)
    writer.short = ep.short
    rec = EpisodeFrameTraceRecorder(tmp_path, label='ready_pub', viewport=(160, 90))
    ep.attach_trace(rec)

    cond, cancel = threading.Condition(), threading.Event()
    engine = NS(condition=cond, cancel=cancel, origin=origin, latest_frame=None, signal=None, scheduler=writer)
    img1, img2 = _blank_frame(1), _blank_frame(2)

    f2_in_prompt = threading.Event()
    f2_allow_prompt_return = threading.Event()
    f2_prompt_returned = threading.Event()
    f2_ready_read = threading.Event()
    f2_enqueue_blocked = threading.Event()
    f2_allow_enqueue = threading.Event()
    worker_holder: list[threading.Thread] = []

    def sim_clock() -> float:
        t = now_box[0]
        if (worker_holder and threading.current_thread() is worker_holder[0]
                and f2_prompt_returned.is_set() and not f2_ready_read.is_set()):
            f2_ready_read.set()
        return t

    writer.clock = sim_clock

    def viewport(px):
        if px is img1:
            now_box[0] = origin + 0.110
        return px

    orig_prompt_observe = ep.prompts.observe

    def gated_prompt_observe(image, watch, sample, epoch):
        if sample.frame == 2:
            f2_in_prompt.set()
            assert f2_allow_prompt_return.wait(3.0)
            now_box[0] = origin + 0.177
            f2_prompt_returned.set()
        return orig_prompt_observe(image, watch, sample, epoch)

    monkeypatch.setattr(ep.prompts, 'observe', gated_prompt_observe)

    orig_enqueue_sample = rec.enqueue_sample

    def gated_enqueue_sample(state, **kw):
        if state.sample.frame == 2:
            f2_enqueue_blocked.set()
            assert f2_allow_enqueue.wait(3.0)
        return orig_enqueue_sample(state, **kw)

    monkeypatch.setattr(rec, 'enqueue_sample', gated_enqueue_sample)

    drive = Drive(view='pan', keys=[])
    worker = threading.Thread(
        target=ep.observe,
        args=(engine, NS(viewport=viewport, prompt_viewport=lambda p: p)),
        daemon=True,
    )
    worker_holder.append(worker)
    worker.start()
    try:
        # f1: captured at 100ms, ready and published at 110ms (publish_seq=1).
        cap1, sig1 = _sig(1, origin, 100)
        with cond:
            ep.short.publish(1, None, captured_ms=100)
            writer.pending = (1, drive)
            writer.pending_source = (1, False)
            engine.latest_frame = Frame(seq=1, captured=cap1, arrived=cap1, pixels=img1)
            engine.signal = sig1
            writer.tick(sig1, 1, Tuning(), lambda: False)
            cond.notify_all()
        _wait_until(lambda: rec.stats()['counts']['frames_written'] == 1)

        # f2: captured at 160ms; pause off-lock inside prompts.observe, then hold cond while f2 records ready_ms=177.
        cap2, sig2 = _sig(2, origin, 160)
        with cond:
            now_box[0] = cap2
            engine.latest_frame = Frame(seq=2, captured=cap2, arrived=cap2, pixels=img2)
            engine.signal = sig2
            cond.notify_all()
        assert f2_in_prompt.wait(2.0)

        with cond:
            f2_allow_prompt_return.set()
            assert f2_ready_read.wait(2.0)  # f2 has computed ready_ms=177 and is now waiting to enter cond
            now_box[0] = origin + 0.184
            assert apply_controls(writer, ['w'], drive, None, now_box[0], sig2, lambda: False)

        # Lock released -> f2 enters cond and publishes at 184ms (publish_seq=3), then blocks off-lock before enqueue.
        assert f2_enqueue_blocked.wait(2.0)
        with cond:
            now_box[0] = origin + 0.184
            assert apply_controls(writer, [], drive, None, now_box[0], sig2, lambda: False)
            assert apply_controls(writer, ['w'], drive, None, now_box[0], sig2, lambda: False)
            now_box[0] = origin + 0.185
            writer.release()

        f2_allow_enqueue.set()
        _wait_until(lambda: rec.stats()['counts']['frames_written'] == 2 and rec.stats()['counts']['edges_written'] == 4)
    finally:
        f2_allow_prompt_return.set()
        f2_allow_enqueue.set()
        with cond:
            cancel.set()
            cond.notify_all()
        worker.join(timeout=3.0)
        assert not worker.is_alive()
        meta = ep.close_trace(reason='normal')

    assert meta['status'] == 'closed' and meta['counts']['dropped_samples'] == 0 and meta['counts']['dropped_edges'] == 0
    assert raw_edges == [('w', True), ('w', False), ('w', True), ('w', False)]

    frames = {r['frame']: r for r in _read_jsonl(rec.dir / 'frames.jsonl')}
    edges = _read_jsonl(rec.dir / 'inputs.jsonl')
    assert sorted(frames) == [1, 2] and len(edges) == 4

    assert frames[1]['ms'] == 100 and frames[1]['ready_ms'] == 110 and frames[1]['published_ms'] == 110
    assert frames[1]['publish_seq'] == 1 and frames[1]['stale_epoch'] is False

    assert frames[2]['ms'] == 160 and frames[2]['ready_ms'] == 177 and frames[2]['published_ms'] == 184
    assert frames[2]['ready_ms'] < frames[2]['published_ms']
    assert frames[2]['publish_seq'] == 3 and frames[2]['stale_epoch'] is False

    expected_edges = [
        (184, 'w', True, 2, 1, 1, 'current'),
        (184, 'w', False, 4, 2, 3, 'current'),
        (184, 'w', True, 5, 2, 3, 'current'),
        (185, 'w', False, 6, 2, 3, 'stale_epoch'),
    ]
    actual_edges = [
        (e['ms'], e['key'], e['down'], e['order_seq'], e['episode_frame'], e['episode_publish_seq'], e['episode_state'])
        for e in edges
    ]
    assert actual_edges == expected_edges
