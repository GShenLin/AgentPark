"""Bounded decision-frame retention tracker, rolling stream, and lock-safe channel."""
from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable

from .frame_trace_decision_format import (
    DECISION_DISPOSITIONS,
    DEFAULT_DECISION_QUEUE_SIZE,
    DEFAULT_MAX_DECISION_BYTES,
    DEFAULT_MAX_DECISIONS,
    DecisionTraceItem,
    DecisionWriteResult,
    decision_image_name,
    decision_item_fields,
    decode_decision_jpeg,
    format_decision_row,
    overlay_decision_summary,
    snapshot_drive_info,
)
from .frame_trace_storage import (
    RollingJpegStore,
    RollingJsonlLog,
    SegmentRetentionBlockedError,
    is_link_or_reparse,
)

_Point = tuple[int, int, int]  # (index, frame, at_ms)


def _format_range(first: _Point | None, last: _Point | None) -> dict[str, int] | None:
    if first is None or last is None:
        return None
    return {
        'first_index': first[0], 'last_index': last[0],
        'first_frame': first[1], 'last_frame': last[1],
        'first_at_ms': first[2], 'last_at_ms': last[2],
    }


class DecisionRetentionTracker:
    """Track bounded retained/evicted decision row and JPEG ranges plus explicit missing reasons."""

    def __init__(self) -> None:
        self._segments: list[dict[str, Any]] = []
        self._evicted_segments = self._evicted_rows = 0
        self._evicted_rows_front = self._evicted_rows_lock_fallback = 0
        self._evicted_rows_first: _Point | None = None
        self._evicted_rows_last: _Point | None = None
        self._retained_images: deque[_Point] = deque()
        self._evicted_images = self._evicted_image_bytes = self._evicted_by_count = self._evicted_by_bytes = 0
        self._evicted_images_first: _Point | None = None
        self._evicted_images_last: _Point | None = None
        self._missing_input = self._decode_errors = self._capped_bytes = 0
        self._image_write_errors = self._image_cleanup_errors = 0
        self._row_write_errors = self._blocked_locked_segments = 0

    def sync_segments(self, active_segment_names: list[str]) -> int:
        active = set(active_segment_names)
        kept: list[dict[str, Any]] = []
        evicted_now = 0
        seen_retained_before = False
        for seg in self._segments:
            if seg['file'] in active:
                kept.append(seg)
                seen_retained_before = True
                continue
            evicted_now += 1
            self._evicted_segments += 1
            self._evicted_rows += seg['rows']
            if seen_retained_before:
                self._evicted_rows_lock_fallback += seg['rows']
            else:
                self._evicted_rows_front += seg['rows']
            if self._evicted_rows_first is None or seg['first'][0] < self._evicted_rows_first[0]:
                self._evicted_rows_first = seg['first']
            if self._evicted_rows_last is None or seg['last'][0] > self._evicted_rows_last[0]:
                self._evicted_rows_last = seg['last']
        self._segments = kept
        return evicted_now

    def note_row_written(self, segment_name: str, index: int, frame: int, at_ms: int) -> None:
        pt: _Point = (index, frame, at_ms)
        if self._segments and self._segments[-1]['file'] == segment_name:
            self._segments[-1]['rows'] += 1
            self._segments[-1]['last'] = pt
        else:
            self._segments.append({'file': segment_name, 'rows': 1, 'first': pt, 'last': pt})

    def note_image_evictions(self, evicted_by_count: int, evicted_by_bytes: int, evicted_bytes: int) -> None:
        total = evicted_by_count + evicted_by_bytes
        if total <= 0:
            return
        self._evicted_by_count += evicted_by_count
        self._evicted_by_bytes += evicted_by_bytes
        self._evicted_images += total
        self._evicted_image_bytes += evicted_bytes
        for _ in range(total):
            if not self._retained_images:
                break
            pt = self._retained_images.popleft()
            if self._evicted_images_first is None or pt[0] < self._evicted_images_first[0]:
                self._evicted_images_first = pt
            if self._evicted_images_last is None or pt[0] > self._evicted_images_last[0]:
                self._evicted_images_last = pt

    def note_image_retained(self, index: int, frame: int, at_ms: int) -> None:
        self._retained_images.append((index, frame, at_ms))

    def note_image_absent(self, status: str) -> None:
        if status == 'missing':
            self._missing_input += 1
        elif status == 'decode_error':
            self._decode_errors += 1
        elif status == 'capped_bytes':
            self._capped_bytes += 1
        elif status == 'write_error':
            self._image_write_errors += 1

    def note_image_cleanup_error(self) -> None:
        self._image_cleanup_errors += 1

    def note_row_write_error(self) -> None:
        self._row_write_errors += 1

    def note_blocked_by_locked_segments(self) -> None:
        self._blocked_locked_segments += 1

    def snapshot(self) -> dict[str, Any]:
        retained_rows = sum(seg['rows'] for seg in self._segments)
        retained_rows_range = _format_range(self._segments[0]['first'], self._segments[-1]['last']) if self._segments else None
        retained_images_range = (
            _format_range(self._retained_images[0], self._retained_images[-1]) if self._retained_images else None
        )
        segments_info = [
            {'file': seg['file'], 'rows': seg['rows'], **_format_range(seg['first'], seg['last'])}
            for seg in self._segments
        ]
        return {
            'images_dir': 'decision_images', 'retention_policy': 'rolling_fifo',
            'received': 0, 'written': 0,
            'retained_rows': retained_rows, 'retained_rows_range': retained_rows_range,
            'evicted_rows': self._evicted_rows,
            'evicted_rows_range': _format_range(self._evicted_rows_first, self._evicted_rows_last),
            'evicted_segments': self._evicted_segments, 'segments': segments_info,
            'retained_images': len(self._retained_images), 'retained_image_bytes': 0,
            'retained_images_range': retained_images_range,
            'evicted_images': self._evicted_images, 'evicted_image_bytes': self._evicted_image_bytes,
            'evicted_images_range': _format_range(self._evicted_images_first, self._evicted_images_last),
            'missing_reasons': {
                'evicted_rows_max_segments': self._evicted_rows_front,
                'evicted_rows_reader_lock_fallback': self._evicted_rows_lock_fallback,
                'evicted_images_max_count': self._evicted_by_count,
                'evicted_images_max_bytes': self._evicted_by_bytes,
                'dropped_backpressure': 0, 'dropped_writer_exited': 0,
                'aborted_on_timeout': 0, 'aborted_on_writer_error': 0,
                'dropped_after_close': 0,
                'blocked_by_locked_segments': self._blocked_locked_segments,
                'image_missing_input': self._missing_input, 'image_decode_error': self._decode_errors,
                'image_capped_bytes': self._capped_bytes, 'image_write_error': self._image_write_errors,
                'image_cleanup_error': self._image_cleanup_errors,
                'row_write_error': self._row_write_errors,
            },
        }


