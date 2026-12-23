"""Offline safety regressions for exclusive segment creation, verified publish-before-delete, and bounded close."""
from __future__ import annotations

import json
import os
from pathlib import Path
import threading
import time
from unittest.mock import patch

import pytest

import src.computer_use.fast_actor.learning.frame_trace as ft
from src.computer_use.fast_actor.learning.recording_types import Edge, Sample, SceneState
from src.computer_use.realtime.trajectory import Motion
from src.computer_use.fast_actor.learning.frame_trace import EpisodeFrameTraceRecorder
from src.computer_use.fast_actor.learning.frame_trace_storage import (
    RollingJsonlLog,
    is_link_or_reparse,
    is_owned_closed_trace_dir,
    prune_owned_trace_dirs,
    safe_remove_owned_trace_dir,
)


def _jpg_bytes(tag: int) -> bytes:
    return b'\xff\xd8\xff\xe0' + f'SAFE-{tag:06d}'.encode('ascii') * 6 + b'\xff\xd9'


def _enqueue_decision(rec: EpisodeFrameTraceRecorder, seq: int) -> bool:
    return rec.enqueue_decision(
        frame_seq=seq * 10, at_ms=seq * 50, decided_ms=seq * 50 + 5, policy=seq,
        jpeg_bytes=_jpg_bytes(seq), disposition='queued_pending',
        decision_kind='drive', summary=f'step-{seq}', raw_drive={'view': 'pan', 'keys': ['w']},
        state={'dispatched': [], 'relative_counts': [0, 0], 'held': [], 'stuck': False},
    )


def _read_meta(rec: EpisodeFrameTraceRecorder) -> dict:
    assert rec.dir is not None
    meta_path = rec.dir / 'meta.json'
    for _ in range(40):
        try:
            return json.loads(meta_path.read_text(encoding='utf-8'))
        except (PermissionError, FileNotFoundError, json.JSONDecodeError):
            time.sleep(0.005)
    return json.loads(meta_path.read_text(encoding='utf-8'))


def _wait_for(pred, timeout: float = 4.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.01)
    assert pred(), 'condition timed out'


def _read_jsonl_rows(path: Path) -> tuple[list[dict], int]:
    rows, broken = [], 0
    for raw in path.read_bytes().splitlines():
        if not raw:
            continue
        try:
            rows.append(json.loads(raw.decode('utf-8')))
        except (UnicodeDecodeError, json.JSONDecodeError):
            broken += 1
    return rows, broken


