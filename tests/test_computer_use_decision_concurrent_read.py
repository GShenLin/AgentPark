"""Deterministic concurrent-reader regressions across initial, rolled, and evicted decision segments."""
from __future__ import annotations

import base64
import json
from pathlib import Path
import shutil
import threading
from time import perf_counter
from typing import Callable

import pytest

from src.computer_use.fast_actor.learning.frame_trace import EpisodeFrameTraceRecorder, TRACE_OWNER
from src.computer_use.realtime.drive_contracts import Drive

_SEG_ROWS = 25


def _jpeg_bytes(tag: str) -> bytes:
    return b'\xff\xd8\xff\xe0' + f'DEC:{tag}'.encode('ascii') + b'\xff\xd9'


def _make_recorder(root: Path, label: str) -> EpisodeFrameTraceRecorder:
    return EpisodeFrameTraceRecorder(
        root, label=label, max_decisions=_SEG_ROWS, max_decision_bytes=4 * 1024 * 1024,
        max_segments=2, meta_flush_interval_sec=0.05,
    )


def _enqueue_decision(rec: EpisodeFrameTraceRecorder, i: int) -> None:
    assert rec.enqueue_decision(
        frame_seq=i * 50, at_ms=i * 500, decided_ms=i * 500 + 80, policy=i,
        disposition='queued_pending', b64_jpeg=base64.b64encode(_jpeg_bytes(f'r{i}')).decode('ascii'),
        decision_kind='drive', summary=f'conc {i}', raw_drive=Drive(view='pan', keys=['w'], travel=True),
    ) is True


def _segment_bounds(seg_name: str, seg_rows: int = _SEG_ROWS) -> tuple[int, int]:
    if seg_name == 'decisions.jsonl':
        seg_no = 1
    elif seg_name.startswith('decisions.') and seg_name.endswith('.jsonl'):
        seg_no = int(seg_name[len('decisions.'):-len('.jsonl')])
        assert seg_no >= 2, f'Unexpected segment number in {seg_name}'
    else:
        raise AssertionError(f'Unexpected decision segment filename: {seg_name}')
    return (seg_no - 1) * seg_rows + 1, seg_no * seg_rows


def _assert_contiguous_indices(rows: list[dict], *, start: int, min_end: int, max_end: int, label: str) -> None:
    indices = [r['index'] for r in rows]
    expected = list(range(start, start + len(indices)))
    assert indices == expected, f'{label}: non-contiguous/duplicate/out-of-order indices {indices!r} != {expected!r}'
    if not indices:
        assert min_end < start, f'{label}: empty segment but expected at least index {min_end}'
    else:
        assert min_end <= indices[-1] <= max_end, f'{label}: last_index={indices[-1]} outside [{min_end}, {max_end}]'


def _matches_exact_segment(seg_meta: dict | None, rows: list[dict], first_i: int, last_i: int) -> bool:
    return (
        seg_meta is not None and seg_meta['first_index'] == first_i and seg_meta['last_index'] == last_i
        and seg_meta['rows'] == last_i - first_i + 1 and [r['index'] for r in rows] == list(range(first_i, last_i + 1))
    )


def _teardown(
    obs: _ConcurrentDecisionObserver, rec: EpisodeFrameTraceRecorder, *,
    post_stop_gates: tuple[threading.Event, ...] = (), release_sem: threading.Semaphore | None = None,
) -> dict:
    stop_exc: BaseException | None = None
    try:
        if release_sem is not None:
            obs.request_stop()
            release_sem.release()
        obs.stop()
    except BaseException as exc:
        stop_exc = exc
    finally:
        if release_sem is not None:
            release_sem.release()
        for gate in post_stop_gates:
            gate.set()
        stats = rec.close(reason='normal')
    if stop_exc is not None:
        raise stop_exc
    return stats