class DecisionTraceStream:
    """Bounded segmented NDJSON log + rolling FIFO JPEG store for review decisions."""

    def __init__(
        self,
        trace_dir: Path,
        *,
        max_decisions: int,
        max_decision_bytes: int,
        max_segments: int,
        on_segments_changed: Callable[[list[str]], bool] | None = None,
    ) -> None:
        images_dir = trace_dir / 'decision_images'
        images_dir.mkdir(exist_ok=True)
        self._jpeg_store = RollingJpegStore(
            images_dir, max_jpegs=max_decisions, max_bytes=max_decision_bytes, rel_prefix='decision_images',
        )
        self._log = RollingJsonlLog(
            trace_dir, 'decisions', max_rows_per_segment=max_decisions, max_segments=max_segments,
            commit_on_write=True, is_link_fn=is_link_or_reparse, on_segments_changed=on_segments_changed,
        )
        self.tracker = DecisionRetentionTracker()

    @property
    def segments(self) -> list[str]:
        return list(self._log.segments)

    def _failed_write_result(
        self, exc: OSError, *, prev_segments: list[str], pre_prune_errs: tuple[str, ...],
        errors: list[str], saved: dict[str, Any] | None = None,
    ) -> DecisionWriteResult:
        evicted_segs = self.tracker.sync_segments(self._log.segments)
        blocked_locked = isinstance(exc, SegmentRetentionBlockedError)
        extra_prune = pre_prune_errs + (exc.prune_errors if blocked_locked else ())
        if blocked_locked:
            self.tracker.note_blocked_by_locked_segments()
        else:
            self.tracker.note_row_write_error()
        errors.append(f'{type(exc).__name__}: {exc}')
        if saved is not None and saved['status'] == 'ok':
            rollback_err = self._jpeg_store.discard_last()
            if rollback_err is not None:
                self.tracker.note_image_cleanup_error()
                errors.append(f'image cleanup failed: {rollback_err}')
        cur_segments = list(self._log.segments)
        return DecisionWriteResult(
            row_written=False, image_status=saved['status'] if saved is not None else 'missing',
            evicted_jpegs=saved['evicted'] if saved is not None else 0,
            evicted_jpeg_bytes=saved['evicted_bytes'] if saved is not None else 0,
            evicted_segments=evicted_segs, retained_jpegs=self._jpeg_store.retained_count,
            retained_jpeg_bytes=self._jpeg_store.retained_bytes, segments=cur_segments,
            segments_changed=(cur_segments != prev_segments), blocked_locked=blocked_locked,
            errors=tuple(errors), prune_errors=extra_prune,
        )

    def write(self, item: DecisionTraceItem, *, next_index: int) -> DecisionWriteResult:
        errors: list[str] = []
        prev_segments = list(self._log.segments)
        try:
            _, pre_prune_errs = self._log.ensure_writable()
        except OSError as exc:
            return self._failed_write_result(exc, prev_segments=prev_segments, pre_prune_errs=(), errors=errors)

        raw_bytes, status_override, decode_err = decode_decision_jpeg(item)
        if status_override is not None:
            saved = {
                'image': None, 'bytes': 0, 'status': status_override, 'error': decode_err,
                'evicted': 0, 'evicted_bytes': 0, 'evicted_by_count': 0, 'evicted_by_bytes': 0,
            }
            if status_override == 'decode_error' and decode_err:
                errors.append(decode_err)
        else:
            img_name = decision_image_name(next_index, item.frame, item.at_ms)
            saved = self._jpeg_store.save(img_name, raw_bytes, priority=False)
            if saved['status'] == 'write_error' and saved['error']:
                errors.append(saved['error'])

        if saved['evicted'] > 0:
            self.tracker.note_image_evictions(saved['evicted_by_count'], saved['evicted_by_bytes'], saved['evicted_bytes'])

        row = format_decision_row(
            item, index=next_index, image_rel=saved['image'], image_bytes=saved['bytes'],
            image_status=saved['status'], image_error=saved['error'],
        )
        try:
            _, post_prune_errs = self._log.write_row(row)
        except OSError as exc:
            return self._failed_write_result(
                exc, prev_segments=prev_segments, pre_prune_errs=tuple(pre_prune_errs), errors=errors, saved=saved,
            )

        evicted_segs = self.tracker.sync_segments(self._log.segments)
        self.tracker.note_row_written(self._log.active_name, next_index, item.frame, item.at_ms)
        if saved['status'] == 'ok':
            self.tracker.note_image_retained(next_index, item.frame, item.at_ms)
        else:
            self.tracker.note_image_absent(saved['status'])

        cur_segments = list(self._log.segments)
        return DecisionWriteResult(
            row_written=True, image_status=saved['status'],
            evicted_jpegs=saved['evicted'], evicted_jpeg_bytes=saved['evicted_bytes'],
            evicted_segments=evicted_segs, retained_jpegs=self._jpeg_store.retained_count,
            retained_jpeg_bytes=self._jpeg_store.retained_bytes, segments=cur_segments,
            segments_changed=(cur_segments != prev_segments), blocked_locked=False,
            errors=tuple(errors), prune_errors=tuple(pre_prune_errs) + tuple(post_prune_errs),
        )

    def flush(self) -> None:
        self._log.flush()

    def close(self) -> None:
        self._log.close()