def test_foreign_same_name_segment_never_adopted_deleted_or_pruned_and_recovers(tmp_path):
    # 1) Pre-existing foreign decisions.0002.jsonl must NEVER be appended, adopted, or deleted on rollover or dir prune.
    root1 = tmp_path / 'foreign_seg2'
    rec = EpisodeFrameTraceRecorder(root1, label='col1', max_decisions=2, max_segments=2, max_trace_dirs=1)
    assert rec.dir is not None
    foreign = rec.dir / 'decisions.0002.jsonl'
    foreign.write_bytes(b'FOREIGN\n')

    for seq in range(1, 4):
        assert _enqueue_decision(rec, seq)
    _wait_for(lambda: rec.stats()['counts']['write_errors'] >= 1)
    assert foreign.read_bytes() == b'FOREIGN\n'

    for seq in range(4, 8):
        assert _enqueue_decision(rec, seq)
    stats = rec.close(timeout_sec=4.0)
    assert stats['status'] == 'error'
    assert stats['counts']['decisions_written'] == 2
    assert stats['decisions']['missing_reasons']['row_write_error'] == 5
    assert foreign.exists() and foreign.read_bytes() == b'FOREIGN\n'
    seg1_rows, broken1 = _read_jsonl_rows(rec.dir / 'decisions.jsonl')
    assert broken1 == 0 and [r['index'] for r in seg1_rows] == [1, 2]
    meta = _read_meta(rec)
    assert meta['files']['decisions_segments'] == ['decisions.jsonl']
    assert is_owned_closed_trace_dir(rec.dir) is False
    with pytest.raises(OSError):
        safe_remove_owned_trace_dir(rec.dir)

    # Triggering dir rotation with max_trace_dirs=1 must ALSO leave the tainted dir and foreign file intact.
    rec_next = EpisodeFrameTraceRecorder(root1, label='col2', max_trace_dirs=1)
    assert rec_next.close(timeout_sec=4.0)['status'] == 'closed'
    assert foreign.exists() and foreign.read_bytes() == b'FOREIGN\n'

    # 2) Pre-existing foreign decisions.0003.jsonl at max_segments=2 must NOT evict published decisions.jsonl; recovers once removed.
    root2 = tmp_path / 'foreign_seg3_recover'
    rec2 = EpisodeFrameTraceRecorder(root2, label='recov', max_decisions=2, max_segments=2)
    assert rec2.dir is not None
    for seq in range(1, 5):
        assert _enqueue_decision(rec2, seq)
    _wait_for(lambda: rec2.stats()['counts']['decisions_written'] == 4)

    foreign3 = rec2.dir / 'decisions.0003.jsonl'
    foreign3.write_bytes(b'KEEP_ME\n')
    assert _enqueue_decision(rec2, 5)
    _wait_for(lambda: rec2.stats()['counts']['write_errors'] >= 1)
    assert foreign3.read_bytes() == b'KEEP_ME\n'
    # Published segments 1 and 2 must remain intact (no pointless eviction for an invalid new segment!).
    assert (rec2.dir / 'decisions.jsonl').exists() and (rec2.dir / 'decisions.0002.jsonl').exists()
    assert rec2.stats()['counts']['evicted_decision_segments'] == 0
    assert rec2.stats()['counts']['decisions_written'] == 4

    # Remove the foreign collision -> next decision rolls over cleanly and writes!
    foreign3.unlink()
    assert _enqueue_decision(rec2, 6)
    _wait_for(lambda: rec2.stats()['counts']['decisions_written'] == 5)
    stats2 = rec2.close(timeout_sec=4.0)
    assert stats2['status'] == 'error'  # preserves prior error honestly
    assert stats2['counts']['evicted_decision_segments'] == 1
    meta2 = _read_meta(rec2)
    assert meta2['files']['decisions_segments'] == ['decisions.0002.jsonl', 'decisions.0003.jsonl']
    assert not (rec2.dir / 'decisions.jsonl').exists()
    seg3_rows, broken3 = _read_jsonl_rows(rec2.dir / 'decisions.0003.jsonl')
    assert broken3 == 0 and [r['frame'] for r in seg3_rows] == [60]
    assert is_owned_closed_trace_dir(rec2.dir) is True


