"""Headless offline regressions for lock-bounded rollover, delayed flush ENOSPC, timeout reconciliation, and action distinction."""
from __future__ import annotations

import errno
import io
import json
from pathlib import Path
import threading
from time import perf_counter, sleep

import cv2
import numpy as np
import pytest

from src.computer_use.fast_actor.learning.frame_trace import EpisodeFrameTraceRecorder
from src.computer_use.fast_actor.learning.frame_trace_storage import is_owned_closed_trace_dir
from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.drive_contracts import Drive
from src.computer_use.realtime.pan_path import PanStep


def _jpeg(seed: int) -> bytes:
    ok, buf = cv2.imencode('.jpg', np.full((36, 64, 3), [seed % 256, (seed * 7) % 256, 32], dtype=np.uint8))
    assert ok
    return buf.tobytes()


def _wait_until(pred, timeout: float = 4.0) -> None:
    deadline = perf_counter() + timeout
    while perf_counter() < deadline:
        if pred():
            return
        sleep(0.005)
    raise AssertionError('Condition not met before timeout.')


def _meta(rec: EpisodeFrameTraceRecorder) -> dict:
    deadline = perf_counter() + 0.3
    while True:
        try:
            return json.loads((rec.dir / 'meta.json').read_bytes().decode('utf-8'))
        except (PermissionError, FileNotFoundError):
            if perf_counter() >= deadline:
                raise
            sleep(0.002)


def _disk_decisions(rec: EpisodeFrameTraceRecorder) -> dict:
    segs = sorted(rec.dir.glob('decisions*.jsonl'))
    jpgs = sorted((rec.dir / 'decision_images').glob('*.jpg'))
    valid, broken = [], 0
    for p in segs:
        for line in p.read_bytes().splitlines():
            try:
                valid.append(json.loads(line))
            except (UnicodeError, ValueError):
                broken += 1
    return {
        'segments': len(segs), 'segment_names': [p.name for p in segs],
        'jpgs': len(jpgs), 'valid_rows': valid, 'broken_rows': broken,
        'bytes': sum(p.stat().st_size for p in segs),
    }


def _enqueue(rec: EpisodeFrameTraceRecorder, i: int, *, drive=None, state=None) -> bool:
    return rec.enqueue_decision(
        frame_seq=i * 57, at_ms=i * 2200, decided_ms=i * 2200 + 400, policy=i,
        disposition='queued_pending', jpeg_bytes=_jpeg(i),
        decision_kind='drive', summary=f'step {i}', raw_drive=drive, state=state,
    )