class _ConcurrentDecisionObserver:
    """Real concurrent reader validating exact meta-segment alignment and contiguous rows across all rollover stages."""

    def __init__(
        self, trace_dir: Path, *, before_pass: Callable[[int, threading.Event], bool] | None = None,
        on_meta: Callable[[dict], None] | None = None, seg_rows: int = _SEG_ROWS,
    ) -> None:
        self.trace_dir, self._before_pass, self._on_meta, self._seg_rows = trace_dir, before_pass, on_meta, seg_rows
        self._stop, self._cond = threading.Event(), threading.Condition()
        self.error: BaseException | None = None
        self.meta_reads = self.row_reads = self.max_frame_seen = 0
        self.observed_segment_sets: list[tuple[str, ...]] = []
        self.stages: dict[str, dict] = {}
        self._thread = threading.Thread(target=self._run, name='decision-concurrent-reader', daemon=True)

    def start(self) -> None:
        self._thread.start()

    def request_stop(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()

    def stop(self, *, timeout: float = 3.0) -> None:
        self.request_stop()
        if self._thread.is_alive():
            self._thread.join(timeout=timeout)
        assert not self._thread.is_alive(), 'Concurrent reader thread failed to stop within timeout.'

    def wait_until(self, predicate: Callable[[], bool], *, timeout: float = 5.0, label: str = 'condition') -> None:
        deadline = perf_counter() + timeout
        with self._cond:
            while True:
                if self.error is not None:
                    raise self.error
                if predicate():
                    return
                if self._stop.is_set():
                    raise AssertionError(f'Reader stopped before reaching {label}.')
                remaining = deadline - perf_counter()
                if remaining <= 0.0:
                    raise AssertionError(
                        f'Timed out waiting for {label}; meta_reads={self.meta_reads}, '
                        f'max_frame={self.max_frame_seen}, stages={sorted(self.stages)}'
                    )
                self._cond.wait(timeout=min(remaining, 0.05))

    def _read_rows(self, seg_name: str) -> list[dict]:
        rows: list[dict] = []
        for line in (self.trace_dir / seg_name).read_bytes().splitlines():
            if not line.strip():
                continue
            parsed = json.loads(line.decode('utf-8'))
            idx = parsed['index']
            assert parsed['type'] == 'decision' and isinstance(idx, int) and idx >= 1
            assert parsed['frame'] == idx * 50 and parsed['at_ms'] == idx * 500
            assert parsed['policy'] == idx and parsed['summary'] == f'conc {idx}'
            rows.append(parsed)
        return rows

    def _read_pass(self, meta_path: Path) -> tuple[tuple[str, ...], dict, list[dict], dict[str, list[dict]]] | None:
        while not self._stop.is_set():
            try:
                meta = json.loads(meta_path.read_bytes().decode('utf-8'))
            except (PermissionError, FileNotFoundError):
                if self._before_pass is None:
                    return None
                self._stop.wait(0.002)
                continue
            assert meta['owner'] == TRACE_OWNER and 'decisions' in meta
            if self._on_meta is not None:
                self._on_meta(meta)
            segs, dec = tuple(meta['files']['decisions_segments']), meta['decisions']
            seg_entries = list(dec['segments'])
            # After Stage 2 already verified immutable decisions.jsonl, avoid pinning it during Stage 3 unlink.
            to_read = [s for s in segs if not (s == 'decisions.jsonl' and 'stage2' in self.stages)]
            try:
                rows_by_seg = {s: self._read_rows(s) for s in to_read}
            except (PermissionError, FileNotFoundError):
                if self._before_pass is None:
                    return None
                self._stop.wait(0.002)
                continue
            return segs, dec, seg_entries, rows_by_seg
        return None

    def _validate_snapshot(
        self, segs: tuple[str, ...], dec: dict, seg_entries: list[dict], rows_by_seg: dict[str, list[dict]],
    ) -> dict[str, dict]:
        assert segs, 'meta.files.decisions_segments must not be empty'
        if not seg_entries:
            assert segs == ('decisions.jsonl',) and dec['written'] == 0 and dec['retained_rows'] == 0
            assert dec['retained_rows_range'] is None
            if 'decisions.jsonl' in rows_by_seg:
                _assert_contiguous_indices(rows_by_seg['decisions.jsonl'], start=1, min_end=0, max_end=self._seg_rows, label='decisions.jsonl(init)')
            return {}
        assert tuple(s['file'] for s in seg_entries) == segs, (
            f'Ordered meta.decisions.segments {[s["file"] for s in seg_entries]!r} != files.decisions_segments {list(segs)!r}'
        )
        prev_last: int | None = None
        for idx_pos, seg in enumerate(seg_entries):
            name, first_i, last_i, count = seg['file'], seg['first_index'], seg['last_index'], seg['rows']
            exp_start, exp_max_end = _segment_bounds(name, self._seg_rows)
            assert first_i == exp_start and exp_start <= last_i <= exp_max_end, f'{name}: meta range {first_i}..{last_i} outside [{exp_start}, {exp_max_end}]'
            assert count == last_i - first_i + 1, f'{name}: meta rows={count} != range {first_i}..{last_i}'
            assert seg['first_frame'] == first_i * 50 and seg['last_frame'] == last_i * 50
            assert seg['first_at_ms'] == first_i * 500 and seg['last_at_ms'] == last_i * 500
            if prev_last is not None:
                assert first_i == prev_last + 1, f'{name}: gap/overlap after index {prev_last} -> {first_i}'
            prev_last = last_i
            if name in rows_by_seg:
                # Non-active rolled segments are immutable (exact match); active segment allows legal live-read-ahead.
                max_end = exp_max_end if idx_pos == len(seg_entries) - 1 else last_i
                _assert_contiguous_indices(rows_by_seg[name], start=first_i, min_end=last_i, max_end=max_end, label=name)
        assert dec['written'] >= seg_entries[-1]['last_index'] and dec['retained_rows'] == sum(s['rows'] for s in seg_entries)
        s0, s1 = seg_entries[0], seg_entries[-1]
        assert dec['retained_rows_range'] == {
            'first_index': s0['first_index'], 'last_index': s1['last_index'],
            'first_frame': s0['first_frame'], 'last_frame': s1['last_frame'],
            'first_at_ms': s0['first_at_ms'], 'last_at_ms': s1['last_at_ms'],
        }
        return {s['file']: s for s in seg_entries}

    def _run(self) -> None:
        meta_path, pass_no = self.trace_dir / 'meta.json', 0
        try:
            while not self._stop.is_set():
                pass_no += 1
                if self._before_pass is not None and not self._before_pass(pass_no, self._stop):
                    break
                snapshot = self._read_pass(meta_path)
                if snapshot is None:
                    continue
                segs, dec, seg_entries, rows_by_seg = snapshot
                seg_metas = self._validate_snapshot(segs, dec, seg_entries, rows_by_seg)
                with self._cond:
                    self.meta_reads += 1
                    self.row_reads += sum(len(v) for v in rows_by_seg.values())
                    if not self.observed_segment_sets or self.observed_segment_sets[-1] != segs:
                        self.observed_segment_sets.append(segs)
                    for rows in rows_by_seg.values():
                        if rows:
                            self.max_frame_seen = max(self.max_frame_seen, rows[-1]['frame'])
                    self._record_stages_locked(segs, dec, seg_metas, rows_by_seg)
                    self._cond.notify_all()
                if self._before_pass is None:
                    self._stop.wait(0.001)
        except BaseException as exc:  # pragma: no cover - surfaced to main thread
            with self._cond:
                self.error = exc
                self._cond.notify_all()

    def _record_stages_locked(
        self, segs: tuple[str, ...], dec: dict, seg_metas: dict[str, dict], rows_by_seg: dict[str, list[dict]],
    ) -> None:
        if 'stage1' not in self.stages and segs == ('decisions.jsonl',):
            r1 = rows_by_seg.get('decisions.jsonl', [])
            if _matches_exact_segment(seg_metas.get('decisions.jsonl'), r1, 1, 25):
                self.stages['stage1'] = {'segments': segs, 'first_frame': r1[0]['frame'], 'last_frame': r1[-1]['frame'], 'rows': len(r1)}
        if 'stage2' not in self.stages and segs == ('decisions.jsonl', 'decisions.0002.jsonl'):
            r1, r2 = rows_by_seg.get('decisions.jsonl', []), rows_by_seg.get('decisions.0002.jsonl', [])
            if _matches_exact_segment(seg_metas.get('decisions.jsonl'), r1, 1, 25) and _matches_exact_segment(seg_metas.get('decisions.0002.jsonl'), r2, 26, 50):
                self.stages['stage2'] = {'segments': segs, 'seg2_first_frame': r2[0]['frame'], 'seg2_last_frame': r2[-1]['frame']}
        if 'stage3' not in self.stages and segs == ('decisions.0002.jsonl', 'decisions.0003.jsonl'):
            r2, r3 = rows_by_seg.get('decisions.0002.jsonl', []), rows_by_seg.get('decisions.0003.jsonl', [])
            img_range = dec.get('retained_images_range') or {}
            if (
                dec['evicted_segments'] == 1 and dec['evicted_rows'] == 25
                and _matches_exact_segment(seg_metas.get('decisions.0002.jsonl'), r2, 26, 50)
                and _matches_exact_segment(seg_metas.get('decisions.0003.jsonl'), r3, 51, 75)
                and img_range.get('first_index') == 51 and img_range.get('last_index') == 75
            ):
                last_img = self.trace_dir / r3[-1]['image']
                if last_img.exists() and last_img.read_bytes() == _jpeg_bytes('r75'):
                    self.stages['stage3'] = {
                        'segments': segs, 'evicted_rows': dec['evicted_rows'],
                        'retained_first_frame': r2[0]['frame'], 'retained_last_frame': r3[-1]['frame'],
                    }


def _assert_full_rollover_observed(obs: _ConcurrentDecisionObserver) -> None:
    assert obs.error is None
    assert 'stage1' in obs.stages, f'Reader never observed initial segment completion: {obs.stages}'
    assert 'stage2' in obs.stages, f'Reader never observed first rollover (.0002): {obs.stages}'
    assert 'stage3' in obs.stages, f'Reader never observed second rollover + eviction (.0002/.0003): {obs.stages}'
    assert obs.stages['stage1']['last_frame'] == 1250 and obs.stages['stage3']['evicted_rows'] == 25
    assert obs.stages['stage2']['seg2_first_frame'] == 1300 and obs.stages['stage2']['seg2_last_frame'] == 2500
    assert obs.stages['stage3']['retained_first_frame'] == 1300 and obs.stages['stage3']['retained_last_frame'] == 3750


def _assert_closed_75_invariants(rec: EpisodeFrameTraceRecorder, stats: dict) -> None:
    meta = json.loads((rec.dir / 'meta.json').read_text(encoding='utf-8'))
    assert stats['status'] == 'closed' and stats['counts']['write_errors'] == 0
    assert stats['counts']['decisions_written'] == 75 and stats['counts']['dropped_decisions'] == 0
    assert list(rec.dir.glob('meta.*.tmp')) == []
    assert meta['files']['decisions_segments'] == ['decisions.0002.jsonl', 'decisions.0003.jsonl']
    assert not (rec.dir / 'decisions.jsonl').exists()
    assert meta['decisions']['retained_rows_range']['first_index'] == 26 and meta['decisions']['retained_rows_range']['last_index'] == 75
    assert meta['decisions']['retained_images_range']['first_index'] == 51 and meta['decisions']['retained_images_range']['last_index'] == 75
    assert meta['decisions']['evicted_rows'] == 25 and meta['decisions']['evicted_segments'] == 1


def test_concurrent_reader_observes_initial_first_rollover_second_rollover_and_post_eviction_rows(tmp_path):
    """Normal concurrent write/read across 75 decisions (25/seg, 2 segs, default queue) verifies all 3 rollover stages."""
    rec = _make_recorder(tmp_path, 'conc')
    obs = _ConcurrentDecisionObserver(rec.dir)
    obs.start()
    try:
        for batch, key, label in (
            (range(1, 26), 'stage1', 'stage1 (decisions.jsonl 1..25)'),
            (range(26, 51), 'stage2', 'stage2 (decisions.0002.jsonl 26..50)'),
            (range(51, 76), 'stage3', 'stage3 (evicted decisions.jsonl, retained 26..75)'),
        ):
            for i in batch:
                _enqueue_decision(rec, i)
            obs.wait_until(lambda k=key: k in obs.stages, label=label)
    finally:
        stats = _teardown(obs, rec)
    _assert_full_rollover_observed(obs)
    _assert_closed_75_invariants(rec, stats)


def test_slow_concurrent_reader_passes_deterministically_with_few_reads_across_all_stages(tmp_path):
    """A slow reader making exactly 3 total reads (1 per stage, < old >=5 bar) still passes deterministically."""
    rec, permits = _make_recorder(tmp_path, 'slow_reader'), threading.Semaphore(0)

    def wait_permit(_pass_no: int, stop_ev: threading.Event) -> bool:
        while not stop_ev.is_set():
            if permits.acquire(timeout=0.02):
                return not stop_ev.is_set()
        return False

    obs = _ConcurrentDecisionObserver(rec.dir, before_pass=wait_permit)
    obs.start()
    try:
        for batch, stage_key, target_written in (
            (range(1, 26), 'stage1', 25), (range(26, 51), 'stage2', 50), (range(51, 76), 'stage3', 75),
        ):
            for i in batch:
                _enqueue_decision(rec, i)
            deadline = perf_counter() + 5.0
            while perf_counter() < deadline:
                try:
                    if json.loads((rec.dir / 'meta.json').read_bytes().decode('utf-8'))['decisions']['written'] >= target_written:
                        break
                except (PermissionError, FileNotFoundError):
                    pass
                threading.Event().wait(0.005)
            else:
                raise AssertionError(f'Writer did not publish written>={target_written} in time.')
            permits.release()
            obs.wait_until(lambda k=stage_key: k in obs.stages, label=stage_key)
    finally:
        stats = _teardown(obs, rec, release_sem=permits)
    assert obs.meta_reads == 3
    _assert_full_rollover_observed(obs)
    _assert_closed_75_invariants(rec, stats)


def test_delayed_rollover_counterexample_seeing_only_first_15_rows_cannot_pass_stage_verification(tmp_path, monkeypatch):
    """Reverse counterexample: a reader seeing only rows 1..15 repeatedly MUST fail rollover-stage verification."""
    rec = _make_recorder(tmp_path, 'delayed_roll')
    first15_ready, release_rest = threading.Event(), threading.Event()
    pop_calls, orig_pop = [0], rec._pop_batch

    def gated_pop():
        pop_calls[0] += 1
        assert (first15_ready if pop_calls[0] == 1 else release_rest).wait(4.0)
        return orig_pop()

    monkeypatch.setattr(rec, '_pop_batch', gated_pop)
    obs = _ConcurrentDecisionObserver(rec.dir)
    obs.start()
    try:
        for i in range(1, 16):
            _enqueue_decision(rec, i)
        first15_ready.set()
        obs.wait_until(
            lambda: obs.max_frame_seen == 750 and obs.meta_reads >= 15 and obs.row_reads >= 200,
            label='reader repeatedly reading first 15 rows',
        )
        for i in range(16, 76):
            _enqueue_decision(rec, i)
    finally:
        stats = _teardown(obs, rec, post_stop_gates=(first15_ready, release_rest))
    assert obs.meta_reads >= 15 and obs.row_reads >= 200 and obs.max_frame_seen == 750
    assert obs.observed_segment_sets == [('decisions.jsonl',)]
    with pytest.raises(AssertionError, match='stage1|stage2|stage3|initial segment|rollover'):
        _assert_full_rollover_observed(obs)
    _assert_closed_75_invariants(rec, stats)


def test_concurrent_reader_error_unblocks_main_thread_immediately_and_cleans_up(tmp_path):
    """Reader exception must wake main thread immediately (no deadlock), stop threads, close handles, and allow dir removal."""
    work_root = tmp_path / 'err_cleanup'
    rec = _make_recorder(work_root, 'err_exit')
    obs = _ConcurrentDecisionObserver(
        rec.dir, on_meta=lambda _meta: (_ for _ in ()).throw(RuntimeError('injected reader corruption failure')),
    )
    obs.start()
    started = perf_counter()
    try:
        _enqueue_decision(rec, 1)
        with pytest.raises(RuntimeError, match='injected reader corruption failure'):
            obs.wait_until(lambda: 'stage1' in obs.stages, timeout=5.0, label='stage1')
        assert perf_counter() - started < 1.5
    finally:
        stats = _teardown(obs, rec)
    assert stats['status'] == 'closed' and stats['counts']['write_errors'] == 0
    shutil.rmtree(work_root)
    assert not work_root.exists()