class DecisionTraceChannel:
    """Encapsulates bounded decision queue, stream lifecycle, and lock-safe summary state."""

    def __init__(self, *, max_decisions: int, max_decision_bytes: int, max_segments: int, queue_size: int) -> None:
        self.max_decisions = max(1, int(max_decisions))
        self.max_decision_bytes = max(0, int(max_decision_bytes))
        self.max_segments = max(1, int(max_segments))
        self.queue_size = max(1, int(queue_size))
        self.queue: deque[DecisionTraceItem] = deque()
        self.pending_dropped = self.dropped_after_close = 0
        self.segments: list[str] = ['decisions.jsonl']
        self._provisional_segments: list[str] | None = None
        self._summary_base = DecisionRetentionTracker().snapshot()
        self._stream: DecisionTraceStream | None = None

    def open(self, trace_dir: Path, *, on_segments_changed: Callable[[list[str]], bool] | None = None) -> None:
        self._stream = DecisionTraceStream(
            trace_dir, max_decisions=self.max_decisions, max_decision_bytes=self.max_decision_bytes,
            max_segments=self.max_segments, on_segments_changed=on_segments_changed,
        )

    def enqueue_locked(self, fields: dict[str, Any], *, counts: dict[str, Any], closed_or_closing: bool, writer_exited: bool) -> bool:
        if closed_or_closing:
            counts['dropped_after_close'] += 1
            self.dropped_after_close += 1
            return False
        counts['decisions_received'] += 1
        if writer_exited:
            counts['dropped_decisions_writer_exited'] += 1
            return False
        if len(self.queue) >= self.queue_size:
            counts['dropped_decisions'] += 1
            self.pending_dropped += 1
            return False
        dropped, self.pending_dropped = self.pending_dropped, 0
        self.queue.append(DecisionTraceItem(dropped_before=dropped, **fields))
        return True

    def pop_locked(self, batch: list[Any], limit: int) -> None:
        while self.queue and len(batch) < limit:
            batch.append(self.queue.popleft())

    def abort_queue_locked(self, counts: dict[str, Any], *, reason: str) -> int:
        n = len(self.queue)
        if not n:
            return 0
        self.queue.clear()
        self.abort_items_locked(counts, n, reason=reason)
        return n

    @staticmethod
    def abort_items_locked(counts: dict[str, Any], count: int, *, reason: str) -> None:
        if count <= 0:
            return
        key = 'aborted_decisions_on_timeout' if reason == 'timeout' else 'aborted_decisions_on_error'
        counts[key] += count

    def set_provisional_segments_locked(self, segments: list[str] | None) -> None:
        self._provisional_segments = list(segments) if segments is not None else None

    @property
    def published_segments(self) -> list[str]:
        return list(self._provisional_segments if self._provisional_segments is not None else self.segments)

    def write(self, item: DecisionTraceItem, *, next_index: int) -> tuple[DecisionWriteResult, dict[str, Any]] | None:
        if self._stream is None:
            return None
        res = self._stream.write(item, next_index=next_index)
        return res, self._stream.tracker.snapshot()

    def apply_result_locked(self, counts: dict[str, Any], res: DecisionWriteResult, summary_base: dict[str, Any]) -> None:
        counts['evicted_decision_jpegs'] += res.evicted_jpegs
        counts['evicted_decision_jpeg_bytes'] += res.evicted_jpeg_bytes
        counts['evicted_decision_segments'] += res.evicted_segments
        counts['retained_decision_jpegs'] = res.retained_jpegs
        counts['retained_decision_jpeg_bytes'] = res.retained_jpeg_bytes
        if res.blocked_locked:
            counts['blocked_decisions_locked_segments'] += 1
        if res.row_written:
            counts['decisions_written'] += 1
            key = {
                'ok': 'decision_jpegs_written', 'missing': 'missing_decision_jpegs',
                'capped_bytes': 'capped_decision_jpegs', 'decode_error': 'decode_error_decision_jpegs',
            }.get(res.image_status)
            if key is not None:
                counts[key] += 1
        self._provisional_segments = None
        self.segments = list(res.segments)
        self._summary_base = summary_base

    def summary_locked(self, counts: Mapping[str, Any]) -> dict[str, Any]:
        return overlay_decision_summary(
            self._summary_base, counts,
            dropped_after_close=self.dropped_after_close,
            provisional_segments=self._provisional_segments,
        )

    def flush(self) -> None:
        if self._stream is not None:
            self._stream.flush()

    def close(self) -> None:
        if self._stream is not None:
            self._stream.close()

    def reset_stream(self) -> None:
        self._stream = None


__all__ = [
    'DECISION_DISPOSITIONS', 'DEFAULT_DECISION_QUEUE_SIZE', 'DEFAULT_MAX_DECISION_BYTES',
    'DEFAULT_MAX_DECISIONS', 'DecisionRetentionTracker', 'DecisionTraceChannel',
    'DecisionTraceItem', 'DecisionTraceStream', 'DecisionWriteResult',
    'decision_image_name', 'decision_item_fields', 'decode_decision_jpeg',
    'format_decision_row', 'overlay_decision_summary', 'snapshot_drive_info',
]