def test_reader_lock_keeps_segments_bounded_recovers_after_unlock_and_publishes_valid_rollover_meta(tmp_path):
    # 1) Persistent real read handle on decisions.jsonl: 24 rows with max_decisions=2, max_segments=2 -> strictly 2 segments!
    rec = EpisodeFrameTraceRecorder(tmp_path / 'persist_lock', max_decisions=2, max_segments=2)
    foreign = rec.dir / 'foreign_note.txt'
    foreign.write_text('keep me', encoding='utf-8')
    with (rec.dir / 'decisions.jsonl').open('rb') as reader:
        for i in range(1, 25):
            assert _enqueue(rec, i)
        rec.close(timeout_sec=5.0)
        assert len(reader.read()) > 0
    disk = _disk_decisions(rec)
    meta = _meta(rec)
    assert disk['segments'] == 2 and len(meta['decisions']['segments']) == 2
    assert len(disk['valid_rows']) == 4 and disk['broken_rows'] == 0
    assert sorted(r['index'] for r in disk['valid_rows']) == [1, 2, 23, 24]
    meta_rows = [
        json.loads(line)
        for seg in meta['decisions']['segments']
        for line in (rec.dir / seg['file']).read_bytes().splitlines()
    ]
    assert [r['index'] for r in meta_rows] == [1, 2, 23, 24]
    assert meta['decisions']['written'] == 24 and meta['decisions']['retained_rows'] == 4
    assert meta['decisions']['evicted_rows'] == 20
    assert meta['decisions']['missing_reasons']['evicted_rows_reader_lock_fallback'] == 20
    assert meta['counts']['prune_errors'] == 10
    assert foreign.read_text(encoding='utf-8') == 'keep me'

    # 2) Temporary lock released mid-run -> recovers normal contiguous second-half rolling!
    rec_temp = EpisodeFrameTraceRecorder(tmp_path / 'temp_lock', max_decisions=2, max_segments=2)
    fp = (rec_temp.dir / 'decisions.jsonl').open('rb')
    try:
        for i in range(1, 7):
            assert _enqueue(rec_temp, i)
        _wait_until(lambda: rec_temp.stats()['counts']['decisions_written'] == 6)
        assert _disk_decisions(rec_temp)['segments'] == 2
    finally:
        fp.close()
    for i in range(7, 11):
        assert _enqueue(rec_temp, i)
    assert rec_temp.close(timeout_sec=5.0)['status'] == 'closed'
    tdisk = _disk_decisions(rec_temp)
    tmeta = _meta(rec_temp)
    assert tdisk['segments'] == 2 and not (rec_temp.dir / 'decisions.jsonl').exists()
    assert [r['index'] for r in tdisk['valid_rows']] == [7, 8, 9, 10]
    assert tmeta['decisions']['retained_rows'] == 4 and tmeta['decisions']['evicted_rows'] == 6

    # 3) ALL segments locked (decisions.jsonl & decisions.0002.jsonl) -> refuses 3rd segment, rolls back JPEG, recovers after unlock!
    rec_all = EpisodeFrameTraceRecorder(tmp_path / 'all_locked', max_decisions=2, max_segments=2)
    for i in range(1, 5):
        assert _enqueue(rec_all, i)
    _wait_until(lambda: rec_all.stats()['counts']['decisions_written'] == 4)
    h1 = (rec_all.dir / 'decisions.jsonl').open('rb')
    h2 = (rec_all.dir / 'decisions.0002.jsonl').open('rb')
    try:
        assert _enqueue(rec_all, 5)
        _wait_until(lambda: rec_all.stats()['counts']['blocked_decisions_locked_segments'] == 1)
        assert _disk_decisions(rec_all)['segments'] == 2
        assert _disk_decisions(rec_all)['jpgs'] == 2
        assert rec_all.stats()['counts']['decisions_written'] == 4
    finally:
        h1.close()
    try:
        assert _enqueue(rec_all, 6)
        _wait_until(lambda: rec_all.stats()['counts']['decisions_written'] == 5)
    finally:
        h2.close()
    astats = rec_all.close(timeout_sec=5.0)
    ameta = _meta(rec_all)
    assert astats['status'] == 'error' and ameta['decisions']['missing_reasons']['blocked_by_locked_segments'] == 1
    assert _disk_decisions(rec_all)['segments'] == 2
    assert any(r['frame'] == 6 * 57 for r in _disk_decisions(rec_all)['valid_rows'])

    # 4) Rolling visibility with long meta_flush_interval_sec=60s -> published meta never points to deleted segments!
    rec_vis = EpisodeFrameTraceRecorder(tmp_path / 'vis', max_decisions=2, max_segments=2, meta_flush_interval_sec=60.0)
    assert _enqueue(rec_vis, 1)
    _wait_until(lambda: _meta(rec_vis)['decisions']['written'] == 1)
    for i in range(2, 8):
        assert _enqueue(rec_vis, i)
    _wait_until(lambda: rec_vis.stats()['counts']['decisions_written'] == 7)
    live_mid = _meta(rec_vis)
    assert [s['file'] for s in live_mid['decisions']['segments'] if not (rec_vis.dir / s['file']).exists()] == []
    _wait_until(lambda: _meta(rec_vis)['decisions']['written'] == 7)
    live = _meta(rec_vis)
    assert [s['file'] for s in live['decisions']['segments'] if not (rec_vis.dir / s['file']).exists()] == []
    assert len(live['decisions']['segments']) == 2
    assert rec_vis.close(timeout_sec=5.0)['status'] == 'closed'


@pytest.mark.parametrize('partial', [False, True])
def test_delayed_raw_fileio_enospc_truncates_partial_row_removes_orphan_jpeg_and_reports_honestly(tmp_path, partial: bool):
    rec = EpisodeFrameTraceRecorder(tmp_path / f'enospc_{partial}', max_decisions=10)
    log = rec._decisions._stream._log
    seg_path = rec.dir / log.active_name

    class NoSpace(io.FileIO):
        def __init__(self):
            super().__init__(seg_path, 'ab')
            self.spare = partial

        def write(self, b):
            if self.spare:
                self.spare = False
                return super().write(b[:17])
            raise OSError(errno.ENOSPC, 'injected raw write failure')

    log._fp.close()
    log._fp = io.TextIOWrapper(io.BufferedWriter(NoSpace()), encoding='utf-8', newline='\n')
    assert _enqueue(rec, 1)
    stats = rec.close(timeout_sec=5.0)
    meta, disk = _meta(rec), _disk_decisions(rec)
    assert stats['status'] == 'error' and meta['status'] == 'error' and meta['writer_active'] is False
    assert meta['decisions']['received'] == 1 and meta['decisions']['written'] == 0
    assert meta['decisions']['retained_rows'] == 0 and meta['decisions']['retained_images'] == 0
    assert meta['decisions']['missing_reasons']['row_write_error'] == 1
    assert disk['valid_rows'] == [] and disk['broken_rows'] == 0 and disk['bytes'] == 0 and disk['jpgs'] == 0