def test_rolling_log_refuses_symlinks_and_shared_frames_inputs_preserve_published_segments(tmp_path):
    # 1) RollingJsonlLog directly refuses pre-existing file, symlink, and dangling symlink at both init and rollover.
    direct_dir = tmp_path / 'direct_log'
    direct_dir.mkdir()
    (direct_dir / 'decisions.jsonl').write_bytes(b'PREEXISTING\n')
    with pytest.raises(FileExistsError):
        RollingJsonlLog(direct_dir, 'decisions', max_rows_per_segment=2, max_segments=2, is_link_fn=is_link_or_reparse)
    assert (direct_dir / 'decisions.jsonl').read_bytes() == b'PREEXISTING\n'

    link_dir = tmp_path / 'link_log'
    link_dir.mkdir()
    ext_target = tmp_path / 'outside_target.txt'
    ext_target.write_bytes(b'OUTSIDE\n')
    dangling_target = tmp_path / 'never_create.txt'
    log = RollingJsonlLog(link_dir, 'decisions', max_rows_per_segment=1, max_segments=2, is_link_fn=is_link_or_reparse)
    log.write_row({'i': 1})
    try:
        os.symlink(ext_target, link_dir / 'decisions.0002.jsonl')
        symlink_ok = True
    except OSError:
        symlink_ok = False
    if symlink_ok:
        with pytest.raises(FileExistsError):
            log.write_row({'i': 2})
        assert ext_target.read_bytes() == b'OUTSIDE\n'
        (link_dir / 'decisions.0002.jsonl').unlink()
        os.symlink(dangling_target, link_dir / 'decisions.0002.jsonl')
        with pytest.raises(FileExistsError):
            log.write_row({'i': 3})
        assert not dangling_target.exists()
    else:
        # Even without Windows symlink privileges, custom link detector fails closed before creating/opening.
        flagged = RollingJsonlLog(
            tmp_path / 'link_flag' if (tmp_path / 'link_flag').mkdir() or True else tmp_path,
            'decisions', max_rows_per_segment=1, max_segments=2,
            is_link_fn=lambda p: p.name == 'decisions.jsonl',
        )
        flagged.write_row({'i': 1})
        flagged.close()
        with pytest.raises(OSError, match='Refusing to follow link segment'):
            flagged._open_active()
    log.close()

    # 2) Shared frames/inputs logs obey the exact same exclusive-create and publish-before-delete contracts.
    shared_root = tmp_path / 'shared_frames_inputs'
    rec = EpisodeFrameTraceRecorder(
        shared_root, label='shared', max_frames=2, max_edges=2, max_segments=2, meta_flush_interval_sec=60,
    )
    assert rec.dir is not None
    motion = Motion(None, ())
    for i in range(1, 5):
        rec.enqueue_sample(SceneState(Sample(i, i * 20, 1, None, 0.9, None, motion, 0), {}, (), None))
        rec.enqueue_edge(Edge(i * 20, 1, 'w', bool(i % 2), 0, 0))
    _wait_for(lambda: rec.stats()['counts']['frames_written'] == 4 and rec.stats()['counts']['edges_written'] == 4)

    foreign_f = rec.dir / 'frames.0003.jsonl'
    foreign_i = rec.dir / 'inputs.0003.jsonl'
    foreign_f.write_bytes(b'FOREIGN_F\n')
    foreign_i.write_bytes(b'FOREIGN_I\n')
    rec.enqueue_sample(SceneState(Sample(5, 100, 1, None, 0.9, None, motion, 0), {}, (), None))
    rec.enqueue_edge(Edge(100, 1, 'w', True, 0, 0))
    _wait_for(lambda: rec.stats()['counts']['write_errors'] >= 2)
    assert foreign_f.read_bytes() == b'FOREIGN_F\n' and foreign_i.read_bytes() == b'FOREIGN_I\n'
    assert (rec.dir / 'frames.jsonl').exists() and (rec.dir / 'inputs.jsonl').exists()
    assert rec.stats()['counts']['evicted_frame_segments'] == 0
    assert rec.stats()['counts']['evicted_edge_segments'] == 0
    st = rec.close(timeout_sec=4.0)
    assert st['status'] == 'error' and is_owned_closed_trace_dir(rec.dir) is False

    # 3) Shared frames/inputs also refuse deleting old segment when index publish fails during rollover.
    pub_root = tmp_path / 'shared_pub_fail'
    rec_pub = EpisodeFrameTraceRecorder(
        pub_root, label='spub', max_frames=2, max_edges=2, max_segments=2, meta_flush_interval_sec=60,
    )
    assert rec_pub.dir is not None
    for i in range(1, 5):
        rec_pub.enqueue_sample(SceneState(Sample(i, i * 20, 1, None, 0.9, None, motion, 0), {}, (), None))
        rec_pub.enqueue_edge(Edge(i * 20, 1, 'w', bool(i % 2), 0, 0))
    _wait_for(lambda: rec_pub.stats()['counts']['frames_written'] == 4 and rec_pub.stats()['counts']['edges_written'] == 4)
    with patch.object(ft, 'write_json_atomic', side_effect=OSError('meta disk full')):
        rec_pub.enqueue_sample(SceneState(Sample(5, 100, 1, None, 0.9, None, motion, 0), {}, (), None))
        rec_pub.enqueue_edge(Edge(100, 1, 'w', True, 0, 0))
        _wait_for(lambda: rec_pub.stats()['counts']['write_errors'] >= 4)
        assert (rec_pub.dir / 'frames.jsonl').exists() and (rec_pub.dir / 'inputs.jsonl').exists()
        assert not (rec_pub.dir / 'frames.0003.jsonl').exists() and not (rec_pub.dir / 'inputs.0003.jsonl').exists()
    rec_pub.close(timeout_sec=4.0)


