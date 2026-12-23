"""Opt-in, bounded, non-blocking local per-frame & input-edge diagnostic recorder."""
from __future__ import annotations

from collections import deque
from datetime import datetime
from pathlib import Path
import threading
from time import perf_counter
from typing import Any
from uuid import uuid4
import os

from .frame_trace_decisions import (
    DEFAULT_DECISION_QUEUE_SIZE, DEFAULT_MAX_DECISION_BYTES, DEFAULT_MAX_DECISIONS,
    DecisionTraceChannel, DecisionTraceItem, decision_item_fields,
)
from .frame_trace_format import (
    SCHEMA_VERSION, TRACE_OWNER, EdgeTraceItem, SampleTraceItem,
    edge_item_fields, extract_edge_trial, format_edge_row, format_frame_row, initial_trace_counts,
    is_combat_priority, sample_item_fields, unavailable_trace_stats,
)
from .frame_trace_lifecycle import (
    attach_episode_trace_impl, close_recorder, init_recorder_storage,
    run_recorder_writer, snapshot_recorder_meta, snapshot_recorder_stats,
)
from .frame_trace_storage import MetaPublishAbortedError, SegmentRetentionBlockedError, write_json_atomic

MAX_TRACE_DIRS = 4
DEFAULT_MAX_FRAMES = 4500
DEFAULT_MAX_BYTES = 256 * 1024 * 1024
DEFAULT_MAX_EDGES = 65536
DEFAULT_MAX_SEGMENTS = 2
DEFAULT_QUEUE_SIZE = 512
META_FLUSH_INTERVAL_SEC = 0.5
BATCH_LIMIT = 64