def test_partial_write_protects_prior_complete_row_avoids_replay_and_surfaces_cleanup_failure(tmp_path, monkeypatch):
    # 1) Row 1 succeeds, row 2 hits 17-byte partial ENOSPC, row 3 succeeds -> row 1 preserved, row 2 cleanly removed, row 3 appended cleanly!
    rec = EpisodeFrameTraceRecorder(tmp_path / 'recover', max_decisions=10)
    assert _enqueue(rec, 1)
    _wait_until(lambda: rec.stats()['counts']['decisions_written'] == 1)
    log = rec._decisions._stream._log
    seg_path = rec.dir / log.active_name

    class PartialOnce(io.FileIO):
        def __init__(self):
            super().__init__(seg_path, 'ab')
            self.spare = True

        def write(self, b):
            if self.spare:
                self.spare = False
                return super().write(b[:17])
            raise OSError(errno.ENOSPC, 'injected mid-stream failure')

    log._fp.close()
    log._fp = io.TextIOWrapper(io.BufferedWriter(PartialOnce()), encoding='utf-8', newline='\n')
    assert _enqueue(rec, 2)
    _wait_until(lambda: rec.stats()['decisions']['missing_reasons']['row_write_error'] == 1)
    # Recovery reopened the real segment cleanly at row 1's end offset -> row 3 succeeds with no broken line or replay!
    assert _enqueue(rec, 3)
    stats = rec.close(timeout_sec=5.0)
    meta = _meta(rec)
    disk = _disk_decisions(rec)
    assert stats['status'] == 'error'
    assert meta['decisions']['received'] == 3 and meta['decisions']['written'] == 2
    assert meta['decisions']['missing_reasons']['row_write_error'] == 1
    assert disk['broken_rows'] == 0 and len(disk['valid_rows']) == 2
    assert [r['frame'] for r in disk['valid_rows']] == [57, 171]
    assert disk['jpgs'] == 2 and meta['decisions']['retained_images'] == 2

    # 2) Failed orphan JPEG cleanup after row write failure is explicitly recorded (never masked!).
    rec_clean = EpisodeFrameTraceRecorder(tmp_path / 'clean_fail', max_decisions=10)
    clog = rec_clean._decisions._stream._log
    cpath = rec_clean.dir / clog.active_name

    class FailWrite(io.FileIO):
        def __init__(self):
            super().__init__(cpath, 'ab')
        def write(self, b):
            raise OSError(errno.ENOSPC, 'full')

    clog._fp.close()
    clog._fp = io.TextIOWrapper(io.BufferedWriter(FailWrite()), encoding='utf-8', newline='\n')
    orig_unlink = Path.unlink
    monkeypatch.setattr(
        Path, 'unlink',
        lambda self, *a, **kw: (_ for _ in ()).throw(PermissionError('img locked'))
        if self.parent.name == 'decision_images' else orig_unlink(self, *a, **kw),
    )
    assert _enqueue(rec_clean, 1)
    rec_clean.close(timeout_sec=5.0)
    cmeta = _meta(rec_clean)
    assert cmeta['status'] == 'error' and cmeta['decisions']['written'] == 0
    assert cmeta['decisions']['missing_reasons']['row_write_error'] == 1
    assert cmeta['decisions']['missing_reasons']['image_cleanup_error'] == 1
    assert cmeta['decisions']['retained_images'] == 1 and _disk_decisions(rec_clean)['jpgs'] == 1