def test_rollover_aborts_before_delete_on_meta_publish_error_and_recovers(tmp_path):
    rec = EpisodeFrameTraceRecorder(
        tmp_path / 'pub_fail', label='pub', max_decisions=2, max_segments=2, meta_flush_interval_sec=60,
    )
    assert rec.dir is not None
    for seq in range(1, 5):
        assert _enqueue_decision(rec, seq)
    _wait_for(
        lambda: rec.stats()['counts']['decisions_written'] == 4
        and len(_read_meta(rec)['decisions']['segments']) == 2
    )

    with patch.object(ft, 'write_json_atomic', side_effect=OSError('metadata unavailable')):
        assert _enqueue_decision(rec, 5)
        _wait_for(lambda: rec.stats()['counts']['write_errors'] >= 2)
        meta_during = _read_meta(rec)
        published_files = [seg['file'] for seg in meta_during['decisions']['segments']]
        assert published_files == ['decisions.jsonl', 'decisions.0002.jsonl']
        assert [f for f in published_files if not (rec.dir / f).exists()] == []
        assert not (rec.dir / 'decisions.0003.jsonl').exists()
        # Verify old segments remain fully readable on disk and counts stayed exact with no orphan image.
        rows1, b1 = _read_jsonl_rows(rec.dir / 'decisions.jsonl')
        rows2, b2 = _read_jsonl_rows(rec.dir / 'decisions.0002.jsonl')
        assert b1 == 0 and b2 == 0
        assert [r['index'] for r in rows1 + rows2] == [1, 2, 3, 4]
        st_during = rec.stats()
        assert st_during['counts']['decisions_written'] == 4
        assert st_during['counts']['evicted_decision_segments'] == 0
        assert st_during['decisions']['missing_reasons']['row_write_error'] == 1
        assert len(list((rec.dir / 'decision_images').glob('*.jpg'))) == 2

    # Once metadata publication recovers, row 6 rolls over cleanly and remains readable.
    assert _enqueue_decision(rec, 6)
    _wait_for(lambda: rec.stats()['counts']['decisions_written'] == 5)
    final_stats = rec.close(timeout_sec=4.0)
    assert final_stats['status'] == 'error'  # prior publish failure is never masked
    final_meta = _read_meta(rec)
    final_files = [seg['file'] for seg in final_meta['decisions']['segments']]
    assert final_files == ['decisions.0002.jsonl', 'decisions.0003.jsonl']
    assert [f for f in final_files if not (rec.dir / f).exists()] == []
    assert not (rec.dir / 'decisions.jsonl').exists()
    rows_seg3, b3 = _read_jsonl_rows(rec.dir / 'decisions.0003.jsonl')
    assert b3 == 0 and len(rows_seg3) == 1 and rows_seg3[0]['frame'] == 60
    assert final_meta['decisions']['written'] == 5
    assert final_meta['decisions']['evicted_segments'] == 1


def test_close_timeout_stays_bounded_when_writer_blocks_in_meta_publish_and_reconciles_on_exit(tmp_path):
    root = tmp_path / 'bounded_close'
    rec = EpisodeFrameTraceRecorder(root, label='slowmeta', max_trace_dirs=1)
    assert rec.dir is not None

    gate = threading.Event()
    started = threading.Event()
    published_snapshots: list[tuple[str, bool, str | None]] = []
    orig_write_json = ft.write_json_atomic

    def slow_first_publish(path, payload, *args, **kwargs):
        if not started.is_set():
            started.set()
            gate.wait(3.0)
        res = orig_write_json(path, payload, *args, **kwargs)
        published_snapshots.append((payload['status'], payload['writer_active'], payload['last_error']))
        return res

    try:
        with patch.object(ft, 'write_json_atomic', slow_first_publish):
            assert _enqueue_decision(rec, 1)
            assert started.wait(3.0)
            # Queue 7 more decisions while writer is stuck inside write_json_atomic holding _meta_lock.
            for seq in range(2, 9):
                assert _enqueue_decision(rec, seq)

            t0 = time.monotonic()
            close_stats = rec.close(timeout_sec=0.08)
            elapsed = time.monotonic() - t0
            # Close MUST stay bounded (~80ms), NOT block 1s+ waiting for _meta_lock or slow I/O!
            assert elapsed < 0.35, f'close() blocked on meta lock/IO: {elapsed:.3f}s'
            assert close_stats['status'] == 'error'
            assert close_stats['last_error'] == 'writer_drain_timeout'
            assert close_stats['counts']['write_errors'] >= 1

            # While writer is still active/blocked, disk meta keeps writer_active=True and refuses pruning!
            live_meta = _read_meta(rec)
            assert live_meta['writer_active'] is True
            assert is_owned_closed_trace_dir(rec.dir) is False
            assert prune_owned_trace_dirs(root / 'frame_traces', root / 'frame_traces' / 'other', 1) == []
            assert rec.dir.exists()

            # Unblock writer: stale aborted publish MUST NOT write recording over final state; writer reconciles final meta!
            gate.set()
            assert rec._writer_done.wait(3.0)
    finally:
        gate.set()

    # Stale periodic payload was cancelled by abort; only the final error/inactive meta was committed!
    assert published_snapshots == [('error', False, 'writer_drain_timeout')]
    final_meta = _read_meta(rec)
    assert final_meta['status'] == 'error'
    assert final_meta['writer_active'] is False
    assert final_meta['last_error'] == 'writer_drain_timeout'
    dec = final_meta['decisions']
    assert dec['received'] == 8
    assert dec['written'] == 1
    assert dec['missing_reasons']['aborted_on_timeout'] == 7
    assert dec['missing_reasons']['dropped_backpressure'] == 0
    rows, broken = _read_jsonl_rows(rec.dir / 'decisions.jsonl')
    assert broken == 0 and len(rows) == 1 and rows[0]['index'] == 1
    assert len(list((rec.dir / 'decision_images').glob('*.jpg'))) == 1
    assert is_owned_closed_trace_dir(rec.dir) is True

    # Idempotent repeat close() preserves final error state without corrupting disk meta.
    repeat_stats = rec.close(timeout_sec=0.05)
    assert repeat_stats['status'] == 'error' and repeat_stats['last_error'] == 'writer_drain_timeout'
    assert _read_meta(rec)['writer_active'] is False