class EpisodeFrameTraceRecorder:
    """Async bounded writer for per-frame JPEGs/NDJSON and control-edge NDJSON under run_root."""

    def __init__(
        self, run_root: Path | None, *, label: str = 'round', application: str = '',
        viewport: tuple[int, int] | None = None, max_frames: int = DEFAULT_MAX_FRAMES,
        max_bytes: int = DEFAULT_MAX_BYTES, max_edges: int = DEFAULT_MAX_EDGES,
        max_segments: int = DEFAULT_MAX_SEGMENTS, max_trace_dirs: int = MAX_TRACE_DIRS,
        queue_size: int = DEFAULT_QUEUE_SIZE, meta_flush_interval_sec: float = META_FLUSH_INTERVAL_SEC,
        max_decisions: int = DEFAULT_MAX_DECISIONS, max_decision_bytes: int = DEFAULT_MAX_DECISION_BYTES,
        decision_queue_size: int = DEFAULT_DECISION_QUEUE_SIZE,
    ) -> None:
        self._label, self._application, self._session_id = str(label or 'round'), str(application or ''), uuid4().hex
        self._viewport = [int(viewport[0]), int(viewport[1])] if viewport else None
        self._max_frames, self._max_bytes = max(1, int(max_frames)), max(0, int(max_bytes))
        self._max_edges, self._max_segments = max(1, int(max_edges)), max(1, int(max_segments))
        self._max_trace_dirs, self._queue_size = max(1, int(max_trace_dirs)), max(1, int(queue_size))
        self._meta_interval = max(0.05, float(meta_flush_interval_sec))
        self._lock, self._meta_lock = threading.Lock(), threading.Lock()
        self._has_work, self._writer_done = threading.Event(), threading.Event()
        self._queue: deque[SampleTraceItem | EdgeTraceItem] = deque()
        self._decisions = DecisionTraceChannel(
            max_decisions=max_decisions, max_decision_bytes=max_decision_bytes,
            max_segments=self._max_segments, queue_size=decision_queue_size,
        )
        self._closing = self._closed = self._abort = self._timed_out = self._writer_exited = False
        self._pending_dropped_samples = self._pending_dropped_edges = 0
        self._started_at = datetime.now().isoformat(timespec='milliseconds')
        self._finished_at = self._close_reason = self._last_error = None
        self._status, self._prune_errors = 'recording', []
        self._first_ms = self._last_frame = self._last_ms = None
        self._prev_frame = self._prev_ms = self._prev_segment = None
        self._player_interference: dict[str, Any] | None = None
        self._counts, self._dirty, self._meta_flush_now, self._last_meta_flush = initial_trace_counts(), False, False, 0.0
        self.dir = self._jpeg_store = self._frames_log = self._inputs_log = self._thread = None
        self._frame_segments, self._input_segments = ['frames.jsonl'], ['inputs.jsonl']
        init_recorder_storage(self, run_root)

    def _enqueue(self, item, *, received_key: str, dropped_key: str) -> bool:
        with self._lock:
            if self._closed or self._closing:
                self._counts['dropped_after_close'] += 1
                return False
            self._counts[received_key] += 1
            if self._writer_exited or len(self._queue) >= self._queue_size:
                self._counts[dropped_key] += 1
                if dropped_key == 'dropped_samples':
                    self._pending_dropped_samples += 1
                else:
                    self._pending_dropped_edges += 1
                return False
            if dropped_key == 'dropped_samples':
                dropped, self._pending_dropped_samples = self._pending_dropped_samples, 0
            else:
                dropped, self._pending_dropped_edges = self._pending_dropped_edges, 0
            self._queue.append(item(dropped))
        self._has_work.set()
        return True

    def enqueue_sample(self, state, *, trials: dict[str, Any] | None = None,
                       player_window: dict[str, Any] | None = None, stale_epoch: bool = False,
                       ready_ms: int | None = None, published_ms: int | None = None,
                       publish_seq: int | None = None) -> bool:
        """Non-blocking sample handoff from perception thread. Never performs disk I/O."""
        fields = sample_item_fields(state, trials=trials, player_window=player_window, stale_epoch=stale_epoch,
                                    ready_ms=ready_ms, published_ms=published_ms, publish_seq=publish_seq)
        return self._enqueue(lambda dropped: SampleTraceItem(dropped_before=dropped, **fields),
                             received_key='samples_received', dropped_key='dropped_samples')

    def enqueue_edge(self, edge, *, reflex=None, event: dict[str, Any] | None = None,
                     order_seq: int | None = None, episode_frame: int | None = None,
                     episode_publish_seq: int | None = None, episode_state: str = 'unknown') -> bool:
        """Non-blocking edge handoff from 125Hz control thread. Zero I/O, zero JSON encoding."""
        fields = edge_item_fields(edge, trial=extract_edge_trial(reflex, event), order_seq=order_seq,
                                  episode_frame=episode_frame, episode_publish_seq=episode_publish_seq,
                                  episode_state=episode_state)
        return self._enqueue(lambda dropped: EdgeTraceItem(dropped_before=dropped, **fields),
                             received_key='edges_received', dropped_key='dropped_edges')

    def enqueue_decision(self, **kwargs: Any) -> bool:
        """Non-blocking decision handoff from review loop. Zero disk I/O, zero b64 decode, zero JSON encoding."""
        fields = decision_item_fields(**kwargs)
        with self._lock:
            ok = self._decisions.enqueue_locked(
                fields, counts=self._counts, closed_or_closing=(self._closed or self._closing),
                writer_exited=self._writer_exited,
            )
        if ok:
            self._has_work.set()
        return ok

    def _pop_batch(self) -> list[SampleTraceItem | EdgeTraceItem | DecisionTraceItem]:
        batch: list[SampleTraceItem | EdgeTraceItem | DecisionTraceItem] = []
        with self._lock:
            self._decisions.pop_locked(batch, BATCH_LIMIT)
            while self._queue and len(batch) < BATCH_LIMIT:
                batch.append(self._queue.popleft())
        return batch

    def _run_writer(self) -> None:
        run_recorder_writer(self)

    def _record_error(self, exc: BaseException | str) -> str:
        text = exc if isinstance(exc, str) else f'{type(exc).__name__}: {exc}'
        with self._lock:
            self._counts['write_errors'] += 1
            if not self._timed_out:
                self._last_error = text
            if self._closed or self._closing or self._writer_exited:
                self._status = 'error'
        return text

    def _record_prune_errors(self, errs: list[str]) -> None:
        with self._lock:
            self._counts['prune_errors'] += len(errs)
            self._prune_errors = (self._prune_errors + errs)[-16:]

    def _abort_remaining_locked(self, remaining: list[SampleTraceItem | EdgeTraceItem | DecisionTraceItem], *, reason: str) -> None:
        dec_count = 0
        for item in remaining:
            if isinstance(item, DecisionTraceItem):
                dec_count += 1
            elif isinstance(item, SampleTraceItem):
                self._counts['dropped_samples'] += 1
            else:
                self._counts['dropped_edges'] += 1
        self._decisions.abort_items_locked(self._counts, dec_count, reason=reason)

    def _publish_decision_segments(self, segments: list[str]) -> bool:
        with self._lock:
            prev = self._decisions._provisional_segments
            self._decisions.set_provisional_segments_locked(segments)
        if self._write_meta_atomic(respect_abort=True):
            return True
        with self._lock:
            self._decisions.set_provisional_segments_locked(prev)
        return False

    def _publish_frame_segments(self, segments: list[str]) -> bool:
        with self._lock:
            prev = list(self._frame_segments)
            self._frame_segments = list(segments)
        if self._write_meta_atomic(respect_abort=True):
            return True
        with self._lock:
            self._frame_segments = prev
        return False

    def _publish_input_segments(self, segments: list[str]) -> bool:
        with self._lock:
            prev = list(self._input_segments)
            self._input_segments = list(segments)
        if self._write_meta_atomic(respect_abort=True):
            return True
        with self._lock:
            self._input_segments = prev
        return False

    def _write_batch(self, batch: list[SampleTraceItem | EdgeTraceItem | DecisionTraceItem]) -> None:
        frames_dirty = inputs_dirty = decisions_dirty = False
        for idx, item in enumerate(batch):
            with self._lock:
                if self._abort:
                    self._abort_remaining_locked(batch[idx:], reason='timeout' if self._timed_out else 'error')
                    return
            try:
                if isinstance(item, DecisionTraceItem):
                    decisions_dirty |= self._write_decision(item)
                elif isinstance(item, SampleTraceItem):
                    frames_dirty |= self._write_sample(item)
                else:
                    inputs_dirty |= self._write_edge(item)
            except BaseException:
                with self._lock:
                    self._abort_remaining_locked(batch[idx + 1:], reason='error')
                raise
        for dirty, log in (
            (decisions_dirty, self._decisions), (frames_dirty, self._frames_log), (inputs_dirty, self._inputs_log),
        ):
            if dirty and log is not None:
                try:
                    log.flush()
                except OSError as exc:
                    self._record_error(exc)
        self._dirty = True

    def _record_ms_bounds(self, ms: int) -> None:
        self._first_ms = ms if self._first_ms is None or ms < self._first_ms else self._first_ms
        self._last_ms = ms if self._last_ms is None or ms > self._last_ms else self._last_ms

    def _write_sample(self, item: SampleTraceItem) -> bool:
        frame_gap = (item.frame - self._prev_frame - 1) if (
            self._prev_frame is not None and item.frame > self._prev_frame + 1
        ) else 0
        dt_ms = (item.ms - self._prev_ms) if self._prev_ms is not None else None
        discontinuity = self._prev_segment is not None and item.segment != self._prev_segment
        self._prev_frame, self._prev_ms, self._prev_segment = item.frame, item.ms, item.segment
        priority = is_combat_priority(item)

        saved = (
            self._jpeg_store.save(f'f{item.frame:06d}_{item.ms:08d}.jpg', item.jpeg, priority=priority)
            if self._jpeg_store is not None
            else {'image': None, 'bytes': 0, 'status': 'missing', 'error': None, 'evicted': 0, 'evicted_bytes': 0}
        )
        if saved['status'] == 'write_error' and saved['error']:
            self._record_error(saved['error'])

        with self._lock:
            self._record_ms_bounds(item.ms)
            self._last_frame = item.frame
            self._counts['frame_gaps'] += int(frame_gap > 0)
            self._counts['discontinuities'] += int(discontinuity)
            self._counts['stale_epochs'] += int(item.stale_epoch)
            status_key = {'ok': 'jpegs_written', 'missing': 'missing_jpegs', 'capped_bytes': 'capped_jpegs'}.get(saved['status'])
            if status_key is not None:
                self._counts[status_key] += 1
            self._counts['evicted_jpegs'] += saved['evicted']
            self._counts['evicted_jpeg_bytes'] += saved['evicted_bytes']
            if self._jpeg_store is not None:
                self._counts['retained_jpegs'] = self._jpeg_store.retained_count
                self._counts['retained_jpeg_bytes'] = self._jpeg_store.retained_bytes
            next_idx = self._counts['frames_written'] + 1

        row = format_frame_row(
            item, index=next_idx, frame_gap=frame_gap, dt_ms=dt_ms,
            image_rel=saved['image'], image_bytes=saved['bytes'], image_status=saved['status'],
            priority=priority, image_error=saved['error'],
        )
        if self._frames_log is None:
            return False
        try:
            evicted_segs, prune_errs = self._frames_log.write_row(row)
        except OSError as exc:
            if isinstance(exc, SegmentRetentionBlockedError) and exc.prune_errors:
                self._record_prune_errors(list(exc.prune_errors))
            self._record_error(exc)
            return False
        if prune_errs:
            self._record_prune_errors(prune_errs)
        with self._lock:
            self._counts['frames_written'] += 1
            self._counts['evicted_frame_segments'] += evicted_segs
            cur = list(self._frames_log.segments)
            changed = cur != self._frame_segments
            self._frame_segments = cur
        if changed:
            self._meta_flush_now = True
        return True

    def _write_edge(self, item: EdgeTraceItem) -> bool:
        with self._lock:
            self._record_ms_bounds(item.ms)
            next_idx = self._counts['edges_written'] + 1
        row = format_edge_row(item, index=next_idx)
        if self._inputs_log is None:
            return False
        try:
            evicted_segs, prune_errs = self._inputs_log.write_row(row)
        except OSError as exc:
            if isinstance(exc, SegmentRetentionBlockedError) and exc.prune_errors:
                self._record_prune_errors(list(exc.prune_errors))
            self._record_error(exc)
            return False
        if prune_errs:
            self._record_prune_errors(prune_errs)
        with self._lock:
            self._counts['edges_written'] += 1
            self._counts['evicted_edge_segments'] += evicted_segs
            cur = list(self._inputs_log.segments)
            changed = cur != self._input_segments
            self._input_segments = cur
        if changed:
            self._meta_flush_now = True
        return True

    def _write_decision(self, item: DecisionTraceItem) -> bool:
        with self._lock:
            next_idx = self._counts['decisions_written'] + 1
        written = self._decisions.write(item, next_index=next_idx)
        if written is None:
            return False
        res, summary_base = written
        for err in res.errors:
            self._record_error(err)
        if res.prune_errors:
            self._record_prune_errors(list(res.prune_errors))
        with self._lock:
            self._decisions.apply_result_locked(self._counts, res, summary_base)
        if res.segments_changed:
            if self._write_meta_atomic(respect_abort=True):
                self._last_meta_flush = perf_counter()
            else:
                self._dirty = self._meta_flush_now = True
        return res.row_written

    def _meta_payload(self) -> dict[str, Any]:
        return snapshot_recorder_meta(self)

    def _write_meta_atomic(
        self, *, respect_abort: bool = False, block_for_lock: bool = True, replace_timeout_sec: float | None = None,
    ) -> bool:
        if self.dir is None or not self._meta_lock.acquire(blocking=block_for_lock):
            return False
        try:
            if respect_abort and self._abort:
                return False
            kwargs: dict[str, Any] = {'abort': (lambda: self._abort) if respect_abort else None}
            if replace_timeout_sec is not None:
                kwargs['replace_timeout_sec'] = replace_timeout_sec
            write_json_atomic(self.dir / 'meta.json', self._meta_payload(), **kwargs)
            return True
        except MetaPublishAbortedError:
            return False
        except OSError as exc:
            self._record_error(exc)
            return False
        finally:
            self._meta_lock.release()

    def _close_logs(self) -> None:
        for attr in ('_decisions', '_frames_log', '_inputs_log'):
            log = getattr(self, attr, None)
            if log is not None:
                try:
                    log.close()
                except OSError as exc:
                    self._record_error(exc)

    def close(self, *, reason: str = 'normal', player_trace=None, inputs_truncated: bool = False, timeout_sec: float = 3.0) -> dict[str, Any]:
        """Bounded, idempotent shutdown: writer owns handle close; never drops errors or masks failure."""
        return close_recorder(
            self, reason=reason, player_trace=player_trace,
            inputs_truncated=inputs_truncated, timeout_sec=timeout_sec,
        )

    def stats(self) -> dict[str, Any]:
        return snapshot_recorder_stats(self)


def attach_episode_trace(attempt, scope, run_root: Path | None = None, *, label: str = '', application: str = ''):
    """Attach opt-in frame trace recorder to attempt.episode when learning.trace_frames is enabled."""
    return attach_episode_trace_impl(
        EpisodeFrameTraceRecorder, attempt, scope, run_root, label=label, application=application,
    )


__all__ = [
    'EpisodeFrameTraceRecorder', 'MAX_TRACE_DIRS', 'DEFAULT_MAX_FRAMES', 'DEFAULT_MAX_BYTES',
    'DEFAULT_MAX_EDGES', 'DEFAULT_MAX_SEGMENTS', 'DEFAULT_QUEUE_SIZE', 'DEFAULT_MAX_DECISIONS',
    'DEFAULT_MAX_DECISION_BYTES', 'DEFAULT_DECISION_QUEUE_SIZE', 'SCHEMA_VERSION',
    'TRACE_OWNER', 'attach_episode_trace', 'unavailable_trace_stats',
]