def test_timeout_reconciles_popped_batch_and_publishes_final_prunable_error_meta_without_disguising_as_backpressure(tmp_path, monkeypatch):
    # 1) Same batch of 8 popped out of queue; item 1 blocked; close(80ms) times out -> active cannot prune; after exit reconciles 1+7=8 & prunable!
    rec = EpisodeFrameTraceRecorder(tmp_path / 'timeout')
    entered, gate, before_pop = threading.Event(), threading.Event(), threading.Event()
    orig_wd = rec._write_decision
    orig_pop = rec._pop_batch

    def slow_wd(item):
        if item.frame == 57:
            entered.set()
            assert gate.wait(5.0)
        return orig_wd(item)

    def gated_pop():
        assert before_pop.wait(4.0)
        return orig_pop()

    monkeypatch.setattr(rec, '_write_decision', slow_wd)
    monkeypatch.setattr(rec, '_pop_batch', gated_pop)
    try:
        for i in range(1, 9):
            assert _enqueue(rec, i)
        before_pop.set()
        assert entered.wait(4.0)
        t0 = perf_counter()
        close_stats = rec.close(timeout_sec=0.08)
        assert perf_counter() - t0 < 1.0
        mid_meta = _meta(rec)
        assert close_stats['status'] == 'error' and close_stats['last_error'] == 'writer_drain_timeout'
        assert mid_meta['status'] == 'error' and mid_meta['writer_active'] is True
        assert mid_meta['last_error'] == 'writer_drain_timeout'
        assert is_owned_closed_trace_dir(rec.dir) is False  # Active writer MUST NOT be pruned!
    finally:
        gate.set()

    assert rec._writer_done.wait(4.0)
    final_meta, final_stats, disk = _meta(rec), rec.stats(), _disk_decisions(rec)
    assert final_meta['status'] == 'error' and final_meta['writer_active'] is False
    assert final_meta['last_error'] == 'writer_drain_timeout'
    assert final_meta['decisions']['received'] == 8 and final_meta['decisions']['written'] == 1
    assert final_meta['decisions']['retained_rows'] == 1 and final_meta['decisions']['retained_images'] == 1
    assert final_meta['counts']['dropped_decisions'] == 0
    assert final_meta['decisions']['missing_reasons']['dropped_backpressure'] == 0
    assert final_meta['decisions']['missing_reasons']['aborted_on_timeout'] == 7
    assert final_stats['decisions']['written'] == 1 and final_stats['decisions']['missing_reasons']['aborted_on_timeout'] == 7
    assert len(disk['valid_rows']) == 1 and disk['jpgs'] == 1 and disk['broken_rows'] == 0
    assert is_owned_closed_trace_dir(rec.dir) is True

    # 2) Writer crash mid-batch + post-crash enqueue -> separated into aborted_on_writer_error & dropped_writer_exited (NOT dropped_backpressure!).
    crash = EpisodeFrameTraceRecorder(tmp_path / 'crash')
    c_before_pop, c_orig_pop, c_orig_wd = threading.Event(), crash._pop_batch, crash._write_decision
    monkeypatch.setattr(crash, '_pop_batch', lambda: (c_before_pop.wait(4.0), c_orig_pop())[1])
    monkeypatch.setattr(
        crash, '_write_decision',
        lambda item: (_ for _ in ()).throw(RuntimeError('writer exploded')) if item.frame == 114 else c_orig_wd(item),
    )
    for i in range(1, 7):
        assert _enqueue(crash, i)
    c_before_pop.set()
    assert crash._writer_done.wait(4.0)
    assert _enqueue(crash, 99) is False
    cst, cmeta = crash.close(timeout_sec=2.0), _meta(crash)
    assert cst['status'] == 'error' and cmeta['writer_active'] is False and cmeta['decisions']['written'] == 1
    assert cmeta['decisions']['missing_reasons']['dropped_backpressure'] == 0
    assert cmeta['decisions']['missing_reasons']['aborted_on_writer_error'] == 4
    assert cmeta['decisions']['missing_reasons']['dropped_writer_exited'] == 1
    assert is_owned_closed_trace_dir(crash.dir) is True