def test_fresh_empty_dir_creates_first_and_rolled_segments_with_fail_closed_link_guard(tmp_path):
    # 1) Shared is_link_or_reparse stays fail-closed (True) on nonexistent paths for deletion safety,
    #    yet RollingJsonlLog with is_link_or_reparse creates first + rolled segments cleanly on fresh dirs.
    fresh_log_dir = tmp_path / 'fresh_logs'
    fresh_log_dir.mkdir()
    assert is_link_or_reparse(fresh_log_dir / 'frames.jsonl') is True
    for prefix in ('frames', 'inputs', 'decisions'):
        log = RollingJsonlLog(fresh_log_dir, prefix, max_rows_per_segment=1, max_segments=2, is_link_fn=is_link_or_reparse)
        log.write_row({'i': 1})
        log.write_row({'i': 2})
        log.close()
        assert log.segments == [f'{prefix}.jsonl', f'{prefix}.0002.jsonl']
        rows1, b1 = _read_jsonl_rows(fresh_log_dir / f'{prefix}.jsonl')
        rows2, b2 = _read_jsonl_rows(fresh_log_dir / f'{prefix}.0002.jsonl')
        assert b1 == 0 and b2 == 0 and rows1 == [{'i': 1}] and rows2 == [{'i': 2}]

    # 2) Negative control: pre-existing FOREIGN file at first segment is rejected with FileExistsError and kept intact.
    foreign_dir = tmp_path / 'foreign_first'
    foreign_dir.mkdir()
    foreign_frames = foreign_dir / 'frames.jsonl'
    foreign_frames.write_bytes(b'FOREIGN\n')
    with pytest.raises(FileExistsError):
        RollingJsonlLog(foreign_dir, 'frames', max_rows_per_segment=2, max_segments=2, is_link_fn=is_link_or_reparse)
    assert foreign_frames.read_bytes() == b'FOREIGN\n'

    # 3) Real EpisodeFrameTraceRecorder(max_bytes=0) on fresh empty dir: first write + rollover + read-back on all 3 streams.
    rec = EpisodeFrameTraceRecorder(
        tmp_path / 'trace_empty', label='fresh', max_bytes=0, max_frames=2, max_edges=2, max_decisions=2, max_segments=2,
    )
    assert rec.dir is not None and rec.stats()['status'] == 'recording'
    motion = Motion(None, ())
    for i in range(1, 4):
        assert rec.enqueue_sample(SceneState(Sample(i, i * 25, 1, None, 0.9, None, motion, 0), {}, (), None)) is True
        assert rec.enqueue_edge(Edge(i * 25, 1, 'w', bool(i % 2), 0, 0)) is True
        assert _enqueue_decision(rec, i) is True
    stats = rec.close(timeout_sec=4.0)
    assert stats['status'] == 'closed' and stats['last_error'] is None and stats['counts']['write_errors'] == 0
    assert (stats['counts']['frames_written'], stats['counts']['edges_written'], stats['counts']['decisions_written']) == (3, 3, 3)
    meta = _read_meta(rec)
    for key, prefix in (('frames_segments', 'frames'), ('inputs_segments', 'inputs'), ('decisions_segments', 'decisions')):
        assert meta['files'][key] == [f'{prefix}.jsonl', f'{prefix}.0002.jsonl']
        r1, b1 = _read_jsonl_rows(rec.dir / f'{prefix}.jsonl')
        r2, b2 = _read_jsonl_rows(rec.dir / f'{prefix}.0002.jsonl')
        assert b1 == 0 and b2 == 0 and [r['index'] for r in r1 + r2] == [1, 2, 3]
    assert is_owned_closed_trace_dir(rec.dir) is True