def test_action_snapshot_distinguishes_chunks_repeats_mouse_pulses_and_isolates_post_enqueue_mutations(tmp_path, monkeypatch):
    rec = EpisodeFrameTraceRecorder(tmp_path / 'actions')
    gate = threading.Event()
    orig_wd = rec._write_decision
    monkeypatch.setattr(rec, '_write_decision', lambda item: (gate.wait(4.0), orig_wd(item))[1])

    d_chunk_a = Drive(view='pan', keys=[], chunk=ActionChunk(steps=[ChunkAction(control='a', duration_ms=90)]))
    d_chunk_d = Drive(
        view='pan', keys=[], chunk_wait_ms=150, chunk_requires_unchanged=False,
        chunk=ActionChunk(
            steps=[ChunkAction(control='d', at_ms=120, duration_ms=300, count=2, every_ms=360)],
            repeat=True, repeat_from_ms=120, interval_ms=800, preempt_movement=True,
        ),
    )
    d_mouse_l = Drive(view='pan', keys=[], button='mouse_left', hold_ms=90, interval_ms=320)
    d_mouse_r = Drive(view='pan', keys=[], button='mouse_right', hold_ms=220, interval_ms=440)
    d_turns = Drive(
        view='pan', keys=['w'], travel=True, turns=[PanStep(at_ms=50, yaw=300, pan_ms=200)],
        on_stillness=ActionChunk(steps=[ChunkAction(control='s', duration_ms=180)]),
    )
    state_mut = {'dispatched': ['w'], 'relative_counts': [10, 0], 'held': ['w'], 'stuck': False}
    mut_dict_drive = {'view': 'pan', 'keys': ['a'], 'chunk': {'steps': [{'control': 'a', 'at_ms': 0, 'duration_ms': 90, 'count': 1, 'every_ms': None}]}}
    try:
        for idx, (drv, st_arg) in enumerate(
            ((d_chunk_a, state_mut), (d_chunk_d, state_mut), (d_mouse_l, None), (d_mouse_r, None), (d_turns, None)), 1
        ):
            assert _enqueue(rec, idx, drive=drv, state=st_arg)
        d_chunk_a.keys.append('s')
        d_chunk_a.chunk.steps.clear()
        d_turns.turns.clear()
        state_mut['held'].append('shift')
        state_mut['dispatched'].append('x')
        assert _enqueue(rec, 6, drive=mut_dict_drive)
        mut_dict_drive['keys'].append('z')
        mut_dict_drive['chunk']['steps'][0]['control'] = 'z'
        mut_dict_drive['chunk']['steps'][0]['duration_ms'] = 9999
        big_dict_drive = {
            'view': 'pan', 'keys': [], 'secret_prompt': 'must not leak',
            'chunk': {'steps': [{'control': 'a', 'at_ms': k * 100, 'duration_ms': 40} for k in range(20)]},
        }
        assert _enqueue(rec, 7, drive=big_dict_drive)
    finally:
        gate.set()

    assert rec.close(timeout_sec=5.0)['status'] == 'closed'
    rows = _disk_decisions(rec)['valid_rows']
    assert len(rows) == 7
    assert (rec.dir / 'inputs.jsonl').read_bytes().splitlines() == []  # queued_pending != dispatched!

    # Chunk A vs Chunk D clearly distinguishable AND untouched by post-enqueue mutation!
    assert rows[0]['drive'] != rows[1]['drive']
    assert rows[0]['drive']['keys'] == []
    assert rows[0]['drive']['chunk']['steps'] == [{'control': 'a', 'at_ms': 0, 'duration_ms': 90, 'count': 1, 'every_ms': None}]
    assert rows[0]['held'] == ['w'] and rows[0]['prev_dispatched'] == ['w']
    assert rows[1]['drive']['chunk'] == {
        'steps': [{'control': 'd', 'at_ms': 120, 'duration_ms': 300, 'count': 2, 'every_ms': 360}],
        'repeat': True, 'repeat_from_ms': 120, 'interval_ms': 800, 'preempt_movement': True,
    }
    assert rows[1]['drive']['chunk_wait_ms'] == 150

    # Left vs Right mouse pulse clearly distinguishable!
    assert rows[2]['drive'] != rows[3]['drive']
    assert (rows[2]['drive']['button'], rows[2]['drive']['hold_ms'], rows[2]['drive']['interval_ms']) == ('mouse_left', 90, 320)
    assert (rows[3]['drive']['button'], rows[3]['drive']['hold_ms'], rows[3]['drive']['interval_ms']) == ('mouse_right', 220, 440)

    # Timed turns & on_stillness preserved and isolated from post-enqueue mutation!
    assert rows[4]['drive']['turns'] == [{'at_ms': 50, 'yaw': 300, 'pitch': 0, 'pan_ms': 200}]
    assert rows[4]['drive']['on_stillness']['steps'] == [{'control': 's', 'at_ms': 0, 'duration_ms': 180, 'count': 1, 'every_ms': None}]

    # Mutable nested dict drive isolated from post-enqueue field/list mutation!
    assert rows[5]['drive']['keys'] == ['a']
    assert rows[5]['drive']['chunk']['steps'] == [{'control': 'a', 'at_ms': 0, 'duration_ms': 90, 'count': 1, 'every_ms': None}]

    # Oversized steps bounded at 16 with omitted_steps and no prompt/extra keys leaked!
    assert len(rows[6]['drive']['chunk']['steps']) == 16
    assert rows[6]['drive']['chunk']['omitted_steps'] == 4
    assert 'secret_prompt' not in rows[6]['drive']
